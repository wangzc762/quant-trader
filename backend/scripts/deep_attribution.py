"""深度分析（``token_usage.scene="deep_signal"``）的收益归因工具。

背景
----
深度分析从第 35 轮起才在记账文档里写 ``code`` / ``decision_action`` /
``decision_confidence``（见 ``backend/engine/analyst.py`` 的
``_deep_record_extra``）。在那之前，一条 ``deep_signal`` 记录只知道「花了多少
token」，不知道「分析的是哪只票、模型说了什么」。于是「深析值不值 79 元/月」
这个问题一直答不了：没有标的，就没有事后收益。

本脚本把「每条深析记录 → 之后 1/5/20 个交易日的超额收益」这条链路补齐：

1. 从 ``token_usage`` 读 ``scene="deep_signal"`` 且带 ``code`` 的记录；
2. 记录日**之后的下一个交易日**入场（记录日当天已经收盘，不能拿当天算）；
3. 用入场日收盘价作为入场价，算第 1/5/20 个交易日后的收益；
4. 同段沪深 300（``IDX000300``）收益作为基准，个股收益减基准得到超额；
5. 汇总均值 / 中位数 / 胜率，样本不足 5 条时明确说「结论不可用」。

口径与取舍
----------
- **入场日 = 记录日之后的下一个交易日**。``created_at`` 是记录写入时间，通常
  在收盘后；当天收盘价在记录之前就已经发生，拿它当前瞻收益会引入未来函数。
- **入场价 = 入场日收盘价**（不取 open）。``bar_store`` 里收盘价最可靠：开盘价
  在部分历史源里缺失、复权口径也更容易漂移；收盘价是日线里最后定稿、各源
  对齐最好的字段。代价是「假设收盘买入」，对深析这种盘后结论反而更贴近真实
  可执行时点。
- **收益是百分数**：``3.2`` 表示 +3.2%。超额也是百分数（百分点），即
  ``个股收益 - 基准收益``，不是比值。
- **基准取不到**时 ``excess`` 全为 ``None``，但个股 ``ret`` 保留：没有基准
  不等于没有个股收益。
- **None 与 0 分开**：缺数据一律 ``None``，不写 0。0 是一个真实的「不涨不跌」
  观测，混进缺失值会把均值和胜率都算歪。
- 纯标准库；只有真正取数时才惰性 import ``backend.db`` / ``backend.engine.
  bar_store``。模块导入本身不碰 Mongo、不碰 pandas、不联网。

数据形状（已核对）
------------------
``token_usage`` 文档示例::

    {"scene": "deep_signal", "code": "601398", "instrument_type": "stock",
     "decision_action": "卖出", "decision_confidence": 0.6,
     "total_tokens": 128684,
     "created_at": "2026-11-17T09:42:12.763+00:00"}

``created_at`` 可能是 ISO 字符串（带/不带时区）或 BSON ``datetime``，两种都
支持；无法解析的跳过并计数。``code`` 缺失 / 为 ``None`` / 空串也跳过并计数。

用法::

    python -X utf8 -m backend.scripts.deep_attribution
    python -X utf8 -m backend.scripts.deep_attribution --days 180 --limit 1000
    python -X utf8 -m backend.scripts.deep_attribution --horizon 1 --horizon 5
    python -X utf8 -m backend.scripts.deep_attribution --json

退出码：``0`` 正常（样本不足也是正常结论）；``2`` 参数非法 / 连接或取数失败。
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import statistics
import sys
from bisect import bisect_right
from datetime import date, datetime, timedelta, timezone

logger = logging.getLogger(__name__)

# 北京时间固定 UTC+8（中国无夏令时，不依赖系统 tzdata）。
BEIJING = timezone(timedelta(hours=8))

# 观察窗口：记录日之后第 1/5/20 个交易日。
HORIZONS = (1, 5, 20)

# 基准：沪深 300 在 K 线库里的键（与 backend.engine.market_regime.BAR_KEY 一致）。
BENCH_CODE = "IDX000300"

# 少于这么多条已归因记录时，只展示描述性统计，不给结论。
MIN_SAMPLE = 5

COLL = "token_usage"
SCENE = "deep_signal"
DEFAULT_DAYS = 90
DEFAULT_LIMIT = 500
UNKNOWN_ACTION = "(未标注)"

# 只取归因要用的字段；不要把整条文档（含 prompt_sections / stages）拉回来。
_PROJECTION = {
    "code": 1,
    "decision_action": 1,
    "decision_confidence": 1,
    "total_tokens": 1,
    "prompt_tokens": 1,
    "completion_tokens": 1,
    "created_at": 1,
    "_id": 0,
}

# 最近一次 attribute() 的跳过明细。attribute() 的契约是返回 rows 列表，没有
# 第二个返回值；CLI 需要把「为什么少了几条」说清楚，故留一个只读诊断口径。
LAST_ATTRIBUTION_STATS = {
    "input": 0,
    "attributed": 0,
    "skipped_no_entry_day": 0,
    "skipped_no_price": 0,
}


# ── 小工具 ──────────────────────────────────────────────────────────────────

def _today() -> date:
    """北京时间「今天」。单测 patch 掉它，窗口就不会随真实时间漂移。"""
    return datetime.now(BEIJING).date()


def _text(value) -> str:
    """尽力转字符串；``None`` 返回空串。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def _as_int(value) -> int:
    """转 int；``None`` / bool / 坏值一律 0（bool 是 int 子类，必须排除）。"""
    if isinstance(value, bool) or value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _positive_float(value) -> float | None:
    """转成有限正数；None / bool / NaN / inf / <= 0 返回 ``None``。

    收盘价和入场价都用它：0 或负数不是「便宜」，是坏数据；NaN 参与均值会把
    整张表变成 NaN，必须在这里挡掉。
    """
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _finite_float(value) -> float | None:
    """转成有限 float；坏值返回 ``None``（收益允许为负，所以不要求 > 0）。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _optional_text(value) -> str | None:
    """去空白后的字符串；None / 空串 / 空白返回 ``None``。"""
    text = _text(value).strip()
    return text or None


def _normalize_horizons(horizons) -> tuple[int, ...]:
    """把 horizon 参数归一成去重、保序的正整数元组。

    ``None`` 用默认 ``HORIZONS``；空序列保持空（调用方明确不要任何窗口）。
    非正整数直接丢弃：``closes[index + 0]`` 是「入场当天」，不是未来收益。
    """
    if horizons is None:
        return HORIZONS
    if isinstance(horizons, int) and not isinstance(horizons, bool):
        horizons = (horizons,)
    out: list[int] = []
    seen: set[int] = set()
    for raw in horizons:
        value = _as_int(raw)
        if value <= 0 or value in seen:
            continue
        seen.add(value)
        out.append(value)
    return tuple(out)


def _horizon_key(value):
    """表格排序键：horizon 正常是 int；JSON round-trip 后可能变成字符串。"""
    try:
        return (0, int(value))
    except (TypeError, ValueError):
        return (1, str(value))


# ── 日期 ────────────────────────────────────────────────────────────────────

def parse_created_day(value) -> str | None:
    """``created_at`` → 北京时间自然日 ``"YYYY-MM-DD"``；坏值返回 ``None``。

    支持四种输入：

    - **带时区的 ISO 字符串**：转成北京时间再取日期。例：
      ``"2026-11-16T17:30:00+00:00"`` → 北京时间 11-17 01:30 → ``"2026-11-17"``。
    - **不带时区的 ISO 字符串**：按字面日期取，不做任何时区换算。写库方如果
      存的是「北京时间但没有偏移」，这样才不会被多减 8 小时。
    - **带时区的 datetime**：同上，转北京时间。
    - **不带时区的 datetime**：按字面日期取。

    ``Z`` / ``z`` 后缀先换成 ``+00:00``（兼容 Python 3.10 及更早的
    ``fromisoformat``）。``date`` 对象也接受，直接返回 ISO 日期。
    """
    if isinstance(value, datetime):
        ts = value
        try:
            # tzinfo 非空但 utcoffset() 为 None 的是「伪 aware」，按 naive 处理，
            # 否则 astimezone() 会把它当成本地时间，日期可能悄悄偏一天。
            if ts.tzinfo is not None and ts.utcoffset() is not None:
                ts = ts.astimezone(BEIJING)
            return ts.date().isoformat()
        except (OverflowError, OSError, ValueError):
            return None

    if isinstance(value, date):
        return value.isoformat()

    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text:
        return None
    if text[-1] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    try:
        ts = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    try:
        if ts.tzinfo is not None and ts.utcoffset() is not None:
            ts = ts.astimezone(BEIJING)
        return ts.date().isoformat()
    except (OverflowError, OSError, ValueError):
        return None


# ── 读库 ────────────────────────────────────────────────────────────────────

def _apply_cursor(cursor, method: str, *args):
    """给游标调 ``sort`` / ``limit``，但容忍假游标返回 ``None``。"""
    func = getattr(cursor, method, None)
    if not callable(func):
        return cursor
    result = func(*args)
    return cursor if result is None else result


def _doc_tokens(doc: dict) -> int:
    """一条文档的总 token 数；缺 ``total_tokens`` 时退化为两段之和。"""
    if doc.get("total_tokens") is not None:
        return max(0, _as_int(doc.get("total_tokens")))
    return max(0, _as_int(doc.get("prompt_tokens"))
               + _as_int(doc.get("completion_tokens")))


def _doc_confidence(value):
    """置信度只接受有限数字；None / bool / 字符串一律 ``None``。

    不做 ``float("0.8")``：字符串置信度是「写库方给错了类型」的诊断线索，
    转成 0.8 就把这个事实抹掉了。
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return _finite_float(value)
    return None


