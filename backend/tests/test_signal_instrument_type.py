"""`Signal.instrument_type` 必须真的存在并从分析层传下来（2026-10-26）。

背景：`risk._check_market_regime` 用 `getattr(signal, "instrument_type", None)`
判断「防御档能不能开仓」（`market_regime.get_regime()` 返回 `allow_buy_broad`），
但 `Signal` 模型里压根没这个字段 —— pydantic 静默丢弃未知关键字，`getattr` 永远
是 None，于是"防御档放行宽基 ETF"的例外一次都没生效过。
"""
from unittest import TestCase, mock

from backend.engine.risk import RiskEngine
from backend.models import Action, Signal

DEFENSE = {
    "regime": "防御", "allow_buy": False, "allow_buy_broad": True,
    "position_scale": 0.5, "reason": "测试用强制防御",
}


def _sig(itype, action=Action.BUY, confidence=0.9):
    return Signal(stock_code="510300", instrument_type=itype, action=action,
                  confidence=confidence, risk_score=0.3, reasoning="测试")


class SignalCarriesInstrumentTypeTest(TestCase):
    def test_field_exists_and_survives_construction(self):
        self.assertEqual("etf_broad", _sig("etf_broad").instrument_type)
        bare = Signal(stock_code="600519", action=Action.HOLD, confidence=0.5,
                      risk_score=0.5, reasoning="x")
        self.assertIsNone(bare.instrument_type)


class DefenseAllowsOnlyBroadEtfTest(TestCase):
    """防御档下：宽基 ETF 放行，行业/主题 ETF、个股、类型缺失都不放行。"""

    def setUp(self):
        p = mock.patch("backend.engine.market_regime.get_regime",
                       return_value=dict(DEFENSE))
        p.start()
        self.addCleanup(p.stop)

    def test_broad_etf_is_not_blocked_by_regime(self):
        ok, reason = RiskEngine().check_signal(_sig("etf_broad"), mode="sim")
        self.assertNotIn("防御", reason or "",
                         f"宽基 ETF 的买入被大盘门挡了（例外没生效）：{reason}")

    def test_sector_etf_blocked_by_regime(self):
        ok, reason = RiskEngine().check_signal(_sig("etf_sector"), mode="sim")
        self.assertFalse(ok)
        self.assertIn("防御", reason or "")

    def test_stock_blocked_by_regime(self):
        ok, reason = RiskEngine().check_signal(_sig("stock"), mode="sim")
        self.assertFalse(ok)
        self.assertIn("防御", reason or "")

    def test_missing_type_blocked_fail_closed(self):
        ok, reason = RiskEngine().check_signal(_sig(None), mode="sim")
        self.assertFalse(ok, "类型缺失应 fail-closed（按行业处理），却放行了")
        self.assertIn("防御", reason or "")
