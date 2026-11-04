"""新闻批量研判的用量台账（llm_usage.record）测试。

覆盖四件事：
1. 每一次 LLM 尝试（含重试）都写一条台账，字段取自真实调用；
2. 计量是旁路：``llm_usage.record`` 自己抛异常也不能影响研判结果；
3. 汇总日志里的「覆盖 / 解析失败批 / 调用失败」来自实际执行结果；
4. provider 真实用量：响应带完整 ``usage_metadata``（两套键名）或
   ``response_metadata["token_usage"]`` 时记 ``token_source="provider"`` 与
   真实 token 数；缺一段、脏值、无 usage 一律回退字符估算，绝不冒充真值。

全部用假 ``_call_news_llm`` + 假 ``llm_usage.record``，不连库、不联网。
"""
import inspect
import json
import unittest
from unittest import mock

from backend.engine import llm_usage
from backend.engine import news_sentiment as ns


def _cand(code: str, n: int = 2) -> dict:
    return {
        "code": code,
        "name": f"标的{code}",
        "news_headlines": [
            {"title": f"{code} 新闻 {i}", "time": "2026-11-04 09:00:00"}
            for i in range(n)
        ],
    }


def _payload(codes: list[str], sentiment: str = "偏多") -> str:
    return json.dumps(
        [{"code": c, "sentiment": sentiment, "risk_flag": False, "summary": "ok"}
         for c in codes],
        ensure_ascii=False)


class _Recorder:
    """``llm_usage.record`` 的替身：只记 kwargs，不碰数据库。"""

    def __init__(self):
        self.calls: list[dict] = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)

    def by_attempt(self) -> list[int]:
        return [c["extra"]["attempt"] for c in self.calls]


