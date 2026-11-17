"""深度分析（``deep_signal``）成本报表：烧了多少 token、折算多少钱、记账有没有错。

背景
----
一次深度分析实测约 **111,000 token / 350s**，但 ``token_usage`` 里
``scene="deep_signal"`` 的 ``model`` 字段被写成了快速模型
（``deepseek-v4.1-flash``）—— ``backend/engine/analyst.py:627`` 的
``_record_llm(llm_cfg["quick_model"], llm_cfg, "deep_signal", ...)`` 传的是
``quick_model``，而真正被调用的是 ``deepseek-reasoner``。后果：

1. 按快速模型单价折算，深度分析的成本被系统性低估；
2. 报表里看不出「这条记录是 reasoner 的钱，却挂着 flash 的名字」；
3. token 若来自字符估算（``token_source="estimate"``），金额连量级都只能
   当参考，不能当账单。

本脚本把这三件事一次说清：按天 / 按模型 / 按 scene 汇总 token 与金额，
对延迟取 p50 / p90，并把「记账口径问题」作为告警单列。

设计约束
--------
- **只读**：只 ``find``，不写任何集合。
- **纯函数 + 薄 CLI**：``summarize_docs`` / ``estimate_cost`` /
  ``model_warnings`` / ``render`` 都不碰 Mongo，可单测；``backend.db.get_db``
  只在 ``main()`` 里惰性导入，``--help`` 和纯函数调用不会触发建连。
- **不抛栈**：参数错、连不上 Mongo、读库失败都打一行 ``[fatal] ...`` 并返回
  退出码 2。
- **单价口径只有一份实现**：元 / 百万 token 的单价与「token → 金额」都来自
  :mod:`backend.engine.deep_budget`（``price_in_per_mtok`` /
  ``price_out_per_mtok`` / ``estimate_cost``）。脚本自己**不存**单价常量、
  也**不算**成本 —— 同一件事两个口径迟早会让日报和成本报表报出两个价钱。
  ``--price-in`` / ``--price-out`` 仍可覆盖，环境变量
  ``QT_PRICE_IN_PER_MTOK`` / ``QT_PRICE_OUT_PER_MTOK`` 也照旧生效，优先级为
  **命令行 > 环境变量 > 默认值**（后两者由 ``deep_budget`` 决定）。
  ``deep_budget`` 是**惰性**探测的（``_budget_module``），模块缺席 / 装不上时
  回落内置兜底（同价、同公式、同舍入），报表照出，绝不因此让 CLI 崩。

用法::

    python -X utf8 -m backend.scripts.deep_cost_report
    python -X utf8 -m backend.scripts.deep_cost_report --scene all --days 1
    python -X utf8 -m backend.scripts.deep_cost_report --scene news_assess,email_digest
    python -X utf8 -m backend.scripts.deep_cost_report --days 30 --json cost.json
    python -X utf8 -m backend.scripts.deep_cost_report --price-in 2 --price-out 8 \
        --quick-model deepseek-v4.1-flash

场景口径
--------
``--scene`` 默认仍是 ``deep_signal``（不改默认值，既有断言与外部脚本的逐字节
输出都不受影响）。要看「今天所有 LLM 调用一共花了多少」，用 ``--scene all``
（等价于传空串）—— 此时额外打印一张**按 scene** 的对齐小表，给出每个 scene 的
调用数 / token / 占比 / 金额 / 占比 / p50，并单独标注 ``token_source=estimate``
的条数与 token 占比。也可以 ``--scene news_assess,email_digest`` 逗号多选，
查询走 ``$in``，汇总里只有这几家。

未收录的 scene 名**不报错**：照常按该名字过滤，stderr 一行 ``[warn]`` 提示，
过滤后自然是 0 条，退出码仍是 0（「未知名字」和「没跑过」都该是正常结论）。

退出码：``0`` 正常（空窗口也是正常结论）；``2`` 参数错 / 文件路径不可用 /
Mongo 连不上 / 读库失败。

关于 ``--days``：CLI 侧越界（<1 或 >365）按「参数错」退出 2，这是 specs 的
要求；库内 ``load_docs`` 仍用 ``_clamp_days`` 夹取，避免被脚本调用时越界。
"""
from __future__ import annotations

import argparse
import importlib
import json
import logging
import math
import os
import sys
import unicodedata
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

COLL = "token_usage"
DEEP_SCENE = "deep_signal"
UNKNOWN_GROUP = "(unknown)"       # 缺失 model / scene 的展示名（与 llm_usage 一致）

DEFAULT_DAYS = 7
MIN_DAYS = 1
MAX_DAYS = 365
DEFAULT_SCENE = DEEP_SCENE
ALL_SCENES = "all"                # --scene all：不过滤，聚合库里的全部 scene
# 已知 scene **只用于打「未收录」提示**，不做校验：新 scene 上线不该让报表
# 退出 2，更不该崩。过滤后 0 条也是正常结论（退出码 0）。
KNOWN_SCENES = ("deep_signal", "news_assess", "candidate_review",
                "email_digest", "ab_fast_quick")
DEFAULT_QUICK_MODEL = "deepseek-v4.1-flash"

# ── 单价 / 计价：唯一来源是 backend.engine.deep_budget ──────────────────────
# 本脚本**不再**自带单价常量与成本公式：同一个「(prompt, completion) → 元」
# 如果写两遍，改一处就会让 ``backend.engine.deep_budget`` 的日报和这里的成本
# 报表报出两个价钱。单价、默认价、金额一律问 ``deep_budget``。
#
# 下面三项是**兜底**：只在 ``deep_budget`` 缺席（模块被摘掉 / 依赖装不上 /
# 引擎包被裁剪）时生效，与 ``deep_budget`` 的默认值、环境变量名逐字一致，
# 保证最坏情况下两套口径仍然算出同一个数，且 CLI 不会因为缺模块而崩。
_FALLBACK_PRICE = {"in": 2.0, "out": 8.0}          # 元 / 百万 token
_FALLBACK_ENV = {"in": "QT_PRICE_IN_PER_MTOK",
                 "out": "QT_PRICE_OUT_PER_MTOK"}
_PRICE_ENV_KEYS = (_FALLBACK_ENV["in"], _FALLBACK_ENV["out"])

# 计价实现所在的模块路径（惰性 import 用，不在 import 期加载）。
_BUDGET_MODULE = "backend.engine.deep_budget"
_MTOK = 1_000_000.0

# 告警阈值：estimate 占比 >= 50% 且样本 >= 3 才提示「按字符估算」。
ESTIMATE_SHARE_ALERT = 0.5
ESTIMATE_MIN_SAMPLE = 3

# created_at 是 UTC，报表按「北京时间自然日」分桶：UTC+8 固定偏移
# （中国无夏令时，用固定偏移即可，不依赖系统 tzdata）。
SHANGHAI = timezone(timedelta(hours=8))

