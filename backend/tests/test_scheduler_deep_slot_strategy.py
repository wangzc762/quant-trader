# -*- coding: utf-8 -*-
"""深析名额策略（``scheduler._deep_slot_strategy``）与随机抽取的单测。

背景
----
日额度通常只够 1 次深度分析。改造前 ``_deep_slot_plan`` 的次序是
「持仓市值降序 → 候选评分降序」，于是**每天那唯一的名额永远是当天评分最高
的候选**：「深析 vs 快速」的对照被分数排名污染，样本全落在 rank 0。

``strategy="random"`` 在既有次序上做**确定性无放回抽样**（种子只取日期），
把名额摊到各个分数排名上；默认 ``top`` 必须与改造前**逐位相同**。

这里只构造内存 dict，不连 Mongo/MySQL、不读真 K 线、不调模型。
"""
import os
import unittest
from contextlib import ExitStack
from datetime import date, timedelta
from unittest import mock

from backend import scheduler


def _candidate(code, score, price=10.0):
    return {"code": code, "score": score, "price": price,
            "instrument_type": "stock"}


def _plan(codes, *, position_codes=(), holding_values=None, candidates=(),
          token_limit=600_000, call_limit=0, reserve=572_721, spend=None,
          strategy=scheduler.DEEP_SLOT_STRATEGY_DEFAULT, day=None,
          pass_strategy=True):
    """按生产参数调 ``_deep_slot_plan``（默认额度只够 1 次）。"""
    kwargs = {}
    if pass_strategy:
        kwargs = {"strategy": strategy, "day": day}
    return scheduler._deep_slot_plan(
        codes=list(codes),
        position_codes=set(position_codes),
        holding_values=dict(holding_values or {}),
        candidate_map=scheduler._build_candidate_map(list(candidates)),
        limits={"token_limit": token_limit, "call_limit": call_limit},
        spend=dict(spend or {"tokens": 0, "calls": 0, "failed": 0}),
        reserve=reserve,
        **kwargs)


def _days(count, start=date(2025, 1, 1)):
    return [(start + timedelta(days=i)).isoformat() for i in range(count)]


class DeepSlotStrategyParseTest(unittest.TestCase):
    """``_deep_slot_strategy``：归一、回落、warning 只出一次。"""

    def setUp(self):
        scheduler._deep_slot_strategy_warned = False

    def tearDown(self):
        scheduler._deep_slot_strategy_warned = False

    def test_none_and_blank_mean_default_without_warning(self):
        with self.assertNoLogs("backend.scheduler", level="WARNING"):
            self.assertEqual(scheduler._deep_slot_strategy(None), "top")
            self.assertEqual(scheduler._deep_slot_strategy(""), "top")
            self.assertEqual(scheduler._deep_slot_strategy("   "), "top")
        self.assertFalse(scheduler._deep_slot_strategy_warned)

    def test_known_values_are_stripped_and_lowercased(self):
        self.assertEqual(scheduler._deep_slot_strategy(" RANDOM "), "random")
        self.assertEqual(scheduler._deep_slot_strategy("Random"), "random")
        self.assertEqual(scheduler._deep_slot_strategy(" TOP "), "top")
        self.assertEqual(scheduler._deep_slot_strategy("top"), "top")

    def test_unknown_string_falls_back_to_top_and_warns_once(self):
        with self.assertLogs("backend.scheduler", level="WARNING") as logs:
            self.assertEqual(scheduler._deep_slot_strategy("nope"), "top")
            self.assertEqual(scheduler._deep_slot_strategy("nope"), "top")

        self.assertEqual(len(logs.output), 1, logs.output)
        self.assertIn("深析名额策略未知", logs.output[0])
        self.assertIn("'nope'", logs.output[0])      # 原始值（%r）
        self.assertIn("回落到 top", logs.output[0])

    def test_non_string_values_fall_back_to_top_and_warn_once(self):
        for value in (True, 1):
            scheduler._deep_slot_strategy_warned = False
            with self.assertLogs("backend.scheduler", level="WARNING") as logs:
                self.assertEqual(scheduler._deep_slot_strategy(value), "top")
                self.assertEqual(scheduler._deep_slot_strategy(value), "top")

            self.assertEqual(len(logs.output), 1, (value, logs.output))
            self.assertIn(repr(value), logs.output[0])

    def test_nothing_raises(self):
        with mock.patch.object(scheduler.logger, "warning"):
            for value in ("nope", True, 1, 0, [], {}, object()):
                self.assertEqual(scheduler._deep_slot_strategy(value), "top")


