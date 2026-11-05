"""``backend.scripts.news_quality_report`` 的单测：不连 Mongo，全用假文档。

覆盖四层：

1. ``extract``：完整文档、缺 ``summary`` / ``news_quality``、脏值（字符串、
   ``None``、负数、``batch_sizes`` 空）、北京日界、``screened_at`` 兜底；
2. ``summarize``：跨天聚合、北京日界、legacy 计数、**加权**覆盖率、
   ``wall_p50``、problems 触发条件；
3. ``render``：首行 / 合计 / 每天一行 / 告警段与前 5 条截断；
4. ``load_docs`` 与 CLI：窗口下界（北京零点）、投影、``--days`` 越界、
   Mongo 不可达（``get_db`` 返回 ``None`` / 抛异常）、``--json`` 落盘可
   ``json.loads``、``--quiet``。

CLI 一律 ``mock.patch("backend.db.get_db")``（脚本把连接延迟到 ``main()``，
参数错时根本不会 import pymongo），并把 ``_now`` 钉在 ``NOW``（北京时间
2026-11-04 12:00），窗口不会随真实时间漂移。

跑法：``python -X utf8 -m unittest backend.tests.test_news_quality_report -v``
"""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from unittest import mock

from backend.scripts import news_quality_report as report

# 固定的「现在」：UTC 04:00 = 北京 12:00，days=7 的窗口下界是北京 10-29 00:00。
NOW = datetime(2026, 11, 4, 4, 0, tzinfo=timezone.utc)
# 默认文档时间：UTC 03:00 = 北京 11:00，落在 11-03。
DEFAULT_CREATED = "2026-11-03T03:00:00.000+00:00"

_MISSING = object()


def _quality(**overrides) -> dict:
    """一份正常的 ``news_quality``；覆盖率 40/50 = 0.8。"""
    quality = {
        "batches": 3,
        "workers": 2,
        "scored": 40,
        "call_failed_batches": 0,
        "parse_failed_batches": 0,
        "wall_s": 28.4,
        "batch_sizes": [20, 20, 10],
    }
    quality.update(overrides)
    return quality


def _doc(created_at=DEFAULT_CREATED, *, mode="sim", quality=_MISSING,
         with_summary=True) -> dict:
    """一条 ``screening_results`` 文档。

    ``quality`` 传 ``None`` 表示有 ``summary`` 但没有 ``news_quality``；
    ``with_summary=False`` 表示连 ``summary`` 都没有。
    """
    doc = {"mode": mode}
    if created_at is not None:
        doc["created_at"] = created_at
    if with_summary:
        doc["summary"] = {}
        value = _quality() if quality is _MISSING else quality
        if value is not None:
            doc["summary"]["news_quality"] = value
    return doc


class _FakeCollection:
    """只实现 ``find``：记录每次查询，按原样吐出预置文档。"""

    def __init__(self, docs=None, error=None):
        self.docs = list(docs or [])
        self.error = error
        self.queries = []

    def find(self, query, projection=None):
        self.queries.append((query, projection))
        if self.error is not None:
            raise self.error
        return list(self.docs)


class _FakeDB:
    def __init__(self, collection):
        self.collection = collection
        self.names = []

    def __getitem__(self, name):
        self.names.append(name)
        return self.collection


def _db(docs=None, error=None) -> _FakeDB:
    return _FakeDB(_FakeCollection(docs, error=error))


def _run_cli(argv, *, db=_MISSING, get_db_error=None):
    """跑一次 ``main``：钉住 ``_now``、mock 掉 ``backend.db.get_db``。"""
    out, err = io.StringIO(), io.StringIO()
    if get_db_error is not None:
        db_kwargs = {"side_effect": get_db_error}
    else:
        db_kwargs = {"return_value": None if db is _MISSING else db}
    with mock.patch.object(report, "_now", return_value=NOW), \
            mock.patch("backend.db.get_db", **db_kwargs), \
            redirect_stdout(out), redirect_stderr(err):
        code = report.main(argv)
    return code, out.getvalue(), err.getvalue()


