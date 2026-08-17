"""BaoStock 死连接防护：EOF 必须被探测出来，绝不进库里的空读死循环。

baostock 的 send_msg() 对已断开连接会 while True: recv(8192) 空读 ——
EOF 时 recv 返回 b""，永远凑不齐结束符，一个核 100% 空转（实测烧了
3 天）。补丁必须在调用原函数前用 MSG_PEEK 探测出死连接。

跑法：docker exec quant-backend-wsl python -m unittest discover backend/tests -v
"""
import socket
import types
import unittest
from types import SimpleNamespace

from backend.engine import baostock_session as bs_sess


class SocketDeadTest(unittest.TestCase):

    def test_eof_peer_closed(self):
        a, b = socket.socketpair()
        b.close()
        try:
            self.assertTrue(bs_sess._socket_dead(a),
                            "对端关闭后 recv 返回空，必须判死")
        finally:
            a.close()

    def test_alive_no_data(self):
        a, b = socket.socketpair()
        try:
            self.assertFalse(bs_sess._socket_dead(a), "活连接没数据不算死")
        finally:
            a.close()
            b.close()

    def test_none_is_dead(self):
        self.assertTrue(bs_sess._socket_dead(None))


class PatchTest(unittest.TestCase):
    """补丁行为：死连接直接放弃（不碰原函数），活连接照常转发。"""

    def _make_sock_util(self):
        m = types.ModuleType("fake_sock_util")
        m.context = SimpleNamespace(default_socket=None)
        m.send_msg = None
        m._dead_socket_guard = False
        return m

    def test_dead_socket_skips_orig(self):
        m = self._make_sock_util()
        calls = []
        m.send_msg = lambda msg: calls.append(msg) or "OK"
        a, b = socket.socketpair()
        b.close()
        m.context.default_socket = a
        try:
            bs_sess._patch_send_msg(m)
            out = m.send_msg("hello")
            self.assertIsNone(out, "死连接不该进原 send_msg（会空读死循环）")
            self.assertEqual(calls, [])
        finally:
            a.close()

    def test_alive_socket_calls_orig(self):
        m = self._make_sock_util()
        m.send_msg = lambda msg: "OK:" + msg
        a, b = socket.socketpair()
        m.context.default_socket = a
        try:
            bs_sess._patch_send_msg(m)
            self.assertEqual(m.send_msg("hello"), "OK:hello")
        finally:
            a.close()
            b.close()

    def test_patch_idempotent(self):
        m = self._make_sock_util()
        bs_sess._patch_send_msg(m)
        orig = m.send_msg
        bs_sess._patch_send_msg(m)
        self.assertIs(m.send_msg, orig)


if __name__ == "__main__":
    unittest.main(verbosity=2)