def load_records(db=None, *, days=90, limit=500) -> tuple[list[dict], dict]:
    """读 ``token_usage`` 里的深析记录并收敛字段。

    返回 ``(records, stats)``：

    - ``records``：``{"code", "action", "confidence", "day", "tokens"}`` 的列表；
      ``action`` / ``confidence`` 缺失就是 ``None``；
    - ``stats``：至少含 ``loaded`` / ``skipped_no_code`` / ``skipped_bad_day``，
      另带 ``fetched`` / ``skipped_old`` 方便解释「为什么读到的比库里少」。

    查询只取 ``scene="deep_signal"`` 且 ``code`` 字段存在（``$exists``）的文档，
    按 ``created_at`` 降序、``limit`` 封顶。**时间窗口不在 Mongo 查询里做**：
    库里 ``created_at`` 既有 ISO 字符串也有历史 ``datetime``，用字符串做
    ``$gte`` 会因 BSON 类型排序把 datetime 文档整类漏掉；统一在 Python 里解析
    成北京时间日期后再比较，两种类型一视同仁。

    ``limit`` 先于窗口过滤生效（查询上限就是查询上限）；深析记录总量很小
    （历史约 58 条），这个顺序不会影响实际使用，但文档里要说清楚。

    ``db=None`` 时才惰性 ``get_db()``；模块导入本身不碰 Mongo。
    """
    stats = {
        "fetched": 0,
        "loaded": 0,
        "skipped_no_code": 0,
        "skipped_bad_day": 0,
        "skipped_old": 0,
    }

    if db is None:
        from backend.db import get_db

        db = get_db()
    if db is None:
        raise RuntimeError("MongoDB 不可用（get_db() 返回 None）")

    try:
        days_value = max(0, int(days))
    except (TypeError, ValueError):
        raise ValueError(f"days 必须是非负整数：{days!r}") from None
    try:
        limit_value = max(1, int(limit))
    except (TypeError, ValueError):
        raise ValueError(f"limit 必须是正整数：{limit!r}") from None

    query = {"scene": SCENE, "code": {"$exists": True}}
    cursor = db[COLL].find(query, _PROJECTION)
    if isinstance(cursor, (list, tuple)):
        docs = list(cursor)[:limit_value]
    else:
        cursor = _apply_cursor(cursor, "sort", "created_at", -1)
        cursor = _apply_cursor(cursor, "limit", limit_value)
        docs = list(cursor)[:limit_value]

    # days=90 表示「最近 90 个自然日」：cutoff 当天也算在窗口内。
    cutoff = (_today() - timedelta(days=days_value)).isoformat()
    records: list[dict] = []
    for doc in docs:
        stats["fetched"] += 1
        if not isinstance(doc, dict):
            stats["skipped_no_code"] += 1
            continue

        code = _text(doc.get("code")).strip().upper()
        if not code:
            stats["skipped_no_code"] += 1
            continue

        day = parse_created_day(doc.get("created_at"))
        if day is None:
            stats["skipped_bad_day"] += 1
            continue
        if day < cutoff:
            stats["skipped_old"] += 1
            continue

        records.append({
            "code": code,
            "action": _optional_text(doc.get("decision_action")),
            "confidence": _doc_confidence(doc.get("decision_confidence")),
            "day": day,
            "tokens": _doc_tokens(doc),
        })

    stats["loaded"] = len(records)
    return records, stats