# 只取报表要用的字段，别把整条文档（含 agent_timing / prompt_sections）拉回来。
_PROJECTION = {
    "model": 1,
    "scene": 1,
    "prompt_tokens": 1,
    "completion_tokens": 1,
    "total_tokens": 1,
    "latency_ms": 1,
    "ok": 1,
    "error": 1,
    "created_at": 1,
    "token_source": 1,
    "_id": 0,
}


# ── 纯函数：字段归一化 ──────────────────────────────────────────────────────

def _as_int(value) -> int:
    """尽力转 int；坏值（None / 字符串 / dict / bool）按 0。

    布尔值单独处理：``True`` 当 token 数会把统计悄悄带偏。
    """
    if isinstance(value, bool) or value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _as_tokens(value) -> int:
    """token 数：非负 int，负数 / 坏值归 0。"""
    return max(0, _as_int(value))


def _num(value, default=None):
    """把延迟 / 单价转成有限 float；坏值、NaN、inf、bool 返回 ``default``。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _text(value) -> str:
    """尽力转字符串；``None`` 返回空串。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, datetime):
        return value.isoformat(timespec="milliseconds")
    return str(value)


def _parse_ts(value) -> datetime | None:
    """把 ``created_at`` 解析成带时区的 UTC datetime；坏值返回 ``None``。

    支持 ISO 字符串（``Z`` / ``+00:00`` / 无时区 / 空格分隔）和 BSON
    ``datetime``；缺时区一律按 UTC。解析失败返回 ``None``，由调用方决定跳过。
    """
    if isinstance(value, datetime):
        ts = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text[-1] in ("Z", "z"):
            text = text[:-1] + "+00:00"
        try:
            ts = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


def _day_key(value) -> str | None:
    """``created_at`` → 北京时间自然日 ``YYYY-MM-DD``；解析失败返回 ``None``。"""
    ts = _parse_ts(value)
    return ts.astimezone(SHANGHAI).date().isoformat() if ts else None


def _percentile(values, quantile: float) -> float | None:
    """线性插值分位（inclusive，位置 = (n-1)×q）；空样本返回 ``None``。

    与 numpy.percentile / Excel PERCENTILE.INC 同口径，也和
    ``backend/scripts/llm_usage_report.py`` 的实现一致，保证两个报表的
    p50/p90 不会互相矛盾。n=1 时直接返回该值。
    """
    data = sorted(value for value in values if value is not None)
    if not data:
        return None
    if len(data) == 1:
        return float(data[0])
    position = (len(data) - 1) * quantile
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return float(data[low])
    return data[low] + (data[high] - data[low]) * (position - low)


def _round1(value) -> float | None:
    """保留 1 位小数；``None`` 原样返回，便于展示层打 ``—``。"""
    return None if value is None else round(float(value), 1)


def _clamp_days(days) -> int:
    """把天数夹到 1–365；非法值退回默认 7 天（库内调用的兜底）。"""
    try:
        value = int(days)
    except (TypeError, ValueError):
        return DEFAULT_DAYS
    return max(MIN_DAYS, min(MAX_DAYS, value))


def _scene_of(doc: dict) -> str:
    name = _text(doc.get("scene"))
    return name if name else UNKNOWN_GROUP


def _model_of(doc: dict) -> str:
    name = _text(doc.get("model"))
    return name if name else UNKNOWN_GROUP


def _parse_scene_arg(value) -> list[str] | None:
    """把 ``--scene`` 的取值归一化成 scene 名列表；``None`` 表示「不过滤」。

    - ``None`` / 空串 / ``"all"``（大小写不敏感）→ ``None``，即全部 scene；
    - ``"a,b"`` → ``["a", "b"]``：按逗号切开、去空白、去空项、去重，
      并保持书写顺序（顺序只影响 ``$in`` 的排列，不影响汇总）；
    - 也接受 ``["a", "b"]`` 这类可迭代对象，方便库内调用；
    - 任一元素是 ``all`` 时整体按「不过滤」处理 —— ``all`` 和具体名字混写
      没有有意义的交集，按全部处理更符合直觉。

    只做归一化，不校验名字是否存在：报表不认识新 scene 是正常的。
    """
    if value is None:
        return None
    if isinstance(value, str):
        parts: list = value.split(",")
    else:
        try:
            parts = list(value)
        except TypeError:                 # 单个非字符串（int 之类）
            parts = [value]
    names: list[str] = []
    seen: set[str] = set()
    for part in parts:
        name = _text(part).strip()
        if not name:
            continue
        if name.lower() == ALL_SCENES:
            return None
        if name not in seen:
            seen.add(name)
            names.append(name)
    return names or None


def _scene_clause(scene) -> str | dict | None:
    """``find()`` 里的 scene 条件值；``None`` 表示不加条件。

    单个 scene 走**等值**（保持改动前 ``{"scene": "deep_signal"}`` 的查询形状，
    既有断言不用改），多选才走 ``{"$in": [...]}``。
    """
    names = _parse_scene_arg(scene)
    if not names:
        return None
    return names[0] if len(names) == 1 else {"$in": names}


def _doc_tokens(doc: dict) -> tuple[int, int]:
    """一条文档的 ``(prompt_tokens, completion_tokens)``。

    正常记录两段都有；只有 ``total_tokens`` 的旧文档退化为
    ``(total_tokens, 0)`` —— 全部按输入侧计价，属于**保守下界**，不会把金额
    算高。两段字段都在但值为 0 时，不再拿 ``total_tokens`` 覆盖（那会把
    「真实 0 输出」误读成有输出）。
    """
    if "prompt_tokens" in doc or "completion_tokens" in doc:
        return _as_tokens(doc.get("prompt_tokens")), _as_tokens(doc.get("completion_tokens"))
    return _as_tokens(doc.get("total_tokens")), 0


# ── 纯函数：单价 / 金额（唯一实现是 backend.engine.deep_budget）────────────

def _budget_module():
    """惰性拿到 :mod:`backend.engine.deep_budget`；不可用时返回 ``None``。

    每次调用现探一次（``importlib.import_module`` 命中 ``sys.modules``，代价
    可忽略），**不在 import 期缓存**：

    - import 期不碰 ``backend.engine`` 包 —— ``--help``、纯函数单测、参数错
      都不该把引擎拖进来，更不该因为引擎装不上而导入失败；
    - ``sys.modules`` 里被摘掉（部署裁剪 / 测试注入）时，下一条报表立刻走
      兜底，不需要重启进程。

    探测失败一律返回 ``None``，绝不抛：报表的价值是「能出数」，不是「报错」。
    """
    try:
        module = importlib.import_module(_BUDGET_MODULE)
    except Exception:            # noqa: BLE001 - 缺依赖 / 循环 import 都算缺席
        return None
    return module if callable(getattr(module, "estimate_cost", None)) else None


def _budget_attr(name: str, default=None):
    """``deep_budget`` 的模块级属性；模块缺席（或属性缺失）时返回 ``default``。"""
    module = _budget_module()
    return default if module is None else getattr(module, name, default)


