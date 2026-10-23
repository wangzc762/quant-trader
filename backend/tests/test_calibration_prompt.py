"""校准 prompt 里的命中率必须带上「是否真的成交」的口径。

背景：signal_review 对没成交的信号也按「信号日开盘价全额成交」算前向收益，
而 analyst 把这些百分比直接写进 prompt 说「你过去给买入信号 N 条，命中率 X%」。
模型于是把从未发生的交易当成自己的战绩 —— 该压的置信度不压、该认的没认。
"""
import unittest
from unittest import mock


def _payload(**over):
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
        "by_confidence": {"0.8-1.0": {"n": 6, "hit_rate": 0.33}},
        "execution": {
            "filled": 0, "rejected": 0, "not_executed": 0, "unknown": 24,
            "unexecuted": 0, "filled_hit_rate": None,
        },
    }
    base.update(over)
    return base


def _prompt(payload):
    from backend.engine import analyst
    with mock.patch("backend.engine.signal_review.latest", return_value=payload):
        return analyst._review_calibration()


class CalibrationBasisTest(unittest.TestCase):

    def test_unfilled_samples_are_flagged(self):
        text = _prompt(_payload())
        self.assertIn("没有成交", text)
        self.assertIn("不等于账面战绩", text)

    def test_all_filled_has_no_caveat(self):
        p = _payload()
        p["execution"] = {"filled": 24, "rejected": 0, "not_executed": 0,
                          "unknown": 0, "unexecuted": 0,
                          "filled_hit_rate": 0.5}
        text = _prompt(p)
        self.assertNotIn("不等于账面战绩", text)
        self.assertIn("只算真实成交的 24 条", text)

    def test_enough_filled_is_cited_first(self):
        p = _payload()
        p["execution"] = {"filled": 12, "rejected": 2, "not_executed": 5,
                          "unknown": 0, "unexecuted": 7,
                          "filled_hit_rate": 0.58}
        text = _prompt(p)
        self.assertIn("只算真实成交的 12 条", text)
        self.assertIn("账面口径", text)

    def test_empty_review_returns_empty(self):
        self.assertEqual(_prompt({"available": False}), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
