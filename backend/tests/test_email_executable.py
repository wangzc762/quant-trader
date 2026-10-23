"""邮件不能把「被风控拦下的观点」渲染成可执行建议。

2026-10-23 实盘：5 个买入观点全部被大盘防御拦下，旧模板照样用绿色大字写
「买入」，只在角落标一句「风控拦截」。扫一眼就是「系统让你买」，而实际上
一笔都不会执行 —— 这类「看起来是建议」的误导，比没信号更危险。
"""
import unittest

from backend.engine.email_sender import _template_html


def _sig(**kw):
    base = {
        "stock_code": "510880", "candidate_name": "红利ETF", "action": "买入",
        "confidence": 0.7, "risk_score": 0.2, "passed_risk": True,
        "reasoning": "技术综合评分 0.72，突破买入线", "reject_reason": "",
        "target_price": 3.2,
    }
    base.update(kw)
    return base


def _blocked(**kw):
    kw.setdefault("passed_risk", False)
    kw.setdefault("reject_reason", "大盘防御：沪深300 跌破 MA20 与 MA60 —— 暂停新开仓")
    return _sig(**kw)


class BlockedSignalsTest(unittest.TestCase):
    def test_all_blocked_declares_no_executable_operation(self):
        html = _template_html([_blocked()], [_blocked()], "real", "实盘", "2026-10-23")
        self.assertIn("今日没有可执行的操作", html)
        self.assertIn("全部被风控拦下", html)

    def test_blocked_card_is_neutral_and_labelled_unexecuted(self):
        html = _template_html([_blocked()], [_blocked()], "real", "实盘", "2026-10-23")
        self.assertIn("买入（未执行）", html)
        self.assertIn("#8e8e93", html, "被拦截的卡片不该用可执行信号的绿色")
        self.assertNotIn('font-weight:700">买入</span>', html,
                         "被拦截的动作名后面必须带「未执行」")

    def test_passing_signal_keeps_plain_label_and_no_banner(self):
        html = _template_html([_sig()], [_sig()], "real", "实盘", "2026-10-23")
        self.assertNotIn("今日没有可执行的操作", html)
        self.assertNotIn("（未执行）", html)
        self.assertIn("可执行 <b>1</b> 个", html)

    def test_mixed_signals_report_both_counts(self):
        ok = _sig(stock_code="512890")
        bad = _blocked(stock_code="563020")
        html = _template_html([ok, bad], [ok, bad], "real", "实盘", "2026-10-23")
        self.assertNotIn("今日没有可执行的操作", html)
        self.assertIn("可执行 <b>1</b> 个", html)
        self.assertIn("被风控拦截 <b>1</b> 个", html)
        self.assertIn("买入（未执行）", html)


if __name__ == "__main__":
    unittest.main()
