"""`backend/scripts/backfill_stock_bars` 的单元测试（全打桩，不联网、不连库）。

打桩范围刻意收在四个边界上，被测的缺口计算 / 重试 / 并发聚合逻辑都用真代码跑：

- `bar_store.coverage` / `load_bars` / `save_bars`：库只在这三个函数后面，
  替掉它们，`daily_bars` 的读写就不会碰到 Mongo（本机也没装 pymongo）。
- `_fetch_window`：唯一发网络请求的薄封装，替掉它就切断了 akshare 与 BaoStock。
- `time`：换成假时钟，重试用例断言退避序列，而不是真的等 1 秒、2 秒。
"""
from __future__ import annotations

import io
import logging
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from backend.scripts import backfill_stock_bars as bf


class _FakeClock:
    """替掉模块里的 `time`：`sleep` 只记账，`monotonic` 跟着推进。"""

    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _FakeDF:
    """只实现 `_persist` 用到的那部分：`attrs["source"]`。"""

    def __init__(self, source: str = "em", rows: int = 10):
        self.attrs = {"source": source}
        self.rows = rows


class BackfillTestCase(unittest.TestCase):
    def setUp(self):
        # 失败路径会 logger.warning，测试输出里不需要这些噪声
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

        self.clock = _FakeClock()
        self.time = self._start(mock.patch.object(bf, "time", self.clock))
        self.coverage = self._start(mock.patch.object(
            bf.bar_store, "coverage", return_value=(None, None, 0)))
        self.load = self._start(mock.patch.object(
            bf.bar_store, "load_bars", return_value=None))
        self.save = self._start(mock.patch.object(
            bf.bar_store, "save_bars", return_value=0))
        self.fetch = self._start(mock.patch.object(
            bf, "_fetch_window", return_value=None))

    def _start(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _cover(self, mapping):
        """按代码返回 coverage；未列出的视为空库。"""
        self.coverage.side_effect = lambda code: mapping.get(code, (None, None, 0))

    # ── ① 幂等：已覆盖就一次请求都不发 ────────────────────────────────────

    def test_fully_covered_range_is_skipped(self):
        self.coverage.return_value = ("2023-01-01", "2025-12-31", 700)
        stats = bf.backfill(["600519", "000858"], "2023-01-01", "2024-12-31",
                            workers=1)

        self.assertEqual(self.fetch.call_count, 0)
        self.assertEqual(self.save.call_count, 0)
        self.assertEqual(stats, {"ok": 0, "skipped": 2, "failed": 0, "rows": 0})

    # ── ② 只补缺失段：头尾两段，边界与库存重叠 ───────────────────────────

    def test_partial_coverage_requests_only_missing_ranges(self):
        # 库存 2024-06-03..2024-12-31，缺 2023-01-01..2024-06-02 与 2025-01-01..
        self.coverage.return_value = ("2024-06-03", "2024-12-31", 140)
        self.fetch.side_effect = lambda *a: _FakeDF()
        self.save.return_value = 7

        segments = bf.missing_ranges("600519", "2023-01-01", "2025-06-30")
        self.assertEqual(segments, [("2023-01-01", "2024-06-08"),
                                    ("2024-12-26", "2025-06-30")])

        stats = bf.backfill(["600519"], "2023-01-01", "2025-06-30", workers=1)

        self.assertEqual([c.args for c in self.fetch.call_args_list],
                         [("600519", "2023-01-01", "2024-06-08", None),
                          ("600519", "2024-12-26", "2025-06-30", None)])
        self.assertEqual(self.save.call_count, 2)
        self.save.assert_called_with("600519", mock.ANY, src="em")
        self.assertEqual(stats, {"ok": 1, "skipped": 0, "failed": 0, "rows": 14})

    def test_tail_only_gap_fetches_one_overlapping_window(self):
        # 日常增量：只差最后一段，且从 last-5 天起拉，保证跨源有重叠可比基准
        self.coverage.return_value = ("2023-01-01", "2024-12-31", 400)
        self.fetch.side_effect = lambda *a: _FakeDF()

        bf.backfill(["600519"], "2023-01-01", "2025-06-30", workers=1)

        self.assertEqual([c.args for c in self.fetch.call_args_list],
                         [("600519", "2024-12-26", "2025-06-30", None)])

    def test_force_refetches_the_whole_range(self):
        self.coverage.return_value = ("2023-01-01", "2025-12-31", 700)
        self.fetch.side_effect = lambda *a: _FakeDF()

        bf.backfill(["600519"], "2023-01-01", "2025-06-30", workers=1, force=True)

        self.assertEqual([c.args for c in self.fetch.call_args_list],
                         [("600519", "2023-01-01", "2025-06-30", None)])

    def test_etf_codes_use_the_etf_instrument_type(self):
        self.fetch.side_effect = lambda *a: _FakeDF()
        bf.backfill(["510300"], "2023-01-01", "2023-06-30", workers=1)
        self.assertEqual(self.fetch.call_args.args[3], "etf_sector")

    # ── ③ 单只失败不影响其它 ─────────────────────────────────────────────

    def test_one_failure_does_not_stop_the_batch(self):
        def _fetch(code, *args):
            if code == "000858":
                raise RuntimeError("上游 502")
            return _FakeDF()

        self.fetch.side_effect = _fetch
        self.save.return_value = 7

        stats = bf.backfill(["600519", "000858", "600036"], "2023-01-01",
                            "2023-12-31", workers=1, retries=0)

        self.assertEqual([c.args[0] for c in self.fetch.call_args_list],
                         ["600519", "000858", "600036"])
        self.assertEqual(stats, {"ok": 2, "skipped": 0, "failed": 1, "rows": 14})

    def test_threaded_batch_aggregates_in_caller_thread(self):
        self.fetch.side_effect = lambda *a: _FakeDF()
        self.save.return_value = 7

        stats = bf.backfill(["600519", "000858", "600036"], "2023-01-01",
                            "2023-12-31", workers=2)

        self.assertEqual(self.fetch.call_count, 3)
        self.assertEqual(stats, {"ok": 3, "skipped": 0, "failed": 0, "rows": 21})

    # ── ④ 统计：字段、类型、非法代码 ─────────────────────────────────────

    def test_stats_fields_and_types(self):
        self._cover({"600519": ("2023-01-01", "2023-12-31", 240)})

        def _fetch(code, *args):
            if code == "600036":
                raise RuntimeError("boom")
            return _FakeDF()

        self.fetch.side_effect = _fetch
        self.save.return_value = 3

        stats = bf.backfill(["600519", "000858", "600036"], "2023-01-01",
                            "2023-12-31", workers=1, retries=0)

        self.assertEqual(set(stats), {"ok", "skipped", "failed", "rows"})
        self.assertTrue(all(isinstance(v, int) for v in stats.values()))
        self.assertEqual(stats, {"ok": 1, "skipped": 1, "failed": 1, "rows": 3})

    def test_invalid_codes_are_counted_not_silently_dropped(self):
        # 5 位的 "60051" 不做 zfill（那会补成另一只票 060051），必须计入 failed
        self.fetch.side_effect = lambda *a: _FakeDF()

        stats = bf.backfill("60051, abc, 600519.SH, 600519", "2023-01-01",
                            "2023-12-31", workers=1)

        self.assertEqual(stats["failed"], 2)
        self.assertEqual(stats["ok"], 1)
        self.assertEqual(self.fetch.call_count, 1)
        self.assertEqual(bf._normalize_codes("600519, 600519, 600519.SH"),
                         (["600519"], []))

    def test_bad_range_raises_value_error(self):
        with self.assertRaises(ValueError):
            bf.backfill(["600519"], "2023/01/01", "2023-12-31")
        with self.assertRaises(ValueError):
            bf.backfill(["600519"], "2024-01-01", "2023-12-31")

    # ── 限速与重试 ──────────────────────────────────────────────────────

    def test_retries_with_exponential_backoff_then_succeeds(self):
        self.fetch.side_effect = [RuntimeError("第一次"), RuntimeError("第二次"),
                                  _FakeDF()]
        self.save.return_value = 7

        stats = bf.backfill(["600519"], "2023-01-01", "2023-12-31",
                            workers=1, retries=2)

        self.assertEqual(self.fetch.call_count, 3)
        self.assertEqual(self.clock.sleeps, [1.0, 2.0])   # 1s、2s 指数退避
        self.assertEqual(stats, {"ok": 1, "skipped": 0, "failed": 0, "rows": 7})

    def test_pacer_enforces_one_global_interval(self):
        # 两个 worker 也不能把瞬时 QPS 翻倍：间隔在进程级串行
        self.fetch.side_effect = lambda *a: _FakeDF()

        bf.backfill(["600519", "000858"], "2023-01-01", "2023-12-31",
                    workers=2, batch_sleep=0.2)

        self.assertEqual(self.clock.sleeps, [0.2])   # 首个请求不等待，第二个等 0.2s
        for gap in self.clock.sleeps:
            self.assertGreaterEqual(gap, 0.2)

    # ── 「取数函数什么都没拉到」不能记成功 ───────────────────────────────

    def test_none_result_without_data_is_a_failure(self):
        # 现有取数函数异常内部吞掉后返回 None；库存没长、段内也没数据 → 失败
        stats = bf.backfill(["600519"], "2023-01-01", "2023-12-31",
                            workers=1, retries=1)

        self.assertEqual(self.fetch.call_count, 2)       # 1 次 + 重试 1 次
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["rows"], 0)

    def test_none_result_with_existing_rows_is_not_a_failure(self):
        # 重叠段 / end 落在周末：段内本来就有数据，看得到就不算失败
        self.coverage.return_value = ("2023-01-01", "2023-12-31", 250)
        self.load.return_value = ["bar"] * 5

        stats = bf.backfill(["600519"], "2023-01-01", "2024-06-30",
                            workers=1, retries=2)

        self.assertEqual(self.fetch.call_count, 1)
        self.assertEqual(stats, {"ok": 1, "skipped": 0, "failed": 0, "rows": 0})

    def test_persist_prefers_the_source_reported_by_the_fetcher(self):
        self.fetch.side_effect = lambda *a: _FakeDF("bs")
        bf.backfill(["600519"], "2023-01-01", "2023-12-31", workers=1)
        self.save.assert_called_once_with("600519", mock.ANY, src="bs")

    # ── CLI ─────────────────────────────────────────────────────────────

    def test_cli_reads_codes_file_and_passes_options(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "codes.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("# 三年回测补数\n600519\n\n000858\n600036\n510300\n")

        stats = {"ok": 1, "skipped": 1, "failed": 1, "rows": 42}
        with mock.patch.object(bf, "backfill", return_value=stats) as fake:
            out = io.StringIO()
            with redirect_stdout(out):
                rc = bf.main(["--from-file", path, "--start", "2023-01-01",
                              "--end", "2025-06-30", "--limit", "2",
                              "--sleep", "0.5", "--workers", "3",
                              "--retries", "1"])

        self.assertEqual(rc, 1)                     # 有失败 → 退出码 1
        fake.assert_called_once_with(["600519", "000858"], "2023-01-01",
                                     "2025-06-30", batch_sleep=0.5, workers=3,
                                     retries=1, force=False)
        self.assertIn("ok=1 skipped=1 failed=1 rows=42", out.getvalue())

    def test_cli_exit_code_is_zero_when_nothing_failed(self):
        stats = {"ok": 2, "skipped": 0, "failed": 0, "rows": 9}
        with mock.patch.object(bf, "backfill", return_value=stats):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = bf.main(["--codes", "600519,000858", "--start",
                              "2023-01-01", "--end", "2023-12-31"])

        self.assertEqual(rc, 0)
        self.assertIn("rows=9", out.getvalue())

    def test_cli_requires_a_code_source(self):
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                bf.main(["--start", "2023-01-01", "--end", "2023-12-31"])
        self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
