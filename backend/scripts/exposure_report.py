"""成交流水 → 每段「实际投入比例」报表（成本法口径，只读离线脚本）。

要回答的问题
------------
回测有两套口径在比：现行规则（逐日选股 + 止损止盈，由
``backtest_walk_forward.py --out`` / ``--orders`` 写成 JSONL）与静态篮子
（``basket_replay.py``，几乎始终满仓）。「篮子收益更高」里有多少只是
「仓位更高」，靠肉眼看成交明细推不出来。本脚本把成交流水推成每天的现金
与持仓成本，让「暴露」变成一个可测的数：

    ratio = invested_cost / (invested_cost + cash)

口径：成本法，不是市值法
------------------------
``invested_cost`` 是**持仓成本**（买入金额累加、卖出按数量比例减记），
**不按收盘价重估**。因此：

- 持仓有浮盈时，市值 > 成本 → ``ratio`` 偏低，**低估**实际投入比例；
- 持仓有浮亏时，市值 < 成本 → ``ratio`` 偏高，**高估**实际投入比例。

这张表只能横向回答「两套口径谁更满仓」，不能当成「当前市值仓位」。
要做市值口径得再给一份逐日收盘价，那是另一个脚本的事。

记账规则（逐笔，按交易日推演）
------------------------------
- 起点 ``cash = initial_cash``（默认 5600，与 ``basket_replay`` 的现金口径
  一致）。
- **买入**：``cash -= amount + commission + stamp_duty``；
  ``cost_basis[code] += amount``。
- **卖出**：``cash += amount - commission - stamp_duty``；成本按**加权平均**
  减记：``avg = cost_basis[code] / holdings[code]``，
  ``cost_basis[code] -= avg * 卖出数量``；卖光后该 code 从字典里移除。
- 同一只多次买入时 ``cost_basis`` 自然累加成总成本（等价于加权平均成本法），
  不再单独存「每股成本」。
- ``amount``（成交金额）优先用订单里的 ``amount``；缺失或非正数时退回
  ``price * quantity``。费用缺失按 0；``commission`` / ``stamp_duty`` 都没有
  时，把 ``fee`` 当总费用。
- ``invested_cost = sum(cost_basis.values())``，即**所有持仓的成本合计**；
  分母 ``invested_cost + cash <= 0`` 时 ``ratio`` 记 ``None``（不是 0 ——
  「没投入」和「算不出来」必须能区分）。
- 只输出**有成交的日子**的一行日终快照；同一交易日的日内先后不可见。

数据形状（必须容错）
--------------------
``--orders`` 指向的 JSONL，一行一个窗口：

    {"label": "2024-01-01_2024-04-01", "orders": [{...}, {...}]}

订单 dict 的键在不同版本略有差异，本脚本全部兼容：

- 方向：``action`` 优先，其次 ``side`` / ``direction``；取值中文
  ``"买入"`` / ``"卖出"``（生产流水就是这个）或英文 ``buy`` / ``sell``
  （大小写不敏感，``b`` / ``s`` 也认）。
- 日期：``date``，接受 ``YYYY-MM-DD``、``YYYY-MM-DD HH:MM:SS``、
  ``YYYY-MM-DDTHH:MM:SS``、``YYYY/MM/DD`` 以及 ``date`` / ``datetime``
  对象；统一归一到自然日。
- 数量：``quantity`` 优先，其次 ``qty``；必须为正数。
- 价格：``price``，必须为正数。
- 可选：``amount``（成交金额）、``commission``、``stamp_duty``、``fee``、
  ``pnl``（本脚本不读 pnl，浮盈不参与成本法）。
- 缺 ``date`` / ``code`` / ``price`` / ``quantity``，或方向认不出来的订单
  直接跳过并计数（``load_orders`` 的 ``skipped_orders``），绝不抛异常。

同一交易日的先后顺序
--------------------
按 ``(日期, 买入在前卖出在后, 输入序号)`` 稳定排序：日期升序；同一天先记
买入、再记卖出（日频数据还原不了日内时点，先买后卖才可能有持仓可减），
同方向内部保持输入顺序。**注意**：如果真实流水某天是先卖后买，本脚本会把
买入提到前面；由于只记日终快照，两者对当天的现金/成本合计通常没有差别。

异常数据的兜底
--------------
- 卖出时该 code 没有持仓（卖空 / 重复卖出）：跳过该笔，不凭空造钱。
- 卖出数量大于持仓（拆股 / 数据错位）：按持仓上限成交，成交金额按比例
  折算，费用照记 —— 宁可少算成交额，也不让现金凭空变多。

函数
----
``load_orders(path)``
    读 JSONL → ``list[dict]``（每项 ``{"label", "orders"}``）。坏行（JSON
    解析失败 / 不是对象 / ``orders`` 不是列表）跳过并计入返回值的
    ``skipped``；坏订单计入 ``skipped_orders``。返回值是 ``OrderRecords``
    （``list`` 的子类，因此 ``isinstance(x, list)`` 成立），两个计数挂在
    属性上。文件不存在 / 读不了时抛 ``OSError``，由 ``main`` 兜成退出码 1。
``position_flow(orders, initial_cash=5600)``
    逐笔推演现金与持仓成本，每个**有成交的日子**输出一行
    ``{"date", "cash", "invested_cost", "ratio", "buys", "sells"}``
    （``buys`` / ``sells`` 是当天成交笔数，供 ``summarize`` 汇总）。
    数值保留 6 位小数。
``summarize(flows)``
    汇总成 ``{"days", "ratio_mean", "ratio_min", "ratio_max", "cash_mean",
    "buys", "sells"}``；空输入全 0 / ``None``，不抛异常。
``build_report(records, *, initial_cash, field="ratio")``
    对每个 label 跑 ``position_flow`` + ``summarize``，返回
    ``{"base": {"initial_cash", "field"}, "rows": [...]}``，``rows`` 按 label
    升序。``field`` 目前只支持 ``"ratio"``（保留参数，将来加市值口径时行键
    不必改）；传别的值抛 ``ValueError``。
``format_report(report)``
    定宽 ASCII 表：``label / days / inv_mean / inv_min / inv_max /
    cash_mean / buys / sells``；百分比两位小数、金额两位小数、缺失打
    ``n/a``；每行宽度 <= 100。
``main(argv=None)``
    CLI 入口，返回退出码。

用法
----
    python -m backend.scripts.exposure_report --orders wf_orders.jsonl
    python -m backend.scripts.exposure_report --orders wf_orders.jsonl \\
        --initial-cash 5600 --json exposure.json
    python -m backend.scripts.exposure_report --orders wf_orders.jsonl \\
        --label-filter 2024-01

退出码：0 正常；1 ``--orders`` 文件不存在 / 读不了、没有任何可用记录
（含 ``--label-filter`` 过滤后为空）、``--json`` 写不了、参数错。

硬约束
------
只用标准库；不 import 回测引擎（避免连带 Mongo），不连库、不联网、不写
仓库内文件（``--json`` 由调用方指定路径）。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import unicodedata
from datetime import date, datetime

DEFAULT_INITIAL_CASH = 5600.0
DEFAULT_FIELD = "ratio"
KNOWN_FIELDS = ("ratio",)

BUY = "buy"
SELL = "sell"

UNLABELED = "(unlabeled)"
_EPS = 1e-9
_PRECISION = 6

MAX_ROW_WIDTH = 100
MIN_LABEL_WIDTH = 8
MAX_LABEL_WIDTH = 32
COLUMN_GAP = 2

_BUY_WORDS = frozenset({"buy", "b", "买入", "买"})
_SELL_WORDS = frozenset({"sell", "s", "卖出", "卖"})

_COLUMNS = ("label", "days", "inv_mean", "inv_min", "inv_max",
            "cash_mean", "buys", "sells")
_MIN_WIDTHS = (5, 4, 8, 7, 7, 9, 4, 5)


# ── 纯函数：字段归一化 ──────────────────────────────────────────────────────

def _number(value, default=None):
    """尽力转成有限 float；``None`` / 布尔 / 坏字符串 / NaN / inf → ``default``。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _positive(value):
    """正数原样返回，其余（None / 0 / 负数）返回 ``None``。"""
    number = _number(value)
    return number if number is not None and number > 0 else None


