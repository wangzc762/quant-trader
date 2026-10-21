"""调度 API 回归（规格书 §9.1）。

覆盖：
- GET 接口不泄露密钥/连接串/堆栈；
- POST 管理接口默认关闭（无可靠认证时只允许本机 CLI）；
- 手动触发必须带 dry_run 并生成审计记录；
- 不存在「触发自动实盘成交」的接口。
"""
import hashlib
import json
import os
import tempfile
import unittest
from unittest import mock

from fastapi.testclient import TestClient

RAW_ADMIN_TOKEN = "t" * 32
ADMIN_TOKEN_HASH = hashlib.sha256(RAW_ADMIN_TOKEN.encode()).hexdigest()


class _ApiTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
        self._tmp.close()
        os.environ["SCHEDULER_DB_PATH"] = self._tmp.name
        os.environ["SCHEDULER_ENABLED"] = "false"

        import importlib
        from backend import admin_auth, job_defs, jobs, scheduler_store
        importlib.reload(scheduler_store)
        scheduler_store.init_db()
        jobs.clear_registry()
        job_defs.register_all()
        admin_auth.reset_rate_limiter()

        self.admin_auth = admin_auth
        os.environ.pop("SCHEDULER_ADMIN_API", None)
        os.environ.pop("SCHEDULER_ADMIN_TOKEN_SHA256", None)

        from backend.main import app
        self.client = TestClient(app)
        self.st = scheduler_store

    def _enable_admin(self, with_token: bool = True):
        """开启管理接口；with_token=False 用于验证「开启但未配置」的 503 语义。"""
        os.environ["SCHEDULER_ADMIN_API"] = "true"
        if with_token:
            os.environ["SCHEDULER_ADMIN_TOKEN_SHA256"] = ADMIN_TOKEN_HASH
        else:
            os.environ.pop("SCHEDULER_ADMIN_TOKEN_SHA256", None)
        self.admin_auth.reset_rate_limiter()

    def _auth(self, token: str = RAW_ADMIN_TOKEN):
        return {"Authorization": f"Bearer {token}"}

    def tearDown(self):
        from backend import job_defs, jobs
        jobs.clear_registry()
        job_defs.register_all()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self._tmp.name + suffix)
            except OSError:
                pass
        for key in ("SCHEDULER_DB_PATH", "SCHEDULER_ADMIN_API",
                    "SCHEDULER_ADMIN_TOKEN_SHA256"):
            os.environ.pop(key, None)


class StatusEndpointTest(_ApiTestCase):
    def test_status_shape(self):
        r = self.client.get("/api/scheduler/status")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        for key in ("server_time", "timezone", "leader", "code_version",
                    "job_count", "dependencies", "admin_api_enabled"):
            self.assertIn(key, d)

    def test_timezone_is_shanghai(self):
        """时区必须固定为上海（§11.1）。"""
        self.assertEqual(self.client.get("/api/scheduler/status").json()["timezone"],
                         "Asia/Shanghai")

    def test_declares_no_auto_execution(self):
        d = self.client.get("/api/scheduler/status").json()
        self.assertIn("不自动成交", d["execution_policy"])

    def test_status_reports_leader_absence_gracefully(self):
        d = self.client.get("/api/scheduler/status").json()
        self.assertIn("active", d["leader"])

    def test_no_secrets_in_status(self):
        body = json.dumps(self.client.get("/api/scheduler/status").json())
        for bad in ("mongodb://", "mysql://", "password", "example",
                    "root:", "Bearer ", "Traceback"):
            self.assertNotIn(bad, body, f"status 泄露了 {bad!r}")


class JobsEndpointTest(_ApiTestCase):
    def test_lists_all_jobs(self):
        r = self.client.get("/api/scheduler/jobs")
        self.assertEqual(r.status_code, 200)
        self.assertGreaterEqual(r.json()["count"], 14)

    def test_job_fields(self):
        jobs = self.client.get("/api/scheduler/jobs").json()["jobs"]
        for j in jobs:
            for key in ("job_id", "mode", "enabled", "paused", "schedule_hint",
                        "next_run_time", "last_run", "timeout_seconds"):
                self.assertIn(key, j)

    def test_paused_job_has_no_next_run_time(self):
        """暂停的任务不能显示一个永远不会发生的「下次执行」。

        2026-10-19 体检：任务中心给 nightly_backtest 显示「明天 02:10」，
        而它默认暂停、调度器根本没注册 —— 用户看到的是假计划。
        """
        jobs = {j["job_id"]: j
                for j in self.client.get("/api/scheduler/jobs").json()["jobs"]}
        paused = {jid: j for jid, j in jobs.items() if j["paused"]}
        self.assertIn("nightly_backtest", paused, "夜间回测应处于暂停状态")
        for jid, j in paused.items():
            self.assertIsNone(j["next_run_time"], f"{jid} 暂停却给了下次执行时间")
        self.assertIsNotNone(jobs["daily_report"]["next_run_time"])
        self.assertFalse(jobs["daily_report"]["paused"])

    def test_no_secrets_in_jobs(self):
        body = json.dumps(self.client.get("/api/scheduler/jobs").json())
        self.assertNotIn("mongodb://", body)
        self.assertNotIn("password", body.lower())


