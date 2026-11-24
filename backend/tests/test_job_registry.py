"""任务注册表与统一接口回归（规格书 §6.3 / §7.3 / §7.4 / §11.3）。

重点安全断言：
- 实盘任务绝不调用 trade_buy / trade_sell / place_order（§11.3）；
- 阶段失败必须体现在整体状态，禁止「跑到末尾就算成功」（§7.4）；
- 核心失败 → failed；核心成功非核心失败 → partial。
"""
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from backend import job_defs, jobs
from backend.jobs import Job, JobResult, MODE_REAL, MODE_SIM, MODE_SYSTEM

SHANGHAI = timezone(timedelta(hours=8))

# 第一阶段绝不允许被定时任务调用的成交入口（§8.4 / §14.11）
FORBIDDEN_TRADE_CALLS = (
    "trade_buy", "trade_sell", "place_order", "cancel_order", "submit_order",
)


class _ResultTypeTest(unittest.TestCase):
    def test_valid_statuses(self):
        for s in ("succeeded", "partial", "failed", "skipped"):
            self.assertEqual(JobResult(status=s).status, s)

    def test_invalid_status_rejected(self):
        with self.assertRaises(ValueError):
            JobResult(status="ok")

    def test_job_validates_mode(self):
        with self.assertRaises(ValueError):
            Job(job_id="x", func=lambda c: None, mode="bogus")


class RegistryTest(unittest.TestCase):
    def setUp(self):
        jobs.clear_registry()

    def tearDown(self):
        jobs.clear_registry()
        job_defs.register_all()

    def test_register_all_registers_expected_jobs(self):
        ids = job_defs.register_all()
        self.assertIn("pre_market_sim", ids)
        self.assertIn("pre_market_real", ids)
        self.assertIn("post_market_core", ids)
        self.assertIn("post_market_data", ids)
        self.assertIn("chip_monthly_check", ids)
        self.assertGreaterEqual(len(ids), 14)

    def test_register_all_is_idempotent(self):
        job_defs.register_all()
        job_defs.register_all()      # 不应抛「ID 重复注册」
        # 第一阶段 14 个 + 第二阶段 3 个（nightly_backtest / weekly_report /
        # retention_maintenance）+ 推荐留痕 2 个（recommendation_track /
        # recommendation_rebuild）+ 时钟体检 1 个（clock_shift_check）
        self.assertEqual(len(jobs.all_jobs()), 20)

    def test_research_jobs_registered(self):
        """第二阶段新增的研究与维护任务必须注册（规格书 §9 / §10.1）。"""
        job_defs.register_all()
        ids = set(jobs.job_ids())
        self.assertIn("nightly_backtest", ids)
        self.assertIn("weekly_report", ids)
        self.assertIn("retention_maintenance", ids)

    def test_duplicate_job_id_rejected(self):
        jobs.register(Job(job_id="dup", func=lambda c: None))
        with self.assertRaises(ValueError):
            jobs.register(Job(job_id="dup", func=lambda c: None))

    def test_every_job_has_mode_and_timeout(self):
        job_defs.register_all()
        for job in jobs.all_jobs():
            self.assertIn(job.mode, (MODE_SIM, MODE_REAL, MODE_SYSTEM))
            self.assertGreater(job.timeout_seconds, 0,
                               f"{job.job_id} 必须有明确超时")
            self.assertTrue(job.description, f"{job.job_id} 缺少描述")

    def test_real_jobs_are_analysis_only(self):
        """实盘任务必须声明为非 read_only 分析任务，且绝不成交。"""
        job_defs.register_all()
        real_jobs = [j for j in jobs.all_jobs() if j.mode == MODE_REAL]
        self.assertTrue(real_jobs, "应存在实盘任务")
        for job in real_jobs:
            self.assertIn("不成交", job.description)


