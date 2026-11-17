"""买入时点波动率分桶体检：高波动的票真的拿到更少的钱了吗？

为什么需要它
------------
「高波动标的少给钱」这类仓位改革，看总收益是看不出来的 —— 总收益同时被选股、
择时、交易成本搅在一起。真正要回答的是两个更窄的问题：

- 同一段回测里，**买入时点波动率高**的那些成交，买入金额（`notional`）是不是
  真的更低？
- 它们的结局（平均 / 中位收益、止损占比）和低波动组差多少？

本脚本读 `backtest_walk_forward.py --orders PATH` 写出的 JSONL（每行
`{"label": "...", "orders": [...]}`），把每笔卖出 FIFO 配到同代码最早的买入，
按**买入日**的已实现波动率分位分桶，打印一张表。只读：不写库、不改 orders、
不跑回测。

口径
----
- **买入时点波动率**：买入日（含）往前 `lookback` 个交易日收盘价的日收益样本
  标准差 × sqrt(252)。窗口右端严格是买入日 —— `bar_store.load_bars` 的 `end`
  参数与 `_frame_closes` 的二次过滤各挡一次未来数据，绝不使用买入之后的价格；
- **收益不足**：有效收益少于 `lookback` 个（上市太短、停牌、收盘价 ≤ 0）就算
  算不出，记 `skipped_vol` 并排除出所有桶 —— 不能拿「最近 3 天」冒充 20 日
  波动率。收盘价 ≤ 0 的点直接跳过，它两侧的收益都不成立；
- **FIFO 配对**：同一个 `label` 内按 `code` 各自排队，一笔卖出平掉该代码最早的
  一笔未平买入。卖出多于买入的记 `skipped`（脏数据 / 口径错位），买入没等到
  卖出的记 `unpaired`（区间末尾未平仓），两者都不进收益统计；
- **收益**：`(sell_price - buy_price) / buy_price`，纯价格口径、不含佣金印花税；
  买卖价缺失（买价 ≤ 0 或卖价解析不出）时该笔 `ret` 为 `None`，仍计入 n /
  金额 / 止损占比，但不进 `ret_mean` / `ret_median` —— 宁可少一个样本，也不
  编一个 0% 出来拉低均值；
- **notional**：买入单的 `amount`，缺失（或不是数字）时退回 `price * quantity`；
- **stop_share**：卖出 `reason` 以 `止损` 开头的成交占比，分母是桶内全部成交；
- **分桶**：按波动率升序排、等笔数切 `--buckets` 份（前 `n % k` 桶各多 1 笔），
  所以桶 1 = 波动率最低、桶 k = 最高。空桶仍然占一行（n=0、指标写 `-`），
  桶数固定，同一份输入两次跑出来的行数一致；
- **跨 label**：所有 label 的成交合在一起分桶（诊断的是「仓位改革生效没有」，
  不是「哪个窗口更好」）；要看单个窗口用 `--label` 过滤。

单位
----
`realized_vol()` 返回**比例**（0.25 表示 25%），与 `stdev × sqrt(252)` 的定义
一致；`bucketize()` 把 `vol_mean` / `ret_mean` / `ret_median` / `stop_share`
统一换算成**百分数**并保留 2 位，`notional_mean` 是元。表格与 `--json` 用同一份
数字、同一套单位 —— JSON 不是另一套口径。

分层
----
`load_bands` / `pair_trades` / `realized_vol` / `attach_vol` / `bucketize` /
`build_json` / `format_report` 都是纯函数（`load_bands` 只读一个文件），单测直接
调。`entry_vol()` 是唯一的行情入口：延迟 import `backend.engine.bar_store`，
异常一律吞掉返回 None —— 一只票读不到 K 线不该让整份报告失败。测试打桩
`vol_profile.entry_vol` 即可完全不碰 Mongo。

输出
----
表格模式纯 ASCII（列名是英文，路径里的非 ASCII 字符按 `backslashreplace` 转义），
每行都短于 100 字符：第一行是输入（orders 路径、lookback、桶数、行数 / 成交数），
第二行是配对与取数的账，然后是每个桶一行 + `TOTAL` 一行，最后一行比较最低与
最高两个非空桶的「平均买入金额之比」和「平均收益之差」。`--json` 输出一个对象：
`{orders, lookback, bucket_count, labels, totals, buckets}` —— 规范里 `buckets`
既被写成计数又被写成数组，JSON 不允许重名键，计数用 `bucket_count`、数组仍叫
`buckets`。

退出码：0 成功；2 参数错 / 文件读不了 / 没有可用成交（stderr 一行，不抛栈）。

跑法
----
    python -m backend.scripts.vol_profile --orders wf_orders.jsonl
    python -m backend.scripts.vol_profile --orders wf_orders.jsonl --label baseline
    python -m backend.scripts.vol_profile --orders wf_orders.jsonl --buckets 10 --json
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from collections import deque
from datetime import datetime, timedelta

# 默认口径：20 个交易日 ≈ 一个月的波动率，5 个分位桶 ≈ 每桶 20%。
DEFAULT_LOOKBACK = 20
DEFAULT_BUCKETS = 5

# 样本标准差至少要两个收益；桶数上限 10（再细每桶就剩不下几笔了）。
MIN_LOOKBACK = 2
MIN_BUCKETS = 1
MAX_BUCKETS = 10

# 年化用的交易日数：与仓库里其它波动率口径保持一致。
TRADING_DAYS = 252

# 引擎只写中文动作，历史 JSON 里也可能有英文。
_BUY_ACTIONS = ("买入", "buy")
_SELL_ACTIONS = ("卖出", "sell")

# 卖出原因前缀：只认「止损」，止盈 / 到期换仓都不算。
STOP_PREFIX = "止损"

# 表格里的空值占位符（纯 ASCII）。
DASH = "-"

# 表格列与对齐方式：第一列左对齐，数字右对齐。
_COLUMNS = (
    ("bucket", "left"),
    ("n", "right"),
    ("vol%", "right"),
    ("notional", "right"),
    ("ret%", "right"),
    ("ret_med%", "right"),
    ("stop%", "right"),
)

# 表头里路径的显示宽度：整行必须 < 100 字符，超长时保留尾部（文件名还在）。
_HEADER_PATH_WIDTH = 30


# ── 小工具：脏数据一律降级，不抛异常 ────────────────────────────────────────

def _text(value) -> str:
    """转字符串并去首尾空白；None 变空串（不写 "None"）。"""
    return "" if value is None else str(value).strip()


def _num(value):
    """转 float；None / 布尔 / 不可转的值退回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number


