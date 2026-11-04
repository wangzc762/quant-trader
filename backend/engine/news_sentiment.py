"""
选股阶段新闻情绪分析

第1层：关键词情绪评分（无LLM，~0.1s/只）
  - 通过 AKShare 拉取东方财富个股新闻
  - 扫描标题+摘要，匹配利好/利空关键词，输出 [0,1] 分数
  - 盘前批量预热见 prewarm()：并发打分，把 15 只的顺序 30+ 秒压下来

第2层：LLM 批量新闻研判（分批 + 批间并发）
  - 将 top_n 候选按批大小拆批（默认 8，QT_NEWS_LLM_BATCH_SIZE 可配 5..200），
    每批一个 prompt
  - 批次之间并发执行（默认 2 路，QT_NEWS_LLM_WORKERS 可配），单批失败只丢那几只
  - LLM 返回每只标的的舆情方向 + 风险预警
"""
from __future__ import annotations

import copy
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta
from typing import NamedTuple

logger = logging.getLogger(__name__)

# ── 新闻打分结果缓存（进程内 TTL）────────────────────────────────────
# score_news_sentiment 冷启动实测约 6.6s（东财抓取 + 关键词打分），盘中每 5
# 分钟巡检都会重复付一次。这里缓存的是**打分结果**，不是底层标题列表：
# 键里必须带 instrument_type，因为 ETF 会按行业/主题关键词取新闻，同一只
# 标的在不同口径下新闻集不同，混键会把 A 口径的结果发给 B 口径。
# 只缓存正常返回的 dict —— 抛异常绝不入缓存，失败不会变成缓存里的「事实」。
_NEWS_CACHE: dict[tuple, tuple[float, dict]] = {}
_NEWS_CACHE_TTL = 600.0  # 秒；5 分钟巡检的 2 倍，够挡住重复拉取


def clear_news_cache():
    _NEWS_CACHE.clear()


# ── 利好 / 利空关键词及权重 ───────────────────────────────────────────
_POSITIVE = {
    # 资金面
    "资金净流入": 2, "放量上涨": 2, "增持": 2, "加仓": 2, "申购": 1,
    "份额增长": 2, "规模创新高": 3, "成交额增加": 1, "吸金": 2,
    # 行情面
    "新高": 2, "突破": 1, "反弹": 1, "走强": 1, "涨超": 1,
    "连涨": 2, "冲击": 1, "领涨": 2,
    # 基本面 / 政策面
    "利好": 2, "超预期": 2, "盈利": 1, "业绩增长": 2,
    "纳入": 2, "扩容": 2, "政策支持": 2, "降准": 1, "降息": 1,
    "获批": 2, "回暖": 1, "核心抓手": 1,
}

_NEGATIVE = {
    # 资金面
    "资金净流出": -2, "缩量下跌": -2, "减持": -2, "清仓": -2,
    "赎回": -1, "份额缩减": -2, "规模缩水": -2,
    # 行情面
    "新低": -2, "跌破": -1, "走弱": -1, "跌超": -1,
    "连跌": -2, "低开低走": -1, "领跌": -2,
    # 风险
    "暴雷": -4, "退市": -4, "违规": -3, "处罚": -2,
    "被查": -3, "造假": -4, "停牌": -2, "暂停": -1,
    "利空": -2, "风险警示": -2, "清盘": -4, "爆仓": -3,
}


# ═══════════════════════════════════════════════════════════════════════
#  第 1 层 ─ 关键词情绪评分
# ═══════════════════════════════════════════════════════════════════════

def _score_news_sentiment_uncached(code: str,
                                   instrument_type: str | None = None) -> dict:
    """
    对单只标的做关键词情绪评分（无缓存，真实抓取 + 打分）。

    Returns
    -------
    dict  {"score": float 0-1 | None, "summary": str, "headlines": list,
           "positive_count": int, "negative_count": int}

    ``score`` 为 None 表示**没有新闻数据**，不是「中性」。2026-10-23 审计：
    这里原先把「一条新闻都没有」直接写成 0.5，于是它被当成「情绪中性偏正面」
    喂进买入升级的新闻确认（BUY_NEWS_MIN=0.45），而升级理由还会写「新闻面无
    重大利空」—— 缺失的数据被当成正面证据。
    """
    headlines = _fetch_news_headlines(code, instrument_type)
    if not headlines:
        return {
            "score": None,
            "summary": "未获取到近期新闻",
            "headlines": [],
            "positive_count": 0,
            "negative_count": 0,
        }

    total_weight = 0
    pos_words: list[str] = []
    neg_words: list[str] = []

    for h in headlines:
        text = (h.get("title") or "") + " " + (h.get("content") or "")[:200]
        for kw, w in _POSITIVE.items():
            if kw in text:
                total_weight += w
                if kw not in pos_words:
                    pos_words.append(kw)
        for kw, w in _NEGATIVE.items():
            if kw in text:
                total_weight += w          # w 本身是负数
                if kw not in neg_words:
                    neg_words.append(kw)

    # 归一化到 [0, 1]，raw 约在 [-5, +5] 范围
    raw = total_weight / max(len(headlines), 1)
    score = max(0.0, min(1.0, 0.5 + raw * 0.06))

    # 构建摘要
    if pos_words and neg_words:
        bias = "偏多" if score > 0.55 else ("偏空" if score < 0.45 else "中性")
        summary = (f"近期新闻{bias}：利好（{'、'.join(pos_words[:3])}），"
                   f"利空（{'、'.join(neg_words[:2])}）")
    elif pos_words:
        summary = f"近期新闻偏多：{'、'.join(pos_words[:4])} 等利好信号"
    elif neg_words:
        summary = f"近期新闻偏空：{'、'.join(neg_words[:3])} 等利空信号"
    else:
        summary = f"近期 {len(headlines)} 条新闻未触发明确利好/利空关键词"

    return {
        "score": round(score, 3),
        "summary": summary,
        "headlines": [
            {"title": h.get("title", ""), "time": h.get("time", "")}
            for h in headlines[:6]
        ],
        "positive_count": len(pos_words),
        "negative_count": len(neg_words),
    }


