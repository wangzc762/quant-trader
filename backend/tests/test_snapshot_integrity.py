# -*- coding: utf-8 -*-
"""``backend.scripts.snapshot_integrity`` 的契约测试。

被测工具回答的是一个很容易骗人的问题：「这份叫 frozen 的快照，真的只包含
快照建立之前的数据吗？」2026-11-06 实测有 790 份越界行混在里面，所以这里
必须钉死三件事：

1. **判定**：``date > cutoff`` 才算越界（cutoff 当天合法）；``clean`` 只看
   ``after_cutoff``；空集合是干净而不是崩溃。
2. **输出**：文本三行、每行显示宽度 ≤100（CJK 算 2 列）；``--json`` 单行、
   键序固定、中文不转义。
3. **退出码**：0 干净 / 3 被污染 / 1 数据库不可用 / 2 参数错误。rc=3 沿用
   ``--require-complete-bars`` 的约定，让调用方能区分「查出来有问题」和
   「工具自己崩了」。

所有用例都用假的 db/collection 注入（``patch.object(si, "get_db", ...)``），
**不连真实 Mongo**：测试跑在 CI 里没有库，也不该因为体检工具去碰生产。
"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import unicodedata
import unittest
from unittest import mock

from backend.scripts import snapshot_integrity as si

COLLECTION = "daily_bars_frozen"
CUTOFF = "2026-11-06"


def _comparable(value):
    """把日期对象归一成 ISO 字符串，方便假 Mongo 按字符串比较。"""
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    return value


def _matches(row: dict, flt: dict) -> bool:
    """够用的 Mongo 查询匹配器：只实现本工具会用的 ``$gt`` 与等值。"""
    for field, condition in flt.items():
        value = _comparable(row.get(field))
        if isinstance(condition, dict):
            if "$gt" in condition:
                if value is None or not value > condition["$gt"]:
                    return False
            elif "$gte" in condition:
                if value is None or not value >= condition["$gte"]:
                    return False
            elif "$lt" in condition:
                if value is None or not value < condition["$lt"]:
                    return False
            elif "$lte" in condition:
                if value is None or not value <= condition["$lte"]:
                    return False
            elif "$eq" in condition:
                if value != condition["$eq"]:
                    return False
            else:  # 不支持的操作符直接判不匹配，避免测试静默放过
                return False
        elif value != condition:
            return False
    return True


class _FakeCursor:
    """假游标：支持 ``sort`` / ``limit`` / 迭代，顺序与 Mongo 链式调用一致。"""

    def __init__(self, rows):
        self._rows = list(rows)

    def sort(self, field, direction):
        self._rows.sort(key=lambda row: str(row.get(field) or ""),
                        reverse=direction < 0)
        return self

    def limit(self, count):
        self._rows = self._rows[:count]
        return self

    def __iter__(self):
        return iter(self._rows)


class _FakeCollection:
    """够用的假集合：计数、查询、聚合、最大日期。

    不追求完整 Mongo 语义，只保证本工具实际发出的查询能被正确回答；同时
    记录调用，供测试断言「没有把整集合搬到客户端」。
    """

    def __init__(self, rows):
        self.rows = [dict(row) for row in rows]
        self.count_queries: list[dict] = []
        self.find_queries: list[tuple] = []
        self.pipelines: list[list] = []

    def estimated_document_count(self):
        return len(self.rows)

    def count_documents(self, flt):
        self.count_queries.append(flt)
        return sum(1 for row in self.rows if _matches(row, flt))

    def find(self, flt=None, projection=None):
        self.find_queries.append((flt, projection))
        return _FakeCursor(row for row in self.rows if _matches(row, flt or {}))

    def aggregate(self, pipeline, **kwargs):
        self.pipelines.append(pipeline)
        match = pipeline[0].get("$match", {})
        matched = [row for row in self.rows if _matches(row, match)]
        codes = {row.get("code") for row in matched}
        # 空结果返回空列表（不是 [{"n": 0}]），与真实 Mongo 的 $count 一致。
        return [{"n": len(codes)}] if codes else []


class _FakeDb:
    """假数据库：按集合名取集合；未知集合返回空集合（Mongo 也这样）。"""

    def __init__(self, collections=None):
        self.collections = dict(collections or {})
        self.accessed: list[str] = []

    def __getitem__(self, name):
        self.accessed.append(name)
        if name not in self.collections:
            self.collections[name] = _FakeCollection([])
        return self.collections[name]


def _clean_rows() -> list[dict]:
    """干净快照：最后一根正好是 cutoff 当天（合法），其余都更早。"""
    return [
        {"code": "600519", "date": "2026-11-03"},
        {"code": "600519", "date": "2026-11-04"},
        {"code": "600519", "date": "2026-11-05"},
        {"code": "600519", "date": "2026-11-06"},
        {"code": "000858", "date": "2026-11-04"},
        {"code": "000858", "date": "2026-11-05"},
    ]


def _polluted_rows() -> list[dict]:
    """被污染快照：在干净数据上追加 4 份越界行，涉及 3 个代码、1 份指数。"""
    return _clean_rows() + [
        {"code": "600519", "date": "2026-11-07"},
        {"code": "600519", "date": "2026-11-19"},
        {"code": "000858", "date": "2026-11-10"},
        {"code": "IDX000300", "date": "2026-11-12"},
    ]


def _db(rows=None, *, collection=COLLECTION) -> _FakeDb:
    return _FakeDb({collection: _FakeCollection(rows or [])})


def _capture(argv):
    """跑 ``main``，返回 ``(rc, stdout, stderr)``。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = si.main(argv)
    return rc, out.getvalue(), err.getvalue()


