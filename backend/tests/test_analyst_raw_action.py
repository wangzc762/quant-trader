# -*- coding: utf-8 -*-
"""``Signal.raw_action`` / ``Signal.raw_confidence``：模型原判的旁路记录。

背景
----
生产库实测 490 条 real 信号里 115 条（23.5%）的动作不是模型原判 —— 88 条被
``signal_history.enforce_floor()`` 降级、27 条被 ``enforce_ceiling()`` 升级，
置信度还会被 ``upgrade_confidence`` / ``buy_confidence_guard`` 再抬一次。
此前模型原判只留在 ``reasoning`` 的散文里，任何「规则改写了多少、模型原判
准不准」的统计都得先解析文本。

本模块验证 ``analyst.py`` 的两条路径（``analyze_stock`` 深度 /
``analyze_stock_fast`` 快速）都在**任何规则改写之前**捕获原判与原始置信度：

- 模型「持有 0.58」被 ceiling 升级为买入 → 最终 ``买入 0.70``，而
  ``raw_action == "持有"``、``raw_confidence == 0.58``；
- 模型「买入」被 floor 降级 → 最终持有，``raw_action`` 仍是「买入」；
- 没有改写 → ``raw_action == action.value``、``raw_confidence == confidence``；
- 模型没给 confidence → 按现有默认 0.5 捕获；
- 异常占位 → 两者皆 ``None``（不把「没有结论」伪装成「模型判持有」）。

做法
----
patch ``backend.engine.analyst.Signal`` 捕获构造 kwargs，模型调用 / 新闻 /
因子 / 行情 / 历史结论 / 记账全部打桩：不连 Mongo、不联网、不读真 K 线。
另有一个契约用例用真实 ``Signal`` 构造捕获到的 kwargs，钉住「这两个字段
确实存在于 ``backend/models.py``」—— 字段缺失时这里会直接失败。
"""

import sys
import types
import unittest
from contextlib import ExitStack
from unittest import mock

from backend.engine import analyst, signal_history
from backend.models import Action, Signal as RealSignal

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

_UPGRADE_NOTE = "［自动升级］测试"
_FLOOR_NOTE = "［自动降级］测试"


def _decision(action: str, confidence=0.62) -> dict:
    """模型返回的决策 dict（两条路径的 process_signal/_invoke 都用它）。

    ``confidence=None`` 表示模型**没给**这个键（验证默认 0.5 的捕获）。
    """
    d = {"action": action, "reasoning": "模型给出的结论",
         "target_price": None, "risk_score": 0.2}
    if confidence is not None:
        d["confidence"] = confidence
    return d


def _tech(score: float) -> dict:
    """八因子结果：覆盖充足，只有分数按用例变化。"""
    return {"score": score, "summary": "八因子 5 多 3 空", "signals": [],
            "coverage": 0.8, "evaluable": True, "data_gap": None}


def _capture_signal(stack: ExitStack):
    """把 ``analyst.Signal`` 换成 mock，返回可断言 kwargs 的构造器。"""
    ctor = stack.enter_context(mock.patch("backend.engine.analyst.Signal"))
    ctor.return_value.confidence = 0.62
    return ctor


def _kwargs(ctor):
    """取出唯一一次 ``Signal(...)`` 的关键字参数。"""
    if ctor.call_count != 1:
        raise AssertionError(f"Signal 应只构造一次，实际 {ctor.call_count} 次")
    return ctor.call_args.kwargs


def _upgrade(action, *args, **kwargs):
    """enforce_ceiling 替身：无条件下令升级为买入。"""
    return "买入", _UPGRADE_NOTE


def _downgrade(action, *args, **kwargs):
    """enforce_floor 替身：无条件下令降级为持有。"""
    return "持有", _FLOOR_NOTE


def _run_fast(*, decision=None, floor=None, ceiling=None, score=0.45,
              invoke_error=None):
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
        if invoke_error is not None:
            stack.enter_context(mock.patch(
                "backend.engine.analyst._invoke_quick_llm",
                return_value=(None, "", invoke_error)))
        else:
            stack.enter_context(mock.patch(
                "backend.engine.analyst._invoke_quick_llm",
                return_value=(decision, "quick-model", None)))
        stack.enter_context(mock.patch(
            "backend.engine.signal_history.reversal_note", return_value=""))
        stack.enter_context(mock.patch(
            "backend.engine.signal_history.enforce_floor",
            side_effect=floor or signal_history.enforce_floor))
        stack.enter_context(mock.patch(
            "backend.engine.signal_history.enforce_ceiling",
            side_effect=ceiling or signal_history.enforce_ceiling))
        stack.enter_context(mock.patch(
            "backend.engine.signal_history.ceiling_coverage_note",
            return_value=""))
        # 置信度保底单独测过（升级用例里用真函数、结果恰好不再抬）；这里让
        # 它保持入参，避免「到底抬没抬」混进原判的断言里。
        stack.enter_context(mock.patch(
            "backend.engine.signal_history.buy_confidence_guard",
            side_effect=lambda action, score, confidence, gate: (confidence, "")))
        stack.enter_context(mock.patch(
            "backend.engine.claim_check.check_claims", return_value=[]))
        stack.enter_context(mock.patch(
            "backend.engine.analyst.get_config", return_value={"risk": {}}))
        analyst.analyze_stock_fast("512800", instrument_type="etf_sector")
    return ctor


