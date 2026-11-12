"""`backend.scripts.backtest_verify` 的单元测试：只测契约，不碰 Mongo/网络/引擎。

体检器的全部价值在「判得对、不误判、坏数据不炸」三件事上，所以这里测：
  - `load_rows` 跳过空行 / 坏 JSON / 非对象且保留顺序（一行坏不该让整批读数消失）；
  - `pick_baseline` 的中位数口径与空输入（空 → None，不是 0）；
  - `find_suspects` 三条判据各自单独命中、都不命中、同时命中时的理由顺序；
  - `format_suspects` 的有/无嫌疑两种输出，字段缺失写 `-` 不抛异常；
  - `compare_with_rerun` 的配对、单边 label 剔除、`moved` 的严格大于阈值；
  - CLI 的 rc 0 / rc 2 与 `--json` 落盘内容（直接调 `main(argv)`，不启子进程）。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from backend.scripts import backtest_verify as bv


def _write(path: str, text: str) -> str:
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    return path


def _jsonl(path: str, rows) -> str:
    return _write(path, "".join(
        json.dumps(row, ensure_ascii=False) + "\n" for row in rows))


def _row(label: str, **fields) -> dict:
    row = {"label": label}
    row.update(fields)
    return row


class _VerifyTempDirCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="backtest_verify_test_")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _path(self, name: str) -> str:
        return os.path.join(self.tmp, name)


class LoadRowsTest(_VerifyTempDirCase):
    def test_skips_blank_bad_json_and_non_objects(self) -> None:
        """空行、非 `{` 开头、坏 JSON、带尾巴的行都跳过，对象按原顺序留下。"""
        path = _write(self._path("band.jsonl"), "\n".join([
            "",
            "   ",
            "not json",
            "[1, 2]",
            "5",
            '{"label": "a", "ret": 1.0}',
            "{oops",
            "null",
            '{"label": "b", "ret": 2.0}',
            '  {"label": "c", "ret": 3.0}',
            '{"label": "d", "ret": 4.0} trailing',
        ]) + "\n")
        self.assertEqual([row["label"] for row in bv.load_rows(path)],
                         ["a", "b", "c"])

    def test_accepts_bom_and_path_object(self) -> None:
        path = self._path("bom.jsonl")
        with open(path, "w", encoding="utf-8-sig", newline="\n") as handle:
            handle.write('{"label": "a", "ret": 1.0}\n')
            handle.write('["not", "a", "dict"]\n')
        rows = bv.load_rows(Path(path))
        self.assertEqual(rows, [{"label": "a", "ret": 1.0}])

    def test_empty_file_is_empty_list(self) -> None:
        self.assertEqual(bv.load_rows(_write(self._path("e.jsonl"), "\n\n")), [])

    def test_missing_file_raises_oserror(self) -> None:
        with self.assertRaises(OSError):
            bv.load_rows(self._path("nope.jsonl"))


class PickBaselineTest(unittest.TestCase):
    def test_median_of_odd_sample(self) -> None:
        rows = [{"ret": 5.33}, {"ret": -54.56}, {"ret": 6.0},
                {"ret": 4.0}, {"ret": 100.0}]
        self.assertEqual(bv.pick_baseline(rows), 5.33)

    def test_median_of_even_sample(self) -> None:
        rows = [{"ret": 1.0}, {"ret": 2.0}, {"ret": 3.0}, {"ret": 4.0}]
        self.assertEqual(bv.pick_baseline(rows), 2.5)

    def test_dirty_values_do_not_enter_sample(self) -> None:
        rows = [{"ret": 2.0}, {"dd": 5.0}, {"ret": None}, {"ret": "6"},
                {"ret": True}, {"ret": float("nan")},
                {"ret": float("inf")}, "junk"]
        # 有效值只有 2.0 与 "6" → 6.0，中位数 = 4.0。
        self.assertEqual(bv.pick_baseline(rows), 4.0)

    def test_empty_or_fieldless_returns_none(self) -> None:
        self.assertIsNone(bv.pick_baseline([]))
        self.assertIsNone(bv.pick_baseline(None))
        self.assertIsNone(bv.pick_baseline([{"ret": None}, {"label": "x"}]))

    def test_field_switch(self) -> None:
        rows = [{"dd": 10.0}, {"dd": 20.0}, {"dd": 30.0}]
        self.assertEqual(bv.pick_baseline(rows, "dd"), 20.0)


class FindSuspectsTest(unittest.TestCase):
    def test_below_floor_only(self) -> None:
        """中位数附近的一撮低读数：只命中 below_floor，不该被算成"离群"。"""
        rows = [_row("a", ret=-36.0), _row("b", ret=-36.2), _row("c", ret=-36.4)]
        suspects = bv.find_suspects(rows)
        self.assertEqual([item["label"] for item in suspects], ["a", "b", "c"])
        for item in suspects:
            self.assertEqual(item["reason"], [bv.REASON_FLOOR])

    def test_far_from_median_only_on_both_sides(self) -> None:
        rows = [_row("low", ret=-20.0), _row("a", ret=5.0),
                _row("b", ret=5.5), _row("c", ret=6.0)]
        suspects = bv.find_suspects(rows, median_gap=15, mad_z=None)
        # -20 高于 floor（-35）但离中位数 5.25 有 25.25pp。
        self.assertEqual([item["label"] for item in suspects], ["low"])
        self.assertEqual(suspects[0]["reason"], [bv.REASON_MEDIAN])

        rows = [_row("high", ret=40.0), _row("a", ret=5.0),
                _row("b", ret=5.5), _row("c", ret=6.0)]
        suspects = bv.find_suspects(rows, median_gap=15, mad_z=None)
        self.assertEqual([item["label"] for item in suspects], ["high"])
        self.assertEqual(suspects[0]["reason"], [bv.REASON_MEDIAN])

    def test_too_few_trades_only(self) -> None:
        rows = [_row("a", ret=5.0, trades=1), _row("b", ret=5.5, trades=12),
                _row("c", ret=6.0)]
        suspects = bv.find_suspects(rows, min_trades=3)
        self.assertEqual([item["label"] for item in suspects], ["a"])
        self.assertEqual(suspects[0]["reason"], [bv.REASON_TRADES])
        self.assertEqual(suspects[0]["trades"], 1)

    def test_trades_check_is_off_without_min_trades(self) -> None:
        rows = [_row("a", ret=5.0, trades=0), _row("b", ret=5.5, trades=1)]
        self.assertEqual(bv.find_suspects(rows), [])

    def test_no_hits_returns_empty_list(self) -> None:
        rows = [_row("a", ret=5.0, dd=8.0, trades=12),
                _row("b", ret=6.0, dd=7.0, trades=15)]
        self.assertEqual(bv.find_suspects(rows, min_trades=3), [])

    def test_multiple_reasons_are_in_fixed_order(self) -> None:
        rows = [_row("bad", ret=-60.0, dd=20.0, trades=2),
                _row("a", ret=5.0, trades=12), _row("b", ret=5.5, trades=13),
                _row("c", ret=6.0, trades=14)]
        suspects = bv.find_suspects(rows, median_gap=15, min_trades=3)
        self.assertEqual(len(suspects), 1)
        self.assertEqual(suspects[0]["reason"],
                         [bv.REASON_FLOOR, bv.REASON_MEDIAN, bv.REASON_MAD,
                          bv.REASON_TRADES])
        self.assertEqual(set(suspects[0]), {"label", "reason", "ret", "dd", "trades"})
        self.assertEqual(suspects[0]["ret"], -60.0)
        self.assertEqual(suspects[0]["dd"], 20.0)

    def test_rows_without_reading_are_not_suspects(self) -> None:
        rows = [_row("a"), _row("b")]
        self.assertEqual(bv.find_suspects(rows), [])
        # 没有读数但笔数低：trades 那条仍然独立成立。
        self.assertEqual([item["label"] for item in
                          bv.find_suspects([_row("a", trades=1)], min_trades=3)],
                         ["a"])

    def test_suspects_keep_input_order(self) -> None:
        rows = [_row("z", ret=-40.0), _row("a", ret=5.0), _row("m", ret=40.0)]
        self.assertEqual([item["label"] for item in
                          bv.find_suspects(rows, median_gap=15)],
                         ["z", "m"])

    def test_none_thresholds_disable_conditions(self) -> None:
        rows = [_row("a", ret=-99.0, trades=0), _row("b", ret=99.0)]
        self.assertEqual(bv.find_suspects(rows, median_gap=None, floor=None), [])

    def test_non_dict_rows_are_ignored(self) -> None:
        rows = [_row("a", ret=5.0), "junk", None, 3]
        self.assertEqual(bv.find_suspects(rows), [])


class FormatSuspectsTest(unittest.TestCase):
    def test_no_suspects_is_one_line(self) -> None:
        text = bv.format_suspects([], baseline=5.33, n=15)
        self.assertEqual(text, "未发现可疑格子（中位数 5.33，n=15）")

    def test_no_suspects_without_n_and_baseline(self) -> None:
        text = bv.format_suspects([], baseline=None)
        self.assertNotIn("\n", text)
        self.assertIn("未发现可疑格子", text)
        self.assertIn("中位数 -", text)
        self.assertIn("n=-", text)

    def test_suspect_lines_and_missing_fields(self) -> None:
        suspects = [
            {"label": "2024-10-01_2025-04-01",
             "reason": ["below_floor", "far_from_median"],
             "ret": -54.56, "dd": 31.2, "trades": 8},
            {"label": "2025-04-01_2025-10-01", "reason": ["too_few_trades"],
             "ret": 2.0, "dd": None, "trades": None},
        ]
        lines = bv.format_suspects(suspects, baseline=5.33).splitlines()
        self.assertEqual(lines[0],
                         "2024-10-01_2025-04-01  ret=-54.56  dd=31.20  "
                         "trades=8  原因: below_floor,far_from_median")
        self.assertEqual(lines[1],
                         "2025-04-01_2025-10-01  ret=2.00  dd=-  "
                         "trades=-  原因: too_few_trades")

    def test_empty_dict_does_not_crash(self) -> None:
        text = bv.format_suspects([{}], baseline=None)
        self.assertIn("ret=-", text)
        self.assertIn("原因: ", text)


class CompareWithRerunTest(unittest.TestCase):
    def test_pairs_and_sorts_by_label(self) -> None:
        rows = [_row("b", ret=5.0), _row("a", ret=-54.56),
                _row("only_old", ret=1.0)]
        rerun = [_row("a", ret=5.33), _row("b", ret=5.0),
                 _row("only_new", ret=9.0)]
        result = bv.compare_with_rerun(rows, rerun)
        self.assertEqual([item["label"] for item in result], ["a", "b"])
        self.assertEqual(result[0]["original"], -54.56)
        self.assertEqual(result[0]["rerun"], 5.33)
        self.assertAlmostEqual(result[0]["delta"], 59.89, places=4)
        self.assertTrue(result[0]["moved"])
        self.assertEqual(result[1]["delta"], 0.0)
        self.assertFalse(result[1]["moved"])

    def test_moved_is_strictly_greater_than_tolerance(self) -> None:
        rows = [_row("same", ret=5.0), _row("edge", ret=5.0),
                _row("over", ret=5.0)]
        rerun = [_row("same", ret=5.0), _row("edge", ret=5.5),
                 _row("over", ret=5.51)]
        result = {item["label"]: item for item in
                  bv.compare_with_rerun(rows, rerun, tolerance=0.5)}
        self.assertFalse(result["same"]["moved"])
        self.assertFalse(result["edge"]["moved"])     # 差值正好等于阈值不算变
        self.assertTrue(result["over"]["moved"])

    def test_missing_label_or_field_is_not_paired(self) -> None:
        rows = [{"ret": 1.0}, {"label": "a"}, _row("b", ret=2.0)]
        rerun = [{"ret": 9.0}, _row("b", ret=2.5), _row("a", dd=3.0)]
        result = bv.compare_with_rerun(rows, rerun)
        self.assertEqual([item["label"] for item in result], ["b"])
        self.assertEqual(result[0]["delta"], 0.5)

    def test_field_dd_and_duplicate_label_last_wins(self) -> None:
        rows = [_row("a", dd=10.0), _row("a", dd=12.0)]
        rerun = [_row("a", dd=9.0)]
        result = bv.compare_with_rerun(rows, rerun, field="dd")
        self.assertEqual(result[0]["original"], 12.0)
        self.assertEqual(result[0]["delta"], -3.0)

    def test_empty_rerun_returns_empty(self) -> None:
        self.assertEqual(
            bv.compare_with_rerun([_row("a", ret=1.0)], []), [])

    def test_format_comparison_marks_moved_and_empty(self) -> None:
        items = bv.compare_with_rerun([_row("a", ret=-54.56)],
                                      [_row("a", ret=5.33)])
        text = bv.format_rerun_comparison(items, rerun="rerun.jsonl")
        self.assertIn("配对 1 段，变动 1 段", text)
        self.assertIn("delta=+59.89", text)
        self.assertIn("moved=是", text)
        empty = bv.format_rerun_comparison([], rerun="rerun.jsonl")
        self.assertIn("没有可配对的 label", empty)


class BuildReportTest(unittest.TestCase):
    def test_shape_without_rerun(self) -> None:
        # 五格：中位数 5.3 不被唯一坏格（-60）拽动，其余四格都落在阈值内。
        rows = [_row("a", ret=5.0), _row("b", ret=5.3), _row("c", ret=5.5),
                _row("d", ret=5.7), _row("bad", ret=-60.0, trades=1)]
        report = bv.build_report("band.jsonl", rows, median_gap=15,
                                 min_trades=3)
        self.assertEqual(report["band"], "band.jsonl")
        self.assertEqual(report["field"], "ret")
        self.assertEqual(report["n"], 5)
        self.assertEqual(report["baseline"], 5.3)
        self.assertEqual(report["rerun"], None)
        self.assertEqual(report["rerun_comparison"], [])
        self.assertEqual(report["thresholds"],
                         {"median_gap": 15.0, "floor": -35.0, "min_trades": 3,
                          "mad_z": 4.0})
        self.assertIsNotNone(report["mad"])
        self.assertEqual(len(report["suspects"]), 1)
        self.assertEqual(report["suspects"][0]["label"], "bad")
        self.assertEqual(report["suspects"][0]["reason"],
                         [bv.REASON_FLOOR, bv.REASON_MEDIAN, bv.REASON_MAD,
                          bv.REASON_TRADES])

    def test_shape_with_rerun(self) -> None:
        rows = [_row("a", ret=-54.56)]
        rerun = [_row("a", ret=5.33)]
        report = bv.build_report("band.jsonl", rows, rerun="rerun.jsonl",
                                 rerun_rows=rerun)
        self.assertEqual(report["rerun"], "rerun.jsonl")
        self.assertEqual(len(report["rerun_comparison"]), 1)
        self.assertTrue(report["rerun_comparison"][0]["moved"])

    def test_empty_rows_do_not_crash(self) -> None:
        report = bv.build_report("band.jsonl", [])
        self.assertEqual(report["n"], 0)
        self.assertIsNone(report["baseline"])
        self.assertEqual(report["suspects"], [])


class CliTest(_VerifyTempDirCase):
    def _run(self, argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = bv.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def _band(self, rows, name: str = "band.jsonl") -> str:
        return _jsonl(self._path(name), rows)

    def test_clean_band_returns_rc0(self) -> None:
        band = self._band([_row("a", ret=5.0, dd=8.0, trades=12),
                           _row("b", ret=6.0, dd=7.0, trades=15)])
        code, stdout, stderr = self._run(["--band", band])
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertIn("未发现可疑格子", stdout)
        self.assertIn("5.50", stdout)
        self.assertIn("格子数=2", stdout)

    def test_missing_band_file_is_rc2(self) -> None:
        code, stdout, stderr = self._run(["--band", self._path("nope.jsonl")])
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("错误：", stderr)
        self.assertIn("nope.jsonl", stderr)

    def test_band_without_usable_rows_is_rc2(self) -> None:
        band = _write(self._path("empty.jsonl"), "\n[1, 2]\nnot json\n")
        code, _, stderr = self._run(["--band", band])
        self.assertEqual(code, 2)
        self.assertIn("没有一行可用", stderr)

    def test_blank_field_is_rc2(self) -> None:
        band = self._band([_row("a", ret=1.0)])
        for argv in (["--band", band, "--field", ""],
                     ["--band", band, "--field", "   "]):
            code, _, stderr = self._run(argv)
            self.assertEqual(code, 2, argv)
            self.assertIn("--field", stderr)

    def test_negative_median_gap_is_rc2(self) -> None:
        band = self._band([_row("a", ret=1.0)])
        code, _, stderr = self._run(["--band", band, "--median-gap", "-1"])
        self.assertEqual(code, 2)
        self.assertIn("--median-gap", stderr)

    def test_missing_band_argument_is_rc2(self) -> None:
        code, _, stderr = self._run([])
        self.assertEqual(code, 2)
        self.assertIn("--band", stderr)

    def test_help_returns_rc0(self) -> None:
        code, stdout, _ = self._run(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("--min-trades", stdout)

    def test_suspects_printed_and_json_written(self) -> None:
        band = self._band([
            _row("2024-10-01_2025-04-01", ret=-54.56, dd=31.2, trades=8),
            _row("2025-04-01_2025-10-01", ret=5.33, dd=6.1, trades=14),
            _row("2025-10-01_2026-04-01", ret=5.9, dd=5.7, trades=16),
        ])
        out = self._path("report.json")
        code, stdout, stderr = self._run(["--band", band, "--json", out])
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertIn("可疑格子 1 个", stdout)
        self.assertIn("ret=-54.56", stdout)
        self.assertIn("原因: below_floor,far_from_mad", stdout)

        with open(out, encoding="utf-8") as handle:
            report = json.load(handle)
        self.assertEqual(report["band"], band)
        self.assertEqual(report["n"], 3)
        self.assertAlmostEqual(report["baseline"], 5.33)
        self.assertEqual(len(report["suspects"]), 1)
        self.assertEqual(report["suspects"][0]["label"],
                         "2024-10-01_2025-04-01")
        self.assertEqual(report["rerun_comparison"], [])

    def test_json_is_utf8_without_escapes(self) -> None:
        # 让中文 label 出现在报告里（命中嫌疑才会被写进 suspects），否则测不到转义。
        band = self._band([_row("第一段", ret=-60.0),
                           _row("第二段", ret=5.0),
                           _row("第三段", ret=6.0)])
        out = self._path("zh.json")
        code, _, _ = self._run(["--band", band, "--json", out])
        self.assertEqual(code, 0)
        with open(out, encoding="utf-8") as handle:
            raw = handle.read()
        self.assertIn("第一段", raw)
        self.assertNotIn("\\u7b2c", raw)
        self.assertEqual(json.loads(raw)["suspects"][0]["label"], "第一段")

    def test_json_parent_directory_is_created(self) -> None:
        band = self._band([_row("a", ret=1.0)])
        out = os.path.join(self.tmp, "sub", "dir", "report.json")
        code, _, _ = self._run(["--band", band, "--json", out])
        self.assertEqual(code, 0)
        self.assertTrue(os.path.exists(out))

    def test_rerun_marks_moved_segments(self) -> None:
        band = self._band([
            _row("2024-10-01_2025-04-01", ret=-54.56, trades=8),
            _row("2025-04-01_2025-10-01", ret=5.33, trades=14),
        ])
        rerun = self._band([
            _row("2024-10-01_2025-04-01", ret=5.33),
            _row("2025-04-01_2025-10-01", ret=5.33),
        ], "rerun.jsonl")
        out = self._path("cmp.json")
        code, stdout, _ = self._run(
            ["--band", band, "--rerun", rerun, "--json", out])
        self.assertEqual(code, 0)
        self.assertIn("配对复跑", stdout)
        self.assertIn("delta=+59.89", stdout)
        self.assertIn("moved=是", stdout)
        with open(out, encoding="utf-8") as handle:
            comparison = json.load(handle)["rerun_comparison"]
        self.assertEqual(len(comparison), 2)
        self.assertEqual(comparison[0]["label"], "2024-10-01_2025-04-01")
        self.assertTrue(comparison[0]["moved"])
        self.assertAlmostEqual(comparison[0]["delta"], 59.89, places=2)
        self.assertFalse(comparison[1]["moved"])

    def test_rerun_missing_file_is_rc2(self) -> None:
        band = self._band([_row("a", ret=1.0)])
        code, _, stderr = self._run(
            ["--band", band, "--rerun", self._path("nope.jsonl")])
        self.assertEqual(code, 2)
        self.assertIn("--rerun", stderr)

    def test_rerun_same_as_band_is_rc2(self) -> None:
        band = self._band([_row("a", ret=1.0)])
        code, _, stderr = self._run(["--band", band, "--rerun", band])
        self.assertEqual(code, 2)
        self.assertIn("同一个文件", stderr)

    def test_json_cannot_overwrite_inputs(self) -> None:
        band = self._band([_row("a", ret=1.0)])
        code, _, stderr = self._run(["--band", band, "--json", band])
        self.assertEqual(code, 2)
        self.assertIn("--json", stderr)
        with open(band, encoding="utf-8") as handle:
            self.assertIn('"ret": 1.0', handle.read())

    def test_rerun_without_common_label_warns_but_rc0(self) -> None:
        band = self._band([_row("a", ret=1.0)])
        rerun = self._band([_row("z", ret=9.0)], "rerun.jsonl")
        code, stdout, stderr = self._run(["--band", band, "--rerun", rerun])
        self.assertEqual(code, 0)
        self.assertIn("warning", stderr)
        self.assertIn("没有可配对的 label", stdout)

    def test_field_switch_changes_verdict(self) -> None:
        band = self._band([
            _row("a", ret=5.0, dd=10.0),
            _row("b", ret=5.0, dd=40.0),
            _row("c", ret=5.0, dd=20.0),
        ])
        code, stdout, _ = self._run(
            ["--band", band, "--field", "dd", "--median-gap", "10",
             "--floor", "-100"])
        self.assertEqual(code, 0)
        self.assertIn("字段=dd", stdout)
        self.assertIn("可疑格子 1 个", stdout)
        self.assertIn("dd=40.00", stdout)


if __name__ == "__main__":
    unittest.main()

class MadScaleTest(unittest.TestCase):
    """稳健 z 分数（MAD）那一条：默认判据，也是把误报从 5/15 压到 1/15 的东西。"""

    def test_pick_mad_is_median_absolute_deviation(self) -> None:
        rows = [_row("a", ret=1.0), _row("b", ret=2.0), _row("c", ret=3.0),
                _row("d", ret=4.0), _row("e", ret=100.0)]
        # 中位数 3，偏离 [2,1,0,1,97] → 中位偏离 1
        self.assertAlmostEqual(bv.pick_mad(rows), 1.0)

    def test_pick_mad_none_when_all_equal_or_empty(self) -> None:
        self.assertIsNone(bv.pick_mad([_row("a", ret=5.0), _row("b", ret=5.0)]))
        self.assertIsNone(bv.pick_mad([]))
        self.assertIsNone(bv.pick_mad([_row("a")]))

    def test_robust_zscore_math(self) -> None:
        self.assertAlmostEqual(bv.robust_zscore(10.0, 5.0, 2.0), 0.6745 * 5 / 2)
        self.assertIsNone(bv.robust_zscore(10.0, 5.0, 0))
        self.assertIsNone(bv.robust_zscore(10.0, 5.0, None))
        self.assertIsNone(bv.robust_zscore(None, 5.0, 2.0))

    def test_default_does_not_flag_normal_dispersion(self) -> None:
        """15 段里正常就是 −16%…+23%，这些格子一个都不该被标成可疑。"""
        values = [22.57, 6.55, -13.65, -1.95, 0.37, -3.65, 13.97, 8.38,
                  22.60, 13.55, 22.92, -3.03, -16.25, 4.85, -3.16]
        rows = [_row(f"s{index}", ret=value) for index, value in enumerate(values)]
        self.assertEqual(bv.find_suspects(rows), [])

    def test_default_flags_the_contaminated_cell(self) -> None:
        values = [22.57, 6.55, -13.65, -1.95, 0.37, -3.65, 13.97, -54.56,
                  22.60, 13.55, 22.92, -3.03, -16.25, 4.85, -3.16]
        rows = [_row(f"s{index}", ret=value) for index, value in enumerate(values)]
        suspects = bv.find_suspects(rows)
        self.assertEqual([item["label"] for item in suspects], ["s7"])
        # 这一格由 floor 抓住：本批典型偏离就有 13pp，MAD 尺度下它只有 2.8 sigma，
        # 不该指望 MAD 去抓「灾难格」——两条判据分工不同：floor 管崩塌，MAD 管「怪」。
        self.assertIn(bv.REASON_FLOOR, suspects[0]["reason"])

    def test_mad_flags_moderate_outlier_that_floor_misses(self) -> None:
        """−30 没到 floor（−35），但在 ±1pp 的稳定批里离群极远：MAD 该抓住它。"""
        values = [5.0, 5.4, 5.9, 4.8, 5.2, 6.0, 5.1, 5.3, 4.9, 5.5,
                  5.6, 5.7, 6.1, -30.0, 5.8]
        rows = [_row(f"s{index}", ret=value) for index, value in enumerate(values)]
        suspects = bv.find_suspects(rows)
        self.assertEqual([item["label"] for item in suspects], ["s13"])
        self.assertIn(bv.REASON_MAD, suspects[0]["reason"])
        self.assertNotIn(bv.REASON_FLOOR, suspects[0]["reason"])

    def test_mad_z_zero_disables_the_rule(self) -> None:
        rows = [_row("a", ret=5.0), _row("b", ret=6.0), _row("bad", ret=-54.56)]
        self.assertEqual(bv.find_suspects(rows, mad_z=0, floor=None), [])