class NewsUsageRecordTest(unittest.TestCase):
    def test_success_records_one_entry_with_fields(self):
        recorder = _Recorder()
        prompts: list[str] = []

        def fake_llm(prompt):
            prompts.append(prompt)
            return _payload(["510050"])

        with mock.patch.object(ns, "_call_news_llm", side_effect=fake_llm), \
                mock.patch.object(llm_usage, "record", recorder):
            result = ns.llm_batch_news_assessment([_cand("510050")])

        self.assertEqual(result["510050"]["sentiment"], "偏多")
        self.assertEqual(len(recorder.calls), 1)
        rec = recorder.calls[0]
        model, provider = ns._news_llm_identity()
        self.assertEqual(rec["scene"], "news_assess")
        self.assertEqual(rec["model"], model)
        self.assertEqual(rec["provider"], provider)
        self.assertTrue(rec["ok"])
        self.assertIsNone(rec["error"])
        self.assertIsInstance(rec["latency_ms"], int)
        self.assertGreaterEqual(rec["latency_ms"], 0)
        self.assertEqual(rec["prompt_chars"], len(prompts[0]))
        self.assertEqual(rec["completion_chars"], len(_payload(["510050"])))
        self.assertEqual(rec["extra"], {"attempt": 1, "batch_size": 1,
                                        "batch_index": 0})

    def test_parse_empty_retries_and_records_both_attempts(self):
        recorder = _Recorder()
        calls = []

        def fake_llm(prompt):
            calls.append(prompt)
            return "模型今天不想输出 JSON"     # 两次都解析不出对象

        with mock.patch.object(ns, "_call_news_llm", side_effect=fake_llm), \
                mock.patch.object(llm_usage, "record", recorder):
            result = ns.llm_batch_news_assessment([_cand("510050")])

        self.assertEqual(result, {})
        self.assertEqual(len(calls), ns._NEWS_BATCH_ATTEMPTS)
        self.assertEqual(len(recorder.calls), ns._NEWS_BATCH_ATTEMPTS)
        # 两次都是「调用成功但没解析出东西」：ok=True，completion 有内容
        self.assertEqual(recorder.by_attempt(), [1, 2])
        for rec in recorder.calls:
            self.assertTrue(rec["ok"])
            self.assertEqual(rec["completion_chars"], len("模型今天不想输出 JSON"))
            self.assertEqual(rec["error"], None)

    def test_call_exception_records_failure_and_batch_degrades(self):
        recorder = _Recorder()

        with mock.patch.object(ns, "_call_news_llm",
                               side_effect=RuntimeError("boom")), \
                mock.patch.object(llm_usage, "record", recorder):
            result = ns.llm_batch_news_assessment([_cand("510050")])

        self.assertEqual(result, {})          # 按无舆情降级，不抛
        self.assertEqual(len(recorder.calls), ns._NEWS_BATCH_ATTEMPTS)
        for rec in recorder.calls:
            self.assertFalse(rec["ok"])
            self.assertIn("RuntimeError", rec["error"])
            self.assertIn("boom", rec["error"])
            self.assertEqual(rec["completion_chars"], 0)

    def test_record_raising_does_not_break_assessment(self):
        def boom(**kwargs):
            raise RuntimeError("台账挂了")

        payload = _payload(["510050"])

        with mock.patch.object(ns, "_call_news_llm", return_value=payload), \
                mock.patch.object(llm_usage, "record", side_effect=boom):
            result = ns.llm_batch_news_assessment([_cand("510050")])

        self.assertEqual(result, {
            "510050": {"sentiment": "偏多", "risk_flag": False, "summary": "ok"},
        })

    def test_batch_index_is_recorded_per_batch(self):
        recorder = _Recorder()
        codes = [f"51{i:04d}" for i in range(ns.NEWS_LLM_BATCH_SIZE + 1)]

        with mock.patch.object(ns, "_call_news_llm",
                               side_effect=lambda prompt: _payload(codes)), \
                mock.patch.object(llm_usage, "record", recorder):
            result = ns.llm_batch_news_assessment([_cand(c) for c in codes])

        self.assertEqual(len(result), len(codes))
        self.assertEqual({c["extra"]["batch_index"] for c in recorder.calls},
                         {0, 1})
        self.assertEqual({c["extra"]["batch_size"] for c in recorder.calls},
                         {ns.NEWS_LLM_BATCH_SIZE, 1})

    def test_llm_call_contract_unchanged(self):
        # 打桩方仍按 _call_news_llm(prompt) -> str 使用，签名不能变
        params = list(inspect.signature(ns._call_news_llm).parameters)
        self.assertEqual(params, ["prompt"])


class NewsCoverageLogTest(unittest.TestCase):
    def _summary_line(self, log) -> str:
        for call in log.info.call_args_list:
            fmt = str(call.args[0]) if call.args else ""
            if fmt.startswith("新闻批量评估"):
                return fmt % call.args[1:]
        self.fail("没有找到「新闻批量评估」汇总日志")

    def test_coverage_counts_match_actual_result(self):
        # 15 只 / 批大小 8 → 2 批：第一批成功 8 只，第二批两次都解析为空
        codes = [f"51{i:04d}" for i in range(15)]
        first = codes[:ns.NEWS_LLM_BATCH_SIZE]
        second = codes[ns.NEWS_LLM_BATCH_SIZE:]

        def fake_llm(prompt):
            if all(c in prompt for c in second):
                return "不是 JSON"
            return _payload(first)

        recorder = _Recorder()
        with mock.patch.object(ns, "_call_news_llm", side_effect=fake_llm), \
                mock.patch.object(llm_usage, "record", recorder), \
                mock.patch.object(ns, "logger") as log:
            result = ns.llm_batch_news_assessment([_cand(c) for c in codes])

        self.assertEqual(len(result), len(first))
        line = self._summary_line(log)
        self.assertIn(f"覆盖={len(first)}/{len(codes)}", line)
        self.assertIn("解析失败批=1", line)
        self.assertIn("调用失败=0", line)
        # 台账条数 = 成功批 1 次 + 失败批 2 次
        self.assertEqual(len(recorder.calls), 3)

    def test_call_failure_counted_separately_from_parse_failure(self):
        codes = [f"51{i:04d}" for i in range(15)]
        first = codes[:ns.NEWS_LLM_BATCH_SIZE]
        second = codes[ns.NEWS_LLM_BATCH_SIZE:]

        def fake_llm(prompt):
            if all(c in prompt for c in second):
                raise RuntimeError("第二批挂了")
            return _payload(first)

        recorder = _Recorder()
        with mock.patch.object(ns, "_call_news_llm", side_effect=fake_llm), \
                mock.patch.object(llm_usage, "record", recorder), \
                mock.patch.object(ns, "logger") as log:
            ns.llm_batch_news_assessment([_cand(c) for c in codes])

        line = self._summary_line(log)
        self.assertIn("覆盖=8/15", line)
        self.assertIn("解析失败批=0", line)     # 抛异常的批次不算解析失败
        self.assertIn("调用失败=2", line)       # 两次尝试各记一次
        self.assertEqual(len(recorder.calls), 3)

    def test_all_success_reports_full_coverage(self):
        codes = [f"51{i:04d}" for i in range(15)]
        with mock.patch.object(ns, "_call_news_llm",
                               side_effect=lambda prompt: _payload(codes)), \
                mock.patch.object(llm_usage, "record", _Recorder()), \
                mock.patch.object(ns, "logger") as log:
            result = ns.llm_batch_news_assessment([_cand(c) for c in codes])

        self.assertEqual(len(result), 15)
        line = self._summary_line(log)
        self.assertIn("覆盖=15/15", line)
        self.assertIn("解析失败批=0", line)
        self.assertIn("调用失败=0", line)


