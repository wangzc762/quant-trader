"""`backend.scripts.warm_score_cache` 的单测（不连 Mongo、不起真实进程池）。

外部边界全部打桩：
- 交易日历 / 运行口径 / 缓存 / 算分 / 进程池 → 模块级钩子或 `mock.patch`；
- `ProcessPoolExecutor` → `InlineExecutor`（`submit` 当场在本进程算完，返回已完成
  的 Future），所以不会 spawn 解释器，也不会卡住整个测试套件；
- `ScoreCache` → `RecordingCache`（只记 put/prefetch/flush，不碰库）。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import pickle
import tempfile
import unittest
from concurrent.futures import Future
from unittest import mock

from backend.scripts import warm_score_cache as warm


def _run(argv):
    """跑 main 并收走 stdout/stderr，返回 (rc, stdout, stderr)。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = warm.main(argv)
    return rc, out.getvalue(), err.getvalue()


class _Frame:
    """假 DataFrame：只实现 `load_calendar` 用到的 `columns` / `[key]` / `tolist`。"""

    columns = ("date", "close")

    def __init__(self, dates):
        self._dates = list(dates)

    def __getitem__(self, key):
        if key != "date":
            raise KeyError(key)
        return self

    def tolist(self):
        return list(self._dates)


class RecordingCache:
    """假缓存：只记录调用，绝不碰 Mongo。"""

    def __init__(self, existing=None):
        self.existing = dict(existing or {})       # {(code, date): payload}
        self.puts = []
        self.flushes = 0
        self.prefetches = []
        self.hits = 0

    def prefetch(self, date, codes):
        self.prefetches.append((date, list(codes)))
        return sum(1 for (_code, day) in self.existing if day == date)

    def get(self, code, date):
        payload = self.existing.get((code, date))
        if payload is None:
            return None
        self.hits += 1
        return dict(payload)

    def put(self, code, date, result, tag="default"):
        self.puts.append((code, date, dict(result), tag))
        self.existing[(code, date)] = dict(result)

    def flush(self):
        self.flushes += 1
        return len(self.puts)


class InlineExecutor:
    """假进程池：`submit` 立即在**本进程**执行，返回已完成的 Future。"""

    instances: list["InlineExecutor"] = []

    def __init__(self, max_workers=None):
        self.max_workers = max_workers
        self.batches = []
        InlineExecutor.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def submit(self, fn, batch):
        self.batches.append(list(batch))
        future: Future = Future()
        try:
            future.set_result(fn(batch))
        except BaseException as exc:          # noqa: BLE001 - 假装子进程整批挂掉
            future.set_exception(exc)
        return future


class WarmScoreCalendarTest(unittest.TestCase):
    def test_reads_index_dates_sorted_and_clipped(self):
        frame = _Frame(["2024-01-03", "2024-01-02", "2024-01-02", "2023-12-29"])
        with mock.patch("backend.engine.bar_store.load_bars", return_value=frame) as load:
            dates = warm.load_calendar("2024-01-01", "2024-01-05")
        self.assertEqual(dates, ["2024-01-02", "2024-01-03"])
        load.assert_called_once_with(warm.INDEX_CODE, "2024-01-01", "2024-01-05")

    def test_missing_bars_gives_empty_calendar(self):
        with mock.patch("backend.engine.bar_store.load_bars", return_value=None):
            self.assertEqual(warm.load_calendar("2024-01-01", "2024-01-05"), [])


class WarmScoreMakePointsTest(unittest.TestCase):
    def test_cartesian_product_is_date_major(self):
        points = warm.make_points(["600000", "000001"], ["2024-01-03", "2024-01-02"])
        self.assertEqual(points, [
            ("000001", "2024-01-02"),
            ("600000", "2024-01-02"),
            ("000001", "2024-01-03"),
            ("600000", "2024-01-03"),
        ])

    def test_normalizes_and_dedupes_both_sides(self):
        points = warm.make_points(
            ["600000.SH", "600000", " 000001 ", "", None],
            ["2024-01-02 00:00:00", "2024-01-02"],
        )
        self.assertEqual(points, [("000001", "2024-01-02"), ("600000", "2024-01-02")])

    def test_empty_side_yields_no_points(self):
        self.assertEqual(warm.make_points([], ["2024-01-02"]), [])
        self.assertEqual(warm.make_points(["600000"], []), [])

    def test_chunk_points_respects_size_and_never_zero(self):
        points = [("000001", f"2024-01-0{day}") for day in range(1, 6)]
        self.assertEqual([len(chunk) for chunk in warm.chunk_points(points, 2)], [2, 2, 1])
        self.assertEqual(len(warm.chunk_points(points, 0)), 5)


