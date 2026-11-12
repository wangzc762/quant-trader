"""``backend.engine.llm_usage`` 单测：token 估算、入库字段、异常吞噬、聚合兜底。

全部使用假的 Mongo 对象，不连真实数据库。

跑法：``python -m unittest backend.tests.test_llm_usage -v``
"""
import inspect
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


class LlmUsageSummarizeTest(unittest.TestCase):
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


class UsageAndStagesTest(unittest.TestCase):
    """``record()`` 新增的 provider 用量归一与深度分析三段耗时。"""

    def _doc(self, **overrides):
        collection = _FakeCollection()
        db = _FakeDB(collection)
        kwargs = dict(model="deepseek-chat", provider="opencode",
                      scene="deep_signal", latency_ms=1234,
                      prompt_chars=160, completion_chars=32)
        kwargs.update(overrides)
        with patch("backend.engine.llm_usage.get_db", return_value=db):
            llm_usage.record(**kwargs)
        self.assertEqual(len(collection.docs), 1)
        return collection.docs[0]

    # ── provider 用量归一 ──────────────────────────────────────
    def test_prompt_completion_usage_wins_and_marks_provider(self):
        doc = self._doc(usage={"prompt_tokens": 700,
                               "completion_tokens": 90,
                               "total_tokens": 790})
        self.assertEqual(doc["prompt_tokens"], 700)   # 不是字符估算的 100
        self.assertEqual(doc["completion_tokens"], 90)
        self.assertEqual(doc["total_tokens"], 790)
        self.assertEqual(doc["token_source"], "provider")

    def test_input_output_usage_keys_are_normalized(self):
        doc = self._doc(usage={"input_tokens": 1234, "output_tokens": 56})
        self.assertEqual(doc["prompt_tokens"], 1234)
        self.assertEqual(doc["completion_tokens"], 56)
        self.assertEqual(doc["total_tokens"], 1290)
        self.assertEqual(doc["token_source"], "provider")
        # 原始键名不能漏进文档，报表只认归一后的字段。
        self.assertNotIn("input_tokens", doc)
        self.assertNotIn("output_tokens", doc)

    def test_partial_usage_falls_back_to_estimate(self):
        # 只有 prompt 是真值：completion 用字符估算兜底，但整条不能标 provider
        doc = self._doc(usage={"prompt_tokens": 700})
        self.assertEqual(doc["prompt_tokens"], 700)
        self.assertEqual(doc["completion_tokens"], 20)  # estimate_tokens(32)
        self.assertEqual(doc["token_source"], "estimate")

    def test_unusable_usage_values_fall_back_to_estimate(self):
        doc = self._doc(usage={"prompt_tokens": "n/a",
                               "completion_tokens": -5})
        self.assertEqual(doc["prompt_tokens"], 100)
        self.assertEqual(doc["completion_tokens"], 20)
        self.assertEqual(doc["token_source"], "estimate")

    def test_zero_provider_tokens_are_kept(self):
        # 0 是合法用量（比如空输出），不能被当成「没拿到」而回退估算
        doc = self._doc(usage={"prompt_tokens": 0, "completion_tokens": 0})
        self.assertEqual(doc["prompt_tokens"], 0)
        self.assertEqual(doc["completion_tokens"], 0)
        self.assertEqual(doc["token_source"], "provider")

    def test_missing_usage_with_stages_still_marks_estimate(self):
        # 深度分析：传了 stages 就表示主动核对过来源，拿不到真值要明确标 estimate
        doc = self._doc(stages={"data_ms": 10})
        self.assertEqual(doc["token_source"], "estimate")
        self.assertEqual(doc["prompt_tokens"], 100)

    def test_legacy_call_writes_no_new_fields(self):
        # 不传 usage/stages 的旧调用：文档结构与本次改动前一致
        doc = self._doc()
        for key in ("token_source", "stages", "usage",
                    "input_tokens", "output_tokens"):
            self.assertNotIn(key, doc)
        self.assertEqual(doc["prompt_tokens"], 100)
        self.assertEqual(doc["total_tokens"], 120)

    # ── stages 过滤 / 截断 / 负数 ─────────────────────────────
    def test_stages_filter_truncate_and_clamp(self):
        doc = self._doc(stages={"data_ms": 12.9, "agents_ms": -5,
                                "signal_ms": 7, "bogus": 999})
        self.assertEqual(doc["stages"],
                         {"data_ms": 12, "agents_ms": 0, "signal_ms": 7})
        self.assertNotIn("bogus", doc["stages"])

    def test_stages_none_values_are_omitted(self):
        # None = 这一段确实没测到，不写字段；不要伪造成 0ms
        doc = self._doc(stages={"data_ms": None, "agents_ms": 5,
                                "signal_ms": None})
        self.assertEqual(doc["stages"], {"agents_ms": 5})

    def test_stages_empty_dict_writes_no_field(self):
        doc = self._doc(stages={})
        self.assertNotIn("stages", doc)
        self.assertEqual(doc["token_source"], "estimate")

    def test_extra_cannot_override_stages_and_token_source(self):
        doc = self._doc(
            usage={"prompt_tokens": 1, "completion_tokens": 2},
            stages={"data_ms": 3},
            extra={"stages": {"data_ms": 999},
                   "token_source": "hacked"},
        )
        self.assertEqual(doc["stages"], {"data_ms": 3})
        self.assertEqual(doc["token_source"], "provider")

    def test_as_stages_rejects_non_dict(self):
        for value in (None, 0, "data_ms=1", [("data_ms", 1)], {}):
            self.assertEqual(llm_usage._as_stages(value), {})


