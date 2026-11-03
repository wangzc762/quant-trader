"""token_usage 只读报表：谁在花 token、深度分析到底有没有被记录。

背景（为什么另写报表，而不是直接调 ``llm_usage.summarize``）
---------------------------------------------------------
``backend/engine/llm_usage.py:364`` 的 ``summarize(days=7)`` 自己查库、按
``model + scene`` 只给出**均值**延迟与 token 求和，回答不了本报表要回答的三件事：

1. 延迟长尾：均值被少数慢调用摊平，p90 才看得出「一次调用有多大概率很慢」；
2. 提示词花在哪一段：``summarize`` 完全不读 ``prompt_sections``；
3. 深度分析（scene=``deep_signal``）有没有记录、占多少 token。这是本脚本存在的
   直接原因 —— ``token_usage`` 曾经长期 0 行（见 ``llm_usage`` 模块 docstring），
   「深度分析跑没跑、成本多少」一直只能靠猜。

``summarize`` 的签名是 ``summarize(days: int = 7)``（**不是** ``summarize(docs, days)``）。
它既不收外部文档，也不给 p50/p90 与分段占比，所以这里不复用它，只复用集合名、
段落键、空分组名这几个常量；聚合全部在 Python 侧对原始文档重算，纯函数与 IO 分离，
单测不需要 Mongo。

口径（字段名以 ``record()`` 实际写入的为准）
-------------------------------------------
- 文档字段是 ``prompt_chars`` / ``completion_chars`` / ``prompt_tokens`` /
  ``completion_tokens`` / ``total_tokens``，**没有** ``output_chars`` /
  ``output_tokens``。报表输出里叫 ``avg_output_chars`` / ``output_tokens`` 只是为了
  贴近「输入 / 输出」的说法；读取时两个名字都认，``completion_*`` 优先。
- 时间窗只看下界 ``created_at >= now - days``（与 ``summarize`` 的 ``$match`` 同口径）：
  不设上界，避免本机时钟略慢时把刚写进来的记录挡在窗口外。时间戳解析不出来的文档
  **不计入**窗口 —— 宁可少算，也不把脏时间戳当成「最近」。
- ``prompt_sections`` 只有快路径（``fast_quick`` / ``fast_second``）才写；
  ``deep_signal`` 刻意不传（``backend/engine/analyst.py:198-200``：深度分析的 prompt
  由 TradingAgents 内部再拼，拆不出可靠分段）。所以 ``deep_signal`` 行的「主要分段」
  恒为 ``—`` —— 这是数据本身的形状，不是报表缺列。
- ``deep_signal`` 的 ``prompt_chars`` 是 ``len(trader_report)``
  （``backend/engine/analyst.py:201``），只覆盖「喂给 SignalProcessor 的报告」，
  多智能体内部消耗不在其中；报表里给的占比是**下限**，输出会显式标注。
- 失败 = ``ok is False`` **或** ``error`` 非空：``record()`` 失败时会同时给
  ``ok=False`` 和 ``error``，但历史 / 外部文档可能只有其中一个。
- 分位用线性插值（inclusive 口径，位置 = (n-1)×q），与
  ``backend/scripts/score_distribution.py`` 的 ``_quantile`` 同口径：n=1 返回该值，
  n=0 返回 ``None``（不是 0 —— 「没有延迟样本」和「延迟 0 ms」必须能区分）。
- 分段占比 = **逐条** ``该段字符 / prompt_chars`` 的算术平均，不是「总和相除」：
  每条调用的权重相同，才回答得了「一次典型调用里这一段占多少」。

跑法
----
    python -X utf8 -m backend.scripts.llm_usage_report
    python -X utf8 -m backend.scripts.llm_usage_report --days 30 --scene deep_signal
    python -X utf8 -m backend.scripts.llm_usage_report --days 7 --json usage.json
    python -X utf8 -m backend.scripts.llm_usage_report --quiet

退出码：0 成功（空库也算成功 —— 「这段时间一次都没调用」本身就是结论）；
2 参数错误 / 连不上 Mongo / 读库失败 / 写不了 ``--json``。失败时 stderr 只留
一行中文，stdout 不输出半截报表（半截报表最容易被误读成「窗口内没有调用」）。
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import sys
import unicodedata
from datetime import datetime, timedelta, timezone

# 只复用常量，不 import summarize：本报表要的是原始文档 + p50/p90 + 分段。
from backend.engine.llm_usage import (
    COLL,
    PROMPT_SECTION_KEYS,
    SHANGHAI,
    UNKNOWN_GROUP,
)

logger = logging.getLogger(__name__)

DEFAULT_DAYS = 7
MIN_DAYS = 1
MAX_DAYS = 365
DEEP_SCENE = "deep_signal"
# 深度分析没被记录时最需要看到的一句话：它同时排除了「跑了没写」和「压根没跑」。
DEEP_MISSING_NOTE = (
    "注意：窗口内没有 deep_signal 记录（深度分析可能未运行，或写库失败）"
)
# 只取统计要用的字段：多余字段（extra / _id）不拉，减少网络与内存。
_PROJECTION = {key: 1 for key in (
    "model", "scene", "latency_ms", "prompt_chars", "completion_chars",
    "prompt_tokens", "completion_tokens", "total_tokens", "ok", "error",
    "created_at", "prompt_sections",
)}
_PROJECTION["_id"] = 0


# ── 纯函数：字段归一化 ──────────────────────────────────────────────────────

def _as_int(value) -> int:
    """尽力转 int，坏值（含非数字字符串、None、dict）按 0 处理。"""
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _as_num(value) -> float | None:
    """把延迟之类转成有限 float；坏值 / NaN / inf 返回 None。

    布尔值不算数字：``True`` 当 1 ms 会把统计悄悄带偏。
    """
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _text(value) -> str:
    """尽力转字符串；None 返回空串（与 ``llm_usage._as_text`` 同口径）。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, datetime):
        return value.isoformat(timespec="milliseconds")
    return str(value)


