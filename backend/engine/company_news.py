"""公司公告与 ETF 重仓股 —— 全部走东财直连。

来龙去脉
────────
这里原本是第三方中转的兜底层（news_relay）。2026-08-03 两家中转的
token 同时过期，公告、ETF 成分股都随之下线。后来逐一找到东财的免费
直连接口顶上：

- 公告：stock_notice_report 一次拿回某天全市场公告（约 1570 条），
  本地按代码过滤 —— 免费、不要权限、和 K 线同一套熔断退避
- ETF 重仓股：fund_portfolio_hold_em 直接给出占净值比例

两家中转均不再续用（2026-08 移除），本模块就是移除后剩下的部分：
所有数据都从东财拿、落 Mongo 缓存，不经过任何第三方转手。
"""
from __future__ import annotations

import logging
import threading
import time

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_cache: dict[str, tuple] = {}     # 持仓缓存：key -> (holdings, ts)
FAIL_TTL = 60                     # 失败/空结果只短缓存，下次调用就重试


def to_ts_code(code: str) -> str:
    """600519 → 600519.SH。公告接口要带交易所后缀。"""
    c = str(code).split(".")[0].zfill(6)
    return c + (".SH" if c.startswith(("5", "6", "9")) else ".SZ")


# ── 公告：东财按天取全市场，本地按代码过滤 ──────────────────────────

_ANN_DAY_CACHE: dict[str, tuple] = {}     # date -> (按代码分组的公告, ts)
_ANN_TTL = 3600
# 往前翻几天。东财接口是「某天全市场」不是「某只标的近N天」，翻一天就是
# 一次全市场请求（1570 条），所以别翻太多 —— 系统每天跑，3 天足够覆盖。
ANN_LOOKBACK_DAYS = 3


def announcements(ts_code: str, days: int = 30, limit: int = 10) -> list[dict]:
    """某只标的的公司公告。ts_code 形如 600519.SH。"""
    if not ts_code:
        return []
    code = str(ts_code).split(".")[0].zfill(6)
    return _announcements_from_em(code, days, limit)


def _announcements_from_em(code: str, days: int, limit: int) -> list[dict]:
    """东财全市场公告，按天取一次、本地按代码过滤。

    接口是「某天全市场」而不是「某只标的近30天」，所以按天缓存：一天的
    1570 条拿一次，之后所有标的都从内存里查，不再产生请求。
    """
    from datetime import datetime, timedelta
    out: list[dict] = []
    for i in range(min(days, ANN_LOOKBACK_DAYS)):
        day = (datetime.now() - timedelta(days=i)).strftime("%Y%m%d")
        with _lock:
            hit = _ANN_DAY_CACHE.get(day)
        if hit and time.time() - hit[1] < _ANN_TTL:
            by_code = hit[0]
        else:
            by_code = {}
            try:
                from backend.engine.akshare_client import stock_notice_report
                df = stock_notice_report(date=day)
            except Exception as e:
                logger.debug("东财公告 %s 失败: %s", day, str(e)[:70])
                df = None
            if df is not None and len(df) and "代码" in df.columns:
                for _, r in df.iterrows():
                    c = str(r.get("代码") or "").zfill(6)
                    by_code.setdefault(c, []).append({
                        "title": str(r.get("公告标题") or ""),
                        "time": str(r.get("公告日期") or "")[:10],
                        "source": f"{r.get('名称', '')}公告",
                        "content": str(r.get("公告类型") or ""),
                        "url": str(r.get("网址") or ""),
                    })
            with _lock:
                _ANN_DAY_CACHE[day] = (by_code, time.time())
        out.extend(by_code.get(code, []))
        if len(out) >= limit:
            break
    return out[:limit]


# ── ETF 重仓股：东财 + Mongo 缓存 ───────────────────────────────────

HOLDINGS_COLL = "etf_holdings"
HOLDINGS_TTL = 7 * 86400      # 成分股按季度披露，缓存一周足够


def etf_constituents(code: str, top: int = 6) -> list[dict]:
    """ETF 的前 N 大重仓股。

    这是「行业巨头新闻」的关键：以前只能拿行业关键词去搜（酒ETF→搜「酒」），
    现在能直接知道它重仓的是茅台 17.5%、五粮液 15.6%、泸州老窖 12.1%，
    去取这几家真实的公告和新闻。
    """
    ts_code = to_ts_code(code)
    key = f"holdings:{ts_code}"
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[1] < (HOLDINGS_TTL if hit[0] else FAIL_TTL):
            return hit[0][:top]
    disk = _holdings_from_db(ts_code)
    if disk is not None:
        with _lock:
            _cache[key] = (disk, time.time())
        return disk[:top]

    out = _holdings_from_em(code)
    with _lock:
        _cache[key] = (out, time.time())
    if out:
        _holdings_to_db(ts_code, out)
    return out[:top]


def _holdings_from_em(code: str) -> list[dict]:
    """东财的基金持仓明细。列名是中文，权重是「占净值比例」（百分数）。"""
    try:
        from backend.engine.akshare_client import fund_portfolio_hold_em
        df = fund_portfolio_hold_em(str(code).split(".")[0].zfill(6))
    except Exception as e:
        logger.info("东财成分股 %s 失败: %s", code, str(e)[:90])
        return []
    if df is None or not len(df) or "股票代码" not in df.columns:
        return []
    out = []
    for _, r in df.iterrows():
        sym = str(r.get("股票代码") or "").strip()
        if not sym.isdigit():
            continue
        try:
            w = float(r.get("占净值比例") or 0)
        except (TypeError, ValueError):
            continue
        out.append({"ts_code": to_ts_code(sym), "code": sym.zfill(6),
                    "weight": w, "name": str(r.get("股票名称") or ""),
                    "period": str(r.get("季度") or ""), "src": "东财"})
    out.sort(key=lambda x: x["weight"], reverse=True)
    return out


def _holdings_from_db(ts_code: str) -> list[dict] | None:
    """成分股按季度披露，内存缓存却活不过一次重启。

    进程内缓存在开发期几乎永远是冷的（改一次代码就 reload），而每查一只
    要 8~12 秒。落库之后重启不用重查。
    """
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return None
        doc = db[HOLDINGS_COLL].find_one({"_id": ts_code})
        if not doc or not doc.get("holdings"):
            return None
        if time.time() - float(doc.get("at") or 0) > HOLDINGS_TTL:
            return None
        return doc["holdings"]
    except Exception:
        return None


def _holdings_to_db(ts_code: str, holdings: list[dict]) -> None:
    try:
        from backend.db import get_db
        db = get_db()
        if db is not None:
            db[HOLDINGS_COLL].update_one(
                {"_id": ts_code},
                {"$set": {"holdings": holdings, "at": time.time()}}, upsert=True)
    except Exception as e:
        logger.debug("成分股落库失败 %s: %s", ts_code, e)


def leader_news(etf_code: str, top: int = 4, per: int = 4) -> list[dict]:
    """ETF 重仓股的公告 —— 「行业巨头的公告」这个需求的正解。"""
    items = []
    for h in etf_constituents(etf_code, top=top):
        anns = announcements(h["ts_code"], limit=per)
        for a in anns:
            a = dict(a)
            a["source"] = f"{a.get('source', '')}·{etf_code}重仓{h['weight']:.1f}%"
            items.append(a)
    return items
