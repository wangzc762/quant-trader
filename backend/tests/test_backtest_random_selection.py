"""回测「选股排序」对照组：`selection_rank` 三档只换排序，不动买入线。

背景：主线按 `(-score, code)` 排序，取前 `min(top_n, 空余档位)` 只买入。
要回答「评分排序到底有没有信息量」，需要只改排序、其余全部相同的对照：
- `reverse`：过线候选按分数**升序**（挑最低分）。与主线的差就是「高分相对
  低分」那部分信息量，符号与 random 对照互证；
- `random`：过线候选按 `(seed, 日期, code)` 派生键随机排，继续用
  `selection_random_seed`；
- 三档互斥：rank 缺失/非法/或 random 缺种子 → 实际按 `score`，但
  `metrics["selection_rank_requested"]` 回显原始请求，配置笔误可见。

口径（与 `backend/engine/backtest.py` 一一对应）：
- `score`：`scores.sort(key=lambda x: (-x[1], x[0]))`，与改动前逐字节一致。
- `reverse`：`scores.sort(key=lambda x: (x[1], x[0]))`。
- `random`：键 = `random.Random(f"{seed}:{date}:{code}").random()`，按降序、
  同键按 code 升序。每个候选一个独立 Random：不碰全局 random 状态，因此同一天
  同一池完全可复现（跨进程一致，Mersenne Twister 对固定种子的 `random()`
  序列是稳定的）；code 参与种子，同一只票在不同天/不同池得到不同键；键在
  排序前一次性算好，universe 的输入顺序不影响结果。
- 买入线（`score >= 0.6`）与 `record_candidates` 的 passed / top_score /
  buyable 口径一个字没改：排序只发生在「过线之后」，不可能把 0.55 的标的排进来。
- `metrics["selection_rank"]` = 实际生效值；`selection_rank_requested` = 原始
  请求（去首尾空白、不转小写），缺失时等于生效值；`selection_random_seed`
  只在 random 下非 None（score/reverse 即使给了 seed 也是 None）。error 路径
  也回显这三个键。
- 解析口径：rank 只认 `"score"` / `"reverse"` / `"random"` 三个小写字面量，
  首尾空白会被去掉（`"reverse "` 可用），大小写不对（如 `"REVERSE "`）一律按
  score，不抛错；seed 口径不变（缺失 / None / 非整数 / 负数 = 关闭，0 是合法
  种子）。

全部打桩，不联网、不连库：写法与 `backend/tests/test_backtest_candidate_days.py`
保持一致。
"""
from __future__ import annotations

import json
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
# 误触发平仓，让候选/买入只取决于打桩的分数与排序。
BASE_CFG = {
    "start_date": "2026-01-05", "end_date": "2026-01-09",
    "initial_cash": 100_000, "top_n": 1,
    "universe": ["600519", "000858", "601318"],
    "risk_overrides": {
        "max_stocks": 5, "max_position_pct": 0.2,
        "stop_loss_pct": 0.5, "take_profit_pct": 0.5,
    },
}

# 三只同分且全部过线：score 模式按代码升序取 000858；random 模式下谁排第一
# 完全由 (seed, date, code) 的随机键决定。
SCORES = {"600519": 0.9, "000858": 0.9, "601318": 0.9}

DAYS = ("2026-01-05", "2026-01-06", "2026-01-07")

# 改动前（「只给 seed 就开随机」那版）的真实输出，冻结在这里做逐字节基线：
# - GOLDEN_DEFAULT：`_run()`（无 seed、无 rank）；
# - GOLDEN_SEED7：`_run(seed=7)`，现在必须写 `rank="random"` 才能复现。
# 两个场景共用同一份 nav_curve（买入价/数量相同，只是标的与先后不同）。
_COMMON_NAV = [
    {"date": "2026-01-05", "nav": 1.0, "total_assets": 100000,
     "daily_return": 0.0, "cash": 100000, "position_count": 0},
    {"date": "2026-01-06", "nav": 0.99994, "total_assets": 99994.0,
     "daily_return": -6e-05, "cash": 79994.0, "position_count": 1},
    {"date": "2026-01-07", "nav": 0.999883, "total_assets": 99988.3,
     "daily_return": -5.7e-05, "cash": 60988.3, "position_count": 2},
]

