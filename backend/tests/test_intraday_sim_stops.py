"""盘中止损必须覆盖模拟盘 —— 那是唯一真正会成交的通道。

盘前 08:40 那次止损用的是昨天收盘价，且一天只跑一次。如果盘中止损只盯实盘
（MySQL 持仓），模拟盘持仓盘中跌破 -8% 不会被处理，要等第二天盘前才可能卖出：
「止损」退化成「隔夜再看」。
"""
import sys
import types
import unittest
from types import SimpleNamespace
from unittest import mock

from backend import scheduler as sch


def fake_ws():
    mod = types.ModuleType("backend.ws")
    mod.broadcast = lambda data: None
    return mock.patch.dict(sys.modules, {"backend.ws": mod})


def _sig(code, action="卖出"):
    return SimpleNamespace(
        stock_code=code, action=action,
        model_dump=lambda: {"stock_code": code, "action": action,
                            "reasoning": "触发止损", "mode": "sim"},
    )


class SimIntradayStopTest(unittest.TestCase):
    def setUp(self):
        sch._stop_alerted.clear()   # 当日去重表是模块级状态，别跨用例串味

    def _patches(self, positions, signals, orders, scan_book=None):
        engine = mock.Mock()
        engine.stop_scan = scan_book or {"holdings": len(positions),
                                         "priced": len(positions),
                                         "unpriced": [], "cost_missing": []}
        engine.generate_stop_signals.return_value = signals
        paper = mock.Mock()
        paper.place_order.side_effect = orders
        return [
            fake_ws(),
            mock.patch("backend.storage.list_positions", return_value=positions),
            mock.patch("backend.storage.save_signal", return_value=11),
            mock.patch("backend.engine.risk.RiskEngine", return_value=engine),
            mock.patch("backend.engine.paper.PaperEngine", return_value=paper),
            mock.patch.object(sch, "_get_available_qty", return_value=100),
            mock.patch.object(sch, "_enrich_signal_decision",
                              side_effect=lambda d, *a, **k: d),
            mock.patch.object(sch, "_report_stop_scan"),
            mock.patch("backend.ws.broadcast"),
            mock.patch("backend.engine.email_sender.send_stop_alert"),
        ]

    def _run(self, positions, signals, orders, scan_book=None):
        patches = self._patches(positions, signals, orders, scan_book)
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with mock.patch.object(sch, "_check_intraday_stops_real", return_value={}):
            return sch._check_intraday_stops()

    def test_sim_stop_is_actually_sold_midday(self):
        scan = self._run([{"stock_code": "510050", "available": 100}],
                         [_sig("510050")], [{"status": "filled"}])
        sim = scan["sim"]
        self.assertEqual(sim["triggered"], 1)
        self.assertEqual(sim["holdings"], 1)

    def test_no_positions_is_a_quiet_legal_state(self):
        scan = self._run([], [], [])
        self.assertEqual(scan["sim"]["holdings"], 0)
        self.assertEqual(scan["sim"]["triggered"], 0)

    def test_second_call_same_day_does_not_double_sell(self):
        self._run([{"stock_code": "510050", "available": 100}],
                  [_sig("510050")], [{"status": "filled"}])
        scan2 = self._run([{"stock_code": "510050", "available": 100}],
                          [_sig("510050")], [{"status": "filled"}])
        self.assertEqual(scan2["sim"]["triggered"], 0)

    def test_unpriced_sim_holding_is_reported(self):
        scan = self._run([{"stock_code": "510050", "available": 100}], [],
                         [], scan_book={"holdings": 1, "priced": 0,
                                       "unpriced": ["510050"], "cost_missing": []})
        self.assertEqual(scan["sim"]["unpriced"], ["510050"])

    def test_real_failure_still_propagates(self):
        for p in self._patches([], [], []):
            p.start()
            self.addCleanup(p.stop)
        with mock.patch.object(sch, "_check_intraday_stops_real",
                               side_effect=RuntimeError("账本不可用")):
            with self.assertRaises(RuntimeError):
                sch._check_intraday_stops()


class StopAlertKeyModeTest(unittest.TestCase):
    def test_alert_key_carries_mode(self):
        from backend import alerts
        emitted = []
        with mock.patch.object(alerts, "emit",
                               side_effect=lambda a: emitted.extend(a) or a):
            sch._report_stop_scan({"holdings": 2, "priced": 1,
                                   "unpriced": ["510050"]}, mode="sim")
        self.assertEqual(emitted[0].key, "risk:stop_unpriced:sim")
        self.assertIn("模拟盘", emitted[0].title)


if __name__ == "__main__":
    unittest.main(verbosity=2)