# ── 行情 ────────────────────────────────────────────────────────────────────

def _bars_series(frame) -> dict[str, float]:
    """把 ``bar_store.load_bars()`` 的 DataFrame 归一成 ``{day: close}``。

    只认收盘价；日期统一截前 10 位。坏行（缺列 / 坏日期 / 非正收盘）跳过。
    兼容 list[dict]：单测或上游适配层不一定给 DataFrame。
    """
    if frame is None:
        return {}

    if isinstance(frame, dict):
        frame = [frame]

    rows = None
    iterrows = getattr(frame, "iterrows", None)
    if callable(iterrows):
        rows = iterrows()
    elif isinstance(frame, (list, tuple)):
        rows = enumerate(frame)
    if rows is None:
        return {}

    out: dict[str, float] = {}
    for _, row in rows:
        try:
            day = str(row["date"])[:10]
            close = _positive_float(row["close"])
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if len(day) == 10 and close is not None:
            out[day] = close
    return out


def load_market(codes, start: str | None = None,
                end: str | None = None) -> tuple[dict[str, list], list[str]]:
    """从 ``bar_store`` 读收盘价序列，对齐到同一个交易日历。

    返回 ``(market, calendar)``：

    - ``calendar``：升序交易日 ``["2026-11-17", ...]``，优先用基准
      ``IDX000300`` 的日期；基准缺失时退化为所有代码日期的并集；
    - ``market``：``{code: [close, ...]}``，**每个列表与 calendar 等长、按下标
      一一对应**；某代码当天没有数据时该位置是 ``None``（不是 0，也不是
      跳过 —— 跳过会让后面所有下标错位）。

    这个「等长对齐」是 :func:`attribute` 能用 ``closes[entry_index + h]`` 的
    前提。``bar_store.load_bars()`` 返回按日期升序的 DataFrame 或 ``None``；
    这里只读、不写库、不联网。

    只惰性 import ``bar_store``：模块导入本身不拉 pandas / pymongo。
    """
    from backend.engine import bar_store

    wanted: list[str] = []
    seen: set[str] = set()
    for code in codes or ():
        text = _text(code).strip().upper()
        if text and text not in seen:
            seen.add(text)
            wanted.append(text)
    if BENCH_CODE not in seen:
        wanted.append(BENCH_CODE)

    series: dict[str, dict[str, float]] = {}
    for code in wanted:
        frame = bar_store.load_bars(code, start, end)
        rows = _bars_series(frame)
        if rows:
            series[code] = rows

    if BENCH_CODE in series:
        calendar = sorted(series[BENCH_CODE])
    else:
        calendar = sorted({day for rows in series.values() for day in rows})

    market = {
        code: [rows.get(day) for day in calendar]
        for code, rows in series.items()
    }
    return market, calendar


