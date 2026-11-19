# -*- coding: utf-8 -*-
"""深析名额排序（``scheduler._deep_slot_*``）的单测 + 接线测试。

背景
----
日额度通常只够 1 次深度分析（600000 token 限额 / 单只预留约 572721），而盘前
是 8 路并发：谁先抢到锁谁拿名额，日志里只剩「预算用尽，X 降级」，事后无法
回答「为什么是它」。``_deep_slot_plan`` 在开跑前把次序定死：

1. 持仓（``position_codes``）按市值降序；
2. 候选按 ``score`` 降序；
3. 其余不在名单里的标的没有 rank，名额不够时只能走快速分析。

名额 ≥ 标的数、名额为 0、名单为空（如 sim 自选股 + 无候选）时计划不启用，
行为与改动前完全一致 —— 这几种情形都在下面钉住。

不连 Mongo、不读真 K 线、不调真实模型：外部依赖全部打桩。
"""
import os
import unittest
from contextlib import ExitStack
from unittest import mock

from backend import scheduler
from backend.models import Action, Signal


def _candidate(code, score, price=10.0):
    return {"code": code, "score": score, "price": price,
            "instrument_type": "stock"}


def _plan(codes, *, position_codes=(), holding_values=None, candidates=(),
          token_limit=600_000, call_limit=0, reserve=572_721, spend=None):
    """按生产参数调 ``_deep_slot_plan``（默认额度只够 1 次）。"""
    return scheduler._deep_slot_plan(
        codes=list(codes),
        position_codes=set(position_codes),
        holding_values=dict(holding_values or {}),
        candidate_map=scheduler._build_candidate_map(list(candidates)),
        limits={"token_limit": token_limit, "call_limit": call_limit},
        spend=dict(spend or {"tokens": 0, "calls": 0, "failed": 0}),
        reserve=reserve)


class DeepSlotPlanOrderTest(unittest.TestCase):
    """次序：持仓市值降序 → 候选评分降序 → 其余无 rank。"""

    def test_no_holdings_orders_candidates_by_score_desc(self):
        plan = _plan(
            ["000001", "600519", "000858"],
            candidates=[_candidate("000001", 0.30),
                        _candidate("600519", 0.90),
                        _candidate("000858", 0.617)])

        self.assertEqual(plan["order"], ["600519", "000858", "000001"])
        self.assertEqual(plan["quota"], 1)
        self.assertEqual(plan["total"], 3)
        self.assertEqual(plan["labels"]["600519"], "候选评分 0.900")
        self.assertEqual(plan["labels"]["000858"], "候选评分 0.617")

    def test_holdings_come_before_candidates(self):
        # 候选评分 0.99 也压不过持仓：持仓库卖出建议的优先级更高。
        plan = _plan(
            ["600519", "000858"],
            position_codes={"600519"},
            holding_values={"600519": 12345.0},
            candidates=[_candidate("600519", 0.10),
                        _candidate("000858", 0.99)])

        self.assertEqual(plan["order"], ["600519", "000858"])
        self.assertEqual(plan["labels"]["600519"], "持仓市值 12345.00 元")
        self.assertTrue(scheduler._deep_slot_allows(plan, "600519"))
        self.assertFalse(scheduler._deep_slot_allows(plan, "000858"))

    def test_multiple_holdings_order_by_market_value_desc(self):
        plan = _plan(
            ["600519", "000001", "600036"],
            position_codes={"600519", "000001"},
            holding_values={"600519": 100.0, "000001": 5000.0},
            candidates=[_candidate("600036", 0.5, price=3.0)],
            token_limit=600_000, reserve=250_000)

        self.assertEqual(plan["quota"], 2)          # 600000 // 250000
        self.assertEqual(plan["order"], ["000001", "600519", "600036"])
        self.assertEqual(plan["labels"]["000001"], "持仓市值 5000.00 元")
        self.assertTrue(scheduler._deep_slot_allows(plan, "000001"))
        self.assertTrue(scheduler._deep_slot_allows(plan, "600519"))
        # 名额只够 2 只：排在第 3 位的候选拿不到。
        self.assertFalse(scheduler._deep_slot_allows(plan, "600036"))

    def test_equal_scores_keep_original_queue_order(self):
        codes = ["600000", "000001", "600519"]
        plan = _plan(codes, candidates=[
            _candidate("600519", 0.5),
            _candidate("600000", 0.5),
            _candidate("000001", 0.5)])

        self.assertEqual(plan["order"], codes)

    def test_equal_market_values_keep_original_queue_order(self):
        codes = ["600519", "000001"]
        plan = _plan(codes, position_codes=set(codes),
                     holding_values={"600519": 1000.0, "000001": 1000.0},
                     token_limit=600_000, reserve=400_000)

        self.assertEqual(plan["order"], codes)

    def test_codes_are_normalised_before_ranking(self):
        plan = _plan(
            ["sh600519", "000858"],
            candidates=[_candidate("600519", 0.9),
                        _candidate("000858", 0.1)])

        self.assertEqual(plan["order"], ["600519", "000858"])
        # 调用方传进来的可能是带前缀的代码，_analyze_one 里查得到同一条。
        self.assertTrue(scheduler._deep_slot_allows(plan, "sh600519"))

    def test_codes_outside_the_list_never_get_a_slot(self):
        # 名单 = 持仓 ∪ 候选；601398/600036 只是被分析的标的，没有 rank。
        plan = _plan(
            ["600519", "000858", "601398", "600036"],
            position_codes={"600519"},
            holding_values={"600519": 2000.0},
            candidates=[_candidate("600519", 0.2),
                        _candidate("000858", 0.6)],
            token_limit=600_000, reserve=200_000)

        self.assertEqual(plan["quota"], 3)
        self.assertEqual(plan["total"], 4)
        self.assertEqual(plan["order"], ["600519", "000858"])
        self.assertIsNone(scheduler._deep_slot_rank(plan, "601398"))
        self.assertFalse(scheduler._deep_slot_allows(plan, "601398"))
        self.assertFalse(scheduler._deep_slot_allows(plan, "600036"))


