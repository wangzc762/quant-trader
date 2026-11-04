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
- ``token_source`` 是 ``record(usage=...)`` 的自我声明：只有 provider 回传了
  完整真实用量才写 ``"provider"``，其余写 ``"estimate"``（``record()`` 只在传了
  ``usage`` / ``stages`` 时才写这个字段，见 ``llm_usage.py:405-408``）。**没有**
  该字段的旧文档归 ``"unknown"`` —— 「没声明」和「声明了是估算」是两件事，
  合并计数会把历史数据误读成估算。``provider*`` 前缀（如 ``provider:meter``）
  一律按 provider 计。
- ``stages`` 只有深度分析会写（``llm_usage.py:141`` 的 ``_as_stages``）：值为
  ``None`` 的段**不写该键**（不是写 0），因为「没测到」和「测出来 0 ms」必须能
  区分。所以阶段占比只认三段全是非负 int 的记录；把缺段补 0 会把「失败在数据
  准备阶段」读成「agents / signal 很快」。
- 阶段占比的分母是**三段 p50 之和**，不是「每条总耗时」的平均：报表回答的是
  「一次典型调用里时间花在哪三段」。p50 先各自保留 1 位再相除，JSON 里的数
  可以手算复核；三段 p50 全 0 时占比全 0（不除零）。
- "estimate 占比过高" 的告警门槛：某 scene 的 ``estimate`` 记录占该 scene 全部
  记录 **≥50%** 且样本 **≥3** 条。两条里两条估算只是「样本太少」，不该打扰人；
  告警句放在文本报表最后一行，无告警时整份报表不出现「告警」二字。

跑法
----
    python -X utf8 -m backend.scripts.llm_usage_report
    python -X utf8 -m backend.scripts.llm_usage_report --days 30 --scene deep_signal
    python -X utf8 -m backend.scripts.llm_usage_report --deep-only
    python -X utf8 -m backend.scripts.llm_usage_report --days 7 --json usage.json
    python -X utf8 -m backend.scripts.llm_usage_report --quiet

``--json`` 顶层键：``generated_at`` / ``days`` / ``window`` / ``scene_filter`` /
``summary`` / ``scenes`` / ``sections`` / ``deep_signal`` /
``token_source_mix`` / ``stage_shares`` / ``estimate_warning``（无告警为
``None``）。其中 ``deep_signal``
就是 ``deep_signal_section()`` 的返回值（调用数 / 成功失败 / 失败原因分布 /
延迟分位 / 最近失败明细），``--deep-only`` 只打印这一段。

新增的三块里，``token_source_mix`` 与 ``stage_shares`` 是逐 scene 的表，
和 ``scenes`` / ``sections`` 一样受 ``--scene`` 过滤；``estimate_warning`` 由
过滤后的那份分布得出，保证告警说的 scene 一定能在报表里看到。``--deep-only``
的**文本**仍然只有深度分析段（这个开关的语义就是「只看这一段」），但 ``--json``
顶层照常含这三块 —— 它们只受 ``--days`` 窗口限制。

