"""故障注入回归（规格书 §11.3）。

规格书要求「至少验证」11 类故障。此前这些场景大多只靠人工推演或散落在
其他测试里，没有集中、可重复的证据。本文件把它们固化为自动化测试。

原则：只在**隔离环境**注入故障（全部用 mock），绝不触碰真实依赖。
"""
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import requests


class MongoFaultTest(unittest.TestCase):
    """1) MongoDB DNS 失败；2) 认证失败。"""

    def setUp(self):
        from backend import db as qdb
        self.qdb = qdb
        self._saved = {k: os.environ.get(k) for k in
                       ("MONGODB_HOST", "MONGODB_HOST_STRICT", "MONGODB_PORT")}
        qdb.reset_client()

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.qdb.reset_client()

    def test_dns_failure_returns_none_and_records_error(self):
        os.environ["MONGODB_HOST"] = "no-such-host-xyz"
        os.environ.pop("MONGODB_HOST_STRICT", None)
        with mock.patch.object(self.qdb, "_host_resolvable", return_value=False):
            client = self.qdb.get_mongo_client()
        self.assertIsNone(client)
        st = self.qdb.mongo_status()
        self.assertFalse(st["available"])
        self.assertIn("no-such-host-xyz", st["last_error"] or "")

    def test_auth_failure_returns_none_not_exception(self):
        """认证失败不能抛异常打断调用方 —— 要降级并记录。"""
        os.environ["MONGODB_HOST"] = "quant-mongo"
        os.environ["MONGODB_HOST_STRICT"] = "true"
        with mock.patch.object(self.qdb, "_host_resolvable", return_value=True), \
             mock.patch("pymongo.MongoClient") as mc:
            mc.return_value.admin.command.side_effect = Exception(
                "Authentication failed.")
            client = self.qdb.get_mongo_client()
        self.assertIsNone(client)
        self.assertFalse(self.qdb.mongo_status()["available"])


class MySQLFaultTest(unittest.TestCase):
    """3) MySQL 认证失败。"""

    def test_auth_failure_is_available_false(self):
        from backend import mysql_db
        with mock.patch("pymysql.connect",
                        side_effect=Exception("Access denied for user 'root'")):
            self.assertFalse(mysql_db.is_available())

    def test_connection_error_is_available_false(self):
        from backend import mysql_db
        with mock.patch("pymysql.connect", side_effect=OSError("connection refused")):
            self.assertFalse(mysql_db.is_available())

    def test_check_mysql_reports_not_available(self):
        from backend import health
        with mock.patch("backend.mysql_db.is_available", return_value=False):
            ok, detail = health.check_mysql()
        self.assertFalse(ok)
        self.assertIn("不可用", detail)


class AkShareFaultTest(unittest.TestCase):
    """4) AkShare 429 / 超时 / 异常。"""

    def test_429_reported(self):
        from backend import health
        with mock.patch("requests.get") as g:
            g.return_value = mock.Mock(status_code=429)
            ok, detail = health.check_akshare()
        self.assertFalse(ok)
        self.assertIn("429", detail)

    def test_500_reported(self):
        from backend import health
        with mock.patch("requests.get") as g:
            g.return_value = mock.Mock(status_code=500)
            ok, detail = health.check_akshare()
        self.assertFalse(ok)
        self.assertIn("500", detail)

    def test_timeout_handled(self):
        from backend import health
        with mock.patch("requests.get", side_effect=requests.Timeout("read timeout")):
            ok, detail = health.check_akshare()
        self.assertFalse(ok)
        self.assertIn("Timeout", detail)

    def test_connection_error_handled(self):
        from backend import health
        with mock.patch("requests.get",
                        side_effect=requests.ConnectionError("refused")):
            ok, _ = health.check_akshare()
        self.assertFalse(ok)

    def test_healthy_returns_ok(self):
        from backend import health
        with mock.patch("requests.get") as g:
            g.return_value = mock.Mock(status_code=200)
            ok, _ = health.check_akshare()
        self.assertTrue(ok)


