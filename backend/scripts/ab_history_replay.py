"""按真实回测成交回放 A/B：prompt 里的「历史结论」段到底值不值得留。

背景
----
``ab_prompt_history.py`` 回答的是「清空 history 会不会改变**今天**的结论」，
但它用「当前行情 + 当前历史」拼 prompt，回放不了历史决策：2024-05-06 的买点，
看到的是 2026 年的因子和今天才有的历史结论。本脚本改成按回测成交逐点重放。

做法
----
输入一份 orders JSON（回测结果里的 ``orders`` 列表，或含 ``orders`` 键的对象），
每个**买/卖**点都用**当日**的行情/因子、截至**当日之前**的历史结论重拼 prompt：

    bars   = _fetch_daily_bars(code, instrument_type, as_of_date=date)
    tech   = evaluate_symbol(code, instrument_type, as_of_date=date)
    news   = {"score": 0.0, "headlines": []}        # 两版完全一致，不混新闻噪声
    hist   = _history_as_of(code, date)              # 只取 created_at < date 的结论

同一份 ``tech`` / ``news`` / ``price`` / ``calibration`` 只改 ``history`` 造两份
prompt：``p_full``（截至当日的历史）与 ``p_bare``（``history=[]``），各调一次
``analyst._invoke_quick_llm``，逐点比对 action / confidence / 延迟 / 字符数。

历史结论为什么不用 signal_history.for_prompt
-------------------------------------------
``signal_history.recent()`` 的时间基准是 ``datetime.now()``，还会按「距今天数」
过滤 —— 回放 2024 年的点会拿到 2026 年的结论，是彻头彻尾的未来泄漏。当前
``signal_history`` 没有 as-of 参数（signal_history.py:42-76），所以这里：

1. 先探测 ``for_prompt`` 是否新增了 ``before`` / ``as_of`` 形参，有就直接用；
2. 否则退回 ``storage.list_signals(stock_code=...)``，自己按
   ``created_at[:10] < as_of_date`` 过滤（当日结论也不取：那是当天收盘/盘后
   才产生的，盘前决策看不到），再套用 ``_is_analysis`` 与 15 天时效；
3. 存储不可用就返回空历史，并把来源写进报告 —— 绝不退回「今天的历史」。

口径与遗留风险
--------------
- 只有能成对拿到决策的点进一致率；``evaluable=False`` 或 K 线 < 35 根直接跳过。
- ``ms_*`` 只统计**拿到决策**那一次调用的墙钟耗时；失败那次的耗时不可比。
- ``chars_*`` = ``len(prompt)``。bare 版仍保留 ``"历史结论": []`` 这个键。
- 同一时点的两次调用交替顺序（奇数点 full 先、偶数点 bare 先）：两份 prompt
  前缀相同，网关前缀缓存会让后一次偏快，固定顺序等于把缓存收益记给 bare。
- ``_review_calibration()`` 用的是**当前**复盘战绩，不是 as-of 战绩：它是两版
  共用的常量，不会扭曲 A/B 差值，但严格说回放 prompt 里带了一点未来信息。
- 行情/因子走 ``_fetch_daily_bars`` 与 ``evaluate_symbol``，可能读本地库或
  （库没覆盖时）联网补 K 线；**新闻一次都不取**，固定中性占位。
- 历史为空时两份 prompt 完全相同、``same_action`` 恒为 True，会抬高一致率；
  汇总里单列 ``nonempty_history`` 去掉这些点，stdout 也会提示。

跑法
----
    python backend/scripts/ab_history_replay.py --orders orders.json
    python backend/scripts/ab_history_replay.py --orders orders.json --limit 5 \
        --out /tmp/ab_history_replay.json

``--orders`` 必填；``--limit`` 只回放前 N 个买/卖点（调试用）；``--out`` 默认
``/tmp/ab_history_replay.json``（Windows 上自动落到系统临时目录）。参数/文件
错误返回 2；模型调用失败不中断循环，计入 ``failed``，只是该点不进一致率。
"""
from __future__ import annotations

import argparse
import inspect
import json
import logging
import math
import os
import sys
import tempfile
import time
import unicodedata
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Optional

DEFAULT_OUT = "/tmp/ab_history_replay.json"
REPO_MARKER = Path("backend") / "engine" / "analyst.py"

# 至少 35 根 K 线才算得过因子（qbot_strategies._evaluate_symbol_uncached）
MIN_BARS = 35
# 与 signal_history 的 prompt 口径对齐：最多 5 条、超过 15 天的不看
HISTORY_LOOKBACK = 5
HISTORY_MAX_AGE_DAYS = 15
# 一次取多少条信号用于 as-of 过滤（storage.list_signals 没有日期条件）
HISTORY_ROW_LIMIT = 5000
SAMPLE_LIMIT = 20

# 两版 prompt 必须完全一致：固定中性新闻，连 summary 都不给，避免 A/B 混入噪声
NEWS_NEUTRAL = {"score": 0.0, "headlines": []}

# token_usage 的场景名；_invoke_quick_llm 目前没有 scene 形参，见 _tag_usage_scene
USAGE_SCENE = "ab_replay"

