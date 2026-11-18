"""`selection_rank="lowvol"`（20 日低波动排序）与 `trailing_volatility` 的单测。

口径（与 `backend/engine/backtest.py` / `backend/engine/qbot_strategies.py` 对应）：

- `trailing_volatility(code, date_str, days=20)` = 窗口内 `days` 个日收益率的
  **样本**标准差（`ddof=1`），单位是「每交易日」、**不年化**；只取
  `date <= date_str` 的 K 线（防前视），不足 `days + 1` 根返回 None；
- `lowvol` 只改「过线之后怎么排」：按 `(20日波动率, code)` **升序**，取不到
  波动率（None / bool / 非数 / 非有限）的候选沉到队尾但**不剔除**；买入线
  （`score >= 0.6`）一个字没改；
- `score` 默认口径必须与改动前逐值一致（逐字节不变）。

排序不跑 `_simulate_day`（那需要一整套行情/评分场景，脆且与排序无关），直接测
抽出来的模块级纯函数 `_rank_candidates`。全部打桩：不连 Mongo、不联网、不读全局
配置。写法与 `backend/tests/test_backtest_rel_rank.py` 保持一致。
"""
from __future__ import annotations

import math
import random
import statistics
import time
import unittest
from unittest import mock

import pandas as pd

from backend.engine import backtest as bt
from backend.engine import qbot_strategies as qs

# 引擎初始化会读全局配置（risk/matching）。打桩掉，避免测试去读 config.yaml、
# 更避免 get_db() 去连 MongoDB。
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
    "universe": ["600519", "000858", "601318"],
    "risk_overrides": {"max_stocks": 5, "max_position_pct": 0.2},
}


def _bars(closes, start="2026-01-01"):
    """按连续自然日造一帧：`date` 是 YYYY-MM-DD 字符串，`close` 是给定序列。"""
    dates = pd.date_range(start, periods=len(closes), freq="D").strftime("%Y-%m-%d")
    return pd.DataFrame({"date": list(dates), "close": list(closes)})