def _field(doc: dict, *names):
    """按顺序取第一个非 None 的字段值。

    兼容早期 / 外部写入方的命名：``completion_chars`` 与 ``output_chars``
    指的是同一个量，``record()`` 写的是前者。
    """
    for name in names:
        value = doc.get(name)
        if value is not None:
            return value
    return None


def _parse_ts(value) -> datetime | None:
    """把 ``created_at`` 解析成带时区的 UTC datetime；坏值返回 None。

    支持三种真实形态：

    - ISO 字符串（``"...+00:00"`` / ``"...Z"`` / 无时区 / 空格分隔）；
    - BSON ``datetime``（历史数据或别的写入方），aware 的换算到 UTC；
    - 缺时区的 datetime / 字符串一律按 **UTC** 处理（与
      ``llm_usage._day_key`` 的口径一致）。

    解析失败返回 ``None`` 而不是抛异常：报表要能扛住脏时间戳，由调用方决定
    「跳过这条」。时区统一到 UTC 是为了让字符串 / datetime 两种文档能一起比较。
    """
    if isinstance(value, datetime):
        ts = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text[-1] in ("Z", "z"):
            text = text[:-1] + "+00:00"
        try:
            ts = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


def _now(now=None) -> datetime:
    """窗口右端点（UTC aware）。给了 ``now`` 就用它，解析不出来退回当前时间。"""
    ts = _parse_ts(now) if now is not None else None
    return ts or datetime.now(timezone.utc)


def _clamp_days(days) -> int:
    """把 ``--days`` 夹到 1–365；非法值退回默认 7 天。"""
    try:
        value = int(days)
    except (TypeError, ValueError):
        return DEFAULT_DAYS
    return max(MIN_DAYS, min(MAX_DAYS, value))


def _scene_name(doc: dict) -> str:
    """分组用的 scene 名；缺失 / 空串归到 ``"(unknown)"``（与 summarize 一致）。"""
    name = _text(doc.get("scene"))
    return name if name else UNKNOWN_GROUP


