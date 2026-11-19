# -*- coding: utf-8 -*-
"""`signals.analysis_kind`：这次分析是深度还是快速。

背景（2026-11-19）：`signals` 表原来没有任何一列记录分析模式，唯一痕迹是
`reasoning` 的文本前缀 —— 快速分析显式加了 `[快速分析]`，深析**没有**前缀。
于是「深析到底跑成没有」「按分析模式拆命中率」只能靠字符串猜。

覆盖：
1. 老库补列幂等：只有旧列的 signals 表 → `_ensure_signal_columns` 连跑两次；
2. 补列后历史行读回 `None`（临时库里造 546 行，对齐生产老库的行数）；
3. `save_signal` 带 `analysis_kind` 能读回，不传就是 `None`；新库同样有这一列；
4. 深析 / 快速两条路径的 reasoning 前缀（真正跑 `analyze_stock` /
   `analyze_stock_fast`，外部依赖全部打桩），异常路径仍以「分析异常:」开头。

关于 `_analyze_one` 的取舍
--------------------------
`_analyze_one` 是 `_run_pre_market_impl` 里的闭包，直接驱动它要打桩 screener /
风控 / paper 撮合 / 通知 / 深析名额台账等十余个依赖，用例最后只会证明「桩被
调用了」，而且盘前流程一改签名就整片失效。所以这一半改为**混合验证**：
- 断言它使用的纯函数 `scheduler._analysis_kind(want_deep)`（deep/fast 的唯一
  映射点）；
- 用 `inspect.getsource` 做源码顺序守卫：取 kind 的位置必须在**所有降级分支
  之后**（`want_deep = False` 的最后一次出现之后），写入必须在 `save_signal`
  之前。这覆盖了「本来想深析、被降级，却记成 deep」这个真正会错的点，且不依赖
  盘前流程的重脚手架。

另：`backend/storage.py` 里**没有** `get_signal`（全仓只有 `list_signals` 一个
读取口），所以「读回」全部用 `list_signals` 验证 —— 它 `SELECT *` + `dict(row)`，
新列自动带出。
"""

import inspect
import sqlite3
import sys
import tempfile
import types
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

import backend.storage as st
from backend import scheduler
from backend.engine import analyst

# 改动前最老的 signals 表：只有这 10 列（后面 27 列都靠 _ensure_signal_columns
# 逐次 ALTER 补上，所以用它才能复现「老库第一次补列」）。
_LEGACY_SIGNALS_DDL = """
    CREATE TABLE signals (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        stock_code    TEXT NOT NULL,
        action        TEXT NOT NULL,
        target_price  REAL,
        confidence    REAL NOT NULL,
        risk_score    REAL NOT NULL,
        reasoning     TEXT,
        passed_risk   INTEGER DEFAULT 0,
        reject_reason TEXT,
        created_at    TEXT
    )
"""

_SIGNAL = {
    "stock_code": "510880", "action": "买入", "confidence": 0.7,
    "risk_score": 0.2, "reasoning": "AI 分析", "passed_risk": True,
    "mode": "real",
}


