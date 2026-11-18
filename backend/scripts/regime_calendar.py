"""把「大盘档位逐日判定」变成可复现的日历报表（只读 CLI）。

为什么需要这个脚本
------------------
日报里只有一句「闸门：已关 N 天」，人肉复查时回答不了「2023 年防御了多少
天」「最长的一段从哪天到哪天」「哪一年特别难做」。这些数字都能由
``market_regime.regime_as_of()`` 逐日重放得到，但重放命令散落在各人的临时
脚本里，区间、去重、百分比口径每次都可能不同。本文件把重放固化下来::

    python -m backend.scripts.regime_calendar --start 2023-01-03 --end 2026-11-06
    python -m backend.scripts.regime_calendar --start 2023-01-03 --end 2026-11-06 --json

纯函数部分（:func:`format_calendar` / :func:`build_json`）只依赖标准库和
:mod:`backend.engine.regime_streak`（同样零第三方依赖），因此不连库也能测；
``regime_streak`` / ``bar_store`` / ``market_regime`` 的 import 全部放在
:func:`collect_days` 内部惰性执行，import 本模块本身不会碰 Mongo。

口径与故障策略
--------------
* 逐日行来自 ``bar_store.load_bars(BAR_KEY)`` 的**日期列**（指数日线），只取
  ``start <= day <= end`` 闭区间，日期去重后升序；``regime`` / ``allow_buy``
  由 ``regime_as_of(day)`` 给出（只读、不联网、不落库，见其 docstring）。
* ``as_of`` 可注入：测试传一个假函数即可完全离线；只有默认值才惰性 import
  ``market_regime.regime_as_of``。
* **``as_of`` 抛异常时向上抛**（不吞、不跳过那一天）。理由：逐日回放里
  「某一天算不出来」是真实故障，静默跳过会让报表少几天却看不出来，必须与
  「区间内本来就没有交易日」区分开。CLI 在边界处捕获成 rc=1 + 一行 stderr。
* 百分比全部由 ``regime_streak.summarize()`` 的 ``shares`` 派生（先三位小数
  再取整），年度行用同一套 ``round(count/days, 3)``，保证日报 / 日历 / JSON
  三条出口的数字一致。
* 行宽：所有输出行经 :func:`_fit` 处理，按终端显示宽度（CJK 算 2 列）截断到
  :data:`MAX_LINE_WIDTH`（100）以内；截断处补 ``…``，绝不把表格撑出屏幕。

退出码
------
``0`` 正常（含区间内无交易日，文本模式打印「无数据」）；``1`` 取数 / 逐日
回放失败；``2`` 参数错（缺 ``--start`` / ``--end``、日期非法、起点晚于终点、
argparse 解析失败）。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from datetime import date

from backend.engine import regime_streak as streak

#: 三档（顺序即展示顺序，与 ``regime_streak.REGIMES`` 一致）。
_COUNT_KEYS = ("防御", "中性", "进攻")

#: 输出行的显示宽度上限（终端列数）；测试会逐行卡这个值。
MAX_LINE_WIDTH = 100

#: 区间内没有交易日时文本模式的唯一一行。
EMPTY_TEXT = "无数据"

#: 空段（没有该类型连续段时展示为「无」）。
_EMPTY_BLOCK = {"regime": "", "days": 0, "start_day": "", "end_day": ""}

_DAY_LEN = 10


# ── 日期工具 ──────────────────────────────────────────────────────────────

def _strict_day(value: object) -> str:
    """严格 ``YYYY-MM-DD`` 的合法日期；不是则返回空串。

    与 ``regime_streak`` 同口径：``date.fromisoformat`` 在 3.11+ 也接受
    ``20260106``，报表需要的是「一眼能看出是哪一天」，所以先卡长度/分隔符，
    再校验日期真实存在（``2026-02-30`` 会被拒）。
    """
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if len(text) != _DAY_LEN or text[4] != "-" or text[7] != "-":
        return ""
    if not (text[0:4].isdigit() and text[5:7].isdigit()
            and text[8:10].isdigit()):
        return ""
    try:
        date.fromisoformat(text)
    except ValueError:
        return ""
    return text


def _any_day(value: object) -> str:
    """尽力把 K 线日期 / 段边界归一成 ``YYYY-MM-DD``；认不出返回空串。

    Mongo 里存的是字符串，但 ``load_bars()`` 也可能给出 ``Timestamp`` /
    ``date``；取 ``str(...)[:10]`` 能同时接住 ``2026-11-06`` 与
    ``2026-11-06 00:00:00``。坏值返回空串，由调用方决定跳过还是当「无」。
    """
    if value is None:
        return ""
    if isinstance(value, str):
        text = value.strip()
    else:
        try:
            text = str(value).strip()
        except Exception:  # noqa: BLE001 - __str__ 坏掉的第三方对象
            return ""
    return _strict_day(text[:_DAY_LEN])


def _require_day(value: object, label: str) -> str:
    """CLI 参数用的严格日期；不合法抛 ``ValueError``（由 ``main`` 转成 rc=2）。"""
    day = _strict_day(value)
    if not day:
        raise ValueError(f"{label} 不是合法的 YYYY-MM-DD 日期：{value!r}")
    return day


# ── 取数：逐日回放（唯一会碰仓库依赖的入口） ───────────────────────────────

def _bar_days(stored: object) -> list[str]:
    """从 ``load_bars`` 的返回值里取出去重、升序的日期列表。

    容忍三种形态：DataFrame（``"date"`` 列）、``{"date": [...]}`` 的映射、
    以及 ``[{"date": ...}]`` 行列表。形态无法解析（含 ``"date"`` 列缺失）
    时返回 ``[]`` —— 与 ``market_regime._history_rows`` 的取向一致：宁可报
    「无数据」让人去查，也不要拿坏形状去猜日期。
    """
    if stored is None:
        return []

    values: list[object] = []
    try:
        columns = getattr(stored, "columns", None)
        if columns is not None:
            if "date" not in list(columns):
                return []
            values = list(stored["date"])
        elif isinstance(stored, Mapping):
            column = stored.get("date")
            values = list(column) if isinstance(column, (list, tuple)) else []
        elif isinstance(stored, Iterable):
            for row in stored:
                values.append(row.get("date") if isinstance(row, Mapping) else row)
        else:
            return []
    except Exception:  # noqa: BLE001 - 坏形状一律当「没有日期」
        return []

    days = {_any_day(value) for value in values}
    days.discard("")
    return sorted(days)


def _verdict_regime(verdict: object) -> str:
    """从 ``regime_as_of`` 的返回值里取档位名；缺键/非字符串按空串。"""
    if not isinstance(verdict, Mapping):
        return ""
    value = verdict.get("regime")
    return value if isinstance(value, str) else ""


def _verdict_allow(verdict: object, regime: str) -> bool:
    """取 ``allow_buy``；返回值不带这个布尔值时按「非防御即可买」兜底。"""
    value = verdict.get("allow_buy") if isinstance(verdict, Mapping) else None
    if isinstance(value, bool):
        return value
    return regime != streak.DEFENSE


def collect_days(start: str, end: str, *,
                 as_of: Callable[[str], object] | None = None) -> list[dict]:
    """按交易日逐日回放档位，返回 ``[{"day", "regime", "allow_buy"}]``。

    数据源只读：``bar_store.load_bars(BAR_KEY)`` 的日期列给交易日，闭区间
    ``[start, end]`` 过滤后逐日调用 ``as_of(day)``。默认 ``as_of`` 是
    ``market_regime.regime_as_of``（只读、不联网、不落库）；传参可完全离线
    地替换它，测试就是这样做的。``BAR_KEY`` 从 ``market_regime`` 上取，缺失
    时回落 ``"IDX000300"``。

    失败策略（调用方要分清两种「没有数据」）：

    * ``as_of`` / ``load_bars`` **抛异常时向上抛**，不跳过、不吞。逐日回放里
      某一天算不出来是真实故障，静默跳过会让报表少几天却看不出来；
    * ``load_bars`` 返回 ``None`` / 空 / 形态不可解析时返回 ``[]``，代表
      「区间内没有交易日」，CLI 据此返回 rc=0 并打印「无数据」。

    Args:
        start: 区间起点（含），严格 ``YYYY-MM-DD``。
        end: 区间终点（含），严格 ``YYYY-MM-DD``。
        as_of: 可注入的档位函数，接收 ``YYYY-MM-DD`` 返回含 ``regime`` /
            ``allow_buy`` 的映射；``None`` 时惰性 import 真实实现。

    Returns:
        按 ``day`` 升序（去重）的逐日行；每天恰好一项。

    Raises:
        ValueError: ``start`` / ``end`` 不是合法日期，或 ``start > end``。
    """
    start_day = _require_day(start, "start")
    end_day = _require_day(end, "end")
    if start_day > end_day:
        raise ValueError(f"start 晚于 end：{start_day} > {end_day}")

    # 惰性 import：import 本模块（含纯函数单测）不该拉起 Mongo / pandas。
    from backend.engine import bar_store, market_regime

    key = getattr(market_regime, "BAR_KEY", "IDX000300")
    judge = as_of if as_of is not None else market_regime.regime_as_of
    stored = bar_store.load_bars(key)

    rows: list[dict] = []
    for day in _bar_days(stored):
        if day < start_day or day > end_day:
            continue
        verdict = judge(day)
        regime = _verdict_regime(verdict)
        rows.append({
            "day": day,
            "regime": regime,
            "allow_buy": _verdict_allow(verdict, regime),
        })
    return rows


# ── 纯函数：摘要字段归一化与渲染 ───────────────────────────────────────────

def _as_count(value: object) -> int:
    """非负整数（容忍 ``385.0`` 这种 JSON 往返后的 float）；坏值按 0。"""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(value, 0)
    if isinstance(value, float) and math.isfinite(value) and value >= 0:
        return int(round(value))
    return 0


def _counts_value(value: object) -> dict:
    """三档计数，三个键总在、顺序固定；缺键/坏值补 0。"""
    source = value if isinstance(value, Mapping) else {}
    return {name: _as_count(source.get(name)) for name in _COUNT_KEYS}


def _shares_value(value: object, counts: Mapping[str, int], days: int) -> dict:
    """三档占比：优先用摘要里的 ``shares``，缺失/坏值时按计数重新算。"""
    source = value if isinstance(value, Mapping) else {}
    shares: dict[str, float] = {}
    for name in _COUNT_KEYS:
        raw = source.get(name)
        if (isinstance(raw, (int, float)) and not isinstance(raw, bool)
                and math.isfinite(float(raw)) and float(raw) >= 0):
            shares[name] = float(raw)
        else:
            shares[name] = round(counts[name] / days, 3) if days else 0.0
    return shares


def _block_value(value: object) -> dict:
    """把段结构归一成固定四键；缺键补空、坏日期归一成空串。"""
    source = value if isinstance(value, Mapping) else {}
    regime = source.get("regime")
    return {
        "regime": regime if isinstance(regime, str) else "",
        "days": _as_count(source.get("days")),
        "start_day": _any_day(source.get("start_day")),
        "end_day": _any_day(source.get("end_day")),
    }


def _pct(share: float) -> str:
    """占比 → 整数百分比；与 ``shares`` 的三位小数口径一致。"""
    return f"{int(round(share * 100))}%"


def _count_parts(counts: Mapping[str, int],
                 shares: Mapping[str, float]) -> str:
    """``防御 385 (41%) / 中性 272 (29%) / 进攻 273 (29%)`` 这一段。"""
    return " / ".join(
        f"{name} {counts[name]} ({_pct(shares[name])})" for name in _COUNT_KEYS
    )


def _total_line(days: int, counts: Mapping[str, int],
                shares: Mapping[str, float]) -> str:
    """总行：``区间 930 个交易日｜防御 385 (41%) / ...``。"""
    return f"区间 {days} 个交易日｜" + _count_parts(counts, shares)


def _year_lines(rows: Iterable[object] | None) -> list[str]:
    """按 ``day[:4]`` 分年的一行行统计；坏行跳过，年份升序。

    年度占比与总占比同一算法（``round(count/days, 3)`` 再取整），否则同一
    年度的数字会在总行与年度行之间差 1 个百分点。
    """
    try:
        iterator = iter(rows) if rows is not None else iter(())
    except TypeError:
        return []

    buckets: dict[str, dict] = {}
    for row in iterator:
        if not isinstance(row, Mapping):
            continue
        day = _any_day(row.get("day"))
        if not day:
            continue
        bucket = buckets.setdefault(
            day[:4], {"days": 0, "counts": {name: 0 for name in _COUNT_KEYS}})
        bucket["days"] += 1
        regime = row.get("regime")
        if isinstance(regime, str) and regime in bucket["counts"]:
            bucket["counts"][regime] += 1

    lines: list[str] = []
    for year in sorted(buckets):
        total = buckets[year]["days"]
        counts = buckets[year]["counts"]
        shares = {
            name: (round(counts[name] / total, 3) if total else 0.0)
            for name in _COUNT_KEYS
        }
        lines.append(f"{year}: {total} 天｜" + _count_parts(counts, shares))
    return lines


def _segment_line(label: str, block: Mapping[str, object]) -> str:
    """最长段一行：``最长防御：52 天（2026-09-01 ~ 2026-11-06）``。"""
    days = _as_count(block.get("days"))
    if days <= 0:
        return f"{label}：无"
    start = _any_day(block.get("start_day"))
    end = _any_day(block.get("end_day"))
    if start and end:
        return f"{label}：{days} 天（{start} ~ {end}）"
    return f"{label}：{days} 天"


def _current_line(block: Mapping[str, object]) -> str:
    """当前段一行：``当前：防御 52 天（2026-09-01 ~ 2026-11-06）``。"""
    days = _as_count(block.get("days"))
    if days <= 0:
        return "当前：无"
    regime = block.get("regime")
    regime = regime if isinstance(regime, str) and regime else "未知"
    start = _any_day(block.get("start_day"))
    end = _any_day(block.get("end_day"))
    if start and end:
        return f"当前：{regime} {days} 天（{start} ~ {end}）"
    return f"当前：{regime} {days} 天"


def _char_width(char: str) -> int:
    """单个字符的终端宽度；全角/宽字符算 2 列（与仓库其他定宽报表一致）。"""
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _display_width(text: str) -> int:
    """字符串的显示宽度（CJK 算 2）；不是 ``len``。"""
    return sum(_char_width(char) for char in text)


def _fit(line: str, width: int = MAX_LINE_WIDTH) -> str:
    """把一行压成单行并保证显示宽度 ``<= width``。

    两条防线：``" ".join(split())`` 压掉换行/制表符（否则一个坏档位名就能把
    报表撑成两行），再按显示宽度截断并补 ``…``。CJK 算 2 列，所以截断后
    ``len(line)`` 必然也 ``<= width`` —— 两种量法都不会超。
    """
    text = " ".join(str(line).split())
    if _display_width(text) <= width:
        return text
    if width < 2:
        return "-"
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


def format_calendar(summary: Mapping[str, object] | None,
                    rows: Iterable[object] | None = None) -> str:
    """人类可读的日历报表：总行 → 年度行 → 最长段三行。

    示例::

        区间 930 个交易日｜防御 385 (41%) / 中性 272 (29%) / 进攻 273 (29%)
        2023: 242 天｜防御 140 (58%) / 中性 67 (28%) / 进攻 35 (14%)
        最长防御：52 天（2026-09-01 ~ 2026-11-06）
        最长可买：45 天（2024-05-10 ~ 2024-07-05）
        当前：防御 52 天（2026-09-01 ~ 2026-11-06）

    ``rows`` 为 ``None`` 时**不输出年度行**（没有逐日行就算不出年度分布），
    其余三段仍输出：这样只拿 ``--json`` 的摘要也能渲染一份简报。``summary``
    的 ``days == 0`` 时返回 :data:`EMPTY_TEXT`（与 CLI 的空区间输出一致），
    不打印一串 0 让人误以为「查过且都是 0」。

    每一行最后都过 :func:`_fit`，显示宽度不超过 :data:`MAX_LINE_WIDTH`。

    Args:
        summary: :func:`regime_streak.summarize` 的返回值（或同构 dict）。
        rows: 逐日行（``collect_days`` 的输出），仅用于年度分组。

    Returns:
        多行文本，``\\n`` 分隔、末尾不带换行；空摘要返回 ``"无数据"``。
    """
    source = summary if isinstance(summary, Mapping) else {}
    days = _as_count(source.get("days"))
    counts = _counts_value(source.get("counts"))
    shares = _shares_value(source.get("shares"), counts, days)
    if days == 0:
        return EMPTY_TEXT

    lines = [_total_line(days, counts, shares)]
    if rows is not None:
        lines.extend(_year_lines(rows))
    lines.append(_segment_line("最长防御", _block_value(source.get("longest_defense"))))
    lines.append(_segment_line("最长可买", _block_value(source.get("longest_allow"))))
    lines.append(_current_line(_block_value(source.get("current"))))
    return "\n".join(_fit(line) for line in lines)


def build_json(summary: Mapping[str, object] | None) -> dict:
    """``--json`` 的载荷：固定七键，顺序与 ``summarize`` 一致。

    直接由 :func:`regime_streak.summarize` 派生，但在边界处把缺键/坏类型归一
    成稳定结构 —— 机器消费方不该因为上游某天少了一个键就改变 schema。

    Args:
        summary: :func:`regime_streak.summarize` 的返回值（或同构 dict）。

    Returns:
        ``{"days", "counts", "shares", "current", "longest_defense",
        "longest_allow"}``。
    """
    source = summary if isinstance(summary, Mapping) else {}
    days = _as_count(source.get("days"))
    counts = _counts_value(source.get("counts"))
    return {
        "days": days,
        "counts": counts,
        "shares": _shares_value(source.get("shares"), counts, days),
        "current": _block_value(source.get("current")),
        "longest_defense": _block_value(source.get("longest_defense")),
        "longest_allow": _block_value(source.get("longest_allow")),
    }


# ── CLI ───────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    """构造命令行解析器（单独暴露给单测）。

    ``--start`` / ``--end`` 不用 ``argparse`` 的 ``required``：那样缺参时
    argparse 会打印多行 usage，而本脚本约定「参数错只打一行 stderr」。
    """
    parser = argparse.ArgumentParser(
        prog="regime_calendar",
        description="按交易日重放大盘档位，输出年度分布与最长连续段（只读）。",
    )
    parser.add_argument("--start", metavar="YYYY-MM-DD", help="区间起点（含），必填")
    parser.add_argument("--end", metavar="YYYY-MM-DD", help="区间终点（含），必填")
    parser.add_argument("--json", action="store_true", help="输出 JSON 而不是文本报表")
    return parser


def _fail(message: str, code: int) -> int:
    """stderr 一行错误 + 返回码；不抛栈、不打日志。"""
    print(f"大盘档位日历：{message}", file=sys.stderr)
    return code


def main(argv: list[str] | None = None) -> int:
    """命令行入口。

    Args:
        argv: 参数列表；``None`` 时读 ``sys.argv[1:]``。

    Returns:
        ``0`` 正常（含空区间；文本模式打印「无数据」、``--json`` 打印零值
        载荷）；``1`` 取数 / 逐日回放失败；``2`` 参数错。
    """
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse 对 --help 抛 SystemExit(0)、未知参数抛 SystemExit(2)；
        # 转成返回值，方便单测直接断言 main() 的退出码。
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        start = _require_day(args.start, "--start")
        end = _require_day(args.end, "--end")
    except ValueError as exc:
        return _fail(str(exc), 2)
    if start > end:
        return _fail(f"--start {start} 晚于 --end {end}", 2)

    try:
        rows = collect_days(start, end)
    except Exception as exc:  # noqa: BLE001 - CLI 边界：任何取数失败都只报一行
        return _fail(f"逐日档位回放失败：{exc}", 1)

    summary = streak.summarize(rows)
    if args.json:
        # 空区间也输出结构完整的 JSON（days=0），保持 --json 永远是合法 JSON。
        sys.stdout.write(
            json.dumps(build_json(summary), ensure_ascii=False, indent=2) + "\n")
        return 0
    if not rows:
        sys.stdout.write(EMPTY_TEXT + "\n")
        return 0
    sys.stdout.write(format_calendar(summary, rows) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
