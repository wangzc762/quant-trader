"""「离买入还差」历史留痕的只读报表（``data/regime_gap_history.jsonl``）。

为什么需要这个脚本
------------------
``job_defs._gap_history_append()`` 每天把当天的「离买入还差」追加一行到 JSONL。
日报里那一行只是快照：没有序列就回答不了「缺口在收窄还是扩大」「这一轮防御
持续了几天」「最近一次转成可以买是哪天」。本脚本只做**读取 / 排序 / 渲染**，
不重算任何档位，也不写文件（``--json`` 打到 stdout，重定向由调用方决定）。

依赖与缺席时的口径
------------------
留痕模块 ``backend.engine.regime_gap_history`` 由并行 worker 提供，可能还没
落地。这里在 import 时用 try/except 兜住：模块缺席、没有 ``load_history``、
或 ``load_history`` 自己抛异常，都退回本文件的 ``_load_fallback()``。两条路
的口径必须一致，否则「有没有这个模块」会改变报表数字。``_load_fallback()``
刻意与 ``regime_gap_history.load_history()`` 逐条对齐：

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
``summary.trend`` 与 ``regime_gap_history.format_history()`` 末尾那句同口径
（最近 3 行、按 回撤→均线→宽度 的优先级挑第一个有两期以上数字的缺口），
但由本文件自己算：模块缺席时也要有这句话，而且不能因为换了渲染器就让
``--json`` 的字段漂移。文本表也由本文件渲染（列宽固定），不调用
``format_history`` —— 这样两条路径的输出逐字节一致。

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
import math
import os
import sys
import unicodedata
from datetime import date

# 依赖可能还没落地：任何 import 失败都降级成「自己读」，不能让报表整体不可用。
try:  # pragma: no cover - 正常路径由 test_regime_gap_report 的另一支覆盖
    from backend.engine import regime_gap_history as gh
except Exception:  # noqa: BLE001 - 缺依赖只是换一条读法
    gh = None

#: 留痕文件缺省路径（相对 cwd；容器里 cwd=/app）。
DEFAULT_PATH = "data/regime_gap_history.jsonl"

#: 历史行的固定键（与 ``regime_gap_history.RECORD_KEYS`` 同序）。
RECORD_KEYS = (
    "day",
    "regime_date",
    "regime",
    "allow_buy",
    "blocked",
    "degraded",
    "source",
    "ma_gap_pct",
    "dd_gap_pp",
    "breadth_gap_pp",
    "ma_ok",
    "dd_ok",
    "breadth_ok",
    "line",
)

#: 表头六列（顺序固定）。
COLUMNS = ("日期", "档位", "均线", "回撤", "宽度", "结论")

#: 各列展示宽度（非 ASCII 字符算 2 列）。合计 84 + 5 个两空格间距 = 94 列，
#: 低于 100 列上限；「结论」列会被 :func:`_truncate` 截断，防止 ``line``
#: 过长把整张表撑爆终端。
COLUMN_WIDTHS = (10, 6, 8, 8, 8, 44)
COLUMN_GAP = 2
_COLUMN_ALIGN = ("left", "left", "right", "right", "right", "left")

#: 空文件 / 没有可展示行时文本模式的唯一一行。
EMPTY_TEXT = "暂无留痕"

#: 缺失值占位符（数字 / 档位通用）。
MISSING_CELL = "-"

#: 趋势候选列与展示标签（顺序与 ``regime_gap_history._TREND_FIELDS`` 一致）。
_TREND_FIELDS = (
    ("dd_gap_pp", "回撤缺口", "pp"),
    ("ma_gap_pct", "均线缺口", "%"),
    ("breadth_gap_pp", "宽度缺口", "pp"),
)
_TREND_WINDOW = 3

_DAY_LEN = 10


# ── 纯函数：字段归一化（与 regime_gap_history 的 _record 对齐） ─────────────

def _field(record: object, key: str):
    """取一行的字段；非 dict 一律当没有这个字段（坏行不该让渲染抛异常）。"""
    return record.get(key) if isinstance(record, dict) else None


def _finite(value: object) -> float | None:
    """尽力转成有限 float；None / 布尔 / 坏值 / NaN / Inf 一律 None。"""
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


def _signed(value: object, unit: str) -> str:
    """带符号单元格：``+1.87%`` / ``+5.86pp``；缺失 / 坏值打 ``-``。

    与 ``regime_gap_history._signed`` 一致：只在**恰好为 0** 时把 ``-0.0``
    归一成 ``0.0``；``-0.004`` 仍显示 ``-0.00``，不替数据四舍五入改符号。
    """
    number = _finite(value)
    if number is None:
        return MISSING_CELL
    if number == 0:
        number = 0.0
    return f"{number:+.2f}{unit}"


def _text_value(value: object) -> str | None:
    """文本字段：非字符串 / 空白串都算「没有」（返回 None）。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _flag_value(value: object) -> bool | None:
    """三态布尔：只认真正的 True/False；1、``"false"``、[] 都是 None。"""
    if value is True:
        return True
    if value is False:
        return False
    return None


