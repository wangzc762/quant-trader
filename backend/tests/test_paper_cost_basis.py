"""持仓成本价必须含买入费用（摊薄成本），否则盈亏永远少算一截。

原来 `_fill_buy` 只把成交价写进 cost_price：买入佣金进了现金流出、却没进
成本，于是持仓盈亏、止损线、`daily_profit_loss` 全都比真实少了一个手续费。
小仓位（1 手）时佣金最低 5 元，相当于 0.5%~1% 的隐形收益，足以让「微利」
看起来成立。
"""

import unittest
from unittest import mock

from backend.engine import paper


class _StubStorage:
    def __init__(self, cash=100000.0, positions=None):
        self.cash = cash
        self.positions = positions or {}
        self.orders = []
        self.calls = []

    def save_order(self, order):
        self.orders.append(dict(order))
        return len(self.orders)

    def update_order_status(self, order_id, status):
        pass

    def get_account(self):
        return {"cash": self.cash}

    def update_cash(self, cash):
        self.cash = cash

    def get_position(self, code):
        return self.positions.get(code)

    def list_positions(self):
        return list(self.positions.values())

    def upsert_position(self, code, qty, avail, cost, buy_date):
        self.calls.append((code, qty, avail, cost, buy_date))
        self.positions[code] = {"stock_code": code, "quantity": qty, "available": avail,
                                "cost_price": cost, "buy_date": buy_date}


class CostBasisTest(unittest.TestCase):
    def setUp(self):
        self.st = _StubStorage()
        self.patcher = mock.patch.object(paper, "storage", self.st)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def _engine(self):
        eng = paper.PaperEngine.__new__(paper.PaperEngine)
        eng.commission_rate = 0.00025
        eng.commission_min = 5.0
        eng.slippage = 0.0
        return eng

    def test_new_position_cost_includes_commission(self):
        eng = self._engine()
        cost = eng._calc_cost("600519", 10.0, 1000, True)
        eng._fill_buy(signal_id=1, stock_code="600519", price=10.0,
                      quantity=1000, cost=cost)
        _, qty, _, avg, _ = self.st.calls[-1]
        self.assertEqual(qty, 1000)
        self.assertAlmostEqual(avg, cost["total_cost"] / 1000, places=6)
        self.assertGreater(avg, 10.0)

    def test_add_on_uses_weighted_total_cost(self):
        eng = self._engine()
        self.st.positions["600519"] = {"stock_code": "600519", "quantity": 1000,
                                       "available": 1000, "cost_price": 10.0,
                                       "buy_date": "2026-10-20"}
        cost = eng._calc_cost("600519", 12.0, 1000, True)
        eng._fill_buy(signal_id=2, stock_code="600519", price=12.0,
                      quantity=1000, cost=cost)
        _, qty, avail, avg, buy_date = self.st.calls[-1]
        expected = (10.0 * 1000 + cost["total_cost"]) / 2000
        self.assertEqual(qty, 2000)
        self.assertEqual(avail, 1000)
        self.assertAlmostEqual(avg, expected, places=6)
        self.assertNotEqual(buy_date, "2026-10-20")

    def test_cost_never_below_execution_price(self):
        eng = self._engine()
        cost = eng._calc_cost("510880", 3.0, 100, True)
        eng._fill_buy(signal_id=3, stock_code="510880", price=3.0,
                      quantity=100, cost=cost)
        self.assertGreaterEqual(self.st.calls[-1][3], 3.0)

    def test_sell_does_not_change_cost_basis(self):
        eng = self._engine()
        self.st.positions["510880"] = {"stock_code": "510880", "quantity": 1000,
                                       "available": 1000, "cost_price": 3.05,
                                       "buy_date": "2026-10-01"}
        cost = eng._calc_cost("510880", 3.2, 500, False)
        eng._fill_sell(signal_id=4, stock_code="510880", price=3.2, quantity=500,
                       cost=cost, pos=dict(self.st.positions["510880"]))
        _, qty, avail, avg, _ = self.st.calls[-1]
        self.assertEqual(qty, 500)
        self.assertEqual(avail, 500)
        self.assertAlmostEqual(avg, 3.05, places=6)


if __name__ == "__main__":
    unittest.main()
