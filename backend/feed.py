"""AkShare 行情数据封装，提供实时价格和涨跌停价。"""
import logging
from datetime import date, datetime
from typing import Optional

logger = logging.getLogger(__name__)

_cache: dict = {}  # 简单内存缓存，key=(code, date_str)


def get_realtime_price(stock_code: str) -> Optional[float]:
    """获取最新价，失败返回 None。"""
    try:
        import akshare as ak
        # 同时支持 6位纯数字 和 带交易所后缀
        code = stock_code.split(".")[0]
        df = ak.stock_zh_a_spot_em()
        row = df[df["代码"] == code]
        if row.empty:
            return None
        return float(row.iloc[0]["最新价"])
    except Exception as e:
        logger.warning(f"获取实时价格失败 {stock_code}: {e}")
        return None


def get_price_limits(stock_code: str) -> tuple[Optional[float], Optional[float]]:
    """返回 (涨停价, 跌停价)，ST 股 ±5%，普通股 ±10%。"""
    try:
        import akshare as ak
        code = stock_code.split(".")[0]
        df = ak.stock_zh_a_spot_em()
        row = df[df["代码"] == code]
        if row.empty:
            return None, None
        name = str(row.iloc[0].get("名称", ""))
        close = float(row.iloc[0]["昨收"])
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
        import akshare as ak
        code = stock_code.split(".")[0]
        df = ak.stock_zh_a_spot_em()
        row = df[df["代码"] == code]
        if not row.empty:
            return str(row.iloc[0]["名称"])
    except Exception:
        pass
    return stock_code


def get_batch_prices(stock_codes: list[str]) -> dict[str, float]:
    """批量获取最新价，AkShare 失败自动降级到 BaoStock。"""
    result = _try_akshare_batch(stock_codes)
    if result:
        return result
    # 降级：BaoStock 取最近收盘价
    return _try_baostock_batch(stock_codes)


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
        import baostock as bs
        from datetime import date, timedelta
        lg = bs.login()
        if lg.error_code != "0":
            return result
        # 取最近5天，确保能拿到最新收盘
        end   = date.today().isoformat()
        start = (date.today() - timedelta(days=7)).isoformat()
        for raw_code in stock_codes:
            code = raw_code.split(".")[0]
            prefix = "sh" if code[:1] in ("5", "6", "9") else "sz"
            rs = bs.query_history_k_data_plus(
                f"{prefix}.{code}", "date,close",
                start_date=start, end_date=end,
                frequency="d", adjustflag="3",
            )
            data = rs.get_data()
            if data is not None and not data.empty:
                try:
                    result[code] = float(data.iloc[-1]["close"])
                except Exception:
                    pass
        bs.logout()
        if result:
            logger.info(f"BaoStock 降级获取价格成功，{len(result)} 只")
    except Exception as e:
        logger.warning(f"BaoStock 降级也失败: {e}")
    return result


def is_trading_day() -> bool:
    """判断今天是否为交易日（简单判断，周一到周五）。"""
    return datetime.now().weekday() < 5


def is_trading_time() -> bool:
    """判断当前是否在 A 股交易时段。"""
    now = datetime.now()
    if now.weekday() >= 5:
        return False
    t = now.hour * 100 + now.minute
    return (930 <= t <= 1130) or (1300 <= t <= 1500)
