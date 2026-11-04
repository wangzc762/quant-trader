"""第二模型投票的用量记账回归：失败必须带 error，每次调用只记一条。

背景：``analyze_stock_fast`` 的双模型投票块原来在「invoke 成功但正文为空」
时会写一条 ``ok=False, completion_chars=0, error=None`` 的用量，外层 except 不
触发 —— 投票被静默跳过，事后查不到失败原因。这里直接测抽出来的
``_second_opinion``（调用 + 解析 + 记账），不联网、不碰数据库。

2026-11 起另有「持有不复核」的跳过路径：跳过一次真实的 15.4s 调用，但仍
写一条 ``scene="fast_second_skipped"`` 的用量，便于统计省掉了多少调用。跳过
只针对「持有」，且**不看置信度**（二次意见只把置信度动 ±0.05/0.10，改不了
动作，后续 ``enforce_ceiling`` 升级成买入也不看置信度）；买入/卖出是花钱的
决定，无论置信度多高都照常复核。
"""
import sys
import types
import unittest
from contextlib import ExitStack
from unittest.mock import patch

_MISSING = object()


def _patch_modules(stack, mapping):
    """只替换指定键，退出时精确还原。

    不能用 ``patch.dict("sys.modules", ...)``：它在退出时 ``clear()`` 整个字典
    再写回进入时的快照，会把窗口内新导入的模块（典型是 numpy）一并删掉，
    之后重导入会报 ``cannot load module more than once per process``，
    进而污染同进程后续测试（``test_ab_calibration`` 曾因此 3 条失败）。
    """
    original = {}
    for key, value in mapping.items():
        original[key] = sys.modules.get(key, _MISSING)
        sys.modules[key] = value

    def _restore():
        for key, value in original.items():
            if value is _MISSING:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value

    stack.callback(_restore)

from backend.engine.analyst import _second_opinion, _second_opinion_skip_reason
from backend.models import Action

ACTION_MAP = {"买入": Action.BUY, "卖出": Action.SELL, "持有": Action.HOLD}
PROMPT = "PROMPT-123"
CFG = {"provider": "opencode", "api_key": "test",
       "base_url": "https://example.invalid",
       "quick_model": "quick-model", "quick_model2": "second-model",
       "timeout_s": 60, "second_timeout_s": 20}


class _FakeLLM:
    """最小 ChatOpenAI 替身：返回给定 content，或抛给定异常。"""

    def __init__(self, content=None, error=None):
        self.content = content
        self.error = error
        self.calls = 0

    def invoke(self, prompt):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return types.SimpleNamespace(content=self.content)


class _FakeChatOpenAI:
    """``analyze_stock_fast`` 用的 ChatOpenAI 替身。

    记录每次构造的 kwargs（好断言 timeout / model），invoke 时按 ``replies``
    顺序返回 content；元素是异常则原样抛出。
    """

    instances: list = []
    replies: list = []

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs
        self.invocations = 0
        _FakeChatOpenAI.instances.append(self)

    def invoke(self, prompt):
        self.invocations += 1
        item = _FakeChatOpenAI.replies.pop(0)
        if isinstance(item, BaseException):
            raise item
        return types.SimpleNamespace(content=item)


def _fake_client(replies):
    """重置替身，返回 (替身类, 本次运行的实例列表)。"""
    _FakeChatOpenAI.instances = []
    _FakeChatOpenAI.replies = list(replies)
    return _FakeChatOpenAI, _FakeChatOpenAI.instances


