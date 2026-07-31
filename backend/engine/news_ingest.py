"""多源新闻汇集。

单个源给的量都不大，而且各自会挂：东财关键词 10 条且经常被限流、
中转 800 条/天但会静默返回空、新浪/同花顺快讯各 20 条。任何一个都
撑不起「新闻要全」这件事。

这里把所有能拿到的一次性收进新闻库，谁挂了都不影响其余的。收进去之后
分析从库里检索 —— 量是累积的，不再取决于某一刻某一家给不给。
"""
from __future__ import annotations

import logging
import threading
import time

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_last_run = 0.0
MIN_INTERVAL = 900        # 15 分钟内不重复汇集


def _from_relay() -> list[tuple[list[dict], str]]:
    out = []
    try:
        from backend.engine import news_relay
        if not news_relay.enabled():
            return []
        m = news_relay.market_news()
        if m:
            out.append((m, "中转·长篇"))
        for src in ("wallstreetcn", "10jqka", "eastmoney"):
            try:
                rows = news_relay._cached(
                    f"flash:{src}",
                    lambda src=src: news_relay._call("news", {
                        "src": src, **dict(zip(("start_date", "end_date"),
                                               news_relay._recent_window(1)))}))
                if rows:
                    out.append(([{"title": (r.get("title") or
                                            str(r.get("content", ""))[:60]),
                                  "content": r.get("content", ""),
                                  "time": r.get("datetime", ""), "url": ""}
                                 for r in rows], f"中转·{src}"))
            except Exception as e:
                logger.debug("中转快讯 %s 失败: %s", src, e)
    except Exception as e:
        logger.debug("中转新闻汇集失败: %s", e)
    return out


def _from_akshare() -> list[tuple[list[dict], str]]:
    """新浪/同花顺的全球快讯 —— 和东财是各自独立的上游，东财被封时它们还活着。"""
    out = []
    import akshare as ak
    for fn_name, label, cols in [
        ("stock_info_global_sina", "新浪快讯", ("时间", "内容")),
        ("stock_info_global_ths", "同花顺快讯", ("发布时间", "标题", "内容")),
    ]:
        try:
            fn = getattr(ak, fn_name, None)
            if fn is None:
                continue
            df = fn()
            if df is None or df.empty:
                continue
            items = []
            for _, r in df.iterrows():
                title = str(r.get("标题") or str(r.get("内容", ""))[:60])
                items.append({"title": title,
                              "content": str(r.get("内容", "")),
                              "time": str(r.get("发布时间") or r.get("时间", "")),
                              "url": str(r.get("链接", ""))})
            if items:
                out.append((items, label))
        except Exception as e:
            logger.debug("%s 拉取失败: %s", label, e)
    return out


def ingest(force: bool = False) -> dict:
    """把各源新闻收进库。15 分钟内重复调用直接跳过。"""
    global _last_run
    with _lock:
        if not force and time.time() - _last_run < MIN_INTERVAL:
            return {"skipped": True, "reason": f"{MIN_INTERVAL // 60} 分钟内已汇集过"}
        _last_run = time.time()

    from backend.engine import news_store

    added, detail = 0, {}
    for items, label in (_from_relay() + _from_akshare()):
        n = news_store.save(items, source=label)
        added += n
        detail[label] = {"取到": len(items), "新增": n}

    if not detail:
        logger.info("新闻汇集：所有源都没拿到数据")
    else:
        logger.info("新闻汇集：新增 %d 条（%s）", added,
                    "、".join(f"{k} {v['新增']}/{v['取到']}" for k, v in detail.items()))
    return {"added": added, "sources": detail, **news_store.stats()}
