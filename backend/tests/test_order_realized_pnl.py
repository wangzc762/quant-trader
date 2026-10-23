"""卖出必须留下「这笔赚了多少」——否则台账只能靠现金倒推。

2026-10-23 实测：买入 1000 份 @3.308（佣金 5 元）→ 摊薄成本 3.313；
卖出 1000 份 @3.307（佣金 5 元）。现金净变化 -11 元，而 orders 表里
没有任何一列记着这 -11 是怎么来的。
"""

import importlib
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import backend.storage as st


def _reload_storage(path: Path):
    with patch.dict(os.environ, {"QUANT_DB_PATH": str(path)}):
        return importlib.reload(st)


class OrderRealizedPnlSchemaTest(unittest.TestCase):
    def tearDown(self):
        st._SCHEMA_READY = False
        importlib.reload(st)

    def test_new_table_has_realized_pnl(self):
        mod = _reload_storage(Path(tempfile.mkdtemp()) / "a.db")
        mod.init_db()
        with mod.get_conn() as conn:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(orders)")}
        self.assertIn("realized_pnl", cols)

    def test_old_table_gets_column_added(self):
        path = Path(tempfile.mkdtemp()) / "old.db"
        conn = sqlite3.connect(str(path))
        conn.execute("""CREATE TABLE orders(
            id INTEGER PRIMARY KEY AUTOINCREMENT, signal_id INTEGER,
            stock_code TEXT NOT NULL, action TEXT NOT NULL, price REAL NOT NULL,
            quantity INTEGER NOT NULL, amount REAL NOT NULL,
            commission REAL NOT NULL, stamp_duty REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending', filled_at TEXT,
            reject_reason TEXT, created_at TEXT)""")
        conn.commit()
        conn.close()

        mod = _reload_storage(path)
        mod.init_db()
        with mod.get_conn() as c:
            cols = {r["name"] for r in c.execute("PRAGMA table_info(orders)")}
        self.assertIn("realized_pnl", cols)


class SaveOrderRealizedPnlTest(unittest.TestCase):
    def setUp(self):
        self.mod = _reload_storage(Path(tempfile.mkdtemp()) / "b.db")
        self.mod.init_db()

    def tearDown(self):
        st._SCHEMA_READY = False
        importlib.reload(st)

    def test_value_persisted(self):
        self.mod.save_order({"stock_code": "510880", "action": "卖出", "price": 3.307,
                             "quantity": 1000, "amount": 3307.0, "commission": 5.0,
                             "stamp_duty": 0.0, "realized_pnl": -11.0,
                             "status": "filled"})
        rows = self.mod.list_orders()
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["realized_pnl"], -11.0, places=2)

    def test_buy_orders_leave_it_null(self):
        self.mod.save_order({"stock_code": "510880", "action": "买入", "price": 3.308,
                             "quantity": 1000, "amount": 3308.0, "commission": 5.0,
                             "stamp_duty": 0.0, "status": "filled"})
        self.assertIsNone(self.mod.list_orders()[0]["realized_pnl"])


class PaperRoundTripRealizedTest(unittest.TestCase):
    """买 1000 @3.0 → 卖 1000 @3.1，已实现盈亏 = 到账 - 含费成本。"""

    def setUp(self):
        self.mod = _reload_storage(Path(tempfile.mkdtemp()) / "c.db")
        self.mod.init_db()

    def tearDown(self):
        st._SCHEMA_READY = False
        importlib.reload(st)

    def test_round_trip_pnl(self):
        from backend.engine import paper as paper_mod
        from backend.models import Action

        cfg = {"matching": {"commission_rate": 0.0003, "commission_min": 5.0,
                            "stamp_duty_rate": 0.0005, "lot_size": 100,
                            "price_mode": "last"}}
        with patch.object(paper_mod, "get_config", return_value=cfg), \
             patch.object(paper_mod, "get_price_limits", return_value=(0, 0)), \
             patch.object(paper_mod, "get_quote", return_value={"price": 3.0,
                                                                "prev_close": 3.0,
                                                                "bid1": 3.0, "ask1": 3.0}):
            eng = paper_mod.PaperEngine()
            sid = self.mod.save_signal({"stock_code": "510880", "action": "买入",
                                        "confidence": 0.7, "risk_score": 1.0,
                                        "reasoning": "探针", "mode": "sim"})
            r1 = eng.place_order(sid, "510880", Action.BUY, 1000)
            self.assertEqual(r1["status"], "filled")
            pos = self.mod.list_positions()[0]
            cost_basis = pos["cost_price"] * 1000
            # T+1 解锁
            self.mod.upsert_position("510880", 1000, 1000, pos["cost_price"], pos.get("buy_date"))

        with patch.object(paper_mod, "get_config", return_value=cfg), \
             patch.object(paper_mod, "get_price_limits", return_value=(0, 0)), \
             patch.object(paper_mod, "get_quote", return_value={"price": 3.1,
                                                                "prev_close": 3.0,
                                                                "bid1": 3.1, "ask1": 3.1}):
            eng = paper_mod.PaperEngine()
            sid2 = self.mod.save_signal({"stock_code": "510880", "action": "卖出",
                                         "confidence": 0.9, "risk_score": 0.2,
                                         "reasoning": "探针卖", "mode": "sim"})
            r2 = eng.place_order(sid2, "510880", Action.SELL, 1000)
            self.assertEqual(r2["status"], "filled")
            self.assertIn("realized_pnl", r2)

        rows = {r["action"]: r for r in self.mod.list_orders()}
        sell = rows["卖出"]
        expected = sell["amount"] - sell["commission"] - sell["stamp_duty"] - cost_basis
        expected_rt = round(expected, 2)
        self.assertAlmostEqual(sell["realized_pnl"], expected_rt, places=2)
        self.assertAlmostEqual(r2["realized_pnl"], expected_rt, places=2)
        self.assertGreater(expected_rt, 0)   # 3.0 → 3.1 应当赚


if __name__ == "__main__":
    unittest.main()
