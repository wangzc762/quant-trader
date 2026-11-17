"""闸门回填（顶层配置 `gate_backfill`）的单元测试。

全部走 mock：不连 Mongo、不读 K 线、不发网络请求。这个开关默认关闭，且
关闭时 orders / nav_curve / metrics 必须与改动前逐字节一致，所以这里用两种
方式锁默认路径：

1. 固定桩下的精确断言（订单字典、nav_curve 两行、metrics 键表）；
2. 「键缺失」与「显式 False」两条默认写法互相对比。

回填本身的测试按契约的三道判定拆开：闸门允许（`_gate_allows`）、配额允许
（`_quota_allows`）、一手买得起（决策日收盘价 × lot_size ≤ 预算），外加
计数复位、metrics 键序与 `_build_result` 兜底路径。
"""
import json
import sys
import types
import unittest
from contextlib import ExitStack
from unittest import mock

from backend.engine import backtest as bt
from backend.engine import qbot_strategies as qs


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
    "start_date": "2026-01-05",
    "end_date": "2026-01-09",
    "initial_cash": 100_000,
    "top_n": 1,
    "universe": ["600519"],
    "market_regime": False,
    "risk_overrides": {
        "max_position_pct": 0.2,
        "max_stocks": 5,
        "stop_loss_pct": 0.08,
        "take_profit_pct": 0.2,
    },
}

STOCK_A = "600519"
STOCK_B = "600036"
STOCK_C = "601318"
ETF_BROAD = "510300"
ETF_BROAD_2 = "510500"
ETF_STRATEGY = "159915"
ETF_SECTOR = "512480"
ETF_SECTOR_2 = "512880"

DAY1 = "2026-01-05"
DAY2 = "2026-01-06"

# 全序：三只个股分数最高（防御档会被闸门全部拦掉），随后才是三只被放行的 ETF。
DEFENSE_UNIVERSE = [
    STOCK_A, STOCK_B, STOCK_C,
    ETF_BROAD, ETF_BROAD_2, ETF_STRATEGY,
]
DEFENSE_SCORES = {
    STOCK_A: 0.90,
    STOCK_B: 0.88,
    STOCK_C: 0.86,
    ETF_BROAD: 0.70,
    ETF_BROAD_2: 0.68,
    ETF_STRATEGY: 0.66,
}
DEFENSE_ETFS = (ETF_BROAD, ETF_BROAD_2, ETF_STRATEGY)


def _cfg(universe=None, top_n=3, initial_cash=100_000, market_regime=False,
         rotation=None, gate_backfill=None, regime_position_scale=None,
         max_etf_picks=None, **risk):
    """构造回测配置；`gate_backfill=None` 表示**键缺失**（默认写法的对照）。

    `max_etf_picks` 必须放顶层（引擎从 `config.get("max_etf_picks")` 读）；
    放进 risk_overrides 会被当成不认识的键并告警。`max_sector_etf` 相反，
    走 risk_overrides（`**risk` 透传）。
    """
    overrides = dict(BASE_CFG["risk_overrides"])
    overrides.update(risk)
    cfg = {
        "start_date": BASE_CFG["start_date"],
        "end_date": BASE_CFG["end_date"],
        "initial_cash": initial_cash,
        "top_n": top_n,
        "universe": list(universe) if universe is not None
                    else list(BASE_CFG["universe"]),
        "market_regime": market_regime,
        "risk_overrides": overrides,
    }
    if rotation is not None:
        cfg["rotation"] = rotation
    if gate_backfill is not None:
        cfg["gate_backfill"] = gate_backfill
    if regime_position_scale is not None:
        cfg["regime_position_scale"] = regime_position_scale
    if max_etf_picks is not None:
        cfg["max_etf_picks"] = max_etf_picks
    return cfg