def _run(argv, db):
    """注入假库并跑 ``main``；``db=None`` 模拟连不上 Mongo。"""
    with mock.patch.object(si, "get_db", return_value=db):
        return _capture(argv)


def _width(text: str) -> int:
    """显示宽度：CJK 全角算 2 列（与生产实现同口径）。"""
    return sum(2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
               for char in text)


class SnapshotIntegrityCollectTest(unittest.TestCase):
    """``collect``：数字口径、边界、空集合、聚合形状。"""

    def test_clean_collection_counts(self):
        db = _db(_clean_rows())
        stats = si.collect(db, COLLECTION, CUTOFF)
        self.assertEqual(stats["collection"], COLLECTION)
        self.assertEqual(stats["cutoff"], CUTOFF)
        self.assertEqual(stats["total"], 6)
        self.assertEqual(stats["after_cutoff"], 0)
        self.assertEqual(stats["codes_after_cutoff"], 0)
        self.assertEqual(stats["index_after_cutoff"], 0)
        self.assertEqual(stats["max_date"], "2026-11-06")
        self.assertIs(stats["clean"], True)

    def test_polluted_collection_counts(self):
        db = _db(_polluted_rows())
        stats = si.collect(db, COLLECTION, CUTOFF)
        self.assertEqual(stats["total"], 10)
        self.assertEqual(stats["after_cutoff"], 4)
        self.assertEqual(stats["codes_after_cutoff"], 3)  # 600519/000858/IDX000300
        self.assertEqual(stats["index_after_cutoff"], 1)
        self.assertEqual(stats["max_date"], "2026-11-19")
        self.assertIs(stats["clean"], False)

    def test_cutoff_day_itself_is_not_pollution(self):
        rows = [{"code": "600519", "date": CUTOFF}]
        stats = si.collect(_db(rows), COLLECTION, CUTOFF)
        self.assertEqual(stats["after_cutoff"], 0)
        self.assertIs(stats["clean"], True)

    def test_empty_collection_is_clean_with_no_max_date(self):
        stats = si.collect(_db([]), COLLECTION, CUTOFF)
        self.assertEqual(stats["total"], 0)
        self.assertEqual(stats["after_cutoff"], 0)
        self.assertEqual(stats["codes_after_cutoff"], 0)
        self.assertIsNone(stats["max_date"])
        self.assertIs(stats["clean"], True)

    def test_aggregation_pipeline_shape_and_empty_result(self):
        coll = _FakeCollection(_clean_rows())
        db = _FakeDb({COLLECTION: coll})
        si.collect(db, COLLECTION, CUTOFF)
        self.assertEqual(coll.pipelines, [[
            {"$match": {"date": {"$gt": CUTOFF}}},
            {"$group": {"_id": "$code"}},
            {"$count": "n"},
        ]])
        # 没有越界行时 $count 返回空列表，工具必须按 0 处理。
        self.assertEqual(si.collect(db, COLLECTION, CUTOFF)["codes_after_cutoff"], 0)

    def test_max_date_is_fetched_with_sort_and_limit_one(self):
        coll = _FakeCollection(_polluted_rows())
        si.collect(_FakeDb({COLLECTION: coll}), COLLECTION, CUTOFF)
        self.assertEqual(coll.find_queries, [({}, {"date": 1})])

    def test_datetime_max_date_is_normalized_for_json(self):
        rows = [{"code": "600519",
                 "date": dt.datetime(2026, 11, 5, 15, 0)}]
        stats = si.collect(_db(rows), COLLECTION, CUTOFF)
        self.assertEqual(stats["max_date"], "2026-11-05")
        # 归一成字符串后 --json 才能序列化。
        json.loads(si.format_json(stats))