class WarmScoreBatchTest(unittest.TestCase):
    def test_calls_evaluate_symbol_with_as_of_date(self):
        fake = mock.Mock(return_value={"score": 0.71, "evaluable": True, "data_gap": None})
        with mock.patch("backend.engine.qbot_strategies.evaluate_symbol", fake):
            rows = warm.score_batch([("600000", "2024-01-02")])
        fake.assert_called_once_with("600000", as_of_date="2024-01-02")
        self.assertEqual(rows, [{
            "code": "600000", "date": "2024-01-02",
            "score": 0.71, "evaluable": True, "data_gap": None,
            "signals": [], "coverage": None,
        }])

    def test_keeps_unevaluable_point_with_placeholder_score(self):
        fake = mock.Mock(return_value={
            "score": 0.5, "evaluable": False, "data_gap": "bars",
            "summary": "K线不足", "signals": [], "coverage": {},
        })
        with mock.patch("backend.engine.qbot_strategies.evaluate_symbol", fake):
            rows = warm.score_batch([("000001", "2024-01-02")])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["evaluable"], False)
        self.assertEqual(rows[0]["data_gap"], "bars")
        self.assertEqual(rows[0]["score"], 0.5)
        self.assertEqual(set(rows[0]),
                         {"code", "date", "score", "evaluable", "data_gap",
                          "signals", "coverage"})

    def test_point_exception_becomes_error_row_and_batch_continues(self):
        fake = mock.Mock(side_effect=[
            RuntimeError("boom"),
            {"score": 0.8, "evaluable": True, "data_gap": None},
        ])
        with mock.patch("backend.engine.qbot_strategies.evaluate_symbol", fake):
            rows = warm.score_batch([("600000", "2024-01-02"), ("000001", "2024-01-02")])
        self.assertEqual(len(rows), 2)
        self.assertIn("RuntimeError: boom", rows[0]["error"])
        self.assertEqual(rows[0]["evaluable"], False)
        self.assertEqual(rows[1]["score"], 0.8)
        self.assertNotIn("error", rows[1])

    def test_rows_carry_signals_but_drop_display_fields(self):
        fake = mock.Mock(return_value={
            "score": 0.66, "evaluable": True, "data_gap": None,
            "signals": [{"name": "macd", "vote": 1}], "summary": "ok", "coverage": 0.86,
        })
        with mock.patch("backend.engine.qbot_strategies.evaluate_symbol", fake):
            rows = warm.score_batch([("600000", "2024-01-02")])
        # `signals` 必须留下（引擎要用它按 factor_weights 重算分数），
        # 展示字段（summary）不落缓存。
        self.assertEqual(rows[0]["signals"], [{"name": "macd", "vote": 1}])
        self.assertEqual(rows[0]["coverage"], 0.86)
        self.assertNotIn("summary", rows[0])
        self.assertEqual(pickle.loads(pickle.dumps(rows)), rows)

    def test_signals_of_rejects_non_list_payloads(self):
        self.assertEqual(warm._signals_of({"signals": "oops"}), [])
        self.assertEqual(warm._signals_of({"signals": None}), [])
        self.assertEqual(warm._signals_of({}), [])
        self.assertEqual(warm._signals_of(["not", "a", "dict"]), [])
        self.assertEqual(
            warm._signals_of({"signals": [{"name": "rsi"}, None, "x"]}),
            [{"name": "rsi"}],
        )


