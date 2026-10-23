"""信号复盘基准价：盘前信号应从「信号日开盘」起算（2026-10-23）。

旧口径用「信号日收盘」当基准，等于把信号当天那段涨跌整个丢掉：盘前看多、
当天就涨的信号会被记成「没赚到」，反复之后校准出来的命中率天然偏低，
再拿去要求模型「置信度如实反映历史水平」—— 用错的尺子校准模型。
"""

import unittest

import pandas as pd

from backend.engine.signal_review import _forward_from_bars, _hit


def _df():
    return pd.DataFrame([
        {"date": "2026-10-20", "open": 10.0, "close": 10.2},
        {"date": "2026-10-21", "open": 10.2, "close": 10.6},
        {"date": "2026-10-22", "open": 10.6, "close": 10.4},
        {"date": "2026-10-23", "open": 10.4, "close": 10.9},
    ])


class ForwardBaseTest(unittest.TestCase):
    def test_uses_signal_day_open(self):
        base, fwd, ret = _forward_from_bars(_df(), "2026-10-21", 1)
        self.assertEqual(base, 10.2)          # 10-21 开盘
        self.assertEqual(fwd, 10.4)           # 10-22 收盘
        self.assertAlmostEqual(ret, 1.96, places=2)

    def test_falls_back_to_close_when_date_missing(self):
        base, fwd, _ = _forward_from_bars(_df(), "2026-10-21.5", 1)
        self.assertEqual(base, 10.6)          # 没有 10-21.5 这根，退回最近收盘

    def test_open_zero_falls_back_to_close(self):
        df = _df()
        df.loc[df["date"] == "2026-10-21", "open"] = 0.0
        base, _, _ = _forward_from_bars(df, "2026-10-21", 1)
        self.assertEqual(base, 10.6)          # 开盘价坏掉 → 用当日收盘

    def test_not_enough_forward_bars(self):
        self.assertIsNone(_forward_from_bars(_df(), "2026-10-22", 5))

    def test_hit_rule(self):
        self.assertTrue(_hit("买入", 1.0))
        self.assertFalse(_hit("买入", -1.0))
        self.assertTrue(_hit("卖出", -1.0))
        self.assertIsNone(_hit("持有", 5.0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