class SnapshotIntegrityTextTest(unittest.TestCase):
    """``format_text``：三行、措辞、空集合、宽度。"""

    def test_clean_text_exact_three_lines(self):
        text = si.format_text(si.collect(_db(_clean_rows()), COLLECTION, CUTOFF))
        self.assertEqual(text, "\n".join([
            "集合 daily_bars_frozen｜共 6 份｜最大日期 2026-11-06",
            "越界：date > 2026-11-06 共 0 份、0 个代码（其中指数 0 份）",
            "结论：干净（没有越界数据）",
        ]))

    def test_polluted_text_reports_counts_and_conclusion(self):
        text = si.format_text(
            si.collect(_db(_polluted_rows()), COLLECTION, CUTOFF))
        lines = text.split("\n")
        self.assertEqual(len(lines), 3)
        self.assertIn("共 10 份", lines[0])
        self.assertIn("最大日期 2026-11-19", lines[0])
        self.assertEqual(
            lines[1],
            "越界：date > 2026-11-06 共 4 份、3 个代码（其中指数 1 份）")
        self.assertEqual(lines[2], "结论：被污染（快照建立后有数据写入）")

    def test_empty_collection_text_does_not_crash(self):
        text = si.format_text(si.collect(_db([]), COLLECTION, CUTOFF))
        lines = text.split("\n")
        self.assertEqual(len(lines), 3)
        self.assertIn("共 0 份", lines[0])
        self.assertIn("最大日期 无", lines[0])
        self.assertEqual(lines[2], "结论：干净（没有越界数据）")

    def test_every_line_within_100_columns(self):
        long_name = "深" * 80  # 显示宽度 160，必须被截断
        stats = si.collect(_db(_polluted_rows()), long_name, CUTOFF)
        lines = si.format_text(stats).split("\n")
        self.assertEqual(len(lines), 3)
        for line in lines:
            self.assertLessEqual(_width(line), si.MAX_LINE_WIDTH, msg=line)
            self.assertLessEqual(len(line), si.MAX_LINE_WIDTH, msg=line)
        self.assertTrue(lines[0].endswith("…"))

    def test_format_text_tolerates_missing_fields(self):
        text = si.format_text({})
        self.assertEqual(len(text.split("\n")), 3)
        self.assertIn("结论：干净", text)


