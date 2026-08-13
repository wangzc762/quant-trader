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


# 受控接口：走中转但调用方必须自己做数据校验/标注。逐个说明为什么能开：
#
#   index_daily  大盘指数。只用于「今天开不开仓」这一个开关，且能和新浪/腾讯
#                对账、跳变查得出来（market_regime._sane 有三道检查）。
#   moneyflow    资金流。进「主力资金流」因子，但有两道硬校验：分项买边合计
#                必须等于卖边合计，且必须与本地 K线库的成交额吻合（见
#                fund_flow._flow_from_row，对不上就整行不采用）。这不是空话
#                —— 实测该接口的 net_mf_amount 字段与同一行分项矛盾到符号相反，
#                就是靠这个口径对账查出来的，那个字段现已弃用。
#   cyq_perf     筹码分布。目前只落库不投票，先攒数据看 IC。
#
# 个股 K线/复权因子仍然绝不走这里：价格被改几个点，均线、ATR止损、回测
# 全跟着错，而且没有任何校验手段。那条链路走东财→新浪→腾讯→同花顺。
_GUARDED = {"index_daily", "moneyflow", "cyq_perf"}


def _raw_call(api: str, params: dict, min_rows: int = 0) -> list[dict]:
    """受控接口。调用方负责校验数据合理性或标注来源。

    min_rows：全市场查询用。两个中转能力不同，其中一个会返回截断结果
    （实测 moneyflow 按交易日取全市场，一家给 60 行、另一家给 5197 行）。
    不设下限的话「第一个非空就采用」会把截断数据当成完整数据收进来。
    """
    if api not in _GUARDED:
        raise ValueError(f"_raw_call 只开放 {sorted(_GUARDED)}，拒绝 {api}")
    return _call(api, params, _guarded=True, min_rows=min_rows)


# 鉴权失败不会自己好 —— token 过期就是过期了，按「瞬时失败」的 60 秒退避
# 反复重试毫无意义：实测每次新闻汇集都对 4 个源各调一遍再报「token已过期」，
# 每次还担着 45 秒超时。所以鉴权类错误单独长退避。
AUTH_BACKOFF = 6 * 3600
_auth_dead_until = 0.0
_AUTH_HINTS = ("token", "鉴权", "认证", "unauthorized", "forbidden", "过期")


def _looks_like_auth_error(msg: str) -> bool:
    m = str(msg).lower()
    return any(h in m for h in _AUTH_HINTS)


