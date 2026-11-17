"""``backend.scripts.deep_attribution`` 的单元测试。

全部打桩：不连 Mongo、不读 bar_store、不碰 docker/ssh。假游标 / 假集合只实现
``find`` / ``sort`` / ``limit`` / ``__iter__``，足以覆盖 ``load_records`` 的查询
与字段收敛逻辑。

类名统一 ``DeepAttribution*``，避免触发 ``test_suite_integrity`` 的跨模块重名
检查。
"""
from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from unittest import mock

from backend.scripts import deep_attribution as da


# ── 测试替身 ────────────────────────────────────────────────────────────────

_MISSING = object()


def _cursor_key(value):
    """假游标排序键；datetime 和 ISO 串都转成可比较的字符串。"""
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value or "")


class _FakeCursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def sort(self, key, direction=-1):
        self._docs.sort(
            key=lambda doc: _cursor_key(doc.get(key)),
            reverse=direction < 0,
        )
        return self

    def limit(self, count):
        self._docs = self._docs[:max(0, int(count))]
        return self

    def __iter__(self):
        return iter(self._docs)


class _FakeCollection:
    """只按 scene 过滤；故意不实现 code 的 ``$exists``。

    这样「缺 code」的文档也能流到 ``load_records`` 里，测试才能验证
    ``skipped_no_code`` 计数 —— 真实 Mongo 会先按查询条件过滤掉它们。
    """

    def __init__(self, docs):
        self.docs = list(docs)
        self.queries = []
        self.projections = []

    def find(self, query, projection=None):
        self.queries.append(query)
        self.projections.append(projection)
        matched = []
        for doc in self.docs:
            if not isinstance(doc, dict):
                continue
            if query.get("scene") is not None and doc.get("scene") != query["scene"]:
                continue
            matched.append(doc)
        return _FakeCursor(matched)


class _FakeDB:
    def __init__(self, docs):
        self.collection = _FakeCollection(docs)

    def __getitem__(self, name):
        if name != da.COLL:
            raise KeyError(name)
        return self.collection


def _doc(*, code=_MISSING, action=_MISSING, confidence=_MISSING,
         tokens=128684, created_at="2026-11-17T09:42:12.763+00:00",
         scene="deep_signal", extra=None):
    doc = {"scene": scene}
    if tokens is not _MISSING:
        doc["total_tokens"] = tokens
    if created_at is not _MISSING:
        doc["created_at"] = created_at
    if code is not _MISSING:
        doc["code"] = code
    if action is not _MISSING:
        doc["decision_action"] = action
    if confidence is not _MISSING:
        doc["decision_confidence"] = confidence
    if extra:
        doc.update(extra)
    return doc


def _stats(records):
    return {
        "fetched": len(records),
        "loaded": len(records),
        "skipped_no_code": 0,
        "skipped_bad_day": 0,
        "skipped_old": 0,
    }


def _calendar(start=date(2026, 10, 1), count=90):
    return [(start + timedelta(days=i)).isoformat() for i in range(count)]


def _series(count=90, base=100.0, step=0.1):
    return [base + step * i for i in range(count)]


def _main_records(n):
    actions = ("买入", "卖出", "持有")
    return [
        {
            "code": "601398",
            "action": actions[i % len(actions)],
            "confidence": 0.6,
            "day": "2026-11-17",
            "tokens": 100 + i,
        }
        for i in range(n)
    ]


def _row(ret, excess, action="买入"):
    return {"ret": ret, "excess": excess, "action": action}


# ── 日期解析 ────────────────────────────────────────────────────────────────

