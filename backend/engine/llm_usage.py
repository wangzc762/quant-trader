"""LLM 调用计量：把每次调用的 token 估算、延迟和成败写入 Mongo。

背景：生产 Mongo 的 ``token_usage`` 集合一直是 0 行 —— 全仓没有任何写入点，
所以「AI 成本/延迟优化」没有数据可依据。本模块只做一件事：**旁路计量**。

设计约束：
- 计量永远不能影响主流程。任何数据库异常（包括 ``get_db`` 本身抛错）都在
  这里吞掉，只留一条 debug 日志；Mongo 不可用时 ``record`` 直接返回。
- 不 import ``analyst`` / ``scheduler``，避免反向依赖和循环导入。
- token 数是估算值：没有引入 tokenizer 依赖，按中文为主的经验值
  ``1.6 字符/token`` 向上取整。字段名上仍叫 ``*_tokens``，报表可直接聚合。

文档结构（``token_usage`` 集合）：:

    {
        "model": str, "provider": str, "scene": str,
        "latency_ms": int, "prompt_chars": int, "completion_chars": int,
        "prompt_tokens": int, "completion_tokens": int, "total_tokens": int,
        "ok": bool, "error": str | None,
        "created_at": str,        # UTC ISO-8601，统一毫秒精度
        "prompt_sections": {      # 可选：按段落拆分的字符数，旧记录没有该字段
            "system": int, "tech": int, "news": int,
            "fund": int, "position": int, "history": int,
        },
        ...                       # extra 中的非保留字段
    }

``prompt_chars`` 是**整个提示词**（system + user）的字符数。快速分析只有一个
拼好的 user prompt（指令段本身写在里面），所以 ``prompt_chars`` 就是它；
``prompt_sections`` 把这份提示词按段落切开（见 ``PROMPT_SECTION_KEYS``），
各段之和等于 ``prompt_chars`` —— 报表据此看「钱花在哪个段」。

调用示例::

    from backend.engine import llm_usage
    t0 = time.monotonic()
    try:
        resp = llm.invoke(prompt)
        llm_usage.record(model, provider, "quick_analysis",
                         int((time.monotonic() - t0) * 1000),
                         len(prompt), len(resp.content or ""))
    except Exception as e:
        llm_usage.record(model, provider, "quick_analysis",
                         int((time.monotonic() - t0) * 1000),
                         len(prompt), 0, ok=False, error=str(e))
        raise
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from backend.db import get_db

logger = logging.getLogger(__name__)

COLL = "token_usage"
CHARS_PER_TOKEN = 1.6          # 中文为主的经验值：约 1.6 字符 = 1 token
UNKNOWN_GROUP = "(unknown)"    # by_scene / by_model 中空 key 的展示名
FAILURES_LIMIT = 20            # failures 最多返回多少条（最近的在最前）
# created_at 是 UTC，但报表按「北京时间自然日」分桶：UTC+8 固定偏移
# （中国无夏令时，用固定偏移即可，不依赖系统 tzdata）。
SHANGHAI = timezone(timedelta(hours=8))

# 聚合文档的固定字段。extra 不允许覆盖这些键，否则统计口径会被调用方污染。
_RESERVED_FIELDS = frozenset({
    "model", "provider", "scene", "latency_ms", "prompt_chars",
    "completion_chars", "prompt_tokens", "completion_tokens", "total_tokens",
    "ok", "error", "created_at", "prompt_sections", "token_source", "stages",
})

# prompt_sections 的合法段落键。顺序即报表展示顺序；快速分析没有单独取资金流 /
# 持仓，所以这两段在快速分析里是 0（资金流并进了八因子投票段）。
PROMPT_SECTION_KEYS = ("system", "tech", "news", "fund", "position", "history")

# 深度分析三段耗时的合法键（毫秒）。顺序即报表展示顺序。
STAGE_KEYS = ("data_ms", "agents_ms", "signal_ms")

# ``token_source`` 的合法取值（``record(token_source=...)`` 的白名单）。
# ``provider`` = 网关/TA 自己回传的完整 usage；``provider:meter`` = 深度分析里
# 由 ``analyst._deep_token_meter`` 在 TA 内部临时 patch ``ChatOpenAI`` 截到的
# 用量（比 provider 更细：能区分「TA 自己回传」和「我们从 meter 抓的」）；
# ``estimate`` = 按字符数估算。
TOKEN_SOURCES = frozenset({"provider", "provider:meter", "estimate"})


def estimate_tokens(chars: int) -> int:
    """按「1.6 字符/token」估算 token 数，向上取整。

    ``160`` 字符 → ``100`` token；非正数一律返回 ``0``。
    用整数运算实现 ``ceil(chars / 1.6)``（即 ``ceil(chars * 5 / 8)``），
    避免浮点边界把本应整除的结果多进一位。
    """
    if chars <= 0:
        return 0
    return (int(chars) * 5 + 7) // 8


def _utc_iso() -> str:
    """当前 UTC 时间的 ISO 字符串（毫秒精度，保证字符串比较与时间一致）。"""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _as_int(value) -> int:
    """尽力转 int，坏值按 0 处理 —— 计量字段不值得让整条记录失败。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _token_value(usage: dict, *keys: str) -> int | None:
    """从 provider 的 usage dict 里取第一个可用的 token 数。

    按 ``keys`` 顺序尝试（如先 ``prompt_tokens`` 再 ``input_tokens``）；
    缺失、``None``、布尔值、无法转 int、负数都视为「没拿到」返回 ``None``，
    让调用方回退到字符估算。``0`` 是合法值（例如空输出）。
    """
    for key in keys:
        if key not in usage:
            continue
        value = usage.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number >= 0:
            return number
    return None


