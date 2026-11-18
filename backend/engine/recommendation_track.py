"""每天推荐了什么、后来涨跌如何 —— 逐日留痕（append-only JSONL）。

为什么要有这个模块
==================
生产每天 08:52 往 Mongo ``screening_results`` 写一份选股文档，里面是当天的候选
（代码 / 名称 / 排名 / 技术分 / 推荐数量 / 可买与否）。文档本身只描述「当时」，
一周之后就没人记得那批票后来走成了什么样；而策略迭代最需要回答的恰恰是：

* 「我们推荐的那些票，事后 1 / 5 / 20 日到底是涨还是跌？」
* 「换了一版因子权重之后，同样的持有期是变好还是变坏？」

所以这里把每份文档摊平成「一行 = 某天某只票某个持有期」的记录，追加进一个
JSONL 台账。台账只增不改，可以一直累积；同一批数据重复跑不会写第二遍
（按 ``(day, code, horizon)`` 去重），因此定时任务挂掉重跑是安全的。

口径（与 ``backend/scripts/recommendation_review.py`` 第 19 轮一致）
=================================================================
* 入场 = **文档日的收盘价**，不是次日开盘，也不是文档里候选的 ``price``
  —— 后者是盘中/盘前的快照，拿它当成本会把当天已经涨掉的部分算进收益。
* 出场 = 文档日之后第 n 个**交易日**的收盘价。这里的「交易日」是**市场**的
  交易日：给了基准序列（生产是 IDX000300）时，用它的日期序列当日历，第 n 个
  交易日就是日历上往后数 n 格那一天 —— 与第 19 轮的复盘脚本完全一致。只有
  基准缺失（或文档日不在基准日历上）时才退回该票自己的序列数下标。
* 收益一律是百分数：``1.75`` 表示 +1.75%。
* 取不到价格、未来还没走完 → ``ret_pct`` 留 ``None``，**行照出**。
  「还没到期」和「跌了 0%」在台账里必须是两件事，绝不用 0 或前值填充。

边界（生产上真会踩到的）
=======================
* ``rank`` 不在候选行顶层：``screener._build_screening_doc()`` 把排名写在
  ``detail["rank"]`` 里，而候选列表的顺序就是排名顺序。本模块按
  「候选 ``rank`` → ``detail.rank`` → 列表位置」三级兜底，否则整列是 null。
* 停牌：日历上第 n 个交易日该票没有 K 线（停牌 / 退市 / 还没上市）时，
  ``ret_pct`` 留 ``None``，**不**拿复牌后更晚的收盘价凑一个跨了更多交易日的
  数 —— 复盘脚本对这种情况也是按「未来数据不足」跳过，口径必须一致。
  代价是停牌股的样本会变少，这一点在 ``summarize()`` 的 ``n`` 里看得见。
* 60 日是长周期：最近 60 个交易日的文档必然凑不满样本，``summarize()`` 里
  显示 ``insufficient`` 是正常的，不是数据坏了。
* 本模块不联网、不读 Mongo、不碰 ``bar_store``：行情由调用方以
  ``series_for(code) -> (dates, closes)`` 注入，基准同理。这样测试能直接喂
  假数据，也避免把取数逻辑复制第二遍。
* 只依赖标准库；``format_summary()`` 的中文宽度是**简单估算**（CJK / 全角
  区段按 2 列算），够用来保证每行不超过 100 列。
"""

from __future__ import annotations

import json
import math
import os
import statistics
from collections.abc import Mapping
from datetime import date, datetime

#: 默认持有期（交易日）。1/5/10/20/60 与第 19 轮的前瞻收益研究同口径。
HORIZONS = (1, 5, 10, 20, 60)

#: 一行留痕的全部键，顺序固定。落盘、读回、展示都以这个元组为准。
TRACK_KEYS = ("day", "code", "name", "instrument_type", "rank", "tech_score",
              "score", "can_buy", "qty", "price", "horizon", "ret_pct",
              "bench_ret_pct", "excess_pct")

#: 一行有效留痕的主键；写入去重与读回去重都以它为准。
KEY_KEYS = ("day", "code", "horizon")

#: 单元格缺值占位符（收益 / 胜率 / 中位数都可能是「没有」）。
MISSING = "-"

#: 台账里一行都没有时的展示文本。
EMPTY_TEXT = "暂无留痕"

#: ``format_summary()`` 每行最多占多少显示列。
LINE_WIDTH = 100

#: ``summarize()`` 的默认最小样本数。
DEFAULT_MIN_SAMPLE = 5

_SUMMARY_TITLE = "推荐留痕汇总（收益 %，按持有期统计；末行跨周期加权；样本不足的周期只作参考）"

#: 表格列：(数据键, 表头, 宽度, 对齐)。宽度合计 69 + 7 个双空格 = 83 < 100。
_COLUMNS = (
    ("horizon", "周期", 6, "left"),
    ("n", "n", 6, "right"),
    ("mean_ret", "均值", 10, "right"),
    ("median_ret", "中位数", 10, "right"),
    ("win_rate", "胜率", 8, "right"),
    ("mean_excess", "超额均值", 11, "right"),
    ("win_rate_excess", "超额胜率", 10, "right"),
    ("sample", "样本", 8, "left"),
)

