"""
AkShare HTTP Proxy — 独立部署，统一缓存 + 限流，避免业务容器直连东方财富被断连。

端口 8079，容器内部署，后端通过 http://akshare-api:8079 调用。
"""
from __future__ import annotations

import logging
import math
import os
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


def _fetch_chain(chain, *, what: str):
    """按顺序尝试多个数据源，返回 (DataFrame, 实际生效的源名)。

    单一数据源被限流时，整条业务链路就断了 —— K线拿不到、因子缺失、
    分析出不来。东财、新浪、腾讯、同花顺是各自独立的上游，一家被封
    不影响另一家，所以按顺序换源比干等冷却有意义得多。

    chain: [(源名, 接口名, 可调用), ...]，按优先级排列。
    熔断中的源直接跳过（不消耗时间），报错的源记账后继续下一个。
    """
    errors = []
    for src, name, fn in chain:
        try:
            df = _fetch(name, fn)
        except UpstreamBlocked as e:
            errors.append(f"{src}:熔断")
            continue
        except Exception as e:
            errors.append(f"{src}:{type(e).__name__}")
            continue
        if df is not None and len(df):
            if errors:      # 换源成功，留一条记录方便排查
                logger.info("%s 换源成功：%s（前面失败：%s）", what, src, "、".join(errors))
            return df, src
        errors.append(f"{src}:空")
    raise UpstreamBlocked(f"{what} 所有数据源都不可用（{'、'.join(errors)}）")


# ── 内存缓存 ──────────────────────────────────────────────────
# key -> (数据, 写入时间, ttl)。按插入顺序排列，最老的在前。
_cache: dict[str, tuple[object, float, float]] = {}
_cache_lock = threading.Lock()
CACHE_TTL_HIST = 3600       # K 线缓存 1 小时
CACHE_TTL_SPOT = 120        # 实时行情缓存 2 分钟
CACHE_TTL_NEWS = 1800       # 新闻缓存 30 分钟
CACHE_TTL_HOLD = 86400      # 基金持仓按季度披露，缓存一天绰绰有余

# 【2026-12-25】原来过期条目只是「读不到」，从不删除。K 线的 key 带起止日期，
# 每天都是新 key，两个月攒了 4.3 万条、4.25 GB，顶到容器 4g 上限。
# 现在：写入时顺手清过期（最多 5 分钟一次），再按条数封顶淘汰最老的。
CACHE_MAX_ENTRIES = int(os.environ.get("AKSHARE_CACHE_MAX_ENTRIES", "3000"))
CACHE_SWEEP_INTERVAL = 300
_last_sweep = 0.0


def _get_cache(key: str, ttl: float):
    entry = _cache.get(key)
    if entry:
        data, ts, _ = entry
        if time.time() - ts < ttl:
            return data
        _cache.pop(key, None)
    return None


def _sweep_cache_locked(now: float) -> None:
    """删过期条目，再把超出上限的最老条目淘汰掉。调用方持有 _cache_lock。"""
    global _last_sweep
    if now - _last_sweep >= CACHE_SWEEP_INTERVAL:
        _last_sweep = now
        for k, (_, ts, ttl) in list(_cache.items()):
            if now - ts >= ttl:
                _cache.pop(k, None)
    overflow = len(_cache) - CACHE_MAX_ENTRIES
    if overflow > 0:
        for k in list(_cache)[:overflow]:
            _cache.pop(k, None)


def _set_cache(key: str, data, ttl: float):
    now = time.time()
    with _cache_lock:
        _cache.pop(key, None)       # 重新插到末尾，淘汰顺序按最近写入
        _cache[key] = (data, now, ttl)
        _sweep_cache_locked(now)


def _df_to_records(df) -> list[dict]:
    if df is None or (hasattr(df, "empty") and df.empty):
        return []
    return df.to_dict(orient="records")


# ── K线归一化 ────────────────────────────────────────────────
# 各家列名不同，统一成 日期/开盘/收盘/最高/最低/成交量/成交额（东财口径），
# 调用方只认这一套。

_EM_COLS = ["日期", "开盘", "收盘", "最高", "最低", "成交量", "成交额"]