def _line_value(value: object) -> str:
    """``line`` 是给人看的一句话；缺了就写空串（不是 None）。"""
    return value if isinstance(value, str) else ""


def _day_key(value: object) -> str:
    """把 day 归一成严格的 ``YYYY-MM-DD``；认不出来返回空串。

    先卡长度和分隔符再交给 ``date.fromisoformat``：后者在 3.11+ 也接受
    ``20261118`` 这种紧凑写法，而报表要的是「一眼能看出是哪一天」。
    """
    isoformat = getattr(value, "isoformat", None) if not isinstance(value, str) else None
    if isinstance(value, str):
        text = value.strip()
    elif callable(isoformat):
        try:
            text = str(isoformat())
        except (TypeError, ValueError):
            return ""
    else:
        return ""
    if len(text) != _DAY_LEN or text[4] != "-" or text[7] != "-":
        return ""
    if not (text[0:4].isdigit() and text[5:7].isdigit() and text[8:10].isdigit()):
        return ""
    try:
        date.fromisoformat(text)
    except ValueError:
        return ""
    return text


_FIELD_CAST = {
    "day": _day_key,
    "regime_date": _text_value,
    "regime": _text_value,
    "allow_buy": _flag_value,
    "blocked": _flag_value,
    "degraded": _flag_value,
    "source": _text_value,
    "ma_gap_pct": _finite,
    "dd_gap_pp": _finite,
    "breadth_gap_pp": _finite,
    "ma_ok": _flag_value,
    "dd_ok": _flag_value,
    "breadth_ok": _flag_value,
    "line": _line_value,
}


def _normalise_record(raw: dict) -> dict:
    """把任意 dict 压成「键恰好是 RECORD_KEYS、顺序一致」的一行。

    与 ``regime_gap_history._record()`` 同一口径。自读路径也归一化，是为了
    让 ``--json`` 的 ``rows`` 不因依赖是否在场而多键/少键。
    """
    return {key: _FIELD_CAST[key](raw.get(key)) for key in RECORD_KEYS}


def _day_of(record: object) -> str:
    """行里的合法日期；没有 / 不合法返回空串。"""
    return _day_key(_field(record, "day"))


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


def _regime_text(record: object) -> str:
    """档位列：原始 ``regime``；缺失打 ``-``（与 format_history 一致）。"""
    value = _field(record, "regime")
    return value.strip() if isinstance(value, str) and value.strip() else MISSING_CELL


def _conclusion_text(record: object) -> str:
    """结论列：``line`` 有就照抄，没有写「可以买」。

    这是 ``regime_gap_history.format_history`` 的既有约定：``line`` 只在
    防御且确有未满足项时非空，空串就意味着「没有可说的缺口」。
    """
    line = _field(record, "line")
    if isinstance(line, str) and line.strip():
        return line.strip()
    return "可以买"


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
            day = _day_key(payload.get("day"))
            if not day:
                skipped += 1
                continue
            # 同一天后出现的覆盖先出现的；排序放在最后，与文件顺序无关。
            by_day[day] = _normalise_record(payload)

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


