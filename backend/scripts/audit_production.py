"""生产体检（只读）：一条命令回答「今天到底能不能买」。

为什么要有这个脚本
------------------
第 7 轮解读发现：过去 17 个有档位记录的交易日，按现行规则**一个买点都产生
不了** —— 防御档只放行宽基/策略 ETF，而宽基从未进过前 15；即便进了，1,179
元预算也只买得起股价 <=11.79 的票。这个结论当时是靠人肉翻 5 个临时脚本拼
出来的，下次行情变化还得再翻一遍。这里把同一组问题固化成一条命令：

    python -m backend.scripts.audit_production --days 30
    python -m backend.scripts.audit_production --days 30 --json

设计约束
--------
- **只读**：只 ``find`` / ``aggregate``，不写库、不下单、不发邮件；
- **零业务 import**：模块顶层只有标准库。``backend.db`` / ``backend.engine.*``
  / ``backend.mysql_db`` 都在真正取数时才 import —— 没有 Mongo 的机器上也
  能 ``import backend.scripts.audit_production`` 并跑纯函数单测；
- **不算收益率**：所有金额一律「元」、两位小数；不混百分比。回撤字段来自
  market_regime，已经是百分数（16.06 表示 16.06%），字段名带 ``_pct``。
- **会喊「机器没在干活」**：除上面几项指标外，还把「影子超额落后被动篮子」
  （按窗口取阈值，见 :data:`SHADOW_EXCESS_WARN_PP_BY_WINDOW`）、「净值覆盖不足，
  超额不可信」、「净值序列中间缺口」和「净值序列过短/停更」写进 ``warnings``。
  缺口按交易日历数：只查行数与最新一天时，一个「隔天跑一次」的坏状态可以永远
  新鲜、永远有缺口。
  影子计算或净值读取失败本身也算一条告警（``影子：计算失败（ExcType）`` /
  ``净值：读取失败（ExcType）``）—— 「这项没做成」不能静默成「这项没问题」。
  ``--no-shadow`` 可跳过影子计算（离线快跑），``--equity-days`` 调净值回看行数。
- **看得见「分析器整月没干活」**：``signals`` 里的「分析异常」占位行单列一行
  （``分析失败：近 7 天 N/M（x%）``，见 :func:`summarize_failures`）。只在这 N
  天窗口里确实有失败行时才出现 —— 0 失败不写 0.0%，免得把「窗口里没有样本」
  读成「分析一切正常」。
- **看得见「今天深析给了谁」**：``signals`` 里 ``analysis_kind == "deep"`` 的
  行单列一行（``深析：今日 N 只（策略 random｜688772、…）``，见
  :func:`summarize_deep_slot`）。只在当天确实有深析行时才出现；策略取
  ``analysis.deep_slot_strategy``，未知值不往报表上搬。
- **看得见「深析连着多天空转」**：配置开了、代码上了，但深析路径一次没被走到
  时，前面那行永远是空的 —— 报表读起来像「没什么可深析」，实际是「深析没跑」。
  这里按台账里**出现过**的日子倒着数连续空转天数，攒够
  :data:`DEEP_DORMANT_MIN_DAYS` 天就在末尾补一行（``深析空转：已连续 N 天 0 次
  （跳过闸门：无可执行候选）``，见 :func:`summarize_deep_dormant`）。没跑批的
  日子（周末/节假日/停更）既不打断也不计数 —— 深析是「跟着批次走」的路径，
  空档不该算成空转。
- **看得见「刷新路径漏掉了谁」**：``report["staleness"]`` 带滞后分布三键
  （``lag_median`` / ``lag_p90`` / ``lag_max``）时，按 ``lag_max > LAG_WARN_DAYS``
  （10 个交易日 ≈ 两周没轮到）出一行「日线滞后」并进 ``warnings``；三键缺席
  （老库降级）时退回陈旧率比例口径，只展示、不告警 —— 二值统计在轮换下恒在
  六成上下，天天报等于没有告警。

退出码
------
0 = 全绿；1 = 有 warning；2 = 参数错误 / 连不上库 / 取数失败。
"""

from __future__ import annotations

import argparse
import importlib
import json
import math
import os
import sys
import unicodedata
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

DEFAULT_MAX_POSITION_PCT = 0.20
DEFAULT_SLOTS = 5

# 影子超额落后阈值（百分点）：excess <= 阈值就喊一声。取 -5 而不是 0，是因为
# 5 只持仓的抽签离散度本身就有 ±4pp（见 shadow_benchmark.format_line 的区间），
# 阈值贴着 0 会把运气当信号。
#
# 这个常量现在只当**未知窗口的回落值**（以及显式 threshold 读不懂时的兜底）。
SHADOW_EXCESS_WARN_PP = -5.0
# 两个窗口的噪声不是一个量级：776 只池、930 个交易日、65% 仓位折算后，滚动
# 超额的 sd 是 20 日 3.89pp / 60 日 6.55pp。同一个 -5.0pp 落在它们身上分别是
# -1.29σ（几乎不响）与 -0.76σ（经常误响）—— 「同一个数」在两个窗口里说的
# 根本不是同一件事。所以按窗口取 -1.5σ：20 日 -6.0pp、60 日 -10.0pp。
# 表里没有的窗口（例如临时算 45 日）回落到上面那个常量，不猜。
SHADOW_EXCESS_WARN_PP_BY_WINDOW = {20: -6.0, 60: -10.0}
# 净值序列告警门槛：少于 10 行算不出像样的区间收益（首尾两点足以被一笔出入金
# 带偏）；最新一行超过 7 天没更新，说明每日净值落库任务停了。
EQUITY_MIN_ROWS = 10
EQUITY_MAX_STALE_DAYS = 7
# 净值中间缺口门槛：单个交易日缺失按「补记失败」容忍，连续 >=2 个交易日缺失
# 才是「每日落库任务在漏跑」。只看行数与最新一天时，「隔天跑一次」的坏状态
# 可以永远新鲜、永远有缺口 —— 两端都正常不代表中间没断。
EQUITY_GAP_MIN_DAYS = 2
#: 从首行日期起的净值记录覆盖率下限（低于它报「一直在漏」）。
EQUITY_COVERAGE_MIN_RATIO = 0.80
#: 覆盖率告警的最小样本：期望交易日少于此数不判（上线头几天会误报）。
EQUITY_COVERAGE_MIN_DAYS = 5

# 报告里用到的档位名，顺序即展示顺序。
REGIME_NAMES = ("进攻", "中性", "防御")
REGIME_UNKNOWN = "未知"
DEFENSE = "防御"

# 防御档放行的 ETF 类型前缀（与 screener._DEFENSE_ETF_TYPES 同源）。
DEFENSE_ETF_PREFIXES = ("etf_broad", "etf_strategy")

#: 「为什么没买」的兜底文案：读不出明确的拦截原因时就这一句，不猜。
#: 空仓日报要回答「今天为什么一笔都没成交」，原因分不出时也得说人话，
#: 不能留空 —— 留空会被读成「没有问题」。
NO_TRADE_FALLBACK = "为什么没买：今天没有可买标的（原因未细分）"

#: 筛选文档里「不是市场结论、而是数据/流程出了问题」的 ``result_status``。
#: 只收「零候选」失去解释力的状态：``degraded`` 是行情快照整列价格为空的降级
#: 结果（重试 1 次仍不可用），``all_rounds_failed`` 是每一轮都没跑出有效候选。
#: 两者都可能被读成「今天没票达标」，所以要和正常零候选分开喊。
#: ``no_candidates``（所有轮次正常跑完、确实没票）/ ``partial_failed``（部分
#: 轮次失败但结论仍有效）/ ``ok`` 都是流程跑完后的合法结论，不在此列。
SCREENING_ABNORMAL_STATUSES = ("degraded", "all_rounds_failed")

#: 异常态在报表里的中文短标签；未知异常态回落到「异常」，不把英文码搬给用户。
SCREENING_STATUS_LABELS = {"degraded": "行情异常", "all_rounds_failed": "选股失败"}

#: 告警里给 ``result_message`` 留的显示列预算。前缀
#: ``选股异常：2026-11-23 all_rounds_failed（`` 约 46 列，留 48 列给正文，
#: 整行仍在 :data:`LINE_WIDTH` 以内（展示时还会再加 ``"  - "`` 四个字符）。
SCREENING_MESSAGE_WIDTH = 48

#: 信号台账的扫描上限：与日报 ``backend.job_defs._FUNNEL_SIGNAL_SCAN_LIMIT`` 同值。
#: 两处必须看同一段窗口 —— 窗口不同，同一天就会数出两个「候选」数。
FUNNEL_SIGNAL_SCAN_LIMIT = 2000
#: 「主要拒绝理由」归并表：**顺序即优先级**，与日报同一套（那边叫
#: ``_FUNNEL_REJECT_LABELS``）。值是 ``reject_reason`` 文本里要被包含的键；
#: 「其它」没有键，只做兜底 —— 所以它必须留在最后。
FUNNEL_REJECT_LABELS = (
    ("大盘防御", ("大盘防御",)),
    ("单日亏损超限", ("亏损超限",)),
    ("置信度不足", ("置信度",)),
    ("资金不足", ("现金", "资金")),
    ("其它", ()),
)

#: 「分析失败」占位行的 ``reasoning`` 前缀。分析器没配好（端点没设、依赖没装）
#: 时落库的不是一次决策，而是失败留痕：``action=持有``、``confidence=0.0``、
#: ``reasoning="分析异常: …"``。任何按动作 / 置信度分组的统计只要把它当样本，
#: 读数立刻失真 —— 128 条 0 置信度的「持有」足以把置信度分布填满。
FAILURE_PREFIX = "分析异常"
#: 分析失败率的默认回看窗口（自然日，含今天）。
FAILURE_WINDOW_DAYS = 7
#: 深析名额分配策略的合法取值：``top``（按分数取前 N）/ ``random``（在合格候选
#: 里随机抽签）。体检只展示配置了什么，不在这里校验或改写 —— 未知值原样带回并
#: 标成「不知道」，报表因此不会把脏配置当策略印出来。
DEEP_SLOT_STRATEGY_KEYS = ("top", "random")
#: 「深析空转」报警门槛：连续这么多个**台账里出现过**、却一条 deep 行都没有的
#: 日子才出一行。取 3 而不是 1：周末 + 节假日连休两天不跑批是常态，第 3 天还
#: 没有深析行才说明「深析这条路径根本没被走到」。
DEEP_DORMANT_MIN_DAYS = 3
#: 「日线陈旧」的**降级**展示门槛：池子里超过这个比例的股票日线还停在「最新
#: 交易日」之前老远，才在报表末尾出一行。取 0.20 而不是 0：每天都有几只停牌 /
#: 退市 / 刚入池还没补历史的票，个位数比例的陈旧是刷新节奏的正常抖动；天天印
#: 一行只会让人对「陈旧」两个字脱敏，真到六成的时候反而不看了。
#:
#: 只在 ``report["staleness"]`` **没有**滞后分布三键时兜底（老库 / 老夹具）：
#: 二值统计在「最旧优先」轮换下恒在 60% 上下，涨跌只反映轮到了谁，没有信息量。
#: 线上口径已换成 :data:`LAG_WARN_DAYS` + 滞后分布，这个常量留作降级路径。
STALE_RATIO_WARN = 0.20
#: 「日线滞后」的展示 / 告警门槛：最长有股票**连续这么多交易日**没轮到刷新，
#: 才在报表末尾出一行、并进 ``warnings``。取 10 而不是 3：轮换配额下晚一两天
#: 是正常节奏；10 个交易日 ≈ 两周没轮到，说明这只票已经被刷新路径漏掉了，
#: 技术分是在两周前的帧上算出来的 —— 那才是真问题。
#: 严格大于：正好 10 天（两周）仍算「轮得慢」，11 天才出线。
LAG_WARN_DAYS = 10
#: ``report["staleness"]`` 里滞后分布的三个键（单位=交易日）。三个**都**在且
#: 都是非负 int 才走滞后口径；缺一个 / 脏一个就退回比例口径 —— 半套读数比
#: 没有读数更误导（中位 1 天配一个比例口径的尾巴，读的人分不清是哪种统计）。
LAG_KEYS = ("lag_median", "lag_p90", "lag_max")
#: 北京时间固定偏移（项目里不用 tzdata：容器不保证装得上，见 ``job_defs``）。
SHANGHAI = timezone(timedelta(hours=8))


# ── 基础数值工具（纯函数，不碰库）──────────────────────────────────────────

