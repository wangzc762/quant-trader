"""回测选股不应把基准指数当可交易标的。"""

import unittest
from unittest import mock

from backend.engine import backtest as bt
from backend.engine import qbot_strategies as qs


class UniverseTradableTest(unittest.TestCase):
    def _engine(self):
        cfg = {
            "start_date": "2026-01-01", "end_date": "2026-03-31",
            "initial_cash": 100_000, "top_n": 3, "max_stocks": 5,
            "universe": ["IDX000300", "600519", "000858"],
        }
        return bt.BacktestEngine(cfg)

    def test_index_is_not_scored_or_bought(self):
        eng = self._engine()
        seen = []

        def fake_eval(code, instrument_type=None, *, as_of_date=None):
            seen.append(code)
            return {"score": 0.9, "signals": []}

        with mock.patch.object(qs, "evaluate_symbol", side_effect=fake_eval), \
                mock.patch.object(qs, "get_close_price", return_value=10.0), \
                mock.patch.object(qs, "get_open_price", return_value=10.0):
            eng._simulate_day("2026-01-05")

        self.assertNotIn("IDX000300", seen)
        codes = [o["code"] for o in eng.pending_buys]
        self.assertEqual(sorted(codes), ["000858", "600519"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
