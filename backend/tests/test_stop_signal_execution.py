"""止损信号的成交结果也要记账（2026-10-23 续）。

模拟盘止损卖出原来同样不看撮合结果；更糟的是 `qty <= 0` 时连订单都不生成
（无持仓 / T+1 未解禁），信号却写着「止损触发 / 卖出 / 风控通过」。
"""

import inspect
import unittest
from unittest.mock import patch

from backend import scheduler


class StopSignalExecutionTest(unittest.TestCase):
    def test_stop_signals_record_execution(self):
        src = inspect.getsource(scheduler._run_pre_market_impl)
        # 止损段 + 逐只分析段都要记
        self.assertGreaterEqual(src.count("_record_execution("), 2)

    def test_missing_order_is_recorded_as_rejected(self):
        sig = {"mode": "sim", "stock_code": "510880", "action": "卖出"}
        with patch("backend.storage.update_signal_execution") as upd:
            scheduler._record_execution(sig, 7, None, "可卖数量为 0，未下单")
        self.assertEqual(sig["exec_status"], "rejected")
        self.assertIn("可卖数量为 0", sig["exec_reason"])
        upd.assert_called_once_with(7, "rejected", "可卖数量为 0，未下单")

    def test_filled_order_records_status(self):
        sig = {"mode": "sim", "stock_code": "510880", "action": "买入"}
        with patch("backend.storage.update_signal_execution") as upd:
            scheduler._record_execution(
                sig, 8, {"status": "filled", "price": 3.2, "quantity": 100}, "x")
        self.assertEqual(sig["exec_status"], "filled")
        self.assertIsNone(sig["exec_reason"])
        upd.assert_called_once_with(8, "filled", None)

    def test_rejected_order_keeps_reason(self):
        sig = {"mode": "sim", "stock_code": "510880", "action": "买入"}
        with patch("backend.storage.update_signal_execution"):
            scheduler._record_execution(
                sig, 9, {"status": "rejected", "reason": "资金不足"}, "x")
        self.assertEqual(sig["exec_status"], "rejected")
        self.assertEqual(sig["exec_reason"], "资金不足")


if __name__ == "__main__":
    unittest.main(verbosity=2)
