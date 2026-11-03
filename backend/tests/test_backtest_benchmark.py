"""回测指标里的基准对照（沪深300）与超额收益。

背景：只看策略绝对收益会误读——2026-01→10 沪深300 自己跌了 15.5%，
策略跟着跌 15.8% 不是「策略很差」而是「在追指数」；反过来牛市里的
+30% 也可能没有超额。把基准放进同一行，读数才有意义。

这些用例只碰 `_calc_metrics` 的组装逻辑：打桩 `get_config`、`bar_store.load_bars`，
不需要行情、不连库。
"""
from __future__ import annotations

import unittest
from unittest.mock import patch

import pandas as pd

from backend.engine import backtest as bt


def _make_engine(universe=None) -> bt.BacktestEngine:
    cfg = {
        "initial_cash": 100000,
        "universe": universe or ["600519"],
        "start_date": "2026-01-05",
        "end_date": "2026-10-31",
        "top_n": 2,
        "max_stocks": 5,
        "strategies": ["均线/EMA"],
    }
    with patch.object(bt, "get_config", return_value={"risk": {}, "matching": {}}):
        return bt.BacktestEngine(cfg)


def _nav_curve(start=1.0, end=1.10, days=200) -> list[dict]:
    """构造一条从 start 均匀涨到 end 的净值曲线（daily_return 非零，sharpe 可算）。"""
    step = (end - start) / days
    return [
        {"date": f"d{i}", "nav": round(start + step * i, 6),
         "total_assets": 100000 * (start + step * i), "daily_return": step / start}
        for i in range(days + 1)
    ]


def _bench_df(first_close: float, last_close: float) -> pd.DataFrame:
    return pd.DataFrame(
        [{"date": "2026-01-05", "close": first_close},
         {"date": "2026-10-30", "close": last_close}]
    )


class BenchmarkMetricsTest(unittest.TestCase):
    def test_benchmark_and_excess_computed(self):
        eng = _make_engine()
        eng.nav_curve = _nav_curve(1.0, 1.10)
        with patch.object(bt, "bar_store", create=True) as store, \
             patch("backend.engine.bar_store.load_bars", return_value=_bench_df(4717.7, 3985.5)):
            store.load_bars.side_effect = Exception("should not be used")
            metrics = eng._calc_metrics()
        # 策略 +10%，沪深300 (3985.5/4717.7-1) = -15.52%，超额约 +25.52
        self.assertEqual(metrics["total_return"], 10.0)
        self.assertEqual(metrics["benchmark_symbol"], "IDX000300")
        self.assertEqual(metrics["benchmark_return"], -15.52)
        self.assertEqual(metrics["excess_return"], 25.52)

    def test_missing_benchmark_is_none_not_error(self):
        eng = _make_engine()
        eng.nav_curve = _nav_curve()
        with patch("backend.engine.bar_store.load_bars", return_value=None):
            metrics = eng._calc_metrics()
        self.assertIsNone(metrics["benchmark_return"])
        self.assertIsNone(metrics["excess_return"])
        self.assertEqual(metrics["benchmark_symbol"], "IDX000300")

    def test_short_benchmark_series_is_none(self):
        eng = _make_engine()
        eng.nav_curve = _nav_curve()
        with patch("backend.engine.bar_store.load_bars",
                   return_value=pd.DataFrame([{"date": "2026-01-05", "close": 4700.0}])):
            metrics = eng._calc_metrics()
        self.assertIsNone(metrics["benchmark_return"])
        self.assertIsNone(metrics["excess_return"])

    def test_benchmark_exception_is_swallowed(self):
        eng = _make_engine()
        eng.nav_curve = _nav_curve()
        with patch("backend.engine.bar_store.load_bars", side_effect=RuntimeError("mongo down")):
            metrics = eng._calc_metrics()
        self.assertIsNone(metrics["benchmark_return"])
        self.assertIsNone(metrics["excess_return"])

    def test_empty_nav_curve_still_returns_empty(self):
        eng = _make_engine()
        eng.nav_curve = []
        with patch("backend.engine.bar_store.load_bars", return_value=_bench_df(1.0, 1.1)):
            self.assertEqual(eng._calc_metrics(), {})

    def test_misaligned_benchmark_history_is_none_not_wrong(self):
        """基准历史缺一大段时不许硬算：`IDX000300` 曾只从 2024-08-06 开始，
        而策略从 2023-11 开始 —— 直接相减会把 3 年策略比 2.2 年指数。"""
        eng = _make_engine()
        eng.nav_curve = _nav_curve()
        df = pd.DataFrame([{"date": "2024-08-06", "close": 3400.0},
                           {"date": "2026-10-30", "close": 3985.5}])
        with patch("backend.engine.bar_store.load_bars", return_value=df):
            metrics = eng._calc_metrics()
        self.assertIsNone(metrics["benchmark_return"])
        self.assertIsNone(metrics["excess_return"])
        self.assertIn("覆盖不足", metrics["benchmark_note"])
        self.assertIn("2024-08-06", metrics["benchmark_note"])

    def test_aligned_benchmark_reports_actual_window(self):
        """对齐时要把实际用的窗口报出来（终点常是库内最后一根，不是请求终点）。"""
        eng = _make_engine()
        eng.nav_curve = _nav_curve()
        with patch("backend.engine.bar_store.load_bars", return_value=_bench_df(4717.7, 3985.5)):
            metrics = eng._calc_metrics()
        self.assertEqual(metrics["benchmark_window"], "2026-01-05..2026-10-30")
        self.assertIn("2026-10-30", metrics["benchmark_note"])
        self.assertEqual(metrics["benchmark_return"], -15.52)


if __name__ == "__main__":
    unittest.main()
