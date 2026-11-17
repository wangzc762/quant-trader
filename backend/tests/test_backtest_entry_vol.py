"""入场波动过滤（`risk_overrides.max_entry_vol`）。

用途：45 段回测的 346 笔配对成交按入场 20 日年化波动分 5 桶后，波动 36.8% /
69.6% 两个桶的中位收益都是 −8.00%、止损率 50.7% / 56.5%；而 11%~25% 三个桶的
中位是 +0.35%~+2.77%、止损率 16%~35%。桶 4–5 占了 40% 的成交、均值全靠右尾。
这个开关把「波动太高」的候选**整只**拒掉（不是缩小金额）。

口径（钉死的契约）：
  - 默认 None = 关闭：`engine.max_entry_vol is None`，`entry_vol_skips == 0`，
    metrics 里没有 `entry_vol` 键，orders / nav_curve / metrics 与改动前逐字节
    一致（含键的顺序）；
  - 合法区间 (0, 3]（0.45 = 45%）；None 静默关闭；bool / 非数值 / 0 / 负数 /
    >3 / NaN / inf 一律 warning + 关闭（不抛错，回测是长任务）；数值字符串
    （"0.45"）按 `float(value)` 接受 —— 与同文件其它 parser 同一惯例；
  - 过滤发生在「过了买入线之后、进 scores 之前」：strictly greater 才跳过
    （`vol == threshold` 放行），取不到波动（None）一律放行；
  - 过滤只是 `continue` 跳过这一只，不重排、不拿下一名顶替；买入线 / 排序 /
    top_n / 配额 / 止损止盈 / 闸门 / 回填一概不动；
  - metrics 块键序固定 `enabled / max_vol / skips`，只在开关打开时出现；
    done 路径与 `_build_result` 的 error / 空曲线兜底路径同条件；
  - 刻意不对称：换仓通道 `_pick_replacement` / `_maybe_queue_weakest_replacement`
    **不**接这个开关（默认关闭；语义是「换掉谁」而不是「新开仓买不买」）。
"""
from __future__ import annotations

import json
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
    "risk_overrides": {
        "max_stocks": 5, "max_position_pct": 0.2,
        "stop_loss_pct": 0.08, "take_profit_pct": 0.2,
    },
}

# 评分固定 0.9（过 0.6 买入线），一只票一天一条候选。
EVALUATION = {"score": 0.9, "evaluable": True}


def _cfg(universe=None, top_n: int = 1, **risk) -> dict:
    cfg = dict(BASE_CFG)
    cfg["universe"] = list(universe or BASE_CFG["universe"])
    cfg["top_n"] = top_n
    cfg["risk_overrides"] = dict(BASE_CFG["risk_overrides"])
    cfg["risk_overrides"].update(risk)
    return cfg