class WarmScoreWriteTest(unittest.TestCase):
    def test_writes_unevaluable_rows_too(self):
        cache = RecordingCache()
        rows = [
            {"code": "600000", "date": "2024-01-02", "score": 0.8,
             "evaluable": True, "data_gap": None},
            {"code": "000001", "date": "2024-01-02", "score": 0.5,
             "evaluable": False, "data_gap": "bars"},
        ]
        self.assertEqual(warm.write_points(cache, rows), 2)
        self.assertEqual([item[:2] for item in cache.puts],
                         [("600000", "2024-01-02"), ("000001", "2024-01-02")])
        self.assertEqual(cache.puts[1][2],
                         {"score": 0.5, "evaluable": False, "data_gap": "bars"})
        self.assertEqual(cache.puts[0][3], "default")

    def test_error_rows_are_not_written(self):
        cache = RecordingCache()
        rows = [{"code": "600000", "date": "2024-01-02", "score": None,
                 "evaluable": False, "data_gap": None, "error": "RuntimeError: boom"}]
        self.assertEqual(warm.write_points(cache, rows), 0)
        self.assertEqual(cache.puts, [])

    def test_missing_score_falls_back_to_neutral(self):
        cache = RecordingCache()
        warm.write_points(cache, [{"code": "600000", "date": "2024-01-02",
                                   "score": None, "evaluable": True, "data_gap": None}])
        self.assertEqual(cache.puts[0][2]["score"], 0.5)

    def test_signals_are_written_so_engine_can_rescore(self):
        cache = RecordingCache()
        signals = [{"name": "macd", "vote": 1}, {"name": "rsi", "vote": -1}]
        warm.write_points(cache, [{
            "code": "600000", "date": "2024-01-02", "score": 0.71,
            "evaluable": True, "data_gap": None,
            "signals": signals, "coverage": 0.86,
        }])
        payload = cache.puts[0][2]
        self.assertEqual(payload["signals"], signals)
        self.assertEqual(payload["coverage"], 0.86)
        self.assertEqual(payload["score"], 0.71)

    def test_empty_signals_are_omitted_to_force_fresh_compute(self):
        cache = RecordingCache()
        warm.write_points(cache, [{
            "code": "600000", "date": "2024-01-02", "score": 0.71,
            "evaluable": True, "data_gap": None, "signals": [],
        }])
        # 没有 signals 就不写这个键：引擎的 `_rescore_cached` 会返回 None，
        # 从而「当作未命中、现算覆盖」，而不是用 0.5 悄悄改写读数。
        self.assertNotIn("signals", cache.puts[0][2])

    def test_rows_without_code_or_date_are_skipped(self):
        cache = RecordingCache()
        self.assertEqual(warm.write_points(cache, [{"code": "", "date": "2024-01-02"}]), 0)
        self.assertEqual(warm.write_points(cache, [{"code": "600000", "date": ""}]), 0)


class WarmScoreCliTest(unittest.TestCase):
    _RANGE = ["--start", "2024-01-02", "--end", "2024-01-03"]

    def test_missing_codes_file_is_rc2(self):
        rc, _out, err = _run(self._RANGE)
        self.assertEqual(rc, 2)
        self.assertIn("--codes-file", err)

    def test_workers_zero_is_rc2(self):
        rc, _out, err = _run(self._RANGE + ["--workers", "0"])
        self.assertEqual(rc, 2)
        self.assertIn("--workers", err)

    def test_chunk_zero_is_rc2(self):
        rc, _out, err = _run(self._RANGE + ["--chunk", "0"])
        self.assertEqual(rc, 2)
        self.assertIn("--chunk", err)

    def test_start_after_end_is_rc2(self):
        rc, _out, err = _run(["--start", "2024-01-03", "--end", "2024-01-02"])
        self.assertEqual(rc, 2)
        self.assertIn("--start", err)

    def test_bad_date_is_rc2(self):
        rc, _out, err = _run(["--start", "2024/01/02", "--end", "2024-01-03"])
        self.assertEqual(rc, 2)
        self.assertIn("YYYY-MM-DD", err)

    def test_nonexistent_codes_file_is_rc2(self):
        missing = os.path.join(tempfile.gettempdir(), "warm_score_no_such_file.txt")
        rc, _out, err = _run(self._RANGE + ["--codes-file", missing])
        self.assertEqual(rc, 2)
        self.assertIn("不存在", err)

    def test_empty_codes_file_is_rc2(self):
        handle, path = tempfile.mkstemp(suffix=".txt")
        os.close(handle)
        self.addCleanup(os.unlink, path)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("# 只有注释\n\n")
        rc, _out, err = _run(self._RANGE + ["--codes-file", path])
        self.assertEqual(rc, 2)
        self.assertIn("没有可用代码", err)

    def test_help_exits_zero(self):
        rc, out, _err = _run(["--help"])
        self.assertEqual(rc, 0)
        self.assertIn("--codes-file", out)
        self.assertIn("--dry-run", out)


