"""`market_context` 的落库契约。

生产 15 只候选里只有 1 只走深度分析，其余走快速路径；而「今天处于防御档、
个股会被风控拦下」这条信息原本只注入深度路径 —— 45 条买入里 35 条被风控以
「大盘防御」拦掉。要把「模型知道了才谨慎」与「行情本来就变了」分开，就得
把「这次到底给没给档位」写进数据行。

三态语义：1 = 给了、0 = 明确没给、NULL = 未知（分析失败或历史行）。这里验证
列能补、能写、能读回，且 NULL 不会被写成 0。
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend import models, storage  # noqa: E402


class SignalMarketContextModelTest(unittest.TestCase):
    def test_default_is_none(self):
        sig = models.Signal(
            stock_code="600519", action=models.Action.BUY, confidence=0.7,
            risk_score=50.0, reasoning="x")
        self.assertIsNone(sig.market_context)

    def test_model_dump_carries_flag(self):
        on = models.Signal(
            stock_code="600519", action=models.Action.HOLD, confidence=0.6,
            risk_score=50.0, reasoning="x", market_context=True)
        off = models.Signal(
            stock_code="000858", action=models.Action.HOLD, confidence=0.6,
            risk_score=50.0, reasoning="x", market_context=False)
        self.assertIs(on.model_dump()["market_context"], True)
        self.assertIs(off.model_dump()["market_context"], False)


class SignalMarketContextStorageTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.db = self.tmpdir / "ctx.db"
        self._old_env = os.environ.get("QUANT_DB_PATH")
        os.environ["QUANT_DB_PATH"] = str(self.db)
        storage._SCHEMA_READY = False
        storage.DB_PATH = self.db

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("QUANT_DB_PATH", None)
        else:
            os.environ["QUANT_DB_PATH"] = self._old_env
        storage._SCHEMA_READY = False

    def _save(self, code: str, context=None, reason: str = "x") -> int:
        return storage.save_signal({
            "stock_code": code, "action": "持有", "confidence": 0.5,
            "risk_score": 40.0, "reasoning": reason, "mode": "sim",
            "market_context": context,
        })

    def _column_names(self):
        conn = sqlite3.connect(self.db)
        try:
            return [row[1] for row in conn.execute("PRAGMA table_info(signals)")]
        finally:
            conn.close()

    def test_column_exists_after_first_write(self):
        self._save("601398")
        self.assertIn("market_context", self._column_names())

    def test_column_added_idempotently(self):
        self._save("601398", reason="schema")
        self._save("601398", reason="again")
        names = self._column_names()
        self.assertEqual(names.count("market_context"), 1)

    def test_three_states_round_trip(self):
        self._save("600519", context=True)
        self._save("000858", context=False)
        self._save("601398", context=None)
        rows = {row["stock_code"]: row for row in storage.list_signals(limit=10)}
        self.assertEqual(rows["600519"]["market_context"], 1)
        self.assertEqual(rows["000858"]["market_context"], 0)
        self.assertIsNone(rows["601398"]["market_context"])

    def test_legacy_rows_stay_null_after_migration(self):
        # 先用当前 schema 建库写一行（老版本表就长这样，只是少这一列），
        # 再把这列删掉模拟「升级前的老库」，最后让 storage 重新补列。
        self._save("000001", reason="legacy")
        conn = sqlite3.connect(self.db)
        conn.execute("ALTER TABLE signals DROP COLUMN market_context")
        conn.commit()
        conn.close()

        storage._SCHEMA_READY = False
        self._save("601398", context=True)

        rows = {row["stock_code"]: row for row in storage.list_signals(limit=10)}
        self.assertIn("000001", rows)
        self.assertIsNone(rows["000001"]["market_context"])
        self.assertEqual(rows["601398"]["market_context"], 1)


if __name__ == "__main__":
    unittest.main()