def _call(api: str, params: dict, _guarded: bool = False,
          min_rows: int = 0) -> list[dict]:
    global _auth_dead_until
    if not _guarded and api not in _ALLOWED:
        raise ValueError(f"news_relay 只允许新闻/成分股类接口，拒绝 {api}")
    eps = _endpoints()
    if not eps:
        return []
    if time.time() < _auth_dead_until:
        raise RuntimeError(
            f"{api}: 中转鉴权失败退避中，还剩 {int(_auth_dead_until - time.time())}s")
    last_err, best, auth_fail = None, [], 0
    for url, key in eps:
        try:
            r = _get_session().post(
                url, headers={"X-API-Key": key},
                json={"api_name": api, "token": key, "params": params, "fields": ""},
                timeout=TIMEOUT)
            d = r.json()
            if d.get("code") != 0:
                msg = str(d.get("msg"))
                last_err = RuntimeError(f"{api}: {msg[:100]}")
                auth_fail += 1 if _looks_like_auth_error(msg) else 0
                continue
            data = d.get("data") or {}
            cols, items = data.get("fields") or [], data.get("items") or []
            rows = [dict(zip(cols, it)) for it in items]
            if len(rows) >= max(min_rows, 1):
                return rows
            if len(rows) > len(best):
                best = rows          # 不够但比之前多，先留着
            last_err = last_err or RuntimeError(
                f"{api}: 只返回 {len(rows)} 行，少于要求的 {min_rows}")
        except Exception as e:
            last_err = e
    if best:
        # min_rows 是硬下限，不退而求其次。全市场批量数据被截断后落库，和
        # 「这些股票当天本来就没数据」长得一模一样 —— 实测某天只返回 60 行，
        # 入库 2 行，还报告成功。残缺的一天比缺一天更糟：缺了下次会重取，
        # 残缺会被判定为已完成，永远补不上。
        #
        # 注意 best 只在 min_rows >= 2 时才可能非空（没设下限时阈值是 1，
        # 任何非空结果都已直接返回）。所以这里必然是「设了下限但没达到」。
        raise RuntimeError(f"{api}: 所有端点都只返回 {len(best)} 行，"
                           f"少于要求的 {min_rows} 行，判定为截断结果")
    if auth_fail >= len(eps):
        # 所有端点都是鉴权失败 —— 换个接口也不会好，整体退避
        _auth_dead_until = time.time() + AUTH_BACKOFF
        logger.warning("中转全部鉴权失败（%s），%d 小时内不再尝试；"
                       "换了 token 请重启后端或调 /api/news/relay-reset",
                       str(last_err)[:60], AUTH_BACKOFF // 3600)
    if last_err:
        raise last_err
    return []


def reset_auth_backoff() -> dict:
    """换了 token 之后手动解除退避。"""
    global _auth_dead_until
    was = max(0, int(_auth_dead_until - time.time()))
    _auth_dead_until = 0.0
    _cache.clear()
    return {"cleared": True, "was_backing_off_seconds": was}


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
    """某只标的的公司公告。ts_code 形如 600519.SH。

    先东财后中转。中转的 anns_d 在 2026-08-03 随 token 一起失效，但每次分析
    仍会对每只成分股各调一次再报「token已过期」—— 一轮分析十几次无效请求，
    每次还担着 45 秒超时的风险。东财的 stock_notice_report 免费、不要权限，
    一天一次调用拿回全市场 1570 条，本地按代码过滤。
    """
    if not ts_code:
        return []
    code = str(ts_code).split(".")[0].zfill(6)
    out, em_ok = _announcements_from_em(code, days, limit, with_status=True)
    if out or em_ok:
        # em_ok 表示全市场数据确实取到了 —— 那么「这只没有公告」是结论，
        # 不是失败。区分不开的话，任何一只近期没公告的标的都会去撞一次
        # 必然失败的中转（实测 600519 白等 25 秒）。
        return out
    if not enabled():
        return []
    from datetime import datetime, timedelta
    end = datetime.now().strftime("%Y%m%d")
    start = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")
    rows = _cached(f"anns:{ts_code}:{start}",
                   lambda: _call("anns_d", {"ts_code": ts_code,
                                            "start_date": start, "end_date": end}))
    return [{"title": r.get("title", ""), "time": str(r.get("ann_date", "")),
             "source": f"{r.get('name', '')}公告", "content": r.get("ann_type", ""),
             "url": ""}
            for r in rows[:limit]]


_ANN_DAY_CACHE: dict[str, tuple] = {}     # date -> (按代码分组的公告, ts)
_ANN_TTL = 3600
# 往前翻几天。东财接口是「某天全市场」不是「某只标的近N天」，翻一天就是
# 一次全市场请求（1570 条），所以别翻太多 —— 系统每天跑，3 天足够覆盖。
ANN_LOOKBACK_DAYS = 3


def _announcements_from_em(code: str, days: int, limit: int,
                           with_status: bool = False):
    """东财全市场公告，按天取一次、本地按代码过滤。

    接口是「某天全市场」而不是「某只标的近30天」，所以按天缓存：一天的
    1570 条拿一次，之后所有标的都从内存里查，不再产生请求。

    with_status=True 时返回 (公告列表, 是否真的取到了全市场数据)。
    第二个值用来区分「这只没有公告」和「取数失败」—— 混为一谈的话，
    任何一只近期没公告的标的都会去撞一次必然失败的中转。
    """
    from datetime import datetime, timedelta
    import time as _t
    out: list[dict] = []
    ok = False
    for i in range(min(days, ANN_LOOKBACK_DAYS)):
        day = (datetime.now() - timedelta(days=i)).strftime("%Y%m%d")
        with _lock:
            hit = _ANN_DAY_CACHE.get(day)
        if hit and _t.time() - hit[1] < _ANN_TTL:
            by_code, day_ok = hit[0], hit[2]
        else:
            day_ok = False
            try:
                from backend.engine.akshare_client import stock_notice_report
                df = stock_notice_report(date=day)
            except Exception as e:
                logger.debug("东财公告 %s 失败: %s", day, str(e)[:70])
                df = None
            by_code = {}
            if df is not None and len(df) and "代码" in df.columns:
                day_ok = True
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
                _ANN_DAY_CACHE[day] = (by_code, _t.time(), day_ok)
        ok = ok or day_ok
        out.extend(by_code.get(code, []))
        if len(out) >= limit:
            break
    out = out[:limit]
    return (out, ok) if with_status else out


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

    # 先东财后中转。中转的 token 会过期 —— 2026-08-03 两家同时失效，
    # ETF 的资金流因子跟着整个消失，而持仓恰好全是 ETF。东财这条是自己的
    # 链路，和 K线、资金流同一套熔断退避，不依赖任何人的账号。
    out = _holdings_from_em(code)
    if not out:
        try:
            out = _holdings_from_relay(ts_code)
        except Exception as e:
            logger.info("取 %s 成分股失败: %s", ts_code, str(e)[:90])
            out = []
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


def _holdings_from_relay(ts_code: str) -> list[dict]:
    rows = _call("fund_portfolio", {"ts_code": ts_code})
    if not rows:
        return []
    latest = max(str(r.get("end_date") or "") for r in rows)
    cur = [r for r in rows if str(r.get("end_date") or "") == latest]
    cur.sort(key=lambda r: float(r.get("stk_mkv_ratio") or 0), reverse=True)
    out = []
    for r in cur:
        sym = str(r.get("symbol") or "").strip()
        if not sym:
            continue
        out.append({"ts_code": sym, "code": sym.split(".")[0],
                    "weight": float(r.get("stk_mkv_ratio") or 0),
                    "period": latest, "src": "中转"})
    return out


HOLDINGS_COLL = "etf_holdings"


def _holdings_from_db(ts_code: str) -> list[dict] | None:
    """成分股按季度披露，内存缓存却活不过一次重启。

    进程内缓存在开发期几乎永远是冷的（改一次代码就 reload），而每查一只
    要 8~12 秒。落库之后重启不用重查，也不至于因为中转当时不通就整批查不到。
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