# ── 收益 / 归因 ─────────────────────────────────────────────────────────────

def forward_returns(entry_price, closes, entry_index,
                    horizons=HORIZONS) -> dict[int, float | None]:
    """从入场价算「其后再过 h 个交易日」的收益（百分数）。

    ``closes`` 是**升序**收盘价列表，``entry_index`` 是入场价所在下标；``h=5``
    取 ``closes[entry_index + 5]``，即入场日之后再数 5 个交易日，不含入场日。

    - ``entry_price <= 0`` / 坏值 → 所有 horizon 都是 ``None``；
    - 目标下标越界（样本还没走够）→ 该 horizon ``None``；
    - 目标收盘缺失 / 非正 / NaN → 该 horizon ``None``；
    - 返回 ``{h: 百分数}``，``3.2`` 表示 +3.2%。

    越界返回 ``None`` 而不是 0：0 会被当成「持平」混进胜率，None 会被
    :func:`summarize` 正确排除。
    """
    hs = _normalize_horizons(horizons)
    result: dict[int, float | None] = {h: None for h in hs}

    entry = _positive_float(entry_price)
    if entry is None:
        return result

    if isinstance(entry_index, bool):
        return result
    try:
        index = int(entry_index)
    except (TypeError, ValueError):
        return result
    if index < 0 or closes is None:
        return result
    try:
        length = len(closes)
    except TypeError:
        return result
    if index >= length:
        return result

    for h in hs:
        target = index + h
        if target >= length:
            continue
        try:
            close = _positive_float(closes[target])
        except (IndexError, KeyError, TypeError):
            continue
        if close is None:
            continue
        result[h] = (close / entry - 1.0) * 100.0
    return result


