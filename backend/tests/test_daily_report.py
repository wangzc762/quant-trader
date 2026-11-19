"""日报（daily_report）的状态口径。

曾经的真实表现：每个周末日报都是 `partial`，warnings 是「当日缺失阶段:
pre_market_sim,pre_market_real,close_price_sync,post_market_core,
post_market_data,signal_review」—— 周末这些任务本来就不排期，于是「partial」
变成常态，人就会开始忽略它。同一份代码被手动在盘中触发时，也会把还没到点的
盘后阶段记成缺失。

现在：非交易日 → skipped（写明原因）；只要求此刻本该跑完的阶段。
"""
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from backend import job_defs
from backend.engine.exec_metrics import summarize_decisions
from backend.job_defs import _job_daily_report, _stage_due
from backend.jobs import SHANGHAI
from backend.tests._report_order import assert_before


def _at(hour: int, minute: int) -> datetime:
    return datetime(2026, 10, 20, hour, minute, tzinfo=SHANGHAI)


def _run(job_id: str, status: str = "succeeded", day: str = None) -> dict:
    day = day or datetime.now(SHANGHAI).strftime("%Y-%m-%d")
    return {"job_id": job_id, "status": status, "started_at": f"{day}T09:00:00+08:00",
            "created_at": f"{day}T09:00:00+08:00"}


def _filled(**kwargs) -> dict:
    """已成交的买入决策记录（与 storage.list_signals 同形状）。"""
    base = {
        "action": "买入",
        "decision_stage": "executable",
        "decision_status": "AI确认，建议新开仓",
        "decision_reason": "",
        "exec_status": "filled",
    }
    base.update(kwargs)
    return base


def _lot_skip(**kwargs) -> dict:
    """「买不起一手」的买入决策记录。"""
    base = {
        "action": "买入",
        "decision_stage": "blocked",
        "decision_status": "资金不足以成手",
        "decision_reason": "可用资金 ¥5,000.00 不足以买入一手。",
        "exec_status": None,
    }
    base.update(kwargs)
    return base


class StageDueTest(unittest.TestCase):
    def test_post_market_not_due_at_noon(self):
        self.assertFalse(_stage_due("post_market_core", _at(11, 0)))
        self.assertFalse(_stage_due("post_market_data", _at(11, 0)))
        self.assertTrue(_stage_due("pre_market_sim", _at(11, 0)))

    def test_all_due_in_the_evening(self):
        for job_id in ("dependency_preflight", "pre_market_sim", "pre_market_real", "close_price_sync",
                       "post_market_core", "post_market_data", "signal_review",
                       "portfolio_review"):
            self.assertTrue(_stage_due(job_id, _at(17, 0)), job_id)

    def test_grace_window(self):
        # pre_market_sim 08:40 + 30 分钟宽限 → 09:05 才算该跑完
        self.assertFalse(_stage_due("pre_market_sim", _at(9, 0)))
        self.assertTrue(_stage_due("pre_market_sim", _at(9, 15)))

    def test_unknown_job_is_required(self):
        self.assertTrue(_stage_due("no_such_job", _at(3, 0)))


class StageTimesConsistencyTest(unittest.TestCase):
    def test_fallback_times_match_authoritative_schedule(self):
        """job_defs 里的兜底时点必须和 scheduler_service.DEFAULT_SCHEDULE 一致。"""
        try:
            from backend.scheduler_service import DEFAULT_SCHEDULE
        except Exception as e:                      # 本地可能没装 apscheduler
            self.skipTest(f"无 scheduler_service: {e}")
        for job_id, pair in job_defs._EXPECTED_STAGE_TIMES.items():
            spec = DEFAULT_SCHEDULE[job_id]
            self.assertEqual((int(spec["hour"]), int(spec["minute"])), pair, job_id)


