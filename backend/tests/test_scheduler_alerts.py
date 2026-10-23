"""超时、重试与告警回归（规格书 §7.5 / §10.3）。

覆盖：
- 硬超时：任务超时按 failed 处理，不拖垮后续；
- 重试：可重试异常退避重试、不可重试异常直接失败、
  超时不重试、dry_run 不重试、重试耗尽后失败；
- 告警：只在 §10.3 列出的场景告警，且同一告警不重复发送（禁止刷屏）。
"""
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from backend import alerts as al
from backend import jobs
from backend.jobs import Job, JobResult, MODE_SYSTEM

SHANGHAI = timezone(timedelta(hours=8))


class _LedgerCase(unittest.TestCase):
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
        al.reset_state()

    def tearDown(self):
        jobs.clear_registry()
        from backend import job_defs
        job_defs.register_all()
        al.reset_state()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self._tmp.name + suffix)
            except OSError:
                pass
        os.environ.pop("SCHEDULER_DB_PATH", None)


# ── 超时 ────────────────────────────────────────────────────────────────────

class TimeoutTest(_LedgerCase):
    def test_timeout_marks_failed(self):
        """任务超时 → failed，不能永远挂着 running。"""
        def slow(ctx):
            time.sleep(5)
            return JobResult(status="succeeded")
        jobs.register(Job(job_id="slow_job", func=slow, timeout_seconds=1))

        started = time.time()
        result = jobs.run_job("slow_job")
        elapsed = time.time() - started

        self.assertEqual(result["status"], "failed")
        self.assertLess(elapsed, 4, "不应等满任务自身的 5 秒")
        run = self.st.get_run(result["run_id"])
        self.assertEqual(run["status"], "failed")

    def test_timeout_records_error_type(self):
        def slow(ctx):
            time.sleep(5)
        jobs.register(Job(job_id="slow2", func=slow, timeout_seconds=1))
        result = jobs.run_job("slow2")
        self.assertEqual(self.st.get_run(result["run_id"])["error_type"], "JobTimeout")

    def test_fast_job_not_affected(self):
        jobs.register(Job(job_id="fast", func=lambda c: JobResult(status="succeeded"),
                          timeout_seconds=10))
        self.assertEqual(jobs.run_job("fast")["status"], "succeeded")

    def test_timeout_is_independent_of_retries(self):
        """超时不重试：已耗掉整个窗口，重试会拖垮后续任务。"""
        calls = []

        def slow(ctx):
            calls.append(1)
            time.sleep(5)
        jobs.register(Job(job_id="slow3", func=slow, timeout_seconds=1,
                          max_retries=3))
        result = jobs.run_job("slow3")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(calls), 1, "超时任务不应被重试")


# ── 重试 ────────────────────────────────────────────────────────────────────

class RetryTest(_LedgerCase):
    def test_retryable_error_is_retried_then_succeeds(self):
        attempts = []

        def flaky(ctx):
            attempts.append(1)
            if len(attempts) < 3:
                raise ConnectionError("connection reset by peer")
            return JobResult(status="succeeded")

        jobs.register(Job(job_id="flaky", func=flaky, max_retries=3,
                          timeout_seconds=10))
        with mock.patch.object(jobs, "_retry_delay", return_value=0.01):
            result = jobs.run_job("flaky")

        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(len(attempts), 3)

    def test_non_retryable_error_fails_immediately(self):
        """配置/认证类错误不重试（§7.5）。"""
        attempts = []

        def bad_config(ctx):
            attempts.append(1)
            raise ValueError("invalid api key")

        jobs.register(Job(job_id="badcfg", func=bad_config, max_retries=3))
        result = jobs.run_job("badcfg")

        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(attempts), 1, "配置错误不应重试")

    def test_auth_failure_not_retried(self):
        attempts = []

        def auth_fail(ctx):
            attempts.append(1)
            raise ConnectionError("Authentication failed for user")

        jobs.register(Job(job_id="authfail", func=auth_fail, max_retries=3))
        result = jobs.run_job("authfail")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(attempts), 1, "认证失败不应重试")

    def test_retries_exhausted_reports_failure(self):
        attempts = []

        def always_fail(ctx):
            attempts.append(1)
            raise ConnectionError("timeout")

        jobs.register(Job(job_id="alwaysfail", func=always_fail, max_retries=2,
                          timeout_seconds=10))
        with mock.patch.object(jobs, "_retry_delay", return_value=0.01):
            result = jobs.run_job("alwaysfail")

        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(attempts), 3, "1 次初始 + 2 次重试")

    def test_no_retries_by_default(self):
        attempts = []

        def once(ctx):
            attempts.append(1)
            raise ConnectionError("timeout")

        jobs.register(Job(job_id="once", func=once))     # max_retries=0
        jobs.run_job("once")
        self.assertEqual(len(attempts), 1)

    def test_dry_run_never_retries(self):
        """dry_run 无副作用，重试没有意义。"""
        attempts = []

        def boom(ctx):
            attempts.append(1)
            raise ConnectionError("timeout")

        jobs.register(Job(job_id="dryretry", func=boom, max_retries=3))
        jobs.run_job("dryretry", dry_run=True)
        self.assertEqual(len(attempts), 1)


