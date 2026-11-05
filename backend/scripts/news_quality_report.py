"""新闻研判质量报表：跨天看「整批解析失败 → 当作无舆情」这条静默降级。

背景
----
``run_screening`` 每轮会把新闻批量研判的质量写进 ``screening_results`` 文档的
``summary["news_quality"]``：

    {"batches": 2, "workers": 2, "scored": 5, "call_failed_batches": 0,
     "parse_failed_batches": 1, "wall_s": 28.4, "batch_sizes": [5, 1]}

口径：

- ``scored``：真正拿到研判结果的只数；
- ``call_failed_batches``：批内调用抛异常的**尝试次数**（每批最多 2 次，重试
  各记一次，所以它可能大于 ``batches``）；
- ``parse_failed_batches``：两次都没解析出对象的**批数**。

``parse_failed_batches > 0`` 意味着那一批标的被当成「无舆情」继续走了下去 ——
这条静默降级原先只在日志里留一行，跨天、跨机器都没人看得见。本脚本把它做成
一张按北京自然日的质量表：批数 / 覆盖 / 失败 / 墙钟，并把「某天解析失败」
「覆盖率 < 90%」「调用失败尝试数 > 批数」单列为告警。

设计约束
--------
- **只读**：只 ``find`` ``screening_results``，投影只取
  ``created_at / screened_at / mode / summary``。
- **纯函数 + 薄 CLI**：``extract`` / ``summarize`` / ``render`` 都不碰 Mongo，
  可单测；``backend.db.get_db`` 只在 ``main()`` 里惰性 import，``--help`` 和
  纯函数调用不会触发建连。
- **不抛栈**：参数错、连不上 Mongo、读库失败都打一行 ``[fatal] ...`` 并返回 2。
- **legacy 不猜**：没有 ``summary["news_quality"]`` 的旧文档 ``extract`` 返回
  ``None``，只计入 ``legacy``；它们没有可用的日期，因此不进按天表。

关于时间戳字段
--------------
规格写的是 ``created_at``，但 ``_screening_doc_from_records`` 落库时写的是
``screened_at``（``datetime.now()`` 的本机墙钟）+ ``date``，生产文档里并没有
``created_at``。只查 ``created_at`` 会让报表永远显示「0 次运行」—— 而「0 次
运行」恰好会掩盖本报表要查的那种静默降级。因此窗口对两个字段都开：

- ``created_at``：按规格口径，字符串与 BSON datetime 两种边界都给（UTC）；
- ``screened_at``：``screener`` 实际写入的字段，按**北京墙钟的 naive
  datetime** 与 ``"%Y-%m-%d %H:%M:%S"`` 字符串两种边界给（与
  ``backend/scripts/score_distribution.py`` 同口径）。

解析时同理：``created_at`` 缺时区按 UTC（``llm_usage`` 的写法），
``screened_at`` 缺时区按北京（``datetime.now()`` 的写法）。

用法::

    python -X utf8 -m backend.scripts.news_quality_report
    python -X utf8 -m backend.scripts.news_quality_report --days 30
    python -X utf8 -m backend.scripts.news_quality_report --days 7 --json news.json
    python -X utf8 -m backend.scripts.news_quality_report --quiet

退出码：``0`` 正常（空窗口也是正常结论）；``2`` 参数错 / ``--json`` 路径不可用 /
Mongo 连不上 / 读库失败。
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sys
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

COLL = "screening_results"
DEFAULT_DAYS = 7
MIN_DAYS = 1
MAX_DAYS = 365

# created_at / screened_at 都按「北京时间自然日」分桶：UTC+8 固定偏移
# （中国无夏令时，用固定偏移即可，不依赖系统 tzdata）。
SHANGHAI = timezone(timedelta(hours=8))

# 覆盖率告警线：加权覆盖率低于这个值就报一条（口径见 summarize）。
COVERAGE_MIN_PCT = 90.0
# render 只列 problems 的前 5 条，其余折成一行「另有 N 条」。
MAX_PROBLEMS_SHOWN = 5

# 只取报表要用的字段：candidates 数组占了文档的绝大部分，绝不能整个拉回来。
_PROJECTION = {
    "created_at": 1,
    "screened_at": 1,
    "mode": 1,
    "summary": 1,
    "_id": 0,
}


# ── 纯函数：字段归一化 ──────────────────────────────────────────────────────

def _text(value) -> str:
    """只认 ``str``：其余（``None`` / 数字 / dict）当空串，不做 ``str()`` 硬转。

    ``mode`` 之类的展示字段被写成 ``123`` 时，硬转会凭空造出一个看起来合法的
    取值；空串让调用方知道「这项没有可信的值」。
    """
    return value.strip() if isinstance(value, str) else ""


def _count(value) -> int | None:
    """计数归一：非负 ``int``；其余（``None`` / 布尔 / 字符串 / 负数 / NaN）→ ``None``。

    脏值返回 ``None`` 而不是 0：``0`` 是「确实是 0」（例如今天一批都没解析
    失败），``None`` 是「这条记录没给出可信的数」。两者在按天表里必须能区分，
    否则坏记录会被读成「质量完美」。
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0:
            return None
        return int(value)
    return None


