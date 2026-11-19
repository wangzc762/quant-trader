# -*- coding: utf-8 -*-
"""快速分析也能看到大盘择时档位：``analysis.fast_market_context`` 开关。

背景：深度分析经 ``_local_evidence`` → ``_market_context()`` 拿到「当前防御档 /
本档暂停新开仓 / 仓位系数 0.5」，而 ``analyze_stock_fast`` 完全没有这一层。
每天 15 只候选里只有 1 只走深度，其余 14 只走快速 —— 93% 的信号在不知道
「今天能不能买」的情况下生成，然后被风控事后拦掉。

改动是**默认关闭**的开关：关着时 ``_market_context()`` 一次都不调用，
``build_fast_prompt`` 的输出与改动前逐字节相同（另见
``test_prompt_budget.FastPromptGoldenTests`` 的金标 sha256）。

覆盖：
1. ``market_line=""`` 与「不传该参数」输出完全一致（且不含档位文案）；
2. 非空时该文本只出现一次，位于 ``calibration`` 之后、``输入JSON：`` 之前，
   两侧各一个换行，payload 与分段记账不受影响；
3. 开关为假时 ``analyze_stock_fast`` 不调用 ``_market_context``（计数 0），
   传给 ``build_fast_prompt`` 的 ``market_line`` 为空；配置里缺键也算关；
4. 开关为真时 ``_market_context`` 的返回值被原样传入 prompt；
5. ``_market_context`` 抛异常时降级为空串，快速分析照常出结论。
"""
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from backend.engine import analyst
from backend.engine.analyst import build_fast_prompt, fast_prompt_sections
from backend.engine.signal_history import PROMPT_RULE
from backend.models import Action

TECH = {
    "score": 0.607,
    "summary": "八因子 5 多 3 空，EMA 多头、RSRS 偏弱",
    "signals": [
        {"name": "EMA", "vote": "多", "reason": "价格在 20 日线上方"},
        {"name": "RSRS", "vote": "空", "reason": "阻力支撑相对强度偏弱"},
    ],
    "coverage": 0.75,
    "evaluable": True,
    "data_gap": None,
}
NEWS = {"score": 0.12, "summary": "行业政策落地", "headlines": []}
HISTORY = [{"时间": "2026-11-14 14:30", "结论": "持有", "置信": 0.6}]
CALIBRATION = "\n【历史战绩样例】\n- 买入 12 条，命中率 42%\n"
# 与 ``_market_context()`` 的真实返回同形：前导 "\n\n---\n" + 标题 + 档位行。
MARKET = ("\n\n---\n【当前大盘状态（本系统择时口径）】\n"
          "- 当前 防御档（截至 2026-11-14 收盘）：沪指跌破 60 日线，量能萎缩\n"
          "- 本档暂停新开仓（只有宽基/策略型 ETF 例外，且半仓）；仓位系数 0.5")
MARKET_TITLE = "【当前大盘状态（本系统择时口径）】"


def _build(**overrides):
    kwargs = dict(
        code="510880", name="红利ETF", instrument_type="etf_sector",
        analysis_date="2026-11-14", price=3.215, tech=TECH, news=NEWS,
        history=HISTORY, calibration=CALIBRATION, prompt_rule=PROMPT_RULE,
    )
    kwargs.update(overrides)
    return build_fast_prompt(**kwargs)


class FastMarketContextPromptTests(unittest.TestCase):
    """``build_fast_prompt`` 的 ``market_line`` 参数：默认不改变任何字节。"""

    def test_empty_market_line_is_identical_to_omitted_argument(self):
        base = _build()
        explicit = _build(market_line="")
        self.assertEqual(len(explicit), len(base))
        self.assertEqual(explicit, base)
        # 空串不能留下任何档位痕迹（连标题都不能有）
        self.assertNotIn(MARKET_TITLE, base)
        self.assertNotIn(MARKET_TITLE, explicit)

    def test_market_line_injected_once_between_calibration_and_input_json(self):
        prompt = _build(market_line=MARKET)
        self.assertEqual(prompt.count(MARKET), 1)
        self.assertEqual(prompt.count(MARKET_TITLE), 1)

        cal_at = prompt.index(CALIBRATION)
        market_at = prompt.index(MARKET)
        spec_at = prompt.index("严格返回一个JSON对象")
        json_at = prompt.index("输入JSON：")
        self.assertLess(cal_at, market_at, "档位必须在 calibration 之后")
        self.assertLess(market_at, spec_at, "档位必须在输出格式要求之前")
        self.assertLess(market_at, json_at)

        # 两侧各一个换行：左邻是 calibration 结尾，右邻是输出格式段的开头
        self.assertEqual(prompt[market_at - 1], "\n")
        self.assertEqual(prompt[market_at + len(MARKET)], "\n")
        self.assertTrue(prompt.startswith(_build()[:cal_at + len(CALIBRATION)]))

    def test_payload_and_section_math_unchanged_by_injection(self):
        plain = _build()
        injected = _build(market_line=MARKET)
        # payload 逐字节相同：注入没有碰键序、也没有改任何值
        self.assertEqual(plain.split("输入JSON：\n", 1)[1],
                         injected.split("输入JSON：\n", 1)[1])
        plain_sections = fast_prompt_sections(plain)
        injected_sections = fast_prompt_sections(injected)
        self.assertEqual(sum(injected_sections.values()), len(injected))
        # 注入落在 system 段（第一个 payload 标记之前），只长档位本身 + 两个换行
        self.assertEqual(injected_sections["system"] - plain_sections["system"],
                         len(MARKET) + 2)
        for key in ("tech", "news", "history"):
            self.assertEqual(injected_sections[key], plain_sections[key], key)

    def test_real_market_context_text_round_trips(self):
        # 用真实 _market_context 的格式拼一段（不调用它本身，避免读库/网络）
        line = ("\n\n---\n" + MARKET_TITLE + "\n- 当前 进攻档（截至 2026-11-14 收盘）："
                "指数站上 20 日线\n- 本档可以新开仓；仓位系数 1.0")
        prompt = _build(market_line=line)
        self.assertEqual(prompt.count(line), 1)


