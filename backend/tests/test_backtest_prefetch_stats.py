"""预取 K 线的覆盖统计（`metrics.prefetch`）：让「读数被数据缺口污染」可见。

背景（2026-11-06）：cap0 种子带上出现过 `ytd/seed11 = −61.60%`（7 笔、回撤
64.20、`skip_data` 451）的「坏格」，同配置单独重跑是 `+9.17%`（40 笔）。成因
指向 `prefetch_bars`：只读模式（`write=False`）下库/缓存没覆盖的标的会被
`_bars_cache.pop` 掉，下游 `evaluate_symbol` 当「K 线不足」返回
`evaluable=False`，于是**候选池静默缩水** —— 资金压到一两只票上，单笔巨亏
就能把整窗读数打到 −60%。而这条链路此前完全没有痕迹：

- `prefetch_bars` 不返回任何值，统计只进日志；
- `BacktestEngine.run()` 丢弃返回值；
- 结果里只有 `skipped_no_data`（逐日逐码计数），没法区分「池子本来就缺」与
  「这次取数失败」。

这里钉住新增的口径：

- `prefetch_bars(...)` 返回 dict：`total/hit/db/net/skip/fail/missing_count/missing`
  （`missing` 是最多 50 个代码，`missing_count` 是全量计数）。
- `fail` 只统计「联网取数抛异常」，与「只读模式下本来就缺」的 `skip` 分开。
- `BacktestEngine.run()` 把统计存到 `self.prefetch_stats`；`_build_result()`
  只在非空时挂 `metrics["prefetch"]`（空字典 = 没跑过预取，既有测试对 metrics
  键集做过精确断言）。
- 未覆盖比例 ≥5% 时 `run()` 打一条 warning（可见性，不改变行为）。

全部打桩，不联网、不连库。
"""
from __future__ import annotations

import unittest
from unittest import mock

import pandas as pd

from backend.engine import backtest as bt
from backend.engine import qbot_strategies as qs

APP_CONFIG = {
    "risk": {
        "max_position_pct": 0.2, "max_stocks": 5,
        "stop_loss_pct": 0.08, "take_profit_pct": 0.2,
    },
    "matching": {
        "commission_rate": 0.0003, "commission_min": 5.0,
        "stamp_duty_rate": 0.001, "lot_size": 100,
    },
}

BASE_CFG = {
    "start_date": "2026-01-05", "end_date": "2026-01-09",
    "initial_cash": 100_000, "top_n": 1,
    "universe": ["600519"],
    "prefetch_write": False,
    "risk_overrides": {
        "max_stocks": 1, "max_position_pct": 0.2,
        "stop_loss_pct": 0.5, "take_profit_pct": 0.5,
    },
}


def _cfg(**overrides) -> dict:
    cfg = dict(BASE_CFG)
    cfg["risk_overrides"] = dict(BASE_CFG["risk_overrides"])
    cfg["universe"] = list(BASE_CFG["universe"])
    risk = overrides.pop("risk_overrides", None)
    if risk:
        cfg["risk_overrides"].update(risk)
    cfg.update(overrides)
    return cfg


def _frame(start: str = "2025-01-02", days: int = 300) -> pd.DataFrame:
    """够长的一段日线：_covers 要求首尾覆盖预取区间（含 7 天容差）。"""
    dates = pd.bdate_range(start=start, periods=days).strftime("%Y-%m-%d").tolist()
    return pd.DataFrame({
        "date": dates,
        "open": [10.0] * days, "high": [10.2] * days,
        "low": [9.8] * days, "close": [10.0] * days,
        "volume": [1000.0] * days,
    })