def _seconds(value) -> float | None:
    """墙钟秒数：有限非负 ``float``；字符串 / 布尔 / 负数 / NaN / inf → ``None``。"""
    if isinstance(value, bool) or value is None:
        return None
    if not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and number >= 0 else None


def _sum_sizes(value) -> int:
    """``batch_sizes`` 求和 —— 覆盖率的**分母**（真正送进 prompt 的标的数）。

    不是 list / tuple 时按 0；列表里的脏元素（字符串、负数、``None``）跳过，
    只累加可信的非负整数。
    """
    if not isinstance(value, (list, tuple)):
        return 0
    total = 0
    for item in value:
        count = _count(item)
        if count is not None:
            total += count
    return total


def _parse_ts(value, naive_tz: timezone = timezone.utc) -> datetime | None:
    """把时间戳解析成带时区的 UTC ``datetime``；坏值返回 ``None``。

    支持 ISO 字符串（``Z`` / ``+00:00`` / 无时区 / 空格分隔）和 BSON
    ``datetime``。没有时区的一律按 ``naive_tz`` 解释：``created_at`` 按 UTC，
    ``screened_at`` 按北京（``datetime.now()`` 写的本机墙钟）。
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
        ts = ts.replace(tzinfo=naive_tz)
    return ts.astimezone(timezone.utc)


def _doc_ts(doc: dict) -> datetime | None:
    """这次运行发生在什么时候：``created_at`` 优先，退回 ``screened_at``。"""
    ts = _parse_ts(doc.get("created_at"))
    if ts is not None:
        return ts
    return _parse_ts(doc.get("screened_at"), naive_tz=SHANGHAI)


def _percentile(values, quantile: float) -> float | None:
    """线性插值分位（inclusive，位置 = (n-1)×q）；空样本返回 ``None``。

    与 numpy.percentile / Excel PERCENTILE.INC 同口径，也和
    ``backend/scripts/deep_cost_report.py`` 的实现一致，保证几个报表的分位
    不会互相矛盾。n=1 时直接返回该值。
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


def _round1(value) -> float | None:
    """保留 1 位小数；``None`` 原样返回，便于展示层打 ``—``。"""
    return None if value is None else round(float(value), 1)


def _pct(part: int, whole: int) -> float | None:
    """加权覆盖率（百分数，保留 1 位）；分母为 0 返回 ``None``，不是 ``0.0``。"""
    return round(part / whole * 100, 1) if whole else None


def _clamp_days(days) -> int:
    """把天数夹到 1–365；非法值退回默认 7 天（库内调用的兜底）。"""
    try:
        value = int(days)
    except (TypeError, ValueError):
        return DEFAULT_DAYS
    return max(MIN_DAYS, min(MAX_DAYS, value))


def _now(now=None) -> datetime:
    """窗口右端点（UTC aware）；不给就用当前时间。单测会替换这个函数。

    传入 naive ``datetime`` 时按北京时间解释 —— 本报表的窗口是北京自然日，
    ``datetime.now()`` 这种「本机墙钟」按北京读比按 UTC 读更符合直觉。
    """
    if now is None:
        return datetime.now(timezone.utc)
    return _parse_ts(now, naive_tz=SHANGHAI) or datetime.now(timezone.utc)


def _window_start(until: datetime, days: int) -> datetime:
    """窗口下界：``until`` 往前数 ``days`` 个北京自然日的那天零点（UTC aware）。

    ``days=7`` 且今天是北京时间 11-05 → 11-05 往前 6 天 = 10-29 00:00 北京，
    即 7 个自然日（含今天）。
    """
    today = until.astimezone(SHANGHAI).date()
    start_day = today - timedelta(days=max(0, days - 1))
    return datetime.combine(start_day, datetime.min.time(),
                            tzinfo=SHANGHAI).astimezone(timezone.utc)