def _is_failure(doc: dict) -> bool:
    """失败 = 显式 ``ok is False`` **或** ``error`` 非空。"""
    if doc.get("ok") is False:
        return True
    return bool(_text(doc.get("error")).strip())


def _sections_of(doc: dict) -> dict:
    """归一化 ``prompt_sections``：固定六键、非负 int；缺失 / 空 dict 返回 ``{}``。"""
    value = doc.get("prompt_sections")
    if not isinstance(value, dict) or not value:
        return {}
    return {key: max(0, _as_int(value.get(key)))
            for key in PROMPT_SECTION_KEYS}


def _percentile(values, quantile: float) -> float | None:
    """线性插值分位（inclusive，位置 = (n-1)×q）；空样本返回 ``None``。

    与 numpy.percentile / Excel PERCENTILE.INC 同口径。自己实现只为让
    n<2 退化干净：``statistics.quantiles`` 在 n<2 时直接抛 StatisticsError。
    """
    data = sorted(value for value in values if value is not None)
    if not data:
        return None
    if len(data) == 1:
        return float(data[0])
    position = (len(data) - 1) * quantile
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return float(data[low])
    return data[low] + (data[high] - data[low]) * (position - low)


def _mean(values) -> float | None:
    """算术平均；空样本返回 ``None``（不返回 0，见模块 docstring 的口径）。"""
    data = [value for value in values if value is not None]
    return sum(data) / len(data) if data else None


def _round1(value) -> float | None:
    """保留 1 位小数；``None`` 原样返回，便于报表打 ``—``。"""
    return None if value is None else round(float(value), 1)


# ── IO：读窗口内的文档 ──────────────────────────────────────────────────────

def _since_query(since: datetime) -> dict:
    """窗口下界的查询条件：字符串与 datetime 两种 ``created_at`` 都要命中。

    ``record()`` 写的是 UTC ISO 字符串（毫秒精度），所以字符串边界用同样格式 ——
    字面量格式一致时字典序等于时间序。历史文档可能是 BSON datetime，只比较字符串
    会整类漏掉，故用 ``$or`` 两种边界都给。真正的窗口判定仍在 Python 侧
    （``_parse_ts``），Mongo 这一层只是尽量少拉数据。
    """
    return {"$or": [
        {"created_at": {"$gte": since.isoformat(timespec="milliseconds")}},
        {"created_at": {"$gte": since}},
    ]}


def load_docs(db, days: int = DEFAULT_DAYS, now=None) -> list[dict]:
    """读 ``token_usage`` 里最近 ``days`` 天的文档，按 ``created_at`` 倒序。

    Args:
        db: Mongo 数据库对象（``get_db()`` 的返回值）或等价的假对象
            （只要支持 ``db["token_usage"].find(query, projection=...)``）。
        days: 窗口天数，夹到 1–365。
        now: 窗口右端点（``datetime`` 或 ISO 字符串）；缺省取当前 UTC 时间。
            显式传入是为了让「窗口边界」可被单测精确钉住。

    Returns:
        文档列表，最近的在前。``created_at`` 解析不出来、或早于窗口下界的文档
        被丢弃（不产生 ``"(unknown)"`` 时间桶）。``db`` 为 ``None`` 时抛
        ``RuntimeError`` —— 绝不返回空列表，因为「连不上」和「没有调用」在报表里
        是完全不同的两句话，混在一起会把故障读成结论。
    """
    days = _clamp_days(days)
    until = _now(now)
    since = until - timedelta(days=days)
    if db is None:
        raise RuntimeError("db 为 None（MongoDB 不可用）")

    cursor = db[COLL].find(_since_query(since), projection=_PROJECTION)
    kept: list[tuple[datetime, dict]] = []
    for doc in cursor or ():
        if not isinstance(doc, dict):
            continue
        ts = _parse_ts(doc.get("created_at"))
        if ts is None or ts < since:
            continue
        kept.append((ts, doc))
    # 最近的在前：失败明细 / 报表首行都希望先看到「刚刚发生了什么」。
    kept.sort(key=lambda item: item[0], reverse=True)
    return [doc for _, doc in kept]