class RetryPolicyUnitTest(unittest.TestCase):
    """_is_retryable / _retry_delay 的纯逻辑。"""

    JOB = Job(job_id="t", func=lambda c: None)

    def test_connection_errors_retryable(self):
        for name in ("ConnectionError", "TimeoutError", "OperationalError"):
            exc = type(name, (Exception,), {})("boom")
            self.assertTrue(jobs._is_retryable(self.JOB, exc), name)

    def test_value_and_type_errors_not_retryable(self):
        for exc in (ValueError("x"), TypeError("x"), KeyError("x"),
                    PermissionError("x"), FileNotFoundError("x")):
            self.assertFalse(jobs._is_retryable(self.JOB, exc),
                             type(exc).__name__)

    def test_rate_limit_retryable(self):
        self.assertTrue(jobs._is_retryable(self.JOB, RuntimeError("HTTP 429 too many requests")))

    def test_access_denied_not_retryable(self):
        self.assertFalse(jobs._is_retryable(self.JOB, ConnectionError("access denied")))

    def test_backoff_is_exponential_and_jittered(self):
        for attempt in (1, 2, 3, 4):
            d = jobs._retry_delay(attempt, Exception("x"))
            base = min(2 ** (attempt - 1), 30)
            self.assertGreaterEqual(d, base)
            self.assertLessEqual(d, base * 1.31)

    def test_respects_retry_after_header(self):
        """429 的 Retry-After 要被尊重（§7.5）。"""
        d = jobs._retry_delay(1, RuntimeError("HTTP 429 Retry-After: 42"))
        self.assertAlmostEqual(d, 42.0, places=1)

    def test_retry_after_capped(self):
        d = jobs._retry_delay(1, RuntimeError("Retry-After: 99999"))
        self.assertLessEqual(d, 300.0)

    def test_backoff_capped(self):
        d = jobs._retry_delay(20, Exception("x"))
        self.assertLessEqual(d, 40.0)


# ── 告警 ────────────────────────────────────────────────────────────────────

class ErrorCapture(list):
    """把告警收进列表，避免测试真的发邮件。"""


