"""推荐留痕 CLI：``screening_results`` → 逐日 × 逐标的 × 逐 horizon 的 JSONL。

为什么需要它
-----------
第 19 轮用一次性脚本发现「推荐清单没跑赢自己的候选池」，但一次性研究的结论
会随样本漂移。``screening_results`` 每天 08:52 落一份文档，这份流水本身就是
证据源：把它展开成「每天 × 每只候选 × 每个 horizon」的行、追加到 JSONL，
三个月后就能回答「这套推荐在真实时间轴上到底有没有超额」。

分工（口径只有一份）
--------------------
展开规则（入场 = 文档日收盘、出场 = 其后第 n 个交易日收盘、基准超额）全部住在
``backend.engine.recommendation_track``：``track_rows`` / ``append_track`` /
``summarize`` / ``format_summary``。本文件只做**取数 + 落盘 + 渲染**，不重写
任何口径。引擎是硬依赖，但 import 放在 :func:`_engine` 里惰性执行 —— 这样
单测可以在引擎模块还不存在时就把 CLI 全跑一遍（另一个 worker 正在写它）。

数据来源（全部只读）
--------------------
- 文档：Mongo ``screening_results``（``recommendation_review.load_documents``；
  惰性连库，单测一律打桩）。
- 个股 / 基准日线：``backend.engine.bar_store.load_bars``（只读；生产用
  ``QUANT_BARS_COLLECTION=daily_bars_frozen`` 指向冻结快照，读数才可横比）。

用法
----
    python -m backend.scripts.recommendation_track
    python -m backend.scripts.recommendation_track --start 2026-06-01 --end 2026-11-18
    python -m backend.scripts.recommendation_track --days 90 --append - --json
    python -m backend.scripts.recommendation_track --verbose --bench IDX000300
    python -m backend.scripts.recommendation_track --days 90 --by-type

``--by-type`` 按 ``instrument_type`` 再出一组小表（每组「行数 + 汇总表 +
超额中位数」）；组内样本不足的周期由引擎标 ``insufficient``，不在这里另做
裁剪。它需要引擎提供 ``group_rows``，老引擎会 rc=1 并说明缺哪个入口。

``--start`` 优先；没给 ``--start`` 才用 ``--days`` 往前推（``--days 30`` = 含
今天在内的 30 个自然日，即 ``start = today - 29 天``，与 ``audit_production``
的窗口口径一致）。``--days`` 无论是否被采用都做校验：``<= 0`` 一律 rc=2 ——
免得「写了但被忽略」的错值换个调用方式后突然生效。

``--json`` 的键序固定为 ``generated_at`` / ``start`` / ``end`` / ``docs`` /
``rows`` / ``summary``；``generated_at`` 是北京时间（``+08:00``）、秒级、同一
进程只采样一次。空窗口（没有文档 / 没有候选）时 ``rows`` 为 ``[]``、
``summary`` 为 ``{}``，提示走 stderr（不污染 JSON）。``--verbose`` 的逐日行
与落盘提示在 ``--json`` 时同样走 stderr，原因相同。

退出码
------
0 正常（**含**空窗口 / 文档里没有候选 / 基准取不到 —— 这些只打印一行提示）；
1 文档读取失败、引擎不可用、汇总失败、落盘失败；2 参数不合法（日期 /
``--days`` / ``--min-sample`` / ``--append`` 空串 / argparse）。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import unicodedata
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone

from backend.engine import bar_store
from backend.scripts.recommendation_review import display_width, load_documents

logger = logging.getLogger(__name__)

#: 生产筛选文档的集合名（只用在提示文案里；取数仍走 ``load_documents``）。
COLLECTION = "screening_results"
#: 没给 ``--start`` 时的默认窗口（自然日，含今天）。
DEFAULT_DAYS = 30
#: 默认基准（沪深300，同时充当交易日历）。
DEFAULT_BENCH = "IDX000300"
#: 透传给 ``summarize`` 的默认最小样本数。
DEFAULT_MIN_SAMPLE = 5
#: 默认留痕文件（相对 cwd；容器里 cwd=/app）。
DEFAULT_APPEND = "data/recommendation_track.jsonl"
#: ``--append`` 的特殊值：只计算不落盘。
NO_APPEND = "-"
#: 文本行宽上限（**显示列**，汉字算 2 列）。
LINE_WIDTH = 100

#: 北京时间固定偏移（项目内不用 tzdata：容器里不保证有）。
SHANGHAI = timezone(timedelta(hours=8))

#: 引擎必须提供的入口（缺一个就报清楚，别等到渲染时炸 AttributeError）。
ENGINE_API = ("track_rows", "append_track", "summarize", "format_summary")

#: 只有 ``--rebuild`` 才需要的入口（老引擎没有它也不该影响普通追加）。
REBUILD_API = ("merge_track",)

#: 只有 ``--by-type`` 才需要的入口（同上：老引擎照常跑，只是不支持分组）。
BY_TYPE_API = ("group_rows",)


# ── 纯函数：日期 ───────────────────────────────────────────────────────────

def parse_day(value) -> str | None:
    """严格解析 ``YYYY-MM-DD``；认不出返回 None（**不**猜、不补零、不截断）。

    为什么不用 ``date.fromisoformat`` 直接上：它会把 ``2026-6-1`` 也认成
    6 月 1 日，而命令行契约写的是 ``YYYY-MM-DD``。宽松解析会让「参数写错了」
    悄悄变成「跑了一个你没要的窗口」。
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) != 10:
        return None
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def _loose_day(value) -> str | None:
    """宽松版（只给**文档字段**用）：datetime 取日期，字符串取前 10 位。

    文档里的 ``date`` 是 ISO 字符串，``screened_at`` 是 BSON datetime，
    ``created_at``（旧文档才有）可能是带时间的字符串 —— 三种都要认。
    """
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        text = value.strip()
        if len(text) < 10:
            return None
        try:
            return date.fromisoformat(text[:10]).isoformat()
        except ValueError:
            return None
    return None


