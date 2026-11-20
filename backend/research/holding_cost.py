"""空仓的机会成本：当天按筛选结果买下「买得起」的候选，持有 N 个交易日会怎样。

纯函数模块：不连库、不发请求、不 import 任何业务模块（只用 ``math`` /
``collections.abc`` / ``typing``），方便单测、复盘脚本与周报共用。

口径
----
* **收益是百分数**：``(close_later / close_now - 1) * 100``，``4.0`` 就是 +4%，
  与 ``backend/scripts/analysis_value.py`` 的 ``forward_return`` 同量纲
  （那边单笔收益也先取整到 6 位，这里照做）。
* **前向 N 个交易日**：从 ``date`` 之后（严格大于）的第 N 个可用交易日的收盘价。
  入场日必须落在序列里；不足 N 天、任一端缺价 → 这一只当天的观测丢弃，
  **不补 0**（还没走完的持有期补 0 会把整段均值稀释成 0）。
* **组合收益 = 当日入选标的的等权均值**（不按分数加权）。
* ``mean`` 是「每日组合收益」的均值（不是所有个股收益的均值）；
  ``win`` 是「每日组合收益 > 0」的比例，百分数 0–100。
  某日一只都没取到前向价 → 该日不进 ``n``。
* **可买性**用入场日收盘价算：``收盘价 × LOT <= cash × CAP_RATIO``
  （恰好等于上限也算买得起）；取不到收盘价的候选直接丢弃。
* 指数固定用 ``series_for("IDX000300")``；拿不到就整组 ``None``，
  绝不拿个股平均冒充指数。

``summarize`` 对全部输入做防御：坏文档 / 坏候选 / 坏日期 / 坏价格 /
取数函数抛异常都只跳过该条，不抛异常。空输入返回 ``days=0``、
各周期 ``n=0``、``mean`` / ``win`` 为 ``None`` 的壳。

输出里的浮点做了取整：单笔收益 6 位、``mean`` 2 位、``win`` 1 位
（与 ``analysis_value.summarise`` 的 ``mean`` / ``win_rate`` 同规格）。
"""
from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping
from typing import Any

HORIZONS: tuple[int, ...] = (1, 5, 10)
TOP_N: int = 5
LOT: int = 100
CAP_RATIO: float = 0.2

#: 指数的取数键（``series_for(INDEX_CODE)``）。
INDEX_CODE: str = "IDX000300"

_RETURN_DIGITS = 6
_MEAN_DIGITS = 2
_WIN_DIGITS = 1

_ISO_DAY_LENGTH = 10
_DAYS_IN_MONTH = (0, 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)

# 归一后的行情：(升序交易日, 日期 -> 收盘价, 日期 -> 在升序列表里的下标)
_Series = tuple[list[str], dict[str, float], dict[str, int]]


# ---------------------------------------------------------------------------
# 原语：坏值一律降级成 None，绝不抛
# ---------------------------------------------------------------------------

def _round(value: float, digits: int) -> float:
    """四舍五入，并顺手把 ``-0.0`` 归成 ``0.0``（JSON 里 ``-0.0`` 很扎眼）。"""
    rounded = round(value, digits)
    return 0.0 if rounded == 0 else rounded


def _num(value: Any) -> float | None:
    """取有限浮点数；布尔 / 坏值 / NaN / ±inf 一律当「没有这个数」。

    ``bool`` 要单独挡：它是 ``int`` 的子类，``float(True) == 1.0`` 会把
    「缺字段时写 False」误读成一个真实的 1。
    """
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _price(value: Any) -> float | None:
    """价格只接受**正的有限数**；0 / 负数 / NaN / inf 都是坏数据。"""
    number = _num(value)
    return number if number is not None and number > 0.0 else None


def _code_text(value: Any) -> str | None:
    """标的代码：文本去空白；整数（含 ``600519.0``）转成不带小数点的文本。"""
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


def _is_leap(year: int) -> bool:
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


