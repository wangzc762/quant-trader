# -*- coding: utf-8 -*-
"""回测的数据版本快照：读数必须能追溯到「哪一版日线」，且只看窗口内。"""
import unittest
from unittest import mock

from backend.engine.backtest import BacktestEngine


class _FakeColl:
    """最小日线集合替身：真的按 match 过滤。

    只有真的按过滤条件筛文档，才验证得动「窗口外写入不改变快照」—— 一个无论如何
    都返回同一个 `latest` 的替身，会让窗口条件写错也照样通过。
    """

    def __init__(self, docs=None, total=None, fail=None, fail_count=None):
        self.docs = [dict(d) for d in (docs or [])]
        self.total = total          # None → 按过滤后的真实条数
        self.fail = fail            # find_one / count_documents 都抛
        self.fail_count = fail_count  # 只让 count_documents 抛
        self.find_calls = []        # [(filter, sort), ...]
        self.count_filters = []     # [filter, ...]

    def _matches(self, doc, flt):
        for key, want in flt.items():
            value = doc.get(key)
            if isinstance(want, dict):
                if "$in" in want and value not in want["$in"]:
                    return False
                if "$gte" in want and (value is None or str(value) < str(want["$gte"])):
                    return False
                if "$lte" in want and (value is None or str(value) > str(want["$lte"])):
                    return False
            elif value != want:
                return False
        return True

    def find_one(self, flt, proj, sort=None):
        self.find_calls.append((flt, sort))
        if self.fail:
            raise self.fail
        rows = [d for d in self.docs if self._matches(d, flt)]
        for key, direction in reversed(sort or []):
            rows.sort(key=lambda d: str(d.get(key) or ""), reverse=direction < 0)
        if not rows:
            return None
        row = rows[0]
        if proj:
            return {k: row.get(k) for k, inc in proj.items() if inc and k != "_id"}
        return dict(row)

    def count_documents(self, flt):
        self.count_filters.append(flt)
        if self.fail:
            raise self.fail
        if self.fail_count:
            raise self.fail_count
        if self.total is not None:
            return self.total
        return sum(1 for d in self.docs if self._matches(d, flt))


# 窗口 [2024-01-01, 2024-02-01] 内的三行：600519 两行、000858 一行。
_WINDOW_DOCS = [
    {"code": "600519", "date": "2024-01-10", "updated_at": "2024-01-10 15:05:00"},
    {"code": "600519", "date": "2024-01-11", "updated_at": "2024-01-12 08:00:00"},
    {"code": "000858", "date": "2024-01-15", "updated_at": "2024-01-15 15:05:00"},
]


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


def _snapshot(engine, coll):
    with mock.patch("backend.engine.bar_store._coll", return_value=coll):
        return engine._data_snapshot()


