"""回测引擎：基于 qbot_strategies 技术信号的历史模拟交易。"""
from __future__ import annotations

import logging
import math
import random
import uuid
from collections import defaultdict
from datetime import datetime, timedelta

from backend.config import get_config
from backend.engine import score_cache
from backend.engine.instrument_kind import is_etf_code

logger = logging.getLogger(__name__)

_running_tasks: dict[str, dict] = {}

# 回测基准：沪深300 指数在 daily_bars 里的代码（与复盘/大盘档位同一个）
_BENCHMARK_SYMBOL = "IDX000300"

# 基准窗口允许的对齐误差（自然日）：超过就判「基准覆盖不足」，不拿错窗口硬算。
# 10 天能容下周末+短假，但挡得住「基准历史缺一大段」这种数量级的错位。
_BENCHMARK_ALIGN_DAYS = 10

# 选股排名模式（对照实验用）：只认这五个小写字面量，别的一律按 "score"。
# 只做去首尾空白，不做大小写宽松匹配——"REVERSE "（大写）按非法处理，会以
# selection_rank_requested 回显，而不是悄悄跑成另一组对照；"reverse " 这种
# 只多了空白的手写配置则会被接受（空白不是语义）。
# "rel20" = 按 20 日动量（qbot_strategies.trailing_return）从高到低排，
# 用来验证「横截面动量排序是否比技术分排序有信息」；买入线不受它影响。
# "lowvol" = 按 20 日收益率的标准差（qbot_strategies.trailing_volatility）
# 从低到高排，验证「低波动优先是否比技术分排序有信息」；同样只换过线之后的
# 排序，买入线（技术分 >= 0.6）一个字没改。
_SELECTION_RANKS = ("score", "reverse", "random", "rel20", "lowvol", "volblend")

# 买入线：当天排名分 >= 0.6 的候选才算「过线」，才有资格排进买入队列。
# 抽成常量是因为「过线/不过线」现在有两个读者：选股循环的 `score >= ...`
# 与 top_unbuyable_score 的 `score < ...`。两处各写一个 0.6 迟早会漂移，
# 而漂移后 reason 会把「其实没到线」记成别的态 —— 静默的归因错误。
_BUY_SCORE_THRESHOLD = 0.6

# 目标仓位补位的默认宽度（`risk_overrides.topup_gap`）：补位下限 =
# 买入线 - 0.10 = 0.50。为什么是 0.10：0.5 附近还是「有信号、只是不够强」的
# 边缘，再往下就是噪声了 —— 补位是「把闲置现金填进仓位」，不是「降标买票」。
_TOPUP_GAP_DEFAULT = 0.10

# 仓位口径（`risk_overrides.position_sizing`）。默认 equal_cash = 老行为：
# 每只标的都拿 `total_assets * max_position_pct` 的预算。inverse_vol 时改成
# 按 1/波动率 加权 —— 同样一笔钱，高波动的票少给、低波动的票多给。
# 只认这两个小写字面量，其它值 warning 一次后回落 equal_cash。
_POSITION_SIZING_MODES = ("equal_cash", "inverse_vol")
# 波动率窗口（默认 20 个交易日）：2 个日收益是样本标准差的绝对下限。
_VOL_LOOKBACK_DEFAULT = 20
# 年化波动率目标（默认 0.25 = 25%）：raw = vol_target / vol。
_VOL_TARGET_DEFAULT = 0.25
# 权重夹取上下界（默认 0.5 / 1.5）：单只最多半仓、最多 1.5 倍标准预算，
# 归一化之后平均权重仍严格是 1.0。
_VOL_WEIGHT_FLOOR_DEFAULT = 0.5
_VOL_WEIGHT_CAP_DEFAULT = 1.5
# 日收益年化：A 股一年约 252 个交易日（与 metrics 的 Sharpe 年化同一口径）。
_VOL_ANNUALIZATION_DAYS = 252

# 候选归因四态（reason 的全部取值，也是 metrics["candidate_reasons"] 的键序）。
# 顺序固定：ok → no_signal → below_threshold → no_slot，跨轮比较时不能改。
_CANDIDATE_REASONS = ("ok", "no_signal", "below_threshold", "no_slot")

# 大盘档位的四个计数桶（metrics["market_regime"]["regime_days"] 的键序，含 0）。
# `未知` 是 market_regime 自己会返回的一个真实档位（指数数据不足），不是「没算」；
# 没算出档位的日子只进 regime_errors，不落进任何一个桶 —— 否则「数据不足」与
# 「闸门实现挂了」会被混成同一个数字。
_REGIME_BUCKETS = ("进攻", "中性", "防御", "未知")

# 防御档放行的 ETF 类别：宽基指数 ETF 与分散型策略 ETF（红利/低波/股息/价值/
# 现金流），与 risk._check_market_regime 的白名单同一口径。行业/主题 ETF 与
# 个股在防御档一律不开新仓；`_classify_etf` 对认不出的标的也返回 etf_sector。
_DEFENSE_ETF_TYPES = ("etf_broad", "etf_strategy")

# 引擎真正会读的 risk_overrides 键。不在这张表里的键一律 warning ——
# 静默忽略一个「以为生效了」的参数，会让整轮实验得出反向结论：
# 2026-11-05 的 `max_etf_picks` 被写进 risk_overrides，引擎照跑不报错，
# 十六格读数全是「不限配额」的结果，看起来像「配额没用」。
_KNOWN_RISK_OVERRIDES = frozenset({
    "max_position_pct",
    "max_stocks",
    "stop_loss_pct",
    "take_profit_pct",
    # 盘中止损/止盈成交模型（默认关闭）：和 stop_loss_pct 一起配最顺手，
    # 所以只在 risk_overrides 顶层认这一个键（见 __init__ 的读取路径说明）。
    "intraday_stops",
    # 行业 ETF 集中度上限（默认 None = 不限）：0 表示一只行业 ETF 都不许持有。
    # 与 max_etf_picks 同属「选股配额」，但那个是顶层配置、这个是 risk_overrides
    # —— 它还没有生产侧对应物，先只当作实验通道；认错层级会被警告而不是静默失效。
    "max_sector_etf",
    # 混合排序系数 λ（第 25 轮，只被 selection_rank="volblend" 读到）。放在
    # risk_overrides 顶层是为了走 `--risk-override` 这条现成通道做 λ 扫描：
    # 它和 max_sector_etf 一样还没有生产侧对应物，先只当实验通道。
    "selection_vol_penalty",
    # 买入线（默认沿用模块常量 0.6 = 生产 signal_history.BUY_MIN）。
    # 它只改回测判据，不动生产：阈值是「过滤器」而不是排序，随 seed 的噪声
    # 不抵消它的效果，所以是当前最值得量的旋钮（第 29 轮）。
    "buy_score_threshold",
    # 防御档宽基/策略 ETF 的单独买入线（默认 None = 关闭，合法范围 (0, 1]）：
    # 生产在防御档只放行 etf_broad/etf_strategy，但 0.60 的买入线对这两类同样
    # 生效，而宽基 ETF 的技术分均值只有 0.43 —— 防御档过去 17 个交易日 0 笔
    # 买入。这个键只放宽「开关开 + 当日防御 + 宽基/策略 ETF」那一格，其余候选
    # 仍用 buy_score_threshold；关闭时选股/闸门/metrics 逐字节不变。
    "defense_etf_min_score",
    # 移动止损（默认关闭）：盈利达到 trailing_stop_pct 后转向「从最高点回撤
    # trailing_give_back_pct 就卖」，两个键必须同时合法才生效。它不是又一个
    # 排序旋钮 —— 第 28 轮的后验证据是「止损砍对了（卖出后继续跑输）、止盈砍早了
    # （y3 卖出后还多涨 4.6~9.7pp）」，固定 +20% 止盈在牛市直接把赢家截断。
    "trailing_stop_pct",
    "trailing_give_back_pct",
    # 按大盘档位暂停离场（默认关闭）：列出的档位里不判止损/止盈/移动止损，
    # 只保留「更强标的替换」与窗口结束。第 36 轮的配对反事实显示：15 段 246 笔
    # 闭环里离场对同笔交易是 −1792 元的净损耗，而「无离场+替换」在 15 段上
    # 均值 +4.33pp、代价是 dd 均值 9.29→11.21 —— 这个旋钮就是把「上涨段不杀、
    # 下跌段照杀」拆成可测的一档，而不是二选一。
    "hold_mode_regimes",
    # 跳过「一手都买不起」的候选（默认关闭）：5600 元账户单标上限 1116 元时，
    # 股价 >11.16 元的票按 100 股一手算就是 0 股 —— `_execute_buy` 会静默返回、
    # 名额白白丢掉。打开后选股阶段就把这类候选跳过去，由排名更低的标的补位，
    # 这才是小账户该有的口径（否则选出来的票根本下不了单）。
    "skip_unaffordable",
    "stop_loss_mode",
    "atr_stop_multiplier",
    "position_mode",
    "atr_risk_pct",
    # 常量仓位系数（默认 1.0 = 关闭）：把每笔买入的仓位再乘一个固定系数，
    # 用于「半仓 vs 满仓」的纯仓位对照。它与大盘档位的动态 position_scale
    # 相乘（只在选股出口乘一次），不动评分/买入线/排序/择时。
    "position_scale",
    # 目标仓位补位（默认 None = 关闭，实验通道）：账户目标仓位按
    # 「总资产 × target_invested」算，收盘时若实际仓位低于它，就从**没过买入线
    # 但 >= floor** 的候选里按同一 `_rank_candidates` 补几只进去。要解决的是
    # 「止损/止盈清仓后当天候选全在 0.6 以下，picks 为空、现金一直躺着」——
    # 实测仓位长期只有 61~70%。它默认关闭：买入线/排序/配额一个字节不改，
    # 关闭时选股路径与改动前逐字节一致，所以只能当实验通道。
    "target_invested",
    # 补位下限的宽度（默认 0.10，target_invested 的从属参数）：floor =
    # buy_score_threshold - topup_gap。单给不生效（没有主开关就没有补位），
    # 但它写错时只回落 0.10、不会把主开关悄悄关掉 —— 与 target_invested
    # 「非法即关闭」不同，理由见 `_parse_topup_gap`。
    "topup_gap",
    # 仓位口径（默认 equal_cash = 老行为）：inverse_vol 时每只标的的资金预算按
    # 1/波动率 加权（高波动少给钱）。它只改「每只给多少钱」——选谁、评分、
    # 买入线、排序、ETF 配额全都不动，默认关闭时 orders / nav_curve / metrics
    # 与改动前逐字节一致。
    "position_sizing",
    # 波动率窗口（默认 20 个交易日）：至少要 2 个日收益才算得出一段离散度。
    # 它是从属参数，写错只回落默认、不会把主开关悄悄关掉。
    "vol_lookback_days",
    # 年化波动率目标（默认 0.25 = 25%）：raw = vol_target / vol。
    "vol_target",
    # 权重下界/上界（默认 0.5 / 1.5）：cap 必须 >= floor，冲突时两者一起回落
    # 默认 —— 上下界反转的 clamp 是个说不清的口径，不能带着跑。
    "vol_weight_floor",
    "vol_weight_cap",
    # 入场波动过滤（默认 None = 关闭）：候选的 20 日年化波动高于阈值就**整只
    # 不买**（不是缩小金额）。取不到波动一律放行 —— 缺数据不能当拒买理由。
    # 与 vol_* / position_sizing 同属波动旋钮，放在一起；不注册进这张表会让
    # 引擎打「未识别键…会忽略」的 warning，跑批日志会误导人以为它没生效。
    "max_entry_vol",
})

# 进程内「这个环境没有 Mongo」的负缓存：get_db() 每次失败都要等 5s 超时，
# 回测单测一个进程会建几十个引擎，不能让快照记录把测试拖成几分钟。
_snapshot_db_missing = False


def _days_between(start: str, end: str) -> int | None:
    """两个 ISO 日期相差的自然日（end - start）；解析不了返回 None。"""
    try:
        d1 = datetime.strptime(str(start)[:10], "%Y-%m-%d")
        d2 = datetime.strptime(str(end)[:10], "%Y-%m-%d")
    except (TypeError, ValueError):
        return None
    return (d2 - d1).days


def _candidate_reason(
    passed: int, buyable: int, top_score: float | None, slots_free: int | None = None
) -> str:
    """当天候选「为什么没买到」的归因（四态，跨轮比较必须逐字一致）。

    判定树（顺序即优先级，严格照这个口径实现）：
    - `slots_free` 已知且 `<= 0` → `"no_slot"`：仓位已满，选股整段被跳过。
      这一条必须放在最前面：满仓日 `passed=0/top_score=None`，若先看信号就会
      被误记成「没信号」，y2 实测 243 天里 237 天会被这样吞掉；
    - `buyable > 0` → `"ok"`：当天真的排进了 ≥1 只买单（哪怕 buyable < passed，
      被 top_n/仓位裁剪过也只算「买到了」）；
    - `buyable == 0` 且 `passed == 0`：
      - `top_score` 为 None 或 <= 0 → `"no_signal"`：当天一只可评的都没有；
      - 否则 → `"below_threshold"`：有候选，但最高分都没到 0.6 买入线；
    - `buyable == 0` 且 `passed > 0` → `"no_slot"`：有信号但没买到。档位
      （max_stocks/top_n）、ETF 配额、资金/风控任何一处拦下都归这里 ——
      对策略而言都是「有信号、没成交」。

    `slots_free` 缺省（None）时退化为旧口径，供只关心信号的调用方使用。
    """
    if slots_free is not None and slots_free <= 0:
        return "no_slot"
    if buyable > 0:
        return "ok"
    if passed == 0:
        if top_score is None or top_score <= 0:
            return "no_signal"
        return "below_threshold"
    return "no_slot"


def _parse_buy_threshold(value) -> float:
    """解析 `risk_overrides.buy_score_threshold`，非法值回落模块默认 0.6。

    合法区间是开区间 (0, 1]：0 会让回测「永不买入」（且看起来像策略自己不想买），
    >1 会让「一天都没有候选」，两种都不该由配置悄悄造成；bool 是 int 的子类，
    必须显式排除（`True` 会被当成 1.0 变成「全都能买」）。
    """
    if value is None:
        return _BUY_SCORE_THRESHOLD
    if isinstance(value, bool):
        logger.warning("buy_score_threshold 不接受 bool（%r），回落 %.2f",
                       value, _BUY_SCORE_THRESHOLD)
        return _BUY_SCORE_THRESHOLD
    try:
        number = float(value)
    except (TypeError, ValueError):
        logger.warning("buy_score_threshold 不是数值（%r），回落 %.2f",
                       value, _BUY_SCORE_THRESHOLD)
        return _BUY_SCORE_THRESHOLD
    if not (0.0 < number <= 1.0) or number != number:   # NaN 也走这里
        logger.warning("buy_score_threshold 超出 (0, 1]（%r），回落 %.2f",
                       value, _BUY_SCORE_THRESHOLD)
        return _BUY_SCORE_THRESHOLD
    return number


def _parse_fraction(value, key: str, *, allow_one: bool = False) -> float | None:
    """解析 `trailing_*` 这类「(0, 1) 区间内的小数」，非法值返回 None（= 关掉）。

    与 `_parse_buy_threshold` 的区别：这里没有「合理的默认值」，缺省就应该是
    关闭，所以非法/缺失一律 None，由调用方决定要不要 warning。0 也不算合法：
    「回撤 0% 就卖」等价于「一涨就卖」，不是用户想表达的东西。

    `allow_one=True` 把上界改成闭区间 (0, 1]：买入线类的键（如
    `defense_etf_min_score`）里 1.0 是合法配置（「不再另设一条线」）。默认值
    保持 False，`trailing_*`/仓位系数仍然只认 (0, 1) —— 0.999 与 1.0 在那里
    语义不同（前者几乎不触发，后者等于关闭），既有调用点逐字节不变。
    """
    if value is None:
        return None
    if isinstance(value, bool):
        logger.warning("%s 不接受 bool（%r），按关闭处理", key, value)
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        logger.warning("%s 不是数值（%r），按关闭处理", key, value)
        return None
    upper_ok = number <= 1.0 if allow_one else number < 1.0
    if not math.isfinite(number) or not 0.0 < number or not upper_ok:
        logger.warning("%s 超出 %s（%r），按关闭处理", key,
                       "(0, 1]" if allow_one else "(0, 1)", value)
        return None
    return number


def _parse_topup_gap(value) -> float:
    """解析补位下限的宽度（`risk_overrides.topup_gap`），非法值回落 0.10。

    为什么不能复用 `_parse_fraction`：那个 parser 的语义是「非法 = 关掉这个
    功能」，而 topup_gap 是 target_invested 的**从属参数** —— 主开关已经由
    target_invested 决定，一个写错的小数不该把整条补位通道悄悄关掉（读数会
    看起来像「补位没用」，正是最难查的一类实验事故）。所以这里唯一的兜底
    是回到默认宽度 0.10；缺省/None 不 warning（绝大多数轮次根本不补位）。
    """
    if value is None:
        return _TOPUP_GAP_DEFAULT
    if isinstance(value, bool):
        logger.warning("topup_gap 不接受 bool（%r），回落 %.2f",
                       value, _TOPUP_GAP_DEFAULT)
        return _TOPUP_GAP_DEFAULT
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        logger.warning("topup_gap 不是数值（%r），回落 %.2f",
                       value, _TOPUP_GAP_DEFAULT)
        return _TOPUP_GAP_DEFAULT
    if not math.isfinite(number) or not 0.0 < number < 1.0:
        logger.warning("topup_gap 超出 (0, 1)（%r），回落 %.2f",
                       value, _TOPUP_GAP_DEFAULT)
        return _TOPUP_GAP_DEFAULT
    return number


def _parse_position_sizing(value) -> str:
    """解析仓位口径（`risk_overrides.position_sizing`），只认两种小写字面量。

    缺省/None 静默取 equal_cash（绝大多数轮次不开这个通道）；其它任何值都先
    warning 一次再回落 equal_cash —— 静默把 `"inverse_vol "` 之类写错的值当成
    默认，会让整轮实验得出「这个旋钮没用」的结论，而其实是它根本没生效。
    只做首尾空白裁剪，不做大小写宽松匹配（与 `_SELECTION_RANKS` 同口径）。
    """
    if value is None:
        return "equal_cash"
    if isinstance(value, str):
        mode = value.strip()
        if mode in _POSITION_SIZING_MODES:
            return mode
    logger.warning("position_sizing 只接受 %s（收到 %r），按 equal_cash 处理",
                   " / ".join(_POSITION_SIZING_MODES), value)
    return "equal_cash"


def _parse_vol_lookback(value) -> int:
    """解析波动率窗口（`risk_overrides.vol_lookback_days`），非法值回落 20。

    合法值是 >= 2 的整数（整值浮点 20.0 与数值字符串 "20" 也算：值本身是整数，
    不存在截断歧义）；2.5 按脏值处理而不四舍五入 —— 悄悄改掉用户给的窗口比
    报错更难查。bool 是 int 的子类，`True` 会被当成 1 天，必须显式排除。
    少于 2 个收益算不出样本离散度，所以 < 2 一律回落默认。
    """
    if value is None:
        return _VOL_LOOKBACK_DEFAULT
    if isinstance(value, bool):
        logger.warning("vol_lookback_days 不接受 bool（%r），回落 %d",
                       value, _VOL_LOOKBACK_DEFAULT)
        return _VOL_LOOKBACK_DEFAULT
    if isinstance(value, int):
        number = value
    else:
        try:
            parsed = float(value)
        except (TypeError, ValueError, OverflowError):
            logger.warning("vol_lookback_days 不是数值（%r），回落 %d",
                           value, _VOL_LOOKBACK_DEFAULT)
            return _VOL_LOOKBACK_DEFAULT
        if not math.isfinite(parsed) or not parsed.is_integer():
            logger.warning("vol_lookback_days 不是整数（%r），回落 %d",
                           value, _VOL_LOOKBACK_DEFAULT)
            return _VOL_LOOKBACK_DEFAULT
        number = int(parsed)
    if number < 2:
        logger.warning("vol_lookback_days 小于 2（%r），回落 %d",
                       value, _VOL_LOOKBACK_DEFAULT)
        return _VOL_LOOKBACK_DEFAULT
    return number


def _parse_vol_weight(value, key: str, default: float) -> float:
    """解析波动率加权的正数参数（target / floor / cap），非法值回落默认。

    为什么不能复用 `_parse_fraction`：这三个数没有「(0, 1) 区间」语义 ——
    vol_target 是年化波动率目标（0.25 = 25%，允许 >1 的高波动目标），
    floor/cap 是权重上下界（可以 >1）。所以只要求有限正数；bool / 非数值 /
    NaN / inf / <=0 一律 warning 后回落默认值。它们全是从属参数：写错只回落
    默认，绝不悄悄把主开关关掉（那样读数会看起来像「加权没用」）。
    """
    if value is None:
        return default
    if isinstance(value, bool):
        logger.warning("%s 不接受 bool（%r），回落 %s", key, value, default)
        return default
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        logger.warning("%s 不是数值（%r），回落 %s", key, value, default)
        return default
    if not math.isfinite(number) or number <= 0:
        logger.warning("%s 必须是有限正数（%r），回落 %s", key, value, default)
        return default
    return number


def _parse_entry_vol(value) -> float | None:
    """解析入场波动上限（`risk_overrides.max_entry_vol`），非法值返回 None（关闭）。

    语义：候选的**年化已实现波动率**高于这个值就整只不买（0.45 = 45%）。
    合法区间是 (0, 3]：0 会让「任何有波动」的标的全被拒（等于停止开仓），
    >3 在年化口径下几乎不可能触发（写了也像没写），两者都不是用户想表达的东西。

    解析口径与同文件其它 parser 一致：None → None（关闭，**不** warning ——
    绝大多数轮次根本不打开这个旋钮）；bool 显式排除（`True` 是 int 的子类，
    会被当成 1.0，等于「几乎不拦」）；数值字符串（"0.45" / " 0.45 "）按
    `float(value)` 接受 —— 与 `_parse_vol_weight` / `_parse_fraction` /
    `_parse_buy_threshold` 同一个惯例（CLI 传参也会走到这条路径）；其余非数值、
    NaN、inf、<=0、>3 一律 warning 后按关闭处理（回测是长任务，一个配置笔误
    不该抛错）。

    刻意的**不对称**（别偷偷补齐）：这个过滤器只作用在主选股循环
    （`_simulate_day` 里 `if score >= cand_threshold:` 分支、进 `scores` 之前）。
    换仓通道 `_pick_replacement` / `_maybe_queue_weakest_replacement` **不**做
    入场波动检查 —— 那条通道默认关闭（`replace_weakest_gap > 0` 才开），替换的
    是「已持有的最弱仓位」，语义是「换掉谁」而不是「新开仓买不买」；把同一个
    阈值套进去会引入「高波动持仓永远换不掉」这种新失败模式，把两件事混进同一
    格读数。本次实验只量「新开仓时高波动就不买」，所以换仓保持原样；读
    metrics 时应知道 `skips` 只统计主选股通道。
    """
    if value is None:
        return None
    if isinstance(value, bool):
        logger.warning("max_entry_vol 不接受 bool（%r），按关闭处理", value)
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        logger.warning("max_entry_vol 不是数值（%r），按关闭处理", value)
        return None
    if not math.isfinite(number) or not 0.0 < number <= 3.0:
        logger.warning("max_entry_vol 超出 (0, 3]（%r），按关闭处理", value)
        return None
    return number


_REGIME_NAMES = ("进攻", "中性", "防御", "未知")


def _parse_regime_set(value, key: str) -> frozenset:
    """解析「档位集合」配置：返回其中的合法档位名集合，空集合 = 关闭。

    接受字符串（逗号/顿号/斜杠/空格分隔）或可迭代对象。不认识的词逐个 warning
    后丢弃 —— 档位名是 `market_regime` 的公开词汇（进攻/中性/防御/未知），
    写错一个字就静默变成「永不生效」是最难查的一类实验事故。
    """
    if value is None:
        return frozenset()
    if isinstance(value, str):
        raw = value
        for sep in ("，", "、", "/", "|", ";", "；"):
            raw = raw.replace(sep, ",")
        items = [part.strip() for part in raw.split(",")]
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = [str(part).strip() for part in value]
    else:
        logger.warning("%s 需要字符串或列表（%r），按关闭处理", key, value)
        return frozenset()
    keep = set()
    for item in items:
        if not item:
            continue
        if item in _REGIME_NAMES:
            keep.add(item)
        else:
            logger.warning("%s 里的档位名不认识（%r），忽略；合法值: %s",
                           key, item, "/".join(_REGIME_NAMES))
    return frozenset(keep)