class ExtractTest(unittest.TestCase):
    def test_full_doc_normalized(self):
        row = report.extract(_doc())

        self.assertEqual(row["date"], "2026-11-03")
        self.assertEqual(row["mode"], "sim")
        self.assertEqual(row["batches"], 3)
        self.assertEqual(row["workers"], 2)
        self.assertEqual(row["scored"], 40)
        self.assertEqual(row["call_failed_batches"], 0)
        self.assertEqual(row["parse_failed_batches"], 0)
        self.assertAlmostEqual(row["wall_s"], 28.4)
        self.assertEqual(row["batch_total"], 50)
        self.assertAlmostEqual(row["coverage"], 0.8)

    def test_missing_summary_or_news_quality_is_legacy(self):
        cases = {
            "没有 summary": {"mode": "sim", "created_at": DEFAULT_CREATED},
            "summary 是 None": {"mode": "sim", "created_at": DEFAULT_CREATED,
                                "summary": None},
            "summary 是 list": {"mode": "sim", "created_at": DEFAULT_CREATED,
                                "summary": []},
            "有 summary 没 news_quality": _doc(quality=None),
            "news_quality 是空 dict": _doc(quality={}),
        }
        for label, doc in cases.items():
            with self.subTest(label=label):
                self.assertIsNone(report.extract(doc))

    def test_news_quality_not_a_dict_is_legacy(self):
        for value in ("坏了", [1, 2], 3):
            with self.subTest(value=value):
                self.assertIsNone(report.extract(_doc(quality=value)))

    def test_dirty_values_become_none(self):
        doc = _doc(quality=_quality(
            batches="3", workers=None, scored=-1,
            call_failed_batches="x", parse_failed_batches=True,
            wall_s="28s", batch_sizes=[]))
        row = report.extract(doc)

        self.assertEqual(row["date"], "2026-11-03")
        for key in ("batches", "workers", "scored", "call_failed_batches",
                    "parse_failed_batches", "wall_s", "coverage"):
            with self.subTest(key=key):
                self.assertIsNone(row[key], f"{key} 应把脏值归一成 None")
        self.assertEqual(row["batch_total"], 0)

    def test_batch_sizes_empty_or_dirty_means_no_coverage(self):
        row = report.extract(_doc(quality=_quality(scored=5, batch_sizes=[])))
        self.assertEqual(row["scored"], 5)
        self.assertEqual(row["batch_total"], 0)
        self.assertIsNone(row["coverage"], "分母 0 时覆盖率必须是 None，不是 0.0")

        row = report.extract(_doc(quality=_quality(
            scored=5, batch_sizes=[10, "x", -3, None, 5])))
        self.assertEqual(row["batch_total"], 15, "脏元素应跳过，只累加可信整数")
        self.assertAlmostEqual(row["coverage"], 5 / 15)

    def test_beijing_day_boundary(self):
        before = report.extract(_doc(created_at="2026-11-03T15:59:59.000+00:00"))
        after = report.extract(_doc(created_at="2026-11-03T16:00:00.000+00:00"))

        self.assertEqual(before["date"], "2026-11-03")
        # UTC 16:00 = 北京次日 00:00 —— 分界必须落到新的一天
        self.assertEqual(after["date"], "2026-11-04")

    def test_bad_created_at_keeps_row_without_date(self):
        row = report.extract(_doc(created_at="not-a-time"))

        self.assertIsNone(row["date"], "时间戳坏了行也要留，只是没有日期")
        self.assertEqual(row["scored"], 40)
        self.assertEqual(row["batch_total"], 50)

    def test_screened_at_fallback_uses_beijing_wall_clock(self):
        doc = _doc(created_at=None)
        doc["screened_at"] = datetime(2026, 11, 3, 8, 50)     # 本机墙钟 08:50

        row = report.extract(doc)

        self.assertEqual(row["date"], "2026-11-03")
        self.assertAlmostEqual(row["coverage"], 0.8)

    def test_missing_mode_is_none(self):
        self.assertIsNone(report.extract({"summary": {"news_quality": _quality()}})["mode"])


