"""分析失败必须在台账里留痕（2026-10-23）。

`_analyze_one` 的异常分支原先只往 `collected_signals` 塞一个最小 dict：
`{stock_code, action, reasoning, passed_risk}`。后果是这只标的在信号库、
复盘、校准里全部「不存在」，邮件里也只能显示成一次 0% 置信度的持有。
"""

import inspect
import unittest

from backend import scheduler


class ErrorSignalTest(unittest.TestCase):
    def test_fields_are_complete(self):
        d = scheduler._build_error_signal("510880", "标的处理失败: boom", "sim", "b1")
        self.assertEqual(d["stock_code"], "510880")
        self.assertEqual(d["action"], "持有")
        self.assertEqual(d["decision_stage"], "error")
        self.assertEqual(d["decision_status"], "分析失败")
        self.assertFalse(d["passed_risk"])
        self.assertTrue(d["reasoning"].startswith("分析异常:"))
        self.assertIn("boom", d["reasoning"])
        # 这几个字段缺失会让邮件/复盘显示成 0% 置信度的正常持有
        for key in ("confidence", "risk_score", "decision_reason", "reject_reason",
                    "mode", "batch"):
            self.assertIn(key, d)

    def test_zero_confidence_and_max_risk(self):
        d = scheduler._build_error_signal("600519", "超时", "real", "b2")
        self.assertEqual(d["confidence"], 0.0)
        self.assertEqual(d["risk_score"], 1.0)

    def test_exception_branch_persists_signal(self):
        """源码级守护：异常分支必须落库，不能只塞内存列表。"""
        src = inspect.getsource(scheduler._run_pre_market_impl)
        self.assertIn("_build_error_signal", src)
        self.assertIn("写入异常信号失败", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
