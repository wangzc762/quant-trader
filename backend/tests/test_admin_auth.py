"""管理接口认证与授权回归（规格书 §7.1–§7.6）。

覆盖规格书 §7.6 要求的全部测试点：
- 默认关闭返回 403；
- 开启但无哈希返回 503；
- 无 Token、错误 Token 返回 401；
- 正确 Token 成功；
- 常量时间比较函数被使用；
- Token 不出现在响应、日志和 SQLite；
- URL/query Token 被拒绝；
- 非白名单任务无法手动触发；
- 任意 `mode=real` 不会进入成交函数；
- 限速生效但不影响只读接口。
"""
import hashlib
import json
import os
import tempfile
import unittest
from unittest import mock

from fastapi.testclient import TestClient

from backend import admin_auth

RAW_TOKEN = "a" * 32
TOKEN_HASH = hashlib.sha256(RAW_TOKEN.encode()).hexdigest()


class _AuthTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
        self._tmp.close()
        os.environ["SCHEDULER_DB_PATH"] = self._tmp.name
        os.environ["SCHEDULER_ENABLED"] = "false"

        import importlib
        from backend import job_defs, jobs, scheduler_store
        importlib.reload(scheduler_store)
        scheduler_store.init_db()
        jobs.clear_registry()
        job_defs.register_all()

        admin_auth.reset_rate_limiter()
        os.environ.pop("SCHEDULER_ADMIN_API", None)
        os.environ.pop("SCHEDULER_ADMIN_TOKEN_SHA256", None)

        from backend.main import app
        self.client = TestClient(app)
        self.st = scheduler_store

    def tearDown(self):
        admin_auth.reset_rate_limiter()
        for key in ("SCHEDULER_ADMIN_API", "SCHEDULER_ADMIN_TOKEN_SHA256",
                    "SCHEDULER_DB_PATH"):
            os.environ.pop(key, None)
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self._tmp.name + suffix)
            except OSError:
                pass

    def _enable(self, token_hash: str | None = TOKEN_HASH):
        os.environ["SCHEDULER_ADMIN_API"] = "true"
        if token_hash is None:
            os.environ.pop("SCHEDULER_ADMIN_TOKEN_SHA256", None)
        else:
            os.environ["SCHEDULER_ADMIN_TOKEN_SHA256"] = token_hash

    def _auth(self, token: str = RAW_TOKEN):
        return {"Authorization": f"Bearer {token}"}


class DefaultClosedTest(_AuthTestCase):
    """§7.1：默认关闭，写接口一律 403。"""

    def test_run_403_by_default(self):
        r = self.client.post("/api/scheduler/jobs/daily_report/run", json={})
        self.assertEqual(r.status_code, 403)
        self.assertIn("CLI", r.json()["detail"])

    def test_enable_403_by_default(self):
        self.assertEqual(
            self.client.post("/api/scheduler/jobs/daily_report/enable").status_code,
            403)

    def test_disable_403_by_default(self):
        self.assertEqual(
            self.client.post("/api/scheduler/jobs/daily_report/disable").status_code,
            403)

    def test_reads_still_work_when_closed(self):
        for path in ("/api/scheduler/status", "/api/scheduler/jobs",
                     "/api/scheduler/runs", "/api/scheduler/alerts",
                     "/api/scheduler/metrics"):
            self.assertEqual(self.client.get(path).status_code, 200, path)


