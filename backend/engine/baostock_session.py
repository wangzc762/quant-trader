"""BaoStock 会话复用。

BaoStock 的 login() 实测要 30+ 秒（query 只要 0.7 秒）。原先每拉一只标的
都 login/logout 一次，东财限流退到 BaoStock 时，选股 15 只 ETF 光登录就
要 8 分钟。这里把会话复用起来：进程内登录一次，之后直接查。

线程安全：加锁保护登录，查询本身由 baostock 内部串行化。

死连接防护
──────────
baostock 库的 send_msg() 对已断开的连接会 while True: recv(8192) 空读
死循环 —— EOF 时 recv 立即返回 b""，永远凑不齐结束符 <![CDATA[]]>\n，
一个核 100% 空转直到进程被杀（实测烧了 3 天）。这里在模块加载时给
send_msg 打补丁：先 MSG_PEEK 探测，EOF/连接错误直接放弃；活连接再加
60s 超时防无限阻塞。登录/登出/查询/翻页全部走 send_msg，一处补丁全覆盖。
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


def _socket_dead(sock) -> bool:
    """探测 socket 是否已死（EOF/连接错误 → True）。

    MSG_PEEK 只偷看不消费，不会干扰在途响应；超时说明连接开着只是没数据。
    """
    import socket as _socket
    if sock is None:
        return True
    try:
        old = sock.gettimeout()
        sock.settimeout(0.5)
        try:
            return sock.recv(1, _socket.MSG_PEEK) == b""
        except _socket.timeout:
            return False
        except OSError:
            return True
        finally:
            sock.settimeout(old)
    except Exception:
        return False


def _patch_send_msg(sock_util=None):
    """给 baostock 的 send_msg 打补丁：死连接不再空读死循环。

    原实现：while True: recv(8192)，EOF 时返回 b"" 永不凑齐结束符。
    补丁：调用原函数前先探测，连接已死直接返回 None（调用方会按
    「网络接收错误」处理）；活连接上保留 60s socket 超时，堵死
    「连接活着但服务端不响应」的无限阻塞。
    """
    if sock_util is None:
        import baostock.util.socketutil as sock_util
    if getattr(sock_util, "_dead_socket_guard", False):
        return
    _orig = sock_util.send_msg

    def _guarded(msg):
        import socket as _socket
        try:
            sock = getattr(sock_util.context, "default_socket", None)
        except Exception:
            sock = None
        if sock is None:
            return None
        try:
            if _socket_dead(sock):
                return None                     # EOF：服务端已断开
            sock.settimeout(60.0)               # 活连接也给 60s 上限
        except Exception:
            pass
        return _orig(msg)

    sock_util.send_msg = _guarded
    sock_util._dead_socket_guard = True


def _reset_socket():
    """清掉 baostock 的死连接，让下一次 login() 从新连接开始。"""
    try:
        import baostock.common.context as bs_ctx
        sock = getattr(bs_ctx, "default_socket", None)
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        setattr(bs_ctx, "default_socket", None)
    except Exception:
        pass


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
                lg = bs.logout()
                # 登出失败多半是连接已死 —— 清掉死 socket，让 login 重连
                if getattr(lg, "error_code", "0") != "0":
                    _reset_socket()
            except Exception:
                _reset_socket()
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
    _patch_send_msg()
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