#: 全角 / 宽字符区段（终端里占 2 列的码位）。只是估算，不追求 EAST_ASIAN_WIDTH 的精度。
_WIDE_RANGES = (
    (0x1100, 0x115F),    # 谚文字母
    (0x2E80, 0xA4CF),    # CJK 部首扩展 / 汉字 / 注音
    (0xAC00, 0xD7A3),    # 谚文音节
    (0xF900, 0xFAFF),    # CJK 兼容汉字
    (0xFE30, 0xFE4F),    # CJK 兼容形式
    (0xFF00, 0xFF60),    # 全角 ASCII
    (0xFFE0, 0xFFE6),    # 全角符号
)


# ---------------------------------------------------------------------------
# 取值：坏输入（None / "" / 非数值 / NaN / inf / 负数）一律变成「没有这个值」
# ---------------------------------------------------------------------------

def _num(value) -> float | None:
    """取有限浮点数；布尔 / 坏值 / NaN / ±inf 一律当「没有这个数」。

    ``bool`` 要单独挡：它是 ``int`` 的子类，``float(True) == 1.0`` 会把
    「字段缺失时写 False」误读成一个真实的 1。
    """
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _price(value) -> float | None:
    """价格只接受**正的有限数**；0 / 负数 / NaN / inf 都是坏数据。

    和复盘脚本 ``_price()`` 同口径：负价格除了坏数据没有第二种解释，
    用它当分母会把整条收益算反。
    """
    number = _num(value)
    return number if number is not None and number > 0.0 else None


