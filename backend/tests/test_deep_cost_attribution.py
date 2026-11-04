# -*- coding: utf-8 -*-
"""深度分析成本归因：按模型计数 + token_source 透传。

背景（2026-11-04）：深度分析一次实测 111k token / 350s，而落库的
``deep_signal.model`` 写的是 quick 模型（``deepseek-v4.1-flash``），真实主力
是 ``deepseek-reasoner`` —— 成本报表按错单价在算。另外 meter 只记总量，
analysts/researchers（deep）与交易员/风控（quick）混在一起拆不开。

本文件钉住三件事：
1. ``_meter_model_name`` 能稳定拿到模型名（拿不到就 unknown，不猜）；
2. meter 在 ``_METER_MODELS`` 里按模型累加 calls/tokens，并随快照返回；
3. ``_record_llm`` 把 ``token_source`` 原样透传给 ``llm_usage.record``。
"""
import sys
import types
import unittest
from unittest import mock

from backend.engine import analyst

_MISSING = object()


def _patch_modules(stack, mapping):
    """只替换指定的 sys.modules 键，退出时精确还原（不能用 patch.dict clear）。"""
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


def _usage_result(prompt, completion):
    return types.SimpleNamespace(
        llm_output={"token_usage": {"prompt_tokens": prompt,
                                    "completion_tokens": completion}},
        generations=[])


class _NamedClient:
    """最小 ChatOpenAI 替身，实例带 model_name；返回固定用量。"""

    calls = []

    def __init__(self, model_name="deepseek-reasoner", prompt=100, completion=10):
        self.model_name = model_name
        self._result = _usage_result(prompt, completion)

    def _generate(self, *args, **kwargs):
        self.calls.append(self.model_name)
        return self._result


class _ModelClientNoAttr:
    pass


class MeterModelNameTest(unittest.TestCase):
    def test_prefers_model_name(self):
        client = types.SimpleNamespace(model_name="deepseek-reasoner",
                                       model="deepseek-chat")
        self.assertEqual(analyst._meter_model_name(client), "deepseek-reasoner")

    def test_falls_back_to_model(self):
        client = types.SimpleNamespace(model="deepseek-chat")
        self.assertEqual(analyst._meter_model_name(client), "deepseek-chat")

    def test_blank_values_are_ignored(self):
        client = types.SimpleNamespace(model_name="   ", model="deepseek-chat")
        self.assertEqual(analyst._meter_model_name(client), "deepseek-chat")

    def test_missing_everything_is_unknown(self):
        self.assertEqual(analyst._meter_model_name(_ModelClientNoAttr()), "unknown")

    def test_raising_attribute_does_not_raise(self):
        class _Broken:
            @property
            def model_name(self):
                raise RuntimeError("boom")

        self.assertEqual(analyst._meter_model_name(_Broken()), "unknown")


class MeterModelsTest(unittest.TestCase):
    def setUp(self):
        # 每例独立：避免上一例残留的 patch/计数影响。
        analyst._METER_DEPTH = 0
        analyst._METER_PATCH = None
        analyst._METER_COUNTS.update(
            {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0})
        analyst._METER_MODELS.clear()

    def _run_meter(self, clients):
        module = types.ModuleType("langchain_openai")
        module.ChatOpenAI = _NamedClient
        stack = __import__("contextlib").ExitStack()
        with stack:
            _patch_modules(stack, {"langchain_openai": module})
            with analyst._deep_token_meter() as usage:
                for client in clients:
                    client._generate()
        return usage

    def test_counts_split_by_model(self):
        usage = self._run_meter([_NamedClient("deepseek-reasoner", 100, 10),
                                 _NamedClient("deepseek-chat", 50, 5),
                                 _NamedClient("deepseek-reasoner", 20, 2)])
        self.assertEqual(usage["calls"], 3)
        self.assertEqual(usage["prompt_tokens"], 170)
        self.assertEqual(usage["completion_tokens"], 17)
        models = usage.models
        self.assertEqual(models["deepseek-reasoner"]["calls"], 2)
        self.assertEqual(models["deepseek-reasoner"]["prompt_tokens"], 120)
        self.assertEqual(models["deepseek-chat"]["calls"], 1)

    def test_models_cleared_after_exit(self):
        self._run_meter([_NamedClient("deepseek-chat", 1, 1)])
        self.assertEqual(analyst._METER_MODELS, {})


class UsageMetaTest(unittest.TestCase):
    def test_models_sorted_and_trimmed(self):
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "calls": 4,
                 "models": {
                     "b-model": {"calls": 2, "prompt_tokens": 6, "completion_tokens": 3},
                     "a-model": {"calls": 2, "prompt_tokens": 4, "completion_tokens": 2},
                 }}
        meta = analyst._deep_usage_meta(usage)
        self.assertEqual(meta["usage_source"], "provider:meter")
        self.assertEqual(meta["meter_calls"], 4)
        self.assertEqual([m["model"] for m in meta["meter_models"]],
                         ["a-model", "b-model"])

    def test_models_capped_at_eight(self):
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "calls": 10,
                 "models": {f"m{i}": {"calls": 1} for i in range(10)}}
        self.assertEqual(len(analyst._deep_usage_meta(usage)["meter_models"]), 8)

    def test_dirty_entries_skipped(self):
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "calls": 2,
                 "models": {"ok": {"calls": 2}, "bad": "nope"}}
        rows = analyst._deep_usage_meta(usage)["meter_models"]
        self.assertEqual([r["model"] for r in rows], ["ok"])

    def test_no_usage_returns_none(self):
        self.assertIsNone(analyst._deep_usage_meta(
            {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0}))


class RecordLlmTokenSourceTest(unittest.TestCase):
    def test_token_source_forwarded(self):
        with mock.patch("backend.engine.llm_usage.record") as record:
            analyst._record_llm("deepseek-reasoner", {"provider": "deepseek"},
                                "deep_signal", 1000, 10, 5, True,
                                token_source="provider:meter")
        kwargs = record.call_args.kwargs
        self.assertEqual(kwargs["token_source"], "provider:meter")
        self.assertEqual(kwargs["model"], "deepseek-reasoner")

    def test_none_token_source_is_forwarded_as_none(self):
        with mock.patch("backend.engine.llm_usage.record") as record:
            analyst._record_llm("deepseek-chat", {"provider": "deepseek"},
                                "quick_analysis", 100, 10, 5, True)
        self.assertIsNone(record.call_args.kwargs["token_source"])


if __name__ == "__main__":
    unittest.main()