class SecondOpinionUsageTests(unittest.TestCase):
    def _call(self, llm, prompt=PROMPT):
        """调 _second_opinion，返回 (结果, 异常, _record_llm 的 mock)。"""
        patcher = patch("backend.engine.analyst._record_llm")
        rec = patcher.start()
        self.addCleanup(patcher.stop)
        try:
            result, err = _second_opinion(llm, prompt, CFG, ACTION_MAP), None
        except Exception as e:  # noqa: BLE001 - 测试要把异常带出来断言
            result, err = None, e
        return result, err, rec

    # ── 1. invoke 抛异常 ──────────────────────────────────
    def test_invoke_exception_records_real_error_and_reraises(self):
        result, err, rec = self._call(_FakeLLM(error=RuntimeError("gateway 502")))
        self.assertIsNone(result)
        self.assertIsInstance(err, RuntimeError)
        self.assertEqual(str(err), "gateway 502")
        rec.assert_called_once()                     # 只记一条
        args = rec.call_args.args
        self.assertEqual(args[0], "second-model")
        self.assertEqual(args[2], "fast_second")
        self.assertEqual(args[4], len(PROMPT))       # prompt_chars
        self.assertEqual(args[5], 0)                 # completion_chars
        self.assertFalse(args[6])                    # ok
        self.assertEqual(args[7], "gateway 502")      # error = 真实异常文本
        self.assertGreaterEqual(int(args[3]), 0)      # latency_ms 是真实耗时

    # ── 2. 空正文（None / 空串 / 纯空白）──────────────────
    def test_empty_body_records_reason_and_raises_value_error(self):
        for content in (None, "", "   \n"):
            with self.subTest(content=content):
                result, err, rec = self._call(_FakeLLM(content=content))
                self.assertIsNone(result)
                self.assertIsInstance(err, ValueError)
                self.assertEqual(str(err), "模型返回空正文")
                rec.assert_called_once()
                args = rec.call_args.args
                self.assertEqual(args[5], 0)
                self.assertFalse(args[6])
                self.assertEqual(args[7], "模型返回空正文")

    # ── 3a. 非空但完全不是 JSON ───────────────────────────
    def test_unparsable_body_records_parse_error(self):
        body = "抱歉，我不能给出投资建议。"
        result, err, rec = self._call(_FakeLLM(content=body))
        self.assertIsNone(result)
        self.assertIsInstance(err, ValueError)
        self.assertEqual(str(err), "解析失败：无有效交易决策")
        rec.assert_called_once()
        args = rec.call_args.args
        self.assertEqual(args[5], len(body))          # 正文长度照实记
        self.assertFalse(args[6])
        self.assertEqual(args[7], "解析失败：无有效交易决策")

    # ── 3b. JSON 合法但 action 不在映射里 ─────────────────
    def test_invalid_action_records_parse_error(self):
        body = '{"action": "加仓", "confidence": 0.8}'
        result, err, rec = self._call(_FakeLLM(content=body))
        self.assertIsNone(result)
        self.assertIsInstance(err, ValueError)
        self.assertEqual(str(err), "解析失败：无有效交易决策")
        rec.assert_called_once()
        args = rec.call_args.args
        self.assertEqual(args[5], len(body))
        self.assertFalse(args[6])
        self.assertEqual(args[7], "解析失败：无有效交易决策")

    # ── 4. 正常 JSON：ok=True 且不传 error ────────────────
    def test_success_records_ok_without_error(self):
        body = '```json\n{"action": "买入", "confidence": 0.7, "reasoning": "ok"}\n```'
        result, err, rec = self._call(_FakeLLM(content=body))
        self.assertIsNone(err)
        self.assertEqual(result[0], Action.BUY)
        self.assertEqual(result[1], body)
        rec.assert_called_once()
        args, kwargs = rec.call_args
        self.assertEqual(args[5], len(body))
        self.assertTrue(args[6])
        self.assertEqual(len(args), 7)                # 成功路径不传 error
        self.assertNotIn("error", kwargs)

    def test_success_latency_measured_from_before_invoke(self):
        # 时钟：invoke 前 100.0，invoke 后 100.25 → 250ms（原来 _t0 就在 invoke 前）
        with patch("backend.engine.analyst.time.time", side_effect=[100.0, 100.25]):
            _llm = _FakeLLM(content='{"action": "持有", "confidence": 0.5}')
            patcher = patch("backend.engine.analyst._record_llm")
            rec = patcher.start()
            self.addCleanup(patcher.stop)
            _second_opinion(_llm, PROMPT, CFG, ACTION_MAP)
        self.assertEqual(rec.call_args.args[3], 250.0)


