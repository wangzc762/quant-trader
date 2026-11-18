# -*- coding: utf-8 -*-
"""深度分析日预算：盘前别把 token 和 350 秒一起烧穿。

为什么需要它：

深度分析（TradingAgents）单次约 **111,000 token / 350s**；盘前每轮最多 5 只，
一轮就是约 **55 万 token**、接近半小时。此前没有任何日预算或熔断，一旦某天
模型行为异常、任务被重复触发，或者单纯「今天想多跑几只」，额度会在无人察觉
的情况下烧光，而调度器仍在串行等待——最终表现为「盘前任务超时」，而不是一条
可解释的降级。本模块把「今天还剩多少额度、这只还能不能跑」做成**纯函数判定**：
调用方在每只深度分析前问一次，额度不足时**降级成快速分析**（秒级、便宜），
而不是硬跑深度分析把盘前任务拖到超时。

设计约束：

- 全是纯函数，只有 :func:`read_limits` 读 ``os.environ``；不 import
  ``pymongo`` / ``requests``，不写文件、不连库、不做任何 IO。判定可以在任意
  线程/进程里重复调用，结果只取决于入参。**唯一例外是** :func:`spend_today`：
  它要把「今天已经花了多少」读出来，必须碰一次 Mongo；连接是惰性的、可注入
  （``db=``），任何异常都降级成 ``{"tokens": 0, "unavailable": True}``。
- **永不抛异常**：预算判定是旁路能力，脏数据（缺字段、``None``、字符串、
  负数、非 dict 文档）一律降级成 0 或跳过，绝不能因为一条脏记录让盘前分析
  整体失败。
- **0 = 不限**：``token_limit=0`` / ``call_limit=0`` 表示该项不设限，对应
  ``*_left`` 返回 ``None``（而不是 0），调用方不必区分「没配限额」和
  「额度用完了」。
- 口径与 :mod:`backend.engine.llm_usage` 的 ``token_usage`` 文档一致：
  token = ``prompt_tokens + completion_tokens``（兼容 ``input_tokens`` /
  ``output_tokens`` 别名）；``ok is False`` 的失败调用**也计入** token 与
  调用数——失败的重试同样烧钱、同样占用盘前时间窗。``total_tokens`` 字段
  有意忽略：它与前两项重复，再加一遍会翻倍。

金额口径（2026-11 起）
--------------------

日报除了 token 还要给出「今天大概花了多少钱」。``token_usage`` 的
``prompt_tokens`` / ``completion_tokens`` 是 ``provider:meter``（服务端计量）
写进来的，是本模块能拿到的最准的数据，所以金额按
**输入 token × 2.0 + 输出 token × 8.0（元 / 百万 token）** 折算。这两个数
是 deepseek-reasoner 的量级。**本模块是唯一实现**：``backend.scripts.
deep_cost_report`` 反过来 import 这里的 ``price_in_per_mtok()`` /
``estimate_cost()``（2026-11-17 第 38 轮改的），所以日报与成本报表不会报出
两个价钱。本模块也**不 import 那个脚本** —— 脚本为了渲染报表会拖进
``argparse`` / 格式化代码，盘前关键路径不该背这个依赖。

单价允许用 ``QT_PRICE_IN_PER_MTOK`` / ``QT_PRICE_OUT_PER_MTOK`` 覆盖：厂商
调价、换模型、走代理折扣都不该为了一个数字发一次版，而写死在代码里的单价
迟早会和真实账单对不上。反过来，单价会漂移，所以这里的金额**永远只是估算**
（函数名 ``estimate_cost`` 就是在说这件事），不能拿去财务对账。

也正因为只是估算，:func:`estimate_cost` / :func:`cost_of_spend` **一律不抛
异常**：日报每天都要出，一行旁路金额算不出来时宁可显示 0 元，也不能让整篇
日报失败，更不能因为部署环境里一个 ``QT_PRICE_*="abc"`` 就把「今天没花钱」
写成脏值。

调用示例::

    from backend.engine import deep_budget as budget

    limits = budget.read_limits()                      # 每轮读一次即可
    spend = budget.spend_from_docs(docs)               # 调用方自己查 token_usage
    decision = budget.deep_call_reservation(111_000, spend, limits)
    if decision["allow"]:
        run_deep_analysis(code)                        # 深度分析
    else:
        run_fast_analysis(code)                        # 降级，别硬跑
"""
from __future__ import annotations

import logging
import math
import os
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

# 预算口径按**上海自然日**清零：盘前 08:50 触发时，UTC 还是前一天 00:50，
# 用 UTC 日期会把「今天的钱」算到昨天头上。
_SHANGHAI = timezone(timedelta(hours=8))
DEEP_SCENE = "deep_signal"
DEFAULT_COLLECTION = "token_usage"

# 0 表示「不限」。用 0 而不是 None 作为默认值，是为了让环境变量缺失时
# 自然落回「不设限」，不改变现有部署的行为。
DEFAULT_DAILY_TOKEN_LIMIT = 0
DEFAULT_DAILY_CALL_LIMIT = 0

ENV_TOKEN_LIMIT = "QT_DEEP_DAILY_TOKEN_BUDGET"
ENV_CALL_LIMIT = "QT_DEEP_DAILY_CALL_LIMIT"

# ── 金额口径（元 / 百万 token）────────────────────────────────────────────────
# 这里是单价的**唯一来源**：``backend/scripts/deep_cost_report.py`` 已改为调用
# 本模块的 ``price_in_per_mtok()`` / ``estimate_cost()``（第 38 轮），它自己只
# 保留一份「模块缺席时」的兜底字面量。改这里的数会同时改日报和成本报表。
# 2.0 / 8.0 对应 deepseek-reasoner 的量级，只用于估算，不是账单。
DEFAULT_PRICE_IN_PER_MTOK = 2.0
DEFAULT_PRICE_OUT_PER_MTOK = 8.0
# 环境变量优先于默认值：调价 / 换模型 / 代理折扣改一行 env 即可，不用发版。
PRICE_IN_ENV = "QT_PRICE_IN_PER_MTOK"
PRICE_OUT_ENV = "QT_PRICE_OUT_PER_MTOK"

# 「百万 token」的分母。写成常量而不是字面量，避免各处数量级不一致。
_MTOK = 1_000_000.0

# 判定原因。调用方按字符串分支即可，不必依赖本模块内部实现。
REASON_TOKEN_EXHAUSTED = "token_budget_exhausted"
REASON_CALL_EXHAUSTED = "call_budget_exhausted"
REASON_INSUFFICIENT_HEADROOM = "insufficient_headroom"

# token_usage 文档里的 token 字段。先取主字段，再取 provider 别名；
# 两个都拿不到按 0（旧文档 / 估算失败的记录）。
_PROMPT_KEYS = ("prompt_tokens", "input_tokens")
_COMPLETION_KEYS = ("completion_tokens", "output_tokens")

# spend_today 的「没传 db」哨兵。必须和显式 None 区分开：None 表示调用方
# 已经确认没有可用的库（按 unavailable 返回），不传则表示「帮我去连一次」。
_DB_UNSET = object()

__all__ = [
    "DEFAULT_DAILY_TOKEN_LIMIT",
    "DEFAULT_DAILY_CALL_LIMIT",
    "ENV_TOKEN_LIMIT",
    "ENV_CALL_LIMIT",
    "DEFAULT_PRICE_IN_PER_MTOK",
    "DEFAULT_PRICE_OUT_PER_MTOK",
    "PRICE_IN_ENV",
    "PRICE_OUT_ENV",
    "REASON_TOKEN_EXHAUSTED",
    "REASON_CALL_EXHAUSTED",
    "REASON_INSUFFICIENT_HEADROOM",
    "spend_from_docs",
    "spend_today",
    "price_in_per_mtok",
    "price_out_per_mtok",
    "estimate_cost",
    "cost_of_spend",
    "TRADING_DAYS_PER_YEAR",
    "NAV_PCT_MAX",
    "budget_from_nav",
    "tokens_for_yuan",
    "read_limits",
    "allow",
    "deep_call_reservation",
    "MIN_RESERVE_TOKENS",
    "RESERVE_HISTORY_DAYS",
    "RESERVE_HISTORY_LIMIT",
    "percentile",
    "reserve_from_tokens",
    "recent_call_tokens",
    "reserve_from_history",
    "runs_left",
    "cost_between",
    "week_cost",
    "month_cost",
]


