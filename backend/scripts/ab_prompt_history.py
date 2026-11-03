"""A/B 实验：快速分析 prompt 里的「历史结论」段到底能不能砍掉。

背景
----
`build_fast_prompt` 会把最近 3 条历史结论塞进 user prompt 的 ``历史结论``
字段，实测约 430 字符、占整份 prompt 的 20% 上下。要回答的问题是：**清空这段
之后，模型的 action / confidence 会不会变？延迟和 prompt 体积各省多少？**

做法
----
同一标的、同一份 ``tech`` / ``news`` / ``price`` / ``calibration``，只改
``history`` 造两份 prompt：``p_full``（原样，最近 3 条）与 ``p_bare``
（``history=[]``），各调一次 ``analyst._invoke_quick_llm``，逐只比对。

取数全部复用 ``analyze_stock_fast`` 内部那一套（analyst.py:781-828），
不自己另写行情/技术面/新闻调用：

    evaluate_symbol(code, instrument_type)                  qbot_strategies.py:193
    score_news_sentiment(code, instrument_type)             news_sentiment.py:140
    get_batch_quotes([code])                                feed.py:213
    signal_history.for_prompt(code)                         signal_history.py:74
    _review_calibration()                                   analyst.py:322
    signal_history.PROMPT_RULE                              signal_history.py:406

    build_fast_prompt(...)                                  analyst.py:661
    fast_prompt_sections(prompt)                            analyst.py:722
    _invoke_quick_llm(prompt, llm_cfg, prompt_sections)     analyst.py:971
    _set_env(llm_cfg) / get_llm_config()                    analyst.py:1082 / config.py:145

跑法（容器内 /app 是仓库根，PYTHONPATH=/app:/ta 已由 compose 注入）
------------------------------------------------------------------
    docker compose cp backend/scripts/ab_prompt_history.py quant-backend:/tmp/
    docker compose exec quant-backend python /tmp/ab_prompt_history.py

    # 只跑前 3 只 / 换成自己的标的（脚本只认这两个环境变量）：
    AB_LIMIT=3 docker compose exec quant-backend python /tmp/ab_prompt_history.py
    AB_CODES=600519,000858 docker compose exec quant-backend python /tmp/ab_prompt_history.py

输出
----
stdout 只有两种行，方便 ``| tail -1 | jq``：

    一行一只标的的 JSON：code / action_full / conf_full / action_bare /
        conf_bare / same_action / latency_full / latency_bare / chars_full /
        chars_bare（失败时多一个 error 字段）。
    最后一行汇总：n / same_action / same_action_rate / avg_latency_full /
        avg_latency_bare / avg_chars_full / avg_chars_bare。

进度、分段体积、警告一律走 stderr。明细另存 ``/tmp/ab_prompt_history.json``
（``json.dump(ensure_ascii=False)``），除 rows/summary 外还带每只的六段体积、
历史条数、调用顺序、实际使用的模型 —— 「这只为什么没差别」多半能在里面直接
看到（history 为空），「为什么这只特别慢」也多半能看到（走了 quick_model2 兜底）。

口径（写清楚，免得读数时误解）
----------------------------
- ``latency_*``：只统计**拿到决策**那一次调用的墙钟耗时；失败那次的耗时不可比，
  不计入均值（仍写 ``error`` 并打到 stderr）。
- ``conf_*``：取 ``analyst._clamp01(decision["confidence"], 0.5)``，即生产里真正
  落库的置信度（模型偶尔回字符串，raw 值不能直接求平均）。
- ``chars_*``：``len(prompt)``。bare 版仍然保留 ``"历史结论": []`` 这个键，所以
  实测差值是「砍掉整个字段」的下界；真实 history 段体积看 sections/history。
- 同一只的两次调用**交替顺序**（奇数只 full 先、偶数只 bare 先）：两份 prompt
  的前缀完全相同，网关侧前缀缓存会让后一次偏快，固定顺序等于把缓存收益全算给
  bare。顺序记在文件的 details[code]["order"]。
- 汇总里的 ``n`` 是「两次都拿到决策」的只数（``same_action_rate`` 的分母）；
  某只失败时 n 会小于标的数。history 为空的标的 prompt 两份相同、same_action
  恒为 True，会抬高一致率 —— 脚本会另打一行去掉它们的汇总到 stderr。
"""
from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import time
from datetime import date, datetime
from pathlib import Path
from typing import Optional

