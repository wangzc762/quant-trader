"""风控拦截复盘：被拦下的买入/卖出，事后到底拦对没拦对。

背景（2026-10-26 生产）：台账里 27 条 `decision_status="风控拦截"`（卖出 18、
买入 9），理由几乎都是「大盘防御」。这些信号过去只按「假设成交」混进买入
命中率，看不出风控本身的价值 —— 防御档连续拦截时，真正要回答的是
「不买到底躲过了多少跌幅、错过了多少涨幅」。所以单独开一个 blocked 分块。
"""
import unittest
from unittest import mock

import pandas as pd

from backend.engine.signal_review import (_block_correct, _block_reason_label,
                                          _type_label)


def _bars_desc(count=20):
    """单调下跌的 K 线：被拦下的买入应当判为「拦对」。"""
    return pd.DataFrame({
        "date": [f"2026-08-{d:02d}" for d in range(1, count + 1)],
        "close": [20 - i * 0.5 for i in range(count)],
    })


def _bars_asc(count=20):
    """单调上涨的 K 线：被拦下的买入判为「错过」。"""
    return pd.DataFrame({
        "date": [f"2026-08-{d:02d}" for d in range(1, count + 1)],
        "close": [10 + i * 0.1 for i in range(count)],
    })


class BlockReasonLabelTest(unittest.TestCase):

    def test_defense_is_grouped(self):
        self.assertEqual(_block_reason_label(
            "大盘防御：沪深300 收盘 4105 同时跌破 MA20(4296) 与 MA60(4497)"),
            "大盘防御档")

    def test_other_reasons(self):
        self.assertEqual(_block_reason_label("资金/仓位不足，无法开仓"),
                         "资金/仓位不足")
        self.assertEqual(_block_reason_label("T+1 可卖为 0"), "T+1 可卖为 0")
        self.assertEqual(_block_reason_label("集中度超限"), "集中度超限")
        self.assertEqual(_block_reason_label(""), "其他")
        self.assertEqual(_block_reason_label(None), "其他")

    def test_reasons_seen_in_production(self):
        # 生产台账里真实存在的措辞（2026-10-26 统计「其他」占 13/15，说明
        # 归一化漏了这些大类）。
        self.assertEqual(_block_reason_label("实盘单日亏损超限，建议今日停止交易"),
                         "单日亏损超限")
        self.assertEqual(_block_reason_label("无可卖持仓（T+1 限制或未持有）"),
                         "T+1 可卖为 0")
        self.assertEqual(_block_reason_label("实盘未持有 511090，无法卖出"), "未持有")
        self.assertEqual(_block_reason_label("置信度 0.62 低于阈值 0.65"),
                         "置信度低于阈值")


class BlockCorrectTest(unittest.TestCase):

    def test_blocked_buy_correct_when_price_falls(self):
        self.assertTrue(_block_correct("买入", -3.0))
        self.assertFalse(_block_correct("买入", 3.0))

    def test_blocked_sell_correct_when_price_rises(self):
        self.assertTrue(_block_correct("卖出", 3.0))
        self.assertFalse(_block_correct("卖出", -3.0))

    def test_hold_never_judged(self):
        self.assertIsNone(_block_correct("持有", 5.0))


class BlockedReviewTest(unittest.TestCase):
    """review() 要单独统计被拦截的买入/卖出。"""

    def _review(self, rows, bars_by_code):
        from backend.engine import bar_store, signal_review

        def _load(code, *a, **kw):
            return bars_by_code.get(code)

        with mock.patch("backend.storage.list_signals", return_value=rows), \
                mock.patch.object(bar_store, "load_bars", side_effect=_load):
            return signal_review.review(days=5, limit=100, save=False)

    @staticmethod
    def _row(code, action, status="风控拦截", passed=0,
             reason="大盘防御：沪深300 跌破 MA20", itype="etf_sector"):
        return {"stock_code": code, "action": action, "confidence": 0.7,
                "created_at": "2026-08-05 09:00:00",
                "reasoning": "[快速分析] 技术评分 0.6",
                "passed_risk": passed, "decision_status": status,
                "reject_reason": reason, "instrument_type": itype}

    def test_blocked_buys_split_into_avoided_and_missed(self):
        out = self._review(
            [self._row("600000", "买入"),          # 之后跌：拦对
             self._row("600001", "买入")],         # 之后涨：错过
            {"600000": _bars_desc(), "600001": _bars_asc()},
        )
        blocked = out["blocked"]
        self.assertEqual(blocked["n"], 2)
        self.assertEqual(blocked["correct"], 1)
        self.assertEqual(blocked["correct_rate"], 0.5)
        # 两个方向分开看，不能把「躲了 -8%」和「错过 +8%」抵成 0
        self.assertLess(blocked["avoided_loss_pct"], 0)
        self.assertGreater(blocked["missed_upside_pct"], 0)
        self.assertEqual(blocked["by_reason"]["大盘防御档"]["n"], 2)

    def test_blocked_block_has_recent_and_basis(self):
        out = self._review([self._row("600000", "买入")],
                           {"600000": _bars_desc()})
        blocked = out["blocked"]
        self.assertEqual(len(blocked["recent"]), 1)
        self.assertEqual(blocked["recent"][0]["reason"], "大盘防御档")
        self.assertEqual(blocked["recent"][0]["type_label"], "行业ETF")
        self.assertIn("拦对", blocked["basis"])

    def test_by_action_keeps_opposite_directions_apart(self):
        # 买被拦后跌=拦对、卖被拦后涨=拦对：方向相反，不能合成一个拦对率。
        out = self._review(
            [self._row("600000", "买入"),
             self._row("600002", "卖出",
                       reason="实盘单日亏损超限，建议今日停止买入")],
            {"600000": _bars_desc(), "600002": _bars_asc()},
        )
        ba = out["blocked"]["by_action"]
        self.assertEqual(ba["买入"]["n"], 1)
        self.assertEqual(ba["买入"]["correct_rate"], 1.0)
        self.assertEqual(ba["卖出"]["n"], 1)
        self.assertEqual(ba["卖出"]["correct_rate"], 1.0)

    def test_passed_signal_is_not_blocked(self):
        out = self._review(
            [self._row("600000", "买入", status="AI确认，建议新开仓",
                       passed=1, reason="")],
            {"600000": _bars_asc()},
        )
        self.assertEqual(out["blocked"]["n"], 0)
        self.assertIsNone(out["blocked"]["correct_rate"])
        self.assertEqual(out["blocked"]["by_reason"], {})

    def test_analysis_failure_is_not_blocked(self):
        out = self._review(
            [self._row("600000", "持有", status="分析失败", passed=0,
                       reason="分析异常: boom")],
            {"600000": _bars_asc()},
        )
        self.assertEqual(out["blocked"]["n"], 0)

    def test_type_label_of_blocked_row(self):
        self.assertEqual(_type_label("etf_broad"), "宽基ETF")


if __name__ == "__main__":
    unittest.main(verbosity=2)
