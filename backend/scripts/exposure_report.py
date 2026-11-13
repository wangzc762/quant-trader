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

分段跑批（``--band-orders``）
-----------------------------
``backtest_walk_forward.py --orders`` 写的是**每段一份独立订单列表**的 JSONL，
一行一段：``{"label": "2024-01-01_2024-07-01", "orders": [...]}``。``--orders``
模式本来就能按行分段，但它把「一段都没有成交」这种情形整体判死；分段跑批要的
是「每段各有读数、最后再看整体」，所以单开一个模式：

- 每段一行，口径与 ``--orders`` 的行完全一致，只是字段名从 ``ratio_*`` 换成
  ``inv_*``（``inv`` = invested，即成本法投入比例）。
- 最后一行 ``ALL`` 是跨段汇总：``days`` / ``buys`` / ``sells`` 求和，
  ``inv_min`` / ``inv_max`` 取全段极值，``inv_mean`` / ``cash_mean`` 按
  **各段 ``days`` 加权**。
- 为什么按天加权而不是按段等权：分段长度差很多时（2 天的短段 vs 120 天的长
  段），按段平均等于给短段灌了不成比例的权重，整体均值会被几段短样本拽偏；
  按 ``days`` 加权等价于「把所有段的有成交交易日拼成一个池子再求平均」。
- ``days`` 是**有成交的交易日数**（``position_flow`` 只输出有成交的日终快照），
  不是自然日跨度。所以「段长 180 天」和「days=120」并不矛盾。
- ``--label-filter`` 与 ``--orders`` 模式共用同一份实现（大小写不敏感的子串
  匹配），过滤只影响报表里的段，不影响 ``skipped_segments`` 计数。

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
``load_band_orders(path)``
    读 ``--band-orders`` 的 JSONL → ``(segments, skipped)``：``segments`` 是
    ``[(label, orders), ...]``（保持文件顺序），``skipped`` 是坏段数
    （``orders`` 缺失 / 不是列表）。坏行数挂在返回值的 ``skipped_lines`` 上
    （返回值是 ``BandOrders``，``tuple`` 子类，可直接按二元组解包）。
``band_report(segments, initial_cash=5600, label_filter=None)``
    逐段 ``position_flow`` + ``summarize`` → ``{"mode": "band", "segments":
    [...], "total": {...}, "skipped_segments": n}``。行键是
    ``label / days / inv_mean / inv_min / inv_max / cash_mean / buys /
    sells``；``total`` 的 label 固定是 ``ALL``，均值按 ``days`` 加权。
``format_band_report(report)``
    每段一行 + 最后一行 ``ALL``；label 的非 ASCII 字符转义成 ASCII 可见字符
    （``backslashreplace``）再截断 40 字符，每行宽度 <= 100。
``main(argv=None)``
    CLI 入口，返回退出码。

用法
----
    python -m backend.scripts.exposure_report --orders wf_orders.jsonl
    python -m backend.scripts.exposure_report --orders wf_orders.jsonl \\
        --initial-cash 5600 --json exposure.json
    python -m backend.scripts.exposure_report --orders wf_orders.jsonl \\
        --label-filter 2024-01
    python -m backend.scripts.exposure_report --band-orders wf_orders.jsonl
    python -m backend.scripts.exposure_report --band-orders wf_orders.jsonl \\
        --label-filter 2024-07 --json bands.json

``--orders`` 与 ``--band-orders`` 互斥，两个都不给按参数错处理。

退出码：0 正常；1 ``--orders`` 文件不存在 / 读不了、没有任何可用记录
（含 ``--label-filter`` 过滤后为空）、``--json`` 写不了、参数错。
``--band-orders`` 模式的参数错返回 2（两个模式同时给、文件不存在 /
读不了、``--initial-cash <= 0``）：这个模式是给分段跑批脚本调用的，调用方
需要把「参数给错」和「跑完了但数据空」分开。``--band-orders`` 下 0 段
（空文件）不算错 —— 照样打 ``ALL`` 行（``days=0``）、返回 0。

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

#: ``--band-orders`` 的 label 列上限：分段跑批的 label 是 ``起点_终点``，
#: 32 列装不下两个日期，放宽到 40。40 + 其余列最小宽 44 + 7 个列间距 14 = 98，
#: 仍在 MAX_ROW_WIDTH 以内，不需要动别的列。
MAX_BAND_LABEL_WIDTH = 40