class DefaultConfigByteIdenticalTest(unittest.TestCase):
    """默认配置下，加台账前后返回的 dict 逐字节一致（用固定假响应对比）。"""

    def test_result_matches_golden(self):
        codes = [f"51{i:04d}" for i in range(11)]
        fixed = {
            codes[0]: "偏多", codes[1]: "中性", codes[2]: "偏空",
            codes[3]: "偏多", codes[4]: "中性", codes[5]: "偏空",
            codes[6]: "偏多", codes[7]: "中性", codes[8]: "偏空",
            codes[9]: "偏多", codes[10]: "中性",
        }

        def fake_llm(prompt):
            batch = [c for c in codes if c in prompt]
            return json.dumps(
                [{"code": c, "sentiment": fixed[c], "risk_flag": c == codes[2],
                  "summary": f"{c} 的摘要"} for c in batch],
                ensure_ascii=False)

        with mock.patch.object(ns, "_call_news_llm", side_effect=fake_llm), \
                mock.patch.object(llm_usage, "record", _Recorder()):
            result = ns.llm_batch_news_assessment([_cand(c) for c in codes])

        expected = {
            c: {"sentiment": fixed[c], "risk_flag": c == codes[2],
                "summary": f"{c} 的摘要"}
            for c in codes
        }
        self.assertEqual(json.dumps(result, ensure_ascii=False, sort_keys=False),
                         json.dumps(expected, ensure_ascii=False, sort_keys=False))


# ═══════════════════════════════════════════════════════════════════════
#  provider 真实用量：usage_metadata / response_metadata["token_usage"]
#
# 2026-11-04 审计：news_assess 的台账只有字符估算（没有 token_source），而
# screener / email_sender 都能从响应里取 usage 并记 "provider"。下面这组测试
# 锁死三件事：完整真值 → "provider"；缺一段/脏值 → 回退估算；旁路提取永不抛。
# ═══════════════════════════════════════════════════════════════════════

_MISSING = object()


class _FakeResponse:
    """假 AIMessage：只提供 ``content`` 与两种 metadata。

    metadata 默认**不存在**（而不是 ``None``），用来证明提取逻辑走的是
    ``getattr(..., None)`` —— 真实网关返回的两种形状都见过。
    """

    def __init__(self, content="", *, usage_metadata=_MISSING,
                 response_metadata=_MISSING):
        self.content = content
        if usage_metadata is not _MISSING:
            self.usage_metadata = usage_metadata
        if response_metadata is not _MISSING:
            self.response_metadata = response_metadata