class LLMNonJsonTest(unittest.TestCase):
    """5) LLM HTTP 200 但正文不是合法 JSON。

    解析器必须**降级为空结果**而不是抛异常中断整批分析。
    """

    def test_plain_text_returns_empty_dict(self):
        from backend.engine.analyst import _parse_json_obj
        self.assertEqual(_parse_json_obj("I'm sorry, I cannot help."), {})

    def test_html_error_page_returns_empty(self):
        from backend.engine.analyst import _parse_json_obj
        self.assertEqual(_parse_json_obj("<html><body>502 Bad Gateway</body></html>"), {})

    def test_truncated_json_returns_empty(self):
        from backend.engine.analyst import _parse_json_obj
        self.assertEqual(_parse_json_obj('{"action": "买入", "confi'), {})

    def test_empty_and_none_safe(self):
        from backend.engine.analyst import _parse_json_obj
        self.assertEqual(_parse_json_obj(""), {})
        self.assertEqual(_parse_json_obj(None), {})

    def test_valid_json_still_parsed(self):
        from backend.engine.analyst import _parse_json_obj
        got = _parse_json_obj('{"action": "买入", "confidence": 0.8}')
        self.assertEqual(got["action"], "买入")

    def test_code_fenced_json_parsed(self):
        from backend.engine.analyst import _parse_json_obj
        got = _parse_json_obj('```json\n{"action": "持有"}\n```')
        self.assertEqual(got["action"], "持有")

    def test_json_embedded_in_prose_parsed(self):
        from backend.engine.analyst import _parse_json_obj
        got = _parse_json_obj('好的，结论如下：{"action": "卖出"} 以上。')
        self.assertEqual(got["action"], "卖出")


class SqliteLockTest(unittest.TestCase):
    """6) SQLite 锁竞争：busy_timeout 生效，不立即失败。"""

    def setUp(self):
        self._tmp = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
        self._tmp.close()
        os.environ["SCHEDULER_DB_PATH"] = self._tmp.name
        import importlib
        from backend import scheduler_store
        importlib.reload(scheduler_store)
        self.st = scheduler_store
        self.st.init_db()

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self._tmp.name + suffix)
            except OSError:
                pass
        os.environ.pop("SCHEDULER_DB_PATH", None)

    def test_busy_timeout_configured(self):
        with self.st.get_conn() as conn:
            self.assertGreaterEqual(
                int(conn.execute("PRAGMA busy_timeout").fetchone()[0]), 1000)

    def test_write_waits_for_lock_instead_of_failing(self):
        """持锁方未提交时，本连接的写应等待而不是立刻抛 locked。"""
        started = threading.Event()

        def hold():
            conn = sqlite3.connect(self._tmp.name, timeout=0.1)
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO scheduled_job_runs (run_id, job_id, occurrence_key,"
                " mode, status, created_at, started_at)"
                " VALUES ('holder','j','ohold','system','running','t','t')")
            started.set()
            time.sleep(1.0)
            conn.commit()
            conn.close()

        t = threading.Thread(target=hold)
        t.start()
        started.wait()
        time.sleep(0.15)

        t0 = time.time()
        run_id = self.st.start_run("contender", "o1", "system")
        elapsed = time.time() - t0
        t.join()

        self.assertTrue(run_id)
        self.assertGreater(elapsed, 0.3, "应等待锁释放，而不是立即写入")

    def test_concurrent_same_occurrence_one_winner(self):
        results = []
        barrier = threading.Barrier(6)

        def worker(i):
            barrier.wait()
            try:
                self.st.start_run("race", "same", "system")
                results.append("ok")
            except self.st.DuplicateOccurrence:
                results.append("dup")
            except Exception as e:
                results.append(f"err:{type(e).__name__}")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count("ok"), 1, f"应只成功一次: {results}")
        self.assertEqual(results.count("dup"), 5, f"其余应为重复: {results}")