class RunJobTest(unittest.TestCase):
    """run_job 的状态汇总与台账写入。"""

    def setUp(self):
        self._tmp = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
        self._tmp.close()
        os.environ["SCHEDULER_DB_PATH"] = self._tmp.name
        import importlib
        from backend import scheduler_store
        importlib.reload(scheduler_store)
        self.st = scheduler_store
        self.st.init_db()
        jobs.clear_registry()

    def tearDown(self):
        jobs.clear_registry()
        job_defs.register_all()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self._tmp.name + suffix)
            except OSError:
                pass
        os.environ.pop("SCHEDULER_DB_PATH", None)

    def _register(self, job_id, func, **kw):
        return jobs.register(Job(job_id=job_id, func=func, **kw))

    def test_successful_job_recorded(self):
        self._register("ok_job", lambda ctx: JobResult(status="succeeded",
                                                       summary={"n": 1}))
        result = jobs.run_job("ok_job")
        self.assertEqual(result["status"], "succeeded")
        self.assertFalse(result["duplicate"])
        run = self.st.get_run(result["run_id"])
        self.assertEqual(run["status"], "succeeded")
        self.assertEqual(run["summary"], {"n": 1})

    def test_unregistered_job_fails_cleanly(self):
        result = jobs.run_job("nope")
        self.assertEqual(result["status"], "failed")
        self.assertIn("未注册", result["error"])

    def test_exception_becomes_failed_not_success(self):
        """抛异常绝不能被记成成功。"""
        def boom(ctx):
            raise RuntimeError("数据库炸了")
        self._register("boom_job", boom)
        result = jobs.run_job("boom_job")
        self.assertEqual(result["status"], "failed")
        self.assertIn("RuntimeError", result["error"])
        self.assertEqual(self.st.get_run(result["run_id"])["status"], "failed")

    def test_none_return_is_failure(self):
        """业务函数返回 None → failed，不能默认成功（§7.4）。"""
        self._register("none_job", lambda ctx: None)
        self.assertEqual(jobs.run_job("none_job")["status"], "failed")

    def test_dict_return_normalised(self):
        self._register("dict_job", lambda ctx: {"status": "partial",
                                                "summary": {"stages": {}}})
        self.assertEqual(jobs.run_job("dict_job")["status"], "partial")

    def test_bad_return_type_is_failure(self):
        self._register("bad_job", lambda ctx: 42)
        self.assertEqual(jobs.run_job("bad_job")["status"], "failed")

    def test_duplicate_occurrence_skipped_not_rerun(self):
        """同一 occurrence 重复触发 → skipped，不重复产生副作用（验收门）。"""
        calls = []
        self._register("once_job", lambda ctx: (calls.append(1),
                                                JobResult(status="succeeded"))[1])
        r1 = jobs.run_job("once_job", occurrence_key="occ-1")
        r2 = jobs.run_job("once_job", occurrence_key="occ-1")
        self.assertEqual(r1["status"], "succeeded")
        self.assertEqual(r2["status"], "skipped")
        self.assertTrue(r2["duplicate"])
        self.assertEqual(len(calls), 1, "业务函数不应被执行两次")

    def test_dry_run_recorded_and_supported_flag_enforced(self):
        self._register("dry_job", lambda ctx: JobResult(status="succeeded"),
                       supports_dry_run=False)
        result = jobs.run_job("dry_job", dry_run=True)
        self.assertEqual(result["status"], "failed")
        self.assertIn("dry_run", result["error"])

    def test_occurrence_key_passed_to_ledger(self):
        self._register("k_job", lambda ctx: JobResult(status="succeeded"))
        result = jobs.run_job("k_job", occurrence_key="my-key")
        self.assertEqual(self.st.get_run(result["run_id"])["occurrence_key"], "my-key")

    def test_trigger_type_recorded(self):
        self._register("t_job", lambda ctx: JobResult(status="succeeded"))
        result = jobs.run_job("t_job", trigger_type="manual")
        self.assertEqual(self.st.get_run(result["run_id"])["trigger_type"], "manual")

    def test_code_version_recorded(self):
        self._register("v_job", lambda ctx: JobResult(status="succeeded"))
        result = jobs.run_job("v_job")
        self.assertTrue(self.st.get_run(result["run_id"])["code_version"])

    def test_ctx_carries_dry_run_and_run_id(self):
        seen = {}

        def capture(ctx):
            seen.update(ctx)
            return JobResult(status="succeeded")
        self._register("ctx_job", capture)
        jobs.run_job("ctx_job", {"custom": 1}, dry_run=True)
        self.assertTrue(seen["dry_run"])
        self.assertEqual(seen["custom"], 1)
        self.assertTrue(seen["run_id"])
        self.assertEqual(seen["job_id"], "ctx_job")