def _iso_day(value: Any) -> str | None:
    """把日期压成严格的 ``YYYY-MM-DD``；认不出来返回 ``None``。

    认 ``"2026-11-18"`` 与 ``"2026-11-18T15:00:00"``（截前 10 位，与
    ``recommendation_track._iso_day`` 同口径）；不认非字符串、不认
    ``"2026/11/18"``、不认 ``20261118``，也不认不存在的日子
    （``2026-02-30``）——猜错了整批观测会串到别的交易日上。
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) < _ISO_DAY_LENGTH:
        return None
    head = text[:_ISO_DAY_LENGTH]
    if head[4] != "-" or head[7] != "-":
        return None
    digits = head[:4] + head[5:7] + head[8:]
    if not (digits.isdigit() and digits.isascii()):
        return None
    year, month, day = int(head[:4]), int(head[5:7]), int(head[8:])
    if not 1 <= month <= 12:
        return None
    limit = _DAYS_IN_MONTH[month]
    if month == 2 and _is_leap(year):
        limit += 1
    if not 1 <= day <= limit:
        return None
    return head


def _budget(cap: Any) -> float:
    """单标的上限：非数值 / 负数按 0 处理（一只都买不起，但不炸）。"""
    number = _num(cap)
    if number is None or number < 0.0:
        return 0.0
    return number


def _cap_of(cash: Any) -> float:
    """``cash * CAP_RATIO``；现金非数值 / 非正数 → 0。"""
    number = _num(cash)
    if number is None or number <= 0.0:
        return 0.0
    return number * CAP_RATIO


def _price_at(price_of: Any, code: str) -> float | None:
    """取价：``price_of`` 抛异常 / 不可调用 / 返回坏值一律当「没有价格」。"""
    if not callable(price_of):
        return None
    try:
        raw = price_of(code)
    except Exception:  # noqa: BLE001 - 取价失败只说明这只票没法判断
        return None
    return _price(raw)


def _ranked(candidates: Any) -> list[dict]:
    """把候选归一成 ``[{"code": str, "score": float}]``，按 score 降序。

    排序是**稳定**的：分数相同按候选项原顺序。非映射行、``code`` 空、
    ``score`` 非数值的行直接跳过（不是抛异常）。
    """
    if candidates is None or isinstance(candidates, (str, bytes, Mapping)):
        return []
    try:
        items = list(candidates)
    except TypeError:
        return []
    rows: list[dict] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        code = _code_text(item.get("code"))
        score = _num(item.get("score"))
        if code is None or score is None:
            continue
        rows.append({"code": code, "score": score})
    rows.sort(key=lambda row: row["score"], reverse=True)
    return rows


def _affordable(rows: list[dict], price_of: Any, budget: float) -> list[dict]:
    """在前 ``TOP_N`` 只里留「一手买得起」的；缺价 / 超上限的丢弃。"""
    picked: list[dict] = []
    for row in rows[:TOP_N]:
        price = _price_at(price_of, row["code"])
        if price is None:
            continue
        if price * LOT <= budget:
            picked.append({"code": row["code"], "score": row["score"]})
    return picked


def _series(raw: Any) -> _Series | None:
    """把 ``series_for(code)`` 的 ``{date: close}`` 归一成可做前向取价的三件套。

    日期严格 ``YYYY-MM-DD``、价格必须是正数，坏条目直接丢；同一日期归一后
    撞车时**先出现的为准**。一条有效行情都没有 → ``None``。
    """
    if not isinstance(raw, Mapping):
        return None
    prices: dict[str, float] = {}
    for key, value in raw.items():
        day = _iso_day(key)
        price = _price(value)
        if day is None or price is None or day in prices:
            continue
        prices[day] = price
    if not prices:
        return None
    days = sorted(prices)
    return days, prices, {day: position for position, day in enumerate(days)}


def _cached_series(cache: dict[str, _Series | None], series_for: Any,
                   code: str) -> _Series | None:
    """按代码缓存归一后的行情；``series_for`` 抛异常按「没有行情」记。"""
    if code in cache:
        return cache[code]
    raw = None
    if callable(series_for):
        try:
            raw = series_for(code)
        except Exception:  # noqa: BLE001 - 单只票取数失败不能拖垮整批
            raw = None
    prepared = _series(raw)
    cache[code] = prepared
    return prepared


def _forward(series: _Series | None, day: str, horizon: int) -> float | None:
    """``day`` 收盘买入、其后第 ``horizon`` 个可用交易日收盘卖出的百分比收益。

    入场日不在序列里、持有期没走完、任一端缺价 → ``None``（不补 0）。
    """
    if series is None:
        return None
    days, prices, position = series
    entry = position.get(day)
    if entry is None:
        return None
    exit_index = entry + horizon
    if exit_index >= len(days):
        return None
    start = prices[day]
    end = prices[days[exit_index]]
    return _round((end / start - 1.0) * 100.0, _RETURN_DIGITS)


def _daily_returns(codes: Iterable[str], cache: dict[str, _Series | None],
                   series_for: Any, day: str, horizon: int) -> list[float]:
    """当日一组标的的前向收益；缺数据的那只丢掉，其余照常返回。"""
    values: list[float] = []
    for code in codes:
        value = _forward(_cached_series(cache, series_for, code), day, horizon)
        if value is not None:
            values.append(value)
    return values


def _group(returns: list[float]) -> dict:
    """一组的 ``{"mean", "win", "n"}``；没有观测时 ``mean``/``win`` 为 ``None``。"""
    if not returns:
        return {"mean": None, "win": None, "n": 0}
    wins = sum(1 for value in returns if value > 0.0)
    return {
        "mean": _round(math.fsum(returns) / len(returns), _MEAN_DIGITS),
        "win": _round(wins / len(returns) * 100.0, _WIN_DIGITS),
        "n": len(returns),
    }


def _normalise_horizons(horizons: Any) -> list[int]:
    """持有期：去重、只留正整数、升序。``"1,5,10"`` / 单个 int 也认。"""
    if horizons is None:
        return []
    if isinstance(horizons, str):
        raw: list[Any] = horizons.replace("，", ",").split(",")
    elif isinstance(horizons, (int, float)) and not isinstance(horizons, bool):
        raw = [horizons]
    else:
        try:
            raw = list(horizons)
        except TypeError:
            return []
    found: set[int] = set()
    for item in raw:
        number = _num(item)
        if number is None or number < 1.0 or not number.is_integer():
            continue
        found.add(int(number))
    return sorted(found)


def _documents(documents: Any) -> list:
    """文档容器归一；非容器（``None`` / 文本 / 映射）当空。"""
    if documents is None or isinstance(documents, (str, bytes, Mapping)):
        return []
    try:
        return list(documents)
    except TypeError:
        return []


# ---------------------------------------------------------------------------
# 公开 API
# ---------------------------------------------------------------------------

def pick_affordable(
    candidates: Iterable[Any],
    price_of: Callable[[str], Any],
    *,
    cap: float,
) -> list[dict]:
    """按 ``score`` 降序取前 ``TOP_N`` 只，保留其中「一手买得起」的。

    先按分数取前 ``TOP_N``（名额已定），再在**这 N 只里**筛可买性：
    买不起 / 取不到价格的候选只从结果里消失，**不会**把第 ``TOP_N+1`` 名
    顶上来——「前 N 里至少一只买得起」是 ``summarize`` 的
    ``affordable_days`` 口径，两处必须同解。

    Args:
        candidates: 候选行（``Mapping``，含 ``code`` / ``score``）。非映射行、
            ``code`` 空、``score`` 非数值的行跳过；同分按原顺序。
        price_of: ``code -> 价格``。抛异常 / 返回非正数 / 返回 ``None``
            一律当「取不到价格」。
        cap: 单标的上限（元）。``价格 × LOT <= cap`` 算买得起，**恰好等于**
            也算；``cap`` 非法按 0 处理。

    Returns:
        ``[{"code": str, "score": float}, ...]``，保持分数降序，最多 ``TOP_N`` 只。
    """
    budget = _budget(cap)
    return _affordable(_ranked(candidates), price_of, budget)


def summarize(
    documents: Iterable[Any],
    series_for: Callable[[str], Any],
    *,
    cash: float = 0.0,
    horizons: Iterable[int] = HORIZONS,
) -> dict:
    """聚合一段时间内「空仓的机会成本」。

    Args:
        documents: ``[{"date": "YYYY-MM-DD",
            "candidates": [{"code": ..., "score": ...}]}]``。同一天出现多份
            文档时**先出现的为准**（前一份没有可用候选时不排除后一份，
            与 ``analysis_value.pool_returns`` 同口径）；``candidates``
            不是容器、行不是映射、``score`` 非数值的条目跳过。
        series_for: ``code -> {date: close}``；缺失返回 ``{}`` / ``None``，
            抛异常按「没有行情」处理。**可买性用入场日收盘价判断**，
            因为这里没有单独的报价函数。
        cash: 总资产，单标的上限 = ``cash * CAP_RATIO``；非数值 / 非正数按
            0 处理（一只都买不起，但照常统计 ``days``）。
        horizons: 持有期（交易日），默认 ``HORIZONS``；去重升序，非正 /
            非整数丢弃。

    Returns:
        ``{"days": int, "affordable_days": int, "horizons": {h: {...}}}``；
        每个 ``h`` 下三组 ``affordable`` / ``top`` / ``index``，每组
        ``{"mean": float|None, "win": float|None, "n": int}``
        （``mean`` 百分数，``win`` 百分数 0–100）。空输入时三个周期仍
        全部保留，``n`` 为 0、``mean`` / ``win`` 为 ``None``。
    """
    periods = _normalise_horizons(horizons)
    budget = _cap_of(cash)
    cache: dict[str, _Series | None] = {}
    collected: dict[int, dict[str, list[float]]] = {
        horizon: {"affordable": [], "top": [], "index": []}
        for horizon in periods
    }
    days = 0
    affordable_days = 0
    seen: set[str] = set()

    for document in _documents(documents):
        if not isinstance(document, Mapping):
            continue
        day = _iso_day(document.get("date"))
        if day is None or day in seen:
            continue
        rows = _ranked(document.get("candidates"))
        if not rows:
            continue
        seen.add(day)
        days += 1

        def price_on(code: str) -> float | None:
            """入场日收盘价（同一批行情缓存，一天内只归一一次）。"""
            prepared = _cached_series(cache, series_for, code)
            if prepared is None:
                return None
            return prepared[1].get(day)

        affordable = _affordable(rows, price_on, budget)
        if affordable:
            affordable_days += 1
        top = rows[:TOP_N]
        affordable_codes = [row["code"] for row in affordable]
        top_codes = [row["code"] for row in top]

        for horizon in periods:
            buckets = collected[horizon]
            daily = _daily_returns(affordable_codes, cache, series_for,
                                   day, horizon)
            if daily:
                buckets["affordable"].append(math.fsum(daily) / len(daily))
            daily = _daily_returns(top_codes, cache, series_for, day, horizon)
            if daily:
                buckets["top"].append(math.fsum(daily) / len(daily))
            index_return = _forward(
                _cached_series(cache, series_for, INDEX_CODE), day, horizon)
            if index_return is not None:
                buckets["index"].append(index_return)

    result: dict = {
        "days": days,
        "affordable_days": affordable_days,
        "horizons": {},
    }
    for horizon in periods:
        buckets = collected[horizon]
        result["horizons"][horizon] = {
            "affordable": _group(buckets["affordable"]),
            "top": _group(buckets["top"]),
            "index": _group(buckets["index"]),
        }
    return result
