"""`backtest_significance` 的单测：统计口径、坏行容错、CLI 退出码与 JSON。

跑法（PowerShell 先把输出落盘再读，避免管道改写 stderr）：
    .venv\\Scripts\\python.exe -m unittest backend.tests.test_backtest_significance -v
"""
import contextlib
import io
import json
import os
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


if __name__ == "__main__":
    unittest.main()
