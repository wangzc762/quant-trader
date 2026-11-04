"""复核池 AI 评审的 token 台账单测（``scene="candidate_review"``）。

覆盖 ``screener._llm_multi_round_review`` 的两处 ``llm.invoke``：

1. 正常一次评审 → 只记 1 条，字段（model/provider/scene/字符数/ok/extra）正确；
2. JSON 解析失败触发 repair → 记 2 条，第 2 条 ``extra={"attempt": 2,
   "repair": True}``；
3. 首次调用抛异常 → 记 ``ok=False``（带异常文本），评审按原实现降级为 None，
   且 ``_invoke_review_llm`` 自己仍把原异常向上抛；
4. ``llm_usage.record`` 被打成抛异常的桩 → 评审结果完全不变；
5. ``response.usage_metadata`` 有真值 → ``usage`` 透传 + ``token_source=
   "provider"``；无该属性 → ``usage is None``（按字符估算）；
6. 脏 ``usage_metadata``（缺段/非数字/布尔/负数/非 dict）一律当没有。

不连库、不联网：``ChatOpenAI`` 换成假客户端，``llm_usage.record`` 换成 mock，
``get_llm_config`` 换成固定配置。

跑法：``.venv\\Scripts\\python.exe -m unittest
backend.tests.test_screener_llm_usage -v``
"""
import contextlib
import json
import types
import unittest
from unittest import mock

from backend.engine import screener


# 假配置：字段与 ``backend.config.get_llm_config()`` 里评审用到的键一致。
LLM_CFG = {
    "quick_model": "deepseek-chat",
    "base_url": "http://127.0.0.1:9/v1",   # 不会被真正请求
    "api_key": "test-key",
    "provider": "deepseek",
    "extra_headers": None,
}

ROWS = [{
    "code": "510300",
    "name": "沪深300ETF",
    "price": 4.123,
    "pct_chg": 0.8,
    "can_buy": True,
    "recommend_amount": 10000.0,
    "recommend_quantity": 2400,
    "multi_round": {
        "decision": "优先买入",
        "reason": "3 轮均出现",
        "stability_score": 0.8,
    },
}]

VALID_JSON = '{"ai_summary": "复核通过", "candidate_reviews": []}'
REPAIRED_JSON = '{"ai_summary": "修好了"}'


def _response(content, usage_metadata=None, with_usage=False):
    """构造一个最小 response：默认**没有** ``usage_metadata`` 属性。"""
    fields = {"content": content}
    if with_usage:
        fields["usage_metadata"] = usage_metadata
    return types.SimpleNamespace(**fields)


class _FakeLLM:
    """按顺序回放 replies：``BaseException`` 实例直接抛，其余当 response 返回。"""

    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts = []

    def invoke(self, prompt):
        self.prompts.append(prompt)
        if not self.replies:
            raise AssertionError(f"invoke 次数超出预期：{len(self.prompts)}")
        item = self.replies.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def _fake_chat_openai(client):
    """返回一个假的 ``ChatOpenAI`` 类：记录构造 kwargs，invoke 转给 client。"""

    class _FakeChatOpenAI:
        instances = []

        def __init__(self, **kwargs):
            self.kwargs = kwargs
            _FakeChatOpenAI.instances.append(self)

        def invoke(self, prompt):
            return client.invoke(prompt)

    return _FakeChatOpenAI


