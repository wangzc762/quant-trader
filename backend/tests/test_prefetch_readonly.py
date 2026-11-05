"""K 线预取只读模式：回测对照实验不能改实验数据。

背景（2026-11-05 实测）：`prefetch_bars` 在库覆盖不足时会走
`_fetch_daily_bars_extended` 联网取数并**写库**。于是「同一份参数跑两遍」读的
可能是两份数据——13:05 的 16 格对照里，每跑一格就把约 1.6 万条日线重写一遍，
四格的 `max_updated_at` 分别是 13:07:45 / 13:09:00 / 13:10:10 / 13:11:16，
跨格读数完全不可横比。

`write=False` 只读模式的契约：

- 缓存/库已覆盖 → 照常注入缓存（`hit` / `db`），下游读得更快；
- 未覆盖 → **不联网、不落库**（`skip`），并且不能把没覆盖的旧帧留在缓存里
  冒充「有数据」——否则下游会拿缺头缺尾的窗口算因子，比没数据更糟。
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


FULL = _mk_df("2022-01-03", "2026-11-05")      # 覆盖 2023-11-01 ~ 2026-10-31 及前置窗口
SHALLOW = _mk_df("2026-02-02", "2026-11-05")   # 只有最近一段


class PrefetchReadOnlyTest(unittest.TestCase):
    def setUp(self):
        qs.reset_runtime_caches()

    def tearDown(self):
        qs.reset_runtime_caches()

    def _fetch_guard(self):
        return mock.patch.object(
            qs, "_fetch_daily_bars_extended", side_effect=AssertionError("只读模式不该联网")
        )

    def test_readonly_skips_uncovered_without_network(self):
        with mock.patch.object(bar_store, "load_bars", return_value=SHALLOW), self._fetch_guard():
            qs.prefetch_bars(["600519"], "2023-11-01", "2026-10-31", "stock", write=False)
        self.assertNotIn("600519", qs._bars_cache)
        self.assertNotIn("600519", qs._dates_cache)

    def test_readonly_keeps_covered_codes_cached(self):
        with mock.patch.object(bar_store, "load_bars", return_value=FULL), self._fetch_guard():
            qs.prefetch_bars(["600519"], "2023-11-01", "2026-10-31", "stock", write=False)
        self.assertIn("600519", qs._bars_cache)

    def test_readonly_drops_stale_cache_entry(self):
        qs._bars_cache["600519"] = (SHALLOW, 9.9e12)
        qs._dates_cache["600519"] = (9.9e12, qs._frame_dates(SHALLOW, "date"))
        with mock.patch.object(bar_store, "load_bars", return_value=SHALLOW), self._fetch_guard():
            qs.prefetch_bars(["600519"], "2023-11-01", "2026-10-31", "stock", write=False)
        self.assertNotIn("600519", qs._bars_cache)
        self.assertNotIn("600519", qs._dates_cache)

    def test_write_mode_still_fetches(self):
        calls = []

        def _fake_fetch(symbol, start, end, itype=None):
            calls.append(symbol)
            qs._bars_cache[symbol] = (FULL, 9.9e12)

        with mock.patch.object(bar_store, "load_bars", return_value=None), \
             mock.patch.object(qs, "_fetch_daily_bars_extended", side_effect=_fake_fetch):
            qs.prefetch_bars(["600519"], "2023-11-01", "2026-10-31", "stock")
        self.assertEqual(calls, ["600519"])

    def test_readonly_logs_skip_count(self):
        logger = "backend.engine.qbot_strategies"
        with mock.patch.object(bar_store, "load_bars", return_value=SHALLOW), self._fetch_guard():
            with self.assertLogs(logger, level="INFO") as captured:
                qs.prefetch_bars(["600519", "000858"], "2023-11-01", "2026-10-31", "stock", write=False)
        text = "\n".join(captured.output)
        self.assertIn("未覆盖且未联网", text)
        self.assertIn("2 只", text)

    def test_readonly_mixed_counts(self):
        def _load(symbol, *args, **kwargs):
            return FULL if symbol == "600519" else SHALLOW

        with mock.patch.object(bar_store, "load_bars", side_effect=_load), self._fetch_guard():
            qs.prefetch_bars(["600519", "000858"], "2023-11-01", "2026-10-31", "stock", write=False)
        self.assertIn("600519", qs._bars_cache)
        self.assertNotIn("000858", qs._bars_cache)

    def test_cached_full_frame_is_hit_in_readonly(self):
        qs._bars_cache["600519"] = (FULL, 9.9e12)
        with self._fetch_guard(), mock.patch.object(
            bar_store, "load_bars", side_effect=AssertionError("缓存命中不该读库")
        ):
            qs.prefetch_bars(["600519"], "2023-11-01", "2026-10-31", "stock", write=False)
        self.assertIn("600519", qs._bars_cache)


class PrefetchWriteConfigTest(unittest.TestCase):
    """`BacktestEngine` 的 `prefetch_write` 配置口径。

    只认布尔 False：缺键、None、0、字符串 "0" 一律按写入（保持既有部署行为），
    避免「CLI 传了个字符串 'false' 以为关了写，其实还在写库」。
    """

    def _run_with_config(self, extra: dict):
        seen = {}

        def _capture(codes, start, end, itype=None, **kwargs):
            seen["kwargs"] = kwargs
            seen["codes"] = list(codes)

        from backend.engine.backtest import BacktestEngine

        cfg = {
            "universe": ["600519"],
            "start_date": "2026-01-05",
            "end_date": "2026-01-09",
            "initial_cash": 100000,
            "top_n": 3,
        }
        cfg.update(extra)
        engine = BacktestEngine(cfg)
        with mock.patch.object(qs, "prefetch_bars", side_effect=_capture):
            engine.run("prefetch-write-probe")
        return seen

    def test_default_is_write(self):
        seen = self._run_with_config({})
        self.assertEqual(seen["kwargs"].get("write"), True)

    def test_boolean_false_disables_write(self):
        seen = self._run_with_config({"prefetch_write": False})
        self.assertEqual(seen["kwargs"].get("write"), False)

    def test_non_boolean_values_still_write(self):
        for value in (None, 0, "0", "false", 1):
            seen = self._run_with_config({"prefetch_write": value})
            self.assertEqual(seen["kwargs"].get("write"), True, f"value={value!r}")


if __name__ == "__main__":
    unittest.main()
