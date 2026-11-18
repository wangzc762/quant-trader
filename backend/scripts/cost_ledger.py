"""成本台账：把 walk-forward 的 orders 折成闭环交易，算清毛收益 / 成本 / 净收益。

为什么需要它
------------
`backtest_walk_forward.py --orders` 写出的 JSONL 只有成交明细（价格、数量、
佣金、印花税），没有 `pnl`。只看毛收益会高估策略，因为费用是逐笔扣的；只看
净收益又说不清「钱被谁吃掉了」。本脚本把每段 orders 按同代码 FIFO 配成
「一买一卖」的闭环，逐笔给出毛收益、成本、净收益，再按买入金额和持有天数
分桶，回答「哪一档交易最不划算」。

输入格式
--------
每行一个 JSON 对象（`backtest_walk_forward.py --orders` 的原样产物）::

    {"label": "2023-01-01_2023-04-01", "orders": [
        {"date": "2023-01-05", "code": "000729", "action": "买入",
         "price": 9.63, "quantity": 100, "amount": 963.0,
         "commission": 5.0, "stamp_duty": 0, ...},
        ...
    ]}

- `action` 是中文：**含「买」是买入、含「卖」是卖出**（不做等号比较）；
- `amount` 是成交金额（不含费用），本脚本不依赖它，统一按
  `price * quantity` 重算，部分卖出时才能按数量比例摊分；
- `commission` + `stamp_duty` 是该笔费用（元），缺省按 0 计。

口径
----
- **FIFO**：同一段内按代码各自排队，一笔卖出平掉同代码最早的买入。买入
  300 股、卖出 200 股时，只闭环 200 股，剩下的 100 股继续排队；
- **费用摊分**：买入腿费用按 `本次匹配数量 / 该笔买入原始数量` 摊分，卖出
  腿费用按 `本次匹配数量 / 该笔卖出数量` 摊分。因此一笔买入被拆成多次卖出
  时，各次摊到的买入费用之和等于原始买入费用；
- **notional**：买入腿金额（`买入价 × 匹配数量`），是 `cost_rate` 的分母；
- **cost**：买入腿摊分费用 + 卖出腿摊分费用；**net** = gross - cost。金额统一
  保留两位小数，`net` 由已舍入的 gross / cost 相减，保证逐笔与汇总都能对平；
- **hold_days**：卖出日 - 买入日（自然日）；
- **孤儿卖单**：段内同代码找不到买入腿（例如段初已有持仓），整笔跳过并记
  `skipped_orphan_sell`，绝不虚构买入价 —— 否则费用会重复计、样本数会虚高。
  卖单数量大于可用买入时，能配的部分照常配对，剩余部分记一次孤儿；
- **分段独立**：每行 JSONL 是一段，FIFO 队列在段首清空。上一段没卖出的
  买入不会和下一段的卖单配对（两段的 label 不同，混配会让归因失真）；
- **坏数据降级不抛栈**：缺 code / 数量 ≤0 / 日期不可解析 / 价格非数值 /
  认不出买卖方向 → `skipped_bad_order`；价格字段缺失或为空 →
  `skipped_no_price`。段末仍未卖出的买入不进 trades，也不计为坏单。

分桶
----
- 左闭右开：`500` 落进 `[500,700)`，`1300` 落进 `[1300,inf)`；
- `edges` 的每个值都是**下界**，最后一个下界开启无上界桶（`hi=None`）。默认
  `(0,500,700,900,1100,1300)` 产生 6 个桶；
- 空桶保留（`n=0`、数值为 `None`），报告里显示 `-`，不会因为没样本就消失；
- `gross_per_trade = gross / n`，`cost_rate = cost / notional`；
- 持有天数桶额外给 `gross_pct_mean`：`(sell_price / buy_price - 1) * 100` 的
  均值，百分数。

分层
----
`load_orders` / `summarize` / `bucket_by_notional` / `bucket_by_hold` /
`format_report` 都是纯函数（除 `load_orders` 读文件外不碰 IO）。CLI 只负责
解析参数、打印文本或 JSON。**不 import backend**，只用标准库，测试不需要
Mongo / 行情库 / docker。

跑法
----
    python -m backend.scripts.cost_ledger --orders wf_orders.jsonl
    python -m backend.scripts.cost_ledger --orders wf_orders.jsonl --json
    python -m backend.scripts.cost_ledger --orders wf_orders.jsonl \\
        --edges-notional 0,300,600,1000 --edges-hold 0,10,30,60

退出码：0 正常（gross 为正为负都是结论）；2 文件不存在 / JSONL 解析失败 /
参数非法。错误只打一行中文到 stderr，不抛栈。
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import deque
from datetime import datetime

# 买入金额分桶的默认下界；最后一个 1300 开启 [1300, inf)。
DEFAULT_NOTIONAL_EDGES = (0, 500, 700, 900, 1100, 1300)
# 持有天数分桶的默认下界；最后一个 90 开启 [90, inf)。
DEFAULT_HOLD_EDGES = (0, 15, 30, 45, 60, 90)

# 数量比较的容差：JSON 里的数量是整数，但历史数据里可能出现 100.0000001。
_QTY_TOL = 1e-9


# ── 小工具：脏数据一律降级，不抛异常 ────────────────────────────────────────

def _text(value) -> str:
    """转字符串并去首尾空白；None 变空串（不写 "None"）。"""
    return "" if value is None else str(value).strip()


def _num(value):
    """转 float；None / 布尔 / 不可转 / NaN / inf 退回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:                     # NaN
        return None
    if number in (float("inf"), float("-inf")):
        return None
    return number


