"""FastAPI 路由。"""
import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend import storage, ws as wsm
from backend.config import get_config, reload_config
from backend.engine.portfolio import get_portfolio
from backend.scheduler import trigger_now

logger = logging.getLogger(__name__)
router = APIRouter()

MYSQL_UNAVAILABLE = "MySQL \u4e0d\u53ef\u7528"


# ── Portfolio ─────────────────────────────────────────────────────────────────

@router.get("/portfolio")
async def portfolio():
    return get_portfolio().model_dump(mode="json")


@router.get("/nav")
async def nav(days: int = 90):
    return storage.list_nav(days)


# ── Signals ───────────────────────────────────────────────────────────────────

@router.get("/signals")
async def signals(limit: int = 100, stock_code: Optional[str] = None, mode: Optional[str] = None):
    sigs = storage.list_signals(limit, stock_code, mode)
    _fill_signal_names(sigs)
    return sigs


def _fill_signal_names(sigs: list[dict]):
    """给缺名的历史信号快速补名（仅监控列表+分析缓存，不发网络请求）。"""
    try:
        from backend.scheduler import _norm_code, _name_cache
        from backend.config import get_watchlist
        wl = {_norm_code(w.get("code")): w.get("name")
              for w in get_watchlist() if w.get("name")}
    except Exception:
        return
    for s in sigs:
        if not s.get("candidate_name"):
            code = _norm_code(s.get("stock_code"))
            s["candidate_name"] = (wl.get(code) or _name_cache.get(code)
                                   or s.get("holding_name") or "")


@router.get("/today-actions")
async def today_actions(mode: str = "sim"):
    """今日待办：把最新信号与持仓交叉引用，输出可执行清单。

    分桶：
      sell    — AI 建议卖出（含止损/止盈触发），标注是否持有
      buy     — 通过风控+裁判、可执行的买入建议（含建议数量/金额）
      blocked — AI 想买但被风控/裁判拦下（透明说明为何不买）
      watch   — 持仓中接近止损线的标的（主动预警）
    """
    return _build_today_actions(mode)


def _norm6(code) -> str:
    return str(code or "").split(".")[0].zfill(6)


def _held_map(mode: str) -> dict:
    """{code: {qty, cost, price, name, pnl_pct}}，两模式统一。"""
    held = {}
    try:
        if mode == "real":
            from backend.mysql_db import get_holdings, is_available
            if not is_available():
                return {}
            for h in get_holdings():
                code = _norm6(h.get("stock_code"))
                if not code or not (h.get("count") or 0):
                    continue
                cost = float(h.get("avg_cost") or 0)
                price = float(h.get("current_price") or 0) or cost
                held[code] = {
                    "qty": int(h.get("count") or 0), "cost": cost, "price": price,
                    "name": h.get("stock_name") or "",
                    "pnl_pct": round((price - cost) / cost * 100, 2) if cost else 0,
                }
        else:
            pf = get_portfolio()
            for p in pf.positions:
                if not p.quantity:
                    continue
                code = _norm6(p.stock_code)
                held[code] = {
                    "qty": p.quantity, "cost": p.cost_price, "price": p.current_price,
                    "name": p.stock_name or "",
                    "pnl_pct": round(p.profit_pct * 100, 2),
                }
    except Exception as e:
        logger.warning(f"today-actions 读取持仓失败: {e}")
    return held


def _build_today_actions(mode: str) -> dict:
    # 最新信号：按代码去重保留最新一条
    raw = storage.list_signals(80, None, mode)
    latest = {}
    for s in raw:
        code = _norm6(s.get("stock_code"))
        if code and code not in latest:
            latest[code] = s   # list_signals 按 id DESC，首见即最新

    analyzed_at = raw[0].get("created_at") if raw else None
    held = _held_map(mode)

    buy, sell, blocked = [], [], []
    for code, s in latest.items():
        action = s.get("action")
        name = s.get("candidate_name") or held.get(code, {}).get("name") or ""
        base = {
            "code": code, "name": name,
            "action": action,
            "confidence": s.get("confidence"),
            "risk_score": s.get("risk_score"),
            "target_price": s.get("target_price"),
            "reason": s.get("decision_reason") or s.get("reasoning") or "",
            "decision_reason": s.get("decision_reason") or "",
            "decision_status": s.get("decision_status") or "",
            "reasoning": s.get("reasoning") or "",          # AI 分析原文（完整）
            "candidate_reason": s.get("candidate_reason") or "",  # 选股入选依据
            "created_at": s.get("created_at"),
            "held": code in held,
            "umpire": s.get("umpire"),
        }
        if action == "卖出":
            # 只有持有的标的，卖出才是可执行待办；未持有的卖出信号归入完整信号页
            h = held.get(code)
            if not h:
                continue
            base["held_qty"] = h["qty"]
            base["pnl_pct"] = h["pnl_pct"]
            is_stop = "止损" in (s.get("reasoning") or "")
            is_profit = "止盈" in (s.get("reasoning") or "")
            base["kind"] = "止损" if is_stop else ("止盈" if is_profit else "AI卖出")
            sell.append(base)
        elif action == "买入":
            if s.get("passed_risk"):
                base["final_quantity"] = s.get("final_quantity")
                base["final_amount"] = s.get("final_amount")
                base["executable"] = s.get("decision_stage") == "executable"
                buy.append(base)
            else:
                base["reject_reason"] = s.get("reject_reason") or "未通过风控"
                blocked.append(base)

    # 持仓预警：接近止损线（现价 ≤ 止损线 × 1.03）
    watch = []
    try:
        from backend.engine.risk import RiskEngine
        risk = RiskEngine()
        for code, h in held.items():
            if h["cost"] <= 0 or h["price"] <= 0:
                continue
            if code in latest and latest[code].get("action") == "卖出":
                continue   # 已在卖出清单，不重复预警
            stop_line = risk._get_stop_line(code, h["cost"])
            if h["price"] <= stop_line * 1.03:
                gap = round((h["price"] - stop_line) / stop_line * 100, 2)
                watch.append({
                    "code": code, "name": h["name"], "price": h["price"],
                    "cost": h["cost"], "stop_line": stop_line,
                    "pnl_pct": h["pnl_pct"], "qty": h["qty"],
                    "gap_pct": gap,
                    "reason": (
                        f"该持仓现价 ¥{h['price']} 已逼近止损线 ¥{stop_line}"
                        f"（仅剩 {gap}% 空间），成本 ¥{h['cost']}，当前浮动盈亏 {h['pnl_pct']}%。"
                        f"若继续下跌触及止损线，系统将在下次盘中监控时提示卖出。"
                        f"建议提前关注：是否手动止损离场，或确认基本面无恶化后继续持有。"
                    ),
                })
    except Exception as e:
        logger.warning(f"today-actions 止损预警失败: {e}")

    # 排序：卖出(止损优先) / 买入(置信度高优先) / 预警(最接近止损优先)
    sell.sort(key=lambda x: (x["kind"] != "止损", -(x.get("confidence") or 0)))
    buy.sort(key=lambda x: -(x.get("confidence") or 0))
    watch.sort(key=lambda x: x["gap_pct"])

    return {
        "mode": mode,
        "analyzed_at": analyzed_at,
        "summary": {
            "buy": len(buy), "sell": len(sell),
            "blocked": len(blocked), "watch": len(watch),
            "held_count": len(held),
        },
        "buy": buy, "sell": sell, "blocked": blocked, "watch": watch,
    }


# ── Orders ────────────────────────────────────────────────────────────────────

@router.get("/orders")
async def orders(limit: int = 200, date: Optional[str] = None):
    return storage.list_orders(limit, date)


# ── Control ───────────────────────────────────────────────────────────────────

@router.post("/analyze")
async def analyze_now(mode: str = "sim", fast: bool = False):
    """手动触发一次分析。mode=sim 分析 watchlist，mode=real 分析实盘持仓。

    fast=true → 快速巡检：跳过多智能体辩论，约 10~30 秒/只（日常看有无异常）；
    默认深度分析：完整多空辩论+风险讨论，约 4~5 分钟/只（加仓决策前用）。
    """
    trigger_now(mode=mode, fast=fast)
    label = "快速巡检" if fast else "深度分析"
    return {"message": f"[{mode}] {label}任务已启动"}


