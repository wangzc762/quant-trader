"""筹码因子的 IC 度量。

这里测的是「判据本身靠不靠谱」，不是某个具体的 IC 数值 —— 数值会随
数据变，判据不该变。

跑法：docker exec quant-backend python -m unittest discover backend/tests -v
"""
import unittest

from backend.engine import chip_ic


class FactorMathTest(unittest.TestCase):

    ROW = {"winner_rate": 45.6, "cost_5pct": 100.0, "cost_15pct": 110.0,
           "cost_50pct": 120.0, "cost_85pct": 130.0, "cost_95pct": 140.0,
           "weight_avg": 121.0}

    def test_all_four(self):
        f = chip_ic._factors(self.ROW, close=130.0)
        self.assertAlmostEqual(f["winner_rate"], 45.6)
        # (130-100)/(140-100) = 0.75
        self.assertAlmostEqual(f["price_pos"], 0.75, places=4)
        # (130-121)/121
        self.assertAlmostEqual(f["premium"], 9 / 121, places=6)
        # (130-110)/120
        self.assertAlmostEqual(f["concentration"], 20 / 120, places=6)

    def test_missing_fields_skipped(self):
        f = chip_ic._factors({"winner_rate": 10.0}, close=100.0)
        self.assertEqual(list(f), ["winner_rate"], "缺字段的因子该不出现，不是给 0")

    def test_degenerate_range(self):
        """cost_95 == cost_5 会除零。"""
        row = dict(self.ROW, cost_5pct=120.0, cost_95pct=120.0)
        self.assertNotIn("price_pos", chip_ic._factors(row, close=120.0))

    def test_zero_close(self):
        self.assertNotIn("premium", chip_ic._factors(self.ROW, close=0.0))


class VerdictTest(unittest.TestCase):
    """判据必须要求 IC 与 RankIC 同号且 RankIC 达标。

    只看 |IC| 会被少数极端值骗到 —— 实测 winner_rate 的 IC 有 +0.0466，
    RankIC 只有 0.0042，差一个数量级。RankIC 是秩相关，对离群值不敏感。
    """

    def test_outlier_driven_is_flagged(self):
        v = chip_ic._verdict({"winner_rate": {"IC": 0.0466, "RankIC": 0.0042}})
        self.assertIn("离群值", v)
        self.assertNotIn("像真信号", v)

    def test_consistent_signal_accepted(self):
        v = chip_ic._verdict({"premium": {"IC": -0.2285, "RankIC": -0.1507}})
        self.assertIn("像真信号", v)
        self.assertIn("负向", v)

    def test_sign_disagreement_rejected(self):
        """IC 与 RankIC 反号 —— 这种情况下两个都不能信。"""
        v = chip_ic._verdict({"x": {"IC": 0.05, "RankIC": -0.06}})
        self.assertNotIn("像真信号", v)

    def test_all_weak(self):
        v = chip_ic._verdict({"a": {"IC": 0.005, "RankIC": 0.004}})
        self.assertIn("不值得", v)


class GuardTest(unittest.TestCase):
    """样本不够时必须拒绝出数，而不是报一个噪音。"""

    def test_thresholds_are_strict_enough(self):
        self.assertGreaterEqual(chip_ic.MIN_PER_DAY, 8,
                                "单日横截面太小的话 IC 就是噪音")
        self.assertGreaterEqual(chip_ic.MIN_DAYS, 15,
                                "天数太少 ICIR 没有意义")


if __name__ == "__main__":
    unittest.main(verbosity=2)