class ProviderUsageExtractionTest(unittest.TestCase):
    """``_provider_usage``：只认「两段都合法」的完整真值，其余一律 None。"""

    def test_usage_metadata_with_input_output_tokens(self):
        response = _FakeResponse(usage_metadata={
            "input_tokens": 120, "output_tokens": 34})
        self.assertEqual(ns._provider_usage(response),
                         {"prompt_tokens": 120, "completion_tokens": 34})

    def test_usage_metadata_with_prompt_completion_tokens(self):
        response = _FakeResponse(usage_metadata={
            "prompt_tokens": 88, "completion_tokens": 12})
        self.assertEqual(ns._provider_usage(response),
                         {"prompt_tokens": 88, "completion_tokens": 12})

    def test_response_metadata_token_usage_is_the_fallback(self):
        response = _FakeResponse(response_metadata={
            "token_usage": {"prompt_tokens": 7, "completion_tokens": 3}})
        self.assertEqual(ns._provider_usage(response),
                         {"prompt_tokens": 7, "completion_tokens": 3})

    def test_usage_metadata_wins_over_response_metadata(self):
        response = _FakeResponse(
            usage_metadata={"input_tokens": 5, "output_tokens": 6},
            response_metadata={"token_usage": {
                "prompt_tokens": 500, "completion_tokens": 600}})
        self.assertEqual(ns._provider_usage(response),
                         {"prompt_tokens": 5, "completion_tokens": 6})

    def test_empty_usage_metadata_does_not_mask_the_fallback(self):
        response = _FakeResponse(
            usage_metadata={},
            response_metadata={"token_usage": {
                "input_tokens": 1, "output_tokens": 2}})
        self.assertEqual(ns._provider_usage(response),
                         {"prompt_tokens": 1, "completion_tokens": 2})

    def test_zero_tokens_are_legal(self):
        response = _FakeResponse(usage_metadata={
            "input_tokens": 0, "output_tokens": 0})
        self.assertEqual(ns._provider_usage(response),
                         {"prompt_tokens": 0, "completion_tokens": 0})

    def test_numeric_string_is_normalized_like_llm_usage(self):
        # llm_usage._token_value / screener._usage_token_number 都按 int()
        # 接受数字字符串；这里同一口径，避免「网关回了 "120" 就整条降级」。
        response = _FakeResponse(usage_metadata={
            "input_tokens": "120", "output_tokens": "34"})
        self.assertEqual(ns._provider_usage(response),
                         {"prompt_tokens": 120, "completion_tokens": 34})

    def test_missing_or_partial_usage_returns_none(self):
        cases = {
            "无任何 metadata": _FakeResponse(),
            "usage_metadata=None": _FakeResponse(usage_metadata=None),
            "空 dict": _FakeResponse(usage_metadata={}),
            "只有 input": _FakeResponse(usage_metadata={"input_tokens": 120}),
            "只有 output": _FakeResponse(usage_metadata={"output_tokens": 3}),
            "只有 prompt": _FakeResponse(usage_metadata={"prompt_tokens": 5}),
            "response_metadata 不是 dict": _FakeResponse(
                response_metadata={"token_usage": "nope"}),
            "response_metadata 缺 token_usage": _FakeResponse(
                response_metadata={"finish_reason": "stop"}),
        }
        for name, response in cases.items():
            with self.subTest(case=name):
                self.assertIsNone(ns._provider_usage(response))

    def test_dirty_values_return_none_without_raising(self):
        dirty = [-1, "abc", None, True, False, [], {}, object()]
        for value in dirty:
            with self.subTest(value=repr(value)):
                response = _FakeResponse(usage_metadata={
                    "input_tokens": value, "output_tokens": 34})
                self.assertIsNone(ns._provider_usage(response))
                response = _FakeResponse(usage_metadata={
                    "input_tokens": 120, "output_tokens": value})
                self.assertIsNone(ns._provider_usage(response))

    def test_dirty_metadata_object_never_raises(self):
        class _BoomUsage:
            @property
            def usage_metadata(self):
                raise RuntimeError("boom")

        class _BoomMeta:
            usage_metadata = None

            @property
            def response_metadata(self):
                raise RuntimeError("boom")

        self.assertIsNone(ns._provider_usage(_BoomUsage()))
        self.assertIsNone(ns._provider_usage(_BoomMeta()))
        self.assertIsNone(ns._provider_usage(None))
        self.assertIsNone(ns._usage_from_mapping(["not", "a", "dict"]))


