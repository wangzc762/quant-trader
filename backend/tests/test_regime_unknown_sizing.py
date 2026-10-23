"""「大盘判断不了」不能变成「满仓放开」。

择时闸门有两半：`allow_buy`（要不要拦）和 `position_scale`（能下多大仓）。
原实现里数据不足时 allow_buy=True 且 position_scale=1.0 —— 放行的同时还给了
满仓额度，等于唯一的择时闸门在数据故障时反向失效。
"""
import unittest
from unittest import mock

from backend.engine import market_regime as mr
from backend.engine.risk import RiskEngine


class UnknownRegimeSizingTest(unittest.TestCase):
    def setUp(self):
        mr._cache = None
        self.addCleanup(setattr, mr, "_cache", None)

    def test_unknown_regime_caps_scale(self):
        with mock.patch.object(mr, "_load_bars", return_value=([], "无")):
            r = mr.get_regime(force=True)
        self.assertEqual(r["regime"], "未知")
        self.assertEqual(r["position_scale"], 0.5)
        self.assertTrue(r["allow_buy"], "数据缺失仍不该变成交易禁令")

    def test_short_history_caps_scale(self):
        bars = [{"date": f"2026-09-{i:02d}", "open": 1, "high": 1, "low": 1,
                 "close": 4000 + i} for i in range(1, 11)]
        with mock.patch.object(mr, "_load_bars", return_value=(bars, "库存")):
            r = mr.get_regime(force=True)
        self.assertEqual(r["position_scale"], 0.5)

    def test_risk_engine_does_not_assume_full_size_on_error(self):
        eng = RiskEngine()
        with mock.patch("backend.engine.market_regime.get_regime",
                        side_effect=RuntimeError("指数源挂了")):
            self.assertEqual(eng.market_position_scale(), 0.5)

    def test_risk_engine_uses_regime_scale(self):
        eng = RiskEngine()
        with mock.patch("backend.engine.market_regime.get_regime",
                        return_value={"regime": "未知", "allow_buy": True,
                                      "position_scale": 0.5, "degraded": True}):
            self.assertEqual(eng.market_position_scale(), 0.5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