class SignalKindStorageTest(unittest.TestCase):
    """台账列本身：补列幂等、老库兼容、写入/读回。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "signals.db"
        # DB_PATH 是 import 时算好的模块常量；把它和「schema 已就绪」一起打桩，
        # 第一次 get_conn 就会在临时库上走真实的建表 + 补列路径（不碰生产库）。
        db = patch.object(st, "DB_PATH", self.path)
        ready = patch.object(st, "_SCHEMA_READY", False)
        db.start()
        ready.start()
        self.addCleanup(db.stop)
        self.addCleanup(ready.stop)

    def _make_legacy_db(self, row_count=0):
        """建一个「改动前」的库，并可预置若干历史行。"""
        conn = sqlite3.connect(str(self.path))
        try:
            conn.executescript(_LEGACY_SIGNALS_DDL)
            for i in range(row_count):
                conn.execute(
                    "INSERT INTO signals(stock_code,action,confidence,risk_score,"
                    "reasoning,passed_risk,created_at) VALUES(?,?,?,?,?,?,?)",
                    (f"{600000 + i:06d}", "持有", 0.5, 0.5, "老库历史结论", 0,
                     "2026-10-01 08:40:00"))
            conn.commit()
        finally:
            conn.close()

    def test_ensure_columns_twice_on_legacy_table_is_idempotent(self):
        self._make_legacy_db(row_count=3)
        conn = sqlite3.connect(str(self.path))
        conn.row_factory = sqlite3.Row
        try:
            st._ensure_signal_columns(conn)   # 第一次：补上所有后加列
            conn.commit()
            st._ensure_signal_columns(conn)   # 第二次：必须静默无操作，不能抛
            conn.commit()
            names = [r["name"] for r in conn.execute("PRAGMA table_info(signals)")]
        finally:
            conn.close()
        self.assertEqual(names.count("analysis_kind"), 1, names)

    def test_legacy_rows_read_back_none_after_backfill(self):
        """老库补列后，历史行必须是 None，不能抛（对齐生产老库 546 行）。"""
        self._make_legacy_db(row_count=546)
        rows = st.list_signals(limit=600)
        self.assertEqual(len(rows), 546)
        self.assertTrue(all("analysis_kind" in r for r in rows))
        self.assertTrue(all(r["analysis_kind"] is None for r in rows),
                        "历史行的 analysis_kind 应全部为 None")

    def test_save_deep_then_list_returns_deep(self):
        self._make_legacy_db(row_count=1)
        sid = st.save_signal(dict(_SIGNAL, analysis_kind="deep"))
        newest = st.list_signals(limit=1)[0]
        self.assertEqual(newest["id"], sid)
        self.assertEqual(newest["analysis_kind"], "deep")
        # 老行不能被这条写入带脏
        self.assertIsNone(st.list_signals(limit=2)[1]["analysis_kind"])

    def test_save_fast_round_trips(self):
        st.save_signal(dict(_SIGNAL, stock_code="512800", analysis_kind="fast"))
        self.assertEqual(st.list_signals(limit=1)[0]["analysis_kind"], "fast")

    def test_missing_kind_is_stored_as_null(self):
        """盘中止损 / 手工下单这类非分析记录没有模式，就是 NULL。"""
        st.save_signal(dict(_SIGNAL))
        self.assertIsNone(st.list_signals(limit=1)[0]["analysis_kind"])

    def test_new_database_gets_column(self):
        """新库走 CREATE TABLE + 补列，也要有这一列（历史行全靠 ALTER）。"""
        with st.get_conn() as conn:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(signals)")}
        self.assertIn("analysis_kind", cols)


class SignalKindAnalyzeOneDispatchTest(unittest.TestCase):
    """`_analyze_one` 写进台账的是「实际模式」，不是「本来想跑的模式」。"""

    def test_deep_selection_is_deep(self):
        self.assertEqual(scheduler._analysis_kind(True), "deep")

    def test_downgraded_selection_is_fast(self):
        # 名额没轮到（_deep_slot_allows 为假）/ 预算不足（_reserve_deep_slot 拒绝）
        # 两个降级分支做的事就是 want_deep = False。
        want_deep = True
        want_deep = False
        self.assertEqual(scheduler._analysis_kind(want_deep), "fast")

    def test_fast_and_skip_flags_degrade_to_fast(self):
        for kwargs in ({"fast": True, "skip_deep_today": False},
                       {"fast": False, "skip_deep_today": True}):
            want_deep = scheduler._want_deep_analysis(
                holdings_fast=False, is_holding=False, **kwargs)
            self.assertIs(want_deep, False)
            self.assertEqual(scheduler._analysis_kind(want_deep), "fast")

    def test_kind_is_computed_after_every_downgrade(self):
        src = inspect.getsource(scheduler._run_pre_market_impl)
        kind_at = src.index("analysis_kind = _analysis_kind(want_deep)")
        analyzer_at = src.index(
            "analyzer = analyze_stock if want_deep else analyze_stock_fast")
        last_downgrade_at = src.rindex("want_deep = False")
        self.assertLess(last_downgrade_at, kind_at,
                        "取 analysis_kind 的位置必须晚于最后一次降级")
        self.assertLess(analyzer_at, kind_at)

    def test_kind_is_written_before_save(self):
        src = inspect.getsource(scheduler._run_pre_market_impl)
        # 只锚成功路径那一行（止损分支在它之前也有 save_signal，不能直接用第一个）
        write_at = src.index('sig_dict["analysis_kind"] = analysis_kind   # deep / fast')
        save_at = src.index("sig_id = storage.save_signal(sig_dict)", write_at)
        self.assertLess(write_at, save_at)

    def test_early_exception_leaves_kind_unset(self):
        """分析器还没选中就抛异常时，不猜模式（写 NULL 而不是 fast）。"""
        src = inspect.getsource(scheduler._run_pre_market_impl)
        init_at = src.index("analysis_kind = None")
        self.assertLess(init_at, src.index("want_deep = _want_deep_analysis("))
        self.assertIn("if analysis_kind:", src)


_FAST_LLM_CFG = {
    "provider": "opencode", "api_key": "test",
    "base_url": "https://example.invalid",
    "quick_model": "quick-model", "quick_model2": None,
    "timeout_s": 60, "second_timeout_s": 20,
}
_FAST_DECISION = {
    "action": "持有", "confidence": 0.6, "reasoning": "模型给出的结论",
    "target_price": None, "risk_score": 0.2,
}
_TECH_OK = {
    "score": 0.607, "summary": "八因子 5 多 3 空", "signals": [],
    "coverage": 0.75, "evaluable": True, "data_gap": None,
}
_TECH_GAP = {
    "score": 0.5, "summary": "历史K线不足", "signals": [],
    "evaluable": False, "data_gap": "bars",
}

_DEEP_LLM_CFG = {
    "provider": "openai", "base_url": "http://127.0.0.1:9/v1",
    "api_key": "sk-test-not-real",
    "deep_model": "deep-test-model", "quick_model": "quick-test-model",
    "max_debate_rounds": 1, "max_risk_discuss_rounds": 1,
    "timeout_s": 5, "extra_headers": None, "ta_memory": False,
}


class SignalKindReasoningPrefixTest(unittest.TestCase):
    """两条路径的 reasoning 前缀（真正跑一次，外部依赖全部打桩）。"""

    # ---- 前缀辅助逻辑 -----------------------------------------------------

    def test_prefix_constants_are_symmetric(self):
        self.assertEqual(analyst.DEEP_REASONING_PREFIX, "[深度分析]")
        self.assertEqual(analyst.FAST_REASONING_PREFIX, "[快速分析]")

    def test_helper_prefixes_both_kinds(self):
        self.assertEqual(
            analyst.with_kind_prefix("维持持有", analyst.DEEP_REASONING_PREFIX),
            "[深度分析] 维持持有")
        self.assertEqual(
            analyst.with_kind_prefix("技术评分 0.6", analyst.FAST_REASONING_PREFIX),
            "[快速分析] 技术评分 0.6")

    def test_helper_empty_reasoning_has_no_trailing_space(self):
        self.assertEqual(analyst.with_kind_prefix("", analyst.DEEP_REASONING_PREFIX),
                         "[深度分析]")
        self.assertEqual(analyst.with_kind_prefix(None, analyst.FAST_REASONING_PREFIX),
                         "[快速分析]")

    def test_helper_does_not_alter_reasoning_text(self):
        # 只加前缀，不改写理由本身（历史 reasoning 是复盘/邮件唯一的文字依据）
        self.assertEqual(analyst.with_kind_prefix("  x  ", "[tag]"), "[tag]   x  ")

    # ---- 深析路径 ---------------------------------------------------------

    def _install_deep_stubs(self, stack, *, propagate_error=None):
        graph = MagicMock(name="TradingAgentsGraphInstance")
        if propagate_error is None:
            graph.propagate.return_value = (
                {"trader_investment_plan": "多头排列，建议持有"}, "final")
        else:
            graph.propagate.side_effect = propagate_error
        processor = MagicMock(name="SignalProcessorInstance")
        processor.process_signal.return_value = {
            "action": "持有", "reasoning": "维持持有", "confidence": 0.6}
        stack.enter_context(patch.dict(sys.modules, {
            "tradingagents": types.SimpleNamespace(),
            "tradingagents.graph": types.SimpleNamespace(),
            "tradingagents.graph.signal_processing": types.SimpleNamespace(
                SignalProcessor=MagicMock(return_value=processor)),
            "tradingagents.graph.trading_graph": types.SimpleNamespace(
                TradingAgentsGraph=MagicMock(return_value=graph)),
            "tradingagents.default_config": types.SimpleNamespace(DEFAULT_CONFIG={}),
            "langchain_openai": types.SimpleNamespace(
                ChatOpenAI=MagicMock(return_value=MagicMock(name="quick_llm"))),
        }))
        stack.enter_context(patch("backend.engine.analyst.get_llm_config",
                                  return_value=dict(_DEEP_LLM_CFG)))
        stack.enter_context(patch("backend.engine.analyst.get_ta_path",
                                  return_value=""))
        stack.enter_context(patch("backend.engine.analyst._set_env"))
        stack.enter_context(patch(
            "backend.engine.analyst._maybe_disable_ta_memory"))
        stack.enter_context(patch("backend.config.get_instrument_meta",
                                  return_value={"has_fundamental": True}))
        stack.enter_context(patch("backend.engine.ta_data_bridge.install"))
        stack.enter_context(patch("backend.engine.analyst._local_evidence",
                                  return_value=""))
        stack.enter_context(patch("backend.engine.analyst._record_llm"))
        # reversal_note 一抛，后面那段重库依赖的硬约束整段短路（既有测试手法）
        stack.enter_context(patch(
            "backend.engine.signal_history.reversal_note",
            side_effect=RuntimeError("db disabled in test")))

    def test_deep_analysis_reasoning_starts_with_deep_prefix(self):
        with ExitStack() as stack:
            self._install_deep_stubs(stack)
            signal = analyst.analyze_stock("600519", "2026-01-05",
                                           instrument_type="stock")
        self.assertEqual(signal.reasoning, "[深度分析] 维持持有")

    def test_deep_failure_keeps_error_prefix(self):
        """异常路径不能加前缀：scheduler 靠 startswith("分析异常:") 分流。"""
        with ExitStack() as stack:
            self._install_deep_stubs(stack, propagate_error=ConnectionError("boom"))
            signal = analyst.analyze_stock("600519", "2026-01-05",
                                           instrument_type="stock")
        self.assertEqual(signal.reasoning, "分析异常: boom")
        self.assertFalse(signal.reasoning.startswith(analyst.DEEP_REASONING_PREFIX))

    # ---- 快速路径 ---------------------------------------------------------

    def _install_fast_stubs(self, stack, tech):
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
        stack.enter_context(patch("backend.engine.analyst.get_llm_config",
                                  return_value=dict(_FAST_LLM_CFG)))
        stack.enter_context(patch("backend.engine.analyst._set_env"))
        stack.enter_context(patch(
            "backend.engine.analyst._invoke_quick_llm",
            return_value=(dict(_FAST_DECISION), "quick-model", None)))
        # 对账 / 降级 / 升级 / 反转提示统一打桩成空，避免前缀被夹在中间。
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
        stack.enter_context(patch("backend.engine.analyst.get_config",
                                  return_value={"risk": {}}))

    def test_fast_analysis_reasoning_starts_with_fast_prefix(self):
        with ExitStack() as stack:
            self._install_fast_stubs(stack, _TECH_OK)
            signal = analyst.analyze_stock_fast("512800",
                                                instrument_type="etf_sector")
        self.assertEqual(signal.reasoning, "[快速分析] 模型给出的结论")

    def test_fast_data_gap_prefix_wraps_kind_prefix(self):
        """「数据不足」在外层、模式前缀在里面：既有口径不能变。"""
        with ExitStack() as stack:
            self._install_fast_stubs(stack, _TECH_GAP)
            signal = analyst.analyze_stock_fast("512800",
                                                instrument_type="etf_sector")
        self.assertTrue(signal.reasoning.startswith("数据不足（K线缺口 data_gap=bars）"),
                        signal.reasoning)
        self.assertIn("结论仅供参考：[快速分析] 模型给出的结论", signal.reasoning)


if __name__ == "__main__":
    unittest.main(verbosity=2)