def score_news_sentiment(code: str, instrument_type: str | None = None,
                         refresh: bool = False) -> dict:
    """带进程内 TTL 缓存的关键词情绪评分。

    命中且未过期返回缓存的深拷贝（调用方随便改都不会污染缓存）；``refresh=True``
    跳过读取、强制重算并覆盖写入 —— 盘前/复盘需要立刻看到最新舆情时用。

    失败不缓存：``_score_news_sentiment_uncached`` 抛的异常原样上抛，缓存里不会
    留下「今天没新闻」这种由一次超时造成的假事实，下一次调用仍会真实重试。
    """
    key = (str(code).split(".")[0].zfill(6), instrument_type or "")

    if not refresh:
        cached = _NEWS_CACHE.get(key)
        if cached is not None:
            ts, value = cached
            if time.time() - ts < _NEWS_CACHE_TTL:
                logger.debug("新闻打分缓存命中 %s", key)
                return copy.deepcopy(value)

    result = _score_news_sentiment_uncached(code, instrument_type)

    # 只缓存正常 dict。异常早就抛出走了这里的写入；存的是深拷贝，避免把「返回给
    # 调用方的那个对象」当成缓存本体（调用方改 summary/headlines 会污染后续命中）。
    if isinstance(result, dict):
        _NEWS_CACHE[key] = (time.time(), copy.deepcopy(result))
    return result


# ── 批量预热 ─────────────────────────────────────────────────────────
# 盘前 08:50 要对 15 只候选打分，单只冷启动 1.7~6.6s，顺序跑就是 30+ 秒，整条
# 盘前流程都堵在新闻上。这里只做「并发地把缓存填热」，不改变打分口径 —— 落库、
# 风控、升级闸门仍然调 score_news_sentiment，读到的就是预热好的缓存。
# 关键约束：预热是**尽力而为**，它永远不能把盘前流程弄挂。所以单只失败只记数，
# 整体超时直接放弃（不为几只慢票把 08:50 拖成 09:00），并且出口只有一个固定
# 5 键的 dict，绝不向上抛。


def _normalize_prewarm_codes(codes, instrument_types=None):
    """把入参归一成 ``[(6 位代码, instrument_type)]``，去重且保持传入顺序。

    代码可能是 ``600519`` / ``600519.SH`` / 混着来，先按**缓存键的同一规则**
    （``split(".")[0].zfill(6)``）归一 —— 只有归一之后，「同一只只提交一次」
    才成立，否则 600519 和 600519.SH 会在两个线程里各抓一次东财。
    ``instrument_types`` 的键允许是 6 位代码，也允许是带后缀的原始代码。
    """
    if codes is None:
        codes = ()
    if isinstance(codes, str):        # 顺手接住 prewarm("600519") 这种写法
        codes = (codes,)

    pairs: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    for raw in codes:
        text = str(raw).strip()
        norm = text.split(".")[0].strip().zfill(6) if text else ""
        if not norm or norm in seen:
            continue
        seen.add(norm)

        itype = None
        if instrument_types is not None:
            for key in (norm, raw, text):
                try:
                    value = instrument_types.get(key)
                except Exception:   # 键不可哈希 / 不是 dict，当作查不到
                    value = None
                if value is not None:
                    itype = value
                    break
        pairs.append((norm, itype))
    return pairs


def _prewarm_result(stats: dict, t0: float) -> dict:
    """收口：算耗时、打日志、返回固定键名的结果（只有这一个出口）。"""
    elapsed = time.time() - t0
    result = {
        "requested": int(stats.get("requested", 0)),
        "scored": int(stats.get("scored", 0)),
        "failed": int(stats.get("failed", 0)),
        "timeout": int(stats.get("timeout", 0)),
        "elapsed_s": round(elapsed, 2),
    }
    logger.info("新闻预热：请求 %d / 成功 %d / 失败 %d / 超时 %d，耗时 %.1fs",
                result["requested"], result["scored"], result["failed"],
                result["timeout"], result["elapsed_s"])
    return result


def prewarm(codes, instrument_types: dict | None = None, *,
            max_workers: int = 4, timeout_s: float = 120.0) -> dict:
    """并发预热一批标的的新闻情绪分（只填缓存，不改任何业务状态）。

    参数
    ----
    codes : 可迭代的代码，``600519`` / ``600519.SH`` 都行；归一成 6 位后去重。
    instrument_types : ``{code: 口径}``，键用 6 位或原始代码都能查到，查不到用 None。
    max_workers : 线程数。东财抓取是 IO 等待，4 个并发足够；再大更容易被限流。
    timeout_s : 整体超时。到点就放弃没跑完的，不为几只慢票拖住盘前流程。

    Returns
    -------
    dict  ``{"requested", "scored", "failed", "timeout", "elapsed_s"}``
    ``timeout`` 是**没等到结果**的只数（含还在队列里的），``requested`` 恒等于
    ``scored + failed + timeout``。

    永不抛异常：单只失败计 ``failed`` 继续跑，调度阶段出事就把没提交的计
    ``failed``，超时把未完成的计 ``timeout``。
    """
    t0 = time.time()
    stats = {"requested": 0, "scored": 0, "failed": 0, "timeout": 0}

    try:
        pairs = _normalize_prewarm_codes(codes, instrument_types)
    except Exception as e:            # 入参是个坏迭代器之类，按空请求处理
        logger.warning("新闻预热参数归一失败，按空请求处理: %s", e)
        pairs = []

    stats["requested"] = len(pairs)
    if not pairs:
        return _prewarm_result(stats, t0)

    try:
        workers = max(1, int(max_workers))
    except (TypeError, ValueError):
        workers = 1
    try:
        limit = max(0.0, float(timeout_s))
    except (TypeError, ValueError):
        limit = 120.0

    futures: dict = {}
    done: set = set()
    not_done: set = set()
    executor = None
    try:
        executor = ThreadPoolExecutor(max_workers=workers)
        for code, itype in pairs:
            # 每个归一后的代码只提交一次；refresh 走默认 False，命中缓存就直接返回
            futures[executor.submit(score_news_sentiment, code, itype)] = code
        done, not_done = wait(list(futures), timeout=limit)
    except Exception as e:            # 线程池起不来 / 提交阶段炸了
        logger.warning("新闻预热调度失败，未提交的按失败计: %s", e)
        done = {f for f in futures if f.done()}
        not_done = set(futures) - done
    finally:
        # 关键：wait=False。超时后慢线程继续跑完并写缓存（下次就命中了），
        # 但调用方立刻拿到结果返回，不被它们拖住。
        if executor is not None:
            executor.shutdown(wait=False)

    for fut in done:
        try:
            fut.result()
        except Exception as e:
            stats["failed"] += 1
            logger.info("新闻预热失败 %s: %s", futures.get(fut, "?"), str(e)[:80])
        else:
            stats["scored"] += 1

    stats["timeout"] = len(not_done)
    stats["failed"] += len(pairs) - len(futures)   # 连提交都没成功的也算失败
    return _prewarm_result(stats, t0)


