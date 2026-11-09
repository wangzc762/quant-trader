"""按大盘档位暂停离场（`risk_overrides.hold_mode_regimes`）。

为什么值得单独一个开关：
- 第 36 轮的配对反事实（15 段、246 笔闭环）：把每笔卖出与「同一笔拿到段末」
  相比，离场合计 −1792 元（止损端多亏 815、止盈端少赚 609），15/15 段全负；
- 但「完全不设止损止盈」的 15 段读数只有均值 +4.33pp、dd 9.29→11.21，
  最差段 −15.46 —— 说明离场在下跌段仍有保险价值；
- 所以这个旋钮把「停不停」从全局二选一拆成「按大盘档位决定」：进攻段不杀、
  下跌段照杀，既保住上涨段的换手，又在下跌段留保险。

钉住的契约：
  - 默认关闭：不读档位、orders/nav_curve/metrics 与改动前逐字节一致；
  - 配置的档位里跳过止损/移动止损/止盈三条价格路径，时间型卖出照旧；
  - 盘中止损同样受暂停约束（否则「暂停」会被盘中路径绕过）；
  - 取档失败/格式异常一律**不暂停**（风控在信息缺失时照常执行）；
  - metrics 只在配置了档位时出现，键序 enabled/regimes/days。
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
    "initial_cash": 100_000, "top_n": 0,
    "universe": [],
    "risk_overrides": {
        "max_stocks": 5, "max_position_pct": 0.2,
        "stop_loss_pct": 0.08, "take_profit_pct": 0.2,
    },
}


def _cfg(**risk) -> dict:
    cfg = dict(BASE_CFG)
    cfg["risk_overrides"] = dict(BASE_CFG["risk_overrides"])
    cfg["risk_overrides"].update(risk)
    return cfg


class _EngineCase(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch.object(bt, "get_config", return_value=APP_CONFIG),
            mock.patch.object(bt.BacktestEngine, "_data_snapshot",
                              return_value=None),
            mock.patch("backend.engine.qbot_strategies.extract_features",
                       return_value=None),
            mock.patch("backend.engine.bar_store.load_bars", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _prices(self, close: dict, opens: dict | None = None):
        stack = ExitStack()
        opens = opens or {}
        stack.enter_context(mock.patch.object(
            qs, "get_close_price",
            side_effect=lambda code, date_str: close.get(date_str)))
        stack.enter_context(mock.patch.object(
            qs, "get_open_price",
            side_effect=lambda code, date_str: opens.get(date_str, close.get(date_str))))
        return stack

    def _holding(self, price: float = 10.0, **risk):
        eng = bt.BacktestEngine(_cfg(**risk))
        eng._execute_buy("600001", price, "2026-01-06", 0.9)
        return eng

    def _regime(self, name):
        """把档位查询钉死；name=None 表示取档失败。"""
        return mock.patch.object(
            bt.BacktestEngine, "_regime_as_of_day",
            side_effect=lambda date_str: None if name is None else {"regime": name})


class RegimeSetParseTest(unittest.TestCase):
    def test_none_is_empty(self):
        self.assertEqual(bt._parse_regime_set(None, "hold_mode_regimes"), frozenset())

    def test_string_with_mixed_separators(self):
        got = bt._parse_regime_set("进攻，中性、防御 / 未知", "x")
        self.assertEqual(got, frozenset({"进攻", "中性", "防御", "未知"}))

    def test_list_input(self):
        self.assertEqual(bt._parse_regime_set(["进攻", " 中性 "], "x"),
                         frozenset({"进攻", "中性"}))

    def test_unknown_word_is_dropped_with_warning(self):
        with self.assertLogs("backend.engine.backtest", level="WARNING") as logs:
            got = bt._parse_regime_set("进攻,牛市", "hold_mode_regimes")
        self.assertEqual(got, frozenset({"进攻"}))
        self.assertTrue(any("牛市" in line for line in logs.output))

    def test_wrong_type_is_off(self):
        with self.assertLogs("backend.engine.backtest", level="WARNING"):
            self.assertEqual(bt._parse_regime_set(1.5, "x"), frozenset())

    def test_empty_string_is_off(self):
        self.assertEqual(bt._parse_regime_set("  ", "x"), frozenset())


class HoldModeExitTest(_EngineCase):
    def test_stop_is_skipped_in_configured_regime(self):
        eng = self._holding(hold_mode_regimes="防御")
        with self._prices({"2026-01-07": 8.0}), self._regime("防御"):
            eng._simulate_day("2026-01-07")
        self.assertEqual(eng.pending_sells, [])
        self.assertEqual(eng.hold_mode_days, 1)

    def test_stop_fires_outside_configured_regime(self):
        eng = self._holding(hold_mode_regimes="防御")
        with self._prices({"2026-01-07": 8.0}), self._regime("进攻"):
            eng._simulate_day("2026-01-07")
        self.assertEqual(len(eng.pending_sells), 1)
        self.assertTrue(eng.pending_sells[0]["reason"].startswith("止损"))
        self.assertEqual(eng.hold_mode_days, 0)

    def test_take_profit_is_skipped_in_configured_regime(self):
        eng = self._holding(hold_mode_regimes="进攻,中性")
        with self._prices({"2026-01-07": 13.0}), self._regime("中性"):
            eng._simulate_day("2026-01-07")
        self.assertEqual(eng.pending_sells, [])

    def test_trailing_exit_is_skipped_too(self):
        eng = self._holding(hold_mode_regimes="中性",
                            trailing_stop_pct=0.10, trailing_give_back_pct=0.08)
        with self._prices({"2026-01-07": 11.5, "2026-01-08": 10.5}), \
                self._regime("中性"):
            eng._simulate_day("2026-01-07")
            eng._simulate_day("2026-01-08")
        self.assertEqual(eng.pending_sells, [])
        self.assertEqual(eng.trailing_exits, 0)

    def test_regime_failure_does_not_suppress(self):
        eng = self._holding(hold_mode_regimes="防御")
        with self._prices({"2026-01-07": 8.0}), self._regime(None):
            eng._simulate_day("2026-01-07")
        self.assertEqual(len(eng.pending_sells), 1)

    def test_disabled_never_asks_for_regime(self):
        eng = self._holding()
        with self._prices({"2026-01-07": 8.0}), \
                mock.patch.object(bt.BacktestEngine, "_regime_as_of_day") as spy:
            eng._simulate_day("2026-01-07")
        spy.assert_not_called()
        self.assertEqual(len(eng.pending_sells), 1)

    def test_days_counted_once_per_date(self):
        eng = self._holding(hold_mode_regimes="防御")
        eng._execute_buy("600002", 10.0, "2026-01-06", 0.9)
        with self._prices({"2026-01-07": 9.9}), self._regime("防御"):
            eng._simulate_day("2026-01-07")
        self.assertEqual(eng.hold_mode_days, 1)


class HoldModeIntradayTest(_EngineCase):
    def test_intraday_stop_is_suppressed(self):
        eng = self._holding(intraday_stops=True, hold_mode_regimes="防御")
        pos = eng.positions["600001"]
        with mock.patch("backend.engine.qbot_strategies.has_bar_on",
                        return_value=True), \
                mock.patch("backend.engine.qbot_strategies.get_open_price",
                           return_value=10.0), \
                mock.patch("backend.engine.qbot_strategies.get_high_price",
                           return_value=10.2), \
                mock.patch("backend.engine.qbot_strategies.get_low_price",
                           return_value=8.5), \
                self._regime("防御"):
            self.assertIsNone(eng._intraday_exit("600001", "2026-01-07", pos))

    def test_intraday_stop_fires_outside_configured_regime(self):
        eng = self._holding(intraday_stops=True, hold_mode_regimes="防御")
        pos = eng.positions["600001"]
        with mock.patch("backend.engine.qbot_strategies.has_bar_on",
                        return_value=True), \
                mock.patch("backend.engine.qbot_strategies.get_open_price",
                           return_value=10.0), \
                mock.patch("backend.engine.qbot_strategies.get_high_price",
                           return_value=10.2), \
                mock.patch("backend.engine.qbot_strategies.get_low_price",
                           return_value=8.5), \
                self._regime("进攻"):
            hit = eng._intraday_exit("600001", "2026-01-07", pos)
        self.assertIsNotNone(hit)
        self.assertTrue(hit[1].startswith("止损"))


class HoldModeMetricsTest(_EngineCase):
    def test_absent_when_disabled(self):
        eng = self._holding()
        metrics = eng._build_result({})
        self.assertNotIn("hold_mode", metrics["metrics"])

    def test_keys_and_order_when_enabled(self):
        eng = self._holding(hold_mode_regimes="进攻,防御")
        eng.hold_mode_days = 3
        block = eng._hold_mode_metrics()
        self.assertEqual(list(block), ["enabled", "regimes", "days"])
        self.assertEqual(block["regimes"], ["进攻", "防御"])
        self.assertEqual(block["days"], 3)


if __name__ == "__main__":
    unittest.main()
