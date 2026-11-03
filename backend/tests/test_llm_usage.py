"""``backend.engine.llm_usage`` 单测：token 估算、入库字段、异常吞噬、聚合兜底。

全部使用假的 Mongo 对象，不连真实数据库。

跑法：``python -m unittest backend.tests.test_llm_usage -v``
"""
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from backend.engine import llm_usage


class _FakeCollection:
    """只实现 record/summarize 用到的两个方法。"""

    def __init__(self, aggregate_rows=None):
        self.docs: list[dict] = []
        self.pipelines: list[list] = []
        self.aggregate_rows = aggregate_rows or []

    def insert_one(self, doc):
        self.docs.append(doc)
        return type("InsertResult", (), {"inserted_id": "fake-id"})()

    def aggregate(self, pipeline):
        self.pipelines.append(pipeline)
        return list(self.aggregate_rows)


class _FakeDB:
    def __init__(self, collection):
        self.collection = collection
        self.requested: list[str] = []

    def __getitem__(self, name):
        self.requested.append(name)
        return self.collection


class EstimateTokensTest(unittest.TestCase):
    def test_zero_chars_is_zero_tokens(self):
        self.assertEqual(llm_usage.estimate_tokens(0), 0)

    def test_160_chars_is_100_tokens(self):
        # 1.6 字符/token 的经验值：160 / 1.6 = 100
        self.assertEqual(llm_usage.estimate_tokens(160), 100)

    def test_one_char_rounds_up_to_one_token(self):
        self.assertEqual(llm_usage.estimate_tokens(1), 1)

    def test_never_returns_negative(self):
        self.assertEqual(llm_usage.estimate_tokens(-10), 0)


class RecordTest(unittest.TestCase):
    def _record_with(self, collection, **overrides):
        db = _FakeDB(collection)
        kwargs = dict(model="deepseek-chat", provider="opencode",
                      scene="quick_analysis", latency_ms=1234,
                      prompt_chars=160, completion_chars=32)
        kwargs.update(overrides)
        with patch("backend.engine.llm_usage.get_db", return_value=db):
            llm_usage.record(**kwargs)
        self.assertEqual(db.requested, [llm_usage.COLL],
                         "必须写入 token_usage 集合")
        self.assertEqual(len(collection.docs), 1)
        return collection.docs[0]

    def test_writes_all_required_fields(self):
        doc = self._record_with(_FakeCollection())
        required = {
            "model", "provider", "scene", "latency_ms", "prompt_chars",
            "completion_chars", "prompt_tokens", "completion_tokens",
            "total_tokens", "ok", "error", "created_at",
        }
        self.assertEqual(required - set(doc), set(), "缺少计量字段")
        self.assertEqual(doc["model"], "deepseek-chat")
        self.assertEqual(doc["provider"], "opencode")
        self.assertEqual(doc["scene"], "quick_analysis")
        self.assertEqual(doc["latency_ms"], 1234)
        self.assertEqual(doc["prompt_chars"], 160)
        self.assertEqual(doc["completion_chars"], 32)
        self.assertEqual(doc["prompt_tokens"], 100)
        self.assertEqual(doc["completion_tokens"], 20)
        self.assertEqual(doc["total_tokens"], 120)
        self.assertTrue(doc["ok"])
        self.assertIsNone(doc["error"])

    def test_created_at_is_utc_iso_string(self):
        doc = self._record_with(_FakeCollection())
        self.assertIsInstance(doc["created_at"], str)
        parsed = datetime.fromisoformat(doc["created_at"])
        self.assertEqual(parsed.utcoffset(), timedelta(0),
                         "created_at 必须带 UTC 时区")

    def test_failure_is_recorded_with_error(self):
        doc = self._record_with(_FakeCollection(), ok=False,
                                error="APITimeoutError: timeout")
        self.assertFalse(doc["ok"])
        self.assertEqual(doc["error"], "APITimeoutError: timeout")
        self.assertEqual(doc["completion_tokens"], 20)  # 字段齐全，便于排查

    def test_get_db_exception_is_swallowed(self):
        # 计量是旁路能力：Mongo 挂了也绝不能把主流程搞挂
        with patch("backend.engine.llm_usage.get_db",
                   side_effect=RuntimeError("mongo down")):
            llm_usage.record("m", "p", "s", 1, 10, 2)  # 不抛即通过

    def test_get_db_none_is_swallowed(self):
        with patch("backend.engine.llm_usage.get_db", return_value=None):
            llm_usage.record("m", "p", "s", 1, 10, 2)

    def test_extra_does_not_override_reserved_fields(self):
        doc = self._record_with(
            _FakeCollection(),
            extra={
                "model": "hacked-model",
                "provider": "hacked-provider",
                "scene": "hacked-scene",
                "prompt_tokens": 9999,
                "total_tokens": 9999,
                "created_at": "1970-01-01T00:00:00.000+00:00",
                "note": "keep-me",       # 非保留字段应保留
                "empty": None,           # 空值应丢弃
                "blank": "   ",          # 空字符串应丢弃
            },
        )
        self.assertEqual(doc["model"], "deepseek-chat")
        self.assertEqual(doc["provider"], "opencode")
        self.assertEqual(doc["scene"], "quick_analysis")
        self.assertEqual(doc["prompt_tokens"], 100)
        self.assertEqual(doc["total_tokens"], 120)
        self.assertNotEqual(doc["created_at"],
                            "1970-01-01T00:00:00.000+00:00")
        self.assertEqual(doc["note"], "keep-me")
        self.assertNotIn("empty", doc)
        self.assertNotIn("blank", doc)


