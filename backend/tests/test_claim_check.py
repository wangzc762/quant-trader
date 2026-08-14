"""结论对账：reasoning 里的技术断言与本地因子投票冲突必须被标注。

深度分析有编造断言的前科（「均线多头排列」而实际空头、「北向资金流入」
而系统没有北向数据）。check_claims 用确定性关键词规则比对，零 LLM 成本。

跑法：docker exec quant-backend-wsl python -m unittest discover backend/tests -v
"""
import unittest

from backend.engine.claim_check import check_claims, note_for_reasoning


def _sig(name, vote):
    return {"name": name, "vote": vote}


class ClaimCheckTest(unittest.TestCase):

    def test_bullish_claim_against_bearish_vote_flagged(self):
        """声称多头排列、本地投票为负 → 必须标注。"""
        out = check_claims("短期均线多头排列，建议买入",
                           [_sig("均线/EMA", -1.0)])
        self.assertTrue(out)
        self.assertIn("均线/EMA", out[0])

    def test_consistent_claim_not_flagged(self):
        self.assertEqual(
            check_claims("均线多头排列，趋势向上", [_sig("均线/EMA", 1.0)]), [])

    def test_macd_claim_flagged(self):
        out = check_claims("MACD金叉确认", [_sig("KDJ+MACD", -0.6)])
        self.assertTrue(out)

    def test_fund_flow_claim_flagged(self):
        """系统没有北向数据 —— 声称北向流入而本地资金流为负，冲突。"""
        out = check_claims("北向资金流入明显", [_sig("主力资金流", -0.6)])
        self.assertTrue(out)

    def test_missing_factor_is_silent(self):
        """对应因子没取到数据时不标注 —— 数据缺失不是冲突。"""
        self.assertEqual(check_claims("均线多头排列", [_sig("KDJ+MACD", 1.0)]), [])

    def test_empty_inputs(self):
        self.assertEqual(check_claims("", []), [])
        self.assertEqual(check_claims("任意文本", []), [])

    def test_note_concise(self):
        note = note_for_reasoning(["均线/EMA：声称看多，但本地投票 -1.0"])
        self.assertIn("本地数据冲突", note)
        self.assertEqual(note_for_reasoning([]), "")


class ShareVoteTest(unittest.TestCase):

    def test_vote_mapping(self):
        from backend.engine.fund_flow import share_change_vote
        self.assertEqual(share_change_vote(5.0), 1.0)
        self.assertEqual(share_change_vote(-5.0), -1.0)
        self.assertEqual(share_change_vote(2.5), 0.5)
        self.assertEqual(share_change_vote(0), 0.0)
        self.assertEqual(share_change_vote(20), 1.0)     # 封顶
        self.assertEqual(share_change_vote(-20), -1.0)   # 封底


if __name__ == "__main__":
    unittest.main(verbosity=2)