class DataSnapshotTest(unittest.TestCase):
    def setUp(self):
        # 模块级负缓存（无库时置 True）会串到别的用例，逐例复位。
        import backend.engine.backtest as bt
        self.bt = bt
        self._patcher = mock.patch.object(bt, "_snapshot_db_missing", False)
        self._patcher.start()
        self.addCleanup(self._patcher.stop)

    def test_snapshot_records_windowed_latest_update_and_docs(self):
        snap = _snapshot(_engine(), _FakeColl(docs=_WINDOW_DOCS))
        # 最新的写入时间只来自窗口内那三行（2024-01-15 15:05:00 是窗口内最大）。
        self.assertEqual(snap["max_updated_at"], "2024-01-15 15:05:00")
        self.assertEqual(snap["docs"], 3)
        self.assertEqual(snap["codes"], 3)

    def test_snapshot_filters_both_queries_by_date_window(self):
        coll = _FakeColl(docs=_WINDOW_DOCS)
        _snapshot(_engine(), coll)
        expected = {
            "code": {"$in": ["600519", "000858", "510300"]},
            "date": {"$gte": "2024-01-01", "$lte": "2024-02-01"},
        }
        # find_one 与 count_documents 必须是同一份 match，否则 max 与计数会不同源。
        self.assertEqual(coll.find_calls, [(expected, [("updated_at", -1)])])
        self.assertEqual(coll.count_filters, [expected])

    def test_snapshot_window_and_scope_echo_config(self):
        snap = _snapshot(_engine(start_date="2023-06-01", end_date="2023-06-30"),
                         _FakeColl(docs=_WINDOW_DOCS))
        self.assertEqual(snap["window"], {"start": "2023-06-01", "end": "2023-06-30"})
        self.assertEqual(snap["scope"], "window")
        # 旧三键保留，新两键只是追加：前端/脚本按旧键读不会缺键。
        self.assertEqual(set(snap),
                         {"max_updated_at", "docs", "codes", "window", "scope"})

    def test_out_of_window_write_does_not_change_snapshot(self):
        coll = _FakeColl(docs=_WINDOW_DOCS)
        before = _snapshot(_engine(), coll)
        # 模拟 2026-11-05 16:11 那次定时任务：刷新窗口外（2024-02-05）的日线，
        # updated_at 比窗口内任何一行都新。
        coll.docs.append({"code": "600519", "date": "2024-02-05",
                          "updated_at": "2026-11-05 16:11:12"})
        after = _snapshot(_engine(), coll)
        self.assertEqual(after, before)
        self.assertEqual(after["max_updated_at"], "2024-01-15 15:05:00")
        self.assertEqual(after["docs"], 3)
        # 对照：旧的「全历史」查询确实会被这次窗口外写入污染 —— 这正是改窗口的理由。
        unwanted = coll.find_one(
            {"code": {"$in": ["600519", "000858", "510300"]}},
            {"updated_at": 1},
            sort=[("updated_at", -1)],
        )
        self.assertEqual(unwanted["updated_at"], "2026-11-05 16:11:12")

    def test_in_window_write_does_change_snapshot(self):
        # 窗口内的重写仍然会改变快照：窗口化不是把版本冻结，而是把统计口径收窄。
        coll = _FakeColl(docs=_WINDOW_DOCS)
        before = _snapshot(_engine(), coll)
        coll.docs.append({"code": "000858", "date": "2024-01-20",
                          "updated_at": "2026-11-05 16:11:12"})
        after = _snapshot(_engine(), coll)
        self.assertEqual(after["max_updated_at"], "2026-11-05 16:11:12")
        self.assertEqual(after["docs"], before["docs"] + 1)
        self.assertEqual(after["window"], before["window"])

    def test_snapshot_empty_window_has_no_updated_at(self):
        coll = _FakeColl(docs=[
            {"code": "600519", "date": "2023-12-01",
             "updated_at": "2023-12-01 15:05:00"},
        ])
        snap = _snapshot(_engine(), coll)
        self.assertIsNone(snap["max_updated_at"])
        self.assertEqual(snap["docs"], 0)
        self.assertEqual(snap["scope"], "window")

    def test_snapshot_is_cached_per_engine(self):
        coll = _FakeColl(docs=_WINDOW_DOCS)
        engine = _engine()
        with mock.patch("backend.engine.bar_store._coll", return_value=coll):
            engine._data_snapshot()
            engine._data_snapshot()
        self.assertEqual(len(coll.find_calls), 1)
        self.assertEqual(len(coll.count_filters), 1)

    def test_snapshot_none_when_collection_unavailable(self):
        # 这里不能用 _snapshot() 助手：它内部会再 patch 一次 _coll，把外层替身遮住。
        coll_mock = mock.Mock(return_value=None)
        with mock.patch("backend.engine.bar_store._coll", coll_mock):
            self.assertIsNone(_engine()._data_snapshot())
            # 负缓存语义不变：库不可用只记一次，后续引擎不再等 5s 超时。
            self.assertTrue(self.bt._snapshot_db_missing)
            self.assertIsNone(_engine()._data_snapshot())
        self.assertEqual(coll_mock.call_count, 1)

    def test_snapshot_swallows_database_errors(self):
        coll = _FakeColl(fail=RuntimeError("mongo down"))
        self.assertIsNone(_snapshot(_engine(), coll))
        # 查询出错不写负缓存（库可能只是这一下抽风），下次回测还要试。
        self.assertFalse(self.bt._snapshot_db_missing)

    def test_snapshot_swallows_count_errors(self):
        coll = _FakeColl(docs=_WINDOW_DOCS, fail_count=RuntimeError("count failed"))
        self.assertIsNone(_snapshot(_engine(), coll))
        # find_one 已经成功、count 才出错：整份快照仍退化为 None，不半残。
        self.assertFalse(self.bt._snapshot_db_missing)

    def test_snapshot_empty_universe_is_zero_snapshot_without_query(self):
        # 空池时 `$in: []` 一定匹配不到文档：直接给全零结构（而不是 None），
        # 也不该为了一个必然为空的查询去碰库。
        coll_mock = mock.Mock()
        with mock.patch("backend.engine.bar_store._coll", coll_mock):
            snap = _engine(universe=[])._data_snapshot()
        self.assertEqual(snap, {
            "max_updated_at": None,
            "docs": 0,
            "codes": 0,
            "window": {"start": "2024-01-01", "end": "2024-02-01"},
            "scope": "window",
        })
        self.assertFalse(coll_mock.called)

    def test_metrics_carry_snapshot_without_breaking_existing_keys(self):
        result = _snapshot_result_metrics(_FakeColl(docs=_WINDOW_DOCS))
        snap = result["metrics"]["data_snapshot"]
        self.assertEqual(snap["docs"], 3)
        self.assertEqual(snap["codes"], 3)
        self.assertEqual(snap["window"], {"start": "2024-01-01", "end": "2024-02-01"})
        self.assertEqual(snap["scope"], "window")
        # 快照只挂在 metrics["data_snapshot"] 里，不加顶层键；错误结果也带快照。
        self.assertEqual(result["status"], "error")
        self.assertIn("skipped_no_data", result["metrics"])

    def test_snapshot_absent_when_db_missing_still_returns_result(self):
        with mock.patch("backend.engine.bar_store._coll", return_value=None):
            result = _engine()._build_result("error", "boom")
        self.assertIsNone(result["metrics"]["data_snapshot"])
        self.assertIn("skipped_no_data", result["metrics"])


def _snapshot_result_metrics(coll):
    with mock.patch("backend.engine.bar_store._coll", return_value=coll):
        return _engine()._build_result("error", "boom")


if __name__ == "__main__":
    unittest.main()
