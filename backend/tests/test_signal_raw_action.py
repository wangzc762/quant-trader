"""`raw_action` / `raw_confidence` 的落库契约。

规则改写（`enforce_floor` / `enforce_ceiling`）会覆盖 `action` 与 `confidence`，
模型原判只留在 `reasoning` 里 —— 这让「模型判得准不准」无法按结构统计。
这里验证：两列能补、能写、能读回，历史行保持 NULL。
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend import models, storage  # noqa: E402


class SignalRawActionModelTest(unittest.TestCase):
    def test_model_has_optional_raw_fields(self):
        sig = models.Signal(
            stock_code="600519", action=models.Action.BUY, confidence=0.7,
            risk_score=50.0, reasoning="x")
        self.assertIsNone(sig.raw_action)
        self.assertIsNone(sig.raw_confidence)

    def test_model_dump_carries_raw_fields(self):
        sig = models.Signal(
            stock_code="600519", action=models.Action.BUY, confidence=0.7,
            risk_score=50.0, reasoning="x",
            raw_action="持有", raw_confidence=0.58)
        dumped = sig.model_dump()
        self.assertEqual(dumped["raw_action"], "持有")
        self.assertEqual(dumped["raw_confidence"], 0.58)


class SignalRawActionStorageTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.db = self.tmpdir / "raw.db"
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

    def _ensure_schema(self):
        storage.save_signal({
            "stock_code": "601398", "action": "持有", "confidence": 0.5,
            "risk_score": 40.0, "reasoning": "schema", "mode": "sim",
        })

    def test_column_added_idempotently(self):
        storage.save_signal({
            "stock_code": "601398", "action": "持有", "confidence": 0.5,
            "risk_score": 40.0, "reasoning": "schema", "mode": "sim",
        })
        storage.save_signal({
            "stock_code": "601398", "action": "持有", "confidence": 0.5,
            "risk_score": 40.0, "reasoning": "again", "mode": "sim",
        })
        conn = sqlite3.connect(self.db)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(signals)")]
        conn.close()
        self.assertIn("raw_action", cols)
        self.assertIn("raw_confidence", cols)

    def test_roundtrip(self):
        signal_id = storage.save_signal({
            "stock_code": "600519", "action": "买入", "confidence": 0.7,
            "risk_score": 50.0, "reasoning": "x", "mode": "real",
            "decision_source": "rule_upgrade",
            "raw_action": "持有", "raw_confidence": 0.58,
        })
        rows = [r for r in storage.list_signals(limit=10) if r["id"] == signal_id]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["raw_action"], "持有")
        self.assertAlmostEqual(rows[0]["raw_confidence"], 0.58)

    def test_missing_raw_fields_write_null(self):
        signal_id = storage.save_signal({
            "stock_code": "000001", "action": "持有", "confidence": 0.6,
            "risk_score": 40.0, "reasoning": "y", "mode": "real",
        })
        rows = [r for r in storage.list_signals(limit=10) if r["id"] == signal_id]
        self.assertIsNone(rows[0]["raw_action"])
        self.assertIsNone(rows[0]["raw_confidence"])

    def test_history_rows_stay_null(self):
        """老库补列后，既有行不能被填成 0 或空串。"""
        self._ensure_schema()
        conn = sqlite3.connect(self.db)
        conn.execute(
            "INSERT INTO signals(stock_code,action,confidence,risk_score,reasoning,mode,"
            "created_at) VALUES('510300','持有',0.5,40.0,'legacy','real','2026-01-01 09:00:00')")
        conn.commit()
        conn.close()
        rows = [r for r in storage.list_signals(limit=50)
                if r["stock_code"] == "510300"]
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["raw_action"])
        self.assertIsNone(rows[0]["raw_confidence"])


if __name__ == "__main__":
    unittest.main()