# ── 纯函数：一行文档 → 一行质量记录 ─────────────────────────────────────────

def extract(doc) -> dict | None:
    """从一条 ``screening_results`` 文档里取出 ``summary.news_quality``。

    Args:
        doc: ``screening_results`` 文档（或结构相同的假文档）。

    Returns:
        归一化后的一行，字段固定：

        - ``date``：这次运行的北京自然日 ``YYYY-MM-DD``；时间戳解析不出来时
          是 ``None``（行本身仍然保留，计数照样算）；
        - ``mode``：``"sim"`` / ``"real"`` 等；缺失或非字符串时 ``None``；
        - ``batches`` / ``workers`` / ``scored`` / ``call_failed_batches`` /
          ``parse_failed_batches``：非负 int，缺字段或脏值 → ``None``；
        - ``wall_s``：有限非负 float，脏值 → ``None``；
        - ``coverage``：``scored / batch_total``（0–1，不取整），
          ``batch_total`` 为 0 或 ``scored`` 不可信时 ``None``；
        - ``batch_total``：``sum(batch_sizes)``，即覆盖率的**分母**。

        没有 ``summary``、``summary`` 不是 dict、``summary`` 里没有
        ``news_quality``（或它是空 dict / 非 dict）时返回 ``None`` —— 调用方
        据此计入 ``legacy``。``batch_total`` 是 ``extract`` 的附加字段：加权
        覆盖率必须靠它才能算，光有每行的 ``coverage`` 还原不出「送了多少只」。
    """
    if not isinstance(doc, dict):
        return None
    summary = doc.get("summary")
    if not isinstance(summary, dict):
        return None
    quality = summary.get("news_quality")
    if not isinstance(quality, dict) or not quality:
        # 空 dict 也按缺失：screener 的 _news_quality_from 对空 dict 返回 None，
        # 库里出现空 dict 只可能是写坏了。
        return None

    scored = _count(quality.get("scored"))
    batch_total = _sum_sizes(quality.get("batch_sizes"))
    # 不取整：这是诊断量，4/12 与 0.333333 的区别在排查时会用到。
    coverage = (scored / batch_total
                if batch_total and scored is not None else None)
    ts = _doc_ts(doc)
    return {
        "date": ts.astimezone(SHANGHAI).date().isoformat() if ts else None,
        "mode": _text(doc.get("mode")) or None,
        "batches": _count(quality.get("batches")),
        "workers": _count(quality.get("workers")),
        "scored": scored,
        "call_failed_batches": _count(quality.get("call_failed_batches")),
        "parse_failed_batches": _count(quality.get("parse_failed_batches")),
        "wall_s": _seconds(quality.get("wall_s")),
        "coverage": coverage,
        "batch_total": batch_total,
    }


# ── 纯函数：按北京自然日聚合 ────────────────────────────────────────────────

def _empty_day(day: str) -> dict:
    return {
        "date": day,
        "runs": 0,
        "batches": 0,
        "scored": 0,
        "batch_total": 0,
        "call_failed_batches": 0,
        "parse_failed_batches": 0,
        "_walls": [],
    }


def _problem_list(runs: int, with_quality: int, coverage_pct, scored: int,
                  batch_total: int, by_day: list[dict]) -> list[str]:
    """告警清单（顺序固定：整体 → 全 legacy → 按天升序）。

    - 整体覆盖率 < 90%：只在**不是单天**时给 —— 单天时按天那一行已经说过
      同一个数字，重复一遍只会把有限的展示名额（前 5 条）挤掉；
    - 一次质量字段都没有：观测没生效（或全是旧文档），报表看不到任何东西；
    - 某天 ``parse_failed_batches > 0``：整批被当作无舆情；
    - 某天 ``call_failed_batches > batches``：重试都没成功；
    - 某天覆盖率 < 90%。
    """
    problems: list[str] = []
    if with_quality == 0 and runs:
        problems.append(
            f"窗口内 {runs} 次运行都没有 news_quality 字段"
            f"（观测未生效，或全是旧文档）：本报表看不到任何质量数据。")
    if (len(by_day) != 1 and coverage_pct is not None
            and coverage_pct < COVERAGE_MIN_PCT):
        problems.append(
            f"整体覆盖率 {coverage_pct:.1f}% 低于 {COVERAGE_MIN_PCT:.0f}%"
            f"（{scored}/{batch_total} 只拿到研判，其余被当作无舆情）。")
    for row in by_day:
        day = row["date"]
        if row["parse_failed_batches"] > 0:
            problems.append(
                f"{day} 有 {row['parse_failed_batches']} 批解析失败"
                f"（模型没吐 JSON，整批被当作无舆情）。")
        if row["call_failed_batches"] > row["batches"]:
            problems.append(
                f"{day} 调用失败尝试 {row['call_failed_batches']} 次 > 批数 "
                f"{row['batches']}（重试也没成功，这几批没有研判结果）。")
        if (row["coverage_pct"] is not None
                and row["coverage_pct"] < COVERAGE_MIN_PCT):
            problems.append(
                f"{day} 覆盖率 {row['coverage_pct']:.1f}% 低于 "
                f"{COVERAGE_MIN_PCT:.0f}%（{row['scored']}/{row['batch_total']}）。")
    return problems


