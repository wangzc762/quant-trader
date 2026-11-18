# -*- coding: utf-8 -*-
"""日报「深度分析预算」行里的年化推理成本段（第 13 轮 analyze 的产物）。

背景：深度分析（LLM）最近 30 天花了 87.83 元，账户总资产 5,582 元 —— 折成年化
约 19%/年，而策略期望毛收益约 7%/年。这个数字此前只存在于分析日志里，日报读者
看不见。本文件钉住四件事：

1. ``_burn_rate_segment``：纯函数。年化 = ``cost / days * 365``、占比 = 年化 /
   ``nav * 100``；``pct < 1`` 时保留一位小数（``≈0.4%/年``），否则取整
   （``≈19%/年``）。``None`` / 非 dict / 布尔 / 非数值 / ``NaN`` / ``inf`` /
   ``nav <= 0`` / ``cost < 0`` / ``days <= 0`` 一律返回 ``""``；
2. ``_burn_rate_info``：两个库（Mongo 账本 + MySQL 权益快照）任一读不到就返回
   ``None``，任何异常只记 debug、绝不抛；先读账本，读不到就不再白连 MySQL；
3. ``_deep_budget_for_report``：``burn_rate`` 是**可选键** —— 算不出来时根本
   不存在，老输出的键集合与字节都不变；
4. ``format_deep_budget``：段落在「周/月之后、``⚠`` 之前」，且只在带今日金额
   的两个形态（已设限额 / 未设限）里出现；空串时整行逐字节不变。

全部是纯函数 + mock：不连 Mongo、不连 MySQL、不发网络。跑法：

    .venv\\Scripts\\python.exe -m unittest backend.tests.test_job_defs_burn_rate -v
"""
import math
import sys
import types
import unittest
from unittest import mock

import backend
import backend.engine
from backend import job_defs


#: 87.83 / 30 * 365 = 1068.60 元/年；1068.60 / 5582.36 = 19.14% → 19%。
SEGMENT = "｜成本≈19%/年（资产 5,582.36 元，近 30 天 87.83 元）"
#: 176.5 / 30 * 365 = 2147.42 元/年；2147.42 / 5582.36 = 38.47% → 38%。
BIG_SEGMENT = "｜成本≈38%/年（资产 5,582.36 元，近 30 天 176.50 元）"
#: 极小的占比不能被舍成 0%：267,149.50 元资产 / 87.83 元 → 0.4000…% → 0.4%。
SMALL_SEGMENT = "｜成本≈0.4%/年（资产 267,149.50 元，近 30 天 87.83 元）"

NAV = 5582.36
COST = 87.83
INFO = {"nav": NAV, "cost": COST, "days": 30}

#: 「已设限额」形态的骨架：今日 11 次调用 / 8.05 元，用量 44%（不触发告警）。
BASE = {
    "limit_tokens": 600_000,
    "used_tokens": 264_498,
    "remaining_tokens": 335_502,
    "calls": 11,
    "cost": 8.05,
}
OLD_LINE = ("深度分析预算：已用 264,498 / 600,000 token（剩余 335,502），"
            "今日 11 次调用｜≈8.05 元")
#: 高用量形态（≥ 90%）：用来验证「成本段在告警之前」。
HIGH = dict(BASE, used_tokens=1_661_262, remaining_tokens=0, calls=28)
OLD_HIGH_LINE = ("深度分析预算：已用 1,661,262 / 600,000 token（剩余 0），"
                 "今日 28 次调用｜≈8.05 元")
WARNING = "\u3000\u26a0 接近上限"

_MISSING = object()


