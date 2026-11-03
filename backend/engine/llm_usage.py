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
        ...                       # extra 中的非保留字段
    }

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

# 聚合文档的固定字段。extra 不允许覆盖这些键，否则统计口径会被调用方污染。
_RESERVED_FIELDS = frozenset({
    "model", "provider", "scene", "latency_ms", "prompt_chars",
    "completion_chars", "prompt_tokens", "completion_tokens", "total_tokens",
    "ok", "error", "created_at",
})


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


def _round_half_up(value: float) -> int:
    """四舍五入取整。

    Python 内置 ``round`` 是「银行家舍入」（2.5 → 2），报表口径要求
    2.5 → 3，所以显式 +0.5 再截断；延迟非负，int() 截断等价于向下取整。
    """
    if value <= 0:
        return 0
    return int(value + 0.5)


def _new_group() -> dict:
    """``by_scene`` / ``by_model`` 的累加器。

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
    """把一个聚合行累加进 ``by_scene`` / ``by_model`` 的对应分组。"""
    bucket = groups.get(name)
    if bucket is None:
        bucket = groups[name] = _new_group()
    bucket["n"] += n
    bucket["ok"] += ok
    bucket["prompt_tokens"] += prompt_tokens
    bucket["completion_tokens"] += completion_tokens
    bucket["total_tokens"] += total_tokens
    bucket["latency_sum"] += latency_sum


def _finalize_groups(groups: dict) -> dict:
    """把累加器转成对外的 ``by_scene`` / ``by_model`` 结构。"""
    result: dict = {}
    for name, bucket in groups.items():
        n = bucket["n"]
        # 防御脏数据：ok 条数不可能多过总条数，否则 failed 会变负数。
        ok = min(bucket["ok"], n)
        result[name] = {
            "n": n,
            "ok": ok,
            "failed": n - ok,
            "prompt_tokens": bucket["prompt_tokens"],
            "completion_tokens": bucket["completion_tokens"],
            "total_tokens": bucket["total_tokens"],
            "latency_ms_avg": (_round_half_up(bucket["latency_sum"] / n)
                               if n else 0),
        }
    return result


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
           error: str | None = None, extra: dict | None = None) -> None:
    """记录一次 LLM 调用。永不抛异常，也永不阻塞主流程。

    Args:
        model: 实际使用的模型名（如 ``deepseek-chat``）。
        provider: 网关/供应商（如 ``opencode``）。
        scene: 调用场景标签（如 ``quick_analysis`` / ``deep_analysis``）。
        latency_ms: 本次调用耗时（毫秒）。
        prompt_chars: 提示词字符数。
        completion_chars: 模型输出字符数（失败时通常为 0）。
        ok: 是否成功。
        error: 失败原因；成功时可为 ``None``。
        extra: 附加字段；值为 ``None`` / 空字符串的键会被丢弃，
            且不会覆盖本模块的保留字段。

    Mongo 不可用或写入失败时静默返回，仅记录 debug 日志。
    """
    try:
        prompt_chars = _as_int(prompt_chars)
        completion_chars = _as_int(completion_chars)
        prompt_tokens = estimate_tokens(prompt_chars)
        completion_tokens = estimate_tokens(completion_chars)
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


def summarize(days: int = 7) -> dict:
    """按 ``model + scene`` 聚合最近 ``days`` 天的调用情况。

    Returns:
        固定结构 ``{"days", "rows", "total", "by_scene", "by_model",
        "failures"}``：

        - ``rows`` / ``total``：历史字段不变，按 ``model + scene`` 聚合，
          含 ``n`` / ``prompt_tokens`` / ``completion_tokens`` /
          ``total_tokens`` / ``avg_latency_ms`` / ``ok_rate``。
        - ``by_scene`` / ``by_model``：按 scene / model 归并，每组含
          ``n`` / ``ok`` / ``failed`` / ``prompt_tokens`` /
          ``completion_tokens`` / ``total_tokens`` / ``latency_ms_avg``；
          空 key 记为 ``"(unknown)"``，``latency_ms_avg`` 四舍五入取整。
        - ``failures``：最近 ``FAILURES_LIMIT`` 条 ``ok=False`` 的记录，
          含 ``model`` / ``scene`` / ``latency_ms`` / ``error`` /
          ``created_at``，按 ``created_at`` 倒序。

        Mongo 不可用或聚合失败时不抛异常：返回 ``error``，且
        ``rows=[]`` / ``total={}`` / ``by_scene={}`` / ``by_model={}`` /
        ``failures=[]``，方便调用方统一处理。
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
        "failures": [],
    }
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(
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
            }},
            # 调用量大的排前面；同量时按 model/scene 稳定排序，方便 diff 报表。
            {"$sort": {"n": -1, "_id.model": 1, "_id.scene": 1}},
        ]

        rows: list[dict] = []
        by_scene: dict = {}
        by_model: dict = {}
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
        # 失败明细单独查：这一块挂了也只丢 failures，不动上面的聚合结果。
        out["failures"] = _recent_failures(db, since)
        return out
    except Exception as e:
        logger.debug("token_usage 聚合失败（已忽略）: %s: %s", type(e).__name__, e)
        out["rows"] = []
        out["total"] = {}
        out["by_scene"] = {}
        out["by_model"] = {}
        out["failures"] = []
        out["error"] = f"{type(e).__name__}: {e}"
        return out
