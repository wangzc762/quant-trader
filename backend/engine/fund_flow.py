"""主力资金流数据与因子信号。

数据源：东财个股资金流历史（AkShare stock_individual_fund_flow，约 120 个交易日）。
实时与回测统一口径：取指定日期（或最新一日）的主力净流入净占比。
超出数据范围（更早的回测日期）返回 None，因子按中性处理。
"""
from __future__ import annotations

import logging
import threading
import time

logger = logging.getLogger(__name__)

_cache: dict[str, tuple] = {}     # symbol -> (df | None, ts)
_cache_lock = threading.Lock()
_CACHE_TTL = 3600                 # 资金流数据缓存 1 小时

_PCT_COL = "主力净流入-净占比"
_AMT_COL = "主力净流入-净额"


def _fetch_fund_flow(symbol: str):
    """拉取单股资金流历史，规范列后返回 DataFrame（失败返回 None）。"""
    market = "sh" if symbol.startswith(("5", "6", "9")) else "sz"
    df = None
    try:
        from backend.engine.akshare_client import stock_individual_fund_flow
        df = stock_individual_fund_flow(stock=symbol, market=market)
    except Exception as e:
        logger.info("资金流获取失败 %s: %s", symbol, e)
        return None
    if df is None or df.empty or _PCT_COL not in df.columns:
        return None
    df = df.copy()
    df["日期"] = df["日期"].astype(str).str[:10]
    return df


def _flow_source(df) -> str:
    """这份数据来自哪个源。东财主力口径 vs 同花顺全单口径不是一回事。"""
    if df is not None and "数据源" in df.columns and len(df):
        return str(df.iloc[-1]["数据源"])
    return ""


def _get_df(symbol: str):
    with _cache_lock:
        cached = _cache.get(symbol)
        if cached and time.time() - cached[1] < _CACHE_TTL:
            return cached[0]
    df = _fetch_fund_flow(symbol)
    with _cache_lock:
        _cache[symbol] = (df, time.time())
    return df


def get_fund_flow(code: str, as_of_date: str | None = None) -> dict | None:
    """返回指定日期（或最新一日）的主力资金流 {date, net_amount, net_pct}。

    as_of_date 早于数据范围或当日无记录时取 <= as_of_date 的最近一日；
    完全取不到返回 None。
    """
    symbol = str(code).split(".")[0].zfill(6)
    df = _get_df(symbol)
    if df is None or df.empty:
        return None
    rows = df if as_of_date is None else df[df["日期"] <= as_of_date]
    if rows.empty:
        return None
    row = rows.iloc[-1]
    try:
        return {
            "date": str(row["日期"]),
            "net_amount": float(row.get(_AMT_COL) or 0),
            "net_pct": float(row.get(_PCT_COL) or 0),
            "source": _flow_source(df),
        }
    except Exception:
        return None


def fund_flow_vote(net_pct: float) -> tuple[float, str]:
    """主力净占比 → 投票值与理由（纯函数，可单测）。"""
    if net_pct >= 5:
        return 1.0, f"主力大幅净流入（净占比 +{net_pct:.1f}%）"
    if net_pct >= 2:
        return 0.6, f"主力温和净流入（净占比 +{net_pct:.1f}%）"
    if net_pct <= -5:
        return -1.0, f"主力大幅净流出（净占比 {net_pct:.1f}%）"
    if net_pct <= -2:
        return -0.6, f"主力温和净流出（净占比 {net_pct:.1f}%）"
    return 0.0, f"主力资金进出均衡（净占比 {net_pct:+.1f}%）"


def fund_flow_signal(code: str, as_of_date: str | None = None) -> dict | None:
    """生成「主力资金流」因子信号（qbot signals 格式），无数据返回 None。

    注意：回测早于资金流数据范围（约 120 交易日）时返回 None，因子中性。
    """
    flow = get_fund_flow(code, as_of_date)
    if flow is None:
        return None
    # 回测精确性保护：要求数据日期与请求日期不超过 7 天（停牌容忍），
    # 否则说明该日期无资金流数据（超出范围），不投票
    if as_of_date and flow["date"] < as_of_date:
        from datetime import datetime
        try:
            gap = (datetime.strptime(as_of_date, "%Y-%m-%d")
                   - datetime.strptime(flow["date"], "%Y-%m-%d")).days
            if gap > 7:
                return None
        except Exception:
            return None
    vote, reason = fund_flow_vote(flow["net_pct"])
    value = {"净占比": flow["net_pct"], "净额(万)": round(flow["net_amount"] / 1e4, 1)}
    src = flow.get("source") or ""
    if src:
        # 备用源是全单口径，投票阈值是按东财主力口径标定的，不能装作同一回事。
        # 打出来让人看见，而不是悄悄按同一套阈值投票。
        reason += f"（数据源：{src}，与主力口径不同，仅供参考）"
        value["数据源"] = src
    return {
        "name": "主力资金流",
        "vote": vote,
        "reason": reason,
        "value": value,
    }