class DailyReportStatusTest(unittest.TestCase):
    def _run(self, rows, *, trading_day=True, trusted=True, due=None):
        patches = [
            patch.object(job_defs, "_calendar_trusted", return_value=trusted),
            patch.object(job_defs, "_safe_is_trading_day", return_value=trading_day),
            patch("backend.scheduler_store.list_runs", return_value=rows),
            # 执行层统计会读 signals 表；这些用例只关心状态口径，打桩成「当日
            # 没有决策记录」，既不多一行日报，也不让单测去碰真库。
            patch("backend.storage.list_signals", return_value=[]),
            # 体检行与影子行都要读真库（Mongo/MySQL + 行情），本机没有库时会各等
            # 5s DNS 超时；这里只关心「状态口径与正文结构」，两行都打桩成空串，
            # 各自的正文行为由 test_job_defs_audit / test_job_defs_shadow 覆盖。
            patch.object(job_defs, "_audit_line_for_report", return_value=""),
            patch.object(job_defs, "_shadow_line_for_report", return_value=""),
            # 闸门统计（第 10 轮）要读指数日线并逐日判档位，本机同样会等超时。
            patch.object(job_defs, "_streak_line_for_report", return_value=""),
            patch.object(job_defs, "_result_line_for_report", return_value=""),
            # 漏斗行接在「今日结论」之后；状态口径用例里同样桩空串。
            patch.object(job_defs, "_funnel_line_for_report", return_value=""),
        ]
        if due is not None:
            patches.append(patch.object(job_defs, "_stage_due", side_effect=due))
        for p in patches:
            p.start()
        try:
            return _job_daily_report({"dry_run": False})
        finally:
            for p in patches:
                p.stop()

    def test_weekend_is_skipped_not_partial(self):
        result = self._run([], trading_day=False, trusted=True)
        self.assertEqual(result.status, "skipped")
        self.assertEqual(result.warnings, [])
        self.assertFalse(result.summary["trading_day"])
        self.assertIn("非交易日", result.summary["reason"])

    def test_untrusted_calendar_falls_back_to_old_semantics(self):
        result = self._run([], trading_day=False, trusted=False, due=lambda *a, **k: True)
        self.assertEqual(result.status, "partial")
        self.assertTrue(result.summary["missing"])

    def test_complete_trading_day_succeeds(self):
        rows = [_run(j) for j in ("dependency_preflight", "pre_market_sim", "pre_market_real", "close_price_sync",
                                  "post_market_core", "post_market_data", "signal_review",
                                  "portfolio_review")]
        result = self._run(rows, due=lambda *a, **k: True)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(result.summary["missing"], [])
        self.assertEqual(result.warnings, [])

    def test_missing_due_stage_is_partial(self):
        rows = [_run("pre_market_real")]
        result = self._run(rows, due=lambda job_id, now, grace_min=30: job_id == "pre_market_sim")
        self.assertEqual(result.status, "partial")
        self.assertEqual(result.summary["missing"], ["pre_market_sim"])
        self.assertIn("当日缺失阶段", result.warnings[0])

    def test_stage_not_due_yet_is_not_missing(self):
        result = self._run([], due=lambda *a, **k: False)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(result.summary["missing"], [])
        self.assertEqual(result.summary["due_stages"], [])

    def test_failed_job_is_partial_and_named(self):
        rows = [_run("post_market_core", status="failed")]
        result = self._run(rows, due=lambda *a, **k: False)
        self.assertEqual(result.status, "partial")
        self.assertEqual(result.summary["failed"], ["post_market_core"])
        self.assertIn("当日失败任务", result.warnings[0])

    def test_daily_report_does_not_count_itself(self):
        rows = [_run("daily_report", status="running")]
        result = self._run(rows, due=lambda *a, **k: False)
        self.assertEqual(result.status, "succeeded")
        self.assertNotIn("daily_report", result.summary["jobs"])
        self.assertEqual(result.summary["failed"], [])

    def test_metrics_count_today_runs(self):
        rows = [_run("pre_market_sim"), _run("post_market_core")]
        result = self._run(rows, due=lambda *a, **k: False)
        self.assertEqual(result.metrics["runs_today"], 2)


