"""配置里的止损口径被悄悄换掉时，必须留下证据（2026-10-23）。

`stop_loss_mode=atr` 的人以为自己拿到的是波动自适应止损；ATR 取不到时
`_get_stop_line` 会退回固定百分比。兜底本身没错，但如果不记账，事后看台账
只会看到「止损触发」，看不出这次用的其实是另一条线。
"""

import unittest
from unittest.mock import patch

from backend.engine.risk import RiskEngine


class AtrFallbackTest(unittest.TestCase):
    def setUp(self):
        self.engine = RiskEngine()
        self.engine.stop_loss_mode = "atr"
        self.engine.stop_loss_pct = 0.08
        self.engine.atr_stop_multiplier = 2.0
        self.engine.stop_scan = {"holdings": 1, "priced": 1,
                                 "unpriced": [], "cost_missing": [],
                                 "atr_fallback": []}

    def test_atr_available_uses_atr(self):
        with patch("backend.engine.qbot_strategies.calc_atr", return_value=0.05):
            line = self.engine._get_stop_line("510880", 1.0)
        self.assertAlmostEqual(line, 1.0 - 2.0 * 0.05, places=4)
        self.assertEqual(self.engine.stop_scan["atr_fallback"], [])

    def test_atr_missing_falls_back_and_records(self):
        with patch("backend.engine.qbot_strategies.calc_atr", return_value=None):
            line = self.engine._get_stop_line("510880", 10.0)
        self.assertAlmostEqual(line, 10.0 * 0.92, places=4)
        self.assertEqual(self.engine.stop_scan["atr_fallback"], ["510880"])

    def test_atr_exception_falls_back_and_records(self):
        with patch("backend.engine.qbot_strategies.calc_atr",
                   side_effect=RuntimeError("boom")):
            line = self.engine._get_stop_line("159915", 2.0)
        self.assertAlmostEqual(line, 2.0 * 0.92, places=4)
        self.assertEqual(self.engine.stop_scan["atr_fallback"], ["159915"])

    def test_pct_mode_ignores_atr(self):
        self.engine.stop_loss_mode = "pct"
        with patch("backend.engine.qbot_strategies.calc_atr") as called:
            line = self.engine._get_stop_line("510300", 4.0)
        self.assertAlmostEqual(line, 4.0 * 0.92, places=4)
        self.assertFalse(called.called)

    def test_calc_atr_receives_instrument_type(self):
        """ETF 必须把 etf_* 传下去，否则 calc_atr 会走个股接口。"""
        with patch("backend.engine.qbot_strategies.calc_atr",
                   return_value=0.02) as called:
            self.engine._get_stop_line("510300", 4.0)
        self.assertEqual(called.call_args[0][1], "etf_broad")

    def test_explicit_instrument_type_wins(self):
        with patch("backend.engine.qbot_strategies.calc_atr",
                   return_value=0.02) as called:
            self.engine._get_stop_line("600519", 1500.0, "stock")
        self.assertEqual(called.call_args[0][1], "stock")

    def test_infer_instrument_type_by_code(self):
        # 510880 是红利ETF → 策略型（2026-10-26 从 etf_broad 里拆出来）
        self.assertEqual(self.engine._infer_instrument_type("510880"), "etf_strategy")
        self.assertEqual(self.engine._infer_instrument_type("510300"), "etf_broad")
        self.assertEqual(self.engine._infer_instrument_type("600519"), "stock")


if __name__ == "__main__":
    unittest.main(verbosity=2)
