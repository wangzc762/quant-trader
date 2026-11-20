"""同候选、同一天「快速分析 vs 深度分析」的对照：归一化 + 统计 + 打印行。

为什么单独成模块
----------------
要做「同一个候选、同一天，快速那条和深度那条到底像不像」的复盘，得先能
把两边都归一成可比的东西。但真实输入很少是干净的 ``Signal``：没跑的那侧是
``None``，跑挂的那侧是一个 ``Exception``（或异常后拼出来的占位对象）。本模块
因此只做 duck typing 取字段，**不 import ``backend.models``** —— 这样它可以脱离
数据库、LLM 和 pydantic 配置单测，也不会因为 ``Signal`` 增字段而连带失败。

``agree_action is None`` 与 ``False`` 的区别（整个模块的核心）
-------------------------------------------------------------
- ``False``：两边**都给了动作**，且不相等 —— 已观测到的真实分歧，要计入分母。
- ``None``：至少一边没给动作（没跑 / 跑挂 / 占位对象）—— **不可比**，不是分歧。

所以统计里 ``agreement_rate`` 的分母是 ``with_both``（可比条数）而不是 ``pairs``
（输入条数）。否则一次分析失败就会把一致率往下拽，把「跑挂了」误读成「两边
看法不同」；深度分析本来就更少触发，这种误读会系统性低估深度侧的一致性。
``summarize`` 的 ``agree_action`` 只数 ``is True``，``None`` 和 ``False`` 都不进
分子。

一致率的统计判读
----------------
``agreement_rate`` 是个点估计，样本少的时候它读数太硬：3/3 和 30/30 都是
「100%」，但前者说明不了什么。所以 ``summarize`` 再给一个 ``agreement_ci``
（Wilson score interval，纯标准库）。不用 Wald（``p ± z*sqrt(p(1-p)/n)``）是
因为它在两端退化成一点：0/10 的 Wald 区间是 ``0–0``，读起来像「一致率绝不
可能是 0%」；Wilson 在 0 和 1 附近仍然给出有意义的宽度。``action_confusion``
则记下「深度给了什么 / 快速给了什么」的组合，分歧到底是哪个方向一眼可见。

约定
----
- 取不到的字段一律 ``None``；本模块任何公开函数都不抛异常。
- ``confidence`` 统一成 ``float``（``Decimal`` / 数字字符串一并转），
  ``NaN`` / ``inf`` 视为「没有这个数」，否则一个 NaN 就能把均值污染成 NaN。
- ``format_table`` 每行按东亚显示宽度 ≤ 100 列：``east_asian_width`` 的
  ``W``/``F``/``A`` 都按 2 列算。``A``（ambiguous，如 ``…``）在部分终端占 2 列，
  宁可保守 —— 输出本身也尽量不用 ambiguous 字符。
"""

from __future__ import annotations

import math
import unicodedata
from collections.abc import Mapping
from typing import Optional

#: 对照记录的键序（``dict`` 按此顺序构造，下游可以直接按列铺开）
PAIR_KEYS: tuple[str, ...] = (
    "code", "day",
    "fast_action", "fast_confidence", "fast_raw_action", "fast_raw_confidence",
    "deep_action", "deep_confidence", "deep_raw_action", "deep_raw_confidence",
    "agree_action", "agree_raw_action", "delta_confidence",
    "fast_seconds", "deep_seconds", "fast_error", "deep_error",
)

#: 归一化后的单侧键序
SIDE_KEYS: tuple[str, ...] = ("action", "confidence", "raw_action", "raw_confidence", "error")

#: 一行最多多少显示列
MAX_WIDTH = 100

#: 矩阵行最多列几种组合，其余折成「等 N 种」
MAX_MATRIX_ITEMS = 3

#: 混淆行最多列几组，其余折成「… 等 N 组」
MAX_CONFUSION_ITEMS = 5

#: Wilson 区间的默认 z（95% 双侧）
WILSON_Z = 1.96

