"""回测候选留痕：`record_candidates` 逐日记录 passed / top_score / buyable。

背景：某一年只有 9 笔成交时，只看 `metrics["total_trades"]` 分不清是
「当天根本没有候选过线」还是「过线了但被额度/档位（top_n、max_stocks、
空余仓位）卡住」。`BacktestEngine.record_candidates=True` 时每天收盘选股
循环多记一条，累积进 `metrics["candidate_days"]`；默认关闭，`metrics` 里
连这个键都不出现（既有输出不变）。

口径（与 `backend/engine/backtest.py::_simulate_day` 第 4 段一一对应）：
- `held`：当日收盘选股前的实际持仓只数（T+1 开盘已成交；止损/止盈要等
  次日开盘才卖，所以已排队卖出的仓位此刻仍算持仓）。回答「是不是满仓」。
- `slots_free`：当日真正的选股空槽 = `max_stocks - occupied`（下限 0），
  与 `_simulate_day` 里的 `slots` 同口径；`occupied` 已扣待卖、加待买，
  所以「满仓但今天有止损单排队」时仍为正（此时 held 已是满仓）。空仓日
  等于 `max_stocks`；与 passed/buyable 一起就能分清「满仓整天跳过选股」
  和「当天没有信号」。
- `passed`：当天 score >= 0.6 买入线的只数，也就是真正进入排序的候选数；
  `evaluable=False`（K 线不足、只有占位分 0.5）的不算，指数代码不算。
- `top_score`：当天**所有可评标的**里的最高排名分，不论是否过线；当天一只
  可评的都没有时为 `None`。这样 passed=0 时还看得出「离买入线多近」——
  0.59 说明是阈值问题，0.2 说明是真的没信号。若只统计过线的候选，这条
  信息永远是 None。
- `buyable`：过线候选里真正排进买入队列的只数，即被
  `min(top_n, 空余档位)` 裁过之后的数；与 passed 的差就是被额度卡掉的部分。
  次日开盘若价格/资金允许，这些就是实际成交的买单。
- `reason`：当天「为什么没买到」的四态归因（口径固定、跨轮可比）：
  `buyable > 0` → `"ok"`；`buyable == 0` 且 `passed == 0` 时，`top_score`
  为 None 或 ≤0 → `"no_signal"`、否则 → `"below_threshold"`；
  `buyable == 0` 且 `passed > 0` → `"no_slot"`（档位/ETF 配额/资金/风控
  任何一处拦下都算）。注意 buyable < passed 但仍 >0 时是 `"ok"`。
  满仓整天跳过选股的日子根本没算候选（passed=0、top_score=None），按口径
  落到 `"no_signal"`；「是不是满仓」要看 `slots_free`，别只看 reason。
- `top_unbuyable_score`：当天**未过线**（score < 0.6）候选里的最高分；
  `passed == 0` 时它等于 `top_score`；全部过线 / 没有可评标的时为 None。
  它回答「离 0.60 还差多少」，top_score 回答「当天最好成绩是多少」。

键顺序固定为 `{date, held, slots_free, passed, top_score, buyable, reason,
top_unbuyable_score}`。

`metrics["candidate_reasons"]`（同样只在开启时出现）是 reason 的天数计数：
`{ok, no_signal, below_threshold, no_slot}` 四键恒在（含 0），各值之和
恒等于 `len(metrics["candidate_days"])`。

另外，选股排序用 `(-score, code)` 全序（平票按代码升序），universe 的输入
顺序不影响成交结果；`UniverseOrderTest` 守住这一点。

全部打桩，不联网、不连库：不打桩 `evaluate_symbol` 会走真实行情抓取
（akshare/baostock），测试既慢又不确定。写法与
`backend/tests/test_backtest_skips_gaps.py` 保持一致。
"""
from __future__ import annotations

import json
import random
import unittest
from contextlib import ExitStack
from unittest import mock

from backend.engine import backtest as bt
from backend.engine import qbot_strategies as qs

# 引擎初始化 / 卖出印花税都会读全局配置。打桩掉，避免测试去读 config.yaml、
# 更避免 get_db() 去连 MongoDB。
APP_CONFIG = {
    "risk": {
        "max_position_pct": 0.2, "max_stocks": 5,
        "stop_loss_pct": 0.08, "take_profit_pct": 0.2,
    },
    "matching": {
        "commission_rate": 0.0003, "commission_min": 5.0,
        "stamp_duty_rate": 0.001, "lot_size": 100,
    },
}

