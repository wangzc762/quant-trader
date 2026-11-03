"""`backend/scripts/universe_coverage` 的单元测试（全打桩，不联网、不连库）。

打桩点只有两个，且都在库/网络边界上：

- `uc._coverage`：唯一的库读取薄封装，替掉它就完全不碰 Mongo；
- `uc._load_codes_from_db`：默认的代码来源，替掉（或让它抛错）就能在没有
  Mongo 的机器上验证「连不上库要退出码 2，而不是静默当空」。

`classify` / `summarize` / `to_csv` / 排序都是纯函数，一律用真代码跑，不打桩。
"""
from __future__ import annotations

import io
import logging
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from unittest import mock

from backend.scripts import universe_coverage as uc


class ClassifyTest(unittest.TestCase):
    def test_exact_boundaries_count_as_covered(self):
        # 首根正好等于窗口起点、根数正好等于阈值 → 都算够（≤ / ≥ 含端点）
        self.assertEqual(uc.classify("2023-11-01", uc.MIN_BARS_3Y), "3y")
        self.assertEqual(uc.classify("2025-11-01", uc.MIN_BARS_1Y), "1y")

    def test_one_day_or_one_bar_short_falls_back(self):
        # 首根晚一天：3 年窗口头部缺一段，只能算 1y
        self.assertEqual(uc.classify("2023-11-02", 900), "1y")
        # 根数差一根：首根够早但中间有空洞，也只能算 1y
        self.assertEqual(uc.classify("2023-01-01", uc.MIN_BARS_3Y - 1), "1y")
        # 1 年档同理
        self.assertEqual(uc.classify("2025-11-02", 900), "none")
        self.assertEqual(uc.classify("2025-01-01", uc.MIN_BARS_1Y - 1), "none")

    def test_missing_first_is_always_none(self):
        self.assertEqual(uc.classify(None, 0), "none")
        self.assertEqual(uc.classify(None, 5000), "none")
        self.assertEqual(uc.classify("", 5000), "none")

    def test_bad_bar_count_is_treated_as_zero(self):
        self.assertEqual(uc.classify("2020-01-01", None), "none")
        self.assertEqual(uc.classify("2020-01-01", "abc"), "none")

    def test_datetime_first_is_normalized(self):
        # 历史文档里出现过 datetime；str() 前 10 位仍是日期
        self.assertEqual(uc.classify(datetime(2023, 1, 3), 700), "3y")

    def test_thresholds_are_injectable(self):
        self.assertEqual(uc.classify("2024-01-01", 300, start_3y="2024-01-01",
                                     min_bars_3y=300), "3y")
        self.assertEqual(uc.classify("2024-06-01", 300, start_3y="2023-01-01",
                                     start_1y="2024-06-01", min_bars_1y=300), "1y")


class UniverseSummarizeTest(unittest.TestCase):
    def test_tiers_are_mutually_exclusive_and_add_up(self):
        rows = [
            {"code": "600519", "first": "2023-01-03", "bars": 700},   # 3y
            {"code": "000858", "first": "2024-06-03", "bars": 300},   # 1y
            {"code": "510300", "first": "2025-11-01", "bars": 200},   # 1y（边界）
            {"code": "600036", "first": "2025-11-03", "bars": 10},    # none（太晚）
            {"code": "000001", "first": None, "bars": 0},             # none + missing
        ]
        s = uc.summarize(rows)

        self.assertEqual(s["total"], 5)
        self.assertEqual(s["3y"], 1)
        self.assertEqual(s["1y"], 2)
        self.assertEqual(s["none"], 2)
        self.assertEqual(s["3y"] + s["1y"] + s["none"], s["total"])
        self.assertEqual(set(s), {"total", "3y", "1y", "none", "missing"})

    def test_missing_is_a_subset_of_none(self):
        s = uc.summarize([{"code": "000001", "first": None, "last": None, "bars": 0}])
        self.assertEqual((s["none"], s["missing"]), (1, 1))

    def test_stale_tier_does_not_override_missing_data(self):
        # 一行同时带 first=None 与 tier="3y"：不能被算进 3y，否则三档不再互斥
        s = uc.summarize([{"code": "600519", "first": None, "bars": 900,
                           "tier": "3y"}])
        self.assertEqual((s["3y"], s["none"], s["missing"]), (0, 1, 1))

    def test_empty_rows(self):
        self.assertEqual(uc.summarize([]),
                         {"total": 0, "3y": 0, "1y": 0, "none": 0, "missing": 0})


