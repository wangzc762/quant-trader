#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""按单一来源整段重建 `daily_bars` 里某只标的（ETF / 股票）。

为什么需要它
------------
`daily_bars` 是按代码索引的，不按「来源」索引。不同标的的历史来自不同抓取通道
（`em` / `tx` / `sina_etf` / `bs`），而复权口径并不一致：

- `em`（东方财富）、`tx`（腾讯）：**前复权**；
- `sina_etf`（新浪 ETF 接口）：**不复权**。

于是「给某只 ETF 补 2022 年的历史」不能靠拼接完成：`bar_store.save_bars` 的
跨源基准校验会在新旧序列重叠的那几天上比收盘价，偏离超过 `CROSS_SRC_TOL`
（0.5%）就拒绝写入。实测 `159901` 重叠 4 天的中位偏差是 **3.3242%**，正是
「不复权 vs 前复权」的典型差距 —— 调阈值只会把坏数据放进来。

唯一安全的补法是**整段单源重建**：把这只标的的现有序列整段删掉，用同一个来源
重新拉全区间，再校验连续性。本脚本就是这条路径的受控入口：删除必须显式给
`--purge`，默认只做只读探测。

用法
----
先把计划看清楚（只读库，不联网、不删不写）::

    python -m backend.scripts.rebuild_bars_single_source \\
        --codes 159901 --start 2022-03-01

确认无误再真跑，并把「重建前」的备份信息落成 JSON::

    python -m backend.scripts.rebuild_bars_single_source \\
        --codes 159901,510300 --start 2022-03-01 --purge \\
        --json logs/rebuild_20221105.json

安全边界
--------
1. 没有 `--purge`：绝不调用 `bar_store.purge` 与 `bar_store.save_bars`，只读
   `coverage` / `stored_src` 出计划。
2. 有 `--purge`：先 `purge` 再取数；取数函数若自己落了库（见下），不重复写。
3. `--dry-run` 优先级最高：与 `--purge` 同时给时只打印计划，不删、不写、不联网。
4. 写入前必须拿到来源标记（`df.attrs["source"]` 或回读到的 `stored_src`）；
   拿不到就拒绝写入 —— 来源不明等于复权口径不明。
5. 任何一只标的失败都不中断其余标的，最后按「有失败=1」汇总退出码。
6. `--purge` 真正删除之前先过库名守卫（`backend/scripts/_safety.py`）：当前库是
   生产库（默认 `quant_trader`，可用 `QT_PRODUCTION_DB_NAMES` 覆盖）时必须显式
   给 `--allow-prod`，否则打一行 `错误：…` 并退出 2 —— 不删、不取数。`--dry-run`
   与只读探测（没有 `--purge`）不触发守卫。

与 `_fetch_daily_bars_extended` 的约定
--------------------------------------
`qbot_strategies._fetch_daily_bars_extended` 内部已经 `save_bars`，正常返回
`None`；只有某些通道把 df 原样交回来时才会拿到 df。所以本脚本有两条路径：

- 取数返回 df：自己校验并 `save_bars(code, df, src=...)`；
- 取数返回 None：数据已在库里，改为 `bar_store.load_bars` 回读校验；校验不过
  再把这段坏序列 `purge` 掉，不留半截。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

from backend.engine import bar_store
from backend.scripts import _safety, backfill_stock_bars

logger = logging.getLogger("rebuild_bars_single_source")

#: 重建区间的默认起点。2022-03-01 是这批 ETF 想补齐的最早月份，可按需覆盖。
DEFAULT_START = "2022-03-01"
#: 默认标的类型：本脚本的第一批需求全是 ETF。
DEFAULT_INSTRUMENT_TYPE = "etf"
#: 少于这个根数视为「数据不足」，一律进重建（重建后可能更全）。
DEFAULT_MIN_BARS = 120
#: 首日容差：起止日多半落在周末或长假，允许比目标起点晚一周。
START_TOL_DAYS = 7
#: 末日容差：少 10 天以内仍算「覆盖到 end」。
END_TOL_DAYS = 10
#: 上市日容差：两家源给出的最早可用日与重建序列首日相差不超过这么多天，
#: 就认为「首日晚于请求起点」是因为标的本身晚于起点上市，而不是取数被截断。
INCEPTION_TOL_DAYS = 5
#: `validate_series` 要求的必需列。
REQUIRED_COLUMNS = ("date", "open", "high", "low", "close", "volume")

_DATE_FMT = "%Y-%m-%d"


