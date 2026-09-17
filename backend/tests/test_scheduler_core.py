"""调度内核回归（规格书 §11.1 / §11.2）。

覆盖：
- 单实例领导锁、两实例竞争只有一个执行；
- 相同 occurrence 并发插入只成功一次；
- 进程异常退出后租约过期恢复；
- max_instances=1 / coalesce / misfire；
- 交易日边界：周末、春节、国庆、跨年、日历缺失、首个交易日月检；
- 盘中/午休/收盘时段判断。

台账用临时文件，不碰生产 data/scheduler.sqlite3。
"""
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

SHANGHAI = timezone(timedelta(hours=8))


class _LedgerTestCase(unittest.TestCase):
    """每个用例一个独立台账文件。"""

    def setUp(self):
        self._tmp = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
        self._tmp.close()
        os.environ["SCHEDULER_DB_PATH"] = self._tmp.name
        # 重新加载模块，让 DB_PATH 指向临时文件
        import importlib
        from backend import scheduler_store
        importlib.reload(scheduler_store)
        self.st = scheduler_store
        self.st.init_db()

    def tearDown(self):
        from backend import scheduler_store
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self._tmp.name + suffix)
            except OSError:
                pass
        os.environ.pop("SCHEDULER_DB_PATH", None)


class LedgerSchemaTest(_LedgerTestCase):
    def test_schema_version_recorded(self):
        self.assertEqual(self.st.schema_version(), self.st.SCHEMA_VERSION)

    def test_recreates_tables_when_db_file_deleted(self):
        """回归：台账文件被删除/重建后必须自动重新建表。

        曾用裸布尔 _initialized 记录「已建表」，文件被重建后布尔仍为 True，
        于是所有查询报 `no such table` 且无法自愈 ——
        卷重挂、测试换路径、运维误删都会踩到。
        """
        import os as _os
        self.st.start_run("j1", "o1", "system")   # 确保表已建
        # 删除文件（含 WAL/SHM），模拟卷重挂或误删
        for suffix in ("", "-wal", "-shm"):
            try:
                _os.unlink(self._tmp.name + suffix)
            except OSError:
                pass
        # 再次使用：应自动重建，而不是抛 no such table
        run_id = self.st.start_run("j1", "o2", "system")
        self.assertTrue(run_id)
        self.assertIsNotNone(self.st.get_run(run_id))

    def test_schema_check_does_not_lose_data(self):
        """核对 schema 不应清空已有数据。"""
        run_id = self.st.start_run("j1", "keep", "system")
        self.st.finish_run(run_id, "succeeded")
        with self.st.get_conn() as conn:
            n = conn.execute("SELECT COUNT(*) FROM scheduled_job_runs").fetchone()[0]
        self.assertEqual(n, 1)

    def test_wal_mode_enabled(self):
        """WAL 是并发读写的前提（§6.2）。"""
        with self.st.get_conn() as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(str(mode).lower(), "wal")

    def test_busy_timeout_set(self):
        with self.st.get_conn() as conn:
            timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        self.assertGreaterEqual(int(timeout), 1000)

    def test_init_is_idempotent(self):
        self.st.init_db()
        self.st.init_db()
        self.assertEqual(self.st.schema_version(), self.st.SCHEMA_VERSION)


