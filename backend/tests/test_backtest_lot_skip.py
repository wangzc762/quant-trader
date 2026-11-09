"""买不起一手的静默缺口：`lot_size_skips` / `cash_skips`。

背景（2026-11-09）：这套回测在**真实资金**口径（total_assets 5,582 元、单标上限
20% = 1,116 元）上跑 15 段滚动窗口时发现，凡是股价 > 11.16 元的票，`int(1,116 /
price / 100) * 100` 直接算出 0 股 —— `_execute_buy` 于是 `return`，仓位没建起来，
但候选日台账里那只票仍记成 `buyable`。台账与成交对不上，事后无论怎么翻 orders
都看不出「有多少机会是被一手门槛吃掉的」。

小账户上这不是边角情况：main 板个股中位价 10~15 元，一半以上买不起一手；ETF
（0.3~3 元）反而随便买。这正是实盘组合被机械推向 ETF 的第二条通道（第一条是
技术分的截面量纲差）。

口径：
- `lot_size_skips`：按仓位上限算出来的股数为 0（= 上限金额买不起一手）。
- `cash_skips`：`qty` 本来 > 0，但现金不足、按现金重算后为 0（或连手续费都不够）。
- 两者都只在**真的发生**时进 metrics：没发生过时键表与改动前逐字节一致
  （若干测试对精确键表断言）。
"""
from __future__ import annotations

import unittest
from unittest import mock

from backend.engine import backtest as bt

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


def _cfg(**overrides):
    cfg = {
        "start_date": "2026-01-05", "end_date": "2026-01-09",
        "initial_cash": 5600.0, "top_n": 3,
        "universe": ["510300", "600519"],
        "risk_overrides": {
            "max_stocks": 5, "max_position_pct": 0.2,
            "stop_loss_pct": 0.5, "take_profit_pct": 0.5,
        },
    }
    cfg.update(overrides)
    return cfg


class BuySkipCounterTest(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch.object(bt, "get_config", return_value=APP_CONFIG),
            # 引擎初始化会查 Mongo 记一份数据快照；测试进程一次库都不碰。
            mock.patch.object(bt.BacktestEngine, "_data_snapshot",
                              return_value=None),
            # 成交后要抽技术特征喂 Umpire；本机没库，抽特征会卡在 Mongo 超时。
            mock.patch("backend.engine.qbot_strategies.extract_features",
                       return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _engine(self, **overrides):
        return bt.BacktestEngine(_cfg(**overrides))

    def test_high_price_counts_lot_size_skip(self):
        # 5,600 × 20% = 1,120 → 50 元的票一手 5,000 元，一股都买不起。
        eng = self._engine()
        eng._execute_buy("600519", 50.0, "2026-01-05", 0.9)
        self.assertEqual(eng.lot_size_skips, 1)
        self.assertEqual(eng.cash_skips, 0)
        self.assertNotIn("600519", eng.positions)
        self.assertEqual(eng.cash, 5600.0)

    def test_affordable_price_buys_and_counts_nothing(self):
        # 3 元的 ETF：1,120 元 → 300 股（3 手），正好在上限内。
        eng = self._engine()
        eng._execute_buy("510300", 3.0, "2026-01-05", 0.9)
        self.assertEqual(eng.lot_size_skips, 0)
        self.assertEqual(eng.cash_skips, 0)
        self.assertIn("510300", eng.positions)
        self.assertEqual(eng.positions["510300"]["quantity"], 300)

    def test_cash_shortfall_counts_cash_skip(self):
        # 上限按总资产 400 × 100% 能买 400 股，但现金只够 400 元、加上 5 元
        # 最低佣金就不够了 —— 按现金重算仍是 400 股，第二次判定失败。
        eng = self._engine(initial_cash=400.0)
        eng.max_position_pct = 1.0
        eng._execute_buy("510300", 1.0, "2026-01-05", 0.9)
        self.assertEqual(eng.lot_size_skips, 0)
        self.assertEqual(eng.cash_skips, 1)
        self.assertNotIn("510300", eng.positions)

    def test_metrics_only_carry_counters_when_used(self):
        quiet = self._engine()
        quiet.nav_curve = [
            {"nav": 1.0, "total_assets": 5600.0, "daily_return": 0.0},
            {"nav": 1.01, "total_assets": 5656.0, "daily_return": 0.01},
        ]
        with mock.patch.object(bt.BacktestEngine, "_benchmark_metrics",
                               return_value={}):
            metrics = quiet._calc_metrics()
        self.assertNotIn("lot_size_skips", metrics)
        self.assertNotIn("cash_skips", metrics)

        noisy = self._engine()
        noisy.nav_curve = quiet.nav_curve
        noisy._execute_buy("600519", 50.0, "2026-01-05", 0.9)
        with mock.patch.object(bt.BacktestEngine, "_benchmark_metrics",
                               return_value={}):
            metrics = noisy._calc_metrics()
        self.assertEqual(metrics["lot_size_skips"], 1)
        self.assertNotIn("cash_skips", metrics)


if __name__ == "__main__":
    unittest.main()
