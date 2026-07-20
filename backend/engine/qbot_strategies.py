"""Qbot-inspired technical strategy signals for screening candidates.

These are lightweight, deterministic indicators. ML/RL strategies in Qbot
need trained models and factor datasets, so they are intentionally reported as
future extensions rather than guessed here.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)


MODEL_STRATEGIES = [
    "LightGBM 预测",
    "SVM 预测",
    "LSTM 时序预测",
    "强化学习预测",
    "Q-Learning 预测",
    "随机森林预测",
    "麻雀优化算法 SSA",
]


def calc_atr(code: str, instrument_type: str | None = None, period: int = 14,
             *, as_of_date: str | None = None) -> float | None:
    """计算最新 ATR（Average True Range），失败返回 None。"""
    df = _fetch_daily_bars(code, instrument_type, as_of_date=as_of_date)
    if df is None or len(df) < period + 1:
        return None
    high, low, close = df["high"], df["low"], df["close"]
    prev_close = close.shift(1)
    tr = high.combine(prev_close, max) - low.combine(prev_close, min)
    atr = tr.ewm(span=period, adjust=False).mean()
    val = atr.iloc[-1]
    return round(float(val), 4) if val == val else None


def evaluate_symbol(code: str, instrument_type: str | None = None,
                    *, as_of_date: str | None = None) -> dict:
    """Return strategy votes and summary for a stock/ETF code."""
    df = _fetch_daily_bars(code, instrument_type, as_of_date=as_of_date)
    if df is None or len(df) < 35:
        return {
            "score": 0.5,
            "summary": "历史K线不足，暂按中性处理",
            "signals": [],
            "model_extensions": MODEL_STRATEGIES,
        }

    signals = []
    signals.append(_bollinger_signal(df))
    signals.append(_ma_ema_signal(df))
    signals.append(_kdj_macd_signal(df))
    signals.append(_rsi_stochrsi_signal(df))
    signals.append(_arbr_signal(df))
    signals.append(_aroon_signal(df))
    signals.append(_rsrs_signal(df))
    # 主力资金流因子（独立数据源，取不到数据时不参与投票）
    try:
        from backend.engine.fund_flow import fund_flow_signal
        signals.append(fund_flow_signal(code, as_of_date))
    except Exception:
        pass
    signals = [s for s in signals if s]

    # 优先用「策略工坊→应用到选股」的自定义因子权重，未配置则用内置权重
    custom_weights = _get_custom_weights()
    if custom_weights:
        from backend.engine.factor_composer import compose_score
        score = compose_score(signals, custom_weights)
    else:
        score = _combine_votes(signals)
    positive = [s["name"] for s in signals if s["vote"] > 0]
    negative = [s["name"] for s in signals if s["vote"] < 0]
    neutral = [s["name"] for s in signals if s["vote"] == 0]
    if positive:
        summary = f"{'、'.join(positive[:3])} 给出偏多信号"
        if negative:
            summary += f"，但 {'、'.join(negative[:2])} 偏弱"
    elif negative:
        summary = f"{'、'.join(negative[:3])} 偏弱，技术面暂不占优"
    else:
        summary = f"{'、'.join(neutral[:3])} 未形成明确信号"

    return {
        "score": round(score, 3),
        "summary": summary,
        "signals": signals,
        "model_extensions": MODEL_STRATEGIES,
    }


def _get_custom_weights() -> dict | None:
    """读取选股配置里的自定义因子权重（策略工坊「应用到选股」写入）。"""
    try:
        from backend.config import get_config
        weights = get_config().get("screening", {}).get("factor_weights")
        if isinstance(weights, dict) and any(float(v or 0) > 0 for v in weights.values()):
            return weights
    except Exception:
        pass
    return None


# Umpire 裁判特征列（顺序固定，训练与预测必须一致；
# 旧模型按其保存的 feature_names 取值，新增特征向后兼容，重训后生效）
FEATURE_NAMES = [
    "score", "vote_boll", "vote_ma", "vote_kdj_macd", "vote_rsi",
    "vote_arbr", "vote_aroon", "vote_rsrs", "vote_fund_flow",
    "boll_position", "rsi14", "atr_ratio", "day_pct_chg", "volume_ratio",
]

_VOTE_KEYS = {
    "布林线均值回归": "vote_boll",
    "均线/EMA": "vote_ma",
    "KDJ+MACD": "vote_kdj_macd",
    "RSI/StochRSI": "vote_rsi",
    "ARBR情绪": "vote_arbr",
    "Aroon趋势": "vote_aroon",
    "RSRS择时": "vote_rsrs",
    "主力资金流": "vote_fund_flow",
}


def extract_features(code: str, instrument_type: str | None = None,
                     *, as_of_date: str | None = None,
                     eval_result: dict | None = None) -> dict | None:
    """提取 Umpire 裁判的 13 维特征，K线不足返回 None。

    eval_result 可传入已算好的 evaluate_symbol 结果避免重复计算。
    """
    df = _fetch_daily_bars(code, instrument_type, as_of_date=as_of_date)
    if df is None or len(df) < 35:
        return None
    result = eval_result or evaluate_symbol(code, instrument_type, as_of_date=as_of_date)

    features = {"score": float(result.get("score", 0.5))}
    for key in _VOTE_KEYS.values():
        features[key] = 0.0
    for s in result.get("signals", []):
        key = _VOTE_KEYS.get(s.get("name"))
        if key:
            features[key] = float(s.get("vote", 0))

    close, high, low = df["close"], df["high"], df["low"]
    price = float(close.iloc[-1])

    ma20 = close.rolling(20).mean()
    std20 = close.rolling(20).std()
    upper = float((ma20 + 2 * std20).iloc[-1])
    lower = float((ma20 - 2 * std20).iloc[-1])
    features["boll_position"] = round((price - lower) / (upper - lower), 4) if upper > lower else 0.5

    delta = close.diff()
    gain = delta.clip(lower=0).rolling(14).mean()
    loss = (-delta.clip(upper=0)).rolling(14).mean()
    rsi = 100 - 100 / (1 + gain / loss.replace(0, None))
    rsi_v = rsi.iloc[-1]
    features["rsi14"] = round(float(rsi_v), 2) if rsi_v == rsi_v else 50.0

    prev_close = close.shift(1)
    tr = high.combine(prev_close, max) - low.combine(prev_close, min)
    atr = float(tr.ewm(span=14, adjust=False).mean().iloc[-1])
    features["atr_ratio"] = round(atr / price, 5) if price > 0 else 0.0

    pc = float(prev_close.iloc[-1]) if len(close) >= 2 else 0.0
    features["day_pct_chg"] = round((price - pc) / pc, 5) if pc > 0 else 0.0

    vol_ratio = 1.0
    if "volume" in df.columns and len(df) >= 6:
        v = df["volume"]
        avg5 = float(v.iloc[-6:-1].mean())
        cur_v = float(v.iloc[-1])
        if avg5 > 0 and cur_v == cur_v:
            vol_ratio = cur_v / avg5
    features["volume_ratio"] = round(vol_ratio, 3)

    return features


_bars_cache: dict[str, object] = {}   # symbol -> (df, timestamp)
_ak_consecutive_fails: int = 0        # 连续失败计数（熔断器）

_AK_CIRCUIT_THRESHOLD = 3             # 连续失败 N 次后熔断，直接走 BaoStock
_CACHE_TTL = 3600                     # K 线缓存有效期（秒）


def prefetch_bars(codes: list[str], start_date: str, end_date: str,
                  instrument_type: str | None = None):
    """回测前预取K线，用扩展日期范围覆盖指标前置窗口。"""
    import time
    global _ak_consecutive_fails
    _ak_consecutive_fails = 0
    # 起止日可能落在非交易日，缓存覆盖判断留 7 天容差
    start_slack = (datetime.strptime(start_date, "%Y-%m-%d") + timedelta(days=7)).strftime("%Y-%m-%d")
    end_slack = (datetime.strptime(end_date, "%Y-%m-%d") - timedelta(days=7)).strftime("%Y-%m-%d")
    for code in codes:
        symbol = str(code).split(".")[0].zfill(6)
        cached = _bars_cache.get(symbol)
        if cached and cached[0] is not None:
            df_c = cached[0]
            if "date" in df_c.columns and len(df_c) > 0:
                min_d = str(df_c["date"].iloc[0])
                max_d = str(df_c["date"].iloc[-1])
                if min_d <= start_slack and max_d >= end_slack:
                    continue
        _bars_cache.pop(symbol, None)
        _fetch_daily_bars_extended(symbol, start_date, end_date, instrument_type)
        time.sleep(0.05)


def _fetch_daily_bars_extended(symbol: str, start: str, end: str,
                               instrument_type: str | None = None):
    """获取指定日期范围的完整K线并写入缓存。"""
    import pandas as pd
    import time
    global _ak_consecutive_fails

    start_fmt = start.replace("-", "")
    end_fmt = end.replace("-", "")
    df = None
    try:
        from backend.engine.akshare_client import fund_etf_hist_em, stock_zh_a_hist
        if instrument_type in ("etf_broad", "etf_sector"):
            df = fund_etf_hist_em(symbol=symbol, period="daily",
                                  start_date=start_fmt, end_date=end_fmt, adjust="qfq")
        else:
            df = stock_zh_a_hist(symbol=symbol, period="daily",
                                 start_date=start_fmt, end_date=end_fmt, adjust="qfq")
        _ak_consecutive_fails = 0
    except Exception as e:
        _ak_consecutive_fails += 1
        logger.info("AkShare K线失败 %s: %s，走BaoStock", symbol, e)
        df_bs = _fetch_daily_bars_baostock(symbol, start_fmt, end_fmt)
        if df_bs is not None:
            if "date" in df_bs.columns:
                df_bs["date"] = df_bs["date"].astype(str).str[:10]
            _bars_cache[symbol] = (df_bs, time.time())
        return

    if df is None or df.empty:
        logger.info("AkShare %s 返回空数据，走BaoStock", symbol)
        df_bs = _fetch_daily_bars_baostock(symbol, start_fmt, end_fmt)
        if df_bs is not None and "date" in df_bs.columns:
            df_bs["date"] = df_bs["date"].astype(str).str[:10]
        _bars_cache[symbol] = (df_bs, time.time())
        return
    col_map = {"日期": "date", "开盘": "open", "收盘": "close",
               "最高": "high", "最低": "low", "成交量": "volume", "成交额": "amount"}
    df = df.rename(columns={k: v for k, v in col_map.items() if k in df.columns})
    needed = ["open", "high", "low", "close"]
    if not set(needed).issubset(df.columns):
        _bars_cache[symbol] = (None, time.time())
        return
    for col in needed + ["volume", "amount"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=needed).sort_index()
    if "date" in df.columns:
        df["date"] = df["date"].astype(str).str[:10]
    _bars_cache[symbol] = (df, time.time())


def get_close_price(code: str, date_str: str) -> float | None:
    """从缓存中获取指定日期的收盘价。"""
    return _get_cached_price(code, date_str, "close")


def get_open_price(code: str, date_str: str) -> float | None:
    """从缓存中获取指定日期的开盘价（回测按次日开盘成交用）。"""
    return _get_cached_price(code, date_str, "open")


def _get_cached_price(code: str, date_str: str, col: str) -> float | None:
    symbol = str(code).split(".")[0].zfill(6)
    cached = _bars_cache.get(symbol)
    if not cached or cached[0] is None:
        return None
    df = cached[0]
    if "date" not in df.columns or col not in df.columns:
        return None
    row = df[df["date"] == date_str]
    if row.empty:
        row = df[df["date"] <= date_str]
        if row.empty:
            return None
        return float(row.iloc[-1][col])
    return float(row.iloc[0][col])


def _fetch_daily_bars(code: str, instrument_type: str | None,
                      *, as_of_date: str | None = None):
    import pandas as pd
    import time

    global _ak_consecutive_fails

    symbol = str(code).split(".")[0].zfill(6)

    # ── 命中缓存直接返回 ─────────────────────────────────────
    cached = _bars_cache.get(symbol)
    if cached:
        df_cached, ts = cached
        if time.time() - ts < _CACHE_TTL:
            if df_cached is None:
                return None
            if as_of_date and "date" in df_cached.columns:
                return df_cached[df_cached["date"] <= as_of_date].tail(180)
            return df_cached.tail(180)

    start = (datetime.now() - timedelta(days=260)).strftime("%Y%m%d")
    end = datetime.now().strftime("%Y%m%d")

    def _fallback_baostock():
        """BaoStock 兜底：规范 date 列、写缓存、按 as_of_date 切片。"""
        result = _fetch_daily_bars_baostock(symbol, start, end)
        if result is not None and "date" in result.columns:
            result["date"] = result["date"].astype(str).str[:10]
        _bars_cache[symbol] = (result, time.time())
        if result is None:
            return None
        if as_of_date and "date" in result.columns:
            return result[result["date"] <= as_of_date].tail(180)
        return result.tail(180)

    # ── 熔断器：连续失败超过阈值，跳过 AkShare 直接 BaoStock ──
    if _ak_consecutive_fails >= _AK_CIRCUIT_THRESHOLD:
        return _fallback_baostock()

    # ── 通过 akshare_client（优先 HTTP 服务，fallback 本地）───
    df = None
    try:
        from backend.engine.akshare_client import fund_etf_hist_em, stock_zh_a_hist
        if instrument_type in ("etf_broad", "etf_sector"):
            df = fund_etf_hist_em(symbol=symbol, period="daily",
                                  start_date=start, end_date=end, adjust="qfq")
        else:
            df = stock_zh_a_hist(symbol=symbol, period="daily",
                                 start_date=start, end_date=end, adjust="qfq")
        _ak_consecutive_fails = 0
    except Exception as e:
        _ak_consecutive_fails += 1
        if _ak_consecutive_fails >= _AK_CIRCUIT_THRESHOLD:
            logger.warning("AkShare K线连续失败 %d 次，本轮剩余标的直接走 BaoStock",
                           _ak_consecutive_fails)
        else:
            logger.info("AkShare K线失败 %s（%d/%d）: %s，走 BaoStock",
                        symbol, _ak_consecutive_fails, _AK_CIRCUIT_THRESHOLD, e)
        return _fallback_baostock()

    if df is None or df.empty:
        logger.info("AkShare %s 返回空数据，走 BaoStock", symbol)
        return _fallback_baostock()
    col_map = {
        "日期": "date",
        "开盘": "open",
        "收盘": "close",
        "最高": "high",
        "最低": "low",
        "成交量": "volume",
        "成交额": "amount",
    }
    df = df.rename(columns={k: v for k, v in col_map.items() if k in df.columns})
    needed = ["open", "high", "low", "close"]
    if not set(needed).issubset(df.columns):
        _bars_cache[symbol] = (None, time.time())
        return None
    for col in needed + ["volume", "amount"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=needed).sort_index()
    if "date" in df.columns:
        df["date"] = df["date"].astype(str).str[:10]
    _bars_cache[symbol] = (df, time.time())
    if as_of_date and "date" in df.columns:
        return df[df["date"] <= as_of_date].tail(180)
    return df.tail(180)


def _fetch_daily_bars_baostock(symbol: str, start: str, end: str):
    import baostock as bs
    import pandas as pd

    code = ("sh." if symbol.startswith(("5", "6")) else "sz.") + symbol
    start_date = f"{start[:4]}-{start[4:6]}-{start[6:]}"
    end_date = f"{end[:4]}-{end[4:6]}-{end[6:]}"
    try:
        lg = bs.login()
        if lg.error_code != "0":
            return None
        rs = bs.query_history_k_data_plus(
            code,
            "date,open,high,low,close,volume,amount",
            start_date=start_date,
            end_date=end_date,
            frequency="d",
            adjustflag="2",
        )
        rows = []
        while rs.error_code == "0" and rs.next():
            rows.append(rs.get_row_data())
        if not rows:
            return None
        df = pd.DataFrame(rows, columns=rs.fields)
        for col in ["open", "high", "low", "close", "volume", "amount"]:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        # 不做 tail 截断：长区间回测预取需要完整范围，调用方自行切片
        return df.dropna(subset=["open", "high", "low", "close"])
    except Exception as e:
        logger.info("Qbot策略BaoStock K线拉取失败 %s: %s", symbol, e)
        return None
    finally:
        try:
            bs.logout()
        except Exception:
            pass


def _sig(name: str, vote: float, reason: str, value=None) -> dict:
    return {"name": name, "vote": vote, "reason": reason, "value": value}


def _combine_votes(signals: list[dict]) -> float:
    if not signals:
        return 0.5
    total_weight = 0
    weighted = 0
    weights = {
        "布林线均值回归": 1.1,
        "均线/EMA": 1.0,
        "KDJ+MACD": 1.1,
        "RSI/StochRSI": 1.0,
        "ARBR情绪": 0.8,
        "Aroon趋势": 0.9,
        "RSRS择时": 1.0,
        "主力资金流": 1.0,
    }
    for s in signals:
        w = weights.get(s["name"], 1.0)
        total_weight += w
        weighted += w * float(s.get("vote", 0))
    raw = weighted / total_weight if total_weight else 0
    return max(0.0, min(1.0, 0.5 + raw * 0.35))


def _bollinger_signal(df):
    close = df["close"]
    ma = close.rolling(20).mean()
    std = close.rolling(20).std()
    mid, upper, lower = ma.iloc[-1], (ma + 2 * std).iloc[-1], (ma - 2 * std).iloc[-1]
    price = close.iloc[-1]
    if price <= lower:
        return _sig("布林线均值回归", 1, "价格触及/跌破下轨，均值回归偏多", round(price, 4))
    if price >= upper:
        return _sig("布林线均值回归", -1, "价格触及/突破上轨，短线追高风险", round(price, 4))
    if price > mid:
        return _sig("布林线均值回归", 0.25, "价格位于中轨上方，结构偏稳", round(price, 4))
    return _sig("布林线均值回归", 0, "价格在布林带中性区域", round(price, 4))


def _ma_ema_signal(df):
    close = df["close"]
    ma20 = close.rolling(20).mean().iloc[-1]
    ema25 = close.ewm(span=25, adjust=False).mean().iloc[-1]
    price = close.iloc[-1]
    if price > ma20 and price > ema25:
        return _sig("均线/EMA", 1, "收盘价站上20日均线和25日EMA")
    if price < ma20 and price < ema25:
        return _sig("均线/EMA", -1, "收盘价低于20日均线和25日EMA")
    return _sig("均线/EMA", 0, "价格在均线附近震荡")


def _kdj_macd_signal(df):
    close, high, low = df["close"], df["high"], df["low"]
    low_n = low.rolling(9).min()
    high_n = high.rolling(9).max()
    rsv = (close - low_n) / (high_n - low_n).replace(0, None) * 100
    k = rsv.ewm(com=2, adjust=False).mean()
    d = k.ewm(com=2, adjust=False).mean()
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    dif = ema12 - ema26
    dea = dif.ewm(span=9, adjust=False).mean()
    k_cross = k.iloc[-2] <= d.iloc[-2] and k.iloc[-1] > d.iloc[-1]
    macd_cross = dif.iloc[-2] <= dea.iloc[-2] and dif.iloc[-1] > dea.iloc[-1]
    if k_cross and macd_cross:
        return _sig("KDJ+MACD", 1, "KDJ 与 MACD 同时金叉")
    if k.iloc[-1] > d.iloc[-1] and dif.iloc[-1] > dea.iloc[-1]:
        return _sig("KDJ+MACD", 0.6, "KDJ 与 MACD 均处于多头区")
    if k.iloc[-1] < d.iloc[-1] and dif.iloc[-1] < dea.iloc[-1]:
        return _sig("KDJ+MACD", -0.6, "KDJ 与 MACD 均处于空头区")
    return _sig("KDJ+MACD", 0, "KDJ/MACD 信号分歧")


def _rsi_stochrsi_signal(df):
    close = df["close"]
    delta = close.diff()
    gain = delta.clip(lower=0).rolling(14).mean()
    loss = (-delta.clip(upper=0)).rolling(14).mean()
    rsi = 100 - 100 / (1 + gain / loss.replace(0, None))
    lowest = rsi.rolling(14).min()
    highest = rsi.rolling(14).max()
    stoch = (rsi - lowest) / (highest - lowest).replace(0, None)
    r, s = rsi.iloc[-1], stoch.iloc[-1]
    if r < 35 and s < 0.25:
        return _sig("RSI/StochRSI", 1, "RSI 与 StochRSI 处于低位，存在反弹条件", round(float(r), 2))
    if r > 70 and s > 0.8:
        return _sig("RSI/StochRSI", -1, "RSI 与 StochRSI 处于高位，注意过热", round(float(r), 2))
    if 45 <= r <= 65:
        return _sig("RSI/StochRSI", 0.25, "RSI 位于健康区间", round(float(r), 2))
    return _sig("RSI/StochRSI", 0, "RSI 未给出明确背离/超买超卖", round(float(r), 2))


def _arbr_signal(df):
    high, low, open_, close = df["high"], df["low"], df["open"], df["close"]
    # 先 rolling sum 再处理除零，避免单 bar open==low 时整条被跳过
    ar_num = (high - open_).rolling(26).sum()
    ar_den = (open_ - low).rolling(26).sum()
    ar = ar_num / ar_den.replace(0, None) * 100
    br_num = (high - close.shift(1)).rolling(26).sum()
    br_den = (close.shift(1) - low).rolling(26).sum()
    br = br_num / br_den.replace(0, None) * 100
    arv, brv = ar.iloc[-1], br.iloc[-1]
    if 70 <= arv <= 150 and 70 <= brv <= 180:
        return _sig("ARBR情绪", 0.5, "AR/BR 情绪区间较健康", {"AR": round(float(arv), 1), "BR": round(float(brv), 1)})
    if arv > 180 or brv > 250:
        return _sig("ARBR情绪", -0.7, "AR/BR 过热，短线情绪偏拥挤", {"AR": round(float(arv), 1), "BR": round(float(brv), 1)})
    if arv < 60 and brv < 60:
        return _sig("ARBR情绪", 0.4, "AR/BR 较低，存在情绪修复空间", {"AR": round(float(arv), 1), "BR": round(float(brv), 1)})
    return _sig("ARBR情绪", 0, "AR/BR 情绪中性", {"AR": round(float(arv), 1), "BR": round(float(brv), 1)})


def _aroon_signal(df):
    high, low = df["high"], df["low"]
    period = 25
    recent_high_pos = high.tail(period).values.argmax()
    recent_low_pos = low.tail(period).values.argmin()
    # argmax pos=0 是最老 bar, pos=period-1 是最新 bar
    # Aroon Up = 最高价越近越高(100)，越远越低(0)
    up = recent_high_pos / (period - 1) * 100
    down = recent_low_pos / (period - 1) * 100
    if up >= 70 and up > down:
        return _sig("Aroon趋势", 0.8, "Aroon Up 强于 Down，趋势偏多", {"up": round(float(up), 1), "down": round(float(down), 1)})
    if down >= 70 and down > up:
        return _sig("Aroon趋势", -0.8, "Aroon Down 强于 Up，趋势偏弱", {"up": round(float(up), 1), "down": round(float(down), 1)})
    return _sig("Aroon趋势", 0, "Aroon 未形成单边趋势", {"up": round(float(up), 1), "down": round(float(down), 1)})


def _rsrs_signal(df):
    import numpy as np

    high, low = df["high"], df["low"]
    slopes = []
    n = 18
    for i in range(n, len(df) + 1):
        x = low.iloc[i - n:i].values
        y = high.iloc[i - n:i].values
        if np.std(x) == 0:
            continue
        slopes.append(float(np.polyfit(x, y, 1)[0]))
    if len(slopes) < 30:
        return _sig("RSRS择时", 0, "RSRS 样本不足")
    arr = np.array(slopes[-60:])
    z = (arr[-1] - arr.mean()) / (arr.std() or 1)
    if z > 0.7:
        return _sig("RSRS择时", 0.8, "RSRS 斜率标准分偏强", round(float(z), 2))
    if z < -0.7:
        return _sig("RSRS择时", -0.8, "RSRS 斜率标准分偏弱", round(float(z), 2))
    return _sig("RSRS择时", 0, "RSRS 择时中性", round(float(z), 2))
