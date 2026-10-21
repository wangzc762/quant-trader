"""保留清理与资源释放回归（规格书 §10.1）。

覆盖：
- 报告按天清理，过期删除、未过期保留；
- `audit/` 审计目录**必须**受保护，不被清理；
- 正在写入的 `.tmp` 文件不被删（原子写的中间态）；
- `dry_run` 不删除任何文件；
- `scheduler_events` 按天 + 按条数双重清理；
- 台账统计与占用统计可读；
- 回测线程数受限、串并行结果一致、`close()` 释放资源且幂等。
"""
import os
import shutil
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from backend.research import backtest as bt

AS_OF = date(2026, 9, 16)


def _make_bars(closes):
    start = AS_OF - timedelta(days=len(closes) * 2)
    out, d, prev = [], start, closes[0]
    for c in closes:
        while d.weekday() >= 5:
            d += timedelta(days=1)
        out.append({"date": d.isoformat(), "open": prev, "close": c,
                    "high": max(prev, c), "low": min(prev, c),
                    "volume": 1_000_000, "prev_close": prev})
        prev = c
        d += timedelta(days=1)
    return out


class _RetentionCase(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="ret-test-")
        self._saved = {k: os.environ.get(k) for k in
                       ("QUANT_DATA_DIR", "SCHEDULER_DB_PATH")}
        os.environ["QUANT_DATA_DIR"] = self._dir
        os.environ["SCHEDULER_DB_PATH"] = os.path.join(self._dir, "sched.sqlite3")

        import importlib
        from backend import retention, scheduler_store
        importlib.reload(scheduler_store)
        importlib.reload(retention)
        self.st = scheduler_store
        self.ret = retention
        self.st.init_db()
        self.reports = Path(self._dir) / "reports"

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self._dir, ignore_errors=True)

    def _old_file(self, path: Path, days_ago: int = 200, content: str = "{}"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        ts = (datetime.now(timezone.utc) - timedelta(days=days_ago)).timestamp()
        os.utime(path, (ts, ts))
        return path


class ReportPruneTest(_RetentionCase):
    def test_old_report_removed_new_kept(self):
        old = self._old_file(self.reports / "backtest" / "2025" / "01" / "o.json")
        new = self._old_file(self.reports / "backtest" / "2026" / "09" / "n.json",
                             days_ago=0)
        r = self.ret.prune_reports(keep_days=180)
        self.assertEqual(r["removed"], 1)
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())

    def test_audit_directory_protected(self):
        """审计证据绝不能被保留清理删掉。"""
        audit = self._old_file(Path(self._dir) / "audit" / "old.json")
        r = self.ret.prune_reports(keep_days=1)
        self.assertTrue(audit.exists(), "audit/ 必须受保护")
        self.assertEqual(r["removed"], 0)

    def test_tmp_files_not_removed(self):
        """原子写的中间态不能被当垃圾清掉。"""
        tmp = self._old_file(self.reports / "backtest" / "2026" / "x.json.tmp-abc")
        r = self.ret.prune_reports(keep_days=1)
        self.assertTrue(tmp.exists(), "写入中的临时文件不应删除")
        self.assertGreaterEqual(r["skipped"], 1)

    def test_dry_run_deletes_nothing(self):
        old = self._old_file(self.reports / "backtest" / "2025" / "01" / "o.json")
        r = self.ret.prune_reports(keep_days=1, dry_run=True)
        self.assertEqual(r["removed"], 1)
        self.assertTrue(old.exists())

    def test_weekly_reports_pruned(self):
        old = self._old_file(self.reports / "weekly" / "2025-W01.json")
        self.ret.prune_reports(keep_days=30)
        self.assertFalse(old.exists())

    def test_missing_reports_dir_is_safe(self):
        r = self.ret.prune_reports(keep_days=180)
        self.assertEqual(r["removed"], 0)
        self.assertEqual(r["errors"], [])

    def test_freed_bytes_reported(self):
        self._old_file(self.reports / "backtest" / "2025" / "01" / "o.json",
                       content="x" * 100)
        r = self.ret.prune_reports(keep_days=1)
        self.assertGreaterEqual(r["freed_bytes"], 100)

    def test_usage_stats(self):
        self._old_file(self.reports / "backtest" / "2026" / "09" / "n.json",
                       content="x" * 50)
        u = self.ret.reports_usage()
        self.assertEqual(u["file_count"], 1)
        self.assertGreaterEqual(u["total_bytes"], 50)
        self.assertIn("backtest", u["by_dir"])