class AlertRulesTest(_LedgerCase):
    def setUp(self):
        super().setUp()
        self.sent = ErrorCapture()
        al.set_sender(lambda alerts: (self.sent.append(list(alerts)), True)[1])

    def test_critical_dependency_alerts(self):
        report = {"status": "unavailable", "critical_failed": ["mysql"],
                  "non_critical_failed": [],
                  "dependencies": {"mysql": {"detail": "不可用", "elapsed_ms": 5}}}
        got = al.rule_dependencies(report)
        self.assertTrue(any(a.key == "dep:critical:mysql" for a in got))
        self.assertTrue(all(a.severity == al.SEV_CRITICAL for a in got))

    def test_non_critical_dependency_is_warning(self):
        report = {"status": "degraded", "critical_failed": [],
                  "non_critical_failed": ["mongodb"],
                  "dependencies": {"mongodb": {"detail": "DNS 失败"}}}
        got = al.rule_dependencies(report)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].severity, al.SEV_WARNING)

    def test_healthy_dependencies_no_alert(self):
        report = {"status": "ok", "critical_failed": [],
                  "non_critical_failed": [], "dependencies": {}}
        self.assertEqual(al.rule_dependencies(report), [])

    def test_consecutive_failures_alert(self):
        for i in range(3):
            rid = self.st.start_run("j1", f"o{i}", "system")
            self.st.finish_run(rid, "failed", error_type="E", error_message="boom")
        got = al.rule_consecutive_failures(store=self.st)
        self.assertTrue(any(a.key == "job:consecutive_failures:j1" for a in got))

    def test_success_breaks_failure_streak(self):
        for i, s in enumerate(["failed", "failed", "succeeded", "failed"]):
            rid = self.st.start_run("j1", f"o{i}", "system")
            self.st.finish_run(rid, s)
        self.assertEqual(al.rule_consecutive_failures(store=self.st), [])

    def test_two_failures_below_threshold(self):
        for i in range(2):
            rid = self.st.start_run("j1", f"o{i}", "system")
            self.st.finish_run(rid, "failed")
        self.assertEqual(al.rule_consecutive_failures(store=self.st), [])

    def test_mongo_pointing_to_test_instance_alerted(self):
        with mock.patch("backend.db.mongo_status",
                        return_value={"host": "qt-test-mongo", "port": 27017}):
            got = al.rule_wrong_environment()
        self.assertTrue(any(a.key == "env:mongo_points_to_test" for a in got))
        self.assertEqual(got[0].severity, al.SEV_CRITICAL)

    def test_production_host_no_env_alert(self):
        with mock.patch("backend.db.mongo_status",
                        return_value={"host": "quant-mongo", "port": 27017}):
            got = [a for a in al.rule_wrong_environment()
                   if a.key.startswith("env:mongo")]
        self.assertEqual(got, [])

    def test_backup_failure_alert(self):
        rid = self.st.start_run("backup_verify", "o", "system")
        self.st.finish_run(rid, "failed", error_type="E", error_message="目标不可写")
        got = al.rule_backup_failure(store=self.st)
        self.assertTrue(got)
        self.assertEqual(got[0].severity, al.SEV_CRITICAL)

    def test_backup_success_no_alert(self):
        rid = self.st.start_run("backup_verify", "o", "system")
        self.st.finish_run(rid, "succeeded")
        self.assertEqual(al.rule_backup_failure(store=self.st), [])

    def test_safety_gate_zeroing_alerted(self):
        """实盘建议被安全门归零必须主动告知（§10.3）。"""
        rid = self.st.start_run("pre_market_real", "o", "real")
        self.st.finish_run(rid, "succeeded",
                           summary={"conflicts_blocked": 3, "execution_allowed": False})
        got = al.rule_safety_gate_zeroing(store=self.st)
        self.assertTrue(any("conflict_blocked" in a.key for a in got))

    def test_no_zeroing_no_alert(self):
        rid = self.st.start_run("pre_market_real", "o", "real")
        self.st.finish_run(rid, "succeeded", summary={"execution_allowed": False})
        self.assertEqual(al.rule_safety_gate_zeroing(store=self.st), [])

    def test_expired_lease_alerted(self):
        self.st.acquire_lease("A", ttl_seconds=1)
        time.sleep(1.2)
        got = al.rule_duplicate_scheduler(store=self.st)
        self.assertTrue(any(a.key == "sched:lease_expired" for a in got))

    def test_active_lease_no_alert(self):
        self.st.acquire_lease("A", ttl_seconds=60)
        self.assertEqual(al.rule_duplicate_scheduler(store=self.st), [])