def _env_name(side: str) -> str:
    """单价环境变量名：优先 ``deep_budget.PRICE_*_ENV``，缺席时用兜底字面量。"""
    name = _budget_attr("PRICE_IN_ENV" if side == "in" else "PRICE_OUT_ENV")
    return name if isinstance(name, str) and name.strip() else _FALLBACK_ENV[side]


def _fallback_price_from_env(side: str) -> float:
    """兜底路径读单价：非法值（非数字 / 负数 / inf）回默认价，永不抛。"""
    literal = _FALLBACK_PRICE[side]
    try:
        raw = os.environ.get(_FALLBACK_ENV[side])
    except Exception:            # noqa: BLE001 - 连 os.environ 都用不了
        return literal
    value = _num(raw)
    return literal if value is None or value < 0 else value


def default_price(side: str) -> float:
    """默认单价（元 / 百万 token）：``deep_budget.DEFAULT_PRICE_*_PER_MTOK``。

    与 ``deep_budget`` 的常量**同源**，不是脚本自己的口径；模块缺席 / 常量
    不可用时才退回兜底字面量（2.0 / 8.0，与 ``deep_budget`` 的默认值一致）。
    """
    literal = _FALLBACK_PRICE[side]
    value = _num(_budget_attr("DEFAULT_PRICE_IN_PER_MTOK" if side == "in"
                              else "DEFAULT_PRICE_OUT_PER_MTOK"), literal)
    return literal if value is None or value < 0 else value


def price_per_mtok(side: str) -> float:
    """当前生效单价（元 / 百万 token）：环境变量 > 默认值。

    正常路径直接问 ``deep_budget.price_in_per_mtok()`` /
    ``price_out_per_mtok()``（它们每次调用现读 ``QT_PRICE_*``，未设置 / 空串 /
    非数字 / 负数 / ``inf`` 一律回默认价，``"0"`` 是合法价格）；模块缺席时按
    同一套规则自己读同一个环境变量，落点完全相同。
    """
    reader = _budget_attr("price_in_per_mtok" if side == "in"
                          else "price_out_per_mtok")
    if callable(reader):
        try:
            value = _num(reader())
            if value is not None and value >= 0:
                return value
        except Exception:        # noqa: BLE001 - 计价旁路不能阻断报表
            pass
    return _fallback_price_from_env(side)


def price_in_per_mtok() -> float:
    """输入单价（元 / 百万 token）：与 ``deep_budget.price_in_per_mtok`` 同源。"""
    return price_per_mtok("in")


def price_out_per_mtok() -> float:
    """输出单价（元 / 百万 token）：与 ``deep_budget.price_out_per_mtok`` 同源。"""
    return price_per_mtok("out")


def default_price_in() -> float:
    """默认输入价（元 / 百万 token），取自 ``deep_budget`` 的常量。"""
    return default_price("in")


def default_price_out() -> float:
    """默认输出价（元 / 百万 token），取自 ``deep_budget`` 的常量。"""
    return default_price("out")


def _fallback_estimate_cost(prompt_tokens, completion_tokens,
                            price_in=None, price_out=None) -> float:
    """``deep_budget`` 缺席时的兜底计价：与它**同一公式、同一舍入**（元）。

    ``None`` 表示「按环境变量 / 默认价」；显式传入则按传入值算（bool / 负数 /
    非有限值按 0，``0`` 是合法价格）。脏 token 一律按 0，失败不抛。
    """
    unit_in = (_fallback_price_from_env("in") if price_in is None
               else max(0.0, _num(price_in, 0.0)))
    unit_out = (_fallback_price_from_env("out") if price_out is None
                else max(0.0, _num(price_out, 0.0)))
    tokens_in = max(0.0, _num(prompt_tokens, 0.0))
    tokens_out = max(0.0, _num(completion_tokens, 0.0))
    return round((tokens_in * unit_in + tokens_out * unit_out) / _MTOK, 2)


def estimate_cost(prompt_tokens, completion_tokens, price_in=None,
                  price_out=None) -> float:
    """折算一次调用（或一组汇总）的金额，单位元，**与 deep_budget 同源**。

    这里没有自己的公式：正常路径直接调
    ``backend.engine.deep_budget.estimate_cost``（同一个函数、同一条代码路径，
    因此两边算出来的金额逐位相等，不是「接近」）；模块缺席时才走
    ``_fallback_estimate_cost``，后者是同一公式的兜底副本。

    ``price_in`` 作用于 ``prompt_tokens``，``price_out`` 作用于
    ``completion_tokens``；``None`` 表示「用环境变量 / 默认价」。任一侧的
    token 或单价为 0 / 负数时该侧按 0 计，``0`` 是合法价格（不是「没设置」）。

    返回两位小数（``deep_budget`` 按分舍入）：展示层的 ``¥x.xxxx`` 与
    ``summarize_docs`` 的 ``cost``（保留 6 位）都只是在这上面补零。
    """
    module = _budget_module()
    if module is not None:
        try:
            return module.estimate_cost(prompt_tokens, completion_tokens,
                                        price_in=price_in, price_out=price_out)
        except Exception:        # noqa: BLE001 - 兜底也要能出数
            pass
    return _fallback_estimate_cost(prompt_tokens, completion_tokens,
                                   price_in, price_out)


# ── 纯函数：聚合 ───────────────────────────────────────────────────────────

def _empty_bucket() -> dict:
    return {"calls": 0, "prompt": 0, "completion": 0}


def _bump(bucket: dict, prompt: int, completion: int) -> None:
    bucket["calls"] += 1
    bucket["prompt"] += prompt
    bucket["completion"] += completion


def _row(name_key: str, name: str, bucket: dict,
         price_in: float, price_out: float) -> dict:
    """分组行：``{<name_key>, calls, tokens, cost}``（cost 元，保留 6 位）。"""
    prompt, completion = bucket["prompt"], bucket["completion"]
    return {
        name_key: name,
        "calls": bucket["calls"],
        "tokens": prompt + completion,
        "cost": round(estimate_cost(prompt, completion, price_in, price_out), 6),
    }


def _bucket_sort_key(buckets: dict):
    """分组排序键：token 降序，平票按名字升序（结果可复现）。"""
    def key(name: str):
        bucket = buckets[name]
        return (-(bucket["prompt"] + bucket["completion"]), name)
    return key


