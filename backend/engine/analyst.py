"""生成结构化交易信号：深度分析（TradingAgents-CN 多智能体）+ 快速巡检。"""
import contextlib
import json
import logging
import math
import os
import sys
import threading
import time
import zlib
from datetime import date
from typing import Optional

from backend.config import get_config, get_llm_config, get_ta_path
from backend.models import Action, Signal

logger = logging.getLogger(__name__)

# ── reasoning 的分析模式前缀 ──────────────────────────────────────────
# 台账里能一眼分辨「这条是深析还是快速」的文本标记（2026-11 起另有
# `signals.analysis_kind` 列，历史行只有文本）。快速分析原来就有
# `[快速分析]`，深析没有 —— 看起来像「没前缀=深析」的隐含约定，实际是漏写。
# 两条路径都用 `with_kind_prefix` 拼，空格口径只有一处；只影响新写入的数据，
# 不回填历史（历史 reasoning 是复盘/邮件里唯一的文字依据，不能改写）。
DEEP_REASONING_PREFIX = "[深度分析]"
FAST_REASONING_PREFIX = "[快速分析]"


def with_kind_prefix(reasoning: Optional[str], prefix: str) -> str:
    """在理由开头加模式前缀：空理由不留尾随空格，理由本身原样保留。"""
    text = "" if reasoning is None else str(reasoning)
    return f"{prefix} {text}" if text.strip() else prefix


def _record_llm(model: str, llm_cfg: dict, scene: str, latency_ms: int,
                prompt_chars: int, completion_chars: int, ok: bool,
                error: Optional[str] = None,
                prompt_sections: Optional[dict] = None,
                usage: Optional[dict] = None,
                stages: Optional[dict] = None,
                extra: Optional[dict] = None,
                token_source: Optional[str] = None) -> None:
    """把一次 LLM 调用的用量记到 token_usage；计量失败绝不能影响主流程。

    ``extra`` 原样透传给 ``llm_usage.record``：它的键会被**平铺**进落库文档
    （`doc[key] = value`，不嵌套一层 ``extra``），值为 ``None`` 的键由 record
    丢弃。本函数不加工，避免两处口径分叉。
    """
    try:
        from backend.engine import llm_usage
        llm_usage.record(
            model=str(model or ""), provider=str(llm_cfg.get("provider") or ""),
            scene=scene, latency_ms=int(latency_ms),
            prompt_chars=int(prompt_chars), completion_chars=int(completion_chars),
            ok=bool(ok), error=(str(error)[:200] if error else None),
            prompt_sections=prompt_sections,
            usage=usage, stages=stages, extra=extra,
            token_source=token_source,
        )
    except Exception as e:  # pragma: no cover - 计量是旁路
        logger.debug("[llm_usage] 记录失败: %s", e)


# 节点耗时摘要的体积上限：只留最慢的 5 个节点。整条 deep_signal 记录本来就
# 很小，没必要把 TradingAgents 的几十个节点原样搬进 token_usage。
_AGENT_TIMING_TOP_N = 5

# TradingAgents ``performance_metrics.category_timings`` 的固定六个类别。
# 按这个顺序输出，台账前后两次可直接对比；未来新增的类别不写（字段口径稳定）。
_AGENT_TIMING_CATEGORIES = ("analyst_team", "tool_calls", "message_clearing",
                            "research_team", "trading_team", "other")


def _agent_timing(pm: Optional[dict]) -> Optional[dict]:
    """把 ``performance_metrics`` 压成可落库的节点耗时摘要（<1KB）。

    ``analyze_stock`` 的 agents 段实测 371s（占深度分析 95%），但原来只记一个
    总数，看不出钱花在哪个节点。TradingAgents 在 ``final_state`` 的
    ``performance_metrics`` 里已经按节点/类别分好了，这里只做压缩，不重算。

    返回值::

        {"total_s": 371.23, "nodes": 9,
         "top": [{"node": "Trader", "s": 152.4}, ...],   # 最多 5 个
         "category_pct": {"analyst_team": 41.2, ...}}     # 只含出现的类别

    边界（都是为了「计量是旁路」：坏数据只能少记，不能抛）：
    - ``pm`` 非 dict 或空 dict → ``None``，调用方据此不写字段；
    - ``node_timings`` 非 dict / 空 → ``top`` 为空列表；
    - 节点耗时不是数字（bool / 字符串 / None / NaN）→ 跳过该节点；
    - ``node_count`` 缺失或非法 → 退回「有效节点数」；
    - ``total_time`` 缺失或非法 → 退回节点耗时之和（仍是实测值）；都没有则 0；
    - ``category_timings`` 里某类缺失 / 非 dict / ``percentage`` 非数值 → 跳过该类。

    ``round`` 用 Python 内置（两位/一位小数），这里只做展示，不参与任何计算。
    """
    if not isinstance(pm, dict) or not pm:
        return None

    def _seconds(value) -> Optional[float]:
        """只认有限实数：bool 是 int 子类，必须单独排除。"""
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = float(value)
        return number if math.isfinite(number) else None

    node_timings = pm.get("node_timings")
    node_seconds: list[tuple[str, float]] = []
    if isinstance(node_timings, dict):
        for name, value in node_timings.items():
            sec = _seconds(value)
            if sec is None:
                continue
            node_seconds.append((str(name), sec))
    # 秒降序；同秒按节点名升序 —— 平票时顺序也稳定，便于跨天 diff。
    node_seconds.sort(key=lambda item: (-item[1], item[0]))
    top = [{"node": name, "s": round(sec, 2)}
           for name, sec in node_seconds[:_AGENT_TIMING_TOP_N]]

    total_s = _seconds(pm.get("total_time"))
    if total_s is None:
        total_s = sum(sec for _name, sec in node_seconds) if node_seconds else 0.0

    node_count = _seconds(pm.get("node_count"))
    nodes = (len(node_seconds) if node_count is None
             else max(0, int(node_count)))

    category_pct: dict[str, float] = {}
    category_timings = pm.get("category_timings")
    if isinstance(category_timings, dict):
        for key in _AGENT_TIMING_CATEGORIES:
            bucket = category_timings.get(key)
            if not isinstance(bucket, dict):
                continue
            pct = _seconds(bucket.get("percentage"))
            if pct is None:
                continue
            category_pct[key] = round(pct, 1)

    return {"total_s": round(total_s, 2), "nodes": nodes,
            "top": top, "category_pct": category_pct}


# ── 深度分析的真 token 计量 ────────────────────────────────────────────
#
# 为什么要在运行期临时 patch 客户端：
# TradingAgents-CN 的 propagate() 只把 final_state 交回来，performance_metrics
# 里只有节点耗时、没有 token 计数；各分析师的 messages 又会被 Msg Clear 节点
# 清空，事后从 state 里翻不到 usage_metadata。真实用量只剩一个地方还活着：
# 每次 LLM 调用返回的 ChatResult。所以只能在调用发生的那一刻把它截下来。
#
# 为什么只在深度分析期间开：这是进程级的**类** patch。常开的话，快速巡检、
# 第二模型等所有 ChatOpenAI 调用都会累进同一个计数器，deep_signal 的口径立刻
# 失真；只在 propagate 这一段开、退出即还原。同一进程里并发跑多个
# analyze_stock 时，锁 + 引用计数保证先退出的那个不会把别人还在用的 patch 拆掉；
# 代价是计数器是进程级的，并发窗口内的用量会合并计数（宁可多算进「深度分析」
# 这一档，也不能拆掉 patch 漏计）。
_METER_USAGE_SOURCE = "provider:meter"    # 真用量来源标记（落 extra.usage_source）
_METER_LOCK = threading.Lock()
_METER_DEPTH = 0                          # 有几层 meter 活着（嵌套/并发共用）
_METER_COUNTS = {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0}
# 按模型名拆的调用次数/用量：深度分析里 analysts/researchers 走 deep_think_llm，
# 交易员/风控等角色走 quick_think_llm，两者单价差一个量级。只记总量会把
# 「这一只到底花了多少钱」算成单一模型的价，成本报表就失真。
_METER_MODELS: dict = {}
_METER_PATCH = None                       # patch 前的方法状态，最后一层退出时还原


