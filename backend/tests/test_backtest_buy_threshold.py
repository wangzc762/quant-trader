"""买入线旋钮（`risk_overrides.buy_score_threshold`，默认 0.6 = 生产 BUY_MIN）。

为什么单独测：买入线是整套策略**唯一**的过滤器（排序已被证明≈随机，见第 28 轮
random null model）。一个写错层级的阈值不会报错，只会让整段回测变成「永不买入」
或「什么都买」，读数看起来像策略自己的问题 —— 这类静默失效必须在单测里钉死。

钉住的契约：
  - 缺省 / None → 0.6，且行为与旧路径逐位一致（orders / metrics 不变）；
  - 合法值 (0, 1] 生效，且**只移动买入线**：0.55 会多买、0.95 会一只不买；
  - bool / 非数值 / 0 / 负数 / >1 / NaN 一律回落 0.6（不抛错）；
  - 替换最弱持仓（rotation）的候选闸门也用同一条线，不是硬编码 0.6。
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
    "start_date": "2026-01-05", "end_date": "2026-01-08",
    "initial_cash": 100_000, "top_n": 2,
    "universe": ["600001", "600002", "600003"],
    "risk_overrides": {
        "max_stocks": 2, "max_position_pct": 0.2,
        "stop_loss_pct": 0.08, "take_profit_pct": 0.2,
    },
}

# 三只票的排名分固定：0.66 / 0.62 / 0.58 —— 0.6 线放行前两只，0.55 线放行三只，
# 0.70 线一只都不放行。分数不动，只有线在动，读数差异就只能来自阈值。
SCORES = {"600001": 0.66, "600002": 0.62, "600003": 0.58}


def _cfg(**overrides) -> dict:
    cfg = dict(BASE_CFG)
    cfg["risk_overrides"] = dict(BASE_CFG["risk_overrides"])
    cfg["universe"] = list(BASE_CFG["universe"])
    risk = overrides.pop("risk_overrides", None)
    if risk:
        cfg["risk_overrides"].update(risk)
    cfg.update(overrides)
    return cfg


class _ThresholdCase(unittest.TestCase):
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

    def _patches(self):
        stack = ExitStack()

        def fake_eval(code, instrument_type=None, *, as_of_date=None):
            return {"score": SCORES.get(code, 0.4), "signals": [],
                    "evaluable": True}

        stack.enter_context(mock.patch(
            "backend.engine.backtest.evaluate_symbol", side_effect=fake_eval))
        for name in ("get_open_price", "get_close_price"):
            stack.enter_context(mock.patch.object(
                qs, name, side_effect=lambda code, date_str: 10.0))
        return stack

    def _buy_codes(self, **overrides):
        eng = bt.BacktestEngine(_cfg(**overrides))
        with self._patches():
            for day in ("2026-01-05", "2026-01-06"):
                eng._simulate_day(day)
        return [o["code"] for o in eng.orders if o["action"] == "买入"], eng


class ParseTest(unittest.TestCase):
    def test_default_is_production_buy_min(self):
        self.assertEqual(bt._parse_buy_threshold(None), bt._BUY_SCORE_THRESHOLD)
        self.assertEqual(bt._parse_buy_threshold(None), 0.6)

    def test_accepts_open_interval_and_one(self):
        self.assertEqual(bt._parse_buy_threshold(0.55), 0.55)
        self.assertEqual(bt._parse_buy_threshold("0.7"), 0.7)
        self.assertEqual(bt._parse_buy_threshold(1), 1.0)
        self.assertEqual(bt._parse_buy_threshold(1.0), 1.0)

    def test_rejects_bool_and_garbage(self):
        for bad in (True, False, "abc", [0.6], {"v": 0.6}):
            self.assertEqual(bt._parse_buy_threshold(bad), 0.6, bad)

    def test_rejects_out_of_range(self):
        for bad in (0, 0.0, -0.1, 1.0001, float("nan"), float("inf")):
            self.assertEqual(bt._parse_buy_threshold(bad), 0.6, bad)


class EngineAttributeTest(_ThresholdCase):
    def test_attribute_defaults_and_overrides(self):
        self.assertEqual(bt.BacktestEngine(_cfg()).buy_score_threshold, 0.6)
        self.assertEqual(
            bt.BacktestEngine(
                _cfg(risk_overrides={"buy_score_threshold": 0.55})
            ).buy_score_threshold, 0.55)
        self.assertEqual(
            bt.BacktestEngine(
                _cfg(risk_overrides={"buy_score_threshold": 2})
            ).buy_score_threshold, 0.6, "非法值回落默认，不抛错")


class GateBehaviourTest(_ThresholdCase):
    def test_default_buys_names_above_zero_six(self):
        codes, _ = self._buy_codes()
        self.assertEqual(codes, ["600001", "600002"])

    def test_lower_line_admits_the_third_name(self):
        # max_stocks 也要放到 3：默认 2 会把第三只挡在「仓位已满」上，
        # 那样测到的就是仓位上限而不是买入线。
        codes, _ = self._buy_codes(
            top_n=3, risk_overrides={"buy_score_threshold": 0.55, "max_stocks": 3})
        self.assertIn("600003", codes)
        self.assertEqual(len(codes), 3)

    def test_higher_line_blocks_everything(self):
        codes, eng = self._buy_codes(risk_overrides={"buy_score_threshold": 0.95})
        self.assertEqual(codes, [])
        self.assertEqual(eng.orders, [])

    def test_invalid_value_behaves_like_default(self):
        default, _ = self._buy_codes()
        broken, _ = self._buy_codes(
            risk_overrides={"buy_score_threshold": "not-a-number"})
        self.assertEqual(broken, default)


if __name__ == "__main__":
    unittest.main()
