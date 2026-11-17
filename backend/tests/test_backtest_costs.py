"""过路费自证：顶层配置键 `track_costs` → `metrics["costs"]`。

背景（2026-11-17）：回测报告一直只给收益/回撤，不给「这轮到底交了多少手续费」。
同一个策略换到小账户上，5 元最低佣金 + 卖出印花税足以把纸面 alpha 吃光，但
orders 里要逐笔加总才知道；跑几十段滚动窗口时没人会手工加。

口径（下游脚本按这个读，键序固定）：
- `track_costs` 默认 False。关闭时 orders / nav_curve / metrics **逐字节不变**，
  不出现任何新键 —— 若干既有测试对精确键表断言，不能破。
- 开启时 metrics 只多一个 `costs`：
  `{"commission": round(x, 2), "stamp_duty": round(x, 2), "total": round(x, 2)}`，
  键序 commission → stamp_duty → total；`total` 用已 round 的两数相加再 round。
- 累加的是**订单里记的数**（买入/卖出佣金都含 `commission_min` 生效后的金额，
  印花税只对卖出计），因此
  `costs["commission"] == round(sum(o["commission"] for o in orders), 2)`、
  `costs["stamp_duty"] == round(sum(o["stamp_duty"] for o in orders), 2)` 严格成立。
- `_close_all_positions` 的收尾清仓也走 `_execute_sell`，那笔钱真花出去了，计入。
- 无成交时 costs 仍是三个 0.0（开启时恒定存在，不省略）；`_build_result` 的
  error 兜底路径同样挂 costs（还没跑就是全 0）。

夹具照抄 `test_backtest_lot_skip.py` / `test_backtest_candidate_days.py`：
`extract_features`、`_data_snapshot`、`backend.config.get_config`、`bar_store`
全部打桩 —— 本机没有 Mongo，不桩的话每个用例会卡 5 秒 DNS 超时。
"""
from __future__ import annotations

import json
import unittest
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

DAYS = ["2026-01-05", "2026-01-06"]


def _cfg(**overrides):
    cfg = {
        "start_date": "2026-01-05", "end_date": "2026-01-06",
        "initial_cash": 5600.0, "top_n": 1,
        "universe": ["600519"],
        "risk_overrides": {
            "max_stocks": 5, "max_position_pct": 0.2,
            # 拉宽止损/止盈，避免第 2 天收盘就触发离场：本文件只关心「买 + 收尾平仓」
            # 这两笔，不想让止损/止盈的 pending_sell 把路径变复杂。
            "stop_loss_pct": 0.5, "take_profit_pct": 0.5,
        },
    }
    cfg.update(overrides)
    return cfg