def _safe_position_scale(value) -> float:
    """把大盘档位带的 position_scale 收敛成 [0, 1]；坏值按 1.0（等于不设闸门）。

    闸门只能减仓，不能加杠杆：>1 一律按 1.0。非数值 / None / NaN / inf / 负数
    也按 1.0 —— 与「regime_as_of 抛异常 = 本日不做闸门」同一口径。宁可少拦，
    不能因为一个坏字段把整段回测的买入全关掉（那会让读数看起来像策略自己不买）。
    0 是合法值（市场宽度极差时 market_regime 会给 0），由调用方按「不能开仓」处理。
    """
    try:
        scale = float(value)
    except (TypeError, ValueError, OverflowError):
        return 1.0
    if not math.isfinite(scale) or scale < 0 or scale > 1:
        return 1.0
    return scale


def evaluate_symbol(*args, **kwargs):
    """模块级转发：真正实现在 `qbot_strategies`，到调用时才解析。

    回测每天都要重放评分，`_simulate_day` 里原先直接
    `from backend.engine.qbot_strategies import evaluate_symbol` —— 那样测试只能
    打桩 `qbot_strategies.evaluate_symbol`，`backtest.evaluate_symbol` 根本不存在。
    保留一层转发，两种打桩方式都有效，也不把 qbot_strategies 的重量级导入
    （pandas/akshare）搬到模块加载期。
    """
    from backend.engine.qbot_strategies import evaluate_symbol as _impl
    return _impl(*args, **kwargs)


def _rank_candidates(scores, mode: str, date_str: str, seed=None,
                     top_k=None, vol_penalty: float = 0.1) -> list:
    """按 `selection_rank` 对**已过线**的候选排序，返回新列表（不改入参）。

    `scores` 是 `[(code, score, result), ...]`，只包含 `score >=
    buy_score_threshold` 的标的 —— 排序发生在买入线之后，五种模式都不能把
    0.59 的票放进来，也不改 `score` 本身。五种口径：

    - `"score"`（默认）：`(-score, code)`，与改动前逐字节一致；
    - `"reverse"`：`(score, code)`，在过线候选里挑分数最低的；
    - `"random"`：键 = `random.Random(f"{seed}:{date_str}:{code}").random()`，
      按键降序、同键按 code 升序。每个候选一个独立 `Random`：不碰全局 random
      状态，同一天同一池完全可复现（跨进程一致，Mersenne Twister 对固定种子的
      `random()` 序列是稳定的）；code 参与种子，同一只票在不同天/不同池里得到
      不同键；键在排序前一次性算好，不依赖 universe 的遍历顺序；
    - `"rel20"`：键 = `(-20日动量, code)`。动量由
      `qbot_strategies.trailing_return(code, date_str, 20)` 惰性导入计算（只读
      已加载的帧/库，不联网）。取不到的候选按「动量 = -inf」处理（所以排序键
      是 `+inf`），沉到队尾；平票与 None 之间都再按 code 升序定序，因此仍是
      全序，与 universe 输入顺序无关；
    - `"lowvol"`：键 = `(20日波动率, code)`，**升序**（低波动优先）。波动率由
      `qbot_strategies.trailing_volatility(code, date_str, 20)` 同样惰性导入
      计算，单位是「每交易日」、不年化（排序只看单调性）。取不到的（None /
      bool / 非数 / 非有限）按「波动率 = +inf」处理，沉到队尾但**不剔除**候选
      —— 排序只决定先后，不改变谁过线；平票与「取不到」之间同样按 code 升序
      定序，仍是全序。

    `top_k`（默认 None = 不粗筛）：先按综合分 `(-score, code)` 取前 `top_k` 个，
    再在这个子集上跑上面 `mode` 的排序。它是「用综合分做粗筛、用另一个口径做
    细排」—— 用来回答「在好票里挑低波动的」是否比「直接按波动率排全池」更好：
    粗筛只决定谁能进入细排，细排只决定子集内的先后，两个口径都只决定先后，
    谁过线仍由买入线决定（粗筛不会把 0.59 的票放进来，也不改 `score` 本身）。
    `top_k` 为 None / `<= 0` / `>= len(scores)` 时完全不做粗筛，行为与不传该
    参数逐字节一致（空池与「K 大于候选数」都走原路径）。

    `vol_penalty`（默认 0.1）：只被 `"volblend"` 读到的混合系数 λ。该模式按
    `-(score - λ × 波动分位)` 排序，分位 0 = 当天最低波动、1 = 最高（取不到的
    按 1 处理，沉底但不剔除）。λ=0 等价于 `"score"`，λ 越大越接近 `"lowvol"`；
    用分位而不是原波动是因为量纲差极大（ETF 0.5% vs 个股 3%），原值会让个股
    整片沉底。λ 非正/非数/非有限时按 0 处理（= score），不做隐式放大。

    平票必须显式按代码升序定序：Python 排序是稳定的，只按分数排时同分标的会
    保留 universe 的插入顺序 —— 同一批标的换个输入顺序就会选出不同的票
    （实测同一 277 只池，CSV 行序 11 笔/+3.04%，按 (-bars, code) 重排后
    9 笔/+3.85%）。`(-score, code)` 是全序，因此选股结果与输入顺序无关。

    未知 `mode` 一律按 `"score"`（与 `__init__` 的解析口径一致：非法值回退
    score，由 `selection_rank_requested` 回显原始请求）。
    """
    if top_k is not None:
        # 粗筛：先按综合分 (-score, code) 取前 K 个，再让下面的 mode 分支在
        # 子集上细排。只决定先后，不改变谁过线，也不改 score 本身。
        # 整值浮点（2.0）按 2 处理，与 `__init__` 的解析口径一致；bool 是 int
        # 的子类，必须显式排除（True 不能变成「取前 1 个」）。
        _k = int(top_k) if (isinstance(top_k, float)
                            and math.isfinite(top_k)
                            and top_k.is_integer()) else top_k
        if (not isinstance(_k, bool) and isinstance(_k, int)
                and 0 < _k < len(scores)):
            scores = sorted(scores, key=lambda x: (-x[1], x[0]))[:_k]
    if mode == "random":
        rk = {
            code: random.Random(f"{seed}:{date_str}:{code}").random()
            for code, _score, _result in scores
        }
        return sorted(scores, key=lambda x: (-rk[x[0]], x[0]))
    if mode == "reverse":
        return sorted(scores, key=lambda x: (x[1], x[0]))
    if mode == "rel20":
        # 惰性导入：qbot_strategies 会拉起 pandas 等重依赖，模块加载期不能碰
        # （与 evaluate_symbol 转发同一个理由）。
        from backend.engine import qbot_strategies
        rk: dict[str, float] = {}
        for code, _score, _result in scores:
            ret = qbot_strategies.trailing_return(code, date_str, 20)
            # bool 是 int 的子类；NaN/inf 也不能进排序键（比较全为 False 时
            # sorted 的顺序取决于输入顺序，等于把全序破坏掉）。取不到动量按
            # 「动量 = -inf」处理 → 排序键 -ret = +inf → 沉到队尾。
            if (isinstance(ret, bool) or not isinstance(ret, (int, float))
                    or not math.isfinite(float(ret))):
                rk[code] = float("inf")
            else:
                rk[code] = -float(ret)
        return sorted(scores, key=lambda x: (rk[x[0]], x[0]))
    if mode == "lowvol":
        # 惰性导入：与 rel20 同一个理由（qbot_strategies 会拉起 pandas 等重依赖，
        # 模块加载期不能碰）。
        from backend.engine import qbot_strategies
        rk: dict[str, float] = {}
        for code, _score, _result in scores:
            vol = qbot_strategies.trailing_volatility(code, date_str, 20)
            # bool 是 int 的子类；NaN/inf 也不能进排序键（比较全为 False 时
            # sorted 的顺序取决于输入顺序，等于把全序破坏掉）。取不到波动率按
            # 「波动率 = +inf」处理 → 沉到队尾，但**不剔除**候选：排序只决定
            # 先后，谁过线仍由买入线决定。
            if (isinstance(vol, bool) or not isinstance(vol, (int, float))
                    or not math.isfinite(float(vol))):
                rk[code] = float("inf")
            else:
                rk[code] = float(vol)
        return sorted(scores, key=lambda x: (rk[x[0]], x[0]))
    if mode == "volblend":
        # 综合分与波动率的**加权混合**：键 = -(score - λ × 波动分位)，波动分位
        # 0 = 当天最低波动、1 = 最高（取不到的按 1 = 最差处理，沉底但不剔除）。
        # 与 "lowvol" 的区别：lowvol 完全无视 score，volblend 只按波动扣分，
        # 所以「分数高很多」的票仍可能排在「波动低一点」的票前面 —— 这是
        # 「保住收益、只削回撤」的唯一连续旋钮。λ=0 等价于 "score"，
        # λ→∞ 逼近 "lowvol"。分位而不是原值：波动率跨标度量纲差很大
        # （ETF 0.5% vs 个股 3%），原值会让个股整片沉底。
        from backend.engine import qbot_strategies
        # λ 的脏值一律按 0 处理（= 纯 score）：小于 0 会把高波动标的推到前面，
        # 那是另一个实验，不该由一个笔误触发。
        try:
            _lam = float(vol_penalty)
        except (TypeError, ValueError):
            _lam = 0.0
        if isinstance(vol_penalty, bool) or not math.isfinite(_lam) or _lam <= 0:
            _lam = 0.0
        vols: dict[str, float] = {}
        for code, _score, _result in scores:
            vol = qbot_strategies.trailing_volatility(code, date_str, 20)
            if (isinstance(vol, bool) or not isinstance(vol, (int, float))
                    or not math.isfinite(float(vol))):
                vols[code] = float("inf")
            else:
                vols[code] = float(vol)
        order = sorted(vols, key=lambda c: (vols[c], c))
        denom = max(len(order) - 1, 1)
        pct = {code: (idx / denom) for idx, code in enumerate(order)}
        return sorted(
            scores,
            key=lambda x: (-(x[1] - _lam * pct.get(x[0], 1.0)), x[0]),
        )
    # "score"（默认）：与改动前逐字节一致
    return sorted(scores, key=lambda x: (-x[1], x[0]))