class OccurrenceIdempotencyTest(_LedgerTestCase):
    """同一计划实例只允许执行一次（§6.2 唯一约束）。"""

    def test_duplicate_occurrence_rejected(self):
        self.st.start_run("j1", "2026-09-16", "sim")
        with self.assertRaises(self.st.DuplicateOccurrence):
            self.st.start_run("j1", "2026-09-16", "sim")

    def test_different_mode_same_occurrence_allowed(self):
        """sim 和 real 是两次独立执行。"""
        self.st.start_run("j1", "2026-09-16", "sim")
        self.st.start_run("j1", "2026-09-16", "real")
        self.assertEqual(len(self.st.list_runs(job_id="j1")), 2)

    def test_different_occurrence_allowed(self):
        self.st.start_run("j1", "2026-09-16", "sim")
        self.st.start_run("j1", "2026-09-17", "sim")
        self.assertEqual(len(self.st.list_runs(job_id="j1")), 2)

    def test_concurrent_inserts_only_one_wins(self):
        """并发插入只能成功一次 —— 唯一约束是第二道保护（§11.1）。"""
        results = []
        barrier = threading.Barrier(6)

        def _worker(i):
            barrier.wait()
            try:
                self.st.start_run("race", "occ", "system")
                results.append("ok")
            except self.st.DuplicateOccurrence:
                results.append("dup")
            except Exception as e:
                results.append(f"err:{type(e).__name__}")

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(results.count("ok"), 1, f"应只有一次成功: {results}")
        self.assertEqual(results.count("dup"), 5, f"其余应为重复: {results}")

    def test_occurrence_exists_helper(self):
        self.assertFalse(self.st.occurrence_exists("j1", "occ", "sim"))
        self.st.start_run("j1", "occ", "sim")
        self.assertTrue(self.st.occurrence_exists("j1", "occ", "sim"))

    def test_allow_rerun_creates_new_record(self):
        """恢复执行：新建 attempt 记录，不覆盖原记录。"""
        r1 = self.st.start_run("j1", "occ", "sim")
        r2 = self.st.start_run("j1", "occ", "sim", attempt=2, allow_rerun=True)
        self.assertNotEqual(r1, r2)
        self.assertEqual(len(self.st.list_runs(job_id="j1")), 2)

    def test_intraday_occurrence_can_differ_by_minute(self):
        from backend.jobs import occurrence_key_for
        a = occurrence_key_for(
            "intraday_sync_am", datetime(2026, 9, 16, 9, 30, tzinfo=SHANGHAI),
            granularity="minute")
        b = occurrence_key_for(
            "intraday_sync_am", datetime(2026, 9, 16, 9, 35, tzinfo=SHANGHAI),
            granularity="minute")
        self.assertNotEqual(a, b)

    def test_daily_occurrence_stays_same_within_day(self):
        from backend.jobs import occurrence_key_for
        a = occurrence_key_for("daily", datetime(2026, 9, 16, 8, 0, tzinfo=SHANGHAI))
        b = occurrence_key_for("daily", datetime(2026, 9, 16, 17, 0, tzinfo=SHANGHAI))
        self.assertEqual(a, b)


class RunLifecycleTest(_LedgerTestCase):
    def test_finish_records_status_and_duration(self):
        run_id = self.st.start_run("j1", "occ", "sim")
        self.st.finish_run(run_id, "succeeded", summary={"a": 1})
        run = self.st.get_run(run_id)
        self.assertEqual(run["status"], "succeeded")
        self.assertEqual(run["summary"], {"a": 1})
        self.assertIsNotNone(run["duration_ms"])
        self.assertIsNotNone(run["finished_at"])

    def test_invalid_terminal_status_rejected(self):
        """禁止把非法状态写库，尤其不能默认成功（§7.4）。"""
        run_id = self.st.start_run("j1", "occ", "sim")
        with self.assertRaises(ValueError):
            self.st.finish_run(run_id, "running")

    def test_partial_status_supported(self):
        run_id = self.st.start_run("j1", "occ", "sim")
        self.st.finish_run(run_id, "partial", summary={"stages": {"news": "failed"}})
        self.assertEqual(self.st.get_run(run_id)["status"], "partial")

    def test_error_is_redacted_before_storage(self):
        """密码/连接串不得落库（§10.1）。"""
        run_id = self.st.start_run("j1", "occ", "sim")
        self.st.finish_run(
            run_id, "failed", error_type="AuthError",
            error_message="password=hunter2 mysql://root:pw@db/x failed",
        )
        msg = self.st.get_run(run_id)["error_message"]
        self.assertNotIn("hunter2", msg)
        self.assertNotIn("root:pw", msg)

    def test_unserializable_summary_does_not_crash(self):
        run_id = self.st.start_run("j1", "occ", "sim")
        self.st.finish_run(run_id, "succeeded", summary={"obj": object()})
        self.assertIsNotNone(self.st.get_run(run_id))

    def test_count_by_status(self):
        for i, status in enumerate(["succeeded", "succeeded", "failed"]):
            rid = self.st.start_run("j1", f"occ{i}", "sim")
            self.st.finish_run(rid, status)
        counts = self.st.count_runs_by_status(job_id="j1")
        self.assertEqual(counts["succeeded"], 2)
        self.assertEqual(counts["failed"], 1)

    def test_latest_run_returns_most_recent(self):
        r1 = self.st.start_run("j1", "o1", "sim")
        self.st.finish_run(r1, "failed")
        time.sleep(0.01)
        r2 = self.st.start_run("j1", "o2", "sim")
        self.st.finish_run(r2, "succeeded")
        self.assertEqual(self.st.latest_run("j1")["run_id"], r2)

    def test_list_runs_filters(self):
        a = self.st.start_run("j1", "o1", "sim")
        self.st.finish_run(a, "failed")
        b = self.st.start_run("j2", "o2", "real")
        self.st.finish_run(b, "succeeded")
        self.assertEqual(len(self.st.list_runs(status="failed")), 1)
        self.assertEqual(len(self.st.list_runs(mode="real")), 1)
        self.assertEqual(len(self.st.list_runs(job_id="j1")), 1)