def summarize_docs(docs, *, price_in: float | None = None,
                   price_out: float | None = None,
                   scene=None) -> dict:
    """聚合 ``token_usage`` 文档（纯函数，不碰 Mongo）。

    Args:
        docs: 可迭代的文档，形如 ``{scene, model, prompt_tokens,
            completion_tokens, latency_ms, ok, created_at}``。``None``、
            非 dict 元素直接跳过；token 负数归 0。
        price_in / price_out: 单价（元/百万 token），只影响 ``cost`` 字段。
            做成关键字参数是为了让 ``summarize_docs(docs)`` 仍可按规格单独
            调用，同时 CLI 又能用 ``--price-*`` 覆盖。``None`` = 用
            ``deep_budget`` 的**默认价**（**不读**环境变量：纯函数不该看部署
            环境 —— 环境变量由 CLI 的 ``_resolve_price`` 解析成具体数字再
            传进来）。
        scene: 可选的 scene 过滤（``None`` = 不过滤，保持既有调用兼容）。
            取值同 ``_parse_scene_arg``：``"deep_signal"`` 单选、``"a,b"``
            或 ``["a", "b"]`` 多选、``"all"`` / 空串 = 全部。过滤发生在
            聚合之前，被滤掉的文档既不进 ``total`` 也不进任何分组表。

    Returns:
        ``{"total": {...}, "by_day": [...], "by_model": [...], "by_scene": [...]}``

        - ``total``：``calls / ok / failed / prompt_tokens / completion_tokens /
          tokens / latency_p50 / latency_p90``。``failed`` = 显式
          ``ok is False`` 的条数（缺 ``ok`` 字段按成功计，与 ``llm_usage``
          的失败口径一致）；分位只统计 ``latency_ms`` 是有限非负数的记录，
          没有样本时是 ``None``（不是 0 —— 「没测到」和「0 ms」必须能区分）。
        - ``by_day``：``[{"date": "YYYY-MM-DD", calls, tokens, cost}]``，
          按**北京时间**自然日分桶、日期升序；``created_at`` 解析失败的文档
          只进 total / by_model / by_scene，不进按天表。
        - ``by_model``：``[{"model", calls, tokens, cost}]``，tokens 降序，
          平票按 model 升序；缺失 model 归 ``"(unknown)"``。
        - ``by_scene``：``[{"scene", calls, tokens, cost}]``，排序同 by_model。

        ``cost`` 都是元、保留 6 位小数；``tokens`` 是输入 + 输出之和。
    """
    price_in = default_price_in() if price_in is None else price_in
    price_out = default_price_out() if price_out is None else price_out
    total_prompt = 0
    total_completion = 0
    calls = 0
    ok_calls = 0
    latencies: list[float] = []
    day_buckets: dict[str, dict] = {}
    model_buckets: dict[str, dict] = {}
    scene_buckets: dict[str, dict] = {}
    wanted = _parse_scene_arg(scene)
    wanted_set = set(wanted) if wanted else None

    for doc in docs or ():
        if not isinstance(doc, dict):
            continue
        scene_name = _scene_of(doc)
        if wanted_set is not None and scene_name not in wanted_set:
            continue
        prompt, completion = _doc_tokens(doc)
        calls += 1
        if doc.get("ok") is not False:
            ok_calls += 1
        total_prompt += prompt
        total_completion += completion

        latency = _num(doc.get("latency_ms"))
        if latency is not None and latency >= 0:
            latencies.append(latency)

        day = _day_key(doc.get("created_at"))
        if day is not None:
            _bump(day_buckets.setdefault(day, _empty_bucket()), prompt, completion)
        _bump(model_buckets.setdefault(_model_of(doc), _empty_bucket()),
              prompt, completion)
        _bump(scene_buckets.setdefault(scene_name, _empty_bucket()),
              prompt, completion)

    by_day = [_row("date", day, day_buckets[day], price_in, price_out)
              for day in sorted(day_buckets)]
    by_model = [_row("model", name, model_buckets[name], price_in, price_out)
                for name in sorted(model_buckets,
                                   key=_bucket_sort_key(model_buckets))]
    by_scene = [_row("scene", name, scene_buckets[name], price_in, price_out)
                for name in sorted(scene_buckets,
                                   key=_bucket_sort_key(scene_buckets))]

    return {
        "total": {
            "calls": calls,
            "ok": min(ok_calls, calls),
            "failed": calls - min(ok_calls, calls),
            "prompt_tokens": total_prompt,
            "completion_tokens": total_completion,
            "tokens": total_prompt + total_completion,
            "latency_p50": _round1(_percentile(latencies, 0.50)),
            "latency_p90": _round1(_percentile(latencies, 0.90)),
        },
        "by_day": by_day,
        "by_model": by_model,
        "by_scene": by_scene,
    }


# ── 纯函数：按 scene 聚合 / estimate 占比 ───────────────────────────────────

def scene_breakdown(docs, *, price_in: float | None = None,
                    price_out: float | None = None) -> dict:
    """按 scene 聚合：``{scene: {n, tokens, cost, p50_ms}}``（纯函数）。

    Args:
        docs: 文档列表；``None``、非 dict 元素跳过，token / 延迟口径与
            ``summarize_docs`` 完全一致（负数归 0、坏延迟忽略）。
        price_in / price_out: 单价（元/百万 token），只影响 ``cost``。
            0 / 负数按 0 计；``None`` = 用 ``deep_budget`` 的默认价（不读
            环境变量，理由同 ``summarize_docs``）。

    Returns:
        普通 dict，**插入序即展示序**（tokens 降序、平票 scene 名升序）：

        - ``n``：该 scene 的调用条数；
        - ``tokens``：输入 + 输出；
        - ``cost``：元，保留 6 位小数；
        - ``p50_ms``：该 scene 的延迟中位数（保留 1 位）；没有有效样本时是
          ``None``，不是 0。

        缺失 scene 归 ``"(unknown)"``；**没有数据返回空 dict**（不给每个
        scene 补 0 行 —— 「今天没跑」和「跑了但花 0」必须能区分）。
    """
    price_in = default_price_in() if price_in is None else price_in
    price_out = default_price_out() if price_out is None else price_out
    buckets: dict[str, dict] = {}
    latencies: dict[str, list[float]] = {}
    for doc in docs or ():
        if not isinstance(doc, dict):
            continue
        name = _scene_of(doc)
        prompt, completion = _doc_tokens(doc)
        _bump(buckets.setdefault(name, _empty_bucket()), prompt, completion)
        latency = _num(doc.get("latency_ms"))
        if latency is not None and latency >= 0:
            latencies.setdefault(name, []).append(latency)

    result: dict[str, dict] = {}
    for name in sorted(buckets, key=_bucket_sort_key(buckets)):
        bucket = buckets[name]
        result[name] = {
            "n": bucket["calls"],
            "tokens": bucket["prompt"] + bucket["completion"],
            "cost": round(estimate_cost(bucket["prompt"], bucket["completion"],
                                        price_in, price_out), 6),
            "p50_ms": _round1(_percentile(latencies.get(name) or (), 0.50)),
        }
    return result


def estimate_share(docs) -> dict:
    """``token_source="estimate"`` 的条数与 token 占比（纯函数）。

    报表要能单独说清「有多少 token 是按字符估出来的」——那部分金额只能当
    量级参考，不能当账单。

    Returns:
        ``{"calls", "estimated_calls", "tokens", "estimated_tokens",
        "call_share", "token_share"}``：前四项是计数，后两项是 0-1 的占比
        （保留 6 位）。分母为 0 时占比是 ``None``，不是 0。
    """
    calls = 0
    estimated_calls = 0
    tokens = 0
    estimated_tokens = 0
    for doc in docs or ():
        if not isinstance(doc, dict):
            continue
        prompt, completion = _doc_tokens(doc)
        size = prompt + completion
        calls += 1
        tokens += size
        if _text(doc.get("token_source")) == "estimate":
            estimated_calls += 1
            estimated_tokens += size
    return {
        "calls": calls,
        "estimated_calls": estimated_calls,
        "tokens": tokens,
        "estimated_tokens": estimated_tokens,
        "call_share": round(estimated_calls / calls, 6) if calls else None,
        "token_share": round(estimated_tokens / tokens, 6) if tokens else None,
    }


