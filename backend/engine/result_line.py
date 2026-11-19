"""把当天信号台账压成一行人话（日报/推送用）。

输入约定
--------
``rows`` 是 ``storage.list_signals`` 风格的列表，**按 id 从新到旧**（该函数就是
``ORDER BY id DESC``）。同一代码当天出现多次时，第一次出现的才是最终结论，后面
的是被覆盖的旧版本 —— 本模块按这个顺序取第一条，并把重复条数记成「修订」。

为什么只做纯函数
----------------
日报正文的每一段都有测试夹具在盯，加一段就等于给十几个夹具加桩。本模块先提供
可单测的归纳逻辑，接线由调用方决定（接线时必须同步更新
``backend/tests/test_report_bypass_guard.py`` 的基线）。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Optional

BUY = "买入"
SELL = "卖出"
HOLD = "持有"

#: 已知动作，顺序即展示顺序
ACTIONS = (BUY, SELL, HOLD)

#: 展示时列出的代码上限（超出用「等」收尾，避免一行过长）
MAX_CODES = 5

#: 一行上限（显示宽度），超出即截断
MAX_WIDTH = 100


def _cell(row: Mapping) -> Optional[tuple[str, str]]:
    """取出 (代码, 动作)；缺字段或非字符串一律视为无效行。"""
    code = row.get("stock_code")
    action = row.get("action")
    if not isinstance(code, str) or not code.strip():
        return None
    if not isinstance(action, str) or not action.strip():
        return None
    return code.strip(), action.strip()


def latest_by_code(rows: Iterable[Mapping]) -> tuple[list[tuple[str, str]], int]:
    """按「先到先得」去重，返回 ``([(代码, 动作)...], 修订条数)``。"""
    seen: dict[str, str] = {}
    order: list[str] = []
    revised = 0
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        cell = _cell(row)
        if cell is None:
            continue
        code, action = cell
        if code in seen:
            revised += 1  # 同一代码的旧版本，被第一次出现的那条覆盖
            continue
        seen[code] = action
        order.append(code)
    return [(code, seen[code]) for code in order], revised


def filter_day(rows: Iterable[Mapping], day: str) -> list:
    """只留 ``created_at`` 以 ``day``（``YYYY-MM-DD``）开头的行，保持原顺序。

    为什么必须有这个函数：``latest_by_code`` 只按代码去重，如果拿跨天的行喂进来，
    同一个代码在不同交易日的记录会被误记成「修订」。调用方要么自己先按天过滤，
    要么把 ``day`` 传给 :func:`summarize` / :func:`format_line`。
    """
    if not day:
        return [row for row in rows or []]
    prefix = str(day)[:10]
    kept = []
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        created = row.get("created_at")
        if isinstance(created, str) and created[:10] == prefix:
            kept.append(row)
    return kept


def summarize(rows: Iterable[Mapping], *, day: Optional[str] = None) -> dict:
    """归纳当天结论。

    ``day`` 非空时先按 :func:`filter_day` 过滤，避免跨天数据把重复成交当成修订。
    返回键序固定：``买入 / 卖出 / 持有 / 代码 / 修订 / 合计``。
    ``代码`` 只列买入与卖出（持有太多、且不是「今天做了什么」）。
    """
    if day:
        rows = filter_day(rows, day)
    pairs, revised = latest_by_code(rows)
    buckets: dict[str, list[str]] = {BUY: [], SELL: [], HOLD: []}
    unknown = 0
    for code, action in pairs:
        if action in buckets:
            buckets[action].append(code)
        else:
            unknown += 1
    return {
        BUY: len(buckets[BUY]),
        SELL: len(buckets[SELL]),
        HOLD: len(buckets[HOLD]),
        "代码": {BUY: list(buckets[BUY]), SELL: list(buckets[SELL])},
        "修订": revised,
        # pairs 已经包含未知动作的代码，不再额外加 unknown
        "合计": len(pairs),
    }


def _codes_text(codes: list[str]) -> str:
    if not codes:
        return ""
    shown = codes[:MAX_CODES]
    text = "、".join(shown)
    if len(codes) > MAX_CODES:
        text += f" 等 {len(codes)} 只"
    return text


def format_line(rows: Iterable[Mapping], *, day: Optional[str] = None,
                quiet_when_idle: bool = False) -> str:
    """把当天结论压成一行；没有任何可识别信号时返回空串。

    形如 ``今日结论：买入 2（600519、000858）｜卖出 1（601398）｜持有 12｜修订 3``。
    ``day`` 非空时只统计该交易日（推荐总是传，否则跨天的重复代码会被算成修订）。

    ``quiet_when_idle=True`` 时，买卖都是 0 的日子返回空串 —— 日报里那一段
    已经有「为什么没买」在解释空仓原因，再挂一行「买入 0｜卖出 0｜持有 15」
    就是纯噪声。默认 False，保持老调用方的字节级行为不变。
    """
    summary = summarize(rows, day=day)
    if not summary["合计"]:
        return ""
    if quiet_when_idle and not summary[BUY] and not summary[SELL]:
        return ""
    parts = []
    for action in (BUY, SELL):
        codes = summary["代码"][action]
        count = summary[action]
        text = _codes_text(codes)
        parts.append(f"{action} {count}（{text}）" if text else f"{action} {count}")
    parts.append(f"持有 {summary[HOLD]}")
    if summary["修订"]:
        parts.append(f"修订 {summary['修订']}")
    line = "今日结论：" + "｜".join(parts)
    if len(line) > MAX_WIDTH:
        line = line[: MAX_WIDTH - 1] + "…"
    return line
