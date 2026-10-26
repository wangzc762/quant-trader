"""防御档例外：放行宽基指数 ETF 与分散型策略 ETF，仓位按 0.5 打折。

2026-10-26 用户决定：大盘防御不再一刀切禁止所有新开仓，宽基指数 ETF 可以
半仓买入，行业/主题 ETF 与个股仍然禁新开仓。随后用户把判断权全部交给实现方，
复核时发现原白名单混进了医药/证券/上海国企 ETF，而红利 ETF 被错标成宽基，
于是新增 etf_strategy（红利/低波/股息/价值/现金流），防御档对 broad+strategy
放行、对 sector/债/商品/跨境不放行。
"""
import unittest
from unittest import mock

from backend.engine.risk import RiskEngine
from backend.engine import market_regime


DEFENSE = {
    "regime": "防御", "allow_buy": False, "allow_buy_broad": True,
    "position_scale": 0.5, "reason": "沪深300 同时跌破 MA20/MA60",
}
DEFENSE_LEGACY = {
    "regime": "防御", "allow_buy": False,
    "position_scale": 0.0, "reason": "旧快照没有 allow_buy_broad",
}
ATTACK = {"regime": "进攻", "allow_buy": True, "position_scale": 1.0,
          "reason": "站上均线"}


class DefenseBroadEtfTest(unittest.TestCase):
    def _engine(self):
        return RiskEngine.__new__(RiskEngine)

    def _check(self, regime, instrument_type):
        with mock.patch.object(market_regime, "get_regime", return_value=regime):
            return self._engine()._check_market_regime(instrument_type)

    def test_broad_etf_allowed_in_defense(self):
        ok, why = self._check(DEFENSE, "etf_broad")
        self.assertTrue(ok)
        self.assertIsNone(why)

    def test_strategy_etf_allowed_in_defense(self):
        ok, why = self._check(DEFENSE, "etf_strategy")
        self.assertTrue(ok)
        self.assertIsNone(why)

    def test_sector_etf_blocked_in_defense(self):
        ok, why = self._check(DEFENSE, "etf_sector")
        self.assertFalse(ok)
        self.assertIn("防御", why)

    def test_stock_blocked_in_defense(self):
        ok, _ = self._check(DEFENSE, "stock")
        self.assertFalse(ok)

    def test_missing_instrument_blocked_in_defense(self):
        ok, _ = self._check(DEFENSE, None)
        self.assertFalse(ok)

    def test_legacy_defense_snapshot_blocks_broad(self):
        ok, _ = self._check(DEFENSE_LEGACY, "etf_broad")
        self.assertFalse(ok)

    def test_attack_regime_allows_everything(self):
        for itype in ("etf_broad", "etf_strategy", "etf_sector", "stock", None):
            ok, _ = self._check(ATTACK, itype)
            self.assertTrue(ok, itype)

    def test_position_scale_is_half_in_defense(self):
        with mock.patch.object(market_regime, "get_regime", return_value=DEFENSE):
            self.assertAlmostEqual(self._engine().market_position_scale(), 0.5)


if __name__ == "__main__":
    unittest.main()
