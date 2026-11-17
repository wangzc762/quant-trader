"""波动率倒数加权（position_sizing="inverse_vol"）的回归测试。

覆盖四件事：
1. 解析口径：默认 equal_cash、五个键的默认值、非法值 warning 后回落默认、
   cap < floor 时两者一起回默认；
2. 波动率口径：截至目标日（含）的年化样本标准差、未来 bar 不参与、窗口不够
   时返回 None、缓存帧优先、脏数据不硬编收益；
3. 权重口径：clamp / 归一化（平均权重 == 1.0）/ 缺波动率按 1.0 / 空 picks；
4. 接线：pending_buys 带 risk_weight（默认路径不带）、_execute_buy 把权重乘进
   仓位上限、metrics 只在 inverse_vol 时出现且键序固定。

所有数据访问都打桩（不连 Mongo、不读真实 K 线）；默认路径另外断言
orders/metrics 与改动前逐字节一致（pending_buys 的键集合、metrics 的键表）。
"""

from __future__ import annotations

import math
import statistics
import unittest
from contextlib import ExitStack
from datetime import date, timedelta
from unittest import mock

from backend.engine import backtest as bt
from backend.engine import qbot_strategies as qs

APP_CONFIG = {
    "risk": {"max_position_pct": 0.2, "max_stocks": 5,
             "stop_loss_pct": 0.08, "take_profit_pct": 0.2},
    "matching": {"commission_rate": 0.0003, "commission_min": 5.0,
                 "stamp_duty_rate": 0.001, "lot_size": 100},
}

BASE_CFG = {
    "start_date": "2026-01-05",
    "end_date": "2026-01-09",
    "initial_cash": 100_000,
    "top_n": 2,
    "universe": ["600001", "600002"],
    "market_regime": False,
    "risk_overrides": {"max_stocks": 5, "max_position_pct": 0.2,
                       "stop_loss_pct": 0.08, "take_profit_pct": 0.2},
}

# 默认 pending_buys 的键集合（改动前就是这样，默认路径必须一个不多一个不少）。
DEFAULT_ORDER_KEYS = {"code", "score", "eval_result", "eval_date",
                      "position_scale"}

# metrics 里 position_sizing 块的精确键序。
METRICS_KEYS = ["enabled", "lookback", "target", "floor", "cap",
                "weighted_buys"]


def _cfg(universe=None, top_n=2, **risk):
    """在 BASE_CFG 上覆写 universe/top_n 与 risk_overrides 的若干键。"""
    cfg = dict(BASE_CFG)
    if universe is not None:
        cfg["universe"] = list(universe)
    cfg["top_n"] = top_n
    overrides = dict(BASE_CFG["risk_overrides"])
    overrides.update(risk)
    cfg["risk_overrides"] = overrides
    return cfg


def _dates(count: int, start: date = date(2025, 11, 1)) -> list[str]:
    return [str(start + timedelta(days=i)) for i in range(count)]


def _expected_vol(closes: list[float]) -> float:
    """与 `_realized_vol` 同口径：close-to-close 样本标准差 × sqrt(252)。"""
    returns = [(closes[i] - closes[i - 1]) / closes[i - 1]
               for i in range(1, len(closes))]
    return statistics.stdev(returns) * math.sqrt(252)


class _FakeFrame:
    """`_realized_vol` 只需要 columns / len / 按列取值，不必是真 DataFrame。"""

    def __init__(self, dates=None, closes=None, *, columns=None, data=None):
        if columns is not None:
            self.columns = list(columns)
            self._data = {key: list(values) for key, values in data.items()}
            lengths = {len(values) for values in self._data.values()}
            self._len = lengths.pop() if lengths else 0
        else:
            self.columns = ["date", "close"]
            self._data = {"date": list(dates or []),
                          "close": list(closes or [])}
            self._len = len(self._data["date"])

    def __len__(self):
        return self._len

    def __getitem__(self, name):
        return self._data[name]