def _as_int(value, default=None):
    """转 int（"12" / 12.0 / 12.7 → 12）；None / 布尔 / nan / inf 退回 default。"""
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default


def _parse_date(value):
    """ISO 日期（可带时间）→ date；解析不了返回 None。"""
    text = _text(value)
    if len(text) < 10:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _side(value):
    """动作归一成 "buy" / "sell"；认不出来返回 None（该单不参与配对）。"""
    text = _text(value).lower()
    if text in _BUY_ACTIONS:
        return "buy"
    if text in _SELL_ACTIONS:
        return "sell"
    return None


def _round2(value):
    """保留两位小数；None / 非有限值返回 None（不写 NaN）。"""
    number = _num(value)
    if number is None or not math.isfinite(number):
        return None
    if number == 0:
        number = 0.0                 # 别打印 "-0.00"
    return round(number, 2)


def _notional(order: dict) -> float:
    """买入金额：`amount` 优先，缺失时退回 `price * quantity`，都没有记 0。"""
    amount = _num(order.get("amount"))
    if amount is not None:
        return amount
    price = _num(order.get("price"))
    quantity = _num(order.get("quantity"))
    if price is None or quantity is None:
        return 0.0
    return price * quantity


# ── 纯函数：读 JSONL ───────────────────────────────────────────────────────