def _as_nonneg_int(value) -> int:
    """尽力转成**非负** int；``None`` / 布尔 / 坏字符串 / 负数一律按 0。

    预算判定宁可把脏值当 0（少算已花的钱）也不能让负数把累计值减回去，
    更不能抛异常。``True`` 不当 1 用：它几乎总是「字段填错了」而不是额度。
    浮点截断取整（``111000.9`` → ``111000``），与 ``int()`` 语义一致。
    """
    if value is None or isinstance(value, bool):
        return 0
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return number if number > 0 else 0


def _as_unlimited_or_int(value) -> int:
    """限额专用转换：负数和脏值都归 0，而 0 的语义是「不限」。

    与 :func:`_as_nonneg_int` 的区别只在语义注释上——限额配负数（如 ``-1``
    想表达「不限」）也按不限处理，而不是让 ``tokens_left`` 变成负数。
    """
    return _as_nonneg_int(value)


def _mapping_or_empty(value) -> Mapping:
    """把入参收敛成可 ``.get`` 的 mapping；``None`` / 非 mapping 一律当空。"""
    return value if isinstance(value, Mapping) else {}


def _token_value(mapping: Mapping, keys: tuple[str, ...]) -> int:
    """按 ``keys`` 顺序取第一个可用的非负 token 数，都拿不到返回 0。

    跳过缺失键、``None``、布尔、无法转 int 的字符串与负数（继续尝试下一个
    别名）；``0`` 是合法值。
    """
    for key in keys:
        if key not in mapping:
            continue
        value = mapping.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if number >= 0:
            return number
    return 0


def _is_failed(value) -> bool:
    """判断一条 ``token_usage`` 文档是否为失败调用。

    以 ``ok is False`` 为准；同时兼容用 ``0`` / ``0.0`` 存 ``ok`` 的历史
    写法（``True`` / 缺字段 / ``None`` 都不算失败——旧文档根本没有这个字段）。
    """
    if value is False:
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)) and value == 0:
        return True
    return False


def _aggregate_docs(docs) -> dict:
    """一次遍历汇总 token 总量、调用数与 prompt/completion 拆分。

    内部函数，是 :func:`spend_from_docs` 与 :func:`spend_today` 的**唯一**
    计数实现 —— 两个口径各写一遍迟早会漂移（例如一处兼容 ``input_tokens``
    别名、另一处忘了）。

    为什么需要拆分：金额的输入价与输出价不同（2.0 / 8.0 元每百万 token），
    只拿 ``tokens`` 总数是算不出来的。好在 :func:`spend_today` 的 Mongo 投影
    本来就取了 ``prompt_tokens`` / ``completion_tokens``，所以在同一批文档上
    多累加两个变量即可，**不需要为「钱」再发一次查询**。

    Returns:
        ``{"tokens", "calls", "failed", "prompt_tokens", "completion_tokens"}``，
        其中 ``tokens == prompt_tokens + completion_tokens``；脏数据口径与
        :func:`spend_from_docs` 完全一致（非 mapping 整条跳过，字段坏值按 0，
        该条仍算一次调用）。**永不抛异常**。
    """
    prompt_total = 0
    completion_total = 0
    calls = 0
    failed = 0
    if docs is None:
        return {"tokens": 0, "calls": 0, "failed": 0,
                "prompt_tokens": 0, "completion_tokens": 0}
    try:
        iterator = iter(docs)
    except TypeError:
        # 传了 int / object 之类不可迭代的东西：按「今天还没花钱」处理。
        return {"tokens": 0, "calls": 0, "failed": 0,
                "prompt_tokens": 0, "completion_tokens": 0}

    for doc in iterator:
        if not isinstance(doc, Mapping):
            continue
        # 单条文档内部也不允许把异常漏出去（自定义 mapping 的 get 可能抛错）。
        try:
            prompt = _token_value(doc, _PROMPT_KEYS)
            completion = _token_value(doc, _COMPLETION_KEYS)
            is_failed = _is_failed(doc.get("ok"))
        except Exception:  # noqa: BLE001 - 预算判定绝不能因脏数据失败
            continue
        calls += 1
        prompt_total += prompt
        completion_total += completion
        if is_failed:
            failed += 1
    return {
        "tokens": prompt_total + completion_total,
        "calls": calls,
        "failed": failed,
        "prompt_tokens": prompt_total,
        "completion_tokens": completion_total,
    }


def spend_from_docs(docs) -> dict:
    """把 ``token_usage`` 文档汇总成 ``{"tokens", "calls", "failed"}``。

    Args:
        docs: ``Iterable[Mapping]``，通常来自 ``db["token_usage"].find(...)``。
            传 ``None`` / 不可迭代 / 空迭代器都返回全 0。

    Returns:
        ``{"tokens": int, "calls": int, "failed": int}``：

        - ``tokens``：``prompt_tokens + completion_tokens`` 之和（兼容
          ``input_tokens`` / ``output_tokens`` 别名，二者都取不到按 0）。
          **失败调用也计入**：重试已经发生的消耗不会因为失败而退款。
        - ``calls``：合法文档条数，即「今天已跑了几次」，失败调用同样占一票。
        - ``failed``：其中 ``ok is False`` 的条数，``failed <= calls`` 恒成立。

    任何脏数据都不会抛异常：非 mapping 元素（``None`` / 字符串 / list /
    残缺记录）整条跳过，既不计入 ``calls`` 也不计入 ``failed``；字段级的
    坏值（``None``、``"abc"``、负数、布尔）按 0 处理，但该条仍算一次调用。

    只返回这三个键：金额要按输入价/输出价分别折算，输入/输出的拆分只在
    :func:`spend_today` 的返回值里（见 :func:`cost_of_spend`）；本函数的
    签名与返回值保持不变。
    """
    summary = _aggregate_docs(docs)
    # 只投影原来的三个键：``spend_from_docs`` 的返回值是既有契约（既有调用方
    # 与测试都按这三个键断言），输入/输出拆分只从 :func:`spend_today` 出去。
    return {
        "tokens": summary["tokens"],
        "calls": summary["calls"],
        "failed": summary["failed"],
    }


def _read_env_limit(env, key: str) -> int:
    """从 `env` 读一个限额；缺失 / 空串 / 非整数 / 负数都返回 0（不限）。

    ``env`` 可能是 ``os.environ``、测试用的 dict，或（防御性）任何不带
    ``get`` 的对象——都没关系，取不到就是 0。
    """
    if env is None:
        return 0
    try:
        raw = env.get(key)
    except Exception:  # noqa: BLE001 - 不是 mapping 的 env 按缺失处理
        try:
            raw = env[key]
        except Exception:  # noqa: BLE001
            return 0
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return 0
    if isinstance(raw, bool):
        return 0
    return _as_unlimited_or_int(raw)


def read_limits(env=None) -> dict:
    """读限额，返回 ``{"token_limit": int, "call_limit": int}``。

    Args:
        env: 缺省用 ``os.environ``；测试可传任意 mapping（如 dict）。

    环境变量：

    - ``QT_DEEP_DAILY_TOKEN_BUDGET`` → ``token_limit``
    - ``QT_DEEP_DAILY_CALL_LIMIT`` → ``call_limit``

    未设置、空串（含纯空白）、非整数（``"abc"`` / ``"1e5"`` / ``"12.5"``）、
    负数、布尔 → 0，0 表示「不限」。本函数永不抛异常（``env`` 缺失或类型
    奇怪也一样返回全 0），保证调度器在坏配置下仍能启动。
    """
    source = os.environ if env is None else env
    return {
        "token_limit": _read_env_limit(source, ENV_TOKEN_LIMIT),
        "call_limit": _read_env_limit(source, ENV_CALL_LIMIT),
    }


