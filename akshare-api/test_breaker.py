"""熔断器逻辑测试。

跑法：docker exec quant-akshare-api python -m unittest test_breaker -v

被行情源限流后继续硬重试只会把封禁拖更久，这里的每条断言都对应一个
「别再打上游」的具体要求。
"""
import time
import unittest

import main as m


class BreakerTest(unittest.TestCase):

    def setUp(self):
        # 用极短的冷却时间，测试才跑得快
        self._orig = (m.FAIL_THRESHOLD, m.COOLDOWN_BASE, m.COOLDOWN_MAX)
        m.FAIL_THRESHOLD, m.COOLDOWN_BASE, m.COOLDOWN_MAX = 3, 0.15, 0.6
        self.b = m.Breaker("test")

    def tearDown(self):
        m.FAIL_THRESHOLD, m.COOLDOWN_BASE, m.COOLDOWN_MAX = self._orig

    def _fail(self, n=1):
        for _ in range(n):
            self.assertTrue(self.b.allow(), "未熔断时应该放行")
            self.b.on_failure("ConnectionError: boom")

    def test_closed_until_threshold(self):
        """没到阈值前不该熔断 —— 偶发失败不应该停掉整个接口。"""
        self._fail(2)
        s = self.b.snapshot()
        self.assertEqual(s["state"], "closed")
        self.assertEqual(s["consecutive_fails"], 2)
        self.assertTrue(self.b.allow())

    def test_opens_at_threshold_and_blocks(self):
        """到阈值后熔断，并且真的挡住后续调用（不再打上游）。"""
        self._fail(3)
        s = self.b.snapshot()
        self.assertEqual(s["state"], "open")
        self.assertGreater(s["retry_in"], 0)
        for _ in range(5):
            self.assertFalse(self.b.allow(), "熔断中必须挡住")
        self.assertEqual(self.b.snapshot()["blocked_calls"], 5)

    def test_exponential_backoff_and_cap(self):
        """冷却时间指数增长并有上限 —— 上游一直不行就别高频试。"""
        self._fail(3)
        first = self.b.open_until - time.time()
        self.assertAlmostEqual(first, m.COOLDOWN_BASE, delta=0.05)

        time.sleep(m.COOLDOWN_BASE + 0.02)
        self.assertTrue(self.b.allow(), "冷却结束应放探针")
        self.b.on_failure("again")
        second = self.b.open_until - time.time()
        self.assertGreater(second, first * 1.8, "第二次冷却应约为两倍")

        for _ in range(8):        # 一直失败，冷却应停在上限
            self.b.open_until = 0
            self.b.probing = False
            self.b.allow()
            self.b.on_failure("again")
        self.assertLessEqual(self.b.open_until - time.time(), m.COOLDOWN_MAX + 0.05)

    def test_half_open_after_cooldown(self):
        """冷却到期但还没试探成功时是 half_open，不能显示成「正常」。

        这时退避惩罚还在（fails 未清零），下次失败会以更长冷却重新熔断。
        """
        self._fail(3)
        time.sleep(m.COOLDOWN_BASE + 0.02)
        s = self.b.snapshot()
        self.assertEqual(s["state"], "half_open")
        self.assertEqual(s["consecutive_fails"], 3, "退避惩罚不该因冷却到期而清零")

    def test_probe_success_recovers(self):
        self._fail(3)
        time.sleep(m.COOLDOWN_BASE + 0.02)
        self.assertTrue(self.b.allow())
        self.assertEqual(self.b.snapshot()["state"], "probing")
        self.b.on_success()
        s = self.b.snapshot()
        self.assertEqual(s["state"], "closed")
        self.assertEqual(s["consecutive_fails"], 0)
        self.assertEqual(s["retry_in"], 0)

    def test_success_resets_consecutive_but_keeps_total(self):
        """连续失败清零，累计失败保留（用来判断这个接口是不是长期不稳）。"""
        self._fail(2)
        self.b.on_success()
        s = self.b.snapshot()
        self.assertEqual(s["consecutive_fails"], 0)
        self.assertEqual(s["total_fails"], 2)


class FetchTest(unittest.TestCase):
    """_fetch：熔断时必须抛 UpstreamBlocked，而不是去调用上游。"""

    def setUp(self):
        self._orig = (m.FAIL_THRESHOLD, m.COOLDOWN_BASE, m.MIN_INTERVAL)
        m.FAIL_THRESHOLD, m.COOLDOWN_BASE, m.MIN_INTERVAL = 2, 5, 0
        m._breakers.pop("unit_test", None)

    def tearDown(self):
        m.FAIL_THRESHOLD, m.COOLDOWN_BASE, m.MIN_INTERVAL = self._orig
        m._breakers.pop("unit_test", None)

    def test_blocked_does_not_call_upstream(self):
        calls = []

        def boom():
            calls.append(1)
            raise ConnectionError("RemoteDisconnected")

        for _ in range(2):
            with self.assertRaises(ConnectionError):
                m._fetch("unit_test", boom)
        self.assertEqual(len(calls), 2)

        # 已熔断：后续调用不该再碰上游
        for _ in range(4):
            with self.assertRaises(m.UpstreamBlocked):
                m._fetch("unit_test", boom)
        self.assertEqual(len(calls), 2, "熔断后不该再调用上游")

    def test_success_path(self):
        got = m._fetch("unit_test", lambda: "df")
        self.assertEqual(got, "df")
        self.assertEqual(m._breaker("unit_test").snapshot()["state"], "closed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
