"""``analyze_stock`` 深度分析失败记账的单元测试。

真机事故：容器内 ``analyze_stock('600519')`` 在 TradingAgents 数据层就失败
（AKShare ``RemoteDisconnected``、BaoStock 登录失败、最终 ``timed out``），
``token_usage`` 里却一条 ``deep_signal`` 记录都没有 —— 因为记账只写在
``process_signal`` 的 ``finally`` 里，而 ``ta.propagate()`` 根本没走到那里。
运维因此无法区分「深度分析没跑」「跑到一半死了」「写库失败」。

这里验证三件事：
1. 深度分析在任何阶段失败，都恰好留下一条 ``deep_signal`` 记录（``ok=False``）；
2. ``process_signal`` 自己抛异常时也只有一条，不会重复记账；
3. 成功路径仍然只有一条 ``ok=True``，且记账失败不会掩盖真正的异常。

全部打桩：不联网、不连库、不导入真实的 tradingagents / langchain_openai。
跑法：``python -X utf8 -m unittest backend.tests.test_deep_signal_failure -v``
"""

import json
import sys
import time
import types
import unittest
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

from backend.engine import analyst


def _llm_cfg():
    """最小可用的 llm_cfg；analyze_stock 只读这些键。"""
    return {
        "provider": "openai",
        "base_url": "http://127.0.0.1:9/v1",
        "api_key": "sk-test-not-real",
        "deep_model": "deep-test-model",
        "quick_model": "quick-test-model",
        "max_debate_rounds": 1,
        "max_risk_discuss_rounds": 1,
        "timeout_s": 5,
        "extra_headers": None,
        "ta_memory": False,
    }


def _install_stubs(stack, *, propagate=None, process_signal=None,
                   break_ta_import=False, patch_record_llm=True,
                   record_side_effect=None, report="多头排列，建议持有"):
    """把 analyze_stock 的全部外部依赖塞进 ExitStack。

    返回 (cfg, recorder, graph, processor)。propagate / process_signal 传异常
    实例时用 side_effect 抛出；break_ta_import 让 import 阶段直接失败。
    """
    cfg = _llm_cfg()

    graph = MagicMock(name="TradingAgentsGraphInstance")
    if propagate is None:
        graph.propagate.return_value = ({"trader_investment_plan": report}, "final")
    elif isinstance(propagate, BaseException):
        graph.propagate.side_effect = propagate
    else:  # 允许传可调用对象
        graph.propagate.side_effect = propagate
    graph_cls = MagicMock(name="TradingAgentsGraph", return_value=graph)

    processor = MagicMock(name="SignalProcessorInstance")
    if process_signal is None:
        processor.process_signal.return_value = {
            "action": "持有", "reasoning": "维持持有", "confidence": 0.6,
        }
    elif isinstance(process_signal, BaseException):
        processor.process_signal.side_effect = process_signal
    else:
        processor.process_signal.side_effect = process_signal
    processor_cls = MagicMock(name="SignalProcessor", return_value=processor)

    stubbed = {
        "tradingagents": types.SimpleNamespace(),
        "tradingagents.graph": types.SimpleNamespace(),
        "tradingagents.graph.signal_processing": types.SimpleNamespace(
            SignalProcessor=processor_cls),
        "tradingagents.default_config": types.SimpleNamespace(DEFAULT_CONFIG={}),
        "langchain_openai": types.SimpleNamespace(
            ChatOpenAI=MagicMock(name="ChatOpenAI",
                                 return_value=MagicMock(name="quick_llm"))),
    }
    if break_ta_import:
        # sys.modules 里放 None 是 CPython 记录「导入失败」的标准手法，
        # 任何 import 都会抛 ImportError，不需要真的去碰 tradingagents。
        stubbed["tradingagents.graph.trading_graph"] = None
    else:
        stubbed["tradingagents.graph.trading_graph"] = types.SimpleNamespace(
            TradingAgentsGraph=graph_cls)

    stack.enter_context(patch.dict(sys.modules, stubbed))
    stack.enter_context(patch("backend.engine.analyst.get_llm_config",
                              return_value=cfg))
    stack.enter_context(patch("backend.engine.analyst.get_ta_path",
                              return_value=""))
    stack.enter_context(patch("backend.engine.analyst._set_env"))
    stack.enter_context(patch("backend.engine.analyst._maybe_disable_ta_memory"))
    stack.enter_context(patch("backend.config.get_instrument_meta",
                              return_value={"has_fundamental": True}))
    stack.enter_context(patch("backend.engine.ta_data_bridge.install"))
    stack.enter_context(patch("backend.engine.analyst._local_evidence",
                              return_value=""))
    # reversal_note 抛错会短路后面那一整段重库依赖的硬约束（enforce_floor 等），
    # 这些测试只关心记账，不关心风控对照。这也是同目录既有测试的常用手法。
    stack.enter_context(patch(
        "backend.engine.signal_history.reversal_note",
        side_effect=RuntimeError("db disabled in test")))

    recorder = MagicMock(name="_record_llm")
    if record_side_effect is not None:
        recorder.side_effect = record_side_effect
    if patch_record_llm:
        stack.enter_context(patch("backend.engine.analyst._record_llm", recorder))

    return cfg, recorder, graph, processor