def summarize(rows, *, days: int = DEFAULT_DAYS, now=None) -> dict:
    """把 ``extract`` 出来的行按北京自然日聚合（纯函数，不碰 Mongo）。

    Args:
        rows: ``extract()`` 的返回值序列。``None`` 元素代表一条 legacy 文档
            （没有 ``news_quality``），只计入 ``runs`` / ``legacy``，因为它
            没有日期，进不了按天表；其他非 dict 元素直接跳过。
        days: 窗口天数（夹到 1–365），只用于标题与 ``window`` 标注。
        now: 窗口右端点；缺省当前时间。

    Returns:
        ``{"days", "window", "runs", "with_quality", "legacy", "batches",
        "scored", "batch_total", "call_failed_batches", "parse_failed_batches",
        "coverage_pct", "wall_p50", "by_day", "problems"}``：

        - ``coverage_pct``：**加权**覆盖率 —— ``sum(scored) / sum(batch_total)``
          （按天平均会把「只送了 5 只的小批」和「送了 50 只的大批」等同，
          正是这个指标最不该犯的错）；分母 0 时 ``None``；
        - ``wall_p50``：``wall_s`` 的中位数（1 位小数）；没有样本时 ``None``；
        - ``by_day``：``[{date, runs, batches, scored, batch_total,
          call_failed_batches, parse_failed_batches, coverage_pct,
          wall_p50}]``，日期升序；**只含有质量数据的日期**，不给没跑的日子
          补 0 行（「没跑」和「跑了但 0」必须能区分）；
        - ``problems``：告警文本列表，规则见 ``_problem_list``。

        **不做时间过滤**：窗口由 ``load_docs`` 负责（它已经按同一个北京零点
        截断过），``days`` / ``now`` 只用来标注窗口。这样纯函数可以直接吃
        固定夹具，不会因为「今天」变了而让旧测试失效。
    """
    days = _clamp_days(days)
    until = _now(now)
    since = _window_start(until, days)

    runs = 0
    with_quality = 0
    batches = 0
    scored = 0
    batch_total = 0
    call_failed = 0
    parse_failed = 0
    walls: list[float] = []
    buckets: dict[str, dict] = {}

    for row in rows or ():
        if row is None:            # extract() 对 legacy 文档返回 None
            runs += 1
            continue
        if not isinstance(row, dict):
            continue
        runs += 1
        with_quality += 1

        row_batches = _count(row.get("batches")) or 0
        row_scored = _count(row.get("scored")) or 0
        row_total = _count(row.get("batch_total"))
        if row_total is None:      # 手工构造的行可能只给 batch_sizes
            row_total = _sum_sizes(row.get("batch_sizes"))
        row_call_failed = _count(row.get("call_failed_batches")) or 0
        row_parse_failed = _count(row.get("parse_failed_batches")) or 0
        wall = _seconds(row.get("wall_s"))

        batches += row_batches
        scored += row_scored
        batch_total += row_total
        call_failed += row_call_failed
        parse_failed += row_parse_failed
        if wall is not None:
            walls.append(wall)

        day = _text(row.get("date"))
        if not day:                # 时间戳坏掉的行只进总计，不进按天表
            continue
        bucket = buckets.get(day)
        if bucket is None:
            bucket = buckets[day] = _empty_day(day)
        bucket["runs"] += 1
        bucket["batches"] += row_batches
        bucket["scored"] += row_scored
        bucket["batch_total"] += row_total
        bucket["call_failed_batches"] += row_call_failed
        bucket["parse_failed_batches"] += row_parse_failed
        if wall is not None:
            bucket["_walls"].append(wall)

    by_day: list[dict] = []
    for day in sorted(buckets):
        bucket = buckets[day]
        day_walls = bucket.pop("_walls")
        bucket["coverage_pct"] = _pct(bucket["scored"], bucket["batch_total"])
        bucket["wall_p50"] = _round1(_percentile(day_walls, 0.50))
        by_day.append(bucket)

    coverage_pct = _pct(scored, batch_total)
    return {
        "days": days,
        "window": {
            "since": since.astimezone(SHANGHAI).isoformat(timespec="seconds"),
            "until": until.astimezone(SHANGHAI).isoformat(timespec="seconds"),
        },
        "runs": runs,
        "with_quality": with_quality,
        "legacy": runs - with_quality,
        "batches": batches,
        "scored": scored,
        "batch_total": batch_total,
        "call_failed_batches": call_failed,
        "parse_failed_batches": parse_failed,
        "coverage_pct": coverage_pct,
        "wall_p50": _round1(_percentile(walls, 0.50)),
        "by_day": by_day,
        "problems": _problem_list(runs, with_quality, coverage_pct, scored,
                                  batch_total, by_day),
    }