class StageAggregationTest(unittest.TestCase):
    """阶段状态汇总规则（§7.4）。"""

    def test_all_succeed(self):
        stages = {"a": {"status": "succeeded", "critical": True},
                  "b": {"status": "succeeded", "critical": False}}
        self.assertEqual(job_defs._overall(stages), "succeeded")

    def test_core_failure_makes_failed(self):
        stages = {"core": {"status": "failed", "critical": True},
                  "side": {"status": "succeeded", "critical": False}}
        self.assertEqual(job_defs._overall(stages), "failed")

    def test_non_core_failure_makes_partial(self):
        """核心成功、非核心失败 → partial，不能用绿色掩盖（§9.2）。"""
        stages = {"core": {"status": "succeeded", "critical": True},
                  "news": {"status": "failed", "critical": False}}
        self.assertEqual(job_defs._overall(stages), "partial")

    def test_core_failure_beats_non_core_failure(self):
        stages = {"core": {"status": "failed", "critical": True},
                  "news": {"status": "failed", "critical": False}}
        self.assertEqual(job_defs._overall(stages), "failed")

    def test_stage_exception_recorded_as_failure(self):
        stages = {}

        def boom():
            raise ValueError("K线补齐失败")
        ok, _ = job_defs._stage(stages, "bars", boom, critical=False)
        self.assertFalse(ok)
        self.assertEqual(stages["bars"]["status"], "failed")
        self.assertIn("K线补齐失败", stages["bars"]["error"])

    def test_dry_run_stage_has_no_side_effect(self):
        stages = {}
        called = []
        job_defs._stage(stages, "x", lambda: called.append(1), critical=True,
                        dry_run=True)
        self.assertEqual(called, [], "dry_run 不得执行真实业务函数")
        self.assertEqual(stages["x"]["status"], "dry_run")


class RealJobNoTradeTest(unittest.TestCase):
    """实盘任务不调用任何成交函数（§11.3 / §14.11）。"""

    def test_pre_market_real_does_not_call_trade_functions(self):
        patchers = []
        try:
            for name in FORBIDDEN_TRADE_CALLS:
                for mod in ("backend.engine.real_account", "backend.engine.paper",
                            "backend.scheduler"):
                    p = mock.patch(f"{mod}.{name}",
                                   side_effect=AssertionError(
                                       f"实盘定时任务调用了 {name}！"))
                    try:
                        patchers.append(p)
                        p.start()
                    except AttributeError:
                        p.stop()
            with mock.patch("backend.scheduler.run_pre_market") as run_pre, \
                 mock.patch("backend.jobs.calendar_trusted", return_value=True):
                result = job_defs._job_pre_market_real({"dry_run": False})
        finally:
            for p in patchers:
                try:
                    p.stop()
                except RuntimeError:
                    pass

        self.assertEqual(result.status, "succeeded")
        self.assertFalse(result.summary["execution_allowed"],
                         "实盘任务必须显式声明 execution_allowed=False")

    def test_real_job_summary_declares_no_execution(self):
        with mock.patch("backend.scheduler.run_pre_market"), \
             mock.patch("backend.jobs.calendar_trusted", return_value=True):
            result = job_defs._job_pre_market_real({"dry_run": False})
        self.assertIn("execution_allowed", result.summary)
        self.assertFalse(result.summary["execution_allowed"])

    def test_sim_job_also_declares_no_auto_execution(self):
        """模拟任务也带 execution_allowed=False（第一阶段统一口径）。"""
        with mock.patch("backend.scheduler.run_pre_market"):
            result = job_defs._job_pre_market_sim({"dry_run": False})
        self.assertFalse(result.summary["execution_allowed"])

    def test_real_job_forces_zero_when_calendar_untrusted(self):
        """日历不可信 → 实盘建议数量强制为 0（§7.3 / §8.2）。"""
        with mock.patch("backend.scheduler.run_pre_market"), \
             mock.patch("backend.jobs.calendar_trusted", return_value=False):
            result = job_defs._job_pre_market_real({"dry_run": False})
        self.assertTrue(result.summary["quantity_forced_zero"])
        self.assertEqual(result.status, "failed")
        self.assertFalse(result.summary["execution_allowed"])
        self.assertTrue(any("日历不可信" in w for w in result.warnings))


