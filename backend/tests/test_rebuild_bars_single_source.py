"""`backend/scripts/rebuild_bars_single_source` 的单元测试（全打桩，不连库、不联网）。

打桩范围收在四个边界上，被测的计划 / 校验 / 汇总 / 编排逻辑都用真代码跑：

- `bar_store.coverage` / `stored_src` / `purge` / `save_bars`：库只在这几个函数
  后面，替掉它们，`daily_bars` 的读写就不会碰到 Mongo。
- `_series_sources`：唯一的 distinct 查询（判断序列是不是单源），替掉它就不碰库。
- `_fetch_window`：唯一发网络请求的薄封装，替掉它就切断了 akshare 与 BaoStock。

「没有 `--purge` 绝不 purge / save」这条安全边界用 `mock.assert_not_called()`
直接断言 —— 它是本脚本最贵的错误（删了库又拉不回来），值得单独立测试。
"""
from __future__ import annotations

import io
import json
import logging
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from unittest import mock

import pandas as pd

from backend import db as backend_db
from backend.scripts import rebuild_bars_single_source as rb

START = "2022-03-01"
END = "2026-11-04"


# ── 造数据 ──────────────────────────────────────────────────────────────────

def _days(first: str, last: str) -> list[str]:
    """[first, last] 的逐日日期串（含两端）。"""
    day = datetime.strptime(first, "%Y-%m-%d")
    stop = datetime.strptime(last, "%Y-%m-%d")
    out = []
    while day <= stop:
        out.append(day.strftime("%Y-%m-%d"))
        day += timedelta(days=1)
    return out


def _df(first: str = START, last: str = END, *, source="em", drop=(),
        dates=None) -> pd.DataFrame:
    """造一段日线。`dates` 给了就用它（乱序/重复的用例走这条）。"""
    days = list(dates) if dates is not None else _days(first, last)
    n = len(days)
    df = pd.DataFrame({
        "date": days,
        "open": [1.0] * n,
        "high": [1.1] * n,
        "low": [0.9] * n,
        "close": [1.0] * n,
        "volume": [100.0] * n,
    })
    if drop:
        df = df.drop(columns=list(drop))
    df.attrs["source"] = source
    return df


class _FakeDb:
    """只带 `.name` 的假 Database —— 库名守卫只读这个属性，不连库。"""

    def __init__(self, name):
        self.name = name