class LowvolRankTrailingVolatilityTest(unittest.TestCase):
    """`trailing_volatility`：只读、只回看、坏数据一律 None。"""

    CODE = "600519"
    # 19 个 0 收益 + 1 个 10% 收益：均值 0.005，样本方差 0.0005，
    # 样本标准差 = sqrt(0.0005)。手算见 test_known_series_matches_hand_math。
    FLAT_THEN_JUMP = [100.0] * 20 + [110.0]
    EXPECTED = math.sqrt(0.0005)

    def setUp(self):
        qs._bars_cache.pop(self.CODE, None)

    def tearDown(self):
        qs._bars_cache.pop(self.CODE, None)

    def _cache(self, df):
        qs._bars_cache[self.CODE] = (df, time.time())
        return df

    def test_known_series_matches_hand_math(self):
        """21 根已知收盘价：19 个 0 收益 + 一个 0.1。

        mean = 0.1 / 20 = 0.005
        SS = 19 * 0.005² + (0.1 - 0.005)² = 0.000475 + 0.009025 = 0.0095
        var = 0.0095 / (20 - 1) = 0.0005  →  std = sqrt(0.0005) ≈ 0.0223606798
        """
        df = self._cache(_bars(self.FLAT_THEN_JUMP))
        got = qs.trailing_volatility(self.CODE, df["date"].iloc[-1])
        self.assertIsInstance(got, float)
        self.assertAlmostEqual(got, self.EXPECTED, places=12)
        # 独立对拍：stdlib 的 statistics.stdev 也是 ddof=1，且不经过 numpy。
        self.assertAlmostEqual(
            got, statistics.stdev([0.0] * 19 + [0.1]), places=12)
        # 单位是「每交易日」：绝不能是年化值（×sqrt(252) 后约 0.355）。
        self.assertLess(got, 0.05, "返回值不能年化")

    def test_twenty_bars_is_not_enough(self):
        """20 根只能构成 19 个日收益，低于 20 日窗口 → None。"""
        df = self._cache(_bars([100.0] * 20))
        self.assertIsNone(qs.trailing_volatility(self.CODE, df["date"].iloc[-1]))

    def test_rows_after_date_are_ignored(self):
        """date_str 之后接上暴涨暴跌：若混进未来数据，波动率会大幅变化。"""
        clean_df = self._cache(_bars(self.FLAT_THEN_JUMP))
        clean = qs.trailing_volatility(self.CODE, clean_df["date"].iloc[-1])
        df = self._cache(_bars(self.FLAT_THEN_JUMP + [1.0, 500.0, 3.0, 900.0]))
        got = qs.trailing_volatility(self.CODE, df["date"].iloc[20])
        self.assertAlmostEqual(got, self.EXPECTED, places=12)
        self.assertAlmostEqual(got, clean, places=12,
                               msg="date_str 之后的 K 线一根都不能进窗口")

    def test_no_lookahead_when_future_rows_change(self):
        """同一只票、同一 date_str：改掉之后的行，结果必须逐位不变。"""
        df = self._cache(_bars(self.FLAT_THEN_JUMP + [1.0] * 5))
        target = df["date"].iloc[20]
        before = qs.trailing_volatility(self.CODE, target)
        df.loc[21:, "close"] = [500.0, 600.0, 700.0, 800.0, 900.0]
        after = qs.trailing_volatility(self.CODE, target)
        self.assertEqual(before, after)
        self.assertAlmostEqual(after, self.EXPECTED, places=12)

    def test_unsorted_rows_use_date_order(self):
        """行序倒着存：必须按 date 排完再算，不能拿文件行序当时间序。"""
        df = _bars(self.FLAT_THEN_JUMP)
        shuffled = df.iloc[list(reversed(range(len(df))))].reset_index(drop=True)
        self._cache(shuffled)
        self.assertAlmostEqual(
            qs.trailing_volatility(self.CODE, "2026-01-21"),
            self.EXPECTED, places=12)

    def test_unsorted_matches_sorted_on_longer_frame(self):
        """26 行乱序（含未来行）与顺序帧结果一致，且未来行不参与。"""
        closes = [100.0, 101.0, 99.0, 102.0, 98.0] * 4 + [110.0, 1.0, 2.0,
                                                          3.0, 4.0, 5.0]
        self.assertEqual(len(closes), 26)
        ordered = self._cache(_bars(closes))
        expected = qs.trailing_volatility(self.CODE, "2026-01-21")
        self.assertIsNotNone(expected)
        mixed = ordered.iloc[[3, 0, 21, 5, 20, 1, 2, 24, 4, 6, 7, 8, 9, 10,
                               11, 12, 13, 14, 15, 16, 17, 18, 19, 22, 23, 25]]
        mixed = mixed.reset_index(drop=True)
        self._cache(mixed)
        self.assertAlmostEqual(
            qs.trailing_volatility(self.CODE, "2026-01-21"),
            expected, places=12)

    def test_invalid_days_returns_none(self):
        """0 / 负数 / bool（True 是 int 的子类）/ 非 int（2.5）一律 None。"""
        df = self._cache(_bars(self.FLAT_THEN_JUMP))
        target = df["date"].iloc[-1]
        for days in (0, -1, True, False, 2.5):
            with self.subTest(days=days):
                self.assertIsNone(
                    qs.trailing_volatility(self.CODE, target, days))

    def test_missing_close_column_returns_none(self):
        df = self._cache(pd.DataFrame({
            "date": pd.date_range("2026-01-01", periods=21).strftime("%Y-%m-%d"),
            "open": [10.0] * 21,
        }))
        self.assertIsNone(qs.trailing_volatility(self.CODE, "2026-01-21"))

    def test_non_numeric_close_returns_none(self):
        """整列转 float 时任何一个脏值都该让结果为 None，不能只用干净的端点。"""
        df = self._cache(pd.DataFrame({
            "date": pd.date_range("2026-01-01", periods=21).strftime("%Y-%m-%d"),
            "close": ["abc"] * 21,
        }))
        self.assertIsNone(qs.trailing_volatility(self.CODE, "2026-01-21"))

    def test_single_dirty_value_returns_none(self):
        closes = [100.0] * 20 + [110.0]
        closes[5] = "abc"
        self._cache(pd.DataFrame({
            "date": pd.date_range("2026-01-01", periods=21).strftime("%Y-%m-%d"),
            "close": closes,
        }))
        self.assertIsNone(qs.trailing_volatility(self.CODE, "2026-01-21"))

    def test_zero_denominator_returns_none(self):
        """前一日收盘为 0：日收益率是 inf，不能算出一个「很低」的波动率。"""
        closes = [0.0] + [10.0] * 20
        self._cache(_bars(closes))
        self.assertIsNone(qs.trailing_volatility(self.CODE, "2026-01-21"))

    def test_non_finite_close_returns_none(self):
        """端点 inf / 窗口中间 NaN 都不能静默变成数字。"""
        self._cache(_bars([100.0] * 20 + [float("inf")]))
        self.assertIsNone(qs.trailing_volatility(self.CODE, "2026-01-21"))
        middle_nan = [100.0] * 21
        middle_nan[10] = float("nan")
        self._cache(_bars(middle_nan))
        self.assertIsNone(qs.trailing_volatility(self.CODE, "2026-01-21"))

    def test_trade_date_column_is_accepted(self):
        df = _bars(self.FLAT_THEN_JUMP).rename(columns={"date": "trade_date"})
        self._cache(df)
        self.assertAlmostEqual(
            qs.trailing_volatility(self.CODE, "2026-01-21"),
            self.EXPECTED, places=12)

    def test_empty_or_missing_frame_returns_none(self):
        with mock.patch.object(qs.bar_store, "load_bars", return_value=None):
            self.assertIsNone(qs.trailing_volatility(self.CODE, "2026-01-21"))
        self._cache(_bars([]))
        self.assertIsNone(qs.trailing_volatility(self.CODE, "2026-01-21"))

    def test_load_bars_exception_returns_none(self):
        self.assertNotIn(self.CODE, qs._bars_cache)
        with mock.patch.object(qs.bar_store, "load_bars",
                               side_effect=RuntimeError("mongo down")):
            self.assertIsNone(qs.trailing_volatility(self.CODE, "2026-01-21"))

    def test_falls_back_to_load_bars_without_writing_cache(self):
        """缓存未命中 → 只读库；结果**不能**写回 `_bars_cache`。"""
        df = _bars(self.FLAT_THEN_JUMP)
        self.assertNotIn(self.CODE, qs._bars_cache)
        with mock.patch.object(qs.bar_store, "load_bars",
                               return_value=df) as load:
            got = qs.trailing_volatility(self.CODE, df["date"].iloc[-1])
        self.assertAlmostEqual(got, self.EXPECTED, places=12)
        load.assert_called_once_with(self.CODE)
        self.assertNotIn(self.CODE, qs._bars_cache,
                         "只读实验的临时帧不能留在共享缓存里影响后续窗口")


