"""K 线预取：并发、去重、读库失败不挡联网。"""

import time
import unittest
from unittest import mock

import pandas as pd

from backend.engine import qbot_strategies as qs


def _bars(start: str, end: str) -> pd.DataFrame:
    return pd.DataFrame({"date": [start, end], "close": [1.0, 1.1]})


class PrefetchBarsTest(unittest.TestCase):
    def setUp(self):
        qs._bars_cache.clear()

    def test_uncached_codes_fetched_concurrently(self):
        calls = []

        def fake_fetch(symbol, start_date, end_date, instrument_type=None):
            calls.append(symbol)
            time.sleep(0.1)

        with mock.patch.object(qs.bar_store, "load_bars", return_value=None), \
                mock.patch.object(qs, "_fetch_daily_bars_extended", side_effect=fake_fetch):
            t0 = time.time()
            qs.prefetch_bars(["600519", "000001", "510300", "159919"],
                             "2026-01-01", "2026-10-30")
            elapsed = time.time() - t0
        self.assertEqual(sorted(calls), ["000001", "159919", "510300", "600519"])
        # 串行至少 0.4s；4 路并发应在 0.25s 内跑完
        self.assertLess(elapsed, 0.25)

    def test_duplicate_codes_fetched_once(self):
        calls = []
        with mock.patch.object(qs.bar_store, "load_bars", return_value=None), \
                mock.patch.object(qs, "_fetch_daily_bars_extended",
                                  side_effect=lambda *a, **k: calls.append(a[0])):
            qs.prefetch_bars(["510300", "510300.SH", "510300"], "2026-01-01", "2026-10-30")
        self.assertEqual(calls, ["510300"])

    def test_cached_covering_range_not_refetched(self):
        qs._bars_cache["600519"] = (_bars("2025-12-01", "2026-11-05"), time.time())
        with mock.patch.object(qs.bar_store, "load_bars", return_value=None), \
                mock.patch.object(qs, "_fetch_daily_bars_extended") as fetch:
            qs.prefetch_bars(["600519"], "2026-01-01", "2026-10-30")
        fetch.assert_not_called()
        self.assertIn("600519", qs._bars_cache)

    def test_db_failure_still_fetches(self):
        with mock.patch.object(qs.bar_store, "load_bars", side_effect=RuntimeError("db down")), \
                mock.patch.object(qs, "_fetch_daily_bars_extended") as fetch:
            qs.prefetch_bars(["600519"], "2026-01-01", "2026-10-30")
        fetch.assert_called_once()

    def test_network_failure_does_not_raise(self):
        with mock.patch.object(qs.bar_store, "load_bars", return_value=None), \
                mock.patch.object(qs, "_fetch_daily_bars_extended",
                                  side_effect=RuntimeError("network down")):
            qs.prefetch_bars(["600519", "000001"], "2026-01-01", "2026-10-30")


if __name__ == "__main__":
    unittest.main(verbosity=2)