def allow(spend, limits) -> dict:
    """判断「今天还能不能继续跑深度分析」。

    Args:
        spend: ``{"tokens": int, "calls": int, "failed": int}``（见
            :func:`spend_from_docs`）。缺键按 0，负数归零，非 mapping 当空。
        limits: ``{"token_limit": int, "call_limit": int}``（见
            :func:`read_limits`）。``0`` 表示该项不限。

    Returns:
        ``{"allow": bool, "reason": str | None, "tokens_left": int | None,
        "calls_left": int | None}``：

        - 未设限（limit=0）时对应 ``*_left`` 为 ``None``，方便调用方区分
          「不限」与「还剩 0」。
        - 已用 ``>=`` 限额即判定用尽（``used == limit`` 也必须拦住，否则
          恰好把额度跑满的那一次会漏判）；``*_left`` 下限为 0，不会出现负数。
        - ``reason`` 取 ``"token_budget_exhausted"`` /
          ``"call_budget_exhausted"``；两者同时用尽时**优先 token**（token
          是钱，call 是次数）。
    """
    used_tokens = _as_nonneg_int(_mapping_or_empty(spend).get("tokens"))
    used_calls = _as_nonneg_int(_mapping_or_empty(spend).get("calls"))
    limits_map = _mapping_or_empty(limits)
    token_limit = _as_unlimited_or_int(limits_map.get("token_limit"))
    call_limit = _as_unlimited_or_int(limits_map.get("call_limit"))

    tokens_left = None if token_limit == 0 else max(0, token_limit - used_tokens)
    calls_left = None if call_limit == 0 else max(0, call_limit - used_calls)

    if token_limit > 0 and used_tokens >= token_limit:
        reason = REASON_TOKEN_EXHAUSTED
    elif call_limit > 0 and used_calls >= call_limit:
        reason = REASON_CALL_EXHAUSTED
    else:
        reason = None
    return {
        "allow": reason is None,
        "reason": reason,
        "tokens_left": tokens_left,
        "calls_left": calls_left,
    }


def _beijing_midnight_utc_iso(now=None) -> str:
    """今天 00:00（上海）对应的 UTC ISO 串，用来查「今天」的用量。

    ``now`` 允许注入（测试用）；不带时区的时间按 UTC 解释。返回带毫秒的
    字符串，因为 ``token_usage.created_at`` 就是 ``isoformat`` 写进去的。
    """
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    local = moment.astimezone(_SHANGHAI)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def _usage_collection() -> str:
    """``token_usage`` 的集合名；计量模块缺失时退回字面量。"""
    try:
        from backend.engine.llm_usage import COLL
        return COLL
    except Exception:            # noqa: BLE001 - 集合名不重要到可以阻断报表
        return DEFAULT_COLLECTION


# ── 金额（元 / 百万 token）────────────────────────────────────────────────────
# token 是「消耗」，钱才是「成本」。这一节只做纯计算：单价从环境变量读，
# token 数由调用方给，不碰 Mongo、不 import 报表脚本，随时可以单测。

def _finite_nonneg(value) -> float | None:
    """单个值 → 有限非负 ``float``；不可用返回 ``None``。

    ``None`` / 布尔 / 非数值字符串 / 负数 / ``NaN`` / ``inf`` 都不算数。布尔
    必须单独排除：``True`` 会被 ``float()`` 当成 1，而「字段填成了 true」在
    这里意味着 1 token 或 1 元 / 百万 token —— 金额看着正常，其实全是假的。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _price_from_env(env_key: str, default: float) -> float:
    """读一个「元 / 百万 token」单价；任何可疑取值都回退 ``default``。

    单价是**部署侧的旋钮**：厂商调价、换模型、走代理折扣都不该为了一个数字
    发一次版，所以默认值写死在代码里、覆盖走环境变量。也正因为它来自部署
    环境，一个笔误（``"abc"`` / ``"-1"`` / ``"inf"``）不能让日报里的钱变成
    负数、``inf`` 或 0（0 会被读成「免费」）—— 这些情况一律回默认值，并在
    文档里说明「金额是估算」。``"0"`` 是**合法**配置（自建推理 / 赠送额度），
    必须原样返回 0.0。

    读取发生在**每次调用时**，不在 import 期：测试与容器都可能先 import
    再改环境变量，缓存住就会让覆盖看起来「没生效」。
    """
    try:
        raw = os.environ.get(env_key)
    except Exception:            # noqa: BLE001 - os.environ 都不可用时按未配置
        return default
    if raw is None:
        return default
    try:
        text = str(raw).strip()
    except Exception:            # noqa: BLE001 - 极端对象的 __str__ 可能抛
        return default
    if not text:
        return default
    try:
        value = float(text)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(value) or value < 0:
        return default
    return value


def price_in_per_mtok() -> float:
    """输入侧单价（元 / 百万 token）：``QT_PRICE_IN_PER_MTOK``，默认 2.0。

    未设置、空串、非数值、负数、``inf`` / ``NaN`` → 2.0；``0`` 合法（免费）。
    """
    return _price_from_env(PRICE_IN_ENV, DEFAULT_PRICE_IN_PER_MTOK)


def price_out_per_mtok() -> float:
    """输出侧单价（元 / 百万 token）：``QT_PRICE_OUT_PER_MTOK``，默认 8.0。

    未设置、空串、非数值、负数、``inf`` / ``NaN`` → 8.0；``0`` 合法（免费）。
    """
    return _price_from_env(PRICE_OUT_ENV, DEFAULT_PRICE_OUT_PER_MTOK)


def estimate_cost(prompt_tokens, completion_tokens, *, price_in=None,
                  price_out=None) -> float:
    """按 token 数与单价折算金额（单位：元），结果 ``round(..., 2)``。

    Args:
        prompt_tokens: 输入（prompt）token 数。允许 ``int`` / ``float`` /
            ``None`` / 字符串数字（``"360172"``）；``None``、非法值、负数、
            ``NaN`` / ``inf`` 一律按 0 计 —— 脏值只该让金额偏小，绝不该抛。
        completion_tokens: 输出（completion）token 数，口径同上。
        price_in: 输入单价（元 / 百万 token）。``None``（默认）表示「按配置
            来」，即 :func:`price_in_per_mtok`（环境变量或 2.0）；显式传入
            即按传入值算（``0`` 表示免费），非有限值 / 负数按 0 计。
        price_out: 输出单价，口径同 ``price_in``（默认 8.0）。

    Returns:
        元，两位小数。0 输入返回 ``0.0`` 而不是 ``None`` —— 日报要能直接
        ``f"¥{cost:.2f}"``。

    为什么是两位小数：按 2.0 / 8.0 的单价，1 分钱约合 3,000~5,000 token，
    再细的位数在日报里没有意义；需要完整精度的场景（例如按天对账）请读
    :func:`spend_today` 的 ``prompt_tokens`` / ``completion_tokens`` 自己算。

    为什么可以「算不准」：token 是 ``provider:meter`` 的真实计数，但单价会
    随模型、折扣、调价漂移，所以这里报的是**估算**（函数名就是 ``estimate_``），
    用于「今天大概花了几个钱」的量级信号，不是财务账单。
    """
    tokens_in = _finite_nonneg(prompt_tokens) or 0.0
    tokens_out = _finite_nonneg(completion_tokens) or 0.0
    unit_in = (price_in_per_mtok() if price_in is None
               else (_finite_nonneg(price_in) or 0.0))
    unit_out = (price_out_per_mtok() if price_out is None
                else (_finite_nonneg(price_out) or 0.0))
    return round((tokens_in * unit_in + tokens_out * unit_out) / _MTOK, 2)


def cost_of_spend(spend) -> float:
    """从 :func:`spend_today` 的返回值里算金额（元）；算不出来返回 ``0.0``。

    日报用：``spend_today()`` 已经把输入/输出拆好放进返回值，这里把「取字段 +
    计价」收进模块，避免日报自己再抄一份单价逻辑（抄一份就会和
    ``/api/llm/usage``、``deep_cost_report`` 的口径漂移）。

    以下情况一律返回 ``0.0``，**绝不抛异常**（日报每天都得出，不能因为一行
    金额少一个字段就整篇失败）：

    - ``spend`` 不是 mapping（``None`` / 字符串 / 数字 / list）；
    - ``unavailable`` 为真 —— 读不到账时「0 元」只是可展示的降级值，日报同时
      会写「暂时不可读」，不会把它当成「今天没花钱」；
    - 缺 ``prompt_tokens`` / ``completion_tokens`` 键，或值不是数字；
    - 任何意外异常（包括计价函数被坏 env 影响）。

    注意：本函数**重新计价**，不读 ``spend["cost"]``。同一份账本在不同部署
    （不同 ``QT_PRICE_*``）下应该算出不同的钱，缓存住旧价反而会说谎。
    """
    try:
        if not isinstance(spend, Mapping):
            return 0.0
        if spend.get("unavailable"):
            return 0.0
        return estimate_cost(spend.get("prompt_tokens"),
                             spend.get("completion_tokens"))
    except Exception:            # noqa: BLE001 - 日报不能因一行金额失败
        return 0.0


# ── 按总资产比例折算日预算 ───────────────────────────────────────────────────
# 上面几节回答「今天已经花了多少 / 还能跑几次」；这一节回答「今天**最多该花
# 多少**」。原来的日预算只有 token 上限（``QT_DEEP_DAILY_TOKEN_BUDGET``），是
# 一个与账户规模无关的绝对数：5 万的账户和 5000 的账户共用同一个限额，前者可
# 能太松、后者明显太贵。改成「按总资产年化 x%」折算成**每天多少元**，额度就
# 随账户规模自动缩放，运营侧只需要定一个比例。
#
# 两个函数都是纯算术：不写配置、不记账、不碰库。唯一的外部依赖是
# :func:`tokens_for_yuan` 省略 ``price`` 时调用的 :func:`price_in_per_mtok`
# （它读 ``QT_PRICE_IN_PER_MTOK``），与 :func:`estimate_cost` 的口径完全一致。

TRADING_DAYS_PER_YEAR = 250
# 年化比例的上限。100% 已经离谱到不像是预算（一年把总资产全花在分析上），
# 但它是「换算公式仍然有意义」的边界；真正的合理性判断留给调用方。
NAV_PCT_MAX = 100.0


def _finite_number(value) -> float | None:
    """``int`` / ``float``（不含 ``bool``）→ 有限 ``float``；其它一律 ``None``。

    与 :func:`_finite_nonneg` 的两点差别都是有意的：

    - **接受负数**：nav 要判「> 0」、annual_pct 要判区间，得先把符号原样带
      出来，负数在这里不是坏值，而是「交给调用方拒绝」。
    - **拒绝数字字符串**：``"0.5"`` 会被 :func:`_finite_nonneg` 收下（它服务
      于库里可能存成字符串的 token 数），但总资产与年化比例来自账户接口和
      部署配置，字符串几乎总是单位或格式填错了，静默强转只会让预算悄悄算错。

    布尔先于 ``float()`` 挡掉：``True`` 会在 ``float()`` 里变成 1，而「字段填
    成了 true」在这里意味着 1 元总资产或 1% 年化 —— 数字看着正常，其实全是
    假的。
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


