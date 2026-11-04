"""运行期缓存跨窗口隔离：`_bars_cache` 的窗口校验 + `_EVAL_CACHE` 的代际。

背景（2026-11 实测漂移）：同一进程里先跑 3 年窗口回测、再跑近一年窗口回测，
近一年结果从 −9.96%/21 笔（新进程）变成 −0.85%/20 笔。已确认：

1. `_bars_cache` 的键只有 symbol，值是 `(df, timestamp)`。3 年窗口预取/合并出的
   帧会被近一年窗口直接复用；旧的覆盖性检查只能发现「帧太浅」，发现不了
   「帧的末尾早于本次 as_of」——于是 as_of 之后的行情被当成 as_of 当天用。
2. `_EVAL_CACHE` 的键是 `(code, instrument_type, as_of)`，跨窗口会命中同一批
   历史日期，把上一窗口算出的分数带进下一窗口。

本文件钉住修复后的契约：

- 新增 `reset_runtime_caches()`：清空两个缓存、返回 `{"bars", "evals"}` 条数、
  推进 `_EVAL_CACHE_GENERATION`；一次进程只跑一个回测窗口，多窗口前后必须调用；
- `_cached_frame_for(symbol, as_of_date, min_rows)`：只有帧的日期区间真的覆盖
  as_of、且截断后行数足够才命中；未命中一律返回 None，由调用方重新读库/联网；
- 缓存条目保持 2 元组 `(df, ts)`（既有测试直接塞 2 元组）；
- 代际变化后旧 `(code, type, as_of)` 键即使没被清表也不再命中。

全程不联网、不连库：K 线直接塞 `_bars_cache`，`bar_store.load_bars` 与联网叶子
全部打桩。
"""
from __future__ import annotations

import copy
import time
import unittest
from unittest import mock

import pandas as pd

from backend.engine import bar_store, qbot_strategies as qs

_SYMBOL = "600519"


def _frame(start: str, end: str, *, base: float = 10.0) -> pd.DataFrame:
    """造一段工作日 OHLCV；日期由调用方控制（便于构造「另一个窗口的帧」）。"""
    days = pd.bdate_range(start, end)
    n = len(days)
    return pd.DataFrame({
        "date": [d.strftime("%Y-%m-%d") for d in days],
        "open": [base + i * 0.01 for i in range(n)],
        "high": [base + 0.5 + i * 0.01 for i in range(n)],
        "low": [base - 0.5 + i * 0.01 for i in range(n)],
        "close": [base + 0.2 + i * 0.01 for i in range(n)],
        "volume": [1000] * n,
        "amount": [10000] * n,
    })


def _forbid_network():
    """联网叶子换成「调用即 AssertionError」：走到这里就说明缓存校验失效了。"""
    return (
        mock.patch.object(qs, "_fetch_daily_bars_baostock",
                          side_effect=AssertionError("不该联网")),
        mock.patch("backend.engine.akshare_client.stock_zh_a_hist",
                   side_effect=AssertionError("不该联网")),
    )


class _CacheIsolationBase(unittest.TestCase):
    """备份 / 清空 / 还原进程级缓存，避免污染同进程里的其它测试模块。"""

    def setUp(self):
        self._bars_backup = dict(qs._bars_cache)
        self._eval_backup = dict(qs._EVAL_CACHE)
        self._generation_backup = qs._EVAL_CACHE_GENERATION
        qs._bars_cache.clear()
        qs._EVAL_CACHE.clear()
        self.addCleanup(self._restore_caches)

    def _restore_caches(self):
        qs._bars_cache.clear()
        qs._bars_cache.update(self._bars_backup)
        qs._EVAL_CACHE.clear()
        qs._EVAL_CACHE.update(self._eval_backup)
        qs._EVAL_CACHE_GENERATION = self._generation_backup


