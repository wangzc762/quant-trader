# -*- coding: utf-8 -*-
"""坏脚本守卫的回归测试。

这些用例的来历是一次真实事故（2026-11-05）：演练脚本用
``os.environ.setdefault("MONGODB_DATABASE", "quant_trader_probe")`` 想切到临时库，
容器里本来就设了 ``quant_trader``，``setdefault`` 是空操作 → 脚本连回生产库、
``drop()`` 删掉了整张 daily_bars。守卫的目标是让这类写法**在第一次调用时就抛错**，
而不是删完才发现。
"""
from __future__ import annotations

import unittest
from datetime import datetime

from backend.scripts import _safety


class ProductionNamesTest(unittest.TestCase):
    def test_default_is_quant_trader(self):
        self.assertEqual(_safety.production_db_names({}), frozenset({"quant_trader"}))
        self.assertEqual(_safety.production_db_names(None), frozenset({"quant_trader"}))

    def test_env_extends_replaces(self):
        names = _safety.production_db_names({_safety.PRODUCTION_DB_ENV: "quant_prod, quant_b"})
        self.assertEqual(names, frozenset({"quant_prod", "quant_b"}))

    def test_blank_env_falls_back_to_default(self):
        for blank in ("", "   ", ",", None):
            self.assertEqual(_safety.production_db_names({_safety.PRODUCTION_DB_ENV: blank}),
                             frozenset({"quant_trader"}), msg=repr(blank))

    def test_weird_mapping_does_not_raise(self):
        class Boom(dict):
            def get(self, key, default=None):
                raise RuntimeError("boom")

        self.assertEqual(_safety.production_db_names(Boom()),
                         frozenset({"quant_trader"}))


class IsProductionTest(unittest.TestCase):
    def test_case_and_whitespace_insensitive(self):
        self.assertTrue(_safety.is_production_db(" Quant_Trader "))
        self.assertFalse(_safety.is_production_db("quant_trader_probe"))
        self.assertFalse(_safety.is_production_db(""))
        self.assertFalse(_safety.is_production_db(None))
        self.assertFalse(_safety.is_production_db(123))


class RequireScratchDbTest(unittest.TestCase):
    def test_production_name_raises(self):
        with self.assertRaises(RuntimeError) as ctx:
            _safety.require_scratch_db("quant_trader")
        self.assertIn("quant_trader", str(ctx.exception))
        self.assertIn("allow_prod", str(ctx.exception))

    def test_allow_prod_is_explicit_escape_hatch(self):
        self.assertEqual(_safety.require_scratch_db("quant_trader", allow_prod=True),
                         "quant_trader")

    def test_scratch_name_passes(self):
        self.assertEqual(_safety.require_scratch_db("qt_scratch_20261105_1600"),
                         "qt_scratch_20261105_1600")

    def test_database_object_is_accepted(self):
        class FakeDb:
            name = "quant_trader"

        with self.assertRaises(RuntimeError):
            _safety.require_scratch_db(FakeDb())
        self.assertEqual(_safety.require_scratch_db(FakeDb(), allow_prod=True), "quant_trader")

    def test_bad_type_raises_type_error(self):
        with self.assertRaises(TypeError):
            _safety.require_scratch_db(123)

    def test_none_name_raises_type_error(self):
        class NoName:
            pass

        with self.assertRaises(TypeError):
            _safety.require_scratch_db(NoName())

    def test_env_override_changes_guard(self):
        env = {_safety.PRODUCTION_DB_ENV: "quant_prod"}
        self.assertEqual(_safety.require_scratch_db("quant_trader", environ=env), "quant_trader")
        with self.assertRaises(RuntimeError):
            _safety.require_scratch_db("quant_prod", environ=env)


class ScratchNameTest(unittest.TestCase):
    def test_format_and_default_prefix(self):
        name = _safety.scratch_db_name(now=datetime(2026, 11, 5, 16, 45))
        self.assertEqual(name, "qt_scratch_20261105_1645")
        self.assertTrue(name.startswith(_safety.DEFAULT_SCRATCH_PREFIX))

    def test_prefix_is_normalized(self):
        self.assertEqual(
            _safety.scratch_db_name("probe_", now=datetime(2026, 1, 2, 3, 4)),
            "probe_20260102_0304")
        self.assertEqual(
            _safety.scratch_db_name("   ", now=datetime(2026, 1, 2, 3, 4)),
            "qt_scratch_20260102_0304")
        self.assertFalse(_safety.is_production_db(
            _safety.scratch_db_name(now=datetime(2026, 1, 2, 3, 4))))


class OpenScratchDbTest(unittest.TestCase):
    """只测「连库之前先失败」的分支：本机没有 Mongo，不能真的连。"""

    def test_wrong_env_raises_before_connecting(self):
        with self.assertRaises(RuntimeError) as ctx:
            _safety.open_scratch_db(environ={"MONGODB_DATABASE": "quant_trader"})
        self.assertIn("setdefault", str(ctx.exception))

    def test_missing_env_raises(self):
        with self.assertRaises(RuntimeError):
            _safety.open_scratch_db(environ={})


if __name__ == "__main__":
    unittest.main()