# 最小 universe：三只个股。止损/止盈放宽到 50%，保证「价格不动」时不会
# 误触发平仓，让候选/买入只取决于打桩的分数。
BASE_CFG = {
    "start_date": "2026-01-05", "end_date": "2026-01-09",
    "initial_cash": 100_000, "top_n": 3,
    "universe": ["600519", "000858", "601318"],
    "risk_overrides": {
        "max_stocks": 5, "max_position_pct": 0.2,
        "stop_loss_pct": 0.5, "take_profit_pct": 0.5,
    },
}


def _cfg(**overrides) -> dict:
    """BASE_CFG 的深拷贝改法：risk_overrides / universe 不共享可变对象。"""
    cfg = dict(BASE_CFG)
    cfg["risk_overrides"] = dict(BASE_CFG["risk_overrides"])
    cfg["universe"] = list(BASE_CFG["universe"])
    risk = overrides.pop("risk_overrides", None)
    if risk:
        cfg["risk_overrides"].update(risk)
    cfg.update(overrides)
    return cfg


def _score_map(mapping: dict, *, unevaluable=(), seen=None):
    """evaluate_symbol 的打桩：按代码给分；unevaluable 的一律占位 0.99。

    占位分故意给到 0.99：一旦它被算进 passed / top_score，断言立刻失败，
    这样「K 线不足的标的不能污染候选口径」才是被真正守住的不变量。
    """
    unevaluable = set(unevaluable)

    def fake_eval(code, instrument_type=None, *, as_of_date=None):
        if seen is not None:
            seen.append((str(code), as_of_date))
        if code in unevaluable:
            return {"score": 0.99, "evaluable": False, "data_gap": "bars"}
        return {"score": mapping[code], "signals": [], "evaluable": True}

    return fake_eval