def _norm_kline(df, src: str):
    """把各源的 K 线列名归一到东财口径。"""
    if df is None or df.empty:
        return df
    if src == "em":
        return df
    df = df.copy()
    if src in ("sina", "sina_etf"):
        # 新浪：date/open/high/low/close/volume/amount，已是标准英文列
        df = df.rename(columns={"date": "日期", "open": "开盘", "close": "收盘",
                                "high": "最高", "low": "最低",
                                "volume": "成交量", "amount": "成交额"})
    elif src == "tx":
        # 新版 AKShare 同时提供 volume/amount；旧版 amount 是成交量。
        # 必须依据列结构区分，不能把新版成交额误当成成交量。
        modern = "volume" in df.columns
        df = df.rename(columns={"date": "日期", "open": "开盘", "close": "收盘",
                                "high": "最高", "low": "最低",
                                "volume" if modern else "amount": "成交量"})
        if modern:
            df = df.rename(columns={"amount": "成交额"})
        else:
            df["成交额"] = None
    for c in _EM_COLS:
        if c not in df.columns:
            df[c] = None
    df["日期"] = df["日期"].astype(str).str[:10]
    return df[_EM_COLS]


def _slice_dates(df, start_date: str, end_date: str):
    """按日期区间裁剪（新浪 ETF 接口不支持传区间，返回全历史）。"""
    if df is None or df.empty or "日期" not in df.columns:
        return df
    s = f"{start_date[:4]}-{start_date[4:6]}-{start_date[6:]}" if len(start_date) == 8 else start_date
    e = f"{end_date[:4]}-{end_date[4:6]}-{end_date[6:]}" if len(end_date) == 8 else end_date
    d = df["日期"].astype(str).str[:10]
    return df[(d >= s) & (d <= e)]


def _sina_symbol(symbol: str) -> str:
    """新浪/腾讯要带市场前缀。"""
    return ("sh" if symbol.startswith(("5", "6", "9")) else "sz") + symbol


# ── API 端点 ──────────────────────────────────────────────────

def _with_source(records, src: str, kind: str = ""):
    """用响应头带上实际生效的数据源。

    K 线尤其重要：各家的前复权基准不同，后端要据此决定能不能和库里
    已有的历史合并，混写会在价格序列里留下接缝。
    """
    if kind:
        _active_src[kind] = src
    return ORJSONResponse(content=records, headers={"X-Data-Source": src})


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


SRC_LABEL = {"em": "东方财富", "sina": "新浪", "sina_etf": "新浪(ETF)",
             "tx": "腾讯", "ths": "同花顺", "bs": "BaoStock"}

# 每类数据最近一次实际生效的源，供界面显示「现在用的是谁」
_active_src: dict[str, str] = {}