@router.post("/screen")
async def screen_now(mode: str = "sim"):
    """手动触发一次选股。

    P2-1：任务槽位在请求入口原子占用（start_task 内部加锁，检查+登记不可分割），
    两个并发请求只有一个能拿到槽位，另一个直接 409。
    """
    import threading
    from backend.engine.screener import run_screening, ScreeningError
    from backend.engine.progress import start_task, update_step, finish_task, fail_task
    from backend.engine.analysis_logger import start_run, end_run

    prog = start_task(f"screen-{mode}", "screening", mode, 1, "扫描全市场...")
    if prog is None:
        raise HTTPException(409, f"[{mode}] 已有选股任务在运行，请等待完成后再试")

    def _run():
        log_id = start_run(mode, "manual", stage="screen")
        status = "done"
        try:
            update_step("全市场选股", "running", "拉取全市场行情...", mode=mode)
            result = run_screening(mode=mode, return_result=True)
            n = len(result.get("candidates", []))
            result_status = result.get("result_status")
            if result_status in ("no_candidates", "degraded"):
                # degraded = 行情快照价格整列不可用（已重试 1 次），不是「今天没票」，
                # 文案要能让人立刻去查行情源，不能再说「合法零候选」。
                msg = ("选股完成：行情价格整列异常，本轮降级（重试 1 次仍无价格，"
                       "未产出候选，请检查行情源）"
                       if result_status == "degraded"
                       else "选股完成：筛选条件下无候选标的（合法零候选）")
                update_step("全市场选股", "done", msg, "0 只", mode=mode)
                finish_task(msg, task_id=f"screen-{mode}", mode=mode)
            else:
                update_step("全市场选股", "done", f"选出 {n} 只", f"+{n} 只", mode=mode)
                finish_task(f"选股完成，{n} 只候选（结果已保存）"
                            if result.get("save_status") == "saved"
                            else f"选股完成，{n} 只候选",
                            task_id=f"screen-{mode}", mode=mode)
        except ScreeningError as e:
            status = "error"
            logger.error(f"手动选股失败: {e}")
            update_step("全市场选股", "error", str(e)[:100], mode=mode)
            fail_task(f"选股失败：{str(e)[:80]}", task_id=f"screen-{mode}", mode=mode)
        except Exception as e:
            status = "error"
            logger.error(f"手动选股失败: {e}", exc_info=True)
            update_step("全市场选股", "error", str(e)[:100], mode=mode)
            fail_task(f"选股异常：{str(e)[:80]}", task_id=f"screen-{mode}", mode=mode)
        finally:
            end_run(log_id, status)

    threading.Thread(target=_run, daemon=True).start()
    return {"message": "选股任务已启动"}


@router.post("/screen/deep")
async def screen_deep(mode: str = "sim", rounds: Optional[int] = None):
    """执行多轮选股并保存最终综合结论；中间轮次不落库。

    P2-1：任务槽位在请求入口原子占用，防止「先检查后登记」的并发竞态。
    """
    import threading
    from backend.config import get_config
    from backend.engine.screener import run_multi_round_screening, ScreeningError
    from backend.engine.progress import start_task, update_step, finish_task, fail_task

    configured_rounds = get_config().get("screening", {}).get("deep_rounds", 3)
    rounds = max(2, min(int(rounds or configured_rounds or 3), 10))
    prog = start_task(f"screen-deep-{mode}", "screen-deep", mode, rounds + 1,
                      f"多轮深度选股启动，共 {rounds} 轮...")
    if prog is None:
        raise HTTPException(409, f"[{mode}] 已有选股任务在运行，请等待完成后再试")

    def _run():
        from backend.engine.analysis_logger import start_run, end_run
        log_id = start_run(mode, "manual", stage="screen_deep")
        status = "done"

        def on_round(idx, phase, label, message):
            # F：每轮进度在实际开始/结束时更新，不再预先全部标为运行
            status = {"start": "running", "end": "done", "error": "error"}.get(phase, phase)
            update_step(label, status, message or "", mode=mode)

        try:
            result = run_multi_round_screening(mode=mode, rounds=rounds,
                                               round_callback=on_round)
            count = len(result.get("candidates", []))
            update_step("深度对比", "done", f"完成多轮对比，最终候选 {count} 只",
                        f"{count} 只", mode=mode)
            rs = result.get("result_status")
            if rs == "all_rounds_failed":
                msg = "多轮选股全部失败，无有效候选"
                fail_task(msg, task_id=f"screen-deep-{mode}", mode=mode)
            elif rs == "no_candidates":
                # P2-2：合法零候选 ≠ 失败：每一轮都正常跑完、只是没有符合条件标的
                msg = "多轮选股完成：各轮均无符合筛选条件的标的（合法零候选）"
                finish_task(msg, task_id=f"screen-deep-{mode}", mode=mode)
            elif rs == "degraded":
                # 至少一轮行情价格整列不可用（已重试 1 次）：空结果不是市场结论，
                # 文案要把人引向行情源，而不是「今天没票」。
                msg = "多轮选股完成：部分轮次行情价格整列异常，本轮降级（未产出候选，请检查行情源）"
                finish_task(msg, task_id=f"screen-deep-{mode}", mode=mode)
            else:
                finish_task(f"多轮深度选股完成，最终候选 {count} 只（结果已保存）"
                            if result.get("save_status") == "saved"
                            else f"多轮深度选股完成，最终候选 {count} 只",
                            task_id=f"screen-deep-{mode}", mode=mode)
        except ScreeningError as e:
            status = "error"
            logger.error(f"多轮深度选股失败: {e}")
            update_step("深度对比", "error", str(e)[:100], mode=mode)
            fail_task(f"多轮深度选股失败：{str(e)[:80]}",
                      task_id=f"screen-deep-{mode}", mode=mode)
        except Exception as e:
            status = "error"
            logger.error(f"多轮深度选股失败: {e}", exc_info=True)
            update_step("深度对比", "error", str(e)[:100], mode=mode)
            fail_task(f"多轮深度选股异常：{str(e)[:80]}",
                      task_id=f"screen-deep-{mode}", mode=mode)
        finally:
            end_run(log_id, status)

    threading.Thread(target=_run, daemon=True).start()
    return {"message": f"多轮深度选股已启动，共 {rounds} 轮，中间结果不会落库"}


# ── 进度查询 ───────────────────────────────────────────────────────────────────

@router.get("/progress")
async def get_progress(mode: Optional[str] = None):
    """进度查询。mode=sim|real 时返回该模式的当前任务与历史（两模式互相隔离）。"""
    from backend.engine.progress import get_current, get_history
    return {"current": get_current(mode), "history": get_history(mode)}


# ── 价格查询 ───────────────────────────────────────────────────────────────────

@router.get("/price/{code}")
async def get_price(code: str):
    """查询单只股票实时价格（新浪→腾讯→BaoStock 降级）。"""
    from backend.feed import get_batch_prices
    pure = code.split(".")[0]
    prices = get_batch_prices([pure])
    price = prices.get(pure)
    if price is None:
        raise HTTPException(404, f"获取 {code} 价格失败")
    return {"code": code, "price": price}


# ── 手动交易 ───────────────────────────────────────────────────────────────────

class TradeRequest(BaseModel):
    code:     str
    quantity: int
    price:    Optional[float] = None   # 买入时可指定价格，None 则用市价
    mode:     str = "sim"              # sim | real（其他值一律拒绝）
    purchase_date: Optional[str] = None  # 实盘买入日期，格式 YYYY-MM-DD，默认今天
    idempotency_key: Optional[str] = None  # 前端重试复用同一键；新成交生成新键


def _require_trade_mode(mode: str):
    if mode not in ("sim", "real"):
        raise HTTPException(400, "mode 必须为 sim 或 real")


def _require_finite_positive(price: float, name: str = "价格") -> float:
    """显式价格必须是有限正数（拒绝 0/负数/NaN/Infinity）。"""
    import math
    try:
        p = float(price)
    except (TypeError, ValueError):
        raise HTTPException(400, f"{name}必须是有限正数") from None
    if not math.isfinite(p) or p <= 0:
        raise HTTPException(400, f"{name}必须是有限正数（拒绝 0、负数、NaN、Infinity）")
    return p


@router.post("/trade/buy")
async def trade_buy(body: TradeRequest):
    """手动买入。sim 模式走纸上交易，real 模式原子更新 MySQL。"""
    _require_trade_mode(body.mode)
    if body.quantity <= 0:
        raise HTTPException(400, "数量必须大于 0")
    price = body.price
    if price is None:
        from backend.feed import get_batch_prices
        pure = body.code.split(".")[0]
        prices = get_batch_prices([pure])
        price = prices.get(pure)
        if not price:
            raise HTTPException(400, "获取现价失败，请手动填写价格")
    price = _require_finite_positive(price)

    if body.mode == "sim":
        from backend import storage
        from backend.engine.paper import PaperEngine
        from backend.models import Action
        sig_id = storage.save_signal({
            "stock_code": body.code, "action": "买入",
            "confidence": 1.0, "risk_score": 0.5,
            "reasoning": "手动买入", "passed_risk": True,
        })
        paper = PaperEngine()
        result = paper.place_order(sig_id, body.code, Action.BUY, body.quantity)
        return {"mode": "sim", "result": result}
    else:
        # 实盘：原子事务更新 MySQL（同一事务内完成校验/持仓/流水/现金/汇总）
        from backend.engine.real_account import trade_buy as do_real_buy, TradeError
        try:
            return await asyncio.to_thread(
                do_real_buy, body.code, body.quantity, price,
                body.purchase_date, body.idempotency_key)
        except TradeError as e:
            raise HTTPException(e.status_code, str(e)) from e


