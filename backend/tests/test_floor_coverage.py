"""降级侧也要看因子覆盖率（与升级侧对称）。

升级侧早在 10-16 就要求「核心因子覆盖 ≥ 60%，否则不升级」；降级侧只比
技术分，于是「模型直接给出买入 + 覆盖率只有 43%」照样通过 —— 同一份证据
在选股、升级、降级三处用了不同的尺子。
"""

import unittest

from backend.engine.signal_history import (BUY_MIN, MIN_BUY_COVERAGE,
                                          enforce_floor)


class FloorCoverageTest(unittest.TestCase):
    def test_low_coverage_downgrades_buy_even_above_line(self):
        final, note = enforce_floor("买入", 0.70, coverage=0.43)
        self.assertEqual(final, "持有")
        self.assertIn("覆盖只有 43%", note)
        self.assertIn("买入", note)

    def test_full_coverage_keeps_buy(self):
        final, note = enforce_floor("买入", 0.70, coverage=1.0)
        self.assertEqual(final, "买入")
        self.assertEqual(note, "")

    def test_coverage_missing_keeps_old_behaviour(self):
        final, note = enforce_floor("买入", 0.70, coverage=None)
        self.assertEqual(final, "买入")
        self.assertEqual(note, "")

    def test_below_line_still_downgrades_with_reason(self):
        final, note = enforce_floor("买入", 0.45, coverage=1.0)
        self.assertEqual(final, "持有")
        self.assertIn("未达买入线", note)

    def test_below_line_and_low_coverage_reports_score_first(self):
        final, note = enforce_floor("买入", 0.45, coverage=0.2)
        self.assertEqual(final, "持有")
        self.assertIn("未达买入线", note)

    def test_sell_never_downgraded(self):
        self.assertEqual(enforce_floor("卖出", 0.1, coverage=0.0), ("卖出", ""))
        self.assertEqual(enforce_floor("持有", 0.9, coverage=0.0), ("持有", ""))

    def test_threshold_matches_ceiling(self):
        self.assertAlmostEqual(MIN_BUY_COVERAGE, 0.6)
        self.assertAlmostEqual(BUY_MIN, 0.6)
        # 边界：刚好 60% 不降级
        self.assertEqual(enforce_floor("买入", 0.70, coverage=MIN_BUY_COVERAGE)[0], "买入")


class AnalystCallSiteTest(unittest.TestCase):
    """源码级：两处调用都必须把 coverage 传进去，否则这条守卫是空的。"""

    def test_both_call_sites_pass_coverage(self):
        import ast
        import inspect
        from backend.engine import analyst

        tree = ast.parse(inspect.getsource(analyst))
        calls = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = getattr(fn, "attr", "") or getattr(fn, "id", "")
            if name == "enforce_floor":
                calls.append(node)
        self.assertEqual(len(calls), 2)
        for call in calls:
            kwargs = {k.arg for k in call.keywords}
            self.assertIn("coverage", kwargs,
                          "enforce_floor 调用没有传 coverage，覆盖率守卫等于没写")


if __name__ == "__main__":
    unittest.main()