class CsvTest(unittest.TestCase):
    def _rows(self):
        # 故意乱序传入：输出顺序必须由 to_csv 决定，而不是调用方的顺序
        return [
            {"code": "600036", "first": "2025-11-03", "last": "2026-10-30",
             "bars": 240, "tier": "1y"},
            {"code": "000001", "first": None, "last": None, "bars": 0,
             "tier": "none"},
            {"code": "600519", "first": "2023-01-03", "last": "2026-10-30",
             "bars": 900, "tier": "3y"},
            {"code": "000858", "first": "2023-06-03", "last": "2026-10-30",
             "bars": 700, "tier": "3y"},
            {"code": "510300", "first": "2024-01-02", "last": "2026-10-30",
             "bars": 400, "tier": "1y"},
        ]

    def test_header_is_exact_and_content_has_no_bom(self):
        text = uc.to_csv(self._rows())

        self.assertEqual(text.splitlines()[0], "code,first,last,bars,tier")
        self.assertFalse(text.startswith("\ufeff"))
        self.assertNotIn("\ufeff", text)
        self.assertNotIn("\r", text)          # 行尾统一 \n，跨平台可 diff
        self.assertTrue(text.endswith("\n"))

    def test_sort_is_tier_first_then_bars_desc(self):
        lines = uc.to_csv(self._rows()).splitlines()[1:]
        self.assertEqual([ln.split(",")[0] for ln in lines],
                         ["600519", "000858", "510300", "600036", "000001"])

    def test_missing_dates_are_empty_cells(self):
        lines = uc.to_csv([{"code": "000001", "first": None, "last": None,
                            "bars": 0}]).splitlines()
        self.assertEqual(lines[1], "000001,,,0,none")

    def test_tier_is_filled_when_row_has_none(self):
        # 行里没带 tier 时现算，保证 CSV 的 tier 列与 first/bars 自洽
        text = uc.to_csv([{"code": "600519", "first": "2023-01-03",
                           "last": "2026-10-30", "bars": 900}])
        self.assertEqual(text.splitlines()[1], "600519,2023-01-03,2026-10-30,900,3y")


class CodesSourceTest(unittest.TestCase):
    def test_read_codes_file_skips_comments_and_blank_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "codes.txt")
            # utf-8-sig：Excel 导出的文件开头带 BOM，第一行不能被读成 "\ufeff600519"
            with open(path, "w", encoding="utf-8-sig") as fh:
                fh.write("# 三年回测候选\n600519\n\n  \n000858.SZ\n")
            self.assertEqual(uc._read_codes_file(path), ["600519", "000858.SZ"])

    def test_normalize_rejects_short_codes_and_dedupes(self):
        # 5 位的 "60051" 不做 zfill（那会补成另一只票 060051）
        self.assertEqual(uc._normalize_codes("600519, 600519.SH, 60051, abc"),
                         (["600519"], ["60051", "abc"]))

    def test_normalize_skips_comment_lines(self):
        self.assertEqual(uc._normalize_codes(["# 说明", "600519"]), (["600519"], []))


class CollectRowsTest(unittest.TestCase):
    def setUp(self):
        # 「单只失败只记日志」的用例会真的 logger.warning，掐掉这条噪声
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

    def test_maps_the_coverage_triple(self):
        # 钉住 bar_store.coverage 的真实返回结构：(最早日期, 最晚日期, 条数)
        with mock.patch.object(uc, "_coverage",
                               return_value=("2023-01-03", "2026-10-30", 700)):
            rows = uc._collect_rows(["600519"])

        self.assertEqual(rows, [{"code": "600519", "first": "2023-01-03",
                                 "last": "2026-10-30", "bars": 700, "tier": "3y"}])

    def test_one_failure_degrades_to_missing_row(self):
        # coverage 自己吞异常返回 (None, None, 0)；万一它往外抛，也不能中断整批
        def _boom(code):
            if code == "000858":
                raise RuntimeError("Mongo 断了")
            return ("2023-01-03", "2026-10-30", 900)

        with mock.patch.object(uc, "_coverage", side_effect=_boom):
            rows = uc._collect_rows(["600519", "000858"])

        self.assertEqual([r["code"] for r in rows], ["600519", "000858"])
        self.assertIsNone(rows[1]["first"])
        self.assertEqual(rows[1]["tier"], "none")
        self.assertEqual(uc.summarize(rows)["missing"], 1)


