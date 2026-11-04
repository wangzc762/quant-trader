"""`backend.scripts.rank_lab` 的单元测试：不连 Mongo、不联网、不跑真回测。

引擎只在 `backtest_pool._run_backtest()` 里延迟 import，所以
`mock.patch("backend.engine.backtest.BacktestEngine", _FakeEngine)` 就能既验证
CLI 的退出码/JSON 契约，又完全不碰引擎的行情库、`get_config()` 与 Mongo。

`rank_lab` 借用了 `backtest_pool` 的四个引擎边界函数（reset×2 / preload /
run），这里也一并打桩：`qbot_strategies`（pandas）与 `metrics_store`（Mongo）
在纯单测里没有出场的理由。三个打桩的调用次数/顺序由 `CellProtocolTest` 单独
盯着，其余用例只关心退出码与读数。
"""
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from backend.scripts import backtest_pool as pool
from backend.scripts import rank_lab

#: 替身引擎的固定读数：key = (selection_rank, selection_random_seed)。
RETURNS = {
    ("score", None): 10.0,
    ("reverse", None): 5.0,
    ("random", 1): 12.0,
    ("random", 2): 8.0,
    ("random", 3): 15.0,
}


class _FakeEngine:
    """`BacktestEngine` 的替身：按排序模式/种子给固定收益，并记下 config。"""

    returns: dict = dict(RETURNS)
    errors: set = set()
    calls: list = []

    def __init__(self, config):
        self.config = dict(config)

    def run(self, task_id):
        _FakeEngine.calls.append(dict(self.config))
        key = (self.config.get("selection_rank"),
               self.config.get("selection_random_seed"))
        if key in _FakeEngine.errors:
            raise RuntimeError(f"boom: {key}")
        total = _FakeEngine.returns.get(key, 0.0)
        return {
            "task_id": task_id,
            "status": "done",
            "error": None,
            "config": dict(self.config),
            "nav_curve": [],
            "orders": [],
            "metrics": {
                "total_return": total,
                "benchmark_return": 3.0,
                "excess_return": total - 3.0,
                "max_drawdown": 8.5,
                "total_trades": 4,
                "skipped_no_data": 1,
                "exit_reasons": {"止盈": 2},
                # 引擎会回显这两键；summarize_cell 不该把它们抄进汇总。
                "selection_rank": self.config.get("selection_rank"),
                "selection_random_seed": self.config.get("selection_random_seed"),
            },
        }


def _patch_engine():
    """进入 with 时把真实引擎换掉（import 发生在这里，单测不拉行情）。"""
    return mock.patch("backend.engine.backtest.BacktestEngine", _FakeEngine)


def _cell(mode, seed, pool_name="mixed"):
    return {"mode": mode, "seed": seed, "pool": pool_name}


def _row(mode, seed, total_return, pool_name="mixed", **extra):
    metrics = {"total_return": total_return}
    metrics.update(extra)
    return {"cell": _cell(mode, seed, pool_name), "metrics": metrics}


def _run_cli(argv):
    """跑 `main(argv)` 并收回 stdout/stderr（`main` 只返回 int，不抛 SystemExit）。"""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = rank_lab.main(argv)
    return rc, out.getvalue(), err.getvalue()


