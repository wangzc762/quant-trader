"""17:00 日报 partial 的告警规则。

日报把 missing/failed 写进台账就结束了；这条规则把它抬成告警，
让「某个阶段今天没跑」不再需要人主动点开运行记录。
"""

import unittest
from datetime import datetime

from backend.alerts import (SEV_CRITICAL, SEV_WARNING, SHANGHAI,
                            rule_daily_report_incomplete)


class _Store:
    def __init__(self, runs):
        self._runs = runs

    def list_runs(self, job_id=None, limit=20, **kw):
        rows = [r for r in self._runs if job_id is None or r["job_id"] == job_id]
        return rows[:limit]


def _run(status, day="2026-10-23", missing=None, failed=None):
    return {
        "job_id": "daily_report",
        "status": status,
        "started_at": f"{day}T17:00:00+08:00",
        "run_id": f"rid-{day}-{status}",
        "summary": {"missing": list(missing or []), "failed": list(failed or [])},
    }


class DailyReportAlertTest(unittest.TestCase):
    def _at(self, hour=18, minute=0, day=23):
        return datetime(2026, 10, day, hour, minute, tzinfo=SHANGHAI)

    def test_partial_raises_warning_with_missing_stage(self):
        store = _Store([_run("partial", missing=["signal_review"])])
        got = rule_daily_report_incomplete(now=self._at(), store=store)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].key, "report:daily_incomplete")
        self.assertEqual(got[0].severity, SEV_WARNING)
        self.assertIn("signal_review", got[0].detail)

    def test_succeeded_raises_nothing(self):
        store = _Store([_run("succeeded")])
        self.assertEqual(rule_daily_report_incomplete(now=self._at(), store=store), [])

    def test_before_seventeen_does_not_fire(self):
        store = _Store([_run("partial", missing=["post_market_data"])])
        got = rule_daily_report_incomplete(now=self._at(16, 30), store=store)
        self.assertEqual(got, [])

    def test_missing_run_after_1730_is_critical(self):
        store = _Store([])          # 今天日报根本没跑
        got = rule_daily_report_incomplete(now=self._at(17, 45), store=store)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].title, "今日日报没有运行")

    def test_missing_run_at_1700_has_grace(self):
        got = rule_daily_report_incomplete(now=self._at(17, 5), store=_Store([]))
        self.assertEqual(got, [])

    def test_yesterdays_partial_does_not_fire_today(self):
        store = _Store([
            _run("partial", day="2026-10-22", missing=["signal_review"]),
            _run("succeeded", day="2026-10-23"),
        ])
        self.assertEqual(rule_daily_report_incomplete(now=self._at(), store=store), [])

    def test_store_failure_is_swallowed(self):
        class _Boom:
            def list_runs(self, **kw):
                raise RuntimeError("db down")

        self.assertEqual(rule_daily_report_incomplete(now=self._at(), store=_Boom()), [])

    def test_failed_report_is_critical(self):
        # 单日失败此前要等 job:consecutive_failures 连续 3 天才出声。
        store = _Store([_run("failed", day="2026-10-23")])
        got = rule_daily_report_incomplete(now=self._at(18, 0), store=store)
        self.assertEqual(len(got), 1, got)
        self.assertEqual(got[0].title, "今日日报运行失败")
        self.assertEqual(got[0].severity, SEV_CRITICAL)


if __name__ == "__main__":
    unittest.main()