def _analyze(*, propagate=None, process_signal=None, break_ta_import=False,
             record_side_effect=None, patch_record_llm=True):
    """在打好桩的环境里跑一次 analyze_stock('600519')，返回 (signal, cfg, rec)。"""
    with ExitStack() as stack:  # patch 退出后仍可用返回值做断言
        cfg, recorder, _graph, _processor = _install_stubs(
            stack,
            propagate=propagate,
            process_signal=process_signal,
            break_ta_import=break_ta_import,
            patch_record_llm=patch_record_llm,
            record_side_effect=record_side_effect,
        )
        signal = analyst.analyze_stock("600519", "2026-01-05",
                                       instrument_type="stock")
        return signal, cfg, recorder


class DeepSignalFailureAccountingTest(unittest.TestCase):
    """深度分析失败必须留痕，且一次调用最多一条 deep_signal 记录。"""

    # ---- 数据层失败：propagate 就抛，process_signal 根本没进 -------------

    def test_propagate_connection_error_records_exactly_one_failure(self):
        signal, cfg, rec = _analyze(
            propagate=ConnectionError("boom"))

        self.assertEqual(rec.call_count, 1,
                         msg=f"应恰好记 1 条，实际 {rec.call_count} 条")
        args = rec.call_args.args
        self.assertEqual(args[0], cfg["quick_model"])
        self.assertIs(args[1], cfg)
        self.assertEqual(args[2], "deep_signal")
        self.assertGreaterEqual(args[3], 0)          # latency_ms
        self.assertIsInstance(args[3], int)          # 失败路径应给 int
        self.assertEqual(args[4], 0)                 # prompt_chars
        self.assertEqual(args[5], 0)                 # completion_chars
        self.assertIs(args[6], False)                # ok
        self.assertIn("ConnectionError", args[7])
        self.assertIn("boom", args[7])
        # 这条记录是「失败」，返回的仍是既有的「分析异常」持有信号
        self.assertEqual(signal.action.value, "持有")
        self.assertEqual(signal.confidence, 0.0)

    def test_propagate_failure_keeps_original_error_message(self):
        """内层 except 只是记账 + 原样 raise，不替换异常对象。"""
        signal, _cfg, rec = _analyze(propagate=ConnectionError("boom"))

        self.assertEqual(rec.call_count, 1)
        # 外层兜底把异常写进 reasoning；reasoning 用的是 str(e)，所以只有消息
        # 本身（"boom"），而记账里保留了 f"{type(exc).__name__}: {exc}"。
        self.assertEqual(signal.reasoning, "分析异常: boom")
        self.assertEqual(rec.call_args.args[7], "ConnectionError: boom")

    def test_propagate_failure_latency_is_measured_not_zero(self):
        def slow_propagate(*_args, **_kwargs):
            time.sleep(0.02)
            raise ConnectionError("boom")

        _signal, _cfg, rec = _analyze(propagate=slow_propagate)

        self.assertEqual(rec.call_count, 1)
        latency_ms = rec.call_args.args[3]
        self.assertGreaterEqual(latency_ms, 15)

    # ---- import 阶段失败 -------------------------------------------------

    def test_import_failure_records_exactly_one(self):
        signal, cfg, rec = _analyze(break_ta_import=True)

        self.assertEqual(rec.call_count, 1)
        args = rec.call_args.args
        self.assertEqual(args[0], cfg["quick_model"])
        self.assertEqual(args[2], "deep_signal")
        self.assertIs(args[6], False)
        # sys.modules 里放 None 时 CPython 抛的是 ModuleNotFoundError（ImportError 子类）
        self.assertTrue("ImportError" in args[7] or "ModuleNotFoundError" in args[7],
                        msg=f"未记录导入失败类型: {args[7]}")
        self.assertEqual(signal.action.value, "持有")
        self.assertTrue(signal.reasoning.startswith("分析异常: "))

    # ---- process_signal 自己抛：finally 已记，外层不能再补 ---------------

    def test_process_signal_failure_records_exactly_once(self):
        signal, _cfg, rec = _analyze(
            process_signal=RuntimeError("ps boom"))

        self.assertEqual(rec.call_count, 1,
                         msg="process_signal 的 finally 已记一条，"
                             "外层 except 不能再记第二条")
        args = rec.call_args.args
        self.assertIs(args[6], False)
        # 记的是解析器抛出的真实异常，而不是含糊的「返回空」——
        # 否则「模型没给结论」与「解析器炸了」在 token_usage 里永远分不开。
        self.assertEqual(args[7], "RuntimeError: ps boom")
        self.assertIn("ps boom", signal.reasoning)

    # ---- 成功路径 --------------------------------------------------------

    def test_success_records_exactly_one_ok_record(self):
        signal, cfg, rec = _analyze()

        self.assertEqual(rec.call_count, 1,
                         msg="成功路径只能有一条 deep_signal 记录")
        args = rec.call_args.args
        self.assertEqual(args[0], cfg["quick_model"])
        self.assertIs(args[1], cfg)
        self.assertEqual(args[2], "deep_signal")
        self.assertGreaterEqual(args[3], 0)
        self.assertEqual(args[4], len("多头排列，建议持有"))
        self.assertEqual(args[5], len(json.dumps(
            {"action": "持有", "reasoning": "维持持有", "confidence": 0.6},
            ensure_ascii=False)))
        self.assertIs(args[6], True)
        self.assertIsNone(args[7])
        # 返回值语义不变
        self.assertEqual(signal.action.value, "持有")
        self.assertAlmostEqual(signal.confidence, 0.6)

    def test_success_does_not_trigger_failure_backstop(self):
        """成功时 _recorded 在 finally 里置 True，外层兜底不记账也不抛。"""
        _signal, _cfg, rec = _analyze()

        self.assertEqual(rec.call_count, 1)
        self.assertIs(rec.call_args.args[6], True)

    # ---- 记账本身失败不能掩盖真实异常 ------------------------------------

    def test_record_llm_raise_does_not_mask_original_error(self):
        signal, _cfg, rec = _analyze(
            propagate=ConnectionError("boom"),
            record_side_effect=RuntimeError("ledger down"))

        self.assertEqual(rec.call_count, 1)
        self.assertNotIn("ledger down", signal.reasoning)
        self.assertEqual(signal.reasoning, "分析异常: boom")

    # ---- 真正落到 token_usage 的写入者也只能被调用一次 -------------------

    def test_token_usage_writer_called_once_on_failure(self):
        """不打桩 _record_llm，验证它最终只调用 llm_usage.record 一次。"""
        with patch("backend.engine.llm_usage.record") as writer:
            _signal, cfg, _rec = _analyze(
                propagate=ConnectionError("boom"), patch_record_llm=False)

        self.assertEqual(writer.call_count, 1)
        kwargs = writer.call_args.kwargs
        self.assertEqual(kwargs["scene"], "deep_signal")
        self.assertEqual(kwargs["model"], cfg["quick_model"])
        self.assertIs(kwargs["ok"], False)

    def test_token_usage_writer_called_once_on_success(self):
        with patch("backend.engine.llm_usage.record") as writer:
            _signal, cfg, _rec = _analyze(patch_record_llm=False)

        self.assertEqual(writer.call_count, 1,
                         msg="成功路径不允许写两条 token_usage")
        kwargs = writer.call_args.kwargs
        self.assertEqual(kwargs["scene"], "deep_signal")
        self.assertEqual(kwargs["model"], cfg["quick_model"])
        self.assertIs(kwargs["ok"], True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
