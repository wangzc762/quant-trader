"""调度注册参数回归（规格书 §7.5 / §11.1）。

验证 APScheduler 真正拿到了 max_instances=1 / coalesce=True /
misfire_grace_time，而不是只写在代码里没人用。
"""
import os
import tempfile
import unittest
from unittest import mock

from backend.scheduler_service import SchedulerService, _job_enabled, _schedule_for
from backend.jobs import SHANGHAI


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

    def test_every_registered_job_is_scheduled(self):
        """回归：job_defs 里注册的任务必须都能被 scheduler 排期。

        曾出现 nightly_backtest / weekly_report 注册了但 DEFAULT_SCHEDULE
        没有对应条目 → _schedule_for 返回 {} → 静默不排期，
        任务永远不会按计划运行。

        例外：**显式暂停**（DEFAULT_PAUSED_JOBS）的任务不在此列 ——
        那是有意为之且会打 WARNING 日志，不是静默不跑。
        """
        from backend import jobs, scheduler_service as svc
        scheduled = {j.id for j in self.svc.scheduler.get_jobs()}
        paused = svc._paused_jobs()
        for job in jobs.all_jobs():
            if job.job_id in paused:
                continue
            self.assertIn(job.job_id, scheduled,
                          f"{job.job_id} 已注册但未被排期")

    def test_research_jobs_scheduled_at_expected_times(self):
        """周报周六 09:00（规格书 §9.6）；夜间回测在解除暂停后为 02:10（§9.3）。

        nightly_backtest 目前因质量门未补齐而**默认暂停自动排期**，
        因此这里显式解除暂停后再校验它的时间，确保排期配置本身是对的。
        """
        os.environ["SCHEDULER_ENABLE_PAUSED_JOBS"] = "nightly_backtest"
        try:
            svc = SchedulerService(owner_id="test-research-schedule")
            svc.register_jobs()
            by_id = {j.id: j for j in svc.scheduler.get_jobs()}
            self.assertIn("nightly_backtest", by_id,
                          "解除暂停后必须能正常排期")
            self.assertIn("weekly_report", by_id)
            nb = str(by_id["nightly_backtest"].trigger).replace('"', "'")
            wr = str(by_id["weekly_report"].trigger).replace('"', "'")
            self.assertIn("hour='2'", nb)
            self.assertIn("minute='10'", nb)
            self.assertIn("day_of_week='sat'", wr)
            self.assertIn("hour='9'", wr)
        finally:
            os.environ.pop("SCHEDULER_ENABLE_PAUSED_JOBS", None)

    def test_nightly_backtest_does_not_collide_with_backup(self):
        """回测不得与备份并发（§9.3 / §10.3）。"""
        nb = _schedule_for("nightly_backtest")
        bk = _schedule_for("backup_verify")
        nb_min = nb["hour"] * 60 + nb["minute"]
        bk_min = bk["hour"] * 60 + bk["minute"]
        self.assertGreaterEqual(abs(nb_min - bk_min), 10,
                                "夜间回测与备份至少错开 10 分钟")

    def test_nightly_backtest_outside_post_market_window(self):
        """回测不得落在盘后补数窗口内（§9.3）。"""
        nb = _schedule_for("nightly_backtest")
        nb_min = nb["hour"] * 60 + nb["minute"]
        self.assertFalse(15 * 60 + 25 <= nb_min <= 18 * 60,
                         "夜间回测不应落在盘后数据窗口")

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


