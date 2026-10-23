"""复盘要能按模式拆开看（2026-10-23）。

`review()` 读的是整张 signals 表，模拟盘（自选股、2 只）和实盘（ETF 池、15 只）
混在同一个命中率里。两个池子的标的、窗口、仓位口径都不同，混在一起既不能
评价实盘策略，也不能评价模拟盘。至少要让数字能按口径拆开。
"""

import unittest
from unittest.mock import patch

import pandas as pd

from backend.engine import signal_review


def _bars():
    return pd.DataFrame([
        {"date": "2026-10-20", "open": 10.0, "close": 10.0},
        {"date": "2026-10-21", "open": 10.0, "close": 10.3},
        {"date": "2026-10-22", "open": 10.3, "close": 10.6},
        {"date": "2026-10-23", "open": 10.6, "close": 10.5},
    ])


def _signal(mode, action, code, conf=0.7, day="2026-10-21"):
    return {"stock_code": code, "action": action, "confidence": conf,
            "risk_score": 0.2, "reasoning": "probe", "passed_risk": True,
            "mode": mode, "created_at": f"{day} 08:50:00"}


class ByModeTest(unittest.TestCase):
    def _run(self, rows):
        with patch("backend.storage.list_signals", return_value=rows), \
             patch("backend.engine.bar_store.load_bars", return_value=_bars()):
            return signal_review.review(days=1, save=False)

    def test_modes_are_separated(self):
        r = self._run([_signal("sim", "买入", "600519"),
                       _signal("real", "买入", "510880")])
        self.assertTrue(r["available"])
        self.assertEqual(r["by_mode"]["sim"]["n"], 1)
        self.assertEqual(r["by_mode"]["real"]["n"], 1)
        self.assertEqual(r["by_mode"]["sim"]["hit_rate"], 1.0)

    def test_overall_still_aggregates(self):
        r = self._run([_signal("sim", "买入", "600519"),
                       _signal("real", "卖出", "510880")])
        self.assertEqual(r["scored"], 2)
        self.assertEqual(len(r["by_mode"]), 2)

    def test_unknown_mode_is_labelled(self):
        row = _signal("real", "买入", "510880")
        row.pop("mode")
        r = self._run([row])
        self.assertIn("unknown", r["by_mode"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