def _lookup_series(market: dict, code: str):
    """在 market 里找代码对应的收盘序列；大小写不敏感地兜一次。"""
    if not isinstance(market, dict):
        return None
    series = market.get(code)
    if series is None:
        series = market.get(code.upper())
    if series is None:
        series = market.get(code.lower())
    return series


def attribute(records, market, calendar, *, horizons=HORIZONS,
              bench_code: str = BENCH_CODE) -> list[dict]:
    """把每条记录归因到「记录日之后的下一个交易日」，算收益与超额。

    ``market`` 是 ``{code: [close, ...]}``，``calendar`` 是升序交易日；两者按
    下标对齐（见 :func:`load_market`）。对每条记录：

    - **入场日 = calendar 里第一个严格晚于记录日的交易日**。记录日当天已经
      收盘，当天价格不能当前瞻收益；找不到（记录日已是日历最后一天、或日历
      为空）→ 跳过并计数。
    - **入场价 = 入场日收盘价**（不取 open：``bar_store`` 的收盘价最可靠，
      开盘价缺失/复权漂移更多）。
    - **基准**取 ``market[bench_code]`` 同一入场日、同一持有区间；基准缺失时
      ``excess`` 的每个 horizon 都是 ``None``，但 ``ret`` 照常保留。
    - 个股在入场日没有有效收盘（代码不在 market、序列太短、收盘 <= 0）→
      跳过并计数。**不能**把这条塞进 rows 再让 ``ret`` 全 None：那会让
      ``summarize`` 的 ``n`` 虚高。

    返回的每条 row::

        {"code", "action", "confidence", "day", "entry_day",
         "ret": {h: 百分数 | None}, "excess": {h: 百分数 | None}}

    跳过明细写在模块级 :data:`LAST_ATTRIBUTION_STATS`（CLI 用来解释样本数）。
    """
    hs = _normalize_horizons(horizons)
    cal = [str(day)[:10] for day in (calendar or [])]
    series_bench = _lookup_series(market, bench_code) if bench_code else None

    stats = LAST_ATTRIBUTION_STATS
    stats.update({"input": len(records or ()), "attributed": 0,
                  "skipped_no_entry_day": 0, "skipped_no_price": 0})

    rows: list[dict] = []
    for record in records or ():
        if not isinstance(record, dict):
            stats["skipped_no_price"] += 1
            continue

        raw_code = _text(record.get("code")).strip()
        day = str(record.get("day") or "")[:10]
        if not raw_code or not day:
            stats["skipped_no_price"] += 1
            continue

        # 严格晚于记录日：bisect_right 返回第一个 > day 的位置。
        position = bisect_right(cal, day)
        if position >= len(cal):
            stats["skipped_no_entry_day"] += 1
            continue
        entry_day = cal[position]

        series = _lookup_series(market, raw_code)
        if series is None:
            stats["skipped_no_price"] += 1
            continue
        try:
            entry_price = _positive_float(series[position])
        except (IndexError, KeyError, TypeError):
            entry_price = None
        if entry_price is None:
            stats["skipped_no_price"] += 1
            continue

        ret = forward_returns(entry_price, series, position, hs)

        bench_ret: dict[int, float | None] = {}
        if series_bench is not None:
            try:
                bench_entry = _positive_float(series_bench[position])
            except (IndexError, KeyError, TypeError):
                bench_entry = None
            if bench_entry is not None:
                bench_ret = forward_returns(bench_entry, series_bench, position, hs)

        excess: dict[int, float | None] = {}
        for h in hs:
            stock = ret.get(h)
            bench = bench_ret.get(h) if bench_ret else None
            excess[h] = None if stock is None or bench is None else stock - bench

        rows.append({
            "code": raw_code,
            "action": record.get("action"),
            "confidence": record.get("confidence"),
            "day": day,
            "entry_day": entry_day,
            "ret": ret,
            "excess": excess,
        })

    stats["attributed"] = len(rows)
    if stats["skipped_no_entry_day"] or stats["skipped_no_price"]:
        logger.info(
            "deep_attribution: 跳过无入场日 %d 条、缺价格 %d 条（输入 %d 条）",
            stats["skipped_no_entry_day"], stats["skipped_no_price"],
            stats["input"],
        )
    return rows