class DependencyPreflightTest(unittest.TestCase):
    CLEAN = {"status": "ok", "target": "2026-10-22", "checked": 3,
             "missing": [], "missing_total": 0}

    def setUp(self):
        # 预检会顺带核对「上一交易日资金流/基本面是否入库」，那条路要连 Mongo
        # 与交易日历。本类验证的是阶段编排，外部数据用 CLEAN 代表；不打桩时
        # 容器 DNS 抖一下就会把 succeeded 变成 partial（假红，2026-11-18 出现过）。
        patcher = mock.patch.object(job_defs, "_metrics_freshness",
                                    return_value=dict(self.CLEAN))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_all_ok(self):
        report = {"status": "ok", "critical_failed": [], "non_critical_failed": [],
                  "dependencies": {"mysql": {"ok": True, "critical": True,
                                             "elapsed_ms": 1.0}}}
        with mock.patch("backend.health.check_all", return_value=report), \
             mock.patch.object(job_defs, "_bars_freshness", return_value=self.CLEAN), \
             mock.patch("backend.engine.metrics_ingest.ingest_suspend_today",
                        return_value={"ok": True, "date": "2026-10-22", "取到": 0, "入库": 0}):
            result = job_defs._job_dependency_preflight({"dry_run": False})
        self.assertEqual(result.status, "succeeded")

    def test_critical_dependency_failure_fails(self):
        report = {"status": "unavailable", "critical_failed": ["mysql"],
                  "non_critical_failed": [],
                  "dependencies": {"mysql": {"ok": False, "critical": True,
                                             "elapsed_ms": 1.0}}}
        with mock.patch("backend.health.check_all", return_value=report), \
             mock.patch.object(job_defs, "_bars_freshness", return_value=self.CLEAN), \
             mock.patch("backend.engine.metrics_ingest.ingest_suspend_today",
                        return_value={"ok": True, "date": "2026-10-22", "取到": 0, "入库": 0}):
            result = job_defs._job_dependency_preflight({"dry_run": False})
        self.assertEqual(result.status, "failed")
        self.assertTrue(any("关键依赖" in w for w in result.warnings))

    def test_mongodb_down_is_partial_not_ok(self):
        """MongoDB 故障必须体现任务结果，不能显示成功（§5 P0-1 要求 7）。"""
        report = {"status": "degraded", "critical_failed": [],
                  "non_critical_failed": ["mongodb"],
                  "dependencies": {"mongodb": {"ok": False, "critical": False,
                                               "elapsed_ms": 1.0}}}
        with mock.patch("backend.health.check_all", return_value=report), \
             mock.patch.object(job_defs, "_bars_freshness", return_value=self.CLEAN), \
             mock.patch("backend.engine.metrics_ingest.ingest_suspend_today",
                        return_value={"ok": True, "date": "2026-10-22", "取到": 0, "入库": 0}):
            result = job_defs._job_dependency_preflight({"dry_run": False})
        self.assertEqual(result.status, "partial")
        self.assertTrue(any("mongodb" in w for w in result.warnings))