class DeepSlotStrategyTopTest(unittest.TestCase):
    """默认策略必须与改造前逐位相同。"""

    CODES = ["600519", "000858", "600036", "601398", "601988", "600000",
             "000001"]
    HOLDINGS = {"600519", "000858"}
    VALUES = {"600519": 12345.0, "000858": 5000.0}
    CANDIDATES = [_candidate("600519", 0.10), _candidate("000858", 0.90),
                  _candidate("600036", 0.95), _candidate("601398", 0.617),
                  _candidate("601988", 0.30), _candidate("600000", 0.5),
                  _candidate("000001", 0.7)]

    def _kwargs(self):
        return dict(codes=self.CODES, position_codes=self.HOLDINGS,
                    holding_values=self.VALUES, candidates=self.CANDIDATES)

    def test_top_matches_the_legacy_signature_bit_for_bit(self):
        # 不传 strategy/day：等价于改造前的调用方式。
        legacy = _plan(pass_strategy=False, **self._kwargs())
        explicit = _plan(strategy="top", day="2026-11-19", **self._kwargs())

        self.assertEqual(explicit["order"], legacy["order"])
        self.assertEqual(explicit["ranks"], legacy["ranks"])
        self.assertEqual(list(explicit["ranks"].items()),
                         list(legacy["ranks"].items()))     # 逐位、逐序
        self.assertEqual(explicit["labels"], legacy["labels"])
        self.assertEqual(explicit["quota"], legacy["quota"])
        self.assertEqual(explicit["total"], legacy["total"])
        self.assertEqual(explicit["strategy"], "top")

    def test_legacy_order_is_holdings_then_score_desc(self):
        plan = _plan(pass_strategy=False, **self._kwargs())

        self.assertEqual(plan["order"],
                         ["600519", "000858", "600036", "000001",
                          "601398", "600000", "601988"])

    def test_unknown_strategy_behaves_like_top(self):
        legacy = _plan(pass_strategy=False, **self._kwargs())
        for value in ("nope", "RANDOM", "", None, "TOP"):
            plan = _plan(strategy=value, day="2026-11-19", **self._kwargs())
            self.assertEqual(plan["order"], legacy["order"], value)
            self.assertEqual(plan["strategy"], "top", value)

    def test_top_log_line_is_unchanged(self):
        plan = _plan(strategy="top", day="2026-11-19", **self._kwargs())

        with self.assertLogs("backend.scheduler", level="INFO") as logs:
            message = scheduler._log_deep_slot_plan(plan, "real")

        self.assertEqual(message, "深析名额 1/7：给 600519（持仓市值 12345.00 元）")
        self.assertEqual(len([line for line in logs.output
                              if "深析名额" in line]), 1, logs.output)