# ── 纯函数：聚合 ────────────────────────────────────────────────────────────

def _section_stats(docs) -> tuple[dict, dict]:
    """六段的「平均字符」与「平均占比」；没有可用分段时返回 ``({}, {})``。

    只统计同时满足「``prompt_sections`` 非空」且「``prompt_chars > 0``」的文档：
    没有分母就算不出占比，硬算会得到 inf / 0 这种假指标。占比是逐条比值的平均
    （不是总和相除），见模块 docstring。
    """
    char_sums = {key: 0 for key in PROMPT_SECTION_KEYS}
    share_sums = {key: 0.0 for key in PROMPT_SECTION_KEYS}
    count = 0
    for doc in docs or ():
        if not isinstance(doc, dict):
            continue
        sections = _sections_of(doc)
        if not sections:
            continue
        chars = _as_int(_field(doc, "prompt_chars"))
        if chars <= 0:
            continue
        count += 1
        for key in PROMPT_SECTION_KEYS:
            char_sums[key] += sections[key]
            share_sums[key] += sections[key] / chars
    if not count:
        return {}, {}
    avg_chars = {key: round(char_sums[key] / count, 1)
                 for key in PROMPT_SECTION_KEYS}
    shares = {key: round(share_sums[key] / count, 3)
              for key in PROMPT_SECTION_KEYS}
    return avg_chars, shares


def sections_share(docs) -> dict:
    """全体（有 ``prompt_sections`` 的文档）六段的平均字符与占比。

    Returns:
        ``{段名: {"avg_chars": float, "share": float}}``，键固定为
        ``PROMPT_SECTION_KEYS`` 的六个、顺序一致；窗口内没有任何带分段的文档时
        返回 ``{}``（而不是六个 0 —— 报表据此区分「没记录」和「记录了全是 0」）。
    """
    avg_chars, shares = _section_stats(docs)
    if not avg_chars:
        return {}
    return {key: {"avg_chars": avg_chars[key], "share": shares[key]}
            for key in PROMPT_SECTION_KEYS}


def _scene_row(scene: str, docs: list[dict]) -> dict:
    """单个 scene 的聚合行（字段名即对外契约，见 ``scene_detail``）。"""
    n = len(docs)
    fail = sum(1 for doc in docs if _is_failure(doc))
    latencies = [value for value in
                 (_as_num(doc.get("latency_ms")) for doc in docs)
                 if value is not None]
    prompt_chars = [_as_int(_field(doc, "prompt_chars")) for doc in docs]
    output_chars = [_as_int(_field(doc, "completion_chars", "output_chars"))
                    for doc in docs]
    _, shares = _section_stats(docs)
    return {
        "scene": scene,
        "n": n,
        "ok": n - fail,
        "fail": fail,
        "avg_latency_ms": _round1(_mean(latencies)),
        "p50_latency_ms": _round1(_percentile(latencies, 0.50)),
        "p90_latency_ms": _round1(_percentile(latencies, 0.90)),
        "avg_prompt_chars": _round1(_mean(prompt_chars)),
        "avg_output_chars": _round1(_mean(output_chars)),
        "prompt_tokens": sum(_as_int(_field(doc, "prompt_tokens"))
                             for doc in docs),
        "output_tokens": sum(_as_int(_field(doc, "completion_tokens",
                                            "output_tokens"))
                             for doc in docs),
        # 缺失 / 空 = {}，不是 0：报表要能说「这段没记」而不是「这段占 0%」。
        "sections_share": shares,
    }


