"""日报邮件正文（``_llm_html``）的 LLM 成本计量回归。

背景：``_llm_html`` 里那次 ``ChatOpenAI(...).invoke(prompt)`` 此前没有进
``token_usage`` 台账 —— 全仓只有分析调用记账，邮件正文的 token 成本在报表里
完全不可见。本文件只验这次「旁路计量」：

1. 成功调用只记 1 条，字段对得上（scene=``email_digest`` / model / provider /
   字符数 / 延迟）；
2. ``invoke`` 抛异常 → 记 ``ok=False`` + 截断到 200 字符的 error，异常仍按原
   路径抛（``send_analysis_email`` 里照旧捕获并降级成模板 HTML）；
3. ``llm_usage.record`` 自己抛异常 → 返回值/发信行为不变（计量不能影响主流程）；
4. 带 / 不带 ``usage_metadata`` → 完整才传 ``usage`` + ``token_source="provider"``，
   缺失或只有半截就不传（按字符估算）；
5. ``_llm_html`` 只有这一处 LLM 调用（grep 确认：文件里 ``ChatOpenAI(`` 与
   ``llm.invoke`` 各一处）→ 总记录条数恒为 1。

不联网、不连库、不发信：``langchain_openai`` 与 ``llm_usage.record`` 全部打桩。
"""
import sys
import types
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from backend import config
from backend.engine import email_sender

_MISSING = object()

RAW_HTML = ('<div><b>今日市场简评</b>：观望为主。<br>'
            '置信度与风险评分的解释。</div>')
LLM_CFG = {
    "provider": "opencode",
    "quick_model": "deepseek-v4-flash",
    "base_url": "https://example.invalid/v1",
    "api_key": "test-key",
    "extra_headers": {"x-opencode-session": "test-session"},
}
SIGNAL = {
    "stock_code": "600519", "candidate_name": "贵州茅台", "action": "买入",
    "confidence": 0.72, "risk_score": 0.31, "target_price": 1800.0,
    "passed_risk": True, "reasoning": "AI 分析的原始结论",
}


def _patch_modules(stack, mapping):
    """只替换指定模块，退出时精确还原。

    不用 ``patch.dict(sys.modules, ...)``：它退出时 ``clear()`` 整个字典再写回
    进入时的快照，会把窗口内新导入的模块（典型是 numpy）一并删掉，之后重导入
    会报 ``cannot load module more than once per process``，污染同进程后续
    测试（踩坑记录见 ``test_fast_second_usage._patch_modules``）。
    """
    original = {key: sys.modules.get(key, _MISSING) for key in mapping}

    def _restore():
        for key, value in original.items():
            if value is _MISSING:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value

    stack.callback(_restore)
    sys.modules.update(mapping)


class _FakeChatOpenAI:
    """ChatOpenAI 替身：记录构造 kwargs 与 invoke 的 prompt，按队列回放结果。"""

    instances: list = []
    replies: list = []
    prompts: list = []

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs
        self.invocations = 0
        _FakeChatOpenAI.instances.append(self)

    def invoke(self, prompt):
        self.invocations += 1
        _FakeChatOpenAI.prompts.append(prompt)
        reply = _FakeChatOpenAI.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply


def _response(content, usage_metadata=_MISSING):
    """模型响应替身；不传 ``usage_metadata`` 时连属性都不给（老 SDK 的形态）。"""
    resp = types.SimpleNamespace(content=content)
    if usage_metadata is not _MISSING:
        resp.usage_metadata = usage_metadata
    return resp