def _as_sections(value) -> dict:
    """把 ``prompt_sections`` 归一化成固定键、非负 int 的 dict。

    只接受 ``PROMPT_SECTION_KEYS`` 里的键：调用方多传的键（比如 ``meta``）会被
    丢掉，避免报表口径被污染。有键时缺失的段补 0 —— 报表按段聚合时不用再判
    None。非 dict / 空 dict（旧调用传 None 或 ``{}``）返回空 dict，调用方据此
    不写该字段。
    """
    if not isinstance(value, dict) or not value:
        return {}
    return {key: max(0, _as_int(value.get(key)))
            for key in PROMPT_SECTION_KEYS}


def _as_stages(value) -> dict:
    """把 ``stages`` 归一化成 ``STAGE_KEYS`` 里的非负 int 毫秒数。

    未知键丢弃，浮点截断取整，负数归零。值为 ``None`` 的段**不写**该键 ——
    表示调用方确实没有测到这一段（比如失败在数据准备阶段，agents / signal
    都没发生），而不是测出来 0 毫秒。非 dict / 空 dict 返回空 dict。
    """
    if not isinstance(value, dict) or not value:
        return {}
    return {key: max(0, _as_int(value[key]))
            for key in STAGE_KEYS
            if key in value and value[key] is not None}


def _as_token_source(value) -> str | None:
    """把显式的 ``token_source`` 归一成白名单里的值；非法一律返回 ``None``。

    只接受 ``TOKEN_SOURCES`` 里的字符串：非字符串、空白、以及其它任意值都算
    「调用方没有声明来源」，由 ``record`` 回退到自动判定。首尾空白容忍
    （``" provider "`` → ``"provider"``），与仓里其它文本字段的处理一致。
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text if text in TOKEN_SOURCES else None


def _resolve_token_source(explicit: str | None, auto: str) -> str | None:
    """合成最终写入的 ``token_source``；``None`` 表示「没有显式声明」。

    ``explicit`` 是 ``_as_token_source`` 的归一结果，``auto`` 是现有的自动判定
    （两段 token 都来自 usage → ``"provider"``，否则 ``"estimate"``）。

    - 没声明（``None``）→ 返回 ``None``，调用方保持旧行为（只有传了
      ``usage`` / ``stages`` 才写该字段）。
    - ``"estimate"`` → 直接采用：把真值说成估算只是保守，不会伪造。
    - ``"provider"`` / ``"provider:meter"`` → 只有 ``auto == "provider"``
      （两段 token 确实都来自 usage）时才生效，否则降级为 ``"estimate"``：
      此时落库的数字仍是字符估算值，标成 provider 就是伪造真值。只有部分
      真值同样降级，与自动判定「不假装部分真值是完整真值」的口径一致。
    """
    if explicit is None:
        return None
    if explicit == "estimate":
        return explicit
    return explicit if auto == "provider" else "estimate"


def _as_text(value) -> str:
    """尽力转字符串，供报表/JSON 输出使用。

    ``created_at`` 正常是 UTC ISO 字符串，但历史数据或别的写入方可能存
    BSON datetime；直接返回 datetime 会让接口序列化失败，所以统一转 ISO。
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, datetime):
        return value.isoformat(timespec="milliseconds")
    return str(value)