class SummarizeTest(unittest.TestCase):
    def test_db_exception_returns_error_dict(self):
        with patch("backend.engine.llm_usage.get_db",
                   side_effect=RuntimeError("mongo down")):
            result = llm_usage.summarize(days=3)
        self.assertEqual(result["rows"], [])
        self.assertEqual(result["total"], {})
        self.assertEqual(result["days"], 3)
        self.assertIn("error", result)
        self.assertIn("mongo down", result["error"])

    def test_db_none_returns_error_dict(self):
        with patch("backend.engine.llm_usage.get_db", return_value=None):
            result = llm_usage.summarize()
        self.assertEqual(result["rows"], [])
        self.assertEqual(result["total"], {})
        self.assertEqual(result["days"], 7)
        self.assertIn("error", result)

    def test_aggregates_rows_and_total(self):
        rows = [
            {"_id": {"model": "m1", "scene": "quick"},
             "n": 3, "prompt_tokens": 300, "completion_tokens": 60,
             "total_tokens": 360, "latency_sum": 1500,
             "avg_latency_ms": 500.0, "ok_count": 2},
            {"_id": {"model": "m2", "scene": "deep"},
             "n": 1, "prompt_tokens": 1000, "completion_tokens": 200,
             "total_tokens": 1200, "latency_sum": 4000,
             "avg_latency_ms": 4000.0, "ok_count": 1},
        ]
        collection = _FakeCollection(aggregate_rows=rows)
        db = _FakeDB(collection)
        with patch("backend.engine.llm_usage.get_db", return_value=db):
            result = llm_usage.summarize(days=5)

        self.assertEqual(result["days"], 5)
        self.assertNotIn("error", result)
        self.assertEqual(len(result["rows"]), 2)

        first = result["rows"][0]
        self.assertEqual(
            (first["model"], first["scene"], first["n"],
             first["prompt_tokens"], first["completion_tokens"],
             first["total_tokens"], first["avg_latency_ms"], first["ok_rate"]),
            ("m1", "quick", 3, 300, 60, 360, 500.0, 0.6667),
        )

        total = result["total"]
        self.assertEqual(total["n"], 4)
        self.assertEqual(total["prompt_tokens"], 1300)
        self.assertEqual(total["completion_tokens"], 260)
        self.assertEqual(total["total_tokens"], 1560)
        self.assertEqual(total["avg_latency_ms"], 1375.0)  # (1500+4000)/4
        self.assertEqual(total["ok_rate"], 0.75)

        # 聚合管道必须按时间窗过滤，并按 model+scene 分组
        pipeline = collection.pipelines[0]
        self.assertIn("$gte", pipeline[0]["$match"]["created_at"])
        self.assertEqual(pipeline[1]["$group"]["_id"],
                         {"model": "$model", "scene": "$scene"})


if __name__ == "__main__":
    unittest.main()