class NewsUsageProviderRecordTest(unittest.TestCase):
    """端到端：``_call_news_llm`` 带回的 usage 决定台账的 token_source。"""

    def setUp(self):
        # 台账的 30 秒慢写熔断是模块级状态，清零让本类与执行顺序无关。
        ns._news_usage_skip_until = 0.0

    def _assess(self, reply, code="510050"):
        recorder = _Recorder()
        with mock.patch.object(ns, "_call_news_llm", return_value=reply), \
                mock.patch.object(llm_usage, "record", recorder):
            result = ns.llm_batch_news_assessment([_cand(code)])
        return result, recorder

    def test_provider_usage_with_input_output_keys(self):
        payload = _payload(["510050"])
        response = _FakeResponse(payload, usage_metadata={
            "input_tokens": 120, "output_tokens": 34})
        result, recorder = self._assess((payload, ns._provider_usage(response)))

        self.assertEqual(result["510050"]["sentiment"], "偏多")
        self.assertEqual(len(recorder.calls), 1)
        rec = recorder.calls[0]
        self.assertEqual(rec["usage"],
                         {"prompt_tokens": 120, "completion_tokens": 34})
        self.assertEqual(rec["token_source"], "provider")
        # 既有字段一个不少、一个不改
        self.assertEqual(rec["scene"], "news_assess")
        self.assertEqual(rec["extra"],
                         {"attempt": 1, "batch_size": 1, "batch_index": 0})
        self.assertTrue(rec["ok"])
        self.assertIsNone(rec["error"])
        self.assertGreater(rec["prompt_chars"], 0)
        self.assertEqual(rec["completion_chars"], len(payload))

    def test_provider_usage_with_prompt_completion_keys(self):
        payload = _payload(["510050"])
        response = _FakeResponse(payload, usage_metadata={
            "prompt_tokens": 88, "completion_tokens": 12})
        result, recorder = self._assess((payload, ns._provider_usage(response)))
        self.assertEqual(result["510050"]["sentiment"], "偏多")
        rec = recorder.calls[0]
        self.assertEqual(rec["token_source"], "provider")
        self.assertEqual(rec["usage"],
                         {"prompt_tokens": 88, "completion_tokens": 12})

    def test_response_metadata_token_usage_reaches_the_ledger(self):
        payload = _payload(["510050"])
        response = _FakeResponse(payload, response_metadata={
            "token_usage": {"prompt_tokens": 64, "completion_tokens": 16}})
        result, recorder = self._assess((payload, ns._provider_usage(response)))
        self.assertEqual(result["510050"]["sentiment"], "偏多")
        rec = recorder.calls[0]
        self.assertEqual(rec["token_source"], "provider")
        self.assertEqual(rec["usage"],
                         {"prompt_tokens": 64, "completion_tokens": 16})

    def test_no_usage_falls_back_to_estimate(self):
        payload = _payload(["510050"])
        result, recorder = self._assess((payload, None))
        self.assertEqual(result["510050"]["sentiment"], "偏多")
        rec = recorder.calls[0]
        self.assertNotIn("usage", rec)
        # 历史文档结构：不传 usage 就不写 token_source 字段（值为 None）
        self.assertNotIn("token_source", rec)
        self.assertIsNone(rec.get("token_source"))
        self.assertEqual(rec["completion_chars"], len(payload))
        self.assertTrue(rec["ok"])

    def test_partial_usage_falls_back_to_estimate(self):
        payload = _payload(["510050"])
        response = _FakeResponse(payload, usage_metadata={"input_tokens": 120})
        self.assertIsNone(ns._provider_usage(response))
        # 即使调用方硬塞半截 usage，_record_news_usage 也会再校验一次
        result, recorder = self._assess((payload, {"input_tokens": 120}))
        self.assertEqual(result["510050"]["sentiment"], "偏多")
        rec = recorder.calls[0]
        self.assertNotIn("usage", rec)
        self.assertIsNone(rec.get("token_source"))

    def test_dirty_usage_falls_back_without_raising(self):
        payload = _payload(["510050"])
        dirty = [
            {"prompt_tokens": -1, "completion_tokens": 5},
            {"prompt_tokens": "abc", "completion_tokens": 5},
            {"prompt_tokens": None, "completion_tokens": 5},
            {"prompt_tokens": True, "completion_tokens": 5},
            {"prompt_tokens": 5},
            {},
            "not-a-dict",
        ]
        for usage in dirty:
            with self.subTest(usage=usage):
                result, recorder = self._assess((payload, usage))
                self.assertEqual(result["510050"]["sentiment"], "偏多")
                rec = recorder.calls[0]
                self.assertNotIn("usage", rec)
                self.assertIsNone(rec.get("token_source"))
                self.assertTrue(rec["ok"])

    def test_legacy_string_reply_still_uses_estimate(self):
        # 旧打桩方只返回 str：契约不变，按「没拿到真值」走字符估算。
        payload = _payload(["510050"])
        result, recorder = self._assess(payload)
        self.assertEqual(result["510050"]["sentiment"], "偏多")
        rec = recorder.calls[0]
        self.assertNotIn("usage", rec)
        self.assertNotIn("token_source", rec)

    def test_failed_call_records_no_usage_but_ok_false(self):
        recorder = _Recorder()
        with mock.patch.object(ns, "_call_news_llm",
                               side_effect=RuntimeError("boom")), \
                mock.patch.object(llm_usage, "record", recorder):
            result = ns.llm_batch_news_assessment([_cand("510050")])

        self.assertEqual(result, {})
        self.assertEqual(len(recorder.calls), ns._NEWS_BATCH_ATTEMPTS)
        for rec in recorder.calls:
            self.assertFalse(rec["ok"])
            self.assertIn("RuntimeError", rec["error"])
            self.assertEqual(rec["completion_chars"], 0)
            self.assertNotIn("usage", rec)
            self.assertNotIn("token_source", rec)