class DeepSlotStrategyRandomTest(unittest.TestCase):
    """random：同日可复现、跨日分散、缺日期回落。"""

    CODES = ["600519", "000858", "600036", "601398", "601988"]
    HOLDINGS = {"600519", "000858"}
    VALUES = {"600519": 12345.0, "000858": 5000.0}
    CANDIDATES = [_candidate("600519", 0.10), _candidate("000858", 0.90),
                  _candidate("600036", 0.95), _candidate("601398", 0.617),
                  _candidate("601988", 0.30)]

    def _kwargs(self):
        return dict(codes=self.CODES, position_codes=self.HOLDINGS,
                    holding_values=self.VALUES, candidates=self.CANDIDATES)

    def _top_order(self):
        return _plan(strategy="top", day="2026-11-19", **self._kwargs())["order"]

    def test_same_day_is_reproducible(self):
        first = _plan(strategy="random", day="2026-11-19", **self._kwargs())
        second = _plan(strategy="random", day="2026-11-19", **self._kwargs())

        self.assertEqual(first["order"], second["order"])
        self.assertEqual(first["ranks"], second["ranks"])
        self.assertEqual(first["strategy"], "random")

    def test_same_day_reproducible_across_process_restarts(self):
        # 种子只取 crc32(day)，不依赖 random 的进程级状态：打乱全局
        # random 也不该影响结果（否则复盘时无法复现）。
        import random as _random
        baseline = _plan(strategy="random", day="2026-11-19", **self._kwargs())
        _random.seed(12345)
        again = _plan(strategy="random", day="2026-11-19", **self._kwargs())

        self.assertEqual(baseline["order"], again["order"])

    def test_random_keeps_the_same_members_as_top(self):
        top = self._top_order()
        plan = _plan(strategy="random", day="2026-11-19", **self._kwargs())

        self.assertEqual(sorted(plan["order"]), sorted(top))
        self.assertEqual(sorted(plan["ranks"]), sorted(top))
        self.assertEqual([plan["ranks"][c] for c in plan["order"]],
                         list(range(len(top))))

    def test_different_days_give_different_orders(self):
        days = _days(20)
        orders = [_plan(strategy="random", day=d, **self._kwargs())["order"]
                  for d in days]

        self.assertGreater(len({tuple(o) for o in orders}), 1)

    def test_rank0_spreads_over_score_ranks(self):
        """15 只候选、100 天：rank 0 落在原首位（评分最高）的比例≈1/15。"""
        codes = ["600%03d" % i for i in range(15)]
        # 评分严格降序：codes[0] 是 top 次序的首位。
        candidates = [_candidate(c, 1.0 - i * 0.05) for i, c in enumerate(codes)]

        top = _plan(codes, candidates=candidates, strategy="top",
                    day="2026-01-01")
        self.assertEqual(top["order"], codes)

        days = _days(100)
        firsts = []
        for d in days:
            plan = _plan(codes, candidates=candidates, strategy="random", day=d)
            firsts.append(plan["order"][0])

        ratio = firsts.count(codes[0]) / float(len(days))
        self.assertGreaterEqual(ratio, 0.02, ratio)
        self.assertLessEqual(ratio, 0.15, ratio)
        # 名额确实摊到了别的分数排名上：至少 8 个不同的首位。
        self.assertGreaterEqual(len(set(firsts)), 8, sorted(set(firsts)))

    def test_random_without_day_falls_back_to_top(self):
        top = self._top_order()
        for day in (None, "", "   ", 20261119, True, ["2026-11-19"]):
            plan = _plan(strategy="random", day=day, **self._kwargs())
            self.assertEqual(plan["order"], top, day)
            self.assertEqual(plan["strategy"], "top", day)

    def test_random_log_line_marks_the_strategy(self):
        plan = _plan(strategy="random", day="2026-11-19", **self._kwargs())
        head = plan["order"][0]
        label = plan["labels"][head]

        with self.assertLogs("backend.scheduler", level="INFO") as logs:
            message = scheduler._log_deep_slot_plan(plan, "real")

        self.assertEqual(message, "深析名额 1/5（random）：给 %s（%s）"
                         % (head, label))
        self.assertEqual(len([line for line in logs.output
                              if "深析名额" in line]), 1, logs.output)


class DeepSlotStrategyDisabledPlanTest(unittest.TestCase):
    """``plan is None`` 的三种既有情况在 random 下必须原样返回 None。"""

    CODES = ["600519", "000858", "600036"]

    def _none_plan(self, **overrides):
        kwargs = dict(codes=self.CODES,
                      candidates=[_candidate(c, 0.5) for c in self.CODES])
        kwargs.update(overrides)
        return _plan(strategy="random", day="2026-11-19", **kwargs)

    def test_no_limit_configured(self):
        self.assertIsNone(self._none_plan(token_limit=0, call_limit=0))

    def test_quota_is_zero(self):
        self.assertIsNone(self._none_plan(
            spend={"tokens": 572_721, "calls": 1, "failed": 0}))

    def test_quota_covers_every_symbol(self):
        self.assertIsNone(self._none_plan(reserve=200_000))

    def test_empty_roster(self):
        self.assertIsNone(self._none_plan(codes=[], candidates=[]))
        self.assertIsNone(_plan(["510300", "512800", "511090"],
                                strategy="random", day="2026-11-19"))

    def test_disabled_plan_still_allows_everyone(self):
        plan = self._none_plan(reserve=200_000)
        for code in self.CODES:
            self.assertTrue(scheduler._deep_slot_allows(plan, code), code)


class DeepSlotStrategyKeyTest(unittest.TestCase):
    """返回值的 ``strategy`` 键必须如实反映实际生效的策略。"""

    CODES = ["600519", "000858"]

    def _plan_with(self, **kwargs):
        return _plan(self.CODES,
                     candidates=[_candidate("600519", 0.1),
                                 _candidate("000858", 0.6)],
                     **kwargs)

    def test_strategy_key_reports_top(self):
        self.assertEqual(self._plan_with(pass_strategy=False)["strategy"],
                         "top")
        self.assertEqual(self._plan_with(strategy="top",
                                         day="2026-11-19")["strategy"],
                         "top")

    def test_strategy_key_reports_random(self):
        self.assertEqual(self._plan_with(strategy="random",
                                         day="2026-11-19")["strategy"],
                         "random")

    def test_strategy_key_reports_the_fallback(self):
        self.assertEqual(self._plan_with(strategy="random",
                                         day=None)["strategy"], "top")
        self.assertEqual(self._plan_with(strategy="whatever",
                                         day="2026-11-19")["strategy"], "top")

    def test_plan_is_none_has_no_strategy_key(self):
        self.assertIsNone(_plan(self.CODES, candidates=[], token_limit=0))