def _run_deep(*, decision=None, floor=None, ceiling=None, score=0.45,
              process_error=None):
    """跑一次 ``analyze_stock``，TradingAgents 全部用内存替身，不联网/不读库。"""
    graph = mock.MagicMock(name="TradingAgentsGraphInstance")
    graph.propagate.return_value = (
        {"trader_investment_plan": "多头排列，建议持有"}, "final")
    processor = mock.MagicMock(name="SignalProcessorInstance")
    if process_error is not None:
        processor.process_signal.side_effect = process_error
    else:
        processor.process_signal.return_value = decision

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
        # 记账是旁路（会写 Mongo）：这里是「不连库」的关键一处。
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
            side_effect=floor or signal_history.enforce_floor))
        stack.enter_context(mock.patch(
            "backend.engine.signal_history.enforce_ceiling",
            side_effect=ceiling or signal_history.enforce_ceiling))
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


class AnalyRawActionDeepPathTest(unittest.TestCase):
    """深度分析：规则改写前后两个值都要留下。"""

    def test_ceiling_upgrade_keeps_model_hold_as_raw(self):
        """模型「持有 0.58」→ ceiling 升级买入：最终买入 0.70，原判持有 0.58。"""
        ctor = _run_deep(
            decision=_decision("持有", 0.58),
            ceiling=_upgrade, score=0.65)
        kwargs = _kwargs(ctor)
        self.assertEqual(kwargs["action"], Action.BUY)
        self.assertEqual(kwargs["decision_source"], "rule_upgrade")
        # 真实 upgrade_confidence(0.58, 0.65) = 0.70：升级必须把置信度抬过门槛。
        self.assertEqual(kwargs["confidence"], 0.70)
        # 旁路记录的是升级**之前**的值。
        self.assertEqual(kwargs["raw_action"], "持有")
        self.assertEqual(kwargs["raw_confidence"], 0.58)
        # 既有行为逐字节不动：理由仍是「升级说明 + 模型理由 + 抬升说明」。
        self.assertEqual(
            kwargs["reasoning"],
            "[深度分析] " + _UPGRADE_NOTE + "模型给出的结论"
            "（置信度由 0.58 抬至 0.70 以满足风控门槛）")

    def test_floor_downgrade_keeps_model_buy_as_raw(self):
        """模型「买入 0.62」被 floor 降级：最终持有 0.50，原判买入 0.62。"""
        ctor = _run_deep(decision=_decision("买入", 0.62), score=0.45)
        kwargs = _kwargs(ctor)
        self.assertEqual(kwargs["action"], Action.HOLD)
        self.assertEqual(kwargs["decision_source"], "rule_floor")
        self.assertEqual(kwargs["confidence"], 0.50)
        self.assertEqual(kwargs["raw_action"], "买入")
        self.assertEqual(kwargs["raw_confidence"], 0.62)

    def test_no_rewrite_raw_equals_final(self):
        """没有规则改写：原判与最终值必须完全一致（旁路字段不是空占位）。"""
        ctor = _run_deep(decision=_decision("持有", 0.58), score=0.45)
        kwargs = _kwargs(ctor)
        self.assertEqual(kwargs["decision_source"], "model")
        self.assertEqual(kwargs["raw_action"], kwargs["action"].value)
        self.assertEqual(kwargs["raw_confidence"], kwargs["confidence"])
        self.assertEqual(kwargs["raw_action"], "持有")
        self.assertEqual(kwargs["raw_confidence"], 0.58)
        self.assertEqual(kwargs["reasoning"], "[深度分析] 模型给出的结论")

    def test_missing_confidence_defaults_to_half(self):
        """模型没给 confidence：按现有默认 0.5 捕获，不能变成 None。"""
        ctor = _run_deep(decision=_decision("持有", None), score=0.45)
        kwargs = _kwargs(ctor)
        self.assertEqual(kwargs["raw_confidence"], 0.5)
        self.assertEqual(kwargs["raw_confidence"], kwargs["confidence"])


