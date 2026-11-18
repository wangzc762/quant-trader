"""`selection_rank="rel20"`（20 日动量排序）与 `trailing_return` 的单测。

口径（与 `backend/engine/backtest.py` / `backend/engine/qbot_strategies.py` 对应）：
- `trailing_return(code, date_str, days=20)` = `close[-1] / close[-(days+1)] - 1`，
  只取 `date <= date_str` 的 K 线（防前视），不足 `days + 1` 根返回 None；
- `rel20` 只改「过线之后怎么排」：按 `(-20日动量, code)` 降序，取不到动量的候选
  沉底；买入线（`score >= 0.6`）一个字没改；
- `score` / `reverse` / `random` 三档行为必须与抽函数之前逐值一致。

排序不跑 `_simulate_day`（那需要一整套行情/评分场景，脆且与排序无关），直接测
抽出来的模块级纯函数 `_rank_candidates`。全部打桩：不连 Mongo、不联网、不读全局
配置。写法与 `backend/tests/test_backtest_random_selection.py` 保持一致。
"""
from __future__ import annotations

import random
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


class TrailingReturnTest(unittest.TestCase):
    """`trailing_return`：只读、只回看、坏数据一律 None。"""

    CODE = "600519"

    def setUp(self):
        qs._bars_cache.pop(self.CODE, None)

    def tearDown(self):
        qs._bars_cache.pop(self.CODE, None)

    def _cache(self, df):
        qs._bars_cache[self.CODE] = (df, time.time())
        return df

    def test_twenty_one_bars_returns_momentum(self):
        """21 根 → close[-1] / close[-21] - 1 = 12 / 10 - 1 = 0.2。"""
        df = self._cache(_bars([10.0] * 20 + [12.0]))
        self.assertAlmostEqual(
            qs.trailing_return(self.CODE, df["date"].iloc[-1]), 0.2, places=10)

    def test_twenty_bars_is_not_enough(self):
        """20 根只能构成 19 个区间，低于 20 日动量 → None。"""
        df = self._cache(_bars([10.0] * 20))
        self.assertIsNone(qs.trailing_return(self.CODE, df["date"].iloc[-1]))

    def test_rows_after_date_are_ignored(self):
        """date_str 之后暴涨到 100：若混进未来数据，收益会是 9.0 而不是 0.2。"""
        df = self._cache(_bars([10.0] * 20 + [12.0] + [100.0] * 5))
        got = qs.trailing_return(self.CODE, df["date"].iloc[20])
        self.assertAlmostEqual(got, 0.2, places=10,
                               msg="date_str 之后的 K 线一根都不能进窗口")

    def test_not_enough_rows_before_date_returns_none(self):
        """当日之前只有 11 根、之后还有 40 根 → 仍按不足处理，不能拿未来凑。"""
        df = self._cache(_bars([10.0] * 10 + [11.0] * 40))
        self.assertIsNone(qs.trailing_return(self.CODE, df["date"].iloc[10]))

    def test_unsorted_rows_use_date_order(self):
        """行序倒着存：必须按 date 排完再取窗口，不能拿文件行序当时间序。"""
        df = _bars([10.0] * 20 + [12.0])
        shuffled = df.iloc[list(reversed(range(len(df))))].reset_index(drop=True)
        self._cache(shuffled)
        self.assertAlmostEqual(
            qs.trailing_return(self.CODE, "2026-01-21"), 0.2, places=10)

    def test_non_numeric_close_returns_none(self):
        df = self._cache(pd.DataFrame({
            "date": pd.date_range("2026-01-01", periods=21).strftime("%Y-%m-%d"),
            "close": ["abc"] * 21,
        }))
        self.assertIsNone(qs.trailing_return(self.CODE, "2026-01-21"))

    def test_missing_close_column_returns_none(self):
        df = self._cache(pd.DataFrame({
            "date": pd.date_range("2026-01-01", periods=21).strftime("%Y-%m-%d"),
            "open": [10.0] * 21,
        }))
        self.assertIsNone(qs.trailing_return(self.CODE, "2026-01-21"))

    def test_non_positive_days_returns_none(self):
        """0 / 负数 / bool（True 是 int 的子类，但语义是笔误）一律 None。"""
        df = self._cache(_bars([10.0] * 20 + [12.0]))
        target = df["date"].iloc[-1]
        for days in (0, -1, 20 - 21, True):
            with self.subTest(days=days):
                self.assertIsNone(qs.trailing_return(self.CODE, target, days))

    def test_empty_or_missing_frame_returns_none(self):
        with mock.patch.object(qs.bar_store, "load_bars", return_value=None):
            self.assertIsNone(qs.trailing_return(self.CODE, "2026-01-21"))
        self._cache(_bars([]))
        self.assertIsNone(qs.trailing_return(self.CODE, "2026-01-21"))

    def test_load_bars_exception_returns_none(self):
        self.assertNotIn(self.CODE, qs._bars_cache)
        with mock.patch.object(qs.bar_store, "load_bars",
                               side_effect=RuntimeError("mongo down")):
            self.assertIsNone(qs.trailing_return(self.CODE, "2026-01-21"))

    def test_falls_back_to_load_bars_without_writing_cache(self):
        """缓存未命中 → 只读库；结果**不能**写回 `_bars_cache`。"""
        df = _bars([10.0] * 20 + [12.0])
        self.assertNotIn(self.CODE, qs._bars_cache)
        with mock.patch.object(qs.bar_store, "load_bars",
                               return_value=df) as load:
            got = qs.trailing_return(self.CODE, df["date"].iloc[-1])
        self.assertAlmostEqual(got, 0.2, places=10)
        load.assert_called_once_with(self.CODE)
        self.assertNotIn(self.CODE, qs._bars_cache,
                         "只读实验的临时帧不能留在共享缓存里影响后续窗口")


