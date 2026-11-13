"""`backend.engine.score_cache` 的单元测试（全部用假集合，不连 Mongo）。

这层的契约只有三条，测试就围着它们转：
1. 关闭时任何方法都不该碰库（`_coll` 一次都不调）；
2. 打开时 `prefetch → get` 命中，未命中返回 None 且只计一次 miss；
3. `put` 排队、`flush` 一次 bulk 写，写失败只加 error 不抛。
"""

import unittest
from unittest import mock

from backend.engine import score_cache as sc


class FakeCollection:
    """够用的假集合：find 返回预置文档，bulk_write 记录 ops。"""

    def __init__(self, docs=None):
        self.docs = list(docs or [])
        self.ops = []
        self.indexes = []
        self.find_calls = []
        self.fail_write = False

    def create_index(self, keys, unique=False):
        self.indexes.append((tuple(keys), unique))

    def find(self, query, projection=None):
        self.find_calls.append(query)
        namespace = query.get("namespace")
        date = query.get("date")
        codes = set((query.get("code") or {}).get("$in") or [])
        out = []
        for doc in self.docs:
            if doc.get("namespace") != namespace or doc.get("date") != date:
                continue
            if codes and doc.get("code") not in codes:
                continue
            out.append({"code": doc["code"], "payload": doc.get("payload")})
        return out

    def bulk_write(self, ops, ordered=False):
        if self.fail_write:
            raise RuntimeError("写挂了")
        self.ops.extend(ops)
        return mock.Mock(upserted_count=len(ops), modified_count=0)


def _payload(score=0.7):
    return {
        "score": score,
        "evaluable": True,
        "data_gap": None,
        "coverage": 1.0,
        "signals": [{"name": "布林线均值回归", "vote": 1}],
        "summary": "给人看的，不该进库",
        "model_extensions": ["x"],
    }


class DisabledByDefaultTest(unittest.TestCase):
    def test_disabled_does_nothing(self):
        coll = FakeCollection()
        cache = sc.ScoreCache(enabled=False, namespace="ns", collection=coll)
        self.assertEqual(cache.prefetch("2024-01-02", ["600000"]), 0)
        self.assertIsNone(cache.get("600000", "2024-01-02"))
        cache.put("600000", "2024-01-02", _payload())
        self.assertEqual(cache.flush(), 0)
        self.assertEqual(coll.find_calls, [])
        self.assertEqual(coll.ops, [])
        self.assertEqual(cache.metrics(), {})

    def test_state_is_disabled(self):
        self.assertEqual(sc.ScoreCache(enabled=False).state, "disabled")


class PrefetchAndGetTest(unittest.TestCase):
    def test_prefetch_fills_memo_and_get_returns_copy(self):
        coll = FakeCollection([{"namespace": "ns", "date": "2024-01-02",
                                "code": "600000", "payload": _payload(0.81)}])
        cache = sc.ScoreCache(enabled=True, namespace="ns", collection=coll)
        self.assertEqual(cache.prefetch("2024-01-02", ["600000", "000001"]), 1)
        first = cache.get("600000", "2024-01-02")
        self.assertEqual(first["score"], 0.81)
        self.assertEqual(cache.hits, 1)
        # 调用方就地改结果，不能污染下一次命中
        first["score"] = 0.0
        first["signals"].append({"name": "污染", "vote": 9})
        second = cache.get("600000", "2024-01-02")
        self.assertEqual(second["score"], 0.81)
        self.assertEqual(len(second["signals"]), 1)

    def test_miss_counts_once(self):
        coll = FakeCollection()
        cache = sc.ScoreCache(enabled=True, namespace="ns", collection=coll)
        cache.prefetch("2024-01-02", ["600000"])
        self.assertIsNone(cache.get("600000", "2024-01-02"))
        self.assertEqual(cache.misses, 1)
        self.assertEqual(cache.hits, 0)

    def test_get_for_other_date_is_ignored(self):
        coll = FakeCollection([{"namespace": "ns", "date": "2024-01-02",
                                "code": "600000", "payload": _payload(0.9)}])
        cache = sc.ScoreCache(enabled=True, namespace="ns", collection=coll)
        cache.prefetch("2024-01-02", ["600000"])
        # 没为先取数的日期，memo 属于 01-02：01-03 的 get 不能命中
        self.assertIsNone(cache.get("600000", "2024-01-03"))

    def test_codes_are_normalised(self):
        coll = FakeCollection([{"namespace": "ns", "date": "2024-01-02",
                                "code": "600000", "payload": _payload(0.66)}])
        cache = sc.ScoreCache(enabled=True, namespace="ns", collection=coll)
        cache.prefetch("2024-01-02", ["600000.SH"])
        self.assertEqual(cache.get("600000.SH", "2024-01-02")["score"], 0.66)

    def test_prefetch_query_uses_namespace_and_date(self):
        coll = FakeCollection()
        cache = sc.ScoreCache(enabled=True, namespace="daily_bars_frozen:abc",
                              collection=coll)
        cache.prefetch("2024-01-02", ["600000"])
        query = coll.find_calls[0]
        self.assertEqual(query["namespace"], "daily_bars_frozen:abc")
        self.assertEqual(query["date"], "2024-01-02")
        self.assertEqual(query["code"], {"$in": ["600000"]})


