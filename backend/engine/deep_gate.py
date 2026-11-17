"""深度分析前置闸门：今天这批候选值不值得花深度分析的钱。

背景：盘前深度分析每只 ≈50 万 token（≈2 元）。如果当天的候选要么被大盘
闸门拦下、要么连一手都买不起，深度分析再准也不可能产生成交 —— 这时候整批
跳过不是「少分析」，而是避免纯烧钱。

本模块只做判定，不做 IO：
- 不 import `screener` / `market_regime` / `bar_store`：档位由调用方传入，
  标的类型由 `classify(code)` 注入（见 `regime_allows`），模块本身不读库、
  不联网、不读配置；
- 无缓存、无全局计数、无副作用；同样入参永远同样输出，便于单测与回放。

口径（与生产风控 `risk._check_market_regime`、选股 `screener._lot_cost` 对齐）：
- 一手 = `lot_size` 股（默认 100）；
- 「买得起」= 一手成本 <= 单笔预算（含等号，一手成本按分四舍五入）；
- 防御档只放行宽基/策略型 ETF，个股、行业主题 ETF、债券/商品 ETF 一律拦。
"""
from __future__ import annotations

import math

LOT_SIZE = 100
# 防御档唯一放行的两类：宽基指数 ETF / 分散型策略 ETF（红利、低波、股息…）。
DEFENSE_ETF_TYPES = ("etf_broad", "etf_strategy")


