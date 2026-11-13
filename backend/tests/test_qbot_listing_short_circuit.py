"""上市日短路：as_of 早于该标的第一根日线时不该读库、更不该联网。

回测里约 20% 的 (代码, 日期) 落在标的上市之前。修复前每次都要 `load_bars`
再走联网回补（一段 6 个月白烧 ~500 秒），结论却注定是 evaluable=False。
"""
from __future__ import annotations

import unittest
from unittest import mock

from backend.engine import bar_store
from backend.engine import qbot_strategies as qs


class ListingShortCircuitTest(unittest.TestCase):
    def setUp(self) -> None:
        qs._first_bar_dates.clear()
        qs._bars_cache.clear()

    def tearDown(self) -> None:
        qs._first_bar_dates.clear()
        qs._bars_cache.clear()

    def test_before_listing_returns_none_without_reading_bars(self) -> None:
        with mock.patch.object(qs, "_first_bar_date", return_value="2024-03-01"), \
                mock.patch.object(bar_store, "load_bars") as load_bars, \
                mock.patch.object(qs, "_fetch_daily_bars_extended") as extended:
            frame = qs._fetch_daily_bars("600519", "stock", as_of_date="2023-06-01")
        self.assertIsNone(frame)
        load_bars.assert_not_called()
        extended.assert_not_called()

    def test_after_listing_still_reads_bars(self) -> None:
        with mock.patch.object(qs, "_first_bar_date", return_value="2024-03-01"), \
                mock.patch.object(bar_store, "load_bars", return_value=None) as load_bars, \
                mock.patch.object(qs, "_fetch_daily_bars_extended", return_value=None):
            qs._fetch_daily_bars("600519", "stock", as_of_date="2025-06-18")
        self.assertTrue(load_bars.called)
        self.assertEqual(load_bars.call_args.args[0], "600519")

    def test_first_date_is_memoised_per_process(self) -> None:
        with mock.patch.object(bar_store, "first_date", return_value="2019-01-02") as first:
            self.assertEqual(qs._first_bar_date("000001"), "2019-01-02")
            self.assertEqual(qs._first_bar_date("000001"), "2019-01-02")
        self.assertEqual(first.call_count, 1)

    def test_unknown_first_date_does_not_short_circuit(self) -> None:
        with mock.patch.object(qs, "_first_bar_date", return_value=None), \
                mock.patch.object(bar_store, "load_bars", return_value=None) as load_bars, \
                mock.patch.object(qs, "_fetch_daily_bars_extended", return_value=None):
            qs._fetch_daily_bars("600519", "stock", as_of_date="2001-01-02")
        self.assertTrue(load_bars.called)


if __name__ == "__main__":
    unittest.main()
