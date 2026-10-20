"""月度任务的执行窗口：**先判门，再落 occurrence**。

2026-10 的真实事故：`chip_monthly_check` 的 occurrence 粒度是 monthly，
排期是每天 16:30，但任务体自己在「今天不是当月首个交易日」时返回 skipped。
10-01 是假日 → 16:30 那轮 skipped，**却已经把 202610 这个实例名额用掉了**；
10-08 真正的首个交易日一触发就被判「计划实例已执行过」→
整个 10 月筹码月检一次没跑，台账里连一条 failed 都没有。

修法：把日子门提到 `run_job` 的前置条件里（`requires_first_trading_day`），
不满足就不调 `start_run`，本月名额留给真正的首个交易日。
"""
import unittest
from datetime import date, datetime
from unittest import mock

from backend import jobs
from backend.job_defs import register_all
from backend.jobs import SHANGHAI, Job, JobResult

TEST_JOB_ID = "test_monthly_gate"


class _FakeStore:
    """只观察「有没有真的开跑」，不碰 SQLite。"""

    class DuplicateOccurrence(Exception):
        def __init__(self, run_id: str = "run-dup"):
            super().__init__(run_id)
            self.run_id = run_id

    def __init__(self):
        self.started: list = []
        self.finished: list = []
        self.events: list = []

    def start_run(self, job_id, occurrence_key, **kw):
        self.started.append((job_id, occurrence_key))
        return f"run-{len(self.started)}"

    def finish_run(self, run_id, status, **kw):
        self.finished.append((run_id, status))

    def log_event(self, *args, **kw):
        self.events.append((args, kw))


def _trivial_func(ctx):
    return JobResult(status="succeeded", summary={"ran": True})


class MonthlyGateTest(unittest.TestCase):
    def setUp(self):
        self.store = _FakeStore()
        self.job = Job(job_id=TEST_JOB_ID, func=_trivial_func,
                       occurrence_granularity="monthly",
                       requires_first_trading_day=True)
        self._reg = mock.patch.dict(jobs._REGISTRY, {TEST_JOB_ID: self.job})
        self._reg.start()
        self.addCleanup(self._reg.stop)

    def _run(self, *, first: bool, dry_run: bool = False, when=None):
        when = when or datetime(2026, 10, 8, 16, 30, tzinfo=SHANGHAI)
        with mock.patch.object(jobs, "is_first_trading_day_of_month",
                               return_value=first), \
             mock.patch.object(jobs, "datetime") as dt:
            dt.now.return_value = when
            return jobs.run_job(TEST_JOB_ID, {}, trigger_type="schedule",
                                dry_run=dry_run, store=self.store)

    def test_not_first_trading_day_does_not_touch_the_ledger(self):
        """核心断言：不满足条件时**不能** start_run —— 否则本月名额被吞。"""
        result = self._run(first=False)
        self.assertEqual(result["status"], "skipped")
        self.assertIsNone(result["run_id"])
        self.assertIn("当月首个交易日", result["summary"]["reason"])
        self.assertEqual(self.store.started, [],
                         "不是首个交易日却占用了本月 occurrence —— 月检会被整月吞掉")

    def test_first_trading_day_runs_and_uses_monthly_occurrence(self):
        result = self._run(first=True)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(len(self.store.started), 1)
        job_id, occ = self.store.started[0]
        self.assertEqual(job_id, TEST_JOB_ID)
        self.assertTrue(occ.endswith(":202610:system"),
                        f"月检的 occurrence 必须按月去重，实际 {occ}")

    def test_occurrence_key_is_monthly_not_daily(self):
        """不要用「改成 daily 粒度」来绕过这个 bug：那会变成每天一次月检。"""
        self.assertEqual(self.job.occurrence_granularity, "monthly")
        from backend.jobs import occurrence_key_for
        key = occurrence_key_for(TEST_JOB_ID, when=datetime(2026, 10, 8, 16, 30),
                                 granularity="monthly")
        self.assertEqual(key, f"{TEST_JOB_ID}:202610:system")

    def test_dry_run_bypasses_the_gate(self):
        """演练不占用名额，也不该被日子门挡住（§7.4 dry-run 语义）。"""
        result = self._run(first=False, dry_run=True)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(len(self.store.started), 1)

    def test_chip_monthly_check_declares_the_gate(self):
        register_all()
        job = jobs.get_job("chip_monthly_check")
        self.assertIsNotNone(job)
        self.assertTrue(job.requires_first_trading_day,
                        "筹码月检必须把日子门声明成前置条件，"
                        "否则又会走回「任务体 skipped 吞掉整月」的老路")
        self.assertEqual(job.occurrence_granularity, "monthly")

    def test_explicit_occurrence_is_a_catchup_and_bypasses_the_gate(self):
        """显式指定 occurrence_key = 运维补跑：首个交易日跑挂了，隔天还能重试。"""
        when = datetime(2026, 10, 9, 10, 0, tzinfo=SHANGHAI)
        caught = {}

        def _func(ctx):
            caught.update(ctx)
            return JobResult(status="succeeded", summary={"ran": True})

        with mock.patch.dict(jobs._REGISTRY,
                             {TEST_JOB_ID: Job(job_id=TEST_JOB_ID, func=_func,
                                               occurrence_granularity="monthly",
                                               requires_first_trading_day=True)}), \
             mock.patch.object(jobs, "is_first_trading_day_of_month", return_value=False), \
             mock.patch.object(jobs, "datetime") as dt:
            dt.now.return_value = when
            result = jobs.run_job(TEST_JOB_ID, {}, trigger_type="manual",
                                  occurrence_key=f"{TEST_JOB_ID}:202610:catchup",
                                  store=self.store)

        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(len(self.store.started), 1)
        self.assertEqual(self.store.started[0][1], f"{TEST_JOB_ID}:202610:catchup")
        self.assertTrue(caught.get("catchup"), "补跑必须在 ctx 里标记出来，任务体才能放行")

    def test_scheduled_run_is_not_a_catchup(self):
        caught = {}

        def _func(ctx):
            caught.update(ctx)
            return JobResult(status="succeeded", summary={"ran": True})

        with mock.patch.dict(jobs._REGISTRY,
                             {TEST_JOB_ID: Job(job_id=TEST_JOB_ID, func=_func,
                                               occurrence_granularity="monthly",
                                               requires_first_trading_day=True)}):
            self._run(first=True)
        self.assertFalse(caught.get("catchup", False),
                         "调度触发不得被当成补跑，否则日子门形同虚设")


