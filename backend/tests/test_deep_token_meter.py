"""深度分析真 token 计量的单元测试：不联网、不连库、不真调模型。

覆盖三块：

1. ``_usage_from_llm_result``：``llm_output["token_usage"]`` /
   ``llm_output["usage"]`` / ``generations[i].message.usage_metadata`` 三种来源
   都能取到；全缺、脏值（None / 字符串 / 负数 / NaN / bool）、结构不认识 →
   ``(0, 0)`` 且不抛。
2. ``_deep_token_meter``：假 ``ChatOpenAI`` 上累加、嵌套只 patch 一次且计数
   合并、异常路径还原原方法、``langchain_openai`` 缺失时退化为空操作。
3. ``analyze_stock`` 集成：meter 抓到用量时把 ``usage`` 传给 ``_record_llm``
   （落库为 provider 真值）；没抓到保持 estimate；``propagate`` 抛异常时已经
   花掉的 token 也要记；meter 自己的导入失败时分析照常跑完。

``tradingagents`` / ``langchain_openai`` 全部用 ``sys.modules`` 注入假模块，
本机没装这两个包也能跑。注入只替换指定键、退出精确还原，不用
``patch.dict("sys.modules", ...)`` —— 它退出时会 clear 整个字典，把窗口内
新导入的模块一并删掉，污染同进程后续测试（见 ``test_fast_second_usage.py``）。

跑法：``python -m unittest backend.tests.test_deep_token_meter -v``
"""
import asyncio
import builtins
import sys
import threading
import types
import unittest
from contextlib import ExitStack
from unittest.mock import patch

import backend.engine.llm_usage  # noqa: F401 - 确保 patch 目标在测试前已导入
from backend.engine import analyst
from backend.engine.analyst import (
    _deep_token_meter,
    _deep_usage_payload,
    _usage_from_llm_result,
)
from backend.tests.test_deep_signal_failure import _install_stubs

REPORT = "多头排列，建议持有"
DECISION = {"action": "持有", "reasoning": "维持持有", "confidence": 0.6}
_MISSING = object()