class DeepSlotPlanQuotaTest(unittest.TestCase):
    """名额口径与 ``_reserve_deep_slot`` 一致，且「够/不够」的边界可解释。"""

    def test_quota_is_none_when_no_limit_is_configured(self):
        self.assertIsNone(scheduler._deep_slot_quota(
            {"token_limit": 0, "call_limit": 0},
            {"tokens": 0, "calls": 0}, 572_721))
        self.assertIsNone(scheduler._deep_slot_quota(
            {}, {"tokens": 0, "calls": 0}, 572_721))

    def test_quota_is_none_when_no_token_is_reserved(self):
        # reserve=0 = 不预扣：token 维度形同不限，此时不构成「名额」。
        self.assertIsNone(scheduler._deep_slot_quota(
            {"token_limit": 600_000, "call_limit": 0},
            {"tokens": 0, "calls": 0}, 0))

    def test_quota_from_token_limit(self):
        limits = {"token_limit": 600_000, "call_limit": 0}
        self.assertEqual(
            scheduler._deep_slot_quota(limits, {"tokens": 0, "calls": 0},
                                       572_721), 1)
        self.assertEqual(
            scheduler._deep_slot_quota(limits, {"tokens": 572_721, "calls": 1},
                                       572_721), 0)
        self.assertEqual(
            scheduler._deep_slot_quota(limits, {"tokens": 600_000, "calls": 1},
                                       572_721), 0)

    def test_quota_takes_the_smaller_of_token_and_call_dimensions(self):
        limits = {"token_limit": 600_000, "call_limit": 2}
        self.assertEqual(
            scheduler._deep_slot_quota(limits, {"tokens": 0, "calls": 0},
                                       572_721), 1)
        limits = {"token_limit": 600_000, "call_limit": 2}
        self.assertEqual(
            scheduler._deep_slot_quota(limits, {"tokens": 0, "calls": 1},
                                       572_721), 1)
        # token 不限但调用次数只管 2 次。
        self.assertEqual(
            scheduler._deep_slot_quota({"token_limit": 0, "call_limit": 2},
                                       {"tokens": 0, "calls": 1}, 572_721), 1)

    def test_quota_survives_dirty_values(self):
        self.assertEqual(
            scheduler._deep_slot_quota({"token_limit": "600000", "call_limit": 0},
                                       {"tokens": "x", "calls": "y"}, 572_721), 1)

    def test_quota_covering_every_symbol_disables_the_plan(self):
        # 3 只 × 200000 = 600000：名额 3 >= 标的数 3 → 不启用计划，全员深析。
        codes = ["600519", "000858", "600036"]
        plan = _plan(codes,
                     candidates=[_candidate(c, 0.5) for c in codes],
                     token_limit=600_000, reserve=200_000)

        self.assertIsNone(plan)
        for code in codes:
            self.assertTrue(scheduler._deep_slot_allows(plan, code))

    def test_one_short_of_the_quota_still_gets_a_slot(self):
        # 名额 3、标的 4：前 3 名放行，第 4 名（rank 3）拿不到。
        codes = ["600519", "000858", "600036", "601398"]
        plan = _plan(codes,
                     candidates=[_candidate(c, 0.5) for c in codes],
                     token_limit=600_000, reserve=200_000)

        self.assertEqual(plan["quota"], 3)
        for code in codes[:3]:
            self.assertTrue(scheduler._deep_slot_allows(plan, code), code)
        self.assertFalse(scheduler._deep_slot_allows(plan, codes[3]))

    def test_zero_quota_disables_the_plan(self):
        # 今天一次都放不了：计划不启用，交给原有预算闸门（它会拒），
        # 同时不许新增日志。
        codes = ["600519", "000858"]
        plan = _plan(codes,
                     candidates=[_candidate(c, 0.5) for c in codes],
                     token_limit=600_000, reserve=572_721,
                     spend={"tokens": 572_721, "calls": 1, "failed": 0})

        self.assertIsNone(plan)
        with self.assertNoLogs("backend.scheduler", level="INFO"):
            self.assertIsNone(scheduler._log_deep_slot_plan(plan, "real"))

    def test_empty_roster_falls_back_to_the_old_gate(self):
        # sim 自选股 + 当日无候选：名单为空。此时不能启用计划 —— 否则
        # 「未排队」会把整批深析都关上（既有 test_pre_market_deep_budget
        # 用例 2 正是这个场景，第 1 只必须照旧能深析）。
        plan = _plan(["510300", "512800", "511090"])
        self.assertIsNone(plan)
        self.assertTrue(scheduler._deep_slot_allows(plan, "510300"))

    def test_position_market_values_uses_current_price_then_cost(self):
        values = scheduler._position_market_values([
            {"stock_code": "600519", "quantity": 100, "current_price": 12.5},
            {"stock_code": "sh000858", "quantity": 200, "avg_cost": 3.0},
            {"stock_code": "600036", "quantity": 10, "current_price": 0,
             "avg_cost": 0},
            "not-a-dict",
        ])

        self.assertEqual(values, {"600519": 1250.0, "000858": 600.0,
                                  "600036": 0.0})