class EventPruneTest(_RetentionCase):
    def _seed(self, n: int):
        for i in range(n):
            self.st.log_event("r1", "j1", "stage", f"m{i}", mode="system")

    def test_prune_by_age(self):
        self._seed(40)
        with self.st.get_conn() as c:
            c.execute("UPDATE scheduler_events SET created_at=? WHERE id IN "
                      "(SELECT id FROM scheduler_events ORDER BY id LIMIT 25)",
                      ("2020-01-01T00:00:00+08:00",))
        r = self.ret.prune_events(keep_days=90, keep_rows=100000)
        self.assertEqual(r["removed_by_age"], 25)
        self.assertEqual(r["kept"], 15)

    def test_prune_by_row_cap(self):
        self._seed(100)
        r = self.ret.prune_events(keep_days=3650, keep_rows=30)
        self.assertEqual(r["removed_by_rows"], 70)
        self.assertEqual(r["kept"], 30)

    def test_recent_events_survive(self):
        self._seed(10)
        r = self.ret.prune_events(keep_days=90, keep_rows=100000)
        self.assertEqual(r["removed_by_age"], 0)
        self.assertEqual(r["kept"], 10)

    def test_dry_run_keeps_rows(self):
        self._seed(40)
        with self.st.get_conn() as c:
            c.execute("UPDATE scheduler_events SET created_at=?",
                      ("2020-01-01T00:00:00+08:00",))
        r = self.ret.prune_events(keep_days=1, dry_run=True)
        self.assertEqual(r["removed_by_age"], 0)
        with self.st.get_conn() as c:
            n = c.execute("SELECT COUNT(*) FROM scheduler_events").fetchone()[0]
        self.assertEqual(n, 40)

    def test_other_tables_untouched(self):
        """清理事件不得影响运行记录与租约。"""
        rid = self.st.start_run("j1", "o1", "system")
        self.st.finish_run(rid, "succeeded")
        self.st.acquire_lease("A", ttl_seconds=60)
        self._seed(50)
        self.ret.prune_events(keep_days=1, keep_rows=1)
        self.assertIsNotNone(self.st.get_run(rid))
        self.assertIsNotNone(self.st.lease_holder())

    def test_ledger_stats(self):
        self._seed(5)
        stats = self.ret.ledger_stats()
        self.assertEqual(stats["events"], 5)
        self.assertGreater(stats["db_bytes"], 0)


class RunPruneTest(_RetentionCase):
    """§10.1：运行台账也不能无限增长（每天约 300 条）。"""

    _seq = 0

    def _seed(self, n: int, finish: bool = True) -> list[str]:
        runs = []
        for _ in range(n):
            # occurrence_key 有唯一约束，每次调用都要用新的键
            RunPruneTest._seq += 1
            rid = self.st.start_run("j1", f"occ-{RunPruneTest._seq}", "system")
            runs.append(rid)
            if finish:
                self.st.finish_run(rid, "succeeded")
        return runs

    def test_prune_by_age(self):
        self._seed(30)
        with self.st.get_conn() as c:
            c.execute(
                "UPDATE scheduled_job_runs SET started_at=?, finished_at=? "
                "WHERE run_id IN (SELECT run_id FROM scheduled_job_runs "
                "                 ORDER BY started_at LIMIT 20)",
                ("2020-01-01T09:00:00+08:00", "2020-01-01T09:01:00+08:00"))
        r = self.ret.prune_runs(keep_days=365, keep_rows=100000)
        self.assertEqual(r["removed_by_age"], 20)
        self.assertEqual(r["kept"], 10)

    def test_prune_by_row_cap(self):
        self._seed(100)
        r = self.ret.prune_runs(keep_days=3650, keep_rows=30)
        self.assertEqual(r["removed_by_rows"], 70)
        self.assertEqual(r["kept"], 30)

    def test_running_rows_survive(self):
        """正在运行的行（没有 finished_at）绝不能被删。"""
        running = self._seed(1, finish=False)[0]
        self._seed(5)
        r = self.ret.prune_runs(keep_days=1, keep_rows=1)
        self.assertIsNotNone(self.st.get_run(running), "运行中的记录必须保留")
        self.assertGreaterEqual(r["kept"], 1)

    def test_recent_runs_survive(self):
        self._seed(10)
        r = self.ret.prune_runs(keep_days=365, keep_rows=100000)
        self.assertEqual(r["removed_by_age"], 0)
        self.assertEqual(r["kept"], 10)

    def test_dry_run_keeps_rows(self):
        self._seed(20)
        with self.st.get_conn() as c:
            c.execute("UPDATE scheduled_job_runs SET started_at=?",
                      ("2020-01-01T09:00:00+08:00",))
        r = self.ret.prune_runs(keep_days=1, dry_run=True)
        self.assertEqual(r["removed_by_age"], 0)
        self.assertEqual(r["kept"], 20)

    def test_other_tables_untouched(self):
        """清理运行台账不得影响事件、租约与告警状态。"""
        self._seed(20)
        self.st.log_event("r1", "j1", "stage", "m", mode="system")
        self.st.acquire_lease("A", ttl_seconds=60)
        self.ret.prune_runs(keep_days=1, keep_rows=1)
        self.assertIsNotNone(self.st.lease_holder())
        with self.st.get_conn() as c:
            self.assertEqual(
                c.execute("SELECT COUNT(*) FROM scheduler_events").fetchone()[0], 1)


