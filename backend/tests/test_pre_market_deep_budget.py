# -*- coding: utf-8 -*-
"""盘前深度分析日预算闸门的集成测试（真跑 ``_run_pre_market_impl``）。

为什么需要这组测试
------------------
``backend/engine/deep_budget.py`` 和 ``scheduler._reserve_deep_slot`` 已有单点
单测（``test_deep_budget.py`` / ``test_scheduler_deep_budget.py``），但
「预算判定 → ``_analyze_one`` 选分析器 → 降级 → ``summary["deep_budget_skips"]``」
这条链路从未被真正跑过。这里只把模型、Mongo、邮件、进度条、行情这些外部
依赖换成桩，**不 mock** ``_reserve_deep_slot`` / ``_analyze_one``，让真实的
判定、预扣、锁与降级分支执行。

约定
----
- 限额仍走真实的环境变量路径（``deep_budget.read_limits()``），用
  ``mock.patch.dict(os.environ, ...)`` 控制，测试结束自动恢复；
- ``manual=True`` 只跳过「非交易日 / auto_analyze」两个配置门，预算路径不变；
- ``screening.analyze_parallel=1`` 让 3 只标的串行执行，断言「第 1 只深、
  其余快」时不受线程调度影响；
- 假信号全部是 HOLD，不触发下单、可卖数量、邮件正文等旁路；
- ``_deep_spend_today`` 只替换 IO 边界（Mongo 查询），返回值会像真实路径
  一样被 ``_reserve_deep_slot`` 就地预扣，测试直接断言预扣结果。
"""
import os
import unittest
from contextlib import ExitStack
from unittest import mock

from backend import scheduler
from backend.models import Action, Signal


