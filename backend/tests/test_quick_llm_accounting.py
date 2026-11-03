"""``_invoke_quick_llm`` 的用量记账回归：一次尝试只写一条 token_usage。

背景：原来 invoke 成功就先无条件记一条 ``ok=True``，随后「空正文」「非法
action」抛错又被 ``except`` 补记一条 ``ok=False`` —— 一次失败写两行用量，
``prompt_chars`` 被重复计费，成功率也被稀释。现在记账挪到「结果确定之后」：

- 成功：``ok=True, completion_chars=len(content)``，不传 error；
- invoke 抛异常：``ok=False, completion_chars=0, error=str(e)[:200]``；
- 空正文：``ok=False, completion_chars=0, error="模型返回空正文"``；
- action 非法：``ok=False, completion_chars=len(content),
  error="模型未返回有效交易决策"``。

不联网：``langchain_openai`` 用假的模块顶掉（同目录其它测试的做法）。

跑法：``python -m unittest backend.tests.test_quick_llm_accounting -v``
"""
import types
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from backend.engine.analyst import _invoke_quick_llm

PROMPT = "PROMPT-abc"
GOOD = '{"action":"买入","confidence":0.7,"reasoning":"ok"}'
BAD_ACTION = '{"action":"加仓","confidence":0.8}'
CFG = {"provider": "opencode", "api_key": "test",
       "base_url": "https://example.invalid",
       "quick_model": "quick-model", "quick_model2": "second-model",
       "timeout_s": 60, "second_timeout_s": 20}
CFG_SINGLE = {"provider": "opencode", "api_key": "test",
              "base_url": "https://example.invalid",
              "quick_model": "quick-model",
              "timeout_s": 60, "second_timeout_s": 20}


def _fake_langchain(replies):
    """假 ChatOpenAI：按 replies 顺序返回 content / 抛异常，记录构造参数。"""

    class _Client:
        instances = []

        def __init__(self, *args, **kwargs):
            self.kwargs = kwargs
            self.calls = 0
            _Client.instances.append(self)

        def invoke(self, prompt):
            self.calls += 1
            item = replies.pop(0)
            if isinstance(item, BaseException):
                raise item
            return types.SimpleNamespace(content=item)

    return types.SimpleNamespace(ChatOpenAI=_Client), _Client


class QuickLLMAccountingTests(unittest.TestCase):
    def _run(self, replies, cfg=None, retry=None):
        """调 _invoke_quick_llm，返回 (结果, _record_llm 的 call 列表, 客户端类)。"""
        fake_mod, client = _fake_langchain(list(replies))
        with ExitStack() as stack:
            stack.enter_context(patch.dict("sys.modules",
                                           {"langchain_openai": fake_mod}))
            rec = stack.enter_context(
                patch("backend.engine.analyst._record_llm"))
            stack.enter_context(patch("backend.engine.analyst.time.sleep"))
            if retry is not None:
                stack.enter_context(
                    patch("backend.engine.analyst.QUICK_LLM_RETRY", retry))
            result = _invoke_quick_llm(PROMPT, dict(cfg or CFG))
        return result, list(rec.call_args_list), client

    # ── 1. 一次成功：恰好 1 条 ok=True，且不传 error ──────────
    def test_single_success_records_exactly_one_ok_row(self):
        result, calls, _client = self._run([GOOD])

        self.assertEqual(result, ({"action": "买入", "confidence": 0.7,
                                   "reasoning": "ok"}, "quick-model", ""))
        self.assertEqual(len(calls), 1)
        args, kwargs = calls[0]
        self.assertEqual(args[0], "quick-model")
        self.assertEqual(args[2], "fast_quick")
        self.assertGreaterEqual(args[3], 0)              # latency_ms
        self.assertEqual(args[4], len(PROMPT))
        self.assertEqual(args[5], len(GOOD))             # completion_chars
        self.assertTrue(args[6])
        self.assertEqual(len(args), 7)                   # 成功不传 error
        self.assertNotIn("error", kwargs)

    # ── 2. 第一次空正文、第二次成功：2 条，一败一成 ──────────
    def test_empty_body_then_success_records_two_rows(self):
        result, calls, client = self._run(["", GOOD])

        self.assertEqual(result[1], "quick-model")
        self.assertEqual(result[2], "")
        self.assertEqual(len(client.instances), 2)        # 同一模型重试 → 2 个客户端
        self.assertEqual(len(calls), 2)

        failed = calls[0].args
        self.assertFalse(failed[6])
        self.assertEqual(failed[5], 0)                   # 空正文 → completion 0
        self.assertEqual(failed[7], "模型返回空正文")

        ok = calls[1].args
        self.assertTrue(ok[6])
        self.assertEqual(ok[5], len(GOOD))
        self.assertEqual(len(ok), 7)

    # ── 3. action 非法：1 条，completion_chars 照实记 ────────
    def test_invalid_action_records_one_failed_row(self):
        # 只有 1 次尝试时才能断言「1 条」：QUICK_LLM_RETRY 降到 1 且不配
        # quick_model2 → attempts 就只剩主模型一次。
        result, calls, _client = self._run([BAD_ACTION],
                                           cfg=CFG_SINGLE, retry=1)

        self.assertEqual(result, (None, "", "模型未返回有效交易决策"))
        self.assertEqual(len(calls), 1)
        args = calls[0].args
        self.assertEqual(args[0], "quick-model")
        self.assertEqual(args[2], "fast_quick")
        self.assertFalse(args[6])
        self.assertEqual(args[5], len(BAD_ACTION))       # 有正文，照实记
        self.assertEqual(args[7], "模型未返回有效交易决策")

    # ── 4. 全部失败（3 次）：3 条，全 ok=False ──────────────
    def test_all_attempts_failing_records_one_row_each(self):
        result, calls, _client = self._run([
            RuntimeError("gateway 502"),
            RuntimeError("gateway 503"),
            RuntimeError("gateway 504"),
        ])

        self.assertEqual(result, (None, "", "gateway 504"))
        self.assertEqual(len(calls), 3)                   # 2 次主模型 + 1 次 fallback
        self.assertEqual([c.args[0] for c in calls],
                         ["quick-model", "quick-model", "second-model"])
        self.assertEqual([c.args[7] for c in calls],
                         ["gateway 502", "gateway 503", "gateway 504"])
        for call in calls:
            self.assertFalse(call.args[6])
            self.assertEqual(call.args[5], 0)

    # ── 5. 超时仍跳到下一个不同模型（重构不许改坏重试路径）──
    def test_timeout_skips_straight_to_next_model(self):
        result, calls, _client = self._run(
            [TimeoutError("read timed out"), GOOD], cfg=CFG)

        self.assertEqual(len(calls), 2)
        self.assertEqual([c.args[0] for c in calls],
                         ["quick-model", "second-model"])
        self.assertFalse(calls[0].args[6])
        self.assertTrue(calls[1].args[6])
        self.assertEqual(result[1], "second-model")


if __name__ == "__main__":
    unittest.main()
