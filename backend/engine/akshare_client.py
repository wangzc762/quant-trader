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
_fallback = False  # 标记是否已降级到本地


def _get_session() -> requests.Session:
    global _session
    if _session is None:
        _session = requests.Session()
        _session.headers["Accept"] = "application/json"
    return _session


def _call(endpoint: str, params: dict | None = None) -> pd.DataFrame:
    """调用 akshare-api HTTP 服务，返回 DataFrame。"""
    global _fallback
    if not _BASE_URL or _fallback:
        raise ConnectionError("akshare-api not available")
    url = f"{_BASE_URL}/api/{endpoint}"
    try:
        r = _get_session().get(url, params=params, timeout=30)
        r.raise_for_status()
        data = r.json()
        if not data:
            return pd.DataFrame()
        return pd.DataFrame(data)
    except Exception as e:
        logger.warning("akshare-api 调用失败 %s: %s", endpoint, e)
        raise


def _local_fallback(func_name: str, **kwargs):
    """本地 import akshare 直接调用（降级方案）。"""
    import akshare as ak
    fn = getattr(ak, func_name)
    return fn(**kwargs)


# ═══════════════════════════════════════════════════════════════
#  公开接口 — 业务代码只调这些
# ═══════════════════════════════════════════════════════════════

def fund_etf_spot_em() -> pd.DataFrame:
    """ETF 实时行情（全市场）。"""
    try:
        return _call("fund_etf_spot_em")
    except Exception:
        return _local_fallback("fund_etf_spot_em")


def fund_etf_category_sina(symbol: str = "ETF基金") -> pd.DataFrame:
    """新浪 ETF 行情（备用）。"""
    try:
        return _call("fund_etf_category_sina", {"symbol": symbol})
    except Exception:
        return _local_fallback("fund_etf_category_sina", symbol=symbol)


def fund_etf_hist_em(
    symbol: str,
    period: str = "daily",
    start_date: str = "",
    end_date: str = "",
    adjust: str = "qfq",
) -> pd.DataFrame:
    """单只 ETF 历史 K 线。"""
    try:
        return _call("fund_etf_hist_em", {
            "symbol": symbol, "period": period,
            "start_date": start_date, "end_date": end_date, "adjust": adjust,
        })
    except Exception:
        return _local_fallback(
            "fund_etf_hist_em",
            symbol=symbol, period=period,
            start_date=start_date, end_date=end_date, adjust=adjust,
        )


def stock_zh_a_hist(
    symbol: str,
    period: str = "daily",
    start_date: str = "",
    end_date: str = "",
    adjust: str = "qfq",
) -> pd.DataFrame:
    """A 股历史 K 线。"""
    try:
        return _call("stock_zh_a_hist", {
            "symbol": symbol, "period": period,
            "start_date": start_date, "end_date": end_date, "adjust": adjust,
        })
    except Exception:
        return _local_fallback(
            "stock_zh_a_hist",
            symbol=symbol, period=period,
            start_date=start_date, end_date=end_date, adjust=adjust,
        )


def stock_news_em(symbol: str) -> pd.DataFrame:
    """东方财富个股/ETF 新闻。"""
    try:
        return _call("stock_news_em", {"symbol": symbol})
    except Exception:
        return _local_fallback("stock_news_em", symbol=symbol)


def stock_individual_fund_flow(stock: str, market: str = "sh") -> pd.DataFrame:
    """东方财富个股资金流历史（约 120 个交易日）。"""
    try:
        return _call("stock_individual_fund_flow", {"stock": stock, "market": market})
    except Exception:
        return _local_fallback("stock_individual_fund_flow", stock=stock, market=market)
