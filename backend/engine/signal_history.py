"""把「上次是怎么判的」带进这次分析。

为什么需要
────────
每次分析都是独立作答，模型看不到自己上次说过什么。实测 112 对相邻分析
信号里有 13 次买卖直接反转（11.6%），其中 6 次发生在 3 小时以内 ——
最短 16 分钟，从「买入 置信0.7」翻成「卖出 置信0.85」。

日线和因子在盘中几乎不变，同一份数据几小时内得出相反结论，那不是行情
变了，是模型每次独立作答的方差。把历史结论摆到它面前，并要求它在反转时
说清「什么变了」，是最直接的约束。

不做机械覆盖
──────────
这里只提供历史和反转标记，不替模型改结论。真反转是必须允许的 ——
大盘转向、暴雷、止损线击穿都该立刻改口。压住反转会比反复无常更危险。
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

LOOKBACK = 5              # 带几条历史进 prompt
MAX_AGE_DAYS = 15         # 太久远的结论没有参考价值
_MECHANICAL = ("止盈触发", "止损触发")
_BROKEN = "分析异常"


def _is_analysis(reasoning: str) -> bool:
    """只要模型自己的结论。

    止盈/止损是机械规则，和模型判断不是一回事，混进历史会让它以为
    自己上次说过卖出；「分析异常」是报错时落的占位记录，更不能算。
    """
    t = str(reasoning or "")
    return not (t.startswith(_BROKEN) or any(m in t for m in _MECHANICAL))


def recent(code: str, limit: int = LOOKBACK) -> list[dict]:
    """该标的最近的分析结论，新的在前。"""
    try:
        from backend import storage
        rows = storage.list_signals(limit=limit * 4,
                                    stock_code=str(code).zfill(6))
    except Exception as e:
        logger.debug("读历史结论失败 %s: %s", code, e)
        return []
    out = []
    now = datetime.now()
    for r in rows:
        if not _is_analysis(r.get("reasoning")):
            continue
        ts = str(r.get("created_at") or "")[:19]
        try:
            age = (now - datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")).days
        except Exception:
            continue
        if age > MAX_AGE_DAYS:
            continue
        out.append({
            "时间": ts[:16], "距今天数": age,
            "结论": str(r.get("action") or ""),
            "置信": r.get("confidence"),
            "理由": str(r.get("reasoning") or "")[:80],
        })
        if len(out) >= limit:
            break
    return out


def for_prompt(code: str) -> list[dict]:
    """给 prompt 用的精简版。"""
    return [{k: v for k, v in h.items() if k != "距今天数"} for h in recent(code)]


def last_action(code: str) -> tuple[str, float, int] | None:
    """最近一次分析结论 (动作, 置信, 距今小时)。没有返回 None。"""
    h = recent(code, limit=1)
    if not h:
        return None
    try:
        hrs = int((datetime.now()
                   - datetime.strptime(h[0]["时间"], "%Y-%m-%d %H:%M")
                   ).total_seconds() // 3600)
    except Exception:
        hrs = -1
    return h[0]["结论"], float(h[0].get("置信") or 0), hrs


def _action_str(action) -> str:
    """动作参数归一化。

    踩过坑：调用方传 Action 枚举时 str(Action.HOLD) 是 "Action.HOLD"，
    和 "持有" 永不相等 —— enforce_ceiling 在生产环境因此沉默过一整天。
    这里统一取 .value，字符串原样返回。
    """
    return getattr(action, "value", str(action or ""))


def reversal_note(code: str, action: str) -> str:
    """本次结论若与上次相反，给一句可见的提示。空字符串表示没反转。

    只标注不拦截 —— 让人看见「这是 16 小时内的第 2 次改口」，
    比悄悄把结论改掉更有用。
    """
    prev = last_action(code)
    if not prev:
        return ""
    old, conf, hrs = prev
    if {old, _action_str(action)} != {"买入", "卖出"}:
        return ""
    when = f"{hrs} 小时前" if 0 <= hrs < 48 else "上次"
    return f"（注意：{when}的结论是{old}（置信{conf:.2f}），本次反转）"


def flip_stats(days: int = 30) -> dict:
    """反转率统计。改动前的基线：112 对相邻信号里 13 次反转 = 11.6%。

    留这个函数是为了**能复测**。给模型看历史、要求它解释反转，是不是真的
    减少了反复，只有过一段时间再量一次才知道 —— 光看着「应该有用」不算数。
    """
    from collections import defaultdict
    from backend import storage

    try:
        rows = storage.list_signals(limit=5000)
    except Exception as e:
        return {"error": str(e)[:80]}
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    by = defaultdict(list)
    for r in sorted(rows, key=lambda x: x.get("id") or 0):
        if not _is_analysis(r.get("reasoning")):
            continue
        if str(r.get("created_at") or "")[:10] < cutoff:
            continue
        by[r["stock_code"]].append(r)

    flips = adj = quick = 0
    for rs in by.values():
        for i in range(1, len(rs)):
            a, b = str(rs[i - 1]["action"]), str(rs[i]["action"])
            adj += 1
            if {a, b} != {"买入", "卖出"}:
                continue
            flips += 1
            try:
                gap = (datetime.strptime(str(rs[i]["created_at"])[:19],
                                         "%Y-%m-%d %H:%M:%S")
                       - datetime.strptime(str(rs[i - 1]["created_at"])[:19],
                                           "%Y-%m-%d %H:%M:%S"))
                if gap.total_seconds() < 4 * 3600:
                    quick += 1
            except Exception:
                pass
    return {
        "统计天数": days, "标的数": len(by), "相邻对": adj,
        "买卖反转": flips,
        "反转率": f"{flips / adj * 100:.1f}%" if adj else "-",
        "其中4小时内": quick,
        "基线（改动前）": "11.6%（13/112），6 次在 3 小时内",
    }


# 判据直接用系统自己的成文规则（analyze_stock_fast 的 prompt 里写着
# 「技术评分>0.6 可考虑买入；<0.4 考虑卖出；其余持有」），不另编一套。
# 深度分析走 TradingAgents-CN，它看不到这个规则也看不到这些因子，
# 所以要在它输出之后对照一次。
BUY_MIN = 0.6
SELL_MAX = 0.4


def divergence_note(action: str, score: float | None) -> str:
    """结论不符合系统自己的评分规则时给提示。空字符串表示没问题。

    实测 2026-08-06：三只标的评分 0.483/0.557/0.585 全被深度分析判「买入」，
    按规则都该是「持有」；理由里写的「均线多头排列」「MACD正值」
    「RSI接近超卖」与因子数据全都相反。模型看不看证据我们控制不了，
    但能让人一眼看见「这个买入没有因子支持」。
    """
    if score is None:
        return ""
    try:
        s = float(score)
    except (TypeError, ValueError):
        return ""
    a = _action_str(action)
    if a == "买入" and s < BUY_MIN:
        return (f"（注意：量化因子综合评分 {s:.3f}，未达买入线 {BUY_MIN}，"
                f"按本系统规则应为持有）")
    if a == "卖出" and s > SELL_MAX:
        return (f"（注意：量化因子综合评分 {s:.3f}，高于卖出线 {SELL_MAX}，"
                f"按本系统规则应为持有）")
    return ""


def enforce_floor(action: str, score: float | None,
                  coverage: float | None = None) -> tuple[str, str]:
    """因子不支持时把「买入」降级为「持有」。返回 (最终动作, 降级说明)。

    为什么要机械降级
    ──────────────
    先试过软办法：把八因子和历史结论摆到模型面前，要求它冲突时说明理由。
    实测（2026-08-06 159352，评分 0.483）它确实照做了 —— 但说的是
    「之前的技术面空头信号（均线压制、MACD负值）已被扭转」，而实际上
    均线仍是空头排列、因子分毫未动；还顺手编了一条「北向资金流入」，
    而系统里根本没有北向资金数据。

    给模型更多上下文，换来的是更像样的说辞，不是更好的判断。所以改成硬约束。

    只降级买入
    ─────────
    卖出不降级。拦住卖出会把人锁在下跌里 —— 和大盘择时只拦新开仓是同一个
    道理。买错了少赚，卖不掉是真亏。

    覆盖率对称
    ──────────
    升级侧（enforce_ceiling）早就要求「核心因子覆盖 ≥ 60%，否则不升级」；
    降级侧原来只比分数，于是「模型直接给出买入 + 覆盖率只有 43%」照样通过。
    分母小了分数天然偏高，同一份证据在选股、升级、降级三处必须是同一把尺。
    """
    action = _action_str(action)
    if action != "买入" or score is None:
        return action, ""
    try:
        s = float(score)
    except (TypeError, ValueError):
        return action, ""
    if s < BUY_MIN:
        return "持有", (f"［自动降级］量化因子综合评分 {s:.3f} 未达买入线 {BUY_MIN}，"
                        f"原结论「买入」降为「持有」。")
    cov = _coverage_value(coverage)
    if cov is not None and cov < MIN_BUY_COVERAGE:
        return "持有", (f"［自动降级］技术分 {s:.3f} 越过买入线，但核心因子覆盖只有 "
                        f"{cov:.0%}（低于 {MIN_BUY_COVERAGE:.0%}），"
                        f"少数因子全多头不等于趋势成立，原结论「买入」降为「持有」。")
    return action, ""


BUY_NEWS_MIN = 0.45       # 新闻情绪分低于此值视为有实质利空，不机械升级
MIN_BUY_COVERAGE = 0.6    # 核心因子覆盖低于此值时，不允许机械升级成买入


def _coverage_value(coverage) -> float | None:
    try:
        c = float(coverage)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(c) else c


def ceiling_coverage_note(score, coverage) -> str:
    """评分过线但因因子覆盖不足没有升级时，给理由文本；无需说明时返回空串。"""
    try:
        s = float(score)
    except (TypeError, ValueError):
        return ""
    if s < BUY_MIN:
        return ""
    cov = _coverage_value(coverage)
    if cov is None or cov >= MIN_BUY_COVERAGE:
        return ""
    return (f"⚠️ 技术分 {s:.3f} 越过买入线，但该标的核心因子覆盖只有 "
            f"{cov:.0%}（低于 {MIN_BUY_COVERAGE:.0%}），按「覆盖不足不算可买」"
            f"保持持有：少数因子全多头不等于趋势成立，不升级为买入。")


def enforce_ceiling(action: str, score: float | None,
                    news_score: float | None = None,
                    headlines: list | None = None,
                    coverage: float | None = None) -> tuple[str, str]:
    """评分越线但模型判「持有」时，升级为「买入」。与 enforce_floor 对称。

    为什么要机械升级
    ──────────────
    enforce_floor 把「评分不够的买入」按回持有，但反向没有兜底 —— 实测
    模型无视 prompt 里的硬规则：2026-08-12 510880 评分 0.607（越过买入线）、
    理由里写着「技术信号偏多」，结论仍是持有；512690 评分同样越线，结论
    也是持有。连续 4 个交易日 5 只标的全部持有，系统一个信号都出不来。
    软约束对模型无效，所以降级是硬规则，升级也必须是硬规则。

    护栏
    ────
    只把「持有」升为「买入」，且必须同时满足：评分 ≥ BUY_MIN、新闻情绪分
    不低于 BUY_NEWS_MIN、标题里没有暴雷/退市/立案/违规/造假/违约类硬利空。
    核心因子覆盖不足 MIN_BUY_COVERAGE 时同样不升级：分母小了分数天然偏高，
    「只算出 3 个因子」不能被当成趋势成立。
    新闻分缺失时不拦升级，但理由里必须写明「没有新闻确认」——不许把没取到的
    数据说成「无重大利空」。
    卖出结论绝不升级 —— 拦住卖出会把人锁在下跌里，买错了少赚、卖不掉是真亏。
    """
    action = _action_str(action)
    if action != "持有":
        return action, ""
    try:
        s = float(score)
    except (TypeError, ValueError):
        return action, ""
    if s < BUY_MIN:
        return action, ""
    # 覆盖不足不许升级：选股侧已经把「核心因子没算全」的标的排除在可买档之外，
    # 审批侧如果只看分数，就会把同一只标的又升回买入 —— 两边画像必须一致。
    cov = _coverage_value(coverage)
    if cov is not None and cov < MIN_BUY_COVERAGE:
        return action, ""
    # 新闻分可能来自「未获取到新闻」的占位值：None 与 NaN 都算「未知」，
    # 不能因为一个占位值就认为新闻确认通过。
    news_known = False
    news_value = None
    if news_score is not None:
        try:
            news_value = float(news_score)
            if math.isnan(news_value):
                news_value = None
            else:
                news_known = True
        except (TypeError, ValueError):
            news_value = None
    if news_known and news_value < BUY_NEWS_MIN:
        return action, ""
    text = " ".join(str(h.get("title", "")) for h in (headlines or []))
    if any(k in text for k in ("暴雷", "退市", "立案", "违规", "造假", "违约")):
        return action, ""
    # 新闻分拿不到时，升级照旧（否则 ETF 几乎永远没有新闻、等于禁掉整个升级
    # 路径），但**不能**在理由里写「新闻面无重大利空」——那是没验证过的事。
    # 2026-10-23 审计：缺数据被当成「无利空」正是本系统一类反复出错的形态。
    news_note = (f"新闻面情绪 {news_value:.2f} ≥ {BUY_NEWS_MIN:.2f}，无重大利空"
                 if news_known else
                 "新闻面未取到情绪分（本条买入没有新闻确认）")
    return "买入", (f"［自动升级］量化因子综合评分 {s:.3f} 已达买入线 {BUY_MIN}，"
                    f"{news_note}，原结论「持有」升为「买入」。")


def downgrade_unheld_sell(action: str, has_position: bool) -> tuple[str, str]:
    """未持有标的的「卖出」降级为「持有」。返回 (最终动作, 说明)。

    为什么要降级
    ──────────
    「卖出」在我们这里的语义是「这只标的值不值得继续持有」的观点，不是
    处置指令 —— 分析层本来就看不到持仓，这是设计使然。但人收到一封
    「卖出 511130」的邮件时只会理解成「去卖掉它」；空仓的人则完全无从执行，
    还会被风控用一条不相干的理由拦下（2026-10-20 两只 30 年国债 ETF
    空仓卖出被记成「实盘单日亏损超限」）。

    降级而不是删除：判断本身（久期风险、利率上行）有信息量，留在理由里供人
    参考；动作改成「持有」，于是它不再进邮件的「买卖信号」区、也不再触发
    任何执行链路。卖出降级只在「确实没有可卖的持仓」时发生，不影响
    持仓标的的卖出（那条路上拦住卖出会把人锁在下跌里）。实盘与模拟
    同一口径：模拟账户空仓时，这条卖出同样没有执行含义。
    """
    a = _action_str(action)
    if a != "卖出" or has_position:
        return a, ""
    return "持有", ("［自动降级］当前未持有该标的，「卖出」没有执行含义，"
                    "动作改为「持有」；原判断保留在下方供参考。")


def upgrade_confidence(confidence: float, min_confidence: float) -> float:
    """自动升级为买入时的置信度：至少抬到风控门槛之上。

    升级不改置信度的话，LLM 给的「持有 0.60」升成「买入 0.60」会被
    risk.min_confidence=0.65 直接拦截 —— 升级等于白做。所以机械升级时
    置信度跟着机械抬，理由里注明这是升级附带，不是模型自己给出的把握。
    """
    try:
        conf = float(confidence)
    except (TypeError, ValueError):
        conf = 0.5
    try:
        gate = float(min_confidence)
    except (TypeError, ValueError):
        gate = 0.65
    # 0.65 + 0.05 在浮点里是 0.7000000000000001，会原样出现在信号与理由里
    # （2026-11-02 实测 515650 的 confidence 就是 0.7000000000000001）。
    return round(max(conf, min(gate + 0.05, 1.0)), 2)


def buy_confidence_guard(action: str, score: float | None,
                         confidence: float, min_confidence: float
                         ) -> tuple[float, str]:
    """评分过线的「买入」不该因置信度被风控拦下。

    实测暴露：复盘校准 prompt 让模型诚实压低置信度（512890 评分 0.637
    判买入、只给 0.55），随后被 min_confidence=0.65 拦截 —— 校准的诚实
    反而把规则支持的买入废掉了。评分过线的买入机械抬到门槛之上，与
    enforce_ceiling 的升级逻辑对称；理由里注明抬升是机械保底。
    """
    action = _action_str(action)
    if action != "买入":
        return confidence, ""
    try:
        s = float(score)
    except (TypeError, ValueError):
        return confidence, ""
    if s < BUY_MIN:
        return confidence, ""
    bumped = upgrade_confidence(confidence, min_confidence)
    if bumped > confidence:
        return bumped, (f"（评分 {s:.3f} 已过买入线，置信度由 {confidence:.2f} "
                        f"抬至 {bumped:.2f} 以满足风控门槛）")
    return confidence, ""


PROMPT_RULE = (
    "4. 输入里的「历史结论」是你自己前几次对同一标的的判断。"
    "**仅当**本次要从「买入」直接翻成「卖出」（或反向）时，reasoning 里"
    "必须写明是什么变了（哪个因子翻转、哪条新消息、价格突破了什么位置）；"
    "说不出具体变化就沿用上次结论并降低置信度 —— "
    "同一份日线数据不该在几小时内得出相反结论。\n"
    "   但「持有 ↔ 买入」「持有 ↔ 卖出」不算反转：评分越过买入/卖出线时"
    "就该照规则给出对应结论，**不需要额外理由，也不要因为「近期都是持有」"
    "就继续持有**。历史只用来防止买卖之间来回打脸，不是让你维持现状。\n"
)