class NewsQualitySummarizeTest(unittest.TestCase):
    @staticmethod
    def _rows(*docs):
        return [report.extract(doc) for doc in docs]

    def test_cross_day_aggregation_sorted(self):
        rows = self._rows(
            _doc("2026-11-04T03:00:00+00:00",
                 quality=_quality(batches=2, scored=20, batch_sizes=[10, 10])),
            _doc("2026-11-02T03:00:00+00:00",
                 quality=_quality(batches=1, scored=5, batch_sizes=[5])),
            _doc("2026-11-04T05:00:00+00:00",
                 quality=_quality(batches=1, scored=10, batch_sizes=[10])),
        )
        result = report.summarize(rows, days=7, now=NOW)

        self.assertEqual([row["date"] for row in result["by_day"]],
                         ["2026-11-02", "2026-11-04"], "按天表必须日期升序")
        self.assertEqual([row["runs"] for row in result["by_day"]], [1, 2])
        self.assertEqual([row["batches"] for row in result["by_day"]], [1, 3])
        self.assertEqual(result["runs"], 3)
        self.assertEqual(result["with_quality"], 3)
        self.assertEqual(result["legacy"], 0)
        self.assertEqual(result["window"]["since"], "2026-10-29T00:00:00+08:00")
        self.assertEqual(result["window"]["until"], "2026-11-04T12:00:00+08:00")

    def test_beijing_day_boundary_splits_two_days(self):
        rows = self._rows(
            _doc("2026-11-03T15:59:59+00:00"),   # 北京 11-03 23:59:59
            _doc("2026-11-03T16:00:00+00:00"),   # 北京 11-04 00:00:00
        )
        result = report.summarize(rows, days=7, now=NOW)

        self.assertEqual([row["date"] for row in result["by_day"]],
                         ["2026-11-03", "2026-11-04"],
                         "UTC 16:00 必须切到北京次日")

    def test_legacy_rows_counted_but_not_in_by_day(self):
        rows = [report.extract(_doc()), None, None,
                report.extract(_doc(quality=None))]
        result = report.summarize(rows, days=7, now=NOW)

        self.assertEqual(result["runs"], 4)
        self.assertEqual(result["with_quality"], 1)
        self.assertEqual(result["legacy"], 3)
        self.assertEqual(len(result["by_day"]), 1, "legacy 没有日期，不进按天表")
        self.assertEqual(result["by_day"][0]["runs"], 1)

    def test_coverage_is_weighted_not_averaged(self):
        rows = self._rows(
            _doc("2026-11-03T03:00:00+00:00",
                 quality=_quality(batches=1, scored=1, batch_sizes=[10])),
            _doc("2026-11-04T03:00:00+00:00",
                 quality=_quality(batches=1, scored=20, batch_sizes=[20])),
        )
        result = report.summarize(rows, days=7, now=NOW)

        self.assertEqual(result["scored"], 21)
        self.assertEqual(result["batch_total"], 30)
        self.assertEqual(result["coverage_pct"], 70.0,
                         "加权覆盖率 = 21/30；按天取平均会是 55.0")
        self.assertEqual([row["coverage_pct"] for row in result["by_day"]],
                         [10.0, 100.0])

    def test_wall_p50_uses_linear_interpolation(self):
        rows = self._rows(*[_doc(quality=_quality(wall_s=value))
                            for value in (10.0, 20.0, 30.0)])
        self.assertEqual(report.summarize(rows, days=7, now=NOW)["wall_p50"], 20.0)

        rows = self._rows(*[_doc(quality=_quality(wall_s=value))
                            for value in (10.0, 20.0, 30.0, 40.0)])
        self.assertEqual(report.summarize(rows, days=7, now=NOW)["wall_p50"], 25.0)

    def test_empty_input(self):
        result = report.summarize([], days=7, now=NOW)

        self.assertEqual(result["runs"], 0)
        self.assertIsNone(result["coverage_pct"])
        self.assertIsNone(result["wall_p50"])
        self.assertEqual(result["by_day"], [])
        self.assertEqual(result["problems"], [])

    def test_row_without_date_counts_in_totals_only(self):
        rows = [report.extract(_doc(created_at="not-a-time"))]
        result = report.summarize(rows, days=7, now=NOW)

        self.assertEqual(result["runs"], 1)
        self.assertEqual(result["batches"], 3)
        self.assertEqual(result["by_day"], [], "没有日期就没有按天行")

    def test_problems_flag_parse_failure_and_low_coverage(self):
        rows = self._rows(
            _doc("2026-11-03T03:00:00+00:00",
                 quality=_quality(batches=1, scored=4, batch_sizes=[10],
                                  parse_failed_batches=1)),
            _doc("2026-11-04T03:00:00+00:00",
                 quality=_quality(batches=2, scored=20, batch_sizes=[20],
                                  call_failed_batches=3)),
        )
        result = report.summarize(rows, days=7, now=NOW)
        text = "\n".join(result["problems"])

        self.assertTrue(result["problems"][0].startswith("整体覆盖率 80.0%"),
                        f"整体覆盖率告警应排第一：{result['problems']}")
        self.assertIn("整体覆盖率 80.0% 低于 90%", text)
        self.assertIn("2026-11-03 有 1 批解析失败", text)
        self.assertIn("2026-11-03 覆盖率 40.0% 低于 90%", text)
        self.assertIn("2026-11-04 调用失败尝试 3 次 > 批数 2", text)

    def test_clean_data_has_no_problems(self):
        rows = self._rows(_doc(quality=_quality(
            batches=2, scored=50, batch_sizes=[25, 25])))
        result = report.summarize(rows, days=7, now=NOW)

        self.assertEqual(result["coverage_pct"], 100.0)
        self.assertEqual(result["problems"], [])

    def test_single_day_low_coverage_reported_once(self):
        rows = self._rows(_doc(quality=_quality(
            batches=1, scored=4, batch_sizes=[10])))
        result = report.summarize(rows, days=7, now=NOW)

        self.assertEqual(len(result["by_day"]), 1)
        self.assertEqual([text for text in result["problems"]
                          if "覆盖率" in text],
                         ["2026-11-03 覆盖率 40.0% 低于 90%（4/10）。"],
                         "单天时只报按天那条，不重复整体覆盖率")

    def test_all_legacy_is_a_problem(self):
        result = report.summarize([None, None], days=7, now=NOW)

        self.assertEqual(result["runs"], 2)
        self.assertEqual(result["legacy"], 2)
        self.assertEqual(len(result["problems"]), 1)
        self.assertIn("都没有 news_quality 字段", result["problems"][0])


