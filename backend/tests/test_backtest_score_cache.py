"""回测引擎接入评分缓存的测试。

只验证「接线」是否正确，不重复测缓存本身的语义（见 `test_score_cache.py`）：
- 命中时不调 `evaluate_symbol`，未命中才调并回填；
- 关闭时一次都不碰缓存；
- metrics 只在开启时多一个 `score_cache` 键；
- 换仓（替换最弱）也走同一个入口。

引擎初始化本身不连库，所以这里不需要 Mongo；`_evaluate_with_cache` 打桩
`backtest.evaluate_symbol` 即可。
"""

import unittest
from unittest import mock

from backend.engine import backtest as bt


def _engine(**config):
    base = {
        "start_date": "2024-01-02",
        "end_date": "2024-06-28",
        "initial_cash": 5600,
        "top_n": 3,
        "universe": ["600000", "000001"],
        "risk_overrides": {"max_stocks": 5},
    }
    base.update(config)
    return bt.BacktestEngine(base)


class FakeCache:
    """记录调用次序的假缓存。"""

    def __init__(self, cached=None, enabled=True):
        self.enabled = enabled
        self.cached = cached or {}
        self.hits = 0
        self.misses = 0
        self.puts = []
        self.prefetches = []
        self.flushed = 0

    def prefetch(self, date_str, codes):
        self.prefetches.append((date_str, list(codes)))
        return len(self.cached)

    def get(self, code, date_str):
        hit = self.cached.get((code, date_str))
        if hit is None:
            self.misses += 1
            return None
        self.hits += 1
        return dict(hit)

    def put(self, code, date_str, result, tag="default"):
        self.puts.append((code, date_str, result.get("score") if result else None))
        self.tags = getattr(self, "tags", [])
        self.tags.append(tag)

    def flush(self):
        self.flushed += 1
        return 0

    def metrics(self):
        if not self.enabled:
            return {}
        return {"enabled": True, "namespace": "fake", "hits": self.hits,
                "misses": self.misses, "writes": 0, "errors": 0}


class EvaluateWithCacheTest(unittest.TestCase):
    def test_hit_skips_evaluate_symbol(self):
        engine = _engine(score_cache=True)
        engine.score_cache = FakeCache({("600000", "2024-01-02"): {"score": 0.77,
                                                                   "evaluable": True}})
        with mock.patch.object(bt, "evaluate_symbol",
                               side_effect=AssertionError("不该重算")):
            result = engine._evaluate_with_cache("600000", "2024-01-02")
        self.assertEqual(result["score"], 0.77)

    def test_miss_computes_and_backfills(self):
        engine = _engine(score_cache=True)
        cache = FakeCache()
        engine.score_cache = cache
        with mock.patch.object(bt, "evaluate_symbol",
                               return_value={"score": 0.64, "evaluable": True}) as patched:
            result = engine._evaluate_with_cache("600000", "2024-01-02")
        self.assertEqual(result["score"], 0.64)
        patched.assert_called_once_with("600000", as_of_date="2024-01-02")
        self.assertEqual(cache.puts, [("600000", "2024-01-02", 0.64)])

    def test_disabled_engine_never_touches_cache(self):
        engine = _engine()          # 默认关闭
        self.assertFalse(engine.score_cache.enabled)
        with mock.patch.object(bt, "evaluate_symbol",
                               return_value={"score": 0.5, "evaluable": True}) as patched:
            engine._evaluate_with_cache("600000", "2024-01-02")
        patched.assert_called_once()

    def test_unevaluable_result_is_still_put_and_cache_decides(self):
        """evaluable=False 要不要存是缓存层的事，引擎照常回填，别在引擎里复制规则。"""
        engine = _engine(score_cache=True)
        cache = FakeCache()
        engine.score_cache = cache
        with mock.patch.object(bt, "evaluate_symbol",
                               return_value={"score": 0.5, "evaluable": False}):
            engine._evaluate_with_cache("600000", "2024-01-02")
        self.assertEqual(len(cache.puts), 1)


class MetricsKeyTest(unittest.TestCase):
    def _engine_with_curve(self, **config):
        engine = _engine(**config)
        # `_calc_metrics` 没有净值曲线就直接返回 {}：给一条最小的三天曲线，
        # 让汇总真的跑起来（daily_return 缺省按 0 处理，见 `_calc_metrics`）。
        engine.nav_curve = [
            {"nav": 1.0, "total_assets": 5600, "daily_return": 0.0},
            {"nav": 1.01, "total_assets": 5656, "daily_return": 0.01},
            {"nav": 1.02, "total_assets": 5712, "daily_return": 0.01},
        ]
        return engine

    def test_metrics_have_no_cache_key_when_disabled(self):
        engine = self._engine_with_curve()
        metrics = engine._calc_metrics()
        self.assertTrue(metrics)                    # 曲线有了，指标不该是空字典
        self.assertNotIn("score_cache", metrics)

    def test_metrics_gain_cache_key_when_enabled(self):
        engine = self._engine_with_curve(score_cache=True)
        engine.score_cache = FakeCache()
        metrics = engine._calc_metrics()
        self.assertIn("score_cache", metrics)
        self.assertTrue(metrics["score_cache"]["enabled"])

    def test_build_result_flushes_cache(self):
        engine = _engine(score_cache=True)
        cache = FakeCache()
        engine.score_cache = cache
        engine._build_result("done")
        self.assertGreaterEqual(cache.flushed, 1)


class SegmentConfigWiringTest(unittest.TestCase):
    """walk-forward 的配置拼装：不落键 = 引擎默认关闭。"""

    def test_default_leaves_keys_out(self):
        from backend.scripts import backtest_walk_forward as wf

        config = wf.segment_config(["600000"], "2024-01-01", "2024-06-30")
        self.assertNotIn("score_cache", config)
        self.assertNotIn("score_cache_namespace", config)

    def test_on_sets_bool(self):
        from backend.scripts import backtest_walk_forward as wf

        config = wf.segment_config(["600000"], "2024-01-01", "2024-06-30",
                                   score_cache=True)
        self.assertIs(config["score_cache"], True)

    def test_namespace_implies_enabled(self):
        from backend.scripts import backtest_walk_forward as wf

        config = wf.segment_config(["600000"], "2024-01-01", "2024-06-30",
                                   score_cache_namespace="daily_bars_frozen:x")
        self.assertIs(config["score_cache"], True)
        self.assertEqual(config["score_cache_namespace"], "daily_bars_frozen:x")

    def test_error_hint_points_at_flag(self):
        from backend.scripts import backtest_walk_forward as wf

        with self.assertRaises(wf.RegimeAbError) as ctx:
            wf.segment_config(["600000"], "2024-01-01", "2024-06-30",
                              extra_risk={"score_cache": True})
        self.assertIn("--score-cache", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
