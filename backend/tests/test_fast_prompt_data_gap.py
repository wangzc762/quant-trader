# -*- coding: utf-8 -*-
"""快速分析的数据缺口透传：``evaluable`` / ``data_gap`` 契约。

背景：``qbot_strategies.evaluate_symbol`` 在 K 线不足时返回
``{"score": 0.5, "evaluable": False, "data_gap": "bars", ...}``。0.5 只是给
旧调用方的占位分，不代表「中性」。如果 prompt 只带「技术综合评分 0.5」，
模型和日报读者都分不清「真的中性」与「根本没数据」；``analyze_stock_fast``
的 reasoning 也需要显式标注，否则数据缺口会被当成普通持有结论。

覆盖：
1. ``evaluable=False, data_gap="bars"`` → payload 的 ``数据缺口 == "bars"``，
   且六段分段之和 == prompt 长度；
2. ``evaluable=False`` 但 ``data_gap=None`` → 回退文案「数据不足」，不能是 None；
3. 正常 ``evaluable=True`` → ``数据缺口 is None``；
4. 旧返回值（没有两个键）→ 按可评兼容，``数据缺口 is None``；
5. ``analyze_stock_fast`` 的最终 reasoning 前缀只加一次；evaluable=True 或
   旧返回值时不加。
"""
import json
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from backend.engine import analyst
from backend.engine.analyst import build_fast_prompt, fast_prompt_sections
from backend.engine.signal_history import PROMPT_RULE

TECH_OK = {
    "score": 0.607,
    "summary": "八因子 5 多 3 空，EMA 多头、RSRS 偏弱",
    "signals": [
        {"name": "EMA", "vote": "多", "reason": "价格在 20 日线上方"},
        {"name": "RSRS", "vote": "空", "reason": "阻力支撑相对强度偏弱"},
        {"name": "MACD", "vote": "多", "reason": "柱线由负转正"},
    ],
    "coverage": 0.75,
    "evaluable": True,
    "data_gap": None,
}
TECH_GAP_BARS = {
    "score": 0.5,
    "summary": "历史K线不足，暂按中性处理",
    "signals": [],
    "evaluable": False,
    "data_gap": "bars",
}


def _build(tech, **overrides):
    kwargs = dict(
        code="510880", name="红利ETF", instrument_type="etf_sector",
        analysis_date="2026-11-03", price=3.215, tech=tech,
        news={"score": 0.12, "summary": "行业政策落地", "headlines": []},
        history=[], calibration="", prompt_rule=PROMPT_RULE,
    )
    kwargs.update(overrides)
    return build_fast_prompt(**kwargs)


def _payload(prompt):
    """从 prompt 尾部取出输入 JSON。"""
    return json.loads(prompt.split("输入JSON：\n", 1)[1])


class DataGapPayloadTests(unittest.TestCase):
    """payload 的「数据缺口」键：唯一事实来源是 evaluate_symbol 的返回值。"""

    def test_unevaluable_bars_is_exposed_and_sections_sum_to_prompt(self):
        prompt = _build(TECH_GAP_BARS)
        payload = _payload(prompt)
        self.assertEqual(payload["数据缺口"], "bars")
        sections = fast_prompt_sections(prompt)
        self.assertEqual(sum(sections.values()), len(prompt))
        self.assertGreater(sections["tech"], 0)

    def test_data_gap_none_gets_explicit_fallback_text(self):
        # K 线不足但上游没给 data_gap 时，不能把 null 写进 prompt：模型会把
        # 「没数据」当成「中性」，这正是这次改动要堵的洞。
        prompt = _build(dict(TECH_GAP_BARS, data_gap=None))
        self.assertEqual(_payload(prompt)["数据缺口"], "数据不足")

    def test_evaluable_true_has_no_gap(self):
        prompt = _build(TECH_OK)
        self.assertIsNone(_payload(prompt)["数据缺口"])

    def test_legacy_result_without_keys_is_treated_as_evaluable(self):
        legacy = {"score": 0.5, "summary": "旧缓存没有 evaluable 字段",
                  "signals": []}
        prompt = _build(legacy)
        self.assertIsNone(_payload(prompt)["数据缺口"])

    def test_gap_key_sits_between_tech_summary_and_votes(self):
        prompt = _build(TECH_GAP_BARS)
        summary_at = prompt.index('"技术摘要": ')
        gap_at = prompt.index('"数据缺口": ')
        votes_at = prompt.index('"因子投票": ')
        self.assertLess(summary_at, gap_at)
        self.assertLess(gap_at, votes_at)