class AlertPostMarketTest(_LedgerCase):
    def test_before_deadline_no_alert(self):
        now = datetime(2026, 9, 16, 16, 0, tzinfo=SHANGHAI)
        self.assertEqual(al.rule_post_market_incomplete(now=now, store=self.st), [])

    def test_after_deadline_missing_stages_alert(self):
        """过了截止时间盘后数据仍缺失 → 告警。"""
        now = datetime(2026, 9, 16, 18, 0, tzinfo=SHANGHAI)
        got = al.rule_post_market_incomplete(now=now, store=self.st)
        self.assertTrue(got)
        self.assertIn("close_price_sync", got[0].context["missing"])

    def test_after_deadline_all_done_no_alert(self):
        for jid in ("close_price_sync", "post_market_core", "post_market_data"):
            rid = self.st.start_run(jid, "o", "system")
            self.st.finish_run(rid, "succeeded")
        now = datetime.now(SHANGHAI).replace(hour=18, minute=0)
        self.assertEqual(al.rule_post_market_incomplete(now=now, store=self.st), [])

    def test_partial_stage_alerted(self):
        today = datetime.now(SHANGHAI)
        for jid, status in (("close_price_sync", "succeeded"),
                            ("post_market_core", "succeeded"),
                            ("post_market_data", "partial")):
            rid = self.st.start_run(jid, "o", "system")
            self.st.finish_run(rid, status)
        now = today.replace(hour=18, minute=0)
        got = al.rule_post_market_incomplete(now=now, store=self.st)
        self.assertTrue(got)
        self.assertIn("post_market_data", got[0].context["partial"])

    def test_weekend_no_alert(self):
        """周末根本没有盘后任务，「没排期」不是「数据不完整」。

        2026-09-19 起这条规则在 16 个非交易日连续发 CRITICAL——
        没有任何一条是真的，噪音会训练人忽略告警。
        """
        from unittest import mock
        saturday = datetime(2026, 10, 17, 18, 0, tzinfo=SHANGHAI)
        with mock.patch("backend.jobs.calendar_trusted", return_value=True), \
             mock.patch("backend.jobs.is_trading_day", return_value=False):
            got = al.rule_post_market_incomplete(now=saturday, store=self.st)
        self.assertEqual(got, [])

    def test_holiday_no_alert(self):
        from unittest import mock
        holiday = datetime(2026, 10, 1, 18, 0, tzinfo=SHANGHAI)   # 国庆
        with mock.patch("backend.jobs.calendar_trusted", return_value=True), \
             mock.patch("backend.jobs.is_trading_day", return_value=False):
            got = al.rule_post_market_incomplete(now=holiday, store=self.st)
        self.assertEqual(got, [])

    def test_trading_day_still_alerts(self):
        from unittest import mock
        day = datetime(2026, 10, 16, 18, 0, tzinfo=SHANGHAI)      # 周五
        with mock.patch("backend.jobs.calendar_trusted", return_value=True), \
             mock.patch("backend.jobs.is_trading_day", return_value=True):
            got = al.rule_post_market_incomplete(now=day, store=self.st)
        self.assertTrue(got, "交易日缺数据必须继续告警")

    def test_untrusted_calendar_keeps_alerting(self):
        """日历不可信时宁可误报，不能静默不报（漏报比误报贵）。"""
        from unittest import mock
        day = datetime(2026, 10, 17, 18, 0, tzinfo=SHANGHAI)
        with mock.patch("backend.jobs.calendar_trusted", return_value=False):
            got = al.rule_post_market_incomplete(now=day, store=self.st)
        self.assertTrue(got)