GOLDEN_DEFAULT_PAYLOAD = {
    "orders": [
        {"date": "2026-01-06", "code": "000858", "action": "买入",
         "price": 10.0, "quantity": 2000, "amount": 20000.0,
         "commission": 6.0, "stamp_duty": 0, "score": 0.9},
        {"date": "2026-01-07", "code": "600519", "action": "买入",
         "price": 10.0, "quantity": 1900, "amount": 19000.0,
         "commission": 5.7, "stamp_duty": 0, "score": 0.9},
        {"date": "2026-01-08", "code": "000858", "action": "卖出",
         "price": 10.0, "quantity": 2000, "amount": 20000.0,
         "commission": 6.0, "stamp_duty": 20.0,
         "reason": "回测结束平仓", "pnl": -26.0, "hold_days": 2},
        {"date": "2026-01-08", "code": "600519", "action": "卖出",
         "price": 10.0, "quantity": 1900, "amount": 19000.0,
         "commission": 5.7, "stamp_duty": 19.0,
         "reason": "回测结束平仓", "pnl": -24.7, "hold_days": 1},
    ],
    "nav_curve": _COMMON_NAV,
}

GOLDEN_SEED7_PAYLOAD = {
    "orders": [
        {"date": "2026-01-06", "code": "600519", "action": "买入",
         "price": 10.0, "quantity": 2000, "amount": 20000.0,
         "commission": 6.0, "stamp_duty": 0, "score": 0.9},
        {"date": "2026-01-07", "code": "601318", "action": "买入",
         "price": 10.0, "quantity": 1900, "amount": 19000.0,
         "commission": 5.7, "stamp_duty": 0, "score": 0.9},
        {"date": "2026-01-08", "code": "600519", "action": "卖出",
         "price": 10.0, "quantity": 2000, "amount": 20000.0,
         "commission": 6.0, "stamp_duty": 20.0,
         "reason": "回测结束平仓", "pnl": -26.0, "hold_days": 2},
        {"date": "2026-01-08", "code": "601318", "action": "卖出",
         "price": 10.0, "quantity": 1900, "amount": 19000.0,
         "commission": 5.7, "stamp_duty": 19.0,
         "reason": "回测结束平仓", "pnl": -24.7, "hold_days": 1},
    ],
    "nav_curve": _COMMON_NAV,
}


def _canonical(payload) -> str:
    """稳定序列化：键序 + 浮点格式固定，用来做「逐字节」断言。"""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _result_payload(result: dict) -> dict:
    """只取要逐字节比较的两段（metrics 里有 created_at 之类的易变字段）。"""
    return {"orders": result["orders"], "nav_curve": result["nav_curve"]}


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


def _score_map(mapping: dict):
    """evaluate_symbol 的打桩：按代码给分，全部 evaluable。"""

    def fake_eval(code, instrument_type=None, *, as_of_date=None):
        return {"score": mapping[code], "signals": [], "evaluable": True}

    return fake_eval


