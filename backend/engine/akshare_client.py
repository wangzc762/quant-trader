"""
AkShare HTTP 客户端 — 统一入口。

优先通过 AKSHARE_API_URL 调用独立部署的 akshare-api 服务；
如果环境变量未设或服务不可达，自动 fallback 到本地 import akshare。
"""
from __future__ import annotations

import logging
import os

import pandas as pd
import requests

logger = logging.getLogger(__name__)

_BASE_URL = os.getenv("AKSHARE_API_URL", "").rstrip("/")
_session: requests.Session | None = None

# 熔断期间每次调用都打日志会把分析日志淹掉（选股一轮几百只候选，
# 同一个接口能刷出几百条一模一样的行）。同一接口 60 秒内只报一次。
_blocked_logged: dict[str, float] = {}
_BLOCKED_LOG_INTERVAL = 60


def _log_blocked(endpoint: str, detail: str):
    import time
    now = time.time()
    if now - _blocked_logged.get(endpoint, 0) >= _BLOCKED_LOG_INTERVAL:
        _blocked_logged[endpoint] = now
        logger.info("上游限流中，暂停请求 %s（后续同类不再重复提示）: %s", endpoint, detail)
    else:
        logger.debug("上游限流中，跳过 %s", endpoint)


class UpstreamBlocked(Exception):
    """代理告知上游（东财）正被限流/熔断中。

    这种情况**不能**退回本地直连：代理熔断的意义就是别再打上游，
    绕过它直连等于把限流拖得更久，而且完全没有限流保护。
    """


def _get_session() -> requests.Session:
    global _session
    if _session is None:
        _session = requests.Session()
        _session.headers["Accept"] = "application/json"
    return _session


def _call(endpoint: str, params: dict | None = None) -> pd.DataFrame:
    """调用 akshare-api HTTP 服务，返回 DataFrame。"""
    if not _BASE_URL:
        raise ConnectionError("akshare-api not configured")
    url = f"{_BASE_URL}/api/{endpoint}"
    try:
        r = _get_session().get(url, params=params, timeout=30)
    except Exception as e:
        # 代理本身连不上（容器没起等），这时本地直连是合理的兜底
        logger.warning("akshare-api 不可达 %s: %s", endpoint, e)
        raise
    if r.status_code == 503 and r.headers.get("X-Upstream-Blocked"):
        detail = ""
        try:
            detail = r.json().get("detail", "")
        except Exception:
            pass
        raise UpstreamBlocked(f"{endpoint}: {detail}")
    try:
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        logger.warning("akshare-api 调用失败 %s: %s", endpoint, e)
        raise
    if not data:
        return pd.DataFrame()
    df = pd.DataFrame(data)
    # 代理会告知实际生效的源（东财限流时可能换成了新浪/腾讯）。
    # K线的复权基准跟源走，必须传下去，否则会和库里已有历史混写出接缝。
    df.attrs["source"] = r.headers.get("X-Data-Source", "em")
    return df


def _local_fallback(func_name: str, **kwargs):
    """本地 import akshare 直接调用。

    只在**代理本身不可达**时才走这里 —— 上游被限流时绕过代理直连，
    等于丢掉集中限流和熔断，会把封禁拖更久。
    """
    import akshare as ak
    fn = getattr(ak, func_name)
    return fn(**kwargs)


def _proxy_or_local(endpoint: str, params: dict, func_name: str, **kwargs) -> pd.DataFrame:
    """优先走代理；上游熔断 → 返回空（交由调用方走 BaoStock 兜底）；
    代理不可达 → 本地直连。"""
    try:
        return _call(endpoint, params)
    except UpstreamBlocked as e:
        _log_blocked(endpoint, str(e))
        return pd.DataFrame()
    except Exception:
        return _local_fallback(func_name, **kwargs)


# ═══════════════════════════════════════════════════════════════
#  公开接口 — 业务代码只调这些
# ═══════════════════════════════════════════════════════════════

def fund_etf_spot_em() -> pd.DataFrame:
    """ETF 实时行情（全市场）。"""
    return _proxy_or_local("fund_etf_spot_em", {}, "fund_etf_spot_em")


def fund_etf_category_sina(symbol: str = "ETF基金") -> pd.DataFrame:
    """新浪 ETF 行情（备用）。"""
    return _proxy_or_local("fund_etf_category_sina", {"symbol": symbol},
                           "fund_etf_category_sina", symbol=symbol)


def fund_etf_hist_em(
    symbol: str,
    period: str = "daily",
    start_date: str = "",
    end_date: str = "",
    adjust: str = "qfq",
) -> pd.DataFrame:
    """单只 ETF 历史 K 线。"""
    kw = dict(symbol=symbol, period=period, start_date=start_date,
              end_date=end_date, adjust=adjust)
    return _proxy_or_local("fund_etf_hist_em", kw, "fund_etf_hist_em", **kw)


def stock_zh_a_hist(
    symbol: str,
    period: str = "daily",
    start_date: str = "",
    end_date: str = "",
    adjust: str = "qfq",
) -> pd.DataFrame:
    """A 股历史 K 线。"""
    kw = dict(symbol=symbol, period=period, start_date=start_date,
              end_date=end_date, adjust=adjust)
    return _proxy_or_local("stock_zh_a_hist", kw, "stock_zh_a_hist", **kw)


def stock_news_em(symbol: str) -> pd.DataFrame:
    """东方财富个股/ETF 新闻。"""
    return _proxy_or_local("stock_news_em", {"symbol": symbol},
                           "stock_news_em", symbol=symbol)


def stock_individual_fund_flow(stock: str, market: str = "sh") -> pd.DataFrame:
    """东方财富个股资金流历史（约 120 个交易日）。"""
    return _proxy_or_local("stock_individual_fund_flow",
                           {"stock": stock, "market": market},
                           "stock_individual_fund_flow", stock=stock, market=market)


def stock_notice_report(symbol: str = "全部", date: str = "") -> pd.DataFrame:
    """东财全市场公告。"""
    kw = {"symbol": symbol, "date": date} if date else {"symbol": symbol}
    return _proxy_or_local("stock_notice_report", kw, "stock_notice_report", **kw)


def fund_portfolio_hold_em(symbol: str, date: str = "") -> pd.DataFrame:
    """基金/ETF 持仓明细（成分股与权重）。"""
    kw = {"symbol": symbol, "date": date} if date else {"symbol": symbol}
    return _proxy_or_local("fund_portfolio_hold_em", kw,
                           "fund_portfolio_hold_em", **kw)


def feed_status() -> dict:
    """行情源健康状况（熔断状态），供界面展示。"""
    if not _BASE_URL:
        return {"available": False, "message": "未配置 akshare-api，直连本地 akshare"}
    try:
        r = _get_session().get(f"{_BASE_URL}/status", timeout=10)
        r.raise_for_status()
        return {"available": True, **r.json()}
    except Exception as e:
        return {"available": False, "message": f"akshare-api 不可达：{e}"}


def reset_breakers() -> dict:
    """手动解除熔断。"""
    if not _BASE_URL:
        return {"ok": False, "message": "未配置 akshare-api"}
    try:
        r = _get_session().post(f"{_BASE_URL}/status/reset", timeout=10)
        r.raise_for_status()
        return {"ok": True, **r.json()}
    except Exception as e:
        return {"ok": False, "message": f"解除失败：{e}"}
