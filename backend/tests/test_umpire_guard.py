"""ML 裁判（Umpire）的训练门槛与阈值。

2026-10-27 生产实测：回测样本 95 笔里只有 12 笔盈利（12.6%）。这种数据
训出来的 LightGBM 输出概率全被先验压在 0.13 附近，任何 0.4 的阈值都会
把买入全部否决 —— 那不是「二次审查」，是永久停牌。所以：
1. 盈利样本不够时拒绝训练，并说明「证据不足」，不产出假裁判；
2. 阈值不得低于无条件胜率 —— 低于「什么都不看就买」的水平才该否决。
"""
import unittest

import numpy as np


class _FakeModel:
    def __init__(self, proba):
        self._proba = proba

    def predict_proba(self, X):
        return np.array([[1 - self._proba, self._proba]])


class TrainGuardTest(unittest.TestCase):

    def setUp(self):
        from backend.engine import umpire
        self.mod = umpire
        self.u = umpire.UmpireFilter()
        self.u._bundle = None
        self._saved = self.u._build_dataset

    def tearDown(self):
        self.u._build_dataset = self._saved

    def test_refuses_when_positives_too_few(self):
        """95 笔 / 12 笔盈利：拒绝训练，并把「证据不足」说明白。"""
        y = [0] * 83 + [1] * 12
        self.u._build_dataset = lambda: ([[0.0] * 8 for _ in y], y)
        with self.assertRaises(ValueError) as ctx:
            self.u.train(min_samples=30, min_positives=20)
        msg = str(ctx.exception)
        self.assertIn("盈利样本不足", msg)
        self.assertIn("12", msg)

    def test_total_samples_still_checked_first(self):
        self.u._build_dataset = lambda: ([[0.0] * 8], [1])
        with self.assertRaises(ValueError) as ctx:
            self.u.train(min_samples=30)
        self.assertIn("训练样本不足", str(ctx.exception))


class PredictThresholdTest(unittest.TestCase):
    """阈值 = max(配置阈值, 无条件胜率)。"""

    def _umpire(self, proba, base_rate, threshold=0.4):
        from backend.engine import umpire
        u = umpire.UmpireFilter()
        u._bundle = {
            "model": _FakeModel(proba),
            "feature_names": [f"f{i}" for i in range(8)],
            "base_rate": base_rate,
            "veto_threshold": threshold,
        }
        return u

    def test_veto_when_below_base_rate(self):
        """概率 30% < 无条件胜率 40%：这条买入还不如瞎买，否决。"""
        r = self._umpire(0.30, 0.40).predict({})
        self.assertEqual(r["verdict"], "veto")
        self.assertIn("低于阈值", r["reason"])

    def test_pass_when_above_base_rate(self):
        r = self._umpire(0.55, 0.40).predict({})
        self.assertEqual(r["verdict"], "pass")

    def test_configured_threshold_wins_when_higher(self):
        """配置阈值比胜率高时，用配置阈值（更严）。"""
        r = self._umpire(0.45, 0.20, threshold=0.5).predict({})
        self.assertEqual(r["verdict"], "veto")

    def test_old_bundle_without_base_rate_still_works(self):
        from backend.engine import umpire
        u = umpire.UmpireFilter()
        u._bundle = {"model": _FakeModel(0.45),
                     "feature_names": [f"f{i}" for i in range(8)],
                     "veto_threshold": 0.4}
        self.assertEqual(u.predict({})["verdict"], "pass")


class StatusTest(unittest.TestCase):

    def test_untrained_status_explains_evidence_gap(self):
        from backend.engine import umpire
        u = umpire.UmpireFilter()
        u._bundle = None
        saved = u._build_dataset
        try:
            u._build_dataset = lambda: ([[0.0] * 8] * 95, [0] * 83 + [1] * 12)
            st = u.status()
        finally:
            u._build_dataset = saved
        self.assertFalse(st["trained"])
        self.assertEqual(st["available_samples"], 95)
        self.assertEqual(st["available_positives"], 12)
        self.assertEqual(st["min_positives"], 20)
        self.assertTrue(st["reason"])


if __name__ == "__main__":
    unittest.main()
