"""`risk.hold_mode_regimes`：进攻/中性档暂停个股离场。

背景（第 5 轮，2026-11-13）：离线快照 + 5600 元口径下，同一批买入只因为多了
「−8% 止损 / +20% 止盈」，15 段收益从 +6.71%/段 掉到 −0.92%/段；把「进攻/中性
档不生成离场信号、防御档照旧」打开后是 +8.06%/段、12/15 段更好，代价是回撤
从 10.46% 升到 12.60%。

契约：
  - 键缺失 / 空列表 → 空集，两条扫描路径**逐字节不变**（不查大盘、不加账本键）；
  - 认不出的档位名逐个 warning 后丢弃，绝不退化成「全档位都暂停」；
  - 取不到大盘档位 → 按不启用处理（判断不了就照常砍仓）；
  - 暂停时仍然扫描、仍然记账（`priced` 累加），只是不生成卖出信号。
"""
from __future__ import annotations

import unittest
from unittest import mock

from backend.engine.risk import RiskEngine, _parse_regime_set

BASE_RISK = {
    "max_position_pct": 0.2, "max_stocks": 5, "min_confidence": 0.65,
    "max_daily_loss_pct": 0.03, "stop_loss_pct": 0.08, "take_profit_pct": 0.2,
}


def _engine(**extra) -> RiskEngine:
    risk = dict(BASE_RISK)
    risk.update(extra)
    cfg = {"risk": risk,
           "matching": {"commission_rate": 0.0003, "commission_min": 5.0}}
    with mock.patch("backend.engine.risk.get_config", return_value=cfg):
        return RiskEngine()


def _sim_positions() -> list[dict]:
    # 成本 10 元、现价 8 元 → 触发 −8% 止损；另一只 +25% → 触发止盈。
    return [
        {"stock_code": "600000", "cost_price": 10.0, "count": 100,
         "instrument_type": "stock"},
        {"stock_code": "510300", "cost_price": 4.0, "count": 100,
         "instrument_type": "etf_broad"},
    ]


def _real_holdings() -> list[dict]:
    return [
        {"stock_code": "600000", "avg_cost": 10.0, "count": 100,
         "instrument_type": "stock"},
        {"stock_code": "510300", "avg_cost": 4.0, "count": 100,
         "instrument_type": "etf_broad"},
    ]


class ParseTest(unittest.TestCase):
    def test_missing_is_empty(self):
        self.assertEqual(_parse_regime_set(None), frozenset())

    def test_single_name(self):
        self.assertEqual(_parse_regime_set("进攻"), frozenset({"进攻"}))

    def test_multiple_separators(self):
        for raw in ("进攻,中性", "进攻，中性", "进攻、中性", "进攻/中性",
                    "进攻|中性", "进攻;中性", " 进攻 中性 "):
            self.assertEqual(_parse_regime_set(raw), frozenset({"进攻", "中性"}),
                             raw)

    def test_list_input(self):
        self.assertEqual(_parse_regime_set(["防御", " 未知 "]),
                         frozenset({"防御", "未知"}))

    def test_unknown_names_are_dropped_not_fatal(self):
        with self.assertLogs("backend.engine.risk", level="WARNING") as logs:
            picked = _parse_regime_set("进攻,牛市")
        self.assertEqual(picked, frozenset({"进攻"}))
        self.assertTrue(any("牛市" in line for line in logs.output))

    def test_all_unknown_ends_up_empty(self):
        with self.assertLogs("backend.engine.risk", level="WARNING"):
            self.assertEqual(_parse_regime_set("牛市,熊市"), frozenset())

    def test_wrong_type_disables_everything(self):
        with self.assertLogs("backend.engine.risk", level="WARNING"):
            self.assertEqual(_parse_regime_set(3), frozenset())

    def test_empty_string(self):
        self.assertEqual(_parse_regime_set("  "), frozenset())