def _group_key(value) -> str:
    """``by_scene`` / ``by_model`` 的分组键：空值统一归到 ``"(unknown)"``。"""
    key = _as_text(value)
    return key if key else UNKNOWN_GROUP


def _day_key(value) -> str:
    """把 ``created_at`` 归到北京时间的自然日，形如 ``"2026-11-03"``。

    正常写入的是 UTC ISO 字符串；历史数据也可能是 BSON ``datetime``，或
    缺时区的 naive 值（按 UTC 处理）。解析不出来时返回空字符串，调用方
    直接跳过这条 —— 不让脏时间戳污染 ``by_day`` 的日期序列。
    """
    if isinstance(value, datetime):
        ts = value
    else:
        text = _as_text(value).strip()
        if not text:
            return ""
        try:
            # 3.11+ 的 fromisoformat 认 "Z"；替换一次兼容更早/异形写法。
            ts = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return ""
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(SHANGHAI).strftime("%Y-%m-%d")


def _round_half_up(value: float) -> int:
    """四舍五入取整。

    Python 内置 ``round`` 是「银行家舍入」（2.5 → 2），报表口径要求
    2.5 → 3，所以显式 +0.5 再截断；延迟非负，int() 截断等价于向下取整。
    """
    if value <= 0:
        return 0
    return int(value + 0.5)


def _new_group() -> dict:
    """``by_scene`` / ``by_model`` / ``by_day`` 共用的累加器。

    ``latency_sum`` 只是中间态，输出前换成 ``latency_ms_avg`` 并剔除。
    """
    return {
        "n": 0,
        "ok": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "latency_sum": 0,
    }


def _add_to_group(groups: dict, name: str, n: int, ok: int,
                  prompt_tokens: int, completion_tokens: int,
                  total_tokens: int, latency_sum: int) -> None:
    """把一个聚合行累加进 ``by_scene`` / ``by_model`` / ``by_day`` 的对应分组。"""
    bucket = groups.get(name)
    if bucket is None:
        bucket = groups[name] = _new_group()
    bucket["n"] += n
    bucket["ok"] += ok
    bucket["prompt_tokens"] += prompt_tokens
    bucket["completion_tokens"] += completion_tokens
    bucket["total_tokens"] += total_tokens
    bucket["latency_sum"] += latency_sum


def _add_day_point(groups: dict, point) -> bool:
    """把一个「逐条计量点」累加进 ``by_day``，返回是否计入。

    聚合阶段用 ``$push`` 把每条记录最小字段带到聚合行旁边，这里再按
    北京日期归并 —— 不必为了 ``by_day`` 额外再查一次 Mongo。点的字段：
    ``at`` = ``created_at`` / ``l`` = ``latency_ms`` / ``p`` =
    ``prompt_tokens`` / ``c`` = ``completion_tokens`` / ``t`` =
    ``total_tokens`` / ``ok`` = 成功与否（1/0）。

    ``created_at`` 解析不出来的点返回 ``False``：它不进入任何日期桶，
    由调用方统计跳过的条数（只写一条 debug 日志）。
    """
    if not isinstance(point, dict):
        return False
    day = _day_key(point.get("at"))
    if not day:
        return False
    _add_to_group(groups, day, 1, _as_int(point.get("ok")),
                  _as_int(point.get("p")), _as_int(point.get("c")),
                  _as_int(point.get("t")), _as_int(point.get("l")))
    return True