class CachedFrameWindowTest(_CacheIsolationBase):
    """`_cached_frame_for` 的判定规则：区间覆盖 + 截断后最小根数。"""

    def test_covering_frame_is_adopted_and_cut_at_as_of(self):
        qs._bars_cache[_SYMBOL] = (_frame("2023-01-02", "2023-12-29"), time.time())

        frame = qs._cached_frame_for(_SYMBOL, "2023-06-15")

        self.assertIsNotNone(frame, "as_of 在区间内、行数足够，必须命中")
        self.assertEqual(str(frame["date"].iloc[-1]), "2023-06-15")
        self.assertTrue((frame["date"] <= "2023-06-15").all(), "不能带 as_of 之后的数据")
        self.assertGreaterEqual(len(frame), bar_store.MIN_BARS)

    def test_as_of_after_last_bar_is_not_covered(self):
        """另一个窗口的帧停在 as_of 之前：绝不能把它当成 as_of 当天的数据。"""
        qs._bars_cache[_SYMBOL] = (_frame("2023-01-02", "2023-06-30"), time.time())

        self.assertIsNone(qs._cached_frame_for(_SYMBOL, "2023-07-03"))
        self.assertIsNone(qs._cached_frame_for(_SYMBOL, "2025-03-18"))

    def test_as_of_before_first_bar_is_not_covered(self):
        qs._bars_cache[_SYMBOL] = (_frame("2023-01-02", "2023-12-29"), time.time())

        self.assertIsNone(qs._cached_frame_for(_SYMBOL, "2022-12-30"))

    def test_too_few_rows_after_slicing_is_not_covered(self):
        """as_of 在区间内，但截断后只剩 4 根：指标前置窗口不够，按未命中。"""
        qs._bars_cache[_SYMBOL] = (_frame("2023-01-02", "2023-12-29"), time.time())

        self.assertIsNone(qs._cached_frame_for(_SYMBOL, "2023-01-05"))
        # 只把最小根数降到 4 就应当命中 —— 证明拒绝的原因确实是行数而不是日期
        frame = qs._cached_frame_for(_SYMBOL, "2023-01-05", min_rows=4)
        self.assertIsNotNone(frame)
        self.assertEqual(len(frame), 4)

    def test_frame_without_date_column_is_not_covered(self):
        no_date = pd.DataFrame({"close": [10.0] * 60})
        qs._bars_cache[_SYMBOL] = (no_date, time.time())

        self.assertIsNone(qs._cached_frame_for(_SYMBOL, "2023-06-15"))
        self.assertIsNone(qs._cached_frame_for(_SYMBOL, None))

    def test_trade_date_column_alias_is_supported(self):
        frame = _frame("2023-01-02", "2023-12-29").rename(columns={"date": "trade_date"})
        qs._bars_cache[_SYMBOL] = (frame, time.time())

        got = qs._cached_frame_for(_SYMBOL, "2023-06-15")

        self.assertIsNotNone(got, "列名是 trade_date 时也必须能判定窗口")
        self.assertEqual(str(got["trade_date"].iloc[-1]), "2023-06-15")

    def test_expired_entry_is_not_covered(self):
        qs._bars_cache[_SYMBOL] = (
            _frame("2023-01-02", "2023-12-29"), time.time() - qs._CACHE_TTL - 1)

        self.assertIsNone(qs._cached_frame_for(_SYMBOL, "2023-06-15"))

    def test_no_as_of_still_requires_min_rows(self):
        """实时口径没有日期可比，但行数不够同样不能算命中（空数据≠中性）。"""
        qs._bars_cache[_SYMBOL] = (_frame("2023-01-02", "2023-01-13"), time.time())
        self.assertIsNone(qs._cached_frame_for(_SYMBOL, None))

        qs._bars_cache[_SYMBOL] = (_frame("2023-01-02", "2023-03-03"), time.time())
        self.assertIsNotNone(qs._cached_frame_for(_SYMBOL, None))

    def test_legacy_two_tuple_entry_is_backward_compatible(self):
        """既有测试直接塞 `(df, ts)` 二元组：形状不变，且仍能正常命中。"""
        qs._bars_cache[_SYMBOL] = (_frame("2023-01-02", "2023-12-29"), time.time())

        with mock.patch.object(bar_store, "load_bars",
                               side_effect=AssertionError("覆盖 as_of 的帧不该再读库")):
            df = qs._fetch_daily_bars(_SYMBOL, "stock", as_of_date="2023-06-15")

        self.assertIsNotNone(df)
        self.assertEqual(str(df["date"].iloc[-1]), "2023-06-15")
        self.assertEqual(len(qs._bars_cache[_SYMBOL]), 2, "缓存元组形状必须保持 2 元组")

    def test_covered_cache_skips_db_and_network(self):
        qs._bars_cache[_SYMBOL] = (_frame("2023-01-02", "2023-12-29"), time.time())
        forbid_db, forbid_ak = _forbid_network()
        with mock.patch.object(bar_store, "load_bars",
                               side_effect=AssertionError("命中缓存却读了库")), \
                forbid_db, forbid_ak:
            df = qs._fetch_daily_bars(_SYMBOL, "stock", as_of_date="2023-06-15")

        self.assertIsNotNone(df)
        self.assertEqual(str(df["date"].iloc[-1]), "2023-06-15")

    def test_old_window_frame_is_reloaded_for_newer_as_of(self):
        """窗口 A（2023-01..2023-06）的帧不能服务窗口 B（as_of=2025-03）。"""
        qs._bars_cache[_SYMBOL] = (_frame("2023-01-02", "2023-06-30"), time.time())
        fresh = _frame("2024-01-02", "2025-03-18", base=50.0)

        forbid_db, forbid_ak = _forbid_network()
        with mock.patch.object(bar_store, "load_bars", return_value=fresh) as load, \
                mock.patch.object(bar_store, "is_fresh", return_value=True), \
                forbid_db, forbid_ak:
            df = qs._fetch_daily_bars(_SYMBOL, "stock", as_of_date="2025-03-18")

        load.assert_called_once()
        self.assertIsNotNone(df)
        self.assertEqual(str(df["date"].iloc[-1]), "2025-03-18")
        self.assertGreater(float(df["close"].iloc[-1]), 40.0,
                           "结果必须来自新加载的帧，而不是 2023 年那段旧窗口")

    def test_shallow_frame_for_early_as_of_is_reloaded(self):
        """as_of 在缓存帧区间内，但截断后不足 35 根：必须重新读库取更深的帧。"""
        # 帧从 2024-01 开始，as_of=2024-01-05 只切出 4 根
        qs._bars_cache[_SYMBOL] = (_frame("2024-01-02", "2024-12-31"), time.time())
        deeper = _frame("2023-08-01", "2024-01-05", base=50.0)

        forbid_db, forbid_ak = _forbid_network()
        with mock.patch.object(bar_store, "load_bars", return_value=deeper) as load, \
                mock.patch.object(bar_store, "is_fresh", return_value=True), \
                forbid_db, forbid_ak:
            df = qs._fetch_daily_bars(_SYMBOL, "stock", as_of_date="2024-01-05")

        load.assert_called_once()
        self.assertIsNotNone(df)
        self.assertEqual(str(df["date"].iloc[-1]), "2024-01-05")
        self.assertGreaterEqual(len(df), 35)