# 默认标的：白酒 / 银行 / 保险 / 家电 / 医药 / 创业板龙头 / 新能源，覆盖不同的
# 波动与新闻密度，避免 10 只都是同一板块导致结论只反映一种行情。
DEFAULT_CODES = (
    "600519", "000858", "600036", "601318", "000333",
    "600276", "300750", "002594", "601012", "600887",
)

INSTRUMENT_TYPE = "stock"          # 与盘前快速巡检同口径（ETF 会走行业新闻分支）
OUT_PATH = Path("/tmp/ab_prompt_history.json")
REPO_MARKER = Path("backend") / "engine" / "analyst.py"
USAGE_SCENE_PREFIX = "ab_"         # 见 _tag_usage_scene

logger = logging.getLogger("ab_prompt_history")


# ── 环境准备 ──────────────────────────────────────────────────────────

def _bootstrap_repo_root() -> Path:
    """把仓库根塞进 ``sys.path[0]``，让 ``/tmp`` 下的脚本也能 import backend。

    容器里 PYTHONPATH 已经是 ``/app:/ta``，这一步是兜底（手动拷脚本、或从别的
    目录用绝对路径跑）。两个起点各自向上找 ``backend/engine/analyst.py``：
    脚本自身位置优先（本地直接跑时命中），其次当前工作目录（/tmp 场景下命中
    ``/app``）。都找不到就抛错 —— 静默降级成 ImportError 更难查。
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


def _force_utf8_output() -> None:
    """容器里是 UTF-8，Windows 本地是 GBK：不切编码，打中文 JSON 会崩/乱码。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def _parse_codes(raw: Optional[str]) -> list[str]:
    """解析 ``AB_CODES``；空/非法就回退默认列表。

    归一化方式与 ``analyze_stock_fast`` 一致（``split(".")[0].zfill(6)``）：
    ``600519.SH`` / ``600519.SS`` 这类带交易所后缀的写法会被裁成 6 位代码，
    纯字母（``sh600519``）之类认不出来的直接忽略并告警。
    """
    if not raw or not str(raw).strip():
        return list(DEFAULT_CODES)

    codes: list[str] = []
    bad: list[str] = []
    for piece in str(raw).replace(";", ",").replace(" ", ",").split(","):
        piece = piece.strip()
        if not piece:
            continue
        code = piece.split(".")[0].strip().zfill(6)
        if len(code) == 6 and code.isdigit():
            if code not in codes:
                codes.append(code)
        else:
            bad.append(piece)
    if bad:
        logger.warning("AB_CODES 里忽略无法识别的代码: %s", ", ".join(bad))
    if not codes:
        logger.warning("AB_CODES 没解析出任何代码，回退默认 %d 只", len(DEFAULT_CODES))
        return list(DEFAULT_CODES)
    return codes


def _apply_limit(codes: list[str], raw: Optional[str]) -> list[str]:
    """``AB_LIMIT``：只跑前 N 只（调试/省额度用），非法值忽略。"""
    if raw is None or not str(raw).strip():
        return codes
    try:
        limit = int(str(raw).strip())
    except ValueError:
        logger.warning("AB_LIMIT=%r 不是整数，忽略", raw)
        return codes
    if limit <= 0 or limit >= len(codes):
        return codes
    logger.warning("AB_LIMIT=%d，本次只跑前 %d 只", limit, limit)
    return codes[:limit]


# ── 取数：与 analyze_stock_fast 完全同源 ──────────────────────────────