class RunsEndpointTest(_ApiTestCase):
    def test_empty_history(self):
        r = self.client.get("/api/scheduler/runs")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["count"], 0)

    def test_history_after_run(self):
        rid = self.st.start_run("pre_market_sim", "occ-1", "sim")
        self.st.finish_run(rid, "partial", summary={"stages": {"news": "failed"}})

        r = self.client.get("/api/scheduler/runs?job_id=pre_market_sim")
        self.assertEqual(r.json()["count"], 1)
        self.assertEqual(r.json()["runs"][0]["status"], "partial")

    def test_status_filter(self):
        for i, s in enumerate(["succeeded", "failed"]):
            rid = self.st.start_run("j", f"o{i}", "system")
            self.st.finish_run(rid, s)
        r = self.client.get("/api/scheduler/runs?status=failed")
        self.assertEqual(r.json()["count"], 1)

    def test_run_detail_includes_events(self):
        rid = self.st.start_run("j", "o", "system")
        self.st.log_event(rid, "j", "stage1", "开始")
        self.st.finish_run(rid, "succeeded")
        r = self.client.get(f"/api/scheduler/runs/{rid}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.json()["events"]), 1)
        self.assertEqual(r.json()["events"][0]["stage"], "stage1")

    def test_missing_run_404(self):
        self.assertEqual(self.client.get("/api/scheduler/runs/nope").status_code, 404)

    def test_detail_does_not_expose_stack_trace(self):
        rid = self.st.start_run("j", "o", "system")
        self.st.finish_run(rid, "failed", error_type="ValueError",
                           error_message="boom")
        body = json.dumps(self.client.get(f"/api/scheduler/runs/{rid}").json())
        self.assertNotIn("Traceback", body)
        self.assertNotIn("File \"", body)

    def test_list_does_not_leak_full_summary(self):
        rid = self.st.start_run("j", "o", "system")
        self.st.finish_run(rid, "succeeded",
                           summary={"secret_token": "abc123", "stages": {}})
        body = json.dumps(self.client.get("/api/scheduler/runs").json())
        self.assertNotIn("abc123", body)


class AdminApiGatingTest(_ApiTestCase):
    """POST 默认关闭 —— 无可靠认证时不得开放写接口（§9.1）。"""

    def test_trigger_disabled_by_default(self):
        r = self.client.post("/api/scheduler/jobs/daily_report/run",
                             json={"dry_run": True})
        self.assertEqual(r.status_code, 403)
        self.assertIn("CLI", r.json()["detail"])

    def test_enable_disabled_by_default(self):
        r = self.client.post("/api/scheduler/jobs/pre_market_sim/enable")
        self.assertEqual(r.status_code, 403)

    def test_disable_disabled_by_default(self):
        r = self.client.post("/api/scheduler/jobs/pre_market_sim/disable")
        self.assertEqual(r.status_code, 403)

    def test_trigger_works_when_explicitly_enabled(self):
        """开启开关**并且**配置了 Token 后，带 Token 才能触发（§7.2）。"""
        self._enable_admin()
        r = self.client.post("/api/scheduler/jobs/daily_report/run",
                             json={"dry_run": True}, headers=self._auth())
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertFalse(d["execution_allowed"])
        self.assertTrue(d["dry_run"])
        self.assertTrue(d["run_id"], "手动触发必须生成审计记录")

    def test_enabled_without_token_hash_is_503_not_200(self):
        """开启但未配 Token → 503，绝不放行（§7.1）。"""
        os.environ["SCHEDULER_ADMIN_API"] = "true"
        os.environ.pop("SCHEDULER_ADMIN_TOKEN_SHA256", None)
        r = self.client.post("/api/scheduler/jobs/daily_report/run",
                             json={"dry_run": True})
        self.assertEqual(r.status_code, 503)
        self.assertNotEqual(r.status_code, 200)

    def test_dry_run_defaults_to_true(self):
        """请求体不传 dry_run 时默认 dry_run —— 安全默认值。"""
        self._enable_admin()
        r = self.client.post("/api/scheduler/jobs/daily_report/run", json={},
                             headers=self._auth())
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["dry_run"])

    def test_unknown_job_not_triggerable(self):
        """未知任务先走认证与白名单，不泄露任务是否存在（§7.4）。

        关键断言是它不被执行；状态码 403/404 都可接受。
        """
        self._enable_admin()
        with mock.patch("backend.jobs.run_job") as run:
            r = self.client.post("/api/scheduler/jobs/nope/run",
                                 json={"dry_run": True}, headers=self._auth())
        self.assertIn(r.status_code, (403, 404))
        self.assertFalse(run.called, "未知任务绝不能被触发")

    def test_manual_trigger_creates_new_audit_record(self):
        self._enable_admin()
        r1 = self.client.post("/api/scheduler/jobs/daily_report/run",
                              json={"dry_run": True}, headers=self._auth())
        r2 = self.client.post("/api/scheduler/jobs/daily_report/run",
                              json={"dry_run": True}, headers=self._auth())
        self.assertNotEqual(r1.json()["run_id"], r2.json()["run_id"],
                            "每次手动触发都要有独立审计记录")
        self.assertEqual(len(self.st.list_runs(job_id="daily_report")), 2)

    def test_no_auto_trade_endpoint_exists(self):
        """绝不能存在「手动触发自动实盘成交」接口（§9.1）。"""
        paths = set()
        from backend.main import app
        for route in app.routes:
            p = getattr(route, "path", "")
            if p:
                paths.add(p)
        forbidden = ("trade", "buy", "sell", "order", "execute", "deal")
        for p in paths:
            if "/scheduler" not in p:
                continue
            low = p.lower()
            for f in forbidden:
                self.assertNotIn(
                    f, low,
                    f"调度 API 不应暴露成交相关路径: {p}")
        # 明确断言没有 execute/trade 端点
        self.assertFalse(any("execute" in p for p in paths if "/scheduler" in p))
        self.assertFalse(any("trade" in p for p in paths if "/scheduler" in p))


