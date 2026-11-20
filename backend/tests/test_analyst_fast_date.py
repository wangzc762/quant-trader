# -*- coding: utf-8 -*-
"""``analyze_stock_fast`` 的 ``analysis_date`` 语义：只进 prompt，不参与取数。

背景：两条分析路径对日期的语义是**不对称**的 ——

- ``analyze_stock`` 把 ``analysis_date`` 透传给 TradingAgents 的
  ``propagate`` 与 ``ta_data_bridge.market_data(code, date, date)``，是该日期
  的 point-in-time 取数；
- ``analyze_stock_fast`` 的五处取数（``evaluate_symbol`` 未传 ``as_of_date``、
  ``score_news_sentiment``、``get_batch_quotes``、``signal_history.for_prompt``、
  ``_market_context``）拿到的全是调用时刻的当前值，日期唯一的去处是
  ``build_fast_prompt`` 的「日期」字段。

于是给一个过去的日期调用快速分析，得到的是「今天的数据 + 过去的日期标签」——
看起来像历史重放，实际是错的。本文件钉住四件事：

1. 首次遇到非今日日期 → **恰好一条** WARNING，文案说清「取数是当前值」「不按
   日期截断」「不支持历史重放」，且返回值不受影响；
2. 每进程只报一次（第二次调用不再新增 WARNING）；
3. 传今日 / 不传日期 → 一条日志都不多（日常巡检默认路径零变化，prompt 逐字节
   相同）；
4. ``evaluate_symbol`` 收到的 kwargs 里**没有** ``as_of_date`` —— 把「取数不按
   日期」这个事实钉死，防止以后有人误以为快速路径已经支持历史重放。

外部依赖全部打桩（含真正发请求的 ``_invoke_quick_llm``），不连 Mongo/MySQL/
网络，本文件不会产生任何真实 LLM 调用。
"""
import logging
import unittest
from contextlib import ExitStack
from datetime import date
from unittest.mock import patch

from backend.engine import analyst
from backend.models import Action, Signal

LOGGER_NAME = "backend.engine.analyst"
CODE = "600000"
# 固定在一个很久以前的日期：任何一次运行都不可能等于「今天」。
PAST_DATE = "2001-02-03"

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
# 日常巡检的默认配置：档位开关关着（连 _market_context 都不调用）。
CONFIG = {"analysis": {"fast_market_context": False}, "risk": {}}

_OMIT = object()      # 「调用时不传 analysis_date」的哨兵，与传 None 区分