# ── 小工具 ──────────────────────────────────────────────────────────────────

def _norm_day(value) -> str | None:
    """把各种日期写法归一成 `YYYY-MM-DD`；认不出来返回 None。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.strftime(_DATE_FMT)
    if isinstance(value, date):
        return value.strftime(_DATE_FMT)
    text = str(value).strip()
    if not text:
        return None
    head = text[:10].replace("/", "-")
    try:
        return datetime.strptime(head, _DATE_FMT).strftime(_DATE_FMT)
    except ValueError:
        return None


def _shift(day, days: int) -> str | None:
    """日期加减天数，返回 `YYYY-MM-DD`。"""
    norm = _norm_day(day)
    if norm is None:
        return None
    base = datetime.strptime(norm, _DATE_FMT)
    return (base + timedelta(days=days)).strftime(_DATE_FMT)


def _fetch_window(code, start, end, instrument_type=None):
    """取数薄封装（真实实现内部已落库并通常返回 None），单独成函数便于打桩。"""
    return backfill_stock_bars._fetch_window(code, start, end, instrument_type)


def _days_between(a, b) -> int:
    """两个 `YYYY-MM-DD` 相差多少天（绝对值）；认不出来返回一个很大的数。"""
    left, right = _norm_day(a), _norm_day(b)
    if left is None or right is None:
        return 10 ** 6
    try:
        return abs((date.fromisoformat(left) - date.fromisoformat(right)).days)
    except ValueError:                                    # pragma: no cover - 已归一
        return 10 ** 6


def probe_inception(code, instrument_type, start, end) -> dict:
    """问两家源「最早能取到哪一天」，判断首日晚于请求起点是不是真上市日。

    只在**校验失败且唯一原因是首日**时调用，且只读不写。返回
    ``{"earliest": "YYYY-MM-DD" | None, "sources": {源名: 首日}}``：
    两家都取不到时 ``earliest`` 为 None，调用方按原失败处理。
    """
    from backend.engine.akshare_client import fund_etf_hist_em, stock_zh_a_hist

    start_fmt = _norm_day(start).replace("-", "")
    end_fmt = _norm_day(end).replace("-", "")
    sources = {}
    for name, fn in (("em", fund_etf_hist_em), ("tx", stock_zh_a_hist)):
        try:
            frame = fn(symbol=code, period="daily", start_date=start_fmt,
                       end_date=end_fmt, adjust="qfq")
        except Exception as exc:                          # 单源失败不影响另一家
            logger.debug("%s 上市日探测 %s 失败: %s", code, name, str(exc)[:80])
            continue
        first = _first_date_of(frame)
        if first is not None:
            sources[name] = first
    earliest = min(sources.values()) if sources else None
    return {"earliest": earliest, "sources": sources}


def _first_date_of(frame) -> str | None:
    """从 akshare 原始帧（中文列）或已归一帧里取首日。"""
    if frame is None or getattr(frame, "empty", True):
        return None
    for column in ("date", "日期"):
        if column in getattr(frame, "columns", ()):
            try:
                return _norm_day(frame[column].iloc[0])
            except Exception:                             # pragma: no cover - 脏帧
                return None
    return None


def validate_with_inception(frame, start, end, *, min_bars, code,
                            instrument_type, probe_fn=None):
    """校验序列；首日只有「晚于起点」一个毛病时，用两家源的上市日证据放行。

    返回 ``(validation, inception)``。``inception`` 非 None 表示这次是**按
    实际上市日**校验通过的，调用方不应再 purge 数据，并把证据写进报告 ——
    否则「ETF 上市晚于请求起点」会被当成取数截断，重建反复失败。
    """
    validation = validate_series(frame, start, end, min_bars=min_bars)
    if validation.get("ok") or probe_fn is None:
        return validation, None
    reasons = list(validation.get("reasons") or ())
    if not reasons or any(not str(r).startswith("首日 ") for r in reasons):
        return validation, None
    try:
        info = probe_fn(code, instrument_type, start, end) or {}
    except Exception as exc:                              # 探测失败按原判定
        logger.debug("%s 上市日探测失败: %s", code, exc)
        return validation, None
    earliest = _norm_day(info.get("earliest"))
    first = _norm_day(validation.get("first"))
    if earliest is None or first is None:
        return validation, None
    if _days_between(first, earliest) > INCEPTION_TOL_DAYS:
        return validation, None
    retry = validate_series(frame, earliest, end, min_bars=min_bars)
    inception = {"requested": _norm_day(start), "effective": earliest,
                 "evidence": dict(info.get("sources") or {})}
    retry["inception"] = inception
    return retry, inception


def _series_sources(code):
    """该标的在库里出现过的全部来源。

    返回 ``None`` 表示查不到（库不可用 / 没有 distinct 能力），``[]`` 表示
    「序列不存在」。不能拿 `bar_store.stored_src` 判断单源：它只看最新一根，
    混源序列会被误判成单源。
    """
    try:
        coll = bar_store._coll()
    except Exception:                                    # pragma: no cover - 库不可用
        logger.debug("取不到 daily_bars 集合，来源未知: %s", code)
        return None
    try:
        values = coll.distinct("src", {"code": bar_store._norm(code)})
    except Exception:                                    # pragma: no cover - 驱动差异
        logger.debug("distinct(src) 失败，来源未知: %s", code)
        return None
    if values is None:
        return None
    return sorted({str(v) for v in values if v})


def is_single_source(code, *, sources_fn=None) -> bool | None:
    """序列是否只由一个来源构成；``None`` = 无法确认。"""
    fn = sources_fn if sources_fn is not None else _series_sources
    sources = fn(code)
    if sources is None:
        return None
    return len(sources) <= 1


# ── ① 计划：哪些该重建 ──────────────────────────────────────────────────────

def plan_rebuild(codes, start, end, *, coverage_fn=None, min_bars=None,
                 sources_fn=None):
    """算出每只标的该「整段重建」还是「已经覆盖、可以跳过」。

    参数
    ----
    codes : 可迭代的代码串（`000001` / `000001.SZ` 都行）。
    start, end : 目标区间（`YYYY-MM-DD`）。
    coverage_fn : 默认 `bar_store.coverage`，返回 `(first, last, n)`。
    min_bars : 少于这个根数就进重建，默认 `DEFAULT_MIN_BARS`。
    sources_fn : 默认 `_series_sources`，用于判断是否单源。

    `coverage_fn` / `min_bars` / `sources_fn` 的默认值写成 ``None`` 占位、
    在调用时再解析：这样测试打桩 `bar_store.coverage` 后能直接生效，也避免
    模块导入期就把函数对象钉死。

    返回
    ----
    list[dict]，顺序与 `codes` 一致，每项::

        {"code", "first", "last", "n", "action", "reasons",
         "single_source", "src", "start", "end"}

    `action` 取 ``"skip_covered"``（单源、覆盖起点、尾部新鲜、根数足够）或
    ``"rebuild"``。判定 `skip_covered` 要同时满足四条，任一不满足都进重建，
    并把原因写进 `reasons`，报告里因此能解释「为什么这次要动它」：

    1. 库里非空（`n > 0`）；
    2. 单源（混源正是本脚本要治的病，覆盖再全也不能跳过）；
    3. `first <= start + 7 天`；
    4. `n >= min_bars` 且 `last >= end - 10 天`。

    第 4 条里的尾部条件是对直觉的一点补充：只要求「起点够早」会把一段停在两年
    前的序列判成健康，补数时反而漏掉它。`END_TOL_DAYS` 与 `validate_series`
    用的是同一个阈值。
    """
    coverage = coverage_fn if coverage_fn is not None else bar_store.coverage
    sources = sources_fn if sources_fn is not None else _series_sources
    floor = DEFAULT_MIN_BARS if min_bars is None else int(min_bars)

    start_day = _norm_day(start)
    end_day = _norm_day(end)
    if start_day is None:
        raise ValueError(f"start 不是合法日期: {start!r}")
    if end_day is None:
        raise ValueError(f"end 不是合法日期: {end!r}")

    first_limit = _shift(start_day, START_TOL_DAYS) or start_day
    last_limit = _shift(end_day, -END_TOL_DAYS) or end_day

    plan = []
    for raw in codes or ():
        code = str(raw).strip()
        if not code:
            continue
        first, last, count = coverage(code)
        first = _norm_day(first)
        last = _norm_day(last)
        count = int(count or 0)

        reasons = []
        if count <= 0:
            reasons.append("库里没有该标的，直接新建")
            single = None
        else:
            found = sources(code)
            single = None if found is None else len(found) <= 1
            if found is None:
                reasons.append("无法确认是否单源，按需重建处理")
            elif not single:
                reasons.append(
                    f"混源（{'/'.join(found)}），必须整段单源重建")
            if first is None or first > first_limit:
                reasons.append(f"起点 {first or '未知'} 晚于目标 {first_limit}")
            if count < floor:
                reasons.append(f"根数 {count} < {floor}，重建后可能更全")
            if last is None or last < last_limit:
                reasons.append(
                    f"末日 {last or '未知'} 早于 {last_limit}，尾部不新鲜")

        try:
            src = bar_store.stored_src(code)
        except Exception:                                # pragma: no cover - 主库不可用
            src = None

        plan.append({
            "code": code,
            "first": first,
            "last": last,
            "n": count,
            "action": "rebuild" if reasons else "skip_covered",
            "reasons": reasons,
            "single_source": single,
            "src": src,
            "start": start_day,
            "end": end_day,
        })
    return plan


# ── ② 校验：重建出来的序列能不能用 ──────────────────────────────────────────

def validate_series(df, start, end, *, min_bars=None):
    """检查一段重建出来的日线是否连续、够长、口径可信。

    检查项（对应 `reasons` 里的六类不合格）：

    1. 必需列齐全（`date/open/high/low/close/volume`）；
    2. 日期升序、无重复；
    3. 首日不晚于 `start + 7 天`；
    4. 末日不早于 `end - 10 天`；
    5. 总根数不少于 `min_bars`；
    6. 非空（没有 K 线的 df 上面几条也会挂，这里单独给一句人话）。

    返回 ``{"ok": bool, "reasons": [...], "n", "first", "last",
    "missing_columns"}``。`ok` 只在 `reasons` 为空时为真 —— 调用方据此决定
    要不要写入，别自己再拼条件。
    """
    floor = DEFAULT_MIN_BARS if min_bars is None else int(min_bars)
    start_day = _norm_day(start)
    end_day = _norm_day(end)
    if start_day is None:
        raise ValueError(f"start 不是合法日期: {start!r}")
    if end_day is None:
        raise ValueError(f"end 不是合法日期: {end!r}")

    reasons = []
    report = {"ok": False, "reasons": reasons, "n": 0, "first": None,
              "last": None, "missing_columns": []}

    if df is None:
        report["missing_columns"] = list(REQUIRED_COLUMNS)
        reasons.append(f"缺少必需列 {','.join(REQUIRED_COLUMNS)}（取数为空）")
        return report

    missing = [c for c in REQUIRED_COLUMNS if c not in getattr(df, "columns", ())]
    report["missing_columns"] = missing
    if missing:
        reasons.append(f"缺少必需列 {','.join(missing)}")

    if getattr(df, "empty", True):
        reasons.append("没有任何 K 线")
        return report

    dates = [_norm_day(v) for v in df["date"]] if "date" in df.columns else []
    if any(d is None for d in dates):
        reasons.append("存在无法解析的日期")
        dates = [d for d in dates if d is not None]
    if not dates:
        reasons.append("没有任何 K 线")
        return report

    report["n"] = len(dates)
    report["first"] = dates[0]
    report["last"] = dates[-1]

    if list(dates) != sorted(dates):
        bad = next(i for i in range(1, len(dates)) if dates[i] < dates[i - 1])
        reasons.append(
            f"日期不是升序：第 {bad + 1} 行 {dates[bad]} 早于上一行 "
            f"{dates[bad - 1]}")
    duplicated = len(dates) - len(set(dates))
    if duplicated:
        repeats = sorted({d for d in dates if dates.count(d) > 1})[:3]
        reasons.append(f"日期重复 {duplicated} 处（如 {', '.join(repeats)}）")

    first_limit = _shift(start_day, START_TOL_DAYS) or start_day
    last_limit = _shift(end_day, -END_TOL_DAYS) or end_day
    if dates[0] > first_limit:
        reasons.append(f"首日 {dates[0]} 晚于 {first_limit}")
    if dates[-1] < last_limit:
        reasons.append(f"末日 {dates[-1]} 早于 {last_limit}")
    if report["n"] < floor:
        reasons.append(f"总根数 {report['n']} < {floor}")

    report["ok"] = not reasons
    return report


# ── ③ 汇总 ──────────────────────────────────────────────────────────────────

def summarize(results):
    """把每只的结果数成 `{rebuilt, skipped, failed, rows}`。

    只数已执行的三种状态。只读探测下待重建的标的记为 ``"planned"``，既不算
    重建成功也不算失败；`rows` 只累加真正写进库的行数。
    """
    summary = {"rebuilt": 0, "skipped": 0, "failed": 0, "rows": 0}
    for item in results or ():
        status = (item or {}).get("status")
        if status == "rebuilt":
            summary["rebuilt"] += 1
            summary["rows"] += int(item.get("rows") or 0)
        elif status == "skipped":
            summary["skipped"] += 1
        elif status == "failed":
            summary["failed"] += 1
    return summary


# ── ④ 库名守卫：purge 之前必须确认动的不是生产库 ────────────────────────────

class PurgeRefused(RuntimeError):
    """`--purge` 前的库名守卫拒绝执行（生产库未放行 / 无法确认库名）。

    单独成一种异常，是为了让 CLI 能把它转成一行「错误：…」+ 退出码 2，
    而不是把栈打到用户脸上。
    """


def _current_db_name():
    """当前进程实际会连的库名；没有可用连接时返回 None。

    这里**必须惰性 import `backend.db`**：本模块要能在没有 pymongo / 没有
    Mongo 的机器上被 import 跑单测，模块顶层不能碰连接层。

    `get_db()` 抛出异常时**不吞**，由 :func:`_ensure_purge_allowed` 按
    「无法确认库名」处理（fail closed，宁可不删）—— 这正是 2026-11-05
    事故的教训：宁可拒绝，也不能在「以为连的是临时库」时删数据。
    """
    from backend.db import get_db

    db = get_db()
    if db is None:
        return None
    name = getattr(db, "name", None)
    if not isinstance(name, str):
        return None
    return name.strip() or None


def _ensure_purge_allowed(allow_prod=False, *, name_fn=None):
    """`--purge` 真正删除任何数据之前的守卫；拒绝时抛 :class:`PurgeRefused`。

    参数
    ----
    allow_prod : 对应 CLI 的 `--allow-prod`；只有确认「这次真的要在生产上删」
        才为真。
    name_fn : 测试注入点，默认 :func:`_current_db_name`。

    行为
    ----
    - 拿到生产库名且 ``allow_prod`` 不是 True → 抛 ``PurgeRefused``（不碰库）；
    - 拿到非生产库名 → 放行；
    - 拿不到库名（``get_db()`` 返回 None，常见于本机没有 Mongo）→ 记一行
      warning 后按非生产处理：没有连接时 `bar_store.purge` 本来也删不掉东西；
    - 取名本身抛异常 → 无法确定目标是谁，按失败处理（fail closed）。

    只在 ``run_rebuild`` 的 ``mode == "purge"`` 分支调用，所以 `--dry-run`
    与只读探测既不会触发它，也不会因为守卫去连库。
    """
    fn = name_fn if name_fn is not None else _current_db_name
    try:
        name = fn()
    except Exception as exc:                              # 取库名失败 = 目标不明
        raise PurgeRefused(
            f"无法确认当前库名（{exc}），拒绝执行 purge") from exc
    if not name:
        logger.warning(
            "拿不到当前库名（可能没有可用的 Mongo 连接），按非生产库处理；"
            "没有连接时 purge 不会删除任何数据")
        return None
    try:
        _safety.require_scratch_db(name, allow_prod=allow_prod)
    except RuntimeError as exc:
        raise PurgeRefused(
            f"{exc}；确认要在生产库上重建请显式加 --allow-prod") from exc
    return name


# ── ⑤ 编排 ──────────────────────────────────────────────────────────────────

def _base_result(code, action, status, *, before=None, reasons=(), start=None,
                 end=None):
    """统一的单只结果骨架，JSON 报告直接可读。"""
    return {
        "code": code,
        "action": action,
        "status": status,
        "start": _norm_day(start),
        "end": _norm_day(end),
        "reasons": list(reasons),
        "before": dict(before or {"first": None, "last": None, "n": 0,
                                  "src": None}),
        "after": None,
        "src": None,
        "rows": 0,
        "validation": None,
        "error": None,
    }


def _run_one(entry, *, instrument_type, purge, min_bars, fetch_fn=None,
             probe_fn=None):
    """处理一只标的；异常一律收进结果，绝不往外抛（否则会中断整批）。"""
    code = entry["code"]
    start, end = entry.get("start"), entry.get("end")
    before = {"first": entry.get("first"), "last": entry.get("last"),
              "n": entry.get("n"), "src": entry.get("src")}
    result = _base_result(code, entry["action"], "skipped", before=before,
                          reasons=entry.get("reasons") or (),
                          start=start, end=end)
    if entry["action"] == "skip_covered":
        return result

    # 走到这里就是 rebuild。purge 之前的关键信息已经在 result["before"] 里，
    # 调用方会把它写进 JSON 报告 —— 这就是「先备份」。
    fetch = fetch_fn if fetch_fn is not None else _fetch_window
    try:
        if purge:
            deleted = bar_store.purge(code)
            logger.info("已清空 %s 的旧序列：%s 根", code, deleted)
        frame = fetch(code, start, end, instrument_type)
    except Exception as exc:
        result["status"] = "failed"
        result["error"] = f"取数失败：{exc}"
        logger.error("%s 取数失败: %s", code, exc)
        return result

    try:
        if frame is None:
            # 取数函数内部已落库并返回 None：回读它写进去的那份来校验
            frame = bar_store.load_bars(code, start=start, end=end)
            if frame is None or getattr(frame, "empty", True):
                result["status"] = "failed"
                result["error"] = "取数后库里没有任何数据"
                return result
            validation, inception = validate_with_inception(
                frame, start, end, min_bars=min_bars, code=code,
                instrument_type=instrument_type, probe_fn=probe_fn)
            result["validation"] = validation
            if inception:
                result["inception"] = inception
                logger.info("%s 首日晚于请求起点，但两家源一致（%s），按上市日起算",
                            code, inception["effective"])
            if not validation["ok"]:
                if purge:
                    bar_store.purge(code)      # 不留半截序列
                    result["error"] = (
                        f"校验不通过（{'；'.join(validation['reasons'])}），"
                        "已清除本次抓取的数据")
                else:
                    result["error"] = (
                        f"校验不通过（{'；'.join(validation['reasons'])}）")
                result["status"] = "failed"
                return result
            src = bar_store.stored_src(code)
            written = int(validation.get("n") or 0)
        else:
            validation, inception = validate_with_inception(
                frame, start, end, min_bars=min_bars, code=code,
                instrument_type=instrument_type, probe_fn=probe_fn)
            result["validation"] = validation
            if inception:
                result["inception"] = inception
                logger.info("%s 首日晚于请求起点，但两家源一致（%s），按上市日起算",
                            code, inception["effective"])
            src = (getattr(frame, "attrs", {}) or {}).get("source")
            if not validation["ok"]:
                result["status"] = "failed"
                result["error"] = (
                    f"校验不通过（{'；'.join(validation['reasons'])}），未写入")
                return result
            if not src:
                result["status"] = "failed"
                result["error"] = (
                    "取到的数据没有来源标记，拒绝写入（复权口径不明）")
                return result
            if not purge:
                # 正常不会走到：probe 模式根本不会进 _run_one 的写入分支。
                result["status"] = "failed"
                result["error"] = "没有 --purge，不允许写入"
                return result
            saved = bar_store.save_bars(code, frame, src=src)
            written = int(saved or 0) or int(validation.get("n") or 0)

        result["status"] = "rebuilt"
        result["src"] = src
        result["rows"] = written

        first, last, count = bar_store.coverage(code)
        result["after"] = {"first": _norm_day(first), "last": _norm_day(last),
                           "n": int(count or 0), "src": src}
    except Exception as exc:
        result["status"] = "failed"
        result["error"] = f"写入/校验失败：{exc}"
        logger.error("%s 写入失败: %s", code, exc)
    return result


def run_rebuild(codes, start=DEFAULT_START, end=None, *,
                instrument_type=DEFAULT_INSTRUMENT_TYPE, purge=False,
                dry_run=False, workers=1, min_bars=None,
                coverage_fn=None, sources_fn=None, fetch_fn=None,
                probe_fn=None, inception_probe=True, allow_prod=False):
    """跑完整流程，返回可直接 json.dump 的报告。

    ``mode`` 有三个值：

    - ``"dry_run"``：只读计划，不删、不写、不联网；
    - ``"probe"``：没给 `purge`，只探测（能出计划、能报覆盖率，不动库）；
    - ``"purge"``：真正重建。

    `dry_run` 优先于 `purge`：两个都给（CLI 允许这么写）时按 dry_run 处理。

    执行顺序是「参数校验 → 读计划 → 库名守卫 → purge/取数」：只有
    ``mode == "purge"`` 才过守卫，``dry_run`` / ``probe`` 不会触发它、也不会
    为它连库。当前库是生产库而 ``allow_prod`` 不是 True 时，在任何删除动作
    之前抛 :class:`PurgeRefused`，CLI 把它转成「错误：…」+ 退出码 2。
    """
    valid, invalid = backfill_stock_bars._normalize_codes(codes or [])
    end_day = _norm_day(end) or date.today().strftime(_DATE_FMT)
    start_day = _norm_day(start)
    if start_day is None:
        raise ValueError(f"start 不是合法日期: {start!r}")
    if start_day > end_day:
        raise ValueError(f"start {start_day} 晚于 end {end_day}")
    if int(workers or 1) < 1:
        raise ValueError("workers 必须 >= 1")

    if dry_run:
        mode = "dry_run"
    elif purge:
        mode = "purge"
    else:
        mode = "probe"

    floor = DEFAULT_MIN_BARS if min_bars is None else int(min_bars)
    report = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "mode": mode,
        "start": start_day,
        "end": end_day,
        "instrument_type": instrument_type,
        "purge": bool(purge) and not dry_run,
        "dry_run": bool(dry_run),
        "allow_prod": bool(allow_prod),
        "min_bars": floor,
        "codes": list(valid),
        "invalid_codes": list(invalid),
        "results": [],
        "summary": summarize([]),
    }

    plan = plan_rebuild(valid, start_day, end_day, coverage_fn=coverage_fn,
                        min_bars=floor, sources_fn=sources_fn)

    # 守卫：删任何东西之前先确认目标不是生产库。放在计划之后、purge 之前 ——
    # 计划只读 coverage，不删数据；dry_run / probe 根本不会走到这里。
    if mode == "purge":
        _ensure_purge_allowed(allow_prod)

    if mode != "purge":
        for entry in plan:
            status = ("skipped" if entry["action"] == "skip_covered"
                      else "planned")
            report["results"].append(
                _base_result(entry["code"], entry["action"], status,
                             before={"first": entry["first"],
                                     "last": entry["last"],
                                     "n": entry["n"], "src": entry["src"]},
                             reasons=entry["reasons"],
                             start=start_day, end=end_day))
    else:
        run_kwargs = {"instrument_type": instrument_type, "purge": True,
                      "min_bars": floor,
                      "probe_fn": (probe_fn if probe_fn is not None
                                   else (probe_inception if inception_probe
                                         else None))}
        if fetch_fn is not None:
            run_kwargs["fetch_fn"] = fetch_fn
        if int(workers or 1) > 1:
            with ThreadPoolExecutor(max_workers=int(workers)) as pool:
                report["results"] = list(pool.map(
                    lambda entry: _run_one(entry, **run_kwargs), plan))
        else:
            report["results"] = [_run_one(entry, **run_kwargs)
                                 for entry in plan]

    report["summary"] = summarize(report["results"])
    return report


# ── ⑥ CLI ───────────────────────────────────────────────────────────────────

def _print_report(report, stream=None):
    """把报告打成人读得懂的样子（完整结构走 --json）。"""
    # 默认值不能写成 stream=sys.stdout：那样会绕过 redirect_stdout（测试要抓）
    if stream is None:
        stream = sys.stdout
    mode = report.get("mode")
    title = {
        "dry_run": "dry-run（只打印计划，不删不写不联网）",
        "probe": "只读探测（没有 --purge，不动库）",
        "purge": "单源重建",
    }.get(mode, mode)
    print(f"=== {title} ===", file=stream)
    print(f"区间: {report.get('start')} → {report.get('end')}  "
          f"类型: {report.get('instrument_type')}  "
          f"min_bars: {report.get('min_bars')}", file=stream)

    for item in report.get("results") or ():
        before = item.get("before") or {}
        print(f"  {str(item.get('code')):<10} {str(item.get('status')):<8} "
              f"n={before.get('n', 0):<6} "
              f"src={before.get('src') or '-':<10} "
              f"{item.get('first') or '-'} → {item.get('last') or '-'}",
              file=stream)
        if item.get("status") == "rebuilt" and item.get("after"):
            after = item["after"]
            print(f"            重建后: n={after.get('n')} "
                  f"{after.get('first')} → {after.get('last')}", file=stream)
        for reason in item.get("reasons") or ():
            print(f"            原因: {reason}", file=stream)
        if item.get("error"):
            print(f"            失败: {item['error']}", file=stream)

    summary = report.get("summary") or {}
    print(f"--- 重建 {summary.get('rebuilt', 0)} / 跳过 "
          f"{summary.get('skipped', 0)} / 失败 {summary.get('failed', 0)} / "
          f"写入 {summary.get('rows', 0)} 根 ---", file=stream)
    if report.get("invalid_codes"):
        print(f"忽略的非法代码: {', '.join(report['invalid_codes'])}",
              file=stream)
    if mode == "probe":
        planned = sum(1 for item in report.get("results") or ()
                      if item.get("status") == "planned")
        print(f"待重建 {planned} 只。加 --purge 才会真正删除并重写。",
              file=stream)


def _dump_json(report, path):
    """写 UTF-8 无 BOM 的 JSON 报告；父目录不存在就建。"""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2, default=str)
        fh.write("\n")


def _date_arg(value):
    """argparse 的日期校验：严格 `YYYY-MM-DD`，不合法就退 2。"""
    try:
        datetime.strptime(str(value), _DATE_FMT)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(
            f"不是合法日期: {value!r}（要 YYYY-MM-DD）") from None
    return value


def _build_parser():
    parser = argparse.ArgumentParser(
        prog="rebuild_bars_single_source",
        description="按单一来源整段重建 daily_bars 里某只标的的历史。",
        epilog="不带 --purge 时只做只读探测；--dry-run 不删不写也不联网。",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--codes", "-c",
                       help="逗号或空格分隔的代码，例：159901,510300")
    group.add_argument("--from-file", "-f", metavar="PATH",
                       help="逐行一个代码的文本文件（# 开头为注释）")
    parser.add_argument("--start", default=DEFAULT_START, type=_date_arg,
                        help=f"重建起点，默认 {DEFAULT_START}")
    parser.add_argument("--end", default=None, type=_date_arg,
                        help="重建终点，默认今天")
    parser.add_argument("--instrument-type", default=DEFAULT_INSTRUMENT_TYPE,
                        help=f"标的类型，默认 {DEFAULT_INSTRUMENT_TYPE}")
    parser.add_argument("--dry-run", action="store_true",
                        help="只打印计划：不删、不写、不联网（优先于 --purge）")
    parser.add_argument("--purge", action="store_true",
                        help="允许删除该标的的现有序列（必须显式给出）")
    parser.add_argument("--allow-prod", action="store_true",
                        help=("允许对生产库执行 purge 重建；不加则生产库直接报错"
                              "（默认生产库名 quant_trader，可用 "
                              "QT_PRODUCTION_DB_NAMES 覆盖）"))
    parser.add_argument("--workers", type=int, default=1,
                        help="并发线程数，默认 1（顺序执行）")
    parser.add_argument("--json", metavar="PATH", default=None,
                        help="把完整报告（含重建前的备份信息）写到这个路径")
    parser.add_argument("--min-bars", type=int, default=DEFAULT_MIN_BARS,
                        help=f"最少根数，默认 {DEFAULT_MIN_BARS}")
    parser.add_argument("--no-inception-probe", action="store_true",
                        help=("首日晚于请求起点时不再用两家源核对上市日，"
                              "直接判失败（默认会核对）"))
    return parser


def main(argv=None):
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.workers < 1:
        parser.error("--workers 必须 >= 1")
    if args.min_bars < 1:
        parser.error("--min-bars 必须 >= 1")

    if args.from_file:
        if not os.path.exists(args.from_file):
            parser.error(f"--from-file 不存在: {args.from_file}")
        # 一行里写了多个代码也认（"_read_codes_file" 只负责按行读）
        codes = [c for line in backfill_stock_bars._read_codes_file(args.from_file)
                 for c in re.split(r"[,;\s]+", line) if c]
    else:
        codes = [c for c in re.split(r"[,;\s]+", args.codes or "") if c]
    if not any(str(c).strip() for c in codes):
        parser.error("没有给任何代码")

    valid, invalid = backfill_stock_bars._normalize_codes(codes)
    if not valid:
        parser.error(f"没有合法代码: {', '.join(invalid) or '（空）'}")

    try:
        report = run_rebuild(
            valid,
            start=args.start,
            end=args.end,
            instrument_type=args.instrument_type,
            purge=args.purge,
            dry_run=args.dry_run,
            workers=args.workers,
            min_bars=args.min_bars,
            inception_probe=not args.no_inception_probe,
            allow_prod=args.allow_prod,
        )
    except PurgeRefused as exc:
        # 守卫拒绝：一行人话 + 退出码 2，不删任何东西，也不打栈
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        parser.error(str(exc))          # 退出码 2：参数层面的问题
    except Exception as exc:            # pragma: no cover - 库/网络整体不可用
        logger.error("重建整体失败: %s", exc)
        return 1

    _print_report(report)
    if args.json:
        try:
            _dump_json(report, args.json)
        except OSError as exc:
            logger.error("写 JSON 报告失败: %s", exc)
            return 1
        print(f"报告已写入 {args.json}")

    return 1 if report["summary"]["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