class AlertsEndpointTest(_ApiTestCase):
    """告警查询接口（§10.3）。GET 只读，不产生副作用。"""

    def test_empty_alerts(self):
        from backend import alerts
        alerts.reset_state()
        r = self.client.get("/api/scheduler/alerts")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["count"], 0)

    def test_returns_active_alerts(self):
        from backend import alerts
        alerts.reset_state()
        alerts.set_sender(lambda a: True)
        alerts.emit([alerts.Alert(key="k1", severity=alerts.SEV_CRITICAL,
                                  title="关键依赖不可用", detail="mysql down")])
        try:
            r = self.client.get("/api/scheduler/alerts")
            self.assertEqual(r.json()["count"], 1)
            self.assertEqual(r.json()["active"][0]["severity"], "critical")
        finally:
            alerts.reset_state()
            alerts.set_sender(None)

    def test_get_does_not_trigger_sending(self):
        """GET 不得产生副作用（不能因为在页面上刷新就发邮件）。"""
        from backend import alerts
        alerts.reset_state()
        sent = []
        alerts.set_sender(lambda a: (sent.append(a), True)[1])
        try:
            self.client.get("/api/scheduler/alerts")
            self.client.get("/api/scheduler/alerts")
            self.assertEqual(sent, [], "查询接口不应触发告警发送")
        finally:
            alerts.set_sender(None)

    def test_alert_count_in_status(self):
        d = self.client.get("/api/scheduler/status").json()
        self.assertIn("active_alert_count", d)

    def test_alerts_no_secrets(self):
        from backend import alerts
        alerts.reset_state()
        alerts.emit([alerts.Alert(key="k", severity=alerts.SEV_CRITICAL,
                                  title="依赖不可用", detail="连接失败",
                                  context={"host": "quant-mongo"})])
        try:
            body = json.dumps(self.client.get("/api/scheduler/alerts").json())
        finally:
            alerts.reset_state()
        for bad in ("password", "mongodb://", "mysql://", "Bearer "):
            self.assertNotIn(bad, body)