def _collect_inputs(code: str, instrument_type: str) -> dict:
    """复刻 ``analyze_stock_fast`` 的取数顺序（analyst.py:781-818），逐段兜底。

    返回 build_fast_prompt 需要的全部输入，A/B 两份 prompt 共用同一份 ——
    唯一变量是 ``history``。单段失败沿用生产的默认值（tech/news 0.5、price
    None、history []），并打 warning：静默用默认值会让「这只没差别」看起来像
    结论，实际是取数挂了。

    注意：生产也没把 ``analysis_date`` 传给 ``evaluate_symbol``（不传
    ``as_of_date`` 就是「按当前行情算」），这里保持一致，否则测的就不是线上
    prompt 了。
    """
    tech = {"score": 0.5, "summary": "", "signals": []}
    try:
        from backend.engine.qbot_strategies import evaluate_symbol
        tech = evaluate_symbol(code, instrument_type) or tech
    except Exception as e:
        logger.warning("[%s] 技术面失败（按 0.5 中性处理）: %s", code, e)

    news = {"score": 0.5, "summary": "", "headlines": []}
    try:
        from backend.engine.news_sentiment import score_news_sentiment
        news = score_news_sentiment(code, instrument_type) or news
    except Exception as e:
        logger.warning("[%s] 新闻面失败（按未获取处理）: %s", code, e)

    price, name = None, ""
    try:
        from backend.feed import get_batch_quotes
        quote = (get_batch_quotes([code]) or {}).get(code) or {}
        price = quote.get("price")
        name = quote.get("name") or ""
    except Exception as e:
        logger.warning("[%s] 行情失败（price 留空）: %s", code, e)

    history: list = []
    try:
        from backend.engine import signal_history
        history = signal_history.for_prompt(code) or []
    except Exception as e:
        logger.warning("[%s] 取历史结论失败（history 为空，本次 A/B 无区分度）: %s",
                       code, e)

    from backend.engine.analyst import _review_calibration
    from backend.engine.signal_history import PROMPT_RULE
    return {
        "name": name,
        "price": price,
        "tech": tech,
        "news": news,
        "history": history,
        "calibration": _review_calibration(),
        "prompt_rule": PROMPT_RULE,
    }


# ── 调用与结果整理 ────────────────────────────────────────────────────

def _call_llm(prompt: str, llm_cfg: dict, prompt_sections: Optional[dict]
              ) -> tuple[Optional[dict], Optional[float], str, str]:
    """调一次 ``_invoke_quick_llm``，返回 (决策 | None, 成功耗时秒 | None, 错误, 实际模型)。

    耗时只在拿到决策时返回：超时失败会跑满一个超时周期，把它算进均值等于让
    「模型不可用」伪装成「这个 prompt 慢」。内部重试（主模型 2 次 + 第二模型）
    的耗时都计在这一次里，与生产口径一致。实际模型要带出来：一旦走了
    ``quick_model2`` 兜底，两次调用的模型就不同，延迟差不能算到 prompt 头上。
    """
    from backend.engine.analyst import _invoke_quick_llm

    t0 = time.time()
    try:
        decision, used_model, err = _invoke_quick_llm(prompt, llm_cfg, prompt_sections)
    except Exception as e:  # 兜底：_invoke_quick_llm 自己吞异常，这里防记账/导入炸
        return None, None, f"{type(e).__name__}: {e}"[:200], ""
    used_model = str(used_model or "")
    if decision is None:
        return None, None, (err or "未知错误")[:200], used_model
    return decision, time.time() - t0, "", used_model


def _action(decision: Optional[dict]) -> Optional[str]:
    if not isinstance(decision, dict):
        return None
    action = decision.get("action")
    return str(action) if action else None


def _conf(decision: Optional[dict]) -> Optional[float]:
    """取生产口径的置信度：``_clamp01(confidence, 0.5)``（analyst.py:843）。"""
    if not isinstance(decision, dict):
        return None
    from backend.engine.analyst import _clamp01
    return round(_clamp01(decision.get("confidence"), 0.5), 4)