BUY_WORDS = {"买入", "买", "buy", "b", "long", "open"}
SELL_WORDS = {"卖出", "卖", "sell", "s", "short", "close"}
HOLD_WORDS = {"持有", "hold", "h", "观望", "wait"}

logger = logging.getLogger("ab_history_replay")

# 同一标的的信号行只查一次库，再按不同 as_of 日期过滤（回放几十个点也不重复查）
_HISTORY_ROWS_CACHE: dict[str, Optional[list[dict]]] = {}
_HISTORY_TRUNCATION_WARNED: set[str] = set()


class OrdersError(ValueError):
    """orders 文件读不了 / 不是合法 JSON / 顶层结构不对。"""


class _CliError(Exception):
    """argparse 的参数错误（转成返回码 2，而不是 SystemExit）。"""


class _Skip(Exception):
    """单个回放点不满足回放条件，跳过并计数。"""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail


class _ArgumentParser(argparse.ArgumentParser):
    """把 argparse 的 ``error()`` 变成可捕获异常，让 ``main()`` 能返回 2。"""

    def error(self, message):  # noqa: D401 - argparse 的接口
        raise _CliError(message)


# ── 环境准备 ──────────────────────────────────────────────────────────

def _force_utf8_output() -> None:
    """Windows 控制台默认 GBK：不切编码，打中文表格会崩/乱码。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def _bootstrap_repo_root() -> Path:
    """把仓库根塞进 ``sys.path[0]``，让脚本从任意目录用绝对路径也能跑。

    起点：脚本自身位置优先（本地 ``python backend/scripts/xxx.py`` 命中），
    其次当前工作目录（容器里脚本被拷到 ``/tmp`` 时命中 ``/app``）。都找不到
    就抛错 —— 静默降级成 ImportError 更难查。
    """
    starts = [Path(__file__).resolve().parent]
    try:
        starts.append(Path.cwd().resolve())
    except OSError as e:  # 工作目录被删掉时 cwd() 会抛
        logger.debug("取当前工作目录失败: %s", e)

    seen: list[Path] = []
    for start in starts:
        for cand in (start, *start.parents):
            if cand in seen:
                continue
            seen.append(cand)
            if (cand / REPO_MARKER).is_file():
                root = str(cand)
                if root not in sys.path:
                    sys.path.insert(0, root)
                return cand
    raise RuntimeError(
        "找不到仓库根（需要包含 backend/engine/analyst.py）："
        + ", ".join(str(p) for p in seen[:10])
        + "；容器里请确认 PYTHONPATH 含 /app"
    )


def _analyst():
    """延迟导入 analyst（模块顶层不 import backend，测试才能独立加载本文件）。"""
    from backend.engine import analyst
    return analyst


def _prompt_rule() -> str:
    from backend.engine.signal_history import PROMPT_RULE
    return PROMPT_RULE


def _calibration() -> str:
    """复盘校准文本：整轮回放只取一次，两版共用（见模块 docstring 的遗留风险）。"""
    try:
        from backend.engine.analyst import _review_calibration
        return _review_calibration() or ""
    except Exception as e:
        logger.warning("取复盘校准文本失败（按空串处理）: %s", e)
        return ""


def _reset_caches() -> None:
    """清空历史结论的行缓存，测试之间不互相污染。"""
    _HISTORY_ROWS_CACHE.clear()
    _HISTORY_TRUNCATION_WARNED.clear()


# ── orders 解析 ───────────────────────────────────────────────────────

def load_orders(path) -> list:
    """读 orders JSON：顶层是数组，或含 ``orders`` 数组的对象。

    返回原始列表（逐项校验交给 ``_normalize_points``）；结构不对一律抛
    ``OrdersError``，由 ``main`` 转成返回码 2。
    """
    file_path = Path(path)
    try:
        # utf-8-sig：容忍 Windows 工具导出 JSON 时带的 BOM
        raw = file_path.read_text(encoding="utf-8-sig")
    except OSError as e:
        raise OrdersError(f"读不了 orders 文件 {file_path}: {e}") from e
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise OrdersError(f"{file_path} 不是合法 JSON: {e}") from e

    if isinstance(data, dict):
        if "orders" not in data:
            raise OrdersError(
                f"{file_path} 是对象但没有 orders 键（顶层键: "
                f"{', '.join(sorted(str(k) for k in data)[:8])}）")
        data = data["orders"]
    if not isinstance(data, list):
        raise OrdersError(
            f"{file_path} 的 orders 必须是数组，实际是 {type(data).__name__}")
    return data


def _normalize_date(raw) -> Optional[str]:
    """接受 ``2024-05-06`` / ``20240506`` / date / datetime，统一成 YYYY-MM-DD。"""
    if isinstance(raw, datetime):
        return raw.date().isoformat()
    if isinstance(raw, date):
        return raw.isoformat()
    text = str(raw or "").strip()[:10].replace("/", "-")
    if len(text) == 8 and text.isdigit():
        text = f"{text[:4]}-{text[4:6]}-{text[6:]}"
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return None
    return text


def _normalize_code(raw) -> Optional[str]:
    """``600519.SH`` / ``600519`` → ``600519``；认不出的返回 None。

    只接受 A 股/ETF 的 6 位代码（JSON 里写成整数丢了前导零的，1–3 位也补零）。
    4–5 位的多半是港股（如 ``00700.HK``）：本脚本没带市场类型，补成 6 位会取到
    另一只票的行情，宁可当坏项跳过。
    """
    text = str(raw or "").strip().upper()
    if not text:
        return None
    text = text.split(".")[0].strip()
    if not text.isdigit():
        return None
    if len(text) > 6 or len(text) in (4, 5):
        return None
    return text.zfill(6)


def _normalize_action(raw) -> Optional[str]:
    """买入/卖出归一成中文；持有或认不出的返回 None。"""
    text = str(raw or "").strip()
    key = text.lower()
    if text in BUY_WORDS or key in BUY_WORDS:
        return "买入"
    if text in SELL_WORDS or key in SELL_WORDS:
        return "卖出"
    return None


def _safe_price(raw) -> Optional[float]:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def _normalize_points(orders: list) -> tuple[list[dict], dict[str, int], list[dict]]:
    """只保留买/卖点，返回 (points, skipped_counts, skipped_samples)。

    坏项不抛错：回测 orders 里混进一条脏数据不该让整轮回放失败，跳过并计数，
    报告里能看到原因。
    """
    points: list[dict] = []
    skipped: dict[str, int] = {}
    samples: list[dict] = []

    def _bump(reason: str, item, detail: str = "") -> None:
        skipped[reason] = skipped.get(reason, 0) + 1
        if len(samples) < SAMPLE_LIMIT:
            sample = {"reason": reason}
            if isinstance(item, dict):
                sample["date"] = item.get("date") or item.get("trade_date")
                sample["code"] = item.get("code") or item.get("stock_code")
                sample["action"] = item.get("action") or item.get("side")
            if detail:
                sample["detail"] = detail[:200]
            samples.append(sample)

    for item in orders:
        if not isinstance(item, dict):
            _bump("bad_order", item, f"不是对象: {type(item).__name__}")
            continue
        as_of = _normalize_date(item.get("date") or item.get("trade_date"))
        code = _normalize_code(item.get("code") or item.get("stock_code"))
        if as_of is None:
            _bump("bad_date", item)
            continue
        if code is None:
            _bump("bad_code", item)
            continue
        raw_action = item.get("action") or item.get("side")
        action = _normalize_action(raw_action)
        if action is None:
            if str(raw_action or "").strip().lower() in HOLD_WORDS:
                _bump("hold", item, str(raw_action))
            else:
                _bump("bad_action", item, str(raw_action))
            continue
        points.append({
            "date": as_of,
            "code": code,
            "action": action,
            "price": _safe_price(item.get("price")),
            "name": str(item.get("name") or ""),
        })
    return points, skipped, samples


# ── 类型判定 ──────────────────────────────────────────────────────────

def _detect_type(code: str) -> str:
    """按代码前缀判定标的类型，与 ``routes._detect_type`` 同口径。

    只做前缀判断、不调 ``screener._classify_etf``（那一步需要名称，还会读
    缓存/库）：宽基/策略/行业三种 ETF 在取数与因子链路里走的是同一条路
    （``_fetch_daily_bars`` 的 ETF 分支 + ``etf_share_signal``），细分不影响
    回放。``ab_prompt_history.py`` 直接写死 ``"stock"``；这里至少不会把 ETF
    当个股去取数。
    """
    text = str(code or "").strip().upper()
    if text.endswith(".HK"):
        return "hk"
    pure = text.split(".")[0].zfill(6)
    if len(pure) != 6 or not pure.isdigit():
        return "stock"
    if pure[:2] in ("11", "12"):
        return "bond_convert"
    # 延迟 import：本脚本允许从 backend/scripts 直接运行，仓库根要等
    # _bootstrap_repo_root() 才进 sys.path，模块顶层不能 import backend。
    from backend.engine import instrument_kind
    if instrument_kind.is_etf_code(pure):
        return "etf_sector"
    return "stock"


# ── 取数：全部按 as_of_date ───────────────────────────────────────────

def _fetch_bars(code: str, instrument_type: str, as_of_date: str):
    """取截至 as_of_date 的日线（库里有就优先吃库，没有才联网补）。"""
    from backend.engine.qbot_strategies import _fetch_daily_bars
    return _fetch_daily_bars(code, instrument_type, as_of_date=as_of_date)


def _evaluate(code: str, instrument_type: str, as_of_date: str) -> dict:
    """按 as_of_date 算八因子（带 TTL 缓存，同一标的×日期只算一次）。"""
    from backend.engine.qbot_strategies import evaluate_symbol
    return evaluate_symbol(code, instrument_type, as_of_date=as_of_date)


def _load_signal_rows(code: str) -> Optional[list[dict]]:
    """该标的的历次信号（新→旧），每个进程只查一次；失败返回 None。

    注意区分「查到了 0 条」（返回 []）与「查不了」（返回 None）：前者是真空历
    史，后者要在报告里写 ``unavailable``，不能假装没有历史。
    """
    if code in _HISTORY_ROWS_CACHE:
        return _HISTORY_ROWS_CACHE[code]
    try:
        from backend import storage
        rows = storage.list_signals(limit=HISTORY_ROW_LIMIT,
                                    stock_code=str(code).zfill(6))
    except Exception as e:
        logger.warning("[%s] 读历史结论失败（本次按空历史处理）: %s", code, e)
        _HISTORY_ROWS_CACHE[code] = None
        return None
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    if len(rows) >= HISTORY_ROW_LIMIT and code not in _HISTORY_TRUNCATION_WARNED:
        _HISTORY_TRUNCATION_WARNED.add(code)
        logger.warning("[%s] 信号表只取到 %d 条（达到上限），更早的历史可能取不到",
                       code, HISTORY_ROW_LIMIT)
    _HISTORY_ROWS_CACHE[code] = rows
    return rows


def _history_as_of(code: str, as_of_date: str) -> tuple[list[dict], str]:
    """截至 ``as_of_date`` **之前**的历史结论，新→旧，最多 LOOKBACK 条。

    返回值第二项是来源标记（写进报告，方便解释「这个点为什么没区分度」）：

    - ``for_prompt(before=)`` / ``for_prompt(as_of=)``：上游已支持 as-of；
    - ``storage_asof``：按 ``created_at < 当日`` 过滤出来的真实历史；
    - ``empty``：过滤后没有可用记录（新标的 / 库太新 / 全都超 15 天）；
    - ``unavailable``：存储不可用 —— 报告里必须显式说明，不能假装「没有历史」。
    """
    try:
        from backend.engine import signal_history
    except Exception as e:
        logger.warning("[%s] 导入 signal_history 失败: %s", code, e)
        return [], "unavailable"

    # 1) 上游将来若给 for_prompt 加了 as-of 形参，优先用（不猜 now）。
    for_prompt = getattr(signal_history, "for_prompt", None)
    if callable(for_prompt):
        try:
            params = inspect.signature(for_prompt).parameters
        except (TypeError, ValueError):
            params = {}
        for kw in ("before", "as_of"):
            if kw in params:
                try:
                    items = list(for_prompt(code, **{kw: as_of_date}) or [])
                except Exception as e:
                    logger.warning("[%s] for_prompt(%s=) 失败: %s", code, kw, e)
                    break
                return items[:HISTORY_LOOKBACK], f"for_prompt({kw}=)"

    # 2) 当前实现没有 as-of：自己按日期过滤，绝不用 signal_history.recent()。
    rows = _load_signal_rows(code)
    if rows is None:
        return [], "unavailable"
    if not rows:
        return [], "empty"
    try:
        as_of_day = datetime.strptime(as_of_date, "%Y-%m-%d").date()
    except ValueError:
        return [], "empty"

    is_analysis = getattr(signal_history, "_is_analysis", None)
    out: list[dict] = []
    for row in rows:  # list_signals 是 id DESC，近似 created_at 新→旧
        ts = str(row.get("created_at") or "")[:19]
        try:
            created = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        # 当日及以后一律不看：当日的结论是盘后产物，盘前决策不可能看到它。
        if created.date() >= as_of_day:
            continue
        if (as_of_day - created.date()).days > HISTORY_MAX_AGE_DAYS:
            continue
        if callable(is_analysis) and not is_analysis(row.get("reasoning")):
            continue
        out.append({
            "时间": ts[:16],
            "结论": str(row.get("action") or ""),
            "置信": row.get("confidence"),
            "理由": str(row.get("reasoning") or "")[:80],
        })
        if len(out) >= HISTORY_LOOKBACK:
            break
    return out, ("storage_asof" if out else "empty")


def _collect_inputs(*, point: dict, instrument_type: str) -> dict:
    """取一个点的当日行情/因子；数据不足抛 ``_Skip``，不参与一致率。"""
    code, as_of = point["code"], point["date"]
    try:
        bars = _fetch_bars(code, instrument_type, as_of)
    except Exception as e:
        raise _Skip("bars_error", f"{type(e).__name__}: {e}") from e
    if bars is None or len(bars) < MIN_BARS:
        raise _Skip("bars_lt_35", f"bars={0 if bars is None else len(bars)}")

    try:
        tech = _evaluate(code, instrument_type, as_of)
    except Exception as e:
        raise _Skip("factor_error", f"{type(e).__name__}: {e}") from e
    if not isinstance(tech, dict):
        raise _Skip("factor_error", "evaluate_symbol 返回非 dict")
    # 只有显式 False 才算「没数据」：旧返回值没有 evaluable 键按可评兼容
    if tech.get("evaluable", True) is False:
        raise _Skip("unevaluable", str(tech.get("data_gap") or ""))

    price = point.get("price")
    if price is None:
        try:
            price = round(float(bars["close"].iloc[-1]), 4)
        except Exception as e:
            logger.debug("[%s] 从 K 线取现价失败: %s", code, e)
            price = None
    return {"instrument_type": instrument_type, "price": price,
            "tech": tech, "news": dict(NEWS_NEUTRAL)}


def _build_prompts(*, point: dict, inputs: dict, history: list,
                   calibration: str, prompt_rule: str,
                   analyst_module) -> tuple[str, str]:
    """同一份输入，只改 history 造 full/bare 两份 prompt。"""
    common = {
        "code": point["code"],
        "name": point.get("name") or "",
        "instrument_type": inputs["instrument_type"],
        "analysis_date": point["date"],
        "price": inputs["price"],
        "tech": inputs["tech"],
        "news": inputs["news"],
        "calibration": calibration,
        "prompt_rule": prompt_rule,
    }
    full = analyst_module.build_fast_prompt(history=history, **common)
    bare = analyst_module.build_fast_prompt(history=[], **common)
    return full, bare


# ── 调用与结果整理 ────────────────────────────────────────────────────

def _call_llm(prompt: str, llm_cfg: dict,
              prompt_sections: Optional[dict]
              ) -> tuple[Optional[dict], Optional[float], str, str]:
    """调一次 ``_invoke_quick_llm``，返回 (决策|None, 成功耗时 ms|None, 错误, 模型)。

    耗时只在拿到决策时返回：超时失败会跑满一个超时周期，把它算进均值等于让
    「模型不可用」伪装成「这个 prompt 慢」。内部重试（主模型 2 次 + 第二模型）
    的耗时都计在这一次里，与生产口径一致。
    """
    from backend.engine.analyst import _invoke_quick_llm

    t0 = time.perf_counter()
    try:
        decision, used_model, err = _invoke_quick_llm(
            prompt, llm_cfg, prompt_sections)
    except Exception as e:  # 兜底：_invoke_quick_llm 自己吞异常，这里防记账炸
        return None, None, f"{type(e).__name__}: {e}"[:200], ""
    used_model = str(used_model or "")
    if not isinstance(decision, dict):
        return None, None, str(err or "未知错误")[:200], used_model
    return decision, (time.perf_counter() - t0) * 1000.0, "", used_model


def _action(decision: Optional[dict]) -> Optional[str]:
    if not isinstance(decision, dict):
        return None
    action = decision.get("action")
    return str(action) if action else None


def _conf(decision: Optional[dict]) -> Optional[float]:
    """生产口径的置信度：``_clamp01(confidence, 0.5)``（analyst.py:1112）。"""
    if not isinstance(decision, dict):
        return None
    from backend.engine.analyst import _clamp01
    return round(_clamp01(decision.get("confidence"), 0.5), 4)


def _row(*, point: dict, dec_full: Optional[dict], ms_full: Optional[float],
         dec_bare: Optional[dict], ms_bare: Optional[float],
         chars_full: Optional[int], chars_bare: Optional[int],
         hist_n: int, order: str, error: str = "") -> dict:
    """拼一行输出。键与顺序固定，方便 ``jq`` / pandas 直接吃。"""
    action_full, action_bare = _action(dec_full), _action(dec_bare)
    row = {
        "code": point["code"],
        "date": point["date"],
        "action_full": action_full,
        "action_bare": action_bare,
        "conf_full": _conf(dec_full),
        "conf_bare": _conf(dec_bare),
        "ms_full": None if ms_full is None else round(ms_full, 1),
        "ms_bare": None if ms_bare is None else round(ms_bare, 1),
        "chars_full": chars_full,
        "chars_bare": chars_bare,
        "order_action": point["action"],
        "hist_n": hist_n,
        "same_action": (None if action_full is None or action_bare is None
                        else action_full == action_bare),
        "order": order,
    }
    if error:
        row["error"] = error[:300]
    return row


def _avg(values, ndigits: int = 1) -> Optional[float]:
    vals = [float(v) for v in values if v is not None]
    return round(sum(vals) / len(vals), ndigits) if vals else None


def _summarize(rows: list[dict]) -> dict:
    """一致率只在「两次都拿到决策」的点上算；均值只统计有值的字段。"""
    pairs = [r for r in rows if r.get("same_action") is not None]
    same = sum(1 for r in pairs if r["same_action"])
    flips = sum(1 for r in pairs
                if {r.get("action_full"), r.get("action_bare")} == {"买入", "卖出"})
    # history 为空的点两份 prompt 一模一样，same_action 恒 True，会抬高一致率
    with_hist = [r for r in pairs if r.get("hist_n")]
    wsame = sum(1 for r in with_hist if r["same_action"])
    return {
        "n": len(pairs),
        "same_action": same,
        "same_action_rate": round(same / len(pairs), 4) if pairs else None,
        "mismatch": len(pairs) - same,
        "buy_sell_flip": flips,
        "avg_ms_full": _avg(r.get("ms_full") for r in pairs),
        "avg_ms_bare": _avg(r.get("ms_bare") for r in pairs),
        "avg_chars_full": _avg(r.get("chars_full") for r in pairs),
        "avg_chars_bare": _avg(r.get("chars_bare") for r in pairs),
        "nonempty_history": {
            "n": len(with_hist),
            "same_action": wsame,
            "same_action_rate": (round(wsame / len(with_hist), 4)
                                 if with_hist else None),
        },
        "failed_pairs": len(rows) - len(pairs),
    }


def _probe_sections(analyst_module, prompt: str) -> Optional[dict]:
    """段落体积（只用于用量台账与报告），拿不到就返回 None。"""
    try:
        return analyst_module.fast_prompt_sections(prompt)
    except Exception as e:  # pragma: no cover - 纯旁路
        logger.debug("分段体积计算失败: %s", e)
        return None


def run_replay(points: list[dict], llm_cfg: dict, *,
               limit: Optional[int] = None,
               calibration: Optional[str] = None,
               analyst_module=None,
               progress: Optional[Callable[..., None]] = None) -> dict:
    """逐点回放 full/bare 两版 prompt，返回 rows/summary/跳过统计。

    与 ``main`` 分开是为了能离线测试：测试里 patch ``_fetch_bars`` /
    ``_evaluate`` / ``_history_as_of`` / ``_invoke_quick_llm`` 即可，不碰网络。
    """
    _reset_caches()
    module = analyst_module or _analyst()
    calibration = _calibration() if calibration is None else calibration
    prompt_rule = _prompt_rule()
    selected = list(points if limit is None else points[:limit])

    rows: list[dict] = []
    skipped: dict[str, int] = {}
    skipped_samples: list[dict] = []
    history_sources: dict[str, int] = {}
    failed = 0
    build_failed = 0

    def _skip(reason: str, point: dict, detail: str = "") -> None:
        skipped[reason] = skipped.get(reason, 0) + 1
        if len(skipped_samples) < SAMPLE_LIMIT:
            sample = {"reason": reason, "code": point.get("code"),
                      "date": point.get("date")}
            if detail:
                sample["detail"] = detail[:200]
            skipped_samples.append(sample)

    for idx, point in enumerate(selected, 1):
        source = ""
        try:
            instrument_type = _detect_type(point["code"])
            inputs = _collect_inputs(point=point,
                                     instrument_type=instrument_type)
            history, source = _history_as_of(point["code"], point["date"])
            history_sources[source] = history_sources.get(source, 0) + 1
            p_full, p_bare = _build_prompts(
                point=point, inputs=inputs, history=history,
                calibration=calibration, prompt_rule=prompt_rule,
                analyst_module=module)
        except _Skip as e:
            _skip(e.reason, point, e.detail)
            continue
        except Exception as e:
            # 单点构造失败不能拖垮整轮：记一行 error，明确不进一致率
            build_failed += 1
            err = f"构造 prompt 失败: {type(e).__name__}: {e}"
            logger.error("[%s@%s] %s", point["code"], point["date"], err)
            rows.append(_row(point=point, dec_full=None, ms_full=None,
                             dec_bare=None, ms_bare=None, chars_full=None,
                             chars_bare=None, hist_n=0, order="-", error=err))
            if progress:
                progress(index=idx, total=len(selected), point=point,
                         row=rows[-1], history_source=source or "error")
            continue

        sections_full = _probe_sections(module, p_full)
        sections_bare = _probe_sections(module, p_bare)

        # 交替顺序：两份 prompt 前缀完全相同，网关侧前缀缓存会让后一次偏快；
        # 固定「full 先」等于把缓存收益记到 bare 头上，凭空造出「bare 更快」。
        full_first = idx % 2 == 1
        if full_first:
            dec_full, ms_full, err_full, model_full = _call_llm(
                p_full, llm_cfg, sections_full)
            dec_bare, ms_bare, err_bare, model_bare = _call_llm(
                p_bare, llm_cfg, sections_bare)
        else:
            dec_bare, ms_bare, err_bare, model_bare = _call_llm(
                p_bare, llm_cfg, sections_bare)
            dec_full, ms_full, err_full, model_full = _call_llm(
                p_full, llm_cfg, sections_full)

        failed += (1 if err_full else 0) + (1 if err_bare else 0)
        err = " | ".join(part for part in (
            f"full: {err_full}" if err_full else "",
            f"bare: {err_bare}" if err_bare else "",
        ) if part)
        if err:
            logger.warning("[%s@%s] 模型调用失败: %s",
                           point["code"], point["date"], err)

        row = _row(point=point, dec_full=dec_full, ms_full=ms_full,
                   dec_bare=dec_bare, ms_bare=ms_bare,
                   chars_full=len(p_full), chars_bare=len(p_bare),
                   hist_n=min(len(history), 3),
                   order="full_first" if full_first else "bare_first",
                   error=err)
        rows.append(row)
        if progress:
            progress(index=idx, total=len(selected), point=point, row=row,
                     history_source=source)

    return {
        "rows": rows,
        "summary": _summarize(rows),
        "skipped": skipped,
        "skipped_samples": skipped_samples,
        "history_sources": history_sources,
        "failed": failed,
        "build_failed": build_failed,
        "n_points": len(selected),
    }


# ── 输出 ──────────────────────────────────────────────────────────────

def _display_width(text: str) -> int:
    """终端显示宽度：中文/全角算 2，其余算 1（只用于对齐表格）。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in str(text))


