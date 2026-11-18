"""`pool_beta` 的单测：手算对拍、退化样本、缺 bh 补齐、bootstrap 与 CLI。

跑法（PowerShell 先把输出落盘再读，避免管道改写 stderr）：
    .venv\\Scripts\\python.exe -m unittest backend.tests.test_pool_beta -v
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

from backend.scripts import pool_beta as pb

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# 手算对拍用的 5 个点：beta=1.8、alpha=-4.4、R²≈0.9529、sd 比≈1.8439。
RETS = [-3.0, 0.0, 1.0, 2.0, 5.0]
BHS = [1.0, 2.0, 3.0, 4.0, 5.0]

# 跨两年的 6 个点：2023 三个（beta=2）、2024 三个（beta=1）。
YEAR_LABELS = (
    "2023-01-01_2023-07-01",
    "2023-07-01_2024-01-01",
    "2023-09-01_2024-03-01",
    "2024-01-01_2024-07-01",
    "2024-03-01_2024-09-01",
    "2024-07-01_2025-01-01",
)
YEAR_RETS = (-3.0, 0.0, 1.0, 2.0, 4.0, 3.0)
YEAR_BHS = (1.0, 2.0, 3.0, 2.0, 4.0, 3.0)


def samples_from(rets, bhs, prefix="s"):
    """把两列数值配成 `(label, ret, bh)`；label 不带年份。"""
    return [(f"{prefix}{index}", ret, bh)
            for index, (ret, bh) in enumerate(zip(rets, bhs))]


class PoolBetaTestCase(unittest.TestCase):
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
            code = pb.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def rows_without_year(self):
        return [{"label": f"s{index + 1}", "ret": ret, "bh": bh}
                for index, (ret, bh) in enumerate(zip(RETS, BHS))]


class PoolBetaRegressionTest(PoolBetaTestCase):
    """核心点估计：与 `statistics` 手算逐项对拍，退化样本不抛异常。"""

    def test_hand_calculated_five_points(self):
        stats = pb.regression(RETS, BHS)
        mean_ret = statistics.mean(RETS)
        mean_bh = statistics.mean(BHS)
        sd_ret = statistics.stdev(RETS)
        sd_bh = statistics.stdev(BHS)
        covariance = statistics.covariance(RETS, BHS)
        beta = covariance / statistics.variance(BHS)
        alpha = mean_ret - beta * mean_bh
        r2 = statistics.correlation(RETS, BHS) ** 2
        sd_ratio = sd_ret / sd_bh
        vol = sd_ratio / beta
        self.assertEqual(stats["n"], 5)
        expected = {
            "mean_ret": mean_ret,
            "sd_ret": sd_ret,
            "mean_bh": mean_bh,
            "sd_bh": sd_bh,
            "beta": beta,
            "alpha": alpha,
            "r2": r2,
            "sd_ratio": sd_ratio,
            "vol_per_exposure": vol,
            "scaled_bh_mean": beta * mean_bh,
            "scaled_bh_sd": beta * sd_bh,
        }
        for key, value in expected.items():
            self.assertAlmostEqual(stats[key], value, places=4, msg=key)
        self.assertAlmostEqual(stats["beta"], 1.8, places=4)
        self.assertAlmostEqual(stats["alpha"], -4.4, places=4)
        self.assertGreater(stats["beta"], 1.0)
        self.assertGreater(stats["r2"], 0.9)

    def test_bh_constant_gives_none_beta(self):
        stats = pb.regression([1.0, 3.0, -1.0], [2.0, 2.0, 2.0])
        for key in ("beta", "alpha", "r2", "sd_ratio", "vol_per_exposure",
                    "scaled_bh_mean", "scaled_bh_sd"):
            self.assertIsNone(stats[key], key)
        # 篮子波动为 0 是真实读数（不是缺失），sd_bh 照常给 0。
        self.assertEqual(stats["sd_bh"], 0.0)
        self.assertEqual(stats["mean_bh"], 2.0)

    def test_fewer_than_three_points(self):
        for rets, bhs in (([1.0, 3.0], [2.0, 4.0]),
                          ([1.0], [2.0]),
                          ([], [])):
            stats = pb.regression(rets, bhs)
            self.assertEqual(stats["n"], len(rets))
            for key in ("beta", "alpha", "r2", "vol_per_exposure",
                        "scaled_bh_mean", "scaled_bh_sd"):
                self.assertIsNone(stats[key], (len(rets), key))
        # n=2 的 sd 仍然可算，只是 beta 门槛没过。
        two = pb.regression([1.0, 3.0], [2.0, 4.0])
        self.assertIsNotNone(two["sd_ret"])
        self.assertIsNotNone(two["sd_bh"])
        self.assertIsNotNone(two["sd_ratio"])

    def test_mismatched_lengths_raise(self):
        with self.assertRaises(ValueError):
            pb.regression([1.0, 2.0, 3.0], [1.0, 2.0])


class PoolBetaLoadTest(PoolBetaTestCase):
    """读文件：缺 bh 计数、坏行容错、`--vs-bh-from` 按 label 补齐。"""

    def test_missing_bh_column_counts_skipped(self):
        path = self.write_jsonl("nobh.jsonl", [
            {"label": "2024-01-01_2024-07-01", "ret": 1.0},
            {"label": "2024-07-01_2025-01-01", "ret": 2.0},
            {"label": "2025-01-01_2025-07-01", "ret": 3.0},
        ])
        samples = pb.load_samples(path)
        self.assertEqual(list(samples), [])
        self.assertEqual(samples.skipped_no_bh, 3)
        self.assertEqual(samples.skipped_lines, 0)
        self.assertEqual(samples.total_lines, 3)
        summary = pb.summarize(samples, bootstrap=100,
                               skipped_no_bh=samples.skipped_no_bh)
        self.assertEqual(summary["n"], 0)
        self.assertEqual(summary["skipped_no_bh"], 3)
        for key in ("mean_ret", "sd_ret", "mean_bh", "sd_bh", "beta", "alpha",
                    "alpha_ci_low", "alpha_ci_high", "r2", "sd_ratio",
                    "vol_per_exposure", "scaled_bh_mean", "scaled_bh_sd"):
            self.assertIsNone(summary[key], key)
        self.assertEqual(summary["by_year"], [])

    def test_bad_rows_are_skipped(self):
        path = self.write_jsonl(
            "mixed.jsonl",
            [{"label": "a", "ret": 1.0, "bh": 2.0}],
            extra=[
                "not json",
                json.dumps({"ret": 3.0, "bh": 1.0}),          # 缺 label
                json.dumps({"label": "b", "ret": "abc", "bh": 1.0}),
                json.dumps({"label": "c", "ret": True, "bh": 1.0}),
                json.dumps({"label": "d", "ret": float("nan"), "bh": 1.0}),
                json.dumps({"label": "e", "error": "boom"}),  # 失败段
                json.dumps({"label": "f", "ret": 2.0}),       # 缺 bh
                "",                                            # 空行
            ])
        samples = pb.load_samples(path)
        self.assertEqual(list(samples), [("a", 1.0, 2.0)])
        self.assertEqual(samples.skipped_no_bh, 1)
        self.assertEqual(samples.skipped_lines, 7)
        self.assertEqual(samples.total_lines, 9)

    def test_bh_table_accepts_error_rows(self):
        path = self.write_jsonl(
            "b.jsonl",
            [
                {"label": "a", "bh": 1.5},
                {"label": "b", "bh": None},
                {"label": "c", "bh": "2.5"},
                {"label": "d", "error": "boom", "bh": 3.5},
            ],
            extra=["not json", json.dumps({"label": "e", "bh": True})])
        self.assertEqual(pb.load_bh_table(path),
                         {"a": 1.5, "c": 2.5, "d": 3.5})

    def test_vs_bh_from_fills_by_label(self):
        a = self.write_jsonl("a.jsonl", [
            {"label": "2024-01-01_2024-07-01", "ret": 5.0},
            {"label": "2024-07-01_2025-01-01", "ret": -2.0, "bh": 1.0},
            {"label": "2025-01-01_2025-07-01", "ret": 3.0, "bh": None},
            {"label": "2025-07-01_2026-01-01", "ret": 1.0},
            {"label": "2026-01-01_2026-07-01", "ret": 4.0},
        ])
        b = self.write_jsonl("b.jsonl", [
            {"label": "2024-01-01_2024-07-01", "bh": 2.0},
            {"label": "2024-07-01_2025-01-01", "bh": 99.0},
            {"label": "2025-01-01_2025-07-01", "bh": 4.0},
            {"label": "2026-01-01_2026-07-01", "error": "boom", "bh": 8.0},
        ])
        table = pb.load_bh_table(b)
        samples = pb.load_samples(a, table)
        self.assertEqual(list(samples), [
            ("2024-01-01_2024-07-01", 5.0, 2.0),
            ("2024-07-01_2025-01-01", -2.0, 1.0),   # A 自己的 bh 不被 B 覆盖
            ("2025-01-01_2025-07-01", 3.0, 4.0),
            ("2026-01-01_2026-07-01", 4.0, 8.0),    # B 的失败行也有 bh
        ])
        self.assertEqual(samples.skipped_no_bh, 1)
        self.assertEqual(samples.skipped_lines, 0)


class PoolBetaSummarizeTest(PoolBetaTestCase):
    """汇总：键序、bootstrap 可复现、非法次数回落、按年份分组。"""

    def test_keys_and_order(self):
        summary = pb.summarize(samples_from(RETS, BHS), bootstrap=100)
        self.assertIsInstance(summary, dict)
        self.assertEqual(list(summary), list(pb.JSON_KEYS))
        self.assertEqual(summary["n"], 5)
        self.assertEqual(summary["skipped_no_bh"], 0)
        self.assertAlmostEqual(summary["beta"], 1.8, places=4)
        self.assertIsNotNone(summary["alpha_ci_low"])
        self.assertLessEqual(summary["alpha_ci_low"],
                             summary["alpha_ci_high"])
        self.assertEqual(summary["by_year"], [])
        self.assertEqual(summary.bootstrap, 100)

    def test_bootstrap_is_reproducible(self):
        samples = samples_from(
            [1.0, -2.0, 3.0, 0.5, 4.0, -1.0, 2.0, 1.5],
            [0.5, -1.0, 2.0, 1.5, 3.0, 0.0, 2.5, 1.0])
        first = pb.summarize(samples, bootstrap=300)
        second = pb.summarize(samples, bootstrap=300)
        self.assertIsNotNone(first["alpha_ci_low"])
        self.assertEqual((first["alpha_ci_low"], first["alpha_ci_high"]),
                         (second["alpha_ci_low"], second["alpha_ci_high"]))
        self.assertEqual(first, second)

    def test_invalid_bootstrap_falls_back_with_warning(self):
        samples = samples_from(RETS, BHS)
        for invalid in (50, 0, -7):
            with self.assertLogs("backend.scripts.pool_beta",
                                 level="WARNING") as captured:
                summary = pb.summarize(samples, bootstrap=invalid)
            self.assertEqual(summary.bootstrap, pb.DEFAULT_BOOTSTRAP)
            self.assertTrue(any(str(invalid) in line and "4000" in line
                                for line in captured.output), captured.output)
            self.assertIsNotNone(summary["alpha_ci_low"])

    def test_year_table(self):
        samples = list(zip(YEAR_LABELS, YEAR_RETS, YEAR_BHS))
        summary = pb.summarize(samples, bootstrap=100)
        by_year = summary["by_year"]
        self.assertEqual([row["year"] for row in by_year], ["2023", "2024"])
        self.assertEqual([row["n"] for row in by_year], [3, 3])
        self.assertAlmostEqual(by_year[0]["beta"], 2.0, places=4)
        self.assertAlmostEqual(by_year[0]["alpha"], -14.0 / 3.0, places=4)
        self.assertAlmostEqual(by_year[1]["beta"], 1.0, places=4)
        self.assertAlmostEqual(by_year[1]["alpha"], 0.0, places=4)
        for row in by_year:
            self.assertEqual(list(row), list(pb.YEAR_KEYS))

    def test_labels_without_year_are_not_grouped(self):
        samples = samples_from(RETS, BHS, prefix="week-")
        summary = pb.summarize(samples, bootstrap=100)
        self.assertEqual(summary["by_year"], [])


class PoolBetaReportTest(PoolBetaTestCase):
    """文本报告：形状、宽度、None 一律 n/a。"""

    def test_text_matches_expected_shape(self):
        summary = pb.summarize(samples_from(RETS, BHS), bootstrap=100)
        text = pb.format_report(summary)
        lines = text.splitlines()
        self.assertEqual(len(lines), 5)
        self.assertEqual(lines[0], "样本 5 段（跳过 0 段：缺 bh）")
        self.assertTrue(lines[1].startswith(
            "收益   策略 +1.00 (sd 2.92)   篮子 +3.00 (sd 1.58)"))
        self.assertTrue(lines[2].startswith(
            "beta   1.800  R² 0.95   sd 比 1.844"))
        self.assertTrue(lines[3].startswith("alpha  -4.40  95% CI ["))
        self.assertIn("（bootstrap 100）", lines[3])
        self.assertTrue(lines[4].startswith("每单位暴露的波动 1.02× 篮子"))
        self.assertIn("同样暴露下篮子应给 +5.40 / 波动 2.85", lines[4])

    def test_text_width_under_100(self):
        samples = list(zip(YEAR_LABELS, YEAR_RETS, YEAR_BHS))
        summary = pb.summarize(samples, bootstrap=100, skipped_no_bh=2)
        text = pb.format_report(summary)
        self.assertIn("按年份", text)
        self.assertIn("2023", text)
        self.assertIn("2024", text)
        for line in text.splitlines():
            self.assertLessEqual(len(line), 100, line)

    def test_none_renders_as_na(self):
        summary = pb.summarize(
            [("a", 1.0, 2.0), ("b", 3.0, 2.0), ("c", -1.0, 2.0)],
            bootstrap=100)
        text = pb.format_report(summary)
        self.assertIn("beta   n/a", text)
        self.assertIn("R² n/a", text)
        self.assertIn("sd 比 n/a", text)
        self.assertIn("alpha  n/a", text)
        self.assertIn("95% CI n/a", text)
        self.assertIn("每单位暴露的波动 n/a×", text)


class PoolBetaJsonTest(PoolBetaTestCase):
    """JSON：键集合 / 键序稳定，`None` 不会被写成 0。"""

    def test_json_keys_and_order(self):
        samples = list(zip(YEAR_LABELS, YEAR_RETS, YEAR_BHS))
        summary = pb.summarize(samples, bootstrap=100, skipped_no_bh=3)
        payload = pb.to_json(summary)
        self.assertEqual(list(payload), list(pb.JSON_KEYS))
        self.assertEqual(payload["n"], 6)
        self.assertEqual(payload["skipped_no_bh"], 3)
        self.assertEqual([row["year"] for row in payload["by_year"]],
                         ["2023", "2024"])
        for row in payload["by_year"]:
            self.assertEqual(list(row), list(pb.YEAR_KEYS))
        self.assertEqual(json.loads(json.dumps(payload, ensure_ascii=False)),
                         payload)

    def test_missing_values_stay_none(self):
        summary = pb.summarize(
            [("a", 1.0, 2.0), ("b", 3.0, 2.0), ("c", -1.0, 2.0)],
            bootstrap=100)
        payload = pb.to_json(summary)
        for key in ("beta", "alpha", "alpha_ci_low", "alpha_ci_high", "r2",
                    "sd_ratio", "vol_per_exposure", "scaled_bh_mean",
                    "scaled_bh_sd"):
            self.assertIsNone(payload[key], key)
        self.assertEqual(payload["sd_bh"], 0.0)


class PoolBetaCliTest(PoolBetaTestCase):
    """CLI：正常输出、--json、--vs-bh-from、bootstrap 边界与退出码。"""

    def test_text_cli(self):
        path = self.write_jsonl("wf.jsonl", self.rows_without_year())
        code, out, err = self.run_main("--jsonl", str(path),
                                       "--bootstrap", "100")
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        lines = out.splitlines()
        self.assertEqual(len(lines), 5)
        self.assertEqual(lines[0], "样本 5 段（跳过 0 段：缺 bh）")
        self.assertTrue(lines[2].startswith("beta   1.800"))

    def test_json_cli(self):
        path = self.write_jsonl("wf.jsonl", self.rows_without_year())
        code, out, err = self.run_main("--jsonl", str(path),
                                       "--bootstrap", "100", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        payload = json.loads(out)
        self.assertEqual(list(payload), list(pb.JSON_KEYS))
        self.assertEqual(payload["n"], 5)
        self.assertAlmostEqual(payload["beta"], 1.8, places=4)
        self.assertIsNotNone(payload["alpha_ci_low"])
        self.assertNotIn("样本", out)

    def test_vs_bh_from_cli(self):
        a = self.write_jsonl("a.jsonl", [
            {"label": "2023-01-01_2023-07-01", "ret": 1.0},
            {"label": "2023-07-01_2024-01-01", "ret": 2.0},
            {"label": "2024-01-01_2024-07-01", "ret": 3.0},
            {"label": "2024-07-01_2025-01-01", "ret": 4.0},
        ])
        b = self.write_jsonl("b.jsonl", [
            {"label": "2023-01-01_2023-07-01", "bh": 1.0},
            {"label": "2023-07-01_2024-01-01", "bh": 2.0},
            {"label": "2024-01-01_2024-07-01", "bh": 3.0},
        ])
        code, out, err = self.run_main(
            "--jsonl", str(a), "--vs-bh-from", str(b),
            "--bootstrap", "100", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["n"], 3)
        self.assertEqual(payload["skipped_no_bh"], 1)
        code, out, err = self.run_main(
            "--jsonl", str(a), "--vs-bh-from", str(b), "--bootstrap", "100")
        self.assertEqual(code, 0, err)
        self.assertIn("样本 3 段（跳过 1 段：缺 bh）", out)

    def test_bootstrap_50_falls_back_with_warning(self):
        path = self.write_jsonl("wf.jsonl", self.rows_without_year())
        with self.assertLogs("backend.scripts.pool_beta",
                             level="WARNING") as captured:
            code, out, err = self.run_main("--jsonl", str(path),
                                           "--bootstrap", "50")
        self.assertEqual(code, 0, err)
        self.assertIn("bootstrap 4000", out)
        self.assertTrue(any("50" in line and "4000" in line
                            for line in captured.output), captured.output)

    def test_bootstrap_100_boundary_has_no_warning(self):
        path = self.write_jsonl("wf.jsonl", self.rows_without_year())
        with self.assertNoLogs("backend.scripts.pool_beta", level="WARNING"):
            code, out, err = self.run_main("--jsonl", str(path),
                                           "--bootstrap", "100")
        self.assertEqual(code, 0, err)
        self.assertIn("（bootstrap 100）", out)

    def test_bootstrap_not_an_integer_returns_2(self):
        path = self.write_jsonl("wf.jsonl", self.rows_without_year())
        code, out, err = self.run_main("--jsonl", str(path),
                                       "--bootstrap", "abc")
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("bootstrap 次数必须是整数", err)

    def test_missing_jsonl_returns_1(self):
        code, out, err = self.run_main(
            "--jsonl", str(self.tmp / "nope.jsonl"))
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("无法读取 --jsonl", err)

    def test_empty_jsonl_returns_1(self):
        empty = self.tmp / "empty.jsonl"
        empty.write_text("", encoding="utf-8")
        code, out, err = self.run_main("--jsonl", str(empty))
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("空", err)

    def test_no_usable_rows_returns_1(self):
        path = self.write_jsonl("bad.jsonl", [],
                                extra=["not json", "", "{}"])
        code, out, err = self.run_main("--jsonl", str(path))
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("没有一行同时有 ret 和 bh", err)
        self.assertIn("坏行 3", err)

    def test_all_missing_bh_returns_1(self):
        path = self.write_jsonl("nobh.jsonl", [
            {"label": "2023-01-01_2023-07-01", "ret": 1.0},
            {"label": "2023-07-01_2024-01-01", "ret": 2.0},
        ])
        code, out, err = self.run_main("--jsonl", str(path))
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("缺 bh 2", err)
        self.assertIn("--vs-bh-from", err)

    def test_missing_vs_bh_file_returns_1(self):
        path = self.write_jsonl("wf.jsonl", self.rows_without_year())
        code, out, err = self.run_main(
            "--jsonl", str(path),
            "--vs-bh-from", str(self.tmp / "nope.jsonl"))
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("无法读取 --vs-bh-from", err)


class PoolBetaModuleInvocationTest(PoolBetaTestCase):
    """真正走 `python -m`，确认 `raise SystemExit(main())` 的退出码。"""

    def test_module_rc0_and_rc1(self):
        path = self.write_jsonl("wf.jsonl", self.rows_without_year())
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        command = [sys.executable, "-m", "backend.scripts.pool_beta",
                   "--jsonl", str(path), "--bootstrap", "100"]
        proc = subprocess.run(command, cwd=str(PROJECT_ROOT), env=env,
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("样本 5 段", proc.stdout)

        proc = subprocess.run(
            command[:4] + [str(self.tmp / "nope.jsonl")],
            cwd=str(PROJECT_ROOT), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("无法读取", proc.stderr)


if __name__ == "__main__":
    unittest.main()