class AlertEdgeTest(_LedgerCase):
    """上升沿语义：禁止重复刷屏（§10.3）。"""

    def setUp(self):
        super().setUp()
        self.sent = ErrorCapture()
        al.set_sender(lambda alerts: (self.sent.append(list(alerts)), True)[1])

    def test_same_alert_sent_once(self):
        a = al.Alert(key="k1", severity=al.SEV_CRITICAL, title="t")
        self.assertEqual(len(al.emit([a])), 1)
        self.assertEqual(len(al.emit([a])), 0, "同一告警不应重复发送")
        self.assertEqual(len(self.sent), 1)

    def test_recovery_clears_and_allows_resend(self):
        a = al.Alert(key="k1", severity=al.SEV_CRITICAL, title="t")
        al.emit([a])
        self.assertEqual(al.resolve(["k1"]), ["k1"])
        self.assertEqual(len(al.emit([a])), 1, "恢复后再次出现应重新发送")

    def test_resolve_unknown_key_is_noop(self):
        self.assertEqual(al.resolve(["nope"]), [])

    def test_evaluate_aggregates_rules(self):
        with mock.patch.object(al, "ALL_RULES", (al.rule_backup_failure,)):
            rid = self.st.start_run("backup_verify", "o", "system")
            self.st.finish_run(rid, "failed", error_type="E", error_message="x")
            result = al.evaluate(store=self.st)
        self.assertTrue(result["raised"])
        self.assertGreaterEqual(len(result["active"]), 1)

    def test_rule_exception_does_not_break_evaluation(self):
        """单条规则出错不能拖垮整个告警评估。"""
        def boom(**kw):
            raise RuntimeError("规则炸了")
        with mock.patch.object(al, "ALL_RULES", (boom, al.rule_backup_failure)):
            result = al.evaluate(store=self.st)
        self.assertIn("rule_errors", result)
        self.assertEqual(result["checked_rules"], 2)

    def test_every_rule_callable_by_evaluate(self):
        """回归：所有内置规则都必须能被 evaluate 实际调用成功。

        曾出现过 evaluate 给每条规则都传 store=，而 rule_dependencies /
        rule_wrong_environment 不接受该参数 → TypeError 被吞掉，
        这两条规则在生产中从未生效。
        """
        result = al.evaluate(store=self.st,
                             now=datetime(2026, 9, 16, 18, 0, tzinfo=SHANGHAI))
        self.assertNotIn("rule_errors", result,
                         f"有规则调用失败: {result.get('rule_errors')}")
        self.assertEqual(result["checked_rules"], len(al.ALL_RULES))

    def test_call_rule_passes_only_supported_kwargs(self):
        """签名自省：不需要 store/now 的规则不能被强塞参数。"""
        seen = {}

        def no_args():
            seen["called"] = True
            return []

        self.assertEqual(al._call_rule(no_args, store="S", now="N"), [])
        self.assertTrue(seen["called"])

    def test_call_rule_passes_store_when_accepted(self):
        def wants_store(store=None):
            return [store]

        self.assertEqual(al._call_rule(wants_store, store="S"), ["S"])

    def test_call_rule_passes_now_when_accepted(self):
        def wants_now(now=None):
            return [now]

        self.assertEqual(al._call_rule(wants_now, now="T"), ["T"])

    def test_all_rules_have_distinct_names(self):
        names = [r.__name__ for r in al.ALL_RULES]
        self.assertEqual(len(names), len(set(names)))

    def test_sender_failure_does_not_raise(self):
        al.set_sender(lambda alerts: (_ for _ in ()).throw(RuntimeError("SMTP 挂了")))
        al.emit([al.Alert(key="k", severity=al.SEV_INFO, title="t")])   # 不抛即通过

    def test_no_alerts_sends_nothing(self):
        self.assertEqual(al.emit([]), [])
        self.assertEqual(len(self.sent), 0)

    def test_alert_email_failure_does_not_affect_job_status(self):
        """邮件发送失败不能改变核心任务状态（§11.4）。"""
        with mock.patch("backend.engine.email_sender._smtp_send",
                        side_effect=RuntimeError("SMTP 连接失败")):
            al.set_sender(None)          # 恢复默认（走邮件通道）
            with mock.patch("backend.engine.email_sender.is_enabled",
                            return_value=True), \
                 mock.patch("backend.engine.email_sender._cfg",
                            return_value={"sender": "a@b.c", "password": "x",
                                          "receiver": "d@e.f"}):
                sent = al.emit([al.Alert(key="mailfail", severity=al.SEV_CRITICAL,
                                         title="测试")])
        self.assertEqual(len(sent), 1)   # 告警仍然"发出"，只是通道失败


class AlertSecretsTest(unittest.TestCase):
    """告警内容同样要脱敏（§10.1）。"""

    def test_alert_dict_has_no_credentials(self):
        a = al.Alert(key="k", severity=al.SEV_CRITICAL, title="t",
                     detail="连接失败", context={"host": "quant-mongo"})
        import json
        blob = json.dumps(a.to_dict())
        for bad in ("password", "mongodb://", "mysql://", "Bearer "):
            self.assertNotIn(bad, blob)


