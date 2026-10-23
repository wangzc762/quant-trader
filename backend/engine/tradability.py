"""这只标的今天还能不能交易 —— 停牌检查。

为什么需要
────────
八个技术因子照样能给停牌股算出漂亮的分数，风控也照样放行，一直要到
下单那一步才发现挂不进去。更麻烦的是卖出：止损信号被生成、被通知、
被记进待办，人以为已经跑掉了，实际上根本没成交。

所以停牌要**同时**挡买和卖 —— 这跟大盘择时不一样，那个只挡新开仓。

取不到数据时放行
──────────────
数据缺失不该变成交易禁令。停牌本来就是少数情况（实测全市场一天十几只），
把「查不到」当成「停牌」会让整个系统停摆。
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# suspend_d 的 suspend_type：S=停牌，R=复牌。
# 只有 S 才是「今天不能交易」；R 说明当天已经复牌了。
SUSPENDED = "S"
# 停牌记录允许比请求日期旧几天。停牌期间每天都会有记录，所以容忍度要小 ——
# 拿一周前的停牌记录判定今天停牌，会把已经复牌的股票一直挡在外面。
MAX_GAP_DAYS = 1


def is_suspended(code: str, as_of_date: str | None = None) -> bool:
    """这只标的在指定日期是否停牌。查不到一律返回 False（放行）。"""
    try:
        from backend.engine import metrics_store
        row = metrics_store.get("suspend", code, as_of_date,
                                max_gap_days=MAX_GAP_DAYS)
    except Exception as e:
        logger.debug("停牌查询失败 %s: %s", code, e)
        return False
    if not row:
        return False
    return str(row.get("suspend_type") or "").upper() == SUSPENDED


def check_tradable(code: str, as_of_date: str | None = None
                   ) -> tuple[bool, str | None]:
    """(能否交易, 不能的原因)。给风控直接用。"""
    if is_suspended(code, as_of_date):
        return False, "该标的停牌中，今日无法成交"
    return True, None


def _fetch_marker() -> dict:
    """最近一次停牌数据拉取的标记（metrics_ingest 写入）。"""
    try:
        from backend.db import get_db
        return get_db()["market_meta"].find_one({"_id": "suspend_fetch"}) or {}
    except Exception as e:
        logger.debug("停牌拉取标记读取失败: %s", e)
        return {}


def status() -> dict:
    """停牌保护到底有没有在生效。

    为什么需要这个函数
    ──────────────────
    `is_suspended` 查不到就放行，这在数据源正常时是对的；但「今天没人停牌」
    和「没有权限、永远查不到」在库里长得一模一样（都是空）。

    2026-10-24 复查发现前一次判断本身也是错的：库里 0 行并不代表数据源坏。
    `suspend_d(trade_date=20261022)` 全市场返回 8 行，而关注名单（ETF + 两只
    自选股）里没人停牌，所以入库 0 行是正常结果 —— 却把「今天没人停牌」误报
    成「停牌保护未生效」。真正的判据是「数据源今天有没有应答」，也就是
    metrics_ingest 落下的拉取标记。
    """
    marker = _fetch_marker()
    fetched = int(marker.get("fetched") or 0)
    mark_date = marker.get("date")
    try:
        from backend.engine import metrics_store
        cov = metrics_store.coverage("suspend")
    except Exception as e:
        return {"active": False, "rows": 0, "newest": None, "fetched": fetched,
                "reason": f"停牌数据不可读: {str(e)[:60]}"}
    rows = int(cov.get("rows") or 0)
    newest = cov.get("newest")
    if rows > 0 and newest and not metrics_store.is_live_stale(newest):
        return {"active": True, "rows": rows, "newest": newest,
                "fetched": fetched, "reason": ""}
    # 库里只存关注名单的停牌记录；真正的判据是「今天拉取过」。
    if mark_date and not metrics_store.is_live_stale(mark_date):
        return {"active": True, "rows": rows, "newest": newest,
                "fetched": fetched, "last_fetch": mark_date, "reason": ""}
    if mark_date:
        return {"active": False, "rows": rows, "newest": newest,
                "fetched": fetched, "last_fetch": mark_date,
                "reason": f"停牌数据最后一次拉取是 {mark_date}，已过期，"
                          f"停牌保护当前未生效"}
    return {"active": False, "rows": rows, "newest": newest, "fetched": fetched,
            "reason": ("从未成功拉取过停牌数据（suspend_d 没被调用或全部失败），"
                       "无法区分「今天没人停牌」与「没权限」，停牌保护当前未生效")}
