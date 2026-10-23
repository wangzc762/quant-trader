"""信号复盘写进 prompt 前的两道闸：样本量 + 成交口径。

2026-10-23 实测两件事：
1. 「买入信号 3 条、命中率 33%」会原样进 prompt，后面还跟着「confidence 必须
   如实反映这个历史水平」—— 模型于是照着 3 个样本给所有买入压低置信度。
   3 条的命中率是噪声，不是统计规律。
2. 那些百分比是把没成交的信号也按「信号日开盘价全额成交」算出来的（实盘
   根本不下单），模型会把从未发生的交易当成自己的战绩。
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


def _payload(**over):
    """带 execution 分块的复盘结果：24 条无台账、0 条真实成交。"""
    base = {
        "available": True,
        "overall": {
            "hit_rate": 0.4,
            "avg_ret_pct": 0.8,
            "beat_rate": 0.45,
            "avg_excess_pct": -0.2,
            "buy": {"n": 12, "hit_rate": 0.42, "avg_ret_pct": 1.1},
            "sell": {"n": 12, "hit_rate": 0.38, "avg_ret_pct": -0.5},
            "hold": {"n": 6, "hit_rate": None, "avg_ret_pct": 0.2},
        },
        "by_confidence": {"高置信 ≥0.75": {"n": 6, "hit_rate": 0.33}},
        "execution": {
            "filled": 0, "rejected": 0, "not_executed": 0, "unknown": 24,
            "unexecuted": 0, "filled_hit_rate": None,
        },
    }
    base.update(over)
    return base


class CalibrationBasisTest(unittest.TestCase):
    """命中率的口径：没成交的样本不能当成战绩。"""

    def _prompt(self, payload):
        with mock.patch.object(signal_review, "latest", return_value=payload):
            return analyst._review_calibration()

    def test_unfilled_samples_are_flagged(self):
        text = self._prompt(_payload())
        self.assertIn("没有成交", text)
        self.assertIn("不等于账面战绩", text)

    def test_all_filled_has_no_caveat(self):
        p = _payload()
        p["execution"] = {"filled": 24, "rejected": 0, "not_executed": 0,
                          "unknown": 0, "unexecuted": 0,
                          "filled_hit_rate": 0.5}
        text = self._prompt(p)
        self.assertNotIn("不等于账面战绩", text)
        self.assertIn("只算真实成交的 24 条", text)

    def test_enough_filled_is_cited_first(self):
        p = _payload()
        p["execution"] = {"filled": 12, "rejected": 2, "not_executed": 5,
                          "unknown": 0, "unexecuted": 7,
                          "filled_hit_rate": 0.58}
        text = self._prompt(p)
        self.assertIn("只算真实成交的 12 条", text)
        self.assertIn("账面口径", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
