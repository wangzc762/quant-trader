"""MySQL 隔离集成测试执行器回归（真实生产/交付缺陷）。

## 缺陷一：SQLite 迁移被送进 MySQL

`prepare_mysql_integration_db.py` 维护的是**单文件黑名单**：

    if mig.name.startswith("20260916_01_scheduler_ledger"):
        continue

于是新增的 `20260916_02_research_ledger.sql`（同样是 SQLite 台账 DDL）
被送进 MySQL，报 `1064` 语法错误，**默认执行器直接跑不起来**。
只有手工跳过准备步骤才能让那 17 个测试通过 —— 那不能证明交付的执行器可用。

修复：按**内容方言**判定（PRAGMA / AUTOINCREMENT / TEXT PRIMARY KEY 等），
不再依赖文件名，新增 SQLite 迁移不会漏。

## 缺陷二：`connect(cfg, database=None)` 根本无法表达"不指定库"

旧实现 `database if database is not None else cfg["database"]`，
传 None 反而去连 cfg 里的库。`main()` 里"先不带库名连接以便 CREATE DATABASE"
那句因此永远走不通，库不存在时报 `1049 Unknown database`，
`--recreate` 也永远建不出库。

修复：用哨兵对象区分「用默认库」与「不指定库」两种语义。
"""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from scripts import prepare_mysql_integration_db as prep

REPO = Path(__file__).resolve().parents[2]
MIGRATIONS = REPO / "backend" / "migrations"


class MigrationDialectTest(unittest.TestCase):
    """迁移必须按方言筛选，不能按文件名黑名单。"""

    def test_sqlite_ledger_migrations_are_skipped(self):
        """两个 SQLite 台账迁移都必须被跳过（缺陷一的核心断言）。"""
        mysql_ones, skipped = prep.select_mysql_migrations(MIGRATIONS)
        skipped_names = {m.name for m in skipped}
        self.assertIn("20260916_01_scheduler_ledger.sql", skipped_names)
        self.assertIn(
            "20260916_02_research_ledger.sql", skipped_names,
            "研究台账迁移也是 SQLite，必须跳过；"
            "旧实现的单文件黑名单正是漏了它才导致 1064")

    def test_real_mysql_migration_is_selected(self):
        """真正的 MySQL 迁移必须被选中，不能因为"宁可不跑"而全跳过。"""
        mysql_ones, _ = prep.select_mysql_migrations(MIGRATIONS)
        names = {m.name for m in mysql_ones}
        self.assertIn("20260908_01_trade_idempotency.sql", names)

    def test_no_mysql_migration_is_misclassified(self):
        """选中的迁移里不得含任何 SQLite 专有语法。"""
        mysql_ones, _ = prep.select_mysql_migrations(MIGRATIONS)
        for mig in mysql_ones:
            text = mig.read_text(encoding="utf-8", errors="replace").lower()
            self.assertNotIn("pragma ", text,
                             f"{mig.name} 含 PRAGMA，是 SQLite 语法，会被 MySQL 拒绝")
            self.assertNotIn(
                "autoincrement", text,
                f"{mig.name} 含 AUTOINCREMENT（SQLite 拼写），MySQL 会 1064")

    def test_detects_pragma(self):
        with TemporaryDirectory() as d:
            p = Path(d) / "x.sql"
            p.write_text("PRAGMA journal_mode=WAL;\nCREATE TABLE t(a TEXT);")
            self.assertTrue(prep._is_sqlite_migration(p))

    def test_detects_autoincrement(self):
        with TemporaryDirectory() as d:
            p = Path(d) / "x.sql"
            p.write_text("CREATE TABLE t(id INTEGER PRIMARY KEY AUTOINCREMENT);")
            self.assertTrue(prep._is_sqlite_migration(p))

    def test_detects_text_primary_key(self):
        with TemporaryDirectory() as d:
            p = Path(d) / "x.sql"
            p.write_text("CREATE TABLE t(id TEXT PRIMARY KEY, v TEXT);")
            self.assertTrue(prep._is_sqlite_migration(p))

    def test_mysql_ddl_is_not_sqlite(self):
        with TemporaryDirectory() as d:
            p = Path(d) / "x.sql"
            p.write_text(
                "CREATE TABLE t (\n"
                "  id BIGINT NOT NULL AUTO_INCREMENT,\n"
                "  created DATETIME DEFAULT CURRENT_TIMESTAMP,\n"
                "  PRIMARY KEY (id)\n"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;")
            self.assertFalse(prep._is_sqlite_migration(p),
                             "标准 MySQL DDL 不能被误判为 SQLite")

    def test_unreadable_file_is_skipped_not_sent_to_mysql(self):
        """读不到的文件宁可跳过，也不能冒险送进 MySQL。"""
        self.assertTrue(prep._is_sqlite_migration(Path("/nonexistent/x.sql")))

    def test_new_sqlite_migration_would_be_caught(self):
        """新加的 SQLite 迁移也要能被识别（防回归：这正是缺陷一的形态）。"""
        with TemporaryDirectory() as d:
            p = Path(d) / "20270101_03_brand_new.sql"
            p.write_text(
                "-- 目标库：调度 SQLite；不涉及 MySQL\n"
                "PRAGMA journal_mode=WAL;\n"
                "CREATE TABLE IF NOT EXISTS t (id TEXT PRIMARY KEY);")
            self.assertTrue(
                prep._is_sqlite_migration(p),
                "按文件名黑名单会漏掉这个新文件；必须按内容判定")


class ConnectSentinelTest(unittest.TestCase):
    """`connect()` 必须能表达"不指定数据库"（缺陷二）。"""

    def test_no_database_sentinel_passes_none(self):
        """database=None 应把 None 传给驱动（即不指定库）。"""
        captured = {}

        def fake_connect(**kw):
            captured.update(kw)
            return mock.MagicMock()

        with mock.patch.dict("sys.modules",
                             {"pymysql": mock.MagicMock(connect=fake_connect)}):
            prep.connect({"host": "h", "port": 3306, "user": "u",
                          "password": "p", "database": "mydb"},
                         database=None)
        self.assertIsNone(captured.get("database"),
                          "database=None 必须真的不指定库，"
                          "否则 CREATE DATABASE 前的连接会 1049")

    def test_default_uses_cfg_database(self):
        captured = {}

        def fake_connect(**kw):
            captured.update(kw)
            return mock.MagicMock()

        with mock.patch.dict("sys.modules",
                             {"pymysql": mock.MagicMock(connect=fake_connect)}):
            prep.connect({"host": "h", "port": 3306, "user": "u",
                          "password": "p", "database": "mydb"})
        self.assertEqual(captured.get("database"), "mydb")

    def test_explicit_database_overrides(self):
        captured = {}

        def fake_connect(**kw):
            captured.update(kw)
            return mock.MagicMock()

        with mock.patch.dict("sys.modules",
                             {"pymysql": mock.MagicMock(connect=fake_connect)}):
            prep.connect({"host": "h", "port": 3306, "user": "u",
                          "password": "p", "database": "mydb"},
                         database="other")
        self.assertEqual(captured.get("database"), "other")


if __name__ == "__main__":
    unittest.main()