def load_bands(path: str) -> list[dict]:
    """读 `--orders` 的 JSONL，返回 `[{"label": str, "orders": list}, ...]`。

    空行、坏 JSON、非对象的行、没有 `orders` 列表的行一律跳过 —— 这份产物是
    逐段 flush 写出来的，进程被杀时最后一行可能是半截，为一行脏数据丢掉整份
    报告不划算。`orders` 里每一笔的校验留给 `pair_trades`（它对脏条目宽容）。

    文件读不了（不存在 / 权限 / 不是 UTF-8）时抛 `OSError` 或
    `UnicodeDecodeError`，由 CLI 转成退出码 2。
    """
    bands = []
    with open(path, "r", encoding="utf-8-sig") as handle:
        for line in handle:
            text = line.strip()
            if not text:
                continue
            try:
                payload = json.loads(text)
            except ValueError:                  # 含 JSONDecodeError
                continue
            if not isinstance(payload, dict):
                continue
            orders = payload.get("orders")
            if not isinstance(orders, list):
                continue
            bands.append({"label": _text(payload.get("label")), "orders": orders})
    return bands


# ── 纯函数：FIFO 配对 ──────────────────────────────────────────────────────

def _build_trade(code: str, buy: dict, sell: dict) -> dict:
    """把一对买入 / 卖出折成一条 trade（键顺序即契约顺序，直接进 JSON 好 diff）。"""
    buy_price = buy["buy_price"]
    sell_price = _num(sell.get("price"))
    ret = None
    if buy_price is not None and buy_price > 0 and sell_price is not None:
        ret = (sell_price - buy_price) / buy_price
    return {
        "code": code,
        "buy_date": buy["buy_date"],
        "sell_date": _text(sell.get("date"))[:10],
        "buy_price": buy_price,
        "sell_price": sell_price,
        "notional": buy["notional"],
        "ret": ret,
        "reason": _text(sell.get("reason")),
    }


def pair_trades(orders):
    """按代码 FIFO 把 orders 配成买卖对，返回 `(trades, stats)`。

    `trades` 每条：`{code, buy_date, sell_date, buy_price, sell_price, notional,
    ret, reason}`；`ret` 是比例（0.1 = +10%），买卖价不成立时为 None。

    `stats` 只有两个计数：`unpaired`（买入没等到卖出，区间末尾未平仓）与
    `skipped`（卖出没有对应买入 —— 脏数据，或该仓位是在别的 `label` 里建的）。
    非 dict 条目、认不出的 action 静默忽略，两边都不计数：那不是「配对失败」，
    是这行根本不是订单。

    已知限制：一笔卖出只平掉一笔买入，不做部分平仓拆分 —— 引擎总是整仓卖出。
    """
    queues: dict[str, deque] = {}
    trades: list[dict] = []
    skipped = 0

    for order in orders or ():
        if not isinstance(order, dict):
            continue
        side = _side(order.get("action"))
        if side is None:
            continue
        code = _text(order.get("code"))
        if side == "buy":
            queues.setdefault(code, deque()).append({
                "buy_date": _text(order.get("date"))[:10],
                "buy_price": _num(order.get("price")),
                "notional": _notional(order),
            })
            continue
        queue = queues.get(code)
        if not queue:
            skipped += 1
            continue
        trades.append(_build_trade(code, queue.popleft(), order))

    unpaired = sum(len(queue) for queue in queues.values())
    return trades, {"unpaired": unpaired, "skipped": skipped}


# ── 纯函数：已实现波动率 ───────────────────────────────────────────────────

