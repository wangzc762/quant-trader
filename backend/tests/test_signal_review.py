"""信号复盘：AI 信号 N 日后的实际表现。

口径：买入命中 = 信号后 N 个交易日上涨；卖出命中 = 下跌；持有不判命中。
基准价取信号日最近一根已收盘 K 线。

跑法：docker exec quant-backend-wsl python -m unittest discover backend/tests -v
"""
import unittest

import pandas as pd

from backend.engine.signal_review import (_forward_from_bars, _forward_gap, _hit,
                                          _bucket, _is_analysis_signal)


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


class ForwardGapTest(unittest.TestCase):
    """复盘 skipped 的原因要拆开：还没走满 N 日 ≠ K 线缺失。

    2026-10-26 生产实测：38 条被跳过的信号里 35 条是最近两三天才发的
    （没走满 5 个交易日），只有 3 条是真的没有 K 线（7 月的信号，标的已退市）。
    混成一句「缺 K 线」会让人以为数据链又断了。
    """

    def test_recent_signal_is_pending(self):
        # 库里最后一根就是信号日：未来 0 根，还需等 5 个交易日
        df = _bars([10, 11, 12])
        self.assertEqual(_forward_gap(df, "2026-08-03", 5), "pending")

    def test_no_bars_is_missing(self):
        self.assertEqual(_forward_gap(None, "2026-08-01", 5), "missing")
        self.assertEqual(_forward_gap(_bars([]), "2026-08-01", 5), "missing")

    def test_signal_before_first_bar_with_short_history_is_pending(self):
        # 信号日早于库里第一根、且库里只有 2 根：仍属于「没走满」
        self.assertEqual(_forward_gap(_bars([10, 11]), "2026-01-01", 5), "pending")

    def test_enough_history_is_not_pending(self):
        self.assertEqual(_forward_gap(_bars(list(range(1, 21))), "2026-08-01", 5), "missing")


class ReviewSkipSplitTest(unittest.TestCase):
    """review 层面把 skipped 拆成 pending / missing。"""

    def test_recent_signal_counts_as_pending(self):
        from unittest import mock

        from backend.engine import bar_store, signal_review
        bars = pd.DataFrame({
            "date": [f"2026-08-{d:02d}" for d in range(1, 21)],
            "close": [10 + i * 0.1 for i in range(20)],
        })
        rows = [{"stock_code": "600000", "action": "买入", "confidence": 0.8,
                 "created_at": "2026-08-20 09:00:00",
                 "reasoning": "[快速分析] 技术评分 0.6"}]
        with mock.patch("backend.storage.list_signals", return_value=rows), \
                mock.patch.object(bar_store, "load_bars", return_value=bars):
            out = signal_review.review(days=5, limit=100, save=False)
        self.assertEqual(out["skipped"], 1)
        self.assertEqual(out["pending"], 1)
        self.assertEqual(out["missing"], 0)

    def test_no_bars_counts_as_missing(self):
        from unittest import mock

        from backend.engine import bar_store, signal_review
        rows = [{"stock_code": "600000", "action": "买入", "confidence": 0.8,
                 "created_at": "2026-08-05 09:00:00",
                 "reasoning": "[快速分析] 技术评分 0.6"}]
        with mock.patch("backend.storage.list_signals", return_value=rows), \
                mock.patch.object(bar_store, "load_bars", return_value=None):
            out = signal_review.review(days=5, limit=100, save=False)
        self.assertEqual(out["skipped"], 1)
        self.assertEqual(out["pending"], 0)
        self.assertEqual(out["missing"], 1)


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


class ReviewFilterTest(unittest.TestCase):

    def test_mechanical_and_broken_excluded(self):
        self.assertFalse(_is_analysis_signal({"reasoning": "止损触发：跌破 ATR 线"}))
        self.assertFalse(_is_analysis_signal({"reasoning": "止盈触发：成本 ¥1.5"}))
        self.assertFalse(_is_analysis_signal({"reasoning": "分析异常: boom"}))

    def test_ai_signal_kept(self):
        self.assertTrue(_is_analysis_signal({"reasoning": "[快速分析] 技术评分 0.6"}))


class ReviewBucketingTest(unittest.TestCase):
    """置信度分档只统计买入/卖出。

    事故背景：持有信号曾经也被塞进分档，于是「低置信」一栏被持有灌满 ——
    命中率恒为 0（持有不判命中）、平均收益只是大盘漂移，看板上像是
    「低置信反而更准」。分档口径必须和 by_action 的「持有」分开。
    """

    def _review(self, rows):
        from unittest import mock

        from backend.engine import bar_store, signal_review
        bars = pd.DataFrame({
            "date": [f"2026-08-{d:02d}" for d in range(1, 21)],
            "close": [10 + i * 0.1 for i in range(20)],
        })
        with mock.patch("backend.storage.list_signals", return_value=rows), \
                mock.patch.object(bar_store, "load_bars", return_value=bars):
            return signal_review.review(days=5, limit=100, save=False)

    @staticmethod
    def _row(code, action, conf):
        return {"stock_code": code, "action": action, "confidence": conf,
                "created_at": "2026-08-05 09:00:00",
                "reasoning": "[快速分析] 技术评分 0.6"}

    def test_holds_do_not_pollute_confidence_buckets(self):
        out = self._review([
            self._row("600000", "买入", 0.80),
            self._row("600001", "卖出", 0.60),
            self._row("600002", "持有", 0.50),
            self._row("600003", "持有", 0.90),
        ])
        buckets = out["by_confidence"]
        self.assertEqual(buckets["高置信 ≥0.75"]["n"], 1)   # 只有那条买入
        self.assertEqual(buckets["低置信 <0.65"]["n"], 1)   # 只有那条卖出
        self.assertEqual(out["by_confidence_scored"], 2)
        self.assertEqual(out["hold_excluded"], 2)
        self.assertIn("持有不判命中", out["by_confidence_basis"])
        # 持有仍留在 by_action 里（平均收益还有意义，只是不算命中率）
        self.assertEqual(out["overall"]["hold"]["n"], 2)

    def test_all_hold_means_no_buckets(self):
        out = self._review([self._row("600002", "持有", 0.50),
                            self._row("600003", "持有", 0.62)])
        self.assertEqual(out["by_confidence"], {})
        self.assertEqual(out["by_confidence_scored"], 0)
        self.assertEqual(out["hold_excluded"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