class _RankLabCase(unittest.TestCase):
    """公共夹具：临时代码清单 + 引擎边界打桩 + 替身状态复位。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rank-lab-")
        self.codes_file = self.path("codes.txt")
        with open(self.codes_file, "w", encoding="utf-8") as handle:
            handle.write("# 池子样例：2 只股票 + 2 只 ETF\n")
            handle.write("600519\n000858\n510300\n159915\n")

        self.reset_caches = mock.Mock(return_value={})
        self.reset_metrics = mock.Mock(return_value=None)
        self.preload = mock.Mock(return_value={"codes": 0, "rows": 0})
        patchers = (
            mock.patch.object(pool, "_reset_runtime_caches", self.reset_caches),
            mock.patch.object(pool, "_reset_metrics_cache", self.reset_metrics),
            mock.patch.object(pool, "_preload_metrics", self.preload),
        )
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

        _FakeEngine.calls = []
        _FakeEngine.errors = set()
        _FakeEngine.returns = dict(RETURNS)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def path(self, name):
        return os.path.join(self.tmpdir, name)


# ── ① 铺格 ──────────────────────────────────────────────────────────────────

class BuildCellsTest(_RankLabCase):
    def test_order_is_pool_then_mode_then_seed(self):
        cells = rank_lab.build_cells(
            ["score", "reverse", "random"], [2, 1, 2], ["mixed", "etf", "mixed"])
        self.assertEqual(
            [(cell["pool"], cell["mode"], cell["seed"]) for cell in cells],
            [("mixed", "score", None),
             ("mixed", "reverse", None),
             ("mixed", "random", 2),
             ("mixed", "random", 1),
             ("etf", "score", None),
             ("etf", "reverse", None),
             ("etf", "random", 2),
             ("etf", "random", 1)])

    def test_seed_only_applies_to_random(self):
        cells = rank_lab.build_cells(["score", "reverse"], [7, 8], ["mixed"])
        self.assertEqual(cells, [
            {"mode": "score", "seed": None, "pool": "mixed"},
            {"mode": "reverse", "seed": None, "pool": "mixed"},
        ])

    def test_empty_and_junk_inputs_are_dropped(self):
        self.assertEqual(rank_lab.build_cells([], [1], ["mixed"]), [])
        self.assertEqual(rank_lab.build_cells(["random"], [], ["mixed"]), [])
        self.assertEqual(
            rank_lab.build_cells(["random"], ["x", -1, 3, 3], ["mixed"]),
            [{"mode": "random", "seed": 3, "pool": "mixed"}])
        # 顺手兼容 CLI 的逗号串写法：纯函数两边不必各写一次 split。
        self.assertEqual(
            rank_lab.build_cells("score,random", "3", "mixed"),
            [{"mode": "score", "seed": None, "pool": "mixed"},
             {"mode": "random", "seed": 3, "pool": "mixed"}])


# ── ② 聚合：均值/中位数/胜率 ────────────────────────────────────────────────

class SummarizeTest(_RankLabCase):
    def test_mean_median_stdev_and_beat_baseline(self):
        summary = rank_lab.summarize([
            _row("score", None, 10.0),
            _row("reverse", None, 5.0),
            _row("random", 1, 12.0),
            _row("random", 2, 8.0),
            _row("random", 3, 15.0),
        ])
        self.assertEqual(
            [(item["pool"], item["mode"]) for item in summary],
            [("mixed", "score"), ("mixed", "reverse"), ("mixed", "random")])

        by_mode = {item["mode"]: item for item in summary}
        random_row = by_mode["random"]
        self.assertEqual(random_row["n"], 3)
        self.assertAlmostEqual(random_row["mean"], 11.67, places=2)
        self.assertAlmostEqual(random_row["median"], 12.0, places=2)
        self.assertAlmostEqual(random_row["stdev"], 3.51, places=2)
        self.assertEqual((random_row["min"], random_row["max"]), (8.0, 15.0))
        # 12 与 15 跑赢 baseline 10；8 不算。
        self.assertEqual(random_row["beat_baseline"], 2)

        self.assertEqual(by_mode["reverse"]["n"], 1)
        self.assertIsNone(by_mode["reverse"]["stdev"])
        self.assertEqual(by_mode["reverse"]["beat_baseline"], 0)
        # score 自己就是 baseline：10 > 10 为假，所以是 0/1 而不是 1/1。
        self.assertEqual(by_mode["score"]["beat_baseline"], 0)

    def test_pool_ascending_and_mode_fixed_order(self):
        summary = rank_lab.summarize([
            _row("random", 1, 1.0, "stock"),
            _row("reverse", None, 3.0, "etf"),
            _row("score", None, 2.0, "etf"),
        ])
        self.assertEqual(
            [(item["pool"], item["mode"]) for item in summary],
            [("etf", "score"), ("etf", "reverse"), ("stock", "random")])

    def test_groups_without_metrics_stay_visible_with_n_zero(self):
        summary = rank_lab.summarize([
            {"cell": _cell("random", 1), "error": "RuntimeError: boom"},
            {"cell": _cell("random", 2)},
            "垃圾行",
        ])
        self.assertEqual(len(summary), 1)
        item = summary[0]
        self.assertEqual((item["pool"], item["mode"], item["n"]),
                         ("mixed", "random", 0))
        for key in ("mean", "median", "stdev", "min", "max", "beat_baseline"):
            self.assertIsNone(item[key])


# ── ③ 无 baseline ───────────────────────────────────────────────────────────

class NoBaselineTest(_RankLabCase):
    def test_beat_baseline_is_none_without_score_baseline(self):
        summary = rank_lab.summarize([_row("reverse", None, 5.0),
                                      _row("random", 1, 9.0)])
        self.assertEqual(len(summary), 2)
        for item in summary:
            self.assertIsNone(item["beat_baseline"])

    def test_score_with_seed_is_not_a_baseline(self):
        # 真实网格不会给 score 铺种子；这条堵的是「看到 score 就当 baseline」。
        summary = rank_lab.summarize([_row("score", 7, 99.0),
                                      _row("reverse", None, 5.0)])
        by_mode = {item["mode"]: item for item in summary}
        self.assertIsNone(by_mode["reverse"]["beat_baseline"])


# ── ④ 定宽表 ────────────────────────────────────────────────────────────────

class FormatTableTest(_RankLabCase):
    def test_table_has_header_every_mode_and_equal_width(self):
        summary = rank_lab.summarize([
            _row("score", None, 10.0),
            _row("reverse", None, 5.0),
            _row("random", 1, 12.0),
            _row("random", 2, 8.0),
        ])
        table = rank_lab.format_table(summary)
        lines = table.splitlines()
        header = lines[0]
        for token in ("pool", "mode", "n", "mean", "median",
                      "stdev", "min", "max", "beat"):
            self.assertIn(token, header)
        for mode in ("score", "reverse", "random"):
            self.assertIn(mode, table)
        self.assertNotIn("None", table)
        self.assertNotIn("\n\n", table)
        # 定宽：表头/分隔线/数据行等长；第二行是纯分隔线。
        self.assertEqual(len({len(line) for line in lines}), 1)
        self.assertTrue(set(lines[1].replace(" ", "")) <= {"-"})
        self.assertIn("+2.83", table)   # random 两个种子 (12, 8) 的样本标准差

    def test_empty_summary_still_has_header(self):
        table = rank_lab.format_table([])
        self.assertEqual(len(table.splitlines()), 2)
        self.assertIn("pool", table.splitlines()[0])


# ── 单格读数 ────────────────────────────────────────────────────────────────

class SummarizeCellTest(unittest.TestCase):
    def test_missing_keys_are_none_and_extras_dropped(self):
        summary = rank_lab.summarize_cell({
            "total_return": 1.5,
            "sharpe": 9.9,
            "exit_reasons": {"止盈": 2},
        })
        self.assertEqual(tuple(summary), rank_lab.CELL_METRIC_KEYS)
        self.assertEqual(summary["total_return"], 1.5)
        self.assertEqual(summary["exit_reasons"], {"止盈": 2})
        self.assertNotIn("sharpe", summary)
        for key in ("benchmark_return", "excess_return", "max_drawdown",
                    "total_trades", "skipped_no_data"):
            self.assertIsNone(summary[key])

    def test_non_dict_metrics_yield_all_none(self):
        for value in (None, [], "boom"):
            summary = rank_lab.summarize_cell(value)
            self.assertTrue(all(item is None for item in summary.values()))

    def test_exit_reasons_is_shallow_copied(self):
        source = {"exit_reasons": {"止盈": 2}}
        summary = rank_lab.summarize_cell(source)
        summary["exit_reasons"]["止盈"] = 99
        self.assertEqual(source["exit_reasons"], {"止盈": 2})


# ── ⑤ 参数/文件错误 → 2 ─────────────────────────────────────────────────────

class CliErrorTest(_RankLabCase):
    def test_bad_arguments_exit_2_without_traceback(self):
        cases = [
            (["--codes-file", self.codes_file, "--top-n", "0"], "--top-n"),
            (["--codes-file", self.codes_file, "--max-stocks", "0"], "--max-stocks"),
            (["--codes-file", self.codes_file, "--limit", "-1"], "--limit"),
            (["--codes-file", self.codes_file, "--cash", "0"], "--cash"),
            (["--codes-file", self.codes_file, "--modes", "bogus"], "--modes"),
            (["--codes-file", self.codes_file, "--pools", "bogus"], "--pools"),
            (["--codes-file", self.codes_file, "--start", "2025-13-01"], "--start"),
            (["--codes-file", self.codes_file, "--start", "2025/11/01"], "--start"),
            (["--codes-file", self.codes_file,
              "--start", "2026-01-01", "--end", "2025-01-01"], "--start"),
            (["--codes-file", self.codes_file,
              "--modes", "random", "--seeds", ""], "--seeds"),
            (["--codes-file", self.codes_file,
              "--modes", "random", "--seeds", "1,x"], "--seeds"),
            (["--codes-file", self.path("nope.txt")], "--codes-file"),
            (["--codes-file", self.codes_file, "--limit", "abc"], "usage:"),
        ]
        for argv, needle in cases:
            with self.subTest(argv=argv):
                rc, out, err = _run_cli(argv)
                self.assertEqual(rc, 2)
                self.assertIn(needle, err)
                self.assertNotIn("Traceback", err)
                self.assertEqual(out, "")
        self.assertEqual(_FakeEngine.calls, [])

    def test_empty_codes_file_exit_2(self):
        empty = self.path("empty.txt")
        with open(empty, "w", encoding="utf-8") as handle:
            handle.write("# 只有注释\n\n")
        rc, out, err = _run_cli(["--codes-file", empty])
        self.assertEqual(rc, 2)
        self.assertIn("没有可用代码", err)
        self.assertEqual(out, "")

    def test_json_write_failure_exit_2(self):
        # 目标是目录：open() 抛 IsADirectoryError（OSError 子类）。
        with _patch_engine():
            rc, _out, err = _run_cli([
                "--codes-file", self.codes_file, "--pools", "mixed",
                "--modes", "score", "--json", self.tmpdir,
            ])
        self.assertEqual(rc, 2)
        self.assertIn("写不了 --json", err)


# ── ⑥ 某格抛异常 → 1，JSON 留 error ────────────────────────────────────────

class CliFailureTest(_RankLabCase):
    def test_one_cell_raises_exit_1_and_json_keeps_error(self):
        out_path = self.path("rank.json")
        _FakeEngine.errors = {("reverse", None)}
        with _patch_engine():
            rc, out, err = _run_cli([
                "--codes-file", self.codes_file,
                "--pools", "mixed", "--modes", "score,reverse",
                "--json", out_path,
            ])
        self.assertEqual(rc, 1)
        self.assertIn("reverse", err)
        self.assertIn("boom", err)
        self.assertIn("pool", out)          # 失败也照样打表
        self.assertIn("失败=1", out)

        with open(out_path, encoding="utf-8") as handle:
            payload = json.load(handle)
        self.assertEqual([row["cell"]["mode"] for row in payload["cells"]], ["score"])
        self.assertEqual(len(payload["failed"]), 1)
        failed = payload["failed"][0]
        self.assertEqual(failed["cell"], {"mode": "reverse", "seed": None, "pool": "mixed"})
        self.assertIn("RuntimeError: boom", failed["error"])
        self.assertIn("sec", failed)
        # 汇总只统计成功格：reverse 组不存在，不会混进一个 n=0 的假行。
        self.assertEqual([item["mode"] for item in payload["summary"]], ["score"])

    def test_empty_pool_marks_cells_failed_without_running_engine(self):
        # --limit 2 只留下两只股票：etf 池为空，该池的格应记 error 而不是跑空宇宙。
        out_path = self.path("rank.json")
        with _patch_engine():
            rc, _out, err = _run_cli([
                "--codes-file", self.codes_file, "--limit", "2",
                "--pools", "mixed,etf", "--modes", "score",
                "--json", out_path,
            ])
        self.assertEqual(rc, 1)
        self.assertIn("没有可选代码", err)
        self.assertEqual(len(_FakeEngine.calls), 1)
        with open(out_path, encoding="utf-8") as handle:
            payload = json.load(handle)
        self.assertEqual([row["cell"]["pool"] for row in payload["failed"]], ["etf"])


# ── ⑦ --json 结构 + 逐格编排 ───────────────────────────────────────────────

class CliJsonTest(_RankLabCase):
    def test_json_structure(self):
        out_path = self.path("nested/rank.json")
        with _patch_engine():
            rc, out, err = _run_cli([
                "--codes-file", self.codes_file,
                "--pools", "mixed,etf", "--modes", "score,random",
                "--seeds", "1,2", "--limit", "3",
                "--json", out_path,
            ])
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        self.assertIn("[6/6]", out)

        with open(out_path, encoding="utf-8") as handle:
            payload = json.load(handle)
        self.assertLessEqual({"config", "cells", "failed", "summary"}, set(payload))
        self.assertEqual(payload["failed"], [])
        self.assertEqual(len(payload["cells"]), 6)

        for row in payload["cells"]:
            self.assertEqual(set(row), {"cell", "metrics", "sec"})
            self.assertEqual(set(row["cell"]), {"mode", "seed", "pool"})
            self.assertEqual(tuple(row["metrics"]), rank_lab.CELL_METRIC_KEYS)
            self.assertIsInstance(row["sec"], float)

        for item in payload["summary"]:
            self.assertEqual(set(item), {"pool", "mode", "n", "mean", "median",
                                         "stdev", "min", "max", "beat_baseline"})

        config = payload["config"]
        self.assertEqual(config["codes"], 3)
        self.assertEqual(config["pool_sizes"], {"mixed": 3, "etf": 1})
        self.assertEqual((config["start"], config["end"]),
                         ("2025-11-01", "2026-10-31"))
        self.assertEqual((config["pools"], config["modes"], config["seeds"]),
                         (["mixed", "etf"], ["score", "random"], [1, 2]))

        # config 真的按格变了：score 不写 seed，random 写；max_stocks 走风控嵌套。
        self.assertEqual(
            [(call["selection_rank"], call.get("selection_random_seed"))
             for call in _FakeEngine.calls],
            [("score", None), ("random", 1), ("random", 2)] * 2)
        self.assertEqual({call["risk_overrides"]["max_stocks"]
                          for call in _FakeEngine.calls}, {5})
        self.assertEqual({call["initial_cash"] for call in _FakeEngine.calls},
                         {100000.0})

    def test_quiet_hides_progress_but_keeps_table(self):
        with _patch_engine():
            rc, out, err = _run_cli([
                "--codes-file", self.codes_file, "--pools", "mixed",
                "--modes", "score", "--quiet",
            ])
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertNotIn("[1/", out)
        self.assertIn("格数=1 成功=1 失败=0", out)
        self.assertIn("mean", out)


class CellProtocolTest(_RankLabCase):
    def test_reset_and_preload_run_once_before_each_engine_call(self):
        events = []

        def reset():
            events.append("reset")
            return {}

        def reset_metrics():
            events.append("reset_metrics")

        def preload(codes):
            events.append(("preload", tuple(codes)))
            return {"codes": len(codes), "rows": 0}

        self.reset_caches.side_effect = reset
        self.reset_metrics.side_effect = reset_metrics
        self.preload.side_effect = preload

        original_run = _FakeEngine.run

        def run(engine, task_id):
            events.append("run")
            return original_run(engine, task_id)

        with _patch_engine(), mock.patch.object(_FakeEngine, "run", run):
            rc, _out, err = _run_cli([
                "--codes-file", self.codes_file, "--pools", "mixed",
                "--modes", "score,reverse",
            ])

        self.assertEqual(rc, 0, err)
        all_codes = ("600519", "000858", "510300", "159915")
        self.assertEqual(events, [
            "reset", "reset_metrics", ("preload", all_codes), "run",
            "reset", "reset_metrics", ("preload", all_codes), "run",
        ])
        self.assertEqual(self.preload.call_count, 2)


if __name__ == "__main__":
    unittest.main()