def _finalize_group(bucket: dict) -> dict:
    """把一个分组累加器转成对外的指标结构（不含分组名）。"""
    n = bucket["n"]
    # 防御脏数据：ok 条数不可能多过总条数，否则 failed 会变负数。
    ok = min(bucket["ok"], n)
    return {
        "n": n,
        "ok": ok,
        "failed": n - ok,
        "prompt_tokens": bucket["prompt_tokens"],
        "completion_tokens": bucket["completion_tokens"],
        "total_tokens": bucket["total_tokens"],
        "latency_ms_avg": (_round_half_up(bucket["latency_sum"] / n)
                           if n else 0),
    }


def _finalize_groups(groups: dict) -> dict:
    """把累加器转成对外的 ``by_scene`` / ``by_model`` 结构。"""
    return {name: _finalize_group(bucket)
            for name, bucket in groups.items()}


def _finalize_day_groups(groups: dict) -> list[dict]:
    """把 ``by_day`` 累加器摊平成按日期升序的 list。

    只输出窗口内真正有数据的日期，不补零；``YYYY-MM-DD`` 的字典序就是
    时间序，直接 ``sorted`` 即可。
    """
    return [{"date": day, **_finalize_group(groups[day])}
            for day in sorted(groups)]


def _recent_failures(db, since: str) -> list[dict]:
    """最近 ``FAILURES_LIMIT`` 条失败调用（``ok=False``），按时间倒序。

    单独 try/except：失败明细查不出来时只返回空列表，不能连带把
    ``rows`` / ``total`` / ``by_*`` 一起作废。
    """
    try:
        cursor = db[COLL].find({"ok": False,
                                "created_at": {"$gte": since}})
        # 优先让 Mongo 排序并在库里截断；喂进来的假对象没有链式 API 时退化。
        try:
            cursor = cursor.sort("created_at", -1).limit(FAILURES_LIMIT)
        except AttributeError:
            pass
        docs = list(cursor)
    except Exception as e:
        logger.debug("token_usage 失败明细查询失败（已忽略）: %s: %s",
                     type(e).__name__, e)
        return []

    failures: list[dict] = []
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        # 查询条件已过滤，这里再兜一次：缺 ok 字段的脏文档不算失败。
        if doc.get("ok") is not False:
            continue
        failures.append({
            "model": _as_text(doc.get("model")),
            "scene": _as_text(doc.get("scene")),
            "latency_ms": _as_int(doc.get("latency_ms")),
            "error": (None if doc.get("error") is None
                      else _as_text(doc.get("error"))),
            "created_at": _as_text(doc.get("created_at")),
        })
    # 兜底排序：不依赖驱动/假对象的排序是否可靠（created_at 是 ISO 字符串，
    # 字典序即时间序），再按上限截断，保证「最近 N 条、时间倒序」。
    failures.sort(key=lambda item: item["created_at"], reverse=True)
    return failures[:FAILURES_LIMIT]