def _pad(text: Any, width: int) -> str:
    text = str(text)
    return text + " " * max(0, width - _display_width(text))


def _fmt_ms(value: Optional[float]) -> str:
    return "-" if value is None else f"{value:.1f}"


def _fmt_chars(value: Optional[int]) -> str:
    return "-" if value is None else str(value)


def _fmt_decision(action: Optional[str], conf: Optional[float]) -> str:
    if not action:
        return "-"
    return f"{action} {conf:.2f}" if conf is not None else str(action)


def _fmt_pair(first, second, formatter) -> str:
    return f"{formatter(first)}/{formatter(second)}"


def _row_cells(row: dict) -> tuple[str, ...]:
    return (
        str(row.get("date") or "-"),
        str(row.get("code") or "-"),
        str(row.get("order_action") or "-"),
        _fmt_decision(row.get("action_full"), row.get("conf_full")),
        _fmt_decision(row.get("action_bare"), row.get("conf_bare")),
        _fmt_pair(row.get("ms_full"), row.get("ms_bare"), _fmt_ms),
        _fmt_pair(row.get("chars_full"), row.get("chars_bare"), _fmt_chars),
    )


TABLE_HEADERS = ("日期", "代码", "回测", "full", "bare",
                 "ms(full/bare)", "chars(full/bare)")


