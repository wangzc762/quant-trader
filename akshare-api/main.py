"""
AkShare HTTP Proxy — 独立部署，统一缓存 + 限流，避免业务容器直连东方财富被断连。

端口 8079，容器内部署，后端通过 http://akshare-api:8079 调用。
"""
from __future__ import annotations

import logging
import math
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


# ── 熔断器 ────────────────────────────────────────────────────
# 被东财限流后如果继续每 0.4 秒重试，只会把封禁拖得更久。这里按接口
# 分别熔断：连续失败 N 次就停止请求上游，冷却时间指数增长；冷却结束
# 放一个探针过去，成功才恢复。

FAIL_THRESHOLD = 3          # 连续失败几次后熔断
COOLDOWN_BASE = 30          # 首次冷却秒数
COOLDOWN_MAX = 900          # 冷却上限 15 分钟


class Breaker:
    """单个上游接口的熔断状态。"""

    def __init__(self, name: str):
        self.name = name
        self.lock = threading.Lock()
        self.fails = 0                 # 连续失败次数
        self.open_until = 0.0          # 熔断到什么时候
        self.probing = False           # 半开：已放出探针，还没回来
        self.last_error = ""
        self.last_error_at = 0.0
        self.blocked_calls = 0         # 熔断期间挡掉了多少次调用
        self.total_fails = 0

    def allow(self) -> bool:
        """能不能请求上游。熔断中返回 False（但允许一个探针）。"""
        with self.lock:
            if time.time() < self.open_until:
                # 冷却期内，只有还没放探针时才让一个过去做半开试探
                self.blocked_calls += 1
                return False
            if self.open_until and not self.probing:
                self.probing = True
                logger.info("[%s] 冷却结束，放一个探针试探上游", self.name)
            return True

    def on_success(self):
        with self.lock:
            if self.fails or self.open_until:
                logger.info("[%s] 上游恢复，熔断解除", self.name)
            self.fails = 0
            self.open_until = 0.0
            self.probing = False

    def on_failure(self, err: str):
        with self.lock:
            self.fails += 1
            self.total_fails += 1
            self.last_error = err[:200]
            self.last_error_at = time.time()
            self.probing = False
            if self.fails >= FAIL_THRESHOLD:
                # 指数退避：30s → 60s → 120s … 上限 15 分钟
                power = self.fails - FAIL_THRESHOLD
                cooldown = min(COOLDOWN_BASE * (2 ** power), COOLDOWN_MAX)
                self.open_until = time.time() + cooldown
                logger.warning("[%s] 连续失败 %d 次，熔断 %.0f 秒（%s）",
                               self.name, self.fails, cooldown, self.last_error)

    def snapshot(self) -> dict:
        with self.lock:
            now = time.time()
            open_ = now < self.open_until
            if open_:
                state = "open"
            elif self.probing:
                state = "probing"
            elif self.fails >= FAIL_THRESHOLD:
                # 冷却已过但还没探过 —— 这不能叫「正常」，下一次失败会立刻
                # 以更长的冷却重新熔断（退避penalty不因冷却到期而清零）
                state = "half_open"
            else:
                state = "closed"
            return {
                "state": state,
                "consecutive_fails": self.fails,
                "total_fails": self.total_fails,
                # 向上取整：熔断中报「0 秒后重试」自相矛盾
                "retry_in": max(1, math.ceil(self.open_until - now)) if open_ else 0,
                "blocked_calls": self.blocked_calls,
                "last_error": self.last_error,
                "last_error_at": (
                    datetime.fromtimestamp(self.last_error_at).strftime("%Y-%m-%d %H:%M:%S")
                    if self.last_error_at else None),
            }


_breakers: dict[str, Breaker] = {}
_breakers_lock = threading.Lock()


def _breaker(name: str) -> Breaker:
    with _breakers_lock:
        b = _breakers.get(name)
        if b is None:
            b = _breakers[name] = Breaker(name)
        return b


class UpstreamBlocked(Exception):
    """熔断中，本次没有请求上游。"""


def _fetch(name: str, fn, *, label: str = ""):
    """统一的上游调用：熔断检查 → 限流 → 调用 → 记录成败。"""
    br = _breaker(name)
    if not br.allow():
        snap = br.snapshot()
        raise UpstreamBlocked(
            f"{name} 熔断中，{snap['retry_in']} 秒后重试（{snap['last_error']}）")
    _throttle()
    try:
        df = fn()
    except Exception as e:
        br.on_failure(f"{type(e).__name__}: {e}")
        raise
    br.on_success()
    return df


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

def _blocked_response(e: UpstreamBlocked, name: str):
    """熔断中：明确回 503，别用空数组冒充「没数据」。

    调用方据此判断「上游被限流」而不是「这只标的没行情」，
    从而走 BaoStock 兜底、而不是绕过代理直连东财。
    """
    return ORJSONResponse(
        status_code=503,
        headers={"X-Upstream-Blocked": "1", "Retry-After": str(_breaker(name).snapshot()["retry_in"])},
        content={"error": "upstream_blocked", "endpoint": name, "detail": str(e),
                 "breaker": _breaker(name).snapshot()},
    )


def _failed_response(name: str, err: Exception):
    """上游报错（还没到熔断阈值）：同样回 503，语义清晰。"""
    return ORJSONResponse(
        status_code=503,
        headers={"X-Upstream-Blocked": "1"},
        content={"error": "upstream_error", "endpoint": name,
                 "detail": f"{type(err).__name__}: {err}",
                 "breaker": _breaker(name).snapshot()},
    )


@app.get("/health")
def health():
    open_ = [n for n, b in _breakers.items() if b.snapshot()["state"] == "open"]
    return {"status": "degraded" if open_ else "ok",
            "cache_size": len(_cache), "open_breakers": open_}