# analyze_stock_fast 的打桩配置：不联网、不碰数据库、不触发第二模型。
CFG = {
    "provider": "opencode", "api_key": "test",
    "base_url": "https://example.invalid",
    "quick_model": "quick-model", "quick_model2": None,
    "timeout_s": 60, "second_timeout_s": 20,
}
DECISION = {
    "action": "持有", "confidence": 0.6, "reasoning": "模型给出的结论",
    "target_price": None, "risk_score": 0.2,
}


class AnalyzeStockFastDataGapTests(unittest.TestCase):
    """最终 reasoning 的「数据不足」前缀：只在最后拼一次。"""

    def _run(self, tech):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch(
            "backend.engine.qbot_strategies.evaluate_symbol", return_value=tech))
        stack.enter_context(patch(
            "backend.engine.news_sentiment.score_news_sentiment",
            return_value={"score": 0.5, "summary": "", "headlines": []}))
        stack.enter_context(patch(
            "backend.feed.get_batch_quotes",
            return_value={"512800": {"price": 1.0, "name": "测试ETF"}}))
        stack.enter_context(patch(
            "backend.engine.signal_history.for_prompt", return_value=[]))
        stack.enter_context(patch(
            "backend.engine.analyst._review_calibration", return_value=""))
        stack.enter_context(patch(
            "backend.engine.analyst.get_llm_config", return_value=dict(CFG)))
        stack.enter_context(patch("backend.engine.analyst._set_env"))
        # 只替换模型调用：返回固定的持有结论，不产生网络请求。
        stack.enter_context(patch(
            "backend.engine.analyst._invoke_quick_llm",
            return_value=(dict(DECISION), "quick-model", None)))
        # 对账 / 降级 / 升级 / 反转提示都会改 reasoning，本测试只验数据缺口前缀，
        # 统一打桩成空，避免它们把前缀夹在中间而断言变成偶然。
        stack.enter_context(patch(
            "backend.engine.signal_history.reversal_note", return_value=""))
        stack.enter_context(patch(
            "backend.engine.signal_history.enforce_floor",
            side_effect=lambda action, *a, **k: (action, "")))
        stack.enter_context(patch(
            "backend.engine.signal_history.enforce_ceiling",
            side_effect=lambda action, *a, **k: (action, "")))
        stack.enter_context(patch(
            "backend.engine.signal_history.ceiling_coverage_note",
            return_value=""))
        stack.enter_context(patch(
            "backend.engine.signal_history.buy_confidence_guard",
            side_effect=lambda action, score, confidence, gate: (confidence, "")))
        stack.enter_context(patch(
            "backend.engine.analyst.get_config", return_value={"risk": {}}))
        return analyst.analyze_stock_fast("512800", instrument_type="etf_sector")

    def test_unevaluable_prefix_added_once_and_warned(self):
        with self.assertLogs("backend.engine.analyst", level="WARNING") as logs:
            signal = self._run(TECH_GAP_BARS)

        self.assertTrue(
            signal.reasoning.startswith("数据不足（K线缺口 data_gap=bars）"),
            signal.reasoning)
        self.assertIn("结论仅供参考：[快速分析] 模型给出的结论",
                      signal.reasoning)
        self.assertEqual(signal.reasoning.count("数据不足（K线缺口"), 1)
        self.assertTrue(any("data_gap=bars" in line for line in logs.output),
                        logs.output)

    def test_unevaluable_without_gap_uses_fallback_in_reasoning(self):
        signal = self._run(dict(TECH_GAP_BARS, data_gap=None))
        self.assertTrue(signal.reasoning.startswith("数据不足（K线缺口"),
                        signal.reasoning)
        self.assertIn("data_gap=数据不足", signal.reasoning)

    def test_evaluable_has_no_prefix(self):
        signal = self._run(TECH_OK)
        self.assertTrue(signal.reasoning.startswith("[快速分析] "),
                        signal.reasoning)
        self.assertNotIn("数据不足", signal.reasoning)

    def test_legacy_result_has_no_prefix(self):
        signal = self._run({"score": 0.5, "summary": "旧缓存", "signals": []})
        self.assertTrue(signal.reasoning.startswith("[快速分析] "),
                        signal.reasoning)
        self.assertNotIn("数据不足", signal.reasoning)


if __name__ == "__main__":
    unittest.main()
