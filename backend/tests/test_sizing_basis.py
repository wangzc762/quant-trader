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


if __name__ == "__main__":
    unittest.main(verbosity=2)
