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
from backend.job_defs import _job_daily_report, _stage_due
from backend.jobs import SHANGHAI


def _at(hour: int, minute: int) -> datetime:
    return datetime(2026, 10, 20, hour, minute, tzinfo=SHANGHAI)


def _run(job_id: str, status: str = "succeeded", day: str = None) -> dict:
    day = day or datetime.now(SHANGHAI).strftime("%Y-%m-%d")
    return {"job_id": job_id, "status": status, "started_at": f"{day}T09:00:00+08:00",
            "created_at": f"{day}T09:00:00+08:00"}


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


if __name__ == "__main__":
    unittest.main()