@app.get("/status")
def status():
    """行情源健康状况：哪个接口正被限流、还要等多久。

    没有这个，被限流时界面上完全看不出原因，只能翻容器日志。
    """
    return {
        "throttle_interval": MIN_INTERVAL,
        "fail_threshold": FAIL_THRESHOLD,
        "cooldown_base": COOLDOWN_BASE,
        "cooldown_max": COOLDOWN_MAX,
        "cache_size": len(_cache),
        "breakers": {n: b.snapshot() for n, b in sorted(_breakers.items())},
    }


@app.post("/status/reset")
def status_reset():
    """手动解除熔断（确认上游已恢复时用）。"""
    n = 0
    for b in _breakers.values():
        if b.snapshot()["state"] != "closed":
            b.on_success()
            n += 1
    return {"reset": n, "message": f"已解除 {n} 个熔断"}


@app.get("/api/fund_etf_spot_em")
def fund_etf_spot_em():
    """ETF 实时行情（全市场）。"""
    key = "fund_etf_spot_em"
    cached = _get_cache(key, CACHE_TTL_SPOT)
    if cached is not None:
        logger.info("fund_etf_spot_em 命中缓存（%d 条）", len(cached))
        return cached

    try:
        df = _fetch("fund_etf_spot_em", ak.fund_etf_spot_em)
    except UpstreamBlocked as e:
        return _blocked_response(e, "fund_etf_spot_em")
    except Exception as e:
        logger.error("fund_etf_spot_em 失败: %s", e)
        return _failed_response("fund_etf_spot_em", e)
    records = _df_to_records(df)
    _set_cache(key, records)
    logger.info("fund_etf_spot_em 拉取成功（%d 条）", len(records))
    return records


@app.get("/api/fund_etf_category_sina")
def fund_etf_category_sina(symbol: str = Query(default="ETF基金")):
    """新浪 ETF 行情（备用源）。"""
    key = f"fund_etf_category_sina:{symbol}"
    cached = _get_cache(key, CACHE_TTL_SPOT)
    if cached is not None:
        return cached

    # 新浪源和东财是两家，单独熔断，别互相牵连
    try:
        df = _fetch("fund_etf_category_sina",
                    lambda: ak.fund_etf_category_sina(symbol=symbol))
    except UpstreamBlocked as e:
        return _blocked_response(e, "fund_etf_category_sina")
    except Exception as e:
        logger.error("fund_etf_category_sina 失败: %s", e)
        return _failed_response("fund_etf_category_sina", e)
    records = _df_to_records(df)
    _set_cache(key, records)
    logger.info("fund_etf_category_sina 拉取成功（%d 条）", len(records))
    return records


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

    try:
        df = _fetch("fund_etf_hist_em", lambda: ak.fund_etf_hist_em(
            symbol=symbol, period=period,
            start_date=start_date, end_date=end_date, adjust=adjust))
    except UpstreamBlocked as e:
        return _blocked_response(e, "fund_etf_hist_em")
    except Exception as e:
        logger.warning("fund_etf_hist_em %s 失败: %s", symbol, e)
        return _failed_response("fund_etf_hist_em", e)
    records = _df_to_records(df)
    _set_cache(key, records)
    logger.info("fund_etf_hist_em %s 拉取成功（%d 条）", symbol, len(records))
    return records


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

    try:
        df = _fetch("stock_zh_a_hist", lambda: ak.stock_zh_a_hist(
            symbol=symbol, period=period,
            start_date=start_date, end_date=end_date, adjust=adjust))
    except UpstreamBlocked as e:
        return _blocked_response(e, "stock_zh_a_hist")
    except Exception as e:
        logger.warning("stock_zh_a_hist %s 失败: %s", symbol, e)
        return _failed_response("stock_zh_a_hist", e)
    records = _df_to_records(df)
    _set_cache(key, records)
    logger.info("stock_zh_a_hist %s 拉取成功（%d 条）", symbol, len(records))
    return records


@app.get("/api/stock_news_em")
def stock_news_em(symbol: str = Query(...)):
    """东方财富个股/ETF 新闻。"""
    key = f"news:{symbol}"
    cached = _get_cache(key, CACHE_TTL_NEWS)
    if cached is not None:
        return cached

    try:
        df = _fetch("stock_news_em", lambda: ak.stock_news_em(symbol=symbol))
    except UpstreamBlocked as e:
        return _blocked_response(e, "stock_news_em")
    except Exception as e:
        logger.warning("stock_news_em %s 失败: %s", symbol, e)
        return _failed_response("stock_news_em", e)
    records = _df_to_records(df)
    _set_cache(key, records)
    logger.info("stock_news_em %s 拉取成功（%d 条）", symbol, len(records))
    return records


@app.get("/api/stock_individual_fund_flow")
def stock_individual_fund_flow(stock: str = Query(...), market: str = Query(default="sh")):
    """东方财富个股资金流历史（约 120 个交易日）。"""
    key = f"fundflow:{market}:{stock}"
    cached = _get_cache(key, CACHE_TTL_HIST)
    if cached is not None:
        return cached

    try:
        df = _fetch("stock_individual_fund_flow",
                    lambda: ak.stock_individual_fund_flow(stock=stock, market=market))
    except UpstreamBlocked as e:
        return _blocked_response(e, "stock_individual_fund_flow")
    except Exception as e:
        logger.warning("stock_individual_fund_flow %s 失败: %s", stock, e)
        return _failed_response("stock_individual_fund_flow", e)
    records = _df_to_records(df)
    _set_cache(key, records)
    logger.info("stock_individual_fund_flow %s 拉取成功（%d 条）", stock, len(records))
    return records