def _row(code: str, dec_full: Optional[dict], lat_full: Optional[float],
         dec_bare: Optional[dict], lat_bare: Optional[float],
         chars_full: Optional[int], chars_bare: Optional[int],
         error: str = "") -> dict:
    """拼一行输出。键与顺序固定，方便 ``jq`` / pandas 直接吃。"""
    action_full, action_bare = _action(dec_full), _action(dec_bare)
    row = {
        "code": code,
        "action_full": action_full,
        "conf_full": _conf(dec_full),
        "action_bare": action_bare,
        "conf_bare": _conf(dec_bare),
        "same_action": (None if action_full is None or action_bare is None
                        else action_full == action_bare),
        "latency_full": None if lat_full is None else round(lat_full, 2),
        "latency_bare": None if lat_bare is None else round(lat_bare, 2),
        "chars_full": chars_full,
        "chars_bare": chars_bare,
    }
    if error:
        row["error"] = error[:300]
    return row


def _avg(values) -> Optional[float]:
    vals = [float(v) for v in values if v is not None]
    return round(sum(vals) / len(vals), 4) if vals else None


def _summarize(rows: list[dict]) -> dict:
    """算汇总。一致率只在「两次都有决策」的标的上算，均值只统计有值的字段。"""
    pairs = [r for r in rows if r.get("same_action") is not None]
    same = sum(1 for r in pairs if r["same_action"])
    return {
        "n": len(pairs),
        "same_action": same,
        "same_action_rate": round(same / len(pairs), 4) if pairs else None,
        "avg_latency_full": _avg(r.get("latency_full") for r in rows),
        "avg_latency_bare": _avg(r.get("latency_bare") for r in rows),
        "avg_chars_full": _avg(r.get("chars_full") for r in rows),
        "avg_chars_bare": _avg(r.get("chars_bare") for r in rows),
    }


def _fmt_lat(seconds: Optional[float]) -> str:
    return "-" if seconds is None else f"{seconds:.1f}"


def _tag_usage_scene(analyst_module) -> None:
    """给这次实验写进 ``token_usage`` 的 scene 加 ``ab_`` 前缀。

    ``_invoke_quick_llm`` 内部会 ``_record_llm(..., "fast_quick", ...)``，20 次
    调用直接混进生产用量：既污染「快速分析平均耗时/成本」看板，事后也分不清
    哪几行是实验。实验真的花了钱，不该不记 —— 所以只改 scene 名，不丢记录。
    签名一变（包装函数吃不下位置参数）就原样退回，不影响 A/B 本身。
    """
    try:
        original = analyst_module._record_llm
        if getattr(original, "_ab_tagged", False):
            return

        def _tagged(model, llm_cfg, scene, latency_ms, prompt_chars,
                    completion_chars, ok, error=None, prompt_sections=None):
            return original(model, llm_cfg, f"{USAGE_SCENE_PREFIX}{scene}",
                            latency_ms, prompt_chars, completion_chars, ok,
                            error, prompt_sections)

        _tagged._ab_tagged = True  # type: ignore[attr-defined]
        analyst_module._record_llm = _tagged
    except Exception as e:  # pragma: no cover - 纯旁路
        logger.warning("token_usage 的 scene 打标失败，用量仍记为 fast_quick: %s", e)


def _write_report(payload: dict) -> Path:
    """写 JSON 明细；``/tmp`` 不可写（Windows 本地跑）就退到系统临时目录。"""
    targets = [OUT_PATH, Path(tempfile.gettempdir()) / OUT_PATH.name]
    if os.name == "nt":
        # Windows 上 "/tmp" 其实是当前盘的 \tmp：没必要为一次实验造这个目录。
        targets.reverse()

    last_err: Optional[Exception] = None
    for path in targets:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                # default=str：price / tech score 可能来自 pandas，是 numpy.float64
                # 这类「像 float 但不是 float」的对象，json 默认会 TypeError。
                # 明细是给人看的，转成字符串比整份报告写不出去强。
                json.dump(payload, f, ensure_ascii=False, indent=2, default=str)
                f.write("\n")
            return path
        except OSError as e:
            last_err = e
    raise OSError(f"写不了 {OUT_PATH}，也写不了系统临时目录: {last_err}")


