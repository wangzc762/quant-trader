"""Qbot-inspired technical strategy signals for screening candidates.

These are lightweight, deterministic indicators. ML/RL strategies in Qbot
need trained models and factor datasets, so they are intentionally reported as
future extensions rather than guessed here.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import os
import threading
import time
from datetime import datetime, timedelta

import numpy as np

from backend.engine import bar_store

logger = logging.getLogger(__name__)

_ETF_TYPE_NAMES = ("etf_broad", "etf_strategy", "etf_sector")

# 评估结果的进程内缓存：同一个 (代码, 口径, 日期) 只算一遍。
# 选股算一遍、分析又算一遍，回测同一天也会被多轮任务反复调用；而
# `evaluate_symbol` 的结果只由入参决定，同一交易日内不会变。TTL 放在模块级
# 是为了让测试能直接压到 0 来验证失效逻辑（见 backend/tests/test_eval_cache.py）。
# 每条存 (写入时刻, 该条该用的 TTL, 结果)：TTL 因日期而异，读取时必须按写入时
# 记下的那份判断，否则历史日期会被「45 秒」误伤。
_EVAL_CACHE: dict[tuple, tuple[float, float, dict]] = {}
_EVAL_CACHE_TTL = 45.0
# 历史日期的因子结果不会再变：`factor_ic` 每天要对滚动窗口里 20–56 个历史日期
# 重算同一批标的，统一 45 秒等于每天从头算一遍，所以历史日期单独给 6 小时。
_EVAL_CACHE_TTL_HIST = 21600.0
# 单条结果序列化后约 1KB；回测会按「代码×日期」铺开，必须设硬上限。
_EVAL_CACHE_MAX = 5000
# 选股复核池现在是 4 路并发调 evaluate_symbol，写入与淘汰必须串起来：
# 两个线程同时淘汰同一批过期键时，`del` 会抛 KeyError，那只会让该行复核失败、
# 下一轮重算 —— 不致命，但没必要。锁只包住写/淘汰，计算依然在锁外并行。
_EVAL_CACHE_LOCK = threading.Lock()

# 评估缓存的「代际」：一次进程只应服务一个回测窗口。窗口之间即使缓存表没被
# 清空（调用方忘了清、或测试直接复用同一个进程），上一代写下的条目也不得命中
# —— 键里的日期相同并不代表行情口径相同：K 线缓存可能已经被另一个窗口的
# 预取/合并结果替换，同一 (代码, 日期) 会算出不同的分。`reset_runtime_caches()`
# 每调用一次 +1；读取时条目里记着的代际必须与当前代际一致。
_EVAL_CACHE_GENERATION = 0

# ── 缓存命中统计（只增；`reset_runtime_caches()` 清零） ──────────────────
# 每条读路径各记一对 hit/miss：`bars_*` = `_cached_frame_for`（守卫拒绝的帧
# 也算 miss，用来量化「窗口覆盖守卫多失效了多少次」），`eval_*` =
# `evaluate_symbol`，`price_*` = `_get_cached_price`。
#
# 单独一把锁，不复用 `_EVAL_CACHE_LOCK`：`evaluate_symbol` 的写回路径持有后者，
# 统计若共用同一把非重入 Lock，未来任何在持锁期间打点的改动都会直接自锁。
# 本锁只包住 6 个 int 的自增/清零，不跨计算、不跨 I/O；锁序仅在
# `reset_runtime_caches()` 里出现（先 `_EVAL_CACHE_LOCK` 后本锁），没有反向路径。
_CACHE_STATS: dict[str, int] = {
    "bars_hit": 0, "bars_miss": 0,
    "eval_hit": 0, "eval_miss": 0,
    "price_hit": 0, "price_miss": 0,
}
_CACHE_STATS_LOCK = threading.Lock()


def _bump_cache_stat(name: str, amount: int = 1) -> None:
    """给 `name` 计数器加 `amount`；调用方不得在持有本锁时回调。"""
    with _CACHE_STATS_LOCK:
        _CACHE_STATS[name] += amount


def cache_stats() -> dict[str, int]:
    """返回缓存计数的**副本**：外部修改返回值不会影响进程内的计数。"""
    with _CACHE_STATS_LOCK:
        return dict(_CACHE_STATS)


def clear_eval_cache() -> None:
    """清空评估缓存（测试、以及「刚改完因子权重需要立刻重算」的场景用）。"""
    with _EVAL_CACHE_LOCK:
        _EVAL_CACHE.clear()


def reset_runtime_caches() -> dict[str, int]:
    """清空进程内 K 线 / 评估缓存并推进缓存代际，返回被清掉的条数。

    **一次进程只跑一个回测窗口；同一进程里对比多个窗口（多格参数、3 年 vs
    近一年）时，每个窗口开始前必须调用本函数。** 否则上一窗口按自己的日期
    区间预取、并与库存合并出的 K 线帧会留在 `_bars_cache` 里被下一窗口复用，
    上一窗口算出的评估结果也会在下一窗口按同一批历史日期命中 —— 实测同一
    进程先跑 3 年窗口再跑近一年窗口，近一年收益从 -9.96%（新进程）漂到
    -0.85%（20 笔 vs 21 笔）。

    返回 ``{"bars": 清掉的 K 线帧数, "evals": 清掉的评估条数}``，便于测试和
    调用方核对「确实清到了东西」。`_EVAL_CACHE_GENERATION` 同步 +1：即使有并发
    线程在本函数返回前已经读到旧条目，之后也会因代际不符而重新计算。
    `_CACHE_STATS` 的 6 个计数器也在同一临界区内清零：下一个回测窗口的命中率
    必须从零开始，否则两个窗口的计数会混在一起。返回结构不变（仍是 2 个键）。
    平行的 `_dates_cache` 也必须一起清：它按 symbol 缓存的是旧帧的日期数组，
    留着只会让下一次取数多一层「ts 对不上 → 重算」的校验开销。
    """
    global _EVAL_CACHE_GENERATION
    with _EVAL_CACHE_LOCK:
        cleared = {"bars": len(_bars_cache), "evals": len(_EVAL_CACHE)}
        _EVAL_CACHE.clear()
        _bars_cache.clear()
        _dates_cache.clear()
        _EVAL_CACHE_GENERATION += 1
        # 锁序固定：`_EVAL_CACHE_LOCK` → `_CACHE_STATS_LOCK`；反向没有调用点。
        with _CACHE_STATS_LOCK:
            for name in _CACHE_STATS:
                _CACHE_STATS[name] = 0
    return cleared


def _cache_ttl(as_of_date: str | None) -> float:
    """按 `as_of_date` 选这条缓存该用多长的 TTL（秒）。

    - 无日期（实时口径）或当天/未来：45 秒 —— 盘中数据随时在变，不能拿旧结果；
    - 早于今天：6 小时 —— 历史日期的因子值已定死，重算结果完全一样。

    日期串解析失败按短 TTL 处理，不抛异常：调用方传了脏数据不该把整条评估链路
    打挂，只是享受不到长缓存而已。
    """
    if not as_of_date:
        return _EVAL_CACHE_TTL
    try:
        day = datetime.strptime(str(as_of_date).strip()[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return _EVAL_CACHE_TTL
    if day < datetime.now().date():
        return _EVAL_CACHE_TTL_HIST
    return _EVAL_CACHE_TTL


def _is_etf_type(instrument_type: str | None) -> bool:
    """宽基 / 策略型 / 行业 ETF 都用 ETF 口径取数（口径来自 screener._classify_etf）。"""
    return (instrument_type or "") in _ETF_TYPE_NAMES


MODEL_STRATEGIES = [
    "LightGBM 预测",
    "SVM 预测",
    "LSTM 时序预测",
    "强化学习预测",
    "Q-Learning 预测",
    "随机森林预测",
    "麻雀优化算法 SSA",
]


# 评分由哪些因子投票组成。核心七个是纯价格因子（只要有 K 线就该算得出来），
# 缺哪个都说明计算链路出了问题；可选的两个依赖独立数据源（资金流/份额），
# 缺了是常态，但必须让人能区分「没参与」和「算出来是中性」。
# 「筹码分布」已退出评分口径（2026-11），不再出现在这里，也不再调用 chip_signal。
CORE_FACTOR_NAMES = ("布林线均值回归", "均线/EMA", "KDJ+MACD", "RSI/StochRSI",
                     "ARBR情绪", "Aroon趋势", "RSRS择时")
OPTIONAL_FACTOR_NAMES = ("主力资金流", "ETF份额变化")


def calc_atr(code: str, instrument_type: str | None = None, period: int = 14,
             *, as_of_date: str | None = None) -> float | None:
    """计算最新 ATR（Average True Range），失败返回 None。"""
    df = _fetch_daily_bars(code, instrument_type, as_of_date=as_of_date)
    if df is None or len(df) < period + 1:
        return None
    high, low, close = df["high"], df["low"], df["close"]
    prev_close = close.shift(1)
    tr = high.combine(prev_close, max) - low.combine(prev_close, min)
    atr = tr.ewm(span=period, adjust=False).mean()
    val = atr.iloc[-1]
    return round(float(val), 4) if val == val else None


def rescore_signals(signals: list[dict], weights: dict[str, float] | None = None) -> float:
    """只凭因子投票重算分数，口径与 `_evaluate_symbol_uncached` 完全一致。

    存在的理由：跨进程评分缓存存 `signals`（与权重无关），权重在读取时再合成。
    一次冷跑之后，任何权重变体（消融/调参）都不必重算指标，也不会把别的权重
    算出的分数当成自己的。两处共用同一个函数，避免「缓存里的分数」和「现算的
    分数」在某个分支上悄悄分叉。
    """
    if weights is not None:
        from backend.engine.factor_composer import compose_score
        return compose_score(signals, _resolve_weights(weights))
    custom_weights = _get_custom_weights()
    if custom_weights:
        from backend.engine.factor_composer import compose_score
        return compose_score(signals, custom_weights)
    return _combine_votes(signals)


def _evaluate_symbol_uncached(code: str, instrument_type: str | None = None,
                              *, as_of_date: str | None = None,
                              weights: dict[str, float] | None = None) -> dict:
    """Return strategy votes and summary for a stock/ETF code (no caching).

    返回值显式带 `evaluable` / `data_gap`：下游只看到 score=0.5 时分不清「真的
    中性」和「根本没数据」，回测会因此在空窗日成交（已造成过假收益）。

    `weights` 是**单次调用**的因子权重覆盖（回测消融用）：给 None 时完全沿用
    全局配置（`screening.factor_weights`），与历史行为逐位一致；给字典时把它
    合并到 `builtin_weights()` 上，完全绕开全局配置 —— 批量消融不能改全局配置。
    """
    df = _fetch_daily_bars(code, instrument_type, as_of_date=as_of_date)
    if df is None or len(df) < 35:
        # 空窗不是「中性」：score 仍给 0.5 保持旧调用方行为不变，但显式标记未参与
        # 评分，下游（screener / backtest）据此跳过，而不是当成真中性去成交。
        return {
            "score": 0.5,
            "evaluable": False,
            "data_gap": "bars",
            "summary": "历史K线不足，暂按中性处理",
            "signals": [],
            "model_extensions": MODEL_STRATEGIES,
        }

    signals = []
    signals.append(_bollinger_signal(df))
    signals.append(_ma_ema_signal(df))
    signals.append(_kdj_macd_signal(df))
    signals.append(_rsi_stochrsi_signal(df))
    signals.append(_arbr_signal(df))
    signals.append(_aroon_signal(df))
    signals.append(_rsrs_signal(df))
    # 主力资金流因子（独立数据源，取不到数据时不参与投票）
    try:
        from backend.engine.fund_flow import fund_flow_signal
        signals.append(fund_flow_signal(code, as_of_date))
    except Exception:
        pass
    # ETF 份额变化（申赎口径的真实资金流向，仅 ETF 参与）
    try:
        if str(instrument_type or "").startswith("etf"):
            from backend.engine.fund_flow import etf_share_signal
            signals.append(etf_share_signal(code, as_of_date))
    except Exception:
        pass
    signals = [s for s in signals if s]

    # 优先用「策略工坊→应用到选股」的自定义因子权重；调用方带 weights 时按次覆盖
    score = rescore_signals(signals, weights)
    positive = [s["name"] for s in signals if s["vote"] > 0]
    negative = [s["name"] for s in signals if s["vote"] < 0]
    neutral = [s["name"] for s in signals if s["vote"] == 0]
    if positive:
        summary = f"{'、'.join(positive[:3])} 给出偏多信号"
        if negative:
            summary += f"，但 {'、'.join(negative[:2])} 偏弱"
    elif negative:
        summary = f"{'、'.join(negative[:3])} 偏弱，技术面暂不占优"
    else:
        summary = f"{'、'.join(neutral[:3])} 未形成明确信号"

    # 参与投票的因子覆盖率：`compose_score` 只对「实际出现」的因子做加权平均，
    # 所以两个标的即便都叫 0.7 分，依据的证据分量也可能完全不同。不记下来，
    # 排名和买入线看起来就像同一个口径。
    used = {s.get("name") for s in signals}
    missing_core = [n for n in CORE_FACTOR_NAMES if n not in used]
    optional_missing = [n for n in OPTIONAL_FACTOR_NAMES if n not in used]
    coverage = round((len(CORE_FACTOR_NAMES) - len(missing_core))
                     / len(CORE_FACTOR_NAMES), 3)
    if missing_core:
        summary += (f"（核心因子缺失 {len(missing_core)}/{len(CORE_FACTOR_NAMES)}："
                    f"{'、'.join(missing_core)}，评分代表性不足）")

    return {
        "score": round(score, 3),
        # 正常路径也显式声明：调用方不必用 get("evaluable", True) 猜。
        "evaluable": True,
        "data_gap": None,
        "summary": summary,
        "signals": signals,
        "coverage": coverage,
        "missing_factors": missing_core,
        "optional_missing": optional_missing,
        "model_extensions": MODEL_STRATEGIES,
    }


def evaluate_symbol(code: str, instrument_type: str | None = None,
                    *, as_of_date: str | None = None,
                    weights: dict[str, float] | None = None) -> dict:
    """`_evaluate_symbol_uncached` 的进程内 TTL 缓存包装。

    缓存键只取「代码(归一成 6 位) + 口径 + 日期」：这三样相同，结果必然相同；
    日期不同必须分开（回测要按天重放，不能拿今天的分数算昨天）。TTL 按日期
    分档，见 `_cache_ttl`：历史日期 6 小时，当天/无日期 45 秒。

    带 `weights`（单次权重覆盖）时，键再追加 `("w", <权重摘要>)`：同一
    (代码, 日期) 在不同消融权重下分数不同，只用三元组会让第一份权重的结果
    污染后面所有运行。权重为 None 时仍是纯三元组 —— 既有用例直接断言键的形状。

    键里不带代际（`test_eval_cache` 等用例直接断言键的形状），代际记在条目值里：
    条目是 `(写入时刻, TTL, 代际, 结果)`。`reset_runtime_caches()` 换代后，旧
    代际的条目即使没被清掉也不再命中 —— 同一 (代码, 日期) 在两个窗口里可能对应
    不同的 K 线口径，不能跨窗口复用。

    命中与未命中都给调用方一份独立的 dict（`copy.deepcopy`）：调用方习惯就地
    加工结果（补字段、改 signals），共享同一份对象会把缓存改脏 —— 下一次调用
    拿到的就是「被上一位调用方改过的评分」，这种 bug 安静且致命。
    """
    # 先记下本条目属于哪一代：计算期间若别的线程调用了 reset，写回时仍按旧代
    # 记（而不是按「写回那一刻」的新代），于是结果不会再被下一代命中。
    generation = _EVAL_CACHE_GENERATION
    key = (str(code).split(".")[0].zfill(6), instrument_type or "", as_of_date or "")
    weights_tag = _weights_cache_tag(weights)
    if weights_tag is not None:
        key = key + ("w", weights_tag)
    entry = _EVAL_CACHE.get(key)
    if entry is not None:
        ts, ttl, entry_generation, cached = entry
        # 代际不符 = 另一个回测窗口写下的结果：不看 TTL，直接重算。
        if entry_generation == generation and time.monotonic() - ts < ttl:
            logger.debug("evaluate_symbol 缓存命中 %s", key)
            _bump_cache_stat("eval_hit")
            return copy.deepcopy(cached)

    # 走到这里就是未命中：无条目 / TTL 过期 / 代际不符，三种都只在这里计一次。
    # 先计数再计算：`_evaluate_symbol_uncached` 返回空窗结果（evaluable=False）
    # 或抛异常时，这次调用同样只留下 1 次 miss，不会被漏计或重复计。
    _bump_cache_stat("eval_miss")
    if weights is None:
        result = _evaluate_symbol_uncached(code, instrument_type, as_of_date=as_of_date)
    else:
        result = _evaluate_symbol_uncached(code, instrument_type,
                                           as_of_date=as_of_date, weights=weights)
    # 存副本、把刚算出来的那份交给调用方：首次调用的返回值同样不能反过来污染缓存。
    entry = (time.monotonic(), _cache_ttl(as_of_date), generation, copy.deepcopy(result))
    with _EVAL_CACHE_LOCK:
        _EVAL_CACHE[key] = entry
        if len(_EVAL_CACHE) > _EVAL_CACHE_MAX:
            # 回测按「代码×日期」展开，一个进程能攒到十万条（约 100MB）——
            # 超过上限先丢过期项，仍超标就整表清空，宁可重算也不吃满内存。
            now = time.monotonic()
            for k, (ts, ttl, gen, _v) in list(_EVAL_CACHE.items()):
                if gen != _EVAL_CACHE_GENERATION or now - ts >= ttl:
                    _EVAL_CACHE.pop(k, None)
            if len(_EVAL_CACHE) > _EVAL_CACHE_MAX:
                _EVAL_CACHE.clear()
                # 清表后把刚算出来的这条补回去：它是调用的结果，不适用的只有旧条目。
                _EVAL_CACHE[key] = entry
    return result


def _get_custom_weights() -> dict | None:
    """读取选股配置里的自定义因子权重，缺失的因子按内置权重补齐。

    为什么必须补齐：`compose_score()` 把「字典里没有」当成权重 0（不参与），
    而配置里只存用户真正应用过的因子。因子目录后来加了「ETF份额变化」，
    老配置里没有它 —— 于是一开自定义权重，这个因子就被静默关掉（2026-10-21
    生产配置只有 9 项）。少配一个因子应当是「用默认权重」，不是「把它关掉」。

    「筹码分布」已退出评分口径（2026-11）：ETF 没有换手率、个股的月检 IC 从未
    通过，该因子在生产上一直返回 None，留在目录里只会让权重表与目录分叉。
    老配置若仍存着它的权重，会走下面的「不在因子目录里」告警并忽略。

    显式写 0 仍然表示关闭（负权重表示反着用，都要保留原样）。
    """
    try:
        from backend.config import get_config
        from backend.engine.factor_composer import builtin_weights

        weights = get_config().get("screening", {}).get("factor_weights")
        if not isinstance(weights, dict) or not weights:
            return None
        merged = builtin_weights()
        applied: dict = {}
        for name, value in weights.items():
            try:
                w = float(value or 0)
            except (TypeError, ValueError):
                logger.warning("因子权重 %s 不是数字（%r），按默认值处理", name, value)
                continue
            if name not in merged:
                logger.warning("因子权重 %s 不在因子目录里（拼写或版本差异），已忽略", name)
                continue
            applied[name] = w
        # 全是 0 或全是不认识的因子 → 视为「没有自定义」，回到内置组合路径
        if not any(w != 0 for w in applied.values()):
            return None
        merged.update(applied)
        return merged
    except Exception as e:
        logger.warning("读取自定义因子权重失败，按内置权重处理: %s", e)
    return None


def _resolve_weights(weights: dict[str, float]) -> dict[str, float]:
    """把单次权重覆盖合并到**当前生效**的权重上。

    基准权重是 `_get_custom_weights() or builtin_weights()` —— 生产部署通常配了
    自定义权重（2026-11 的线上口径把布林/均线/KDJ 三项的符号都反了），消融实验
    必须从同一套基准出发，否则「关掉某因子」会同时混进「换回内置权重」这一刀，
    两条改动分不开。

    - `weights` 里没写的因子沿用基准权重（少配 ≠ 关掉）；
    - 显式 0 表示关闭该因子，负权重表示反着用；
    - 不在因子目录里的名字只告警一次并忽略（拼写错误不该静默生效）；
    - 非数字值告警后按基准权重处理。

    返回的字典一定含全部因子：`compose_score()` 把「字典里没有」当成 0，
    做过部分消融后若把结果字典当权重传回去，缺项会被误读成「关闭」。
    """
    from backend.engine.factor_composer import builtin_weights

    merged = _get_custom_weights() or builtin_weights()
    applied: dict[str, float] = {}
    for name, value in dict(weights or {}).items():
        key = str(name or "").strip()
        if not key:
            logger.warning("因子权重名称不能为空，已忽略（%r）", name)
            continue
        if key not in merged:
            logger.warning("因子权重 %s 不在因子目录里（拼写或版本差异），已忽略", key)
            continue
        try:
            applied[key] = float(value)
        except (TypeError, ValueError):
            logger.warning("因子权重 %s 不是数字（%r），按默认值处理", key, value)
            continue
    merged.update(applied)
    return merged


def _weights_cache_tag(weights: dict[str, float] | None) -> str | None:
    """单次权重覆盖的稳定短标签；`None` 表示没有覆盖（沿用三元组缓存键）。

    标签只由「排序后的 (因子名, 权重) 对」决定：字典顺序不影响结果，因此同一份
    权重必须得到同一个标签（否则缓存永远命中不了）；不同权重得到不同标签
    （否则消融运行互相串味）。取 sha1 前 12 位（48 bit）——一次回测里权重组合
    只有个位数到几十种，碰撞概率可以忽略；即使真撞了，也只是复用了一份别的
    权重算出的分数。键里额外的 `"w"` 分量与长度差还保证带覆盖的键永远不会
    撞上「无覆盖」的历史三元组键。
    """
    if weights is None:
        return None
    pairs: list[list[str]] = []
    for name, value in dict(weights).items():
        try:
            normalized = repr(float(value))
        except (TypeError, ValueError):
            normalized = f"raw:{value!r}"
        pairs.append([str(name), normalized])
    blob = json.dumps(sorted(pairs), ensure_ascii=False)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:12]


# Umpire 裁判特征列（顺序固定，训练与预测必须一致；
# 旧模型按其保存的 feature_names 取值，新增特征向后兼容，重训后生效）
FEATURE_NAMES = [
    "score", "vote_boll", "vote_ma", "vote_kdj_macd", "vote_rsi",
    "vote_arbr", "vote_aroon", "vote_rsrs", "vote_fund_flow",
    "boll_position", "rsi14", "atr_ratio", "day_pct_chg", "volume_ratio",
]

_VOTE_KEYS = {
    "布林线均值回归": "vote_boll",
    "均线/EMA": "vote_ma",
    "KDJ+MACD": "vote_kdj_macd",
    "RSI/StochRSI": "vote_rsi",
    "ARBR情绪": "vote_arbr",
    "Aroon趋势": "vote_aroon",
    "RSRS择时": "vote_rsrs",
    "主力资金流": "vote_fund_flow",
}


def extract_features(code: str, instrument_type: str | None = None,
                     *, as_of_date: str | None = None,
                     eval_result: dict | None = None) -> dict | None:
    """提取 Umpire 裁判的 13 维特征，K线不足返回 None。

    eval_result 可传入已算好的 evaluate_symbol 结果避免重复计算；
    不传时走 `evaluate_symbol`（带 TTL 缓存）——刚在选股里算过的标的这里是命中，
    只有真正没算过的才会重新计算。
    """
    df = _fetch_daily_bars(code, instrument_type, as_of_date=as_of_date)
    if df is None or len(df) < 35:
        return None
    result = eval_result or evaluate_symbol(code, instrument_type, as_of_date=as_of_date)

    features = {"score": float(result.get("score", 0.5))}
    for key in _VOTE_KEYS.values():
        features[key] = 0.0
    for s in result.get("signals", []):
        key = _VOTE_KEYS.get(s.get("name"))
        if key:
            features[key] = float(s.get("vote", 0))

    close, high, low = df["close"], df["high"], df["low"]
    price = float(close.iloc[-1])

    ma20 = close.rolling(20).mean()
    std20 = close.rolling(20).std()
    upper = float((ma20 + 2 * std20).iloc[-1])
    lower = float((ma20 - 2 * std20).iloc[-1])
    features["boll_position"] = round((price - lower) / (upper - lower), 4) if upper > lower else 0.5

    delta = close.diff()
    gain = delta.clip(lower=0).rolling(14).mean()
    loss = (-delta.clip(upper=0)).rolling(14).mean()
    rsi = 100 - 100 / (1 + gain / loss.replace(0, None))
    rsi_v = rsi.iloc[-1]
    features["rsi14"] = round(float(rsi_v), 2) if rsi_v == rsi_v else 50.0

    prev_close = close.shift(1)
    tr = high.combine(prev_close, max) - low.combine(prev_close, min)
    atr = float(tr.ewm(span=14, adjust=False).mean().iloc[-1])
    features["atr_ratio"] = round(atr / price, 5) if price > 0 else 0.0

    pc = float(prev_close.iloc[-1]) if len(close) >= 2 else 0.0
    features["day_pct_chg"] = round((price - pc) / pc, 5) if pc > 0 else 0.0

    vol_ratio = 1.0
    if "volume" in df.columns and len(df) >= 6:
        v = df["volume"]
        avg5 = float(v.iloc[-6:-1].mean())
        cur_v = float(v.iloc[-1])
        if avg5 > 0 and cur_v == cur_v:
            vol_ratio = cur_v / avg5
    features["volume_ratio"] = round(vol_ratio, 3)

    return features


# symbol -> (df, timestamp)。值是 2 元组（既有测试直接塞 2 元组，别改形状）；
# 读取一律走 `_cached_frame_for()`：只有「帧的日期区间真的覆盖 as_of、且切出来
# 的行数够指标用」才算命中，见该函数的 docstring。
_bars_cache: dict[str, object] = {}
# symbol -> (该帧的 timestamp, 规范化日期数组)，与 `_bars_cache` 平行存放。
# 日期数组是 `df[date_col].astype(str).str[:10]` 的结果（见 `_frame_dates`），
# 只用来做二分定位。单独一张表是为了**不改 `_bars_cache` 的 2 元组形状**：
# `backend/engine/backtest.py` 的 `_get_trading_days` 与
# `backend/engine/factor_ic.py` 的 `_build_price_map` 都直接按 `cached[0]` 读帧，
# 测试里也大量直接塞 `(df, ts)`。
#
# 取用时必须校验 timestamp 与行数（见 `_cached_dates_for`）：测试/调用方会直接
# 替换 `_bars_cache[symbol]`，上一帧的日期数组绝不能套到新帧上 —— 校验不过就
# 现场重算并覆盖。条目数上限与 `_bars_cache` 相同（一只标的至多一条）。
_dates_cache: dict[str, tuple[float, np.ndarray]] = {}
_ak_consecutive_fails: int = 0        # 连续失败计数（熔断器）

_AK_CIRCUIT_THRESHOLD = 3             # 连续失败 N 次后熔断，直接走 BaoStock
_CACHE_TTL = 3600                     # K 线缓存有效期（秒）


def prefetch_bars(codes: list[str], start_date: str, end_date: str,
                  instrument_type: str | None = None, *, write: bool = True,
                  allow_late_start: bool = False):
    """回测前预取K线，用扩展日期范围覆盖指标前置窗口。

    2026-11-03 实测：串行预取 20 只冷标的要 6s，而预热的意义就是把联网成本
    提前摊掉——串行反而让「先预热、再并行」比「直接并行」更慢。这里按 4 路
    并发取数；失败只影响该只（异常吞掉并记 debug），不拖垮整批。

    ``write=False`` 是**只读模式**（2026-11-05 新增）：库/缓存里没覆盖的标的
    直接跳过，不联网、不落库。为什么需要它——回测的 prefetch 会真的写
    ``daily_bars``（库覆盖不足时走 ``_fetch_daily_bars_extended``），于是
    「同一份参数跑两遍」可能读的是两份数据：2026-11-05 13:05 的 16 格对照里，
    每跑一格就把 1.6 万条日线重写了一遍，前四格的 ``max_updated_at`` 分别是
    13:07:45 / 13:09:00 / 13:10:10 / 13:11:16，读数根本不可横比。做参数对照
    时必须 ``write=False``，否则实验本身在改实验数据。

    只读模式的语义：能命中缓存或库的照常注入缓存（后续读取更快），没覆盖的
    不进缓存 —— 下游 ``evaluate_symbol`` 会按「K 线不足」处理（evaluable=False），
    而不是拿旧窗口的帧凑数。

    ``allow_late_start``（2026-11-12 新增）放宽「帧的首日必须早于开始日」这一条：
    对**回测**来说，一只 2024 年才上市的票在 2023 年起的窗口里永远满足不了首日
    要求，于是每次预取都被丢掉、每次 ``evaluate_symbol`` 都重新读库。这不只是慢：
    ``get_open_price``/``get_close_price`` 只从 ``_bars_cache`` 取价，帧不在缓存里
    就拿不到价，卖单会被顺延到下一交易日 —— 换句话说「成交时点」取决于「这只票
    今天有没有被评过分」。开启评分缓存后不再逐日调 ``evaluate_symbol``，这个隐藏
    依赖就把读数改掉了（同一段无缓存 0.37%，缓存热跑 −1.58%）。放宽首日要求后
    所有标的的帧在开跑时就都在缓存里，取价与评分互不依赖，读数才可复现。
    """
    import time
    from concurrent.futures import ThreadPoolExecutor
    global _ak_consecutive_fails
    _ak_consecutive_fails = 0
    # 起止日可能落在非交易日，缓存覆盖判断留 7 天容差
    start_slack = (datetime.strptime(start_date, "%Y-%m-%d") + timedelta(days=7)).strftime("%Y-%m-%d")
    end_slack = (datetime.strptime(end_date, "%Y-%m-%d") - timedelta(days=7)).strftime("%Y-%m-%d")

    def _covers(df) -> bool:
        if df is None or len(df) == 0 or "date" not in df.columns:
            return False
        if allow_late_start:
            # 只要求「覆盖到窗口末端」：首日更晚说明这只标的当时还没上市/没数据，
            # 不是「没取到」。用 `evaluate_symbol` 自己的行数检查去挡短帧。
            return str(df["date"].iloc[-1]) >= end_slack
        return (str(df["date"].iloc[0]) <= start_slack
                and str(df["date"].iloc[-1]) >= end_slack)

    # 去重保序：同一标的写两种代码（510300 / 510300.SH）不该取两遍
    symbols: list[str] = []
    seen: set[str] = set()
    for code in codes:
        symbol = str(code).split(".")[0].zfill(6)
        if symbol in seen:
            continue
        seen.add(symbol)
        symbols.append(symbol)

    # fail 单独计数：只读模式下 skip 是「库/缓存本就没覆盖」（正常），联网模式下
    # fail 是「真的取数失败了」（异常）。两者混在一起就没法判断读数是不是被
    # 数据缺口污染了 —— 2026-11-06 的 −61.60% 坏格就是靠这个区分的。
    stats = {"hit": 0, "db": 0, "net": 0, "skip": 0, "fail": 0}

    def _one(symbol: str) -> str:
        cached = _bars_cache.get(symbol)
        if cached and _covers(cached[0]):
            return "hit"
        # 读库：回测/IC 跑的是历史区间，多半已经落过库
        try:
            db_df = bar_store.load_bars(symbol)
        except Exception as e:  # 库抖动不该挡住后面联网补
            logger.debug("预取读库失败 %s: %s", symbol, str(e)[:80])
            db_df = None
        if _covers(db_df):
            _bars_cache[symbol] = (db_df, time.time())
            return "db"
        if not write:
            # 只读模式：不联网、不落库。别把没覆盖的帧留在缓存里冒充「有数据」，
            # 否则下游会拿一个缺头缺尾的窗口算因子。
            _bars_cache.pop(symbol, None)
            _dates_cache.pop(symbol, None)
            return "skip"
        _bars_cache.pop(symbol, None)
        _dates_cache.pop(symbol, None)
        try:
            _fetch_daily_bars_extended(symbol, start_date, end_date, instrument_type)
        except Exception as e:
            logger.debug("预取联网失败 %s: %s", symbol, str(e)[:80])
            return "fail"
        time.sleep(0.05)
        return "net"

    workers = max(1, min(4, len(symbols)))
    if workers == 1:
        results = [_one(s) for s in symbols]
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            results = list(ex.map(_one, symbols))
    for r in results:
        if r in stats:
            stats[r] += 1
    # 没有进缓存的标的：下游会当「K线不足」处理，候选数会静默变少。
    # 只回前 50 个（够定位问题，又不至于把一个大池子写进结果里）。
    missing = [s for s, r in zip(symbols, results) if r in ("skip", "fail")]
    logger.info("K线预取：%d 只直接读库命中，%d 只联网补齐", stats["db"] + stats["hit"], stats["net"])
    if stats["skip"]:
        logger.info("K线预取：%d 只库/缓存未覆盖且未联网（只读模式，按数据不足处理）", stats["skip"])
    if stats["fail"]:
        logger.warning("K线预取：%d 只取数失败（异常被吞，按数据不足处理）", stats["fail"])
    return {
        "total": len(symbols),
        "hit": stats["hit"],
        "db": stats["db"],
        "net": stats["net"],
        "skip": stats["skip"],
        "fail": stats["fail"],
        "missing_count": len(missing),
        "missing": missing[:50],
    }


def _etf_hist_preferred(symbol: str, start_fmt: str, end_fmt: str):
    """ETF 日线：ETF 专用接口与通用 A 股接口各取一次，用日期更新的那支。

    2026-10-26 实测：`fund_etf_hist_em` 对 510300/512890/159915/511090 全部
    退到新浪（src=sina_etf），**当天这根永远缺**（17:35 还停在 10-23）；而通用
    `stock_zh_a_hist` 走腾讯（src=tx）当天就有 10-26，重叠 33 天前复权中位偏差
    0.0000%。K线晚一天会让次日盘前分析读到昨天的收盘，也会让盘后 warmup 把
    三百多只 ETF 记成「今日K线未发布」、整个任务判 partial。
    """
    from backend.engine.akshare_client import fund_etf_hist_em, stock_zh_a_hist

    etf_df = stock_df = None
    try:
        etf_df = fund_etf_hist_em(symbol=symbol, period="daily",
                                  start_date=start_fmt, end_date=end_fmt, adjust="qfq")
    except Exception as e:
        logger.info("ETF 专用K线失败 %s: %s", symbol, str(e)[:80])
    try:
        stock_df = stock_zh_a_hist(symbol=symbol, period="daily",
                                   start_date=start_fmt, end_date=end_fmt, adjust="qfq")
    except Exception as e:
        logger.info("A股通用K线失败 %s: %s", symbol, str(e)[:80])

    def _last(df) -> str:
        if df is None or getattr(df, "empty", True) or "日期" not in getattr(df, "columns", ()):
            return ""
        try:
            return str(df["日期"].iloc[-1])[:10]
        except Exception:
            return ""

    last_etf, last_stock = _last(etf_df), _last(stock_df)
    if last_stock and last_stock > last_etf:
        logger.debug("%s 通用接口更新（%s > %s），用通用接口", symbol, last_stock, last_etf)
        return stock_df
    if last_etf:
        return etf_df
    return stock_df


def _fetch_daily_bars_extended(symbol: str, start: str, end: str,
                               instrument_type: str | None = None):
    """获取指定日期范围的完整K线并写入缓存。"""
    import pandas as pd
    import time
    global _ak_consecutive_fails

    start_fmt = start.replace("-", "")
    end_fmt = end.replace("-", "")
    db_df = bar_store.load_bars(symbol)

    db_src = bar_store.stored_src(symbol) if db_df is not None else None

    def _finish(df_new, src):
        """复权校验 → 落库 → 与库存合并 → 写内存缓存。

        跨源不是一律不写，而是**先验证再写**：拿重叠区间比对前复权基准，
        一致才落库。原来一刀切禁止跨源写，后果是首选源一熔断库就不再更新
        （实测 push2his 拒连期间，7 只核心标的全部停在 3~8 天前，而筹码
        计算、回测、IC、图表都读库）。

        实测两家的差异远小于「基准不同」：同源比对 0.0000%，ETF 跨源中位
        0.0000%，个股跨源中位 0.1176%；而分红送转后的真实重算是 1~3%。

        不管验证是否通过，跨源都**不 purge** —— 那是同源专用的重建逻辑，
        跨源触发它会在限流期间反复清库重下（这个坑踩过）。
        """
        nonlocal db_df
        df_new = _norm_date_col(df_new)
        cross = bool(db_src and src != db_src)
        if cross:
            ok, med, n = bar_store.basis_matches(db_df, df_new)
            if ok:
                logger.info("%s 跨源 %s→%s：重叠 %d 天中位偏差 %.4f%%，判定基准一致，落库",
                            symbol, db_src, src, n, med * 100)
                if df_new is not None:
                    bar_store.save_bars(symbol, df_new, src=src)
            else:
                logger.info("%s 跨源 %s→%s：重叠 %d 天中位偏差 %.4f%%，基准不一致，不落库",
                            symbol, db_src, src, n, med * 100)
        else:
            if db_df is not None and bar_store.adjust_changed(db_df, df_new):
                logger.info("%s 复权因子已变，重建本地K线", symbol)
                bar_store.purge(symbol)
                db_df = None
            if df_new is not None:
                bar_store.save_bars(symbol, df_new, src=src)
        _bars_cache[symbol] = (bar_store.merge_bars(db_df, df_new), time.time())

    df = None
    try:
        from backend.engine.akshare_client import stock_zh_a_hist
        if _is_etf_type(instrument_type):
            df = _etf_hist_preferred(symbol, start_fmt, end_fmt)
        else:
            df = stock_zh_a_hist(symbol=symbol, period="daily",
                                 start_date=start_fmt, end_date=end_fmt, adjust="qfq")
        _ak_consecutive_fails = 0
    except Exception as e:
        _ak_consecutive_fails += 1
        logger.info("AkShare K线失败 %s: %s，走BaoStock", symbol, e)
        _finish(_fetch_daily_bars_baostock(symbol, start_fmt, end_fmt), "bs")
        return

    if df is None or df.empty:
        logger.info("AkShare %s 返回空数据，走BaoStock", symbol)
        _finish(_fetch_daily_bars_baostock(symbol, start_fmt, end_fmt), "bs")
        return
    src = df.attrs.get("source", "em")      # 代理可能已换到新浪/腾讯
    col_map = {"日期": "date", "开盘": "open", "收盘": "close",
               "最高": "high", "最低": "low", "成交量": "volume", "成交额": "amount"}
    df = df.rename(columns={k: v for k, v in col_map.items() if k in df.columns})
    needed = ["open", "high", "low", "close"]
    if not set(needed).issubset(df.columns):
        _finish(None, src)
        return
    for col in needed + ["volume", "amount"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    _finish(df.dropna(subset=needed).sort_index(), src)


def get_close_price(code: str, date_str: str) -> float | None:
    """从缓存中获取指定日期的收盘价。"""
    return _get_cached_price(code, date_str, "close")


def get_open_price(code: str, date_str: str) -> float | None:
    """从缓存中获取指定日期的开盘价（回测按次日开盘成交用）。"""
    return _get_cached_price(code, date_str, "open")


def get_high_price(code: str, date_str: str) -> float | None:
    """从缓存中获取指定日期的最高价（回测判「盘中是否触及止盈线」用）。

    盘中成交模型（`BacktestEngine.intraday_stops`）拿它近似生产的 5 分钟
    轮询：当日最高价越过止盈线，说明盘中某一刻确实到过那个价。

    口径与 `get_open_price`/`get_close_price` 完全一致 —— 转调同一个
    `_get_cached_price`：帧过期、帧末日早于 `date_str`、缺 high 列一律返回
    None。绝不能拿「上一根 <= 目标日」的价格冒充当日最高价：那会把没触及
    的线判成触及，凭空造出一笔盘中成交。
    """
    return _get_cached_price(code, date_str, "high")


def get_low_price(code: str, date_str: str) -> float | None:
    """从缓存中获取指定日期的最低价（回测判「盘中是否触及止损线」用）。

    与 `get_high_price` 对称：当日最低价跌破止损线即视为盘中触发。取价口径
    同样转调 `_get_cached_price` —— 帧过期/无该日/缺 low 列一律 None，由调用
    方退回原来的收盘判定，不猜、不用相邻交易日的价格顶替。
    """
    return _get_cached_price(code, date_str, "low")


def has_bar_on(code: str, date_str: str) -> bool | None:
    """该标的是否**真的**有 date_str 这一天的 K 线（停牌/非交易日 → False）。

    为什么需要单独一个函数：`_get_cached_price` 在目标日没有 K 线时会**沿用
    上一交易日**的价格（停牌、周末、节假日的既有口径）。对「按收盘价估值」
    来说这是对的（价格没变），但盘中成交模型不能这么用 —— 停牌日复用停牌
    前的 high/low，会在一只根本不能交易的票上判出「盘中触及止损」并成交，
    凭空造出一笔 impossible 的卖单。

    返回值三态，调用方必须区分：
      - True  ：当天有真实 K 线，盘中判定可以采信；
      - False ：缓存可用但没有这一天的 K 线（停牌/非交易日）→ 不做盘中判定；
      - None  ：缓存不可用（无条目/已过期/缺日期列/日期解析失败）→ 由调用方
                决定（回测里按「取不到」处理，退回收盘判定链）。
    """
    symbol = str(code).split(".")[0].zfill(6)
    cached = _bars_cache.get(symbol)
    if not cached or cached[0] is None:
        return None
    df, ts = cached
    if time.time() - ts >= _CACHE_TTL:
        return None
    date_col = "date" if "date" in df.columns else (
        "trade_date" if "trade_date" in df.columns else None)
    if date_col is None:
        return None
    dates = _cached_dates_for(symbol, df, date_col, ts)
    if dates is None or len(dates) == 0:
        return None
    target = str(date_str)[:10]
    if _dates_monotonic(dates):
        if target > str(dates[-1]):
            # 帧末端还没到目标日：既不是停牌也不是「有 K 线」，属于取不到。
            return None
        pos = int(np.searchsorted(dates, target, side="left"))
        return bool(pos < len(dates) and dates[pos] == target)
    # 乱序帧：`dates[-1]` 不是末日，必须用 max 判「是否已越过帧末端」。
    if target > str(dates.max()):
        return None
    return bool((dates == target).any())


def trailing_return(code: str, date_str: str, days: int = 20) -> float | None:
    """截至 `date_str` 的 `days` 日动量：`close[-1] / close[-(days + 1)] - 1`。

    `selection_rank="rel20"` 用它做「过线之后怎么排」的横截面动量对照：买入线
    仍是 `technical score >= buy_score_threshold`，本函数只提供排序键，不参与
    「能不能买」的判定。口径：

    - 只取 `date <= date_str` 的 K 线（日期先正则化成 `YYYY-MM-DD` 再比较），
      `date_str` 之后的行一根都不进来。前视偏差不会抛错，只会给出一条漂亮但
      不可复现的曲线，所以这里必须自己挡住；
    - 至少需要 `days + 1` 根；不够返回 `None`（由调用方决定排最后）；
    - 收益只取窗口内最后两根端点，返回 `float`；
    - 缺 `date`（或 `trade_date`）/`close` 列、`close` 非数值、端点非有限值、
      基期收盘价为 0、空帧、`days <= 0`（含 `True` 这种 bool）一律返回 `None`。
      异常在这里吞掉并记 `logger.debug`：动量排序是实验旋钮，一只坏标的不能把
      整轮回测变成 error。

    数据来源是**只读**的：先看已加载的 `_bars_cache[symbol]`（值仍是
    `(df, ts)` 二元组），没有才 `bar_store.load_bars(symbol)`（只读库，不联网、
    不 save），且**不写回 `_bars_cache`**：这个函数只服务于只读对照实验，把
    「为算动量临时读出来的」帧留在缓存里，会改掉后续窗口/其它调用看到的帧
    （`_bars_cache` 的键只有 symbol，没有日期区间）—— 同一份参数跑第二遍就可能
    读到第一遍留下的帧，实验本身在改实验数据。代价是库读路径每只每交易日重读
    一次；正常回测里 `prefetch_bars(write=False)` 已把库覆盖的帧放进缓存，
    走的是上面的命中分支。

    不校验 `_CACHE_TTL`：历史日线不会过期，而「绝不使用未来」由 `date_str`
    过滤保证，与帧是什么时候取的无关。
    """
    try:
        # bool 是 int 的子类：`days=True` 是笔误，不能当 1 天用。
        if isinstance(days, bool) or not isinstance(days, int) or days <= 0:
            return None
        symbol = str(code).split(".")[0].zfill(6)
        cached = _bars_cache.get(symbol)
        if isinstance(cached, tuple) and cached and cached[0] is not None:
            df = cached[0]
        else:
            # 只读路径：load_bars 不联网、不落库；结果**不**回填 `_bars_cache`。
            df = bar_store.load_bars(symbol)
        if df is None or len(df) == 0:
            return None
        date_col = "date" if "date" in df.columns else (
            "trade_date" if "trade_date" in df.columns else None)
        if date_col is None or "close" not in df.columns:
            return None
        dates = _frame_dates(df, date_col)
        if dates is None or len(dates) != len(df):
            return None
        # 整列转 float：任何非数值（"abc"、None、字符串脏值）都会抛错 → None，
        # 而不是让后面两个端点恰好是干净值时静默算出一个数。
        closes = np.asarray(df["close"], dtype=float)
        target = str(date_str)[:10]
        if _dates_monotonic(dates):
            # 单调帧：`dates <= target` 的根数恰好是 searchsorted(right) 的位置。
            count = int(np.searchsorted(dates, target, side="right"))
            if count < days + 1:
                return None
            last_idx, base_idx = count - 1, count - 1 - days
        else:
            # 乱序帧：先按日期排好再取窗口末尾，不能拿文件里的行序当时间序。
            mask = dates <= target
            if int(mask.sum()) < days + 1:
                return None
            picked = np.flatnonzero(mask)
            picked = picked[np.argsort(dates[mask], kind="stable")]
            last_idx, base_idx = int(picked[-1]), int(picked[-1 - days])
        last_close = float(closes[last_idx])
        base_close = float(closes[base_idx])
        if not (math.isfinite(last_close) and math.isfinite(base_close)):
            return None
        if base_close == 0:
            return None
        return last_close / base_close - 1.0
    except Exception as exc:  # 脏帧/脏列不该让整轮回测变成 error
        logger.debug("trailing_return 失败 %s@%s(%r): %s", code, date_str, days, exc)
        return None


def trailing_volatility(code: str, date_str: str, days: int = 20) -> float | None:
    """截至 `date_str` 的 `days` 个日收益率的**样本**标准差（`ddof=1`）。

    `selection_rank="lowvol"` 用它做「过线之后怎么排」的低波动对照：买入线仍是
    `technical score >= buy_score_threshold`，本函数只提供排序键，**不参与**
    「能不能买」的判定（0.59 分的票不会因为它波动低就变成候选）。

    口径：

    - 返回值单位是「**每交易日**」，**不年化**（要年化请调用方自己乘
      `sqrt(252)`；排序键只需要单调，乘常数不改变名次，反而容易让人把读数
      误当成年化波动率）；
    - 只取 `date <= date_str` 的 K 线（日期先正则化成 `YYYY-MM-DD` 再比较），
      `date_str` 之后的行一根都不进来。前视偏差不会抛错，只会给出一条漂亮但
      不可复现的曲线，所以这里必须自己挡住；
    - 需要 `days + 1` 根收盘价（得到 `days` 个日收益率）；不够返回 `None`
      （由调用方决定排最后）；
    - 日收益率 = `diff(closes) / closes[:-1]`，再取 `np.std(..., ddof=1)`。
      窗口内任一收盘价非有限、分母为 0、收益率出现非有限值（inf/NaN）一律
      返回 `None` —— 不让一个脏点静默算出一个「看起来很低」的波动率；
    - 缺 `date`（或 `trade_date`）/`close` 列、`close` 非数值、空帧、
      `days <= 0`（含 `True` 这种 bool，以及 `2.5` 这种非 int）一律返回
      `None`。异常在这里吞掉并记 `logger.debug`：波动排序是实验旋钮，一只坏
      标的不能把整轮回测变成 error。

    数据来源是**只读**的（与 `trailing_return` 同一个契约）：先看已加载的
    `_bars_cache[symbol]`（值仍是 `(df, ts)` 二元组），没有才
    `bar_store.load_bars(symbol)`（只读库，不联网、不 save），且**不写回**
    `_bars_cache`：`_bars_cache` 的键只有 symbol、没有日期区间，把「为算波动
    临时读出来的」帧留在缓存里，会改掉后续窗口/其它调用看到的帧，同一份参数
    跑第二遍就可能读到第一遍留下的数据。代价是库读路径每只每交易日重读一次；
    正常回测里 `prefetch_bars(write=False)` 已把库覆盖的帧放进缓存，走的是
    上面的命中分支。

    不校验 `_CACHE_TTL`：历史日线不会过期，而「绝不使用未来」由 `date_str`
    过滤保证，与帧是什么时候取的无关。
    """
    try:
        # bool 是 int 的子类：`days=True` 是笔误，不能当 1 天用；`2.5` 这种
        # 非 int 也不能悄悄截断成 2。
        if isinstance(days, bool) or not isinstance(days, int) or days <= 0:
            return None
        symbol = str(code).split(".")[0].zfill(6)
        cached = _bars_cache.get(symbol)
        if isinstance(cached, tuple) and cached and cached[0] is not None:
            df = cached[0]
        else:
            # 只读路径：load_bars 不联网、不落库；结果**不**回填 `_bars_cache`。
            df = bar_store.load_bars(symbol)
        if df is None or len(df) == 0:
            return None
        date_col = "date" if "date" in df.columns else (
            "trade_date" if "trade_date" in df.columns else None)
        if date_col is None or "close" not in df.columns:
            return None
        dates = _frame_dates(df, date_col)
        if dates is None or len(dates) != len(df):
            return None
        # 整列转 float：任何非数值（"abc"、None、字符串脏值）都会抛错 → None，
        # 而不是让窗口里恰好干净的那几根静默算出一个数。
        closes = np.asarray(df["close"], dtype=float)
        target = str(date_str)[:10]
        if _dates_monotonic(dates):
            # 单调帧：`dates <= target` 的根数恰好是 searchsorted(right) 的位置。
            count = int(np.searchsorted(dates, target, side="right"))
            if count < days + 1:
                return None
            window = closes[count - days - 1:count]
        else:
            # 乱序帧：先按日期排好再取窗口末尾，不能拿文件里的行序当时间序。
            mask = dates <= target
            if int(mask.sum()) < days + 1:
                return None
            picked = np.flatnonzero(mask)
            picked = picked[np.argsort(dates[mask], kind="stable")]
            window = closes[picked[-days - 1:]]
        base_close = float(window[0])
        last_close = float(window[-1])
        if not (math.isfinite(base_close) and math.isfinite(last_close)):
            return None
        # 分母为 0 会得到 inf/NaN（numpy 默认还会打 RuntimeWarning）：这里显式
        # 静音，再统一用 isfinite 判掉，和「端点非有限 → None」同一个口径。
        with np.errstate(divide="ignore", invalid="ignore"):
            returns = np.diff(window) / window[:-1]
        # ddof=1 至少要 2 个观测；`days=1` 只有 1 个收益率，样本标准差无定义。
        if returns.size != days or returns.size < 2:
            return None
        if not np.all(np.isfinite(returns)):
            return None
        vol = float(np.std(returns, ddof=1))
        if not math.isfinite(vol):
            return None
        return vol
    except Exception as exc:  # 脏帧/脏列不该让整轮回测变成 error
        logger.debug("trailing_volatility 失败 %s@%s(%r): %s",
                     code, date_str, days, exc)
        return None


def _get_cached_price(code: str, date_str: str, col: str) -> float | None:
    """从缓存帧取某个价位；帧过期、或根本没走到那一天，一律返回 None。

    两处必须挡住（2026-11-04 复查，与 `_cached_frame_for` 同源）：
    ①帧过了 `_CACHE_TTL` 还继续被成交价读取，等于用几小时前的行情结算；
    ②帧的末日早于 `date_str` 时，旧代码退回 `date <= date_str` 的兜底分支，
    拿窗口最后一天的收盘价冒充「未来某天」的开盘价 —— 不报错，只是静默偏移。
    同一进程先跑 3 年窗口、再跑近一年窗口时，成交价就可能取到上一窗口的帧尾。

    计数语义：取到价格记 ``price_hit``；其余（无缓存/过期/列缺失/日期超出/
    异常）统一记 ``price_miss``。包装与实现分开，保证每条 return 路径只计一次。
    """
    try:
        price = _get_cached_price_uncounted(code, date_str, col)
    except Exception:
        # 脏缓存条目不该吞异常（调用方本就要重新取数），但也确实没拿到价。
        _bump_cache_stat("price_miss")
        raise
    _bump_cache_stat("price_hit" if price is not None else "price_miss")
    return price


def _frame_dates(df, date_col: str) -> np.ndarray | None:
    """把日期列规范化成 ``YYYY-MM-DD`` 字符串数组；取不到返回 ``None``。

    逐元素等价于旧代码的 ``df[date_col].astype(str).str[:10]``（前 10 位即
    ``YYYY-MM-DD``；库里偶尔是 ``2024-01-02 00:00:00`` 或 ``20240102`` 这类
    写法，旧实现靠截断统一，这里照抄同一套语义）。空帧、缺列、
    ``astype(str)``/``.str`` 抛错一律返回 None，调用方按未命中处理。
    """
    if df is None or date_col not in getattr(df, "columns", ()):
        return None
    try:
        values = df[date_col]
        if len(values) == 0:
            return None
        return np.asarray(values.astype(str).str[:10])
    except Exception:
        return None


def _dates_monotonic(dates: np.ndarray) -> bool:
    """日期数组是否单调不减。

    只有单调不减时 ``dates[0]``/``dates[-1]`` 才是 min/max，也才能用
    ``np.searchsorted`` 把「``dates <= as_of`` 的前缀」换成 ``iloc[:pos]``。
    乱序帧一律退回旧的全表比较（慢一点，但正确性优先）。
    """
    return len(dates) < 2 or bool(np.all(dates[:-1] <= dates[1:]))


def _cached_dates_for(symbol: str, df, date_col: str, ts: float) -> np.ndarray | None:
    """取该帧的规范化日期数组；缓存没命中（或已对不上）就现算并覆盖。

    命中条件同时校验 ``timestamp`` 与行数：
    - timestamp 不同 = `_bars_cache[symbol]` 已经被另一个帧替换（每次写缓存
      都是新的 ``time.time()``），旧日期数组必须作废；
    - 行数不同 = 即便 timestamp 撞车（手工构造的测试条目）也不是同一份数据。
    两条都过才复用；否则重算一遍（约 0.1ms/帧，只在该帧第一次读时发生）。
    """
    entry = _dates_cache.get(symbol)
    if entry is not None:
        cached_ts, cached_dates = entry
        if (cached_ts == ts and cached_dates is not None
                and len(cached_dates) == len(df)):
            return cached_dates
    dates = _frame_dates(df, date_col)
    if dates is None:
        _dates_cache.pop(symbol, None)
        return None
    _dates_cache[symbol] = (ts, dates)
    return dates


def _get_cached_price_uncounted(code: str, date_str: str, col: str) -> float | None:
    """`_get_cached_price` 的实现体（未打点），判定语义见其 docstring。

    日期定位与 `_cached_frame_for_uncounted` 共用同一份缓存数组：单调不减时
    用 ``searchsorted`` 取「精确日」或「最后一根 <= 目标日」，乱序帧退回旧的
    布尔掩码。四个分支的返回值与旧实现逐值一致（见测试里的对照实现）。
    """
    symbol = str(code).split(".")[0].zfill(6)
    cached = _bars_cache.get(symbol)
    if not cached or cached[0] is None:
        return None
    df, ts = cached
    if time.time() - ts >= _CACHE_TTL:
        return None
    date_col = "date" if "date" in df.columns else (
        "trade_date" if "trade_date" in df.columns else None)
    if date_col is None or col not in df.columns:
        return None
    dates = _cached_dates_for(symbol, df, date_col, ts)
    if dates is None or len(dates) == 0:
        return None
    target = str(date_str)[:10]
    if _dates_monotonic(dates):
        if target > str(dates[-1]):
            # 帧结束在更早的一天：不能拿末日价冒充未来；由调用方重新取数。
            return None
        pos = int(np.searchsorted(dates, target, side="left"))
        if pos < len(dates) and dates[pos] == target:
            # 精确命中：取该行（重复日期时取第一条，与旧 row.iloc[0] 一致）。
            return float(df.iloc[pos][col])
        if pos == 0:
            # 目标日早于帧首日：没有可兜底的「上一交易日」。
            return None
        # 非交易日（周末/节假日）：沿用最后一根 <= 目标日的收盘/开盘价。
        return float(df.iloc[pos - 1][col])
    if target > str(dates.max()):
        return None
    row = df[dates == target]
    if row.empty:
        row = df[dates <= target]
        if row.empty:
            return None
        return float(row.iloc[-1][col])
    return float(row.iloc[0][col])


def _cached_frame_for(symbol: str, as_of_date: str | None = None,
                      min_rows: int = bar_store.MIN_BARS):
    """`_cached_frame_for_uncounted` 的计数包装；完整判定规则见其 docstring。

    计数语义：返回有效帧记 ``bars_hit``；其余（无条目/过期/窗口不覆盖/行数
    不足/读缓存异常）一律记 ``bars_miss``。异常在计数后原样抛出，不吞。
    """
    try:
        frame = _cached_frame_for_uncounted(symbol, as_of_date, min_rows)
    except Exception:
        _bump_cache_stat("bars_miss")
        raise
    _bump_cache_stat("bars_hit" if frame is not None else "bars_miss")
    return frame


def _cached_frame_for_uncounted(symbol: str, as_of_date: str | None = None,
                                min_rows: int = bar_store.MIN_BARS):
    """按「窗口覆盖 + 最小根数」从 `_bars_cache` 取一帧；不满足返回 ``None``。

    背景（实测漂移）：`_bars_cache` 的键只有 symbol，值是 2 元组
    ``(df, timestamp)``。同一进程先跑 3 年窗口、再跑近一年窗口时，3 年窗口
    预取/合并出的帧会被近一年窗口直接复用；旧的覆盖性检查只能发现「帧太浅」，
    发现不了「帧是另一个窗口的合并结果」。

    判定规则（任一条不满足即视为未命中，由调用方重新读库/联网，绝不静默用旧帧）：

    1. 条目存在、df 不是 None、`_CACHE_TTL` 内（与旧行为一致）；
    2. 帧有日期列（``date``，兼容 ``trade_date``）且非空；列名无法识别按未命中；
    3. 请求了 ``as_of_date`` 时，它必须落在帧的 ``[first, last]`` 闭区间内 ——
       帧的末尾早于 as_of（另一个窗口的帧没覆盖到这天）与早于 first 都算未命中；
       没传 as_of（实时口径）时不做区间判断；
    4. 按 as_of 截断后（无 as_of 则整帧）行数必须 ``>= min_rows``，否则指标
       前置窗口不够，算出来的是「空数据上的中性分」。

    返回值是**已按 as_of 截断**的帧（调用方只需 ``.tail(180)``）；返回 None
    表示未命中，不是「这只标的没有数据」。缓存元组形状保持 2 元组不变：
    日期数组放在平行的 `_dates_cache` 里（`_cached_dates_for`），这样
    `backtest._get_trading_days` / `factor_ic._build_price_map` 按 2 元组读帧的
    代码不用跟着改。

    性能（2026-11-04 cProfile，60 只 / 2025 全年 20.59s 里占 3.06s）：旧实现
    每次都重算 ``astype(str).str[:10]`` 再全表布尔拷贝。现在日期数组按帧缓存
    （ts + 行数校验），截断改为「先验证单调不减，再用 ``searchsorted`` 定位，
    ``df.iloc[:pos]`` 取前缀」；掉序的帧退回旧的布尔掩码，行数/行序/index
    与旧实现逐位一致（``.copy()`` 保持旧路径「返回独立帧」的语义）。
    """
    cached = _bars_cache.get(symbol)
    if not cached:
        return None
    df, ts = cached
    if df is None:
        return None
    if time.time() - ts >= _CACHE_TTL:
        return None

    date_col = None
    for name in ("date", "trade_date"):
        if name in getattr(df, "columns", ()):
            date_col = name
            break
    if date_col is None or len(df) == 0:
        return None
    dates = _cached_dates_for(symbol, df, date_col, ts)
    if dates is None:
        return None

    # 单调不减时首尾即 min/max；乱序帧只能全表取 min/max（正确性优先）。
    monotonic = _dates_monotonic(dates)
    if monotonic:
        first, last = str(dates[0]), str(dates[-1])
    else:
        first, last = str(dates.min()), str(dates.max())
    as_of = str(as_of_date)[:10] if as_of_date else None
    if as_of:
        # 区间外 = 未命中：as_of 晚于 last 说明这一帧来自一个更浅的窗口，
        # as_of 早于 first 说明它根本没覆盖到要回放的那天。两种都不能切。
        if not (first <= as_of <= last):
            return None
        if monotonic:
            # 单调不减时 `dates <= as_of` 恰好是前 pos 行（side="right" 取
            # 最后一个相等元素之后），行数/行序/index 与布尔掩码完全一致。
            pos = int(np.searchsorted(dates, as_of, side="right"))
            frame = df.iloc[:pos].copy()
        else:
            frame = df[dates <= as_of]
    else:
        frame = df
    if len(frame) < min_rows:
        return None
    return frame


_first_bar_dates: dict[str, str | None] = {}
# 离线模式下被挡住的联网回补次数（只用来打日志，不回传结果）
_offline_misses = [0]


def bars_offline() -> bool:
    """是否禁用联网回补（`QUANT_BARS_OFFLINE=1`）。

    回测必须钉在快照上：联网补齐会让「同一个 (代码, 日期)」每次跑出不同结果，
    而这些格子本来就是「快照里没有」——缺失本身就是当时的信息。
    """
    value = str(os.environ.get("QUANT_BARS_OFFLINE", "") or "").strip().lower()
    return value not in ("", "0", "false", "no", "off")


def offline_misses() -> int:
    """本进程里因为离线而放弃联网的取数次数（供脚本打日志）。"""
    return int(_offline_misses[0])


def _first_bar_date(symbol: str) -> str | None:
    """库里该标的的最早日线，进程内缓存（`None` 表示查过、确实没有）。

    只给 `_fetch_daily_bars` 的「as_of 早于上市」短路用：这些格子注定
    evaluable=False，不值得读库更不值得联网。快照不变时最早日线也不变，
    真追加了更早的历史就重启进程（回测都是短命进程）。
    """
    if symbol in _first_bar_dates:
        return _first_bar_dates[symbol]
    try:
        first = bar_store.first_date(symbol)
    except Exception:  # noqa: BLE001 - 查不到就按未知处理，不影响原有路径
        first = None
    _first_bar_dates[symbol] = first
    return first


def _fetch_daily_bars(code: str, instrument_type: str | None,
                      *, as_of_date: str | None = None):
    import pandas as pd
    import time

    symbol = str(code).split(".")[0].zfill(6)

    # ── 命中缓存直接返回（窗口不覆盖 as_of 或行数不够则视为未命中） ──
    cached_frame = _cached_frame_for(symbol, as_of_date)
    if cached_frame is not None:
        return cached_frame.tail(180)

    # 窗口锚点必须跟着 as_of_date 走：回测/IC 会按「标的×历史日」反复取数，
    # 若永远按「今天」往前推 260 天，那么 260 天以前的 as_of 会切出 0 根 K 线
    # —— 因子在空数据上算成「中性」，评分却照样能过买入线，回测结果就失真了。
    anchor_dt = datetime.now()
    as_of = str(as_of_date)[:10] if as_of_date else None
    if as_of:
        try:
            anchor_dt = min(anchor_dt, datetime.strptime(as_of, "%Y-%m-%d"))
        except ValueError:
            as_of = None

    # ── 上市日短路：as_of 早于该标的第一根日线 → 直接判「没有数据」 ──────
    # 回测里约 20% 的 (代码, 日期) 落在上市之前。原来这些格子每次都走
    # `load_bars` + 联网回补，一段 6 个月能白烧 500 秒，而结论注定是
    # evaluable=False。最早日线在快照里不会变，进程内缓存一份即可。
    if as_of:
        first = _first_bar_date(symbol)
        if first is not None and as_of < first:
            return None

    start_dt = anchor_dt - timedelta(days=400)
    start = start_dt.strftime("%Y%m%d")
    end = datetime.now().strftime("%Y%m%d")

    # ── 读库优先：历史日线不可变，库里覆盖到 as_of 就不联网 ─────────────
    db_df = bar_store.load_bars(symbol, start=start_dt.strftime("%Y-%m-%d"))
    db_last = str(db_df["date"].iloc[-1]) if db_df is not None and len(db_df) else None
    db_first = str(db_df["date"].iloc[0]) if db_df is not None and len(db_df) else None
    covers_as_of = (
        db_first is not None and db_last is not None
        and (as_of is None or db_first <= as_of <= db_last)
    )
    if (db_df is not None and len(db_df) >= bar_store.MIN_BARS
            and covers_as_of and bar_store.is_fresh(db_last, as_of)):
        _bars_cache[symbol] = (db_df, time.time())
        if as_of:
            return db_df[db_df["date"] <= as_of].tail(180)
        return db_df.tail(180)

    # ── 历史日期直接吃库 ─────────────────────────────────────
    # 回测 / factor_ic 会按「标的×采样日」反复取过去的某一天（实测两三万次），
    # 而库里的历史日线是不可变的：只要库覆盖到那天（db_last >= as_of_date），
    # 就没有联网的理由。单独写成一条短路而不是只靠 is_fresh，是因为这条路径
    # 的语义是「历史重放」，不该随 is_fresh 对「新鲜」的定义（交易日历/时区/
    # 收盘时点）一起变；万一哪天 is_fresh 收紧，这里也不会退化成每次联网
    # 重拉一遍（约 20ms/次，是 IC 计算的大头）。
    if (as_of_date and db_df is not None and db_first is not None
            and len(db_df) >= bar_store.MIN_BARS and db_last >= as_of_date
            and db_first <= as_of_date):
        _bars_cache[symbol] = (db_df, time.time())
        return db_df[db_df["date"] <= as_of_date].tail(180)

    # ── 离线模式：库里没有就到此为止，绝不联网回补 ────────────
    # 回测/因子研究要的是「快照里当时有什么」，联网拉今天的全市场数据既不可
    # 复现（同一段昨天跑和今天跑不一样），也慢（缺数据的格子一次几秒）。默认
    # 关闭，跑批脚本用 `QUANT_BARS_OFFLINE=1` 打开。
    if bars_offline():
        _offline_misses[0] += 1
        return None

    # 库里有旧数据 → 只拉缺的那一段，而不是重拉 260 天
    full_start = start
    if db_last:
        inc = bar_store.gap_start(db_last)
        if inc:
            start = inc.replace("-", "")

    def _pull(from_date: str):
        """联网取一段 K 线，返回 (df, 来源)。AkShare 失败/熔断则走 BaoStock。

        来源必须往外传：各家的前复权基准不同，同一天的价格对不上，混写进库会
        留下接缝，还会让复权校验误判成除权除息。代理内部会在东财/新浪/腾讯
        之间换源，实际生效的那个通过 df.attrs["source"] 带回来。
        """
        global _ak_consecutive_fails

        if _ak_consecutive_fails >= _AK_CIRCUIT_THRESHOLD:
            return _norm_date_col(_fetch_daily_bars_baostock(symbol, from_date, end)), "bs"

        try:
            from backend.engine.akshare_client import stock_zh_a_hist
            if _is_etf_type(instrument_type):
                df = _etf_hist_preferred(symbol, from_date, end)
            else:
                df = stock_zh_a_hist(symbol=symbol, period="daily",
                                     start_date=from_date, end_date=end, adjust="qfq")
            _ak_consecutive_fails = 0
        except Exception as e:
            _ak_consecutive_fails += 1
            if _ak_consecutive_fails >= _AK_CIRCUIT_THRESHOLD:
                logger.warning("AkShare K线连续失败 %d 次，本轮剩余标的直接走 BaoStock",
                               _ak_consecutive_fails)
            else:
                logger.info("AkShare K线失败 %s（%d/%d）: %s，走 BaoStock",
                            symbol, _ak_consecutive_fails, _AK_CIRCUIT_THRESHOLD, e)
            return _norm_date_col(_fetch_daily_bars_baostock(symbol, from_date, end)), "bs"

        if df is None or df.empty:
            logger.info("AkShare %s 返回空数据，走 BaoStock", symbol)
            return _norm_date_col(_fetch_daily_bars_baostock(symbol, from_date, end)), "bs"

        col_map = {
            "日期": "date",
            "开盘": "open",
            "收盘": "close",
            "最高": "high",
            "最低": "low",
            "成交量": "volume",
            "成交额": "amount",
        }
        src = df.attrs.get("source", "em")      # 代理换过源就不是 em 了
        df = df.rename(columns={k: v for k, v in col_map.items() if k in df.columns})
        needed = ["open", "high", "low", "close"]
        if not set(needed).issubset(df.columns):
            return None, src
        for col in needed + ["volume", "amount"]:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
        return _norm_date_col(df.dropna(subset=needed).sort_index()), src

    df_new, src = _pull(start)
    db_src = bar_store.stored_src(symbol) if db_df is not None else None

    if db_src and bar_store.better_src(src, db_src):
        # 库里是降级期间用次选源建的，现在更优的源恢复了 —— 整段重建，
        # 否则这只标的会永久停在兜底源上。
        logger.info("%s 库存为 %s 基准，%s 已可用，重建为更优源", symbol, db_src, src)
        db_first, _, _ = bar_store.coverage(symbol)
        bar_store.purge(symbol)
        db_df = None
        rebuild_from = min(full_start, db_first.replace("-", "")) if db_first else full_start
        df_new, src = _pull(rebuild_from)
        if df_new is not None:
            bar_store.save_bars(symbol, df_new, src=src)
        merged = df_new
    elif db_src and src != db_src:
        # 跨源：先验证基准再决定写不写，而不是一律不写。
        #
        # 一律不写的后果是首选源一熔断库就冻住 —— 实测 push2his 拒连期间
        # 7 只核心标的全部停在 3~8 天前，而筹码计算、回测、IC、图表都读库。
        # 实测两家的差异其实很小：同源比对 0.0000%，ETF 跨源中位 0.0000%，
        # 个股跨源中位 0.1176%；而分红送转后的真实重算是 1~3% 量级。
        #
        # 无论验证是否通过都**不 purge**：那是同源专用的重建逻辑，跨源触发
        # 它会在限流期间反复清库重下（这个坑踩过）。
        ok, med, n = bar_store.basis_matches(db_df, df_new)
        if ok:
            logger.info("%s 跨源 %s→%s：重叠 %d 天中位偏差 %.4f%%，基准一致，落库",
                        symbol, db_src, src, n, med * 100)
            if df_new is not None:
                bar_store.save_bars(symbol, df_new, src=src)
            merged = bar_store.merge_bars(db_df, df_new)
        else:
            action = _cross_source_action(
                is_etf=_is_etf_type(instrument_type), overlap_days=n,
                stale_days=bar_store.stale_days(db_last))
            if action == "rebase":
                logger.warning("%s 跨源 %s→%s 基准不一致（重叠 %d 天中位偏差 %.4f%%），"
                               "库存停在 %s —— 整段切到 %s",
                               symbol, db_src, src, n, med * 100, db_last, src)
                merged = _rebase_to(symbol, full_start, _pull, db_df)
            else:
                # 本次只在内存里合并用一下，库里保持单一来源。
                # 「重叠不够判不了」和「基准确实不同」要说清楚，否则看日志的人
                # 会以为两家数据对不上，实际可能只是增量区间太短。
                why = (f"重叠仅 {n} 天，不足 {bar_store.MIN_OVERLAP} 天，无法判定"
                       if n < bar_store.MIN_OVERLAP
                       else f"重叠 {n} 天中位偏差 {med * 100:.4f}%，基准不一致")
                # 降到 debug：限流时会成批出现，逐只打会把日志刷满，由调用方汇总
                logger.debug("%s 跨源 %s→%s %s，不落库", symbol, db_src, src, why)
                merged = bar_store.merge_bars(db_df, df_new)
    else:
        # ── 同源才校验复权：重叠区间对不上说明真的除权除息了 ──
        if db_df is not None and bar_store.adjust_changed(db_df, df_new):
            logger.info("%s 复权因子已变（除权除息/送转），重建本地K线", symbol)
            db_first, _, _ = bar_store.coverage(symbol)   # 按原有深度重建，别弄丢回测历史
            bar_store.purge(symbol)
            db_df = None
            rebuild_from = min(full_start, db_first.replace("-", "")) if db_first else full_start
            df_new, src = _pull(rebuild_from)
        if df_new is not None:
            bar_store.save_bars(symbol, df_new, src=src)
        merged = bar_store.merge_bars(db_df, df_new)
    _bars_cache[symbol] = (merged, time.time())
    if merged is None:
        return None
    if as_of_date and "date" in merged.columns:
        return merged[merged["date"] <= as_of_date].tail(180)
    return merged.tail(180)


def _cross_source_action(*, is_etf: bool, overlap_days: int,
                         stale_days: float) -> str:
    """跨源且重叠校验没过时怎么办。

    - ``"skip"``：重叠不足（< MIN_OVERLAP），判不了基准，多半是增量窗口太短
    - ``"rebase"``：确实基准不同，整段切到新源（有深度守卫，见 _rebase_to）
    - ``"memory"``：判不了或先不动库，只在内存里合并本次结果

    ETF 与个股不同：ETF 的前复权差异基本来自分红口径，不像个股那样累积多年
    送转历史；实测 510180 两源重叠 5 天中位偏差 0.776%，若守旧源，库存会永远
    停在上一交易日（盘中分析靠内存合并还能看，但筹码/回测/复盘读库全是旧值）。
    """
    if overlap_days < bar_store.MIN_OVERLAP:
        return "skip"
    if is_etf or stale_days > bar_store.REBASE_AFTER_DAYS:
        return "rebase"
    return "memory"


def _rebase_to(symbol: str, full_start: str, pull, db_df):
    """把整段序列换成另一个源的数据（首选源长期不可用时的逃生口）。

    只有兜底源真的能给出够长的完整历史才动库存 —— 否则宁可保留旧数据，
    不能为了"新鲜"把能用的历史毁掉。
    """
    db_first, _, db_n = bar_store.coverage(symbol)
    rebuild_from = min(full_start, db_first.replace("-", "")) if db_first else full_start
    df_full, src_full = pull(rebuild_from)
    if df_full is None or len(df_full) < bar_store.MIN_BARS:
        logger.info("%s 兜底源也拉不到完整历史，保留原库存", symbol)
        return bar_store.merge_bars(db_df, df_full)
    # 深度不能倒退：BaoStock 的 ETF 历史比东财短得多，为了"新鲜"把三年
    # 换成几个月，回测就没数据了。宁可让库存冻着，等首选源恢复。
    if db_n and len(df_full) < db_n * bar_store.REBASE_MIN_DEPTH_RATIO:
        logger.info("%s 兜底源只有 %d 根（库存 %d 根），不做切换以保住回测历史",
                    symbol, len(df_full), db_n)
        return bar_store.merge_bars(db_df, df_full)
    logger.info("%s 首选源已停摆超过 %d 天，整段切换到 %s（%d 根，原 %d 根）",
                symbol, bar_store.REBASE_AFTER_DAYS, src_full, len(df_full), db_n)
    bar_store.purge(symbol)
    bar_store.save_bars(symbol, df_full, src=src_full)
    return df_full


def _norm_date_col(df):
    """把 date 列统一成 YYYY-MM-DD 字符串（AkShare/BaoStock 格式不一致）。"""
    if df is None or "date" not in df.columns:
        return df
    df = df.copy()
    df["date"] = df["date"].astype(str).str[:10]
    return df


def _fetch_daily_bars_baostock(symbol: str, start: str, end: str):
    import pandas as pd

    code = ("sh." if symbol.startswith(("5", "6")) else "sz.") + symbol
    start_date = f"{start[:4]}-{start[4:6]}-{start[6:]}"
    end_date = f"{end[:4]}-{end[4:6]}-{end[6:]}"
    try:
        # 复用会话：BaoStock login 要 30+ 秒，不能每只标的都登一次
        from backend.engine.baostock_session import query_k_data
        rows, fields = query_k_data(code, start_date, end_date)
        if not rows:
            return None
        df = pd.DataFrame(rows, columns=fields)
        for col in ["open", "high", "low", "close", "volume", "amount"]:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        # 不做 tail 截断：长区间回测预取需要完整范围，调用方自行切片
        return df.dropna(subset=["open", "high", "low", "close"])
    except Exception as e:
        logger.info("Qbot策略BaoStock K线拉取失败 %s: %s", symbol, e)
        return None


def _sig(name: str, vote: float, reason: str, value=None) -> dict:
    return {"name": name, "vote": vote, "reason": reason, "value": value}


def _combine_votes(signals: list[dict]) -> float:
    if not signals:
        return 0.5
    total_weight = 0
    weighted = 0
    # 内置权重统一从因子目录取（单一来源）。这里以前抄了一份 8 项的表，
    # 目录后来增补了 ETF 份额与筹码，抄来的那份就悄悄落后了。
    try:
        from backend.engine.factor_composer import builtin_weights
        weights = builtin_weights()
    except Exception:                      # 目录不可用时退回等权
        weights = {}
    for s in signals:
        w = weights.get(s["name"], 1.0)
        total_weight += w
        weighted += w * float(s.get("vote", 0))
    raw = weighted / total_weight if total_weight else 0
    return max(0.0, min(1.0, 0.5 + raw * 0.35))


def _bollinger_signal(df):
    close = df["close"]
    ma = close.rolling(20).mean()
    std = close.rolling(20).std()
    mid, upper, lower = ma.iloc[-1], (ma + 2 * std).iloc[-1], (ma - 2 * std).iloc[-1]
    price = close.iloc[-1]
    # 波动为 0（横盘/停牌复牌首日）时上轨 == 下轨 == 中轨 == 现价，
    # `price <= lower` 恒真，会把「没有任何方向信息」的空转行情投成最强多票。
    # 布林带的语义是「偏离均值多少个标准差」，标准差为 0 就没有偏离可言。
    std_last = std.iloc[-1]
    if not (std_last > 0):
        return _sig("布林线均值回归", 0, "价格波动为0，布林带无方向信息", round(price, 4))
    if price <= lower:
        return _sig("布林线均值回归", 1, "价格触及/跌破下轨，均值回归偏多", round(price, 4))
    if price >= upper:
        return _sig("布林线均值回归", -1, "价格触及/突破上轨，短线追高风险", round(price, 4))
    if price > mid:
        return _sig("布林线均值回归", 0.25, "价格位于中轨上方，结构偏稳", round(price, 4))
    return _sig("布林线均值回归", 0, "价格在布林带中性区域", round(price, 4))


def _ma_ema_signal(df):
    close = df["close"]
    ma20 = close.rolling(20).mean().iloc[-1]
    ema25 = close.ewm(span=25, adjust=False).mean().iloc[-1]
    price = close.iloc[-1]
    if price > ma20 and price > ema25:
        return _sig("均线/EMA", 1, "收盘价站上20日均线和25日EMA")
    if price < ma20 and price < ema25:
        return _sig("均线/EMA", -1, "收盘价低于20日均线和25日EMA")
    return _sig("均线/EMA", 0, "价格在均线附近震荡")


def _kdj_macd_signal(df):
    close, high, low = df["close"], df["high"], df["low"]
    # 交叉判定要取 [-2]/[-1] 两根；只有 1 根时直接给中性，别让因子层抛 IndexError
    #（生产有 len(df) < 35 的守卫，但因子函数不该依赖调用方兜底）。
    if len(close) < 2:
        return _sig("KDJ+MACD", 0, "K线不足两根，无法判定交叉")
    low_n = low.rolling(9).min()
    high_n = high.rolling(9).max()
    rsv = (close - low_n) / (high_n - low_n).replace(0, None) * 100
    k = rsv.ewm(com=2, adjust=False).mean()
    d = k.ewm(com=2, adjust=False).mean()
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    dif = ema12 - ema26
    dea = dif.ewm(span=9, adjust=False).mean()
    k_cross = k.iloc[-2] <= d.iloc[-2] and k.iloc[-1] > d.iloc[-1]
    macd_cross = dif.iloc[-2] <= dea.iloc[-2] and dif.iloc[-1] > dea.iloc[-1]
    if k_cross and macd_cross:
        return _sig("KDJ+MACD", 1, "KDJ 与 MACD 同时金叉")
    if k.iloc[-1] > d.iloc[-1] and dif.iloc[-1] > dea.iloc[-1]:
        return _sig("KDJ+MACD", 0.6, "KDJ 与 MACD 均处于多头区")
    if k.iloc[-1] < d.iloc[-1] and dif.iloc[-1] < dea.iloc[-1]:
        return _sig("KDJ+MACD", -0.6, "KDJ 与 MACD 均处于空头区")
    return _sig("KDJ+MACD", 0, "KDJ/MACD 信号分歧")


def _rsi_stochrsi_signal(df):
    import numpy as np

    period = 14
    # 只用 numpy 数组：180 根 K 线上这套 pandas rolling/除法要 6~10ms，几乎全是
    # 调度开销；numpy 手写同口径实现只要几十微秒（口径逐位对齐，见下）。
    close = df["close"].to_numpy(dtype=float)
    n = close.shape[0]
    if n < period:                       # 连一个 14 日窗口都填不满 → RSI 全 NaN
        return _sig("RSI/StochRSI", 0, "RSI 样本不足")

    # close.diff()：首行 NaN，之后逐根差分。首行那个 NaN 会顺窗口传播（见下），
    # 但必须显式写出来，否则会拿 close[0]-close[1] 当成第一根的有效增量。
    delta = np.empty(n, dtype=float)
    delta[0] = np.nan
    np.subtract(close[1:], close[:-1], out=delta[1:])

    # gain/loss 的 14 日 rolling mean。pandas rolling 默认 min_periods=window，
    # 窗口里只要有一个 NaN（首行、停牌缺口）整窗就是 NaN；这里让 NaN 直接走
    # sum 传播，NaN 位置与 `rolling(14).mean()` 逐点一致。
    # 只要末值，所以只切末 2*period-1 根增量（末 14 个 RSI 覆盖的全部窗口）。
    win = np.lib.stride_tricks.sliding_window_view(delta[max(0, n - 2 * period + 1):], period)
    gain = np.maximum(win, 0.0).sum(axis=1) / period
    loss = np.maximum(-win, 0.0).sum(axis=1) / period

    # loss == 0 时 rs 是 inf 或 NaN，必须按旧实现的 mask 口径补值：
    # 区间内只涨不跌 → RSI 饱和到 100；完全无波动（gain == loss == 0）→ 50。
    # 这两种情况都不能漏成 NaN，否则 `value` 会带 NaN 落库/序列化。
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = gain / loss
        rsi = 100.0 - 100.0 / (1.0 + rs)
    no_loss = loss == 0
    rsi = np.where(no_loss & (gain > 0), 100.0, rsi)
    rsi = np.where(no_loss & (gain == 0), 50.0, rsi)

    # StochRSI 只要末值：末 14 个 RSI 的 rolling min/max。不足 14 个（窗口没填满）
    # → NaN，同 min_periods=14。分母为 0 或 NaN → NaN，同 replace(0, None)。
    r = rsi[-1]
    if rsi.shape[0] >= period:
        lowest = rsi[-period:].min()
        highest = rsi[-period:].max()
    else:
        lowest = highest = np.nan
    span = highest - lowest
    if span != span or span == 0:
        s = np.nan
    else:
        s = (r - lowest) / span
    # StochRSI 在「RSI 区间恒定」时同样是 NaN；给中性 0.5，别让后面比较误判。
    if s != s:
        s = 0.5
    if r != r:  # 样本不足（rolling 窗口还没填满）→ 中性，不落 NaN
        return _sig("RSI/StochRSI", 0, "RSI 样本不足")
    if r < 35 and s < 0.25:
        return _sig("RSI/StochRSI", 1, "RSI 与 StochRSI 处于低位，存在反弹条件", round(float(r), 2))
    if r > 70 and s > 0.8:
        return _sig("RSI/StochRSI", -1, "RSI 与 StochRSI 处于高位，注意过热", round(float(r), 2))
    if 45 <= r <= 65:
        return _sig("RSI/StochRSI", 0.25, "RSI 位于健康区间", round(float(r), 2))
    return _sig("RSI/StochRSI", 0, "RSI 未给出明确背离/超买超卖", round(float(r), 2))


def _arbr_signal(df):
    import numpy as np

    period = 26
    # AR/BR 分子分母都是 26 日 rolling sum，而函数只取最后一个值 —— 直接对末窗口
    # 求 sum 即可，不必把 150+ 个窗口都算出来（pandas 版 3.3ms，这里几微秒）。
    high = df["high"].to_numpy(dtype=float)
    low = df["low"].to_numpy(dtype=float)
    open_ = df["open"].to_numpy(dtype=float)
    close = df["close"].to_numpy(dtype=float)
    n = close.shape[0]
    arv = brv = float("nan")             # 样本不足：rolling 全 NaN，值也保持 NaN
    if n >= period:
        h, l, o = high[-period:], low[-period:], open_[-period:]
        # close.shift(1)：窗口首根的「昨收」取窗口外那一根；n == period 时没有
        # 上一根，首根为 NaN（与 shift 一致，不许用 close[0] 顶替）。
        prev = np.empty(period, dtype=float)
        prev[0] = close[n - period - 1] if n > period else np.nan
        prev[1:] = close[n - period:n - 1]
        ar_den = float(np.sum(o - l))
        br_den = float(np.sum(prev - l))
        # 先 rolling sum 再处理除零（单 bar open==low 不能让整条被跳过）；
        # 分母为 0 → NaN，语义同旧的 replace(0, None)，不要改成 0。
        if ar_den != 0:
            arv = float(np.sum(h - o)) / ar_den * 100
        if br_den != 0:
            brv = float(np.sum(h - prev)) / br_den * 100
    if 70 <= arv <= 150 and 70 <= brv <= 180:
        return _sig("ARBR情绪", 0.5, "AR/BR 情绪区间较健康", {"AR": round(float(arv), 1), "BR": round(float(brv), 1)})
    if arv > 180 or brv > 250:
        return _sig("ARBR情绪", -0.7, "AR/BR 过热，短线情绪偏拥挤", {"AR": round(float(arv), 1), "BR": round(float(brv), 1)})
    if arv < 60 and brv < 60:
        return _sig("ARBR情绪", 0.4, "AR/BR 较低，存在情绪修复空间", {"AR": round(float(arv), 1), "BR": round(float(brv), 1)})
    return _sig("ARBR情绪", 0, "AR/BR 情绪中性", {"AR": round(float(arv), 1), "BR": round(float(brv), 1)})


def _aroon_signal(df):
    high, low = df["high"], df["low"]
    period = 25
    recent_high_pos = high.tail(period).values.argmax()
    recent_low_pos = low.tail(period).values.argmin()
    # argmax pos=0 是最老 bar, pos=period-1 是最新 bar
    # Aroon Up = 最高价越近越高(100)，越远越低(0)
    up = recent_high_pos / (period - 1) * 100
    down = recent_low_pos / (period - 1) * 100
    if up >= 70 and up > down:
        return _sig("Aroon趋势", 0.8, "Aroon Up 强于 Down，趋势偏多", {"up": round(float(up), 1), "down": round(float(down), 1)})
    if down >= 70 and down > up:
        return _sig("Aroon趋势", -0.8, "Aroon Down 强于 Up，趋势偏弱", {"up": round(float(up), 1), "down": round(float(down), 1)})
    return _sig("Aroon趋势", 0, "Aroon 未形成单边趋势", {"up": round(float(up), 1), "down": round(float(down), 1)})


def _rsrs_beta(high, low, n: int = 18):
    """滚动 OLS 斜率（x=low、y=high），返回每个窗口的 beta（跳过 low 全等的窗口）。

    闭式解：``slope = (n*Σxy - Σx*Σy) / (n*Σx² - (Σx)²)``，用前缀和一次算出
    全部窗口。原实现逐窗口 ``np.polyfit``（180 根 K 线就是 163 次，实测 20 次
    调用 0.14s）；前缀和版本是 O(m)，实测快 60 倍以上且逐点一致（差 ~1e-13）。

    先各减首个值：OLS 斜率对整体平移不变，而价格是 1e3 量级，不平移的话
    Σx² 与 (Σx)² 相消会吃掉有效位（实测 180 根时误差 5e-11 → 2e-13）。
    """
    import numpy as np

    high = np.asarray(high, dtype=float)
    low = np.asarray(low, dtype=float)
    m = len(high)
    if m < n:
        return np.empty(0, dtype=float)

    xs = low - low[0]
    ys = high - high[0]
    cs_x = np.concatenate(([0.0], np.cumsum(xs)))
    cs_y = np.concatenate(([0.0], np.cumsum(ys)))
    cs_xx = np.concatenate(([0.0], np.cumsum(xs * xs)))
    cs_xy = np.concatenate(([0.0], np.cumsum(xs * ys)))
    right = np.arange(n, m + 1)               # 窗口右端（开区间）
    sx = cs_x[right] - cs_x[right - n]
    sy = cs_y[right] - cs_y[right - n]
    sxx = cs_xx[right] - cs_xx[right - n]
    sxy = cs_xy[right] - cs_xy[right - n]
    den = n * sxx - sx * sx
    num = n * sxy - sx * sy
    # 分母为 0（窗口内 low 全等）→ 该窗口 beta 记 0；随后和原实现一样跳过，
    # 不进入 slopes，所以「样本不足」的判断口径不变。
    with np.errstate(divide="ignore", invalid="ignore"):
        beta = np.where(den == 0, 0.0, num / den)

    # 原实现用 np.std(x) == 0 跳过常数窗口；ptp == 0 是等价判据，且不受
    # 大幅值下 std 舍入的影响。
    windows = np.lib.stride_tricks.sliding_window_view(low, n)
    valid = (windows.max(axis=1) - windows.min(axis=1)) != 0
    return beta[valid]


def _rsrs_signal(df):
    import numpy as np

    slopes = _rsrs_beta(df["high"], df["low"], 18)
    if len(slopes) < 30:
        return _sig("RSRS择时", 0, "RSRS 样本不足")
    arr = np.array(slopes[-60:])
    sd = float(arr.std())
    mean_abs = abs(float(arr.mean()))
    # 光滑趋势里 beta 是常数，窗口间只差浮点噪声（std ~1e-14），
    # 直接除会把这串噪声放大成 z=3.9 的「强信号」（连单边下跌都能投 +0.8）。
    # 用相对阈值判定「没有可比较的离散度」：此时标准分没有意义，给中性。
    if sd <= 1e-6 * max(1.0, mean_abs):
        return _sig("RSRS择时", 0, "RSRS 斜率离散度过小，标准分无意义", round(float(arr[-1]), 4))
    z = (arr[-1] - arr.mean()) / sd
    if z > 0.7:
        return _sig("RSRS择时", 0.8, "RSRS 斜率标准分偏强", round(float(z), 2))
    if z < -0.7:
        return _sig("RSRS择时", -0.8, "RSRS 斜率标准分偏弱", round(float(z), 2))
    return _sig("RSRS择时", 0, "RSRS 择时中性", round(float(z), 2))