class PausedJobTest(unittest.TestCase):
    """质量门未补齐前，夜间回测不得自动排期（用户复核决定）。

    注意这与第一阶段那个缺陷形状相似但原因相反：
    那次是「注册了但 DEFAULT_SCHEDULE 没条目」→ 静默不跑（缺陷）；
    这次是「确认实现不完整，主动暂停并显式打日志」→ 有意为之。
    所以必须有测试固定住这个意图：既避免有人"顺手"把它加回排期，
    也避免暂停被无声移除。
    """

    def setUp(self):
        # 这里的断言依赖「任务已注册」：`_gate_for()` 读的是 Job 上的门，
        # 注册表空着就会返回 None。以前靠同批次更早的测试顺手注册，
        # 单独跑本类时 `test_gate_does_not_leak_into_other_jobs` 会假红。
        from backend import job_defs

        job_defs.register_all()

    def tearDown(self):
        os.environ.pop("SCHEDULER_ENABLE_PAUSED_JOBS", None)

    def test_nightly_backtest_paused_by_default(self):
        from backend import scheduler_service as svc
        self.assertIn("nightly_backtest", svc.DEFAULT_PAUSED_JOBS,
                      "质量门补齐前，nightly_backtest 必须默认暂停自动排期")
        self.assertIn("nightly_backtest", svc._paused_jobs())

    def test_pause_can_be_overridden_by_env(self):
        """灰度时需要能临时解除暂停。"""
        from backend import scheduler_service as svc
        os.environ["SCHEDULER_ENABLE_PAUSED_JOBS"] = "nightly_backtest"
        self.assertNotIn("nightly_backtest", svc._paused_jobs())

    def test_paused_job_still_registered(self):
        """暂停的是自动排期，不是任务本身：任务仍须注册（可手动触发）。"""
        from backend import jobs, job_defs
        job_defs.register_all()
        ids = {j.job_id for j in jobs.all_jobs()}
        self.assertIn("nightly_backtest", ids,
                      "任务本身必须仍可用，只是不自动排期")

    def test_schedule_entry_kept(self):
        """排期条目要保留：暂停由 DEFAULT_PAUSED_JOBS 表达，
        不应靠删掉 DEFAULT_SCHEDULE 条目实现（那会退化成静默不跑）。"""
        from backend import scheduler_service as svc
        self.assertIn("nightly_backtest", svc.DEFAULT_SCHEDULE,
                      "不应删除排期条目；暂停应通过 DEFAULT_PAUSED_JOBS 表达")

    def test_only_intended_jobs_paused(self):
        """只暂停确实有质量问题的任务，不要顺手停掉别的。"""
        from backend import scheduler_service as svc
        self.assertEqual(set(svc.DEFAULT_PAUSED_JOBS), {"nightly_backtest"})

    def test_paused_job_has_no_next_fire_time(self):
        """任务中心的「下次执行」不能给暂停任务编一个永远等不到的时间。

        生产 API 进程里没有活着的 APScheduler，会回退到触发器工厂算时间。
        回退路径若只看 trigger_for_job，nightly_backtest 会显示
        「明天 02:10」—— 而调度器根本没注册它（2026-10-19 体检发现）。
        """
        from backend import scheduler_service as svc
        self.assertIsNone(svc.next_fire_time("nightly_backtest"))

    def test_next_fire_time_is_none_without_schedule_entry(self):
        from backend import scheduler_service as svc
        self.assertIsNone(svc.next_fire_time("job_without_schedule"))

    def test_running_job_still_gets_a_next_fire_time(self):
        from datetime import datetime
        from backend import scheduler_service as svc
        nxt = svc.next_fire_time("daily_report", datetime(2026, 10, 19, 9, 0))
        self.assertIsNotNone(nxt, "未被暂停的任务必须照常显示下次执行时间")

    def test_resuming_pause_restores_next_fire_time(self):
        from datetime import datetime
        from backend import scheduler_service as svc
        os.environ["SCHEDULER_ENABLE_PAUSED_JOBS"] = "nightly_backtest"
        nxt = svc.next_fire_time("nightly_backtest", datetime(2026, 10, 19, 9, 0))
        self.assertIsNotNone(nxt, "临时解除暂停后必须重新出现下次执行时间")

    def test_paused_jobs_is_public(self):
        """展示层不该依赖私有名 —— 有公开读法才不会被反射式调用绕过。"""
        from backend import scheduler_service as svc
        self.assertEqual(set(svc.paused_jobs()), set(svc._paused_jobs()))

    def test_gated_job_skips_to_the_day_it_will_really_run(self):
        """带前置门的任务必须显示真正会执行的那一天。

        chip_monthly_check 排期每天 16:30，但只在当月首个交易日执行；
        2026-10-19 体检时任务中心显示「今天 16:30」，而今天是当月第 12 天。
        """
        from datetime import datetime
        from backend import scheduler_service as svc
        now = datetime(2026, 10, 19, 9, 0, tzinfo=SHANGHAI)
        nxt = svc.next_fire_time("chip_monthly_check", now)
        self.assertIsNotNone(nxt)
        self.assertNotEqual(nxt.date(), now.date(),
                            "非首个交易日不能显示当天执行")
        from backend.jobs import is_first_trading_day_of_month
        self.assertTrue(is_first_trading_day_of_month(nxt.date()),
                        f"应跳到当月首个交易日，实得 {nxt}")

    def test_gated_job_shows_today_when_today_is_the_first_trading_day(self):
        from datetime import datetime
        from backend import jobs, scheduler_service as svc
        first = jobs.first_trading_day_of_month(2026, 11)
        self.assertIsNotNone(first)
        now = datetime(first.year, first.month, first.day, 9, 0, tzinfo=SHANGHAI)
        nxt = svc.next_fire_time("chip_monthly_check", now)
        self.assertEqual(nxt.date(), first, "首个交易日当天应显示当天 16:30")

    def test_gate_does_not_leak_into_other_jobs(self):
        """前置门只作用于声明它的任务，别把别人的展示也往后推。"""
        from datetime import datetime
        from backend import scheduler_service as svc
        now = datetime(2026, 10, 19, 9, 0, tzinfo=SHANGHAI)
        self.assertEqual(svc.next_fire_time("daily_report", now).date(),
                         now.date())
        self.assertIsNone(svc._gate_for("daily_report"))
        self.assertIsNotNone(svc._gate_for("chip_monthly_check"))

    def test_default_now_does_not_crash(self):
        """省掉 now 时必须自己补当前时刻。

        APScheduler 的 get_next_fire_time(start_date=None) 会直接
        AttributeError: 'NoneType' object has no attribute 'microsecond'
        —— 2026-10-19 生产验证时被这个默认路径绊到。
        """
        from backend import scheduler_service as svc
        nxt = svc.next_fire_time("daily_report")
        self.assertIsNotNone(nxt)
        self.assertIsNone(svc.next_fire_time("nightly_backtest"))


if __name__ == "__main__":
    unittest.main()