class PositionSizingEngineCase(unittest.TestCase):
    """共用打桩：不连 Mongo，不跑真实特征/行情/基准计算。"""

    def setUp(self):
        for patcher in (
            mock.patch.object(bt, "get_config", return_value=APP_CONFIG),
            mock.patch("backend.config.get_config", return_value=APP_CONFIG),
            mock.patch.object(bt.BacktestEngine, "_data_snapshot",
                              return_value=None),
            mock.patch("backend.engine.qbot_strategies.extract_features",
                       return_value=None),
            mock.patch("backend.engine.bar_store.load_bars",
                       return_value=None),
            mock.patch("backend.engine.bar_store._coll", return_value=None),
            # 每个用例都从「没有预取帧」开始：否则别的用例写进去的帧会串味。
            mock.patch.dict(qs._bars_cache, {}, clear=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _engine(self, **cfg_kwargs):
        return bt.BacktestEngine(_cfg(**cfg_kwargs))

    def _patches(self, scores, prices=None):
        """评分/开盘收盘价/行业分类全部打桩。"""
        stack = ExitStack()

        def fake_eval(code, instrument_type=None, *, as_of_date=None):
            return {"score": scores.get(code, 0.4), "signals": [],
                    "evaluable": True}

        stack.enter_context(mock.patch.object(
            bt, "evaluate_symbol", side_effect=fake_eval))
        by_code = dict(prices or {})

        def price_of(code, date_str):
            return by_code.get(code, 10.0)

        for name in ("get_open_price", "get_close_price"):
            stack.enter_context(mock.patch.object(
                qs, name, side_effect=price_of))
        stack.enter_context(mock.patch.object(
            bt.BacktestEngine, "_is_sector_etf", lambda self, code: False))
        return stack

    def _weights(self, vols, codes=("600001", "600002", "600003"),
                 date_str="2026-01-05", **risk):
        """用一张 code→vol 的表驱动 `_inverse_vol_weights`（不碰 K 线）。"""
        eng = self._engine(**risk)
        picks = [(code, 0.7, {}) for code in codes]
        with mock.patch.object(
                bt.BacktestEngine, "_realized_vol",
                lambda self, code, d, lookback: vols.get(code)):
            return eng, eng._inverse_vol_weights(picks, date_str)

    def _metrics(self, eng, rows=None):
        eng.nav_curve = list(rows) if rows is not None else [
            {"date": "2026-01-05", "nav": 1.0, "total_assets": 100_000.0,
             "daily_return": 0.0, "cash": 100_000.0},
        ]
        with mock.patch.object(bt.BacktestEngine, "_benchmark_metrics",
                               return_value={}):
            return eng._calc_metrics()

    def _result(self, eng, status="done"):
        with mock.patch.object(bt.BacktestEngine, "_benchmark_metrics",
                               return_value={}):
            return eng._build_result(status)["metrics"]


class PositionSizingParseTest(PositionSizingEngineCase):
    """五个 risk_overrides 键的解析口径与默认值。"""

    def test_defaults_are_equal_cash_and_silent(self):
        with mock.patch.object(bt, "logger") as fake_logger:
            eng = self._engine()
        fake_logger.warning.assert_not_called()
        self.assertEqual(eng.position_sizing, "equal_cash")
        self.assertEqual(eng.vol_lookback_days, 20)
        self.assertAlmostEqual(eng.vol_target, 0.25)
        self.assertAlmostEqual(eng.vol_weight_floor, 0.5)
        self.assertAlmostEqual(eng.vol_weight_cap, 1.5)
        self.assertEqual(eng.weighted_buys, 0)
        self.assertNotIn("position_sizing", self._result(eng))

    def test_valid_config_is_read_verbatim(self):
        eng = self._engine(position_sizing="inverse_vol",
                           vol_lookback_days=30, vol_target=0.4,
                           vol_weight_floor=0.6, vol_weight_cap=2.0)
        self.assertEqual(eng.position_sizing, "inverse_vol")
        self.assertEqual(eng.vol_lookback_days, 30)
        self.assertAlmostEqual(eng.vol_target, 0.4)
        self.assertAlmostEqual(eng.vol_weight_floor, 0.6)
        self.assertAlmostEqual(eng.vol_weight_cap, 2.0)

    def test_mode_is_stripped_but_not_lowercased(self):
        self.assertEqual(
            self._engine(position_sizing="  inverse_vol  ").position_sizing,
            "inverse_vol")
        with self.assertLogs("backend.engine.backtest", level="WARNING"):
            eng = self._engine(position_sizing="Inverse_Vol")
        self.assertEqual(eng.position_sizing, "equal_cash")

    def test_invalid_mode_warns_exactly_once_and_falls_back(self):
        for value in ("vol", "inver_vol", "", 1, True, ["inverse_vol"]):
            with self.subTest(value=value):
                with self.assertLogs("backend.engine.backtest",
                                     level="WARNING") as logs:
                    eng = self._engine(position_sizing=value)
                self.assertEqual(eng.position_sizing, "equal_cash")
                self.assertEqual(
                    sum("position_sizing" in line for line in logs.output), 1,
                    "未知取值只该 warning 一次")

    def test_valid_lookback_forms(self):
        for value, expected in ((2, 2), (20, 20), (30.0, 30), ("15", 15),
                                (250, 250)):
            with self.subTest(value=value):
                eng = self._engine(vol_lookback_days=value)
                self.assertEqual(eng.vol_lookback_days, expected)

    def test_invalid_lookback_warns_and_falls_back(self):
        for value in (0, 1, -5, True, 2.5, "abc", float("nan"),
                      float("inf"), [20]):
            with self.subTest(value=value):
                with self.assertLogs("backend.engine.backtest",
                                     level="WARNING") as logs:
                    eng = self._engine(vol_lookback_days=value)
                self.assertEqual(eng.vol_lookback_days, 20)
                self.assertTrue(any("vol_lookback_days" in line
                                    for line in logs.output))

    def test_invalid_vol_target_falls_back(self):
        for value in (0, -0.1, "abc", True, float("nan"), float("inf")):
            with self.subTest(value=value):
                with self.assertLogs("backend.engine.backtest",
                                     level="WARNING") as logs:
                    eng = self._engine(vol_target=value)
                self.assertAlmostEqual(eng.vol_target, 0.25)
                self.assertTrue(any("vol_target" in line
                                    for line in logs.output))

    def test_invalid_floor_and_cap_fall_back(self):
        for value in (0, -1, "abc", True, float("nan")):
            with self.subTest(key="floor", value=value):
                with self.assertLogs("backend.engine.backtest",
                                     level="WARNING"):
                    eng = self._engine(vol_weight_floor=value)
                self.assertAlmostEqual(eng.vol_weight_floor, 0.5)
                self.assertAlmostEqual(eng.vol_weight_cap, 1.5)
            with self.subTest(key="cap", value=value):
                with self.assertLogs("backend.engine.backtest",
                                     level="WARNING"):
                    eng = self._engine(vol_weight_cap=value)
                self.assertAlmostEqual(eng.vol_weight_floor, 0.5)
                self.assertAlmostEqual(eng.vol_weight_cap, 1.5)

    def test_floor_above_cap_resets_cap_first(self):
        # floor 合法（1.2）、cap 写小（1.0）：cap 回落默认 1.5，floor 保留 ——
        # 一个键写错不该顺手抹掉另一个合法值。
        with self.assertLogs("backend.engine.backtest",
                             level="WARNING") as logs:
            eng = self._engine(vol_weight_floor=1.2, vol_weight_cap=1.0)
        self.assertAlmostEqual(eng.vol_weight_floor, 1.2)
        self.assertAlmostEqual(eng.vol_weight_cap, 1.5)
        self.assertTrue(any("vol_weight_cap" in line
                            for line in logs.output))

    def test_floor_above_default_cap_resets_both(self):
        # floor=2.0 连默认 cap 1.5 都压不住：两个一起回默认，保证 cap >= floor。
        with self.assertLogs("backend.engine.backtest",
                             level="WARNING") as logs:
            eng = self._engine(vol_weight_floor=2.0, vol_weight_cap=1.0)
        self.assertAlmostEqual(eng.vol_weight_floor, 0.5)
        self.assertAlmostEqual(eng.vol_weight_cap, 1.5)
        self.assertTrue(any("vol_weight_floor" in line
                            for line in logs.output))

    def test_all_five_keys_are_registered(self):
        for key in ("position_sizing", "vol_lookback_days", "vol_target",
                    "vol_weight_floor", "vol_weight_cap"):
            self.assertIn(key, bt._KNOWN_RISK_OVERRIDES)
        # 注册生效：合法取值不该再触发「未识别键」那条 warning。
        with mock.patch.object(bt, "logger") as fake_logger:
            bt.BacktestEngine(_cfg(position_sizing="inverse_vol",
                                   vol_lookback_days=30, vol_target=0.3,
                                   vol_weight_floor=0.5,
                                   vol_weight_cap=2.0))
        fake_logger.warning.assert_not_called()

    def test_unknown_mode_behaves_like_equal_cash(self):
        with self.assertLogs("backend.engine.backtest", level="WARNING"):
            eng = self._engine(position_sizing="vol_weighted",
                               universe=["600001", "600002"])
        with self._patches({"600001": 0.7, "600002": 0.65}):
            eng._simulate_day("2026-01-05")
        self.assertTrue(eng.pending_buys)
        for order in eng.pending_buys:
            self.assertEqual(set(order), DEFAULT_ORDER_KEYS,
                             "回落后必须走老路径，不能带 risk_weight")
        self.assertEqual(eng.weighted_buys, 0)
        self.assertNotIn("position_sizing", self._result(eng))


class PositionSizingVolTest(PositionSizingEngineCase):
    """`_realized_vol` 的窗口/前视/年化口径。"""

    def _vol(self, frame, target, lookback=20, code="600001"):
        eng = self._engine()
        with mock.patch("backend.engine.bar_store.load_bars",
                        return_value=frame):
            return eng._realized_vol(code, target, lookback)

    def test_matches_sample_stdev_times_sqrt_252(self):
        dates = _dates(21)
        closes = [10.0, 10.2, 10.1, 10.4, 10.3, 10.6, 10.5, 10.8, 10.7,
                  11.0, 10.9, 11.2, 11.1, 11.4, 11.3, 11.6, 11.5, 11.8,
                  11.7, 12.0, 11.9]
        vol = self._vol(_FakeFrame(dates, closes), dates[-1])
        self.assertAlmostEqual(vol, _expected_vol(closes), places=9)

    def test_future_bars_are_ignored(self):
        dates = _dates(25)
        closes = [10.0 + i * 0.1 for i in range(21)]
        future = closes + [1000.0, 1.0, 500.0, 2.0]
        target = dates[20]
        vol = self._vol(_FakeFrame(dates, future), target)
        self.assertAlmostEqual(vol, _expected_vol(closes), places=9)

    def test_only_the_last_lookback_returns_matter(self):
        dates = _dates(26)
        old = [1.0, 100.0, 1.0, 100.0, 1.0]
        window = [10.0 + i * 0.1 for i in range(21)]
        vol = self._vol(_FakeFrame(dates, old + window), dates[-1])
        self.assertAlmostEqual(vol, _expected_vol(window), places=9)

    def test_unsorted_frame_is_sorted_by_date(self):
        dates = _dates(21)
        closes = [10.0 + (i % 7) * 0.2 for i in range(21)]
        ordered = self._vol(_FakeFrame(dates, closes), dates[-1])
        shuffled = list(range(len(dates)))
        shuffled = shuffled[::2] + shuffled[1::2]
        rev = self._vol(_FakeFrame([dates[i] for i in shuffled],
                                   [closes[i] for i in shuffled]), dates[-1])
        self.assertAlmostEqual(rev, ordered, places=9)

    def test_requires_lookback_plus_one_closes(self):
        dates = _dates(20)
        closes = [10.0 + i * 0.1 for i in range(20)]
        self.assertIsNone(self._vol(_FakeFrame(dates, closes), dates[-1]))
        # 再加一根就够 20 个收益。
        dates21 = _dates(21)
        closes21 = [10.0 + i * 0.1 for i in range(21)]
        self.assertIsNotNone(
            self._vol(_FakeFrame(dates21, closes21), dates21[-1]))

    def test_returns_none_on_missing_or_empty_data(self):
        dates = _dates(21)
        closes = [10.0 + i * 0.1 for i in range(21)]
        self.assertIsNone(self._vol(None, dates[-1]))
        self.assertIsNone(self._vol(_FakeFrame([], []), dates[-1]))
        # 没有 close 列 / 没有日期列：无法计算，返回 None 而不是猜。
        self.assertIsNone(self._vol(
            _FakeFrame(columns=["date", "open"],
                       data={"date": dates, "open": closes}), dates[-1]))
        self.assertIsNone(self._vol(
            _FakeFrame(columns=["open", "close"],
                       data={"open": dates, "close": closes}), dates[-1]))

    def test_nonpositive_closes_are_skipped(self):
        dates = _dates(21)
        closes = [10.0 + i * 0.1 for i in range(21)]
        dirty = list(closes)
        dirty[5] = 0.0
        # 21 根里被丢掉一根 → 只剩 20 根有效收盘，凑不齐 20 个收益。
        self.assertIsNone(self._vol(_FakeFrame(dates, dirty), dates[-1]))
        self.assertIsNone(self._vol(_FakeFrame(dates, ["abc"] * 21),
                                    dates[-1]))

    def test_trade_date_column_is_accepted(self):
        dates = _dates(21)
        closes = [10.0 + i * 0.1 for i in range(21)]
        frame = _FakeFrame(columns=["trade_date", "close"],
                           data={"trade_date": dates, "close": closes})
        self.assertAlmostEqual(self._vol(frame, dates[-1]),
                               _expected_vol(closes), places=9)

    def test_cached_frame_is_preferred_over_loader(self):
        dates = _dates(21)
        closes = [10.0 + i * 0.1 for i in range(21)]
        frame = _FakeFrame(dates, closes)
        with mock.patch.dict(qs._bars_cache,
                             {"600001": (frame, 0.0)}, clear=True):
            with mock.patch("backend.engine.bar_store.load_bars") as loader:
                vol = self._engine()._realized_vol(
                    "600001", dates[-1], 20)
        loader.assert_not_called()
        self.assertAlmostEqual(vol, _expected_vol(closes), places=9)

    def test_code_suffix_is_normalised_before_lookup(self):
        dates = _dates(21)
        closes = [10.0 + i * 0.1 for i in range(21)]
        with mock.patch("backend.engine.bar_store.load_bars",
                        return_value=_FakeFrame(dates, closes)) as loader:
            self._engine()._realized_vol("600001.SH", dates[-1], 20)
        loader.assert_called_once_with("600001")

    def test_bad_lookback_arguments_return_none(self):
        eng = self._engine()
        dates = _dates(21)
        closes = [10.0 + i * 0.1 for i in range(21)]
        frame = _FakeFrame(dates, closes)
        for lookback in (True, 1, 0, -20, 2.0, "20"):
            with self.subTest(lookback=lookback):
                with mock.patch("backend.engine.bar_store.load_bars",
                                return_value=frame):
                    self.assertIsNone(
                        eng._realized_vol("600001", dates[-1], lookback))

    def test_bad_date_returns_none(self):
        dates = _dates(21)
        closes = [10.0 + i * 0.1 for i in range(21)]
        frame = _FakeFrame(dates, closes)
        for value in (None, "", "None", "nan"):
            with self.subTest(date=value):
                self.assertIsNone(self._vol(frame, value))


class PositionSizingWeightTest(PositionSizingEngineCase):
    """`_inverse_vol_weights`：clamp、归一化、缺数据按 1.0。"""

    def test_clamp_then_normalise(self):
        # raw = clamp(0.25 / vol, 0.5, 1.5)：0.5→0.5（floor）、0.25→1.0、
        # 0.001→1.5（cap）；均值 1.0，归一化后原样。
        eng, weights = self._weights(
            {"600001": 0.5, "600002": 0.25, "600003": 0.001})
        self.assertAlmostEqual(weights[0], 0.5)
        self.assertAlmostEqual(weights[1], 1.0)
        self.assertAlmostEqual(weights[2], 1.5)
        self.assertAlmostEqual(sum(weights) / len(weights), 1.0)
        self.assertEqual(eng.weighted_buys, 0)  # 计数发生在入队，不在算权重

    def test_normalisation_keeps_average_weight_at_one(self):
        vols = {"600001": 0.1, "600002": 0.2}
        eng, weights = self._weights(vols, codes=("600001", "600002"))
        # raw = clamp(2.5→1.5, 1.25→1.25)；均值 1.375。
        self.assertAlmostEqual(weights[0], 1.5 / 1.375)
        self.assertAlmostEqual(weights[1], 1.25 / 1.375)
        self.assertAlmostEqual(sum(weights) / len(weights), 1.0)

    def test_missing_vol_uses_raw_one(self):
        # 缺波动率 → raw 1.0；另一只也恰好 1.0 时均值 1.0，权重原样 1.0。
        _, weights = self._weights({"600001": None, "600002": 0.25},
                                   codes=("600001", "600002"))
        self.assertEqual(weights, [1.0, 1.0])
        # 若别的票 raw 偏离 1.0，归一化会同时缩放两者 —— 但缺失的那只
        # 始终按「平均仓位」参与，不会被当成满仓/空仓。
        _, mixed = self._weights({"600001": None, "600002": 0.125},
                                 codes=("600001", "600002"))
        raw = [1.0, 1.5]
        mean = sum(raw) / 2
        self.assertAlmostEqual(mixed[0], 1.0 / mean)
        self.assertAlmostEqual(mixed[1], 1.5 / mean)
        self.assertAlmostEqual(sum(mixed) / 2, 1.0)

    def test_zero_negative_and_nan_vol_are_treated_as_missing(self):
        _, weights = self._weights(
            {"600001": 0.0, "600002": -0.3, "600003": float("nan")})
        self.assertEqual(weights, [1.0, 1.0, 1.0])

    def test_all_vols_equal_gives_all_ones(self):
        _, weights = self._weights(
            {"600001": 0.3, "600002": 0.3, "600003": 0.3})
        for weight in weights:
            self.assertAlmostEqual(weight, 1.0)

    def test_empty_picks_returns_empty(self):
        _, weights = self._weights({}, codes=())
        self.assertEqual(weights, [])

    def test_floor_and_cap_come_from_config(self):
        _, weights = self._weights(
            {"600001": 1000.0, "600002": 0.0001, "600003": 0.25},
            vol_weight_floor=0.25, vol_weight_cap=4.0)
        # raw = [0.25, 4.0, 1.0]，均值 1.75。
        self.assertAlmostEqual(weights[0], 0.25 / 1.75)
        self.assertAlmostEqual(weights[1], 4.0 / 1.75)
        self.assertAlmostEqual(weights[2], 1.0 / 1.75)
        self.assertAlmostEqual(sum(weights) / 3, 1.0)

    def test_lookback_is_passed_to_vol_helper(self):
        eng = self._engine(vol_lookback_days=33)
        picks = [("600001", 0.7, {})]
        with mock.patch.object(
                bt.BacktestEngine, "_realized_vol",
                return_value=0.25) as helper:
            eng._inverse_vol_weights(picks, "2026-01-05")
        helper.assert_called_once_with("600001", "2026-01-05", 33)


class PositionSizingBuyTest(PositionSizingEngineCase):
    """risk_weight 进入 `_execute_buy` 的仓位上限，且只乘一次。"""

    def test_default_weight_keeps_old_quantity(self):
        eng = self._engine()
        eng._execute_buy("600001", 10.0, "2026-01-05", 0.9)
        self.assertEqual(eng.positions["600001"]["quantity"], 2000)
        eng2 = self._engine()
        eng2._execute_buy("600001", 10.0, "2026-01-05", 0.9,
                          risk_weight=1.0)
        self.assertEqual(eng2.positions["600001"]["quantity"], 2000)

    def test_half_weight_halves_the_cap(self):
        eng = self._engine()
        eng._execute_buy("600001", 10.0, "2026-01-05", 0.9,
                         risk_weight=0.5)
        self.assertEqual(eng.positions["600001"]["quantity"], 1000)

    def test_weight_multiplies_once_together_with_position_scale(self):
        eng = self._engine()
        eng._execute_buy("600001", 10.0, "2026-01-05", 0.9,
                         position_scale=0.5, risk_weight=0.5)
        # 2000 股 × 0.5 × 0.5 = 500；重复相乘会变成 250（或 125）。
        self.assertEqual(eng.positions["600001"]["quantity"], 500)

    def test_weight_can_shrink_below_one_lot(self):
        eng = self._engine()
        eng._execute_buy("600001", 10.0, "2026-01-05", 0.9,
                         risk_weight=0.04)
        self.assertNotIn("600001", eng.positions)
        self.assertEqual(eng.lot_size_skips, 1)

    def test_enqueue_writes_weight_and_counts_weighted_buys(self):
        eng = self._engine(position_sizing="inverse_vol",
                           universe=["600001", "600002"], top_n=2)
        vols = {"600001": 0.125, "600002": 0.5}  # raw 1.5 / 0.5，均值 1.0
        with self._patches({"600001": 0.7, "600002": 0.65}), \
                mock.patch.object(bt.BacktestEngine, "_realized_vol",
                                  lambda self, code, d, lookback:
                                  vols.get(code)):
            eng._simulate_day("2026-01-05")
        self.assertEqual(len(eng.pending_buys), 2)
        weights = {b["code"]: b["risk_weight"] for b in eng.pending_buys}
        self.assertAlmostEqual(weights["600001"], 1.5)
        self.assertAlmostEqual(weights["600002"], 0.5)
        self.assertEqual(eng.weighted_buys, 2)
        # 老键仍在，position_scale 的口径不被加权改写。
        for order in eng.pending_buys:
            self.assertEqual(set(order), DEFAULT_ORDER_KEYS | {"risk_weight"})
            self.assertEqual(order["position_scale"], 1.0)

    def test_pending_weight_reaches_execution(self):
        eng = self._engine(position_sizing="inverse_vol",
                           universe=["600001", "600002"], top_n=2)
        vols = {"600001": 0.125, "600002": 0.5}
        with self._patches({"600001": 0.7, "600002": 0.65}), \
                mock.patch.object(bt.BacktestEngine, "_realized_vol",
                                  lambda self, code, d, lookback:
                                  vols.get(code)):
            eng._simulate_day("2026-01-05")
            eng._simulate_day("2026-01-06")
        # 100000 × 0.2 × 1.5 / 10 = 3000 股（权重从决策日随队列带过来）。
        self.assertEqual(eng.positions["600001"]["quantity"], 3000)

    def test_weighted_buys_stays_zero_when_all_weights_are_one(self):
        eng = self._engine(position_sizing="inverse_vol",
                           universe=["600001", "600002"], top_n=2)
        with self._patches({"600001": 0.7, "600002": 0.65}), \
                mock.patch.object(bt.BacktestEngine, "_realized_vol",
                                  lambda self, code, d, lookback: 0.25):
            eng._simulate_day("2026-01-05")
        self.assertEqual([b["risk_weight"] for b in eng.pending_buys],
                         [1.0, 1.0])
        self.assertEqual(eng.weighted_buys, 0)

    def test_equal_cash_orders_have_no_risk_weight(self):
        eng = self._engine()
        with self._patches({"600001": 0.7, "600002": 0.65}):
            eng._simulate_day("2026-01-05")
        self.assertTrue(eng.pending_buys)
        for order in eng.pending_buys:
            self.assertEqual(set(order), DEFAULT_ORDER_KEYS)
            self.assertNotIn("risk_weight", order)
        self.assertEqual(eng.weighted_buys, 0)


class PositionSizingMetricsTest(PositionSizingEngineCase):
    """metrics["position_sizing"] 的出现条件、键序与两条路径的一致性。"""

    def test_absent_when_disabled(self):
        eng = self._engine()
        self.assertNotIn("position_sizing", self._metrics(eng))
        self.assertNotIn("position_sizing", self._result(eng, "done"))
        self.assertNotIn("position_sizing", self._result(eng, "error"))

    def test_present_with_exact_key_order_when_enabled(self):
        eng = self._engine(position_sizing="inverse_vol",
                           vol_lookback_days=30, vol_target=0.4,
                           vol_weight_floor=0.6, vol_weight_cap=2.0)
        eng.weighted_buys = 7
        block = self._metrics(eng)["position_sizing"]
        self.assertEqual(list(block.keys()), METRICS_KEYS)
        self.assertIs(block["enabled"], True)
        self.assertEqual(block["lookback"], 30)
        self.assertAlmostEqual(block["target"], 0.4)
        self.assertAlmostEqual(block["floor"], 0.6)
        self.assertAlmostEqual(block["cap"], 2.0)
        self.assertEqual(block["weighted_buys"], 7)

    def test_error_path_carries_the_same_block(self):
        eng = self._engine(position_sizing="inverse_vol")
        eng.weighted_buys = 4
        metrics = self._result(eng, "error")
        self.assertIn("position_sizing", metrics)
        block = metrics["position_sizing"]
        self.assertEqual(list(block.keys()), METRICS_KEYS)
        self.assertEqual(block["weighted_buys"], 4)
        self.assertEqual(block["lookback"], 20)
        self.assertAlmostEqual(block["target"], 0.25)

    def test_done_path_uses_calc_metrics_block(self):
        eng = self._engine(position_sizing="inverse_vol")
        eng.weighted_buys = 2
        metrics = self._result(eng, "done")
        self.assertEqual(list(metrics["position_sizing"].keys()), METRICS_KEYS)
        self.assertEqual(metrics["position_sizing"]["weighted_buys"], 2)

    def test_counts_weighted_buys_after_a_real_day(self):
        eng = self._engine(position_sizing="inverse_vol",
                           universe=["600001", "600002"], top_n=2)
        vols = {"600001": 0.125, "600002": 0.5}
        with self._patches({"600001": 0.7, "600002": 0.65}), \
                mock.patch.object(bt.BacktestEngine, "_realized_vol",
                                  lambda self, code, d, lookback:
                                  vols.get(code)):
            eng._simulate_day("2026-01-05")
        block = self._metrics(eng)["position_sizing"]
        self.assertEqual(block["weighted_buys"], 2)


if __name__ == "__main__":
    unittest.main()
