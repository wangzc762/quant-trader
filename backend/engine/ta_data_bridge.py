"""让 TradingAgents 的 ETF 工具复用 Quant 库存和行情代理。

仅替换当前进程中的 ETF 分支；普通股票继续使用 TA 的原接口。
备源整段使用，不将不同来源/复权口径的数据拼接或写回库存。
"""
from datetime import date, timedelta
from functools import wraps
import logging
import re
import threading
import time

from backend.engine import instrument_kind

logger = logging.getLogger(__name__)
_lock = threading.RLock()
_cache = {}


def normalize_code(value):
    match = re.fullmatch(r"(?:(?:sh|sz)\.?)?(\d{6})(?:\.(?:SH|SZ))?", str(value), re.I)
    return match.group(1) if match else None


def is_etf(value):
    # 历史口径：先过本地 normalize_code（不接受前后空格等宽松写法），再按
    # 基金前缀判定；前缀口径统一由 instrument_kind.is_fund_code 提供。
    return instrument_kind.is_fund_code(normalize_code(value))


def _validated(df, start, end, required):
    import pandas as pd
    if df is None or df.empty:
        raise ValueError("ETF 日线为空")
    df = df.rename(columns={"日期": "date", "开盘": "open", "最高": "high",
                            "最低": "low", "收盘": "close", "成交量": "volume",
                            "成交额": "amount"}).copy()
    if not {"date", "open", "high", "low", "close"}.issubset(df.columns):
        raise ValueError("ETF 日线缺少 OHLC 字段")
    df["date"] = pd.to_datetime(df["date"], errors="coerce").dt.strftime("%Y-%m-%d")
    df = df[(df["date"] >= start) & (df["date"] <= end)]
    for col in ("open", "high", "low", "close", "volume", "amount"):
        if col in df:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    ohlc = df[["open", "high", "low", "close"]]
    valid = ((ohlc > 0).all(axis=1) & (ohlc < float('inf')).all(axis=1)
             & (df["high"] >= ohlc.max(axis=1)) & (df["low"] <= ohlc.min(axis=1)))
    df = df[valid].drop_duplicates("date").sort_values("date")
    if len(df) < 35:
        raise ValueError("ETF 有效日线不足 35 根")
    if df["date"].iloc[-1] < required:
        raise ValueError(f"ETF 日线过期，最新 {df['date'].iloc[-1]}，要求 {required}")
    return df.reset_index(drop=True)


def _get_bars(code, start, end):
    from backend.engine import bar_store, trade_calendar
    from backend.engine.akshare_client import fund_etf_hist_em
    from backend.engine.qbot_strategies import _fetch_daily_bars_baostock
    required = trade_calendar.last_trading_day(end)
    settled = trade_calendar.last_settled_trading_day()
    if not required or not settled:
        raise ValueError("交易日历不可用，不能确认 ETF 数据时效")
    required = min(required, settled)
    # 不向模型提供尚未收盘的日线，也不泄露历史分析日之后的数据。
    end = min(end, required)
    start = min(start, (date.fromisoformat(end) - timedelta(days=260)).isoformat())
    key = (code, start, end, required)
    with _lock:
        cached = _cache.get(key)
        if cached and time.monotonic() - cached[0] < 60:
            return cached[1], cached[2]
        sources = (
            (lambda: bar_store.load_bars(code, start=start, end=end),
             lambda df: "daily_bars:" + (bar_store.stored_src(code) or "unknown")),
            (lambda: fund_etf_hist_em(symbol=code, period="daily", start_date=start.replace("-", ""),
                                     end_date=end.replace("-", ""), adjust="qfq"),
             lambda df: df.attrs.get("source", "unknown")),
            (lambda: _fetch_daily_bars_baostock(code, start.replace("-", ""), end.replace("-", "")),
             lambda df: "bs"),
        )
        for fetch, label in sources:
            try:
                raw = fetch()
                df = _validated(raw, start, end, required)
                source = label(raw)
                if len(_cache) >= 128:
                    _cache.clear()
                _cache[key] = (time.monotonic(), df, source)
                logger.info("TA ETF 数据 %s：%s，%d 根，最新 %s", code, source, len(df), df['date'].iloc[-1])
                return df, source
            except Exception as exc:
                logger.warning("TA ETF 数据源未通过校验 %s (%s)", code, type(exc).__name__)
        raise ValueError(f"ETF {code} 无足够且及时的日线，已阻止深度分析")


def market_data(ticker, start_date, end_date):
    code = normalize_code(ticker)
    if not is_etf(code):
        raise ValueError("ETF 数据桥只接受场内基金代码")
    start, end = date.fromisoformat(start_date).isoformat(), date.fromisoformat(end_date).isoformat()
    if start > end or end > date.today().isoformat():
        raise ValueError("ETF 分析日期区间无效")
    df, source = _get_bars(code, start, end)
    close = df['close']
    ma20 = close.rolling(20).mean().iloc[-1]
    ema25 = close.ewm(span=25, adjust=False).mean().iloc[-1]
    macd = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    delta = close.diff()
    up = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean().iloc[-1]
    down = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean().iloc[-1]
    rsi = 100 - 100 / (1 + up / down) if down else (100 if up else 50)
    basis = "新浪不复权" if source.endswith("sina_etf") else "沿用该来源的复权口径"
    columns = [c for c in ('date', 'open', 'high', 'low', 'close', 'volume', 'amount') if c in df]
    return (f"ETF代码: {code}\n标的类型: ETF（不得套用单家公司的财报、估值和行业分类）\n"
            f"数据来源: {source}；{basis}；本次未将库存与备源拼接\n"
            f"有效日线: {len(df)}；最新已收盘日: {df['date'].iloc[-1]}\n"
            f"收盘价: {close.iloc[-1]:.6f} 元\nMA20: {ma20:.6f}；EMA25: {ema25:.6f}；"
            f"MACD(DIF): {macd.iloc[-1]:.6f}；DEA: {macd.ewm(span=9, adjust=False).mean().iloc[-1]:.6f}；"
            f"RSI14: {rsi:.2f}\n以下为真实 OHLC 日线，缺失字段不得自行编造；"
            "volume/amount 沿用来源单位，未提供统一单位保证：\n" + df[columns].tail(60).to_csv(index=False))


def instrument_info(ticker):
    from backend.feed import get_batch_quotes
    code = normalize_code(ticker)
    quote = get_batch_quotes([code]).get(code, {})
    return (f"股票代码: {code}\n股票名称: {quote.get('name') or code + ' ETF'}\n"
            f"标的类型: ETF\n上市市场: {'上海' if code.startswith('5') else '深圳'}\n"
            "本标的是场内基金，不具有单家上市公司的营收、利润和个股行业归属。\n")


def install():
    """幂等安装；不修改 TA 外部仓库文件，不影响非 ETF 标的。"""
    from tradingagents.dataflows import interface
    with _lock:
        for name, replacement in (("get_china_stock_data_unified", market_data),
                                  ("get_china_stock_info_unified", instrument_info)):
            original = getattr(interface, name)
            if getattr(original, '_quant_etf_bridge', False) is True:
                continue
            def make_wrapper(original, replacement):
                @wraps(original)
                def routed(ticker, *args, **kwargs):
                    if is_etf(ticker):
                        return replacement(ticker, *args, **kwargs)
                    return original(ticker, *args, **kwargs)
                routed._quant_etf_bridge = True
                return routed
            setattr(interface, name, make_wrapper(original, replacement))
