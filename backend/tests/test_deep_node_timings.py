"""``deep_signal`` 节点耗时（TradingAgents ``performance_metrics``）的落库测试。

背景：深度分析的三段计时里 agents 段真机实测 371s（占 95%），但 ``stages`` 只有
三个总数，看不出内部花在哪个节点。TradingAgents 在 ``final_state`` 的
``performance_metrics`` 里给了逐节点耗时，``_agent_timing`` 把它压成 <1KB 的
``agent_timing`` 字段写进 token_usage。

这里验证四件事：
1. ``_agent_timing`` 的纯函数行为：空输入、排序、截断、类别过滤、坏值不抛；
2. ``_record_llm`` 把 ``extra`` 原样透传给 ``llm_usage.record``；
3. 成功路径的落库文档带 ``agent_timing``（且 ``stages`` / ``latency_ms`` 不变）；
4. pm 缺失或 propagate 抛异常时不写 ``agent_timing``，且仍只有一条记录。

全部打桩：不联网、不连库；``tradingagents`` / ``langchain_openai`` /
``signal_history`` 的注入复用 ``test_deep_signal_failure._install_stubs``，
``llm_usage.get_db`` 换成假 collection，让真实的 ``record()`` 落 doc。

跑法：``python -m unittest backend.tests.test_deep_node_timings -v``
"""

import json
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from backend.engine import analyst
from backend.tests.test_deep_signal_failure import _install_stubs

REPORT = "多头排列，建议持有"
DECISION = {"action": "持有", "reasoning": "维持持有", "confidence": 0.6}

# 一份贴近真机的 performance_metrics：9 个节点、其中 Bull/Bear 同秒（平票），
# 类别只给 4 个（tool_calls / other 缺失），用来验证「只保留存在的类别」。
PM = {
    "total_time": 371.234,
    "node_count": 9,
    "average_node_time": 41.25,
    "slowest_node": {"name": "Trader", "time": 152.4},
    "fastest_node": {"name": "Msg Clear Bull", "time": 0.4},
    "node_timings": {
        "Trader": 152.4,
        "Bull Researcher": 61.25,
        "Bear Researcher": 61.25,
        "Risk Judge": 40.0,
        "Market Analyst": 30.0,
        "News Analyst": 20.0,
        "Fundamentals Analyst": 5.0,
        "Social Analyst": 0.9,
        "Msg Clear Bull": 0.4,
    },
    "category_timings": {
        "analyst_team": {"nodes": {}, "total": 55.9, "percentage": 15.06},
        "research_team": {"nodes": {}, "total": 122.5, "percentage": 33.02},
        "trading_team": {"nodes": {}, "total": 152.4, "percentage": 41.06},
        "message_clearing": {"nodes": {}, "total": 0.4, "percentage": 0.11},
    },
}

# 「没有传 pm」与「pm 就是 None」要分开：前者沿用 _install_stubs 的默认
# propagate（final_state 里根本没有 performance_metrics 键）。
_MISSING = object()


class _FakeCollection:
    """只实现 record() 用到的 insert_one（与 test_deep_stage_timing 同款）。"""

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


def _analyze(*, pm=_MISSING, propagate=None, process_signal=None):
    """跑一次 ``analyze_stock``，返回 ``(signal, 落库 docs)``。

    ``pm`` 不是 sentinel 时，让 stub 的 ``propagate`` 返回带
    ``performance_metrics`` 的 final_state；否则沿用默认 stub。
    """
    collection = _FakeCollection()
    db = _FakeDB(collection)
    if pm is not _MISSING:
        def _propagate(*args, **kwargs):
            return ({"trader_investment_plan": REPORT,
                     "performance_metrics": pm}, "final")
        propagate = _propagate
    with ExitStack() as stack:
        _install_stubs(stack, propagate=propagate,
                       process_signal=process_signal,
                       patch_record_llm=False, report=REPORT)
        stack.enter_context(patch("backend.engine.llm_usage.get_db",
                                  return_value=db))
        signal = analyst.analyze_stock("600519", "2026-01-05",
                                       instrument_type="stock")
    return signal, collection.docs


