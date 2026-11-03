"""第二模型投票的用量记账回归：失败必须带 error，且每次调用只记一条。

背景：``analyze_stock_fast`` 的双模型投票块原来在「invoke 成功但正文为空」
时会写一条 ``ok=False, completion_chars=0, error=None`` 的用量，外层 except 不
触发 —— 投票被静默跳过，事后查不到失败原因。这里直接测抽出来的
``_second_opinion``（调用 + 解析 + 记账），不联网、不碰数据库。
"""
import types
import unittest
from unittest.mock import patch

from backend.engine.analyst import _second_opinion
from backend.models import Action

ACTION_MAP = {"买入": Action.BUY, "卖出": Action.SELL, "持有": Action.HOLD}
PROMPT = "PROMPT-123"
CFG = {"provider": "opencode", "api_key": "test",
       "base_url": "https://example.invalid", "quick_model2": "second-model"}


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


class SecondOpinionIntegrationTests(unittest.TestCase):
    """analyze_stock_fast：第二模型空正文要落 warning，且不影响主模型结论。"""

    def test_empty_second_opinion_warns_and_keeps_first_model_result(self):
        from backend.engine import analyst

        class _Client:
            calls = 0

            def __init__(self, *a, **kw):
                pass

            def invoke(self, prompt):
                _Client.calls += 1
                if _Client.calls == 1:
                    return types.SimpleNamespace(
                        content='{"action":"买入","confidence":0.7,'
                                '"reasoning":"快速模型结论"}')
                return types.SimpleNamespace(content="")      # 第二模型空正文

        cfg = {"provider": "opencode", "api_key": "test",
               "base_url": "https://example.invalid",
               "quick_model": "quick-model", "quick_model2": "second-model"}
        fake_mod = types.SimpleNamespace(ChatOpenAI=_Client)
        with patch.dict("sys.modules", {"langchain_openai": fake_mod}), \
                patch("backend.engine.analyst.get_llm_config", return_value=cfg), \
                patch("backend.engine.analyst._set_env"), \
                patch("backend.engine.analyst._record_llm") as rec, \
                patch("backend.engine.qbot_strategies.evaluate_symbol",
                      return_value={"score": 0.5}), \
                patch("backend.engine.news_sentiment.score_news_sentiment",
                      return_value={}), \
                patch("backend.feed.get_batch_quotes", return_value={}), \
                patch("backend.engine.signal_history.for_prompt", return_value=[]), \
                patch("backend.engine.analyst._review_calibration", return_value=""), \
                self.assertLogs("backend.engine.analyst", level="WARNING") as logs:
            signal = analyst.analyze_stock_fast("512800", instrument_type="etf_sector")

        self.assertEqual(_Client.calls, 2)                    # 主模型 + 第二模型
        self.assertNotIn("第二模型", signal.reasoning)         # 投票确实被跳过
        self.assertTrue(any("第二模型失败" in line and "模型返回空正文" in line
                            for line in logs.output))
        second = [c for c in rec.call_args_list if c.args[2] == "fast_second"]
        self.assertEqual(len(second), 1)                      # 每次调用只记一条
        self.assertFalse(second[0].args[6])
        self.assertEqual(second[0].args[7], "模型返回空正文")

    def test_agreeing_second_opinion_bumps_confidence_and_records_ok(self):
        """成功路径：只记一条 ok=True（不传 error），一致照旧 +0.05。"""
        from backend.engine import analyst

        class _Client:
            calls = 0

            def __init__(self, *a, **kw):
                pass

            def invoke(self, prompt):
                _Client.calls += 1
                if _Client.calls == 1:
                    return types.SimpleNamespace(
                        content='{"action":"持有","confidence":0.7,'
                                '"reasoning":"主模型结论"}')
                return types.SimpleNamespace(
                    content='{"action":"持有","confidence":0.9,"reasoning":"第二模型"}')

        cfg = {"provider": "opencode", "api_key": "test",
               "base_url": "https://example.invalid",
               "quick_model": "quick-model", "quick_model2": "second-model"}
        with patch.dict("sys.modules",
                        {"langchain_openai": types.SimpleNamespace(ChatOpenAI=_Client)}), \
                patch("backend.engine.analyst.get_llm_config", return_value=cfg), \
                patch("backend.engine.analyst._set_env"), \
                patch("backend.engine.analyst._record_llm") as rec, \
                patch("backend.engine.qbot_strategies.evaluate_symbol",
                      return_value={"score": 0.5}), \
                patch("backend.engine.news_sentiment.score_news_sentiment",
                      return_value={}), \
                patch("backend.feed.get_batch_quotes", return_value={}), \
                patch("backend.engine.signal_history.for_prompt", return_value=[]), \
                patch("backend.engine.analyst._review_calibration", return_value=""):
            signal = analyst.analyze_stock_fast("512800", instrument_type="etf_sector")

        self.assertEqual(signal.action, Action.HOLD)
        self.assertIn("结论一致，+0.05", signal.reasoning)
        self.assertAlmostEqual(signal.confidence, 0.75)         # 0.7 + 0.05
        second = [c for c in rec.call_args_list if c.args[2] == "fast_second"]
        self.assertEqual(len(second), 1)
        self.assertTrue(second[0].args[6])
        self.assertEqual(len(second[0].args), 7)                # error 不传


if __name__ == "__main__":
    unittest.main()