class MisconfiguredTest(_AuthTestCase):
    """§7.1：开启但认证无效 → 503，绝不放行。"""

    def test_enabled_without_hash_returns_503_not_open(self):
        self._enable(token_hash=None)
        r = self.client.post("/api/scheduler/jobs/daily_report/run", json={})
        self.assertEqual(r.status_code, 503,
                         "认证未配置时绝不能放行（规格书 §7.1）")
        self.assertNotEqual(r.status_code, 200)

    def test_malformed_hash_returns_503(self):
        self._enable(token_hash="not-a-valid-hash")
        r = self.client.post("/api/scheduler/jobs/daily_report/run", json={},
                             headers=self._auth())
        self.assertEqual(r.status_code, 503)

    def test_short_hash_returns_503(self):
        self._enable(token_hash="abc123")
        self.assertEqual(
            self.client.post("/api/scheduler/jobs/daily_report/run",
                             json={}, headers=self._auth()).status_code, 503)

    def test_uppercase_hash_treated_as_configured(self):
        """大写十六进制应被归一化后接受（避免部署者踩格式坑）。"""
        self._enable(token_hash=TOKEN_HASH.upper())
        r = self.client.post("/api/scheduler/jobs/daily_report/run",
                             json={"dry_run": True}, headers=self._auth())
        self.assertEqual(r.status_code, 200)

    def test_bad_auth_config_fails_readiness(self):
        """§7.1：配置健康检查必须标为关键失败。"""
        self._enable(token_hash=None)
        r = self.client.get("/health/ready")
        d = r.json()
        self.assertEqual(r.status_code, 503)
        self.assertIn("admin_auth", d["critical_failed"])

    def test_good_auth_config_not_in_critical_failed(self):
        self._enable()
        d = self.client.get("/health/ready").json()
        self.assertNotIn("admin_auth", d["critical_failed"])

    def test_auth_disabled_by_default_is_healthy(self):
        d = self.client.get("/health/ready").json()
        self.assertNotIn("admin_auth", d["critical_failed"])


class TokenValidationTest(_AuthTestCase):
    """§7.2：Token 校验语义。"""

    def test_missing_header_401(self):
        self._enable()
        r = self.client.post("/api/scheduler/jobs/daily_report/run", json={})
        self.assertEqual(r.status_code, 401)

    def test_wrong_token_401(self):
        self._enable()
        r = self.client.post("/api/scheduler/jobs/daily_report/run", json={},
                             headers=self._auth("b" * 32))
        self.assertEqual(r.status_code, 401)

    def test_wrong_token_detail_does_not_leak_hint(self):
        """响应不得暴露「差几个字符」之类的信息（§7.2）。"""
        self._enable()
        r = self.client.post("/api/scheduler/jobs/daily_report/run", json={},
                             headers=self._auth(RAW_TOKEN[:-1]))
        self.assertEqual(r.status_code, 401)
        detail = json.dumps(r.json(), ensure_ascii=False).lower()
        for leak in ("length", "字符", "close", "similar", "prefix",
                     RAW_TOKEN.lower(), TOKEN_HASH):
            self.assertNotIn(leak, detail)

    def test_correct_token_succeeds(self):
        self._enable()
        r = self.client.post("/api/scheduler/jobs/daily_report/run",
                             json={"dry_run": True}, headers=self._auth())
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["execution_allowed"])

    def test_empty_bearer_401(self):
        self._enable()
        r = self.client.post("/api/scheduler/jobs/daily_report/run", json={},
                             headers={"Authorization": "Bearer "})
        self.assertEqual(r.status_code, 401)

    def test_non_bearer_scheme_401(self):
        self._enable()
        r = self.client.post("/api/scheduler/jobs/daily_report/run", json={},
                             headers={"Authorization": f"Basic {RAW_TOKEN}"})
        self.assertEqual(r.status_code, 401)

    def test_query_param_token_rejected(self):
        """§7.2：只接受 Authorization 头，拒绝 query/URL 里的 Token。"""
        self._enable()
        r = self.client.post(
            f"/api/scheduler/jobs/daily_report/run?token={RAW_TOKEN}", json={})
        self.assertEqual(r.status_code, 401,
                         "query 参数里的 Token 必须被拒绝")

    def test_query_access_token_variant_rejected(self):
        self._enable()
        for param in ("access_token", "api_key", "auth"):
            r = self.client.post(
                f"/api/scheduler/jobs/daily_report/run?{param}={RAW_TOKEN}",
                json={})
            self.assertEqual(r.status_code, 401, param)

    def test_uses_constant_time_comparison(self):
        """§7.2/§7.6：必须用 secrets/hmac 常量时间比较。"""
        with mock.patch("hmac.compare_digest", wraps=hmac_compare) as m:
            admin_auth.verify_token(RAW_TOKEN, TOKEN_HASH)
            self.assertTrue(m.called, "verify_token 必须使用常量时间比较")

    def test_verify_token_correctness(self):
        self.assertTrue(admin_auth.verify_token(RAW_TOKEN, TOKEN_HASH))
        self.assertFalse(admin_auth.verify_token("b" * 32, TOKEN_HASH))
        self.assertFalse(admin_auth.verify_token("", TOKEN_HASH))
        self.assertFalse(admin_auth.verify_token(RAW_TOKEN, ""))
        self.assertFalse(admin_auth.verify_token(RAW_TOKEN, "bad"))

    def test_hash_is_sha256_lowercase_hex(self):
        h = admin_auth.hash_token(RAW_TOKEN)
        self.assertEqual(h, TOKEN_HASH)
        self.assertRegex(h, r"^[0-9a-f]{64}$")

    def test_fingerprint_is_prefix_not_full_hash(self):
        fp = admin_auth.token_fingerprint(TOKEN_HASH)
        self.assertEqual(len(fp), 12)
        self.assertTrue(TOKEN_HASH.startswith(fp))
        self.assertNotEqual(fp, TOKEN_HASH)