# ── analyze_stock_fast 的打桩配置：不联网、不碰数据库、不触发第二模型 ──────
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


class FastMarketContextWiringTests(unittest.TestCase):
    """``analyze_stock_fast`` 的开关接线：关着时连 ``_market_context`` 都不碰。"""

    def _run(self, config, *, market_return="", market_side_effect=None):
        """跑一次快速分析，返回 (signal, market mock, build mock, llm mock)。"""
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch(
            "backend.engine.qbot_strategies.evaluate_symbol",
            return_value=dict(TECH)))
        stack.enter_context(patch(
            "backend.engine.news_sentiment.score_news_sentiment",
            return_value=dict(NEWS)))
        stack.enter_context(patch(
            "backend.feed.get_batch_quotes",
            return_value={"512800": {"price": 1.0, "name": "测试ETF"}}))
        stack.enter_context(patch(
            "backend.engine.signal_history.for_prompt", return_value=list(HISTORY)))
        stack.enter_context(patch(
            "backend.engine.analyst._review_calibration", return_value=CALIBRATION))
        # 开关与风控配置的唯一来源；不给默认值，杜绝读真实 config.yaml。
        stack.enter_context(patch(
            "backend.engine.analyst.get_config", return_value=dict(config)))
        stack.enter_context(patch(
            "backend.engine.analyst.get_llm_config", return_value=dict(CFG)))
        stack.enter_context(patch("backend.engine.analyst._set_env"))
        # 规则改写与对账统一打桩成空，本文件只关心 prompt 里有没有档位。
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
            "backend.engine.claim_check.check_claims", return_value=[]))
        # 计数桩：开关关着时 call_count 必须是 0。
        market_mock = stack.enter_context(patch.object(
            analyst, "_market_context", return_value=market_return,
            side_effect=market_side_effect))
        # wraps 保留真实拼接结果，同时记下每次调用的 kwargs。
        build_mock = stack.enter_context(patch.object(
            analyst, "build_fast_prompt", wraps=analyst.build_fast_prompt))
        llm_mock = stack.enter_context(patch.object(
            analyst, "_invoke_quick_llm",
            return_value=(dict(DECISION), "quick-model", None)))
        signal = analyst.analyze_stock_fast("512800", instrument_type="etf_sector")
        return signal, market_mock, build_mock, llm_mock

    def test_switch_off_never_reads_market_context(self):
        signal, market_mock, build_mock, llm_mock = self._run(
            {"analysis": {"fast_market_context": False}, "risk": {}})

        self.assertEqual(market_mock.call_count, 0)
        self.assertEqual(build_mock.call_args.kwargs["market_line"], "")
        prompt = llm_mock.call_args.args[0]
        self.assertNotIn(MARKET_TITLE, prompt)
        self.assertIn("输入JSON：", prompt)
        self.assertEqual(signal.action, Action.HOLD)

    def test_missing_switch_key_defaults_to_off(self):
        # 配置里没有 analysis 段（存量 config.yaml）→ 默认关，行为与改动前一致。
        _signal, market_mock, build_mock, _llm = self._run({"risk": {}})
        self.assertEqual(market_mock.call_count, 0)
        self.assertEqual(build_mock.call_args.kwargs["market_line"], "")

    def test_switch_on_passes_market_context_verbatim(self):
        signal, market_mock, build_mock, llm_mock = self._run(
            {"analysis": {"fast_market_context": True}, "risk": {}},
            market_return=MARKET)

        self.assertEqual(market_mock.call_count, 1)
        self.assertEqual(build_mock.call_args.kwargs["market_line"], MARKET)
        prompt = llm_mock.call_args.args[0]
        self.assertEqual(prompt.count(MARKET), 1)
        self.assertEqual(prompt.count(MARKET_TITLE), 1)
        self.assertLess(prompt.index(CALIBRATION), prompt.index(MARKET))
        self.assertLess(prompt.index(MARKET), prompt.index("输入JSON："))
        self.assertEqual(signal.action, Action.HOLD)

    def test_market_context_exception_degrades_to_empty_line(self):
        signal, market_mock, build_mock, llm_mock = self._run(
            {"analysis": {"fast_market_context": True}, "risk": {}},
            market_side_effect=RuntimeError("regime store unavailable"))

        # 仍尝试过取档位，但失败后降级为空串，快速分析照常出结论
        self.assertEqual(market_mock.call_count, 1)
        self.assertEqual(build_mock.call_args.kwargs["market_line"], "")
        prompt = llm_mock.call_args.args[0]
        self.assertNotIn(MARKET_TITLE, prompt)
        self.assertIn("输入JSON：", prompt)
        self.assertIsNotNone(signal)
        self.assertEqual(signal.action, Action.HOLD)

    def test_switch_on_but_empty_context_behaves_like_off(self):
        # _market_context 在「没有档位数据」时返回 ""：等同关闭，不留空段。
        _signal, market_mock, build_mock, llm_mock = self._run(
            {"analysis": {"fast_market_context": True}, "risk": {}},
            market_return="")
        self.assertEqual(market_mock.call_count, 1)
        self.assertEqual(build_mock.call_args.kwargs["market_line"], "")
        self.assertNotIn(MARKET_TITLE, llm_mock.call_args.args[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