def record(model: str, provider: str, scene: str, latency_ms: int,
           prompt_chars: int, completion_chars: int, ok: bool = True,
           error: str | None = None, extra: dict | None = None,
           prompt_sections: dict | None = None,
           usage: dict | None = None,
           stages: dict | None = None,
           token_source: str | None = None) -> None:
    """记录一次 LLM 调用。永不抛异常，也永不阻塞主流程。

    Args:
        model: 实际使用的模型名（如 ``deepseek-chat``）。
        provider: 网关/供应商（如 ``opencode``）。
        scene: 调用场景标签（如 ``quick_analysis`` / ``deep_analysis``）。
        latency_ms: 本次调用耗时（毫秒）。
        prompt_chars: 提示词**总**字符数（system + user）。
        completion_chars: 模型输出字符数（失败时通常为 0）。
        ok: 是否成功。
        error: 失败原因；成功时可为 ``None``。
        extra: 附加字段；值为 ``None`` / 空字符串的键会被丢弃，
            且不会覆盖本模块的保留字段。
        prompt_sections: 可选，按段落拆分的字符数（键见
            ``PROMPT_SECTION_KEYS``）。旧调用不传（或传空 dict）就**不写**
            这个字段，历史文档结构保持不变；传了则缺失的段补 0、未知键丢弃、
            负数归零。
        usage: 可选，provider 返回的真实用量。键可以是
            ``prompt_tokens`` / ``completion_tokens`` / ``total_tokens``，
            也可以是 ``input_tokens`` / ``output_tokens``。归一成
            ``prompt_tokens`` / ``completion_tokens``；某段拿不到就用字符
            估算值兜底。两段都拿到时 ``token_source="provider"``，否则整条
            记 ``"estimate"``（不假装部分真值是完整真值）。
        stages: 可选，深度分析三段耗时（毫秒，键见 ``STAGE_KEYS``）。未知键
            丢弃、负数归零、``None`` 不写；归一后为空则不写字段。
        token_source: 可选，显式声明 token 数的来源，只接受 ``TOKEN_SOURCES``
            里的 ``"provider"`` / ``"provider:meter"`` / ``"estimate"``
            （首尾空白容忍）。其它值 —— 空串/纯空白、未知字符串、非字符串、
            ``None`` —— 都视为「没声明」，回退到自动判定（有完整 usage →
            ``"provider"``，否则 ``"estimate"``）；``None`` 与不传完全等价。
            ``"provider"`` / ``"provider:meter"`` 只在**两段 token 都来自
            ``usage``** 时生效，否则降级为 ``"estimate"`` —— 此时落库的数字
            仍是字符估算值，标成 provider 等于伪造真值。传了合法值就写
            ``token_source`` 字段（即使没传 ``usage`` / ``stages``）；不传时
            保持旧行为：只有传了 ``usage`` / ``stages`` 才写该字段。

    只要传了 ``usage`` / ``stages`` / 合法的 ``token_source`` 之一，就写
    ``token_source`` 标明本次 token 数的来源；三者都不传的旧调用保持历史
    文档结构（键集合与顺序不变），不凭空多字段。

    Mongo 不可用或写入失败时静默返回，仅记录 debug 日志。
    """
    try:
        prompt_chars = _as_int(prompt_chars)
        completion_chars = _as_int(completion_chars)
        prompt_tokens = estimate_tokens(prompt_chars)
        completion_tokens = estimate_tokens(completion_chars)
        auto_source = "estimate"
        if isinstance(usage, dict) and usage:
            provider_prompt = _token_value(usage, "prompt_tokens",
                                           "input_tokens")
            provider_completion = _token_value(usage, "completion_tokens",
                                               "output_tokens")
            if provider_prompt is not None:
                prompt_tokens = provider_prompt
            if provider_completion is not None:
                completion_tokens = provider_completion
            if provider_prompt is not None and provider_completion is not None:
                auto_source = "provider"
        # 显式声明优先，但「provider*」要自动判定也拿到两段真值才成立：
        # 不能把字符估算贴上 provider 的标签（见 _resolve_token_source）。
        declared_source = _resolve_token_source(
            _as_token_source(token_source), auto_source)
        doc = {
            "model": str(model or ""),
            "provider": str(provider or ""),
            "scene": str(scene or ""),
            "latency_ms": _as_int(latency_ms),
            "prompt_chars": prompt_chars,
            "completion_chars": completion_chars,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
            "ok": bool(ok),
            "error": None if error is None else str(error),
            "created_at": _utc_iso(),
        }
        # 写这个字段的两种情况：显式声明了合法来源，或主动核对过 token 来源
        # （传了 usage / stages）。纯旧调用保持历史文档结构（键集合与顺序不变）。
        if declared_source is not None:
            doc["token_source"] = declared_source
        elif usage is not None or stages is not None:
            doc["token_source"] = auto_source
        sections = _as_sections(prompt_sections)
        if sections:
            doc["prompt_sections"] = sections
        stage_values = _as_stages(stages)
        if stage_values:
            doc["stages"] = stage_values
        if extra:
            for key, value in extra.items():
                if not key or key in _RESERVED_FIELDS:
                    continue
                if value is None or (isinstance(value, str) and not value.strip()):
                    continue
                doc[key] = value

        # get_db 本身也可能抛错（配置坏、pymongo 缺失等），一并兜住。
        db = get_db()
        if db is None:
            logger.debug("token_usage 未写入：MongoDB 不可用（%s/%s/%s）",
                         provider, model, scene)
            return
        db[COLL].insert_one(doc)
    except Exception as e:
        # 计量是旁路能力，任何失败都不能影响交易/分析主流程。
        logger.debug("token_usage 写入失败（已忽略）: %s: %s", type(e).__name__, e)


