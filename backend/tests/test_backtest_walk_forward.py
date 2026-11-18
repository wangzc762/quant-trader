"""`backend.scripts.backtest_walk_forward` 的单元测试：只验契约，不跑真回测。

滚动窗口脚本的全部价值在「窗口切得对」和「统计量读得对」两件事上，所以这里测：
  - `generate_segments` 的切分/截断/月末对齐/短段跳过（窗口是配对键，错一天
    两份产物就永远配不上对）；
  - `summarize` 的 n/mean/sd/min/max/win_rate，并把「sd 是样本标准差（n-1）」
    这个口径钉死（总体标准差会小一截，两个都算得出来时必须选一个）；
  - `paired_diff` 的交集配对、跳过单边 label、以及空输入不除零；
  - CLI 的参数错误 rc 2、单段失败仍 rc 0、JSONL 行数与配置口径；
  - `--verify` 的接线：开关没给时绝不体检、可疑批次打印表格与 `WARNING`、
    体检失败只 warning 且不改退出码、`--verify-mad-z` 0 与 4.0 的语义差；
  - `--require-complete-bars`（默认开）的守卫：`bars_missing` > 0 的段被打上
    `incomplete` 键 + stderr 一行 `[incomplete]`、整批照跑完但 rc 3；干净段与
    缺键的老产物一个键都不多、rc 0；关掉开关时行为与历史逐字节一致。

真回测要读 Mongo/K 线并跑满整段，这里一律 patch `BacktestEngine`。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import statistics
import tempfile
import unittest
from datetime import date
from unittest import mock

from backend.scripts import backtest_regime_ab as ab
from backend.scripts import backtest_verify as bv
from backend.scripts import backtest_walk_forward as wf


def _metrics(total_return: float = 10.0, max_drawdown: float = -8.0) -> dict:
    return {
        "total_return": total_return,
        "benchmark_return": 3.0,
        "excess_return": total_return - 3.0,
        "max_drawdown": max_drawdown,
        "sharpe": 0.8,
        "total_trades": 12,
    }


def _metrics_with_missing(missing, total_return: float = 10.0,
                          max_drawdown: float = -8.0) -> dict:
    """引擎读数 + 预取缺口：`bars_missing` 的唯一来源是 `metrics.prefetch`。

    `missing=None` 表示老引擎（没有 `prefetch` 键）→ 记录里 `bars_missing` 是
    None，守卫必须按 0 处理；`prefetch` 的形状与真引擎一致（`missing_count`）。
    """
    metrics = _metrics(total_return, max_drawdown)
    if missing is not None:
        metrics["prefetch"] = {"missing_count": missing}
    return metrics


class SegmentGenerationTest(unittest.TestCase):
    def test_splits_and_truncates_last_segment(self) -> None:
        segments = wf.generate_segments("2023-01-01", "2024-01-01", 6, 3)
        self.assertEqual([item["label"] for item in segments], [
            "2023-01-01_2023-07-01",
            "2023-04-01_2023-10-01",
            "2023-07-01_2024-01-01",
            "2023-10-01_2024-01-01",   # 末段被截到 --end
        ])
        self.assertEqual(segments[-1]["end"], "2024-01-01")
        for item in segments:
            self.assertLess(item["start"], item["end"])
            self.assertLessEqual(item["end"], "2024-01-01")
            start = date.fromisoformat(item["start"])
            stop = date.fromisoformat(item["end"])
            self.assertGreaterEqual((stop - start).days, wf.MIN_SEGMENT_DAYS)

    def test_default_range_is_fifteen_segments(self) -> None:
        notes: list[str] = []
        segments = wf.generate_segments("2023-01-01", "2026-11-01",
                                        on_warning=notes.append)
        self.assertEqual(len(segments), 15)
        self.assertEqual(segments[0],
                         {"label": "2023-01-01_2023-07-01",
                          "start": "2023-01-01", "end": "2023-07-01"})
        self.assertEqual(segments[-1],
                         {"label": "2026-07-01_2026-11-01",
                          "start": "2026-07-01", "end": "2026-11-01"})
        # 2026-10-01 那段被截到 2026-11-01 只剩 31 天 → 跳过并 warning。
        self.assertEqual(len(notes), 1)
        self.assertIn("2026-10-01_2026-11-01", notes[0])
        self.assertIn("跳过", notes[0])
        for item in segments:
            self.assertLessEqual(item["end"], "2026-11-01")

    def test_month_end_alignment(self) -> None:
        self.assertEqual(wf.add_months(date(2023, 1, 31), 1), date(2023, 2, 28))
        self.assertEqual(wf.add_months(date(2024, 1, 31), 1), date(2024, 2, 29))
        self.assertEqual(wf.add_months(date(2023, 3, 31), 1), date(2023, 4, 30))
        self.assertEqual(wf.add_months(date(2023, 12, 31), 2), date(2024, 2, 29))
        self.assertEqual(wf.add_months(date(2023, 1, 15), 13), date(2024, 2, 15))
        # 段边界沿用同一条「月末对齐」规则：1-31 起的段，段尾是 4-30。
        segments = wf.generate_segments("2023-01-31", "2023-07-30", 3, 3)
        self.assertEqual([item["label"] for item in segments],
                         ["2023-01-31_2023-04-30", "2023-04-30_2023-07-30"])

    def test_short_segment_is_skipped_with_warning(self) -> None:
        notes: list[str] = []
        segments = wf.generate_segments("2023-01-01", "2023-02-15", 6, 3,
                                        on_warning=notes.append)
        self.assertEqual(segments, [])
        self.assertEqual(len(notes), 1)
        self.assertIn("45", notes[0])

    def test_accepts_date_objects(self) -> None:
        segments = wf.generate_segments(date(2023, 1, 1), date(2023, 7, 1), 3, 3)
        self.assertEqual([item["start"] for item in segments],
                         ["2023-01-01", "2023-04-01"])

    def test_rejects_bad_parameters(self) -> None:
        for kwargs in (
                {"segment_months": 0},
                {"segment_months": -1},
                {"step_months": 0},
        ):
            with self.assertRaises(wf.WalkForwardError):
                wf.generate_segments("2023-01-01", "2024-01-01", **kwargs)
        with self.assertRaises(wf.WalkForwardError):
            wf.generate_segments("2024-01-01", "2023-01-01")
        with self.assertRaises(wf.WalkForwardError):
            wf.generate_segments("2023-13-01", "2024-01-01")
        with self.assertRaises(wf.WalkForwardError):
            wf.generate_segments("2023-01-01", "2024-01-01", "abc")


class SegmentConfigTest(unittest.TestCase):
    def test_mirrors_regime_ab_config(self) -> None:
        config = wf.segment_config(["000001", "600519"],
                                   "2023-01-01", "2023-07-01")
        self.assertEqual(config["start_date"], "2023-01-01")
        self.assertEqual(config["end_date"], "2023-07-01")
        self.assertEqual(config["universe"], ["000001", "600519"])
        self.assertEqual(config["initial_cash"], 5600.0)
        self.assertEqual(config["top_n"], 3)
        self.assertEqual(config["risk_overrides"], {"max_stocks": 5})
        self.assertFalse(config["prefetch_write"])
        self.assertFalse(config["market_regime"])
        self.assertEqual(config["selection_rank"], "score")
        self.assertNotIn("selection_random_seed", config)

    def test_mode_on_and_random_seed(self) -> None:
        config = wf.segment_config(["000001"], "2023-01-01", "2023-07-01",
                                   mode="on", selection_rank="random",
                                   selection_seed=7)
        self.assertTrue(config["market_regime"])
        self.assertEqual(config["selection_rank"], "random")
        self.assertEqual(config["selection_random_seed"], 7)

    def test_risk_override_merges_and_wins(self) -> None:
        config = wf.segment_config(["000001"], "2023-01-01", "2023-07-01",
                                   max_stocks=3,
                                   extra_risk={"intraday_stops": True,
                                               "max_stocks": 2})
        self.assertTrue(config["risk_overrides"]["intraday_stops"])
        self.assertEqual(config["risk_overrides"]["max_stocks"], 2)

    def test_rejects_config_level_override(self) -> None:
        with self.assertRaises(ab.RegimeAbError):
            wf.segment_config(["000001"], "2023-01-01", "2023-07-01",
                              extra_risk={"market_regime": True})

    def test_default_label_summarizes_rank_and_risk(self) -> None:
        self.assertEqual(wf.default_label("score"), "score|max_stocks=5")
        self.assertEqual(
            wf.default_label("random", {"intraday_stops": True}, max_stocks=3),
            "random|intraday_stops=true,max_stocks=3")


class RunSegmentsTest(unittest.TestCase):
    def test_each_segment_gets_its_own_dates(self) -> None:
        seen: list[dict] = []
        segments = wf.generate_segments("2023-01-01", "2023-07-01", 3, 3)

        def runner(config, task_id):
            seen.append(config)
            return {"metrics": _metrics()}

        records = wf.run_segments(["000001"], segments, runner=runner)
        self.assertEqual([r["label"] for r in records],
                         [s["label"] for s in segments])
        self.assertEqual([c["start_date"] for c in seen],
                         ["2023-01-01", "2023-04-01"])
        self.assertEqual([c["end_date"] for c in seen],
                         ["2023-04-01", "2023-07-01"])
        for record in records:
            self.assertNotIn("error", record)
            self.assertEqual(record["ret"], 10.0)
            self.assertEqual(record["dd"], -8.0)
            self.assertEqual(record["trades"], 12)
            self.assertEqual(record["sharpe"], 0.8)
            self.assertIsNone(record["bars_missing"])
            self.assertIsNone(record["lot_skips"])
            self.assertEqual(record["config_label"], "score|max_stocks=5")

    def test_lot_skips_are_summed_from_metrics(self) -> None:
        """一手门槛与现金不足分开记，报告里合成一个数：它们对策略是同一件事。"""
        segments = wf.generate_segments("2023-01-01", "2023-04-01", 3, 3)

        def runner(config, task_id):
            metrics = _metrics()
            metrics.update({"lot_size_skips": 7, "cash_skips": 2})
            return {"metrics": metrics}

        records = wf.run_segments(["000001"], segments, runner=runner)
        self.assertEqual(records[0]["lot_skips"], 9)

    def test_lot_skips_only_one_counter_still_counts(self) -> None:
        segments = wf.generate_segments("2023-01-01", "2023-04-01", 3, 3)

        def runner(config, task_id):
            metrics = _metrics()
            metrics["cash_skips"] = 4
            return {"metrics": metrics}

        records = wf.run_segments(["000001"], segments, runner=runner)
        self.assertEqual(records[0]["lot_skips"], 4)

    def test_lot_skips_none_when_metrics_missing(self) -> None:
        self.assertIsNone(wf._lot_skips({}))
        self.assertIsNone(wf._lot_skips({"metrics": None}))
        self.assertEqual(wf._lot_skips({"metrics": {"lot_size_skips": 3}}), 3)

    def test_entries_sink_gets_each_segment_orders(self) -> None:
        """成交明细按段交给 sink：复盘「买了什么、为什么卖」只靠这一路。"""
        segments = wf.generate_segments("2023-01-01", "2023-07-01", 3, 3)
        orders = [{"date": "2023-02-01", "side": "buy", "code": "000001"}]
        seen: list[tuple] = []

        def runner(config, task_id):
            return {"metrics": _metrics(), "orders": orders}

        wf.run_segments(["000001"], segments, runner=runner,
                        entries_sink=lambda label, rows: seen.append((label, rows)))
        self.assertEqual([label for label, _ in seen],
                         [s["label"] for s in segments])
        self.assertEqual(seen[0][1], orders)

    def test_entries_sink_skips_failed_segment(self) -> None:
        """失败段没有成交，不能给 sink 喂一个空列表冒充「这段没交易」。"""
        segments = wf.generate_segments("2023-01-01", "2023-07-01", 3, 3)
        calls = {"n": 0}
        seen: list[str] = []

        def runner(config, task_id):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            return {"metrics": _metrics(), "orders": []}

        wf.run_segments(["000001"], segments, runner=runner,
                        entries_sink=lambda label, rows: seen.append(label))
        self.assertEqual(seen, [segments[1]["label"]])

    def test_entries_sink_absent_orders_uses_empty_list(self) -> None:
        segments = wf.generate_segments("2023-01-01", "2023-04-01", 3, 3)
        seen: list[list] = []

        def runner(config, task_id):
            return {"metrics": _metrics()}

        wf.run_segments(["000001"], segments, runner=runner,
                        entries_sink=lambda label, rows: seen.append(rows))
        self.assertEqual(seen, [[]])

    def test_single_failure_does_not_stop_the_batch(self) -> None:
        calls = {"n": 0}
        segments = wf.generate_segments("2023-01-01", "2024-01-01", 3, 3)

        def runner(config, task_id):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("boom")
            return {"metrics": _metrics()}

        records = wf.run_segments(["000001"], segments, runner=runner)
        self.assertEqual(len(records), 4)
        self.assertNotIn("error", records[0])
        self.assertEqual(set(records[1]), {"label", "error"})
        self.assertIn("boom", records[1]["error"])
        self.assertNotIn("error", records[2])

    def test_bad_result_becomes_error_record(self) -> None:
        records = wf.run_segments(
            ["000001"], wf.generate_segments("2023-01-01", "2023-07-01", 3, 3),
            runner=lambda config, task_id: "not-a-dict")
        self.assertEqual(len(records), 2)
        self.assertTrue(all("error" in record for record in records))

    def test_on_record_callback_fires_per_segment(self) -> None:
        got: list[dict] = []
        wf.run_segments(["000001"],
                        wf.generate_segments("2023-01-01", "2023-07-01", 3, 3),
                        runner=lambda c, t: {"metrics": _metrics()},
                        on_record=got.append)
        self.assertEqual(len(got), 2)


class WalkForwardSummarizeTest(unittest.TestCase):
    def test_sample_stats_and_win_rate(self) -> None:
        sample = [10.0, 5.0, -2.0, 3.0]
        summary = wf.summarize([{"ret": ret} for ret in sample])
        self.assertEqual(summary["n"], 4)
        self.assertEqual(summary["mean"], 4.0)
        self.assertEqual(summary["min"], -2.0)
        self.assertEqual(summary["max"], 10.0)
        self.assertEqual(summary["win_rate"], 0.75)   # 3/4 > 0
        self.assertEqual(summary["errors"], 0)
        # sd 是样本标准差（n-1）；总体标准差是 4.30，两者必须区分得开。
        self.assertEqual(summary["sd"], round(statistics.stdev(sample), 2))
        self.assertEqual(summary["sd"], 4.97)
        self.assertNotEqual(summary["sd"], round(statistics.pstdev(sample), 2))

    def test_ignores_error_rows_and_missing_values(self) -> None:
        summary = wf.summarize([
            {"label": "a", "ret": 4.0},
            {"label": "b", "error": "boom"},
            {"label": "c", "ret": None},
            {"label": "d", "ret": float("nan")},
            {"label": "e", "ret": 8.0},
        ])
        self.assertEqual(summary["n"], 2)
        self.assertEqual(summary["mean"], 6.0)
        self.assertEqual(summary["errors"], 1)

    def test_single_sample_has_no_stdev(self) -> None:
        summary = wf.summarize([{"ret": 4.0}])
        self.assertEqual(summary["n"], 1)
        self.assertIsNone(summary["sd"])

    def test_empty_input_does_not_divide_by_zero(self) -> None:
        summary = wf.summarize([])
        self.assertEqual(summary["n"], 0)
        self.assertEqual(summary["errors"], 0)
        for key in ("mean", "sd", "min", "max", "win_rate", "dd_mean",
                    "sharpe_mean", "calmar_mean"):
            self.assertIsNone(summary[key])

    def test_risk_columns_average_over_segments(self) -> None:
        summary = wf.summarize([
            {"ret": 10.0, "dd": 5.0, "sharpe": 1.0},
            {"ret": -2.0, "dd": 10.0, "sharpe": -0.5},
            {"ret": 4.0, "dd": 0.0},                 # dd=0 跳过 calmar，sharpe 缺失也跳过
            {"ret": 2.0},                             # 两个字段都缺
        ])
        self.assertEqual(summary["n"], 4)
        self.assertEqual(summary["dd_mean"], 5.0)     # (5 + 10 + 0) / 3
        self.assertEqual(summary["sharpe_mean"], 0.25)  # (1.0 + -0.5) / 2
        # calmar = ret/dd，dd=0 的段被跳过：(2.0 + -0.2) / 2
        self.assertEqual(summary["calmar_mean"], 0.9)


class PairedDiffTest(unittest.TestCase):
    def test_pairs_by_label_and_positive_ratio(self) -> None:
        a_rows = [{"label": "s1", "ret": 10.0},
                  {"label": "s2", "ret": 5.0},
                  {"label": "s3", "ret": -2.0}]
        b_rows = [{"label": "s1", "ret": 4.0},
                  {"label": "s2", "ret": 8.0},
                  {"label": "s3", "ret": 1.0}]
        diff = wf.paired_diff(a_rows, b_rows)
        self.assertEqual(diff["n"], 3)
        self.assertEqual(diff["skipped"], 0)
        self.assertEqual(diff["mean_diff"], 0.0)          # 6 + (-3) + (-3)
        self.assertEqual(diff["positive_ratio"], 0.3333)  # 1/3，差值 0 不算正
        self.assertEqual(diff["worst_diff"], -3.0)
        self.assertEqual(diff["best_diff"], 6.0)
        self.assertEqual(diff["sd_diff"],
                         round(statistics.stdev([6.0, -3.0, -3.0]), 2))

    def test_skips_labels_present_on_only_one_side(self) -> None:
        a_rows = [{"label": "s1", "ret": 10.0}, {"label": "s2", "ret": 5.0}]
        b_rows = [{"label": "s2", "ret": 8.0}, {"label": "s3", "ret": 1.0}]
        diff = wf.paired_diff(a_rows, b_rows)
        self.assertEqual(diff["n"], 1)
        self.assertEqual(diff["skipped"], 2)   # s1 只在 a、s3 只在 b
        self.assertEqual(diff["mean_diff"], -3.0)
        self.assertEqual(diff["positive_ratio"], 0.0)

    def test_error_rows_are_not_paired(self) -> None:
        a_rows = [{"label": "s1", "ret": 10.0}, {"label": "s2", "error": "boom"}]
        b_rows = [{"label": "s1", "ret": 4.0}, {"label": "s2", "ret": 3.0}]
        diff = wf.paired_diff(a_rows, b_rows)
        self.assertEqual(diff["n"], 1)
        self.assertEqual(diff["skipped"], 1)
        self.assertEqual(diff["mean_diff"], 6.0)

    def test_empty_input_returns_zero_without_raising(self) -> None:
        diff = wf.paired_diff([], [])
        self.assertEqual(diff["n"], 0)
        self.assertEqual(diff["skipped"], 0)
        for key in ("mean_diff", "sd_diff", "positive_ratio",
                    "worst_diff", "best_diff"):
            self.assertIsNone(diff[key])

    def test_field_parameter_compares_drawdown(self) -> None:
        # 回撤用同一个差分函数，但方向反着读：负的 mean_diff = 本次回撤更小。
        a_rows = [{"label": "s1", "ret": 10.0, "dd": 5.0},
                  {"label": "s2", "ret": -2.0, "dd": 8.0}]
        b_rows = [{"label": "s1", "ret": 4.0, "dd": 9.0},
                  {"label": "s2", "ret": 1.0, "dd": 6.0}]
        diff = wf.paired_diff(a_rows, b_rows, "dd")
        self.assertEqual(diff["n"], 2)
        self.assertEqual(diff["mean_diff"], -1.0)          # (-4 + 2) / 2
        self.assertEqual(diff["positive_ratio"], 0.5)
        self.assertEqual(diff["best_diff"], 2.0)
        self.assertEqual(diff["worst_diff"], -4.0)

    def test_field_parameter_ignores_rows_missing_that_field(self) -> None:
        a_rows = [{"label": "s1", "ret": 10.0, "dd": 5.0},
                  {"label": "s2", "ret": 1.0, "dd": 3.0}]
        b_rows = [{"label": "s1", "ret": 4.0, "dd": 7.0}, {"label": "s2", "ret": 2.0}]
        diff = wf.paired_diff(a_rows, b_rows, "dd")
        self.assertEqual(diff["n"], 1)
        self.assertEqual(diff["mean_diff"], -2.0)
        self.assertEqual(diff["skipped"], 1)   # s2 在基线里没有 dd


class FormatTest(unittest.TestCase):
    def test_summary_table_is_right_aligned_with_headers(self) -> None:
        table = wf.format_summary(wf.summarize([{"ret": 4.0}, {"ret": 6.0}]))
        lines = table.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("ret_mean", lines[0])
        self.assertIn("win_rate", lines[0])
        self.assertIn("+5.00", lines[2])
        self.assertIn("100.0%", lines[2])

    def test_summary_table_handles_empty_summary(self) -> None:
        lines = wf.format_summary(wf.summarize([])).splitlines()
        self.assertIn("ret_mean", lines[0])
        self.assertIn("-", lines[2])

    def test_paired_table_with_title(self) -> None:
        table = wf.format_paired_diff(
            wf.paired_diff([{"label": "s1", "ret": 10.0}],
                           [{"label": "s1", "ret": 4.0}]),
            title="配对差分")
        lines = table.splitlines()
        self.assertIn("配对差分", lines[0])
        self.assertIn("mean_diff", lines[1])
        self.assertIn("+6.00", lines[-1])


class WalkForwardCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="walk_forward_test_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.codes_path = os.path.join(self.tmp, "codes.txt")
        with open(self.codes_path, "w", encoding="utf-8") as handle:
            handle.write("000001\n600519\n")
        self.out_path = os.path.join(self.tmp, "wf.jsonl")
        self.log_path = os.path.join(self.tmp, "wf.log")

    def _run(self, argv: list[str]):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = wf.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def _base(self, *extra: str) -> list[str]:
        return ["--codes-file", self.codes_path, "--out", self.out_path, *extra]

    def _records(self) -> list[dict]:
        with open(self.out_path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def test_missing_out_and_codes_file_are_rc2(self) -> None:
        code, _, _ = self._run(["--codes-file", self.codes_path])
        self.assertEqual(code, 2)
        code, _, _ = self._run(["--out", self.out_path])
        self.assertEqual(code, 2)

    def test_bad_window_parameters_are_rc2(self) -> None:
        for argv, needle in (
                (["--segment-months", "0"], "segment_months"),
                (["--step-months", "0"], "step_months"),
                (["--start", "2024-01-01", "--end", "2023-01-01"], "--start"),
        ):
            code, _, stderr = self._run(self._base(*argv))
            self.assertEqual(code, 2, argv)
            self.assertIn(needle, stderr)

    def test_config_level_risk_override_is_rc2(self) -> None:
        code, _, stderr = self._run(self._base(
            "--risk-override", "market_regime=true"))
        self.assertEqual(code, 2)
        self.assertIn("--modes on", stderr)

    def test_compare_missing_file_is_rc2_and_leaves_out_untouched(self) -> None:
        code, _, stderr = self._run(self._base(
            "--compare", os.path.join(self.tmp, "nope.jsonl")))
        self.assertEqual(code, 2)
        self.assertIn("compare", stderr)
        self.assertFalse(os.path.exists(self.out_path))

    def test_compare_malformed_line_is_rc2(self) -> None:
        bad = os.path.join(self.tmp, "bad.jsonl")
        with open(bad, "w", encoding="utf-8") as handle:
            handle.write("[1, 2]\n")
        code, _, stderr = self._run(self._base("--compare", bad))
        self.assertEqual(code, 2)
        self.assertIn("第 1 行", stderr)

    def test_orders_flag_writes_orders_jsonl(self) -> None:
        """`--orders` 把每段成交流水单独落盘，且不影响 --out 的行结构。"""
        orders_path = os.path.join(self.tmp, "orders.jsonl")
        first = [{"date": "2023-02-01", "side": "buy", "code": "000001"}]
        with mock.patch.object(wf, "BacktestEngine") as engine_cls:
            engine_cls.return_value.run.side_effect = [
                {"metrics": _metrics(10.0, -8.0), "orders": first},
                {"metrics": _metrics(2.0, -3.0), "orders": []},
            ]
            code, _, _ = self._run(self._base(
                "--start", "2023-01-01", "--end", "2023-07-01",
                "--segment-months", "3", "--step-months", "3",
                "--orders", orders_path))
        self.assertEqual(code, 0)
        with open(orders_path, encoding="utf-8") as handle:
            rows = [json.loads(line) for line in handle if line.strip()]
        self.assertEqual([r["label"] for r in rows],
                         ["2023-01-01_2023-04-01", "2023-04-01_2023-07-01"])
        self.assertEqual(rows[0]["orders"], first)
        self.assertEqual(rows[1]["orders"], [])

    def test_orders_same_path_as_out_is_rc2(self) -> None:
        code, _, stderr = self._run(self._base("--orders", self.out_path))
        self.assertEqual(code, 2)
        self.assertIn("--orders", stderr)

    def test_orders_same_path_as_codes_file_is_rc2(self) -> None:
        code, _, stderr = self._run(self._base("--orders", self.codes_path))
        self.assertEqual(code, 2)
        self.assertIn("--orders", stderr)

    def test_happy_path_writes_two_segments(self) -> None:
        with mock.patch.object(wf, "BacktestEngine") as engine_cls:
            engine_cls.return_value.run.side_effect = [
                {"metrics": _metrics(10.0, -8.0)},
                {"metrics": _metrics(2.0, -3.0)},
            ]
            code, stdout, stderr = self._run(self._base(
                "--start", "2023-01-01", "--end", "2023-07-01",
                "--segment-months", "3", "--step-months", "3",
                "--risk-override", "intraday_stops=true"))

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        records = self._records()
        self.assertEqual([r["label"] for r in records],
                         ["2023-01-01_2023-04-01", "2023-04-01_2023-07-01"])
        self.assertEqual([r["ret"] for r in records], [10.0, 2.0])
        self.assertEqual(records[0]["config_label"],
                         "score|intraday_stops=true,max_stocks=5")

        configs = [call.args[0] for call in engine_cls.call_args_list]
        self.assertEqual([c["start_date"] for c in configs],
                         ["2023-01-01", "2023-04-01"])
        self.assertEqual([c["end_date"] for c in configs],
                         ["2023-04-01", "2023-07-01"])
        for config in configs:
            self.assertEqual(config["universe"], ["000001", "600519"])
            self.assertEqual(config["initial_cash"], 5600.0)
            self.assertFalse(config["prefetch_write"])
            self.assertFalse(config["market_regime"])
            self.assertIs(config["risk_overrides"]["intraday_stops"], True)
            self.assertEqual(config["risk_overrides"]["max_stocks"], 5)

        self.assertIn("ret_mean", stdout)
        self.assertIn("2023-01-01_2023-04-01", stdout)

    def test_single_segment_failure_keeps_rc0(self) -> None:
        with mock.patch.object(wf, "BacktestEngine") as engine_cls:
            engine_cls.return_value.run.side_effect = [
                RuntimeError("boom"),
                {"metrics": _metrics()},
            ]
            code, _, _ = self._run(self._base(
                "--start", "2023-01-01", "--end", "2023-07-01",
                "--segment-months", "3", "--step-months", "3"))

        self.assertEqual(code, 0)
        records = self._records()
        self.assertEqual(len(records), 2)
        self.assertEqual(set(records[0]), {"label", "error"})
        self.assertIn("boom", records[0]["error"])
        self.assertNotIn("error", records[1])
        with open(self.log_path, encoding="utf-8") as handle:
            log_text = handle.read()
        self.assertIn("开始", log_text)
        self.assertIn("失败 1", log_text)

    def test_compare_prints_paired_diff(self) -> None:
        baseline = os.path.join(self.tmp, "baseline.jsonl")
        with open(baseline, "w", encoding="utf-8") as handle:
            for label, ret in (("2023-01-01_2023-04-01", 4.0),
                               ("2023-04-01_2023-07-01", 2.0)):
                handle.write(json.dumps({"label": label, "ret": ret}) + "\n")
        with mock.patch.object(wf, "BacktestEngine") as engine_cls:
            engine_cls.return_value.run.side_effect = [
                {"metrics": _metrics(10.0, -8.0)},
                {"metrics": _metrics(2.0, -3.0)},
            ]
            code, stdout, _ = self._run(self._base(
                "--start", "2023-01-01", "--end", "2023-07-01",
                "--segment-months", "3", "--step-months", "3",
                "--compare", baseline))

        self.assertEqual(code, 0)
        self.assertIn("mean_diff", stdout)
        self.assertIn("positive_ratio", stdout)
        self.assertIn("+3.00", stdout)     # (10-4) + (2-2) → 均值 3
        self.assertEqual(len(self._records()), 2)   # 对照行不会被并进 --out

    def test_selection_seed_and_label_reach_records(self) -> None:
        with mock.patch.object(wf, "BacktestEngine") as engine_cls:
            engine_cls.return_value.run.side_effect = [
                {"metrics": _metrics()}, {"metrics": _metrics()}]
            code, _, _ = self._run(self._base(
                "--start", "2023-01-01", "--end", "2023-07-01",
                "--segment-months", "3", "--step-months", "3",
                "--selection-rank", "random", "--selection-seed", "11",
                "--label", "seed11"))
        self.assertEqual(code, 0)
        records = self._records()
        self.assertTrue(all(r["config_label"] == "seed11" for r in records))
        config = engine_cls.call_args_list[0].args[0]
        self.assertEqual(config["selection_rank"], "random")
        self.assertEqual(config["selection_random_seed"], 11)

    def test_risk_override_parser_is_reused(self) -> None:
        self.assertIs(wf.parse_risk_overrides, ab.parse_risk_overrides)
        self.assertEqual(wf.parse_risk_overrides(["buy_score_threshold=0.55"]),
                         {"buy_score_threshold": 0.55})


class WalkForwardVerificationTest(unittest.TestCase):
    """`_run_verification` 直接单测：不跑回测，只喂一份 JSONL。

    钉死「体检是跑批的附加动作」这条契约：干净批次不往 stdout 写一个字、可疑
    批次打印表格 + 一行 `WARNING`、文件读不了或体检器抛异常都只 warning 且
    返回 0（体检不许把一整批回测拖成失败，也不许改退出码）。
    """

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="walk_forward_verify_test_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.out_path = os.path.join(self.tmp, "wf.jsonl")

    def _band(self, rows) -> str:
        with open(self.out_path, "w", encoding="utf-8", newline="\n") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        return self.out_path

    def _run(self, path: str | None = None, log_fh=None, *,
             mad_z=bv.DEFAULT_MAD_Z, floor=bv.DEFAULT_FLOOR):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            count = wf._run_verification(path or self.out_path, log_fh,
                                         mad_z=mad_z, floor=floor)
        return count, stdout.getvalue(), stderr.getvalue()

    def test_clean_band_returns_zero_and_prints_nothing(self) -> None:
        self._band([{"label": f"s{i}", "ret": ret, "dd": -5.0, "trades": 12}
                    for i, ret in enumerate([5.0, 5.2, 5.3, 5.5, 6.0])])
        count, stdout, stderr = self._run()
        self.assertEqual(count, 0)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "")

    def test_suspects_print_table_and_warning(self) -> None:
        """用真实事故的数字：+5.33 的一片里混进 −54.56 那一格。"""
        self._band([
            {"label": "seg-a", "ret": 5.33, "dd": -6.0, "trades": 12},
            {"label": "seg-b", "ret": 5.10, "dd": -7.0, "trades": 9},
            {"label": "seg-c", "ret": 5.60, "dd": -5.0, "trades": 11},
            {"label": "seg-bad", "ret": -54.56, "dd": -60.0, "trades": 3},
        ])
        count, stdout, stderr = self._run()
        self.assertEqual(count, 1)
        self.assertIn("seg-bad", stdout)
        self.assertIn("-54.56", stdout)
        self.assertIn("below_floor", stdout)
        self.assertIn(wf.VERIFY_WARNING.format(count=1), stdout)
        self.assertNotIn("seg-a", stdout)     # 干净段不刷屏
        self.assertEqual(stderr, "")

    def test_missing_file_is_swallowed_without_traceback(self) -> None:
        missing = os.path.join(self.tmp, "nope.jsonl")
        count, stdout, stderr = self._run(missing)
        self.assertEqual(count, 0)
        self.assertEqual(stdout, "")
        self.assertIn("体检失败", stderr)
        self.assertIn("nope.jsonl", stderr)
        self.assertNotIn("Traceback", stderr)

    def test_verifier_exception_is_swallowed(self) -> None:
        self._band([{"label": "s1", "ret": 5.0}])
        with mock.patch.object(wf.backtest_verify, "find_suspects",
                               side_effect=RuntimeError("boom")):
            count, stdout, stderr = self._run()
        self.assertEqual(count, 0)
        self.assertEqual(stdout, "")
        self.assertIn("boom", stderr)
        self.assertNotIn("Traceback", stderr)

    def test_mad_z_zero_disables_the_mad_criterion(self) -> None:
        """`0` 与 `None` 同义（体检器口径）：关掉后这一批没有判据命中。"""
        self._band([{"label": "ok-1", "ret": 5.0},
                    {"label": "ok-2", "ret": 5.2},
                    {"label": "ok-3", "ret": 5.3},
                    {"label": "ok-4", "ret": 5.5},
                    {"label": "ok-5", "ret": 6.0},
                    {"label": "spike", "ret": 40.0}])
        flagged, _, _ = self._run(mad_z=bv.DEFAULT_MAD_Z)
        disabled, stdout, _ = self._run(mad_z=0.0)
        self.assertEqual(flagged, 1)      # 40.0 的稳健 z 远大于 4
        self.assertEqual(disabled, 0)     # 关掉 MAD 后没有别的判据命中
        self.assertEqual(stdout, "")

    def test_floor_threshold_is_passed_through(self) -> None:
        """`--verify-floor` 原样传给 find_suspects；`None` 表示关掉这条。"""
        self._band([{"label": "a", "ret": -36.0},
                    {"label": "b", "ret": -36.2},
                    {"label": "c", "ret": -36.4}])
        with_floor, stdout, _ = self._run(mad_z=0.0, floor=-35.0)
        without_floor, quiet, _ = self._run(mad_z=0.0, floor=None)
        self.assertEqual(with_floor, 3)       # 三个都低于 −35
        self.assertEqual(without_floor, 0)    # MAD 也关了 → 没有判据命中
        self.assertIn("below_floor", stdout)
        self.assertEqual(quiet, "")

    def test_log_gets_a_timestamped_verification_block(self) -> None:
        self._band([{"label": "seg-a", "ret": 5.33},
                    {"label": "seg-b", "ret": 5.10},
                    {"label": "seg-bad", "ret": -54.56}])
        log = io.StringIO()
        count, _, _ = self._run(log_fh=log)
        self.assertEqual(count, 1)
        text = log.getvalue()
        self.assertIn("体检（--verify，", text)   # 带时间戳的表头行
        self.assertIn("seg-bad", text)
        self.assertIn("below_floor", text)
        self.assertIn(wf.VERIFY_WARNING.format(count=1), text)
        header = [line for line in text.splitlines() if "体检（--verify，" in line]
        self.assertEqual(len(header), 1)
        self.assertRegex(header[0], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2} ")

    def test_clean_band_still_logs_the_check(self) -> None:
        """stdout 安静，但日志要留下「体检跑过」的证据。"""
        self._band([{"label": "s1", "ret": 5.0}, {"label": "s2", "ret": 5.2},
                    {"label": "s3", "ret": 5.4}])
        log = io.StringIO()
        count, stdout, _ = self._run(log_fh=log)
        self.assertEqual(count, 0)
        self.assertEqual(stdout, "")
        self.assertIn("未发现可疑格子", log.getvalue())


class RotationOverrideTest(unittest.TestCase):
    """`--rotation`：换手旋钮走顶层 config['rotation']，不能混进 risk_overrides。"""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="walk_forward_rotation_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.codes_path = os.path.join(self.tmp, "codes.txt")
        with open(self.codes_path, "w", encoding="utf-8") as handle:
            handle.write("000001\n")
        self.out_path = os.path.join(self.tmp, "wf.jsonl")

    def _run(self, *extra: str):
        stdout, stderr = io.StringIO(), io.StringIO()
        argv = ["--codes-file", self.codes_path, "--out", self.out_path, *extra]
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = wf.main(argv)
        return code, stderr.getvalue()

    def test_segment_config_carries_rotation_only_when_given(self) -> None:
        plainer = wf.segment_config(["000001"], "2024-01-01", "2024-04-01")
        self.assertNotIn("rotation", plainer)

        tuned = wf.segment_config(["000001"], "2024-01-01", "2024-04-01",
                                  rotation={"replace_weakest_gap": 0.15,
                                            "max_hold_days": 120})
        self.assertEqual(tuned["rotation"],
                         {"replace_weakest_gap": 0.15, "max_hold_days": 120})
        # 其余字段不受影响。
        self.assertEqual(tuned["risk_overrides"], plainer["risk_overrides"])

    def test_segment_config_rejects_non_dict_rotation(self) -> None:
        with self.assertRaises(wf.RegimeAbError):
            wf.segment_config(["000001"], "2024-01-01", "2024-04-01",
                              rotation="replace_weakest_gap=0.15")  # type: ignore[arg-type]

    def test_rotation_values_are_parsed_as_literals(self) -> None:
        parsed = wf.parse_risk_overrides(
            ["replace_weakest_gap=0.15", "max_hold_days=120",
             "enabled=true"])
        self.assertEqual(parsed, {"replace_weakest_gap": 0.15,
                                  "max_hold_days": 120, "enabled": True})

    def test_rotation_conflicting_with_risk_override_is_rc2(self) -> None:
        code, stderr = self._run(
            "--rotation", "replace_weakest_gap=0.15",
            "--risk-override", "replace_weakest_gap=0.15")
        self.assertEqual(code, 2)
        self.assertIn("replace_weakest_gap", stderr)

    def test_malformed_rotation_is_rc2(self) -> None:
        code, stderr = self._run("--rotation", "replace_weakest_gap")
        self.assertEqual(code, 2)
        self.assertIn("KEY=VALUE", stderr)

    def test_rotation_reaches_the_engine_config(self) -> None:
        """端到端：解析后的 rotation 原样进了每段的引擎配置。"""
        seen: list[dict] = []

        def fake_runner(config, task_id):
            seen.append(config)
            return {"orders": [], "nav": [], "metrics": {}}

        segments = wf.generate_segments("2024-01-01", "2024-07-01", 3, 3)
        wf.run_segments(["000001"], segments, rotation={"max_hold_days": 90},
                        runner=fake_runner)
        self.assertTrue(seen)
        for config in seen:
            self.assertEqual(config["rotation"], {"max_hold_days": 90})


class WalkForwardVerifyCliTest(unittest.TestCase):
    """`--verify` 的接线：开关没给绝不体检；给了也只报告，不重跑、不改退出码。"""

    TWO_SEGMENTS = ("--start", "2023-01-01", "--end", "2023-07-01",
                    "--segment-months", "3", "--step-months", "3")
    FOUR_SEGMENTS = ("--start", "2023-01-01", "--end", "2024-01-01",
                     "--segment-months", "3", "--step-months", "3")

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="walk_forward_verify_cli_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.codes_path = os.path.join(self.tmp, "codes.txt")
        with open(self.codes_path, "w", encoding="utf-8") as handle:
            handle.write("000001\n600519\n")
        self.out_path = os.path.join(self.tmp, "wf.jsonl")

    def _run(self, argv: list[str]):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = wf.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def _base(self, *extra: str) -> list[str]:
        return ["--codes-file", self.codes_path, "--out", self.out_path, *extra]

    def _records(self) -> list[dict]:
        with open(self.out_path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def test_verify_absent_never_calls_the_helper(self) -> None:
        with mock.patch.object(wf, "_run_verification") as helper, \
                mock.patch.object(wf, "BacktestEngine") as engine_cls:
            engine_cls.return_value.run.side_effect = [
                {"metrics": _metrics(10.0, -8.0)},
                {"metrics": _metrics(2.0, -3.0)}]
            code, stdout, stderr = self._run(self._base(*self.TWO_SEGMENTS))
        self.assertEqual(code, 0)
        helper.assert_not_called()
        self.assertNotIn("WARNING:", stdout)
        self.assertNotIn("体检", stdout)
        self.assertEqual(stderr, "")

    def test_verify_reports_suspects_and_keeps_rc0(self) -> None:
        with mock.patch.object(wf, "BacktestEngine") as engine_cls:
            engine_cls.return_value.run.side_effect = [
                {"metrics": _metrics(-54.56, -60.0)},
                {"metrics": _metrics(2.0, -3.0)},
                {"metrics": _metrics(3.0, -4.0)},
                {"metrics": _metrics(2.5, -3.5)}]
            code, stdout, stderr = self._run(self._base(
                *self.FOUR_SEGMENTS, "--verify"))
        self.assertEqual(code, 0)
        # 只跑 4 段：体检**不重跑**任何一段。
        self.assertEqual(engine_cls.return_value.run.call_count, 4)
        self.assertIn(wf.VERIFY_WARNING.format(count=1), stdout)
        self.assertIn("2023-01-01_2023-04-01", stdout)
        self.assertIn("below_floor", stdout)
        self.assertEqual(stderr, "")
        self.assertEqual(len(self._records()), 4)

    def test_verify_block_lands_in_the_explicit_log(self) -> None:
        log_path = os.path.join(self.tmp, "run.log")
        with mock.patch.object(wf, "BacktestEngine") as engine_cls:
            engine_cls.return_value.run.side_effect = [
                {"metrics": _metrics(-54.56, -60.0)},
                {"metrics": _metrics(2.0, -3.0)}]
            code, _, _ = self._run(self._base(
                *self.TWO_SEGMENTS, "--log", log_path, "--verify"))
        self.assertEqual(code, 0)
        with open(log_path, encoding="utf-8") as handle:
            log_text = handle.read()
        self.assertIn("体检（--verify，", log_text)
        self.assertIn("below_floor", log_text)
        self.assertIn(wf.VERIFY_WARNING.format(count=1), log_text)
        header = [line for line in log_text.splitlines()
                  if "体检（--verify，" in line]
        self.assertEqual(len(header), 1)
        self.assertRegex(header[0], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2} ")

    def test_verify_mad_z_non_numeric_is_rc2(self) -> None:
        code, _, stderr = self._run(self._base("--verify-mad-z", "abc"))
        self.assertEqual(code, 2)
        self.assertIn("--verify-mad-z", stderr)
        self.assertIn("需要数字", stderr)
        self.assertFalse(os.path.exists(self.out_path))   # 参数错不跑批

    def test_verify_mad_z_zero_ok_negative_rejected(self) -> None:
        with mock.patch.object(wf, "BacktestEngine") as engine_cls:
            engine_cls.return_value.run.side_effect = [
                {"metrics": _metrics(10.0, -8.0)},
                {"metrics": _metrics(2.0, -3.0)}]
            code, _, _ = self._run(self._base(
                *self.TWO_SEGMENTS, "--verify", "--verify-mad-z", "0"))
        self.assertEqual(code, 0)          # 0 = 关掉这条，是合法输入
        code, _, stderr = self._run(self._base("--verify-mad-z", "-1"))
        self.assertEqual(code, 2)
        self.assertIn("不能为负数", stderr)

    def test_verify_thresholds_reach_find_suspects(self) -> None:
        with mock.patch.object(wf.backtest_verify, "find_suspects",
                               wraps=wf.backtest_verify.find_suspects) as spy, \
                mock.patch.object(wf, "BacktestEngine") as engine_cls:
            engine_cls.return_value.run.side_effect = [
                {"metrics": _metrics(10.0, -8.0)},
                {"metrics": _metrics(2.0, -3.0)}]
            code, _, _ = self._run(self._base(
                *self.TWO_SEGMENTS, "--verify",
                "--verify-mad-z", "2.5", "--verify-floor", "-10"))
        self.assertEqual(code, 0)
        kwargs = spy.call_args.kwargs
        self.assertEqual(kwargs["mad_z"], 2.5)
        self.assertEqual(kwargs["floor"], -10.0)

    def test_verify_default_thresholds_match_the_verifier(self) -> None:
        """不给阈值时 == 人工跑一遍体检器（同样的 mad-z 与硬下限）。"""
        with mock.patch.object(wf.backtest_verify, "find_suspects",
                               wraps=wf.backtest_verify.find_suspects) as spy, \
                mock.patch.object(wf, "BacktestEngine") as engine_cls:
            engine_cls.return_value.run.side_effect = [
                {"metrics": _metrics(10.0, -8.0)},
                {"metrics": _metrics(2.0, -3.0)}]
            code, _, _ = self._run(self._base(*self.TWO_SEGMENTS, "--verify"))
        self.assertEqual(code, 0)
        kwargs = spy.call_args.kwargs
        self.assertEqual(kwargs["mad_z"], bv.DEFAULT_MAD_Z)
        self.assertEqual(kwargs["floor"], bv.DEFAULT_FLOOR)

    def test_verify_skipped_when_every_segment_failed(self) -> None:
        """全是 error 行的产物没有读数可体检，报「未发现可疑格子」只会误导。"""
        with mock.patch.object(wf, "_run_verification") as helper, \
                mock.patch.object(wf, "BacktestEngine") as engine_cls:
            engine_cls.return_value.run.side_effect = RuntimeError("boom")
            code, stdout, _ = self._run(self._base(
                *self.FOUR_SEGMENTS, "--verify"))
        self.assertEqual(code, 0)
        helper.assert_not_called()
        self.assertNotIn("WARNING:", stdout)
        records = self._records()
        self.assertEqual(len(records), 4)
        self.assertTrue(all("error" in record for record in records))

    def test_verify_failure_does_not_change_the_exit_code(self) -> None:
        with mock.patch.object(wf.backtest_verify, "find_suspects",
                               side_effect=RuntimeError("boom")), \
                mock.patch.object(wf, "BacktestEngine") as engine_cls:
            engine_cls.return_value.run.side_effect = [
                {"metrics": _metrics(10.0, -8.0)},
                {"metrics": _metrics(2.0, -3.0)}]
            code, _, stderr = self._run(self._base(
                *self.TWO_SEGMENTS, "--verify"))
        self.assertEqual(code, 0)
        self.assertIn("体检失败", stderr)
        self.assertNotIn("Traceback", stderr)


class CompleteBarsRecordTest(unittest.TestCase):
    """`run_segments(require_complete_bars=...)`：标记哪一条、stderr 打几行。

    直接调函数（不经 CLI）：CLI 的退出码聚合在 `CompleteBarsCliTest` 里单独验，
    这里只钉记录形状，两件事分开看，坏掉时一眼知道是哪一层。
    """

    SEGMENTS = (
        {"label": "2023-01-01_2023-04-01",
         "start": "2023-01-01", "end": "2023-04-01"},
        {"label": "2023-04-01_2023-07-01",
         "start": "2023-04-01", "end": "2023-07-01"},
    )

    def _run(self, missing_values, *, require: bool = True):
        pending = list(missing_values)

        def runner(config, task_id):
            return {"metrics": _metrics_with_missing(pending.pop(0))}

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            records = wf.run_segments(["000001"], list(self.SEGMENTS),
                                      runner=runner,
                                      require_complete_bars=require)
        return records, stderr.getvalue()

    def test_dirty_segment_is_marked_and_reported_once(self) -> None:
        records, stderr = self._run([0, 382])
        self.assertNotIn("incomplete", records[0])
        self.assertIs(records[1]["incomplete"], True)
        # 新键追加在最后：原成功行的键顺序不动（按位置解析的老消费方也不受影响）
        self.assertEqual(list(records[1])[-1], "incomplete")
        self.assertEqual(
            stderr,
            "[incomplete] label=2023-04-01_2023-07-01 bars_missing=382\n")

    def test_clean_batch_prints_nothing_and_adds_nothing(self) -> None:
        records, stderr = self._run([0, 0])
        self.assertEqual(stderr, "")
        for record in records:
            self.assertNotIn("incomplete", record)
            self.assertEqual(record["bars_missing"], 0)

    def test_disabled_check_leaves_records_and_stderr_alone(self) -> None:
        """关掉守卫 = 今天的行为：数字照写，但绝不落键、绝不打 stderr。"""
        records, stderr = self._run([0, 382], require=False)
        self.assertEqual(stderr, "")
        self.assertEqual([record["bars_missing"] for record in records],
                         [0, 382])
        self.assertTrue(all("incomplete" not in record for record in records))

    def test_failed_segment_is_not_marked(self) -> None:
        """失败段只有 label/error：没有 bars_missing 就是「不知道」，不是污染。"""

        def runner(config, task_id):
            raise RuntimeError("boom")

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            records = wf.run_segments(["000001"], list(self.SEGMENTS),
                                      runner=runner,
                                      require_complete_bars=True)
        self.assertEqual(len(records), 2)
        self.assertTrue(all("error" in record for record in records))
        self.assertTrue(all("incomplete" not in record for record in records))
        self.assertEqual(stderr.getvalue(), "")

    def test_bars_missing_is_zero_unless_a_positive_number(self) -> None:
        """缺键 / None / 非数字 / 非正数一律按 0：老 JSONL 不该被误判成污染。"""
        self.assertEqual(wf._bars_missing({"bars_missing": 382}), 382)
        self.assertEqual(wf._bars_missing({"bars_missing": "382"}), 382)
        for value in (None, 0, -5, "", "abc", True, float("nan"),
                      float("inf"), object()):
            self.assertEqual(wf._bars_missing({"bars_missing": value}), 0,
                             value)
        self.assertEqual(wf._bars_missing({}), 0)
        self.assertEqual(wf._bars_missing(None), 0)


class CompleteBarsCliTest(unittest.TestCase):
    """`--require-complete-bars` 的端到端契约（引擎 stub，不碰 Mongo）。

    统一跑三段：2023-01-01 → 2023-10-01，段长 3、步长 3，所以 label 依次是
    01-01_04-01 / 04-01_07-01 / 07-01_10-01。
    """

    SEGMENTS = ("--start", "2023-01-01", "--end", "2023-10-01",
                "--segment-months", "3", "--step-months", "3")

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="walk_forward_complete_bars_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.codes_path = os.path.join(self.tmp, "codes.txt")
        with open(self.codes_path, "w", encoding="utf-8") as handle:
            handle.write("000001\n600519\n")
        self.out_path = os.path.join(self.tmp, "wf.jsonl")

    def _run(self, missing_values, *extra: str):
        """跑一批三段；`missing_values[i]` 是第 i 段引擎上报的预取缺口。"""
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(wf, "BacktestEngine") as engine_cls:
            engine_cls.return_value.run.side_effect = [
                {"metrics": _metrics_with_missing(missing)}
                for missing in missing_values]
            with contextlib.redirect_stdout(stdout), \
                    contextlib.redirect_stderr(stderr):
                code = wf.main(["--codes-file", self.codes_path,
                                "--out", self.out_path,
                                *self.SEGMENTS, *extra])
        return code, stdout.getvalue(), stderr.getvalue(), engine_cls

    def _records(self) -> list[dict]:
        with open(self.out_path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def test_default_is_on(self) -> None:
        parser = wf._build_parser()
        self.assertEqual(wf.DEFAULT_REQUIRE_COMPLETE, "on")
        self.assertEqual(parser.get_default("require_complete_bars"), "on")

    def test_all_segments_complete_keep_records_and_rc_clean(self) -> None:
        code, stdout, stderr, engine = self._run([0, 0, 0])
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(engine.return_value.run.call_count, 3)
        records = self._records()
        self.assertEqual(len(records), 3)
        for record in records:
            self.assertNotIn("incomplete", record)
            self.assertEqual(record["bars_missing"], 0)
        # 干净行的键集合/顺序与历史逐字节一致（一个键都不多）
        self.assertEqual(list(records[0]), [
            "label", "start", "end", "sec", "ret", "dd", "trades", "sharpe",
            "bars_missing", "lot_skips", "config_label"])
        self.assertNotIn("incomplete", stdout)

    def test_contaminated_segment_marks_key_prints_and_exits_3(self) -> None:
        """默认（不给 flag）就是开：中段有缺口 → 打标 + stderr 一行 + rc 3。"""
        code, stdout, stderr, engine = self._run([0, 382, 0])
        self.assertEqual(code, 3)
        # 后面那一段照跑：整批跑完才折退出码，不能中途 abort
        self.assertEqual(engine.return_value.run.call_count, 3)
        records = self._records()
        self.assertEqual([record["label"] for record in records], [
            "2023-01-01_2023-04-01",
            "2023-04-01_2023-07-01",
            "2023-07-01_2023-10-01",
        ])
        self.assertNotIn("incomplete", records[0])
        self.assertIs(records[1]["incomplete"], True)
        self.assertNotIn("incomplete", records[2])
        self.assertEqual([record.get("ret") for record in records],
                         [10.0, 10.0, 10.0])      # 三段都有读数
        self.assertEqual(
            stderr,
            "[incomplete] label=2023-04-01_2023-07-01 bars_missing=382\n")
        self.assertIn('"incomplete": true', stdout)

    def test_missing_bars_missing_key_is_treated_as_complete(self) -> None:
        """老引擎/老产物没有 prefetch → 记录里 bars_missing 是 null，按 0 处理。"""
        code, stdout, stderr, _ = self._run([None, None, None])
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        records = self._records()
        self.assertEqual(len(records), 3)
        for record in records:
            self.assertIsNone(record["bars_missing"])
            self.assertNotIn("incomplete", record)
        self.assertNotIn("[incomplete]", stdout)

    def test_guard_off_ignores_missing_bars(self) -> None:
        code, stdout, stderr, _ = self._run(
            [0, 382, 0], "--require-complete-bars", "off")
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        records = self._records()
        self.assertEqual([record["bars_missing"] for record in records],
                         [0, 382, 0])
        self.assertTrue(all("incomplete" not in record for record in records))
        self.assertNotIn("incomplete", stdout)

    def test_explicit_on_matches_the_default(self) -> None:
        code, _, stderr, _ = self._run(
            [0, 382, 0], "--require-complete-bars", "on")
        self.assertEqual(code, 3)
        self.assertIn("[incomplete] label=2023-04-01_2023-07-01", stderr)

    def test_garbage_flag_value_is_rc2_before_touching_output(self) -> None:
        code, _, stderr, _ = self._run(
            [0, 0, 0], "--require-complete-bars", "maybe")
        self.assertEqual(code, 2)
        self.assertIn("--require-complete-bars", stderr)
        self.assertIn("invalid choice", stderr)
        self.assertFalse(os.path.exists(self.out_path))

    def test_help_lists_the_flag_without_crashing(self) -> None:
        """`--help` 里任何 `%` 都会被 argparse 当格式符 —— 帮助串只许出现 `%%`。"""
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = wf.main(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("--require-complete-bars", stdout.getvalue())


class WalkPrefilterTest(unittest.TestCase):
    """`--selection-prefilter-top` → `config["selection_prefilter_top"]`（纯函数层）。

    口径：None = **不落键**（默认配置形状与历史逐字节一致）；`0` 是合法值，照
    原样落 0（「显式不过滤」由引擎解释，脚本不替它二次翻译）；负数与非整数
    （含 bool）在拼配置时就抛 `RegimeAbError`，与 CLI 的 rc 2 同一个判据。
    """

    CODES = ["000001"]

    def _config(self, **kwargs) -> dict:
        return wf.segment_config(self.CODES, "2023-01-01", "2023-07-01", **kwargs)

    def test_default_config_has_no_prefilter_key(self) -> None:
        self.assertNotIn("selection_prefilter_top", self._config())

    def test_positive_value_is_written(self) -> None:
        config = self._config(selection_prefilter_top=10)
        self.assertEqual(config["selection_prefilter_top"], 10)

    def test_zero_is_written_as_explicit_no_filter(self) -> None:
        config = self._config(selection_prefilter_top=0)
        self.assertIn("selection_prefilter_top", config)
        self.assertEqual(config["selection_prefilter_top"], 0)

    def test_negative_is_rejected(self) -> None:
        with self.assertRaises(ab.RegimeAbError) as ctx:
            self._config(selection_prefilter_top=-1)
        self.assertIn("selection_prefilter_top", str(ctx.exception))

    def test_bool_is_rejected_not_treated_as_int(self) -> None:
        with self.assertRaises(ab.RegimeAbError):
            self._config(selection_prefilter_top=True)

    def test_run_segments_forwards_it_to_every_segment(self) -> None:
        seen: list[dict] = []

        def runner(config, task_id):
            seen.append(dict(config))
            return {"metrics": _metrics()}

        wf.run_segments(
            self.CODES, wf.generate_segments("2023-01-01", "2023-07-01", 3, 3),
            selection_prefilter_top=10, runner=runner)
        self.assertEqual(
            [config["selection_prefilter_top"] for config in seen], [10, 10])


class WalkPrefilterCliTest(unittest.TestCase):
    """端到端：预筛参数落进每段 config、回显在启动日志，边界值按 rc 2 挡住。"""

    ARGS = ("--start", "2023-01-01", "--end", "2023-07-01",
            "--segment-months", "3", "--step-months", "3")

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="walk_prefilter_test_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.codes_path = os.path.join(self.tmp, "codes.txt")
        with open(self.codes_path, "w", encoding="utf-8") as handle:
            handle.write("000001\n600519\n")
        self.out_path = os.path.join(self.tmp, "wf.jsonl")
        self.log_path = os.path.join(self.tmp, "wf.log")

    def _run(self, *extra: str):
        """跑两段，返回 (rc, stderr, 引擎配置列表, 启动日志首行)。"""
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(wf, "BacktestEngine") as engine_cls:
            engine_cls.return_value.run.side_effect = [
                {"metrics": _metrics()}, {"metrics": _metrics()}]
            with contextlib.redirect_stdout(stdout), \
                    contextlib.redirect_stderr(stderr):
                code = wf.main(["--codes-file", self.codes_path,
                                "--out", self.out_path,
                                "--log", self.log_path, *self.ARGS, *extra])
            configs = [call.args[0] for call in engine_cls.call_args_list]
        start_line = ""
        if os.path.exists(self.log_path):
            with open(self.log_path, encoding="utf-8") as handle:
                start_line = handle.readline()
        return code, stderr.getvalue(), configs, start_line

    def test_absent_by_default_keeps_config_and_log_unchanged(self) -> None:
        code, stderr, configs, start_line = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(len(configs), 2)
        for config in configs:
            self.assertNotIn("selection_prefilter_top", config)
        self.assertIn("selection_seed=None", start_line)
        self.assertNotIn("selection_prefilter_top", start_line)

    def test_value_is_written_to_every_segment_and_logged(self) -> None:
        code, stderr, configs, start_line = self._run(
            "--selection-prefilter-top", "10")
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(
            [config["selection_prefilter_top"] for config in configs], [10, 10])
        self.assertIn("selection_prefilter_top=10", start_line)

    def test_zero_is_accepted_and_kept(self) -> None:
        """0 = 显式「不过滤」，合法：键照落 0、日志照显 0，不熔成「没传」。"""
        code, stderr, configs, start_line = self._run(
            "--selection-prefilter-top", "0")
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(
            [config["selection_prefilter_top"] for config in configs], [0, 0])
        self.assertIn("selection_prefilter_top=0", start_line)

    def test_negative_is_rc2_before_touching_output(self) -> None:
        code, stderr, configs, _ = self._run("--selection-prefilter-top", "-1")
        self.assertEqual(code, 2)
        self.assertIn("--selection-prefilter-top", stderr)
        self.assertIn("-1", stderr)
        self.assertEqual(configs, [])
        self.assertFalse(os.path.exists(self.out_path))

    def test_non_numeric_is_rc2(self) -> None:
        code, stderr, configs, _ = self._run("--selection-prefilter-top", "ten")
        self.assertEqual(code, 2)
        self.assertIn("--selection-prefilter-top", stderr)
        self.assertIn("invalid int value", stderr)
        self.assertEqual(configs, [])
        self.assertFalse(os.path.exists(self.out_path))

    def test_help_mentions_the_flag(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = wf.main(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("--selection-prefilter-top", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
