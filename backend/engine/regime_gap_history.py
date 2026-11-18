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


def _day_key(value) -> str:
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


# 字段 → 归一函数。`_record()` 按 RECORD_KEYS 逐键套用，键集合与顺序因此
# 不可能被某个分支写歪。
_FIELD_CAST = {
    "day": _day_key,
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


def _record(raw: dict) -> dict:
    """把任意 dict 压成「键恰好是 RECORD_KEYS、顺序一致」的一行。"""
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
    return _record(raw)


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
        day = _day_key(record.get("day"))
        if day:
            seen.add(day)

    lines: list[str] = []
    for record in items:
        if not isinstance(record, dict):
            continue
        day = _day_key(record.get("day"))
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
        day = _day_key(record.get("day"))
        if not day:
            skipped += 1
            continue
        by_day[day] = _record(record)

    rows = [by_day[day] for day in sorted(by_day)]
    if limit is not None:
        if limit <= 0:
            return [], skipped
        rows = rows[-limit:]
    return rows, skipped


# ── 展示 ──────────────────────────────────────────────────────────────────

def _display_width(text: str) -> int:
    """终端里的显示宽度（中日韩全角字符算 2 列）。"""
    return sum(2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
               for char in text)


def _cell(text: str, width: int) -> str:
    """截断/补齐到给定显示宽度；截断处补一个省略号。"""
    flat = " ".join(text.split())      # 手工写入的换行/制表符不能把表格撑破
    if _display_width(flat) > width:
        kept: list[str] = []
        used = 0
        for char in flat:
            char_width = 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
            if used + char_width > width - 1:
                break
            kept.append(char)
            used += char_width
        flat = "".join(kept) + "…"
    return flat + " " * max(width - _display_width(flat), 0)


def _signed(value, unit: str) -> str:
    """带符号的数字；没有数字写 ``-``（不是 0，也不是空白）。"""
    number = _num(value)
    if number is None:
        return "-"
    if number == 0:
        number = 0.0                 # 别让 -0.0 显示成 "-0.00"
    return f"{number:+.2f}{unit}"


def _conclusion(record: dict) -> str:
    """结论列：`line` 有就照抄，没有就是「可以买」。"""
    line = _line(record.get("line")).strip()
    return line or "可以买"


def _rows(rows) -> list[dict]:
    """把入参收敛成 dict 列表；不是可迭代的就当空。"""
    if rows is None or isinstance(rows, (str, bytes, dict)):
        return []
    try:
        items = list(rows)
    except TypeError:
        return []
    return [item for item in items if isinstance(item, dict)]


def _trend_line(records: list[dict]) -> str:
    """末尾的趋势总结：只看最近 3 行，挑第一个有两期以上数字的缺口。"""
    window = records[-_TREND_WINDOW:]
    if len(records) < 2:
        return f"样本不足（{len(records)} 行）"
    for key, label, unit in _TREND_FIELDS:
        series = [value for value in (_num(record.get(key)) for record in window)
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
    return f"样本不足（{len(records)} 行）"


def format_history(rows) -> str:
    """把历史行排成表：``日期 档位 均线 回撤 宽度 结论`` + 一行趋势总结。

    列宽按内容自适应（前五列有上限），每行不超过 100 列；缺数字的格子写
    ``-``，均线带 ``%``、回撤/宽度带 ``pp`` 且都带符号。空历史返回
    ``"暂无留痕"``。行的顺序就是入参顺序（``load_history`` 已按日期升序给好，
    这里不重排 —— 展示不该偷偷改调用方给的东西）。
    """
    records = _rows(rows)
    if not records:
        return "暂无留痕"

    headers = ("日期", "档位", "均线", "回撤", "宽度", "结论")
    cells = [(
        _day_key(record.get("day")) or "-",
        _text(record.get("regime")) or "-",
        _signed(record.get("ma_gap_pct"), "%"),
        _signed(record.get("dd_gap_pp"), "pp"),
        _signed(record.get("breadth_gap_pp"), "pp"),
        _conclusion(record),
    ) for record in records]

    widths = []
    for index, header in enumerate(headers[:5]):
        natural = max([_display_width(header)]
                      + [_display_width(row[index]) for row in cells])
        widths.append(min(natural, _CELL_LIMITS[index]))
    # 六个列之间有五个分隔符，剩下全给结论列（上面各列已封顶，至少还剩 40 列）。
    used = sum(widths) + len(_SEPARATOR) * (len(headers) - 1)
    widths.append(max(_MAX_WIDTH - used, 4))

    def _render(row: tuple[str, ...]) -> str:
        return _SEPARATOR.join(_cell(text, width) for text, width in zip(row, widths))

    lines = [_render(headers).rstrip()]
    for row in cells:
        lines.append(_render(row).rstrip())
    lines.append(_trend_line(records))
    return "\n".join(lines)