class JobBurnRateSegmentTest(unittest.TestCase):
    """`_burn_rate_segment`：算术、百分比精度、以及一条都不许信的脏输入。"""

    def test_normal_case_is_nineteen_percent(self):
        # 87.83 / 30 * 365 = 1068.598…；/ 5582.36 = 19.14% → 取整 19%。
        self.assertEqual(job_defs._burn_rate_segment(dict(INFO)), SEGMENT)
        self.assertIn("≈19%/年", job_defs._burn_rate_segment(dict(INFO)))

    def test_double_cost_is_38_percent(self):
        # 176.5 / 30 * 365 = 2147.416…；/ 5582.36 = 38.47% → 取整 38%。
        segment = job_defs._burn_rate_segment({"nav": NAV, "cost": 176.5})
        self.assertEqual(segment, BIG_SEGMENT)
        self.assertIn("≈38%/年", segment)
        self.assertIn("176.50 元", segment)

    def test_below_one_percent_keeps_one_decimal(self):
        # 小账户折成年化可能不到 1%：一位小数避免整段被写成「0%/年」。
        segment = job_defs._burn_rate_segment({"nav": 267_149.5, "cost": COST})
        self.assertEqual(segment, SMALL_SEGMENT)
        self.assertEqual(segment, job_defs._burn_rate_segment(
            {"nav": 267_149.5, "cost": COST, "days": 30}))

    def test_just_under_one_percent_still_has_a_digit(self):
        # 1068.60 / 558,236 = 0.19% → 0.2%（一位小数），不是 0%。
        segment = job_defs._burn_rate_segment({"nav": 558_236, "cost": COST})
        self.assertEqual(segment, "｜成本≈0.2%/年（资产 558,236.00 元，"
                                  "近 30 天 87.83 元）")

    def test_at_or_above_one_percent_drops_the_decimal(self):
        # pct ≈ 2.0000006（≥ 1）：取整成「2%」，不写「2.0%」。
        segment = job_defs._burn_rate_segment({"nav": 53_429.9, "cost": COST})
        self.assertIn("≈2%/年", segment)
        self.assertNotIn("2.0%", segment)

    def test_zero_cost_is_a_valid_reading(self):
        # 窗口内一分钱没花是真实读数（不是缺值）：0.0%/年 也是信息。
        segment = job_defs._burn_rate_segment({"nav": NAV, "cost": 0})
        self.assertEqual(segment, "｜成本≈0.0%/年（资产 5,582.36 元，"
                                  "近 30 天 0.00 元）")

    def test_days_default_to_thirty(self):
        self.assertEqual(job_defs._burn_rate_segment({"nav": NAV, "cost": COST}),
                         job_defs._burn_rate_segment(
                             {"nav": NAV, "cost": COST, "days": 30}))

    def test_custom_window_is_used_in_both_math_and_wording(self):
        # 10 元 / 7 天 * 365 = 521.43 元/年；/ 5582.36 = 9.34% → 9%。
        segment = job_defs._burn_rate_segment(
            {"nav": NAV, "cost": 10, "days": 7})
        self.assertEqual(segment, "｜成本≈9%/年（资产 5,582.36 元，"
                                  "近 7 天 10.00 元）")

    def test_amounts_use_thousands_separators(self):
        segment = job_defs._burn_rate_segment(
            {"nav": 1_234_567.89, "cost": 1_234.5, "days": 30})
        self.assertIn("资产 1,234,567.89 元", segment)
        self.assertIn("1,234.50 元", segment)

    def test_untrusted_info_is_silently_dropped(self):
        cases = (
            None, "", 123, 87.83, True, [], (), set(), {}, {"nav": NAV},
            {"cost": COST},
            {"nav": 0, "cost": COST},
            {"nav": -1, "cost": COST},
            {"nav": -0.01, "cost": COST},
            {"nav": "5582.36", "cost": COST},
            {"nav": True, "cost": COST},
            {"nav": False, "cost": COST},
            {"nav": math.nan, "cost": COST},
            {"nav": math.inf, "cost": COST},
            {"nav": -math.inf, "cost": COST},
            {"nav": NAV, "cost": None},
            {"nav": NAV, "cost": "87.83"},
            {"nav": NAV, "cost": True},
            {"nav": NAV, "cost": False},
            {"nav": NAV, "cost": math.nan},
            {"nav": NAV, "cost": math.inf},
            {"nav": NAV, "cost": -math.inf},
            {"nav": NAV, "cost": -0.01},
            {"nav": NAV, "cost": -100},
            {"nav": NAV, "cost": COST, "days": 0},
            {"nav": NAV, "cost": COST, "days": -1},
            {"nav": NAV, "cost": COST, "days": "30"},
            {"nav": NAV, "cost": COST, "days": True},
            {"nav": NAV, "cost": COST, "days": math.nan},
            {"nav": NAV, "cost": COST, "days": math.inf},
            {"nav": NAV, "cost": COST, "days": None},
        )
        for info in cases:
            with self.subTest(info=info):
                self.assertEqual(job_defs._burn_rate_segment(info), "")

    def test_overflowing_annual_cost_is_dropped(self):
        # cost 极大时年化会溢出成 inf：宁可没有，也不写「≈inf%/年」。
        for cost in (1e308, sys.float_info.max):
            with self.subTest(cost=cost):
                self.assertEqual(
                    job_defs._burn_rate_segment({"nav": 1.0, "cost": cost}), "")


