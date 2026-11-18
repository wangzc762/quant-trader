"""日报「深度分析预算」行的金额段（第 34/35 轮）。

只测展示层与取数拼装，不连 Mongo：
- ``format_deep_budget`` 是纯函数，金额段不该改变它在「算不出金额」时的输出；
- ``_deep_budget_for_report`` 里的计价只是附注，计价器缺失或抛异常都只能少一段话。
"""

import math
import unittest
from unittest import mock

from backend import job_defs


BASE = {
    "limit_tokens": 600000,
    "used_tokens": 2570600,
    "remaining_tokens": 0,
    "calls": 5,
    "allow": False,
}

LINE_NO_COST = (
    "深度分析预算：已用 2,570,600 / 600,000 token（剩余 0），今日 5 次调用"
    "\u3000\u26a0 接近上限"
)


class BudgetCostSegmentTest(unittest.TestCase):
    """`_cost_segment` 的渲染与拒绝规则。"""

    def test_renders_two_decimals_with_separator(self):
        self.assertEqual(job_defs._cost_segment(12345.678), "｜≈12,345.68 元")

    def test_renders_zero(self):
        self.assertEqual(job_defs._cost_segment(0.0), "｜≈0.00 元")

    def test_rejects_non_numbers(self):
        for value in (None, "10.66", True, False, [], {}):
            with self.subTest(value=value):
                self.assertEqual(job_defs._cost_segment(value), "")

    def test_rejects_negative_and_non_finite(self):
        for value in (-0.01, -100.0, math.inf, -math.inf, math.nan):
            with self.subTest(value=value):
                self.assertEqual(job_defs._cost_segment(value), "")


class FormatDeepBudgetCostTest(unittest.TestCase):
    """金额段在四个分支里的位置与「不可得时逐字节不变」。"""

    def test_absent_cost_is_byte_identical(self):
        self.assertEqual(job_defs.format_deep_budget(dict(BASE)), LINE_NO_COST)

    def test_cost_sits_before_the_warning(self):
        line = job_defs.format_deep_budget(dict(BASE, cost=10.66))
        self.assertIn("今日 5 次调用｜≈10.66 元", line)
        self.assertLess(line.index("≈10.66 元"), line.index("接近上限"))

    def test_cost_sits_before_the_eta_segment(self):
        line = job_defs.format_deep_budget(
            dict(BASE, cost=10.66, eta_segment="｜按最近 p90 ≈ 还能跑 0 次"))
        self.assertLess(line.index("≈10.66 元"), line.index("还能跑"))

    def test_unlimited_branch_carries_cost(self):
        budget = {"limit_tokens": 0, "used_tokens": 2570600, "calls": 5, "cost": 10.66}
        self.assertEqual(
            job_defs.format_deep_budget(budget),
            "深度分析预算：未设限（今日已用 2,570,600 token，5 次调用）｜≈10.66 元")

    def test_zero_use_branch_never_carries_cost(self):
        """一分钱没花时不写 ≈0.00 元：那是噪声，不是信息。"""
        budget = {"limit_tokens": 600000, "used_tokens": 0, "calls": 0, "cost": 0.0}
        self.assertNotIn("元", job_defs.format_deep_budget(budget))

    def test_unknown_usage_never_carries_cost(self):
        """限额不可读时用量也是未知 —— 未知的用量不写金额（写了就是假精确）。"""
        budget = {"used_tokens": None, "calls": None, "cost": 10.66}
        line = job_defs.format_deep_budget(budget)
        self.assertIn("限额未知", line)
        self.assertNotIn("元", line)

    def test_unlimited_zero_usage_never_carries_cost(self):
        """未设限 + 今天没跑：与「今日尚未使用」分支同口径，不写 ≈0.00 元。"""
        budget = {"limit_tokens": 0, "used_tokens": 0, "calls": 0, "cost": 0.0}
        line = job_defs.format_deep_budget(budget)
        self.assertIn("未设限", line)
        self.assertNotIn("元", line)

    def test_bad_cost_falls_back_to_the_old_line(self):
        for value in (None, True, "10.66", -1.0, math.nan):
            with self.subTest(value=value):
                self.assertEqual(
                    job_defs.format_deep_budget(dict(BASE, cost=value)), LINE_NO_COST)


