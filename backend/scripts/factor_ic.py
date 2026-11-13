"""技术分横截面预测力研究：月末 Rank IC 与分层收益。

研究问题
--------
`qbot_strategies.evaluate_symbol()` 给出的技术分，对未来 N 个交易日的收益有没有
横截面预测力？单看某次选股赚没赚钱回答不了：一次行情的涨跌可能只是风格配合。
这里把它拆成可比较的读数：

1. 用 `IDX000300` 的日线取交易日历，`month_ends_from_dates()` 取每个自然月最后
   一个交易日作为观测日（月末换手频率低，避免日频因子高度自相关把样本撑大）；
2. 每个观测日对每只代码调 `evaluate_symbol(code, as_of_date=月末)` 取 `score`；
   `evaluable=False` 的标的（历史 K 线不足）直接跳过 —— 它的 0.5 是占位值，
   记进 IC 只会把「没数据」伪装成「中性」；
3. 用同一只代码的收盘序列算未来 `horizon` 个交易日的收益
   `(P[t+h] - P[t]) / P[t]`；
4. 每个观测日做一次 Spearman 秩相关（Rank IC），再对 IC 序列算均值、中位数、
   样本标准差与 t 值 `mean / std * sqrt(n)`；
5. 按 score 在组内切 `n` 个分位，跨月合并同一分位的未来收益，看单调性。

读数口径
--------
* `ic_by_month` 里保留 `None`：某月只有 1~2 只可评标的、或分数/收益全相同时，
  相关性无定义。把它写成 0 会让「没算出来」和「算出来是 0」混为一谈。
* `n_months` 只数**有效** IC 的月份，`n_points` 数实际进入计算的观测点；t 值的
  `n` 用的是前者（一个月的 IC 只是一个观测，不是一天一个观测）。
* `std` 用样本标准差（除以 n-1），与 `engine.factor_ic._std` 的口径一致；只有
  一个月时记 0.0，t 由「std=0 或 n<2」的守卫置 None。
* 分位切法：组内按 score 升序排名，前 n-1 组各吃 `len // n` 个，最后一组吃余数。
  某日可评标的少于 n 只时该日不参与分层 —— 切不出 n 份，硬切会把整天的点都塞
  进最后一组，Q1~Q(n-1) 全是空的，反而制造假象。
* 区间末尾 `horizon` 个交易日内的月末没有前向收益，这些点自然缺席；所以最后
  一到两个观测月通常不进样本，这是截断而不是缺数据。

只读与依赖分层
--------------
本脚本是研究尺子：只调用 `bar_store.load_bars()` 与 `evaluate_symbol()`，不写库、
不联网补 K 线、不 commit。模块顶层只 import 标准库；pandas、Mongo 与引擎全部收
在 `load_market_data()` 里惰性 import，所以 `--help` 和单测都不会连库。

`load_market_data()` 是唯一的真实数据入口，也是单测的注入点：
`mock.patch("backend.scripts.factor_ic.load_market_data", ...)` 之后 `main()` 走的
仍是完整的校验 → 汇总 → 报告 → JSON 路径，不需要 Mongo 或 pandas。

按类别分组（--group-by kind）
------------------------------
`--group-by kind` 把观测点按标的类别拆成 `etf` / `stock` 两组：先打总体（与
`--group-by none` 逐字节一致），再逐组打小结与分桶表。类别判定只有一处来源：
`backend.engine.instrument_kind.is_etf_code()`，在 `classify_code()` 内部才
惰性 import（模块顶层仍然只有标准库）。无法判定的代码归 `stock` —— 把「不
认识」当成个股，好过当成第三类资产。

JSON 在 `kind` 模式下多一个 `groups` 键，顺序固定 `etf`、`stock`；某组一个点
都没有时它照常出现（`n_points=0`、`n_months=0`、`mean=None`），报告里写
`n/a`，不静默丢组、也不崩。

输出
----
表头与报告是纯 ASCII（定宽，行宽 <= 100）；中文只出现在注释与文档字符串里。
进度按「每处理完一个自然月」打一行到 stderr，形如 `[ic] 2024-01 n=37`，长跑时
能看出是不是卡在某个月。

退出码
------
0 正常（含「没有可用观测点」这种有结果但样本为空的情况）；2 参数/文件/取数错误
（只打一行错误，不抛栈）。
"""
from __future__ import annotations