class TaskTimeoutThreadTest(unittest.TestCase):
    """7) 任务超时后底层线程仍在运行 —— 必须标记失败且不阻塞调用方。"""

    def setUp(self):
        from backend import jobs
        self.jobs = jobs
        jobs.clear_registry()

    def tearDown(self):
        self.jobs.clear_registry()
        from backend import job_defs
        job_defs.register_all()

    def test_timeout_marks_failed_despite_live_thread(self):
        def slow(ctx):
            time.sleep(3)
        self.jobs.register(self.jobs.Job(job_id="slowthread", func=slow,
                                         timeout_seconds=1))
        t0 = time.time()
        result = self.jobs.run_job("slowthread")
        elapsed = time.time() - t0
        self.assertEqual(result["status"], "failed")
        self.assertLess(elapsed, 2.5, "不应等满任务自身的 3 秒")
        self.assertTrue(any(t.name == "job-slowthread"
                            for t in threading.enumerate()),
                        "底层线程仍在运行（正是本场景要覆盖的）")


class LeaseTakeoverTest(unittest.TestCase):
    """8) 领导实例退出，备用实例在租约过期后接管。"""

    def setUp(self):
        self._tmp = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
        self._tmp.close()
        os.environ["SCHEDULER_DB_PATH"] = self._tmp.name
        import importlib
        from backend import scheduler_store
        importlib.reload(scheduler_store)
        self.st = scheduler_store
        self.st.init_db()

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self._tmp.name + suffix)
            except OSError:
                pass
        os.environ.pop("SCHEDULER_DB_PATH", None)

    def test_standby_takes_over_after_expiry(self):
        self.assertTrue(self.st.acquire_lease("primary", ttl_seconds=1))
        self.assertFalse(self.st.acquire_lease("standby", ttl_seconds=60))
        time.sleep(1.2)
        self.assertTrue(self.st.acquire_lease("standby", ttl_seconds=60),
                        "租约过期后备用实例应能接管")
        self.assertEqual(self.st.lease_holder()["owner_id"], "standby")

    def test_graceful_release_allows_immediate_takeover(self):
        """优雅退出时主动释放，备用实例无需等租约过期。"""
        self.st.acquire_lease("primary", ttl_seconds=300)
        self.assertTrue(self.st.release_lease("primary"))
        self.assertTrue(self.st.acquire_lease("standby", ttl_seconds=60))


class AdminBruteForceTest(unittest.TestCase):
    """9) 管理 Token 错误与暴力请求。"""

    def setUp(self):
        from backend import admin_auth
        self.auth = admin_auth
        self.raw = "a" * 32
        self.h = hashlib.sha256(self.raw.encode()).hexdigest()
        self._saved = {k: os.environ.get(k) for k in
                       ("SCHEDULER_ADMIN_API", "SCHEDULER_ADMIN_TOKEN_SHA256")}
        admin_auth.reset_rate_limiter()

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.auth.reset_rate_limiter()

    def test_wrong_token_rejected(self):
        self.assertFalse(self.auth.verify_token("b" * 32, self.h))
        self.assertTrue(self.auth.verify_token(self.raw, self.h))

    def test_brute_force_locks_source(self):
        limiter = self.auth.get_rate_limiter()
        for _ in range(self.auth.RATE_LIMIT_MAX_FAILURES + 1):
            limiter.record_failure("10.0.0.x")
        self.assertTrue(limiter.is_locked("10.0.0.x"))
        self.assertGreater(limiter.retry_after("10.0.0.x"), 0)

    def test_success_clears_lock(self):
        limiter = self.auth.get_rate_limiter()
        for _ in range(self.auth.RATE_LIMIT_MAX_FAILURES + 1):
            limiter.record_failure("10.0.0.y")
        self.assertTrue(limiter.is_locked("10.0.0.y"))
        limiter.record_success("10.0.0.y")
        self.assertFalse(limiter.is_locked("10.0.0.y"))

    def test_lockout_expires(self):
        limiter = self.auth._RateLimiter(max_failures=2, window=10, lockout=1)
        limiter.record_failure("k")
        limiter.record_failure("k")
        self.assertTrue(limiter.is_locked("k"))
        time.sleep(1.1)
        self.assertFalse(limiter.is_locked("k"), "锁定期满后应自动解锁")

    def test_different_ips_independent(self):
        limiter = self.auth.get_rate_limiter()
        for _ in range(self.auth.RATE_LIMIT_MAX_FAILURES + 1):
            limiter.record_failure("10.0.0.z")
        self.assertTrue(limiter.is_locked("10.0.0.z"))
        self.assertFalse(limiter.is_locked("10.0.0.other"),
                         "一个来源被锁不应影响其他来源")


