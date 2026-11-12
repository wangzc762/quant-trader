"""`backtest_noise_sweep` 的单测：坏行容错、窗口统计、判定档位、报告与 CLI。

跑法（PowerShell 先把输出落盘再读，避免管道改写 stderr）：
    .venv\\Scripts\\python.exe -m unittest backend.tests.test_backtest_noise_sweep -v

这里不碰 Mongo、不联网、不起子进程：band 都是临时目录里现写的 JSONL，CLI 直接
调 `main(argv)` 并用 `redirect_stdout/redirect_stderr` 取输出（与
`test_backtest_significance` 同一套做法）。
"""
import contextlib
import io
import json
import statistics
import tempfile
import unittest
from pathlib import Path

from backend.scripts import backtest_noise_sweep as sweep


class NoiseSweepTestCase(unittest.TestCase):
    """公共夹具：临时目录 + 写 JSONL + 直接调用 main。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def write_jsonl(self, name, rows, extra=()):
        path = self.tmp / name
        lines = [json.dumps(row, ensure_ascii=False) for row in rows]
        lines.extend(extra)
        path.write_text("\n".join(lines) + ("\n" if lines else ""),
                        encoding="utf-8")
        return path

    def band_file(self, name, values):
        """`{label: ret}` 或 `[(label, ret)]` → 最小 band（dd 固定 0.5）。"""
        items = values.items() if isinstance(values, dict) else values
        rows = [{"label": label, "ret": ret, "dd": 0.5} for label, ret in items]
        return self.write_jsonl(name, rows)

    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = sweep.main(list(args))
        return code, out.getvalue(), err.getvalue()

    @staticmethod
    def draws(values):
        """把一串数值包成「每条 draw 只有一个窗口」的 `[band, band, ...]`。"""
        return [[{"label": "w1", "ret": value, "dd": 0.5}] for value in values]


class NoiseSweepLoadBandTest(NoiseSweepTestCase):
    """坏行必须跳过并计数；一份全是坏行的文件必须报错而不是产出空报告。"""

    def test_bad_lines_are_skipped_and_counted(self):
        path = self.write_jsonl("mixed.jsonl", [
            {"label": "w1", "ret": 1.5, "dd": 2.0},
            {"label": "w2", "ret": "2.5", "dd": "3.0"},   # 数值字符串照收
        ], [
            "not json",
            json.dumps({"ret": 3.0, "dd": 1.0}),          # 缺 label
            json.dumps({"label": "w3", "dd": 1.0}),       # 缺 ret
            json.dumps({"label": "w4", "ret": 1.0}),      # 缺 dd
            json.dumps({"label": "w5", "ret": "abc", "dd": 1.0}),
            json.dumps({"label": "w6", "ret": float("nan"), "dd": 1.0}),
            json.dumps({"label": "w7", "error": "boom"}),  # 失败段没有读数
            "",
        ])
        band = sweep.load_band(path)
        self.assertEqual([row["label"] for row in band], ["w1", "w2"])
        self.assertEqual(band[0]["ret"], 1.5)
        self.assertEqual(band[1]["ret"], 2.5)          # 已转成 float
        self.assertEqual(band[1]["dd"], 3.0)
        self.assertEqual(band.skipped, 8)

    def test_duplicate_label_last_wins_keeps_first_position(self):
        path = self.write_jsonl("dup.jsonl", [
            {"label": "a", "ret": 1.0, "dd": 0.1},
            {"label": "b", "ret": 2.0, "dd": 0.2},
            {"label": "a", "ret": 9.0, "dd": 0.9},
        ])
        band = sweep.load_band(path)
        self.assertEqual([row["label"] for row in band], ["a", "b"])
        self.assertEqual(band[0]["ret"], 9.0)
        self.assertEqual(band.skipped, 0)

    def test_no_usable_rows_raises_value_error(self):
        path = self.write_jsonl("empty.jsonl", [], ["not json", ""])
        with self.assertRaises(ValueError) as caught:
            sweep.load_band(path)
        self.assertIn("没有可用读数", str(caught.exception))

    def test_missing_file_raises_os_error(self):
        with self.assertRaises(OSError):
            sweep.load_band(self.tmp / "nope.jsonl")


class NoiseSweepPerWindowTest(NoiseSweepTestCase):
    """窗口统计：缺失计数、可用值上的均值、n<2 的 sd=0.0、排序。"""

    def test_window_missing_from_one_band(self):
        bands = [
            [{"label": "w1", "ret": 1.0, "dd": 0.1},
             {"label": "w2", "ret": 2.0, "dd": 0.2}],
            [{"label": "w1", "ret": 3.0, "dd": 0.3}],           # 少 w2
            [{"label": "w1", "ret": 5.0, "dd": 0.5},
             {"label": "w2", "ret": 6.0, "dd": 0.6}],
        ]
        stats = {row["label"]: row for row in sweep.per_window_stats(bands)}
        self.assertEqual(sorted(stats), ["w1", "w2"])

        w2 = stats["w2"]
        self.assertEqual((w2["n"], w2["missing"]), (2, 1))
        self.assertAlmostEqual(w2["mean"], 4.0)
        self.assertAlmostEqual(w2["sd"], statistics.stdev([2.0, 6.0]), places=4)
        self.assertEqual((w2["min"], w2["max"]), (2.0, 6.0))

        w1 = stats["w1"]
        self.assertEqual((w1["n"], w1["missing"]), (3, 0))
        self.assertAlmostEqual(w1["mean"], 3.0)

    def test_single_value_has_zero_sd(self):
        stats = sweep.per_window_stats([[{"label": "w1", "ret": 4.0, "dd": 1.0}]])
        self.assertEqual(stats[0]["n"], 1)
        self.assertEqual(stats[0]["sd"], 0.0)
        self.assertEqual(stats[0]["mean"], 4.0)

    def test_sorted_by_label_and_field_selectable(self):
        bands = [[{"label": "b", "ret": 2.0, "dd": 9.0},
                  {"label": "a", "ret": 1.0, "dd": 8.0}]]
        rets = sweep.per_window_stats(bands)
        self.assertEqual([row["label"] for row in rets], ["a", "b"])
        dds = sweep.per_window_stats(bands, "dd")
        self.assertEqual([row["mean"] for row in dds], [8.0, 9.0])

    def test_label_present_but_field_missing_is_not_counted_as_missing(self):
        bands = [
            [{"label": "w1", "ret": 1.0, "dd": 0.1}],
            [{"label": "w1", "ret": 2.0, "dd": 0.2, "sharpe": 0.7}],
        ]
        row = sweep.per_window_stats(bands, "sharpe")[0]
        self.assertEqual((row["n"], row["missing"]), (1, 0))
        self.assertEqual(row["mean"], 0.7)

    def test_empty_bands(self):
        self.assertEqual(sweep.per_window_stats([]), [])


class NoiseSweepPairedDiffsTest(NoiseSweepTestCase):
    """配对差分：只取交集、保持 base 顺序、缺值段跳过。"""

    def test_intersection_keeps_base_order(self):
        base = [
            {"label": "w3", "ret": 3.0, "dd": 0.0},
            {"label": "w1", "ret": 5.0, "dd": 0.0},
            {"label": "w2", "ret": 7.0, "dd": 0.0},
            {"label": "w9", "ret": 9.0, "dd": 0.0},   # 只有 base 有
        ]
        band = [
            {"label": "w1", "ret": 1.0, "dd": 0.0},
            {"label": "w2", "ret": 2.0, "dd": 0.0},
            {"label": "w3", "ret": 0.5, "dd": 0.0},
            {"label": "w8", "ret": 8.0, "dd": 0.0},   # 只有 band 有
        ]
        self.assertEqual(sweep.paired_diffs(base, band), [2.5, 4.0, 5.0])

    def test_field_and_missing_value(self):
        base = [{"label": "w1", "ret": 1.0, "dd": 4.0},
                {"label": "w2", "ret": 2.0, "dd": 5.0}]
        band = [{"label": "w1", "ret": 1.0, "dd": 3.0},
                {"label": "w2", "ret": 2.0}]            # 缺 dd
        self.assertEqual(sweep.paired_diffs(base, band, "dd"), [1.0])

    def test_no_overlap_is_empty(self):
        self.assertEqual(
            sweep.paired_diffs([{"label": "a", "ret": 1.0, "dd": 0.0}],
                               [{"label": "b", "ret": 2.0, "dd": 0.0}]),
            [])


class NoiseSweepSummaryTest(NoiseSweepTestCase):
    """三档判定、ratio、极值，以及「一条 draw 时 σ=0」的零除处理。"""

    BASE = [{"label": "w1", "ret": 5.7, "dd": 0.5}]

    def test_informative_when_advantage_dominates_draws(self):
        summary = sweep.sweep_summary(self.BASE, self.draws([1.0, 1.5, 2.0]))
        self.assertEqual(summary["field"], "ret")
        self.assertAlmostEqual(summary["base_mean"], 5.7)
        self.assertEqual(summary["base_n"], 1)
        self.assertEqual([draw["n_labels"] for draw in summary["draws"]],
                         [1, 1, 1])
        self.assertEqual(summary["draw_means"], [1.0, 1.5, 2.0])
        self.assertAlmostEqual(summary["draw_mean_overall"], 1.5)
        self.assertAlmostEqual(summary["draw_sd_across"], 0.5)
        self.assertAlmostEqual(summary["advantage"], 4.2)
        self.assertAlmostEqual(summary["ratio"], 8.4)
        self.assertAlmostEqual(summary["min_advantage"], 3.7)
        self.assertAlmostEqual(summary["max_advantage"], 4.7)
        self.assertEqual(summary["verdict"], "informative")

    def test_noise_when_draws_span_the_base(self):
        summary = sweep.sweep_summary(self.BASE, self.draws([5.0, 6.2, 5.4]))
        self.assertAlmostEqual(summary["advantage"], 5.7 - 16.6 / 3, places=4)
        self.assertLess(summary["advantage"], sweep.ADVANTAGE_FLOOR)
        self.assertEqual(summary["verdict"], "noise")

    def test_inconclusive_when_between_the_two_gates(self):
        summary = sweep.sweep_summary(self.BASE[:1],
                                      self.draws([3.0, 3.1, 3.05]))
        # draw 均值 9.15/3 = 3.05，advantage = 5.7 - 3.05 = 2.65。
        self.assertAlmostEqual(summary["advantage"], 2.65)
        self.assertLess(summary["advantage"], sweep.ADVANTAGE_FLOOR)
        self.assertGreater(summary["advantage"],
                           2 * summary["draw_sd_across"])
        self.assertEqual(summary["verdict"], "inconclusive")

    def test_zero_spread_gives_none_ratio_and_never_informative(self):
        summary = sweep.sweep_summary(self.BASE, self.draws([1.0, 1.0, 1.0]))
        self.assertEqual(summary["draw_sd_across"], 0.0)
        self.assertIsNone(summary["ratio"])
        # 没有噪声尺度就没有「跑赢噪声」这回事，哪怕 advantage 很大。
        self.assertEqual(summary["verdict"], "inconclusive")

    def test_single_draw_has_zero_sigma(self):
        summary = sweep.sweep_summary(self.BASE, self.draws([1.0]))
        self.assertEqual(summary["draw_sd_across"], 0.0)
        self.assertIsNone(summary["ratio"])
        self.assertEqual(summary["min_advantage"],
                         summary["max_advantage"])

    def test_per_band_sd_uses_that_bands_windows(self):
        base = [{"label": "w1", "ret": 4.0, "dd": 0.1},
                {"label": "w2", "ret": 6.0, "dd": 0.2}]
        bands = [
            [{"label": "w1", "ret": 1.0, "dd": 0.1},
             {"label": "w2", "ret": 2.0, "dd": 0.2}],
            [{"label": "w1", "ret": 3.0, "dd": 0.1}],   # 少一个窗口
        ]
        summary = sweep.sweep_summary(base, bands)
        self.assertEqual(summary["draws"][0]["n_labels"], 2)
        self.assertAlmostEqual(summary["draws"][0]["sd"],
                               statistics.stdev([1.0, 2.0]), places=4)
        self.assertEqual(summary["draws"][1]["n_labels"], 1)
        self.assertEqual(summary["draws"][1]["sd"], 0.0)

    def test_edges_bracket_the_advantage(self):
        summary = sweep.sweep_summary(self.BASE, self.draws([1.0, 2.0, 6.0]))
        self.assertLessEqual(summary["min_advantage"], summary["advantage"])
        self.assertLessEqual(summary["advantage"], summary["max_advantage"])

    def test_empty_base_raises(self):
        with self.assertRaises(ValueError):
            sweep.sweep_summary([], self.draws([1.0, 2.0]))

    def test_no_draw_raises(self):
        with self.assertRaises(ValueError):
            sweep.sweep_summary(self.BASE, [])

    def test_band_without_values_for_field_raises(self):
        with self.assertRaises(ValueError):
            sweep.sweep_summary(self.BASE, self.draws([1.0]), "sharpe")


class NoiseSweepReportTest(NoiseSweepTestCase):
    """报告：能读、含 verdict、纯 ASCII、每行 < 100 字符、缺值不炸。"""

    def test_report_contains_verdict_and_stays_narrow(self):
        summary = sweep.sweep_summary(
            [{"label": "w1", "ret": 5.7, "dd": 0.5}],
            self.draws([1.0, 1.5, 2.0]))
        report = sweep.format_report(summary)
        self.assertIn("verdict", report)
        self.assertIn("informative", report)
        self.assertIn("advantage", report)
        self.assertIn("ratio", report)
        self.assertIn("+4.2000", report)
        self.assertTrue(report.isascii())
        for line in report.splitlines():
            self.assertLessEqual(len(line), 100, line)

    def test_report_warns_when_only_one_draw(self):
        summary = sweep.sweep_summary([{"label": "w1", "ret": 5.7, "dd": 0.5}],
                                      self.draws([1.0]))
        report = sweep.format_report(summary)
        # 单条 draw 的 σ=0 → inconclusive，报告必须点明是样本不够。
        self.assertIn("inconclusive", report)
        self.assertIn("add more --band", report)
        self.assertIn("n/a", report)

    def test_report_handles_none_and_missing_keys(self):
        report = sweep.format_report(
            {"field": "dd", "verdict": "noise", "ratio": None})
        self.assertIn("noise", report)
        self.assertIn("n/a", report)
        self.assertIn("smaller is better", report)
        self.assertTrue(report.isascii())
        # 空 dict 也要能出报告（默认 inconclusive），不许在这里崩。
        empty = sweep.format_report({})
        self.assertIn("inconclusive", empty)
        self.assertTrue(empty.isascii())


class NoiseSweepCliTest(NoiseSweepTestCase):
    """CLI：0 成功、2 用法错误、--json 可解析、零重叠先 warning 再退出。"""

    def files(self):
        base = self.band_file("base.jsonl",
                              {"w1": 5.7, "w2": 6.0, "w3": 5.0})
        band1 = self.band_file("b1.jsonl", {"w1": 1.0, "w2": 1.2, "w3": 0.8})
        band2 = self.band_file("b2.jsonl", {"w1": 1.5, "w2": 1.7, "w3": 1.3})
        band3 = self.band_file("b3.jsonl", {"w1": 2.0, "w2": 2.2, "w3": 1.8})
        return base, [band1, band2, band3]

    def test_table_rc0(self):
        base, bands = self.files()
        args = ["--base", str(base)]
        for path in bands:
            args += ["--band", str(path)]
        code, out, err = self.run_main(*args)
        self.assertEqual(code, 0, err)
        self.assertIn("verdict", out)
        self.assertIn("informative", out)
        self.assertIn("skipped_lines=0", out)
        self.assertTrue(out.isascii())
        self.assertEqual(err, "")

    def test_json_rc0_parses(self):
        base, bands = self.files()
        args = ["--base", str(base)]
        for path in bands:
            args += ["--band", str(path)]
        code, out, err = self.run_main(*args, "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["base"], str(base))
        self.assertEqual(payload["bands"], [str(path) for path in bands])
        self.assertEqual(payload["field"], "ret")
        self.assertEqual(payload["verdict"], "informative")
        self.assertEqual(len(payload["draws"]), 3)
        # base 均值 16.7/3，draw 均值 1.5。
        self.assertAlmostEqual(payload["advantage"], (5.7 + 6.0 + 5.0) / 3 - 1.5,
                               places=4)
        self.assertEqual(json.loads(json.dumps(payload)), payload)
        # 一行 JSON：不混表格、不混 skipped_lines。
        self.assertEqual(out.strip().count("\n"), 0)

    def test_dd_field_rc0(self):
        base = self.write_jsonl("base_dd.jsonl", [
            {"label": "w1", "ret": 1.0, "dd": 9.0}])
        band = self.write_jsonl("band_dd.jsonl", [
            {"label": "w1", "ret": 1.0, "dd": 6.0}])
        code, out, err = self.run_main(
            "--base", str(base), "--band", str(band), "--field", "dd", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["field"], "dd")
        self.assertAlmostEqual(payload["advantage"], 3.0)
        # 方向提示必须写明「不反号」，否则读报告的人会把正优势当成变好。
        self.assertIn("NOT inverted", sweep.format_report(payload))

    def test_missing_band_returns_2(self):
        base, _ = self.files()
        code, out, err = self.run_main("--base", str(base))
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("--band", err)

    def test_missing_base_returns_2(self):
        _, bands = self.files()
        code, _, err = self.run_main("--band", str(bands[0]))
        self.assertEqual(code, 2)
        self.assertIn("--base", err)

    def test_unreadable_band_returns_2(self):
        base, _ = self.files()
        code, out, err = self.run_main(
            "--base", str(base), "--band", str(self.tmp / "nope.jsonl"))
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("无法读取 --band", err)

    def test_band_without_usable_rows_returns_2(self):
        base, _ = self.files()
        broken = self.write_jsonl("broken.jsonl", [], ["not json"])
        code, _, err = self.run_main("--base", str(base), "--band", str(broken))
        self.assertEqual(code, 2)
        self.assertIn("没有可用读数", err)

    def test_zero_overlap_band_warns_then_returns_2(self):
        base = self.band_file("base_iso.jsonl", {"2023-01-01_2023-07-01": 5.0})
        other = self.band_file("other_iso.jsonl", {"2024-01-01_2024-07-01": 1.0})
        code, out, err = self.run_main("--base", str(base), "--band", str(other))
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("shares 0 windows", err)
        self.assertIn("没有重叠窗口", err)

    def test_invalid_field_returns_2(self):
        base, bands = self.files()
        code, _, err = self.run_main(
            "--base", str(base), "--band", str(bands[0]), "--field", "close")
        self.assertEqual(code, 2)
        self.assertIn("未知字段", err)


if __name__ == "__main__":
    unittest.main()
