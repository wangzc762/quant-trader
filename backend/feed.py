"""行情数据封装：实时价格、涨跌停价、名称，以及批量报价。

单标的查询走「整市场快照 + 30 秒缓存」
------------------------------------
容器里 `akshare.stock_zh_a_spot_em()` 实测一直 `RemoteDisconnected`（出网被限），
而东方财富 `push2.eastmoney.com` 的 HTTP 接口可用（选股的股票路径一直在用）。
所以单标的快照以东财为主源、AkShare 兜底；一次快照是全市场 5000+ 行，而价格 /
涨跌停 / 名称三个查询都建立在它之上（一次卖出要同时看价格和涨跌停），旧实现
每个查询各拉一次。失败不入缓存，免得一次限流变成永久失败。
"""
import logging
import time
from datetime import date, datetime
from typing import Optional

logger = logging.getLogger(__name__)

_cache: dict = {}  # 简单内存缓存，key=(code, date_str)

# 单标的报价缓存：一次卖出要同时看价格与涨跌停，30 秒内复用同一份报价。
_QUOTE_TTL = 30.0
_quote_cache: dict[str, tuple] = {}      # code -> (ts, {"price","prev_close","name"})

_SPOT_TTL = 30.0
_spot_cache: Optional[tuple] = None      # (ts, DataFrame) 整市场快照（东财/AkShare）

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
        return float(value)
    except (TypeError, ValueError):
        return None


def _fetch_quote_fields(code: str) -> Optional[dict]:
    """按「腾讯 → 新浪 → 东财/AkShare 快照」取一只标的的报价。"""
    for fn in (_try_tencent_quotes, _try_sina_quotes):
        try:
            got = fn([code]) or {}
        except Exception as e:
            logger.warning("批量报价源 %s 失败: %s", getattr(fn, "__name__", fn), e)
            got = {}
        hit = got.get(code)
        if hit:
            return {"price": _to_float(hit.get("price")),
                    "prev_close": _to_float(hit.get("prev_close")),
                    "bid1": _to_float(hit.get("bid1")),
                    "ask1": _to_float(hit.get("ask1")),
                    "name": str(hit.get("name") or "")}
    try:
        row = _spot_row(code)      # 东财直连 / AkShare 兜底（容器里通常不可用）
    except Exception as e:
        logger.warning("快照源失败 %s: %s", code, e)
        row = None
    if row is None:
        return None
    return {"price": _to_float(row.get("最新价")),
            "prev_close": _to_float(row.get("昨收")),
            "name": str(row.get("名称") or "")}


def _quote(stock_code: str) -> Optional[dict]:
    """取一只标的的报价（带 30 秒缓存）。失败返回 None，且不缓存失败。"""
    code = str(stock_code).split(".")[0]
    now = time.time()
    hit = _quote_cache.get(code)
    if hit and now - hit[0] < _QUOTE_TTL:
        return hit[1]
    try:
        info = _fetch_quote_fields(code)
    except Exception as e:
        logger.warning(f"获取报价失败 {stock_code}: {e}")
        return None
    if not info:
        return None
    _quote_cache[code] = (now, info)
    return info


def get_quote(stock_code: str) -> Optional[dict]:
    """一只标的的完整报价：price / prev_close / bid1 / ask1 / name（30 秒缓存）。

    模拟撮合要用买一/卖一价，不能只看最新价：`matching.price_mode` 是
    ask1/bid1 时，按最新价成交会把买卖价差算错（实测茅台买一 1309.59、
    卖一 1309.69，一进一出差 0.1 元）。
    """
    return _quote(stock_code)


def get_realtime_price(stock_code: str) -> Optional[float]:
    """获取最新价，失败返回 None。"""
    info = _quote(stock_code)
    if not info:
        return None
    return info.get("price")


def get_price_limits(stock_code: str) -> tuple[Optional[float], Optional[float]]:
    """返回 (涨停价, 跌停价)，ST 股 ±5%，普通股 ±10%。"""
    info = _quote(stock_code)
    if not info:
        return None, None
    name = info.get("name") or ""
    close = info.get("prev_close")
    if not close:
        return None, None
    pct = 0.05 if "ST" in name.upper() else 0.10
    upper = round(close * (1 + pct), 2)
    lower = round(close * (1 - pct), 2)
    return upper, lower


def get_stock_name(stock_code: str) -> str:
    """获取股票名称。"""
    info = _quote(stock_code)
    if info:
        name = str(info.get("name") or "").strip()
        if name:
            return name
    return stock_code


def get_batch_quotes(stock_codes: list[str]) -> dict[str, dict]:
    """批量获取行情，返回 {code: {"price": float, "name": str}}。

    优先腾讯 → 新浪，降级时名称可能为空。
    """
    result = _try_tencent_quotes(stock_codes)
    if result:
        return result
    result = _try_sina_quotes(stock_codes)
    if result:
        return result
    # 降级：只有价格，没有名称
    prices = get_batch_prices(stock_codes)
    return {c: {"price": p, "name": ""} for c, p in prices.items()}