#: ``--band-orders`` 模式的参数错退出码。与 ``--orders`` 模式的 1 分开：
#: 分段跑批脚本要能区分「参数给错」和「跑完了但数据是空的」。
EXIT_USAGE = 2

#: ``--json`` 里的模式标记，别写成 ``"--band-orders"``：消费方按这个字段选口径。
BAND_MODE = "band"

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


def _filter_needle(value) -> str:
    """``--label-filter`` 归一化：去首尾空白、转小写；空串表示不过滤。

    只在入口归一化一次，比较时不再重复 strip/lower：段多的时候那是 O(段数)
    次多余的字符串拷贝。
    """
    return _text(value).lower()


def _keep_label(label, needle: str) -> bool:
    """label 是否含 ``needle``（大小写不敏感）；``needle`` 为空时一律保留。

    两个模式共用这一份判断。``--orders`` 与 ``--band-orders`` 各写一份过滤
    逻辑，迟早会漂移成「一个区分大小写、一个不区分」，那种不一致查起来很贵。
    """
    if not needle:
        return True
    return needle in _label(label).lower()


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


def _pick(row: dict, *keys):
    """按顺序返回第一个**存在**的键值；都不存在返回 ``None``。

    ``--orders`` 的行用 ``ratio_mean/ratio_min/ratio_max``，``--band-orders``
    的行用 ``inv_mean/inv_min/inv_max``。两者共用同一套渲染，字段名的差异只在
    取数时抹平 —— 否则就要么复制一份 ``format_*``，要么让其中一边改名。
    """
    for key in keys:
        if key in row:
            return row.get(key)
    return None


def _cells(row: dict) -> tuple:
    """一行报表的 8 个单元格（顺序同 ``_COLUMNS``）。"""
    return (
        _label(row.get("label")),
        _as_int(row.get("days")),
        _pct_cell(_pick(row, "ratio_mean", "inv_mean")),
        _pct_cell(_pick(row, "ratio_min", "inv_min")),
        _pct_cell(_pick(row, "ratio_max", "inv_max")),
        _money_cell(row.get("cash_mean")),
        _as_int(row.get("buys")),
        _as_int(row.get("sells")),
    )


def _column_widths(rows, max_label_width=MAX_LABEL_WIDTH) -> list[int]:
    """按内容算列宽；总宽超 ``MAX_ROW_WIDTH`` 时只压 label 列。

    ``max_label_width`` 只有 ``--band-orders`` 会传更大的值（日期区间的 label
    更长）；默认值就是 ``--orders`` 的口径，输出逐字节不变。
    """
    widths = list(_MIN_WIDTHS)
    for row in rows:
        for index, cell in enumerate(_cells(row)):
            widths[index] = max(widths[index], _disp_width(str(cell)))
    widths[0] = min(widths[0], max_label_width)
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


# ── 纯函数：分段跑批（--band-orders） ───────────────────────────────────────

def _weighted_mean(rows, key: str):
    """按 ``days`` 加权求 ``key`` 的均值；没有可加权的行返回 ``None``。

    权重用「有成交的天数」而不是「段数」：段长差很多时按段等权会让 2 天的短段
    和 120 天的长段一样重，整体均值被短样本拽偏；按 ``days`` 加权等价于把所有
    段的有成交交易日拼成一个池子再求平均。

    ``days <= 0`` 或值缺失的行直接跳过：它们对均值没有贡献，也不该把分母撑大。
    """
    total = 0.0
    weight_sum = 0.0
    for row in rows:
        value = _number(row.get(key))
        weight = _number(row.get("days"), 0.0)
        if value is None or weight is None or weight <= 0:
            continue
        total += value * weight
        weight_sum += weight
    if weight_sum <= 0:
        return None
    return round(total / weight_sum, _PRECISION)


def _extreme(rows, key: str, pick=min):
    """跨段极值：忽略 ``None``；一个可比值都没有时返回 ``None``（不是 0）。"""
    values = [value for value in (_number(row.get(key)) for row in rows)
              if value is not None]
    return round(pick(values), _PRECISION) if values else None


def _band_row(label, summary: dict) -> dict:
    """``summarize`` 的结果 → 一行 ``inv_*`` 报表行（键名与表头一致）。"""
    return {
        "label": _label(label),
        "days": _as_int(summary.get("days")),
        "inv_mean": summary.get("ratio_mean"),
        "inv_min": summary.get("ratio_min"),
        "inv_max": summary.get("ratio_max"),
        "cash_mean": summary.get("cash_mean"),
        "buys": _as_int(summary.get("buys")),
        "sells": _as_int(summary.get("sells")),
    }