class SnapshotIntegrityJsonTest(unittest.TestCase):
    """``format_json``：键序、类型、中文、单行。"""

    def test_json_key_order_and_values(self):
        stats = si.collect(_db(_polluted_rows()), COLLECTION, CUTOFF)
        payload = json.loads(si.format_json(stats))
        self.assertEqual(list(payload.keys()), list(si.JSON_KEYS))
        self.assertEqual(payload["collection"], COLLECTION)
        self.assertEqual(payload["cutoff"], CUTOFF)
        self.assertEqual(payload["total"], 10)
        self.assertEqual(payload["after_cutoff"], 4)
        self.assertEqual(payload["codes_after_cutoff"], 3)
        self.assertEqual(payload["index_after_cutoff"], 1)
        self.assertEqual(payload["max_date"], "2026-11-19")
        self.assertIs(payload["clean"], False)

    def test_json_clean_true_and_single_line(self):
        line = si.format_json(si.collect(_db(_clean_rows()), COLLECTION, CUTOFF))
        self.assertNotIn("\n", line)
        payload = json.loads(line)
        self.assertIs(payload["clean"], True)
        self.assertEqual(payload["after_cutoff"], 0)

    def test_json_empty_collection_uses_null_max_date(self):
        payload = json.loads(
            si.format_json(si.collect(_db([]), COLLECTION, CUTOFF)))
        self.assertEqual(payload["total"], 0)
        self.assertIsNone(payload["max_date"])
        self.assertIs(payload["clean"], True)

    def test_json_clean_is_derived_from_after_cutoff(self):
        # 即使调用方把 clean 写反，机器可读输出也必须和数字自洽。
        payload = json.loads(si.format_json(
            {"after_cutoff": 4, "clean": True}))
        self.assertIs(payload["clean"], False)

    def test_json_keeps_chinese_collection_name(self):
        name = "日线快照"
        line = si.format_json(
            si.collect(_db(_clean_rows(), collection=name), name, CUTOFF))
        self.assertIn(name, line)  # ensure_ascii=False，不出现 \uXXXX
        self.assertNotIn("\\u", line)


class SnapshotIntegrityMainTest(unittest.TestCase):
    """``main``：rc 映射、stdout/stderr 分流、参数错误。"""

    def test_clean_is_rc0_text(self):
        rc, out, err = _run(["--cutoff", CUTOFF], _db(_clean_rows()))
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertIn("结论：干净（没有越界数据）", out)
        self.assertFalse(out.lstrip().startswith("{"))

    def test_polluted_is_rc3_text(self):
        rc, out, err = _run(["--cutoff", CUTOFF], _db(_polluted_rows()))
        self.assertEqual(rc, 3)
        self.assertEqual(err, "")
        self.assertIn("共 4 份、3 个代码（其中指数 1 份）", out)
        self.assertIn("结论：被污染", out)

    def test_json_flag_is_single_line_with_fixed_keys(self):
        rc, out, err = _run(["--cutoff", CUTOFF, "--json"],
                            _db(_polluted_rows()))
        self.assertEqual(rc, 3)
        self.assertEqual(err, "")
        self.assertEqual(out.count("\n"), 1)
        payload = json.loads(out)
        self.assertEqual(list(payload.keys()), list(si.JSON_KEYS))

    def test_db_unavailable_is_rc1(self):
        rc, out, err = _run(["--cutoff", CUTOFF], None)
        self.assertEqual(rc, 1)
        self.assertEqual(err, "")
        self.assertIn("数据库不可用", out)

    def test_missing_cutoff_is_rc2_with_usage_hint(self):
        with mock.patch.object(si, "get_db") as get_db:
            rc, out, err = _capture([])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("参数错误", err)
        self.assertIn("用法", err)
        self.assertIn("--cutoff", err)
        get_db.assert_not_called()

    def test_invalid_dates_are_rc2_before_connecting(self):
        for raw in ("2026-1-1", "2026/11/06", "20261106", "2026-02-30",
                    "abc", ""):
            with self.subTest(cutoff=raw):
                with mock.patch.object(si, "get_db") as get_db:
                    rc, out, err = _capture(["--cutoff", raw])
                self.assertEqual(rc, 2)
                self.assertEqual(out, "")
                self.assertIn("YYYY-MM-DD", err)
                self.assertNotIn("Traceback", err)
                get_db.assert_not_called()

    def test_default_collection_is_frozen(self):
        db = _db(_clean_rows())
        rc, out, _err = _run(["--cutoff", CUTOFF], db)
        self.assertEqual(rc, 0)
        self.assertEqual(db.accessed, [COLLECTION])
        self.assertIn(f"集合 {COLLECTION}", out)

    def test_custom_collection_is_used(self):
        other = "daily_bars_test"
        db = _db(_clean_rows(), collection=other)
        rc, out, _err = _run(
            ["--collection", other, "--cutoff", CUTOFF], db)
        self.assertEqual(rc, 0)
        self.assertEqual(db.accessed, [other])
        self.assertIn(f"集合 {other}", out)

    def test_help_returns_zero(self):
        rc, out, _err = _capture(["--help"])
        self.assertEqual(rc, 0)
        self.assertIn("snapshot_integrity", out)


if __name__ == "__main__":
    unittest.main()