def _money(value):
    """金额统一两位小数；顺带把 -0.0 归一成 0.0。"""
    number = round(float(value) + 0.0, 2)
    return 0.0 if number == 0 else number


def _display_qty(value):
    """数量的显示形式：整数不带小数点，非整数保留 float。"""
    number = _num(value)
    if number is None:
        return 0
    return int(number) if number.is_integer() else number


def _parse_date(value):
    """ISO 日期（可带时间）→ date；解析不了返回 None。"""
    text = _text(value)
    if len(text) < 10:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _side(order) -> str | None:
    """动作归一成 "buy" / "sell"；含「买」优先于含「卖」，认不出返回 None。"""
    text = _text(order.get("action"))
    if "买" in text:
        return "buy"
    if "卖" in text:
        return "sell"
    return None


def _price(order):
    """取价格并分类：("ok", 价格) / ("missing", None) / ("bad", None)。

    字段缺失或空串算 missing（`skipped_no_price`）；非数值、≤0、NaN/inf 算
    bad（`skipped_bad_order`）。这样「没有价格」和「价格写坏了」两本账分开，
    事后能看出是数据不全还是字段类型错了。
    """
    raw = order.get("price")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return "missing", None
    price = _num(raw)
    if price is None or price <= 0:
        return "bad", None
    return "ok", price


def _quantity(value):
    """数量：必须是正数；缺失 / 非数值 / ≤0 返回 None。"""
    number = _num(value)
    if number is None or number <= 0:
        return None
    return number


def _fees(order) -> float:
    """一笔订单的总费用（佣金 + 印花税）；缺字段 / 脏值按 0，负数不算。"""
    total = 0.0
    for key in ("commission", "stamp_duty"):
        number = _num(order.get(key))
        if number is not None and number > 0:
            total += number
    return total


# ── 纯函数：FIFO 配对 ──────────────────────────────────────────────────────