class DeepAttributionParseDayTest(unittest.TestCase):
    def test_utc_string_crosses_day_boundary_in_beijing(self):
        # 2026-11-16 17:30 UTC = 2026-11-17 01:30 北京时间。
        self.assertEqual(
            da.parse_created_day("2026-11-16T17:30:00+00:00"),
            "2026-11-17",
        )
        self.assertEqual(
            da.parse_created_day("2026-11-16T17:30:00Z"),
            "2026-11-17",
        )
        self.assertEqual(
            da.parse_created_day("2026-11-16T17:30:00.123Z"),
            "2026-11-17",
        )

    def test_naive_string_keeps_literal_date(self):
        # 不带时区就按原样取日期，不能擅自减 8 小时。
        self.assertEqual(
            da.parse_created_day("2026-11-16T23:30:00"),
            "2026-11-16",
        )
        self.assertEqual(
            da.parse_created_day("2026-11-17"),
            "2026-11-17",
        )
        self.assertEqual(
            da.parse_created_day(" 2026-11-17T09:42:12.763  "),
            "2026-11-17",
        )

    def test_non_utc_offset_is_converted_to_beijing(self):
        # 2026-11-17 23:30 -05:00 = 2026-11-18 12:30 北京时间。
        self.assertEqual(
            da.parse_created_day("2026-11-17T23:30:00-05:00"),
            "2026-11-18",
        )
        self.assertEqual(
            da.parse_created_day("2026-11-17T23:30:00+08:00"),
            "2026-11-17",
        )

    def test_datetime_inputs(self):
        utc = datetime(2026, 11, 16, 17, 30, tzinfo=timezone.utc)
        self.assertEqual(da.parse_created_day(utc), "2026-11-17")

        naive = datetime(2026, 11, 16, 23, 30)
        self.assertEqual(da.parse_created_day(naive), "2026-11-16")

        self.assertEqual(da.parse_created_day(date(2026, 11, 17)), "2026-11-17")

    def test_bad_values_return_none(self):
        for value in (None, "", "   ", "not-a-date", "2026-99-99",
                      123, 1.5, object(), []):
            with self.subTest(value=repr(value)):
                self.assertIsNone(da.parse_created_day(value))


# ── 读库 / 字段收敛 ─────────────────────────────────────────────────────────

class DeepAttributionLoadRecordsTest(unittest.TestCase):
    def _run(self, docs, *, days=90, limit=500, today=date(2026, 11, 25)):
        db = _FakeDB(docs)
        with mock.patch.object(da, "_today", return_value=today):
            records, stats = da.load_records(db=db, days=days, limit=limit)
        return db, records, stats

    def test_query_shape_and_record_fields(self):
        db, records, stats = self._run([
            _doc(
                code="sh601398",
                action="  卖出 ",
                confidence=0.6,
                tokens=128684,
                created_at="2026-11-16T17:30:00+00:00",
            ),
        ])

        self.assertEqual(
            db.collection.queries,
            [{"scene": "deep_signal", "code": {"$exists": True}}],
        )
        self.assertEqual(db.collection.projections, [da._PROJECTION])
        self.assertEqual(stats["fetched"], 1)
        self.assertEqual(stats["loaded"], 1)
        self.assertEqual(records, [{
            "code": "SH601398",
            "action": "卖出",
            "confidence": 0.6,
            "day": "2026-11-17",
            "tokens": 128684,
        }])
        self.assertEqual(
            set(records[0]),
            {"code", "action", "confidence", "day", "tokens"},
        )

    def test_missing_code_and_bad_created_at_are_counted(self):
        _, records, stats = self._run([
            _doc(code="601398"),
            _doc(code=_MISSING),
            _doc(code=None),
            _doc(code="   "),
            _doc(code="000001", created_at="not-a-date"),
            _doc(code="600000", created_at=_MISSING),
            _doc(code="600519", created_at="2026-11-18T09:00:00+00:00"),
        ])

        self.assertEqual([row["code"] for row in records], ["600519", "601398"])
        self.assertEqual(stats["fetched"], 7)
        self.assertEqual(stats["loaded"], 2)
        self.assertEqual(stats["skipped_no_code"], 3)
        self.assertEqual(stats["skipped_bad_day"], 2)

    def test_limit_applies_before_day_filter(self):
        _, records, stats = self._run([
            _doc(code="A", created_at="2026-11-20T09:00:00+00:00"),
            _doc(code="B", created_at="2026-11-19T09:00:00+00:00"),
            _doc(code="C", created_at="2026-11-18T09:00:00+00:00"),
        ], limit=2)

        self.assertEqual([row["code"] for row in records], ["A", "B"])
        self.assertEqual(stats["fetched"], 2)
        self.assertEqual(stats["loaded"], 2)

    def test_old_records_are_counted_not_loaded(self):
        today = date(2026, 11, 25)
        _, records, stats = self._run([
            _doc(code="NEW", created_at="2026-08-27T00:00:00+00:00"),
            _doc(code="OLD", created_at="2026-08-26T00:00:00+00:00"),
        ], days=90, today=today)

        self.assertEqual([row["code"] for row in records], ["NEW"])
        self.assertEqual(stats["skipped_old"], 1)

    def test_missing_action_and_confidence_become_none(self):
        _, records, _ = self._run([
            _doc(code="601398", action=_MISSING, confidence=_MISSING),
            _doc(code="600000", action="", confidence="0.8"),
            _doc(code="600519", action="持有", confidence=True),
        ])

        self.assertIsNone(records[0]["action"])
        self.assertIsNone(records[0]["confidence"])
        self.assertIsNone(records[1]["action"])
        self.assertIsNone(records[1]["confidence"])  # 字符串不偷偷转 float
        self.assertEqual(records[2]["action"], "持有")
        self.assertIsNone(records[2]["confidence"])  # bool 不是数字

    def test_tokens_fall_back_to_prompt_plus_completion(self):
        _, records, _ = self._run([
            _doc(code="601398", tokens=_MISSING,
                 extra={"prompt_tokens": 100, "completion_tokens": 20}),
        ])
        self.assertEqual(records[0]["tokens"], 120)

    def test_db_none_uses_lazy_get_db(self):
        db = _FakeDB([_doc(code="601398")])
        with mock.patch("backend.db.get_db", return_value=db) as getter, \
                mock.patch.object(da, "_today", return_value=date(2026, 11, 25)):
            records, _ = da.load_records(days=90, limit=10)

        getter.assert_called_once_with()
        self.assertEqual(records[0]["code"], "601398")

    def test_db_none_raises_when_mongo_unavailable(self):
        with mock.patch("backend.db.get_db", return_value=None):
            with self.assertRaises(RuntimeError):
                da.load_records()

    def test_bad_days_and_limit_raise_value_error(self):
        db = _FakeDB([])
        with self.assertRaises(ValueError):
            da.load_records(db=db, days="not-an-int")
        with self.assertRaises(ValueError):
            da.load_records(db=db, limit="not-an-int")