class MetricsEndpointTest(_ApiTestCase):
    def test_metrics_shape(self):
        r = self.client.get("/api/scheduler/metrics")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertIn("counts_by_status", d)
        self.assertIn("jobs", d)
        self.assertIn("total_runs", d)

    def test_metrics_counts_runs(self):
        for i, s in enumerate(["succeeded", "succeeded", "failed"]):
            rid = self.st.start_run("j", f"o{i}", "system")
            self.st.finish_run(rid, s)
        d = self.client.get("/api/scheduler/metrics").json()
        self.assertEqual(d["counts_by_status"]["succeeded"], 2)
        self.assertEqual(d["total_runs"], 3)

    def test_metrics_no_secrets(self):
        body = json.dumps(self.client.get("/api/scheduler/metrics").json())
        for bad in ("mongodb://", "mysql://", "password"):
            self.assertNotIn(bad, body)


class OpenApiSchemaTest(_ApiTestCase):
    """`/openapi.json` 必须能生成。

    事故背景（2026-10-21 生产）：`enable_job`/`disable_job` 的 body 注解写成
    `Optional["ToggleRequest"]`，而类定义在路由之后 —— FastAPI 装饰时解析不到，
    整个 schema 生成抛 PydanticUserError，`/openapi.json` 直接 500。
    文档、客户端生成、以及任何按 schema 校验的调用方全部失效。
    """

    def test_openapi_builds(self):
        r = self.client.get("/openapi.json")
        self.assertEqual(r.status_code, 200, r.text[:200])

    def test_openapi_has_scheduler_paths(self):
        spec = self.client.get("/openapi.json").json()
        self.assertIn("/api/scheduler/jobs", spec["paths"])
        self.assertIn("/api/scheduler/jobs/{job_id}/enable", spec["paths"])

    def test_toggle_body_schema_is_resolved(self):
        spec = self.client.get("/openapi.json").json()
        op = spec["paths"]["/api/scheduler/jobs/{job_id}/enable"]["post"]
        body = json.dumps(op)
        self.assertNotIn("ForwardRef", body)


class RunSummaryVisibilityTest(_ApiTestCase):
    """列表接口不能把「缺了哪一环」丢掉。

    事故背景：`daily_report` 的 summary 是 jobs/missing/failed，没有 stages；
    旧实现只保留 `{"stages": null}`，任务中心那一列永远显示「—」，于是连续
    几个月的周末 partial 没人看出来。
    """

    def _insert(self, job_id, summary, status="succeeded"):
        rid = self.st.start_run(job_id, f"occ-{job_id}", "system")
        self.st.finish_run(rid, status, summary=summary)
        return rid

    def test_daily_report_brief_shows_missing(self):
        from backend.api.scheduler_routes import _summary_brief
        brief = _summary_brief({
            "date": "2026-10-17", "jobs": {"a": "succeeded", "b": "succeeded"},
            "missing": ["pre_market_sim", "signal_review"], "failed": [],
            "due_stages": ["pre_market_sim"],
        })
        self.assertIn("2 个任务", brief)
        self.assertIn("缺 2 项", brief)
        self.assertIn("pre_market_sim", brief)

    def test_daily_report_brief_shows_failed(self):
        from backend.api.scheduler_routes import _summary_brief
        brief = _summary_brief({
            "jobs": {"a": "failed"}, "failed": ["pre_market_sim"], "missing": [],
        })
        self.assertIn("失败 1 项", brief)
        self.assertIn("pre_market_sim", brief)

    def test_stage_brief_still_works(self):
        from backend.api.scheduler_routes import _summary_brief
        brief = _summary_brief({"stages": {
            "a": {"status": "failed"}, "b": {"status": "succeeded"}}})
        self.assertIn("2 个阶段", brief)
        self.assertIn("a", brief)

    def test_list_keeps_brief_for_daily_report(self):
        self._insert("daily_report", {
            "date": "2026-10-17", "jobs": {"x": "succeeded"},
            "missing": ["pre_market_sim"], "failed": [],
        }, status="partial")
        r = self.client.get("/api/scheduler/runs", params={"job_id": "daily_report"})
        self.assertEqual(r.status_code, 200)
        run = r.json()["runs"][0]
        self.assertIsNone(run["summary"]["stages"])
        self.assertIn("缺 1 项", run["summary"]["brief"])

    def test_list_does_not_dump_nested_detail(self):
        self._insert("post_market_data", {"stages": {"news": {
            "status": "succeeded", "detail": {"sources": {"x": "y" * 500}}}}})
        run = self.client.get("/api/scheduler/runs",
                              params={"job_id": "post_market_data"}).json()["runs"][0]
        self.assertNotIn("sources", json.dumps(run["summary"]))


if __name__ == "__main__":
    unittest.main()