class _EmailDigestBase(unittest.TestCase):
    """公共夹具：打桩 LLM 客户端 / config / ``llm_usage.record``。"""

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self._stack = stack

        _FakeChatOpenAI.instances = []
        _FakeChatOpenAI.replies = []
        _FakeChatOpenAI.prompts = []
        _patch_modules(stack, {"langchain_openai": types.SimpleNamespace(
            ChatOpenAI=_FakeChatOpenAI)})

        # ``_llm_html`` 用的是函数内 ``from backend.config import ...``，
        # 所以打在 config 模块的属性上就能截住。
        stack.enter_context(patch.object(config, "get_config", return_value={}))
        stack.enter_context(patch.object(config, "get_llm_config",
                                         return_value=dict(LLM_CFG)))
        self.record = stack.enter_context(
            patch("backend.engine.llm_usage.record"))

    def _run(self, response=None, error=None):
        """跑一次 ``_llm_html``，返回 ``(html 或 None, 异常或 None)``。"""
        _FakeChatOpenAI.replies = [error if error is not None else response]
        try:
            html = email_sender._llm_html(
                [dict(SIGNAL)], [dict(SIGNAL)], "sim", "模拟",
                "2026年11月04日 08:40")
        except Exception as exc:  # noqa: BLE001 - 用例要把异常带出来断言
            return None, exc
        return html, None

    def _sent_email_kwargs(self):
        """真实走 ``send_analysis_email``：只拦 SMTP，返回发信 kwargs。"""
        with patch.object(email_sender, "is_enabled", return_value=True), \
                patch.object(email_sender, "_cfg", return_value={
                    "sender": "s", "password": "p", "receiver": "r"}), \
                patch.object(email_sender, "_smtp_send") as smtp:
            sent = email_sender.send_analysis_email(
                [dict(SIGNAL)], "sim", {"screened": False, "queued": 1})
        self.assertTrue(sent)
        return smtp.call_args.kwargs


class EmailDigestUsageTest(_EmailDigestBase):
    """① 成功路径：只记 1 条且字段正确；⑤ 总记录条数。"""

    def test_success_records_one_document_with_fields(self):
        html, err = self._run(_response(RAW_HTML))
        self.assertIsNone(err)

        self.assertEqual(len(self.record.call_args_list), 1)
        kw = self.record.call_args.kwargs
        self.assertEqual(kw["scene"], "email_digest")
        self.assertEqual(kw["model"], "deepseek-v4-flash")
        self.assertEqual(kw["provider"], "opencode")
        self.assertEqual(kw["prompt_chars"], len(_FakeChatOpenAI.prompts[0]))
        self.assertEqual(kw["completion_chars"], len(RAW_HTML))
        self.assertTrue(kw["ok"])
        self.assertIsNone(kw["error"])
        self.assertIsInstance(kw["latency_ms"], int)
        self.assertGreaterEqual(kw["latency_ms"], 0)

        # 计量是旁路：返回结构仍是 _wrap 过的完整 HTML（内容没被改动）。
        self.assertIn("<html>", html)
        self.assertIn("今日市场简评", html)

    def test_latency_ms_comes_from_monotonic_clock(self):
        _FakeChatOpenAI.replies = [_response(RAW_HTML)]
        with patch("backend.engine.email_sender.time.monotonic",
                   side_effect=[100.0, 100.25]):
            email_sender._llm_html([dict(SIGNAL)], [dict(SIGNAL)],
                                   "sim", "模拟", "2026年11月04日 08:40")
        self.assertEqual(self.record.call_args.kwargs["latency_ms"], 250)

    def test_single_llm_call_yields_single_record(self):
        """⑤ 函数里只有一处 LLM 调用：一次 _llm_html = 一次 invoke = 一条记录。"""
        _FakeChatOpenAI.replies = [_response(RAW_HTML)]
        html = email_sender._llm_html([dict(SIGNAL)], [dict(SIGNAL)],
                                      "sim", "模拟", "2026年11月04日 08:40")
        self.assertIn("今日市场简评", html)
        self.assertEqual(len(_FakeChatOpenAI.instances), 1)   # 客户端只建一次
        self.assertEqual(_FakeChatOpenAI.instances[0].invocations, 1)
        self.assertEqual(len(self.record.call_args_list), 1)  # 只记 1 条