def _as_int(value) -> int:
    """尽力转 int；布尔 / 坏值按 0（``True`` 当成 1 会把计数悄悄带偏）。"""
    if isinstance(value, bool) or value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _text(value) -> str:
    """尽力转字符串并去掉首尾空白；``None`` 返回空串。"""
    if value is None:
        return ""
    return value.strip() if isinstance(value, str) else str(value).strip()


def _label(value) -> str:
    """记录 / 订单行的展示名；缺失时用 ``(unlabeled)``，保证行键可排序可比。"""
    return _text(value) or UNLABELED


def _day_of(value):
    """``date`` 字段 → ``YYYY-MM-DD``；认不出来返回 ``None``。

    兼容 ``YYYY-MM-DD``、``YYYY-MM-DD HH:MM:SS``、``YYYY-MM-DDTHH:MM:SS``、
    ``YYYY/MM/DD`` 以及 ``date`` / ``datetime`` 对象。只取自然日：日频回测
    没有可靠的日内时点，按天归并才不会被时间戳拆成多行。
    """
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str):
        return None
    text = value.strip().replace("/", "-")
    if not text:
        return None
    head = text.split("T", 1)[0].split(" ", 1)[0]
    try:
        return date.fromisoformat(head).isoformat()
    except ValueError:
        return None


