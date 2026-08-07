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


_local_days: set[str] | None = None
_local_range: tuple[str, str] | None = None
_local_at = 0.0
_LOCAL_TTL = 1800


def _local_calendar():
    """从本地 K线库反推交易日历。

    库里有哪些日期，那天就开市 —— 15000 多根 K 线的日期集合本身就是一份
    精确的历史日历，不需要任何 API 调用。实测 2026 年 1~7 月 151 个工作日
    里 138 天有 K 线，差的 13 天正是法定节假日。

    只能覆盖历史：今天盘前那一刻当日 K 线还没出来，未来更没有。
    """
    global _local_days, _local_range, _local_at
    import time
    if _local_days is not None and time.time() - _local_at < _LOCAL_TTL:
        return _local_days, _local_range
    try:
        from backend.db import get_db
        from backend.engine.bar_store import COLL as BAR_COLL
        db = get_db()
        if db is None:
            return None, None
        ds = sorted(str(x)[:10] for x in db[BAR_COLL].distinct("date"))
        if len(ds) < 60:            # 太少不足以当日历用
            return None, None
        _local_days, _local_range, _local_at = set(ds), (ds[0], ds[-1]), time.time()
        return _local_days, _local_range
    except Exception as e:
        logger.debug("从K线库反推日历失败: %s", e)
        return None, None


def covers(d=None) -> bool:
    """日历是否覆盖到这一天。超出范围就不能用它下判断。"""
    _ensure()
    if not _days or not _range:
        return False
    return _range[0] <= _d(d) <= _range[1]


def is_trading_day(d=None) -> bool:
    """是不是开市日。三级降级：Tushare日历 → 本地K线库 → 周一到周五。

    本地库只能判历史 —— 今天盘前那一刻当日 K 线还没出来，所以「今天开不开市」
    在没有 Tushare 日历时仍然只能按工作日猜，节假日会误判。
    """
    global _warned
    day = _d(d)
    if covers(day):
        return day in _days

    ld, lr = _local_calendar()
    if ld and lr and lr[0] <= day <= lr[1]:
        return day in ld

    if not _warned:
        _warned = True
        logger.info("交易日历不可用（未配 TUSHARE_TOKEN / 额度未恢复 / 日期超范围），"
                    "退回按工作日判断 —— 节假日会被当成交易日")
    try:
        return datetime.strptime(day, "%Y-%m-%d").weekday() < 5
    except Exception:
        return True


def last_trading_day(on_or_before=None) -> str | None:
    """不晚于给定日期的最近一个开市日。

    Tushare 日历不可用时退回本地 K线库 —— 对 is_fresh 来说这就够了，
    它问的正是「最近一个开市日是哪天」，而那是历史。
    """
    day = _d(on_or_before)
    days = _days if covers(day) else None
    if days is None:
        ld, lr = _local_calendar()
        # 本地库只到昨天/前天，用它判「最近开市日」时把上界放宽
        if ld and lr and day >= lr[0]:
            days = ld
    if not days:
        return None
    for i in range(0, 30):          # 最长假期也就十来天
        probe = (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=i)).strftime("%Y-%m-%d")
        if probe in days:
            return probe
    return None


MARKET_CLOSE = "15:00:00"       # A股收盘


def last_settled_trading_day(now=None) -> str | None:
    """最近一个**已收盘**的交易日。

    和 last_trading_day 的区别只在盘中：当天的日线要收盘后才定稿，盘中拿
    「今天」当基准，会让每一只标的永远判定为不新鲜 —— 实测 2026-08-07
    09:56，库里已是 08-06（上游能给的最新也是它），却每次调用都重新联网。

    收盘后两者一致。
    """
    n = now or datetime.now()
    today = _d(n)
    ltd = last_trading_day(today)
    if not ltd:
        return None
    if ltd != today or n.strftime("%H:%M:%S") >= MARKET_CLOSE:
        return ltd
    # 今天开市但还没收盘 → 基准是上一个交易日
    prev = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=1)
            ).strftime("%Y-%m-%d")
    return last_trading_day(prev)


def status() -> dict:
    _ensure()
    ld, lr = _local_calendar()
    return {
        "available": bool(_days),
        "source": "tushare" if _days else ("本地K线库" if ld else "工作日推断"),
        "days": len(_days) if _days else 0,
        "start": _range[0] if _range else None,
        "end": _range[1] if _range else None,
        "local_days": len(ld) if ld else 0,
        "local_range": list(lr) if lr else None,
        "today_is_trading_day": is_trading_day(),
        "last_trading_day": last_trading_day(),
        # 说清楚当前这一档能做什么：本地库判不了「今天」和未来
        "note": ("完整日历，可判断未来节假日" if _days else
                 ("历史日期精确（来自K线库），但「今天是否开市」仍按工作日推断"
                  if ld else "无日历，全部按周一到周五推断，节假日会误判")),
    }
