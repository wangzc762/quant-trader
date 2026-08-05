"""分析要看得见自己上次说过什么。

实测 112 对相邻分析信号里有 13 次买卖直接反转（11.6%），6 次在 3 小时内 ——
最短 16 分钟从「买入 置信0.7」翻成「卖出 置信0.85」。日线和因子盘中几乎
不变，那不是行情变了，是每次独立作答的方差。

跑法：docker exec quant-backend python -m unittest discover backend/tests -v
"""
import unittest
from datetime import datetime, timedelta

from backend.engine import signal_history as sh


def _row(action, hours_ago=1, conf=0.7, reasoning="技术面转弱"):
    ts = (datetime.now() - timedelta(hours=hours_ago)).strftime("%Y-%m-%d %H:%M:%S")
    return {"stock_code": "512690", "action": action, "confidence": conf,
            "reasoning": reasoning, "created_at": ts}


class FilterTest(unittest.TestCase):
    """历史里只能有模型自己的结论。"""

    def test_mechanical_excluded(self):
        """止盈止损是机械规则，混进去会让模型以为自己上次说过卖出。"""
        self.assertFalse(sh._is_analysis("止盈触发：成本 ¥1.51，现价 ¥1.92"))
        self.assertFalse(sh._is_analysis("止损触发：跌破 ATR 线"))

    def test_broken_runs_excluded(self):
        """「分析异常」是报错时落的占位记录，不是结论。"""
        self.assertFalse(sh._is_analysis("分析异常: No module named 'tradingagents'"))

    def test_real_analysis_kept(self):
        self.assertTrue(sh._is_analysis("[快速分析] 技术评分 0.72，因子多数看多"))


class RecentTest(unittest.TestCase):

    def _with(self, rows):
        from backend import storage
        real = storage.list_signals
        storage.list_signals = lambda limit=100, stock_code=None, mode=None: rows
        try:
            return sh.recent("512690")
        finally:
            storage.list_signals = real

    def test_filters_and_orders(self):
        got = self._with([_row("买入", 1), _row("卖出", 5, reasoning="止盈触发：x"),
                          _row("持有", 30)])
        self.assertEqual([g["结论"] for g in got], ["买入", "持有"],
                         "机械信号该被剔除，其余保持原顺序")

    def test_too_old_dropped(self):
        got = self._with([_row("买入", hours_ago=24 * (sh.MAX_AGE_DAYS + 5))])
        self.assertEqual(got, [], "半个月前的结论没有参考价值")

    def test_limit(self):
        got = self._with([_row("持有", i + 1) for i in range(20)])
        self.assertLessEqual(len(got), sh.LOOKBACK)


class ReversalNoteTest(unittest.TestCase):
    """反转只标注不拦截 —— 真反转必须允许，但要让人看见。"""

    def _note(self, prev_action, now_action, hours=16):
        from backend import storage
        real = storage.list_signals
        storage.list_signals = lambda limit=100, stock_code=None, mode=None: [
            _row(prev_action, hours_ago=hours)]
        try:
            return sh.reversal_note("512690", now_action)
        finally:
            storage.list_signals = real

    def test_buy_after_sell_flagged(self):
        n = self._note("卖出", "买入")
        self.assertIn("反转", n)
        self.assertIn("卖出", n)
        self.assertIn("16 小时前", n)

    def test_sell_after_buy_flagged(self):
        self.assertIn("反转", self._note("买入", "卖出"))

    def test_hold_is_not_reversal(self):
        """持有→买入不是反转，标出来只会变成噪音。"""
        self.assertEqual(self._note("持有", "买入"), "")
        self.assertEqual(self._note("买入", "持有"), "")

    def test_same_action_not_flagged(self):
        self.assertEqual(self._note("买入", "买入"), "")

    def test_no_history_no_note(self):
        from backend import storage
        real = storage.list_signals
        storage.list_signals = lambda **kw: []
        try:
            self.assertEqual(sh.reversal_note("512690", "买入"), "")
        finally:
            storage.list_signals = real


class PromptRuleTest(unittest.TestCase):

    def test_rule_demands_explanation(self):
        """规则必须要求说清「什么变了」，否则等于没约束。"""
        self.assertIn("什么变了", sh.PROMPT_RULE)
        self.assertIn("沿用上次结论", sh.PROMPT_RULE)


if __name__ == "__main__":
    unittest.main(verbosity=2)
