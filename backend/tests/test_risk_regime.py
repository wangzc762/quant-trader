"""大盘择时必须在**实盘**路径上也生效。

原来这个功能只接在 check_signal（模拟盘）上，实盘那条漏了 —— 而实盘
才是真金白银。仓位系数同理：四条计算路径里原来只有一条应用了它。

跑法：docker exec quant-backend python -m unittest discover backend/tests -v
"""
import unittest

from backend.engine import risk as risk_mod
from backend.engine.risk import RiskEngine
from backend.models import Action, Signal


def _sig(action=Action.BUY):
    return Signal(stock_code="600519", action=action, confidence=0.99,
                  risk_score=0.1, reasoning="测试")


class RealPathRegimeTest(unittest.TestCase):

    def setUp(self):
        from backend.engine import market_regime, tradability
        self._saved = (market_regime.get_regime, tradability.check_tradable,
                       RiskEngine._daily_loss_triggered_real)
        # 隔离掉与本用例无关的两道检查
        tradability.check_tradable = lambda code, as_of=None: (True, None)
        RiskEngine._daily_loss_triggered_real = lambda self, s: False

    def tearDown(self):
        from backend.engine import market_regime, tradability
        (market_regime.get_regime, tradability.check_tradable,
         RiskEngine._daily_loss_triggered_real) = self._saved

    def _regime(self, allow_buy, scale=1.0, name="防御"):
        from backend.engine import market_regime
        market_regime.get_regime = lambda force=False: {
            "regime": name, "allow_buy": allow_buy, "position_scale": scale,
            "reason": "测试用"}

    def test_real_buy_blocked_when_defensive(self):
        self._regime(allow_buy=False)
        ok, why = RiskEngine().check_signal_real(_sig(Action.BUY), [], {})
        self.assertFalse(ok, "实盘买入必须被大盘择时拦住")
        self.assertIn("防御", why)

    def test_real_sell_not_blocked(self):
        """大盘转熊时更要能卖 —— 拦住卖出会把人锁在下跌里。"""
        self._regime(allow_buy=False)
        holdings = [{"stock_code": "600519", "count": 100, "avg_cost": 1300.0}]
        ok, why = RiskEngine().check_signal_real(_sig(Action.SELL), holdings, {})
        self.assertTrue(ok, f"卖出不该被大盘择时拦：{why}")

    def test_real_buy_allowed_when_offensive(self):
        self._regime(allow_buy=True, name="进攻")
        ok, why = RiskEngine().check_signal_real(
            _sig(Action.BUY), [], {"available_cash": 100000,
                                   "total_investment": 100000})
        self.assertTrue(ok, f"进攻档不该拦买入：{why}")


class PositionScaleTest(unittest.TestCase):
    """仓位系数要在**所有**买入量计算路径上生效，不能只有一条。"""

    def setUp(self):
        from backend.engine import market_regime
        self._saved = market_regime.get_regime

    def tearDown(self):
        from backend.engine import market_regime
        market_regime.get_regime = self._saved

    def _scale(self, s):
        from backend.engine import market_regime
        market_regime.get_regime = lambda force=False: {
            "regime": "中性", "allow_buy": True, "position_scale": s,
            "reason": "测试"}

    def test_real_pct_mode_halves_on_neutral(self):
        eng = RiskEngine()
        eng.position_mode = "pct"
        summary = {"available_cash": 1_000_000, "total_investment": 1_000_000}
        self._scale(1.0)
        full = eng.calc_buy_quantity_real("600519", 10.0, [], summary)
        self._scale(0.5)
        half = eng.calc_buy_quantity_real("600519", 10.0, [], summary)
        self.assertGreater(full, 0)
        self.assertAlmostEqual(half / full, 0.5, delta=0.02,
                               msg="中性档实盘仓位该减半")

    def test_zero_scale_blocks_buying(self):
        """防御档 position_scale=0，即便信号漏过检查也买不进去。"""
        eng = RiskEngine()
        eng.position_mode = "pct"
        self._scale(0.0)
        qty = eng.calc_buy_quantity_real(
            "600519", 10.0, [], {"available_cash": 1_000_000,
                                 "total_investment": 1_000_000})
        self.assertEqual(qty, 0)


class SimBuySizingTest(unittest.TestCase):
    """模拟盘买入量：仓位上限之外还要受现金约束。

    仓位上限是「占总资产多少」，满仓时总资产看起来依然很多，但现金已经不够。
    实盘 `calc_buy_quantity_real` 有 min(max_amount, available_cash)，模拟盘
    原来漏了 —— 会下一笔必被「资金不足」拒掉的大单，而信号上写着「买入」。
    """

    def setUp(self):
        from backend.engine import market_regime
        self._regime = market_regime.get_regime
        market_regime.get_regime = lambda force=False: {
            "regime": "进攻", "allow_buy": True, "position_scale": 1.0,
            "reason": "测试"}

    def tearDown(self):
        from backend.engine import market_regime
        market_regime.get_regime = self._regime

    def test_cash_cap_applies_when_fully_invested(self):
        from unittest.mock import patch
        eng = RiskEngine()
        eng.position_mode = "pct"
        eng.max_position_pct = 0.2
        with patch("backend.engine.risk.storage.get_account",
                   return_value={"cash": 0.0}), \
                patch.object(RiskEngine, "_calc_total_assets", return_value=1_000_000.0):
            self.assertEqual(eng.calc_buy_quantity("600519", 10.0), 0,
                             "现金为 0 时不能再算出一笔买单")

    def test_normal_case_uses_position_cap(self):
        from unittest.mock import patch
        eng = RiskEngine()
        eng.position_mode = "pct"
        eng.max_position_pct = 0.2
        with patch("backend.engine.risk.storage.get_account",
                   return_value={"cash": 1_000_000.0}), \
                patch.object(RiskEngine, "_calc_total_assets", return_value=1_000_000.0):
            qty = eng.calc_buy_quantity("600519", 10.0)
        self.assertEqual(qty, int(1_000_000 * 0.2 / 10.0 / 100) * 100)

    def test_zero_price_returns_zero_instead_of_dividing(self):
        """没有价格时返回 0 股，而不是抛 ZeroDivisionError。

        调用方（scheduler）以前会在模型没给 target_price 时回落到 1.0 元，
        按 1 元算数量、按真实价成交 —— 实际占用资金是仓位上限的数倍。
        现在两边都堵上了：这里返回 0，调用方也不再用假价格。
        """
        eng = RiskEngine()
        eng.position_mode = "pct"
        for bad in (0, 0.0, None, -1.0):
            self.assertEqual(eng.calc_buy_quantity("600519", bad), 0,
                             f"价格 {bad!r} 时不该算出数量")

    def test_atr_mode_zero_price_falls_through_to_zero(self):
        from unittest.mock import patch
        eng = RiskEngine()
        eng.position_mode = "atr"
        with patch("backend.engine.risk.storage.get_account",
                   return_value={"cash": 1_000_000.0}), \
                patch.object(RiskEngine, "_calc_total_assets", return_value=1_000_000.0):
            self.assertEqual(eng.calc_buy_quantity("600519", 0.0), 0)

    def test_scheduler_never_sizes_with_placeholder_price(self):
        """钉住调用方：不允许再出现 `target_price or 1.0` 这种假价格兜底。"""
        from pathlib import Path
        src = Path(__file__).resolve().parents[1] / "scheduler.py"
        text = src.read_text(encoding="utf-8")
        self.assertNotIn("signal.target_price or 1.0", text)
        self.assertIn("get_realtime_price(code)", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
