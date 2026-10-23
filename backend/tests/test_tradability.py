"""停牌过滤与估值过滤。

停牌股照样能算出八个因子、照样给买入建议，到下单那一步才发现挂不进去。
卖出更要紧 —— 止损被生成、被通知、被记进待办，人以为已经跑掉了。

跑法：docker exec quant-backend python -m unittest discover backend/tests -v
"""
import unittest

from backend.engine import tradability as td


class SuspendTest(unittest.TestCase):

    def _with_row(self, row):
        from backend.engine import metrics_store
        real = metrics_store.get
        metrics_store.get = lambda kind, code, as_of=None, **kw: (
            row if kind == "suspend" else None)
        try:
            return td.is_suspended("600519")
        finally:
            metrics_store.get = real

    def test_suspended(self):
        self.assertTrue(self._with_row({"date": "2026-08-03", "suspend_type": "S"}))

    def test_resumed_is_tradable(self):
        """R = 复牌。把它当停牌会把已经能交易的股票一直挡在外面。"""
        self.assertFalse(self._with_row({"date": "2026-08-03", "suspend_type": "R"}))

    def test_no_record_means_tradable(self):
        """绝大多数股票任何一天都没有停牌记录 —— 那就是正常交易。"""
        self.assertFalse(self._with_row(None))

    def test_lowercase_accepted(self):
        self.assertTrue(self._with_row({"date": "2026-08-03", "suspend_type": "s"}))

    def test_store_failure_is_permissive(self):
        """查不到不等于停牌。把数据缺失当成禁令会让整个系统停摆。"""
        from backend.engine import metrics_store
        real = metrics_store.get

        def boom(*a, **kw):
            raise RuntimeError("库挂了")
        metrics_store.get = boom
        try:
            self.assertFalse(td.is_suspended("600519"))
        finally:
            metrics_store.get = real

    def test_check_tradable_gives_reason(self):
        from backend.engine import metrics_store
        real = metrics_store.get
        metrics_store.get = lambda kind, code, as_of=None, **kw: (
            {"date": "2026-08-03", "suspend_type": "S"} if kind == "suspend" else None)
        try:
            ok, why = td.check_tradable("600519")
            self.assertFalse(ok)
            self.assertIn("停牌", why)
        finally:
            metrics_store.get = real


class TradabilityRiskIntegrationTest(unittest.TestCase):
    """停牌要挡住买**和**卖 —— 这跟大盘择时不同，那个只挡新开仓。"""

    def _check(self, action):
        from backend.engine import tradability
        from backend.engine.risk import RiskEngine
        from backend.models import Action, Signal

        real = tradability.check_tradable
        tradability.check_tradable = lambda code, as_of=None: (False, "该标的停牌中")
        try:
            sig = Signal(stock_code="600519", action=action,
                         confidence=0.99, risk_score=0.1, reasoning="测试")
            return RiskEngine().check_signal(sig, mode="sim")
        finally:
            tradability.check_tradable = real

    def test_blocks_buy(self):
        from backend.models import Action
        ok, why = self._check(Action.BUY)
        self.assertFalse(ok)
        self.assertIn("停牌", why)

    def test_blocks_sell(self):
        """停牌时卖也挂不进去。放行会让人以为止损已经执行了。"""
        from backend.models import Action
        ok, why = self._check(Action.SELL)
        self.assertFalse(ok)
        self.assertIn("停牌", why)


class ValuationMaskTest(unittest.TestCase):
    """估值过滤。默认全关 —— 阈值该取多少得看实际分布。"""

    def setUp(self):
        import pandas as pd
        from backend.engine.screener import _valuation_mask
        self.mask = _valuation_mask
        self.df = pd.DataFrame({
            "code": ["600519", "000858", "300750", "002594", "601398"],
            "pe":   [35.0,     -12.0,    280.0,    None,      6.0],
            "pb":   [8.0,       2.0,      15.0,    None,      0.6],
        })

    def _keep(self, cfg):
        return list(self.df[self.mask(self.df, cfg)]["code"])

    def test_default_keeps_everything(self):
        self.assertEqual(len(self._keep({})), 5, "没配就不该过滤")

    def test_exclude_loss(self):
        self.assertNotIn("000858", self._keep({"exclude_loss": True}))

    def test_max_pe_does_not_leak_negatives(self):
        """负 PE 天然小于任何上限。两件事混在一起的话，
        「PE 上限 50」会把所有亏损股顺带放行。"""
        keep = self._keep({"max_pe": 50, "exclude_loss": True})
        self.assertIn("600519", keep)        # 35 < 50
        self.assertNotIn("300750", keep)     # 280 > 50
        self.assertNotIn("000858", keep)     # -12 亏损

    def test_max_pb(self):
        keep = self._keep({"max_pb": 10})
        self.assertIn("600519", keep)        # 8 < 10
        self.assertNotIn("300750", keep)     # 15 > 10

    def test_missing_data_passes(self):
        """备用行情源不给 PE/PB。拿「查不到」当「不合格」会在换源时
        把候选池整个清空。"""
        keep = self._keep({"exclude_loss": True, "max_pe": 50, "max_pb": 10})
        self.assertIn("002594", keep)


if __name__ == "__main__":
    unittest.main(verbosity=2)