def scene_detail(docs) -> list[dict]:
    """按 scene 聚合明细，按调用量降序（同量按 scene 名升序，便于 diff）。

    每个元素固定含 ``scene`` / ``n`` / ``ok`` / ``fail`` /
    ``avg_latency_ms`` / ``p50_latency_ms`` / ``p90_latency_ms`` /
    ``avg_prompt_chars`` / ``avg_output_chars`` / ``prompt_tokens`` /
    ``output_tokens`` / ``sections_share``。延迟 / 字符的均值与分位在没有样本时
    是 ``None``；``sections_share`` 是 ``{段名: 平均占比}``，没有分段时 ``{}``。
    """
    groups: dict[str, list[dict]] = {}
    for doc in docs or ():
        if not isinstance(doc, dict):
            continue
        groups.setdefault(_scene_name(doc), []).append(doc)
    rows = [_scene_row(scene, group) for scene, group in groups.items()]
    rows.sort(key=lambda row: (-row["n"], row["scene"]))
    return rows


def _aggregate(docs: list[dict]) -> dict:
    """一组文档的窗口级汇总（``totals`` 的内部实现，不递归）。"""
    n = len(docs)
    fail = sum(1 for doc in docs if _is_failure(doc))
    latencies = [value for value in
                 (_as_num(doc.get("latency_ms")) for doc in docs)
                 if value is not None]
    by_scene: dict[str, int] = {}
    for doc in docs:
        scene = _scene_name(doc)
        by_scene[scene] = by_scene.get(scene, 0) + 1
    ordered = dict(sorted(by_scene.items(), key=lambda item: (-item[1],
                                                              item[0])))
    prompt_tokens = sum(_as_int(_field(doc, "prompt_tokens")) for doc in docs)
    output_tokens = sum(_as_int(_field(doc, "completion_tokens",
                                       "output_tokens")) for doc in docs)
    return {
        "n": n,
        "ok": n - fail,
        "fail": fail,
        "prompt_tokens": prompt_tokens,
        "output_tokens": output_tokens,
        # 用两段之和而不是文档里的 total_tokens：缺字段的历史文档不会被漏计。
        "total_tokens": prompt_tokens + output_tokens,
        "avg_latency_ms": _round1(_mean(latencies)),
        "p50_latency_ms": _round1(_percentile(latencies, 0.50)),
        "p90_latency_ms": _round1(_percentile(latencies, 0.90)),
        "by_scene": ordered,
    }


def totals(docs) -> dict:
    """窗口级汇总，外加深度分析（``deep_signal``）那一条独立结论。

    Returns:
        ``n`` / ``ok`` / ``fail`` / ``prompt_tokens`` / ``output_tokens`` /
        ``total_tokens`` / ``avg_latency_ms`` / ``p50_latency_ms`` /
        ``p90_latency_ms`` / ``by_scene``（scene → 次数，按次数降序），以及

        - ``deep``：窗口内有 ``deep_signal`` 记录时是 ``{"n", "ok", "fail",
          "prompt_tokens", "output_tokens", "prompt_share"}``（``prompt_share``
          是它占窗口 prompt token 的比例，四舍五入到 4 位）；没有记录时是
          ``None``。报表据此打印「深度分析占多少」或那条显式提示。
    """
    docs = [doc for doc in (docs or ()) if isinstance(doc, dict)]
    out = _aggregate(docs)
    deep_docs = [doc for doc in docs if _scene_name(doc) == DEEP_SCENE]
    out["deep"] = None
    if deep_docs:
        deep = _aggregate(deep_docs)
        out["deep"] = {
            "n": deep["n"],
            "ok": deep["ok"],
            "fail": deep["fail"],
            "prompt_tokens": deep["prompt_tokens"],
            "output_tokens": deep["output_tokens"],
            "prompt_share": (round(deep["prompt_tokens"] / out["prompt_tokens"], 4)
                             if out["prompt_tokens"] else 0.0),
        }
    return out


# ── 渲染 ────────────────────────────────────────────────────────────────────

def _display_width(text: str) -> int:
    """终端显示宽度：中日韩全角字符按 2 列算，表头才能对齐。

    与 ``backend/scripts/ab_history_replay.py:741`` 的 ``_display_width`` 同口径。
    """
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in text)