# ── 纯函数：记账口径告警 ────────────────────────────────────────────────────

def model_warnings(docs, quick_model, deep_model=None) -> list[str]:
    """检查「钱和模型对不上」的口径问题，返回告警文本（可为空列表）。

    三条规则，顺序固定（① → ② → ③），便于报表逐行核对：

    ① **deep 记成了快速模型**：``scene == "deep_signal"`` 的记录里，只要
       ``model`` 与 ``quick_model`` 相同、且 ``deep_model`` 与 ``quick_model``
       **不同名**，就告警 —— 说明记账把深度链路错写成了快速模型，按快速
       单价折算会低估成本。两者同名时（生产实测 opencode 下 deep 与 quick
       都是 ``deepseek-v4.1-flash``）这种写法没有成本后果，不能报警。
    ② **同一 scene 混用多个模型**：按 scene 分组，组内不同 ``model`` 数 >= 2
       就告警。不同模型的单价不同，同一 scene 的「平均成本」会失去意义。
    ③ **token 来自字符估算**：``token_source == "estimate"`` 的记录占全部文档
       >= 50% 且样本 >= 3 时告警。缺 ``token_source`` 的旧文档按**非 estimate**
       计（只对「有明确证据」的情况报警，宁可不报也不误报）；deep_signal 由
       ``record()`` 保证一定写这个字段。

    Args:
        docs: 文档列表，可含非 dict 元素（跳过）。
        quick_model: 快速模型名（CLI 的 ``--quick-model``）；空串时跳过 ①。
        deep_model: 深度模型名（CLI 的 ``--deep-model``）。未知（None/空串）
            或与 ``quick_model`` 同名时跳过 ① —— 同名时「deep 记成 quick」
            没有任何成本后果，报警只会制造噪音。
    """
    valid = [doc for doc in docs or () if isinstance(doc, dict)]
    warnings: list[str] = []

    # ① deep_signal 的 model 与快速模型同名（且两者本应不同名）。
    if quick_model and deep_model and quick_model != deep_model:
        deep_docs = [doc for doc in valid if _scene_of(doc) == DEEP_SCENE]
        same = [doc for doc in deep_docs if _text(doc.get("model")) == quick_model]
        if same:
            warnings.append(
                f"deep_signal 记成了快速模型：{len(same)}/{len(deep_docs)} 条"
                f" deep_signal 记录的 model 是 '{quick_model}'（与快速模型同名），"
                f"而深度分析实际调用的是 '{deep_model}' —— 按快速模型单价折算会"
                f"低估成本，建议先修记账（analyst.py 的 _record_llm 应传 deep_model）。")

    # ② 同一 scene 混用多个模型。
    models_by_scene: dict[str, set[str]] = {}
    for doc in valid:
        models_by_scene.setdefault(_scene_of(doc), set()).add(_model_of(doc))
    for scene in sorted(models_by_scene):
        models = sorted(models_by_scene[scene])
        if len(models) > 1:
            warnings.append(
                f"scene '{scene}' 混用了 {len(models)} 个模型"
                f"（{'、'.join(models)}）：token 与金额是多个单价相加，"
                f"跨模型横向对比会失真。")

    # ③ estimate 占比过高。
    total = len(valid)
    estimated = sum(1 for doc in valid
                    if _text(doc.get("token_source")) == "estimate")
    if total >= ESTIMATE_MIN_SAMPLE and estimated / total >= ESTIMATE_SHARE_ALERT:
        share = estimated / total * 100
        warnings.append(
            f"token_source='estimate' 占 {estimated}/{total}（{share:.1f}%）："
            f"token 是按字符估算的，金额只能当量级参考，不能当账单。")

    return warnings


# ── 纯函数：渲染 ───────────────────────────────────────────────────────────

def _money(value) -> str:
    """金额展示：``¥79.0840``（4 位小数）。

    注意：**数值本身已按分取整**（计价唯一实现
    :func:`backend.engine.deep_budget.estimate_cost` 末行是 ``round(..., 2)``），
    所以这两位尾数恒为 0。之所以仍显示 4 位：报表文本与 JSON 的输出形状被
    一批 golden 断言钉住，改成 2 位会同时改动 25 处期望与整份 golden 文本；
    属于「以后要清的口径债」，不是现在的破口。想读到真实精度请看 JSON，
    那里是同一个 2 位小数。
    """
    return f"¥{_num(value, 0.0):.4f}"


def _ms(value) -> str:
    """延迟展示：千分位 + ``ms``；``None``（没有样本）打 ``—``。"""
    number = _num(value)
    return "—" if number is None else f"{number:,.0f} ms"


# 「按 scene」表的固定列宽（**展示列数**，中文按 2 列算）与对齐方式。
# 列：scene / 调用 / token / token 占比 / 金额 / 金额占比 / p50。
_SCENE_COLS = ("scene", "调用", "token", "占比", "金额", "占比", "p50")
_SCENE_WIDTHS = (20, 6, 12, 7, 11, 7, 12)
_SCENE_RIGHT = (False, True, True, True, True, True, True)


def _disp_width(text: str) -> int:
    """字符串的展示宽度：全角 / 宽字符算 2 列，其余算 1 列。

    用它给表格补空格，中文表头才能和数字列对齐 —— 效果等同于手工敲全角
    空格，但不依赖终端字体恰好是等宽字体。
    """
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in text)


def _cell(text, width: int, *, right: bool = False) -> str:
    """把 ``text`` 用空格补到 ``width`` 个展示列（超长不截断）。"""
    text = _text(text)
    gap = max(0, width - _disp_width(text))
    return (" " * gap + text) if right else (text + " " * gap)


def _scene_line(cells) -> str:
    """按 ``_SCENE_WIDTHS`` 拼一行「按 scene」表（列间两个空格）。"""
    return "  " + "  ".join(
        _cell(text, width, right=right)
        for text, width, right in zip(cells, _SCENE_WIDTHS, _SCENE_RIGHT))


def _pct(part, whole) -> str:
    """占比展示：``52.6%``；分母为 0 打 ``—``（不是 ``0.0%``）。"""
    if not whole:
        return "—"
    return f"{_num(part, 0.0) / _num(whole, 1.0) * 100:.1f}%"


