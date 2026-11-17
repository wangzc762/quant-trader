"""防御档宽基/策略 ETF 的单独买入线：`risk_overrides.defense_etf_min_score`。

生产背景：防御档只放行 `etf_broad` / `etf_strategy`，但 0.60 的买入线对这两类
同样生效，而宽基 ETF 的技术分均值只有 0.43 —— 过去 17 个交易日防御档 0 笔买入。
这个开关允许把「防御档 + 宽基/策略 ETF」这一格的买入线单独降低。

钉死的契约：
  - 解析复用 `_parse_fraction`：缺省 None = 关闭；合法范围 (0, 1]（1.0 合法）；
    bool / 非数值 / ≤0 / >1 / NaN → None + warning；
  - 三个条件同时成立才生效：开关非 None、**决策日**档位 == "防御"、候选通过
    `_defense_etf_allowed`；档位取不到（异常/格式异常）→ 不生效、不影响结果；
  - 逐候选阈值在**收集候选时**生效（`_candidate_threshold`），替换最弱路径共用
    同一条线；其余候选仍用 `buy_score_threshold`；
  - `metrics["defense_etf"]` 只在启用时出现，键序 enabled/min_score/allowed/fills；
  - 关闭时 orders / nav_curve / 其它 metrics 与改动前逐字节一致。

全部打桩（评分、价格、档位、ETF 分类、日线读取），不连 Mongo、不联网。
"""

import json
import sys
import types
import unittest
from contextlib import ExitStack
from unittest import mock

from backend.engine import backtest as bt
from backend.engine import qbot_strategies as qs

ETF_BROAD = "510300"
ETF_STRATEGY = "159915"
ETF_SECTOR = "512480"
STOCK = "600519"
DAY1 = "2026-01-05"
DAY2 = "2026-01-06"

APP_CONFIG = {
    "risk": {
        "max_position_pct": 0.2,
        "max_stocks": 5,
        "stop_loss_pct": 0.08,
        "take_profit_pct": 0.2,
    },
    "matching": {
        "commission_rate": 0.0003,
        "commission_min": 5.0,
        "stamp_duty_rate": 0.001,
        "lot_size": 100,
    },
}

BASE_CFG = {
    "start_date": DAY1,
    "end_date": "2026-01-09",
    "initial_cash": 100_000,
    "top_n": 1,
    "universe": [STOCK],
    "market_regime": False,
    "risk_overrides": {
        "max_position_pct": 0.2,
        "max_stocks": 5,
        "stop_loss_pct": 0.08,
        "take_profit_pct": 0.2,
    },
}


def _cfg(universe=None, top_n=1, initial_cash=100_000, market_regime=False,
         rotation=None, **risk):
    """`risk` 全部走 risk_overrides（与生产 / 同目录既有测试同一口径）。"""
    overrides = dict(BASE_CFG["risk_overrides"])
    overrides.update(risk)
    cfg = {
        "start_date": BASE_CFG["start_date"],
        "end_date": BASE_CFG["end_date"],
        "initial_cash": initial_cash,
        "top_n": top_n,
        "universe": list(universe or BASE_CFG["universe"]),
        "market_regime": market_regime,
        "risk_overrides": overrides,
    }
    if rotation is not None:
        cfg["rotation"] = dict(rotation)
    return cfg


def _regime(name="防御"):
    """与 test_backtest_regime_scale.py 同形的档位快照。"""
    return {
        "regime": name,
        "allow_buy": name != "防御",
        "position_scale": 1.0 if name == "进攻" else 0.5,
        "allow_buy_broad": True,
        "reason": f"{name}测试快照",
        "source": "test",
        "date": DAY1,
        "close": 4000.0,
        "ma20": 3950.0,
        "ma60": 3900.0,
        "drawdown_pct": 1.5,
        "degraded": False,
        "breadth": 0.55,
    }