def _number(value) -> float | None:
    """有限数值；bool / 字符串 / NaN / inf 一律当「没有」。

    为什么不接受字符串：价格是落库时的数值字段，出现 ``"10.0"`` 说明上游
    数据已经坏了。悄悄 ``float()`` 会把坏数据洗成正常读数。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _lot_shares(lot_size) -> int:
    """一手股数；非法（<=0 / 转不成整数）退回 LOT_SIZE，与选股口径一致。"""
    if isinstance(lot_size, bool):
        return LOT_SIZE
    try:
        shares = int(lot_size)
    except (TypeError, ValueError, OverflowError):
        return LOT_SIZE
    return shares if shares > 0 else LOT_SIZE


def lot_cost(price, lot_size: int = LOT_SIZE) -> float | None:
    """一手成本（元，两位小数）；价格非正/非数值 → None。

    坏价格返回 None 而不是 0：0 会被下游当成「免费」，从而错算成买得起。
    价格与成本都必须是有限正数；``lot_size`` 非法时退回 LOT_SIZE。
    """
    value = _number(price)
    if value is None or value <= 0:
        return None
    cost = value * _lot_shares(lot_size)
    if not math.isfinite(cost) or cost <= 0:
        return None
    return round(cost, 2)


def _instrument_type(code, instrument_type, classify) -> str | None:
    """取标的类型：显式值优先；为空时调用注入的 ``classify(code)``。

    分类器缺失或抛异常一律返回 None（调用方按非 ETF 处理）。这里捕获
    ``Exception`` 而不是更窄的类型：分类器可能是任何用户代码，判定器不能
    因为分类失败就把整批深度分析带崩。
    """
    if instrument_type:
        explicit = str(instrument_type).strip()
        if explicit:
            return explicit
    if classify is None:
        return None
    try:
        inferred = classify(code)
    except Exception:
        return None
    if inferred is None:
        return None
    return str(inferred).strip()


def regime_allows(code: str, instrument_type: str | None, regime: dict, *,
                  classify=None) -> bool:
    """按风控闸门口径判断「今天这只票允许买吗」。

    - 档位未知（None / 空 dict / 非 dict）→ 放行：数据缺失不该变成交易禁令，
      与 ``market_regime.get_regime()`` 的降级口径一致；
    - ``allow_buy`` 为真（含旧快照缺这个键）→ 放行；
    - 否则只有 ``allow_buy_broad`` 为真、且标的是 ``DEFENSE_ETF_TYPES``
      之一才放行。

    ``instrument_type`` 为空时用注入的 ``classify(code)`` 推断：分类器抛异常
    （或没注入）→ 当作非 ETF，防御档不放行。模块本身不 import 分类器。
    """
    if not isinstance(regime, dict) or not regime:
        return True
    if regime.get("allow_buy", True):
        return True
    if not regime.get("allow_buy_broad"):
        return False
    return _instrument_type(code, instrument_type, classify) in DEFENSE_ETF_TYPES


def _budget_value(budget) -> float:
    """单笔预算归一：非数值/负数按 0 处理（0 元什么也买不起）。"""
    value = _number(budget)
    if value is None or value < 0:
        return 0.0
    return value


def executable_candidates(candidates, *, budget, regime, lot_size=LOT_SIZE,
                          classify=None) -> dict:
    """把候选分成「可执行 / 被闸门拦 / 买不起 / 没价」。

    参数：
    - ``candidates``：[{"code","price","instrument_type"?}]；
    - ``budget``：单笔预算（元），一手成本严格大于它才算买不起（等于算买得起）；
    - ``regime``：``market_regime.get_regime()`` 的返回结构，原样透传给
      :func:`regime_allows`；
    - ``lot_size``：一手股数；``classify``：缺 ``instrument_type`` 时的推断函数。

    返回::

        {"executable": [code...], "blocked_by_regime": int,
         "unaffordable": int, "priced": int, "unknown_price": int}

    计数按候选条目统计（重复 code 会重复计数）；``executable`` 里的 code
    去重、保持首次出现顺序与原样大小写。没有 code 的条目无法执行，直接忽略。
    """
    budget_value = _budget_value(budget)
    executable: list = []
    seen: set[str] = set()
    blocked_by_regime = 0
    unaffordable = 0
    priced = 0
    unknown_price = 0

    for candidate in candidates or []:
        if not isinstance(candidate, dict):
            continue
        code = candidate.get("code")
        if code is None or (isinstance(code, str) and not code.strip()):
            continue
        cost = lot_cost(candidate.get("price"), lot_size)
        if cost is None:
            unknown_price += 1
            continue
        priced += 1
        if cost > budget_value:
            unaffordable += 1
            continue
        if not regime_allows(code, candidate.get("instrument_type"), regime,
                             classify=classify):
            blocked_by_regime += 1
            continue
        key = str(code)
        if key in seen:
            continue
        seen.add(key)
        executable.append(code)

    return {
        "executable": executable,
        "blocked_by_regime": blocked_by_regime,
        "unaffordable": unaffordable,
        "priced": priced,
        "unknown_price": unknown_price,
    }


def should_skip_deep(candidates, *, budget, regime, lot_size=LOT_SIZE,
                     classify=None) -> dict:
    """整批深度分析是否该跳过。

    返回 ``{"skip": bool, "reason": str, "executable": int}``。``reason`` 是给
    日志/日报看的一句话，只在 ``skip=True`` 时非空；判定顺序为「完全没价 →
    双闸同时拦 → 只被闸门拦 → 只买不起 → 兜底」，先命中先返回。
    """
    stats = executable_candidates(
        candidates, budget=budget, regime=regime,
        lot_size=lot_size, classify=classify)
    executable = len(stats["executable"])
    if executable > 0:
        return {"skip": False, "reason": "", "executable": executable}

    if stats["priced"] == 0:
        reason = "没有可定价的候选"
    elif stats["blocked_by_regime"] > 0 and stats["unaffordable"] > 0:
        reason = "候选既不满足大盘闸门，也买不起一手"
    elif stats["blocked_by_regime"] > 0:
        reason = "候选全部被大盘闸门拦下"
    elif stats["unaffordable"] > 0:
        reason = f"候选全部买不起一手（预算 {_budget_value(budget):g} 元）"
    else:
        reason = "没有可执行候选"
    return {"skip": True, "reason": reason, "executable": 0}