def get_batch_prices(stock_codes: list[str]) -> dict[str, float]:
    """Get latest prices with Tencent/Sina first, then AkShare and BaoStock."""
    result = _try_tencent_batch(stock_codes)
    if result:
        return result
    result = _try_sina_batch(stock_codes)
    if result:
        return result
    result = _try_akshare_batch(stock_codes)
    if result:
        return result
    return _try_baostock_batch(stock_codes)


def _try_tencent_batch(stock_codes: list[str]) -> dict[str, float]:
    """????? HTTP ?????????? IPv4 IP ????? DNS ? IPv6 ???"""
    import re
    import requests

    codes = [_make_sina_code(c) for c in stock_codes]
    if not codes:
        return {}
    # qt.gtimg.cn ??? IPv4??? Host header ???
    endpoints = [
        "http://119.147.12.144/q=",
        "http://119.147.12.145/q=",
    ]
    headers = {"Host": "qt.gtimg.cn", "User-Agent": "Mozilla/5.0"}
    for base_url in endpoints:
        try:
            result = {}
            for i in range(0, len(codes), 100):
                batch = codes[i : i + 100]
                r = requests.get(base_url + ",".join(batch), headers=headers, timeout=8)
                r.raise_for_status()
                for segment in r.text.split(";"):
                    if "~" not in segment or '="' not in segment:
                        continue
                    inner = segment.split('="', 1)[1].rstrip('"')
                    parts = inner.split("~")
                    if len(parts) < 4:
                        continue
                    code = parts[2]
                    try:
                        price = float(parts[3])
                    except Exception:
                        continue
                    if price > 0:
                        result[code] = price
            if result:
                logger.info(f"Tencent price fetch succeeded: {len(result)} symbols")
                return result
        except Exception as e:
            logger.warning(f"Tencent price fetch failed {base_url}: {e}")
    return {}



def _try_sina_batch(stock_codes: list[str]) -> dict[str, float]:
    """????? HTTP ?????????? IPv4 IP ????? DNS ? IPv6 ???"""
    import re
    import requests

    codes = [_make_sina_code(c) for c in stock_codes]
    if not codes:
        return {}
    endpoints = [
        "http://125.94.246.104/list=",
        "http://119.3.232.150/list=",
    ]
    headers = {
        "Host": "hq.sinajs.cn",
        "Referer": "https://finance.sina.com.cn/",
        "User-Agent": "Mozilla/5.0",
    }
    for base_url in endpoints:
        try:
            result = {}
            for i in range(0, len(codes), 100):
                batch = codes[i : i + 100]
                r = requests.get(base_url + ",".join(batch), headers=headers, timeout=8)
                r.raise_for_status()
                for line in r.text.splitlines():
                    m = re.match(r'var hq_str_\w+(\d{6})="([^"]*)"', line)
                    if not m:
                        continue
                    code = m.group(1)
                    fields = m.group(2).split(",")
                    if len(fields) >= 4:
                        try:
                            price = float(fields[3])
                        except Exception:
                            continue
                        if price > 0:
                            result[code] = price
            if result:
                logger.info(f"Tencent price fetch succeeded: {len(result)} symbols")
                return result
        except Exception as e:
            logger.warning(f"Sina price fetch failed {base_url}: {e}")
    return {}


def _try_akshare_batch(stock_codes: list[str]) -> dict[str, float]:
    try:
        df = _spot_snapshot()      # 与单标的查询共用同一份快照（带 TTL 缓存）
        codes = [c.split(".")[0] for c in stock_codes]
        filtered = df[df["代码"].astype(str).isin(codes)]
        result = {}
        for _, row in filtered.iterrows():
            price = _to_float(row.get("最新价"))
            if price:
                result[str(row["代码"])] = price
        if result:
            logger.info(f"AkShare 批量获取价格成功，{len(result)} 只")
        return result
    except Exception as e:
        logger.warning(f"批量获取价格失败: {e}")
        return {}


def _try_baostock_batch(stock_codes: list[str]) -> dict[str, float]:
    """用 BaoStock 最近一个交易日收盘价作为备用。"""
    result = {}
    try:
        # 复用全局会话：这里原先每次 login/logout，login 要 30~150 秒，而且
        # logout 会把共享会话一起注销，导致之后每次取K线都要重新登录。
        from backend.engine.baostock_session import query_k_data
        from datetime import date, timedelta
        # 取最近5天，确保能拿到最新收盘
        end   = date.today().isoformat()
        start = (date.today() - timedelta(days=7)).isoformat()
        for raw_code in stock_codes:
            code = raw_code.split(".")[0]
            prefix = "sh" if code[:1] in ("5", "6", "9") else "sz"
            rows, fields = query_k_data(
                f"{prefix}.{code}", start, end,
                fields="date,close", adjustflag="3")
            if rows:
                try:
                    result[code] = float(rows[-1][fields.index("close")])
                except Exception:
                    pass
        if result:
            logger.info(f"BaoStock 降级获取价格成功，{len(result)} 只")
    except Exception as e:
        logger.warning(f"BaoStock 降级也失败: {e}")
    return result


