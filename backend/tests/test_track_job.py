"""``backend/engine/track_job.py`` 的离线单测：窗口、取数、追加、重建。

三条硬约束（改这个文件时别破坏）
================================
1. **不连 Mongo、不读真实 K 线、不联网**：取数与落盘全部注入假函数。注意
   ``collect_rows`` 的基准只在「三个取数依赖一个都没注入」时才真去
   ``load_bars``，所以下面每个用例都至少注入一个依赖（见模块 docstring）。
2. **不写真实文件**：``append_track`` / ``merge_track`` 一律是假的记录器，
   台账路径只用来断言「传给了谁」。
3. TestCase 类名一律 ``TrackJob*`` 前缀 —— 仓库的 ``test_suite_integrity``
   禁止 TestCase 类名跨模块重复。

跑法：``python -m unittest backend.tests.test_track_job -v``
"""
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

from backend.engine import track_job as job

SHANGHAI = timezone(timedelta(hours=8))
FIXED_TODAY = date(2026, 11, 18)
_UNSET = object()


# ── 假数据与假依赖 ─────────────────────────────────────────────────────────

def _doc(day, *codes):
    """一份最小筛选文档：``date`` + ``candidates``（引擎只认这两个键）。"""
    return {"date": day, "candidates": [{"code": code} for code in codes]}


def _docs():
    """两份假文档：11-17 两只候选、11-18 一只候选（共 3 行）。"""
    return [_doc("2026-11-17", "600001", "600002"), _doc("2026-11-18", "600003")]


def _rows_for(doc, *, series_for, bench_series=None):
    """假 ``track_rows``：每只候选出一行，行数跟着候选数走，便于精确断言。"""
    return [{"day": doc.get("date"), "code": item["code"], "horizon": 1}
            for item in doc.get("candidates", [])]


def _no_series(code):
    """假 ``series_for``：所有标的都没有行情（离线）。"""
    return None


def _loader(docs, seen=None, exc=None):
    """假 ``load_documents``：可记下窗口、可返回任意值、可按需抛异常。"""
    def load(*, start, end):
        if seen is not None:
            seen.append((start, end))
        if exc is not None:
            raise exc
        return docs
    return load


class _Recorder:
    """假 ``append_track`` / ``merge_track``：记下每次调用的路径与行列表。"""

    def __init__(self, result=0, exc=None):
        self.calls = []
        self.result = result
        self.exc = exc

    def __call__(self, path, rows):
        self.calls.append((path, list(rows)))
        if self.exc is not None:
            raise self.exc
        return self.result


# ── window_days ────────────────────────────────────────────────────────────