# ── 纯函数：渲染 ───────────────────────────────────────────────────────────

def _int0(value) -> int:
    """展示用整数：``None`` / 脏值打 0（JSON 里仍保留 ``None``）。"""
    return _count(value) or 0


def _pct_text(value) -> str:
    """覆盖率展示：``90.0%``；``None``（没有分母）打 ``—``。"""
    return "—" if value is None else f"{float(value):.1f}%"


def _wall_text(value) -> str:
    """墙钟展示：``28.4s``；没有样本打 ``—``。"""
    return "—" if value is None else f"{float(value):.1f}s"


def _cover_text(scored, total, pct) -> str:
    """``覆盖 32/50（64.0%）``；分母为 0 时说明没有送研标的，而不是 ``0/0``。"""
    if not total:
        return "覆盖 —（无送研标的）"
    return f"覆盖 {_int0(scored)}/{_int0(total)}（{_pct_text(pct)}）"


def _total_line(data: dict) -> str:
    """窗口合计行：批 / 覆盖 / 失败 / 墙钟 p50。"""
    return (
        f"合计：批 {_int0(data.get('batches'))} / "
        f"{_cover_text(data.get('scored'), data.get('batch_total'), data.get('coverage_pct'))} / "
        f"解析失败 {_int0(data.get('parse_failed_batches'))} 批 / "
        f"调用失败 {_int0(data.get('call_failed_batches'))} 次 / "
        f"墙钟 p50 {_wall_text(data.get('wall_p50'))}")


def _day_line(row: dict) -> str:
    """按天表的一行：日期 / 运行数 / 批 / 覆盖 / 失败 / 墙钟。"""
    return (
        f"{_text(row.get('date')) or '—'}  "
        f"{_int0(row.get('runs'))} 次  "
        f"批 {_int0(row.get('batches'))}  "
        f"{_cover_text(row.get('scored'), row.get('batch_total'), row.get('coverage_pct'))}  "
        f"解析失败 {_int0(row.get('parse_failed_batches'))}  "
        f"调用失败 {_int0(row.get('call_failed_batches'))}  "
        f"墙钟 p50 {_wall_text(row.get('wall_p50'))}")