class _FakeCollection:
    def __init__(self):
        self.docs: list[dict] = []

    def insert_one(self, doc):
        self.docs.append(doc)


class _FakeDB:
    """只实现 ``db[COLL].insert_one(doc)`` 的假库。"""

    def __init__(self):
        self.collection = _FakeCollection()

    def __getitem__(self, name):
        return self.collection


class NewsUsageLedgerDocumentTest(unittest.TestCase):
    """过真实 ``llm_usage.record``，看落库文档里的 token 数与 token_source。"""

    PROMPT = "新闻批量研判提示词"
    CONTENT = "[]"

    def setUp(self):
        ns._news_usage_skip_until = 0.0

    def _write(self, usage=None, ok=True, error=None, content=None):
        if content is None:
            content = self.CONTENT
        db = _FakeDB()
        with mock.patch.object(llm_usage, "get_db", return_value=db):
            ns._record_news_usage(
                self.PROMPT, content, 42, attempt=1, batch_size=3,
                batch_index=0, ok=ok, error=error, usage=usage)
        self.assertEqual(len(db.collection.docs), 1)
        return db.collection.docs[0]

    def test_provider_usage_lands_as_provider(self):
        doc = self._write({"prompt_tokens": 120, "completion_tokens": 34})
        self.assertEqual(doc["token_source"], "provider")
        self.assertEqual(doc["prompt_tokens"], 120)
        self.assertEqual(doc["completion_tokens"], 34)
        self.assertEqual(doc["total_tokens"], 154)
        # 既有字段照旧
        self.assertEqual(doc["scene"], "news_assess")
        self.assertEqual(doc["latency_ms"], 42)
        self.assertEqual(doc["prompt_chars"], len(self.PROMPT))
        self.assertEqual(doc["completion_chars"], len(self.CONTENT))
        self.assertEqual(doc["attempt"], 1)
        self.assertEqual(doc["batch_size"], 3)
        self.assertEqual(doc["batch_index"], 0)
        self.assertTrue(doc["ok"])
        self.assertIsNone(doc["error"])

    def test_no_usage_keeps_historical_document_shape(self):
        doc = self._write(None)
        self.assertNotIn("token_source", doc)
        self.assertEqual(doc["prompt_tokens"],
                         llm_usage.estimate_tokens(len(self.PROMPT)))
        self.assertEqual(doc["completion_tokens"],
                         llm_usage.estimate_tokens(len(self.CONTENT)))

    def test_partial_or_dirty_usage_never_labeled_provider(self):
        for usage in ({"prompt_tokens": 120},
                      {"prompt_tokens": 120, "completion_tokens": -1},
                      {"input_tokens": "abc", "output_tokens": 3},
                      {"prompt_tokens": None, "completion_tokens": None}):
            with self.subTest(usage=usage):
                doc = self._write(usage)
                self.assertNotEqual(doc.get("token_source"), "provider")
                self.assertEqual(
                    doc["prompt_tokens"],
                    llm_usage.estimate_tokens(len(self.PROMPT)))

    def test_failed_call_writes_ok_false_without_usage(self):
        # 与 _assess_news_batch 的失败分支一致：正文按 "" 记（completion 0）
        doc = self._write(ok=False, error=RuntimeError("boom"), content="")
        self.assertFalse(doc["ok"])
        self.assertIn("RuntimeError", doc["error"])
        self.assertNotEqual(doc.get("token_source"), "provider")
        self.assertEqual(doc["completion_chars"], 0)
        self.assertEqual(doc["completion_tokens"],
                         llm_usage.estimate_tokens(0))