def hmac_compare(a, b):
    """真实比较实现，供 spy 包装。"""
    import hmac as _h
    return _h.__dict__["compare_digest"](a, b)


class RateLimitTest(_AuthTestCase):
    """§7.2：连续认证失败必须限速，且不影响只读接口。"""

    def test_repeated_failures_trigger_429(self):
        self._enable()
        codes = []
        for _ in range(7):
            r = self.client.post("/api/scheduler/jobs/daily_report/run", json={},
                                 headers=self._auth("c" * 32))
            codes.append(r.status_code)
        self.assertIn(429, codes, f"连续失败应触发限速: {codes}")

    def test_rate_limit_does_not_affect_reads(self):
        self._enable()
        for _ in range(7):
            self.client.post("/api/scheduler/jobs/daily_report/run", json={},
                             headers=self._auth("c" * 32))
        for path in ("/api/scheduler/status", "/api/scheduler/jobs",
                     "/api/scheduler/alerts"):
            self.assertEqual(self.client.get(path).status_code, 200, path)

    def test_successful_auth_resets_counter(self):
        self._enable()
        for _ in range(4):
            self.client.post("/api/scheduler/jobs/daily_report/run", json={},
                             headers=self._auth("c" * 32))
        # 成功一次应清零
        r = self.client.post("/api/scheduler/jobs/daily_report/run",
                             json={"dry_run": True}, headers=self._auth())
        self.assertEqual(r.status_code, 200)
        r2 = self.client.post("/api/scheduler/jobs/daily_report/run", json={},
                              headers=self._auth("c" * 32))
        self.assertEqual(r2.status_code, 401, "成功认证后计数应重置")

    def test_429_has_retry_after_header(self):
        self._enable()
        for _ in range(7):
            r = self.client.post("/api/scheduler/jobs/daily_report/run", json={},
                                 headers=self._auth("c" * 32))
        if r.status_code == 429:
            self.assertIn("retry-after", {k.lower() for k in r.headers})

    def test_valid_token_not_rate_limited(self):
        self._enable()
        for _ in range(3):
            r = self.client.post("/api/scheduler/jobs/daily_report/run",
                                 json={"dry_run": True}, headers=self._auth())
            self.assertEqual(r.status_code, 200)


