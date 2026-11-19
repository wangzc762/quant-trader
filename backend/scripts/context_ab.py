"""上下文 A/B 实验 CLI：按天对比「带大盘档位」与「不带」两臂的持有/买入占比。

为什么需要它
------------
``analysis.fast_market_context=split`` 之后，同一批候选被按代码稳定分成两臂：
A 臂的 prompt 带「当前大盘档位」，B 臂不带。要回答「把档位塞给模型，它到底
更爱持有还是更爱买」，只能看两臂在同一自然日里的**占比差**——单看绝对条数会
被当天候选数带偏（A 臂 8 只、B 臂 2 只，绝对数没有可比性）。

分工（口径只有一份）
--------------------
分臂（``arm_of``）、动作归一（``action_of``）、逐日占比（``hold_share_diff`` /
``buy_share_diff``）、汇总（``summarize``）和版面（``format_report``）全部住在
``backend.engine.context_ab``；本文件只做**取数 + 窗口裁剪 + 输出形状 + 退出码**，
不重写任何口径。引擎 import 放在 :func:`_engine` 里惰性执行——并行开发期它可能
还没落盘，惰性之后参数校验 / 空数据 / 取数失败这些路径完全不依赖它。

行形状：``storage`` 的行只有 ``created_at``，引擎的 ``day_arm_counts`` 按
``row["day"]`` 分组；:func:`engine_rows` 在交出去之前用**同一个**归日函数补上
``day``（浅拷贝，不改原行），两处的「哪一天」因此不会漂移。

数据来源（只读）
----------------
``backend.storage.list_signals(limit=...)``（SQLite ``signals`` 表），一次读最近
``max(500, days*40)`` 条：一天大约几十条信号，40 是留余量后的经验系数，500 是
下限（信号稀疏的窗口也要有足够行可看）。

``--days N`` 只保留**最近 N 个有信号的自然日**——把行按 ``created_at`` 前 10 位
归日，取当天集合里最大的 N 个 day 值，其余行丢掉。没有日期（或日期认不出）的
行无法归日，一并丢弃。``--metric`` 选 ``hold_share_diff``（默认，持有占比）或
``buy_share_diff``（买入占比）；``--field`` 原样透传给引擎（``action`` 默认，
``raw_action`` 是规则改写之前的模型原判）。

``--json`` 的键序固定为 ``generated_at`` / ``days`` / ``metric`` / ``field`` /
``summary`` / ``points``：``generated_at`` 是北京时间（``+08:00``）秒级、同一进程
只采样一次；``points`` 就是引擎给的 diffs（原样）；``summary`` 是 ``summarize``
的返回再补一个 ``"metric"``。空数据时 ``points`` 为 ``[]``、``summary`` 只有
``{"metric": ...}``，提示走 stderr（不污染 JSON）。

退出码
------
0 正常（**含**一条两臂齐全的日子都没有——只打印一行「还没有两臂齐全的日子」）；
1 读数据失败 / 引擎不可用 / 计算、汇总或渲染失败（stderr 一行原因，不抛栈）；
2 参数不合法（``--days`` 不是 ≥1 的整数 / ``--metric`` / ``--field`` / argparse）。
"""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone

from backend import storage

#: 默认统计窗口（有信号的自然日数）。
DEFAULT_DAYS = 30
#: 每条信号的自然日数经验上界：多读 40 倍，免得 ``--days 30`` 只拿到 30 条。
ROWS_PER_DAY = 40
#: 扫描条数下限：再窄的窗口也要有足够行数可看。
MIN_SCAN_ROWS = 500
#: ``--days`` 的最小合法值。
MIN_DAYS = 1

#: 北京时间固定偏移（项目内不用 tzdata：容器里不保证有）。
SHANGHAI = timezone(timedelta(hours=8))

#: ``--metric`` 的合法值 → 引擎入口名（顺序即 ``--help`` 里的展示顺序）。
METRICS = {"hold": "hold_share_diff", "buy": "buy_share_diff"}
#: 占比口径的中文标签（只用于空数据提示）。
METRIC_LABELS = {"hold": "持有占比", "buy": "买入占比"}
#: ``--field`` 的合法值：引擎按它取动作列。
FIELDS = ("action", "raw_action")