def _pad(text: str, width: int, right: bool = False) -> str:
    """按显示宽度补空格；``right`` 为真则右对齐（数字列用）。"""
    gap = " " * max(0, width - _display_width(text))
    return gap + text if right else text + gap


def _num(value, digits: int = 1) -> str:
    """数字格式化：千分位 + 固定小数；``None`` 打 ``—``（与 0 区分）。"""
    if value is None:
        return "—"
    return f"{float(value):,.{digits}f}"


def _table(headers, rows, numeric=()) -> list[str]:
    """按显示宽度对齐的文本表；``numeric`` 里的列右对齐。"""
    widths = [_display_width(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], _display_width(cell))
    lines = ["  ".join(_pad(header, widths[index], index in numeric)
                       for index, header in enumerate(headers))]
    for row in rows:
        lines.append("  ".join(_pad(cell, widths[index], index in numeric)
                               for index, cell in enumerate(row)))
    return lines


def _top_sections(share, limit: int = 2) -> str:
    """把 ``sections_share`` 变成「最大的两段」文本；没有分段 / 全 0 时打 ``—``。"""
    if not isinstance(share, dict) or not share:
        return "—"
    items = [(key, _as_num(share.get(key)) or 0.0)
             for key in PROMPT_SECTION_KEYS if key in share]
    if not items or max(value for _, value in items) <= 0:
        return "—"
    items.sort(key=lambda item: (-item[1], PROMPT_SECTION_KEYS.index(item[0])))
    return " / ".join(f"{key} {value * 100:.1f}%" for key, value in items[:limit])


def _fmt_local(value) -> str:
    """ISO 时间 → 北京时间 ``YYYY-MM-DD HH:MM``；解析不出来原样返回。"""
    ts = _parse_ts(value)
    if ts is None:
        return _text(value) or "—"
    return ts.astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M")


def _header_line(summary: dict, days: int) -> str:
    """报表首行：窗口天数 + 北京时间区间（有 window 才带上区间）。"""
    window = summary.get("window") or {}
    since, until = window.get("since"), window.get("until")
    if since and until:
        return (f"token_usage 最近 {days} 天"
                f"（{_fmt_local(since)} ~ {_fmt_local(until)} 北京时间）")
    return f"token_usage 最近 {days} 天"