def doc_day(doc) -> str | None:
    """文档日：``date`` → ``screened_at`` → ``created_at``（只用于显示/计数）。

    生产文档由 ``screener._screening_doc_from_records`` 写入：``date`` 是
    ``date.today().isoformat()``，``screened_at`` 是 ``datetime.now()``，**没有**
    ``created_at``（``news_quality_report`` 的模块注释记着这件事）。这里仍把
    ``created_at`` 放在最后兜底，是为了兼容旧文档 / 其它写入路径。
    """
    if not isinstance(doc, Mapping):
        return None
    for key in ("date", "screened_at", "created_at"):
        day = _loose_day(doc.get(key))
        if day is not None:
            return day
    return None


def _now() -> datetime:
    """当前北京时间（整条流程只调一次，见 ``main``）。"""
    return datetime.now(SHANGHAI)


def _generated_at(now: datetime) -> str:
    """``--json`` 的 ``generated_at``：秒级、带 ``+08:00`` 偏移。"""
    return now.isoformat(timespec="seconds")


# ── 纯函数：``load_bars`` → ``(dates, closes)`` ────────────────────────────

def _is_date_seq(value) -> bool:
    """一串「日期」（ISO 字符串 / date / datetime）——用来把二元组和行列表分开。"""
    if not isinstance(value, (list, tuple)) or not value:
        return False
    return all(isinstance(item, (str, date, datetime)) for item in value)


