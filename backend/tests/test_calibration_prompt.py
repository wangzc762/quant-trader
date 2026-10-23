"""信号复盘写进 prompt 前必须看样本量。

2026-10-23 实测：复盘给出的「买入信号 3 条、命中率 33%」会原样进 prompt，
后面还跟着一句「confidence 必须如实反映这个历史水平」—— 模型于是照着 3 个
样本给所有买入压低置信度。3 条的命中率是噪声，不是统计规律。
"""
import unittest
from unittest import mock

from backend.engine import analyst
from backend.engine import signal_review


def _report(buy_n, buy_hit=0.33, sell_n=40, sell_hit=0.4, buckets=None):
    return {
        "available": True,
        "overall": {
            "buy": {"n": buy_n, "hit_rate": buy_hit, "avg_ret_pct": 0.08, "beat_rate": 0.67},
            "sell": {"n": sell_n, "hit_rate": sell_hit, "avg_ret_pct": -0.09,
                     "beat_rate": 0.48},
            "avg_excess_pct": 1.65,
            "beat_rate": 0.55,
        },
        "by_confidence": buckets if buckets is not None else {
            "高置信 ≥0.75": {"n": 2, "hit_rate": 0.5},
            "中置信 0.65~0.75": {"n": 15, "hit_rate": 0.4},
        },
    }


class CalibrationSampleSizeTest(unittest.TestCase):
    def _prompt(self, report):
        with mock.patch.object(signal_review, "latest", return_value=report):
            return analyst._review_calibration()

    def test_tiny_sample_is_not_used_as_hit_rate(self):
        text = self._prompt(_report(buy_n=3))
        self.assertIn("样本只有 3 条", text)
        self.assertNotIn("买入信号 3 条，5日后命中率", text)
        self.assertNotIn("买入信号 3 条", text)

    def test_large_sample_is_quoted(self):
        text = self._prompt(_report(buy_n=40))
        self.assertIn("买入信号 40 条", text)
        self.assertIn("命中率", text)

    def test_small_bucket_is_dropped(self):
        text = self._prompt(_report(buy_n=40, buckets={
            "高置信 ≥0.75": {"n": 2, "hit_rate": 0.5},
            "中置信 0.65~0.75": {"n": 15, "hit_rate": 0.4},
        }))
        self.assertNotIn("高置信", text)
        self.assertIn("中置信", text)

    def test_nothing_citable_says_so_instead_of_inventing_numbers(self):
        text = self._prompt(_report(buy_n=0, sell_n=0, buckets={}))
        self.assertIn("还不足以校准", text)
        self.assertNotIn("命中率 3", text)

    def test_unavailable_review_adds_nothing(self):
        with mock.patch.object(signal_review, "latest",
                               return_value={"available": False}):
            self.assertEqual(analyst._review_calibration(), "")


if __name__ == "__main__":
    unittest.main()