def summarize(days: int = 7, now: datetime | None = None) -> dict:
    """按 ``model + scene`` 聚合最近 ``days`` 天的调用情况。

    Returns:
        固定结构 ``{"days", "rows", "total", "by_scene", "by_model",
        "by_day", "failures"}``：

        - ``rows`` / ``total``：历史字段不变，按 ``model + scene`` 聚合，
          含 ``n`` / ``prompt_tokens`` / ``completion_tokens`` /
          ``total_tokens`` / ``avg_latency_ms`` / ``ok_rate``。
        - ``by_scene`` / ``by_model``：按 scene / model 归并，每组含
          ``n`` / ``ok`` / ``failed`` / ``prompt_tokens`` /
          ``completion_tokens`` / ``total_tokens`` / ``latency_ms_avg``；
          空 key 记为 ``"(unknown)"``，``latency_ms_avg`` 四舍五入取整。
        - ``by_day``：按**北京时间自然日**（``created_at`` 的 UTC+8）分桶的
          list，日期升序，只含窗口内真正有数据的日期（不补零）。每个元素含
          ``date`` / ``n`` / ``ok`` / ``failed`` / ``prompt_tokens`` /
          ``completion_tokens`` / ``total_tokens`` / ``latency_ms_avg``。
          ``created_at`` 解析不出来的记录跳过，不产生 ``"(unknown)"`` 日期。
        - ``failures``：最近 ``FAILURES_LIMIT`` 条 ``ok=False`` 的记录，
          含 ``model`` / ``scene`` / ``latency_ms`` / ``error`` /
          ``created_at``，按 ``created_at`` 倒序。

        Mongo 不可用或聚合失败时不抛异常：返回 ``error``，且
        ``rows=[]`` / ``total={}`` / ``by_scene={}`` / ``by_model={}`` /
        ``by_day=[]`` / ``failures=[]``，方便调用方统一处理。

        ``now`` 只为测试钉时间：窗口是「``now`` 往前 ``days`` 天」，默认取当前 UTC
        时间。夹具用固定日期时一定要传它，否则夹具滑出窗口的那天整批断言会变成
        0 条（2026-11-12 的教训：夹具 11-03、默认窗口从 11-05 起算）。
    """
    try:
        days = max(1, int(days))
    except (TypeError, ValueError):
        days = 7

    # 先把结构补全：任何提前 return / 异常路径都天然带齐空聚合字段。
    out: dict = {
        "days": days,
        "rows": [],
        "total": {},
        "by_scene": {},
        "by_model": {},
        "by_day": [],
        "failures": [],
    }
    since = ((now or datetime.now(timezone.utc)) - timedelta(days=days)).isoformat(
        timespec="milliseconds")

    try:
        db = get_db()
        if db is None:
            out["error"] = "MongoDB 不可用"
            return out

        pipeline = [
            {"$match": {"created_at": {"$gte": since}}},
            {"$group": {
                "_id": {"model": "$model", "scene": "$scene"},
                "n": {"$sum": 1},
                "prompt_tokens": {"$sum": "$prompt_tokens"},
                "completion_tokens": {"$sum": "$completion_tokens"},
                "total_tokens": {"$sum": "$total_tokens"},
                "latency_sum": {"$sum": "$latency_ms"},
                "avg_latency_ms": {"$avg": "$latency_ms"},
                "ok_count": {"$sum": {"$cond": ["$ok", 1, 0]}},
                # 逐条计量点：为了 by_day 不必再打一次 Mongo，聚合时把最小
                # 字段随行带出，Python 侧按北京日期归并（字段含义见
                # ``_add_day_point`` ；用短名控制 BSON 体积）。
                "day_points": {"$push": {
                    "at": "$created_at",
                    "l": "$latency_ms",
                    "p": "$prompt_tokens",
                    "c": "$completion_tokens",
                    "t": "$total_tokens",
                    "ok": {"$cond": ["$ok", 1, 0]},
                }},
            }},
            # 调用量大的排前面；同量时按 model/scene 稳定排序，方便 diff 报表。
            {"$sort": {"n": -1, "_id.model": 1, "_id.scene": 1}},
        ]

        rows: list[dict] = []
        by_scene: dict = {}
        by_model: dict = {}
        by_day: dict = {}
        skipped_points = 0
        total_n = 0
        total_prompt = 0
        total_completion = 0
        total_tokens = 0
        total_latency = 0
        total_ok = 0

        for item in db[COLL].aggregate(pipeline):
            group = item.get("_id") or {}
            # rows 里的 model/scene 保持原样（历史字段不变），分组 key 另行归一化。
            scene_key = _group_key(group.get("scene"))
            model_key = _group_key(group.get("model"))
            n = _as_int(item.get("n"))
            prompt_tokens = _as_int(item.get("prompt_tokens"))
            completion_tokens = _as_int(item.get("completion_tokens"))
            tokens = _as_int(item.get("total_tokens"))
            latency_sum = _as_int(item.get("latency_sum"))
            ok_count = _as_int(item.get("ok_count"))
            # $avg 由 Mongo 算好；自己再用 latency_sum/n 兜底，避免假 DB 少给字段
            avg_latency = item.get("avg_latency_ms")
            if avg_latency is None:
                avg_latency = (latency_sum / n) if n else 0.0

            rows.append({
                "model": group.get("model", ""),
                "scene": group.get("scene", ""),
                "n": n,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": tokens,
                "avg_latency_ms": round(float(avg_latency), 1),
                "ok_rate": round(ok_count / n, 4) if n else 0.0,
            })
            total_n += n
            total_prompt += prompt_tokens
            total_completion += completion_tokens
            total_tokens += tokens
            total_latency += latency_sum
            total_ok += ok_count

            # by_scene / by_model 在已按 model+scene 聚合的行上再归并一层：
            # 口径与 rows 完全一致，不用额外的 Mongo 往返。
            for groups, name in ((by_scene, scene_key), (by_model, model_key)):
                _add_to_group(groups, name, n, ok_count, prompt_tokens,
                              completion_tokens, tokens, latency_sum)

            # by_day 同样只是这层归并：日期来自聚合行随行带出的逐条点。
            for point in item.get("day_points") or ():
                if not _add_day_point(by_day, point):
                    skipped_points += 1

        if skipped_points:
            logger.debug("token_usage 有 %d 条记录的 created_at 无法解析，"
                         "已跳过 by_day 分桶", skipped_points)

        out["rows"] = rows
        out["total"] = {
            "n": total_n,
            "prompt_tokens": total_prompt,
            "completion_tokens": total_completion,
            "total_tokens": total_tokens,
            "avg_latency_ms": round(total_latency / total_n, 1) if total_n else 0.0,
            "ok_rate": round(total_ok / total_n, 4) if total_n else 0.0,
        }
        out["by_scene"] = _finalize_groups(by_scene)
        out["by_model"] = _finalize_groups(by_model)
        out["by_day"] = _finalize_day_groups(by_day)
        # 失败明细单独查：这一块挂了也只丢 failures，不动上面的聚合结果。
        out["failures"] = _recent_failures(db, since)
        return out
    except Exception as e:
        logger.debug("token_usage 聚合失败（已忽略）: %s: %s", type(e).__name__, e)
        out["rows"] = []
        out["total"] = {}
        out["by_scene"] = {}
        out["by_model"] = {}
        out["by_day"] = []
        out["failures"] = []
        out["error"] = f"{type(e).__name__}: {e}"
        return out
