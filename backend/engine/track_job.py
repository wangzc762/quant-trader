"""推荐留痕定时任务的内核：算窗口 → 取文档 → 展开成行 → 追加 / 重建。

为什么单独一个模块
==================
调度器只该关心「几点跑、跑哪个入口」，不该关心 Mongo 怎么读、K 线怎么摊平、
台账写在哪。把这条链路收进一个只依赖标准库的模块（真实取数全是惰性 import），
换来两件事：单测可以完全离线（依赖都是参数，默认值才是真实现），以及每日追加
与周六重建共用同一段取数口径 —— 口径只有一份，才谈得上「同一本台账」。

为什么是早上 07:50
==================
口径是「文档日收盘价入场」，所以 D 日文档要等 D+1 早上的日线到齐才算得出来
（盘后 warmup + 跨源兜底会跑到夜里）。07:50 跑追加、回填最近 5 个自然日，
刚好把「昨天那份当时还取不到收盘价」的文档补成有价的行；再早 K 线没到，
再晚就和 08:52 当天的筛选、09:30 开盘抢连接和 CPU。当天文档（08:52 才写）
本来就不在窗口里 —— 它的行明天早上才该出现，这是设计而不是遗漏。

时区上还有一处必须钉死：07:50 +08:00 是 UTC 前一天 23:50，容器里 TZ 多为
UTC，所以「今天」一律取北京时间（见 :func:`_beijing_today`），不能用
``date.today()``，否则凌晨那半天的窗口会整体错一天。

为什么重建必须按主键覆盖
========================
留痕行天生分两次成型：文档日当天写进去时 1 / 5 / 20 日收益还没走完，那一行的
``ret_pct`` 是 ``None``（口径见 ``recommendation_track.track_rows``：没到期不拿
0 顶）。``append_track`` 是 append-only 且按主键 ``(day, code, horizon)`` 去重，
**主键在就跳过** —— 于是那些 ``None`` 用 append 永远升不了级，汇总里最近一个
多月的样本会一直停在「未到期」。``merge_track`` 允许覆盖、并且拒绝用新的
``None`` 冲掉已经测出的数，才补得回这段时间。这就是周六那条 rebuild 存在的
唯一理由。

四层 API
========
* :func:`window_days` —— 纯日期：``(start, end)`` 闭区间（含今天）。
* :func:`collect_rows` —— 取文档 + 展开，返回计数与逐日明细；取数异常**不抛**。
* :func:`run_append` —— 每日 07:50：``append_track`` 追加，幂等可重跑。
* :func:`run_rebuild` —— 每周六：``merge_track`` 整份重写，按主键覆盖。

注入约定（决定测试能不能离线）
==============================
``load_documents`` / ``series_for`` / ``track_rows`` / ``append_track`` /
``merge_track`` 全部「传了就用传的，没传才 import 真实现」。基准多一条：
**三个取数依赖一个都没注入**时才真去 ``bar_store.load_bars("IDX000300")``；
只要注入了一个，就认为这是离线 / 半离线调用，基准留空（``excess_pct`` 全
``None``），需要用基准请显式传 ``bench_series``。否则单测为了一个基准列就会
意外连上 Mongo。

错误策略（非 critical 的旁路任务）
==================================
* 参数错误（``days <= 0``）**照抛**：配置写错要在注册时就被看见。
* 取数 / 展开失败 → ``{"error": "<类型>: <信息>", "docs": 0, "rows": 0, ...}``，
  一行都不写；基准读不到只降级成超额列留空，台账照写。
* 落盘失败 → 结果里带 ``error`` 且 ``written=0``：不假装成功，也不抛栈
  （调用方看 ``error`` 就知道这次没写成）。
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta, timezone

logger = logging.getLogger(__name__)

#: 每日追加的回填窗口（自然日，含当天）：昨天那份 + 周末两天空档。
APPEND_DAYS = 5

#: 周六重建的回填窗口（自然日）。
#:
#: 90 天不够：60 个**交易日**的收益要等 60 个交易日才到期（≈85 个自然日），
#: 窗口只取 90 天时，窗口最早那天的 60 日样本刚好卡在边界上（2026-11-18 实测
#: `--days 90` 的 60 日 n=0）。180 天能给 60 日留出一个月的到期余量，而
#: `merge_track` 是「按主键覆盖 + 保留窗口外的旧行」，跑大窗口不会冲掉历史。
REBUILD_DAYS = 180

#: 北京时间固定偏移（项目内不用 tzdata：容器里不保证有）。
SHANGHAI = timezone(timedelta(hours=8))

#: ``collect_rows`` 的固定返回键（顺序即字典键序）；出错时多一个 ``error``。
RESULT_KEYS = ("start", "end", "docs", "rows", "per_doc")

#: ``run_rebuild`` 从 ``merge_track`` 平铺进结果的计数字典键。
MERGE_KEYS = ("added", "updated", "kept", "dropped", "total")

#: ``run_append`` 结果里的模式标记。
MODE_APPEND = "append"

#: ``run_rebuild`` 结果里的模式标记。
MODE_REBUILD = "rebuild"


# ── 惰性依赖：真实现都在这里，模块顶层的 import 只有标准库 ──────────────────

def _script():
    """惰性导入留痕 CLI 模块（取数闭包 / 文档读取 / 默认路径的唯一来源）。

    顶层不 import：``backend.scripts.recommendation_track`` 会连带拉起
    ``bar_store``，而本模块的单测只注入假函数 —— 不该为了让模块「能 import」
    就付这笔账。默认路径 ``DEFAULT_APPEND`` 与基准代码 ``DEFAULT_BENCH`` 也
    从它取，不在这里抄第二份字符串。
    """
    from backend.scripts import recommendation_track as script

    return script


def _engine():
    """惰性导入留痕引擎（``track_rows`` / ``append_track`` / ``merge_track``）。"""
    from backend.engine import recommendation_track as engine

    return engine


def _beijing_today() -> date:
    """北京时间「今天」。

    固定 ``+08:00`` 而不是 ``date.today()``：容器里 TZ 多半是 UTC，而本任务
    07:50 +08:00 正好是 UTC 前一天 23:50 —— 用本地日期会把窗口整体错一天。
    """
    return datetime.now(SHANGHAI).date()


# ── 纯函数：窗口 ───────────────────────────────────────────────────────────

def _as_day(value) -> date:
    """``date`` / ``datetime`` → ``date``；其它类型 ``ValueError``（不猜格式）。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raise ValueError(f"today 必须是 date 或 datetime，收到 {value!r}")


