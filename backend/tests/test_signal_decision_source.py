# -*- coding: utf-8 -*-
"""`signals.decision_source`：这条结论是模型给的，还是规则改写的。

背景（2026-11-19）：45 条「买入」里有 28 条不是模型的结论。
`signal_history.enforce_ceiling()` 按「技术评分 ≥0.6 + 新闻情绪 ≥0.45 + 无重大利空」
把模型输出的「持有」改写成了「买入」，随后 `buy_confidence_guard` 又把置信度抬到 0.7
（43/45 条买入的置信度恰好 0.7）——所以置信度并不代表模型的判断强度。

此前区分来源的唯一办法是去 `reasoning` 里 grep `［自动升级］` 这个字符串：文案一改，
历史统计就断。本列把来源变成结构化的 `model` / `rule_upgrade` / `rule_floor`。

覆盖：
1. 老库补列幂等（只有 10 列的 signals 表 → `_ensure_signal_columns` 连跑两次）；
2. 补列后历史行读回 `None`（不伪造来源）；
3. `save_signal` 写入能读回，不传就是 `None`；
4. `Signal.model_dump()` 带着这个键 —— 调度器用 `signal.model_dump()` 建 `sig_dict`，
   模型上有字段就等于落库路径通了，不需要额外接线。

不覆盖（留给 analyst 侧的用例）：三条规则分支各自把 `decision_source` 设成什么。
"""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import backend.storage as st
from backend.models import Action, Signal

# 改动前最老的 signals 表：只有这 10 列，其余列都靠 _ensure_signal_columns 逐次补上。
_LEGACY_SIGNALS_DDL = """
    CREATE TABLE signals (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        stock_code    TEXT NOT NULL,
        action        TEXT NOT NULL,
        target_price  REAL,
        confidence    REAL NOT NULL,
        risk_score    REAL NOT NULL,
        reasoning     TEXT,
        passed_risk   INTEGER DEFAULT 0,
        reject_reason TEXT,
        created_at    TEXT
    )
"""

_SIGNAL = {
    "stock_code": "510880", "action": "买入", "confidence": 0.7,
    "risk_score": 0.2, "reasoning": "AI 分析", "passed_risk": True,
    "mode": "real",
}


class DecisionSourceStorageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "signals.db"
        # DB_PATH 是 import 期算好的常量，必须连同 _SCHEMA_READY 一起打桩，
        # 第一次 get_conn 才会在临时库上走真实的建表 + 补列路径（不碰生产库）。
        for patcher in (patch.object(st, "DB_PATH", self.path),
                        patch.object(st, "_SCHEMA_READY", False)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _make_legacy_db(self, row_count=0):
        conn = sqlite3.connect(str(self.path))
        try:
            conn.executescript(_LEGACY_SIGNALS_DDL)
            for i in range(row_count):
                conn.execute(
                    "INSERT INTO signals(stock_code,action,confidence,risk_score,"
                    "reasoning,passed_risk,created_at) VALUES(?,?,?,?,?,?,?)",
                    (f"{600000 + i:06d}", "持有", 0.5, 0.5, "老库历史结论", 0,
                     "2026-10-01 08:40:00"))
            conn.commit()
        finally:
            conn.close()

    def test_ensure_columns_twice_adds_decision_source_once(self):
        self._make_legacy_db(row_count=3)
        conn = sqlite3.connect(str(self.path))
        conn.row_factory = sqlite3.Row
        try:
            st._ensure_signal_columns(conn)
            conn.commit()
            st._ensure_signal_columns(conn)   # 第二次必须静默无操作
            conn.commit()
            names = [r["name"] for r in conn.execute("PRAGMA table_info(signals)")]
        finally:
            conn.close()
        self.assertEqual(names.count("decision_source"), 1, names)

    def test_legacy_rows_read_back_none(self):
        self._make_legacy_db(row_count=200)
        rows = st.list_signals(limit=300)
        self.assertEqual(len(rows), 200)
        self.assertTrue(all("decision_source" in r for r in rows))
        self.assertTrue(all(r["decision_source"] is None for r in rows),
                        "历史行没有来源信息，必须是 None，不能猜成 model")

    def test_save_then_list_round_trips(self):
        self._make_legacy_db(row_count=1)
        sid = st.save_signal(dict(_SIGNAL, decision_source="rule_upgrade"))
        newest = st.list_signals(limit=1)[0]
        self.assertEqual(newest["id"], sid)
        self.assertEqual(newest["decision_source"], "rule_upgrade")

    def test_save_without_source_stores_none(self):
        self._make_legacy_db(row_count=0)
        st.save_signal(dict(_SIGNAL))
        self.assertIsNone(st.list_signals(limit=1)[0]["decision_source"])

    def test_signal_model_exposes_the_field(self):
        """调度器用 signal.model_dump() 建 sig_dict —— 模型有字段就够，无需接线。"""
        base = dict(stock_code="600519", action=Action.HOLD, confidence=0.6,
                    risk_score=0.3, reasoning="x")
        dumped = Signal(**base).model_dump()
        self.assertIn("decision_source", dumped)
        self.assertIsNone(dumped["decision_source"])
        tagged = Signal(**base, decision_source="rule_upgrade").model_dump()
        self.assertEqual(tagged["decision_source"], "rule_upgrade")


if __name__ == "__main__":
    unittest.main(verbosity=2)