def _side_of(order: dict):
    """订单方向：``action`` 优先，其次 ``side`` / ``direction``；认不出返回 None。"""
    for key in ("action", "side", "direction"):
        word = _text(order.get(key)).lower()
        if word in _BUY_WORDS:
            return BUY
        if word in _SELL_WORDS:
            return SELL
    return None


def _qty_of(order: dict):
    """成交数量：``quantity`` 优先，其次 ``qty``；缺失 / 非正数返回 None。"""
    for key in ("quantity", "qty"):
        qty = _positive(order.get(key))
        if qty is not None:
            return qty
    return None


def _fee_of(order: dict) -> float:
    """本笔费用：``commission + stamp_duty``；两者都没有时退回 ``fee``。

    缺失 / 负数按 0（负数费用等于返现，不是流水该有的语义）。
    """
    total = 0.0
    found = False
    for key in ("commission", "stamp_duty"):
        value = _number(order.get(key))
        if value is not None:
            total += max(0.0, value)
            found = True
    if not found:
        value = _number(order.get("fee"))
        if value is not None:
            total += max(0.0, value)
    return total


def _amount_of(order: dict, price: float, qty: float) -> float:
    """成交金额：优先订单里的 ``amount``，缺失或非正数时退回 ``price * qty``。"""
    amount = _number(order.get("amount"))
    if amount is not None and amount > 0:
        return amount
    return price * qty


def _normalize_order(order):
    """把一条原始订单归一化成内部结构；不可用返回 ``None``（不抛异常）。

    Returns:
        ``{"date", "code", "side", "price", "qty", "amount", "fee"}`` 或
        ``None``（非 dict、缺日期/代码/价格/数量、方向认不出来）。
    """
    if not isinstance(order, dict):
        return None
    side = _side_of(order)
    day = _day_of(order.get("date"))
    code = _text(order.get("code"))
    price = _positive(order.get("price"))
    qty = _qty_of(order)
    if side is None or day is None or not code or price is None or qty is None:
        return None
    return {
        "date": day,
        "code": code,
        "side": side,
        "price": price,
        "qty": qty,
        "amount": _amount_of(order, price, qty),
        "fee": _fee_of(order),
    }


# ── 纯函数：逐日推演 ───────────────────────────────────────────────────────