#: Wilson 区间保留几位小数
WILSON_DIGITS = 3

_MATRIX_HEAD = "动作矩阵："
_CONFUSION_HEAD = "动作混淆："
_CI_HEAD = "一致率 95% 区间："
_CI_DASH = " – "
_GAP = "｜"


# ── 取值工具（全部不抛）─────────────────────────────────────────


def _field(value, name: str):
    """按 duck typing 取一个字段：``Mapping`` 用 ``get``，其余用 ``getattr``。

    取不到、属性不存在、属性 getter 自己抛异常，一律 ``None``。
    """
    if value is None:
        return None
    try:
        if isinstance(value, Mapping):
            return value.get(name)
        return getattr(value, name, None)
    except Exception:  # noqa: BLE001 - 属性 getter 可能抛任何东西
        return None


def _text(value) -> Optional[str]:
    """归一成去空白的 ``str``；空串、非字符串、取不到都算 ``None``。

    ``str`` 枚举（``class Action(str, Enum)``）也是 ``str`` 实例，``.strip()``
    会返回基类 ``str``，所以 ``f"{x}->{y}"`` 不会出现 ``Action.BUY->...``。
    """
    if value is None:
        return None
    if isinstance(value, str):
        try:
            text = value.strip()
        except Exception:  # noqa: BLE001
            return None
        return text or None
    try:
        inner = getattr(value, "value", None)
        if isinstance(inner, str):
            return inner.strip() or None
    except Exception:  # noqa: BLE001
        return None
    return None