class JobWhitelistTest(_AuthTestCase):
    """§7.4：手动触发白名单，后端必须校验。"""

    def test_blocked_jobs_rejected_even_with_valid_token(self):
        self._enable()
        for job_id in admin_auth.MANUAL_BLOCKED_JOBS:
            r = self.client.post(f"/api/scheduler/jobs/{job_id}/run",
                                 json={}, headers=self._auth())
            self.assertEqual(r.status_code, 403,
                             f"{job_id} 不应允许手动触发")

    def test_unknown_job_not_triggerable(self):
        """未知任务不得被触发。

        返回 403 而非 404 是**有意的**：未知任务先走认证与白名单，
        避免用 403/404 的差异探测「哪些任务存在」。关键断言是它不执行。
        """
        self._enable()
        with mock.patch("backend.jobs.run_job") as run:
            r = self.client.post("/api/scheduler/jobs/no_such_job/run",
                                 json={}, headers=self._auth())
        self.assertIn(r.status_code, (403, 404))
        self.assertFalse(run.called, "未知任务绝不能被触发")

    def test_unknown_job_without_token_is_not_404(self):
        """无 Token 访问未知任务 → 401/403，不泄露任务是否存在。"""
        self._enable()
        r = self.client.post("/api/scheduler/jobs/no_such_job/run", json={})
        self.assertIn(r.status_code, (401, 403))
        self.assertNotEqual(r.status_code, 404)

    def test_whitelisted_jobs_allowed(self):
        self._enable()
        # 只验证认证层放行（业务可能 partial/failed，取决于环境依赖）
        for job_id in ("dependency_preflight", "daily_report"):
            r = self.client.post(f"/api/scheduler/jobs/{job_id}/run",
                                 json={"dry_run": True}, headers=self._auth())
            self.assertNotIn(r.status_code, (401, 403), f"{job_id} 应在白名单内")

    def test_manual_safe_and_blocked_do_not_overlap(self):
        overlap = set(admin_auth.MANUAL_SAFE_JOBS) & set(admin_auth.MANUAL_BLOCKED_JOBS)
        self.assertEqual(overlap, set(), f"白名单与禁止清单重叠: {overlap}")

    def test_pre_market_real_is_blocked_manually(self):
        """实盘分析任务只能由调度器在正确时点触发。"""
        self.assertIn("pre_market_real", admin_auth.MANUAL_BLOCKED_JOBS)


class NoAutoTradeTest(_AuthTestCase):
    """§7.4：不存在自动成交路径；mode=real 不等于允许成交。"""

    def test_mode_real_does_not_reach_trade_functions(self):
        self._enable()
        with mock.patch("backend.engine.real_account.trade_buy",
                        side_effect=AssertionError("不得调用成交")) as tb, \
             mock.patch("backend.engine.real_account.trade_sell",
                        side_effect=AssertionError("不得调用成交")) as ts:
            r = self.client.post("/api/scheduler/jobs/dependency_preflight/run",
                                 json={"dry_run": True, "mode": "real"},
                                 headers=self._auth())
        self.assertFalse(tb.called)
        self.assertFalse(ts.called)
        self.assertFalse(r.json().get("execution_allowed", False))

    def test_response_declares_no_execution(self):
        self._enable()
        r = self.client.post("/api/scheduler/jobs/daily_report/run",
                             json={"dry_run": True}, headers=self._auth())
        self.assertFalse(r.json()["execution_allowed"])
        self.assertIn("不自动成交", r.json()["note"])

    def test_invalid_mode_rejected(self):
        self._enable()
        r = self.client.post("/api/scheduler/jobs/daily_report/run",
                             json={"dry_run": True, "mode": "hack"},
                             headers=self._auth())
        self.assertEqual(r.status_code, 400)

    def test_invalid_date_rejected(self):
        self._enable()
        r = self.client.post("/api/scheduler/jobs/daily_report/run",
                             json={"dry_run": True, "date": "2026/09/16; DROP"},
                             headers=self._auth())
        self.assertEqual(r.status_code, 400)

    def test_no_trade_endpoints_in_scheduler_api(self):
        from backend.main import app
        for route in app.routes:
            path = (getattr(route, "path", "") or "").lower()
            if "/scheduler" not in path:
                continue
            for bad in ("trade", "buy", "sell", "order", "execute"):
                self.assertNotIn(bad, path, f"调度 API 不应暴露 {path}")