# ── 远期收益 ────────────────────────────────────────────────────────────────

class DeepAttributionForwardReturnsTest(unittest.TestCase):
    def setUp(self):
        # 下标 0..22；下标 0 是入场日，h=20 落在下标 20。
        self.closes = [10.0, 10.5, 11.0, 10.0, 12.0, 13.0]
        self.closes += [float(value) for value in range(14, 31)]

    def test_horizons_use_skip_days_and_percent_units(self):
        result = da.forward_returns(10.0, self.closes, 0,
                                    horizons=(1, 5, 20))
        self.assertAlmostEqual(result[1], 5.0)
        self.assertAlmostEqual(result[5], 30.0)
        self.assertAlmostEqual(result[20], 180.0)

    def test_out_of_range_returns_none(self):
        result = da.forward_returns(10.0, self.closes, 20,
                                    horizons=(1, 5, 20))
        self.assertAlmostEqual(result[1], 190.0)   # closes[21] = 29.0
        self.assertIsNone(result[5])               # 下标 25 越界
        self.assertIsNone(result[20])

        at_end = da.forward_returns(10.0, self.closes, len(self.closes) - 1,
                                    horizons=(1, 5, 20))
        self.assertEqual(at_end, {1: None, 5: None, 20: None})

    def test_non_positive_entry_price_returns_all_none(self):
        for price in (0, 0.0, -1, -0.01, None, float("nan"), float("inf")):
            with self.subTest(price=repr(price)):
                self.assertEqual(
                    da.forward_returns(price, self.closes, 0,
                                       horizons=(1, 5, 20)),
                    {1: None, 5: None, 20: None},
                )

    def test_bad_entry_index_returns_all_none(self):
        for index in (-1, len(self.closes), 999, True, "x", None):
            with self.subTest(index=repr(index)):
                self.assertEqual(
                    da.forward_returns(10.0, self.closes, index,
                                       horizons=(1, 5, 20)),
                    {1: None, 5: None, 20: None},
                )

    def test_missing_or_bad_target_close_is_none_not_zero(self):
        result = da.forward_returns(10.0, [10.0, None, 12.0, 0.0],
                                    0, horizons=(1, 2, 3))
        self.assertIsNone(result[1])
        self.assertAlmostEqual(result[2], 20.0)
        self.assertIsNone(result[3])

    def test_non_positive_horizons_are_dropped(self):
        self.assertEqual(
            da.forward_returns(10.0, self.closes, 0, horizons=(0, -1)),
            {},
        )


