"""BaoStock 会话复用。

BaoStock 的 login() 实测要 30+ 秒（query 只要 0.7 秒）。原先每拉一只标的
都 login/logout 一次，东财限流退到 BaoStock 时，选股 15 只 ETF 光登录就
要 8 分钟。这里把会话复用起来：进程内登录一次，之后直接查。

线程安全：加锁保护登录，查询本身由 baostock 内部串行化。
"""
from __future__ import annotations

import logging
import threading
import time

logger = logging.getLogger(__name__)

_lock = threading.RLock()
_logged_in = False
_login_at = 0.0
_SESSION_TTL = 3600          # 会话保活 1 小时，超时重登


def ensure_login() -> bool:
    """确保已登录（会话复用）。返回是否可用。"""
    global _logged_in, _login_at
    with _lock:
        if _logged_in and (time.time() - _login_at) < _SESSION_TTL:
            return True
        return _do_login()


def _do_login() -> bool:
    global _logged_in, _login_at
    import baostock as bs
    try:
        if _logged_in:                      # 过期会话先登出，避免服务端悬挂
            try:
                bs.logout()
            except Exception:
                pass
            _logged_in = False
        t0 = time.time()
        lg = bs.login()
        if lg.error_code != "0":
            logger.warning("BaoStock 登录失败: %s %s", lg.error_code, lg.error_msg)
            return False
        _logged_in = True
        _login_at = time.time()
        logger.info("BaoStock 会话已建立（耗时 %.1fs，后续复用）", time.time() - t0)
        return True
    except Exception as e:
        logger.warning("BaoStock 登录异常: %s", e)
        _logged_in = False
        return False


def invalidate():
    """标记会话失效，下次调用重新登录（查询报错时用）。"""
    global _logged_in
    with _lock:
        _logged_in = False


def start_keepalive(interval: int = 1800):
    """后台预热并保活会话。

    BaoStock 登录实测 30~150 秒且波动大，放在请求路径上会让首次选股/分析
    白等。启动时后台登录、之后定期续期，把这段延迟完全移出用户等待。
    """
    def _loop():
        while True:
            try:
                ensure_login()
            except Exception as e:
                logger.debug("BaoStock 保活异常: %s", e)
            time.sleep(interval)

    t = threading.Thread(target=_loop, name="baostock-keepalive", daemon=True)
    t.start()
    logger.info("BaoStock 会话预热已启动（后台登录，不阻塞请求）")


def query_k_data(code: str, start_date: str, end_date: str,
                 fields: str = "date,open,high,low,close,volume,amount",
                 frequency: str = "d", adjustflag: str = "2"):
    """查日线，返回 (rows, field_names)；失败返回 ([], [])。会话失效自动重登一次。"""
    import baostock as bs
    for attempt in (1, 2):
        if not ensure_login():
            return [], []
        try:
            rs = bs.query_history_k_data_plus(
                code, fields, start_date=start_date, end_date=end_date,
                frequency=frequency, adjustflag=adjustflag)
            if rs.error_code != "0":
                # 会话可能已被服务端断开，失效后重试一次
                logger.info("BaoStock 查询返回 %s（%s），重建会话重试", rs.error_code, rs.error_msg)
                invalidate()
                continue
            rows = []
            while rs.error_code == "0" and rs.next():
                rows.append(rs.get_row_data())
            return rows, rs.fields
        except Exception as e:
            logger.info("BaoStock 查询异常 %s（第%d次）: %s", code, attempt, e)
            invalidate()
    return [], []
