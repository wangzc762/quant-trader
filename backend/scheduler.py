"""定时任务：盘前分析 + 盘后结算 + 盘中价格同步。"""
import logging
import uuid
from datetime import date

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from backend.config import get_config
from backend.feed import is_trading_day

logger = logging.getLogger(__name__)
_scheduler = BackgroundScheduler(timezone="Asia/Shanghai")


def start():
    cfg  = get_config()
    pre  = cfg["schedule"]["pre_market"]
    post = cfg["schedule"]["post_market"]
    pre_h, pre_m   = pre.split(":")
    post_h, post_m = post.split(":")

    _scheduler.add_job(
        lambda: run_pre_market("sim"),
        CronTrigger(day_of_week="mon-fri", hour=pre_h, minute=pre_m),
        id="pre_market_sim", replace_existing=True,
    )
    _scheduler.add_job(
        lambda: run_pre_market("real"),
        CronTrigger(day_of_week="mon-fri", hour=pre_h, minute=pre_m),
        id="pre_market_real", replace_existing=True,
    )
    _scheduler.add_job(
        run_post_market,
        CronTrigger(day_of_week="mon-fri", hour=post_h, minute=post_m),
        id="post_market", replace_existing=True,
    )
    _scheduler.add_job(
        run_price_sync,
        CronTrigger(day_of_week="mon-fri", hour="9-14", minute="*/5"),
        id="price_sync", replace_existing=True,
    )
    _scheduler.add_job(
        run_price_sync,
        CronTrigger(day_of_week="mon-fri", hour=15, minute=5),
        id="price_sync_close", replace_existing=True,
    )
    _scheduler.start()
    logger.info(f"调度器启动：盘前={pre} 盘后={post} 价格同步=每5分钟")


def stop():
    if _scheduler.running:
        _scheduler.shutdown(wait=False)


# ── 核心流程 ──────────────────────────────────────────────────────────────────

