"""同类资产配额 `max_etf_picks`：每个交易日买入后，持仓里的 ETF 只数不超过 K。

背景：2026 年回测里 mixed 池 23 笔交易有 18 笔是 ETF，五个仓位可以全押在相关
性极高的宽基 ETF 上；同一份数据快照下「只做个股」+0.94%、「mixed」−26.34%。
需要一个显式开关把「仓位集中在 ETF」单独拎出来验证，而不是靠事后翻持仓。

口径（与 `backend/engine/backtest.py` 一一对应）：
- 缺省 / None / 0 / 负数 / 脏值（bool、非数字字符串、NaN、inf、其它类型）=
  不限，`max_etf_picks` 记 None；正整数 K 生效。整值浮点 2.0 按 2 处理（值本身
  是整数，不存在 int(1.5) 那种静默截断），2.5 按脏值关掉，不四舍五入。
- 生效时：止损/止盈/买价/买入线 0.60 一个字没动，只改「过线之后怎么取前
  `min(top_n, slots)` 只」。按排名从高到低扫，某只 ETF 会让「已持有 ETF +
  本次已选 ETF」超过 K 就跳过它、继续看下一只候选 —— 名额因此可能落到排名
  更低的个股上，直到取满或候选耗尽。
- 「已持有」= 决策时点 `self.positions` 里的 ETF 只数，含已排队明日开盘卖出、
  但还没成交的仓位（卖出若取不到开盘价会顺延，提前放行会在成交结果上突破
  上限）。这是保守口径，宁可少配一天。
- 不限时走与改动前完全相同的代码路径：`picks = scores[:limit]`，一次
  `is_etf_code` 都不调用（`test_unlimited_path_never_calls_etf_lookup` 用会
  抛错的 patch 守住），orders/nav/metrics 与金标逐字节一致。
- metrics 无条件回显两个键（error 路径也有）：`max_etf_picks` = 生效值（None
  或 int）；`max_etf_picks_requested` = 原始请求去首尾空白后的字符串（缺失 /
  None / 空串为 None，非字符串用 str() 回显，"True"/"nan"/"2.5" 配错可见）。

全部打桩，不联网、不连库：写法与 `backend/tests/test_backtest_random_selection.py`
保持一致。
"""
from __future__ import annotations

import json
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

# 止损/止盈放宽到 50%：价格不动时不会误触发平仓，买卖只取决于打桩的分数与配额。
BASE_CFG = {
    "start_date": "2026-01-05", "end_date": "2026-01-09",
    "initial_cash": 100_000, "top_n": 2,
    "universe": ["510300", "600519"],
    "risk_overrides": {
        "max_stocks": 5, "max_position_pct": 0.2,
        "stop_loss_pct": 0.5, "take_profit_pct": 0.5,
    },
}

# 「没写这个键」的哨兵：None 是「显式写了 null」，两者都要覆盖。
_MISSING = object()

DAYS = ("2026-01-05", "2026-01-06", "2026-01-07")
CLOSE_DATE = "2026-01-08"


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


def _canonical(payload) -> str:
    """逐字节比较用：紧凑分隔符，键序保持 dict 的插入顺序。"""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


# ── 金标：改动前（没有配额这版）的真实输出，冻结在这里 ──────────────────
# 场景：universe = 一 ETF + 一个股、同分 0.9、top_n=1、价 10、1 万本金。
#   01-05 收盘决策 → 01-06 开盘买 510300（同分按 code 升序）；
#   01-06 收盘再选 600519 → 01-07 开盘买 1900 股；
#   01-08 收盘全部平仓（510300 是 ETF，印花税 0；600519 印花税 19.0）。
# 手工核算（与下面字面量一致）：2000 股 = 100000*0.2/10 取整手；第 2 笔按
# 99994 的总资产算出 1900 股。配额逻辑不得改动其中任何一个字节。
GOLDEN_UNIVERSE = ["510300", "600519"]
GOLDEN_SCORES = {"510300": 0.9, "600519": 0.9}

