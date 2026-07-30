"""成交流水 vs 持仓 对账。

持仓和成交都是手工录入的，没有任何校验 —— 一处份数敲错，成本价、盈亏、
K线上的买卖点位置就全跟着错，而且很难自己发现。这里把两边对一遍。

只报能确定的问题。会因会计口径不同产生歧义的（部分卖出后的成本基础是
移动加权还是先进先出）一律不报，免得一堆假警报把真问题埋掉。
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime

logger = logging.getLogger(__name__)

AMOUNT_TOL = 1.0        # 金额比对容差（元），覆盖手续费与四舍五入
QTY_TOL = 0             # 份数必须完全一致


def _norm(code) -> str:
    return str(code).split(".")[0].zfill(6)


def _f(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def reconcile() -> dict:
    """返回对账结果：每只标的一行，加上问题清单。"""
    try:
        from backend.mysql_db import get_transactions, get_holdings
        txs = get_transactions(limit=20000)
        holdings = get_holdings()
    except Exception as e:
        logger.warning("对账读数失败: %s", e)
        return {"ok": False, "message": f"读取实盘数据失败：{e}"}

    by_code: dict[str, list[dict]] = defaultdict(list)
    for t in txs:
        by_code[_norm(t.get("stock_code"))].append(t)
    hold = {_norm(h.get("stock_code")): h for h in holdings}

    rows, issues = [], []
    for code in sorted(set(by_code) | set(hold)):
        row, found = _check_one(code, by_code.get(code, []), hold.get(code))
        rows.append(row)
        issues.extend(found)

    order = {"error": 0, "warn": 1}
    issues.sort(key=lambda x: (order.get(x["level"], 9), x["code"]))

    # 已清仓标的的买卖差额就是已实现盈亏，顺手汇总（系统别处看不到这个数）
    closed = [r for r in rows if r["realized"] is not None]
    unknown = [r["code"] for r in rows
               if r["realized"] is None and r["holding_qty"] == 0 and r["tx_count"]]
    return {
        "ok": True,
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "tx_count": len(txs),
        "holding_count": len(holdings),
        "rows": rows,
        "issues": issues,
        "error_count": sum(1 for i in issues if i["level"] == "error"),
        "warn_count": sum(1 for i in issues if i["level"] == "warn"),
        "realized_total": round(sum(r["realized"] for r in closed), 2),
        "realized_count": len(closed),
        # 数据有问题、算不出已实现盈亏的标的，必须点出来，不能默默漏掉
        "realized_unknown": unknown,
    }


def _check_one(code: str, txs: list[dict], h: dict | None):
    """单只标的对账。返回 (汇总行, 问题列表)。"""
    txs = sorted(txs, key=lambda t: (str(t.get("purchase_date")), t.get("id") or 0))
    name = (h or {}).get("stock_name") or ""
    issues = []

    qty = buy_qty = sell_qty = 0          # 份数是整数，别用浮点（会显示成 300.0）
    buy_amt = sell_amt = net_amt = 0.0
    oversold_at = None
    for t in txs:
        q = int(t.get("quantity") or 0)
        amt = _f(t.get("amount"))
        price = _f(t.get("price"))
        date = str(t.get("purchase_date"))[:10]
        name = name or (t.get("stock_name") or "")
        is_sell = str(t.get("trans_type", "")).lower().startswith("s")

        # ① 单价 × 份数 应等于金额 —— 对不上就是这条记录本身敲错了
        if q and price and abs(price * q - amt) > max(AMOUNT_TOL, amt * 0.005):
            issues.append(_issue(
                code, name, "error", "金额与单价份数不符",
                f"{date} {'卖出' if is_sell else '买入'} {q} 份 × {price} = "
                f"{round(price * q, 2)}，但记录金额是 {amt}",
                tx_id=t.get("id"), date=date))

        if is_sell:
            qty -= q
            sell_qty += q
            sell_amt += amt
            net_amt -= amt
            if qty < -QTY_TOL and oversold_at is None:
                oversold_at = (date, q, qty)
        else:
            qty += q
            buy_qty += q
            buy_amt += amt
            net_amt += amt

    # ② 任一时点卖出量超过持有量 —— A股不能做空，必然是记录错了
    if oversold_at:
        date, q, neg = oversold_at
        issues.append(_issue(
            code, name, "error", "卖出超过持有",
            f"{date} 卖出 {q} 份后净持仓变成 {neg} 份。"
            f"累计买入 {buy_qty} 份、累计卖出 {sell_qty} 份，"
            f"份数或单价可能有一条记错了", date=date))

    hq = int((h or {}).get("count") or 0)
    hc = _f((h or {}).get("cost_amount"))
    ha = _f((h or {}).get("avg_cost"))

    # ③ 流水推算的净持仓 与 持仓表 不一致
    if qty != hq:
        issues.append(_issue(
            code, name, "error", "净持仓与流水不符",
            f"流水推算 {qty} 份（买 {buy_qty} / 卖 {sell_qty}），"
            f"持仓表记的是 {hq} 份"))

    # ④ 从未卖出过的标的，成本额必须等于累计买入额（这种情况没有口径歧义）
    if txs and sell_qty == 0 and hq > 0 and abs(buy_amt - hc) > AMOUNT_TOL:
        issues.append(_issue(
            code, name, "warn", "成本额与买入额不符",
            f"累计买入 {round(buy_amt, 2)} 元，持仓表成本额 {hc} 元"
            f"（该标的没有卖出记录，两者应当相等）"))

    # ⑤ 成本价 × 份数 应等于成本额
    if hq and ha and abs(ha * hq - hc) > max(AMOUNT_TOL, hc * 0.005):
        issues.append(_issue(
            code, name, "warn", "持仓表内部不一致",
            f"成本价 {ha} × {hq} 份 = {round(ha * hq, 2)}，"
            f"但成本额记的是 {hc}"))

    # ⑥ 有持仓却没有任何流水
    if hq > 0 and not txs:
        issues.append(_issue(
            code, name, "warn", "持仓没有对应流水",
            f"持仓 {hq} 份，但成交流水里没有这只标的的任何记录"))

    # ⑦ 同日同向、份数金额完全相同 —— 疑似重复录入
    seen: dict[tuple, list] = defaultdict(list)
    for t in txs:
        seen[(str(t.get("purchase_date"))[:10], str(t.get("trans_type")),
              int(t.get("quantity") or 0), round(_f(t.get("amount")), 2))].append(t.get("id"))
    for (date, tt, q, amt), ids in seen.items():
        if len(ids) > 1:
            issues.append(_issue(
                code, name, "warn", "疑似重复录入",
                f"{date} 有 {len(ids)} 条完全相同的{'卖出' if tt.startswith('s') else '买入'}"
                f"记录（{q} 份 / {amt} 元，id={ids}）。确认是分两笔真实成交还是录重了",
                date=date))

    return ({
        "code": code, "name": name,
        "tx_count": len(txs),
        "buy_qty": buy_qty, "sell_qty": sell_qty,
        "tx_qty": qty, "holding_qty": hq,
        "buy_amount": round(buy_amt, 2), "sell_amount": round(sell_amt, 2),
        "net_amount": round(net_amt, 2),
        "holding_cost": hc, "avg_cost": ha,
        "closed": qty == 0 and hq == 0,
        # 已清仓的标的，买卖差额就是已实现盈亏
        "realized": round(sell_amt - buy_amt, 2) if (qty == 0 and hq == 0 and txs) else None,
        "status": "error" if any(i["code"] == code and i["level"] == "error" for i in issues)
                  else ("warn" if issues else "ok"),
    }, issues)


def _issue(code, name, level, kind, detail, **extra):
    return {"code": code, "name": name, "level": level,
            "type": kind, "detail": detail, **extra}