class NewsQualityRenderTest(unittest.TestCase):
    def _two_day_summary(self, **overrides):
        rows = [
            report.extract(_doc(
                "2026-11-03T03:00:00+00:00",
                quality=_quality(batches=2, scored=18, batch_sizes=[10, 10],
                                 parse_failed_batches=1, wall_s=27.1))),
            report.extract(_doc(
                "2026-11-04T03:00:00+00:00",
                quality=_quality(batches=1, scored=20, batch_sizes=[20],
                                 wall_s=30.1))),
            None,
        ]
        summary = report.summarize(rows, days=7, now=NOW)
        summary.update(overrides)
        return summary

    def test_headline_total_and_day_lines(self):
        lines = report.render(self._two_day_summary()).splitlines()

        self.assertEqual(
            lines[0],
            "新闻研判质量（近 7 天）：运行 3 次，有质量字段 2 次，legacy 1 次")
        self.assertTrue(lines[1].startswith("合计：批 3 / 覆盖 38/40（95.0%）"),
                        lines[1])
        self.assertIn(
            "2026-11-03  1 次  批 2  覆盖 18/20（90.0%）  解析失败 1  "
            "调用失败 0  墙钟 p50 27.1s",
            lines)
        self.assertIn(
            "2026-11-04  1 次  批 1  覆盖 20/20（100.0%）  解析失败 0  "
            "调用失败 0  墙钟 p50 30.1s",
            lines)
        self.assertIn("注意：1 次 legacy 运行没有 news_quality（旧文档或本轮没跑研判），"
                      "已计入上层计数；取不到日期，不进按天表。", lines)

    def test_warning_tail_lists_problems(self):
        lines = report.render(self._two_day_summary()).splitlines()

        self.assertIn("告警：1 条", lines)
        self.assertTrue(lines[-1].startswith("  - 2026-11-03 有 1 批解析失败"),
                        lines[-1])

    def test_no_problems_ends_with_warning_none(self):
        summary = report.summarize(
            [report.extract(_doc(quality=_quality(
                batches=2, scored=50, batch_sizes=[25, 25])))],
            days=7, now=NOW)

        self.assertEqual(report.render(summary).splitlines()[-1], "告警：无")

    def test_problems_capped_at_five(self):
        summary = self._two_day_summary(
            problems=[f"问题{index}" for index in range(1, 7)])
        lines = report.render(summary).splitlines()

        shown = [line for line in lines if line.startswith("  - ")]
        self.assertEqual(len(shown), 5)
        self.assertEqual(shown[0], "  - 问题1")
        self.assertEqual(lines[-1], "  …另有 1 条未显示")

    def test_empty_window_has_notes(self):
        text = report.render(report.summarize([], days=7, now=NOW))

        self.assertIn("（窗口内没有按天数据）", text)
        self.assertIn("窗口内没有运行记录", text)
        self.assertTrue(text.endswith("告警：无"))