def window_days(days: int = APPEND_DAYS, *, today: date | None = None) -> tuple[str, str]:
    """回填窗口 ``(start, end)``：``end = today``、``start = today - (days-1)``。

    ``days`` 是**含今天在内**的自然日数（``5`` = 今天和之前 4 天），与
    ``recommendation_track --days`` 同口径。两端都是 ``YYYY-MM-DD`` 字符串，
    可以直接喂给 ``load_documents`` 的 ``date`` 区间查询。

    Args:
        days: 正整数。``<= 0`` / 布尔 / 非整数一律 ``ValueError`` —— 窗口算错
            会把整批留痕落到别的日子上，这种错必须当场炸，不能悄悄跑成空窗口。
        today: 窗口右端（含）；``None`` 表示北京时间当天。显式传入让补跑历史
            窗口变成纯参数问题，也让单测可复现。

    Returns:
        ``("2026-11-14", "2026-11-18")`` 形状的二元组。

    Raises:
        ValueError: ``days`` 不是正整数，或 ``today`` 不是 ``date`` / ``datetime``。
    """
    if isinstance(days, bool) or not isinstance(days, int) or days <= 0:
        raise ValueError(f"days 必须是正整数，收到 {days!r}")
    end = _as_day(_beijing_today() if today is None else today)
    start = end - timedelta(days=days - 1)
    return start.isoformat(), end.isoformat()


# ── 取数 + 展开：异常一律降级成 error 字段 ─────────────────────────────────

def collect_rows(*, days: int = APPEND_DAYS, today: date | None = None,
                 load_documents: Callable | None = None,
                 series_for: Callable | None = None,
                 bench_series=None,
                 track_rows: Callable | None = None) -> dict:
    """取最近 ``days`` 个自然日的文档并展开成留痕行（取数异常**不抛**）。

    这是每日追加与周六重建共用的上游：只把文档变成行，不决定落盘方式。
    ``run_append`` / ``run_rebuild`` 与它共用同一个内部内核 :func:`_collect`，
    所以三者拿到的 ``start`` / ``end`` / ``per_doc`` 逐字一致。

    Args:
        days: 回填窗口（自然日，含今天），见 :func:`window_days`。
        today: 窗口右端；``None`` = 北京时间当天。
        load_documents: ``load_documents(start=, end=) -> list``；默认
            ``recommendation_review.load_documents``（只读 Mongo）。
        series_for: ``code -> (dates, closes) | None``；默认
            ``recommendation_track.build_series_for()``（带缓存）。
        bench_series: 基准 ``(dates, closes)``；``None`` 时只有「三个取数依赖
            都没注入」才会去读 ``IDX000300``，否则留空 —— 见模块 docstring。
        track_rows: ``track_rows(doc, *, series_for=, bench_series=)``；默认
            ``backend.engine.recommendation_track.track_rows``。

    Returns:
        ``{"start", "end", "docs", "rows", "per_doc"}``：``docs`` 是文档份数、
        ``rows`` 是行数（**不是**行的列表）、``per_doc`` 透传
        ``track_documents`` 的第二个返回值（逐日明细）。

        取数失败时多一个 ``"error": "<异常类型>: <异常信息>"``，计数全 0；
        **文档为空不是错误** —— 照常返回 zeros（周一的 5 天窗口里只有周末，
        空窗口本来就是正常结果）。
    """
    return _public_meta(_collect(days=days, today=today,
                                 load_documents=load_documents,
                                 series_for=series_for,
                                 bench_series=bench_series,
                                 track_rows=track_rows))