class DeepSlotStrategyWiringTest(unittest.TestCase):
    """真跑 ``_run_pre_market_impl``：配置里的策略是否被读进来、日志是否标记。

    只替换 IO/模型边界（Mongo、行情、模型、进度条、邮件），不 mock
    ``_deep_slot_plan`` / ``_deep_slot_strategy``，让「读配置 → 排名额 →
    打日志」都走真实代码。哪只标的中奖取决于当天日期，所以这里只断言
    「恰好 1 只走深析 + 日志带 （random） 标记」，不断言具体代码。
    """

    WATCH = ["600519", "000858"]

    def setUp(self):
        scheduler._deep_slot_strategy_warned = False

    def tearDown(self):
        scheduler._deep_slot_strategy_warned = False

    def _run(self, *, analysis_cfg):
        cfg = {
            "sim": {},
            "real": {},
            "screening": {"analyze_parallel": 1, "deep_analyze_limit": 5},
            "analysis": dict(analysis_cfg),
        }
        candidates = [_candidate("600519", 0.10, price=100.0),
                      _candidate("000858", 0.617, price=50.0)]
        latest = {"candidates": candidates}
        spend = {"tokens": 0, "calls": 0, "failed": 0}

        def fake_signal(code, instrument_type=None):
            from backend.models import Action, Signal
            return Signal(stock_code=code, action=Action.HOLD, confidence=0.6,
                          risk_score=0.2, reasoning="slot-strategy-test hold")

        deep = mock.Mock(side_effect=fake_signal, name="analyze_stock")
        fast = mock.Mock(side_effect=fake_signal, name="analyze_stock_fast")

        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(
                os.environ,
                {"QT_DEEP_DAILY_TOKEN_BUDGET": "120000",
                 "QT_DEEP_DAILY_CALL_LIMIT": "0"},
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
            stack.enter_context(mock.patch("backend.engine.progress.finish_task"))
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
                "backend.storage.list_positions", return_value=[]))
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
                return_value=120_000))
            stack.enter_context(mock.patch(
                "backend.engine.news_sentiment.prewarm", return_value={}))

            risk = risk_cls.return_value
            risk.generate_stop_signals.return_value = []
            risk.check_signal.return_value = (True, "")
            risk.stop_scan = {}
            paper_cls.return_value.t1_unlock.return_value = None

            with self.assertLogs("backend.scheduler", level="INFO") as logs:
                scheduler._run_pre_market_impl("sim", manual=True)

        # 只取「深析名额 N/M」这一行：警告文案里也有「深析名额策略未知」。
        slot_lines = [line for line in logs.output if "深析名额 1/" in line]
        return {"deep": deep, "fast": fast, "slot_lines": slot_lines,
                "logs": logs.output}

    def test_random_strategy_from_config_marks_the_log(self):
        out = self._run(analysis_cfg={"deep_slot_strategy": "random"})

        self.assertEqual(len(out["deep"].call_args_list), 1)
        self.assertEqual(len(out["fast"].call_args_list), 1)
        self.assertEqual(len(out["slot_lines"]), 1, out["logs"])
        line = out["slot_lines"][0]
        self.assertIn("深析名额 1/2（random）：给 ", line)
        self.assertTrue(line.rstrip().endswith("）"), line)
        head = out["deep"].call_args_list[0].args[0]
        self.assertIn("给 %s（" % head, line)

    def test_missing_strategy_key_keeps_the_top_line(self):
        out = self._run(analysis_cfg={})

        self.assertEqual(len(out["slot_lines"]), 1, out["logs"])
        line = out["slot_lines"][0]
        self.assertNotIn("random", line)
        self.assertIn("深析名额 1/2：给 ", line)
        # 默认 top：名额给当天评分最高的候选。
        self.assertEqual(out["deep"].call_args_list[0].args[0], "000858")

    def test_unknown_strategy_still_runs_and_warns_once(self):
        out = self._run(analysis_cfg={"deep_slot_strategy": "nope"})

        self.assertEqual(len(out["slot_lines"]), 1, out["logs"])
        self.assertNotIn("random", out["slot_lines"][0])
        warn_lines = [line for line in out["logs"]
                      if "深析名额策略未知" in line]
        self.assertEqual(len(warn_lines), 1, out["logs"])
        self.assertIn("'nope'", warn_lines[0])
        self.assertEqual(out["deep"].call_args_list[0].args[0], "000858")


if __name__ == "__main__":
    unittest.main(verbosity=2)
