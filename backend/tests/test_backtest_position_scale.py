"""常量仓位系数（`risk_overrides.position_scale`）。

用途：做「半仓 / 满仓」的纯仓位对照。它把每笔买入的仓位上限金额再乘一个
固定系数，**不动**评分、0.60 买入线、排序、top_n/配额与任何择时逻辑 ——
收益差异因此只能归因到仓位大小。

口径（钉死的契约）：
  - 默认 1.0 = 关闭：`engine.position_scale == 1.0`，metrics 里没有这个键，
    orders / nav_curve / metrics 与改动前逐字节一致；
  - 解析复用 `_parse_fraction`：(0, 1) 内的数值或数值字符串生效，缺省 / None /
    bool / 非数值 / 0 / >1 / NaN 一律回落 1.0（不抛错，回测是长任务）；
  - 它与大盘档位的动态系数**相乘**（0.5 × 0.5 = 0.25），只在选股出口乘一次；
    `_execute_buy` 只按收到的系数算仓位，绝不再乘第二遍（否则两次打折）；
  - 只有真正启用（!= 1.0）时 metrics 才挂 `position_scale`，done 与 error
    两条路径同条件，默认关闭时键表不变。
"""
from __future__ import annotations

import unittest
from contextlib import ExitStack
from unittest import mock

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
    "universe": ["600001"],
    "risk_overrides": {
        "max_stocks": 5, "max_position_pct": 0.2,
        "stop_loss_pct": 0.08, "take_profit_pct": 0.2,
    },
}

# 评分固定 0.9（过 0.6 买入线），一只票一天一条候选。
EVALUATION = {"score": 0.9, "evaluable": True}


def _cfg(market_regime: bool = False, **risk) -> dict:
    cfg = dict(BASE_CFG)
    cfg["market_regime"] = market_regime
    cfg["risk_overrides"] = dict(BASE_CFG["risk_overrides"])
    cfg["risk_overrides"].update(risk)
    return cfg