def _collect(*, days: int, today: date | None = None,
             load_documents: Callable | None = None,
             series_for: Callable | None = None,
             bench_series=None,
             track_rows: Callable | None = None) -> dict:
    """取数 + 展开的内部内核：对外五个键 + 私有 ``_rows`` + 可选 ``error``。

    ``_rows`` 是落盘要用的整批行（``collect_rows`` 会投影掉它，对外只给行数）；
    ``run_append`` / ``run_rebuild`` 直接消费它，避免为了拿行再把展开跑第二遍。

    窗口参数在 ``try`` **之外**算：``days`` 写错是配置错误，要立刻抛出来，
    不被「取数异常一律吞」这条规则连坐。
    """
    start, end = window_days(days, today=today)
    # 任一依赖被注入 = 离线 / 半离线调用：基准不再连库（见模块 docstring）。
    injected = any(dep is not None
                   for dep in (load_documents, series_for, track_rows))
    try:
        script = _script()
        loader = (load_documents if load_documents is not None
                  else _default_loader(script))
        docs = _doc_list(loader(start=start, end=end))
        if not docs:
            return _meta(start=start, end=end, docs=0, rows=0, per_doc=[],
                         row_items=[])
        expand = track_rows if track_rows is not None else _engine().track_rows
        fetch = series_for if series_for is not None else script.build_series_for()
        bench = bench_series
        if bench is None and not injected:
            bench = _bench_series(script)
        rows, per_doc = script.track_documents(docs, track_rows=expand,
                                               series_for=fetch,
                                               bench_series=bench)
        return _meta(start=start, end=end, docs=len(docs), rows=len(rows),
                     per_doc=per_doc, row_items=list(rows))
    except Exception as exc:            # noqa: BLE001 - 旁路任务：失败只降级成 error
        logger.warning("推荐留痕取数失败（%s ~ %s）：%s", start, end, exc)
        return _meta(start=start, end=end, docs=0, rows=0, per_doc=[],
                     row_items=[], error=_error_text(exc))


def _default_loader(script) -> Callable:
    """真实文档读取器：只读 Mongo ``screening_results``（连库在调用时才发生）。"""

    def load(start: str, end: str):
        return script.load_documents(start=start, end=end)

    return load


def _bench_series(script) -> tuple[list, list] | None:
    """真实基准序列（``IDX000300``，同时充当交易日历）；读不到返回 ``None``。

    基准只影响超额列：读失败时 ``excess_pct`` 留空、台账照写，下次重建会补。
    这属于「非 critical 旁路任务」的一部分，不抛。
    """
    code = getattr(script, "DEFAULT_BENCH", "IDX000300")
    try:
        from backend.engine import bar_store

        return script.to_series(bar_store.load_bars(code))
    except Exception as exc:            # noqa: BLE001 - 基准缺失只降级
        logger.warning("读取基准 %s 失败，本轮超额列留空：%s", code, exc)
        return None


# ── 落盘：每日追加 / 周六重建 ──────────────────────────────────────────────

def run_append(*, days: int = APPEND_DAYS, today: date | None = None,
               path=None, append_track: Callable | None = None,
               **collect_kw) -> dict:
    """每交易日 07:50 的入口：取行 → ``append_track`` 追加 → 返回统计。

    Args:
        days / today: 窗口，见 :func:`window_days`。
        path: 台账路径；``None`` / 空串回落到 ``DEFAULT_APPEND``
            （``recommendation_track.DEFAULT_APPEND``）。
        append_track: ``append_track(path, rows) -> int``；默认引擎实现
            （按主键去重、幂等：重跑返回 0）。
        **collect_kw: 原样透传给 :func:`collect_rows`
            （``load_documents`` / ``series_for`` / ``bench_series`` /
            ``track_rows``），单测靠它把整条链路换成假函数。

    Returns:
        ``{**collect_meta, "written": N, "mode": "append"}``。``written`` 是
        ``append_track`` 报告的**实际新增**行数（去重后可能小于 ``rows``）。

        取数出错时**不落盘**：结果里带 ``error``、``written=0``。落盘本身失败
        同样降级成 ``error`` + ``written=0``（不抛栈、也不假装成功）。
    """
    data = _collect(days=days, today=today, **collect_kw)
    rows = data.get("_rows") or []
    result = {**_public_meta(data), "written": 0, "mode": MODE_APPEND}
    if "error" in result:
        # 半截台账比没有更糟：取数都没成，一行都不要写。
        return result
    target = _target_path(path, _script().DEFAULT_APPEND)
    try:
        writer = append_track if append_track is not None else _engine().append_track
        result["written"] = _count(writer(target, rows))
    except Exception as exc:            # noqa: BLE001 - 落盘失败：报出来，不抛栈
        logger.warning("追加留痕台账 %s 失败：%s", target, exc)
        result["error"] = _error_text(exc)
    return result


