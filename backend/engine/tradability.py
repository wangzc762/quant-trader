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


def status() -> dict:
    """停牌保护到底有没有在生效。

    为什么需要这个函数
    ──────────────────
    `is_suspended` 查不到就放行，这在数据源正常时是对的；但实测 2026-10-22
    起 `suspend_d` 连续多个交易日返回 0 行 —— 「今天没人停牌」和「没有权限、
    永远查不到」在库里的样子一模一样（都是空）。于是「停牌挡买卖」这个保护
    是空转的，而任何台账上都看不出来。

    这里把「保护是否真的在工作」变成可读的状态，供盘后阶段/台账打印。
    """
    try:
        from backend.engine import metrics_store
        cov = metrics_store.coverage("suspend")
    except Exception as e:
        return {"active": False, "rows": 0, "newest": None,
                "reason": f"停牌数据不可读: {str(e)[:60]}"}
    rows = int(cov.get("rows") or 0)
    newest = cov.get("newest")
    if rows == 0:
        return {"active": False, "rows": 0, "newest": None,
                "reason": ("suspend 数据从未入库（上游返回空，无法区分「无停牌」与"
                           "「无权限」），停牌保护当前未生效")}
    if metrics_store.is_live_stale(newest):
        return {"active": False, "rows": rows, "newest": newest,
                "reason": f"停牌数据最新只到 {newest}，已过期，停牌保护当前未生效"}
    return {"active": True, "rows": rows, "newest": newest, "reason": ""}
