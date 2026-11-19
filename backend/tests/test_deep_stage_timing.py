"""``analyze_stock`` 深度分析三段计时（data / agents / signal）的落库测试。

深度分析 18.9s 的 p50 到底花在哪，原来回答不了：``deep_signal`` 只记总耗时，
没有阶段拆分，token 也只是字符估算。这里验证：

1. 成功路径恰好写一条 ``deep_signal``，``stages`` 三个键齐全，
   ``latency_ms >= sum(stages)``（总耗时覆盖三段）；
2. ``propagate``（agents）抛异常时，已经跑掉的 agents 耗时要留下；
3. ``process_signal``（signal）抛异常时仍只记一条，signal 段不为空；
4. 导入 TradingAgents 就失败时，只剩 data 段，agents / signal 为 0；
5. 计时改动没有改变 reasoning 文案 / 返回值语义。

全部打桩：不联网、不连库；``tradingagents`` / ``langchain_openai`` /
``signal_history`` 的注入方式与 ``test_deep_signal_failure.py`` 完全一致，
只把 ``llm_usage.get_db`` 换成假库，让真实的 ``record()`` 落 doc。

跑法：``python -m unittest backend.tests.test_deep_stage_timing -v``
"""

import json
import time
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from backend.engine import analyst
from backend.engine.llm_usage import estimate_tokens
from backend.tests.test_deep_signal_failure import _install_stubs

REPORT = "多头排列，建议持有"
DECISION = {"action": "持有", "reasoning": "维持持有", "confidence": 0.6}


class _FakeCollection:
    """只实现 record() 用到的 insert_one。"""

    def __init__(self):
        self.docs = []

    def insert_one(self, doc):
        self.docs.append(doc)
        return type("InsertResult", (), {"inserted_id": "fake-id"})()


class _FakeDB:
    def __init__(self, collection):
        self.collection = collection
        self.requested = []

    def __getitem__(self, name):
        self.requested.append(name)
        return self.collection


def _analyze(*, propagate=None, process_signal=None,
             break_ta_import=False, report=REPORT, data_delay=0.0):
    """跑一次 ``analyze_stock``，返回 ``(signal, 落库 docs)``。

    ``data_delay`` 给数据准备阶段（``ta_data_bridge.install``）加一段可控耗时，
    让 data_ms 不至于被机器速度压成 0。
    """
    collection = _FakeCollection()
    db = _FakeDB(collection)
    with ExitStack() as stack:
        _install_stubs(stack, propagate=propagate,
                       process_signal=process_signal,
                       break_ta_import=break_ta_import,
                       patch_record_llm=False, report=report)
        if data_delay:
            def _slow_install(*args, **kwargs):
                time.sleep(data_delay)
            stack.enter_context(patch(
                "backend.engine.ta_data_bridge.install",
                side_effect=_slow_install))
        stack.enter_context(patch("backend.engine.llm_usage.get_db",
                                  return_value=db))
        signal = analyst.analyze_stock("600519", "2026-01-05",
                                       instrument_type="stock")
    return signal, collection.docs