def _as_int(value) -> int | None:
    """宽松转 int；布尔 / 小数 / 坏值返回 ``None``。

    字符串先按整数解析，失败了再走 ``_num``（落库偶尔会出现 ``"300.0"``）。
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value.is_integer() else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(text, 10)
        except ValueError:
            pass
        number = _num(text)
        if number is not None and number.is_integer():
            return int(number)
        return None
    return None


def _round(value, digits: int = 6):
    """先归一成有限浮点再四舍五入；``-0.0`` 折成 ``0.0``（避免显示成 ``-0.00``）。"""
    number = _num(value)
    if number is None:
        return None
    rounded = round(number, digits)
    return 0.0 if rounded == 0 else rounded


def _iso_day(value) -> str | None:
    """把各种日期写法压成严格的 ``YYYY-MM-DD``；认不出来返回 ``None``。

    认：``date`` / ``datetime`` / ``"2026-11-18"`` / ``"2026-11-18T15:00:00"``。
    不认自然语言、不认八位数字、不猜顺序（``11/18/2026`` 到底是几月几号，
    猜错了整条留痕就串到别的日子上）。
    """
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) < 10:
        return None
    head = text[:10]
    if head[4] != "-" or head[7] != "-":
        return None
    try:
        parsed = date.fromisoformat(head)
    except ValueError:
        return None
    return parsed.isoformat()


def _text(value) -> str | None:
    """文本字段：去空白后非空才留；非字符串 / 空串 → ``None``。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _code_text(value) -> str | None:
    """标的代码：字符串去空白；整数值的数字转成不带小数点的文本。

    ``600001`` / ``"600001"`` / ``600001.0`` 都要能落成同一个主键，
    否则同一条推荐会写进台账两次（``600001`` 与 ``600001.0`` 是两行）。
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        return text or None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if math.isfinite(value) and value.is_integer() else None
    return None


def _truthy(value) -> bool:
    """落库布尔字段的宽松判定；缺省 / 坏值一律 ``False``。

    留痕里 ``can_buy`` 只有「可买 / 不可买」两种，不写 ``None``：
    生产 ``_check_screening_invariants()`` 保证它和 ``recommend_quantity > 0``
    一致，缺失只可能是老文档，按不可买记。
    """
    if isinstance(value, bool):
        return value
    number = _num(value)
    if number is not None:
        return number == 1.0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "是")
    return False


def _qty(value) -> int:
    """推荐数量：能解析成整数就用它，否则 ``0``（契约钉死的缺省值）。

    忠实保留文档原值（股数），不在这里折算成手数或金额 —— 换手数规则是
    另一个模块的事，台账只记录「当时到底写了多少」。
    """
    number = _as_int(value)
    return number if number is not None else 0


def _doc_day(doc) -> str | None:
    """文档日：优先 ``date``，缺失时退回 ``screened_at``（与复盘脚本同口径）。

    生产两个字段都在：``date`` 是 ``date.today().isoformat()`` 写成的字符串，
    ``screened_at`` 是 ``datetime.now()``。**不用** ``_id`` 里嵌的时间戳 ——
    ObjectId 生成时间带时区，跨零点会和文档日差一天。
    """
    if not isinstance(doc, Mapping):
        return None
    for key in ("date", "screened_at"):
        day = _iso_day(doc.get(key))
        if day is not None:
            return day
    return None


# ---------------------------------------------------------------------------
# 行情序列：调用方注入，坏形状一律当「没有行情」
# ---------------------------------------------------------------------------

def _as_lists(dates, closes) -> tuple[list, list] | None:
    """两侧都要是非字符串的可迭代，且长度一致（错位就没有对齐可言）。"""
    if dates is None or closes is None:
        return None
    if isinstance(dates, (str, bytes, Mapping)) or isinstance(closes, (str, bytes, Mapping)):
        return None
    try:
        day_items = list(dates)
        close_items = list(closes)
    except TypeError:
        return None
    if not day_items or len(day_items) != len(close_items):
        return None
    return day_items, close_items


def _series_pair(raw) -> tuple[list, list] | None:
    """把 ``series_for(code)`` 的返回值归一成 ``(dates, closes)``。

    认三种形状：``(dates, closes)`` 二元组 / ``{"dates": ..., "closes": ...}`` /
    带 ``get("date")``、``get("close")`` 的 DataFrame（鸭子类型，**不 import
    pandas** —— 测试里可以用任何同名接口的假对象）。
    """
    if raw is None or isinstance(raw, (str, bytes)):
        return None
    dates = closes = None
    if isinstance(raw, Mapping):
        dates, closes = raw.get("dates"), raw.get("closes")
    elif isinstance(raw, (list, tuple)) and len(raw) == 2:
        dates, closes = raw[0], raw[1]
    else:
        getter = getattr(raw, "get", None)
        if not callable(getter):
            return None
        try:
            dates, closes = getter("date"), getter("close")
        except Exception:  # noqa: BLE001 - 形状不对就当没有行情
            return None
    return _as_lists(dates, closes)


def _fetch_series(series_for, code: str) -> tuple[list, list] | None:
    """调用注入的取数器；抛异常 / 返回坏形状一律降级成「这只没有行情」。

    取数失败不该拖垮整批留痕：一只票的 K 线读挂了，其余候选照样要留痕，
    这一只的 ``ret_pct`` 留 ``None`` 就够说明问题了。
    """
    if not callable(series_for):
        return None
    try:
        raw = series_for(code)
    except Exception:  # noqa: BLE001 - 同上：坏输入不抛
        return None
    return _series_pair(raw)


# ---------------------------------------------------------------------------
# 日期定位与前瞻收益
# ---------------------------------------------------------------------------

def day_index(dates, day) -> int | None:
    """``day`` 在 ``dates`` 里的下标；找不到 / 输入不成形返回 ``None``。

    ``dates`` 应当是升序 ISO 日期列表（交易日序列）。这里**不排序**：
    返回的下标要能直接去 ``closes`` 里取值，重排会让价格和日期错位。
    所以只做一次线性扫描，重复日期取第一个。
    """
    target = _iso_day(day)
    if target is None:
        return None
    if dates is None or isinstance(dates, (str, bytes, Mapping)):
        return None
    try:
        items = list(dates)
    except TypeError:
        return None
    for position, item in enumerate(items):
        if isinstance(item, str):
            if item == target or item.strip()[:10] == target:
                return position
        elif _iso_day(item) == target:
            return position
    return None


def _at(values, index):
    """按下标取值；容器不接受这个下标时返回 ``None``（坏序列不抛异常）。"""
    try:
        return values[index]
    except (IndexError, KeyError, TypeError):
        return None


def _return_between(entry, exit_price) -> float | None:
    """两个价格之间的百分比收益；任一端缺价 / 入场价非正 → ``None``。

    收益只用收盘价算一次除法，中间不四舍五入（最后 ``_round`` 到 6 位），
    免得 1 日这种小周期被中间误差吃掉。
    """
    start = _price(entry)
    end = _price(exit_price)
    if start is None or end is None:
        return None
    return _round((end - start) / start * 100.0, 6)


def _forward_at(dates, closes, entry_index, horizon) -> float | None:
    """从 ``entry_index`` 起持有 ``horizon`` 个交易日的收益（百分数）。

    入场、出场两端都必须落在序列里；任何一端缺价都返回 ``None`` ——
    「未来还没走完」不能拿 0 顶替，否则新推荐会被算成 0% 收益，
    把整个周期的均值稀释掉。
    """
    steps = _as_int(horizon)
    if steps is None or steps < 1 or entry_index is None:
        return None
    if entry_index < 0:
        return None
    exit_index = entry_index + steps
    try:
        close_count = len(closes)
        day_count = len(dates)
    except TypeError:
        return None
    if entry_index >= close_count or entry_index >= day_count:
        return None
    if exit_index >= close_count or exit_index >= day_count:
        return None
    return _return_between(_at(closes, entry_index), _at(closes, exit_index))


def forward_return(dates, closes, day, horizon) -> float | None:
    """``day`` 当天收盘买入、其后第 ``horizon`` 个交易日收盘卖出，赚了百分之几。

    返回百分数（``1.75`` = +1.75%）；``day`` 不在 ``dates`` 里、持有期还没走完、
    任一端缺价或 ``entry <= 0`` 都返回 ``None``。
    """
    index = day_index(dates, day)
    if index is None:
        return None
    return _forward_at(dates, closes, index, horizon)


# ---------------------------------------------------------------------------
# 一行留痕的归一形状
# ---------------------------------------------------------------------------

def _normalise_row(raw) -> dict | None:
    """把任意映射压成「键恰好是 ``TRACK_KEYS``、顺序一致」的一行。

    缺键补缺省值、多余键丢掉、坏值降级 —— 台账里每一行都长同一个样子，
    下游（CLI 表格、jq、Excel）不必逐个字段做防空。
    """
    if not isinstance(raw, Mapping):
        return None
    row = {
        "day": _iso_day(raw.get("day")),
        "code": _code_text(raw.get("code")),
        "name": _text(raw.get("name")),
        "instrument_type": _text(raw.get("instrument_type")),
        "rank": _as_int(raw.get("rank")),
        "tech_score": _num(raw.get("tech_score")),
        "score": _num(raw.get("score")),
        "can_buy": _truthy(raw.get("can_buy")),
        "qty": _qty(raw.get("qty")),
        "price": _price(raw.get("price")),
        "horizon": _as_int(raw.get("horizon")),
        "ret_pct": _num(raw.get("ret_pct")),
        "bench_ret_pct": _num(raw.get("bench_ret_pct")),
        "excess_pct": _num(raw.get("excess_pct")),
    }
    return {key: row[key] for key in TRACK_KEYS}


def _row_key(row) -> tuple[str, str, int] | None:
    """留痕主键 ``(day, code, horizon)``；任一缺失/非法返回 ``None``。"""
    if not isinstance(row, Mapping):
        return None
    day = _iso_day(row.get("day"))
    code = _code_text(row.get("code"))
    horizon = _as_int(row.get("horizon"))
    if day is None or code is None or horizon is None or horizon < 1:
        return None
    return (day, code, horizon)


def _rank_of(candidate, position: int) -> int:
    """候选排名：候选 ``rank`` → ``detail.rank`` → 列表位置（1 起）。

    生产 ``_attach_recommendations()`` 把排名塞在 ``detail["rank"]`` 里，
    候选行顶层根本没有 ``rank`` 键；只读顶层会让整列变 null。
    """
    number = _as_int(candidate.get("rank"))
    if number is not None and number > 0:
        return number
    detail = candidate.get("detail")
    if isinstance(detail, Mapping):
        number = _as_int(detail.get("rank"))
        if number is not None and number > 0:
            return number
    return position


def _normalise_horizons(horizons) -> list[int]:
    """持有期列表：去掉重复与非法值、升序排列；``"1,5,10"`` 也认。"""
    if horizons is None:
        return []
    if isinstance(horizons, str):
        horizons = [part for part in horizons.replace("，", ",").split(",")]
    elif isinstance(horizons, (int, float)) and not isinstance(horizons, bool):
        horizons = [horizons]
    try:
        items = list(horizons)
    except TypeError:
        return []
    found = set()
    for item in items:
        number = _as_int(item)
        if number is not None and number >= 1:
            found.add(number)
    return sorted(found)


# ---------------------------------------------------------------------------
# 从文档摊平成留痕行
# ---------------------------------------------------------------------------

def track_rows(doc, *, series_for, bench_series=None, horizons=HORIZONS) -> list[dict]:
    """把一份选股文档摊平成留痕行（每只候选 × 每个持有期一行）。

    ``doc`` 是 ``screening_results`` 里的一份文档；``series_for(code)`` 返回
    该标的的 ``(dates, closes)``（升序交易日 + 收盘价）；``bench_series`` 是基准
    的同形状序列（生产用 IDX000300），不传则 ``bench_ret_pct`` 全是 ``None``。

    给了基准时，它的日期序列**同时当交易日历**（第 19 轮复盘脚本就是这么用
    IDX000300 的）：第 n 个交易日 = 日历上往后数 n 格那天，再去该票的序列里
    找那一天的收盘价。停牌导致那天没有 K 线 → ``ret_pct`` 为 ``None``，不拿
    更晚的价格凑数。基准缺失时退回该票自己的序列数下标。

    取不到行情 / 未来没走完的行**照出**，只是 ``ret_pct`` 等字段为 ``None``：
    「今天推荐、还没到结算日」本身就是要留痕的事实。
    """
    source = doc if isinstance(doc, Mapping) else {}
    day = _doc_day(source)
    periods = _normalise_horizons(horizons)
    if day is None or not periods:
        return []
    candidates = source.get("candidates")
    if not isinstance(candidates, (list, tuple)):
        return []

    bench = _series_pair(bench_series)
    bench_index = day_index(bench[0], day) if bench is not None else None
    # 基准的日期序列同时是交易日历；文档日不在基准日历上（非交易日 / 基准缺
    # 那天）就不敢拿它当历法，退回逐票序列，免得整份文档的周期全部错位。
    calendar = bench[0] if bench_index is not None else None
    cache: dict[str, tuple[list, list] | None] = {}
    rows: list[dict] = []

    for position, candidate in enumerate(candidates, start=1):
        if not isinstance(candidate, Mapping):
            continue
        code = _code_text(candidate.get("code"))
        if code is None:
            continue
        if code not in cache:
            cache[code] = _fetch_series(series_for, code)
        series = cache[code]
        entry_index = day_index(series[0], day) if series is not None else None
        entry_price = None
        if series is not None and entry_index is not None:
            entry_price = _price(_at(series[1], entry_index))
        for horizon in periods:
            exit_index = None
            if entry_index is not None:
                if calendar is not None:
                    exit_position = bench_index + horizon
                    if exit_position < len(calendar):
                        exit_index = day_index(series[0], calendar[exit_position])
                else:
                    exit_index = entry_index + horizon
            stock_ret = None
            if series is not None and exit_index is not None:
                stock_ret = _return_between(
                    entry_price, _at(series[1], exit_index))
            bench_ret = None
            if bench is not None and bench_index is not None:
                bench_ret = _forward_at(bench[0], bench[1], bench_index, horizon)
            excess = None
            if stock_ret is not None and bench_ret is not None:
                excess = _round(stock_ret - bench_ret, 6)
            rows.append(_normalise_row({
                "day": day,
                "code": code,
                "name": candidate.get("name"),
                "instrument_type": candidate.get("instrument_type"),
                "rank": _rank_of(candidate, position),
                "tech_score": candidate.get("qbot_strategy_score"),
                "score": candidate.get("score"),
                "can_buy": candidate.get("can_buy"),
                "qty": candidate.get("recommend_quantity"),
                "price": entry_price,
                "horizon": horizon,
                "ret_pct": stock_ret,
                "bench_ret_pct": bench_ret,
                "excess_pct": excess,
            }))
    return rows


# ---------------------------------------------------------------------------
# 落盘：append-only JSONL
# ---------------------------------------------------------------------------

def _path_text(path) -> str | None:
    """路径归一；``None`` / 空路径 / 非路径对象当作「没有路径」。"""
    try:
        text = os.fspath(path)
    except TypeError:
        return None
    if isinstance(text, bytes):
        return None
    if "\0" in text:
        return None
    return text if text.strip() else None


def _items(rows) -> list:
    """把「一批行」收敛成列表；``None`` / 字符串 / 单个 dict 都不算一批。"""
    if rows is None or isinstance(rows, (str, bytes, Mapping)):
        return []
    try:
        return list(rows)
    except TypeError:
        return []


def _read_text(path: str) -> str:
    """读旧台账；文件不存在当空（**只**吞 ``FileNotFoundError``）。"""
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except FileNotFoundError:
        return ""


def _parse_line(line: str) -> dict | None:
    """一行 JSONL → 归一后的留痕行；坏行返回 ``None``（不抛）。"""
    text = line.strip()
    if not text:
        return None
    try:
        raw = json.loads(text)
    except (TypeError, ValueError):
        return None
    return _normalise_row(raw)


def append_track(path, rows) -> int:
    """把 ``rows`` 追加进台账，返回**实际新增**的行数。

    按 ``(day, code, horizon)`` 去重：既和文件里已有的行比，也比同一批内部的
    重复 —— 定时任务重跑、或同一份文档被重复提交时，第二次返回 ``0``，
    台账不会长出重复行。坏行（非映射 / 缺主键）静默跳过。

    父目录不存在时自建；先读旧文件再一次性写入（不逐行 flush，避免写一半的
    台账）；编码 UTF-8、换行固定 ``\\n``。IO 异常照常上抛：磁盘满了不能假装
    写成功，调用方需要知道。
    """
    target = _path_text(path)
    if target is None:
        return 0
    existing = _read_text(target)
    seen: set[tuple[str, str, int]] = set()
    for line in existing.splitlines():
        row = _parse_line(line)
        if row is None:
            continue
        key = _row_key(row)
        if key is not None:
            seen.add(key)

    lines: list[str] = []
    for item in _items(rows):
        row = _normalise_row(item)
        if row is None:
            continue
        key = _row_key(row)
        if key is None or key in seen:
            continue
        seen.add(key)
        lines.append(json.dumps(row, ensure_ascii=False, allow_nan=False))
    if not lines:
        return 0

    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    payload = "\n".join(lines) + "\n"
    # 旧文件末尾没换行（人工编辑 / 上次写到一半）时先补一个，否则会和下一行黏成
    # 一条坏 JSON —— 这条台账要能一直 append 下去，坏一行就再也读不回来了。
    if existing and not existing.endswith("\n"):
        payload = "\n" + payload
    with open(target, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(payload)
    return len(lines)


def load_track(path) -> tuple[list[dict], int]:
    """读回台账：``(rows, skipped)``。

    文件不存在返回 ``([], 0)``（\"还没有留痕\"不是错误）；空行不算坏行；
    JSON 坏了 / 不是对象 / 主键缺失都进 ``skipped``。同一主键后来写的覆盖
    先写的，最后按 ``(day, code, horizon)`` 升序返回 —— 读回来的台账是同一天
    同一只票同一周期的「最终版本」，而不是历史上写过的每一版。
    """
    target = _path_text(path)
    if target is None:
        return [], 0
    text = _read_text(target)
    if not text:
        return [], 0
    by_key: dict[tuple[str, str, int], dict] = {}
    skipped = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        row = _parse_line(line)
        if row is None:
            skipped += 1
            continue
        key = _row_key(row)
        if key is None:
            skipped += 1
            continue
        by_key[key] = row
    return [by_key[key] for key in sorted(by_key)], skipped


def _maybe_measured(row: dict) -> bool:
    """这一行是否已经测出了收益（``ret_pct`` 非 None）。"""
    return row.get("ret_pct") is not None


def merge_track(path, rows) -> dict:
    """把 ``rows`` 合并进台账并**整份重写**，返回计数。

    与 `append_track` 的唯一区别是允许覆盖。它解决的是留痕天生的一个死角：
    当天 08:52 跑时 1 日收益还不存在（文档日收盘之后还没有第 1 个交易日），
    60 个交易日后重跑，新行才把 ``None`` 换成真实收益。只 append 的话那一行
    会永久停在未到期，汇总就永远缺最近的样本。

    合并规则（顺序即优先级）：
      1. 新行覆盖旧行（同一主键 ``(day, code, horizon)``）；
      2. **例外**：新行 ``ret_pct`` 是 None 而旧行有值 → 保留旧行（重建不会把
         已经测出来的数冲掉；主键相同但基准换了、价格没取到，都属于这一种）；
      3. 台账里解析不出来的坏行在重写时被丢掉 —— 这既是清理手段，也意味着
         ``skipped`` 不为 0 时重建一次比手工删行安全。

    返回 ``{"added","updated","kept","dropped","total"}``：
    新增 / 覆盖了旧行 / 保留未变 / 被规则 2 丢掉的新行 / 合并后总行数。

    写文件用「临时文件 + ``os.replace``」：中途崩溃时旧台账仍是完整的，不会
    出现只写了一半的 JSONL。父目录不存在时自建；UTF-8、换行固定 ``\\n``。
    """
    target = _path_text(path)
    if target is None:
        return {"added": 0, "updated": 0, "kept": 0, "dropped": 0, "total": 0}

    existing_rows, _skipped = load_track(target)
    merged: dict[tuple[str, str, int], dict] = {}
    for row in existing_rows:
        key = _row_key(row)
        if key is not None:
            merged[key] = row

    added = 0
    updated = 0
    kept = 0
    dropped = 0
    for item in _items(rows):
        row = _normalise_row(item)
        if row is None:
            dropped += 1
            continue
        key = _row_key(row)
        if key is None:
            dropped += 1
            continue
        old = merged.get(key)
        if old is None:
            merged[key] = row
            added += 1
            continue
        if not _maybe_measured(row) and _maybe_measured(old):
            kept += 1
            continue
        merged[key] = row
        updated += 1

    lines = [json.dumps(merged[key], ensure_ascii=False, allow_nan=False)
             for key in sorted(merged)]
    payload = "\n".join(lines) + "\n" if lines else ""

    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    temp = f"{target}.tmp"
    with open(temp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(payload)
    os.replace(temp, target)
    return {"added": added, "updated": updated, "kept": kept,
            "dropped": dropped, "total": len(merged)}


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------

def _win_rate(values) -> float | None:
    """严格大于 0 的占比；空样本返回 ``None``（不是 0）。"""
    if not values:
        return None
    return sum(1 for value in values if value > 0) / len(values)


def summarize(rows, *, min_sample: int = DEFAULT_MIN_SAMPLE) -> dict:
    """按持有期聚合台账：样本数、均值、中位数、胜率、超额。

    只统计 ``ret_pct`` 非 ``None`` 的行 —— 没到期的不算 0% 收益，也不算进
    胜率分母。样本数不足 ``min_sample`` 的周期照样出现在结果里（否则读者会
    以为这个持有期没在跟踪），只是标 ``"sample": "insufficient"``。

    注意 ``n`` 是**行数**（标的 × 周期），不是文档天数：``recommendation_review``
    的窗口统计是「先按日等权、再跨日平均」，两者在这里本来就会不同 —— 台账要
    回答「推荐过的票整体赚没赚」，逐票池化才是这个问题的口径。另外相邻文档只差
    一个交易日，同一只票会反复出现，``n`` 不是独立试验次数；要判断显著性请按
    「有效文档日 / 持有期」折算独立块。

    返回 ``{"horizons": [1, 5, ...], <周期>: {...}, ...}``：``horizons`` 是
    升序列表，周期键是 int（JSON 往返后会变字符串，展示层两种都认）。

    超额的中位数（``median_excess``）和均值分开给：超额分布常被几只极端跑赢
    的票拉高，均值看着不错、中位数却可能是负的，两个数一起看才知道「典型
    的那笔」到底赚没赚。它和 ``mean_excess`` 共用同一批样本（只算
    ``excess_pct`` 非 ``None`` 的行），没有样本时是 ``None`` 而不是 0。
    """
    threshold = _as_int(min_sample)
    if threshold is None or threshold < 0:
        threshold = DEFAULT_MIN_SAMPLE

    returns: dict[int, list[float]] = {}
    excesses: dict[int, list[float]] = {}
    periods: set[int] = set()
    for row in _items(rows):
        if not isinstance(row, Mapping):
            continue
        horizon = _as_int(row.get("horizon"))
        if horizon is None or horizon < 1:
            continue
        periods.add(horizon)
        ret = _num(row.get("ret_pct"))
        if ret is None:
            continue
        returns.setdefault(horizon, []).append(ret)
        excess = _num(row.get("excess_pct"))
        if excess is not None:
            excesses.setdefault(horizon, []).append(excess)

    summary: dict = {"horizons": sorted(periods)}
    for horizon in summary["horizons"]:
        sample = returns.get(horizon, [])
        excess_sample = excesses.get(horizon, [])
        count = len(sample)
        summary[horizon] = {
            "n": count,
            "mean_ret": _round(statistics.mean(sample)) if count else None,
            "median_ret": _round(statistics.median(sample)) if count else None,
            "win_rate": _round(_win_rate(sample), 4),
            "mean_excess": _round(statistics.mean(excess_sample)) if excess_sample else None,
            "median_excess": (_round(statistics.median(excess_sample))
                              if excess_sample else None),
            "win_rate_excess": _round(_win_rate(excess_sample), 4),
            "sample": "ok" if count and count >= threshold else "insufficient",
        }
    return summary


def group_rows(rows, *, group_by: str = "instrument_type") -> dict[str, list[dict]]:
    """按 ``group_by`` 字段把留痕行分组：组名升序，``"unknown"`` 固定排最后。

    只收 ``Mapping``（台账行可能是 JSON 读回的 dict，也可能是调用方手里的
    其它映射）；``None`` / 字符串 / 数字这类脏行直接跳过，不抛异常。

    分组值必须是**非空字符串**（去空白后）：缺键、空串、数字 / 布尔 / 列表
    一律进 ``"unknown"`` —— 生产的 ``instrument_type`` 偶尔为空，把空串单独
    列成一组没有意义，还会让「未知类型」被拆成好几个桶。数据里真的有一组的
    名字就是 ``"unknown"`` 时，它和兜底桶合并（本来也区分不开）。

    返回普通 ``dict``，值是**原来的行对象**：不复制、不写回，调用方拿到分组
    后仍能按原引用读到同一行。空输入返回 ``{}``。
    """
    groups: dict[str, list[dict]] = {}
    for row in _items(rows):
        if not isinstance(row, Mapping):
            continue
        try:
            name = _text(row.get(group_by))
        except (KeyError, TypeError):
            name = None
        groups.setdefault(name or "unknown", []).append(row)

    ordered: dict[str, list[dict]] = {}
    for name in sorted(key for key in groups if key != "unknown"):
        ordered[name] = groups[name]
    if "unknown" in groups:
        ordered["unknown"] = groups["unknown"]
    return ordered


# ---------------------------------------------------------------------------
# 展示
# ---------------------------------------------------------------------------

def _char_width(char: str) -> int:
    """单字符的显示列宽（**简单估算**：CJK / 全角区段算 2 列，其余 1 列）。"""
    code = ord(char)
    for low, high in _WIDE_RANGES:
        if low <= code <= high:
            return 2
    return 1


def _display_width(text: str) -> int:
    """整串的显示列宽。"""
    return sum(_char_width(char) for char in text)


def _pad_cell(text: str, width: int, align: str) -> str:
    """按显示列宽补空格；超宽不截断（截断交给整行处理）。"""
    gap = width - _display_width(text)
    if gap <= 0:
        return text
    return text + " " * gap if align == "left" else " " * gap + text


def _clip(text: str, width: int = LINE_WIDTH) -> str:
    """把整行截到 ``width`` 显示列以内（末尾用 ``…`` 收尾）。"""
    if _display_width(text) <= width:
        return text
    kept: list[str] = []
    used = 0
    for char in text:
        size = _char_width(char)
        if used + size > width - 1:
            break
        kept.append(char)
        used += size
    return "".join(kept) + "…"


def _number_cell(value) -> str:
    """收益率单元格：``+1.75`` / ``-0.42``；没有值就是占位符。"""
    number = _num(value)
    return MISSING if number is None else f"{number:+.2f}"


def _rate_cell(value) -> str:
    """胜率单元格：``62.5%``；没有值就是占位符。"""
    number = _num(value)
    return MISSING if number is None else f"{number * 100:.1f}%"


def _sample_cell(value) -> str:
    """样本状态单元格。"""
    if value == "ok":
        return "充足"
    if value == "insufficient":
        return "不足"
    return MISSING


def _cells(label: str, cell) -> dict:
    """一行表格的 8 个单元格文本。"""
    data = cell if isinstance(cell, Mapping) else {}
    count = _as_int(data.get("n"))
    return {
        "horizon": label,
        "n": str(count) if count is not None and count >= 0 else MISSING,
        "mean_ret": _number_cell(data.get("mean_ret")),
        "median_ret": _number_cell(data.get("median_ret")),
        "win_rate": _rate_cell(data.get("win_rate")),
        "mean_excess": _number_cell(data.get("mean_excess")),
        "win_rate_excess": _rate_cell(data.get("win_rate_excess")),
        "sample": _sample_cell(data.get("sample")),
    }


def _row_text(cells: Mapping) -> str:
    """把一行单元格拼成文本。"""
    return "  ".join(
        _pad_cell(cells.get(key, MISSING), width, align)
        for key, _header, width, align in _COLUMNS
    ).rstrip()


def _header_text() -> str:
    """表头行。"""
    return "  ".join(
        _pad_cell(header, width, align)
        for _key, header, width, align in _COLUMNS
    ).rstrip()


def _summary_horizons(summary) -> list[int]:
    """从 ``summary["horizons"]`` 取周期列表（兼容 JSON 往返后的字符串）。"""
    if not isinstance(summary, Mapping):
        return []
    raw = summary.get("horizons")
    if not isinstance(raw, (list, tuple)):
        return []
    found = set()
    for item in raw:
        number = _as_int(item)
        if number is not None and number >= 1:
            found.add(number)
    return sorted(found)


def _cell_for(summary, horizon: int):
    """按周期取单元格；先试 int 键，再试字符串键（JSON 往返后键会变字符串）。"""
    if not isinstance(summary, Mapping):
        return None
    cell = summary.get(horizon)
    if isinstance(cell, Mapping):
        return cell
    cell = summary.get(str(horizon))
    return cell if isinstance(cell, Mapping) else None


def _weighted(values, weights) -> float | None:
    """按 ``weights`` 加权平均；没有可用权重返回 ``None``。"""
    pairs = [(value, weight) for value, weight in zip(values, weights)
             if value is not None and weight]
    total = sum(weight for _value, weight in pairs)
    if not total:
        return None
    return sum(value * weight for value, weight in pairs) / total


def _total_cell(summary, periods) -> dict:
    """总计行：各周期按 ``n`` 加权汇总（中位数不可汇总，留占位符）。

    加权平均不是「把所有行倒进一个池子重算」（那需要原始行），但两者的期望
    一致；读者要精确分位数时看分周期行，总计只用来回答「这段时间整体赚没赚」。
    跨周期平均本身是个粗指标（1 日和 60 日混在一起），标题里已经写明「末行
    跨周期加权」，不让人误读成某个持有期的收益。
    """
    cells = [_cell_for(summary, horizon) or {} for horizon in periods]
    counts = [_as_int(cell.get("n")) or 0 for cell in cells]
    return {
        "n": sum(counts),
        "mean_ret": _round(_weighted([_num(cell.get("mean_ret")) for cell in cells], counts)),
        "median_ret": None,
        "win_rate": _round(_weighted([_num(cell.get("win_rate")) for cell in cells], counts), 4),
        "mean_excess": _round(_weighted([_num(cell.get("mean_excess")) for cell in cells], counts)),
        "win_rate_excess": _round(
            _weighted([_num(cell.get("win_rate_excess")) for cell in cells], counts), 4),
        "sample": None,
    }


def format_median_excess_line(summary) -> str:
    """把各周期的 ``median_excess`` 渲染成一行；没有周期时返回空串。

    例：``超额中位数：1 日 +0.42 ｜ 5 日 +0.61 ｜ 10 日 +0.88``。周期来源与
    顺序复用 ``_summary_horizons()``（升序、去重），数值格式复用
    ``_number_cell()`` —— 和表格里的超额列逐字一致（正数带 ``+``、两位小数、
    缺值 ``-``）。

    整行过 ``_clip()``：超过 ``LINE_WIDTH`` 显示列时截断并以 ``…`` 收尾，
    绝不折行。没有周期（空 summary / 坏输入）返回 ``""``，调用方可以据此
    决定要不要打印这一行。
    """
    periods = _summary_horizons(summary)
    if not periods:
        return ""
    cells = []
    for horizon in periods:
        cell = _cell_for(summary, horizon) or {}
        cells.append(f"{horizon} 日 {_number_cell(cell.get('median_excess'))}")
    return _clip("超额中位数：" + " ｜ ".join(cells))


def format_summary(summary) -> str:
    """把 ``summarize()`` 的结果渲染成纯文本表格（每行 <= 100 显示列）。

    最后一行固定是「总计」：分周期的数字容易被读者挑着看，而「整体到底赚没赚」
    只有一行能给。空台账返回 ``"暂无留痕"`` 而不是一张只有表头的空表。
    """
    periods = _summary_horizons(summary)
    if not periods:
        return EMPTY_TEXT
    lines = [_SUMMARY_TITLE, _header_text()]
    for horizon in periods:
        lines.append(_row_text(_cells(f"{horizon}日", _cell_for(summary, horizon))))
    lines.append(_row_text(_cells("总计", _total_cell(summary, periods))))
    return "\n".join(_clip(line) for line in lines)