def render(summary, details, sections, days) -> list[str]:
    """把汇总 / 明细 / 分段拼成人类可读文本（可直接逐行 print）。

    Args:
        summary: ``totals()`` 的返回值；可选带 ``window``（``{"since",
            "until"}``，用于首行时间窗）与 ``scene_filter``（只影响表头措辞）。
        details: ``scene_detail()`` 的行。
        sections: ``sections_share()`` 的返回值。
        days: 窗口天数（``summary`` 里没有 ``window`` 时的兜底展示）。

    Returns:
        行列表，不含换行符；每行已去掉尾部填充空格。
    """
    days = _clamp_days(days)
    n = _as_int(summary.get("n"))
    ok = _as_int(summary.get("ok"))
    fail = _as_int(summary.get("fail"))
    prompt_tokens = _as_int(summary.get("prompt_tokens"))
    output_tokens = _as_int(summary.get("output_tokens"))
    total_tokens = _as_int(summary.get("total_tokens"))
    rate = f"{ok / n * 100:.1f}%" if n else "—"

    lines = [
        _header_line(summary, days),
        f"总调用 {n:,} 次：成功 {ok:,} / 失败 {fail:,}（成功率 {rate}）",
        f"Token：prompt {prompt_tokens:,} / output {output_tokens:,}"
        f" / 合计 {total_tokens:,}",
        f"延迟：平均 {_num(summary.get('avg_latency_ms'))} ms，"
        f"p50 {_num(summary.get('p50_latency_ms'))} ms，"
        f"p90 {_num(summary.get('p90_latency_ms'))} ms",
    ]

    deep = summary.get("deep")
    if deep:
        share = _as_num(deep.get("prompt_share")) or 0.0
        lines.append(
            f"深度分析（{DEEP_SCENE}）：{_as_int(deep.get('n')):,} 次，"
            f"prompt {_as_int(deep.get('prompt_tokens')):,}"
            f" / output {_as_int(deep.get('output_tokens')):,} token，"
            f"占窗口 prompt token 的 {share * 100:.1f}%")
        # 这个数只是下限，必须说清楚，否则会被当成「深度分析很便宜」的证据。
        lines.append(
            "  注：deep_signal 的 prompt 只计喂给 SignalProcessor 的报告长度"
            "（analyst.py:198-203），多智能体内部消耗不计入，占比是下限。")
    else:
        lines.append(DEEP_MISSING_NOTE)

    scene_filter = _text(summary.get("scene_filter"))
    title = "scene 明细（按调用量降序）"
    if scene_filter:
        title = f"scene 明细（只列 scene={scene_filter}，按调用量降序）"
    lines.append(title + "：")

    headers = ("scene", "次数", "失败", "平均ms", "p90ms", "平均prompt字符",
               "prompt_tok", "output_tok", "主要分段")
    rows = []
    for row in details or ():
        rows.append((
            _text(row.get("scene")) or UNKNOWN_GROUP,
            f"{_as_int(row.get('n')):,}",
            f"{_as_int(row.get('fail')):,}",
            _num(row.get("avg_latency_ms")),
            _num(row.get("p90_latency_ms")),
            _num(row.get("avg_prompt_chars")),
            f"{_as_int(row.get('prompt_tokens')):,}",
            f"{_as_int(row.get('output_tokens')):,}",
            _top_sections(row.get("sections_share")),
        ))
    if rows:
        lines.extend(_table(headers, rows, numeric=range(1, 8)))
    else:
        lines.append("  （窗口内没有匹配的调用记录）")

    if sections:
        scope = f"scene={scene_filter} 中" if scene_filter else "全体"
        body = " / ".join(
            f"{key} {(_as_num((sections.get(key) or {}).get('share')) or 0.0) * 100:.1f}%"
            for key in PROMPT_SECTION_KEYS if key in sections)
        lines.append(f"分段占比（{scope}有 prompt_sections 的记录）：{body}")
    else:
        # 空的时候必须说清是哪一层为空：--scene 过滤出的空，不等于整个窗口没记。
        scope = f"scene={scene_filter} 中" if scene_filter else "窗口内"
        lines.append(f"分段占比：{scope}没有带 prompt_sections 的记录")

    return [line.rstrip() for line in lines]


def summary_line(summary, days: int) -> str:
    """``--quiet`` 用的单行总览（含深度分析结论 / 缺失提示）。"""
    days = _clamp_days(days)
    parts = [
        f"token_usage 近 {days} 天：{_as_int(summary.get('n')):,} 次调用"
        f"（失败 {_as_int(summary.get('fail')):,}），"
        f"prompt {_as_int(summary.get('prompt_tokens')):,}"
        f" / output {_as_int(summary.get('output_tokens')):,} token，"
        f"平均 {_num(summary.get('avg_latency_ms'))} ms"
        f" / p90 {_num(summary.get('p90_latency_ms'))} ms",
    ]
    deep = summary.get("deep")
    if deep:
        share = _as_num(deep.get("prompt_share")) or 0.0
        parts.append(f"{DEEP_SCENE} {_as_int(deep.get('n')):,} 次"
                     f"（prompt token 占 {share * 100:.1f}%）")
    else:
        parts.append(DEEP_MISSING_NOTE)
    return "；".join(parts)


# ── CLI ─────────────────────────────────────────────────────────────────────

def _iso_local(ts: datetime) -> str:
    """UTC 时间 → 带 +08:00 偏移的 ISO 字符串（写进 JSON 的 window）。"""
    return ts.astimezone(SHANGHAI).isoformat(timespec="seconds")


def _window(days: int, now: datetime) -> dict:
    """窗口描述：天数 + 北京时间区间，供 JSON 与报表首行共用。"""
    return {
        "days": days,
        "since": _iso_local(now - timedelta(days=days)),
        "until": _iso_local(now),
    }