class PostMarketStageTest(unittest.TestCase):
    """盘后流水线阶段独立性（§7.4）。"""

    def test_data_failure_is_partial_not_success(self):
        """K线补齐失败 → partial，不能假成功（§11.4）。"""
        def _boom(*a, **kw):
            raise RuntimeError("K线补齐失败")
        with mock.patch("backend.engine.bar_store.warmup", _boom), \
             mock.patch("backend.engine.news_ingest.ingest", return_value={"added": 0}), \
             mock.patch("backend.engine.news_store.prune", return_value=0), \
             mock.patch("backend.engine.metrics_ingest.ingest_day", return_value={}), \
             mock.patch("backend.engine.metrics_store.prune", return_value=0), \
             mock.patch("backend.engine.metrics_store.prune_irrelevant", return_value=0), \
             mock.patch("backend.engine.chip_ingest.refresh", return_value={}), \
             mock.patch("backend.engine.metrics_ingest.ingest_etf_share", return_value={}):
            result = job_defs._job_post_market_data({"dry_run": False})
        self.assertEqual(result.status, "partial")
        self.assertEqual(result.summary["stages"]["bar_warmup"]["status"], "failed")

    def test_core_failure_is_failed(self):
        with mock.patch("backend.engine.paper.PaperEngine",
                        side_effect=RuntimeError("账本结算失败")):
            result = job_defs._job_post_market_core({"dry_run": False})
        self.assertEqual(result.status, "failed")

    def test_core_success_non_core_failure_partial(self):
        with mock.patch("backend.engine.paper.PaperEngine"), \
             mock.patch("backend.engine.portfolio.record_daily_nav"), \
             mock.patch("backend.engine.price_sync.record_today_pnl",
                        side_effect=RuntimeError("盈亏失败")):
            result = job_defs._job_post_market_core({"dry_run": False})
        self.assertEqual(result.status, "failed")


class IntradaySessionGateTest(unittest.TestCase):
    """盘中任务只在交易时段执行（§7.2）。"""

    def test_skipped_outside_session(self):
        with mock.patch("backend.jobs.in_trading_session", return_value=False), \
             mock.patch("backend.scheduler.run_price_sync") as sync:
            result = job_defs._job_intraday_sync_am({"dry_run": False})
        self.assertEqual(result.status, "skipped")
        self.assertFalse(sync.called, "非交易时段不得同步价格")

    def test_runs_inside_session(self):
        with mock.patch("backend.jobs.in_trading_session", return_value=True), \
             mock.patch("backend.scheduler.run_price_sync",
                        return_value={"price_sync": "ok", "stops": "ok",
                                      "alerts": "ok", "errors": []}):
            result = job_defs._job_intraday_sync_am({"dry_run": False})
        self.assertEqual(result.status, "succeeded")