def render(summary) -> str:
    """把 ``summarize`` 的结果渲染成给人看的多行文本。

    行序：标题（近 N 天 / 运行 / 有质量字段 / legacy）→ 合计 → 每天一行 →
    legacy 与空窗口的说明（只在需要时出现）→ 告警段。

    告警段固定是最后一段：``problems`` 为空时是 ``告警：无``，否则是
    ``告警：N 条`` + 前 5 条 ``  - ...``，更多时补一行 ``…另有 N 条未显示``。
    """
    data = summary if isinstance(summary, dict) else {}
    days = _clamp_days(data.get("days"))
    runs = _int0(data.get("runs"))
    with_quality = _int0(data.get("with_quality"))
    legacy = _int0(data.get("legacy"))

    lines = [
        f"新闻研判质量（近 {days} 天）：运行 {runs} 次，"
        f"有质量字段 {with_quality} 次，legacy {legacy} 次",
        _total_line(data),
    ]

    rows = [row for row in data.get("by_day") or () if isinstance(row, dict)]
    if rows:
        lines.extend(_day_line(row) for row in rows)
    else:
        lines.append("（窗口内没有按天数据）")

    if legacy:
        lines.append(
            f"注意：{legacy} 次 legacy 运行没有 news_quality（旧文档或本轮没跑"
            f"研判），已计入上层计数；取不到日期，不进按天表。")
    if runs == 0:
        lines.append("注意：窗口内没有运行记录（选股可能没跑，或时间戳字段不匹配）。")

    problems = [text for text in data.get("problems") or () if text]
    if problems:
        lines.append(f"告警：{len(problems)} 条")
        lines.extend(f"  - {text}" for text in problems[:MAX_PROBLEMS_SHOWN])
        hidden = len(problems) - MAX_PROBLEMS_SHOWN
        if hidden > 0:
            lines.append(f"  …另有 {hidden} 条未显示")
    else:
        lines.append("告警：无")

    return "\n".join(lines)


# ── IO：读窗口内的文档 ──────────────────────────────────────────────────────

def _since_query(since: datetime) -> dict:
    """窗口下界的查询条件：``created_at``（规格口径）与 ``screened_at``（实际写入）。

    - ``created_at`` 按 UTC：字符串与 BSON ``datetime`` 两种边界都给（字符串
      格式一致时字典序等于时间序；历史文档可能是 datetime，只比较字符串会
      整类漏掉）；
    - ``screened_at`` 按北京墙钟：``screener`` 写的是 ``datetime.now()``，
      读回来是 naive ``datetime``（pymongo 按 UTC 编码，naive ↔ naive 比较
      仍然一致）；测试夹具里还出现过 ``"%Y-%m-%d %H:%M:%S"`` 字符串，同样给
      一条同格式的边界 —— 用 ISO 的 ``T`` 会让同一天的字符串文档全部漏掉。
    """
    local = since.astimezone(SHANGHAI)
    naive_local = local.replace(tzinfo=None)
    return {"$or": [
        {"created_at": {"$gte": since}},
        {"created_at": {"$gte": since.isoformat(timespec="milliseconds")}},
        {"screened_at": {"$gte": naive_local}},
        {"screened_at": {"$gte": naive_local.strftime("%Y-%m-%d %H:%M:%S")}},
    ]}


def load_docs(db, days: int = DEFAULT_DAYS, now=None) -> list[dict]:
    """读 ``screening_results`` 里最近 ``days`` 个北京自然日的文档。

    Args:
        db: Mongo 数据库对象，或等价假对象（支持
            ``db["screening_results"].find(query, projection=...)``）。
        days: 窗口天数，夹到 1–365。窗口下界是**北京零点**
            ``北京零点(now - days + 1)``，即含今天的 N 个自然日。
        now: 窗口右端点（``datetime`` 或 ISO 字符串），缺省当前 UTC 时间。

    Returns:
        文档列表，按 ``created_at``（缺则 ``screened_at``）升序；时间戳解析不
        出来、或早于窗口下界的文档被丢弃 —— 「连不上」和「没有运行」是两句
        话，所以 ``db is None`` 时抛 ``RuntimeError``，绝不返回空列表冒充
        「没数据」。
    """
    days = _clamp_days(days)
    until = _now(now)
    since = _window_start(until, days)
    if db is None:
        raise RuntimeError("db 为 None（MongoDB 不可用）")

    cursor = db[COLL].find(_since_query(since), projection=_PROJECTION)
    kept: list[tuple[datetime, dict]] = []
    for doc in cursor or ():
        if not isinstance(doc, dict):
            continue
        ts = _doc_ts(doc)
        if ts is None or ts < since:
            continue
        kept.append((ts, doc))
    kept.sort(key=lambda item: item[0])
    return [doc for _, doc in kept]


# ── CLI ────────────────────────────────────────────────────────────────────

