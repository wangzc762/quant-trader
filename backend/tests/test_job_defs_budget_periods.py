# -*- coding: utf-8 -*-
"""日报「深度分析预算」行的本周/本月金额段，以及「还能跑 0 次」的结论句。

背景（第 40 轮）：日报只报「今天花了多少」，而 ``backend.engine.deep_budget``
早就有 ``week_cost()`` / ``month_cost()`` 能给出周/月窗口的金额，却没有任何地方
调用；另外「按最近 p90 ≈ 还能跑 0 次」读不出「今天深度分析已经停了、剩下的候选
只做快速分析」。本文件钉住三件事：

1. ``_period_segment`` / ``format_deep_budget``：周/月金额只在「今日金额之后、
   告警之前」出现；缺一个就只写一个；两个都不可用时整行与改动前**逐字节**相同
   （用同一份 dict 去掉新键做对照，而不是放宽成「包含即可」）；
2. ``_deep_eta_segment``：``left == 0`` 且 ``allow is False``（调度器确实不放行）
   才补一句「今日深度分析已停止，其余候选只做快速分析」；``left > 0``、``allow``
   为 ``True`` / 省略（不知道停没停）以及所有降级路径一个字都不加；
3. ``_deep_budget_for_report``：新键只做附注 —— 函数缺失 / 抛异常 / 脏值（``str``
   / ``NaN`` / ``inf`` / 负数 / ``bool``）都只写 ``None``，不影响其余键，也绝不
   把整块降级成「暂时不可读」。

全部是纯函数 + mock：不连 Mongo、不发网络。跑法：

    .venv\\Scripts\\python.exe -m unittest backend.tests.test_job_defs_budget_periods -v
"""
import math
import types
import unittest
from unittest import mock

import backend.engine
from backend import job_defs


BASE = {
    "limit_tokens": 600_000,
    "used_tokens": 2_570_600,
    "remaining_tokens": 0,
    "calls": 5,
    "allow": False,
}

COST = "｜≈10.66 元"
WARNING = "\u3000\u26a0 接近上限"
STOPPED = "（今日深度分析已停止，其余候选只做快速分析）"
ZERO_RUNS = "｜按最近 p90 ≈ 还能跑 0 次"


def _line(period: str = "", eta: str = "") -> str:
    """今日金额已定的整行骨架（900% 用量 → 告警必现，剩余 0）。

    ``period`` 是周/月段该出现的位置，``eta`` 是 p90 尾段该出现的位置 —— 两者
    都留成参数，测试里写死「改动前长什么样」，避免自己跟自己比。
    """
    return ("深度分析预算：已用 2,570,600 / 600,000 token（剩余 0），"
            "今日 5 次调用" + COST + period + WARNING + eta)


#: 不含周/月、也不含 p90 尾段的整行（改动前的样子）。
LINE_NO_PERIOD = _line()

LIMITS = {"token_limit": 600_000, "call_limit": 0}
SPEND = {"tokens": 2_570_600, "calls": 5, "failed": 0, "unavailable": False}
RESERVE = 480_000


def _fake_deep_budget(*, drop=(), **overrides):
    """只实现 ``_deep_eta_segment`` 所需入口的假模块。

    ``drop`` 用来模拟「函数缺失」（老部署 / 明确摘掉的桩）；``overrides`` 用来
    注入返回值或 ``Mock(side_effect=...)``。
    """
    module = types.SimpleNamespace(
        runs_left=lambda **kwargs: 3,
        reserve_from_history=lambda: RESERVE,
    )
    for name in drop:
        delattr(module, name)
    for name, value in overrides.items():
        setattr(module, name, value)
    return module