def budget_from_nav(nav, annual_pct, *,
                    trading_days=TRADING_DAYS_PER_YEAR) -> float | None:
    """按总资产与年化比例折算「每天可花多少元」。

    公式：``nav * annual_pct / 100 / trading_days``。例：总资产 5582.36 元、
    年化 0.5%、每年 250 个交易日 → ``0.1116`` 元/天。

    为什么保留 **4 位小数**：万级账户按 0.5% / 250 天折算，一天只有 0.1 元上
    下。保留 2 位会把 ``0.1116`` 抹成 ``0.11``（少 1.4%），把 558 元级账户的
    ``0.0112`` 抹成 ``0.01``（少 11%），再小就直接变成 ``0.0`` —— 日预算归
    零、深度分析被整体关掉。4 位在「元」这个单位下不会造成精度幻觉。

    Args:
        nav: 账户总资产（元）。必须是**有限的真数**且 ``> 0``；``bool``、数字
            字符串、``None``、``NaN`` / ``inf``、``0``、负数 → ``None``。
            超大的 ``int``（``10**400``）在 ``float()`` 处溢出，同样 ``None``
            而不是抛异常。
        annual_pct: 年化上限（百分数，``0.5`` 表示 0.5%）。必须满足
            ``0 < annual_pct <= NAV_PCT_MAX``（=100.0）；``0``、负数、``100``
            以上的值、``bool``、非数值 → ``None``。
        trading_days: 每年的交易日数，默认 :data:`TRADING_DAYS_PER_YEAR`
            （250，A 股口径）。必须是**正 ``int``**；``bool``、``0``、负数、
            ``250.0`` / ``2.5`` 这类浮点 → ``None``。浮点交易日若被 ``int()``
            截断（``2.5`` → 2）等于把日预算放大 25%，比直接拒绝更危险，所以
            这里只收 int。

    Returns:
        ``round(..., 4)`` 的元/天；任一入参不合法返回 ``None``，**不抛异常**。

        调用方拿到 ``None`` 应当回退到「不设金额预算」并留一条日志，而不是按
        0 元处理：0 元会把当天所有深度分析都降级掉，而 ``None`` 只表示「这次
        算不出来」。这个 ``None`` 与 :func:`read_limits` 里 ``0 = 不限`` 的约
        定是两套语义，别混用（详见 :func:`tokens_for_yuan` 的说明）。

        结果大到 ``float`` 溢出的极端总资产（如 ``1e308`` 元 × 100%）同样返回
        ``None``：``inf`` 不是可用的日预算，不该流进后续的比较和取小。
    """
    nav_value = _finite_number(nav)
    if nav_value is None or nav_value <= 0:
        return None
    pct_value = _finite_number(annual_pct)
    if pct_value is None or not (0 < pct_value <= NAV_PCT_MAX):
        return None
    if isinstance(trading_days, bool) or not isinstance(trading_days, int):
        return None
    if trading_days <= 0:
        return None
    amount = nav_value * pct_value / 100.0 / trading_days
    if not math.isfinite(amount):
        # 极端总资产（如 1e308 元）乘上 100% 会在 float 里溢出成 inf。日预算
        # 是「多少钱」，inf 既不可用也不该拿去和账单比，按「算不出来」处理。
        return None
    return round(amount, 4)


def tokens_for_yuan(yuan, *, price=None) -> int | None:
    """把每天可花的元换算成输入 token 上限（向下取整）。

    公式：``floor(yuan / price * 1_000_000)``，``price`` 是「元 / 百万 token」
    的输入单价，与 :func:`estimate_cost` 的 ``price_in`` 同口径。

    为什么向下取整：token 上限只能保守不能激进 —— 向上取整会让最后一次调用
    多烧一点，正好越过日预算那条线。另外不能图省事用 ``int()``：它对负数
    向零取整（``int(-1.5) == -1``），所以这里用 ``math.floor``，并且先把负数
    挡在门外，不依赖截断方向。

    为什么 ``yuan == 0`` 单独短路：0 除以任何正单价都是 0，但走 floor 分支要
    多做一次转换；更重要的是「预算为 0」需要一个明确的返回值，而不是落进
    ``None``（``None`` 在这里表示「算不出来」）。

    **注意 0 的语义**：本函数返回 ``0``，而 :func:`read_limits` 的
    ``token_limit=0`` 是「不限」。把「0 元预算」的结果直接当 ``token_limit``
    用，会把限额变成不限 —— 调用方必须自己区分「没配预算」与「预算为 0」。

    Args:
        yuan: 每天可花的元。必须是**有限非负数**；``bool``、数字字符串、
            ``None``、负数、``NaN`` / ``inf`` → ``None``（不抛异常）。
        price: 输入单价（元 / 百万 token）。省略时按
            :func:`price_in_per_mtok`（``QT_PRICE_IN_PER_MTOK``，默认 2.0）；
            显式传入必须是**有限正数**，``0`` / 负数 / ``NaN`` / ``inf`` /
            ``bool`` / 字符串 → ``None``。``price=0`` 不能理解成「免费送无限
            token」：公式会除零，而且「免费」本身就不该导出 token 上限。

    Returns:
        非负 int；``yuan == 0`` 时为 ``0``。入参不合法、或比值大到 ``float``
        溢出的极端值（如 ``1e308`` 元）→ ``None``。

    ``price`` 先于 ``yuan == 0`` 校验：``tokens_for_yuan(0, price=0)`` 是
    ``None`` 而不是 0。单价写错时，哪怕当天预算是 0，也不该让「坏配置」看起
    来生效了。
    """
    yuan_value = _finite_number(yuan)
    if yuan_value is None or yuan_value < 0:
        return None
    price_value = price_in_per_mtok() if price is None else _finite_number(price)
    if price_value is None or price_value <= 0:
        return None
    if yuan_value == 0:
        return 0
    try:
        return int(math.floor(yuan_value / price_value * _MTOK))
    except (OverflowError, ValueError):
        # yuan / price * 1e6 溢出成 inf（floor 抛 OverflowError）：这个量级
        # 已经不是「日预算」，返回 None 让调用方回退，而不是抛给盘前调度。
        return None


