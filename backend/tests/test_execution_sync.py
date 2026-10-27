"""实盘建议 vs MySQL 流水对账（execution_sync）的单元测试。"""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta

from backend.engine import execution_sync as es


def _sig(sid, code, action, when, status=None):
    return {"id": sid, "stock_code": code, "action": action,
            "created_at": when, "exec_status": status}


def _tx(code, side, when, qty=100, price=10.0, tid=1):
    return {"id": tid, "stock_code": code, "trans_type": side,
            "purchase_date": f"{when} 09:35:00", "quantity": qty, "price": price}


class MatchSignalsTest(unittest.TestCase):
    def test_same_day_buy_matches(self):
        got = es.match_signals(
            [_sig(1, "563020", "买入", "2026-10-27 08:52:00")],
            [_tx("563020.SH", "buy", "2026-10-27")])
        self.assertEqual(len(got), 1)
        sid, status, reason = got[0]
        self.assertEqual((sid, status), (1, "filled"))
        self.assertIn("MySQL 流水", reason)

    def test_next_day_still_matches(self):
        got = es.match_signals(
            [_sig(2, "600519", "买入", "2026-10-23 08:52:00")],
            [_tx("600519", "b", "2026-10-26")])
        self.assertEqual([g[1] for g in got], ["filled"])

    def test_outside_window_does_not_match(self):
        got = es.match_signals(
            [_sig(3, "600519", "买入", "2026-10-10 08:52:00")],
            [_tx("600519", "buy", "2026-10-20")])
        self.assertEqual(got, [])

    def test_direction_must_match(self):
        got = es.match_signals(
            [_sig(4, "600519", "卖出", "2026-10-27 08:52:00")],
            [_tx("600519", "buy", "2026-10-27")])
        self.assertEqual(got, [])

    def test_one_transaction_counts_once(self):
        got = es.match_signals(
            [_sig(5, "563020", "买入", "2026-10-27 08:52:00"),
             _sig(6, "563020", "买入", "2026-10-27 09:30:00")],
            [_tx("563020", "buy", "2026-10-27")])
        self.assertEqual([g[0] for g in got], [5])

    def test_unknown_trans_type_ignored(self):
        got = es.match_signals(
            [_sig(7, "600519", "买入", "2026-10-27 08:52:00")],
            [{"id": 1, "stock_code": "600519", "trans_type": "",
              "purchase_date": "2026-10-27", "quantity": 100, "price": 10}])
        self.assertEqual(got, [])


class SyncRealExecutionsTest(unittest.TestCase):
    def _patches(self, signals, txs):
        from unittest import mock
        return (
            mock.patch("backend.storage.list_signals", return_value=signals),
            mock.patch("backend.mysql_db.get_transactions", return_value=txs),
            mock.patch("backend.storage.update_signal_execution"),
        )

    def test_filled_and_pending_counts(self):
        old = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d 08:52:00")
        new = datetime.now().strftime("%Y-%m-%d 08:52:00")
        signals = [_sig(1, "563020", "买入", old), _sig(2, "600519", "买入", new)]
        txs = [_tx("563020", "buy", old[:10])]
        p1, p2, p3 = self._patches(signals, txs)
        with p1, p2, p3 as upd:
            stats = es.sync_real_executions()
        self.assertEqual(stats["checked"], 2)
        self.assertEqual(stats["filled"], 1)
        self.assertEqual(stats["unmatched"], 0)
        self.assertEqual(stats["pending"], 1)
        # 只有对上的那条被写：今天的建议还没走完匹配窗口
        self.assertEqual(upd.call_count, 1)
        self.assertEqual(upd.call_args.args[:2], (1, "filled"))

    def test_recent_signal_stays_pending(self):
        new = datetime.now().strftime("%Y-%m-%d 08:52:00")
        p1, p2, p3 = self._patches([_sig(9, "600519", "买入", new)], [])
        with p1, p2, p3 as upd:
            stats = es.sync_real_executions()
        self.assertEqual(stats["pending"], 1)
        self.assertFalse(upd.called)

    def test_dry_run_does_not_write(self):
        old = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d 08:52:00")
        p1, p2, p3 = self._patches([_sig(1, "563020", "买入", old)],
                                   [_tx("563020", "buy", old[:10])])
        with p1, p2, p3 as upd:
            stats = es.sync_real_executions(dry_run=True)
        self.assertEqual(stats["filled"], 1)
        self.assertFalse(upd.called)

    def test_mysql_unavailable_is_soft(self):
        from unittest import mock
        old = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d 08:52:00")
        with mock.patch("backend.storage.list_signals", return_value=[_sig(1, "563020", "买入", old)]), \
             mock.patch("backend.mysql_db.get_transactions", side_effect=RuntimeError("db down")):
            stats = es.sync_real_executions()
        self.assertFalse(stats["ok"])
        self.assertEqual(stats["checked"], 1)

    def test_not_executed_can_be_upgraded_to_filled(self):
        old = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d 08:52:00")
        sig = _sig(1, "563020", "买入", old, status="not_executed")
        p1, p2, p3 = self._patches([sig], [_tx("563020", "buy", old[:10])])
        with p1, p2, p3 as upd:
            stats = es.sync_real_executions()
        self.assertEqual(stats["filled"], 1)
        self.assertEqual(upd.call_args.args[:2], (1, "filled"))

    def test_blocked_signal_is_not_reconciled(self):
        old = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d 08:52:00")
        blocked = _sig(1, "600519", "买入", old)
        blocked.update({"passed_risk": 0, "decision_stage": "blocked"})
        p1, p2, p3 = self._patches([blocked], [])
        with p1, p2, p3 as upd:
            stats = es.sync_real_executions()
        self.assertEqual(stats["checked"], 0)
        self.assertFalse(upd.called)

    def test_not_executed_requires_settled_window(self):
        # 窗口内（3 天）不判未执行；超过窗口+1 天才判
        for days, expect in ((2, "pending"), (10, "not_executed")):
            when = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d 08:52:00")
            p1, p2, p3 = self._patches([_sig(1, "600519", "买入", when)], [])
            with p1, p2, p3 as upd:
                stats = es.sync_real_executions()
            self.assertEqual(stats["pending"] if expect == "pending" else stats["unmatched"], 1)
            self.assertEqual(upd.called, expect == "not_executed")


if __name__ == "__main__":
    unittest.main()
