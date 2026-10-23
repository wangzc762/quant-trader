"""仓位口径：总资产里的持仓市值必须说明用的是哪一级价格。

2026-10-23 审计：`RiskEngine._calc_total_assets` 取不到现价就直接用 `cost_price`
当市值 —— 成本价冒充市价，仓位上限跟着偏大或偏小，而且没有任何提示。
更隐蔽的是它把 `510050.SH` 这种带后缀的代码传给按 6 位数字建键的批量接口：
一旦对不上，**所有**持仓都退到成本价，账面看起来却完全正常。
"""
import unittest
from unittest import mock

from backend.engine import risk
from backend.engine.risk import RiskEngine


def _pos(code, qty=1000, cost=10.0):
    return {"stock_code": code, "quantity": qty, "cost_price": cost}


class TotalAssetsBasisTest(unittest.TestCase):
    def _engine(self, positions, prices=None, closes=None):
        eng = RiskEngine()
        with mock.patch.object(risk.storage, "list_positions", return_value=positions), \
             mock.patch.object(risk, "get_batch_prices", return_value=prices or {}), \
             mock.patch.object(risk, "_last_settled_close",
                               side_effect=lambda c: (closes or {}).get(c)):
            total = eng._calc_total_assets(1000.0)
        return total, eng.total_assets_basis

    def test_quote_preferred(self):
        total, basis = self._engine([_pos("510050.SH")], prices={"510050": 12.0})
        self.assertAlmostEqual(total, 1000 + 1000 * 12.0)
        self.assertEqual(basis["quote"], ["510050"])

    def test_close_used_when_quote_missing(self):
        total, basis = self._engine([_pos("510050.SH")],
                                    closes={"510050": 13.0})
        self.assertAlmostEqual(total, 1000 + 1000 * 13.0)
        self.assertEqual(basis["close"], ["510050"])

    def test_cost_is_last_resort_and_is_announced(self):
        with self.assertLogs("backend.engine.risk", level="WARNING") as cm:
            total, basis = self._engine([_pos("510050.SH")])
        self.assertAlmostEqual(total, 1000 + 1000 * 10.0)
        self.assertEqual(basis["cost"], ["510050"])
        self.assertTrue(any("只能按成本价计" in m for m in cm.output))

    def test_suffixed_codes_are_normalized_before_batch(self):
        eng = RiskEngine()
        seen = {}

        def fake_prices(codes):
            seen["codes"] = list(codes)
            return {}

        with mock.patch.object(risk.storage, "list_positions",
                               return_value=[_pos("510050.SH"), _pos("600519.SS")]), \
             mock.patch.object(risk, "get_batch_prices", side_effect=fake_prices), \
             mock.patch.object(risk, "_last_settled_close", return_value=None):
            eng._calc_total_assets(0.0)
        self.assertEqual(sorted(seen["codes"]), ["510050", "600519"])

    def test_no_positions_is_pure_cash(self):
        total, basis = self._engine([])
        self.assertAlmostEqual(total, 1000.0)
        self.assertEqual(basis, {"quote": [], "close": [], "cost": []})


class ExistingPositionDeductionTest(unittest.TestCase):
    """已有持仓在仓位上限里怎么扣：市值扣减 + 单位一致。

    两个坑都在 `position_mode=atr` 与「加仓」路径上，平时配置（pct）不走到，
    一旦换配置就会下出 0 股或超仓的单。
    """

    def _engine(self, positions, total_assets=100000.0, cash=100000.0):
        eng = RiskEngine()
        eng.max_position_pct = 0.2
        patches = [
            mock.patch.object(risk.storage, "list_positions", return_value=positions),
            mock.patch.object(risk.storage, "get_account",
                              return_value={"cash": cash, "initial_cash": cash}),
            mock.patch.object(eng, "_calc_total_assets", return_value=total_assets),
            mock.patch.object(eng, "market_position_scale", return_value=1.0),
            mock.patch.object(eng, "_get_position",
                              side_effect=lambda c: positions[0] if positions else None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return eng

    def test_market_value_used_for_existing_position(self):
        """成本 8 元、现价 10 元的持仓，按市价 10000 占用扣，剩 10000 元 ≈ 1000 股。"""
        pos = _pos("510050", qty=1000, cost=8.0)
        eng = self._engine([pos], total_assets=100000.0)
        self.assertEqual(eng.calc_buy_quantity("510050", 10.0), 1000)

    def test_atr_path_subtracts_shares_not_amount(self):
        """ATR 路径：上限 2000 股（20% × 10 万 / 10 元），已持 1000 股 → 还能买 1000。"""
        pos = _pos("510050", qty=1000, cost=10.0)
        eng = self._engine([pos], total_assets=100000.0)
        eng.position_mode = "atr"
        eng.atr_risk_pct = 0.01
        with mock.patch("backend.engine.qbot_strategies.calc_atr", return_value=0.2):
            qty = eng.calc_buy_quantity("510050", 10.0, "etf_broad")
        # 风险预算 100000×0.01=1000 元 / ATR 0.2 = 5000 股 → 被单标的上限压到 1000
        self.assertEqual(qty, 1000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
