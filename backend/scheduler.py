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
    from backend.engine.screener import run_screening, get_latest_screening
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
    candidate_map: dict[str, dict] = {}
    if do_screen:
        update_step("全市场选股", "running", "拉取全市场实时行情...")
        try:
            screened = run_screening(mode=mode)
            candidate_map = _build_candidate_map(get_latest_screening(mode).get("candidates", []))
            update_step("全市场选股", "done",
                        f"选出 {len(screened)} 只候选股", f"+{len(screened)} 只")
        except Exception as e:
            update_step("全市场选股", "error", str(e)[:80])
            logger.error(f"选股失败: {e}")
    else:
        candidate_map = _build_candidate_map(get_latest_screening(mode).get("candidates", []))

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
            _enrich_signal_decision(sig_dict, None, mode)
            sig_id = storage.save_signal(sig_dict)
            qty = _get_available_qty(sig.stock_code)
            if qty > 0:
                paper.place_order(sig_id, sig.stock_code, sig.action, qty)
            broadcast({"type": "signal", "data": sig_dict})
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
            candidate = candidate_map.get(_norm_code(code))
            _enrich_signal_decision(sig_dict, candidate, mode)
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
            broadcast({"type": "signal", "data": sig_dict})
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


def _build_candidate_map(candidates: list[dict]) -> dict[str, dict]:
    return {_norm_code(c.get("code")): c for c in candidates if c.get("code")}


def _norm_code(code) -> str:
    return str(code or "").split(".")[0].zfill(6)


def _enrich_signal_decision(sig: dict, candidate: dict | None, mode: str):
    """Attach screening context and a final executable suggestion to a saved signal."""
    action = _action_value(sig.get("action"))
    passed = bool(sig.get("passed_risk"))

    if candidate:
        sig.update({
            "candidate_name": candidate.get("name"),
            "candidate_type": candidate.get("instrument_type"),
            "candidate_score": candidate.get("score"),
            "candidate_price": candidate.get("price"),
            "candidate_reason": candidate.get("recommend_reason"),
            "candidate_detail": candidate.get("detail"),
            "candidate_amount": candidate.get("recommend_amount"),
            "candidate_quantity": candidate.get("recommend_quantity"),
            "candidate_weight_pct": candidate.get("recommend_weight_pct"),
            "available_cash": candidate.get("available_cash"),
        })

    if not passed:
        sig.update({
            "decision_stage": "blocked",
            "decision_status": "风控拦截",
            "decision_reason": sig.get("reject_reason") or "未通过风控规则，暂不执行。",
        })
        return

    if action == "买入":
        qty = int((candidate or {}).get("recommend_quantity") or 0)
        amount = float((candidate or {}).get("recommend_amount") or 0)
        if candidate and qty > 0 and amount > 0:
            sig.update({
                "final_amount": amount,
                "final_quantity": qty,
                "decision_stage": "executable",
                "decision_status": "AI确认，资金风控通过",
                "decision_reason": "该标的先通过选股池，再获得 AI 买入信号，最终按候选资金计划给出可执行买入数量。",
            })
        elif candidate:
            sig.update({
                "decision_stage": "blocked",
                "decision_status": "资金不足或低于一手",
                "decision_reason": candidate.get("recommend_reason") or "候选标的通过分析，但当前可用资金无法形成有效买入手数。",
            })
        else:
            sig.update({
                "decision_stage": "confirmed",
                "decision_status": "AI确认，缺少选股资金建议",
                "decision_reason": "该标的产生买入信号，但不是本次选股候选，需在交易页手动确认买入金额。",
            })
        return

    if action == "卖出":
        qty = _get_real_available_qty(sig.get("stock_code")) if mode == "real" else _get_available_qty(sig.get("stock_code"))
        price = sig.get("target_price") or ((candidate or {}).get("price"))
        sig.update({
            "final_quantity": qty,
            "final_amount": round(float(price) * qty, 2) if price and qty else None,
            "decision_stage": "executable" if qty > 0 else "blocked",
            "decision_status": "AI确认，可卖出" if qty > 0 else "无可卖数量",
            "decision_reason": "AI 给出卖出信号，风控已确认当前持仓可卖。" if qty > 0 else "AI 给出卖出信号，但没有查到可卖持仓数量。",
        })
        return

    sig.update({
        "decision_stage": "watch",
        "decision_status": "继续观察",
        "decision_reason": "AI 当前建议持有，不产生买卖执行数量。",
    })


def _action_value(action) -> str:
    return getattr(action, "value", str(action or ""))


def _get_real_available_qty(stock_code: str) -> int:
    try:
        from backend.mysql_db import get_holdings
        code = _norm_code(stock_code)
        for h in get_holdings():
            if _norm_code(h.get("stock_code")) == code:
                return int(h.get("count") or 0)
    except Exception as e:
        logger.warning("读取实盘可卖数量失败: %s", e)
    return 0