@router.post("/trade/sell")
async def trade_sell(body: TradeRequest):
    """手动卖出。sim 模式走纸上交易，real 模式原子更新 MySQL。"""
    _require_trade_mode(body.mode)
    if body.quantity <= 0:
        raise HTTPException(400, "数量必须大于 0")

    if body.mode == "sim":
        from backend import storage
        from backend.engine.paper import PaperEngine
        from backend.models import Action
        # 检查可卖数量
        pos = next((p for p in storage.list_positions() if p["stock_code"] == body.code), None)
        if not pos or pos["available"] < body.quantity:
            raise HTTPException(400, f"可卖数量不足（可卖 {pos['available'] if pos else 0} 股）")
        sig_id = storage.save_signal({
            "stock_code": body.code, "action": "卖出",
            "confidence": 1.0, "risk_score": 0.5,
            "reasoning": "手动卖出", "passed_risk": True,
        })
        paper = PaperEngine()
        result = paper.place_order(sig_id, body.code, Action.SELL, body.quantity)
        return {"mode": "sim", "result": result}
    else:
        from backend.engine.real_account import trade_sell as do_real_sell, TradeError
        price = body.price
        if price is None:
            from backend.feed import get_batch_prices
            pure = body.code.split(".")[0]
            prices = get_batch_prices([pure])
            price = prices.get(pure)
            if not price:
                raise HTTPException(400, "获取现价失败，请手动填写价格")
        price = _require_finite_positive(price)
        try:
            return await asyncio.to_thread(
                do_real_sell, body.code, body.quantity, price, body.idempotency_key)
        except TradeError as e:
            raise HTTPException(e.status_code, str(e)) from e


def _normalize_trade_code(code: str) -> str:
    """Normalize A-share codes while preserving suffixes such as .HK."""
    from backend.engine.real_account import normalize_code
    return normalize_code(code)


@router.get("/screening")
async def get_screening(mode: Optional[str] = None):
    """获取最近一次选股结果。mode=sim|real 过滤。"""
    from backend.engine.screener import get_latest_screening
    return get_latest_screening(mode)


@router.get("/screening/history")
async def get_screening_history(mode: Optional[str] = None, limit: int = 50):
    """选股历史列表（摘要信息，不含 candidates 详情）。"""
    from backend.engine.screener import get_screening_history as _get_history
    return _get_history(mode, limit)


@router.get("/screening/valuation-dist")
async def screening_valuation_dist():
    """候选池的 PE/PB 分布。定估值阈值之前先看这个，别拍脑袋设。

    必须声明在 `/screening/{screening_id}` **之前**：FastAPI 按声明顺序匹配，
    否则 "valuation-dist" 会被当成 screening_id 去查 ObjectId，接口永远 404
    （2026-10-21 日志里那条 `'valuation-dist' is not a valid ObjectId` 就是它）。
    """
    from backend.engine.screener import valuation_distribution
    return valuation_distribution()


@router.get("/screening/{screening_id}")
async def get_screening_detail(screening_id: str):
    """按 ID 查询某一次选股的完整结果。"""
    from backend.engine.screener import get_screening_by_id
    return get_screening_by_id(screening_id)


# ── Settings ──────────────────────────────────────────────────────────────────

@router.get("/settings")
async def get_settings():
    from backend.config import get_watchlist, INSTRUMENT_TYPES
    cfg = get_config()
    email_raw = cfg.get("email", {})
    return {
        "watchlist": get_watchlist(),
        "instrument_types": INSTRUMENT_TYPES,
        "llm": {k: v for k, v in cfg["llm"].items() if k != "base_url" or v},
        "risk": cfg["risk"],
        "schedule": cfg["schedule"],
        "account": cfg["account"],
        "matching": cfg["matching"],
        "screening": cfg.get("screening", {}),
        "sim":  cfg.get("sim",  {"auto_analyze": True,  "auto_screen": True}),
        "real": cfg.get("real", {"auto_analyze": False, "auto_screen": False}),
        "email": {
            "enabled":   email_raw.get("enabled", False),
            "sender":    email_raw.get("sender", ""),
            "receiver":  email_raw.get("receiver", ""),
            "smtp_host": email_raw.get("smtp_host", "smtp.qq.com"),
            "smtp_port": email_raw.get("smtp_port", 465),
            # 密码脱敏返回
            "password":  _mask(email_raw.get("password", "")),
        },
    }


class ModeConfig(BaseModel):
    mode: str                    # "sim" | "real"
    auto_analyze: Optional[bool] = None
    auto_screen:  Optional[bool] = None


@router.put("/settings/mode-config")
async def update_mode_config(body: ModeConfig):
    from backend.config import save_config
    if body.mode not in ("sim", "real"):
        raise HTTPException(400, "mode 必须为 sim 或 real")
    data = {}
    if body.auto_analyze is not None: data["auto_analyze"] = body.auto_analyze
    if body.auto_screen  is not None: data["auto_screen"]  = body.auto_screen
    save_config({body.mode: data})
    return {"message": f"{body.mode} 模式配置已更新"}


class WatchItem(BaseModel):
    code: str
    name: str
    type: str


class WatchlistUpdate(BaseModel):
    watchlist: list[WatchItem]


@router.put("/settings/watchlist")
async def update_watchlist(body: WatchlistUpdate):
    from backend.config import save_config
    save_config({"watchlist": [w.model_dump() for w in body.watchlist]})
    return {"message": "监控列表已更新", "count": len(body.watchlist)}


class LLMUpdate(BaseModel):
    provider: str
    deep_model: str
    quick_model: str
    quick_model2: Optional[str] = None
    base_url: Optional[str] = None


@router.put("/settings/llm")
async def update_llm(body: LLMUpdate):
    from backend.config import save_config
    save_config({"llm": body.model_dump(exclude_none=True)})
    return {"message": "LLM 配置已更新"}


class RiskUpdate(BaseModel):
    max_position_pct: Optional[float] = None
    max_stocks: Optional[int] = None
    min_confidence: Optional[float] = None
    sell_min_confidence: Optional[float] = None
    max_daily_loss_pct: Optional[float] = None
    stop_loss_pct: Optional[float] = None
    take_profit_pct: Optional[float] = None
    position_mode: Optional[str] = None
    stop_loss_mode: Optional[str] = None
    atr_risk_pct: Optional[float] = None
    atr_stop_multiplier: Optional[float] = None


@router.put("/settings/risk")
async def update_risk(body: RiskUpdate):
    from backend.config import save_config
    save_config({"risk": {k: v for k, v in body.model_dump().items() if v is not None}})
    return {"message": "风控参数已更新"}


class ScreeningUpdate(BaseModel):
    enabled: Optional[bool] = None
    top_n: Optional[int] = None
    min_amount: Optional[float] = None
    min_volume_ratio: Optional[float] = None
    max_pct_chg: Optional[float] = None
    min_pct_chg: Optional[float] = None
    exclude_st: Optional[bool] = None
    instrument_types: Optional[list[str]] = None
    deep_rounds: Optional[int] = None
    deploy_cash_pct: Optional[float] = None
    deep_analyze_limit: Optional[int] = None
    analyze_parallel: Optional[int] = None


@router.put("/settings/screening")
async def update_screening(body: ScreeningUpdate):
    from backend.config import save_config
    save_config({"screening": {k: v for k, v in body.model_dump().items() if v is not None}})
    return {"message": "选股配置已更新"}


class FactorWeightsUpdate(BaseModel):
    factor_weights: dict[str, float] = {}


@router.put("/settings/screening/factor-weights")
async def update_screening_factor_weights(body: FactorWeightsUpdate):
    """把策略工坊的因子权重应用到选股评分（空 dict = 恢复内置默认权重）。

    整体覆盖写入（不走 save_config 的 flatten 合并，否则减少因子时旧键残留）。
    """
    from backend.config import reload_config
    from backend.db import get_db
    db = get_db()
    if db is None:
        raise HTTPException(503, "MongoDB 不可用，无法持久化")
    # 负权重合法（反指因子反着用），只过滤 0
    weights = {k: float(v) for k, v in body.factor_weights.items() if float(v) != 0}
    db["user_config"].update_one(
        {"_id": "settings"},
        {"$set": {"screening.factor_weights": weights}},
        upsert=True,
    )
    reload_config()
    if weights:
        return {"message": f"已应用 {len(weights)} 个因子权重到选股评分", "factor_weights": weights}
    return {"message": "已恢复内置默认权重", "factor_weights": {}}