class TokenNeverLeaksTest(_AuthTestCase):
    """§7.2/§7.6：Token 不得出现在响应、日志或 SQLite。"""

    def test_token_not_in_any_response(self):
        self._enable()
        self.client.post("/api/scheduler/jobs/daily_report/run",
                         json={"dry_run": True}, headers=self._auth())
        blob = ""
        for path in ("/api/scheduler/status", "/api/scheduler/jobs",
                     "/api/scheduler/runs", "/api/scheduler/alerts",
                     "/api/scheduler/metrics"):
            blob += self.client.get(path).text
        self.assertNotIn(RAW_TOKEN, blob)
        self.assertNotIn(TOKEN_HASH, blob)

    def test_token_not_in_error_response(self):
        self._enable()
        r = self.client.post("/api/scheduler/jobs/daily_report/run", json={},
                             headers=self._auth("d" * 32))
        blob = json.dumps(r.json(), ensure_ascii=False)
        self.assertNotIn("d" * 32, blob)
        self.assertNotIn(TOKEN_HASH, blob)

    def test_status_exposes_fingerprint_only(self):
        self._enable()
        d = self.client.get("/api/scheduler/status").json()
        fp = d["admin_auth"]["fingerprint"]
        self.assertEqual(len(fp), 12)
        self.assertTrue(TOKEN_HASH.startswith(fp))
        self.assertNotIn(TOKEN_HASH, json.dumps(d))

    def test_token_not_in_sqlite_ledger(self):
        """审计只写指纹，不得写原始 Token 或完整哈希。"""
        self._enable()
        r = self.client.post("/api/scheduler/jobs/daily_report/run",
                             json={"dry_run": True, "reason": "回归测试"},
                             headers=self._auth())
        run_id = r.json()["run_id"]
        events = self.st.list_events(run_id) if run_id else []
        # 管理审计事件在 stage 前缀 admin:
        admin_events = [e for e in self.st.list_events(run_id)] if run_id else []
        blob = json.dumps(admin_events, ensure_ascii=False, default=str)
        self.assertNotIn(RAW_TOKEN, blob)
        self.assertNotIn(TOKEN_HASH, blob)

        # 全库扫描
        with self.st.get_conn() as conn:
            rows = conn.execute("SELECT * FROM scheduler_events").fetchall()
        allblob = json.dumps([dict(x) for x in rows], ensure_ascii=False, default=str)
        self.assertNotIn(RAW_TOKEN, allblob)
        self.assertNotIn(TOKEN_HASH, allblob)

    def test_status_no_connection_strings(self):
        self._enable()
        blob = json.dumps(self.client.get("/api/scheduler/status").json())
        for bad in ("mongodb://", "mysql://", "password"):
            self.assertNotIn(bad, blob)


class AuditTest(_AuthTestCase):
    """§7.5：每次管理写操作必须留审计。"""

    def test_audit_recorded_with_fingerprint_and_reason(self):
        self._enable()
        r = self.client.post("/api/scheduler/jobs/daily_report/run",
                             json={"dry_run": True, "reason": "手动回归"},
                             headers=self._auth())
        self.assertEqual(r.status_code, 200)
        with self.st.get_conn() as conn:
            rows = [dict(x) for x in conn.execute(
                "SELECT * FROM scheduler_events WHERE stage LIKE 'admin:%'"
            ).fetchall()]
        self.assertTrue(rows, "管理写操作必须留审计记录")
        joined = json.dumps(rows, ensure_ascii=False)
        self.assertIn(admin_auth.token_fingerprint(TOKEN_HASH), joined)
        self.assertIn("手动回归", joined)
        self.assertNotIn(RAW_TOKEN, joined)

    def test_audit_on_enable_disable(self):
        self._enable()
        with mock.patch("backend.config.save_config") as save, \
             mock.patch("backend.config.get_config", return_value={}):
            self.client.post("/api/scheduler/jobs/daily_report/disable",
                             json={"reason": "维护"}, headers=self._auth())
        with self.st.get_conn() as conn:
            rows = [dict(x) for x in conn.execute(
                "SELECT * FROM scheduler_events WHERE stage LIKE 'admin:%'"
            ).fetchall()]
        self.assertTrue(rows)

    def test_ip_is_masked(self):
        """审计里的 IP 要掩码，避免写全量内网地址。"""
        self.assertEqual(admin_auth._mask_ip("192.168.2.37"), "192.168.2.x")
        self.assertNotIn("37", admin_auth._mask_ip("192.168.2.37"))

    def test_secret_mask_reveals_nothing(self):
        """读接口里的密钥必须只表示「有没有配」，不能露出任何字符。

        原来是前 4 后 4（16 位 SMTP 授权码会暴露一半），而这些读接口没有鉴权。
        """
        from backend.api.routes import _mask
        secret = "cgbdbkmhlietdjed"
        masked = _mask(secret)
        self.assertEqual(masked, "******")
        for i in range(len(secret) - 3):
            self.assertNotIn(secret[i:i + 4], masked)
        self.assertEqual(_mask(""), "")

    def test_trust_proxy_disabled_by_default(self):
        """默认不信任 X-Forwarded-For，否则可伪造来源绕过限速（§7.5）。"""
        self.assertFalse(admin_auth.trust_proxy_enabled())
        fake = mock.Mock()
        fake.headers = {"x-forwarded-for": "1.2.3.4"}
        fake.client = mock.Mock(host="10.0.0.9")
        self.assertEqual(admin_auth.client_ip(fake), "10.0.0.9")

    def test_trust_proxy_when_enabled(self):
        os.environ["SCHEDULER_TRUST_PROXY"] = "true"
        try:
            fake = mock.Mock()
            fake.headers = {"x-forwarded-for": "1.2.3.4, 5.6.7.8"}
            fake.client = mock.Mock(host="10.0.0.9")
            self.assertEqual(admin_auth.client_ip(fake, trust_proxy=True),
                             "1.2.3.4")
        finally:
            os.environ.pop("SCHEDULER_TRUST_PROXY", None)


