# -*- coding: utf-8 -*-
"""``Signal.decision_source``：这次结论是模型给的，还是机械规则改的。

背景
----
``signals`` 表里 45 条「买入」有 28 条不是模型结论 —— 是
``signal_history.enforce_ceiling()`` 把模型的「持有」改写成了「买入」。
此前只能靠 ``reasoning`` 里的 ``［自动升级］`` 字符串去猜，文案一改统计就断。

本模块只验证 ``analyst.py`` 是否把**最终生效**的来源传给 ``Signal``：

- 模型原样输出 → ``model``；
- ``enforce_floor`` 降级 → ``rule_floor``；
- ``enforce_ceiling`` 升级 → ``rule_upgrade``；
- 两条都命中 → 后执行的 ceiling 覆盖 floor（以最终动作为准）。

做法
----
测试刻意不依赖 ``models.py`` 里的字段：patch ``backend.engine.analyst.Signal``
捕获构造 kwargs，因此字段还没落地时也能独立跑。模型调用、新闻、因子、行情、
历史结论全部打桩：不连 Mongo、不联网、不读真 K 线。
"""

import sys
import types
import unittest
from contextlib import ExitStack
from unittest import mock

from backend.engine import analyst, signal_history
from backend.models import Action

# `patch.dict(sys.modules, ...)` 退出时会把 with 块内**新导入**的模块从
# sys.modules 抹掉（恢复到进入时的快照）。若 numpy 在块内首次导入，它的 C
# 扩展已经初始化过一次，下一个用例再导入就会报
# `ImportError: cannot load module more than once per process`。
# 所以把重依赖提前导进来，让快照里本来就有它。
from backend.engine import qbot_strategies  # noqa: F401

_FAST_LLM_CFG = {
    "provider": "opencode", "api_key": "test",
    "base_url": "https://example.invalid",
    "quick_model": "quick-model", "quick_model2": None,
    "timeout_s": 60, "second_timeout_s": 20,
}

_DEEP_LLM_CFG = {
    "provider": "openai", "base_url": "http://127.0.0.1:9/v1",
    "api_key": "sk-test-not-real",
    "deep_model": "deep-test-model", "quick_model": "quick-test-model",
    "max_debate_rounds": 1, "max_risk_discuss_rounds": 1,
    "timeout_s": 5, "extra_headers": None, "ta_memory": False,
}


def _decision(action: str) -> dict:
    """模型返回的决策 dict（两条路径的 process_signal/_invoke 都用它）。"""
    return {"action": action, "confidence": 0.62,
            "reasoning": "模型给出的结论", "target_price": None,
            "risk_score": 0.2}


def _tech(score: float) -> dict:
    """八因子结果：覆盖充足，只有分数按用例变化。"""
    return {"score": score, "summary": "八因子 5 多 3 空", "signals": [],
            "coverage": 0.8, "evaluable": True, "data_gap": None}


def _capture_signal(stack: ExitStack):
    """把 ``analyst.Signal`` 换成 mock，返回可断言 kwargs 的构造器。

    ``analyze_stock`` / ``analyze_stock_fast`` 末尾会格式化
    ``signal.confidence``，所以 return_value 必须带一个真 float。
    """
    ctor = stack.enter_context(mock.patch("backend.engine.analyst.Signal"))
    ctor.return_value.confidence = 0.62
    return ctor


def _kwargs(ctor):
    """取出唯一一次 ``Signal(...)`` 的关键字参数。"""
    if ctor.call_count != 1:
        raise AssertionError(f"Signal 应只构造一次，实际 {ctor.call_count} 次")
    return ctor.call_args.kwargs