# ── MySQL 持仓 ────────────────────────────────────────────────────────────────

@router.get("/mysql/holdings")
async def mysql_holdings(module: Optional[str] = None):
    from backend.mysql_db import get_holdings, is_available
    if not is_available():
        raise HTTPException(503, "MySQL 不可用")
    return get_holdings(module)


@router.get("/mysql/modules")
async def mysql_modules():
    from backend.mysql_db import get_modules
    return get_modules()


@router.get("/mysql/transactions")
async def mysql_transactions(module: Optional[str] = None, limit: int = 100):
    from backend.mysql_db import get_transactions
    return get_transactions(module, limit)


@router.get("/mysql/summary")
async def mysql_summary():
    from backend.mysql_db import get_account_summary
    return get_account_summary()


@router.get("/mysql/daily-pnl")
async def mysql_daily_pnl(days: int = 90):
    """实盘每日总市值历史，用于净值曲线。"""
    from backend.mysql_db import get_daily_pnl
    return get_daily_pnl(days=days)


@router.get("/mysql/correlation")
async def mysql_correlation():
    """持仓相关性：几只 ETF 是否真的分散（盘后任务每天重算）。"""
    from backend.engine.portfolio_corr import latest
    return latest()


@router.get("/mysql/stats")
async def mysql_stats(days: int = 90):
    """每日盈亏统计（折线图数据）：含每日盈亏金额、百分比、累计盈亏。"""
    from backend.mysql_db import (
        get_daily_pnl_detail, get_account_summary, get_holdings, build_daily_stats,
    )

    detail = get_daily_pnl_detail(days=days)
    summary = get_account_summary() or {}
    holdings = get_holdings() or []
    daily = build_daily_stats(detail)

    # ── 汇总数据 ──────────────────────────────────
    total_investment = float(summary.get("total_investment") or 0)
    available_cash = float(summary.get("available_cash") or 0)
    total_value = float(summary.get("total_current_value") or 0)
    # account_summary 的 total_profit_loss 只统计**当前持仓**的浮盈浮亏
    # （recalc_account_summary 用 SUM(cost_amount) 算），空仓时恒为 0；
    # 而前端这个卡片叫「累计盈亏」。所以这里给的是真·累计：
    #   总资产（现金+持仓市值）− 净投入
    from backend.mysql_db import account_cumulative_pnl
    cum = account_cumulative_pnl(summary, holdings)
    holding_pnl = float(summary.get("total_profit_loss") or 0)

    return {
        "daily": daily,
        "summary": {
            "total_investment": round(total_investment, 2),
            "available_cash":   round(available_cash, 2),
            "total_value":      round(total_value, 2),
            "total_assets":     round(cum["total_assets"], 2),
            "total_pnl":        cum["pnl"],
            "total_pnl_pct":    cum["pnl_pct"],
            "holding_pnl":      round(holding_pnl, 2),
            "pnl_source":       cum["source"],
            "holding_count":    len(holdings),
        },
    }


@router.get("/paper/stats")
async def paper_stats(days: int = 90):
    """模拟账户统计（内部 SQLite 台账）：与 /mysql/stats 同结构。

    统计页原来不分模式，模拟 tab 下也去读 `/mysql/stats`（实盘 MySQL 账户），
    于是顶栏写着「模拟账户 · 数据来源：内部 SQLite」，显示的是实盘的钱。
    这里按模拟台账（Portfolio + nav_records）出一份同构数据，前端按模式切换。
    """
    pf = get_portfolio()
    initial = float(pf.initial_cash or 0)

    daily = []
    prev_assets = None
    for row in storage.list_nav(days):
        assets = float(row.get("total_assets") or 0)
        day_pnl = round(assets - prev_assets, 2) if prev_assets is not None else 0.0
        daily.append({
            "date": row.get("date"),
            "day_pnl": day_pnl,
            "day_pnl_pct": round(float(row.get("daily_return") or 0) * 100, 2),
            "cum_pnl": round(assets - initial, 2),
            "cum_pnl_pct": round((assets - initial) / initial * 100, 2) if initial else 0,
            # 模拟台账只存每日总资产，拆不出「当日持仓市值/成本」，前端按模式隐藏这两列
            "total_assets": round(assets, 2),
        })
        prev_assets = assets

    positions = [p for p in pf.positions if p.quantity]
    holding_pnl = round(sum(float(p.profit or 0) for p in positions), 2)
    total_assets = float(pf.total_assets or 0)
    return {
        "daily": daily,
        "summary": {
            "total_investment": round(initial, 2),
            "available_cash":   round(float(pf.cash or 0), 2),
            "total_value":      round(float(pf.market_value or 0), 2),
            "total_assets":     round(total_assets, 2),
            "total_pnl":        round(total_assets - initial, 2),
            "total_pnl_pct":    round((total_assets - initial) / initial * 100, 4) if initial else 0,
            "holding_pnl":      holding_pnl,
            "pnl_source":       "SQLite 模拟台账（初始资金口径）",
            "holding_count":    len(positions),
        },
    }


@router.get("/mysql/real-portfolio")
async def mysql_real_portfolio():
    """实盘完整组合数据（汇总 + 持仓明细）。"""
    from backend.mysql_db import get_account_summary, get_holdings, get_prev_day_prices
    summary  = get_account_summary() or {}
    holdings = get_holdings()
    prev_prices = get_prev_day_prices()

    cash         = float(summary.get("available_cash", 0) or 0)
    market_val   = float(summary.get("total_current_value", 0) or 0)
    holding_cost = sum(float(h.get("cost_amount") or 0) for h in holdings)
    profit       = round(market_val - holding_cost, 2)
    profit_pct   = round(profit / holding_cost, 4) if holding_cost else 0

    # 为每只持仓附加今日盈亏，同时汇总账户今日盈亏
    total_day_pnl = 0.0
    prev_total_value = 0.0   # 昨收总市值（仅计有昨收价的持仓，用于算百分比）
    for h in holdings:
        code = str(h.get("stock_code", "")).zfill(6)
        cur_price = h.get("current_price")
        prev_price = prev_prices.get(code)
        count = h.get("count") or 0
        if cur_price and prev_price and prev_price > 0:
            h["day_pnl"] = round((cur_price - prev_price) * count, 2)
            h["day_pnl_pct"] = round((cur_price - prev_price) / prev_price * 100, 2)
            total_day_pnl += (cur_price - prev_price) * count
            prev_total_value += prev_price * count
        else:
            h["day_pnl"] = None
            h["day_pnl_pct"] = None

    day_pnl = round(total_day_pnl, 2)
    day_pnl_pct = round(total_day_pnl / prev_total_value * 100, 2) if prev_total_value else 0

    return {
        "total_investment": float(summary.get("total_investment", 0) or 0),
        "available_cash":   cash,
        "total_value":      market_val,
        "total_assets":     round(cash + market_val, 2),
        "profit":           profit,
        "profit_pct":       profit_pct,
        "day_pnl":          day_pnl,
        "day_pnl_pct":      day_pnl_pct,
        "updated_at":       summary.get("update_time", ""),
        "holdings":         holdings,
    }


class CashRequest(BaseModel):
    amount: float


@router.post("/mysql/deposit")
async def deposit_cash(body: CashRequest):
    """入金：增加可用资金。"""
    from backend.mysql_db import deposit_cash as do_deposit, is_available
    if not is_available():
        raise HTTPException(503, MYSQL_UNAVAILABLE)
    if body.amount <= 0:
        raise HTTPException(400, "金额必须大于 0")
    do_deposit(body.amount)
    return {"message": f"入金 ¥{body.amount:.2f} 成功"}


@router.post("/mysql/withdraw")
async def withdraw_cash(body: CashRequest):
    """出金：减少可用资金。"""
    from backend.mysql_db import withdraw_cash as do_withdraw, is_available
    if not is_available():
        raise HTTPException(503, MYSQL_UNAVAILABLE)
    if body.amount <= 0:
        raise HTTPException(400, "金额必须大于 0")
    try:
        do_withdraw(body.amount)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"message": f"出金 ¥{body.amount:.2f} 成功"}


@router.post("/mysql/fill-history")
async def mysql_fill_history():
    """触发历史价格补全任务。"""
    import threading
    from backend.engine.price_sync import fill_missing_history
    def _run():
        try:
            fill_missing_history()
        except Exception as e:
            logger.error(f"历史补全失败: {e}", exc_info=True)
    threading.Thread(target=_run, daemon=True).start()
    return {"message": "历史价格补全任务已启动，预计需要 1-3 分钟"}