class MainTest(unittest.TestCase):
    def setUp(self):
        # 失败路径会 logger.warning，测试输出里不需要这些噪声
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.out = os.path.join(self.dir, "coverage.csv")

    def _cover(self, mapping):
        """按代码返回 coverage 三元组；未列出的视为空库。"""
        def _fake(code):
            return mapping.get(code, (None, None, 0))
        return mock.patch.object(uc, "_coverage", side_effect=_fake)

    def _run(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = uc.main(argv)
        return rc, out.getvalue(), err.getvalue()

    # ── 取代码来源失败 → 退出码 2（不能静默当空库）───────────────────────

    def test_missing_codes_file_returns_2_without_touching_db(self):
        missing = os.path.join(self.dir, "nope.txt")
        with mock.patch.object(uc, "_load_codes_from_db") as db:
            rc, _out, err = self._run(["--codes-file", missing, "--out", self.out])

        self.assertEqual(rc, 2)
        db.assert_not_called()                 # 有 --codes-file 就不该回落到库里
        self.assertIn("codes-file", err)
        self.assertFalse(os.path.exists(self.out))

    def test_sys_argv_path_also_returns_2(self):
        # main(argv=None) 走 sys.argv 的同一条路径
        missing = os.path.join(self.dir, "nope.txt")
        with mock.patch.object(sys, "argv",
                               ["universe_coverage.py", "--codes-file", missing]), \
                mock.patch.object(uc, "_load_codes_from_db") as db:
            rc, _out, _err = self._run(None)

        self.assertEqual(rc, 2)
        db.assert_not_called()

    def test_db_failure_is_not_silently_empty(self):
        # 连不上库：必须退出 2，且不能写出「0 只标的」的空报告
        with mock.patch.object(uc, "_load_codes_from_db",
                               side_effect=RuntimeError("Mongo 不可用")):
            rc, _out, err = self._run(["--out", self.out])

        self.assertEqual(rc, 2)
        self.assertIn("Mongo 不可用", err)
        self.assertFalse(os.path.exists(self.out))

    def test_negative_limit_is_rejected(self):
        rc, _out, err = self._run(["--codes", "600519", "--limit", "-1",
                                   "--out", self.out])
        self.assertEqual(rc, 2)
        self.assertIn("--limit", err)

    # ── 正常路径 ────────────────────────────────────────────────────────

    def test_codes_source_writes_csv_and_summary(self):
        mapping = {"600519": ("2023-01-03", "2026-10-30", 900),
                   "000001": (None, None, 0)}
        with mock.patch.object(uc, "_load_codes_from_db") as db, self._cover(mapping):
            rc, out, _err = self._run(["--codes", "600519,000001", "--out", self.out])

        self.assertEqual(rc, 0)
        db.assert_not_called()                 # 给了 --codes 就不该连库
        self.assertIn("2 只标的", out)
        self.assertIn("3y 1", out)
        self.assertIn("none 1", out)
        self.assertIn(self.out, out)

        with open(self.out, "rb") as fh:
            raw = fh.read()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))   # 无 BOM
        text = raw.decode("utf-8")
        self.assertEqual(text.splitlines()[0], "code,first,last,bars,tier")
        self.assertIn("600519,2023-01-03,2026-10-30,900,3y", text)
        self.assertIn("000001,,,0,none", text)

    def test_codes_file_wins_over_codes_and_limit_applies(self):
        path = os.path.join(self.dir, "codes.txt")
        with open(path, "w", encoding="utf-8-sig") as fh:
            fh.write("# 候选\n600519\n\n000858\n600036\n")

        with mock.patch.object(uc, "_load_codes_from_db") as db, \
                mock.patch.object(uc, "_coverage",
                                  return_value=("2023-01-03", "2026-10-30", 900)) as cov:
            rc, _out, _err = self._run(["--codes", "999999", "--codes-file", path,
                                        "--limit", "2", "--out", self.out])

        self.assertEqual(rc, 0)
        db.assert_not_called()
        # --codes-file 优先于 --codes；--limit 只取前 2 只
        self.assertEqual([c.args[0] for c in cov.call_args_list],
                         ["600519", "000858"])

    def test_quiet_prints_only_the_summary(self):
        with mock.patch.object(uc, "_coverage",
                               return_value=("2023-01-03", "2026-10-30", 900)):
            rc, out, _err = self._run(["--codes", "600519", "--out", self.out,
                                       "--quiet"])

        self.assertEqual(rc, 0)
        lines = [ln for ln in out.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)         # 汇总 + 写入路径，没有每档示例
        self.assertNotIn("[3y]", out)

    def test_out_write_failure_returns_1(self):
        bad = os.path.join(self.dir, "no_such_dir", "coverage.csv")
        with mock.patch.object(uc, "_coverage", return_value=(None, None, 0)):
            rc, _out, err = self._run(["--codes", "600519", "--out", bad])

        self.assertEqual(rc, 1)
        self.assertIn("--out", err)


if __name__ == "__main__":
    unittest.main()
