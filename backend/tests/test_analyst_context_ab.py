# -*- coding: utf-8 -*-
"""快速路径大盘档位开关的 A/B 分臂，以及 ``Signal.market_context`` 三态标签。

背景：``_market_context()`` 产出的「当前大盘档位」原本只经 ``_local_evidence``
注入深度分析；快速路径完全没有这一层。``analysis.fast_market_context`` 从一个
布尔开关升级成三态：

- ``off``   —— 默认，连 ``_market_context()`` 都不调用，prompt 逐字节不变；
- ``on``    —— 每只标的都带档位；
- ``split`` —— 按代码稳定分臂（``_context_arm``），一半带、一半不带。

新增的 ``Signal.market_context`` 记录「这次到底有没有把档位给模型」：
True / False / None（分析失败或历史行）。没有它就无法把「模型知道了才谨慎」
与「行情本来就变了」分开 —— 这正是 split 模式要回答的问题。

覆盖：
1. ``_context_mode`` 的 off / on / split 三组取值 + 未知值回落 off；
2. 未知值只 warning 一次（模块级标志位）；
3. ``_context_arm`` 对同一代码恒定，且真实代码集合里两臂都非空；
4. off 模式：``_market_context`` 一次都不调用、``market_line`` 为空；
5. on 模式：档位进了 prompt；
6. split 模式：带档位那臂有、另一臂没有；
7. ``analyze_stock_fast`` 返回值的三态：命中 True / 未命中 False / LLM 失败 None。
"""
import unittest
import zlib
from contextlib import ExitStack
from unittest.mock import patch

from backend.engine import analyst
from backend.engine.analyst import (
    CONTEXT_MODE_OFF,
    CONTEXT_MODE_ON,
    CONTEXT_MODE_SPLIT,
    _context_arm,
    _context_mode,
)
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

# 任务给定的真实代码集合：用来验证两臂都有人，而不是哈希恰好全落一边。
REAL_CODES = (
    "688772", "688518", "688411", "600519", "000858", "601398", "510880",
    "159915", "512040", "515300", "563020", "561580", "511090", "000921",
    "601012",
)


class MarketContextModeTests(unittest.TestCase):
    """``_context_mode``：把 YAML 里各种写法归一成 off / on / split。"""

    def test_off_variants(self):
        for value in (None, False, 0, "", "off", "false", "no", "0",
                      "  OFF  ", "\tFalse\n", "No", " 0 "):
            with self.subTest(value=value):
                self.assertEqual(_context_mode(value), CONTEXT_MODE_OFF)

    def test_on_variants(self):
        for value in (True, 1, "on", "true", "yes", "1",
                      "  ON  ", "\tTrue\n", "Yes", " 1 "):
            with self.subTest(value=value):
                self.assertEqual(_context_mode(value), CONTEXT_MODE_ON)

    def test_split_variants(self):
        for value in ("split", "SPLIT", " Split ", "\tsplit\n"):
            with self.subTest(value=value):
                self.assertEqual(_context_mode(value), CONTEXT_MODE_SPLIT)

    def test_bool_is_checked_before_int(self):
        # bool 是 int 的子类：显式分开判，True/False 不会掉进数字分支。
        self.assertEqual(_context_mode(True), CONTEXT_MODE_ON)
        self.assertEqual(_context_mode(False), CONTEXT_MODE_OFF)
        self.assertIsInstance(True, int)   # 这条语言事实正是本用例存在的理由

    def test_unknown_values_fall_back_to_off(self):
        # 字符串 "2" / 数字 2 / 列表 / dict / "maybe" 都不是合法取值。
        for value in ("maybe", "2", 2, -1, 0.5, [], {}, ("on",), object()):
            with self.subTest(value=value):
                self.assertEqual(_context_mode(value), CONTEXT_MODE_OFF)


class MarketContextModeWarnTests(unittest.TestCase):
    """未知取值只警告一次：每次分析都调，逐次 warning 会刷满日志。"""

    def test_unknown_value_warns_only_once(self):
        # 复位模块级标志位，让本用例不依赖别的用例有没有先触发过警告。
        with patch.object(analyst, "_CONTEXT_MODE_WARNED", False):
            with self.assertLogs("backend.engine.analyst", level="WARNING") as cm:
                first = _context_mode("maybe")
                second = _context_mode("nonsense")
        self.assertEqual(first, CONTEXT_MODE_OFF)
        self.assertEqual(second, CONTEXT_MODE_OFF)
        self.assertEqual(len(cm.records), 1, [r.getMessage() for r in cm.records])
        self.assertIn("fast_market_context", cm.records[0].getMessage())

    def test_valid_values_never_warn(self):
        with patch.object(analyst, "_CONTEXT_MODE_WARNED", False):
            with self.assertNoLogs("backend.engine.analyst", level="WARNING"):
                for value in (None, True, False, 1, 0, "on", "off", "split", ""):
                    _context_mode(value)