class _ArgError(Exception):
    """argparse 的错误出口：让 ``main()`` 返回 2 而不是抛 ``SystemExit``。"""


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise _ArgError(message)


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="python -m backend.scripts.news_quality_report",
        description="新闻研判质量报表：按北京自然日汇总 summary.news_quality，"
                    "让「整批解析失败 → 当作无舆情」的静默降级看得见。"
                    "只读 screening_results。",
        epilog="示例：python -X utf8 -m backend.scripts.news_quality_report "
               "--days 7 --json news.json",
    )
    parser.add_argument(
        "--days", type=int, default=DEFAULT_DAYS, metavar="N",
        help=f"统计最近 N 天，{MIN_DAYS}-{MAX_DAYS}（默认 {DEFAULT_DAYS}；"
             f"越界按参数错退出 2）")
    parser.add_argument(
        "--json", default="", metavar="PATH",
        help="把汇总写成 JSON（结构与 summarize 一致；目录不存在按参数错退出 2）")
    parser.add_argument(
        "--quiet", action="store_true", help="只打一行总览")
    return parser


def _one_line(text: str) -> str:
    """压成一行：异常信息里的换行会把 stderr 的「一行中文」冲散。"""
    return " ".join(str(text).split())


def _fatal(message: str) -> int:
    """致命错误统一走这里：stderr 一行 ``[fatal] ...``，返回 2，不抛栈。"""
    print(f"[fatal] {_one_line(message)}", file=sys.stderr)
    return 2


def _json_path_problem(path: str) -> str | None:
    """``--json`` 目标路径的预检：目录存在、且不是目录本身。"""
    target = os.path.abspath(path)
    if os.path.isdir(target):
        return f"--json 指向的是目录：{path}"
    parent = os.path.dirname(target) or "."
    if not os.path.isdir(parent):
        return f"--json 的目录不存在：{parent}"
    return None


def _write_json(path: str, payload: dict) -> None:
    """写 UTF-8 JSON（无 BOM、行尾 ``\\n``，Windows 上不会被翻成 CRLF）。"""
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def _summary_line(summary: dict) -> str:
    """``--quiet`` 的一行总览。"""
    data = summary if isinstance(summary, dict) else {}
    problems = list(data.get("problems") or ())
    return (
        f"新闻研判质量｜近 {_clamp_days(data.get('days'))} 天："
        f"运行 {_int0(data.get('runs'))} 次"
        f" / 有质量字段 {_int0(data.get('with_quality'))} 次"
        f" / legacy {_int0(data.get('legacy'))} 次"
        f" / 覆盖 {_pct_text(data.get('coverage_pct'))}"
        f" / 解析失败 {_int0(data.get('parse_failed_batches'))} 批"
        f" / 告警 {len(problems)} 条")


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：返回退出码（0 成功 / 2 参数、路径、连接或读写失败）。"""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except _ArgError as exc:
        return _fatal(f"参数错误：{exc}")

    if not MIN_DAYS <= args.days <= MAX_DAYS:
        return _fatal(f"参数错误：--days 必须在 {MIN_DAYS}-{MAX_DAYS} 之间，"
                      f"收到 {args.days}")

    json_path = (args.json or "").strip()
    if json_path:
        problem = _json_path_problem(json_path)
        if problem:
            return _fatal(f"参数错误：{problem}")

    logging.basicConfig(level=logging.WARNING if args.quiet else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    # Mongo 连接延迟到这里：--help、纯函数单测、参数错都不该碰 pymongo。
    try:
        from backend.db import get_db
        db = get_db()
    except Exception as exc:              # noqa: BLE001 - 连接失败统一退出 2
        return _fatal(f"连接 Mongo 失败：{type(exc).__name__}: {exc}")
    if db is None:
        return _fatal("连接 Mongo 失败：get_db() 返回 None（MongoDB 不可用）")

    now = _now()
    try:
        docs = load_docs(db, args.days, now=now)
    except Exception as exc:              # noqa: BLE001 - 读库失败统一退出 2
        return _fatal(f"读取 {COLL} 失败：{type(exc).__name__}: {exc}")

    summary = summarize([extract(doc) for doc in docs],
                        days=args.days, now=now)

    # 先写 JSON 再打报表：写失败时 stdout 保持干净，不会出现「报表有了、
    # 数据没落盘」的半成品。
    if json_path:
        try:
            _write_json(json_path, summary)
        except OSError as exc:
            return _fatal(f"写不了 --json {json_path}：{exc}")

    if args.quiet:
        print(_summary_line(summary))
    else:
        print(render(summary))
        if json_path:
            print(f"JSON 已写入 {json_path}")

    logger.info("新闻研判质量报表：%d 次运行，窗口 %d 天",
                summary["runs"], summary["days"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
