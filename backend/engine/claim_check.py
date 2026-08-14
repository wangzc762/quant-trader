"""AI 结论与本地数据的对账：把 reasoning 里的技术断言和因子投票比对。

深度分析（TradingAgents-CN）自己取数、自己算指标，有编造断言的前科 ——
实测说过「均线多头排列」而实际空头、「北向资金流入」而系统里根本没有
北向资金数据。本模块用确定性关键词规则把 reasoning 里的技术断言抽取
出来，与本地因子投票比对，冲突就标注出来。不依赖 LLM、零网络请求。
"""
from __future__ import annotations

# (reasoning 关键词, 因子名, 声称的方向) —— 方向 + 表示声称该指标看多
_CONFLICT_RULES: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("多头排列", "站上20日均线", "均线向上", "站上均线", "均线支撑"), "均线/EMA", "+"),
    (("空头排列", "均线压制", "跌破20日均线", "跌破均线"), "均线/EMA", "-"),
    (("MACD金叉", "MACD正值", "MACD多头", "MACD向上"), "KDJ+MACD", "+"),
    (("MACD死叉", "MACD负值", "MACD空头", "MACD向下"), "KDJ+MACD", "-"),
    (("北向资金流入", "主力净流入", "主力资金流入", "资金持续流入"), "主力资金流", "+"),
    (("北向资金流出", "主力净流出", "主力资金流出", "资金持续流出"), "主力资金流", "-"),
    (("RSI超卖", "RSI接近超卖"), "RSI/StochRSI", "-"),
    (("RSI超买", "RSI接近超买"), "RSI/StochRSI", "+"),
    (("布林带下轨支撑", "触及布林带下轨"), "布林线均值回归", "+"),
)


def check_claims(reasoning: str, signals: list[dict]) -> list[str]:
    """找出 reasoning 里与本地因子投票冲突的技术断言。

    signals: evaluate_symbol 返回的 signals 列表（含 name/vote）。
    返回冲突列表，如「均线/EMA：声称多头排列，但本地投票 -1.0」。
    """
    if not reasoning or not signals:
        return []
    votes: dict[str, float] = {}
    for s in signals:
        try:
            votes[str(s.get("name") or "")] = float(s.get("vote") or 0)
        except (TypeError, ValueError):
            continue
    found: list[str] = []
    for kws, factor, direction in _CONFLICT_RULES:
        if not any(k in reasoning for k in kws):
            continue
        if factor not in votes:
            continue
        v = votes[factor]
        if (direction == "+" and v < 0) or (direction == "-" and v > 0):
            found.append(
                f"{factor}：声称{'看多' if direction == '+' else '看空'}，"
                f"但本地投票 {v:+.1f}")
    return found


def note_for_reasoning(conflicts: list[str]) -> str:
    if not conflicts:
        return ""
    return "⚠️ 结论与本地数据冲突：" + "；".join(conflicts[:3]) + "。"
