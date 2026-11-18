"""「离买入还差」历史留痕的只读报表（``data/regime_gap_history.jsonl``）。

为什么需要这个脚本
------------------
``job_defs._gap_history_append()`` 每天把当天的「离买入还差」追加一行到 JSONL。
日报里那一行只是快照：没有序列就回答不了「缺口在收窄还是扩大」「这一轮防御
持续了几天」「最近一次转成可以买是哪天」。本脚本只做**读取 / 排序 / 渲染**，
不重算任何档位，也不写文件（``--json`` 打到 stdout，重定向由调用方决定）。

渲染口径只有一份
----------------
表格与趋势句的实现都住在 ``backend.engine.regime_gap_history``：
:func:`~backend.engine.regime_gap_history.render_table`、
:func:`~backend.engine.regime_gap_history.trend_sentence`、``row_cells`` /
``signed_cell`` / ``display_width``。本文件不再留第二份文案 —— 两处各写一遍，
改一处忘一处是迟早的事。代价是这个模块成了**硬依赖**：它缺席时本脚本连渲染
都没有实现，所以不再用 try/except 把 import 吞掉（吞掉只会把「模块不在」变成
更难查的 NameError）。留痕模块已是同仓库常驻代码，删除它属于另一件事。

两处渲染的**字节并不相同，也不该相同**：留痕表按内容自适应列宽（前五列封顶、
总宽 ≤100 列、全左对齐），本报表用固定列宽 + 数字右对齐（94 列），这样多天
输出才能上下对齐。差别以参数形式传给共用渲染器（``widths`` / ``limits`` /
``aligns``），不强行统一 —— 统一任何一侧都会改掉那一侧的每一行字节。

保留的是**读取兜底**：``load_history()`` 在 ``gh`` 缺席（测试会 ``patch`` 成
``None``）、没有 ``load_history``、返回值形状不对或它自己抛异常时，仍退回
:func:`_load_fallback` 自己读 JSONL。这条独立能力与渲染无关，口径逐条对齐：

* 按 ``day`` 升序；
* 同一天只留一行，**后出现的覆盖先出现的**（并发重跑时最后一次写入才代表
  当前口径）；
* 空行 / 只有空白的行**不算坏行**，直接跳过不计数；
* 坏行 = JSON 解析失败、顶层不是对象、``day`` 不是合法的 ``YYYY-MM-DD``：
  跳过并计数，绝不抛异常；
* 读回来的每一行都归一成 :data:`RECORD_KEYS`（缺键补 ``None``、``line``
  补空串、多余键丢掉），这样 ``--json`` 的 ``rows`` 不随依赖是否在场变形；
* 读文件用 ``utf-8`` + ``errors="replace"``：坏字节让该行 JSON 解析失败，
  会计成坏行，而不是把整份报表打崩（模块自己会抛解码异常，那种情况由
  :func:`load_history` 接住再走自读路径）。

``--days`` 在本文件里**读完再切片**，不传给 ``load_history(limit=...)``：
``limit`` 如果让上游提前停止读取，「跳过 M 行」就只统计了尾部一段，同一个
文件会因 ``--days`` 不同而报出不同的坏行数。本脚本的标题始终是
「N 行（展示）/ M 行（整份文件里的坏行）」。

趋势与转档
----------
``summary.trend`` 与 ``format_history()`` 末尾那句由同一个
:func:`~backend.engine.regime_gap_history.trend_sentence` 生成，逐字节相同
（最近 3 行、按 回撤→均线→宽度 的优先级挑第一个有两期以上数字的缺口）。
差别只在放置：留痕表把它接在表格末尾，``--json`` 放进 ``summary.trend``，
文本模式不重复渲染 —— 同一句话在一份报表里出现两次，只会让人以为数不同。

用法::

    python -m backend.scripts.regime_gap_report
    python -m backend.scripts.regime_gap_report --path data/regime_gap_history.jsonl
    python -m backend.scripts.regime_gap_report --days 20
    python -m backend.scripts.regime_gap_report --json

退出码：0 正常（含空文件）；1 文件不存在 / 读不了；2 参数错
（``--days`` 非正整数、``--path`` 是目录、argparse 解析失败）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

# 渲染与字段归一只有一份实现，住在留痕模块里（见模块 docstring 的
# 「渲染口径只有一份」）。这里直接 import，不再 try/except 兜住 —— 吞掉
# ImportError 只会把「模块不在」变成渲染时才炸的 NameError。
from backend.engine import regime_gap_history as gh
from backend.engine.regime_gap_history import (
    COLUMNS,
    EMPTY_TEXT,
    MISSING_CELL,
    RECORD_KEYS,
    conclusion_cell,
    day_key,
    display_width,
    normalise_record,
    row_cells,
    signed_cell,
    trend_sentence,
)
from backend.engine.regime_gap_history import render_table as _render_table

#: 留痕文件缺省路径（相对 cwd；容器里 cwd=/app）。
DEFAULT_PATH = "data/regime_gap_history.jsonl"

#: 各列展示宽度（非 ASCII 字符算 2 列）。合计 84 + 5 个两空格间距 = 94 列，
#: 低于 100 列上限；「结论」列由共用渲染器截断，防止 ``line`` 过长把整张表
#: 撑爆终端。
COLUMN_WIDTHS = (10, 6, 8, 8, 8, 44)

#: 列间隔两个空格（与留痕表一致，即 ``regime_gap_history._SEPARATOR``）。
COLUMN_GAP = 2

#: 每列对齐方式：数字列右对齐，多天输出才能上下对齐（留痕表是全左对齐）。
_COLUMN_ALIGN = ("left", "left", "right", "right", "right", "left")


# ── 纯函数：字段读取（归一化在 regime_gap_history.normalise_record） ────────

def _field(record: object, key: str):
    """取一行的字段；非 dict 一律当没有这个字段（坏行不该让渲染抛异常）。"""
    return record.get(key) if isinstance(record, dict) else None


def _day_of(record: object) -> str:
    """行里的合法日期；没有 / 不合法返回空串（归一化用共用 :func:`day_key`）。"""
    return day_key(_field(record, "day"))


def _is_blocked(record: object) -> bool | None:
    """这一行是不是防御档；无法判断时返回 None（不猜「可以买」）。

    优先信显式的 ``blocked``；没有就看 ``regime == "防御"`` 与
    ``allow_buy is False``（与 ``regime_gap.resume_conditions`` 同构）。
    非防御的档位名视为可买，其余情况（三个字段都缺）保持未知。
    """
    flag = _field(record, "blocked")
    if isinstance(flag, bool):
        return flag
    regime = _field(record, "regime")
    if isinstance(regime, str) and regime.strip() == "防御":
        return True
    if _field(record, "allow_buy") is False:
        return True
    if _field(record, "allow_buy") is True:
        return False
    if isinstance(regime, str) and regime.strip():
        return False
    return None


# ── 读取：优先用留痕模块，缺席时自读 ──────────────────────────────────────

def _load_fallback(path) -> tuple[list[dict], int]:
    """自己读 JSONL，口径逐条对齐 ``regime_gap_history.load_history``。

    文件不存在返回 ``([], 0)``：没有文件不是「坏数据」；CLI 在调用前已经
    用 ``os.path.exists`` 区分了「不存在」（rc=1）和「空文件」（rc=0）。
    """
    try:
        handle = open(  # noqa: SIM115 - 下面用 with 关闭
            os.fspath(path), "r", encoding="utf-8", errors="replace"
        )
    except FileNotFoundError:
        return [], 0

    by_day: dict[str, dict] = {}
    skipped = 0
    with handle:
        for line in handle:
            if not line.strip():
                # 空行不是坏行：与模块一致，不计入 skipped。
                continue
            try:
                payload = json.loads(line)
            except (TypeError, ValueError):
                skipped += 1
                continue
            if not isinstance(payload, dict):
                skipped += 1
                continue
            day = day_key(payload.get("day"))
            if not day:
                skipped += 1
                continue
            # 同一天后出现的覆盖先出现的；排序放在最后，与文件顺序无关。
            by_day[day] = normalise_record(payload)

    return [by_day[day] for day in sorted(by_day)], skipped


def load_history(path) -> tuple[list[dict], int]:
    """读全量历史，返回 ``(rows, skipped)``。

    依赖模块可用时直接调 ``gh.load_history(path)``；模块缺席、没有该入口、
    返回值形状不对或调用抛异常，都退回 :func:`_load_fallback`。**不传
    ``limit``**：``--days`` 由本文件在读取之后切片，保证坏行计数始终针对整份
    文件，不随展示窗口变化。
    """
    loader = getattr(gh, "load_history", None) if gh is not None else None
    if callable(loader):
        try:
            result = loader(path)
            rows, skipped = result
            if (isinstance(rows, list)
                    and isinstance(skipped, int)
                    and not isinstance(skipped, bool)):
                return list(rows), int(skipped)
        except Exception:  # noqa: BLE001 - 依赖半成品 / 读失败 → 自读兜底
            pass
    return _load_fallback(path)


def _tail(rows, days) -> list[dict]:
    """按 ``--days`` 取最近 N 行；``None`` 原样返回，``<=0`` 返回空列表。"""
    items = list(rows or ())
    if days is None:
        return items
    if days <= 0:
        return []
    return items[-days:]


# ── 纯函数：统计 / 转档 / 趋势 ────────────────────────────────────────────

def _summary_counts(rows) -> tuple[int, int]:
    """``(防御行数, 可买行数)``；``blocked`` 都判断不了的行两边都不计。"""
    defense = buyable = 0
    for record in rows or ():
        state = _is_blocked(record)
        if state is True:
            defense += 1
        elif state is False:
            buyable += 1
    return defense, buyable


def _last_transition(rows) -> dict | None:
    """最近一次「防御 → 可以买」的转档（从旧到新扫描 ``blocked`` 变化）。

    一次转档报告的是**这轮防御的起点**，不是紧挨着可买日的那一行：连续
    ``True, True, True, False`` 应写成「第一天 → 第四天（间隔 3 行）」，
    这样一句话同时回答了「防御从哪天开始」和「哪天恢复」。多次转档取最后
    一次；从未出现防御→可买时返回 None。

    只比较「状态已知」的相邻行；中间夹着状态未知的行时，``gap_rows`` 仍是
    两行在展示列表里的**行距**（与文本里的「间隔 N 行」一致）。
    """
    known = [
        (index, record, state)
        for index, record in enumerate(rows or ())
        for state in (_is_blocked(record),)
        if state is not None
    ]
    latest = None
    run_start: tuple[int, dict] | None = None
    previous: bool | None = None
    for index, record, state in known:
        if state is True:
            if previous is not True:
                run_start = (index, record)
        elif state is False and previous is True and run_start is not None:
            latest = {
                "from_day": _day_of(run_start[1]) or None,
                "to_day": _day_of(record) or None,
                "from_regime": "防御",
                "to_regime": "可以买",
                "gap_rows": index - run_start[0],
            }
        previous = state
    return latest


def _transition_text(transition: dict | None) -> str:
    """文本模式的最近转档行；没有转档时是固定的「最近转档：无」。"""
    if not transition:
        return "最近转档：无"
    return (
        f"最近转档：{transition.get('from_day') or MISSING_CELL} 防御 → "
        f"{transition.get('to_day') or MISSING_CELL} 可以买"
        f"（间隔 {transition.get('gap_rows', 0)} 行）"
    )


# 趋势句只有一份实现：直接指向共用函数，本文件不再维护第二套文案。
# 空历史仍是「暂无留痕」，单行仍是「样本不足（1 行）」，与留痕表末尾那句逐
# 字节相同；差别只在放置（见模块 docstring 的「趋势与转档」）。
_trend = trend_sentence


def build_summary(rows) -> dict:
    """``--json`` 的 summary 四键；文本模式复用同一份计算，避免两套口径。"""
    items = list(rows or ())
    defense, buyable = _summary_counts(items)
    return {
        "defense_rows": defense,
        "buyable_rows": buyable,
        "last_transition": _last_transition(items),
        "trend": _trend(items),
    }


# ── 渲染：拼装交给共用实现，本文件只决定列宽与对齐 ────────────────────────

# 这几个私有名是历史入口（既有测试按它们取值）；实现只有一份，直接别名到
# 共用函数，避免再写出第二套行为。
_signed = signed_cell
_row_cells = row_cells
_conclusion_text = conclusion_cell
_disp_width = display_width


def render_table(rows) -> str:
    """表头 + 数据行（固定列宽、数字右对齐）；没有行时返回空串。

    列宽与对齐是本报表的**策略**，作为参数交给共用的
    :func:`~backend.engine.regime_gap_history.render_table`。留痕表走自适应
    列宽，两者不共用宽度 —— 见模块 docstring。
    """
    return _render_table(rows, widths=COLUMN_WIDTHS, aligns=_COLUMN_ALIGN)


def format_text(path, rows, skipped: int) -> str:
    """文本模式全文：标题 → 表格 → 两行总结（单行样本再加一行提示）。

    标题里的 N 是**展示行数**（``--days`` 之后），M 是整份文件的坏行数。
    没有可展示行时只返回 :data:`EMPTY_TEXT`。
    """
    items = list(rows or ())
    if not items:
        return EMPTY_TEXT

    defense, buyable = _summary_counts(items)
    lines = [
        f"regime gap 留痕 {os.fspath(path)}（{len(items)} 行，跳过 {int(skipped)} 行）",
        render_table(items),
        f"防御 {defense} 天 / 可买 {buyable} 天",
        _transition_text(_last_transition(items)),
    ]
    if len(items) == 1:
        lines.append("样本不足（1 行）")
    return "\n".join(lines)


def build_json_payload(path, rows, skipped: int, *, error: str | None = None) -> dict:
    """``--json`` 载荷。``rows`` 是加载器返回的原样记录，不做二次投影。"""
    payload = {
        "path": os.fspath(path),
        "rows": list(rows or ()),
        "skipped": int(skipped),
    }
    if error is not None:
        payload["error"] = error
    else:
        payload["summary"] = build_summary(rows)
    return payload


# ── CLI ───────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    """构造命令行解析器（单独暴露给单测）。"""
    parser = argparse.ArgumentParser(
        prog="regime_gap_report",
        description="「离买入还差」历史留痕（data/regime_gap_history.jsonl）的只读报表。",
    )
    parser.add_argument(
        "--path",
        default=DEFAULT_PATH,
        metavar="P",
        help=f"留痕 JSONL 路径，默认 {DEFAULT_PATH}（相对 cwd）",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=None,
        metavar="N",
        help="只看最近 N 行（行数，不是自然日）；必须是正整数",
    )
    parser.add_argument(
        "--json", action="store_true", help="输出 JSON 而不是文本表"
    )
    return parser


def _fail(message: str, code: int) -> int:
    """stderr 一行错误 + 返回码；不抛栈、不打日志。"""
    print(f"regime gap 留痕：{message}", file=sys.stderr)
    return code


def main(argv=None) -> int:
    """命令行入口。

    Args:
        argv: 参数列表；``None`` 时读 ``sys.argv[1:]``。

    Returns:
        ``0`` 正常（含空文件）；``1`` 留痕文件不存在 / 读不了；``2`` 参数错。
    """
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.days is not None and args.days <= 0:
        return _fail("--days 必须是正整数", 2)

    path = os.fspath(args.path)
    if os.path.isdir(path):
        return _fail(f"--path 是目录：{path}", 2)
    if not os.path.exists(path):
        if args.json:
            payload = build_json_payload(path, [], 0, error="missing")
            sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        else:
            print(f"没有留痕文件：{path}", file=sys.stderr)
        return 1

    try:
        rows, skipped = load_history(path)
    except OSError as exc:
        return _fail(f"读不了留痕文件：{path}（{exc}）", 1)

    selected = _tail(rows, args.days)
    if args.json:
        payload = build_json_payload(path, selected, skipped)
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    else:
        sys.stdout.write(format_text(path, selected, skipped) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