def _empty_spend() -> dict:
    """``spend_today`` 的「读不到账」返回值：七个键齐全、数字全 0。

    键序与成功路径逐字一致（``tokens`` / ``calls`` / ``failed`` /
    ``unavailable`` / ``prompt_tokens`` / ``completion_tokens`` / ``cost``），
    调用方按下标或 ``*spend.values()`` 取值都不会错位。

    金额这里是 ``0.0`` 而不是 ``None``：``f"¥{None:.2f}"`` 会直接抛
    ``TypeError``，而日报的降级路径恰恰是最容易被忽略、也最不能崩的那条。
    """
    return {
        "tokens": 0,
        "calls": 0,
        "failed": 0,
        "unavailable": True,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cost": 0.0,
    }


def spend_today(db=_DB_UNSET, now=None) -> dict:
    """今天（上海自然日）已经花在深度分析上的额度与金额。

    这是本模块唯一碰 IO 的函数。返回::

        {"tokens": int, "calls": int, "failed": int, "unavailable": bool,
         "prompt_tokens": int, "completion_tokens": int, "cost": float}

    前四个键的顺序与语义**没有任何变化**；后三个是追加的：

    - ``tokens`` / ``calls`` / ``failed`` 语义同 :func:`spend_from_docs`；
    - ``unavailable``：读不到账（Mongo 不可用、查询报错、缺 pymongo）时为
      ``True``。**调用方要按「没花过钱」处理并放行** —— 读不到账不等于已经
      花完，把深度分析全关掉会让盘前直接降级成瞎子；准确性由调用方的
      warning 日志兜底。
    - ``prompt_tokens`` / ``completion_tokens``：当天输入/输出 token 的拆分，
      是算钱的前提（两者单价不同）。**不额外查库**：下面的 ``find`` 投影本来
      就取了这两个字段（``spend_from_docs`` 之前只是为了求和才把它们相加），
      现在由 :func:`_aggregate_docs` 在同一次遍历里同时累加总量与拆分。
    - ``cost``：元，``estimate_cost(prompt_tokens, completion_tokens)`` 的
      结果（两位小数，单价取调用时刻的环境变量）。``unavailable=True`` 时
      是 ``0.0`` 而不是 ``None``，日报可以直接格式化。

    Args:
        db: 数据库句柄。**不传**时惰性 ``get_db()``；显式传 ``None`` 表示
            「调用方已经确认没有可用的库」，直接按 ``unavailable`` 返回。
            两者必须区分开：早先的实现把 ``None`` 也当成「你去帮我连」，
            于是同一个测试在本机（无 Mongo）通过、在容器里（有 Mongo）失败。
        now: 可选，判定「今天」的基准时间（测试用）。

    本函数**永不抛异常**。金额算不出来（例如 ``os.environ`` 本身不可用）时
    只把 ``cost`` 降级成 ``0.0``，token 数字照常返回 —— 不能因为一行金额让
    整块账本变成「暂时不可读」。
    """
    empty = _empty_spend()
    if db is _DB_UNSET:
        try:
            from backend.db import get_db
            db = get_db()
        except Exception:        # noqa: BLE001 - 缺 pymongo / 配置错都算读不到
            return empty
    if db is None:
        return empty
    try:
        collection = db[_usage_collection()]
        cursor = collection.find(
            {"scene": DEEP_SCENE, "created_at": {"$gte": _beijing_midnight_utc_iso(now)}},
            {"_id": 0, "prompt_tokens": 1, "completion_tokens": 1, "ok": 1},
        )
        summary = _aggregate_docs(list(cursor))
    except Exception:            # noqa: BLE001 - 查询失败同样按「读不到」处理
        return empty
    try:
        cost = estimate_cost(summary["prompt_tokens"],
                             summary["completion_tokens"])
    except Exception:            # noqa: BLE001 - 金额只是附加信息，别拖垮账本
        cost = 0.0
    return {
        "tokens": summary["tokens"],
        "calls": summary["calls"],
        "failed": summary["failed"],
        "unavailable": False,
        "prompt_tokens": summary["prompt_tokens"],
        "completion_tokens": summary["completion_tokens"],
        "cost": cost,
    }


def deep_call_reservation(est_tokens, spend, limits) -> dict:
    """判断「加上这一次预估消耗，今天还跑不跑得动」。

    在 :func:`allow` 的基础上再做 headroom 检查：剩余 token 额度不足以覆盖
    ``est_tokens`` 时 ``allow=False``、``reason="insufficient_headroom"``，
    调用方据此降级成快速分析。

    Args:
        est_tokens: 这一次的预估消耗（盘前深度分析约 ``111_000``）。
            ``<= 0``（含脏值）表示「不知道预估」，退化为 :func:`allow`
            的结果，不做 headroom 判断。
        spend / limits: 同 :func:`allow`。

    Returns:
        与 :func:`allow` 同结构。``tokens_left`` / ``calls_left`` 仍是**当前**
        剩余额度，不预扣 ``est_tokens``——本函数只判定，不记账，纯函数。

    边界：``est_tokens == tokens_left`` 视为**可以跑**（正好用满当日额度；
    跑完之后 ``spend >= limit``，下一次自然被 ``allow`` 拦住）。若额度本身
    已经用尽，保留更根本的原因（``token_budget_exhausted``），不会被
    ``insufficient_headroom`` 覆盖。
    """
    decision = allow(spend, limits)
    estimate = _as_nonneg_int(est_tokens)
    if estimate <= 0:
        return decision
    left = decision["tokens_left"]
    # 不限额度，或已经因预算/次数用尽被拒：保持 allow() 的结论。
    if left is None or decision["reason"] is not None:
        return decision
    if estimate > left:
        decision["allow"] = False
        decision["reason"] = REASON_INSUFFICIENT_HEADROOM
    return decision


# ── 储备估算 ────────────────────────────────────────────────────────────────
# 上面的 read_limits / allow / deep_call_reservation 回答的是「今天还能不能
# 跑」；这一节回答另外两个问题：「一次深度分析大概要占多少额度」「按这个口
# 径今天还够跑几次」。
#
# 为什么不用常数：单次深度分析实测约 111k token，但这个数字随标的、模型、
# 行情复杂度漂移；写死一个值要么高估（本来能跑的被降级），要么低估（跑到一
# 半才发现预算不够，盘前任务照样超时）。所以按最近 days 天的真实调用取
# **p90** 当预留值：p90 天然覆盖「偶尔一次特别贵」，又不会被单次异常拉爆。

MIN_RESERVE_TOKENS = 120_000   # 与 scheduler.DEFAULT_DEEP_TOKEN_RESERVE 同源的兜底下限
RESERVE_HISTORY_DAYS = 14
RESERVE_HISTORY_LIMIT = 200


def _round_half_up(value: float) -> int:
    """四舍五入到整数（**不用** ``round``：它是银行家舍入，2.5 会变成 2）。"""
    return int(math.floor(value + 0.5))


