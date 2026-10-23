"""风控通过 ≠ 成交（2026-10-23）。

`PaperEngine.place_order` 在涨停、资金不足、可卖为 0、取不到价格时会写入一条
status=rejected 的订单并返回 rejected —— 但调度器原来不看返回值，台账与邮件
照旧显示「买入 置信度70%」。用户读到的是「已经买了」。

本文件钉住三件事：信号能记录成交结果、被拒时邮件卡片叫「未成交」、
可卖为 0 时不再以 0 股去撮合。
"""

import inspect
import unittest
from unittest.mock import patch

from backend.engine.email_sender import _template_html


def _sig(**kw):
    base = {
        "stock_code": "510880", "action": "买入", "confidence": 0.7,
        "risk_score": 0.3, "passed_risk": True, "reasoning": "技术分 0.66 过线",
        "reject_reason": None, "target_price": 3.2, "candidate_name": "红利ETF",
    }
    base.update(kw)
    return base


class ExecutionLedgerTest(unittest.TestCase):
    def test_rejected_reason_rendered_as_not_filled(self):
        html = _template_html([_sig(passed_risk=True,
                                    exec_status="rejected",
                                    exec_reason="资金不足（需 1000.00，余 300.00）")],
                              [_sig(passed_risk=True, exec_status="rejected",
                                    exec_reason="资金不足（需 1000.00，余 300.00）")],
                              "sim", "模拟", "2026-10-23")
        self.assertIn("未成交", html)
        self.assertIn("资金不足", html)

    def test_filled_signal_keeps_normal_label(self):
        s = _sig(exec_status="filled")
        html = _template_html([s], [s], "sim", "模拟", "2026-10-23")
        self.assertNotIn("未成交", html)

    def test_blocked_signal_still_says_risk_blocked(self):
        s = _sig(passed_risk=False, reject_reason="大盘防御")
        html = _template_html([s], [s], "sim", "模拟", "2026-10-23")
        self.assertIn("风控拦截", html)

    def test_scheduler_records_order_result(self):
        from backend import scheduler
        src = inspect.getsource(scheduler)
        self.assertIn("update_signal_execution", src)
        self.assertIn('order.get("status")', src)

    def test_sell_with_zero_available_does_not_match_zero_shares(self):
        from backend import scheduler
        src = inspect.getsource(scheduler)
        self.assertIn("可卖数量为 0（无持仓或 T+1 未解禁），未下单", src)

    def test_storage_persists_execution_columns(self):
        from backend import storage
        src = inspect.getsource(storage._ensure_signal_columns)
        self.assertIn('"exec_status"', src)
        self.assertIn('"exec_reason"', src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