def _run_fast(*, model_action, floor_impl, ceiling_impl, score):
    """跑一次 ``analyze_stock_fast``，返回捕获 Signal kwargs 的构造器替身。"""
    with ExitStack() as stack:
        ctor = _capture_signal(stack)
        stack.enter_context(mock.patch(
            "backend.engine.qbot_strategies.evaluate_symbol",
            return_value=_tech(score)))
        stack.enter_context(mock.patch(
            "backend.engine.news_sentiment.score_news_sentiment",
            return_value={"score": 0.6, "summary": "", "headlines": []}))
        stack.enter_context(mock.patch(
            "backend.feed.get_batch_quotes",
            return_value={"512800": {"price": 1.0, "name": "测试ETF"}}))
        stack.enter_context(mock.patch(
            "backend.engine.signal_history.for_prompt", return_value=[]))
        stack.enter_context(mock.patch(
            "backend.engine.analyst._review_calibration", return_value=""))
        stack.enter_context(mock.patch(
            "backend.engine.analyst.get_llm_config",
            return_value=dict(_FAST_LLM_CFG)))
        stack.enter_context(mock.patch("backend.engine.analyst._set_env"))
        stack.enter_context(mock.patch(
            "backend.engine.analyst._invoke_quick_llm",
            return_value=(_decision(model_action), "quick-model", None)))
        stack.enter_context(mock.patch(
            "backend.engine.signal_history.reversal_note", return_value=""))
        stack.enter_context(mock.patch(
            "backend.engine.signal_history.enforce_floor",
            side_effect=floor_impl))
        stack.enter_context(mock.patch(
            "backend.engine.signal_history.enforce_ceiling",
            side_effect=ceiling_impl))
        stack.enter_context(mock.patch(
            "backend.engine.signal_history.ceiling_coverage_note",
            return_value=""))
        stack.enter_context(mock.patch(
            "backend.engine.signal_history.buy_confidence_guard",
            side_effect=lambda action, score, confidence, gate: (confidence, "")))
        stack.enter_context(mock.patch(
            "backend.engine.claim_check.check_claims", return_value=[]))
        stack.enter_context(mock.patch(
            "backend.engine.analyst.get_config", return_value={"risk": {}}))
        analyst.analyze_stock_fast("512800", instrument_type="etf_sector")
    return ctor


def _run_deep(*, model_action, floor_impl, ceiling_impl, score):
    """跑一次 ``analyze_stock``，TradingAgents 全部用内存替身，不联网/不读库。"""
    graph = mock.MagicMock(name="TradingAgentsGraphInstance")
    graph.propagate.return_value = (
        {"trader_investment_plan": "多头排列，建议持有"}, "final")
    processor = mock.MagicMock(name="SignalProcessorInstance")
    processor.process_signal.return_value = _decision(model_action)

    with ExitStack() as stack:
        ctor = _capture_signal(stack)
        stack.enter_context(mock.patch.dict(sys.modules, {
            "tradingagents": types.SimpleNamespace(),
            "tradingagents.graph": types.SimpleNamespace(),
            "tradingagents.graph.signal_processing": types.SimpleNamespace(
                SignalProcessor=mock.MagicMock(return_value=processor)),
            "tradingagents.graph.trading_graph": types.SimpleNamespace(
                TradingAgentsGraph=mock.MagicMock(return_value=graph)),
            "tradingagents.default_config": types.SimpleNamespace(
                DEFAULT_CONFIG={}),
            "langchain_openai": types.SimpleNamespace(
                ChatOpenAI=mock.MagicMock(
                    return_value=mock.MagicMock(name="quick_llm"))),
        }))
        stack.enter_context(mock.patch(
            "backend.engine.analyst.get_llm_config",
            return_value=dict(_DEEP_LLM_CFG)))
        stack.enter_context(mock.patch(
            "backend.engine.analyst.get_ta_path", return_value=""))
        stack.enter_context(mock.patch("backend.engine.analyst._set_env"))
        stack.enter_context(mock.patch(
            "backend.engine.analyst._maybe_disable_ta_memory"))
        stack.enter_context(mock.patch(
            "backend.config.get_instrument_meta",
            return_value={"has_fundamental": True}))
        stack.enter_context(mock.patch("backend.engine.ta_data_bridge.install"))
        stack.enter_context(mock.patch(
            "backend.engine.ta_data_bridge.is_etf", return_value=False))
        stack.enter_context(mock.patch(
            "backend.engine.analyst._local_evidence", return_value=""))
        stack.enter_context(mock.patch("backend.engine.analyst._record_llm"))
        stack.enter_context(mock.patch(
            "backend.engine.qbot_strategies.evaluate_symbol",
            return_value=_tech(score)))
        stack.enter_context(mock.patch(
            "backend.engine.news_sentiment.score_news_sentiment",
            return_value={"score": 0.6, "summary": "", "headlines": []}))
        stack.enter_context(mock.patch(
            "backend.engine.claim_check.check_claims", return_value=[]))
        stack.enter_context(mock.patch(
            "backend.engine.signal_history.reversal_note", return_value=""))
        stack.enter_context(mock.patch(
            "backend.engine.signal_history.divergence_note", return_value=""))
        stack.enter_context(mock.patch(
            "backend.engine.signal_history.enforce_floor",
            side_effect=floor_impl))
        stack.enter_context(mock.patch(
            "backend.engine.signal_history.enforce_ceiling",
            side_effect=ceiling_impl))
        stack.enter_context(mock.patch(
            "backend.engine.signal_history.ceiling_coverage_note",
            return_value=""))
        stack.enter_context(mock.patch(
            "backend.engine.signal_history.buy_confidence_guard",
            side_effect=lambda action, score, confidence, gate: (confidence, "")))
        stack.enter_context(mock.patch(
            "backend.engine.analyst.get_config", return_value={"risk": {}}))
        analyst.analyze_stock("600519", "2026-01-05",
                              instrument_type="stock")
    return ctor