class JobDefsBudgetPeriodsSegmentTest(unittest.TestCase):
    """`_period_segment` / `_period_amount_text`：周、月各自独立判断。"""

    def test_both_values_render_week_then_month(self):
        self.assertEqual(job_defs._period_segment(20.82, 79.78),
                         "｜本周≈20.82 元、本月≈79.78 元")

    def test_two_decimals_with_thousands_separator(self):
        self.assertEqual(job_defs._period_segment(1234.5, 2048),
                         "｜本周≈1,234.50 元、本月≈2,048.00 元")

    def test_zero_is_a_valid_amount(self):
        """0 元是「这个窗口还没花钱」的真实信息，不是缺值（与今日金额段同口径）。"""
        self.assertEqual(job_defs._period_segment(0.0, 0),
                         "｜本周≈0.00 元、本月≈0.00 元")

    def test_only_week_is_written(self):
        self.assertEqual(job_defs._period_segment(20.82, None), "｜本周≈20.82 元")

    def test_only_month_is_written(self):
        self.assertEqual(job_defs._period_segment(None, 79.78), "｜本月≈79.78 元")

    def test_unusable_values_are_silently_dropped(self):
        dirty = (None, True, False, "20.82", b"20.82", [], {},
                 math.nan, math.inf, -math.inf, -0.01, -100)
        for value in dirty:
            with self.subTest(position="week", value=value):
                self.assertEqual(job_defs._period_segment(value, None), "")
            with self.subTest(position="month", value=value):
                self.assertEqual(job_defs._period_segment(None, value), "")
            with self.subTest(position="both", value=value):
                self.assertEqual(job_defs._period_segment(value, value), "")

    def test_dirty_side_does_not_hide_the_valid_one(self):
        self.assertEqual(job_defs._period_segment("20.82", 79.78),
                         "｜本月≈79.78 元")
        self.assertEqual(job_defs._period_segment(20.82, math.nan),
                         "｜本周≈20.82 元")

    def test_amount_text_has_no_unit_no_separator(self):
        self.assertEqual(job_defs._period_amount_text(20.82), "20.82")
        self.assertEqual(job_defs._period_amount_text(0), "0.00")
        self.assertEqual(job_defs._period_amount_text(None), "")
        self.assertEqual(job_defs._period_amount_text(True), "")