def _scene_rows(data: dict) -> dict:
    """「按 scene」表的行：优先用 ``scenes``，缺失时退回 ``by_scene``。

    退回时没有逐 scene 的延迟样本，``p50_ms`` 打 ``—`` —— 与其编一个数，
    不如承认这张表是从旧字段拼出来的。
    """
    rows = data.get("scenes")
    if isinstance(rows, dict):
        return {name: row for name, row in rows.items() if isinstance(row, dict)}
    fallback: dict[str, dict] = {}
    for row in data.get("by_scene") or ():
        if not isinstance(row, dict):
            continue
        name = _text(row.get("scene")) or UNKNOWN_GROUP
        fallback[name] = {
            "n": _as_int(row.get("calls")),
            "tokens": _as_int(row.get("tokens")),
            "cost": row.get("cost"),
            "p50_ms": None,
        }
    return fallback


def _estimate_line(stats: dict) -> str:
    """``token_source="estimate"`` 的单独标注（条数占比 + token 占比）。"""
    calls = _as_int(stats.get("calls"))
    est_calls = _as_int(stats.get("estimated_calls"))
    tokens = _as_int(stats.get("tokens"))
    est_tokens = _as_int(stats.get("estimated_tokens"))
    if not calls:
        return "estimate 来源：窗口内无记录"
    if not est_calls:
        return "estimate 来源：无（token 全部来自 provider 计数）"
    return (
        f"estimate 来源：{est_calls}/{calls} 条（{_pct(est_calls, calls)}），"
        f"token {est_tokens:,} / {tokens:,}（{_pct(est_tokens, tokens)}）"
        f" —— 这部分是按字符估算的，金额只能当量级参考。")


def render(report, *, prices, warnings) -> str:
    """把 ``summarize_docs`` 的结果渲染成给人看的报表（多行字符串）。

    Args:
        report: ``summarize_docs()`` 的返回值，外加 CLI 注入的 ``days`` /
            ``scene`` / ``scenes`` / ``estimate``（缺了就少打对应那段，不会瞎猜）。
            ``scene`` 为 ``None`` / ``"all"`` 表示「全部 scene」：此时不打印
            逐 scene 的一行一条列表，改打一张**固定列宽**的按 scene 表（调用数 /
            token / 占比 / 金额 / 占比 / p50）+ 合计 + estimate 占比。
        prices: ``{"in": 2.0, "out": 8.0}``（也接受 ``price_in`` /
            ``price_out`` 键）；缺键用默认价。
        warnings: ``model_warnings()`` 的返回值；空列表渲染成「告警：无」。

    输出的行序：标题 / 调用 / Token / 金额 / 延迟 / 按天 / 按模型 /
    按 scene（或按 scene 表）/ estimate 占比 / 告警。金额按 ``prices`` 用
    ``total`` 的输入、输出 token 重算，与表格里的 ``cost`` 同口径。
    """
    data = report if isinstance(report, dict) else {}
    total = data.get("total") if isinstance(data.get("total"), dict) else {}
    prices = prices if isinstance(prices, dict) else {}
    price_in = _num(prices.get("in", prices.get("price_in")), default_price_in())
    price_out = _num(prices.get("out", prices.get("price_out")), default_price_out())

    calls = _as_int(total.get("calls"))
    ok_calls = _as_int(total.get("ok"))
    failed = _as_int(total.get("failed"))
    prompt_tokens = _as_int(total.get("prompt_tokens"))
    completion_tokens = _as_int(total.get("completion_tokens"))
    tokens = _as_int(total.get("tokens")) or (prompt_tokens + completion_tokens)
    cost = estimate_cost(prompt_tokens, completion_tokens, price_in, price_out)

    scope: list[str] = []
    days = data.get("days")
    if isinstance(days, int) and not isinstance(days, bool) and days > 0:
        scope.append(f"最近 {days} 天")
    scene = _text(data.get("scene")).strip()
    all_scenes = _parse_scene_arg(scene) is None      # None / 空串 / "all"
    if scene:
        scope.append(f"scene={scene}")
    else:
        scope.append("全部 scene")
    title = "深度分析成本报表"
    if scope:
        title += "（" + "，".join(scope) + "）"

    lines = [
        title,
        f"调用：{calls} 次（成功 {ok_calls} / 失败 {failed}）",
        f"Token：{tokens:,}（输入 {prompt_tokens:,} / 输出 {completion_tokens:,}）",
        f"金额：{_money(cost)}（输入 {price_in:.2f} 元/百万 token、"
        f"输出 {price_out:.2f} 元/百万 token，估算）",
        f"延迟：p50 {_ms(total.get('latency_p50'))} / "
        f"p90 {_ms(total.get('latency_p90'))}",
    ]
    if calls == 0:
        lines.append("注意：窗口内没有记录（深度分析可能没跑，或写库失败）。")

    def _table(heading: str, rows, key: str, empty: str) -> None:
        lines.append(heading)
        rows = [row for row in rows or () if isinstance(row, dict)]
        if not rows:
            lines.append(f"  {empty}")
            return
        for row in rows:
            name = _text(row.get(key)) or UNKNOWN_GROUP
            lines.append(
                f"  {name}  {_as_int(row.get('calls'))} 次  "
                f"{_as_int(row.get('tokens')):,} token  "
                f"{_money(row.get('cost'))}")

    _table("按天（北京时间）：", data.get("by_day"), "date", "（无记录）")
    _table("按模型：", data.get("by_model"), "model", "（无记录）")
    if all_scenes:
        breakdown = _scene_rows(data)
        lines.append("按 scene（占比看结构，金额列同口径）：")
        if not breakdown:
            lines.append("  （无记录）")
        else:
            lines.append(_scene_line(_SCENE_COLS))
            for name, info in breakdown.items():
                row_tokens = _as_int(info.get("tokens"))
                row_cost = _num(info.get("cost"), 0.0)
                lines.append(_scene_line((
                    name,
                    _as_int(info.get("n")),
                    f"{row_tokens:,}",
                    _pct(row_tokens, tokens),
                    _money(row_cost),
                    _pct(row_cost, cost),
                    _ms(info.get("p50_ms")),
                )))
            lines.append(_scene_line((
                "合计",
                calls,
                f"{tokens:,}",
                _pct(tokens, tokens),
                _money(cost),
                _pct(cost, cost),
                _ms(total.get("latency_p50")),
            )))
            lines.append(
                f"合计：{calls} 次 / {tokens:,} token / {_money(cost)}"
                f"（{len(breakdown)} 个 scene；单价 {price_in:.2f} / "
                f"{price_out:.2f} 元/百万 token）")
        estimate = data.get("estimate")
        if isinstance(estimate, dict):
            lines.append(_estimate_line(estimate))
    else:
        _table("按 scene：", data.get("by_scene"), "scene", "（无记录）")

    items = [text for text in warnings or () if text]
    if items:
        lines.append("告警：")
        lines.extend(f"  - {text}" for text in items)
    else:
        lines.append("告警：无")

    return "\n".join(lines)


# ── IO：读窗口内的文档 ──────────────────────────────────────────────────────