class EmailDigestUsageFailureTest(_EmailDigestBase):
    """② ``invoke`` 抛异常：记 ``ok=False``，异常仍按原路径传播/降级。"""

    def test_invoke_error_records_ok_false_and_reraises(self):
        html, err = self._run(error=RuntimeError("gateway 502"))
        self.assertIsNone(html)
        self.assertIsInstance(err, RuntimeError)
        self.assertEqual(str(err), "gateway 502")

        self.assertEqual(len(self.record.call_args_list), 1)
        kw = self.record.call_args.kwargs
        self.assertFalse(kw["ok"])
        self.assertEqual(kw["error"], "RuntimeError: gateway 502")
        self.assertEqual(kw["completion_chars"], 0)
        self.assertEqual(kw["prompt_chars"], len(_FakeChatOpenAI.prompts[0]))
        self.assertNotIn("usage", kw)          # 没有响应就没有 provider 用量

    def test_error_is_truncated_to_200_chars(self):
        _, err = self._run(error=RuntimeError("x" * 500))
        self.assertIsInstance(err, RuntimeError)
        error = self.record.call_args.kwargs["error"]
        self.assertEqual(len(error), 200)
        self.assertTrue(error.startswith("RuntimeError: "))

    def test_send_analysis_email_still_falls_back_to_template(self):
        """原路径不变：异常冒泡 → send_analysis_email 捕获 → 模板 HTML 照发。"""
        _FakeChatOpenAI.replies = [RuntimeError("gateway 502")]
        kwargs = self._sent_email_kwargs()          # 内部断言返回 True

        self.assertEqual(len(self.record.call_args_list), 1)
        self.assertFalse(self.record.call_args.kwargs["ok"])
        self.assertIn("今日概况", kwargs["html"])     # 模板兜底
        self.assertNotIn("今日市场简评", kwargs["html"])


class EmailDigestUsageIsolationTest(_EmailDigestBase):
    """③ ``llm_usage.record`` 自身抛异常：不影响返回值与发信。"""

    def test_record_exception_does_not_change_result(self):
        self.record.side_effect = RuntimeError("mongo down")
        with self.assertLogs("backend.engine.email_sender", level="DEBUG") as logs:
            html, err = self._run(_response(RAW_HTML))

        self.assertIsNone(err)
        self.assertIn("<html>", html)
        self.assertIn("今日市场简评", html)
        self.assertTrue(any("用量记录失败" in line for line in logs.output))

    def test_record_exception_does_not_change_email_sending(self):
        self.record.side_effect = RuntimeError("mongo down")
        _FakeChatOpenAI.replies = [_response(RAW_HTML)]
        kwargs = self._sent_email_kwargs()          # 内部断言返回 True

        self.assertIn("今日市场简评", kwargs["html"])
        self.assertIn("<html>", kwargs["html"])


class EmailDigestUsageMetaTest(_EmailDigestBase):
    """④ ``usage_metadata``：完整才传 usage + provider，否则按字符估算。"""

    def test_input_output_tokens_forwarded_as_provider(self):
        usage = {"input_tokens": 1200, "output_tokens": 340,
                 "total_tokens": 1540}
        html, err = self._run(_response(RAW_HTML, usage_metadata=usage))
        self.assertIsNone(err)
        kw = self.record.call_args.kwargs
        self.assertEqual(kw["usage"], usage)
        self.assertEqual(kw["token_source"], "provider")
        self.assertEqual(kw["completion_chars"], len(RAW_HTML))  # 仍在

    def test_prompt_completion_tokens_forwarded_as_provider(self):
        usage = {"prompt_tokens": 900, "completion_tokens": 120}
        _, err = self._run(_response(RAW_HTML, usage_metadata=usage))
        self.assertIsNone(err)
        kw = self.record.call_args.kwargs
        self.assertEqual(kw["usage"], usage)
        self.assertEqual(kw["token_source"], "provider")

    def test_missing_usage_metadata_falls_back_to_estimate(self):
        for metadata in (_MISSING, None, {}):
            with self.subTest(usage_metadata=metadata):
                self.record.reset_mock()
                _, err = self._run(_response(RAW_HTML,
                                             usage_metadata=metadata))
                self.assertIsNone(err)
                kw = self.record.call_args.kwargs
                # 不传 usage，也不标 token_source → record 自己按字符估算。
                self.assertNotIn("usage", kw)
                self.assertNotIn("token_source", kw)

    def test_partial_usage_metadata_is_not_forwarded(self):
        for usage in ({"input_tokens": 10}, {"output_tokens": 3},
                      {"total_tokens": 13}):
            with self.subTest(usage=usage):
                self.record.reset_mock()
                _, err = self._run(_response(RAW_HTML, usage_metadata=usage))
                self.assertIsNone(err)
                self.assertNotIn("usage", self.record.call_args.kwargs)

    def test_empty_provider_is_recorded_as_unknown(self):
        with patch.object(config, "get_llm_config",
                          return_value={**LLM_CFG, "provider": ""}):
            _, err = self._run(_response(RAW_HTML))
        self.assertIsNone(err)
        self.assertEqual(self.record.call_args.kwargs["provider"], "unknown")


if __name__ == "__main__":
    unittest.main(verbosity=2)