def _token_int(value) -> Optional[int]:
    """把 provider 给的一个 token 数归一成非负 int；拿不准就返回 None。

    bool 是 int 子类，必须单独排除；None / 字符串 / 负数 / NaN / inf 都不猜，
    脏值当成「没给」—— 宁可少记，也不把 0 或负数写成真实用量。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number >= 0 else None


def _tokens_from_mapping(data, prompt_key: str,
                         completion_key: str) -> tuple[int, int]:
    """从一段 usage 结构里取 ``(prompt, completion)``。

    ``total_tokens`` 只用来补缺的那一段（provider 偶尔只给 total + 一段）；
    两段都缺时不从 total 猜（拆不开），返回 ``(0, 0)`` 交给下一个来源。
    """
    if not isinstance(data, dict):
        return (0, 0)
    prompt = _token_int(data.get(prompt_key))
    completion = _token_int(data.get(completion_key))
    total = _token_int(data.get("total_tokens"))
    if total is not None:
        if prompt is None and completion is not None and total >= completion:
            prompt = total - completion
        elif completion is None and prompt is not None and total >= prompt:
            completion = total - prompt
    return (prompt or 0, completion or 0)


def _usage_from_llm_result(result) -> tuple[int, int]:
    """从一次 ChatResult 里尽力提取 ``(prompt_tokens, completion_tokens)``。

    按顺序尝试，取第一个非零来源：

    1. ``result.llm_output["token_usage"]`` —— OpenAI 兼容网关最常见的位置；
    2. ``result.llm_output["usage"]`` —— 有的网关/包装层会换个名字放；
    3. ``result.generations[i].message.usage_metadata`` —— langchain 标准字段，
       多条 generation 累加（``n>1`` 时会有多条）。

    全都取不到、结构不认识、值是脏数据 → ``(0, 0)``，绝不抛：计量是旁路，
    不能因为 provider 换了字段名就让整条深度分析失败。
    """
    try:
        llm_output = getattr(result, "llm_output", None)
    except Exception:
        llm_output = None
    if isinstance(llm_output, dict):
        for key in ("token_usage", "usage"):
            pair = _tokens_from_mapping(llm_output.get(key),
                                        "prompt_tokens", "completion_tokens")
            if pair[0] or pair[1]:
                return pair
    try:
        generations = list(getattr(result, "generations", None) or ())
    except Exception:
        generations = []
    prompt = completion = 0
    for generation in generations:
        try:
            message = getattr(generation, "message", None)
            metadata = getattr(message, "usage_metadata", None)
        except Exception:
            continue
        pair = _tokens_from_mapping(metadata, "input_tokens", "output_tokens")
        prompt += pair[0]
        completion += pair[1]
    return (prompt, completion)


def _meter_model_name(client) -> str:
    """取一次调用所属的模型名，用于按模型拆分成本。

    ``ChatOpenAI`` 的公开属性是 ``model_name``（老版本可能是 ``model``）；
    两个都拿不到就记 ``"unknown"``——宁可标未知，也不猜一个单价。
    """
    for attr in ("model_name", "model"):
        try:
            value = getattr(client, attr, None)
        except Exception:
            continue
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "unknown"


def _meter_add(result, model: str = "unknown") -> None:
    """把一次成功调用的用量并进计数器；提取失败只少记这一次，不影响调用方。"""
    try:
        prompt, completion = _usage_from_llm_result(result)
        with _METER_LOCK:
            _METER_COUNTS["calls"] += 1
            _METER_COUNTS["prompt_tokens"] += prompt
            _METER_COUNTS["completion_tokens"] += completion
            entry = _METER_MODELS.get(model)
            if entry is None:
                entry = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
                _METER_MODELS[model] = entry
            entry["calls"] += 1
            entry["prompt_tokens"] += prompt
            entry["completion_tokens"] += completion
    except Exception as e:  # pragma: no cover - 计量失败只能少记
        logger.debug("[deep_token_meter] 用量提取失败: %s", e)


def _meter_restore_attr(target, name: str, existed: bool, original) -> None:
    """把 ``target.name`` 还原成 patch 前的样子；还原失败只记 debug。"""
    try:
        if existed:
            setattr(target, name, original)
        else:
            delattr(target, name)
    except Exception as e:  # pragma: no cover - 类被替换等极端情况
        logger.debug("[deep_token_meter] 还原 %s.%s 失败: %s",
                     type(target).__name__, name, e)


def _meter_install(client_cls) -> None:
    """第一次进入 meter 时打 patch；嵌套进入只加引用计数。"""
    global _METER_DEPTH, _METER_PATCH
    with _METER_LOCK:
        if _METER_DEPTH > 0:
            _METER_DEPTH += 1
            return
        had_generate = "_generate" in client_cls.__dict__
        had_agenerate = "_agenerate" in client_cls.__dict__
        original_generate = getattr(client_cls, "_generate", None)
        original_agenerate = getattr(client_cls, "_agenerate", None)

        def _generate(self, *args, **kwargs):
            # 先调原实现：异常原样往外抛（meter 不吞、也不改异常）；只有正常
            # 返回的结果才拿来提用量。
            result = original_generate(self, *args, **kwargs)
            _meter_add(result, _meter_model_name(self))
            return result

        async def _agenerate(self, *args, **kwargs):
            result = await original_agenerate(self, *args, **kwargs)
            _meter_add(result, _meter_model_name(self))
            return result

        state = [client_cls, had_generate, False, original_generate,
                 had_agenerate, False, original_agenerate]
        try:
            if callable(original_generate):
                setattr(client_cls, "_generate", _generate)
                state[2] = True
            if callable(original_agenerate):
                setattr(client_cls, "_agenerate", _agenerate)
                state[5] = True
        except Exception:
            # 只 patch 了一半就失败：先把已打的还原，再让上层退化为空 meter。
            if state[2]:
                _meter_restore_attr(client_cls, "_generate", had_generate,
                                    original_generate)
            raise
        _METER_COUNTS["prompt_tokens"] = 0
        _METER_COUNTS["completion_tokens"] = 0
        _METER_COUNTS["calls"] = 0
        _METER_MODELS.clear()
        _METER_PATCH = tuple(state)
        _METER_DEPTH = 1


def _meter_release() -> tuple:
    """退出 meter：最后一层退出时还原 patch，返回 ``(计数快照, 按模型明细)``。"""
    global _METER_DEPTH, _METER_PATCH
    with _METER_LOCK:
        if _METER_DEPTH > 0:
            _METER_DEPTH -= 1
        snapshot = dict(_METER_COUNTS)
        # 按模型的拆分跟着快照一起返回，但**不塞进**快照字典：``_deep_token_meter``
        # 交出去的 usage 一直是三键的 dict（文档、既有测试、调用方都按这个契约），
        # 模型明细挂在 :class:`_MeterUsage` 的属性上。
        models = {name: dict(entry) for name, entry in _METER_MODELS.items()}
        if _METER_DEPTH > 0:
            return snapshot, models
        state, _METER_PATCH = _METER_PATCH, None
        if state is not None:
            (client_cls, had_generate, patched_generate, original_generate,
             had_agenerate, patched_agenerate, original_agenerate) = state
            if patched_generate:
                _meter_restore_attr(client_cls, "_generate", had_generate,
                                    original_generate)
            if patched_agenerate:
                _meter_restore_attr(client_cls, "_agenerate", had_agenerate,
                                    original_agenerate)
        _METER_COUNTS["prompt_tokens"] = 0
        _METER_COUNTS["completion_tokens"] = 0
        _METER_COUNTS["calls"] = 0
        _METER_MODELS.clear()
        return snapshot, models


class _MeterUsage(dict):
    """meter 交出的用量 dict：三键契约不变，按模型的明细挂在 ``models`` 上。

    做成 dict 子类而不是多塞一个键，是为了让 ``usage == {"prompt_tokens": ...,
    "completion_tokens": ..., "calls": ...}`` 这类既有断言、以及把所有键平铺进
    落库文档的调用方继续保持原来的行为。
    """

    models: dict = {}


@contextlib.contextmanager
def _deep_token_meter():
    """深度分析期间临时计量 ChatOpenAI 的真实 token 用量。

    用法::

        with _deep_token_meter() as usage:
            ta.propagate(...)
        # usage == {"prompt_tokens": int, "completion_tokens": int, "calls": int}
        # usage.models == {模型名: {"calls", "prompt_tokens", "completion_tokens"}}

    - 只 patch ``ChatOpenAI._generate`` / ``_agenerate``，退出即还原（异常路径
      也还原）；锁 + 引用计数支持嵌套与并发，最后一层退出才拆 patch。
    - ``langchain_openai`` 不可用、或 patch 装不上时整个 meter 退化为空操作：
      yield 零值 dict、不抛任何异常，深度分析照常跑。
    - ``calls`` 是 patch 期间**正常返回**的模型调用次数；抛异常的调用不计数
      （异常原样抛出）。``calls > 0`` 但 token 全 0 说明 provider 没给 usage。
    - ``models`` 按 ``ChatOpenAI.model_name`` 分桶（拿不到记 ``unknown``）：
      深度分析里 analysts/researchers 走 deep_think_llm、交易员/风控走
      quick_think_llm，只记一个总模型名会把成本算成单一价。
    """
    usage = _MeterUsage({"prompt_tokens": 0, "completion_tokens": 0, "calls": 0})
    try:
        from langchain_openai import ChatOpenAI
    except Exception as e:
        logger.debug("[deep_token_meter] langchain_openai 不可用，"
                     "跳过真 token 计量: %s", e)
        yield usage
        return
    try:
        _meter_install(ChatOpenAI)
    except Exception as e:  # pragma: no cover - patch 失败只能退化为空操作
        logger.debug("[deep_token_meter] 安装计量 patch 失败，跳过: %s", e)
        yield usage
        return
    try:
        yield usage
    finally:
        # 无论 with 体内成功还是抛异常，退出都必须还原 patch；还原本身出错
        # 只能记 debug，绝不能盖掉 with 体内正在传播的异常。
        try:
            counts, models = _meter_release()
            usage.update(counts)
            usage.models = models
        except Exception as e:  # pragma: no cover - 兜底
            logger.debug("[deep_token_meter] 退出还原失败: %s", e)


def _deep_usage_payload(usage: Optional[dict]) -> Optional[dict]:
    """把 meter 的计数转成 ``llm_usage.record(usage=...)`` 认的结构。

    只有 ``calls > 0`` 且两段 token 之和 > 0 才算「抓到了」；否则返回 ``None``，
    调用方保持原来的 estimate 路径 —— 拿不到就明说拿不到，绝不冒充 provider 真值。
    """
    if not isinstance(usage, dict):
        return None
    try:
        calls = int(usage.get("calls") or 0)
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    if calls <= 0 or prompt + completion <= 0:
        return None
    return {"prompt_tokens": max(0, prompt),
            "completion_tokens": max(0, completion)}


def _deep_usage_meta(usage: Optional[dict]) -> Optional[dict]:
    """meter 抓到真用量时附带的来源标记与按模型拆分。

    2026-11-04 起 ``llm_usage.record`` 有了 ``token_source`` 参数，落库的
    ``token_source`` 由调用方显式写成 ``"provider:meter"``；这里保留
    ``usage_source`` 是为了和历史文档对齐（旧数据只有这个键）。

    另外附带 ``meter_models``：深度分析里 deep_think_llm（analysts/researchers）
    与 quick_think_llm（交易员/风控）单价不同，只有总量时成本报表只能按单一
    模型估价；按 ``usage.models`` 拆开后至少能看出「这只跑在哪个模型上」。
    """
    if _deep_usage_payload(usage) is None:
        return None
    try:
        calls = int((usage or {}).get("calls") or 0)
    except (TypeError, ValueError, OverflowError):
        calls = 0
    meta = {"usage_source": _METER_USAGE_SOURCE, "meter_calls": calls}
    # 正常来源是 _MeterUsage.models；也兼容调用方直接传带 "models" 键的普通 dict
    # （测试/历史数据），两者都没有就不写这个字段。
    models = getattr(usage, "models", None)
    if not isinstance(models, dict) or not models:
        models = (usage or {}).get("models") if isinstance(usage, dict) else None
    if isinstance(models, dict) and models:
        rows = []
        for name, entry in models.items():
            if not isinstance(entry, dict):
                continue
            rows.append({
                "model": str(name),
                "calls": _token_int(entry.get("calls")) or 0,
                "prompt_tokens": _token_int(entry.get("prompt_tokens")) or 0,
                "completion_tokens": _token_int(entry.get("completion_tokens")) or 0,
            })
        # 调用次数降序、同次数按模型名升序：跨天 diff 时顺序稳定。
        rows.sort(key=lambda row: (-row["calls"], row["model"]))
        if rows:
            meta["meter_models"] = rows[:8]
    return meta


def _deep_record_extra(stock_code, instrument_type, decision) -> dict:
    """组装 ``deep_signal`` 记账的归因字段：这是哪只票、模型给了什么结论。

    背景：``token_usage`` 里 57 条 ``scene="deep_signal"`` 全都没有 ``code`` /
    ``signals``。一次深析 ~50 万 token ~2 元、7 分钟，落库后归因不到标的，
    「深析过的票后来涨没涨」「深析值不值」都答不了。``stock_code`` /
    ``instrument_type`` / ``decision`` 本来就和记账在同一作用域里，只是没写进
    ``_extra``。返回的 dict 由调用方并进 ``_extra``，``llm_usage.record`` 会把它
    **平铺**进落库文档（不嵌套一层 extra）。

    约定（都是为了「归因字段不能反过来搞坏主流程」）：

    - ``code``：``str(stock_code).strip().upper()``，归因主键，**总是尽力写**；
      None / 空串 / 转换失败时不写这个键。
    - ``instrument_type``：去空白后非空才写。
    - ``decision_action``：取 ``decision.action`` 的**可读字符串**。有 ``.value``
      的（``backend.models.Action``）取 ``.value``，即 ``"买入"/"卖出"/"持有"``，
      与 ``process_signal`` 返回的 dict 里的字符串口径一致；``str(Action.BUY)``
      在 3.12 上是 ``"Action.BUY"``，落库后既不可读也不可查，故不用它。
      普通字符串原样保留（不映射、不校验 —— 记账发生在结论校验之前，模型给了
      个系统不认的方向时，那个原值本身就是诊断线索）。
    - ``decision_confidence``：``confidence`` 是 ``int``/``float`` 且不是 ``bool``
      时原样写入（不 round，保留模型自评精度）；``"0.8"`` 这类字符串**不转换**
      （转坏了就把「模型给的是字符串」这个事实抹掉了），与 bool / None / 缺失
      一样不写键。

    ``decision`` 的两种形状都要认：``SignalProcessor.process_signal`` 返回的
    **dict**（``analyze_stock`` 记账时 ``decision`` 就是它，不是 ``Signal``），
    以及 ``Signal`` 对象（属性访问）。取不到、形状异常、属性访问抛错一律当作
    「没有」，绝不抛 —— ``_record_llm`` 的契约是「计量失败绝不能影响主流程」，
    新增字段同样。``decision`` 为 None（``process_signal`` 返回空，或还没跑到
    那一步就失败）时只写 ``code`` / ``instrument_type``：宁缺勿造。
    """
    extra: dict = {}

    def _text(value, *, upper: bool = False) -> str:
        """转成去空白的字符串；None / 转换失败 → 空串。"""
        if value is None:
            return ""
        try:
            text = str(value).strip()
        except Exception:
            return ""
        return text.upper() if upper else text

    def _field(source, name: str):
        """从 dict / 对象上取一个字段；取不到或形状异常一律 None。"""
        if source is None:
            return None
        try:
            if isinstance(source, dict):
                return source.get(name)
            value = getattr(source, name, None)
            if value is not None:
                return value
            # Mapping 但不是 dict（MappingProxyType 等）：再试一次 .get
            getter = getattr(source, "get", None)
            return getter(name) if callable(getter) else None
        except Exception:
            return None

    code = _text(stock_code, upper=True)
    if code:
        extra["code"] = code
    itype = _text(instrument_type)
    if itype:
        extra["instrument_type"] = itype

    action = _field(decision, "action")
    if action is not None:
        try:
            readable = getattr(action, "value", action)
        except Exception:      # pragma: no cover - 属性访问异常的兜底
            readable = action
        action_text = _text(readable)
        if action_text:
            extra["decision_action"] = action_text

    confidence = _field(decision, "confidence")
    # bool 是 int 子类，必须单独排除：True 不是「置信度 1.0」。
    if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
        extra["decision_confidence"] = confidence
    return extra


# OpenAI 兼容厂商列表（用 custom_openai 路由）
_OPENAI_COMPAT = {"kimi", "minimax", "siliconflow", "openrouter",
                  "aihubmix", "qianfan", "oneapi", "opencode"}


class _NoopSituationMemory:
    """TradingAgents 长期记忆的空实现。

    记忆依赖 embeddings：bull/bear 反思每轮辩论都会 ``get_memories()`` 一次、
    ``add_situations()`` 一次。当前 LLM 网关（opencode zen）没有 ``/embeddings``
    （实测 403），真实现每次都要发一个注定失败的 HTTP 请求，再打一条 ERROR 和
    一条 WARNING，最后返回零向量 —— 结果本来就是「没有记忆」。

    这里直接把「没有记忆」实现出来：行为等价，但省掉一次深度分析里十几次失败
    调用和日志噪音。网关哪天提供 embeddings 了，把 ``analysis.ta_memory`` 打开
    就能用回真实现。
    """

    disabled_reason = "analysis.ta_memory=false"

    def __init__(self, name: str = "memory", config: Optional[dict] = None):
        self.name = name
        self.config = config or {}

    def get_memories(self, current_situation, n_matches: int = 1) -> list:
        return []

    def add_situations(self, situations_and_advice) -> None:
        return None

    def get_embedding_config_status(self) -> dict:
        return {"enabled": False, "reason": self.disabled_reason}

    def get_cache_info(self) -> dict:
        return {"collection_count": 0, "enabled": False}


def _install_noop_memory(module) -> bool:
    """把模块里的 FinancialSituationMemory 换成空实现（幂等）。"""
    if getattr(module, "_quant_noop_memory", False):
        return False
    module.FinancialSituationMemory = _NoopSituationMemory
    module._quant_noop_memory = True
    return True


def _maybe_disable_ta_memory(module) -> bool:
    """按配置决定是否关掉 TradingAgents 的长期记忆。

    默认关：网关没有 embeddings，开着只会产出空记忆 + 满屏 ERROR。
    返回是否真的做了替换。
    """
    enabled = bool(get_config().get("analysis", {}).get("ta_memory", False))
    if enabled:
        return False
    installed = _install_noop_memory(module)
    if installed:
        logger.info(
            "TradingAgents 长期记忆已关闭（analysis.ta_memory=false）："
            "当前 LLM 网关不提供 /embeddings，开着只会得到空记忆和 ERROR 噪音"
        )
    return installed


def analyze_stock(stock_code: str, analysis_date: Optional[str] = None,
                  instrument_type: Optional[str] = None) -> Signal:
    """
    分析单只股票，返回 Signal。
    analysis_date 格式 'YYYY-MM-DD'，默认今日。
    instrument_type 未传时按代码规则推断；ETF/可转债等无财报标的
    只跑市场+新闻分析师（基本面/社媒对其无数据可查，纯属空转）。

    本路径**按日期取数**（point-in-time）：``analysis_date`` 会透传给
    TradingAgents 的 ``propagate``，并作为 ``ta_data_bridge.market_data``
    的起止日期 —— 传过去的日期就只看到那天及之前的数据。这与
    ``analyze_stock_fast`` 的日期语义不同（那边日期只进 prompt，取数仍是
    当前值、不支持历史重放），两者不对称是有意保留的，详见后者的 docstring。
    """
    if analysis_date is None:
        analysis_date = date.today().isoformat()

    llm_cfg = get_llm_config()
    ta_path = get_ta_path()

    # 设置环境变量供 TradingAgents-CN 读取
    _set_env(llm_cfg)

    # 按标的类型裁剪分析师阵容
    if instrument_type is None:
        from backend.engine.screener import _code_to_type
        instrument_type = _code_to_type(stock_code)
    from backend.config import get_instrument_meta
    if get_instrument_meta(instrument_type).get("has_fundamental", True):
        selected_analysts = ["market", "social", "news", "fundamentals"]
    else:
        selected_analysts = ["market", "news"]

    # 失败记账：一次 analyze_stock 最多写一条 deep_signal 记录。
    # 深度分析的数据层可能在构造 Graph / propagate 阶段就失败（实测 AKShare
    # RemoteDisconnected、BaoStock 登录失败），而记账原来只写在 process_signal
    # 的 finally 里 —— 那些失败一条都不会留下，token_usage 里完全看不出
    # 「深度分析根本没跑起来」。_t0 记总耗时，失败时用它当 latency_ms。
    #
    # 三段计时（毫秒）：数据准备（import / 桥接 / 组装 Graph）、agents 执行
    # （propagate）、信号抽取（SignalProcessor）。每段单独用 perf_counter 量，
    # 失败路径也把已经发生的段带上，才能回答「深度分析的时间花在哪」。
    _t0 = time.perf_counter()
    _recorded = False
    _data_ms = 0
    _agents_ms = 0
    _signal_ms = 0
    _agents_t0 = None
    _signal_t0 = None
    pm = None      # TradingAgents 的 performance_metrics，propagate 成功后才可能有
    # propagate 期间的真 token 计数（meter 抓不到时保持零值）。成功/失败/异常
    # 三条记账路径都用这同一份快照，避免「异常时把已经花掉的 token 丢了」。
    _deep_usage = {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0}

    try:
        try:
            from tradingagents.graph.trading_graph import TradingAgentsGraph
            from tradingagents.graph.signal_processing import SignalProcessor
            # 记忆开关必须在构造 Graph 之前决定：构造时就会建 bull/bear memory。
            # 用 sys.modules 取已加载的模块，避免再写一次 livereload 之外的 import 路径
            # （测试里 tradingagents 是打桩进 sys.modules 的）。
            _tg_module = sys.modules.get("tradingagents.graph.trading_graph")
            if _tg_module is not None:
                _maybe_disable_ta_memory(_tg_module)
            from backend.engine import ta_data_bridge
            ta_data_bridge.install()
            if ta_data_bridge.is_etf(stock_code):
                ta_data_bridge.market_data(stock_code, analysis_date, analysis_date)

            provider = llm_cfg["provider"]
            # kimi/minimax 等通过 custom_openai 接入
            ta_provider = "custom_openai" if provider in _OPENAI_COMPAT else provider

            # 先加载 TA 默认配置（含 project_dir、data_cache_dir 等路径字段）
            from tradingagents.default_config import DEFAULT_CONFIG
            config = dict(DEFAULT_CONFIG)
            config.update({
                "llm_provider": ta_provider,
                "deep_think_llm": llm_cfg["deep_model"],
                "quick_think_llm": llm_cfg["quick_model"],
                "backend_url": llm_cfg["base_url"],
                "custom_openai_base_url": llm_cfg["base_url"],   # TA custom_openai 模式读这个 key
                "max_debate_rounds": llm_cfg["max_debate_rounds"],
                "max_risk_discuss_rounds": llm_cfg["max_risk_discuss_rounds"],
                "online_tools": False,
                "online_news": True,
            })

            logger.info(f"开始分析 {stock_code} @ {analysis_date}，类型={instrument_type}，"
                        f"分析师={selected_analysts}，LLM={provider}/{llm_cfg['deep_model']}")
            ta = TradingAgentsGraph(selected_analysts=selected_analysts, debug=False, config=config)
            # 数据准备（取数 + 组装 Graph）到此结束，下面进入 agents 执行。
            _data_ms = int((time.perf_counter() - _t0) * 1000)
            _agents_t0 = time.perf_counter()
            try:
                # 只包 propagate：deep 的多次 LLM 调用全在这里；后面的
                # process_signal 走 quick 模型、单独记 quick_analysis 的账，
                # 不能混进 deep_signal 的 provider 用量（同一笔钱不能记两次）。
                # TA 无回调分支请求 values 流，却按节点 updates 合并，会在 messages
                # 列表处抛 dictionary update sequence 异常；回调分支使用正确的 updates 流。
                with _deep_token_meter() as _deep_usage:
                    result, _ = ta.propagate(
                        stock_code, analysis_date,
                        progress_callback=lambda *args, **kwargs: None)
            finally:
                # propagate 抛异常时也要把已经跑掉的 agents 耗时记下来。
                _agents_ms = int((time.perf_counter() - _agents_t0) * 1000)
            # TradingAgents 的 final_state 里带着逐节点耗时（performance_metrics）。
            # 只接受 dict：propagate 偶尔返回 None/字符串时，后面的 result.get 本来
            # 就会抛 AttributeError，取值不能在这里再炸一次。
            pm = (result.get("performance_metrics")
                  if isinstance(result, dict) else None)
            _signal_t0 = time.perf_counter()

            trader_report = result.get("trader_investment_plan", "")
            if not trader_report:
                raise ValueError("TradingAgents-CN 未返回交易建议")

            from langchain_openai import ChatOpenAI
            quick_llm = ChatOpenAI(
                model=llm_cfg["quick_model"],
                base_url=llm_cfg["base_url"],
                api_key=llm_cfg["api_key"],
                default_headers=llm_cfg.get("extra_headers"),
                # 深层合成这一步也必须有超时：SDK 默认可能等到 TCP 层放弃，
                # 一只标的就能把整个盘前任务拖成 40 分钟。
                timeout=llm_cfg.get("timeout_s"),
                max_retries=0,
            )
            # TradingAgents-CN 自己取数、自己做技术分析，我们的八因子传不进去
            # （它只接收代码和日期）。但最终合成这一步是我们的 —— 把因子投票和
            # 历史结论附在报告后面，让它至少看得见。
            #
            # 不附的话会出现今天这种情况：三只标的的综合评分分别是 0.483/0.557/
            # 0.585（按本系统口径都该「持有」），深度分析全部输出「买入」，
            # 且理由里写「均线多头排列」而实际是空头排列、写「MACD正值」而实际
            # 是信号分歧、写「RSI接近超卖」而实际在健康区间。八因子、IC 分析、
            # 资金流口径修正，全都没影响到真正给出的建议。
            trader_report += _local_evidence(stock_code, instrument_type)

            processor = SignalProcessor(quick_llm)
            # 信号抽取阶段的计时从 propagate 返回后开始，到这条记录落库为止。
            try:
                decision = processor.process_signal(trader_report, stock_code)
            except Exception as _ps_exc:
                # 把真实异常留给 finally 的 error 字段：写「process_signal 返回空」
                # 会让「模型没给结论」和「解析器抛了」永远分不开，而这正是本函数
                # 记账要回答的问题。异常照旧继续往上抛。
                _ps_err = f"{type(_ps_exc).__name__}: {_ps_exc}"[:300]
                raise
            finally:
                _signal_ms = int((time.perf_counter() - _signal_t0) * 1000)
                _total_ms = int((time.perf_counter() - _t0) * 1000)
                # 深度分析的 prompt 由 SignalProcessor/TradingAgents 内部再拼，
                # 这里拿到的是「喂给它的报告」长度，拆不出可靠的分段，故不传
                # prompt_sections（宁缺勿造）。
                #
                # token：propagate 期间 _deep_token_meter 从 ChatOpenAI 的
                # ChatResult 里截到了真用量就传 usage；没截到就传 None，保持
                # token_source="estimate" —— 绝不拿报告长度冒充 token。
                # 显式把来源标成 provider:meter：这两段是运行期从客户端截的，
                # 与「TA 自己回传」区分开，报表里一眼能看出是哪种真值。
                #
                # 但 performance_metrics 里的逐节点耗时是真数据：agents 段实测
                # 371s（占 95%），拆成 agent_timing 才回答得了「哪个节点最贵」。
                # pm 取不到时 _agent_timing 返回 None，record 丢掉这个键，
                # 历史文档结构不变。
                _usage = _deep_usage_payload(_deep_usage)
                _extra = {"agent_timing": _agent_timing(pm)}
                # 归因：这条 deep_signal 记的是哪只票、模型给了什么结论。
                # 此处 decision 还是 process_signal 返回的 dict（Signal 对象在
                # 函数末尾才构造），_deep_record_extra 两种形状都认；process_signal
                # 抛异常时 locals() 里没有 decision，退化成只写 code/类型。
                _extra.update(_deep_record_extra(stock_code, instrument_type,
                                                 locals().get("decision")))
                if _usage is not None:
                    _extra.update(_deep_usage_meta(_deep_usage) or {})
                _record_llm(
                    # 深度分析的主力模型是 deep_think_llm（analysts/researchers），
                    # 记成 quick_model 会让成本报表按便宜的单价算。
                    llm_cfg["deep_model"], llm_cfg, "deep_signal", _total_ms,
                    len(trader_report),
                    len(json.dumps(locals().get("decision") or {}, ensure_ascii=False)),
                    bool(locals().get("decision")),
                    None if locals().get("decision")
                    else locals().get("_ps_err") or "process_signal 返回空",
                    usage=_usage,
                    stages={"data_ms": _data_ms, "agents_ms": _agents_ms,
                            "signal_ms": _signal_ms},
                    extra=_extra,
                    token_source=(_METER_USAGE_SOURCE if _usage is not None
                                  else None))
                # 这个 finally 必定写了一条（成功或 process_signal 自己抛异常），
                # 下面的一句话兜底不能再补第二条。
                _recorded = True
        except Exception as exc:
            # 走到这里说明连 process_signal 都没进（import / 构造 Graph /
            # propagate / 附证据失败），或 process_signal 自己抛了异常。
            # 后者的 finally 已经记过一条，_recorded 为 True，这里不能再记。
            if not _recorded:
                try:
                    if _agents_t0 is None:
                        # 连 propagate 都没进：已经发生的耗时都算数据准备。
                        _data_ms = int((time.perf_counter() - _t0) * 1000)
                    _total_ms = int((time.perf_counter() - _t0) * 1000)
                    # propagate 已经花掉的 token 在异常路径同样要记：meter 只在
                    # propagate 期间开着，此时快照里就是真实发生的用量。
                    _usage = _deep_usage_payload(_deep_usage)
                    # propagate 期间主力是 deep_think_llm：失败照样按 deep_model
                    # 记账，否则同一条链路成功/失败会落成两个模型，成本报表
                    # 按便宜单价折算失败的那半边。
                    # 失败记录同样要能归因到标的：这条路径（import / 构造 Graph /
                    # propagate 失败）还没有结论，只有 code 与标的类型。
                    _extra = _deep_record_extra(stock_code, instrument_type, None)
                    _extra.update(_deep_usage_meta(_deep_usage) or {})
                    _record_llm(llm_cfg["deep_model"], llm_cfg, "deep_signal",
                                _total_ms, 0, 0, False,
                                f"{type(exc).__name__}: {exc}"[:300],
                                usage=_usage,
                                stages={"data_ms": _data_ms,
                                        "agents_ms": _agents_ms,
                                        "signal_ms": _signal_ms},
                                extra=_extra)
                except Exception as _rec_err:  # pragma: no cover - 记账是旁路
                    logger.debug("[deep_signal] 失败记账异常: %s", _rec_err)
                _recorded = True
            # 原样抛给下面的兜底：对外仍是「分析异常」Signal，返回值语义不变
            raise
        if not isinstance(decision, dict) or decision.get("action") not in ("买入", "卖出", "持有"):
            raise ValueError("模型未返回有效交易决策")

        action_map = {"买入": Action.BUY, "卖出": Action.SELL, "持有": Action.HOLD}
        raw_action = decision.get("action", "持有")
        action = action_map.get(raw_action, Action.HOLD)
        reasoning = decision.get("reasoning", "")
        confidence = float(decision.get("confidence", 0.5))
        # 模型原判与原始置信度的旁路记录：必须在下面任何 floor / ceiling /
        # 置信度保底之前取值。这些规则会改写 action / confidence，改写之后
        # 就只剩 reasoning 的散文能看出模型原本怎么判 —— 统计「规则改写了
        # 多少、模型原判准不准」需要的是改之前的值。这两个变量不参与后续
        # 任何计算，只原样传给 Signal（raw_action=None / raw_confidence=None
        # 的异常占位路径见函数末尾）。
        raw_action_value = raw_action
        raw_confidence_value = confidence
        # 结论来源：默认模型原样输出。下面 floor / ceiling 分支谁最后改动了
        # 动作就覆盖成谁 —— 两条都命中时以最终生效的那条为准。
        decision_source = "model"
        try:
            from backend.engine import signal_history
            note = signal_history.reversal_note(stock_code, str(raw_action))
            if note:
                reasoning += note
                logger.info("%s 深度分析结论反转：%s", stock_code, note)
            # 深度分析不吃我们的因子，结论和因子对着干时先标注、再降级
            from backend.engine.qbot_strategies import evaluate_symbol
            tech_eval = evaluate_symbol(str(stock_code).split(".")[0].zfill(6),
                                        instrument_type or "stock") or {}
            score = tech_eval.get("score")
            tech_signals = tech_eval.get("signals") or []
            # 结论与本地数据对账：reasoning 里的技术断言和因子投票冲突就标注
            try:
                from backend.engine import claim_check
                conflicts = claim_check.check_claims(reasoning, tech_signals)
                if conflicts:
                    reasoning += claim_check.note_for_reasoning(conflicts)
                    logger.warning("%s 结论与本地数据冲突：%s", stock_code, conflicts[:3])
            except Exception as e:
                logger.debug("%s 结论对账失败: %s", stock_code, e)
            dv = signal_history.divergence_note(str(raw_action), score)
            if dv:
                reasoning += dv
                logger.warning("%s 结论与因子背离：%s %s", stock_code, raw_action, dv)
            final, downgrade = signal_history.enforce_floor(
                str(raw_action), score, coverage=tech_eval.get("coverage"))
            if downgrade:
                action = action_map.get(final, Action.HOLD)
                reasoning = downgrade + reasoning
                confidence = min(confidence, 0.5)
                decision_source = "rule_floor"
                logger.warning("%s %s", stock_code, downgrade)
            # 对称兜底：评分过线、新闻无重大利空时，把「持有」升为「买入」。
            # 深度分析看不到我们的因子，这条和 enforce_floor 一起构成硬边界。
            news_guard = {}
            try:
                from backend.engine.news_sentiment import score_news_sentiment
                news_guard = score_news_sentiment(stock_code, instrument_type) or {}
            except Exception:
                pass
            final_up, upgrade = signal_history.enforce_ceiling(
                action.value, score, news_score=news_guard.get("score"),
                headlines=news_guard.get("headlines"),
                coverage=tech_eval.get("coverage"))
            if upgrade:
                action = action_map.get(final_up, Action.HOLD)
                reasoning = upgrade + reasoning
                decision_source = "rule_upgrade"
                bumped = signal_history.upgrade_confidence(
                    confidence,
                    get_config().get("risk", {}).get("min_confidence", 0.65))
                if bumped > confidence:
                    # 必须真的把置信度改掉：只写进理由、变量还是旧值的话，
                    # 紧接着的 buy_confidence_guard 会用旧值再抬一次，
                    # 结论里就出现两句几乎一样的「置信度由 0.58 抬至 0.70」。
                    reasoning += (f"（置信度由 {confidence:.2f} 抬至 {bumped:.2f} "
                                  f"以满足风控门槛）")
                    confidence = bumped
            else:
                cov_note = signal_history.ceiling_coverage_note(
                    score, tech_eval.get("coverage"))
                if cov_note:
                    reasoning = cov_note + reasoning
                    logger.warning("%s 因子覆盖不足，未升级为买入", stock_code)
                logger.warning("%s %s", stock_code, upgrade)
            # 评分过线的「买入」置信度保底：复盘校准会让模型诚实压置信度，
            # 不能因此被风控拦下（与升级规则对称）
            confidence, guard_note = signal_history.buy_confidence_guard(
                action.value, score, confidence,
                get_config().get("risk", {}).get("min_confidence", 0.65))
            if guard_note:
                reasoning += guard_note
                logger.warning("%s %s", stock_code, guard_note.strip("（）"))
        except Exception as e:
            # 这一段是「机械硬约束」：撞到异常就意味着后面的 floor/ceiling/置信度保底
            # 可能没跑完，结论里会少一层约束。2026-10-23 这里曾藏着一个
            # name error（else 分支误用 bumped），debug 级别下没人看得见 ——
            # 所以改成 warning 带栈，宁可日志吵，也不能让约束静默缺席。
            logger.warning("因子对照失败 %s（硬约束可能未全部生效）: %s",
                           stock_code, e, exc_info=True)

        signal = Signal(
            stock_code=stock_code,
            instrument_type=instrument_type,
            action=action,
            target_price=decision.get("target_price"),
            confidence=confidence,
            risk_score=float(decision.get("risk_score", 0.5)),
            # 前缀只在最后拼一次：上面的对账 / 降级 / 升级分支都会往 reasoning
            # 前插说明，早加会被挤到中间。异常路径（下面的 except）故意不加：
            # scheduler 靠 `startswith("分析异常:")` 分流错误记录，前缀会把它
            # 变成一条「正常结论」，那是行为改动，不是标注。
            reasoning=with_kind_prefix(reasoning, DEEP_REASONING_PREFIX),
            decision_source=decision_source,
            # 旁路：规则改写之前的模型原判（见上面 raw_action_value 的注释）。
            raw_action=raw_action_value,
            raw_confidence=raw_confidence_value,
            # 深度路径的档位是**始终注入**的（经 ``_local_evidence`` 里的
            # ``_market_context()``），所以成功构造的这条恒为 True。
            market_context=True,
        )
        logger.info(f"分析完成 {stock_code}: {action} 置信度={signal.confidence:.2f}")
        return signal

    except Exception as e:
        logger.error(f"分析 {stock_code} 失败: {e}", exc_info=True)
        return Signal(
            stock_code=stock_code,
            instrument_type=instrument_type if instrument_type else None,
            action=Action.HOLD,
            confidence=0.0,
            risk_score=1.0,
            reasoning=f"分析异常: {e}",
            # 异常占位不是模型输出、也没有任何规则改写过它：留空，不要冒充 model。
            decision_source=None,
            # 占位结论同样不是模型判断：原判与原始置信度一律为空，
            # 不能让「没有结论」在统计里变成一条「模型判持有」。
            raw_action=None,
            raw_confidence=None,
            # 分析没成功，不知道档位有没有送到模型面前：留 None（未知）。
            market_context=None,
        )


MIN_CALIBRATION_SAMPLES = 10   # 低于这个样本量，命中率不足以校准置信度
MIN_BUCKET_SAMPLES = 5         # 置信度分档同理


def _review_calibration() -> str:
    """把信号复盘的历史战绩写进 prompt，让模型校准自己的置信度。

    实测高置信信号命中率也只有 34% —— 模型普遍虚高。把复盘数字摆到
    它面前，要求 confidence 如实反映历史水平。复盘不可用时返回空串。

    样本太少时不能校准：2026-10-23 实测「买入 3 条、命中率 33%」这种数字
    进了 prompt，模型会照着一共 3 个样本压低所有买入的置信度 —— 这比不校准
    更糟。所以低于 MIN_CALIBRATION_SAMPLES 时只说明样本不足，不给百分比。
    """
    try:
        from backend.engine.signal_review import latest
        r = latest()
        if not r.get("available"):
            return ""
        o = r.get("overall", {})
        b, s = o.get("buy", {}), o.get("sell", {})
        nb, ns = int(b.get("n") or 0), int(s.get("n") or 0)
        lines = ["\n【本系统的历史战绩（信号复盘，仅用于校准 confidence，不是命令）】"]
        # 可选行：信息价值低于「成交口径」等核心行，预算不够时先砍它们。
        optional: list[str] = []
        cited = False
        if nb >= MIN_CALIBRATION_SAMPLES:
            cited = True
            lines.append(
                f"- 你过去给买入信号 {nb} 条，5日后命中率 "
                f"{round((b.get('hit_rate') or 0) * 100)}%"
                f"（平均收益 {b.get('avg_ret_pct')}%）")
        elif nb:
            lines.append(
                f"- 买入信号的历史样本只有 {nb} 条（<{MIN_CALIBRATION_SAMPLES}），"
                f"样本太少，不作为校准依据")
        if ns >= MIN_CALIBRATION_SAMPLES:
            cited = True
            lines.append(
                f"- 你过去给卖出信号 {ns} 条，5日后命中率 "
                f"{round((s.get('hit_rate') or 0) * 100)}%"
                f"（平均收益 {s.get('avg_ret_pct')}%）—— 不足一半说明多数卖出"
                f"事后看是错的，给卖出建议时请更严格，confidence 不要虚高")
        elif ns:
            lines.append(
                f"- 卖出信号的历史样本只有 {ns} 条（<{MIN_CALIBRATION_SAMPLES}），"
                f"样本太少，不作为校准依据")
        conf = r.get("by_confidence") or {}
        parts = [f"{k} → {round((v.get('hit_rate') or 0) * 100)}%"
                 for k, v in conf.items()
                 if int(v.get("n") or 0) >= MIN_BUCKET_SAMPLES]
        if parts:
            cited = True
            lines.append("- 你给的置信度与历史命中率的对应关系：" + "；".join(parts))

        # 大盘档位拆分：同一套判断在防御日/非防御日的成绩可能反向。
        # 不拆开，模型会把「防御日里普遍下跌」的差成绩归因到自己身上。
        by_regime = r.get("by_regime") or {}
        rd = by_regime.get("防御日") or {}
        rn = by_regime.get("非防御日") or {}
        if (int(rd.get("n") or 0) >= MIN_BUCKET_SAMPLES
                and rd.get("hit_rate") is not None):
            cited = True
            line = (f"- 信号当日大盘处于**防御档**时，你给过的 "
                    f"{int(rd.get('n') or 0)} 条买卖信号 5 日后命中率 "
                    f"{round((rd.get('hit_rate') or 0) * 100)}%")
            if (int(rn.get("n") or 0) >= MIN_BUCKET_SAMPLES
                    and rn.get("hit_rate") is not None):
                line += (f"；**非防御档** {int(rn.get('n') or 0)} 条命中率 "
                         f"{round((rn.get('hit_rate') or 0) * 100)}%")
            optional.append(line)

        # 命中率的统计口径：复盘把没成交的信号也按「假设全额成交」算了前向收益。
        # 如果直接把百分比摆给模型，它会把「从未发生的交易」当成自己的战绩。
        ex = r.get("execution") or {}
        n_filled = int(ex.get("filled") or 0)
        hit_filled = ex.get("filled_hit_rate")
        n_unfilled = int(ex.get("unexecuted") or 0) + int(ex.get("unknown") or 0)
        if n_filled >= MIN_CALIBRATION_SAMPLES and hit_filled is not None:
            cited = True
            lines.append(
                f"- 只算真实成交的 {n_filled} 条信号，5 日后命中率 "
                f"{round(hit_filled * 100)}%（这是账面口径，优先按它校准）")
        elif n_unfilled:
            lines.append(
                f"- 注意：上面的命中率是「假设信号日开盘价全额成交」的结果，"
                f"其中 {n_unfilled} 条实际没有成交（实盘不下单、风控拦下或早期无台账），"
                f"只能说明策略假设，不等于账面战绩，不要据此过度自信。")
        if o.get("beat_rate") is not None and max(nb, ns) >= MIN_CALIBRATION_SAMPLES:
            cited = True
            optional.append(
                f"- 相对沪深300：你的信号平均超额 {o.get('avg_excess_pct')}%，"
                f"跑赢指数比例 {round(o['beat_rate'] * 100)}% —— "
                f"普涨日里涨了不算本事，跑赢指数才算。")
        if not cited:
            lines.append("- 目前的历史样本还不足以校准置信度，请按技术面的实际强弱给分")
            return "\n".join(lines[:6])
        # 内容行最多 5 行：核心行（买卖战绩/置信度/成交口径）先占预算，
        # 档位拆分与跑赢指数只补位 —— 它们重要，但不能挤掉「样本可能没成交」。
        lines.extend(optional[:max(0, 5 - (len(lines) - 1))])
        lines.append("命中率低不禁止给信号，但 confidence 必须如实反映这个历史水平。")
        return "\n".join(lines)
    except Exception:
        return ""


def _price_snapshot(stock_code: str, instrument_type: Optional[str] = None) -> str:
    """最近行情的量化快照。

    为什么要有：深度分析由 TradingAgents-CN 自己取数，新上市的 ETF/个股它取不到，
    报告里就会写「净值、跟踪指数、折溢价、技术面与估值数据全部缺失」——而本地
    `daily_bars` 里其实有收盘序列。不给它，模型只能空转或编一个「名义锚」。
    这里只摆已结算的事实，不做判断。
    """
    code = str(stock_code).split(".")[0].zfill(6)
    lines: list[str] = []
    try:
        from backend.engine import bar_store

        df = bar_store.load_bars(code)
        if df is not None and len(df) >= 2 and "close" in df.columns:
            close = df["close"].astype(float)
            last = float(close.iloc[-1])
            day = str(df["date"].iloc[-1])[:10] if "date" in df.columns else ""
            bits = [f"最近交易日 {day}，收盘 {last:.3f}" if day else f"最新收盘 {last:.3f}"]

            def _pct(n: int) -> Optional[float]:
                if len(close) <= n:
                    return None
                base = float(close.iloc[-1 - n])
                return (last / base - 1) * 100 if base else None

            for label, n in (("5 日", 5), ("20 日", 20), ("60 日", 60)):
                v = _pct(n)
                if v is not None:
                    bits.append(f"{label} {v:+.2f}%")
            if len(close) >= 20 and "high" in df.columns:
                hi = float(df["high"].astype(float).iloc[-60:].max())
                if hi > 0:
                    bits.append(f"距 60 日高点 {(last / hi - 1) * 100:+.1f}%")
            if "amount" in df.columns:
                amt = df["amount"].astype(float).iloc[-20:]
                amt = amt[amt > 0]
                if len(amt):
                    bits.append(f"20 日均成交额 {float(amt.mean()) / 1e8:.2f} 亿")
            lines.append("；".join(bits))
    except Exception as e:  # pragma: no cover - 快照失败不该挡住分析
        logger.debug("行情快照失败 %s: %s", code, e)

    if str(instrument_type or "").startswith("etf"):
        try:
            from backend.engine import fund_flow

            flow = fund_flow.get_fund_flow(code)
            if flow and flow.get("net_pct") is not None:
                fdate = str(flow.get("date") or "")[:10]
                suffix = f"，{fdate}" if fdate else ""
                lines.append(f"主力资金（成分股加权{suffix}）净占比 {float(flow['net_pct']):+.2f}%")
            share = fund_flow.etf_share_signal(code)
            if share and share.get("reason"):
                lines.append(f"ETF 份额：{str(share.get('reason'))[:80]}")
        except Exception as e:  # pragma: no cover
            logger.debug("ETF 快照失败 %s: %s", code, e)

    if not lines:
        return ""
    return ("\n\n---\n【本系统的行情快照（已结算数据，供你核对上述报告里的价格/涨跌描述）】\n"
            + "\n".join(f"- {ln}" for ln in lines))


def _market_context() -> str:
    """当前大盘状态（本系统的择时口径）。

    深度分析读不到这一层：它不知道今天处在防御档、个股会被风控拦下，
    于是经常给出「买入」而实际根本不会执行。把档位摆到它面前，
    让它至少在建议里对齐「能不能买」这件事。
    """
    try:
        from backend.engine.market_regime import get_regime

        r = get_regime() or {}
        if not r.get("regime"):
            return ""
        allow = "可以新开仓" if r.get("allow_buy") else (
            "暂停新开仓（只有宽基/策略型 ETF 例外，且半仓）")
        scale = r.get("position_scale")
        asof = str(r.get("date") or "")[:10]
        head = f"- 当前 {r.get('regime')}档" + (f"（截至 {asof} 收盘）" if asof else "")
        line = head + f"：{r.get('reason')}"
        line += f"\n- 本档{allow}"
        if scale is not None:
            line += f"；仓位系数 {scale}"
        return "\n\n---\n【当前大盘状态（本系统择时口径）】\n" + line
    except Exception as e:  # pragma: no cover
        logger.debug("大盘状态附加失败: %s", e)
        return ""


# ── 快速分析要不要带大盘档位：三态开关 ────────────────────────────────
# ``analysis.fast_market_context`` 写在 YAML 里，人手可能写成 true / "on" /
# 1 / "split" 各种形状。Python 里非空串恒真，所以 "false" 会被当成打开 ——
# 与其在各调用点各自猜，不如在这里一次性归一。未知取值一律回落 off（即改动
# 前的行为），且只警告一次：本函数每次分析都会调，逐次 warning 会刷满日志。
CONTEXT_MODE_OFF = "off"
CONTEXT_MODE_ON = "on"
CONTEXT_MODE_SPLIT = "split"

_CONTEXT_MODE_WARNED = False   # 「未知取值只警告一次」的标志位；无需加锁


def _context_mode(value) -> str:
    """把 ``analysis.fast_market_context`` 的取值归一成 off / on / split。

    - ``None`` / ``False`` / ``0`` / 空串 / ``"off"`` / ``"false"`` / ``"no"`` /
      ``"0"``（不分大小写、允许首尾空白）→ ``off``
    - ``True`` / ``1`` / ``"on"`` / ``"true"`` / ``"yes"`` / ``"1"`` → ``on``
    - ``"split"`` → ``split``
    - 其它任何值 → ``off``，并 ``logger.warning`` 一次（模块级标志位，只报一次）
    """
    global _CONTEXT_MODE_WARNED
    # bool 是 int 的子类：先判 bool，否则 True 会被当成数字 1（结果虽同为 on，
    # 但显式分开写，读代码的人不必自己回忆这个语言细节）。
    if isinstance(value, bool):
        return CONTEXT_MODE_ON if value else CONTEXT_MODE_OFF
    if value is None:
        return CONTEXT_MODE_OFF
    if isinstance(value, int):
        if value == 1:
            return CONTEXT_MODE_ON
        if value == 0:
            return CONTEXT_MODE_OFF
    elif isinstance(value, str):
        text = value.strip().lower()
        if text in ("on", "true", "yes", "1"):
            return CONTEXT_MODE_ON
        if text in ("", "off", "false", "no", "0"):
            return CONTEXT_MODE_OFF
        if text == CONTEXT_MODE_SPLIT:
            return CONTEXT_MODE_SPLIT
    if not _CONTEXT_MODE_WARNED:
        _CONTEXT_MODE_WARNED = True
        logger.warning(
            "analysis.fast_market_context 取值无法识别（%r），按 off 处理；"
            "可选值：on / off / split", value)
    return CONTEXT_MODE_OFF


def _context_arm(code) -> bool:
    """按代码稳定分臂：同一代码永远落同一臂，A/B 两臂各约一半。

    用 ``crc32`` 而不是 ``hash()``：后者受 ``PYTHONHASHSEED`` 影响，同一只票
    在不同进程里会换臂，实验组/对照组就串了。
    """
    return zlib.crc32(code.encode("utf-8")) % 2 == 0


def _local_evidence(stock_code: str, instrument_type: Optional[str]) -> str:
    """本系统自己的证据：八因子投票 + 历史结论。附在深度报告末尾。

    深度分析走 TradingAgents-CN，它只接收代码和日期，自己去取数、自己做
    技术分析 —— 我们的因子体系对它是不可见的。最终合成这一步是我们的，
    在这里把证据摆上去，并要求与之冲突时必须逐条说明。
    """
    parts = []
    try:
        parts.append(_price_snapshot(stock_code, instrument_type))
    except Exception as e:
        logger.debug("附加行情快照失败 %s: %s", stock_code, e)
    try:
        parts.append(_market_context())
    except Exception as e:
        logger.debug("附加大盘状态失败 %s: %s", stock_code, e)
    try:
        from backend.engine.qbot_strategies import evaluate_symbol
        t = evaluate_symbol(str(stock_code).split(".")[0].zfill(6),
                            instrument_type or "stock")
        votes = [{"因子": s.get("name"), "投票": s.get("vote"),
                  "依据": str(s.get("reason", ""))[:60]}
                 for s in (t.get("signals") or [])]
        parts.append(
            "\n\n---\n【本系统的量化因子（与上文的技术分析各自独立）】\n"
            f"综合评分 {t.get('score')}（0.5 为中性；>0.6 偏多，<0.4 偏空）\n"
            + json.dumps(votes, ensure_ascii=False, indent=1)
            + "\n要求：结论与这些因子冲突时，必须在 reasoning 里逐条说明为什么"
              "不采信（哪个因子被什么证据推翻）。不要复述与因子相反的技术描述"
              "——「均线多头排列」「MACD金叉」这类话如果因子投票不支持，就是错的。\n")
    except Exception as e:
        logger.debug("附加因子证据失败 %s: %s", stock_code, e)
    try:
        from backend.engine import signal_history
        hist = signal_history.for_prompt(stock_code)
        if hist:
            parts.append(
                "\n---\n【本系统对该标的的历史结论】\n"
                + json.dumps(hist, ensure_ascii=False, indent=1)
                + "\n" + signal_history.PROMPT_RULE.lstrip("4. "))
    except Exception as e:
        logger.debug("附加历史结论失败 %s: %s", stock_code, e)
    return "".join(parts) + _review_calibration()


def _second_opinion(llm2, prompt: str, llm_cfg: dict, action_map: dict,
                    prompt_sections: Optional[dict] = None):
    """第二模型独立再判一次，返回 ``(Action | None, 正文)``。

    「调用 + 解析 + 记账」放在一处，保证每次调用只写**一条** ``token_usage``，
    且失败时把真实原因写进 ``error``。原来空正文会落成
    ``ok=False, error=None, completion_chars=0``，外层 except 不触发 ——
    投票被静默跳过，事后查不到任何失败原因。

    四种情况：
    - invoke 抛异常：记 ``ok=False`` + 异常文本，原样 ``raise``；
    - 空正文（网关 200 + 空 body）：记 ``ok=False`` +「模型返回空正文」，
      再抛 ``ValueError`` 让调用方打 warning；
    - 正文非空但 JSON 解析失败 / action 非法：记 ``ok=False`` +
      「解析失败：无有效交易决策」，再抛 ``ValueError``；
    - 成功：记 ``ok=True``（``error`` 不传）。

    延迟一律从 invoke 之前的 ``_t0`` 算起，即真实调用耗时。
    """
    model = llm_cfg.get("quick_model2") or ""
    prompt_chars = len(prompt)
    _t0 = time.time()
    try:
        content = (llm2.invoke(prompt).content or "").strip()
    except Exception as e:
        _record_llm(model, llm_cfg, "fast_second",
                    (time.time() - _t0) * 1000, prompt_chars, 0, False,
                    str(e)[:200], prompt_sections=prompt_sections)
        raise
    latency_ms = (time.time() - _t0) * 1000
    if not content:
        _record_llm(model, llm_cfg, "fast_second", latency_ms,
                    prompt_chars, 0, False, "模型返回空正文",
                    prompt_sections=prompt_sections)
        raise ValueError("模型返回空正文")
    action = action_map.get(str(_parse_json_obj(content).get("action", "")), None)
    if action is None:
        _record_llm(model, llm_cfg, "fast_second", latency_ms,
                    prompt_chars, len(content), False, "解析失败：无有效交易决策",
                    prompt_sections=prompt_sections)
        raise ValueError("解析失败：无有效交易决策")
    _record_llm(model, llm_cfg, "fast_second", latency_ms,
                prompt_chars, len(content), True,
                prompt_sections=prompt_sections)
    return action, content


SECOND_OPINION_SKIP_HOLD = True   # 「持有」一律免复核：复核改不了它的动作


def _second_opinion_skip_reason(action, confidence: float) -> Optional[str]:
    """该不该跳过第二模型复核 —— 返回原因文本，不该跳过时返回 None。

    ``confidence`` 保留在签名里（调用方和测试都在用），但**不参与判断**：
    跳过与否只看 ``action``。

    第二模型（qwen3.8-max）实测单次 15.4s，占快速分析总耗时的 2/3，而它只
    把置信度动 ±0.05/0.10，改不了结论；紧随其后的 ``enforce_ceiling`` 即使
    把「持有」升成「买入」，也只按评分/覆盖/新闻判断，不看置信度。所以对
    「持有」来说，这次复核不改变任何可执行的东西 —— 一律跳过，不设置信度
    门槛（实测持有大多落在 0.6 附近，按 ≥0.7 跳过等于几乎从不跳过，每天
    白等十几次 15s）。

    买入/卖出是花钱的决定，无论置信度多高都照常复核 —— 台账里 ≥0.8 的只有
    15 条（4%），为这点调用量放过一笔真实下单前的复核不划算。

    生产台账 359 条信号里持有占 298 条，跳过空间几乎全在这个动作上。
    """
    if SECOND_OPINION_SKIP_HOLD and action == Action.HOLD:
        return "结论为持有"
    return None


# 快速分析 prompt 的固定部分。抽成模块常量是为了让 build_fast_prompt 保持纯函数
# （同样的入参必得同样的字符串），也让测试能直接比对前缀。
_FAST_PROMPT_PREAMBLE = (
    "你是A股/ETF量化交易助手。下面是某标的的技术面因子投票与新闻面摘要，"
    "请据此给出简明的操作建议。只能基于输入JSON判断，不得编造财报、内幕或未来涨跌。\n\n"
    "判断原则：\n"
    "1. 技术评分>0.6 且新闻无重大利空 → 可考虑买入；<0.4 或有重大利空 → 考虑卖出；其余持有。\n"
    # 原来这条是「因子分歧大、数据缺失多时…倾向持有」。对照实验证明它是
    # 唯一让结论卡死的因素：510880 评分 0.607，去掉它就从「持有」变「买入」，
    # 去掉别的几条都没变化。
    # 问题在于八个独立指标「有分歧」近乎恒真（RSRS 偏弱同时 EMA/Aroon
    # 偏多是日常，不是异常），于是它等价于「永远倾向持有」。而且是重复
    # 扣分：综合评分本身就是八因子加权，分歧大时评分自然靠近 0.5，
    # 能越过 0.6 恰恰说明净效应已经明确偏多。
    "2. 综合评分已经把因子之间的分歧计入了 —— 越过买入/卖出线就说明净效应"
    "明确，不要再以「某某因子偏弱」「信号有分歧」为由否决它。只有**数据缺失**"
    "（多个因子取不到值）时才降低置信度并倾向持有。\n"
    "3. 这是快速巡检，不做深度基本面推演；理由要简短，但结论该给就给。\n"
)

_FAST_PROMPT_OUTPUT_SPEC = (
    "\n严格返回一个JSON对象，不要输出解释或代码块：\n"
    '{"action":"买入|卖出|持有","target_price":数字或null,'
    '"confidence":0~1,"risk_score":0~1,"reasoning":"120字以内说明依据"}\n\n'
)

# evaluate_symbol 的数据缺口契约：只有显式 False 才算「没数据」。
# 旧返回值没有 evaluable 键（或历史缓存里是 None）一律按可评兼容，否则升级
# 当天存量结果会集体被打上「数据不足」，那是比「把 0.5 当中性」更大的事故。
_DATA_GAP_FALLBACK = "数据不足"


def _fast_data_gap(tech: dict) -> Optional[str]:
    """返回技术面的数据缺口：可评为 None，不可评时返回 data_gap 文本。

    ``evaluate_symbol`` 在 K 线不足时返回 ``evaluable=False`` +
    ``data_gap="bars"``，score 仍给 0.5 只是为了兼容旧调用方；下游若只看到
    0.5，会分不清「真的中性」和「根本没数据」。``data_gap`` 缺失时用
    ``"数据不足"`` 兜底，保证不可评时这个值永远不是 None。
    """
    tech = tech or {}
    if tech.get("evaluable", True) is not False:
        return None
    return tech.get("data_gap") or _DATA_GAP_FALLBACK


def build_fast_prompt(*, code: str, name: str, instrument_type: str,
                      analysis_date: str, price, tech: dict, news: dict,
                      history, calibration: str, prompt_rule: str,
                      market_line: str = "") -> str:
    """组装快速分析的 user prompt —— 纯函数：不读库、不读环境变量、不调模型。

    Args:
        code / name / instrument_type / analysis_date / price: 标的元信息，
            原样进 payload。
        tech: 技术面结果（``score`` / ``summary`` / ``signals`` /
            ``coverage``）。``evaluate_symbol`` 还会带 ``evaluable`` /
            ``data_gap``：K 线不足时 ``evaluable=False``，``score=0.5`` 只是
            占位分。payload 的 ``"数据缺口"`` 会原样写 ``data_gap``（缺失时写
            ``"数据不足"``），让模型分得清「真中性」和「没有数据」；可评时该
            键为 None。旧返回值没有这两个键时按「可评」兼容。
        news: 新闻面结果（``score`` / ``summary`` / ``headlines``）；``score``
            为 None 时换成「未获取」文案，避免模型把缺失当 0 分中性。
        history: 历史结论列表（dict）；只取最近 3 条。
        calibration: 历史战绩文本（``_review_calibration()`` 的结果，可为 ""）。
        prompt_rule: ``signal_history.PROMPT_RULE``（调用方导入后传入，
            避免本模块顶层反向依赖 signal_history）。
        market_line: 当前大盘择时档位（``_market_context()`` 的结果）。默认空串
            —— 此时输出与不带这个参数时逐字节相同；非空时整段插在
            ``calibration`` 之后、``_FAST_PROMPT_OUTPUT_SPEC`` 之前，两侧各补
            一个换行，不碰 payload 键序。

    拼接顺序固定为：固定前言 → prompt_rule → calibration →（可选大盘状态）→
    输出格式 → ``输入JSON：`` + payload（``"数据缺口"`` 紧跟 ``"技术摘要"``）。
    **改动这里会改变线上模型的行为**，所以函数既不排序也不裁剪这段文本；
    字数统计另见 ``fast_prompt_sections``（注入段落在 system 段内）。
    """
    tech = tech or {}
    news = news or {}
    votes = [f"{s.get('name')}={s.get('vote')}（{s.get('reason','')}）"
             for s in (tech.get("signals") or [])]
    headlines = [str(h.get("title", ""))[:60]
                 for h in (news.get("headlines") or [])[:6]]

    # 只带最近 3 条：更早的结论对「今天怎么做」几乎没有信息量，却按条数线性吃 token
    if isinstance(history, (list, tuple)):
        history = list(history)[-3:]

    payload = {
        "代码": code, "名称": name, "类型": instrument_type,
        "日期": analysis_date, "现价": price,
        "技术综合评分": tech.get("score"), "技术摘要": tech.get("summary"),
        # 紧跟技术摘要：模型先看到 0.5，下一眼就知道它是不是「没数据」的占位分。
        "数据缺口": _fast_data_gap(tech),
        "因子投票": votes,
        "新闻情绪分": (news.get("score") if news.get("score") is not None
                       else "未获取（没有新闻数据，不要当成中性偏正面）"),
        "新闻摘要": news.get("summary"),
        "近期标题": headlines,
        "历史结论": history,
    }
    return (
        _FAST_PROMPT_PREAMBLE
        + prompt_rule
        + calibration
        # 空串时不加任何字符（逐字节不变）；非空时两侧各一个换行，避免与
        # 相邻段落粘连。注入内容落在 system 段，段落切分的标记不受影响。
        + (f"\n{market_line}\n" if market_line else "")
        + _FAST_PROMPT_OUTPUT_SPEC
        + f"输入JSON：\n{json.dumps(payload, ensure_ascii=False)}"
    )


# 段落起点：payload 里的顶层键按顺序出现，切出来的就是各段正文。
# 「技术综合评分」之前算 system 段（指令 + 输出格式 + 输入JSON 的头部元信息），
# 快速分析没有单独的资金流/持仓段。顺序必须与 build_fast_prompt 的 payload 一致。
_FAST_PROMPT_SECTION_MARKERS = (
    ("tech", '"技术综合评分": '),
    ("news", '"新闻情绪分": '),
    ("history", '"历史结论": '),
)


def fast_prompt_sections(prompt: str) -> dict:
    """把 ``build_fast_prompt`` 的输出按段落拆成字符数，供用量台账看「哪段最贵」。

    返回固定 6 个键（``system/tech/news/fund/position/history``）。各段之和
    恒等于 ``len(prompt)``：system 段吃掉开头到「技术综合评分」之前的所有内容，
    最后一段（history）吃到结尾，段间没有未归属的字符。

    快速分析不单独取资金流和持仓（资金流并进了八因子投票，持仓不参与），
    所以这两段恒为 0；保留键位是为了和深度分析的段落口径对齐。
    """
    from backend.engine.llm_usage import PROMPT_SECTION_KEYS
    spans = []
    cursor = 0
    for key, marker in _FAST_PROMPT_SECTION_MARKERS:
        idx = prompt.find(marker, cursor)
        if idx < 0:      # 防御：prompt 不是本模块拼的（比如被截断）
            continue
        spans.append((key, idx))
        cursor = idx

    sections = {key: 0 for key in PROMPT_SECTION_KEYS}
    if not prompt:
        return sections
    if not spans:
        # 完全认不出标记：整份都算「指令/元信息」，宁可粗也不丢字数
        sections["system"] = len(prompt)
        return sections
    # system 段 = 第一个 marker 之前的全部内容；之后每段从自己的 marker 到下一个
    sections["system"] = spans[0][1]
    for i, (key, start) in enumerate(spans):
        end = spans[i + 1][1] if i + 1 < len(spans) else len(prompt)
        sections[key] = max(0, end - start)
    return sections


# ── 快速分析的 analysis_date：只进 prompt，不参与取数 ─────────────────
# ``analyze_stock_fast`` 的五处取数（技术面 / 新闻 / 行情 / 历史结论 / 大盘档位）
# 拿到的都是「调用时刻」的当前值，日期只拼进 prompt 的「日期」字段。于是给一个
# 过去的日期调用，得到的是「今天的数据 + 过去的日期标签」—— 看起来像历史重放，
# 实际上是错的。这里只在第一次遇到非今日日期时警告一次：本函数每只标的都会调，
# 逐次 warning 会刷满日志（同 ``_CONTEXT_MODE_WARNED`` 的写法）。
_FAST_DATE_WARNED = False


def _warn_fast_date_not_today(analysis_date: str, code: str) -> None:
    """``analyze_stock_fast`` 收到非今日日期时警告一次（模块级标志位，每进程一次）。

    只解释语义、不改行为：返回 None，调用方照常分析。今日日期或未传日期
    （已默认成今日）不该走到这里 —— 判断在调用点做，避免正常的日常巡检多出日志。
    """
    global _FAST_DATE_WARNED
    if _FAST_DATE_WARNED:
        return
    _FAST_DATE_WARNED = True
    logger.warning(
        "[快速分析] %s 收到非今日日期 %s，但取数不按日期截断：技术面/新闻/行情/"
        "历史结论/大盘档位都是当前值，日期只写进 prompt 文本 —— 因此本函数不支持"
        "历史重放（要给过去的日期做 point-in-time 分析请用 analyze_stock）",
        code, analysis_date)


def analyze_stock_fast(stock_code: str, analysis_date: Optional[str] = None,
                       instrument_type: Optional[str] = None) -> Signal:
    """快速分析：跳过多智能体辩论，用已有的技术/新闻/资金流信号做一次 LLM 合成。

    适合日常持仓巡检（判断有无异常），单只约 10~30 秒；
    真金白银加仓前仍建议用 analyze_stock 跑完整深度分析。

    日期语义（与 ``analyze_stock`` **不对称**，且刻意不统一）：
    ``analysis_date`` 在本路径**不参与取数**，只作为「日期」标签写进
    ``build_fast_prompt`` 的文本。技术面 ``evaluate_symbol``（未传
    ``as_of_date``）、新闻 ``score_news_sentiment``、行情 ``get_batch_quotes``、
    历史结论 ``signal_history.for_prompt``、大盘档位 ``_market_context`` 拿到的
    全是调用时刻的当前值。所以传一个过去的日期 = 「今天的数据 + 过去的日期
    标签」，**本函数不支持历史重放**；首次遇到非今日日期会打一条 WARNING
    （每进程一次），正常的日常巡检（不传 / 传今日）不产生任何新日志。

    为什么不改：把五处取数都改成按日期重放，等于在快速路径上重建一套数据层
    —— ``evaluate_symbol`` 有 ``as_of_date``，但新闻/行情/历史结论没有等价的
    截断口径，信号历史也不保存「当时可见什么」的快照。要按日期取数（回测 /
    历史重放）请用 ``analyze_stock``，那条路径是真正的 point-in-time。
    """
    today = date.today().isoformat()   # 只取一次：跨零点时两次取值可能不同日
    if analysis_date is None:
        analysis_date = today
    code = str(stock_code).split(".")[0].zfill(6)

    # 非今日日期只警告（每进程一次）、不改行为：见 _warn_fast_date_not_today。
    if analysis_date != today:
        _warn_fast_date_not_today(analysis_date, code)

    # 类型判定这个函数里要用好几处（LLM 失败返回、正常返回都带 instrument_type）。
    # 原来只在「instrument_type 为空」分支里 import，于是调用方带了类型时
    # 照样把它标成函数局部名却从未赋值 —— 快速分析一失败就 UnboundLocalError，
    # 报错路径本身再报错。提到最前面导入。
    try:
        from backend.engine.screener import _code_to_type
    except Exception:  # pragma: no cover - screener 是底层依赖，理应可用
        def _code_to_type(_code: str) -> str:  # type: ignore[misc]
            return "stock"

    if instrument_type is None:
        instrument_type = _code_to_type(code)

    # ── 1. 技术面（8 因子投票，含资金流）──────────────────
    tech = {"score": 0.5, "summary": "", "signals": []}
    try:
        from backend.engine.qbot_strategies import evaluate_symbol
        tech = evaluate_symbol(code, instrument_type)
    except Exception as e:
        logger.warning(f"[快速分析] {code} 技术面失败: {e}")

    # ── 2. 新闻面（ETF 自动走行业新闻）────────────────────
    news = {"score": 0.5, "summary": "", "headlines": []}
    try:
        from backend.engine.news_sentiment import score_news_sentiment
        news = score_news_sentiment(code, instrument_type)
    except Exception as e:
        logger.warning(f"[快速分析] {code} 新闻面失败: {e}")

    # ── 3. 行情 ────────────────────────────────────────────
    price = None
    name = ""
    try:
        from backend.feed import get_batch_quotes
        q = (get_batch_quotes([code]) or {}).get(code) or {}
        price = q.get("price")
        name = q.get("name") or ""
    except Exception:
        pass

    # ── 4. 自己前几次的结论 ────────────────────────────────
    # 不带这个的话每次都是独立作答：实测 112 对相邻信号有 13 次买卖反转，
    # 6 次在 3 小时内，最短 16 分钟从「买入0.7」翻成「卖出0.85」。
    history = []
    try:
        from backend.engine import signal_history
        history = signal_history.for_prompt(code)
    except Exception as e:
        logger.debug("[快速分析] %s 取历史结论失败: %s", code, e)

    from backend.engine.signal_history import PROMPT_RULE
    # ``analysis.fast_market_context`` 是三态开关（见 ``_context_mode``）：
    #   off   —— 默认值。连 ``_market_context()`` 都不调用（不读库、不产生
    #            副作用），prompt 逐字节不变；
    #   on    —— 每只标的都带上「当前档位」；
    #   split —— 按代码稳定分臂（``_context_arm``）：A 臂带档位、B 臂不带，
    #            两臂各约一半，用于把「模型知道了才谨慎」和「行情本来就变了」
    #            分开。同一代码恒定落同一臂。
    # 原来只有布尔开关：15 只候选里只有 1 只走深度分析，其余 14 只原本完全
    # 看不到「今天处于防御档、本档暂停新开仓」，只能被风控事后拦掉。
    mode = _context_mode(get_config().get("analysis", {}).get("fast_market_context"))
    use_context = mode == CONTEXT_MODE_ON or (
        mode == CONTEXT_MODE_SPLIT and _context_arm(code))
    market_line = ""
    if use_context:
        try:
            market_line = _market_context() or ""
        except Exception as e:  # 拿不到档位绝不该拖垮分析（有专门用例覆盖）
            logger.debug("[快速分析] %s 取大盘状态失败: %s", code, e)
            market_line = ""
    # 三态落库标签：True=这次真把档位给了模型，False=明确没给（含取了但为空）。
    market_context = bool(market_line) if use_context else False
    prompt = build_fast_prompt(
        code=code, name=name, instrument_type=instrument_type,
        analysis_date=analysis_date, price=price, tech=tech, news=news,
        history=history, calibration=_review_calibration(),
        prompt_rule=PROMPT_RULE, market_line=market_line,
    )
    prompt_sections = fast_prompt_sections(prompt)

    llm_cfg = get_llm_config()
    _set_env(llm_cfg)
    decision, used_model, llm_err = _invoke_quick_llm(prompt, llm_cfg, prompt_sections)
    if decision is None:
        logger.error(f"[快速分析] {code} LLM 失败: {llm_err}")
        return Signal(stock_code=code, instrument_type=_code_to_type(code),
                      action=Action.HOLD, confidence=0.0,
                      risk_score=1.0, reasoning=f"分析异常: 快速分析失败: {llm_err}",
                      # 模型没给出结论，也没有规则改写过它：留空。
                      decision_source=None,
                      # 同上：占位不是模型判断，原判与原始置信度都不伪造。
                      raw_action=None, raw_confidence=None,
                      # 没分析成功，不知道模型有没有看到档位：留 None（未知）。
                      market_context=None)

    action_map = {"买入": Action.BUY, "卖出": Action.SELL, "持有": Action.HOLD}
    raw_action = str(decision.get("action", "持有"))
    action = action_map.get(raw_action, Action.HOLD)
    reasoning = decision.get("reasoning") or (
        f"快速巡检：技术评分 {tech.get('score')}，{tech.get('summary','')}；{news.get('summary','')}")
    # 反转只标注不拦截 —— 真反转必须允许（大盘转向、止损击穿都该立刻改口），
    # 但要让人看见「这是 16 小时内的第 2 次改口」。
    confidence = _clamp01(decision.get("confidence"), 0.5)
    # 模型原判与原始置信度的旁路记录：在下面的双模型投票 / floor / ceiling /
    # 置信度保底之前取值。投票只改置信度、规则会改动作，改完就只剩 reasoning
    # 的散文能看出模型原本怎么判。这两个变量不参与后续计算。
    raw_action_value = raw_action
    raw_confidence_value = confidence
    # 结论来源：默认模型原样输出。下面 floor / ceiling 分支谁最后改动了动作
    # 就覆盖成谁 —— 第二模型投票只改置信度，不算改结论。
    decision_source = "model"

    # 双模型投票：quick_model2 配了就独立再判一次，一致加置信、分歧降置信
    # （若上面就是靠 quick_model2 兜底才出结果的，跳过投票 —— 否则等于自己
    #   和自己一致，白送 +0.05）
    if (llm_cfg.get("quick_model2") and llm_cfg["quick_model2"] != llm_cfg["quick_model"]
            and used_model != llm_cfg["quick_model2"]):
        skip_reason = _second_opinion_skip_reason(action, confidence)
        if skip_reason:
            # 省掉一次 15.4s 的调用，但仍记一条用量：统计里要能区分「本该
            # 复核、因为结论是持有而跳过」与「压根没配第二模型」。
            _record_llm(llm_cfg["quick_model2"], llm_cfg, "fast_second_skipped",
                        0.0, len(prompt), 0, True,
                        prompt_sections=prompt_sections)
            reasoning += f"（{skip_reason}，第二模型复核不影响动作，已跳过）"
            logger.info("[快速分析] %s %s，跳过第二模型 %s 复核",
                        code, skip_reason, llm_cfg["quick_model2"])
        else:
            try:
                from langchain_openai import ChatOpenAI
                llm2 = ChatOpenAI(model=llm_cfg["quick_model2"],
                                  base_url=llm_cfg["base_url"],
                                  api_key=llm_cfg["api_key"],
                                  temperature=0.2, max_tokens=800,
                                  # 二次意见只是复核：给它独立短超时，别用主模型
                                  # 的 60s —— 一次卡住就把快速分析拖成两倍时长。
                                  timeout=llm_cfg.get("second_timeout_s"),
                                  max_retries=0,
                                  default_headers=llm_cfg.get("extra_headers"))
                a2, _ = _second_opinion(llm2, prompt, llm_cfg, action_map,
                                        prompt_sections)
                if a2 == action:
                    confidence = min(confidence + 0.05, 1.0)
                    reasoning += f"（第二模型 {llm_cfg['quick_model2']} 结论一致，+0.05）"
                else:
                    confidence = max(confidence - 0.10, 0.05)
                    reasoning += (f"（第二模型 {llm_cfg['quick_model2']} "
                                  f"判「{a2.value}」，分歧 -0.10）")
            except Exception as e:
                logger.warning("[快速分析] %s 第二模型失败（不影响结果）: %s",
                               code, str(e)[:120])

    # 结论与本地数据对账：reasoning 里的技术断言和因子投票冲突就标注
    try:
        from backend.engine import claim_check
        conflicts = claim_check.check_claims(reasoning, tech.get("signals") or [])
        if conflicts:
            reasoning += claim_check.note_for_reasoning(conflicts)
            logger.warning("[快速分析] %s 结论与本地数据冲突：%s", code, conflicts[:3])
    except Exception as e:
        logger.debug("[快速分析] %s 对账失败: %s", code, e)
    try:
        from backend.engine import signal_history
        note = signal_history.reversal_note(code, raw_action)
        if note:
            reasoning += note
            logger.info("[快速分析] %s 结论反转：%s", code, note)
        # 这条路径的 prompt 里写着「评分>0.6 才考虑买入」，但模型未必照做，
        # 所以事后再卡一次 —— 深度分析那边实测就是说一套做一套。
        final, downgrade = signal_history.enforce_floor(
            raw_action, tech.get("score"), coverage=tech.get("coverage"))
        if downgrade:
            action = action_map.get(final, Action.HOLD)
            reasoning = downgrade + reasoning
            confidence = min(confidence, 0.5)
            decision_source = "rule_floor"
            logger.warning("[快速分析] %s %s", code, downgrade)
    except Exception as e:
        logger.debug("[快速分析] %s 因子对照失败: %s", code, e)

    try:
        from backend.engine import signal_history
        # 与 enforce_floor 对称：评分过线、新闻无重大利空时，「持有」升「买入」。
        # 注意传 action.value（字符串）—— str(action) 是 "Action.HOLD"，永不会匹配。
        final_up, upgrade = signal_history.enforce_ceiling(
            action.value, tech.get("score"),
            news_score=news.get("score"), headlines=news.get("headlines"),
            coverage=tech.get("coverage"))
        if upgrade:
            action = action_map.get(final_up, Action.HOLD)
            reasoning = upgrade + reasoning
            decision_source = "rule_upgrade"
            bumped = signal_history.upgrade_confidence(
                confidence,
                get_config().get("risk", {}).get("min_confidence", 0.65))
            if bumped > confidence:
                reasoning += (f"（置信度由 {confidence:.2f} 抬至 {bumped:.2f} "
                              f"以满足风控门槛）")
                confidence = bumped
            logger.warning("[快速分析] %s %s", code, upgrade)
        else:
            cov_note = signal_history.ceiling_coverage_note(
                tech.get("score"), tech.get("coverage"))
            if cov_note:
                reasoning = cov_note + reasoning
                logger.warning("[快速分析] %s 因子覆盖不足，未升级为买入", code)
    except Exception as e:
        logger.debug("[快速分析] %s 升级判定失败: %s", code, e)

    try:
        from backend.engine import signal_history
        # 评分过线的「买入」置信度保底（对称于升级规则）：复盘校准会让
        # 模型诚实压低置信度，不能因此被风控拦下
        confidence, guard_note = signal_history.buy_confidence_guard(
            action.value, tech.get("score"), confidence,
            get_config().get("risk", {}).get("min_confidence", 0.65))
        if guard_note:
            reasoning += guard_note
            logger.warning("[快速分析] %s %s", code, guard_note.strip("（）"))
    except Exception as e:
        logger.debug("[快速分析] %s 买入保底判定失败: %s", code, e)

    # 数据缺口提示只在这里拼一次：上面的对账 / 降级 / 升级分支都会往 reasoning
    # 前后插说明，在那些分支里加前缀会重复或顺序错乱。evaluable 缺键（旧返回
    # 值）按可评处理，不加前缀。
    final_reasoning = with_kind_prefix(reasoning, FAST_REASONING_PREFIX)
    data_gap = _fast_data_gap(tech)
    if data_gap:
        final_reasoning = (f"数据不足（K线缺口 data_gap={data_gap}），"
                           f"结论仅供参考：{final_reasoning}")
        logger.warning("[快速分析] %s 技术面数据不足（data_gap=%s），结论仅供参考",
                       code, data_gap)

    signal = Signal(
        stock_code=code, instrument_type=_code_to_type(code), action=action,
        target_price=_safe_float(decision.get("target_price")),
        confidence=confidence,
        risk_score=_clamp01(decision.get("risk_score"), 0.5),
        reasoning=final_reasoning,
        decision_source=decision_source,
        # 旁路：规则改写之前的模型原判（见上面 raw_action_value 的注释）。
        raw_action=raw_action_value,
        raw_confidence=raw_confidence_value,
        # 这次到底有没有把档位摆到模型面前：命中（on，或 split 落在带档位那臂）
        # 且真拿到了文本才是 True；关闭/未命中/取到空串都是 False。
        market_context=market_context,
    )
    logger.info(f"快速分析完成 {code}: {action} 置信度={signal.confidence:.2f}")
    return signal


# 快速分析的单次 LLM 调用会间歇性返回空正文 / 非 JSON。上游网关抖动时若一次
# 就判死，一只标的当天就没有结论 —— 实测 2026-10-12~10-16 五粮液(000858)
# 连续 4 个交易日的邮件因此变成「分析异常：报告不完整」，而同期手动重跑同一
# prompt 一次就正常。一次抖动不该等于「这只标的今天没有可判断的结论」。
QUICK_LLM_RETRY = 2          # 主模型尝试次数（含首次）


def _invoke_quick_llm(prompt: str, llm_cfg: dict,
                      prompt_sections: Optional[dict] = None):
    """调快速分析用的 LLM，返回 (决策 dict | None, 实际使用的模型, 错误文本)。

    重试策略：主模型 2 次 → 配了第二模型再退一次。全部失败才交出 None，
    由调用方写成「分析异常」。

    ``prompt_sections`` 只用于记账（段落体积），不影响发给模型的内容；
    重试时每次尝试都记同样一份分段，便于对比「同一个 prompt 试了几次」。
    """
    models = [llm_cfg["quick_model"]]
    second = llm_cfg.get("quick_model2")
    if second and second != llm_cfg["quick_model"]:
        models.append(second)
    attempts = [models[0]] * QUICK_LLM_RETRY + models[1:]

    last_err = ""
    idx = 0
    while idx < len(attempts):
        model = attempts[idx]
        t0 = time.time()
        content = ""
        try:
            from langchain_openai import ChatOpenAI
            llm = ChatOpenAI(model=model, base_url=llm_cfg["base_url"],
                             api_key=llm_cfg["api_key"], temperature=0.2,
                             max_tokens=800,
                             # 显式超时 + 关掉 SDK 自己的重试：它一重试就是又一个
                             # 完整超时周期，盘前任务会被单只标的拖死。
                             timeout=llm_cfg.get("timeout_s"), max_retries=0,
                             default_headers=llm_cfg.get("extra_headers"))
            content = (llm.invoke(prompt).content or "").strip()
            if not content:
                raise ValueError("模型返回空正文")
            decision = _parse_json_obj(content)
            if decision.get("action") not in ("买入", "卖出", "持有"):
                raise ValueError("模型未返回有效交易决策")
        except Exception as e:
            # 记账必须在「结果确定」之后：原来先无条件记一条 ok=True，空正文 /
            # 非法 action 再被 except 补记一条 ok=False，一次失败写两行用量。
            last_err = str(e)[:200]
            _record_llm(model, llm_cfg, "fast_quick", (time.time() - t0) * 1000,
                        len(prompt), len(content), False, last_err,
                        prompt_sections=prompt_sections)
            logger.warning("[快速分析] LLM 第 %d/%d 次尝试失败（模型 %s）: %s",
                           idx + 1, len(attempts), model, str(e)[:120])
            if _is_timeout_error(e):
                # 超时说明这个模型当前就是慢/不可达，同一模型再试一次只是多等
                # 一个超时周期 —— 直接跳到下一个不同的模型（通常是 fallback）。
                nxt = idx + 1
                while nxt < len(attempts) and attempts[nxt] == model:
                    nxt += 1
                idx = nxt
                continue
            if idx < len(attempts) - 1:
                time.sleep(1.0)
            idx += 1
            continue
        _record_llm(model, llm_cfg, "fast_quick", (time.time() - t0) * 1000,
                    len(prompt), len(content), True,
                    prompt_sections=prompt_sections)
        if idx:
            logger.warning("[快速分析] LLM 第 %d/%d 次尝试成功（模型 %s）",
                           idx + 1, len(attempts), model)
        return decision, model, ""
    return None, "", last_err or "未知错误"


def _is_timeout_error(err: Exception) -> bool:
    """判断是不是「等太久」类错误（超时/连接被掐），这类错误重试同一模型没意义。"""
    name = type(err).__name__.lower()
    text = str(err)[:200].lower()
    return ("timeout" in name or "timeout" in text or "timed out" in text
            or "read timed out" in text or "connection reset" in text)


def _parse_json_obj(text: str) -> dict:
    """从 LLM 输出里抽第一个 JSON 对象（容忍 ```json 包裹与前后废话）。"""
    import re
    if not text:
        return {}
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    try:
        return json.loads(text)
    except Exception:
        pass
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:
            pass
    return {}


def _safe_float(v):
    try:
        f = float(v)
        return f if f > 0 else None
    except Exception:
        return None


def _clamp01(v, default: float) -> float:
    try:
        f = float(v)
        return min(max(f, 0.0), 1.0)
    except Exception:
        return default


def _set_env(llm_cfg: dict):
    provider = llm_cfg["provider"]
    key = llm_cfg["api_key"]
    url = llm_cfg["base_url"] or ""

    env_map = {
        "deepseek":    ("DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL"),
        "qwen":        ("DASHSCOPE_API_KEY", None),
        "kimi":        ("CUSTOM_OPENAI_API_KEY", "CUSTOM_OPENAI_BASE_URL"),
        "minimax":     ("CUSTOM_OPENAI_API_KEY", "CUSTOM_OPENAI_BASE_URL"),
        "opencode":    ("CUSTOM_OPENAI_API_KEY", "CUSTOM_OPENAI_BASE_URL"),
        "siliconflow": ("SILICONFLOW_API_KEY", None),
        "openrouter":  ("OPENROUTER_API_KEY", None),
        "openai":      ("OPENAI_API_KEY", None),
        "anthropic":   ("ANTHROPIC_API_KEY", None),
    }
    key_env, url_env = env_map.get(provider, ("OPENAI_API_KEY", None))
    if provider in _OPENAI_COMPAT:
        key_env, url_env = "CUSTOM_OPENAI_API_KEY", "CUSTOM_OPENAI_BASE_URL"
    os.environ[key_env] = key
    if url_env and url:
        os.environ[url_env] = url
    # opencode Console Go 要求 x-opencode-session 头；TradingAgents 的
    # OpenAIClient 不透传 default_headers，靠补丁读取进程 env 注入
    # （scripts/patch_ta_opencode_session.sh）。与后端共享同一 session，
    # 同一分析进程内路由亲和。
    if provider == "opencode":
        from backend.config import get_opencode_session
        os.environ["OPENCODE_SESSION_ID"] = get_opencode_session()