def _band_total(rows) -> dict:
    """跨段汇总（``ALL`` 行）：求和 / 全段极值 / 按天加权均值。

    ``cash_mean`` 在 0 段时出口 0.0（与 ``summarize`` 对空输入的口径一致：
    「没有现金可平均」是 0）；``inv_mean`` 在 0 段时是 ``None``（没有比例
    样本，不能当成「投入 0%」）。
    """
    cash_mean = _weighted_mean(rows, "cash_mean")
    return {
        "label": "ALL",
        "days": sum(_as_int(row.get("days")) for row in rows),
        "inv_mean": _weighted_mean(rows, "inv_mean"),
        "inv_min": _extreme(rows, "inv_min", min),
        "inv_max": _extreme(rows, "inv_max", max),
        "cash_mean": 0.0 if cash_mean is None else cash_mean,
        "buys": sum(_as_int(row.get("buys")) for row in rows),
        "sells": sum(_as_int(row.get("sells")) for row in rows),
    }


def band_report(segments, initial_cash=DEFAULT_INITIAL_CASH, label_filter=None,
                *, skipped_segments: int = 0) -> dict:
    """逐段重放分段跑批的成交流水，返回每段读数 + 跨段汇总。

    每段独立重放：``position_flow(orders, initial_cash)`` 之后走 ``summarize``，
    与 ``--orders`` 模式**同一套**成本法 / 现金法，不重算一遍。段与段之间不接续
    现金 —— 分段跑批本来就是各段独立起跑，接续会把上一段的盈亏带进下一段。

    Args:
        segments: ``[(label, orders), ...]``（``load_band_orders`` 的返回值即可），
            也接受 ``{"label", "orders"}`` 形状的 dict。``orders`` 不是列表按空
            列表处理（等价「这段没有成交」）。
        initial_cash: 每段初始现金；非法值退回默认 5600（与 ``build_report``
            一致，``main`` 已经在入口挡掉非正数）。
        label_filter: 子串过滤（大小写不敏感）；``None`` / 空串不过滤。
        skipped_segments: 读文件时判定的坏段数，原样带进返回值（过滤不改它）。

    Returns:
        ``{"mode": "band", "segments": [行...], "total": 行,
        "skipped_segments": int}``。行的键是 ``label / days / inv_mean /
        inv_min / inv_max / cash_mean / buys / sells``。``segments`` 保持输入
        顺序：分段跑批是时间序列，按 label 重排会看不出仓位随分段推进的走向。
    """
    cash = _number(initial_cash, DEFAULT_INITIAL_CASH)
    if cash is None or cash < 0:
        cash = DEFAULT_INITIAL_CASH
    needle = _filter_needle(label_filter)

    rows = []
    for item in segments or ():
        if isinstance(item, dict):
            label, orders = item.get("label"), item.get("orders")
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            label, orders = item
        else:
            continue
        if not _keep_label(label, needle):
            continue
        flows = position_flow(orders if isinstance(orders, list) else (), cash)
        rows.append(_band_row(label, summarize(flows)))
    return {
        "mode": BAND_MODE,
        "segments": rows,
        "total": _band_total(rows),
        "skipped_segments": _as_int(skipped_segments),
    }


def _ascii_label(value, limit: int = MAX_BAND_LABEL_WIDTH) -> str:
    """label 渲染成纯 ASCII 并截断：中文转成 ``\\uXXXX`` 形式的可见字符。

    为什么要转义：这张表会被贴进日志 / issue / 终端。中文 label（``第3段``）
    在这些地方要么被终端编码压成乱码，要么让「行宽 <= 100」的约束按字符数算
    不准。``backslashreplace`` 只动非 ASCII，ASCII label 原样保留。

    截断放在转义**之后**：先截断再转义可能把一个汉字劈成半个，也可能让转义
    序列断在中间（``\\u4e``），读起来像坏数据。
    """
    text = _label(value).encode("ascii", "backslashreplace").decode("ascii")
    return text[:limit] if limit > 0 else ""


