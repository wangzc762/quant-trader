"""一致性修复的回归测试：印花税口径 / IC 反指负权重 / 卖出门槛 / 前瞻偏差。"""
import unittest


class StampDutyTest(unittest.TestCase):

    def _rate(self, code):
        from backend.config import stamp_duty_rate_for
        return stamp_duty_rate_for(code)

    def test_etf_exempt(self):
        self.assertEqual(self._rate("512690"), 0.0)
        self.assertEqual(self._rate("159352"), 0.0)

    def test_stock_uses_config_rate(self):
        self.assertAlmostEqual(self._rate("600519"), 0.0005, places=6)

    def test_convertible_exempt(self):
        self.assertEqual(self._rate("113001"), 0.0)


class SuggestWeightTest(unittest.TestCase):
    """反指建议负权重（投票取反）而不是关闭。"""

    def _w(self, ic):
        from backend.engine.factor_ic import _suggest_weight
        return _suggest_weight(ic)

    def test_positive_ic_positive_weight(self):
        self.assertAlmostEqual(self._w(0.05), 1.0, places=2)

    def test_negative_ic_negative_weight(self):
        self.assertAlmostEqual(self._w(-0.05), -1.0, places=2)

    def test_strong_negative_capped(self):
        self.assertEqual(self._w(-0.30), -2.0)

    def test_noise_suggests_zero(self):
        self.assertEqual(self._w(0.01), 0.0)
        self.assertEqual(self._w(-0.01), 0.0)


class SellGateTest(unittest.TestCase):
    """卖出门槛放宽：拦住卖出会把人锁在下跌里。"""

    def _check(self, action, conf):
        from backend.models import Signal, Action
        from backend.engine import risk as risk_mod
        r = risk_mod.RiskEngine()
        # 本组只验证买卖置信度门槛；日亏损依赖已初始化的模拟盘 SQLite，
        # 在全套测试的执行顺序里不应成为这个单元测试的隐式前置条件。
        r._daily_loss_triggered = lambda: False
        r._check_tradable = lambda s: (True, None)
        r._check_sell = lambda s, m: (True, None)
        r._check_market_regime = lambda: (True, None)
        sig = Signal(stock_code="512690", action=action,
                     confidence=conf, risk_score=0.5, reasoning="测试")
        return r.check_signal(sig, "sim")

    def test_sell_between_0_5_and_0_65_passes(self):
        ok, why = self._check("卖出", 0.55)
        self.assertTrue(ok, why)

    def test_sell_below_sell_gate_blocked(self):
        ok, _ = self._check("卖出", 0.45)
        self.assertFalse(ok)

    def test_buy_gate_unchanged(self):
        ok, _ = self._check("买入", 0.60)
        self.assertFalse(ok)


class _FakeFind:
    def __init__(self, rows):
        self.rows = rows

    def sort(self, *a, **k):
        # 对齐 Mongo：日期降序
        self.rows = sorted(self.rows, key=lambda r: r.get("date", ""),
                           reverse=True)
        return self

    def limit(self, n):
        return self.rows[:n]


class _FakeDB:
    """只实现测试用到的 find 语义：kind/code 过滤 + date $lte。"""

    def __init__(self, rows):
        self.rows = rows

    def __getitem__(self, name):
        return self

    def find(self, q, proj=None):
        rows = self.rows
        if q.get("kind"):
            rows = [r for r in rows if r.get("kind") == q["kind"]]
        if q.get("code"):
            rows = [r for r in rows if r.get("code") == q["code"]]
        if isinstance(q.get("date"), dict) and "$lte" in q["date"]:
            rows = [r for r in rows if r["date"] <= q["date"]["$lte"]]
        return _FakeFind(rows)


class LookAheadGuardTest(unittest.TestCase):
    """份额/筹码信号必须尊重 as_of_date —— 回测不能读到未来数据。"""

    def _share_rows(self):
        # 日期相对「今天」构造：实时读取要过新鲜度检查（指标过期就不投票），
        # 固定写 2026-08 的夹具会过期，测的就不是前瞻过滤了
        from datetime import datetime, timedelta
        today = datetime.now().date()
        rows = []
        for i in range(1, 14):
            d = (today - timedelta(days=15 - i)).strftime("%Y-%m-%d")
            rows.append({"kind": "etf_share", "code": "512690",
                         "date": d, "share": float(100 + 0.1 * i)})
        rows.append({"kind": "etf_share", "code": "512690",
                     "date": (today + timedelta(days=1)).strftime("%Y-%m-%d"),
                     "share": 1e9})   # 未来巨量份额
        return rows

    def test_share_signal_respects_as_of_date(self):
        import backend.db as db_mod
        from datetime import datetime, timedelta
        from backend.engine import fund_flow
        today = datetime.now().date()
        cutoff = (today - timedelta(days=7)).strftime("%Y-%m-%d")
        real = db_mod.get_db
        db_mod.get_db = lambda: _FakeDB(self._share_rows())
        try:
            sig_now = fund_flow.etf_share_signal("512690")
            sig_past = fund_flow.etf_share_signal("512690", as_of_date=cutoff)
        finally:
            db_mod.get_db = real
        self.assertIsNotNone(sig_past)
        # 含未来数据的现时信号会被 1e9 巨量份额撑爆到满票；历史口径不该受影响
        self.assertNotEqual(sig_now["vote"], sig_past["vote"])
        self.assertLess(abs(sig_past["vote"]), 0.5,
                        "窗口内份额只涨 0.7%，不该给出极端投票")

    def test_chip_signal_respects_as_of_date(self):
        import backend.db as db_mod
        from backend.engine import chip_signal
        from datetime import datetime, timedelta
        base = datetime(2026, 7, 1)
        rows = [{"kind": "chip", "code": "512690",
                 "date": (base + timedelta(days=i)).strftime("%Y-%m-%d"),
                 "winner_rate": float(i)}
                for i in range(60)]          # 07-01 ~ 08-30，含未来数据
        real_db, real_meta = db_mod.get_db, chip_signal._validated
        db_mod.get_db = lambda: _FakeDB(rows)
        chip_signal._validated = lambda: {"factor": "winner_rate",
                                          "direction": 1, "rank_ic": 0.05,
                                          "checked_at": "2026-08-14 12:00:00"}
        try:
            past = chip_signal.chip_signal("512690", as_of_date="2026-08-10")
        finally:
            db_mod.get_db = real_db
            chip_signal._validated = real_meta
        self.assertIsNotNone(past)
        # 8-10 是过滤窗口内最新值 → 处于自身历史 100% 分位
        self.assertIn("100%", past["reason"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
