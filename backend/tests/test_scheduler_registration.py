"""调度注册参数回归（规格书 §7.5 / §11.1）。

验证 APScheduler 真正拿到了 max_instances=1 / coalesce=True /
misfire_grace_time，而不是只写在代码里没人用。
"""
import os
import tempfile
import unittest
from unittest import mock

from backend.scheduler_service import SchedulerService, _job_enabled, _schedule_for


class RegistrationParamsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
        self._tmp.close()
        os.environ["SCHEDULER_DB_PATH"] = self._tmp.name
        import importlib
        from backend import scheduler_store
        importlib.reload(scheduler_store)
        scheduler_store.init_db()
        self.svc = SchedulerService(owner_id="param-test")
        self.svc.register_jobs()

    def tearDown(self):
        try:
            self.svc.scheduler.shutdown(wait=False)
        except Exception:
            pass
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self._tmp.name + suffix)
            except OSError:
                pass
        os.environ.pop("SCHEDULER_DB_PATH", None)

    def test_all_jobs_have_max_instances_1(self):
        """§7.5：所有任务 max_instances=1。"""
        jobs = self.svc.scheduler.get_jobs()
        self.assertGreaterEqual(len(jobs), 10, "应注册到任务")
        for j in jobs:
            self.assertEqual(j.max_instances, 1, f"{j.id} 的 max_instances 不是 1")

    def test_all_jobs_coalesce_true(self):
        """§7.5：堆积的任务只补跑一次。"""
        for j in self.svc.scheduler.get_jobs():
            self.assertTrue(j.coalesce, f"{j.id} 未开启 coalesce")

    def test_misfire_grace_time_set(self):
        for j in self.svc.scheduler.get_jobs():
            self.assertIsNotNone(j.misfire_grace_time,
                                 f"{j.id} 未设置 misfire_grace_time")
            self.assertGreater(j.misfire_grace_time, 0)

    def test_trading_time_jobs_have_short_grace(self):
        """交易时效任务错过窗口应跳过，不得数小时后补执行（§7.5）。"""
        by_id = {j.id: j for j in self.svc.scheduler.get_jobs()}
        for jid in ("intraday_sync_am", "intraday_sync_pm"):
            self.assertLessEqual(by_id[jid].misfire_grace_time, 300,
                                 f"{jid} 的补跑窗口过长，会错过交易时段")

    def test_data_jobs_have_longer_grace(self):
        """数据补齐类可以恢复执行（§7.5）。"""
        by_id = {j.id: j for j in self.svc.scheduler.get_jobs()}
        for jid in ("post_market_data", "signal_review"):
            self.assertGreaterEqual(by_id[jid].misfire_grace_time, 3600)

    def test_chip_monthly_registered_every_day(self):
        """月检必须每天触发，由任务内部判断首个交易日（§7.2）。

        固定 day="1" 会在 1 日放假时整月跳过。
        """
        by_id = {j.id: j for j in self.svc.scheduler.get_jobs()}
        self.assertIn("chip_monthly_check", by_id)
        fields = str(by_id["chip_monthly_check"].trigger).replace('"', "'")
        # 正确：cron[hour='16', minute='30'] —— 没有 day 约束即每天触发
        self.assertNotIn("day=", fields,
                         "月检被固定到某一天，1 日放假时会整月跳过")
        self.assertIn("minute='30'", fields)

    def test_sim_and_real_do_not_start_same_minute(self):
        """模拟与实盘不得同一秒启动，避免争抢 API/LLM 配额（§7.1）。"""
        by_id = {j.id: j for j in self.svc.scheduler.get_jobs()}
        sim, real = by_id["pre_market_sim"], by_id["pre_market_real"]
        self.assertNotEqual(str(sim.trigger), str(real.trigger))

    def test_scheduler_timezone_shanghai(self):
        self.assertEqual(str(self.svc.scheduler.timezone), "Asia/Shanghai")

    def test_intraday_jobs_use_minute_occurrences(self):
        from backend import jobs as registry
        self.assertEqual(registry.get_job("intraday_sync_am").occurrence_granularity,
                         "minute")
        self.assertEqual(registry.get_job("intraday_sync_pm").occurrence_granularity,
                         "minute")

    def test_intraday_triggers_exclude_preopen_and_lunch(self):
        from datetime import datetime, timedelta, timezone
        zone = timezone(timedelta(hours=8))
        by_id = {j.id: j for j in self.svc.scheduler.get_jobs()}
        am = by_id["intraday_sync_am"].trigger
        pm = by_id["intraday_sync_pm"].trigger
        start = datetime(2026, 9, 16, 8, 59, tzinfo=zone)
        self.assertEqual(am.get_next_fire_time(None, start).strftime("%H:%M"), "09:30")
        lunch = datetime(2026, 9, 16, 11, 31, tzinfo=zone)
        self.assertEqual(am.get_next_fire_time(None, lunch).date().isoformat(), "2026-09-17")
        self.assertEqual(pm.get_next_fire_time(None, lunch).strftime("%H:%M"), "13:00")