GOLDEN_ORDERS = [
    {"date": "2026-01-06", "code": "510300", "action": "买入",
     "price": 10.0, "quantity": 2000, "amount": 20000.0,
     "commission": 6.0, "stamp_duty": 0, "score": 0.9},
    {"date": "2026-01-07", "code": "600519", "action": "买入",
     "price": 10.0, "quantity": 1900, "amount": 19000.0,
     "commission": 5.7, "stamp_duty": 0, "score": 0.9},
    {"date": "2026-01-08", "code": "510300", "action": "卖出",
     "price": 10.0, "quantity": 2000, "amount": 20000.0,
     "commission": 6.0, "stamp_duty": 0.0, "reason": "回测结束平仓",
     "pnl": -6.0, "hold_days": 2},
    {"date": "2026-01-08", "code": "600519", "action": "卖出",
     "price": 10.0, "quantity": 1900, "amount": 19000.0,
     "commission": 5.7, "stamp_duty": 19.0, "reason": "回测结束平仓",
     "pnl": -24.7, "hold_days": 1},
]

GOLDEN_NAV_CURVE = [
    {"date": "2026-01-05", "nav": 1.0, "total_assets": 100000,
     "daily_return": 0.0, "cash": 100000, "position_count": 0},
    {"date": "2026-01-06", "nav": 0.99994, "total_assets": 99994.0,
     "daily_return": -6e-05, "cash": 79994.0, "position_count": 1},
    {"date": "2026-01-07", "nav": 0.999883, "total_assets": 99988.3,
     "daily_return": -5.7e-05, "cash": 60988.3, "position_count": 2},
]

# 改动前 `_calc_metrics()` 的 16 个键 + 4 个旁路键 + 3 个排序键；配额的两个
# 键是新增的，单独拼在后面（引擎就是这么 append 的，键序也一起验）。
GOLDEN_METRICS = {
    "total_return": -0.01, "annual_return": -0.01, "max_drawdown": 0.01,
    "sharpe": -18.312, "win_rate": 0.0, "profit_factor": 0.0,
    "total_trades": 2, "breakeven_trades": 0, "total_days": 3,
    "final_assets": 99988.3, "avg_hold_days": 1.5,
    "benchmark_symbol": "IDX000300", "benchmark_return": None,
    "excess_return": None, "benchmark_window": None, "benchmark_note": None,
    "skipped_no_data": 0, "skipped_no_price": 0,
    "exit_reasons": {"回测结束平仓": 2},
    "data_snapshot": None,
    "selection_random_seed": None,
    "selection_rank": "score",
    "selection_rank_requested": "score",
}


def _golden_metrics(cap=None, requested=None) -> dict:
    """金标 metrics + 两个新增键（顺序 = 引擎里的 append 顺序）。"""
    metrics = dict(GOLDEN_METRICS)
    metrics["max_etf_picks"] = cap
    metrics["max_etf_picks_requested"] = requested
    return metrics