class AgentTimingFunctionTest(unittest.TestCase):
    """``_agent_timing(pm)``：纯函数，坏数据只能少记、不能抛。"""

    def test_none_empty_and_non_dict_return_none(self):
        for value in (None, {}, [], "", 0, False, "performance_metrics"):
            with self.subTest(value=value):
                self.assertIsNone(analyst._agent_timing(value))

    def test_standard_pm_extracts_total_nodes_and_top(self):
        out = analyst._agent_timing(PM)

        self.assertEqual(out["total_s"], 371.23)
        self.assertEqual(out["nodes"], 9)
        # 降序取前 5；Bull/Bear 同为 61.25，平票按名称升序（Bear 在前）。
        self.assertEqual(out["top"], [
            {"node": "Trader", "s": 152.4},
            {"node": "Bear Researcher", "s": 61.25},
            {"node": "Bull Researcher", "s": 61.25},
            {"node": "Risk Judge", "s": 40.0},
            {"node": "Market Analyst", "s": 30.0},
        ])
        self.assertEqual(len(out["top"]), 5, msg="最多只留 5 个节点")

    def test_top_limited_to_five_nodes(self):
        timings = {f"Node {i:02d}": float(i) for i in range(12)}

        out = analyst._agent_timing({"total_time": 100.0,
                                     "node_count": 12,
                                     "node_timings": timings})

        self.assertEqual(len(out["top"]), 5)
        self.assertEqual([item["node"] for item in out["top"]],
                         ["Node 11", "Node 10", "Node 09", "Node 08", "Node 07"])
        self.assertEqual(out["nodes"], 12)

    def test_category_pct_only_present_and_rounded_to_one_decimal(self):
        out = analyst._agent_timing(PM)

        # 只保留 pm 里出现的 4 类，且按固定类别顺序（不是 pm 的插入顺序）。
        self.assertEqual(out["category_pct"], {
            "analyst_team": 15.1,
            "message_clearing": 0.1,
            "research_team": 33.0,
            "trading_team": 41.1,
        })
        self.assertEqual(list(out["category_pct"]),
                         ["analyst_team", "message_clearing",
                          "research_team", "trading_team"])
        self.assertNotIn("tool_calls", out["category_pct"])
        self.assertNotIn("other", out["category_pct"])

    def test_bad_categories_skipped_without_raising(self):
        pm = {"total_time": 10.0,
              "category_timings": {
                  "analyst_team": {"percentage": None},       # 缺失值
                  "tool_calls": {"percentage": "0.5"},        # 字符串
                  "message_clearing": {"percentage": True},   # bool 不是数值
                  "research_team": {},                        # 没有 percentage
                  "trading_team": 12.3,                       # 不是 dict
                  "other": {"percentage": 0.0},               # 合法的 0
              }}

        out = analyst._agent_timing(pm)

        self.assertEqual(out["category_pct"], {"other": 0.0},
                         msg="坏类别必须跳过，合法的 0 要保留")
        self.assertEqual(out["top"], [])
        self.assertEqual(out["nodes"], 0, msg="node_count 缺失时退回有效节点数")

    def test_empty_or_bad_node_timings_does_not_raise(self):
        for timings in (None, {}, [], {"a": "1.0", "b": None,
                                       "c": True, "d": float("nan"),
                                       "e": [1.0]}):
            with self.subTest(timings=timings):
                out = analyst._agent_timing({"node_timings": timings})
                self.assertEqual(out["top"], [])
                self.assertEqual(out["nodes"], 0)
                self.assertEqual(out["total_s"], 0.0)

    def test_total_time_missing_falls_back_to_node_sum(self):
        out = analyst._agent_timing({
            "node_timings": {"A": 1.5, "B": 2.25},
        })

        self.assertEqual(out["total_s"], 3.75)
        self.assertEqual(out["nodes"], 2)
        self.assertEqual([item["node"] for item in out["top"]], ["B", "A"])

    def test_output_stays_under_one_kilobyte(self):
        pm = {
            "total_time": 371.234,
            "node_count": 40,
            "node_timings": {f"Very Long TradingAgents Node Name {i:02d}": i * 3.7
                             for i in range(40)},
            "category_timings": {
                key: {"percentage": 16.6666} for key in
                ("analyst_team", "tool_calls", "message_clearing",
                 "research_team", "trading_team", "other")
            },
        }

        out = analyst._agent_timing(pm)
        size = len(json.dumps(out, ensure_ascii=False).encode("utf-8"))

        self.assertLess(size, 1024, msg=f"agent_timing 体积 {size}B 超过 1KB")
        self.assertEqual(len(out["top"]), 5)


