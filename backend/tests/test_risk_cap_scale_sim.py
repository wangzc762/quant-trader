"""模拟盘两条仓位路径也要遵守「同一个大盘系数只折一次」。

实盘路径（`calc_buy_quantity_real`）已经由 `test_risk_cap_scale.py` 覆盖；这里补
模拟盘的两条：`calc_buy_quantity`（百分比）与 `_calc_buy_qty_atr`（ATR）。它们的
调用方 `scheduler.py` 在模拟盘模式下同样吃选股候选的 `recommend_quantity` 名额，
所以选股侧折过系数后如果这里再乘一次，就会出现和实盘一样的 0.25。

开关默认关闭 → 行为与改动前逐字节一致，这也是下面「关闭」用例的作用。
"""

from __future__ import annotations

import unittest
from unittest import mock

from backend.engine import risk as risk_mod


def _engine(**overrides):
    cfg = {"max_position_pct": 0.2, "commission_rate": 0.0003,
           "commission_min": 5.0, "position_mode": "pct"}
    cfg.update(overrides)
    eng = risk_mod.RiskEngine.__new__(risk_mod.RiskEngine)
    eng.max_position_pct = float(cfg["max_position_pct"])
    eng.commission_rate = float(cfg["commission_rate"])
    eng.commission_min = float(cfg["commission_min"])
    eng.position_mode = cfg["position_mode"]
    eng.atr_risk_pct = 0.02
    eng.regime_position_scale = True
    return eng


class _Patches:
    """打桩：账户 10 万现金、无持仓、大盘系数 0.5、选股侧开关可按需切换。"""

    def __init__(self, cap_scale_on: bool, scale: float = 0.5):
        self._cap_scale_on = cap_scale_on
        self._scale = scale
        self._stack = []

    def __enter__(self):
        self._stack = [
            mock.patch.object(risk_mod, "_cap_scale_applied_by_screener",
                              return_value=self._cap_scale_on),
            mock.patch.object(risk_mod.RiskEngine, "market_position_scale",
                              return_value=self._scale),
            mock.patch.object(risk_mod.RiskEngine, "_calc_total_assets",
                              return_value=100_000.0),
            mock.patch.object(risk_mod.RiskEngine, "_get_position",
                              return_value=None),
            mock.patch.object(risk_mod.storage, "get_account",
                              return_value={"cash": 100_000.0}),
        ]
        for p in self._stack:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self._stack):
            p.stop()
        return False


class RiskCapScaleSimPctTest(unittest.TestCase):
    def test_switch_off_applies_market_scale(self):
        # 10 万 × 20% × 0.5 = 1 万 → ¥10 的票买 1000 股
        with _Patches(cap_scale_on=False):
            qty = _engine().calc_buy_quantity("600519", 10.0)
        self.assertEqual(qty, 1000)

    def test_switch_on_skips_market_scale(self):
        # 10 万 × 20% = 2 万 → 2000 股（选股侧的 cap 已经折过一次）
        with _Patches(cap_scale_on=True):
            qty = _engine().calc_buy_quantity("600519", 10.0)
        self.assertEqual(qty, 2000)

    def test_switch_on_does_not_double_discount(self):
        with _Patches(cap_scale_on=True):
            qty = _engine().calc_buy_quantity("600519", 10.0)
        self.assertNotEqual(qty, 500)      # 0.5 × 0.5 的错值


class RiskCapScaleSimAtrTest(unittest.TestCase):
    def test_atr_switch_off_uses_market_scale(self):
        eng = _engine(position_mode="atr")
        with _Patches(cap_scale_on=False), \
                mock.patch("backend.engine.qbot_strategies.calc_atr", return_value=1.0):
            qty = eng._calc_buy_qty_atr("600519", 10.0)
        # risk_amount = 10 万 × 2% × 0.5 = 1000 → 1000 股；pct 上限 1 万 → 1000 股
        self.assertEqual(qty, 1000)

    def test_atr_switch_on_skips_market_scale(self):
        eng = _engine(position_mode="atr")
        with _Patches(cap_scale_on=True), \
                mock.patch("backend.engine.qbot_strategies.calc_atr", return_value=1.0):
            qty = eng._calc_buy_qty_atr("600519", 10.0)
        # risk_amount = 10 万 × 2% = 2000 → 2000 股
        self.assertEqual(qty, 2000)


if __name__ == "__main__":
    unittest.main()
