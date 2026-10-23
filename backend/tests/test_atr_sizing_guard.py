"""ATR 仓位口径（2026-10-23）。

生产 `position_mode=pct`，ATR 路径平时不走；但一旦有人把配置改成 `atr`，
它原来既不看已有持仓、也不看现金和手续费 —— 会话账上写着「可执行」，
下单时被资金不足拒掉（和上一轮修的 pct 路径是同一个坑的另一半）。
"""

import unittest
from unittest.mock import patch

from backend.engine.risk import RiskEngine

CFG = {
    "risk": {
        "max_position_pct": 0.2,
        "max_stocks": 20,
        "min_confidence": 0.65,
        "max_daily_loss_pct": 0.05,
        "stop_loss_pct": 0.08,
        "take_profit_pct": 0.2,
        "position_mode": "atr",
        "atr_risk_pct": 0.01,
        "atr_stop_multiplier": 2.0,
    },
    "matching": {"commission_rate": 0.0003, "commission_min": 5.0},
}


def _engine(account=None, position=None, total_assets=2_000_000.0):
    with patch("backend.engine.risk.get_config", return_value=CFG):
        eng = RiskEngine()
    eng._calc_total_assets = lambda cash: total_assets
    eng.market_position_scale = lambda: 1.0
    eng._get_position = lambda code: position
    return eng, account or {"cash": 1_000_000.0}


class AtrSizingGuardTest(unittest.TestCase):
    def test_capped_by_position_pct(self):
        eng, account = _engine()
        with patch("backend.engine.risk.storage.get_account", return_value=account), \
             patch("backend.engine.qbot_strategies.calc_atr", return_value=0.01):
            qty = eng.calc_buy_quantity("510880", 1.0, "etf_broad")
        # 风险预算 2,000,000*1%/0.01 = 2,000,000 股，但单标的上限只有 400,000
        self.assertEqual(qty, 400_000)

    def test_existing_position_reduces_cap(self):
        eng, account = _engine(position={"quantity": 300_000, "cost_price": 1.0})
        with patch("backend.engine.risk.storage.get_account", return_value=account), \
             patch("backend.engine.qbot_strategies.calc_atr", return_value=0.01):
            qty = eng.calc_buy_quantity("510880", 1.0, "etf_broad")
        # 上限 400,000 已持有 300,000 → 只剩 100,000
        self.assertEqual(qty, 100_000)

    def test_capped_by_cash_including_commission(self):
        eng, account = _engine(account={"cash": 30_000.0})
        with patch("backend.engine.risk.storage.get_account", return_value=account), \
             patch("backend.engine.qbot_strategies.calc_atr", return_value=0.01):
            qty = eng.calc_buy_quantity("510880", 1.0, "etf_broad")
        self.assertEqual(qty, 29_900)          # 30,000 股 + 手续费 7.5 已超现金
        self.assertLessEqual(qty * 1.0 + max(qty * 0.0003, 5.0), 30_000)

    def test_no_atr_falls_back_to_pct_path(self):
        eng, account = _engine()
        with patch("backend.engine.risk.storage.get_account", return_value=account), \
             patch("backend.engine.qbot_strategies.calc_atr", return_value=None):
            qty = eng.calc_buy_quantity("510880", 1.0, "etf_broad")
        self.assertEqual(qty, 400_000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