class AnalyRawActionFastPathTest(unittest.TestCase):
    """快速分析：同一套断言（两条路径的实现不能分叉）。"""

    def test_ceiling_upgrade_keeps_model_hold_as_raw(self):
        """模型「持有 0.58」→ ceiling 升级买入：最终买入 0.70，原判持有 0.58。"""
        ctor = _run_fast(
            decision=_decision("持有", 0.58),
            ceiling=_upgrade, score=0.65)
        kwargs = _kwargs(ctor)
        self.assertEqual(kwargs["action"], Action.BUY)
        self.assertEqual(kwargs["decision_source"], "rule_upgrade")
        self.assertEqual(kwargs["confidence"], 0.70)
        self.assertEqual(kwargs["raw_action"], "持有")
        self.assertEqual(kwargs["raw_confidence"], 0.58)
        self.assertEqual(
            kwargs["reasoning"],
            "[快速分析] " + _UPGRADE_NOTE + "模型给出的结论"
            "（置信度由 0.58 抬至 0.70 以满足风控门槛）")

    def test_floor_downgrade_keeps_model_buy_as_raw(self):
        """模型「买入 0.62」被 floor 降级：最终持有 0.50，原判买入 0.62。"""
        ctor = _run_fast(decision=_decision("买入", 0.62), score=0.45)
        kwargs = _kwargs(ctor)
        self.assertEqual(kwargs["action"], Action.HOLD)
        self.assertEqual(kwargs["decision_source"], "rule_floor")
        self.assertEqual(kwargs["confidence"], 0.50)
        self.assertEqual(kwargs["raw_action"], "买入")
        self.assertEqual(kwargs["raw_confidence"], 0.62)

    def test_no_rewrite_raw_equals_final(self):
        """没有规则改写：原判与最终值完全一致。"""
        ctor = _run_fast(decision=_decision("持有", 0.58), score=0.45)
        kwargs = _kwargs(ctor)
        self.assertEqual(kwargs["decision_source"], "model")
        self.assertEqual(kwargs["raw_action"], kwargs["action"].value)
        self.assertEqual(kwargs["raw_confidence"], kwargs["confidence"])
        self.assertEqual(kwargs["raw_action"], "持有")
        self.assertEqual(kwargs["raw_confidence"], 0.58)
        self.assertEqual(kwargs["reasoning"], "[快速分析] 模型给出的结论")

    def test_missing_confidence_defaults_to_half(self):
        """模型没给 confidence：按现有默认 0.5 捕获。"""
        ctor = _run_fast(decision=_decision("持有", None), score=0.45)
        kwargs = _kwargs(ctor)
        self.assertEqual(kwargs["raw_confidence"], 0.5)
        self.assertEqual(kwargs["raw_confidence"], kwargs["confidence"])


class AnalyRawActionPlaceholderTest(unittest.TestCase):
    """异常占位不是模型判断：原判与原始置信度都必须为空。"""

    def test_deep_exception_placeholder_has_no_raw_values(self):
        """深度路径 process_signal 抛异常 → 占位 Signal，raw_* 为 None。"""
        with self.assertLogs("backend.engine.analyst", level="ERROR"):
            ctor = _run_deep(
                process_error=ValueError("模型未返回有效交易决策"))
        kwargs = _kwargs(ctor)
        self.assertEqual(kwargs["action"], Action.HOLD)
        self.assertEqual(kwargs["confidence"], 0.0)
        self.assertIsNone(kwargs["decision_source"])
        self.assertIsNone(kwargs["raw_action"])
        self.assertIsNone(kwargs["raw_confidence"])

    def test_fast_llm_failure_placeholder_has_no_raw_values(self):
        """快速路径 LLM 返回 None → 占位 Signal，raw_* 为 None。"""
        with self.assertLogs("backend.engine.analyst", level="ERROR"):
            ctor = _run_fast(invoke_error="网关超时")
        kwargs = _kwargs(ctor)
        self.assertEqual(kwargs["action"], Action.HOLD)
        self.assertEqual(kwargs["confidence"], 0.0)
        self.assertIsNone(kwargs["decision_source"])
        self.assertIsNone(kwargs["raw_action"])
        self.assertIsNone(kwargs["raw_confidence"])


class AnalyRawActionSignalContractTest(unittest.TestCase):
    """``backend/models.py`` 的字段契约：捕获到的 kwargs 必须能构造真实 Signal。"""

    def test_real_signal_accepts_raw_fields(self):
        ctor = _run_deep(
            decision=_decision("持有", 0.58),
            ceiling=_upgrade, score=0.65)
        kwargs = _kwargs(ctor)
        signal = RealSignal(**kwargs)
        self.assertEqual(signal.raw_action, "持有")
        self.assertEqual(signal.raw_confidence, 0.58)
        # 最终值不受旁路字段影响。
        self.assertEqual(signal.action, Action.BUY)
        self.assertEqual(signal.confidence, 0.70)


if __name__ == "__main__":
    unittest.main(verbosity=2)