class ScheduleForTest(unittest.TestCase):
    """_schedule_for 的配置覆盖与默认值。"""

    def test_default_hours(self):
        self.assertEqual(_schedule_for("post_market_core")["hour"], 15)
        self.assertEqual(_schedule_for("pre_market_sim")["hour"], 8)

    def test_config_overrides_default(self):
        cfg = {"schedule_jobs": {"post_market_core": {"hour": 16, "minute": 5}}}
        with mock.patch("backend.config.get_config", return_value=cfg):
            got = _schedule_for("post_market_core")
        self.assertEqual(got["hour"], 16)
        self.assertEqual(got["minute"], 5)

    def test_disabled_job_keeps_schedule_but_runtime_gate_is_false(self):
        cfg = {"schedule_jobs": {"post_market_core": {"enabled": False}}}
        with mock.patch("backend.config.get_config", return_value=cfg):
            self.assertTrue(_schedule_for("post_market_core"))
        with mock.patch("backend.config.reload_config", return_value=cfg):
            self.assertFalse(_job_enabled("post_market_core"))

    def test_unknown_job_returns_empty(self):
        with mock.patch("backend.config.get_config", return_value={}):
            self.assertEqual(_schedule_for("no_such_job"), {})


class NonLeaderTest(unittest.TestCase):
    """非领导实例不得执行任务（§6.1）。"""

    def setUp(self):
        self._tmp = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
        self._tmp.close()
        os.environ["SCHEDULER_DB_PATH"] = self._tmp.name
        import importlib
        from backend import scheduler_store
        importlib.reload(scheduler_store)
        scheduler_store.init_db()

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self._tmp.name + suffix)
            except OSError:
                pass
        os.environ.pop("SCHEDULER_DB_PATH", None)

    def test_non_leader_wrapper_skips_execution(self):
        svc = SchedulerService(owner_id="non-leader")
        svc._is_leader = False
        with mock.patch("backend.jobs.run_job") as run:
            svc._wrap("pre_market_sim")()
        self.assertFalse(run.called, "非领导实例不应执行任务")

    def test_leader_wrapper_executes(self):
        svc = SchedulerService(owner_id="leader")
        svc._is_leader = True
        with mock.patch("backend.jobs.run_job",
                        return_value={"status": "succeeded", "run_id": "r"}) as run:
            svc._wrap("pre_market_sim")()
        self.assertTrue(run.called, "领导实例应执行任务")

    def test_disabled_wrapper_skips_without_restart(self):
        svc = SchedulerService(owner_id="leader-disabled")
        svc._is_leader = True
        with mock.patch("backend.scheduler_service._job_enabled", return_value=False), \
             mock.patch("backend.jobs.run_job") as run:
            svc._wrap("pre_market_sim")()
        self.assertFalse(run.called)


if __name__ == "__main__":
    unittest.main()
