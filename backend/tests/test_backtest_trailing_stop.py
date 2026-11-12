"""移动止损（`risk_overrides.trailing_stop_pct` + `trailing_give_back_pct`）。

为什么值得单独一个开关（不是又一个排序旋钮）：
- 第 28 轮的后验证据是**不对称**的 —— 止损卖出后标的继续跑输（ytd 20 日超额
  −6.19pp，止损砍对了），止盈卖出后 y3 还多涨 4.6~9.7pp（止盈砍早了）；
- 现在固定 +20% 止盈，等于在牛市里主动截断赢家，而亏损单几乎全落在 −8%。

这个开关的口径：盈利到 `trailing_stop_pct` 之后武装，之后「从持仓期最高价
回撤 `trailing_give_back_pct`」就排队卖出，**同时停用固定止盈**（否则 +20%
会先触发，等于没开）。硬止损 −8% 保持不变。

钉住的契约：
  - 默认关闭：持仓字典里没有 high_price、固定止盈照旧、metrics 无 trailing_stop 键；
  - 两个键必须同时合法，只给一个 → 关闭 + warning（不猜默认值）；
  - 峰值每根收盘更新，同一根 K 线「先创新高再回落」不会漏判；
  - 移动止损与硬止损同一天都满足时按硬止损记账（与既有「止损优先」一致）；
  - 盘中模型下同样停用盘中止盈，但盘中止损不受影响。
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


class _TrailingEngineCase(unittest.TestCase):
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
        """把每日收盘（和可选的开盘）价钉死；没给的日期返回 None。"""
        stack = ExitStack()
        opens = opens or {}
        stack.enter_context(mock.patch.object(
            qs, "get_close_price",
            side_effect=lambda code, date_str: close.get(date_str)))
        stack.enter_context(mock.patch.object(
            qs, "get_open_price",
            side_effect=lambda code, date_str: opens.get(date_str, close.get(date_str))))
        return stack

    def _holding(self, price: float = 10.0, qty_price: float | None = None, **risk):
        eng = bt.BacktestEngine(_cfg(**risk))
        eng._execute_buy("600001", qty_price or price, "2026-01-06", 0.9)
        return eng


class TrailingParseTest(_TrailingEngineCase):
    def test_both_keys_enable(self):
        eng = bt.BacktestEngine(
            _cfg(trailing_stop_pct=0.10, trailing_give_back_pct=0.08))
        self.assertEqual(eng.trailing_stop_pct, 0.10)
        self.assertEqual(eng.trailing_give_back_pct, 0.08)

    def test_only_one_key_disables_with_warning(self):
        with self.assertLogs("backend.engine.backtest", level="WARNING") as logs:
            eng = bt.BacktestEngine(_cfg(trailing_stop_pct=0.10))
        self.assertIsNone(eng.trailing_stop_pct)
        self.assertIsNone(eng.trailing_give_back_pct)
        self.assertTrue(any("同时给出" in line for line in logs.output))

    def test_invalid_values_disable(self):
        for value in (0, 1.0, -0.1, 1.5, "abc", True, float("nan")):
            with self.subTest(value=value):
                eng = bt.BacktestEngine(_cfg(
                    trailing_stop_pct=value, trailing_give_back_pct=0.08))
                self.assertIsNone(eng.trailing_stop_pct)
                self.assertIsNone(eng.trailing_give_back_pct)

    def test_fraction_parser_accepts_numeric_strings(self):
        self.assertEqual(bt._parse_fraction("0.12", "k"), 0.12)
        self.assertEqual(bt._parse_fraction(0.12, "k"), 0.12)
        self.assertIsNone(bt._parse_fraction(None, "k"))

    def test_default_off_keeps_positions_clean(self):
        eng = self._holding()
        self.assertIsNone(eng.trailing_stop_pct)
        self.assertNotIn("high_price", eng.positions["600001"])

    def test_on_records_high_price_at_cost(self):
        eng = self._holding(price=10.0, trailing_stop_pct=0.10,
                            trailing_give_back_pct=0.08)
        self.assertEqual(eng.positions["600001"]["high_price"], 10.0)


class TrailingTriggerTest(_TrailingEngineCase):
    def _eng(self, arm=0.10, give=0.08):
        return self._holding(price=10.0, trailing_stop_pct=arm,
                             trailing_give_back_pct=give)

    def test_not_armed_returns_none(self):
        eng = self._eng()
        pos = dict(eng.positions["600001"], high_price=10.9)   # +9% < 10%
        self.assertIsNone(eng._trailing_trigger(pos, 10.0))

    def test_armed_but_shallow_give_back_returns_none(self):
        eng = self._eng()
        pos = dict(eng.positions["600001"], high_price=11.5)   # +15%
        self.assertIsNone(eng._trailing_trigger(pos, 11.0))    # −4.3% < 8%

    def test_armed_and_deep_give_back_triggers(self):
        eng = self._eng()
        pos = dict(eng.positions["600001"], high_price=11.5)
        give = eng._trailing_trigger(pos, 10.5)                # −8.7%
        self.assertIsNotNone(give)
        self.assertAlmostEqual(give, (11.5 - 10.5) / 11.5, places=6)

    def test_disabled_always_returns_none(self):
        eng = self._holding()
        pos = dict(eng.positions["600001"], high_price=20.0)
        self.assertIsNone(eng._trailing_trigger(pos, 1.0))


class TrailingExitTest(_TrailingEngineCase):
    def test_peak_updates_and_deep_pullback_queues_sell(self):
        eng = self._holding(trailing_stop_pct=0.10, trailing_give_back_pct=0.08)
        with self._prices({"2026-01-07": 11.5, "2026-01-08": 10.5}):
            eng._simulate_day("2026-01-07")
            self.assertEqual(eng.positions["600001"]["high_price"], 11.5)
            self.assertEqual(eng.pending_sells, [])      # 只创新高，不卖
            eng._simulate_day("2026-01-08")
        self.assertEqual(len(eng.pending_sells), 1)
        reason = eng.pending_sells[0]["reason"]
        self.assertTrue(reason.startswith("移动止损"), reason)
        self.assertIn("回撤", reason)
        self.assertEqual(eng.trailing_exits, 1)

    def test_fixed_take_profit_is_suppressed(self):
        eng = self._holding(trailing_stop_pct=0.10, trailing_give_back_pct=0.08)
        with self._prices({"2026-01-07": 13.0}):
            eng._simulate_day("2026-01-07")
        self.assertEqual(eng.pending_sells, [])
        self.assertEqual(eng.positions["600001"]["high_price"], 13.0)

    def test_take_profit_still_fires_when_disabled(self):
        eng = self._holding()
        with self._prices({"2026-01-07": 13.0}):
            eng._simulate_day("2026-01-07")
        self.assertEqual(len(eng.pending_sells), 1)
        self.assertTrue(eng.pending_sells[0]["reason"].startswith("止盈"))

    def test_hard_stop_wins_over_trailing(self):
        eng = self._holding(trailing_stop_pct=0.10, trailing_give_back_pct=0.08)
        eng.positions["600001"]["high_price"] = 12.0    # 已武装
        with self._prices({"2026-01-07": 8.0}):          # 也跌破 −8% 硬止损
            eng._simulate_day("2026-01-07")
        self.assertEqual(len(eng.pending_sells), 1)
        self.assertTrue(eng.pending_sells[0]["reason"].startswith("止损"))
        self.assertEqual(eng.trailing_exits, 0)

    def test_sell_executes_at_next_open(self):
        eng = self._holding(trailing_stop_pct=0.10, trailing_give_back_pct=0.08)
        with self._prices({"2026-01-07": 11.5, "2026-01-08": 10.5},
                          opens={"2026-01-09": 10.4}):
            eng._simulate_day("2026-01-07")
            eng._simulate_day("2026-01-08")
            eng._simulate_day("2026-01-09")
        sells = [o for o in eng.orders if o["action"] == "卖出"]
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["price"], 10.4)
        self.assertNotIn("600001", eng.positions)


class TrailingIntradayTest(_TrailingEngineCase):
    def _eng(self):
        return self._holding(trailing_stop_pct=0.10, trailing_give_back_pct=0.08,
                             intraday_stops=True)

    def test_intraday_take_profit_is_skipped(self):
        eng = self._eng()
        with mock.patch("backend.engine.qbot_strategies.has_bar_on",
                        return_value=True), \
             mock.patch.object(qs, "get_open_price", return_value=10.2), \
             mock.patch.object(qs, "get_high_price", return_value=13.0), \
             mock.patch.object(qs, "get_low_price", return_value=10.1):
            self.assertIsNone(eng._intraday_exit("600001", "2026-01-07",
                                                 eng.positions["600001"]))

    def test_intraday_stop_still_fires(self):
        eng = self._eng()
        with mock.patch("backend.engine.qbot_strategies.has_bar_on",
                        return_value=True), \
             mock.patch.object(qs, "get_open_price", return_value=9.5), \
             mock.patch.object(qs, "get_high_price", return_value=9.6), \
             mock.patch.object(qs, "get_low_price", return_value=9.2):
            hit = eng._intraday_exit("600001", "2026-01-07",
                                     eng.positions["600001"])
        self.assertIsNotNone(hit)
        self.assertTrue(hit[1].startswith("止损"))


class TrailingMetricsTest(_TrailingEngineCase):
    def _metrics(self, eng):
        eng.nav_curve = [
            {"nav": 1.0, "total_assets": 100_000.0, "daily_return": 0.0},
            {"nav": 1.01, "total_assets": 101_000.0, "daily_return": 0.01},
        ]
        with mock.patch.object(bt.BacktestEngine, "_benchmark_metrics",
                               return_value={}):
            return eng._calc_metrics()

    def test_off_has_no_key(self):
        self.assertNotIn("trailing_stop", self._metrics(self._holding()))

    def test_on_exposes_settings_and_exits(self):
        eng = self._holding(trailing_stop_pct=0.10, trailing_give_back_pct=0.08)
        block = self._metrics(eng)["trailing_stop"]
        self.assertEqual(block, {"enabled": True, "stop_pct": 0.10,
                                 "give_back_pct": 0.08, "exits": 0})

    def test_exit_reason_bucket(self):
        eng = self._holding(trailing_stop_pct=0.10, trailing_give_back_pct=0.08)
        eng.orders.append({"action": "卖出",
                           "exit_reason": "移动止损 回撤8.7%（峰值 +15.0%）"})
        self.assertEqual(eng._count_exit_reasons().get("移动止损"), 1)


if __name__ == "__main__":
    unittest.main()
