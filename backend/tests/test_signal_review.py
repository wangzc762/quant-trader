"""信号复盘：AI 信号 N 日后的实际表现。

口径：买入命中 = 信号后 N 个交易日上涨；卖出命中 = 下跌；持有不判命中。
基准价取信号日最近一根已收盘 K 线。

跑法：docker exec quant-backend-wsl python -m unittest discover backend/tests -v
"""
import unittest

import pandas as pd

from backend.engine.signal_review import (_forward_from_bars, _hit, _bucket,
                                          _is_analysis_signal)


def _bars(closes):
    dates = [f"2026-08-{i:02d}" for i in range(1, len(closes) + 1)]
    return pd.DataFrame({"date": dates, "close": closes})


class ForwardReturnTest(unittest.TestCase):

    def test_basic_forward(self):
        got = _forward_from_bars(_bars([10, 10, 10, 10, 11]), "2026-08-01", 4)
        self.assertIsNotNone(got)
        base, fwd, ret = got
        self.assertEqual(base, 10)
        self.assertEqual(fwd, 11)
        self.assertAlmostEqual(ret, 10.0, places=4)

    def test_insufficient_history_returns_none(self):
        self.assertIsNone(_forward_from_bars(_bars([10, 10]), "2026-08-01", 5))

    def test_signal_before_first_bar_uses_earliest(self):
        """信号日早于库里第一根 K 线时，用第一根做基准而不是放弃。"""
        got = _forward_from_bars(_bars([10, 12]), "2026-01-01", 1)
        self.assertIsNotNone(got)
        self.assertAlmostEqual(got[2], 20.0, places=4)

    def test_signal_mid_range_uses_last_closed(self):
        """信号日取最近一根已收盘 K 线做基准，往前推 N 根。"""
        got = _forward_from_bars(_bars([10, 11, 12, 13, 14, 15, 16, 17, 18, 19]),
                                 "2026-08-05", 2)
        self.assertIsNotNone(got)
        self.assertEqual(got[0], 14)          # 08-05 收盘
        self.assertEqual(got[1], 16)          # 两根之后
        self.assertAlmostEqual(got[2], 14.29, places=2)   # round(16/14*100-100, 2)

    def test_signal_after_last_bar_is_skipped(self):
        """信号还没有足够的未来 K 线时跳过（等 N 个交易日后再复盘）。"""
        self.assertIsNone(_forward_from_bars(_bars([10, 11]), "2026-09-01", 5))

    def test_empty_bars(self):
        self.assertIsNone(_forward_from_bars(None, "2026-08-01", 5))
        self.assertIsNone(_forward_from_bars(_bars([]), "2026-08-01", 5))


class HitTest(unittest.TestCase):

    def test_buy_hit_on_gain(self):
        self.assertTrue(_hit("买入", 1.0))

    def test_sell_hit_on_drop(self):
        self.assertTrue(_hit("卖出", -1.0))
        self.assertFalse(_hit("卖出", 1.0))

    def test_hold_never_judged(self):
        self.assertIsNone(_hit("持有", 5.0))

    def test_zero_return_is_miss(self):
        self.assertFalse(_hit("买入", 0.0))


class BucketTest(unittest.TestCase):

    def test_buckets(self):
        self.assertIn("高置信", _bucket(0.9))
        self.assertIn("中置信", _bucket(0.7))
        self.assertIn("低置信", _bucket(0.5))


class FilterTest(unittest.TestCase):

    def test_mechanical_and_broken_excluded(self):
        self.assertFalse(_is_analysis_signal({"reasoning": "止损触发：跌破 ATR 线"}))
        self.assertFalse(_is_analysis_signal({"reasoning": "止盈触发：成本 ¥1.5"}))
        self.assertFalse(_is_analysis_signal({"reasoning": "分析异常: boom"}))

    def test_ai_signal_kept(self):
        self.assertTrue(_is_analysis_signal({"reasoning": "[快速分析] 技术评分 0.6"}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