class LoadDocsTest(unittest.TestCase):
    def test_query_window_starts_at_beijing_midnight(self):
        db = _db([])

        self.assertEqual(report.load_docs(db, days=7, now=NOW), [])
        self.assertEqual(db.names, ["screening_results"])
        query, projection = db.collection.queries[0]
        self.assertEqual(projection, {"created_at": 1, "screened_at": 1,
                                      "mode": 1, "summary": 1, "_id": 0})

        clauses = query["$or"]
        self.assertEqual(len(clauses), 4, "created_at / screened_at 各两种边界")
        self.assertEqual(clauses[0]["created_at"]["$gte"],
                         datetime(2026, 10, 28, 16, 0, tzinfo=timezone.utc))
        self.assertEqual(clauses[1]["created_at"]["$gte"],
                         "2026-10-28T16:00:00.000+00:00")
        self.assertEqual(clauses[2]["screened_at"]["$gte"],
                         datetime(2026, 10, 29, 0, 0), "screened_at 用北京 naive 墙钟")
        self.assertEqual(clauses[3]["screened_at"]["$gte"], "2026-10-29 00:00:00")

    def test_drops_old_and_unparseable_and_sorts_ascending(self):
        newest = _doc("2026-11-04T03:00:00+00:00")
        inside = _doc("2026-11-03T03:00:00+00:00")
        older = _doc("2026-10-20T03:00:00+00:00")
        garbage = _doc("not-a-time")
        db = _db([newest, inside, older, garbage])

        docs = report.load_docs(db, days=7, now=NOW)

        self.assertEqual([doc["created_at"] for doc in docs],
                         ["2026-11-03T03:00:00+00:00",
                          "2026-11-04T03:00:00+00:00"])

    def test_screened_at_only_docs_are_kept(self):
        doc = {"mode": "sim", "screened_at": datetime(2026, 11, 3, 8, 50),
               "summary": {"news_quality": _quality()}}

        docs = report.load_docs(_db([doc]), days=7, now=NOW)

        self.assertEqual(len(docs), 1)
        self.assertEqual(report.extract(docs[0])["date"], "2026-11-03")

    def test_none_db_raises(self):
        with self.assertRaises(RuntimeError):
            report.load_docs(None, days=7, now=NOW)


class NewsQualityCliTest(unittest.TestCase):
    def test_days_out_of_range_exits_2(self):
        for days in (0, 999):
            with self.subTest(days=days):
                code, out, err = _run_cli(["--days", str(days)], db=_db([]))

                self.assertEqual(code, 2)
                self.assertEqual(out, "", "参数错不该有任何 stdout 输出")
                self.assertIn("[fatal] 参数错误", err)
                self.assertIn("--days", err)
                self.assertNotIn("Traceback", err)

    def test_mongo_unavailable_exits_2_without_traceback(self):
        code, out, err = _run_cli([], db=None)

        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertTrue(err.startswith("[fatal] 连接 Mongo 失败"), err)
        self.assertNotIn("Traceback", err)

    def test_get_db_raises_exits_2_without_traceback(self):
        code, out, err = _run_cli([], get_db_error=RuntimeError("connection refused"))

        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("[fatal] 连接 Mongo 失败", err)
        self.assertIn("connection refused", err)
        self.assertNotIn("Traceback", err)

    def test_json_written_matches_summarize(self):
        docs = [
            _doc("2026-11-03T03:00:00+00:00",
                 quality=_quality(batches=2, scored=18, batch_sizes=[10, 10],
                                  parse_failed_batches=1)),
            _doc("2026-11-04T03:00:00+00:00",
                 quality=_quality(batches=1, scored=20, batch_sizes=[20])),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "news.json")

            code, out, err = _run_cli(["--days", "7", "--json", path],
                                      db=_db(docs))

            self.assertEqual(code, 0, err)
            with open(path, "rb") as handle:
                raw = handle.read()
            self.assertNotEqual(raw[:3], b"\xef\xbb\xbf", "JSON 不能带 BOM")
            payload = json.loads(raw.decode("utf-8"))
            expected = report.summarize(
                [report.extract(doc) for doc in docs], days=7, now=NOW)
            self.assertEqual(payload, expected)
            self.assertIn("新闻研判质量（近 7 天）", out)
            self.assertIn("JSON 已写入", out)

    def test_json_parent_dir_missing_exits_2(self):
        missing = os.path.join("no-such-dir-xyz", "news.json")

        code, out, err = _run_cli(["--json", missing], db=_db([]))

        self.assertEqual(code, 2)
        self.assertIn("[fatal] 参数错误", err)
        self.assertIn("目录不存在", err)

    def test_quiet_prints_single_line(self):
        code, out, err = _run_cli(["--quiet"], db=_db([_doc()]))

        self.assertEqual(code, 0, err)
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 1, out)
        self.assertTrue(lines[0].startswith("新闻研判质量｜近 7 天："), lines[0])
        self.assertIn("运行 1 次", lines[0])
        self.assertIn("覆盖 80.0%", lines[0])

    def test_legacy_heavy_window_still_exits_0(self):
        code, out, err = _run_cli([], db=_db([_doc(quality=None)]))

        self.assertEqual(code, 0, err)
        self.assertIn("legacy 1 次", out)
        self.assertIn("都没有 news_quality 字段", out)


if __name__ == "__main__":
    unittest.main()