class DecisionSourceFastPathTest(unittest.TestCase):
    """快速分析路径：四个来源分支。"""

    def test_model_hold_below_buy_line_is_model(self):
        ctor = _run_fast(
            model_action="持有",
            floor_impl=signal_history.enforce_floor,
            ceiling_impl=signal_history.enforce_ceiling,
            score=0.45)
        kwargs = _kwargs(ctor)
        self.assertEqual(kwargs["decision_source"], "model")
        self.assertEqual(kwargs["action"], Action.HOLD)

    def test_ceiling_upgrade_is_rule_upgrade(self):
        ctor = _run_fast(
            model_action="持有",
            floor_impl=signal_history.enforce_floor,
            ceiling_impl=lambda action, *a, **k: ("买入", "［自动升级］测试"),
            score=0.65)
        kwargs = _kwargs(ctor)
        self.assertEqual(kwargs["decision_source"], "rule_upgrade")
        self.assertEqual(kwargs["action"], Action.BUY)

    def test_floor_downgrade_is_rule_floor(self):
        ctor = _run_fast(
            model_action="买入",
            floor_impl=signal_history.enforce_floor,
            ceiling_impl=signal_history.enforce_ceiling,
            score=0.45)
        kwargs = _kwargs(ctor)
        self.assertEqual(kwargs["decision_source"], "rule_floor")
        self.assertEqual(kwargs["action"], Action.HOLD)

    def test_both_rules_follow_the_last_effective_one(self):
        """先 floor 后 ceiling：最终动作是买入，来源必须是最后生效的 upgrade。"""
        ctor = _run_fast(
            model_action="买入",
            floor_impl=lambda action, *a, **k: ("持有", "［自动降级］测试"),
            ceiling_impl=lambda action, *a, **k: ("买入", "［自动升级］测试"),
            score=0.55)
        kwargs = _kwargs(ctor)
        self.assertEqual(kwargs["decision_source"], "rule_upgrade")
        self.assertEqual(kwargs["action"], Action.BUY)


class DecisionSourceDeepPathTest(unittest.TestCase):
    """深度分析路径：同一组来源分支（两条路径的实现不能分叉）。"""

    def test_model_hold_below_buy_line_is_model(self):
        ctor = _run_deep(
            model_action="持有",
            floor_impl=signal_history.enforce_floor,
            ceiling_impl=signal_history.enforce_ceiling,
            score=0.45)
        kwargs = _kwargs(ctor)
        self.assertEqual(kwargs["decision_source"], "model")
        self.assertEqual(kwargs["action"], Action.HOLD)

    def test_ceiling_upgrade_is_rule_upgrade(self):
        ctor = _run_deep(
            model_action="持有",
            floor_impl=signal_history.enforce_floor,
            ceiling_impl=lambda action, *a, **k: ("买入", "［自动升级］测试"),
            score=0.65)
        kwargs = _kwargs(ctor)
        self.assertEqual(kwargs["decision_source"], "rule_upgrade")
        self.assertEqual(kwargs["action"], Action.BUY)

    def test_floor_downgrade_is_rule_floor(self):
        ctor = _run_deep(
            model_action="买入",
            floor_impl=signal_history.enforce_floor,
            ceiling_impl=signal_history.enforce_ceiling,
            score=0.45)
        kwargs = _kwargs(ctor)
        self.assertEqual(kwargs["decision_source"], "rule_floor")
        self.assertEqual(kwargs["action"], Action.HOLD)

    def test_both_rules_follow_the_last_effective_one(self):
        ctor = _run_deep(
            model_action="买入",
            floor_impl=lambda action, *a, **k: ("持有", "［自动降级］测试"),
            ceiling_impl=lambda action, *a, **k: ("买入", "［自动升级］测试"),
            score=0.55)
        kwargs = _kwargs(ctor)
        self.assertEqual(kwargs["decision_source"], "rule_upgrade")
        self.assertEqual(kwargs["action"], Action.BUY)


if __name__ == "__main__":
    unittest.main(verbosity=2)