def _frame_pairs(frame):
    """把 ``load_bars`` 的返回值摊成 ``[(date, close), ...]``；认不出返回 None。

    认三种输入：DataFrame（``date`` / ``close`` 两列）、行列表
    （``[{"date", "close"}]`` 或 ``[[date, close]]``）、已经是
    ``(dates, closes)`` 的二元组。其余一律 None —— 猜形状只会把坏数据洗成
    正常读数。
    """
    if frame is None:
        return None
    if hasattr(frame, "empty"):                 # DataFrame 或等价物
        if getattr(frame, "empty", True):
            return None
        getter = getattr(frame, "get", None)
        if not callable(getter):
            return None
        try:
            raw_days, raw_closes = getter("date"), getter("close")
        except Exception:                       # noqa: BLE001 - 形状不对就降级
            return None
        if raw_days is None or raw_closes is None:
            return None
        try:
            return list(zip(list(raw_days), list(raw_closes)))
        except TypeError:
            return None
    if (isinstance(frame, tuple) and len(frame) == 2
            and _is_date_seq(frame[0])
            and isinstance(frame[1], (list, tuple))):
        return list(zip(list(frame[0]), list(frame[1])))
    if isinstance(frame, (list, tuple)):
        pairs = []
        for row in frame:
            if isinstance(row, Mapping):
                pairs.append((row.get("date"), row.get("close")))
            elif isinstance(row, (list, tuple)) and len(row) >= 2:
                pairs.append((row[0], row[1]))
            else:
                return None
        return pairs
    return None


def to_series(frame) -> tuple[list[str], list | None] | None:
    """``load_bars`` 的返回值 → ``(dates, closes)``；取不到返回 None。

    日期按升序重排，认不出的日期直接丢掉 —— 它进不了交易日历，留在序列里
    只会让引擎把「第 n 个交易日」算错位。收盘价原样透传（None / NaN 由引擎
    按缺价处理，这里不替它编数）。
    """
    pairs = _frame_pairs(frame)
    if pairs is None:
        return None
    kept = []
    for raw_day, raw_close in pairs:
        day = _loose_day(raw_day)
        if day is not None:
            kept.append((day, raw_close))
    if not kept:
        return None
    kept.sort(key=lambda item: item[0])
    return [day for day, _ in kept], [close for _, close in kept]


def build_series_for():
    """返回 ``code -> (dates, closes) | None`` 的只读取数器（带缓存）。

    取数异常一律降级成 None：引擎会输出 ``ret_pct=None`` 的行，而不是让单只
    标的的 Mongo 抖动把整份留痕打崩。缓存是必须的 —— 30 份文档 × 15 只候选
    里同一只标的会被反复问到，不去重就是几百次重复查询。
    """
    cache: dict[str, tuple[list[str], list | None] | None] = {}

    def series_for(code):
        key = "" if code is None else str(code).strip()
        if not key:
            return None
        if key in cache:
            return cache[key]
        try:
            frame = bar_store.load_bars(key)
        except Exception as exc:                # noqa: BLE001 - 单只失败只降级
            logger.warning("读取 %s 日线失败：%s", key, exc)
            frame = None
        series = to_series(frame)
        cache[key] = series
        return series

    return series_for


# ── 纯函数：逐份文档展开 ───────────────────────────────────────────────────

def candidates_of(doc) -> list:
    """文档里的候选列表；不是 list / tuple 就当空池（不猜、不从 summary 凑）。"""
    raw = doc.get("candidates") if isinstance(doc, Mapping) else None
    return list(raw) if isinstance(raw, (list, tuple)) else []


def track_documents(docs, *, track_rows, series_for, bench_series=None):
    """逐份文档调 ``track_rows``，返回 ``(rows, per_doc)``。

    ``per_doc`` 是 ``[{"day", "candidates", "rows", "failed"}]``（顺序同入参），
    ``--verbose`` 直接渲染它。单份文档坏掉只记 warning 并跳过：一天的数据形状
    变了，不该让整条留痕链断掉 —— 但 ``failed`` 会记下来，``--verbose`` 里
    看得见，不会悄悄少一天。
    """
    rows: list[dict] = []
    per_doc: list[dict] = []
    for doc in docs or ():
        day = doc_day(doc)
        candidates = candidates_of(doc)
        produced: list[dict] = []
        failed = False
        try:
            produced = list(track_rows(doc, series_for=series_for,
                                       bench_series=bench_series) or ())
        except Exception as exc:                # noqa: BLE001 - 单日坏数据不拖垮整表
            logger.warning("展开 %s 失败，跳过这份文档：%s", day or "?", exc)
            failed = True
        rows.extend(produced)
        per_doc.append({"day": day, "candidates": len(candidates),
                        "rows": len(produced), "failed": failed})
    return rows, per_doc


