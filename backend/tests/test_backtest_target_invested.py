"""目标仓位补位通道（`risk_overrides.target_invested` / `topup_gap`）。

背景：止损/止盈清仓后，当天候选**全部**低于 0.60 买入线时 picks 为空，现金就躺
在那里不动 —— 实测仓位长期只有 61%~70%。这条通道在「仓位低于目标 + 还有空槽」
时，从「低于买入线但够得着 floor」的候选里补几只进场。

钉死的契约：
  - `target_invested` 复用 `_parse_fraction`：缺省 / None / 0 / 1.0 / >1 / bool /
    非数值 = 关闭（None）+ warning；`topup_gap` 缺省 0.10，非法值 warning 后回落
    0.10，它定义 `floor = max(0, buy_score_threshold - topup_gap)`；
  - 补位池取 `floor <= score < buy_score_threshold`，score 是 `compose_score`
    之后的**原始分**（不是 0.5 占位分），排序共用 `_rank_candidates`；
  - `need = min(slots, max(1, ceil(gap / unit)))`，`slots = max_stocks - occupied -
    len(picks)`：大盘闸门拦短 picks 之后不会超发（top_n 不约束补位）；
  - 补位标的一样过 `max_etf_picks` / `max_sector_etf` / `skip_unaffordable`，
    超限跳过并继续看下一名；已持有的 ETF/行业 ETF 先占配额；
  - 关闭时整段不执行：不收集 below_threshold、不排序、metrics 不多一个键。

全部打桩（价格、评分、特征抽取、日线读取），不连 Mongo、不联网。
"""
from __future__ import annotations

import unittest
from contextlib import ExitStack
from unittest import mock

from backend.engine import backtest as bt
from backend.engine import qbot_strategies as qs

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

BASE_CFG = {
    "start_date": "2026-01-05", "end_date": "2026-01-09",
    "initial_cash": 100_000, "top_n": 1,
    "universe": ["600001"],
    "market_regime": False,
    "risk_overrides": {
        "max_stocks": 5, "max_position_pct": 0.2,
        "stop_loss_pct": 0.08, "take_profit_pct": 0.2,
    },
}

# 预占配额的持仓：510500 是宽基 ETF（只占 max_etf_picks），512880 是行业 ETF
# （占 max_sector_etf）。两者都按 10 元成交，与打桩价格一致。
ETF_HELD = "510500"
SECTOR_HELD = "512880"


def _cfg(universe=None, top_n=1, max_etf_picks=None, selection_rank=None,
         market_regime=False, **risk) -> dict:
    """BASE_CFG + risk_overrides 覆盖；risk 里的键全部落进 risk_overrides。"""
    cfg = dict(BASE_CFG)
    cfg["universe"] = list(universe if universe is not None else BASE_CFG["universe"])
    cfg["top_n"] = top_n
    cfg["market_regime"] = market_regime
    if max_etf_picks is not None:
        cfg["max_etf_picks"] = max_etf_picks
    if selection_rank is not None:
        cfg["selection_rank"] = selection_rank
    overrides = dict(BASE_CFG["risk_overrides"])
    overrides.update(risk)
    cfg["risk_overrides"] = overrides
    return cfg