class JobDefsBudgetPeriodsLineTest(unittest.TestCase):
    """`format_deep_budget`：位置、单值、逐字节不变、三分支不写周/月。"""

    def test_both_costs_sit_between_today_cost_and_warning(self):
        line = job_defs.format_deep_budget(
            dict(BASE, cost=10.66, week_cost=20.82, month_cost=79.78))
        self.assertEqual(line, _line("｜本周≈20.82 元、本月≈79.78 元"))
        self.assertLess(line.index(COST), line.index("本周"))
        self.assertLess(line.index("本月"), line.index("接近上限"))

    def test_eta_segment_still_ends_the_line(self):
        eta = ZERO_RUNS + STOPPED
        line = job_defs.format_deep_budget(dict(
            BASE, cost=10.66, week_cost=20.82, month_cost=79.78,
            eta_segment=eta))
        self.assertEqual(line, _line("｜本周≈20.82 元、本月≈79.78 元", eta))
        self.assertTrue(line.endswith(eta))

    def test_only_week(self):
        line = job_defs.format_deep_budget(
            dict(BASE, cost=10.66, week_cost=20.82))
        self.assertEqual(line, _line("｜本周≈20.82 元"))
        self.assertNotIn("本月", line)

    def test_only_month(self):
        line = job_defs.format_deep_budget(
            dict(BASE, cost=10.66, month_cost=79.78))
        self.assertEqual(line, _line("｜本月≈79.78 元"))
        self.assertNotIn("本周", line)

    def test_period_survives_without_todays_cost(self):
        """今日金额算不出来时，周/月仍独立成立：紧随调用次数之后。"""
        line = job_defs.format_deep_budget(dict(BASE, week_cost=20.82))
        self.assertEqual(
            line,
            "深度分析预算：已用 2,570,600 / 600,000 token（剩余 0），"
            "今日 5 次调用｜本周≈20.82 元" + WARNING)

    def test_absent_or_dirty_is_byte_identical_to_the_old_line(self):
        """键缺失 / 两个 None / 脏值：输出与同一 dict 删掉新键后逐字节相同。"""
        control = dict(BASE, cost=10.66)   # 改动前的 dict，没有 week_cost/month_cost
        expected = job_defs.format_deep_budget(control)
        self.assertEqual(expected, LINE_NO_PERIOD)
        cases = (
            {},
            {"week_cost": None, "month_cost": None},
            {"week_cost": "20.82", "month_cost": "79.78"},
            {"week_cost": math.nan, "month_cost": math.inf},
            {"week_cost": -0.01, "month_cost": -100},
            {"week_cost": True, "month_cost": False},
            {"week_cost": [20.82], "month_cost": {"cost": 79.78}},
        )
        for extra in cases:
            with self.subTest(extra=extra):
                self.assertEqual(
                    job_defs.format_deep_budget(dict(control, **extra)), expected)

    def test_three_other_branches_never_carry_periods(self):
        """今日尚未使用 / 未设限 / 限额未知：三个分支既无今日金额也无周月。"""
        branches = (
            ("今日尚未使用",
             {"limit_tokens": 600_000, "used_tokens": 0, "calls": 0}),
            ("未设限",
             {"limit_tokens": 0, "used_tokens": 2_570_600, "calls": 5}),
            ("限额未知",
             {"used_tokens": 2_570_600, "calls": 5}),
        )
        for label, budget in branches:
            with self.subTest(branch=label):
                old = job_defs.format_deep_budget(dict(budget, cost=10.66))
                new = job_defs.format_deep_budget(dict(
                    budget, cost=10.66, week_cost=20.82, month_cost=79.78))
                self.assertIn(label, new)
                self.assertNotIn("本周", new)
                self.assertNotIn("本月", new)
                self.assertEqual(new, old)

    def test_unavailable_line_never_carries_periods(self):
        budget = {"unavailable": True, "reason": "mongo down",
                  "cost": 10.66, "week_cost": 20.82, "month_cost": 79.78}
        self.assertEqual(job_defs.format_deep_budget(budget),
                         "深度分析预算：暂时不可读（mongo down）")


class JobDefsBudgetPeriodsZeroRunsTest(unittest.TestCase):
    """`_deep_eta_segment`：0 次且 ``allow is False`` 才是「今天已经停了」。"""

    def _segment(self, module) -> str:
        with mock.patch.object(backend.engine, "deep_budget", module):
            # SPEND 已用 2,570,600 / 限额 600,000：对这份账本真 ``allow()`` 判
            # False。结论句要求 ``left == 0`` **且** ``allow is False``（见
            # ``JobDefsBudgetEtaAllowTest``）：``left`` 是按 p90 单次成本整除
            # 出来的，账上还有钱但不够一次 p90 时也是 0，调度器却还在跑。
            return job_defs._deep_eta_segment(LIMITS, SPEND, allow=False)

    def test_zero_runs_explains_that_deep_analysis_stopped(self):
        module = _fake_deep_budget(runs_left=lambda **kwargs: 0)
        self.assertEqual(self._segment(module), ZERO_RUNS + STOPPED)

    def test_positive_runs_do_not_carry_the_conclusion(self):
        for left in (1, 3, 99):
            with self.subTest(left=left):
                module = _fake_deep_budget(runs_left=lambda **kwargs: left)
                segment = self._segment(module)
                self.assertEqual(segment, f"｜按最近 p90 ≈ 还能跑 {left} 次")
                self.assertNotIn("今日深度分析已停止", segment)

    def test_conclusion_reaches_the_whole_line(self):
        eta = ZERO_RUNS + STOPPED
        line = job_defs.format_deep_budget(
            dict(BASE, cost=10.66, eta_segment=eta))
        self.assertEqual(line, _line(eta=eta))
        self.assertTrue(line.endswith(STOPPED))

    def test_degraded_paths_never_get_the_conclusion(self):
        cases = {
            "missing runs_left": _fake_deep_budget(drop=("runs_left",)),
            "missing reserve": _fake_deep_budget(drop=("reserve_from_history",)),
            "runs_left raises": _fake_deep_budget(
                runs_left=mock.Mock(side_effect=RuntimeError("boom"))),
            "reserve raises": _fake_deep_budget(
                reserve_from_history=mock.Mock(side_effect=RuntimeError("boom"))),
            "negative": _fake_deep_budget(runs_left=lambda **kwargs: -1),
            "bool true": _fake_deep_budget(runs_left=lambda **kwargs: True),
            "bool false": _fake_deep_budget(runs_left=lambda **kwargs: False),
            "float": _fake_deep_budget(runs_left=lambda **kwargs: 0.0),
            "string": _fake_deep_budget(runs_left=lambda **kwargs: "0"),
            "none": _fake_deep_budget(runs_left=lambda **kwargs: None),
        }
        for label, module in cases.items():
            with self.subTest(case=label):
                self.assertEqual(self._segment(module), "")


