"""资金可买性扫描：给定本金，候选里有多少买得起、能同时持有几只、满仓要多少钱。

为什么需要它
------------
生产账户只有约 5,582 元，单标上限 = 总资产 × 20% ≈ 1,116 元，A 股一手 = 100
股。于是「股价 > 11.16 元」的候选**一手都买不起** —— 这不是策略问题，是算术。
日常复盘只看「今天推荐了什么」，没人把这条算术固化成工具，所以「86 份文档里
93 个股票候选只有 17 个买得起（18.3%）」这类结论只能靠一次性脚本现算。

本脚本把三件事固定成**只读** CLI：

1. 候选里有多少比例买得起（分 ``stock`` / ``etf_broad`` / ``etf_sector`` /
   ``etf_strategy`` / ``unknown``）；
2. 给定本金最多能同时持有几只（受「单标上限 / 一手门槛 / 现金」三重约束）；
3. 想满仓 N 只需要多少本金。

口径（照此实现，不要按感觉改）
------------------------------
- **本金** ``capital``：命令行传入的账户总资产（元）。
- **单标上限** ``cap_per_name = round(capital × max_position_pct, 2)``；默认
  ``max_position_pct = 0.2``，与本项目风控的「单标 20%」同口径。
- **一手成本** = ``price × lot_size``，四舍五入到分；**一手门槛价** =
  ``cap_per_name / lot_size`` 按分**向下取整**（向上取整会印出一个其实买不起
  的价格；真正的判定始终是一手成本 ``<= cap_per_name``）。
- **买得起** = 一手成本 ``<= cap_per_name``（**含等号**）。所以价格正好等于
  ``cap_per_name / lot_size`` 时买得起，再高 0.01 元就买不起。
- **价格**只取候选里的 ``price`` 字段，**不读行情**（也就不需要 bar_store）。
- **``can_buy`` 字段刻意不用**：它是筛选当天按**真实**本金算出来的（``qty > 0``，
  且还会被 AI 否决 / 大盘闸门改写）。拿它当输入，``--capital`` 就失去意义了；
  本脚本要回答的是「换一个本金，候选会变成什么样」，所以只用价格重算。
- **无有效价格**：``price`` 缺失 / ``None`` / 布尔 / 字符串 / 0 / 负数 /
  NaN / Inf 一律不计入分母，只单独计数（文本里一行「另有 N 只无有效价格」）。
  把坏价格当 0 会算成「免费、买得起」，当缺价又会悄悄改变分母 —— 两种都会骗人。
- **可持只数** = 当天候选按一手成本**升序贪心**（先买最便宜的），每只必须
  一手成本 ``<= cap_per_name``，累计现金不超过本金；返回不超过 ``slots`` 的
  最大只数。按最便宜的先买对「只数」是最优的，不需要别的组合搜索。
- **满仓 N 只需要多少本金**：取当天最便宜的 N 只，所需本金
  ``C = max(Σ一手成本, 最贵一只 / max_position_pct)``，向上取整到分。
  第一项是现金约束，第二项是单标上限约束（``C × pct`` 必须够买最贵的那只）。
  跨日汇总取**最大值**（最难的一天，保证每天都满仓），文本另附**中位数**。
  少于 N 只有效价格的文档不参与反推（再多本金也变不出 N 只）。
- **天数分布**：``days.total`` 是文档份数（每份 = 一天），``with_full_slots``
  是「当天能同时买到 N 只」的天数，``median_slots`` 是逐日可持只数的中位数。

数据来源（全部只读）
--------------------
``screening_results``：``backend.scripts.recommendation_review.load_documents``
（惰性连库只在它内部；单测一律打桩，绝不连库、不读真实文件、不联网）。

用法
----
    python -m backend.scripts.capital_scan
    python -m backend.scripts.capital_scan --capital 5600,10000,20000
    python -m backend.scripts.capital_scan --capital 20000 --max-position-pct 0.3 --slots 4
    python -m backend.scripts.capital_scan --json > capital.json

``--capital`` 可传多个，文本逐块输出；``--json`` 单本金输出一个 dict，多本金输出
dict 列表（每个 dict 的键序都固定为 ``capital`` / ``cap_per_name`` /
``lot_price_cap`` / ``affordable`` / ``days`` / ``full_slot_capital`` /
``documents``）。

退出码
------
0 正常；2 参数不合法（本金 / 比例 / 一手 / 只数 / argparse）；1 读不到文档或
窗口里没有文档。
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import statistics
import sys
from collections.abc import Iterable, Mapping
from typing import Sequence

from backend.scripts.recommendation_review import display_width, load_documents

logger = logging.getLogger(__name__)

#: 默认本金（元）；命令行 ``--capital`` 的默认文本。
DEFAULT_CAPITAL = 5600.0
DEFAULT_CAPITAL_TEXT = "5600"
#: 单标上限占本金比例（与风控同口径）。
DEFAULT_MAX_POSITION_PCT = 0.2
#: A 股一手股数。
DEFAULT_LOT_SIZE = 100
#: 目标同时持有只数。
DEFAULT_SLOTS = 5
#: 文本行宽上限（**显示列**，汉字算 2 列）。
LINE_WIDTH = 100

#: 标的类型：顺序固定，也决定 JSON ``affordable`` 的键序；``unknown`` 兜底。
TYPE_KEYS = ("stock", "etf_broad", "etf_sector", "etf_strategy", "unknown")

#: 空输入时文本报表里的替代行。
EMPTY_AFFORDABLE_TEXT = "候选可买：没有可判断的候选（无候选或全部缺价）"
EMPTY_DAYS_TEXT = "可持只数：没有文档"


# ── 纯函数：数值归一化 ─────────────────────────────────────────────────────

def _number(value) -> float | None:
    """转成有限 float；布尔 / 字符串 / ``None`` / 坏值 / NaN / Inf 一律 None。

    为什么**不**接受字符串：``price`` 是落库时的数值字段，出现 ``"10.0"``
    说明上游已经坏了。悄悄 ``float()`` 只会把坏数据洗成正常读数。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _positive_int(value) -> int | None:
    """正整数（``"5"`` 也认）；布尔 / 0 / 负数 / 小数 / 坏值返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number > 0 else None


def _round2(value: float) -> float:
    """四舍五入到分（金额统一两位小数，避免浮点尾巴进 JSON）。"""
    return round(float(value), 2)


def _floor2(value: float) -> float:
    """按分**向下**取整；非有限值返回 0.0。"""
    if not math.isfinite(value):
        return 0.0
    return math.floor(round(value * 100.0, 6)) / 100.0


def _ceil2(value: float) -> float:
    """按分**向上**取整；非有限值返回 0.0。"""
    if not math.isfinite(value):
        return 0.0
    return math.ceil(round(value * 100.0, 6)) / 100.0


def _cents(value) -> int | None:
    """金额 → 分（整数）；非正 / 非数值返回 None。

    判定全部用整数分做，避免 ``0.1 + 0.2`` 这种浮点尾巴在边界上翻脸。
    """
    number = _number(value)
    if number is None or number <= 0:
        return None
    return int(round(number * 100))


# ── 纯函数：价格 / 类型 / 一手成本 ─────────────────────────────────────────

def candidate_price(candidate) -> float | None:
    """候选价格：必须是**正的有限数值**；其余（含布尔、字符串）一律 None。"""
    if not isinstance(candidate, Mapping):
        return None
    value = candidate.get("price")
    number = _number(value)
    if number is None or number <= 0:
        return None
    return number


def lot_cost(candidate, lot_size: int = DEFAULT_LOT_SIZE) -> float | None:
    """候选一手成本（元，两位小数）；价格/手数非法 → None。

    返回 None 而不是 0：0 会被下游当成「免费」，从而错算成买得起。
    """
    price = candidate_price(candidate)
    shares = _positive_int(lot_size)
    if price is None or shares is None:
        return None
    cost = price * shares
    if not math.isfinite(cost) or cost <= 0:
        return None
    return _round2(cost)


def classify_type(candidate) -> str:
    """候选的标的类型，一律落进 ``TYPE_KEYS`` 之一（认不出 → ``unknown``）。

    缺失 / ``None`` / 空串 / ``"nan"`` / 大小写 / 前后空格都归一；**不抛异常**
    —— 类型只是分组维度，坏值不该让整次扫描失败。
    """
    if not isinstance(candidate, Mapping):
        return "unknown"
    raw = candidate.get("instrument_type")
    if raw is None:
        return "unknown"
    text = str(raw).strip().lower()
    return text if text in TYPE_KEYS else "unknown"


def group_by_type(candidates) -> dict[str, list]:
    """把候选按类型分桶；五个键**总是**都在（顺序 = ``TYPE_KEYS``）。"""
    buckets: dict[str, list] = {key: [] for key in TYPE_KEYS}
    for candidate in _candidates(candidates):
        buckets[classify_type(candidate)].append(candidate)
    return buckets


def _candidates(value) -> list:
    """把「一个候选 / 候选列表 / 坏值」统一成 list（坏值 → 空列表）。"""
    if isinstance(value, Mapping):
        return [value]
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        return []
    try:
        return list(value)
    except TypeError:  # pragma: no cover - 迭代器自己炸了也只当空池
        return []


def _documents(docs) -> list:
    """把文档集合统一成 list（单份 Mapping 也认；坏值 → 空列表）。"""
    if isinstance(docs, Mapping):
        return [docs]
    if isinstance(docs, (str, bytes)) or not isinstance(docs, Iterable):
        return []
    try:
        return list(docs)
    except TypeError:  # pragma: no cover
        return []


# ── 纯函数：单标上限 / 一手门槛 ─────────────────────────────────────────────

def position_cap(capital, max_position_pct: float = DEFAULT_MAX_POSITION_PCT) -> float:
    """单标上限（元，两位小数）；本金/比例非法 → 0.0。"""
    amount = _number(capital)
    pct = _number(max_position_pct)
    if amount is None or pct is None or amount <= 0 or pct <= 0:
        return 0.0
    return _round2(amount * pct)


def lot_price_cap(cap_per_name, lot_size: int = DEFAULT_LOT_SIZE) -> float:
    """一手门槛价（元，按分**向下**取整）；参数非法 → 0.0。

    只是展示上限：恰好等于该价格的股票一手成本 ``<= cap_per_name``，买得起；
    真正的判定始终是 ``lot_cost(...) <= cap_per_name``（见 ``affordable_stats``）。
    """
    cap = _number(cap_per_name)
    shares = _positive_int(lot_size)
    if cap is None or cap <= 0 or shares is None:
        return 0.0
    return _floor2(cap / shares)


# ── 纯函数：买得起比例 / 可持只数 / 满仓本金 ───────────────────────────────

def affordable_stats(candidates_by_type, cap_per_name,
                     lot_size: int = DEFAULT_LOT_SIZE) -> dict[str, dict]:
    """按类型统计「买得起 / 有有效价格的总数 / 比例」。

    Args:
        candidates_by_type: ``{类型: 候选列表}``；单候选、``None``、坏值都容错。
            非标准类型键统一并入 ``unknown``（不丢样本）。
        cap_per_name: 单标上限金额（元）。
        lot_size: 一手股数。

    Returns:
        ``{类型: {"buyable": int, "total": int, "ratio": float | None}}``，
        键序固定 = ``TYPE_KEYS``。``total`` 只算**有有效价格**的候选；一只都
        没有时 ``ratio`` 是 ``None``（不是 0 —— 「没有样本」与「0% 买得起」是
        两件事）。
    """
    cap_cents = _cents(cap_per_name) or 0
    buckets: dict[str, list] = {key: [] for key in TYPE_KEYS}
    if isinstance(candidates_by_type, Mapping):
        for key, items in candidates_by_type.items():
            target = key if key in TYPE_KEYS else "unknown"
            buckets[target].extend(_candidates(items))

    stats: dict[str, dict] = {}
    for key in TYPE_KEYS:
        buyable = total = 0
        for candidate in buckets[key]:
            cost = lot_cost(candidate, lot_size)
            if cost is None:
                continue
            total += 1
            if _cents(cost) is not None and _cents(cost) <= cap_cents:
                buyable += 1
        stats[key] = {
            "buyable": buyable,
            "total": total,
            "ratio": round(buyable / total, 4) if total else None,
        }
    return stats


def max_slots(day_candidates, cap_per_name, lot_size, cash, slots) -> int:
    """当天最多能同时持有几只（受单标上限 / 现金 / 目标只数约束）。

    贪心：先买一手最便宜的，直到现金不够或达到 ``slots``。对「最大化只数」
    这个目标，按成本升序取就是最优解。

    Args:
        day_candidates: 当天候选（列表 / 单候选 / 坏值）。
        cap_per_name: 单标上限金额（元）；一手成本严格大于它的候选不可买。
        lot_size: 一手股数。
        cash: 可用现金（元），通常就是本金。
        slots: 目标只数上限。

    Returns:
        可同时持有的只数（``0`` 到 ``slots``）。
    """
    limit = _positive_int(slots)
    cap_cents = _cents(cap_per_name)
    cash_cents = _cents(cash)
    if limit is None or cap_cents is None or cash_cents is None:
        return 0

    affordable: list[int] = []
    for candidate in _candidates(day_candidates):
        cost = lot_cost(candidate, lot_size)
        cents = _cents(cost)
        if cents is None or cents > cap_cents:
            continue
        affordable.append(cents)

    affordable.sort()
    used = 0
    count = 0
    for cents in affordable:
        if count >= limit:
            break
        if used + cents > cash_cents:
            break
        used += cents
        count += 1
    return count


def capital_for_slots(day_candidates, lot_size: int = DEFAULT_LOT_SIZE,
                      slots: int = DEFAULT_SLOTS,
                      max_position_pct: float = DEFAULT_MAX_POSITION_PCT) -> float | None:
    """当天想满仓 ``slots`` 只所需的**最小本金**（元，向上取整到分）。

    取当天最便宜的 ``slots`` 只（一手成本升序）：

        C = max(Σ 一手成本, 最贵一只 / max_position_pct)

    第一项是现金约束（钱够买全部），第二项是单标上限约束（``C × pct`` 必须
    够买最贵的那只）。两项都满足时，用 ``C`` 跑 ``max_slots`` 正好得到
    ``slots`` —— 两者互为逆（见单测）。

    Returns:
        所需本金；当天不足 ``slots`` 只有效价格时返回 ``None``（再多钱也变不出
        ``slots`` 只）。
    """
    limit = _positive_int(slots)
    pct = _number(max_position_pct)
    if limit is None or pct is None or not (0.0 < pct <= 1.0):
        return None

    costs: list[float] = []
    for candidate in _candidates(day_candidates):
        cost = lot_cost(candidate, lot_size)
        if cost is not None:
            costs.append(cost)
    costs.sort()
    if len(costs) < limit:
        return None

    chosen = costs[:limit]
    cash_need = sum(chosen)
    cap_need = chosen[-1] / pct
    return _ceil2(max(cash_need, cap_need))


# ── 纯函数：汇总 / 文本 / JSON ─────────────────────────────────────────────

def summarize(docs, capital, max_position_pct: float = DEFAULT_MAX_POSITION_PCT,
              lot_size: int = DEFAULT_LOT_SIZE,
              slots: int = DEFAULT_SLOTS) -> dict:
    """把一批筛选文档汇成一份可渲染的摘要（纯函数，不连库）。

    Args:
        docs: ``load_documents`` 返回的文档列表（按日升序，但不依赖顺序）。
        capital: 本金（元）。
        max_position_pct: 单标上限比例。
        lot_size: 一手股数。
        slots: 目标同时持有只数。

    Returns:
        含以下键的 dict（``format_report`` / ``build_json`` 的输入）：

        - ``capital`` / ``cap_per_name`` / ``lot_price_cap``
        - ``affordable``：``affordable_stats`` 的结果
        - ``days``：``{total, with_full_slots, median_slots}``
        - ``full_slot_capital``：逐日反推本金的最大值（无可用日 → ``None``）
        - ``full_slot_capital_median``：同上口径的中位数（文本用）
        - ``documents``：文档份数
        - ``missing_price``：无有效价格的候选数（不进分母，单独报）
        - ``slots`` / ``lot_size`` / ``max_position_pct``：渲染用的入参快照
    """
    capital_value = _number(capital)
    if capital_value is None or capital_value <= 0:
        capital_value = 0.0
    cap = position_cap(capital_value, max_position_pct)
    threshold = lot_price_cap(cap, lot_size)
    limit = _positive_int(slots)
    items = _documents(docs)

    pooled: dict[str, list] = {key: [] for key in TYPE_KEYS}
    per_day_slots: list[int] = []
    per_day_capital: list[float] = []
    missing_price = 0

    for doc in items:
        raw = doc.get("candidates") if isinstance(doc, Mapping) else None
        candidates = _candidates(raw)
        for candidate in candidates:
            pooled[classify_type(candidate)].append(candidate)
            if candidate_price(candidate) is None:
                missing_price += 1
        per_day_slots.append(
            max_slots(candidates, cap, lot_size, capital_value, slots))
        need = capital_for_slots(candidates, lot_size, slots, max_position_pct)
        if need is not None:
            per_day_capital.append(need)

    affordable = affordable_stats(pooled, cap, lot_size)
    day_total = len(items)
    full_days = (sum(1 for count in per_day_slots if count >= limit)
                 if limit is not None else 0)

    return {
        "capital": float(capital_value),
        "cap_per_name": cap,
        "lot_price_cap": threshold,
        "affordable": affordable,
        "days": {
            "total": day_total,
            "with_full_slots": full_days,
            "median_slots": (float(statistics.median(per_day_slots))
                             if per_day_slots else None),
        },
        "full_slot_capital": (max(per_day_capital) if per_day_capital else None),
        "full_slot_capital_median": (float(statistics.median(per_day_capital))
                                     if per_day_capital else None),
        "documents": day_total,
        "missing_price": missing_price,
        "slots": limit if limit is not None else 0,
        "lot_size": _positive_int(lot_size),
        "max_position_pct": _number(max_position_pct),
    }


def build_json(summary) -> dict:
    """摘要 → JSON 友好 dict（键序固定，供 ``json.dumps`` 逐字节比对）。"""
    if not isinstance(summary, Mapping):
        summary = {}
    affordable = summary.get("affordable")
    if not isinstance(affordable, Mapping):
        affordable = {}
    days = summary.get("days")
    if not isinstance(days, Mapping):
        days = {}

    by_type: dict[str, dict] = {}
    for key in TYPE_KEYS:
        row = affordable.get(key)
        if not isinstance(row, Mapping):
            row = {}
        by_type[key] = {
            "buyable": int(row.get("buyable") or 0),
            "total": int(row.get("total") or 0),
            "ratio": row.get("ratio"),
        }

    need = _number(summary.get("full_slot_capital"))
    return {
        "capital": _number(summary.get("capital")) or 0.0,
        "cap_per_name": _number(summary.get("cap_per_name")) or 0.0,
        "lot_price_cap": _number(summary.get("lot_price_cap")) or 0.0,
        "affordable": by_type,
        "days": {
            "total": int(days.get("total") or 0),
            "with_full_slots": int(days.get("with_full_slots") or 0),
            "median_slots": _number(days.get("median_slots")),
        },
        "full_slot_capital": need,
        "documents": int(summary.get("documents") or 0),
    }


def _clip_width(text: str, width: int = LINE_WIDTH) -> str:
    """按显示宽度截到 ``width`` 列；真截断时用 ``…`` 收尾。"""
    if display_width(text) <= width:
        return text
    if width <= 0:
        return ""
    kept: list[str] = []
    used = 0
    for char in text:
        size = display_width(char)
        if used + size > width - 1:
            break
        kept.append(char)
        used += size
    return "".join(kept) + "…"


def _flow(prefix: str, parts: Sequence[str], separator: str = "｜",
          width: int = LINE_WIDTH) -> list[str]:
    """把 ``parts`` 用分隔符挂在 ``prefix`` 后，超宽折行（悬挂缩进）。"""
    lines: list[str] = []
    indent = " " * display_width(prefix)
    line = prefix
    started = False
    for part in parts:
        piece = part if not started else separator + part
        if started and display_width(line + piece) > width:
            lines.append(line)
            line = indent + part
        else:
            line += piece
        started = True
    lines.append(line)
    return lines


def _money(value) -> str:
    """金额文本：整数不带小数（``5,600``），否则两位小数（``10,000.50``）。"""
    number = _number(value)
    if number is None:
        return "0"
    if abs(number - round(number)) < 1e-9:
        return f"{int(round(number)):,}"
    return f"{number:,.2f}"


def _trim_number(value) -> str:
    """只数的文本：整数不带小数（``1``），否则保留一位（``1.5``）。"""
    number = _number(value)
    if number is None:
        return "n/a"
    if abs(number - round(number)) < 1e-9:
        return f"{int(round(number)):,}"
    return f"{number:,.1f}"


def _percent(ratio) -> str:
    """比例 → 整数百分比文本（``0.1827`` → ``18%``）；缺样本 → ``n/a``。"""
    number = _number(ratio)
    if number is None:
        return "n/a"
    return f"{number * 100:.0f}%"


def format_report(summary) -> str:
    """单份摘要 → 文本报表（每行 <= ``LINE_WIDTH`` 显示列，同一输入逐字符稳定）。"""
    if not isinstance(summary, Mapping):
        summary = {}

    threshold = _number(summary.get("lot_price_cap"))
    threshold_text = f"{threshold:.2f}" if threshold is not None else "0.00"
    slots = _positive_int(summary.get("slots")) or DEFAULT_SLOTS
    lines = [
        f"本金 {_money(summary.get('capital'))} 元"
        f"｜单标上限 {_money(summary.get('cap_per_name'))} 元"
        f"｜一手门槛 ≤{threshold_text} 元"
    ]

    affordable = summary.get("affordable")
    if not isinstance(affordable, Mapping):
        affordable = {}
    parts: list[str] = []
    for key in TYPE_KEYS:
        row = affordable.get(key)
        if not isinstance(row, Mapping):
            continue
        total = int(row.get("total") or 0)
        if total <= 0:
            continue                     # 没有样本的类型不占行宽
        buyable = int(row.get("buyable") or 0)
        parts.append(f"{key} {buyable}/{total} ({_percent(row.get('ratio'))})")
    if parts:
        lines.extend(_flow("候选可买：", parts))
    else:
        lines.append(EMPTY_AFFORDABLE_TEXT)

    missing = summary.get("missing_price")
    if isinstance(missing, int) and not isinstance(missing, bool) and missing > 0:
        lines.append(f"（另有 {missing} 只候选无有效价格，不计入分母）")

    days = summary.get("days")
    if not isinstance(days, Mapping):
        days = {}
    total_days = int(days.get("total") or 0)
    if total_days <= 0:
        lines.append(EMPTY_DAYS_TEXT)
    else:
        full_days = int(days.get("with_full_slots") or 0)
        median_slots = _trim_number(days.get("median_slots"))
        lines.append(
            f"可持只数：有 {full_days}/{total_days} 天能同时买到 {slots} 只；"
            f"中位 {median_slots} 只")

    need = _number(summary.get("full_slot_capital"))
    if need is None:
        lines.append(f"满仓 {slots} 只需要：没有一天有 ≥{slots} 只有效价格")
    else:
        median_need = _number(summary.get("full_slot_capital_median"))
        suffix = f"；中位约 {_money(median_need)} 元" if median_need is not None else ""
        lines.append(
            f"满仓 {slots} 只需要：约 {_money(need)} 元"
            f"（按最难一天反推{suffix}）")

    return "\n".join(_clip_width(line) for line in lines)


# ── 参数解析 ────────────────────────────────────────────────────────────────

def parse_capital(text) -> list[float]:
    """解析 ``"5600,10000"`` → ``[5600.0, 10000.0]``；非法抛 ``ValueError``。

    空项（``"5600,"``）、非数字（``"abc"``）、非正数（``0`` / ``-1``）以及
    NaN / Inf 都是非法 —— 本金是整套算术的起点，这里必须严格。
    """
    raw = "" if text is None else str(text)
    pieces = [piece.strip() for piece in raw.split(",")]
    if not pieces or any(not piece for piece in pieces):
        raise ValueError("--capital 必须是逗号分隔的正数，不能有空项")
    values: list[float] = []
    for piece in pieces:
        try:
            value = float(piece)
        except (TypeError, ValueError):
            raise ValueError(f"--capital 里的 {piece!r} 不是数字") from None
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"--capital 必须是正数（收到 {piece!r}）")
        values.append(value)
    return values


def build_parser() -> argparse.ArgumentParser:
    """构造命令行解析器（单独暴露给单测）。"""
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.capital_scan",
        description="按本金扫描候选池：一手门槛、可买比例、可同时持有几只、满仓需要多少本金。",
        epilog="只读：不写库、不联网、不读行情（价格取筛选文档里的 price 字段）。",
    )
    parser.add_argument(
        "--capital", default=DEFAULT_CAPITAL_TEXT, metavar="5600,10000",
        help="本金（元），逗号分隔可传多个，默认 5600",
    )
    parser.add_argument(
        "--max-position-pct", type=float, default=DEFAULT_MAX_POSITION_PCT,
        metavar="0.2", help="单标上限占本金比例，(0, 1]，默认 0.2",
    )
    parser.add_argument(
        "--lot-size", type=int, default=DEFAULT_LOT_SIZE, metavar="100",
        help="一手股数，正整数，默认 100",
    )
    parser.add_argument(
        "--slots", type=int, default=DEFAULT_SLOTS, metavar="5",
        help="目标同时持有只数，正整数，默认 5",
    )
    parser.add_argument(
        "--json", action="store_true",
        help="输出 JSON（键序固定）；多本金时输出 dict 列表",
    )
    return parser


def _fail(message: str, code: int) -> int:
    """stderr 一行原因 + 返回码；不抛栈。"""
    print(f"资金扫描：{message}", file=sys.stderr)
    return code


def _tolerant_streams() -> None:
    """把 stdout / stderr 的编码错误降级成替换字符。

    控制台代码页不认中文时（例如 cp1252），``print`` 会抛 UnicodeEncodeError，
    整条命令崩在最后一秒。降级成 ``?`` 比丢掉整张表好。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue                  # StringIO / 管道包装：没有 reconfigure 就跳过
        try:
            reconfigure(errors="replace")
        except Exception:             # noqa: BLE001 - 编码设置失败不该影响扫描
            pass


