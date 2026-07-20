"""
AkShare HTTP Proxy — 独立部署，统一缓存 + 限流，避免业务容器直连东方财富被断连。

端口 8079，容器内部署，后端通过 http://akshare-api:8079 调用。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta

import akshare as ak
import pandas as pd
from fastapi import FastAPI, Query
from fastapi.responses import ORJSONResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("akshare-api")

app = FastAPI(title="AkShare Proxy", default_response_class=ORJSONResponse)

# ── 全局限流 ──────────────────────────────────────────────────
_lock = threading.Lock()
_last_ts: float = 0.0
MIN_INTERVAL = 0.4  # 两次东方财富请求至少间隔 400ms


def _throttle():
    """线程安全的请求限流。"""
    global _last_ts
    with _lock:
        elapsed = time.time() - _last_ts
        if elapsed < MIN_INTERVAL:
            time.sleep(MIN_INTERVAL - elapsed)
        _last_ts = time.time()


# ── 内存缓存 ──────────────────────────────────────────────────
_cache: dict[str, tuple[object, float]] = {}
CACHE_TTL_HIST = 3600       # K 线缓存 1 小时
CACHE_TTL_SPOT = 120        # 实时行情缓存 2 分钟
CACHE_TTL_NEWS = 1800       # 新闻缓存 30 分钟


def _get_cache(key: str, ttl: float):
    entry = _cache.get(key)
    if entry:
        data, ts = entry
        if time.time() - ts < ttl:
            return data
    return None


def _set_cache(key: str, data):
    _cache[key] = (data, time.time())


def _df_to_records(df) -> list[dict]:
    if df is None or (hasattr(df, "empty") and df.empty):
        return []
    return df.to_dict(orient="records")


# ── API 端点 ──────────────────────────────────────────────────

@app.get("/health")
def health():
    return {"status": "ok", "cache_size": len(_cache)}


@app.get("/api/fund_etf_spot_em")
def fund_etf_spot_em():
    """ETF 实时行情（全市场）。"""
    key = "fund_etf_spot_em"
    cached = _get_cache(key, CACHE_TTL_SPOT)
    if cached is not None:
        logger.info("fund_etf_spot_em 命中缓存（%d 条）", len(cached))
        return cached

    _throttle()
    try:
        df = ak.fund_etf_spot_em()
        records = _df_to_records(df)
        _set_cache(key, records)
        logger.info("fund_etf_spot_em 拉取成功（%d 条）", len(records))
        return records
    except Exception as e:
        logger.error("fund_etf_spot_em 失败: %s", e)
        return []


@app.get("/api/fund_etf_category_sina")
def fund_etf_category_sina(symbol: str = Query(default="ETF基金")):
    """新浪 ETF 行情（备用源）。"""
    key = f"fund_etf_category_sina:{symbol}"
    cached = _get_cache(key, CACHE_TTL_SPOT)
    if cached is not None:
        return cached

    _throttle()
    try:
        df = ak.fund_etf_category_sina(symbol=symbol)
        records = _df_to_records(df)
        _set_cache(key, records)
        logger.info("fund_etf_category_sina 拉取成功（%d 条）", len(records))
        return records
    except Exception as e:
        logger.error("fund_etf_category_sina 失败: %s", e)
        return []


@app.get("/api/fund_etf_hist_em")
def fund_etf_hist_em(
    symbol: str = Query(...),
    period: str = Query(default="daily"),
    start_date: str = Query(default=""),
    end_date: str = Query(default=""),
    adjust: str = Query(default="qfq"),
):
    """单只 ETF 历史 K 线。"""
    if not start_date:
        start_date = (datetime.now() - timedelta(days=260)).strftime("%Y%m%d")
    if not end_date:
        end_date = datetime.now().strftime("%Y%m%d")

    key = f"etf_hist:{symbol}:{period}:{start_date}:{end_date}:{adjust}"
    cached = _get_cache(key, CACHE_TTL_HIST)
    if cached is not None:
        return cached

    _throttle()
    try:
        df = ak.fund_etf_hist_em(
            symbol=symbol, period=period,
            start_date=start_date, end_date=end_date, adjust=adjust,
        )
        records = _df_to_records(df)
        _set_cache(key, records)
        logger.info("fund_etf_hist_em %s 拉取成功（%d 条）", symbol, len(records))
        return records
    except Exception as e:
        logger.warning("fund_etf_hist_em %s 失败: %s", symbol, e)
        return []


@app.get("/api/stock_zh_a_hist")
def stock_zh_a_hist(
    symbol: str = Query(...),
    period: str = Query(default="daily"),
    start_date: str = Query(default=""),
    end_date: str = Query(default=""),
    adjust: str = Query(default="qfq"),
):
    """A 股历史 K 线。"""
    if not start_date:
        start_date = (datetime.now() - timedelta(days=260)).strftime("%Y%m%d")
    if not end_date:
        end_date = datetime.now().strftime("%Y%m%d")

    key = f"stock_hist:{symbol}:{period}:{start_date}:{end_date}:{adjust}"
    cached = _get_cache(key, CACHE_TTL_HIST)
    if cached is not None:
        return cached

    _throttle()
    try:
        df = ak.stock_zh_a_hist(
            symbol=symbol, period=period,
            start_date=start_date, end_date=end_date, adjust=adjust,
        )
        records = _df_to_records(df)
        _set_cache(key, records)
        logger.info("stock_zh_a_hist %s 拉取成功（%d 条）", symbol, len(records))
        return records
    except Exception as e:
        logger.warning("stock_zh_a_hist %s 失败: %s", symbol, e)
        return []


@app.get("/api/stock_news_em")
def stock_news_em(symbol: str = Query(...)):
    """东方财富个股/ETF 新闻。"""
    key = f"news:{symbol}"
    cached = _get_cache(key, CACHE_TTL_NEWS)
    if cached is not None:
        return cached

    _throttle()
    try:
        df = ak.stock_news_em(symbol=symbol)
        records = _df_to_records(df)
        _set_cache(key, records)
        logger.info("stock_news_em %s 拉取成功（%d 条）", symbol, len(records))
        return records
    except Exception as e:
        logger.warning("stock_news_em %s 失败: %s", symbol, e)
        return []


@app.get("/api/stock_individual_fund_flow")
def stock_individual_fund_flow(stock: str = Query(...), market: str = Query(default="sh")):
    """东方财富个股资金流历史（约 120 个交易日）。"""
    key = f"fundflow:{market}:{stock}"
    cached = _get_cache(key, CACHE_TTL_HIST)
    if cached is not None:
        return cached

    _throttle()
    try:
        df = ak.stock_individual_fund_flow(stock=stock, market=market)
        records = _df_to_records(df)
        _set_cache(key, records)
        logger.info("stock_individual_fund_flow %s 拉取成功（%d 条）", stock, len(records))
        return records
    except Exception as e:
        logger.warning("stock_individual_fund_flow %s 失败: %s", stock, e)
        return []
