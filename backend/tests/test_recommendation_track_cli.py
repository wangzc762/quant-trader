"""``backend.scripts.recommendation_track`` 的单测：窗口 / 展开 / 落盘 / 输出。

不连 Mongo、不读真实 K 线、不写真实文件：``load_documents`` 与
``bar_store.load_bars`` 全部打桩，引擎（``backend.engine.recommendation_track``，
由另一个 worker 写）用替身整只替换 —— 所以这些用例在引擎模块还不存在时也能跑。

类名统一 ``RecTrackCli`` 前缀：``backend/tests/test_suite_integrity.py`` 要求
全仓库的 TestCase 类名唯一（跨模块重名会把suite 搅成红）。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import types
import unittest
from datetime import date, datetime
from unittest import mock

from backend.scripts import recommendation_track as rt

#: 固定「现在」：北京时间 2026-11-18 15:04:05（生成时间与窗口都从它推）。
FIXED_NOW = datetime(2026, 11, 18, 15, 4, 5, tzinfo=rt.SHANGHAI)
TODAY = "2026-11-18"
#: ``--days 30``（含今天）→ 2026-10-20 ~ 2026-11-18。
DEFAULT_START = "2026-10-20"

SUMMARY_TEXT = "汇总：horizon 5 中位 +0.42%"


# ── 夹具 ───────────────────────────────────────────────────────────────────

def _doc(day, codes=("AAA",), **extra):
    """一份 ``screening_results`` 文档（字段名照 ``_screening_doc_from_records``）。"""
    doc = {
        "_id": f"doc-{day}",
        "date": day,
        "screened_at": datetime.fromisoformat(f"{day}T08:52:00"),
        "candidates": [{"code": code, "can_buy": True} for code in codes],
        "summary": {"note": "test"},
    }
    doc.update(extra)
    return doc


def _frame(pairs):
    """``[(day, close)]`` → ``load_bars`` 形状的行（date 升序）。"""
    return [{"date": day, "close": close} for day, close in sorted(pairs)]


def _default_rows(doc):
    """替身默认展开：每只候选一行（与引擎「每 horizon 一行」形状对齐）。"""
    codes = [row.get("code") for row in doc.get("candidates") or []
             if isinstance(row, dict)]
    return [{"day": rt.doc_day(doc), "code": code, "horizon": 5,
             "ret_pct": 0.01 if code != "NODATA" else None} for code in codes]


class _Frame:
    """伪 DataFrame：只实现 ``load_bars`` 结果被用到的两面（``.empty`` / ``.get``）。"""

    def __init__(self, dates, closes, *, empty=False):
        self._cols = {"date": list(dates), "close": list(closes)}
        self.empty = empty

    def get(self, key, default=None):
        return self._cols.get(key, default)


class _FakeEngine:
    """引擎替身：记录每次调用，可注入行 / 异常。"""

    def __init__(self, *, rows=None, track_error=None, summary=None,
                 summarize_error=None, append_result=None, append_error=None,
                 format_error=None, summary_text=SUMMARY_TEXT,
                 merge_result=None, merge_error=None, with_merge=True,
                 group_map=None, group_error=None, median_line=None,
                 with_group=True):
        self.rows = rows if rows is not None else _default_rows
        self.track_error = track_error
        self.summary = summary if summary is not None else {"horizons": [1, 5]}
        self.summarize_error = summarize_error
        self.append_result = append_result
        self.append_error = append_error
        self.format_error = format_error
        self.summary_text = summary_text
        self.merge_result = merge_result if merge_result is not None else {
            "added": 2, "updated": 0, "kept": 0, "dropped": 0, "total": 2}
        self.merge_error = merge_error
        if not with_merge:
            # 模拟「老引擎没有 merge_track」：删掉实例方法后 getattr 拿不到
            self.merge_track = None
        self.group_map = group_map
        self.group_error = group_error
        self.median_line = median_line
        if not with_group:
            # 同上：模拟没有分组能力的老引擎
            self.group_rows = None
            self.format_median_excess_line = None
        self.track_calls = []
        self.series_seen = []
        self.bench_seen = []
        self.append_calls = []
        self.merge_calls = []
        self.summarize_calls = []
        self.format_calls = []
        self.group_calls = []

    def track_rows(self, doc, *, series_for, bench_series=None, **kwargs):
        self.track_calls.append({"doc": doc, "series_for": series_for,
                                 "bench_series": bench_series, "kwargs": kwargs})
        # 在打桩上下文里就解析掉：``series_for`` 是惰性闭包，出了 patch 再调
        # 就会打到真 Mongo（测试绝不能这样）。
        codes = [row.get("code") for row in doc.get("candidates") or []
                 if isinstance(row, dict)]
        self.series_seen.append({code: series_for(code) for code in codes})
        self.bench_seen.append(bench_series)
        if self.track_error is not None:
            if callable(self.track_error):
                if self.track_error(doc):
                    raise RuntimeError("track_rows boom")
            else:
                raise self.track_error
        produced = self.rows(doc) if callable(self.rows) else self.rows
        return list(produced)

    def append_track(self, path, rows):
        self.append_calls.append({"path": path, "rows": list(rows)})
        if self.append_error is not None:
            raise self.append_error
        return self.append_result if self.append_result is not None else len(rows)

    def merge_track(self, path, rows):
        self.merge_calls.append({"path": path, "rows": list(rows)})
        if self.merge_error is not None:
            raise self.merge_error
        return self.merge_result

    def summarize(self, rows, *, min_sample=5):
        self.summarize_calls.append({"rows": list(rows), "min_sample": min_sample})
        if self.summarize_error is not None:
            raise self.summarize_error
        return self.summary

    def format_summary(self, summary):
        self.format_calls.append(summary)
        if self.format_error is not None:
            raise self.format_error
        return self.summary_text

    def group_rows(self, rows, *, group_by="instrument_type"):
        self.group_calls.append({"rows": list(rows), "group_by": group_by})
        if self.group_error is not None:
            raise self.group_error
        if self.group_map is not None:
            return self.group_map
        return {"etf_sector": list(rows)}

    def format_median_excess_line(self, summary):
        return self.median_line if self.median_line is not None else ""


def _invoke(argv, *, docs=(), bars=None, engine=None, load_error=None,
            now=FIXED_NOW, now_callable=None, engine_error=None, seen=None):
    """打桩跑一次 ``main``，返回 ``(rc, stdout, stderr)``。

    默认补 ``--append -``：单测绝不写 ``data/recommendation_track.jsonl``。
    要测落盘就显式传 ``--append <临时路径>``。
    """
    engine = engine if engine is not None else _FakeEngine()
    seen = seen if seen is not None else {}
    argv = list(argv)
    if not any(item == "--append" or item.startswith("--append=") for item in argv):
        argv.extend(["--append", rt.NO_APPEND])
    table = dict(bars or {})

    def _load_documents(start=None, end=None, **kwargs):
        seen["docs"] = {"start": start, "end": end, "kwargs": kwargs}
        if load_error is not None:
            raise load_error
        return list(docs)

    def _load_bars(code, *args, **kwargs):
        seen.setdefault("bars", []).append(code)
        return table.get(code)

    clock = now_callable if now_callable is not None else (lambda: now)
    if engine_error is None:
        engine_hook = lambda: engine          # noqa: E731 - 替身就是返回对象
    else:
        engine_hook = mock.Mock(side_effect=engine_error)

    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(rt, "load_documents", _load_documents), \
            mock.patch.object(rt.bar_store, "load_bars", _load_bars), \
            mock.patch.object(rt, "_engine", engine_hook), \
            mock.patch.object(rt, "_now", clock), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = rt.main(argv)
    return code, out.getvalue(), err.getvalue()


def _lines(text):
    return [line for line in text.splitlines() if line.strip()]


def _temp_dir(case):
    directory = tempfile.mkdtemp(prefix="rec-track-")
    case.addCleanup(shutil.rmtree, directory, True)
    return directory


# ── 纯函数：日期与展示宽度 ─────────────────────────────────────────────────

class RecTrackCliDateTest(unittest.TestCase):
    def test_parse_day_accepts_iso(self):
        self.assertEqual(rt.parse_day("2026-06-01"), "2026-06-01")
        self.assertEqual(rt.parse_day(" 2026-06-01 "), "2026-06-01")

    def test_parse_day_rejects_loose_or_wrong(self):
        for value in ("2026-6-1", "2026/06/01", "2026-13-01", "", None,
                      20260601, datetime(2026, 6, 1)):
            with self.subTest(value=value):
                self.assertIsNone(rt.parse_day(value))

    def test_loose_day_accepts_datetime_and_prefix(self):
        self.assertEqual(rt._loose_day(datetime(2026, 6, 1, 8, 52)), "2026-06-01")
        self.assertEqual(rt._loose_day(date(2026, 6, 1)), "2026-06-01")
        self.assertEqual(rt._loose_day("2026-06-01T08:52:00"), "2026-06-01")
        self.assertIsNone(rt._loose_day(""))
        self.assertIsNone(rt._loose_day(12345))

    def test_doc_day_prefers_date_over_screened_at(self):
        doc = _doc("2026-06-02", screened_at=datetime(2026, 6, 1, 8, 52))
        self.assertEqual(rt.doc_day(doc), "2026-06-02")

    def test_doc_day_falls_back_to_screened_at_then_created_at(self):
        self.assertEqual(rt.doc_day({"screened_at": datetime(2026, 6, 1, 8, 52)}),
                         "2026-06-01")
        self.assertEqual(rt.doc_day({"created_at": "2026-06-03T09:00:00"}),
                         "2026-06-03")
        self.assertIsNone(rt.doc_day({"nope": 1}))
        self.assertIsNone(rt.doc_day(None))

    def test_span_days_is_inclusive(self):
        self.assertEqual(rt._span_days("2026-06-01", "2026-06-30"), 30)
        self.assertEqual(rt._span_days("2026-06-01", "2026-06-01"), 1)

    def test_clip_uses_display_columns(self):
        clipped = rt._clip("长" * 60)
        self.assertLessEqual(rt.display_width(clipped), rt.LINE_WIDTH)
        self.assertTrue(clipped.endswith("…"))
        self.assertEqual(rt._clip("abc"), "abc")
        self.assertEqual(rt._clip("长" * 3), "长长长")


# ── 参数与退出码 ───────────────────────────────────────────────────────────

class RecTrackCliArgsTest(unittest.TestCase):
    def test_start_after_end_exits_2(self):
        engine = _FakeEngine()
        code, out, err = _invoke(["--start", "2026-07-01", "--end", "2026-06-01"],
                                 docs=[_doc("2026-06-01")], engine=engine)
        self.assertEqual(code, 2)
        self.assertIn("晚于", err)
        self.assertEqual(engine.track_calls, [])
        self.assertEqual(out, "")

    def test_bad_start_exits_2(self):
        code, _, err = _invoke(["--start", "2026/06/01"])
        self.assertEqual(code, 2)
        self.assertIn("--start", err)

    def test_bad_end_exits_2(self):
        code, _, err = _invoke(["--end", "2026-02-30"])
        self.assertEqual(code, 2)
        self.assertIn("--end", err)

    def test_days_non_positive_exits_2(self):
        for days in ("0", "-3"):
            with self.subTest(days=days):
                code, _, err = _invoke(["--days", days])
                self.assertEqual(code, 2)
                self.assertIn("--days", err)

    def test_days_checked_even_when_start_wins(self):
        code, _, err = _invoke(["--start", "2026-06-01", "--days", "0"])
        self.assertEqual(code, 2)
        self.assertIn("--days", err)

    def test_min_sample_non_positive_exits_2(self):
        code, _, err = _invoke(["--min-sample", "0"])
        self.assertEqual(code, 2)
        self.assertIn("--min-sample", err)

    def test_blank_append_exits_2(self):
        code, _, err = _invoke(["--append", ""])
        self.assertEqual(code, 2)
        self.assertIn("--append", err)

    def test_unknown_flag_exits_2(self):
        code, _, err = _invoke(["--nope"])
        self.assertEqual(code, 2)
        self.assertIn("unrecognized", err.lower())

    def test_help_exits_0(self):
        code, out, _ = _invoke(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("推荐留痕", out)


# ── 窗口解析 ───────────────────────────────────────────────────────────────

class RecTrackCliWindowTest(unittest.TestCase):
    def test_default_window_is_last_30_days(self):
        seen = {}
        code, _, _ = _invoke([], docs=[], seen=seen)
        self.assertEqual(code, 0)
        self.assertEqual(seen["docs"]["start"], DEFAULT_START)
        self.assertEqual(seen["docs"]["end"], TODAY)

    def test_days_one_is_today_only(self):
        seen = {}
        _invoke(["--days", "1"], docs=[], seen=seen)
        self.assertEqual(seen["docs"]["start"], TODAY)
        self.assertEqual(seen["docs"]["end"], TODAY)

    def test_start_wins_over_days(self):
        seen = {}
        self.assertEqual(_invoke(["--start", "2026-06-01", "--days", "7"],
                                 docs=[], seen=seen)[0], 0)
        self.assertEqual(seen["docs"]["start"], "2026-06-01")
        self.assertEqual(seen["docs"]["end"], TODAY)

    def test_explicit_window_passed_through(self):
        seen = {}
        _invoke(["--start", "2026-06-01", "--end", "2026-06-30"],
                docs=[], seen=seen)
        self.assertEqual(seen["docs"]["start"], "2026-06-01")
        self.assertEqual(seen["docs"]["end"], "2026-06-30")

    def test_window_label_shows_inclusive_span(self):
        code, out, _ = _invoke(["--start", "2026-06-01", "--end", "2026-06-30"],
                               docs=[_doc("2026-06-01")])
        self.assertEqual(code, 0)
        self.assertIn("推荐留痕 2026-06-01 ~ 2026-06-30", out)
        self.assertIn("（30 个自然日）", out)


# ── ``load_bars`` → ``(dates, closes)`` ────────────────────────────────────

class RecTrackCliSeriesTest(unittest.TestCase):
    def test_to_series_from_rows_sorts_by_date(self):
        frame = _frame([("2026-06-02", 10.5), ("2026-06-01", 10.0)])
        self.assertEqual(rt.to_series(frame),
                         (["2026-06-01", "2026-06-02"], [10.0, 10.5]))

    def test_to_series_from_pair_tuple(self):
        frame = (["2026-06-01", "2026-06-02"], [1.0, 2.0])
        self.assertEqual(rt.to_series(frame),
                         (["2026-06-01", "2026-06-02"], [1.0, 2.0]))

    def test_to_series_from_dataframe_like(self):
        frame = _Frame(["2026-06-02", "2026-06-01"], [2.0, 1.0])
        self.assertEqual(rt.to_series(frame),
                         (["2026-06-01", "2026-06-02"], [1.0, 2.0]))

    def test_to_series_drops_unparseable_dates(self):
        frame = [{"date": "2026-06-01", "close": 1.0},
                 {"date": "not-a-day", "close": 2.0},
                 {"date": "2026-06-03", "close": 3.0}]
        self.assertEqual(rt.to_series(frame),
                         (["2026-06-01", "2026-06-03"], [1.0, 3.0]))

    def test_to_series_keeps_none_close(self):
        self.assertEqual(rt.to_series([{"date": "2026-06-01", "close": None}]),
                         (["2026-06-01"], [None]))

    def test_to_series_returns_none_for_garbage(self):
        for frame in (None, [], "", object(), _Frame([], [], empty=True),
                      [{"date": "not-a-day", "close": 1.0}]):
            with self.subTest(frame=frame):
                self.assertIsNone(rt.to_series(frame))

    def test_series_for_caches_and_degrades(self):
        calls = []

        def _load_bars(code):
            calls.append(code)
            if code == "BAD":
                raise RuntimeError("mongo down")
            return _frame([("2026-06-01", 1.0)])

        series_for = rt.build_series_for()
        with mock.patch.object(rt.bar_store, "load_bars", _load_bars):
            first = series_for("AAA")
            second = series_for("AAA")
            bad = series_for("BAD")
            blank = series_for("")
        self.assertEqual(first, second)
        self.assertEqual(first, (["2026-06-01"], [1.0]))
        self.assertIsNone(bad)
        self.assertIsNone(blank)
        self.assertEqual(calls, ["AAA", "BAD"])     # 缓存命中 + 空代码不打库


# ── 逐份文档展开（引擎替身） ───────────────────────────────────────────────

class RecTrackCliTrackTest(unittest.TestCase):
    def test_failed_doc_is_isolated_and_flagged(self):
        def _track(doc, **kwargs):
            if doc["date"] == "2026-06-01":
                raise RuntimeError("bad doc")
            return [{"day": doc["date"], "code": "AAA", "horizon": 1}]

        rows, per_doc = rt.track_documents(
            [_doc("2026-06-01"), _doc("2026-06-02")],
            track_rows=_track, series_for=lambda code: None)
        self.assertEqual(len(rows), 1)
        self.assertTrue(per_doc[0]["failed"])
        self.assertFalse(per_doc[1]["failed"])
        self.assertEqual([item["candidates"] for item in per_doc], [1, 1])

    def test_candidates_of_handles_missing_shapes(self):
        self.assertEqual(rt.candidates_of({"candidates": [{"code": "A"}]}),
                         [{"code": "A"}])
        self.assertEqual(rt.candidates_of({}), [])
        self.assertEqual(rt.candidates_of({"candidates": None}), [])
        self.assertEqual(rt.candidates_of(None), [])

    def test_verbose_single_line_per_doc(self):
        per_doc = [{"day": "2026-06-01", "candidates": 3, "rows": 15},
                   {"day": "2026-06-02", "candidates": 0, "rows": 0},
                   {"day": None, "candidates": 1, "rows": 0, "failed": True}]
        lines = rt.format_verbose(per_doc)
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith("2026-06-01"))
        self.assertIn("候选   3 只", lines[0])
        self.assertIn("展开失败", lines[2])


# ── 正常路径 ───────────────────────────────────────────────────────────────

class RecTrackCliRunTest(unittest.TestCase):
    def _bars(self):
        return {"AAA": _frame([("2026-06-01", 10.0), ("2026-06-02", 10.5)]),
                "BBB": _frame([("2026-06-01", 20.0)]),
                "IDX000300": _frame([("2026-06-01", 4000.0)])}

    def test_normal_run_expands_each_doc_and_appends(self):
        engine = _FakeEngine()
        path = os.path.join(_temp_dir(self), "track.jsonl")
        docs = [_doc("2026-06-01", ("AAA", "BBB")), _doc("2026-06-02", ("AAA",))]
        code, out, _ = _invoke(["--append", path], docs=docs, bars=self._bars(),
                               engine=engine)
        self.assertEqual(code, 0)
        self.assertEqual(len(engine.track_calls), 2)
        self.assertEqual(len(engine.append_calls), 1)
        self.assertEqual(engine.append_calls[0]["path"], path)
        self.assertEqual(len(engine.append_calls[0]["rows"]), 3)
        self.assertIn("文档 2 份、候选 3 只 → 行 3 行", out)
        self.assertIn(SUMMARY_TEXT, out)
        self.assertIn("落盘：新增 3 行", out)

    def test_rows_keep_doc_order(self):
        engine = _FakeEngine()
        path = os.path.join(_temp_dir(self), "t.jsonl")
        docs = [_doc("2026-06-01", ("AAA", "BBB")), _doc("2026-06-02", ("AAA",))]
        _invoke(["--append", path], docs=docs, bars=self._bars(), engine=engine)
        rows = engine.append_calls[0]["rows"]
        self.assertEqual([row["code"] for row in rows], ["AAA", "BBB", "AAA"])
        self.assertEqual([row["day"] for row in rows],
                         ["2026-06-01", "2026-06-01", "2026-06-02"])

    def test_series_for_and_bench_passed_to_engine(self):
        engine = _FakeEngine()
        _invoke([], docs=[_doc("2026-06-01")], bars=self._bars(), engine=engine)
        call = engine.track_calls[0]
        self.assertEqual(engine.series_seen[0]["AAA"],
                         (["2026-06-01", "2026-06-02"], [10.0, 10.5]))
        self.assertEqual(call["bench_series"], (["2026-06-01"], [4000.0]))
        self.assertEqual(call["kwargs"], {})       # horizons 交给引擎默认

    def test_missing_bars_are_not_fatal(self):
        engine = _FakeEngine()
        code, out, _ = _invoke([], docs=[_doc("2026-06-01")], bars={},
                               engine=engine)
        self.assertEqual(code, 0)
        self.assertIsNone(engine.series_seen[0]["AAA"])
        self.assertIsNone(engine.bench_seen[0])
        self.assertIn("提示：基准 IDX000300 取不到 K 线", out)

    def test_min_sample_is_passed_through(self):
        engine = _FakeEngine()
        _invoke(["--min-sample", "9"], docs=[_doc("2026-06-01")], engine=engine)
        self.assertEqual(engine.summarize_calls[0]["min_sample"], 9)

    def test_default_min_sample_is_five(self):
        engine = _FakeEngine()
        _invoke([], docs=[_doc("2026-06-01")], engine=engine)
        self.assertEqual(engine.summarize_calls[0]["min_sample"], 5)

    def test_verbose_prints_per_day_candidates(self):
        docs = [_doc("2026-06-01", ("AAA", "BBB", "CCC")), _doc("2026-06-02", ())]
        engine = _FakeEngine()
        code, out, _ = _invoke(["--verbose"], docs=docs, engine=engine)
        self.assertEqual(code, 0)
        self.assertIn("候选   3 只", out)
        self.assertIn("候选   0 只", out)
        quiet = _invoke([], docs=docs, engine=_FakeEngine())[1]
        self.assertNotIn("  候选 ", quiet)      # 表头是「、候选 3 只」，不算逐日行

    def test_verbose_marks_failed_doc(self):
        engine = _FakeEngine(track_error=lambda doc: doc["date"] == "2026-06-01")
        code, out, _ = _invoke(["--verbose"],
                               docs=[_doc("2026-06-01"), _doc("2026-06-02")],
                               engine=engine)
        self.assertEqual(code, 0)
        self.assertIn("展开失败，已跳过", out)

    def test_documents_error_exits_1(self):
        engine = _FakeEngine()
        code, out, err = _invoke([], load_error=RuntimeError("MongoDB 不可用"),
                                 engine=engine)
        self.assertEqual(code, 1)
        self.assertIn("读取 screening_results 失败", err)
        self.assertIn("MongoDB 不可用", err)
        self.assertEqual(engine.track_calls, [])
        self.assertEqual(engine.append_calls, [])
        self.assertNotIn("Traceback", err)

    def test_summarize_error_exits_1(self):
        code, _, err = _invoke([], docs=[_doc("2026-06-01")],
                               engine=_FakeEngine(summarize_error=RuntimeError("x")))
        self.assertEqual(code, 1)
        self.assertIn("汇总失败", err)

    def test_format_summary_error_exits_1(self):
        code, _, err = _invoke([], docs=[_doc("2026-06-01")],
                               engine=_FakeEngine(format_error=RuntimeError("x")))
        self.assertEqual(code, 1)
        self.assertIn("渲染汇总失败", err)

    def test_incomplete_engine_exits_1(self):
        code, _, err = _invoke([], docs=[_doc("2026-06-01")],
                               engine=types.SimpleNamespace())
        self.assertEqual(code, 1)
        self.assertIn("引擎缺少", err)
        self.assertIn("track_rows", err)

    def test_engine_import_failure_exits_1(self):
        code, _, err = _invoke([], docs=[_doc("2026-06-01")],
                               engine_error=ImportError("No module named x"))
        self.assertEqual(code, 1)
        self.assertIn("引擎模块不可用", err)
        self.assertNotIn("Traceback", err)


# ── 落盘 ───────────────────────────────────────────────────────────────────

class RecTrackCliAppendTest(unittest.TestCase):
    def test_append_dash_never_touches_filesystem(self):
        engine = _FakeEngine()
        with mock.patch.object(rt.os, "makedirs",
                               side_effect=AssertionError("append - 不该碰文件系统")):
            code, out, _ = _invoke(["--append", "-"],
                                   docs=[_doc("2026-06-01")], engine=engine)
        self.assertEqual(code, 0)
        self.assertEqual(engine.append_calls, [])
        self.assertIn("只计算不落盘", out)

    def test_append_creates_parent_and_passes_path(self):
        path = os.path.join(_temp_dir(self), "nested", "deeper", "track.jsonl")
        engine = _FakeEngine()
        code, out, _ = _invoke(["--append", path], docs=[_doc("2026-06-01")],
                               engine=engine)
        self.assertEqual(code, 0)
        self.assertTrue(os.path.isdir(os.path.dirname(path)))
        self.assertEqual(engine.append_calls[0]["path"], path)
        self.assertIn("落盘：新增 1 行", out)

    def test_append_zero_reports_idempotent(self):
        engine = _FakeEngine(append_result=0)
        code, out, _ = _invoke(["--append", os.path.join(_temp_dir(self), "t.jsonl")],
                               docs=[_doc("2026-06-01")], engine=engine)
        self.assertEqual(code, 0)
        self.assertIn("0 行新增", out)
        self.assertIn("幂等", out)

    def test_append_failure_exits_1(self):
        # 用相对短路径：替身在写盘前就抛，不会真落盘，也不会污染仓库。
        doc = _doc("2026-06-01")
        engine = _FakeEngine(append_error=OSError("disk full"))
        code, _, err = _invoke(["--append", "t.jsonl"], docs=[doc],
                               engine=engine)
        self.assertEqual(code, 1)
        self.assertIn("追加", err)
        self.assertIn("t.jsonl", err)
        self.assertIn("disk full", err)

    def test_default_append_path(self):
        self.assertEqual(rt.DEFAULT_APPEND, "data/recommendation_track.jsonl")
        self.assertEqual(rt.build_parser().parse_args([]).append, rt.DEFAULT_APPEND)

    def test_contract_constants(self):
        self.assertEqual(rt.DEFAULT_BENCH, "IDX000300")
        self.assertEqual(rt.DEFAULT_MIN_SAMPLE, 5)
        self.assertEqual(rt.DEFAULT_DAYS, 30)
        self.assertEqual(rt.NO_APPEND, "-")
        self.assertEqual(rt.LINE_WIDTH, 100)
        self.assertEqual(rt.SHANGHAI.utcoffset(None).total_seconds(), 8 * 3600)


# ── ``--json`` ─────────────────────────────────────────────────────────────

class RecTrackCliJsonTest(unittest.TestCase):
    def _payload(self, argv=(), **kwargs):
        code, out, err = _invoke(["--json"] + list(argv),
                                 docs=kwargs.pop("docs", [_doc("2026-06-01")]),
                                 **kwargs)
        self.assertEqual(code, 0, err)
        return json.loads(out), out, err

    def test_key_order_is_fixed(self):
        payload, _, _ = self._payload()
        self.assertEqual(list(payload),
                         ["generated_at", "start", "end", "docs", "rows", "summary"])

    def test_generated_at_is_beijing_seconds(self):
        payload, _, _ = self._payload()
        self.assertEqual(payload["generated_at"], "2026-11-18T15:04:05+08:00")

    def test_generated_at_sampled_once(self):
        clock = mock.Mock(return_value=FIXED_NOW)
        code, out, _ = _invoke(["--json"], docs=[_doc("2026-06-01")],
                               now_callable=clock)
        self.assertEqual(code, 0)
        self.assertEqual(clock.call_count, 1)
        self.assertEqual(json.loads(out)["generated_at"],
                         "2026-11-18T15:04:05+08:00")

    def test_window_is_resolved_before_output(self):
        payload, _, _ = self._payload(["--days", "7"])
        self.assertEqual(payload["start"], "2026-11-12")
        self.assertEqual(payload["end"], TODAY)

    def test_docs_rows_summary(self):
        engine = _FakeEngine()
        payload, _, _ = self._payload(
            docs=[_doc("2026-06-01", ("AAA", "BBB")), _doc("2026-06-02")],
            engine=engine)
        self.assertEqual(payload["docs"], 2)
        self.assertEqual(len(payload["rows"]), 3)
        self.assertEqual(payload["summary"], engine.summary)

    def test_stdout_is_pure_json(self):
        engine = _FakeEngine()
        payload, out, _ = self._payload(["--verbose"], docs=[_doc("2026-06-01")],
                                        engine=engine)
        self.assertTrue(out.lstrip().startswith("{"))
        json.loads(out)                       # 能整体解析，说明没混进日志
        self.assertEqual(payload["docs"], 1)

    def test_empty_window_shape(self):
        code, out, err = _invoke(["--json"], docs=[])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["docs"], 0)
        self.assertEqual(payload["rows"], [])
        self.assertEqual(payload["summary"], {})
        self.assertIn("没有", err)
        self.assertNotIn("没有", out)

    def test_notes_and_verbose_go_to_stderr(self):
        engine = _FakeEngine()
        code, out, err = _invoke(["--json", "--verbose"],
                                 docs=[_doc("2026-06-01")], bars={},
                                 engine=engine)
        self.assertEqual(code, 0)
        json.loads(out)
        self.assertIn("基准 IDX000300 取不到 K 线", err)
        self.assertIn("候选", err)
        self.assertNotIn("基准", out)


# ── 空窗口 / 无候选 ───────────────────────────────────────────────────────

class RecTrackCliEmptyTest(unittest.TestCase):
    def test_no_documents_exits_0_with_hint(self):
        engine = _FakeEngine()
        seen = {}
        code, out, err = _invoke([], docs=[], engine=engine, seen=seen)
        self.assertEqual(code, 0)
        self.assertEqual(len(_lines(out)), 1)
        self.assertIn("没有 screening_results 文档", out)
        self.assertIn("没有可留痕的行", out)
        self.assertEqual(engine.track_calls, [])
        self.assertEqual(engine.append_calls, [])
        self.assertNotIn("bars", seen)        # 空窗口连 K 线都不读
        self.assertNotIn("Traceback", out + err)

    def test_no_candidates_exits_0_with_hint(self):
        engine = _FakeEngine()
        code, out, _ = _invoke([], docs=[_doc("2026-06-01", ())], engine=engine)
        self.assertEqual(code, 0)
        self.assertIn("份文档里都没有候选", out)
        self.assertEqual(engine.append_calls, [])
        self.assertEqual(engine.summarize_calls, [])

    def test_empty_output_is_single_hint_line(self):
        code, out, _ = _invoke(["--start", "2026-06-01", "--end", "2026-06-30"],
                               docs=[_doc("2026-06-01", ())])
        self.assertEqual(code, 0)
        self.assertTrue(_lines(out)[0].startswith("2026-06-01 ~ 2026-06-30"))

    def test_rows_but_no_candidates_is_not_error(self):
        # 候选存在但全缺价：引擎输出 ret_pct=None 的行，CLI 照常落盘、rc=0。
        engine = _FakeEngine()
        path = os.path.join(_temp_dir(self), "t.jsonl")
        code, out, _ = _invoke(["--append", path],
                               docs=[_doc("2026-06-01", ("NODATA",))],
                               bars={}, engine=engine)
        self.assertEqual(code, 0)
        self.assertEqual(engine.append_calls[0]["rows"][0]["ret_pct"], None)
        self.assertNotIn("没有可留痕的行", out)


# ── 行宽 ───────────────────────────────────────────────────────────────────

class RecTrackCliWidthTest(unittest.TestCase):
    def test_every_line_within_100_columns(self):
        engine = _FakeEngine(summary_text="汇总：中位 +0.4%\n" + "长" * 120)
        code, out, err = _invoke(
            ["--verbose", "--bench", "X" * 150],
            docs=[_doc("2026-06-01", ("AAA", "BBB"))],
            bars={"IDX000300": _frame([("2026-06-01", 4000.0)])}, engine=engine)
        self.assertEqual(code, 0)
        for line in _lines(out) + _lines(err):
            with self.subTest(line=line[:20]):
                self.assertLessEqual(rt.display_width(line), rt.LINE_WIDTH)

    def test_json_lines_are_short_too(self):
        engine = _FakeEngine(summary_text="短")
        code, out, _ = _invoke(["--json", "--verbose"],
                               docs=[_doc("2026-06-01", ("AAA",))],
                               bars={}, engine=engine)
        self.assertEqual(code, 0)
        for line in _lines(out):
            self.assertLessEqual(rt.display_width(line), rt.LINE_WIDTH)


class RecTrackCliRebuildTest(unittest.TestCase):
    """``--rebuild`` 走 ``merge_track``（允许覆盖，补回「当时还没到期」的收益）。"""

    def test_rebuild_calls_merge_not_append(self):
        engine = _FakeEngine()
        path = os.path.join(_temp_dir(self), "track.jsonl")
        code, out, _err = _invoke(["--rebuild", "--append", path,
                                   "--start", "2026-02-01", "--end", "2026-02-28"],
                                  docs=[_doc("2026-02-02")], engine=engine)
        self.assertEqual(code, 0)
        self.assertEqual(len(engine.merge_calls), 1)
        self.assertEqual(engine.append_calls, [])
        self.assertEqual(engine.merge_calls[0]["path"], path)
        self.assertIn("重建：新增 2 行", out)
        self.assertIn("覆盖 0 行", out)
        self.assertIn("保留 0 行", out)

    def test_rebuild_with_dash_does_not_touch_disk(self):
        engine = _FakeEngine()
        code, out, _err = _invoke(["--rebuild", "--start", "2026-02-01",
                                   "--end", "2026-02-28"],
                                  docs=[_doc("2026-02-02")], engine=engine)
        self.assertEqual(code, 0)
        self.assertEqual(engine.merge_calls, [])
        self.assertIn("只计算不落盘", out)

    def test_rebuild_without_merge_track_is_rc1(self):
        engine = _FakeEngine(with_merge=False)
        code, _out, err = _invoke(["--rebuild", "--append", os.path.join(
            _temp_dir(self), "t.jsonl"), "--start", "2026-02-01",
            "--end", "2026-02-28"], docs=[_doc("2026-02-02")], engine=engine)
        self.assertEqual(code, 1)
        self.assertIn("merge_track", err)

    def test_rebuild_failure_is_rc1(self):
        engine = _FakeEngine(merge_error=OSError("disk full"))
        code, _out, err = _invoke(["--rebuild", "--append", os.path.join(
            _temp_dir(self), "t.jsonl"), "--start", "2026-02-01",
            "--end", "2026-02-28"], docs=[_doc("2026-02-02")], engine=engine)
        self.assertEqual(code, 1)
        self.assertIn("重建", err)


class RecTrackCliByTypeTest(unittest.TestCase):
    """``--by-type``：每个类型一块、JSON 形状、老引擎缺入口。

    分组本身（组名归一、``unknown`` 沉底）由引擎的
    ``test_recommendation_track.GroupRowsTest`` 覆盖；这里只管 CLI 怎么把
    分组结果摆到屏幕上、以及「不支持分组」时怎么失败。
    """

    _GROUPS = {"etf_sector": [{"code": "A"}], "stock": [{"code": "B"}, {"code": "C"}]}

    def test_blocks_are_printed_per_type(self):
        engine = _FakeEngine(group_map=self._GROUPS)
        code, out, err = _invoke(["--by-type", "--start", "2026-02-01",
                                  "--end", "2026-02-28"],
                                 docs=[_doc("2026-02-02")], engine=engine)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(engine.group_calls), 1)
        lines = _lines(out)
        self.assertIn("【etf_sector】1 行", lines)
        self.assertIn("【stock】2 行", lines)
        # 一次总汇总 + 两次分组汇总
        self.assertEqual(len(engine.summarize_calls), 3)
        self.assertNotIn("【", "".join(line for line in lines
                                     if line not in ("【etf_sector】1 行",
                                                     "【stock】2 行")))

    def test_without_flag_prints_no_blocks(self):
        engine = _FakeEngine(group_map=self._GROUPS)
        code, out, _err = _invoke(["--start", "2026-02-01", "--end", "2026-02-28"],
                                  docs=[_doc("2026-02-02")], engine=engine)
        self.assertEqual(code, 0)
        self.assertNotIn("【", out)
        self.assertEqual(engine.group_calls, [])
        self.assertEqual(len(engine.summarize_calls), 1)

    def test_median_line_is_appended_per_group(self):
        engine = _FakeEngine(group_map=self._GROUPS,
                             median_line="超额中位数：1 日 +0.42")
        code, out, _err = _invoke(["--by-type", "--start", "2026-02-01",
                                   "--end", "2026-02-28"],
                                  docs=[_doc("2026-02-02")], engine=engine)
        self.assertEqual(code, 0)
        self.assertEqual(out.count("超额中位数"), 2)

    def test_group_error_is_rc1(self):
        engine = _FakeEngine(group_error=RuntimeError("boom"))
        code, _out, err = _invoke(["--by-type", "--start", "2026-02-01",
                                   "--end", "2026-02-28"],
                                  docs=[_doc("2026-02-02")], engine=engine)
        self.assertEqual(code, 1)
        self.assertIn("分组", err)

    def test_missing_group_api_is_rc1_and_writes_nothing(self):
        engine = _FakeEngine(with_group=False)
        code, _out, err = _invoke(["--by-type", "--start", "2026-02-01",
                                   "--end", "2026-02-28"],
                                  docs=[_doc("2026-02-02")], engine=engine)
        self.assertEqual(code, 1)
        self.assertIn("group_rows", err)
        self.assertEqual(engine.append_calls, [])   # 先算分组再落盘

    def test_json_carries_by_type_only_when_asked(self):
        engine = _FakeEngine(group_map=self._GROUPS)
        code, out, _err = _invoke(["--by-type", "--json", "--start", "2026-02-01",
                                   "--end", "2026-02-28"],
                                  docs=[_doc("2026-02-02")], engine=engine)
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(list(payload)[-1], "by_type")
        self.assertEqual(list(payload["by_type"]), ["etf_sector", "stock"])

        plain = _FakeEngine(group_map=self._GROUPS)
        code2, out2, _err2 = _invoke(["--json", "--start", "2026-02-01",
                                      "--end", "2026-02-28"],
                                     docs=[_doc("2026-02-02")], engine=plain)
        self.assertEqual(code2, 0)
        self.assertNotIn("by_type", json.loads(out2))


if __name__ == "__main__":
    unittest.main()