def _print_table(rows: list[dict]) -> None:
    """stdout 的人可读表格（机器可读明细在 --out 的 JSON 里）。"""
    cells = [_row_cells(r) for r in rows]
    widths = []
    for i, header in enumerate(TABLE_HEADERS):
        width = _display_width(header)
        for line in cells:
            width = max(width, _display_width(line[i]))
        widths.append(width)

    print(_pad(TABLE_HEADERS[0], widths[0]) + "  "
          + "  ".join(_pad(h, widths[i]) for i, h in enumerate(TABLE_HEADERS[1:], 1)))
    print("-" * (sum(widths) + 2 * (len(widths) - 1)))
    for line in cells:
        print("  ".join(_pad(cell, widths[i]) for i, cell in enumerate(line)))


def _pct(rate: Optional[float]) -> str:
    return "-" if rate is None else f"{rate * 100:.1f}%"


def _print_summary(summary: dict, skipped: dict[str, int],
                   failed: int, build_failed: int) -> None:
    print()
    print(f"[汇总] 可比点 {summary['n']}  一致 {summary['same_action']} "
          f"({_pct(summary['same_action_rate'])})  "
          f"不一致 {summary['mismatch']}  买卖反转 {summary['buy_sell_flip']}")
    print(f"[延迟] 平均 full {_fmt_ms(summary['avg_ms_full'])}ms  "
          f"bare {_fmt_ms(summary['avg_ms_bare'])}ms")
    print(f"[体积] 平均 full {_fmt_chars(summary['avg_chars_full'])} 字符  "
          f"bare {_fmt_chars(summary['avg_chars_bare'])} 字符")

    nonempty = summary.get("nonempty_history") or {}
    if nonempty.get("n") != summary["n"]:
        print(f"[提示] 其中 {summary['n'] - nonempty.get('n', 0)} 个点历史为空，"
              f"两版 prompt 完全相同；去掉后一致率 "
              f"{_pct(nonempty.get('same_action_rate'))}"
              f"（{nonempty.get('same_action', 0)}/{nonempty.get('n', 0)}）")
    if skipped:
        print("[跳过] " + "  ".join(f"{k}={v}" for k, v in sorted(skipped.items())))
    if failed:
        print(f"[失败] 模型调用失败 {failed} 次（该点不进一致率）")
    if build_failed:
        print(f"[失败] prompt 构造失败 {build_failed} 个点（不进一致率）")