def realized_vol(closes, lookback: int = DEFAULT_LOOKBACK):
    """`closes` 尾部 `lookback` 个日收益的样本标准差 × sqrt(252)；算不出返回 None。

    只取**最后** `lookback` 个有效收益：窗口右端就是调用方给的最后一根收盘价
    （`entry_vol` 保证它是买入日），所以天然不会看未来。

    有效收益少于 `lookback` 个就返回 None（历史不够长、停牌、数据缺口都走这条
    路）。收盘价 ≤ 0 或非有限值的点直接跳过 —— 它两侧的收益都不成立，跳过比
    算一个负数开方出来的假波动率诚实。`lookback < 2` 也返回 None：一个样本算
    不出样本标准差。
    """
    window = _as_int(lookback)
    if window is None or window < MIN_LOOKBACK:
        return None

    source = [] if closes is None else closes
    values = []
    for item in source:
        number = _num(item)
        if number is None or not math.isfinite(number) or number <= 0:
            values.append(None)             # 跳过该点，它两侧的收益一起作废
        else:
            values.append(number)

    returns = []
    for previous, current in zip(values, values[1:]):
        if previous is None or current is None:
            continue
        returns.append(current / previous - 1.0)
    if len(returns) < window:
        return None
    sample = returns[-window:]
    try:
        deviation = statistics.stdev(sample)
    except statistics.StatisticsError:      # 理论上到不了这里（window >= 2）
        return None
    return deviation * math.sqrt(TRADING_DAYS)


# ── 行情入口（唯一碰 bar_store 的地方） ────────────────────────────────────

def _window_start(end_text: str, lookback: int):
    """窗口左端：按自然日给足余量（1.5 倍交易日 + 节假日），解析不了返回 None。"""
    day = _parse_date(end_text)
    if day is None:
        return None
    span = max(int(lookback), MIN_LOOKBACK) * 2 + 10
    return (day - timedelta(days=span)).isoformat()


def _frame_closes(frame, end_date: str) -> list[float]:
    """从 `bar_store.load_bars` 的 DataFrame 里取 `<= end_date` 的收盘价。

    二次过滤不是多余：`load_bars` 已经用 `end` 限制过，但测试 / 历史快照可能
    给回一整段，这里再挡一次未来数据。列缺失或不是 DataFrame 形状时返回 []。
    """
    if frame is None:
        return []
    try:
        days = list(frame["date"])
        closes = list(frame["close"])
    except (KeyError, TypeError, ValueError):
        return []
    picked = []
    for day, close in zip(days, closes):
        text = _text(day)[:10]
        if end_date and text and text > end_date:
            continue
        picked.append(close)
    return picked


def entry_vol(code, date_str, lookback: int = DEFAULT_LOOKBACK):
    """单只票在买入日的年化波动率（比例）；取不到数据返回 None。

    全脚本唯一的行情入口：延迟 import `bar_store`，只读、不写库。异常一律吞掉
    返回 None —— 一只票读不到 K 线只该让这笔成交进 `skipped_vol`，不该让整份
    报告失败。测试打桩本函数即可完全不碰 Mongo。
    """
    end = _text(date_str)[:10]
    start = _window_start(end, _as_int(lookback, DEFAULT_LOOKBACK) or DEFAULT_LOOKBACK)
    if start is None:
        return None
    try:
        from backend.engine import bar_store
        frame = bar_store.load_bars(_text(code), start, end)
    except Exception:                       # noqa: BLE001 - 诊断脚本不因行情失败而崩
        return None
    return realized_vol(_frame_closes(frame, end), lookback)


def attach_vol(trades, lookback: int = DEFAULT_LOOKBACK):
    """给每笔成交补上买入日波动率，返回 `(可用的成交, 算不出的笔数)`。

    `entry_vol` 按 `(code, buy_date)` 缓存：同一只票在同一天可能成交多次（分批
    买入、同一天回补），重复读 K 线既慢又没必要。补上的 `vol` 是比例，原 trade
    不就地改写（返回副本），调用方拿到的仍是干净输入。
    """
    cache: dict[tuple[str, str], float | None] = {}
    usable: list[dict] = []
    skipped = 0
    for trade in trades or ():
        if not isinstance(trade, dict):
            skipped += 1
            continue
        key = (_text(trade.get("code")), _text(trade.get("buy_date")))
        if key not in cache:
            try:
                cache[key] = entry_vol(key[0], key[1], lookback)
            except Exception:               # noqa: BLE001 - 打桩函数抛错也只算这一笔
                cache[key] = None
        vol = cache[key]
        if vol is None:
            skipped += 1
            continue
        row = dict(trade)
        row["vol"] = vol
        usable.append(row)
    return usable, skipped