class TokenSourceParamTest(unittest.TestCase):
    """``record(token_source=...)``：显式来源声明、白名单回退、不伪造 token。"""

    BASE = dict(model="deepseek-chat", provider="opencode",
                scene="deep_signal", latency_ms=1234,
                prompt_chars=160, completion_chars=32)
    # 旧调用（不传 usage / stages / token_source）落库的键，顺序即插入顺序
    LEGACY_KEYS = ["model", "provider", "scene", "latency_ms", "prompt_chars",
                   "completion_chars", "prompt_tokens", "completion_tokens",
                   "total_tokens", "ok", "error", "created_at"]
    FULL_USAGE = {"prompt_tokens": 700, "completion_tokens": 90,
                  "total_tokens": 790}

    def _doc(self, **overrides):
        collection = _FakeCollection()
        db = _FakeDB(collection)
        kwargs = dict(self.BASE)
        kwargs.update(overrides)
        with patch("backend.engine.llm_usage.get_db", return_value=db):
            llm_usage.record(**kwargs)
        self.assertEqual(db.requested, [llm_usage.COLL])
        self.assertEqual(len(collection.docs), 1)
        return collection.docs[0]

    # ── ① 不传新参数时逐字段不变 ──────────────────────────────
    def test_omitted_param_keeps_legacy_doc_unchanged(self):
        doc = self._doc()
        self.assertEqual(list(doc), self.LEGACY_KEYS)  # 键集合与顺序都不变
        self.assertEqual((doc["prompt_tokens"], doc["completion_tokens"],
                          doc["total_tokens"]), (100, 20, 120))
        self.assertEqual((doc["ok"], doc["error"]), (True, None))
        self.assertEqual(doc["model"], "deepseek-chat")

    def test_none_is_identical_to_omitted(self):
        for overrides in ({}, {"usage": dict(self.FULL_USAGE)}):
            with self.subTest(overrides=sorted(overrides)):
                omitted = self._doc(**overrides)
                explicit_none = self._doc(token_source=None, **overrides)
                self.assertEqual(list(explicit_none), list(omitted))
                self.assertEqual(
                    {k: v for k, v in explicit_none.items()
                     if k != "created_at"},
                    {k: v for k, v in omitted.items() if k != "created_at"})

    def test_full_usage_doc_order_is_unchanged(self):
        # 语义没变：两段真值都在时自动判定仍是 provider，字段位置也不变
        doc = self._doc(usage=dict(self.FULL_USAGE))
        self.assertEqual(list(doc), self.LEGACY_KEYS + ["token_source"])
        self.assertEqual(doc["token_source"], "provider")

    # ── ② 显式 provider:meter 正确落库 ────────────────────────
    def test_provider_meter_is_written_verbatim(self):
        doc = self._doc(usage=dict(self.FULL_USAGE),
                        token_source="provider:meter")
        self.assertEqual(doc["token_source"], "provider:meter")
        self.assertEqual(list(doc), self.LEGACY_KEYS + ["token_source"])
        self.assertEqual((doc["prompt_tokens"], doc["completion_tokens"],
                          doc["total_tokens"]), (700, 90, 790))

    def test_provider_meter_accepts_input_output_keys(self):
        doc = self._doc(usage={"input_tokens": 1234, "output_tokens": 56},
                        token_source="provider:meter")
        self.assertEqual(doc["token_source"], "provider:meter")
        self.assertEqual((doc["prompt_tokens"], doc["completion_tokens"]),
                         (1234, 56))

    def test_token_source_stays_reserved_and_whitelisted(self):
        self.assertIn("token_source", llm_usage._RESERVED_FIELDS)
        self.assertEqual(llm_usage.TOKEN_SOURCES,
                         {"provider", "provider:meter", "estimate"})

    # ── ③ 声称 provider 但没有真值：降级 estimate（不伪造 token）──
    def test_explicit_provider_without_usage_falls_back_to_estimate(self):
        # 决策：没有 usage 时 token 是字符估算值，写 provider 等于伪造真值，
        # 所以降级 estimate —— 字段仍写出（显式传了合法来源）。
        doc = self._doc(token_source="provider")
        self.assertEqual(doc["token_source"], "estimate")
        self.assertEqual((doc["prompt_tokens"], doc["completion_tokens"],
                          doc["total_tokens"]), (100, 20, 120))

    def test_explicit_meter_without_usage_falls_back_to_estimate(self):
        doc = self._doc(token_source="provider:meter")
        self.assertEqual(doc["token_source"], "estimate")
        self.assertEqual(doc["prompt_tokens"], 100)

    def test_explicit_provider_with_partial_usage_falls_back_to_estimate(self):
        doc = self._doc(usage={"prompt_tokens": 700}, token_source="provider")
        self.assertEqual(doc["token_source"], "estimate")
        self.assertEqual(doc["prompt_tokens"], 700)      # 真值照用
        self.assertEqual(doc["completion_tokens"], 20)   # 这段仍是估算

    def test_explicit_provider_with_zero_usage_is_honored(self):
        # usage 两段都在时 0 也是合法真值，此时写 provider 不是伪造
        doc = self._doc(usage={"prompt_tokens": 0, "completion_tokens": 0},
                        token_source="provider")
        self.assertEqual(doc["token_source"], "provider")
        self.assertEqual(doc["total_tokens"], 0)

    def test_explicit_estimate_is_always_accepted(self):
        # 声明 estimate 只是保守（把真值说成估算），不需要真值支撑
        doc = self._doc(usage=dict(self.FULL_USAGE), token_source="estimate")
        self.assertEqual(doc["token_source"], "estimate")
        self.assertEqual(doc["prompt_tokens"], 700)

    # ── ④ 非法值回退自动判定 ─────────────────────────────────
    def test_invalid_values_fall_back_to_auto_without_usage(self):
        for value in ("", "   ", "\t\n", "foo", "PROVIDER", 123, 0.5,
                      ["provider"], {"provider": 1}, True):
            with self.subTest(token_source=value):
                doc = self._doc(token_source=value)
                self.assertEqual(list(doc), self.LEGACY_KEYS,
                                 "非法值必须等价于没传：不能写该字段")

    def test_invalid_values_fall_back_to_auto_with_usage(self):
        for value in ("", "foo", None, 123):
            with self.subTest(token_source=value):
                doc = self._doc(usage=dict(self.FULL_USAGE),
                                token_source=value)
                self.assertEqual(doc["token_source"], "provider")

    def test_invalid_value_with_partial_usage_records_estimate(self):
        doc = self._doc(usage={"prompt_tokens": 700}, token_source="foo")
        self.assertEqual(doc["token_source"], "estimate")

    # ── ⑤ extra 不能覆盖显式参数 ─────────────────────────────
    def test_extra_cannot_override_explicit_param(self):
        doc = self._doc(usage=dict(self.FULL_USAGE),
                        token_source="provider:meter",
                        extra={"token_source": "hacked", "note": "keep-me"})
        self.assertEqual(doc["token_source"], "provider:meter")
        self.assertEqual(doc["note"], "keep-me")

    def test_extra_token_source_alone_writes_no_field(self):
        doc = self._doc(extra={"token_source": "provider:meter"})
        self.assertEqual(list(doc), self.LEGACY_KEYS)
        self.assertNotIn("token_source", doc)

    # ── ⑥ 与 prompt_sections / stages 同时使用 ───────────────
    def test_prompt_sections_and_explicit_source_together(self):
        doc = self._doc(usage=dict(self.FULL_USAGE),
                        token_source="provider:meter",
                        prompt_sections={"system": 10, "news": 30})
        self.assertEqual(doc["token_source"], "provider:meter")
        self.assertEqual(doc["prompt_sections"],
                         {"system": 10, "tech": 0, "news": 30,
                          "fund": 0, "position": 0, "history": 0})
        self.assertEqual(list(doc), self.LEGACY_KEYS + ["token_source",
                                                        "prompt_sections"])

    def test_explicit_source_with_stages_and_no_usage(self):
        doc = self._doc(stages={"data_ms": 12}, token_source="provider:meter")
        self.assertEqual(doc["token_source"], "estimate")   # 没真值 → 降级
        self.assertEqual(doc["stages"], {"data_ms": 12})
        self.assertEqual(list(doc), self.LEGACY_KEYS + ["token_source",
                                                        "stages"])

    # ── 签名兼容：新参数在最后，旧的位置调用不受影响 ──────────
    def test_new_param_is_last_so_positional_calls_still_work(self):
        params = list(inspect.signature(llm_usage.record).parameters)
        self.assertEqual(params[-2:], ["stages", "token_source"])
        collection = _FakeCollection()
        db = _FakeDB(collection)
        with patch("backend.engine.llm_usage.get_db", return_value=db):
            # 旧式位置调用：一直到 extra 为止
            llm_usage.record("m", "p", "s", 1, 10, 2, False, "boom",
                             {"note": "positional"})
        doc = collection.docs[0]
        self.assertEqual(doc["note"], "positional")
        self.assertFalse(doc["ok"])
        self.assertNotIn("token_source", doc)


if __name__ == "__main__":
    unittest.main()
