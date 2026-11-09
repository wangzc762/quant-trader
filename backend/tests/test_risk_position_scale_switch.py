"""`risk.regime_position_scale`：大盘档位系数参不参与下单金额。

背景（第 37 轮，2026-11-09）：5600 元本金的账户上，5 个名额 × 20% × 0.5
= 每笔 558 元，一手 100 股只要股价 >5.58 元就买不起；15 段滚动窗口里丢了
472 个名额，收益从 +4.94%/段掉到 −3.08%/段。而选股阶段的预算分配
（`screener._allocate_deploy_budget`）用的是不含系数的 `总资产 × max_position_pct`
—— 两处口径本来就不一致，这里把它做成显式开关而不是暗中的默认值。

契约：
  - 键缺失 → True（现行行为，向后兼容）；
  - False → `market_position_scale()` 恒 1.0，**不查大盘**（避免为了一个
    用不到的系数去联网/读库）；
  - True → 与改动前完全一致（含取不到档位时回 0.5 的口径）。
"""
from __future__ import annotations

import unittest
from unittest import mock

from backend.engine.risk import RiskEngine

BASE_RISK = {
    "max_position_pct": 0.2, "max_stocks": 5, "min_confidence": 0.65,
    "max_daily_loss_pct": 0.03, "stop_loss_pct": 0.08, "take_profit_pct": 0.2,
}


def _engine(**extra) -> RiskEngine:
    risk = dict(BASE_RISK)
    risk.update(extra)
    cfg = {"risk": risk, "matching": {"commission_rate": 0.0003, "commission_min": 5.0}}
    with mock.patch("backend.engine.risk.get_config", return_value=cfg):
        return RiskEngine()


class SwitchTest(unittest.TestCase):
    def test_default_is_on(self):
        self.assertTrue(_engine().regime_position_scale)

    def test_explicit_false(self):
        self.assertFalse(_engine(regime_position_scale=False).regime_position_scale)

    def test_false_returns_one_without_asking_market(self):
        eng = _engine(regime_position_scale=False)
        with mock.patch("backend.engine.market_regime.get_regime",
                        side_effect=AssertionError("不该查大盘")):
            self.assertEqual(eng.market_position_scale(), 1.0)

    def test_true_still_uses_regime(self):
        eng = _engine(regime_position_scale=True)
        with mock.patch("backend.engine.market_regime.get_regime",
                        return_value={"position_scale": 0.5}):
            self.assertEqual(eng.market_position_scale(), 0.5)

    def test_true_falls_back_to_half_when_regime_unavailable(self):
        eng = _engine(regime_position_scale=True)
        with mock.patch("backend.engine.market_regime.get_regime",
                        side_effect=RuntimeError("down")):
            self.assertEqual(eng.market_position_scale(), 0.5)


if __name__ == "__main__":
    unittest.main()