class NewsLlmCallWiringTest(unittest.TestCase):
    """``_call_news_llm`` 的返回值接线：一次 invoke + (text, usage)。"""

    def _invoke(self, response):
        fake_llm = mock.Mock()
        fake_llm.invoke.return_value = response
        cfg = {"quick_model": "deepseek-chat",
               "base_url": "http://gw.test/v1",
               "api_key": "sk-test",
               "extra_headers": None}
        with mock.patch("backend.config.get_llm_config", return_value=cfg), \
                mock.patch("langchain_openai.ChatOpenAI",
                           return_value=fake_llm):
            text, usage = ns._call_news_llm("提示词")
        return text, usage, fake_llm

    def test_returns_text_and_usage_from_the_response(self):
        payload = _payload(["510050"])
        response = _FakeResponse(payload, usage_metadata={
            "input_tokens": 99, "output_tokens": 7})
        text, usage, fake_llm = self._invoke(response)
        self.assertEqual(text, payload)
        self.assertEqual(usage, {"prompt_tokens": 99, "completion_tokens": 7})
        # 不重试：仍然只有一次 invoke，参数也没变
        fake_llm.invoke.assert_called_once_with("提示词")

    def test_returns_none_usage_when_response_has_none(self):
        text, usage, _ = self._invoke(_FakeResponse("[]"))
        self.assertEqual(text, "[]")
        self.assertIsNone(usage)

    def test_split_helper_keeps_legacy_string_contract(self):
        self.assertEqual(ns._split_news_llm_reply("[]"), ("[]", None))
        self.assertEqual(
            ns._split_news_llm_reply(("[]", {"prompt_tokens": 1,
                                             "completion_tokens": 2})),
            ("[]", {"prompt_tokens": 1, "completion_tokens": 2}))
        # 只有二元组会被拆；其他形状原样当正文、usage 记 None
        self.assertEqual(ns._split_news_llm_reply(("[]", "dirty")),
                         ("[]", None))


if __name__ == "__main__":
    unittest.main()