class PutAndFlushTest(unittest.TestCase):
    def test_put_queues_then_flush_writes(self):
        coll = FakeCollection()
        cache = sc.ScoreCache(enabled=True, namespace="ns", collection=coll,
                              batch_size=10)
        cache.put("600000", "2024-01-02", _payload())
        self.assertEqual(coll.ops, [])
        self.assertEqual(cache.flush(), 1)
        self.assertEqual(cache.writes, 1)
        self.assertEqual(len(coll.ops), 1)

    def test_batch_size_triggers_auto_flush(self):
        coll = FakeCollection()
        cache = sc.ScoreCache(enabled=True, namespace="ns", collection=coll,
                              batch_size=2)
        cache.put("600000", "2024-01-02", _payload())
        cache.put("000001", "2024-01-02", _payload())
        self.assertEqual(len(coll.ops), 2)
        self.assertEqual(cache._pending, [])

    def test_unevaluable_results_are_cached_too(self):
        """缺数据的格子也要存：重算会走联网回补，一个段能省几分钟。"""
        coll = FakeCollection()
        cache = sc.ScoreCache(enabled=True, namespace="ns", collection=coll)
        cache.put("600000", "2024-01-02",
                  {"score": 0.5, "evaluable": False, "data_gap": "bars"})
        self.assertEqual(cache.flush(), 1)
        payload = coll.ops[0]._doc["$set"]["payload"]
        self.assertIs(payload["evaluable"], False)
        self.assertEqual(payload["data_gap"], "bars")

    def test_slim_payload_drops_display_fields(self):
        payload = sc.slim_result(_payload())
        self.assertNotIn("summary", payload)
        self.assertNotIn("model_extensions", payload)
        self.assertEqual(payload["score"], 0.7)

    def test_write_failure_only_counts_error(self):
        coll = FakeCollection()
        coll.fail_write = True
        cache = sc.ScoreCache(enabled=True, namespace="ns", collection=coll)
        cache.put("600000", "2024-01-02", _payload())
        with self.assertLogs("backend.engine.score_cache", level="WARNING"):
            self.assertEqual(cache.flush(), 0)   # 失败不返回「写了 0 条」以外的异常
        self.assertEqual(cache.errors, 1)
        self.assertEqual(cache.writes, 0)
        self.assertEqual(cache._pending, [])


class NamespaceTest(unittest.TestCase):
    def test_default_namespace_mentions_collection_and_weights(self):
        with mock.patch("backend.engine.bar_store.COLL", "daily_bars_frozen", create=True):
            name = sc.default_namespace()
        self.assertTrue(name.startswith("daily_bars_frozen:"), name)
        self.assertTrue(name.split(":", 1)[1])

    def test_weight_signature_is_stable(self):
        self.assertEqual(sc.weight_signature(), sc.weight_signature())


class MetricsTest(unittest.TestCase):
    def test_metrics_shape_when_enabled(self):
        cache = sc.ScoreCache(enabled=True, namespace="ns", collection=FakeCollection())
        metrics = cache.metrics()
        self.assertTrue(metrics["enabled"])
        self.assertEqual(metrics["namespace"], "ns")
        for key in ("hits", "misses", "writes", "errors"):
            self.assertIn(key, metrics)

    def test_unavailable_database_disables_silently(self):
        def boom():
            raise RuntimeError("没有库")

        cache = sc.ScoreCache(enabled=True, namespace="ns", db_factory=boom)
        with self.assertLogs("backend.engine.score_cache", level="WARNING"):
            self.assertEqual(cache.prefetch("2024-01-02", ["600000"]), 0)
        self.assertEqual(cache.state, "failed")
        self.assertIsNone(cache.get("600000", "2024-01-02"))


if __name__ == "__main__":
    unittest.main()