class FastDateWarningTests(unittest.TestCase):
    """非今日日期的 WARNING 语义，以及「取数不按日期」的接线。"""

    def setUp(self):
        # 模块级「只警告一次」标志位：每个用例都从干净状态开始，结束后还原，
        # 避免影响同进程里的其它套件（这是唯一的跨用例状态）。
        self._flag_before = analyst._FAST_DATE_WARNED
        analyst._FAST_DATE_WARNED = False
        self.addCleanup(self._restore_flag)

    def _restore_flag(self):
        analyst._FAST_DATE_WARNED = self._flag_before

    def _run(self, analysis_date=_OMIT):
        """跑一次快速分析，返回 (signal, mocks)；外部依赖全部打桩。"""
        stack = ExitStack()
        self.addCleanup(stack.close)
        # ── 五处取数：全部是「当前值」，都不接受日期 ──────────────────
        evaluate = stack.enter_context(patch(
            "backend.engine.qbot_strategies.evaluate_symbol",
            return_value=dict(TECH)))
        news = stack.enter_context(patch(
            "backend.engine.news_sentiment.score_news_sentiment",
            return_value=dict(NEWS)))
        quotes = stack.enter_context(patch(
            "backend.feed.get_batch_quotes",
            return_value={CODE: {"price": 12.3, "name": "测试股"}}))
        history = stack.enter_context(patch(
            "backend.engine.signal_history.for_prompt", return_value=list(HISTORY)))
        market = stack.enter_context(patch.object(
            analyst, "_market_context", return_value=""))
        # ── 其它副作用：配置 / 校准 / 规则改写 / 对账，一律不碰库和网络 ──
        stack.enter_context(patch.object(
            analyst, "_review_calibration", return_value=CALIBRATION))
        stack.enter_context(patch.object(
            analyst, "get_config", return_value=dict(CONFIG)))
        stack.enter_context(patch.object(
            analyst, "get_llm_config", return_value=dict(CFG)))
        stack.enter_context(patch.object(analyst, "_set_env"))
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
        # ── 真正会发 HTTP 的那一层：mock 掉，绝不打到 LLM 网关 ────────
        llm = stack.enter_context(patch.object(
            analyst, "_invoke_quick_llm",
            return_value=(dict(DECISION), "quick-model", "")))

        kwargs = {"instrument_type": "stock"}
        if analysis_date is not _OMIT:
            kwargs["analysis_date"] = analysis_date
        signal = analyst.analyze_stock_fast(CODE, **kwargs)
        return signal, {
            "evaluate_symbol": evaluate, "news": news, "quotes": quotes,
            "history": history, "market_context": market, "llm": llm,
        }

    # ── 1. 过去日期：恰好一条 WARNING，返回值正常 ──────────────────────
    def test_past_date_warns_exactly_once_and_returns_normal_signal(self):
        with self.assertLogs(LOGGER_NAME, level="WARNING") as cm:
            signal, _mocks = self._run(PAST_DATE)

        self.assertEqual(len(cm.records), 1,
                         [r.getMessage() for r in cm.records])
        msg = cm.records[0].getMessage()
        self.assertEqual(cm.records[0].levelno, logging.WARNING)
        # 文案必须说清两件事：取数仍是当前值；因此不支持历史重放。
        self.assertIn(PAST_DATE, msg)
        self.assertIn("不按日期截断", msg)
        self.assertIn("当前值", msg)
        self.assertIn("不支持历史重放", msg)
        self.assertIn("analyze_stock", msg)       # 指向真正的 point-in-time 路径
        # 只警告不改行为：照常出结论。
        self.assertIsInstance(signal, Signal)
        self.assertEqual(signal.stock_code, CODE)
        self.assertEqual(signal.action, Action.HOLD)
        self.assertAlmostEqual(signal.confidence, 0.6, places=6)
        self.assertTrue(signal.reasoning.startswith("[快速分析]"))
        self.assertTrue(analyst._FAST_DATE_WARNED)

    # ── 2. 每进程一次：第二次调用不再新增 WARNING ─────────────────────
    def test_second_call_does_not_warn_again(self):
        with self.assertLogs(LOGGER_NAME, level="WARNING") as cm:
            first, _ = self._run(PAST_DATE)
        self.assertEqual(len(cm.records), 1)

        with self.assertNoLogs(LOGGER_NAME, level="WARNING"):
            second, _ = self._run(PAST_DATE)
        # 不新增日志，但结论照旧产出（标志位只挡日志，不挡分析）。
        self.assertEqual(first.action, second.action)
        self.assertEqual(second.stock_code, CODE)

    # ── 3. 传今日：一条日志都不多 ─────────────────────────────────────
    def test_today_date_does_not_warn(self):
        with self.assertNoLogs(LOGGER_NAME, level="WARNING"):
            signal, _ = self._run(date.today().isoformat())
        self.assertEqual(signal.action, Action.HOLD)
        # 今日日期不该把「已警告」标志位点着 —— 之后的过去日期仍然要能报出来。
        self.assertFalse(analyst._FAST_DATE_WARNED)

    # ── 4. 不传日期（默认=今日）：一条日志都不多 ──────────────────────
    def test_omitted_date_does_not_warn(self):
        with self.assertNoLogs(LOGGER_NAME, level="WARNING"):
            signal, _mocks = self._run()
        self.assertEqual(signal.action, Action.HOLD)
        self.assertFalse(analyst._FAST_DATE_WARNED)

    def test_default_path_prompt_is_byte_identical_to_todays_date(self):
        """不传日期 ≡ 传今日：默认行为逐字节不变（日期标签也只差毫厘）。"""
        today = date.today().isoformat()
        _abs, mocks_omitted = self._run()
        _rel, mocks_today = self._run(today)
        prompt_omitted = mocks_omitted["llm"].call_args.args[0]
        prompt_today = mocks_today["llm"].call_args.args[0]
        self.assertEqual(prompt_omitted, prompt_today)
        self.assertIn(f'"日期": "{today}"', prompt_omitted)

    # ── 5. 关键：取数不按日期 —— evaluate_symbol 没有 as_of_date ───────
    def test_evaluate_symbol_never_receives_as_of_date(self):
        # 过去日期与默认日期都验证一遍：两条路径的取数口径相同。
        # 捕获日志只是为了让用例输出干净（过去日期那一次确实有 1 条 WARNING）。
        with self.assertLogs(LOGGER_NAME, level="WARNING") as cm:
            runs = [self._run(call_date) for call_date in (PAST_DATE, _OMIT)]
        self.assertEqual(len(cm.records), 1)

        for signal, mocks in runs:
            evaluate = mocks["evaluate_symbol"]
            self.assertEqual(evaluate.call_count, 1)
            self.assertEqual(evaluate.call_args.args, (CODE, "stock"))
            self.assertNotIn(
                "as_of_date", evaluate.call_args.kwargs,
                "快速分析不应传 as_of_date：它的取数仍是当前值，"
                "传了就会让人误以为支持历史重放")
            # 其余四处取数同样不带任何日期参数。
            self.assertEqual(mocks["news"].call_args.args, (CODE, "stock"))
            self.assertEqual(mocks["quotes"].call_args.args, ([CODE],))
            self.assertEqual(mocks["history"].call_args.args, (CODE,))
            self.assertEqual(mocks["news"].call_args.kwargs, {})
            self.assertEqual(mocks["history"].call_args.kwargs, {})
            self.assertEqual(signal.stock_code, CODE)


class FastDateDocstringTests(unittest.TestCase):
    """两条路径的日期语义差异必须写在 docstring 里（不靠口口相传）。"""

    def test_fast_docstring_documents_asymmetry_and_no_replay(self):
        doc = analyst.analyze_stock_fast.__doc__ or ""
        self.assertIn("分析", doc)
        self.assertIn("analysis_date", doc)
        self.assertIn("不参与取数", doc)
        # 五处取数与「只进 prompt」都要点名，才能解释「为什么日期是假标签」。
        for name in ("evaluate_symbol", "score_news_sentiment",
                     "get_batch_quotes", "for_prompt", "_market_context"):
            self.assertIn(name, doc)
        self.assertIn("不支持历史重放", doc)
        self.assertIn("analyze_stock", doc)
        # 「为什么不改」也要写下来，否则下一个人只会看到不对称。
        self.assertIn("为什么不改", doc)

    def test_deep_docstring_states_point_in_time(self):
        doc = analyst.analyze_stock.__doc__ or ""
        self.assertIn("按日期取数", doc)
        self.assertIn("analyze_stock_fast", doc)
        self.assertIn("不同", doc)


if __name__ == "__main__":
    unittest.main(verbosity=2)
