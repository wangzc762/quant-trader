"""
选股阶段新闻情绪分析

第1层：关键词情绪评分（无LLM，~0.1s/只）
  - 通过 AKShare 拉取东方财富个股新闻
  - 扫描标题+摘要，匹配利好/利空关键词，输出 [0,1] 分数

第2层：LLM 批量新闻研判（1 次 LLM 调用，覆盖所有 top_n）
  - 将 top_n 候选的新闻标题打包成一个 prompt
  - LLM 返回每只标的的舆情方向 + 风险预警
"""
from __future__ import annotations

import copy
import logging
import re
import time
from datetime import datetime, timedelta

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
_NEWS_BATCH_SIZE = 8
_NEWS_BATCH_ATTEMPTS = 2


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


def _call_news_llm(prompt: str) -> str:
    """跑一次新闻研判 LLM，返回原始文本（抽出来便于测试打桩）。"""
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
    return (llm.invoke(prompt).content or "")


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


def llm_batch_news_assessment(candidates: list[dict]) -> dict[str, dict]:
    """分批把所有候选的新闻标题发给 LLM，返回 ``{code: 研判}``。

    每批最多 ``_NEWS_BATCH_SIZE`` 只，失败重试一次；某批彻底失败只丢那几只，
    不影响其他批次。全部失败返回空 dict（不影响选股流程）。
    """
    if not candidates:
        return {}

    blocks = _collect_news_blocks(candidates)
    if not blocks:
        return {}

    result: dict[str, dict] = {}
    failed_codes: list[str] = []

    for i in range(0, len(blocks), _NEWS_BATCH_SIZE):
        chunk = blocks[i:i + _NEWS_BATCH_SIZE]
        codes = [code for code, _ in chunk]
        prompt = _build_news_prompt([blk for _, blk in chunk], codes)

        items: list[dict] = []
        for attempt in range(1, _NEWS_BATCH_ATTEMPTS + 1):
            try:
                items = _parse_news_items(_call_news_llm(prompt))
            except Exception as e:
                logger.warning(
                    "新闻批量研判调用失败（第 %d/%d 次，%d 只）: %s",
                    attempt, _NEWS_BATCH_ATTEMPTS, len(codes), e)
                items = []
            if items:
                break
            logger.warning(
                "新闻批量研判解析为空（第 %d/%d 次，%d 只：%s）",
                attempt, _NEWS_BATCH_ATTEMPTS, len(codes), ",".join(codes))

        if not items:
            failed_codes.extend(codes)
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

    if failed_codes:
        logger.warning(
            "LLM 新闻研判未覆盖 %d/%d 只标的（%s），这些标的按无舆情处理",
            len(failed_codes), len(blocks), ",".join(failed_codes[:10]))
    if result:
        logger.info("LLM 新闻研判完成，%d/%d 只标的", len(result), len(blocks))
    return result
