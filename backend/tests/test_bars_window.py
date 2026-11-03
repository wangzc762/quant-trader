"""历史日期取 K 线：窗口锚点必须跟着 as_of_date 走。

背景（2026-11-03 实测）：`_fetch_daily_bars` 原先按「今天往前 260 天」载入窗口，
于是 as_of=2024-06-18 时切出 0 根 K 线 —— 因子在空数据上算成「中性」，评分却
照样可能过买入线，回测结果失真。这里把「按 as_of 锚定 + 库覆盖判断」钉住。

注意：`_pull` 是 `_fetch_daily_bars` 内部的闭包，patch 不到；只能 patch 它的两个
网络叶子（baostock 与 akshare），被调用即视为「联网」。
"""
from __future__ import annotations

import unittest
from unittest import mock

import pandas as pd

from backend.engine import bar_store, qbot_strategies as qs


def _mk_df(start: str, end: str) -> pd.DataFrame:
    days = pd.bdate_range(start, end)
    n = len(days)
    return pd.DataFrame({
        "date": [d.strftime("%Y-%m-%d") for d in days],
        "open": [10.0 + i * 0.01 for i in range(n)],
        "high": [10.5 + i * 0.01 for i in range(n)],
        "low": [9.5 + i * 0.01 for i in range(n)],
        "close": [10.2 + i * 0.01 for i in range(n)],
        "volume": [1000] * n,
        "amount": [10000] * n,
    })


class HistoricalBarsWindowTest(unittest.TestCase):
    def setUp(self):
        qs._bars_cache.clear()

    def tearDown(self):
        qs._bars_cache.clear()

    def _no_network(self):
        return (
            mock.patch.object(qs, "_fetch_daily_bars_baostock", side_effect=AssertionError("不该联网")),
            mock.patch("backend.engine.akshare_client.stock_zh_a_hist", side_effect=AssertionError("不该联网")),
        )

    def test_as_of_anchors_window_to_history(self):
        store_df = _mk_df("2023-01-02", "2026-11-02")
        p1, p2 = self._no_network()
        with mock.patch.object(bar_store, "load_bars", return_value=store_df), p1, p2:
            df = qs._fetch_daily_bars("600519", "stock", as_of_date="2024-06-18")
        self.assertIsNotNone(df)
        self.assertGreaterEqual(len(df), 60)
        self.assertEqual(str(df["date"].iloc[-1]), "2024-06-18")
        self.assertTrue((df["date"] <= "2024-06-18").all())   # 不带前视数据

    def test_shallow_cache_is_ignored_for_old_as_of(self):
        shallow = _mk_df("2026-02-01", "2026-11-02")
        qs._bars_cache["600519"] = (shallow, 9.9e12)   # 未来时间戳：缓存不过期
        store_df = _mk_df("2023-01-02", "2026-11-02")
        p1, p2 = self._no_network()
        with mock.patch.object(bar_store, "load_bars", return_value=store_df), p1, p2:
            df = qs._fetch_daily_bars("600519", "stock", as_of_date="2024-06-18")
        self.assertGreaterEqual(len(df), 60)
        self.assertEqual(str(df["date"].iloc[-1]), "2024-06-18")

    def test_store_missing_history_pulls_network(self):
        partial = _mk_df("2026-02-01", "2026-11-02")   # 库里没有 2024 段
        pulled = _mk_df("2023-06-01", "2024-06-18")
        calls = {"bs": 0}

        def _bs(symbol, start, end):
            calls["bs"] += 1
            return pulled

        with mock.patch.object(bar_store, "load_bars", return_value=partial), \
             mock.patch.object(bar_store, "is_fresh", return_value=False), \
             mock.patch.object(bar_store, "stored_src", return_value=None), \
             mock.patch.object(bar_store, "save_bars", return_value=None), \
             mock.patch.object(bar_store, "adjust_changed", return_value=False), \
             mock.patch.object(bar_store, "merge_bars", side_effect=lambda a, b: b), \
             mock.patch("backend.engine.akshare_client.stock_zh_a_hist", side_effect=RuntimeError("限流")), \
             mock.patch.object(qs, "_fetch_daily_bars_baostock", side_effect=_bs):
            df = qs._fetch_daily_bars("600519", "stock", as_of_date="2024-06-18")
        self.assertEqual(calls["bs"], 1)
        self.assertIsNotNone(df)
        self.assertEqual(str(df["date"].iloc[-1]), "2024-06-18")


if __name__ == "__main__":
    unittest.main()
