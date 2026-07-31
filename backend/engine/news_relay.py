"""第三方中转的新闻源（可选，配了才启用）。

为什么只用它取新闻、不用它取行情
──────────────────────────────
这是个第三方中转，数据经过它手上。对**文本**来说这个风险可控：新闻被改了
你自己读得出来，而且它只是喂给大模型做定性判断，不参与任何数值计算。
对**价格**就完全不同 —— K线被动几个点，因子评分、止损线、回测结果全跟着
错，行情数据又没有校验手段，你根本发现不了。所以这里刻意只暴露新闻和公告，
不提供 K线/资金流/交易日历，那些继续走东财/新浪/腾讯/同花顺那条链路。

它比东财的个股新闻强在哪（实测）
──────────────────────────────
东财 stock_news_em 一只股票只给 10 条，而且常常是「10只个股大宗交易超5000万元」
这种和标的无关的噪音。中转这边：长篇新闻 800 条/天（带来源）、快讯 200 条/源/天、
公告可按标的取。对 ETF 尤其有用 —— 你要的本来就是行业新闻和成分股龙头的公告。

没配 NEWS_RELAY_URL / NEWS_RELAY_KEY 时整个模块静默不启用。
"""
from __future__ import annotations

import logging
import os
import threading
import time

logger = logging.getLogger(__name__)

_session = None
_lock = threading.Lock()
_cache: dict[str, tuple] = {}
CACHE_TTL = 1800          # 新闻半小时内不重复拉
TIMEOUT = 45

# 白名单。只放**不参与数值计算**的接口：
#   news/major_news/anns_d  新闻与公告，纯文本，被改了自己读得出来
#   fund_portfolio/index_weight  ETF 成分股 —— 它只决定「去查哪几只股票的新闻」，
#     不进任何计算；被改了顶多是查错公司，而且成分股一眼就能看出不对
# K线/资金流/复权因子这些一律不走这里：价格被动几个点，因子评分、止损线、
# 回测全跟着错，而且没有任何征兆。
_ALLOWED = {"news", "major_news", "anns_d", "fund_portfolio", "index_weight"}


def _endpoints() -> list[tuple[str, str]]:
    """支持配两个中转 —— 实测两家能力不同（方案一没有 fund_portfolio），
    而且它们都会不定时抽风，有备份才不至于一起哑掉。"""
    out = []
    for u, k in (("NEWS_RELAY_URL", "NEWS_RELAY_KEY"),
                 ("NEWS_RELAY_URL2", "NEWS_RELAY_KEY2")):
        url, key = os.getenv(u, "").strip(), os.getenv(k, "").strip()
        if url and key:
            out.append((url, key))
    return out


def enabled() -> bool:
    return bool(_endpoints())


def _get_session():
    global _session
    if _session is None:
        import requests
        s = requests.Session()
        s.trust_env = False                       # 别走系统代理
        s.proxies = {"http": "", "https": ""}
        _session = s
    return _session


# 大盘指数：走中转是**最后兜底**，而且调用方必须自己做数据校验。
# 之所以给它开口子：指数只用于「今天开不开仓」这一个开关，被改了不会
# 悄悄污染个股的因子评分和止损线；而且指数可以和其它源对账、跳变也查得出来。
# 个股价格仍然绝不走这里 —— 那个没有任何校验手段。
_GUARDED = {"index_daily"}


def _raw_call(api: str, params: dict) -> list[dict]:
    """受控接口（目前只有大盘指数）。调用方负责校验数据合理性。"""
    if api not in _GUARDED:
        raise ValueError(f"_raw_call 只开放 {sorted(_GUARDED)}，拒绝 {api}")
    return _call(api, params, _guarded=True)


def _call(api: str, params: dict, _guarded: bool = False) -> list[dict]:
    if not _guarded and api not in _ALLOWED:
        raise ValueError(f"news_relay 只允许新闻/成分股类接口，拒绝 {api}")
    eps = _endpoints()
    if not eps:
        return []
    last_err = None
    for url, key in eps:
        try:
            r = _get_session().post(
                url, headers={"X-API-Key": key},
                json={"api_name": api, "token": key, "params": params, "fields": ""},
                timeout=TIMEOUT)
            d = r.json()
            if d.get("code") != 0:
                last_err = RuntimeError(f"{api}: {str(d.get('msg'))[:100]}")
                continue
            data = d.get("data") or {}
            cols, items = data.get("fields") or [], data.get("items") or []
            if items:
                return [dict(zip(cols, it)) for it in items]
            last_err = last_err or RuntimeError(f"{api}: 返回空")
        except Exception as e:
            last_err = e
    if last_err:
        raise last_err
    return []


FAIL_TTL = 60             # 失败只短暂记住，别把「这次没拿到」当成「今天没新闻」