class ExecMetricsDailyReportTextTest(unittest.TestCase):
    """日报尾行的执行层统计：有统计才追加，没有时正文逐字节不变。"""

    def _text(self, **kwargs) -> str:
        return job_defs._daily_report_text(
            "2026-11-12", True, {"pre_market_sim": {"status": "succeeded"}},
            [], [], "", "", **kwargs)

    def _report(self, signals=(), *, storage_error=None):
        """跑一次 _job_daily_report：打桩日历、运行记录与 signals 取数。"""
        storage_patch = (
            patch("backend.storage.list_signals", side_effect=storage_error)
            if storage_error is not None
            else patch("backend.storage.list_signals", return_value=list(signals))
        )
        patches = [
            patch.object(job_defs, "_calendar_trusted", return_value=True),
            patch.object(job_defs, "_safe_is_trading_day", return_value=True),
            patch("backend.scheduler_store.list_runs", return_value=[]),
            patch.object(job_defs, "_stage_due", return_value=False),
            # 新闻质量与预算都要连 Mongo；这里只验证执行层这一行怎么传进去，
            # 打桩掉，既不改变断言对象，也不让单测等 DNS 超时。
            patch.object(job_defs, "_news_quality_for_report",
                         return_value=(None, "")),
            patch.object(job_defs, "_deep_budget_for_report",
                         return_value={"unavailable": True, "reason": "test"}),
            storage_patch,
            patch.object(job_defs, "_result_line_for_report", return_value=""),
            # 漏斗行与执行层统计读同一张 signals 表；本文件只验执行层统计，
            # 桩空串，避免它在真库里多出一行影响正文断言。
            patch.object(job_defs, "_funnel_line_for_report", return_value=""),
        ]
        for p in patches:
            p.start()
        try:
            return _job_daily_report({"dry_run": False})
        finally:
            for p in reversed(patches):
                p.stop()

    def test_text_without_stats_is_byte_identical(self):
        expected = ("2026-11-12 日报（交易日）\n"
                    "已运行任务 1 个；无缺失阶段")
        self.assertEqual(self._text(), expected)
        self.assertEqual(self._text(exec_stats=None), expected)
        self.assertEqual(self._text(exec_stats={}), expected)
        self.assertEqual(self._text(exec_stats=summarize_decisions([])), expected)
        # 不能多出尾随换行或空行（下游会整段展示这段文本）。
        self.assertFalse(self._text().endswith("\n"))
        self.assertEqual(len(self._text().splitlines()), 2)

    def test_exec_line_is_appended_after_existing_sections(self):
        stats = summarize_decisions([_filled(), _lot_skip()])
        text = self._text(exec_stats=stats)
        base = self._text()
        self.assertTrue(text.startswith(base))
        self.assertEqual(text, base + "\n" + "执行层：决策 2 条，成交 1 笔，买不起一手 1 次")
        lines = text.splitlines()
        self.assertIn("执行层：决策 2 条，成交 1 笔，买不起一手 1 次", lines)
        assert_before(self, lines, "已运行任务", "执行层：")

    def test_report_uses_today_signals_only(self):
        today = datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
        rows = [
            _lot_skip(created_at="2026-01-01 09:00:00"),      # 旧记录不应算进今天
            _lot_skip(created_at=today),
            _filled(created_at=today),
        ]
        result = self._report(rows)
        report_text = result.summary["report_text"]
        self.assertIn("执行层：决策 2 条，成交 1 笔，买不起一手 1 次", report_text)

    def test_report_without_signals_has_no_exec_line(self):
        result = self._report([])
        self.assertNotIn("执行层", result.summary["report_text"])

    def test_storage_failure_degrades_silently(self):
        with self.assertLogs("backend.job_defs", level="WARNING") as logs:
            result = self._report(storage_error=RuntimeError("no db"))
        self.assertNotIn("执行层", result.summary["report_text"])
        self.assertTrue(any("执行层统计取数失败" in line for line in logs.output),
                        logs.output)


class ExecLineNewSectionOrderRobustTest(unittest.TestCase):
    """执行层之后再长出一段，「执行层排在正文各段之后」仍然成立。

    历史故障：``text.splitlines()[-1].startswith("执行层：")`` 把执行层钉成
    最后一行；以后在它后面再加一段（成熟度、回撤……）就红。这里把日报的
    所有旁路段落都填上，再在末尾模拟一段新旁路。
    """

    def test_new_trailing_section_keeps_exec_line_order(self):
        stats = summarize_decisions([_filled(), _lot_skip()])
        text = job_defs._daily_report_text(
            "2026-11-12", True, {"pre_market_sim": {"status": "succeeded"}},
            [], [], "新闻：解析 3 条（100%）", "深度分析预算：未设限", stats,
            audit_line="体检：近7天 可执行0天",
            no_trade_line="为什么没买：没有候选过 0.60 线",
            shadow_line="影子：近20日 篮子-1.09%")
        lines = text.splitlines()
        self.assertIn("执行层：决策 2 条，成交 1 笔，买不起一手 1 次", lines)
        # 生产代码还没有这最后一段，直接追加来模拟它以后出现。
        lines.append("成熟度：净值已记 12/60 日（还差 48 天）")
        for first, second in (
            ("新闻：", "深度分析预算："),
            ("深度分析预算：", "体检："),
            ("体检：", "为什么没买："),
            ("为什么没买：", "影子："),
            ("影子：", "执行层："),
            ("执行层：", "成熟度："),
        ):
            assert_before(self, lines, first, second)


if __name__ == "__main__":
    unittest.main()