def is_trading_day() -> bool:
    """今天是否为交易日。

    有交易日历（配了 TUSHARE_TOKEN）就用真日历，否则退回周一到周五 ——
    后者在国庆春节会误判成交易日，照样跑盘前分析。
    """
    from backend.engine.trade_calendar import is_trading_day as cal_is_trading_day
    return cal_is_trading_day()


def is_trading_time() -> bool:
    """判断当前是否在 A 股交易时段。"""
    now = datetime.now()
    if now.weekday() >= 5:
        return False
    t = now.hour * 100 + now.minute
    return (930 <= t <= 1130) or (1300 <= t <= 1500)


def _try_tencent_quotes(stock_codes: list[str]) -> dict[str, dict]:
    """腾讯行情，返回 {code: {"price": float, "name": str}}。"""
    import requests

    codes = [_make_sina_code(c) for c in stock_codes]
    if not codes:
        return {}
    endpoints = [
        "http://119.147.12.144/q=",
        "http://119.147.12.145/q=",
    ]
    headers = {"Host": "qt.gtimg.cn", "User-Agent": "Mozilla/5.0"}
    for base_url in endpoints:
        try:
            result = {}
            for i in range(0, len(codes), 100):
                batch = codes[i : i + 100]
                r = requests.get(base_url + ",".join(batch), headers=headers, timeout=8)
                r.raise_for_status()
                for segment in r.text.split(";"):
                    if "~" not in segment or '="' not in segment:
                        continue
                    inner = segment.split('="', 1)[1].rstrip('"')
                    parts = inner.split("~")
                    if len(parts) < 4:
                        continue
                    code = parts[2]
                    name = parts[1] if len(parts) > 1 else ""
                    try:
                        price = float(parts[3])
                    except Exception:
                        continue
                    prev_close = None
                    if len(parts) > 4:
                        try:
                            prev_close = float(parts[4])
                        except Exception:
                            prev_close = None
                    # 买一价(9) / 卖一价(19)：模拟撮合按档位成交才真实。
                    # 实测字段序：0 市场 1 名称 2 代码 3 最新 4 昨收 5 今开
                    # 6 成交量 7 外盘 8 内盘 9 买一价 10 买一量 … 19 卖一价 20 卖一量
                    bid1 = ask1 = None
                    for idx, key in ((9, "bid1"), (19, "ask1")):
                        if len(parts) > idx:
                            try:
                                val = float(parts[idx])
                            except Exception:
                                val = None
                            if val and val > 0:
                                if key == "bid1":
                                    bid1 = val
                                else:
                                    ask1 = val
                    if price > 0:
                        result[code] = {"price": price, "name": name,
                                        "prev_close": prev_close,
                                        "bid1": bid1, "ask1": ask1}
            if result:
                logger.info(f"Tencent quotes fetch succeeded: {len(result)} symbols")
                return result
        except Exception as e:
            logger.warning(f"Tencent quotes fetch failed {base_url}: {e}")
    return {}


def _try_sina_quotes(stock_codes: list[str]) -> dict[str, dict]:
    """新浪行情，返回 {code: {"price": float, "name": str}}。"""
    import re
    import requests

    codes = [_make_sina_code(c) for c in stock_codes]
    if not codes:
        return {}
    endpoints = [
        "http://125.94.246.104/list=",
        "http://119.3.232.150/list=",
    ]
    headers = {
        "Host": "hq.sinajs.cn",
        "Referer": "https://finance.sina.com.cn/",
        "User-Agent": "Mozilla/5.0",
    }
    for base_url in endpoints:
        try:
            result = {}
            for i in range(0, len(codes), 100):
                batch = codes[i : i + 100]
                r = requests.get(base_url + ",".join(batch), headers=headers, timeout=8)
                r.raise_for_status()
                for line in r.text.splitlines():
                    m = re.match(r'var hq_str_\w+(\d{6})="([^"]*)"', line)
                    if not m:
                        continue
                    code = m.group(1)
                    fields = m.group(2).split(",")
                    if len(fields) >= 4:
                        name = fields[0]
                        try:
                            price = float(fields[3])
                        except Exception:
                            continue
                        prev_close = None
                        try:
                            prev_close = float(fields[2])      # 新浪：0 名称 1 今开 2 昨收 3 现价
                        except Exception:
                            prev_close = None
                        if price > 0:
                            result[code] = {"price": price, "name": name,
                                            "prev_close": prev_close}
            if result:
                logger.info(f"Sina quotes fetch succeeded: {len(result)} symbols")
                return result
        except Exception as e:
            logger.warning(f"Sina quotes fetch failed {base_url}: {e}")
    return {}


def _make_sina_code(stock_code: str) -> str:
    """Convert a 6-digit A-share code to Sina quote code."""
    code = stock_code.split(".")[0].zfill(6)
    prefix = "sh" if code[:1] in ("5", "6", "9") else "sz"
    return f"{prefix}{code}"