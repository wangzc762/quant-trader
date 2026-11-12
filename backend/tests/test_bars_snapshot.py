"""K 线快照：`QUANT_BARS_COLLECTION` 覆盖 + `make_bars_snapshot` 的复制逻辑。

背景（2026-11-06）：生产 `bar_warmup`（盘后 15:25）与 `_repair_bars` 会在回测
跑批期间重写历史日线 —— 当天 **18920 条历史行**被改写（13 点 8448、15 点 3782、
17 点 6652），且来源在东财/新浪/腾讯之间切换。同一份参数因此可能读到两份数据，
当天出现过 −61.60% / −39.25% 两个重跑不复现的「坏格」。

对策：把 `daily_bars` 服务端复制成 `daily_bars_frozen`，跑批时用
`QUANT_BARS_COLLECTION=daily_bars_frozen` 钉住，期间数据不再变。

这里钉住两件事：
1. `bar_store.COLL` 默认仍是 `daily_bars`，只有环境变量非空时才被覆盖（空串
   也当没设 —— 免得 `-e QUANT_BARS_COLLECTION=` 把集合名变成空导致读不到库）。
2. `build_snapshot()` 的四种结果：重建成功（核对 docs/newest 一致）、目标已存在
   且没 --force 时不复制、--dry-run 只报告、源为空时抛错。CLI 的 rc 契约：
   0 成功、1 失败、2 参数错。
"""
from __future__ import annotations

import os
import subprocess
import sys
import unittest
from unittest import mock

from backend.engine import bar_store
from backend.scripts import make_bars_snapshot as snap


class _FakeColl:
    """够用的假集合：计数/最新日期/distinct/aggregate 打桩。"""

    def __init__(self, docs, rows, owner=None):
        self._docs = docs
        self._rows = rows
        self._owner = owner
        self.aggregated: list = []

    def estimated_document_count(self):
        return self._docs

    def find(self, *a, **kw):
        class _Cur:
            def __init__(self, rows):
                self._rows = rows

            def sort(self, *a, **kw):
                return self

            def limit(self, n):
                return self._rows[:n]

        return _Cur(sorted(self._rows, key=lambda r: r["date"], reverse=True))

    def distinct(self, field):
        return sorted({r.get(field) for r in self._rows})

    def aggregate(self, pipeline, **kw):
        self.aggregated.append(pipeline)
        # 模拟服务端 `$out`：把源集合的内容整体写进目标集合。
        out = next((s["$out"] for s in pipeline if "$out" in s), None)
        if out and self._owner is not None:
            self._owner._colls[out] = _FakeColl(self._docs, list(self._rows), self._owner)
        return []


class _FakeDb:
    def __init__(self, colls):
        self._colls = colls
        for coll in colls.values():
            coll._owner = self

    def __getitem__(self, name):
        if name not in self._colls:      # Mongo 读不存在的集合返回空集合，不抛错
            self._colls[name] = _FakeColl(0, [], self)
        return self._colls[name]

    def list_collection_names(self):
        return list(self._colls)


def _db(*, target_exists=False, source_docs=3):
    rows = [{"code": c, "date": d} for c in ("600519", "000858")
            for d in ("2026-11-04", "2026-11-05")]
    colls = {"daily_bars": _FakeColl(source_docs, rows)}
    if target_exists:
        colls["daily_bars_frozen"] = _FakeColl(source_docs, rows)
    return _FakeDb(colls)


class CollOverrideTest(unittest.TestCase):
    def _coll_name(self, value):
        env = dict(os.environ)
        env.pop("QUANT_BARS_COLLECTION", None)
        if value is not None:
            env["QUANT_BARS_COLLECTION"] = value
        out = subprocess.run(
            [sys.executable, "-c", "import backend.engine.bar_store as b; print(b.COLL)"],
            capture_output=True, text=True, env=env, cwd=os.getcwd(),
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout.strip()

    def test_default_is_daily_bars(self):
        self.assertEqual(self._coll_name(None), "daily_bars")

    def test_env_overrides_collection(self):
        self.assertEqual(self._coll_name("daily_bars_frozen"), "daily_bars_frozen")

    def test_empty_env_falls_back_to_default(self):
        self.assertEqual(self._coll_name(""), "daily_bars")


class BuildSnapshotTest(unittest.TestCase):
    def test_rebuilds_and_verifies(self):
        db = _db()
        result = snap.build_snapshot(db)
        self.assertTrue(result["ok"])
        self.assertEqual(result["action"], "rebuilt")
        self.assertEqual(result["target_stats"]["docs"], 3)
        self.assertEqual(db["daily_bars"].aggregated, [[{"$out": "daily_bars_frozen"}]])

    def test_existing_target_without_force_is_not_touched(self):
        db = _db(target_exists=True)
        result = snap.build_snapshot(db)
        self.assertFalse(result["ok"])
        self.assertEqual(result["action"], "exists")
        self.assertEqual(db["daily_bars"].aggregated, [])

    def test_force_rebuilds_existing_target(self):
        db = _db(target_exists=True)
        result = snap.build_snapshot(db, force=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["action"], "rebuilt")

    def test_dry_run_does_not_copy(self):
        db = _db()
        result = snap.build_snapshot(db, dry_run=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["action"], "dry-run")
        self.assertEqual(db["daily_bars"].aggregated, [])

    def test_empty_source_raises(self):
        db = _db(source_docs=0)
        with self.assertRaises(RuntimeError):
            snap.build_snapshot(db)

    def test_missing_db_raises(self):
        with self.assertRaises(RuntimeError):
            snap.build_snapshot(None)

    def test_verification_failure_is_reported(self):
        db = _db()
        # 复制后目标集合为空（模拟 $out 失败但没抛异常）
        db._colls["daily_bars_frozen"] = _FakeColl(0, [])
        result = snap.build_snapshot(db)
        self.assertFalse(result["ok"])


class BarsSnapshotCliTest(unittest.TestCase):
    def test_same_source_and_target_is_rc2(self):
        with mock.patch.object(snap, "get_db") as get_db:
            self.assertEqual(snap.main(["--source", "x", "--target", "x"]), 2)
        get_db.assert_not_called()

    def test_existing_target_is_rc1(self):
        with mock.patch.object(snap, "get_db", return_value=_db(target_exists=True)), \
                mock.patch("sys.stderr", new_callable=lambda: mock.MagicMock()):
            self.assertEqual(snap.main([]), 1)

    def test_success_is_rc0(self):
        with mock.patch.object(snap, "get_db", return_value=_db()), \
                mock.patch("sys.stdout", new_callable=lambda: mock.MagicMock()):
            self.assertEqual(snap.main([]), 0)


if __name__ == "__main__":
    unittest.main()