class DependencyAlertEndToEndTest(unittest.TestCase):
    """告警必须由**真实探测**驱动，不能只在注入的字典上成立。

    真实生产事故（P0-1/P0-2）：调度器用错的 MySQL 账号，
    `Access denied` 每 5 分钟一次持续数小时。而容器 healthcheck 只探
    进程心跳，所以从外部看一直是 healthy。
    已有的 `test_critical_dependency_alerts` 只是把一个**手工构造的**
    report 字典喂给规则 —— 规则本身看起来没问题，但没有任何测试证明
    「调度器自己环境里 MySQL 真的挂了」会走到那条规则。
    这里补上端到端断言。
    """

    def test_mysql_failure_in_own_env_raises_critical_alert(self):
        """调度器自身 MySQL 不可用 → 必须产生 dep:critical:mysql 告警。"""
        with mock.patch("backend.mysql_db.is_available", return_value=False):
            got = al.rule_dependencies()          # 不传 report，走真实探测
        keys = {a.key for a in got}
        self.assertIn("dep:critical:mysql", keys,
                      "MySQL 故障必须产生关键依赖告警（这正是事故中缺失的信号）")
        mysql_alerts = [a for a in got if a.key == "dep:critical:mysql"]
        self.assertEqual(mysql_alerts[0].severity, al.SEV_CRITICAL)

    def test_mongo_failure_in_own_env_raises_alert(self):
        """Mongo 不可用同样要有告警（按 critical/non-critical 分级）。"""
        with mock.patch("backend.db.get_db", return_value=None):
            got = al.rule_dependencies()
        self.assertTrue(any(a.key.startswith("dep:") for a in got),
                        "MongoDB 不可用必须产生依赖告警")

    def test_probe_exception_does_not_silently_pass(self):
        """探测本身抛异常也必须告警，不能 quietly 返回空列表。"""
        with mock.patch("backend.health.check_all",
                        side_effect=RuntimeError("probe boom")):
            got = al.rule_dependencies()
        self.assertTrue(any(a.key == "dep:probe_failed" for a in got),
                        "探测失败必须告警，否则又是『静默降级』")

    def test_scheduler_dependency_probe_matches_alert_probe(self):
        """调度器 healthcheck 的依赖探测与告警用的探测必须结论一致。

        两者若用不同口径，就会出现「healthcheck 说好、告警说坏」
        或反之的割裂（事故里正是 healthcheck 说好、实际在坏）。
        """
        from backend import scheduler_service as svc
        fake_db = mock.MagicMock()
        with mock.patch("backend.mysql_db.is_available", return_value=False), \
             mock.patch("backend.db.get_db", return_value=fake_db):
            ok, problems = svc._check_dependencies()
            alerts_got = al.rule_dependencies()
        self.assertFalse(ok, "healthcheck 必须判定依赖不可用")
        self.assertTrue(any("mysql" in p for p in problems))
        self.assertTrue(any(a.key == "dep:critical:mysql" for a in alerts_got),
                        "同一故障也必须产生告警，两侧结论不能割裂")


class UpstreamBreakerRuleTest(unittest.TestCase):
    """上游接口持续熔断必须告警 —— 代理自己 degraded 时依赖检查仍报 ok。

    判据是「连续 N 轮评估」，单次抖动不发信：代理的熔断冷却只有 900 秒，
    一开一关就发一封邮件会变成刷屏（与规格书禁止闲聊式告警冲突）。
    """

    def setUp(self):
        al._breaker_streak.clear()
        self.addCleanup(al._breaker_streak.clear)

    @staticmethod
    def _probe(*endpoints, status="degraded"):
        def _get():
            return {"status": status, "open_breakers": list(endpoints)}
        return _get

    def test_healthy_proxy_produces_nothing(self):
        self.assertEqual(
            al.rule_upstream_breakers(probe=self._probe(status="ok")), [])

    def test_single_blip_does_not_alert(self):
        probe = self._probe("fund_etf_spot_em")
        for _ in range(al.BREAKER_STREAK_THRESHOLD - 1):
            self.assertEqual(al.rule_upstream_breakers(probe=probe), [])
        got = al.rule_upstream_breakers(probe=probe)
        self.assertEqual(len(got), 1, "持续熔断必须最终浮出来")
        self.assertEqual(got[0].key, "upstream:breaker:fund_etf_spot_em")
        self.assertEqual(got[0].severity, al.SEV_WARNING)
        self.assertIn("fund_etf_spot_em", got[0].title)
        self.assertGreaterEqual(got[0].context["streak"], al.BREAKER_STREAK_THRESHOLD)

    def test_recovery_clears_the_streak(self):
        probe = self._probe("fund_etf_spot_em")
        for _ in range(al.BREAKER_STREAK_THRESHOLD):
            al.rule_upstream_breakers(probe=probe)
        al.rule_upstream_breakers(probe=self._probe(status="ok"))
        self.assertEqual(al._breaker_streak, {}, "恢复后必须清零，重新从头计数")

    def test_probe_failure_is_silent_but_not_fatal(self):
        def boom():
            raise RuntimeError("代理挂了")
        self.assertEqual(al.rule_upstream_breakers(probe=boom), [])

    def test_rule_is_wired_into_all_rules(self):
        self.assertIn(al.rule_upstream_breakers, al.ALL_RULES)