# ── 汇总 / 展示 ─────────────────────────────────────────────────────────────

def _row_value(row: dict, field: str, horizon: int) -> float | None:
    """取 ``row[field][horizon]`` 的有限 float；缺失 / None / 坏值返回 None。"""
    values = row.get(field) if isinstance(row, dict) else None
    if not isinstance(values, dict):
        return None
    value = values.get(horizon)
    if value is None:
        # JSON round-trip 后 horizon 键可能变成字符串。
        value = values.get(str(horizon))
    return _finite_float(value)


def _stats_block(rets: list[float], excesses: list[float]) -> dict:
    """一个 horizon 的统计块；无有效值时所有指标是 None（不抛、不写 0）。"""
    return {
        "n": len(rets),
        "mean": statistics.fmean(rets) if rets else None,
        "median": statistics.median(rets) if rets else None,
        # 胜率是 0..1 的比例，不是百分数；展示层再乘 100。
        "win_rate": (sum(1 for value in rets if value > 0) / len(rets)
                     if rets else None),
        "mean_excess": statistics.fmean(excesses) if excesses else None,
        "excess_win_rate": (sum(1 for value in excesses if value > 0)
                            / len(excesses) if excesses else None),
    }


def _action_key(value) -> str:
    """by_action 的分组名：缺失 / 空白归到 ``(未标注)``。"""
    text = _text(value).strip()
    return text or UNKNOWN_ACTION


def summarize(rows, *, horizons=HORIZONS,
              min_sample: int = MIN_SAMPLE) -> dict:
    """汇总已归因记录，返回可直接 JSON 化的统计结构。

    结构::

        {"n": 已归因记录数,
         "enough": n >= min_sample,
         "by_horizon": {h: {"n", "mean", "median", "win_rate",
                            "mean_excess", "excess_win_rate"}},
         "by_action": {action: {"n", "by_horizon": {h: 同上}}}}

    口径：

    - 顶层 ``n`` 是**记录数**（含某些 horizon 还没走够的记录）；每个 horizon
      的 ``n`` 才是该窗口的有效样本数，缺值被排除。
    - ``mean`` / ``median`` 是百分数（``3.2`` = +3.2%）；``mean_excess`` 是
      超额收益的百分数（百分点）。
    - ``win_rate`` / ``excess_win_rate`` 是 0..1 的比例；严格 ``> 0`` 才算赢，
      0 不算。
    - 某 horizon 没有任何有效值 → 该 horizon ``n=0``、其余字段 ``None``，
      不抛异常（数据还没攒够是常态，不是错误）。
    """
    hs = _normalize_horizons(horizons)
    clean_rows = [row for row in (rows or ()) if isinstance(row, dict)]
    total = len(clean_rows)
    try:
        threshold = max(0, int(min_sample))
    except (TypeError, ValueError):
        threshold = MIN_SAMPLE

    def block(subset: list[dict]) -> dict[int, dict]:
        out: dict[int, dict] = {}
        for h in hs:
            rets: list[float] = []
            excesses: list[float] = []
            for row in subset:
                ret = _row_value(row, "ret", h)
                if ret is not None:
                    rets.append(ret)
                excess = _row_value(row, "excess", h)
                if excess is not None:
                    excesses.append(excess)
            out[h] = _stats_block(rets, excesses)
        return out

    groups: dict[str, list[dict]] = {}
    for row in clean_rows:
        groups.setdefault(_action_key(row.get("action")), []).append(row)

    by_action: dict[str, dict] = {}
    for action in sorted(groups):
        subset = groups[action]
        by_action[action] = {"n": len(subset), "by_horizon": block(subset)}

    return {
        "n": total,
        "enough": total >= threshold,
        "by_horizon": block(clean_rows),
        "by_action": by_action,
    }


def _fmt_num(value) -> str:
    """表格里的收益数字：None → ``—``，否则带符号保留两位。"""
    number = _finite_float(value)
    return "—" if number is None else f"{number:+.2f}"