@router.post("/mysql/sync-prices")
async def mysql_sync_prices():
    """同步实盘持仓现价（AkShare 失败自动降级到 BaoStock）。"""
    import threading
    from backend.engine.price_sync import sync_realtime_prices
    threading.Thread(target=sync_realtime_prices, daemon=True).start()
    return {"message": "价格同步任务已启动"}


# ── AkTools 兼容接口（供 personal-web Java 后端拉取实时价格）────────────────────

# 缓存上次成功的行情数据，供东方财富不通时返回
_market_cache: list = []
_market_cache_ts: float = 0.0


@router.get("/public/fund_etf_category_sina")
async def fund_etf_category_sina(symbol: str = "ETF基金"):
    """
    AkTools 兼容接口：返回全市场实时行情（JSON 数组，中文列名）。
    personal-web Java 后端通过此接口更新 MySQL 持仓价格。
    降级顺序：东方财富 HTTP → 新浪/腾讯（持仓精准拉取）→ 缓存
    """
    import time
    global _market_cache, _market_cache_ts

    # 缓存有效期 60 秒
    if _market_cache and (time.time() - _market_cache_ts < 60):
        return _market_cache

    # 1. 东方财富全市场
    result = await _fetch_market_data_em()
    if result:
        _market_cache = result
        _market_cache_ts = time.time()
        return result

    # 2. 新浪/腾讯：读 MySQL 持仓代码，精准拉取（全时段可用）
    result = await _fetch_holdings_prices_sina()
    if result:
        _market_cache = result
        _market_cache_ts = time.time()
        logger.info(f"AkTools 兼容接口：新浪财经降级，返回 {len(result)} 条持仓价格")
        return result

    # 3. 返回上次缓存
    if _market_cache:
        logger.info("行情接口降级：返回缓存数据")
        return _market_cache

    return []   # 返回空列表而不是 503，Java 端会继续重试


async def _fetch_market_data_em() -> list:
    """东方财富 HTTP 拉取全市场行情，返回 AkShare 格式的列表。"""
    import requests
    import asyncio

    urls = [
        "http://push2.eastmoney.com/api/qt/clist/get",
        "http://14.push2.eastmoney.com/api/qt/clist/get",
    ]
    base_params = {
        "pn": "1", "pz": "5000", "po": "1", "np": "1",
        "ut": "bd1d9ddb04089700cf9c27f6f7426281",
        "fltt": "2", "invt": "2", "fid": "f3",
        # A 股 + ETF + 可转债（全市场）
        "fs": "m:0 t:6,m:0 t:80,m:1 t:2,m:1 t:23,m:0 t:81 s:2048",
        "fields": "f12,f14,f2,f3,f6,f10,f9,f23,f20,f17",
    }
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://quote.eastmoney.com/",
    }

    def _do_fetch():
        for url in urls:
            try:
                all_diff = []
                page = 1
                while page <= 20:
                    r = requests.get(url, params={**base_params, "pn": str(page)},
                                     headers=headers, timeout=12)
                    r.raise_for_status()
                    data = r.json().get("data") or {}
                    diff = data.get("diff", [])
                    if not diff:
                        break
                    all_diff.extend(diff)
                    if len(all_diff) >= int(data.get("total", 0)):
                        break
                    page += 1
                if all_diff:
                    rows = []
                    for item in all_diff:
                        def _v(x):
                            return None if x in ("-", None) else x
                        rows.append({
                            "代码":      item.get("f12", ""),
                            "名称":      item.get("f14", ""),
                            "最新价":    _v(item.get("f2")),
                            "涨跌幅":    _v(item.get("f3")),
                            "今开":      _v(item.get("f17")),
                            "成交额":    _v(item.get("f6")),
                            "量比":      _v(item.get("f10")),
                            "市盈率-动态": _v(item.get("f9")),
                            "市净率":    _v(item.get("f23")),
                            "总市值":    _v(item.get("f20")),
                        })
                    logger.info(f"AkTools 兼容接口：东方财富返回 {len(rows)} 条行情")
                    return rows
            except Exception as e:
                logger.warning(f"东方财富 {url} 失败: {e}")
        return []

    # 在线程池执行阻塞 IO
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _do_fetch)


async def _fetch_holdings_prices_sina() -> list:
    """
    从 MySQL 读取持仓代码，用新浪/腾讯逐批拉取价格，返回 AkShare 格式列表。
    适用于全时段（交易时段返回实时价，非交易时段返回最近收盘价）。
    """
    import asyncio
    import requests
    import re

    def _do_fetch():
        try:
            from backend.mysql_db import get_holdings
            from backend.feed import _make_sina_code
            holdings = get_holdings()
            if not holdings:
                return []

            codes = list({str(h["stock_code"]).zfill(6) for h in holdings if h.get("stock_code")})
            if not codes:
                return []

            # 新浪批量查询
            sina_codes = ",".join(_make_sina_code(c) for c in codes)
            r = requests.get(
                f"https://hq.sinajs.cn/list={sina_codes}",
                headers={"Referer": "https://finance.sina.com.cn/", "User-Agent": "Mozilla/5.0"},
                timeout=10,
            )

            # 构建 {code: {name, price, open}} 映射
            price_map = {}
            for line in r.text.splitlines():
                m = re.match(r'var hq_str_\w+(\d{6})="([^"]*)"', line)
                if not m:
                    continue
                code = m.group(1)
                fields = m.group(2).split(",")
                if len(fields) >= 4 and fields[3]:
                    price_map[code] = {
                        "名称": fields[0],
                        "今开": _safe_float(fields[1]),
                        "最新价": _safe_float(fields[3]),
                    }

            result = []
            for code in codes:
                info = price_map.get(code)
                if info and info.get("最新价"):
                    result.append({
                        "代码": code,
                        "名称": info["名称"],
                        "最新价": info["最新价"],
                        "今开": info["今开"],
                        "涨跌幅": None,
                        "成交额": None,
                        "量比": None,
                        "市盈率-动态": None,
                        "市净率": None,
                        "总市值": None,
                    })
            return result
        except Exception as e:
            logger.warning(f"新浪财经持仓价格拉取失败: {e}")
            return []

    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _do_fetch)


def _safe_float(v):
    try:
        return float(v) if v else None
    except Exception:
        return None


# ── 代码自动识别 ──────────────────────────────────────────────────────────────

@router.get("/detect/{code}")
async def detect_code(code: str):
    """自动识别代码类型，并尝试查询名称。"""
    code = code.strip()
    itype = _detect_type(code)
    name  = await _lookup_name(code, itype)
    return {"code": code, "type": itype, "name": name}


def _detect_type(code: str) -> str:
    c = code.strip().upper()
    if c.endswith(".HK"):
        return "hk"
    pure = c.split(".")[0]
    if not pure.isdigit() or len(pure) != 6:
        return "stock"
    if pure[:2] in ("11", "12"):
        return "bond_convert"
    # 统一走 screener 的分类（宽基/策略型/行业主题），避免这里再维护一份白名单
    try:
        from backend.engine.screener import _code_to_type
        return _code_to_type(pure)
    except Exception:
        if pure[:2] in ("50", "51", "52", "15", "16", "18", "58"):
            return "etf_sector"
        return "stock"


async def _lookup_name(code: str, itype: str) -> str:
    """用新浪财经查询股票名称，失败返回空字符串。"""
    try:
        from backend.feed import get_stock_name
        pure = code.split(".")[0]
        name = get_stock_name(pure)
        return name if name != pure else ""
    except Exception:
        pass
    return ""


# ── API Key 管理 ──────────────────────────────────────────────────────────────

class ApiKeyUpdate(BaseModel):
    provider: str
    api_key: str


@router.get("/settings/apikeys")
async def get_api_keys():
    """返回各厂商 API key（已配置的打码显示）。"""
    from backend.db import get_db
    import os
    providers = ["deepseek", "kimi", "minimax", "qwen", "siliconflow",
                 "openrouter", "openai", "anthropic", "opencode"]
    env_map = {
        "deepseek":    "DEEPSEEK_API_KEY",
        "kimi":        "MOONSHOT_API_KEY",
        "minimax":     "MINIMAX_API_KEY",
        "qwen":        "DASHSCOPE_API_KEY",
        "siliconflow": "SILICONFLOW_API_KEY",
        "openrouter":  "OPENROUTER_API_KEY",
        "openai":      "OPENAI_API_KEY",
        "anthropic":   "ANTHROPIC_API_KEY",
        "opencode":    "OPENCODE_API_KEY",
    }
    result = {}
    db = get_db()
    db_keys = {}
    if db is not None:
        doc = db["api_keys"].find_one({}, {"_id": 0})
        db_keys = doc or {}

    for p in providers:
        # DB 优先，其次 env
        key = db_keys.get(p) or os.getenv(env_map.get(p, ""), "")
        result[p] = _mask(key)
    return result