#: 没有两臂齐全的日子时的正文（``--json`` 时走 stderr，不污染 JSON）。
EMPTY_TEXT = "还没有两臂齐全的日子"


# ── 纯函数：归日与窗口 ─────────────────────────────────────────────────────

def _loose_day(value) -> str | None:
    """宽松解析一个日期值：datetime / date / ISO 字符串（取前 10 位）。

    ``signals.created_at`` 是 ``TEXT``，生产写入形如 ``2026-11-19 08:52:00``；
    测试与旧数据里也可能出现 ``date`` / ``datetime``。认不出返回 None——
    不猜、不补零、不把「坏日期」洗成今天。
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


def _row_day(row) -> str | None:
    """信号行所属的自然日：``created_at`` 优先（DB 真形状），其次 ``day`` / ``date``。

    ``created_at`` 排第一与库里的列一致；后两个只有测试 / 回放数据才会带，
    留着是为了让「行已经被引擎加工过」的调用方也能直接喂进来。
    """
    if not isinstance(row, Mapping):
        return None
    for key in ("created_at", "day", "date"):
        day = _loose_day(row.get(key))
        if day is not None:
            return day
    return None


def signal_days(rows) -> list[str]:
    """行集合里出现过的自然日，按**降序**（最近的在前）。"""
    return sorted({day for day in (_row_day(row) for row in rows or ()) if day},
                  reverse=True)


def window_rows(rows, days: int) -> list:
    """只保留最近 ``days`` 个有信号的自然日的行（保持入参顺序）。

    ``days`` 先夹到 ≥1：调用方已经校验过参数，这里再兜一次，免得 ``[]``
    被当成「什么都不留」而把空数据提示打错方向。
    """
    keep = set(signal_days(rows)[:max(MIN_DAYS, int(days))])
    return [row for row in rows or () if _row_day(row) in keep]


def scan_limit(days: int) -> int:
    """``list_signals`` 的扫描条数：``days*40``，最少 500。"""
    return max(MIN_SCAN_ROWS, int(days) * ROWS_PER_DAY)


def engine_rows(rows) -> list[dict]:
    """交给引擎的行：显式补上 ``day``（浅拷贝，不改调用方的 row）。

    引擎的 ``day_arm_counts`` 只认 ``row["day"]``，而 ``storage.list_signals``
    返回的行只有 ``created_at``（``signals`` 表没有 day 列）。这里用**和窗口
    裁剪同一个** :func:`_row_day` 把日写进副本：两处口径不可能漂移，引擎拿到的
    分组也正好是 CLI 选中的那些天。已经带 ``day`` 的行得到的仍是同一个值。
    """
    result = []
    for row in rows:
        item = dict(row)
        item["day"] = _row_day(row)
        result.append(item)
    return result


# ── 纯函数：时间与输出形状 ─────────────────────────────────────────────────

def _now() -> datetime:
    """当前北京时间（整条流程只调一次，见 ``main``）。"""
    return datetime.now(SHANGHAI)


def _generated_at(now: datetime) -> str:
    """``--json`` 的 ``generated_at``：秒级、带 ``+08:00`` 偏移。"""
    return now.isoformat(timespec="seconds")


def build_payload(*, generated_at, days, metric, field, summary,
                  points) -> dict:
    """``--json`` 的唯一形状（键序固定，两次运行逐字节相同）。"""
    return {
        "generated_at": generated_at,
        "days": int(days),
        "metric": metric,
        "field": field,
        "summary": summary,
        "points": list(points or ()),
    }


def _print_json(payload) -> None:
    """``--json`` 的唯一输出口（``allow_nan=False``：合法 JSON 比沉默强）。"""
    print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))


def _print_text(text) -> None:
    """逐行打印引擎版面（不裁剪：版面口径归引擎，CLI 不再二次截断）。"""
    for line in str(text).splitlines():
        print(line)


def _note(message: str, json_mode: bool) -> None:
    """一行提示：文本模式走 stdout，``--json`` 走 stderr（别污染 JSON）。"""
    print(message, file=sys.stderr if json_mode else sys.stdout)


def _fail(message: str, code: int = 1) -> int:
    """stderr 一行原因 + 返回码；不抛栈。"""
    print(f"上下文 A/B：{message}", file=sys.stderr)
    return code


def _usage_error(parser, message: str) -> int:
    """参数错误：先打用法，再打一行原因，返回 2（与 argparse 的行为对齐）。"""
    parser.print_usage(sys.stderr)
    print(f"用法错误：{message}", file=sys.stderr)
    return 2


def _tolerant_streams() -> None:
    """把 stdout / stderr 的编码错误降级成替换字符（控制台代码页不认中文时）。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue                # StringIO / 管道包装：没有 reconfigure 就跳过
        try:
            reconfigure(errors="replace")
        except Exception:           # noqa: BLE001 - 编码设置失败不该影响报表
            pass