class _CandidateEngineCase(unittest.TestCase):
    """统一打桩：全局配置、extract_features（它会真去拉 K 线）、基准 K 线库。"""

    def setUp(self):
        for patcher in (
            mock.patch.object(bt, "get_config", return_value=APP_CONFIG),
            mock.patch("backend.config.get_config", return_value=APP_CONFIG),
            mock.patch.object(qs, "extract_features", return_value=None),
            # _calc_metrics → _benchmark_metrics 会读基准 K 线；返回 None 即
            # 「覆盖不足」，不联网、不连库，也不影响本文件断言的键。
            mock.patch("backend.engine.bar_store.load_bars", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _engine(self, **overrides):
        return bt.BacktestEngine(_cfg(**overrides))

    def _patches(self, eval_fn, *, open_price=10.0, close_price=10.0):
        """打桩评分与行情价格，返回一个可直接 with 的 ExitStack。"""
        stack = ExitStack()
        # evaluate_symbol 在 backtest 模块顶部以转发函数形式存在，patch 这个名字生效
        stack.enter_context(mock.patch(
            "backend.engine.backtest.evaluate_symbol", side_effect=eval_fn))
        stack.enter_context(mock.patch.object(
            qs, "get_open_price", return_value=open_price))
        stack.enter_context(mock.patch.object(
            qs, "get_close_price", return_value=close_price))
        return stack


class DefaultOffTest(_CandidateEngineCase):
    """默认关闭：不记录、不累积、metrics 里没有这个键。"""

    def test_default_off_has_no_key_and_accumulates_nothing(self):
        eng = self._engine()
        self.assertFalse(eng.record_candidates, "缺省必须是关闭")

        with self._patches(_score_map({"600519": 0.9, "000858": 0.8,
                                       "601318": 0.7})):
            eng._simulate_day("2026-01-05")

        self.assertEqual(eng.candidate_days, [], "关闭时不该累积任何候选快照")
        metrics = eng._build_result("done")["metrics"]
        self.assertNotIn("candidate_days", metrics)
        self.assertNotIn("candidate_reasons", metrics)
        # 错误路径同样不能凭空多出这两个键
        err_metrics = eng._build_result("error", "boom")["metrics"]
        self.assertNotIn("candidate_days", err_metrics)
        self.assertNotIn("candidate_reasons", err_metrics)

    def test_default_off_metrics_keys_are_unchanged(self):
        """关闭时 metrics 不多出 candidate_days/candidate_reasons；其余键固定。"""
        eng = self._engine()
        scores = {"600519": 0.8, "000858": 0.7, "601318": 0.6}
        with self._patches(_score_map(scores)):
            eng._simulate_day("2026-01-05")     # 收盘决策
            eng._simulate_day("2026-01-06")     # 次日开盘成交
        with self._patches(_score_map(scores), close_price=12.0):
            eng._close_all_positions("2026-01-07")

        metrics = eng._build_result("done")["metrics"]
        self.assertEqual(list(metrics), [
            "total_return", "annual_return", "max_drawdown", "sharpe",
            "win_rate", "profit_factor", "total_trades", "breakeven_trades",
            "total_days", "final_assets", "avg_hold_days",
            "benchmark_symbol", "benchmark_return", "excess_return",
            "benchmark_window", "benchmark_note",
            "skipped_no_data", "skipped_no_price", "exit_reasons", "data_snapshot",
            "selection_random_seed",
            "selection_rank",
            "selection_rank_requested",
            "max_etf_picks", "max_etf_picks_requested",
        ])
        self.assertNotIn("candidate_days", metrics)
        self.assertNotIn("candidate_reasons", metrics)


class CountsTest(_CandidateEngineCase):
    """passed / top_score 的口径。"""

    def test_passed_counts_only_candidates_over_buy_line(self):
        eng = self._engine(record_candidates=True)
        with self._patches(_score_map({"600519": 0.9, "000858": 0.62,
                                       "601318": 0.59})):
            eng._simulate_day("2026-01-05")

        rows = eng._build_result("done")["metrics"]["candidate_days"]
        self.assertEqual(rows, [{
            "date": "2026-01-05",
            "held": 0,          # 空仓，决策前还没有任何成交
            "slots_free": 5,    # max_stocks=5 - held=0
            "passed": 2,        # 0.9 / 0.62 过线，0.59 不过
            "top_score": 0.9,
            "buyable": 2,       # top_n=3、空余 5 档 → 过线的都能排进队列
            "reason": "ok",     # 买到 ≥1 只就是 ok，与买到几成无关
            "top_unbuyable_score": 0.59,    # 没过线里最高的那个
        }])
        # 结构固定为这八个键、顺序固定（多一个键/换顺序下游就得改解析）
        self.assertEqual(list(rows[0]), ["date", "held", "slots_free",
                                         "passed", "top_score", "buyable",
                                         "reason", "top_unbuyable_score"])
        self.assertIsInstance(rows[0]["held"], int)
        self.assertIsInstance(rows[0]["slots_free"], int)
        self.assertIsInstance(rows[0]["passed"], int)
        self.assertIsInstance(rows[0]["top_score"], float)
        self.assertIsInstance(rows[0]["buyable"], int)
        self.assertIsInstance(rows[0]["reason"], str)
        self.assertIsInstance(rows[0]["top_unbuyable_score"], float)

    def test_top_score_reports_best_score_even_below_buy_line(self):
        """passed=0 时 top_score 仍要有值：它是「离买入线多近」的唯一线索。"""
        eng = self._engine(record_candidates=True)
        with self._patches(_score_map({"600519": 0.59, "000858": 0.42,
                                       "601318": 0.30})):
            eng._simulate_day("2026-01-05")

        row = eng._build_result("done")["metrics"]["candidate_days"][0]
        self.assertEqual(row["passed"], 0)
        self.assertEqual(row["top_score"], 0.59)
        self.assertEqual(row["buyable"], 0)

    def test_unevaluable_symbols_do_not_pollute_passed_or_top_score(self):
        eng = self._engine(record_candidates=True, universe=["600519", "000858"])
        with self._patches(_score_map({"600519": 0.7}, unevaluable={"000858"})):
            eng._simulate_day("2026-01-05")

        row = eng._build_result("done")["metrics"]["candidate_days"][0]
        self.assertEqual(eng.skipped_no_data, 1)
        self.assertEqual(row["passed"], 1, "占位分 0.99 不能变成候选")
        self.assertEqual(row["top_score"], 0.7, "占位分 0.99 不能变成 top_score")

    def test_top_score_is_none_when_nothing_is_evaluable(self):
        eng = self._engine(record_candidates=True, universe=["600519", "000858"])
        with self._patches(_score_map({}, unevaluable={"600519", "000858"})), \
                self.assertLogs(bt.logger, level="WARNING"):
            eng._simulate_day("2026-01-05")

        row = eng._build_result("done")["metrics"]["candidate_days"][0]
        self.assertEqual(row, {
            "date": "2026-01-05", "held": 0, "slots_free": 5, "passed": 0,
            "top_score": None, "buyable": 0,
            "reason": "no_signal", "top_unbuyable_score": None,
        })

    def test_index_symbol_does_not_inflate_counts(self):
        """IDX000300 只是交易日历来源，不该被评分、更不该抬高 top_score。"""
        eng = self._engine(record_candidates=True,
                           universe=["600519", "IDX000300"])
        seen: list[tuple[str, str | None]] = []
        with self._patches(_score_map({"600519": 0.7}, seen=seen)):
            eng._simulate_day("2026-01-05")

        self.assertEqual([code for code, _ in seen], ["600519"])
        row = eng._build_result("done")["metrics"]["candidate_days"][0]
        self.assertEqual((row["passed"], row["top_score"]), (1, 0.7))


class BuyableTest(_CandidateEngineCase):
    """buyable 与当日额度、以及次日实际成交的对应关系。"""

    def test_buyable_matches_next_day_fills_and_quota_clip(self):
        eng = self._engine(record_candidates=True, top_n=2,
                           universe=["600519", "000858", "601318", "600036"])
        scores = {"600519": 0.9, "000858": 0.8,
                  "601318": 0.7, "600036": 0.65}

        with self._patches(_score_map(scores)):
            eng._simulate_day("2026-01-05")     # 收盘决策
        with self._patches(_score_map(scores)):
            eng._simulate_day("2026-01-06")     # 次日开盘执行

        rows = eng._build_result("done")["metrics"]["candidate_days"]
        day1 = rows[0]
        self.assertEqual(day1["passed"], 4)
        self.assertEqual(day1["buyable"], 2, "top_n=2 要卡掉 2 只")
        self.assertEqual(day1["reason"], "ok",
                         "buyable=2 < passed=4 仍算 ok：归因只看「买到没有」")
        self.assertIsNone(day1["top_unbuyable_score"],
                          "四只都过线，没有「没买到的低分股」可报")

        fills = [o for o in eng.orders
                 if o["action"] == "买入" and o["date"] == "2026-01-06"]
        self.assertEqual(len(fills), day1["buyable"], "buyable 要与实际成交数一致")

        # 次日已持仓的不再重选 → passed 只算剩下的两只，档位还有空余
        day2 = rows[1]
        self.assertEqual(day2["date"], "2026-01-06")
        self.assertEqual((day2["passed"], day2["buyable"]), (2, 2))

    def test_buyable_zero_when_slots_are_exhausted(self):
        """满仓整天跳过选股：记 no_slot（仓位问题），不是 no_signal。"""
        eng = self._engine(record_candidates=True, top_n=3,
                           risk_overrides={"max_stocks": 1},
                           universe=["600519", "000858", "601318"])
        scores = {c: 0.9 for c in ("600519", "000858", "601318")}

        with self._patches(_score_map(scores)):
            eng._simulate_day("2026-01-05")
        with self._patches(_score_map(scores)):
            eng._simulate_day("2026-01-06")

        rows = eng._build_result("done")["metrics"]["candidate_days"]
        self.assertEqual((rows[0]["passed"], rows[0]["buyable"]), (3, 1),
                         "3 只过线但只有 1 个空位")
        self.assertEqual(rows[0]["reason"], "ok",
                         "买到 1 只就算 ok，即便另有 2 个信号因档位没排上")
        buys = [o for o in eng.orders if o["action"] == "买入"]
        self.assertEqual(len(buys), 1)
        # 满仓当天整段选股被跳过：held=max_stocks、slots_free=0。
        # 判定树第一条就是 slots_free<=0 → no_slot，这样「满仓」与「没信号」
        # 才不会混成一个数字（y2 实测 237/243 天是满仓）。
        self.assertEqual(rows[1], {
            "date": "2026-01-06", "held": 1, "slots_free": 0, "passed": 0,
            "top_score": None, "buyable": 0,
            "reason": "no_slot", "top_unbuyable_score": None,
        })


class OrderAndKeyTest(_CandidateEngineCase):
    def test_candidate_days_sorted_ascending(self):
        """metrics 里的顺序按日期升序；引擎内部累积顺序不被原地改动。"""
        eng = self._engine(record_candidates=True)
        scores = {"600519": 0.9, "000858": 0.9, "601318": 0.9}
        simulated = ["2026-01-07", "2026-01-05", "2026-01-08"]

        for day in simulated:
            with self._patches(_score_map(scores)):
                eng._simulate_day(day)

        rows = eng._build_result("done")["metrics"]["candidate_days"]
        self.assertEqual([r["date"] for r in rows],
                         ["2026-01-05", "2026-01-07", "2026-01-08"])
        self.assertEqual([r["date"] for r in eng.candidate_days], simulated,
                         "累积列表本身不该被排序改写")

    def test_one_row_per_trading_day_in_a_full_run(self):
        """整跑一遍：每个交易日恰好一条，日期与交易日一致、升序。"""
        eng = self._engine(record_candidates=True, top_n=1,
                           universe=["600519", "000858"])
        days = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08"]
        scores = {"600519": 0.50, "000858": 0.40}   # 全年一笔都不成交的那种年份

        with self._patches(_score_map(scores)), \
                mock.patch.object(bt.BacktestEngine, "_get_trading_days",
                                  return_value=list(days)), \
                mock.patch.object(qs, "prefetch_bars", lambda *a, **k: None):
            result = eng.run("cand-run")

        self.assertEqual(result["status"], "done")
        rows = result["metrics"]["candidate_days"]
        self.assertEqual([r["date"] for r in rows], days)
        self.assertEqual(len(rows), len(days))
        self.assertEqual(result["orders"], [])
        for row in rows:
            self.assertEqual(
                (row["passed"], row["top_score"], row["buyable"]),
                (0, 0.5, 0))

    def test_recording_changes_nothing_except_the_new_key(self):
        """同一个场景跑两遍（开/关）：净值、订单、其余 metrics 逐字节一致。"""
        scores = {"600519": 0.8, "000858": 0.7}

        def _run(record: bool):
            eng = self._engine(record_candidates=record, top_n=1,
                               universe=["600519", "000858"])
            for day in ("2026-01-05", "2026-01-06", "2026-01-07"):
                with self._patches(_score_map(scores)):
                    eng._simulate_day(day)
            with self._patches(_score_map(scores), close_price=12.0):
                eng._close_all_positions("2026-01-08")
            return eng, eng._build_result("done")

        _, off = _run(False)
        _, on = _run(True)

        self.assertNotIn("candidate_days", off["metrics"])
        self.assertNotIn("candidate_reasons", off["metrics"],
                         "计数也只在开启时才产出")
        self.assertEqual(len(on["metrics"]["candidate_days"]), 3)
        self.assertEqual(on["nav_curve"], off["nav_curve"])
        self.assertEqual(on["orders"], off["orders"])

        on_metrics = dict(on["metrics"])
        on_metrics.pop("candidate_days")
        on_metrics.pop("candidate_reasons")
        self.assertEqual(
            json.dumps(on_metrics, sort_keys=True, ensure_ascii=False),
            json.dumps(off["metrics"], sort_keys=True, ensure_ascii=False),
            "除 candidate_days/candidate_reasons 外任何 metrics 变化都是回归")

    def test_error_path_follows_same_rule(self):
        """status=error 时：开启才带键（空列表），关闭时没有。"""
        cfg = _cfg(record_candidates=True)
        with mock.patch.object(bt, "get_config", return_value=APP_CONFIG), \
                mock.patch("backend.config.get_config", return_value=APP_CONFIG):
            eng = bt.BacktestEngine(cfg)
        result = eng._build_result("error", "无交易日数据")

        self.assertEqual(result["status"], "error")
        self.assertEqual(result["metrics"]["candidate_days"], [])
        self.assertEqual(result["metrics"]["candidate_reasons"], {
            "ok": 0, "no_signal": 0, "below_threshold": 0, "no_slot": 0,
        }, "一条候选都没有时四个计数键也要在，全是 0")
        self.assertEqual(result["metrics"]["skipped_no_data"], 0)
        self.assertEqual(result["metrics"]["exit_reasons"], {})


class UniverseOrderTest(_CandidateEngineCase):
    """选股结果与 universe 输入顺序无关（平票按代码升序定序）。"""

    CODES = ["600519", "000858", "601318", "600036",
             "000651", "600276", "601398"]
    # 0.90 三只、0.80 两只都是平票，且平票正好跨在 top_n 与空档位的
    # 截断边界上：旧实现（只按分数稳定排序）会按 universe 插入顺序取平票，
    # 打乱输入后 orders 必然不同。
    SCORES = {
        "600519": 0.95, "000858": 0.90, "601318": 0.90,
        "600036": 0.90, "000651": 0.80, "600276": 0.80,
        "601398": 0.70,
    }

    def _run(self, universe):
        eng = self._engine(record_candidates=True, top_n=3,
                           universe=list(universe))
        days = ["2026-01-05", "2026-01-06", "2026-01-07"]
        with self._patches(_score_map(self.SCORES)), \
                mock.patch.object(bt.BacktestEngine, "_get_trading_days",
                                  return_value=list(days)), \
                mock.patch.object(qs, "prefetch_bars", lambda *a, **k: None):
            result = eng.run("order-run")
        self.assertEqual(result["status"], "done")
        return result

    def test_shuffled_universe_yields_identical_orders_and_nav(self):
        shuffled = list(self.CODES)
        random.Random(7).shuffle(shuffled)
        self.assertNotEqual(shuffled, self.CODES, "固定种子没打乱，测试失去意义")

        first = self._run(self.CODES)
        second = self._run(shuffled)

        self.assertGreater(first["metrics"]["total_trades"], 0, "场景必须真的成交")
        self.assertEqual(
            json.dumps(first["orders"], ensure_ascii=False),
            json.dumps(second["orders"], ensure_ascii=False),
            "universe 打乱后 orders（含顺序）必须逐字节一致")
        self.assertEqual(
            json.dumps(first["nav_curve"], ensure_ascii=False),
            json.dumps(second["nav_curve"], ensure_ascii=False),
            "universe 打乱后 nav_curve 必须逐字节一致")
        self.assertEqual(first["metrics"]["total_trades"],
                         second["metrics"]["total_trades"])
        self.assertEqual(first["metrics"]["candidate_days"],
                         second["metrics"]["candidate_days"])


class TieBreakTest(_CandidateEngineCase):
    def test_same_score_picks_smaller_code_regardless_of_universe_order(self):
        """两只同分：按代码升序选，不能靠 universe 的插入顺序。"""
        scores = {"601318": 0.9, "000858": 0.9}
        for universe in (["601318", "000858"], ["000858", "601318"]):
            eng = self._engine(record_candidates=True, top_n=1,
                               universe=list(universe))
            with self._patches(_score_map(scores)):
                eng._simulate_day("2026-01-05")

            self.assertEqual([o["code"] for o in eng.pending_buys], ["000858"],
                             f"universe={universe} 时平票必须选代码小的")
            row = eng._build_result("done")["metrics"]["candidate_days"][0]
            self.assertEqual((row["passed"], row["buyable"]), (2, 1))


class HeldSlotsTest(_CandidateEngineCase):
    """held / slots_free 口径：空仓、满仓、买入成交后递增。"""

    def test_empty_day_reports_zero_held_and_all_slots_free(self):
        eng = self._engine(record_candidates=True)
        with self._patches(_score_map({"600519": 0.9, "000858": 0.8,
                                       "601318": 0.7})):
            eng._simulate_day("2026-01-05")

        row = eng._build_result("done")["metrics"]["candidate_days"][0]
        self.assertEqual((row["held"], row["slots_free"]), (0, 5))
        self.assertEqual(row["passed"], 3, "空仓日没有额度卡点")

    def test_full_position_day_reports_held_max_and_zero_slots(self):
        eng = self._engine(record_candidates=True, top_n=3,
                           risk_overrides={"max_stocks": 1},
                           universe=["600519", "000858", "601318"])
        scores = {c: 0.9 for c in ("600519", "000858", "601318")}

        with self._patches(_score_map(scores)):
            eng._simulate_day("2026-01-05")     # 1 个空位 → 只买 1 只
        with self._patches(_score_map(scores)):
            eng._simulate_day("2026-01-06")     # 开盘成交 → 满仓

        rows = eng._build_result("done")["metrics"]["candidate_days"]
        self.assertEqual((rows[0]["held"], rows[0]["slots_free"]), (0, 1))
        self.assertEqual((rows[1]["held"], rows[1]["slots_free"]), (1, 0),
                         "满仓日 held=max_stocks、slots_free=0")
        self.assertEqual(rows[1]["passed"], 0, "满仓时选股循环整体跳过")
        self.assertIsNone(rows[1]["top_score"])
        self.assertEqual(len([o for o in eng.orders if o["action"] == "买入"]), 1)

    def test_held_increases_after_buy_fills(self):
        eng = self._engine(record_candidates=True)
        scores = {"600519": 0.9, "000858": 0.8, "601318": 0.7}

        with self._patches(_score_map(scores)):
            eng._simulate_day("2026-01-05")     # 决策，尚未成交
        with self._patches(_score_map(scores)):
            eng._simulate_day("2026-01-06")     # 开盘成交 3 只

        rows = eng._build_result("done")["metrics"]["candidate_days"]
        self.assertEqual((rows[0]["held"], rows[0]["slots_free"]), (0, 5))
        self.assertEqual((rows[1]["held"], rows[1]["slots_free"]), (3, 2),
                         "成交后次日 held 递增、slots_free 相应减少")
        self.assertEqual(len([o for o in eng.orders if o["action"] == "买入"]), 3)


class ReasonTest(_CandidateEngineCase):
    """reason 四态：每个一条最小构造场景（判定树见 backtest._candidate_reason）。"""

    def test_full_position_wins_over_signal_branch(self):
        """slots_free=0 必须先判 no_slot：满仓日的 passed/top_score 是空的。"""
        from backend.engine.backtest import _candidate_reason

        self.assertEqual(_candidate_reason(0, 0, None, 0), "no_slot")
        self.assertEqual(_candidate_reason(0, 0, None, 2), "no_signal",
                         "有空槽且没候选才是 no_signal")
        self.assertEqual(_candidate_reason(0, 0, None, None), "no_signal",
                         "缺省 slots_free 时退化为旧口径")

    def test_ok_when_at_least_one_buy_is_queued(self):
        eng = self._engine(record_candidates=True)
        with self._patches(_score_map({"600519": 0.9, "000858": 0.8,
                                       "601318": 0.7})):
            eng._simulate_day("2026-01-05")

        row = eng._build_result("done")["metrics"]["candidate_days"][0]
        self.assertEqual((row["passed"], row["buyable"], row["reason"]),
                         (3, 3, "ok"))
        self.assertIsNone(row["top_unbuyable_score"],
                          "全员过线 → 没有「没买到的低分股」")

    def test_below_threshold_when_candidates_miss_the_buy_line(self):
        eng = self._engine(record_candidates=True)
        with self._patches(_score_map({"600519": 0.59, "000858": 0.42,
                                       "601318": 0.30})):
            eng._simulate_day("2026-01-05")

        row = eng._build_result("done")["metrics"]["candidate_days"][0]
        self.assertEqual((row["passed"], row["buyable"]), (0, 0))
        self.assertEqual(row["reason"], "below_threshold")
        self.assertEqual(row["top_unbuyable_score"], row["top_score"],
                         "passed=0 时 top_unbuyable_score 就是 top_score")

    def test_no_signal_when_nothing_is_evaluable(self):
        eng = self._engine(record_candidates=True, universe=["600519", "000858"])
        with self._patches(_score_map({}, unevaluable={"600519", "000858"})), \
                self.assertLogs(bt.logger, level="WARNING"):
            eng._simulate_day("2026-01-05")

        row = eng._build_result("done")["metrics"]["candidate_days"][0]
        self.assertEqual((row["passed"], row["top_score"], row["buyable"]),
                         (0, None, 0))
        self.assertEqual(row["reason"], "no_signal")
        self.assertIsNone(row["top_unbuyable_score"])

    def test_no_signal_when_top_score_is_not_positive(self):
        eng = self._engine(record_candidates=True)
        with self._patches(_score_map({"600519": 0.0, "000858": 0.0,
                                       "601318": 0.0})):
            eng._simulate_day("2026-01-05")

        row = eng._build_result("done")["metrics"]["candidate_days"][0]
        self.assertEqual(row["top_score"], 0.0)
        self.assertEqual(row["reason"], "no_signal",
                         "top_score<=0 与「取不到分」同一口径")

    def test_no_slot_when_signal_is_capped_by_etf_quota(self):
        eng = self._engine(record_candidates=True, top_n=3,
                           risk_overrides={"max_stocks": 3}, max_etf_picks=1,
                           universe=["159915", "510050", "600519"])
        hot = {"159915": 0.9, "510050": 0.9, "600519": 0.9}
        with self._patches(_score_map(hot)):
            eng._simulate_day("2026-01-05")     # 买 159915+600519，510050 被配额跳过
        with self._patches(_score_map(hot)):
            eng._simulate_day("2026-01-06")     # 510050 过线，但 ETF 配额已满

        rows = eng._build_result("done")["metrics"]["candidate_days"]
        self.assertEqual((rows[0]["passed"], rows[0]["buyable"]), (3, 2))
        self.assertEqual(rows[0]["reason"], "ok")
        self.assertEqual((rows[1]["passed"], rows[1]["buyable"]), (1, 0))
        self.assertEqual(rows[1]["slots_free"], 1,
                         "还有空槽，是配额而非档位卡住 —— 同样记 no_slot")
        self.assertEqual(rows[1]["reason"], "no_slot")


class TopUnbuyableScoreTest(_CandidateEngineCase):
    """top_unbuyable_score：回答「离 0.60 还差多少」。"""

    def test_reports_highest_score_below_the_buy_line(self):
        eng = self._engine(record_candidates=True, top_n=2,
                           universe=["600519", "000858", "601318", "600036"])
        with self._patches(_score_map({"600519": 0.9, "000858": 0.62,
                                       "601318": 0.59, "600036": 0.55})):
            eng._simulate_day("2026-01-05")

        row = eng._build_result("done")["metrics"]["candidate_days"][0]
        self.assertEqual((row["passed"], row["buyable"]), (2, 2))
        self.assertEqual(row["top_score"], 0.9)
        self.assertEqual(row["top_unbuyable_score"], 0.59,
                         "只统计未过线（<0.6）的候选，取其中最高分")

    def test_none_when_every_candidate_passes(self):
        eng = self._engine(record_candidates=True, universe=["600519", "000858"])
        with self._patches(_score_map({"600519": 0.9, "000858": 0.7})):
            eng._simulate_day("2026-01-05")

        row = eng._build_result("done")["metrics"]["candidate_days"][0]
        self.assertEqual(row["passed"], 2)
        self.assertIsNone(row["top_unbuyable_score"])

    def test_none_when_no_candidate_is_evaluable(self):
        eng = self._engine(record_candidates=True, universe=["600519", "000858"])
        with self._patches(_score_map({}, unevaluable={"600519", "000858"})), \
                self.assertLogs(bt.logger, level="WARNING"):
            eng._simulate_day("2026-01-05")

        row = eng._build_result("done")["metrics"]["candidate_days"][0]
        self.assertEqual(row["passed"], 0)
        self.assertIsNone(row["top_unbuyable_score"])


class CandidateReasonsTest(_CandidateEngineCase):
    """candidate_reasons：四态计数，与 candidate_days 同源、各值之和 = 总天数。"""

    # 4 只标的、4 个档位、ETF 配额 1：第 1 天买进 3 只后，510050 从第 2 天起
    # 是唯一未被持有的候选，于是可以按日期精确制造四种 reason。
    MIXED_CODES = ["159915", "510050", "600519", "600036"]

    def _mixed_engine(self):
        return self._engine(record_candidates=True, top_n=3,
                            risk_overrides={"max_stocks": 4},
                            max_etf_picks=1, universe=list(self.MIXED_CODES))

    def test_counts_follow_reasons_and_sum_to_total_days(self):
        eng = self._mixed_engine()
        hot = {code: 0.9 for code in self.MIXED_CODES}

        with self._patches(_score_map(hot)):
            eng._simulate_day("2026-01-05")     # ok：买 159915/600036/600519
        with self._patches(_score_map(hot)):
            eng._simulate_day("2026-01-06")     # no_slot：510050 过线，配额满
        with self._patches(_score_map({"510050": 0.5})):
            eng._simulate_day("2026-01-07")     # below_threshold
        with self._patches(_score_map({}, unevaluable={"510050"})), \
                self.assertLogs(bt.logger, level="WARNING"):
            eng._simulate_day("2026-01-08")     # no_signal：唯一候选没数据
        with self._patches(_score_map({"510050": 0.9})):
            eng._simulate_day("2026-01-09")     # no_slot：配额仍满

        metrics = eng._build_result("done")["metrics"]
        rows = metrics["candidate_days"]
        self.assertEqual([r["reason"] for r in rows],
                         ["ok", "no_slot", "below_threshold",
                          "no_signal", "no_slot"])
        self.assertEqual(metrics["candidate_reasons"], {
            "ok": 1, "no_signal": 1, "below_threshold": 1, "no_slot": 2,
        })
        self.assertEqual(sum(metrics["candidate_reasons"].values()), len(rows),
                         "计数必须正好覆盖 candidate_days 的每一天")

    def test_four_keys_present_with_zero_counts_on_error_path(self):
        eng = self._mixed_engine()
        metrics = eng._build_result("error", "无交易日数据")["metrics"]
        self.assertEqual(metrics["candidate_days"], [])
        self.assertEqual(metrics["candidate_reasons"], {
            "ok": 0, "no_signal": 0, "below_threshold": 0, "no_slot": 0,
        })
        self.assertEqual(list(metrics["candidate_reasons"]),
                         ["ok", "no_signal", "below_threshold", "no_slot"])


class KeyOrderTest(_CandidateEngineCase):
    """键序：日快照 8 键固定；candidate_reasons 紧跟 candidate_days。"""

    ROW_KEYS = ["date", "held", "slots_free", "passed", "top_score",
                "buyable", "reason", "top_unbuyable_score"]
    REASON_KEYS = ["ok", "no_signal", "below_threshold", "no_slot"]

    def test_row_and_metrics_key_order(self):
        eng = self._engine(record_candidates=True)
        with self._patches(_score_map({"600519": 0.9, "000858": 0.62,
                                       "601318": 0.59})):
            eng._simulate_day("2026-01-05")

        metrics = eng._build_result("done")["metrics"]
        row = metrics["candidate_days"][0]
        self.assertEqual(list(row), self.ROW_KEYS)
        self.assertIsInstance(row["reason"], str)
        self.assertIsInstance(row["top_unbuyable_score"], float)

        self.assertEqual(list(metrics)[-2:],
                         ["candidate_days", "candidate_reasons"],
                         "两个键必须落在 metrics 末尾，且顺序固定")
        self.assertEqual(list(metrics["candidate_reasons"]), self.REASON_KEYS)


if __name__ == "__main__":
    unittest.main(verbosity=2)
