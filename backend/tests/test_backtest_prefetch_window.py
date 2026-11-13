"""离线 + 只读的预取窗口必须截止到回测结束日，而不是"今天"。

背景（2026-11-13）：离线跑批里 776 只池子有 382 只被判 missing —— 它们的帧停在
冻结快照那天（2026-11-05），而 `fetch_end` 取的是 `max(end, today)`，于是
`_covers()` 的 `date >= end_slack` 永远不成立，整批标的被 skip。离线口径因此
静默用了一个只有 394 只的池子，和在线口径（联网补齐那 382 只）不可比。
"""

import unittest
from datetime import datetime
from unittest import mock

import backend.engine.backtest as bt
import backend.engine.qbot_strategies as qs

END = "2024-07-01"


def _engine() -> bt.BacktestEngine:
    cfg = {
        "initial_cash": 5600,
        "top_n": 3,
        "max_stocks": 5,
        "risk_overrides": {},
        "codes": ["600000"],
        "start_date": "2024-01-01",
        "end_date": END,
        "prefetch_write": False,
    }
    engine = bt.BacktestEngine(cfg)
    engine.prefetch_write = False
    return engine


class OfflinePrefetchWindowTest(unittest.TestCase):
    def test_offline_readonly_stops_at_window_end(self):
        engine = _engine()
        with mock.patch.object(qs, "bars_offline", return_value=True), \
                mock.patch.object(qs, "prefetch_bars", return_value={}) as prefetch, \
                mock.patch.object(bt.BacktestEngine, "_get_trading_days", return_value=[]):
            engine.run("t-offline")
        self.assertTrue(prefetch.called)
        self.assertEqual(prefetch.call_args[0][2], END)

    def test_online_keeps_fetching_up_to_today(self):
        engine = _engine()
        with mock.patch.object(qs, "bars_offline", return_value=False), \
                mock.patch.object(qs, "prefetch_bars", return_value={}) as prefetch, \
                mock.patch.object(bt.BacktestEngine, "_get_trading_days", return_value=[]):
            engine.run("t-online")
        today = datetime.now().strftime("%Y-%m-%d")
        self.assertEqual(prefetch.call_args[0][2], max(END, today))

    def test_offline_with_write_still_extends_to_today(self):
        """write=True 会把帧写进库/共享缓存，仍按老规则拉到今天。"""
        engine = _engine()
        engine.prefetch_write = True
        with mock.patch.object(qs, "bars_offline", return_value=True), \
                mock.patch.object(qs, "prefetch_bars", return_value={}) as prefetch, \
                mock.patch.object(bt.BacktestEngine, "_get_trading_days", return_value=[]):
            engine.run("t-offline-write")
        today = datetime.now().strftime("%Y-%m-%d")
        self.assertEqual(prefetch.call_args[0][2], max(END, today))


if __name__ == "__main__":
    unittest.main()