def _write_report(payload: dict, out_path) -> Path:
    """写 JSON 明细；父目录不存在就建。写不了抛 OSError，由 main 返回 2。"""
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        # default=str：price / 置信度可能是 numpy 标量，明细是给人看的
        json.dump(payload, f, ensure_ascii=False, indent=2, default=str)
        f.write("\n")
    return path


def _resolve_out_path(raw: str) -> Path:
    """默认的 ``/tmp`` 在 Windows 上是当前盘的 ``\\tmp``，改落系统临时目录。"""
    if raw == DEFAULT_OUT and os.name == "nt":
        return Path(tempfile.gettempdir()) / Path(DEFAULT_OUT).name
    return Path(raw)


def _print_progress(*, index: int, total: int, point: dict, row: dict,
                    history_source: str) -> None:
    err = f" ERR {row['error']}" if row.get("error") else ""
    print(f"[{index}/{total}] {point['date']} {point['code']} {point['action']} "
          f"hist={row.get('hist_n')}({history_source}) "
          f"full={row['action_full']}/{row['conf_full']} "
          f"bare={row['action_bare']}/{row['conf_bare']} "
          f"ms={_fmt_ms(row['ms_full'])}/{_fmt_ms(row['ms_bare'])} "
          f"chars={row['chars_full']}/{row['chars_bare']} "
          f"same={row['same_action']}{err}",
          file=sys.stderr, flush=True)


