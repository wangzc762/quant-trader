# -*- coding: utf-8 -*-
"""回测的数据版本快照：读数必须能追溯到「哪一版日线」。"""
import unittest
from unittest import mock

from backend.engine.backtest import BacktestEngine


class _FakeColl:
    def __init__(self, latest=None, total=0, fail=None):
        self.latest = latest
        self.total = total
        self.fail = fail
        self.calls = []
        self.count_calls = 0

    def find_one(self, flt, proj, sort=None):
        self.calls.append(("find_one", flt, sort))
        if self.fail:
            raise self.fail
        return self.latest

    def count_documents(self, flt):
        self.count_calls += 1
        if self.fail:
            raise self.fail
        return self.total


def _engine(**cfg):
    base = {
        "initial_cash": 100000.0,
        "start_date": "2024-01-01",
        "end_date": "2024-02-01",
        "universe": ["600519", "000858", "510300"],
        "top_n": 1,
    }
    base.update(cfg)
    return BacktestEngine(base)


class DataSnapshotTest(unittest.TestCase):
    def setUp(self):
        # 模块级负缓存（无库时置 True）会串到别的用例，逐例复位。
        import backend.engine.backtest as bt
        self._patcher = mock.patch.object(bt, "_snapshot_db_missing", False)
        self._patcher.start()
        self.addCleanup(self._patcher.stop)

    def test_snapshot_records_latest_update_and_docs(self):
        coll = _FakeColl(latest={"updated_at": "2026-11-04 15:25:01"}, total=1234)
        with mock.patch("backend.engine.bar_store._coll", return_value=coll):
            snap = _engine()._data_snapshot()
        self.assertEqual(snap["max_updated_at"], "2026-11-04 15:25:01")
        self.assertEqual(snap["docs"], 1234)
        self.assertEqual(snap["codes"], 3)

    def test_snapshot_is_cached_per_engine(self):
        coll = _FakeColl(latest={"updated_at": "2026-11-04 15:00:00"}, total=10)
        engine = _engine()
        with mock.patch("backend.engine.bar_store._coll", return_value=coll):
            engine._data_snapshot()
            engine._data_snapshot()
        self.assertEqual(len(coll.calls), 1)
        self.assertEqual(coll.count_calls, 1)

    def test_snapshot_none_when_collection_unavailable(self):
        with mock.patch("backend.engine.bar_store._coll", return_value=None):
            self.assertIsNone(_engine()._data_snapshot())

    def test_snapshot_swallows_database_errors(self):
        coll = _FakeColl(fail=RuntimeError("mongo down"))
        with mock.patch("backend.engine.bar_store._coll", return_value=coll):
            self.assertIsNone(_engine()._data_snapshot())

    def test_snapshot_none_without_universe(self):
        self.assertIsNone(_engine(universe=[])._data_snapshot())

    def test_metrics_carry_snapshot_without_breaking_existing_keys(self):
        coll = _FakeColl(latest={"updated_at": "2026-11-04 15:25:01"}, total=3)
        with mock.patch("backend.engine.bar_store._coll", return_value=coll):
            result = _engine()._build_result("error", "boom")
        self.assertEqual(result["metrics"]["data_snapshot"]["docs"], 3)
        self.assertEqual(result["metrics"]["data_snapshot"]["codes"], 3)
        # 错误结果也要带快照（与 skipped_no_data 同样的口径）
        self.assertEqual(result["status"], "error")

    def test_snapshot_absent_when_db_missing_still_returns_result(self):
        with mock.patch("backend.engine.bar_store._coll", return_value=None):
            result = _engine()._build_result("error", "boom")
        self.assertIsNone(result["metrics"]["data_snapshot"])
        self.assertIn("skipped_no_data", result["metrics"])


if __name__ == "__main__":
    unittest.main()