class _AssetCapCase(unittest.TestCase):
    """统一打桩：全局配置、extract_features、基准 K 线库、数据版本快照。"""

    def setUp(self):
        for patcher in (
            mock.patch.object(bt, "get_config", return_value=APP_CONFIG),
            mock.patch("backend.config.get_config", return_value=APP_CONFIG),
            mock.patch.object(qs, "extract_features", return_value=None),
            # _calc_metrics → _benchmark_metrics 会读基准 K 线；返回 None 即
            # 「覆盖不足」，不联网、不连库，也不影响本文件断言的键。
            mock.patch("backend.engine.bar_store.load_bars", return_value=None),
            # _data_snapshot 会查 Mongo（_coll → get_db），测试进程一次库都不碰。
            mock.patch.object(bt.BacktestEngine, "_data_snapshot",
                              return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _engine(self, **overrides):
        """cap=_MISSING 时不写这个键（覆盖「缺省」）。"""
        cap = overrides.pop("cap", _MISSING)
        cfg = _cfg(**overrides)
        if cap is not _MISSING:
            cfg["max_etf_picks"] = cap
        return bt.BacktestEngine(cfg)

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

    def _run(self, *, cap=_MISSING, scores, universe=None, top_n=None,
             days=DAYS, close_all=True, open_price=10.0, close_price=10.0):
        """完整跑一个小场景：逐日决策/成交，默认最后按收盘价平仓。"""
        overrides = {"universe": list(universe or BASE_CFG["universe"])}
        if top_n is not None:
            overrides["top_n"] = top_n
        eng = self._engine(cap=cap, **overrides)
        with self._patches(_score_map(dict(scores)), open_price=open_price,
                           close_price=close_price):
            for day in days:
                eng._simulate_day(day)
            if close_all:
                eng._close_all_positions(CLOSE_DATE)
        return eng, eng._build_result("done")


class ParsingTest(_AssetCapCase):
    """⑥ 解析口径 + metrics 回显（生效值 / 原始请求），error 路径也有。"""

    def test_effective_and_requested_values(self):
        cases = [
            # (请求值, 生效值, requested 回显)
            (_MISSING, None, None),        # 缺省
            (None, None, None),
            ("", None, None),
            ("   ", None, None),
            (0, None, "0"),
            (-3, None, "-3"),
            (True, None, "True"),
            (False, None, "False"),
            ("abc", None, "abc"),
            ("0", None, "0"),
            (float("nan"), None, "nan"),
            (float("inf"), None, "inf"),
            (float("-inf"), None, "-inf"),
            (2.5, None, "2.5"),
            ([], None, "[]"),
            (2, 2, "2"),                   # 正整数生效
            (" 2 ", 2, "2"),               # 字符串去空白后生效
            (2.0, 2, "2.0"),               # 整值浮点按整数
            (5, 5, "5"),
        ]
        for raw, effective, requested in cases:
            with self.subTest(raw=raw):
                eng = self._engine(cap=raw)
                self.assertEqual(eng.max_etf_picks, effective)
                self.assertEqual(eng.max_etf_picks_requested, requested)

                metrics = eng._build_result("error", "boom")["metrics"]
                self.assertEqual(metrics["max_etf_picks"], effective)
                self.assertEqual(metrics["max_etf_picks_requested"], requested)
                # 与 selection_rank 同处：紧跟在 selection_rank_requested 之后
                self.assertEqual(
                    list(metrics)[-3:],
                    ["selection_rank_requested", "max_etf_picks",
                     "max_etf_picks_requested"])


class UnlimitedDefaultTest(_AssetCapCase):
    """① 不限（缺省 / 0 / 负 / 脏值）与金标逐字节一致。"""

    def test_unlimited_variants_match_golden_bytes(self):
        cases = [
            (_MISSING, None), (None, None), (0, "0"), (-1, "-1"),
            (-99, "-99"), (True, "True"), ("abc", "abc"),
            ("", None), (float("nan"), "nan"), (float("inf"), "inf"),
            (2.5, "2.5"),
        ]
        for raw, requested in cases:
            with self.subTest(raw=raw):
                eng, result = self._run(
                    cap=raw, scores=GOLDEN_SCORES, universe=GOLDEN_UNIVERSE,
                    top_n=1)
                self.assertIsNone(eng.max_etf_picks)
                self.assertEqual(_canonical(result["orders"]),
                                 _canonical(GOLDEN_ORDERS))
                self.assertEqual(_canonical(result["nav_curve"]),
                                 _canonical(GOLDEN_NAV_CURVE))
                self.assertEqual(
                    _canonical(result["metrics"]),
                    _canonical(_golden_metrics(None, requested)))

    def test_unlimited_path_never_calls_etf_lookup(self):
        """不限必须走改动前那条切片路径：连 is_etf_code 都不该被调用。"""
        boom = AssertionError("不限时不该调用 is_etf_code（应走 picks = scores[:limit]）")
        with mock.patch("backend.engine.backtest.is_etf_code", side_effect=boom):
            eng, result = self._run(
                cap=_MISSING, scores=GOLDEN_SCORES, universe=GOLDEN_UNIVERSE,
                top_n=1)
        self.assertIsNone(eng.max_etf_picks)
        self.assertEqual(_canonical(result["orders"]), _canonical(GOLDEN_ORDERS))

    def test_explicit_none_and_zero_are_byte_identical_to_each_other(self):
        _, absent = self._run(cap=_MISSING, scores=GOLDEN_SCORES,
                              universe=GOLDEN_UNIVERSE, top_n=1)
        _, zero = self._run(cap=0, scores=GOLDEN_SCORES,
                            universe=GOLDEN_UNIVERSE, top_n=1)
        self.assertEqual(_canonical(absent["orders"]), _canonical(zero["orders"]))
        self.assertEqual(_canonical(absent["nav_curve"]),
                         _canonical(zero["nav_curve"]))


class SkipEtfTest(_AssetCapCase):
    """② K=1，两只 ETF 排在两个个股前面 → 只买 1 只 ETF，名额给个股。"""

    UNIVERSE = ["510300", "159915", "600519", "000858"]
    SCORES = {"510300": 0.95, "159915": 0.90, "600519": 0.85, "000858": 0.80}

    def test_first_etf_taken_second_skipped_quota_goes_to_stock(self):
        eng, _ = self._run(cap=1, scores=self.SCORES, universe=self.UNIVERSE,
                           top_n=2, days=("2026-01-05",), close_all=False)
        self.assertEqual([b["code"] for b in eng.pending_buys],
                         ["510300", "600519"],
                         "第二名 159915 是 ETF 应被跳过，名额落到排名第 3 的个股")

    def test_without_cap_both_etfs_are_bought(self):
        """对照：同一场景不限时买的是两只 ETF —— 断言确实对配额敏感。"""
        eng, _ = self._run(cap=None, scores=self.SCORES,
                           universe=self.UNIVERSE, top_n=2,
                           days=("2026-01-05",), close_all=False)
        self.assertEqual([b["code"] for b in eng.pending_buys],
                         ["510300", "159915"])

    def test_orders_contain_one_etf_and_one_stock(self):
        eng, result = self._run(cap=1, scores=self.SCORES,
                                universe=self.UNIVERSE, top_n=2,
                                days=("2026-01-05", "2026-01-06"),
                                close_all=False)
        buys = [o["code"] for o in result["orders"] if o["action"] == "买入"]
        self.assertEqual(buys, ["510300", "600519"])
        self.assertNotIn("159915", buys)
        self.assertAlmostEqual(eng.cash, 60988.3, places=4)


class HeldEtfTest(_AssetCapCase):
    """③ K=1 且已持有 1 只 ETF → 当日不再买 ETF，但仍可买个股。"""

    UNIVERSE = ["510300", "159915", "600519", "000858"]
    SCORES = {"510300": 0.95, "159915": 0.90, "600519": 0.85, "000858": 0.80}

    def test_held_etf_blocks_new_etf_but_not_stock(self):
        eng, result = self._run(
            cap=1, scores=self.SCORES, universe=self.UNIVERSE, top_n=2,
            days=("2026-01-05", "2026-01-06", "2026-01-07"))
        buys = [o["code"] for o in result["orders"] if o["action"] == "买入"]
        self.assertEqual(buys, ["510300", "600519", "000858"],
                         "01-06 已持有 510300：159915 被跳过，个股 000858 照买")
        self.assertNotIn("159915", buys)

    def test_day_two_pending_buys_skip_etf_only(self):
        eng, _ = self._run(cap=1, scores=self.SCORES, universe=self.UNIVERSE,
                           top_n=2, days=("2026-01-05", "2026-01-06"),
                           close_all=False)
        self.assertEqual([c for c in eng.positions], ["510300", "600519"])
        self.assertEqual([b["code"] for b in eng.pending_buys], ["000858"])

    def test_without_cap_day_one_takes_both_etfs(self):
        """对照：不限时 01-05 就把两只 ETF 选完，01-06 已无 ETF 可买。"""
        eng, _ = self._run(cap=None, scores=self.SCORES,
                           universe=self.UNIVERSE, top_n=2,
                           days=("2026-01-05", "2026-01-06"), close_all=False)
        self.assertEqual([c for c in eng.positions], ["510300", "159915"])
        self.assertEqual([b["code"] for b in eng.pending_buys],
                         ["600519", "000858"])

    def test_etf_pending_sell_still_counts_against_cap(self):
        """保守口径：已排队「明日开盘卖出」但还没成交的 ETF 仍占配额。

        卖出遇到取不到开盘价会顺延，此时若提前放行，成交结果就会突破上限。
        """
        eng, _ = self._run(
            cap=1, scores={"510300": 0.95, "159915": 0.90, "600519": 0.90},
            universe=["510300", "159915", "600519"], top_n=1,
            days=("2026-01-05", "2026-01-06"), close_all=False,
            close_price=4.0)
        self.assertEqual([s["code"] for s in eng.pending_sells], ["510300"])
        self.assertTrue(eng.pending_sells[0]["reason"].startswith("止损"))
        self.assertIn("510300", eng.positions, "止损单还没成交，仓位仍在")
        self.assertEqual([b["code"] for b in eng.pending_buys], ["600519"])

    def test_without_cap_pending_sell_frees_nothing_but_etf_is_picked(self):
        eng, _ = self._run(
            cap=None, scores={"510300": 0.95, "159915": 0.90, "600519": 0.90},
            universe=["510300", "159915", "600519"], top_n=1,
            days=("2026-01-05", "2026-01-06"), close_all=False,
            close_price=4.0)
        self.assertEqual([b["code"] for b in eng.pending_buys], ["159915"])


class CandidateExhaustionTest(_AssetCapCase):
    """④ K=2、当日候选只有 3 只 ETF、slots=5 → 只买 2 只。"""

    UNIVERSE = ["510300", "159915", "512880"]
    SCORES = {"510300": 0.95, "159915": 0.90, "512880": 0.80}

    def test_only_two_etfs_even_with_five_slots(self):
        eng, _ = self._run(cap=2, scores=self.SCORES, universe=self.UNIVERSE,
                           top_n=5, days=("2026-01-05",), close_all=False)
        self.assertEqual([b["code"] for b in eng.pending_buys],
                         ["510300", "159915"])

    def test_without_cap_all_three_are_taken(self):
        eng, _ = self._run(cap=None, scores=self.SCORES,
                           universe=self.UNIVERSE, top_n=5,
                           days=("2026-01-05",), close_all=False)
        self.assertEqual([b["code"] for b in eng.pending_buys],
                         ["510300", "159915", "512880"])


class CapAboveCandidatesTest(_AssetCapCase):
    """⑤ cap 大于候选数 → 与不限一致（逐字节）。"""

    UNIVERSE = ["510300", "159915", "600519", "000858"]
    SCORES = {"510300": 0.95, "159915": 0.90, "600519": 0.85, "000858": 0.80}

    def test_cap_larger_than_candidates_equals_unlimited(self):
        eng_capped, capped = self._run(cap=10, scores=self.SCORES,
                                       universe=self.UNIVERSE, top_n=3)
        eng_free, free = self._run(cap=None, scores=self.SCORES,
                                   universe=self.UNIVERSE, top_n=3)
        self.assertEqual(eng_capped.max_etf_picks, 10)
        self.assertEqual(_canonical(capped["orders"]), _canonical(free["orders"]))
        self.assertEqual(_canonical(capped["nav_curve"]),
                         _canonical(free["nav_curve"]))
        # metrics 只有配额回显不同，其余逐字节一致
        capped_metrics = dict(capped["metrics"])
        capped_metrics.pop("max_etf_picks")
        capped_metrics.pop("max_etf_picks_requested")
        free_metrics = dict(free["metrics"])
        free_metrics.pop("max_etf_picks")
        free_metrics.pop("max_etf_picks_requested")
        self.assertEqual(_canonical(capped_metrics), _canonical(free_metrics))


class TieBreakTest(_AssetCapCase):
    """⑦ 同分仍按 code 升序；cap 跳过 ETF 后继续按这个全序往下看。"""

    UNIVERSE = ["510300", "159915", "600519", "000858"]
    SCORES = {"510300": 0.90, "159915": 0.90, "600519": 0.85,
              "000858": 0.85}

    def test_ties_still_resolve_by_code_ascending(self):
        # 0.9 组按 code 升序 = 159915, 510300；0.85 组 = 000858, 600519。
        eng, _ = self._run(cap=1, scores=self.SCORES, universe=self.UNIVERSE,
                           top_n=2, days=("2026-01-05",), close_all=False)
        self.assertEqual([b["code"] for b in eng.pending_buys],
                         ["159915", "000858"],
                         "先取同分里 code 最小的 ETF，再跳过 510300，"
                         "名额落到 0.85 组里 code 更小的 000858")

    def test_without_cap_ties_are_unchanged(self):
        eng, _ = self._run(cap=None, scores=self.SCORES,
                           universe=self.UNIVERSE, top_n=2,
                           days=("2026-01-05",), close_all=False)
        self.assertEqual([b["code"] for b in eng.pending_buys],
                         ["159915", "510300"])


if __name__ == "__main__":
    unittest.main()
