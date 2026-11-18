"""`selection_prefilter_top`：先用综合分粗筛前 K，再在 K 个里按 `selection_rank` 细排。

背景：`_rank_candidates` 一直是在**全池过线候选**上按一种口径排序。要验证
「在好票里挑低波动的」是否比「直接按波动率排全池」更好，就必须把两个口径拆成
两步：综合分 `(-score, code)` 先取前 K（粗筛），再在子集上跑 `selection_rank`
（细排）。

口径（与 `backend/engine/backtest.py` 一一对应）：

- 粗筛键 = `(-score, code)`，与 `"score"` 模式同一口径：同分按 code 升序，
  是全序，因此与 `scores` 的输入顺序无关；
- 粗筛只决定「谁能进细排」，细排只决定「子集内谁先谁后」。谁过线仍由买入线
  （`score >= 0.6`）决定：粗筛不会把 0.59 的票放进来，也不改 `score` 本身；
- `top_k` 为 None / `<= 0` / `>= len(scores)` 时完全不做粗筛，行为与不传该参数
  **逐字节一致**（空池与「K 大于候选数」都走原路径）；
- 配置解析：只有正整数生效（整值浮点 2.0 按 2 处理，与 `max_etf_picks` 同口径）；
  缺省 / None / 0 / 负数 = 不过滤且不警告；`"10"` / True / 1.5 / NaN / inf /
  其它类型 = 不过滤 + 只 warning 一次，不抛错；
- `metrics["selection_prefilter_top"]` **只在设置时落键**（默认关闭时键表与
  改动前逐字节一致，若干既有测试对精确键集断言），值为生效的 int。

全部打桩，不联网、不连库：写法与 `backend/tests/test_backtest_random_selection.py`
/ `test_backtest_lowvol_rank.py` 保持一致。类名统一 `PrefilterTop` 前缀
（`test_suite_integrity` 要求 TestCase 类名全仓库唯一）。
"""
from __future__ import annotations

import math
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

# 最小 universe：三只个股。止损/止盈放宽到 50%，保证「价格不动」时不会误触发
# 平仓，让候选/买入只取决于打桩的分数与排序。
BASE_CFG = {
    "start_date": "2026-01-05", "end_date": "2026-01-09",
    "initial_cash": 100_000, "top_n": 1,
    "universe": ["600519", "000858", "601318"],
    "risk_overrides": {
        "max_stocks": 5, "max_position_pct": 0.2,
        "stop_loss_pct": 0.5, "take_profit_pct": 0.5,
    },
}

DATE = "2026-01-05"


def _cands(*pairs):
    """`[(code, score, result), ...]`：result 只用来验证「结果对象不被改写」。"""
    return [(code, score, {"tag": code}) for code, score in pairs]


def _codes(ranked):
    return [code for code, _score, _result in ranked]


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