class _RebuildBase(unittest.TestCase):
    def setUp(self):
        # 失败路径会 logger.warning，测试输出里不需要这些噪声
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

        self.coverage = self._patch(rb.bar_store, "coverage",
                                    return_value=(None, None, 0))
        self.stored_src = self._patch(rb.bar_store, "stored_src",
                                      return_value="em")
        self.purge = self._patch(rb.bar_store, "purge", return_value=0)
        self.save = self._patch(rb.bar_store, "save_bars", return_value=0)
        self.load = self._patch(rb.bar_store, "load_bars", return_value=None)
        self.fetch = self._patch(rb, "_fetch_window", return_value=None)
        self.sources = self._patch(rb, "_series_sources", return_value=["em"])
        # 库名守卫会惰性 import backend.db.get_db；默认给个临时库，让所有
        # 既有用例都能照常跑 purge。守卫本身的用例在这个桩上改返回值。
        self.get_db = self._patch(backend_db, "get_db",
                                  return_value=_FakeDb("qt_scratch_test"))

    def _patch(self, target, name, **kwargs):
        patcher = mock.patch.object(target, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _cover(self, mapping):
        """按代码返回 coverage；未列出的视为空库。"""
        self.coverage.side_effect = lambda code: mapping.get(code, (None, None, 0))


# ── ① plan_rebuild：什么该重建、什么可以跳过 ────────────────────────────────

class PlanRebuildTestCase(_RebuildBase):
    def test_covered_series_is_skip_covered(self):
        self._cover({"159901": ("2022-02-25", END, 900)})

        plan = rb.plan_rebuild(["159901"], START, END)

        self.assertEqual([p["action"] for p in plan], ["skip_covered"])
        self.assertEqual(plan[0]["code"], "159901")
        self.assertEqual(plan[0]["first"], "2022-02-25")
        self.assertEqual(plan[0]["last"], END)
        self.assertEqual(plan[0]["n"], 900)
        self.assertTrue(plan[0]["single_source"])
        self.assertEqual(plan[0]["reasons"], [])

    def test_history_starting_too_late_is_rebuilt(self):
        # 实测场景：159901 的序列从 2023-11 才开始，要补到 2022
        self._cover({"159901": ("2023-11-06", END, 700)})

        plan = rb.plan_rebuild(["159901"], START, END)

        self.assertEqual(plan[0]["action"], "rebuild")
        self.assertIn("起点 2023-11-06", plan[0]["reasons"][0])

    def test_start_tolerance_is_exactly_seven_days(self):
        # start+7 还能算覆盖（起止日多半落在周末/长假），start+8 就要重建
        self._cover({"600519": ("2022-03-08", END, 900)})
        self.assertEqual(rb.plan_rebuild(["600519"], START, END)[0]["action"],
                         "skip_covered")

        self._cover({"600519": ("2022-03-09", END, 900)})
        self.assertEqual(rb.plan_rebuild(["600519"], START, END)[0]["action"],
                         "rebuild")

    def test_min_bars_boundary(self):
        # 根数不足要进 rebuild（重建后可能更全），正好等于 min_bars 则不算
        self._cover({"510300": ("2022-02-25", END, rb.DEFAULT_MIN_BARS)})
        self.assertEqual(rb.plan_rebuild(["510300"], START, END)[0]["action"],
                         "skip_covered")

        self._cover({"510300": ("2022-02-25", END, rb.DEFAULT_MIN_BARS - 1)})
        entry = rb.plan_rebuild(["510300"], START, END)[0]
        self.assertEqual(entry["action"], "rebuild")
        self.assertIn(f"根数 {rb.DEFAULT_MIN_BARS - 1}", entry["reasons"][0])

    def test_stale_tail_is_rebuilt_too(self):
        # 停在两年前的序列不能因为「起点够早」就被判成健康
        self._cover({"159611": ("2022-02-25", "2024-01-05", 460)})

        plan = rb.plan_rebuild(["159611"], START, END)

        self.assertEqual(plan[0]["action"], "rebuild")
        self.assertIn("末日 2024-01-05", plan[0]["reasons"][0])

    def test_mixed_source_series_is_rebuilt(self):
        # 混源正是本脚本要治的病：覆盖再全也不算「已覆盖」
        self._cover({"159901": ("2022-02-25", END, 900)})
        self.sources.side_effect = None
        self.sources.return_value = ["em", "sina_etf"]

        entry = rb.plan_rebuild(["159901"], START, END)[0]

        self.assertEqual(entry["action"], "rebuild")
        self.assertIn("混源", entry["reasons"][0])
        self.assertIn("sina_etf", entry["reasons"][0])

    def test_unknown_source_is_treated_as_not_provably_single(self):
        self._cover({"159901": ("2022-02-25", END, 900)})
        self.sources.return_value = None

        entry = rb.plan_rebuild(["159901"], START, END)[0]

        self.assertEqual(entry["action"], "rebuild")
        self.assertIn("无法确认", entry["reasons"][0])

    def test_empty_store_is_rebuilt(self):
        plan = rb.plan_rebuild(["159901"], START, END)

        self.assertEqual(plan[0]["action"], "rebuild")
        self.assertEqual(plan[0]["n"], 0)
        self.assertIn("没有该标的", plan[0]["reasons"][0])

    def test_empty_code_list_returns_empty_plan(self):
        self.assertEqual(rb.plan_rebuild([], START, END), [])
        self.assertEqual(rb.plan_rebuild(None, START, END), [])

    def test_plan_keeps_input_order(self):
        self._cover({"159901": ("2022-02-25", END, 900),
                     "510300": ("2023-11-06", END, 700),
                     "159611": (None, None, 0)})

        plan = rb.plan_rebuild(["159611", "159901", "510300"], START, END)

        self.assertEqual([p["code"] for p in plan],
                         ["159611", "159901", "510300"])
        self.assertEqual([p["action"] for p in plan],
                         ["rebuild", "skip_covered", "rebuild"])


# ── ② validate_series：六类不合格 + 全合格 ──────────────────────────────────

class ValidateSeriesTestCase(unittest.TestCase):
    OK_END = "2022-07-19"          # _df(START, OK_END) 共 141 根，超过 min_bars=120

    def test_good_series_passes(self):
        report = rb.validate_series(_df(START, self.OK_END), START, self.OK_END)

        self.assertTrue(report["ok"], report["reasons"])
        self.assertEqual(report["reasons"], [])
        self.assertEqual(report["n"], 141)
        self.assertEqual(report["first"], START)
        self.assertEqual(report["last"], self.OK_END)

    def test_missing_column_fails(self):
        report = rb.validate_series(_df(START, self.OK_END, drop=("volume",)),
                                    START, self.OK_END)

        self.assertFalse(report["ok"])
        self.assertEqual(report["missing_columns"], ["volume"])
        self.assertIn("缺少必需列", report["reasons"][0])
        self.assertIn("volume", report["reasons"][0])

    def test_unsorted_dates_fail(self):
        days = _days(START, self.OK_END)
        dates = days[:5] + [days[7], days[6]] + days[8:]

        report = rb.validate_series(_df(dates=dates), START, self.OK_END)

        self.assertFalse(report["ok"])
        self.assertTrue(any("不是升序" in r for r in report["reasons"]),
                        report["reasons"])
        self.assertFalse(any("日期重复" in r for r in report["reasons"]))

    def test_duplicate_dates_fail(self):
        days = _days(START, self.OK_END)
        dates = days[:5] + [days[4]] + days[5:]      # 顺序不乱，只重复一天

        report = rb.validate_series(_df(dates=dates), START, self.OK_END)

        self.assertFalse(report["ok"])
        self.assertTrue(any("日期重复 1 处" in r for r in report["reasons"]),
                        report["reasons"])
        self.assertFalse(any("不是升序" in r for r in report["reasons"]))

    def test_first_day_too_late_fails(self):
        # start+7 是边界（通过），start+8 不合格
        ok = rb.validate_series(_df("2022-03-08", self.OK_END),
                                START, self.OK_END, min_bars=3)
        self.assertTrue(ok["ok"], ok["reasons"])

        late = rb.validate_series(_df("2022-03-09", self.OK_END),
                                  START, self.OK_END, min_bars=3)
        self.assertFalse(late["ok"])
        self.assertTrue(any("首日 2022-03-09" in r for r in late["reasons"]),
                        late["reasons"])

    def test_last_day_too_early_fails(self):
        # end-10 是边界（2022-07-09，通过），再早一天不合格
        ok = rb.validate_series(_df(START, "2022-07-09"), START, self.OK_END,
                                min_bars=3)
        self.assertTrue(ok["ok"], ok["reasons"])

        early = rb.validate_series(_df(START, "2022-07-08"), START, self.OK_END,
                                   min_bars=3)
        self.assertFalse(early["ok"])
        self.assertTrue(any("末日 2022-07-08" in r for r in early["reasons"]),
                        early["reasons"])

    def test_too_few_bars_fails(self):
        report = rb.validate_series(_df(START, self.OK_END), START, self.OK_END,
                                    min_bars=200)

        self.assertFalse(report["ok"])
        self.assertIn("总根数 141 < 200", report["reasons"][0])

    def test_empty_frame_fails(self):
        empty = pd.DataFrame(columns=list(rb.REQUIRED_COLUMNS))

        report = rb.validate_series(empty, START, self.OK_END)

        self.assertFalse(report["ok"])
        self.assertIn("没有任何 K 线", report["reasons"])

    def test_none_frame_fails_without_raising(self):
        report = rb.validate_series(None, START, self.OK_END)

        self.assertFalse(report["ok"])
        self.assertIn("缺少必需列", report["reasons"][0])


# ── ③ summarize ─────────────────────────────────────────────────────────────

class SummarizeTestCase(unittest.TestCase):
    def test_counts_each_status_and_sums_rows(self):
        results = [
            {"status": "rebuilt", "rows": 10},
            {"status": "rebuilt", "rows": 5},
            {"status": "skipped", "rows": 0},
            {"status": "failed", "rows": 0},
            {"status": "planned", "rows": 0},        # 探测出来的待办，不算任何一类
        ]

        self.assertEqual(rb.summarize(results),
                         {"rebuilt": 2, "skipped": 1, "failed": 1, "rows": 15})

    def test_empty_results_are_all_zero(self):
        self.assertEqual(rb.summarize([]),
                         {"rebuilt": 0, "skipped": 0, "failed": 0, "rows": 0})


# ── ④ 编排：purge 才写、单只失败不拖垮整批、并发 ────────────────────────────

class RunRebuildTestCase(_RebuildBase):
    def _two_phase_coverage(self, before=("2023-11-06", END, 700),
                            after=(START, END, 1345)):
        """plan 读一次、重建后再读一次。"""
        self.coverage.side_effect = [before, after]

    def test_purge_rebuilds_with_the_fetcher_source(self):
        self._two_phase_coverage()
        self.fetch.return_value = _df(START, END, source="em")

        report = rb.run_rebuild(["159901"], START, END, purge=True)

        self.assertEqual(self.purge.call_args_list, [mock.call("159901")])
        self.save.assert_called_once()
        self.assertEqual(self.save.call_args.kwargs["src"], "em")
        item = report["results"][0]
        self.assertEqual(item["status"], "rebuilt")
        self.assertEqual(item["rows"], len(_days(START, END)))
        self.assertEqual(item["before"],
                         {"first": "2023-11-06", "last": END, "n": 700,
                          "src": "em"})
        self.assertEqual(item["after"],
                         {"first": START, "last": END, "n": 1345, "src": "em"})
        self.assertEqual(report["summary"],
                         {"rebuilt": 1, "skipped": 0, "failed": 0,
                          "rows": len(_days(START, END))})

    def test_covered_series_is_not_touched_even_with_purge(self):
        self.coverage.return_value = ("2022-02-25", END, 900)

        report = rb.run_rebuild(["159901"], START, END, purge=True)

        self.purge.assert_not_called()
        self.fetch.assert_not_called()
        self.save.assert_not_called()
        self.assertEqual(report["results"][0]["status"], "skipped")

    def test_none_from_fetcher_validates_what_was_stored(self):
        # 真实实现（_fetch_daily_bars_extended）内部落库并返回 None：
        # 这时不能再 save 一遍，要回读库里那份来校验
        self._two_phase_coverage()
        self.fetch.return_value = None
        self.load.return_value = _df(START, END)

        report = rb.run_rebuild(["159901"], START, END, purge=True)

        self.load.assert_called_once_with("159901", start=START, end=END)
        self.save.assert_not_called()
        item = report["results"][0]
        self.assertEqual(item["status"], "rebuilt")
        self.assertEqual(item["src"], "em")
        self.assertEqual(item["validation"]["ok"], True)

    def test_missing_source_is_refused(self):
        # 拿不到来源 = 不知道复权口径，宁可失败也不能写进去
        self.coverage.return_value = ("2023-11-06", END, 700)
        self.fetch.return_value = _df(START, END, source=None)

        report = rb.run_rebuild(["159901"], START, END, purge=True)

        self.save.assert_not_called()
        item = report["results"][0]
        self.assertEqual(item["status"], "failed")
        self.assertIn("来源标记", item["error"])

    def test_validation_failure_clears_what_the_fetcher_wrote(self):
        # 取数函数内部已落库 → 校验不通过必须再 purge 一次，不留半截序列
        self.coverage.return_value = ("2023-11-06", END, 700)
        self.fetch.return_value = None
        self.load.return_value = _df(START, "2022-03-05")     # 根数/末日都不合格

        report = rb.run_rebuild(["159901"], START, END, purge=True)

        self.assertEqual(self.purge.call_count, 2)            # 重建前 + 清坏序列
        self.save.assert_not_called()
        item = report["results"][0]
        self.assertEqual(item["status"], "failed")
        self.assertIn("校验不通过", item["error"])
        self.assertFalse(item["validation"]["ok"])

    def test_validation_failure_without_internal_write_keeps_it_simple(self):
        # 本脚本自己拿 df 的路径：校验不通过就不写，不需要第二次 purge
        self.coverage.return_value = ("2023-11-06", END, 700)
        self.fetch.return_value = _df(START, "2022-03-05", source="em")

        report = rb.run_rebuild(["159901"], START, END, purge=True)

        self.assertEqual(self.purge.call_count, 1)
        self.save.assert_not_called()
        self.assertIn("未写入", report["results"][0]["error"])

    def test_empty_fetch_is_a_failure(self):
        self.coverage.return_value = ("2023-11-06", END, 700)
        self.fetch.return_value = None
        self.load.return_value = None

        report = rb.run_rebuild(["159901"], START, END, purge=True)

        self.assertEqual(report["results"][0]["status"], "failed")
        self.assertIn("没有任何数据", report["results"][0]["error"])

    def test_one_failure_does_not_stop_the_batch(self):
        def _fetch(code, *args):
            if code == "000858":
                raise RuntimeError("上游 502")
            return _df(START, END)

        self.coverage.return_value = ("2023-11-06", END, 700)
        self.fetch.side_effect = _fetch

        report = rb.run_rebuild(["600519", "000858", "600036"], START, END,
                                purge=True)

        self.assertEqual([i["code"] for i in report["results"]],
                         ["600519", "000858", "600036"])
        self.assertEqual([i["status"] for i in report["results"]],
                         ["rebuilt", "failed", "rebuilt"])
        self.assertEqual(self.fetch.call_count, 3)
        self.assertEqual(report["summary"]["failed"], 1)
        self.assertIn("502", report["results"][1]["error"])

    def test_workers_keep_plan_order(self):
        codes = ["159901", "510300", "159611"]
        self.coverage.return_value = ("2023-11-06", END, 700)
        self.fetch.side_effect = lambda *a: _df(START, END)

        report = rb.run_rebuild(codes, START, END, purge=True, workers=3)

        self.assertEqual([i["code"] for i in report["results"]], codes)
        self.assertEqual(report["summary"]["rebuilt"], 3)
        self.assertEqual(self.purge.call_count, 3)

    def test_invalid_and_duplicate_codes_are_surfaced_not_run(self):
        self.coverage.return_value = ("2023-11-06", END, 700)
        self.fetch.return_value = _df(START, END)

        report = rb.run_rebuild("159901, 60051, 159901.SZ", START, END,
                                purge=True)

        # 159901.SZ 归一成 159901 并去重；60051（5 位）留在报告里，不静默丢弃
        self.assertEqual(report["codes"], ["159901"])
        self.assertEqual(report["invalid_codes"], ["60051"])
        self.assertEqual(report["summary"]["rebuilt"], 1)
        self.assertEqual(report["summary"]["failed"], 0)
        self.assertEqual(self.purge.call_args_list, [mock.call("159901")])

    def test_bad_range_raises_value_error(self):
        with self.assertRaises(ValueError):
            rb.run_rebuild(["159901"], "not-a-date", END)
        with self.assertRaises(ValueError):
            rb.run_rebuild(["159901"], END, START)


# ── ⑤ 只读模式：dry-run / 无 --purge 都不许删、不许写、不联网 ──────────────

class ReadOnlyModeTestCase(_RebuildBase):
    def setUp(self):
        super().setUp()
        self._cover({"159901": ("2023-11-06", END, 700)})

    def test_dry_run_never_purges_writes_or_fetches(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = rb.main(["--codes", "159901", "--start", START, "--end", END,
                          "--dry-run", "--purge"])

        self.assertEqual(rc, 0)
        self.purge.assert_not_called()
        self.save.assert_not_called()
        self.fetch.assert_not_called()          # dry-run 不联网
        self.assertIn("dry-run", out.getvalue())
        self.assertIn("159901", out.getvalue())

    def test_without_purge_it_only_probes(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = rb.main(["--codes", "159901", "--start", START, "--end", END])

        self.assertEqual(rc, 0)
        self.purge.assert_not_called()
        self.save.assert_not_called()
        self.fetch.assert_not_called()
        text = out.getvalue()
        self.assertIn("只读探测", text)
        self.assertIn("--purge", text)
        self.assertIn("planned", text)

    def test_probe_reports_skip_covered_as_skipped(self):
        self._cover({"159901": ("2022-02-25", END, 900)})

        report = rb.run_rebuild(["159901"], START, END)

        self.assertEqual(report["mode"], "probe")
        self.assertEqual(report["results"][0]["status"], "skipped")
        self.assertEqual(report["summary"],
                         {"rebuilt": 0, "skipped": 1, "failed": 0, "rows": 0})


# ── ⑥ CLI：参数、退出码、JSON 报告 ──────────────────────────────────────────

class CliTestCase(_RebuildBase):
    def setUp(self):
        super().setUp()
        self._cover({"159901": ("2023-11-06", END, 700)})

    def test_purge_run_returns_zero_and_writes_nothing_extra(self):
        self.coverage.side_effect = [("2023-11-06", END, 700),
                                     (START, END, 1345)]
        self.fetch.return_value = _df(START, END)

        with redirect_stdout(io.StringIO()):
            rc = rb.main(["--codes", "159901", "--start", START, "--end", END,
                          "--purge"])

        self.assertEqual(rc, 0)
        self.purge.assert_called_once_with("159901")
        self.save.assert_called_once()

    def test_failure_exit_code_is_one(self):
        self.fetch.return_value = _df(START, END, source=None)

        with redirect_stdout(io.StringIO()):
            rc = rb.main(["--codes", "159901", "--start", START, "--end", END,
                          "--purge"])

        self.assertEqual(rc, 1)

    def test_json_report_has_backup_and_summary(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "nested", "report.json")   # 父目录会自动建
        self.coverage.side_effect = [("2023-11-06", END, 700),
                                     (START, END, 1345)]
        self.fetch.return_value = _df(START, END)

        with redirect_stdout(io.StringIO()):
            rc = rb.main(["--codes", "159901", "--start", START, "--end", END,
                          "--purge", "--json", path])

        self.assertEqual(rc, 0)
        with open(path, "rb") as fh:
            raw = fh.read()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))       # UTF-8 无 BOM
        report = json.loads(raw.decode("utf-8"))
        self.assertEqual(report["mode"], "purge")
        self.assertEqual(set(report["summary"]),
                         {"rebuilt", "skipped", "failed", "rows"})
        self.assertEqual(report["summary"]["rebuilt"], 1)
        item = report["results"][0]
        self.assertEqual(set(item["before"]), {"first", "last", "n", "src"})
        self.assertEqual(item["before"],
                         {"first": "2023-11-06", "last": END, "n": 700,
                          "src": "em"})
        self.assertEqual(item["after"]["first"], START)
        self.assertEqual(item["status"], "rebuilt")

    def test_json_report_is_written_in_probe_mode_too(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "probe.json")

        with redirect_stdout(io.StringIO()):
            rc = rb.main(["--codes", "159901", "--start", START, "--end", END,
                          "--json", path])

        self.assertEqual(rc, 0)
        with open(path, encoding="utf-8") as fh:
            report = json.load(fh)
        self.assertEqual(report["mode"], "probe")
        self.assertEqual(report["results"][0]["status"], "planned")
        self.assertEqual(report["results"][0]["before"]["n"], 700)

    def test_from_file_provides_codes(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "codes.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("# 待重建\n159901\n\n510300\n")

        self.coverage.return_value = ("2023-11-06", END, 700)
        out = io.StringIO()
        with redirect_stdout(out):
            rc = rb.main(["--from-file", path, "--start", START, "--end", END,
                          "--dry-run"])

        self.assertEqual(rc, 0)
        self.assertIn("159901", out.getvalue())
        self.assertIn("510300", out.getvalue())

    def test_cli_requires_a_code_source(self):
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                rb.main(["--start", START, "--end", END])
        self.assertEqual(ctx.exception.code, 2)

    def test_cli_rejects_both_code_sources(self):
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                rb.main(["--codes", "159901", "--from-file", "codes.txt",
                         "--start", START, "--end", END])
        self.assertEqual(ctx.exception.code, 2)

    def test_cli_rejects_bad_date(self):
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                rb.main(["--codes", "159901", "--start", "2022/03/01"])
        self.assertEqual(ctx.exception.code, 2)

    def test_cli_rejects_zero_workers(self):
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                rb.main(["--codes", "159901", "--start", START,
                         "--end", END, "--workers", "0"])
        self.assertEqual(ctx.exception.code, 2)

    def test_cli_rejects_empty_codes(self):
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                rb.main(["--codes", " , ", "--start", START, "--end", END])
        self.assertEqual(ctx.exception.code, 2)


# ── ⑦ 上市日证据：首日晚于请求起点不等于取数截断 ────────────────────────────

class InceptionTestCase(_RebuildBase):
    """「ETF 上市晚于请求起点」曾被当成取数截断，117 只反复失败。

    这里的用例锁住判定链：只有**首日**一个毛病、两家源给出同一个更早的
    起点、且与序列首日相差 ≤ `INCEPTION_TOL_DAYS`，才按上市日放行。
    """

    LATE = "2022-11-30"

    def _late_frame(self):
        return _df(self.LATE, END)

    def test_ok_validation_never_probes(self):
        probe = mock.Mock(return_value={"earliest": self.LATE})

        validation, inception = rb.validate_with_inception(
            _df(START, END), START, END, min_bars=120, code="159901",
            instrument_type="etf", probe_fn=probe)

        self.assertTrue(validation["ok"])
        self.assertIsNone(inception)
        probe.assert_not_called()

    def test_other_reasons_block_the_probe(self):
        # 首日晚 + 末日晚：不是「上市晚」，不能放行
        frame = _df(self.LATE, "2026-01-01")
        probe = mock.Mock(return_value={"earliest": self.LATE})

        validation, inception = rb.validate_with_inception(
            frame, START, END, min_bars=120, code="159680",
            instrument_type="etf", probe_fn=probe)

        self.assertFalse(validation["ok"])
        self.assertIsNone(inception)
        probe.assert_not_called()

    def test_agreeing_sources_accept_inception(self):
        probe = mock.Mock(return_value={
            "earliest": self.LATE,
            "sources": {"em": self.LATE, "tx": self.LATE}})

        validation, inception = rb.validate_with_inception(
            self._late_frame(), START, END, min_bars=120, code="159680",
            instrument_type="etf", probe_fn=probe)

        self.assertTrue(validation["ok"])
        self.assertEqual(inception["effective"], self.LATE)
        self.assertEqual(inception["requested"], START)
        self.assertEqual(validation["inception"]["evidence"],
                         {"em": self.LATE, "tx": self.LATE})

    def test_earlier_source_keeps_failure(self):
        # 另一家能给到 2022-03-01，说明不是上市晚，是这次取数截断了
        probe = mock.Mock(return_value={
            "earliest": START, "sources": {"em": START, "tx": self.LATE}})

        validation, inception = rb.validate_with_inception(
            self._late_frame(), START, END, min_bars=120, code="159680",
            instrument_type="etf", probe_fn=probe)

        self.assertFalse(validation["ok"])
        self.assertIsNone(inception)

    def test_probe_within_tolerance_is_accepted(self):
        probe = mock.Mock(return_value={"earliest": "2022-11-26"})

        validation, inception = rb.validate_with_inception(
            self._late_frame(), START, END, min_bars=120, code="159680",
            instrument_type="etf", probe_fn=probe)

        self.assertTrue(validation["ok"])
        self.assertEqual(inception["effective"], "2022-11-26")

    def test_probe_exception_keeps_failure(self):
        probe = mock.Mock(side_effect=RuntimeError("network"))

        validation, inception = rb.validate_with_inception(
            self._late_frame(), START, END, min_bars=120, code="159680",
            instrument_type="etf", probe_fn=probe)

        self.assertFalse(validation["ok"])
        self.assertIsNone(inception)

    def test_without_probe_keeps_failure(self):
        validation, inception = rb.validate_with_inception(
            self._late_frame(), START, END, min_bars=120, code="159680",
            instrument_type="etf", probe_fn=None)

        self.assertFalse(validation["ok"])
        self.assertIsNone(inception)

    def test_run_one_keeps_data_when_inception_accepted(self):
        probe = mock.Mock(return_value={"earliest": self.LATE})
        entry = {"code": "159680", "action": "rebuild", "start": START,
                 "end": END, "first": self.LATE, "last": END, "n": 720,
                 "src": "em"}
        frame = self._late_frame()

        result = rb._run_one(entry, instrument_type="etf", purge=True,
                             min_bars=120, fetch_fn=lambda *a: frame,
                             probe_fn=probe)

        self.assertEqual(result["status"], "rebuilt")
        self.assertEqual(result["inception"]["effective"], self.LATE)
        self.assertEqual(self.purge.call_count, 1)      # 只有开头那次清库
        self.save.assert_called_once()
        self.assertEqual(result["rows"], len(frame))

    def test_run_one_purges_when_probe_disagrees(self):
        probe = mock.Mock(return_value={"earliest": START})
        entry = {"code": "159680", "action": "rebuild", "start": START,
                 "end": END, "first": self.LATE, "last": END, "n": 720,
                 "src": "em"}

        result = rb._run_one(entry, instrument_type="etf", purge=True,
                             min_bars=120, fetch_fn=lambda *a: self._late_frame(),
                             probe_fn=probe)

        self.assertEqual(result["status"], "failed")
        self.assertIn("首日", result["error"])
        # fetch 直接返回帧 = 还没写库，失败只需回滚开头那次清库
        self.assertEqual(self.purge.call_count, 1)
        self.save.assert_not_called()

    def test_run_one_purges_written_rows_when_probe_disagrees(self):
        # 生产路径：取数函数内部已落库并返回 None → 失败必须清掉半截序列
        probe = mock.Mock(return_value={"earliest": START})
        self.load.return_value = self._late_frame()
        entry = {"code": "159680", "action": "rebuild", "start": START,
                 "end": END, "first": self.LATE, "last": END, "n": 720,
                 "src": "em"}

        result = rb._run_one(entry, instrument_type="etf", purge=True,
                             min_bars=120, fetch_fn=lambda *a: None,
                             probe_fn=probe)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.purge.call_count, 2)
        self.assertIn("已清除", result["error"])

    def test_run_rebuild_can_disable_probe(self):
        self._cover({"159680": (self.LATE, END, 720)})
        probe = mock.Mock(return_value={"earliest": self.LATE})

        with mock.patch.object(rb, "probe_inception", probe):
            report = rb.run_rebuild(["159680"], START, END, purge=True,
                                    fetch_fn=lambda *a: self._late_frame(),
                                    inception_probe=False)

        self.assertEqual(report["summary"]["failed"], 1)
        probe.assert_not_called()


# ── ⑧ 生产库守卫：--purge 之前必须确认动的不是生产库 ──────────────────────

class PurgeGuardTestCase(_RebuildBase):
    """2026-11-05 的教训：`--purge` 在生产库上必须先失败，而不是先删。

    守卫的取值链路是 ``_current_db_name()`` → 惰性 import 的
    ``backend.db.get_db`` → 真实库名。这里统一打桩 ``backend.db.get_db``：
    既覆盖到真实的取名/判断逻辑，又不需要本机有 Mongo。
    """

    def setUp(self):
        super().setUp()
        self.coverage.return_value = ("2023-11-06", END, 700)

    def _main(self, *extra):
        """跑 CLI，同时抓 stdout / stderr（拒绝信息走 stderr）。"""
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = rb.main(["--codes", "159901", "--start", START,
                          "--end", END, *extra])
        return rc, out.getvalue(), err.getvalue()

    def _allow_rebuild(self):
        """让 plan 读到旧序列、重建后再读到新覆盖，取数返回一帧可用数据。"""
        self.coverage.side_effect = [("2023-11-06", END, 700),
                                     (START, END, 1345)]
        self.fetch.return_value = _df(START, END)

    def test_production_db_without_allow_prod_is_refused(self):
        self.get_db.return_value = _FakeDb("quant_trader")

        rc, _out, err = self._main("--purge")

        self.assertEqual(rc, 2)                 # CLI 友好退出，不是栈
        self.purge.assert_not_called()          # 守卫在任何删除动作之前
        self.fetch.assert_not_called()
        self.assertIn("错误：", err)
        self.assertIn("quant_trader", err)
        self.assertIn("--allow-prod", err)
        self.assertNotIn("Traceback", err)

    def test_allow_prod_lets_the_purge_run(self):
        self.get_db.return_value = _FakeDb("quant_trader")
        self._allow_rebuild()

        rc, _out, err = self._main("--purge", "--allow-prod")

        self.assertEqual(rc, 0)
        self.assertEqual(self.purge.call_args_list, [mock.call("159901")])
        self.save.assert_called_once()
        self.assertNotIn("错误：", err)

    def test_scratch_db_needs_no_allow_prod(self):
        self.get_db.return_value = _FakeDb("qt_scratch_x")
        self._allow_rebuild()

        rc, _out, err = self._main("--purge")

        self.assertEqual(rc, 0)
        self.assertEqual(self.purge.call_args_list, [mock.call("159901")])
        self.assertNotIn("错误：", err)

    def test_dry_run_on_production_never_touches_the_guard(self):
        self.get_db.return_value = _FakeDb("quant_trader")

        rc, out, _err = self._main("--dry-run", "--purge")

        self.assertEqual(rc, 0)
        self.get_db.assert_not_called()         # 守卫没触发，也就没为它连库
        self.purge.assert_not_called()
        self.fetch.assert_not_called()
        self.assertIn("dry-run", out)

    def test_probe_mode_on_production_never_touches_the_guard(self):
        self.get_db.return_value = _FakeDb("quant_trader")

        rc, _out, _err = self._main()           # 没有 --purge

        self.assertEqual(rc, 0)
        self.get_db.assert_not_called()
        self.purge.assert_not_called()

    def test_unavailable_db_name_refuses_without_crashing(self):
        # 模拟 get_db 抛异常：无法确认目标库 → fail closed，不崩、不删
        self.get_db.side_effect = RuntimeError("no mongo")

        rc, _out, err = self._main("--purge")

        self.assertEqual(rc, 2)
        self.purge.assert_not_called()
        self.fetch.assert_not_called()
        self.assertIn("错误：", err)
        self.assertIn("库名", err)
        self.assertNotIn("Traceback", err)

    def test_missing_connection_is_treated_as_non_production(self):
        # 本机没有 Mongo：get_db() 返回 None，按非生产处理（只记 warning）
        self.get_db.return_value = None
        self._allow_rebuild()

        rc, _out, _err = self._main("--purge")

        self.assertEqual(rc, 0)
        self.assertEqual(self.purge.call_args_list, [mock.call("159901")])


class CurrentDbNameTestCase(unittest.TestCase):
    """取名函数本身：`get_db` 的三种结果都要表达清楚，且不顶层连库。"""

    def test_returns_the_database_name(self):
        with mock.patch.object(backend_db, "get_db",
                               return_value=_FakeDb("qt_scratch_x")):
            self.assertEqual(rb._current_db_name(), "qt_scratch_x")

    def test_no_connection_returns_none(self):
        with mock.patch.object(backend_db, "get_db", return_value=None):
            self.assertIsNone(rb._current_db_name())

    def test_get_db_exception_propagates_for_fail_closed(self):
        with mock.patch.object(backend_db, "get_db",
                               side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                rb._current_db_name()


if __name__ == "__main__":
    unittest.main()
