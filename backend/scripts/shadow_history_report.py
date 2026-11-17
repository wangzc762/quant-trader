"""影子基准历史的只读报表（``data/shadow_history.jsonl``）。

为什么需要这个脚本
------------------
``shadow_benchmark.py`` 的 ``append_history()`` 每天往上面那个 JSONL 里追加
20/60 两个窗口的读数。文件是长期留痕：半年后想回答「超额是在扩大还是缩小」
「60 日窗口是哪天开始有数字的」，得把 JSONL 读回来、按天排好、把覆盖不足的行
标成 ``n/a``。本脚本只做读取 / 排序 / 渲染三件事，不重算任何收益。

硬约束
------
只用标准库，**不 import 任何 backend 模块**：本机没有 Mongo / MySQL 也能跑。
不连库、不联网、不写文件（``--json`` 打到 stdout，重定向由调用方自己决定）。

历史行的形状
------------
八个固定键（与 ``shadow_benchmark.HISTORY_KEYS`` 同序）::

    {"day": "2026-11-17", "days": 20, "strategy_ret": null,
     "basket_mean": -3.21, "excess": null, "covered": 5, "required": 20,
     "sufficient": false}

- 第 23 轮之前的旧行没有 ``covered`` / ``required`` / ``sufficient``：缺失
  一律按 ``0`` / ``0`` / ``False`` 处理 ——「没有覆盖证据」就是「不可信」。
- 并发追加或历史遗留会产生坏行（空行、非 JSON、``days`` 不是正整数……）：
  跳过并计数，绝不抛异常。
- ``sufficient=false`` 时 ``strategy_ret`` / ``excess`` 是 ``null``，渲染成
  ``n/a``，不拿 ``0.00`` 冒充「收益为零」。

用法::

    python -m backend.scripts.shadow_history_report
    python -m backend.scripts.shadow_history_report --days 60 --limit 20
    python -m backend.scripts.shadow_history_report --json

退出码：0 正常；2 参数错（``--days`` / ``--limit`` 非正、``--path`` 是目录）；
1 历史文件不存在 / 读不了。
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sys

logger = logging.getLogger(__name__)

#: 历史文件缺省路径（相对仓库根目录）。
HISTORY_DEFAULT_PATH = "data/shadow_history.jsonl"

#: ``report_rows`` 每行的固定键序（注意与历史文件的写入顺序不同：
#: ``basket_mean`` 在 ``strategy_ret`` 前面，读表时先看篮子再看现行）。
ROW_KEYS = (
    "day",
    "days",
    "basket_mean",
    "strategy_ret",
    "excess",
    "sufficient",
    "covered",
    "required",
)

#: 表头（定宽文本，纯文字固定一行；列宽见 ``_COLUMN_WIDTHS``）。
TABLE_HEADER = "日期        窗口  篮子%   现行%   超额pp  覆盖   可信"

#: 空历史 / 文件不存在时 ``format_report`` 的唯一一行。
EMPTY_TEXT = "无影子历史（文件为空或不存在）"

#: 列宽（展示宽度：非 ASCII 字符算 2 列）。与 ``TABLE_HEADER`` 逐列对齐：
#: 10 / 4 / 6 / 6 / 6 / 5 / 4，列间距 2，整行 53 列，远小于 96 的上限。
_COLUMN_WIDTHS = (10, 4, 6, 6, 6, 5, 4)
_COLUMN_GAP = 2


# ── 纯函数：字段归一化 ────────────────────────────────────────────────────

def _day_key(value: object) -> str:
    """``day`` 必须是非空字符串；返回去掉首尾空白后的值，否则空串。"""
    if not isinstance(value, str):
        return ""
    return value.strip()


def _positive_days(value: object) -> int | None:
    """``days`` 必须是正整数（``bool`` / 浮点 / 字符串都不算），否则 None。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _finite(value: object) -> float | None:
    """尽力转成有限 float；None / 布尔 / 坏值 / NaN / Inf 一律返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _round2(value: object) -> float | None:
    """四舍五入到两位小数，并把 ``-0.0`` 归一成 ``0.0``；None 保持 None。"""
    number = _finite(value)
    if number is None:
        return None
    rounded = round(number, 2)
    return 0.0 if rounded == 0 else rounded


def _count(value: object) -> int:
    """覆盖天数归一成非负 int：缺失 / 布尔 / 坏值 / 负数一律 0。"""
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return value if value >= 0 else 0
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer():
            number = int(value)
            return number if number >= 0 else 0
        return 0
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
    return 0


def _flag(value: object) -> bool:
    """``sufficient`` 只认真正的 bool；缺失 / null / 其它类型都是「不可信」。"""
    return value if isinstance(value, bool) else False


def _normalise_row(record: object) -> dict | None:
    """把一行历史归一成八键 dict（顺序同写入顺序）；坏行返回 None。

    ``day`` / ``days`` 任一不可用就整行丢弃（没有日期或窗口的行排不进表）；
    其余字段做「尽力归一」：数值坏值变 None、覆盖计数坏值变 0、
    ``sufficient`` 非 bool 变 False，绝不抛异常。
    """
    if not isinstance(record, dict):
        return None
    day = _day_key(record.get("day"))
    days = _positive_days(record.get("days"))
    if not day or days is None:
        return None
    return {
        "day": day,
        "days": days,
        "strategy_ret": _finite(record.get("strategy_ret")),
        "basket_mean": _finite(record.get("basket_mean")),
        "excess": _finite(record.get("excess")),
        "covered": _count(record.get("covered")),
        "required": _count(record.get("required")),
        "sufficient": _flag(record.get("sufficient")),
    }


# ── 读取 ──────────────────────────────────────────────────────────────────

def load_history(path) -> tuple[list[dict], int]:
    """读 JSONL 历史，返回 ``(rows, skipped)``。

    排序与去重：按 ``(day, days)`` 升序；同一 ``(day, days)`` 后出现的行覆盖
    先出现的行（并发重跑时最后一次写入才代表当前口径）。

    跳过并计入 ``skipped`` 的行：空行、首字符不是 ``{`` 的行、JSON 解析失败、
    ``day`` 不是非空字符串、``days`` 不是正整数（``bool`` / 浮点 / 字符串都不
    算）。文件不存在返回 ``([], 0)`` —— 没有历史不是「坏数据」，不计数。

    Args:
        path: JSONL 路径（``str`` 或路径对象）。

    Returns:
        ``(rows, skipped)``。``rows`` 是八键 dict 的列表，覆盖键缺失时已归一成
        ``0 / 0 / False``。

    编码用 ``utf-8-sig``（Windows 导出可能带 BOM）+ ``errors="replace"``
    （坏字节不该让整份报表抛异常，那一行会在 JSON 解析处被计成坏行）。
    """
    try:
        handle = open(  # noqa: SIM115 - 下面用 with 关闭
            os.fspath(path), "r", encoding="utf-8-sig", errors="replace"
        )
    except FileNotFoundError:
        return [], 0

    unique: dict[tuple[str, int], dict] = {}
    skipped = 0
    with handle:
        for line in handle:
            text = line.strip()
            if not text or not text.startswith("{"):
                skipped += 1
                continue
            try:
                payload = json.loads(text)
            except (TypeError, ValueError):
                skipped += 1
                continue
            row = _normalise_row(payload)
            if row is None:
                skipped += 1
                continue
            unique[(row["day"], row["days"])] = row
    return [unique[key] for key in sorted(unique)], skipped


# ── 纯函数：筛选与投影 ────────────────────────────────────────────────────

def _day_filter(days: object) -> set[int] | None:
    """把 ``report_rows`` 的 ``days`` 归一成窗口集合；``None`` 表示不过滤。

    兼容三种写法：单个 int（``60``）、可迭代（CLI 的 ``--days`` 列表）、
    数字字符串（``"60"``）。非法项直接忽略，不抛异常。
    """
    if days is None:
        return None
    if isinstance(days, bool):
        return set()
    if isinstance(days, int):
        return {days} if days > 0 else set()
    if isinstance(days, str):
        try:
            number = int(days.strip())
        except ValueError:
            return set()
        return {number} if number > 0 else set()
    try:
        items = list(days)  # type: ignore[call-overload]
    except TypeError:
        return set()
    wanted: set[int] = set()
    for item in items:
        if isinstance(item, bool):
            continue
        try:
            number = int(item)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if number > 0:
            wanted.add(number)
    return wanted


def report_rows(rows, *, days=None, limit=None) -> list[dict]:
    """过滤、排序并把行投影成报表输出形状。

    Args:
        rows: ``load_history`` 的 ``rows``（也接受同形状的 dict 列表）。非 dict
            或 ``day`` / ``days`` 不可用的行跳过。
        days: 只保留该窗口；``None`` 不过滤。接受单个 int 或 int 可迭代
            （CLI 的 ``--days`` 是后者）。
        limit: 非 ``None`` 时只保留**最后** ``limit`` 行（按 day 升序之后取
            尾部，即最近的日子）。``<= 0`` 或非整数时返回空列表。

    Returns:
        每行固定键序 ``ROW_KEYS``；``basket_mean`` / ``strategy_ret`` /
        ``excess`` 保留两位小数（``round`` 后的 float，None 保持 None），
        ``days`` / ``covered`` / ``required`` 是 int，``sufficient`` 是 bool。
    """
    wanted = _day_filter(days)
    selected: list[dict] = []
    for record in rows or ():
        row = _normalise_row(record)
        if row is None:
            continue
        if wanted is not None and row["days"] not in wanted:
            continue
        selected.append(row)
    # 按 (day, days) 升序：与 ``load_history`` 的输出顺序一致，也让直接传
    # 乱序 dict 的调用方拿到确定的窗口顺序（同一天 20 在 60 前面）。
    selected.sort(key=lambda row: (row["day"], row["days"]))

    if limit is not None:
        try:
            count = int(limit)
        except (TypeError, ValueError):
            count = 0
        selected = selected[-count:] if count > 0 else []

    return [
        {
            "day": row["day"],
            "days": row["days"],
            "basket_mean": _round2(row["basket_mean"]),
            "strategy_ret": _round2(row["strategy_ret"]),
            "excess": _round2(row["excess"]),
            "sufficient": row["sufficient"],
            "covered": row["covered"],
            "required": row["required"],
        }
        for row in selected
    ]


# ── 纯函数：渲染 ──────────────────────────────────────────────────────────

def _disp_width(text: str) -> int:
    """展示宽度：非 ASCII（汉字、全角标点）算 2 列，其余算 1 列。"""
    return sum(2 if ord(char) > 127 else 1 for char in text)


def _pad(text: str, width: int, align: str = "right") -> str:
    """按展示宽度补空格到 ``width``；超宽时原样返回（不截断，行宽仍 < 96）。"""
    gap = width - _disp_width(text)
    if gap <= 0:
        return text
    if align == "left":
        return text + " " * gap
    return " " * gap + text


def _number_cell(value: object) -> str:
    """收益单元格：带符号两位小数；缺失 / 坏值打 ``n/a``。"""
    number = _finite(value)
    return "n/a" if number is None else f"{number:+.2f}"


def _cells(row: dict) -> tuple[str, ...]:
    """一行报表的 7 个单元格，顺序与 ``TABLE_HEADER`` 的列一致。

    覆盖不足（``strategy_ret`` 缺失）时现行 / 超额两列都打 ``n/a``：只给一半
    数字会让人误读成「超额是 0」，宁可整对留空。
    """
    current = _number_cell(row.get("strategy_ret"))
    excess = "n/a" if current == "n/a" else _number_cell(row.get("excess"))
    return (
        str(row.get("day") or ""),
        str(_positive_days(row.get("days")) or 0),
        _number_cell(row.get("basket_mean")),
        current,
        excess,
        f"{_count(row.get('covered'))}/{_count(row.get('required'))}",
        "是" if _flag(row.get("sufficient")) else "否",
    )


def _format_row(cells: tuple[str, ...]) -> str:
    """按固定列宽拼一行：日期列与「可信」列左对齐，其余右对齐。"""
    parts = []
    last = len(_COLUMN_WIDTHS) - 1
    for index, (cell, width) in enumerate(zip(cells, _COLUMN_WIDTHS)):
        parts.append(_pad(cell, width, "left" if index in (0, last) else "right"))
    return (" " * _COLUMN_GAP).join(parts)


def _summary_line(rows: list[dict]) -> str:
    """末尾汇总行：行数、涉及窗口、最近一天、可信行数。"""
    windows = sorted(
        {
            days
            for days in (_positive_days(row.get("days")) for row in rows)
            if days is not None
        }
    )
    day_values = [
        day for day in (_day_key(row.get("day")) for row in rows) if day
    ]
    latest = max(day_values) if day_values else "n/a"
    trusted = sum(1 for row in rows if _flag(row.get("sufficient")))
    return (
        f"共 {len(rows)} 行，窗口 {windows}，"
        f"最近一天 {latest}，其中可信 {trusted} 行"
    )


def format_report(rows) -> str:
    """把 ``report_rows`` 的输出渲染成定宽文本表（表头 + 数据行 + 汇总行）。

    ``strategy_ret`` 为 None 的行（覆盖不足）现行 / 超额两列都打 ``n/a``；
    覆盖列一律是 ``covered/required``（如 ``20/60``），可信列取 ``是`` / ``否``。
    每行展示宽度 53 列，远低于 96 的上限。空输入返回 ``EMPTY_TEXT``。
    """
    items = [row for row in (rows or ()) if isinstance(row, dict)]
    if not items:
        return EMPTY_TEXT
    lines = [TABLE_HEADER]
    lines.extend(_format_row(_cells(row)) for row in items)
    lines.append(_summary_line(items))
    return "\n".join(lines)


def build_json(rows) -> dict:
    """把报表行包成 ``--json`` 的载荷（键序固定，便于外部脚本按位置读）。

    Args:
        rows: ``report_rows`` 的输出；非 dict 项跳过。

    Returns:
        ``{"rows": [...], "windows": [...], "count": N,
        "sufficient_count": M, "latest_day": str|None}``。``windows`` 升序去重；
        没有行时 ``latest_day`` 是 ``None``（不是空串）——「没有最近一天」和
        「最近一天是空字符串」必须能区分。
    """
    items = [dict(row) for row in (rows or ()) if isinstance(row, dict)]
    windows = sorted(
        {
            days
            for days in (_positive_days(row.get("days")) for row in items)
            if days is not None
        }
    )
    day_values = [
        day for day in (_day_key(row.get("day")) for row in items) if day
    ]
    return {
        "rows": items,
        "windows": windows,
        "count": len(items),
        "sufficient_count": sum(
            1 for row in items if _flag(row.get("sufficient"))
        ),
        "latest_day": max(day_values) if day_values else None,
    }


# ── CLI ───────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    """构造命令行解析器（单独暴露给单测）。"""
    parser = argparse.ArgumentParser(
        prog="shadow_history_report",
        description="影子基准历史（data/shadow_history.jsonl）的只读报表。",
    )
    parser.add_argument(
        "--path",
        default=HISTORY_DEFAULT_PATH,
        metavar="PATH",
        help=f"历史 JSONL 路径，默认 {HISTORY_DEFAULT_PATH}",
    )
    parser.add_argument(
        "--days",
        action="append",
        type=int,
        metavar="N",
        help="只看该窗口（交易日数），可重复，例如 --days 20 --days 60",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        metavar="N",
        help="只保留最后 N 行（最近的日子）",
    )
    parser.add_argument(
        "--json", action="store_true", help="输出 JSON 而不是文本表"
    )
    return parser


def _fail(message: str, code: int) -> int:
    """stderr 一行错误 + 返回码；不抛栈、不打日志。"""
    print(f"影子历史：{message}", file=sys.stderr)
    return code


def main(argv=None) -> int:
    """命令行入口。

    Args:
        argv: 参数列表；``None`` 时读 ``sys.argv[1:]``。

    Returns:
        ``0`` 正常；``2`` 参数错（``--days`` / ``--limit`` 非正、``--path``
        是目录、argparse 解析失败）；``1`` 历史文件不存在或读不了。
    """
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.days and any(day <= 0 for day in args.days):
        return _fail("--days 必须是正整数", 2)
    if args.limit is not None and args.limit <= 0:
        return _fail("--limit 必须是正整数", 2)

    path = os.fspath(args.path)
    if os.path.isdir(path):
        return _fail(f"--path 是目录：{path}", 2)
    if not os.path.exists(path):
        return _fail(f"找不到历史文件：{path}", 1)
    try:
        raw, skipped = load_history(path)
    except OSError as exc:
        return _fail(f"读不了 {path}：{exc}", 1)

    rows = report_rows(raw, days=args.days, limit=args.limit)
    if skipped:
        print(f"影子历史：跳过 {skipped} 行坏数据（{path}）", file=sys.stderr)

    if args.json:
        payload = json.dumps(build_json(rows), ensure_ascii=False, indent=2)
        sys.stdout.write(payload + "\n")
    else:
        sys.stdout.write(format_report(rows) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