def format_band_report(report) -> str:
    """把 ``band_report`` 的返回值渲染成定宽 ASCII 表：每段一行 + ``ALL``。

    表头与 ``--orders`` 的表完全相同（``_COLUMNS``），两份输出可以直接拼在一起
    对比。label 先转义非 ASCII、再截断 40 字符，保证每行展示宽度 <= 100；
    0 段时只剩表头 + 分隔线 + ``ALL`` 行（``days=0``、均值 ``n/a``），不抛异常。
    """
    data = report if isinstance(report, dict) else {}
    rows = [row for row in data.get("segments") or () if isinstance(row, dict)]
    # 复制再改 label：报表数据本身要保留原 label，转义 / 截断只是渲染口径。
    rendered = [dict(row, label=_ascii_label(row.get("label")))
                for row in rows]
    total = data.get("total")
    if isinstance(total, dict):
        rendered.append(dict(total,
                             label=_ascii_label(total.get("label") or "ALL")))
    widths = _column_widths(rendered, max_label_width=MAX_BAND_LABEL_WIDTH)
    header = _format_row(_COLUMNS, widths)
    lines = [header, "-" * _disp_width(header)]
    if not rendered:                      # 连 total 都没有：report 形状不对
        lines.append("(no rows)")
        return "\n".join(lines)
    for row in rendered:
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


class BandOrders(tuple):
    """``load_band_orders`` 的返回值：``(segments, skipped)`` 二元组 + 坏行计数。

    用 ``tuple`` 子类而不是新造一个 dict：调用方最常写
    ``segments, skipped = load_band_orders(path)``，多包一层 dict 就得记住键名，
    而解包是最不容易写错的形状。

    坏行（以 ``{`` 开头但 JSON 解析失败）与坏段（``orders`` 缺失 / 不是列表）
    是两种不同的毛病，分开计数 —— warning 里才能说清到底丢了什么。

    Attributes:
        segments: ``[(label, orders), ...]``，保持文件顺序。
        skipped: 坏段数（``orders`` 缺失 / 不是列表）。
        skipped_lines: 坏行数（JSON 解析失败）。
    """

    def __new__(cls, segments=(), *, skipped: int = 0,
                skipped_lines: int = 0):
        self = super().__new__(cls, (list(segments), skipped))
        self.segments = self[0]
        self.skipped = skipped
        self.skipped_lines = skipped_lines
        return self


def load_band_orders(path) -> BandOrders:
    """读 ``--band-orders`` 的分段 JSONL，返回 ``(segments, skipped)``。

    形状：每行 ``{"label": ..., "orders": [...]}``，即
    ``backtest_walk_forward.py --orders`` 的产物。容错口径：

    - 空行、首字符不是 ``{`` 的行（数组 / 表头 / 垃圾）**静默**跳过，不计坏行；
    - 以 ``{`` 开头但 JSON 解析失败 → 计 ``skipped_lines``，由 ``main`` 统一
      warning 到 stderr；
    - ``orders`` 缺失或不是列表 → 计 ``skipped``（坏段）。这一行的 ``label``
      也不保留：没有订单的段算不出任何读数，留着只会让表里多一行 0；
    - 缺 ``label`` 用 ``line <n>``（文件里的**物理行号**，从 1 数），这样表格
      和 warning 能对回原文件的那一行；
    - ``orders`` 里的坏订单不在这里剔：``position_flow`` 自己会跳过并容错，
      在这里再筛一遍等于把同一套字段检查算两次。

    文件不存在 / 读不了抛 ``OSError``（``main`` 兜成退出码 2）。编码用
    ``utf-8-sig``：Windows 导出带 BOM 时 ``utf-8`` 会把第一行整行解析失败、
    悄悄丢掉一段 —— 与 ``load_orders`` 同一个理由。
    """
    segments = []
    skipped = 0
    skipped_lines = 0
    with open(path, "r", encoding="utf-8-sig") as handle:
        for number, line in enumerate(handle, 1):
            text = line.strip()
            if not text or not text.startswith("{"):
                continue
            try:
                payload = json.loads(text)
            except (TypeError, ValueError):
                skipped_lines += 1
                continue
            orders = payload.get("orders")
            if not isinstance(orders, list):
                skipped += 1
                continue
            label = _text(payload.get("label")) or f"line {number}"
            segments.append((label, orders))
    return BandOrders(segments, skipped=skipped, skipped_lines=skipped_lines)


# ── CLI ────────────────────────────────────────────────────────────────────

class _ArgError(Exception):
    """argparse 的错误出口：让 ``main()`` 返回 1 而不是抛 ``SystemExit``。"""


