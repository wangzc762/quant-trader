"""Tushare 官方接口（api.tushare.pro）。

数值类指标（资金流、估值、停牌、交易日历、指数权重）全部走这里 ——
它就是数据源本身，不经过任何第三方转手。第三方中转已于 2026-08
移除（两家 token 过期且不再续），文本类数据（新闻/公告/成分股）
改走东财免费直连接口（见 company_news / news_ingest）。

实测这个 token 的权限（2026-08-03）
──────────────────────────────────
  可用：moneyflow（全市场 5197 行）、daily_basic（5528 行）、
        suspend_d、index_daily、index_weight、trade_cal
  无权限：news、major_news、anns_d、fund_portfolio、cyq_perf
"""
from __future__ import annotations

import logging
import os
import threading
import time

logger = logging.getLogger(__name__)

BASE = "https://api.tushare.pro"
TIMEOUT = 60
_session = None
_lock = threading.Lock()

# 没权限的接口不必反复试 —— 权限是账号属性，这次没有下次也不会有。
# 记下来直接跳过，省得每天回填都白等一轮超时。
_no_perm: set[str] = set()
# 频率超限则短暂退避（和「没权限」是两回事，过一会儿就能用）
_retry_at: dict[str, float] = {}
RATE_BACKOFF = 60


def token() -> str:
    return os.getenv("TUSHARE_TOKEN", "").strip()


def enabled() -> bool:
    return bool(token())


def _get_session():
    global _session
    if _session is None:
        import requests
        s = requests.Session()
        s.trust_env = False               # 别走系统代理
        s.proxies = {"http": "", "https": ""}
        _session = s
    return _session


def call(api: str, params: dict, fields: str = "") -> list[dict]:
    """调一个接口，返回 [dict]。没权限/没配 token 返回空列表。

    抛异常的只有网络错误和频率超限 —— 那些是暂时的，调用方该知道
    「这次没拿到」而不是「这个接口没有数据」。
    """
    tok = token()
    if not tok:
        return []
    if api in _no_perm:
        return []
    with _lock:
        until = _retry_at.get(api, 0)
    if until and time.time() < until:
        raise RuntimeError(f"{api}: 频率超限退避中，还剩 {int(until - time.time())}s")

    r = _get_session().post(BASE, timeout=TIMEOUT, json={
        "api_name": api, "token": tok, "params": params, "fields": fields})
    d = r.json()
    if d.get("code") != 0:
        msg = str(d.get("msg") or "")
        if "没有接口" in msg or "权限" in msg:
            _no_perm.add(api)
            logger.info("Tushare 无 %s 权限，后续跳过：%s", api, msg[:80])
            return []
        if "每分钟" in msg or "频率" in msg or "超过" in msg:
            with _lock:
                _retry_at[api] = time.time() + RATE_BACKOFF
        raise RuntimeError(f"{api}: {msg[:120]}")
    data = d.get("data") or {}
    cols, items = data.get("fields") or [], data.get("items") or []
    return [dict(zip(cols, it)) for it in items]


def status() -> dict:
    """给「行情源健康」用：token 配没配、哪些接口确认没权限。"""
    return {
        "enabled": enabled(),
        "no_permission": sorted(_no_perm),
        "backing_off": {k: max(0, int(v - time.time()))
                        for k, v in _retry_at.items() if v > time.time()},
    }