_news_cache: dict[str, tuple[list, float]] = {}  # symbol -> (headlines, ts)
_news_consecutive_fails: int = 0

_NEWS_CIRCUIT_THRESHOLD = 3
_HEADLINES_CACHE_TTL = 1800  # 新闻标题缓存 30 分钟（与上面的打分结果缓存是两层）


def _fetch_announcements(symbol: str, instrument_type: str | None) -> list[dict]:
    """取公司公告（东财直连）。行业新闻已经由新闻库覆盖，这里只取库里没有的。

    ETF 走「重仓股公告」—— 这才是你要的行业巨头信息。以前只能拿行业关键词
    去搜（酒ETF→搜「酒」），现在能直接查它重仓的茅台/五粮液/泸州老窖的公告。
    """
    try:
        from backend.engine import company_news
        if (instrument_type or "") in ("etf_broad", "etf_strategy", "etf_sector"):
            return company_news.leader_news(symbol, top=4, per=3)
        # 个股：自己的公告
        return company_news.announcements(company_news.to_ts_code(symbol), limit=8)
    except Exception as e:
        logger.info("公告不可用 %s: %s", symbol, str(e)[:80])
        return []


def _from_news_store(query: str) -> list[dict]:
    """从本地新闻库按关键词检索。

    这是解决「新闻少、不全」的关键：各源单次只给一个快照（东财 10 条、
    快讯 20 条），而库里的量是累积的 —— 跑一周就有一周。
    顺带触发一次汇集，把新的收进来（15 分钟内重复调用会自动跳过）。
    """
    try:
        from backend.engine import news_ingest, news_store
        try:
            news_ingest.ingest()
        except Exception as e:
            logger.debug("新闻汇集失败（不影响检索）: %s", e)
        return news_store.search(query, days=7, limit=25)
    except Exception as e:
        logger.info("新闻库检索失败 %s: %s", query, str(e)[:80])
        return []


def _fetch_news_headlines(code: str, instrument_type: str | None = None) -> list[dict]:
    """通过 akshare_client 拉取新闻，带熔断+缓存。"""
    global _news_consecutive_fails

    symbol = str(code).split(".")[0].zfill(6)

    # ETF 用行业/主题关键词拉行业层面新闻（个股仍按代码）
    query = symbol
    try:
        from backend.engine.sector_news import resolve_sector_query
        kw = resolve_sector_query(symbol, instrument_type)
        if kw:
            query = kw
    except Exception:
        pass
    cache_key = query

    # 命中缓存
    cached = _news_cache.get(cache_key)
    if cached:
        headlines, ts = cached
        if time.time() - ts < _HEADLINES_CACHE_TTL:
            return headlines

    # ── 三路合并：本地新闻库 + 东财公告 + 东财关键词 ─────────────
    # 单一来源撑不起「新闻要全」：东财关键词 10 条且常被限流，快讯各源
    # 20 条。所以三路都取、合并去重 —— 新闻库是累积量（跑越久越全），
    # 公告按标的从东财拿，东财关键词补相关度。
    base = _from_news_store(query) + _fetch_announcements(symbol, instrument_type)

    # 熔断：东财连续失败超阈值就不再打它，但已拿到的结果照样要用
    if _news_consecutive_fails >= _NEWS_CIRCUIT_THRESHOLD:
        if base:
            _news_cache[cache_key] = (base, time.time())
        return base

    try:
        from backend.engine.akshare_client import stock_news_em
        df = stock_news_em(symbol=query)
        _news_consecutive_fails = 0  # 成功，重置

        results = list(base)
        seen = {n["title"] for n in results if n.get("title")}
        fresh = []
        if df is not None and not df.empty:
            for _, row in df.iterrows():
                title = row.get("新闻标题", "")
                item = {
                    "title": title,
                    "content": row.get("新闻内容", ""),
                    "time": str(row.get("发布时间", "")),
                    "source": row.get("文章来源", ""),
                }
                fresh.append(item)
                if title and title in seen:      # 几路可能报同一条
                    continue
                seen.add(title)
                results.append(item)
        # 东财这次拉到的也存起来 —— 下次它被限流时，这些还在库里
        if fresh:
            try:
                from backend.engine import news_store
                news_store.save(fresh, source="东财")
            except Exception as e:
                logger.debug("东财新闻入库失败: %s", e)
        _news_cache[cache_key] = (results, time.time())
        return results
    except Exception as e:
        _news_consecutive_fails += 1
        if _news_consecutive_fails >= _NEWS_CIRCUIT_THRESHOLD:
            logger.warning("AkShare 新闻连续失败 %d 次，本轮选股跳过新闻拉取",
                           _news_consecutive_fails)
        else:
            logger.info("新闻拉取失败 %s（%d/%d）: %s",
                        symbol, _news_consecutive_fails, _NEWS_CIRCUIT_THRESHOLD, e)
        # 东财挂了不代表没新闻 —— 新闻库和公告已经拿到的照样用
        _news_cache[cache_key] = (base, time.time())
        return base


# ═══════════════════════════════════════════════════════════════════════
#  第 2 层 ─ LLM 批量新闻研判
# ═══════════════════════════════════════════════════════════════════════

# 一次 LLM 调用覆盖多少只标的。15 只挤在一个 prompt 时，模型输出会被截断
# （2026-10-22 实测「Unterminated string starting at: line 4 column 72」），
# 整批研判直接作废、当天所有候选都没有舆情因子。拆小 + 逐块容错更可靠。
#
# 2026-11-04 生产实测：`新闻批量评估：批次=2 并发=2 墙钟=46.5s 单批=46.5/12.4s`
# —— 批间并发已经生效，单批 60 只却要 46.5s，瓶颈是**每批塞进一个 prompt 的
# 标的数**，不是批数。批大小因此提成可配项（默认值必须与旧常量一致）：
#   QT_NEWS_LLM_BATCH_SIZE  覆盖批大小，只接受 5..200 的整数；
#                           空串/脏值/越界/布尔一律回退默认，绝不抛异常。
# 批大小一变，批数自动跟着变成 ceil(len(codes)/N)，并发数仍受
# QT_NEWS_LLM_WORKERS（默认 2、上限 4）与批数共同限制。
NEWS_LLM_BATCH_SIZE = 8          # 默认批大小 == 改动前的 _NEWS_BATCH_SIZE
_NEWS_BATCH_SIZE = NEWS_LLM_BATCH_SIZE   # 旧名保留：现有测试/调用方仍按它取默认
_NEWS_BATCH_SIZE_ENV = "QT_NEWS_LLM_BATCH_SIZE"
_NEWS_BATCH_SIZE_MIN = 5
_NEWS_BATCH_SIZE_MAX = 200
_NEWS_BATCH_ATTEMPTS = 2
# 台账写入的「熔断」：单次写入超过 SLOW 秒视为存储不可用，随后 RETRY 秒内跳过
_NEWS_USAGE_SLOW_SECONDS = 1.0
_NEWS_USAGE_RETRY_SECONDS = 30.0
_news_usage_skip_until = 0.0