class DeepStageTimingTest(unittest.TestCase):
    def test_success_doc_has_three_stages_and_estimate_source(self):
        def slow_propagate(*args, **kwargs):
            time.sleep(0.02)
            return ({"trader_investment_plan": REPORT}, "final")

        def slow_process(*args, **kwargs):
            time.sleep(0.03)
            return dict(DECISION)

        signal, docs = _analyze(propagate=slow_propagate,
                                process_signal=slow_process,
                                data_delay=0.01)

        self.assertEqual(len(docs), 1, msg=f"应恰好 1 条，实际 {len(docs)} 条")
        doc = docs[0]
        self.assertEqual(doc["scene"], "deep_signal")
        self.assertTrue(doc["ok"])
        self.assertIsNone(doc["error"])

        stages = doc["stages"]
        self.assertEqual(set(stages), {"data_ms", "agents_ms", "signal_ms"},
                         msg=f"stages 键不齐: {stages}")
        self.assertTrue(all(isinstance(v, int) and v >= 0
                            for v in stages.values()))
        self.assertGreaterEqual(stages["data_ms"], 5)
        self.assertGreaterEqual(stages["agents_ms"], 15)   # sleep 20ms
        self.assertGreaterEqual(stages["signal_ms"], 25)   # sleep 30ms
        self.assertGreaterEqual(doc["latency_ms"], sum(stages.values()),
                                msg="总耗时必须覆盖三段之和")

        # TradingAgents 拿不到真 token：必须明确标 estimate，token 仍是估算口径
        self.assertEqual(doc["token_source"], "estimate")
        self.assertEqual(doc["prompt_chars"], len(REPORT))
        self.assertEqual(doc["prompt_tokens"],
                         estimate_tokens(len(REPORT)))
        expected_completion = len(json.dumps(DECISION, ensure_ascii=False))
        self.assertEqual(doc["completion_chars"], expected_completion)
        self.assertEqual(doc["completion_tokens"],
                         estimate_tokens(expected_completion))
        self.assertEqual(doc["total_tokens"],
                         doc["prompt_tokens"] + doc["completion_tokens"])

        # 计时/记账改动不能碰 reasoning 文案。深析的 `[深度分析]` 前缀是
        # 2026-11-19 有意加的对外契约（与 `[快速分析]` 对称），本条只守计时。
        self.assertTrue(signal.reasoning.startswith("[深度分析] 维持持有"),
                        msg=f"reasoning 被改动: {signal.reasoning!r}")

    def test_propagate_failure_keeps_agents_stage(self):
        def slow_fail(*args, **kwargs):
            time.sleep(0.02)
            raise ConnectionError("boom")

        signal, docs = _analyze(propagate=slow_fail, data_delay=0.01)

        self.assertEqual(len(docs), 1, msg=f"应恰好 1 条，实际 {len(docs)} 条")
        doc = docs[0]
        self.assertFalse(doc["ok"])
        self.assertIn("ConnectionError", doc["error"])
        self.assertIn("boom", doc["error"])

        stages = doc["stages"]
        self.assertEqual(set(stages), {"data_ms", "agents_ms", "signal_ms"})
        self.assertGreaterEqual(stages["agents_ms"], 15)
        self.assertEqual(stages["signal_ms"], 0)
        self.assertGreaterEqual(doc["latency_ms"], sum(stages.values()))
        self.assertEqual(doc["token_source"], "estimate")
        # 返回值语义不变：仍是「分析异常」持有信号
        self.assertEqual(signal.reasoning, "分析异常: boom")

    def test_process_signal_failure_records_signal_stage_once(self):
        def slow_fail(*args, **kwargs):
            time.sleep(0.02)
            raise RuntimeError("ps boom")

        signal, docs = _analyze(process_signal=slow_fail, data_delay=0.01)

        self.assertEqual(len(docs), 1,
                         msg="process_signal 抛异常时不能重复记账")
        doc = docs[0]
        self.assertFalse(doc["ok"])
        self.assertEqual(doc["error"], "RuntimeError: ps boom")

        stages = doc["stages"]
        self.assertEqual(set(stages), {"data_ms", "agents_ms", "signal_ms"})
        self.assertGreaterEqual(stages["signal_ms"], 15)
        self.assertGreaterEqual(doc["latency_ms"], sum(stages.values()))
        self.assertEqual(doc["token_source"], "estimate")
        self.assertIn("ps boom", signal.reasoning)

    def test_import_failure_records_data_stage_only(self):
        signal, docs = _analyze(break_ta_import=True)

        self.assertEqual(len(docs), 1, msg=f"应恰好 1 条，实际 {len(docs)} 条")
        doc = docs[0]
        self.assertFalse(doc["ok"])
        # sys.modules 里放 None 时 CPython 抛 ModuleNotFoundError（ImportError 子类）
        self.assertRegex(doc["error"], r"(ModuleNotFoundError|ImportError)")

        stages = doc["stages"]
        self.assertEqual(set(stages), {"data_ms", "agents_ms", "signal_ms"})
        self.assertGreaterEqual(stages["data_ms"], 0)
        self.assertEqual(stages["agents_ms"], 0)
        self.assertEqual(stages["signal_ms"], 0)
        self.assertGreaterEqual(doc["latency_ms"], sum(stages.values()))
        self.assertEqual(doc["token_source"], "estimate")
        self.assertTrue(signal.reasoning.startswith("分析异常: "))


if __name__ == "__main__":
    unittest.main()
