"""A股交易日历。

原来判断交易日就是 `weekday() < 5` —— 国庆春节照样跑盘前分析，白烧 LLM
token、白打行情源；K线新鲜度也只能用「4 天内」这种模糊容差来兜周末。

Tushare 的 trade_cal 接口不要积分，但限 1 次/小时。日历是静态数据，
取一次存 MongoDB 就够用一年，这个频率绰绰有余。

没有 token 或取数失败时退回原来的周一到周五判断，并在日志里说清楚 ——
悄悄退回去会让人以为节假日已经处理好了。
"""
from __future__ import annotations

import logging
import os
import threading
from datetime import date, datetime, timedelta

logger = logging.getLogger(__name__)

COLL = "trade_calendar"
_lock = threading.Lock()
_days: set[str] | None = None       # 开市日集合 YYYY-MM-DD
_range: tuple[str, str] | None = None
_warned = False
_next_try = 0.0                     # 下次允许拉取的时间戳
RETRY_AFTER = 3600                  # 拉取失败后隔多久再试（接口限 1 次/小时）


def _d(x=None) -> str:
    if x is None:
        return date.today().strftime("%Y-%m-%d")
    if isinstance(x, (date, datetime)):
        return x.strftime("%Y-%m-%d")
    s = str(x)[:10]
    return s if "-" in s else f"{s[:4]}-{s[4:6]}-{s[6:8]}"


def _load_from_db() -> bool:
    global _days, _range
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return False
        doc = db[COLL].find_one({"_id": "SSE"})
        if not doc or not doc.get("open_days"):
            return False
        _days = set(doc["open_days"])
        _range = (doc.get("start", ""), doc.get("end", ""))
        return True
    except Exception as e:
        logger.debug("读取交易日历失败: %s", e)
        return False


def refresh(years_back: int = 3, years_ahead: int = 1) -> dict:
    """从 Tushare 拉取日历并落库。没配 token 直接返回未启用。"""
    global _days, _range
    token = os.getenv("TUSHARE_TOKEN", "").strip()
    if not token:
        return {"ok": False, "message": "未配置 TUSHARE_TOKEN，交易日历不可用"}
    try:
        import tushare as ts
        ts.set_token(token)
        pro = ts.pro_api()
        y = date.today().year
        start = f"{y - years_back}0101"
        end = f"{y + years_ahead}1231"
        df = pro.trade_cal(exchange="SSE", start_date=start, end_date=end)
    except Exception as e:
        # 1 次/小时的限制很容易撞上，不是错误，如实说明即可
        return {"ok": False, "message": f"拉取交易日历失败：{str(e)[:120]}"}
    if df is None or df.empty:
        return {"ok": False, "message": "交易日历返回空"}

    opens = sorted(_d(r) for r in df[df["is_open"] == 1]["cal_date"])
    if not opens:
        return {"ok": False, "message": "交易日历里没有开市日"}
    try:
        from backend.db import get_db
        db = get_db()
        if db is not None:
            db[COLL].update_one(
                {"_id": "SSE"},
                {"$set": {"open_days": opens, "start": opens[0], "end": opens[-1],
                          "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}},
                upsert=True)
    except Exception as e:
        logger.warning("交易日历落库失败: %s", e)
    with _lock:
        _days = set(opens)
        _range = (opens[0], opens[-1])
    logger.info("交易日历已更新：%d 个开市日（%s ~ %s）", len(opens), opens[0], opens[-1])
    return {"ok": True, "days": len(opens), "start": opens[0], "end": opens[-1],
            "message": f"已加载 {len(opens)} 个开市日（{opens[0]} ~ {opens[-1]}）"}


def _ensure():
    """装载日历：先读库；库里没有再拉网，失败后隔一小时才重试。

    不能「失败一次就永久放弃」—— trade_cal 限 1 次/小时，很容易第一次就
    撞上限额，那样得重启进程才会再试，节假日判断就一直是错的。
    """
    global _next_try
    import time
    if _days:
        return
    with _lock:
        if _days:
            return
        if _load_from_db():
            return
        if time.time() < _next_try:
            return
        _next_try = time.time() + RETRY_AFTER
    r = refresh()
    if not r.get("ok"):
        logger.info("交易日历暂不可用（%s），%d 分钟后重试",
                    r.get("message", ""), RETRY_AFTER // 60)


def covers(d=None) -> bool:
    """日历是否覆盖到这一天。超出范围就不能用它下判断。"""
    _ensure()
    if not _days or not _range:
        return False
    return _range[0] <= _d(d) <= _range[1]


def is_trading_day(d=None) -> bool:
    """是不是开市日。日历不可用时退回「周一到周五」，并提示一次。"""
    global _warned
    day = _d(d)
    if covers(day):
        return day in _days
    if not _warned:
        _warned = True
        logger.info("交易日历不可用（未配 TUSHARE_TOKEN 或未覆盖该日期），"
                    "退回按工作日判断 —— 节假日会被当成交易日")
    try:
        return datetime.strptime(day, "%Y-%m-%d").weekday() < 5
    except Exception:
        return True


def last_trading_day(on_or_before=None) -> str | None:
    """不晚于给定日期的最近一个开市日。日历不可用返回 None。"""
    day = _d(on_or_before)
    if not covers(day):
        return None
    for i in range(0, 30):          # 最长假期也就十来天
        probe = (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=i)).strftime("%Y-%m-%d")
        if probe in _days:
            return probe
    return None


def status() -> dict:
    _ensure()
    return {
        "available": bool(_days),
        "days": len(_days) if _days else 0,
        "start": _range[0] if _range else None,
        "end": _range[1] if _range else None,
        "today_is_trading_day": is_trading_day(),
        "last_trading_day": last_trading_day(),
    }
