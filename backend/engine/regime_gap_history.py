"""「离买入还差」的逐日留痕。

`regime_gap.resume_conditions()` 回答的是**今天**还差多少；日报只有当天一行，
明天就被覆盖，于是「缺口在收窄还是扩大」「防御档连续几天」没人答得上来。
本模块把那一行压成 JSONL 里的一天一条（`gap_record` + `append_history`），
再排成一张表（`format_history`），`load_history` 负责读回来。

三条口径：

1. 只记录，不改判定。`gap_record()` 是一次纯读取：不读行情、不落库、不抛异常
   （坏输入一律降级成 ``None``，落 JSON 就是 ``null``）。三个缺口数字来自
   `regime_gap.gap_numbers()`；它在旧部署里不存在，所以导入时用 ``getattr``
   探测一次，缺席时三个数字都给 ``None`` —— **不在本模块重算第二套公式**，
   两套公式迟早会跟真正的判定对不上。
2. 「没有」与「是 0」必须分得开。布尔字段只认真正的 ``True``/``False``，其余
   （缺字段、``1``、``"false"``）都是 ``None``；数字字段只认有限浮点数
   （``bool``/字符串/NaN/inf 都不算数）。这样看表的人不会把「没数据」读成
   「可以买」。
3. 落盘照 `backend/scripts/shadow_benchmark.py::append_history` 的先例：JSONL、
   按 `day` 去重、父目录自建、待写行先拼成一个字符串再追加模式一次 ``write``
   （中途失败不会留半行）、``encoding="utf-8", newline="\\n"``。不发明第二种写法。

写盘失败一律上抛：要不要静默由调用方决定（`job_defs._gap_history_append`
自己 catch —— 少一条历史可以，日报发不出去不行）。

展示口径只有一份
----------------
两个入口都要渲染同一批行：本模块的 `format_history()`（日报末尾的表）和
``backend/scripts/regime_gap_report.py``（CLI 报表）。文案各写一遍就一定会
「改一处忘一处」，所以表格与趋势句只在这里实现：

* :func:`render_table` —— 表头 + 数据行，``backend/scripts/regime_gap_report``
  在用。
* :func:`trend_sentence` —— 末尾那句趋势 / 「样本不足」，上面两个入口都在用
  （本模块接在表格末尾，CLI 放进 ``--json`` 的 ``summary.trend``）。
* :func:`row_cells`、:func:`signed_cell`、:func:`display_width`、:data:`COLUMNS`
  —— 单元格内容与宽度口径，两个入口共用。
* :func:`normalise_record`、:func:`day_key` —— 字段归一，CLI 的自读兜底
  （``_load_fallback``）也走这两个，避免「模块在 / 模块不在」读出两种口径。

**列宽故意没有统一**：本模块按内容自适应（前五列封顶，总宽 ≤100 列，整表左对
齐），CLI 用固定列宽 + 数字右对齐（94 列，多天输出才上下对齐）。两种布局是两
种用途，共用的是单元格、截断/补白与行拼装，宽度与对齐作为 ``widths`` /
``limits`` / ``aligns`` 参数传入 —— 强行统一会改掉其中一侧的每一行字节。

空历史同样由调用方定：:func:`render_table` 返回空串，:func:`format_history`
返回 :data:`EMPTY_TEXT`（「暂无留痕」），CLI 拿空串自己决定要不要打印。
"""
from __future__ import annotations

import json
import os
import unicodedata
from datetime import date, datetime, timedelta, timezone

from backend.engine import regime_gap

# 与仓库其他模块（job_defs/scheduler/retention…）同一口径：业务日期一律北京时间。
# 不用 `date.today()` —— 那是进程本地时区，容器或开发机换了 TZ 之后 `day` 会整体
# 错位一天，而 `append_history` 是按 `day` 去重的：错位一天就会写成两条。
SHANGHAI = timezone(timedelta(hours=8))

# 一行记录的全部键，顺序固定。落盘/读回/展示都以这个元组为准。
RECORD_KEYS = ("day", "regime_date", "regime", "allow_buy", "blocked", "degraded",
               "source", "ma_gap_pct", "dd_gap_pp", "breadth_gap_pp",
               "ma_ok", "dd_ok", "breadth_ok", "line")

