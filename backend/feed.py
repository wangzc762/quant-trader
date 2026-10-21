"""AkShare 行情数据封装，提供实时价格和涨跌停价。"""
import logging
import time
from datetime import date, datetime
from typing import Optional

logger = logging.getLogger(__name__)

_cache: dict = {}  # 简单内存缓存，key=(code, date_str)

# 整市场快照的缓存：`stock_zh_a_spot_em()` 一次拉全市场 5000+ 行（约 1 秒、数 MB），
# 而下面三个单标的查询都建立在它之上。之前每个标的各拉一次 —— 一次卖出要拉两遍
# （价格 + 涨跌停），行情源一限流就一起失败，报成「获取价格失败」。30 秒足够新：
# 盘中止损是 5 分钟一轮，成交按最新价也允许这点延迟。
_SPOT_TTL = 30.0
_spot_cache: Optional[tuple] = None      # (ts, DataFrame)


def _spot_snapshot():
    """取整市场快照（带 TTL 缓存）。失败抛出，由调用方决定返回值。"""
    global _spot_cache
    now = time.time()
    if _spot_cache is not None and now - _spot_cache[0] < _SPOT_TTL:
        return _spot_cache[1]
    import akshare as ak
    df = ak.stock_zh_a_spot_em()
    _spot_cache = (now, df)
    return df


def _spot_row(stock_code: str):
    """在快照里定位一只标的，返回一行 DataFrame 或 None。"""
    df = _spot_snapshot()
    code = stock_code.split(".")[0]
    row = df[df["代码"] == code]
    if row.empty:
        return None
    return row.iloc[0]


def get_realtime_price(stock_code: str) -> Optional[float]:
    """获取最新价，失败返回 None。"""
    try:
        row = _spot_row(stock_code)
        if row is None:
            return None
        return float(row["最新价"])
    except Exception as e:
        logger.warning(f"获取实时价格失败 {stock_code}: {e}")
        return None


def get_price_limits(stock_code: str) -> tuple[Optional[float], Optional[float]]:
    """返回 (涨停价, 跌停价)，ST 股 ±5%，普通股 ±10%。"""
    try:
        row = _spot_row(stock_code)
        if row is None:
            return None, None
        name = str(row.get("名称", ""))
        close = float(row["昨收"])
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
            return str(row["名称"])
    except Exception:
        pass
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
        import akshare as ak
        df = ak.stock_zh_a_spot_em()
        codes = [c.split(".")[0] for c in stock_codes]
        filtered = df[df["代码"].isin(codes)]
        result = {}
        for _, row in filtered.iterrows():
            try:
                result[str(row["代码"])] = float(row["最新价"])
            except Exception:
                pass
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
                    if price > 0:
                        result[code] = {"price": price, "name": name}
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
                        if price > 0:
                            result[code] = {"price": price, "name": name}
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