def _finite_nonneg_numbers(values) -> list[float]:
    """把任意可迭代对象收敛成「有限、非负」的数字列表。

    非 ``int`` / ``float``（含 ``"111000"`` 字符串、``Decimal``）、布尔、负数、
    ``NaN`` / ``inf`` 一律丢弃；``None``、不可迭代对象返回空列表。**永不抛
    异常**——脏样本只该让分位数更保守，不该让盘前失败。
    """
    numbers: list[float] = []
    if values is None:
        return numbers
    try:
        iterator = iter(values)
    except TypeError:
        return numbers
    for value in iterator:
        # bool 是 int 的子类，必须先排除：True 几乎总是「字段填错了」。
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(number) or number < 0:
            continue
        numbers.append(number)
    return numbers


def percentile(values, quantile: float) -> int | None:
    """最近秩法分位数（升序取 ``ceil(q*n)-1``），空 / 全非法 → ``None``。

    用最近秩法而不是插值，是因为这里的样本是「一次调用花了多少 token」的
    真实计量：插值会造出一个从没发生过的数字，取实际样本更好解释。

    Args:
        values: 任意可迭代对象。非数字 / 布尔 / 负数 / ``NaN`` 会被丢弃后再
            参与计算（见 :func:`_finite_nonneg_numbers`）。
        quantile: ``0.0`` ~ ``1.0``；越界会夹到端点（``0`` → 最小值，
            ``1`` → 最大值），非数字按默认 ``0.9``。

    Returns:
        分位数的整数近似（四舍五入）；没有可用样本（``[]`` / ``None`` /
        全是脏值）时返回 ``None``——调用方据此回退到兜底预留值。

    注意：偶数个样本且 ``quantile=0.5`` 时，``ceil(0.5*n)-1`` 落在**下中位**；
    ``quantile`` 略大于 0.5 才会取到上中位。这是最近秩法的定义，不是 bug。
    """
    samples = sorted(_finite_nonneg_numbers(values))
    if not samples:
        return None
    try:
        q = float(quantile)
    except (TypeError, ValueError, OverflowError):
        q = 0.9
    if not math.isfinite(q):
        q = 0.9
    q = min(1.0, max(0.0, q))
    rank = math.ceil(q * len(samples))
    index = min(len(samples) - 1, max(0, rank - 1))
    return _round_half_up(samples[index])


def _coerce_bound(value, default):
    """把 floor / ceiling 收敛成 int；坏值（含布尔）回退 ``default``。"""
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def reserve_from_tokens(tokens, *, floor: int = MIN_RESERVE_TOKENS,
                        ceiling: int | None = None, quantile: float = 0.9) -> int:
    """纯函数：从一串单次用量里取分位数当预留值。

    规则（顺序即优先级）：

    1. ``tokens`` 里非 ``int`` / ``float``、布尔、负数、``NaN`` 全部丢弃；
    2. 没有可用样本 → ``floor``；
    3. 结果 ``< floor`` → ``floor``；``> ceiling``（``ceiling`` 非 ``None``
       时）→ ``ceiling``；
    4. 结果四舍五入到整数。

    Args:
        tokens: 单次调用的 token 用量样本（可迭代）。
        floor: 兜底下限，默认 :data:`MIN_RESERVE_TOKENS`（=120k，与
            ``scheduler.DEFAULT_DEEP_TOKEN_RESERVE`` 同源）。传 0 表示不设
            下限；负数按 0 处理。
        ceiling: 上限，``None`` 表示不封顶（例如用当日剩余额度反过来压预留
            值，避免「预留得比总预算还多」）。
        quantile: 分位数，默认 0.9。

    Returns:
        非负整数。永不抛异常：``tokens`` 传 ``None`` / 数字 / 怪对象都按
        「没有样本」处理，返回 ``floor``。
    """
    floor_value = max(0, _coerce_bound(floor, MIN_RESERVE_TOKENS))
    estimate = percentile(tokens, quantile)
    value = floor_value if estimate is None else max(estimate, floor_value)
    cap = _coerce_bound(ceiling, None)
    if cap is not None:
        value = min(value, max(0, cap))
    return int(value)


def _parse_created_at(value) -> datetime | None:
    """把 ``token_usage.created_at`` 解析成带时区的 datetime。

    库里可能存 ISO 字符串（``llm_usage`` 就是 ``isoformat`` 写进去的），也可能
    是 ``datetime``（手工导入 / 别的服务写的）。``datetime`` 无时区按 UTC 解释；
    字符串解析失败返回 ``None``（该条样本跳过）。永不抛异常。
    """
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    return None


def recent_call_tokens(days: int = RESERVE_HISTORY_DAYS,
                       limit: int = RESERVE_HISTORY_LIMIT) -> list[int]:
    """只读查询：最近 ``days`` 天 ``scene=DEEP_SCENE`` 的单次 token 用量。

    返回 ``prompt_tokens + completion_tokens`` 的列表（按 ``created_at``
    降序，最多 ``limit`` 条）。调用方拿它算 p90 预留值。

    这是本模块第二个碰 IO 的函数，所以和 :func:`spend_today` 一样：

    - ``backend.db.get_db()`` **惰性 import**，任何异常（缺 pymongo、配置错、
      查询报错、库不可用）→ ``[]``，绝不抛给盘前调度；
    - 不写库、不改 ``token_usage``。

    ``created_at`` 同时支持 ISO 字符串与 ``datetime``：查询条件用 ISO 串（与
    ``llm_usage`` 的写法一致），取回后再在 Python 侧按解析后的时间过滤，避免
    库里混存两种类型时把旧数据算进来。

    ``days`` / ``limit`` 非正或脏值 → 回退默认值（0 在本模块的语义是「没配」，
    不是「只要今天」）。

    脏文档（非 mapping、时间为空/解析失败、token 非正、缺字段）整条跳过：
    一条 0 token 的记录只会把 p90 拉低，让预留值偏小。
    """
    try:
        window = _as_nonneg_int(days) or RESERVE_HISTORY_DAYS
        cap = _as_nonneg_int(limit) or RESERVE_HISTORY_LIMIT
        cutoff = datetime.now(timezone.utc) - timedelta(days=window)
        cutoff_iso = cutoff.isoformat(timespec="milliseconds")
        from backend.db import get_db          # 惰性 import：没装 pymongo 也能 import 本模块
        db = get_db()
        if db is None:
            return []
        collection = db[_usage_collection()]
        cursor = collection.find(
            {"scene": DEEP_SCENE, "created_at": {"$gte": cutoff_iso}},
            {"_id": 0, "prompt_tokens": 1, "completion_tokens": 1, "created_at": 1},
        )
        cursor = cursor.sort("created_at", -1).limit(cap)
        docs = list(cursor)
    except Exception:            # noqa: BLE001 - 读不到历史就退回兜底预留值
        return []

    rows: list[tuple[datetime, int]] = []
    for doc in docs:
        if not isinstance(doc, Mapping):
            continue
        try:
            created = _parse_created_at(doc.get("created_at"))
            if created is None or created < cutoff:
                continue
            total = _token_value(doc, _PROMPT_KEYS) + _token_value(doc, _COMPLETION_KEYS)
        except Exception:        # noqa: BLE001 - 单条脏文档不能毁掉整次估算
            continue
        if total > 0:
            rows.append((created, total))
    rows.sort(key=lambda row: row[0], reverse=True)
    return [total for _created, total in rows[:cap]]


def reserve_from_history(*, days=RESERVE_HISTORY_DAYS, floor=MIN_RESERVE_TOKENS,
                         ceiling=None, quantile=0.9) -> int:
    """按最近 ``days`` 天的真实用量估算单次深度分析的预留值。

    等价于 ``reserve_from_tokens(recent_call_tokens(days=days), ...)``；
    查询为空（或读库失败）时两者都回到 ``floor``。``ceiling`` 仍会生效——
    例如当天额度比 p90 还小时，用剩余额度把预留值压下来。

    Returns:
        非负整数；本函数永不抛异常（读库失败只会让结果更保守）。
    """
    try:
        samples = recent_call_tokens(days=days, limit=RESERVE_HISTORY_LIMIT)
    except Exception:            # noqa: BLE001 - recent_call_tokens 已兜底，这里是双保险
        samples = []
    return reserve_from_tokens(samples, floor=floor, ceiling=ceiling, quantile=quantile)