class _EntryVolEngineCase(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch.object(bt, "get_config", return_value=APP_CONFIG),
            # 引擎初始化会查 Mongo 记一份数据快照；测试进程一次库都不碰。
            mock.patch.object(bt.BacktestEngine, "_data_snapshot",
                              return_value=None),
            # 成交后要抽技术特征喂 Umpire；本机没库，抽特征会卡在 Mongo 超时。
            mock.patch("backend.engine.qbot_strategies.extract_features",
                       return_value=None),
            mock.patch("backend.engine.bar_store.load_bars", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _prices(self, close: dict, opens: dict | None = None,
                scores: dict | None = None):
        """钉死每日收盘/开盘价；评分按代码查表，缺省 0.9。"""
        stack = ExitStack()
        opens = opens or {}
        scores = scores or {}
        stack.enter_context(mock.patch.object(
            qs, "get_close_price",
            side_effect=lambda code, date_str: close.get(date_str)))
        stack.enter_context(mock.patch.object(
            qs, "get_open_price",
            side_effect=lambda code, date_str: opens.get(
                date_str, close.get(date_str))))
        stack.enter_context(mock.patch.object(
            bt, "evaluate_symbol",
            side_effect=lambda code, *a, **k: {
                "score": scores.get(code, EVALUATION["score"]),
                "evaluable": True,
            }))
        return stack

    def _simulate(self, days, *, close: dict, opens: dict | None = None,
                  scores: dict | None = None, vols: dict | None = None,
                  universe=None, top_n: int = 1, **risk):
        """按给定日期逐日跑 `_simulate_day`，波动查表（缺省 None = 取不到）。"""
        eng = bt.BacktestEngine(_cfg(universe=universe, top_n=top_n, **risk))
        vol_mock = mock.Mock(
            side_effect=lambda code, date_str, lookback: (vols or {}).get(code))
        with self._prices(close, opens, scores), \
                mock.patch.object(bt.BacktestEngine, "_realized_vol",
                                  new=vol_mock):
            for day in days:
                eng._simulate_day(day)
        eng._vol_mock = vol_mock
        return eng

    def _metrics(self, eng) -> dict:
        """给一个两天的 nav_curve，算一遍 metrics（基准打桩，不碰库）。"""
        eng.nav_curve = [
            {"nav": 1.0, "total_assets": 100_000.0, "daily_return": 0.0},
            {"nav": 1.01, "total_assets": 101_000.0, "daily_return": 0.01},
        ]
        with mock.patch.object(bt.BacktestEngine, "_benchmark_metrics",
                               return_value={}):
            return eng._calc_metrics()


class EntryVolParseTest(_EntryVolEngineCase):
    def test_default_none_is_off_and_silent(self):
        with mock.patch.object(bt.logger, "warning") as warning:
            eng = bt.BacktestEngine(_cfg())
        self.assertIsNone(eng.max_entry_vol)
        self.assertEqual(eng.entry_vol_skips, 0)
        # None 是「这次不打开」，不是配置错误：一条 max_entry_vol warning 都不该有。
        self.assertFalse(
            [c for c in warning.call_args_list if "max_entry_vol" in str(c)])

    def test_numeric_float_and_string_take_effect(self):
        for value in (0.45, "0.45", " 0.45 ", 0.001, 3.0):
            with self.subTest(value=value):
                eng = bt.BacktestEngine(_cfg(max_entry_vol=value))
                self.assertAlmostEqual(eng.max_entry_vol, float(value))
                self.assertIsInstance(eng.max_entry_vol, float)

    def test_bool_is_not_one_and_warns(self):
        for value in (True, False):
            with self.subTest(value=value):
                with self.assertLogs(bt.logger, level="WARNING") as captured:
                    eng = bt.BacktestEngine(_cfg(max_entry_vol=value))
                self.assertIsNone(eng.max_entry_vol)
                self.assertIn("bool", "\n".join(captured.output))

    def test_invalid_values_warn_and_disable(self):
        for value in (0, -0.1, 3.5, 3.0001, "abc", "", "0.4x",
                      float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                with self.assertLogs(bt.logger, level="WARNING") as captured:
                    eng = bt.BacktestEngine(_cfg(max_entry_vol=value))
                self.assertIsNone(eng.max_entry_vol)
                self.assertTrue(any("max_entry_vol" in line
                                    for line in captured.output))

    def test_range_warning_says_range(self):
        with self.assertLogs(bt.logger, level="WARNING") as captured:
            bt.BacktestEngine(_cfg(max_entry_vol=4))
        self.assertIn("(0, 3]", "\n".join(captured.output))

    def test_known_risk_overrides_contains_key_without_unknown_warning(self):
        # 不注册进这张表，引擎会打「未识别键…会忽略」warning，跑批日志会
        # 误导人以为开关没生效。这个断言把注册状态钉死。
        self.assertIn("max_entry_vol", bt._KNOWN_RISK_OVERRIDES)
        with mock.patch.object(bt.logger, "warning") as warning:
            eng = bt.BacktestEngine(_cfg(max_entry_vol=0.45))
        self.assertEqual(eng.max_entry_vol, 0.45)
        self.assertFalse(
            [c for c in warning.call_args_list if "未识别键" in str(c)])


class EntryVolFilterTest(_EntryVolEngineCase):
    def test_default_off_is_byte_identical_to_explicit_none(self):
        close = {"2026-01-05": 10.0, "2026-01-06": 10.5}
        opens = {"2026-01-06": 10.0}
        days = ("2026-01-05", "2026-01-06")
        base = self._simulate(days, close=close, opens=opens,
                              universe=["600001", "600002"], top_n=2)
        explicit = self._simulate(days, close=close, opens=opens,
                                  universe=["600001", "600002"], top_n=2,
                                  max_entry_vol=None)
        self.assertEqual(json.dumps(base.orders, ensure_ascii=False),
                         json.dumps(explicit.orders, ensure_ascii=False))
        self.assertEqual(json.dumps(base.nav_curve, ensure_ascii=False),
                         json.dumps(explicit.nav_curve, ensure_ascii=False))
        base_metrics = self._metrics(base)
        explicit_metrics = self._metrics(explicit)
        self.assertEqual(list(base_metrics), list(explicit_metrics))
        self.assertEqual(base_metrics, explicit_metrics)
        self.assertNotIn("entry_vol", base_metrics)
        self.assertEqual(base.entry_vol_skips, 0)
        self.assertEqual(len(base.orders), 2)
        self.assertEqual(base._vol_mock.call_count, 0)

    def test_vol_above_threshold_skips_whole_candidate(self):
        eng = self._simulate(
            ("2026-01-05",), close={"2026-01-05": 10.0},
            vols={"600001": 0.60}, max_entry_vol=0.45)
        self.assertEqual(eng.pending_buys, [])
        self.assertEqual(eng.orders, [])
        self.assertEqual(eng.entry_vol_skips, 1)
        # 过滤在「过线之后」判：调用带的是本引擎的波动回看窗口。
        eng._vol_mock.assert_called_once_with(
            "600001", "2026-01-05", eng.vol_lookback_days)

    def test_vol_equal_threshold_passes(self):
        eng = self._simulate(
            ("2026-01-05", "2026-01-06"),
            close={"2026-01-05": 10.0, "2026-01-06": 10.0},
            opens={"2026-01-06": 10.0},
            vols={"600001": 0.45}, max_entry_vol=0.45)
        self.assertEqual(eng.entry_vol_skips, 0)
        self.assertEqual(len(eng.orders), 1)
        self.assertEqual(eng.orders[0]["code"], "600001")

    def test_missing_vol_passes(self):
        # 取不到波动不是拒买理由：缺数据 ⊥ 高波动（与 skip_unaffordable 相反）。
        eng = self._simulate(
            ("2026-01-05", "2026-01-06"),
            close={"2026-01-05": 10.0, "2026-01-06": 10.0},
            opens={"2026-01-06": 10.0},
            vols={}, max_entry_vol=0.45)
        self.assertEqual(eng.entry_vol_skips, 0)
        self.assertEqual(len(eng.orders), 1)

    def test_buy_line_is_not_affected(self):
        # 线下候选即使波动极低也不该进：过滤器只在 `score >= cand_threshold`
        # 分支里，不为线下候选付一次 `_realized_vol`。
        eng = self._simulate(
            ("2026-01-05",), close={"2026-01-05": 10.0},
            scores={"600001": 0.5}, vols={"600001": 0.01},
            max_entry_vol=0.45)
        self.assertEqual(eng.pending_buys, [])
        self.assertEqual(eng.entry_vol_skips, 0)
        self.assertEqual(eng._vol_mock.call_count, 0)

    def test_only_high_vol_candidate_is_skipped(self):
        # max_stocks=1：day2 开盘成交后已满仓，收盘不再选股，计数保持 1
        # （`skips` 按「候选 × 日」计，同一只票连续多日高波动会被数多次）。
        eng = self._simulate(
            ("2026-01-05", "2026-01-06"),
            close={"2026-01-05": 10.0, "2026-01-06": 10.0},
            opens={"2026-01-06": 10.0},
            universe=["600001", "600002"], top_n=2, max_stocks=1,
            vols={"600001": 0.60, "600002": 0.20},
            max_entry_vol=0.45)
        self.assertEqual(eng.entry_vol_skips, 1)
        self.assertEqual([o["code"] for o in eng.orders], ["600002"])

    def test_survivor_order_is_preserved(self):
        # 三只全过线、分数递减，中间那只高波动被跳过；top_n=2 应买到
        # 第 1、3 只，且顺序仍是分数降序 —— 过滤只 continue，不重排、
        # 不把落选者提前、不拿下一名顶替。
        eng = self._simulate(
            ("2026-01-05",),
            close={"2026-01-05": 10.0},
            universe=["600001", "600002", "600003"], top_n=2,
            scores={"600001": 0.90, "600002": 0.80, "600003": 0.70},
            vols={"600001": 0.10, "600002": 0.90, "600003": 0.15},
            max_entry_vol=0.45)
        self.assertEqual([b["code"] for b in eng.pending_buys],
                         ["600001", "600003"])
        self.assertEqual([b["score"] for b in eng.pending_buys], [0.9, 0.7])
        self.assertEqual(eng.entry_vol_skips, 1)


class EntryVolMetricsTest(_EntryVolEngineCase):
    def test_metrics_key_order_and_values(self):
        eng = bt.BacktestEngine(_cfg(max_entry_vol=0.45))
        eng.entry_vol_skips = 4
        metrics = self._metrics(eng)
        block = metrics["entry_vol"]
        self.assertEqual(list(block), ["enabled", "max_vol", "skips"])
        self.assertIs(block["enabled"], True)
        self.assertEqual(block["max_vol"], 0.45)
        self.assertIsInstance(block["max_vol"], float)
        self.assertEqual(block["skips"], 4)
        self.assertIsInstance(block["skips"], int)
        # 位置：紧跟 gate_backfill（同为「过线之后、入队之前」的筛选读数）。
        cfg = _cfg(max_entry_vol=0.45)
        cfg["gate_backfill"] = True
        gated = bt.BacktestEngine(cfg)
        keys = list(self._metrics(gated))
        self.assertEqual(keys.index("entry_vol"),
                         keys.index("gate_backfill") + 1)

    def test_metrics_absent_by_default(self):
        eng = bt.BacktestEngine(_cfg())
        self.assertNotIn("entry_vol", self._metrics(eng))

    def test_error_path_exposes_key_only_when_enabled(self):
        # `_build_result` 兜底：error / 空曲线路径也要能看出开关开没开、
        # 卡了多少只（与 done 同一条件）。
        on = bt.BacktestEngine(_cfg(max_entry_vol=0.45))
        on.entry_vol_skips = 2
        block = on._build_result("error", "boom")["metrics"]["entry_vol"]
        self.assertEqual(block, {"enabled": True, "max_vol": 0.45, "skips": 2})
        off = bt.BacktestEngine(_cfg())
        self.assertNotIn(
            "entry_vol", off._build_result("error", "boom")["metrics"])

    def test_calc_metrics_empty_nav_curve_has_no_key(self):
        eng = bt.BacktestEngine(_cfg(max_entry_vol=0.45))
        eng.nav_curve = []
        with mock.patch.object(bt.BacktestEngine, "_benchmark_metrics",
                               return_value={}):
            self.assertEqual(eng._calc_metrics(), {})
        self.assertIn("entry_vol",
                      eng._build_result("error", "boom")["metrics"])


class EntryVolRunResetTest(_EntryVolEngineCase):
    def _run_empty(self, eng) -> dict:
        with mock.patch.object(bt.BacktestEngine, "_get_trading_days",
                               return_value=[]), \
                mock.patch.object(qs, "prefetch_bars", return_value={}):
            return eng.run("entryvol0001")

    def test_run_resets_skips_between_runs(self):
        eng = bt.BacktestEngine(_cfg(max_entry_vol=0.45))
        eng.entry_vol_skips = 7
        first = self._run_empty(eng)
        self.assertEqual(eng.entry_vol_skips, 0)
        self.assertEqual(first["metrics"]["entry_vol"]["skips"], 0)
        # 复跑同一实例：第二轮不能继承第二轮之前的读数（也不能负增长）。
        eng.entry_vol_skips = 5
        second = self._run_empty(eng)
        self.assertEqual(eng.entry_vol_skips, 0)
        self.assertEqual(second["metrics"]["entry_vol"]["skips"], 0)

    def test_run_off_first_result_has_no_key(self):
        eng = bt.BacktestEngine(_cfg())
        result = self._run_empty(eng)
        self.assertEqual(result["status"], "error")
        self.assertNotIn("entry_vol", result["metrics"])


if __name__ == "__main__":
    unittest.main()