def run_pre_market(mode: str = "sim", manual: bool = False):
    """
    盘前主流程。
    mode="sim"  → 分析 watchlist 中的标的
    mode="real" → 分析 MySQL holdings 中的实盘标的
    manual=True → 手动触发，忽略 auto_analyze/auto_screen 开关
    """
    if not manual and not is_trading_day():
        logger.info("今日非交易日，跳过分析")
        return

    from backend import storage
    from backend.engine.analyst import analyze_stock
    from backend.engine.paper import PaperEngine
    from backend.engine.risk import RiskEngine
    from backend.engine.screener import run_screening
    from backend.engine.progress import start_task, update_step, update_total, finish_task
    from backend.ws import broadcast
    from backend.config import get_watch_codes
    from backend.models import Action

    cfg      = get_config()
    sim_cfg  = cfg.get("sim",  {})
    real_cfg = cfg.get("real", {})
    task_id  = str(uuid.uuid4())[:8]

    # ── 决定分析目标 ──────────────────────────────────────────────
    if mode == "real":
        from backend.mysql_db import get_holdings
        holdings = get_holdings()
        fixed_stocks = [str(h["stock_code"]).zfill(6) for h in holdings if h.get("stock_code")]
        do_screen    = real_cfg.get("auto_screen", False) if not manual else False
        do_analyze   = True if manual else real_cfg.get("auto_analyze", False)
    else:
        fixed_stocks = get_watch_codes()
        do_screen    = sim_cfg.get("auto_screen", True) if not manual else False
        do_analyze   = True if manual else sim_cfg.get("auto_analyze", True)

    if not do_analyze:
        logger.info(f"[{mode}] 未开启自动分析，跳过")
        return

    # ── 启动统一任务（选股+分析 合并为一个进度条，避免中间 "已完成" 闪烁）──
    est_total = (1 if do_screen else 0) + len(fixed_stocks)
    start_task(task_id, "analyzing", mode, est_total,
               f"[{mode}] 准备分析 {len(fixed_stocks)} 只标的...")
    logger.info(f"[{mode}] 盘前流程开始：选股={do_screen}，固定={fixed_stocks}")

    # ── 选股（作为任务的第一步，不单独 finish）────────────────────
    screened = []
    if do_screen:
        update_step("全市场选股", "running", "拉取全市场实时行情...")
        try:
            screened = run_screening(mode=mode)
            update_step("全市场选股", "done",
                        f"选出 {len(screened)} 只候选股", f"+{len(screened)} 只")
        except Exception as e:
            update_step("全市场选股", "error", str(e)[:80])
            logger.error(f"选股失败: {e}")

    # ── 更新真实总步骤数 ──────────────────────────────────────────
    all_stocks = list(dict.fromkeys(fixed_stocks + screened))
    if not all_stocks:
        finish_task(f"[{mode}] 无可分析标的")
        return
    update_total((1 if do_screen else 0) + len(all_stocks))
    logger.info(f"[{mode}] 分析队列：{all_stocks}")

    risk  = RiskEngine()
    paper = PaperEngine()
    collected_signals: list[dict] = []   # 收集本次所有信号，用于邮件推送

    # 止损止盈检查（仅模拟盘）
    if mode == "sim":
        stop_signals = risk.generate_stop_signals()
        for sig in stop_signals:
            sig_dict = sig.model_dump()
            sig_dict["mode"] = mode
            sig_id = storage.save_signal(sig_dict)
            qty = _get_available_qty(sig.stock_code)
            if qty > 0:
                paper.place_order(sig_id, sig.stock_code, sig.action, qty)
            broadcast({"type": "signal", "data": sig.model_dump(mode="json")})
            collected_signals.append(sig_dict)

    # ── 逐只分析 ─────────────────────────────────────────────────
    for code in all_stocks:
        update_step(code, "running", f"正在分析 {code}...")
        try:
            signal = analyze_stock(code)
            passed, reason = risk.check_signal(signal, mode)
            signal.passed_risk = passed
            signal.reject_reason = reason

            sig_dict = signal.model_dump()
            sig_dict["mode"] = mode          # 记录模式，前端按模式隔离
            sig_id = storage.save_signal(sig_dict)
            collected_signals.append(sig_dict)

            if mode == "sim" and passed and signal.action != Action.HOLD:
                if signal.action == Action.BUY:
                    price = signal.target_price or 1.0
                    qty = risk.calc_buy_quantity(code, price)
                    paper.place_order(sig_id, code, signal.action, qty)
                elif signal.action == Action.SELL:
                    qty = _get_available_qty(code)
                    paper.place_order(sig_id, code, signal.action, qty)

            if not passed:
                result = f"风控拦截: {reason}"
            else:
                result = f"{signal.action.value} 置信度{int(signal.confidence*100)}%"
            broadcast({"type": "signal", "data": signal.model_dump(mode="json")})
            update_step(code, "done", result, result)
        except Exception as e:
            logger.error(f"处理 {code} 异常: {e}", exc_info=True)
            update_step(code, "error", str(e)[:60])

    finish_task(f"[{mode}] 分析完成，共 {len(all_stocks)} 只标的")
    broadcast({"type": "refresh", "data": {}})

    # ── 邮件推送（后台线程，不阻塞主流程）─────────────────────────
    if collected_signals:
        import threading
        from backend.engine.email_sender import send_analysis_email
        threading.Thread(
            target=send_analysis_email,
            args=(collected_signals, mode),
            daemon=True,
        ).start()
    logger.info(f"[{mode}] 盘前分析完成")


def run_post_market():
    from backend.engine.paper import PaperEngine
    from backend.engine.portfolio import record_daily_nav
    from backend.engine.price_sync import record_today_pnl
    paper = PaperEngine()
    paper.t1_unlock()
    record_daily_nav()
    try:
        record_today_pnl()
    except Exception as e:
        logger.error(f"实盘盈亏记录失败: {e}")
    logger.info("盘后结算完成")


def run_price_sync():
    from backend.engine.price_sync import sync_realtime_prices
    from backend.ws import broadcast
    try:
        sync_realtime_prices()
        broadcast({"type": "price_update", "data": {}})
    except Exception as e:
        logger.error(f"价格同步失败: {e}")


# ── 手动触发 ──────────────────────────────────────────────────────────────────

def trigger_now(mode: str = "sim"):
    import threading
    t = threading.Thread(target=run_pre_market, args=(mode, True), daemon=True)
    t.start()


def _get_available_qty(stock_code: str) -> int:
    from backend import storage
    for p in storage.list_positions():
        if p["stock_code"] == stock_code:
            return p["available"]
    return 0