def _write_json(path: str, payload: dict) -> None:
    """写 UTF-8 JSON（无 BOM、行尾 ``\\n``，Windows 上不会被翻成 CRLF）。"""
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.llm_usage_report",
        description="token_usage 只读报表：调用量 / 延迟分位 / prompt 分段 /"
                    " 深度分析（deep_signal）占比。",
        epilog=("示例：python -X utf8 -m backend.scripts.llm_usage_report "
                "--days 7 --scene deep_signal"),
    )
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS, metavar="N",
                        help=f"时间窗天数，夹在 {MIN_DAYS}-{MAX_DAYS}"
                             f"（默认 {DEFAULT_DAYS}）")
    parser.add_argument("--json", default="", metavar="PATH",
                        help="把汇总 / 明细 / 分段写成 JSON（供二次分析）")
    parser.add_argument("--quiet", action="store_true",
                        help="只打一行总览")
    parser.add_argument("--scene", default="", metavar="S",
                        help="只报某个 scene（默认全部；总览仍是整个窗口）")
    return parser


def _one_line(text: str) -> str:
    """压成一行：异常信息里的换行会把 stderr 的「一行中文」冲散。"""
    return " ".join(str(text).split())


def _fail(message: str) -> int:
    """致命错误统一走这里：stderr 一行中文，返回退出码 2。

    不用 ``parser.error()``：它抛 ``SystemExit``，``main()`` 就没法「返回」退出码，
    而调用方（和单测）要的是一个 int。
    """
    print(f"错误：{_one_line(message)}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：返回退出码（0 成功 / 2 参数、连接或读写失败）。"""
    parser = _build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING if args.quiet else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    days = _clamp_days(args.days)
    scene_filter = _text(args.scene).strip()

    # Mongo 连接延迟到这里：--help、纯函数单测都不该碰 pymongo / 建连。
    try:
        from backend.db import get_db
        db = get_db()
    except Exception as exc:              # noqa: BLE001 - 连接失败统一退出 2
        return _fail(f"连接 Mongo 失败：{type(exc).__name__}: {exc}")
    if db is None:
        return _fail("连接 Mongo 失败：get_db() 返回 None（MongoDB 不可用）")

    now = _now()
    try:
        docs = load_docs(db, days, now=now)
    except Exception as exc:              # noqa: BLE001 - 读库失败统一退出 2
        return _fail(f"读取 {COLL} 失败：{type(exc).__name__}: {exc}")

    summary = totals(docs)
    summary["window"] = _window(days, now)
    summary["scene_filter"] = scene_filter
    # 总览永远对整个窗口；--scene 只筛明细表，避免「只点了某个 scene，
    # 总数却悄悄缩水」。deep 的判定同理，必须基于窗口而不是筛选结果。
    selected = docs
    if scene_filter:
        selected = [doc for doc in docs if _scene_name(doc) == scene_filter]
        if not selected:
            logger.info("窗口内没有 scene=%s 的调用记录", scene_filter)
    details = scene_detail(selected)
    sections = sections_share(selected)

    payload = {
        "generated_at": _iso_local(now),
        "days": days,
        "window": _window(days, now),
        "scene_filter": scene_filter or None,
        "summary": {key: value for key, value in summary.items()
                    if key not in ("window", "scene_filter")},
        "scenes": details,
        "sections": sections,
    }

    # 先写 JSON 再打报表：写失败时 stdout 保持干净，不会出现「报表有了、
    # 数据没落盘」的半成品。
    if args.json:
        try:
            _write_json(args.json, payload)
        except OSError as exc:
            return _fail(f"写不了 --json {args.json}：{exc}")

    if args.quiet:
        print(summary_line(summary, days))
    else:
        for line in render(summary, details, sections, days):
            print(line)
        if args.json:
            print(f"JSON 已写入 {args.json}")

    logger.info("token_usage 报表完成：%d 条记录 / %d 个 scene，窗口 %s 天",
                len(docs), len({_scene_name(doc) for doc in docs}), days)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