# ── 归因 ────────────────────────────────────────────────────────────────────

class DeepAttributionAttributeTest(unittest.TestCase):
    def setUp(self):
        self.calendar = [
            (date(2026, 11, 1) + timedelta(days=i)).isoformat()
            for i in range(30)
        ]
        self.stock = [100.0 + i for i in range(30)]
        self.bench = [4000.0 + 10.0 * i for i in range(30)]

    def test_entry_is_next_trading_day_not_record_day(self):
        rows = da.attribute(
            [{"code": "601398", "action": "买入", "confidence": 0.6,
              "day": "2026-11-05"}],
            {"601398": self.stock, da.BENCH_CODE: self.bench},
            self.calendar,
        )

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["entry_day"], "2026-11-06")  # 不是 11-05
        self.assertAlmostEqual(row["ret"][1], (106 / 105 - 1) * 100, places=6)
        self.assertAlmostEqual(row["ret"][5], (110 / 105 - 1) * 100, places=6)
        self.assertAlmostEqual(row["ret"][20], (125 / 105 - 1) * 100, places=6)

        bench_ret_1 = (4060 / 4050 - 1) * 100
        self.assertAlmostEqual(row["excess"][1], (106 / 105 - 1) * 100 - bench_ret_1,
                               places=6)
        self.assertAlmostEqual(row["excess"][5],
                               (110 / 105 - 1) * 100 - (4100 / 4050 - 1) * 100,
                               places=6)
        self.assertAlmostEqual(row["excess"][20],
                               (125 / 105 - 1) * 100 - (4250 / 4050 - 1) * 100,
                               places=6)

    def test_missing_benchmark_keeps_ret_but_excess_none(self):
        rows = da.attribute(
            [{"code": "601398", "action": "卖出", "confidence": None,
              "day": "2026-11-05"}],
            {"601398": self.stock},
            self.calendar,
        )

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["excess"], {1: None, 5: None, 20: None})
        self.assertAlmostEqual(row["ret"][1], (106 / 105 - 1) * 100, places=6)
        self.assertIsNotNone(row["ret"][20])

    def test_record_day_not_in_calendar_uses_next_available_day(self):
        calendar = ["2026-11-13", "2026-11-16", "2026-11-17",
                    "2026-11-18", "2026-11-19", "2026-11-20"]
        rows = da.attribute(
            [{"code": "601398", "action": None, "confidence": None,
              "day": "2026-11-14"}],           # 周六，日历里没有
            {"601398": [10.0, 10.1, 10.2, 10.3, 10.4, 10.5]},
            calendar,
        )

        self.assertEqual(rows[0]["entry_day"], "2026-11-16")
        self.assertAlmostEqual(rows[0]["ret"][1], (10.2 / 10.1 - 1) * 100,
                               places=6)

    def test_no_entry_day_is_skipped_and_counted(self):
        rows = da.attribute(
            [{"code": "601398", "action": "买入", "confidence": 0.6,
              "day": "2026-11-30"}],           # 日历最后一天，没有「之后」
            {"601398": self.stock},
            self.calendar,
        )

        self.assertEqual(rows, [])
        self.assertEqual(da.LAST_ATTRIBUTION_STATS["input"], 1)
        self.assertEqual(da.LAST_ATTRIBUTION_STATS["attributed"], 0)
        self.assertEqual(da.LAST_ATTRIBUTION_STATS["skipped_no_entry_day"], 1)
        self.assertEqual(da.LAST_ATTRIBUTION_STATS["skipped_no_price"], 0)

    def test_missing_code_or_bad_entry_price_is_skipped(self):
        rows = da.attribute(
            [
                {"code": "999999", "action": "买入", "confidence": 0.6,
                 "day": "2026-11-05"},
                {"code": "601398", "action": "买入", "confidence": 0.6,
                 "day": "2026-11-05"},
            ],
            {"601398": [100.0, 101.0, 102.0, 103.0, 104.0, 0.0] + [105.0] * 24},
            self.calendar,
        )

        self.assertEqual(rows, [])
        self.assertEqual(da.LAST_ATTRIBUTION_STATS["skipped_no_price"], 2)

    def test_empty_calendar_skips_everything(self):
        rows = da.attribute(
            [{"code": "601398", "action": "买入", "confidence": 0.6,
              "day": "2026-11-05"}],
            {"601398": self.stock},
            [],
        )
        self.assertEqual(rows, [])
        self.assertEqual(da.LAST_ATTRIBUTION_STATS["skipped_no_entry_day"], 1)