class _RandomSelectionCase(unittest.TestCase):
    """统一打桩：全局配置、extract_features、基准 K 线库、数据版本快照。"""

    def setUp(self):
        for patcher in (
            mock.patch.object(bt, "get_config", return_value=APP_CONFIG),
            mock.patch("backend.config.get_config", return_value=APP_CONFIG),
            mock.patch.object(qs, "extract_features", return_value=None),
            # _calc_metrics → _benchmark_metrics 会读基准 K 线；返回 None 即
            # 「覆盖不足」，不联网、不连库，也不影响本文件断言的键。
            mock.patch("backend.engine.bar_store.load_bars", return_value=None),
            # _data_snapshot 会查 Mongo（_coll → get_db）。本文件不验证数据
            # 版本，直接短路成 None，测试进程一次库都不碰。
            mock.patch.object(bt.BacktestEngine, "_data_snapshot",
                              return_value=None),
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

    def _run(self, *, seed=None, rank=None, scores=None, universe=None, top_n=1,
             record_candidates=False, days=DAYS, close_price=10.0):
        """完整跑一个小场景：逐日决策/成交，最后按收盘价平仓。

        `seed=None` 时 config 里显式写 `selection_random_seed=None`（等价于
        关闭）；`rank=None` 时**不写** `selection_rank` 键（覆盖「缺失 = score」）。
        """
        overrides = {
            "selection_random_seed": seed,
            "top_n": top_n,
            "record_candidates": record_candidates,
            "universe": list(universe or BASE_CFG["universe"]),
        }
        if rank is not None:
            overrides["selection_rank"] = rank
        eng = self._engine(**overrides)
        scores = dict(SCORES if scores is None else scores)
        with self._patches(_score_map(scores), close_price=close_price):
            for day in days:
                eng._simulate_day(day)
            eng._close_all_positions("2026-01-08")
        return eng, eng._build_result("done")


class DefaultOffTest(_RandomSelectionCase):
    """默认：rank=score、seed=None；orders/nav 与改动前逐字节一致。"""

    def test_missing_key_is_off(self):
        eng = self._engine()
        self.assertEqual(eng.selection_rank, "score")
        self.assertEqual(eng.selection_rank_requested, "score")
        self.assertIsNone(eng.selection_random_seed)
        metrics = eng._build_result("error", "boom")["metrics"]
        self.assertEqual(metrics["selection_rank"], "score")
        self.assertEqual(metrics["selection_rank_requested"], "score")
        self.assertIsNone(metrics["selection_random_seed"])

    def test_explicit_none_is_off(self):
        eng = self._engine(selection_rank=None, selection_random_seed=None)
        self.assertEqual(eng.selection_rank, "score")
        self.assertEqual(eng.selection_rank_requested, "score")
        self.assertIsNone(eng.selection_random_seed)

    def test_seed_alone_no_longer_enables_random(self):
        """只给 seed、不给 rank：rank 缺失 = score，种子不生效。"""
        eng = self._engine(selection_random_seed=7)
        self.assertEqual(eng.selection_rank, "score")
        self.assertEqual(eng.selection_rank_requested, "score")
        self.assertIsNone(eng.selection_random_seed)

        with self._patches(_score_map(SCORES)):
            eng._simulate_day("2026-01-05")

        self.assertEqual([b["code"] for b in eng.pending_buys], ["000858"])
        metrics = eng._build_result("done")["metrics"]
        self.assertEqual(metrics["selection_rank"], "score")
        self.assertEqual(metrics["selection_rank_requested"], "score")
        self.assertIsNone(metrics["selection_random_seed"])

    def test_two_runs_are_byte_identical(self):
        _, first = self._run()
        _, second = self._run()

        self.assertEqual(first["metrics"]["selection_rank"], "score")
        self.assertEqual(first["metrics"]["selection_rank_requested"], "score")
        self.assertIsNone(first["metrics"]["selection_random_seed"])
        self.assertEqual(
            _canonical(_result_payload(first)),
            _canonical(_result_payload(second)),
            "关闭时同一场景的 orders/nav（含顺序）必须逐字节一致")
        self.assertEqual(
            _canonical(_result_payload(first)),
            _canonical(GOLDEN_DEFAULT_PAYLOAD),
            "默认路径必须与改动前的输出逐字节一致")
        # 默认确实还是按分数排序：三只同分 → 代码升序，先买 000858 再买 600519
        self.assertEqual(
            [o["code"] for o in first["orders"] if o["action"] == "买入"],
            ["000858", "600519"])


class SeedReproducibilityTest(_RandomSelectionCase):
    """同种子可复现（跨实例）；不同种子在同一天挑出不同标的。"""

    def test_same_seed_same_orders_and_nav_across_instances(self):
        eng_a, first = self._run(seed=7, rank="random")
        eng_b, second = self._run(seed=7, rank="random")

        self.assertIsNot(eng_a, eng_b, "必须是两个独立引擎实例")
        self.assertEqual(first["metrics"]["selection_rank"], "random")
        self.assertEqual(first["metrics"]["selection_rank_requested"], "random")
        self.assertEqual(first["metrics"]["selection_random_seed"], 7)
        self.assertEqual(second["metrics"]["selection_random_seed"], 7)
        self.assertEqual(
            json.dumps(first["orders"], ensure_ascii=False),
            json.dumps(second["orders"], ensure_ascii=False),
            "同一个 seed 换一个 BacktestEngine 也必须逐字节复现")
        self.assertEqual(
            json.dumps(first["nav_curve"], ensure_ascii=False),
            json.dumps(second["nav_curve"], ensure_ascii=False))

    def test_seed_7_and_8_pick_different_codes_on_the_same_day(self):
        """三只同分/过线、top_n=1：排序不同 → 当天买入标的必须不同。

        键值可手工复核（`random.Random(f"{seed}:2026-01-05:{code}").random()`）：
        - seed 7：600519 0.861014 > 000858 0.845241 > 601318 0.190043
        - seed 8：000858 0.679347 > 600519 0.044041 > 601318 0.037065
        """
        picks = {}
        for seed in (7, 8):
            eng = self._engine(selection_rank="random",
                               selection_random_seed=seed, top_n=1)
            with self._patches(_score_map(SCORES)):
                eng._simulate_day("2026-01-05")
            picks[seed] = [b["code"] for b in eng.pending_buys]

        self.assertEqual(picks[7], ["600519"])
        self.assertEqual(picks[8], ["000858"])
        self.assertNotEqual(picks[7], picks[8],
                            "换种子必须换出不同的买入标的，否则对照组无效")

    def test_seed_zero_is_a_real_seed_not_off(self):
        """0 是合法种子：关闭时同分取 000858，种子 0 的随机键把 600519 排第一。"""
        eng = self._engine(selection_rank="random",
                           selection_random_seed=0, top_n=1)
        self.assertEqual(eng.selection_random_seed, 0)

        with self._patches(_score_map(SCORES)):
            eng._simulate_day("2026-01-05")

        self.assertEqual([b["code"] for b in eng.pending_buys], ["600519"])
        metrics = eng._build_result("done")["metrics"]
        self.assertEqual(metrics["selection_random_seed"], 0)
        self.assertIsNotNone(metrics["selection_random_seed"],
                             "0 不能被当成关闭（None）")


class ReverseRankTest(_RandomSelectionCase):
    """反向对照：过线候选按分数升序，取最低分；买入线仍是 0.60。"""

    def test_reverse_picks_lowest_score_above_buy_line(self):
        """0.61 / 0.75 / 0.90 三只全过线、top_n=1：reverse 必须选 0.61。"""
        eng = self._engine(selection_rank="reverse", top_n=1,
                           record_candidates=True)
        scores = {"600519": 0.61, "000858": 0.75, "601318": 0.90}

        with self._patches(_score_map(scores)):
            eng._simulate_day("2026-01-05")

        self.assertEqual([b["code"] for b in eng.pending_buys], ["600519"])
        self.assertEqual(eng.pending_buys[0]["score"], 0.61)
        row = eng._build_result("done")["metrics"]["candidate_days"][0]
        self.assertEqual(
            (row["passed"], row["top_score"], row["buyable"]), (3, 0.90, 1),
            "买入线仍按 0.60 判：三只都过线，passed/top_score 与排序无关")

    def test_reverse_cannot_admit_below_line_candidates(self):
        """0.59 不过线，即使 reverse 挑低分也不能把它放进来。"""
        eng = self._engine(selection_rank="reverse", top_n=1,
                           record_candidates=True)
        scores = {"600519": 0.90, "000858": 0.61, "601318": 0.59}

        with self._patches(_score_map(scores)):
            eng._simulate_day("2026-01-05")

        self.assertEqual([b["code"] for b in eng.pending_buys], ["000858"],
                         "reverse 只在过线候选里挑最低分，0.59 必须被挡住")
        row = eng._build_result("done")["metrics"]["candidate_days"][0]
        self.assertEqual((row["passed"], row["top_score"]), (2, 0.90))

    def test_reverse_ignores_seed(self):
        """rank=reverse 时给了 seed 也不做随机：与不带 seed 逐字节一致。"""
        _, with_seed = self._run(rank="reverse", seed=7)
        _, without_seed = self._run(rank="reverse")

        self.assertEqual(with_seed["metrics"]["selection_rank"], "reverse")
        self.assertEqual(with_seed["metrics"]["selection_rank_requested"],
                         "reverse")
        self.assertIsNone(with_seed["metrics"]["selection_random_seed"])
        self.assertIsNone(without_seed["metrics"]["selection_random_seed"])
        self.assertEqual(
            _canonical(_result_payload(with_seed)),
            _canonical(_result_payload(without_seed)))


class RandomRankReproductionTest(_RandomSelectionCase):
    """rank=random + seed 与旧行为一致；random 缺种子回退 score。"""

    def test_seed_7_matches_pre_change_output(self):
        _, result = self._run(seed=7, rank="random")

        self.assertEqual(result["metrics"]["selection_rank"], "random")
        self.assertEqual(result["metrics"]["selection_rank_requested"], "random")
        self.assertEqual(result["metrics"]["selection_random_seed"], 7)
        self.assertEqual(
            _canonical(_result_payload(result)),
            _canonical(GOLDEN_SEED7_PAYLOAD),
            "rank=random + seed=7 必须与改动前「只给 seed」的输出逐字节一致")

    def test_random_without_seed_falls_back_to_score(self):
        _, default = self._run()
        _, fallback = self._run(seed=None, rank="random")

        self.assertEqual(fallback["metrics"]["selection_rank"], "score",
                         "random 缺种子必须实际按 score 跑，不能悄悄随机")
        self.assertEqual(fallback["metrics"]["selection_rank_requested"],
                         "random", "请求值要保留，配置笔误才能事后看出来")
        self.assertIsNone(fallback["metrics"]["selection_random_seed"])
        self.assertEqual(
            _canonical(_result_payload(fallback)),
            _canonical(_result_payload(default)),
            "回退后的 orders/nav 必须与默认路径逐字节一致")
        self.assertEqual(
            [o["code"] for o in fallback["orders"] if o["action"] == "买入"],
            ["000858", "600519"])


class BuyLineTest(_RandomSelectionCase):
    """买入线仍用真实 score：随机只改排序，不能把不合格标的放进候选。"""

    def test_random_switch_cannot_admit_below_line_candidates(self):
        eng = self._engine(selection_rank="random", selection_random_seed=7,
                           record_candidates=True, top_n=1)
        scores = {"600519": 0.55, "000858": 0.30, "601318": 0.20}

        with self._patches(_score_map(scores)):
            eng._simulate_day("2026-01-05")

        self.assertEqual(eng.pending_buys, [], "0.55 不过 0.6 线，不能被随机选中")
        row = eng._build_result("done")["metrics"]["candidate_days"][0]
        self.assertEqual((row["passed"], row["buyable"]), (0, 0),
                         "passed 仍按真实分统计，随机不能制造候选")
        self.assertEqual(row["top_score"], 0.55,
                         "top_score 仍是真实最高分，与排序开关无关")


class UniverseOrderTest(_RandomSelectionCase):
    """universe 的输入顺序不影响排序结果（三种模式都必须是全序）。"""

    def test_reversed_universe_same_seed_identical_orders(self):
        _, first = self._run(
            rank="random", seed=7, top_n=2,
            universe=["600519", "000858", "601318"])
        _, second = self._run(
            rank="random", seed=7, top_n=2,
            universe=["601318", "000858", "600519"])

        self.assertGreater(len(first["orders"]), 0, "场景必须真的成交")
        self.assertEqual(
            json.dumps(first["orders"], ensure_ascii=False),
            json.dumps(second["orders"], ensure_ascii=False),
            "universe 反转后 orders（含顺序）必须逐字节一致")
        self.assertEqual(
            json.dumps(first["nav_curve"], ensure_ascii=False),
            json.dumps(second["nav_curve"], ensure_ascii=False))

    def test_reversed_universe_identical_in_all_three_modes(self):
        for rank, seed in (("score", None), ("reverse", None), ("random", 7)):
            with self.subTest(selection_rank=rank):
                _, first = self._run(
                    rank=rank, seed=seed, top_n=2,
                    universe=["600519", "000858", "601318"])
                _, second = self._run(
                    rank=rank, seed=seed, top_n=2,
                    universe=["601318", "000858", "600519"])

                self.assertGreater(len(first["orders"]), 0,
                                   "场景必须真的成交，否则比较没有意义")
                self.assertEqual(
                    _canonical(_result_payload(first)),
                    _canonical(_result_payload(second)),
                    f"{rank} 模式下 universe 反转不能改变 orders/nav")


class IllegalConfigTest(_RandomSelectionCase):
    """脏值不抛错：非法 seed 让 random 回退 score，非法 rank 一律 score。"""

    BAD_VALUES = ("abc", -1, 1.5, None, "", "7", "7x", 7.0,
                  float("nan"), float("inf"), True)

    def test_dirty_seed_with_random_rank_falls_back_to_score(self):
        for bad in self.BAD_VALUES:
            with self.subTest(selection_random_seed=bad):
                eng = self._engine(selection_rank="random",
                                   selection_random_seed=bad, top_n=1)
                self.assertIsNone(eng.selection_random_seed)
                self.assertEqual(eng.selection_rank, "score")
                self.assertEqual(eng.selection_rank_requested, "random")

                with self._patches(_score_map(SCORES)):
                    eng._simulate_day("2026-01-05")

                # 等价于关闭：同分按代码升序
                self.assertEqual([b["code"] for b in eng.pending_buys],
                                 ["000858"])
                metrics = eng._build_result("done")["metrics"]
                self.assertIsNone(metrics["selection_random_seed"])
                self.assertEqual(metrics["selection_rank"], "score")
                self.assertEqual(metrics["selection_rank_requested"], "random")

    def test_seed_is_ignored_unless_rank_is_random(self):
        for rank in ("score", "reverse"):
            with self.subTest(selection_rank=rank):
                eng = self._engine(selection_rank=rank,
                                   selection_random_seed=7)
                self.assertIsNone(eng.selection_random_seed)
                metrics = eng._build_result("error", "boom")["metrics"]
                self.assertIsNone(metrics["selection_random_seed"],
                                  "非 random 模式即使给了 seed 也不能有随机成分")


class RankParsingTest(_RandomSelectionCase):
    """rank 解析与回显：只认三个小写字面量（去首尾空白），requested 保留原始请求。"""

    def test_explicit_modes_echo_effective_and_requested(self):
        cases = [
            ({"selection_rank": "score"}, "score", "score", None),
            ({"selection_rank": "reverse"}, "reverse", "reverse", None),
            # 首尾空白会被去掉（大小写仍敏感）：手写配置带空格不算笔误。
            ({"selection_rank": " reverse "}, "reverse", "reverse", None),
            ({"selection_rank": "random", "selection_random_seed": 7},
             "random", "random", 7),
        ]
        for overrides, effective, requested, seed in cases:
            with self.subTest(**overrides):
                eng = self._engine(**overrides)
                self.assertEqual(eng.selection_rank, effective)
                self.assertEqual(eng.selection_rank_requested, requested)
                self.assertEqual(eng.selection_random_seed, seed)
                metrics = eng._build_result("error", "boom")["metrics"]
                self.assertEqual(metrics["selection_rank"], effective)
                self.assertEqual(metrics["selection_rank_requested"], requested)
                self.assertEqual(metrics["selection_random_seed"], seed)

    def test_illegal_rank_falls_back_to_score(self):
        """大小写不对、非字符串、None 一律 score；不抛错、不随机。"""
        cases = [
            ("REVERSE ", "REVERSE"),
            ("rev", "rev"),
            (123, "123"),
            (None, "score"),
            ("", "score"),
            ("Score", "Score"),
            (True, "True"),
            (7.0, "7.0"),
        ]
        for bad, requested in cases:
            with self.subTest(selection_rank=bad):
                eng = self._engine(selection_rank=bad,
                                   selection_random_seed=7, top_n=1)
                self.assertEqual(eng.selection_rank, "score")
                self.assertEqual(eng.selection_rank_requested, requested)
                self.assertIsNone(eng.selection_random_seed,
                                  "rank 不合法时不能退化成随机")

                with self._patches(_score_map(SCORES)):
                    eng._simulate_day("2026-01-05")

                self.assertEqual([b["code"] for b in eng.pending_buys],
                                 ["000858"])
                metrics = eng._build_result("done")["metrics"]
                self.assertEqual(metrics["selection_rank"], "score")
                self.assertEqual(metrics["selection_rank_requested"], requested)
                self.assertIsNone(metrics["selection_random_seed"])


class ErrorPathTest(_RandomSelectionCase):
    """status=error 时 metrics 也要回显 rank/requested/seed（前端按 key 读）。"""

    def test_error_result_echoes_rank_and_seed(self):
        on = self._engine(selection_rank="random", selection_random_seed=7)
        off = self._engine()
        fallback = self._engine(selection_rank="random")

        on_metrics = on._build_result("error", "boom")["metrics"]
        self.assertEqual(on_metrics["selection_rank"], "random")
        self.assertEqual(on_metrics["selection_rank_requested"], "random")
        self.assertEqual(on_metrics["selection_random_seed"], 7)

        off_metrics = off._build_result("error", "boom")["metrics"]
        self.assertEqual(off_metrics["selection_rank"], "score")
        self.assertEqual(off_metrics["selection_rank_requested"], "score")
        self.assertIsNone(off_metrics["selection_random_seed"])

        fallback_metrics = fallback._build_result("error", "boom")["metrics"]
        self.assertEqual(fallback_metrics["selection_rank"], "score")
        self.assertEqual(fallback_metrics["selection_rank_requested"], "random")
        self.assertIsNone(fallback_metrics["selection_random_seed"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
