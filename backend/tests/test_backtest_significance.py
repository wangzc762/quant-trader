"""`backtest_significance` 的单测：统计口径、坏行容错、CLI 退出码与 JSON。

跑法（PowerShell 先把输出落盘再读，避免管道改写 stderr）：
    .venv\\Scripts\\python.exe -m unittest backend.tests.test_backtest_significance -v
"""
import contextlib
import io
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from backend.scripts import backtest_significance as sig

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class SignificanceTestCase(unittest.TestCase):
    """公共夹具：临时目录 + 写 JSONL + 直接调用 main（不启子进程）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def write_jsonl(self, name, rows, extra=()):
        path = self.tmp / name
        lines = [json.dumps(row, ensure_ascii=False) for row in rows]
        lines.extend(extra)
        body = "\n".join(lines) + ("\n" if lines else "")
        path.write_text(body, encoding="utf-8")
        return path

    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = sig.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def paired_files(self):
        base = self.write_jsonl("base.jsonl", [
            {"label": "2023-01-01_2023-07-01", "ret": 10.0},
            {"label": "2023-07-01_2024-01-01", "ret": 20.0},
            {"label": "2024-01-01_2024-07-01", "ret": 5.0},
        ])
        test = self.write_jsonl("test.jsonl", [
            {"label": "2024-01-01_2024-07-01", "ret": 8.0},
            {"label": "2023-01-01_2023-07-01", "ret": 12.0},
            {"label": "2023-07-01_2024-01-01", "ret": 18.0},
        ])
        return base, test


class LoadSeriesTest(SignificanceTestCase):

    def test_bad_lines_skipped_and_counted(self):
        rows = [{"label": "a", "ret": 1.5}, {"label": "b", "ret": "2.5"}]
        extra = [
            "not json",
            json.dumps({"ret": 3.0}),                    # 缺 label
            json.dumps({"label": "c", "ret": "abc"}),    # 非数值
            json.dumps({"label": "d", "ret": True}),     # bool 不算数值
            json.dumps({"label": "e", "ret": None}),     # null
            json.dumps({"label": "f", "ret": float("nan")}),
            json.dumps({"label": "g", "error": "boom"}),  # 失败段
            "",                                           # 空行也计数
        ]
        path = self.write_jsonl("mixed.jsonl", rows, extra)
        series = sig.load_series(path, "ret")
        self.assertEqual(dict(series), {"a": 1.5, "b": 2.5})
        self.assertEqual(series.skipped, 8)

    def test_duplicate_label_last_wins(self):
        path = self.write_jsonl("dup.jsonl", [
            {"label": "a", "ret": 1.0},
            {"label": "a", "ret": 2.0},
        ])
        series = sig.load_series(path, "ret")
        self.assertEqual(dict(series), {"a": 2.0})
        self.assertEqual(series.skipped, 0)


class PairTest(SignificanceTestCase):

    def test_intersection_keeps_base_order(self):
        base = {"b": 1.0, "a": 2.0, "c": 3.0}
        test = {"c": 30.0, "b": 10.0, "d": 40.0}
        self.assertEqual(sig.pair(base, test),
                         [("b", 1.0, 10.0), ("c", 3.0, 30.0)])
        self.assertEqual(sig.pair({}, test), [])


class BootstrapTest(SignificanceTestCase):

    def test_seed_is_reproducible(self):
        diffs = [1.0, -2.0, 3.5, 0.0, 2.0, -0.5]
        first = sig.bootstrap_ci(diffs, 500, 7)
        second = sig.bootstrap_ci(diffs, 500, 7)
        self.assertEqual(first, second)
        self.assertLessEqual(first[0], first[1])

    def test_zero_or_empty_skips(self):
        self.assertEqual(sig.bootstrap_ci([1.0, 2.0], 0, 7), (None, None))
        self.assertEqual(sig.bootstrap_ci([], 100, 7), (None, None))

    def test_seed_changes_resamples(self):
        diffs = [1.0, -2.0, 3.5, 0.0, 2.0, -0.5]
        self.assertNotEqual(sig.bootstrap_ci(diffs, 200, 7),
                            sig.bootstrap_ci(diffs, 200, 8))


class SignTestTest(SignificanceTestCase):

    def test_exact_p_nine_positive_one_negative(self):
        result = sig.sign_test([1.0] * 9 + [-1.0])
        self.assertEqual((result["positive"], result["negative"],
                          result["zero"], result["n"]), (9, 1, 0, 10))
        # 双尾 = 2 * P(X<=1), X~Bin(10, 0.5) = 2 * 11/1024 = 22/1024
        self.assertAlmostEqual(result["p_value"], 22 / 1024, places=15)

    def test_balanced_and_zero_diffs(self):
        self.assertEqual(sig.sign_test([1.0, -1.0] * 5)["p_value"], 1.0)
        result = sig.sign_test([0.0, 0.0])
        self.assertEqual(result["n"], 0)
        self.assertEqual(result["zero"], 2)
        self.assertEqual(result["p_value"], 1.0)


class SignificanceSummarizeTest(SignificanceTestCase):

    def test_known_distribution(self):
        pairs = [("a", 10.0, 12.0), ("b", 20.0, 18.0), ("c", 5.0, 8.0)]
        summary = sig.summarize(pairs, bootstrap=200, seed=7)
        diffs = [2.0, -2.0, 3.0]
        self.assertEqual(summary["field"], "ret")
        self.assertEqual(summary["diff_definition"], "test - base")
        self.assertEqual(summary["n"], 3)
        self.assertAlmostEqual(summary["mean_diff"], 1.0)
        self.assertAlmostEqual(summary["sd_diff"],
                               round(statistics.stdev(diffs), 4))
        self.assertEqual((summary["min_diff"], summary["max_diff"]), (-2.0, 3.0))
        self.assertAlmostEqual(summary["win_rate"], 2 / 3, places=4)
        boot = summary["bootstrap"]
        self.assertFalse(boot["skipped"])
        self.assertLessEqual(boot["ci_low"], boot["ci_high"])

    def test_bootstrap_zero_reports_skipped(self):
        pairs = [("a", 10.0, 12.0), ("b", 20.0, 18.0)]
        summary = sig.summarize(pairs, bootstrap=0)
        self.assertTrue(summary["bootstrap"]["skipped"])
        self.assertIsNone(summary["bootstrap"]["ci_low"])
        report = sig.format_report(summary)
        self.assertIn("skipped", report)
        self.assertTrue(report.endswith("skipped_lines=0"))

    def test_same_seed_same_summary(self):
        pairs = [("a", 10.0, 12.0), ("b", 20.0, 18.0), ("c", 5.0, 8.0)]
        self.assertEqual(sig.summarize(pairs, bootstrap=300, seed=7),
                         sig.summarize(pairs, bootstrap=300, seed=7))

    def test_report_mentions_direction_and_overlap(self):
        pairs = [("a", 2.0, 1.0), ("b", 3.0, 2.0), ("c", 1.0, 1.0)]
        summary = sig.summarize(pairs, field="dd", bootstrap=0,
                                skipped_lines=4)
        report = sig.format_report(summary)
        self.assertIn("越小越好", report)
        self.assertIn("不反号", report)
        self.assertIn("重叠窗口", report)
        self.assertIn("独立样本数远小于 n", report)
        self.assertTrue(report.endswith("skipped_lines=4"))

    def test_empty_summary_does_not_crash(self):
        summary = sig.summarize([], bootstrap=0)
        self.assertEqual(summary["n"], 0)
        self.assertIsNone(summary["mean_diff"])
        self.assertEqual(summary["sign_test"]["p_value"], 1.0)
        self.assertIn("只有 0 段", sig.format_report(summary))


class MainCliTest(SignificanceTestCase):

    def test_normal_cli_and_json_roundtrip(self):
        base, test = self.paired_files()
        json_path = self.tmp / "sig.json"
        code, out, err = self.run_main(
            "--base", str(base), "--test", str(test), "--json", str(json_path))
        self.assertEqual(code, 0, err)
        self.assertIn("配对显著性报告", out)
        self.assertIn("mean_diff", out)
        payload = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["base"], str(base))
        self.assertEqual(payload["test"], str(test))
        self.assertEqual(payload["field"], "ret")
        self.assertEqual(payload["n"], 3)
        self.assertAlmostEqual(payload["mean_diff"], 1.0)
        # JSON 可以原样 dump/load 回来，没有 NaN 之类的非标准值
        self.assertEqual(json.loads(json.dumps(payload, ensure_ascii=False)),
                         payload)

    def test_bootstrap_zero_cli(self):
        base, test = self.paired_files()
        json_path = self.tmp / "sig0.json"
        code, out, err = self.run_main(
            "--base", str(base), "--test", str(test),
            "--bootstrap", "0", "--json", str(json_path))
        self.assertEqual(code, 0, err)
        self.assertIn("skipped", out)
        payload = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertTrue(payload["bootstrap"]["skipped"])
        self.assertIsNone(payload["bootstrap"]["ci_low"])

    def test_empty_intersection_returns_1(self):
        base = self.write_jsonl("base.jsonl", [{"label": "a", "ret": 1.0}])
        test = self.write_jsonl("test.jsonl", [{"label": "b", "ret": 2.0}])
        code, out, err = self.run_main("--base", str(base), "--test", str(test))
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("交集为空", err)

    def test_missing_field_on_one_side_is_skipped(self):
        base = self.write_jsonl("base.jsonl", [
            {"label": "a", "ret": 1.0, "dd": 2.0},
            {"label": "b", "ret": 2.0},                 # 缺 dd
        ])
        test = self.write_jsonl("test.jsonl", [
            {"label": "a", "ret": 1.5, "dd": 1.5},
            {"label": "b", "ret": 2.5, "dd": 2.5},
        ])
        self.assertEqual(dict(sig.load_series(base, "dd")), {"a": 2.0})
        code, out, err = self.run_main(
            "--base", str(base), "--test", str(test), "--field", "dd")
        self.assertEqual(code, 0, err)
        self.assertIn("配对段数", out)
        self.assertIn("skipped_lines=1", out)

    def test_invalid_field_returns_2(self):
        base, test = self.paired_files()
        code, _, err = self.run_main(
            "--base", str(base), "--test", str(test), "--field", "close")
        self.assertEqual(code, 2)
        self.assertIn("未知字段", err)

    def test_missing_required_arg_returns_2(self):
        base, _ = self.paired_files()
        code, _, err = self.run_main("--base", str(base))
        self.assertEqual(code, 2)
        self.assertIn("--test", err)

    def test_unreadable_file_returns_2(self):
        _, test = self.paired_files()
        missing = self.tmp / "nope.jsonl"
        code, _, err = self.run_main("--base", str(missing), "--test", str(test))
        self.assertEqual(code, 2)
        self.assertIn("无法读取 --base", err)

    def test_negative_bootstrap_returns_2(self):
        base, test = self.paired_files()
        code, _, err = self.run_main(
            "--base", str(base), "--test", str(test), "--bootstrap", "-1")
        self.assertEqual(code, 2)
        self.assertIn("bootstrap 次数必须 >= 0", err)


class ModuleInvocationTest(SignificanceTestCase):
    """真正走 `python -m`，确认 `raise SystemExit(main())` 的退出码。"""

    def test_module_rc0_and_rc1(self):
        base, test = self.paired_files()
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        command = [sys.executable, "-m", "backend.scripts.backtest_significance",
                   "--base", str(base), "--test", str(test)]
        proc = subprocess.run(command, cwd=str(PROJECT_ROOT), env=env,
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("配对显著性报告", proc.stdout)

        other = self.write_jsonl("other.jsonl", [{"label": "x", "ret": 1.0}])
        proc = subprocess.run(command[:-1] + [str(other)],
                              cwd=str(PROJECT_ROOT), env=env,
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("交集为空", proc.stderr)


# --- 多候选对比表（--test 给两次及以上）------------------------------------

TABLE_COLUMN_NAMES = ("test", "field", "n_pairs", "mean_diff", "ci_low",
                      "ci_high", "win_rate", "p_value", "verdict")

# 单候选报告的冻结尾本：由改动前的代码在下面那对合成 band 上生成（--bootstrap 0），
# 用来钉死「一次 --test 的输出一个字节都不许变」。
SINGLE_MODE_REPORT = (
    '配对显著性报告（差异 = test - base）\n'
    '字段: ret -- 越大越好（正值 = test 收益更高）\n'
    '============================================================\n'
    'n（配对段数）            3\n'
    '差异口径                 test - base\n'
    'mean_diff（均值）        +1.0000\n'
    'sd_diff（样本标准差）    +2.6458\n'
    'min_diff                 -2.0000\n'
    'max_diff                 +3.0000\n'
    'bootstrap 95% CI         skipped\n'
    'bootstrap 重采样         skipped\n'
    '符号检验 正/负/零        2 / 1 / 0\n'
    '符号检验 双尾 p          1.000000\n'
    '胜率（正段占比）         66.7%\n'
    '------------------------------------------------------------\n'
    '注意：3 段是重叠窗口（walk-forward 相邻段共享数据），独立样本数远小于 n；\n'
    '      bootstrap 区间偏窄、符号检验 p 值偏小，不要当成独立重复实验的证据。\n'
    'skipped_lines=0\n')


def _line_cells(line):
    """按 2 空格以上的分隔把一整行切成单元格（表里没有哪个格子自己带连续空格）。"""
    return [cell.strip() for cell in re.split(r" {2,}", line.rstrip())
            if cell.strip()]


def _token_bounds(line):
    """一行里每个格子（非空白 token）的起止下标：左对齐看起点、右对齐看终点。"""
    return [(match.start(), match.end())
            for match in re.finditer(r"\S+", line.rstrip())]


def _parse_multi_table(text):
    """把 format_table 的输出切回 (header, rows)，每个 row 是 9 个已 strip 的格子。"""
    lines = text.splitlines()
    header_at = next(
        index for index, line in enumerate(lines)
        if line.startswith("test ") and line.rstrip().endswith("verdict"))
    header = lines[header_at]
    rows = []
    for line in lines[header_at + 2:]:
        if not line.strip():
            continue
        if set(line) == {"-"}:
            break
        cells = _line_cells(line)
        assert len(cells) == len(TABLE_COLUMN_NAMES), line
        rows.append(cells)
    return header, rows


def _write_bands(case):
    """六个 label 的三组 band：更好、更差、打平（都按 ret）。"""
    labels = ("w1", "w2", "w3", "w4", "w5", "w6")

    def band(name, values):
        return case.write_jsonl(
            name,
            [{"label": label, "ret": value}
             for label, value in zip(labels, values)])

    return (band("base.jsonl", [10.0] * 6),
            band("better.jsonl", [12.0] * 6),
            band("worse.jsonl", [8.0] * 6),
            band("tie.jsonl", [11.0, 9.0, 11.0, 9.0, 11.0, 9.0]))


class SignificanceSingleModeIdentityTest(SignificanceTestCase):
    """单候选是历史路径：报告逐字节等于改动前的版本，JSON 形状也不许变。"""

    def test_single_test_report_matches_frozen_fixture(self):
        base, test = self.paired_files()
        code, out, err = self.run_main("--base", str(base), "--test", str(test),
                                       "--bootstrap", "0")
        self.assertEqual(0, code)
        self.assertEqual("", err)
        self.assertEqual(SINGLE_MODE_REPORT, out)

    def test_single_json_still_has_base_and_test_keys(self):
        base, test = self.paired_files()
        json_path = self.tmp / "single.json"
        code, out, err = self.run_main("--base", str(base), "--test", str(test),
                                       "--bootstrap", "0", "--json",
                                       str(json_path))
        self.assertEqual(0, code)
        self.assertEqual("", err)
        self.assertEqual(SINGLE_MODE_REPORT, out)
        payload = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertNotIn("rows", payload)
        self.assertEqual(set(sig.summarize([], bootstrap=0)) | {"base", "test"},
                         set(payload))
        self.assertEqual(str(test), payload["test"])


class SignificanceMultiBandCliTest(SignificanceTestCase):
    """两次及以上 --test：一张表，行序 = CLI 顺序，判定词 + 列对齐 + 警示只出现一次。"""

    def test_rows_follow_cli_order_and_verdict_words(self):
        base, better, worse, tie = _write_bands(self)
        code, out, err = self.run_main("--base", str(base),
                                       "--test", str(worse),
                                       "--test", str(better),
                                       "--test", str(tie),
                                       "--bootstrap", "0")
        self.assertEqual(0, code)
        self.assertEqual("", err)
        header, rows = _parse_multi_table(out)
        self.assertEqual(3, len(rows))
        self.assertEqual(["worse.jsonl", "better.jsonl", "tie.jsonl"],
                         [row[0] for row in rows])
        self.assertEqual(["worse", "better", "indistinguishable"],
                         [row[8] for row in rows])
        self.assertEqual(["-2.0000", "+2.0000", "+0.0000"],
                         [row[3] for row in rows])
        self.assertEqual(["0.0%", "100.0%", "50.0%"],
                         [row[6] for row in rows])
        self.assertEqual(["6", "6", "6"], [row[2] for row in rows])

    def test_columns_aligned_and_caveat_once(self):
        base, better, worse, _ = _write_bands(self)
        code, out, err = self.run_main("--base", str(base),
                                       "--test", str(worse),
                                       "--test", str(better),
                                       "--bootstrap", "0")
        self.assertEqual(0, code)
        self.assertEqual("", err)
        header, rows = _parse_multi_table(out)
        self.assertIn("候选=2", out)
        self.assertIn("字段: ret -- 越大越好", out)
        self.assertEqual(1, out.count("注意：每个候选的 n 段都是重叠窗口"))
        self.assertEqual(1, out.count("skipped_lines="))
        self.assertEqual(2, len(rows))
        header_bounds = _token_bounds(header)
        self.assertEqual(len(TABLE_COLUMN_NAMES), len(header_bounds))
        body = [line for line in out.splitlines()
                if line.startswith(("worse.jsonl", "better.jsonl"))]
        self.assertEqual(2, len(body))
        for line in body:
            bounds = _token_bounds(line)
            self.assertEqual(len(header_bounds), len(bounds), line)
            for index, (_, align) in enumerate(sig.TABLE_COLUMNS):
                if align == "right":  # 右对齐：格子右端必须顶在同一条竖线上
                    self.assertEqual(header_bounds[index][1], bounds[index][1],
                                     f"第 {index} 列没有右对齐：{line!r}")
                else:  # 左对齐：格子左端必须从同一条竖线开始
                    self.assertEqual(header_bounds[index][0], bounds[index][0],
                                     f"第 {index} 列没有左对齐：{line!r}")


class SignificanceMultiBandJsonTest(SignificanceTestCase):
    """多候选 JSON = {base, field, rows}；row = 单候选 JSON 的键 + test；seed 决定输出。"""

    def test_multi_json_shape_and_row_keys(self):
        base, better, worse, _ = _write_bands(self)
        json_path = self.tmp / "multi.json"
        code, out, err = self.run_main("--base", str(base),
                                       "--test", str(better),
                                       "--test", str(worse),
                                       "--bootstrap", "50",
                                       "--json", str(json_path))
        self.assertEqual(0, code)
        self.assertEqual("", err)
        payload = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(["base", "field", "rows"], list(payload))
        self.assertEqual(str(base), payload["base"])
        self.assertEqual("ret", payload["field"])
        rows = payload["rows"]
        self.assertEqual(2, len(rows))
        self.assertEqual([str(better), str(worse)], [row["test"] for row in rows])
        single_keys = set(sig.summarize([], bootstrap=0))
        for row in rows:
            self.assertEqual(single_keys | {"test"}, set(row))
            self.assertNotIn("verdict", row)
        self.assertEqual(6, rows[0]["n"])
        self.assertEqual("better", sig.verdict_of(rows[0]))
        self.assertEqual("worse", sig.verdict_of(rows[1]))

    def test_multi_json_is_deterministic_with_seed(self):
        base, better, worse, _ = _write_bands(self)
        first, second = self.tmp / "a.json", self.tmp / "b.json"
        for target in (first, second):
            code, _, err = self.run_main("--base", str(base),
                                         "--test", str(better),
                                         "--test", str(worse),
                                         "--bootstrap", "200",
                                         "--seed", "7",
                                         "--json", str(target))
            self.assertEqual(0, code)
            self.assertEqual("", err)
        self.assertEqual(first.read_bytes(), second.read_bytes())


class SignificanceMultiBandOverlapTest(SignificanceTestCase):
    """零重叠候选只占一行 no_overlap，不打断整张表；全员零重叠才是用法错误。"""

    def test_zero_overlap_candidate_keeps_a_row(self):
        base, better, _, _ = _write_bands(self)
        stray = self.write_jsonl(
            "stray.jsonl",
            [{"label": f"other-{index}", "ret": 1.0} for index in range(4)])
        code, out, err = self.run_main("--base", str(base),
                                       "--test", str(better),
                                       "--test", str(stray),
                                       "--bootstrap", "0")
        self.assertEqual(0, code)
        self.assertEqual("", err)
        header, rows = _parse_multi_table(out)
        self.assertEqual(2, len(rows))
        self.assertEqual(["better.jsonl", "stray.jsonl"], [row[0] for row in rows])
        self.assertEqual("0", rows[1][2])
        self.assertEqual("no_overlap", rows[1][8])
        self.assertEqual("-", rows[1][3])
        self.assertEqual("1.000000", rows[1][7])
        self.assertEqual(1, out.count("警告："))
        self.assertIn("stray.jsonl", out.split("警告：")[1])

    def test_all_candidates_zero_overlap_is_usage_error(self):
        base, _, _, _ = _write_bands(self)
        strays = [
            self.write_jsonl(f"stray-{index}.jsonl",
                             [{"label": f"x-{index}-{row}", "ret": 1.0}
                              for row in range(3)])
            for index in range(2)
        ]
        code, out, err = self.run_main("--base", str(base),
                                       "--test", str(strays[0]),
                                       "--test", str(strays[1]))
        self.assertEqual(2, code)
        self.assertEqual("", out)
        self.assertIn("交集都为空", err)
        self.assertIn("skipped_lines=", err)

    def test_candidate_with_no_usable_rows_is_usage_error(self):
        base, better, _, _ = _write_bands(self)
        broken = self.tmp / "broken.jsonl"
        broken.write_text("not json\n", encoding="utf-8")
        code, out, err = self.run_main("--base", str(base),
                                       "--test", str(better),
                                       "--test", str(broken))
        self.assertEqual(2, code)
        self.assertIn("没有可用读数", err)
        self.assertIn("broken.jsonl", err)


class SignificanceFormatTableTest(unittest.TestCase):
    """format_table 是纯函数：不碰文件也能测空表、单行和列序。"""

    def test_empty_and_none_render_placeholder(self):
        for value in ([], None):
            text = sig.format_table(value)
            self.assertIn("配对显著性对比（差异 = test - base）", text)
            self.assertIn("（没有候选行：至少给一个 --test）", text)
            self.assertNotIn("n_pairs", text)
            self.assertNotIn("注意：每个候选", text)
        self.assertEqual(sig.format_table([]), sig.format_table(None))

    def test_single_row_table(self):
        summary = sig.summarize(
            [("a", 10.0, 12.0), ("b", 20.0, 18.0), ("c", 5.0, 8.0)],
            bootstrap=0)
        text = sig.format_table([{"test": "only.jsonl", **summary}])
        self.assertIn("候选=1", text)
        header, rows = _parse_multi_table(text)
        self.assertEqual(1, len(rows))
        self.assertEqual(["only.jsonl", "ret", "3", "+1.0000", "-", "-",
                          "66.7%", "1.000000", "indistinguishable"], rows[0])


class SignificanceMultiBandUsageErrorTest(SignificanceTestCase):
    """多候选的用法错误：缺文件、整份读不出数、base 读不出数，一律 rc 2。"""

    def test_missing_candidate_file_returns_2(self):
        base, better, _, _ = _write_bands(self)
        code, out, err = self.run_main("--base", str(base),
                                       "--test", str(better),
                                       "--test", str(self.tmp / "nope.jsonl"))
        self.assertEqual(2, code)
        self.assertEqual("", out)
        self.assertIn("无法读取 --test", err)

    def test_unparseable_line_returns_2(self):
        base, better, _, _ = _write_bands(self)
        broken = self.tmp / "broken.jsonl"
        broken.write_text("{not json\n", encoding="utf-8")
        code, _, err = self.run_main("--base", str(base),
                                     "--test", str(better),
                                     "--test", str(broken))
        self.assertEqual(2, code)
        self.assertIn("broken.jsonl", err)
        self.assertIn("没有可用读数", err)

    def test_unreadable_base_returns_2(self):
        _, better, _, _ = _write_bands(self)
        code, _, err = self.run_main("--base", str(self.tmp / "nope.jsonl"),
                                     "--test", str(better),
                                     "--test", str(better))
        self.assertEqual(2, code)
        self.assertIn("无法读取 --base", err)


if __name__ == "__main__":
    unittest.main()