class JobBurnRateInfoTest(unittest.TestCase):
    """`_burn_rate_info`：两个库的接线与降级（Mongo / MySQL 都不连）。"""

    ROWS = [{"record_date": "2026-11-17", "total_assets": NAV}]

    def _info(self, *, rows=_MISSING, mysql_side_effect=None, cost=COST,
              cost_side_effect=None, cost_present=True, mysql_present=True,
              mysql=None):
        """跑一次 ``_burn_rate_info``，返回 ``(结果, mysql 桩, deep_budget 桩)``。

        ``from backend import mysql_db`` 这个惰性 import 有坑（本仓库踩过两次）：
        既要 ``patch.dict(sys.modules, …)`` 让「模块已导入」的路径拿到桩，也要
        ``patch.object(backend, "mysql_db", …)`` 让「包属性」这条路径也拿到桩。
        两边都打，测试才不取决于本次进程里是否已经 import 过真模块。

        ``backend.engine`` 同理：``deep_budget`` 子模块未必已被导入（本模块的
        惰性 import 才会拉起它），所以打桩要 ``create=True``。
        """
        if mysql is None:
            mysql = types.SimpleNamespace()
            if mysql_present:
                getter = mock.Mock(return_value=self.ROWS if rows is _MISSING
                                   else rows)
                if mysql_side_effect is not None:
                    getter.side_effect = mysql_side_effect
                mysql.get_daily_equity = getter
        budget = types.SimpleNamespace()
        if cost_present:
            getter = mock.Mock(return_value=cost)
            if cost_side_effect is not None:
                getter.side_effect = cost_side_effect
            budget.cost_between = getter
        with mock.patch.dict(sys.modules, {"backend.mysql_db": mysql}), \
                mock.patch.object(backend, "mysql_db", mysql, create=True), \
                mock.patch.object(backend.engine, "deep_budget", budget,
                                  create=True):
            info = job_defs._burn_rate_info()
        return info, mysql, budget

    def test_happy_path_returns_nav_cost_and_window(self):
        info, mysql, budget = self._info()
        self.assertEqual(info, {"nav": NAV, "cost": COST, "days": 30})
        self.assertEqual(budget.cost_between.call_args, mock.call(30))
        mysql.get_daily_equity.assert_called_once_with(1)
        # 端到端：info 直接能喂给展示层。
        self.assertEqual(job_defs._burn_rate_segment(info), SEGMENT)

    def test_latest_row_wins(self):
        # get_daily_equity 按日期升序返回，最近一行是最后一个。
        rows = [{"record_date": "2026-11-16", "total_assets": 5_000.0},
                {"record_date": "2026-11-17", "total_assets": NAV}]
        info, _mysql, _budget = self._info(rows=rows)
        self.assertEqual(info["nav"], NAV)

    def test_mongo_read_failure_returns_none(self):
        for exc in (RuntimeError("mongo down"), ConnectionError("boom")):
            with self.subTest(exc=type(exc).__name__):
                info, _mysql, _budget = self._info(cost_side_effect=exc)
                self.assertIsNone(info)

    def test_unreadable_ledger_returns_none(self):
        # ``None`` 是「读不到账」，不是 0 元 —— 年化成本必须整段消失。
        info, _mysql, _budget = self._info(cost=None)
        self.assertIsNone(info)

    def test_missing_cost_between_is_tolerated(self):
        info, _mysql, _budget = self._info(cost_present=False)
        self.assertIsNone(info)

    def test_dirty_cost_values_are_rejected(self):
        for cost in (True, False, "87.83", math.nan, math.inf, -math.inf,
                     -0.01, -100, [87.83], {"cost": COST}):
            with self.subTest(cost=cost):
                info, _mysql, _budget = self._info(cost=cost)
                self.assertIsNone(info)

    def test_zero_cost_is_kept(self):
        info, _mysql, _budget = self._info(cost=0)
        self.assertEqual(info, {"nav": NAV, "cost": 0.0, "days": 30})
        self.assertIsInstance(info["cost"], float)

    def test_mysql_failure_returns_none(self):
        for exc in (RuntimeError("mysql down"), OSError("refused")):
            with self.subTest(exc=type(exc).__name__):
                info, _mysql, _budget = self._info(mysql_side_effect=exc)
                self.assertIsNone(info)

    def test_missing_get_daily_equity_is_tolerated(self):
        info, _mysql, _budget = self._info(mysql_present=False)
        self.assertIsNone(info)

    def test_empty_history_returns_none(self):
        for rows in ([], None):
            with self.subTest(rows=rows):
                info, _mysql, _budget = self._info(rows=rows)
                self.assertIsNone(info)

    def test_unusable_nav_is_rejected(self):
        for value in (_MISSING, None, 0, 0.0, -1, "5582.36", True, False,
                      math.nan, math.inf, -math.inf):
            row = {"record_date": "2026-11-17"}
            if value is not _MISSING:
                row["total_assets"] = value
            with self.subTest(value=value):
                info, _mysql, _budget = self._info(rows=[row])
                self.assertIsNone(info)

    def test_non_mapping_rows_are_tolerated(self):
        for rows in ([{"record_date": "2026-11-17"}], ["5582.36"], [None],
                     [[NAV]]):
            with self.subTest(rows=rows):
                info, _mysql, _budget = self._info(rows=rows)
                self.assertIsNone(info)

    def test_failures_are_logged_at_debug_only(self):
        # 降级绝不能是静默的（排查时要看得到），但也绝不能是 warning（那是噪声）。
        with self.assertLogs("backend.job_defs", level="DEBUG") as logs:
            info, _mysql, _budget = self._info(cost_side_effect=RuntimeError("x"))
        self.assertIsNone(info)
        self.assertTrue(any("年化成本段" in line for line in logs.output),
                        logs.output)

    def test_unreadable_ledger_never_touches_mysql(self):
        # 先读账：账都读不到就不必再白连一次 MySQL（无库环境下每次要等超时）。
        mysql = types.SimpleNamespace(get_daily_equity=mock.Mock(return_value=[
            {"total_assets": NAV}]))
        info, mysql_stub, _budget = self._info(cost=None, mysql=mysql)
        self.assertIsNone(info)
        mysql_stub.get_daily_equity.assert_not_called()