def position_flow(orders, initial_cash=DEFAULT_INITIAL_CASH) -> list[dict]:
    """按成交流水推演现金与持仓成本，每个有成交的日子输出一行日终快照。

    口径是**成本法**：``invested_cost`` 是持仓成本合计，不按市价重估，所以
    浮盈时低估投入比例、浮亏时高估（详见模块 docstring）。

    Args:
        orders: 订单 dict 的可迭代对象；非 dict / 字段缺失 / 方向认不出来
            的条目直接跳过（不抛异常）。``None`` 等价空列表。
        initial_cash: 初始现金，非负有限数；缺省 / 非法 / 负数按默认 5600。

    Returns:
        ``[{"date", "cash", "invested_cost", "ratio", "buys", "sells"}]``，
        日期升序，只含有成交的交易日；数值保留 6 位小数。``ratio`` 在
        ``invested_cost + cash <= 0`` 时是 ``None``。

    记账：
        买入 ``cash -= amount + fee``、``cost_basis[code] += amount``；
        卖出 ``cash += amount - fee``，成本按
        ``avg = cost_basis[code] / holdings[code]`` 减记 ``avg * 卖出数量``，
        卖光后从字典移除。卖出数量超过持仓时按持仓上限成交并等比折算金额；
        没有持仓的卖出直接跳过。
    """
    start = _number(initial_cash, DEFAULT_INITIAL_CASH)
    if start is None or start < 0:
        start = DEFAULT_INITIAL_CASH

    rows = []
    for index, raw in enumerate(orders or ()):
        order = _normalize_order(raw)
        if order is not None:
            rows.append((index, order))
    # 日期升序；同一天先买后卖；同方向保持输入顺序（稳定）。
    rows.sort(key=lambda item: (item[1]["date"],
                                0 if item[1]["side"] == BUY else 1,
                                item[0]))

    cash = start
    cost_basis: dict[str, float] = {}
    holdings: dict[str, float] = {}
    flows: list[dict] = []
    day = None
    day_buys = 0
    day_sells = 0
    day_trades = 0

    def flush_day() -> None:
        """把当前交易日的日终快照压进 ``flows``（没有任何成交则不出行）。"""
        if day is None or day_trades <= 0:
            return
        invested = round(sum(cost_basis.values()), _PRECISION)
        denominator = invested + cash
        flows.append({
            "date": day,
            "cash": round(cash, _PRECISION),
            "invested_cost": invested,
            "ratio": (round(invested / denominator, _PRECISION)
                      if denominator > 0 else None),
            "buys": day_buys,
            "sells": day_sells,
        })

    for _index, order in rows:
        if order["date"] != day:
            flush_day()
            day = order["date"]
            day_buys = 0
            day_sells = 0
            day_trades = 0

        code = order["code"]
        if order["side"] == BUY:
            cash -= order["amount"] + order["fee"]
            cost_basis[code] = cost_basis.get(code, 0.0) + order["amount"]
            holdings[code] = holdings.get(code, 0.0) + order["qty"]
            day_buys += 1
            day_trades += 1
            continue

        held = holdings.get(code, 0.0)
        if held <= _EPS:
            # 没有持仓可卖（卖空 / 重复卖出）：跳过，不凭空造钱。
            continue
        qty = order["qty"]
        amount = order["amount"]
        if qty > held:
            # 数据异常（拆股 / 数量对不上）：按持仓上限成交，金额等比折算。
            amount *= held / qty
            qty = held
        avg_cost = cost_basis.get(code, 0.0) / held
        remaining = held - qty
        if remaining <= _EPS:
            cost_basis.pop(code, None)
            holdings.pop(code, None)
        else:
            cost_basis[code] = max(0.0,
                                   cost_basis.get(code, 0.0) - avg_cost * qty)
            holdings[code] = remaining
        cash += amount - order["fee"]
        day_sells += 1
        day_trades += 1

    flush_day()
    return flows