class RankCandidatesTest(unittest.TestCase):
    """`_rank_candidates`：四种排序口径的纯函数级契约。"""

    DATE = "2026-01-05"

    @staticmethod
    def _cands(*pairs):
        return [(code, score, {"tag": code}) for code, score in pairs]

    def test_rel20_orders_by_momentum_descending(self):
        scores = self._cands(
            ("600519", 0.90), ("000858", 0.70), ("601318", 0.80))
        returns = {"600519": 0.05, "000858": 0.30, "601318": -0.10}
        with mock.patch.object(
                qs, "trailing_return",
                side_effect=lambda code, date_str, days: returns[code]) as tr:
            ranked = bt._rank_candidates(scores, "rel20", self.DATE)
        self.assertEqual([c for c, _, _ in ranked],
                         ["000858", "600519", "601318"],
                         "排序必须完全由动量决定，与技术分无关（0.70 排第一）")
        self.assertEqual([c for c, _, _ in scores],
                         ["600519", "000858", "601318"],
                         "_rank_candidates 不能原地改写入参")
        self.assertEqual(tr.call_count, 3)
        for call in tr.call_args_list:
            self.assertEqual(call.args[1], self.DATE)
            self.assertEqual(call.args[2], 20, "固定 20 日窗口")

    def test_rel20_none_sinks_last_and_ties_break_by_code(self):
        """取不到动量的候选沉底；两个 None 之间按 code 升序（全序）。"""
        scores = self._cands(
            ("601318", 0.90), ("600519", 0.80), ("000858", 0.70))
        returns = {"600519": None, "000858": -0.25, "601318": None}
        with mock.patch.object(
                qs, "trailing_return",
                side_effect=lambda code, date_str, days: returns[code]):
            ranked = bt._rank_candidates(scores, "rel20", self.DATE)
        self.assertEqual([c for c, _, _ in ranked],
                         ["000858", "600519", "601318"])

    def test_rel20_all_none_falls_back_to_code_order(self):
        scores = self._cands(
            ("601318", 0.90), ("000858", 0.90), ("600519", 0.90))
        with mock.patch.object(qs, "trailing_return", return_value=None):
            ranked = bt._rank_candidates(scores, "rel20", self.DATE)
        self.assertEqual([c for c, _, _ in ranked],
                         ["000858", "600519", "601318"])

    def test_rel20_non_finite_return_sinks(self):
        """NaN/inf 不能进排序键（比较全为 False 会破坏全序）。"""
        scores = self._cands(("600519", 0.90), ("000858", 0.90))
        values = {"600519": -0.10, "000858": float("nan")}
        with mock.patch.object(
                qs, "trailing_return",
                side_effect=lambda code, date_str, days: values[code]):
            ranked = bt._rank_candidates(scores, "rel20", self.DATE)
        self.assertEqual([c for c, _, _ in ranked], ["600519", "000858"])

    def test_score_mode_unchanged(self):
        scores = self._cands(
            ("600519", 0.70), ("000858", 0.90), ("601318", 0.90))
        ranked = bt._rank_candidates(scores, "score", self.DATE, 7)
        self.assertEqual([c for c, _, _ in ranked],
                         ["000858", "601318", "600519"],
                         "(-score, code)：同分按代码升序")

    def test_reverse_mode_unchanged(self):
        scores = self._cands(
            ("600519", 0.70), ("000858", 0.90), ("601318", 0.90))
        ranked = bt._rank_candidates(scores, "reverse", self.DATE, 7)
        self.assertEqual([c for c, _, _ in ranked],
                         ["600519", "000858", "601318"],
                         "(score, code)：低分优先，同分按代码升序")

    def test_random_mode_matches_original_key_formula(self):
        """random 的键公式必须与抽函数之前一字不差。"""
        scores = self._cands(
            ("600519", 0.90), ("000858", 0.90), ("601318", 0.90))
        expected = sorted(
            scores,
            key=lambda x: (-random.Random(
                f"7:{self.DATE}:{x[0]}").random(), x[0]))
        ranked = bt._rank_candidates(scores, "random", self.DATE, 7)
        self.assertEqual(ranked, expected)
        # 与 test_backtest_random_selection 里的既有读数互证（seed=7）。
        self.assertEqual([c for c, _, _ in ranked],
                         ["600519", "000858", "601318"])

    def test_unknown_mode_falls_back_to_score(self):
        scores = self._cands(
            ("600519", 0.70), ("000858", 0.90), ("601318", 0.80))
        self.assertEqual(
            bt._rank_candidates(scores, "bogus", self.DATE),
            bt._rank_candidates(scores, "score", self.DATE))

    def test_empty_candidates(self):
        for mode in ("score", "reverse", "random", "rel20"):
            with self.subTest(mode=mode):
                self.assertEqual(
                    bt._rank_candidates([], mode, self.DATE, 7), [])


