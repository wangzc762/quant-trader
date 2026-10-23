"""空库文件（新卷 / 新路径）第一次读写就该可用。

现场：盘前流程里 `读取当前可用资金失败: no such table: account` 被 WARNING 吞掉，
紧接着 `list_positions()` 把整轮任务打崩。生产库一直存在所以没暴露，但换机器、
换路径、清卷都会踩到。
"""

import importlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import backend.storage as st


class FreshDatabaseTest(unittest.TestCase):
    def tearDown(self):
        st._SCHEMA_READY = False
        importlib.reload(st)

    def _reload_with(self, path: Path):
        with patch.dict(os.environ, {"QUANT_DB_PATH": str(path)}):
            mod = importlib.reload(st)
        return mod

    def test_reads_work_on_brand_new_file(self):
        tmp = Path(tempfile.mkdtemp()) / "fresh.db"
        mod = self._reload_with(tmp)
        try:
            self.assertFalse(tmp.exists())
            mod.init_account(1_000_000)
            self.assertEqual(mod.get_account()["cash"], 1_000_000)
            self.assertEqual(mod.list_positions(), [])
            self.assertEqual(mod.list_orders(), [])
            with mod.get_conn() as conn:
                cols = {r[1] for r in conn.execute(
                    "PRAGMA table_info(signals)").fetchall()}
            self.assertIn("exec_status", cols)
            self.assertIn("exec_reason", cols)
        finally:
            mod._SCHEMA_READY = False

    def test_schema_created_implicitly_by_read(self):
        tmp = Path(tempfile.mkdtemp()) / "fresh2.db"
        mod = self._reload_with(tmp)
        try:
            self.assertEqual(mod.list_signals(limit=1), [])
            self.assertTrue(tmp.exists())
        finally:
            mod._SCHEMA_READY = False


if __name__ == "__main__":
    unittest.main(verbosity=2)