def _fmt_rate(value) -> str:
    """表格里的胜率：None → ``—``，否则 0..1 比例转百分数。"""
    number = _finite_float(value)
    return "—" if number is None else f"{number * 100:.1f}%"


def format_report(summary) -> str:
    """把 :func:`summarize` 的结果排成人读表格。

    ``enough`` 为 False 时，**第一行**必须是明确的「样本不足」结论；此时表格
    只是描述性统计，不能读成操作信号。任何情况下都不把均值写成行动指令。
    """
    if not isinstance(summary, dict):
        summary = {}

    total = _as_int(summary.get("n"))
    enough = bool(summary.get("enough", False))
    threshold = _as_int(summary.get("min_sample"))
    by_horizon = summary.get("by_horizon") or {}
    horizons = sorted(by_horizon, key=_horizon_key)

    lines: list[str] = []
    if enough:
        suffix = f"，阈值≥{threshold}" if threshold else ""
        lines.append(
            f"深度分析归因（n={total}{suffix}）："
            "按记录日之后第 N 个交易日收盘计算。"
        )
    else:
        # 第一行必须是结论本身；后面的表格再好看也不能翻案。
        limit_text = f"<{threshold}" if threshold else ""
        lines.append(
            f"样本不足（n={total}{limit_text}），结论不可用；"
            "以下仅为描述性统计，不构成操作依据。"
        )
    lines.append(
        "口径：入场=记录日之后的下一个交易日收盘；收益为百分数，"
        "超额=个股收益−沪深300收益。"
    )
    lines.append("")

    header = (f"{'horizon':<8}{'n':>5}{'均值%':>11}{'中位%':>11}"
              f"{'胜率':>10}{'超额均值%':>13}{'超额胜率':>10}")
    lines.append(header)
    lines.append("-" * len(header))
    for h in horizons:
        item = by_horizon.get(h) or {}
        lines.append(
            f"{str(h):<8}{_as_int(item.get('n')):>5}"
            f"{_fmt_num(item.get('mean')):>11}"
            f"{_fmt_num(item.get('median')):>11}"
            f"{_fmt_rate(item.get('win_rate')):>10}"
            f"{_fmt_num(item.get('mean_excess')):>13}"
            f"{_fmt_rate(item.get('excess_win_rate')):>10}"
        )

    by_action = summary.get("by_action") or {}
    if by_action:
        lines.append("")
        lines.append("按 action 分组（n 为该组记录数；各 horizon 只列均值）：")
        action_header = f"{'action':<10}{'n':>5}" + "".join(
            f"{(str(h) + '日均值%'):>13}" for h in horizons
        )
        lines.append(action_header)
        lines.append("-" * len(action_header))
        for action in sorted(by_action, key=str):
            item = by_action.get(action) or {}
            action_horizon = item.get("by_horizon") or {}
            row = f"{str(action):<10}{_as_int(item.get('n')):>5}"
            for h in horizons:
                value = (action_horizon.get(h) or {}).get("mean")
                row += f"{_fmt_num(value):>13}"
            lines.append(row)

    return "\n".join(lines)


# ── CLI ─────────────────────────────────────────────────────────────────────

class _ArgError(Exception):
    """argparse 的错误出口：让 ``main()`` 返回 2 而不是抛 ``SystemExit``。"""


class _Parser(argparse.ArgumentParser):
    def error(self, message):            # noqa: D401 - argparse 钩子
        raise _ArgError(message)


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="python -m backend.scripts.deep_attribution",
        description="深度分析（deep_signal）收益归因：记录日次日入场，"
                    "统计 1/5/20 个交易日后的个股收益与沪深300超额。只读。",
        epilog="示例：python -X utf8 -m backend.scripts.deep_attribution "
               "--days 180 --horizon 1 --horizon 5 --json",
    )
    parser.add_argument(
        "--days", type=int, default=DEFAULT_DAYS, metavar="N",
        help=f"只统计最近 N 个自然日创建的记录（默认 {DEFAULT_DAYS}，最小 1）",
    )
    parser.add_argument(
        "--horizon", type=int, action="append", default=None, metavar="N",
        help="观察窗口（可重复，默认 1/5/20）；单位是交易日",
    )
    parser.add_argument(
        "--min-sample", type=int, default=MIN_SAMPLE, metavar="N",
        help=f"样本充足阈值（默认 {MIN_SAMPLE}）；低于它只给描述性统计",
    )
    parser.add_argument(
        "--json", action="store_true",
        help="输出 JSON（stdout 只有 JSON，便于程序消费）",
    )
    parser.add_argument(
        "--limit", type=int, default=DEFAULT_LIMIT, metavar="N",
        help=f"最多读取 N 条记录（默认 {DEFAULT_LIMIT}）",
    )
    return parser