def _number(value) -> Optional[float]:
    """归一成有限 ``float``；``bool`` / 非数字 / ``NaN`` / ``inf`` → ``None``。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            number = float(text)
        else:
            number = float(value)
    except Exception:  # noqa: BLE001 - Decimal 可以转，list/dict 不行
        return None
    return number if math.isfinite(number) else None


def _seconds(value) -> Optional[float]:
    """耗时：数字就转 ``float``，别的一律 ``None``（不四舍五入，原值更有用）。"""
    return _number(value)


def _label(value):
    """代码 / 日期这类标签：字符串去空白，别的原样透传（``None`` 保持 ``None``）。"""
    if isinstance(value, str):
        return value.strip() or None
    return value


def _int(value) -> int:
    """计数用：转不成整数就当 0。"""
    try:
        return int(value)
    except Exception:  # noqa: BLE001
        return 0


def _is_num(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _display_width(text: str) -> int:
    """东亚显示宽度：``W``/``F``/``A`` 记 2 列，其余 1 列。"""
    total = 0
    for char in text:
        total += 2 if unicodedata.east_asian_width(char) in ("W", "F", "A") else 1
    return total


def _clip(text: str, limit: int = MAX_WIDTH) -> str:
    """兜底：超宽就截断并加 ``...``（正常路径由构造时算好宽度，不该走到这里）。"""
    if _display_width(text) <= limit:
        return text
    keep = limit - 3
    if keep <= 0:
        return text[:limit]
    out = text
    while out and _display_width(out) > keep:
        out = out[:-1]
    return out + "..."


# ── 归一化 ──────────────────────────────────────────────────


def normalise_side(value) -> dict:
    """把一条 Signal（或 ``None`` / 异常 / dict）归一成单侧五键。

    - ``value is None`` → 五个键全 ``None``（这一侧没跑）。
    - ``value`` 是 ``Exception`` → ``action`` / ``confidence`` 为 ``None``，
      ``error`` 为 ``"类型名: 消息"``（这一侧跑挂了）。
    - ``dict`` / 任意对象 → 按同名键取；缺的、取不到的、类型不对的 → ``None``。
    - 占位对象自带 ``error`` 字符串时原样带出（dict 里的 ``"error"`` 同理）。

    绝不抛异常。
    """
    if isinstance(value, Exception):
        try:
            message = str(value)
        except Exception:  # noqa: BLE001
            message = ""
        return {
            "action": None,
            "confidence": None,
            "raw_action": None,
            "raw_confidence": None,
            # 与规格给的公式逐字一致：f"{类型名}: {原始消息}"
            "error": f"{type(value).__name__}: {message}",
        }

    if value is None:
        return {key: None for key in SIDE_KEYS}

    return {
        "action": _text(_field(value, "action")),
        "confidence": _number(_field(value, "confidence")),
        "raw_action": _text(_field(value, "raw_action")),
        "raw_confidence": _number(_field(value, "raw_confidence")),
        "error": _text(_field(value, "error")),
    }


def _agree(left, right) -> Optional[bool]:
    """双方都非 ``None`` 才比；任一侧 ``None`` → ``None``（不可比 ≠ 不一致）。"""
    if left is None or right is None:
        return None
    return left == right


def pair_record(code, day, fast, deep, *,
                fast_seconds=None, deep_seconds=None) -> dict:
    """合成一条对照记录，键序严格按 :data:`PAIR_KEYS`。

    ``agree_action`` / ``agree_raw_action``：双方都非 ``None`` 且相等才是
    ``True``；任一侧为 ``None`` → ``None``。
    ``delta_confidence``：两侧 ``confidence`` 都是数值时 ``deep - fast``
    （保留 4 位），否则 ``None``。符号即方向：正 = 深度更自信。
    """
    fast_side = normalise_side(fast)
    deep_side = normalise_side(deep)

    delta = None
    if fast_side["confidence"] is not None and deep_side["confidence"] is not None:
        delta = round(deep_side["confidence"] - fast_side["confidence"], 4)

    record = {
        "code": _label(code),
        "day": _label(day),
        "fast_action": fast_side["action"],
        "fast_confidence": fast_side["confidence"],
        "fast_raw_action": fast_side["raw_action"],
        "fast_raw_confidence": fast_side["raw_confidence"],
        "deep_action": deep_side["action"],
        "deep_confidence": deep_side["confidence"],
        "deep_raw_action": deep_side["raw_action"],
        "deep_raw_confidence": deep_side["raw_confidence"],
        "agree_action": _agree(fast_side["action"], deep_side["action"]),
        "agree_raw_action": _agree(fast_side["raw_action"], deep_side["raw_action"]),
        "delta_confidence": delta,
        "fast_seconds": _seconds(fast_seconds),
        "deep_seconds": _seconds(deep_seconds),
        "fast_error": fast_side["error"],
        "deep_error": deep_side["error"],
    }
    # 断言式自检：改 PAIR_KEYS 时立刻炸，而不是让下游按错位的列读数据
    assert tuple(record) == PAIR_KEYS, "pair_record 的键序必须与 PAIR_KEYS 一致"
    return record


# ── 统计 ────────────────────────────────────────────────────


def wilson_interval(successes, total, *,
                    z: float = WILSON_Z) -> tuple[Optional[float], Optional[float]]:
    """成功率的 Wilson score interval（默认 95%），两端各四舍五入到 3 位小数。

    - ``total <= 0``（或不是数字）→ ``(None, None)``：0 条样本没有区间可言，
      与 ``agreement_rate is None`` 是同一套「不可比」语义。
    - ``successes`` 先夹到 ``[0, total]``：调用方多算了一个也不会出现越界区间。
    - 结果再夹到 ``[0.0, 1.0]``：浮点误差不该印出 ``-0.000`` / ``1.001``。

    公式（``n = total``、``p = successes / n``）::

        centre = (p + z²/(2n)) / (1 + z²/n)
        half   = z * sqrt(p(1-p)/n + z²/(4n²)) / (1 + z²/n)

    手算校验：0/10 → (0.000, 0.278)；10/10 → (0.722, 1.000)；5/10 → (0.237, 0.763)。
    """
    n = _number(total)
    if n is None or n <= 0:
        return (None, None)

    hits = _number(successes)
    if hits is None:
        hits = 0.0
    hits = min(max(hits, 0.0), n)

    zz = _number(z)
    if zz is None or zz <= 0:
        zz = WILSON_Z

    p = hits / n
    denom = 1.0 + zz * zz / n
    centre = (p + zz * zz / (2.0 * n)) / denom
    half = (zz * math.sqrt(p * (1.0 - p) / n + zz * zz / (4.0 * n * n))) / denom
    low = round(min(max(centre - half, 0.0), 1.0), WILSON_DIGITS)
    high = round(min(max(centre + half, 0.0), 1.0), WILSON_DIGITS)
    return (low, high)


def summarize(pairs) -> dict:
    """归纳一组 :func:`pair_record` 的结果。

    返回键序固定：``pairs / with_both / agree_action / agree_raw_action /
    agreement_rate / mean_delta_confidence / matrix / codes``，
    之后追加 ``agreement_ci / action_confusion``（新键只许加在末尾，既有键序是
    下游按列铺开的契约）。

    - ``pairs``：输入条数；``with_both``：两侧 action 都非 ``None`` 的条数。
    - ``agree_action`` / ``agree_raw_action``：可比条目里标志为 ``True`` 的条数
      （``None`` 不可比、``False`` 是分歧，两者都不进分子）。记录本身缺这个
      标志时（手搓的 dict）按两侧动作重算，免得「一致」被静默算成「没记」。
    - ``agreement_rate``：``agree_action / with_both``，无可比条目 → ``None``
      （不是 0：0/0 没有「一致率」可言）。不四舍五入，展示层再格式化。
    - ``mean_delta_confidence``：非 ``None`` 的 delta 均值，保留 4 位；无样本
      → ``None``。
    - ``matrix``：``{"快速动作->深度动作": 计数}``，键按 ``(快速动作, 深度动作)``
      的字典序排列（不是按计数）。
    - ``codes``：去重保序的 ``code`` 列表（``None`` 不计入）。
    - ``agreement_ci``：``{"low": float|None, "high": float|None}``，用
      :func:`wilson_interval` 算的 95% 区间，分子分母与 ``agreement_rate``
      完全同一组（``agree_action / with_both``）；无可比条目 → 两个 ``None``。
    - ``action_confusion``：``{"<深度动作>|<快速动作>": 计数}``，只统计两侧
      action 都可比的条目，键按字典序，值恒为 ``int``。和 ``matrix`` 一样是
      同一批可比条目，只是把方向读成「深度 vs 快速」。

    空输入返回零值结构，且键一个不少（``format_table`` 依赖这一点）。
    """
    try:
        items = list(pairs or ())
    except TypeError:  # 不可迭代的输入当作空
        items = []

    total = len(items)
    with_both = 0
    agree_action = 0
    agree_raw_action = 0
    deltas: list[float] = []
    counts: dict[tuple[str, str], int] = {}
    codes: list = []
    seen = set()

    for row in items:
        fast_action = _text(_field(row, "fast_action"))
        deep_action = _text(_field(row, "deep_action"))
        comparable = fast_action is not None and deep_action is not None
        if comparable:
            with_both += 1
            # 只数 is True：None（不可比）与 False（分歧）都不进分子。
            # 手搓的 dict 可能没带 agree_action，那就按动作重算，别把「一致」
            # 静默算成「没记」。
            agreed = _field(row, "agree_action")
            if agreed is None:
                agreed = fast_action == deep_action
            if agreed is True:
                agree_action += 1

        # 原判一致也只在可比条目里数：展示行只有一个分母 M（可比条数），
        # 否则会出现「原判一致 5/3」这种自相矛盾的数字。
        if comparable:
            fast_raw = _text(_field(row, "fast_raw_action"))
            deep_raw = _text(_field(row, "deep_raw_action"))
            agreed_raw = _field(row, "agree_raw_action")
            if agreed_raw is None and fast_raw is not None and deep_raw is not None:
                agreed_raw = fast_raw == deep_raw
            if agreed_raw is True:
                agree_raw_action += 1

        delta = _number(_field(row, "delta_confidence"))
        if delta is not None:
            deltas.append(delta)

        if comparable:
            key = (fast_action, deep_action)
            counts[key] = counts.get(key, 0) + 1

        code = _label(_field(row, "code"))
        if code is not None:
            try:
                fresh = code not in seen
                if fresh:
                    seen.add(code)
            except TypeError:  # 不可哈希的代码，退化成线性查重
                fresh = code not in codes
            if fresh:
                codes.append(code)

    matrix = {f"{fast}->{deep}": counts[(fast, deep)] for fast, deep in sorted(counts)}

    ci_low, ci_high = wilson_interval(agree_action, with_both)

    # 方向固定成「深度|快速」：复盘时先看深度给了什么，再看快速给了什么。
    # 复用同一份 counts（同一批可比条目），不会出现「矩阵 5 条、混淆 4 条」。
    confusion: dict[str, int] = {}
    for (fast, deep), count in counts.items():
        key = f"{deep}|{fast}"
        confusion[key] = confusion.get(key, 0) + count
    action_confusion = {key: confusion[key] for key in sorted(confusion)}

    return {
        "pairs": total,
        "with_both": with_both,
        "agree_action": agree_action,
        "agree_raw_action": agree_raw_action,
        "agreement_rate": (agree_action / with_both) if with_both else None,
        "mean_delta_confidence": (round(sum(deltas) / len(deltas), 4) if deltas else None),
        "matrix": matrix,
        "codes": codes,
        # ↓ 新增键一律追加在末尾：既有键序不能动，否则按列读的调用方会静默错位。
        "agreement_ci": {"low": ci_low, "high": ci_high},
        "action_confusion": action_confusion,
    }


# ── 展示 ────────────────────────────────────────────────────


def _rate_text(rate) -> str:
    if not _is_num(rate):
        return "n/a"
    return f"{rate:.1%}"


def _mean_text(mean) -> str:
    if not _is_num(mean):
        return "平均置信度差 n/a（无样本）"
    if abs(mean) < 5e-5:
        return "平均置信度差 0.0000"
    return f"平均置信度差 {mean:+.4f}"


def _matrix_line(matrix) -> str:
    """非零组合按计数降序铺一行；最多 ``MAX_MATRIX_ITEMS`` 项，其余折成「等 N 种」。"""
    entries: list[tuple[str, int]] = []
    if isinstance(matrix, Mapping):
        for key, count in matrix.items():
            hits = _int(count)
            if hits <= 0:
                continue
            entries.append((str(key), hits))
    # 计数降序；同计数按组合名字典序，保证同一份数据每次打印一致
    entries.sort(key=lambda item: (-item[1], item[0]))

    if not entries:
        return _MATRIX_HEAD + "无"

    head = _MATRIX_HEAD
    parts: list[str] = []
    for index, (key, count) in enumerate(entries):
        if len(parts) >= MAX_MATRIX_ITEMS:
            break
        parts.append(f"{key} {count}")
        remaining = len(entries) - index - 1
        tail = f"{_GAP}等 {remaining} 种" if remaining else ""
        if _display_width(head + _GAP.join(parts) + tail) > MAX_WIDTH:
            parts.pop()
            break

    omitted = len(entries) - len(parts)
    if not parts:  # 单个组合都放不下（基本不会发生），至少别打印半行
        return _clip(head + f"等 {omitted} 种")
    text = head + _GAP.join(parts)
    if omitted:
        text += f"{_GAP}等 {omitted} 种"
    return _clip(text)


def _ci_line(interval, both) -> str:
    """一致率的 95% 区间；区间为 ``None`` 时写「n/a（可比 N 条）」。"""
    data = interval if isinstance(interval, Mapping) else {}
    low = data.get("low")
    high = data.get("high")
    if not (_is_num(low) and _is_num(high)):
        return f"{_CI_HEAD}n/a（可比 {_int(both)} 条）"
    return f"{_CI_HEAD}{low:.2f}{_CI_DASH}{high:.2f}（n={_int(both)}）"


def _confusion_line(confusion) -> str:
    """``深度|快速`` 的动作混淆，按计数降序铺一行；同计数按键字典序。

    最多列 ``MAX_CONFUSION_ITEMS`` 组，其余折成「… 等 N 组」（N 是没列出的组数）。
    """
    entries: list[tuple[str, int]] = []
    if isinstance(confusion, Mapping):
        for key, count in confusion.items():
            hits = _int(count)
            if hits <= 0:
                continue
            entries.append((str(key), hits))
    entries.sort(key=lambda item: (-item[1], item[0]))

    if not entries:
        return _CONFUSION_HEAD + "无"

    head = _CONFUSION_HEAD
    parts: list[str] = []
    for index, (key, count) in enumerate(entries):
        if len(parts) >= MAX_CONFUSION_ITEMS:
            break
        parts.append(f"{key} {count}")
        remaining = len(entries) - index - 1
        tail = f"{_GAP}… 等 {remaining} 组" if remaining else ""
        if _display_width(head + _GAP.join(parts) + tail) > MAX_WIDTH:
            parts.pop()
            break

    omitted = len(entries) - len(parts)
    if not parts:  # 一组都放不下（键被塞得超长），至少别打印半行
        return _clip(head + f"… 等 {omitted} 组")
    text = head + _GAP.join(parts)
    if omitted:
        text += f"{_GAP}… 等 {omitted} 组"
    return _clip(text)


def format_table(summary) -> list[str]:
    """把 :func:`summarize` 的结果铺成可直接打印的文本，每行 ≤ 100 显示列。

    有配对行的汇总输出六行：配对条数 / 动作一致率与原判一致 / 一致率 95% 区间 /
    动作混淆 / 平均置信度差 / 动作矩阵（矩阵最多列 3 种组合，混淆最多列 5 组，
    超出都折成「等 N」）。

    没有配对行的输入（``pairs == 0``，或只带旧键的老汇总 dict）仍然只出原来的
    四行：这两行新信息对「0 条样本」没有意义，硬塞只会让旧调用方多两行噪音。
    输入缺键、``None``、或者根本不是 dict 都不抛 —— 缺的当 0 / ``None``。
    """
    data = summary if isinstance(summary, Mapping) else {}

    total = _int(data.get("pairs"))
    both = _int(data.get("with_both"))
    agree = _int(data.get("agree_action"))
    agree_raw = _int(data.get("agree_raw_action"))

    lines = [
        f"配对 {total} 条（可比 {both} 条）",
        f"动作一致 {agree}/{both}（{_rate_text(data.get('agreement_rate'))}）"
        f"{_GAP}原判一致 {agree_raw}/{both}",
    ]
    # 只认「真的观测过配对行、且汇总带了新键」的输入：summarize([]) 与手搓的
    # 部分 dict 都退回四行，输出与加这个功能之前逐字节相同。
    if total > 0 and ("agreement_ci" in data or "action_confusion" in data):
        lines.append(_ci_line(data.get("agreement_ci"), both))
        lines.append(_confusion_line(data.get("action_confusion")))
    lines.append(_mean_text(data.get("mean_delta_confidence")))
    lines.append(_matrix_line(data.get("matrix")))
    return [_clip(line) for line in lines]


__all__ = [
    "PAIR_KEYS", "SIDE_KEYS", "MAX_WIDTH", "MAX_MATRIX_ITEMS",
    "MAX_CONFUSION_ITEMS", "WILSON_Z", "WILSON_DIGITS",
    "wilson_interval", "normalise_side", "pair_record", "summarize", "format_table",
]