class BacktestResourceTest(unittest.TestCase):
    """§10.1：线程受限、结果一致、资源释放。"""

    def setUp(self):
        self._data = {}
        for i, code in enumerate(("600000", "000001", "600519", "512690")):
            closes = ([10.0 + i] * 25
                      + [10.0 + i + j * 0.5 for j in range(1, 16)]
                      + [17.0 + i] * 10)
            self._data[code] = _make_bars(closes)
        self.as_of = date.fromisoformat(self._data["600000"][-1]["date"])
        self.codes = tuple(self._data)

    def _provider(self):
        return lambda code: self._data.get(code, [])

    def _run(self, workers):
        cfg = bt.BacktestConfig(as_of_date=self.as_of.isoformat(),
                                universe=self.codes, max_threads=workers)
        eng = bt.BacktestEngine(cfg, data=bt.DataView(self.as_of, self._provider()))
        try:
            return eng.run(), eng
        finally:
            pass

    def test_serial_and_parallel_identical(self):
        """多线程不得改变回测结果。"""
        r1, e1 = self._run(1)
        r4, e4 = self._run(4)
        r8, e8 = self._run(8)
        for r in (r1, r4, r8):
            self.assertEqual(r["summary"]["trade_count"], r1["summary"]["trade_count"])
            self.assertEqual(r["summary"]["final_equity"], r1["summary"]["final_equity"])
        for e in (e1, e4, e8):
            e.close()

    def test_threads_capped(self):
        """请求 64 线程时不得真的开 64 个（§10.1）。"""
        import threading
        cfg = bt.BacktestConfig(as_of_date=self.as_of.isoformat(),
                                universe=self.codes, max_threads=64)
        eng = bt.BacktestEngine(cfg, data=bt.DataView(self.as_of, self._provider()))
        peak = {"n": 0}
        orig = eng._apply_signal

        def counting(code, history):
            peak["n"] = max(peak["n"], threading.active_count())
            return orig(code, history)

        eng._apply_signal = counting
        eng.run()
        eng.close()
        self.assertLess(peak["n"], 32, f"峰值线程 {peak['n']} 过高")

    def test_close_releases_resources(self):
        result, eng = self._run(2)
        self.assertTrue(eng.equity_curve)
        eng.close()
        self.assertEqual(len(eng.equity_curve), 0)
        self.assertEqual(len(eng.positions), 0)
        self.assertEqual(len(eng.trade_log), 0)

    def test_close_is_idempotent(self):
        _, eng = self._run(1)
        eng.close()
        eng.close()          # 不应抛异常

    def test_context_manager_releases(self):
        cfg = bt.BacktestConfig(as_of_date=self.as_of.isoformat(),
                                universe=self.codes, max_threads=2)
        with bt.BacktestEngine(cfg, data=bt.DataView(self.as_of, self._provider())) as e:
            e.run()
            self.assertTrue(e.equity_curve)
        self.assertEqual(len(e.equity_curve), 0)

    def test_close_drops_provider_reference(self):
        """大批量回测后不应继续持有整段 K 线。"""
        _, eng = self._run(1)
        self.assertIsNotNone(eng.data._provider)
        eng.close()
        self.assertIsNone(eng.data._provider)

    def test_close_does_not_corrupt_returned_result(self):
        """回归：close() 不得清空已返回的结果。

        实测踩到过：`run()` 返回 `self.equity_curve` 的**引用**，
        `with` 退出时 close() 的 `.clear()` 把同一列表清空 →
        质量门判定「输出不完整」→ 真实生产数据回测被误标 failed。
        合成测试当时没有把 close() 与质量门组合，所以漏掉了。
        """
        result, eng = self._run(1)
        self.assertTrue(result["equity_curve"], "close 前应有净值点")
        eng.close()
        self.assertTrue(result["equity_curve"],
                        "close() 后返回值不应被清空")
        self.assertIsNotNone(result["summary"].get("final_equity"))

    def test_quality_gate_after_close_still_passes(self):
        """组合验证：run() → close() → 质量门，仍应判定成功。"""
        result, eng = self._run(1)
        eng.close()
        gated = bt.apply_quality_gates(result,
                                       self._cfg_for_gate(),
                                       strategy_version_id="sv1-x",
                                       calendar_trusted=True)
        self.assertNotEqual(gated["status"], "failed",
                            f"close() 后质量门误判: {gated.get('reason')}")

    def test_returned_lists_are_copies(self):
        """返回的列表必须是副本，调用方修改不影响引擎内部状态。"""
        result, eng = self._run(1)
        n = len(result["equity_curve"])
        self.assertGreater(n, 0)
        result["equity_curve"].clear()
        self.assertEqual(len(eng.equity_curve), n,
                         "清空返回值不应影响引擎内部列表")
        eng.close()

    def _cfg_for_gate(self):
        return bt.BacktestConfig(as_of_date=self.as_of.isoformat(),
                                 universe=self.codes, max_threads=1)