class JobBurnRateLineTest(unittest.TestCase):
    """`format_deep_budget`：位置、四形态、以及「没有就逐字节不变」。"""

    ETA = "｜按最近 p90 ≈ 还能跑 0 次（今日深度分析已停止，其余候选只做快速分析）"

    def test_absent_key_is_byte_identical(self):
        self.assertEqual(job_defs.format_deep_budget(dict(BASE, burn_rate=None)),
                         OLD_LINE)
        self.assertEqual(job_defs.format_deep_budget(dict(BASE)), OLD_LINE)

    def test_segment_sits_before_warning(self):
        # 高用量形态（≥ 90%）才带告警：成本段必须落在告警之前、今日金额之后。
        line = job_defs.format_deep_budget(dict(HIGH, burn_rate=dict(INFO)))
        self.assertEqual(line, OLD_HIGH_LINE + SEGMENT + WARNING)
        self.assertLess(line.index("｜≈8.05 元"), line.index("成本≈19%/年"))
        self.assertLess(line.index("成本≈19%/年"), line.index("接近上限"))

    def test_full_order_today_period_burn_warning_eta(self):
        budget = dict(HIGH, week_cost=48.69, month_cost=87.83,
                      eta_segment=self.ETA, burn_rate=dict(INFO))
        line = job_defs.format_deep_budget(budget)
        self.assertEqual(
            line,
            "深度分析预算：已用 1,661,262 / 600,000 token（剩余 0），"
            "今日 28 次调用｜≈8.05 元｜本周≈48.69 元、本月≈87.83 元"
            + SEGMENT + WARNING + self.ETA)
        self.assertLess(line.index("本月"), line.index("成本≈19%/年"))
        self.assertLess(line.index("成本≈19%/年"), line.index("接近上限"))
        self.assertLess(line.index("接近上限"), line.index("还能跑 0 次"))

    def test_week_month_come_before_burn_rate(self):
        budget = dict(BASE, week_cost=48.69, month_cost=87.83,
                      burn_rate=dict(INFO))
        line = job_defs.format_deep_budget(budget)
        self.assertTrue(line.endswith(SEGMENT), line)
        self.assertLess(line.index("本周"), line.index("成本≈19%/年"))

    def test_unlimited_form_carries_the_segment(self):
        # 「未设限」也是有今日金额的形态：同样拼这一段（紧随今日金额之后）。
        budget = {"limit_tokens": 0, "used_tokens": 100, "calls": 1,
                  "cost": 8.05, "burn_rate": dict(INFO)}
        self.assertEqual(
            job_defs.format_deep_budget(budget),
            "深度分析预算：未设限（今日已用 100 token，1 次调用）"
            "｜≈8.05 元" + SEGMENT)

    def test_unlimited_form_puts_burn_rate_before_eta(self):
        budget = {"limit_tokens": 0, "used_tokens": 100, "calls": 1,
                  "cost": 8.05, "burn_rate": dict(INFO),
                  "eta_segment": self.ETA}
        line = job_defs.format_deep_budget(budget)
        self.assertTrue(line.endswith(self.ETA))
        self.assertLess(line.index("成本≈19%/年"), line.index("还能跑 0 次"))

    def test_other_forms_never_carry_the_segment(self):
        """今日尚未使用 / 暂时不可读 / 限额未知：没有金额语境，一个字都不加。"""
        forms = {
            "今日尚未使用": {"limit_tokens": 600_000, "used_tokens": 0,
                             "calls": 0},
            "限额未知": {"used_tokens": 264_498, "calls": 11, "cost": 8.05},
            "暂时不可读": {"unavailable": True, "reason": "mongo down",
                           "cost": 8.05},
        }
        for label, budget in forms.items():
            with self.subTest(form=label):
                old = job_defs.format_deep_budget(dict(budget))
                new = job_defs.format_deep_budget(dict(budget,
                                                       burn_rate=dict(INFO)))
                self.assertNotIn("成本≈", new)
                self.assertEqual(new, old)

    def test_dirty_burn_rate_values_are_byte_identical(self):
        dirty = (None, "", "x", [], {}, (), 19.1, True,
                 {"nav": 0, "cost": COST}, {"nav": NAV, "cost": -1},
                 {"nav": NAV, "cost": math.nan}, {"nav": NAV, "cost": math.inf},
                 {"nav": "5582.36", "cost": COST},
                 {"nav": NAV, "cost": COST, "days": 0})
        for value in dirty:
            with self.subTest(value=value):
                self.assertEqual(
                    job_defs.format_deep_budget(dict(BASE, burn_rate=value)),
                    OLD_LINE)

    def test_non_dict_budget_is_still_safe(self):
        # 展示路径从不抛：预算块本身类型不对时照旧输出「限额未知」形态。
        line = job_defs.format_deep_budget(None)
        self.assertIn("深度分析预算", line)
        self.assertNotIn("成本≈", line)