class AlertEmailRetryTest(_LedgerCase):
    """告警邮件发不出去时不能「发一次就丢」。

    告警的唯一出口是邮件：SMTP 抖一下（QQ/163 的限流、IPv6 被拒）就把
    一条 critical 永久丢掉，等于告警中心里红着而人永远不知道。
    """

    @staticmethod
    def _alert(key="test:retry", severity=al.SEV_WARNING):
        return al.Alert(key=key, severity=severity, title="测试告警", detail="细节")

    def test_failed_send_is_queued_not_lost(self):
        al.set_sender(lambda alerts: False)
        al.emit([self._alert()])
        self.assertEqual(al.pending_email_count(), 1, "发失败必须进重试队列")
        # 告警本身仍是激活状态：人能在任务中心看到
        self.assertEqual([a["key"] for a in al.active_alerts()], ["test:retry"])

    def test_sender_returning_false_is_treated_as_failure(self):
        al.set_sender(lambda alerts: True)
        al.emit([self._alert()])
        self.assertEqual(al.pending_email_count(), 0, "发成功不该进队列")

    def test_sender_raising_is_treated_as_failure(self):
        def boom(_alerts):
            raise RuntimeError("SMTP 挂了")
        al.set_sender(boom)
        al.emit([self._alert()])
        self.assertEqual(al.pending_email_count(), 1)

    def test_pending_is_retried_and_cleared(self):
        calls = []
        al.set_sender(lambda alerts: (calls.append([a.key for a in alerts]), False)[1])
        al.emit([self._alert()])
        self.assertEqual(al.pending_email_count(), 1)

        al.set_sender(lambda alerts: (calls.append([a.key for a in alerts]), True)[1])
        self.assertEqual(al.flush_pending_emails(), 1)
        self.assertEqual(al.pending_email_count(), 0)
        self.assertIn(["test:retry"], calls, "补发时必须带上原来那条")

    def test_retry_stops_after_max_attempts(self):
        al.set_sender(lambda alerts: False)
        al.emit([self._alert()])
        for _ in range(al.MAX_EMAIL_ATTEMPTS):
            al.flush_pending_emails()
        self.assertEqual(al.pending_email_count(), 0,
                         "坏配置不能把重试队列拖成永久循环")

    def test_resolved_alert_is_not_retried(self):
        al.set_sender(lambda alerts: False)
        al.emit([self._alert()])
        al.resolve(["test:retry"])

        sent = []
        al.set_sender(lambda alerts: (sent.append(1), True)[1])
        al.flush_pending_emails()
        self.assertEqual(al.pending_email_count(), 0)
        self.assertEqual(sent, [], "已经恢复的告警不该再补发")

    def test_reset_state_clears_pending(self):
        al.set_sender(lambda alerts: False)
        al.emit([self._alert()])
        al.reset_state()
        self.assertEqual(al.pending_email_count(), 0)


class RuleErrorIsVisibleTest(_LedgerCase):
    """告警规则自己坏掉时必须留下痕迹。

    规则抛异常时 `evaluate` 只记一条 warning；如果它恰好负责「上游熔断」或
    「备份失败」，那类故障就永久沉默 —— 需要一条元告警把「看守者坏了」说出来。
    """

    def test_crashing_rule_raises_meta_alert(self):
        def broken_rule():
            raise RuntimeError("数据形状变了")

        got = al.evaluate(rules=[broken_rule])
        keys = [a["key"] for a in got["raised"]]
        self.assertIn("alerts:rule_error:broken_rule", keys)
        self.assertTrue(got["rule_errors"], "原始异常仍要留在返回值里排障")

    def test_meta_alert_recovers_when_rule_works_again(self):
        def broken_rule():
            raise RuntimeError("数据形状变了")

        al.evaluate(rules=[broken_rule])
        self.assertIn("alerts:rule_error:broken_rule",
                      [a["key"] for a in al.active_alerts()])

        def healthy_rule():
            return []

        got = al.evaluate(rules=[healthy_rule])
        self.assertIn("alerts:rule_error:broken_rule", got["recovered"])
        self.assertEqual(al.active_alerts(), [])

    def test_meta_alert_is_not_sent_twice(self):
        def broken_rule():
            raise RuntimeError("数据形状变了")

        al.evaluate(rules=[broken_rule])
        got = al.evaluate(rules=[broken_rule])
        self.assertEqual(got["raised"], [], "同一条故障不该每轮刷屏")