class TrackCostsTest(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch.object(bt, "get_config", return_value=APP_CONFIG),
            # 卖出要算印花税，`stamp_duty_rate_for` 走 backend.config.get_config
            # （YAML + Mongo 用户配置），不桩会卡库。
            mock.patch("backend.config.get_config", return_value=APP_CONFIG),
            # 引擎初始化会查 Mongo 记一份数据快照；测试进程一次库都不碰。
            mock.patch.object(bt.BacktestEngine, "_data_snapshot",
                              return_value=None),
            # 成交后要抽技术特征喂 Umpire；本机没库，抽特征会卡在 Mongo 超时。
            mock.patch("backend.engine.qbot_strategies.extract_features",
                       return_value=None),
            # 沪深300 基准：取不到时返回 None，`_benchmark_metrics` 会落 None 值。
            mock.patch("backend.engine.bar_store.load_bars", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _engine(self, **overrides):
        return bt.BacktestEngine(_cfg(**overrides))

    def _run(self, eng, score=0.9):
        """跑一轮 2 天回测：day1 收盘选股 → day2 开盘 10 元成交 → 收尾清仓。"""
        fake = {"score": score, "signals": [], "evaluable": True}
        with (
            mock.patch.object(bt, "evaluate_symbol",
                              side_effect=lambda *a, **k: dict(fake)),
            mock.patch.object(qs, "get_open_price", return_value=10.0),
            mock.patch.object(qs, "get_close_price", return_value=10.0),
            mock.patch.object(qs, "prefetch_bars", lambda *a, **k: None),
            mock.patch.object(bt.BacktestEngine, "_get_trading_days",
                              return_value=list(DAYS)),
        ):
            return eng.run("cost-test")

    # ── 默认关闭 ────────────────────────────────────────────────
    def test_default_off_has_no_costs_key(self):
        result = self._run(self._engine())
        self.assertEqual(result["status"], "done")
        # 先确认这条路径真的有成交，否则「没有 costs」可能只是因为没跑起来。
        self.assertEqual([o["action"] for o in result["orders"]], ["买入", "卖出"])
        self.assertNotIn("costs", result["metrics"])

    # ── 开启 + 无成交 ───────────────────────────────────────────
    def test_on_without_fills_is_all_zero_in_fixed_order(self):
        result = self._run(self._engine(track_costs=True), score=0.4)
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["orders"], [])
        costs = result["metrics"]["costs"]
        # 键序是契约的一部分：下游可能按 list(costs) 直接写表头。
        self.assertEqual(list(costs), ["commission", "stamp_duty", "total"])
        self.assertEqual(
            costs,
            {"commission": 0.0, "stamp_duty": 0.0, "total": 0.0},
        )
        self.assertTrue(all(isinstance(v, float) for v in costs.values()))

    # ── 开启 + 有成交 ───────────────────────────────────────────
    def test_on_with_fills_matches_order_fields(self):
        result = self._run(self._engine(track_costs=True))
        orders = result["orders"]
        self.assertEqual([o["action"] for o in orders], ["买入", "卖出"])
        # 收尾清仓那笔确实走的是 `_close_all_positions`，不能漏计。
        self.assertEqual(orders[-1]["reason"], "回测结束平仓")

        costs = result["metrics"]["costs"]
        expected_commission = round(
            sum(o["commission"] for o in orders), 2)
        expected_duty = round(sum(o["stamp_duty"] for o in orders), 2)
        self.assertEqual(costs["commission"], expected_commission)
        self.assertEqual(costs["stamp_duty"], expected_duty)
        self.assertEqual(
            costs["total"], round(expected_commission + expected_duty, 2))

        # 具体数：买 1000 元、卖 1000 元，两笔各 5 元最低佣金；
        # 600519 是个股，卖出印花税 1000 × 0.1% = 1.0。
        self.assertEqual(
            costs,
            {"commission": 10.0, "stamp_duty": 1.0, "total": 11.0},
        )

    # ── 5 元最低佣金 ────────────────────────────────────────────
    def test_minimum_commission_is_five_yuan(self):
        # 510300 单价 1 元：5600 × 20% = 1120 元 → 1100 股（11 手）。
        # 3bp = 0.33 元，低于最低佣金，必须记 5.0。
        eng = self._engine(track_costs=True)
        eng._execute_buy("510300", 1.0, "2026-01-05", 0.9)
        self.assertEqual(len(eng.orders), 1)
        order = eng.orders[0]
        self.assertEqual(order["quantity"], 1100)
        self.assertEqual(order["amount"], 1100.0)
        self.assertEqual(order["commission"], 5.0)
        self.assertNotEqual(order["commission"], round(1100 * 0.0003, 2))
        self.assertEqual(
            eng._costs_metrics(),
            {"commission": 5.0, "stamp_duty": 0.0, "total": 5.0},
        )

    # ── 同一实例连跑两次 ────────────────────────────────────────
    def test_two_runs_on_same_instance_do_not_accumulate(self):
        eng = self._engine(track_costs=True)
        first = self._run(eng)
        self.assertEqual(
            first["metrics"]["costs"],
            {"commission": 10.0, "stamp_duty": 1.0, "total": 11.0},
        )
        # 收尾清仓已经把持仓清空，第二轮是干净的起点。
        self.assertEqual(eng.positions, {})
        first_n = len(first["orders"])

        second = self._run(eng)
        costs = second["metrics"]["costs"]
        self.assertEqual(
            costs,
            {"commission": 10.0, "stamp_duty": 1.0, "total": 11.0},
        )
        self.assertNotEqual(costs["total"], 22.0)
        # 第二轮的成本只对应第二轮新增的订单，而不是两轮总和。
        second_orders = second["orders"][first_n:]
        self.assertEqual(len(second_orders), 2)
        self.assertEqual(
            costs["commission"],
            round(sum(o["commission"] for o in second_orders), 2),
        )
        self.assertEqual(
            costs["stamp_duty"],
            round(sum(o["stamp_duty"] for o in second_orders), 2),
        )

    # ── error 兜底路径 ──────────────────────────────────────────
    def test_error_result_has_zero_costs_when_tracking(self):
        eng = self._engine(track_costs=True)
        result = eng._build_result("error", "boom")
        self.assertEqual(result["status"], "error")
        self.assertEqual(
            result["metrics"]["costs"],
            {"commission": 0.0, "stamp_duty": 0.0, "total": 0.0},
        )

    def test_error_result_reflects_fills_already_made(self):
        # error 兜底挂的是同一个 `_costs_metrics()`，不是硬编码全 0。
        eng = self._engine(track_costs=True)
        eng._execute_buy("510300", 1.0, "2026-01-05", 0.9)
        result = eng._build_result("error", "boom")
        self.assertEqual(
            result["metrics"]["costs"],
            {"commission": 5.0, "stamp_duty": 0.0, "total": 5.0},
        )

    def test_error_result_has_no_costs_when_off(self):
        result = self._engine()._build_result("error", "boom")
        self.assertNotIn("costs", result["metrics"])

    # ── 关闭时其余字段逐字节不变 ────────────────────────────────
    def test_tracking_does_not_change_orders_nav_or_other_metrics(self):
        off = self._run(self._engine())
        on = self._run(self._engine(track_costs=True))

        self.assertEqual(off["orders"], on["orders"])
        self.assertEqual(off["nav_curve"], on["nav_curve"])

        on_metrics = dict(on["metrics"])
        self.assertEqual(list(on_metrics["costs"]),
                         ["commission", "stamp_duty", "total"])
        on_metrics.pop("costs")
        self.assertEqual(set(on_metrics), set(off["metrics"]))
        # 值也要一致：开启跟踪不能悄悄改收益/回撤/成交笔数。
        self.assertEqual(
            json.dumps(off["metrics"], sort_keys=True, default=str),
            json.dumps(on_metrics, sort_keys=True, default=str),
        )

    # ── 印花税按标的类型（ETF 免征）────────────────────────────
    def test_etf_sell_has_no_stamp_duty(self):
        result = self._run(self._engine(track_costs=True,
                                        universe=["510300"]))
        orders = result["orders"]
        self.assertEqual([o["action"] for o in orders], ["买入", "卖出"])
        self.assertEqual(orders[-1]["stamp_duty"], 0.0)
        self.assertEqual(
            result["metrics"]["costs"],
            {"commission": 10.0, "stamp_duty": 0.0, "total": 10.0},
        )


if __name__ == "__main__":
    unittest.main()