# ── 主流程 ────────────────────────────────────────────────────────────

def main() -> int:
    _force_utf8_output()
    logging.basicConfig(level=logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")

    try:
        repo_root = _bootstrap_repo_root()
    except RuntimeError as e:
        print(f"[fatal] {e}", file=sys.stderr)
        return 2

    from backend.config import get_llm_config
    from backend.engine import analyst

    codes = _apply_limit(_parse_codes(os.getenv("AB_CODES")), os.getenv("AB_LIMIT"))
    analysis_date = date.today().isoformat()

    llm_cfg = get_llm_config()
    analyst._set_env(llm_cfg)      # 生产里紧挨着 _invoke_quick_llm 调，保持一致
    _tag_usage_scene(analyst)

    print(f"[info] repo={repo_root}", file=sys.stderr)
    print(f"[info] date={analysis_date} codes={len(codes)} "
          f"provider={llm_cfg.get('provider')} "
          f"quick_model={llm_cfg.get('quick_model')} "
          f"quick_model2={llm_cfg.get('quick_model2') or '(未配置)'}",
          file=sys.stderr, flush=True)

    rows: list[dict] = []
    details: dict[str, dict] = {}

    for idx, code in enumerate(codes, 1):
        t_data = time.time()
        try:
            inputs = _collect_inputs(code, INSTRUMENT_TYPE)
            common = {
                "code": code,
                "name": inputs["name"],
                "instrument_type": INSTRUMENT_TYPE,
                "analysis_date": analysis_date,
                "price": inputs["price"],
                "tech": inputs["tech"],
                "news": inputs["news"],
                "calibration": inputs["calibration"],
                "prompt_rule": inputs["prompt_rule"],
            }
            p_full = analyst.build_fast_prompt(history=inputs["history"], **common)
            p_bare = analyst.build_fast_prompt(history=[], **common)
            sections_full = analyst.fast_prompt_sections(p_full)
            sections_bare = analyst.fast_prompt_sections(p_bare)
        except Exception as e:
            # 一只构造失败（比如某个取数返回了不可 JSON 序列化的对象）不能拖垮整轮
            err = f"构造 prompt 失败: {type(e).__name__}: {e}"
            logger.error("[%s] %s", code, err)
            rows.append(_row(code, None, None, None, None, None, None, err))
            print(f"[{idx}/{len(codes)}] {code} {err}", file=sys.stderr, flush=True)
            continue

        data_seconds = time.time() - t_data

        # 交替顺序：两份 prompt 的前缀完全相同，网关侧前缀缓存会让后一次偏快；
        # 固定「full 先」等于把缓存收益记到 bare 头上，凭空造出「bare 更快」。
        full_first = idx % 2 == 1
        if full_first:
            dec_full, lat_full, err_full, model_full = _call_llm(
                p_full, llm_cfg, sections_full)
            dec_bare, lat_bare, err_bare, model_bare = _call_llm(
                p_bare, llm_cfg, sections_bare)
        else:
            dec_bare, lat_bare, err_bare, model_bare = _call_llm(
                p_bare, llm_cfg, sections_bare)
            dec_full, lat_full, err_full, model_full = _call_llm(
                p_full, llm_cfg, sections_full)

        err = " | ".join(part for part in (
            f"full: {err_full}" if err_full else "",
            f"bare: {err_bare}" if err_bare else "",
        ) if part)
        row = _row(code, dec_full, lat_full, dec_bare, lat_bare,
                   len(p_full), len(p_bare), err)
        rows.append(row)

        details[code] = {
            "name": inputs["name"],
            "price": inputs["price"],
            "history_fetched": len(inputs["history"]),
            # build_fast_prompt 只取最近 3 条（analyst.py:689-690）
            "history_in_prompt": min(len(inputs["history"]), 3),
            "tech_score": (inputs["tech"] or {}).get("score"),
            "news_score": (inputs["news"] or {}).get("score"),
            "calibration_chars": len(inputs["calibration"] or ""),
            "history_chars": sections_full.get("history"),
            "sections_full": sections_full,
            "sections_bare": sections_bare,
            "model_full": model_full,
            "model_bare": model_bare,
            "order": "full_first" if full_first else "bare_first",
            "data_seconds": round(data_seconds, 2),
        }

        expected_model = str(llm_cfg.get("quick_model") or "")
        if {model_full, model_bare} - {"", expected_model}:
            print(f"[warn] {code} 发生模型兜底（延迟已不可比）: "
                  f"full={model_full or '-'} bare={model_bare or '-'} "
                  f"expected={expected_model or '-'}", file=sys.stderr, flush=True)

        print(f"[{idx}/{len(codes)}] {code} "
              f"hist={details[code]['history_in_prompt']} "
              f"chars={len(p_full)}->{len(p_bare)} "
              f"full={row['action_full']}/{row['conf_full']} "
              f"bare={row['action_bare']}/{row['conf_bare']} "
              f"lat={_fmt_lat(lat_full)}/{_fmt_lat(lat_bare)}s "
              f"same={row['same_action']} order={details[code]['order']}"
              + (f" ERR {err}" if err else ""),
              file=sys.stderr, flush=True)
        print(f"[sec] {code} "
              + " ".join(f"{k}={v}" for k, v in sections_full.items())
              + f" total={len(p_full)}", file=sys.stderr, flush=True)

        print(json.dumps(row, ensure_ascii=False), flush=True)

    summary = _summarize(rows)
    print(json.dumps(summary, ensure_ascii=False), flush=True)

    # 六段平均体积：验证「history 占 20%」这个前提本身对不对。
    sec_avg: dict[str, Optional[float]] = {}
    for key in ("system", "tech", "news", "fund", "position", "history"):
        vals = [d["sections_full"].get(key, 0) for d in details.values()]
        sec_avg[key] = round(sum(vals) / len(vals), 1) if vals else None
    if details:
        print("[sec/avg] " + json.dumps(sec_avg, ensure_ascii=False), file=sys.stderr)

    # history 为空的标的：两份 prompt 一模一样，same_action 恒为 True。
    # 混在一致率里会虚高，单独再报一次「去掉它们」的汇总。
    empty_hist = [c for c, d in details.items() if not d.get("history_in_prompt")]
    if empty_hist:
        print(f"[warn] {len(empty_hist)}/{len(details)} 只没有历史结论，两份 prompt "
              f"完全相同，其 same_action 恒为 True，会抬高一致率: "
              f"{', '.join(empty_hist)}", file=sys.stderr, flush=True)
        trivial = set(empty_hist)
        nontrivial = [r for r in rows if r["code"] not in trivial]
        print("[summary/去掉空 history]"
              + json.dumps(_summarize(nontrivial), ensure_ascii=False),
              file=sys.stderr, flush=True)

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "analysis_date": analysis_date,
        "repo_root": str(repo_root),
        "provider": llm_cfg.get("provider"),
        "quick_model": llm_cfg.get("quick_model"),
        "quick_model2": llm_cfg.get("quick_model2") or "",
        "instrument_type": INSTRUMENT_TYPE,
        "codes": codes,
        "rows": rows,
        "details": details,
        "avg_sections_full": sec_avg,
        "summary": summary,
    }
    try:
        written = _write_report(payload)
        print(f"[info] 明细写入 {written}", file=sys.stderr, flush=True)
    except OSError as e:
        logger.error("写 JSON 失败: %s", e)

    # 一只都没成对成功就返回非 0，方便外层 `|| echo failed` 察觉。
    return 0 if summary["n"] else 1


if __name__ == "__main__":
    sys.exit(main())