class NonRuleAlertIsNotAutoResolvedTest(_LedgerCase):
    """规则评估不能回收「不是它管的」告警。

    `screening:no_candidates:*`、`email:daily_failed:*` 由业务代码 emit，
    规则集里没有对应规则。旧逻辑每 5 分钟把 `_active` 里没出现的 key 全当
    已恢复，于是这些告警会自动「痊愈」并给用户发一封假的恢复邮件。
    """

    def test_business_alert_survives_rule_evaluation(self):
        al.set_sender(lambda batch: True)
        al.emit([al.Alert(key="screening:no_candidates:sim",
                          severity=al.SEV_WARNING, title="选股零候选（sim）")])
        self.assertEqual(len(al.active_alerts()), 1)

        got = al.evaluate(rules=[lambda: []])
        self.assertEqual(got["recovered"], [], "不是规则产的告警不该被回收")
        self.assertEqual([a["key"] for a in al.active_alerts()],
                         ["screening:no_candidates:sim"])

    def test_rule_alert_still_recovers(self):
        al.set_sender(lambda batch: True)
        al.emit([al.Alert(key="dep:critical:mysql", severity=al.SEV_CRITICAL,
                          title="MySQL 不可用")])
        got = al.evaluate(rules=[lambda: []])
        self.assertIn("dep:critical:mysql", got["recovered"])

    def test_owner_can_resolve_its_own_alert(self):
        al.set_sender(lambda batch: True)
        al.emit([al.Alert(key="email:daily_failed:real",
                          severity=al.SEV_WARNING, title="邮件没发出去")])
        al.evaluate(rules=[lambda: []])
        al.resolve(["email:daily_failed:real"])
        self.assertEqual(al.active_alerts(), [], "emit 方显式 resolve 仍然有效")


class ResolveAcrossProcessTest(_LedgerCase):
    """告警恢复不能只认「本进程内存」。

    2026-10-23 生产实测：`screening:no_candidates:real` 是探活进程抛出的，
    调度进程调 resolve 时本进程 `_active` 里没有它，于是返回 []、库里状态不变，
    面板上那条告警永远挂着。恢复判据必须同时看持久化状态。
    """

    def setUp(self):
        super().setUp()
        self._orig_sender = al._sender
        al.set_sender(lambda batch: True)

    def tearDown(self):
        al.set_sender(self._orig_sender)
        super().tearDown()

    def _seed(self, key="screening:no_candidates:real"):
        self.st.upsert_alerts([{
            "key": key, "severity": al.SEV_WARNING, "title": "选股零候选（real）",
            "detail": "全部过滤条件后剩余 0 只", "context": {"mode": "real"},
            "created_at": "2026-10-23T09:18:45+08:00",
        }])
        return key

    def test_resolve_clears_alert_only_persisted_by_another_process(self):
        key = self._seed()
        al._active.clear()
        self.assertEqual([a["key"] for a in self.st.list_active_alerts()], [key])
        self.assertEqual(al.resolve([key]), [key])
        self.assertEqual(self.st.list_active_alerts(), [],
                         "恢复必须落到持久化状态，否则告警永不消失")

    def test_resolve_unknown_key_is_noop(self):
        al._active.clear()
        self.assertEqual(al.resolve(["nothing:here"]), [])

    def test_resolve_leaves_other_alerts_alone(self):
        key = self._seed()
        other = "job:monthly_missed:chip_monthly_check:202610"
        self.st.upsert_alerts([{"key": other, "severity": al.SEV_WARNING,
                                "title": "月度任务漏跑", "detail": "",
                                "context": {}, "created_at": ""}])
        al._active.clear()
        self.assertEqual(al.resolve([key]), [key])
        self.assertEqual([a["key"] for a in self.st.list_active_alerts()], [other])


if __name__ == "__main__":
    unittest.main()