# ── 纯函数：分桶与汇总 ─────────────────────────────────────────────────────

def _vol_value(trade):
    """trade 的 `vol`（比例）；缺失 / 非有限值返回 None。"""
    value = _num(trade.get("vol"))
    if value is None or not math.isfinite(value):
        return None
    return value


def _metrics(group) -> dict:
    """一组成交的六项指标（`vol_mean` 等一律百分数，保留 2 位）。

    `n` 是组内成交笔数；`ret_mean` / `ret_median` 只统计 `ret` 非 None 的成交，
    `stop_share` 的分母是 `n`（止损是一笔成交的属性，与收益能不能算无关）。
    """
    group = list(group or ())
    n = len(group)
    vols = [value for value in (_vol_value(t) for t in group) if value is not None]
    notionals = [value for value in (_num(t.get("notional")) for t in group)
                 if value is not None]
    rets = [value for value in (_num(t.get("ret")) for t in group)
            if value is not None]
    stops = sum(1 for t in group if _text(t.get("reason")).startswith(STOP_PREFIX))
    return {
        "n": n,
        "vol_mean": _round2(statistics.fmean(vols) * 100.0) if vols else None,
        "notional_mean": _round2(statistics.fmean(notionals)) if notionals else None,
        "ret_mean": _round2(statistics.fmean(rets) * 100.0) if rets else None,
        "ret_median": _round2(statistics.median(rets) * 100.0) if rets else None,
        "stop_share": _round2(stops / n * 100.0) if n else None,
    }


def bucketize(trades, buckets: int = DEFAULT_BUCKETS) -> list[dict]:
    """按波动率升序等笔数分桶，返回 `buckets` 行（空桶也占一行）。

    每行 `{index, n, vol_mean, notional_mean, ret_mean, ret_median, stop_share}`，
    `index` 从 1 开始（1 = 波动率最低）。切法是 `divmod(n, k)`，前 `n % k` 桶各
    多 1 笔，所以桶大小最多差 1 笔。同一波动率的成交按 `(code, buy_date)` 兜底
    排序：输入顺序打乱，分桶结果仍逐字节一致。

    没有 `vol` 的成交直接跳过（正常情况下 `attach_vol` 已经滤过一遍，这里是
    纯函数层的防御）。`buckets` 不在 1..10 抛 `ValueError` —— CLI 会先挡一次。
    """
    count = _as_int(buckets)
    if count is None or not (MIN_BUCKETS <= count <= MAX_BUCKETS):
        raise ValueError(
            f"buckets 只能是 {MIN_BUCKETS}..{MAX_BUCKETS}，收到 {buckets!r}")

    rows = [trade for trade in (trades or ())
            if isinstance(trade, dict) and _vol_value(trade) is not None]
    rows.sort(key=lambda trade: (_vol_value(trade),
                                 _text(trade.get("code")),
                                 _text(trade.get("buy_date"))))

    base, remainder = divmod(len(rows), count)
    result = []
    cursor = 0
    for index in range(1, count + 1):
        size = base + (1 if index <= remainder else 0)
        group = rows[cursor:cursor + size]
        cursor += size
        result.append({"index": index, **_metrics(group)})
    return result


# ── 纯函数：输出 ───────────────────────────────────────────────────────────

def _ascii_safe(text) -> str:
    """把非 ASCII 字符转义，保证表格行是纯 ASCII（cp1252 控制台也不会炸）。"""
    return str(text).encode("ascii", "backslashreplace").decode("ascii")


