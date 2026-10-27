"""把实盘建议和 MySQL 成交流水对上：哪条建议真的执行了。

`signals.exec_status` 以前只有模拟盘会写（`PaperEngine` 成交/拒单），实盘一律
是 None —— 复盘只能写一句「历史记录没有成交台账，无法判断是否真的成交」，可
实盘的人工下单就躺在 `transactions` 表里。

这里用「代码 + 方向 + 信号日（或之后 3 个自然日内）」做匹配：

- 一条流水只认一条建议，同一天同方向的第二条建议不会被重复算成已执行；
- 匹配窗口没走完的（刚发的建议）不判「未执行」，留着下一轮再看；
- 只读 MySQL、只写 SQLite 的 exec_status/exec_reason，不动任何交易。
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Optional

logger = logging.getLogger(__name__)

BUY, SELL = "买入", "卖出"
MATCH_WINDOW_DAYS = 3      # 信号日之后还认 3 个自然日（周五的建议周一才手动成交）
SETTLE_DAYS = 4            # 超过窗口 +1 天还没对上，才判「未执行」


def _norm(code) -> str:
    return str(code).split(".")[0].strip().zfill(6)


def _day(v) -> Optional[date]:
    s = str(v or "")[:10]
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None


def _direction(trans_type) -> Optional[str]:
    t = str(trans_type or "").strip().lower()
    if t.startswith("s"):
        return SELL
    if t.startswith("b"):
        return BUY
    return None


def match_signals(signals: list[dict], txs: list[dict]) -> list[tuple[int, str, str]]:
    """返回 [(signal_id, status, reason)]；对不上的不返回，由调用方判「还没走完窗口」。"""
    # 流水按 (代码, 方向) 排队，认一条少一条
    pool: dict[tuple[str, str], list[dict]] = {}
    for t in txs:
        code = _norm(t.get("stock_code"))
        d = _day(t.get("purchase_date"))
        side = _direction(t.get("trans_type"))
        if not code or d is None or side is None:
            continue
        pool.setdefault((code, side), []).append(
            {"date": d, "qty": int(t.get("quantity") or 0),
             "price": float(t.get("price") or 0), "id": t.get("id")})
    for rows in pool.values():
        rows.sort(key=lambda r: r["date"])

    out = []
    for s in sorted(signals, key=lambda x: str(x.get("created_at") or "")):
        side = s.get("action")
        if side not in (BUY, SELL):
            continue
        sid = s.get("id")
        day = _day(s.get("created_at"))
        if sid is None or day is None:
            continue
        rows = pool.get((_norm(s.get("stock_code")), side), [])
        hit = next((r for r in rows
                    if timedelta(0) <= (r["date"] - day) <= timedelta(days=MATCH_WINDOW_DAYS)), None)
        if hit is not None:
            rows.remove(hit)
            out.append((
                int(sid), "filled",
                f"MySQL 流水 {hit['date']} {hit['qty']} 股 @ {hit['price']}（自动对账）"))
    return out


def _is_actionable(s: dict) -> bool:
    """被风控拦下、或分析失败的「买入/卖出」根本不会下单，不该拿来对账。"""
    if s.get("passed_risk") in (0, "0", False):
        return False
    if str(s.get("decision_status") or "").find("风控拦截") >= 0:
        return False
    if str(s.get("decision_stage") or "") == "blocked":
        return False
    return True


def sync_real_executions(days: int = 45, dry_run: bool = False) -> dict:
    """把最近 `days` 天内还没判定执行状态的实盘建议对一遍账。"""
    from backend import mysql_db, storage

    cutoff = datetime.now().date() - timedelta(days=max(1, days))
    try:
        signals = [s for s in storage.list_signals(limit=3000, mode="real")
                   if s.get("exec_status") in (None, "not_executed")
                   and s.get("action") in (BUY, SELL)
                   and _is_actionable(s)
                   and (_day(s.get("created_at")) or cutoff) >= cutoff]
    except Exception as e:                     # SQLite 不可用不该拖垮复盘
        logger.warning("执行对账读信号失败: %s", e)
        return {"ok": False, "message": str(e)}
    if not signals:
        return {"ok": True, "checked": 0, "filled": 0, "unmatched": 0, "pending": 0}

    try:
        txs = mysql_db.get_transactions(limit=20000) or []
    except Exception as e:
        logger.warning("执行对账读流水失败: %s", e)
        return {"ok": False, "message": str(e), "checked": len(signals)}

    matched = match_signals(signals, txs)
    by_id = {sid: (status, reason) for sid, status, reason in matched}
    today = datetime.now().date()
    filled = unmatched = pending = 0
    for s in signals:
        sid = int(s["id"])
        if sid in by_id:
            status, reason = by_id[sid]
            filled += 1
        elif s.get("exec_status") == "not_executed":
            unmatched += 1
            continue                           # 调度器已按「只出建议」记过，等流水到了再升级
        elif today - (_day(s.get("created_at")) or today) > timedelta(days=SETTLE_DAYS):
            status, reason = "not_executed", "MySQL 流水里没有对应成交（自动对账）"
            unmatched += 1
        else:
            pending += 1
            continue                           # 窗口没走完，下一轮再说
        if not dry_run:
            try:
                storage.update_signal_execution(sid, status, reason)
            except Exception as e:
                logger.warning("写执行状态失败 id=%s: %s", sid, e)
    return {"ok": True, "checked": len(signals), "filled": filled,
            "unmatched": unmatched, "pending": pending}