def _patch_modules(stack, mapping):
    """只替换指定的 ``sys.modules`` 键，退出时精确还原。

    为什么不用 ``patch.dict("sys.modules", ...)``：它在退出时 ``clear()``
    整个字典再写回进入时的快照，窗口内新导入的模块（典型是 numpy）会被删掉，
    之后重导入报 ``cannot load module more than once per process``。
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


def _fake_module(client_cls):
    """构造一个只含 ``ChatOpenAI`` 的假 ``langchain_openai`` 模块。"""
    module = types.ModuleType("langchain_openai")
    module.ChatOpenAI = client_cls
    return module


def _usage_result(prompt, completion, *, total=None, source="token_usage"):
    """构造带用量的假 ChatResult（``source`` 可选 token_usage / usage）。"""
    usage = {"prompt_tokens": prompt, "completion_tokens": completion}
    if total is not None:
        usage["total_tokens"] = total
    return types.SimpleNamespace(llm_output={source: usage}, generations=[])


def _metadata_generation(prompt, completion):
    return types.SimpleNamespace(
        message=types.SimpleNamespace(
            usage_metadata={"input_tokens": prompt,
                            "output_tokens": completion}))


class _MeteredClient:
    """最小 ``ChatOpenAI`` 替身：按 ``replies`` 顺序返回 ChatResult 或抛异常。"""

    replies: list = []
    instances: int = 0

    def __init__(self, *args, **kwargs):
        type(self).instances += 1

    def _generate(self, *args, **kwargs):
        return self._next()

    async def _agenerate(self, *args, **kwargs):
        return self._next()

    def invoke(self, *args, **kwargs):
        """真实 ChatOpenAI.invoke 最终落到 _generate；这里显式模拟这条链路。"""
        return self._generate(*args, **kwargs)

    @classmethod
    def _next(cls):
        item = cls.replies.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


# ── 1. _usage_from_llm_result ──────────────────────────────────────────

class UsageExtractionTest(unittest.TestCase):
    def test_token_usage_in_llm_output(self):
        self.assertEqual(_usage_from_llm_result(_usage_result(120, 30)),
                         (120, 30))

    def test_usage_in_llm_output(self):
        result = _usage_result(7, 2, source="usage")
        self.assertEqual(_usage_from_llm_result(result), (7, 2))

    def test_usage_metadata_on_generations_sums_all(self):
        result = types.SimpleNamespace(
            llm_output=None,
            generations=[_metadata_generation(4, 1),
                         _metadata_generation(6, 2)])
        self.assertEqual(_usage_from_llm_result(result), (10, 3))

    def test_no_usage_at_all_returns_zero(self):
        for result in (None,
                       types.SimpleNamespace(),
                       types.SimpleNamespace(llm_output={}, generations=[]),
                       types.SimpleNamespace(llm_output="not-a-dict",
                                            generations=[]),
                       _usage_result(0, 0)):
            with self.subTest(result=result):
                self.assertEqual(_usage_from_llm_result(result), (0, 0))

    def test_dirty_values_are_ignored_without_raising(self):
        cases = [
            ({"prompt_tokens": None, "completion_tokens": "8"}, (0, 0)),
            ({"prompt_tokens": -5, "completion_tokens": 3}, (0, 3)),
            ({"prompt_tokens": True, "completion_tokens": float("nan")}, (0, 0)),
            ({"prompt_tokens": float("inf"), "completion_tokens": 1}, (0, 1)),
        ]
        for usage, expected in cases:
            result = types.SimpleNamespace(
                llm_output={"token_usage": usage}, generations=[])
            with self.subTest(usage=usage):
                self.assertEqual(_usage_from_llm_result(result), expected)

    def test_first_nonzero_source_wins(self):
        result = types.SimpleNamespace(
            llm_output={"token_usage": {"prompt_tokens": 5,
                                        "completion_tokens": 1},
                        "usage": {"prompt_tokens": 999,
                                  "completion_tokens": 999}},
            generations=[])
        self.assertEqual(_usage_from_llm_result(result), (5, 1))

    def test_total_tokens_fills_missing_side(self):
        cases = [
            ({"prompt_tokens": 10, "total_tokens": 25}, (10, 15)),
            ({"completion_tokens": 4, "total_tokens": 30}, (26, 4)),
            ({"total_tokens": 30}, (0, 0)),   # 两段都缺：拆不开，不猜
        ]
        for usage, expected in cases:
            result = types.SimpleNamespace(
                llm_output={"token_usage": usage}, generations=[])
            with self.subTest(usage=usage):
                self.assertEqual(_usage_from_llm_result(result), expected)


class UsagePayloadTest(unittest.TestCase):
    def test_payload_requires_calls_and_nonzero_tokens(self):
        self.assertEqual(
            _deep_usage_payload({"prompt_tokens": 10, "completion_tokens": 5,
                                 "calls": 2}),
            {"prompt_tokens": 10, "completion_tokens": 5})
        self.assertIsNone(_deep_usage_payload(
            {"prompt_tokens": 10, "completion_tokens": 5, "calls": 0}))
        self.assertIsNone(_deep_usage_payload(
            {"prompt_tokens": 0, "completion_tokens": 0, "calls": 3}))
        self.assertIsNone(_deep_usage_payload(None))
        self.assertIsNone(_deep_usage_payload({"calls": "many"}))


# ── 2. _deep_token_meter ───────────────────────────────────────────────

class _MeterTestBase(unittest.TestCase):
    """每个用例前重置假客户端状态，用例后无条件还原类方法。"""

    def setUp(self):
        _MeteredClient.replies = []
        _MeteredClient.instances = 0
        self._orig_generate = _MeteredClient._generate
        self._orig_agenerate = _MeteredClient._agenerate

    def tearDown(self):
        # 用例失败时 meter 的 finally 仍会还原；这里再兜一层，避免污染同进程
        # 后续测试（sys.modules 的注入由 ExitStack 精确还原）。
        _MeteredClient._generate = self._orig_generate
        _MeteredClient._agenerate = self._orig_agenerate
        analyst._METER_DEPTH = 0
        analyst._METER_PATCH = None

    def _install_fake_module(self, stack):
        _patch_modules(stack, {"langchain_openai":
                               _fake_module(_MeteredClient)})


class DeepTokenMeterTest(_MeterTestBase):
    def test_accumulates_two_calls(self):
        _MeteredClient.replies = [_usage_result(100, 20),
                                  _usage_result(200, 40)]
        with ExitStack() as stack:
            self._install_fake_module(stack)
            with _deep_token_meter() as usage:
                _MeteredClient()._generate([])
                _MeteredClient()._generate([])
            self.assertIs(_MeteredClient._generate, self._orig_generate)
        self.assertEqual(usage, {"prompt_tokens": 300,
                                 "completion_tokens": 60, "calls": 2})

    def test_nested_patches_once_and_merges_counts(self):
        _MeteredClient.replies = [_usage_result(10, 3),
                                  _usage_result(20, 4)]
        with ExitStack() as stack:
            self._install_fake_module(stack)
            with _deep_token_meter() as outer:
                patched = _MeteredClient._generate
                self.assertIsNot(patched, self._orig_generate)
                _MeteredClient()._generate([])
                with _deep_token_meter() as inner:
                    # 嵌套不再打第二次 patch：还是同一个包装函数。
                    self.assertIs(_MeteredClient._generate, patched)
                    _MeteredClient()._generate([])
                # 内层退出不能拆掉外层还在用的 patch。
                self.assertIs(_MeteredClient._generate, patched)
            self.assertIs(_MeteredClient._generate, self._orig_generate)
        # 计数器是进程级的：内层看到的是累计值（两层用量合并）。
        self.assertEqual(inner, {"prompt_tokens": 30,
                                 "completion_tokens": 7, "calls": 2})
        self.assertEqual(outer, {"prompt_tokens": 30,
                                 "completion_tokens": 7, "calls": 2})

    def test_exception_restores_patch_and_does_not_count(self):
        _MeteredClient.replies = [RuntimeError("gateway 502")]
        with ExitStack() as stack:
            self._install_fake_module(stack)
            with self.assertRaises(RuntimeError) as ctx:
                with _deep_token_meter() as usage:
                    _MeteredClient()._generate([])
            self.assertEqual(str(ctx.exception), "gateway 502")
            self.assertIs(_MeteredClient._generate, self._orig_generate)
        self.assertEqual(usage, {"prompt_tokens": 0,
                                 "completion_tokens": 0, "calls": 0})

    def test_async_generate_counts_and_restores(self):
        _MeteredClient.replies = [_usage_result(9, 4)]
        with ExitStack() as stack:
            self._install_fake_module(stack)
            with _deep_token_meter() as usage:
                asyncio.run(_MeteredClient()._agenerate([]))
            self.assertIs(_MeteredClient._agenerate,
                          self._orig_agenerate)
        self.assertEqual(usage, {"prompt_tokens": 9,
                                 "completion_tokens": 4, "calls": 1})

    def test_missing_langchain_openai_degrades_to_noop(self):
        with ExitStack() as stack:
            # sys.modules 里放 None 是 CPython 记录「导入失败」的标准手法。
            _patch_modules(stack, {"langchain_openai": None})
            with _deep_token_meter() as usage:
                pass
        self.assertEqual(usage, {"prompt_tokens": 0,
                                 "completion_tokens": 0, "calls": 0})

    def test_client_without_generate_methods_is_noop(self):
        class _Bare:
            pass

        with ExitStack() as stack:
            _patch_modules(stack, {"langchain_openai": _fake_module(_Bare)})
            with _deep_token_meter() as usage:
                _Bare()
        self.assertEqual(usage, {"prompt_tokens": 0,
                                 "completion_tokens": 0, "calls": 0})

    def test_calls_without_usage_are_not_mistaken_for_tokens(self):
        _MeteredClient.replies = [types.SimpleNamespace(
            llm_output=None, generations=[])]
        with ExitStack() as stack:
            self._install_fake_module(stack)
            with _deep_token_meter() as usage:
                _MeteredClient()._generate([])
        self.assertEqual(usage["calls"], 1)
        self.assertEqual(usage["prompt_tokens"] + usage["completion_tokens"], 0)
        self.assertIsNone(_deep_usage_payload(usage))

    def test_invoke_path_is_counted_through_generate(self):
        # 真实 ChatOpenAI.invoke -> generate -> _generate，patch 落在最内层，
        # 所以 TA 用 invoke 时也能抓到用量。
        _MeteredClient.replies = [_usage_result(11, 6)]
        with ExitStack() as stack:
            self._install_fake_module(stack)
            with _deep_token_meter() as usage:
                _MeteredClient().invoke("prompt")
        self.assertEqual(usage, {"prompt_tokens": 11,
                                 "completion_tokens": 6, "calls": 1})

    def test_concurrent_meters_keep_patch_until_last_exit(self):
        _MeteredClient.replies = [_usage_result(1, 1), _usage_result(2, 2)]
        barrier = threading.Barrier(2, timeout=5)
        seen, snapshots, results = [], [], []

        def _worker():
            with _deep_token_meter() as usage:
                seen.append(_MeteredClient._generate)
                barrier.wait()                       # 两个线程都已进入 meter
                _MeteredClient()._generate([])
                snapshots.append(_MeteredClient._generate)
                barrier.wait()                       # 之后才允许退出
            results.append(dict(usage))

        threads = [threading.Thread(target=_worker) for _ in range(2)]
        with ExitStack() as stack:
            self._install_fake_module(stack)
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
        self.assertEqual([t for t in threads if t.is_alive()], [])
        self.assertEqual(len(results), 2)
        # 两个线程看到同一个包装；一方退出前另一方仍能用；最后才还原。
        self.assertIs(seen[0], seen[1])
        for snapshot in snapshots:
            self.assertIs(snapshot, seen[0])
        self.assertIs(_MeteredClient._generate, self._orig_generate)
        expected = {"prompt_tokens": 3, "completion_tokens": 3, "calls": 2}
        self.assertEqual(results, [expected, expected])


# ── 3. analyze_stock 集成 ──────────────────────────────────────────────

class _FakeCollection:
    """只实现 record() 用到的 insert_one。"""

    def __init__(self):
        self.docs = []

    def insert_one(self, doc):
        self.docs.append(doc)
        return types.SimpleNamespace(inserted_id="fake-id")


class _FakeDB:
    def __init__(self, collection):
        self.collection = collection

    def __getitem__(self, name):
        return self.collection


class _ImportBlocker:
    """只让 ``_deep_token_meter`` 内部的 ``langchain_openai`` 导入失败。

    其他调用方（例如 analyze_stock 自己构造 quick_llm）照常导入假模块，
    这样才能验证「meter 退化但分析仍然成功走完」这条路径。
    """

    def __init__(self):
        self._real = builtins.__import__
        self.blocked = 0

    def __call__(self, name, globals=None, locals=None, fromlist=(), level=0):
        if name == "langchain_openai" and fromlist:
            try:
                caller = sys._getframe(1)
            except ValueError:  # pragma: no cover - 无栈实现的解释器
                caller = None
            if caller is not None and caller.f_code.co_name == "_deep_token_meter":
                self.blocked += 1
                raise ModuleNotFoundError("No module named 'langchain_openai'")
        return self._real(name, globals, locals, fromlist, level)


def _run_analyze(*, propagate=None, process_signal=None, client_cls=None,
                 patch_record_llm=False):
    """在打好桩的环境里跑一次 analyze_stock，返回 (signal, recorder, docs)。"""
    collection = _FakeCollection()
    db = _FakeDB(collection)
    with ExitStack() as stack:
        _cfg, recorder, _graph, _processor = _install_stubs(
            stack, propagate=propagate, process_signal=process_signal,
            patch_record_llm=patch_record_llm)
        if client_cls is not None:
            _patch_modules(stack, {"langchain_openai":
                                   _fake_module(client_cls)})
        stack.enter_context(patch("backend.engine.llm_usage.get_db",
                                  return_value=db))
        signal = analyst.analyze_stock("600519", "2026-01-05",
                                       instrument_type="stock")
    return signal, recorder, collection.docs


class AnalyzeStockMeterIntegrationTest(_MeterTestBase):
    def test_meter_usage_passed_to_record_llm(self):
        _MeteredClient.replies = [_usage_result(100, 20),
                                  _usage_result(200, 40)]

        def _propagate(*args, **kwargs):
            _MeteredClient()._generate([])
            _MeteredClient()._generate([])
            return {"trader_investment_plan": REPORT}, "final"

        signal, recorder, docs = _run_analyze(
            propagate=_propagate, client_cls=_MeteredClient,
            patch_record_llm=True)

        self.assertEqual(docs, [])          # 走的是 mock，不落库
        recorder.assert_called_once()
        kwargs = recorder.call_args.kwargs
        self.assertEqual(kwargs["usage"], {"prompt_tokens": 300,
                                           "completion_tokens": 60})
        self.assertEqual(kwargs["extra"]["usage_source"], "provider:meter")
        self.assertEqual(kwargs["extra"]["meter_calls"], 2)
        self.assertIn("agent_timing", kwargs["extra"])
        self.assertEqual(signal.action.value, "持有")

    def test_landed_doc_has_provider_tokens_and_meter_marker(self):
        _MeteredClient.replies = [_usage_result(120, 30)]

        def _propagate(*args, **kwargs):
            _MeteredClient()._generate([])
            return {"trader_investment_plan": REPORT}, "final"

        _signal, _recorder, docs = _run_analyze(
            propagate=_propagate, client_cls=_MeteredClient,
            patch_record_llm=False)

        self.assertEqual(len(docs), 1)
        doc = docs[0]
        self.assertEqual(doc["scene"], "deep_signal")
        self.assertTrue(doc["ok"])
        # 2026-11-04：record 加了 token_source 参数，深度分析现在显式声明
        # "provider:meter"（运行期从 ChatResult 截到的真用量），与「TA 自己
        # 回传的 provider」区分开。usage_source 仍保留，便于历史文档对齐。
        self.assertEqual(doc["token_source"], "provider:meter")
        self.assertEqual(doc["model"], "deep-test-model")
        self.assertEqual(doc["prompt_tokens"], 120)
        self.assertEqual(doc["completion_tokens"], 30)
        self.assertEqual(doc["total_tokens"], 150)
        self.assertEqual(doc["usage_source"], "provider:meter")
        self.assertEqual(doc["meter_calls"], 1)

    def test_no_metered_call_keeps_estimate_usage(self):
        # 默认桩的 propagate 不碰 ChatOpenAI：meter calls=0，必须保持 estimate。
        _signal, recorder, docs = _run_analyze(patch_record_llm=True)

        self.assertEqual(docs, [])
        recorder.assert_called_once()
        kwargs = recorder.call_args.kwargs
        self.assertIsNone(kwargs["usage"])
        self.assertNotIn("usage_source", kwargs["extra"] or {})

    def test_propagate_failure_still_reports_spent_tokens(self):
        _MeteredClient.replies = [_usage_result(50, 10)]

        def _boom(*args, **kwargs):
            _MeteredClient()._generate([])
            raise ConnectionError("boom")

        signal, recorder, _docs = _run_analyze(
            propagate=_boom, client_cls=_MeteredClient,
            patch_record_llm=True)

        recorder.assert_called_once()
        args = recorder.call_args.args
        kwargs = recorder.call_args.kwargs
        self.assertFalse(args[6])                 # ok=False
        self.assertIn("ConnectionError", args[7])
        self.assertEqual(kwargs["usage"], {"prompt_tokens": 50,
                                           "completion_tokens": 10})
        self.assertEqual(kwargs["extra"]["usage_source"], "provider:meter")
        self.assertIn("boom", signal.reasoning)

    def test_process_signal_failure_still_reports_spent_tokens(self):
        # propagate 成功、用了真 token，但 process_signal 抛异常：记账走
        # analyze_stock 里共用 finally 的那条路径，usage 不能丢。
        _MeteredClient.replies = [_usage_result(30, 5)]

        def _propagate(*args, **kwargs):
            _MeteredClient()._generate([])
            return {"trader_investment_plan": REPORT}, "final"

        def _broken_signal(*args, **kwargs):
            raise RuntimeError("processor down")

        signal, recorder, _docs = _run_analyze(
            propagate=_propagate, process_signal=_broken_signal,
            client_cls=_MeteredClient, patch_record_llm=True)

        recorder.assert_called_once()
        kwargs = recorder.call_args.kwargs
        self.assertEqual(kwargs["usage"], {"prompt_tokens": 30,
                                           "completion_tokens": 5})
        self.assertEqual(kwargs["extra"]["usage_source"], "provider:meter")
        self.assertFalse(recorder.call_args.args[6])          # ok=False
        self.assertIn("RuntimeError", recorder.call_args.args[7])
        self.assertTrue(signal.reasoning.startswith("分析异常:"))

    def test_meter_import_failure_is_noop_and_analysis_still_completes(self):
        blocker = _ImportBlocker()
        with ExitStack() as stack:
            _cfg, recorder, _graph, _processor = _install_stubs(
                stack, patch_record_llm=True)
            stack.enter_context(patch("builtins.__import__", blocker))
            signal = analyst.analyze_stock("600519", "2026-01-05",
                                           instrument_type="stock")

        self.assertEqual(blocker.blocked, 1,
                         msg="只应挡住 meter 的那一次导入")
        recorder.assert_called_once()
        kwargs = recorder.call_args.kwargs
        self.assertIsNone(kwargs["usage"])
        self.assertNotIn("usage_source", kwargs["extra"] or {})
        # 分析本身正常走完：quick_llm 的导入不受影响，结论仍是假处理器给的持有。
        self.assertEqual(signal.action.value, "持有")
        self.assertTrue(signal.reasoning.startswith("[深度分析] 维持持有"))


if __name__ == "__main__":
    unittest.main()