def runs_left(spend: dict, limits: dict, reserve: int) -> int | None:
    """还能跑几次：``token_limit`` 或 ``reserve`` 非正 → ``None``。

    :func:`allow` 回答「现在能不能跑」，本函数回答「按一次 ``reserve`` 的
    口径，今天大概还能跑几次」，用来在界面上显示「今日余量：约 N 次」，或者
    在盘前把候选数砍到额度以内。

    Args:
        spend: ``{"tokens": int, "calls": int, ...}``（见 :func:`spend_from_docs`）。
            ``used`` 取 ``spend["tokens"]``，坏值按 0。
        limits: ``{"token_limit": int, "call_limit": int}``（见
            :func:`read_limits`）。``token_limit=0`` 表示 token 不限，此时
            没有可算的比率，返回 ``None``。
        reserve: 单次预留 token。``<= 0`` 或脏值 → ``None``（无法作分母）。

    Returns:
        ``max(0, ...)`` 的整数，或 ``None``：

        - token 维度：``(token_limit - used_tokens) // reserve``（整除，向下取整
          ——「还能跑满几次」，不是「几次的开头」）；
        - ``call_limit > 0`` 时再与「剩余调用数」取较小值，两个维度哪个先
          卡住就报哪个；
        - 已用额度超过限额 → 0（不会出现负数）。

    本函数是纯函数，不读库、不改入参。
    """
    spend_map = _mapping_or_empty(spend)
    limits_map = _mapping_or_empty(limits)
    if isinstance(reserve, bool):
        return None
    try:
        reserve_value = int(reserve)
    except (TypeError, ValueError, OverflowError):
        return None
    if reserve_value <= 0:
        return None
    token_limit = _as_unlimited_or_int(limits_map.get("token_limit"))
    if token_limit <= 0:
        return None
    used_tokens = _as_nonneg_int(spend_map.get("tokens"))
    remaining = (token_limit - used_tokens) // reserve_value
    call_limit = _as_unlimited_or_int(limits_map.get("call_limit"))
    if call_limit > 0:
        used_calls = _as_nonneg_int(spend_map.get("calls"))
        remaining = min(remaining, call_limit - used_calls)
    return max(0, int(remaining))


# ── 按时间窗口汇总花费 ──────────────────────────────────────────────────────
# :func:`spend_today` 只回答「今天」；周报 / 月报 / 「最近 7 天趋势」要的是另一
# 个窗口。三个公开函数的差别**只有窗口起点**，取数、容错、单条金额口径全部共
# 用 :func:`_cost_over_window` —— 各写一遍迟早会漂移（一处兼容 ``cost`` 字段、
# 另一处忘了，同一天的两个报表就会报出两个价钱）。
#
# 窗口一律是**上海自然日**上的半开区间 ``[start, end)``：上界取「明天 00:00」
# 而不是 ``now``。窗口按自然日切，别的进程刚写进来的当天记录不该因为本进程时
# 钟慢几秒就忽隐忽现；而「今天还没到的时间」本来就不可能有数据，所以这与
# 「至今」的语义并不矛盾，却能让三个函数的口径完全一致。
#
# 与 :func:`spend_today` 的两个刻意差异：
#
# - **不按 scene 过滤**：调用方问的是「这段时间一共花了多少钱」，快速分析、
#   深度分析、失败重试都是钱。``spend_today`` 只算 ``deep_signal`` 是因为它要
#   回答「深度分析预算还剩多少」，口径不同是有意的。
# - **单条金额优先读 ``cost`` 字段**：``spend_today`` 是「这批 token 按今天的
#   价重新算」，而窗口汇总要能反映**当时**真实记下的账。``cost`` 缺失（旧文
#   档 / 别的写入方）时才退回按当前 env 单价现算 :func:`estimate_cost`；因此
#   调价后同一份历史数据重算会变，这是预期行为，会在 docstring 里说清。


def _resolve_moment(now) -> datetime:
    """把注入的 ``now`` 收敛成带时区的 ``datetime``；缺省按当前 UTC 时间。

    - ``None``（默认）→ ``datetime.now(timezone.utc)``；
    - naive（``tzinfo is None``）→ 按 UTC 解释，与 ``llm_usage`` 写
      ``created_at`` 的口径一致（它写的就是 UTC ISO 串）；
    - aware → 原样返回，调用方再 ``astimezone`` 到上海（偏移不影响「哪一天」，
      因为判定发生在换算之后的上海时间上）；
    - 其它类型（字符串 / 数字 / ``date``）→ 记一条 debug 并按当前时间处理。
      **不抛异常**：窗口算不出来时退化成「现在」仍能给出一个可用的金额，比让
      日报整篇失败强；真实调用方传的永远是 datetime，这里兜的是测试与误用。
    """
    if isinstance(now, datetime):
        return now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    if now is not None:
        logger.debug("now 不是 datetime（%s），按当前时间处理",
                     type(now).__name__)
    return datetime.now(timezone.utc)


def _shanghai_day_start(moment: datetime) -> datetime:
    """``moment`` 所在上海自然日的 00:00（带 ``+08:00``）。

    用 ``replace(hour=0, ...)`` 而不是减掉时分秒：后者要处理进位，一旦哪天真
    引入带夏令时的时区就会错位。
    """
    return moment.astimezone(_SHANGHAI).replace(
        hour=0, minute=0, second=0, microsecond=0)


def _window_days(days) -> int:
    """把 ``days`` 收敛成 ``>= 1`` 的 int；脏值按 1 处理并记 debug。

    ``days<=1`` 表示「只算今天」（1 是窗口的最小单位，0 与负数没有意义）。

    只接受真正的 ``int``（``bool`` 除外）：``"3"`` / ``2.7`` / ``Decimal(3)``
    这类输入几乎总是调用方传错了参数，静默 ``int()`` 强转会**把窗口悄悄放
    大**，而窗口放大 = 多算钱，比「只算今天」更难在报表里发现。``True`` 同理
    （它会被当成 1，但语义是「字段填错了」，所以也记一条 debug）。
    """
    if isinstance(days, bool):
        logger.debug("days 是 bool（%r），按 1 处理", days)
        return 1
    if not isinstance(days, int):
        logger.debug("days 不是 int（%s），按 1 处理", type(days).__name__)
        return 1
    if days < 1:
        logger.debug("days=%d 非正，按 1 处理", days)
        return 1
    return days


def _iso_utc(moment: datetime) -> str:
    """UTC ISO 串（毫秒），与 ``llm_usage`` 写入 ``created_at`` 的格式一致。"""
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def _doc_cost(doc: Mapping) -> float:
    """单条 ``token_usage`` 文档的金额（元，未四舍五入）。

    取数顺序：

    1. ``cost`` 字段可用（有限非负数，**含 0**）→ 直接用它。它是写入时按当时
       单价算出来的账，最接近「这笔调用真的花了多少」。
    2. 否则按 ``prompt_tokens`` / ``completion_tokens`` 用**当前** env 单价现算
       （:func:`estimate_cost`）。旧文档没有 ``cost`` 字段，只能这样估；于是
       调价后同一份历史数据的重算值会变 —— 这是有意的（``cost`` 记的是当时，
       重算记的是按今天的价这批 token 值多少）。

    ``cost`` 是脏值（``None`` / ``"abc"`` / 负数 / ``NaN`` / ``inf`` / 布尔）
    时**退回重算**，而不是按 0：脏字段只说明这条没记好账，不代表这次调用免费。
    """
    stored = _finite_nonneg(doc.get("cost"))
    if stored is not None:
        return stored
    return estimate_cost(_token_value(doc, _PROMPT_KEYS),
                         _token_value(doc, _COMPLETION_KEYS))