@router.put("/settings/apikeys")
async def update_api_key(body: ApiKeyUpdate):
    """保存 API key 到 MongoDB（优先于 .env）。"""
    from backend.db import get_db
    import os
    db = get_db()
    if db is None:
        raise HTTPException(503, "MongoDB 不可用，无法保存")
    db["api_keys"].update_one({}, {"$set": {body.provider: body.api_key}}, upsert=True)
    # 同时写入当前进程环境变量，立即生效
    env_map = {
        "deepseek":    "DEEPSEEK_API_KEY",
        "kimi":        "MOONSHOT_API_KEY",
        "minimax":     "MINIMAX_API_KEY",
        "qwen":        "DASHSCOPE_API_KEY",
        "siliconflow": "SILICONFLOW_API_KEY",
        "openrouter":  "OPENROUTER_API_KEY",
        "openai":      "OPENAI_API_KEY",
        "anthropic":   "ANTHROPIC_API_KEY",
        "opencode":    "OPENCODE_API_KEY",
    }
    if body.provider in env_map:
        os.environ[env_map[body.provider]] = body.api_key
    return {"message": f"{body.provider} API Key 已保存"}


def _mask(key: str) -> str:
    """只表示「有没有配」，不泄露任何字符。

    原来是 `key[:4] + "****" + key[-4:]`：一个 16 位的 SMTP 授权码会暴露 8 位，
    而这些读接口没有鉴权、端口又是对 0.0.0.0 发布的 —— 属于不必要的泄露。
    """
    if not key:
        return ""
    return "******"


# ── 邮件配置 ──────────────────────────────────────────────────────────────────

class EmailConfig(BaseModel):
    enabled:   bool
    sender:    str
    password:  str
    receiver:  str
    smtp_host: str = "smtp.qq.com"
    smtp_port: int = 465


@router.get("/settings/email")
async def get_email_config():
    """获取邮件推送配置（授权码脱敏）。"""
    cfg = get_config().get("email", {})
    return {
        "enabled":   cfg.get("enabled", False),
        "sender":    cfg.get("sender", ""),
        "password":  _mask(cfg.get("password", "")),
        "receiver":  cfg.get("receiver", ""),
        "smtp_host": cfg.get("smtp_host", "smtp.qq.com"),
        "smtp_port": cfg.get("smtp_port", 465),
    }


@router.put("/settings/email")
async def update_email_config(body: EmailConfig):
    """保存邮件推送配置。"""
    from backend.config import save_config
    save_config({"email": body.model_dump()})
    return {"message": "邮件配置已保存"}


@router.post("/email/test")
async def send_test_email():
    """发送一封测试邮件验证配置是否正确。"""
    from backend.engine.email_sender import is_enabled, _smtp_send, _wrap
    from backend.config import get_config
    if not is_enabled():
        raise HTTPException(400, "邮件推送未启用或配置不完整")
    c = get_config()["email"]
    test_body = """
    <div style="text-align:center;padding:40px">
      <div style="font-size:48px">✅</div>
      <h2 style="color:#27ae60">测试邮件发送成功！</h2>
      <p style="color:#666">您的邮件配置正确，AI量化日报将在每次分析完成后自动发送到此邮箱。</p>
    </div>"""
    try:
        _smtp_send(
            sender=c["sender"], password=c["password"], receiver=c["receiver"],
            subject="【AI量化】邮件推送测试", html=_wrap(test_body, "测试", "现在"),
            host=c.get("smtp_host","smtp.qq.com"), port=int(c.get("smtp_port",465)),
        )
    except Exception as e:
        raise HTTPException(500, f"发送失败: {e}")
    return {"message": f"测试邮件已发送到 {c['receiver']}"}


# ── 回测 ─────────────────────────────────────────────────────────────────────

class BacktestRequest(BaseModel):
    start_date: str
    end_date: str
    initial_cash: float = 1_000_000
    universe: list[str] = []
    top_n: int = 3
    strategies: list[str] | None = None
    risk_overrides: dict | None = None
    factor_weights: dict[str, float] | None = None


@router.post("/backtest")
async def start_backtest(body: BacktestRequest):
    from backend.engine.backtest import run_backtest_task
    if not body.universe:
        from backend.config import get_watch_codes
        body.universe = get_watch_codes()
    if not body.universe:
        raise HTTPException(400, "请指定回测标的或先配置监控列表")
    task_id = run_backtest_task(body.model_dump())
    return {"task_id": task_id, "message": "回测任务已提交"}


@router.get("/backtest/{task_id}")
async def get_backtest(task_id: str):
    from backend.engine.backtest import get_task_status, get_backtest_result
    task = get_task_status(task_id)
    if task:
        if task["status"] == "done":
            return task["result"]
        return {
            "task_id": task_id,
            "status": task["status"],
            "progress": task.get("progress"),
        }
    result = get_backtest_result(task_id)
    if result:
        return result
    raise HTTPException(404, "回测任务不存在")


@router.get("/backtest")
async def backtest_history(limit: int = 20):
    from backend.engine.backtest import get_backtest_history
    return get_backtest_history(limit)


# ── ML 交易裁判（Umpire）─────────────────────────────────────────────────────

class UmpireTrainRequest(BaseModel):
    min_samples: int = 30
    veto_threshold: float = 0.4


@router.post("/umpire/train")
async def umpire_train(body: UmpireTrainRequest):
    from backend.engine.umpire import get_umpire
    try:
        result = get_umpire().train(
            min_samples=body.min_samples,
            veto_threshold=body.veto_threshold,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        logger.error(f"Umpire 训练失败: {e}", exc_info=True)
        raise HTTPException(500, f"训练失败: {e}")
    return {"message": "裁判模型训练完成", **result}


@router.get("/umpire/status")
async def umpire_status():
    from backend.engine.umpire import get_umpire
    return get_umpire().status()


# ── 策略工坊（因子组合 + 网格搜索）───────────────────────────────────────────

@router.get("/factors")
async def factor_catalog():
    from backend.engine.factor_composer import FACTOR_CATALOG
    return FACTOR_CATALOG


class StrategySaveRequest(BaseModel):
    name: str
    factor_weights: dict[str, float] = {}
    risk_overrides: dict | None = None
    top_n: int = 3
    description: str = ""


@router.get("/strategies")
async def strategies_list():
    from backend.engine.factor_composer import list_strategies
    return list_strategies()


@router.post("/strategies")
async def strategies_save(body: StrategySaveRequest):
    from backend.engine.factor_composer import save_strategy
    try:
        sid = save_strategy(body.model_dump())
    except Exception as e:
        raise HTTPException(500, f"保存失败: {e}")
    return {"id": sid, "message": "策略已保存"}


@router.delete("/strategies/{strategy_id}")
async def strategies_delete(strategy_id: str):
    from backend.engine.factor_composer import delete_strategy
    if not delete_strategy(strategy_id):
        raise HTTPException(404, "策略不存在")
    return {"message": "策略已删除"}


class GridSearchRequest(BaseModel):
    start_date: str
    end_date: str
    initial_cash: float = 1_000_000
    universe: list[str] = []
    top_n: int = 3
    factor_weights: dict[str, float] | None = None
    risk_overrides: dict | None = None
    param_grid: dict[str, list] = {}


@router.post("/strategies/grid-search")
async def grid_search_start(body: GridSearchRequest):
    from backend.engine.factor_composer import run_grid_search
    if not body.universe:
        from backend.config import get_watch_codes
        body.universe = get_watch_codes()
    if not body.universe:
        raise HTTPException(400, "请指定回测标的或先配置监控列表")
    try:
        task_id = run_grid_search(body.model_dump())
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"task_id": task_id, "message": "网格搜索已提交"}


@router.get("/strategies/grid-search/{task_id}")
async def grid_search_status(task_id: str):
    from backend.engine.factor_composer import get_grid_task
    task = get_grid_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    return task


# ── 因子有效性（IC）─────────────────────────────────────────────────────────

class FactorICRequest(BaseModel):
    start_date: str
    end_date: str
    universe: list[str] = []
    forward_days: int = 5        # 未来 N 个交易日收益
    step: int = 2                # 每隔几个交易日采样


@router.post("/factors/ic")
async def factor_ic_start(body: FactorICRequest):
    """提交因子有效性分析（后台任务）。"""
    from backend.engine.factor_ic import run_ic_task
    if not body.universe:
        from backend.config import get_watch_codes
        body.universe = get_watch_codes()
    if not body.universe:
        raise HTTPException(400, "请指定标的池或先配置监控列表")
    if body.forward_days < 1 or body.forward_days > 20:
        raise HTTPException(400, "forward_days 需在 1~20 之间")
    return {"task_id": run_ic_task(body.model_dump()), "message": "因子有效性分析已提交"}