class DefenseEtfCaseBase(unittest.TestCase):
    """引擎初始化会取配置 / 读日线；这里把七个外部依赖全部钉死。"""

    def setUp(self):
        patchers = [
            mock.patch.object(bt, "get_config", return_value=APP_CONFIG),
            mock.patch("backend.config.get_config", return_value=APP_CONFIG),
            mock.patch.object(bt.BacktestEngine, "_data_snapshot",
                              return_value=None),
            mock.patch.object(qs, "extract_features", None),
            mock.patch("backend.engine.bar_store.load_bars", return_value=None),
            mock.patch("backend.engine.bar_store._coll", None),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    # ── 构造与打桩 ────────────────────────────────────────────────
    def _engine(self, **cfg):
        return bt.BacktestEngine(_cfg(**cfg))

    def _patches(self, scores, prices=None, etf_codes=(ETF_BROAD,)):
        """评分/价格/行业端口/ETF 分类全部打桩，返回一个 ExitStack。"""
        stack = ExitStack()
        by_code = dict(prices or {})

        def fake_eval(code, as_of_date=None, **_kwargs):
            return {"score": scores.get(code, 0.4), "signals": [],
                    "evaluable": True}

        def fake_price(code, date_str):
            return by_code.get(code, 10.0)

        stack.enter_context(mock.patch.object(
            bt, "evaluate_symbol", side_effect=fake_eval))
        for name in ("get_open_price", "get_close_price"):
            stack.enter_context(mock.patch.object(
                qs, name, side_effect=fake_price))
        stack.enter_context(mock.patch.object(
            bt.BacktestEngine, "_is_sector_etf", lambda self, code: False))
        stack.enter_context(mock.patch.object(
            bt.BacktestEngine, "_defense_etf_allowed",
            lambda self, code: code in tuple(etf_codes)))
        return stack

    def _patch_regime(self, name="防御"):
        return mock.patch("backend.engine.market_regime.regime_as_of",
                          return_value=_regime(name))

    def _patch_classifier(self, mapping, boom=False):
        """用假 screener 模块替代真实分类器，避免 import 重模块/SQL。"""
        module = types.ModuleType("backend.engine.screener")

        def _classify_etf(code, name=None):
            if boom:
                raise RuntimeError("screener down")
            return mapping.get(code, "stock")

        module._classify_etf = _classify_etf
        return mock.patch.dict(sys.modules, {"backend.engine.screener": module})

    def _result(self, engine, status="done"):
        with mock.patch.object(bt.BacktestEngine, "_benchmark_metrics",
                               return_value={}):
            return engine._build_result(status)

    def _metrics(self, engine, rows=None):
        engine.nav_curve = rows if rows is not None else [{
            "date": DAY1,
            "nav": 1.0,
            "total_assets": float(engine.initial_cash),
            "daily_return": 0.0,
            "cash": float(engine.initial_cash),
            "position_count": 0,
        }]
        with mock.patch.object(bt.BacktestEngine, "_benchmark_metrics",
                               return_value={}):
            return engine._calc_metrics()


class DefenseEtfParseTest(DefenseEtfCaseBase):
    """risk_overrides.defense_etf_min_score 的解析与注册表。"""

    def test_valid_fraction_is_parsed(self):
        for raw, expected in ((0.45, 0.45), ("0.45", 0.45), (0.6, 0.6)):
            with self.subTest(raw=raw):
                engine = self._engine(defense_etf_min_score=raw)
                self.assertEqual(expected, engine.defense_etf_min_score)

    def test_default_is_none_and_silent(self):
        with mock.patch.object(bt.logger, "warning") as warning:
            engine = self._engine()
        self.assertIsNone(engine.defense_etf_min_score)
        self.assertFalse(
            [call for call in warning.call_args_list
             if "defense_etf_min_score" in str(call)],
            "缺省（未配置）不该产生任何 defense_etf_min_score 告警",
        )

    def test_one_is_valid_upper_bound(self):
        engine = self._engine(defense_etf_min_score=1.0)
        self.assertEqual(1.0, engine.defense_etf_min_score)

    def test_invalid_values_fall_back_to_none_with_warning(self):
        for raw in (True, False, 0, 0.0, -0.1, 1.01, float("nan"), "abc"):
            with self.subTest(raw=raw):
                with self.assertLogs(bt.logger, level="WARNING") as captured:
                    engine = self._engine(defense_etf_min_score=raw)
                self.assertIsNone(engine.defense_etf_min_score)
                self.assertTrue(
                    any("defense_etf_min_score" in line for line in captured.output),
                    f"非法值 {raw!r} 的告警必须点名配置键：{captured.output}",
                )

    def test_registry_accepts_the_new_key(self):
        self.assertIn("defense_etf_min_score", bt._KNOWN_RISK_OVERRIDES)
        with mock.patch.object(bt.logger, "warning") as warning:
            self._engine(defense_etf_min_score=0.45)
        self.assertFalse(
            [call for call in warning.call_args_list
             if "未识别键" in str(call)],
            "新键必须在白名单里，否则生产会被当作拼写错误忽略",
        )

    def test_misspelled_key_still_warns(self):
        with self.assertLogs(bt.logger, level="WARNING") as captured:
            self._engine(defense_etf_min_scor=0.45)
        self.assertTrue(any("未识别键" in line for line in captured.output))


class DefenseEtfThresholdTest(DefenseEtfCaseBase):
    """逐候选阈值：三个生效条件缺一不可。"""

    def test_defense_broad_etf_uses_relaxed_line(self):
        engine = self._engine(defense_etf_min_score=0.45)
        with self._patches({}), self._patch_regime("防御"):
            self.assertEqual(0.45, engine._candidate_threshold(ETF_BROAD, DAY1))

    def test_defense_strategy_etf_uses_relaxed_line(self):
        engine = self._engine(defense_etf_min_score=0.45)
        with self._patches({}, etf_codes=(ETF_STRATEGY,)), \
                self._patch_regime("防御"):
            self.assertEqual(0.45,
                             engine._candidate_threshold(ETF_STRATEGY, DAY1))

    def test_defense_stock_keeps_base_line(self):
        engine = self._engine(defense_etf_min_score=0.45)
        with self._patches({}), self._patch_regime("防御"):
            line = engine._candidate_threshold(STOCK, DAY1)
        self.assertIs(line, engine.buy_score_threshold)
        self.assertEqual(0.6, line)

    def test_attack_regime_keeps_base_line(self):
        engine = self._engine(defense_etf_min_score=0.45)
        with self._patches({}), self._patch_regime("进攻"):
            line = engine._candidate_threshold(ETF_BROAD, DAY1)
        self.assertIs(line, engine.buy_score_threshold)

    def test_missing_regime_keeps_base_line(self):
        engine = self._engine(defense_etf_min_score=0.45)
        with self._patches({}), mock.patch(
                "backend.engine.market_regime.regime_as_of",
                side_effect=RuntimeError("index bars missing")):
            line = engine._candidate_threshold(ETF_BROAD, DAY1)
        self.assertIs(line, engine.buy_score_threshold)
        self.assertEqual(1, engine.regime_errors)

    def test_malformed_regime_keeps_base_line(self):
        engine = self._engine(defense_etf_min_score=0.45)
        with self._patches({}), mock.patch(
                "backend.engine.market_regime.regime_as_of",
                return_value={"reason": "缺 regime 字段"}):
            line = engine._candidate_threshold(ETF_BROAD, DAY1)
        self.assertIs(line, engine.buy_score_threshold)

    def test_switch_off_never_queries_regime_or_classifier(self):
        engine = self._engine()
        with mock.patch("backend.engine.market_regime.regime_as_of") as regime, \
                mock.patch.object(bt.BacktestEngine,
                                  "_defense_etf_allowed") as allowed:
            self.assertIs(engine._candidate_threshold(ETF_BROAD, DAY1),
                          engine.buy_score_threshold)
        regime.assert_not_called()
        allowed.assert_not_called()

    def test_classifier_failure_keeps_base_line(self):
        engine = self._engine(defense_etf_min_score=0.45)
        with self._patch_regime("防御"), self._patch_classifier({}, boom=True):
            line = engine._candidate_threshold(ETF_BROAD, DAY1)
        self.assertIs(line, engine.buy_score_threshold)
        self.assertEqual(1, engine.regime_errors)

    def test_real_defense_etf_allowed_uses_classifier_allowlist(self):
        engine = self._engine()
        mapping = {ETF_BROAD: "etf_broad", ETF_STRATEGY: "etf_strategy",
                   ETF_SECTOR: "etf_sector", STOCK: "stock"}
        with self._patch_classifier(mapping):
            self.assertTrue(engine._defense_etf_allowed(ETF_BROAD))
            self.assertTrue(engine._defense_etf_allowed(ETF_STRATEGY))
            self.assertFalse(engine._defense_etf_allowed(ETF_SECTOR))
            self.assertFalse(engine._defense_etf_allowed(STOCK))

    def test_replacement_qualification_uses_relaxed_line(self):
        def build(**kwargs):
            engine = self._engine(
                universe=[ETF_BROAD, STOCK], max_stocks=1,
                rotation={"replace_weakest_gap": 0.05, "replace_check_days": 1},
                **kwargs)
            engine.positions[STOCK] = {
                "quantity": 100, "cost_price": 10.0, "current_price": 10.0,
                "buy_date": "2025-12-01", "stop_line": 9.2, "entry_atr": None,
            }
            return engine

        scores = {ETF_BROAD: 0.50, STOCK: 0.40}
        on = build(defense_etf_min_score=0.45)
        with self._patches(scores), self._patch_regime("防御"):
            on._maybe_queue_weakest_replacement(DAY1)
        self.assertEqual([STOCK], [o["code"] for o in on.pending_sells])

        off = build()
        with self._patches(scores), self._patch_regime("防御"):
            off._maybe_queue_weakest_replacement(DAY1)
        self.assertEqual([], off.pending_sells)


class DefenseEtfEndToEndTest(DefenseEtfCaseBase):
    """打桩引擎两日跑：D 日选股 → D+1 开盘成交。"""

    def test_relaxed_etf_is_queued_then_filled(self):
        engine = self._engine(universe=[ETF_BROAD],
                              defense_etf_min_score=0.45)
        with self._patches({ETF_BROAD: 0.50}), self._patch_regime("防御"):
            engine._simulate_day(DAY1)
            self.assertEqual(1, len(engine.pending_buys))
            self.assertIs(True, engine.pending_buys[0].get("defense_etf"))
            self.assertEqual(1, engine.defense_etf_allowed)
            self.assertEqual(0, engine.defense_etf_fills)
            engine._simulate_day(DAY2)

        buys = [o for o in engine.orders if o["action"] == "买入"]
        self.assertEqual([ETF_BROAD], [o["code"] for o in buys])
        self.assertEqual(1, engine.defense_etf_fills)
        self.assertEqual(1, engine.defense_etf_allowed)

        snapshot = self._result(engine)["metrics"]["defense_etf"]
        self.assertEqual(expected_defense_metrics(allowed=1, fills=1),
                         snapshot)
        self.assertEqual(["enabled", "min_score", "allowed", "fills"],
                         list(snapshot))

    def test_works_with_market_regime_gate_enabled(self):
        """生产形态：闸门开着、防御档只放行宽基 ETF，放宽线同时生效。"""
        engine = self._engine(universe=[ETF_BROAD], market_regime=True,
                              defense_etf_min_score=0.45)
        with self._patches({ETF_BROAD: 0.50}), self._patch_regime("防御"):
            engine._simulate_day(DAY1)
            self.assertEqual(0, engine.blocked_buys)
            self.assertEqual(1, len(engine.pending_buys))
            # 防御档 position_scale=0.5：放宽线只改「过不过线」，不改仓位。
            self.assertEqual(0.5, engine.pending_buys[0]["position_scale"])
            engine._simulate_day(DAY2)

        buys = [o for o in engine.orders if o["action"] == "买入"]
        self.assertEqual(1, len(buys))
        self.assertEqual(1000, buys[0]["quantity"])
        self.assertEqual(1, engine.defense_etf_fills)

    def test_switch_off_does_not_buy(self):
        engine = self._engine(universe=[ETF_BROAD])
        with self._patches({ETF_BROAD: 0.50}), self._patch_regime("防御"):
            engine._simulate_day(DAY1)
            self.assertEqual([], engine.pending_buys)
            engine._simulate_day(DAY2)
        self.assertEqual([], engine.orders)
        self.assertNotIn("defense_etf", self._result(engine)["metrics"])

    def test_stock_still_needs_base_line(self):
        engine = self._engine(universe=[STOCK], defense_etf_min_score=0.45)
        with self._patches({STOCK: 0.50}), self._patch_regime("防御"):
            engine._simulate_day(DAY1)
            self.assertEqual([], engine.pending_buys)
            self.assertEqual(0, engine.defense_etf_allowed)
            engine._simulate_day(DAY2)
        self.assertEqual([], engine.orders)

    def test_candidate_above_old_line_is_not_counted(self):
        """0.65 的 ETF 本来就能买：不加标记、不计 allowed/fills。"""
        engine = self._engine(universe=[ETF_BROAD],
                              defense_etf_min_score=0.45)
        with self._patches({ETF_BROAD: 0.65}), self._patch_regime("防御"):
            engine._simulate_day(DAY1)
            self.assertEqual(1, len(engine.pending_buys))
            self.assertNotIn("defense_etf", engine.pending_buys[0])
            self.assertEqual(0, engine.defense_etf_allowed)
            engine._simulate_day(DAY2)

        self.assertEqual(1, len(engine.orders))
        self.assertEqual(0, engine.defense_etf_fills)
        self.assertEqual(expected_defense_metrics(allowed=0, fills=0),
                         self._result(engine)["metrics"]["defense_etf"])

    def test_unaffordable_candidate_counts_allowed_not_fills(self):
        engine = self._engine(universe=[ETF_BROAD], initial_cash=100,
                              defense_etf_min_score=0.45)
        with self._patches({ETF_BROAD: 0.50}), self._patch_regime("防御"):
            engine._simulate_day(DAY1)
            self.assertEqual(1, engine.defense_etf_allowed)
            engine._simulate_day(DAY2)
        self.assertEqual([], engine.orders)
        self.assertEqual(0, engine.defense_etf_fills)
        self.assertEqual(1, engine.lot_size_skips)

    def test_regime_error_blocks_relaxation(self):
        engine = self._engine(universe=[ETF_BROAD],
                              defense_etf_min_score=0.45)
        with self._patches({ETF_BROAD: 0.50}), mock.patch(
                "backend.engine.market_regime.regime_as_of",
                side_effect=RuntimeError("index down")):
            engine._simulate_day(DAY1)
            self.assertEqual([], engine.pending_buys)
        self.assertEqual(0, engine.defense_etf_allowed)

    def test_execute_buy_counts_fills_only_on_success(self):
        engine = self._engine(defense_etf_min_score=0.45)
        engine._execute_buy(ETF_BROAD, 10.0, DAY2, 0.50, defense_etf=True)
        self.assertEqual(1, engine.defense_etf_fills)
        # 没有标记的成交（旧路径）不计数。
        engine._execute_buy(ETF_BROAD, 10.0, DAY2, 0.60)
        self.assertEqual(1, engine.defense_etf_fills)
        # 买不起一手：半路 return，不算成交。
        poor = self._engine(initial_cash=100, defense_etf_min_score=0.45)
        poor._execute_buy(ETF_BROAD, 10.0, DAY2, 0.50, defense_etf=True)
        self.assertEqual(0, poor.defense_etf_fills)
        self.assertEqual(1, poor.lot_size_skips)


class DefenseEtfMetricsTest(DefenseEtfCaseBase):
    """metrics 的键序、兜底与「关闭时逐字节不变」。"""

    def test_metrics_are_absent_when_switch_is_off(self):
        engine = self._engine()
        self.assertNotIn("defense_etf", self._metrics(engine))
        self.assertNotIn("defense_etf", self._result(engine)["metrics"])

    def test_metrics_key_order_and_snapshot(self):
        engine = self._engine(defense_etf_min_score=0.45, market_regime=True)
        metrics = self._metrics(engine)
        keys = list(metrics)
        self.assertIn("market_regime", keys)
        self.assertEqual(keys.index("market_regime") + 1,
                         keys.index("defense_etf"))
        snapshot = metrics["defense_etf"]
        self.assertEqual(["enabled", "min_score", "allowed", "fills"],
                         list(snapshot))
        self.assertIs(True, snapshot["enabled"])
        self.assertEqual(0.45, snapshot["min_score"])
        self.assertIsInstance(snapshot["allowed"], int)
        self.assertIsInstance(snapshot["fills"], int)

    def test_error_result_still_reports_key(self):
        engine = self._engine(defense_etf_min_score=0.45)
        engine.defense_etf_allowed = 3
        snapshot = self._result(engine, "error")["metrics"]["defense_etf"]
        self.assertEqual(expected_defense_metrics(allowed=3, fills=0),
                         snapshot)
        self.assertEqual(["enabled", "min_score", "allowed", "fills"],
                         list(snapshot))

    def test_two_runs_do_not_accumulate(self):
        engine = self._engine(universe=[ETF_BROAD],
                              defense_etf_min_score=0.45)
        with self._patches({ETF_BROAD: 0.50}), self._patch_regime("防御"), \
                mock.patch.object(qs, "prefetch_bars", return_value={}), \
                mock.patch.object(bt.BacktestEngine, "_get_trading_days",
                                  return_value=[DAY1, DAY2]), \
                mock.patch.object(bt.BacktestEngine, "_benchmark_metrics",
                                  return_value={}):
            first = engine.run("defense-etf-run-1")
            second = engine.run("defense-etf-run-2")

        for result in (first, second):
            snapshot = result["metrics"]["defense_etf"]
            self.assertEqual(expected_defense_metrics(allowed=1, fills=1),
                             snapshot)

    def test_disabled_path_is_byte_identical(self):
        """关闭时：买入委托、净值曲线、metrics 键表都不该有任何变化。"""
        engine = self._engine(universe=[ETF_BROAD])
        with self._patches({ETF_BROAD: 0.65}):
            engine._simulate_day(DAY1)
            engine._simulate_day(DAY2)

        buys = [o for o in engine.orders if o["action"] == "买入"]
        self.assertEqual([{
            "date": DAY2,
            "code": ETF_BROAD,
            "action": "买入",
            "price": 10.0,
            "quantity": 2000,
            "amount": 20000.0,
            "commission": 6.0,
            "stamp_duty": 0,
            "score": 0.65,
        }], buys)
        self.assertEqual(["date", "code", "action", "price", "quantity",
                          "amount", "commission", "stamp_duty", "score"],
                         list(buys[0]))
        self.assertEqual([{
            "date": DAY1, "nav": 1.0, "total_assets": 100000.0,
            "daily_return": 0.0, "cash": 100000.0, "position_count": 0,
        }, {
            "date": DAY2, "nav": 0.99994, "total_assets": 99994.0,
            "daily_return": -6e-05, "cash": 79994.0, "position_count": 1,
        }], engine.nav_curve)

        result = self._result(engine)
        self.assertNotIn("defense_etf", result["metrics"])
        self.assertNotIn("defense", json.dumps(result, ensure_ascii=False))
        self.assertEqual(0, engine.defense_etf_allowed)
        self.assertEqual(0, engine.defense_etf_fills)


def expected_defense_metrics(allowed, fills, min_score=0.45):
    return {
        "enabled": True,
        "min_score": min_score,
        "allowed": allowed,
        "fills": fills,
    }


if __name__ == "__main__":
    unittest.main()