def _num(value: Any) -> float | None:
    """把 JSON/BSON 里的数字转成有限 float；bool、字符串、NaN 一律当「没有」。

    为什么不接受字符串：``screening_results`` 里的 price / score 是落库时的
    数值字段，出现字符串说明数据已经坏了。审计工具若悄悄 ``float("12.3")``，
    坏数据就会被洗成正常读数 —— 「看起来一切正常」正是它要防的事。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    return None


def _round2(value: float) -> float:
    """四舍五入到分（两位小数），避免 ``round(2.675, 2) == 2.67`` 的二进制坑。"""
    scaled = float(value) * 100.0
    if scaled >= 0:
        rounded = math.floor(scaled + 0.5 + 1e-9)
    else:
        rounded = math.ceil(scaled - 0.5 - 1e-9)
    return rounded / 100.0


def _money(value: Any) -> float:
    """金额口径：非数字按 0.00 处理。"""
    number = _num(value)
    return _round2(number) if number is not None else 0.0


def _parse_date(value: Any) -> date | None:
    """把 date/datetime/'YYYY-MM-DD...' 统一成 ``date``；解析不出来返回 None。

    只取前 10 个字符：screener 的 ``date`` 是 ISO 日期，历史文档里也出现过
    ``"2026-11-16 00:00:00"``，用 ``fromisoformat`` 整串解析会直接失败。
    """
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        head = value.strip()[:10]
        try:
            return date.fromisoformat(head)
        except ValueError:
            return None
    return None


def _doc_date(doc: Mapping[str, Any]) -> str | None:
    """文档日期：优先 ``date`` 字段，缺失时退回 ``screened_at``。"""
    for key in ("date", "screened_at"):
        parsed = _parse_date(doc.get(key))
        if parsed is not None:
            return parsed.isoformat()
    return None


def _text(value: Any) -> str | None:
    """非空字符串才算「有值」；空白串按缺失处理。"""
    if isinstance(value, str):
        text = value.strip()
        return text or None
    return None


def _is_defense_etf(candidate: Mapping[str, Any]) -> bool:
    """宽基/策略 ETF：``instrument_type`` 以 etf_broad / etf_strategy 开头。"""
    itype = candidate.get("instrument_type")
    if not isinstance(itype, str):
        return False
    return itype.strip().startswith(DEFENSE_ETF_PREFIXES)


def _tech_score(candidate: Mapping[str, Any]) -> float | None:
    """技术分：``qbot_strategy_score``，bool/字符串/NaN 都不算分。"""
    return _num(candidate.get("qbot_strategy_score"))


def _as_int(value: Any, default: int = 0) -> int:
    number = _num(value)
    if number is None:
        return default
    return int(number)


def _lag_days(block: Any, key: str) -> int | None:
    """读一个滞后天数（``lag_median`` / ``lag_p90`` / ``lag_max``）。

    只有「键在、值是非负 int（JSON 整值 float 也认）」才算读到了；缺失、
    ``None``、bool、字符串、负数、``6.7`` 这类脏值一律 ``None``。

    为什么不直接 ``_as_int(block.get(key))``：``_as_int`` 把缺失 / 脏值都折成
    默认 0，而 0 恰好是最健康的读数（一点不滞后）—— 脏数据会被洗成
    「全池子都新鲜」。这里只借 ``_as_int`` 做最后的 int 化，类型与非负
    校验自己来。调用方拿到 ``None`` 就整块退回比例口径。
    """
    if not isinstance(block, Mapping) or key not in block:
        return None
    value = block[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = _as_int(value, default=-1)
    if number < 0 or number != value:      # 6.7 会被 truncate 成 6：不认
        return None
    return number


def _lag_triplet(block: Any) -> tuple[int, int, int] | None:
    """``(中位, p90, 最长)`` 三个滞后天数；缺一个 / 脏一个 → ``None``。

    「三个都在」是契约：半套读数说明库或夹具只升级了一半，这时该安静地退回
    比例口径，而不是拿缺省 0 凑出一行「中位 0 天」的假读数。
    """
    values = tuple(_lag_days(block, key) for key in LAG_KEYS)
    median, p90, worst = values
    if median is None or p90 is None or worst is None:
        return None
    return median, p90, worst


# ── 公开 API：预算与一手成本 ────────────────────────────────────────────────

def slot_budget(total_assets: float,
                max_position_pct: float = DEFAULT_MAX_POSITION_PCT) -> float:
    """单笔预算（元，两位小数）。

    与风控同口径：总资产 × 单标的上限。总资产是「可用现金 + 持仓市值」，
    不是 ``total_investment``（净投入）—— 后者会把仓位上限算得随盈亏漂移。
    非正输入返回 0.0（负预算没有意义，CLI 那一层也会先拦掉）。
    """
    assets = _num(total_assets)
    pct = _num(max_position_pct)
    if assets is None or pct is None or assets <= 0 or pct <= 0:
        return 0.0
    return _round2(assets * pct)


def max_affordable_price(budget: float, lot: int = 100) -> float:
    """一手买得起的价格上限（两位小数）。

    ``budget / lot`` 四舍五入到分。注意这是「展示上限」：恰好等于这个价格时
    一手成本可能比预算多几分钱，真正的判定始终是 ``candidate_lot_cost <= budget``。
    """
    amount = _num(budget)
    lots = _as_int(lot, default=0)
    if amount is None or amount <= 0 or lots <= 0:
        return 0.0
    return _round2(amount / lots)


def candidate_lot_cost(candidate: dict, lot: int = 100) -> float | None:
    """候选一手成本；price 缺失/非法/<=0 → None。

    返回 None 与返回 0 是两件事：None 表示「这只票没法判断」，0 会被当成
    「免费」，进而错误地算进「买得起」。所以坏价格一律 None。
    """
    if not isinstance(candidate, Mapping):
        return None
    price = _num(candidate.get("price"))
    lots = _as_int(lot, default=0)
    if price is None or price <= 0 or lots <= 0:
        return None
    cost = price * lots
    if not math.isfinite(cost):
        return None
    return _round2(cost)


# ── 公开 API：筛选可执行性 ──────────────────────────────────────────────────

def summarize_screening(docs: list[dict], *, budget: float, buy_line: float = 0.60,
                        defense_line: float = 0.45, lot: int = 100) -> dict:
    """把 screening_results 文档总结成可执行性统计。

    返回：
    {
      "days": int,                       # candidates 为列表的文档数
      "with_regime": int,                # summary.regime 非空的文档数
      "regime_counts": {"进攻": n, "中性": n, "防御": n, "未知": n},
      "affordable_days": int,            # 至少 1 只一手买得起的文档数
      "zero_affordable_days": int,
      "passing_days": int,               # 至少 1 只 tech>=buy_line
      "executable_now": int,             # 非防御 + tech>=buy_line + 买得起
      "executable_affordability_only": int,   # 忽略档位，只看 tech+买得起
      "executable_defense_etf": int,     # 现状 或（防御 + 宽基/策略ETF +
                                         #   tech>=defense_line + 买得起）
      "last_date": str | None,
      "per_day": [ {...}, ... ]          # 每天一行，见下
    }

    per_day 的每行：{"date","regime","n","affordable","passing","broad",
                     "executable_now","executable_affordability_only",
                     "executable_defense_etf"}

    ── 「可执行日」的统计口径（务必按这三档读，不要混用）──────────────────
    1. executable_now（现状）：regime 存在且不是「防御」，并且当天至少一只
       候选 tech >= buy_line 且一手成本 <= budget。它回答「按现行规则，今天
       真的下得了单吗」。
    2. executable_affordability_only（只看钱）：在 1 的基础上去掉档位这一层，
       只问「tech 过线且一手买得起」。它把「规则拦住了」和「钱不够」两种 0
       拆开 —— 两者是同一天可能同时成立的两道锁，但绝不能当成同一个数。
    3. executable_defense_etf（防御放宽）：在 1 的基础上，允许「防御」档买
       etf_broad / etf_strategy，条件是 tech >= defense_line（比 buy_line 松）
       且一手买得起。它回答「如果只给宽基/策略 ETF 开口子，能救回几天」。
       防御日不会同时出现在 1 和 3 里（1 在防御日必为 0）。

    口径边界（别人最容易读错的地方）：
    - 三个数都是「天」不是「只」：一天有 10 只可执行也只记 1 天。per_day 里
      同名字段是 0/1 标记，逐日求和恰好等于顶层计数。
    - regime 缺失/为 None 的文档计入 days、affordable/passing/zero 等计数，
      但不计入 with_regime；三个 executable 一律记 0 —— 「没记录档位」不等于
      「档位允许」。
    - 「未知」档位（regime 字段存在但不是进攻/中性/防御）按非防御处理，与
      market_regime 在数据不足时返回 allow_buy=True 的降级口径一致。
    - 买得起 = candidate_lot_cost(price, lot) <= budget（含等号，按四舍五入到
      分的一手成本比较）；tech 取 qbot_strategy_score，bool/字符串/NaN 不算分。
    - passing 只看 tech >= buy_line，不看买得起；affordable 只看成本，不看
      tech；两者都满足才可能进入 executable_*。
    - candidates 字段是列表的文档都算一天，哪怕列表是空的 —— 「0 候选」本身就是
      最严重的不可执行，不能从报表里消失。
    """
    budget_value = _num(budget)
    budget_value = budget_value if budget_value is not None else 0.0
    buy_value = _num(buy_line)
    defense_value = _num(defense_line)
    buy_value = 0.60 if buy_value is None else buy_value
    defense_value = 0.45 if defense_value is None else defense_value
    lots = _as_int(lot, default=100)
    if lots <= 0:
        lots = 100

    regime_counts = {name: 0 for name in REGIME_NAMES}
    regime_counts[REGIME_UNKNOWN] = 0

    days = 0
    with_regime = 0
    affordable_days = 0
    zero_affordable_days = 0
    passing_days = 0
    executable_now = 0
    executable_affordability_only = 0
    executable_defense_etf = 0
    last_date: str | None = None
    per_day: list[dict] = []

    for doc in docs or []:
        if not isinstance(doc, Mapping):
            continue
        candidates = doc.get("candidates")
        if not isinstance(candidates, list):
            continue                      # 不是选股文档（或字段损坏），不冒充一天

        days += 1
        summary = doc.get("summary")
        summary = summary if isinstance(summary, Mapping) else {}
        regime = _text(summary.get("regime"))
        if regime is not None:
            with_regime += 1
            regime_counts[regime if regime in REGIME_NAMES else REGIME_UNKNOWN] += 1
        else:
            regime_counts[REGIME_UNKNOWN] += 1

        n = affordable = passing = broad = 0
        tech_affordable = False
        defense_etf_pass = False
        for candidate in candidates:
            if not isinstance(candidate, Mapping):
                continue
            n += 1
            cost = candidate_lot_cost(dict(candidate), lots)
            can_afford = cost is not None and cost <= budget_value
            tech = _tech_score(candidate)
            tech_pass = tech is not None and tech >= buy_value
            is_broad = _is_defense_etf(candidate)

            if can_afford:
                affordable += 1
            if tech_pass:
                passing += 1
            if is_broad:
                broad += 1
            if tech_pass and can_afford:
                tech_affordable = True
            if (regime == DEFENSE and is_broad and can_afford
                    and tech is not None and tech >= defense_value):
                defense_etf_pass = True

        if affordable > 0:
            affordable_days += 1
        else:
            zero_affordable_days += 1
        if passing > 0:
            passing_days += 1

        # regime 为 None 时三个 executable 都是 0（见上面的口径边界）。
        day_affordability_only = int(tech_affordable and regime is not None)
        day_now = int(day_affordability_only and regime != DEFENSE)
        day_defense = int(day_now or (regime == DEFENSE and defense_etf_pass))
        executable_affordability_only += day_affordability_only
        executable_now += day_now
        executable_defense_etf += day_defense

        day_date = _doc_date(doc)
        if day_date is not None and (last_date is None or day_date > last_date):
            last_date = day_date
        per_day.append({
            "date": day_date,
            "regime": regime,
            "n": n,
            "affordable": affordable,
            "passing": passing,
            "broad": broad,
            "executable_now": day_now,
            "executable_affordability_only": day_affordability_only,
            "executable_defense_etf": day_defense,
        })

    # 按日期升序；没有日期的排最后并保持输入顺序（sort 是稳定的）。
    per_day.sort(key=lambda row: (row["date"] is None, row["date"] or ""))

    return {
        "days": days,
        "with_regime": with_regime,
        "regime_counts": regime_counts,
        "affordable_days": affordable_days,
        "zero_affordable_days": zero_affordable_days,
        "passing_days": passing_days,
        "executable_now": executable_now,
        "executable_affordability_only": executable_affordability_only,
        "executable_defense_etf": executable_defense_etf,
        "last_date": last_date,
        "per_day": per_day,
    }


def summarize_screening_status(rows: Any) -> dict | None:
    """最新一份筛选文档的「异常态」视图；正常日 / 没读到文档时返回 ``None``。

    为什么需要它：``result_status="no_candidates"`` 同时表示「市场确实没票」
    和「行情快照整列没有价格，筛完还是零」—— 后者是数据坏了，落库却和前者
    同码，盘前任务照常 ``skipped``、日报照常 ``succeeded``，整件事完全静默。
    这里只把「最新一份不是市场结论」提出来，正常日一个字段都不多。

    只认 :data:`SCREENING_ABNORMAL_STATUSES`：``degraded``（行情整列价格为空，
    已重试）与 ``all_rounds_failed``（每一轮都没跑出有效候选）都让「零候选」
    无从解释；``no_candidates`` / ``partial_failed`` / ``ok`` 是流程跑完后的
    合法结论，不在此列。

    取数口径：按 ``date`` 降序；同一天多份取 ``screened_at`` 最新的那份。日期
    读不出的文档排最后（不抢「最新」）；同一天里 ``screened_at`` 也读不出时
    保持输入顺序（``max`` 取第一个，与 :func:`summarize_screening` 的稳定排序
    同一习惯）。

    Args:
        rows: 最近若干份筛选文档的轻量投影（至少含 ``date`` / ``screened_at``
            / ``result_status`` / ``result_message`` / ``candidates``）。

    Returns:
        ``None``，或 ``{"date": str, "status": str, "message": str,
        "candidates": int}``（键序即 ``--json`` 里的顺序）。
    """
    if rows is None or isinstance(rows, (str, bytes, Mapping)):
        return None
    try:
        docs = [row for row in rows if isinstance(row, Mapping)]
    except TypeError:                      # 不可迭代的脏值：与「没读到」同义
        return None
    if not docs:
        return None

    latest = max(docs, key=_screening_status_order)
    status = _text(latest.get("result_status"))
    if status not in SCREENING_ABNORMAL_STATUSES:
        return None
    return {
        "date": _doc_date(latest) or "",
        "status": status,
        "message": _text(latest.get("result_message")) or "",
        "candidates": _screening_candidate_count(latest),
    }


def _screening_status_order(doc: Mapping[str, Any]) -> tuple[date, str]:
    """``(日期, screened_at)`` 排序键：日期读不出排最后，同日再比时刻。"""
    day = (_parse_date(doc.get("date"))
           or _parse_date(doc.get("screened_at"))
           or date.min)
    return day, _screening_stamp(doc.get("screened_at"))


def _screening_stamp(value: Any) -> str:
    """把 ``screened_at`` 归一成可比的字符串（aware/naive 混排也不会抛）。"""
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return datetime.combine(value, time.min).isoformat(sep=" ")
    if isinstance(value, str):
        return value.strip()
    return ""


def _screening_candidate_count(doc: Mapping[str, Any]) -> int:
    """候选只数：与 :func:`summarize_screening` 同口径（只数 Mapping 条目）。"""
    candidates = doc.get("candidates")
    if isinstance(candidates, list):
        return sum(1 for item in candidates if isinstance(item, Mapping))
    return max(0, _as_int(doc.get("candidate_count")))


# ── 公开 API：报告组装 ─────────────────────────────────────────────────────

def _count_codes(bars_codes: Any) -> int:
    """``bars_codes`` 既可能是计数，也可能是代码序列；统一成只数。"""
    if bars_codes is None:
        return 0
    if isinstance(bars_codes, bool):
        return 0
    if isinstance(bars_codes, int):
        return max(0, bars_codes)
    if isinstance(bars_codes, (str, bytes)):
        return 0
    try:
        return max(0, len(list(bars_codes)))
    except TypeError:
        return 0


def _holdings_rows(holdings: Any) -> list:
    if isinstance(holdings, (list, tuple)):
        return list(holdings)
    return []


def _holdings_count(holdings: Any) -> int:
    if holdings is None or isinstance(holdings, bool):
        return 0
    if isinstance(holdings, int):
        return max(0, holdings)
    if isinstance(holdings, (list, tuple, set)):
        return len(holdings)
    return 0


def _holdings_market_value(holdings: Any) -> float:
    """持仓市值：优先 ``current_amount``，否则 ``count * current_price``。"""
    total = 0.0
    for row in _holdings_rows(holdings):
        if not isinstance(row, Mapping):
            continue
        amount = _num(row.get("current_amount"))
        if amount is None or amount <= 0:
            shares = _num(row.get("count")) or 0.0
            price = _num(row.get("current_price")) or 0.0
            amount = shares * price
        total += amount
    return _round2(total)


def _account_view(account: Any, holdings: Any) -> dict:
    """账户块：净投入 / 可用现金 / 持仓市值 / 持仓只数（全部金额为元）。"""
    acc = account if isinstance(account, Mapping) else {}
    available_cash = _money(acc.get("available_cash"))
    market_value = _num(acc.get("total_current_value"))
    if market_value is None:
        market_value = _num(acc.get("market_value"))
    if market_value is None or (market_value <= 0 and _holdings_rows(holdings)):
        market_value = _holdings_market_value(holdings)
    return {
        "total_investment": _money(acc.get("total_investment")),
        "available_cash": available_cash,
        "total_current_value": _round2(market_value or 0.0),
        "holdings": _holdings_count(holdings),
    }


def _regime_view(regime: Any) -> dict:
    data = regime if isinstance(regime, Mapping) else {}
    allow = data.get("allow_buy")
    return {
        "regime": _text(data.get("regime")),
        "allow_buy": None if allow is None else bool(allow),
        "close": _num(data.get("close")),
        "ma20": _num(data.get("ma20")),
        "ma60": _num(data.get("ma60")),
        "drawdown_pct": _num(data.get("drawdown_pct")),
    }


def _last_screening_day(screening: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """``per_day`` 里日期最大的那一行；全都没有日期时退回列表最后一行。

    为什么不直接取列表最后一项：``per_day`` 由 :func:`summarize_screening`
    排过序，但调用方也可能塞一份手写/旧格式的 report 进来。「最近一天」的
    定义是 ``date`` 最大，不是「数组尾部」。日期读不出来（缺键 / 脏值）的行
    既不算最近、也不让排序抛异常；一行日期都没有时才退回入参顺序的最后一行
    —— 有总比没有强，但绝不猜日期。
    """
    rows = screening.get("per_day")
    if not isinstance(rows, (list, tuple)):
        return None
    best: Mapping[str, Any] | None = None
    best_day: date | None = None
    fallback: Mapping[str, Any] | None = None
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        fallback = row
        day = _parse_date(row.get("date"))
        if day is None:
            continue
        if best_day is None or day >= best_day:
            best, best_day = row, day
    return best if best is not None else fallback


def no_trade_reason(report) -> str:
    """「今天为什么没买」一句话（空串 = 今天其实买得动，不需要解释）。

    判定顺序（先命中先返回，与空仓日报的读法一致：档位 → 过线 → 买得起 →
    成交）：

    1. ``screening["executable_now"] > 0`` → ``""``；
    2. ``per_day`` 最近一行是「防御」且有候选 →
       ``为什么没买：防御档拦截 N 只候选（其中买得起 M 只）``；
    3. 该行 ``passing == 0`` → ``为什么没买：没有候选过 0.60 线（最高分不足）``；
    4. 该行 ``affordable == 0`` →
       ``为什么没买：N 只过线但一手买不起（单价高于预算）``；
    5. 该行 ``executable == 0`` →
       ``为什么没买：N 只过线、M 只买得起，但未成交``；
    6. 其余（缺 ``screening`` / ``per_day`` 为空 / 读不出这一行）→
       :data:`NO_TRADE_FALLBACK`。

    字段别名：契约里的 ``candidates`` / ``executable`` 在
    :func:`summarize_screening` 的现行输出里叫 ``n`` / ``executable_now``。
    取数时**先认契约名、再退回现行名**（``candidates`` → ``n``，
    ``executable`` → ``executable_now``），两种形状都能读，空仓日报接的是
    后者。键存在但值脏（字符串 / None / NaN）时按 0 计，不静默解析 ——
    与 :func:`_as_int` 的口径一致。

    异常:
        不抛。``report`` 不是 Mapping、缺键、``per_day`` 元素缺键都按「读不出」
        处理：这一行是日报的补充说明，让它把日报带下水比少一行更糟。
    """
    data = report if isinstance(report, Mapping) else {}
    screening = data.get("screening")
    screening = screening if isinstance(screening, Mapping) else {}

    if _as_int(screening.get("executable_now")) > 0:
        return ""

    row = _last_screening_day(screening)
    if row is None:
        return NO_TRADE_FALLBACK

    passing = _as_int(row.get("passing"))
    affordable = _as_int(row.get("affordable"))

    if _text(row.get("regime")) == DEFENSE:
        candidates = _as_int(row.get("candidates", row.get("n")))
        if candidates > 0:
            return (f"为什么没买：防御档拦截 {candidates} 只候选"
                    f"（其中买得起 {affordable} 只）")

    if passing == 0:
        return "为什么没买：没有候选过 0.60 线（最高分不足）"
    if affordable == 0:
        return f"为什么没买：{passing} 只过线但一手买不起（单价高于预算）"
    executable = _as_int(row.get("executable", row.get("executable_now")))
    if executable == 0:
        return f"为什么没买：{passing} 只过线、{affordable} 只买得起，但未成交"
    return NO_TRADE_FALLBACK


def funnel_reject_label(reason: Any) -> str:
    """把一条 ``reject_reason`` 归并成「主要拒绝理由」标签。

    口径与日报 ``backend.job_defs._funnel_reject_label`` 逐条一致：先 ``strip``，
    空理由返回空串（不归类 —— 「被拦了但没写理由」不该算进任何一个理由）；
    否则按 :data:`FUNNEL_REJECT_LABELS` 的顺序，第一个「键出现在文本里」的
    标签胜出，都不命中才是「其它」。顺序就是优先级：一句话里同时出现
    「大盘防御」和「亏损超限」时，先归「大盘防御」。

    为什么复制一份而不是 import 日报那边：``job_defs`` 是调度层的业务模块，
    体检脚本的第一条约束是「模块顶层零业务 import」，为一行展示去拉起整个
    调度模块不划算；两条实现的口径由 ``test_audit_funnel`` 逐条钉住。
    """
    text = str(reason or "").strip()
    if not text:
        return ""
    for label, keys in FUNNEL_REJECT_LABELS:
        if any(key in text for key in keys):
            return label
    return "其它"


def summarize_funnel(rows, day: Any = None) -> dict | None:
    """信号漏斗视图：候选 / 买入 / 风控通过 / 被拦与主要理由。

    口径照搬日报那一行（``backend.job_defs._funnel_line_for_report``）：

    1. 只算 ``created_at`` 的日期部分（前 10 个字符）等于 ``day`` 的行；
    2. 候选 = 这些行的条数，不看动作；
    3. 买入 = 其中 ``action == "买入"`` 的条数（精确匹配，不 strip）；
    4. 风控通过 = 买入里 ``passed_risk`` 为真的条数；被拦 = 买入 - 通过；
    5. 被拦按 :func:`funnel_reject_label` 归并计数，取条数最多的那个，
       并列时取 :data:`FUNNEL_REJECT_LABELS` 里靠前的（严格 ``>`` 比较）；
    6. 一条被拦都没有（或被拦行全都没写理由）时 ``reject_label`` 为空串 ——
       报表据此不写括号。

    返回 ``None`` = **算不出来**，不是「0」：``rows`` 不是列表、当天一行信号
    都没有、台账没读到（``rows is None``）都算。调用方据此整块省略漏斗，
    绝不拿 0 冒充读数 —— 「今天 0 条信号」和「今天没读到信号」是两件事。

    参数:
        rows: 信号行（``list[dict]``，``storage.list_signals`` 的输出或等价
            手写列表）。非 Mapping 的行跳过，不让一条脏行带走整块视图。
        day: ``date`` / ISO 字符串，缺省取 :func:`datetime.date.today`。口径
            锚点跟着体检自己的 ``today`` 走（``build_report`` 会显式传），
            不在这里另取一次「现在」。
    """
    if not isinstance(rows, (list, tuple)):
        return None
    if isinstance(day, datetime):
        target = day.date().isoformat()
    elif isinstance(day, date):
        target = day.isoformat()
    else:
        target = (_text(day) or date.today().isoformat())[:10]

    day_rows = [row for row in rows
                if isinstance(row, Mapping)
                and str(row.get("created_at") or "")[:10] == target]
    if not day_rows:
        return None

    buys = [row for row in day_rows if row.get("action") == "买入"]
    rejected_rows = [row for row in buys if not bool(row.get("passed_risk"))]
    counts: dict[str, int] = {}
    for row in rejected_rows:
        label = funnel_reject_label(row.get("reject_reason"))
        if label:
            counts[label] = counts.get(label, 0) + 1

    top_label, top_count = "", 0
    for label, _keys in FUNNEL_REJECT_LABELS:
        count = counts.get(label, 0)
        if count > top_count:               # 严格大于：并列取优先级靠前的
            top_label, top_count = label, count

    return {
        "day": target,
        "candidates": len(day_rows),
        "buys": len(buys),
        "passed": len(buys) - len(rejected_rows),
        "rejected": len(rejected_rows),
        "reject_label": top_label,
        "reject_count": top_count,
    }


# ── 公开 API：分析失败视图（signals 里的「分析异常」占位行）────────────────

def _beijing_today() -> date:
    """北京时间的「今天」（与 ``job_defs`` / ``track_job`` 同一口径）。

    为什么不用 ``date.today()``：机器跑在 UTC 容器里时，北京时间 08:00 之前
    ``date.today()`` 还是「昨天」，近 7 天窗口会整体偏一天 —— 周一的体检把
    上周一算进窗口、把本周一漏掉。台账里的 ``created_at`` 写的是北京时间，
    窗口右端必须用同一把尺。
    """
    return datetime.now(SHANGHAI).date()


def _is_real_signal(row: Mapping) -> bool:
    """``signals.mode`` 为 ``real`` / 空 / 缺键时算实盘行；``sim`` 等不算。

    体检只回答「真金白银的建议可不可靠」：模拟盘的分析失败不影响这个判断，
    混进来只会把分母做大、把失败率稀释掉。老行与手工补的行没有 ``mode``，
    按 real 处理（``scripts/analysis_value.py`` 的 SQL 也是这个口径）。
    """
    mode = row.get("mode")
    if mode is None:
        return True
    if isinstance(mode, str):
        return mode.strip() in ("", "real")
    return False


def _is_failure_row(row: Any) -> bool:
    """分析失败占位行：``reasoning`` 是字符串、且去前导空白后以「分析异常」开头。

    只看 ``reasoning`` 前缀，不看 ``action`` / ``confidence``：成功分析也可能
    给「持有 + 低置信度」，拿那些字段判失败会误伤真实决策。没有 ``reasoning``
    （``None`` / 非字符串 / 行不是 Mapping）一律不算失败，也不抛。
    """
    if not isinstance(row, Mapping):
        return False
    reasoning = row.get("reasoning")
    if not isinstance(reasoning, str):
        return False
    return reasoning.lstrip().startswith(FAILURE_PREFIX)


def summarize_failures(rows, *, today: Any = None,
                       window_days: int = FAILURE_WINDOW_DAYS) -> dict:
    """信号台账里的「分析失败」占位行：窗口内失败数 / 占比 / 最近一天。

    为什么单列一块：``signals`` 里有 ``action=持有``、``confidence=0.0``、
    ``reasoning`` 以 :data:`FAILURE_PREFIX`（``分析异常``）开头的行 —— 分析器
    没配好时写下的失败留痕，不是一次决策。2026-08 / 2026-09 两个月**双双
    100% 失败**，490 条 real 里 128 条是这种行。按动作 / 置信度聚合时它们把
    读数拉成「一直空仓、置信度很低」，体检里却完全看不见「分析器整月没干活」
    这件事。

    口径：

    1. 失败行 = ``reasoning`` 是字符串，``lstrip()`` 后以 :data:`FAILURE_PREFIX`
       开头（容忍前导空白）。非 Mapping / 没有 ``reasoning`` / 非字符串不算；
    2. 窗口 = ``[today - window_days + 1, today]``（含首尾，自然日）。日期取
       ``created_at`` 的**前 10 个字符**（``YYYY-MM-DD``，与漏斗同一口径）；
       读不出合法日期的行既不进 ``total`` 也不进 ``failures`` —— 猜一个日期
       比少算一行更糟；
    3. ``total`` = 窗口内全部 **real** 行数（``mode`` 为 ``"real"`` / 空 /
       缺键；``sim`` 不进来，见 :func:`_is_real_signal`）；
    4. ``ratio`` = ``failures / total * 100``，百分数、保留 1 位小数。
       ``total == 0`` 时是 ``None`` 而不是 ``0.0`` —— 0.0% 会被读成「一条都
       没失败」，而真相是「窗口里没有样本」；
    5. ``last_failure_day`` = 窗口内最近一次失败的日期字符串，没有则 ``None``
       （不看窗口外的旧失败：那正是这一行要区分的东西）。

    返回键序固定（``--json`` 里也是这个顺序，本身就是契约）::

        {"window_days", "total", "failures", "ratio", "last_failure_day"}

    参数:
        rows: 信号行（``storage.list_signals`` 的输出或等价手写列表）。
            ``None`` / 非序列按「一行都没读到」处理（``total=0``、
            ``ratio=None``）；调用方据此不追加 ``failures`` 键。
        today: ``date`` / ``datetime`` / ISO 字符串；缺省用**北京时间**的今天
            （:func:`_beijing_today`）。``build_report`` 会显式传它自己的
            ``today`` —— 口径锚点跟着体检走，不在这里另取一次「现在」。
        window_days: 回看自然日数（含今天），默认 :data:`FAILURE_WINDOW_DAYS`。
            读不懂 / 小于 1 时回落到默认值 —— 不把「参数传错了」静默变成
            「窗口为空、零失败」。

    异常:
        不抛。脏行、脏 ``created_at``、脏 ``window_days`` 都只让某一行不算，
        不让体检整体挂掉。
    """
    days = _as_int(window_days, default=FAILURE_WINDOW_DAYS)
    if days < 1:
        days = FAILURE_WINDOW_DAYS
    end = _parse_date(today) or _beijing_today()
    start = end - timedelta(days=days - 1)
    items = list(rows) if isinstance(rows, (list, tuple)) else []

    total = 0
    failures = 0
    last_failure: date | None = None
    for row in items:
        if not isinstance(row, Mapping) or not _is_real_signal(row):
            continue
        day = _parse_date(row.get("created_at"))
        if day is None or day < start or day > end:
            continue
        total += 1
        if _is_failure_row(row):
            failures += 1
            if last_failure is None or day > last_failure:
                last_failure = day

    ratio = None if total == 0 else round(failures * 100.0 / total, 1)
    return {
        "window_days": days,
        "total": total,
        "failures": failures,
        "ratio": ratio,
        "last_failure_day": last_failure.isoformat() if last_failure else None,
    }


def _failure_line_text(block: Mapping) -> str:
    """把 :func:`summarize_failures` 的读数拼成报表那一行；``total == 0`` 空串。"""
    total = _as_int(block.get("total"))
    if total <= 0:
        return ""
    days = _as_int(block.get("window_days"), default=FAILURE_WINDOW_DAYS)
    failures = _as_int(block.get("failures"))
    ratio = _num(block.get("ratio"))
    ratio_text = "0.0" if ratio is None else f"{ratio:.1f}"
    return f"分析失败：近 {days} 天 {failures}/{total}（{ratio_text}%）"


def summarize_deep_slot(rows, *, day: Any = None, strategy: Any = None) -> dict:
    """今天深析给了谁：去重后的标的数 / 代码（最多 3 个）/ 分配策略。

    为什么单列一块：调度器支持「随机分配深析名额」之后，「今天深析的是谁」
    不再能从筛选分数反推 —— 体检得直接把分配结果摊开，否则要回答「为什么
    深析的是这只」就只能去翻调度日志。

    口径：

    1. 只算 ``analysis_kind == "deep"`` 的行（精确匹配；``fast`` / ``NULL``
       都不算）。老行没有这一列时一律跳过 —— 猜一个「大概是深析」比少算更糟；
    2. 日期取 ``created_at`` 的**前 10 个字符**（``YYYY-MM-DD``，与漏斗 /
       失败率同一口径）；读不出合法日期的行（``None`` / 空串 / 脏值）跳过，
       既不计数也不抛；
    3. 代码取 ``stock_code``（``signals`` 表的主键列，不是 ``code``），
       去重、保序（按行出现顺序），``codes`` 只留前 3 个；
    4. ``count`` 是**去重后**的总数，不是 ``len(codes)`` —— 超过 3 只时报表
       仍要能说「等 N 只」。

    返回键序固定（``--json`` 里也是这个顺序）::

        {"day", "count", "codes", "strategy", "strategy_known"}

    ``strategy`` 原样带回（``None`` / 未知值都允许），``strategy_known`` 表示
    它是否取 :data:`DEEP_SLOT_STRATEGY_KEYS` 里的值 —— 渲染只在认识这个策略时
    才写「策略 xxx」，不把配置里的脏值搬上报表。

    参数:
        rows: 信号行（``storage.list_signals`` 的输出或等价手写列表）。
            ``None`` / 非序列按「一行都没读到」处理（``count=0``、``codes=[]``）。
        day: ``date`` / ``datetime`` / ISO 字符串；``None`` 时用**北京时间**
            的今天（:func:`_beijing_today`，与失败率窗口同一把尺）。
        strategy: 配置里的分配策略（``analysis.deep_slot_strategy``），原样
            带回，不校验、不改写。

    异常:
        不抛。脏行 / 脏日期 / 脏代码只让某一行不算，不让体检整体挂掉。
    """
    target = _parse_date(day) or _beijing_today()
    items = list(rows) if isinstance(rows, (list, tuple)) else []

    codes: list[str] = []
    seen: set[str] = set()
    for row in items:
        if not isinstance(row, Mapping):
            continue
        if row.get("analysis_kind") != "deep":
            continue
        if _parse_date(row.get("created_at")) != target:
            continue
        code = _text(row.get("stock_code"))
        if code is None or code in seen:
            continue
        seen.add(code)
        codes.append(code)

    return {
        "day": target.isoformat(),
        "count": len(codes),
        "codes": codes[:3],
        "strategy": strategy,
        "strategy_known": bool(strategy in DEEP_SLOT_STRATEGY_KEYS),
    }


def summarize_deep_dormant(rows, *, day: Any = None) -> dict:
    """深析连续空转天数。返回 ``{"days", "last_deep_day", "checked_days"}``。

    为什么单列一块：生产上「没有可执行候选」时调度器会把候选**全部降级**成快速
    分析来省钱 —— 于是深析这条路径可以连续几十天一次都没走到，而配置是开的、
    代码是上的、报表是空的。:func:`summarize_deep_slot` 只回答「今天深析了谁」；
    今天空着的时候，它和「台账没读到」长得一模一样。这一块回答的是「已经空了
    多久」，把静默失效变成一行看得见的字。

    口径（日子与 :func:`summarize_deep_slot` 同一把尺）：

    1. 日子取 ``created_at`` 的**前 10 个字符**（``YYYY-MM-DD``）；读不出合法
       日期的行（``None`` / 空串 / ``"not-a-date"``）跳过，既不计数也不抛；
    2. 从 ``day`` 往前，只看**台账里出现过**的日子（``day`` 之后的未来日期
       不算）：某天有 >=1 条信号、其中 ``analysis_kind == "deep"`` 的行数为 0
       → 空转 +1；
    3. 走到第一个「有 deep 行」的日子就停，把它记成 ``last_deep_day``；一条
       deep 行都没有时 ``last_deep_day=None``（这不等于「空转 0 天」）；
    4. 台账里**没出现过**的日子（周末 / 节假日 / 没跑批）既不打断也不计数 ——
       只按出现过的日子算连续性，否则每周都会被周末打断、永远攒不到门槛；
    5. **不可判定的日子同样不计数**：``analysis_kind`` 是 2026-11-19 才上线的
       字段，之前的行一律 ``NULL``。把那些日子算成「空转 0 次」会把「字段还
       不存在」说成「深析没跑」（实测出现过「连续 61 天」这种把四个月历史
       全算进去的读数）。只有某天至少有一条行带 ``analysis_kind``，那天才参与；
    6. ``checked_days`` = 一共看了多少个**可判定的**日子（含最后那个有 deep 的）。

    返回键序固定（``--json`` 里也是这个顺序）::

        {"days", "last_deep_day", "checked_days"}

    参数:
        rows: 信号行（``storage.list_signals`` 的输出或等价手写列表）。
            ``None`` / 非序列 / 空列表按「一行都没读到」处理（``days=0``）。
        day: ``date`` / ``datetime`` / ISO 字符串；``None`` 时用**北京时间**
            的今天（:func:`_beijing_today`，与失败率窗口 / 深析名额同一把尺）。

    异常:
        不抛。脏行 / 脏日期只让某一行不算，不让体检整体挂掉。
    """
    target = _parse_date(day) or _beijing_today()
    items = list(rows) if isinstance(rows, (list, tuple)) else []

    # 一天一条读数：出现过的日子（有 >=1 条合法 created_at）各记两样
    # —— deep 行数、以及「这一天的行里有多少条带 analysis_kind」。
    # 后者是**可判定性**标记：`analysis_kind` 是 2026-11-19 才上线的字段，
    # 之前的行一律 NULL。把那些日子也算成「空转 0 次」会把「字段还不存在」
    # 说成「深析没跑」—— 实测就出现过「连续 61 天」这种把历史全算进去的读数。
    # 没出现的日子根本不在 dict 里 —— 这正是「不打断、不计数」的实现方式：
    # 连续性只按出现过的日子算，而不是按自然日历逐日查空。
    known_by_day: dict[str, int] = {}
    deep_by_day: dict[str, int] = {}
    for row in items:
        if not isinstance(row, Mapping):
            continue
        stamp = _parse_date(row.get("created_at"))
        if stamp is None:
            continue
        key = stamp.isoformat()
        deep_by_day[key] = deep_by_day.get(key, 0) + (
            1 if row.get("analysis_kind") == "deep" else 0)
        kind = row.get("analysis_kind")
        if kind not in (None, ""):
            known_by_day[key] = known_by_day.get(key, 0) + 1

    target_key = target.isoformat()
    days = 0
    checked_days = 0
    last_deep_day = None
    # ISO 日期等长，字典序 == 时间序：倒序遍历就是「从今天往前」。
    for key in sorted(deep_by_day, reverse=True):
        if key > target_key:
            continue                        # 未来日期不属于「今天往前」
        if not known_by_day.get(key):
            continue                        # 字段上线前的日子：不可判定，不数
        checked_days += 1
        if deep_by_day[key] > 0:
            last_deep_day = key
            break                           # 见到 deep 就停：再往前不是「连续」
        days += 1
    return {
        "days": days,
        "last_deep_day": last_deep_day,
        "checked_days": checked_days,
    }


def summarize_staleness(staleness: dict | None = None) -> dict | None:
    """把 ``bar_store.staleness()`` 压成报表用的那一小块；取不到 → ``None``。

    为什么单开一格：日线那一行只报「最新日期 + 覆盖只数」，这两项都好看着呢
    —— 只要**还有一根**当天的 K 线，覆盖数就是满的。可线上是 777 只里有 495 只
    停在更早的日子（63.7%）：技术分是在两周前的帧上算的，却照样进排名、照样
    被深析挑走。这个视图回答的就是「多少只的日线其实已经是旧的、最旧是哪天」，
    让「覆盖 777 只」不再冒充「777 只都新鲜」。

    参数:
        staleness: ``bar_store.staleness()`` 的原始读数。``None`` 时**自己调**
            一次（惰性 import：本文件顶层零业务依赖）；调用抛异常、模块缺席、
            库不可用都当作「没有这一块」，绝不往上冒泡。

    返回:
        ``None``，或按插入顺序（``--json`` 的键序）：

        - ``"symbols"``：池子里有日线的只数（``int``，> 0）；
        - ``"stale_count"``：其中日线陈旧、不再参与「今天」的只数（``int``）；
        - ``"stale_ratio"``：陈旧占比（原样透传，不在这里重算 / 四舍五入）；
        - ``"last_trading_day"``：库里的最新交易日（``YYYY-MM-DD``，缺失时空串）；
        - ``"oldest_day"``：``oldest`` 列表里最旧的那一天（缺失时空串）；
        - ``"lag_median"`` / ``"lag_p90"`` / ``"lag_max"``：滞后分布（单位=交易日），
          **三键齐全且都是非负 int 时**才追加在最后（见 :data:`LAG_KEYS`）；
          缺席 / 残缺 / 脏值时一个都不加 —— 老库降级时上面五键逐字节不变。

    ``available`` 为假、``symbols <= 0``（空池子没有「占比」可言）、
    ``stale_ratio`` 缺失 / 脏值 —— 一律 ``None``：没有读数就整行不出现，不拿
    0% 冒充「都新鲜」。
    """
    if staleness is None:
        try:
            from backend.engine import bar_store

            staleness = bar_store.staleness()
        except Exception:                   # noqa: BLE001 - 一行展示不配拖垮体检
            return None
    if not isinstance(staleness, Mapping):
        return None
    if not staleness.get("available"):
        return None
    symbols = _as_int(staleness.get("symbols"))
    ratio = _num(staleness.get("stale_ratio"))
    if symbols <= 0 or ratio is None:
        return None                     # 空池子 / 没有占比：不渲染，也不伪造 0

    oldest_day = ""
    oldest = staleness.get("oldest")
    if isinstance(oldest, (list, tuple)):
        days = [_text(item.get("last")) for item in oldest
                if isinstance(item, Mapping)]
        days = [day for day in days if day is not None]
        if days:
            oldest_day = min(days)      # ISO 日期串：字典序即时间序
    view = {
        "symbols": symbols,
        "stale_count": _as_int(staleness.get("stale_count")),
        "stale_ratio": ratio,
        "last_trading_day": _text(staleness.get("last_trading_day")) or "",
        "oldest_day": oldest_day,
    }
    # 滞后分布：三键齐全才透传（bar_store 升级后才有）。这里必须透传，否则
    # ``report["staleness"]`` 永远只有五个键，新口径在生产路径上根本到不了渲染层。
    # 缺席时 view 与升级前逐字节相同 —— 老库降级 / 老夹具 / 已有断言都靠这条。
    lags = _lag_triplet(staleness)
    if lags is not None:
        view.update(zip(LAG_KEYS, lags))
        # 滞后基准日（最后结算日）。缺席时渲染层退回 `last_trading_day`，
        # 那是「今天」，会让「相对 …」差一天 —— 新读数一定带着它。
        basis = _text(staleness.get("lag_basis"))
        if basis:
            view["lag_basis"] = basis
    return view


#: ``build_report(stability=...)`` 的「调用方没传」哨兵。
#: 为什么不能用 ``None``：``None`` 已经被其它附加视图用来表示「没传就不挂键」，
#: 而分数稳定性需要在**传了但产物不可用**时照样挂键（``available=False``）。
#: 两种语义必须分开，否则既有夹具（一个参数都不传）会平白多出一个
#: ``stability`` 键 —— ``test_audit_contract`` 的八键契约当场破。
_STABILITY_NOT_GIVEN: Any = object()


def build_report(*, screening_docs, bars_newest, bars_codes, account, holdings, regime,
                 today, budget, track=None, signal_rows=None,
                 deep_slot_strategy=None, pairs=None, staleness=None,
                 screening_status_rows=None,
                 stability: Any = _STABILITY_NOT_GIVEN, **kwargs) -> dict:
    """组装四块体检结果 + 顶层 warnings。

    Args:
        screening_docs: ``screening_results`` 文档列表（或等价 dict 列表）。
        bars_newest: 日线库里最新的一根 K 线的日期（``str``/``date``）。
        bars_codes: 日线覆盖的代码数（也接受代码序列，内部取长度）。
        account: ``account_summary`` 行（含 total_investment / available_cash /
            total_current_value）。
        holdings: 持仓行列表（也接受一个整数只数）。
        regime: ``market_regime.get_regime()`` 的返回值。
        today: 审计日（``date`` 或 ISO 字符串）。
        budget: 单笔预算（元）。
        track: 推荐留痕总览（:func:`load_track_state` 的返回值）。给了才追加
            ``"track"`` 键；``None`` 时一个键都不加，既有输出逐字节不变。
        signal_rows: 信号台账行（:func:`load_signal_rows` 的返回值）。当天有
            信号行才追加 ``"funnel"`` 键；近 :data:`FAILURE_WINDOW_DAYS` 天窗口
            里确实有分析失败行才追加 ``"failures"`` 键。``None`` / 读不到时两
            块都省略（不伪造 0）。
        deep_slot_strategy: 深析名额分配策略（``analysis.deep_slot_strategy``）。
            原样透传给 :func:`summarize_deep_slot`，``None`` / 未知值都允许 ——
            只影响「深析」那一行的括号，不影响任何读数。
        pairs: 深析配对总览（:func:`summarize_pairs` 的返回值）。给了才追加
            ``"pairs"`` 键（**最末尾**）；``None`` 时一个键都不加，既有输出与
            既有夹具逐字节不变。
        staleness: 日线陈旧视图（:func:`summarize_staleness` 的返回值）。给了才
            追加 ``"staleness"`` 键（**最末尾**，``pairs`` 之后）；``None`` 时
            一个键都不加 —— 取不到读数的日子不该多出一块空读数。
        screening_status_rows: 筛选文档投影（用来判断**最新一份**是否异常态）。
            默认 ``None`` 复用 ``screening_docs`` —— 同一段取数，不再多连一次
            Mongo；显式传 ``[]`` / 脏值时等价于「没有这个视图」，不报错。
        stability: 分数稳定性读数（:func:`stability_summary` 的返回值，读的是
            ``score_stability.py`` 已经算好的产物）。**默认不传 = 一个键都不
            加**（既有八键契约与夹具逐字节不变）；传了 —— 哪怕是 ``None`` 或
            不可用的中性块 —— 就在 ``"screening_status"`` 之后追加
            ``"stability"``：键在说明「这一节查过了」，``available=False`` 才是
            「查了，但没有产物」。非 Mapping 一律折成中性块，组装期**不**读
            文件（渲染/组装都只认调用方给的读数）。
        **kwargs: ``stale_days``（默认 3）、``buy_line``（0.60）、
            ``defense_line``（0.45）、``lot``（100）。未知键忽略，便于把 CLI
            配置整包透传。

    Returns:
        按插入顺序（即 ``--json`` 的键序，本身就是契约）：

        - ``"bars"``：日线视图（newest / codes / fresh_days / stale）；
        - ``"screening"``：可执行性统计（见 :func:`summarize_screening`）；
        - ``"account"``：账户块（净投入 / 可用现金 / 持仓市值 / 持仓只数）；
        - ``"regime"``：档位视图（regime / allow_buy / 收盘 / MA20 / MA60 / 回撤）；
        - ``"budget"``：单笔预算（元）；
        - ``"warnings"``：告警文案列表（顺序即展示顺序）；
        - ``"no_trade_reason"``：为什么没买一句话（空串 = 今天买得动）；
        - ``"resume"``：离买入还差视图（blocked / line / conditions）；
        - ``"track"``：仅在 ``track`` 是 Mapping 时追加（留痕总览）。
        - ``"funnel"``：仅在当天读得到信号行时追加在**最末尾**（漏斗视图，
          见 :func:`summarize_funnel`）。
        - ``"failures"``：仅在窗口内确实有分析失败行时追加在**最末尾**（失败率
          视图 + 报表用的 ``line``，见 :func:`summarize_failures`）。
        - ``"deep_slot"``：仅在当天确实有深析行时追加在**最末尾**（今日深析
          标的与分配策略，见 :func:`summarize_deep_slot`）。
        - ``"deep_dormant"``：仅在台账里连续 :data:`DEEP_DORMANT_MIN_DAYS` 天
          以上「有信号、零深析行」时追加在**最末尾**（深析连续空转，见
          :func:`summarize_deep_dormant`）。空转没到门槛时不挂这个键，既有夹具
          因此逐字节不变。
        - ``"pairs"``：仅在传了 :func:`summarize_pairs` 的读数时追加在**最末尾**
          （深度 vs 快速配对：次数 / 可比样本 / 一致命中 / Wilson 区间）。
        - ``"staleness"``：仅在传了 :func:`summarize_staleness` 的读数时追加在
          **最末尾**（日线陈旧：陈旧只数 / 池子只数 / 占比 / 最新交易日 / 最旧
          的一天）。``pairs`` 在它前面；它之后还可能再挂 ``"screening_status"``。
        - ``"screening_status"``：仅在最新一份筛选文档的 ``result_status`` 属于
          :data:`SCREENING_ABNORMAL_STATUSES`（``degraded`` /
          ``all_rounds_failed``）时追加在**最末尾**（日期 / 状态 / 原因 /
          候选数，见 :func:`summarize_screening_status`）。正常日整块省略，
          既有夹具因此逐字节不变；异常态同时会进 ``warnings``（rc 变 1）。
        - ``"stability"``：仅在调用方传了 ``stability`` 时追加在**最末尾**
          （分数稳定性：各滞后档 ρ 均值 / 半衰期 / 报表那一行，见
          :func:`stability_summary`）。不传就一个键都不加 —— 既有八键契约与
          夹具逐字节不变；传了但产物不可用时值是
          ``{"available": False, "line": "", "ladders": [], "half_life": None}``。

        前六个键的名字/顺序/类型是历史契约，新键只准往后挂，既有位置一个都
        不许动；键序由 ``backend/tests/test_audit_contract.py`` 看守。
    """
    stale_days = max(0, _as_int(kwargs.get("stale_days", 3), default=3))
    buy_line = _num(kwargs.get("buy_line", 0.60))
    defense_line = _num(kwargs.get("defense_line", 0.45))
    buy_line = 0.60 if buy_line is None else buy_line
    defense_line = 0.45 if defense_line is None else defense_line
    lot = _as_int(kwargs.get("lot", 100), default=100)
    if lot <= 0:
        lot = 100

    # 分数稳定性：只认「传了没有」这个哨兵 —— 没传就不挂键（八键契约），传了
    # （含 None / 脏值）就折成一块中性读数，键照样挂上。非 Mapping 一律当
    # 「不可用」，绝不在这里读文件：组装期碰盘会让纯函数的单测依赖 cwd。
    stability_block = (stability if isinstance(stability, Mapping)
                       else _stability_unavailable())

    today_date = _parse_date(today) or date.today()
    newest_date = _parse_date(bars_newest)
    fresh_days = (today_date - newest_date).days if newest_date is not None else None
    if fresh_days is not None and fresh_days < 0:
        fresh_days = 0                     # 时钟偏差：未来日期不报「负的过期天数」
    stale = fresh_days is None or fresh_days > stale_days

    warnings: list[str] = []
    if newest_date is None:
        warnings.append("日线日期缺失，无法判断新鲜度")
    elif fresh_days is not None and fresh_days > stale_days:
        warnings.append(f"日线过期 {fresh_days} 天")

    screening = summarize_screening(
        screening_docs, budget=budget, buy_line=buy_line,
        defense_line=defense_line, lot=lot)
    if screening["executable_now"] == 0:
        # N 取「带 candidates 的文档数」而不是 --days：窗口里可能只有 17 天有
        # 选股记录，说「最近 30 天」会把没数据的 13 天也算成没买点。
        warnings.append(f"最近 {screening['days']} 天没有可执行买点")

    # 筛选异常：最新一份是 degraded / all_rounds_failed 时，「零候选」已经不是
    # 市场结论，而是筛选本身没跑成。与「日线过期」（输入旧了）不同，这一条必须
    # 进 warnings —— 体检的 rc 只由 warnings 决定，否则又会静默一整天。
    # 正常日 / 没读到文档时 status_view 是 None，warnings 与改前逐字相同。
    status_rows = (screening_docs if screening_status_rows is None
                   else screening_status_rows)
    status_view = summarize_screening_status(status_rows)
    if status_view is not None:
        status_warning = screening_status_warning(status_view)
        if status_warning:
            warnings.append(status_warning)

    account_block = _account_view(account, holdings)
    if account_block["holdings"] == 0 and account_block["available_cash"] > 0:
        warnings.append("空仓")

    report = {
        "bars": {
            "newest": newest_date.isoformat() if newest_date else None,
            "codes": _count_codes(bars_codes),
            "fresh_days": fresh_days,
            "stale": bool(stale),
        },
        "screening": screening,
        "account": account_block,
        "regime": _regime_view(regime),
        # 报表要能自我解释：不给预算，format_report 就只能看见「可执行 0 天」，
        # 看不见「因为每手 1,179 元买不起」这一半原因。
        "budget": _money(budget),
        "warnings": warnings,
    }
    # 新键**只准追加在末尾**：上面六个键的名字/顺序/类型是契约（单测按键序
    # 比对），新键一律往后挂，既有位置一个都不许动。
    report["no_trade_reason"] = no_trade_reason(report)
    report["resume"] = _resume_view(regime)
    # 留痕是「附加视图」：没传就一个键都不加（既有夹具逐字节不变），传了也只
    # 挂在既有契约键之后 —— 上面六个契约键的位置一个都不许动。
    if isinstance(track, Mapping):
        report["track"] = track
    # 信号漏斗：日报那一行的只读版本。当天没有信号行 / 台账没读到（None）时
    # 整块省略 —— 不拿 0 冒充「今天一条都没买」。位置在最末尾：它是最后一个
    # 新键，既有键（含 track）的相对顺序一个都不动。
    funnel = summarize_funnel(signal_rows, day=today_date)
    if funnel is not None:
        report["funnel"] = funnel
    # 分析失败：窗口内**确实有失败行**才追加（位置在最末尾）。0 失败时整块
    # 省略 —— 「没有失败」和「没读到台账」都不该伪造一行读数，既有夹具也因此
    # 逐字节不变（与 track / funnel 同一条规矩）。
    failure_block = summarize_failures(signal_rows, today=today_date)
    if failure_block["failures"] > 0:
        report["failures"] = dict(
            failure_block, line=_failure_line_text(failure_block))
    # 今日深析：只在**确实有 deep 行**时才追加（位置在最末尾，failures 之后）。
    # 锚点显式传 today_date —— 与 funnel / failures 同一条规矩：报表的「今天」
    # 由调用方给定，纯函数不在这里另取一次「现在」。
    deep_slot = summarize_deep_slot(
        signal_rows, day=today_date, strategy=deep_slot_strategy)
    if deep_slot["count"] > 0:
        report["deep_slot"] = deep_slot
    # 深析空转：连续 N 天「有信号、零 deep 行」才追加（位置在最末尾，
    # deep_slot 之后）。没到门槛就一个键都不加 —— 与 track / funnel /
    # failures / deep_slot 同一条规矩：没有可说的就不挂键，不拿 0 占位。
    deep_dormant = summarize_deep_dormant(signal_rows, day=today_date)
    if deep_dormant["days"] >= DEEP_DORMANT_MIN_DAYS:
        report["deep_dormant"] = deep_dormant
    # 深析配对：调用方读到台账才挂这个键（位置在最末尾，deep_dormant 之后）。
    # 没传就一个键都不加 —— 与 track / funnel / failures / deep_slot /
    # deep_dormant 同一条规矩：没有可说的就不占位。
    if pairs is not None:
        report["pairs"] = pairs
    # 日线陈旧：调用方读到读数才挂这个键（位置在最末尾，pairs 之后）。没传就
    # 一个键都不加 —— 与 track / funnel / failures / deep_slot / deep_dormant /
    # pairs 同一条规矩：没有可说的就不占位。它说的是「池子里有多少只的日线已经
    # 是旧的」，既不是某一天的快照，也不是某段窗口的统计，所以永远排在最后。
    if staleness is not None:
        report["staleness"] = staleness
    # 筛选状态：只有最新一份是异常态才追加（位置在最末尾，staleness 之后）。
    # 正常日 / 没读到文档时整块省略 —— 与 track / funnel / failures / deep_slot /
    # deep_dormant / pairs / staleness 同一条规矩：没有可说的就不占位。
    if status_view is not None:
        report["screening_status"] = status_view
    # 分数稳定性：钥匙在不在由调用方决定（见上面的哨兵）。位置在最末尾 ——
    # 它读的是另一个脚本的产物，既不是当天的读数，也不是这段时间的台账统计。
    if stability is not _STABILITY_NOT_GIVEN:
        report["stability"] = stability_block
    return report


def _resume_view(regime: Any) -> dict:
    """「离买入还差」视图（`backend.engine.regime_gap.resume_conditions`）。

    为什么放在脚本里而不是直接调：`regime_gap` 是后加的模块，老部署里可能
    不存在。这里的契约是「拿不到就当没有」—— 返回 `line` 为空串，报表不上
    这一行，其它输出逐字节不变。任何异常（ImportError / 属性缺失 / 脏 dict）
    都降级成空视图，不让体检因为一行提示而 rc 2。
    """
    empty = {"blocked": False, "line": "", "conditions": []}
    try:  # 惰性：模块缺席时导入本身就会抛，必须包住
        from backend.engine import regime_gap
        result = regime_gap.resume_conditions(regime if isinstance(regime, Mapping) else {})
    except Exception:  # noqa: BLE001 - 一行提示不值得中断体检
        return empty
    if not isinstance(result, Mapping):
        return empty
    conditions = result.get("conditions")
    conditions = [dict(item) for item in conditions if isinstance(item, Mapping)] \
        if isinstance(conditions, (list, tuple)) else []
    return {
        "blocked": bool(result.get("blocked")),
        "line": _text(result.get("line")) or "",
        "conditions": conditions,
    }


# ── 公开 API：影子与净值告警 ───────────────────────────────────────────────
#
# 上面那些告警说的是「今天的读数难不难看」，这里三条说的是「机器在不在干活」：
#
# - 影子覆盖：窗口前段没有权益快照时，超额根本不是这个窗口的读数，先喊「不可信」。
# - 影子超额：现行规则与等价被动篮子的同期收益差。规则长期空仓时，这个差值就是
#   机会成本 —— 落后超过该窗口的阈值说明「不做事」正在付出代价，而不是中性等待。
# - 净值：账户净值曲线是影子对比里「现行规则」一侧唯一的依据。行数太少算不出
#   区间收益，或最新一行很久没更新（每日落库任务停了），影子行会被静默压成
#   0.00% —— 那比没有更糟，所以序列本身要单独体检。
#
# 都是纯函数：只读入参，不碰库、不自己取当前时间（``today`` 由调用方给），
# 便于离线快跑与单测。


def _excess_limit(days: int, threshold: float | None) -> float:
    """某个窗口的落后阈值（pp）：显式阈值优先，否则查窗口表，最后回落常量。

    显式 ``threshold`` 给了但读不懂（字符串 / bool / NaN）时不静默放行，而是
    退回 :data:`SHADOW_EXCESS_WARN_PP` —— 调用方写错阈值不该变成「一条都不报」。
    """
    if threshold is not None:
        explicit = _num(threshold)
        return SHADOW_EXCESS_WARN_PP if explicit is None else explicit
    return SHADOW_EXCESS_WARN_PP_BY_WINDOW.get(days, SHADOW_EXCESS_WARN_PP)


def shadow_coverage_warnings(reports) -> list[str]:
    """净值覆盖不足告警：``coverage.sufficient is False`` 的窗口各一条。

    60 日窗口的起点在 60 个交易日之前，而 ``account_equity_history`` 只有最近
    一个月 —— 窗口前段根本没有权益快照。此时「现行规则收益」只是某个能拿到的
    点的读数，超额无从谈起。这条告警说的是「这个数不可信」，不是「这个数很糟」，
    所以它排在超额告警**前面**：先读「别信」，再读「差多少」。

    参数:
        reports: 同 :func:`shadow_warnings`。``coverage`` 由 ``shadow_benchmark``
            写入，形如 ``{"covered": 21, "required": 60, "sufficient": False}``。
            该键缺失（旧报告，或另一路还没上线）、不是 Mapping、``sufficient``
            不是明确的 ``False`` 时**不报警、不抛异常** —— 向前兼容优先于多喊
            一声：读不懂的字段不能冒充「覆盖不足」，也不能让体检挂掉。

    返回:
        形如 ``影子：近60日 净值只覆盖 21/60 天，超额不可信`` 的列表，按
        ``days`` 升序，同一天数保持入参顺序。``covered`` / ``required`` 缺失
        （或读不成整数）按 0 计。
    """
    hits: list[tuple[int, int, int, int]] = []
    for index, item in enumerate(reports or ()):
        if not isinstance(item, Mapping):
            continue
        coverage = item.get("coverage")
        if not isinstance(coverage, Mapping):
            continue
        # 只有明确的 False 才算不足：缺键 / None / 0 / 字符串都按「没说不」处理。
        if coverage.get("sufficient") is not False:
            continue
        days = _as_int(item.get("days"), default=0)
        if days <= 0:
            # 读不出窗口就没法写出「近 N 日」，不硬凑一条「近0日」。
            continue
        covered = _as_int(coverage.get("covered"), default=0)
        required = _as_int(coverage.get("required"), default=0)
        hits.append((days, index, covered, required))
    hits.sort(key=lambda hit: (hit[0], hit[1]))
    return [
        f"影子：近{days}日 净值只覆盖 {covered}/{required} 天，超额不可信"
        for days, _index, covered, required in hits
    ]


def shadow_warnings(reports, *, threshold: float | None = None) -> list[str]:
    """影子超额告警：``excess <= 该窗口阈值`` 的窗口各一条，按天数升序。

    参数:
        reports: ``shadow_benchmark._compute`` 的多窗口报告列表；每份含
            ``days`` / ``strategy_ret`` / ``excess``（百分数，单位 pp）。
            缺键、非 Mapping、``excess`` 为 ``None`` / 字符串 / 布尔 / NaN
            的报告一律跳过 —— 读不懂的窗口不能冒充「没落后」，更不能凑出一条
            ``-0.00pp`` 的假警，也不能让体检挂掉。
        threshold: 落后阈值（pp）。默认 ``None`` 表示**按窗口取**：
            ``days == 20`` → -6.0pp、``days == 60`` → -10.0pp
            （:data:`SHADOW_EXCESS_WARN_PP_BY_WINDOW`，按各自 sd 的 -1.5σ），
            表里没有的天数回落 :data:`SHADOW_EXCESS_WARN_PP`（-5.0pp）。
            显式给出数字则所有窗口都用它（旧口径，便于复现历史结论）。
            ``excess == 阈值`` 也算命中（``<=``）。

    返回:
        形如 ``影子：近60日 超额-11.20pp 低于阈值-10.0pp（被动篮子为基准）``
        的列表 —— 文案里写的是该窗口**实际**用的阈值，读者不必回头查表。
        多个窗口各一条，按 ``days`` 升序；同一天数保持入参顺序。
    """
    hits: list[tuple[int, int, float, float]] = []
    for index, item in enumerate(reports or ()):
        if not isinstance(item, Mapping):
            continue
        excess = _num(item.get("excess"))
        if excess is None:
            continue
        days = _as_int(item.get("days"), default=0)
        if days <= 0:
            continue
        limit = _excess_limit(days, threshold)
        if excess > limit:
            continue
        hits.append((days, index, excess, limit))
    # days 升序（index 只用来让同天数保持原顺序，sort 是稳定的但也写明）。
    hits.sort(key=lambda hit: (hit[0], hit[1]))
    return [
        f"影子：近{days}日 超额{excess:+.2f}pp 低于阈值{limit:.1f}pp（被动篮子为基准）"
        for days, _index, excess, limit in hits
    ]


def equity_warnings(rows, today, *, min_rows: int = EQUITY_MIN_ROWS,
                    max_stale_days: int = EQUITY_MAX_STALE_DAYS) -> list[str]:
    """净值序列告警：行数过短在前，最新一行停更在后（顺序固定）。

    - 行数 < ``min_rows`` → ``净值序列只有 N 行（<10），无法计算区间收益``；
    - 最新一行距今 > ``max_stale_days`` 天 →
      ``净值序列最新一天是 YYYY-MM-DD，已 M 天未更新``。

    参数:
        rows: ``get_daily_equity`` 形状的升序记录（含 ``record_date``）。
        today: ``date`` / ``datetime`` / ISO 字符串；读不懂时退回
            :func:`datetime.date.today`。
        min_rows / max_stale_days: 门槛，默认取模块常量。

    空 rows 只报行数那条（没有「最新一天」可报）。记录日期读不出来的行会被
    跳过：宁可少报一条「停更」，也不拿解析失败当「陈旧」误报。
    """
    items = list(rows) if isinstance(rows, (list, tuple)) else []
    minimum = _as_int(min_rows, default=EQUITY_MIN_ROWS)
    stale_limit = _as_int(max_stale_days, default=EQUITY_MAX_STALE_DAYS)

    warnings: list[str] = []
    if len(items) < minimum:
        warnings.append(f"净值序列只有 {len(items)} 行（<{minimum}），无法计算区间收益")
        # 注意：不 return，行数不足时「停更」依然可能是事实（例如 3 行里最新
        # 那行还是半年前的），两条一起报更接近真相。

    newest: date | None = None
    for item in items:
        if not isinstance(item, Mapping):
            continue
        stamp = _parse_date(item.get("record_date"))
        if stamp is None:
            continue
        if newest is None or stamp > newest:
            newest = stamp
    if newest is not None:
        today_date = _parse_date(today) or date.today()
        stale_days = (today_date - newest).days
        if stale_days < 0:
            # 未来日期（时钟偏了）不当成「停更」，否则会报出负天数。
            stale_days = 0
        if stale_days > stale_limit:
            warnings.append(
                f"净值序列最新一天是 {newest.isoformat()}，已 {stale_days} 天未更新")
    return warnings


def _equity_day(value: Any) -> str | None:
    """单日归一成 ``YYYY-MM-DD``；读不出来返回 ``None``。

    ``record_date`` 可能是 ``date`` / ``datetime`` / ``'2026-11-16 00:00:00'``，
    统一按 ``str(...)[:10]`` 的口径截到日（:func:`_parse_date` 就是这么做的），
    再校验成合法日期 —— 读不出来的值既不能当「有记录」，也不能当缺口起点。
    """
    parsed = _parse_date(value)
    return parsed.isoformat() if parsed is not None else None


def equity_gap_days(rows, trading_dates) -> list[str]:
    """交易日历里「该有、却没有」净值记录的日期（升序、去重）。

    起点是 ``rows`` 里**最早**的日期：更早的交易日没有快照是历史遗留，不算
    缺口；从那以后每个交易日都应该有一行。

    参数:
        rows: ``get_daily_equity`` 形状的记录（每项含 ``record_date``，
            ``date`` / ``datetime`` / 字符串都行）。非 Mapping 项跳过。
        trading_dates: 交易日历（``YYYY-MM-DD`` 字符串列表）。乱序、重复都
            没关系，内部排序去重。``None`` / 空 / 读不出任何合法日期 →
            返回空列表。非交易日出现在 ``rows`` 里直接忽略：那天本来就不该有行，
            它既不算缺口，也不因为「多记了一行」掩盖附近真正的缺口。

    返回:
        形如 ``['2026-11-09', '2026-11-10']`` 的列表。

    注意:
        这里**只算日期**，不判断连续段 —— 相邻两个交易日中间隔着周末时，
        两个日期本身在自然日上并不连续（见 :func:`equity_gap_warnings`）。
    """
    if trading_dates is None:
        return []
    try:
        raw_calendar = list(trading_dates)
    except Exception:                       # noqa: BLE001 - 见「异常」
        return []                           # 不可迭代（数字 / 对象），当作没给
    calendar = {day for day in map(_equity_day, raw_calendar) if day is not None}
    if not calendar:
        return []

    items = list(rows) if isinstance(rows, (list, tuple)) else []
    covered = set()
    for item in items:
        if not isinstance(item, Mapping):
            continue
        day = _equity_day(item.get("record_date"))
        if day is not None:
            covered.add(day)
    if not covered:
        return []                           # 没有起点，就没有「中间」可查

    start = min(covered)
    return sorted(day for day in calendar
                  if day >= start and day not in covered)


def _gap_segments(days, rank: Mapping[str, int]) -> list[list[str]]:
    """把缺口日期按**交易日历里的位置**切成连续段。

    为什么不用「日期 +1 天」判断连续：周五与下周一都是交易日，中间只隔着
    周末。按自然日判断会把「周五 + 周一都缺」拆成两段各 1 天，恰好躲过
    「连续 2 天」的门槛 —— 这正是「隔天跑一次」最典型的缺口形状。
    """
    segments: list[list[str]] = []
    previous: int | None = None
    for day in days:
        position = rank.get(day)
        if position is None:
            continue
        if previous is not None and position == previous + 1:
            segments[-1].append(day)
        else:
            segments.append([day])
        previous = position
    return segments


def equity_gap_warnings(rows, trading_dates, *,
                        min_gap_days: int = EQUITY_GAP_MIN_DAYS) -> list[str]:
    """净值中间缺口告警：只有**最长连续段** >= ``min_gap_days`` 才返回一条。

    单日缺失容忍（视为补记失败）；连续缺失说明每日落库任务在漏跑。多段都
    过线时也只报最长的那一段（文案里的总天数仍是全部缺口之和），因为一条
    告警只需要说「最坏的地方断成什么样」，逐段罗列会把报告读成流水账。

    参数:
        rows / trading_dates: 同 :func:`equity_gap_days`。
        min_gap_days: 连续多少天算告警，默认 :data:`EQUITY_GAP_MIN_DAYS`（2）。
            读不出整数（字符串 / bool / None）按默认值；<1 按 1（否则传 0 会
            静默变成「单日也报」，与「单日容忍」的口径相反）。

    返回:
        0 或 1 条，文案固定：

        - 只有一段（总缺口 == 最长段）::

              净值序列有 2 天缺口（连续 2026-11-09 ~ 2026-11-10）

        - 多段::

              净值序列有 3 天缺口（2026-11-09 ~ 2026-11-10，最长连续 2 天）

        「~」两侧各一个空格，日期都是 ``YYYY-MM-DD``。

    异常:
        不抛。缺口检查是体检的加分项，任何失败都退回「没有告警」，不能让它
        把整份体检带下水（「这项没做成」由调用方的取数失败告警负责）。
    """
    try:
        if trading_dates is None:
            return []
        raw_calendar = list(trading_dates)
        gaps = equity_gap_days(rows, raw_calendar)
        if not gaps:
            return []

        minimum = _as_int(min_gap_days, default=EQUITY_GAP_MIN_DAYS)
        if minimum < 1:
            minimum = 1

        calendar = sorted({day for day in map(_equity_day, raw_calendar)
                           if day is not None})
        rank = {day: index for index, day in enumerate(calendar)}
        segments = _gap_segments(gaps, rank)
        if not segments:
            return []

        longest = segments[0]
        for segment in segments[1:]:
            if len(segment) > len(longest):
                longest = segment              # 并列时保留更早那段（先到先得）
        if len(longest) < minimum:
            return []

        total = len(gaps)
        span = f"{longest[0]} ~ {longest[-1]}"
        if total == len(longest):
            return [f"净值序列有 {total} 天缺口（连续 {span}）"]
        return [f"净值序列有 {total} 天缺口（{span}，最长连续 {len(longest)} 天）"]
    except Exception:                       # noqa: BLE001 - 见「异常」
        return []


def equity_coverage(rows, trading_dates) -> dict:
    """从首行日期起重算覆盖率：``{"recorded": n, "expected": m, "ratio": r}``。

    为什么除了缺口还要这一条：缺口规则按「连续段 >= 2 天」判，**隔天落库**
    （每个交易日之间都缺一个交易日）每段都只有 1 天，永远不触发。覆盖率是按
    总量的判据，正好补上这种「一直在跑、一直在漏」的形状。

    口径：``expected`` = 日历里 ``>= rows 最早日期`` 的交易日数，``recorded`` =
    这些日期里真正有记录的天数（非交易日记录不计），``ratio = recorded/expected``。
    ``expected == 0``（rows 为空 / 日历为空 / 日历全在首行之前）时返回 ``{}``。

    异常:
        不抛；解析失败一律按「没有数据」返回 ``{}``。
    """
    try:
        if not trading_dates:
            return {}
        calendar = sorted({day for day in map(_equity_day, trading_dates)
                           if day is not None})
        if not calendar:
            return {}
        have: list[str] = []
        for row in rows or ():
            if not isinstance(row, Mapping):
                continue
            day = _equity_day(row.get("record_date"))
            if day is not None:
                have.append(day)
        if not have:
            return {}
        start = min(have)
        expected_days = [day for day in calendar if day >= start]
        if not expected_days:
            return {}
        recorded = sum(1 for day in expected_days if day in set(have))
        return {"recorded": recorded, "expected": len(expected_days),
                "ratio": recorded / len(expected_days)}
    except Exception:                       # noqa: BLE001 - 见「异常」
        return {}


def equity_coverage_warnings(rows, trading_dates, *,
                             min_ratio: float = EQUITY_COVERAGE_MIN_RATIO,
                             min_days: int = EQUITY_COVERAGE_MIN_DAYS) -> list[str]:
    """覆盖率告警：从首行日起记录比例低于 ``min_ratio`` 时返回一条。

    样本太小不报（``expected < min_days``）：上线头几天 2/3 会被读成「漏了
    三分之一」，其实是序列还没长出来。

    参数:
        rows / trading_dates: 同 :func:`equity_gap_days`。
        min_ratio: 覆盖率下限，默认 :data:`EQUITY_COVERAGE_MIN_RATIO`（0.8）。
            非数值 / NaN / 不在 (0,1] 内按默认值。
        min_days: 期望交易日少于这个数就不判。

    返回:
        0 或 1 条，文案固定::

            净值只记录了 16/20 个交易日（覆盖率 80%）

    异常:
        不抛。
    """
    try:
        stats = equity_coverage(rows, trading_dates)
        if not stats:
            return []
        expected = int(stats["expected"])
        if expected < max(1, _as_int(min_days, default=EQUITY_COVERAGE_MIN_DAYS)):
            return []
        limit = _num(min_ratio)
        if limit is None or not (0.0 < limit <= 1.0):
            limit = EQUITY_COVERAGE_MIN_RATIO
        ratio = float(stats["ratio"])
        if ratio >= limit:
            return []
        return [f"净值只记录了 {int(stats['recorded'])}/{expected} 个交易日"
                f"（覆盖率 {ratio:.0%}）"]
    except Exception:                       # noqa: BLE001 - 见「异常」
        return []


def collect_warnings(*, report: dict, shadow_reports=(), equity_rows=(),
                     trading_dates=None, today=None) -> list[str]:
    """把影子/净值告警并到 ``report["warnings"]`` 之后。

    参数:
        report: :func:`build_report` 的产物；缺 ``warnings`` 键（或值不是
            序列）时按空列表处理。
        shadow_reports: 影子多窗口报告列表；空表示「没算影子」
            （``--no-shadow`` 或计算失败，失败本身由调用方单独报警），
            此时不会凭空多出告警。
        equity_rows: ``get_daily_equity`` 的记录。传 ``None`` 表示「没读到」
            （调用方已自行报 ``净值：读取失败``），这里跳过净值规则，
            避免再补一条误导性的「只有 0 行」。
        trading_dates: 交易日历（``YYYY-MM-DD`` 列表），用于净值中间缺口检查。
            默认 ``None`` = 不做缺口检查（既有调用零变化）。取不到日历时调用方
            传 ``None``，不要传空列表冒充「日历是空的」—— 两者在这里都跳过，
            但含义不同：空列表说的是「这段时间没有交易日」，那本来就不会
            有缺口。缺口检查自身失败只是安静跳过，不影响其它告警。
        today: ``date`` / ISO 字符串，默认 :func:`datetime.date.today`。

    返回:
        新列表（不改 ``report``）：既有告警原序在前，随后影子覆盖不足、影子超额、
        净值缺口、净值覆盖率、净值序列，最后是「日线滞后」（``lag_max`` 超过
        :data:`LAG_WARN_DAYS` 时一条）。覆盖不足排在超额前面，是因为它说的是
        「这个超额不可信」—— 先别信，再谈差多少；缺口/覆盖率排在净值序列前面，
        是因为两端（行数够不够、停没停更）正常时，中间断掉才是唯一的读数。
        没有滞后三键时**一条都不加**（老库降级 / 老夹具的告警条数与 rc 不变）：
        体检对陈旧率只展示、不告警，六成陈旧是轮换常态，告警会天天响。
    """
    data = report if isinstance(report, Mapping) else {}
    existing = data.get("warnings")
    warnings: list[str] = []
    if isinstance(existing, (list, tuple)):
        warnings = [str(item) for item in existing]
    warnings.extend(shadow_coverage_warnings(shadow_reports))
    warnings.extend(shadow_warnings(shadow_reports))
    if equity_rows is not None:
        # 缺口排在「行数/停更」前面：先读「中间断了哪里」，再读「两端怎么
        # 样」。没有交易日历（或取不到）就整条跳过 —— 既有调用零变化。
        if trading_dates is not None:
            try:
                warnings.extend(equity_gap_warnings(equity_rows, trading_dates))
            except Exception:               # noqa: BLE001 - 缺口失败不影响体检
                pass
            # 覆盖率紧跟缺口：缺口说「断成什么样」，覆盖率说「总体上漏了多少」，
            # 后者负责「隔天落库」这种每段只缺 1 天、缺口规则永远抓不到的形状。
            try:
                warnings.extend(equity_coverage_warnings(equity_rows, trading_dates))
            except Exception:               # noqa: BLE001 - 同上
                pass
        today_date = _parse_date(today) or date.today()
        warnings.extend(equity_warnings(equity_rows, today_date))
    # 日线滞后压最后：它说的不是「今天怎么样」，而是「刷新路径把谁漏掉了」，
    # 属于要去改轮换配额的那一类。没有滞后三键时一个字都不加。
    lag_warning = staleness_warning(data)
    if lag_warning:
        warnings.append(lag_warning)
    return warnings


# ── 公开 API：文本报表 ─────────────────────────────────────────────────────

LINE_WIDTH = 100
_HEADER = "=" * 70
_DIVIDER = "-" * 70


def _fmt(value: Any, digits: int = 2) -> str:
    number = _num(value)
    if number is None:
        return "-"
    return f"{number:.{digits}f}"


def _fmt_int(value: Any) -> str:
    number = _num(value)
    return "-" if number is None else str(int(number))


def _clip_line(text: str, width: int = LINE_WIDTH) -> str:
    """截到 ``width`` 个字符；真截断时用 ``…`` 收尾（截后仍 <= width）。"""
    if len(text) <= width:
        return text
    return text[:width - 1] + "…"


def _display_width(text: str) -> int:
    """终端显示列数：东亚全角/宽字符算 2 列，其它算 1 列。

    :func:`_clip_line` 按 ``len()`` 截，对纯 ASCII 够用；这一批新行有中文、
    全角括号与全角竖线，30 个汉字在终端占 60 列，``len()`` 会严重低估。
    """
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def _clip_display(text: str, width: int = LINE_WIDTH) -> str:
    """按**显示列**截到 ``width``；真截断时用 ``…`` 收尾（截后仍 <= width 列）。"""
    if _display_width(text) <= width:
        return text
    limit = width - 1                      # 给 ``…`` 留一列
    used = 0
    kept: list[str] = []
    for ch in text:
        step = 2 if unicodedata.east_asian_width(ch) in "WF" else 1
        if used + step > limit:
            break
        kept.append(ch)
        used += step
    return "".join(kept) + "…"


def _no_trade_line(report) -> str:
    """「为什么没买」一行；不需要渲染时返回空串（缺键 / None / 非 str / 空白）。

    ``no_trade_reason`` 自己已经带 ``为什么没买：`` 前缀（空仓日报正文直接用它），
    报表这里先剥掉前缀，再按既有标签的「标签 + 两个空格」拼，免得同一句出现两遍。
    ``为什么没买`` 是 5 个汉字（10 列，与既有标签块同宽），所以后面只补 2 个空格。
    """
    data = report if isinstance(report, Mapping) else {}
    reason = data.get("no_trade_reason")
    if not isinstance(reason, str) or not reason.strip():
        return ""
    body = reason.strip()
    for prefix in ("为什么没买：", "为什么没买:"):
        rest = body[len(prefix):].strip()
        if body.startswith(prefix) and rest:
            body = rest
            break
    return _clip_line(f"为什么没买  {body}")


def funnel_line(report) -> str:
    """「漏斗」一行；``report`` 里没有 funnel 视图时返回空串。

    只读 ``report["funnel"]``，不重新读台账 —— 文本报表与 ``--json`` 因此
    天然同源。渲染口径与日报那一行逐条一致::

        漏斗：候选 15 → 买入 4 → 风控通过 0/4（大盘防御 4）

    被拦数为 0、或被拦行都没写理由（``reject_label`` 空）时**不写括号**。
    数字缺失 / 脏值时整行不出现（缺 ``candidates``/``buys``/``passed`` 说明
    这份 dict 不是 :func:`summarize_funnel` 产的，猜一个反而更糟）。
    """
    data = report if isinstance(report, Mapping) else {}
    funnel = data.get("funnel")
    if not isinstance(funnel, Mapping):
        return ""
    candidates = _num(funnel.get("candidates"))
    buys = _num(funnel.get("buys"))
    passed = _num(funnel.get("passed"))
    if candidates is None or buys is None or passed is None:
        return ""
    line = (f"漏斗：候选 {int(candidates)} → 买入 {int(buys)}"
            f" → 风控通过 {int(passed)}/{int(buys)}")
    rejected = _num(funnel.get("rejected"))
    label = _text(funnel.get("reject_label"))
    count = _num(funnel.get("reject_count"))
    if (rejected is not None and rejected > 0 and label
            and count is not None and count > 0):
        line += f"（{label} {int(count)}）"
    return _clip_line(line)


def failures_line(report) -> str:
    """「分析失败」一行；``report`` 里没有 failures 视图时返回空串。

    只读 ``report["failures"]["line"]``，不重新读台账 —— 文本报表与 ``--json``
    因此天然同源。行文本由 :func:`summarize_failures` 的读数拼出::

        分析失败：近 7 天 2/165（1.2%）

    窗口里 0 条 real 行时 ``line`` 是空串；``build_report`` 也不会挂
    ``failures`` 键。``line`` 缺失 / 非字符串同样整行不出现（不猜）。
    """
    data = report if isinstance(report, Mapping) else {}
    block = data.get("failures")
    if not isinstance(block, Mapping):
        return ""
    return _clip_line(_text(block.get("line")) or "")


def deep_slot_line(report: dict) -> str:
    """「今天深析给了谁」一行；``report`` 里没有 deep_slot 视图时返回空串。

    只读 ``report["deep_slot"]``，不重新读台账 —— 文本报表与 ``--json`` 因此
    天然同源。渲染口径::

        深析：今日 1 只（策略 random｜688772）
        深析：今日 1 只（688772）
        深析：今日 3 只（策略 random｜688772、688411、688518）
        深析：今日 5 只（策略 random｜688772、688411、688518 等 5 只）

    策略未知（``strategy_known`` 为假）时省略「策略 xxx｜」这一段，不把配置里
    的脏值搬上报表；``count <= 0`` / 没有可用代码时整行不出现（不硬凑括号）。

    行宽：本文件没有终端显示宽度助手，这里按 ``len()`` 近似（与 :func:`_clip_line`
    及报表末尾的 ``line[:LINE_WIDTH]`` 同一口径）；本行最多 3 个代码 + 一句
    「等 N 只」，正常长度远小于 100。
    """
    data = report if isinstance(report, Mapping) else {}
    block = data.get("deep_slot")
    if not isinstance(block, Mapping):
        return ""
    count = _as_int(block.get("count"))
    if count <= 0:
        return ""

    raw_codes = block.get("codes")
    codes: list[str] = []
    if isinstance(raw_codes, (list, tuple)):
        for code in raw_codes:
            text = _text(code)
            if text is not None:
                codes.append(text)
    # 最多 3 个，也不超过 count（手写 dict 里两者可能不一致）：报的是「今天
    # 深析了 N 只」，多印出来的代码会跟 N 打架。
    codes = codes[:min(3, count)]
    if not codes:
        return ""

    body = "、".join(codes)
    if count > len(codes):
        body += f" 等 {count} 只"
    strategy = _text(block.get("strategy"))
    if block.get("strategy_known") and strategy:
        body = f"策略 {strategy}｜{body}"
    return _clip_line(f"深析：今日 {count} 只（{body}）")


def deep_dormant_line(report: dict) -> str:
    """「深析已连续 N 天 0 次」一行；没有这块 / 没到门槛时返回空串。

    只读 ``report["deep_dormant"]``（:func:`summarize_deep_dormant` 的读数）和
    当天的 ``report["funnel"]``，不重新读台账 —— 文本报表与 ``--json`` 因此
    天然同源。渲染口径::

        深析空转：已连续 24 天 0 次（跳过闸门：无可执行候选）
        深析空转：已连续 5 天 0 次（无深析行）

    归因只看**当天**的漏斗：候选全被风控拦下（``rejected > 0`` 且
    ``passed == 0``）→ 深析名额本来就会被整批跳过，写「跳过闸门」；否则说明
    当天确实跑过分析、只是没走深析，写「无深析行」。漏斗缺失 / 类型不对时退回
    「无深析行」—— 「不知道」不该冒充成一个具体的闸门原因。

    行宽：与 :func:`deep_slot_line` 同一口径（``len()`` 近似 + :func:`_clip_line`），
    因此也 <= :data:`LINE_WIDTH`。
    """
    data = report if isinstance(report, Mapping) else {}
    block = data.get("deep_dormant")
    if not isinstance(block, Mapping):
        return ""
    days = _as_int(block.get("days"))
    if days < DEEP_DORMANT_MIN_DAYS:
        return ""                           # 没到门槛：与「没有这块」一样不出行
    funnel = data.get("funnel")
    if (isinstance(funnel, Mapping)
            and _as_int(funnel.get("rejected")) > 0
            and _as_int(funnel.get("passed")) == 0):
        reason = "跳过闸门：无可执行候选"
    else:
        reason = "无深析行"
    return _clip_line(f"深析空转：已连续 {days} 天 0 次（{reason}）")


def pairs_line(report) -> str:
    """「深度 vs 快速配对」一行；``report`` 里没有 pairs 视图时返回空串。

    只读 :func:`summarize_pairs` 的读数，不重新读台账 —— 文本报表和 ``--json``
    因此天然同源。渲染口径::

        配对：3/10 次（暂无可比样本）
        配对：3/10 次（一致 1/2，95% 区间 0.10–0.91）

    分母固定 :data:`PAIR_TARGET`：攒够 10 对之前，这一行回答的是「还差多少」
    而不是「一致率是多少」。区间取 ``agreement_ci`` 的 Wilson 上下界、保留两位
    小数；上下界缺失（无可比样本时是 ``(None, None)``）就整段省略，不印 ``n/a``
    —— 那句话已经在括号前半句里了。

    行宽：与 :func:`track_line` 同一口径（``len()`` 近似 + :func:`_clip_line`），
    因此也 <= :data:`LINE_WIDTH`。
    """
    data = report if isinstance(report, Mapping) else {}
    block = data.get("pairs")
    if not isinstance(block, Mapping):
        return ""
    total = _as_int(block.get("n"))
    if total <= 0:
        return ""                           # 空台账：与「没有这一块」一样不出行
    comparable = _as_int(block.get("comparable"))
    if comparable <= 0:
        return _clip_line(f"配对：{total}/{PAIR_TARGET} 次（暂无可比样本）")

    hits = _as_int(block.get("agreement_hits"))
    low = _num(block.get("ci_low"))
    high = _num(block.get("ci_high"))
    interval = ""
    if low is not None and high is not None:
        interval = f"，95% 区间 {_fmt(low)}–{_fmt(high)}"
    return _clip_line(
        f"配对：{total}/{PAIR_TARGET} 次（一致 {hits}/{comparable}{interval}）")


def staleness_line(report) -> str:
    """「日线」那一行；没有这块 / 没到门槛时返回空串。双形态，按滞后键分流。

    只读 ``report["staleness"]``（:func:`summarize_staleness` 的读数），不重新
    取数 —— 文本报表与 ``--json`` 因此天然同源。渲染口径::

        日线滞后：中位 1 天｜p90 4 天｜最长 12 天（相对 2026-11-23）   # 有新读数
        日线滞后：中位 1 天｜p90 4 天｜最长 12 天                     # 没有日期
        日线陈旧：495/777 只（63.7%｜最新交易日 2026-11-20｜最旧 2026-09-10）

    **判定顺序**（先滞后、后比例，二者互不回退）：

    1. 滞后口径：``lag_median`` / ``lag_p90`` / ``lag_max`` **三键齐全且都是
       非负 int** 时成立（见 :func:`_lag_triplet`）。此时只看
       ``lag_max > LAG_WARN_DAYS``：没超就返回空串，**不**再退回比例口径
       —— 新读数说「最长 6 天」，比例还挂在 63.7%，回退会天天印一条自相矛盾的
       行。括号里的「相对 <日>」取 ``last_trading_day``（语义是最后结算日），
       空 / 脏时整段省略。
    2. 降级口径：三键缺一 / 脏一个 → 逐字节沿用今天的比例口径。陈旧率
       **超过** :data:`STALE_RATIO_WARN` 才出行；行里陈旧只数 / 池子只数、
       占比、最新交易日三项必须都在，缺一项就整行不出（那张表不是本视图产的，
       猜一个反而更糟）。``oldest_day`` 为空串时省略「｜最旧 …」这一段。

    行宽：按 ``len()`` 近似（与 :func:`_clip_line` 及报表末尾的
    ``line[:LINE_WIDTH]`` 同一口径）。两种形态的示例行都远在 :data:`LINE_WIDTH`
    以内；只有日期字段本身是脏值（超长串）时 :func:`_clip_line` 才会动手，
    截掉的是尾巴上的日期段 —— 前面那几项才是这一行的论点。
    """
    data = report if isinstance(report, Mapping) else {}
    block = data.get("staleness")
    if not isinstance(block, Mapping):
        return ""
    lags = _lag_triplet(block)
    if lags is not None:
        median, p90, worst = lags
        if worst <= LAG_WARN_DAYS:
            return ""                       # 两周内轮到过：不占一行
        # 基准日优先用 `lag_basis`（滞后的真实基准 = 最后结算日）；
        # `last_trading_day` 是「今天」，拿它拼「相对 …」会差一天。
        last_day = _text(block.get("lag_basis")) or _text(block.get("last_trading_day"))
        relative = f"（相对 {last_day}）" if last_day else ""
        return _clip_line(
            f"日线滞后：中位 {median} 天｜p90 {p90} 天｜最长 {worst} 天{relative}")
    ratio = _num(block.get("stale_ratio"))
    if ratio is None or ratio <= STALE_RATIO_WARN:
        return ""                           # 没超门槛：与「没有这块」一样不出行
    symbols = _as_int(block.get("symbols"))
    stale_count = _as_int(block.get("stale_count"))
    last_day = _text(block.get("last_trading_day"))
    if symbols <= 0 or stale_count < 0 or last_day is None:
        return ""                           # 三项缺一：不硬凑一行读数
    oldest_day = _text(block.get("oldest_day"))
    tail = f"｜最旧 {oldest_day}" if oldest_day else ""
    return _clip_line(
        f"日线陈旧：{stale_count}/{symbols} 只"
        f"（{ratio * 100:.1f}%｜最新交易日 {last_day}{tail}）")


def staleness_warning(report) -> str:
    """「日线滞后」告警；没有滞后读数 / 没超门槛时返回空串。

    只认滞后口径（``lag_max > LAG_WARN_DAYS``）：新读数说「最长 12 个交易日
    没更新」时，光在报表末尾印一行还不够 —— 它必须进 ``warnings``，才能把
    退出码顶成 1（``rc 只由 warnings 决定``，见模块 docstring）。

    没有滞后三键时返回空串，**不**改回比例口径：体检今天对陈旧率只展示、
    不告警（老库降级 / 老夹具的警告条数与 rc 必须逐字节不变）。比例口径下
    「六成陈旧」是轮换常态，一天一条会把 rc 永久顶成 1，告警就废了。
    """
    data = report if isinstance(report, Mapping) else {}
    block = data.get("staleness")
    if not isinstance(block, Mapping):
        return ""
    lags = _lag_triplet(block)
    if lags is None:
        return ""                           # 老库 / 老夹具：维持今天的「不告警」
    median, _p90, worst = lags
    if worst <= LAG_WARN_DAYS:
        return ""
    return f"日线滞后：最长 {worst} 个交易日没有更新（中位 {median} 天）"


def screening_status_line(report) -> str:
    """「最新一份筛选是什么状态」一行；正常日 / 没有该视图时返回空串。

    只读 ``report["screening_status"]``（:func:`summarize_screening_status` 的
    读数），不重新取数 —— 文本报表与 ``--json`` 因此天然同源。渲染口径::

        选股：2026-11-23 行情异常（行情源返回的整列价格为空（已重试 1 次）｜候选 0）
        选股：2026-11-23 选股失败（…｜候选 0）

    这一行解释的正是上一行「可执行 现状 0 天」：不是市场没票，而是这份筛选
    结果本身不可信。``message`` 为空时只留状态与候选数，不印空括号。

    行宽：按显示列截断（中文/全角符号算 2 列），<= :data:`LINE_WIDTH`。
    """
    data = report if isinstance(report, Mapping) else {}
    block = data.get("screening_status")
    if not isinstance(block, Mapping):
        return ""
    status = _text(block.get("status"))
    if status is None:
        return ""
    day = _text(block.get("date")) or "-"
    label = SCREENING_STATUS_LABELS.get(status, "异常")
    message = _text(block.get("message"))
    detail = f"{message}｜" if message else ""
    return _clip_display(
        f"选股：{day} {label}（{detail}候选 {_as_int(block.get('candidates'))}）")


def screening_status_warning(view: Any) -> str:
    """把异常态视图变成一条 warning；``view`` 不合法时返回空串。

    前缀沿用既有告警的 ``<主题>：`` 体例::

        选股异常：2026-11-23 degraded（行情源返回的整列价格为空（已重试 1 次））

    进 ``warnings`` 是刻意的：体检的 rc 只由 ``warnings`` 决定（0 绿 / 1 有
    告警 / 2 取数失败），「筛选没跑成」必须能把 rc 顶成 1，否则又静默了。
    只截 ``message``；整行按显示列再截一次，并给 ``format_report`` 的
    ``"  - "`` 前缀留 4 列预算。
    """
    if not isinstance(view, Mapping):
        return ""
    status = _text(view.get("status"))
    if status is None:
        return ""
    day = _text(view.get("date")) or "-"
    message = _text(view.get("message"))
    detail = f"（{_clip_display(message, SCREENING_MESSAGE_WIDTH)}）" if message else ""
    return _clip_display(f"选股异常：{day} {status}{detail}", LINE_WIDTH - 4)


def _fmt_signed(value: Any, digits: int = 2) -> str:
    """带符号的定点数：正数带 ``+``、负数带 ``-``、零不带号、缺失 ``n/a``。

    与 :func:`_fmt` 的区别只在两处：缺失不用 ``-``（报表里 ``-`` 已经是「字段
    没有」的既有记号，这里要能区分「没有样本」和「就是负号」），以及零不写成
    ``+0.00``/``-0.00``（「正数带 +」不包含 0，负零更是个脏输出）。
    """
    number = _num(value)
    if number is None:
        return "n/a"
    rounded = round(number, digits)
    if rounded == 0:
        return f"{0:.{digits}f}"
    sign = "+" if rounded > 0 else "-"
    return f"{sign}{abs(rounded):.{digits}f}"


def _horizon_int(value: Any) -> int | None:
    """持有期键：``int`` 直接用；被 JSON 往返成 ``"5"`` 的也认（引擎的展示约定）。"""
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 1 else None


def _track_horizon_cell(horizons: Mapping, horizon: int) -> Mapping:
    """取某一期的汇总 cell；JSON 往返过的键是字符串，两种都认。"""
    for key in (horizon, str(horizon)):
        cell = horizons.get(key)
        if isinstance(cell, Mapping):
            return cell
    return {}


def track_line(report) -> str:
    """「推荐留痕」一行；``report`` 里没有 track 视图时返回空串。

    只读 ``report["track"]``，不重新读台账 —— 文本报表和 ``--json`` 因此天然
    同源。展示周期优先 5 日（历史复盘和告警都用它）；只有别的周期时退到最小
    的那个，并在行内写明是几日的超额。缺行数/日期/样本时写 ``n/a``，不猜 0。

    公开给日报复用：``backend.job_defs._track_line_for_report`` 用它把同一份
    台账视图渲染成日报正文里的那一行；``_track_line`` 保留为别名，既有内部
    调用与老测试继续可用。
    """
    data = report if isinstance(report, Mapping) else {}
    track = data.get("track")
    if not isinstance(track, Mapping):
        return ""

    rows = _num(track.get("rows"))
    rows_text = "n/a" if rows is None else str(int(rows))
    latest = _text(track.get("latest_day")) or "n/a"

    horizons = track.get("horizons")
    horizons = horizons if isinstance(horizons, Mapping) else {}
    periods = sorted({number for number in map(_horizon_int, horizons.keys())
                      if number is not None})
    horizon = 5 if 5 in periods else (periods[0] if periods else 5)
    cell = _track_horizon_cell(horizons, horizon)

    excess = _num(cell.get("mean_excess"))
    excess_text = "n/a" if excess is None else f"{_fmt_signed(excess)}pp"
    sample = _num(cell.get("n"))
    sample_text = "n/a" if sample is None else str(int(sample))
    return _clip_line(
        f"留痕：{rows_text} 行｜最新 {latest}"
        f"｜{horizon} 日超额 {excess_text}（n={sample_text}）")


# 兼容旧名：既有内部调用与老测试继续可用。
_track_line = track_line


# ── 分数稳定性（读离线产物；读不到就安静降级）────────────────────────────

#: 分数稳定性产物的默认位置：``score_stability.py --json`` 那一整份输出。
#: 为什么读产物而不是在体检里现算：多档回放（六个滞后 × 二十天）要二十分钟，
#: 而体检每天被拉起好几次 —— 把「一行旁注」变成「跑一次回放」是不能接受的。
#: 相对路径按**进程 cwd** 解析（体检一般从仓库根拉起）；``--stability-json``
#: 可以指到任何地方。
STABILITY_DEFAULT_PATH = Path("data/score_stability_latest.json")
#: 半衰期门槛：ρ 均值跌破它，就认为「换个滞后口径，排名基本站不住」。
STABILITY_HALF_LIFE_RHO = 0.5
#: 报表最多列几档（lag 最小的三档）；再往后读的人也不会逐档看。
STABILITY_MAX_LADDERS = 3


def _stability_unavailable() -> dict:
    """不可用时的中性形状：``line`` 是空串，所以文本报表逐字节不变。"""
    return {"available": False, "line": "", "ladders": [], "half_life": None}


def _stability_ladders(raw: Any) -> list[dict]:
    """``ladders`` → 只留「lag 正整数 + rho_mean 有限数」的条目。

    规则（全部有意为之）：

    - ``lag`` 用 :func:`_lag_days` 读：只认非负整值 int（JSON 整值 float 也
      认），``True`` / ``"2"`` / ``2.5`` 一律丢弃。为什么挑剔：``True`` 会被
      ``int()`` 当成 1，混进来就是一条凭空的「lag1 档」；
    - ``rho_mean`` 用 :func:`_num` 读：``None`` / NaN / ±inf / 字符串都丢弃
      —— 它们不是「很小的相关系数」，是没测出来；
    - 按 ``lag`` 升序；同一 ``lag`` 出现多次时**后者胜**（产物可能是重跑后
      追加的，后写入的那份才是新读数）；
    - ``days`` 缺失 / 脏时记 ``None``，报表据此写 ``?``（不猜 0 天）。
    """
    picked: dict[int, dict] = {}
    for item in raw or ():
        if not isinstance(item, Mapping):
            continue
        lag = _lag_days(item, "lag")
        if lag is None or lag <= 0:
            continue
        rho = _num(item.get("rho_mean"))
        if rho is None:
            continue
        picked[lag] = {"lag": lag, "days": _lag_days(item, "days"),
                       "rho_mean": rho}
    return [picked[lag] for lag in sorted(picked)]


def _stability_half_life(ladders: Any) -> int | None:
    """第一个 ``rho_mean < 0.5`` 的 lag；一档都没跌破就是 ``None``（未测出）。

    「半衰期」= 名次掉到五成以下的那个滞后天数。``ladders`` 必须是已升序的
    可用档位；空列表 / 全在门槛以上都返回 ``None``，报表写「半衰期未测出」
    —— 不拿 ``0`` 或「大于窗口」冒充一个读数。
    """
    for item in ladders or ():
        if item["rho_mean"] < STABILITY_HALF_LIFE_RHO:
            return item["lag"]
    return None


def _stability_render(ladders: Any, half_life: int | None) -> str:
    """渲染那一行；没有可列档位时返回空串（调用方据此决定追不追加）。

    口径::

        分数稳定性：lag1 ρ=0.61（20 天）、lag5 ρ=0.17（20 天）；半衰期约 2 个交易日

    只列 lag 最小的三档、两位小数：这一行是旁注，不是报表主体 —— 六档全列
    会把它撑成第二张表。``days`` 缺失写 ``?``（宁可说「不知道多少天」，也
    不拿 0 冒充测量天数）。
    """
    items = list(ladders or ())[:STABILITY_MAX_LADDERS]
    if not items:
        return ""
    parts = []
    for item in items:
        days = item.get("days")
        days_text = (str(days) if isinstance(days, int)
                     and not isinstance(days, bool) else "?")
        parts.append(f"lag{item['lag']} ρ={item['rho_mean']:.2f}（{days_text} 天）")
    tail = (f"半衰期约 {half_life} 个交易日" if half_life is not None
            else "半衰期未测出")
    return _clip_line("分数稳定性：" + "、".join(parts) + "；" + tail)


def stability_summary(path: Any = None) -> dict:
    """读分数稳定性产物，压成报表 / ``--json`` 共用的一小块。

    参数 ``path``：产物文件；``None`` 用 :data:`STABILITY_DEFAULT_PATH`。

    Returns:
        ``{"available": bool, "line": str,
        "ladders": [{"lag": int, "days": int | None, "rho_mean": float}, ...],
        "half_life": int | None}``。

        - ``available``：文件读得动、是 JSON 对象、且 ``ladders`` 是列表时为
          ``True``；文件不在 / 读不动 / JSON 坏 / 不是对象 / ``ladders`` 不是
          列表时整块是 :func:`_stability_unavailable`（全 False、空串、空表）。
          **形状合法但一条可用档位都没有**时仍是 ``available=True`` + 空
          ``ladders`` + 空 ``line``：文件确实在，只是里面没有能读的读数 ——
          这两件事分开说，读 JSON 的人才知道该去查产物还是查口径。
        - ``line``：见 :func:`_stability_render`；不可用 / 无可用档位时是空串。
        - ``half_life``：第一个 ρ<0.5 的 lag（见 :func:`_stability_half_life`）。

    绝对不抛、绝对不打印：体检是「生产出问题时最后还能跑的那个脚本」，一节
    旁注读不到只能少一行，不能把整份报表带崩、也不许往 stderr 写字（既有
    用例断言「全绿时 stderr 为空」）。这一块也**不进 warnings**、不动 rc。
    """
    try:
        target = STABILITY_DEFAULT_PATH if path is None else Path(os.fspath(path))
        with open(target, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except Exception:                       # noqa: BLE001 - 读不到就是没有这一节
        return _stability_unavailable()
    if not isinstance(payload, Mapping):
        return _stability_unavailable()
    raw = payload.get("ladders")
    if not isinstance(raw, (list, tuple)):
        return _stability_unavailable()
    ladders = _stability_ladders(raw)
    half_life = _stability_half_life(ladders)
    return {"available": True, "line": _stability_render(ladders, half_life),
            "ladders": ladders, "half_life": half_life}


def _stability_text(block: Any) -> str:
    """从 report 的 ``stability`` 块里取那一行；没有 / 不可用时返回空串。

    先认块里已经算好的 ``line``（``build_report`` 存的就是
    :func:`stability_summary` 的原样结果，文本报表与 ``--json`` 因此天然
    同源）；块里只有 ``ladders``（手写夹具）时按同一套口径现渲染。
    """
    if not isinstance(block, Mapping):
        return ""
    stored = _text(block.get("line"))
    if stored:
        return _clip_line(stored)
    if block.get("available") is False:
        return ""
    ladders = _stability_ladders(block.get("ladders"))
    return _stability_render(ladders, _stability_half_life(ladders))


def stability_line(path: Any = None) -> str:
    """分数稳定性一行；不可用时返回**空串**（调用方据此决定不追加）。

    参数双形态，渲染口径只有一套：

    - 传 ``Mapping``：当作 report，只读 ``report["stability"]``，**不碰
      文件** —— ``format_report`` 走的就是这条（渲染期读文件会让「同样的
      report 渲染出不同文本」，也会让既有「未知键不影响输出」的契约失效）；
    - 传路径 / ``None``：读产物，等价于 ``stability_summary(path)["line"]``。

    返回值保证 <= :data:`LINE_WIDTH`，与报表其它行同一口径。
    """
    if isinstance(path, Mapping):
        return _stability_text(path.get("stability"))
    return stability_summary(path)["line"]


def format_report(report: dict) -> str:
    """定宽文本报表；每行 <=100 字符，分隔线只用 ASCII 的 = 和 -。

    ``report["no_trade_reason"]`` 非空时，在「单笔预算」之后补一行「为什么没买」；
    ``report["screening_status"]`` 是映射时，在「可执行」之后补一行「选股」——
    解释「现状 0 天」是筛选/行情异常，而不是市场没票；
    ``report["funnel"]`` 是映射时紧跟其后补一行「漏斗」；``report["track"]`` 是
    映射时再补一行「推荐留痕」；``report["failures"]`` 是映射且 ``line`` 非空时，
    在**最后一行之后**补一行「分析失败」；``report["deep_slot"]`` 有深析标的时
    再补一行「深析」；``report["deep_dormant"]`` 的 ``days`` 到了门槛时补最后
    一行「深析空转」（``深析空转：已连续 N 天 0 次（…）``）；``report["pairs"]``
    是映射且 ``n > 0`` 时再在**所有既有行之后**补一行「配对」；``report["staleness"]``
    有新口径（滞后三键齐全）时按 :data:`LAG_WARN_DAYS` 判断，否则按陈旧率是否超过
    :data:`STALE_RATIO_WARN` 判断，补**最后**一行「日线滞后 / 日线陈旧」。
    ``report["stability"]`` 是映射且 ``line`` 非空时再补最后一行「分数稳定性」
    （产物不在 / 读不动时 ``line`` 是空串 → 整份输出逐字节不变）。这几项缺
    失 / None / 类型不对 / 没到门槛时，整份输出逐字节不变。

    只读 ``report``，不重新取数 —— 单测可以拿一个手写 dict 直接渲染。分数稳定性
    那一行也只读 ``report["stability"]`` 里现成的读数，渲染期**不**读产物文件。
    """
    data = report if isinstance(report, Mapping) else {}
    bars = data.get("bars") if isinstance(data.get("bars"), Mapping) else {}
    screening = data.get("screening") if isinstance(data.get("screening"), Mapping) else {}
    account = data.get("account") if isinstance(data.get("account"), Mapping) else {}
    regime = data.get("regime") if isinstance(data.get("regime"), Mapping) else {}
    counts = screening.get("regime_counts")
    counts = counts if isinstance(counts, Mapping) else {}
    warnings = data.get("warnings")
    warnings = [str(w) for w in warnings] if isinstance(warnings, (list, tuple)) else []

    newest = bars.get("newest") or "-"
    fresh_days = bars.get("fresh_days")
    bars_state = "过期" if bars.get("stale") else "正常"
    screening_days = _fmt_int(screening.get("days"))
    # 只在真有一句话时插入，否则整份报表逐字节不变（位置：单笔预算之后、分隔线之前）。
    reason_line = _no_trade_line(data)
    # 「离买入还差」：`build_report` 已经算好（模块缺席时是空视图），这里只取
    # 现成的字符串，不在渲染期再调一次模型。
    resume = data.get("resume") if isinstance(data.get("resume"), Mapping) else {}
    resume_line = _clip_line(_text(resume.get("line")) or "")
    # 推荐留痕：台账缺失（部署里还没有这个文件）时整行为空，报表逐字节不变。
    track_text = track_line(data)
    # 信号漏斗：只读 ``report["funnel"]``（当天没信号时整块缺席 → 整行不出现）。
    funnel_text = funnel_line(data)
    # 分析失败：只读 ``report["failures"]["line"]``（窗口里没失败行时整行不出现）。
    failure_text = failures_line(data)
    # 今日深析：只读 ``report["deep_slot"]``（当天没有 deep 行时整块缺席）。
    deep_text = deep_slot_line(data)
    # 深析空转：只读 ``report["deep_dormant"]``（连续空转没到门槛时整块缺席）。
    dormant_text = deep_dormant_line(data)
    # 深析配对：只读 ``report["pairs"]``（没有台账 / 空台账时整块缺席）。
    pairs_text = pairs_line(data)
    # 日线陈旧：只读 ``report["staleness"]``（没到门槛时整行不出现；有滞后
    # 三键时看 ``lag_max``，否则按陈旧率）。
    stale_text = staleness_line(data)
    # 筛选状态：只读 ``report["screening_status"]``（正常日整块缺席 → 整行不出现）。
    status_text = screening_status_line(data)
    # 测试库残留：只在真有残留或真有「按路径删库」的落点时补一行（健康时整行为空）。
    fd_text = fd_issue_line(data)
    # 分数稳定性：只读 ``report["stability"]["line"]``（产物不在时块里是空串）。
    stability_text = stability_line(data)

    lines = [
        _HEADER,
        "生产体检报告",
        _HEADER,
        (f"日线      最新 {newest}  新鲜度 {_fmt_int(fresh_days)} 天  "
         f"覆盖 {_fmt_int(bars.get('codes'))} 只  {bars_state}"),
        (f"筛选      最近 {screening_days} 天  有档位 {_fmt_int(screening.get('with_regime'))} 天  "
         f"最新 {screening.get('last_date') or '-'}"),
        (f"档位分布  进攻 {_fmt_int(counts.get('进攻', 0))}  "
         f"中性 {_fmt_int(counts.get('中性', 0))}  "
         f"防御 {_fmt_int(counts.get('防御', 0))}  "
         f"未知 {_fmt_int(counts.get('未知', 0))}"),
        (f"可执行    现状 {_fmt_int(screening.get('executable_now'))} 天  "
         f"只看买得起 {_fmt_int(screening.get('executable_affordability_only'))} 天  "
         f"防御放宽宽基 {_fmt_int(screening.get('executable_defense_etf'))} 天"),
        *([status_text] if status_text else []),
        (f"账户      净投入 {_fmt(account.get('total_investment'))} 元  "
         f"可用 {_fmt(account.get('available_cash'))} 元  "
         f"市值 {_fmt(account.get('total_current_value'))} 元  "
         f"持仓 {_fmt_int(account.get('holdings'))} 只"),
        (f"大盘      {regime.get('regime') or '-'}  "
         f"allow_buy={regime.get('allow_buy')}  "
         f"收盘 {_fmt(regime.get('close'))}  "
         f"MA20 {_fmt(regime.get('ma20'))}  "
         f"MA60 {_fmt(regime.get('ma60'))}  "
         f"回撤 {_fmt(regime.get('drawdown_pct'))}%"),
        *([resume_line] if resume_line else []),
        f"单笔预算  {_fmt(data.get('budget'))} 元",
        *([reason_line] if reason_line else []),
        *([funnel_text] if funnel_text else []),
        *([track_text] if track_text else []),
        _DIVIDER,
    ]

    if warnings:
        lines.append(f"告警      {len(warnings)} 条")
        lines.extend(f"  - {warning}" for warning in warnings)
    else:
        lines.append("告警      无")

    lines.append(_DIVIDER)
    lines.append("每日明细（末尾三列是 0/1 标记，逐日求和 = 上面的「天」数）")
    lines.append("日期        档位  候选  买得起  过线  宽基  现状  只看钱  防御放宽")
    rows = screening.get("per_day")
    rows = rows if isinstance(rows, (list, tuple)) else []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        lines.append(
            f"{str(row.get('date') or '-'):<10}  "
            f"{str(row.get('regime') or '-'):<4}  "
            f"{_fmt_int(row.get('n')):>4}  "
            f"{_fmt_int(row.get('affordable')):>6}  "
            f"{_fmt_int(row.get('passing')):>4}  "
            f"{_fmt_int(row.get('broad')):>4}  "
            f"{_fmt_int(row.get('executable_now')):>4}  "
            f"{_fmt_int(row.get('executable_affordability_only')):>6}  "
            f"{_fmt_int(row.get('executable_defense_etf')):>8}")

    # 分析失败是「这台机器最近有没有在分析」的旁注：放在**最后一行之后**，
    # 不插进上面按天 / 按块的读数中间（那里每一行都属于同一天的快照）。
    if failure_text:
        lines.append(failure_text)

    # 深析分配同样是旁注，排在「分析失败」之后：最后一行始终是「今天」的
    # 一句话，而不是按天快照的一部分。
    if deep_text:
        lines.append(deep_text)

    # 深析空转排在最后：它说的是「连续多少天」，是整份报表里唯一跨天的一句
    # 旁注，放在所有逐日读数与逐块读数之后才不会被当成又一条当天快照。
    if dormant_text:
        lines.append(dormant_text)

    # 深析配对排在所有行之后：它说的是「这段时间攒了多少对、一致率多少」，
    # 既不是某一天的快照，也不是「连续多少天」的空转旁注，放在最末才不会被
    # 读成又一条当天读数。
    if pairs_text:
        lines.append(pairs_text)

    # 日线陈旧压在最末：前面每一行说的都是「今天怎么样」，只有这一行说的是
    # 「池子里有多少只的日线根本还没到今天」。读报表的人从上往下读，最后落下
    # 的一眼就是「六成是旧帧」—— 这正是要让人看见的那件事。
    if stale_text:
        lines.append(stale_text)

    # 测试库残留压在最末：它既不是当天的读数，也不是业务指标，而是「这台机器
    # 自己的卫生」。健康时整行不出现，报表与之前逐字节相同。
    if fd_text:
        lines.append(fd_text)

    # 分数稳定性压在最末：它说的是「换个滞后口径，名次还站不站得住」，既不是
    # 某一天的快照，也不是某段窗口的统计 —— 和「日线滞后」一样是给整份报表
    # 收尾的一句旁注。产物不在时整行为空，输出与改动前逐字节相同。
    if stability_text:
        lines.append(stability_text)

    # 兜底：即使调用方塞进超长 warning，也保证「行宽 <=100」这条契约。
    return "\n".join(line[:LINE_WIDTH] for line in lines)


# ── 测试库残留（自检；取数失败不抛）──────────────────────────────────────

def summarize_fd_issues(directory: Any = None, *,
                        hold_seconds: float = 90.0) -> dict | None:
    """扫临时目录里的残留测试库；任何异常返回 ``None``（体检不能被自检拖挂）。"""
    try:
        from backend.scripts import file_descriptor_issues as fdi

        return fdi.collect_report(directory or "/tmp", hold_seconds=hold_seconds)
    except Exception as exc:                    # noqa: BLE001 - 自检失败只降级
        logger.debug("测试库自检失败：%s", exc)
        return None


def fd_issue_line(report: Mapping) -> str:
    """有残留或有「按路径删库」落点时给一行；健康时返回空串。"""
    data = report.get("fd_issues") if isinstance(report, Mapping) else None
    if not isinstance(data, Mapping):
        return ""
    stale = _fmt_int(data.get("stale_count"))
    litters = [str(item) for item in (data.get("litters") or []) if str(item)]
    if stale and stale != "0":
        hold = _fmt_int(data.get("hold_seconds")) or "?"
        return _clip_line(f"测试库：残留 {stale} 个未清理（静置 ≥{hold}s）")
    if litters:
        return _clip_line(f"测试库：按路径删库的落点 {', '.join(litters)}")
    return ""


# ── 取数（惰性 import；单测一律打桩，绝不连库）──────────────────────────────

def load_screening_docs(collection: str = "screening_results", days: int = 30,
                        today: date | None = None) -> list[dict]:
    """读最近 ``days`` 个自然日的 screening_results 文档（含今天）。

    按 ``date`` 字符串查，同时给 ``screened_at`` 一个 naive datetime 下界兼容
    历史文档；``date`` 缺失的老文档不在窗口内，本报表也不该猜。投影带上
    ``result_status`` / ``result_message``：异常态要能说出「为什么」，而不是
    只报一个英文码（见 :func:`summarize_screening_status`）。
    """
    from backend.db import get_db

    db = get_db()
    if db is None:
        raise RuntimeError("MongoDB 不可用（get_db() 返回 None）")
    end = today or date.today()
    since = end - timedelta(days=max(1, int(days)) - 1)
    query = {"$or": [
        {"date": {"$gte": since.isoformat()}},
        {"screened_at": {"$gte": datetime.combine(since, time.min)}},
    ]}
    projection = {"date": 1, "screened_at": 1, "summary": 1,
                  "candidates": 1, "result_status": 1, "result_message": 1}
    cursor = db[collection].find(query, projection).sort("date", 1)
    return [doc for doc in cursor if isinstance(doc, dict)]


def load_bars_state() -> tuple[str | None, int]:
    """日线库的（最新日期，覆盖代码数）。"""
    from backend.engine import bar_store

    stats = bar_store.stats() or {}
    if not stats.get("available"):
        raise RuntimeError("日线库不可用（bar_store.stats() 返回 available=False）")
    return stats.get("newest"), int(stats.get("codes") or 0)


def load_account_state() -> tuple[dict, list[dict]]:
    """实盘账户快照：(account_summary 行, holdings 行列表)。"""
    from backend import mysql_db

    summary = mysql_db.get_account_summary()
    if summary is None:
        raise RuntimeError("account_summary 为空（MySQL 不可用或未初始化）")
    holdings = mysql_db.get_holdings(strict=True) or []
    return summary, holdings


def load_regime() -> dict:
    """当前大盘档位（market_regime.get_regime()）。"""
    from backend.engine.market_regime import get_regime

    return get_regime() or {}


def load_signal_rows(limit: int = FUNNEL_SIGNAL_SCAN_LIMIT) -> list[dict] | None:
    """读信号台账最近 ``limit`` 行；台账不存在 / 读不到一律返回 ``None``。

    路径不在本文件里拼：``backend.storage.DB_PATH`` 已经按 ``QUANT_DB_PATH``
    环境变量解析过一次（cron 从任意 cwd 拉起也读得对），这里只消费它。

    为什么先 ``os.path.exists`` 再 ``list_signals``：``storage.get_conn()`` 在
    库文件缺席时会**建库**、对缺列的库会 ``ALTER TABLE``。体检的第一条约束是
    「只读」，所以文件不在就直接当「没有台账」—— 既不会凭空造出一个空库，
    也不会把「没有台账」读成「今天 0 条信号」。

    ``None`` 与 ``[]`` 在调用方眼里是同一件事（都省略漏斗块），这里仍分开
    表达：``[]`` 是「读了，确实没有」，``None`` 是「没读到 / 不知道」。
    """
    try:
        from backend import storage

        path = getattr(storage, "DB_PATH", None)
        if path is not None and not os.path.exists(os.fspath(path)):
            return None
        scan = _as_int(limit, default=FUNNEL_SIGNAL_SCAN_LIMIT)
        rows = storage.list_signals(limit=scan if scan > 0 else FUNNEL_SIGNAL_SCAN_LIMIT)
        if rows is None:
            return None
        return list(rows)
    except Exception:                       # noqa: BLE001 - 一行展示不配拖垮体检
        return None


#: 台账汇总里要搬进报表的字段：``summarize()`` 每期还给中位数收益率、胜率、
#: 样本充足性标记 —— 这一行只回答「超额赚没赚」，其余不往 JSON 里塞。
TRACK_CELL_KEYS = ("n", "mean_ret", "mean_excess", "median_excess", "win_rate_excess")
#: 推荐留痕台账，和 ``backend/scripts/recommendation_track.DEFAULT_APPEND`` 是
#: 同一份文件（那边按 cwd 解析）。体检可能被 cron 从任意目录拉起，所以这里按
#: **仓库根**拼绝对路径 —— 裸相对路径会安静地读到「没有台账」。
TRACK_DEFAULT_PATH = "data/recommendation_track.jsonl"
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))


def _default_track_path() -> str:
    """台账默认路径的绝对形式（``<仓库根>/data/recommendation_track.jsonl``）。"""
    return os.path.join(_REPO_ROOT, TRACK_DEFAULT_PATH)


def load_track_state(path: Any = None) -> dict | None:
    """推荐留痕总览：``{"rows", "latest_day", "horizons"}``；读不到返回 ``None``。

    ``horizons`` 的键是持有期（int），值只保留 :data:`TRACK_CELL_KEYS` 里确实
    存在的字段 —— 缺字段就跳过，不拿 0 去编一个。

    契约是「没有台账 = 没有这一行」，不是「出错了」：文件不存在、空文件、行
    全坏、引擎模块缺席、``summarize`` 抛异常 …… 一律 ``None``，绝不往上冒泡。
    体检的退出码只由告警决定，一行展示信息不配把 rc 从 0 变成 2。坏行数
    （``load_track`` 的 ``skipped``）有意不展示：这一行回答「推荐赚没赚」，
    台账健康度不属于生产体检的告警口径（坏行本来也进不了汇总）。
    """
    try:
        from backend.engine.recommendation_track import load_track, summarize

        target = _default_track_path() if path is None else os.fspath(path)
        rows, _skipped = load_track(target)
        if not rows:
            return None                     # 没台账 / 空台账 / 全坏行

        summary = summarize(rows)
        periods = summary.get("horizons")
        periods = periods if isinstance(periods, (list, tuple)) else []
        horizons: dict[int, dict] = {}
        for item in periods:
            horizon = _horizon_int(item)
            if horizon is None:
                continue
            cell = summary.get(horizon, summary.get(str(horizon)))
            if not isinstance(cell, Mapping):
                continue
            horizons[horizon] = {key: cell[key] for key in TRACK_CELL_KEYS
                                 if key in cell}

        days = [row["day"] for row in rows if isinstance(row.get("day"), str)]
        return {
            "rows": len(rows),
            "latest_day": max(days) if days else None,
            "horizons": horizons,
        }
    except Exception:                       # noqa: BLE001 - 只读展示，读不到就是没有
        return None


#: 深析配对台账，和 ``backend/scripts/deep_paired.py`` 逐条 append 的是同一份文件
#: （那边按 cwd 解析）。理由与 :data:`TRACK_DEFAULT_PATH` 相同：体检可能被 cron 从
#: 任意目录拉起，裸相对路径会安静地读到「没有台账」。
PAIR_LEDGER_REL = "data/deep_paired.jsonl"
#: 攒够这么多对才有判读意义：行里写 ``n/PAIR_TARGET``，不到 10 对时这一行回答的
#: 是「还差多少」，不是「一致率是多少」。
PAIR_TARGET = 10


def _default_pair_path() -> str:
    """配对台账默认路径的绝对形式（``<仓库根>/data/deep_paired.jsonl``）。"""
    return os.path.join(_REPO_ROOT, PAIR_LEDGER_REL)


def load_pairs(path: str | None = None) -> tuple[list[dict], str | None]:
    """读配对台账：``(rows, None)``；没有文件 ``([], None)``；读失败 ``([], 错误)``。

    一行一个 JSON 对象（``deep_paired`` 逐条 append）。坏行 —— 不是合法 JSON、
    或解出来不是对象（被截断的尾行正是这种）—— **跳过不抛**：台账是追加写的，
    半行是常态，不该让一行脏数据把整份台账报废。文件不存在返回 ``([], None)``：
    那是「还没有台账」，不是错误；只有打开/读取失败才把异常文本带回。

    错误文本给调用方做「不出这一行」的判断（:func:`main` 就是据此传 ``None``），
    体检不为它加告警、也不动 rc。路径口径与 :func:`load_track_state` 一致：
    ``None`` = 仓库根下的默认文件；相对路径按**进程 cwd** 解析。
    """
    target = _default_pair_path() if path is None else os.fspath(path)
    if not os.path.exists(target):
        return ([], None)                   # 还没有台账：不是错误
    rows: list[dict] = []
    try:
        with open(target, "r", encoding="utf-8") as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    item = json.loads(text)
                except ValueError:          # 坏行（含被截断的尾行）：跳过
                    continue
                if isinstance(item, dict):
                    rows.append(item)
    except Exception as exc:                # noqa: BLE001 - 目录 / 权限 / 编码
        return ([], f"{type(exc).__name__}: {exc}")
    return (rows, None)


def summarize_pairs(rows) -> dict | None:
    """把配对台账压成报表用的一小块；``rows`` 为空返回 ``None``。

    统计全部复用 :func:`backend.engine.pair_compare.summarize`（一致率与 Wilson
    区间都不在这里重写），只挑报表要的字段并按本文件的口径改名：
    ``with_both`` → 可比样本、``agree_action`` → 一致命中、``agreement_ci`` →
    区间上下界。``ci`` 可能是 ``(None, None)``（无可比样本），原样带出，渲染层
    据此省略区间。

    ``last_day`` 取台账里最大的 ``day``（ISO 日期字符串可直接比），没有就空串 ——
    报表这一行不印日期，它是给 ``--json`` 消费者看的「台账截止到哪天」。

    引擎模块缺席 / ``summarize`` 抛异常都**不**在这层吞：调用方（:func:`main`）
    的契约是「拿不到就当没有」，这里保持纯函数、可单独测。
    """
    items = list(rows) if isinstance(rows, (list, tuple)) else []
    if not items:
        return None

    from backend.engine import pair_compare      # 惰性 import：顶层零业务依赖

    summary = pair_compare.summarize(items)
    interval = summary.get("agreement_ci")
    interval = interval if isinstance(interval, Mapping) else {}
    days = [_text(row.get("day")) for row in items if isinstance(row, Mapping)]
    days = [day for day in days if day is not None]
    return {
        "n": len(items),
        "comparable": _as_int(summary.get("with_both")),
        "agreement_hits": _as_int(summary.get("agree_action")),
        "ci_low": _num(interval.get("low")),
        "ci_high": _num(interval.get("high")),
        "last_day": max(days) if days else "",
    }


def load_equity_trading_dates(rows, *, today: Any = None) -> list[str] | None:
    """净值区间 ``[最早一行, today]`` 的交易日历；拿不到返回 ``None``。

    只向 ``shadow_benchmark.load_trading_dates`` 要 —— 它已经有回放用的同一份
    日历数据源（IDX000300），不在这里另开一条取数路径。任何失败都静默返回
    ``None``：缺口检查是体检的加分项，不能让它把 rc 从 0 变成 2，也不能被读成
    「净值读取失败」（那是另一条告警）。

    参数:
        rows: ``get_daily_equity`` 的记录；空 / 全读不出日期 → ``None``
            （没有起点就没有「中间」，不必白读日历）。
        today: 区间右端，默认 :func:`datetime.date.today`；``rows`` 里出现
            未来日期（时钟偏了）时区间会是反的，直接当作取不到。

    返回:
        ``YYYY-MM-DD`` 字符串列表（``load_trading_dates`` 的原样输出），或
        ``None``。
    """
    try:
        items = list(rows) if isinstance(rows, (list, tuple)) else []
        start: str | None = None
        for item in items:
            if not isinstance(item, Mapping):
                continue
            day = _equity_day(item.get("record_date"))
            if day is not None and (start is None or day < start):
                start = day
        if start is None:
            return None
        end = _parse_date(today) or date.today()
        if start > end.isoformat():
            return None
        shadow_module = importlib.import_module(
            "backend.scripts.shadow_benchmark")
        loader = getattr(shadow_module, "load_trading_dates", None)
        if not callable(loader):
            return None                     # 假模块 / 旧版本：没有就走开
        dates = loader(start, end.isoformat())
        if isinstance(dates, (str, bytes)):
            return None
        return list(dates)                  # 非可迭代（Mock 等）会抛，被下面吞掉
    except Exception:                       # noqa: BLE001 - 取不到就跳过
        return None


# ── CLI ────────────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.audit_production",
        description="只读生产体检：日线新鲜度、筛选可执行性、账户与大盘档位。"
                    "不写库、不下单、不发邮件。",
        epilog="退出码：0 全绿 / 1 有告警 / 2 参数错误或取数失败。",
    )
    parser.add_argument("--days", type=int, default=30, metavar="N",
                        help="回看最近 N 个自然日（默认 30，必须是正整数）")
    parser.add_argument("--cash", type=float, default=None, metavar="AMOUNT",
                        help="覆盖用于计算单笔预算的总资产（元）；缺省用"
                             "账户的 可用现金+持仓市值")
    parser.add_argument("--max-position-pct", type=float,
                        default=DEFAULT_MAX_POSITION_PCT, metavar="PCT",
                        help="单标的上限，占总数比例，(0,1]（默认 0.2）")
    parser.add_argument("--buy-line", type=float, default=0.60, metavar="SCORE",
                        help="买入线（默认 0.60）")
    parser.add_argument("--defense-line", type=float, default=0.45, metavar="SCORE",
                        help="防御档宽基/策略 ETF 的放宽线（默认 0.45）")
    parser.add_argument("--stale-days", type=int, default=3, metavar="N",
                        help="日线超过 N 天算过期（默认 3）")
    parser.add_argument("--json", action="store_true",
                        help="输出 JSON（sort_keys=True, indent=2）而不是文本报表")
    parser.add_argument("--screening-collection", default="screening_results",
                        metavar="NAME", help="筛选取数集合（默认 screening_results）")
    parser.add_argument("--no-shadow", action="store_true",
                        help="跳过影子基准计算（离线快跑）；此时不报影子超额告警")
    parser.add_argument("--equity-days", type=int, default=60, metavar="N",
                        help="读最近 N 行账户净值快照，供净值序列体检（默认 60）")
    parser.add_argument("--stability-json", default=STABILITY_DEFAULT_PATH,
                        metavar="PATH",
                        help="分数稳定性产物（score_stability.py --json 的输出）"
                             f"的路径（默认 {STABILITY_DEFAULT_PATH}）；读不到"
                             "就安静省略这一行，不报警")
    return parser


def _validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """语义校验。全部走 ``parser.error``（rc 2），不用 assert。"""
    if args.days <= 0:
        parser.error("--days 必须是正整数")
    if args.cash is not None:
        if not math.isfinite(args.cash) or args.cash < 0:
            parser.error("--cash 必须是 >=0 的有限数")
    for flag, value in (("--max-position-pct", args.max_position_pct),
                        ("--buy-line", args.buy_line),
                        ("--defense-line", args.defense_line)):
        if not math.isfinite(value) or not (0.0 < value <= 1.0):
            parser.error(f"{flag} 必须在 (0, 1] 之间")
    if args.stale_days < 0:
        parser.error("--stale-days 不能为负")
    if args.equity_days <= 0:
        parser.error("--equity-days 必须是正整数")


def _load_deep_slot_strategy() -> str | None:
    """从配置读 ``analysis.deep_slot_strategy``；读不到 / 形状不对 → ``None``。

    本文件自身不读配置（模块顶层零业务 import）：沿用 ``main`` 里影子 / 净值
    那两处的做法，惰性 ``importlib.import_module("backend.config")``。配置缺席、
    Mongo 连不上、``analysis`` 段没配这一项，都只是「不知道策略」—— 报表因此
    只省略策略段，绝不把这一行旁注变成 rc 2。
    """
    try:
        config_module = importlib.import_module("backend.config")
        config = config_module.get_config()
        if isinstance(config, Mapping):
            analysis = config.get("analysis")
            if isinstance(analysis, Mapping):
                return _text(analysis.get("deep_slot_strategy"))
    except Exception:                           # noqa: BLE001 - 旁注不配拖垮体检
        return None
    return None


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：返回退出码，不把 argparse 的 SystemExit 漏给调用方。"""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
        _validate_args(parser, args)
    except SystemExit as exc:                  # --help(0) / parser.error(2)
        return int(exc.code) if isinstance(exc.code, int) else 2

    today = date.today()
    try:
        screening_docs = load_screening_docs(
            collection=args.screening_collection, days=args.days, today=today)
        bars_newest, bars_codes = load_bars_state()
        account, holdings = load_account_state()
        regime = load_regime()
    except Exception as exc:                   # noqa: BLE001 - 取数失败统一 rc 2
        detail = str(exc).strip() or type(exc).__name__
        print(f"审计失败: {detail}", file=sys.stderr)
        return 2

    account_block = _account_view(account, holdings)
    if args.cash is not None:
        total_assets = args.cash
    else:
        total_assets = (account_block["available_cash"]
                        + account_block["total_current_value"])
    budget = slot_budget(total_assets, args.max_position_pct)

    # 推荐留痕：只读台账、纯展示。读不到（没有文件 / 空文件 / 引擎缺席）就是
    # 没有这一行 —— 不进 warnings、不动 rc。load_track_state 自己已经全兜底，
    # 外面这层只防「将来它开始抛」把整个体检带崩。
    try:
        track = load_track_state()
    except Exception:                           # noqa: BLE001 - 展示层不配拖垮体检
        track = None

    # 深析配对台账：同样只读、纯展示。文件缺席（``([], None)``）与读失败
    # （``([], 错误文本)``）都落到「没有这一行」—— 不进 warnings、不动 rc，
    # 「攒了 0 对」不能由读不到伪造出来。
    try:
        pair_rows, pair_error = load_pairs()
        pairs = summarize_pairs(pair_rows) if pair_error is None else None
    except Exception:                           # noqa: BLE001 - 同上
        pairs = None

    # 日线陈旧：同样只读。bar_store 不在 / 库不可用 / 空池子都落到「没有这一行」。
    # 「覆盖 777 只」与「777 只都新鲜」是两件事，这里只负责把后者单独说出来。
    # 注意：这一块**会**经 collect_warnings 进 warnings —— 但只在滞后三键齐全且
    # ``lag_max > LAG_WARN_DAYS`` 时（老库降级仍是零告警 / rc 不变）。
    try:
        staleness = summarize_staleness()
    except Exception:                           # noqa: BLE001 - 同上
        staleness = None

    # 信号漏斗：同样只读、纯展示。台账缺失 / 读失败 → None → 整块省略，
    # 不进 warnings、不动 rc（「今天 0 条信号」绝不能由读不到伪造出来）。
    try:
        signal_rows = load_signal_rows()
    except Exception:                           # noqa: BLE001 - 同上
        signal_rows = None

    # 深析分配策略：只影响「深析」那一行的括号。今天没有 deep 行时整行根本
    # 不渲染，就不去拉配置 —— 离线 / 单测场景不必为一行旁注去碰 Mongo。
    deep_slot_strategy = None
    if summarize_deep_slot(signal_rows, day=today)["count"] > 0:
        deep_slot_strategy = _load_deep_slot_strategy()

    # 分数稳定性：只读**另一个脚本已经算好的产物**（多档回放要二十分钟，体检不
    # 重算）。产物缺席 / 路径写错 / 坏 JSON 都只是「这一节没有读数」—— 这里的
    # 返回值永远是完整形状（不可用时 available=False、line 为空串），所以文本
    # 报表不多一行、`--json` 里也多一个如实的 false，都不进 warnings、不动 rc。
    stability = stability_summary(args.stability_json)

    report = build_report(
        screening_docs=screening_docs,
        bars_newest=bars_newest,
        bars_codes=bars_codes,
        account=account,
        holdings=holdings,
        regime=regime,
        today=today,
        budget=budget,
        track=track,
        signal_rows=signal_rows,
        deep_slot_strategy=deep_slot_strategy,
        pairs=pairs,
        staleness=staleness,
        stability=stability,
        stale_days=args.stale_days,
        buy_line=args.buy_line,
        defense_line=args.defense_line,
        lot=100,
    )

    # 影子/净值两条「机器在不在干活」的体检：都在打印/返回 JSON 之前并入。
    # 取数失败不往上抛（体检本身不能挂），但必须留一条告警 —— 否则「这项检查
    # 没做成」会被读成「这项检查没问题」。
    extra_warnings: list[str] = []
    shadow_reports: list[dict] = []
    if not args.no_shadow:
        try:
            shadow_module = importlib.import_module(
                "backend.scripts.shadow_benchmark")
            windows = getattr(shadow_module, "DEFAULT_WINDOWS", (20, 60))
            try:
                windows = tuple(int(day) for day in windows)
            except (TypeError, ValueError):
                windows = (20, 60)
            windows = windows or (20, 60)
            shadow_reports = [shadow_module._compute(days=day) for day in windows]
        except Exception as exc:               # noqa: BLE001 - 影子失败只报警
            shadow_reports = []
            extra_warnings.append(f"影子：计算失败（{type(exc).__name__}）")

    equity_rows = None
    try:
        mysql_db = importlib.import_module("backend.mysql_db")
        equity_rows = list(mysql_db.get_daily_equity(days=args.equity_days))
    except Exception as exc:                   # noqa: BLE001 - 净值失败只报警
        equity_rows = None
        extra_warnings.append(f"净值：读取失败（{type(exc).__name__}）")

    # 缺口体检要交易日历：只向 shadow_benchmark 要，取不到就是 None（跳过）。
    # 放在净值 try 之外 —— 日历失败不能被读成「净值读取失败」，也不加告警。
    trading_dates = load_equity_trading_dates(equity_rows, today=today)

    # 既有告警原序在前 → 影子覆盖/超额 → 净值缺口 → 净值序列 → 取数失败说明
    # （失败项此时确实没有规则告警，放末尾读起来就是一句「这项没检查成」）。
    report["warnings"] = collect_warnings(
        report=report,
        shadow_reports=shadow_reports,
        equity_rows=equity_rows,
        trading_dates=trading_dates,
        today=today,
    ) + extra_warnings

    if args.json:
        print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))
    else:
        report["fd_issues"] = summarize_fd_issues()
        print(format_report(report))
    return 1 if report["warnings"] else 0


if __name__ == "__main__":
    raise SystemExit(main())