@router.get("/factors/ic/latest")
async def factor_ic_latest():
    """最近一次分析结果（页面回显）。"""
    from backend.engine.factor_ic import get_latest_ic
    return get_latest_ic() or {}


@router.get("/factors/ic/{task_id}")
async def factor_ic_status(task_id: str):
    from backend.engine.factor_ic import get_ic_task
    task = get_ic_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    if task["status"] == "running":
        return {"status": "running", "progress": task.get("progress")}
    return {"status": task["status"], **(task.get("result") or {})}


# ── 到价条件提醒 ─────────────────────────────────────────────────────────────

class AlertCreate(BaseModel):
    stock_code: str
    name: str = ""
    condition: str = "above"      # above / below
    target_price: float
    note: str = ""


@router.get("/alerts")
async def alerts_list():
    from backend.engine.price_alerts import list_alerts
    return list_alerts()


@router.post("/alerts")
async def alerts_create(body: AlertCreate):
    from backend.engine.price_alerts import create_alert
    if body.condition not in ("above", "below"):
        raise HTTPException(400, "condition 必须是 above 或 below")
    if body.target_price <= 0:
        raise HTTPException(400, "目标价必须大于 0")
    try:
        aid = create_alert(body.model_dump())
    except Exception as e:
        raise HTTPException(500, f"创建失败: {e}")
    return {"id": aid, "message": "到价提醒已创建"}


@router.delete("/alerts/{alert_id}")
async def alerts_delete(alert_id: str):
    from backend.engine.price_alerts import delete_alert
    if not delete_alert(alert_id):
        raise HTTPException(404, "提醒不存在")
    return {"message": "已删除"}


@router.put("/alerts/{alert_id}/toggle")
async def alerts_toggle(alert_id: str, enabled: bool = True):
    from backend.engine.price_alerts import toggle_alert
    toggle_alert(alert_id, enabled)
    return {"message": "已启用" if enabled else "已停用"}


# ── 分析日志 ─────────────────────────────────────────────────────────────────

@router.get("/logs")
async def analysis_log_runs(limit: int = 50):
    """分析运行列表（新→旧）。"""
    from backend.engine.analysis_logger import list_runs
    return list_runs(limit)


@router.get("/logs/{run_id}")
async def analysis_log_detail(run_id: str, after: int = -1):
    """某次运行的日志块（seq > after），运行中附带缓冲行，用于增量尾随。"""
    from backend.engine.analysis_logger import get_run_logs
    result = get_run_logs(run_id, after)
    if result is None:
        raise HTTPException(404, "日志运行不存在")
    return result


@router.delete("/logs")
async def analysis_log_clear():
    """清空全部历史日志（运行中的除外）。"""
    from backend.engine.analysis_logger import clear_all
    return {"deleted": clear_all(), "message": "历史日志已清空"}


# ── 行情源健康 ──────────────────────────────────────────────────────

@router.get("/feed/status")
async def feed_status():
    """行情源熔断状态。被东财限流时界面上要能看出来，而不是只能翻容器日志。

    带上 K线库的新鲜度：首选源熔断期间是跨源取数、跨源不写库，库会悄悄
    落后几天。分析不受影响（用内存里的新鲜数据），但筹码计算、回测、IC
    这些读库的功能会用到旧数据 —— 这件事本来完全没有提示。
    """
    from backend.engine.akshare_client import feed_status
    from backend.engine.bar_store import staleness
    out = feed_status()
    try:
        out["bar_store"] = staleness()
    except Exception as e:
        out["bar_store"] = {"available": False, "error": str(e)[:80]}
    return out


@router.get("/metrics/stats")
async def metrics_stats():
    """每日指标库（资金流、筹码）覆盖情况。"""
    from backend.engine.metrics_store import stats
    return stats()


def _deep_budget_snapshot() -> dict:
    """深度分析（``scene="deep_signal"``）今天的额度快照，供 ``/api/llm/usage``。

    盘前调度就是用 ``deep_budget`` 这三个函数决定「跑深度分析还是降级成快速
    分析」的，但预算此前对外不可见 —— 只能进容器 curl，等于没法解释「今天
    为什么降级了」。这里把同一份账本原样透出去，不另算一套口径。

    ``remaining_*``：limit 为 0 表示该项不限，给 ``None`` 而不是 0，调用方
    不必区分「没配限额」和「额度用完了」；已用超额时下限为 0，不出现负数。

    这是**旁路信息**：``spend_today`` 自己已经保证读不到账时返回
    ``unavailable=True`` 而不是抛异常，但预算块仍整体包一层 try/except ——
    万一依赖缺失、字段类型脏或模块名变更漏出异常，用量报表也只该少一块
    信息，不能因此 500（这条接口是页面上看成本的地方，挂了什么都看不到）。

    同步 Mongo 查询的写法与本文件其他路由一致：``async def`` 里直接调用，
    不为一次只读聚合单独开线程（见 ``/settings/apikeys``、``summarize``）。
    """
    try:
        from backend.engine import deep_budget
        limits = deep_budget.read_limits()
        spend = deep_budget.spend_today()
        decision = deep_budget.allow(spend, limits)
        token_limit = int(limits.get("token_limit") or 0)
        call_limit = int(limits.get("call_limit") or 0)
        used_tokens = int(spend.get("tokens") or 0)
        used_calls = int(spend.get("calls") or 0)
        return {
            "limit_tokens": token_limit,
            "limit_calls": call_limit,
            "used_tokens": used_tokens,
            "used_calls": used_calls,
            "used_failed": int(spend.get("failed") or 0),
            "remaining_tokens": (None if token_limit == 0
                                 else max(0, token_limit - used_tokens)),
            "remaining_calls": (None if call_limit == 0
                                else max(0, call_limit - used_calls)),
            "unavailable": bool(spend.get("unavailable")),
            "allow": bool(decision.get("allow")),
            "reason": decision.get("reason"),
        }
    except Exception as e:  # noqa: BLE001 - 预算块失败只降级，不能让报表 500
        logger.warning(f"深度分析预算快照失败: {e}")
        return {"unavailable": True}


@router.get("/llm/usage")
async def llm_usage_stats(days: int = 7):
    """LLM 调用用量：按场景/模型聚合 + 最近失败 + 深度分析日预算。（只读）

    days 夹到 1–90：0/负数按 1 天算，超大窗口按 90 天算，别的非法值退回 7。
    这里不能用 ``days or 7`` —— 0 是合法输入，会被 falsy 短路成 7。

    ``deep_budget`` 只追加在路由这一层，**不进** ``summarize``：那是按天/按
    场景的纯聚合函数，额度是「当下这一刻」的判定，混进去会让同一个 days
    窗口在不同时刻返回不同的 total 语义。
    """
    from backend.engine.llm_usage import summarize
    try:
        d = int(days) if days is not None else 7
    except (TypeError, ValueError):
        d = 7
    out = summarize(days=max(1, min(d, 90)))
    out["deep_budget"] = _deep_budget_snapshot()
    return out


@router.post("/metrics/backfill")
async def metrics_backfill(body: dict | None = None):
    """回填历史指标。回测的资金流因子需要历史才能生效。

    force：关注范围扩大之后需要它 —— 完整性探针只看一只标的，它对老日期
    是齐的，新加进来的标的在那些日期就永远补不上。
    """
    from backend.engine.metrics_ingest import backfill
    b = body or {}
    return backfill(days=int(b.get("days", 180)),
                    kinds=b.get("kinds"), force=bool(b.get("force", False)))


@router.get("/signals/flip-stats")
async def signals_flip_stats(days: int = 30):
    """结论反转率。改动前基线 11.6%，用它判断「带历史进 prompt」有没有效果。"""
    from backend.engine.signal_history import flip_stats
    return flip_stats(days=days)


@router.get("/signals/review")
async def signals_review():
    """信号复盘：每条 AI 信号 N 日后的实际表现（买入看涨、卖出看跌）。"""
    from backend.engine.signal_review import latest
    return latest()


@router.post("/signals/review")
async def signals_review_now(days: int = 5, limit: int = 600):
    """立即重算信号复盘。"""
    from backend.engine.signal_review import review
    return review(days=days, limit=limit)


@router.get("/signals/history/{code}")
async def signals_history(code: str):
    """某标的最近的分析结论 —— 就是喂给模型的那份。"""
    from backend.engine.signal_history import last_action, recent
    return {"code": code, "history": recent(code), "last": last_action(code)}


