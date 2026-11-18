"""大盘档位「连续段」的纯函数工具。

为什么要有这个模块
------------------
日报真正想说的不是「今天是什么档位」，而是「这一档已经持续了几天、历史上
最长的一次有多久」。``market_regime.regime_as_of()`` 只回答某一天的档位；
把逐日判定压成连续段这一层，原先由各个报表脚本各写一份，于是同一天的历史
最长防御在不同出口能差出几天（按日历日还是交易日、坏行算不算、并列取哪一
段）。这里把它收成只吃 ``list[dict]`` 的纯函数：不 import 任何 backend 模块、
不读库、不联网，只依赖标准库 —— 任何环境都能 import，测试也能直接钉住口径。

口径（调用方要知道的）
----------------------
* ``day`` 必须是严格 ``YYYY-MM-DD`` 的字符串且是真实日期；缺失、非字符串、
  非零填充写法（``2026-1-6``）、不存在的日期（``2026-02-30``）、以及非映射
  的行一律跳过，不抛异常。上游偶尔混进一行坏行，不该让整份日报打不出来。
* ``regime`` 只判断「是否等于 ``防御``」；其余任何值（``中性``、``进攻``、
  ``未知``、空串）都归入「可买」。``counts``/``shares`` 仍只统计固定的三个
  键，所以混入 ``未知`` 档时三项之和会小于 ``days`` —— 这是有意的：宁可少算，
  也不把没判出来的一天硬塞进某一档。
* ``days`` 是**有效行数**，不是自然日跨度；同一天出现两行就算两天（上游按
  交易日给行，重复日期属于上游的数据问题，本模块不替它去重）。
* 段按 ``day`` 升序压缩；并列最长时取**最早**出现的那一段（「历史最长」先
  发生先被记住，也保证同一份输入永远给同一个答案）。
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import date

#: 参与 ``counts`` / ``shares`` 的档位（顺序即返回 dict 的键序）。
REGIMES = ("防御", "中性", "进攻")

#: 唯一的「不可买」档位；判断用它做全等比较，不做别名/模糊匹配。
DEFENSE = "防御"

#: 段结构固定四键，顺序即 ``dict`` 的键序。
_BLOCK_KEYS = ("regime", "days", "start_day", "end_day")

_DAY_LEN = 10


# ── 输入归一化 ─────────────────────────────────────────────────────────────

def _is_day(value: object) -> bool:
    """``value`` 是否是严格 ``YYYY-MM-DD`` 的真实日期字符串。

    先卡长度与分隔符，再交给 ``date.fromisoformat`` 校验真实性：``strptime``
    会接受 ``2026-1-6`` 这种非零填充写法，而字典序排序要求零填充，混进来
    会让 ``2026-10-01`` 排到 ``2026-1-6`` 前面。
    """
    if not isinstance(value, str) or len(value) != _DAY_LEN:
        return False
    if value[4] != "-" or value[7] != "-":
        return False
    if not (value[0:4].isdigit() and value[5:7].isdigit()
            and value[8:10].isdigit()):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _regime_of(row: object) -> str:
    """行里的档位名；非字符串（含缺键）按空串处理。

    空串仍然算一个有效交易日（计入 ``days``），只是不计入三档 ``counts``：
    丢掉整天会让「区间内天数」与指数日线对不上，比显示成「未知档」更难排查。
    """
    if not isinstance(row, Mapping):
        return ""
    value = row.get("regime")
    return value if isinstance(value, str) else ""


def _valid_rows(rows: Iterable[object] | None) -> list[dict]:
    """过滤坏行并按 ``day`` 升序排序，返回 ``[{"day", "regime"}]``。

    ``rows`` 为 ``None`` / 不可迭代 / 里面全是坏行时返回 ``[]``：本模块是
    报表的最后一层，不能因为上游给了 ``None`` 就抛 ``TypeError``。
    """
    if rows is None:
        return []
    try:
        iterator = iter(rows)
    except TypeError:
        return []

    out: list[dict] = []
    for row in iterator:
        if not isinstance(row, Mapping):
            continue
        day = row.get("day")
        if not _is_day(day):
            continue
        out.append({"day": day, "regime": _regime_of(row)})
    # 稳定排序：同一天多行时保持上游给的先后顺序，结果可复现。
    out.sort(key=lambda item: item["day"])
    return out


def _blocks(clean: list[dict]) -> list[dict]:
    """把已排序的有效行压成连续段（相邻同档合并）。"""
    blocks: list[dict] = []
    for row in clean:
        if blocks and blocks[-1]["regime"] == row["regime"]:
            blocks[-1]["days"] += 1
            blocks[-1]["end_day"] = row["day"]
            continue
        blocks.append({
            "regime": row["regime"],
            "days": 1,
            "start_day": row["day"],
            "end_day": row["day"],
        })
    return blocks


def _empty_block() -> dict:
    """空段：没有该类型的段时返回它，而不是 ``None``（调用方不必判空）。"""
    return {key: ("" if key in ("regime", "start_day", "end_day") else 0)
            for key in _BLOCK_KEYS}


def _longest(blocks: list[dict], predicate: Callable[[dict], bool]) -> dict:
    """满足 ``predicate`` 的最长段；并列取最早的一段；没有则空段。"""
    best = _empty_block()
    for block in blocks:
        if not predicate(block):
            continue
        if block["days"] > best["days"]:
            best = dict(block)
    return best


# ── 公开 API ──────────────────────────────────────────────────────────────

def streaks(rows: Iterable[object] | None) -> list[dict]:
    """把逐日行压成连续段，每段 ``{"regime", "days", "start_day", "end_day"}``。

    输入行形如 ``{"day": "2026-11-06", "regime": "防御"}``，调用方可以乱序；
    坏行（``day`` 缺失/非字符串/非 ``YYYY-MM-DD``）直接跳过，不抛异常 ——
    日报是每天都要出的出口，一行脏数据不该让它整体失败。

    Args:
        rows: 逐日行；``None`` 按空输入处理。

    Returns:
        按 ``start_day`` 升序的连续段列表；空输入返回 ``[]``。
    """
    return [dict(block) for block in _blocks(_valid_rows(rows))]


def current(rows: Iterable[object] | None) -> dict:
    """最后一个交易日所在的那一段（即 ``streaks`` 的末段）。

    空输入返回空段 ``{"regime": "", "days": 0, "start_day": "", "end_day": ""}``，
    调用方可以无条件读 ``["regime"]`` / ``["days"]``。

    Args:
        rows: 逐日行；``None`` 按空输入处理。

    Returns:
        段结构的 ``dict``（新对象，改动它不会影响下一次调用）。
    """
    blocks = _blocks(_valid_rows(rows))
    return dict(blocks[-1]) if blocks else _empty_block()


def summarize(rows: Iterable[object] | None) -> dict:
    """整体摘要，供日报 / CLI / JSON 共用一份口径。

    键序固定为 ``days``、``counts``、``shares``、``current``、
    ``longest_defense``、``longest_allow``：

    * ``days``：有效行数（坏行不算）；
    * ``counts``：``{"防御", "中性", "进攻"}`` 三档天数，三个键总在；
    * ``shares``：同键占比 ``round(count/days, 3)``，``days == 0`` 时全 0.0；
    * ``current``：同 :func:`current`；
    * ``longest_defense``：最长 ``regime == "防御"`` 的段；
    * ``longest_allow``：最长非防御段（``中性`` / ``进攻`` / ``未知`` 都算
      「可买」，见 :data:`DEFENSE`）。

    并列最长取最早出现的一段。

    Args:
        rows: 逐日行；``None`` 按空输入处理。

    Returns:
        摘要 ``dict``；键序即上述顺序。
    """
    clean = _valid_rows(rows)
    blocks = _blocks(clean)
    days = len(clean)

    counts = {name: 0 for name in REGIMES}
    for row in clean:
        if row["regime"] in counts:
            counts[row["regime"]] += 1
    shares = {
        name: (round(counts[name] / days, 3) if days else 0.0)
        for name in REGIMES
    }

    return {
        "days": days,
        "counts": counts,
        "shares": shares,
        "current": dict(blocks[-1]) if blocks else _empty_block(),
        "longest_defense": _longest(blocks, lambda b: b["regime"] == DEFENSE),
        "longest_allow": _longest(blocks, lambda b: b["regime"] != DEFENSE),
    }


def format_line(summary: Mapping[str, object] | None) -> str:
    """日报里「闸门已关/已开 N 天」的一行；结构不可用时返回 ``""``。

    例：``闸门：已关 52 天（历史最长防御 52 天）``。

    「已关/已开」**只**由 ``current["regime"]`` 决定，不看 ``allow_buy``、
    也不看 ``longest_allow`` —— 那些是别的口径，混进来会让同一份档位在不同
    出口显示成两个状态。``days == 0`` 或结构损坏（缺键、类型不对、
    ``current.days <= 0``）时返回空串，调用方据此不显示这一行；这比打印
    「已开 0 天」安全：没有数据与「确认可以买」必须能区分。

    ``longest_defense.days == 0``（历史上从未防御过）是**合法**状态，会显示
    「历史最长防御 0 天」，不算结构损坏。

    Args:
        summary: :func:`summarize` 的返回值（或同构 dict）。

    Returns:
        一行文本；不可用时为空串。
    """
    if not isinstance(summary, Mapping):
        return ""

    days = summary.get("days")
    if not _positive_int(days):
        return ""

    cur = summary.get("current")
    if not isinstance(cur, Mapping):
        return ""
    regime = cur.get("regime")
    cur_days = cur.get("days")
    if not isinstance(regime, str) or not regime:
        return ""
    if not _positive_int(cur_days):
        return ""

    longest = summary.get("longest_defense")
    if not isinstance(longest, Mapping):
        return ""
    longest_days = longest.get("days")
    if not isinstance(longest_days, int) or isinstance(longest_days, bool):
        return ""
    if longest_days < 0:
        return ""

    state = "已关" if regime == DEFENSE else "已开"
    return f"闸门：{state} {cur_days} 天（历史最长防御 {longest_days} 天）"


def _positive_int(value: object) -> bool:
    """``value`` 是否为正整数（``bool`` 是 ``int`` 的子类，要单独排除）。"""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0