class LowvolRankCandidatesTest(unittest.TestCase):
    """`_rank_candidates(mode="lowvol")`：五种排序口径之一的纯函数级契约。"""

    DATE = "2026-01-05"

    @staticmethod
    def _cands(*pairs):
        return [(code, score, {"tag": code}) for code, score in pairs]

    def test_lowvol_orders_by_volatility_ascending(self):
        """低波动排前面，与技术分无关（0.70 的票可以排第一）。"""
        scores = self._cands(
            ("600519", 0.90), ("000858", 0.70), ("601318", 0.80))
        vols = {"600519": 0.045, "000858": 0.010, "601318": 0.025}
        with mock.patch.object(
                qs, "trailing_volatility",
                side_effect=lambda code, date_str, days: vols[code]) as tv:
            ranked = bt._rank_candidates(scores, "lowvol", self.DATE)
        self.assertEqual([c for c, _, _ in ranked],
                         ["000858", "601318", "600519"],
                         "排序必须完全由波动率决定（越低越前）")
        self.assertEqual([c for c, _, _ in scores],
                         ["600519", "000858", "601318"],
                         "_rank_candidates 不能原地改写入参")
        self.assertEqual([s for _, s, _ in ranked],
                         [0.70, 0.80, 0.90],
                         "score 本身不能被改写")
        self.assertEqual(tv.call_count, 3)
        for call in tv.call_args_list:
            self.assertEqual(call.args[1], self.DATE)
            self.assertEqual(call.args[2], 20, "固定 20 日窗口")

    def test_lowvol_ties_break_by_code_ascending(self):
        scores = self._cands(
            ("601318", 0.90), ("600519", 0.90), ("000858", 0.90))
        with mock.patch.object(qs, "trailing_volatility", return_value=0.02):
            ranked = bt._rank_candidates(scores, "lowvol", self.DATE)
        self.assertEqual([c for c, _, _ in ranked],
                         ["000858", "600519", "601318"])

    def test_lowvol_unavailable_volatility_sinks_but_is_not_dropped(self):
        """None / bool / 非数 / 非有限 → +inf 沉底；候选一只都不能少。"""
        scores = self._cands(
            ("601318", 0.95), ("600519", 0.90), ("000858", 0.85),
            ("600000", 0.80), ("000001", 0.75))
        vols = {
            "601318": None, "600519": True, "000858": float("nan"),
            "600000": float("inf"), "000001": "0.01",
        }
        with mock.patch.object(
                qs, "trailing_volatility",
                side_effect=lambda code, date_str, days: vols[code]):
            ranked = bt._rank_candidates(scores, "lowvol", self.DATE)
        self.assertEqual([c for c, _, _ in ranked],
                         ["000001", "000858", "600000", "600519", "601318"],
                         "取不到波动率的按 code 升序排在队尾")
        self.assertEqual(len(ranked), len(scores), "沉底不等于剔除")
        self.assertEqual({c for c, _, _ in ranked},
                         {c for c, _, _ in scores})

    def test_lowvol_all_missing_falls_back_to_code_order(self):
        scores = self._cands(
            ("601318", 0.90), ("000858", 0.90), ("600519", 0.90))
        with mock.patch.object(qs, "trailing_volatility", return_value=None):
            ranked = bt._rank_candidates(scores, "lowvol", self.DATE)
        self.assertEqual([c for c, _, _ in ranked],
                         ["000858", "600519", "601318"])

    def test_lowvol_mixed_none_and_ties(self):
        """有值按升序、平票按 code，取不到的整段沉底再按 code。"""
        scores = self._cands(
            ("600519", 0.90), ("000858", 0.80), ("601318", 0.70),
            ("600000", 0.60), ("000001", 0.99))
        vols = {"600519": 0.02, "000858": 0.02, "601318": None,
                "600000": 0.01, "000001": None}
        with mock.patch.object(
                qs, "trailing_volatility",
                side_effect=lambda code, date_str, days: vols[code]):
            ranked = bt._rank_candidates(scores, "lowvol", self.DATE)
        self.assertEqual([c for c, _, _ in ranked],
                         ["600000", "000858", "600519", "000001", "601318"])

    def test_lowvol_empty_candidates(self):
        with mock.patch.object(qs, "trailing_volatility") as tv:
            self.assertEqual(
                bt._rank_candidates([], "lowvol", self.DATE), [])
        tv.assert_not_called()

    def test_score_mode_unchanged(self):
        """默认口径逐值不变：`(-score, code)`，与「不加该模式」完全一致。"""
        scores = self._cands(
            ("600519", 0.70), ("000858", 0.90), ("601318", 0.90))
        ranked = bt._rank_candidates(scores, "score", self.DATE)
        self.assertEqual(ranked, sorted(scores, key=lambda x: (-x[1], x[0])))
        self.assertEqual(ranked, bt._rank_candidates(scores, "bogus", self.DATE))
        self.assertEqual([c for c, _, _ in ranked],
                         ["000858", "601318", "600519"],
                         "(-score, code)：同分按代码升序")

    def test_other_modes_still_work(self):
        """新增分支不能碰既有三种口径。"""
        scores = self._cands(
            ("600519", 0.70), ("000858", 0.90), ("601318", 0.90))
        self.assertEqual(
            [c for c, _, _ in bt._rank_candidates(
                scores, "reverse", self.DATE)],
            ["600519", "000858", "601318"])
        expected_random = sorted(
            scores,
            key=lambda x: (-random.Random(
                f"7:{self.DATE}:{x[0]}").random(), x[0]))
        self.assertEqual(
            bt._rank_candidates(scores, "random", self.DATE, 7),
            expected_random)