class DiskErrorTest(unittest.TestCase):
    """10) 报告写到一半磁盘错误 —— 不留半个文件。"""

    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="disk-")
        import importlib
        from backend.research import store
        importlib.reload(store)
        self.store = store

    def tearDown(self):
        import shutil
        shutil.rmtree(self._dir, ignore_errors=True)

    def test_replace_failure_leaves_no_partial_file(self):
        path = Path(self._dir) / "r.json"
        with mock.patch("os.replace", side_effect=OSError("No space left on device")):
            with self.assertRaises(OSError):
                self.store.atomic_write_text(path, '{"a":1}')
        self.assertFalse(path.exists(), "失败时不得留下半个报告")

    def test_write_failure_leaves_no_partial_file(self):
        path = Path(self._dir) / "r2.json"
        with mock.patch("builtins.open", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.store.atomic_write_text(path, "{}")
        self.assertFalse(path.exists())

    def test_no_temp_leftover_after_failure(self):
        path = Path(self._dir) / "r3.json"
        with mock.patch("os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.store.atomic_write_text(path, "{}")
        leftovers = list(Path(self._dir).glob("*.tmp*"))
        self.assertEqual(leftovers, [], f"临时文件未清理: {leftovers}")

    def test_success_writes_readable_json(self):
        path = Path(self._dir) / "ok.json"
        sha = self.store.atomic_write_text(path, '{"a":1}')
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"a": 1})
        self.assertEqual(len(sha), 64)


class ResourceThresholdTest(unittest.TestCase):
    """11) 磁盘空间与内存低于阈值。"""

    def setUp(self):
        from backend.research import resources
        self.res = resources
        self._saved = {k: os.environ.get(k) for k in
                       ("RESEARCH_MIN_FREE_MEMORY_GB", "RESEARCH_MIN_FREE_DISK_GB",
                        "RESEARCH_MAX_DISK_USED_PCT")}

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_low_memory_blocks(self):
        os.environ["RESEARCH_MIN_FREE_MEMORY_GB"] = "99999"
        st = self.res.memory_status()
        self.assertFalse(st["ok"])
        self.assertEqual(st["min_gb"], 99999.0)

    def test_low_disk_blocks(self):
        os.environ["RESEARCH_MIN_FREE_DISK_GB"] = "99999999"
        st = self.res.disk_status("/")
        if st.get("free_gb") is not None:
            self.assertFalse(st["ok"])

    def test_high_disk_usage_blocks(self):
        os.environ["RESEARCH_MAX_DISK_USED_PCT"] = "0.001"
        st = self.res.disk_status("/")
        if st.get("used_pct") is not None:
            self.assertFalse(st["ok"])

    def test_preconditions_skip_with_reason(self):
        """阈值不满足时必须 skipped 并记录原因（§10.3）。"""
        os.environ["RESEARCH_MIN_FREE_MEMORY_GB"] = "99999"
        st = self.res.check_preconditions(is_trading_day_fn=lambda d: False)
        self.assertFalse(st.ok)
        self.assertTrue(st.reasons)
        self.assertTrue(any("内存" in r for r in st.reasons))

    def test_healthy_thresholds_pass(self):
        os.environ["RESEARCH_MIN_FREE_MEMORY_GB"] = "0.001"
        os.environ["RESEARCH_MIN_FREE_DISK_GB"] = "0.001"
        os.environ["RESEARCH_MAX_DISK_USED_PCT"] = "99.99"
        st = self.res.check_preconditions(is_trading_day_fn=lambda d: False)
        self.assertTrue(st.ok, f"不应阻塞: {st.reasons}")


if __name__ == "__main__":
    unittest.main()
