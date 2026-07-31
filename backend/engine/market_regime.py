"""大盘择时。

原来系统完全没有市场层面的过滤 —— 指数暴跌时照样按个股信号买入。八个技术
因子都是个股维度的，它们看不到「整个市场在跌」这件事，而 A 股里个股跟大盘
的相关性很高，大盘转熊时再好的个股信号胜率也会塌。

用沪深300 判三档：
  进攻  收盘 > MA20 > MA60 且回撤浅   —— 正常买
  中性  介于两者之间                 —— 减半仓位
  防御  收盘 < MA20 且 < MA60，或深回撤 —— 停止新开仓（卖出/止损不受影响）

数据源：新浪 → 腾讯 → 东财 → 中转。前三个免费，中转是最后兜底，
而且中转的数据要过一道校验才认（见 _sane）。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

INDEX = "000300"                  # 沪深300
BAR_KEY = "IDX000300"             # 存进 K线库时的键，避开和个股代码撞车
CACHE_TTL = 1800

_lock = threading.Lock()
_cache: tuple | None = None       # (regime dict, ts)

# 判定阈值
MA_SHORT, MA_LONG = 20, 60
DEEP_DRAWDOWN = 0.10              # 距 60 日高点回撤超过这个算深回撤
NEUTRAL_POSITION_SCALE = 0.5      # 中性档仓位打几折


def _sane(new_rows: list[dict], known_close: float | None) -> bool:
    """新拿到的指数数据是否可信。

    降级到第三方中转时这一步是必须的：指数被改了不会有任何征兆，而它直接
    决定「今天还开不开仓」。用库里已知的收盘价对一下，差太多就宁可不用。
    """
    if not new_rows:
        return False
    try:
        closes = [float(r["close"]) for r in new_rows if r.get("close")]
    except (TypeError, ValueError):
        return False
    if not closes:
        return False
    # 指数不可能是负数或极端值
    if any(c <= 0 or c > 100000 for c in closes):
        logger.warning("指数数据有越界值，拒绝采用")
        return False
    # 相邻日涨跌超过 20% —— A股指数没有这种事，多半是数据错了
    for a, b in zip(closes, closes[1:]):
        if a > 0 and abs(b - a) / a > 0.20:
            logger.warning("指数数据相邻日跳变 %.1f%%，拒绝采用", abs(b - a) / a * 100)
            return False
    if known_close and known_close > 0:
        drift = abs(closes[-1] - known_close) / known_close
        if drift > 0.15:
            logger.warning("指数最新收盘 %.2f 与库存 %.2f 差 %.1f%%，拒绝采用",
                           closes[-1], known_close, drift * 100)
            return False
    return True


def _from_sina():
    import akshare as ak
    df = ak.stock_zh_index_daily(symbol="sh" + INDEX)
    return _norm(df, ("date", "open", "high", "low", "close")), "sina"


def _from_tx():
    import akshare as ak
    df = ak.stock_zh_index_daily_tx(symbol="sh" + INDEX)
    return _norm(df, ("date", "open", "high", "low", "close")), "tx"


def _from_em():
    import akshare as ak
    end = datetime.now().strftime("%Y%m%d")
    start = (datetime.now() - timedelta(days=400)).strftime("%Y%m%d")
    df = ak.index_zh_a_hist(symbol=INDEX, period="daily",
                            start_date=start, end_date=end)
    if df is not None and not df.empty:
        df = df.rename(columns={"日期": "date", "开盘": "open", "最高": "high",
                                "最低": "low", "收盘": "close"})
    return _norm(df, ("date", "open", "high", "low", "close")), "em"


def _from_relay():
    """中转兜底。数据要过 _sane 校验才会被采用。"""
    from backend.engine import news_relay
    if not news_relay.enabled():
        return [], "relay"
    # index_daily 不在新闻白名单里，这里单独走一次 —— 指数是择时用的，
    # 且有校验兜底；个股价格仍然绝不走中转。
    end = datetime.now().strftime("%Y%m%d")
    start = (datetime.now() - timedelta(days=400)).strftime("%Y%m%d")
    rows = news_relay._raw_call("index_daily", {
        "ts_code": f"{INDEX}.SH", "start_date": start, "end_date": end})
    out = []
    for r in rows:
        d = str(r.get("trade_date") or "")
        if len(d) == 8:
            d = f"{d[:4]}-{d[4:6]}-{d[6:]}"
        out.append({"date": d, "open": r.get("open"), "high": r.get("high"),
                    "low": r.get("low"), "close": r.get("close")})
    out.sort(key=lambda x: x["date"])
    return out, "relay"


def _norm(df, cols) -> list[dict]:
    if df is None or len(df) == 0:
        return []
    out = []
    for _, r in df.iterrows():
        try:
            out.append({"date": str(r[cols[0]])[:10],
                        "open": float(r[cols[1]]), "high": float(r[cols[2]]),
                        "low": float(r[cols[3]]), "close": float(r[cols[4]])})
        except Exception:
            continue
    out.sort(key=lambda x: x["date"])
    return out


def _load_bars() -> tuple[list[dict], str]:
    """按 新浪→腾讯→东财→中转 取指数日线，落库累积。"""
    from backend.engine import bar_store

    stored = bar_store.load_bars(BAR_KEY)
    known = None
    if stored is not None and len(stored):
        last = stored.iloc[-1]
        known = float(last["close"])
        if bar_store.is_fresh(str(last["date"])):
            return [{"date": str(r["date"]), "open": float(r["open"]),
                     "high": float(r["high"]), "low": float(r["low"]),
                     "close": float(r["close"])}
                    for _, r in stored.iterrows()], "库存"

    for fn, label in ((_from_sina, "新浪"), (_from_tx, "腾讯"),
                      (_from_em, "东财"), (_from_relay, "中转")):
        try:
            rows, src = fn()
        except Exception as e:
            logger.info("指数数据 %s 不可用: %s", label, str(e)[:80])
            continue
        if not rows:
            continue
        # 中转是第三方，必须过校验；免费源也顺手查一遍，成本很低
        if not _sane(rows[-120:], known):
            logger.warning("指数数据 %s 未通过校验，跳过", label)
            continue
        try:
            import pandas as pd
            bar_store.save_bars(BAR_KEY, pd.DataFrame(rows[-500:]), src=src)
        except Exception as e:
            logger.debug("指数落库失败: %s", e)
        return rows, label

    if stored is not None and len(stored):
        logger.info("所有指数源都不可用，沿用库存（可能已过期）")
        return [{"date": str(r["date"]), "open": float(r["open"]),
                 "high": float(r["high"]), "low": float(r["low"]),
                 "close": float(r["close"])} for _, r in stored.iterrows()], "库存(过期)"
    return [], "无"


def _ma(closes: list[float], n: int) -> float | None:
    return sum(closes[-n:]) / n if len(closes) >= n else None


def get_regime(force: bool = False) -> dict:
    """当前市场状态。"""
    global _cache
    with _lock:
        if not force and _cache and time.time() - _cache[1] < CACHE_TTL:
            return _cache[0]

    bars, source = _load_bars()
    if len(bars) < MA_LONG:
        r = {"regime": "未知", "source": source, "reason": "指数数据不足，不做大盘过滤",
             "allow_buy": True, "position_scale": 1.0}
        with _lock:
            _cache = (r, time.time())
        return r

    closes = [b["close"] for b in bars]
    close = closes[-1]
    ma_s, ma_l = _ma(closes, MA_SHORT), _ma(closes, MA_LONG)
    high60 = max(closes[-MA_LONG:])
    drawdown = (high60 - close) / high60 if high60 else 0.0

    if close > ma_s > ma_l and drawdown < DEEP_DRAWDOWN:
        regime, allow, scale = "进攻", True, 1.0
        reason = f"沪深300 收盘 {close:.0f} 站上 MA20({ma_s:.0f}) 与 MA60({ma_l:.0f})，趋势向上"
    elif close < ma_s and close < ma_l:
        regime, allow, scale = "防御", False, 0.0
        reason = (f"沪深300 收盘 {close:.0f} 同时跌破 MA20({ma_s:.0f}) 与 MA60({ma_l:.0f})，"
                  f"距60日高点回撤 {drawdown*100:.1f}% —— 暂停新开仓")
    elif drawdown >= DEEP_DRAWDOWN:
        regime, allow, scale = "防御", False, 0.0
        reason = f"沪深300 距60日高点回撤 {drawdown*100:.1f}%，超过 {DEEP_DRAWDOWN*100:.0f}% —— 暂停新开仓"
    else:
        regime, allow, scale = "中性", True, NEUTRAL_POSITION_SCALE
        reason = (f"沪深300 收盘 {close:.0f}，MA20 {ma_s:.0f} / MA60 {ma_l:.0f} 方向不明，"
                  f"仓位打 {int(NEUTRAL_POSITION_SCALE*100)}%")

    r = {"regime": regime, "allow_buy": allow, "position_scale": scale,
         "reason": reason, "source": source, "date": bars[-1]["date"],
         "close": round(close, 2), "ma20": round(ma_s, 2), "ma60": round(ma_l, 2),
         "drawdown_pct": round(drawdown * 100, 2)}
    with _lock:
        _cache = (r, time.time())
    return r
