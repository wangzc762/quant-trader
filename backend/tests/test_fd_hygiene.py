"""测试临时库：残留判定、并发不互踩、以及「谁在按路径删库」。

这里的用例不连 Mongo、不依赖网络；`/proc` 相关用例在非 Linux 上跳过。
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from backend.scripts import file_descriptor_issues as fdi


def _make_db(directory: Path, pid: int = 4242, age: float = 3600.0) -> Path:
    path = directory / f"{fdi.TEST_DB_PREFIX}-{pid}{fdi.TEST_DB_SUFFIX}"
    conn = sqlite3.connect(path)
    try:
        conn.execute("create table if not exists probe (x integer)")
        conn.commit()
    finally:
        conn.close()
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))
    return path


class StaleDetectionTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_old_unheld_database_is_stale(self):
        path = _make_db(self.dir, pid=1111)
        self.assertEqual(fdi.stale_test_databases(self.dir, hold_seconds=90), [path])

    def test_fresh_database_is_kept(self):
        _make_db(self.dir, pid=2222, age=1.0)
        self.assertEqual(fdi.stale_test_databases(self.dir, hold_seconds=90), [])

    def test_non_test_name_is_kept(self):
        other = self.dir / "quant.db"
        other.write_bytes(b"")
        os.utime(other, (time.time() - 3600, time.time() - 3600))
        self.assertEqual(fdi.stale_test_databases(self.dir, hold_seconds=90), [])

    def test_lock_held_database_is_kept(self):
        path = _make_db(self.dir, pid=3333)
        with mock.patch.object(fdi, "_lock_held_by_other", return_value=True):
            self.assertEqual(fdi.stale_test_databases(self.dir, hold_seconds=90), [])

    def test_open_fd_holder_is_kept(self):
        path = _make_db(self.dir, pid=4444)
        with mock.patch.object(fdi, "_holder_pids", return_value=[4321]):
            self.assertEqual(fdi.stale_test_databases(self.dir, hold_seconds=90), [])

    def test_non_temp_directory_is_kept(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as home_dir:
            path = _make_db(Path(home_dir), pid=5555)
            self.assertEqual(fdi.stale_test_databases(Path(home_dir), hold_seconds=90), [])
            self.assertTrue(path.exists())

    def test_directory_missing_returns_empty(self):
        self.assertEqual(fdi.stale_test_databases(self.dir / "nope"), [])


class LockProbeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_lock_free_file_is_not_held(self):
        path = self.dir / "plain.db"
        path.write_bytes(b"")
        self.assertFalse(fdi._lock_held_by_other(path))

    def test_exclusively_locked_file_is_held(self):
        try:
            import fcntl
        except ImportError:  # pragma: no cover
            self.skipTest("需要 flock")
        path = self.dir / "locked.db"
        path.write_bytes(b"")
        with open(path, "rb") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                self.assertTrue(fdi._lock_held_by_other(path))
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def test_missing_file_counts_as_held(self):
        self.assertTrue(fdi._lock_held_by_other(self.dir / "gone.db"))


class PruneTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_dry_run_removes_nothing(self):
        path = _make_db(self.dir, pid=6666)
        result = fdi.prune_test_databases(self.dir, dry_run=True)
        self.assertEqual(result["found"], 1)
        self.assertEqual(result["removed"], 0)
        self.assertTrue(path.exists())

    def test_prune_removes_sidecars(self):
        path = _make_db(self.dir, pid=7777)
        sidecar = Path(str(path) + "-wal")
        sidecar.write_bytes(b"")
        os.utime(sidecar, (time.time() - 3600, time.time() - 3600))
        result = fdi.prune_test_databases(self.dir, dry_run=False)
        self.assertEqual(result["removed"], 1)
        self.assertFalse(path.exists())
        self.assertFalse(sidecar.exists())

    def test_cli_reports_and_prunes(self):
        _make_db(self.dir, pid=8888)
        rc = fdi.main(["--dir", str(self.dir), "--json"])
        self.assertEqual(rc, 3)
        rc_clean = fdi.main(["--dir", str(self.dir), "--prune"])
        self.assertEqual(rc_clean, 0)


class LitterAuditTest(unittest.TestCase):
    """守卫：谁还按固定路径删库。"""

    def test_repository_has_no_litter_regression(self):
        hits = fdi._litters()
        self.assertEqual(hits, [], f"以下模块还在按固定路径删库：{hits}")

    def test_tests_init_does_not_delete_shared_database(self):
        hits = fdi._tests_init_destructive()
        self.assertEqual(hits, [], f"tests/__init__.py 还在删测试库：{hits}")

    def test_tests_init_reference_list_is_informational(self):
        refs = fdi._tests_init_references()
        self.assertIsInstance(refs, list)

    def test_audit_production_exposes_fd_issues(self):
        from backend.scripts import audit_production

        self.assertTrue(hasattr(audit_production, "summarize_fd_issues"))
        self.assertTrue(hasattr(audit_production, "fd_issue_line"))

    def test_audit_line_is_empty_when_healthy(self):
        from backend.scripts import audit_production

        self.assertEqual(audit_production.fd_issue_line({"fd_issues": {"stale_count": 0,
                                                                       "litters": []}}), "")
        line = audit_production.fd_issue_line({"fd_issues": {"stale_count": 2,
                                                             "hold_seconds": 90.0}})
        self.assertTrue(line.startswith("测试库：残留 2 个"))
        litter = audit_production.fd_issue_line({"fd_issues": {"stale_count": 0,
                                                               "litters": ["typo.py"]}})
        self.assertIn("typo.py", litter)


class NonVacuousTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_guard_fires_on_false_positive_injection(self):
        path = _make_db(self.dir, pid=9999)
        with mock.patch.object(fdi, "_is_tmp_dir", return_value=False):
            self.assertEqual(fdi.stale_test_databases(self.dir, hold_seconds=90), [])
        with mock.patch.object(fdi, "_is_tmp_dir", return_value=True):
            self.assertEqual(fdi.stale_test_databases(self.dir, hold_seconds=90), [path])


class ConcurrentDatabaseIsolationTest(unittest.TestCase):
    """回归：两次 `discover` 并发不得互删库。"""

    def test_two_concurrent_discover_runs_do_not_delete_each_other(self):
        repo = Path(__file__).resolve().parents[2]
        script = (
            "import sys, unittest\n"
            "loader = unittest.TestLoader()\n"
            "loader.testNamePatterns = ['*test_result_line*']\n"
            "suite = loader.discover('backend/tests', top_level_dir='.')\n"
            "result = unittest.TextTestRunner(verbosity=0).run(suite)\n"
            "print('CLOCK_SHIFT_RAN', result.testsRun)\n"
        )
        procs = [
            subprocess.Popen([sys.executable, "-c", script], cwd=str(repo),
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            for _ in range(2)
        ]
        outputs = [proc.communicate(timeout=300)[0] for proc in procs]
        for proc, out in zip(procs, outputs):
            self.assertEqual(proc.returncode, 0, out[-800:])
            self.assertNotIn("no such table: signals", out)
            self.assertNotIn("OperationalError", out)
        counts = [int(line.split()[1]) for out in outputs
                  for line in out.splitlines() if line.startswith("CLOCK_SHIFT_RAN")]
        self.assertEqual(len(counts), 2, outputs)
        self.assertEqual(counts[0], counts[1], f"两次运行用例数不同：{counts}")


if __name__ == "__main__":
    unittest.main()