退出码：0 成功（空库、``--deep-only`` 且 0 条 deep_signal 也算成功 ——
「这段时间一次都没调用」本身就是结论）；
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
    STAGE_KEYS,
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
# 深度分析段 0 条记录时逐字打印的一行：它追问的是「今天到底跑没跑」，
# 而不只是「报表里有没有数」。失败会记成 ok=False，所以不能只看成功行。
DEEP_ZERO_NOTE = "深度分析：0 条记录（今天是否真的跑过？失败也会记 ok=False）"
# error 归一化：有冒号取首段（"XxxError: msg" → "XxxError"），
# 无冒号截到前 40 个字符；分组只靠这一条规则，不按异常类型做白名单。
ERROR_KIND_MAX_CHARS = 40
# 失败明细最多列 10 条：先取最近 10 条，再按 ts 升序返回（见 deep_signal_section）。
DEEP_FAILURE_LIMIT = 10
# token_source 的三个展示桶。原值理论上只有 "estimate" / "provider"，但历史与
# 外部写入方可能出现 "provider:meter" 这类带后缀的来源名：报表按桶计数才不会被
# 十几个来源名撑爆，精确分布仍可从 --json 的 token_source_mix 还原。
TOKEN_SOURCE_UNKNOWN = "unknown"
TOKEN_SOURCE_ESTIMATE = "estimate"
TOKEN_SOURCE_PROVIDER_PREFIX = "provider"
TOKEN_SOURCE_BUCKETS = ("estimate", "provider", "other")
# 「estimate 占比过高」的两个门槛：≥50% 且样本 ≥3 条。两条里两条估算只是
# 「样本太少」，告警会被当成噪音；见 estimate_warning。
ESTIMATE_MIN_SHARE = 0.5
ESTIMATE_MIN_N = 3
# 阶段占比只认这三段（顺序即展示顺序），与 llm_usage.STAGE_KEYS 同源。
STAGE_LABELS = {"data_ms": "data", "agents_ms": "agents", "signal_ms": "signal"}
# 只取统计要用的字段：多余字段（extra / _id）不拉，减少网络与内存。
_PROJECTION = {key: 1 for key in (
    "model", "scene", "latency_ms", "prompt_chars", "completion_chars",
    "prompt_tokens", "completion_tokens", "total_tokens", "ok", "error",
    "created_at", "prompt_sections", "token_source", "stages",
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


def _ts_sort_key(value) -> datetime:
    """按时间排序的键；解析不出来的时间戳排最前，保证 ``sorted`` 不抛错。"""
    return _parse_ts(value) or datetime.min.replace(tzinfo=timezone.utc)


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


def _error_kind(value) -> str:
    """把 ``error`` 文本归一化成「失败原因种类」，用于分组计数。

    规则（报表的口径，越简单越不容易误读）：

    - ``"XxxError: msg"`` → ``"XxxError"``：取**第一个**冒号前的首段并去空白；
    - 没有冒号（或冒号前是空白）→ 取前 ``ERROR_KIND_MAX_CHARS``（40）个字符；
    - 空文本 / 纯空白 → ``""``，调用方据此跳过，不产生 ``""`` 分组。

    不做异常类型白名单：真实数据里既有 ``RuntimeError``，也有中文错误与
    ``HTTP 429`` 这类没有 ``Error`` 后缀的文本，白名单会漏。
    """
    text = _text(value).strip()
    if not text:
        return ""
    head, separator, _ = text.partition(":")
    head = head.strip()
    if separator and head:
        return head
    return text[:ERROR_KIND_MAX_CHARS]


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


def _failure_rate(failed: int, count: int) -> float | None:
    """失败率：``round(failed / count * 100, 1)``；没有调用时 ``None``。

    ``None``（没调用）与 ``0.0``（调用全成功）必须能区分，所以不在这里兜 0。
    """
    return round(failed / count * 100, 1) if count else None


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


def deep_signal_section(docs: list[dict]) -> dict:
    """深度分析（``scene == "deep_signal"``）的独立体检段。

    深度分析是唯一「跑没跑、成没成、为什么挂、多慢」都只能靠 ``token_usage``
    说话的场景，所以这里不复用 ``scene_detail`` 的行结构（它把失败与延迟揉在
    一行里），而是给一份专门的口径。纯函数：只读文档，不碰 Mongo。

    Returns:
        ``{"count", "ok", "failed", "failure_rate_pct", "error_kinds",
        "latency_p50_ms", "latency_p90_ms", "failures"}``：

        - ``count`` / ``ok`` / ``failed``：该 scene 的调用数 / 成功数 / 失败数。
          失败口径同 ``_is_failure``（``ok is False`` 或 ``error`` 非空）；
        - ``failure_rate_pct``：``round(failed / count * 100, 1)``；``count``
          为 0 时是 ``None`` 而不是 0.0 —— 「一条都没调用」和「调用全成功」必须能
          区分；
        - ``error_kinds``：``_error_kind`` 归组后的 ``[{"kind", "count"}]``，
          ``count`` 降序、``kind`` 升序；没有 ``error`` 文本的失败只进 ``failed``
          计数，不产生 ``""`` 分组；
        - ``latency_p50_ms`` / ``latency_p90_ms``：延迟分位（线性插值，同
          ``_percentile`` 口径，保留 1 位小数）。样本**含失败调用**：慢到超时
          的调用也是这个 scene 的真实延迟；无可用样本时为 ``None``；
        - ``failures``：失败明细，每条 ``{"ts", "model", "error"}``。先取**最近**
          ``DEEP_FAILURE_LIMIT``（10）条，再按 ``ts`` 升序返回 —— 数量封顶，
          顺序便于阅读；``ts`` 保留库里的原始写法（字符串 / ``datetime`` 的 ISO）。

        ``count == 0`` 时数值字段为 0 / ``None`` / ``[]``，键结构不变，调用方
        不必先判空。``--scene`` 过滤**不影响**本函数：深度分析有没有跑是整个
        窗口的结论，不该被「只看某个 scene」悄悄缩水。
    """
    rows = [doc for doc in (docs or ())
            if isinstance(doc, dict) and _text(doc.get("scene")) == DEEP_SCENE]
    count = len(rows)
    failures = [doc for doc in rows if _is_failure(doc)]
    failed = len(failures)

    kind_counts: dict[str, int] = {}
    for doc in failures:
        kind = _error_kind(doc.get("error"))
        if kind:
            kind_counts[kind] = kind_counts.get(kind, 0) + 1
    error_kinds = [{"kind": kind, "count": number}
                   for kind, number in sorted(kind_counts.items(),
                                              key=lambda item: (-item[1],
                                                                item[0]))]

    latencies = [value for value in
                 (_as_num(doc.get("latency_ms")) for doc in rows)
                 if value is not None]
    # 先升序排好再取尾部，等于「最近 10 条」且返回时天然是升序。
    recent = sorted(failures,
                    key=lambda doc: _ts_sort_key(doc.get("created_at")))
    recent = recent[-DEEP_FAILURE_LIMIT:]

    return {
        "count": count,
        "ok": count - failed,
        "failed": failed,
        "failure_rate_pct": _failure_rate(failed, count),
        "error_kinds": error_kinds,
        "latency_p50_ms": _round1(_percentile(latencies, 0.50)),
        "latency_p90_ms": _round1(_percentile(latencies, 0.90)),
        "failures": [{"ts": _text(doc.get("created_at")),
                      "model": _text(doc.get("model")),
                      "error": _text(doc.get("error")).strip()}
                     for doc in recent],
    }


# ── 纯函数：token 来源 / 阶段占比 / estimate 告警 ───────────────────────────

def _token_source_of(doc: dict) -> str:
    """``token_source`` 的原始值；缺失 / 空白一律归 ``"unknown"``。

    只 ``strip`` 不改大小写：报表要如实反映写入方写下的名字（``ESTIMATE``
    与 ``estimate`` 是两个桶），归类判断交给 ``_token_source_bucket``。
    """
    source = _text(doc.get("token_source")).strip()
    return source or TOKEN_SOURCE_UNKNOWN


def _token_source_bucket(source) -> str:
    """把来源名归成 ``estimate`` / ``provider`` / ``other``（忽略大小写）。

    ``provider*`` 前缀都算 provider：真实用量可能由网关以 ``provider:meter``
    这类名字回传（见模块 docstring）；``unknown`` 落 ``other`` —— 把「没声明」
    算成 estimate 会让历史文档整体误报。
    """
    name = _text(source).strip().lower()
    if name == TOKEN_SOURCE_ESTIMATE:
        return TOKEN_SOURCE_ESTIMATE
    if name.startswith(TOKEN_SOURCE_PROVIDER_PREFIX):
        return TOKEN_SOURCE_PROVIDER_PREFIX
    return "other"


def token_source_mix(docs) -> dict[str, dict[str, int]]:
    """按 scene → ``{token_source: 次数}`` 统计 token 数的来源分布。

    Args:
        docs: 原始 ``token_usage`` 文档（可含非 dict 元素，会被跳过）。

    Returns:
        ``{scene: {来源名: 次数}}``：scene 名升序；同一 scene 内按次数降序、
        次数相同按来源名升序 —— 输出稳定，文本报表与 JSON 可以直接 diff。
        空输入 / 全是坏元素时返回 ``{}``（不是 ``{"(unknown)": ...}``）。

    缺失 ``token_source``（旧文档）记在 ``"unknown"`` 下，**不**并进
    ``"estimate"``：前者是「没声明」，后者是「声明了按字符估算」，
    混为一谈会让「estimate 占比」这个告警指标失真。
    """
    groups: dict[str, dict[str, int]] = {}
    for doc in docs or ():
        if not isinstance(doc, dict):
            continue
        counts = groups.setdefault(_scene_name(doc), {})
        source = _token_source_of(doc)
        counts[source] = counts.get(source, 0) + 1
    return {
        scene: dict(sorted(groups[scene].items(),
                           key=lambda item: (-item[1], item[0])))
        for scene in sorted(groups)
    }


def _stage_ms(doc: dict) -> dict | None:
    """取一条文档的三段耗时；任何一段缺失 / 不是非负 int 都返回 ``None``。

    ``record()`` 的 ``_as_stages`` 会把值为 ``None`` 的段整个键丢掉，所以
    「缺键」= 那一段确实没测到（例如深度分析挂在数据准备阶段），不能补 0 ——
    补 0 等于宣称「agents 用了 0 ms」，会把失败读成极快。
    """
    value = doc.get("stages")
    if not isinstance(value, dict):
        return None
    stages = {}
    for key in STAGE_KEYS:
        number = value.get(key)
        # bool 是 int 的子类：True 当 1 ms 会把占比悄悄带偏。
        if isinstance(number, bool) or not isinstance(number, int) or number < 0:
            return None
        stages[key] = number
    return stages


def stage_shares(docs) -> dict[str, dict]:
    """按 scene 汇总 ``stages`` 三段的 p50 与占比（data / agents / signal）。

    只统计三段都是非负 int 的记录（见 ``_stage_ms``）；``n`` 是真正参与计算的
    记录数，不是该 scene 的调用数。

    Returns:
        ``{scene: {"n", "data_ms": {"p50", "share_pct"},
        "agents_ms": {...}, "signal_ms": {...}}}``：scene 名升序，段键顺序固定为
        ``STAGE_KEYS``。没有可用记录时 ``{}``（而不是三段全 0 —— 报表据此打
        ``-``，区分「没记录」和「记录里是 0 ms」）。

    ``share_pct`` = 该段 p50 / 三段 p50 之和 × 100，保留 1 位小数；p50 先各自
    保留 1 位再求和，所以 JSON 里的数可以手算复核。三段 p50 之和为 0 时
    ``share_pct`` 全为 ``0.0``（不除零）。依次算下来三段之和与 100 的偏差
    只来自各自的四舍五入（≤0.15）。
    """
    groups: dict[str, list[dict]] = {}
    for doc in docs or ():
        if not isinstance(doc, dict):
            continue
        stages = _stage_ms(doc)
        if stages is None:
            continue
        groups.setdefault(_scene_name(doc), []).append(stages)
    out: dict[str, dict] = {}
    for scene in sorted(groups):
        rows = groups[scene]
        p50 = {key: _round1(_percentile([row[key] for row in rows], 0.50))
               for key in STAGE_KEYS}
        total = sum(p50.values())
        out[scene] = {"n": len(rows)}
        for key in STAGE_KEYS:
            out[scene][key] = {
                "p50": p50[key],
                "share_pct": (round(p50[key] / total * 100, 1)
                              if total > 0 else 0.0),
            }
    return out


def estimate_warning(mix) -> str | None:
    """estimate 占比过高的中文告警；没有触发的 scene 时 ``None``。

    判定（``mix`` 即 ``token_source_mix`` 的返回值）：某 scene 的 ``estimate``
    记录数占该 scene 全部记录 **≥50%**（``ESTIMATE_MIN_SHARE``）且总记录
    **≥3** 条（``ESTIMATE_MIN_N``）。两个条件都必要 —— 2 条里 2 条是估算只是
    样本太少，2/3 才是「口径已经以估算为主」。

    只有 ``estimate`` 桶算数：``provider*``（真实用量）与 ``unknown``
    （旧文档没声明）都不参与分子。多个 scene 同时触发时合成一句，按占比
    降序、scene 名升序排列；全部不触发返回 ``None``（不是空串）。
    """
    if not isinstance(mix, dict):
        return None
    hits: list[tuple[str, float, int, int]] = []
    for scene in sorted(mix):
        counts = mix[scene]
        if not isinstance(counts, dict):
            continue
        total = 0
        estimate = 0
        for source, value in counts.items():
            number = max(0, _as_int(value))
            total += number
            if _token_source_bucket(source) == TOKEN_SOURCE_ESTIMATE:
                estimate += number
        # total < 3 时连门槛样本都不够，也顺带避开除零。
        if total < ESTIMATE_MIN_N:
            continue
        ratio = estimate / total
        if ratio >= ESTIMATE_MIN_SHARE:
            hits.append((scene, ratio, estimate, total))
    if not hits:
        return None
    hits.sort(key=lambda item: (-item[1], item[0]))
    parts = "、".join(
        f"scene={_text(scene) or UNKNOWN_GROUP} 的 estimate 占比 "
        f"{ratio * 100:.1f}%（{estimate}/{total} 条）"
        for scene, ratio, estimate, total in hits)
    return (f"告警：{parts}≥ {ESTIMATE_MIN_SHARE * 100:.0f}%，"
            f"token 用量主要来自字符估算，成本口径可能偏低")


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


def _deep_from_summary(summary: dict) -> dict:
    """``render`` 没拿到 ``deep_signal_section`` 时的兜底结构（只有计数）。

    兼容只传 4 个位置参数的旧调用方：``summary["deep"]`` 里有 ``n/ok/fail``，
    没有失败原因与延迟分位，这里补成同一形状，避免渲染分叉。
    """
    deep = summary.get("deep") or {}
    count = _as_int(deep.get("n"))
    failed = _as_int(deep.get("fail"))
    return {
        "count": count,
        "ok": _as_int(deep.get("ok")),
        "failed": failed,
        "failure_rate_pct": _failure_rate(failed, count),
        "error_kinds": [],
        "latency_p50_ms": None,
        "latency_p90_ms": None,
        "failures": [],
    }


def _deep_signal_lines(section: dict) -> list[str]:
    """深度分析段的文本：``n=… ok=… failed=… p50=…ms p90=…ms`` + 失败原因 Top3。

    0 条记录只打印 ``DEEP_ZERO_NOTE``（逐字保留），它比「0 次」更能促使人
    去确认「今天到底跑没跑」。
    """
    count = _as_int(section.get("count"))
    if count <= 0:
        return [DEEP_ZERO_NOTE]
    failed = _as_int(section.get("failed"))
    kinds = [item for item in (section.get("error_kinds") or [])
             if isinstance(item, dict)]
    top = kinds[:3]
    if top:
        reasons = " / ".join(
            f"{_text(item.get('kind')) or UNKNOWN_GROUP}"
            f" {_as_int(item.get('count')):,}" for item in top)
    elif failed:
        # 有失败却没有 error 文本：不能假装「没有失败原因」，要说清是缺字段。
        reasons = "—（失败记录缺 error 文本）"
    else:
        reasons = "—"
    return [
        f"深度分析调用（{DEEP_SCENE}）："
        f"n={count:,} ok={_as_int(section.get('ok')):,} failed={failed:,}"
        f" p50={_num(section.get('latency_p50_ms'))}ms"
        f" p90={_num(section.get('latency_p90_ms'))}ms",
        f"  失败原因 Top3：{reasons}",
    ]


def _token_source_lines(mix) -> list[str]:
    """``token_source 分布`` 段：每个 scene 一行 estimate / provider / other。

    空数据只打一行 ``-``（与 ``sections`` 段「说清哪一层为空」同思路，但不
    逐 scene 编造 0 行）。来源按桶合并，``provider:meter`` 这类前缀变体都进
    ``provider=``。
    """
    # other 里混着两种东西：早于 token_source 字段的老记录（字段缺失），以及
    # 将来 provider 换名后的未知值。不逐条区分是因为用户能做的决策一样——
    # 这些行没有可信的 token 来源，只能当估算看。写进表头免得被读成「第三种来源」。
    lines = ["token_source 分布（estimate=字符估算 / provider=真实回传 / "
             "other=字段缺失或未知）："]
    if not isinstance(mix, dict):
        mix = {}
    rows = []
    for scene in sorted(mix):
        counts = mix[scene] if isinstance(mix.get(scene), dict) else {}
        tallies = {bucket: 0 for bucket in TOKEN_SOURCE_BUCKETS}
        for source, value in counts.items():
            tallies[_token_source_bucket(source)] += max(0, _as_int(value))
        rows.append(f"  {scene}  estimate={tallies['estimate']:,}"
                    f" provider={tallies['provider']:,}"
                    f" other={tallies['other']:,}")
    lines.extend(rows or ["  -"])
    return lines


def _stage_share_lines(shares) -> list[str]:
    """``阶段占比`` 段：每个 scene 一行 ``data …% / agents …% / signal …%  n=…``。

    空数据只打一行 ``-``：`stages` 只有深度分析才有，别的 scene 没有这一段
    数据是正常的，逐 scene 打 0% 会被误读成「这三段不耗时」。
    """
    lines = ["阶段占比（p50 耗时，data / agents / signal）："]
    if not isinstance(shares, dict):
        shares = {}
    rows = []
    for scene in sorted(shares):
        row = shares[scene] if isinstance(shares.get(scene), dict) else {}
        pieces = []
        for key in STAGE_KEYS:
            item = row.get(key)
            pct = (_as_num(item.get("share_pct"))
                   if isinstance(item, dict) else None)
            label = STAGE_LABELS.get(key, key)
            pieces.append(f"{label} {pct:.1f}%" if pct is not None
                          else f"{label} —")
        rows.append(f"  {scene}  {' / '.join(pieces)}"
                    f"  n={_as_int(row.get('n')):,}")
    lines.extend(rows or ["  -"])
    return lines


def render(summary, details, sections, days, deep_signal=None,
           token_source_mix=None, stage_shares=None,
           estimate_warning=None) -> list[str]:
    """把汇总 / 明细 / 分段拼成人类可读文本（可直接逐行 print）。

    Args:
        summary: ``totals()`` 的返回值；可选带 ``window``（``{"since",
            "until"}``，用于首行时间窗）与 ``scene_filter``（只影响表头措辞）。
        details: ``scene_detail()`` 的行。
        sections: ``sections_share()`` 的返回值。
        days: 窗口天数（``summary`` 里没有 ``window`` 时的兜底展示）。
        deep_signal: ``deep_signal_section()`` 的返回值。缺省（``None``）时退化成
            只有计数的版本（兼容旧调用方；分位与失败原因留空）。``--deep-only``
            用的是同一个渲染函数，避免两处口径漂移。
        token_source_mix: ``token_source_mix()`` 的返回值；缺省打 ``-``。
        stage_shares: ``stage_shares()`` 的返回值；缺省打 ``-``。
        estimate_warning: ``estimate_warning(mix)`` 的返回值；非空时**追加在
            最后一行**（它是整份报表的结论，不是某一段的注脚），空 / ``None``
            时报表里不会出现「告警」二字。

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
        # 但 2026-11-04 起 `_deep_token_meter` 能截到 ChatOpenAI 回传的真实
        # usage：那些记录的 prompt/output 是实打实的，不能再笼统说「只计报告
        # 长度」，否则会把真数据也当成估算。
        _deep_provider = 0
        _deep_mix = (token_source_mix or {}).get(DEEP_SCENE)
        if isinstance(_deep_mix, dict):
            _deep_provider = sum(
                max(0, _as_int(value)) for source, value in _deep_mix.items()
                if _token_source_bucket(source) == "provider")
        if _deep_provider:
            lines.append(
                f"  注：其中 {_deep_provider:,} 次按模型回传的真实 usage 计入；"
                "其余仍是报告长度估算（多智能体内部消耗不计），占比是下限。")
        else:
            lines.append(
                "  注：deep_signal 的 prompt 只计喂给 SignalProcessor 的报告长度"
                "（analyst.py:198-203），多智能体内部消耗不计入，占比是下限。")
    else:
        lines.append(DEEP_MISSING_NOTE)

    # 上面的 token 行只回答「成本」，回答不了「跑没跑 / 为什么全挂了 / 多慢」：
    # 深度分析必须单独成段，失败（ok=False）也要有位置。
    section = (deep_signal if isinstance(deep_signal, dict)
               else _deep_from_summary(summary))
    lines.extend(_deep_signal_lines(section))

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

    # token 从哪来（estimate / provider）与深度分析三段耗时：都是数据质量证据，
    # 逐 scene 摊开才看得出「某个 scene 的成本其实全是猜的」。
    lines.extend(_token_source_lines(token_source_mix))
    lines.extend(_stage_share_lines(stage_shares))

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

    # 告警放在最后一行：它是对整份报表的结论，不该夹在某一段中间被读漏。
    warning = _text(estimate_warning).strip()
    if warning:
        lines.append(warning)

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
    parser.add_argument("--deep-only", action="store_true",
                        help="只输出深度分析（deep_signal）一段后退出，"
                             "退出码 0（0 条记录也是结论）")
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
    # 深度分析段基于整个窗口的 docs（不受 --scene 影响），见 deep_signal_section。
    deep_signal = deep_signal_section(docs)
    # 总览永远对整个窗口；--scene 只筛明细表，避免「只点了某个 scene，
    # 总数却悄悄缩水」。deep 的判定同理，必须基于窗口而不是筛选结果。
    selected = docs
    if scene_filter:
        selected = [doc for doc in docs if _scene_name(doc) == scene_filter]
        if not selected:
            logger.info("窗口内没有 scene=%s 的调用记录", scene_filter)
    details = scene_detail(selected)
    sections = sections_share(selected)
    # 与 scenes / sections 同口径：这三块都是逐 scene 的表，跟着 --scene 一起收窄。
    source_mix = token_source_mix(selected)
    stage_rows = stage_shares(selected)
    warning = estimate_warning(source_mix)

    payload = {
        "generated_at": _iso_local(now),
        "days": days,
        "window": _window(days, now),
        "scene_filter": scene_filter or None,
        "summary": {key: value for key, value in summary.items()
                    if key not in ("window", "scene_filter")},
        "scenes": details,
        "sections": sections,
        "deep_signal": deep_signal,
        "token_source_mix": source_mix,
        "stage_shares": stage_rows,
        "estimate_warning": warning,
    }

    # 先写 JSON 再打报表：写失败时 stdout 保持干净，不会出现「报表有了、
    # 数据没落盘」的半成品。
    if args.json:
        try:
            _write_json(args.json, payload)
        except OSError as exc:
            return _fail(f"写不了 --json {args.json}：{exc}")

    if args.deep_only:
        # 只看深度分析：不打印总览 / 明细，也不打 quiet 那一行。
        # 0 条记录照样退出 0 —— 「今天没跑过」是需要被看见的结论，不是错误。
        # token_source / 阶段占比 / 告警这三块不在这里重复打印（这个开关的语义
        # 就是「只看这一段」），但它们已经写进上面的 --json 顶层了。
        for line in _deep_signal_lines(deep_signal):
            print(line)
        return 0

    if args.quiet:
        print(summary_line(summary, days))
    else:
        for line in render(summary, details, sections, days,
                           deep_signal=deep_signal,
                           token_source_mix=source_mix,
                           stage_shares=stage_rows,
                           estimate_warning=warning):
            print(line)
        if args.json:
            print(f"JSON 已写入 {args.json}")

    logger.info("token_usage 报表完成：%d 条记录 / %d 个 scene，窗口 %s 天",
                len(docs), len({_scene_name(doc) for doc in docs}), days)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