class JobBurnRateReportTest(unittest.TestCase):
    """`_deep_budget_for_report`：``burn_rate`` 是可选键，算不出来就不存在。"""

    KEYS = {"limit_tokens", "used_tokens", "remaining_tokens", "calls",
            "allow", "eta_segment", "cost", "week_cost", "month_cost",
            "unavailable"}

    def _report(self, *, burn_rate=_MISSING, burn_side_effect=None,
                read_limits_side_effect=None):
        patches = [
            mock.patch("backend.engine.deep_budget.read_limits",
                       side_effect=read_limits_side_effect,
                       return_value={"token_limit": 600_000,
                                     "call_limit": 0}),
            mock.patch("backend.engine.deep_budget.spend_today",
                       return_value={"tokens": 264_498, "calls": 11,
                                     "unavailable": False}),
            mock.patch("backend.engine.deep_budget.allow",
                       return_value={"allow": True, "tokens_left": 335_502}),
            mock.patch("backend.engine.deep_budget.cost_of_spend",
                       mock.Mock(return_value=8.05), create=True),
            # 周/月与 p90 尾段与本文件无关，且真算会连 Mongo：明确桩掉。
            mock.patch("backend.engine.deep_budget.week_cost", None),
            mock.patch("backend.engine.deep_budget.month_cost", None),
            mock.patch.object(job_defs, "_deep_eta_segment", return_value=""),
        ]
        burn = mock.Mock(return_value=None if burn_rate is _MISSING
                         else burn_rate)
        if burn_side_effect is not None:
            burn.side_effect = burn_side_effect
        self.burn = burn
        patches.append(mock.patch.object(job_defs, "_burn_rate_info", burn))
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        return job_defs._deep_budget_for_report()

    def test_key_is_added_when_computable(self):
        budget = self._report(burn_rate=dict(INFO))
        self.assertEqual(budget["burn_rate"], {"nav": NAV, "cost": COST,
                                               "days": 30})
        self.assertFalse(budget["unavailable"])
        # 既有键一个都不能变。
        self.assertEqual(budget["used_tokens"], 264_498)
        self.assertEqual(budget["calls"], 11)
        self.assertEqual(budget["cost"], 8.05)
        self.assertEqual(job_defs.format_deep_budget(budget),
                         OLD_LINE + SEGMENT)

    def test_key_is_absent_when_not_computable(self):
        for value in (None, ""):
            with self.subTest(value=value):
                budget = self._report(burn_rate=value)
                self.assertNotIn("burn_rate", budget)
                self.assertEqual(set(budget), self.KEYS)
                self.assertEqual(job_defs.format_deep_budget(budget), OLD_LINE)

    def test_burn_rate_failure_does_not_degrade_the_block(self):
        # _burn_rate_info 的契约是「永不抛」，但真抛了也只该少一段话。
        with self.assertLogs("backend.job_defs", level="DEBUG"):
            budget = self._report(burn_side_effect=RuntimeError("boom"))
        self.assertNotIn("burn_rate", budget)
        self.assertFalse(budget["unavailable"])
        self.assertEqual(set(budget), self.KEYS)
        self.assertEqual(job_defs.format_deep_budget(budget), OLD_LINE)

    def test_unavailable_block_never_carries_burn_rate(self):
        with self.assertLogs("backend.job_defs", level="WARNING"):
            budget = self._report(burn_rate=dict(INFO),
                                  read_limits_side_effect=RuntimeError(
                                      "mongo down"))
        self.assertEqual(set(budget), {"unavailable", "reason"})
        self.assertEqual(job_defs.format_deep_budget(budget),
                         "深度分析预算：暂时不可读（mongo down）")

    def test_report_asks_for_burn_rate_exactly_once_without_arguments(self):
        self._report(burn_rate=dict(INFO))
        self.burn.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