class TrackJobWindowDaysTest(unittest.TestCase):
    """闭区间自然日窗口：``end = today``、``start = today - (days-1)``。"""

    def test_default_window_is_five_days(self):
        with mock.patch.object(job, "_beijing_today", return_value=FIXED_TODAY):
            self.assertEqual(job.window_days(), ("2026-11-14", "2026-11-18"))

    def test_cross_month_boundary(self):
        self.assertEqual(job.window_days(5, today=date(2026, 3, 2)),
                         ("2026-02-26", "2026-03-02"))

    def test_cross_year_boundary(self):
        self.assertEqual(job.window_days(5, today=date(2026, 1, 1)),
                         ("2025-12-28", "2026-01-01"))

    def test_single_day_window(self):
        self.assertEqual(job.window_days(1, today=FIXED_TODAY),
                         ("2026-11-18", "2026-11-18"))

    def test_explicit_today_overrides_clock(self):
        # 时钟给一个完全不相干的日期：显式 today 必须赢。
        with mock.patch.object(job, "_beijing_today", return_value=date(2030, 1, 1)):
            self.assertEqual(job.window_days(3, today=FIXED_TODAY),
                             ("2026-11-16", "2026-11-18"))

    def test_zero_days_rejected(self):
        with self.assertRaises(ValueError) as caught:
            job.window_days(0)
        self.assertIn("days", str(caught.exception))

    def test_negative_days_rejected(self):
        with self.assertRaises(ValueError) as caught:
            job.window_days(-1)
        self.assertIn("days", str(caught.exception))

    def test_non_integer_days_rejected(self):
        for bad in ("5", 5.0, True, None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    job.window_days(bad)

    def test_bad_today_rejected(self):
        with self.assertRaises(ValueError):
            job.window_days(5, today="2026-11-18")

    def test_default_today_is_beijing_date(self):
        """默认 today 走北京时间（固定 +08:00），不是容器本地日期。"""
        before = datetime.now(SHANGHAI).date()
        actual = job._beijing_today()
        after = datetime.now(SHANGHAI).date()
        self.assertIn(actual, (before, after))   # 允许跨零点的瞬间


# ── collect_rows ───────────────────────────────────────────────────────────

class TrackJobCollectRowsTest(unittest.TestCase):
    """取数 + 展开：计数、逐日明细、空窗口、以及「坏了也不抛」。"""

    def _collect(self, *, docs=_UNSET, days=5, load_documents=None,
                 track_rows=_UNSET, series_for=_UNSET, bench_series=None):
        payload = _docs() if docs is _UNSET else docs
        return job.collect_rows(
            days=days, today=FIXED_TODAY,
            load_documents=load_documents or _loader(payload),
            track_rows=_rows_for if track_rows is _UNSET else track_rows,
            series_for=_no_series if series_for is _UNSET else series_for,
            bench_series=bench_series)

    def test_counts_and_per_document_detail(self):
        result = self._collect()
        self.assertEqual((result["start"], result["end"]),
                         ("2026-11-14", "2026-11-18"))
        self.assertEqual(result["docs"], 2)
        self.assertEqual(result["rows"], 3)      # 2 + 1 只候选
        self.assertEqual(result["per_doc"], [
            {"day": "2026-11-17", "candidates": 2, "rows": 2, "failed": False},
            {"day": "2026-11-18", "candidates": 1, "rows": 1, "failed": False},
        ])
        self.assertNotIn("error", result)
        self.assertEqual(tuple(result), job.RESULT_KEYS)

    def test_window_is_forwarded_to_loader(self):
        seen = []
        result = self._collect(days=7, load_documents=_loader(_docs(), seen))
        self.assertEqual(seen, [("2026-11-12", "2026-11-18")])
        self.assertEqual((result["start"], result["end"]),
                         ("2026-11-12", "2026-11-18"))

    def test_none_documents_is_empty_window_not_error(self):
        result = self._collect(load_documents=_loader(None))
        self.assertEqual(result["docs"], 0)
        self.assertEqual(result["rows"], 0)
        self.assertEqual(result["per_doc"], [])
        self.assertNotIn("error", result)

    def test_non_list_documents_is_empty_window(self):
        result = self._collect(load_documents=_loader({"date": "2026-11-18"}))
        self.assertEqual((result["docs"], result["rows"], result["per_doc"]),
                         (0, 0, []))
        self.assertNotIn("error", result)

    def test_empty_list_keeps_window(self):
        result = self._collect(docs=[])
        self.assertEqual((result["start"], result["end"]),
                         ("2026-11-14", "2026-11-18"))
        self.assertEqual(result["docs"], 0)

    def test_document_read_failure_returns_error(self):
        boom = RuntimeError("MongoDB 不可用（get_db() 返回 None）")
        # assertLogs 兼任两件事：断言降级时确实留了 warning，且不往 stderr 打。
        with self.assertLogs(level="WARNING"):
            result = self._collect(load_documents=_loader(None, exc=boom))
        self.assertEqual(result["error"], f"RuntimeError: {boom}")
        self.assertEqual(result["docs"], 0)
        self.assertEqual(result["rows"], 0)
        self.assertEqual(result["per_doc"], [])
        # 出错也保持完整形状：调用方不必先判 error 再取键。
        self.assertEqual(tuple(result), job.RESULT_KEYS + ("error",))

    def test_document_expansion_failure_marks_failed(self):
        """单份文档展开失败由 ``track_documents`` 吞掉：记 failed，不是 error。"""
        def boom(doc, *, series_for, bench_series=None):
            raise ValueError("坏文档")

        with self.assertLogs(level="WARNING"):   # 引擎逐份记 warning，且不打 stderr
            result = self._collect(track_rows=boom)
        self.assertNotIn("error", result)
        self.assertEqual(result["docs"], 2)
        self.assertEqual(result["rows"], 0)
        self.assertEqual([item["failed"] for item in result["per_doc"]],
                         [True, True])

    def test_injected_dependencies_skip_real_benchmark(self):
        """只要注入了一个取数依赖，就不该去 load_bars（否则单测会连库）。"""
        calls = []
        with mock.patch.object(job, "_bench_series",
                               lambda script: calls.append(script)):
            result = self._collect()
        self.assertEqual(calls, [])
        self.assertNotIn("error", result)

    def test_benchmark_reaches_track_rows(self):
        seen = {}

        def rows_for(doc, *, series_for, bench_series=None):
            seen["bench"] = bench_series
            return _rows_for(doc, series_for=series_for)

        result = self._collect(track_rows=rows_for)
        self.assertIsNone(seen["bench"])         # 离线调用：不替我们编基准

        bench = (["2026-11-17", "2026-11-18"], [100.0, 101.0])
        self._collect(track_rows=rows_for, bench_series=bench)
        self.assertIs(seen["bench"], bench)      # 显式给的基准原样透传


# ── run_append ─────────────────────────────────────────────────────────────

class TrackJobRunAppendTest(unittest.TestCase):
    """每日追加：把行交给 ``append_track``，报实际写入行数，失败不抛。"""

    def _run(self, *, path="data/track.jsonl", recorder=None, days=_UNSET,
             load_documents=None):
        recorder = recorder if recorder is not None else _Recorder(result=2)
        kwargs = {"path": path, "append_track": recorder,
                  "load_documents": load_documents or _loader(_docs()),
                  "track_rows": _rows_for, "series_for": _no_series}
        if days is not _UNSET:
            kwargs["days"] = days
        return job.run_append(today=FIXED_TODAY, **kwargs), recorder

    def test_written_and_mode(self):
        result, _recorder = self._run()
        self.assertEqual(result["written"], 2)   # append_track 说去重后新增 2
        self.assertEqual(result["mode"], "append")
        self.assertEqual(result["rows"], 3)      # 展开出来 3 行
        self.assertEqual(result["docs"], 2)
        self.assertNotIn("error", result)

    def test_rows_and_path_are_forwarded(self):
        _result, recorder = self._run(path="data/custom.jsonl")
        path, rows = recorder.calls[0]
        self.assertEqual(path, "data/custom.jsonl")
        self.assertEqual([row["code"] for row in rows],
                         ["600001", "600002", "600003"])

    def test_zero_written_is_success_not_error(self):
        result, recorder = self._run(recorder=_Recorder(result=0))
        self.assertEqual(len(recorder.calls), 1)  # 落盘照调，只是主键都在
        self.assertEqual(result["written"], 0)
        self.assertNotIn("error", result)

    def test_default_days_is_five(self):
        seen = []
        result, _recorder = self._run(load_documents=_loader(_docs(), seen))
        self.assertEqual(seen, [("2026-11-14", "2026-11-18")])
        self.assertEqual(result["mode"], "append")

    def test_default_path_falls_back(self):
        from backend.scripts.recommendation_track import DEFAULT_APPEND

        _result, recorder = self._run(path=None)
        self.assertEqual(recorder.calls[0][0], DEFAULT_APPEND)

    def test_blank_path_falls_back(self):
        from backend.scripts.recommendation_track import DEFAULT_APPEND

        _result, recorder = self._run(path="   ")
        self.assertEqual(recorder.calls[0][0], DEFAULT_APPEND)

    def test_collect_error_skips_append(self):
        boom = RuntimeError("MongoDB 不可用（get_db() 返回 None）")
        with self.assertLogs(level="WARNING"):
            result, recorder = self._run(load_documents=_loader(None, exc=boom))
        self.assertEqual(recorder.calls, [])     # 一行都没写
        self.assertEqual(result["written"], 0)
        self.assertEqual(result["mode"], "append")
        self.assertIn("RuntimeError", result["error"])

    def test_write_failure_is_reported_not_raised(self):
        recorder = _Recorder(exc=OSError("磁盘已满"))
        with self.assertLogs(level="WARNING"):
            result, _recorder = self._run(recorder=recorder)
        self.assertEqual(result["written"], 0)
        self.assertEqual(result["error"], "OSError: 磁盘已满")
        self.assertEqual(result["mode"], "append")


# ── run_rebuild ────────────────────────────────────────────────────────────

MERGE_STATS = {"added": 3, "updated": 4, "kept": 5, "dropped": 1, "total": 11}


class TrackJobRunRebuildTest(unittest.TestCase):
    """周六重建：``merge_track`` 计数平铺进结果，默认窗口 180 天。"""

    def _run(self, *, path="data/track.jsonl", recorder=None, days=_UNSET,
             load_documents=None):
        recorder = (recorder if recorder is not None
                    else _Recorder(result=dict(MERGE_STATS)))
        kwargs = {"path": path, "merge_track": recorder,
                  "load_documents": load_documents or _loader(_docs()),
                  "track_rows": _rows_for, "series_for": _no_series}
        if days is not _UNSET:
            kwargs["days"] = days
        return job.run_rebuild(today=FIXED_TODAY, **kwargs), recorder

    def test_merge_counts_are_flattened(self):
        result, _recorder = self._run()
        self.assertEqual(result["mode"], "rebuild")
        for key in job.MERGE_KEYS:
            self.assertEqual(result[key], MERGE_STATS[key], key)
        self.assertEqual(result["rows"], 3)
        self.assertEqual(result["docs"], 2)
        self.assertNotIn("error", result)
        self.assertNotIn("written", result)      # 重建报计数，不报 written

    def test_default_window_covers_sixty_trading_days(self):
        """180 个自然日：60 个交易日的收益才等得到（90 天会卡在边界上）。

        2026-11-18 实测 `--days 90` 的 60 日样本 n=0，所以默认窗口放大一倍；
        `merge_track` 只覆盖主键、窗口外的旧行照旧保留。
        """
        seen = []
        result, _recorder = self._run(load_documents=_loader(_docs(), seen))
        start = (FIXED_TODAY - timedelta(days=179)).isoformat()
        self.assertEqual(seen, [(start, "2026-11-18")])
        self.assertEqual(result["start"], "2026-05-23")
        self.assertEqual(job.REBUILD_DAYS, 180)

    def test_rows_and_path_are_forwarded(self):
        _result, recorder = self._run(path="data/custom.jsonl")
        path, rows = recorder.calls[0]
        self.assertEqual(path, "data/custom.jsonl")
        self.assertEqual(len(rows), 3)

    def test_missing_counts_become_zero(self):
        result, _recorder = self._run(recorder=_Recorder(result={}))
        self.assertEqual({key: result[key] for key in job.MERGE_KEYS},
                         {key: 0 for key in job.MERGE_KEYS})
        self.assertEqual(result["mode"], "rebuild")

    def test_non_mapping_counts_become_zero(self):
        result, _recorder = self._run(recorder=_Recorder(result=None))
        self.assertEqual(sum(result[key] for key in job.MERGE_KEYS), 0)
        self.assertNotIn("error", result)

    def test_extra_count_keys_are_not_leaked(self):
        stats = dict(MERGE_STATS, weird=9)
        result, _recorder = self._run(recorder=_Recorder(result=stats))
        self.assertNotIn("weird", result)
        self.assertEqual(result["total"], 11)

    def test_collect_error_skips_merge(self):
        boom = RuntimeError("MongoDB 不可用（get_db() 返回 None）")
        with self.assertLogs(level="WARNING"):
            result, recorder = self._run(load_documents=_loader(None, exc=boom))
        self.assertEqual(recorder.calls, [])     # 台账没被重写
        self.assertEqual(result["mode"], "rebuild")
        self.assertEqual(sum(result[key] for key in job.MERGE_KEYS), 0)
        self.assertIn("RuntimeError", result["error"])

    def test_merge_failure_is_reported_not_raised(self):
        recorder = _Recorder(exc=OSError("只读文件系统"))
        with self.assertLogs(level="WARNING"):
            result, _recorder = self._run(recorder=recorder)
        self.assertEqual(result["error"], "OSError: 只读文件系统")
        self.assertEqual(sum(result[key] for key in job.MERGE_KEYS), 0)
        self.assertEqual(result["mode"], "rebuild")


if __name__ == "__main__":
    unittest.main(verbosity=2)