class _PatchedCase(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch.object(bt, "get_config", return_value=APP_CONFIG),
            mock.patch("backend.config.get_config", return_value=APP_CONFIG),
            mock.patch.object(qs, "extract_features", return_value=None),
            mock.patch("backend.engine.bar_store.load_bars", return_value=None),
            mock.patch("backend.engine.bar_store._coll", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        # 每次用例都从干净的缓存开始：_bars_cache 是模块级全局。
        for patcher in (
            mock.patch.dict(qs._bars_cache, clear=True),
            mock.patch.dict(qs._dates_cache, clear=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)


class PrefetchReturnTest(_PatchedCase):
    """prefetch_bars 的返回值：只读模式区分 skip / fail，并带回缺口名单。"""

    def _run(self, codes, *, write=False, loader=None, fetcher=None):
        stack = mock.patch.object(qs.bar_store, "load_bars", side_effect=loader or (lambda c: None))
        with stack:
            if fetcher is not None:
                with mock.patch.object(qs, "_fetch_daily_bars_extended",
                                       side_effect=fetcher):
                    return qs.prefetch_bars(codes, "2025-06-01", "2025-12-31", write=write)
            return qs.prefetch_bars(codes, "2025-06-01", "2025-12-31", write=write)

    def test_readonly_missing_goes_to_skip(self):
        stats = self._run(["600519", "000858"])
        self.assertEqual(stats["total"], 2)
        self.assertEqual(stats["skip"], 2)
        self.assertEqual(stats["fail"], 0)
        self.assertEqual(stats["missing_count"], 2)
        self.assertEqual(sorted(stats["missing"]), ["000858", "600519"])

    def test_covered_symbol_is_counted_as_db(self):
        stats = self._run(["600519"], loader=lambda c: _frame())
        self.assertEqual(stats["db"], 1)
        self.assertEqual(stats["skip"], 0)
        self.assertEqual(stats["missing_count"], 0)
        self.assertEqual(stats["missing"], [])

    def test_network_failure_counted_as_fail(self):
        def boom(*a, **kw):
            raise RuntimeError("akshare timeout")

        stats = self._run(["600519"], write=True, fetcher=boom)
        self.assertEqual(stats["fail"], 1)
        self.assertEqual(stats["skip"], 0)      # 联网模式下的失败不算 skip
        self.assertEqual(stats["missing"], ["600519"])

    def test_missing_list_is_capped_but_count_is_total(self):
        codes = [f"{600000 + i:06d}" for i in range(60)]
        stats = self._run(codes)
        self.assertEqual(stats["total"], 60)
        self.assertEqual(stats["missing_count"], 60)
        self.assertEqual(len(stats["missing"]), 50)

    def test_duplicate_codes_are_deduplicated(self):
        stats = self._run(["600519", "600519.SH", "600519"])
        self.assertEqual(stats["total"], 1)


class EnginePrefetchStatsTest(_PatchedCase):
    """引擎侧：统计进 self.prefetch_stats 与 metrics["prefetch"]。"""

    def _engine(self, **overrides):
        return bt.BacktestEngine(_cfg(**overrides))

    def test_run_records_stats_and_metrics(self):
        eng = self._engine()
        stats = {"total": 3, "hit": 1, "db": 1, "net": 0, "skip": 1,
                 "fail": 0, "missing_count": 1, "missing": ["000858"]}
        fake = {"score": 0.4, "signals": [], "evaluable": True}
        with mock.patch.object(qs, "prefetch_bars", return_value=stats), \
                mock.patch.object(bt, "evaluate_symbol", side_effect=lambda *a, **kw: dict(fake)), \
                mock.patch.object(qs, "get_open_price", return_value=10.0), \
                mock.patch.object(qs, "get_close_price", return_value=10.0):
            result = eng.run("t1")
        self.assertEqual(eng.prefetch_stats["missing_count"], 1)
        self.assertEqual(result["metrics"]["prefetch"], stats)

    def test_high_missing_ratio_warns(self):
        eng = self._engine(universe="600519 000858".split())
        stats = {"total": 10, "hit": 0, "db": 0, "net": 0, "skip": 9,
                 "fail": 1, "missing_count": 10, "missing": ["000858"]}
        fake = {"score": 0.4, "signals": [], "evaluable": True}
        with mock.patch.object(qs, "prefetch_bars", return_value=stats), \
                mock.patch.object(bt, "evaluate_symbol", side_effect=lambda *a, **kw: dict(fake)), \
                mock.patch.object(qs, "get_open_price", return_value=10.0), \
                mock.patch.object(qs, "get_close_price", return_value=10.0), \
                self.assertLogs("backend.engine.backtest", level="WARNING") as logs:
            eng.run("t2")
        self.assertTrue(any("未覆盖" in line for line in logs.output))

    def test_prefetch_returning_none_keeps_stats_empty(self):
        eng = self._engine()
        fake = {"score": 0.4, "signals": [], "evaluable": True}
        with mock.patch.object(qs, "prefetch_bars", return_value=None), \
                mock.patch.object(bt, "evaluate_symbol", side_effect=lambda *a, **kw: dict(fake)), \
                mock.patch.object(qs, "get_open_price", return_value=10.0), \
                mock.patch.object(qs, "get_close_price", return_value=10.0):
            result = eng.run("t3")
        self.assertEqual(eng.prefetch_stats, {})
        self.assertNotIn("prefetch", result["metrics"])

    def test_build_result_without_run_has_no_prefetch_key(self):
        eng = self._engine()
        metrics = eng._build_result("error", "boom")["metrics"]
        self.assertNotIn("prefetch", metrics)


class LateStartPrefetchTest(_PatchedCase):
    """`allow_late_start`：后上市的票也要进缓存，否则取价与评分互相依赖。"""

    def _run(self, loader, *, allow_late_start):
        with mock.patch.object(qs.bar_store, "load_bars", side_effect=loader):
            return qs.prefetch_bars(["600519"], "2025-01-01", "2025-12-31",
                                    write=False, allow_late_start=allow_late_start)

    @staticmethod
    def _late_frame():
        # 只有窗口后半段：模拟 2025-07 才上市的标的。
        return _frame(start="2025-07-01", days=130)

    def test_late_start_is_skipped_by_default(self):
        stats = self._run(lambda c: self._late_frame(), allow_late_start=False)
        self.assertEqual(stats["skip"], 1)
        self.assertEqual(stats["db"], 0)

    def test_late_start_is_accepted_when_allowed(self):
        stats = self._run(lambda c: self._late_frame(), allow_late_start=True)
        self.assertEqual(stats["db"], 1)
        self.assertEqual(stats["skip"], 0)
        self.assertIn("600519", qs._bars_cache)      # 帧真的进了缓存，取价能用

    def test_short_frame_at_tail_still_rejected(self):
        # 覆盖到末端但只有几根：允许晚开始，不等于允许拿短帧凑数。
        stats = self._run(lambda c: _frame(start="2025-12-20", days=3),
                          allow_late_start=True)
        self.assertEqual(stats["db"], 1)             # 预取层面进缓存（取价需要）
        # 但评分层面会被 `_cached_frame_for` 的行数检查挡掉。
        frame = qs._cached_frame_for("600519", "2025-12-30")
        self.assertIsNone(frame)

    def test_engine_asks_for_late_start(self):
        eng = bt.BacktestEngine(_cfg())
        captured = {}

        def fake_prefetch(codes, start, end, **kwargs):
            captured.update(kwargs)
            return {"total": 1, "hit": 0, "db": 0, "net": 0, "skip": 0,
                    "fail": 0, "missing_count": 0, "missing": []}

        with mock.patch.object(qs, "prefetch_bars", side_effect=fake_prefetch), \
                mock.patch.object(bt, "evaluate_symbol",
                                  side_effect=lambda *a, **kw: {"score": 0.4, "evaluable": True}), \
                mock.patch.object(qs, "get_open_price", return_value=10.0), \
                mock.patch.object(qs, "get_close_price", return_value=10.0):
            eng.run("t-late")
        self.assertTrue(captured.get("allow_late_start"))


if __name__ == "__main__":
    unittest.main()
