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
        ``{"rows": [...], "total": {...}, "days": days}``；每行及 ``total``
        含 ``n`` / ``prompt_tokens`` / ``completion_tokens`` / ``total_tokens``
        / ``avg_latency_ms`` / ``ok_rate``。Mongo 不可用或聚合失败时返回
        ``{"rows": [], "total": {}, "days": days, "error": "..."}``，不抛异常。
    """
    try:
        days = max(1, int(days))
    except (TypeError, ValueError):
        days = 7

    out: dict = {"rows": [], "total": {}, "days": days}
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
        total_n = 0
        total_prompt = 0
        total_completion = 0
        total_tokens = 0
        total_latency = 0
        total_ok = 0

        for item in db[COLL].aggregate(pipeline):
            group = item.get("_id") or {}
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

        out["rows"] = rows
        out["total"] = {
            "n": total_n,
            "prompt_tokens": total_prompt,
            "completion_tokens": total_completion,
            "total_tokens": total_tokens,
            "avg_latency_ms": round(total_latency / total_n, 1) if total_n else 0.0,
            "ok_rate": round(total_ok / total_n, 4) if total_n else 0.0,
        }
        return out
    except Exception as e:
        logger.debug("token_usage 聚合失败（已忽略）: %s: %s", type(e).__name__, e)
        out["rows"] = []
        out["total"] = {}
        out["error"] = f"{type(e).__name__}: {e}"
        return out