def main(argv=None) -> int:
    """命令行入口；返回码见模块 docstring（0 / 1 / 2）。"""
    parser = build_parser()
    _tolerant_streams()               # 放在 parse_args 前：--help 也要能打印中文
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        capitals = parse_capital(args.capital)
    except ValueError as exc:
        return _fail(str(exc), 2)
    pct = args.max_position_pct
    if not math.isfinite(pct) or not (0.0 < pct <= 1.0):
        return _fail("--max-position-pct 必须落在 (0, 1] 之间", 2)
    if args.lot_size <= 0:
        return _fail("--lot-size 必须是正整数", 2)
    if args.slots <= 0:
        return _fail("--slots 必须是正整数", 2)

    try:
        docs = load_documents()
    except Exception as exc:          # noqa: BLE001 - 取数失败 → 没有文档
        return _fail(f"读取 screening_results 失败：{exc}", 1)
    if not docs:
        return _fail("没有筛选文档可扫描（screening_results 为空）", 1)

    summaries = [
        summarize(docs, capital, pct, args.lot_size, args.slots)
        for capital in capitals
    ]

    if args.json:
        payload = (build_json(summaries[0]) if len(summaries) == 1
                   else [build_json(item) for item in summaries])
        print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))
        return 0

    print("\n\n".join(format_report(item) for item in summaries))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