# 导入时探测一次：并行落地的 `gap_numbers` 在旧部署里不存在，导入不该因此失败。
# 需要模拟「缺席」时直接替换这个属性（测试里 patch.object(模块, "gap_numbers", None)）。
gap_numbers = getattr(regime_gap, "gap_numbers", None)

_DAY_LEN = 10
_SEPARATOR = "  "
_MAX_WIDTH = 100
# 前五列的显示宽度上限；剩下的都留给「结论」，否则一行轻松超过 100 列。
_CELL_LIMITS = (10, 14, 8, 10, 8)
# 趋势总结的候选列：(键, 标签, 单位)。回撤缺口最贴近「还差多远」，优先展示。
_TREND_FIELDS = (("dd_gap_pp", "回撤缺口", "pp"),
                 ("ma_gap_pct", "均线缺口", "%"),
                 ("breadth_gap_pp", "宽度缺口", "pp"))
_TREND_WINDOW = 3


# ── 取值归一：只接受「真的像这个字段」的值，其余一律 None ──────────────────

def _today() -> str:
    """今天的**北京时间**日期（``YYYY-MM-DD``）。

    单独成函数，测试才能钉住「今天」。刻意不用 ``date.today()``：那是进程本地
    时区，UTC 容器的 00:30（北京 08:30）会被记成前一天，而 ``append_history``
    按 ``day`` 去重 —— 错位一天就等于两天的记录互相覆盖不了，还会被报表当成
    「防御持续了两天」。
    """
    return datetime.now(SHANGHAI).date().isoformat()