def run_rebuild(*, days: int = REBUILD_DAYS, today: date | None = None,
                path=None, merge_track: Callable | None = None,
                **collect_kw) -> dict:
    """每周六的入口：取行 → ``merge_track`` 整份重写 → 返回计数。

    与 :func:`run_append` 只差最后一步：``merge_track`` 按主键 ``(day, code,
    horizon)`` 覆盖，能把年初写下的 ``ret_pct=None`` 补成量出来的收益；它同时
    拒绝用新的 ``None`` 冲掉已测出的数（规则见引擎 ``merge_track``）。

    Args:
        days / today: 窗口，默认 90 个自然日（够 60 日收益到期）。
        path: 台账路径；``None`` / 空串回落到 ``DEFAULT_APPEND``。
        merge_track: ``merge_track(path, rows) -> dict``；默认引擎实现。
        **collect_kw: 透传给 :func:`collect_rows`。

    Returns:
        ``{**collect_meta, "added", "updated", "kept", "dropped", "total",
        "mode": "rebuild"}`` —— ``merge_track`` 的计数字典平铺进结果，五个键
        恒在（缺失 / 坏值按 0）。取数或重建失败时计数全 0 并带 ``error``。
    """
    data = _collect(days=days, today=today, **collect_kw)
    rows = data.get("_rows") or []
    result = {**_public_meta(data),
              **{key: 0 for key in MERGE_KEYS},
              "mode": MODE_REBUILD}
    if "error" in result:
        return result
    target = _target_path(path, _script().DEFAULT_APPEND)
    try:
        merger = merge_track if merge_track is not None else _engine().merge_track
        stats = merger(target, rows)
    except Exception as exc:            # noqa: BLE001 - 口径同上：失败只降级
        logger.warning("重建留痕台账 %s 失败：%s", target, exc)
        result["error"] = _error_text(exc)
        return result
    counts = stats if isinstance(stats, Mapping) else {}
    for key in MERGE_KEYS:
        result[key] = _count(counts.get(key))
    return result


# ── 内部小工具：形状归一，坏输入一律降级 ───────────────────────────────────

def _meta(*, start, end, docs, rows, per_doc, row_items, error=None) -> dict:
    """内部结果：对外五个键（+ 可选 ``error``），``_rows`` 永远留在最后。"""
    data = {"start": start, "end": end, "docs": docs, "rows": rows,
            "per_doc": per_doc}
    if error is not None:
        data["error"] = error
    data["_rows"] = row_items
    return data


def _public_meta(data: Mapping) -> dict:
    """投影成对外形状：只留 :data:`RESULT_KEYS`，保留 ``error``，丢掉私有键。"""
    meta = {key: data[key] for key in RESULT_KEYS if key in data}
    if "error" in data:
        meta["error"] = data["error"]
    return meta


def _doc_list(raw) -> list:
    """``load_documents`` 的返回值收敛成列表：``None`` / 非列表一律当空。

    不 ``list()`` 任意可迭代：游标被迭代一次就耗尽，而且「拿到一个形状奇怪的
    东西」更可能是取数出错的信号，不该被 ``__iter__`` 洗成看起来正常的空窗口。
    """
    return list(raw) if isinstance(raw, (list, tuple)) else []


def _count(value) -> int:
    """落盘统计归一成非负 ``int``；布尔 / 坏值 / 负数按 0（统计不该抛）。"""
    if isinstance(value, bool) or value is None:
        return 0
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return number if number > 0 else 0


def _error_text(exc: BaseException) -> str:
    """异常 → ``"<类型>: <信息>"``；信息为空时只留类型（不留孤零零的冒号）。"""
    message = str(exc).strip()
    name = type(exc).__name__
    return f"{name}: {message}" if message else name


def _target_path(path, default: str):
    """落盘路径：``None`` / 空串 / 空白串回落到默认台账，其余原样交给引擎。

    传 ``Path`` 之类也认（``os.fspath`` 能转就转），不在这里替引擎做类型检查。
    """
    if path is None:
        return default
    try:
        text = os.fspath(path)
    except TypeError:
        return default
    if isinstance(text, bytes):
        return default
    return path if text.strip() else default
