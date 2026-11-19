"""模型配置更新与分析失败报告回归；不调用模型、不发送邮件。"""
import os
import unittest
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

from backend.config import get_llm_config
from backend.engine.analyst import _set_env
from backend.engine.email_sender import send_analysis_email, _template_html


class AnalysisFailureTests(unittest.TestCase):
    def test_quick_model_failure_is_not_normal_hold(self):
        from backend.engine.analyst import analyze_stock_fast
        cfg = {"provider": "opencode", "api_key": "test", "base_url": "https://example.invalid",
               "quick_model": "test"}
        with patch("backend.engine.qbot_strategies.evaluate_symbol", return_value={"score": 0.5}), \
                patch("backend.engine.news_sentiment.score_news_sentiment", return_value={}), \
                patch("backend.feed.get_batch_quotes", return_value={}), \
                patch("backend.engine.signal_history.for_prompt", return_value=[]), \
                patch("backend.engine.analyst._review_calibration", return_value=""), \
                patch("backend.engine.analyst.get_llm_config", return_value=cfg), \
                patch("backend.engine.analyst._set_env"), \
                patch("langchain_openai.ChatOpenAI") as client:
            client.return_value.invoke.side_effect = RuntimeError("invalid credentials")
            s = analyze_stock_fast("512800", instrument_type="etf_sector")
            self.assertEqual(s.confidence, 0)
            self.assertTrue(s.reasoning.startswith("分析异常:"))

    def test_deep_analysis_uses_compatible_stream_and_validates_decision(self):
        from backend.engine.analyst import analyze_stock
        import types
        graph = MagicMock()
        def propagate(code, day, progress_callback=None):
            if not progress_callback:
                raise ValueError("dictionary update sequence element #0 has length 7; 2 is required")
            progress_callback("market", "done")
            return {"trader_investment_plan": "test report"}, None
        graph.propagate.side_effect = propagate
        processor = MagicMock()
        modules = {
            "tradingagents.graph.trading_graph": types.SimpleNamespace(TradingAgentsGraph=MagicMock(return_value=graph)),
            "tradingagents.graph.signal_processing": types.SimpleNamespace(SignalProcessor=MagicMock(return_value=processor)),
            "tradingagents.default_config": types.SimpleNamespace(DEFAULT_CONFIG={}),
        }
        cfg = {"provider": "opencode", "api_key": "test", "base_url": "https://example.invalid",
               "quick_model": "test", "deep_model": "test", "max_debate_rounds": 1,
               "max_risk_discuss_rounds": 1}
        with patch.dict("sys.modules", modules), \
                patch("backend.engine.analyst.get_llm_config", return_value=cfg), \
                patch("backend.engine.analyst.get_ta_path"), \
                patch("backend.engine.ta_data_bridge.install"), \
                patch("backend.engine.ta_data_bridge.market_data", return_value="validated ETF data"), \
                patch("backend.engine.analyst._set_env"), \
                patch("backend.engine.analyst._local_evidence", return_value=""), \
                patch("langchain_openai.ChatOpenAI"), \
                patch("backend.engine.signal_history.reversal_note", side_effect=RuntimeError("disabled")):
            processor.process_signal.return_value = {"action": "持有", "confidence": 0.7,
                                                    "risk_score": 0.3, "reasoning": "valid hold"}
            s = analyze_stock("512800", instrument_type="etf_sector")
            self.assertEqual(s.reasoning, "[深度分析] valid hold")
            processor.process_signal.return_value = {}
            s = analyze_stock("512800", instrument_type="etf_sector")
            self.assertTrue(s.reasoning.startswith("分析异常:"))
            self.assertEqual(s.confidence, 0)

    def test_failed_analysis_is_not_risk_approved_or_executed(self):
        from backend.scheduler import _run_pre_market_impl
        from backend.models import Signal, Action
        failure = Signal(stock_code="000001", action=Action.HOLD, confidence=0,
                         risk_score=1, reasoning="分析异常: test failure")
        with ExitStack() as stack:
            def stub(name, **kwargs):
                return stack.enter_context(patch(name, **kwargs))
            stub("backend.scheduler.get_config", return_value={"sim": {}, "screening": {}})
            stub("backend.config.get_watch_codes", return_value=["000001"])
            stub("backend.engine.screener.get_latest_screening", return_value={})
            stub("backend.engine.progress.start_task", return_value="task")
            for name in ("update_step", "update_total", "finish_task"):
                stub("backend.engine.progress." + name)
            fail_task = stub("backend.engine.progress.fail_task")
            stub("backend.engine.analysis_logger.ensure_attached")
            stub("backend.engine.analyst.analyze_stock_fast", return_value=failure)
            risk = stub("backend.engine.risk.RiskEngine").return_value
            risk.generate_stop_signals.return_value = []
            paper = stub("backend.engine.paper.PaperEngine").return_value
            save = stub("backend.storage.save_signal")
            stub("backend.ws.broadcast")
            stub("backend.scheduler.threading.Thread")
            with self.assertRaisesRegex(RuntimeError, "1/1"):
                _run_pre_market_impl("sim", manual=True, fast=True)
            risk.check_signal.assert_not_called()
            paper.place_order.assert_not_called()
            self.assertFalse(save.call_args.args[0]["passed_risk"])
            self.assertEqual(save.call_args.args[0]["decision_status"], "分析失败")
            fail_task.assert_called_once()

    def test_scheduler_reads_updated_persistent_key(self):
        db = MagicMock()
        db.__getitem__.return_value.find_one.return_value = {"opencode": "new-test-key"}
        cfg = {"llm": {"provider": "opencode", "deep_model": "test", "quick_model": "test"}}
        with patch("backend.config.get_config", return_value=cfg), \
                patch("backend.db.get_db", return_value=db), \
                patch.dict(os.environ, {"OPENCODE_API_KEY": "stale-test-key"}):
            self.assertEqual(get_llm_config()["api_key"], "new-test-key")

    def test_all_compatible_providers_use_ta_custom_key(self):
        from backend.engine.analyst import _OPENAI_COMPAT
        with patch.dict(os.environ, {}, clear=True):
            for provider in _OPENAI_COMPAT:
                _set_env({"provider": provider, "api_key": "test-key", "base_url": "https://example.invalid"})
                self.assertEqual(os.environ["CUSTOM_OPENAI_API_KEY"], "test-key")
                self.assertEqual(os.environ["CUSTOM_OPENAI_BASE_URL"], "https://example.invalid")

    def test_failure_email_cannot_claim_normal_observation(self):
        signals = [{"stock_code": "000001", "action": "持有",
                    "reasoning": "分析异常: invalid key", "passed_risk": False}]
        html = _template_html([], signals, "real", "实盘", "today")
        self.assertIn("分析异常：报告不完整", html)
        self.assertNotIn("今日无买卖信号", html)
        self.assertNotIn("invalid key", html)
        with patch("backend.engine.email_sender.is_enabled", return_value=True), \
                patch("backend.engine.email_sender._cfg", return_value={
                    "sender": "test", "password": "test", "receiver": "test"}), \
                patch("backend.engine.email_sender._llm_html") as llm, \
                patch("backend.engine.email_sender._smtp_send") as smtp:
            send_analysis_email(signals, "real")
            llm.assert_not_called()
            self.assertIn("分析异常：报告不完整", smtp.call_args.kwargs["html"])

    def test_mixed_report_preserves_valid_signal(self):
        buy = {"stock_code": "600001", "action": "买入", "passed_risk": False}
        failed = {"stock_code": "000001", "reasoning": "分析异常: error"}
        html = _template_html([buy], [buy, failed], "real", "实盘", "today")
        self.assertIn("600001", html)
        self.assertIn("风控拦截", html)
        self.assertIn("分析异常：报告不完整", html)


if __name__ == "__main__":
    unittest.main()