# ── 汇总 ────────────────────────────────────────────────────────────────────

class DeepAttributionSummarizeTest(unittest.TestCase):
    def setUp(self):
        self.rows = [
            _row({1: 1.0, 5: 2.0, 20: 3.0},
                 {1: 0.5, 5: 1.0, 20: 1.5}, "买入"),
            _row({1: 2.0, 5: None, 20: 4.0},
                 {1: 1.5, 5: None, 20: 2.0}, "买入"),
            _row({1: -1.0, 5: 0.0, 20: None},
                 {1: -0.5, 5: 0.0, 20: None}, "卖出"),
            _row({1: 0.0, 5: 1.0, 20: 2.0},
                 {1: None, 5: 0.5, 20: 1.0}, "卖出"),
            _row({1: 4.0, 5: 3.0, 20: 1.0},
                 {1: 2.0, 5: 1.5, 20: 0.5}, "买入"),
            _row({1: -2.0, 5: -1.0, 20: 0.0},
                 {1: -1.0, 5: -0.5, 20: 0.0}, "持有"),
        ]

    def test_three_rows_are_not_enough(self):
        summary = da.summarize(self.rows[:3])
        self.assertEqual(summary["n"], 3)
        self.assertFalse(summary["enough"])
        self.assertEqual(
            set(summary), {"n", "enough", "by_horizon", "by_action"},
        )

    def test_six_rows_have_hand_computed_statistics(self):
        summary = da.summarize(self.rows)
        self.assertEqual(summary["n"], 6)
        self.assertTrue(summary["enough"])

        h1 = summary["by_horizon"][1]
        self.assertEqual(h1["n"], 6)
        self.assertAlmostEqual(h1["mean"], 4.0 / 6, places=9)
        self.assertAlmostEqual(h1["median"], 0.5, places=9)
        self.assertAlmostEqual(h1["win_rate"], 3 / 6, places=9)
        self.assertAlmostEqual(h1["mean_excess"], 0.5, places=9)
        self.assertAlmostEqual(h1["excess_win_rate"], 3 / 5, places=9)

        h5 = summary["by_horizon"][5]
        self.assertEqual(h5["n"], 5)
        self.assertAlmostEqual(h5["mean"], 1.0, places=9)
        self.assertAlmostEqual(h5["median"], 1.0, places=9)
        self.assertAlmostEqual(h5["win_rate"], 3 / 5, places=9)
        self.assertAlmostEqual(h5["mean_excess"], 0.5, places=9)

        h20 = summary["by_horizon"][20]
        self.assertEqual(h20["n"], 5)
        self.assertAlmostEqual(h20["mean"], 2.0, places=9)
        self.assertAlmostEqual(h20["median"], 2.0, places=9)
        self.assertAlmostEqual(h20["win_rate"], 4 / 5, places=9)
        self.assertAlmostEqual(h20["mean_excess"], 1.0, places=9)

        buy = summary["by_action"]["买入"]
        self.assertEqual(buy["n"], 3)
        self.assertAlmostEqual(buy["by_horizon"][1]["mean"], 7 / 3, places=9)
        self.assertAlmostEqual(buy["by_horizon"][1]["win_rate"], 1.0, places=9)
        self.assertEqual(summary["by_action"]["卖出"]["n"], 2)
        self.assertEqual(summary["by_action"]["持有"]["n"], 1)

    def test_empty_and_all_missing_horizons_do_not_raise(self):
        empty = da.summarize([])
        self.assertEqual(empty["n"], 0)
        self.assertFalse(empty["enough"])
        self.assertEqual(empty["by_horizon"][1], {
            "n": 0, "mean": None, "median": None, "win_rate": None,
            "mean_excess": None, "excess_win_rate": None,
        })

        missing = da.summarize([
            _row({1: None, 5: None, 20: None},
                 {1: None, 5: None, 20: None}, None),
        ])
        self.assertEqual(missing["n"], 1)
        self.assertEqual(missing["by_horizon"][5]["n"], 0)
        self.assertIsNone(missing["by_horizon"][5]["mean"])

    def test_min_sample_threshold_is_respected(self):
        self.assertTrue(da.summarize(self.rows, min_sample=6)["enough"])
        self.assertFalse(da.summarize(self.rows, min_sample=7)["enough"])

    def test_non_finite_values_are_excluded(self):
        summary = da.summarize([
            _row({1: float("nan"), 5: float("inf"), 20: 2.0},
                 {1: float("nan"), 5: 1.0, 20: 1.0}),
        ])
        self.assertEqual(summary["by_horizon"][1]["n"], 0)
        self.assertEqual(summary["by_horizon"][5]["n"], 0)
        self.assertEqual(summary["by_horizon"][20]["n"], 1)
        self.assertAlmostEqual(summary["by_horizon"][20]["mean"], 2.0)


