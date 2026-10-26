"""模拟统计接口：/api/paper/stats 要和 /mysql/stats 同构，且只用模拟台账。

背景：统计页原来不分模式，模拟 tab 下也读 /mysql/stats（实盘 MySQL 账户），
顶栏却写着「模拟账户 · 数据来源：内部 SQLite」——数字和来源对不上。
"""
import importlib.util
import unittest
from unittest.mock import patch

_HAS_FASTAPI = importlib.util.find_spec("fastapi") is not None


def _portfolio():
    from backend.models import Portfolio, Position
    return Portfolio(
        initial_cash=1000000.0, cash=400000.0, market_value=612000.0,
        total_assets=1012000.0, total_profit=12000.0, total_profit_pct=0.012,
        daily_profit=0.0, daily_profit_pct=0.0,
        positions=[
            Position(stock_code="510880", stock_name="红利ETF", quantity=1000,
                     available=1000, cost_price=1.0, current_price=1.012,
                     market_value=1012.0, profit=12.0, profit_pct=0.012),
            Position(stock_code="512890", stock_name="红利低波ETF", quantity=0,
                     available=0, cost_price=1.0),
        ],
    )


_NAVS = [
    {"date": "2026-10-22", "nav": 1.0, "total_assets": 1000000.0, "daily_return": 0.0},
    {"date": "2026-10-23", "nav": 1.006, "total_assets": 1006000.0, "daily_return": 0.006},
    {"date": "2026-10-26", "nav": 1.012, "total_assets": 1012000.0, "daily_return": 0.005964},
]


@unittest.skipUnless(_HAS_FASTAPI, "本地无 fastapi，容器内会跑")
class PaperStatsTest(unittest.TestCase):
    def _call(self):
        import asyncio
        from backend.api import routes
        with patch.object(routes, "get_portfolio", return_value=_portfolio()), \
             patch.object(routes.storage, "list_nav", return_value=list(_NAVS)):
            return asyncio.run(routes.paper_stats(days=30))

    def test_daily_series_derived_from_nav(self):
        out = self._call()
        daily = out["daily"]
        self.assertEqual([d["date"] for d in daily],
                         ["2026-10-22", "2026-10-23", "2026-10-26"])
        # 首日没有前值，当日盈亏记 0，不能把 100 万当成一天赚的
        self.assertAlmostEqual(daily[0]["day_pnl"], 0.0)
        self.assertAlmostEqual(daily[1]["day_pnl"], 6000.0)
        self.assertAlmostEqual(daily[2]["day_pnl"], 6000.0)
        self.assertAlmostEqual(daily[1]["day_pnl_pct"], 0.6)
        self.assertAlmostEqual(daily[2]["cum_pnl"], 12000.0)
        self.assertAlmostEqual(daily[2]["cum_pnl_pct"], 1.2)
        self.assertAlmostEqual(daily[2]["total_assets"], 1012000.0)

    def test_summary_matches_portfolio_and_initial_cash(self):
        s = self._call()["summary"]
        self.assertAlmostEqual(s["total_investment"], 1000000.0)
        self.assertAlmostEqual(s["total_assets"], 1012000.0)
        self.assertAlmostEqual(s["total_pnl"], 12000.0)
        self.assertAlmostEqual(s["total_pnl_pct"], 1.2)
        self.assertAlmostEqual(s["available_cash"], 400000.0)
        self.assertAlmostEqual(s["holding_pnl"], 12.0)
        # 数量为 0 的持仓不算「持仓数」
        self.assertEqual(s["holding_count"], 1)
        self.assertIn("SQLite", s["pnl_source"])

    def test_empty_ledger_does_not_divide_by_zero(self):
        import asyncio
        from backend.api import routes
        from backend.models import Portfolio
        pf = Portfolio(initial_cash=0.0, cash=0.0, market_value=0.0,
                       total_assets=0.0, total_profit=0.0, total_profit_pct=0.0,
                       daily_profit=0.0, daily_profit_pct=0.0)
        with patch.object(routes, "get_portfolio", return_value=pf), \
             patch.object(routes.storage, "list_nav", return_value=[]):
            out = asyncio.run(routes.paper_stats(days=30))
        self.assertEqual(out["daily"], [])
        self.assertEqual(out["summary"]["total_pnl_pct"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
