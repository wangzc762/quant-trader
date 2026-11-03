"""LLM 调用的超时与重试策略。

2026-11-03 生产证据：qwen3.8-max 单次 21 秒失败、deepseek 4.25 秒成功；
而 `_invoke_quick_llm` 原先对主模型重试 2 次、`ChatOpenAI` 又没传 timeout，
主模型抽风时一只标的要白等 40+ 秒。这里锁住三件事：

1. `timeout_s` 从配置读出来并传给客户端（默认 60）；
2. 超时类错误不在同一个模型上重试，直接换下一个模型；
3. 非超时错误仍然按原来的次数重试（避免把偶发 5xx 直接丢掉）。
"""
import sys
import types
import unittest
from unittest import mock

from backend.engine import analyst


class _Msg:
    def __init__(self, content):
        self.content = content


class _FakeChatOpenAI:
    """按模型名返回不同行为的假客户端。"""

    calls = []
    behavior = {}

    def __init__(self, model=None, **kwargs):
        self.model = model
        self.kwargs = kwargs
        _FakeChatOpenAI.calls.append((model, kwargs))

    def invoke(self, prompt):
        action = _FakeChatOpenAI.behavior.get(self.model, "ok")
        if action == "timeout":
            raise TimeoutError("Request timed out.")
        if action == "error":
            raise ValueError("bad gateway 502")
        return _Msg('{"action": "持有", "reasoning": "x", "confidence": 0.5}')


def _fake_module():
    mod = types.ModuleType("langchain_openai")
    mod.ChatOpenAI = _FakeChatOpenAI
    return mod


class TimeoutRetryTest(unittest.TestCase):
    def setUp(self):
        _FakeChatOpenAI.calls = []
        _FakeChatOpenAI.behavior = {}
        self._mods = mock.patch.dict(sys.modules, {"langchain_openai": _fake_module()})
        self._mods.start()
        self.addCleanup(self._mods.stop)

    def _cfg(self, **over):
        cfg = {
            "provider": "deepseek",
            "quick_model": "primary",
            "quick_model2": "fallback",
            "base_url": "http://x",
            "api_key": "k",
            "extra_headers": None,
            "timeout_s": 60,
        }
        cfg.update(over)
        return cfg

    def test_timeout_skips_same_model_retry(self):
        _FakeChatOpenAI.behavior = {"primary": "timeout", "fallback": "ok"}
        with mock.patch.object(analyst.time, "sleep") as sleep:
            decision, used, err = analyst._invoke_quick_llm("prompt", self._cfg())
        self.assertEqual(used, "fallback")
        self.assertEqual(decision["action"], "持有")
        self.assertEqual(err, "")
        models = [m for m, _kw in _FakeChatOpenAI.calls]
        # 主模型只试一次：超时后直接跳 fallback，不再同模型重试
        self.assertEqual(models, ["primary", "fallback"])
        sleep.assert_not_called()

    def test_non_timeout_error_still_retries(self):
        _FakeChatOpenAI.behavior = {"primary": "error", "fallback": "ok"}
        with mock.patch.object(analyst.time, "sleep"):
            decision, used, _err = analyst._invoke_quick_llm("prompt", self._cfg())
        self.assertEqual(used, "fallback")
        models = [m for m, _kw in _FakeChatOpenAI.calls]
        # QUICK_LLM_RETRY 次主模型 + 一次 fallback
        self.assertEqual(models.count("primary"), analyst.QUICK_LLM_RETRY)
        self.assertEqual(models[-1], "fallback")

    def test_all_timeout_returns_error(self):
        _FakeChatOpenAI.behavior = {"primary": "timeout", "fallback": "timeout"}
        with mock.patch.object(analyst.time, "sleep"):
            decision, used, err = analyst._invoke_quick_llm("prompt", self._cfg())
        self.assertIsNone(decision)
        self.assertEqual(used, "")
        self.assertIn("timed out", err.lower())

    def test_timeout_s_is_passed_to_client(self):
        _FakeChatOpenAI.behavior = {"primary": "ok"}
        analyst._invoke_quick_llm("prompt", self._cfg(timeout_s=17))
        _model, kwargs = _FakeChatOpenAI.calls[0]
        self.assertEqual(kwargs.get("timeout"), 17)
        self.assertEqual(kwargs.get("max_retries"), 0)


class TimeoutClassifyTest(unittest.TestCase):
    def test_timeout_like_errors(self):
        for err in (TimeoutError("Request timed out."),
                    OSError("Read timed out. (read timeout=60)"),
                    ConnectionResetError("Connection reset by peer")):
            self.assertTrue(analyst._is_timeout_error(err), err)

    def test_regular_errors_are_not_timeouts(self):
        for err in (ValueError("bad json"), KeyError("action"),
                    RuntimeError("502 bad gateway")):
            self.assertFalse(analyst._is_timeout_error(err), err)


class LlmConfigTimeoutTest(unittest.TestCase):
    def test_default_timeout(self):
        with mock.patch.object(analyst, "get_config",
                               return_value={"llm": {"provider": "deepseek",
                                                     "deep_model": "d",
                                                     "quick_model": "q"}}):
            from backend import config as cfg_mod
            with mock.patch.object(cfg_mod, "get_config",
                                   return_value={"llm": {"provider": "deepseek",
                                                         "deep_model": "d",
                                                         "quick_model": "q"}}):
                out = cfg_mod.get_llm_config()
        self.assertEqual(out["timeout_s"], 60.0)

    def test_configured_timeout(self):
        payload = {"llm": {"provider": "deepseek", "deep_model": "d",
                           "quick_model": "q", "timeout_s": 15}}
        from backend import config as cfg_mod
        with mock.patch.object(cfg_mod, "get_config", return_value=payload):
            out = cfg_mod.get_llm_config()
        self.assertEqual(out["timeout_s"], 15.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
