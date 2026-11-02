"""落库快照缺分块/过期时必须现算，不能让看板拿旧口径冒充。"""
import unittest
from unittest import mock

from backend.engine import signal_review


class _FakeColl:
    def __init__(self, doc):
        self.doc = doc
        self.written = []

    def find_one(self, *a, **kw):
        return self.doc

    def update_one(self, *a, **kw):
        self.written.append(kw)


class _FakeDB:
    def __init__(self, doc):
        self.coll = _FakeColl(doc)

    def __getitem__(self, name):
        return self.coll


def _run(doc):
    db = _FakeDB(doc)
    fresh = {"available": True, "recomputed": True}
    with mock.patch("backend.db.get_db", return_value=db), \
            mock.patch.object(signal_review, "review", return_value=fresh) as rev:
        out = signal_review.latest()
    return out, rev, db


class LatestSnapshotGuardTest(unittest.TestCase):
    def test_missing_by_regime_triggers_recompute(self):
        out, rev, _ = _run({"available": True, "execution": {},
                            "by_type": {}})
        rev.assert_called_once()
        self.assertTrue(out.get("recomputed"))

    def test_missing_execution_triggers_recompute(self):
        out, rev, _ = _run({"available": True, "by_regime": {},
                            "by_type": {}})
        rev.assert_called_once()

    def test_missing_by_type_triggers_recompute(self):
        # 2026-10-26 才加的类型分桶：旧快照没有它，读回来必须现算，
        # 否则看板会把「不分类型」的旧命中率当成新口径。
        out, rev, _ = _run({"available": True, "execution": {},
                            "by_regime": {}})
        rev.assert_called_once()

    def test_missing_blocked_triggers_recompute(self):
        # 风控拦截复盘是同日加的第四块：旧快照没有它，同样要现算。
        out, rev, _ = _run({"available": True, "execution": {},
                            "by_regime": {}, "by_type": {}})
        rev.assert_called_once()

    def test_missing_lessons_triggers_recompute(self):
        # 「几句结论」是同日加的第五块：缺它说明快照是旧代码算的，得现算。
        out, rev, _ = _run({"available": True, "execution": {},
                            "by_regime": {}, "by_type": {}, "blocked": {}})
        rev.assert_called_once()

    def test_old_schema_version_triggers_recompute(self):
        # 分块都在、也没过期，但口径版本旧：skipped 还没拆成 pending/missing，
        # 那时候的结论会把「信号发得太近」说成「K 线缺失」。
        doc = {"available": True, "execution": {}, "by_regime": {},
               "by_type": {}, "blocked": {}, "lessons": [], "schema_version": 1,
               "generated_at": "2999-01-01T00:00:00+08:00"}
        out, rev, _ = _run(doc)
        rev.assert_called_once()
        self.assertTrue(out.get("recomputed"))

    def test_complete_fresh_doc_is_returned_as_is(self):
        doc = {"available": True, "execution": {}, "by_regime": {},
               "by_type": {}, "blocked": {}, "lessons": [], "schema_version": 2,
               "generated_at": "2999-01-01T00:00:00+08:00"}
        out, rev, _ = _run(doc)
        rev.assert_not_called()
        self.assertNotIn("recomputed", out)

    def test_expired_doc_triggers_recompute(self):
        doc = {"available": True, "execution": {}, "by_regime": {},
               "by_type": {}, "blocked": {}, "lessons": [], "schema_version": 2,
               "generated_at": "2020-01-01T00:00:00+08:00"}
        out, rev, _ = _run(doc)
        rev.assert_called_once()

    def test_computed_at_is_honoured_for_expiry(self):
        # 生产落库的键名是 computed_at（review 写入时用它），不是 generated_at：
        # 只认后者会让旧快照永远判不出过期，16:20 那次失败时页面一直显示旧结论。
        doc = {"available": True, "execution": {}, "by_regime": {},
               "by_type": {}, "blocked": {}, "lessons": [], "schema_version": 2,
               "computed_at": "2020-01-01T00:00:00+08:00"}
        out, rev, _ = _run(doc)
        rev.assert_called_once()

    def test_fresh_computed_at_is_returned_as_is(self):
        doc = {"available": True, "execution": {}, "by_regime": {},
               "by_type": {}, "blocked": {}, "lessons": [], "schema_version": 2,
               "computed_at": "2999-01-01T00:00:00+08:00"}
        out, rev, _ = _run(doc)
        rev.assert_not_called()

    def test_unparsable_timestamp_is_treated_as_fresh(self):
        doc = {"available": True, "execution": {}, "by_regime": {},
               "by_type": {}, "blocked": {}, "lessons": [], "schema_version": 2,
               "generated_at": "not-a-date"}
        _, rev, _ = _run(doc)
        rev.assert_not_called()

    def test_no_doc_returns_unavailable(self):
        out, rev, _ = _run(None)
        self.assertFalse(out.get("available"))
        rev.assert_not_called()

    def test_unavailable_doc_is_not_recomputed(self):
        out, rev, _ = _run({"available": False})
        rev.assert_not_called()
        self.assertFalse(out.get("available"))


if __name__ == "__main__":
    unittest.main()