class RecordLlmExtraTest(unittest.TestCase):
    """``_record_llm`` 必须把 ``extra`` 原样交给 ``llm_usage.record``。"""

    def test_passes_extra_through(self):
        payload = {"agent_timing": analyst._agent_timing(PM)}

        with patch("backend.engine.llm_usage.record") as writer:
            analyst._record_llm("quick-test-model", {"provider": "openai"},
                                "deep_signal", 1234, 10, 20, True,
                                stages={"data_ms": 1, "agents_ms": 2,
                                        "signal_ms": 3},
                                extra=payload)

        self.assertEqual(writer.call_count, 1)
        kwargs = writer.call_args.kwargs
        self.assertIs(kwargs["extra"], payload,
                      msg="extra 应原样透传，不能在 _record_llm 里重新拼")
        self.assertEqual(kwargs["stages"],
                         {"data_ms": 1, "agents_ms": 2, "signal_ms": 3})
        self.assertEqual(kwargs["extra"]["agent_timing"]["total_s"], 371.23)

    def test_extra_defaults_to_none(self):
        with patch("backend.engine.llm_usage.record") as writer:
            analyst._record_llm("m", {}, "deep_signal", 1, 0, 0, False, "boom")

        self.assertIsNone(writer.call_args.kwargs["extra"])


class AnalyzeStockAgentTimingTest(unittest.TestCase):
    """接线：``performance_metrics`` → ``agent_timing`` 落库。"""

    def test_success_doc_contains_agent_timing(self):
        signal, docs = _analyze(pm=PM)

        self.assertEqual(len(docs), 1, msg=f"应恰好 1 条，实际 {len(docs)} 条")
        doc = docs[0]
        self.assertTrue(doc["ok"])
        # llm_usage.record 把 extra 的键平铺进 doc（不是 doc["extra"]["agent_timing"]）。
        timing = doc["agent_timing"]
        self.assertEqual(timing["total_s"], 371.23)
        self.assertEqual(timing["nodes"], 9)
        self.assertEqual(timing["top"][0]["node"], "Trader")
        self.assertEqual(timing["category_pct"]["trading_team"], 41.1)

        # 三段计时 / 返回值语义不能被这次改动碰掉
        self.assertEqual(set(doc["stages"]),
                         {"data_ms", "agents_ms", "signal_ms"})
        self.assertGreaterEqual(doc["latency_ms"], sum(doc["stages"].values()))
        self.assertEqual(doc["token_source"], "estimate")
        self.assertEqual(signal.action.value, "持有")
        self.assertAlmostEqual(signal.confidence, 0.6)

    def test_success_without_pm_omits_agent_timing(self):
        # 默认 stub 的 final_state 没有 performance_metrics 键
        _signal, docs = _analyze()

        self.assertEqual(len(docs), 1)
        self.assertNotIn("agent_timing", docs[0])

    def test_success_with_pm_none_omits_agent_timing(self):
        _signal, docs = _analyze(pm=None)

        self.assertEqual(len(docs), 1)
        self.assertNotIn("agent_timing", docs[0])

    def test_process_signal_failure_still_records_agent_timing(self):
        signal, docs = _analyze(pm=PM,
                                process_signal=RuntimeError("ps boom"))

        self.assertEqual(len(docs), 1,
                         msg="process_signal 抛异常时不能重复记账")
        doc = docs[0]
        self.assertFalse(doc["ok"])
        self.assertEqual(doc["error"], "RuntimeError: ps boom")
        # propagate 已返回 pm，失败路径也该留下节点耗时，才能分辨「慢在哪」
        self.assertEqual(doc["agent_timing"]["top"][0]["node"], "Trader")
        self.assertEqual(doc["agent_timing"]["total_s"], 371.23)
        self.assertIn("ps boom", signal.reasoning)

    def test_propagate_failure_records_one_doc_without_agent_timing(self):
        signal, docs = _analyze(propagate=ConnectionError("boom"))

        self.assertEqual(len(docs), 1,
                         msg="propagate 失败仍应恰好一条记录")
        doc = docs[0]
        self.assertFalse(doc["ok"])
        self.assertIn("ConnectionError", doc["error"])
        self.assertNotIn("agent_timing", doc,
                         msg="没有 pm 时不能凭空写节点耗时")
        self.assertEqual(doc["stages"]["signal_ms"], 0)
        self.assertEqual(signal.reasoning, "分析异常: boom")


if __name__ == "__main__":
    unittest.main()