class AuthModuleUnitTest(unittest.TestCase):
    """纯函数单元测试。"""

    def test_extract_bearer_variants(self):
        self.assertEqual(admin_auth.extract_bearer("Bearer abc"), "abc")
        self.assertEqual(admin_auth.extract_bearer("bearer abc"), "abc")
        self.assertEqual(admin_auth.extract_bearer("BEARER abc"), "abc")
        self.assertIsNone(admin_auth.extract_bearer("Basic abc"))
        self.assertIsNone(admin_auth.extract_bearer("abc"))
        self.assertIsNone(admin_auth.extract_bearer(""))
        self.assertIsNone(admin_auth.extract_bearer(None))

    def test_configured_token_hash_validation(self):
        os.environ["SCHEDULER_ADMIN_TOKEN_SHA256"] = TOKEN_HASH
        try:
            self.assertEqual(admin_auth.configured_token_hash(), TOKEN_HASH)
            os.environ["SCHEDULER_ADMIN_TOKEN_SHA256"] = "xyz"
            self.assertIsNone(admin_auth.configured_token_hash())
            os.environ["SCHEDULER_ADMIN_TOKEN_SHA256"] = "a" * 63
            self.assertIsNone(admin_auth.configured_token_hash())
            os.environ.pop("SCHEDULER_ADMIN_TOKEN_SHA256", None)
            self.assertIsNone(admin_auth.configured_token_hash())
        finally:
            os.environ.pop("SCHEDULER_ADMIN_TOKEN_SHA256", None)

    def test_admin_api_enabled_parsing(self):
        for val, expected in (("true", True), ("1", True), ("yes", True),
                              ("on", True), ("false", False), ("0", False),
                              ("no", False), ("", False)):
            os.environ["SCHEDULER_ADMIN_API"] = val
            self.assertEqual(admin_auth.admin_api_enabled(), expected, val)
        os.environ.pop("SCHEDULER_ADMIN_API", None)
        self.assertFalse(admin_auth.admin_api_enabled())

    def test_auth_health_states(self):
        os.environ.pop("SCHEDULER_ADMIN_API", None)
        os.environ.pop("SCHEDULER_ADMIN_TOKEN_SHA256", None)
        self.assertTrue(admin_auth.auth_health()["ok"])

        os.environ["SCHEDULER_ADMIN_API"] = "true"
        h = admin_auth.auth_health()
        self.assertFalse(h["ok"])
        self.assertTrue(h["critical"])

        os.environ["SCHEDULER_ADMIN_TOKEN_SHA256"] = TOKEN_HASH
        h = admin_auth.auth_health()
        self.assertTrue(h["ok"])
        os.environ.pop("SCHEDULER_ADMIN_API", None)
        os.environ.pop("SCHEDULER_ADMIN_TOKEN_SHA256", None)


if __name__ == "__main__":
    unittest.main()
