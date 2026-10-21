"""持仓定价的口径：取不到实时价时用哪一天的价。

事故背景（与 `4cb3fc5` 同一类）：`get_portfolio()` 原来的兜底是成本价 ——
现价取不到就把 `current_price` 设成 `cost_price`，浮盈显示 0、看上去「刚好
不赚不亏」，而 `record_daily_nav()` 正是用它算总资产并写进 `nav_records`，
写进去就再也改不回来（后面的 daily_return 都以它为基准）。
"""
import unittest
from unittest import mock

from backend.engine import portfolio as pf


class _Case(unittest.TestCase):
    def setUp(self):
        self.account = {"cash": 9000.0, "initial_cash": 10000.0}
        self.pos = [{"stock_code": "600519", "quantity": 100, "available": 100,
                     "cost_price": 10.0, "buy_date": "2026-10-01"}]
        self.patches = [
            mock.patch.object(pf.storage, "get_account", return_value=self.account),
            mock.patch.object(pf.storage, "list_positions", return_value=self.pos),
            mock.patch.object(pf.storage, "list_nav", return_value=[]),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()


class PortfolioPricingTest(_Case):
    def test_quote_is_used_when_available(self):
        with mock.patch.object(pf, "get_batch_quotes",
                               return_value={"600519": {"price": 12.0, "name": "贵州茅台"}}), \
                mock.patch.object(pf, "_last_settled_close", return_value=None):
            p = pf.get_portfolio()
        self.assertEqual(p.positions[0].price_source, "quote")
        self.assertEqual(p.positions[0].current_price, 12.0)
        self.assertEqual(p.stale_prices, [])
        self.assertEqual(p.unpriced, [])
        self.assertEqual(p.total_assets, 9000.0 + 1200.0)

    def test_falls_back_to_last_close_not_cost(self):
        with mock.patch.object(pf, "get_batch_quotes", return_value={}), \
                mock.patch.object(pf, "_last_settled_close", return_value=8.0):
            p = pf.get_portfolio()
        self.assertEqual(p.positions[0].price_source, "stale_close")
        self.assertEqual(p.positions[0].current_price, 8.0)
        self.assertEqual(p.positions[0].profit, -200.0)   # 不是 0
        self.assertEqual(p.stale_prices, ["600519"])
        self.assertEqual(p.unpriced, [])

    def test_cost_only_is_flagged(self):
        with mock.patch.object(pf, "get_batch_quotes", return_value={}), \
                mock.patch.object(pf, "_last_settled_close", return_value=None):
            p = pf.get_portfolio()
        self.assertEqual(p.positions[0].price_source, "cost")
        self.assertEqual(p.unpriced, ["600519"])
        self.assertEqual(p.stale_prices, ["600519"])

    def test_no_positions_is_clean(self):
        self.pos = []
        with mock.patch.object(pf.storage, "list_positions", return_value=[]), \
                mock.patch.object(pf, "get_batch_quotes", return_value={}):
            p = pf.get_portfolio()
        self.assertEqual(p.stale_prices, [])
        self.assertEqual(p.unpriced, [])


class RecordNavTest(_Case):
    def test_refuses_to_write_nav_with_cost_only_prices(self):
        with mock.patch.object(pf, "get_batch_quotes", return_value={}), \
                mock.patch.object(pf, "_last_settled_close", return_value=None), \
                mock.patch.object(pf.storage, "save_nav") as save:
            with self.assertRaises(RuntimeError) as ctx:
                pf.record_daily_nav()
        self.assertIn("600519", str(ctx.exception))
        save.assert_not_called()

    def test_writes_nav_with_stale_close_and_warns(self):
        with mock.patch.object(pf, "get_batch_quotes", return_value={}), \
                mock.patch.object(pf, "_last_settled_close", return_value=8.0), \
                mock.patch.object(pf.storage, "save_nav") as save, \
                self.assertLogs("backend.engine.portfolio", level="WARNING") as logs:
            pf.record_daily_nav()
        save.assert_called_once()
        self.assertTrue(any("估算价" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