class _Parser(argparse.ArgumentParser):
    def error(self, message):            # noqa: D401 - argparse 钩子
        raise _ArgError(message)


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="python -m backend.scripts.exposure_report",
        description="从 --orders / --band-orders 的成交流水算出每段的实际投入"
                    "比例（成本法，不盯市）。只读 JSONL，不连库、不联网。",
        epilog="示例：python -m backend.scripts.exposure_report "
               "--orders wf_orders.jsonl --initial-cash 5600 --json exposure.json"
               " ；python -m backend.scripts.exposure_report "
               "--band-orders wf_orders.jsonl --label-filter 2024-07",
    )
    parser.add_argument("--orders", default=None, metavar="PATH",
                        help="成交流水 JSONL（每行 {\"label\", \"orders\"}）；"
                             "与 --band-orders 互斥")
    parser.add_argument("--band-orders", default=None, metavar="PATH",
                        help="分段跑批的成交流水 JSONL（每段一行 "
                             "{\"label\", \"orders\"}）：每段独立重放，"
                             "最后按天加权汇总；与 --orders 互斥")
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


def _usage_error(message: str) -> int:
    """``--band-orders`` 的参数错：stderr 一行、返回 2。

    不并入 ``_fatal``（返回 1）：分段跑批脚本要能区分「参数 / 输入路径给错」
    和「跑完了但数据是空的」—— 后者是合法结果（打 ``ALL`` 行、返回 0）。
    """
    print(f"[error] {_one_line(message)}", file=sys.stderr)
    return EXIT_USAGE


def _write_json(path, payload: dict) -> None:
    """写 UTF-8 JSON（无 BOM、行尾 ``\\n``，Windows 上不会被翻成 CRLF）。"""
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def _run_band(args) -> int:
    """``--band-orders`` 模式：逐段重放 → 每段一行 + ``ALL`` 汇总。

    参数错返回 2：这个模式是给分段跑批脚本调的，调用方要能把「参数 / 输入
    路径给错」和「跑完了但一段成交都没有」分开 —— 后者照打 ``ALL`` 行、返回 0。
    """
    cash = _number(args.initial_cash)
    if cash is None or cash <= 0:
        return _usage_error(f"--band-orders 模式下 --initial-cash 必须是正数，"
                            f"收到 {args.initial_cash!r}")

    path = args.band_orders
    try:
        loaded = load_band_orders(path)
    except (OSError, UnicodeDecodeError) as exc:
        return _usage_error(f"读不了 --band-orders {path}：{_one_line(exc)}")

    report = band_report(loaded.segments, initial_cash=cash,
                         label_filter=args.label_filter,
                         skipped_segments=loaded.skipped)
    if _filter_needle(args.label_filter) and not report["segments"]:
        return _fatal(f"没有 label 含 {args.label_filter!r} 的段：{path}")

    json_path = (args.json or "").strip()
    if json_path:
        try:
            _write_json(json_path, report)
        except OSError as exc:
            return _fatal(f"写不了 --json {json_path}：{_one_line(exc)}")

    if loaded.skipped_lines or loaded.skipped:
        print(f"[warn] 跳过 {loaded.skipped_lines} 条坏行 / "
              f"{loaded.skipped} 个坏段", file=sys.stderr)
    print(format_band_report(report))
    return 0


def main(argv=None) -> int:
    """CLI 入口：返回退出码。

    0 正常；1 ``--orders`` 模式的读不了 / 算不出 / 写不了与参数错；
    2 ``--band-orders`` 模式的参数错（两个模式同时给、文件读不了、
    ``--initial-cash <= 0``）。
    """
    try:
        args = _build_parser().parse_args(argv)
    except _ArgError as exc:
        return _fatal(f"参数错误：{exc}")

    # 互斥与「都没给」都在这里判：--orders 不再交给 argparse 的 required，
    # 否则只给 --band-orders 时会先被「--orders 是必填项」拦下。
    if args.orders is not None and args.band_orders is not None:
        return _usage_error("--orders 与 --band-orders 互斥，只能给一个")
    if args.band_orders is not None:
        return _run_band(args)
    if args.orders is None:
        return _fatal("参数错误：必须给 --orders 或 --band-orders 之一")

    cash = _number(args.initial_cash)
    if cash is None or cash < 0:
        return _fatal(f"--initial-cash 必须是非负有限数，收到 {args.initial_cash!r}")

    try:
        loaded = load_orders(args.orders)
    except (OSError, UnicodeDecodeError) as exc:
        return _fatal(f"读不了 --orders {args.orders}：{_one_line(exc)}")

    records = list(loaded)
    needle = _filter_needle(args.label_filter)
    if needle:
        records = [record for record in records
                   if _keep_label(record.get("label"), needle)]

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
