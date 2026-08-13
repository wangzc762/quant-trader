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


# 免费快讯源，都不需要任何账号权限。实测单次返回量（2026-08-06）：
#   东财 200 条 / 富途 50 / 新浪 20 / 同花顺 20 / 财联社 20 / 新闻联播 15
# 原来只用了新浪和同花顺两个，一次 40 条；而中转那几个源的 token 早已失效，
# 每次汇集还要各调一遍再报「token已过期」。
_AK_SOURCES = [
    ("stock_info_global_em", "东财快讯"),
    ("stock_info_global_cls", "财联社电报"),
    ("stock_info_global_futu", "富途快讯"),
    ("stock_info_global_sina", "新浪快讯"),
    ("stock_info_global_ths", "同花顺快讯"),
]


def _from_akshare() -> list[tuple[list[dict], str]]:
    """免费快讯源。各家是彼此独立的上游，一家被封不影响其他。"""
    out = []
    import akshare as ak
    for fn_name, label in _AK_SOURCES:
        try:
            fn = getattr(ak, fn_name, None)
            if fn is None:
                continue                      # 不同 akshare 版本函数集不同
            df = fn()
            if df is None or df.empty:
                continue
            items = []
            for _, r in df.iterrows():
                # 各家列名不一：标题/内容/摘要、发布时间/时间/发布日期
                title = str(r.get("标题") or str(r.get("内容", ""))[:60])
                body = str(r.get("内容") or r.get("摘要") or "")
                ts = str(r.get("发布时间") or r.get("时间")
                         or r.get("发布日期") or "")
                if not title.strip():
                    continue
                items.append({"title": title, "content": body,
                              "time": ts, "url": str(r.get("链接", ""))})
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