def _now(now=None) -> datetime:
    """窗口右端点（UTC aware）；不给就用当前时间。单测会替换这个函数。"""
    ts = _parse_ts(now) if now is not None else None
    return ts or datetime.now(timezone.utc)


def _since_query(since: datetime) -> dict:
    """窗口下界的查询条件：字符串与 datetime 两种 ``created_at`` 都要命中。

    ``record()`` 写的是 UTC ISO 字符串（毫秒精度），所以字符串边界用同样格式
    —— 格式一致时字典序等于时间序。历史文档可能是 BSON datetime，只比较
    字符串会整类漏掉，故两种边界都给。真正的窗口判定仍在 Python 侧。
    """
    return {"$or": [
        {"created_at": {"$gte": since.isoformat(timespec="milliseconds")}},
        {"created_at": {"$gte": since}},
    ]}


def load_docs(db, days: int = DEFAULT_DAYS, scene=None,
              now=None) -> list[dict]:
    """读 ``token_usage`` 里最近 ``days`` 天的文档（可按 scene 过滤）。

    Args:
        db: Mongo 数据库对象，或等价假对象（支持
            ``db["token_usage"].find(query, projection=...)``）。
        days: 窗口天数，夹到 1–365。
        scene: 只取这些 scene；``None`` / 空串 / ``"all"`` 表示不过滤，单个
            scene 走等值查询（保持老查询形状），``"a,b"`` / ``["a", "b"]``
            走 ``{"$in": [...]}``。
        now: 窗口右端点（``datetime`` 或 ISO 字符串），缺省当前 UTC 时间。

    Returns:
        文档列表，按 ``created_at`` 升序（同一时刻保持库内顺序）。
        ``created_at`` 解析失败、或早于窗口下界的文档被丢弃 —— 「连不上」和
        「没有调用」是两句话，所以 ``db is None`` 时抛 ``RuntimeError``，
        绝不返回空列表冒充「没数据」。
    """
    days = _clamp_days(days)
    until = _now(now)
    since = until - timedelta(days=days)
    if db is None:
        raise RuntimeError("db 为 None（MongoDB 不可用）")

    query = _since_query(since)
    clause = _scene_clause(scene)
    if clause is not None:
        query["scene"] = clause

    cursor = db[COLL].find(query, projection=_PROJECTION)
    kept: list[tuple[datetime, dict]] = []
    for doc in cursor or ():
        if not isinstance(doc, dict):
            continue
        ts = _parse_ts(doc.get("created_at"))
        if ts is None or ts < since:
            continue
        kept.append((ts, doc))
    kept.sort(key=lambda item: item[0])
    return [doc for _, doc in kept]


# ── CLI ────────────────────────────────────────────────────────────────────

class _ArgError(Exception):
    """argparse 的错误出口：让 ``main()`` 返回 2 而不是抛 ``SystemExit``。"""


class _Parser(argparse.ArgumentParser):
    def error(self, message):            # noqa: D401 - argparse 钩子
        raise _ArgError(message)


def _price_arg(text: str) -> float:
    """``--price-in/--price-out`` 的解析：有限、非负；否则退出 2。"""
    try:
        value = float(text)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"不是数字：{text!r}") from None
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError(f"必须是有限数字：{text!r}")
    if value < 0:
        raise argparse.ArgumentTypeError(f"不能为负：{text!r}")
    return value


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="python -m backend.scripts.deep_cost_report",
        description="深度分析（deep_signal）成本报表：token / 金额 / 延迟分位，"
                    "并检查 deep 记账是否错写成快速模型。只读 token_usage。",
        epilog="示例：python -X utf8 -m backend.scripts.deep_cost_report "
               "--days 30 --price-in 2 --price-out 8 --json cost.json",
    )
    parser.add_argument(
        "--days", type=int, default=DEFAULT_DAYS, metavar="N",
        help=f"统计最近 N 天，{MIN_DAYS}-{MAX_DAYS}（默认 {DEFAULT_DAYS}；"
             f"越界按参数错退出 2）")
    parser.add_argument(
        "--scene", default=DEFAULT_SCENE, metavar="S",
        help=f"要统计的 scene（默认 {DEFAULT_SCENE}）；`all` 或空串 = 全部 "
             f"scene，多选用逗号分隔（如 news_assess,email_digest）；"
             f"未知名字不报错，按「0 条」输出并以退出码 0 结束")
    parser.add_argument(
        "--price-in", type=_price_arg, default=None, metavar="YUAN",
        help=f"输入单价，元/百万 token（默认 {default_price_in()}；"
             f"环境变量 {_env_name('in')} 可覆盖；与 deep_budget 同源）")
    parser.add_argument(
        "--price-out", type=_price_arg, default=None, metavar="YUAN",
        help=f"输出单价，元/百万 token（默认 {default_price_out()}；"
             f"环境变量 {_env_name('out')} 可覆盖；与 deep_budget 同源）")
    parser.add_argument(
        "--quick-model", default=DEFAULT_QUICK_MODEL, metavar="NAME",
        help=f"快速模型名，用于识别 deep 记账错位（默认 {DEFAULT_QUICK_MODEL}）")
    parser.add_argument(
        "--deep-model", default="", metavar="NAME",
        help="深度模型名；留空则从运行配置读取（读不到就跳过 ① 告警）")
    parser.add_argument(
        "--json", default="", metavar="PATH",
        help="把报表写成 JSON（目录不存在按参数错退出 2）")
    parser.add_argument(
        "--quiet", action="store_true", help="只打一行总览")
    return parser


def _one_line(text: str) -> str:
    """压成一行：异常信息里的换行会把 stderr 的「一行中文」冲散。"""
    return " ".join(str(text).split())


def _fatal(message: str) -> int:
    """致命错误统一走这里：stderr 一行 ``[fatal] ...``，返回 2，不抛栈。"""
    print(f"[fatal] {_one_line(message)}", file=sys.stderr)
    return 2


def _resolve_price(cli_value: float | None, *, side: str
                   ) -> tuple[float, str | None]:
    """单价解析：命令行 > 环境变量 > 默认值。

    数字本身**永远**来自 ``deep_budget``（``price_per_mtok`` 调它的
    ``price_in/out_per_mtok()``，非法 env 已在那边静默回退默认价）；本函数只
    负责两件脚本独有的事：命令行优先级最高，以及「env 写了但没生效」时给一条
    提示。

    环境变量非法时**不**让整张报表失败（部署环境的笔误不该阻断排查），
    返回的 warning 由 ``main()`` 打到 stderr。
    """
    if cli_value is not None:
        return float(cli_value), None
    value = price_per_mtok(side)
    env_name = _env_name(side)
    try:
        raw = (os.environ.get(env_name) or "").strip()
    except Exception:            # noqa: BLE001 - 读不了 env 就按已解析的值走
        return value, None
    if not raw:
        return value, None
    parsed = _num(raw)
    if parsed is None or parsed < 0:
        return value, f"{env_name}={raw!r} 不是非负有限数，已回退默认 {value}"
    return value, None