# ── 用量场景打标 ──────────────────────────────────────────────────────

def _tag_usage_scene(analyst_module) -> None:
    """把这次回放的 LLM 用量记到 ``ab_replay`` 场景。

    当前 ``_invoke_quick_llm`` 没有 scene 形参（analyst.py:1009），内部固定
    ``_record_llm(..., "fast_quick", ...)``。不改 analyst.py 的前提下，只能包
    一层 ``_record_llm`` 改写 scene —— 实验真花了钱，记录要留，但不能混进生产
    ``fast_quick`` 的看板。签名对不上时原样退回，不影响 A/B 本身。
    """
    try:
        original = analyst_module._record_llm
        if getattr(original, "_ab_replay_tagged", False):
            return

        def _tagged(model, llm_cfg, scene, latency_ms, prompt_chars,
                    completion_chars, ok, error=None, prompt_sections=None):
            return original(
                model, llm_cfg,
                USAGE_SCENE if scene == "fast_quick" else scene,
                latency_ms, prompt_chars, completion_chars, ok, error,
                prompt_sections)

        _tagged._ab_replay_tagged = True  # type: ignore[attr-defined]
        analyst_module._record_llm = _tagged
    except Exception as e:  # pragma: no cover - 纯旁路
        logger.warning("token_usage 的 scene 打标失败，用量仍记为 fast_quick: %s", e)


