"""行情快照封装：提供单标的最新价 / 涨跌停价 / 名称。

为什么不用 AkShare 直连
----------------------
容器里 `akshare.stock_zh_a_spot_em()` 实测一直 `RemoteDisconnected`（出网被限），
而东方财富 `push2.eastmoney.com` 的 HTTP 接口是可用的（选股的股票路径一直在用）。
所以这里直接用东财接口，AkShare 仅作最后兜底。

为什么要缓存
------------
一次快照是全市场 5000+ 行（约 1 秒），而价格 / 涨跌停 / 名称三个查询都建立在
它之上；卖出要同时看价格和涨跌停，旧实现会各拉一次。30 秒 TTL 足够新（盘中止损
5 分钟一轮，成交按最新价也允许这点延迟），失败不入缓存，免得一次限流变成永久失败。
"""
import logging
import time
from typing import Optional

logger = logging.getLogger(__name__)

_cache: dict = {}  # 简单内存缓存，key=(code, date_str)

_SPOT_TTL = 30.0
_spot_cache: Optional[tuple] = None      # (ts, DataFrame)

_EM_URLS = (
    "http://push2.eastmoney.com/api/qt/clist/get",
    "http://14.push2.eastmoney.com/api/qt/clist/get",
)
_EM_PARAMS = {
    "pn": "1", "pz": "5000", "po": "1", "np": "1",
    "ut": "bd1d9ddb04089700cf9c27f6f7426281",
    "fltt": "2", "invt": "2", "fid": "f3",
    "fs": "m:0 t:6,m:0 t:80,m:1 t:2,m:1 t:23,m:0 t:81 s:2048",
    # f12 代码 / f14 名称 / f2 最新价 / f18 昨收（涨跌停要用）
    "fields": "f12,f14,f2,f18",
}
_EM_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://quote.eastmoney.com/",
}


def _fetch_spot_em():
    """东财全市场 A 股快照，返回列 代码/名称/最新价/昨收。"""
    import pandas as pd
    import requests

    last_err = None
    for url in _EM_URLS:
        try:
            rows = []
            total = 0
            for page in range(1, 31):
                params = {**_EM_PARAMS, "pn": str(page)}
                r = requests.get(url, params=params, headers=_EM_HEADERS, timeout=12)
                r.raise_for_status()
                data = (r.json() or {}).get("data") or {}
                diff = data.get("diff") or []
                if not diff:
                    break
                rows.extend(diff)
                total = int(data.get("total") or 0)
                if total and len(rows) >= total:
                    break
            if rows:
                df = pd.DataFrame(rows).rename(
                    columns={"f12": "代码", "f14": "名称", "f2": "最新价", "f18": "昨收"})
                for col in ("代码", "名称", "最新价", "昨收"):
                    if col not in df.columns:
                        df[col] = None
                return df[["代码", "名称", "最新价", "昨收"]]
            last_err = RuntimeError("东方财富返回空列表")
        except Exception as e:      # 换下一个域名
            last_err = e
    raise RuntimeError(f"行情快照获取失败: {last_err}")


def _fetch_spot_akshare():
    """AkShare 兜底（容器里通常不可用，本地开发常用）。"""
    import akshare as ak
    df = ak.stock_zh_a_spot_em()
    for col in ("代码", "名称", "最新价", "昨收"):
        if col not in df.columns:
            df[col] = None
    return df


def _spot_snapshot():
    """取整市场快照（带 TTL 缓存）。整体失败时抛出，由调用方决定返回值。"""
    global _spot_cache
    now = time.time()
    if _spot_cache is not None and now - _spot_cache[0] < _SPOT_TTL:
        return _spot_cache[1]
    try:
        df = _fetch_spot_em()
    except Exception as e:
        logger.warning("东方财富快照失败（%s），回退 AkShare", e)
        df = _fetch_spot_akshare()
    _spot_cache = (now, df)
    return df


def _spot_row(stock_code: str):
    """在快照里定位一只标的，返回一行（pandas Series）或 None。"""
    df = _spot_snapshot()
    code = str(stock_code).split(".")[0]
    try:
        row = df[df["代码"].astype(str) == code]
    except Exception:
        return None
    if row.empty:
        return None
    return row.iloc[0]


def _to_float(value) -> Optional[float]:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out


def get_realtime_price(stock_code: str) -> Optional[float]:
    """获取最新价，失败返回 None。"""
    try:
        row = _spot_row(stock_code)
        if row is None:
            return None
        return _to_float(row["最新价"])
    except Exception as e:
        logger.warning(f"获取实时价格失败 {stock_code}: {e}")
        return None


def get_price_limits(stock_code: str) -> tuple[Optional[float], Optional[float]]:
    """返回 (涨停价, 跌停价)，ST 股 ±5%，普通股 ±10%。"""
    try:
        row = _spot_row(stock_code)
        if row is None:
            return None, None
        name = str(row.get("名称", "") or "")
        close = _to_float(row.get("昨收"))
        if close is None:
            return None, None
        pct = 0.05 if "ST" in name.upper() else 0.10
        upper = round(close * (1 + pct), 2)
        lower = round(close * (1 - pct), 2)
        return upper, lower
    except Exception as e:
        logger.warning(f"获取涨跌停价失败 {stock_code}: {e}")
        return None, None


def get_stock_name(stock_code: str) -> str:
    """获取股票名称。"""
    try:
        row = _spot_row(stock_code)
        if row is not None:
            name = str(row.get("名称") or "").strip()
            if name:
                return name
    except Exception:
        pass
    return stock_code