def _resolve_news_batch_size() -> int:
    """算每批多少只：默认 ``NEWS_LLM_BATCH_SIZE``（8），只接受 5..200 的整数。

    与 ``_resolve_news_llm_workers`` 同一套口径：**永不抛异常**。空串、非数字
    （``abc`` / ``2.5``）、布尔、越界（``4`` / ``201``）都回退默认值，而不是
    夹到最近的合法值 —— 环境变量写错时行为应当是确定的默认值，不能是「离
    200 最近的那个数」（那会把一次 60 只的调用变成 200 只，更容易触发截断）。
    """
    default = NEWS_LLM_BATCH_SIZE
    raw = os.environ.get(_NEWS_BATCH_SIZE_ENV)
    if raw is None:
        return default
    if isinstance(raw, bool):        # int(True) == 1 会被误当成合法批大小
        return default
    try:
        text = str(raw).strip()
        if not text:                 # "" / "   " 当作没配
            return default
        size = int(text)             # "2.5"/"abc" 在这里抛 ValueError
    except (TypeError, ValueError):
        return default
    if size < _NEWS_BATCH_SIZE_MIN or size > _NEWS_BATCH_SIZE_MAX:
        return default
    return size


def _strip_json_fence(text: str) -> str:
    """去掉模型习惯性加的 ```json ... ``` 包裹。"""
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text or "")
    if fence:
        return fence.group(1).strip()
    return (text or "").strip()


def _iter_json_objects(text: str):
    """从可能被截断的 JSON 文本里逐个抠出完整的 ``{...}``（正确处理字符串内的括号）。"""
    depth = 0
    start = -1
    in_str = False
    escape = False
    for i, ch in enumerate(text):
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth:
                depth -= 1
                if depth == 0 and start >= 0:
                    yield text[start:i + 1]
                    start = -1


def _parse_news_items(content: str) -> list[dict]:
    """把 LLM 输出解析成 item 列表，容忍 markdown 包裹与整体截断。

    截断时不是整批作废，而是把已经完整的那些对象救回来 —— 15 只里救回 10 只，
    好过一只都没有。
    """
    import json as _json

    text = _strip_json_fence(content)
    if not text:
        return []

    try:
        data = _json.loads(text)
    except (ValueError, TypeError):
        data = None

    if isinstance(data, dict):
        data = data.get("items") or data.get("data") or [data]
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]

    recovered: list[dict] = []
    for chunk in _iter_json_objects(text):
        try:
            obj = _json.loads(chunk)
        except (ValueError, TypeError):
            continue
        if isinstance(obj, dict):
            recovered.append(obj)
    return recovered


def _build_news_prompt(news_blocks: list[str], codes: list[str]) -> str:
    news_text = "\n\n".join(news_blocks)
    return (
        f"你是一位专业的 A 股 / ETF 基金舆情分析师。\n"
        f"以下是 {len(codes)} 只候选标的的近期新闻标题，"
        f"请对每只做简短舆情判断。\n\n"
        f"{news_text}\n\n"
        f"请严格按以下 JSON 数组格式返回，不要输出其他内容：\n"
        f'[\n'
        f'  {{"code": "6位代码", "sentiment": "偏多/中性/偏空", '
        f'"risk_flag": false, "summary": "一句话≤30字"}}\n'
        f"]\n\n"
        f"规则：\n"
        f"- sentiment 只能是「偏多」、「中性」或「偏空」\n"
        f"- risk_flag 仅在出现暴雷/退市/违规/重大利空时设 true\n"
        f"- summary 聚焦核心判断，不超过 30 字\n"
        f"- 每只标的必须输出一行，不要省略、不要加解释"
    )


# ── provider 真实用量提取 ────────────────────────────────────────────
# 2026-11-04 审计：news_assess 的台账只有字符估算（``token_source`` 缺失），
# 而同进程里 ``screener._llm_multi_round_review`` / ``email_sender._llm_html``
# 都能从响应对象取到 provider 回传的用法并记 ``token_source="provider"``。
# 这是实现遗漏，不是网关限制：``ChatOpenAI.invoke`` 返回的 AIMessage 带
# ``usage_metadata``，部分网关只把它塞在 ``response_metadata["token_usage"]``。
#
# 两套键名都认：langchain 标准是 ``input_tokens`` / ``output_tokens``，
# 部分网关回 ``prompt_tokens`` / ``completion_tokens``。两段都能归一成非负
# 整数才算真值 —— 宁可记估算，也不把部分真值贴上 provider 的标签
# （与 ``llm_usage._resolve_token_source`` / ``screener._llm_usage_payload``
# 的口径一致）。
_USAGE_PROMPT_KEYS = ("input_tokens", "prompt_tokens")
_USAGE_COMPLETION_KEYS = ("output_tokens", "completion_tokens")