def _text(value) -> str | None:
    """取文本；非字符串、空白串都算「没有」。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _line(value) -> str:
    """`line` 是给人看的一句话；缺了就写空串（不是 None）。"""
    return value if isinstance(value, str) else ""


def _flag(value) -> bool | None:
    """三态布尔：只认 ``True``/``False``，别的一律 ``None``。

    不用 ``bool(value)``：``1``、``"false"``、``[]`` 都会被它悄悄变成某个
    确定答案，而留痕最怕的就是替一个没发生的状态背书。
    """
    if value is True:
        return True
    if value is False:
        return False
    return None


def _num(value) -> float | None:
    """取有限浮点数；``bool``/不能转换/NaN/±inf 一律当「没有这个数」。

    ``bool`` 要单独挡：它是 ``int`` 的子类，``float(True)`` 会得到 1.0。
    NaN 的比较恒为 False，所以 ``v > -inf and v < inf`` 一条就同时挡掉
    NaN 和 ±inf —— 不用 import math。
    """
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not (number > float("-inf") and number < float("inf")):
        return None
    return number


def day_key(value) -> str:
    """把 day 归一成严格的 ``YYYY-MM-DD``；认不出来返回空串。

    先卡长度和分隔符再交给 ``date.fromisoformat``：后者在 3.11+ 也接受
    ``20261118`` 这种紧凑写法，而这里要的是「文件里能一眼看出是哪一天」，
    形状不统一的历史文件没法排序。
    """
    if isinstance(value, str):
        text = value.strip()
    else:
        # date/datetime 也收；但不用 isinstance(value, date) —— 测试常把模块级
        # `date` 换掉来冻结「今天」，那会把 date 变成非类型对象。
        isoformat = getattr(value, "isoformat", None)
        if not callable(isoformat):
            return ""
        try:
            text = str(isoformat())
        except (TypeError, ValueError):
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


# 字段 → 归一函数。`normalise_record()` 按 RECORD_KEYS 逐键套用，键集合与顺序
# 因此不可能被某个分支写歪。
_FIELD_CAST = {
    "day": day_key,
    "regime_date": _text,
    "regime": _text,
    "allow_buy": _flag,
    "blocked": _flag,
    "degraded": _flag,
    "source": _text,
    "ma_gap_pct": _num,
    "dd_gap_pp": _num,
    "breadth_gap_pp": _num,
    "ma_ok": _flag,
    "dd_ok": _flag,
    "breadth_ok": _flag,
    "line": _line,
}


def normalise_record(raw: dict) -> dict:
    """把任意 dict 压成「键恰好是 RECORD_KEYS、顺序一致」的一行。

    缺键补 ``None``（``line`` 补空串）、多余键丢掉。CLI 的自读兜底也调用它，
    这样「模块在 / 模块不在」两条路读出来的行形状一致。
    """
    return {key: _FIELD_CAST[key](raw.get(key)) for key in RECORD_KEYS}


def _resume(regime: dict) -> dict:
    """`resume_conditions()` 的结果。

    那边已声明不抛异常，这里仍兜一层：留痕是锦上添花，不能反过来把日报带下水。
    """
    try:
        result = regime_gap.resume_conditions(regime)
    except Exception:  # noqa: BLE001 - 宁可这一天只有日期，也不要整篇日报失败
        return {}
    return result if isinstance(result, dict) else {}


def _ok_flags(result: dict) -> dict[str, bool | None]:
    """三条条件的 ok，按 ``key`` 取；取不到就是 None（不猜成 True/False）。"""
    flags: dict[str, bool | None] = {"ma": None, "drawdown": None, "breadth": None}
    conditions = result.get("conditions")
    if not isinstance(conditions, (list, tuple)):
        return flags
    for condition in conditions:
        if not isinstance(condition, dict):
            continue
        key = condition.get("key")
        if key in flags:
            flags[key] = _flag(condition.get("ok"))
    return flags


def _gap_values(regime: dict) -> dict:
    """`gap_numbers()` 的三个数；函数缺席/抛异常/返回非 dict 都当「没有」。"""
    fn = gap_numbers
    if not callable(fn):
        return {}
    try:
        values = fn(regime)
    except Exception:  # noqa: BLE001 - 数字是附加信息，不能因为它中断留痕
        return {}
    return values if isinstance(values, dict) else {}


# ── 对外：构造 / 追加 / 读回 / 展示 ────────────────────────────────────────

def gap_record(regime, *, day: str | None = None) -> dict:
    """把一份 regime dict 压成一行留痕（键恰好是 :data:`RECORD_KEYS`）。

    参数:
        regime: `market_regime.get_regime()` 返回的那份 dict；非 dict 或空 dict
            也接受 —— `resume_conditions()` 自己对坏输入就是「数据缺失（不阻断）」，
            这里照抄它的降级结果，不改写成第二套判定。
        day: 记录日期（``YYYY-MM-DD``）；``None`` 用本地今天。显式传入的日期
            同样要过校验，写不进去的（如 ``2026-02-30``）记成空串，交给
            :func:`append_history` 判非法，而不是悄悄改成今天。

    返回:
        键与顺序都等于 :data:`RECORD_KEYS` 的 dict；缺的字段是 ``None``，
        ``line`` 是空串。
    """
    source = regime if isinstance(regime, dict) else {}
    resume = _resume(source)
    flags = _ok_flags(resume)
    numbers = _gap_values(source)

    raw = {
        "day": _today() if day is None else day,
        "regime_date": source.get("date"),
        "regime": source.get("regime"),
        "allow_buy": source.get("allow_buy"),
        "blocked": resume.get("blocked"),
        "degraded": source.get("degraded"),
        "source": source.get("source"),
        "ma_gap_pct": numbers.get("ma_gap_pct"),
        "dd_gap_pp": numbers.get("dd_gap_pp"),
        "breadth_gap_pp": numbers.get("breadth_gap_pp"),
        "ma_ok": flags["ma"],
        "dd_ok": flags["drawdown"],
        "breadth_ok": flags["breadth"],
        "line": resume.get("line"),
    }
    return normalise_record(raw)


def _parse_record(text: str) -> dict | None:
    """一行 JSON → dict；空行/坏 JSON/非 dict 都返回 None。"""
    stripped = text.strip()
    if not stripped:
        return None
    try:
        record = json.loads(stripped)
    except (TypeError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def append_history(path, records) -> int:
    """把记录追加到 JSONL 历史文件；按 ``day`` 去重并返回实际写入行数。

    文件里已有的坏行（非 JSON、非 dict、``day`` 不合法）只跳过、不修改；同一批
    里的重复日期也只写第一条。所有待写行先拼成一个字符串，再以追加模式一次
    ``write`` 完成 —— 中途失败不会留下半行。父目录不存在时自动创建；读文件时
    只把 ``FileNotFoundError`` 当作「没有历史」，其余 IO 异常照常上抛。

    参数:
        path: JSONL 文件路径（``str`` 或路径对象）。
        records: 可迭代的记录 dict；坏项跳过。``None``/字符串/单个 dict 一律
            当成「没有要写的」。

    返回:
        实际写入的行数；没有新日期时返回 ``0``（此时不创建文件/目录）。
    """
    if records is None or isinstance(records, (str, bytes, dict)):
        items: list[object] = []
    else:
        try:
            items = list(records)
        except TypeError:
            items = []

    existing_text = ""
    try:
        with open(path, encoding="utf-8") as handle:
            existing_text = handle.read()
    except FileNotFoundError:
        existing_text = ""

    seen: set[str] = set()
    for line in existing_text.splitlines():
        record = _parse_record(line)
        if record is None:
            continue
        day = day_key(record.get("day"))
        if day:
            seen.add(day)

    lines: list[str] = []
    for record in items:
        if not isinstance(record, dict):
            continue
        day = day_key(record.get("day"))
        if not day or day in seen:
            continue
        lines.append(json.dumps(record, ensure_ascii=False, sort_keys=False) + "\n")
        seen.add(day)
    if not lines:
        return 0

    parent = os.path.dirname(os.fspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    payload = "".join(lines)
    if existing_text and not existing_text.endswith("\n"):
        # 上一行没换行就续写会在同一行拼出坏 JSON；先补一个换行再写。
        payload = "\n" + payload
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(payload)
    return len(lines)


def load_history(path, *, limit: int | None = None) -> tuple[list[dict], int]:
    """读回历史：按 ``day`` 升序、同一天只留最后一行。

    参数:
        path: JSONL 文件路径；不存在时返回 ``([], 0)``（不是错误）。
        limit: 只取最近 N 行（先排序再截尾）；``None`` 取全部，``<= 0`` 取空。

    返回:
        ``(rows, skipped)``。``rows`` 的每一项都是键/顺序等于
        :data:`RECORD_KEYS` 的 dict（文件里被手工加进来的多余键会被丢掉，缺的
        键补 ``None``）；``skipped`` 是跳过的坏行数 —— 空行不算坏行，不计入。

    同一天多行时保留**文件里靠后的那一行**：手工补写总是追加在末尾，后写的
    那份才是修正值。按天去重放在排序之前，所以「最后一行」就是文件里的顺序，
    与文件是否本来就按日期排好无关。
    """
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        return [], 0

    by_day: dict[str, dict] = {}
    skipped = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except (TypeError, ValueError):
            skipped += 1
            continue
        if not isinstance(record, dict):
            skipped += 1
            continue
        day = day_key(record.get("day"))
        if not day:
            skipped += 1
            continue
        by_day[day] = normalise_record(record)

    rows = [by_day[day] for day in sorted(by_day)]
    if limit is not None:
        if limit <= 0:
            return [], skipped
        rows = rows[-limit:]
    return rows, skipped


# ── 展示：表格 / 趋势句（两个入口共用，宽度策略是参数） ────────────────────

#: 表头六列，顺序固定。`format_history()` 与 CLI 报表引用的都是这一份。
COLUMNS = ("日期", "档位", "均线", "回撤", "宽度", "结论")

#: 缺失值占位符（日期 / 档位 / 数字通用）。
MISSING_CELL = "-"

#: 空历史的整句（`format_history([])` 的输出）。
EMPTY_TEXT = "暂无留痕"

#: 自适应布局下结论列的最小宽度（其余各列封顶后至少还剩 40 列，够用）。
_MIN_CONCLUSION_WIDTH = 4


def _char_width(char: str) -> int:
    """单个字符的终端宽度；全角/宽字符算 2 列。"""
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def display_width(text: str) -> int:
    """终端里的显示宽度（中日韩全角字符算 2 列）。"""
    return sum(_char_width(char) for char in text)


# 旧名保留：既有测试与调用方按 `_display_width` 引用它。
_display_width = display_width


def _field(record, key: str):
    """取一行的字段；非 dict 一律当没有这个字段（坏行不该让渲染抛异常）。"""
    return record.get(key) if isinstance(record, dict) else None


def _items(rows) -> list:
    """把入参收敛成 list；``None`` / 不可迭代当空。

    刻意**不筛元素**：非 dict 的一行会被渲染成整行 ``-``，与 CLI 自读路径对
    坏行的处理一致；要不要先过滤由调用方决定（`format_history` 会滤）。
    """
    if rows is None:
        return []
    try:
        return list(rows)
    except TypeError:
        return []


def _rows(rows) -> list[dict]:
    """把入参收敛成 dict 列表；不是可迭代的、或整段是字符串/字节/dict 都当空。

    `format_history` 用它先滤掉坏行：直接在日报正文里写一行 ``-`` 没有意义，
    而 CLI 报表要如实反映「文件里有这一行但字段全缺」，那边走
    :func:`render_table` 的「不筛元素」路径。
    """
    if rows is None or isinstance(rows, (str, bytes, dict)):
        return []
    try:
        items = list(rows)
    except TypeError:
        return []
    return [item for item in items if isinstance(item, dict)]


def _tidy_cell(text: str) -> str:
    """单元格先压成一行：手工写入的换行/制表符不能把表格撑成两行。"""
    return " ".join(text.split())


def _truncate_cell(text: str, width: int) -> str:
    """按显示宽度截断并补一个省略号；结果宽度不超过 ``width``。"""
    if display_width(text) <= width:
        return text
    if width < 2:
        # 放不下省略号时退回占位符；两种实际布局的列宽都 ≥ 4，走不到这里。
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


def _pad_cell(text: str, width: int, align: str) -> str:
    """按显示宽度补空格到 ``width``；已超宽就原样返回（截断由调用方先做）。"""
    gap = width - display_width(text)
    if gap <= 0:
        return text
    if align == "left":
        return text + " " * gap
    return " " * gap + text


def render_row(cells, widths, aligns=None) -> str:
    """把六个单元格按给定列宽/对齐拼成一行，并去掉行尾空格。"""
    parts: list[str] = []
    for index, (cell, width) in enumerate(zip(cells, widths)):
        align = aligns[index] if aligns is not None else "left"
        parts.append(_pad_cell(_truncate_cell(_tidy_cell(cell), width), width, align))
    return _SEPARATOR.join(parts).rstrip()


def signed_cell(value, unit: str) -> str:
    """带符号的数字；没有数字写 ``-``（不是 0，也不是空白）。"""
    number = _num(value)
    if number is None:
        return MISSING_CELL
    if number == 0:
        number = 0.0                 # 别让 -0.0 显示成 "-0.00"
    return f"{number:+.2f}{unit}"


def conclusion_cell(record) -> str:
    """结论列：`line` 有就照抄，没有就是「可以买」。"""
    return _line(_field(record, "line")).strip() or "可以买"


def row_cells(record) -> tuple[str, ...]:
    """一行报表的六个单元格，顺序与 :data:`COLUMNS` 一致。

    缺日期/档位写 ``-``，缺数字写 ``-``；``line`` 为空表示「可以买」。
    非 dict 的记录整行都是缺失值，不抛异常。
    """
    return (
        day_key(_field(record, "day")) or MISSING_CELL,
        _text(_field(record, "regime")) or MISSING_CELL,
        signed_cell(_field(record, "ma_gap_pct"), "%"),
        signed_cell(_field(record, "dd_gap_pp"), "pp"),
        signed_cell(_field(record, "breadth_gap_pp"), "pp"),
        conclusion_cell(record),
    )


def _fit_widths(cells, limits, max_width: int) -> list[int]:
    """按内容自适应列宽：前五列取「表头与内容」的较大值再封顶，其余给结论列。"""
    widths: list[int] = []
    for index, header in enumerate(COLUMNS[:5]):
        natural = max([display_width(header)]
                      + [display_width(row[index]) for row in cells])
        widths.append(min(natural, limits[index]))
    # 六个列之间有五个分隔符，剩下全给结论列（上面各列已封顶，至少还剩 40 列）。
    used = sum(widths) + len(_SEPARATOR) * (len(COLUMNS) - 1)
    widths.append(max(max_width - used, _MIN_CONCLUSION_WIDTH))
    return widths


def render_table(rows, *, widths=None, limits=_CELL_LIMITS, aligns=None,
                 max_width: int = _MAX_WIDTH) -> str:
    """表头 + 数据行；没有行时返回空串（空历史的整句由调用方决定）。

    两个入口共用这一份拼装，但**列宽策略不同**，所以宽度是对外参数：

    * :func:`format_history`（日报留痕）不传 ``widths``：按内容自适应 —— 前五列
      自然宽度封顶 :data:`_CELL_LIMITS`，结论列吃掉剩余宽度，总宽 ≤ ``max_width``
      （100），整表左对齐。短表不会在日报正文里拖出一条长尾。
    * ``backend/scripts/regime_gap_report.py`` 传 ``widths=COLUMN_WIDTHS`` 与
      ``aligns=...``：固定列宽、数字右对齐（94 列），多天输出才能上下对齐。

    两种布局的字节不同是**有意的**（同一份内容，两种用途）；共用的是单元格
    内容、截断/补白与行拼装，不是宽度 —— 把宽度统一成一种会改掉另一侧每一行。

    参数:
        rows: 可迭代的记录；``None`` 或不可迭代当空。非 dict 的元素不会丢，
            而是渲染成整行 ``-``；要不要先滤掉坏行由调用方决定。
        widths: 六列显示宽度；``None`` 走自适应。
        limits: 自适应时前五列的宽度上限（仅 ``widths is None`` 时使用）。
        aligns: 六列对齐方式（``"left"``/``"right"``）；``None`` 全左对齐。
        max_width: 自适应的总宽上限（仅 ``widths is None`` 时使用）。
    """
    items = _items(rows)
    if not items:
        return ""
    cells = [row_cells(item) for item in items]
    if widths is None:
        widths = _fit_widths(cells, limits, max_width)
    lines = [render_row(COLUMNS, widths, aligns)]
    lines.extend(render_row(cell, widths, aligns) for cell in cells)
    return "\n".join(lines)


def trend_sentence(rows) -> str:
    """末尾的趋势总结 / 「样本不足」；空历史是 :data:`EMPTY_TEXT`。

    只看最近 :data:`_TREND_WINDOW`（3）行，按 回撤 → 均线 → 宽度 的优先级挑第一
    个「至少有两期数字」的缺口，比较首尾：

    * 差 < -0.005：``近 3 行：回撤缺口 5.86 → 3.20（收窄 2.66pp）``；
    * 差 > 0.005：``（走阔 ...）``；
    * 否则 ``（持平）``。

    行数不足 2、或三个缺口都凑不出两期数字时写 ``样本不足（N 行）``，``N`` 是
    **传入的行数**（含坏行 —— 本函数不筛元素，与逐行渲染保持一致）。

    调用方：:func:`format_history` 把它接在表格末尾；``regime_gap_report`` 的
    ``--json`` 把它放进 ``summary.trend``。同一句话只在这一点生成。
    """
    items = _items(rows)
    if not items:
        return EMPTY_TEXT
    window = items[-_TREND_WINDOW:]
    if len(items) < 2:
        return f"样本不足（{len(items)} 行）"
    for key, label, unit in _TREND_FIELDS:
        series = [value for value in (_num(_field(record, key)) for record in window)
                  if value is not None]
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


def format_history(rows) -> str:
    """把历史行排成表：``日期 档位 均线 回撤 宽度 结论`` + 一行趋势总结。

    列宽按内容自适应（前五列有上限），每行不超过 100 列；缺数字的格子写
    ``-``，均线带 ``%``、回撤/宽度带 ``pp`` 且都带符号。空历史返回
    ``"暂无留痕"``。行的顺序就是入参顺序（``load_history`` 已按日期升序给好，
    这里不重排 —— 展示不该偷偷改调用方给的东西）。

    表格与趋势句都来自共用实现（:func:`render_table` / :func:`trend_sentence`），
    CLI 报表用同一份，只是换了列宽策略。
    """
    records = _rows(rows)
    if not records:
        return EMPTY_TEXT
    return "\n".join([render_table(records), trend_sentence(records)])