# ── 主流程 ────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(
        prog="ab_history_replay",
        description="按真实回测成交回放 full(带历史)/bare(history=[]) 两版 prompt")
    parser.add_argument("--orders", required=True,
                        help="回测 orders JSON：数组，或含 orders 数组的对象")
    parser.add_argument("--limit", type=int, default=None,
                        help="只回放前 N 个买/卖点（调试用；默认全部）")
    parser.add_argument("--out", default=DEFAULT_OUT,
                        help=f"JSON 明细输出路径（默认 {DEFAULT_OUT}）")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    _force_utf8_output()
    logging.basicConfig(level=logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        args = _build_parser().parse_args(raw_argv)
    except _CliError as e:
        print(f"[error] 参数错误：{e}", file=sys.stderr)
        return 2
    except SystemExit as e:  # --help
        return int(e.code or 0)

    if args.limit is not None and args.limit < 1:
        print("[error] --limit 必须是正整数（不传即回放全部）", file=sys.stderr)
        return 2

    try:
        repo_root = _bootstrap_repo_root()
    except RuntimeError as e:
        print(f"[fatal] {e}", file=sys.stderr)
        return 2

    try:
        orders = load_orders(args.orders)
    except OrdersError as e:
        print(f"[error] {e}", file=sys.stderr)
        return 2

    points, skipped, samples = _normalize_points(orders)
    if not points:
        print("[warn] orders 里没有可回放的买/卖点", file=sys.stderr)

    try:
        from backend.config import get_llm_config
        llm_cfg = get_llm_config()
    except Exception as e:
        print(f"[error] 读取 LLM 配置失败: {type(e).__name__}: {e}", file=sys.stderr)
        return 2

    from backend.engine import analyst
    try:
        analyst._set_env(llm_cfg)   # 生产里紧挨着 _invoke_quick_llm 调，保持一致
    except Exception as e:  # pragma: no cover - 环境差异
        logger.warning("_set_env 失败（继续跑，模型侧可能取不到 key）: %s", e)
    _tag_usage_scene(analyst)

    print(f"[info] repo={repo_root}", file=sys.stderr)
    print(f"[info] orders={args.orders} 买/卖点={len(points)} "
          f"orders内跳过={sum(skipped.values())} "
          f"limit={args.limit if args.limit is not None else '全部'}",
          file=sys.stderr)
    print(f"[info] provider={llm_cfg.get('provider')} "
          f"quick_model={llm_cfg.get('quick_model')} "
          f"quick_model2={llm_cfg.get('quick_model2') or '(未配置)'}",
          file=sys.stderr, flush=True)

    result = run_replay(points, llm_cfg, limit=args.limit,
                        analyst_module=analyst, progress=_print_progress)

    skipped_total = dict(skipped)
    for key, value in result["skipped"].items():
        skipped_total[key] = skipped_total.get(key, 0) + value

    _print_table(result["rows"])
    _print_summary(result["summary"], skipped_total,
                   result["failed"], result["build_failed"])

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "orders_path": str(Path(args.orders)),
        "repo_root": str(repo_root),
        "provider": llm_cfg.get("provider"),
        "quick_model": llm_cfg.get("quick_model"),
        "quick_model2": llm_cfg.get("quick_model2") or "",
        "min_bars": MIN_BARS,
        "news": dict(NEWS_NEUTRAL),
        "n_orders": len(orders),
        "n_points": len(points),
        "n_replayed": result["n_points"],
        "limit": args.limit,
        "history_lookback": HISTORY_LOOKBACK,
        "history_max_age_days": HISTORY_MAX_AGE_DAYS,
        "history_sources": result["history_sources"],
        "skipped": skipped_total,
        "skipped_samples": samples + result["skipped_samples"],
        "failed": result["failed"],
        "build_failed": result["build_failed"],
        "rows": result["rows"],
        "summary": result["summary"],
    }
    try:
        written = _write_report(payload, _resolve_out_path(args.out))
        print(f"[info] 明细写入 {written}", file=sys.stderr, flush=True)
    except OSError as e:
        print(f"[error] 写 JSON 明细失败: {e}", file=sys.stderr)
        return 2

    if result["summary"]["n"]:
        return 0
    if result["rows"]:
        print("[warn] 没有任何成对拿到决策的点（模型全部失败？）", file=sys.stderr)
        return 1
    print("[warn] 没有可回放的点（数据不足或 orders 为空）", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