class PrefilterTopBase(unittest.TestCase):
    """统一打桩：全局配置、特征计算、基准 K 线库、数据版本快照。"""

    def setUp(self):
        for patcher in (
            mock.patch.object(bt, "get_config", return_value=APP_CONFIG),
            mock.patch("backend.config.get_config", return_value=APP_CONFIG),
            mock.patch.object(qs, "extract_features", return_value=None),
            # _calc_metrics → _benchmark_metrics 会读基准 K 线；返回 None 即
            # 「覆盖不足」，不联网、不连库。
            mock.patch("backend.engine.bar_store.load_bars", return_value=None),
            # _data_snapshot 会查 Mongo（_coll → get_db），直接短路成 None。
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
        stack.enter_context(mock.patch(
            "backend.engine.backtest.evaluate_symbol", side_effect=eval_fn))
        stack.enter_context(mock.patch.object(
            qs, "get_open_price", return_value=open_price))
        stack.enter_context(mock.patch.object(
            qs, "get_close_price", return_value=close_price))
        return stack


class PrefilterTopRankFunctionTest(unittest.TestCase):
    """`_rank_candidates(..., top_k=...)` 的纯函数级契约（不构造引擎）。"""

    SCORES = _cands(("600519", 0.61), ("000858", 0.75), ("601318", 0.90))
    VOLS = {"600519": 0.05, "000858": 0.01, "601318": 0.02}
    MOMENTUM = {"600519": 0.10, "000858": -0.05, "601318": 0.20}

    def test_none_matches_no_top_k_in_all_five_modes(self):
        """默认 None：五种模式的输出与不传 top_k 完全相等。"""
        for mode in bt._SELECTION_RANKS:
            with self.subTest(mode=mode):
                with mock.patch.object(
                        qs, "trailing_volatility",
                        side_effect=lambda code, d, n: self.VOLS[code]), \
                        mock.patch.object(
                            qs, "trailing_return",
                            side_effect=lambda code, d, n: self.MOMENTUM[code]):
                    baseline = bt._rank_candidates(
                        self.SCORES, mode, DATE, 7)
                    got = bt._rank_candidates(
                        self.SCORES, mode, DATE, 7, top_k=None)
                self.assertEqual(got, baseline)

    def test_off_values_are_byte_identical(self):
        """0 / 负数 / >= len / 非整数：完全不做粗筛，输出与不传一致。

        注意 `True` 是 int 的子类，必须按「不粗筛」处理 —— 它不能变成「取前 1
        个」（配置解析也把 True 判为脏值）。
        """
        baseline = bt._rank_candidates(self.SCORES, "score", DATE)
        for off in (0, -1, -99, len(self.SCORES), len(self.SCORES) + 3,
                    True, 1.5, float("nan"), float("inf"), "2"):
            with self.subTest(top_k=off):
                self.assertEqual(
                    bt._rank_candidates(self.SCORES, "score", DATE, top_k=off),
                    baseline)

    def test_top_two_score_mode_takes_top_two(self):
        ranked = bt._rank_candidates(self.SCORES, "score", DATE, top_k=2)
        self.assertEqual(_codes(ranked), ["601318", "000858"])
        self.assertEqual(
            ranked,
            sorted(self.SCORES, key=lambda x: (-x[1], x[0]))[:2],
            "top_k=2 + score = 全序排序的前两个")

    def test_top_two_reverse_mode_sorts_inside_subset(self):
        """先取综合分前两名（0.90 / 0.75），再在两者里按分数升序（低分在前）。

        不做粗筛时 reverse 会选中 0.61 的 600519 —— 这正是「粗筛改变的是
        谁进细排，不改变买入线」的直接证据。
        """
        ranked = bt._rank_candidates(self.SCORES, "reverse", DATE, top_k=2)
        self.assertEqual(_codes(ranked), ["000858", "601318"])
        self.assertEqual([s for _, s, _ in ranked], [0.75, 0.90])
        self.assertEqual(
            _codes(bt._rank_candidates(self.SCORES, "reverse", DATE)),
            ["600519", "000858", "601318"],
            "不粗筛时 reverse 仍取全池最低分 0.61")

    def test_top_two_lowvol_mode_only_sorts_subset(self):
        """lowvol 只在子集内排：只对前两名问波动率，第三名连问都不问。"""
        with mock.patch.object(
                qs, "trailing_volatility",
                side_effect=lambda code, d, n: self.VOLS[code]) as tv:
            ranked = bt._rank_candidates(self.SCORES, "lowvol", DATE, top_k=2)
            # 抓第一次调用的入参：粗筛之后才查波动率，第三名不该被问到。
            asked = [c.args[0] for c in tv.call_args_list]
            full_pool = bt._rank_candidates(self.SCORES, "lowvol", DATE)

        self.assertEqual(_codes(ranked), ["000858", "601318"],
                         "子集内按波动率升序：0.01 < 0.02")
        self.assertEqual(set(asked), {"601318", "000858"},
                         "粗筛发生在细排之前：0.90/0.75 之外的候选不该被查波动率")
        self.assertEqual(_codes(full_pool), ["000858", "601318", "600519"],
                         "不粗筛时 lowvol 仍按全池波动率排")

    def test_top_two_rel20_mode_only_sorts_subset(self):
        with mock.patch.object(
                qs, "trailing_return",
                side_effect=lambda code, d, n: self.MOMENTUM[code]) as tr:
            ranked = bt._rank_candidates(self.SCORES, "rel20", DATE, top_k=2)

        self.assertEqual(_codes(ranked), ["601318", "000858"],
                         "子集内按 20 日动量降序：0.20 > -0.05")
        self.assertEqual({c.args[0] for c in tr.call_args_list},
                         {"601318", "000858"})

    def test_top_k_at_or_above_len_is_identical(self):
        """K 等于/大于候选数：与原路径逐字节一致（含 result 对象）。"""
        for mode in bt._SELECTION_RANKS:
            with self.subTest(mode=mode):
                with mock.patch.object(
                        qs, "trailing_volatility",
                        side_effect=lambda code, d, n: self.VOLS[code]), \
                        mock.patch.object(
                            qs, "trailing_return",
                            side_effect=lambda code, d, n: self.MOMENTUM[code]):
                    baseline = bt._rank_candidates(
                        self.SCORES, mode, DATE, 7)
                    same = bt._rank_candidates(
                        self.SCORES, mode, DATE, 7, top_k=len(self.SCORES))
                    bigger = bt._rank_candidates(
                        self.SCORES, mode, DATE, 7,
                        top_k=len(self.SCORES) + 5)
                self.assertEqual(same, baseline)
                self.assertEqual(bigger, baseline)

    def test_ties_at_the_cut_break_by_code(self):
        """平票时按 code 升序取前 K：与输入顺序无关（全序性质）。"""
        tied = [("600519", 0.90), ("000858", 0.90), ("601318", 0.80)]
        for order in ((0, 1, 2), (2, 1, 0), (1, 2, 0), (2, 0, 1)):
            with self.subTest(order=order):
                scores = _cands(*[tied[i] for i in order])
                ranked = bt._rank_candidates(scores, "score", DATE, top_k=2)
                self.assertEqual(_codes(ranked), ["000858", "600519"],
                                 "同分按 code 升序：000858 先于 600519")

    def test_input_list_is_not_mutated(self):
        before = list(self.SCORES)
        bt._rank_candidates(self.SCORES, "score", DATE, top_k=2)
        self.assertEqual(self.SCORES, before, "粗筛/排序都不能原地改写入参")

    def test_empty_scores(self):
        for off in (None, 0, 1, 2):
            with self.subTest(top_k=off):
                self.assertEqual(
                    bt._rank_candidates([], "score", DATE, top_k=off), [])


class PrefilterTopConfigTest(PrefilterTopBase):
    """`__init__` 解析：只有正整数生效，脏值 warning 一次后按不过滤处理。"""

    def test_missing_and_explicit_none_are_off(self):
        self.assertIsNone(self._engine().selection_prefilter_top)
        self.assertIsNone(
            self._engine(selection_prefilter_top=None).selection_prefilter_top)

    def test_zero_and_negative_are_off_without_warning(self):
        """0 / 负数 = 显式关掉，不刷警告（它们不是笔误）。"""
        for off in (0, -1, -10):
            with self.subTest(selection_prefilter_top=off):
                with self.assertNoLogs(bt.logger, level="WARNING"):
                    eng = self._engine(selection_prefilter_top=off)
                self.assertIsNone(eng.selection_prefilter_top)

    def test_positive_int_enables(self):
        for k in (1, 2, 10):
            with self.subTest(selection_prefilter_top=k):
                eng = self._engine(selection_prefilter_top=k)
                self.assertEqual(eng.selection_prefilter_top, k)
                self.assertIsInstance(eng.selection_prefilter_top, int)

    def test_integral_float_is_accepted(self):
        """2.0 的值本身是整数，按 2 处理（与 max_etf_picks 同口径）。"""
        eng = self._engine(selection_prefilter_top=2.0)
        self.assertEqual(eng.selection_prefilter_top, 2)
        self.assertIsInstance(eng.selection_prefilter_top, int)

    def test_dirty_values_are_off_with_exactly_one_warning(self):
        for bad in ("10", "2", True, False, 1.5, 2.5,
                    float("nan"), float("inf"), [2], {"k": 2}):
            with self.subTest(selection_prefilter_top=bad):
                with self.assertLogs(bt.logger, level="WARNING") as cm:
                    eng = self._engine(selection_prefilter_top=bad)
                self.assertIsNone(eng.selection_prefilter_top,
                                  f"{bad!r} 必须按不过滤处理，不能抛错")
                self.assertEqual(len(cm.output), 1,
                                 f"{bad!r} 只该 warning 一次：{cm.output}")
                self.assertIn("selection_prefilter_top", cm.output[0])

    def test_dirty_value_does_not_break_ranking(self):
        """脏配置 → 不过滤：`_rank_candidates` 输出与不传 top_k 完全相等。"""
        with self.assertLogs(bt.logger, level="WARNING"):
            eng = self._engine(selection_prefilter_top="10")
        scores = _cands(("600519", 0.61), ("000858", 0.75), ("601318", 0.90))
        self.assertEqual(
            bt._rank_candidates(scores, "score", DATE,
                                top_k=eng.selection_prefilter_top),
            bt._rank_candidates(scores, "score", DATE))


class PrefilterTopMetricsTest(PrefilterTopBase):
    """`metrics` 只在设置时落键：未设置时键表与改动前逐字节一致。"""

    def test_key_absent_by_default_on_both_paths(self):
        eng = self._engine()
        for status in ("error", "done"):
            with self.subTest(status=status):
                metrics = eng._build_result(status)["metrics"]
                self.assertNotIn("selection_prefilter_top", metrics)

    def test_key_present_only_when_set_on_both_paths(self):
        default = self._engine()
        on = self._engine(selection_prefilter_top=2)

        for status in ("error", "done"):
            with self.subTest(status=status):
                off_metrics = default._build_result(status)["metrics"]
                on_metrics = on._build_result(status)["metrics"]
                self.assertEqual(on_metrics["selection_prefilter_top"], 2)
                self.assertIsInstance(
                    on_metrics["selection_prefilter_top"], int,
                    "落进 metrics 的必须是 int，不是 2.0")
                self.assertEqual(
                    set(on_metrics) - set(off_metrics),
                    {"selection_prefilter_top"},
                    "设置后只能多这一个键")
                self.assertEqual(set(off_metrics) - set(on_metrics), set(),
                                 "未设置时键表不能少任何键")


class PrefilterTopWiringTest(PrefilterTopBase):
    """两个真实调用点（选股 / 补位）都要透传 `top_k`。"""

    def test_selection_call_site_applies_prefilter(self):
        """reverse + top_k=2：子集 {0.90, 0.75} 里挑低分 → 000858。

        不粗筛时 reverse 会买 0.61 的 600519；这条用例证明选股调用点真的把
        配置透传进了 `_rank_candidates`。
        """
        scores = {"600519": 0.61, "000858": 0.75, "601318": 0.90}
        eng = self._engine(selection_rank="reverse",
                           selection_prefilter_top=2, top_n=1)
        with self._patches(_score_map(scores)):
            eng._simulate_day(DATE)

        self.assertEqual([b["code"] for b in eng.pending_buys], ["000858"])
        self.assertEqual(eng.pending_buys[0]["score"], 0.75)

    def test_selection_call_site_off_is_unchanged(self):
        """top_k >= 候选数（3）：选股结果与不配置完全一致。"""
        scores = {"600519": 0.61, "000858": 0.75, "601318": 0.90}
        picks = {}
        for top in (None, 5):
            eng = self._engine(selection_rank="reverse",
                               selection_prefilter_top=top, top_n=1)
            with self._patches(_score_map(scores)):
                eng._simulate_day(DATE)
            picks[top] = [b["code"] for b in eng.pending_buys]
        self.assertEqual(picks[5], picks[None])
        self.assertEqual(picks[None], ["600519"])

    def test_topup_call_site_applies_prefilter(self):
        """补位池共用同一粗筛：K=2 时最多只补 2 只，K 关闭时补满 need=3。"""
        pool = _cands(("600519", 0.55), ("000858", 0.50), ("601318", 0.45))
        picked = {}
        for top in (2, None):
            eng = self._engine(selection_prefilter_top=top,
                               risk_overrides={"target_invested": 0.5})
            self.assertEqual(eng.target_invested, 0.5)
            topped = eng._topup_picks([], pool, DATE, 0, None, None)
            picked[top] = _codes(topped)
            self.assertEqual(eng.topup_buys, len(topped))
        self.assertEqual(picked[2], ["600519", "000858"])
        self.assertEqual(picked[None], ["600519", "000858", "601318"],
                         "不粗筛时按分数补满 need=3")

    def test_done_metrics_carries_prefilter_after_real_run(self):
        """跑完一天后 done 路径的 metrics 也要带 int 值。"""
        eng = self._engine(selection_prefilter_top=2)
        with self._patches(_score_map(
                {"600519": 0.61, "000858": 0.75, "601318": 0.90})):
            eng._simulate_day(DATE)
        metrics = eng._build_result("done")["metrics"]
        self.assertEqual(metrics["selection_prefilter_top"], 2)
        self.assertIsInstance(metrics["selection_prefilter_top"], int)


if __name__ == "__main__":
    unittest.main(verbosity=2)