def _cost_over_window(start: datetime, end: datetime, db) -> float | None:
    """汇总半开区间 ``[start, end)`` 内的总花费；读不到账返回 ``None``。

    Args:
        start / end: 带时区的窗口边界（内部折算成 UTC 再比较），
            ``start`` 含、``end`` 不含。
        db: 同 :func:`spend_today` —— ``_DB_UNSET`` 表示惰性 ``get_db()``，
            显式 ``None`` 表示调用方已确认没有可用的库。

    Returns:
        - ``0.0``：查询成功、但窗口内没有任何可计入的文档；
        - ``None``：数据库不可用 / 查询抛异常。**不能返回 0.0** —— 那会把
          「读不到账」说成「这段时间没花钱」，正是本模块最想避免的那种谎；
        - 其余情况是 ``round(总金额, 2)``。

    只 ``find`` 一次：时间过滤与金额汇总都在这一批文档上算完，绝不为单条文档
    再查库（否则 1000 条记录就是 1001 次往返）。

    容错口径与 :func:`spend_today` 一致，但多一道**Python 侧时间过滤**：查询
    条件已经用 ``$gte`` / ``$lt`` 限了窗口，可库里可能混存 ISO 字符串与 BSON
    ``datetime``（手工导入 / 别的服务写的），字符串比较对后者不成立，所以取回
    后按解析结果再判一次。``created_at`` 缺失 / 空串 / 非 ISO / 类型不认识 →
    跳过该条并记一条 debug；一条时间不明的记录没法归入任何窗口，把它算进
    「最近 7 天」只会制造假账。
    """
    if db is _DB_UNSET:
        try:
            from backend.db import get_db
            db = get_db()
        except Exception as exc:   # noqa: BLE001 - 缺 pymongo / 配置错都算读不到
            logger.debug("成本窗口读不到 db（已忽略）: %s: %s",
                         type(exc).__name__, exc)
            return None
    if db is None:
        return None
    try:
        collection = db[_usage_collection()]
        cursor = collection.find(
            {"created_at": {"$gte": _iso_utc(start), "$lt": _iso_utc(end)}},
            {"_id": 0, "created_at": 1, "cost": 1,
             "prompt_tokens": 1, "completion_tokens": 1},
        )
        docs = list(cursor)
    except Exception as exc:       # noqa: BLE001 - 查询失败同样按「读不到」处理
        logger.debug("成本窗口查询失败（已忽略）: %s: %s",
                     type(exc).__name__, exc)
        return None

    total = 0.0
    skipped = 0
    for doc in docs:
        if not isinstance(doc, Mapping):
            skipped += 1
            continue
        try:
            created = _parse_created_at(doc.get("created_at"))
            if created is None or not (start <= created < end):
                skipped += 1
                continue
            total += _doc_cost(doc)
        except Exception:          # noqa: BLE001 - 单条脏文档不能毁掉整次汇总
            skipped += 1
            continue
    if skipped:
        logger.debug("成本窗口跳过 %d 条记录（created_at 缺失/无法解析/不在窗口"
                     "内，或不是 mapping）", skipped)
    return round(total, 2)


def cost_between(days: int, *, db=_DB_UNSET, now=None) -> float | None:
    """最近 ``days`` 个上海自然日（**含今天**）的总花费，单位元。

    窗口是 ``[今天-(days-1) 天 00:00, 明天 00:00)``（上海时间），所以
    ``days=1`` 就是「今天」、``days=7`` 是「今天 + 前 6 天」。

    Args:
        days: 窗口天数。``<= 1`` 按 1；非 int（含 ``"3"`` / ``2.7`` / ``NaN``）
            与 ``bool`` 也按 1，并各记一条 debug —— 见 :func:`_window_days`。
        db: 同 :func:`spend_today`（不传则惰性 ``get_db()``，``None`` 表示
            没有可用的库）。每个函数最多 ``find`` 一次。
        now: 可选，窗口基准时间（测试用）。naive 按 UTC 解释，aware 按其时区
            换算到上海再切日；非 datetime → 记 debug 并按当前时间处理。

    Returns:
        ``0.0``：窗口内没有任何文档；``None``：库不可用 / 查询抛异常（**不是
        0.0**，读不到 ≠ 没花钱）；否则 ``round(总金额, 2)``。

    金额口径（两条，按顺序）：

    1. 文档有 ``cost`` 且为有限非负数 → 用它（写入时的真实账，含 ``0``）；
    2. 否则用 ``estimate_cost(prompt_tokens, completion_tokens)`` 按**当前**
       env 单价（``QT_PRICE_IN_PER_MTOK`` / ``QT_PRICE_OUT_PER_MTOK``）现算。
       因此调价后同一份历史数据重算出的金额会变，这是有意为之：旧文档没有
       ``cost``，只有 token 数可依据。

    **不按 ``scene`` 过滤**：这里是「这段时间一共烧了多少钱」，快速分析
    （``quick_analysis``）、深度分析、以及 ``ok=False`` 的失败调用全都算进去
    —— 失败的重试同样花钱。要看「深度分析预算还剩多少」，用
    :func:`spend_today`（它按 ``scene=DEEP_SCENE`` 过滤）。
    """
    span = _window_days(days)
    try:
        today = _shanghai_day_start(_resolve_moment(now))
        start = today - timedelta(days=span - 1)
        end = today + timedelta(days=1)
    except Exception as exc:       # noqa: BLE001 - 窗口算不出来按「读不到」处理
        logger.debug("成本窗口计算失败（已忽略）: %s: %s",
                     type(exc).__name__, exc)
        return None
    return _cost_over_window(start, end, db)


def week_cost(*, db=_DB_UNSET, now=None) -> float | None:
    """本周（**周一 00:00 起**，上海自然日）至今的总花费，单位元。

    窗口是 ``[本周一 00:00, 明天 00:00)``。``weekday()`` 周一 = 0，所以起点
    就是「今天 00:00 往前 ``weekday()`` 天」——周一当天调用时窗口从今天 00:00
    开始，周日的花费属于**上一周**，不会被算进来。

    Args:
        db / now: 同 :func:`cost_between`。

    Returns:
        同 :func:`cost_between`：``0.0`` 表示窗口内没有文档，``None`` 表示读
        不到账（库不可用 / 查询异常），否则两位小数的元。

    口径与 :func:`cost_between` 完全一致：单条优先 ``cost`` 字段、缺失时按当前
    env 单价重算；**不限 ``scene``**，快速分析与 ``ok=False`` 的失败调用同样
    计入（它们一样烧钱）。
    """
    try:
        today = _shanghai_day_start(_resolve_moment(now))
        start = today - timedelta(days=today.weekday())
        end = today + timedelta(days=1)
    except Exception as exc:       # noqa: BLE001
        logger.debug("本周成本窗口计算失败（已忽略）: %s: %s",
                     type(exc).__name__, exc)
        return None
    return _cost_over_window(start, end, db)


def month_cost(*, db=_DB_UNSET, now=None) -> float | None:
    """本月（**1 日 00:00 起**，上海自然日）至今的总花费，单位元。

    窗口是 ``[本月 1 日 00:00, 明天 00:00)``：``replace(day=1)`` 直接落到月
    初，不需要处理月份减法（12 月 31 日往前一个月是 11 月 30 日这种麻烦留给
    ``replace`` 自己，它只改日、不溢出）。

    Args:
        db / now: 同 :func:`cost_between`。

    Returns:
        同 :func:`cost_between`：``0.0`` 表示窗口内没有文档，``None`` 表示读
        不到账，否则两位小数的元。

    口径与 :func:`cost_between` 一致：单条优先 ``cost`` 字段、缺失时按当前 env
    单价重算；**不限 ``scene``**（含快速分析与失败调用）。
    """
    try:
        today = _shanghai_day_start(_resolve_moment(now))
        start = today.replace(day=1)
        end = today + timedelta(days=1)
    except Exception as exc:       # noqa: BLE001
        logger.debug("本月成本窗口计算失败（已忽略）: %s: %s",
                     type(exc).__name__, exc)
        return None
    return _cost_over_window(start, end, db)
