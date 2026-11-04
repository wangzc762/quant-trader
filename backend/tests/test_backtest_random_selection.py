"""回测「随机选股」对照组：`selection_random_seed` 只换排序，不动买入线。

背景：主线按 `(-score, code)` 排序，取前 `min(top_n, 空余档位)` 只买入。
要回答「评分排序到底有没有信息量」，需要一个只改排序、其余全部相同的对照：
`selection_random_seed` 打开后，买入线判定仍用真实 score（该不该有候选、
`passed` 的只数都不变），但日内在**过线候选**里按随机键挑 —— 买入日、仓位、
退出规则、数据完全一致，两组收益的差就是排序贡献的那部分。

口径（与 `backend/engine/backtest.py` 一一对应）：
- 随机键 = `random.Random(f"{seed}:{date}:{code}").random()`，按降序、同键
  按 code 升序。每个候选一个独立 Random：不碰全局 random 状态，因此同一天
  同一池完全可复现（跨进程一致，Mersenne Twister 对固定种子的 `random()`
  序列是稳定的）；code 参与种子，同一只票在不同天/不同池得到不同键；键在
  排序前一次性算好，universe 的输入顺序不影响结果。
- 买入线（`score >= 0.6`）与 `record_candidates` 的 passed / top_score /
  buyable 口径一个字没改：随机只发生在「过线之后怎么排」，不可能把 0.55 的
  标的放进来。
- 关闭时走原来的 `scores.sort(key=lambda x: (-x[1], x[0]))`，orders /
  nav_curve 与改动前逐字节一致；metrics 里多一个
  `selection_random_seed: None`，用来区分「没开」和「开了但种子丢了」。
- 解析口径：缺失 / None / 非整数（含浮点 1.5）/ 负数 = 关闭，不抛错；
  0 是合法种子，与关闭严格区分。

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

# 三只同分且全部过线：关闭时按代码升序取 000858；随机模式下谁排第一
# 完全由 (seed, date, code) 的随机键决定。
SCORES = {"600519": 0.9, "000858": 0.9, "601318": 0.9}

DAYS = ("2026-01-05", "2026-01-06", "2026-01-07")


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

    def _run(self, *, seed=None, scores=None, universe=None, top_n=1,
             record_candidates=False, days=DAYS, close_price=10.0):
        """完整跑一个小场景：逐日决策/成交，最后按收盘价平仓。

        `seed=None` 时 config 里显式写 `selection_random_seed=None`（等价于
        关闭）；「键缺失」的场景由各用例直接 `_engine()` 构造。
        """
        eng = self._engine(
            selection_random_seed=seed,
            top_n=top_n,
            record_candidates=record_candidates,
            universe=list(universe or BASE_CFG["universe"]),
        )
        scores = dict(SCORES if scores is None else scores)
        with self._patches(_score_map(scores), close_price=close_price):
            for day in days:
                eng._simulate_day(day)
            eng._close_all_positions("2026-01-08")
        return eng, eng._build_result("done")


class DefaultOffTest(_RandomSelectionCase):
    """默认关闭：种子为 None、metrics 回显 None、orders/nav 两次逐字节相同。"""

    def test_missing_key_is_off(self):
        eng = self._engine()
        self.assertIsNone(eng.selection_random_seed)
        self.assertIsNone(
            eng._build_result("error", "boom")["metrics"]["selection_random_seed"])

    def test_explicit_none_is_off(self):
        eng = self._engine(selection_random_seed=None)
        self.assertIsNone(eng.selection_random_seed)

    def test_two_runs_are_byte_identical(self):
        _, first = self._run()
        _, second = self._run()

        self.assertIsNone(first["metrics"]["selection_random_seed"])
        self.assertEqual(
            json.dumps(first["orders"], ensure_ascii=False),
            json.dumps(second["orders"], ensure_ascii=False),
            "关闭时同一场景的 orders（含顺序）必须逐字节一致")
        self.assertEqual(
            json.dumps(first["nav_curve"], ensure_ascii=False),
            json.dumps(second["nav_curve"], ensure_ascii=False),
            "关闭时同一场景的 nav_curve 必须逐字节一致")
        # 关闭时确实还是按分数排序：三只同分 → 代码升序，先买 000858 再买 600519
        self.assertEqual(
            [o["code"] for o in first["orders"] if o["action"] == "买入"],
            ["000858", "600519"])


class SeedReproducibilityTest(_RandomSelectionCase):
    """同种子可复现（跨实例）；不同种子在同一天挑出不同标的。"""

    def test_same_seed_same_orders_and_nav_across_instances(self):
        eng_a, first = self._run(seed=7)
        eng_b, second = self._run(seed=7)

        self.assertIsNot(eng_a, eng_b, "必须是两个独立引擎实例")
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
            eng = self._engine(selection_random_seed=seed, top_n=1)
            with self._patches(_score_map(SCORES)):
                eng._simulate_day("2026-01-05")
            picks[seed] = [b["code"] for b in eng.pending_buys]

        self.assertEqual(picks[7], ["600519"])
        self.assertEqual(picks[8], ["000858"])
        self.assertNotEqual(picks[7], picks[8],
                            "换种子必须换出不同的买入标的，否则对照组无效")

    def test_seed_zero_is_a_real_seed_not_off(self):
        """0 是合法种子：关闭时同分取 000858，种子 0 的随机键把 600519 排第一。"""
        eng = self._engine(selection_random_seed=0, top_n=1)
        self.assertEqual(eng.selection_random_seed, 0)

        with self._patches(_score_map(SCORES)):
            eng._simulate_day("2026-01-05")

        self.assertEqual([b["code"] for b in eng.pending_buys], ["600519"])
        metrics = eng._build_result("done")["metrics"]
        self.assertEqual(metrics["selection_random_seed"], 0)
        self.assertIsNotNone(metrics["selection_random_seed"],
                             "0 不能被当成关闭（None）")


class BuyLineTest(_RandomSelectionCase):
    """买入线仍用真实 score：随机只改排序，不能把不合格标的放进候选。"""

    def test_random_switch_cannot_admit_below_line_candidates(self):
        eng = self._engine(selection_random_seed=7, record_candidates=True,
                           top_n=1)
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
    """universe 的输入顺序不影响随机排序结果（键由 code 派生，与遍历顺序无关）。"""

    def test_reversed_universe_same_seed_identical_orders(self):
        _, first = self._run(
            seed=7, top_n=2,
            universe=["600519", "000858", "601318"])
        _, second = self._run(
            seed=7, top_n=2,
            universe=["601318", "000858", "600519"])

        self.assertGreater(len(first["orders"]), 0, "场景必须真的成交")
        self.assertEqual(
            json.dumps(first["orders"], ensure_ascii=False),
            json.dumps(second["orders"], ensure_ascii=False),
            "universe 反转后 orders（含顺序）必须逐字节一致")
        self.assertEqual(
            json.dumps(first["nav_curve"], ensure_ascii=False),
            json.dumps(second["nav_curve"], ensure_ascii=False))


class IllegalConfigTest(_RandomSelectionCase):
    """脏值一律按关闭处理，不抛错（只认真正的非负 int）。"""

    BAD_VALUES = ("abc", -1, 1.5, None, "", "7", "7x", 7.0,
                  float("nan"), float("inf"), True)

    def test_dirty_values_are_off_and_do_not_raise(self):
        for bad in self.BAD_VALUES:
            with self.subTest(selection_random_seed=bad):
                eng = self._engine(selection_random_seed=bad, top_n=1)
                self.assertIsNone(eng.selection_random_seed)

                with self._patches(_score_map(SCORES)):
                    eng._simulate_day("2026-01-05")

                # 等价于关闭：同分按代码升序
                self.assertEqual([b["code"] for b in eng.pending_buys],
                                 ["000858"])
                metrics = eng._build_result("done")["metrics"]
                self.assertIsNone(metrics["selection_random_seed"])


class ErrorPathTest(_RandomSelectionCase):
    """status=error 时 metrics 也要回显种子（前端按 key 读，不能丢）。"""

    def test_error_result_echoes_seed(self):
        on = self._engine(selection_random_seed=7)
        off = self._engine()

        self.assertEqual(
            on._build_result("error", "boom")["metrics"]["selection_random_seed"], 7)
        self.assertIsNone(
            off._build_result("error", "boom")["metrics"]["selection_random_seed"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