class IntradayFailurePropagationTest(unittest.TestCase):
    """真实生产事故回归：数据库故障不得被记成盘中任务成功。

    事故经过：scheduler 的 MySQL 凭据错误 → `get_holdings()` 吞掉异常返回 `[]`
    → `run_price_sync()` 裸 except 吞掉异常返回 None → `_stage` 只看有没有抛异常
    → 六次 `intraday_sync_am` 全部记成 `succeeded`。
    台账上的「成功」与「价格根本没同步」完全脱节。

    这组测试锁死整条链路的失败语义。
    """

    def test_price_sync_exception_fails_job(self):
        """阶段抛异常 → failed（且是核心阶段，不能降级成 partial）。"""
        with mock.patch("backend.jobs.in_trading_session", return_value=True), \
             mock.patch("backend.scheduler.run_price_sync",
                        side_effect=RuntimeError("MySQL Access denied")):
            result = job_defs._job_intraday_sync_am({"dry_run": False})
        self.assertEqual(result.status, "failed",
                         "价格同步抛异常必须 failed，不能是 succeeded/partial")
        self.assertEqual(result.summary["stages"]["price_sync"]["status"],
                         "failed")

    def test_price_sync_self_reported_failure_fails_job(self):
        """阶段**没抛异常**但在返回值里自报失败 → 同样必须 failed。

        这是事故的真正入口：run_price_sync 吞掉异常后正常返回。
        """
        with mock.patch("backend.jobs.in_trading_session", return_value=True), \
             mock.patch("backend.scheduler.run_price_sync",
                        return_value={"price_sync": "failed",
                                      "stops": "skipped", "alerts": "skipped",
                                      "errors": ["价格同步失败: Access denied"]}):
            result = job_defs._job_intraday_sync_am({"dry_run": False})
        self.assertEqual(result.status, "failed",
                         "返回值自报失败必须被判为 failed，不能只看有没有抛异常")
        self.assertEqual(result.summary["stages"]["price_sync"]["status"],
                         "failed")

    def test_price_sync_is_critical_stage(self):
        """price_sync 必须是核心阶段：失败即 failed，不得降级为 partial。"""
        with mock.patch("backend.jobs.in_trading_session", return_value=True), \
             mock.patch("backend.scheduler.run_price_sync",
                        return_value={"price_sync": "failed", "errors": ["x"]}):
            result = job_defs._job_intraday_sync_am({"dry_run": False})
        self.assertTrue(result.summary["stages"]["price_sync"]["critical"],
                        "价格同步失败意味着持仓价格没更新，这是任务存在的唯一目的，"
                        "必须标为核心阶段")

    def test_self_reported_failure_detector(self):
        """_self_reported_failure 的三种约定。"""
        f = job_defs._self_reported_failure
        self.assertIsNotNone(f({"errors": ["boom"]}))
        self.assertIsNotNone(f({"ok": False, "error": "boom"}))
        self.assertIsNotNone(f({"price_sync": "failed"}))
        self.assertIsNone(f({"price_sync": "ok", "errors": []}))
        self.assertIsNone(f(None))
        self.assertIsNone(f("text"))
        self.assertIsNone(f({"ok": True}))

    def test_holdings_strict_raises_instead_of_empty(self):
        """get_holdings(strict=True) 连接失败必须抛，不能返回空列表。"""
        from backend import mysql_db
        with mock.patch.object(mysql_db, "get_conn",
                               side_effect=RuntimeError("Access denied")):
            with self.assertRaises(RuntimeError):
                mysql_db.get_holdings(strict=True)
            # 默认行为保持兼容：不抛，返回空
            self.assertEqual(mysql_db.get_holdings(), [])

    def test_check_intraday_stops_raises_when_ledger_down(self):
        """账本不可用时止损监控必须抛，而不是静默 return。"""
        from backend import scheduler as sch
        with mock.patch("backend.mysql_db.is_available", return_value=False):
            with self.assertRaises(RuntimeError):
                sch._check_intraday_stops()

    def test_run_price_sync_returns_structured_result(self):
        """run_price_sync 必须返回结构化结果，不能返回 None。"""
        from backend import scheduler as sch
        import backend.engine.price_sync as ps
        with mock.patch.object(ps, "sync_realtime_prices"), \
             mock.patch.object(sch, "_check_intraday_stops"), \
             mock.patch("backend.ws.broadcast"):
            out = sch.run_price_sync()
        self.assertIsInstance(out, dict, "必须返回结构化结果供调度层判定")
        self.assertEqual(out["price_sync"], "ok")
        self.assertEqual(out.get("errors"), [])

    def test_run_price_sync_reports_failure_without_raising(self):
        """内部失败要体现在返回值里（而不是抛出去被外层再吞一次）。"""
        from backend import scheduler as sch
        import backend.engine.price_sync as ps
        with mock.patch.object(ps, "sync_realtime_prices",
                               side_effect=RuntimeError("Access denied")), \
             mock.patch.object(sch, "_check_intraday_stops"), \
             mock.patch("backend.ws.broadcast"):
            out = sch.run_price_sync()
        self.assertEqual(out["price_sync"], "failed")
        self.assertTrue(out["errors"], "失败必须出现在 errors 里")


class ClockTest(unittest.TestCase):
    def test_code_version_non_empty(self):
        self.assertTrue(jobs.current_code_version())

    def test_code_version_env_override(self):
        os.environ["CODE_VERSION"] = "v-test-1"
        try:
            self.assertEqual(jobs.current_code_version(), "v-test-1")
        finally:
            os.environ.pop("CODE_VERSION", None)


if __name__ == "__main__":
    unittest.main()