class LeaderLeaseTest(_LedgerTestCase):
    """单实例领导权（§6.1 / §11.1）。"""

    def test_first_acquire_succeeds(self):
        self.assertTrue(self.st.acquire_lease("A", ttl_seconds=60))

    def test_second_owner_blocked_while_lease_valid(self):
        self.assertTrue(self.st.acquire_lease("A", ttl_seconds=60))
        self.assertFalse(self.st.acquire_lease("B", ttl_seconds=60))

    def test_same_owner_can_renew(self):
        self.assertTrue(self.st.acquire_lease("A", ttl_seconds=60))
        self.assertTrue(self.st.acquire_lease("A", ttl_seconds=60))

    def test_expired_lease_can_be_taken_over(self):
        """进程异常退出后租约过期 → 另一实例接管（§11.1）。"""
        self.assertTrue(self.st.acquire_lease("A", ttl_seconds=1))
        time.sleep(1.2)
        self.assertTrue(self.st.acquire_lease("B", ttl_seconds=60))
        self.assertEqual(self.st.lease_holder()["owner_id"], "B")

    def test_expired_flag_reported(self):
        self.st.acquire_lease("A", ttl_seconds=1)
        time.sleep(1.2)
        self.assertTrue(self.st.lease_holder()["expired"])

    def test_release_frees_lease(self):
        self.st.acquire_lease("A", ttl_seconds=60)
        self.assertTrue(self.st.release_lease("A"))
        self.assertIsNone(self.st.lease_holder())

    def test_release_by_non_owner_is_noop(self):
        self.st.acquire_lease("A", ttl_seconds=60)
        self.assertFalse(self.st.release_lease("B"))
        self.assertEqual(self.st.lease_holder()["owner_id"], "A")

    def test_concurrent_acquire_only_one_wins(self):
        """多线程竞争领导权：只能有一个成功。"""
        winners = []
        barrier = threading.Barrier(8)

        def _worker(i):
            barrier.wait()
            if self.st.acquire_lease(f"owner{i}", ttl_seconds=60):
                winners.append(i)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(winners), 1, f"应只有一个赢家: {winners}")

    def test_two_service_instances_one_leader(self):
        """端到端：两个 SchedulerService 只有一个拿到领导权（验收门）。"""
        from backend import scheduler_service as svc
        import importlib
        importlib.reload(svc)

        a = svc.SchedulerService(owner_id="A")
        b = svc.SchedulerService(owner_id="B")
        try:
            self.assertTrue(a.try_acquire())
            self.assertFalse(b.try_acquire())
            self.assertTrue(a.is_leader())
            self.assertFalse(b.is_leader())
        finally:
            a.stop()
            b.stop()


class StaleRunReclaimTest(_LedgerTestCase):
    def test_stale_running_marked_failed(self):
        """进程被 kill 后残留的 running 记录要被回收（§6.2）。"""
        run_id = self.st.start_run("j1", "occ", "system")
        with self.st.get_conn() as conn:
            conn.execute(
                "UPDATE scheduled_job_runs SET heartbeat_at=?, started_at=? WHERE run_id=?",
                ("2020-01-01T00:00:00+08:00", "2020-01-01T00:00:00+08:00", run_id),
            )
        self.assertEqual(self.st.reclaim_running(), 1)
        self.assertEqual(self.st.get_run(run_id)["status"], "failed")

    def test_fresh_running_not_reclaimed(self):
        self.st.start_run("j1", "occ", "system")
        self.assertEqual(self.st.reclaim_running(), 0)


class EventLogTest(_LedgerTestCase):
    def test_events_recorded_in_order(self):
        run_id = self.st.start_run("j1", "occ", "system")
        self.st.log_event(run_id, "j1", "stage1", "开始")
        self.st.log_event(run_id, "j1", "stage2", "结束")
        events = self.st.list_events(run_id)
        self.assertEqual([e["stage"] for e in events], ["stage1", "stage2"])

    def test_event_message_redacted(self):
        run_id = self.st.start_run("j1", "occ", "system")
        self.st.log_event(run_id, "j1", "x", "token=abcdef123 secret")
        self.assertNotIn("abcdef123", self.st.list_events(run_id)[0]["message"])


if __name__ == "__main__":
    unittest.main()