def _pair_segment(label: str, orders, stats: dict, trades: list[dict]) -> None:
    """把一段 orders 配成闭环 trade，追加进 trades 并就地累加 stats。

    `stats["orders"]` 统计输入的**全部**条目（含坏行），这样
    `orders = 已配对 + 未平仓 + 跳过` 能对得上；`trades` 只在卖出腿成交时
    追加，买入没等到卖出的留在队列里自然丢弃。
    """
    lots: dict[str, deque] = {}

    for raw in orders:
        stats["orders"] += 1

        if not isinstance(raw, dict):
            stats["skipped_bad_order"] += 1
            continue

        side = _side(raw)
        if side is None:
            stats["skipped_bad_order"] += 1
            continue

        code = _text(raw.get("code"))
        if not code:
            stats["skipped_bad_order"] += 1
            continue

        day = _parse_date(raw.get("date"))
        if day is None:
            stats["skipped_bad_order"] += 1
            continue

        price_status, price = _price(raw)
        if price_status == "missing":
            stats["skipped_no_price"] += 1
            continue
        if price_status != "ok":
            stats["skipped_bad_order"] += 1
            continue

        qty = _quantity(raw.get("quantity"))
        if qty is None:
            stats["skipped_bad_order"] += 1
            continue

        if side == "buy":
            lots.setdefault(code, deque()).append({
                "date": _text(raw.get("date"))[:10],
                "day": day,
                "price": price,
                "qty": qty,
                "remaining": qty,
                "fee": _fees(raw),
            })
            continue

        queue = lots.get(code)
        if not queue:
            stats["skipped_orphan_sell"] += 1
            continue

        sell_fee = _fees(raw)
        remaining = qty
        while remaining > _QTY_TOL and queue:
            lot = queue[0]
            if lot["remaining"] <= _QTY_TOL:
                queue.popleft()
                continue

            take = min(remaining, lot["remaining"])
            buy_fee_share = lot["fee"] * take / lot["qty"]
            sell_fee_share = sell_fee * take / qty
            gross_raw = (price - lot["price"]) * take
            gross = _money(gross_raw)
            cost = _money(buy_fee_share + sell_fee_share)
            trades.append({
                "label": label,
                "code": code,
                "buy_date": lot["date"],
                "sell_date": _text(raw.get("date"))[:10],
                "hold_days": (day - lot["day"]).days,
                "qty": _display_qty(take),
                "buy_price": lot["price"],
                "sell_price": price,
                "notional": _money(lot["price"] * take),
                "gross": gross,
                "cost": cost,
                "net": _money(gross - cost),
            })

            lot["remaining"] -= take
            remaining -= take
            if lot["remaining"] <= _QTY_TOL:
                queue.popleft()

        if remaining > _QTY_TOL:
            # 卖单数量超过可配买入：能配的已经配了，剩余部分算一次孤儿。
            stats["skipped_orphan_sell"] += 1


def load_orders(path):
    """读 `backtest_walk_forward.py --orders` 的 JSONL，返回 `(trades, stats)`。

    `trades` 每条是闭环成交（键顺序固定）::

        {"label", "code", "buy_date", "sell_date", "hold_days", "qty",
         "buy_price", "sell_price", "notional", "gross", "cost", "net"}

    `stats` 恒定含
    `{"segments", "orders", "trades", "skipped_orphan_sell",
    "skipped_bad_order", "skipped_no_price"}`。

    空行跳过；某行不是合法 JSON、不是对象、或没有 `orders` 列表时抛
    `ValueError`（文件坏了要当场报错，不能悄悄当成「这段没成交」）。单条
    order 坏掉只计数，不中断整份报告。
    """
    trades: list[dict] = []
    stats = {
        "segments": 0,
        "orders": 0,
        "trades": 0,
        "skipped_orphan_sell": 0,
        "skipped_bad_order": 0,
        "skipped_no_price": 0,
    }

    with open(path, "r", encoding="utf-8-sig") as handle:
        for lineno, line in enumerate(handle, 1):
            text = line.strip()
            if not text:
                continue
            try:
                payload = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"第 {lineno} 行不是合法 JSON：{exc.msg}") from exc
            if not isinstance(payload, dict):
                raise ValueError(f"第 {lineno} 行不是 JSON 对象")
            orders = payload.get("orders")
            if not isinstance(orders, list):
                raise ValueError(f"第 {lineno} 行缺少 orders 列表")

            stats["segments"] += 1
            _pair_segment(_text(payload.get("label")), orders, stats, trades)

    stats["trades"] = len(trades)
    return trades, stats


# ── 纯函数：汇总 / 分桶 ────────────────────────────────────────────────────

def summarize(trades) -> dict:
    """汇总闭环成交，返回成本结构。

    `{"n", "gross", "cost", "net", "cost_share",
    "cost_per_trade_median", "cost_rate_median", "gross_win_rate"}`：

    - `cost_share = cost / gross`，**gross ≤ 0 时为 None**（负毛收益下这个
      比例没有经济含义，不能拿绝对值凑一个数）；
    - `cost_per_trade_median`：每笔 cost 的中位数（元，两位小数）；
    - `cost_rate_median`：每笔 `cost / notional` 的中位数（比例，不是百分数）；
    - `gross_win_rate`：`gross > 0` 的占比（0~1）；没有成交时为 None。
    """
    items = [trade for trade in (trades or ()) if isinstance(trade, dict)]
    n = len(items)
    gross = _money(sum(_num(trade.get("gross")) or 0.0 for trade in items))
    cost = _money(sum(_num(trade.get("cost")) or 0.0 for trade in items))
    net = _money(gross - cost)

    cost_share = (cost / gross) if gross > 0 else None

    per_trade = [(_num(trade.get("cost")) or 0.0) for trade in items]
    cost_per_trade_median = _money(statistics.median(per_trade)) if items else None

    rates = []
    for trade in items:
        notional = _num(trade.get("notional"))
        trade_cost = _num(trade.get("cost"))
        if notional is not None and notional > 0 and trade_cost is not None:
            rates.append(trade_cost / notional)
    cost_rate_median = statistics.median(rates) if rates else None

    gross_win_rate = (
        sum(1 for trade in items if (_num(trade.get("gross")) or 0.0) > 0) / n
        if n else None
    )

    return {
        "n": n,
        "gross": gross,
        "cost": cost,
        "net": net,
        "cost_share": cost_share,
        "cost_per_trade_median": cost_per_trade_median,
        "cost_rate_median": cost_rate_median,
        "gross_win_rate": gross_win_rate,
    }