def summarize(flows) -> dict:
    """把 ``position_flow`` 的日线汇总成一行统计（空输入不抛异常）。

    Args:
        flows: ``position_flow`` 的返回值；``None`` 与非 dict 元素跳过，
            ``ratio`` / ``cash`` 缺失或非数值的行不参与对应均值。

    Returns:
        ``{"days", "ratio_mean", "ratio_min", "ratio_max", "cash_mean",
        "buys", "sells"}``。空输入时 ``days = buys = sells = 0``、
        ``cash_mean = 0.0``、三个 ratio 字段是 ``None``（没有样本，不是 0）。
        均值 / 极值保留 6 位小数。
    """
    rows = [row for row in flows or () if isinstance(row, dict)]
    ratios = []
    cash_values = []
    buys = 0
    sells = 0
    for row in rows:
        ratio = _number(row.get("ratio"))
        if ratio is not None:
            ratios.append(ratio)
        cash = _number(row.get("cash"))
        if cash is not None:
            cash_values.append(cash)
        buys += _as_int(row.get("buys"))
        sells += _as_int(row.get("sells"))
    return {
        "days": len(rows),
        "ratio_mean": (round(sum(ratios) / len(ratios), _PRECISION)
                       if ratios else None),
        "ratio_min": round(min(ratios), _PRECISION) if ratios else None,
        "ratio_max": round(max(ratios), _PRECISION) if ratios else None,
        "cash_mean": (round(sum(cash_values) / len(cash_values), _PRECISION)
                      if cash_values else 0.0),
        "buys": buys,
        "sells": sells,
    }


def build_report(records, *, initial_cash, field=DEFAULT_FIELD) -> dict:
    """按 label 逐段汇总投入比例。

    Args:
        records: ``[{"label", "orders"}]``（``load_orders`` 的返回值即可）；
            非 dict 元素跳过，``orders`` 不是列表时按空列表处理。
        initial_cash: 每段的初始现金（非负有限数；非法时按默认 5600）。
        field: 汇总口径，目前只支持 ``"ratio"``（成本法投入比例）；保留该
            参数是为了将来加市值口径时行键不用改。其他取值抛 ``ValueError``。

    Returns:
        ``{"base": {"initial_cash": float, "field": str},
        "rows": [{"label", "days", "ratio_mean", "ratio_min", "ratio_max",
        "cash_mean", "buys", "sells"}]}``，``rows`` 按 label 升序。
    """
    if field not in KNOWN_FIELDS:
        raise ValueError(f"不支持的 field：{field!r}（目前只支持 {KNOWN_FIELDS}）")
    cash = _number(initial_cash, DEFAULT_INITIAL_CASH)
    if cash is None or cash < 0:
        cash = DEFAULT_INITIAL_CASH

    rows = []
    for record in records or ():
        if not isinstance(record, dict):
            continue
        orders = record.get("orders")
        if not isinstance(orders, list):
            orders = []
        row = {"label": _label(record.get("label"))}
        row.update(summarize(position_flow(orders, cash)))
        rows.append(row)
    rows.sort(key=lambda row: row["label"])
    return {"base": {"initial_cash": cash, "field": field}, "rows": rows}


# ── 纯函数：渲染 ───────────────────────────────────────────────────────────