class MonthlyMissedRuleTest(unittest.TestCase):
    """漏跑一个月的兜底告警（与上面的门配套）。"""

    def setUp(self):
        from backend import alerts
        self.alerts = alerts

    def _rule(self, runs, *, today: date, first: date):
        store = mock.Mock()
        store.list_runs.return_value = runs
        now = datetime(today.year, today.month, today.day, 18, 0, tzinfo=SHANGHAI)
        with mock.patch.object(jobs, "first_trading_day_of_month",
                               return_value=first):
            return self.alerts.rule_monthly_job_missed(store=store, now=now)

    def test_no_alert_on_or_before_the_first_trading_day(self):
        self.assertEqual(
            self._rule([], today=date(2026, 10, 8), first=date(2026, 10, 8)), [])
        self.assertEqual(
            self._rule([], today=date(2026, 10, 5), first=date(2026, 10, 8)), [])

    def test_alerts_when_month_has_no_successful_run(self):
        got = self._rule([], today=date(2026, 10, 20), first=date(2026, 10, 8))
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].key, "job:monthly_missed:chip_monthly_check:202610")
        self.assertEqual(got[0].severity, self.alerts.SEV_WARNING)
        self.assertIn("chip_monthly_check", got[0].title)

    def test_skipped_run_does_not_count_as_success(self):
        runs = [{"status": "skipped", "started_at": "2026-10-01T16:30:00+08:00"}]
        got = self._rule(runs, today=date(2026, 10, 20), first=date(2026, 10, 8))
        self.assertEqual(len(got), 1, "只有 skipped 等于这个月没跑")

    def test_no_alert_when_this_month_succeeded(self):
        runs = [{"status": "succeeded", "started_at": "2026-10-08T16:30:04+08:00"}]
        self.assertEqual(
            self._rule(runs, today=date(2026, 10, 20), first=date(2026, 10, 8)), [])

    def test_last_month_success_does_not_cover_this_month(self):
        runs = [{"status": "succeeded", "started_at": "2026-09-01T16:30:00+08:00"}]
        got = self._rule(runs, today=date(2026, 10, 20), first=date(2026, 10, 8))
        self.assertEqual(len(got), 1, "上个月跑过不代表这个月跑过")

    def test_rule_is_wired_into_all_rules(self):
        self.assertIn(self.alerts.rule_monthly_job_missed, self.alerts.ALL_RULES)


if __name__ == "__main__":
    unittest.main()