def _json_path_problem(path: str) -> str | None:
    """``--json`` 目标路径的预检：目录存在、且不是目录本身。"""
    target = os.path.abspath(path)
    if os.path.isdir(target):
        return f"--json 指向的是目录：{path}"
    parent = os.path.dirname(target) or "."
    if not os.path.isdir(parent):
        return f"--json 的目录不存在：{parent}"
    return None


def _write_json(path: str, payload: dict) -> None:
    """写 UTF-8 JSON（无 BOM、行尾 ``\\n``，Windows 上不会被翻成 CRLF）。"""
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def _iso_local(ts: datetime) -> str:
    """UTC 时间 → 带 +08:00 偏移的 ISO 字符串（写进 JSON 的 window）。"""
    return ts.astimezone(SHANGHAI).isoformat(timespec="seconds")


def _window(days: int, now: datetime) -> dict:
    return {
        "days": days,
        "since": _iso_local(now - timedelta(days=days)),
        "until": _iso_local(now),
    }


def _summary_line(report: dict, warnings, prices: dict) -> str:
    """``--quiet`` 的一行总览。"""
    total = report.get("total") or {}
    prompt_tokens = _as_int(total.get("prompt_tokens"))
    completion_tokens = _as_int(total.get("completion_tokens"))
    cost = estimate_cost(prompt_tokens, completion_tokens,
                         prices.get("in"), prices.get("out"))
    scope = f"最近 {report.get('days')} 天"
    if report.get("scene"):
        scope += f"｜{report['scene']}"
    else:
        scope += "｜全部 scene"
    return (
        f"深度成本｜{scope}：{_as_int(total.get('calls'))} 次调用"
        f" / 失败 {_as_int(total.get('failed'))}"
        f" / {(_as_int(total.get('tokens'))):,} token"
        f" / {_money(cost)}"
        f" / p50 {_ms(total.get('latency_p50'))}"
        f" / p90 {_ms(total.get('latency_p90'))}"
        f" / 告警 {len(list(warnings or ()))} 条"
    )


def _resolve_deep_model(explicit: str) -> str:
    """深度模型名：命令行优先，否则问运行配置；拿不到返回空串。

    只为一件事：判断「deep 记成 quick」到底有没有成本后果。同名时不是问题，
    所以宁可不解析（跳过告警）也不要硬编码一个可能过期的模型名。
    """
    name = (explicit or "").strip()
    if name:
        return name
    try:
        from backend.engine.analyst import get_llm_config
        return str((get_llm_config() or {}).get("deep_model") or "").strip()
    except Exception:                     # noqa: BLE001 - 解析失败不阻断报表
        return ""


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：返回退出码（0 成功 / 2 参数、路径、连接或读写失败）。"""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except _ArgError as exc:
        return _fatal(f"参数错误：{exc}")

    if not MIN_DAYS <= args.days <= MAX_DAYS:
        return _fatal(f"参数错误：--days 必须在 {MIN_DAYS}-{MAX_DAYS} 之间，"
                      f"收到 {args.days}")

    json_path = (args.json or "").strip()
    if json_path:
        problem = _json_path_problem(json_path)
        if problem:
            return _fatal(f"参数错误：{problem}")

    logging.basicConfig(level=logging.WARNING if args.quiet else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    price_in, warn_in = _resolve_price(args.price_in, side="in")
    price_out, warn_out = _resolve_price(args.price_out, side="out")
    for warning in (warn_in, warn_out):
        if warning:
            print(f"[warn] {warning}", file=sys.stderr)

    # Mongo 连接延迟到这里：--help、纯函数单测、参数错都不该碰 pymongo。
    try:
        from backend.db import get_db
        db = get_db()
    except Exception as exc:              # noqa: BLE001 - 连接失败统一退出 2
        return _fatal(f"连接 Mongo 失败：{type(exc).__name__}: {exc}")
    if db is None:
        return _fatal("连接 Mongo 失败：get_db() 返回 None（MongoDB 不可用）")

    scene_arg = (args.scene or "").strip()
    scene_names = _parse_scene_arg(scene_arg)          # None = 全部 scene
    # 未收录的 scene 不报错（新 scene 上线不该让老报表退出 2）：只提示一行，
    # 照常过滤，自然得到「0 条」。
    for name in scene_names or ():
        if name not in KNOWN_SCENES:
            print(f"[warn] --scene {name!r} 不在已知 scene 列表里"
                  f"（已知：{'、'.join(KNOWN_SCENES)}）；仍按该名字过滤，"
                  f"匹配不到就是 0 条，退出码仍为 0", file=sys.stderr)
    scene = ",".join(scene_names) if scene_names else None

    now = _now()
    try:
        docs = load_docs(db, args.days, scene=scene_arg or None, now=now)
    except Exception as exc:              # noqa: BLE001 - 读库失败统一退出 2
        return _fatal(f"读取 {COLL} 失败：{type(exc).__name__}: {exc}")

    # scene 既在查询里过滤（省 IO），也在纯函数里再过一遍（防止假 DB / 驱动
    # 忽略条件时把别的 scene 混进来）—— 两次过滤同义，幂等。
    report = summarize_docs(docs, price_in=price_in, price_out=price_out,
                            scene=scene_arg or None)
    report["days"] = _clamp_days(args.days)
    report["scene"] = scene
    report["scenes"] = scene_breakdown(docs, price_in=price_in,
                                       price_out=price_out)
    report["estimate"] = estimate_share(docs)
    if scene_names and scene != DEFAULT_SCENE and not report["total"]["calls"]:
        print(f"[warn] --scene {scene} 过滤后 0 条：最近 {report['days']} 天内"
              f"没有匹配的记录（退出码仍为 0）", file=sys.stderr)
    deep_model = _resolve_deep_model(args.deep_model)
    warnings = model_warnings(docs, args.quick_model, deep_model)
    prices = {
        "in": price_in,
        "out": price_out,
        "currency": "CNY",
        "unit": "per_1m_tokens",
    }

    payload = {
        "generated_at": _iso_local(now),
        "days": report["days"],
        "scene": scene,
        "quick_model": args.quick_model,
        "deep_model": deep_model or None,
        "prices": prices,
        "window": _window(args.days, now),
        "total": report["total"],
        "by_day": report["by_day"],
        "by_model": report["by_model"],
        "by_scene": report["by_scene"],
        "scenes": report["scenes"],
        "warnings": warnings,
    }

    # 先写 JSON 再打报表：写失败时 stdout 保持干净，不会出现「报表有了、
    # 数据没落盘」的半成品。
    if json_path:
        try:
            _write_json(json_path, payload)
        except OSError as exc:
            return _fatal(f"写不了 --json {json_path}：{exc}")

    if args.quiet:
        print(_summary_line(report, warnings, prices))
    else:
        print(render(report, prices=prices, warnings=warnings))
        if json_path:
            print(f"JSON 已写入 {json_path}")

    logger.info("深度成本报表：%d 条记录，窗口 %d 天",
                report["total"]["calls"], report["days"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