class DeepSlotPlanLogTest(unittest.TestCase):
    """日志格式与「什么时候不打印」。"""

    def test_holding_line_names_market_value(self):
        plan = _plan(["600519", "000858"],
                     position_codes={"600519"},
                     holding_values={"600519": 12345.0},
                     candidates=[_candidate("600519", 0.1),
                                 _candidate("000858", 0.617)])

        with self.assertLogs("backend.scheduler", level="INFO") as logs:
            message = scheduler._log_deep_slot_plan(plan, "real")

        self.assertEqual(message, "深析名额 1/2：给 600519（持仓市值 12345.00 元）")
        self.assertTrue(any(line.endswith(message) for line in logs.output),
                        logs.output)
        self.assertTrue(any("[real]" in line for line in logs.output),
                        logs.output)

    def test_candidate_line_names_score(self):
        plan = _plan(["600519", "000858"],
                     candidates=[_candidate("600519", 0.1),
                                 _candidate("000858", 0.617)])

        with self.assertLogs("backend.scheduler", level="INFO") as logs:
            message = scheduler._log_deep_slot_plan(plan, "sim")

        self.assertEqual(message, "深析名额 1/2：给 000858（候选评分 0.617）")
        self.assertEqual(len([line for line in logs.output
                              if "深析名额" in line]), 1, logs.output)

    def test_plan_covers_everyone_and_prints_nothing(self):
        codes = ["600519", "000858"]
        plan = _plan(codes, candidates=[_candidate(c, 0.5) for c in codes],
                     token_limit=600_000, reserve=300_000)

        with self.assertNoLogs("backend.scheduler", level="INFO"):
            self.assertIsNone(scheduler._log_deep_slot_plan(plan, "real"))