import argparse
import datetime
import json
import logging
import math
import os
import re
import statistics
import sys

logger = logging.getLogger(__name__)

# ── 默认值与常量 ────────────────────────────────────────────────────────────

DEFAULT_START = "2023-01-01"
DEFAULT_END = "2026-11-01"
DEFAULT_HORIZON = 20
DEFAULT_QUANTILES = 5

#: 交易日历用的基准指数。它只用来取「哪些天开市」，不参与评分。
CALENDAR_CODE = "IDX000300"

#: `--group-by kind` 的分组键，顺序即报告与 JSON 里的固定顺序（ETF 在前）。
GROUP_KEYS = ("etf", "stock")

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class _UsageError(Exception):
    """参数/清单错误：`main()` 捕获后打一行错误、返回 2。"""


# ── 小工具 ──────────────────────────────────────────────────────────────────

def _as_float(value) -> float | None:
    """有意义的有限浮点数，否则 None。

    bool 是 int 的子类，`float(True) == 1.0` 会把标记位当成数值；NaN/inf 会让
    排序、均值、相关系数全部静默污染，所以在入口处一并挡掉。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _finite_list(values) -> list[float] | None:
    """逐个转 float；有一个不是有限数就整列作废（返回 None）。"""
    result: list[float] = []
    for value in values:
        number = _as_float(value)
        if number is None:
            return None
        result.append(number)
    return result


def _parse_day(value) -> datetime.date | None:
    """`YYYY-MM-DD` → date；格式/合法性不对返回 None（调用方决定跳过还是报错）。"""
    text = str(value if value is not None else "").strip()
    if not _DATE_RE.match(text):
        return None
    try:
        return datetime.date.fromisoformat(text)
    except ValueError:
        return None


def _fmt(value, digits: int = 4, signed: bool = True) -> str:
    """定宽数值：带符号 4 位小数；None 写 `-`；把 -0.0000 归成 +0.0000。"""
    number = _as_float(value)
    if number is None:
        return "-"
    if abs(number) < 0.5 * 10 ** (-digits):
        number = 0.0
    return f"{number:+.{digits}f}" if signed else f"{number:.{digits}f}"


def _fmt_pct(value, digits: int = 2) -> str:
    """收益率转百分数：`+1.23%`；None 写 `-`。"""
    number = _as_float(value)
    if number is None:
        return "-"
    percent = number * 100.0
    if abs(percent) < 0.5 * 10 ** (-digits):
        percent = 0.0
    return f"{percent:+.{digits}f}%"


def _fmt_int(value) -> str:
    """整数列；None/脏值写 `-`。"""
    number = _as_float(value)
    return "-" if number is None else str(int(number))


# ── 纯函数：秩与相关 ────────────────────────────────────────────────────────

def rank_average(values: list[float]) -> list[float]:
    """平均秩（1 起）：并列值取它们名次的平均值。

    例：`[10, 20, 20, 30] -> [1.0, 2.5, 2.5, 4.0]`。
    秩与输入等长、按原位置返回；调用方负责保证值是有限数（NaN 的相等比较
    恒为 False，会把它拆成互不相等的名次）。
    """
    items = list(values or ())
    count = len(items)
    order = sorted(range(count), key=lambda index: items[index])
    ranks = [0.0] * count
    start = 0
    while start < count:
        end = start
        while end + 1 < count and items[order[end + 1]] == items[order[start]]:
            end += 1
        average = (start + end) / 2.0 + 1.0
        for position in range(start, end + 1):
            ranks[order[position]] = average
        start = end + 1
    return ranks


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    """Pearson 相关；任一列方差为 0 时无定义（返回 None）。"""
    count = len(xs)
    if count < 2:
        return None
    mean_x = sum(xs) / count
    mean_y = sum(ys) / count
    covariance = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    spread_x = math.sqrt(sum((x - mean_x) ** 2 for x in xs))
    spread_y = math.sqrt(sum((y - mean_y) ** 2 for y in ys))
    if spread_x == 0.0 or spread_y == 0.0:
        return None
    # 浮点误差可能给出 1.0000000000000002，夹回 [-1, 1]。
    return max(-1.0, min(1.0, covariance / (spread_x * spread_y)))


def spearman(xs: list[float], ys: list[float]) -> float | None:
    """Spearman 秩相关：先取平均秩，再在秩上算 Pearson。

    长度不等、长度 < 3、任一列全相同（含含非有限值）→ None。长度 < 3 不是
    数学上不能算，而是两三个点的秩相关没有横截面意义，早点拒绝比事后解释便宜。
    结果保留 12 位小数，压掉完全单调时的浮点尾差（0.9999999999999998）。
    """
    if len(xs) != len(ys) or len(xs) < 3:
        return None
    left = _finite_list(xs)
    right = _finite_list(ys)
    if left is None or right is None:
        return None
    if len(set(left)) < 2 or len(set(right)) < 2:
        return None
    rho = _pearson(rank_average(left), rank_average(right))
    if rho is None:
        return None
    # 完全单调时浮点可能给出 0.9999999999999998；保留 12 位小数，顺便让
    # 「每个月 IC 都是 1」在跨月聚合时真的得到 std=0，而不是 1e-16 的噪声。
    return round(rho, 12)


# ── 纯函数：日期与收益 ──────────────────────────────────────────────────────

def month_ends_from_dates(dates: list[str]) -> list[str]:
    """交易日列表 → 每个自然月最后一个交易日，升序。

    输入不要求有序，重复日期自动去重；跨年、只有一个月、最后一个月都正常处理。
    无法解析的条目跳过 —— 库里的脏日期不该让整轮研究跑不动，但也不该被当成
    某个有效月份的最后一天。
    """
    latest: dict[tuple[int, int], datetime.date] = {}
    for raw in dates or ():
        day = _parse_day(raw)
        if day is None:
            continue
        key = (day.year, day.month)
        current = latest.get(key)
        if current is None or day > current:
            latest[key] = day
    return [latest[key].isoformat() for key in sorted(latest)]


def forward_returns(closes: list[tuple[str, float]],
                    horizon: int) -> dict[str, float]:
    """`{日期: horizon 个交易日之后的收益率}`。

    `closes` 是按日期升序的 `(日期, 收盘)`；尾部不足 horizon 的日期不出现。
    收益按 `(P[t+h] - P[t]) / P[t]` 算，不做复权调整 —— 输入应当已是同一复权
    口径的收盘价。基准价非正或任一端非有限值的点跳过（除以 0 只会得到 inf）。
    """
    if horizon < 1:
        raise ValueError(f"horizon must be >= 1, got {horizon!r}")
    pairs = [(str(date)[:10], _as_float(close)) for date, close in closes or ()]
    result: dict[str, float] = {}
    for index in range(len(pairs) - horizon):
        date0, close0 = pairs[index]
        _date1, close1 = pairs[index + horizon]
        if close0 is None or close1 is None:
            continue
        if close0 <= 0.0 or close1 <= 0.0:
            continue
        result[date0] = (close1 - close0) / close0
    return result


# ── 纯函数：横截面 IC ───────────────────────────────────────────────────────

def cross_section_ic(points: list[dict]) -> dict:
    """按日期分组的 Rank IC 序列与汇总统计。

    `points` 每项 `{"date", "code", "score", "fwd"}`。每个日期算一次
    `spearman(score, fwd)`；有效 IC 再汇总成 mean / median / std / t。

    返回键固定为 `ic_by_month`、`mean`、`median`、`std`、`t`、`n_months`、
    `n_points`。`ic_by_month` 里无定义的日期保留 `None`；`n_months` 只数有效
    IC，`n_points` 数所有可用的 (日期, 标的) 观测（含 IC 为 None 的日期）。
    t = mean / std * sqrt(n)，样本 std；std=0 或 n<2 → None。
    """
    groups: dict[str, list[tuple[float, float]]] = {}
    n_points = 0
    for point in points or ():
        if not isinstance(point, dict):
            continue
        date = str(point.get("date") or "").strip()
        score = _as_float(point.get("score"))
        forward = _as_float(point.get("fwd"))
        if not date or score is None or forward is None:
            continue
        groups.setdefault(date, []).append((score, forward))
        n_points += 1

    ic_by_month: dict[str, float | None] = {}
    values: list[float] = []
    for date in sorted(groups):
        pairs = groups[date]
        rho = spearman([pair[0] for pair in pairs],
                       [pair[1] for pair in pairs])
        ic_by_month[date] = rho
        if rho is not None:
            values.append(rho)

    n_months = len(values)
    mean = statistics.fmean(values) if values else None
    median = statistics.median(values) if values else None
    if n_months >= 2:
        std: float | None = statistics.stdev(values)
    elif n_months == 1:
        # 一个月的 IC 序列没有离散度可言；记 0.0 而不是 None，让「只有一个月」
        # 和「根本没算出 IC」在报告里仍然能靠 n_months 区分。
        std = 0.0
    else:
        std = None
    if n_months < 2 or std is None or std == 0.0:
        t = None
    else:
        t = mean / std * math.sqrt(n_months)  # type: ignore[operator]

    return {
        "ic_by_month": ic_by_month,
        "mean": mean,
        "median": median,
        "std": std,
        "t": t,
        "n_months": n_months,
        "n_points": n_points,
    }


# ── 纯函数：分层收益 ────────────────────────────────────────────────────────

def quantile_returns(points: list[dict], n: int = 5) -> list[dict]:
    """按日期切 n 个 score 分位，跨月合并同一分位的未来收益。

    每个日期组内按 score 升序排名（并列按 code 稳定排序），前 n-1 组各取
    `len // n` 个，最后一组吃余数。返回 `{"quantile": 1..n, "n", "mean_fwd",
    "median_fwd"}`，按分位升序；没有任何可用日期时返回 `[]`。

    某日可用点数 < n 时整日跳过：切不出 n 份，硬切会把全天的点都塞进最后一组，
    Q1~Q(n-1) 是空桶，报告里的「分层收益」会变成一条假曲线。因此只要返回非空，
    每个分位的 n 都 >= 1。
    """
    if n < 1:
        raise ValueError(f"n must be >= 1, got {n!r}")

    groups: dict[str, list[tuple[float, str, float]]] = {}
    for point in points or ():
        if not isinstance(point, dict):
            continue
        date = str(point.get("date") or "").strip()
        code = str(point.get("code") or "")
        score = _as_float(point.get("score"))
        forward = _as_float(point.get("fwd"))
        if not date or score is None or forward is None:
            continue
        groups.setdefault(date, []).append((score, code, forward))

    buckets: dict[int, list[float]] = {q: [] for q in range(1, n + 1)}
    for date in sorted(groups):
        rows = groups[date]
        if len(rows) < n:
            continue
        rows.sort(key=lambda row: (row[0], row[1]))
        size = len(rows) // n
        for q in range(1, n + 1):
            low = (q - 1) * size
            high = len(rows) if q == n else q * size
            buckets[q].extend(row[2] for row in rows[low:high])

    result: list[dict] = []
    for q in range(1, n + 1):
        values = buckets[q]
        if not values:
            continue
        result.append({
            "quantile": q,
            "n": len(values),
            "mean_fwd": statistics.fmean(values),
            "median_fwd": statistics.median(values),
        })
    return result


# ── 分组：按标的类别 ────────────────────────────────────────────────────────

def classify_code(code) -> str:
    """单个代码 → `"etf"` / `"stock"`；无法判定的代码归 `"stock"`。

    判定口径只有一处：`backend.engine.instrument_kind.is_etf_code()`。它只读
    代码前缀，不查库、不联网；这里**在函数内部**才 import（模块顶层仍然只有
    标准库），所以 `--help`、纯函数与单测都不会因为要分组而加载引擎。

    这个函数就是注入点：单测用
    `mock.patch("backend.scripts.factor_ic.classify_code")` 整段替换它，
    真实的 `is_etf_code` 一次都不会被调用，也就不会连带 pandas/pymongo。

    `is_etf_code()` 认得 `None`、空串、`sh600519`、`600519.SH` 这些写法；实在
    认不出的（不足 6 位数字）它判 False，于是落到 `"stock"`。组名固定
    `etf`/`stock` 是有意的：下游按名字取数，不必先列举可能的取值。
    """
    from backend.engine.instrument_kind import is_etf_code

    return "etf" if is_etf_code(code) else "stock"


def split_by_kind(points: list[dict], classify=None) -> dict[str, list[dict]]:
    """按标的类别拆点：`{"etf": [...], "stock": [...]}`，两个键总是存在。

    `classify(code) -> "etf"|"stock"`，默认 `classify_code()`；显式传参是为了
    让单测注入一个不 import 引擎的桩。返回的两组都在（哪怕是空表），调用方不必
    判空。判定器给出预期外的值（含 None）时归 `stock`，不新造第三组。

    非 dict 的点直接跳过：没有 `code` 就无从分组，也不该被算进任何一组。
    """
    resolver = classify or classify_code
    buckets: dict[str, list[dict]] = {key: [] for key in GROUP_KEYS}
    for point in points or ():
        if not isinstance(point, dict):
            continue
        kind = resolver(point.get("code"))
        if kind not in buckets:
            kind = "stock"
        buckets[kind].append(point)
    return buckets


def group_statistics(points: list[dict], n_quantiles: int,
                     classify=None) -> list[dict]:
    """分组统计：`[{"name", "ic", "quantiles", "n_points", "n_months"}]`。

    顺序固定 `etf`、`stock`。两组的 IC 与分桶各自独立计算：每组内部再按「同一
    月份内横截面」做秩相关，绝不会把两组混在一起排序（混起来算出来的只是「组间
    风格差」，不是因子在组内的预测力）。

    某组没有点时 `cross_section_ic([])` 已给出 `n_points=0 / n_months=0 /
    mean=None`；这个组照常留在结果里，报告与 JSON 不需要特判就能打出 `n/a`。
    """
    buckets = split_by_kind(points, classify=classify)
    result: list[dict] = []
    for name in GROUP_KEYS:
        group_points = buckets[name]
        ic = cross_section_ic(group_points)
        result.append({
            "name": name,
            "ic": ic,
            "quantiles": quantile_returns(group_points, n_quantiles),
            "n_points": ic["n_points"],
            "n_months": ic["n_months"],
        })
    return result


# ── 纯函数：定宽 ASCII 报告 ─────────────────────────────────────────────────

def _table_line(cells: tuple[str, ...], widths: list[int],
                right: tuple[bool, ...]) -> str:
    """按列宽拼一行：数值列右对齐，其余左对齐。"""
    parts = []
    for text, width, align_right in zip(cells, widths, right):
        parts.append(text.rjust(width) if align_right else text.ljust(width))
    return "  ".join(parts)


def _table(headers: tuple[str, ...], rows: list[tuple[str, ...]],
           right: tuple[bool, ...]) -> str:
    """定宽表：表头 + 分隔线 + 数据行；列宽取「表头 + 本批数据」最大值。"""
    widths = []
    for index, header in enumerate(headers):
        widths.append(max([len(header)] + [len(row[index]) for row in rows]))
    lines = [_table_line(headers, widths, right),
             "  ".join("-" * width for width in widths)]
    lines.extend(_table_line(row, widths, right) for row in rows)
    return "\n".join(lines)


def _report_body(summary: dict, quantiles: list[dict],
                 missing: str = "-") -> list[str]:
    """报告正文（标题之外）：小结 → 逐月 IC → 分层收益。

    `missing` 决定缺值怎么排：总体报告写 `-`（「没这个数」），分组报告写
    `n/a`（「这一组量不出来」）。两者都不写 `None` / `nan`。
    """
    def num(value, digits: int = 4) -> str:
        text = _fmt(value, digits=digits)
        return missing if text == "-" else text

    def count(value) -> str:
        text = _fmt_int(value)
        return missing if text == "-" else text

    lines: list[str] = []
    metric_rows = [
        ("mean", num(summary.get("mean"))),
        ("median", num(summary.get("median"))),
        ("std", num(summary.get("std"))),
        ("t", num(summary.get("t"), digits=3)),
        ("n_months", count(summary.get("n_months"))),
        ("n_points", count(summary.get("n_points"))),
    ]
    lines.append("summary")
    lines.append(_table(("metric", "value"), metric_rows, (False, True)))
    lines.append("")

    by_month = summary.get("ic_by_month")
    month_rows: list[tuple[str, ...]] = []
    if isinstance(by_month, dict):
        for date in sorted(by_month):
            month_rows.append((str(date), num(by_month[date])))
    lines.append("IC by month")
    lines.append(_table(("month", "ic"), month_rows, (False, True)))
    if not month_rows:
        lines.append("(none)")
    lines.append("")

    quant_rows: list[tuple[str, ...]] = []
    for row in quantiles:
        quant_rows.append((
            count(row.get("quantile")),
            count(row.get("n")),
            _fmt_pct(row.get("mean_fwd")),
            _fmt_pct(row.get("median_fwd")),
        ))
    lines.append("quantile forward returns (percent)")
    lines.append(_table(("q", "n", "mean%", "median%"), quant_rows,
                        (True, True, True, True)))
    if not quant_rows:
        lines.append("(none)")
    return lines


def format_report(ic: dict, quant: list[dict]) -> str:
    """把 IC 汇总与分层收益排成定宽 ASCII 报告（行宽 <= 100，末行无换行）。

    报告只负责排版，不重算统计：数值一律来自 `cross_section_ic()` /
    `quantile_returns()`。缺值写 `-`，不写 `None`；空表只留表头加一行
    `(none)`，避免把「没数据」误读成「表没打印出来」。

    这是总体报告：`--group-by none` 只走这条路，输出与加分组之前逐字节一致。
    """
    summary = ic if isinstance(ic, dict) else {}
    quantiles = [row for row in (quant or ()) if isinstance(row, dict)]
    lines = ["IC report: technical score vs forward return", ""]
    lines.extend(_report_body(summary, quantiles))
    return "\n".join(lines)


def _insufficient(ic: dict) -> bool:
    """样本不足给一个可读的 IC：一个点都没有，或有效月份 < 2。"""
    points = _as_float(ic.get("n_points")) or 0.0
    months = _as_float(ic.get("n_months")) or 0.0
    return points < 1.0 or months < 2.0


def format_group_report(name: str, ic: dict, quant: list[dict]) -> str:
    """单个分组的小结 + 分桶表；样本不足时多一行 `n/a`，绝不省略整组。

    缺值一律写 `n/a` 而不是 `-`：分组可能「一个点都没有」，那不是「少了个
    数字」，而是「这一组量不出来」。行宽同样 <= 100，纯 ASCII。
    """
    summary = ic if isinstance(ic, dict) else {}
    quantiles = [row for row in (quant or ()) if isinstance(row, dict)]
    lines = [f"group: {name}"]
    if _insufficient(summary):
        lines.append("n/a: too few observations for a usable IC")
    lines.append("")
    lines.extend(_report_body(summary, quantiles, missing="n/a"))
    return "\n".join(lines)


# ── 真实数据 provider（惰性 import，单测的注入点）───────────────────────────

def _frame_dates(frame) -> list[str]:
    """DataFrame 的 `date` 列 → 升序 `YYYY-MM-DD`（去重、跳过脏值）。

    只读日期列，不要求 `close` 存在：日历只需要「哪天开市」。
    """
    if frame is None or getattr(frame, "empty", True):
        return []
    try:
        values = frame["date"].tolist()
    except (KeyError, TypeError, AttributeError):
        return []
    days: set[str] = set()
    for value in values:
        day = _parse_day(str(value)[:10])
        if day is not None:
            days.add(day.isoformat())
    return sorted(days)


def _frame_pairs(frame) -> list[tuple[str, float]]:
    """DataFrame 的 (date, close) → 升序 `(YYYY-MM-DD, 收盘)`。

    同一日期重复出现时后者覆盖前者；非有限/非正的收盘价跳过。日期统一截到
    10 位，兼容 Mongo 字符串与 pandas Timestamp 两种形态。
    """
    if frame is None or getattr(frame, "empty", True):
        return []
    try:
        dates = frame["date"].tolist()
        closes = frame["close"].tolist()
    except (KeyError, TypeError, AttributeError):
        return []
    merged: dict[str, float] = {}
    for raw_date, raw_close in zip(dates, closes):
        day = _parse_day(str(raw_date)[:10])
        close = _as_float(raw_close)
        if day is None or close is None or close <= 0.0:
            continue
        merged[day.isoformat()] = close
    return sorted(merged.items())


def load_market_data(codes: list[str], start: str, end: str,
                     horizon: int) -> dict:
    """真实数据入口：日历 → 月末 → 每只代码的前向收益 → 逐月评分。

    只在这里 import 引擎（`bar_store` / `qbot_strategies`），模块导入本身不碰
    Mongo / pandas。返回 `{"month_ends", "points", "diagnostics"}`：

    * `points` 每项 `{"date", "code", "score", "fwd"}`，只含 `evaluable=True`
      且有前向收益的观测；
    * `diagnostics` 记录没有 K 线的代码数、`evaluable=False` 的跳过数、评分
      异常数，方便判断样本是不是被数据缺口吃掉了。

    每处理完一个月打印一行 `[ic] YYYY-MM n=...` 到 stderr；`n` 是该月真正进入
    样本的观测数，不是尝试评分的代码数。
    """
    from backend.engine import bar_store
    from backend.engine.qbot_strategies import evaluate_symbol

    calendar = _frame_dates(bar_store.load_bars(CALENDAR_CODE, start, end))
    month_ends = month_ends_from_dates(calendar)
    if not month_ends:
        raise RuntimeError(
            f"no trading calendar for {CALENDAR_CODE} between {start} and {end}")

    forward_by_code: dict[str, dict[str, float]] = {}
    codes_without_bars = 0
    for code in codes:
        pairs = _frame_pairs(bar_store.load_bars(code, start, end))
        if len(pairs) < 2:
            codes_without_bars += 1
            continue
        forward_by_code[code] = forward_returns(pairs, horizon)

    points: list[dict] = []
    skipped_not_evaluable = 0
    eval_errors = 0
    for month_end in month_ends:
        month_points = 0
        for code in codes:
            forward = forward_by_code.get(code, {}).get(month_end)
            if forward is None:
                continue
            try:
                result = evaluate_symbol(code, as_of_date=month_end)
            except Exception as exc:               # noqa: BLE001 - 单只失败不拖垮整轮
                eval_errors += 1
                logger.warning("evaluate_symbol failed for %s @ %s: %s",
                               code, month_end, exc)
                continue
            if not isinstance(result, dict) or not result.get("evaluable", False):
                skipped_not_evaluable += 1
                continue
            score = _as_float(result.get("score"))
            if score is None:
                skipped_not_evaluable += 1
                continue
            points.append({"date": month_end, "code": code,
                           "score": score, "fwd": forward})
            month_points += 1
        print(f"[ic] {month_end[:7]} n={month_points}",
              file=sys.stderr, flush=True)

    return {
        "month_ends": month_ends,
        "points": points,
        "diagnostics": {
            "codes": len(codes),
            "codes_without_bars": codes_without_bars,
            "skipped_not_evaluable": skipped_not_evaluable,
            "evaluate_errors": eval_errors,
        },
    }


# ── CLI ─────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    """命令行参数；帮助文本保持 ASCII（报告本身也只输出 ASCII）。"""
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.factor_ic",
        description="Read-only research: month-end Rank IC of technical scores.",
        epilog="Example: python -m backend.scripts.factor_ic "
               "--codes-file data/codes3y.txt --horizon 20 --json ic.json",
    )
    parser.add_argument("--codes-file", required=True, metavar="PATH",
                        help="code list, one per line; '#' starts a comment")
    parser.add_argument("--start", default=DEFAULT_START, metavar="YYYY-MM-DD",
                        help=f"first bar date (default {DEFAULT_START})")
    parser.add_argument("--end", default=DEFAULT_END, metavar="YYYY-MM-DD",
                        help=f"last bar date (default {DEFAULT_END})")
    parser.add_argument("--horizon", type=int, default=DEFAULT_HORIZON,
                        metavar="N",
                        help="forward return horizon in trading days "
                             f"(default {DEFAULT_HORIZON})")
    parser.add_argument("--quantiles", type=int, default=DEFAULT_QUANTILES,
                        metavar="N",
                        help=f"number of score quantiles (default {DEFAULT_QUANTILES})")
    parser.add_argument("--group-by", dest="group_by", default="none",
                        choices=("none", "kind"), metavar="{none,kind}",
                        help="split the report by instrument kind "
                             "(default none; kind = ETF vs stock)")
    parser.add_argument("--json", dest="json_path", default=None, metavar="PATH",
                        help="write the summary (IC + quantiles) as JSON")
    parser.add_argument("--limit", type=int, default=0, metavar="N",
                        help="use only the first N codes (0 = all; debug only)")
    return parser


def _fail(message: str) -> int:
    """致命错误：stderr 一行 + 退出码 2。"""
    print(f"[ic] error: {message}", file=sys.stderr)
    return 2


def _arg_date(value, label: str) -> datetime.date:
    """CLI 日期参数：严格 `YYYY-MM-DD`，否则 `_UsageError`。"""
    text = str(value if value is not None else "").strip()
    if not _DATE_RE.match(text):
        raise _UsageError(f"{label} expects YYYY-MM-DD, got {value!r}")
    try:
        return datetime.date.fromisoformat(text)
    except ValueError:
        raise _UsageError(f"{label} is not a valid date: {value!r}") from None


def _plan(args) -> dict:
    """校验参数并返回规范化后的计划；语义错误一律 `_UsageError`。"""
    start = _arg_date(args.start, "--start")
    end = _arg_date(args.end, "--end")
    if start > end:
        raise _UsageError(f"--start {args.start} is after --end {args.end}")
    if args.horizon < 1:
        raise _UsageError(f"--horizon must be >= 1, got {args.horizon}")
    if args.quantiles < 2:
        raise _UsageError(f"--quantiles must be >= 2, got {args.quantiles}")
    if args.limit < 0:
        raise _UsageError(f"--limit must be >= 0, got {args.limit}")
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "horizon": args.horizon,
        "quantiles": args.quantiles,
        "limit": args.limit,
        "group_by": args.group_by,
    }


def _read_codes_file(path: str) -> list[str]:
    """读代码清单：一行一个，`#` 起注释；去空、去重、保留首次出现顺序。

    代码统一成 6 位（`600519.SH` → `600519`）：同一只票的两种写法不该被算两次。
    `utf-8-sig` 兼容带 BOM 的清单文件。
    """
    codes: list[str] = []
    seen: set[str] = set()
    with open(path, "r", encoding="utf-8-sig") as handle:
        for line in handle:
            text = line.split("#", 1)[0].strip()
            if not text:
                continue
            code = text.split(".")[0].zfill(6)
            if code in seen:
                continue
            seen.add(code)
            codes.append(code)
    return codes


def _write_json(path: str, payload: dict) -> None:
    """写 JSON（父目录不存在就建）；失败抛 OSError，由 main() 转成退出码 2。"""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def _payload_points(payload) -> list | None:
    """provider 返回值 → 观测点列表。

    正常路径是 `{"points": [...]}`；同时容忍直接返回 list，方便外部脚本或
    单测用更轻的桩替换 provider。返回 None 表示形状不合法。
    """
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        points = payload.get("points")
        if points is None:
            return []
        if isinstance(points, list):
            return points
    return None


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：始终返回 int，不把 SystemExit / 栈甩给调用方。"""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse 自己已经打过 usage/错误：--help 是 0，类型/缺参是 2。
        return 0 if not exc.code else 2

    try:
        plan = _plan(args)
    except _UsageError as exc:
        return _fail(str(exc))

    try:
        codes = _read_codes_file(args.codes_file)
    except (OSError, UnicodeDecodeError) as exc:
        return _fail(f"cannot read --codes-file {args.codes_file}: {exc}")
    if plan["limit"]:
        codes = codes[:plan["limit"]]
    if not codes:
        return _fail(f"--codes-file {args.codes_file} has no usable codes")

    # 真实数据只从这里进来；单测 patch 这个模块级函数即可全程不连库。
    try:
        payload = load_market_data(codes, plan["start"], plan["end"],
                                   plan["horizon"])
    except Exception as exc:                       # noqa: BLE001 - 取数失败转退出码
        logger.debug("load_market_data failed", exc_info=True)
        return _fail(f"market data unavailable: {type(exc).__name__}: {exc}")

    points = _payload_points(payload)
    if points is None:
        return _fail("load_market_data returned an unsupported payload")

    ic = cross_section_ic(points)
    quantiles = quantile_returns(points, plan["quantiles"])
    print(format_report(ic, quantiles))

    # 分组只增加输出：总体报告与 JSON 主体在 none/kind 两种模式下完全相同，
    # 所以 none 模式（默认）的字节不会变。
    groups = None
    if plan["group_by"] == "kind":
        groups = group_statistics(points, plan["quantiles"])
        for group in groups:
            print()
            print(format_group_report(group["name"], group["ic"],
                                      group["quantiles"]))
    if not points:
        print("[ic] warning: no usable observations", file=sys.stderr)

    if args.json_path:
        month_ends = payload.get("month_ends") if isinstance(payload, dict) else None
        diagnostics = payload.get("diagnostics") if isinstance(payload, dict) else None
        document = {
            "config": {
                "codes_file": args.codes_file,
                "codes": len(codes),
                "start": plan["start"],
                "end": plan["end"],
                "horizon": plan["horizon"],
                "quantiles": plan["quantiles"],
                "limit": plan["limit"],
            },
            "ic": ic,
            "quantiles": quantiles,
            "month_ends": month_ends,
            "diagnostics": diagnostics,
        }
        if groups is not None:
            document["groups"] = groups
        try:
            _write_json(args.json_path, document)
        except OSError as exc:
            return _fail(f"cannot write --json {args.json_path}: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