class PreMarketDeepBudgetIntegrationTest(unittest.TestCase):
    """走真实 ``_run_pre_market_impl("sim", manual=True)`` 的预算链路。"""

    WATCH = ["510300", "512800", "511090"]

    # ── 公共脚手架 ──────────────────────────────────────────────────
    def _run(self, *, fast=False, token_limit="0", call_limit="0", spend=None):
        """跑一轮盘前；返回 ``{"summary", "deep", "fast", "spend", ...}``。

        Args:
            fast: 透传给 ``_run_pre_market_impl`` 的快速巡检开关。
            token_limit / call_limit: 写进 ``QT_DEEP_DAILY_*`` 的字符串。
            spend: ``_deep_spend_today`` 的返回值（缺省全 0、未标 unavailable）。
        """
        spend = dict(spend or {"tokens": 0, "calls": 0, "failed": 0})
        cfg = {
            "sim": {},
            "real": {},
            "screening": {"analyze_parallel": 1, "deep_analyze_limit": 5},
            "analysis": {},
        }

        def fake_signal(code, instrument_type=None):
            """analyze_stock / analyze_stock_fast 的替身：一条 HOLD 信号。"""
            return Signal(
                stock_code=code,
                action=Action.HOLD,
                confidence=0.6,
                risk_score=0.2,
                reasoning="integration-test hold",
            )

        deep = mock.Mock(side_effect=fake_signal, name="analyze_stock")
        fast_analyzer = mock.Mock(side_effect=fake_signal,
                                  name="analyze_stock_fast")
        spend_mock = mock.Mock(return_value=spend, name="_deep_spend_today")

        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(
                os.environ,
                {"QT_DEEP_DAILY_TOKEN_BUDGET": str(token_limit),
                 "QT_DEEP_DAILY_CALL_LIMIT": str(call_limit)},
                clear=False))
            stack.enter_context(mock.patch("backend.scheduler.get_config",
                                           return_value=cfg))
            stack.enter_context(mock.patch(
                "backend.config.get_watch_codes",
                return_value=list(self.WATCH)))
            stack.enter_context(mock.patch(
                "backend.engine.screener.run_screening", return_value=[]))
            stack.enter_context(mock.patch(
                "backend.engine.screener.get_latest_screening",
                return_value={}))
            stack.enter_context(mock.patch(
                "backend.engine.progress.start_task", return_value="task-1"))
            stack.enter_context(mock.patch(
                "backend.engine.progress.update_step"))
            stack.enter_context(mock.patch(
                "backend.engine.progress.update_total"))
            finish_task = stack.enter_context(mock.patch(
                "backend.engine.progress.finish_task"))
            fail_task = stack.enter_context(mock.patch(
                "backend.engine.progress.fail_task"))
            stack.enter_context(mock.patch(
                "backend.engine.analysis_logger.ensure_attached"))
            stack.enter_context(mock.patch(
                "backend.engine.analyst.analyze_stock", deep))
            stack.enter_context(mock.patch(
                "backend.engine.analyst.analyze_stock_fast", fast_analyzer))
            risk_cls = stack.enter_context(
                mock.patch("backend.engine.risk.RiskEngine"))
            paper_cls = stack.enter_context(
                mock.patch("backend.engine.paper.PaperEngine"))
            stack.enter_context(mock.patch(
                "backend.storage.list_positions", return_value=[]))
            stack.enter_context(mock.patch(
                "backend.storage.save_signal", return_value=1))
            stack.enter_context(mock.patch("backend.ws.broadcast"))
            stack.enter_context(mock.patch(
                "backend.scheduler._resolve_stock_name", return_value=""))
            stack.enter_context(mock.patch(
                "backend.scheduler._send_daily_email"))
            stack.enter_context(mock.patch(
                "backend.scheduler._deep_spend_today", spend_mock))
            stack.enter_context(mock.patch(
                "backend.engine.news_sentiment.prewarm", return_value={}))

            risk = risk_cls.return_value
            risk.generate_stop_signals.return_value = []
            risk.check_signal.return_value = (True, "")
            risk.stop_scan = {}
            paper_cls.return_value.t1_unlock.return_value = None

            summary = scheduler._run_pre_market_impl(
                "sim", manual=True, fast=fast)

        return {
            "summary": summary,
            "deep": deep,
            "fast": fast_analyzer,
            "spend": spend_mock,
            "finish": finish_task,
            "fail": fail_task,
        }

    @staticmethod
    def _codes(calls):
        """``mock.call_args_list`` → 被分析的代码列表（按调用顺序）。"""
        return [call.args[0] for call in calls]

    # ── 用例 1：不限额 → 全部深度，闸门完全不介入 ──────────────────
    def test_unlimited_budget_runs_deep_for_every_symbol(self):
        out = self._run(token_limit="0", call_limit="0")
        summary = out["summary"]

        self.assertEqual(summary["deep_budget_skips"], 0)
        self.assertEqual(summary["analyzed"], len(self.WATCH))
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(summary["signals"], len(self.WATCH))
        self.assertEqual(self._codes(out["deep"].call_args_list), self.WATCH)
        out["fast"].assert_not_called()
        # 0=不限：预算闸门连「今天花了多少」都不该读。
        out["spend"].assert_not_called()
        out["finish"].assert_called_once()
        out["fail"].assert_not_called()

    # ── 用例 2：限额只够 1 只 → 第 1 只深度，其余降级并计数 ────────
    def test_one_deep_slot_degrades_remaining_symbols(self):
        with self.assertLogs("backend.scheduler", level="WARNING") as logs:
            out = self._run(
                token_limit="120000",
                call_limit="0",
                spend={"tokens": 0, "calls": 0, "failed": 0},
            )
        summary = out["summary"]

        # 3 只、限额 120000、单只预留 120000：第 1 只正好用满，后两只被拒。
        self.assertEqual(summary["deep_budget_skips"], len(self.WATCH) - 1)
        self.assertEqual(summary["analyzed"], len(self.WATCH))
        self.assertEqual(self._codes(out["deep"].call_args_list), [self.WATCH[0]])
        self.assertEqual(self._codes(out["fast"].call_args_list), self.WATCH[1:])

        # 预扣真的发生了：只放行一次，tokens 恰好顶到限额。
        self.assertEqual(out["spend"].return_value["tokens"], 120000)
        self.assertEqual(out["spend"].return_value["calls"], 1)

        # 降级日志要指名道姓地写出被降级的标的（可观测性）。
        degraded = [line for line in logs.output
                    if "深度分析预算用尽" in line]
        self.assertEqual(len(degraded), len(self.WATCH) - 1, logs.output)
        for code in self.WATCH[1:]:
            self.assertTrue(any(code in line for line in degraded), code)

    # ── 用例 3：fast=True 根本不选深度分析器，不触发闸门 ───────────
    def test_fast_mode_bypasses_gate_when_budget_exhausted(self):
        # deep_budget 里 0 表示「不限」，所以「额度用尽」用 used == limit 建模：
        # 同样的配置若走深度路径，第 1 只就会被拒（见用例 2）。
        with self.assertNoLogs("backend.scheduler", level="WARNING"):
            out = self._run(
                fast=True,
                token_limit="111000",
                call_limit="0",
                spend={"tokens": 111000, "calls": 2, "failed": 0},
            )
        summary = out["summary"]

        self.assertEqual(summary["deep_budget_skips"], 0)
        self.assertEqual(summary["analyzed"], len(self.WATCH))
        out["deep"].assert_not_called()
        self.assertEqual(out["fast"].call_count, len(self.WATCH))
        # 预算初始化仍会读一次账（打日志用），但没有发生任何预扣。
        out["spend"].assert_called_once()
        self.assertEqual(out["spend"].return_value["tokens"], 111000)
        self.assertEqual(out["spend"].return_value["calls"], 2)
        out["fail"].assert_not_called()

    # ── 用例 4：Mongo 读不到 → 按 0 已用放行（fail-open） ──────────
    def test_unreadable_ledger_fails_open(self):
        # 360000 = 3 × 单只保守预留 120000，仍低于生产默认 600000；账本读不到
        # 时按「今天还没花钱」处理，三只都能跑深度。若账本能读到「今天已花
        # 20 万」，同样的限额下第 2 只就会被 headroom 拦掉 —— 这正是
        # unavailable 与「真的花完了」的区别。
        with self.assertLogs("backend.scheduler", level="WARNING") as logs:
            out = self._run(
                token_limit="360000",
                call_limit="0",
                spend={"tokens": 0, "calls": 0, "failed": 0,
                       "unavailable": True},
            )
        summary = out["summary"]

        self.assertEqual(summary["deep_budget_skips"], 0)
        self.assertEqual(summary["analyzed"], len(self.WATCH))
        self.assertEqual(self._codes(out["deep"].call_args_list), self.WATCH)
        out["fast"].assert_not_called()
        # 读不到账也必须把「本轮不做预算拦截」说清楚，不能静默。
        self.assertTrue(any("读不到" in line for line in logs.output),
                        logs.output)
        # 三只都预扣了：tokens=360000、calls=3。
        self.assertEqual(out["spend"].return_value["tokens"], 360000)
        self.assertEqual(out["spend"].return_value["calls"], 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