class ActiveTest(unittest.TestCase):
    def test_empty_never_asks_market(self):
        eng = _engine(hold_mode_regimes=[])
        with mock.patch("backend.engine.market_regime.get_regime",
                        side_effect=AssertionError("不该查大盘")):
            self.assertFalse(eng.hold_mode_active())

    def test_matching_regime(self):
        eng = _engine(hold_mode_regimes=["进攻", "中性"])
        with mock.patch("backend.engine.market_regime.get_regime",
                        return_value={"regime": "中性"}):
            self.assertTrue(eng.hold_mode_active())

    def test_non_matching_regime(self):
        eng = _engine(hold_mode_regimes=["进攻"])
        with mock.patch("backend.engine.market_regime.get_regime",
                        return_value={"regime": "防御"}):
            self.assertFalse(eng.hold_mode_active())

    def test_market_unavailable_falls_back_to_disabled(self):
        eng = _engine(hold_mode_regimes=["进攻"])
        with mock.patch("backend.engine.market_regime.get_regime",
                        side_effect=RuntimeError("down")):
            self.assertFalse(eng.hold_mode_active())


class SimScanTest(unittest.TestCase):
    def _run(self, *, hold: bool):
        eng = _engine(hold_mode_regimes=["进攻"] if hold else [])
        prices = {"600000": 8.0, "510300": 5.0}
        with mock.patch("backend.engine.risk.storage.list_positions",
                        return_value=_sim_positions()), \
             mock.patch("backend.engine.risk.get_batch_prices",
                        return_value=prices), \
             mock.patch.object(eng, "hold_mode_active", return_value=hold):
            return eng.generate_stop_signals()

    def test_hold_mode_suppresses_orders_but_still_scans(self):
        eng = _engine(hold_mode_regimes=["进攻"])
        prices = {"600000": 8.0, "510300": 5.0}
        with mock.patch("backend.engine.risk.storage.list_positions",
                        return_value=_sim_positions()), \
             mock.patch("backend.engine.risk.get_batch_prices",
                        return_value=prices), \
             mock.patch.object(eng, "hold_mode_active", return_value=True):
            signals = eng.generate_stop_signals()
        self.assertEqual(signals, [])
        self.assertEqual(eng.stop_scan["priced"], 2)
        self.assertTrue(eng.stop_scan.get("hold_mode"))

    def test_without_hold_mode_both_rules_fire(self):
        eng = _engine(hold_mode_regimes=[])
        prices = {"600000": 8.0, "510300": 5.0}
        with mock.patch("backend.engine.risk.storage.list_positions",
                        return_value=_sim_positions()), \
             mock.patch("backend.engine.risk.get_batch_prices",
                        return_value=prices), \
             mock.patch.object(eng, "hold_mode_active", return_value=False):
            signals = eng.generate_stop_signals()
        self.assertEqual(len(signals), 2)
        self.assertNotIn("hold_mode", eng.stop_scan)
        reasons = " ".join(s.reasoning for s in signals)
        self.assertIn("止损触发", reasons)
        self.assertIn("止盈触发", reasons)


class RealScanTest(unittest.TestCase):
    def test_hold_mode_suppresses_orders_but_still_scans(self):
        eng = _engine(hold_mode_regimes=["中性"])
        prices = {"600000": 8.0, "510300": 5.0}
        with mock.patch("backend.engine.risk.get_batch_prices",
                        return_value=prices), \
             mock.patch.object(eng, "hold_mode_active", return_value=True):
            signals = eng.generate_stop_signals_real(_real_holdings())
        self.assertEqual(signals, [])
        self.assertEqual(eng.stop_scan["priced"], 2)
        self.assertTrue(eng.stop_scan.get("hold_mode"))

    def test_without_hold_mode_both_rules_fire(self):
        eng = _engine(hold_mode_regimes=[])
        prices = {"600000": 8.0, "510300": 5.0}
        with mock.patch("backend.engine.risk.get_batch_prices",
                        return_value=prices), \
             mock.patch.object(eng, "hold_mode_active", return_value=False):
            signals = eng.generate_stop_signals_real(_real_holdings())
        self.assertEqual(len(signals), 2)
        self.assertNotIn("hold_mode", eng.stop_scan)


if __name__ == "__main__":
    unittest.main()