# ── 引擎（惰性 import；单测整只替换） ──────────────────────────────────────

def _engine():
    """惰性 import 引擎模块。

    为什么不在模块顶层 import：并行开发期另一个 worker 可能还没落盘
    ``backend/engine/context_ab.py``，顶层 import 会让本 CLI（以及它的单测）
    连 ``import`` 都过不去。惰性之后，参数校验、空数据这些路径完全不依赖引擎。
    """
    from backend.engine import context_ab

    return context_ab


def _require_engine(engine, metric: str) -> str | None:
    """校验本次真正用到的入口；缺哪个返回错误文案（不抛）。

    只查 ``--metric`` 选中的那个差异函数：引擎少了另一个口径的函数，
    不该拦住本次只跑 hold 的调用。
    """
    needed = (METRICS[metric], "summarize", "format_report")
    missing = [name for name in needed
               if not callable(getattr(engine, name, None))]
    if missing:
        return (f"引擎缺少 {', '.join(missing)}"
                "（契约见 backend/engine/context_ab.py）")
    return None


def _split_result(result) -> tuple[list, int]:
    """``(diffs, skipped_days)``；形状不对时抛 ValueError（调用方转 rc=1）。"""
    try:
        diffs, skipped = result
    except (TypeError, ValueError) as exc:
        raise ValueError("差异函数没有返回 (diffs, skipped_days) 二元组") from exc
    if not isinstance(diffs, (list, tuple)):
        raise ValueError("差异函数的 diffs 不是列表")
    try:
        skipped_days = int(skipped or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("差异函数的 skipped_days 不是整数") from exc
    return list(diffs), skipped_days


# ── CLI ────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    """构造命令行解析器（单独暴露给单测）。"""
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.context_ab",
        description="上下文 A/B：按自然日对比两臂的持有/买入占比差。",
        epilog="只读：只查 signals 表，不写库、不落盘。",
    )
    parser.add_argument(
        "--days", type=int, default=DEFAULT_DAYS, metavar="N",
        help=f"只保留最近 N 个有信号的自然日，默认 {DEFAULT_DAYS}（必须是 ≥1 的整数）",
    )
    parser.add_argument(
        "--metric", choices=tuple(METRICS), default="hold",
        help="对比口径：hold=持有占比（默认），buy=买入占比",
    )
    parser.add_argument(
        "--field", choices=FIELDS, default="action",
        help="透传给引擎的动作列，默认 action（raw_action=规则改写之前的原判）",
    )
    parser.add_argument(
        "--json", action="store_true",
        help="输出 JSON（键序固定，便于逐字节比对）",
    )
    return parser


