"""离线取数开关：回测必须钉在快照上，不许联网回补。

`QUANT_BARS_OFFLINE=1` 时 `_fetch_daily_bars` 在库里凑不够就返回 None，
视为「当时没有数据」；否则它会走 AkShare/BaoStock 回补，让同一段昨天跑和
今天跑出不同结果，缺数据的格子还要几秒一次。
"""
from __future__ import annotations

import os
import unittest
from unittest import mock

import pandas as pd

from backend.engine import bar_store
from backend.engine import qbot_strategies as qs


class BarsOfflineFlagTest(unittest.TestCase):
    def test_flag_parsing(self) -> None:
        for value, expected in (("1", True), ("true", True), ("YES", True),
                                ("on", True), ("", False), ("0", False),
                                ("false", False), ("off", False)):
            with mock.patch.dict(os.environ, {"QUANT_BARS_OFFLINE": value}):
                self.assertIs(qs.bars_offline(), bool(expected), value)

    def test_missing_env_means_online(self) -> None:
        env = dict(os.environ)
        env.pop("QUANT_BARS_OFFLINE", None)
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertFalse(qs.bars_offline())


class OfflineFetchTest(unittest.TestCase):
    def setUp(self) -> None:
        qs._bars_cache.clear()
        qs._first_bar_dates.clear()
        qs._offline_misses[0] = 0

    def tearDown(self) -> None:
        qs._bars_cache.clear()
        qs._first_bar_dates.clear()
        qs._offline_misses[0] = 0

    def test_offline_returns_none_instead_of_fetching(self) -> None:
        with mock.patch.dict(os.environ, {"QUANT_BARS_OFFLINE": "1"}), \
                mock.patch.object(qs, "_first_bar_date", return_value="2001-01-02"), \
                mock.patch.object(bar_store, "load_bars", return_value=None), \
                mock.patch.object(qs, "_fetch_daily_bars_extended") as extended, \
                mock.patch.object(qs, "_etf_hist_preferred") as etf:
            frame = qs._fetch_daily_bars("600519", "stock", as_of_date="2025-06-18")
        self.assertIsNone(frame)
        extended.assert_not_called()
        etf.assert_not_called()
        self.assertEqual(qs.offline_misses(), 1)

    def test_online_reads_bars_from_store(self) -> None:
        """在线模式下走库：证明没有被离线短路拦下（不真联网）。"""
        days = pd.bdate_range("2025-01-02", periods=180)
        frame = pd.DataFrame({
            "date": [d.strftime("%Y-%m-%d") for d in days],
            "open": [10.0] * 180, "high": [10.5] * 180,
            "low": [9.5] * 180, "close": [10.2] * 180,
            "volume": [1000] * 180, "amount": [10000] * 180,
        })
        env = {k: v for k, v in os.environ.items() if k != "QUANT_BARS_OFFLINE"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(qs, "_first_bar_date", return_value="2001-01-02"), \
                mock.patch.object(bar_store, "load_bars", return_value=frame):
            got = qs._fetch_daily_bars("600519", "stock", as_of_date="2025-06-18")
        self.assertIsNotNone(got)
        self.assertEqual(qs.offline_misses(), 0)


if __name__ == "__main__":
    unittest.main()