def _clip(text: str, width: int) -> str:
    """截到 `width` 个字符，只有真截断了才补 `...`。"""
    if width <= 0 or len(text) <= width:
        return text
    if width <= 3:
        return text[:width]
    return text[:width - 3] + "..."


def _short_path(path, width: int = _HEADER_PATH_WIDTH) -> str:
    """表头里的路径：超长时保留**尾部**（文件名比盘符有用）。"""
    text = _ascii_safe(_text(path))
    if len(text) <= width:
        return text
    return "..." + text[-(width - 3):]


def _fmt_num(value, *, signed: bool = False) -> str:
    """两位小数的单元格；缺值写 `-`。`signed` 给收益列显式加号。"""
    number = _num(value)
    if number is None or not math.isfinite(number):
        return DASH
    if number == 0:
        number = 0.0                    # 别打印 "-0.00"
    return f"{number:+.{2}f}" if signed else f"{number:.2f}"


def _row_cells(label, data) -> list[str]:
    """一行表格的 7 个单元格（顺序即 `_COLUMNS`）。"""
    data = data if isinstance(data, dict) else {}
    return [
        str(label),
        str(_as_int(data.get("n"), 0) or 0),
        _fmt_num(data.get("vol_mean")),
        _fmt_num(data.get("notional_mean")),
        _fmt_num(data.get("ret_mean"), signed=True),
        _fmt_num(data.get("ret_median"), signed=True),
        _fmt_num(data.get("stop_share")),
    ]


def _render_table(table) -> list[str]:
    """按 `_COLUMNS` 对齐的纯文本表格：表头、分隔线、数据行、分隔线。"""
    widths = [max(len(row[index]) for row in table)
              for index in range(len(table[0]))]
    separator = "-" * (sum(widths) + 2 * (len(widths) - 1))
    lines = []
    for position, row in enumerate(table):
        cells = []
        for index, value in enumerate(row):
            gap = " " * max(0, widths[index] - len(value))
            cells.append(value + gap if _COLUMNS[index][1] == "left"
                         else gap + value)
        lines.append("  ".join(cells).rstrip())
        if position == 0:
            lines.append(separator)
    lines.append(separator)
    return lines


def _header_line(info: dict) -> str:
    """第一行：orders 路径 + lookback + 桶数 + 行数 / 成交数。"""
    return (f"vol_profile orders={_short_path(info.get('orders'))} "
            f"lookback={_as_int(info.get('lookback'), DEFAULT_LOOKBACK)} "
            f"buckets={_as_int(info.get('bucket_count'), DEFAULT_BUCKETS)} "
            f"lines={_as_int(info.get('lines'), 0)} "
            f"trades={_as_int(info.get('trades'), 0)}")


def _counter_line(info: dict) -> str:
    """第二行：配对与取数的账（跳过卖出 / 未平仓 / 算不出波动率）。"""
    line = (f"matched={_as_int(info.get('matched'), 0)} "
            f"unpaired={_as_int(info.get('unpaired'), 0)} "
            f"skipped_sell={_as_int(info.get('skipped'), 0)} "
            f"skipped_vol={_as_int(info.get('skipped_vol'), 0)} "
            f"labels={len(info.get('labels') or ())}")
    wanted = _text(info.get("label"))
    if wanted:
        # 截短是为了整行仍 < 100 字符（完整 label 在 --json 的 labels 里）。
        line += f" label~{_clip(_ascii_safe(wanted), 16)}"
    return line