def _usage_token_number(value) -> int | None:
    """把 usage 里的一个 token 数字归一成非负 int；脏值返回 ``None``。

    与 ``screener._usage_token_number`` / ``llm_usage._token_value`` 同口径：
    ``None``、布尔值、负数、无法转 int 都算「没拿到」；``0`` 是合法值
    （例如空输出）。``int()`` 吃得下的数字字符串（``"120"``）按同一口径
    接受 —— 仓里既有的用量归一都是 ``int(value)``，这里不另立标准。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number >= 0 else None


def _usage_from_mapping(mapping) -> dict | None:
    """从一个 usage 映射里取**完整**的一对 token 数。

    返回归一后的 ``{"prompt_tokens": int, "completion_tokens": int}``；只有
    两段都拿到合法非负整数才返回，否则 ``None`` —— 部分真值不能冒充完整真值。
    键名先试 langchain 标准名，该键缺失或值是脏值（负数/布尔/非数字字符串）
    时再试另一套命名，避免「换个键名就整条降级成估算」。
    """
    if not isinstance(mapping, dict) or not mapping:
        return None

    def _first(keys):
        for key in keys:
            if key not in mapping:
                continue
            number = _usage_token_number(mapping.get(key))
            if number is not None:
                return number
        return None

    prompt_tokens = _first(_USAGE_PROMPT_KEYS)
    completion_tokens = _first(_USAGE_COMPLETION_KEYS)
    if prompt_tokens is None or completion_tokens is None:
        return None
    return {"prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens}


def _provider_usage(response) -> dict | None:
    """从 LLM 响应对象上取 provider 回传的真实用量。

    优先级（前者拿到完整一对就不再往下看）：

    1. ``response.usage_metadata`` —— langchain 标准位置；
    2. ``response.response_metadata["token_usage"]`` —— 部分网关只回这里。

    两段都拿到合法非负整数才算真值；缺一段、脏值、根本不是 dict、属性访问
    抛异常，一律返回 ``None``，由调用方回退字符估算。本函数**永不抛异常**：
    计量是旁路，不能让一次脏 metadata 把研判正文也弄丢。
    """
    if response is None:
        return None
    try:
        usage = _usage_from_mapping(getattr(response, "usage_metadata", None))
    except Exception:                   # usage_metadata 是脏对象 / 属性抛错
        usage = None
    if usage is not None:
        return usage
    try:
        metadata = getattr(response, "response_metadata", None)
        if isinstance(metadata, dict):
            return _usage_from_mapping(metadata.get("token_usage"))
    except Exception:                   # response_metadata 是脏对象
        pass
    return None


def _call_news_llm(prompt: str) -> tuple[str, dict | None]:
    """跑一次新闻研判 LLM，返回 ``(原始文本, provider 真实用量 | None)``。

    调用次数/参数与改动前完全一致：仍然只有一次 ``invoke``（不重试、不改
    ``max_tokens``、不改 prompt）。第二个返回值只是旁路信息，提取失败就意味着
    ``None``，由记账侧回退字符估算，绝不影响正文。
    """
    from backend.config import get_llm_config
    from langchain_openai import ChatOpenAI

    llm_cfg = get_llm_config()
    llm = ChatOpenAI(
        model=llm_cfg["quick_model"],
        base_url=llm_cfg["base_url"],
        api_key=llm_cfg["api_key"],
        temperature=0.3,
        max_tokens=2000,
        default_headers=llm_cfg.get("extra_headers"),
    )
    response = llm.invoke(prompt)
    return (getattr(response, "content", "") or ""), _provider_usage(response)


def _split_news_llm_reply(reply) -> tuple[object, dict | None]:
    """把 ``_call_news_llm`` 的返回值归一成 ``(正文, usage | None)``。

    正式实现返回 ``(text, usage)`` 二元组；历史打桩方/调用方仍可能按旧契约
    只返回 ``str``，此时按「没拿到真值」处理（``usage=None`` → 字符估算），
    保证既有测试与外部打桩不受返回值变化影响。usage 不是 dict 一律当没拿到。
    """
    if isinstance(reply, tuple) and len(reply) == 2:
        text, usage = reply
        return text, usage if isinstance(usage, dict) else None
    return reply, None


def _collect_news_blocks(candidates: list[dict]) -> list[tuple[str, str]]:
    """把候选整理成 ``[(code, 新闻块)]``，没新闻的跳过。"""
    blocks: list[tuple[str, str]] = []
    for c in candidates:
        code = str(c.get("code", "")).split(".")[0].zfill(6)
        name = c.get("name", code)
        headlines = c.get("news_headlines") or []

        # 如果候选里没有预先拉好的标题，现拉
        if not headlines:
            try:
                headlines = score_news_sentiment(
                    code, c.get("instrument_type")).get("headlines", [])
            except Exception:
                pass

        if not headlines:
            continue

        titles = "\n".join(
            f"  - {h['title']}（{h.get('time', '')[:16]}）"
            for h in headlines[:5]
        )
        blocks.append((code, f"【{code} {name}】\n{titles}"))
    return blocks


def _chunk_news_blocks(blocks: list[tuple[str, str]],
                       batch_size: int) -> list[list[tuple[str, str]]]:
    """按 ``batch_size`` 顺序切批，返回 ``[[(code, 新闻块), ...], ...]``。

    逐字保留旧实现 `for i in range(0, len(blocks), N): blocks[i:i+N]` 的切法：
    顺序不变、批数恒为 ``ceil(len(blocks)/N)``、每批不超过 N 只，空输入给空列表。
    ``batch_size`` 非法（<=0 / 非整数）时按 1 处理 —— 宁可多切几批，也不能让
    range 的步长变成 0 而抛异常或者把整批塞进一个 prompt。
    """
    try:
        size = int(batch_size)
    except (TypeError, ValueError):
        size = 1
    if size < 1:
        size = 1
    return [blocks[i:i + size] for i in range(0, len(blocks), size)]


# ── 批间并发配置 ─────────────────────────────────────────────────────
# 生产实测：15 只候选拆 2 批，两次 ChatOpenAI.invoke 各 15.2s，串行跑满
# 30.4s，占 run_screening 总耗时的 1/4。批次之间没有数据依赖（各自独立的
# prompt、独立解析），并发只压缩墙钟，不改变任何一批的输入与输出语义。
# 上限 4：再高对上游没有收益，反而更容易撞限流；坏值一律回退默认，绝不让
# 一个环境变量把选股流程弄挂。
_NEWS_LLM_WORKERS_ENV = "QT_NEWS_LLM_WORKERS"
_NEWS_LLM_DEFAULT_WORKERS = 2
_NEWS_LLM_MAX_WORKERS = 4


def _resolve_news_llm_workers(batch_count: int) -> int:
    """算实际并发数：默认 2，只接受 1..4，坏值/越界回退默认，绝不抛异常。

    ``99`` 这类超过上限的值也回退默认（而不是夹到 4）：环境变量写错时，行为
    应当是确定的默认值，而不是「离 4 最近的那个数」。
    """
    raw = os.environ.get(_NEWS_LLM_WORKERS_ENV)
    try:
        workers = int(raw) if raw is not None else _NEWS_LLM_DEFAULT_WORKERS
    except (TypeError, ValueError):
        workers = _NEWS_LLM_DEFAULT_WORKERS
    if workers < 1 or workers > _NEWS_LLM_MAX_WORKERS:
        workers = _NEWS_LLM_DEFAULT_WORKERS
    return max(1, min(workers, max(1, int(batch_count))))


class _BatchOutcome(NamedTuple):
    """一个批次的执行结果（附带计量/汇总日志需要的计数）。

    前三个字段就是旧实现的 ``(items, 秒数, 异常)`` 三元组；后两个是这次新加的：
    ``call_failures`` = 本批抛异常的尝试次数，``parse_failed`` = 本批一次都没
    解析出对象（用于汇总日志的「解析失败批 / 调用失败」）。
    """

    items: list[dict]
    elapsed: float
    error: Exception | None
    call_failures: int
    parse_failed: bool


def _news_llm_identity() -> tuple[str, str]:
    """取新闻研判用的 ``(model, provider)``，只读配置、不建客户端。

    口径与 ``get_llm_config()`` 一致：``quick_model`` + 小写化的 ``provider``，
    provider 缺失记 ``"unknown"``。这里不直接调 ``get_llm_config()`` 是因为它
    还会去 Mongo 的 ``api_keys`` 表补密钥，而记账只需要模型名/供应商；先读
    同源的 ``get_config()["llm"]``，只有拿不到模型名时才退回完整版。
    任何异常都回退 ``("", "unknown")`` —— 计量字段不值得让研判流程付出异常。
    """
    try:
        from backend.config import get_config

        cfg = (get_config() or {}).get("llm") or {}
        model = str(cfg.get("quick_model") or "")
        provider = str(cfg.get("provider") or "").strip().lower() or "unknown"
        if model:
            return model, provider
    except Exception:
        pass
    try:
        from backend.config import get_llm_config

        llm_cfg = get_llm_config()
        return (str(llm_cfg.get("quick_model") or ""),
                str(llm_cfg.get("provider") or "").strip().lower() or "unknown")
    except Exception:
        return "", "unknown"


def _news_usage_mongo_ready() -> bool:
    """上一次记账慢到不像「存储可用」时，30 秒内不再尝试写台账。

    ``llm_usage.record`` 内部每次都会 ``get_db()``，而 ``get_db()`` 没有负缓存：
    Mongo 不可达时每次都要重走一遍候选主机解析/连接超时（本机实测约 6.7s）。
    一轮选股有几十个批次，若不拦一下，光记账就能把 30 秒的研判拖成几分钟。

    这里不看 ``backend.db`` 的全局探测状态（``get_config()`` 之类也会顺带把
    它置成「不可用」，会把正常的记账一起误伤），而是用**自己上一次写入的
    耗时**判断：超过 ``_NEWS_USAGE_SLOW_SECONDS`` 就当存储不可用，跳过
    ``_NEWS_USAGE_RETRY_SECONDS`` 秒。台账只是旁路，这段时间的写入本来也会
    失败，跳过不丢任何有效数据；存储恢复后第一次写入很快，熔断自然解除。
    """
    return time.monotonic() >= _news_usage_skip_until


def _record_news_usage(prompt: str, content: str, latency_ms: int, *,
                       attempt: int, batch_size: int,
                       batch_index: int | None,
                       ok: bool, error: Exception | None = None,
                       usage: dict | None = None) -> None:
    """把一次新闻研判尝试写进 ``token_usage`` 台账（旁路，永不抛）。

    ``usage`` 是 ``_provider_usage`` 提取到的 provider 真实用量。**只有两段
    都拿到合法非负整数**才给 ``llm_usage.record`` 传 ``usage`` 并显式声明
    ``token_source="provider"``（此时落库的是 provider 的真实 prompt/completion
    tokens）；否则整条记录保持历史口径：不传 usage、不写 ``token_source``
    字段，token 由 ``llm_usage`` 按字符估算 —— 与改动前的文档结构逐键一致，
    绝不把估算值贴上 provider 的标签。

    其余字段（``scene="news_assess"``、``attempt``、``batch_size``、
    ``batch_index``、``ok``、``error``、``latency_ms``、``prompt_chars``、
    ``completion_chars``）一律不变。``llm_usage.record`` 自己已经吞异常；这里
    再包一层是为了将来它改成会抛时也不会把研判流程带崩 —— 计量失败只留一条
    debug 日志。``error`` 按 ``"异常类名: 消息"`` 截断到 200 字符。
    """
    global _news_usage_skip_until
    try:
        if not _news_usage_mongo_ready():
            return
        from backend.engine import llm_usage

        model, provider = _news_llm_identity()
        extra = {"attempt": attempt, "batch_size": batch_size}
        if batch_index is not None:
            extra["batch_index"] = batch_index
        # 这里再校验一次：调用方即使传了半截/脏 usage，也只回退估算，不会
        # 让一条「部分是估算、部分是真值」的记录冒充 provider。
        truth = _usage_from_mapping(usage)
        usage_fields = ({"usage": truth, "token_source": "provider"}
                        if truth is not None else {})
        write_started = time.monotonic()
        llm_usage.record(
            model=model,
            provider=provider,
            scene="news_assess",
            latency_ms=int(latency_ms),
            prompt_chars=len(prompt),
            completion_chars=len(content) if isinstance(content, str) else 0,
            ok=bool(ok),
            error=(None if error is None
                   else f"{type(error).__name__}: {error}"[:200]),
            extra=extra,
            **usage_fields,
        )
        if time.monotonic() - write_started >= _NEWS_USAGE_SLOW_SECONDS:
            _news_usage_skip_until = time.monotonic() + _NEWS_USAGE_RETRY_SECONDS
            logger.debug("新闻批量研判记账耗时异常（%.1fs），%.0fs 内暂停写台账",
                         time.monotonic() - write_started,
                         _NEWS_USAGE_RETRY_SECONDS)
    except Exception as e:              # 计量是旁路，绝不能影响研判
        logger.debug("新闻批量研判计量失败（已忽略）: %s: %s",
                     type(e).__name__, e)


def _assess_news_batch(codes: list[str], prompt: str,
                       batch_index: int | None = None) -> _BatchOutcome:
    """跑一个批次（批内保留原来的「失败重试一次」），返回 ``_BatchOutcome``。

    这是线程池的 worker，**承诺不抛异常**：任何一批出事都只把自己降级成空
    items，其余批次照常返回。``error`` 只用于上层日志，不影响控制流。

    每一次尝试（含重试）都会写一条台账：调用成功记 ``ok=True``（解析为空也
    算成功，completion 是模型真实返回的文本），抛异常记 ``ok=False``。成功
    尝试还会把 ``_call_news_llm`` 带回的 provider 真实用量一起交给
    ``_record_news_usage``；失败尝试没有用量，只记 ``ok=False`` + ``error``。
    """
    t0 = time.perf_counter()
    items: list[dict] = []
    last_error: Exception | None = None
    call_failures = 0

    for attempt in range(1, _NEWS_BATCH_ATTEMPTS + 1):
        started = time.perf_counter()
        try:
            # 二元组是正式实现的返回；旧打桩方返回 str 时 usage 记 None，
            # 走字符估算 —— 打桩契约不变。
            content, usage = _split_news_llm_reply(_call_news_llm(prompt))
        except Exception as e:          # 调用失败：本批降级，不连累其他批
            call_failures += 1
            last_error = e
            # 失败的调用没有 provider 用量：不传 usage，只记 ok=False + error
            _record_news_usage(
                prompt, "", int((time.perf_counter() - started) * 1000),
                attempt=attempt, batch_size=len(codes),
                batch_index=batch_index, ok=False, error=e)
            logger.warning(
                "新闻批量研判调用失败（第 %d/%d 次，%d 只）: %s: %s",
                attempt, _NEWS_BATCH_ATTEMPTS, len(codes),
                type(e).__name__, str(e)[:200])
            items = []
        else:
            _record_news_usage(
                prompt, content, int((time.perf_counter() - started) * 1000),
                attempt=attempt, batch_size=len(codes),
                batch_index=batch_index, ok=True, usage=usage)
            try:
                items = _parse_news_items(content)
            except Exception as e:      # 解析器自身出错也按本批失败降级
                last_error = e
                items = []
            else:
                last_error = None
        if items:
            return _BatchOutcome(items, time.perf_counter() - t0, None,
                                 call_failures, False)
        logger.warning(
            "新闻批量研判解析为空（第 %d/%d 次，%d 只：%s）",
            attempt, _NEWS_BATCH_ATTEMPTS, len(codes), ",".join(codes))

    # 只有「调用都成功、但两次都没解析出对象」才算解析失败批；调用抛异常的
    # 批次单独计入 call_failures，避免一次故障在两个数字里重复计数
    return _BatchOutcome([], time.perf_counter() - t0, last_error,
                         call_failures, call_failures == 0)


def _run_news_batches_concurrently(batches: list[tuple[list[str], str]],
                                   workers: int):
    """把各批提交到线程池，按**提交顺序**收集结果，返回 (outcomes, 实际并发)。

    顺序在这里定死：``futures`` 与 ``batches`` 同下标，收集时按下标遍历，
    与完成先后无关。线程池创建失败则退回串行（仍然不抛）。
    """
    outcomes: list = [None] * len(batches)
    try:
        pool = ThreadPoolExecutor(max_workers=workers)
    except Exception as e:              # 起不了线程（资源耗尽等）：退回串行
        logger.warning("新闻批量研判线程池创建失败，回退串行: %s: %s",
                       type(e).__name__, str(e)[:200])
        return [_assess_news_batch(c, p, i) for i, (c, p) in enumerate(batches)], 1

    futures: list = [None] * len(batches)
    submit_error: Exception | None = None
    try:
        for idx, (codes, prompt) in enumerate(batches):
            try:
                futures[idx] = pool.submit(_assess_news_batch, codes, prompt, idx)
            except Exception as e:      # 提交阶段出事：这一批按失败计，不重跑
                submit_error = e
                logger.warning("新闻批量研判提交失败（%d 只：%s）: %s: %s",
                               len(codes), ",".join(codes[:10]),
                               type(e).__name__, str(e)[:200])
    finally:
        # 不为慢批拖住调用方没有意义：这里已经没有任何超时语义，等全部结束
        pool.shutdown(wait=True)

    for idx, fut in enumerate(futures):
        if fut is None:
            err = submit_error or RuntimeError("批次未提交")
            outcomes[idx] = _BatchOutcome([], 0.0, err, 0, False)
            continue
        try:
            outcomes[idx] = fut.result()
        except Exception as e:          # _assess_news_batch 承诺不抛，兜底
            outcomes[idx] = _BatchOutcome([], 0.0, e, 0, False)
    return outcomes, workers


# ── 研判质量统计（只读观测，不参与研判）──────────────────────────────────
# 新闻批量研判每轮 20–46s，是选股链路唯一的固定网络成本，但「模型输出解析失败
# → 按无舆情处理」这条静默降级路径原先只写在日志里。这里把同一次调用的数字结构
# 化给 screener 用（`summary["news_quality"]`）；日志行保持原样，两个失败计数与
# 「新闻批量评估」日志同源 —— 不重新数一遍，否则口径迟早会漂。
_NEWS_LLM_STATS_LOCK = threading.Lock()
_LAST_NEWS_LLM_STATS: dict = {}


def _copy_news_llm_stats(stats: dict) -> dict:
    """浅拷贝一层不够：``batch_sizes`` 是 list，调用方 append 会改到内部状态。"""
    return dict(stats, batch_sizes=list(stats.get("batch_sizes") or []))


def last_news_llm_stats() -> dict:
    """返回最近一次新闻批量研判的统计**副本**；还没跑过时返回 ``{}``。

    键固定 7 个（``llm_batch_news_assessment`` 每次调用整组替换，空输入亦然）：

    - ``batches``：本次切出的批数；
    - ``workers``：实际并发数（单批 / 串行回退为 1，空输入为 0）；
    - ``scored``：最终返回 dict 的只数（真实覆盖；解析失败丢掉的不算）；
    - ``call_failed_batches``：批内调用抛异常的尝试次数（重试各记一次），与汇总
      日志的「调用失败=」同源；
    - ``parse_failed_batches``：模型回复没解析出任何对象的批数，与日志的
      「解析失败批=」同源；
    - ``wall_s``：批间并发段的墙钟（秒），不含合并与日志；
    - ``batch_sizes``：实际切出的批大小，顺序同批序；``sum()`` 即送进 prompt 的
      标的总数（日志「覆盖=x/y」里的 y）。

    返回副本：改返回值（含 ``batch_sizes`` 列表）不渗回模块状态。
    """
    with _NEWS_LLM_STATS_LOCK:
        if not _LAST_NEWS_LLM_STATS:
            return {}
        return _copy_news_llm_stats(_LAST_NEWS_LLM_STATS)


def _publish_news_llm_stats(*, batches: int, workers: int, scored: int,
                            call_failed_batches: int,
                            parse_failed_batches: int, wall_s: float,
                            batch_sizes) -> dict:
    """整组替换写入本轮统计：读的人要么看到完整的一组，要么仍看到上一组。

    数字全部来自调用方算好的变量（与汇总日志同一份），这里只做类型归一，不再
    重新数一遍。
    """
    stats = {
        "batches": int(batches),
        "workers": int(workers),
        "scored": int(scored),
        "call_failed_batches": int(call_failed_batches),
        "parse_failed_batches": int(parse_failed_batches),
        "wall_s": float(wall_s),
        "batch_sizes": [int(n) for n in batch_sizes],
    }
    with _NEWS_LLM_STATS_LOCK:
        _LAST_NEWS_LLM_STATS.clear()
        _LAST_NEWS_LLM_STATS.update(stats)
    return stats


def _reset_news_llm_stats() -> dict:
    """空输入的提前返回也写一条全 0 统计，否则上一轮的数字会冒充本轮。"""
    return _publish_news_llm_stats(
        batches=0, workers=0, scored=0, call_failed_batches=0,
        parse_failed_batches=0, wall_s=0.0, batch_sizes=[])


def llm_batch_news_assessment(candidates: list[dict]) -> dict[str, dict]:
    """分批并发把所有候选的新闻标题发给 LLM，返回 ``{code: 研判}``。

    每批最多 ``_resolve_news_batch_size()`` 只（默认 ``NEWS_LLM_BATCH_SIZE`` = 8，
    可用 ``QT_NEWS_LLM_BATCH_SIZE`` 配成 5..200），批数 = ``ceil(只数/批大小)``；
    批内失败重试一次，批间并发（默认 2 路，上限 4，``QT_NEWS_LLM_WORKERS`` 可配，
    且不超过批数）。并发**不合并 prompt**：每批的 prompt 与串行实现逐字一致，
    输出语义不变。

    批大小只影响「哪些标的落在同一个 prompt 里」，不改变任何一只的新闻块内容：
    默认配置下切批、prompt、合并结果与改动前逐字节相同。

    某批彻底失败只丢那几只（沿用「无舆情」缺失语义），其余批照常返回；全部
    失败返回空 dict，不向上抛异常（与串行实现一致）。结果按输入批次顺序合并，
    与串行时的 dict 顺序完全相同。

    每次调用都会整组替换 `last_news_llm_stats()` 的统计（空输入写全 0 统计），
    口径见该函数的文档。
    """
    if not candidates:
        _reset_news_llm_stats()
        return {}

    blocks = _collect_news_blocks(candidates)
    if not blocks:
        _reset_news_llm_stats()
        return {}

    # 一次调用只解析一次批大小：环境变量在同一次评估里不会前后两个值
    batch_size = _resolve_news_batch_size()

    # 先按原顺序切批、建 prompt（与串行实现同一份代码），再决定怎么跑
    batches: list[tuple[list[str], str]] = []
    for chunk in _chunk_news_blocks(blocks, batch_size):
        codes = [code for code, _ in chunk]
        prompt = _build_news_prompt([blk for _, blk in chunk], codes)
        batches.append((codes, prompt))

    workers = _resolve_news_llm_workers(len(batches))
    started = time.perf_counter()

    if len(batches) == 1 or workers <= 1:
        # 单批没有可并发的对象：不建线程池，别为它付线程启动/切换的钱
        concurrency = 1
        outcomes = [_assess_news_batch(codes, prompt, idx)
                    for idx, (codes, prompt) in enumerate(batches)]
    else:
        outcomes, concurrency = _run_news_batches_concurrently(batches, workers)

    wall = time.perf_counter() - started
    result: dict[str, dict] = {}
    failed_codes: list[str] = []
    failed_batches: list[tuple[list[str], Exception | None]] = []
    batch_elapsed: list[float] = []
    call_failures = 0
    parse_failed_batches = 0

    # 按批次顺序合并：并发完成顺序不定，但这里的顺序与串行实现一致
    for (codes, _prompt), outcome in zip(batches, outcomes):
        items, elapsed, error = outcome.items, outcome.elapsed, outcome.error
        batch_elapsed.append(elapsed)
        call_failures += outcome.call_failures
        if outcome.parse_failed:
            parse_failed_batches += 1
        if not items:
            failed_codes.extend(codes)
            failed_batches.append((codes, error))
            continue

        for item in items:
            code = str(item.get("code", "")).split(".")[0].zfill(6)
            if code not in codes:
                continue
            result[code] = {
                "sentiment": item.get("sentiment", "中性"),
                "risk_flag": bool(item.get("risk_flag", False)),
                "summary": str(item.get("summary", ""))[:60],
            }

    for codes, error in failed_batches:
        if error is not None:
            logger.warning(
                "新闻批量研判失败（%d 只：%s），按无舆情处理: %s: %s",
                len(codes), ",".join(codes[:10]),
                type(error).__name__, str(error)[:200])

    # 统计与下面这行日志用同一份变量：scored=failed 之外的真实覆盖，
    # 两个失败计数就是日志里的「调用失败」「解析失败批」。
    _publish_news_llm_stats(
        batches=len(batches), workers=concurrency, scored=len(result),
        call_failed_batches=call_failures,
        parse_failed_batches=parse_failed_batches, wall_s=wall,
        batch_sizes=[len(batch_codes) for batch_codes, _ in batches])

    logger.info(
        "新闻批量评估：批次=%d 批大小=%d 并发=%d 墙钟=%.1fs 单批=%ss 失败=%d "
        "覆盖=%d/%d 解析失败批=%d 调用失败=%d",
        len(batches), batch_size, concurrency, wall,
        "/".join(f"{d:.1f}" for d in batch_elapsed), len(failed_batches),
        len(result), len(blocks), parse_failed_batches, call_failures)

    if failed_codes:
        logger.warning(
            "LLM 新闻研判未覆盖 %d/%d 只标的（%s），这些标的按无舆情处理",
            len(failed_codes), len(blocks), ",".join(failed_codes[:10]))
    if result:
        logger.info("LLM 新闻研判完成，%d/%d 只标的", len(result), len(blocks))
    return result