def _disp_width(text: str) -> int:
    """字符串的展示宽度：全角 / 宽字符算 2 列，其余算 1 列。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in text)


def _clip(text: str, width: int) -> str:
    """按展示宽度截断到 ``width``，截断时用 ``~`` 收尾（保证行宽不超标）。"""
    if _disp_width(text) <= width:
        return text
    if width <= 0:
        return ""
    kept = []
    used = 0
    for char in text:
        size = _disp_width(char)
        if used + size > width - 1:
            break
        kept.append(char)
        used += size
    return "".join(kept) + "~"


def _pct_cell(value) -> str:
    """比例展示：``50.00%``；缺失 / 非数值打 ``n/a``。"""
    number = _number(value)
    return "n/a" if number is None else f"{number * 100:.2f}%"


def _money_cell(value) -> str:
    """金额展示：两位小数；缺失 / 非数值打 ``n/a``。"""
    number = _number(value)
    return "n/a" if number is None else f"{number:.2f}"


def _cells(row: dict) -> tuple:
    """一行报表的 8 个单元格（顺序同 ``_COLUMNS``）。"""
    return (
        _label(row.get("label")),
        _as_int(row.get("days")),
        _pct_cell(row.get("ratio_mean")),
        _pct_cell(row.get("ratio_min")),
        _pct_cell(row.get("ratio_max")),
        _money_cell(row.get("cash_mean")),
        _as_int(row.get("buys")),
        _as_int(row.get("sells")),
    )


def _column_widths(rows) -> list[int]:
    """按内容算列宽；总宽超 ``MAX_ROW_WIDTH`` 时只压 label 列。"""
    widths = list(_MIN_WIDTHS)
    for row in rows:
        for index, cell in enumerate(_cells(row)):
            widths[index] = max(widths[index], _disp_width(str(cell)))
    widths[0] = min(widths[0], MAX_LABEL_WIDTH)
    total = sum(widths) + COLUMN_GAP * (len(widths) - 1)
    if total > MAX_ROW_WIDTH:
        widths[0] = max(MIN_LABEL_WIDTH,
                        widths[0] - (total - MAX_ROW_WIDTH))
    return widths


def _format_row(cells, widths) -> str:
    """按列宽拼一行：label 左对齐，其余右对齐；列间两个空格。"""
    parts = []
    for index, (cell, width) in enumerate(zip(cells, widths)):
        text = _clip(str(cell), width)
        gap = " " * max(0, width - _disp_width(text))
        parts.append(gap + text if index else text + gap)
    return (" " * COLUMN_GAP).join(parts)


def format_report(report) -> str:
    """把 ``build_report`` 的返回值渲染成定宽 ASCII 表。

    列：``label / days / inv_mean / inv_min / inv_max / cash_mean / buys /
    sells``。百分比两位小数、金额两位小数、缺失打 ``n/a``；label 过长会被
    截断成 ``...~``，保证每行展示宽度 <= 100。没有数据行时打 ``(no rows)``。
    """
    data = report if isinstance(report, dict) else {}
    rows = [row for row in data.get("rows") or () if isinstance(row, dict)]
    widths = _column_widths(rows)
    header = _format_row(_COLUMNS, widths)
    lines = [header, "-" * _disp_width(header)]
    if not rows:
        lines.append("(no rows)")
        return "\n".join(lines)
    for row in rows:
        lines.append(_format_row(_cells(row), widths))
    return "\n".join(lines)


# ── IO：读 JSONL ───────────────────────────────────────────────────────────

class OrderRecords(list):
    """``load_orders`` 的返回值：就是 ``list[dict]``，额外挂两个坏数据计数。

    Attributes:
        skipped: 坏行数（JSON 解析失败 / 不是对象 / ``orders`` 不是列表）。
        skipped_orders: 坏订单数（缺字段 / 数值非法 / 方向认不出来）。
    """

    def __init__(self, records=(), *, skipped: int = 0,
                 skipped_orders: int = 0) -> None:
        super().__init__(records)
        self.skipped = skipped
        self.skipped_orders = skipped_orders


def load_orders(path) -> OrderRecords:
    """读 ``--orders`` 的 JSONL，返回 ``[{"label", "orders"}]`` 并计数坏数据。

    空行忽略，不算坏行。坏行（JSON 解析失败、顶层不是对象、``orders`` 不是
    列表）计入 ``skipped``；单个订单字段缺失 / 非法时该订单被丢弃并计入
    ``skipped_orders``。文件不存在 / 读不了时抛 ``OSError``（``main`` 兜成
    退出码 1），不吞掉「文件根本没读到」这种事实。

    编码用 ``utf-8-sig``：Windows 上的导出工具有时会带 BOM，带 BOM 的第一行
    放在 ``utf-8`` 下会整行解析失败、悄悄丢掉一个窗口。
    """
    records = OrderRecords()
    with open(path, "r", encoding="utf-8-sig") as handle:
        for line in handle:
            text = line.strip()
            if not text:
                continue
            try:
                payload = json.loads(text)
            except (TypeError, ValueError):
                records.skipped += 1
                continue
            if not isinstance(payload, dict) or not isinstance(
                    payload.get("orders"), list):
                records.skipped += 1
                continue
            kept = []
            for order in payload["orders"]:
                if _normalize_order(order) is None:
                    records.skipped_orders += 1
                else:
                    kept.append(order)
            records.append({"label": _label(payload.get("label")),
                            "orders": kept})
    return records


# ── CLI ────────────────────────────────────────────────────────────────────

class _ArgError(Exception):
    """argparse 的错误出口：让 ``main()`` 返回 1 而不是抛 ``SystemExit``。"""


class _Parser(argparse.ArgumentParser):
    def error(self, message):            # noqa: D401 - argparse 钩子
        raise _ArgError(message)


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="python -m backend.scripts.exposure_report",
        description="从 --orders 的成交流水算出每段的实际投入比例（成本法，"
                    "不盯市）。只读 JSONL，不连库、不联网。",
        epilog="示例：python -m backend.scripts.exposure_report "
               "--orders wf_orders.jsonl --initial-cash 5600 --json exposure.json",
    )
    parser.add_argument("--orders", required=True, metavar="PATH",
                        help="成交流水 JSONL（每行 {\"label\", \"orders\"}）")
    parser.add_argument("--initial-cash", type=float,
                        default=DEFAULT_INITIAL_CASH, metavar="FLOAT",
                        help=f"每段初始现金（默认 {DEFAULT_INITIAL_CASH:g}）")
    parser.add_argument("--json", default="", metavar="PATH",
                        help="把报表另存为 JSON")
    parser.add_argument("--label-filter", default="", metavar="TEXT",
                        help="只保留 label 含该子串的段（大小写不敏感）")
    return parser


def _one_line(text) -> str:
    """压成一行：异常信息里的换行会把 stderr 的「一行」冲散。"""
    return " ".join(str(text).split())


def _fatal(message: str) -> int:
    """致命错误统一走这里：stderr 一行、返回 1、不抛栈。"""
    print(f"[error] {_one_line(message)}", file=sys.stderr)
    return 1


def _write_json(path, payload: dict) -> None:
    """写 UTF-8 JSON（无 BOM、行尾 ``\\n``，Windows 上不会被翻成 CRLF）。"""
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def main(argv=None) -> int:
    """CLI 入口：返回退出码（0 正常 / 1 任何「读不了、算不出、写不了」）。"""
    try:
        args = _build_parser().parse_args(argv)
    except _ArgError as exc:
        return _fatal(f"参数错误：{exc}")

    cash = _number(args.initial_cash)
    if cash is None or cash < 0:
        return _fatal(f"--initial-cash 必须是非负有限数，收到 {args.initial_cash!r}")

    try:
        loaded = load_orders(args.orders)
    except (OSError, UnicodeDecodeError) as exc:
        return _fatal(f"读不了 --orders {args.orders}：{_one_line(exc)}")

    records = list(loaded)
    needle = (args.label_filter or "").strip().lower()
    if needle:
        records = [record for record in records
                   if needle in _label(record.get("label")).lower()]

    report = build_report(records, initial_cash=cash, field=DEFAULT_FIELD)
    if not any(row["days"] > 0 for row in report["rows"]):
        if needle:
            return _fatal(f"没有 label 含 {args.label_filter!r} 的可用记录："
                          f"{args.orders}")
        return _fatal(f"没有任何可用记录：{args.orders}")

    json_path = (args.json or "").strip()
    if json_path:
        try:
            _write_json(json_path, report)
        except OSError as exc:
            return _fatal(f"写不了 --json {json_path}：{_one_line(exc)}")

    if loaded.skipped or loaded.skipped_orders:
        print(f"[warn] 跳过 {loaded.skipped} 条坏行 / "
              f"{loaded.skipped_orders} 条坏订单", file=sys.stderr)
    print(format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
