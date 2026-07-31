"""新闻落库累积。

为什么要存
────────
每个源单次只给一个快照：东财关键词 10 条、新浪/同花顺快讯 20 条、中转
长篇 800 条/天。分析时现拉现用，拿到多少全看那一刻各家给不给 —— 中转
还会静默返回空。结果就是「新闻少、不全」，而且时好时坏没法预期。

存下来就变成累积量：每次拉取都往库里加，分析时按关键词从库里检索。
跑一周就有一周的量，跑一个月就有一个月，任何单一源当天抽风都不影响。
这和 K线落库是同一个思路 —— 攒下来的是自己的数据。

去重
────
各源会报同一条新闻，用 标题+日期 做主键天然去重；同一条被多个源报到时
记下所有来源，反而是可信度信号。
"""
from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

COLL = "news_items"
_index_ready = False
KEEP_DAYS = 90            # 只留最近三个月，再久对选股没意义


def _coll():
    from backend.db import get_db
    db = get_db()
    if db is None:
        return None
    global _index_ready
    c = db[COLL]
    if not _index_ready:
        try:
            c.create_index([("date", -1)])
            c.create_index([("title", 1)])
            _index_ready = True
        except Exception as e:
            logger.debug("news_items 建索引失败: %s", e)
    return c


def _norm_time(t) -> str:
    """各源时间格式五花八门，统一成 YYYY-MM-DD HH:MM:SS。"""
    s = str(t or "").strip()
    if not s:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    s = s.replace("/", "-").replace("T", " ")
    m = re.search(r"(\d{4})-?(\d{2})-?(\d{2})[ ]?(\d{2})?:?(\d{2})?:?(\d{2})?", s)
    if not m:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    y, mo, d, h, mi, sec = m.groups()
    return f"{y}-{mo}-{d} {h or '00'}:{mi or '00'}:{sec or '00'}"


def _key(title: str, date: str) -> str:
    """标题+日期做主键。标题里的空白差异不该算成两条。"""
    t = re.sub(r"\s+", "", str(title or ""))[:120]
    return hashlib.md5(f"{t}|{date[:10]}".encode("utf-8")).hexdigest()


def save(items: list[dict], source: str = "") -> int:
    """写入新闻，按 标题+日期 去重。返回新增条数。"""
    c = _coll()
    if c is None or not items:
        return 0
    from pymongo import UpdateOne
    ops, now = [], datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for it in items:
        title = str(it.get("title") or "").strip()
        if not title:
            continue
        t = _norm_time(it.get("time"))
        src = str(it.get("source") or source or "").strip()
        ops.append(UpdateOne(
            {"_id": _key(title, t)},
            {"$setOnInsert": {"title": title[:300],
                              "content": str(it.get("content") or "")[:2000],
                              "time": t, "date": t[:10], "url": it.get("url", ""),
                              "first_seen": now},
             # 同一条被多个源报到 —— 记下来，本身就是可信度信号
             "$addToSet": {"sources": src} if src else {"sources": "未知"}},
            upsert=True))
    if not ops:
        return 0
    try:
        r = c.bulk_write(ops, ordered=False)
        return r.upserted_count or 0
    except Exception as e:
        logger.warning("写入新闻库失败: %s", e)
        return 0


def search(keyword: str = "", days: int = 7, limit: int = 30) -> list[dict]:
    """按关键词从库里检索。keyword 为空则返回最近的全部。"""
    c = _coll()
    if c is None:
        return []
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    q: dict = {"date": {"$gte": since}}
    kw = str(keyword or "").strip()
    if kw:
        esc = re.escape(kw)
        q["$or"] = [{"title": {"$regex": esc}}, {"content": {"$regex": esc}}]
    try:
        rows = list(c.find(q, {"_id": 0}).sort("time", -1).limit(limit))
    except Exception as e:
        logger.warning("检索新闻库失败: %s", e)
        return []
    return [{"title": r.get("title", ""), "content": r.get("content", ""),
             "time": r.get("time", ""), "url": r.get("url", ""),
             "source": "、".join(r.get("sources") or []) or "未知"}
            for r in rows]


def prune(keep_days: int = KEEP_DAYS) -> int:
    """清掉过期新闻。三个月前的对选股没有意义，白占空间。"""
    c = _coll()
    if c is None:
        return 0
    cutoff = (datetime.now() - timedelta(days=keep_days)).strftime("%Y-%m-%d")
    try:
        return c.delete_many({"date": {"$lt": cutoff}}).deleted_count
    except Exception as e:
        logger.warning("清理新闻库失败: %s", e)
        return 0


def stats() -> dict:
    c = _coll()
    if c is None:
        return {"available": False}
    try:
        from backend.db import get_db
        total = c.estimated_document_count()
        size_mb = 0.0
        try:
            size_mb = round(get_db().command("collStats", COLL).get("size", 0)
                            / 1024 / 1024, 2)
        except Exception:
            pass
        oldest = newest = None
        if total:
            newest = c.find({}, {"date": 1}).sort("date", -1).limit(1)[0]["date"]
            oldest = c.find({}, {"date": 1}).sort("date", 1).limit(1)[0]["date"]
        today = datetime.now().strftime("%Y-%m-%d")
        return {"available": True, "total": total, "size_mb": size_mb,
                "oldest": oldest, "newest": newest,
                "today": c.count_documents({"date": today})}
    except Exception as e:
        logger.warning("新闻库统计失败: %s", e)
        return {"available": False}