def _edge_int(value) -> int:
    """分桶边界必须是整数（允许 500.0 这种整数值的 float）。"""
    if isinstance(value, bool):
        raise ValueError(f"edges 必须是整数，收到 {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    raise ValueError(f"edges 必须是整数，收到 {value!r}")


def _check_edges(edges) -> tuple[int, ...]:
    """校验分桶下界：至少两个、严格递增；否则抛 ValueError。"""
    try:
        values = tuple(_edge_int(edge) for edge in edges)
    except TypeError:
        raise ValueError("edges 必须是整数序列") from None
    if len(values) < 2:
        raise ValueError("edges 至少要两个边界")
    if any(right <= left for left, right in zip(values, values[1:])):
        raise ValueError(f"edges 必须严格递增，收到 {values!r}")
    return values


def _bucket_index(value, bounds) -> int | None:
    """左闭右开定位：返回桶下标；小于首个下界返回 None。"""
    for index, low in enumerate(bounds):
        high = bounds[index + 1] if index + 1 < len(bounds) else None
        if value >= low and (high is None or value < high):
            return index
    return None


def _empty_slot() -> dict:
    return {"n": 0, "gross": 0.0, "cost": 0.0, "notional": 0.0, "gross_pct": []}


def _bucket_rows(trades, edges, value_of, with_gross_pct=False) -> list[dict]:
    """按 `edges` 分桶的公共实现；`value_of(trade)` 返回 None 时跳过该笔。"""
    bounds = _check_edges(edges)
    slots = [_empty_slot() for _ in bounds]

    for trade in trades or ():
        if not isinstance(trade, dict):
            continue
        value = _num(value_of(trade))
        if value is None:
            continue
        index = _bucket_index(value, bounds)
        if index is None:
            continue
        slot = slots[index]
        slot["n"] += 1
        slot["gross"] += _num(trade.get("gross")) or 0.0
        slot["cost"] += _num(trade.get("cost")) or 0.0
        slot["notional"] += _num(trade.get("notional")) or 0.0
        if with_gross_pct:
            buy_price = _num(trade.get("buy_price"))
            sell_price = _num(trade.get("sell_price"))
            if buy_price is not None and buy_price > 0 and sell_price is not None:
                slot["gross_pct"].append((sell_price / buy_price - 1.0) * 100.0)

    rows = []
    for index, low in enumerate(bounds):
        high = bounds[index + 1] if index + 1 < len(bounds) else None
        slot = slots[index]
        n = slot["n"]
        if n:
            gross = _money(slot["gross"])
            cost = _money(slot["cost"])
            net = _money(gross - cost)
            gross_per_trade = _money(gross / n)
            cost_rate = (cost / slot["notional"]) if slot["notional"] > 0 else None
            gross_pct_mean = (round(sum(slot["gross_pct"]) / len(slot["gross_pct"]), 2)
                              if slot["gross_pct"] else None)
        else:
            gross = cost = net = gross_per_trade = None
            cost_rate = None
            gross_pct_mean = None

        row = {
            "lo": low,
            "hi": high,
            "n": n,
            "gross": gross,
            "cost": cost,
            "net": net,
            "gross_per_trade": gross_per_trade,
            "cost_rate": cost_rate,
        }
        if with_gross_pct:
            row["gross_pct_mean"] = gross_pct_mean
        rows.append(row)
    return rows


def bucket_by_notional(trades, edges=DEFAULT_NOTIONAL_EDGES) -> list[dict]:
    """按买入腿金额分桶。

    每桶 `{"lo", "hi", "n", "gross", "cost", "net", "gross_per_trade",
    "cost_rate"}`；`hi=None` 是最后一个无上界桶。左闭右开，空桶保留
    （`n=0`，其余数值 None）。`cost_rate = 桶内 cost 之和 / notional 之和`。
    """
    return _bucket_rows(trades, edges, lambda trade: trade.get("notional"))


def bucket_by_hold(trades, edges=DEFAULT_HOLD_EDGES) -> list[dict]:
    """按持有自然日分桶，字段与 `bucket_by_notional` 相同，另加
    `gross_pct_mean`（`(sell_price / buy_price - 1) * 100` 的均值，百分数）。

    `gross_pct` 只看价格，不含费用；买卖价缺失或 ≤0 的成交不参与该均值，
    但仍计入笔数 / 金额。
    """
    return _bucket_rows(trades, edges,
                        lambda trade: trade.get("hold_days"),
                        with_gross_pct=True)


# ── 人可读输出 ──────────────────────────────────────────────────────────────

def _fmt_int(value) -> str:
    number = _num(value)
    return "-" if number is None else str(int(number))


def _fmt_money(value) -> str:
    """金额：两位小数；None / 非数值写 `-`。"""
    number = _num(value)
    if number is None:
        return "-"
    return f"{_money(number):.2f}"


def _fmt_ratio_pct(value) -> str:
    """0~1 的比例 → `12.34%`；None 写 `-`。"""
    number = _num(value)
    if number is None:
        return "-"
    return f"{number * 100.0:.2f}%"


def _fmt_pct(value) -> str:
    """已经是百分数的值 → `9.03%`；None 写 `-`。"""
    number = _num(value)
    if number is None:
        return "-"
    return f"{number:.2f}%"


def _fmt_edge(value) -> str:
    """桶边界：整数不带小数点。"""
    number = _num(value)
    if number is None:
        return "?"
    return str(int(number)) if number.is_integer() else f"{number:g}"


def _fmt_range(lo, hi) -> str:
    """左闭右开区间：`[500,700)` / `[1300,inf)`。"""
    return f"[{_fmt_edge(lo)},{'inf' if hi is None else _fmt_edge(hi)})"


def _render_table(headers, widths, rows) -> list[str]:
    """定宽 ASCII 表；内容超宽也不截断（宁可边界多一格，不丢数字）。"""
    def line(cells) -> str:
        return "| " + " | ".join(
            str(cell).ljust(widths[index]) for index, cell in enumerate(cells)
        ) + " |"

    border = "+" + "+".join("-" * (width + 2) for width in widths) + "+"
    lines = [border, line(headers), border]
    lines.extend(line(row) for row in rows)
    lines.append(border)
    return lines


def format_report(summary, notional_buckets, hold_buckets, stats) -> str:
    """三段文本表：汇总（含跳过计数）、按买入金额、按持有天数。

    第一行固定是 `segments=… trades=…`。列宽写死、边框纯 ASCII，中文不参与
    对齐。`None` 一律显示 `-`（`cost_share` 在 gross ≤ 0 时就是 None），输出
    里不会出现 `None` / `nan` 字样。
    """
    summary = summary if isinstance(summary, dict) else {}
    stats = stats if isinstance(stats, dict) else {}
    notional_buckets = list(notional_buckets or ())
    hold_buckets = list(hold_buckets or ())

    lines = [
        f"segments={_fmt_int(stats.get('segments'))} "
        f"trades={_fmt_int(stats.get('trades'))}",
        "",
        "summary",
    ]

    summary_rows = [
        ("segments", _fmt_int(stats.get("segments"))),
        ("orders", _fmt_int(stats.get("orders"))),
        ("trades", _fmt_int(stats.get("trades"))),
        ("skipped_orphan_sell", _fmt_int(stats.get("skipped_orphan_sell"))),
        ("skipped_bad_order", _fmt_int(stats.get("skipped_bad_order"))),
        ("skipped_no_price", _fmt_int(stats.get("skipped_no_price"))),
        ("gross", _fmt_money(summary.get("gross"))),
        ("cost", _fmt_money(summary.get("cost"))),
        ("net", _fmt_money(summary.get("net"))),
        ("cost_share", _fmt_ratio_pct(summary.get("cost_share"))),
        ("cost_per_trade_median",
         _fmt_money(summary.get("cost_per_trade_median"))),
        ("cost_rate_median", _fmt_ratio_pct(summary.get("cost_rate_median"))),
        ("gross_win_rate", _fmt_ratio_pct(summary.get("gross_win_rate"))),
    ]
    lines.extend(_render_table(("field", "value"), (24, 14), summary_rows))

    lines.extend(["", "by buy notional"])
    notional_rows = [[
        _fmt_range(bucket.get("lo"), bucket.get("hi")),
        _fmt_int(bucket.get("n")),
        _fmt_money(bucket.get("gross")),
        _fmt_money(bucket.get("cost")),
        _fmt_money(bucket.get("net")),
        _fmt_money(bucket.get("gross_per_trade")),
        _fmt_ratio_pct(bucket.get("cost_rate")),
    ] for bucket in notional_buckets]
    lines.extend(_render_table(
        ("bucket", "n", "gross", "cost", "net", "gross/trade", "cost_rate"),
        (14, 6, 14, 14, 14, 16, 11), notional_rows))

    lines.extend(["", "by hold days"])
    hold_rows = [[
        _fmt_range(bucket.get("lo"), bucket.get("hi")),
        _fmt_int(bucket.get("n")),
        _fmt_money(bucket.get("gross")),
        _fmt_money(bucket.get("cost")),
        _fmt_money(bucket.get("net")),
        _fmt_money(bucket.get("gross_per_trade")),
        _fmt_ratio_pct(bucket.get("cost_rate")),
        _fmt_pct(bucket.get("gross_pct_mean")),
    ] for bucket in hold_buckets]
    lines.extend(_render_table(
        ("bucket", "n", "gross", "cost", "net", "gross/trade", "cost_rate",
         "gross_pct_mean"),
        (14, 6, 14, 14, 14, 16, 11, 16), hold_rows))
    return "\n".join(lines)


# ── CLI ─────────────────────────────────────────────────────────────────────

def _parse_edges(text, default):
    """`"0,500,700"` → `(0, 500, 700)`；None 用默认值；非法抛 ValueError。"""
    if text is None:
        return default
    parts = [part.strip() for part in str(text).split(",")]
    if not parts or any(not part for part in parts):
        raise ValueError(f"edges 不能有空值：{text!r}")
    values = []
    for part in parts:
        try:
            values.append(int(part))
        except ValueError:
            raise ValueError(f"edges 必须是逗号分隔的整数：{text!r}") from None
    return tuple(values)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.cost_ledger",
        description="把 walk-forward orders 折成闭环交易，统计毛收益 / 成本 / 净收益。",
        epilog=("示例：python -m backend.scripts.cost_ledger "
                "--orders wf_orders.jsonl --json"),
    )
    parser.add_argument("--orders", required=True, metavar="PATH",
                        help="backtest_walk_forward.py --orders 写出的 JSONL")
    parser.add_argument("--json", action="store_true",
                        help="输出 JSON（stats / summary / by_notional / by_hold）")
    parser.add_argument("--edges-notional", default=None, metavar="INTS",
                        help="买入金额分桶下界，逗号分隔整数（默认 0,500,700,900,1100,1300）")
    parser.add_argument("--edges-hold", default=None, metavar="INTS",
                        help="持有天数分桶下界，逗号分隔整数（默认 0,15,30,45,60,90）")
    return parser


def main(argv=None) -> int:
    """CLI 入口：返回退出码（0 正常；2 参数 / 文件 / 解析错误）。"""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:                # argparse 的 --help / 参数错
        return int(exc.code or 0)

    try:
        notional_edges = _parse_edges(args.edges_notional, DEFAULT_NOTIONAL_EDGES)
        hold_edges = _parse_edges(args.edges_hold, DEFAULT_HOLD_EDGES)
        _check_edges(notional_edges)
        _check_edges(hold_edges)
        trades, stats = load_orders(args.orders)
    except (OSError, ValueError) as exc:
        print(f"[cost_ledger] {exc}", file=sys.stderr)
        return 2

    summary = summarize(trades)
    notional_buckets = bucket_by_notional(trades, notional_edges)
    hold_buckets = bucket_by_hold(trades, hold_edges)

    if args.json:
        payload = {
            "stats": stats,
            "summary": summary,
            "by_notional": notional_buckets,
            "by_hold": hold_buckets,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(format_report(summary, notional_buckets, hold_buckets, stats))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