# ── 报表 ────────────────────────────────────────────────────────────────────

class DeepAttributionFormatReportTest(unittest.TestCase):
    def test_insufficient_sample_starts_with_warning_and_has_no_advice(self):
        summary = da.summarize([
            _row({1: 1.0, 5: None, 20: None}, {1: 0.5, 5: None, 20: None}),
            _row({1: 2.0, 5: None, 20: None}, {1: 1.0, 5: None, 20: None}),
            _row({1: -1.0, 5: None, 20: None}, {1: -0.5, 5: None, 20: None}),
        ])
        text = da.format_report(summary)

        first = text.splitlines()[0]
        self.assertTrue(first.startswith("样本不足"), first)
        self.assertIn("n=3", first)
        self.assertIn("结论不可用", first)
        self.assertNotIn("建议", text)
        self.assertIn("horizon", text)
        self.assertIn("均值%", text)

    def test_enough_sample_report_has_numbers_and_action_table(self):
        rows = [
            _row({1: 1.0, 5: 2.0, 20: 3.0}, {1: 0.5, 5: 1.0, 20: 1.5}, "买入"),
            _row({1: 2.0, 5: 2.0, 20: 3.0}, {1: 0.5, 5: 1.0, 20: 1.5}, "买入"),
            _row({1: -1.0, 5: 0.0, 20: 1.0}, {1: -0.5, 5: 0.0, 20: 0.5}, "卖出"),
            _row({1: 0.0, 5: 1.0, 20: 2.0}, {1: 0.0, 5: 0.5, 20: 1.0}, "卖出"),
            _row({1: 4.0, 5: 3.0, 20: 1.0}, {1: 2.0, 5: 1.5, 20: 0.5}, "买入"),
            _row({1: -2.0, 5: -1.0, 20: 0.0}, {1: -1.0, 5: -0.5, 20: 0.0}, "持有"),
        ]
        text = da.format_report(da.summarize(rows))

        self.assertTrue(text.splitlines()[0].startswith("深度分析归因"))
        self.assertNotIn("样本不足", text)
        self.assertNotIn("建议", text)
        self.assertIn("50.0%", text)       # h=1 胜率 3/6
        self.assertIn("+0.67", text)       # h=1 均值 4/6
        self.assertIn("买入", text)
        self.assertIn("卖出", text)
        self.assertIn("持有", text)

    def test_empty_summary_is_safe(self):
        text = da.format_report(da.summarize([]))
        self.assertTrue(text.splitlines()[0].startswith("样本不足"))
        self.assertIn("—", text)
        self.assertNotIn("建议", text)

    def test_non_dict_summary_is_safe(self):
        text = da.format_report(None)
        self.assertTrue(text.splitlines()[0].startswith("样本不足"))