class MarketContextArmTests(unittest.TestCase):
    """``_context_arm``：同一代码恒定落同一臂，真实代码集合两臂都非空。"""

    def test_same_code_always_same_arm(self):
        for code in REAL_CODES:
            with self.subTest(code=code):
                arms = {_context_arm(code) for _ in range(20)}
                self.assertEqual(len(arms), 1, f"{code} 在 20 次里换了臂：{arms}")

    def test_arm_matches_crc32_definition(self):
        # 分臂规则必须与设计一致：crc32(code) % 2 == 0 为 A 臂。
        # 不能用 hash()：它受 PYTHONHASHSEED 影响，跨进程会换臂。
        for code in REAL_CODES:
            with self.subTest(code=code):
                expected = zlib.crc32(code.encode("utf-8")) % 2 == 0
                self.assertEqual(_context_arm(code), expected)

    def test_real_codes_cover_both_arms(self):
        arms = [_context_arm(c) for c in REAL_CODES]
        self.assertIn(True, arms, "给定的真实代码里没有一只落 A 臂")
        self.assertIn(False, arms, "给定的真实代码里没有一只落 B 臂")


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


class MarketContextFastPathTests(unittest.TestCase):
    """``analyze_stock_fast``：开关接线 + ``market_context`` 三态标签。"""

    def _run(self, config, *, code="512800", market_return=MARKET,
             market_side_effect=None, llm_result=None):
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
            return_value={code: {"price": 1.0, "name": "测试标的"}}))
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
        # 规则改写与对账统一打桩成空，本文件只关心 prompt 与落库标签。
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
        # 计数桩：关闭模式下 call_count 必须是 0。
        market_mock = stack.enter_context(patch.object(
            analyst, "_market_context", return_value=market_return,
            side_effect=market_side_effect))
        # wraps 保留真实拼接结果，同时记下每次调用的 kwargs。
        build_mock = stack.enter_context(patch.object(
            analyst, "build_fast_prompt", wraps=analyst.build_fast_prompt))
        llm_mock = stack.enter_context(patch.object(
            analyst, "_invoke_quick_llm",
            return_value=llm_result or (dict(DECISION), "quick-model", None)))
        signal = analyst.analyze_stock_fast(code, instrument_type="stock")
        return signal, market_mock, build_mock, llm_mock

    # ── off：连 _market_context 都不碰 ────────────────────────────────
    def test_off_mode_never_reads_market_context(self):
        signal, market_mock, build_mock, llm_mock = self._run(
            {"analysis": {"fast_market_context": False}, "risk": {}})

        self.assertEqual(market_mock.call_count, 0)
        self.assertEqual(build_mock.call_args.kwargs["market_line"], "")
        prompt = llm_mock.call_args.args[0]
        self.assertNotIn(MARKET_TITLE, prompt)
        self.assertIn("输入JSON：", prompt)
        self.assertEqual(signal.action, Action.HOLD)
        # 明确没给：False，不是 None。
        self.assertIs(signal.market_context, False)

    def test_missing_switch_key_defaults_to_off(self):
        signal, market_mock, build_mock, _llm = self._run({"risk": {}})
        self.assertEqual(market_mock.call_count, 0)
        self.assertEqual(build_mock.call_args.kwargs["market_line"], "")
        self.assertIs(signal.market_context, False)

    def test_unknown_switch_value_behaves_like_off(self):
        signal, market_mock, build_mock, llm_mock = self._run(
            {"analysis": {"fast_market_context": "maybe"}, "risk": {}})
        self.assertEqual(market_mock.call_count, 0)
        self.assertEqual(build_mock.call_args.kwargs["market_line"], "")
        self.assertNotIn(MARKET_TITLE, llm_mock.call_args.args[0])
        self.assertIs(signal.market_context, False)

    # ── on：每只都带 ──────────────────────────────────────────────────
    def test_on_mode_injects_context_and_labels_true(self):
        signal, market_mock, build_mock, llm_mock = self._run(
            {"analysis": {"fast_market_context": "on"}, "risk": {}})

        self.assertEqual(market_mock.call_count, 1)
        self.assertEqual(build_mock.call_args.kwargs["market_line"], MARKET)
        prompt = llm_mock.call_args.args[0]
        self.assertEqual(prompt.count(MARKET), 1)
        self.assertEqual(prompt.count(MARKET_TITLE), 1)
        self.assertLess(prompt.index(CALIBRATION), prompt.index(MARKET))
        self.assertLess(prompt.index(MARKET), prompt.index("输入JSON："))
        self.assertIs(signal.market_context, True)

    def test_on_mode_but_empty_context_labels_false(self):
        # 开了开关、也真去取了，但库里有没档位（返回 ""）：等于没给模型。
        signal, market_mock, build_mock, llm_mock = self._run(
            {"analysis": {"fast_market_context": True}, "risk": {}},
            market_return="")

        self.assertEqual(market_mock.call_count, 1)
        self.assertEqual(build_mock.call_args.kwargs["market_line"], "")
        self.assertNotIn(MARKET_TITLE, llm_mock.call_args.args[0])
        self.assertIs(signal.market_context, False)

    def test_on_mode_context_exception_labels_false(self):
        signal, market_mock, build_mock, llm_mock = self._run(
            {"analysis": {"fast_market_context": True}, "risk": {}},
            market_side_effect=RuntimeError("regime store unavailable"))

        self.assertEqual(market_mock.call_count, 1)
        self.assertEqual(build_mock.call_args.kwargs["market_line"], "")
        self.assertNotIn(MARKET_TITLE, llm_mock.call_args.args[0])
        self.assertIs(signal.market_context, False)
        self.assertEqual(signal.action, Action.HOLD)

    # ── split：按代码稳定分臂 ─────────────────────────────────────────
    def test_split_mode_both_arms(self):
        arm_a = next(c for c in REAL_CODES if _context_arm(c))
        arm_b = next(c for c in REAL_CODES if not _context_arm(c))

        with self.subTest(arm="A", code=arm_a):
            signal, market_mock, build_mock, llm_mock = self._run(
                {"analysis": {"fast_market_context": "split"}, "risk": {}},
                code=arm_a)
            self.assertEqual(market_mock.call_count, 1)
            self.assertEqual(build_mock.call_args.kwargs["market_line"], MARKET)
            self.assertEqual(llm_mock.call_args.args[0].count(MARKET_TITLE), 1)
            self.assertIs(signal.market_context, True)

        with self.subTest(arm="B", code=arm_b):
            signal, market_mock, build_mock, llm_mock = self._run(
                {"analysis": {"fast_market_context": "split"}, "risk": {}},
                code=arm_b)
            # 不取档位、不进 prompt，但仍是「明确没给」而不是未知。
            self.assertEqual(market_mock.call_count, 0)
            self.assertEqual(build_mock.call_args.kwargs["market_line"], "")
            self.assertNotIn(MARKET_TITLE, llm_mock.call_args.args[0])
            self.assertIs(signal.market_context, False)

    def test_split_arm_is_stable_across_runs(self):
        # 同一代码跑两次必须落同一臂：否则实验组/对照组会串。
        arm_a = next(c for c in REAL_CODES if _context_arm(c))
        labels = []
        for _ in range(2):
            signal, _market, _build, _llm = self._run(
                {"analysis": {"fast_market_context": "split"}, "risk": {}},
                code=arm_a)
            labels.append(signal.market_context)
        self.assertEqual(labels, [True, True])

    # ── 三态：LLM 失败 → None ────────────────────────────────────────
    def test_llm_failure_labels_none(self):
        # on 模式下取档位成功，但模型没给出结论 —— 分析失败，未知。
        signal, market_mock, _build, _llm = self._run(
            {"analysis": {"fast_market_context": "on"}, "risk": {}},
            llm_result=(None, "quick-model", "网关超时"))

        self.assertEqual(market_mock.call_count, 1)
        self.assertIsNone(signal.market_context)
        self.assertEqual(signal.action, Action.HOLD)
        self.assertEqual(signal.confidence, 0.0)
        self.assertIn("分析异常", signal.reasoning)

    def test_llm_failure_in_off_mode_labels_none(self):
        # 关闭模式下失败同样是 None（不是 False）：失败行不该被算进「对照组」。
        signal, market_mock, _build, _llm = self._run(
            {"analysis": {"fast_market_context": False}, "risk": {}},
            llm_result=(None, "quick-model", "boom"))

        self.assertEqual(market_mock.call_count, 0)
        self.assertIsNone(signal.market_context)


if __name__ == "__main__":
    unittest.main(verbosity=2)