class BacktestEngine:
    def __init__(self, config: dict):
        self.cfg = config
        self.initial_cash: float = config.get("initial_cash", 1_000_000)
        self.cash: float = self.initial_cash
        self.positions: dict[str, dict] = {}
        self.nav_curve: list[dict] = []
        self.orders: list[dict] = []
        # 归一化后按首次出现顺序去重：同一标的的两种写法（600000 / 600000.SH）
        # 会在每天的选股循环里把同一 (代码, 交易日) 算两遍 —— 多花一次 7 因子计算，
        # 还可能把同一个代码重复塞进 pending_buys 白占 top_n 名额。
        self.universe: list[str] = []
        _seen: set[str] = set()
        for c in config.get("universe", []):
            symbol = str(c).split(".")[0].zfill(6)
            if symbol not in _seen:
                _seen.add(symbol)
                self.universe.append(symbol)
        self.start_date: str = config["start_date"]
        self.end_date: str = config["end_date"]

        risk_cfg = get_config().get("risk", {})
        risk_overrides = config.get("risk_overrides") or {}
        if not isinstance(risk_overrides, dict):
            # 配置笔误不该让整轮回测崩掉（以前会在 .get 处抛 AttributeError）。
            logger.warning("risk_overrides 应为对象，收到 %r ——按空处理", type(risk_overrides).__name__)
            risk_overrides = {}
        # 放错层级的键必须喊出来。2026-11-05 一整轮 16 格对照全格 error：`codes`
        # 写成了 `universe`（引擎只读 universe），`max_etf_picks` 写进了
        # `risk_overrides` —— 后者不报错、只是**静默失效**（引擎只从顶层读）。
        # 静默失效比报错更贵：实验照跑，读数看起来正常，结论却是「这个参数没用」。
        _unknown_risk = sorted(
            str(k) for k in risk_overrides
            if k not in _KNOWN_RISK_OVERRIDES
        )
        if _unknown_risk:
            logger.warning(
                "risk_overrides 含未识别键 %s，引擎会忽略它们"
                "（max_etf_picks / selection_* / prefetch_write 属于顶层配置）",
                _unknown_risk,
            )
        self.max_position_pct: float = risk_overrides.get("max_position_pct", risk_cfg.get("max_position_pct", 0.2))
        self.max_stocks: int = risk_overrides.get("max_stocks", risk_cfg.get("max_stocks", 5))
        self.stop_loss_pct: float = risk_overrides.get("stop_loss_pct", risk_cfg.get("stop_loss_pct", 0.08))
        self.take_profit_pct: float = risk_overrides.get("take_profit_pct", risk_cfg.get("take_profit_pct", 0.2))
        # 盘中止损/止盈成交模型（默认关闭）。生产口径：`scheduler._check_intraday_stops`
        # 由 `intraday_sync_am` / `intraday_sync_pm` 每 5 分钟触发一次（见
        # job_defs.py），用**当前价**判止损/止盈，触发即由 PaperEngine 按市价卖出 ——
        # 也就是盘中成交。旧回测只在收盘用 close 判、次日开盘成交：跳空时按开盘价
        # 成交，实测四窗口止损成交普遍落在 −9.4%~−12.0%，比 8% 的止损线差 2~4pp，
        # 相对生产系统性偏悲观。
        # 默认关闭：旧基线的 orders / nav_curve / metrics 必须能逐位复现 —— 不取
        # high/low、不加任何 metrics 键、不改变任何成交价。打开后只多一条「盘中
        # 先于收盘」的成交路径，原收盘链（止损/止盈/到期换仓/浮亏到期）保持不动。
        # 读取路径：只认 risk_overrides 的**顶层同名键**（与 stop_loss_pct 同一个
        # 读取处），不新造嵌套层级、也不从 config 顶层兜底 —— 同一个开关两处
        # 来源时，排障阶段看不出到底哪一处生效。写错层级会命中下面的
        # 「未识别键」告警，不会静默失效。
        self.intraday_stops: bool = bool(risk_overrides.get("intraday_stops", False))
        # 买入线（默认 0.6 = 生产 `signal_history.BUY_MIN`）。只影响回测判据：
        # 生产买入闸门在 screener 里，改这里不会改线上行为，所以它是纯实验通道。
        # 非法值（bool / 非数值 / 不在 (0,1] 内）一律回落默认并 warning ——
        # 静默接受 0 会把整段回测变成「永不买入」，读数看起来像策略不想买。
        self.buy_score_threshold: float = _parse_buy_threshold(
            risk_overrides.get("buy_score_threshold"))
        # 防御档宽基/策略 ETF 的单独买入线（默认 None = 关闭）：生产在防御档
        # 只放行 etf_broad/etf_strategy，但 0.60 的买入线对它们同样生效，而宽基
        # ETF 的技术分均值只有 0.43 → 防御档实际一笔都买不到。开启后这批候选
        # 的买入线降到本值，其余候选仍用 buy_score_threshold。合法范围 (0, 1]
        # （1.0 = 防御档 ETF 不再受线约束）；非法值 warning 后按关闭处理，
        # 与 trailing_* 同一套 parser，只是上界闭区间。
        self.defense_etf_min_score: float | None = _parse_fraction(
            risk_overrides.get("defense_etf_min_score"),
            "defense_etf_min_score", allow_one=True)
        # 读数：allowed = 被放宽线放行的候选次数（按 (代码, 日期) 去重），
        # fills = 这些候选**真正成交**的买入笔数（在 _execute_buy 成功路径里数）。
        # 只在开关开启时进 metrics；同一实例复跑时在 run() 开头归零，
        # `_defense_etf_seen` 也必须清空，否则第二轮同一 (代码, 日期) 会漏计。
        self.defense_etf_allowed: int = 0
        self.defense_etf_fills: int = 0
        self._defense_etf_seen: set[tuple[str, str]] = set()
        # 盘中成交计数（只在开关打开时进 metrics）：exit_fills = 盘中成交的卖出
        # 笔数；gap_fills = 开盘就越过止损/止盈线、按 open 成交的笔数；
        # tp_fills = 盘中止盈成交笔数（含跳空高开）。
        self.intraday_exit_fills: int = 0
        self.intraday_gap_fills: int = 0
        self.intraday_tp_fills: int = 0
        self.top_n: int = config.get("top_n", 3)
        # 候选留痕（默认关闭）：开启后每天收盘选股循环额外记一条
        # {date, held, slots_free, passed, top_score, buyable, reason,
        #  top_unbuyable_score}，用来区分「满仓整天跳过选股」「当天没有候选
        # 过线」「过了线但被额度/档位（top_n、max_stocks、空余仓位、ETF 配额）
        # 卡住」—— 四态判定见 `_candidate_reason`。
        # 关闭时 _build_result 不产出 metrics["candidate_days"] /
        # ["candidate_reasons"]，既有输出不变。
        self.record_candidates: bool = bool(config.get("record_candidates", False))
        # 评分排序对照组（默认关闭）：买入线判定仍用真实 score（该不该有候选
        # 不变），只换「过线候选内部的排序」。五种模式互斥：
        #   score   = (-score, code) 降序，与改动前逐字节一致，默认；
        #   reverse = (score, code) 升序，过线候选里挑分数最低的（反向对照）；
        #   random  = (seed, 日期, code) 派生随机键降序，必须给合法 seed；
        #   rel20   = (-20日动量, code) 升序，横截面动量最高的先买；
        #   lowvol  = (20日波动率, code) 升序，低波动先买（不年化，只做排序键）。
        # 随机不再是「给 seed 就开」：rank 缺失/非法一律 score，单独给 seed
        # 不生效（seed 仍会被解析，但只有 rank="random" 才采用）。这样正/反向
        # 对照的开关只有一个，不会出现「设了种子却忘了改 rank」的错实验。
        # 解析口径：非法/缺失 rank 不抛错（回测是长任务，一个配置笔误不该让
        # 整轮结果变成 error），但 requested 原样回显，笔误在 metrics 里可见。
        #
        # seed 解析口径不变：缺失 / None / 非整数 / 负数 = 关闭，不抛错。
        # 0 是合法种子，必须与关闭区分。只认真正的 int：浮点（含 1.5 和 7.0）
        # 一律不算 —— int(1.5) 会悄悄截成 1，宁可关掉也不要跑一个「看起来设了
        # 种子」的错实验；bool 是 int 的子类，但 True 不是种子，同样按关闭处理。
        # prefetch_write=False → 只读预取：缺的 K 线不联网补齐、不写库。
        # 为什么需要：prefetch 在库覆盖不足时会真的写 daily_bars，于是「同一份参数
        # 跑两遍」可能读的是两份数据（2026-11-05 13:05 的 16 格对照里每跑一格就把
        # 1.6 万条日线重写一遍）。做参数对照时必须关掉写入。只认布尔 False：
        # 缺键或其他值一律按 True，保持既有部署行为不变。
        self.prefetch_write: bool = config.get("prefetch_write", True) is not False
        # 大盘闸门（默认关闭）：生产买入链路本来就有两道 ——
        # `risk._check_market_regime`（防御档 allow_buy=False，只放行宽基/策略型
        # ETF 且半仓）与 `risk.market_position_scale`（中性 0.5、未知也 0.5），
        # 回测里却一处都没有：每天照样按 0.60 线满仓买入，于是 ytd 窗口 −24.85%、
        # 19 笔里 13 笔止损 —— 生产在防御档根本不会开新仓。打开这个开关后，
        # 决策日（D，不是成交日 D+1）的档位会作用在当天已选出的 picks 上：
        # 防御档拦个股/行业 ETF，中性档把仓位打五折；评分、0.60 买入线与排序
        # 一律不动。默认关闭时 orders/nav_curve/metrics 与改动前逐字节一致，
        # 连一次 regime_as_of 都不会调用（不做「反正算一下」式的预热）。
        self.market_regime: bool = bool(config.get("market_regime", False))
        # 闸门里的「仓位打折」是否跟随档位（`regime_position_scale`，默认 True）。
        # 生产对应 `config.yaml` 的同名键：关掉后 `risk.market_position_scale()`
        # 恒返回 1.0，防御档仍然 allow_buy=False（拦截照旧），只是不再把每笔
        # 仓位减半。回测要同构：关掉时闸门照样拦候选，但系数一律 1.0 ——
        # 这样才能把「拦不拦」和「打不打折」两条通道分开定价。
        self.regime_position_scale: bool = bool(
            config.get("regime_position_scale", True))
        # 闸门回填（默认关闭，顶层键 `gate_backfill`，与 market_regime /
        # regime_position_scale 同级）：防御档把 top_n 里的候选拦掉后，是否从
        # 当日全序里按名次往下补「闸门允许 + 配额允许 + 一手买得起」的标的。
        # 背景：生产过去 24 天里 17 天防御档，闸门只放行宽基/策略 ETF，前 3 名
        # 被拦后**不回填** → 连续 8 个防御日 kept=0；而同期每天其实有 39–41 只
        # 「允许且一手买得起」的 ETF，只是排不进 top-3。默认关闭时整段不执行，
        # orders/nav_curve/metrics 与改动前逐字节一致（连 _defense_etf_allowed
        # 都不会被回填通道多调一次）。
        self.gate_backfill: bool = bool(config.get("gate_backfill", False))
        # 决策日 → 档位结果的本地缓存：一个交易日只问一次 regime_as_of，不能
        # 277 只标的各问一次（那会按日重复读指数 K 线）。None = 那天取档失败，
        # 也要缓存，否则同一天多只候选会反复重试同一个坏实现。
        self._regime_cache: dict[str, dict | None] = {}
        # 档位天数（只算实际问过 regime_as_of 的决策日，按日期去重）、被闸门
        # 拦下的候选数、真正按 <1.0 系数成交的买入数、闸门失败次数。
        self.regime_days: dict[str, int] = {name: 0 for name in _REGIME_BUCKETS}
        self.blocked_buys: int = 0
        self.scaled_buys: int = 0
        self.regime_errors: int = 0
        # 闸门回填的读数（默认关闭时恒 0、不进 metrics；同一实例复跑由 run()
        # 归零）。requested = 闸门后还差的名额数，added = 真正补上的只数，
        # 其余按「配额满 / 买不起」分账，三者之差就是被闸门本身拦掉的候选。
        self.gate_backfill_added: int = 0
        self.gate_backfill_skipped_quota: int = 0
        self.gate_backfill_skipped_unaffordable: int = 0
        self.gate_backfill_requested: int = 0

        _raw_seed = config.get("selection_random_seed")
        _seed: int | None = None
        if (isinstance(_raw_seed, int)
                and not isinstance(_raw_seed, bool)
                and _raw_seed >= 0):
            _seed = _raw_seed
        # rank 只认 `_SELECTION_RANKS` 里的六个字面量；requested 是给人看的（去首尾空白，不转小写），
        # 缺失/空串视同没配，与生效值一致。非字符串（123/True/None）也回显，
        # 事后能分清「配错了」和「根本没配」。
        _raw_rank = config.get("selection_rank")
        _rank_text = _raw_rank.strip() if isinstance(_raw_rank, str) else _raw_rank
        if _rank_text in _SELECTION_RANKS:
            self.selection_rank: str = _rank_text
            self.selection_rank_requested: str = _rank_text
        else:
            self.selection_rank = "score"
            self.selection_rank_requested = (
                str(_rank_text) if _rank_text not in (None, "") else "score")
        # rank="random" 却没有合法 seed：落回 score，并把 requested 记成
        # "random"。不按默认种子跑——那样所有这类配置会跑出同一条「随机」
        # 曲线，看起来像做成了对照，实际只是换了个固定排序。
        if self.selection_rank == "random" and _seed is None:
            self.selection_rank = "score"
            self.selection_rank_requested = "random"
        # 种子只在 random 模式生效；score/reverse 下回显 None（语义不变：
        # None = 本轮没有随机成分，而不是「随机但种子丢了」）。
        self.selection_random_seed: int | None = (
            _seed if self.selection_rank == "random" else None)
        # 选股粗筛（默认关闭）：先用综合分 (-score, code) 取前 K 个，再在 K 个
        # 里按 selection_rank 细排 —— 用来验证「在好票里挑低波动的」是否比
        # 「直接按波动率排全池」更好。两个口径都只决定先后，谁过线仍由买入线
        # 决定。解析口径：只有正整数才生效；缺省 / None / 0 / 负数一律 =
        # 不过滤（0 与负数就是显式关掉，不警告）；整值浮点（2.0）按 2 处理
        # （与 max_etf_picks 一致：值本身是整数，不存在 int(1.5) 那种悄悄截断）；
        # 其它脏值（"10" / True / 1.5 / NaN / inf / 其它类型）也只 warning 一次、
        # 按不过滤处理，不抛错 —— 回测是长任务，一个配置笔误不该让整轮变 error。
        _raw_top = config.get("selection_prefilter_top")
        _top: int | None = None
        if _raw_top is None:
            pass
        elif isinstance(_raw_top, int) and not isinstance(_raw_top, bool):
            _top = _raw_top if _raw_top > 0 else None
        elif isinstance(_raw_top, float):
            if (math.isfinite(_raw_top) and _raw_top.is_integer()
                    and _raw_top > 0):
                _top = int(_raw_top)
            else:
                logger.warning(
                    "selection_prefilter_top 只接受正整数（收到 %r），按不过滤处理",
                    _raw_top)
        else:
            logger.warning(
                "selection_prefilter_top 只接受正整数（收到 %r），按不过滤处理",
                _raw_top)
        self.selection_prefilter_top: int | None = _top
        # 混合排序系数（只被 selection_rank="volblend" 读到）：键 =
        # -(score - λ × 当日波动分位)。λ=0 等价于 score，越大越接近 lowvol。
        # 读取路径：risk_overrides 顶层优先（实验通道，走 --risk-override），
        # 其次顶层配置，缺省 0.1。
        # 解析口径：接受 (0, 1] 的实数；缺省 = 0.1；bool / 非数 / NaN / inf /
        # <=0 / >1 一律 warning 一次后按 0.1 —— 不做隐式放大，「故意关掉混合」
        # 请直接用 selection_rank="score"。
        _raw_lam = risk_overrides.get(
            "selection_vol_penalty", config.get("selection_vol_penalty", 0.1))
        self.selection_vol_penalty: float = 0.1
        if (not isinstance(_raw_lam, bool)
                and isinstance(_raw_lam, (int, float))
                and math.isfinite(float(_raw_lam))
                and 0 < float(_raw_lam) <= 1.0):
            self.selection_vol_penalty = float(_raw_lam)
        elif _raw_lam != 0.1:
            logger.warning(
                "selection_vol_penalty 只接受 (0, 1]（收到 %r），按 0.1 处理",
                _raw_lam)
        # 同类资产配额（默认不限）：每个交易日买入后，持仓里的 ETF 只数不得超过
        # max_etf_picks。背景：2026 年 mixed 池 23 笔交易里 18 笔是 ETF，五个仓位
        # 可以全押在相关性极高的宽基 ETF 上 —— 同一快照「只做个股」+0.94%、
        # mixed −26.34%，需要这个显式开关单独验证「仓位集中在 ETF」这个假设。
        # 解析口径：只有正整数才生效；缺省 / None / 0 / 负数 / bool / 非数字串 /
        # NaN / inf / 其它类型一律 = 不限，不抛错（回测是长任务，一个配置笔误
        # 不该让整轮结果变成 error；原始请求由 requested 回显）。整值浮点（2.0）
        # 按 2 处理：值本身是整数，不存在 int(1.5) 那种悄悄截断；2.5 按脏值关掉，
        # 不四舍五入。默认（不限）时下面选股走与改动前完全相同的切片路径。
        _raw_cap = config.get("max_etf_picks")
        _cap: int | None = None
        if isinstance(_raw_cap, int) and not isinstance(_raw_cap, bool):
            _cap = _raw_cap if _raw_cap > 0 else None
        elif isinstance(_raw_cap, float):
            if math.isfinite(_raw_cap) and _raw_cap.is_integer() and _raw_cap > 0:
                _cap = int(_raw_cap)
        elif isinstance(_raw_cap, str):
            try:
                _parsed_cap = int(_raw_cap.strip())
            except ValueError:
                _parsed_cap = 0
            _cap = _parsed_cap if _parsed_cap > 0 else None
        self.max_etf_picks: int | None = _cap
        # 原始请求（给人看的）：缺失/None/空串 = None，字符串去首尾空白，其它
        # 类型用 str() 回显 —— "True"/"nan"/"inf"/"2.5" 一眼就能看出配错了，
        # 与 selection_rank_requested 同一个思路。
        if _raw_cap is None:
            self.max_etf_picks_requested: str | None = None
        else:
            _cap_text = (_raw_cap.strip() if isinstance(_raw_cap, str)
                         else str(_raw_cap))
            self.max_etf_picks_requested = _cap_text or None
        # 行业 ETF 集中度上限（默认 None = 不限）：持仓里 `_classify_etf` 判为
        # etf_sector（行业/主题）的只数不得超过 max_sector_etf，0 = 一只都不许。
        # 背景（第 26 轮）：四窗口里「同时持有 ≥2 只行业 ETF」的天数占比
        # y1a 86.7% / y2 28.6% / y3 94.7% / ytd 93.3%，而行业 ETF 的实现盈亏
        # y3 −4249.9（12 笔、中位 −8.35%）、ytd −21409.8（14 笔、中位 −9.35%、
        # 1 胜）—— 组合名义上分散在 3 只票，实际是 2~3 个相关性极高的行业押注。
        # 解析口径：非负整数（含 0）生效；缺省/None/负数/bool/非数字/NaN/inf
        # 一律 = 不限，不抛错（回测是长任务，配置笔误不该让整轮变 error）；
        # 原始请求由 requested 回显。默认不限时选股走与改动前完全相同的切片路径，
        # orders/nav_curve/metrics 逐字节不变。
        _raw_sector = risk_overrides.get("max_sector_etf")
        _sector_cap: int | None = None
        if isinstance(_raw_sector, int) and not isinstance(_raw_sector, bool):
            _sector_cap = _raw_sector if _raw_sector >= 0 else None
        elif isinstance(_raw_sector, float):
            if math.isfinite(_raw_sector) and _raw_sector.is_integer() \
                    and _raw_sector >= 0:
                _sector_cap = int(_raw_sector)
        elif isinstance(_raw_sector, str):
            try:
                _parsed_sector = int(_raw_sector.strip())
            except ValueError:
                _parsed_sector = -1
            _sector_cap = _parsed_sector if _parsed_sector >= 0 else None
        self.max_sector_etf: int | None = _sector_cap
        if _raw_sector is None:
            self.max_sector_etf_requested: str | None = None
        else:
            _sector_text = (_raw_sector.strip() if isinstance(_raw_sector, str)
                            else str(_raw_sector))
            self.max_sector_etf_requested = _sector_text or None
        # 被行业配额跳过的候选数（只在开关生效时进 metrics）：它回答「这个上限
        # 到底有没有咬到东西」，只数被跳过的 ticks，不代表少买了几只。
        self.sector_etf_skips: int = 0
        # 买入时「20% 的钱连一手都买不起」与「现金不够一手」被跳过的次数。
        # 之前这两条 return 是完全静默的：候选被记成 buyable、仓位却没建起来，
        # 台账上看不出任何异常。真实账户里这条非常要紧 —— 总资产 5,582 元、
        # 单标上限 20% = 1,116 元，股价超过 11.16 元的票一手就要 1,116 元以上，
        # 一手都买不了（2026-11-09 在 5600 本金的 walk-forward 里实测到）。
        self.lot_size_skips: int = 0
        self.cash_skips: int = 0
        # 移动止损（默认关闭）：盈利达到 `trailing_stop_pct` 之后，止损线改成
        # 「从持仓期最高价回撤 `trailing_give_back_pct`」，并**停用固定止盈** ——
        # 让赢家跑正是这个开关的目的，留着 +20% 止盈等于没开。
        # 两个键必须同时合法才生效；只给一个时 warning 并按关闭处理，
        # 不猜「另一个用默认值」（半套配置会跑出一个说不清是哪套规则的曲线）。
        _trail_arm = _parse_fraction(
            risk_overrides.get("trailing_stop_pct"), "trailing_stop_pct")
        _trail_give = _parse_fraction(
            risk_overrides.get("trailing_give_back_pct"), "trailing_give_back_pct")
        if (_trail_arm is None) != (_trail_give is None):
            logger.warning(
                "移动止损需要 trailing_stop_pct 与 trailing_give_back_pct 同时给出，"
                "当前只设了一个，按关闭处理")
            _trail_arm = _trail_give = None
        self.trailing_stop_pct: float | None = _trail_arm
        self.trailing_give_back_pct: float | None = _trail_give
        # 移动止损成交笔数（只在开启时进 metrics）。
        self.trailing_exits: int = 0
        # 按大盘档位暂停离场（默认关闭）：配置的档位里不判止损/止盈/移动止损。
        # 解析失败或给了空集合 = 关闭，此时 orders/nav_curve/metrics 与改动前
        # 逐字节一致（新增路径只是一个布尔判断）。档位取不到（regime_errors）
        # 时不暂停 —— 宁可照常执行风控，也不能因为指数数据缺失让仓位裸奔。
        self.hold_mode_regimes: frozenset = _parse_regime_set(
            risk_overrides.get("hold_mode_regimes"), "hold_mode_regimes")
        # 暂停离场的交易日数（只在开启时进 metrics）。
        self.hold_mode_days: int = 0
        # 已经数过的交易日（避免同一天被多只持仓重复计数）。
        self._hold_mode_seen: set[str] = set()
        # 跳过「一手都买不起」的候选（默认关闭）。解析口径：只认真正的布尔值
        # 和 "true"/"false" 字符串，别的写法一律关闭 + warning —— 这个开关会
        # 改变选股结果，猜错方向的代价比多打一行日志大得多。
        _skip_raw = risk_overrides.get("skip_unaffordable")
        if isinstance(_skip_raw, bool):
            self.skip_unaffordable: bool = _skip_raw
        elif isinstance(_skip_raw, str) and _skip_raw.strip().lower() in ("true", "false"):
            self.skip_unaffordable = _skip_raw.strip().lower() == "true"
        elif _skip_raw is None:
            self.skip_unaffordable = False
        else:
            logger.warning("skip_unaffordable 只接受布尔值（%r），按关闭处理", _skip_raw)
            self.skip_unaffordable = False
        # 因为买不起一手被跳过的候选数（只在开启时进 metrics）。
        self.unaffordable_skips: int = 0
        # 每个 code 的行业 ETF 判定缓存：分类走 screener._classify_etf（惰性
        # import + 异常兜底），一天几十只候选 × 几百个交易日，重复分类没必要。
        self._sector_etf_cache: dict[str, bool] = {}
        # 到期换仓（默认关闭）：持仓自然日 >= max_hold_days 时，当日收盘排队、
        # 次日开盘卖出，把 max_stocks 名额让给新信号。背景：只有止损/止盈/
        # 结束平仓三条卖出路径时，同一批标的 15 笔闭环里持有天数中位 57 天、
        # 最长 358 天，243 个交易日里 236 天满仓 —— 没有时间维度就没有换手。
        # 0 或非法值（负数/非数字/None/非 dict）= 关闭；关闭时 orders/nav_curve/
        # metrics 与改动前逐字节一致（下面只多一次 `self.max_hold_days > 0` 判断）。
        self.rotation: dict = config.get("rotation") or {}
        try:
            _max_hold_days = int(self.rotation.get("max_hold_days", 0) or 0)
        except (TypeError, ValueError, OverflowError, AttributeError):
            # "abc" / nan / inf / rotation 不是 dict 都按关闭处理，不抛错：
            # 回测是长任务，一个配置笔误不该让整轮结果变成 error。
            _max_hold_days = 0
        self.max_hold_days: int = _max_hold_days if _max_hold_days > 0 else 0
        # 条件式时间止损（默认关闭）：只砍「还在浮亏」的老仓，浮盈的可以一直拿。
        # 背景：max_hold_days 是无条件的时间上限，全池实测 3 年收益从 +42.50%
        # 掉到 +15.54% —— 被砍掉的 ≥90 天的 13 笔贡献了 81% 的盈利。时间到了
        # 但还在赚钱的仓位不该被「到期」两个字赶走，只有浮亏才说明这钱压错了。
        # 解析口径与 max_hold_days 完全逐字一致：0/负数/非数字/None/nan/inf/
        # rotation 不是 dict 一律按关闭，不抛错。关闭时 orders/nav_curve/metrics
        # 与改动前逐字节一致（新增路径只有一个布尔判断）。
        try:
            _stop_losers_after_days = int(
                self.rotation.get("stop_losers_after_days", 0) or 0)
        except (TypeError, ValueError, OverflowError, AttributeError):
            _stop_losers_after_days = 0
        self.stop_losers_after_days: int = (
            _stop_losers_after_days if _stop_losers_after_days > 0 else 0)
        # 替换最弱持仓（默认关闭）：满仓且队列里没有待卖单的日子，每
        # replace_check_days 个交易日评一次全池；最高分候选（且过买入线）与
        # 最弱持仓的**当日重评分**相差 >= replace_weakest_gap 时，收盘排队、
        # 次日开盘卖出最弱的那只。只卖不买：空出的名额由当晚正常选股补，
        # 避免同一个开盘价上先卖后买、拿还没到账的卖出资金成交。
        # 背景：y2 的 243 个交易日里 237 天满仓、只有 9 笔成交 —— 没有换仓
        # 窗口时「选股质量」根本没机会表达，这个开关用来单独验证「池里是否
        # 一直有更强的票」。解析口径同 max_hold_days：0/负数/NaN/inf/bool/
        # 非数字一律关闭，不抛错；关闭时不产出 metrics["replace_weakest"]，
        # 既有输出逐字节不变。
        try:
            _raw_gap = self.rotation.get("replace_weakest_gap", 0)
        except AttributeError:
            # rotation 不是 dict（"abc"/列表/数字）：与其它 rotation 开关一致，
            # 一律按关闭处理，不抛错。
            _raw_gap = 0
        if isinstance(_raw_gap, bool) or _raw_gap is None:
            _raw_gap = 0
        try:
            _replace_gap = float(_raw_gap or 0)
        except (TypeError, ValueError, OverflowError):
            _replace_gap = 0.0
        if not math.isfinite(_replace_gap) or _replace_gap <= 0:
            _replace_gap = 0.0
        self.replace_weakest_gap: float = _replace_gap
        try:
            _check_days = int(self.rotation.get("replace_check_days", 5) or 5)
        except (TypeError, ValueError, OverflowError, AttributeError):
            _check_days = 5
        self.replace_check_days: int = _check_days if _check_days > 0 else 5
        # 交易日计数（不是自然日）：每 N 个交易日检查一次，跨周末不跳拍。
        self._replace_tick: int = 0
        self.replace_weakest_sells: int = 0
        # ATR 模式（与实盘 RiskEngine 语义一致）：
        #   止损: 入场时锁定止损线 = 成本 - N × 入场日ATR；仓位: 每笔风险 = 总资产 × atr_risk_pct
        self.stop_loss_mode: str = risk_overrides.get("stop_loss_mode", "pct")
        self.atr_stop_multiplier: float = float(risk_overrides.get("atr_stop_multiplier", 2.0))
        self.position_mode: str = risk_overrides.get("position_mode", "pct")
        self.atr_risk_pct: float = float(risk_overrides.get("atr_risk_pct", 0.01))
        # 常量仓位系数（默认 1.0 = 不启用）：把每笔买入的仓位再乘一个固定系数，
        # 用来做「半仓 vs 满仓」的对照。它是一个**常数**，与大盘档位的动态
        # position_scale 相乘（叠加而不是覆盖）：两者都在选股出口乘一次，
        # `_execute_buy` 绝不再乘第二遍 —— 否则会被打两次折。
        # 解析复用 `_parse_fraction`：(0, 1) 内的数值/数值字符串生效，
        # None/bool/非数值/<=0/NaN 一律回落 1.0（与「关闭」等价，parser 会 warning）。
        _raw_position_scale = _parse_fraction(
            risk_overrides.get("position_scale"), "position_scale")
        self.position_scale: float = (
            1.0 if _raw_position_scale is None else _raw_position_scale)
        # 目标仓位补位（默认关闭）：旧路径只看 0.6 买入线 —— 某天候选全在
        # 0.50~0.59 时 picks 为空、现金原地不动，止损/止盈清仓后仓位长期只有
        # 61~70%。打开后按「总资产 × target_invested」算目标仓位，差额用
        # **没过线但 >= floor** 的候选按同一 `_rank_candidates` 补进去。
        # 解析复用 `_parse_fraction`：(0, 1) 内的数值/数值字符串生效，
        # None/bool/非数值/<=0/>=1/NaN 一律 None = 关闭（parser 会 warning）。
        # 注意 1.0 也被 parser 判非法：「满仓」本来就不可能做到（手数取整 +
        # 手续费），按关闭处理比跑出半条通道更诚实。
        self.target_invested: float | None = _parse_fraction(
            risk_overrides.get("target_invested"), "target_invested")
        # 补位下限的宽度（默认 0.10）：floor = buy_score_threshold - topup_gap。
        # 它是从属参数，单给 topup_gap 不产生任何补位（主开关还是 None）。
        self.topup_gap: float = _parse_topup_gap(
            risk_overrides.get("topup_gap"))
        # 补位下限：低于这条线的候选即使开了补位也不买 —— 补位只填仓位，
        # 不负责把「明显没信号」的票买进来。
        self.topup_floor: float = max(
            0.0, self.buy_score_threshold - self.topup_gap)
        # 补位买入的只数（只在 target_invested 打开时进 metrics）：与
        # pending_buys 的增量对照读，差出来的部分就是被配额/买不起吃掉的。
        self.topup_buys: int = 0

        # 仓位口径（默认 equal_cash = 老行为）：inverse_vol 时每只标的的资金
        # 预算按 1/波动率 加权，高波动少给钱。它只改「每只给多少钱」，选谁、
        # 评分、买入线、排序、ETF 配额全都不动；默认 equal_cash 时整段不执行，
        # orders / nav_curve / metrics 与改动前逐字节一致。
        self.position_sizing: str = _parse_position_sizing(
            risk_overrides.get("position_sizing"))
        # 波动率窗口（默认 20 个交易日）：至少 2 个日收益才算得出一段离散度，
        # 非法值 warning 后回落 20（从属参数写错不该把主开关悄悄关掉）。
        self.vol_lookback_days: int = _parse_vol_lookback(
            risk_overrides.get("vol_lookback_days"))
        # 年化波动率目标（默认 0.25 = 25%）：raw = vol_target / vol，再夹到
        # [floor, cap]；归一化后当天平均权重仍严格是 1.0。
        self.vol_target: float = _parse_vol_weight(
            risk_overrides.get("vol_target"), "vol_target", _VOL_TARGET_DEFAULT)
        # 权重下界/上界（默认 0.5 / 1.5）：cap 必须 >= floor，否则 clamp 的
        # 上下界反转、权重变成一个说不清的口径。冲突时按「cap 先回落默认
        # 1.5」处理；若 floor 本身 > 1.5（默认 cap 也压不住），floor 再回落
        # 默认 0.5 —— 这样单个键写错只影响自己，不会顺手抹掉另一个合法值。
        _vol_floor = _parse_vol_weight(
            risk_overrides.get("vol_weight_floor"), "vol_weight_floor",
            _VOL_WEIGHT_FLOOR_DEFAULT)
        _vol_cap = _parse_vol_weight(
            risk_overrides.get("vol_weight_cap"), "vol_weight_cap",
            _VOL_WEIGHT_CAP_DEFAULT)
        if _vol_cap < _vol_floor:
            logger.warning(
                "vol_weight_cap (%r) 小于 vol_weight_floor (%r)，cap 回落默认 "
                "%.2f", risk_overrides.get("vol_weight_cap"),
                risk_overrides.get("vol_weight_floor"),
                _VOL_WEIGHT_CAP_DEFAULT)
            _vol_cap = _VOL_WEIGHT_CAP_DEFAULT
        if _vol_cap < _vol_floor:
            logger.warning(
                "vol_weight_floor (%r) 大于默认 cap %.2f，floor 也回落默认 "
                "%.2f", risk_overrides.get("vol_weight_floor"),
                _VOL_WEIGHT_CAP_DEFAULT, _VOL_WEIGHT_FLOOR_DEFAULT)
            _vol_floor = _VOL_WEIGHT_FLOOR_DEFAULT
        self.vol_weight_floor: float = _vol_floor
        self.vol_weight_cap: float = _vol_cap
        # 排队时权重 != 1.0 的买单数（只在 inverse_vol 下进 metrics）：回答
        # 「这一轮到底有多少只标的真的被加权」，全部同波动率时它保持 0。
        self.weighted_buys: int = 0

        # 入场波动过滤（默认 None = 关闭）：候选的年化已实现波动高于阈值就
        # **整只不买**（不是缩小金额）—— 45 段回测的 346 笔配对成交里，波动
        # 36.8% / 69.6% 两个桶的中位收益都是 −8.00%、止损率 50.7% / 56.5%，
        # 而 11%~25% 三个桶的中位是 +0.35%~+2.77%、止损率 16%~35%。过滤位置在
        # 过买入线之后、进 scores 之前：买入线/排序/名额/配额/止损止盈/闸门/回填
        # 一概不动，被跳过的候选只是从当天候选序列里消失（不重排、不拿下一名
        # 顶替）。取不到波动（None）一律放行 —— 缺数据不能当拒买理由（与
        # skip_unaffordable 那种硬约束相反）。换仓通道刻意不接这个开关，不对称
        # 的理由写在不对称处（见 `_parse_entry_vol`）。
        self.max_entry_vol: float | None = _parse_entry_vol(
            risk_overrides.get("max_entry_vol"))
        # 被入场波动过滤跳过的候选次数（只在开关打开时进 metrics）：按
        # 「候选 × 日」计，不是按最终成交计 —— 同一只票连续多天高波动会被数
        # 多次；被跳过也不代表省下一笔成交（它本来也可能买不起/没名额）。
        self.entry_vol_skips: int = 0

        # T 日收盘决策 → T+1 开盘执行（消除前视偏差）
        # position_scale = 决策日大盘档位给的仓位系数（默认 1.0）。它必须跟着
        # 队列一起走：D 日定档、D+1 开盘只负责成交，不能到执行日再问一次档位。
        self.pending_buys: list[dict] = []    # {code, score, eval_result, position_scale[, risk_weight]}
        self.pending_sells: list[dict] = []   # {code, reason}
        # 因 K 线不足（evaluate_symbol 返回 evaluable=False）被跳过、没进排名的
        # 标的次数，逐日累加。以前这类标的拿占位分 0.5 照样参与排名，回测里
        # 看起来「正常选股」，实际买的是没有数据支撑的票 —— 必须让它可见。
        self.skipped_no_data: int = 0
        # 数据版本快照的缓存：一次回测只查一次库（见 _data_snapshot）。
        self._data_snapshot_cache: dict | None = None
        # 因「缓存帧没覆盖到成交日、取不到开盘/收盘价」而被跳过的委托笔数。
        # `_get_cached_price` 现在拒绝用「帧末日价」冒充未来某天（2026-11-04），
        # 于是 T+1 成交偶尔会真的取不到价；跳过是对的（宁可不动，不能拿错价成交），
        # 但必须可见，否则 trades 少了几笔看起来像策略自己不想买。
        self.skipped_no_price: int = 0
        # 预取统计（run() 里填）：空字典表示「没跑过预取」，此时结果里不加键，
        # 既有测试对 metrics 键集做过精确断言。
        self.prefetch_stats: dict = {}
        # 逐日候选快照，只在 record_candidates 开启时累积（默认空列表，
        # 不影响任何既有字段）。结构见 _simulate_day 第 4 段末尾。
        self.candidate_days: list[dict] = []

        match_cfg = get_config().get("matching", {})
        self.commission_rate: float = match_cfg.get("commission_rate", 0.0003)
        self.commission_min: float = match_cfg.get("commission_min", 5.0)
        self.stamp_duty_rate: float = match_cfg.get("stamp_duty_rate", 0.001)
        self.lot_size: int = match_cfg.get("lot_size", 100)

        # 过路费自证（顶层配置键 `track_costs`，默认关闭）：开启后在 metrics 里
        # 多一个 `costs` 键，累计本轮真正花出去的佣金/印花税。关闭时 orders /
        # nav_curve / metrics 逐字节不变 —— 已有大量测试对精确键表断言。
        # 累加的是**订单里记的数**（都先 round 到分），这样
        # `metrics["costs"]["commission"] == sum(o["commission"] for o in orders)`
        # 严格成立，事后对账不会出现「差一分钱」的争论。
        self.track_costs: bool = bool(config.get("track_costs", False))
        self.cost_commission: float = 0.0
        self.cost_stamp_duty: float = 0.0

        self.strategies: list[str] = config.get("strategies") or [
            "布林线均值回归", "均线/EMA", "KDJ+MACD", "RSI/StochRSI",
            "ARBR情绪", "Aroon趋势", "RSRS择时",
        ]
        # 自定义因子权重 {因子名: 权重}，为空时用 evaluate_symbol 默认权重
        self.factor_weights: dict[str, float] | None = config.get("factor_weights") or None
        # 单次运行的评分权重覆盖（消融实验用）：非 None 时逐次传给 evaluate_symbol，
        # 缺项按内置权重补齐（语义见 `qbot_strategies._resolve_weights`）。与
        # `factor_weights` 的区别：后者是引擎在拿到 signals 后重算，前者直接进
        # 评分函数，因此能影响 `score` 本身（缓存/指标/换仓都读它）。两者同时给时
        # 以本键为准（消融必须能覆盖全局口径）。
        raw_score_weights = config.get("score_weights")
        self.score_weights: dict[str, float] | None = None
        if isinstance(raw_score_weights, dict) and raw_score_weights:
            self.score_weights = dict(raw_score_weights)
        elif raw_score_weights:
            logger.warning("score_weights 必须是 {因子名: 权重} 字典，已忽略：%r",
                           raw_score_weights)

        # ── 跨进程评分缓存（默认关）───────────────────────────────
        # 关掉时这条路径逐字节不变：不建连接、不查库、metrics 不多键。
        # 打开后同一 (代码, 日期) 的 `signals` 在**同一命名空间**内复用；命名空间
        # 只含 bars 集合名与全局权重签名，**单次 score_weights 不进命名空间**
        # （见下）：signals 与权重无关，口径不同时读取端用 rescore 重算即可，
        # 这样一次冷跑之后任何权重变体都不用再算指标。
        self._weights_tag = (score_cache.DEFAULT_TAG if self.score_weights is None
                             else "w" + score_cache.weights_signature(self.score_weights))
        cache_namespace = str(config.get("score_cache_namespace") or "")
        self.score_cache = score_cache.ScoreCache(
            enabled=bool(config.get("score_cache", False)),
            namespace=cache_namespace,
        )

        self.task_id: str = ""
        self._progress: dict = {}

    def run(self, task_id: str) -> dict:
        self.task_id = task_id
        # 同一实例可能被连续跑多次（脚本里复用引擎）：成本累计必须每轮归零，
        # 否则第二轮的 metrics 会把上一轮的过路费也算进来。
        self.cost_commission = 0.0
        self.cost_stamp_duty = 0.0
        # 同理：加权成交计数也是「本轮」的读数，复跑同一实例时不能累加。
        self.weighted_buys = 0
        # 防御档 ETF 放宽线的读数同样按轮次重置：allowed 的去重集合必须一起
        # 清空，否则第二轮里同一 (代码, 日期) 会被当成「已经计过」而漏计。
        self.defense_etf_allowed = 0
        self.defense_etf_fills = 0
        self._defense_etf_seen.clear()
        # 闸门回填的读数同样按轮次归零：同一实例复跑时第二轮不能继承第一轮的
        # 计数（与 defense_etf_allowed / fills 同一个理由）。
        self.gate_backfill_added = 0
        self.gate_backfill_skipped_quota = 0
        self.gate_backfill_skipped_unaffordable = 0
        self.gate_backfill_requested = 0
        # 入场波动过滤的读数同样按轮次归零：同一实例复跑时第二轮不能继承
        # 第一轮的计数（与上面的计数器同一个理由）。
        self.entry_vol_skips = 0
        self._update_progress(0, "预取K线数据...")

        from backend.engine.qbot_strategies import prefetch_bars
        fetch_start = (datetime.strptime(self.start_date, "%Y-%m-%d") - timedelta(days=300)).strftime("%Y-%m-%d")
        # 预取一律拉到今天：避免把"截止回测结束日"的旧数据留在共享缓存里污染实盘路径
        #
        # 例外：只读 + 离线（实验口径）时拉到今天反而是错的 —— `_covers()` 会要求
        # 帧的末日 >= end_slack，而冻结快照的末日是快照那天，于是"末日比今天早几天"
        # 的标的全被判未覆盖、被 skip 掉。2026-11-13 实测：776 只池子里 382 只
        # 数据完好（2022-09-01..2026-11-05、1010 根）却被判 missing，
        # 离线口径因此只用了 394 只 —— 和在线口径（联网补齐 382 只）根本不是一个池子。
        # 离线 + 只读不会往共享缓存写任何东西，所以这里不存在"污染实盘"的风险。
        from backend.engine import qbot_strategies as _qs
        offline_readonly = _qs.bars_offline() and not self.prefetch_write
        fetch_end = (self.end_date if offline_readonly
                     else max(self.end_date, datetime.now().strftime("%Y-%m-%d")))
        # prefetch_write=False 已在 __init__ 里解析成 self.prefetch_write：
        # 做参数对照时必须关掉写入，否则实验本身在改实验数据。
        # 预取统计要留下来：某只票这次没取到 K 线，下游只会当「数据不足」跳过，
        # 候选数静默变少（2026-11-06 出现过一次 −61.60% 的坏格），事后必须能从
        # 结果里看出「这一格读的池子是不是缺了一块」。
        prefetch_stats = prefetch_bars(self.universe, fetch_start, fetch_end,
                                       write=self.prefetch_write,
                                       allow_late_start=True)
        self.prefetch_stats = prefetch_stats if isinstance(prefetch_stats, dict) else {}
        missing = int(self.prefetch_stats.get("missing_count") or 0)
        total = int(self.prefetch_stats.get("total") or 0)
        if total and missing:
            ratio = missing / total
            self._update_progress(10, f"K线预取完成（{missing}/{total} 只未覆盖）")
            if ratio >= 0.05:
                logger.warning("回测预取未覆盖 %d/%d 只（%.1f%%）：这些标的会被当数据不足跳过，"
                               "候选数可能明显偏少", missing, total, ratio * 100)
        else:
            self._update_progress(10, "K线预取完成，开始回测...")

        trading_days = self._get_trading_days()
        if not trading_days:
            return self._build_result("error", self._empty_days_reason())

        total = len(trading_days)
        for i, day in enumerate(trading_days):
            self._simulate_day(day)
            if (i + 1) % max(1, total // 20) == 0 or i == total - 1:
                pct = 10 + int(80 * (i + 1) / total)
                self._update_progress(pct, f"回测进度 {i+1}/{total} ({day})")

        self._update_progress(95, "计算回测指标...")
        # 回测结束必须把还拿着的仓位按最后一天收盘价平掉。否则这些盈亏只停在
        # nav_curve 的市值里，orders 全是「买入」：胜率/盈亏比算成 0，
        # ML 裁判也永远凑不齐「已平仓交易」样本（生产 12 篇回测全是 0 卖出）。
        self._close_all_positions(trading_days[-1])
        # 缓存要在这里落盘（而不是等进程退出）：metrics 里的写入条数得反映这一格
        # 真的写进去了多少，否则报告上永远显示 0。
        if self.score_cache.enabled:
            self.score_cache.flush()
        result = self._build_result("done")
        self._update_progress(100, "回测完成")
        return result

    def _evaluate_with_cache(self, code: str, date_str: str) -> dict:
        """选股/换仓的统一评分入口：先问跨进程缓存，未命中再算并回填。

        命中返回的是**副本**（`ScoreCache.get` 复制过）：调用方会往结果里补字段，
        共享同一份对象会把这天之后的所有命中都写脏。

        缓存里存的是 `signals` + 一条「这套分数由哪套权重算出」的标签。标签与本次
        运行一致 → 直接采信；不一致 → 用 `rescore_signals` 就地重算分数（指标不重算），
        这样消融实验共用同一份冷跑结果，既快也不会串味。

        `score_weights` 非 None 时原样传给 `evaluate_symbol`（单次权重覆盖）；
        为 None 时调用形状与历史完全一致（位置参数 + as_of_date），既有测试
        直接断言这个调用签名。
        """
        cached = self.score_cache.get(code, date_str) if self.score_cache.enabled else None
        if cached is not None:
            stored_tag = str(cached.pop(score_cache.WEIGHTS_KEY,
                                        score_cache.DEFAULT_TAG))
            if stored_tag == self._weights_tag:
                return cached
            rescored = self._rescore_cached(cached)
            if rescored is not None:
                return rescored
            # 没有 signals 就没法重算：当作未命中，照旧现算一份覆盖掉。
        if self.score_weights is not None:
            result = evaluate_symbol(code, as_of_date=date_str,
                                     weights=self.score_weights)
        else:
            result = evaluate_symbol(code, as_of_date=date_str)
        if self.score_cache.enabled:
            self.score_cache.put(code, date_str, result, tag=self._weights_tag)
        return result

    def _rescore_cached(self, cached: dict) -> dict | None:
        """用缓存里的 `signals` 按本次权重口径重算分数；无法重算返回 None。

        只换 `score`，其余字段（evaluable/coverage/signals）与缓存里逐字相同；
        取整口径与 `_evaluate_symbol_uncached` 的 `round(score, 3)` 一致。
        """
        signals = cached.get("signals")
        if not isinstance(signals, list) or not signals:
            return None
        try:
            from backend.engine.qbot_strategies import rescore_signals

            cached["score"] = round(rescore_signals(signals, self.score_weights), 3)
        except Exception as exc:  # noqa: BLE001 - 重算失败宁可现算一份
            logger.debug("缓存分数重算失败（%s），改为重新计算", exc)
            return None
        return cached

    def _simulate_day(self, date_str: str):
        from backend.engine.qbot_strategies import get_close_price, get_open_price

        # ── 1. 开盘：执行昨日收盘产生的决策（T+1 开盘价成交）──────
        _retry_sells: list[dict] = []
        for order in self.pending_sells:
            code = order["code"]
            if code not in self.positions:
                continue
            price = get_open_price(code, date_str)
            if price and price > 0:
                self._execute_sell(code, price, date_str, order["reason"])
                self.positions.pop(code, None)
            else:
                # 没有可信开盘价：这一笔不成交（继续持有），顺延到下一交易日重试，
                # 并记一笔可见的跳过 —— 静默丢弃止损单会让仓位莫名多挂几天。
                self.skipped_no_price += 1
                _retry_sells.append(order)
        self.pending_sells = _retry_sells

        for order in self.pending_buys:
            code = order["code"]
            if code in self.positions or len(self.positions) >= self.max_stocks:
                continue
            price = get_open_price(code, date_str)
            if price and price > 0:
                self._execute_buy(code, price, date_str, order["score"],
                                  eval_result=order.get("eval_result"),
                                  eval_date=order.get("eval_date"),
                                  # 决策日（D）算出的系数，原样带到成交；缺失按
                                  # 1.0（旧队列/手工构造的 order 不因新键失效）。
                                  position_scale=order.get("position_scale", 1.0),
                                  # 波动率权重同样按决策日算好再带过来；缺失按
                                  # 1.0，旧队列的成交口径不受影响。
                                  risk_weight=order.get("risk_weight", 1.0),
                                  # 防御档放宽线的成交标记：只有被放宽线放行的
                                  # 委托才带；旧队列没有这个键 → False，成交
                                  # 计数口径不变。
                                  defense_etf=bool(order.get("defense_etf")))
            else:
                # 买入错过开盘就作废：信号已经隔了一天，不该再追。
                self.skipped_no_price += 1
        self.pending_buys = []

        # ── 2. 收盘：更新市值 ────────────────────────────────────
        for code in list(self.positions.keys()):
            price = get_close_price(code, date_str)
            if price and price > 0:
                self.positions[code]["current_price"] = price

        # ── 3. 收盘判断止损/止盈/到期换仓/浮亏到期 → 明日开盘执行 ─
        # `list(...)`：盘中成交会在循环体里 pop 掉已结算的仓位，不能边迭代边改 dict。
        # 暂停离场（hold_mode_regimes）按日算一次：档位是市场级信号，同一天对所有
        # 持仓一致，放进循环里会按持仓数重复问同一段指数 K 线。
        hold_mode = self._is_hold_mode(date_str)
        for code, pos in list(self.positions.items()):
            price = pos.get("current_price", 0)
            cost = pos["cost_price"]
            if cost <= 0 or price <= 0:
                continue
            # 盘中成交模型（默认关闭）：当日 high/low 已经穿越止损/止盈线时，直接
            # 按盘中口径成交 —— 生产就是这样卖的，拖到次日开盘会把跳空损失算进
            # 回测。命中即 continue，不再 append pending_sells：同一只票同一天只能
            # 走一条卖出路径，否则次日开盘会重复下单、exit_reasons 重复计数。
            # 未命中（含 T+1 当日买入、取不到 high/low）照旧走下面整条收盘判定链。
            if self.intraday_stops:
                hit = self._intraday_exit(code, date_str, pos)
                if hit is not None:
                    fill_price, reason = hit
                    self._execute_sell(code, fill_price, date_str, reason)
                    self.positions.pop(code, None)
                    continue
            pnl_pct = (price - cost) / cost
            stop_line = pos.get("stop_line") or cost * (1 - self.stop_loss_pct)
            # 移动止损的峰值每根收盘更新一次（只在开启时写这个键；关闭时持仓
            # 字典里没有 high_price，orders/nav_curve 与改动前逐字节一致）。
            if self.trailing_stop_pct is not None:
                peak = pos.get("high_price") or cost
                if price > peak:
                    pos["high_price"] = price
            # 持有自然日（不是交易日）：跨周末/假期的持仓按日历天到期，
            # 与 order 上的 hold_days 同一口径。提到 elif 链之前算一次，下面
            # 两个时间分支（无条件到期 / 条件式浮亏到期）共用。`_hold_days`
            # 是纯函数（解析失败返回 0），关闭时这里只是白算一个整数，
            # 不产生任何 orders/nav_curve/metrics 差异。
            held_days = self._hold_days(pos["buy_date"], date_str)
            # 移动止损判定放在链外算一次：`_trailing_trigger` 要么一次都不跑
            # （关闭时），要么只跑一次；放进 elif 条件里会在命中时被调用两遍。
            trailing_give_back = self._trailing_trigger(pos, price)
            # 多选一的 elif 链保证「同一只票一天最多排一次卖出」：止损/止盈已经
            # 排上的仓位不会被到期换仓重复 append（否则次日开盘会卖出两次，
            # 第二次因仓位已 pop 而静默丢弃，metrics 的 exit_reasons 还会重复计数）。
            # 暂停离场：`hold_mode` 为真时跳过止损/移动止损/止盈三条价格路径。
            # 时间型卖出（到期换仓、浮亏到期）仍然生效 —— 它们是显式打开的时间
            # 旋钮，语义上属于「换手」而不是「价格触发」，一并暂停会让实验变成
            # 两件事同时改。替换最弱持仓在 3.5 步，本来就不看价格线。
            if price <= stop_line and not hold_mode:
                mode_label = "ATR" if pos.get("entry_atr") else "pct"
                self.pending_sells.append({
                    "code": code,
                    "reason": f"止损({mode_label}) {pnl_pct:.1%}，线 ¥{stop_line:.2f}",
                })
            elif trailing_give_back is not None and not hold_mode:
                # 移动止损：盈利已过武装线、又从峰值回落够多 → 明天开盘卖出。
                # 排在止损之后：同一天既破硬止损线又满足回撤条件时，按更差的
                # 那个（硬止损）记账，与既有的「止损优先」口径一致。
                peak = pos.get("high_price") or cost
                self.trailing_exits += 1
                self.pending_sells.append({
                    "code": code,
                    "reason": (f"移动止损 回撤{trailing_give_back:.1%}"
                               f"（峰值 {(peak - cost) / cost:+.1%}）"),
                })
            elif (self.trailing_stop_pct is None and pnl_pct >= self.take_profit_pct
                  and not hold_mode):
                # 开了移动止损就不再有固定止盈：让赢家跑到回撤线触发为止，
                # 否则 +20% 的止盈会先一步把仓位砍掉，等于没开。
                self.pending_sells.append({
                    "code": code, "reason": f"止盈 {pnl_pct:.1%}",
                })
            elif self.max_hold_days > 0 and held_days >= self.max_hold_days:
                # 无条件时间上限：不论盈亏都换仓。优先级高于下面条件式分支，
                # 两个阈值同时满足时用「到期换仓」而不是「浮亏到期」。
                self.pending_sells.append({
                    "code": code,
                    "reason": f"到期换仓 {held_days}天",
                })
            elif (self.stop_losers_after_days > 0 and pnl_pct < 0
                  and held_days >= self.stop_losers_after_days):
                # 条件式时间止损：满 N 天且浮亏才卖，浮盈的仓位继续拿。
                # pnl_pct < 0 是严格小于：打平（== 0）不算浮亏，不卖。
                self.pending_sells.append({
                    "code": code,
                    "reason": f"浮亏到期 {held_days}天",
                })

        # ── 3.5 收盘判断「替换最弱」→ 明日开盘执行（默认关闭）──
        # 只在「今天没有任何待卖单」时考虑：止损/止盈/到期已经排上的仓位优先，
        # 同一只票一天最多排一次卖出（次日开盘重复 append 会卖两次、台账重复）。
        # 满仓判断放在方法里（`occupied` 尚未计算，这里用 positions 只数更直观：
        # 排队卖出的仓位此刻仍算持仓，正好符合「卖出成交后才腾出名额」）。
        self._replace_tick += 1
        if (self.replace_weakest_gap > 0 and not self.pending_sells
                and self._replace_tick % self.replace_check_days == 0):
            self._maybe_queue_weakest_replacement(date_str)

        # ── 4. 收盘选股 → 明日开盘买入 ───────────────────────────
        occupied = len(self.positions) - len(self.pending_sells) + len(self.pending_buys)
        # 当日候选留痕的暂存值；record_candidates 关闭时这里不做任何额外计算。
        cand_passed = 0
        cand_top_score = None
        # 未过线候选里的最高分：回答「离 0.60 还差多少」。全部过线或一只
        # 可评的都没有时保持 None。
        cand_top_unbuyable = None
        cand_buyable = 0
        if occupied < self.max_stocks:
            pending_sell_codes = {o["code"] for o in self.pending_sells}
            scores = []
            # 当天按放宽线进队的代码（只在「防御档 ETF 买入线」生效时非空）。
            # 默认路径恒为空集合，入队时一个键都不加。
            relaxed_codes: set[str] = set()
            # 补位候选池（只在 target_invested 打开时收集）：没过 0.6 线、但
            # score >= floor 的那批。关闭时它保持空列表，打分循环里一次判断都
            # 不多做 —— 默认路径不为补位付任何收集/排序成本。元素与 scores 同形
            # (code, score, result)，排序口径也共用 `_rank_candidates`。
            below_threshold = []
            evaluable_count = 0
            skipped_today = 0
            # 一天只查一次库：把「这一天、这批代码」已算过的分数一次性拿回来。
            # 逐只查库的话 776 次往返比重新计算还慢。
            if self.score_cache.enabled:
                self.score_cache.prefetch(date_str, self.universe)
            for code in self.universe:
                # 已持仓或明日待卖的不重选
                if code in self.positions or code in pending_sell_codes:
                    continue
                # 基准指数（IDX000300 这类）留在 universe 里只为补交易日历，
                # 它不是可交易标的：真的买进去，收益里就混进了一段指数，
                # 回测结论会虚高，而且下单价用的是指数点位。
                if not code.isdigit() or len(code) != 6:
                    continue
                result = self._evaluate_with_cache(code, date_str)
                # K 线不足的标的一律不进排名：evaluate_symbol 对它给的是占位分
                # 0.5 + evaluable=False。占位分不代表任何技术面事实，留在 scores
                # 里就是「没数据也能排到前排」—— 买入线一旦 ≤0.5 会真的成交，
                # 排序时也会把名额从真有信号的标的身上挤走。跳过并计数，缺口可见。
                # 旧返回值没有 evaluable 键 → 默认 True，保持向后兼容。
                if not result.get("evaluable", True):
                    self.skipped_no_data += 1
                    skipped_today += 1
                    logger.debug(
                        "[BACKTEST %s] %s %s K线不足(%s)，跳过不参与排名",
                        self.task_id[:8], date_str, code,
                        result.get("data_gap", "unknown"),
                    )
                    continue
                evaluable_count += 1
                # score_weights 已由 evaluate_symbol 算进 score；再按 factor_weights
                # 重算会把本次消融覆盖掉，所以只有没给 score_weights 时才走旧路径。
                if self.factor_weights and self.score_weights is None:
                    from backend.engine.factor_composer import compose_score
                    score = compose_score(result.get("signals", []), self.factor_weights)
                else:
                    score = result.get("score", 0.5)
                # 逐候选买入线（默认恒为 buy_score_threshold）：只有「开关开 +
                # 决策日防御档 + 宽基/策略 ETF」三者同时成立时才降到
                # defense_etf_min_score。必须在这个位置判 —— 低于买入线的候选
                # 根本进不了 scores，闸门阶段已经看不到它们了。
                cand_threshold = self._candidate_threshold(code, date_str)
                # top_score 口径 = 当天所有可评标的里的最高排名分（不论是否过线）。
                # 这样 passed=0 时还能看出「离买入线多近」：0.59 说明是阈值问题，
                # 若只统计过线的候选，这条信息就没了（永远是 None）。
                # top_unbuyable_score = 未过线候选里的最高分，passed=0 时它
                # 就等于 top_score；全部过线 / 一只可评的都没有 → None。
                if self.record_candidates:
                    if cand_top_score is None or score > cand_top_score:
                        cand_top_score = score
                    if (score < cand_threshold
                            and (cand_top_unbuyable is None
                                 or score > cand_top_unbuyable)):
                        cand_top_unbuyable = score
                if score >= cand_threshold:
                    # 入场波动过滤（默认关闭）：判在「过买入线之后、进 scores
                    # 之前」—— 低于线的候选不该为这个旋钮付一次 _realized_vol，
                    # 也绝不能因为「波动低」被从线下拉进候选池。严格大于才跳过，
                    # 等于阈值放行；取不到波动（None）一律放行，缺数据不是拒买
                    # 理由。continue 只跳过这一只：不重排、不拿下一名顶替，排序
                    # 与名额仍由下面的 `_rank_candidates` / limit 决定。
                    if self.max_entry_vol is not None:
                        vol = self._realized_vol(
                            code, date_str, self.vol_lookback_days)
                        if vol is not None and vol > self.max_entry_vol:
                            self.entry_vol_skips += 1
                            logger.debug(
                                "[BACKTEST %s] %s %s 入场波动 %.3f > 上限 %.3f，"
                                "跳过不买", self.task_id[:8], date_str, code,
                                vol, self.max_entry_vol)
                            continue
                    scores.append((code, score, result))
                    if score < self.buy_score_threshold:
                        # 严格按旧线会被拒、靠放宽线才进来的那一批才算「放行」：
                        # 0.65 的宽基 ETF 本来就能买，计进来只会虚增 allowed。
                        # allowed 按 (代码, 日期) 去重 —— 同一天同一标的只算
                        # 一次（补位池等路径可能重复看到同一只）。
                        relaxed_codes.add(code)
                        seen_key = (code, date_str)
                        if seen_key not in self._defense_etf_seen:
                            self._defense_etf_seen.add(seen_key)
                            self.defense_etf_allowed += 1
                elif (self.target_invested is not None
                      and score >= self.topup_floor):
                    # 补位池只收「够得着下限」的候选：floor 以下的票即使补位
                    # 也不会买，收进来只是白付一次排序。score 必须是
                    # compose_score 之后的原始值 —— 拿 0.5 占位分排序会把真正
                    # 接近 0.6 的票和 0.45 的噪声混成一个队列。
                    below_threshold.append((code, score, result))
            if skipped_today and not evaluable_count:
                # 整日全部标的都不可评：scores 为空 → 当天空仓，不报错。
                # 但必须留痕，否则净值曲线上一段「完全不交易」会被误读成策略主动空仓。
                logger.warning(
                    "[BACKTEST %s] %s 全部 %d 只标的 K 线不足，当日空仓",
                    self.task_id[:8], date_str, skipped_today,
                )
            # 平票必须按代码升序显式定序：Python 排序是稳定的，只按分数排时
            # 同分标的会保留 universe 的插入顺序 —— 同一批标的换个输入顺序
            # 就会选出不同的票（实测同一 277 只池，CSV 行序 11 笔/+3.04%，
            # 按 (-bars, code) 重排后 9 笔/+3.85%）。五种模式的完整口径见
            # `_rank_candidates`：它返回全序，选股结果与 universe 输入顺序无关。
            scores = _rank_candidates(
                scores, self.selection_rank, date_str, self.selection_random_seed,
                top_k=self.selection_prefilter_top,
                vol_penalty=self.selection_vol_penalty)
            slots = self.max_stocks - occupied
            limit = min(self.top_n, slots)
            cap = self.max_etf_picks
            sector_cap = self.max_sector_etf
            if cap is None and sector_cap is None and not self.skip_unaffordable:
                # 不限（默认）：与改动前完全同一条路径 —— 直接切片，一次
                # is_etf_code 都不调用，orders/nav_curve/metrics 逐字节不变。
                picks = scores[:limit]
            else:
                # 有限配额：按排名从高到低扫，某只 ETF（或行业 ETF）会突破上限
                # 就跳过它，继续看下一只候选 —— 名额因此可能落到排名更低的个股
                # 上；取满 min(top_n, slots) 或候选耗尽为止。已持有的先占配额，
                # 含已排队「明日开盘卖出」但还没成交的仓位：卖出遇到取不到开盘价
                # 会顺延，这里提前放行就会在成交结果上突破上限。
                # 两个配额同时开时是「且」的关系：ETF 总数和其中的行业 ETF 数
                # 各自不能超限。
                held_etf = sum(1 for code in self.positions if is_etf_code(code))
                held_sector = sum(1 for code in self.positions
                                  if self._is_sector_etf(code))
                picked_etf = 0
                picked_sector = 0
                picks = []
                for item in scores:
                    if len(picks) >= limit:
                        break
                    # 配额判定收在 `_quota_allows` 里，补位通道共用同一个入口：
                    # 两处各写一遍「上限满了没有」迟早漂移，漂移后补位就能突破
                    # ETF 上限，而这种越界在 orders 里根本看不出来。
                    allowed, item_etf, item_sector = self._quota_allows(
                        item[0], held_etf, held_sector,
                        picked_etf, picked_sector, cap, sector_cap, date_str)
                    if not allowed:
                        continue
                    if item_etf:
                        if item_sector:
                            picked_sector += 1
                        picked_etf += 1
                    picks.append(item)
            # ── 大盘闸门（默认关闭，只有 config["market_regime"]=True 才生效）──
            # 只对**已经选出的 picks** 做「拦下 / 打折」：评分、0.60 买入线、
            # 排序与 top_n/ETF 配额一个字节都不动，也不从更低名次回填 —— 生产
            # 里风控拒掉一只信号就是拒掉，不会拿下一名补位。
            # 档位按**决策日** date_str 取（D 日定、D+1 开盘执行），不能拿执行日
            # 的档位：那是用明天的大盘决定今天该不该买，典型的前视偏差。
            pick_scales: dict[str, float] = {}
            if self.market_regime and picks:
                regime = self._regime_as_of_day(date_str)
                if regime is not None:
                    picks, pick_scales = self._apply_market_regime_gate(
                        picks, regime, date_str)
            # ── 闸门回填（默认关闭，只有 config["gate_backfill"]=True 才生效）──
            # 位置在闸门之后、record_candidates 之前：cand_buyable 必须反映最终
            # 会入队的只数，否则「闸门拦掉 3 只、回填补满 3 只」的那天 UI 上仍
            # 显示 kept=0。回填只补名额，不改评分/买入线/排序/已选成员；配额仍
            # 然逐只过 `_quota_allows`（ETF 上限与行业上限都不能被回填绕过）。
            # 档位走同一个缓存入口：闸门当天已经问过就是缓存命中，不会多读一次
            # 指数 K 线；limit<=0（没有空位）时连档位都不问。
            if self.gate_backfill and self.market_regime and limit > 0:
                gate_regime = self._regime_as_of_day(date_str)
                if gate_regime is not None:
                    picks, pick_scales = self._gate_backfill_picks(
                        picks, pick_scales, scores, gate_regime, date_str, limit)
            if self.record_candidates:
                cand_passed = len(scores)
                # buyable = 通过额度/档位/大盘闸门后真正排进买入队列的只数（次日
                # 开盘若价格与资金允许就会成交）。和 passed 的差就是被 top_n/
                # 仓位/防御档拦掉的部分 —— 闸门拦下的日子按既有归因落 no_slot
                # （`_candidate_reason` 的口径本来就包含「风控拦下」），
                # 不新造 reason 字符串。
                cand_buyable = len(picks)
            # ── 4.6 目标仓位补位（默认关闭，只有 target_invested 设了才执行）──
            # 位置在 picks / 配额 / 大盘闸门之后、入队之前：补位只决定「今天还该
            # 买谁」，不改已算好的 cand_passed / cand_buyable（它们回答的是正式
            # 候选的口径），也不动买入线与排序。关闭时整段不执行 —— 默认路径的
            # orders / nav_curve / metrics 因此逐字节不变。
            if self.target_invested is not None:
                picks = self._topup_picks(
                    picks, below_threshold, date_str, occupied, cap, sector_cap)
            # ── 4.7 波动率倒数加权（默认关闭，只有 position_sizing=inverse_vol）──
            # 位置在 picks 最终确定之后（配额/大盘闸门/补位都已跑完）、入队之前：
            # 这里只决定「每只给多少预算」，不再改动 picks 本身。关闭时整段不
            # 执行，默认路径的 pending_buys 里连 risk_weight 这个键都不会出现。
            # 权重与 picks 同序：平均权重被归一化成 1.0，当天总投入不变。
            risk_weights: list[float] = []
            if self.position_sizing == "inverse_vol" and picks:
                risk_weights = self._inverse_vol_weights(picks, date_str)
            for index, (code, score, result) in enumerate(picks):
                order = {
                    # eval_date 记住「这条评分是哪天算的」：买入在次日开盘执行，
                    # 若用执行日去拼特征，价格指标是 D+1、score 是 D，两个日期混在
                    # 同一条样本里，裁判/IC 学到的就是错位的事实。
                    # position_scale 同理是决策日的仓位系数，默认 1.0（闸门关闭/
                    # 进攻档），随队列带到 _execute_buy 的 max_by_pct 上。
                    # 大盘档位系数 × 常量 position_scale 在这里乘**一次**，并夹紧
                    # 到 [0, 1]（两者都在 [0,1] 内时结果天然在区间内，夹紧只是
                    # 兜底）；_execute_buy 只按收到的系数算仓位，不再二次相乘。
                    "code": code, "score": score, "eval_result": result,
                    "eval_date": date_str,
                    "position_scale": min(
                        1.0, max(0.0, pick_scales.get(code, 1.0)
                                 * self.position_scale)),
                }
                if risk_weights:
                    weight = float(risk_weights[index])
                    order["risk_weight"] = weight
                    # 只有真的被加权的买单才计数：全部同波动率时归一化后人人
                    # 都是 1.0，这个数保持 0，读数才说明「加权确实发生了」。
                    if weight != 1.0:
                        self.weighted_buys += 1
                if code in relaxed_codes:
                    # 仅放宽路径才加这个键：默认队列的键集（code/score/
                    # eval_result/eval_date/position_scale）与旧结果逐字节一致。
                    # 成交时 _execute_buy 靠它把「真正成交的放宽笔数」数出来。
                    order["defense_etf"] = True
                self.pending_buys.append(order)

        if self.record_candidates:
            # 每个交易日恰好一条，与「当天有没有买卖」无关。仓位已满时上面整段
            # 选股循环被跳过，这里记 passed=0/top_score=None/buyable=0：这三个
            # 数字回答不了「空位够的话会不会过线」，所以 reason 在满仓时必须
            # 先判 slots_free<=0 → no_slot，否则 237/243 天会被误记成 no_signal。
            # held = 当日收盘选股前的实际持仓只数（T+1 开盘已成交；止损/止盈
            # 要等次日开盘才卖，所以已排队卖出的仓位此刻仍算持仓）。
            # slots_free = 当日真正的选股空槽 = max_stocks - occupied（下限 0），
            # 与 `_simulate_day` 里的 `slots` 同一口径：occupied 已扣掉待卖、
            # 加上待买，所以「满仓但今天有止损单排队」时 slots_free 仍为正 ——
            # 用 held 算会把它误判成 0。
            # 键顺序固定为 {date, held, slots_free, passed, top_score, buyable,
            # reason, top_unbuyable_score}：多一个键/换顺序下游解析就得改。
            held = len(self.positions)
            slots_free = max(0, self.max_stocks - occupied)
            top_score = (None if cand_top_score is None
                         else float(cand_top_score))
            top_unbuyable = (None if cand_top_unbuyable is None
                             else float(cand_top_unbuyable))
            self.candidate_days.append({
                "date": date_str,
                "held": held,
                "slots_free": slots_free,
                "passed": cand_passed,
                "top_score": top_score,
                "buyable": cand_buyable,
                "reason": _candidate_reason(
                    cand_passed, cand_buyable, top_score, slots_free),
                "top_unbuyable_score": top_unbuyable,
            })

        total_assets = self.cash
        for pos in self.positions.values():
            total_assets += pos.get("current_price", pos["cost_price"]) * pos["quantity"]

        nav = total_assets / self.initial_cash
        daily_return = 0.0
        if self.nav_curve:
            prev_nav = self.nav_curve[-1]["nav"]
            daily_return = (nav - prev_nav) / prev_nav if prev_nav else 0

        self.nav_curve.append({
            "date": date_str,
            "nav": round(nav, 6),
            "total_assets": round(total_assets, 2),
            "daily_return": round(daily_return, 6),
            "cash": round(self.cash, 2),
            "position_count": len(self.positions),
        })

    # ── 目标仓位补位（只有 target_invested 设了才会被调用）──────────────
    def _topup_picks(self, picks: list[tuple], pool: list[tuple], date_str: str,
                     occupied: int, cap: int | None,
                     sector_cap: int | None) -> list[tuple]:
        """把「没过买入线但够得着 floor」的候选补进 picks，返回新的 picks。

        只在 `target_invested is not None` 时被调用（关闭时连这个函数都不进）。
        它只解决一件事：止损/止盈清仓后当天没人过 0.6，picks 为空、现金一直
        躺到下一根大阳线。买入线、排序模式、ETF/行业配额、top_n 的正式切片
        口径一概不动，补进来的只是「名额本来空着、仓位又低于目标」的那部分。

        口径：
        - 目标仓位按总资产算（与 `_execute_buy` / nav_curve 同口径）：
          `invested_ratio = 1 - cash / total_assets`；总资产 <= 0 直接跳过
          （空账户没有「仓位」可谈，也避免除零）；
        - 差额按 `unit = total_assets × max_position_pct` 折算成只数，
          `need = min(slots, max(1, ceil(gap / unit)))`：差额不足一个仓位单位
          时也补 1 只 —— 否则「只差 2% 仓位」永远不会被补，目标形同虚设；
        - `slots = max_stocks - occupied - len(picks)`：大盘闸门可能已经把
          picks 拦短，用真实剩余名额；top_n 不约束补位（它管的是「每天正式
          新开几仓」，补位补的是「仓位缺口」，口径不同）；
        - 排序共用 `_rank_candidates`、配额共用 `_quota_allows`：补位绝不能
          变成绕过 ETF 上限 / 买不起检查的旁路。
        """
        if self.target_invested is None:
            return picks
        if not pool:
            return picks
        total_assets = self.cash
        for pos in self.positions.values():
            total_assets += pos.get("current_price", pos["cost_price"]) * pos["quantity"]
        if total_assets <= 0:
            return picks
        invested_ratio = 1 - self.cash / total_assets
        if invested_ratio >= self.target_invested:
            return picks
        slots = self.max_stocks - occupied - len(picks)
        if slots <= 0:
            return picks
        gap = (self.target_invested - invested_ratio) * total_assets
        unit = total_assets * self.max_position_pct
        if unit <= 0:
            # max_position_pct 非正时按仓位上限算出来的手数本来就是 0，
            # `_execute_buy` 只会记一笔 lot_size_skips —— 别往队列里塞废单。
            return picks
        need = min(slots, max(1, math.ceil(gap / unit)))
        ranked = _rank_candidates(
            pool, self.selection_rank, date_str, self.selection_random_seed,
            top_k=self.selection_prefilter_top,
            vol_penalty=self.selection_vol_penalty)
        # 已持有的 ETF/行业 ETF 先占配额（与正式 picks 同一口径）；今天已选中
        # 的那几只也要算进去，否则同一天补两只 ETF 会把上限直接翻倍。
        held_etf = sum(1 for code in self.positions if is_etf_code(code))
        held_sector = sum(1 for code in self.positions
                          if self._is_sector_etf(code))
        picked_etf = sum(1 for code, _, _ in picks if is_etf_code(code))
        picked_sector = sum(1 for code, _, _ in picks
                            if self._is_sector_etf(code))
        topped = list(picks)
        added = 0
        for code, score, result in ranked:
            if added >= need:
                break
            allowed, item_etf, item_sector = self._quota_allows(
                code, held_etf, held_sector, picked_etf, picked_sector,
                cap, sector_cap, date_str)
            if not allowed:
                continue
            if item_etf:
                if item_sector:
                    picked_sector += 1
                picked_etf += 1
            topped.append((code, score, result))
            self.topup_buys += 1
            added += 1
        return topped

    # ── 盘中成交模型（只有 intraday_stops=True 时才会被调用）────────────
    def _intraday_exit(self, code: str, date_str: str,
                       pos: dict) -> tuple[float, str] | None:
        """用当日 open/high/low 判盘中是否触发止损/止盈；命中返回 (成交价, reason)。

        为什么需要：生产（`scheduler._check_intraday_stops`，每 5 分钟一次）是
        「盘中用当前价判定、触发即按市价卖出」；旧回测是「收盘用 close 判定、
        次日开盘价成交」。跳空时两者能差好几个点（实测四窗口止损成交普遍在
        −9.4%~−12.0%，比 8% 的止损线差 2~4pp），回测因此系统性偏悲观。

        判定顺序固定（顺序即优先级，写死不要改）：
          a. `open <= stop_line`  → 跳空低开，按 `open` 成交（生产的下一笔 5 分钟
             检查也只能按当时市价成交，用 open 近似），计 gap_fills；
          b. `low  <= stop_line`  → 盘中触及，按 `stop_line` 成交；
          c. `open >= tp_price`   → 跳空高开止盈，按 `open` 成交，计 gap_fills；
          d. `high >= tp_price`   → 盘中触及止盈，按 `tp_price` 成交；
          e. 其余 → None。
        a 先于 b、c 先于 d：开盘就已经越过线时，「盘中价」没有意义，只能按开盘价
        成交。同一根 K 线既破止损又破止盈时**按止损优先**（保守），不按哪个先
        发生猜 —— 日线数据看不到盘中先后顺序，宁可多记一笔亏损。

        止损线口径与收盘链完全一致：`pos["stop_line"] or cost*(1-stop_loss_pct)`
        （ATR 模式在入场时已把 stop_line 锁成「成本 − N×入场ATR」）；止盈线
        `cost*(1+take_profit_pct)`，与 `risk.py` 的 pct 口径同源。

        T+1：`pos["buy_date"] == date_str` 直接返回 None —— A 股当日买入不能当日
        卖出。这一条必须在价格判定之前，否则新仓当天就会被「盘中止损」卖掉。

        取价口径：open/high/low 任一项缺失、非数值、非有限或 <= 0 → 返回 None，
        退回原来的收盘判定。高/低缺失时**不能**拿 close 顶替：那等于凭空判一次
        「盘中触及」，比不判更危险；也绝不用相邻交易日的价格冒充当日极值。

        返回的 reason 以「止损」/「止盈」开头（`_count_exit_reasons` 靠前缀归组），
        带「（盘中）」标记和**真实成交盈亏** `(fill-cost)/cost`：跳空止损会比
        止损线更差，这里如实写出来，不写成名义上的 −8%。
        计数器在此处自增：本方法只会被 `_simulate_day` 在成交前调用一次，命中
        即等于一笔成交（`_execute_sell` 随后必定执行）。
        """
        # T+1：当日买入不判盘中（必须先于价格判定）。
        if pos.get("buy_date") == date_str:
            return None
        # 暂停离场：档位命中时连盘中止损也不做，退回收盘链（那条链同样跳过价格
        # 触发，只留时间型卖出）—— 否则「暂停」在盘中就被绕过，实验失去意义。
        if self._is_hold_mode(date_str):
            return None
        cost = pos.get("cost_price") or 0.0
        if cost <= 0:
            return None

        from backend.engine.qbot_strategies import has_bar_on
        # 停牌日不能判盘中：取价函数在「目标日无 K 线」时会沿用上一交易日的
        # 价格（收盘估值口径），拿它当今天的 high/low 会在一只不能交易的票上
        # 判出「盘中触及止损」并成交，凭空造出一笔不可能发生的卖单。
        # 返回值严格取 True；None（缓存不可用）同样退回收盘链。
        if has_bar_on(code, date_str) is not True:
            return None

        from backend.engine.qbot_strategies import (
            get_high_price, get_low_price, get_open_price,
        )
        try:
            open_price = float(get_open_price(code, date_str))
            high_price = float(get_high_price(code, date_str))
            low_price = float(get_low_price(code, date_str))
        except (TypeError, ValueError):
            # None / 脏数据（非数值）：一律按「取不到」处理。这里只兜数值转换，
            # 缓存层的真实异常（如 pandas 读坏帧）不吞，照旧向上抛。
            return None
        if min(open_price, high_price, low_price) <= 0 or not all(
                math.isfinite(p) for p in (open_price, high_price, low_price)):
            return None

        stop_line = pos.get("stop_line") or cost * (1 - self.stop_loss_pct)
        tp_price = cost * (1 + self.take_profit_pct)
        mode_label = "ATR" if pos.get("entry_atr") else "pct"

        def _reason(prefix: str, fill: float, gap_text: str = "") -> str:
            pnl = (fill - cost) / cost
            if prefix == "止损":
                return (f"止损({mode_label}) {pnl:.1%}，线 ¥{stop_line:.2f}"
                        f"（盘中）{gap_text}")
            return f"止盈 {pnl:.1%}（盘中）{gap_text}"

        if open_price <= stop_line:
            self.intraday_exit_fills += 1
            self.intraday_gap_fills += 1
            return open_price, _reason("止损", open_price, "，跳空低开成交")
        if low_price <= stop_line:
            self.intraday_exit_fills += 1
            return stop_line, _reason("止损", stop_line)
        # 开了移动止损就没有固定止盈：+20% 的盘中卖点会先于回撤线触发，
        # 把「让赢家跑」直接抵消掉。止损两条分支保持不变。
        if self.trailing_stop_pct is not None:
            return None
        if open_price >= tp_price:
            self.intraday_exit_fills += 1
            self.intraday_gap_fills += 1
            self.intraday_tp_fills += 1
            return open_price, _reason("止盈", open_price, "，跳空高开成交")
        if high_price >= tp_price:
            self.intraday_exit_fills += 1
            self.intraday_tp_fills += 1
            return tp_price, _reason("止盈", tp_price)
        return None

    def _sector_etf_metrics(self) -> dict:
        """行业 ETF 配额的可观测快照（只有设了上限时才进 metrics）。

        键与顺序固定：max_sector_etf / max_sector_etf_requested / sector_etf_skips。
        `skips` 只数「因为行业配额被跳过的候选 ticks」，不等于少买了几只 ——
        跳过之后名额可能落到排名更低的个股上，最终持仓只看 orders。
        """
        return {
            "max_sector_etf": self.max_sector_etf,
            "max_sector_etf_requested": self.max_sector_etf_requested,
            "sector_etf_skips": int(self.sector_etf_skips),
        }

    def _intraday_stops_metrics(self) -> dict:
        """盘中成交模型的可观测快照（只有开关打开时才进 metrics）。

        键与顺序固定：enabled / exit_fills / gap_fills / take_profit_fills。
        只数**盘中**成交；收盘链排队的止损/止盈仍由 orders 的 reason 区分
        （后者不带「（盘中）」），两组数字不能相加。
        """
        return {
            "enabled": True,
            "exit_fills": int(self.intraday_exit_fills),
            "gap_fills": int(self.intraday_gap_fills),
            "take_profit_fills": int(self.intraday_tp_fills),
        }

    def _trailing_stop_metrics(self) -> dict:
        """移动止损的可观测快照（只在开启时进 metrics）。

        键与顺序固定：enabled / stop_pct / give_back_pct / exits。
        `exits` 只数**收盘链**排队卖出的笔数；开启移动止损后固定止盈已停用，
        所以 exit_reasons 里的「止盈」桶应当归零，两者可以互相印证。
        """
        return {
            "enabled": True,
            "stop_pct": self.trailing_stop_pct,
            "give_back_pct": self.trailing_give_back_pct,
            "exits": int(self.trailing_exits),
        }

    def _trailing_trigger(self, pos: dict, price: float) -> float | None:
        """移动止损是否触发：返回「从峰值回撤的幅度」，未触发/未武装返回 None.

        口径：
        - 武装条件 `(峰值 - 成本)/成本 >= trailing_stop_pct` —— 没赚到这条线的
          仓位仍按原 −8% 硬止损走，不参与移动止损；
        - 触发条件 `(峰值 - 现价)/峰值 >= trailing_give_back_pct`；
        - 峰值取 `pos["high_price"]`（每根收盘更新，见 `_simulate_day`），
          所以同一根 K 线里「先创新高再回落」不会漏判 —— 峰值已经记进来了。
        """
        if self.trailing_stop_pct is None or self.trailing_give_back_pct is None:
            return None
        cost = pos.get("cost_price") or 0.0
        peak = pos.get("high_price") or 0.0
        if cost <= 0 or peak <= 0 or price <= 0:
            return None
        if (peak - cost) / cost < self.trailing_stop_pct:
            return None
        give_back = (peak - price) / peak
        if give_back >= self.trailing_give_back_pct:
            return give_back
        return None

    # ── 大盘闸门（只有 config["market_regime"]=True 时才会被调用） ──────
    def _regime_as_of_day(self, date_str: str) -> dict | None:
        """取某个决策日的档位；失败返回 None（= 当天不做闸门，放行）。

        market_regime 由另一个模块提供：这里惰性 import + 兜底 —— 导入失败 /
        抛异常一律视为「无闸门」，只把 regime_errors +1，绝不让一次指数数据问题
        把整轮回测变成 error，更不允许静默地把所有买入关掉（那会让读数看起来
        像策略自己不想买）。结果（含 None）按日期缓存：一天只问一次，不能
        277 只标的各问一次（那会按日重复读同一段指数 K 线）。
        """
        if date_str in self._regime_cache:
            return self._regime_cache[date_str]
        try:
            # 运行时导入：patch("backend.engine.market_regime.regime_as_of")
            # 才能生效，也避免模块尚不存在时 import 期就炸。
            from backend.engine.market_regime import regime_as_of
            regime = regime_as_of(date_str)
        except Exception as exc:  # noqa: BLE001 - 闸门失败不能拖垮整轮回测
            self.regime_errors += 1
            logger.warning("回测大盘闸门取档失败（%s），当日按无闸门放行: %s",
                           date_str, exc)
            self._regime_cache[date_str] = None
            return None
        # 返回类型/档位名不对，等同于取档失败：宁可放行，也不能 get() 到一半
        # 炸掉或把这一天记进一个不存在的桶。
        name = regime.get("regime") if isinstance(regime, dict) else None
        if not isinstance(name, str) or not name:
            self.regime_errors += 1
            logger.warning("回测大盘闸门返回格式异常（%s）: %r", date_str, regime)
            self._regime_cache[date_str] = None
            return None
        if name not in self.regime_days:
            # 档位名将来若改名/新增，落「未知」桶而不是丢这一天 —— metrics 的
            # 桶是固定的四个键，缺一天会让「档位分布」看起来比实际干净。
            name = "未知"
        self.regime_days[name] += 1
        self._regime_cache[date_str] = regime
        return regime

    def _affordable(self, code: str, date_str: str) -> bool:
        """按「单标上限金额」判断一手够不够买；取不到价格时按买得起（不拦）。

        口径与 `_execute_buy` 的 `max_by_pct` 一致：`total_assets * max_position_pct`
        除以股价与一手股数后取整，至少一手才算买得起。这里用**决策日收盘**做
        估算（成交是次日开盘，价格会动），只要求「大致买得起」，不要求精确：
        目的是别把名额浪费在明显下不了单的标的上。
        取不到价格时候必须放行 —— 否则一次取价失败会把候选直接删掉，
        看起来像策略自己不想买。
        """
        from backend.engine.qbot_strategies import get_close_price

        try:
            price = get_close_price(code, date_str)
        except Exception:  # noqa: BLE001 - 取价异常不该改变选股
            return True
        try:
            price = float(price)
        except (TypeError, ValueError):
            return True
        if not math.isfinite(price) or price <= 0:
            return True
        total_assets = self.cash + sum(
            (pos.get("quantity", 0) or 0) * (pos.get("current_price", 0) or 0)
            for pos in self.positions.values())
        unit = total_assets * self.max_position_pct
        return unit >= price * self.lot_size

    def _quota_allows(self, code: str, held_etf: int, held_sector: int,
                      picked_etf: int, picked_sector: int,
                      cap: int | None, sector_cap: int | None,
                      date_str: str) -> tuple[bool, bool, bool]:
        """候选能否进 picks；返回 (放行, 是否ETF, 是否行业ETF)。

        正式选股与目标仓位补位共用这一个入口：两边各写一遍「上限满了没有」，
        迟早会漂移，而漂移后补位就能悄悄突破 ETF 上限 —— 这种越界在 orders
        里看不出来，只能等复盘时才发现。判定顺序也是固定的，写死别改：
        买不起（`skip_unaffordable` 打开时）→ ETF 只数上限 → 行业 ETF 上限。
        计数只在真的拦下时加，与重构前的行为逐笔一致。
        """
        if self.skip_unaffordable and not self._affordable(code, date_str):
            self.unaffordable_skips += 1
            return False, False, False
        if not is_etf_code(code):
            return True, False, False
        if cap is not None and held_etf + picked_etf >= cap:
            return False, True, False
        sector = self._is_sector_etf(code)
        if sector:
            if (sector_cap is not None
                    and held_sector + picked_sector >= sector_cap):
                self.sector_etf_skips += 1
                return False, True, True
        return True, True, sector

    def _is_hold_mode(self, date_str: str) -> bool:
        """当天是否处于「暂停离场」档位（默认关闭时恒 False，不碰行情）。

        取不到档位（返回值非 dict / 档位名缺失 / 抛异常）一律 False —— 风控在
        信息缺失时照常执行，不能因为一次指数数据问题让仓位裸奔。
        计数按日期去重（`_hold_mode_seen`），同一交易日只加一次。
        """
        if not self.hold_mode_regimes:
            return False
        regime = self._regime_as_of_day(date_str)
        name = regime.get("regime") if isinstance(regime, dict) else None
        if not isinstance(name, str) or name not in self.hold_mode_regimes:
            return False
        if date_str not in self._hold_mode_seen:
            self._hold_mode_seen.add(date_str)
            self.hold_mode_days += 1
        return True

    def _hold_mode_metrics(self) -> dict:
        """暂停离场的可观测快照（只在开启时进 metrics）。

        键与顺序固定：enabled / regimes / days。`days` 只数真正命中的交易日，
        与 `regime_days` 的桶（每天一次）口径一致，两者可以互相印证。
        """
        return {
            "enabled": True,
            "regimes": sorted(self.hold_mode_regimes),
            "days": int(self.hold_mode_days),
        }

    def _topup_metrics(self) -> dict:
        """目标仓位补位的可观测快照（只在 target_invested 打开时进 metrics）。

        键与顺序固定：target / topup_gap / topup_buys / exposure_avg。
        `exposure_avg` 用与持仓判定同一口径（1 - cash / total_assets）对整段
        nav_curve 取均值 —— 回测结束时它回答「这条通道到底把仓位推上去没有」，
        单看 topup_buys 只能说明补了几笔、说明不了仓位。
        total_assets <= 0 的行（亏空到负资产）跳过，否则均值会被除零带飞；
        一行有效数据都没有时记 None，而不是 0.0 —— 0.0 会被读成「满仓空转」。
        """
        exposures = [1 - row["cash"] / row["total_assets"]
                     for row in self.nav_curve if row["total_assets"] > 0]
        exposure_avg = (round(sum(exposures) / len(exposures), 4)
                        if exposures else None)
        return {
            "target": self.target_invested,
            "topup_gap": self.topup_gap,
            "topup_buys": int(self.topup_buys),
            "exposure_avg": exposure_avg,
        }

    def _is_sector_etf(self, code: str) -> bool:
        """该标的是否「行业/主题 ETF」（`_classify_etf` 判为 etf_sector）。

        非 ETF 恒 False —— `_classify_etf` 是为 ETF 写的分类器，对个股代码也会
        返回 etf_sector（兜底分支），必须先过 `is_etf_code` 再问它，否则个股会被
        当成行业 ETF 白占配额。

        分类结果按 code 缓存：一天几十只候选 × 两三百个交易日，同一个 code 会被
        反复问到。分类器异常时按「非行业 ETF」保守处理（放行），只记 debug：
        这个判定服务于实验配额，不该让 screener 的依赖问题把整轮回测变成 error；
        与防御档 `_defense_etf_allowed` 的保守方向相反是有意的 —— 那边拦错了会
        让策略少赚钱且掩盖问题，这边放行只是让配额松一档，且 metrics 里
        sector_etf_skips 会把实际咬到的次数摊开。
        """
        cached = self._sector_etf_cache.get(code)
        if cached is not None:
            return cached
        result = False
        if is_etf_code(code):
            try:
                # 惰性导入：screener 体量大且带网络/数据库依赖，回测默认不碰它。
                from backend.engine.screener import _classify_etf
                result = _classify_etf(code) == "etf_sector"
            except Exception:  # noqa: BLE001 - 配额判定失败不能拖垮整轮回测
                logger.debug("[BACKTEST %s] 行业 ETF 分类失败 %s，按非行业处理",
                             self.task_id[:8], code, exc_info=True)
                result = False
        self._sector_etf_cache[code] = result
        return result

    def _defense_etf_allowed(self, code: str) -> bool:
        """防御档是否放行该标的：只有宽基/策略型 ETF 放行。

        `_classify_etf` 只认代码，认不出的代码返回 etf_sector（按行业处理）。
        导入失败 / 分类抛异常时**保守按非宽基**处理 —— 防御档宁可少买，不能
        因为分类器挂了就把个股当 ETF 放进来；异常计入 regime_errors（这是
        闸门唯一的错误计数器），否则分类器坏了在 metrics 里完全看不见。
        """
        try:
            # 惰性导入：screener 体量大且带网络/数据库依赖，回测默认不碰它。
            from backend.engine.screener import _classify_etf
            itype = _classify_etf(code)
        except Exception as exc:  # noqa: BLE001
            self.regime_errors += 1
            logger.warning("回测防御档 ETF 分类失败（%s），按非宽基处理: %s",
                           code, exc)
            return False
        return itype in _DEFENSE_ETF_TYPES

    def _candidate_threshold(self, code: str, date_str: str) -> float:
        """该候选当天的买入线（默认恒为 `buy_score_threshold`）。

        只有三个条件同时成立才降到 `defense_etf_min_score`：开关不是 None、
        **决策日**（date_str，不是成交日）档位是「防御」、候选是宽基/策略 ETF。
        任何一个不成立 —— 包括档位取不到（None）、返回格式异常、分类器抛异常
        —— 都回落到原买入线：一个读到坏数据的阈值只该让回测「少放松」，绝不该
        改变既有选股结果。

        为什么必须在收集候选时判、不能只改 `_apply_market_regime_gate`：候选
        过滤发生在打分循环里（`score < 买入线` 的候选压根不进 scores），闸门
        运行时它们早已不在 picks 里，看不见也就改不了。

        默认路径的成本：开关为 None 时第一行就返回，`regime_as_of` 一次都不问、
        `_classify_etf` 一次都不碰 —— 关闭时选股与改动前逐字节一致。开启后档位
        走 `_regime_as_of_day` 的按日缓存，一天最多问一次，与闸门共用缓存。

        `defense_etf_min_score` 高于 `buy_score_threshold` 时这条是更严的线
        （语义仍成立：防御档 ETF 要更高分才买），不会被计成「放宽放行」。
        """
        if self.defense_etf_min_score is None:
            return self.buy_score_threshold
        regime = self._regime_as_of_day(date_str)
        if not isinstance(regime, dict) or regime.get("regime") != "防御":
            return self.buy_score_threshold
        if not self._defense_etf_allowed(code):
            return self.buy_score_threshold
        return self.defense_etf_min_score

    def _gate_position_scale(self, regime: dict) -> float:
        """档位对应的仓位系数（闸门与回填共用，防止两套口径漂移）。

        `regime_position_scale=False` 只关「打折」：拦截仍按 allow_buy 走，
        系数一律 1.0。回填算「一手买不买得起」时必须用同一个系数 —— 否则
        打五折的日子会按满仓预算补进一批实际下不了单的标的。
        """
        scale = _safe_position_scale(regime.get("position_scale"))
        if not self.regime_position_scale:
            scale = 1.0
        return scale

    def _gate_allows(self, code: str, regime: dict) -> bool:
        """防御档下这只候选能不能开新仓（闸门与回填共用同一个判定）。

        allow_buy 缺失按放行；只有明确的 False 才进防御分支，且必须
        allow_buy_broad 为真、`_defense_etf_allowed` 判为宽基/策略 ETF 才放行。
        回填从这里过而不是另写一套，是为了保证「闸门放行集合」只有一份定义。
        """
        if regime.get("allow_buy") is not False:
            return True
        return (bool(regime.get("allow_buy_broad"))
                and self._defense_etf_allowed(code))

    def _apply_market_regime_gate(self, picks: list[tuple], regime: dict,
                                  date_str: str) -> tuple[list[tuple], dict[str, float]]:
        """对**已经选出**的 picks 做防御档拦截 / 全档位仓位打折。

        picks 的顺序与成员只减不增：评分、0.60 买入线、排序、top_n/ETF 配额
        都不在这里改，也不从更低名次回填 —— 生产里风控拒掉一只信号就是拒掉，
        不会拿下一名补位。（`_gate_backfill_picks` 是显式打开的另一条通道，
        只补名额、不改已选成员，且默认关闭。）返回 (放行的 picks, {code: 仓位
        系数})；系数只对 != 1.0 的标的留痕，默认 1.0 由调用方补。
        """
        scale = self._gate_position_scale(regime)
        if scale <= 0:
            # 市场宽度极差时 position_scale 会是 0：这一档等于「不许开新仓」。
            # 不逐只判 ETF —— 0 仓位买 0 股没有意义，统一按全部拦下计数。
            self.blocked_buys += len(picks)
            logger.debug("回测大盘闸门 %s: 仓位系数 0，拦下 %d 只候选",
                         date_str, len(picks))
            return [], {}
        kept: list[tuple] = []
        scales: dict[str, float] = {}
        for item in picks:
            code = item[0]
            if not self._gate_allows(code, regime):
                self.blocked_buys += 1
                logger.debug("回测大盘闸门 %s: 防御档拦下 %s（%s）",
                             date_str, code, regime.get("reason", ""))
                continue
            kept.append(item)
            if scale != 1.0:
                scales[code] = scale
        return kept, scales

    def _gate_backfill_picks(self, picks: list[tuple],
                             pick_scales: dict[str, float],
                             scores: list[tuple], regime: dict,
                             date_str: str,
                             limit: int) -> tuple[list[tuple], dict[str, float]]:
        """防御档拦掉名额后，从当日全序里回填「允许 + 配额 + 买得起」的候选。

        只在 config["gate_backfill"]=True 时由选股段调用；默认路径一次都不进。
        扫描顺序是 `scores` 的全序（评分/排序已由 `_rank_candidates` 定好），
        跳过已在 picks / 持仓里的代码 —— 回填永远只能补名额，不能改变已选成员
        的名次，也不能把同一只票买两次。

        三道判定逐只按固定顺序过（与 `_apply_market_regime_gate` /
        `_quota_allows` 同源，不另写一套）：
          1. `_gate_allows`：防御档只放行宽基/策略 ETF。非防御档全员放行，
             此时 picks 通常已满（`len(picks) < limit` 只可能来自配额约束），
             回填自然空转；
          2. `_quota_allows`：ETF 总数 / 行业 ETF 上限，按「已接受」逐只累加，
             回填不能绕过任何一条；
          3. 一手买得起：用决策日收盘价估算。取不到价与超预算都算买不起 ——
             取不到价时下单同样会失败，不能把名额浪费在上面。

        两个计数器回答「名额去哪了」：skipped_quota 是配额满，
        skipped_unaffordable 是价格/预算不够；被闸门本身拦掉的候选不计入
        任何回填计数（它本来就不在「可回填」集合里）。
        """
        needed = max(0, limit - len(picks))
        if needed <= 0:
            return picks, pick_scales
        self.gate_backfill_requested += needed
        scale = self._gate_position_scale(regime)
        total_assets = self.cash + sum(
            (pos.get("quantity", 0) or 0) * (pos.get("current_price", 0) or 0)
            for pos in self.positions.values())
        budget = total_assets * self.max_position_pct * scale
        cap = self.max_etf_picks
        sector_cap = self.max_sector_etf
        # held_* 从 self.positions 现算：它已经包含 pending_sells 里的仓位
        # （与选股段同口径），所以「今天挂卖」不会让配额提前腾出来。
        held_etf = sum(1 for code in self.positions if is_etf_code(code))
        held_sector = sum(1 for code in self.positions
                          if self._is_sector_etf(code))
        picked_etf = sum(1 for code, _, _ in picks if is_etf_code(code))
        picked_sector = sum(1 for code, _, _ in picks
                            if self._is_sector_etf(code))
        picked_codes = {code for code, _, _ in picks}
        for item in scores:
            if len(picks) >= limit:
                break
            code = item[0]
            if code in picked_codes or code in self.positions:
                continue
            if not code.isdigit() or len(code) != 6:
                continue
            if not self._gate_allows(code, regime):
                continue
            allowed, item_etf, item_sector = self._quota_allows(
                code, held_etf, held_sector, picked_etf, picked_sector,
                cap, sector_cap, date_str)
            if not allowed:
                # `_quota_allows` 返回 (False, False, False) 只来自「买不起」
                # 分支（skip_unaffordable），其余拒绝都是 ETF/行业上限。
                if item_etf:
                    self.gate_backfill_skipped_quota += 1
                else:
                    self.gate_backfill_skipped_unaffordable += 1
                continue
            price = self._decision_close_price(code, date_str)
            if price is None or price * self.lot_size > budget:
                self.gate_backfill_skipped_unaffordable += 1
                continue
            picks.append(item)
            picked_codes.add(code)
            if item_etf:
                picked_etf += 1
                if item_sector:
                    picked_sector += 1
            # 与闸门返回值同一个键：`pick_scales` 的键就是代码，默认 1.0 由
            # 入队段补；这里显式写入，回填与正式成员的系数口径完全一致。
            pick_scales[code] = scale
            self.gate_backfill_added += 1
        return picks, pick_scales

    def _decision_close_price(self, code: str, date_str: str) -> float | None:
        """决策日收盘价；取不到/坏值返回 None（回填据此算「一手买不买得起」）。

        成交在次日开盘，这里只做预算估算，不追求精确 —— 与 `_affordable` 同
        一个思路，但方向相反：**取不到价格按买不起处理**（下单同样会失败），
        而不是放行。惰性 import：patch("backend.engine.qbot_strategies
        .get_close_price") 才能生效，也避免模块缺失时 import 期就炸。
        """
        try:
            from backend.engine.qbot_strategies import get_close_price
            price = float(get_close_price(code, date_str))
        except Exception:  # noqa: BLE001 - 取价/导入失败等同取不到价
            return None
        if not math.isfinite(price) or price <= 0:
            return None
        return price

    def _gate_backfill_metrics(self) -> dict:
        """闸门回填的可观测快照（只有开关打开时才进 metrics）。

        键与顺序固定：enabled / requested_slots / added / skipped_quota /
        skipped_unaffordable。requested_slots 是「这些天一共差多少个名额」，
        added 是真正补上的只数；两者之差按两个 skipped_* 分账 —— 差得对不上
        就说明有候选被闸门本身拦掉（那部分不计入回填口径）。
        """
        return {
            "enabled": True,
            "requested_slots": int(self.gate_backfill_requested),
            "added": int(self.gate_backfill_added),
            "skipped_quota": int(self.gate_backfill_skipped_quota),
            "skipped_unaffordable": int(self.gate_backfill_skipped_unaffordable),
        }

    def _market_regime_metrics(self) -> dict:
        """大盘闸门的可观测快照（只有开关打开时才进 metrics）。

        键与顺序固定：enabled / regime_days / blocked_buys / scaled_buys /
        regime_errors。regime_days 只统计实际调过 regime_as_of 的决策日
        （按日期去重）；没算出档位的日子只进 regime_errors，不落任何一个桶。
        `position_scale_disabled` 只在「闸门开、但打折关」时出现（默认不出现，
        若干测试对精确键表断言）。
        """
        metrics = {
            "enabled": True,
            "regime_days": dict(self.regime_days),
            "blocked_buys": int(self.blocked_buys),
            "scaled_buys": int(self.scaled_buys),
            "regime_errors": int(self.regime_errors),
        }
        if not self.regime_position_scale:
            metrics["position_scale_disabled"] = True
        return metrics

    def _defense_etf_metrics(self) -> dict:
        """防御档 ETF 放宽线的可观测快照（只有开关打开时才进 metrics）。

        键与顺序固定：enabled / min_score / allowed / fills。
        allowed 是「被放宽线放行的候选次数」（严格按旧线会被拒、靠放宽才过线的
        那批，按 (代码, 日期) 去重），fills 是其中真正成交的买入笔数。它回答的
        是「这个开关到底多买了几笔」，而不是「防御档买了几只 ETF」—— 本来就能
        过 0.60 的候选不进这两个数。allowed 明显大于 fills 时，问题不在买入线，
        而在额度/仓位/现金（lot_size_skips / cash_skips 能看到细分）。
        """
        return {
            "enabled": True,
            "min_score": self.defense_etf_min_score,
            "allowed": int(self.defense_etf_allowed),
            "fills": int(self.defense_etf_fills),
        }

    # ── 波动率倒数加权（只有 position_sizing="inverse_vol" 时才会被调用）──
    def _realized_vol(self, code: str, date_str: str, lookback: int) -> float | None:
        """截至 `date_str`（含当天）的年化已实现波动率；算不出来返回 None。

        口径：
        - 取 `date <= date_str` 的收盘价并按日期升序排；`date_str` 之后的行一根
          都不许进来 —— 前视偏差不会抛错，只会给出一条漂亮但不可复现的曲线；
        - 需要 `lookback + 1` 根有效收盘才能得到 `lookback` 个日收益，不够返回
          None（调用方按「无波动率」给 1.0 权重，不拿半个窗口硬算）；
        - 日收益是 close-to-close 简单收益 `(c[i] - c[i-1]) / c[i-1]`；非正 /
          NaN / inf 收盘价整根跳过，绝不从脏值里编一个收益出来；
        - 离散度用**样本**标准差（除以 n-1，与 `statistics.stdev` 同口径），
          再乘 `sqrt(252)` 年化 —— 日波动不能直接和年化 vol_target 比大小。
        数据来源与 `trailing_return` 一致：先看 `qbot_strategies._bars_cache`
        里预取好的帧（只读，不写回缓存），没有才 `bar_store.load_bars`（只读，
        不联网）。任何异常都吞掉返回 None：加权是实验旋钮，一只坏标的不能把
        整轮回测变成 error。
        """
        try:
            if isinstance(lookback, bool) or not isinstance(lookback, int):
                return None
            if lookback < 2:
                return None
            target = str(date_str)[:10]
            if not target or target.lower() in ("none", "nan", "nat"):
                return None
            symbol = str(code).split(".")[0].zfill(6)
            from backend.engine import bar_store
            from backend.engine.qbot_strategies import _bars_cache

            cached = _bars_cache.get(symbol)
            frame = (cached[0] if isinstance(cached, tuple) and cached
                     and cached[0] is not None else None)
            if frame is None:
                frame = bar_store.load_bars(symbol)
            if frame is None or len(frame) == 0:
                return None
            if "date" in frame.columns:
                date_col = "date"
            elif "trade_date" in frame.columns:
                date_col = "trade_date"
            else:
                return None
            if "close" not in frame.columns:
                return None
            # 按日期去重（同一交易日重复写库时保留最后一条），只留 <= 目标日的
            # 行；排序只依赖日期，不依赖帧本身的行序（缓存帧可能未排序）。
            closes_by_day: dict[str, float] = {}
            for raw_day, raw_close in zip(frame[date_col], frame["close"]):
                day = str(raw_day)[:10]
                if not day or day > target:
                    continue
                try:
                    close = float(raw_close)
                except (TypeError, ValueError, OverflowError):
                    continue
                if not math.isfinite(close) or close <= 0:
                    continue
                closes_by_day[day] = close
            if len(closes_by_day) < lookback + 1:
                return None
            closes = [closes_by_day[day] for day in sorted(closes_by_day)]
            closes = closes[-(lookback + 1):]
            returns = [(closes[i] - closes[i - 1]) / closes[i - 1]
                       for i in range(1, len(closes))]
            if len(returns) < lookback:
                return None
            mean = sum(returns) / len(returns)
            variance = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
            vol = math.sqrt(variance) * math.sqrt(_VOL_ANNUALIZATION_DAYS)
            return vol if math.isfinite(vol) else None
        except Exception:  # noqa: BLE001 - 算不出波动率只退化权重，不能拖垮回测
            logger.debug("回测波动率计算失败（%s %s），按无波动率处理",
                         code, date_str, exc_info=True)
            return None

    def _inverse_vol_weights(self, picks: list[tuple], date_str: str) -> list[float]:
        """当天 picks 的波动率权重（与 picks 同序）：clamp 后再归一化。

        两步口径固定：
        1. 每只 raw = clamp(vol_target / vol, floor, cap)；取不到波动率
           （None / 0 / 负数 / 非有限）时 raw = 1.0 —— 按「平均仓位」处理，
           不因为一次数据缺失把这只票打成满仓或空仓；
        2. 除以当天 raw 的均值，使平均权重 = 1.0。这一步保证「加权只改变钱在
           标的之间的分配，不改变当天总投入」—— 否则平均仓位会跟着 vol_target
           漂，收益差就分不清是选股还是隐性加杠杆。
        raw 全是 1.0（全部无波动率数据）时归一化后仍是 1.0，调用方据此把
        `weighted_buys` 留成 0。
        """
        raw: list[float] = []
        for item in picks:
            vol = self._realized_vol(item[0], date_str, self.vol_lookback_days)
            if vol is None or not math.isfinite(vol) or vol <= 0:
                raw.append(1.0)
                continue
            ratio = self.vol_target / vol
            raw.append(min(self.vol_weight_cap,
                           max(self.vol_weight_floor, ratio)))
        if not raw:
            return []
        mean_raw = sum(raw) / len(raw)
        if mean_raw > 0:
            return [value / mean_raw for value in raw]
        return [1.0] * len(raw)

    def _position_sizing_metrics(self) -> dict:
        """仓位口径的可观测快照（只有 inverse_vol 时才进 metrics）。

        键与顺序固定：enabled / lookback / target / floor / cap / weighted_buys。
        equal_cash 时整块不出现 —— 默认路径的 metrics 键表与改动前完全一致。
        """
        return {
            "enabled": True,
            "lookback": self.vol_lookback_days,
            "target": self.vol_target,
            "floor": self.vol_weight_floor,
            "cap": self.vol_weight_cap,
            "weighted_buys": int(self.weighted_buys),
        }

    def _entry_vol_metrics(self) -> dict:
        """入场波动过滤的可观测快照（只有开关打开时才进 metrics）。

        键与顺序固定：enabled / max_vol / skips。`skips` 是「过了买入线、但
        年化波动高于阈值而被整只跳过」的候选次数（按候选 × 日计）；它不统计
        换仓通道，也不等于省下的成交笔数 —— 被跳过的候选本来也可能买不起或
        没名额。默认 None（关闭）时整块不出现，metrics 键表逐字节不变。
        """
        return {
            "enabled": True,
            "max_vol": float(self.max_entry_vol),
            "skips": int(self.entry_vol_skips),
        }

    def _execute_buy(self, code: str, price: float, date_str: str, score: float,
                     eval_result: dict | None = None,
                     eval_date: str | None = None,
                     position_scale: float = 1.0,
                     *,
                     risk_weight: float = 1.0,
                     defense_etf: bool = False):
        total_assets = self.cash
        for pos in self.positions.values():
            total_assets += pos.get("current_price", pos["cost_price"]) * pos["quantity"]

        # 入场日 ATR（ATR 仓位或 ATR 止损需要）
        entry_atr = None
        if self.position_mode == "atr" or self.stop_loss_mode == "atr":
            from backend.engine.qbot_strategies import calc_atr
            entry_atr = calc_atr(code, as_of_date=date_str)

        # 仓位系数来自决策日的大盘档位（进攻 1.0 / 中性 0.5 / 未知 0.5），只作用
        # 在「按仓位上限」这条路径上；下面的现金不足回退绝不能再乘一次 —— 否则
        # 0.5 会被打两次折（变成 0.25），看起来像「中性档只买四分之一仓」。
        # risk_weight 是决策日算好的波动率权重（默认 1.0 = 不加权），同样只乘
        # 这一处；它和 position_scale 一样是「预算系数」而不是新的仓位通道。
        max_by_pct = int(total_assets * self.max_position_pct * position_scale
                         * risk_weight / price / self.lot_size) * self.lot_size
        if self.position_mode == "atr" and entry_atr and entry_atr > 0:
            # 每笔风险 = 总资产 × atr_risk_pct，quantity = 风险额 / ATR（受仓位上限约束）
            risk_amount = total_assets * self.atr_risk_pct
            qty = int(risk_amount / entry_atr / self.lot_size) * self.lot_size
            qty = min(qty, max_by_pct)
        else:
            qty = max_by_pct
        if qty <= 0:
            # 仓位上限的金额买不起一手：记下来，别让它变成「候选可买、仓位没建」
            # 的静默缺口（小额账户上这是主要失败模式）。
            self.lot_size_skips += 1
            return

        amount = price * qty
        commission = max(amount * self.commission_rate, self.commission_min)
        total_cost = amount + commission
        if total_cost > self.cash:
            qty = int(self.cash / price / self.lot_size) * self.lot_size
            if qty <= 0:
                self.cash_skips += 1
                return
            amount = price * qty
            commission = max(amount * self.commission_rate, self.commission_min)
            total_cost = amount + commission
            if total_cost > self.cash:
                self.cash_skips += 1
                return

        self.cash -= total_cost
        # 过路费自证：只累加真正成交的这笔（上面所有提前 return 的路径都还没花钱）。
        # 用订单里记的那个 round 值，保证与 orders 求和严格一致。
        if self.track_costs:
            self.cost_commission += round(commission, 2)
        # 入场时锁定止损线：ATR 模式 = 成本 - N×入场ATR；pct 模式 = 成本×(1-止损比例)
        if self.stop_loss_mode == "atr" and entry_atr and entry_atr > 0:
            stop_line = price - self.atr_stop_multiplier * entry_atr
        else:
            stop_line = price * (1 - self.stop_loss_pct)
            entry_atr = None if self.stop_loss_mode != "atr" else entry_atr
        self.positions[code] = {
            "quantity": qty,
            "cost_price": price,
            "current_price": price,
            "buy_date": date_str,
            "stop_line": round(stop_line, 4),
            "entry_atr": entry_atr if self.stop_loss_mode == "atr" else None,
        }
        if self.trailing_stop_pct is not None:
            # 移动止损的峰值从成本价起算；关闭时这个键不存在（持仓字典与旧
            # 结果逐字节一致，若干测试对精确键表断言）。
            self.positions[code]["high_price"] = price
        order = {
            "date": date_str, "code": code, "action": "买入",
            "price": round(price, 4), "quantity": qty,
            "amount": round(amount, 2), "commission": round(commission, 2),
            "stamp_duty": 0, "score": round(score, 3),
        }
        if entry_atr and self.stop_loss_mode == "atr":
            order["entry_atr"] = entry_atr
            order["stop_line"] = round(stop_line, 4)
        # 记录买入时的技术特征，供 Umpire 裁判训练。
        # 有 eval_result 时必须配同一个 as_of_date（决策日 D），不能拿执行日 D+1
        # 去拼 —— 否则同一行样本里价格指标是 D+1、评分是 D，日期错位。
        try:
            from backend.engine.qbot_strategies import extract_features
            feats = extract_features(code,
                                     as_of_date=(eval_date if eval_result else None) or date_str,
                                     eval_result=eval_result)
            if feats:
                order["features"] = feats
        except Exception:
            pass
        self.orders.append(order)
        # 只有真正成交且确实打了折才计数：被现金不足回退/取不到价挡掉的委托
        # 不该算成「按档位减仓成交」。1.0（进攻档/闸门关闭）永远不计。
        if position_scale != 1.0:
            self.scaled_buys += 1
        # 防御档放宽线的真实成交笔数：只有走到这里的买单才算（上面「取不到价 /
        # 买不起一手 / 现金不足」都在半路 return 了，那些不该算成交）。按 order
        # 上的标记区分，不按成交日重判档位 —— 成交日是 D+1，档位可能已经变了。
        if defense_etf:
            self.defense_etf_fills += 1

    def _close_all_positions(self, date_str: str, reason: str = "回测结束平仓"):
        """按 date_str 收盘价平掉全部持仓，并回写当日 NAV。

        卖出会扣佣金/印花税，所以最后一天的 nav 要按「全部换成现金」重算，
        否则 nav_curve 里还留着按持仓市值算的数、和 cash 对不上。
        """
        if not self.positions:
            return
        from backend.engine.qbot_strategies import get_close_price

        for code in list(self.positions.keys()):
            price = get_close_price(code, date_str)
            if not price or price <= 0:
                continue
            self._execute_sell(code, price, date_str, reason)
            self.positions.pop(code, None)

        if self.nav_curve and self.nav_curve[-1].get("date") == date_str:
            total_assets = self.cash
            nav = total_assets / self.initial_cash if self.initial_cash else 0
            prev_nav = (self.nav_curve[-2]["nav"] if len(self.nav_curve) > 1
                        else self.nav_curve[-1]["nav"])
            self.nav_curve[-1].update({
                "nav": round(nav, 6),
                "total_assets": round(total_assets, 2),
                "daily_return": round((nav - prev_nav) / prev_nav, 6) if prev_nav else 0,
                "cash": round(self.cash, 2),
                "position_count": 0,
            })

    def _execute_sell(self, code: str, price: float, date_str: str, reason: str):
        pos = self.positions.get(code)
        if not pos:
            return
        qty = pos["quantity"]
        amount = price * qty
        commission = max(amount * self.commission_rate, self.commission_min)
        # 印花税按标的类型：ETF/可转债免征，个股 0.05%（统一走 config 口径）
        from backend.config import stamp_duty_rate_for
        stamp_duty = amount * stamp_duty_rate_for(code)
        net = amount - commission - stamp_duty
        self.cash += net
        # 卖出两头都收：佣金（含最低 5 元）+ 印花税（ETF/可转债为 0）。
        # `_close_all_positions` 收尾清仓走的也是这里，所以那笔真花出去的钱同样计入。
        if self.track_costs:
            self.cost_commission += round(commission, 2)
            self.cost_stamp_duty += round(stamp_duty, 2)

        pnl = (price - pos["cost_price"]) * qty - commission - stamp_duty
        self.orders.append({
            "date": date_str, "code": code, "action": "卖出",
            "price": round(price, 4), "quantity": qty,
            "amount": round(amount, 2), "commission": round(commission, 2),
            "stamp_duty": round(stamp_duty, 2), "reason": reason,
            "pnl": round(pnl, 2),
            "hold_days": self._hold_days(pos["buy_date"], date_str),
        })

    def _costs_metrics(self) -> dict:
        """本轮回测的过路费汇总（只在 `track_costs` 开启时被读取）。

        键序固定 commission → stamp_duty → total：下游脚本按顺序读/直接
        `json.dumps` 落盘，顺序变了 diff 会噪声化。三个值都 round 到分，
        `total` 用**已 round 的两个数**相加再 round，避免出现
        `commission + stamp_duty != total` 的分位争议。
        """
        commission = round(self.cost_commission, 2)
        stamp_duty = round(self.cost_stamp_duty, 2)
        return {
            "commission": commission,
            "stamp_duty": stamp_duty,
            "total": round(commission + stamp_duty, 2),
        }

    def _score_of(self, result: dict) -> float:
        """与选股循环同一口径的评分（自定义权重时走 compose_score）。

        `score_weights` 已经体现在 `result["score"]` 上，不再重算；否则同一份
        结果会被 factor_weights 二次加权，消融运行读到的就不是覆盖后的分。
        """
        if self.factor_weights and self.score_weights is None:
            from backend.engine.factor_composer import compose_score
            return compose_score(result.get("signals", []), self.factor_weights)
        return result.get("score", 0.5)

    def _maybe_queue_weakest_replacement(self, date_str: str) -> None:
        """满仓时若池里出现明显更强的标的，排队卖出最弱持仓（次日开盘成交）。

        判定分两步，都用**当日 as_of** 重新评分（不是入场分，也不是最近缓存）：
        1. 全池扫一遍（跳过已持仓、非 6 位代码、evaluable=False），取最高分，
           并且它必须过**当天该候选的买入线**（`_candidate_threshold`：防御档
           宽基/策略 ETF 开关生效时是放宽后的线）—— 否则「买进来也不会买」的
           票没资格换仓；
        2. 每个持仓当日重评分，取最弱（平票按代码升序，保持与选股同一全序）。
        差值 >= replace_weakest_gap 才排队卖出。

        为什么用当日重评分而不是入场分：入场分代表「当时值多少」，持仓拿了
        半年后技术面早变了；用旧分数会永远觉得老仓位「该留着」。
        """
        if len(self.positions) < self.max_stocks:
            return
        best: tuple[str, float] | None = None
        for code in self.universe:
            if code in self.positions:
                continue
            if not code.isdigit() or len(code) != 6:
                continue
            result = self._evaluate_with_cache(code, date_str)
            if not result.get("evaluable", True):
                continue
            score = self._score_of(result)
            # 换仓资格线必须与选股用同一条逐候选阈值：否则防御档 ETF 可能
            # 「选股时够格、换仓时却嫌它不够格」，两条路径对同一只标的给出
            # 相反的判断。这里不计 allowed —— 它只是换仓资格，不是候选入队。
            if score < self._candidate_threshold(code, date_str):
                continue
            if (best is None or score > best[1]
                    or (score == best[1] and code < best[0])):
                best = (code, score)
        if best is None:
            return
        weakest: tuple[str, float] | None = None
        for code in self.positions:
            result = self._evaluate_with_cache(code, date_str)
            if not result.get("evaluable", True):
                continue
            score = self._score_of(result)
            if (weakest is None or score < weakest[1]
                    or (score == weakest[1] and code < weakest[0])):
                weakest = (code, score)
        if weakest is None:
            return
        gap = best[1] - weakest[1]
        if gap < self.replace_weakest_gap:
            return
        self.pending_sells.append({
            "code": weakest[0],
            "reason": (f"替换最弱 差{gap:.3f}"
                       f"（{weakest[1]:.3f}→{best[1]:.3f} {best[0]}）"),
        })
        self.replace_weakest_sells += 1
        logger.debug(
            "[BACKTEST %s] %s 替换最弱 %s(%.3f) ← %s(%.3f) 差 %.3f",
            self.task_id[:8], date_str, weakest[0], weakest[1],
            best[0], best[1], gap,
        )

    def _get_trading_days(self) -> list[str]:
        from backend.engine.qbot_strategies import _bars_cache
        all_dates: set[str] = set()
        for symbol in self.universe:
            cached = _bars_cache.get(symbol)
            if cached and cached[0] is not None:
                df = cached[0]
                if "date" in df.columns:
                    dates = df["date"].astype(str).tolist()
                    all_dates.update(dates)
        sorted_dates = sorted(all_dates)
        return [d for d in sorted_dates if self.start_date <= d <= self.end_date]

    def _empty_days_reason(self) -> str:
        """`_get_trading_days()` 返回空列表时的可操作错误文本。

        同一个空列表背后是三种完全不同的故障，原先统一回「无交易日数据」，
        2026-11-05 那次事故（配置把清单写进 ``codes``、引擎读的 ``universe``
        为空）16 个格子全是同一句话，一个字的线索都没有。这里按
        「先看配置、再看缓存、最后看窗口」的顺序还原现场，每条都带具体数字：

        1. universe 为空 → 大概率是配置键写错（``codes`` / ``code_list``），
           直接列出 ``self.cfg`` 的顶层键名（字典序、最多 8 个），键名放错
           一眼可见；
        2. universe 有、但缓存里一只可用帧都没有（无键 / 帧为 None）→
           prefetch 没取到数据，问题在 bar_store/日线库或取数链路；
        3. 帧在、但所有帧的日期都落在回测窗口外（或帧根本没有 date 列）→
           数据覆盖不足，并给出缓存实际覆盖的区间与不同日期数。

        只读诊断，不修改任何状态；调用点只有 run() 的空交易日分支。
        """
        from backend.engine.qbot_strategies import _bars_cache

        if not self.universe:
            keys = sorted({str(k) for k in self.cfg})[:8]
            return (f"universe 为空：请检查配置键 universe（不是 codes/code_list），"
                    f"当前配置键：{keys}")

        loaded = 0          # 缓存里有帧（且不是 None）的标的数
        with_date_col = 0   # 帧里能读到 date 列的标的数
        all_dates: set[str] = set()
        for symbol in self.universe:
            cached = _bars_cache.get(symbol)
            if not cached or cached[0] is None:
                continue
            loaded += 1
            df = cached[0]
            # 与 _get_trading_days 同口径：只认 "date" 列；没有列的帧不贡献日历。
            if "date" not in getattr(df, "columns", ()):
                continue
            with_date_col += 1
            all_dates.update(df["date"].astype(str).tolist())

        if loaded == 0:
            text = (f"universe={len(self.universe)} 只，但 K 线缓存为空："
                    f"prefetch 没有取到数据（检查 bar_store/日线库）")
            # 只在这一态追加：缓存不空（帧在、只是日期不在窗口内）与可写集合
            # 都不是「拒写导致预取落空」，多一句提示只会让人查错方向。
            return text + self._snapshot_readonly_hint()

        if all_dates:
            ordered = sorted(all_dates)
            coverage = (f"缓存覆盖 {ordered[0]}..{ordered[-1]}，"
                        f"共 {len(ordered)} 个不同日期")
        elif with_date_col:
            coverage = "帧 date 列为空，无法确定覆盖区间"
        else:
            coverage = "帧无 date 列，无法确定覆盖区间"
        return (f"K 线已加载 {loaded} 只，窗口 "
                f"[{self.start_date}, {self.end_date}] 内无交易日（{coverage}）")

    # 追加提示必须仍然读得下去：集合名来自环境变量（可能很长 / 带空白），
    # 而原报错本身就在一行里。两个上限一起保证「附加 ≤200 字符、不起换行」。
    _SNAPSHOT_HINT_MAX_CHARS = 200
    _SNAPSHOT_COLL_MAX_CHARS = 48

    def _snapshot_readonly_hint(self) -> str:
        """缓存为空且本进程的集合不可写时，返回一句补救提示；否则空串。

        背景（2026-11-20 实测）：`bar_store.save_bars()` 对非线上集合
        （`QUANT_BARS_COLLECTION=daily_bars_frozen` 这类实验快照）默认整批拒写
        并返回 0。于是 prefetch 明明取到了帧，却一行都没落库，`_bars_cache`
        为空，`run()` 直接 `status="error"`。fail-closed 的方向是对的，但原文本
        只说「检查 bar_store/日线库」——库是好的，正确动作是加 `--bars-offline`
        （只读离线模式），或显式 `QUANT_BARS_ALLOW_SNAPSHOT_WRITE=1` 放行写入。

        只做旁路探测，不改变任何原有语义：
        - import 失败 / `write_allowed()` 抛异常 → 按「可写」处理，返回空串；
        - 拿不到 `COLL` → 只写「当前集合」，不编造集合名；
        - 调用点只有 `_empty_days_reason()` 的「缓存为空」分支，「不可写但缓存
          不空」「可写但缓存为空」都不追加。

        副作用：`write_allowed()` 首次调用会打一条 WARNING（每进程一次），与
        `save_bars()` 里那条同源，只是提前到诊断时刻。
        """
        try:
            from backend.engine import bar_store

            if bar_store.write_allowed():
                return ""
            coll = str(getattr(bar_store, "COLL", "") or "")
            env_key = str(getattr(bar_store, "ALLOW_SNAPSHOT_WRITE_ENV", "") or
                          "QUANT_BARS_ALLOW_SNAPSHOT_WRITE")
        except Exception:
            # 探测失败按「可写」处理：宁可少一句提示，也不要凭空造一个建议。
            return ""
        coll = " ".join(coll.split())          # 压掉换行/空白，保证仍是单行
        if len(coll) > self._SNAPSHOT_COLL_MAX_CHARS:
            coll = coll[:self._SNAPSHOT_COLL_MAX_CHARS] + "…"
        target = f"当前集合 {coll} " if coll else "当前集合"
        hint = (f"（{target}是实验快照，默认只读；"
                f"请加 --bars-offline，或设 {env_key}=1）")
        return hint[:self._SNAPSHOT_HINT_MAX_CHARS]

    def _hold_days(self, buy_date: str, sell_date: str) -> int:
        try:
            d1 = datetime.strptime(buy_date, "%Y-%m-%d")
            d2 = datetime.strptime(sell_date, "%Y-%m-%d")
            return (d2 - d1).days
        except Exception:
            return 0

    def _data_snapshot(self) -> dict | None:
        """记录这轮回测读到的**窗口内**日线数据版本（只读、最多查一次、失败返回 None）。

        为什么需要它：2026-11-04 15:25 那次全量日线刷新重写了约 32 万条文档，
        同一窗口的同一条命令因此从 `+16.51%` 跑到 `+8.24%` —— 两次都「算对了」，
        差的是数据版本。回测读数不带数据快照，事后就无法回答「这个数是什么时候的
        库算出来的」，也没法判断两次对比是否同源。

        `max_updated_at` 是窗口内文档的最新写入时间（最贴近「数据版本」的代理量），
        `docs` 是窗口内文档总数（能看出有没有被大批删改）。

        为什么是窗口内而不是全历史：查全历史时 `max(updated_at)` 是一个**全局**
        游标 —— 2026-11-05 16:11 的定时任务刷新了 11-02..04 的日线（与实验窗口
        无关），所有回测的 `data_snapshot` 跟着一起变，「同一份数据跑两遍、前后
        快照相同」这个判据当场失效。把 `date` 限制在 `[start_date, end_date]`
        之后，只统计这轮回测真正会读到的文档：**窗口外的写入不改变该快照**，
        窗口内被重写/增删才会变。`scope` 固定为 `"window"`、`window` 回显生效
        区间，事后能确认这轮快照是按什么口径取的。

        空池（universe 无有效代码）不查库，直接返回全零结构：`$in: []` 匹配不到
        任何文档，这是唯一能「确认」的事实，记成 None 反而与「查询失败」混为一谈。

        `sources` / `mixed` 是**来源维度**，为 2026-11-05 恢复事故而加：两次回测
        可以 `max_updated_at` 相同、docs 相同（同一批文档、同一时间戳），但序列的
        数据源在一次恢复里被换过（em 与 sina 的前复权基准不同，混源拼接会造成价格
        跳变），读数照样从 `+9.04%` 跳到 `+16.51%`。时间戳证明不了「来源没换」，
        所以必须在同一个 match 上再 distinct 一次 `src`：

        - `sources`：窗口内出现过的来源，去重、排序后最多 6 个（只保留非空字符串，
          非字符串/空值丢弃）；
        - `mixed`：是否混源 —— 用**全部**去重来源判断（`len > 1`），不受 6 个截断
          影响。0 或 1 个来源为 False。

        失败语义分两层：`distinct` 单独失败只把 `sources`/`mixed` 置 None（其余键
        照旧，整份快照不会退化成 None）；find_one/count 失败仍按原来的语义整份
        None。两种情况都不影响回测本身，也都不写负缓存。
        """
        global _snapshot_db_missing
        if self._data_snapshot_cache is not None:
            return self._data_snapshot_cache
        codes = [str(c).strip() for c in self.universe if str(c).strip()]
        if not codes:
            snapshot = {
                "max_updated_at": None,
                "docs": 0,
                "codes": 0,
                "window": {"start": self.start_date, "end": self.end_date},
                "scope": "window",
                # 空池没有任何文档，来源自然也是空的；这两个键不回退成 None，
                # 免得与「distinct 查询失败」混为一谈。
                "sources": [],
                "mixed": False,
            }
            self._data_snapshot_cache = snapshot
            return snapshot
        if _snapshot_db_missing:
            return None
        # 窗口条件与 find_one / count_documents / distinct 共用同一份 match，避免口径
        # 漂移：daily_bars 的 date 是 "YYYY-MM-DD" 字符串，直接按字符串范围比较即可。
        match = {
            "code": {"$in": codes},
            "date": {"$gte": self.start_date, "$lte": self.end_date},
        }
        try:
            from backend.engine import bar_store

            coll = bar_store._coll()
            if coll is None:
                # 进程内记住「没有库」：get_db() 每次都要走 5s 的 serverSelection
                # 超时，而回测单测通常会建几十个引擎。只在真实不可用时记一次。
                _snapshot_db_missing = True
                self._data_snapshot_cache = None
                return None
            latest = coll.find_one(
                match,
                {"updated_at": 1, "_id": 0},
                sort=[("updated_at", -1)],
            )
            total = coll.count_documents(match)
            snapshot = {
                "max_updated_at": (latest or {}).get("updated_at"),
                "docs": int(total),
                "codes": len(codes),
                "window": {"start": self.start_date, "end": self.end_date},
                "scope": "window",
            }
            # 来源维度（两个键分开取、分开降级，语义不同）：
            # - `sources`：窗口内出现过的全部来源（展示用，最多 6 个）。多来源
            #   本身**不代表有问题**——277 只单源标的里本来就 em/tx 混着。
            # - `mixed`：窗口内**同一只代码**是否出现过多个来源。只有这一种才是
            #   2026-11-05 事故的形态（同一序列被两个源拼接、价格在切换点跳变）。
            #   所以它必须按 code 分组算，不能拿窗口级 distinct 直接 `len > 1`：
            #   否则「每只都单源、但不同标的用不同源」会被误报成混源。
            try:
                raw_sources = coll.distinct("src", match)
                all_sources = sorted({
                    value.strip()
                    for value in (raw_sources or [])
                    if isinstance(value, str) and value.strip()
                })
                snapshot["sources"] = all_sources[:6]   # 展示用，最多 6 个
            except Exception:  # noqa: BLE001 - 来源维度是附加信息
                snapshot["sources"] = None
            try:
                snapshot["mixed"] = self._has_mixed_sources(coll, match)
            except Exception:  # noqa: BLE001 - 算不出来就是 unknown，不能猜 True
                snapshot["mixed"] = None
        except Exception:  # noqa: BLE001 - 快照只是旁路信息
            snapshot = None
        self._data_snapshot_cache = snapshot
        return snapshot

    @staticmethod
    def _has_mixed_sources(coll, match) -> bool:
        """窗口内是否存在「同一只代码有多个来源」的序列。

        用一次聚合按 code 分组、取 `src` 集合，命中第一个就停（`$limit 1`）。
        不能退化成「窗口内 distinct 出多个 src」：单源标的之间本来就 em/tx 混用，
        那样会把干净的池子判成混源（2026-11-05 实测：40 只全是单源，窗口级
        distinct 却是 `['em','tx']`）。
        """
        pipeline = [
            {"$match": match},
            {"$group": {"_id": "$code", "sources": {"$addToSet": "$src"}}},
            {"$match": {"$expr": {"$gt": [{"$size": "$sources"}, 1]}}},
            {"$limit": 1},
        ]
        return bool(list(coll.aggregate(pipeline)))

    def _build_result(self, status: str, error: str | None = None) -> dict:
        # 出错/空曲线也要把已算出的分数落盘：一格跑到一半失败，前面几百天的
        # 计算不该白扔。flush 是幂等的（排队清空后再调是空操作）。
        if getattr(self, "score_cache", None) is not None and self.score_cache.enabled:
            self.score_cache.flush()
        metrics = self._calc_metrics() if status == "done" else {}
        # 这两个字段与 status 无关地挂上：错误/空曲线时 metrics 是 {}，前端读
        # metrics.skipped_no_data 不会因为缺键而显示空白，也不用再判 status。
        metrics["skipped_no_data"] = self.skipped_no_data
        # 预取覆盖情况：只有真跑过预取才挂这个键（空字典 = 没跑过，不加键，
        # 既有测试对 metrics 键集做过精确断言）。missing_count>0 的含义是
        # 「这批标的本次没进缓存 → 下游按数据不足跳过 → 候选数偏少」，是判断
        # 一格读数是否被污染的唯一线索，所以 missing 列表（最多 50 个）也带出来。
        if self.prefetch_stats:
            metrics["prefetch"] = dict(self.prefetch_stats)
        # 成交价取不到而跳过的委托（卖出会顺延到下一交易日，买入直接作废）。
        # 宁可少成交一笔，也不能用上一窗口帧尾的价格冒充成交价。
        metrics["skipped_no_price"] = self.skipped_no_price
        metrics["exit_reasons"] = self._count_exit_reasons()
        # 数据版本：同一份参数换一版日线就可能跑出不同的收益，读数必须能追溯。
        metrics["data_snapshot"] = self._data_snapshot()
        # 排序对照开关的种子：关闭时是 None。回显它才能事后核对「这轮到底是
        # 按分排序还是随机排序、用的是哪个种子」—— 只看 orders 分不出来，而
        # 同一个种子必须能复现同一批买入标的。error 路径也挂上（metrics 此时
        # 没有 _calc_metrics 的键，这个键不能跟着丢）。
        metrics["selection_random_seed"] = self.selection_random_seed
        # 排名模式（无条件回显，与 status/record_candidates 无关）：
        # - selection_rank = 实际生效的模式（score/reverse/random/rel20/lowvol）；
        # - selection_rank_requested = 原始请求（去首尾空白的字符串）。缺失时
        #   等于生效值；请求 random 但没种子时这里是 "random"、生效值是
        #   "score" —— 两个键一起看就能发现「配置没按预期生效」。
        metrics["selection_rank"] = self.selection_rank
        metrics["selection_rank_requested"] = self.selection_rank_requested
        # 选股粗筛：只在真的设置时落键（默认关闭时不加键，既有 metrics 键表
        # 逐字节不变 —— 若干测试对精确键集做过断言）。None = 不过滤，等价于
        # 改动前；error / 空曲线路径也回显，事后能分清「配错了」和「没配」。
        if self.selection_prefilter_top is not None:
            metrics["selection_prefilter_top"] = self.selection_prefilter_top
        # 混合排序系数：只在 volblend 模式下落键（其它模式的 λ 不参与计算，
        # 落键会让「同样曲线、不同键表」看起来像两组配置）。
        if self.selection_rank == "volblend":
            metrics["selection_vol_penalty"] = self.selection_vol_penalty
        # 同类资产配额（无条件回显，与 status 无关）：只看 orders 分不出「这轮
        # 是不是被配额限制过」—— 不限和「K 大于候选数」成交完全一样。
        # max_etf_picks = 实际生效的 K（None = 不限）；
        # max_etf_picks_requested = 原始请求（去首尾空白的字符串，缺失为 None），
        # 配错时（"abc"/nan/True）这里能看出来。error 路径也要有。
        metrics["max_etf_picks"] = self.max_etf_picks
        metrics["max_etf_picks_requested"] = self.max_etf_picks_requested
        # 大盘闸门：只在开关打开时回显（关闭时不加键，既有 metrics 逐字节不变——
        # 若干测试对精确键表断言）。done 路径已由 `_calc_metrics` 挂过，这里兜底
        # error / 空曲线路径：跑失败了也得看出闸门到底开没开、错了几次。
        if self.market_regime and "market_regime" not in metrics:
            metrics["market_regime"] = self._market_regime_metrics()
        # 防御档 ETF 放宽线：与 market_regime 同一兜底口径 —— done 路径已在
        # _calc_metrics 里挂过（"not in" 防重），error/空 metrics 分支在这里补，
        # 保证「开了开关就一定看得到读数」，而不是只在成功回测里可见。
        if (self.defense_etf_min_score is not None
                and "defense_etf" not in metrics):
            metrics["defense_etf"] = self._defense_etf_metrics()
        # 闸门回填：只在开关打开时回显（done 路径已由 `_calc_metrics` 挂过，
        # 这里兜底 error / 空曲线路径；关闭时不加键，既有 metrics 键表逐字节
        # 不变）。位置紧跟 market_regime / defense_etf —— 读的是同一条闸门链路。
        if self.gate_backfill and "gate_backfill" not in metrics:
            metrics["gate_backfill"] = self._gate_backfill_metrics()
        # 入场波动过滤：与上面两个开关同一兜底口径 —— done 路径已在
        # `_calc_metrics` 挂过（"not in" 防重），error / 空曲线/ `_calc_metrics`
        # 提前 return {} 的分支在这里补，保证「开了开关就一定看得到读数」。
        # 关闭时不加键，默认路径的 metrics 键表与顺序逐字节不变。
        if self.max_entry_vol is not None and "entry_vol" not in metrics:
            metrics["entry_vol"] = self._entry_vol_metrics()
        # 盘中成交模型：同样只在开关打开时回显。done 路径已由 `_calc_metrics`
        # 挂过，这里兜底 error / 空曲线路径 —— 跑失败了也得能看出开关开没开，
        # 以及到底有几笔是按盘中口径成交的。关闭时不加键（精确键表断言）。
        if self.intraday_stops and "intraday_stops" not in metrics:
            metrics["intraday_stops"] = self._intraday_stops_metrics()
        # 移动止损：只在开启时出现（done / error / 空曲线三条路径都要能看出
        # 开关开没开、回撤线设成多少、实际卖出几笔）。
        if self.trailing_stop_pct is not None and "trailing_stop" not in metrics:
            metrics["trailing_stop"] = self._trailing_stop_metrics()
        # 暂停离场：只在配置了档位时出现（error / 空曲线路径兜底）。
        if self.hold_mode_regimes and "hold_mode" not in metrics:
            metrics["hold_mode"] = self._hold_mode_metrics()
        # 买不起一手的候选：只在开关打开时出现（记录被跳过的次数，
        # 与 lot_size_skips 对照读 —— 后者是「真到了下单才发现买不起」）。
        if self.skip_unaffordable and "unaffordable_skips" not in metrics:
            metrics["unaffordable_skips"] = int(self.unaffordable_skips)
        # 行业 ETF 配额：同上，只在设了上限时出现（error / 空曲线路径兜底）。
        if self.max_sector_etf is not None and "max_sector_etf" not in metrics:
            metrics.update(self._sector_etf_metrics())
        # 常量仓位系数：只在启用时回显（done 路径已由 `_calc_metrics` 挂过，
        # 这里兜底 error / 空曲线路径 —— 与 `_calc_metrics` 用同一个条件；
        # 默认 1.0 时键表与改动前逐字节一致，若干测试对精确键表断言）。
        if self.position_scale != 1.0 and "position_scale" not in metrics:
            metrics["position_scale"] = self.position_scale
        # 波动率倒数加权：只在 inverse_vol 时回显（done 路径已由 `_calc_metrics`
        # 挂过，这里兜底 error / 空曲线路径 —— 与 `_calc_metrics` 用同一个条件；
        # equal_cash 时键表与改动前逐字节一致，若干测试对精确键表断言）。
        if (self.position_sizing == "inverse_vol"
                and "position_sizing" not in metrics):
            metrics["position_sizing"] = self._position_sizing_metrics()
        # 目标仓位补位：同上兜底 error / 空曲线路径（`_calc_metrics` 在空曲线时
        # 整块 return {}，那时这条通道的读数只能在这里补）。形状与 done 路径
        # 完全一致，`exposure_avg` 仍是同一套算法（无 nav_curve 时为 None）。
        if self.target_invested is not None and "target_invested" not in metrics:
            metrics["target_invested"] = self._topup_metrics()
        # 过路费自证：`_calc_metrics` 在空曲线时整块 return {}，error / 无成交
        # 路径的读数只能在这里补；形状与 done 路径完全一致（全 0 也照挂）。
        if self.track_costs and "costs" not in metrics:
            metrics["costs"] = self._costs_metrics()
        # 替换最弱持仓：只在开启时回显（关闭时不加键，既有 metrics 逐字节
        # 不变 —— 若干测试对精确键表断言）。sells = 真正排队卖出的笔数，
        # 不等于检查次数：多数检查日差值不够就什么都不做。
        if self.replace_weakest_gap > 0:
            metrics["replace_weakest"] = {
                "gap": self.replace_weakest_gap,
                "check_days": self.replace_check_days,
                "sells": self.replace_weakest_sells,
            }
        if self.record_candidates:
            # 日期升序：run() 本来就按交易日升序推进，这里再排一次是为了让
            # 「直接调用 _simulate_day」拼出来的顺序也稳定，且不原地改动累积
            # 列表。关闭时不加这个键，既有 metrics 逐字节不变。
            metrics["candidate_days"] = sorted(
                self.candidate_days, key=lambda d: d["date"])
            # 四态计数（四个键恒在、含 0），与 candidate_days 同源：
            # 各键之和恒等于 len(candidate_days)。窗口里「没信号」多少天、
            # 「过线了但没槽位/配额」多少天，看这一行就够，不用逐日翻。
            counts = {reason: 0 for reason in _CANDIDATE_REASONS}
            for day in self.candidate_days:
                counts[day["reason"]] += 1
            metrics["candidate_reasons"] = counts
        return {
            "task_id": self.task_id,
            "status": status,
            "error": error,
            "config": self.cfg,
            "nav_curve": self.nav_curve,
            "orders": self.orders,
            "metrics": metrics,
            "created_at": datetime.now().isoformat(),
        }

    def _count_exit_reasons(self) -> dict[str, int]:
        """按触发原因统计卖出笔数。

        卖出单的 `reason` 是给人看的一句话（"止损(ATR) -8.3%，线 ¥9.20"），
        逐字统计会把每一笔都变成独立键，回答不了「这轮回撤主要是止损打出来的
        还是到期平仓」。所以只取原因前缀当桶；没写原因的旧单归到 "unknown"。
        """
        counts: dict[str, int] = {}
        # 前缀顺序即匹配优先级：到期换仓必须排在「回测结束平仓」之前，否则
        # 一旦哪天给结束平仓的原因改写成带「到期」字样就会被错归，且新原因
        # 没有桶时会掉进 unknown。新增原因时只往这里加，不要改已有标签。
        labels = ("止损", "移动止损", "止盈", "到期换仓", "浮亏到期", "替换最弱", "回测结束平仓")
        for order in self.orders:
            if order.get("action") != "卖出":
                continue
            raw = order.get("exit_reason") or order.get("reason") or order.get("note")
            reason = str(raw).strip() if raw else ""
            bucket = "unknown"
            for label in labels:
                if reason.startswith(label):
                    bucket = label
                    break
            counts[bucket] = counts.get(bucket, 0) + 1
        return counts

    def _calc_metrics(self) -> dict:
        """汇总回测指标。

        口径说明（这些数支撑了仓库里所有回测结论，改口径等于改结论，故逐条写死）：

        - `sharpe`：用**全部**交易日收益（含空仓的 0 收益日）计算，标准差用
          样本标准差（ddof=1，除以 n-1），无风险利率按 0 处理，再乘 sqrt(252)
          年化。观测数 n < 2 或 std == 0 时记 0。剔除 0 收益日会把空仓期从分母
          里抹掉——均值被抬高、标准差被压低，Sharpe 系统性偏高，而且策略越常
          空仓越占便宜（"不交易"反而成了提高 Sharpe 的手段）。
        - `profit_factor`：**总盈利 / 总亏损** = sum(盈利单 pnl) / abs(sum(亏损单
          pnl))，即教科书口径。它不是盈亏比（平均盈利/平均亏损）：一笔巨亏配
          十笔小赢时，盈亏比只看"单笔多大"，总盈亏比才回答"这套交易整体赚不赚"。
          无亏损单时记 `inf`（`round(inf, 2)` 仍是 inf），无盈利单时记 0。
        - `win_rate`：wins / (wins + losses)，保本离场（pnl == 0）单列为
          `breakeven_trades`，既不算赢也不算输。
        - `annual_return`：窗口 <= 10 个交易日时不做年化、直接返回总收益——短窗口
          不做年化，避免把一周的收益放大成天文数字；<= 1 天记 0（一天谈不上年化）。
        """
        if not self.nav_curve:
            return {}

        final_nav = self.nav_curve[-1]["nav"]
        total_return = final_nav - 1.0
        total_assets = self.nav_curve[-1]["total_assets"]

        days = len(self.nav_curve)
        if days <= 1:
            # 只有一天：既没有波动也没有可年化的区间，硬套 252 倍只会把
            # 一个 ±10% 放大成毫无意义的数字，直接记 0。
            annual_return = 0.0
        elif days <= 10:
            annual_return = total_return
        else:
            annual_return = (1 + total_return) ** (252 / days) - 1

        navs = [p["nav"] for p in self.nav_curve]
        peak = navs[0]
        max_dd = 0.0
        for n in navs:
            if n > peak:
                peak = n
            dd = (peak - n) / peak if peak > 0 else 0
            if dd > max_dd:
                max_dd = dd

        # 全部日收益，**不剔除** 0：空仓日也是策略的一部分（不承担风险、也不
        # 赚钱），把它们从分母里删掉等于只统计"有仓位的那几天"——均值被抬高、
        # 离散度被压低，Sharpe 系统性偏高，而且越常空仓越占便宜。
        returns = [p.get("daily_return", 0) for p in self.nav_curve]
        n_obs = len(returns)
        sharpe = 0.0
        if n_obs >= 2:
            avg_r = sum(returns) / n_obs
            # 样本标准差：ddof=1，除以 n-1
            var_r = sum((r - avg_r) ** 2 for r in returns) / (n_obs - 1)
            std_r = var_r ** 0.5
            if std_r > 0:
                # 无风险利率按 0 处理（不扣 rf）
                sharpe = avg_r / std_r * math.sqrt(252)

        sell_orders = [o for o in self.orders if o["action"] == "卖出"]
        wins = [o for o in sell_orders if o.get("pnl", 0) > 0]
        losses = [o for o in sell_orders if o.get("pnl", 0) < 0]
        # 保本离场（pnl == 0，手续费刚好打平也算）单列：算进亏损会凭空压低胜率，
        # 算进盈利又不符合事实——它既没赚也没赔。
        breakevens = [o for o in sell_orders if o.get("pnl", 0) == 0]
        decided = len(wins) + len(losses)
        win_rate = len(wins) / decided if decided else 0
        # 教科书口径：总盈利 / 总亏损（不是平均盈利 / 平均亏损）
        gross_profit = sum(o.get("pnl", 0) for o in wins)
        gross_loss = abs(sum(o.get("pnl", 0) for o in losses))
        if gross_loss > 0:
            profit_factor = gross_profit / gross_loss
        elif gross_profit > 0:
            # 一笔亏损都没有：分母为 0，数学上是 +inf；round(inf, 2) 仍是 inf，
            # 写文件时由上层（backtest_sweep）决定怎么序列化。
            profit_factor = float("inf")
        else:
            # 没有任何盈利单（含全保本、一单都没卖）：0 而不是 inf
            profit_factor = 0.0

        metrics = {
            "total_return": round(total_return * 100, 2),
            "annual_return": round(annual_return * 100, 2),
            "max_drawdown": round(max_dd * 100, 2),
            "sharpe": round(sharpe, 3),
            "win_rate": round(win_rate * 100, 1),
            "profit_factor": round(profit_factor, 2),
            "total_trades": len(sell_orders),
            # 保本笔数紧跟在 total_trades 后面：三个互斥桶（win/loss/breakeven）
            # 放在一起读，才看得出"5 笔卖出 = 2 胜 + 2 负 + 1 平"。
            "breakeven_trades": len(breakevens),
            "total_days": days,
            "final_assets": round(total_assets, 2),
            "avg_hold_days": round(
                sum(o.get("hold_days", 0) for o in sell_orders) / len(sell_orders), 1
            ) if sell_orders else 0,
            **self._benchmark_metrics(round(total_return * 100, 2)),
        }
        # 大盘闸门快照：只在开关打开时加键。关闭时既不算、也不挂键 —— 既有
        # metrics 的键表与数值逐字节不变。
        if self.market_regime:
            metrics["market_regime"] = self._market_regime_metrics()
        # 防御档 ETF 放宽线：同样只在开关打开时加键。关闭时选股路径连档位都
        # 不问，这里也不挂全零结构（既有 metrics 的键表逐字节不变）。
        if self.defense_etf_min_score is not None:
            metrics["defense_etf"] = self._defense_etf_metrics()
        # 闸门回填：只在开关打开时加键（默认关闭，键表逐字节不变）。位置紧跟
        # market_regime / defense_etf —— 三个读数看的是同一条闸门链路。
        if self.gate_backfill:
            metrics["gate_backfill"] = self._gate_backfill_metrics()
        # 入场波动过滤：只在开关打开时加键（默认 None = 关闭，键表逐字节不变）。
        # 位置紧跟闸门回填 —— 两者都是「过线之后、入队之前」的候选筛选读数。
        if self.max_entry_vol is not None:
            metrics["entry_vol"] = self._entry_vol_metrics()
        # 盘中成交模型：同样只在开关打开时加键。关闭时 orders 里一笔「（盘中）」
        # 都不会有、计数器恒为 0，这里再挂一个全零结构只会污染既有 metrics 键表
        # （若干测试对精确键表断言）。
        if self.intraday_stops:
            metrics["intraday_stops"] = self._intraday_stops_metrics()
        # 移动止损：同上，只在开启时加键（关闭时持仓里没有 high_price、
        # 固定止盈照旧，键表与改动前一致）。
        if self.trailing_stop_pct is not None:
            metrics["trailing_stop"] = self._trailing_stop_metrics()
        # 暂停离场：只在配置了档位时加键（默认关闭，键表不变）。
        if self.hold_mode_regimes:
            metrics["hold_mode"] = self._hold_mode_metrics()
        if self.skip_unaffordable:
            metrics["unaffordable_skips"] = int(self.unaffordable_skips)
        # 行业 ETF 配额：只在设了上限时加键（默认 None = 不限，键表不变）。
        if self.max_sector_etf is not None:
            metrics.update(self._sector_etf_metrics())
        # 买不起一手的静默缺口：只有真的发生过才加键，否则既有键表不变。
        # 这两个数与 `total_trades` 并排读才看得出「候选可买但不成交」有多大比例。
        if self.lot_size_skips:
            metrics["lot_size_skips"] = int(self.lot_size_skips)
        if self.cash_skips:
            metrics["cash_skips"] = int(self.cash_skips)
        # 常量仓位系数：只在启用时回显（默认 1.0 时键表与改动前逐字节一致）。
        # 浮点原样回显，便于事后核对「这一格到底打了几折」。
        if self.position_scale != 1.0:
            metrics["position_scale"] = self.position_scale
        # 波动率倒数加权：只在 inverse_vol 时加这一个键。位置放在仓位系数之后、
        # 缓存读数之前；equal_cash 时既有键表（含顺序）逐字节不变。
        if self.position_sizing == "inverse_vol":
            metrics["position_sizing"] = self._position_sizing_metrics()
        # 跨进程评分缓存：只在开启时加键。命中率低的格子说明命名空间错了
        # （换过快照/权重），这时候读数仍然正确，只是没省下时间。
        cache_metrics = self.score_cache.metrics() if getattr(self, "score_cache", None) else {}
        if cache_metrics:
            metrics["score_cache"] = cache_metrics
        # 目标仓位补位：只在开启时加键（默认 None = 关闭，既有关键键表一字节不变，
        # 既有测试对 metrics 的精确键表断言全在默认路径上跑）。
        if self.target_invested is not None:
            metrics["target_invested"] = self._topup_metrics()
        # 过路费自证：只在开启时加这一个键，且放在最后 —— 关闭时既有键表
        # （含顺序）一字节不变，精确键表断言全部照旧。
        if self.track_costs:
            metrics["costs"] = self._costs_metrics()
        return metrics

    def _benchmark_metrics(self, strategy_return_pct: float) -> dict:
        """同一窗口的沪深300 收益与超额收益。

        只看策略收益容易误读：2026-01→10 这段沪深300 自己就跌了 15.5%，
        策略跟着跌 15.8% 看起来很差，其实是「追指数」而不是「选股」；
        反过来一个 +30% 的绝对收益也可能只是牛市。把基准放在同一行里，
        才能回答「这段到底有没有超额」。

        窗口对齐校验：`IDX000300` 的库内历史曾经只有 2024-08-06 之后（541 根），
        而策略可以从 2023-11 开始跑 —— 直接拿基准的第一根当起点，会把「2.2 年
        的指数」和「3 年的策略」相减，超额收益整个失真（实测 3 年期被高估 ~7pp）。
        起点/终点与请求窗口相差超过 10 天就判「覆盖不足」，宁可返回 None 也不给
        一个看起来能用的错数。
        """
        empty = {"benchmark_symbol": _BENCHMARK_SYMBOL,
                 "benchmark_return": None, "excess_return": None,
                 "benchmark_window": None, "benchmark_note": None}
        try:
            from backend.engine import bar_store

            rows = bar_store.load_bars(_BENCHMARK_SYMBOL, self.start_date, self.end_date)
            if rows is None or len(rows) < 2:
                return empty
            first_row, last_row = rows.iloc[0], rows.iloc[-1]
            first_date = str(first_row.get("date") or "")
            last_date = str(last_row.get("date") or "")
            gap_start = _days_between(self.start_date, first_date)
            gap_end = _days_between(last_date, self.end_date)
            if gap_start is None or gap_end is None or abs(gap_start) > _BENCHMARK_ALIGN_DAYS:
                note = (f"基准覆盖不足：请求 {self.start_date}，首根 {first_date}"
                        + (f"，末根 {last_date}" if last_date else ""))
                logger.info("[回测基准] %s", note)
                return {**empty, "benchmark_note": note}
            first = float(first_row["close"])
            last = float(last_row["close"])
            if first <= 0:
                return empty
            bench_pct = round((last / first - 1) * 100, 2)
            window = f"{first_date}..{last_date}"
            # 终点缺几天（周末/节假日/库内最后一天不是请求终点）只影响小数位，
            # 但一定要把实际窗口报出来，否则读的人会以为就是请求的那段。
            note = None if gap_end == 0 else f"基准终点取库内最后一根 {last_date}"
            return {
                "benchmark_symbol": _BENCHMARK_SYMBOL,
                "benchmark_return": bench_pct,
                "excess_return": round(strategy_return_pct - bench_pct, 2),
                "benchmark_window": window,
                "benchmark_note": note,
            }
        except Exception as exc:  # 基准缺失不该让回测失败
            logger.debug("回测基准取不到：%s", exc)
            return empty

    def _update_progress(self, pct: int, msg: str):
        self._progress = {"pct": pct, "message": msg}
        if self.task_id in _running_tasks:
            _running_tasks[self.task_id]["progress"] = self._progress
        logger.info(f"[BACKTEST {self.task_id[:8]}] {pct}% {msg}")


def run_backtest_task(config: dict) -> str:
    task_id = uuid.uuid4().hex[:12]
    _running_tasks[task_id] = {
        "status": "running",
        "progress": {"pct": 0, "message": "初始化..."},
        "result": None,
        "config": config,
        "created_at": datetime.now().isoformat(),
    }

    import threading
    def _worker():
        try:
            engine = BacktestEngine(config)
            result = engine.run(task_id)
            _running_tasks[task_id]["status"] = "done"
            _running_tasks[task_id]["result"] = result
            _save_result(result)
        except Exception as e:
            logger.error(f"回测任务 {task_id} 失败: {e}", exc_info=True)
            _running_tasks[task_id]["status"] = "error"
            _running_tasks[task_id]["result"] = {
                "task_id": task_id, "status": "error", "error": str(e),
            }

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    return task_id


def get_task_status(task_id: str) -> dict | None:
    return _running_tasks.get(task_id)


def get_backtest_history(limit: int = 20) -> list[dict]:
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return []
        docs = list(
            db["backtest_results"]
            .find({"status": "done"}, {"nav_curve": 0, "orders": 0})
            .sort("created_at", -1)
            .limit(limit)
        )
        for d in docs:
            d["_id"] = str(d["_id"])
        return docs
    except Exception as e:
        logger.error(f"读取回测历史失败: {e}")
        return []


def get_backtest_result(task_id: str) -> dict | None:
    task = _running_tasks.get(task_id)
    if task and task.get("result"):
        return task["result"]
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return None
        doc = db["backtest_results"].find_one({"task_id": task_id})
        if doc:
            doc["_id"] = str(doc["_id"])
        return doc
    except Exception:
        return None


def _save_result(result: dict):
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return
        db["backtest_results"].insert_one(dict(result))
        logger.info(f"回测结果已保存: {result.get('task_id')}")
    except Exception as e:
        logger.error(f"保存回测结果失败: {e}")