def _one_line(text: str) -> str:
    """压成一行：异常信息里的换行会把 stderr 的「一行中文」冲散。"""
    return " ".join(str(text).split())


def _fatal(message: str) -> int:
    """致命错误统一走这里：stderr 一行 ``[fatal] ...``，返回 2，不抛栈。"""
    print(f"[fatal] {_one_line(message)}", file=sys.stderr)
    return 2


def _json_payload(summary: dict, *, records: int, rows: int,
                  horizons: tuple[int, ...], min_sample: int,
                  stats: dict) -> dict:
    """``--json`` 的顶层结构：summary 的字段原样保留，再加取数诊断。"""
    payload = dict(summary)
    payload.update({
        "horizons": list(horizons),
        "min_sample": min_sample,
        "records": records,
        "attributed": rows,
        "skipped": max(0, records - rows),
        "load_stats": stats,
    })
    return payload


def main(argv=None) -> int:
    """CLI 入口：返回退出码（0 成功 / 2 参数、连接或取数失败）。"""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except _ArgError as exc:
        return _fatal(f"参数错误：{exc}")
    except SystemExit as exc:            # --help / --version
        return int(exc.code or 0)

    if args.days < 1:
        return _fatal("参数错误：--days 必须 >= 1")
    if args.limit < 1:
        return _fatal("参数错误：--limit 必须 >= 1")
    if args.min_sample < 1:
        return _fatal("参数错误：--min-sample 必须 >= 1")
    if args.horizon:
        bad = [value for value in args.horizon if value < 1]
        if bad:
            return _fatal(f"参数错误：--horizon 必须 >= 1，收到 {bad}")
        horizons = tuple(sorted(set(args.horizon)))
    else:
        horizons = HORIZONS

    try:
        records, stats = load_records(days=args.days, limit=args.limit)
    except Exception as exc:             # noqa: BLE001 - 读库失败统一退出 2
        return _fatal(f"读取 {COLL} 失败：{type(exc).__name__}: {exc}")

    rows: list[dict] = []
    if records:
        codes = sorted({record["code"] for record in records} | {BENCH_CODE})
        start = min(record["day"] for record in records)
        end = max(_today().isoformat(), max(record["day"] for record in records))
        try:
            market, calendar = load_market(codes, start, end)
        except Exception as exc:         # noqa: BLE001 - 取行情失败统一退出 2
            return _fatal(f"读取行情失败：{type(exc).__name__}: {exc}")
        if not calendar:
            return _fatal("读取行情失败：交易日历为空（bar_store 没有数据或不可用）")
        rows = attribute(records, market, calendar, horizons=horizons)

    summary = summarize(rows, horizons=horizons, min_sample=args.min_sample)

    if args.json:
        payload = _json_payload(
            summary, records=len(records), rows=len(rows),
            horizons=horizons, min_sample=args.min_sample, stats=stats,
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return 0

    # 人读模式：format_report 的第一行必须是「样本不足」结论（若不足），
    # 所以先打报表，再追加取数诊断，不能在前面插任何寒暄。
    text_summary = dict(summary)
    text_summary["min_sample"] = args.min_sample
    print(format_report(text_summary))
    print()
    print(
        f"数据：token_usage 读取 {stats.get('loaded', 0)} 条"
        f"（无 code 跳过 {stats.get('skipped_no_code', 0)}，"
        f"坏 created_at {stats.get('skipped_bad_day', 0)}，"
        f"窗口外 {stats.get('skipped_old', 0)}）；"
        f"归因 {len(rows)} 条，未归因 {len(records) - len(rows)} 条"
        f"（无入场日 {LAST_ATTRIBUTION_STATS.get('skipped_no_entry_day', 0)}，"
        f"缺价格 {LAST_ATTRIBUTION_STATS.get('skipped_no_price', 0)}）。"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