class DeepSlotPlanWiringTest(unittest.TestCase):
    """真跑 ``_run_pre_market_impl``：名额 1 时到底给了谁。

    只替换 IO/模型边界（Mongo、行情、模型、进度条、邮件），不 mock
    ``_deep_slot_plan`` / ``_analyze_one``，让排序、名额判定、分析器选择和
    日志都走真实代码。
    """

    WATCH = ["600519", "000858"]

    def _run(self, *, positions, token_limit="120000", reserve=120_000,
             call_limit="0"):
        cfg = {
            "sim": {},
            "real": {},
            "screening": {"analyze_parallel": 1, "deep_analyze_limit": 5},
            "analysis": {},
        }
        candidates = [_candidate("600519", 0.10, price=100.0),
                      _candidate("000858", 0.617, price=50.0)]
        latest = {"candidates": candidates}
        spend = {"tokens": 0, "calls": 0, "failed": 0}

        def fake_signal(code, instrument_type=None):
            return Signal(stock_code=code, action=Action.HOLD, confidence=0.6,
                          risk_score=0.2, reasoning="slot-plan-test hold")

        deep = mock.Mock(side_effect=fake_signal, name="analyze_stock")
        fast = mock.Mock(side_effect=fake_signal, name="analyze_stock_fast")

        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(
                os.environ,
                {"QT_DEEP_DAILY_TOKEN_BUDGET": str(token_limit),
                 "QT_DEEP_DAILY_CALL_LIMIT": str(call_limit)},
                clear=False))
            stack.enter_context(mock.patch(
                "backend.scheduler.get_config", return_value=cfg))
            stack.enter_context(mock.patch(
                "backend.config.get_watch_codes", return_value=list(self.WATCH)))
            stack.enter_context(mock.patch(
                "backend.engine.screener.run_screening", return_value=[]))
            stack.enter_context(mock.patch(
                "backend.engine.screener.get_latest_screening",
                return_value=latest))
            stack.enter_context(mock.patch(
                "backend.engine.progress.start_task", return_value="task-1"))
            stack.enter_context(mock.patch("backend.engine.progress.update_step"))
            stack.enter_context(mock.patch("backend.engine.progress.update_total"))
            finish_task = stack.enter_context(mock.patch(
                "backend.engine.progress.finish_task"))
            stack.enter_context(mock.patch(
                "backend.engine.analysis_logger.ensure_attached"))
            stack.enter_context(mock.patch(
                "backend.engine.analyst.analyze_stock", deep))
            stack.enter_context(mock.patch(
                "backend.engine.analyst.analyze_stock_fast", fast))
            risk_cls = stack.enter_context(
                mock.patch("backend.engine.risk.RiskEngine"))
            paper_cls = stack.enter_context(
                mock.patch("backend.engine.paper.PaperEngine"))
            stack.enter_context(mock.patch(
                "backend.storage.list_positions", return_value=list(positions)))
            stack.enter_context(mock.patch(
                "backend.storage.save_signal", return_value=1))
            stack.enter_context(mock.patch("backend.ws.broadcast"))
            stack.enter_context(mock.patch(
                "backend.scheduler._resolve_stock_name", return_value=""))
            stack.enter_context(mock.patch(
                "backend.scheduler._send_daily_email"))
            stack.enter_context(mock.patch(
                "backend.scheduler._deep_spend_today", return_value=dict(spend)))
            stack.enter_context(mock.patch(
                "backend.scheduler._resolve_deep_reserve",
                return_value=reserve))
            stack.enter_context(mock.patch(
                "backend.engine.news_sentiment.prewarm", return_value={}))

            risk = risk_cls.return_value
            risk.generate_stop_signals.return_value = []
            risk.check_signal.return_value = (True, "")
            risk.stop_scan = {}
            paper_cls.return_value.t1_unlock.return_value = None

            with self.assertLogs("backend.scheduler", level="INFO") as logs:
                summary = scheduler._run_pre_market_impl("sim", manual=True)

        return {"summary": summary, "deep": deep, "fast": fast,
                "finish": finish_task, "logs": logs.output}

    @staticmethod
    def _codes(calls):
        return [call.args[0] for call in calls]

    def test_one_slot_goes_to_the_best_candidate(self):
        out = self._run(positions=[])

        self.assertEqual(out["summary"]["analyzed"], 2)
        self.assertEqual(self._codes(out["deep"].call_args_list), ["000858"])
        self.assertEqual(self._codes(out["fast"].call_args_list), ["600519"])
        # 名额不够不是「预算用尽」：不记 skip、不出 WARNING。
        self.assertEqual(out["summary"]["deep_budget_skips"], 0)
        self.assertFalse([line for line in out["logs"]
                          if "深度分析预算用尽" in line], out["logs"])

        slot_lines = [line for line in out["logs"] if "深析名额" in line]
        self.assertEqual(len(slot_lines), 1, out["logs"])
        self.assertIn("深析名额 1/2：给 000858（候选评分 0.617）", slot_lines[0])

    def test_one_slot_goes_to_the_holding_first(self):
        out = self._run(positions=[{"stock_code": "600519", "quantity": 100,
                                    "current_price": 123.45}])

        self.assertEqual(self._codes(out["deep"].call_args_list), ["600519"])
        self.assertEqual(self._codes(out["fast"].call_args_list), ["000858"])

        slot_lines = [line for line in out["logs"] if "深析名额" in line]
        self.assertEqual(len(slot_lines), 1, out["logs"])
        self.assertIn("深析名额 1/2：给 600519（持仓市值 12345.00 元）",
                      slot_lines[0])

    def test_unlimited_budget_keeps_todays_behaviour(self):
        out = self._run(positions=[], token_limit="0", reserve=120_000)

        self.assertEqual(self._codes(out["deep"].call_args_list),
                         ["600519", "000858"])
        out["fast"].assert_not_called()
        self.assertEqual(out["summary"]["deep_budget_skips"], 0)
        self.assertFalse([line for line in out["logs"] if "深析名额" in line],
                         out["logs"])
        out["finish"].assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