class _ScaleEngineCase(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch.object(bt, "get_config", return_value=APP_CONFIG),
            # 引擎初始化会查 Mongo 记一份数据快照；测试进程一次库都不碰。
            mock.patch.object(bt.BacktestEngine, "_data_snapshot",
                              return_value=None),
            # 成交后要抽技术特征喂 Umpire；本机没库，抽特征会卡在 Mongo 超时。
            mock.patch("backend.engine.qbot_strategies.extract_features",
                       return_value=None),
            mock.patch("backend.engine.bar_store.load_bars", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _prices(self, close: dict, opens: dict | None = None):
        """钉死每日收盘/开盘价，并把选股评分打桩成固定的 0.9。"""
        stack = ExitStack()
        opens = opens or {}
        stack.enter_context(mock.patch.object(
            qs, "get_close_price",
            side_effect=lambda code, date_str: close.get(date_str)))
        stack.enter_context(mock.patch.object(
            qs, "get_open_price",
            side_effect=lambda code, date_str: opens.get(date_str, close.get(date_str))))
        stack.enter_context(mock.patch.object(
            bt, "evaluate_symbol", side_effect=lambda *a, **k: dict(EVALUATION)))
        return stack

    def _metrics(self, eng) -> dict:
        """给一个两天的 nav_curve，算一遍 metrics（基准打桩，不碰库）。"""
        eng.nav_curve = [
            {"nav": 1.0, "total_assets": 100_000.0, "daily_return": 0.0},
            {"nav": 1.01, "total_assets": 101_000.0, "daily_return": 0.01},
        ]
        with mock.patch.object(bt.BacktestEngine, "_benchmark_metrics",
                               return_value={}):
            return eng._calc_metrics()


class PositionScaleParseTest(_ScaleEngineCase):
    def test_default_is_one_and_no_metrics_key(self):
        eng = bt.BacktestEngine(_cfg())
        self.assertEqual(eng.position_scale, 1.0)
        self.assertIsInstance(eng.position_scale, float)
        self.assertNotIn("position_scale", self._metrics(eng))

    def test_float_and_numeric_string_both_take_effect(self):
        for value in (0.5, "0.5", " 0.25 "):
            with self.subTest(value=value):
                eng = bt.BacktestEngine(_cfg(position_scale=value))
                self.assertAlmostEqual(eng.position_scale, float(value))
                self.assertIsInstance(eng.position_scale, float)

    def test_invalid_values_fall_back_to_one_without_metrics_key(self):
        for value in (0, 1.5, "abc", True, -0.1, float("nan"), None):
            with self.subTest(value=value):
                eng = bt.BacktestEngine(_cfg(position_scale=value))
                self.assertEqual(eng.position_scale, 1.0)
                self.assertIsInstance(eng.position_scale, float)
                self.assertNotIn("position_scale", self._metrics(eng))

    def test_enabled_metrics_is_float(self):
        eng = bt.BacktestEngine(_cfg(position_scale=0.5))
        metrics = self._metrics(eng)
        self.assertEqual(metrics["position_scale"], 0.5)
        self.assertIsInstance(metrics["position_scale"], float)

    def test_error_path_exposes_key_only_when_enabled(self):
        # error / 空曲线路径也要能看出这一格打了几折（与 done 同一条件）。
        on = bt.BacktestEngine(_cfg(position_scale=0.5))
        self.assertEqual(
            on._build_result("error", "boom")["metrics"]["position_scale"], 0.5)
        off = bt.BacktestEngine(_cfg())
        self.assertNotIn(
            "position_scale", off._build_result("error", "boom")["metrics"])


class PositionScaleSizingTest(_ScaleEngineCase):
    def _execute(self, **risk):
        """day1 收盘选股 → day2 开盘成交；价格钉死在 10 元。"""
        eng = bt.BacktestEngine(_cfg(**risk))
        with self._prices({"2026-01-05": 10.0, "2026-01-06": 10.0},
                          {"2026-01-06": 10.0}):
            eng._simulate_day("2026-01-05")
            self.assertEqual(len(eng.pending_buys), 1)
            queued_scale = eng.pending_buys[0]["position_scale"]
            eng._simulate_day("2026-01-06")
        return eng, queued_scale

    def test_half_scale_halves_quantity(self):
        # 100,000 × 20% = 20,000 元；10 元股价 → 满额 2,000 股，半仓 1,000 股。
        full, full_scale = self._execute()
        half, half_scale = self._execute(position_scale=0.5)
        self.assertEqual(full_scale, 1.0)
        self.assertEqual(half_scale, 0.5)
        self.assertEqual(full.positions["600001"]["quantity"], 2000)
        self.assertEqual(half.positions["600001"]["quantity"], 1000)
        self.assertEqual(len(half.orders), 1)
        self.assertEqual(half.orders[0]["quantity"], 1000)

    def test_string_value_reaches_execution(self):
        eng, _ = self._execute(position_scale="0.5")
        self.assertEqual(eng.positions["600001"]["quantity"], 1000)


class PositionScaleGateStackTest(_ScaleEngineCase):
    def test_gate_scale_multiplies_with_override(self):
        # 大盘闸门 0.5 × 常量 0.5 = 0.25：队列里是乘积，成交 500 股
        # （满额 2,000 股的四分之一）。若在 _execute_buy 二次相乘会变成 250 股。
        eng = bt.BacktestEngine(_cfg(position_scale=0.5, market_regime=True))
        regime = {"regime": "中性", "position_scale": 0.5, "allow_buy": True}
        with self._prices(
                {"2026-01-05": 10.0, "2026-01-06": 10.0},
                {"2026-01-06": 10.0}), \
             mock.patch.object(bt.BacktestEngine, "_regime_as_of_day",
                               return_value=dict(regime)):
            eng._simulate_day("2026-01-05")
            self.assertEqual(len(eng.pending_buys), 1)
            self.assertAlmostEqual(
                eng.pending_buys[0]["position_scale"], 0.25)
            eng._simulate_day("2026-01-06")
        self.assertEqual(eng.positions["600001"]["quantity"], 500)
        self.assertEqual(eng.orders[0]["quantity"], 500)


class PositionScaleNoDriftTest(_ScaleEngineCase):
    def _run(self, **risk):
        """跑 4 个交易日：day1 选股、day2 成交、day3-4 持仓波动。"""
        eng = bt.BacktestEngine(_cfg(**risk))
        close = {"2026-01-05": 10.0, "2026-01-06": 10.5,
                 "2026-01-07": 10.2, "2026-01-08": 10.4}
        opens = {"2026-01-06": 10.0, "2026-01-07": 10.4,
                 "2026-01-08": 10.1}
        with self._prices(close, opens):
            for day in ("2026-01-05", "2026-01-06",
                        "2026-01-07", "2026-01-08"):
                eng._simulate_day(day)
        return eng

    def test_closed_is_identical_to_not_passing(self):
        base = self._run()
        explicit = self._run(position_scale=1.0)
        self.assertEqual(base.orders, explicit.orders)
        self.assertEqual(base.nav_curve, explicit.nav_curve)
        self.assertEqual(self._metrics(base), self._metrics(explicit))
        self.assertNotIn("position_scale", self._metrics(base))
        self.assertEqual(len(base.orders), 1)
        self.assertEqual(base.positions["600001"]["quantity"], 2000)


if __name__ == "__main__":
    unittest.main()
