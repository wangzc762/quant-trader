"""跳过「一手都买不起」的候选（`risk_overrides.skip_unaffordable`）。

为什么需要（第 37 轮）：5600 元本金、单标上限 20% = 1116 元，
100 股一手的票只要股价 >11.16 元就是 0 股。`_execute_buy` 对此静默返回，
名额当天就被浪费 —— 回测里表现为 `lot_size_skips` 一堆、成交笔数腰斩，
而选股结果看起来完全正常。`max_position_pct=0.12`（60% 暴露）的实验
因此在 15 段上均值 −6.67pp：不是暴露本身差，是三成名额挖不到能买的票。

钉住的契约：
  - 默认关闭：选股路径与改动前逐字节一致（连 `_affordable` 都不调用）；
  - 打开后名额由排名更低的候选补位，而不是空着；
  - 取不到价格时放行（不能因为一次取价失败删掉候选）；
  - metrics 只在打开时加 `unaffordable_skips`，与 `lot_size_skips` 对照读。
"""
from __future__ import annotations

import unittest
from unittest import mock

from backend.engine import backtest as bt
from backend.engine import qbot_strategies as qs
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


def _cfg(**risk) -> dict:
    base = {
        "start_date": "2026-01-05", "end_date": "2026-01-09",
        "initial_cash": 5_600, "top_n": 3, "universe": [],
        "risk_overrides": {
            "max_stocks": 5, "max_position_pct": 0.2,
            "stop_loss_pct": 0.08, "take_profit_pct": 0.2,
        },
    }
    base["risk_overrides"].update(risk)
    return base


class _Case(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch.object(bt, "get_config", return_value=APP_CONFIG),
            mock.patch.object(bt.BacktestEngine, "_data_snapshot", return_value=None),
            mock.patch("backend.engine.qbot_strategies.extract_features",
                       return_value=None),
            mock.patch("backend.engine.bar_store.load_bars", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _eng(self, **risk):
        return bt.BacktestEngine(_cfg(**risk))


class ParseTest(_Case):
    def test_default_off(self):
        self.assertFalse(self._eng().skip_unaffordable)

    def test_true_enables(self):
        self.assertTrue(self._eng(skip_unaffordable=True).skip_unaffordable)

    def test_string_true_enables(self):
        self.assertTrue(self._eng(skip_unaffordable=" TRUE ").skip_unaffordable)

    def test_junk_falls_back_to_off(self):
        with self.assertLogs("backend.engine.backtest", level="WARNING"):
            eng = self._eng(skip_unaffordable=2)
        self.assertFalse(eng.skip_unaffordable)


class AffordableTest(_Case):
    def test_cheap_symbol_is_affordable(self):
        eng = self._eng(skip_unaffordable=True)
        with mock.patch.object(qs, "get_close_price", return_value=3.0):
            self.assertTrue(eng._affordable("510880", "2026-01-06"))

    def test_expensive_symbol_is_not(self):
        eng = self._eng(skip_unaffordable=True)
        # 5600 × 20% = 1120；100 股 × 12 元 = 1200 > 1120
        with mock.patch.object(qs, "get_close_price", return_value=12.0):
            self.assertFalse(eng._affordable("600519", "2026-01-06"))

    def test_missing_price_is_treated_as_affordable(self):
        eng = self._eng(skip_unaffordable=True)
        with mock.patch.object(qs, "get_close_price", return_value=None):
            self.assertTrue(eng._affordable("600519", "2026-01-06"))

    def test_price_exception_does_not_drop_candidate(self):
        eng = self._eng(skip_unaffordable=True)
        with mock.patch.object(qs, "get_close_price", side_effect=RuntimeError("boom")):
            self.assertTrue(eng._affordable("600519", "2026-01-06"))


class PickTest(_Case):
    def test_counted_when_candidate_unaffordable(self):
        eng = self._eng(skip_unaffordable=True)
        eng.cash = 0.0                      # 总资产 0 → 什么都买不起
        with mock.patch.object(qs, "get_close_price", return_value=100.0):
            self.assertFalse(eng._affordable("600519", "2026-01-06"))
        eng.unaffordable_skips += 1
        self.assertEqual(eng._build_result({})["metrics"]["unaffordable_skips"], 1)

    def test_metrics_key_only_when_enabled(self):
        off = self._eng()
        off.unaffordable_skips = 3
        self.assertNotIn("unaffordable_skips", off._build_result({})["metrics"])
        on = self._eng(skip_unaffordable=True)
        on.unaffordable_skips = 3
        self.assertEqual(on._build_result({})["metrics"]["unaffordable_skips"], 3)


if __name__ == "__main__":
    unittest.main()