class RetentionJobTest(unittest.TestCase):
    """保留清理任务本身。"""

    def test_dry_run_does_not_delete(self):
        from backend import job_defs
        with mock.patch("backend.retention.prune_all") as prune:
            prune.return_value = {"reports": {"removed": 3},
                                  "events": {"kept": 100},
                                  "runs": {"kept": 50}}
            result = job_defs._job_retention_maintenance({"dry_run": True})
        self.assertEqual(result.status, "succeeded")
        prune.assert_called_once_with(dry_run=True)

    def test_real_run_reports_counts(self):
        from backend import job_defs
        with mock.patch("backend.retention.prune_all") as prune:
            prune.return_value = {
                "reports": {"removed": 2, "freed_bytes": 4096},
                "events": {"removed_by_age": 10, "removed_by_rows": 5, "kept": 200},
                "runs": {"removed_by_age": 1, "removed_by_rows": 2, "kept": 300},
                "ledger": {"events": 200}, "reports_usage": {"file_count": 1},
            }
            result = job_defs._job_retention_maintenance({"dry_run": False})
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(result.metrics["events_kept"], 200)
        self.assertEqual(result.metrics["reports_removed"], 2)

    def test_event_prune_failure_is_visible(self):
        """清理失败不能显示成功（§7.4）。"""
        from backend import job_defs
        with mock.patch("backend.retention.prune_all") as prune:
            prune.return_value = {
                "reports": {"removed": 0, "freed_bytes": 0},
                "events": {"removed_by_age": 0, "removed_by_rows": 0, "kept": 0,
                           "error": "database is locked"},
                "runs": {"removed_by_age": 0, "removed_by_rows": 0, "kept": 0},
                "ledger": {}, "reports_usage": {},
            }
            result = job_defs._job_retention_maintenance({"dry_run": False})
        self.assertEqual(result.status, "failed")


class UniverseSnapshotRetentionTest(unittest.TestCase):
    """成交额快照也要有保留期：每天新增一份，不管它就是只增不减的集合。"""

    def _db(self, days):
        state = {"ids": [f"2026-09-{d:02d}" for d in days]}

        class _Coll:
            def find(self, flt, proj=None):
                cut = flt["_id"]["$lt"]
                return [{"_id": i} for i in state["ids"] if i < cut]

            def count_documents(self, flt):
                return len(state["ids"])

            def delete_many(self, flt):
                gone = [i for i in flt["_id"]["$in"] if i in state["ids"]]
                state["ids"] = [i for i in state["ids"] if i not in gone]
                return SimpleNamespace(deleted_count=len(gone))

        class _DB:
            def __getitem__(self, name):
                return _Coll()

        return _DB(), state

    def test_prune_removes_only_stale_days(self):
        from backend import retention
        db, state = self._db([1, 2, 3])
        with mock.patch("backend.db.get_db", return_value=db):
            out = retention.prune_universe_amounts(keep_days=0)
        self.assertEqual(out["removed"], 3)
        self.assertEqual(out["kept"], 0)
        self.assertEqual(state["ids"], [])

    def test_dry_run_deletes_nothing(self):
        from backend import retention
        db, state = self._db([1, 2])
        with mock.patch("backend.db.get_db", return_value=db):
            out = retention.prune_universe_amounts(keep_days=0, dry_run=True)
        self.assertEqual(out["removed"], 0)
        self.assertEqual(out["would_remove"], 2)
        self.assertEqual(len(state["ids"]), 2)

    def test_mongo_unavailable_is_not_fatal(self):
        from backend import retention
        with mock.patch("backend.db.get_db", return_value=None):
            out = retention.prune_universe_amounts()
        self.assertEqual(out["removed"], 0)
        self.assertIn("skipped", out)


if __name__ == "__main__":
    unittest.main()