def format_verbose(per_doc) -> list[str]:
    """``--verbose`` 的逐日行：每天一行「候选 N 只 → 行 M 行」。"""
    lines = []
    for item in per_doc or ():
        entry = item if isinstance(item, Mapping) else {}
        day = entry.get("day") or "-"
        line = (f"{day}  候选 {int(entry.get('candidates') or 0):>3} 只"
                f"  →  {int(entry.get('rows') or 0):>4} 行")
        if entry.get("failed"):
            line += "  （展开失败，已跳过）"
        lines.append(line)
    return lines


# ── 纯函数：输出形状 ───────────────────────────────────────────────────────

def build_payload(*, generated_at, start, end, docs, rows, summary,
                  by_type=None) -> dict:
    """``--json`` 的唯一形状（键序固定，两次运行逐字节相同）。

    ``by_type`` 只在 ``--by-type`` 时给出：为 ``None`` 就**不落这个键**，
    保证老调用的输出逐字节不变。
    """
    payload = {
        "generated_at": generated_at,
        "start": start,
        "end": end,
        "docs": int(docs),
        "rows": list(rows or ()),
        "summary": summary,
    }
    if by_type is not None:
        payload["by_type"] = by_type
    return payload


def _clip(text: str, width: int = LINE_WIDTH) -> str:
    """按**显示列**截到 ``width`` 列；真截断时用 ``…`` 收尾（截后仍 <= width）。"""
    text = str(text)
    if display_width(text) <= width:
        return text
    if width <= 0:
        return ""
    kept: list[str] = []
    used = 0
    for char in text:
        size = 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        if used + size > width - 1:
            break
        kept.append(char)
        used += size
    return "".join(kept) + "…"


def _emit(lines) -> None:
    """逐行打到 stdout，每行按显示宽度截到 ``LINE_WIDTH``（契约：<= 100 列）。"""
    for line in lines or ():
        for part in (str(line).splitlines() or [""]):
            print(_clip(part))


def _note(message: str, json_mode: bool) -> None:
    """一行提示：文本模式走 stdout，``--json`` 走 stderr（别污染 JSON）。"""
    print(_clip(message), file=sys.stderr if json_mode else sys.stdout)


def _fail(message: str, code: int) -> int:
    """stderr 一行原因 + 返回码；不抛栈（同样按 100 列截断）。"""
    print(_clip(f"推荐留痕：{message}"), file=sys.stderr)
    return code


def _print_json(payload) -> None:
    """``--json`` 的唯一输出口（``allow_nan=False``：合法 JSON 比沉默强）。"""
    print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))