class SecondOpinionSkipRuleTests(unittest.TestCase):
    """跳过规则本身：只看动作，不看置信度。"""

    def test_hold_skips_at_any_confidence(self):
        # 0.55（低于 0.6）和 0.72 一样都跳过：置信度不再参与判断
        for conf in (0.0, 0.55, 0.6, 0.72, 0.85, 0.99):
            with self.subTest(confidence=conf):
                reason = _second_opinion_skip_reason(Action.HOLD, conf)
                self.assertTrue(reason)
                self.assertNotIn("0.7", reason)   # 原因文本里不再有旧门槛

    def test_buy_and_sell_never_skip(self):
        for action in (Action.BUY, Action.SELL):
            for conf in (0.0, 0.55, 0.85, 1.0):
                with self.subTest(action=action, confidence=conf):
                    self.assertIsNone(
                        _second_opinion_skip_reason(action, conf))


class SecondOpinionIntegrationTests(unittest.TestCase):
    """analyze_stock_fast：第二模型的调用 / 跳过都要在 token_usage 里留痕。

    ``_record_llm`` 不 mock —— 只拦 ``llm_usage.record``，这样断言的是真正
    写进 token_usage 的字段（含 ``error is None``）。
    """

    def _run(self, replies, cfg=None):
        """跑一次 analyze_stock_fast，返回 (signal, usage mock, 客户端实例)。"""
        client, instances = _fake_client(replies)
        cfg = dict(cfg or CFG)
        stack = ExitStack()
        self.addCleanup(stack.close)
        _patch_modules(stack,
                       {"langchain_openai": types.SimpleNamespace(ChatOpenAI=client)})
        stack.enter_context(
            patch("backend.engine.analyst.get_llm_config", return_value=cfg))
        stack.enter_context(patch("backend.engine.analyst._set_env"))
        usage = stack.enter_context(patch("backend.engine.llm_usage.record"))
        stack.enter_context(patch("backend.engine.qbot_strategies.evaluate_symbol",
                                  return_value={"score": 0.5}))
        stack.enter_context(patch("backend.engine.news_sentiment.score_news_sentiment",
                                  return_value={}))
        stack.enter_context(patch("backend.feed.get_batch_quotes", return_value={}))
        stack.enter_context(patch("backend.engine.signal_history.for_prompt",
                                  return_value=[]))
        stack.enter_context(patch("backend.engine.analyst._review_calibration",
                                  return_value=""))
        from backend.engine import analyst
        signal = analyst.analyze_stock_fast("512800", instrument_type="etf_sector")
        return signal, usage, instances

    @staticmethod
    def _by_scene(usage, scene):
        return [c.kwargs for c in usage.call_args_list
                if c.kwargs.get("scene") == scene]

    # ── 第二模型失败：不影响主模型结论 ────────────────────
    def test_empty_second_opinion_warns_and_keeps_first_model_result(self):
        # 买入一律复核（跳过只针对持有，且不看置信度）→ 照常调用
        with self.assertLogs("backend.engine.analyst", level="WARNING") as logs:
            signal, usage, instances = self._run([
                '{"action":"买入","confidence":0.7,"reasoning":"快速模型结论"}',
                "",                                       # 第二模型空正文
            ])

        self.assertEqual(len(instances), 2)               # 主模型 + 第二模型
        self.assertNotIn("第二模型", signal.reasoning)     # 投票确实被跳过
        self.assertTrue(any("第二模型失败" in line and "模型返回空正文" in line
                            for line in logs.output))
        second = self._by_scene(usage, "fast_second")
        self.assertEqual(len(second), 1)                  # 每次调用只记一条
        self.assertFalse(second[0]["ok"])
        self.assertEqual(second[0]["error"], "模型返回空正文")
        self.assertEqual(second[0]["completion_chars"], 0)

    # ── 第二模型成功且一致：只记一条 ok=True ──────────────
    def test_agreeing_second_opinion_bumps_confidence_and_records_ok(self):
        """成功路径：只记一条 ok=True（不传 error），一致照旧 +0.05。

        卖出 0.55：跳过只针对持有，卖出不看置信度、一律复核。用卖出而不是
        买入，是因为买入会被 ``enforce_floor`` 按评分降级、置信度被压到 0.5，
        遮住「+0.05」本身。
        """
        signal, usage, instances = self._run([
            '{"action":"卖出","confidence":0.55,"reasoning":"主模型结论"}',
            '{"action":"卖出","confidence":0.9,"reasoning":"第二模型"}',
        ])

        self.assertEqual(len(instances), 2)
        self.assertEqual(signal.action, Action.SELL)
        self.assertIn("结论一致，+0.05", signal.reasoning)
        self.assertAlmostEqual(signal.confidence, 0.60)   # 0.55 + 0.05
        second = self._by_scene(usage, "fast_second")
        self.assertEqual(len(second), 1)
        self.assertTrue(second[0]["ok"])
        self.assertIsNone(second[0]["error"])
        self.assertEqual(self._by_scene(usage, "fast_second_skipped"), [])

    # ── B/新增：持有 + 0.72 跳过二次意见 ─────────────────
    def test_hold_at_0_72_skips_second_opinion(self):
        signal, usage, instances = self._run(
            ['{"action":"持有","confidence":0.72,"reasoning":"继续持有"}'])

        self.assertEqual(len(instances), 1)               # 只构造主模型客户端
        self.assertEqual(instances[0].kwargs["model"], "quick-model")
        self.assertIn("结论为持有", signal.reasoning)
        self.assertIn("第二模型复核不影响动作", signal.reasoning)
        self.assertIn("已跳过", signal.reasoning)
        self.assertNotIn("0.7", signal.reasoning)         # 不再留旧门槛字样

        self.assertEqual(self._by_scene(usage, "fast_second"), [])
        skipped = self._by_scene(usage, "fast_second_skipped")
        self.assertEqual(len(skipped), 1)                 # 且仅一条跳过记录
        self.assertEqual(skipped[0]["model"], "second-model")
        self.assertEqual(skipped[0]["latency_ms"], 0)
        self.assertEqual(skipped[0]["completion_chars"], 0)
        self.assertTrue(skipped[0]["ok"])
        self.assertIsNone(skipped[0]["error"])

    # ── 新增：持有 + 0.55（低于 0.6）同样跳过 ──────────────
    def test_hold_at_0_55_skips_second_opinion(self):
        signal, usage, instances = self._run(
            ['{"action":"持有","confidence":0.55,"reasoning":"拿着"}'])

        self.assertEqual(len(instances), 1)
        self.assertIn("结论为持有", signal.reasoning)
        self.assertIn("已跳过", signal.reasoning)
        self.assertNotIn("0.7", signal.reasoning)
        skipped = self._by_scene(usage, "fast_second_skipped")
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["model"], "second-model")
        self.assertTrue(skipped[0]["ok"])
        self.assertEqual(self._by_scene(usage, "fast_second"), [])

    # ── B/新增：买入 + 0.85 照常复核（花钱的决定不复用跳过规则）──
    def test_buy_at_0_85_still_consults_second_opinion(self):
        signal, usage, instances = self._run([
            '{"action":"买入","confidence":0.85,"reasoning":"买入"}',
            '{"action":"买入","confidence":0.9,"reasoning":"第二模型"}',
        ])

        self.assertEqual(len(instances), 2)
        self.assertEqual(instances[1].kwargs["model"], "second-model")
        self.assertIn("结论一致，+0.05", signal.reasoning)
        self.assertEqual(self._by_scene(usage, "fast_second_skipped"), [])
        self.assertEqual(len(self._by_scene(usage, "fast_second")), 1)

    # ── A/新增：二次意见用独立短超时，主模型仍用 timeout_s ──
    def test_second_opinion_uses_short_timeout_and_disables_sdk_retry(self):
        _signal, _usage, instances = self._run([
            '{"action":"买入","confidence":0.65}',
            '{"action":"买入","confidence":0.8}',
        ])

        self.assertEqual(len(instances), 2)
        self.assertEqual(instances[0].kwargs["timeout"], 60)   # 主模型 timeout_s
        self.assertEqual(instances[1].kwargs["timeout"], 20)   # second_timeout_s
        self.assertEqual(instances[0].kwargs["max_retries"], 0)
        self.assertEqual(instances[1].kwargs["max_retries"], 0)


if __name__ == "__main__":
    unittest.main()