class JobDefsBudgetPeriodsReportTest(unittest.TestCase):
    """`_deep_budget_for_report`：新键只是附注，失败不拖垮整块。"""

    SPEND = {"tokens": 2_570_600, "calls": 5, "unavailable": False}

    def _report(self, *, week=None, month=None, week_side_effect=None,
                month_side_effect=None):
        week_mock = mock.Mock(return_value=week)
        if week_side_effect is not None:
            week_mock.side_effect = week_side_effect
        month_mock = mock.Mock(return_value=month)
        if month_side_effect is not None:
            month_mock.side_effect = month_side_effect
        patches = [
            mock.patch("backend.engine.deep_budget.read_limits",
                       return_value={"token_limit": 600_000, "call_limit": 0}),
            mock.patch("backend.engine.deep_budget.spend_today",
                       return_value=dict(self.SPEND)),
            mock.patch("backend.engine.deep_budget.allow",
                       return_value={"allow": False, "tokens_left": 0}),
            mock.patch("backend.engine.deep_budget.cost_of_spend",
                       mock.Mock(return_value=10.66), create=True),
            mock.patch("backend.engine.deep_budget.week_cost", week_mock),
            mock.patch("backend.engine.deep_budget.month_cost", month_mock),
            # 年化成本段（近 30 天花费）与本文件无关，且真算会连 Mongo：
            # 每个用例多 6~7 秒 DNS 超时。桩成 None = 这一段不出现，
            # 与「没有这个功能」逐字节相同。
            mock.patch("backend.engine.deep_budget.cost_between",
                       return_value=None, create=True),
            # p90 尾段与本文件无关，且真算会连 Mongo：直接桩成空。
            mock.patch.object(job_defs, "_deep_eta_segment", return_value=""),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        return job_defs._deep_budget_for_report()

    def test_both_costs_are_carried_into_the_budget(self):
        budget = self._report(week=20.82, month=79.78)
        self.assertEqual(budget["week_cost"], 20.82)
        self.assertEqual(budget["month_cost"], 79.78)
        self.assertFalse(budget["unavailable"])
        # 只加了两个键，没有第三个。
        self.assertEqual(set(budget), {
            "limit_tokens", "used_tokens", "remaining_tokens", "calls",
            "allow", "eta_segment", "cost", "week_cost", "month_cost",
            "unavailable"})
        # 既有键一个都不能变。
        self.assertEqual(budget["cost"], 10.66)
        self.assertEqual(budget["limit_tokens"], 600_000)
        self.assertEqual(budget["used_tokens"], 2_570_600)
        self.assertEqual(budget["remaining_tokens"], 0)
        self.assertEqual(budget["calls"], 5)
        self.assertFalse(budget["allow"])
        self.assertEqual(job_defs.format_deep_budget(budget),
                         _line("｜本周≈20.82 元、本月≈79.78 元"))

    def test_one_missing_cost_keeps_the_other(self):
        week_only = self._report(week=20.82, month=None)
        self.assertEqual(week_only["week_cost"], 20.82)
        self.assertIsNone(week_only["month_cost"])
        self.assertEqual(job_defs.format_deep_budget(week_only),
                         _line("｜本周≈20.82 元"))

        month_only = self._report(week=None, month=79.78)
        self.assertIsNone(month_only["week_cost"])
        self.assertEqual(month_only["month_cost"], 79.78)
        self.assertEqual(job_defs.format_deep_budget(month_only),
                         _line("｜本月≈79.78 元"))

    def test_week_failure_only_nulls_that_key(self):
        budget = self._report(week=0.0, month=79.78,
                              week_side_effect=RuntimeError("boom"))
        self.assertIsNone(budget["week_cost"])
        self.assertEqual(budget["month_cost"], 79.78)
        self.assertFalse(budget["unavailable"])
        self.assertEqual(budget["used_tokens"], 2_570_600)
        self.assertEqual(job_defs.format_deep_budget(budget),
                         _line("｜本月≈79.78 元"))

    def test_month_failure_only_nulls_that_key(self):
        budget = self._report(week=20.82, month=0.0,
                              month_side_effect=RuntimeError("boom"))
        self.assertIsNone(budget["month_cost"])
        self.assertEqual(budget["week_cost"], 20.82)
        self.assertFalse(budget["unavailable"])
        self.assertEqual(job_defs.format_deep_budget(budget),
                         _line("｜本周≈20.82 元"))

    def test_missing_functions_are_tolerated(self):
        """老部署的 deep_budget 没有 week_cost/month_cost：只少一段话。"""
        fake = types.SimpleNamespace(
            read_limits=lambda: {"token_limit": 600_000, "call_limit": 0},
            spend_today=lambda: dict(self.SPEND),
            allow=lambda spend, limits: {"allow": False, "tokens_left": 0},
            cost_of_spend=lambda spend: 10.66,
        )
        with mock.patch.object(backend.engine, "deep_budget", fake), \
                mock.patch.object(job_defs, "_deep_eta_segment", return_value=""):
            budget = job_defs._deep_budget_for_report()
        self.assertIsNone(budget["week_cost"])
        self.assertIsNone(budget["month_cost"])
        self.assertFalse(budget["unavailable"])
        self.assertEqual(job_defs.format_deep_budget(budget), LINE_NO_PERIOD)

    def test_dirty_return_values_are_nulled(self):
        for value in ("20.82", math.nan, math.inf, -math.inf, -0.01, True,
                      False, None):
            with self.subTest(value=value):
                budget = self._report(week=value, month=79.78)
                self.assertIsNone(budget["week_cost"])
                self.assertEqual(budget["month_cost"], 79.78)

    def test_zero_is_kept_as_zero_float(self):
        budget = self._report(week=0, month=0)
        self.assertEqual(budget["week_cost"], 0.0)
        self.assertEqual(budget["month_cost"], 0.0)
        self.assertIsInstance(budget["week_cost"], float)

    def test_unavailable_branch_keeps_the_old_dict(self):
        """整块降级时仍只有 unavailable/reason 两个键 —— 新键不许混进去。"""
        patches = [
            mock.patch("backend.engine.deep_budget.read_limits",
                       side_effect=RuntimeError("mongo down")),
            mock.patch("backend.engine.deep_budget.spend_today",
                       return_value=dict(self.SPEND)),
            mock.patch("backend.engine.deep_budget.allow",
                       return_value={"allow": False, "tokens_left": 0}),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        with self.assertLogs("backend.job_defs", level="WARNING"):
            budget = job_defs._deep_budget_for_report()
        self.assertEqual(set(budget), {"unavailable", "reason"})
        self.assertTrue(budget["unavailable"])
        self.assertEqual(job_defs.format_deep_budget(budget),
                         "深度分析预算：暂时不可读（mongo down）")


if __name__ == "__main__":
    unittest.main()