# ── 行情加载 ────────────────────────────────────────────────────────────────

class DeepAttributionLoadMarketTest(unittest.TestCase):
    def test_aligns_to_benchmark_calendar_with_none_holes(self):
        calls = []

        def fake_load(code, start=None, end=None):
            calls.append((code, start, end))
            if code == da.BENCH_CODE:
                return [
                    {"date": "2026-11-17", "close": 4000},
                    {"date": "2026-11-18", "close": 4010},
                ]
            if code == "601398":
                return [{"date": "2026-11-18", "close": 5.0}]
            return None

        with mock.patch("backend.engine.bar_store.load_bars",
                        side_effect=fake_load):
            market, calendar = da.load_market(
                ["601398", "601398", "idx000300"], "2026-11-01", "2026-11-30",
            )

        self.assertEqual(calendar, ["2026-11-17", "2026-11-18"])
        self.assertEqual(market["601398"], [None, 5.0])
        self.assertEqual(market[da.BENCH_CODE], [4000.0, 4010.0])
        self.assertEqual([call[0] for call in calls], ["601398", da.BENCH_CODE])
        self.assertTrue(all(call[1] == "2026-11-01" for call in calls))
        self.assertTrue(all(call[2] == "2026-11-30" for call in calls))

    def test_missing_benchmark_falls_back_to_union_calendar(self):
        def fake_load(code, start=None, end=None):
            if code == "601398":
                return [
                    {"date": "2026-11-17", "close": 5.0},
                    {"date": "2026-11-19", "close": 6.0},
                ]
            return None

        with mock.patch("backend.engine.bar_store.load_bars",
                        side_effect=fake_load):
            market, calendar = da.load_market(["601398"])

        self.assertEqual(calendar, ["2026-11-17", "2026-11-19"])
        self.assertNotIn(da.BENCH_CODE, market)
        self.assertEqual(market["601398"], [5.0, 6.0])

    def test_all_missing_returns_empty_market(self):
        with mock.patch("backend.engine.bar_store.load_bars", return_value=None):
            market, calendar = da.load_market(["601398"])
        self.assertEqual(market, {})
        self.assertEqual(calendar, [])


# ── CLI ─────────────────────────────────────────────────────────────────────

