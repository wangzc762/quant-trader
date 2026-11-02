"""台账口径回归：模拟盘「建议买入几股」必须等于实际下单股数（2026-10-23）。

背景：模拟盘在 `_analyze_one` 里用 `RiskEngine.calc_buy_quantity`（把单只仓位
上限一次用满）真正下单，而 `_enrich_signal_decision` 路径 A 记的是选股计划里的
`recommend_quantity`（可用资金分摊给多只候选）。两个数不一样，事后看台账根本
无法评估策略 —— 记为「建议买入 1000 股」，实际成交 3000 股。
"""

import unittest
from unittest.mock import patch

from backend import scheduler


def _candidate():
    return {
        "code": "510880",
        "name": "红利ETF华泰柏瑞",
        "price": 1.0,
        "instrument_type": "etf_broad",
        "recommend_quantity": 1000,
        "recommend_amount": 1000.0,
        "detail": {},
    }


def _sig(**kw):
    base = {"stock_code": "510880", "action": "买入", "passed_risk": True,
            "confidence": 0.7, "target_price": 1.0}
    base.update(kw)
    return base


class SimSizingLedgerTest(unittest.TestCase):
    def test_sim_ledger_matches_paper_sizing(self):
        sig = _sig()
        with patch("backend.engine.risk.RiskEngine.calc_buy_quantity",
                   return_value=3000):
            scheduler._enrich_signal_decision(sig, _candidate(), "sim")
        self.assertEqual(sig["decision_stage"], "executable")
        self.assertEqual(sig["final_quantity"], 3000)
        self.assertEqual(sig["final_amount"], 3000.0)
        # 选股计划仍然保留，便于对比
        self.assertEqual(sig["candidate_quantity"], 1000)
        self.assertIn("实际下单 3000 股", sig["decision_reason"])

    def test_sim_zero_size_is_blocked_not_advertised(self):
        sig = _sig()
        with patch("backend.engine.risk.RiskEngine.calc_buy_quantity",
                   return_value=0):
            scheduler._enrich_signal_decision(sig, _candidate(), "sim")
        self.assertEqual(sig["decision_stage"], "blocked")
        self.assertEqual(sig["final_quantity"], 0)
        self.assertIn("算不出可买数量", sig["decision_status"])

    def test_real_keeps_plan_quantity(self):
        """实盘是人工下单，台账就该记选股计划，不要按模拟盘口径重算。"""
        sig = _sig()
        with patch("backend.engine.risk.RiskEngine.calc_buy_quantity",
                   return_value=3000) as called:
            scheduler._enrich_signal_decision(sig, _candidate(), "real")
        self.assertEqual(sig["final_quantity"], 1000)
        self.assertFalse(called.called)


    def test_unfunded_candidate_is_not_called_cash_short(self):
        """选股那一步就没分到额度时，别写成「资金不足或低于一手」。"""
        cand = _candidate()
        cand.update({
            "recommend_quantity": 0,
            "recommend_amount": 0.0,
            "recommend_reason": "本轮新开仓名额已排满（最多持仓 5 只，已持有 0 只），不新开仓",
        })
        sig = _sig()
        scheduler._enrich_signal_decision(sig, cand, "real")
        self.assertEqual(sig["decision_stage"], "blocked")
        self.assertEqual(sig["decision_status"], "选股未分配买入额度")
        self.assertIn("名额已排满", sig["decision_reason"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