def _trend(rows) -> str:
    """趋势一句：与 ``regime_gap_history._trend_line`` 同口径。

    只看最近 :data:`_TREND_WINDOW`（3）行，按 回撤 → 均线 → 宽度 的优先级
    挑第一个「至少有两期数字」的缺口，比较首尾：

    * 差 < -0.005：``近 3 行：回撤缺口 5.86 → 3.20（收窄 2.66pp）``；
    * 差 > 0.005：``（走阔 ...）``；
    * 否则 ``（持平）``。

    不足两行、或三个缺口都没有两期数字时写 ``样本不足（N 行）``；空历史
    写 ``暂无留痕``（与 ``format_history([])`` 的整句一致）。
    """
    items = list(rows or ())
    if not items:
        return EMPTY_TEXT
    window = items[-_TREND_WINDOW:]
    if len(items) < 2:
        return f"样本不足（{len(items)} 行）"

    for key, label, unit in _TREND_FIELDS:
        series = [
            value
            for value in (_finite(_field(record, key)) for record in window)
            if value is not None
        ]
        if len(series) < 2:
            continue
        delta = series[-1] - series[0]
        arrow = " → ".join(f"{value:.2f}" for value in series)
        if abs(delta) < 0.005:
            tail = "（持平）"
        elif delta < 0:
            tail = f"（收窄 {abs(delta):.2f}{unit}）"
        else:
            tail = f"（走阔 {delta:.2f}{unit}）"
        return f"近 {len(window)} 行：{label} {arrow}{tail}"
    return f"样本不足（{len(items)} 行）"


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


# ── 纯函数：定宽渲染 ──────────────────────────────────────────────────────

def _char_width(char: str) -> int:
    """单个字符的终端宽度；全角/宽字符算 2（与模块同一张 East Asian 表）。"""
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _disp_width(text: str) -> int:
    """展示宽度：全角/宽字符算 2 列，其余算 1 列。"""
    return sum(_char_width(char) for char in text)


def _pad(text: str, width: int, align: str = "right") -> str:
    """按展示宽度补空格到 ``width``；超宽时原样返回（截断由调用方负责）。"""
    gap = width - _disp_width(text)
    if gap <= 0:
        return text
    if align == "left":
        return text + " " * gap
    return " " * gap + text


def _truncate(text: str, width: int) -> str:
    """按展示宽度截断并补 ``…``；保证结果宽度 ``<= width``。

    省略号按 1 列算（与模块一致），正文预算按 ``width - 1``；宽度小到放不
    下省略号时退回 ASCII 的 ``-``（宁可看不懂，也不让一行超宽）。
    """
    if _disp_width(text) <= width:
        return text
    if width < 2:
        return MISSING_CELL
    budget = width - 1
    kept: list[str] = []
    used = 0
    for char in text:
        size = _char_width(char)
        if used + size > budget:
            break
        kept.append(char)
        used += size
    return "".join(kept) + "…"


def _flatten(text: str) -> str:
    """把单元格压成一行：换行/制表符不能把表格撑成两行。"""
    return " ".join(text.split())


def _row_cells(record: object) -> tuple[str, ...]:
    """一行报表的六个单元格，顺序与 :data:`COLUMNS` 一致。"""
    return (
        _day_of(record) or MISSING_CELL,
        _regime_text(record),
        _signed(_field(record, "ma_gap_pct"), "%"),
        _signed(_field(record, "dd_gap_pp"), "pp"),
        _signed(_field(record, "breadth_gap_pp"), "pp"),
        _conclusion_text(record),
    )


def _format_row(cells: tuple[str, ...]) -> str:
    """按固定列宽拼一行；最后一列去掉尾随空格，避免视觉上「右边还有东西」。"""
    parts: list[str] = []
    for index, (cell, width) in enumerate(zip(cells, COLUMN_WIDTHS)):
        flat = _flatten(cell)
        parts.append(_pad(_truncate(flat, width), width, _COLUMN_ALIGN[index]))
    return (" " * COLUMN_GAP).join(parts).rstrip()


def render_table(rows) -> str:
    """表头 + 数据行；没有行时返回空串（由调用方决定打 ``暂无留痕``）。"""
    items = list(rows or ())
    if not items:
        return ""
    lines = [_format_row(COLUMNS)]
    lines.extend(_format_row(_row_cells(record)) for record in items)
    return "\n".join(lines)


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
