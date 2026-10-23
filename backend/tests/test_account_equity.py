"""实盘账户口径：总资产、累计盈亏、仓位上限的分母。

2026-10-23 审计：`account_summary` 里 `total_investment` 是**净投入**（买入加、
卖出减），`available_cash` 是可用现金，`total_profit_loss` 只统计**当前持仓**
的浮盈浮亏（`recalc_account_summary` 用 SUM(cost_amount) 算）。

实测那一行数据：total_investment=5893.06、available_cash=5582.36、持仓为空。
真实累计亏损 310.70（-5.27%），但：
- `calc_buy_quantity_real` / `_check_buy_real` 拿 total_investment 当总资产 →
  仓位上限比真实资产大 5.3%；
- 统计接口把 `total_profit_loss`(=0) 当成「累计盈亏」返回 → 页面显示「累计盈亏 0」
  而同一份响应里的总资产是 5582.36、净投入是 5893.06，两个字段互相矛盾。
"""
import importlib.util
import unittest
from unittest.mock import patch

import pandas as pd  # noqa: F401  （容器内用，保持与仓库其他测试一致）


class AccountEquityTest(unittest.TestCase):
    def test_cash_only(self):
        from backend.mysql_db import account_equity

        got = account_equity({"available_cash": 5582.36, "total_investment": 5893.06}, [])
        self.assertAlmostEqual(got, 5582.36, places=2,
                               msg="空仓时总资产应等于可用现金")

    def test_cash_plus_market_value(self):
        from backend.mysql_db import account_equity

        holdings = [{"count": 600, "current_price": 1.039, "current_amount": 623.4}]
        got = account_equity({"available_cash": 1000.0}, holdings)
        self.assertAlmostEqual(got, 1623.4, places=2)

    def test_market_value_falls_back_to_count_times_price(self):
        from backend.mysql_db import account_equity

        holdings = [{"count": 1000, "current_price": 2.0, "current_amount": 0}]
        got = account_equity({"available_cash": 500.0}, holdings)
        self.assertAlmostEqual(got, 2500.0, places=2)

    def test_uses_snapshot_when_holdings_rows_have_no_value(self):
        from backend.mysql_db import account_equity

        got = account_equity({"available_cash": 100.0, "total_current_value": 300.0},
                             [{"count": 0}])
        self.assertAlmostEqual(got, 400.0, places=2)


class CumulativePnlTest(unittest.TestCase):
    def test_cumulative_includes_realized_loss(self):
        from backend.mysql_db import account_cumulative_pnl

        out = account_cumulative_pnl({"available_cash": 5582.36,
                                      "total_investment": 5893.06,
                                      "total_profit_loss": 0.0,
                                      "profit_pct": 0.0}, [])
        self.assertAlmostEqual(out["pnl"], -310.70, places=2)
        self.assertAlmostEqual(out["pnl_pct"], -5.2723, places=3)
        self.assertIn("净投入", out["source"])

    def test_missing_investment_falls_back_to_summary(self):
        from backend.mysql_db import account_cumulative_pnl

        out = account_cumulative_pnl({"available_cash": 1000.0,
                                      "total_investment": 0,
                                      "total_profit_loss": -12.5,
                                      "profit_pct": -1.25}, [])
        self.assertAlmostEqual(out["pnl"], -12.5, places=2)
        self.assertIn("净投入缺失", out["source"])


class BuySizingUsesEquityTest(unittest.TestCase):
    def test_cap_denominator_is_equity_not_principal(self):
        from backend.engine.risk import RiskEngine

        with patch.object(RiskEngine, "market_position_scale", return_value=1.0):
            qty = RiskEngine().calc_buy_quantity_real(
                "510880", 1.0, [],
                {"available_cash": 5000.0, "total_investment": 20000.0},
                "etf_broad")
        # 总资产 = 5000（空仓现金）；max_position_pct=0.2 → 上限 1000 元 → 1000 股
        self.assertEqual(qty, 1000,
                         "仓位上限必须按「现金+持仓市值」算，不能按 20000 净投入算")

    def test_never_exceeds_available_cash(self):
        from backend.engine.risk import RiskEngine

        with patch.object(RiskEngine, "market_position_scale", return_value=1.0):
            qty = RiskEngine().calc_buy_quantity_real(
                "510880", 0.5, [],
                {"available_cash": 300.0, "total_investment": 100000.0},
                "etf_broad")
        # 上限 300*0.2=60 元 → 60/0.5=120 股 → 取整手 100 股
        self.assertEqual(qty, 100)
        self.assertLessEqual(qty * 0.5, 300)


class StatsPayloadTest(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("fastapi"), "本地无 fastapi，容器内会跑")
    def test_stats_reports_cumulative_pnl(self):
        import asyncio

        from backend.api import routes

        summary = {"total_investment": 5893.06, "available_cash": 5582.36,
                   "total_current_value": 0.0, "total_profit_loss": 0.0,
                   "profit_pct": 0.0}
        with patch("backend.mysql_db.get_daily_pnl_detail", return_value=[]), \
             patch("backend.mysql_db.get_account_summary", return_value=summary), \
             patch("backend.mysql_db.get_holdings", return_value=[]), \
             patch("backend.mysql_db.build_daily_stats", return_value=[]):
            out = asyncio.run(routes.mysql_stats(days=30))
        s = out["summary"]
        self.assertAlmostEqual(s["total_assets"], 5582.36, places=2)
        self.assertAlmostEqual(s["total_pnl"], -310.70, places=2)
        self.assertAlmostEqual(s["total_pnl_pct"], -5.2723, places=3)
        self.assertAlmostEqual(s["holding_pnl"], 0.0, places=2)
        self.assertIn("净投入", s["pnl_source"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