class _TopupEngineCase(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch.object(bt, "get_config", return_value=APP_CONFIG),
            mock.patch("backend.config.get_config", return_value=APP_CONFIG),
            # 引擎初始化/结果落盘会查 Mongo 记数据快照；测试进程一次库都不碰。
            mock.patch.object(bt.BacktestEngine, "_data_snapshot",
                              return_value=None),
            # 成交后抽技术特征喂 Umpire；本机没库，抽特征会卡在 Mongo 超时。
            mock.patch("backend.engine.qbot_strategies.extract_features",
                       return_value=None),
            mock.patch("backend.engine.bar_store.load_bars", return_value=None),
            mock.patch("backend.engine.bar_store._coll", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _engine(self, **cfg_kwargs):
        return bt.BacktestEngine(_cfg(**cfg_kwargs))

    def _patches(self, scores, prices=None, sector_codes=()):
        """钉死评分（按 code）、价格（按 code，默认 10 元）与行业 ETF 分类。"""
        stack = ExitStack()

        def fake_eval(code, instrument_type=None, *, as_of_date=None):
            return {"score": scores.get(code, 0.4), "signals": [],
                    "evaluable": True}

        stack.enter_context(mock.patch.object(
            bt, "evaluate_symbol", side_effect=fake_eval))
        by_code = dict(prices or {})

        def close_of(code, date_str):
            return by_code.get(code, 10.0)

        for name in ("get_open_price", "get_close_price"):
            stack.enter_context(mock.patch.object(
                qs, name, side_effect=close_of))
        # 行业分类默认「都不是」：分类器来自 screener（带库依赖），这里只需要
        # 一个确定的布尔，把「是不是行业 ETF」与配额逻辑解耦。
        stack.enter_context(mock.patch.object(
            bt.BacktestEngine, "_is_sector_etf",
            lambda self, code: code in sector_codes))
        return stack

    def _metrics(self, eng, rows=None):
        """算一遍 metrics（基准打桩，不碰库）；rows 缺省给一天的 nav_curve。"""
        eng.nav_curve = list(rows) if rows is not None else [
            {"date": "2026-01-05", "nav": 1.0, "total_assets": 100_000.0,
             "daily_return": 0.0, "cash": 100_000.0},
        ]
        with mock.patch.object(bt.BacktestEngine, "_benchmark_metrics",
                               return_value={}):
            return eng._calc_metrics()

    def _result(self, eng, status="done"):
        with mock.patch.object(bt.BacktestEngine, "_benchmark_metrics",
                               return_value={}):
            return eng._build_result(status)["metrics"]


class TargetInvestedParseTest(_TopupEngineCase):
    """两个新键的解析口径：默认关闭、非法值 warning、floor 与买入线联动。"""

    def test_default_off_keeps_old_path_without_metrics_key(self):
        eng = self._engine(universe=["600001", "600002"])
        with self._patches({"600001": 0.65, "600002": 0.55}):
            eng._simulate_day("2026-01-05")

        self.assertIsNone(eng.target_invested)
        self.assertEqual(eng.topup_buys, 0)
        self.assertEqual([b["code"] for b in eng.pending_buys], ["600001"],
                         "关闭时 0.55 的候选不该被排队（旧行为）")
        self.assertNotIn("target_invested", self._result(eng))

    def test_invalid_target_values_fall_back_to_off_with_warning(self):
        for value in (0, 1.5, "abc", True, 1.0):
            with self.subTest(value=value):
                with self.assertLogs("backend.engine.backtest",
                                     level="WARNING") as logs:
                    eng = self._engine(target_invested=value)
                self.assertIsNone(eng.target_invested)
                self.assertTrue(any("target_invested" in line
                                    for line in logs.output),
                                "非法值必须留下带键名的 warning")
                self.assertNotIn("target_invested", self._result(eng))

    def test_known_overrides_contains_both_new_keys(self):
        self.assertIn("target_invested", bt._KNOWN_RISK_OVERRIDES)
        self.assertIn("topup_gap", bt._KNOWN_RISK_OVERRIDES)

    def test_registered_keys_do_not_warn_but_unknown_still_does(self):
        # 注册化是这两个键唯一的入口：不注册就会被「未识别键」拦下并忽略。
        with mock.patch.object(bt, "logger") as fake_logger:
            bt.BacktestEngine(_cfg(target_invested=0.95, topup_gap=0.15))
        fake_logger.warning.assert_not_called()

        with self.assertLogs("backend.engine.backtest",
                             level="WARNING") as logs:
            bt.BacktestEngine(_cfg(target_invested=0.95, not_a_key=1))
        self.assertTrue(any("未识别键" in line and "not_a_key" in line
                            for line in logs.output))

    def test_topup_gap_invalid_falls_back_to_default(self):
        for value in (0, 1.0, "abc", True, -0.2, float("nan")):
            with self.subTest(value=value):
                with self.assertLogs("backend.engine.backtest",
                                     level="WARNING") as logs:
                    eng = self._engine(topup_gap=value)
                self.assertEqual(eng.topup_gap, bt._TOPUP_GAP_DEFAULT)
                self.assertTrue(any("topup_gap" in line for line in logs.output))

    def test_topup_gap_default_is_silent(self):
        # 缺省不影响任何东西 —— 不该为「没配的键」刷 warning。
        with mock.patch.object(bt, "logger") as fake_logger:
            eng = self._engine(target_invested=0.95, topup_gap=None)
        self.assertEqual(eng.topup_gap, 0.10)
        fake_logger.warning.assert_not_called()

    def test_floor_is_buy_threshold_minus_gap(self):
        eng = self._engine(target_invested=0.95, topup_gap=0.05)
        self.assertAlmostEqual(eng.topup_floor, 0.55)
        # floor 跟着买入线走：调高买入线，补位下限同步上移。
        eng = self._engine(target_invested=0.95,
                           buy_score_threshold=0.7, topup_gap=0.1)
        self.assertAlmostEqual(eng.topup_floor, 0.6)


class TopupSelectionTest(_TopupEngineCase):
    """补位选谁：候选池口径、need 的计算、排序模式与关闭时的零成本。"""

    def test_below_threshold_candidate_is_topped_up(self):
        eng = self._engine(universe=["600001", "600002"],
                           target_invested=0.95)
        with self._patches({"600001": 0.65, "600002": 0.55}):
            eng._simulate_day("2026-01-05")

        self.assertEqual([b["code"] for b in eng.pending_buys],
                         ["600001", "600002"], "过线的一只 + 补位的一只")
        self.assertEqual(eng.topup_buys, 1)
        topup = eng.pending_buys[1]
        self.assertEqual(topup["score"], 0.55,
                         "补位条目保留原始 score，不是 0.5 占位分")
        self.assertEqual(set(topup), {"code", "score", "eval_result",
                                      "eval_date", "position_scale"},
                         "元组/字典形状必须与正式 picks 一致")
        self.assertEqual(topup["eval_date"], "2026-01-05")

    def test_candidate_below_floor_is_not_topped_up(self):
        eng = self._engine(universe=["600001", "600002"],
                           target_invested=0.95)
        with self._patches({"600001": 0.65, "600002": 0.45}):
            eng._simulate_day("2026-01-05")

        self.assertEqual([b["code"] for b in eng.pending_buys], ["600001"])
        self.assertEqual(eng.topup_buys, 0)

    def test_floor_boundary_is_inclusive(self):
        # floor = 0.6 - 0.15 = 0.45，恰好等于 floor 的候选要能进。
        eng = self._engine(universe=["600001", "600002"],
                           target_invested=0.95, topup_gap=0.15)
        with self._patches({"600001": 0.65, "600002": 0.45}):
            eng._simulate_day("2026-01-05")

        self.assertEqual([b["code"] for b in eng.pending_buys],
                         ["600001", "600002"])

    def test_no_topup_when_slots_are_exhausted(self):
        # max_stocks=1：正式 picks 已占满唯一的名额，补位没地方放。
        eng = self._engine(universe=["600001", "600002"],
                           target_invested=0.95, max_stocks=1)
        with self._patches({"600001": 0.65, "600002": 0.55}):
            eng._simulate_day("2026-01-05")

        self.assertEqual([b["code"] for b in eng.pending_buys], ["600001"])
        self.assertEqual(eng.topup_buys, 0)

    def test_no_topup_when_already_at_target(self):
        # 持仓 95%（9.5 万市值 + 0.5 万现金）：仓位已达标，0.55 的候选也不补。
        eng = self._engine(universe=["600001", "600002"],
                           target_invested=0.95)
        eng.cash = 5_000.0
        eng.positions = {"600009": {
            "quantity": 9_500, "cost_price": 10.0, "current_price": 10.0,
            "buy_date": "2026-01-02", "stop_line": 9.2, "entry_atr": 0.5,
        }}
        with self._patches({"600001": 0.65, "600002": 0.55}):
            eng._simulate_day("2026-01-05")

        self.assertEqual([b["code"] for b in eng.pending_buys], ["600001"])
        self.assertEqual(eng.topup_buys, 0)

    def test_need_is_capped_by_cash_gap(self):
        # 目标 25%：gap 2.5 万 / 单标 2 万 → ceil(1.25) = 2 只，池里第四只不补。
        eng = self._engine(
            universe=["600001", "600002", "600003", "600004"],
            target_invested=0.25)
        with self._patches({"600001": 0.65, "600002": 0.58,
                            "600003": 0.57, "600004": 0.56}):
            eng._simulate_day("2026-01-05")

        self.assertEqual([b["code"] for b in eng.pending_buys],
                         ["600001", "600002", "600003"])
        self.assertEqual(eng.topup_buys, 2)

    def test_need_floors_at_one_and_rank_mode_applies(self):
        # target 15% → gap 1.5 万 < 单标 2 万，max(1, ...) 兜底成 1 只；
        # 两只候选谁被补，取决于与正式 picks 同一个 `_rank_candidates`。
        cases = {"score": "600002", "reverse": "600003"}
        for rank_mode, expected in cases.items():
            with self.subTest(rank=rank_mode):
                eng = self._engine(
                    universe=["600001", "600002", "600003"],
                    target_invested=0.15, selection_rank=rank_mode)
                with self._patches({"600001": 0.65, "600002": 0.58,
                                    "600003": 0.55}):
                    eng._simulate_day("2026-01-05")
                self.assertEqual([b["code"] for b in eng.pending_buys],
                                 ["600001", expected])
                self.assertEqual(eng.topup_buys, 1)

    def test_disabled_path_does_not_rank_the_pool(self):
        # 关闭时不只不补位，连一次排序都不该多付：默认路径只排一次 scores。
        spy = mock.patch.object(bt, "_rank_candidates",
                                wraps=bt._rank_candidates)
        with self._patches({"600001": 0.65, "600002": 0.55}):
            with spy as rank:
                off = self._engine(universe=["600001", "600002"])
                off._simulate_day("2026-01-05")
            self.assertEqual(rank.call_count, 1)

            with spy as rank:
                on = self._engine(universe=["600001", "600002"],
                                  target_invested=0.95)
                on._simulate_day("2026-01-05")
            self.assertEqual(rank.call_count, 2,
                             "开启后多出来的一次是补位池排序")


class TopupQuotaTest(_TopupEngineCase):
    """补位不是旁路：ETF 只数、行业 ETF、买不起一手的限制一条都不能破。"""

    def test_etf_cap_blocks_topup_and_continues(self):
        eng = self._engine(universe=["600001", "510300", "600002"],
                           target_invested=0.95, max_etf_picks=1)
        eng._execute_buy(ETF_HELD, 10.0, "2026-01-05", 0.9)
        with self._patches({"600001": 0.65, "510300": 0.58, "600002": 0.55}):
            eng._simulate_day("2026-01-05")

        self.assertEqual([b["code"] for b in eng.pending_buys],
                         ["600001", "600002"],
                         "510300 的 ETF 配额被持仓占满，名额落给下一名个股")
        self.assertEqual(eng.topup_buys, 1)

    def test_sector_cap_blocks_topup_and_continues(self):
        eng = self._engine(universe=["600001", "159742", "600002"],
                           target_invested=0.95, max_sector_etf=1)
        eng._execute_buy(SECTOR_HELD, 10.0, "2026-01-05", 0.9)
        with self._patches({"600001": 0.65, "159742": 0.58, "600002": 0.55},
                           sector_codes={"159742", SECTOR_HELD}):
            eng._simulate_day("2026-01-05")

        self.assertEqual([b["code"] for b in eng.pending_buys],
                         ["600001", "600002"])
        self.assertEqual(eng.sector_etf_skips, 1)
        self.assertEqual(eng.topup_buys, 1)

    def test_unaffordable_topup_candidate_is_skipped(self):
        # 600002 股价 250 元：单标 2 万的额度买不起一手（2.5 万），跳过看下一只。
        eng = self._engine(universe=["600001", "600002", "600003"],
                           target_invested=0.95, skip_unaffordable=True)
        with self._patches({"600001": 0.65, "600002": 0.58, "600003": 0.55},
                           prices={"600002": 250.0}):
            eng._simulate_day("2026-01-05")

        self.assertEqual([b["code"] for b in eng.pending_buys],
                         ["600001", "600003"])
        self.assertEqual(eng.unaffordable_skips, 1)
        self.assertEqual(eng.topup_buys, 1)


class TopupMetricsTest(_TopupEngineCase):
    """metrics 快照：键序固定、exposure_avg 口径、空曲线与 error 兜底。"""

    def test_metrics_shape_and_exposure_avg(self):
        eng = self._engine(target_invested=0.95)
        rows = [
            {"date": "2026-01-05", "nav": 1.0, "total_assets": 100_000.0,
             "daily_return": 0.0, "cash": 40_000.0},
            # 亏空到 0 资产的行必须被跳过，否则均值会被除零带飞。
            {"date": "2026-01-06", "nav": 1.1, "total_assets": 0.0,
             "daily_return": 0.1, "cash": 0.0},
            {"date": "2026-01-07", "nav": 1.2, "total_assets": 120_000.0,
             "daily_return": 0.09, "cash": 30_000.0},
        ]
        snap = self._metrics(eng, rows)["target_invested"]

        self.assertEqual(list(snap), ["target", "topup_gap", "topup_buys",
                                      "exposure_avg"], "键序固定，下游按位读")
        self.assertEqual(snap["target"], 0.95)
        self.assertEqual(snap["topup_gap"], 0.10)
        self.assertEqual(snap["topup_buys"], 0)
        # (0.60 + 0.75) / 2 = 0.675
        self.assertAlmostEqual(snap["exposure_avg"], 0.675)

    def test_exposure_avg_is_none_when_nav_curve_empty(self):
        eng = self._engine(target_invested=0.95)
        metrics = self._result(eng)
        self.assertIsNone(metrics["target_invested"]["exposure_avg"])

    def test_error_path_carries_the_same_shape(self):
        on = self._engine(target_invested=0.95, topup_gap=0.2)
        self.assertEqual(self._result(on, status="error")["target_invested"],
                         {"target": 0.95, "topup_gap": 0.2, "topup_buys": 0,
                          "exposure_avg": None})

        off = self._engine()
        self.assertNotIn("target_invested",
                         self._result(off, status="error"))

    def test_topup_buys_counter_reaches_metrics(self):
        eng = self._engine(universe=["600001", "600002", "600003"],
                           target_invested=0.95)
        with self._patches({"600001": 0.65, "600002": 0.58, "600003": 0.55}):
            eng._simulate_day("2026-01-05")
        snap = self._result(eng)["target_invested"]
        self.assertEqual(snap["topup_buys"], 2)
        # 100% 现金 → 当天收盘仍空仓，仓位均值 0.0（不是 1.0、也不是 None）
        self.assertEqual(snap["exposure_avg"], 0.0)


if __name__ == "__main__":
    unittest.main()