@app.get("/status")
def status():
    """行情源健康状况：哪个接口正被限流、还要等多久、现在实际在用哪个源。

    没有这个，被限流时界面上完全看不出原因，只能翻容器日志。
    """
    return {
        "throttle_interval": MIN_INTERVAL,
        "fail_threshold": FAIL_THRESHOLD,
        "cooldown_base": COOLDOWN_BASE,
        "cooldown_max": COOLDOWN_MAX,
        "cache_size": len(_cache),
        "breakers": {n: b.snapshot() for n, b in sorted(_breakers.items())},
        "active_sources": {k: {"src": v, "label": SRC_LABEL.get(v, v)}
                           for k, v in sorted(_active_src.items())},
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
    _set_cache(key, records, CACHE_TTL_SPOT)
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
    _set_cache(key, records, CACHE_TTL_SPOT)
    logger.info("fund_etf_category_sina 拉取成功（%d 条）", len(records))
    return records


# 这里刻意没有 stock_cyq_em。akshare 那个函数拉的是普通 K线、在本地用
# 一段 JS 算筹码 —— 数据源不是「东财筹码接口」，是 K线。我们自己就有一库
# K线（还有四源兜底），所以筹码改成本地算，见 backend/engine/chip_ingest.py。
# 另外 akshare 的实现连 User-Agent 都不带，实测被东财直接拒连，而同一台
# 机器上其他东财接口全通。


@app.get("/api/stock_notice_report")
def stock_notice_report(symbol: str = Query(default="全部"),
                        date: str = Query(default="")):
    """东财全市场公告 —— 原来只有中转的 anns_d 能给。

    实测一天 1570 条，带股票代码，本地按关注范围过滤即可。
    """
    d = date or datetime.now().strftime("%Y%m%d")
    key = f"stock_notice_report:{symbol}:{d}"
    cached = _get_cache(key, CACHE_TTL_NEWS)
    if cached is not None:
        return cached
    try:
        df = _fetch("stock_notice_report",
                    lambda: ak.stock_notice_report(symbol=symbol, date=d))
    except UpstreamBlocked as e:
        return _blocked_response(e, "stock_notice_report")
    except Exception as e:
        logger.info("stock_notice_report %s 失败: %s", d, str(e)[:90])
        return _failed_response("stock_notice_report", e)
    records = _df_to_records(df)
    _set_cache(key, records, CACHE_TTL_NEWS)
    logger.info("stock_notice_report %s 拉取成功（%d 条）", d, len(records))
    return records


@app.get("/api/fund_portfolio_hold_em")
def fund_portfolio_hold_em(symbol: str = Query(...), date: str = Query(default="")):
    """基金（含 ETF）持仓明细 —— ETF 的成分股与权重。

    为什么需要它：moneyflow 一类的资金流接口都是个股口径，不覆盖 ETF。
    ETF 的资金面只能由重仓股加权得出，而那要先知道重仓的是谁。

    原来这个走第三方中转的 fund_portfolio，但中转的 token 会过期
    （2026-08-03 两家同时失效），ETF 的资金流因子就跟着整个消失。东财这条
    路是自己的链路，和 K线、资金流同一套熔断退避，不依赖任何人的账号。

    季度披露的数据，缓存一天。真实请求量是每只 ETF 每天最多 1 次。
    """
    year = date or datetime.now().strftime("%Y")
    key = f"fund_portfolio_hold_em:{symbol}:{year}"
    cached = _get_cache(key, CACHE_TTL_HOLD)
    if cached is not None:
        return cached

    try:
        df = _fetch("fund_portfolio_hold_em",
                    lambda: ak.fund_portfolio_hold_em(symbol=symbol, date=year))
    except UpstreamBlocked as e:
        return _blocked_response(e, "fund_portfolio_hold_em")
    except Exception as e:
        logger.info("fund_portfolio_hold_em %s 失败: %s", symbol, e)
        return _failed_response("fund_portfolio_hold_em", e)

    records = _df_to_records(df)
    if records and "季度" in records[0]:
        # 一年里有多个季度，只要最新那期 —— 混在一起会让同一只股票出现多行，
        # 加权时被重复计入。
        latest = max(str(r.get("季度") or "") for r in records)
        records = [r for r in records if str(r.get("季度") or "") == latest]
    _set_cache(key, records, CACHE_TTL_HOLD)
    logger.info("fund_portfolio_hold_em %s 拉取成功（%d 条）", symbol, len(records))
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
        return _with_source(cached["records"], cached["src"], "ETF K线")

    # 东财 → 新浪 → 腾讯（日线）。新浪不支持传区间或复权参数，返回全量不复权
    # 历史（实测 1757 根，比 BaoStock 兜底的 137 根深得多），拉回来自己裁。
    chain = [
        ("em", "fund_etf_hist_em", lambda: ak.fund_etf_hist_em(
            symbol=symbol, period=period,
            start_date=start_date, end_date=end_date, adjust=adjust)),
        ("sina_etf", "fund_etf_hist_sina", lambda: ak.fund_etf_hist_sina(
            symbol=_sina_symbol(symbol))),
    ]
    if period == "daily":
        chain.append(("tx", "stock_zh_a_hist_tx", lambda: ak.stock_zh_a_hist_tx(
            symbol=_sina_symbol(symbol), start_date=start_date,
            end_date=end_date, adjust=adjust)))
    # 在选择备源前先裁日期；返回全历史却没有请求区间的数据不能视为成功。
    chain = [(src, name, lambda fn=fn, src=src: _slice_dates(
        _norm_kline(fn(), src), start_date, end_date)) for src, name, fn in chain]
    try:
        df, src = _fetch_chain(chain, what=f"ETF K线 {symbol}")
    except UpstreamBlocked as e:
        return _blocked_response(e, "fund_etf_hist_em")
    except Exception as e:
        logger.warning("fund_etf_hist_em %s 失败: %s", symbol, e)
        return _failed_response("fund_etf_hist_em", e)
    records = _df_to_records(df)
    _set_cache(key, {"records": records, "src": src}, CACHE_TTL_HIST)
    logger.info("fund_etf_hist_em %s 拉取成功（%d 条，源=%s）", symbol, len(records), src)
    return _with_source(records, src, "ETF K线")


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
        # 缓存里连源一起存：命中缓存也得把源告诉调用方，否则它无从判断复权基准
        return _with_source(cached["records"], cached["src"], "个股K线")

    # 东财 → 新浪 → 腾讯。新浪列名和内部格式一致、支持 qfq，是最好的备选；
    # 腾讯没有成交额，只当最后兜底。
    sym = _sina_symbol(symbol)
    chain = [
        ("em", "stock_zh_a_hist", lambda: ak.stock_zh_a_hist(
            symbol=symbol, period=period,
            start_date=start_date, end_date=end_date, adjust=adjust)),
        ("sina", "stock_zh_a_daily", lambda: ak.stock_zh_a_daily(
            symbol=sym, start_date=start_date, end_date=end_date, adjust=adjust)),
        ("tx", "stock_zh_a_hist_tx", lambda: ak.stock_zh_a_hist_tx(
            symbol=sym, start_date=start_date, end_date=end_date, adjust=adjust)),
    ]
    try:
        df, src = _fetch_chain(chain, what=f"个股K线 {symbol}")
    except UpstreamBlocked as e:
        return _blocked_response(e, "stock_zh_a_hist")
    except Exception as e:
        logger.warning("stock_zh_a_hist %s 失败: %s", symbol, e)
        return _failed_response("stock_zh_a_hist", e)
    records = _df_to_records(_slice_dates(_norm_kline(df, src), start_date, end_date))
    _set_cache(key, {"records": records, "src": src}, CACHE_TTL_HIST)
    logger.info("stock_zh_a_hist %s 拉取成功（%d 条，源=%s）", symbol, len(records), src)
    return _with_source(records, src, "个股K线")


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
    _set_cache(key, records, CACHE_TTL_NEWS)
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
        src = "em"
    except Exception as e:
        # 东财这个接口特别容易被限流，而它一挂主力资金流因子就整个缺失。
        # 同花顺的即时榜是独立上游，能顶上「今天」那一行 —— 回测要的历史
        # 它给不了，但至少当天的分析能跑完整。
        if not isinstance(e, UpstreamBlocked):
            logger.warning("stock_individual_fund_flow %s 失败: %s", stock, e)
        try:
            df, src = _ths_fund_flow(stock), "ths"
        except UpstreamBlocked as e2:
            return _blocked_response(e2, "stock_individual_fund_flow")
        except Exception as e2:
            logger.warning("资金流换源同花顺也失败 %s: %s", stock, e2)
            return _failed_response("stock_individual_fund_flow", e)
        if df is None or df.empty:
            return _failed_response("stock_individual_fund_flow", e)
        logger.info("资金流 %s 换源成功：同花顺（东财不可用）", stock)
    records = _df_to_records(df)
    _set_cache(key, records, CACHE_TTL_HIST)
    logger.info("stock_individual_fund_flow %s 拉取成功（%d 条，源=%s）",
                stock, len(records), src)
    return _with_source(records, src, "资金流")


_THS_CACHE_TTL = 300      # 同花顺是全市场快照，一次拉回来 5000+ 行，缓存着用


def _ths_fund_flow(stock: str):
    """同花顺即时资金流 → 东财单股历史的列格式（只有今天这一行）。

    口径不同要说明白：东财的「主力净流入」只算超大单+大单，同花顺这个
    即时榜是全单口径的净额。换算出的净占比不能直接和东财的历史比，
    所以在返回里标出来源，让调用方知道这不是同口径数据。
    """
    import pandas as pd
    from datetime import datetime

    cached = _get_cache("ths_fund_flow_all", _THS_CACHE_TTL)
    if cached is None:
        all_df = _fetch("stock_fund_flow_individual",
                        lambda: ak.stock_fund_flow_individual(symbol="即时"))
        _set_cache("ths_fund_flow_all", all_df, _THS_CACHE_TTL)
        cached = all_df

    code = str(stock).split(".")[0].zfill(6)
    hit = cached[cached["股票代码"].astype(str).str.zfill(6) == code]
    if hit.empty:
        return pd.DataFrame()

    r = hit.iloc[0]
    net = _cn_num(r.get("净额"))
    turnover = _cn_num(r.get("成交额"))
    if net is None or not turnover:
        return pd.DataFrame()
    return pd.DataFrame([{
        "日期": datetime.now().strftime("%Y-%m-%d"),
        "主力净流入-净额": net,
        "主力净流入-净占比": round(net / turnover * 100, 4),
        "数据源": "同花顺(全单口径)",
    }])


def _cn_num(v):
    """把「15.85亿」「5439.70万」这类中文计数转成数字。"""
    if v is None:
        return None
    s = str(v).strip().replace(",", "")
    if not s or s in ("-", "--"):
        return None
    mult = 1.0
    if s.endswith("亿"):
        mult, s = 1e8, s[:-1]
    elif s.endswith("万"):
        mult, s = 1e4, s[:-1]
    try:
        return float(s) * mult
    except ValueError:
        return None