def _tolerant_streams() -> None:
    """把 stdout / stderr 的编码错误降级成替换字符（控制台代码页不认中文时）。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue                # StringIO / 管道包装：没有 reconfigure 就跳过
        try:
            reconfigure(errors="replace")
        except Exception:           # noqa: BLE001 - 编码设置失败不该影响留痕
            pass


# ── 引擎（惰性 import；单测整只替换） ──────────────────────────────────────

def _engine():
    """惰性 import 引擎模块。

    为什么不在模块顶层 import：并行开发期另一个 worker 可能还没落盘
    ``backend/engine/recommendation_track.py``，顶层 import 会让本 CLI（以及
    它的单测）连 ``import`` 都过不去。惰性之后，参数校验、空窗口这些路径
    完全不依赖引擎。
    """
    from backend.engine import recommendation_track

    return recommendation_track


def _require_engine(engine) -> str | None:
    """校验引擎提供契约里的四个入口；缺哪个返回错误文案（不抛）。"""
    missing = [name for name in ENGINE_API
               if not callable(getattr(engine, name, None))]
    if missing:
        return (f"引擎缺少 {', '.join(missing)}"
                "（契约见 backend/engine/recommendation_track.py）")
    return None


# ── CLI ────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    """构造命令行解析器（单独暴露给单测）。"""
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.recommendation_track",
        description="推荐留痕：把 screening_results 展开成逐日 × 逐标的 × 逐 horizon 的行并追加 JSONL。",
        epilog="只读 + append-only：不改库里的文档，只在 --append 指定的 JSONL 末尾追加新行。",
    )
    parser.add_argument("--start", metavar="YYYY-MM-DD",
                        help="起始日（含）；默认由 --days 往前推")
    parser.add_argument("--end", metavar="YYYY-MM-DD",
                        help="结束日（含）；默认今天（北京时间）")
    parser.add_argument(
        "--days", type=int, default=DEFAULT_DAYS, metavar="N",
        help=f"没有 --start 时用：最近 N 个自然日（含今天），默认 {DEFAULT_DAYS}",
    )
    parser.add_argument(
        "--append", default=DEFAULT_APPEND, metavar="PATH",
        help=f"把新行追加到该 JSONL，默认 {DEFAULT_APPEND}；\"-\" = 只计算不落盘",
    )
    parser.add_argument(
        "--rebuild", action="store_true",
        help="整份重写台账（按主键覆盖，把「当时还没到期」的 None 补成真实收益；"
             "已测出的收益不会被 None 冲掉）",
    )
    parser.add_argument(
        "--bench", default=DEFAULT_BENCH, metavar="CODE",
        help=f"基准代码，默认 {DEFAULT_BENCH}",
    )
    parser.add_argument(
        "--min-sample", type=int, default=DEFAULT_MIN_SAMPLE, metavar="N",
        help=f"透传给 summarize 的最小样本数，默认 {DEFAULT_MIN_SAMPLE}",
    )
    parser.add_argument(
        "--by-type", action="store_true",
        help="按 instrument_type 分组，每组单独一张汇总表（样本少的组只报有数据的周期）",
    )
    parser.add_argument("--json", action="store_true",
                        help="输出 JSON（键序固定，便于逐字节比对）")
    parser.add_argument("--verbose", action="store_true",
                        help="逐行打印每天取到多少候选")
    return parser


def _resolve_window(args, today: date) -> tuple[str, str] | str:
    """解析 ``--start`` / ``--end`` / ``--days``；返回 ``(start, end)`` 或错误文案。

    ``--start`` 优先，``--days`` 只做兜底；但 ``--days`` **无论是否被采用**都
    校验（见模块 docstring）。
    """
    start_arg = None
    if args.start is not None:
        start_arg = parse_day(args.start)
        if start_arg is None:
            return "--start 必须是 YYYY-MM-DD"
    end_arg = None
    if args.end is not None:
        end_arg = parse_day(args.end)
        if end_arg is None:
            return "--end 必须是 YYYY-MM-DD"
    if args.days <= 0:
        return "--days 必须是正整数"
    if args.min_sample <= 0:
        return "--min-sample 必须是正整数"
    if args.append != NO_APPEND and not str(args.append).strip():
        return "--append 不能是空串（只计算请传 \"-\"）"

    end = end_arg or today.isoformat()
    start = start_arg or (today - timedelta(days=args.days - 1)).isoformat()
    if start > end:
        return "--start 不能晚于 --end"
    return start, end


def _span_days(start: str, end: str) -> int:
    """窗口覆盖多少个自然日（含两端）。"""
    return (date.fromisoformat(end) - date.fromisoformat(start)).days + 1


def _median_line(engine, summary) -> str:
    """超额中位数那一行；老引擎没有该入口时返回空串（少一行，不算失败）。"""
    render = getattr(engine, "format_median_excess_line", None)
    if not callable(render):
        return ""
    try:
        return str(render(summary) or "")
    except Exception:                 # noqa: BLE001 - 纯展示，不该让命令失败
        return ""


def group_by_type(engine, rows, *, min_sample: int):
    """``--by-type`` 的正文：返回 ``(blocks, by_type, error)``。

    每个类型一块：``【etf_sector】3330 行`` + 一张汇总表 +（可选）超额中位数行。
    ``error`` 非 None 时调用方以 rc=1 退出，且 ``blocks``/``by_type`` 都为空 ——
    不把半截输出混进结果。分组顺序由引擎决定（组名升序，``unknown`` 最后）。
    """
    missing = [name for name in BY_TYPE_API
               if not callable(getattr(engine, name, None))]
    if missing:
        return [], {}, (f"引擎缺少 {', '.join(missing)}"
                        "（--by-type 需要它按 instrument_type 分组）")
    try:
        groups = engine.group_rows(rows)
    except Exception as exc:          # noqa: BLE001 - 分组失败 → rc=1，不抛栈
        return [], {}, f"按类型分组失败：{exc}"
    if not isinstance(groups, Mapping):
        return [], {}, "按类型分组失败：group_rows 没有返回映射"

    blocks: list[str] = []
    by_type: dict = {}
    for name, group in groups.items():
        items = list(group or ())
        try:
            summary = engine.summarize(items, min_sample=min_sample)
        except Exception as exc:      # noqa: BLE001 - 单个分组失败就算整体失败
            return [], {}, f"{name} 分组汇总失败：{exc}"
        try:
            table = str(engine.format_summary(summary))
        except Exception as exc:      # noqa: BLE001
            return [], {}, f"{name} 分组渲染失败：{exc}"
        key = str(name)
        by_type[key] = summary
        blocks.append(f"【{key}】{len(items)} 行")
        blocks.append(table)
        line = _median_line(engine, summary)
        if line:
            blocks.append(line)
    return blocks, by_type, None


def main(argv=None) -> int:
    """命令行入口；返回码见模块 docstring（0 / 1 / 2）。"""
    parser = build_parser()
    _tolerant_streams()               # 放在 parse_args 前：--help 也要能打印中文
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    now = _now()                      # 整条流程只采样一次（generated_at / today 同源）
    window = _resolve_window(args, now.date())
    if isinstance(window, str):
        return _fail(window, 2)
    start, end = window

    try:
        engine = _engine()
    except Exception as exc:          # noqa: BLE001 - ImportError / 语法错误都算不可用
        return _fail(
            f"引擎模块不可用（backend.engine.recommendation_track）：{exc}", 1)
    problem = _require_engine(engine)
    if problem:
        return _fail(problem, 1)
    if getattr(args, "rebuild", False):
        missing = [name for name in REBUILD_API
                   if not callable(getattr(engine, name, None))]
        if missing:
            return _fail(
                f"引擎缺少 {', '.join(missing)}（--rebuild 需要它整份重写台账）", 1)

    try:
        docs = list(load_documents(start=start, end=end) or ())
    except Exception as exc:          # noqa: BLE001 - 取数失败 → rc=1，不抛栈
        return _fail(f"读取 {COLLECTION} 失败：{exc}", 1)

    if not docs:                      # 空窗口：连 K 线都不用读
        return _empty_report(args, now=now, start=start, end=end, docs=docs,
                             candidates=0)

    series_for = build_series_for()
    bench_series = series_for(args.bench)
    rows, per_doc = track_documents(
        docs, track_rows=engine.track_rows, series_for=series_for,
        bench_series=bench_series)
    candidates = sum(item["candidates"] for item in per_doc)

    if not rows:
        return _empty_report(args, now=now, start=start, end=end, docs=docs,
                             candidates=candidates)

    try:
        summary = engine.summarize(rows, min_sample=args.min_sample)
    except Exception as exc:          # noqa: BLE001 - 汇总失败 → rc=1，不抛栈
        return _fail(f"汇总失败：{exc}", 1)

    type_blocks: list[str] = []
    by_type = None
    if getattr(args, "by_type", False):
        # 先算分组再落盘：标志打错时不该留半份台账在磁盘上。
        type_blocks, by_type, type_error = group_by_type(
            engine, rows, min_sample=args.min_sample)
        if type_error:
            return _fail(type_error, 1)

    append_text = _append_rows(engine, args.append, rows,
                               rebuild=bool(getattr(args, "rebuild", False)))
    if isinstance(append_text, int):
        return append_text            # 落盘失败时的返回码

    notes: list[str] = []
    if bench_series is None:
        notes.append(f"提示：基准 {args.bench} 取不到 K 线，超额列按 n/a 输出")
    commentary = notes + (format_verbose(per_doc) if args.verbose else [])
    if append_text:
        commentary.append(append_text)

    if args.json:
        for line in commentary:
            _note(line, True)
        payload = build_payload(generated_at=_generated_at(now), start=start,
                                end=end, docs=len(docs), rows=rows,
                                summary=summary, by_type=by_type)
        try:
            _print_json(payload)
        except (TypeError, ValueError) as exc:
            return _fail(f"JSON 序列化失败：{exc}", 1)
        return 0

    try:
        summary_text = str(engine.format_summary(summary))
    except Exception as exc:          # noqa: BLE001 - 渲染失败 → rc=1，不抛栈
        return _fail(f"渲染汇总失败：{exc}", 1)

    _emit([f"推荐留痕 {start} ~ {end}（{_span_days(start, end)} 个自然日）",
           f"文档 {len(docs)} 份、候选 {candidates} 只 → 行 {len(rows)} 行"]
          + commentary + [summary_text]
          + ([""] + type_blocks if type_blocks else []))
    return 0


def _append_rows(engine, path: str, rows, *, rebuild: bool = False) -> str | int:
    """落盘（``--append -`` 时只返回一行说明）；失败返回 rc=1。

    ``rebuild=True`` 走 ``merge_track``：允许覆盖，把「当时还没有的收益」补回来，
    规则见 `backend/engine/recommendation_track.py` 的 ``merge_track``。
    """
    if path == NO_APPEND:
        return f"--append -：只计算不落盘（{len(rows)} 行未写入）"
    try:
        parent = os.path.dirname(path) or "."
        os.makedirs(parent, exist_ok=True)
        if rebuild:
            stats = engine.merge_track(path, rows)
        else:
            stats = None
            appended = int(engine.append_track(path, rows))
    except Exception as exc:          # noqa: BLE001 - 落盘失败 → rc=1，不抛栈
        verb = "重建" if rebuild else "追加"
        return _fail(f"{verb} {path} 失败：{exc}", 1)
    if rebuild:
        data = stats if isinstance(stats, Mapping) else {}
        total = int(data.get("total", 0) or 0)
        return (f"重建：新增 {int(data.get('added', 0) or 0)} 行、"
                f"覆盖 {int(data.get('updated', 0) or 0)} 行、"
                f"保留 {int(data.get('kept', 0) or 0)} 行（已测出的收益不被 None 冲掉）"
                f"→ {path}（合计 {total} 行）")
    if appended == 0:
        return f"落盘：0 行新增（主键 (day, code, horizon) 已存在，同日重跑幂等）→ {path}"
    return f"落盘：新增 {appended} 行 → {path}"


def _empty_report(args, *, now, start, end, docs, candidates) -> int:
    """空窗口 / 无候选：一行提示 + rc=0；``--json`` 仍给完整骨架。"""
    if not docs:
        reason = f"{start} ~ {end} 没有 {COLLECTION} 文档"
    elif candidates == 0:
        reason = f"{start} ~ {end} 的 {len(docs)} 份文档里都没有候选"
    else:
        reason = (f"{start} ~ {end} 的 {len(docs)} 份文档、{candidates} 只候选"
                  "都没有可跟踪的行")
    note = f"{reason}；没有可留痕的行"
    if args.json:
        _note(note, True)
        payload = build_payload(generated_at=_generated_at(now), start=start,
                                end=end, docs=len(docs), rows=[], summary={})
        try:
            _print_json(payload)
        except (TypeError, ValueError) as exc:
            return _fail(f"JSON 序列化失败：{exc}", 1)
        return 0
    _emit([note])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