class WarmScoreDryRunTest(unittest.TestCase):
    def setUp(self):
        handle, self.codes_file = tempfile.mkstemp(suffix=".txt")
        os.close(handle)
        self.addCleanup(os.unlink, self.codes_file)
        with open(self.codes_file, "w", encoding="utf-8") as fh:
            fh.write("600000\n000001\n000002\n")
        handle, self.json_path = tempfile.mkstemp(suffix=".json")
        os.close(handle)
        self.addCleanup(os.unlink, self.json_path)

    def _argv(self, *extra):
        return ["--codes-file", self.codes_file,
                "--start", "2024-01-02", "--end", "2024-01-03", *extra]

    def test_counts_tasks_only_without_scoring_or_cache(self):
        cache_guard = mock.Mock(side_effect=AssertionError("dry-run 不该建缓存"))
        score_guard = mock.Mock(side_effect=AssertionError("dry-run 不该算分"))
        pool_guard = mock.Mock(side_effect=AssertionError("dry-run 不该起进程池"))
        with mock.patch.object(warm, "load_calendar",
                               return_value=["2024-01-02", "2024-01-03"]), \
                mock.patch.object(warm, "runtime_banner",
                                  return_value={"offline": True,
                                                "bars_collection": "daily_bars_frozen"}), \
                mock.patch.object(warm, "make_cache", cache_guard), \
                mock.patch.object(warm, "score_batch", score_guard), \
                mock.patch.object(warm, "ProcessPoolExecutor", pool_guard):
            rc, out, _err = _run(self._argv("--chunk", "2", "--dry-run",
                                            "--json", self.json_path))

        self.assertEqual(rc, 0)
        self.assertIn("点数=6", out)
        self.assertIn("任务数=3", out)
        self.assertIn("dry-run", out)
        self.assertIn("daily_bars_frozen", out)
        cache_guard.assert_not_called()
        score_guard.assert_not_called()
        pool_guard.assert_not_called()

        with open(self.json_path, encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertEqual(payload["dry_run"], True)
        self.assertEqual(payload["codes"], 3)
        self.assertEqual(payload["days"], 2)
        self.assertEqual(payload["points"], 6)
        self.assertEqual(payload["tasks"], 3)


class WarmScoreMainTest(unittest.TestCase):
    def setUp(self):
        InlineExecutor.instances = []
        handle, self.codes_file = tempfile.mkstemp(suffix=".txt")
        os.close(handle)
        self.addCleanup(os.unlink, self.codes_file)
        with open(self.codes_file, "w", encoding="utf-8") as fh:
            fh.write("600000\n000001\n000002\n")
        handle, self.json_path = tempfile.mkstemp(suffix=".json")
        os.close(handle)
        self.addCleanup(os.unlink, self.json_path)

    def _argv(self, *extra):
        return ["--codes-file", self.codes_file,
                "--start", "2024-01-02", "--end", "2024-01-03", *extra]

    @contextlib.contextmanager
    def _stub(self, dates, cache, on_score, *, executor=InlineExecutor):
        """把 main 的外部边界全部换掉：日历/口径/缓存/算分/进程池。"""
        with mock.patch.object(warm, "load_calendar", return_value=list(dates)), \
                mock.patch.object(warm, "runtime_banner",
                                  return_value={"offline": True,
                                                "bars_collection": "daily_bars_frozen"}), \
                mock.patch.object(warm, "make_cache", lambda *_a, **_k: cache), \
                mock.patch.object(warm, "score_batch", side_effect=on_score), \
                mock.patch.object(warm, "ProcessPoolExecutor", executor):
            yield

    def test_scores_writes_and_prints_stats(self):
        cache = RecordingCache()
        batches = []

        def fake_score(points):
            batches.append([tuple(point) for point in points])
            return [{"code": code, "date": date, "score": 0.6,
                     "evaluable": True, "data_gap": None} for code, date in points]

        with self._stub(["2024-01-02", "2024-01-03"], cache, fake_score):
            rc, out, err = _run(self._argv("--workers", "2", "--chunk", "2",
                                           "--namespace", "test:ns",
                                           "--json", self.json_path))

        self.assertEqual(rc, 0, err)
        self.assertIn("离线模式 offline=True", out)
        self.assertIn("daily_bars_frozen", out)
        self.assertIn("处理点数=6/6", out)
        self.assertIn("命中跳过=0", out)
        self.assertIn("evaluable=6 (100.0%)", out)
        self.assertIn("写入=6", out)
        self.assertIn("错误=0", out)
        self.assertEqual(batches[0],
                         [("000001", "2024-01-02"), ("000002", "2024-01-02")])
        self.assertEqual(len(batches), 3)
        self.assertEqual(len(cache.puts), 6)
        self.assertEqual(cache.flushes, 1)
        self.assertEqual(InlineExecutor.instances[-1].max_workers, 2)

        with open(self.json_path, encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertEqual(payload["namespace"], "test:ns")
        self.assertEqual(payload["points"], 6)
        self.assertEqual(payload["skipped"], 0)
        self.assertEqual(payload["tasks"], 3)
        self.assertEqual(payload["processed"], 6)
        self.assertEqual(payload["evaluable"], 6)
        self.assertEqual(payload["evaluable_ratio"], 1.0)
        self.assertEqual(payload["written"], 6)
        self.assertEqual(payload["persisted"], 6)
        self.assertEqual(payload["errors"], 0)
        self.assertEqual(payload["offline"], True)
        self.assertEqual(payload["bars_collection"], "daily_bars_frozen")

    def test_already_cached_points_are_skipped(self):
        cache = RecordingCache({
            ("600000", "2024-01-02"): {"score": 0.9, "evaluable": True},
        })
        batches = []

        def fake_score(points):
            batches.append([tuple(point) for point in points])
            return [{"code": code, "date": date, "score": 0.6,
                     "evaluable": True, "data_gap": None} for code, date in points]

        with self._stub(["2024-01-02", "2024-01-03"], cache, fake_score):
            rc, out, _err = _run(self._argv("--chunk", "10", "--namespace", "test:ns"))

        self.assertEqual(rc, 0)
        self.assertIn("命中跳过=1", out)
        self.assertIn("处理点数=5/5", out)
        sent = [point for batch in batches for point in batch]
        self.assertEqual(len(sent), 5)
        self.assertNotIn(("600000", "2024-01-02"), sent)
        self.assertEqual(len(cache.puts), 5)
        self.assertEqual([date for date, _codes in cache.prefetches],
                         ["2024-01-02", "2024-01-03"])

    def test_errors_are_counted_and_only_first_five_printed(self):
        cache = RecordingCache()

        def fake_score(points):
            return [{"code": code, "date": date, "score": None, "evaluable": False,
                     "data_gap": None, "error": f"RuntimeError: boom-{code}"}
                    for code, date in points]

        with self._stub(["2024-01-02", "2024-01-03"], cache, fake_score):
            rc, out, err = _run(self._argv("--chunk", "10", "--namespace", "test:ns"))

        self.assertEqual(rc, 0)
        self.assertIn("错误=6", out)
        self.assertIn("写入=0", out)
        self.assertIn("evaluable=0 (0.0%)", out)
        self.assertEqual(err.count("RuntimeError: boom-"), 5)
        self.assertEqual(cache.puts, [])
        self.assertEqual(cache.flushes, 1)

    def test_failed_batch_does_not_abort_the_run(self):
        cache = RecordingCache()
        calls = {"n": 0}

        def flaky(points):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("worker died")
            return [{"code": code, "date": date, "score": 0.6,
                     "evaluable": True, "data_gap": None} for code, date in points]

        with self._stub(["2024-01-02", "2024-01-03"], cache, flaky):
            rc, out, err = _run(self._argv("--workers", "2", "--chunk", "2",
                                           "--namespace", "test:ns"))

        self.assertEqual(rc, 0)
        self.assertIn("处理点数=4/6", out)
        self.assertIn("错误=2", out)
        self.assertIn("整批 2 点失败", err)
        self.assertEqual(len(cache.puts), 4)

    def test_no_pending_points_skips_pool_but_flushes(self):
        cache = RecordingCache({
            (code, date): {"score": 0.5, "evaluable": True}
            for date in ("2024-01-02", "2024-01-03")
            for code in ("000001", "000002", "600000")
        })
        score_guard = mock.Mock(side_effect=AssertionError("不该算分"))
        pool_guard = mock.Mock(side_effect=AssertionError("不该起进程池"))
        with self._stub(["2024-01-02", "2024-01-03"], cache, score_guard,
                        executor=pool_guard):
            rc, out, _err = _run(self._argv("--namespace", "test:ns"))

        self.assertEqual(rc, 0)
        self.assertIn("待跑任务数=0", out)
        self.assertIn("处理点数=0/0", out)
        self.assertEqual(cache.flushes, 1)
        score_guard.assert_not_called()
        pool_guard.assert_not_called()

    def test_default_namespace_is_used_when_not_given(self):
        cache = RecordingCache()

        def fake_score(points):
            return [{"code": code, "date": date, "score": 0.6,
                     "evaluable": True, "data_gap": None} for code, date in points]

        with self._stub(["2024-01-02"], cache, fake_score), \
                mock.patch.object(warm.score_cache, "default_namespace",
                                  return_value="daily_bars:wsig:bo1"):
            rc, out, _err = _run(self._argv("--chunk", "10"))

        self.assertEqual(rc, 0)
        self.assertIn("命名空间=daily_bars:wsig:bo1", out)


if __name__ == "__main__":
    unittest.main()
