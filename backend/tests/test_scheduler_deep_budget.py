# -*- coding: utf-8 -*-
"""盘前深度分析的日预算闸门（backend/scheduler.py）。

背景：一次深度分析实测 111k token / 350s，deep_analyze_limit=5 时一轮盘前
约 55 万 token，此前没有任何上限。这里钉住三件事：

1. ``_deep_spend_today`` 只统计**今天（上海自然日）**的 deep_signal 文档；
2. Mongo 不可用/查询报错时**放行并标 unavailable**，不能因为读不到账
   就把深度分析全关掉；
3. ``_reserve_deep_slot`` 在判定通过时预扣一次额度（并发下也不会集体越线）。
"""
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from backend import scheduler

BEIJING = timezone(timedelta(hours=8))


class _FakeCollection:
    def __init__(self, docs=None, error=None):
        self.docs = list(docs or [])
        self.error = error
        self.calls = []

    def find(self, query, projection=None):
        self.calls.append((query, projection))
        if self.error is not None:
            raise self.error
        return list(self.docs)


class _FakeDB:
    def __init__(self, collection):
        self.collection = collection
        self.requested = []

    def __getitem__(self, name):
        self.requested.append(name)
        return self.collection


class BeijingDayStartTest(unittest.TestCase):
    def test_is_today_midnight_beijing(self):
        stamp = scheduler._beijing_day_start_utc_iso()
        parsed = datetime.fromisoformat(stamp)
        self.assertIsNotNone(parsed.tzinfo)
        local = parsed.astimezone(BEIJING)
        now = datetime.now(BEIJING)
        self.assertEqual(local.hour, 0)
        self.assertEqual(local.minute, 0)
        self.assertEqual(local.second, 0)
        self.assertEqual(local.microsecond, 0)
        self.assertEqual(local.date(), now.date())


class CollectionNameTest(unittest.TestCase):
    def test_matches_llm_usage_collection(self):
        from backend.engine import llm_usage

        self.assertEqual(scheduler.deep_budget_collection(), llm_usage.COLL)


class SpendTodayTest(unittest.TestCase):
    def _run(self, db):
        with mock.patch("backend.db.get_db", return_value=db):
            return scheduler._deep_spend_today()

    def test_sums_todays_deep_docs(self):
        col = _FakeCollection([
            {"prompt_tokens": 100, "completion_tokens": 10, "ok": True},
            {"prompt_tokens": 50, "completion_tokens": 5, "ok": False},
        ])
        spend = self._run(_FakeDB(col))
        self.assertEqual(spend["tokens"], 165)
        self.assertEqual(spend["calls"], 2)
        self.assertEqual(spend["failed"], 1)
        self.assertFalse(spend["unavailable"])

    def test_query_is_scoped_to_deep_signal_since_midnight(self):
        col = _FakeCollection([])
        self._run(_FakeDB(col))
        query, _projection = col.calls[0]
        self.assertEqual(query["scene"], "deep_signal")
        self.assertIn("$gte", query["created_at"])

    def test_missing_db_fails_open(self):
        spend = self._run(None)
        self.assertTrue(spend["unavailable"])
        self.assertEqual(spend["tokens"], 0)

    def test_query_error_fails_open(self):
        spend = self._run(_FakeDB(_FakeCollection(error=RuntimeError("mongo down"))))
        self.assertTrue(spend["unavailable"])
        self.assertEqual(spend["calls"], 0)


class ReserveSlotTest(unittest.TestCase):
    def test_allows_and_reserves(self):
        spend = {"tokens": 0, "calls": 0}
        limits = {"token_limit": 500000, "call_limit": 5}
        verdict = scheduler._reserve_deep_slot(limits, spend, 120000)
        self.assertTrue(verdict["allow"])
        self.assertEqual(spend["calls"], 1)
        self.assertEqual(spend["tokens"], 120000)

    def test_denies_when_exhausted_without_reserving(self):
        spend = {"tokens": 500000, "calls": 1}
        limits = {"token_limit": 500000, "call_limit": 0}
        verdict = scheduler._reserve_deep_slot(limits, spend, 120000)
        self.assertFalse(verdict["allow"])
        self.assertEqual(verdict["reason"], "token_budget_exhausted")
        self.assertEqual(spend["calls"], 1)
        self.assertEqual(spend["tokens"], 500000)

    def test_unlimited_limits_always_allow(self):
        spend = {"tokens": 0, "calls": 0}
        verdict = scheduler._reserve_deep_slot({"token_limit": 0, "call_limit": 0},
                                               spend, 120000)
        self.assertTrue(verdict["allow"])

    def test_dirty_spend_does_not_raise(self):
        spend = {"tokens": "bad", "calls": None}
        verdict = scheduler._reserve_deep_slot({"token_limit": 0, "call_limit": 0},
                                               spend, 120000)
        self.assertTrue(verdict["allow"])

    def test_denies_when_reservation_would_overshoot(self):
        # 限额 300k、已用 240k：再预留 120k 会到 360k，必须拒（而不是放行后越线）。
        spend = {"tokens": 240000, "calls": 2}
        limits = {"token_limit": 300000, "call_limit": 0}
        verdict = scheduler._reserve_deep_slot(limits, spend, 120000)
        self.assertFalse(verdict["allow"])
        self.assertEqual(verdict["reason"], "insufficient_headroom")
        self.assertEqual(verdict["tokens_left"], 60000)
        self.assertEqual(spend["tokens"], 240000)   # 拒绝时不预扣

    def test_exact_fit_is_allowed_then_exhausted(self):
        spend = {"tokens": 480000, "calls": 4}
        limits = {"token_limit": 600000, "call_limit": 0}
        verdict = scheduler._reserve_deep_slot(limits, spend, 120000)
        self.assertTrue(verdict["allow"])
        self.assertEqual(spend["tokens"], 600000)
        nxt = scheduler._reserve_deep_slot(limits, spend, 120000)
        self.assertFalse(nxt["allow"])
        self.assertIn(nxt["reason"], ("insufficient_headroom",
                                      "token_budget_exhausted"))


if __name__ == "__main__":
    unittest.main()
