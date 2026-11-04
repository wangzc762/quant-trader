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

import os
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone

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
    "REASON_TOKEN_EXHAUSTED",
    "REASON_CALL_EXHAUSTED",
    "REASON_INSUFFICIENT_HEADROOM",
    "spend_from_docs",
    "spend_today",
    "read_limits",
    "allow",
    "deep_call_reservation",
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
    """
    tokens = 0
    calls = 0
    failed = 0
    if docs is None:
        return {"tokens": 0, "calls": 0, "failed": 0}
    try:
        iterator = iter(docs)
    except TypeError:
        # 传了 int / object 之类不可迭代的东西：按「今天还没花钱」处理。
        return {"tokens": 0, "calls": 0, "failed": 0}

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
        tokens += prompt + completion
        if is_failed:
            failed += 1
    return {"tokens": tokens, "calls": calls, "failed": failed}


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


def spend_today(db=_DB_UNSET, now=None) -> dict:
    """今天（上海自然日）已经花在深度分析上的额度。

    这是本模块唯一碰 IO 的函数。返回::

        {"tokens": int, "calls": int, "failed": int, "unavailable": bool}

    - ``tokens`` / ``calls`` / ``failed`` 语义同 :func:`spend_from_docs`；
    - ``unavailable``：读不到账（Mongo 不可用、查询报错、缺 pymongo）时为
      ``True``。**调用方要按「没花过钱」处理并放行** —— 读不到账不等于已经
      花完，把深度分析全关掉会让盘前直接降级成瞎子；准确性由调用方的
      warning 日志兜底。

    Args:
        db: 数据库句柄。**不传**时惰性 ``get_db()``；显式传 ``None`` 表示
            「调用方已经确认没有可用的库」，直接按 ``unavailable`` 返回。
            两者必须区分开：早先的实现把 ``None`` 也当成「你去帮我连」，
            于是同一个测试在本机（无 Mongo）通过、在容器里（有 Mongo）失败。
        now: 可选，判定「今天」的基准时间（测试用）。

    本函数**永不抛异常**。
    """
    empty = {"tokens": 0, "calls": 0, "failed": 0, "unavailable": True}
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
        spend = spend_from_docs(list(cursor))
    except Exception:            # noqa: BLE001 - 查询失败同样按「读不到」处理
        return empty
    spend["unavailable"] = False
    return spend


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