@router.get("/metrics/chip-ic")
async def metrics_chip_ic(forward_days: int = 20, step: int = 1):
    """筹码因子的 IC 检验。只度量，不投票 —— 现有八因子里只有两个有正向
    预测力，再往投票里塞未经验证的因子只会继续稀释信号。"""
    from backend.engine.chip_ic import compute
    return compute(forward_days=forward_days, step=step)


@router.get("/tradability/{code}")
async def tradability(code: str):
    """这只标的今天能不能交易（停牌检查）。"""
    from backend.engine.tradability import check_tradable, is_suspended
    ok, why = check_tradable(code)
    return {"code": code, "tradable": ok, "suspended": is_suspended(code),
            "reason": why}


@router.get("/market/regime")
async def market_regime(force: bool = False):
    """大盘择时状态。防御档会暂停新开仓（卖出/止损不受影响）。"""
    from backend.engine.market_regime import get_regime
    return get_regime(force=force)


@router.get("/news/stats")
async def news_stats():
    """本地新闻库统计。各源单次只给快照，库里的量是累积的。"""
    from backend.engine.news_store import stats
    return stats()


@router.post("/news/ingest")
async def news_ingest_now():
    """立即从各源汇集新闻入库。"""
    from backend.engine.news_ingest import ingest
    return ingest(force=True)


@router.get("/news/search")
async def news_search(q: str = "", days: int = 7, limit: int = 30):
    """按关键词检索本地新闻库。"""
    from backend.engine.news_store import search
    return {"query": q, "days": days, "items": search(q, days, limit)}


@router.get("/feed/calendar")
async def feed_calendar():
    """交易日历状态。没有它就只能按周一到周五判断，节假日会误判成交易日。"""
    from backend.engine.trade_calendar import status
    return status()


@router.post("/feed/calendar/refresh")
async def feed_calendar_refresh():
    """从 Tushare 重新拉取交易日历（接口限 1 次/小时）。"""
    from backend.engine.trade_calendar import refresh
    return refresh()


@router.post("/feed/reset")
async def feed_reset():
    """手动解除熔断（确认上游已恢复时用）。"""
    from backend.engine.akshare_client import reset_breakers
    return reset_breakers()


# ── 实盘对账 ────────────────────────────────────────────────────────

@router.get("/reconcile")
async def reconcile_holdings():
    """成交流水 vs 持仓 对账。持仓和成交都是手工录入的，没有校验，
    一处份数敲错，成本价/盈亏/K线买卖点全跟着错。"""
    from backend.engine.reconcile import reconcile
    return reconcile()


# ── K线库存 ────────────────────────────────────────────────────────

@router.get("/bars/stats")
async def bars_stats():
    """K线本地库存概览（条数/标的数/占用空间/日期范围）。"""
    from backend.engine import bar_store
    return bar_store.stats()


@router.post("/bars/warmup")
async def bars_warmup(body: dict | None = None):
    """预热 K线库：把自选池+持仓的历史日线一次性拉全落库。

    之后的选股/分析/回测基本不再联网取 K 线，既快又不会触发行情源限流。
    """
    from backend.engine.bar_store import warmup
    years = int((body or {}).get("years", 3))
    return warmup(years=years)


@router.get("/bars/{code}")
async def bars_detail(code: str, days: int = 120, type: str | None = None,
                      with_signals: bool = False, with_trades: bool = False):
    """某只标的的日线，供前端画 K 线图。

    读库优先；库里没有或已过期才联网补齐（走的是同一套持久化逻辑）。
    with_signals=true 附带 8 因子评分（行情页用）；
    with_trades=true 附带历史成交，用于在图上标出自己的买卖点。
    """
    from datetime import datetime, timedelta
    from backend.engine import bar_store
    from backend.engine.qbot_strategies import _fetch_daily_bars

    symbol = str(code).split(".")[0].zfill(6)
    days = max(20, min(days, 1200))
    itype = type or bar_store.guess_type(symbol)

    # 触发一次取数：命中库存就是纯读库，缺了才补今天那几根
    fetched = None
    try:
        fetched = _fetch_daily_bars(symbol, itype)
    except Exception as e:
        logger.warning("取 %s K线失败: %s", symbol, e)

    # 日历天要放宽，不然 120 个交易日只会取到 ~80 根
    start = (datetime.now() - timedelta(days=int(days * 1.6) + 30)).strftime("%Y-%m-%d")
    df = bar_store.load_bars(symbol, start=start)
    # 首选源熔断期间是跨源取数，跨源不写库（各家前复权基准不同），于是库里
    # 会比实际落后几天。图表该显示分析看到的那份 —— 否则图上停在 3 天前，
    # 而信号是按最新价给的，对不上。
    if fetched is not None and len(fetched):
        newest_fetched = str(fetched["date"].iloc[-1])
        if df is None or not len(df) or newest_fetched > str(df["date"].iloc[-1]):
            df = fetched[fetched["date"].astype(str) >= start]
    if df is None or len(df) == 0:
        raise HTTPException(404, f"{symbol} 暂无K线数据")

    df = df.tail(days)
    bars = [
        {
            "date": str(r["date"]),
            "open": float(r["open"]), "high": float(r["high"]),
            "low": float(r["low"]), "close": float(r["close"]),
            "volume": float(r["volume"]) if r.get("volume") == r.get("volume") else 0,
        }
        for _, r in df.iterrows()
    ]

    result = {"code": symbol, "name": _bar_name(symbol), "bars": bars,
              "count": len(bars), "instrument_type": itype}

    if with_signals:
        try:
            from backend.engine.qbot_strategies import evaluate_symbol
            ev = evaluate_symbol(symbol, instrument_type=itype)
            result["score"] = ev.get("score")
            result["signals"] = ev.get("signals", [])
        except Exception as e:
            logger.warning("评估 %s 失败: %s", symbol, e)

    if with_trades and bars:
        # 只保留落在图内的成交，图外的点画不上去
        lo, hi = bars[0]["date"], bars[-1]["date"]
        result["trades"] = [t for t in _bar_trades(symbol) if lo <= t["date"] <= hi]
    return result


def _bar_trades(symbol: str) -> list[dict]:
    """该标的的历史成交：实盘 MySQL transactions + 模拟 SQLite orders。"""
    out = []
    try:
        from backend.mysql_db import get_transactions
        for t in get_transactions(limit=5000):
            if str(t.get("stock_code", "")).split(".")[0].zfill(6) != symbol:
                continue
            out.append({
                "date": str(t.get("purchase_date"))[:10],
                "action": "sell" if str(t.get("trans_type", "")).lower().startswith("s") else "buy",
                "price": float(t.get("price") or 0),
                "quantity": int(t.get("quantity") or 0),
                "source": "实盘",
            })
    except Exception as e:
        logger.info("读取实盘成交失败 %s: %s", symbol, e)
    try:
        for o in storage.list_orders(limit=5000):
            if str(o.get("stock_code", "")).split(".")[0].zfill(6) != symbol:
                continue
            if o.get("status") != "filled":
                continue
            out.append({
                "date": str(o.get("filled_at") or o.get("created_at"))[:10],
                "action": "sell" if o.get("action") == "卖出" else "buy",
                "price": float(o.get("price") or 0),
                "quantity": int(o.get("quantity") or 0),
                "source": "模拟",
            })
    except Exception as e:
        logger.info("读取模拟成交失败 %s: %s", symbol, e)
    out = [t for t in out if t["date"] and t["price"] > 0]

    # 同一天同方向合并：图上一个日期只画一个点，否则完全重叠看不出有几笔
    merged: dict[tuple, dict] = {}
    for t in out:
        key = (t["date"], t["action"])
        m = merged.get(key)
        if m is None:
            merged[key] = {**t, "count": 1}
            continue
        qty = m["quantity"] + t["quantity"]
        if qty:                                  # 数量加权均价
            m["price"] = round((m["price"] * m["quantity"] + t["price"] * t["quantity"]) / qty, 4)
        m["quantity"] = qty
        m["count"] += 1
        if t["source"] not in m["source"]:
            m["source"] += "+" + t["source"]
    return sorted(merged.values(), key=lambda x: x["date"])


def _bar_name(symbol: str) -> str:
    """尽量给出标的名称：先看自选池，再看持仓，最后问行情。"""
    try:
        from backend.config import get_watchlist
        for w in get_watchlist():
            if str(w.get("code", "")).split(".")[0].zfill(6) == symbol:
                return w.get("name") or symbol
    except Exception:
        pass
    try:
        from backend.mysql_db import get_holdings
        for h in get_holdings():
            if str(h.get("stock_code", "")).zfill(6) == symbol:
                return h.get("stock_name") or symbol
    except Exception:
        pass
    try:
        from backend.feed import get_batch_quotes
        q = get_batch_quotes([symbol]).get(symbol) or {}
        return q.get("name") or symbol
    except Exception:
        return symbol