class DeepAttributionMainTest(unittest.TestCase):
    def setUp(self):
        self.records = _main_records(3)
        self.market = {
            "601398": _series(),
            da.BENCH_CODE: _series(base=4000.0, step=1.0),
        }
        self.calendar = _calendar()

    def _run(self, argv, records=None, market=None, calendar=None):
        if records is None:
            records = self.records
        if market is None:
            market = self.market
        if calendar is None:
            calendar = self.calendar
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(da, "_today", return_value=date(2026, 12, 31)), \
                mock.patch.object(da, "load_records",
                                  return_value=(records, _stats(records))), \
                mock.patch.object(da, "load_market",
                                  return_value=(market, calendar)), \
                redirect_stdout(out), redirect_stderr(err):
            code = da.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_json_shape_and_insufficient_sample_rc_zero(self):
        code, out, err = self._run(["--json"], self.records)

        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        payload = json.loads(out)
        self.assertEqual(payload["n"], 3)
        self.assertFalse(payload["enough"])
        self.assertEqual(payload["horizons"], [1, 5, 20])
        self.assertEqual(payload["min_sample"], 5)
        self.assertEqual(payload["records"], 3)
        self.assertEqual(payload["attributed"], 3)
        self.assertEqual(payload["skipped"], 0)
        self.assertEqual(payload["load_stats"]["loaded"], 3)
        self.assertEqual(payload["by_horizon"]["1"]["n"], 3)
        self.assertEqual(payload["by_horizon"]["5"]["n"], 3)
        self.assertEqual(payload["by_horizon"]["20"]["n"], 3)

    def test_human_report_for_insufficient_sample(self):
        code, out, _ = self._run([], self.records)

        self.assertEqual(code, 0)
        self.assertTrue(out.splitlines()[0].startswith("样本不足"))
        self.assertNotIn("建议", out)

    def test_min_sample_flag_turns_conclusion_on(self):
        code, out, _ = self._run(["--min-sample", "3"], self.records)

        self.assertEqual(code, 0)
        self.assertTrue(out.splitlines()[0].startswith("深度分析归因"))
        self.assertNotIn("样本不足", out)

    def test_six_records_are_enough(self):
        code, out, _ = self._run([], _main_records(6))
        self.assertEqual(code, 0)
        self.assertNotIn("样本不足", out)
        self.assertIn("深度分析归因", out)

    def test_horizon_flag_is_repeatable_and_sorted(self):
        code, out, _ = self._run(
            ["--horizon", "5", "--horizon", "1", "--json"],
            self.records,
        )

        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["horizons"], [1, 5])
        self.assertEqual(list(payload["by_horizon"]), ["1", "5"])

    def test_days_and_limit_are_passed_through(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(da, "load_records",
                               return_value=([], _stats([]))) as loader, \
                mock.patch.object(da, "load_market") as market_loader, \
                redirect_stdout(out), redirect_stderr(err):
            code = da.main(["--days", "30", "--limit", "7", "--json"])

        self.assertEqual(code, 0)
        loader.assert_called_once_with(days=30, limit=7)
        market_loader.assert_not_called()
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["n"], 0)
        self.assertEqual(payload["records"], 0)

    def test_invalid_arguments_return_two_without_touching_db(self):
        cases = (
            ["--days", "0"],
            ["--days", "abc"],
            ["--limit", "0"],
            ["--min-sample", "0"],
            ["--horizon", "0"],
            ["--bogus"],
        )
        for argv in cases:
            with self.subTest(argv=argv):
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(
                    da, "load_records",
                    side_effect=AssertionError("参数校验前不应读库"),
                ) as loader, redirect_stdout(out), redirect_stderr(err):
                    code = da.main(argv)
                self.assertEqual(code, 2)
                self.assertIn("[fatal]", err.getvalue())
                loader.assert_not_called()

    def test_help_returns_zero(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(
            da, "load_records",
            side_effect=AssertionError("--help 不应读库"),
        ), redirect_stdout(out), redirect_stderr(err):
            code = da.main(["--help"])

        self.assertEqual(code, 0)
        self.assertIn("usage", out.getvalue())

    def test_load_failure_returns_two(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(da, "load_records",
                               side_effect=RuntimeError("mongo down")), \
                redirect_stdout(out), redirect_stderr(err):
            code = da.main(["--json"])

        self.assertEqual(code, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("[fatal]", err.getvalue())
        self.assertIn("读取 token_usage 失败", err.getvalue())

    def test_market_failure_returns_two(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(da, "load_records",
                               return_value=(self.records, _stats(self.records))), \
                mock.patch.object(da, "load_market",
                                  side_effect=RuntimeError("bars down")), \
                redirect_stdout(out), redirect_stderr(err):
            code = da.main([])

        self.assertEqual(code, 2)
        self.assertIn("读取行情失败", err.getvalue())

    def test_empty_calendar_returns_two(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(da, "load_records",
                               return_value=(self.records, _stats(self.records))), \
                mock.patch.object(da, "load_market", return_value=({}, [])), \
                redirect_stdout(out), redirect_stderr(err):
            code = da.main([])

        self.assertEqual(code, 2)
        self.assertIn("交易日历为空", err.getvalue())

    def test_no_records_skips_market_and_still_returns_zero(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(da, "load_records",
                               return_value=([], _stats([]))), \
                mock.patch.object(
                    da, "load_market",
                    side_effect=AssertionError("没有记录不应取行情"),
                ) as market_loader, \
                redirect_stdout(out), redirect_stderr(err):
            code = da.main(["--json"])

        self.assertEqual(code, 0)
        market_loader.assert_not_called()
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["n"], 0)
        self.assertFalse(payload["enough"])
        self.assertEqual(payload["attributed"], 0)


if __name__ == "__main__":
    unittest.main()