def main(argv=None) -> int:
    """命令行入口；返回码见模块 docstring（0 / 1 / 2）。"""
    parser = build_parser()
    _tolerant_streams()               # 放在 parse_args 前：--help 也要能打印中文
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.days < MIN_DAYS:
        return _usage_error(
            parser, f"--days 必须是 ≥{MIN_DAYS} 的整数（收到 {args.days}）")

    now = _now()                      # 整条流程只采样一次（generated_at 同源）
    try:
        rows = list(storage.list_signals(limit=scan_limit(args.days)) or ())
    except Exception as exc:          # noqa: BLE001 - 取数失败 → rc=1，不抛栈
        return _fail(f"读取信号失败：{exc}", 1)

    windowed = window_rows(rows, args.days)
    if not windowed:                  # 没有可归日的信号：连引擎都不用 import
        return _empty_report(args, now=now)

    try:
        engine = _engine()
    except Exception as exc:          # noqa: BLE001 - ImportError / 语法错误都算不可用
        return _fail(
            f"引擎模块不可用（backend.engine.context_ab）：{exc}", 1)
    problem = _require_engine(engine, args.metric)
    if problem:
        return _fail(problem, 1)

    diff_fn = getattr(engine, METRICS[args.metric])
    try:
        diffs, skipped_days = _split_result(
            diff_fn(engine_rows(windowed), field=args.field))
    except Exception as exc:          # noqa: BLE001 - 计算失败 → rc=1，不抛栈
        return _fail(f"计算 A/B 差异失败：{exc}", 1)

    if not diffs:                     # 有信号但没有任何一天两臂齐全
        return _empty_report(args, now=now, engine=engine,
                             skipped_days=skipped_days)

    try:
        summary = engine.summarize(diffs, skipped_days,
                                   **_summarize_kwargs(engine))
    except Exception as exc:          # noqa: BLE001 - 汇总失败 → rc=1，不抛栈
        return _fail(f"汇总失败：{exc}", 1)
    if not isinstance(summary, Mapping):
        return _fail("汇总失败：summarize 没有返回字典", 1)
    summary = dict(summary)
    summary["metric"] = args.metric   # 口径随汇总一起传给版面 / JSON

    if args.json:
        payload = build_payload(generated_at=_generated_at(now), days=args.days,
                                metric=args.metric, field=args.field,
                                summary=summary, points=diffs)
        try:
            _print_json(payload)
        except (TypeError, ValueError) as exc:
            return _fail(f"JSON 序列化失败：{exc}", 1)
        return 0

    try:
        report = engine.format_report(diffs, summary)
    except Exception as exc:          # noqa: BLE001 - 渲染失败 → rc=1，不抛栈
        return _fail(f"渲染报告失败：{exc}", 1)
    _print_text(report)
    return 0


def _summarize_kwargs(engine) -> dict:
    """把引擎的「推荐读数天数」传进去，让 ready 与提示都按 20 天算。

    引擎 ``summarize`` 的 ``ready_days`` 默认等于 ``MIN_DAYS``（10 天）——那是
    「可以开始看」的闸门；我们预登记的**正式读数**是 20 天，所以这里显式传
    ``READY_DAYS``。老版本引擎没有这个常量时就不传，保持向后兼容。
    """
    value = getattr(engine, "READY_DAYS", None)
    try:
        days = int(value)
    except (TypeError, ValueError):
        return {}
    return {"ready_days": days} if days > 0 else {}


def _empty_summary(engine, args, skipped_days: int) -> dict:
    """没有可配对的交易日时的汇总：**键序与正常情况完全一致**（days=0）。

    这里的坑：第一版在空数据时把 ``summary`` 写成 ``{"metric": ...}``，键少了
    七个 —— 下游按 ``summary["days"]`` 读会 KeyError，而「没数据」恰恰是上线头
    几天最常见的分支。所以优先问引擎要（它知道自己该有哪些键），引擎不可用时
    退到这份同构的兜底。
    """
    if engine is not None:
        try:
            summary = engine.summarize([], int(skipped_days),
                                       **_summarize_kwargs(engine))
        except Exception:             # noqa: BLE001 - 兜底不该再抛
            summary = None
        if isinstance(summary, Mapping):
            out = dict(summary)
            out["metric"] = args.metric
            return out
    return {
        "metric": args.metric,
        "days": 0,
        "skipped_days": int(skipped_days),
        "mean_diff": None,
        "ci_low": None,
        "ci_high": None,
        "positive_days": 0,
        "ready": False,
        "verdict": "样本不足（0/10 天），不作结论",
    }


def _empty_report(args, *, now, engine=None, skipped_days: int = 0) -> int:
    """没有两臂齐全的日子：一行提示 + rc=0；``--json`` 仍给完整骨架。"""
    label = METRIC_LABELS.get(args.metric, args.metric)
    note = f"{EMPTY_TEXT}（最近 {args.days} 个有信号的自然日 · {label}）"
    if args.json:
        _note(note, True)
        payload = build_payload(generated_at=_generated_at(now), days=args.days,
                                metric=args.metric, field=args.field,
                                summary=_empty_summary(engine, args, skipped_days),
                                points=[])
        try:
            _print_json(payload)
        except (TypeError, ValueError) as exc:
            return _fail(f"JSON 序列化失败：{exc}", 1)
        return 0
    _note(note, False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
