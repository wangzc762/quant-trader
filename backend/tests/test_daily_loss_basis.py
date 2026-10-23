"""模拟盘单日亏损熔断的「今天」不能是今天自己。

`storage.list_nav()` 是 date DESC（新→旧）。收盘结算（15:15）之后库里已经有
今天的记录了，`_daily_loss_triggered` 拿 `nav_records[0]` 当「昨天」就已经是
今天 —— 熔断在这一天的剩余时间里恒等于「没亏」（差值为 0），看起来一切正常。

同一类错误在 `portfolio.get_portfolio` / `record_daily_nav` 里已经修过，唯独
风控这条路径漏了；而且它自己又拼了一遍「取不到现价就用成本价」的总资产，
和仓位上限那条三级取值的路径分叉。
"""

import datetime
import unittest
from unittest import mock

from backend.engine import portfolio, risk
from backend.engine.risk import RiskEngine


class _DailyLossCase(unittest.TestCase):
    def setUp(self):
        self.eng = RiskEngine()
        self.eng.max_daily_loss_pct = 0.03

        self.account = {"cash": 5000.0, "initial_cash": 10000.0}
        self.positions = [{"stock_code": "510880.SH", "quantity": 500, "cost_price": 10.0}]

    def _patch(self, nav, close=10.0, prices=None):
        stack = [
            mock.patch.object(risk.storage, "get_account", return_value=self.account),
            mock.patch.object(risk.storage, "list_positions", return_value=self.positions),
            mock.patch.object(risk, "get_batch_prices", return_value=prices or {}),
            mock.patch.object(risk, "_last_settled_close", return_value=close),
            mock.patch.object(portfolio.storage, "list_nav", return_value=nav),
        ]
        for p in stack:
            p.start()
            self.addCleanup(p.stop)


class DailyLossBaselineTest(_DailyLossCase):
    def test_todays_record_is_not_the_baseline(self):
        """今天已经结算过（10000）、昨天是 10400：应按昨天算，触发熔断。"""
        today = datetime.date.today().isoformat()
        nav = [
            {"date": today, "total_assets": 10000.0},
            {"date": "2000-01-01", "total_assets": 10400.0},
        ]
        self._patch(nav)
        self.assertTrue(self.eng._daily_loss_triggered())

    def test_no_history_does_not_trigger(self):
        self._patch([])
        self.assertFalse(self.eng._daily_loss_triggered())

    def test_flat_day_does_not_trigger(self):
        self._patch([{"date": "2000-01-01", "total_assets": 10000.0}])
        self.assertFalse(self.eng._daily_loss_triggered())

    def test_missing_initial_cash_is_skipped(self):
        self.account = {"cash": 0.0, "initial_cash": 0.0}
        self._patch([{"date": "2000-01-01", "total_assets": 10000.0}])
        self.assertFalse(self.eng._daily_loss_triggered())


class PriorNavTotalTest(unittest.TestCase):
    def test_returns_initial_when_only_today_exists(self):
        today = datetime.date.today().isoformat()
        with mock.patch.object(portfolio.storage, "list_nav",
                               return_value=[{"date": today, "total_assets": 9000.0}]):
            self.assertEqual(portfolio.prior_nav_total(10000.0), 10000.0)

    def test_skips_today_and_returns_previous(self):
        today = datetime.date.today().isoformat()
        nav = [{"date": today, "total_assets": 9000.0},
               {"date": "2000-01-01", "total_assets": 10500.0}]
        with mock.patch.object(portfolio.storage, "list_nav", return_value=nav):
            self.assertEqual(portfolio.prior_nav_total(10000.0), 10500.0)

    def test_no_records_returns_initial(self):
        with mock.patch.object(portfolio.storage, "list_nav", return_value=[]):
            self.assertEqual(portfolio.prior_nav_total(10000.0), 10000.0)


class TotalAssetsBasisTest(_DailyLossCase):
    def test_close_price_basis_when_no_quote(self):
        """没有实时价时用定稿收盘算市值，并记为 close 口径（不是成本价）。"""
        self._patch([], close=8.0, prices={})
        total = self.eng._calc_total_assets(5000.0)
        self.assertAlmostEqual(total, 5000.0 + 500 * 8.0)
        self.assertEqual(self.eng.total_assets_basis["close"], ["510880"])
        self.assertEqual(self.eng.total_assets_basis["cost"], [])


if __name__ == "__main__":
    unittest.main()