def _cached(key: str, fn):
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[1] < (CACHE_TTL if hit[0] else FAIL_TTL):
            return hit[0]
    try:
        val = fn()
    except Exception as e:
        # 瞬时失败缓存 30 分钟会让系统半小时「看不见新闻」，而且毫无征兆。
        # 空结果按 FAIL_TTL 短缓存，下次调用就会重试。
        logger.info("中转新闻拉取失败 %s: %s", key, str(e)[:100])
        val = []
    with _lock:
        _cache[key] = (val, time.time())
    return val


def _recent_window(days: int = 2) -> tuple[str, str]:
    from datetime import datetime, timedelta
    now = datetime.now()
    return ((now - timedelta(days=days)).strftime("%Y-%m-%d 00:00:00"),
            now.strftime("%Y-%m-%d %H:%M:%S"))


WINDOW_DAYS = 3           # 固定窗口：所有调用共用一个缓存键，一次上游请求就够


def market_news(days: int = WINDOW_DAYS, limit: int = 400) -> list[dict]:
    """全市场长篇新闻。一次拉回来给所有标的共用，别按标的重复请求。

    窗口固定：status() 和 sector_news() 用不同 days 会产生不同缓存键，
    等于对上游多打几次 —— 这个中转本来就不稳。
    """
    start, end = _recent_window(WINDOW_DAYS)
    rows = _cached(f"major:{start[:10]}",
                   lambda: _call("major_news", {"start_date": start, "end_date": end}))
    return [{"title": r.get("title", ""), "content": r.get("content", ""),
             "time": str(r.get("pub_time", "")), "source": r.get("src", ""),
             "url": r.get("url", "")}
            for r in rows[:limit]]


def sector_news(keyword: str, days: int = 3, limit: int = 20) -> list[dict]:
    """从全市场新闻里挑出跟这个行业/主题相关的。

    中转没有按关键词检索的接口，所以一次性拉回全市场新闻在本地过滤 ——
    反正 800 条/天的量本来就要缓存复用，按标的逐个请求才是浪费。
    """
    if not keyword:
        return []
    kw = str(keyword).strip()
    if not kw:
        return []
    # major_news 只返回 title/pub_time/src/url，没有正文，所以只能按标题匹配
    out = []
    for n in market_news(days=days):
        if kw in n["title"]:
            out.append(n)
            if len(out) >= limit:
                break
    return out


def announcements(ts_code: str, days: int = 30, limit: int = 10) -> list[dict]:
    """某只标的的公司公告。ts_code 形如 600519.SH。"""
    from datetime import datetime, timedelta
    if not ts_code:
        return []
    end = datetime.now().strftime("%Y%m%d")
    start = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")
    rows = _cached(f"anns:{ts_code}:{start}",
                   lambda: _call("anns_d", {"ts_code": ts_code,
                                            "start_date": start, "end_date": end}))
    return [{"title": r.get("title", ""), "time": str(r.get("ann_date", "")),
             "source": f"{r.get('name', '')}公告", "content": r.get("ann_type", ""),
             "url": ""}
            for r in rows[:limit]]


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
    try:
        rows = _call("fund_portfolio", {"ts_code": ts_code})
    except Exception as e:
        logger.info("取 %s 成分股失败: %s", ts_code, str(e)[:90])
        rows = []
    out = []
    if rows:
        latest = max(str(r.get("end_date") or "") for r in rows)
        cur = [r for r in rows if str(r.get("end_date") or "") == latest]
        cur.sort(key=lambda r: float(r.get("stk_mkv_ratio") or 0), reverse=True)
        for r in cur:
            sym = str(r.get("symbol") or "").strip()
            if not sym:
                continue
            out.append({"ts_code": sym, "code": sym.split(".")[0],
                        "weight": float(r.get("stk_mkv_ratio") or 0),
                        "period": latest})
    with _lock:
        _cache[key] = (out, time.time())
    return out[:top]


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


def to_ts_code(code: str) -> str:
    """600519 → 600519.SH。中转的公告接口要带交易所后缀。"""
    c = str(code).split(".")[0].zfill(6)
    return c + (".SH" if c.startswith(("5", "6", "9")) else ".SZ")


def status() -> dict:
    """中转健康状况。

    实测这个中转会**静默返回空**：HTTP 200、code 0、items 为空，几分钟前
    还是 800 条。这比报错更难发现 —— 系统会以为「今天没新闻」。所以这里
    要把「没配置」「拿到 0 条」「报错」三种情况分开报，别混成一个 0。
    """
    if not enabled():
        return {"enabled": False, "healthy": False,
                "message": "未配置 NEWS_RELAY_URL / NEWS_RELAY_KEY"}
    try:
        n = len(market_news())
        return {
            "enabled": True,
            "healthy": n > 0,
            "market_news": n,
            "cache_entries": len(_cache),
            "allowed_apis": sorted(_ALLOWED),
            "message": ("正常" if n else
                        "中转返回 0 条（它会静默返回空，不报错）—— 新闻会退回东财"),
            "note": "仅用于新闻与公告；行情数据不走这里，价格被改了不会有征兆",
        }
    except Exception as e:
        return {"enabled": True, "healthy": False, "error": str(e)[:120]}