class DeepBudgetForReportCostTest(unittest.TestCase):
    """`_deep_budget_for_report` 把计价结果放进 budget，且绝不让它拖垮整行。

    ``job_defs`` 是**函数内**惰性 import ``backend.engine.deep_budget``，
    所以桩要打在 ``backend.engine.deep_budget`` 上（打 ``job_defs.deep_budget``
    会 AttributeError —— 第 24 轮踩过同型的包属性坑）。
    """

    def _report(self, spend, limits=None, cost_side_effect=None, cost_present=True):
        limits = limits or {"token_limit": 600000, "call_limit": 0}
        allow = {"allow": False, "tokens_left": 0}
        patches = [
            mock.patch("backend.engine.deep_budget.read_limits", return_value=limits),
            mock.patch("backend.engine.deep_budget.spend_today", return_value=spend),
            mock.patch("backend.engine.deep_budget.allow", return_value=allow),
            # 周/月金额是本文件之外的段（见 test_job_defs_budget_periods），
            # 但真算会连 Mongo：桩成 None，保证断言的是「没有这两个段」的旧行。
            mock.patch("backend.engine.deep_budget.week_cost", None),
            mock.patch("backend.engine.deep_budget.month_cost", None),
            # p90 尾段与本文件无关，且真算会连 Mongo：直接桩成空。
            mock.patch.object(job_defs, "_deep_eta_segment", return_value=""),
            # 年化成本段（第 14 轮加）同理：它走 cost_between + 账户总资产，
            # 容器里有真库会算出「成本≈6%/年」，本文件断言的是「没有越界段」
            # 的旧行，所以必须桩掉，否则只在本机（无库）绿、容器里红。
            mock.patch.object(job_defs, "_burn_rate_info", return_value=None),
        ]
        if cost_present:
            cost_mock = mock.Mock(return_value=10.66)
            if cost_side_effect is not None:
                cost_mock.side_effect = cost_side_effect
            patches.append(mock.patch("backend.engine.deep_budget.cost_of_spend",
                                      cost_mock, create=True))
        else:
            patches.append(mock.patch("backend.engine.deep_budget.cost_of_spend",
                                      None, create=True))
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        return job_defs._deep_budget_for_report()

    def test_cost_is_taken_from_the_pricer(self):
        budget = self._report({"tokens": 2570600, "calls": 5, "unavailable": False})
        self.assertEqual(budget["cost"], 10.66)
        self.assertIn("≈10.66 元", job_defs.format_deep_budget(budget))

    def test_pricer_failure_only_drops_the_segment(self):
        budget = self._report({"tokens": 2570600, "calls": 5, "unavailable": False},
                              cost_side_effect=RuntimeError("boom"))
        self.assertIsNone(budget["cost"])
        self.assertEqual(job_defs.format_deep_budget(budget), LINE_NO_COST)

    def test_missing_pricer_is_tolerated(self):
        """老部署没有 ``cost_of_spend`` 时，预算行必须与今天完全一样。"""
        budget = self._report({"tokens": 2570600, "calls": 5, "unavailable": False},
                              cost_present=False)
        self.assertIsNone(budget["cost"])
        self.assertEqual(job_defs.format_deep_budget(budget), LINE_NO_COST)

    def test_unavailable_spend_short_circuits(self):
        budget = self._report({"tokens": 0, "calls": 0, "unavailable": True})
        self.assertTrue(budget["unavailable"])
        self.assertNotIn("cost", budget)


if __name__ == "__main__":
    unittest.main()