def _compare_line(buckets) -> str:
    """最低与最高**非空**桶的对比：平均买入金额之比、平均收益之差。

    空桶（成交数少于桶数时尾部会出现）不参与比较 —— 拿一个 n=0 的桶当「高
    波动组」只会打印一行 n/a。收益差是百分点（pp），不是百分比变化。
    """
    filled = [row for row in (buckets or ())
              if isinstance(row, dict) and (_as_int(row.get("n"), 0) or 0) > 0]
    if len(filled) < 2:
        return "low vs high: n/a (need at least 2 non-empty buckets)"

    low, high = filled[0], filled[-1]
    low_notional = _num(low.get("notional_mean"))
    high_notional = _num(high.get("notional_mean"))
    ratio = None
    if low_notional and high_notional is not None:
        ratio = high_notional / low_notional
    low_ret = _num(low.get("ret_mean"))
    high_ret = _num(high.get("ret_mean"))
    diff = None
    if low_ret is not None and high_ret is not None:
        diff = high_ret - low_ret

    ratio_text = "n/a" if ratio is None else f"{ratio:.2f}x"
    diff_text = "n/a" if diff is None else f"{diff:+.2f}pp"
    return (f"low(b{low.get('index')}) vs high(b{high.get('index')}): "
            f"notional {ratio_text} (top/bottom)  ret {diff_text} (top-bottom)")


def format_report(buckets, totals, meta=None) -> list[str]:
    """把桶与合计排成人可读的纯 ASCII 多行文本（返回行列表，CLI 逐行 print）。

    `meta` 是 `main` 拼的输入信息：`{orders, lookback, bucket_count, labels,
    lines, trades, matched, unpaired, skipped, skipped_vol, label}`；缺键按 0 /
    默认值显示，不抛异常 —— 报告是人的最后一步，坏行不该把整份表格带下去。
    """
    info = meta if isinstance(meta, dict) else {}
    rows = [row for row in (buckets or ()) if isinstance(row, dict)]
    total = totals if isinstance(totals, dict) else {}

    table = [["bucket", "n", "vol%", "notional", "ret%", "ret_med%", "stop%"]]
    for position, row in enumerate(rows, start=1):
        table.append(_row_cells(row.get("index", position), row))
    table.append(_row_cells("TOTAL", total))

    lines = [_header_line(info), _counter_line(info)]
    lines.extend(_render_table(table))
    lines.append(_compare_line(rows))
    return lines


def build_json(buckets, totals, meta=None) -> dict:
    """`--json` 的整个对象（键顺序固定，方便和上一版 diff）。

    `totals` 是全部可用成交的合计（与 TOTAL 行同一份数字）再并入配对计数；
    `buckets` 里每行只有 `index, n, vol_mean, notional_mean, ret_mean,
    ret_median, stop_share` 七个键。计数键叫 `bucket_count`：规范里 `buckets`
    同时被写成计数和数组，JSON 不允许重名键，数组保留 `buckets`。
    """
    info = meta if isinstance(meta, dict) else {}
    return {
        "orders": _text(info.get("orders")),
        "lookback": _as_int(info.get("lookback"), DEFAULT_LOOKBACK),
        "bucket_count": _as_int(info.get("bucket_count"), DEFAULT_BUCKETS),
        "labels": [_text(label) for label in (info.get("labels") or ())],
        "totals": dict(totals or {}),
        "buckets": [dict(row) for row in (buckets or ())
                    if isinstance(row, dict)],
    }


# ── CLI ────────────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.vol_profile",
        description="按买入时点波动率分桶统计回测成交的金额与收益（只读诊断）。",
        epilog=("示例：python -m backend.scripts.vol_profile "
                "--orders wf_orders.jsonl --label baseline --buckets 5"),
    )
    parser.add_argument("--orders", required=True, metavar="PATH",
                        help=("backtest_walk_forward.py --orders 产出的 JSONL，"
                              "每行 {\"label\": ..., \"orders\": [...]}"))
    parser.add_argument("--lookback", type=int, default=DEFAULT_LOOKBACK, metavar="N",
                        help=(f"计算波动率用的交易日数（默认 {DEFAULT_LOOKBACK}，"
                              f"至少 {MIN_LOOKBACK}）"))
    parser.add_argument("--buckets", type=int, default=DEFAULT_BUCKETS, metavar="N",
                        help=(f"等笔数分桶的桶数（默认 {DEFAULT_BUCKETS}，"
                              f"范围 {MIN_BUCKETS}..{MAX_BUCKETS}）"))
    parser.add_argument("--label", default=None, metavar="TEXT",
                        help="只分析 label 含该子串的行")
    parser.add_argument("--json", action="store_true",
                        help="输出一个 JSON 对象而不是表格")
    return parser


