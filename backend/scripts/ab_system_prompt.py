"""A/B 实验：快速分析 prompt 的「固定前言 + 规则」压缩，是否改变模型决策。

背景
----
快速分析（``analyze_stock_fast``）的 prompt 典型 2192 字符，其中 system 段
约 1153 字符（68%），拆开是：

    _FAST_PROMPT_PREAMBLE   约 274 字符
    signal_history.PROMPT_RULE  约 256 字符
    _FAST_PROMPT_OUTPUT_SPEC    131 字符
    _review_calibration()       约 392 字符（动态，已有 A/B 证据，不动）

本脚本只比较前两段（preamble + 规则）压缩后的行为差异：**不改生产 prompt，
不改校准段、不改输出规格、不改 payload**。校准段之所以保留，是因为它已经有
自己的 A/B 结论，而且它不是本实验的变量。

两版 system 头
--------------
``FULL_HEAD``
    生产常量原样拼接：``_FAST_PROMPT_PREAMBLE + PROMPT_RULE +
    _FAST_PROMPT_OUTPUT_SPEC``。它**不含** ``_review_calibration()`` 的动态
    文本（校准段插在规则与输出规格之间），所以空校准段时它就是真实 prompt 的
    逐字节前导；非空时是「移除校准段后的前导」。测试用真实
    ``build_fast_prompt`` 钉住这两个事实。

``COMPACT_HEAD``
    preamble 压到约 44%（保留角色、数据口径、不得编造财报/内幕/未来涨跌、
    数据缺失降置信）；规则段合并同类项（保留 action 三选一、confidence、
    三条以内理由、不编造数据、历史结论只防买入/卖出直接反转）；输出规格
    ``_FAST_PROMPT_OUTPUT_SPEC`` **原样**保留。两版只差 preamble + 规则，
    其余字节完全一致。

``build_variant`` 的派生方式
-----------------------------
``build_fast_prompt`` 的拼接顺序固定为::

    PREAMBLE + prompt_rule + calibration + OUTPUT_SPEC + "输入JSON：\\n" + payload

``build_variant(full, compact_head)`` 用生产 preamble + 生产规则定位校准段的
起点、用输出规格定位终点，把「前言 + 规则」换成 ``compact_head``，再把
**校准段、输出规格、整个 payload（含 ``输入JSON：`` 与 ``{"代码": ...}`` 元信息）**
逐字节接回去。若只保留 ``"技术综合评分"`` 之后的内容，payload 会从 JSON 键中间
开始、丢掉代码/名称/日期/现价并且不再是合法 JSON —— 所以这里保留的是从
``输入JSON：`` 开始的完整 payload；``"技术综合评分"`` 之后的部分当然也逐字节
未变。

找不到 ``"技术综合评分"``、输出规格或 ``输入JSON：`` 锚点，或 full prompt 的
前导不是生产文本时返回 ``None``。调用方必须把它当「工具不可用」（退出码 2），
绝不能静默退回 full —— 那会得到一份两臂完全相同、agreement 恒 100% 的假数据。

as-of 回放与未来信息
--------------------
- **技术面**：``evaluate_symbol(code, type, as_of_date=下单日)``，严格按当日
  K 线/因子重算，不泄漏未来。
- **历史结论**：复用 ``ab_history_replay._history_as_of()`` —— 它先探测
  ``for_prompt`` 是否支持 as-of，不支持就查信号表并按 ``created_at < 当日``
  过滤；存储不可用时返回空历史，绝不退回「今天的历史」。
- **新闻**：``score_news_sentiment`` 没有 as-of 接口，历史日调用它会把今天的
  新闻喂给过去的决策。所以历史日一律写 ``score=None``（prompt 里显示「未获取」），
  只有样本日 >= 今天时才取实时新闻。两臂看到的新闻完全相同，不构成 A/B 偏差，
  但这也是本实验**不是**严格历史重放的原因之一。
- **校准段**：``_review_calibration()`` 是**当前**复盘统计，没有按日期回溯的
  接口。它是两臂共用的常量，不会扭曲 A/B 差值，但严格说回放 prompt 里带了
  一点未来信息（``ab_calibration`` / ``ab_history_replay`` 都有同样口径）。

调用与顺序
----------
每个样本点：重建 tech/news/history → 拼 full → 用 ``build_variant`` 派生
compact → 两臂各调一次 ``analyst._invoke_quick_llm``。奇数点 full 先、偶数点
compact 先：两版前缀高度相同，网关前缀缓存会让后一次偏快，固定顺序等于把缓存
收益全记给 compact。

本实验能证明什么、不能证明什么
------------------------------
能：在相同输入、相同校准段、相同输出规格下，压缩 preamble + 规则是否改变
action / confidence，以及省了多少字符、延迟差多少。
不能：样本全是历史「买入」点（没有卖点/空仓日），agreement 高只说明格式与
结论稳定，**不等于收益更好**；没有交易成本/滑点/仓位管理；单模型单次采样有
随机性；新闻与校准段不是严格 as-of；样本来自一份回测 orders，存在选择偏差。

跑法
----
    # 只算字符数，不调模型（不需要 provider 密钥）
    python -m backend.scripts.ab_system_prompt --orders data/pool_y3.json --dry-run

    # 真跑：奇数点 full 先、偶数点 compact 先
    python -m backend.scripts.ab_system_prompt --orders /app/data/pool_y3.json --limit 10

    # 只看某几只 / 某个日期区间，并落 JSON
    python -m backend.scripts.ab_system_prompt --orders ... \\
        --codes 600519,510880 --start 2026-01-01 --end 2026-06-30 \\
        --json /tmp/ab_system_prompt.json --quiet

orders 文件形状（默认路径 ``/app/data/pool_y3.json``，只取 ``action == "买入"``）：

    {"orders": [{"date": "2026-01-05", "code": "600519", "action": "买入",
                 "price": 1500.0, "name": "贵州茅台"}, ...]}

stdout：每个决策点一行 JSON，最后一行汇总 JSON；stderr：进度 / 警告 / 可读
汇总（``--quiet`` 关闭）。退出码：0 成功；2 参数 / 文件 / prompt 结构错误。
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date, datetime
from pathlib import Path

logger = logging.getLogger("ab_system_prompt")

# 容器里的默认样本；本地/别的文件用 --orders 覆盖。
DEFAULT_ORDERS_PATH = "/app/data/pool_y3.json"
DEFAULT_LIMIT = 5

# 与 build_fast_prompt 的 payload 首键一致；也是 fast_prompt_sections 的
# system/tech 分界。找不到它说明 prompt 不是本模块认识的形状。
PAYLOAD_MARKER = '"技术综合评分"'
JSON_ANCHOR = "输入JSON：\n{"

REPO_MARKER = Path("backend") / "engine" / "analyst.py"


def _ensure_repo_importable() -> None:
    """让 ``python backend/scripts/ab_system_prompt.py`` 在任意 cwd 下都能 import。

    先从脚本自身位置向上找 ``backend/engine/analyst.py``，再从 cwd 向上找
    （容器里脚本被拷到 ``/tmp`` 时靠后者命中 ``/app``）。找不到不抛错，让后续
    import 抛原始 ModuleNotFoundError —— 那比这里自造的「找不到仓库」更难误导。
    """
    try:
        import backend.engine.analyst  # noqa: F401
        return
    except Exception:
        pass

    starts = [Path(__file__).resolve().parent]
    try:
        starts.append(Path.cwd().resolve())
    except OSError as e:  # 工作目录被删掉时 cwd() 会抛
        logger.debug("取当前工作目录失败: %s", e)

    for start in starts:
        for cand in (start, *start.parents):
            if (cand / REPO_MARKER).is_file():
                root = str(cand)
                if root not in sys.path:
                    sys.path.insert(0, root)
                return


_ensure_repo_importable()

from backend.engine import analyst
from backend.engine.analyst import (
    _FAST_PROMPT_OUTPUT_SPEC,
    _FAST_PROMPT_PREAMBLE,
    build_fast_prompt,
)
# PROMPT_RULE 实际定义在 signal_history.py:406；analyst 只在
# analyze_stock_fast 内引用，不是 analyst 的模块属性。按实际位置导入。
from backend.engine.signal_history import PROMPT_RULE
from backend.scripts import ab_calibration as cal
from backend.scripts import ab_history_replay as replay

# 生产静态头的逐字节拼接。注意不含 _review_calibration() 的动态文本：
# 全量 prompt = PREAMBLE + PROMPT_RULE + calibration + OUTPUT_SPEC + payload。
FULL_HEAD = _FAST_PROMPT_PREAMBLE + PROMPT_RULE + _FAST_PROMPT_OUTPUT_SPEC

# ── 压缩版 preamble / 规则 ────────────────────────────────────────────
# 取舍：
# - 保留角色（A股/ETF 量化交易助手）与数据口径（只看输入 JSON）；
# - 保留三条「禁止编造」硬约束（财报 / 内幕 / 未来涨跌）与数据缺失降置信；
# - 保留买入/卖出阈值和「综合评分已含分歧，不要重复否决」——生产注释里
#   专门记录过这条：删掉它会让 510880 这种 0.607 的标的从持有变买入；
# - 规则段保留 action 三选一、confidence、三条以内理由、不编造数据；
# - 历史结论只保留「防止买入/卖出直接反转」这一核心，删掉展开解释；
# - 输出规格一个字节不动（JSON 键名/顺序/字数限制都靠它）。
COMPACT_PREAMBLE = (
    "你是A股/ETF量化交易助手。只依据输入JSON的技术/新闻数据判断，"
    "不得编造财报、内幕或未来涨跌；数据缺失时降置信并倾向持有。\n\n"
    "判断：技术评分>0.6且无重大利空→买入；<0.4或重大利空→卖出；其余持有；"
    "评分已含因子分歧，勿重复否决。\n\n"
)

COMPACT_RULE = (
    "输出规则：action 三选一，confidence 0~1 如实反映把握，理由≤3 条、简短；"
    "不得编造数据。历史结论仅用于防止买入/卖出直接反转：反转须写明哪个因子/"
    "消息/价位变了；持有/买入/卖出之间不算反转，越线照规则给结论。\n"
)

COMPACT_HEAD = COMPACT_PREAMBLE + COMPACT_RULE + _FAST_PROMPT_OUTPUT_SPEC


# ── 纯函数：prompt 派生 ───────────────────────────────────────────────

def build_variant(full_prompt: str, compact_head: str) -> str | None:
    """把 full prompt 的「前言 + 规则」换成 compact 头，其余字节原样保留。

    返回 ``None`` 表示这份 full prompt 不是 ``build_fast_prompt`` 产出的、
    或结构已变到无法可靠替换。调用方必须把它当不可用（退出码 2），不得静默
    返回 full —— 否则两臂相同，agreement 恒 100%，实验会得出「压缩无影响」的
    假结论。

    保留的边界（全部逐字节来自 ``full_prompt``）：

    - 校准段：``PROMPT_RULE`` 结束处到 ``_FAST_PROMPT_OUTPUT_SPEC`` 起点；
    - 输出规格：``_FAST_PROMPT_OUTPUT_SPEC`` 整段；
    - payload：从 ``输入JSON：`` 开始到结尾（含 ``{"代码": ...}`` 元信息和
      ``"技术综合评分"`` 之后的全部字段）。

    ``compact_head`` 若已经以输出规格结尾（``COMPACT_HEAD`` 就是），先剥掉
    再拼接，避免规格重复；若不含规格，则原样作为前缀、规格从 full prompt 取。
    """
    if not isinstance(full_prompt, str) or not full_prompt:
        return None
    if not isinstance(compact_head, str) or not compact_head:
        return None

    # 先定位 payload 的 JSON 开头，再在它之后找「技术综合评分」：校准段/理由
    # 文本里万一出现同样的字面量，也不会把锚点抢走。
    json_at = full_prompt.rfind(JSON_ANCHOR)
    if json_at < 0:
        return None
    marker_at = full_prompt.find(PAYLOAD_MARKER, json_at)
    if marker_at < 0:
        return None

    spec_at = full_prompt.rfind(_FAST_PROMPT_OUTPUT_SPEC, 0, json_at)
    if spec_at < 0:
        return None

    production_prefix = _FAST_PROMPT_PREAMBLE + PROMPT_RULE
    if not full_prompt.startswith(production_prefix):
        return None
    cal_start = len(production_prefix)
    if cal_start > spec_at:
        return None
    calibration = full_prompt[cal_start:spec_at]

    head = compact_head
    if head.endswith(_FAST_PROMPT_OUTPUT_SPEC):
        head = head[: -len(_FAST_PROMPT_OUTPUT_SPEC)]
    return head + calibration + _FAST_PROMPT_OUTPUT_SPEC + full_prompt[json_at:]


# ── 纯函数：样本提取 ──────────────────────────────────────────────────

def load_buy_points(path, *, limit: int | None = None,
                    codes: list[str] | None = None,
                    start: str = "", end: str = "") -> list[dict]:
    """从回测 orders 里取「买入」决策点：去重（code+date）后按日期排序。

    复用 ``ab_calibration.load_orders`` 做文件读取、买入过滤、code/date 归一
    （它已经处理 UTF-8 BOM、脏行、非法日期），这里只加本实验需要的三件事：

    1. 同一 ``(code, date)`` 只留第一条（回测导出偶尔重复成交）；
    2. 按 ``(date, code)`` 排序 —— ``load_orders`` 保的是文件顺序，而 A/B 的
       奇数/偶数点顺序必须稳定可复现；
    3. ``codes`` / ``start`` / ``end`` 过滤，``limit`` 在**排序和过滤之后**截断。

    一个点都不剩时抛 ``OrdersError``（而不是返回空列表）：让 CLI 以退出码 2
    明确失败，避免「跑完了，什么都没测」。
    """
    points = cal.load_orders(path, limit=None)

    seen: set[tuple[str, str]] = set()
    deduped: list[dict] = []
    for point in points:
        key = (point["code"], point["date"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(point)

    if codes:
        wanted = {cal.normalize_code(code) for code in codes}
        wanted.discard("")
        deduped = [point for point in deduped if point["code"] in wanted]

    start_day = cal.normalize_date(start) if start else ""
    end_day = cal.normalize_date(end) if end else ""
    if start and not start_day:
        raise cal.OrdersError(f"--start 不是合法日期: {start!r}")
    if end and not end_day:
        raise cal.OrdersError(f"--end 不是合法日期: {end!r}")
    if start_day:
        deduped = [point for point in deduped if point["date"] >= start_day]
    if end_day:
        deduped = [point for point in deduped if point["date"] <= end_day]

    deduped.sort(key=lambda point: (point["date"], point["code"]))

    if limit is not None:
        if not isinstance(limit, int) or limit < 1:
            raise cal.OrdersError(f"limit 必须是 >= 1 的整数，收到 {limit!r}")
        deduped = deduped[:limit]

    if not deduped:
        raise cal.OrdersError(
            f"orders 文件 {path} 在过滤后没有任何买入决策点"
            f"（codes={codes or '全部'}, start={start or '-'}, end={end or '-'}）")
    return deduped


# ── 取数（全部按 as-of 口径）──────────────────────────────────────────

# 历史新闻无法重建：分数写 None，prompt 会显示「未获取」。不要写 0.5 或 0.0——
# 前者会被模型当「中性偏正面」，后者是「极度偏空」，都不是「没有数据」。
NEWS_UNAVAILABLE = {"score": None, "summary": "", "headlines": []}


def _tech_for_point(code: str, instrument_type: str, day: str) -> tuple[dict, str]:
    """取当日技术面；失败返回中性占位并带错误文本（点仍然保留）。

    下面 10 行是 ``ab_calibration.run_point`` 里的 as-of 取数片段。那个函数把
    取数、拼 prompt、调模型绑在一起，且它派生的是「换校准段」的对照版，无法
    直接复用；这里只复制取数的最小片段，文件读取/归一/调用记账仍走 cal。
    """
    tech = {"score": 0.5, "summary": "", "signals": [],
            "evaluable": False, "data_gap": "bars"}
    try:
        from backend.engine.qbot_strategies import evaluate_symbol
        tech = evaluate_symbol(code, instrument_type, as_of_date=day) or tech
    except Exception as e:
        err = f"{type(e).__name__}: {e}"[:200]
        logger.warning("[%s %s] 技术面取数失败，按「无数据」中性处理: %s",
                       code, day, err)
        return tech, err
    return tech, ""


def _news_for_point(code: str, instrument_type: str, day: str,
                    *, today: str | None = None) -> tuple[dict, str]:
    """按 as-of 口径取新闻：历史日不调用实时接口，只给「未获取」占位。

    ``score_news_sentiment`` 只认「最近 N 天」，没有 as-of 参数。历史日调用
    它等于把今天的新闻泄漏给过去的决策，所以这里直接返回
    ``NEWS_UNAVAILABLE``。样本日 >= 今天时取实时新闻（对当天的巡检是合理的
    「现在」口径），失败也退回占位，绝不让一个点消失。
    """
    today = today or date.today().isoformat()
    if day < today:
        return dict(NEWS_UNAVAILABLE), "unavailable_historical"
    try:
        from backend.engine.news_sentiment import score_news_sentiment
        news = score_news_sentiment(code, instrument_type)
        if not isinstance(news, dict):
            raise TypeError(f"score_news_sentiment 返回 {type(news).__name__}")
        return news, "live"
    except Exception as e:
        logger.warning("[%s %s] 实时新闻取数失败，按「未获取」处理: %s",
                       code, day, e)
        return dict(NEWS_UNAVAILABLE), f"error:{type(e).__name__}"


def _history_for_point(code: str, day: str) -> tuple[list[dict], str]:
    """截至 ``day`` 之前的历史结论；复用 replay 的 as-of 过滤，失败返回空。"""
    try:
        return replay._history_as_of(code, day)
    except Exception as e:  # replay 内部大多已吞异常，这里只兜底
        logger.warning("[%s %s] 历史结论取数失败，按空历史处理: %s", code, day, e)
        return [], "unavailable"


# ── 单点执行 ──────────────────────────────────────────────────────────

def _empty_row(index: int, point: dict, calibration: str, error: str) -> dict:
    """构造一个「该点整体失败」的行，键与正常行保持一致，方便汇总/下游吃。"""
    return {
        "i": index,
        "date": point.get("date"),
        "code": point.get("code"),
        "name": point.get("name") or point.get("code"),
        "instrument_type": None,
        "chars_full": None,
        "chars_compact": None,
        "chars_delta": None,
        "head_chars_full": len(FULL_HEAD),
        "head_chars_compact": len(COMPACT_HEAD),
        "calibration_chars": len(calibration),
        "tech_score": None,
        "tech_evaluable": None,
        "tech_data_gap": "",
        "tech_error": "",
        "news_mode": "",
        "history_source": "",
        "history_n": 0,
        "order": "full_first" if index % 2 == 1 else "compact_first",
        "action_full": None,
        "action_compact": None,
        "conf_full": None,
        "conf_compact": None,
        "latency_ms_full": None,
        "latency_ms_compact": None,
        "model_full": "",
        "model_compact": "",
        "agreement": None,
        "action_change": None,
        "error": error[:300],
    }


def run_point(index: int, point: dict, *, calibration: str,
              llm_cfg: dict | None = None, dry_run: bool = False,
              today: str | None = None) -> dict:
    """跑一个决策点：as-of 取数 → 拼 full/compact → （可选）两臂各调一次。

    ``index`` 从 1 开始，只用来决定顺序（奇数 full 先）。找不到 payload 锚点
    （``build_variant`` 返回 None）时抛 ``cal.PromptShapeError``，由上层转成
    退出码 2 —— 这是工具前提失效，不能当单点失败继续跑。
    """
    code, day = point["code"], point["date"]
    instrument_type = cal.map_instrument_type(code)

    tech, tech_error = _tech_for_point(code, instrument_type, day)
    news, news_mode = _news_for_point(code, instrument_type, day, today=today)
    history, history_source = _history_for_point(code, day)

    full = build_fast_prompt(
        code=code, name=point.get("name") or code,
        instrument_type=instrument_type, analysis_date=day,
        price=point.get("price"), tech=tech, news=news, history=history,
        calibration=calibration, prompt_rule=PROMPT_RULE,
    )
    compact = build_variant(full, COMPACT_HEAD)
    if compact is None:
        raise cal.PromptShapeError(
            f"[{code} {day}] build_variant 返回 None：full prompt 里找不到 "
            f"{PAYLOAD_MARKER!r} / {JSON_ANCHOR!r} / 输出规格，或前导不是生产 "
            f"preamble+PROMPT_RULE；不能静默退回 full")

    row = {
        "i": index,
        "date": day,
        "code": code,
        "name": point.get("name") or code,
        "instrument_type": instrument_type,
        "chars_full": len(full),
        "chars_compact": len(compact),
        "chars_delta": len(compact) - len(full),
        "head_chars_full": len(FULL_HEAD),
        "head_chars_compact": len(COMPACT_HEAD),
        "calibration_chars": len(calibration or ""),
        "tech_score": (tech or {}).get("score"),
        "tech_evaluable": (tech or {}).get("evaluable"),
        "tech_data_gap": str((tech or {}).get("data_gap") or ""),
        "tech_error": tech_error,
        "news_mode": news_mode,
        "history_source": history_source,
        "history_n": len(history or []),
        "order": "full_first" if index % 2 == 1 else "compact_first",
        "action_full": None,
        "action_compact": None,
        "conf_full": None,
        "conf_compact": None,
        "latency_ms_full": None,
        "latency_ms_compact": None,
        "model_full": "",
        "model_compact": "",
        "agreement": None,
        "action_change": None,
        "error": "",
    }

    if row["tech_evaluable"] is False:
        logger.warning("[%s %s] 技术面不可用（data_gap=%s）：两臂都按中性处理，"
                       "该点的 agreement 不构成「压缩无影响」的证据",
                       code, day, row["tech_data_gap"] or "?")

    if dry_run:
        return row

    # 交替顺序：两版前缀高度相同，网关前缀缓存会让后一次偏快；固定「full 先」
    # 等于把缓存收益记到 compact 头上，凭空造出「compact 更快」。
    arms = [("full", full), ("compact", compact)]
    if index % 2 == 0:
        arms.reverse()

    results = {arm: cal._call_llm(prompt, llm_cfg) for arm, prompt in arms}
    for arm in ("full", "compact"):
        result = results[arm]
        row[f"action_{arm}"] = result["action"]
        row[f"conf_{arm}"] = result["conf"]
        row[f"latency_ms_{arm}"] = result["latency_ms"]
        row[f"model_{arm}"] = result["model"]

    action_full, action_compact = row["action_full"], row["action_compact"]
    row["agreement"] = (None if action_full is None or action_compact is None
                        else action_full == action_compact)
    row["action_change"] = (None if row["agreement"] is None
                            else not row["agreement"])
    row["error"] = " | ".join(part for part in (
        f"full: {results['full']['error']}" if results["full"]["error"] else "",
        f"compact: {results['compact']['error']}" if results["compact"]["error"] else "",
    ) if part)
    return row


# ── 汇总 ──────────────────────────────────────────────────────────────

def summarize(rows: list[dict]) -> dict:
    """算汇总。一致率只在「两臂都拿到决策」的点上算。

    除总一致率外另给 ``agree_pct_usable``：技术面不可用（``evaluable=False``）
    的点两臂都被迫按中性处理，agreement 恒 True，混进去会系统性抬高
    「压缩没有影响」的结论。

    字符数报三层，避免把「头压缩 44%」误读成「整份 prompt 省 44%」：

    - ``chars_full/compact``：整份 prompt（含校准段 + payload）；
    - ``head_chars_*``：静态 system 头（preamble + 规则 + 输出规格，不含动态
      校准段）—— 这是 40%~60% 压缩目标的口径；
    - ``preamble_rule_chars_*``：真正被替换的两段。
    """
    compared = [row for row in rows if row.get("agreement") is not None]
    agree = sum(1 for row in compared if row["agreement"])
    changes = sum(1 for row in compared if not row["agreement"])
    usable = [row for row in compared if row.get("tech_evaluable") is not False]
    agree_usable = sum(1 for row in usable if row["agreement"])

    chars_full = cal._avg(row.get("chars_full") for row in rows)
    chars_compact = cal._avg(row.get("chars_compact") for row in rows)
    if chars_full and chars_compact is not None:
        reduction_pct = round(100.0 * (1.0 - chars_compact / chars_full), 1)
    else:
        reduction_pct = None

    head_full = len(FULL_HEAD)
    head_compact = len(COMPACT_HEAD)
    pre_full = len(_FAST_PROMPT_PREAMBLE) + len(PROMPT_RULE)
    pre_compact = len(COMPACT_PREAMBLE) + len(COMPACT_RULE)

    return {
        "n": len(rows),
        "n_compared": len(compared),
        "agree": agree,
        "agree_pct": cal._pct(agree, len(compared)),
        "action_changes": changes,
        "chars_full": chars_full,
        "chars_compact": chars_compact,
        "reduction_pct": reduction_pct,
        "head_chars_full": head_full,
        "head_chars_compact": head_compact,
        "head_reduction_pct": round(100.0 * (1.0 - head_compact / head_full), 1),
        "preamble_rule_chars_full": pre_full,
        "preamble_rule_chars_compact": pre_compact,
        "preamble_rule_reduction_pct": round(100.0 * (1.0 - pre_compact / pre_full), 1),
        "latency_full": cal._avg(row.get("latency_ms_full") for row in rows),
        "latency_compact": cal._avg(row.get("latency_ms_compact") for row in rows),
        "avg_conf_full": cal._avg(row.get("conf_full") for row in rows),
        "avg_conf_compact": cal._avg(row.get("conf_compact") for row in rows),
        "conf_delta": _conf_delta(rows),
        "n_usable": len(usable),
        "agree_pct_usable": cal._pct(agree_usable, len(usable)),
        "n_no_data": sum(1 for row in rows if row.get("tech_evaluable") is False),
        "n_news_live": sum(1 for row in rows if row.get("news_mode") == "live"),
        "n_errors": sum(1 for row in rows if row.get("error")),
    }


def _conf_delta(rows: list[dict]) -> float | None:
    """compact − full 的平均置信度差（只统计两臂都有置信度的点）。"""
    diffs = [row["conf_compact"] - row["conf_full"] for row in rows
             if row.get("conf_full") is not None
             and row.get("conf_compact") is not None]
    return round(sum(diffs) / len(diffs), 4) if diffs else None


# ── 输出 ──────────────────────────────────────────────────────────────

def _fmt_arm(row: dict, arm: str) -> str:
    action = row.get(f"action_{arm}") or "-"
    conf = row.get(f"conf_{arm}")
    conf_text = "-" if conf is None else f"{conf:.2f}"
    return f"{action}/{conf_text}"


def _pct_change(before, after) -> str:
    if before is None or after is None or not before:
        return "-"
    return f"{100.0 * (after - before) / before:+.1f}%"


def _progress_line(row: dict) -> str:
    head = f"[{row['i']}] {row['code']} {row['date']} {row['instrument_type']}"
    if row.get("chars_full") is None:
        return f"{head} ERR {row.get('error') or '未知错误'}"

    chars = (f"prompt {row['chars_full']}->{row['chars_compact']} "
             f"({_pct_change(row['chars_full'], row['chars_compact'])}, "
             f"head {row['head_chars_full']}->{row['head_chars_compact']} "
             f"{_pct_change(row['head_chars_full'], row['head_chars_compact'])})")
    if row.get("action_full") is None and row.get("action_compact") is None \
            and row.get("latency_ms_full") is None:
        return f"{head} {chars}" + (" DRY-RUN" if row.get("dry_run") else "")

    same = row.get("agreement")
    same_text = "-" if same is None else ("same" if same else "DIFF")
    line = (f"{head} full={_fmt_arm(row, 'full')} "
            f"compact={_fmt_arm(row, 'compact')} {same_text} {chars} "
            f"lat={row['latency_ms_full']}/{row['latency_ms_compact']}ms")
    if row.get("error"):
        line += f" ERR {row['error']}"
    return line


def _print_summary(summary: dict) -> None:
    print(f"[summary] n={summary['n']} compared={summary['n_compared']} "
          f"agree={summary['agree']} ({summary['agree_pct']}%) "
          f"changes={summary['action_changes']} "
          f"usable_agree={summary['agree_pct_usable']}% "
          f"(n={summary['n_usable']})", file=sys.stderr, flush=True)
    print(f"          prompt {summary['chars_full']}->{summary['chars_compact']} "
          f"({summary['reduction_pct']}%) | "
          f"system_head {summary['head_chars_full']}->"
          f"{summary['head_chars_compact']} "
          f"({summary['head_reduction_pct']}%) | "
          f"preamble+rule {summary['preamble_rule_chars_full']}->"
          f"{summary['preamble_rule_chars_compact']} "
          f"({summary['preamble_rule_reduction_pct']}%)",
          file=sys.stderr, flush=True)
    print(f"          lat {summary['latency_full']}/{summary['latency_compact']}ms "
          f"conf {summary['avg_conf_full']}->{summary['avg_conf_compact']} "
          f"delta={summary['conf_delta']}", file=sys.stderr, flush=True)


# ── CLI ───────────────────────────────────────────────────────────────

class _Parser(argparse.ArgumentParser):
    """把 argparse 的 ``error()`` 变成异常，好让 ``main`` 返回 2 而不是退出。"""

    def error(self, message):  # noqa: D401 - argparse 钩子
        raise cal._CLIError(message)


def _build_parser() -> _Parser:
    parser = _Parser(
        prog="ab_system_prompt",
        description="A/B 测量：压缩快速分析 prompt 的 preamble+规则，是否改变模型决策。",
    )
    parser.add_argument("--orders", default=DEFAULT_ORDERS_PATH, metavar="PATH",
                        help=f"回测 orders 文件（默认 {DEFAULT_ORDERS_PATH}）；"
                             f"只取 action=买入，按 code+date 去重后按日期排序")
    parser.add_argument("--codes", default="", metavar="CODE[,CODE...]",
                        help="只跑这些代码（逗号分隔，可带 .SH/.SZ 后缀）")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, metavar="N",
                        help=f"最多跑几个买入点（默认 {DEFAULT_LIMIT}，排序+过滤后截断）")
    parser.add_argument("--start", default="", metavar="YYYY-MM-DD",
                        help="只取该日及之后的买点")
    parser.add_argument("--end", default="", metavar="YYYY-MM-DD",
                        help="只取该日及之前的买点")
    parser.add_argument("--dry-run", action="store_true",
                        help="只取数、拼两版 prompt、报字符数，不调模型")
    parser.add_argument("--json", dest="json_path", metavar="PATH",
                        help="把明细（rows + summary + 两版头）另存为 JSON")
    parser.add_argument("--quiet", action="store_true",
                        help="关掉 stderr 的进度与汇总（stdout 的 JSON 行照旧）")
    return parser


def _parse_codes(raw: str) -> list[str]:
    """``"600519, 510880.SH"`` → ``["600519", "510880"]``；有空项就报错。"""
    text = str(raw or "").strip()
    if not text:
        return []
    codes: list[str] = []
    for part in text.split(","):
        code = cal.normalize_code(part)
        if not code:
            raise cal._CLIError(f"--codes 里有无法识别的代码: {part!r}")
        codes.append(code)
    return codes


def _parse_day(raw: str, flag: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    day = cal.normalize_date(text)
    if not day:
        raise cal._CLIError(f"{flag} 不是合法日期: {raw!r}")
    return day


def _parse_args(argv) -> argparse.Namespace:
    ns = _build_parser().parse_args(sys.argv[1:] if argv is None else list(argv))
    if ns.limit is None or ns.limit < 1:
        raise cal._CLIError(f"--limit 必须 >= 1，收到 {ns.limit}")
    ns.codes_list = _parse_codes(ns.codes)
    ns.start_day = _parse_day(ns.start, "--start")
    ns.end_day = _parse_day(ns.end, "--end")
    if ns.start_day and ns.end_day and ns.start_day > ns.end_day:
        raise cal._CLIError(
            f"--start {ns.start_day} 晚于 --end {ns.end_day}")
    return ns


def _collect_rows(rows: list[dict], points: list[dict], *, calibration: str,
                  llm_cfg, dry_run: bool, quiet: bool, today: str) -> int | None:
    """跑完所有点，结果追加进 ``rows``；prompt 结构失效时返回退出码 2。"""
    for index, point in enumerate(points, 1):
        try:
            row = run_point(index, point, calibration=calibration,
                            llm_cfg=llm_cfg, dry_run=dry_run, today=today)
        except cal.PromptShapeError as e:
            # prompt 结构变了 = 这个工具的前提没了，继续跑只会得到假的 100%。
            print(f"[fatal] {point['code']} {point['date']}: {e}", file=sys.stderr)
            return 2
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            logger.error("[%s %s] 该点失败: %s", point["code"], point["date"], err)
            row = _empty_row(index, point, calibration, err)
        row.setdefault("dry_run", bool(dry_run))
        rows.append(row)
        if not quiet:
            print(_progress_line(row), file=sys.stderr, flush=True)
        print(json.dumps(row, ensure_ascii=False), flush=True)
    return None


def main(argv=None) -> int:
    cal._force_utf8_output()
    try:
        args = _parse_args(argv)
    except cal._CLIError as e:
        print(f"[fatal] {e}", file=sys.stderr)
        print(_build_parser().format_usage().rstrip(), file=sys.stderr)
        return 2

    logging.basicConfig(
        level=logging.ERROR if args.quiet else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s")

    try:
        points = load_buy_points(
            args.orders, limit=args.limit, codes=args.codes_list,
            start=args.start_day, end=args.end_day)
    except cal.OrdersError as e:
        print(f"[fatal] {e}", file=sys.stderr)
        return 2

    # 校准段是全站当前复盘统计，与决策点日期无关（signal_review 没有按日期
    # 回溯的接口）。所有点共用同一段文本 —— 被测的是「压缩后的头在不在」，
    # 校准段是两臂共用的常量，不参与 A/B 差值。
    calibration = analyst._review_calibration() or ""
    if not calibration:
        print("[warn] _review_calibration() 返回空串：full 版没有校准段；"
              "两臂仍只差 compressed head，但回放与生产 prompt 少一段",
              file=sys.stderr)

    llm_cfg = None
    restore_usage = None
    if not args.dry_run:
        from backend.config import get_llm_config
        llm_cfg = get_llm_config()
        analyst._set_env(llm_cfg)   # 生产里紧挨着 _invoke_quick_llm 调，保持一致
        restore_usage = cal._tag_usage_scene(analyst)

    if not args.quiet:
        print(f"[info] orders={Path(args.orders)} points={len(points)} "
              f"dry_run={bool(args.dry_run)} "
              f"calibration_chars={len(calibration)} "
              f"head {len(FULL_HEAD)}->{len(COMPACT_HEAD)} "
              f"({round(100.0 * (1 - len(COMPACT_HEAD) / len(FULL_HEAD)), 1)}%)",
              file=sys.stderr)
        if not args.dry_run:
            print(f"[info] provider={llm_cfg.get('provider')} "
                  f"quick_model={llm_cfg.get('quick_model')}", file=sys.stderr)

    today = date.today().isoformat()
    rows: list[dict] = []
    try:
        exit_code = _collect_rows(rows, points, calibration=calibration,
                                  llm_cfg=llm_cfg, dry_run=args.dry_run,
                                  quiet=args.quiet, today=today)
        if exit_code is not None:
            return exit_code
    finally:
        if restore_usage is not None:
            restore_usage()

    summary = summarize(rows)
    print(json.dumps(summary, ensure_ascii=False), flush=True)

    if not args.quiet:
        _print_summary(summary)
        if summary["n_no_data"]:
            print(f"[warn] {summary['n_no_data']}/{summary['n']} 个点技术面不可用"
                  f"（data_gap），两臂都按中性处理，不算证据；可用点一致率 "
                  f"{summary['agree_pct_usable']}% (n={summary['n_usable']})",
                  file=sys.stderr, flush=True)
        if summary["n_compared"] and summary["n_news_live"] < summary["n"]:
            print(f"[info] {summary['n'] - summary['n_news_live']}/{summary['n']} "
                  f"个历史点没有 as-of 新闻（score=None），两臂一致；"
                  f"这不是「新闻无关」，是历史新闻无法重建",
                  file=sys.stderr, flush=True)

    if args.json_path:
        payload = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "orders": str(Path(args.orders).resolve()),
            "limit": args.limit,
            "codes": args.codes_list,
            "start": args.start_day,
            "end": args.end_day,
            "dry_run": bool(args.dry_run),
            "provider": (llm_cfg or {}).get("provider"),
            "quick_model": (llm_cfg or {}).get("quick_model"),
            "full_head_chars": len(FULL_HEAD),
            "compact_head_chars": len(COMPACT_HEAD),
            "full_head": FULL_HEAD,
            "compact_head": COMPACT_HEAD,
            "calibration_source": "signal_review.current (not as-of)",
            "calibration_chars": len(calibration),
            "calibration_text": calibration,
            "rows": rows,
            "summary": summary,
        }
        try:
            written = cal._write_json(args.json_path, payload)
        except OSError as e:
            print(f"[fatal] 写不了 {args.json_path}: {e}", file=sys.stderr)
            return 2
        if not args.quiet:
            print(f"[info] 明细写入 {written}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    sys.exit(main())