class ReviewUsageTest(unittest.TestCase):
    """``_llm_multi_round_review`` 的计量行为（全部打桩，不碰外网/DB）。"""

    def _run(self, replies, rows=None, cfg=None, record_side_effect=None):
        """跑一次评审，返回 (结果, record mock, 假客户端, 假 ChatOpenAI 类)。"""
        client = _FakeLLM(replies)
        fake_cls = _fake_chat_openai(client)
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                mock.patch("langchain_openai.ChatOpenAI", fake_cls))
            stack.enter_context(mock.patch(
                "backend.config.get_llm_config",
                return_value=dict(cfg if cfg is not None else LLM_CFG)))
            writer = stack.enter_context(
                mock.patch("backend.engine.llm_usage.record"))
            if record_side_effect is not None:
                writer.side_effect = record_side_effect
            out = screener._llm_multi_round_review(
                list(rows if rows is not None else ROWS),
                {"conclusion": "程序结论"},
                "normal", 3, 3)
        return out, writer, client, fake_cls

    # ── ① 正常一次调用：只记 1 条，字段正确 ──────────────────────
    def test_single_call_records_one_row_with_fields(self):
        out, writer, client, fake_cls = self._run([_response(VALID_JSON)])

        self.assertEqual(out, json.loads(VALID_JSON))
        # 评审本身的行为不变：模型名与 max_tokens 仍是原来那套
        self.assertEqual(len(fake_cls.instances), 1)
        self.assertEqual(fake_cls.instances[0].kwargs["model"], "deepseek-chat")
        self.assertEqual(fake_cls.instances[0].kwargs["max_tokens"], 3000)

        self.assertEqual(writer.call_count, 1)
        kwargs = writer.call_args.kwargs
        self.assertEqual(kwargs["scene"], "candidate_review")
        self.assertEqual(kwargs["model"], "deepseek-chat")
        self.assertEqual(kwargs["provider"], "deepseek")
        self.assertEqual(kwargs["extra"], {"attempt": 1})
        self.assertTrue(kwargs["ok"])
        self.assertIsNone(kwargs["error"])
        self.assertEqual(kwargs["prompt_chars"], len(client.prompts[0]))
        self.assertGreater(kwargs["prompt_chars"], 0)
        self.assertEqual(kwargs["completion_chars"], len(VALID_JSON))
        self.assertIsInstance(kwargs["latency_ms"], int)
        self.assertGreaterEqual(kwargs["latency_ms"], 0)
        # 没有 usage_metadata → 不传 usage，交给 record 按字符估算
        self.assertIsNone(kwargs["usage"])
        self.assertIsNone(kwargs["token_source"])

    # ── ② 解析失败 → 修复重试：记 2 条，第 2 条 repair=True ───────
    def test_repair_attempt_records_second_row(self):
        out, writer, client, _ = self._run([
            _response("这不是JSON"),
            _response(REPAIRED_JSON),
        ])

        self.assertEqual(out, {"ai_summary": "修好了"})
        self.assertEqual(writer.call_count, 2)
        records = [call.kwargs for call in writer.call_args_list]

        self.assertEqual(records[0]["extra"], {"attempt": 1})
        self.assertEqual(records[1]["extra"], {"attempt": 2, "repair": True})
        self.assertIs(records[1]["extra"]["repair"], True)
        for record in records:
            self.assertEqual(record["scene"], "candidate_review")
            self.assertTrue(record["ok"])
            self.assertIsNone(record["error"])

        # 第二次的 prompt 就是 repair_prompt（prompt 文本没有被改动）
        self.assertEqual(len(client.prompts), 2)
        self.assertIn("请只返回修复后的JSON对象", client.prompts[1])
        self.assertIn("这不是JSON", client.prompts[1])
        self.assertEqual(records[1]["prompt_chars"], len(client.prompts[1]))
        self.assertEqual(records[1]["completion_chars"], len(REPAIRED_JSON))
        self.assertEqual(records[0]["prompt_chars"], len(client.prompts[0]))

    # ── ③ 首次调用抛异常：记 ok=False，且按原实现降级 ─────────────
    def test_first_call_failure_records_ok_false_and_degrades(self):
        with self.assertLogs("backend.engine.screener", level="WARNING") as logs:
            out, writer, client, _ = self._run([RuntimeError("gateway 502")])

        self.assertIsNone(out)                    # 原控制流：降级为程序结论
        self.assertEqual(len(client.prompts), 1)  # 失败不触发 repair 重试
        self.assertEqual(writer.call_count, 1)
        kwargs = writer.call_args.kwargs
        self.assertFalse(kwargs["ok"])
        self.assertIn("RuntimeError", kwargs["error"])
        self.assertIn("gateway 502", kwargs["error"])
        self.assertEqual(kwargs["completion_chars"], 0)
        self.assertEqual(kwargs["extra"], {"attempt": 1})
        self.assertIsNone(kwargs["usage"])
        self.assertIsNone(kwargs["token_source"])
        self.assertTrue(any("LLM 多轮选股复核失败" in line
                            for line in logs.output))

    def test_invoke_helper_reraises_original_exception(self):
        """``_invoke_review_llm`` 记完 ok=False 后必须把原异常原样上抛。"""
        client = _FakeLLM([RuntimeError("boom")])
        writer = mock.Mock()
        with mock.patch("backend.engine.llm_usage.record", writer):
            with self.assertRaises(RuntimeError) as ctx:
                screener._invoke_review_llm(
                    client, "PROMPT", dict(LLM_CFG), {"attempt": 1})

        self.assertEqual(str(ctx.exception), "boom")
        self.assertEqual(writer.call_count, 1)
        self.assertFalse(writer.call_args.kwargs["ok"])

    # ── ④ 台账自己抛异常：评审结果完全不变 ───────────────────────
    def test_record_failure_does_not_change_review_result(self):
        out, writer, _, _ = self._run(
            [_response(VALID_JSON)],
            record_side_effect=RuntimeError("token_usage 写入爆炸"))
        self.assertEqual(out, json.loads(VALID_JSON))
        self.assertEqual(writer.call_count, 1)

        # repair 路径同样：两次记录都炸，也不影响修复后的结果
        out2, writer2, _, _ = self._run(
            [_response("坏JSON"), _response(REPAIRED_JSON)],
            record_side_effect=RuntimeError("token_usage 写入爆炸"))
        self.assertEqual(out2, {"ai_summary": "修好了"})
        self.assertEqual(writer2.call_count, 2)

    # ── ⑤ usage_metadata 有真值：透传 + token_source="provider" ──
    def test_usage_metadata_passthrough_marks_provider(self):
        usage = {"input_tokens": 1200, "output_tokens": 340}
        out, writer, _, _ = self._run(
            [_response(VALID_JSON, usage, with_usage=True)])

        self.assertEqual(out, json.loads(VALID_JSON))
        kwargs = writer.call_args.kwargs
        self.assertEqual(kwargs["usage"], usage)
        self.assertEqual(kwargs["token_source"], "provider")
        # 字符数仍如实记录，usage 只是另一路真值
        self.assertEqual(kwargs["completion_chars"], len(VALID_JSON))

    def test_usage_metadata_prompt_completion_keys(self):
        usage = {"prompt_tokens": 800, "completion_tokens": 120}
        _, writer, _, _ = self._run(
            [_response(REPAIRED_JSON, usage, with_usage=True)])
        kwargs = writer.call_args.kwargs
        self.assertEqual(kwargs["usage"], usage)
        self.assertEqual(kwargs["token_source"], "provider")

    # ── ⑥ 没有 usage_metadata：usage is None（按字符估算）─────────
    def test_without_usage_metadata_usage_is_none(self):
        _, writer, _, _ = self._run([_response(VALID_JSON)])  # 无该属性
        kwargs = writer.call_args.kwargs
        self.assertIsNone(kwargs["usage"])
        self.assertIsNone(kwargs["token_source"])
        self.assertTrue(kwargs["ok"])
        self.assertIsNone(kwargs["error"])

    def test_dirty_usage_metadata_falls_back_to_estimate(self):
        """缺一段/非数字/布尔/负数/非 dict —— 一律当没拿到，不传 usage。"""
        dirty_values = [
            {"input_tokens": "lots", "output_tokens": 10},
            {"input_tokens": 10},                                  # 缺输出段
            {"input_tokens": True, "output_tokens": 10},           # 布尔
            {"input_tokens": -1, "output_tokens": 10},             # 负数
            {"input_tokens": None, "output_tokens": None},
            types.SimpleNamespace(input_tokens=1, output_tokens=2),
            "not-a-dict",
        ]
        for value in dirty_values:
            with self.subTest(usage=value):
                _, writer, _, _ = self._run(
                    [_response(VALID_JSON, value, with_usage=True)])
                kwargs = writer.call_args.kwargs
                self.assertIsNone(kwargs["usage"])
                self.assertIsNone(kwargs["token_source"])

    # ── 附加：provider 缺失时记 "unknown"；无候选不调用也不记 ─────
    def test_provider_falls_back_to_unknown(self):
        cfg = {key: value for key, value in LLM_CFG.items()
               if key != "provider"}
        _, writer, _, _ = self._run([_response(VALID_JSON)], cfg=cfg)
        self.assertEqual(writer.call_args.kwargs["provider"], "unknown")

    def test_no_rows_does_not_call_or_record(self):
        out, writer, client, fake_cls = self._run([], rows=[])
        self.assertIsNone(out)
        self.assertEqual(fake_cls.instances, [])
        self.assertEqual(client.prompts, [])
        self.assertEqual(writer.call_count, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