class LowvolRankConfigTest(unittest.TestCase):
    """引擎认 "lowvol"：它是纯排序旋钮，不带随机成分，默认仍是 score。"""

    def setUp(self):
        patcher = mock.patch.object(bt, "get_config", return_value=APP_CONFIG)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _engine(self, **overrides):
        cfg = dict(BASE_CFG)
        cfg["universe"] = list(BASE_CFG["universe"])
        cfg["risk_overrides"] = dict(BASE_CFG["risk_overrides"])
        cfg.update(overrides)
        return bt.BacktestEngine(cfg)

    def test_rank_literal_is_registered(self):
        self.assertIn("lowvol", bt._SELECTION_RANKS)
        for mode in ("score", "reverse", "random", "rel20"):
            with self.subTest(mode=mode):
                self.assertIn(mode, bt._SELECTION_RANKS,
                              "新增 lowvol 不能把既有口径挤掉")

    def test_engine_accepts_lowvol_and_ignores_seed(self):
        eng = self._engine(selection_rank="lowvol", selection_random_seed=7)
        self.assertEqual(eng.selection_rank, "lowvol")
        self.assertEqual(eng.selection_rank_requested, "lowvol")
        self.assertIsNone(eng.selection_random_seed,
                          "lowvol 没有随机成分，给了 seed 也不能生效")

    def test_engine_default_is_still_score(self):
        eng = self._engine()
        self.assertEqual(eng.selection_rank, "score")
        self.assertEqual(eng.selection_rank_requested, "score")
        self.assertIsNone(eng.selection_random_seed)

    def test_unknown_rank_still_falls_back_to_score(self):
        eng = self._engine(selection_rank="LOWVOL")
        self.assertEqual(eng.selection_rank, "score",
                         "不做大小写宽松匹配：大写按非法处理")
        self.assertEqual(eng.selection_rank_requested, "LOWVOL")


if __name__ == "__main__":
    unittest.main(verbosity=2)