class Rel20ConfigTest(unittest.TestCase):
    """引擎与 regime_ab 脚本都认 "rel20"；它是纯排序旋钮，不带随机成分。"""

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
        # 追加式契约：新口径只能往末尾加，既有五个的字面量与顺序不能动
        # （配置里存的是字面量，历史 JSONL 的 config_label 也是）。
        self.assertEqual(
            bt._SELECTION_RANKS,
            ("score", "reverse", "random", "rel20", "lowvol", "volblend"))

    def test_engine_accepts_rel20_and_ignores_seed(self):
        eng = self._engine(selection_rank="rel20", selection_random_seed=7)
        self.assertEqual(eng.selection_rank, "rel20")
        self.assertEqual(eng.selection_rank_requested, "rel20")
        self.assertIsNone(eng.selection_random_seed,
                          "rel20 没有随机成分，给了 seed 也不能生效")

    def test_regime_ab_script_accepts_rel20(self):
        from backend.scripts import backtest_regime_ab as ab

        self.assertIn("rel20", ab.SELECTION_RANKS)
        cfg = ab.build_config(["600519"], "y2", "off",
                              selection_rank="rel20")
        self.assertEqual(cfg["selection_rank"], "rel20",
                         "顶层 config 必须显式落键，不靠引擎缺省")


if __name__ == "__main__":
    unittest.main(verbosity=2)