def _regime(name="防御", position_scale=None):
    if position_scale is None:
        position_scale = 1.0 if name == "进攻" else 0.5
    return {
        "regime": name,
        "allow_buy": name != "防御",
        "position_scale": position_scale,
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


def _buy_order(code, score, quantity, price=10.0):
    """默认路径买入委托的精确形状（键序也是被断言的一部分）。"""
    amount = price * quantity
    return {
        "date": DAY2, "code": code, "action": "买入",
        "price": round(price, 4), "quantity": quantity,
        "amount": round(amount, 2),
        "commission": round(max(amount * 0.0003, 5.0), 2),
        "stamp_duty": 0, "score": round(score, 3),
    }


class GateBackfillCaseBase(unittest.TestCase):
    """公共桩：App 配置、数据快照、特征提取、bar_store、价格与评分。"""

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

    def _engine(self, **cfg):
        return bt.BacktestEngine(_cfg(**cfg))

    def _patches(self, scores, prices=None, etf_codes=DEFENSE_ETFS,
                 price_raises=()):
        """打桩评分/开盘价/收盘价/行业判定/防御档 ETF 判定。"""
        stack = ExitStack()
        by_code = dict(prices or {})
        raises = set(price_raises)

        def fake_eval(code, as_of_date=None, **_kwargs):
            return {
                "score": float(scores.get(code, 0.4)),
                "signals": [],
                "evaluable": True,
            }

        def fake_price(code, date_str):
            if code in raises:
                raise RuntimeError("价格数据缺失（测试桩）")
            return by_code.get(code, 10.0)

        stack.enter_context(mock.patch.object(bt, "evaluate_symbol", fake_eval))
        stack.enter_context(mock.patch.object(qs, "get_open_price", fake_price))
        stack.enter_context(mock.patch.object(qs, "get_close_price", fake_price))
        stack.enter_context(mock.patch.object(
            bt.BacktestEngine, "_is_sector_etf", lambda self, code: False))
        stack.enter_context(mock.patch.object(
            bt.BacktestEngine, "_defense_etf_allowed",
            lambda self, code: code in tuple(etf_codes)))
        return stack

    def _patch_regime(self, name="防御", position_scale=None):
        return mock.patch(
            "backend.engine.market_regime.regime_as_of",
            return_value=_regime(name, position_scale))

    def _result(self, engine, status="done", error=None):
        with mock.patch.object(bt.BacktestEngine, "_benchmark_metrics",
                               return_value={}):
            return engine._build_result(status, error)

    def _metrics(self, engine, rows=None):
        if rows is None:
            rows = [{
                "date": DAY1,
                "nav": 1.0,
                "total_assets": float(engine.initial_cash),
                "daily_return": 0.0,
                "cash": float(engine.initial_cash),
                "position_count": 0,
            }]
        engine.nav_curve = rows
        with mock.patch.object(bt.BacktestEngine, "_benchmark_metrics",
                               return_value={}):
            return engine._calc_metrics()


class GateBackfillDefaultTest(GateBackfillCaseBase):
    """默认关闭：订单 / 净值 / metrics 必须与改动前逐字节一致。"""

    def test_default_off_exact_orders_and_nav(self):
        engine = self._engine(universe=[ETF_BROAD], top_n=1)
        with self._patches({ETF_BROAD: 0.65}, etf_codes=(ETF_BROAD,)):
            engine._simulate_day(DAY1)
            engine._simulate_day(DAY2)

        self.assertEqual(engine.orders, [_buy_order(ETF_BROAD, 0.65, 2000)])
        self.assertEqual(engine.nav_curve, [
            {
                "date": DAY1, "nav": 1.0, "total_assets": 100_000.0,
                "daily_return": 0.0, "cash": 100_000.0, "position_count": 0,
            },
            {
                "date": DAY2, "nav": 0.99994, "total_assets": 99_994.0,
                "daily_return": -6e-05, "cash": 79_994.0, "position_count": 1,
            },
        ])
        self.assertEqual(list(engine.orders[0]), [
            "date", "code", "action", "price", "quantity",
            "amount", "commission", "stamp_duty", "score",
        ])
        self.assertEqual(engine.gate_backfill_added, 0)
        self.assertEqual(engine.gate_backfill_requested, 0)
        self.assertNotIn("gate_backfill", self._metrics(engine))

    def test_absent_key_matches_explicit_false(self):
        """键缺失与显式 False 是同一个默认路径，不是两条代码路径。"""

        def run_days(gate_backfill):
            engine = self._engine(universe=[ETF_BROAD], top_n=1,
                                  market_regime=True,
                                  gate_backfill=gate_backfill)
            with self._patches({ETF_BROAD: 0.65}, etf_codes=(ETF_BROAD,)):
                engine._simulate_day(DAY1)
                engine._simulate_day(DAY2)
            return engine

        absent = run_days(None)
        explicit_off = run_days(False)
        self.assertEqual(json.dumps(absent.orders, ensure_ascii=False),
                         json.dumps(explicit_off.orders, ensure_ascii=False))
        self.assertEqual(json.dumps(absent.nav_curve, ensure_ascii=False),
                         json.dumps(explicit_off.nav_curve, ensure_ascii=False))
        absent_keys = list(self._result(absent)["metrics"])
        off_keys = list(self._result(explicit_off)["metrics"])
        self.assertEqual(absent_keys, off_keys)
        self.assertNotIn("gate_backfill", absent_keys)
        self.assertEqual(absent.gate_backfill, False)
        self.assertEqual(explicit_off.gate_backfill, False)


class GateBackfillDefenseTest(GateBackfillCaseBase):
    """防御档 + 回填开启：闸门拦掉的名额由宽基/策略 ETF 补上。"""

    def _defense_engine(self, **cfg):
        defaults = dict(universe=DEFENSE_UNIVERSE, top_n=3,
                        market_regime=True, gate_backfill=True)
        defaults.update(cfg)
        return self._engine(**defaults)

    def test_defense_day_fills_three_slots_with_broad_etfs(self):
        engine = self._defense_engine()
        with self._patches(DEFENSE_SCORES), self._patch_regime("防御"):
            engine._simulate_day(DAY1)

        self.assertEqual([o["code"] for o in engine.pending_buys],
                         list(DEFENSE_ETFS))
        self.assertEqual(len(engine.pending_buys), 3)
        self.assertEqual(engine.gate_backfill_added, 3)
        self.assertEqual(engine.gate_backfill_requested, 3)
        self.assertEqual(engine.gate_backfill_skipped_quota, 0)
        self.assertEqual(engine.gate_backfill_skipped_unaffordable, 0)
        # 闸门确实先拦掉了三只个股，回填才有可能发生。
        self.assertEqual(engine.blocked_buys, 3)

    def test_backfilled_orders_carry_gate_position_scale(self):
        engine = self._defense_engine()
        with self._patches(DEFENSE_SCORES), self._patch_regime("防御"):
            engine._simulate_day(DAY1)
            engine._simulate_day(DAY2)

        buys = [o for o in engine.orders if o["action"] == "买入"]
        self.assertEqual([o["code"] for o in buys], list(DEFENSE_ETFS))
        # 防御档 position_scale=0.5：满仓 2000 股的一半，且必须是整手。
        self.assertEqual(buys[0]["quantity"], 1000)
        for order in buys:
            self.assertEqual(order["quantity"] % 100, 0)
            self.assertLessEqual(order["quantity"], 1000)
            self.assertGreater(order["quantity"], 0)
            self.assertNotIn("position_scale", order)
            self.assertEqual(list(order), [
                "date", "code", "action", "price", "quantity",
                "amount", "commission", "stamp_duty", "score",
            ])
        self.assertEqual(engine.scaled_buys, 3)

    def test_full_slots_request_no_backfill(self):
        engine = self._defense_engine(universe=list(DEFENSE_ETFS), top_n=3)
        scores = {ETF_BROAD: 0.70, ETF_BROAD_2: 0.68, ETF_STRATEGY: 0.66}
        with self._patches(scores), self._patch_regime("防御"):
            engine._simulate_day(DAY1)

        # 闸门全放行 → picks 本来就满 3 个名额，回填连 needed 都不算。
        self.assertEqual(engine.gate_backfill_requested, 0)
        self.assertEqual(engine.gate_backfill_added, 0)
        self.assertEqual([o["code"] for o in engine.pending_buys],
                         list(DEFENSE_ETFS))

    def test_candidates_exhausted_is_noop(self):
        engine = self._defense_engine(universe=[STOCK_A, STOCK_B, STOCK_C])
        with self._patches({STOCK_A: 0.9, STOCK_B: 0.88, STOCK_C: 0.86}), \
                self._patch_regime("防御"):
            engine._simulate_day(DAY1)

        self.assertEqual(engine.gate_backfill_added, 0)
        self.assertEqual(engine.gate_backfill_requested, 3)
        self.assertEqual(engine.gate_backfill_skipped_quota, 0)
        self.assertEqual(engine.gate_backfill_skipped_unaffordable, 0)
        self.assertEqual(engine.pending_buys, [])

    def test_existing_pick_is_not_duplicated(self):
        engine = self._defense_engine(
            universe=[ETF_BROAD, STOCK_A, STOCK_B, ETF_BROAD_2,
                      ETF_STRATEGY])
        scores = {
            ETF_BROAD: 0.95, STOCK_A: 0.90, STOCK_B: 0.88,
            ETF_BROAD_2: 0.75, ETF_STRATEGY: 0.72,
        }
        with self._patches(scores), self._patch_regime("防御"):
            engine._simulate_day(DAY1)

        codes = [o["code"] for o in engine.pending_buys]
        self.assertEqual(codes, [ETF_BROAD, ETF_BROAD_2, ETF_STRATEGY])
        self.assertEqual(codes.count(ETF_BROAD), 1)
        self.assertEqual(len(set(codes)), 3)
        self.assertEqual(engine.gate_backfill_added, 2)
        self.assertEqual(engine.gate_backfill_requested, 2)


class GateBackfillQuotaTest(GateBackfillCaseBase):
    """配额不能被回填绕过；非防御档回填不产生新增。"""

    def test_etf_cap_limits_backfill(self):
        engine = self._engine(universe=DEFENSE_UNIVERSE, top_n=3,
                              market_regime=True, gate_backfill=True,
                              max_etf_picks=1)
        with self._patches(DEFENSE_SCORES), self._patch_regime("防御"):
            engine._simulate_day(DAY1)

        self.assertEqual([o["code"] for o in engine.pending_buys],
                         [ETF_BROAD])
        self.assertEqual(engine.gate_backfill_added, 1)
        self.assertEqual(engine.gate_backfill_skipped_quota, 2)
        self.assertEqual(engine.gate_backfill_requested, 3)

    def test_sector_cap_limits_backfill(self):
        universe = [STOCK_A, STOCK_B, STOCK_C,
                    ETF_SECTOR, ETF_SECTOR_2, ETF_BROAD]
        scores = {
            STOCK_A: 0.90, STOCK_B: 0.88, STOCK_C: 0.86,
            ETF_SECTOR: 0.70, ETF_SECTOR_2: 0.68, ETF_BROAD: 0.66,
        }
        engine = self._engine(universe=universe, top_n=3,
                              market_regime=True, gate_backfill=True,
                              max_sector_etf=1)
        sector_codes = (ETF_SECTOR, ETF_SECTOR_2)
        with self._patches(scores, etf_codes=tuple(universe[3:])), \
                self._patch_regime("防御"), \
                mock.patch.object(bt.BacktestEngine, "_is_sector_etf",
                                  lambda self, code: code in sector_codes):
            engine._simulate_day(DAY1)

        self.assertEqual([o["code"] for o in engine.pending_buys],
                         [ETF_SECTOR, ETF_BROAD])
        self.assertEqual(engine.gate_backfill_added, 2)
        self.assertEqual(engine.gate_backfill_skipped_quota, 1)
        self.assertEqual(engine.sector_etf_skips, 1)

    def test_non_defense_regime_does_not_add(self):
        universe = [STOCK_A, ETF_BROAD, ETF_BROAD_2, ETF_STRATEGY]
        scores = {STOCK_A: 0.90, ETF_BROAD: 0.80,
                  ETF_BROAD_2: 0.70, ETF_STRATEGY: 0.60}
        engine = self._engine(universe=universe, top_n=3,
                              market_regime=True, gate_backfill=True,
                              max_etf_picks=1)
        with self._patches(scores), self._patch_regime("中性"):
            engine._simulate_day(DAY1)

        # 中性档没人被闸门拦：名额缺口来自 ETF 配额，回填只能撞配额。
        self.assertEqual(engine.gate_backfill_added, 0)
        self.assertEqual(engine.gate_backfill_skipped_quota, 2)
        self.assertEqual(engine.gate_backfill_requested, 1)
        self.assertEqual([o["code"] for o in engine.pending_buys],
                         [STOCK_A, ETF_BROAD])


class GateBackfillAffordabilityTest(GateBackfillCaseBase):
    """取不到价 / 一手买不起都算 skipped_unaffordable，不占名额。"""

    def _defense_engine(self, **cfg):
        defaults = dict(universe=DEFENSE_UNIVERSE, top_n=3,
                        market_regime=True, gate_backfill=True)
        defaults.update(cfg)
        return self._engine(**defaults)

    def test_missing_close_price_counts_unaffordable(self):
        engine = self._defense_engine()
        with self._patches(DEFENSE_SCORES, prices={ETF_BROAD: None}), \
                self._patch_regime("防御"):
            engine._simulate_day(DAY1)

        self.assertEqual([o["code"] for o in engine.pending_buys],
                         [ETF_BROAD_2, ETF_STRATEGY])
        self.assertEqual(engine.gate_backfill_added, 2)
        self.assertEqual(engine.gate_backfill_skipped_unaffordable, 1)

    def test_close_price_raises_counts_unaffordable(self):
        engine = self._defense_engine()
        with self._patches(DEFENSE_SCORES,
                           price_raises=(ETF_BROAD,)), \
                self._patch_regime("防御"):
            engine._simulate_day(DAY1)

        self.assertEqual([o["code"] for o in engine.pending_buys],
                         [ETF_BROAD_2, ETF_STRATEGY])
        self.assertEqual(engine.gate_backfill_added, 2)
        self.assertEqual(engine.gate_backfill_skipped_unaffordable, 1)

    def test_lot_cost_over_budget_counts_unaffordable(self):
        engine = self._defense_engine()
        # 预算 = 100000 × 0.2 × 0.5 = 10000；150 元/股的一手要 15000。
        # 注意这个价仍低于 `_affordable` 的 20000 口径，所以挡下它的是回填
        # 自己的预算检查，而不是 `_quota_allows` 的买不起分支。
        with self._patches(DEFENSE_SCORES,
                           prices={ETF_BROAD: 150.0}), \
                self._patch_regime("防御"):
            engine._simulate_day(DAY1)

        self.assertEqual([o["code"] for o in engine.pending_buys],
                         [ETF_BROAD_2, ETF_STRATEGY])
        self.assertEqual(engine.gate_backfill_added, 2)
        self.assertEqual(engine.gate_backfill_skipped_unaffordable, 1)

    def test_held_and_invalid_codes_are_skipped(self):
        engine = self._defense_engine()
        engine.positions[ETF_BROAD] = {
            "quantity": 100, "cost_price": 10.0, "current_price": 10.0,
            "buy_date": DAY1,
        }
        scores = [
            (ETF_BROAD, 0.90, {}),
            ("ABC123", 0.80, {}),
            ("12345", 0.70, {}),
            (ETF_STRATEGY, 0.60, {}),
        ]
        with self._patches(DEFENSE_SCORES):
            picks, scales = engine._gate_backfill_picks(
                [], {}, scores, _regime("防御"), DAY1, 3)

        self.assertEqual([item[0] for item in picks], [ETF_STRATEGY])
        self.assertEqual(engine.gate_backfill_added, 1)
        self.assertEqual(engine.gate_backfill_requested, 3)
        self.assertEqual(scales, {ETF_STRATEGY: 0.5})

    def test_quota_unaffordable_branch_counts_unaffordable(self):
        engine = self._defense_engine()
        # skip_unaffordable 打开时，`_quota_allows` 会先按 20000 的满仓口径
        # 判一次买不起，返回 (False, False, False) —— 回填必须把它归到
        # skipped_unaffordable，而不是误记成配额满。
        engine.skip_unaffordable = True
        with self._patches({STOCK_A: 0.90}, prices={STOCK_A: 300.0}):
            picks, _scales = engine._gate_backfill_picks(
                [], {}, [(STOCK_A, 0.90, {})], _regime("中性"), DAY1, 3)

        self.assertEqual(picks, [])
        self.assertEqual(engine.gate_backfill_added, 0)
        self.assertEqual(engine.gate_backfill_skipped_unaffordable, 1)
        self.assertEqual(engine.gate_backfill_skipped_quota, 0)
        self.assertEqual(engine.unaffordable_skips, 1)


class GateBackfillRegimeTest(GateBackfillCaseBase):
    """market_regime=false / 零仓位系数 / 关掉档位打折时的口径。"""

    def test_market_regime_false_ignores_gate_backfill(self):
        engine = self._engine(universe=DEFENSE_UNIVERSE, top_n=3,
                              market_regime=False, gate_backfill=True)
        with self._patches(DEFENSE_SCORES):
            engine._simulate_day(DAY1)

        self.assertEqual([o["code"] for o in engine.pending_buys],
                         [STOCK_A, STOCK_B, STOCK_C])
        self.assertEqual(engine.gate_backfill_requested, 0)
        self.assertEqual(engine.gate_backfill_added, 0)

    def test_zero_position_scale_makes_backfill_unaffordable(self):
        engine = self._engine(universe=DEFENSE_UNIVERSE, top_n=3,
                              market_regime=True, gate_backfill=True)
        with self._patches(DEFENSE_SCORES), \
                self._patch_regime("防御", position_scale=0.0):
            engine._simulate_day(DAY1)

        # 闸门先把三只个股全拦下；预算被 0 系数压成 0，三只 ETF 全部买不起。
        self.assertEqual(engine.blocked_buys, 3)
        self.assertEqual(engine.gate_backfill_added, 0)
        self.assertEqual(engine.gate_backfill_skipped_unaffordable, 3)
        self.assertEqual(engine.pending_buys, [])

    def test_disabled_position_scale_uses_full_budget(self):
        engine = self._engine(universe=DEFENSE_UNIVERSE, top_n=3,
                              market_regime=True, gate_backfill=True,
                              regime_position_scale=False)
        with self._patches(DEFENSE_SCORES), self._patch_regime("防御"):
            engine._simulate_day(DAY1)

        # regime_position_scale=false 时闸门与回填都用 1.0：预算 20000、
        # 委托不打折 —— 两处共用 `_gate_position_scale` 的直接证据。
        self.assertEqual(engine.gate_backfill_added, 3)
        self.assertEqual(
            [o["position_scale"] for o in engine.pending_buys],
            [1.0, 1.0, 1.0])
        self.assertEqual(engine.scaled_buys, 0)


class GateBackfillMetricsTest(GateBackfillCaseBase):
    """metrics 结构、键序与 `_build_result` 兜底路径。"""

    def test_gate_backfill_metrics_key_order(self):
        engine = self._engine(universe=DEFENSE_UNIVERSE, top_n=3,
                              market_regime=True, gate_backfill=True)
        engine.gate_backfill_requested = 3
        engine.gate_backfill_added = 1
        engine.gate_backfill_skipped_quota = 1
        engine.gate_backfill_skipped_unaffordable = 1
        metrics = self._metrics(engine)

        block = metrics["gate_backfill"]
        self.assertEqual(list(block), [
            "enabled", "requested_slots", "added",
            "skipped_quota", "skipped_unaffordable",
        ])
        self.assertEqual(block, {
            "enabled": True,
            "requested_slots": 3,
            "added": 1,
            "skipped_quota": 1,
            "skipped_unaffordable": 1,
        })
        keys = list(metrics)
        # 紧跟 market_regime（defense_etf 未开启，不占位）。
        self.assertEqual(keys[keys.index("market_regime") + 1],
                         "gate_backfill")

    def test_build_result_fallback_mounts_metrics(self):
        engine = self._engine(market_regime=True, gate_backfill=True)
        # 没有 nav_curve：`_calc_metrics` 返回 {}，走兜底分支。
        result = self._result(engine, status="done")
        self.assertEqual(result["metrics"]["gate_backfill"], {
            "enabled": True,
            "requested_slots": 0,
            "added": 0,
            "skipped_quota": 0,
            "skipped_unaffordable": 0,
        })
        error_result = self._result(engine, status="error", error="boom")
        self.assertIn("gate_backfill", error_result["metrics"])
        keys = list(error_result["metrics"])
        self.assertEqual(keys[keys.index("market_regime") + 1],
                         "gate_backfill")

    def test_default_off_has_no_metrics_key(self):
        engine = self._engine(market_regime=True)
        result = self._result(engine, status="error", error="boom")
        self.assertNotIn("gate_backfill", result["metrics"])
        self.assertNotIn("gate_backfill", self._metrics(engine))


class GateBackfillRerunTest(GateBackfillCaseBase):
    """`run()` 复跑同一实例：四个计数器必须归零后重新累计。"""

    def test_run_resets_counters_between_runs(self):
        engine = self._engine(universe=DEFENSE_UNIVERSE, top_n=3,
                              market_regime=True, gate_backfill=True)
        with self._patches(DEFENSE_SCORES), self._patch_regime("防御"), \
                mock.patch.object(qs, "prefetch_bars", return_value={}), \
                mock.patch.object(bt.BacktestEngine, "_get_trading_days",
                                  return_value=[DAY1, DAY2]), \
                mock.patch.object(bt.BacktestEngine, "_benchmark_metrics",
                                  return_value={}):
            first = engine.run("gate-backfill-run-1")
            # 手动把计数器打脏：第二次 run() 若不归零，added 会是 99 + 3。
            engine.gate_backfill_added = 99
            engine.gate_backfill_skipped_quota = 99
            engine.gate_backfill_skipped_unaffordable = 99
            engine.gate_backfill_requested = 99
            second = engine.run("gate-backfill-run-2")

        # 每天各跑一次：DAY1 回填 3 只；DAY2 三只 ETF 已持仓，缺口 2 个名额
        # 但全序里没有新的可回填标的 → requested = 3 + 2 = 5，added 仍是 3。
        self.assertEqual(first["metrics"]["gate_backfill"]["added"], 3)
        self.assertEqual(second["metrics"]["gate_backfill"]["added"], 3)
        self.assertEqual(
            second["metrics"]["gate_backfill"]["requested_slots"], 5)
        self.assertEqual(
            second["metrics"]["gate_backfill"]["skipped_quota"], 0)


if __name__ == "__main__":
    unittest.main()