class ResetRuntimeCachesTest(_CacheIsolationBase):
    """`reset_runtime_caches()` 与评估缓存代际。"""

    _PAYLOAD = {
        "score": 0.6,
        "evaluable": True,
        "data_gap": None,
        "summary": "均线/EMA 给出偏多信号",
        "signals": [{"name": "均线/EMA", "vote": 1.0, "value": 1.0}],
    }

    def _patch_uncached(self) -> list:
        calls = []

        def stub(code, instrument_type=None, *, as_of_date=None):
            calls.append((code, instrument_type, as_of_date))
            return copy.deepcopy(self._PAYLOAD)

        patcher = mock.patch.object(qs, "_evaluate_symbol_uncached", side_effect=stub)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_reset_clears_both_caches_and_reports_counts(self):
        qs._bars_cache[_SYMBOL] = (_frame("2023-01-02", "2023-12-29"), time.time())
        qs._bars_cache["000001"] = (_frame("2023-01-02", "2023-12-29"), time.time())
        calls = self._patch_uncached()
        qs.evaluate_symbol(_SYMBOL, "stock", as_of_date="2024-06-20")
        self.assertEqual(len(calls), 1)
        before_generation = qs._EVAL_CACHE_GENERATION

        stats = qs.reset_runtime_caches()

        self.assertEqual(stats, {"bars": 2, "evals": 1})
        self.assertEqual(qs._bars_cache, {}, "K 线缓存必须清空")
        self.assertEqual(qs._EVAL_CACHE, {}, "评估缓存必须清空")
        self.assertEqual(qs._EVAL_CACHE_GENERATION, before_generation + 1,
                         "重置必须推进代际")

    def test_reset_on_empty_caches_reports_zero_and_bumps_generation(self):
        before_generation = qs._EVAL_CACHE_GENERATION

        stats = qs.reset_runtime_caches()

        self.assertEqual(stats, {"bars": 0, "evals": 0})
        self.assertEqual(qs._EVAL_CACHE_GENERATION, before_generation + 1)

    def test_reset_forces_recompute_for_same_key(self):
        calls = self._patch_uncached()
        key = (_SYMBOL, "stock", "2024-06-20")

        qs.evaluate_symbol(_SYMBOL, "stock", as_of_date="2024-06-20")
        qs.evaluate_symbol(_SYMBOL, "stock", as_of_date="2024-06-20")
        self.assertEqual(len(calls), 1, "同参数第二次必须命中缓存")
        self.assertIn(key, qs._EVAL_CACHE)

        qs.reset_runtime_caches()
        qs.evaluate_symbol(_SYMBOL, "stock", as_of_date="2024-06-20")

        self.assertEqual(len(calls), 2, "reset 之后同一 (代码, 口径, 日期) 必须重算")

    def test_generation_change_invalidates_key_without_clearing(self):
        """即使没清表，旧代际的条目也不得跨窗口命中。"""
        calls = self._patch_uncached()
        key = (_SYMBOL, "", "2024-06-20")

        qs.evaluate_symbol(_SYMBOL, as_of_date="2024-06-20")
        self.assertIn(key, qs._EVAL_CACHE)

        # 只换代、不清表（模拟「重置被漏掉但代际已推进」）
        qs._EVAL_CACHE_GENERATION += 1
        self.assertIn(key, qs._EVAL_CACHE, "本用例要验证的是：条目还在，但不再命中")

        qs.evaluate_symbol(_SYMBOL, as_of_date="2024-06-20")
        self.assertEqual(len(calls), 2, "旧代际条目必须被当成未命中")

    def test_two_windows_do_not_reuse_each_others_frames(self):
        """窗口 A 跑完、reset 之后跑窗口 B：B 的输入帧必须来自 B 自己的 K 线。"""
        frame_a = _frame("2023-01-02", "2024-06-28", base=10.0)
        frame_b = _frame("2024-01-02", "2025-06-30", base=100.0)
        records: list = []
        real_fetch = qs._fetch_daily_bars

        def spy(code, instrument_type=None, *, as_of_date=None):
            df = real_fetch(code, instrument_type, as_of_date=as_of_date)
            records.append(None if df is None else df.copy())
            return df

        patches = [
            mock.patch.object(qs, "_fetch_daily_bars", side_effect=spy),
            mock.patch.object(bar_store, "load_bars",
                              side_effect=[frame_a, frame_b]),
            mock.patch.object(bar_store, "is_fresh", return_value=True),
            mock.patch.object(qs, "_get_custom_weights", return_value=None),
            mock.patch("backend.engine.fund_flow.fund_flow_signal", return_value=None),
            mock.patch("backend.engine.fund_flow.etf_share_signal", return_value=None),
            *_forbid_network(),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

        # 窗口 A
        qs.evaluate_symbol(_SYMBOL, "stock", as_of_date="2024-06-28")
        self.assertEqual(len(records), 1)
        self.assertEqual(str(records[0]["date"].iloc[-1]), "2024-06-28")
        self.assertLess(float(records[0]["close"].iloc[-1]), 20.0)

        stats = qs.reset_runtime_caches()
        self.assertEqual(stats, {"bars": 1, "evals": 1})

        # 窗口 B：as_of 不同，且缓存已重置
        qs.evaluate_symbol(_SYMBOL, "stock", as_of_date="2025-06-30")

        self.assertEqual(len(records), 2)
        self.assertEqual(str(records[1]["date"].iloc[-1]), "2025-06-30")
        self.assertGreater(float(records[1]["close"].iloc[-1]), 90.0,
                           "第二次评估用的必须是窗口 B 的帧，而不是 A 的")
        self.assertNotEqual(float(records[0]["close"].iloc[-1]),
                            float(records[1]["close"].iloc[-1]))
        self.assertNotIn((_SYMBOL, "stock", "2024-06-28"), qs._EVAL_CACHE,
                         "上一窗口的评估条目不能留到下一窗口")
        self.assertIn((_SYMBOL, "stock", "2025-06-30"), qs._EVAL_CACHE)


class CachedPriceWindowTest(_CacheIsolationBase):
    """成交价读取也必须守窗口与 TTL（`_get_cached_price`）。"""

    def _put(self, frame, ts=None):
        qs._bars_cache[_SYMBOL] = (frame, time.time() if ts is None else ts)

    def test_exact_date_returns_that_days_price(self):
        frame = _frame("2024-06-03", "2024-06-28")
        self._put(frame)
        expected = float(frame[frame["date"] == "2024-06-12"].iloc[0]["close"])
        self.assertAlmostEqual(qs.get_close_price(_SYMBOL, "2024-06-12"), expected)

    def test_holiday_falls_back_to_previous_close(self):
        """区间内的非交易日（周末/节假日）仍沿用上一交易日价，这是有意兜底。"""
        frame = _frame("2024-06-03", "2024-06-28")
        self._put(frame)
        expected = float(frame[frame["date"] == "2024-06-07"].iloc[0]["close"])
        # 2024-06-08 是周六，帧内没有这一天，但仍在 [first, last] 内
        self.assertAlmostEqual(qs.get_close_price(_SYMBOL, "2024-06-08"), expected)

    def test_date_after_frame_end_returns_none(self):
        """帧末日早于请求日：不能拿末日价冒充未来（旧实现会返回 2024-06-28 的价）。"""
        frame = _frame("2024-06-03", "2024-06-28")
        self._put(frame)
        self.assertIsNone(qs.get_close_price(_SYMBOL, "2024-07-15"))
        self.assertIsNone(qs.get_open_price(_SYMBOL, "2024-07-15"))

    def test_expired_frame_returns_none(self):
        frame = _frame("2024-06-03", "2024-06-28")
        self._put(frame, ts=time.time() - qs._CACHE_TTL - 1)
        self.assertIsNone(qs.get_close_price(_SYMBOL, "2024-06-12"))

    def test_missing_price_column_returns_none(self):
        frame = _frame("2024-06-03", "2024-06-28").drop(columns=["open"])
        self._put(frame)
        self.assertIsNone(qs.get_open_price(_SYMBOL, "2024-06-12"))
        self.assertIsNotNone(qs.get_close_price(_SYMBOL, "2024-06-12"))

    def test_trade_date_alias_is_accepted(self):
        frame = _frame("2024-06-03", "2024-06-28").rename(columns={"date": "trade_date"})
        self._put(frame)
        expected = float(frame[frame["trade_date"] == "2024-06-12"].iloc[0]["close"])
        self.assertAlmostEqual(qs.get_close_price(_SYMBOL, "2024-06-12"), expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