def _fail(message: str) -> int:
    """致命错误：stderr + 退出码 2（参数 / 文件 / 取数失败都走这里）。"""
    print(f"错误：{message}", file=sys.stderr)
    return 2


def _validate_args(args) -> str | None:
    """语义校验，返回错误文本；None 表示通过（argparse 只保证是整数）。"""
    lookback = _as_int(args.lookback)
    if lookback is None or lookback < MIN_LOOKBACK:
        return (f"--lookback 至少 {MIN_LOOKBACK}（样本标准差至少要两个收益），"
                f"收到 {args.lookback!r}")
    buckets = _as_int(args.buckets)
    if buckets is None or not (MIN_BUCKETS <= buckets <= MAX_BUCKETS):
        return (f"--buckets 只能是 {MIN_BUCKETS}..{MAX_BUCKETS}，"
                f"收到 {args.buckets!r}")
    return None


def _labels(bands) -> list[str]:
    """分析过的 label：去重、保持首次出现顺序；空 label 不列。"""
    seen: list[str] = []
    for band in bands or ():
        label = _text((band or {}).get("label"))
        if label and label not in seen:
            seen.append(label)
    return seen


def main(argv=None) -> int:
    """入口：返回退出码（不抛 SystemExit），0 成功 / 2 参数或数据问题。"""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse 自己已经打过 usage：`--help` 是 0，其余（缺 --orders、类型错）是 2。
        return 0 if not exc.code else 2

    problem = _validate_args(args)
    if problem is not None:
        return _fail(problem)

    try:
        bands = load_bands(args.orders)
    except FileNotFoundError:
        return _fail(f"读不了 --orders {args.orders}：文件不存在")
    except UnicodeDecodeError:
        return _fail(f"读不了 --orders {args.orders}：不是 UTF-8 文本")
    except OSError as exc:
        return _fail(f"读不了 --orders {args.orders}：{exc.strerror or exc}")

    wanted = _text(args.label)
    if wanted:
        bands = [band for band in bands if wanted in band["label"]]
        if not bands:
            return _fail(f"--label {wanted!r} 没有匹配到任何行")

    if not bands:
        return _fail(f"--orders {args.orders} 里没有可分析的行"
                     "（需要 backtest_walk_forward --orders 产出的 JSONL）")

    trades: list[dict] = []
    unpaired = skipped = 0
    for band in bands:
        matched, counters = pair_trades(band["orders"])
        trades.extend(matched)
        unpaired += counters["unpaired"]
        skipped += counters["skipped"]

    if not trades:
        return _fail("配对后没有已平仓成交（每个 label 内按代码 FIFO 配对；"
                     "只有买入没有卖出时无成交可分析）")

    usable, skipped_vol = attach_vol(trades, args.lookback)
    if not usable:
        return _fail(f"{len(trades)} 笔已平仓成交都算不出买入日波动率"
                     f"（lookback={args.lookback}），无法分桶")

    buckets = bucketize(usable, args.buckets)
    totals = _metrics(usable)
    totals.update({
        "trades": len(trades),
        "unpaired": unpaired,
        "skipped": skipped,
        "skipped_vol": skipped_vol,
    })
    meta = {
        "orders": args.orders,
        "lookback": args.lookback,
        "bucket_count": args.buckets,
        "labels": _labels(bands),
        "lines": len(bands),
        "trades": len(trades),
        "matched": len(trades),
        "unpaired": unpaired,
        "skipped": skipped,
        "skipped_vol": skipped_vol,
        "label": wanted,
    }

    if args.json:
        print(json.dumps(build_json(buckets, totals, meta), ensure_ascii=False))
    else:
        for line in format_report(buckets, totals, meta):
            print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
