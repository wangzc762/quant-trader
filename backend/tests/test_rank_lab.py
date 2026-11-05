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

#: 两版数据快照（引擎 metrics["data_snapshot"] 的原样形状）：版本标记是
#: `max_updated_at`，行数/只数是给人看的计数，window/scope 是引擎的新口径。
SNAP_A = {"max_updated_at": "2026-11-04 16:01:29",
          "docs": 16054, "codes": 5231,
          "window": {"start": "2023-11-01", "end": "2026-10-31"},
          "scope": "window"}
SNAP_B = {"max_updated_at": "2026-11-05 09:12:00",
          "docs": 16060, "codes": 5231,
          "window": {"start": "2023-11-01", "end": "2026-10-31"},
          "scope": "window"}


class _FakeEngine:
    """`BacktestEngine` 的替身：按排序模式/种子给固定收益，并记下 config。"""

    returns: dict = dict(RETURNS)
    errors: set = set()
    snapshots: dict = {}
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
        metrics = {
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
        }
        # 数据快照按格配置（键与 RETURNS 同口径）：默认不写这个键，产物里就是
        # `snapshot: None`；CLI 测试用它铺「同一版 / 混版 / 部分缺快照」三张网。
        if key in _FakeEngine.snapshots:
            metrics["data_snapshot"] = _FakeEngine.snapshots[key]
        return {
            "task_id": task_id,
            "status": "done",
            "error": None,
            "config": dict(self.config),
            "nav_curve": [],
            "orders": [],
            "metrics": metrics,
        }


def _patch_engine():
    """进入 with 时把真实引擎换掉（import 发生在这里，单测不拉行情）。"""
    return mock.patch("backend.engine.backtest.BacktestEngine", _FakeEngine)


def _cell(mode, seed, pool_name="mixed", cap=None):
    cell = {"mode": mode, "seed": seed, "pool": pool_name}
    if cap is not None:
        cell["cap"] = cap
    return cell


def _row(mode, seed, total_return, pool_name="mixed", cap=None, **extra):
    metrics = {"total_return": total_return}
    metrics.update(extra)
    return {"cell": _cell(mode, seed, pool_name, cap=cap), "metrics": metrics}


def _snapshot_row(mode, seed, snapshot, total_return=10.0, pool_name="mixed"):
    """单格摘要行：快照走 `summarize_cell()`，与 `_run_cell()` 的产物同形。"""
    metrics = rank_lab.summarize_cell(
        {"total_return": total_return, "data_snapshot": snapshot})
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
        _FakeEngine.snapshots = {}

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

    def test_caps_none_or_empty_is_exactly_the_legacy_grid(self):
        # 旧实现的输出抄成字面量：caps 缺省时格数、顺序、键集合都必须一样。
        legacy = [
            {"mode": "score", "seed": None, "pool": "mixed"},
            {"mode": "reverse", "seed": None, "pool": "mixed"},
            {"mode": "random", "seed": 2, "pool": "mixed"},
            {"mode": "random", "seed": 1, "pool": "mixed"},
            {"mode": "score", "seed": None, "pool": "etf"},
            {"mode": "reverse", "seed": None, "pool": "etf"},
            {"mode": "random", "seed": 2, "pool": "etf"},
            {"mode": "random", "seed": 1, "pool": "etf"},
        ]
        for caps in (None, []):
            with self.subTest(caps=caps):
                cells = rank_lab.build_cells(
                    ["score", "reverse", "random"], [2, 1],
                    ["mixed", "etf"], caps)
                self.assertEqual(cells, legacy)
                for cell in cells:
                    self.assertNotIn("cap", cell)

    def test_caps_expand_each_cell_in_pool_mode_seed_cap_order(self):
        caps = [0, 1, 2]
        cells = rank_lab.build_cells(
            ["score", "random"], [2, 1], ["mixed"], caps)
        self.assertEqual(
            [(cell["pool"], cell["mode"], cell["seed"], cell["cap"])
             for cell in cells],
            [("mixed", "score", None, 0), ("mixed", "score", None, 1),
             ("mixed", "score", None, 2),
             ("mixed", "random", 2, 0), ("mixed", "random", 2, 1),
             ("mixed", "random", 2, 2),
             ("mixed", "random", 1, 0), ("mixed", "random", 1, 1),
             ("mixed", "random", 1, 2)])
        base = rank_lab.build_cells(["score", "random"], [2, 1], ["mixed"])
        self.assertEqual(len(cells), len(caps) * len(base))

    def test_caps_junk_is_dropped_and_deduped(self):
        cells = rank_lab.build_cells(
            ["score"], [], ["mixed"], ["x", -1, 2, 2, "0"])
        self.assertEqual([cell["cap"] for cell in cells], [2, 0])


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

    def test_cap_is_a_group_key_with_the_unlimited_bucket_last(self):
        rows = []
        for cap in (2, 0, 1):
            rows.extend([_row("score", None, 10.0, cap=cap),
                         _row("reverse", None, 4.0, cap=cap),
                         _row("random", 1, 12.0, cap=cap)])
        summary = rank_lab.summarize(rows)
        # cap 数值升序；0 = 不限（表里显示 inf），排最后。
        self.assertEqual([(item["cap"], item["mode"]) for item in summary], [
            (1, "score"), (1, "reverse"), (1, "random"),
            (2, "score"), (2, "reverse"), (2, "random"),
            (0, "score"), (0, "reverse"), (0, "random")])
        by_key = {(item["cap"], item["mode"]): item for item in summary}
        self.assertEqual(by_key[(1, "random")]["beat_baseline"], 1)  # 12 > 10

    def test_beat_baseline_is_scoped_to_the_same_cap(self):
        summary = rank_lab.summarize([
            _row("score", None, 10.0, cap=1),
            _row("random", 1, 12.0, cap=1),
            _row("score", None, 99.0, cap=2),
            _row("random", 1, 12.0, cap=2),
        ])
        self.assertEqual(
            {(item["cap"], item["mode"]): item["beat_baseline"]
             for item in summary},
            {(1, "score"): 0, (1, "random"): 1,
             (2, "score"): 0, (2, "random"): 0})

    def test_summary_without_caps_keeps_the_legacy_key_order(self):
        summary = rank_lab.summarize([_row("score", None, 10.0)])
        self.assertEqual(tuple(summary[0]), (
            "pool", "mode", "n", "mean", "median", "stdev",
            "min", "max", "beat_baseline"))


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

    def test_frozen_snapshot_without_caps(self):
        # 改动前用同一组数据跑出来的表，逐字节抄下来冻结住：
        # 不给 --max-etf-picks 时 format_table 不允许有任何变化。
        summary = rank_lab.summarize([
            _row("score", None, 10.0),
            _row("reverse", None, 5.0),
            _row("random", 1, 12.0),
            _row("random", 2, 8.0),
        ])
        self.assertEqual(rank_lab.format_table(summary), (
            "pool   mode     n   mean%  median%  stdev%    min%    max%  beat\n"
            "-----  -------  -  ------  -------  ------  ------  ------  ----\n"
            "mixed  score    1  +10.00   +10.00       -  +10.00  +10.00  0/1 \n"
            "mixed  reverse  1   +5.00    +5.00       -   +5.00   +5.00  0/1 \n"
            "mixed  random   2  +10.00   +10.00   +2.83   +8.00  +12.00  1/2 "))
        self.assertEqual(rank_lab.format_table([]), (
            "pool  mode  n  mean%  median%  stdev%  min%  max%  beat\n"
            "----  ----  -  -----  -------  ------  ----  ----  ----"))

    def test_cap_column_and_inf_display(self):
        summary = rank_lab.summarize([
            _row("score", None, 9.0, cap=0),
            _row("score", None, 10.0, cap=1),
        ])
        table = rank_lab.format_table(summary)
        lines = table.splitlines()
        self.assertEqual(lines[0].split()[:3], ["pool", "cap", "mode"])
        self.assertEqual(len({len(line) for line in lines}), 1)
        self.assertEqual(lines[2].split()[:3], ["mixed", "1", "score"])
        self.assertEqual(lines[3].split()[:3], ["mixed", "inf", "score"])
        # 显式关掉 cap 列时不打；空表也能按调用方要求保留 cap 表头。
        plain = rank_lab.format_table(summary, with_cap=False)
        self.assertNotIn("cap", plain.splitlines()[0])
        empty = rank_lab.format_table([], with_cap=True)
        self.assertEqual(empty.splitlines()[0].split()[:2], ["pool", "cap"])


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

    def test_snapshot_is_copied_verbatim_as_the_last_key(self):
        summary = rank_lab.summarize_cell({
            "total_return": 1.5,
            # 引擎 metrics 里的源键叫 data_snapshot；摘要把这层映射收在一处。
            "data_snapshot": dict(SNAP_A),
        })
        self.assertEqual(tuple(summary), rank_lab.CELL_METRIC_KEYS)
        self.assertEqual(tuple(summary)[-1], "snapshot")
        self.assertEqual(summary["snapshot"], SNAP_A, "快照字段一个不裁")
        self.assertEqual(set(summary["snapshot"]),
                         {"max_updated_at", "docs", "codes", "window", "scope"})
        self.assertEqual(summary["total_return"], 1.5)

    def test_snapshot_is_none_without_data_snapshot(self):
        for metrics in ({}, {"total_return": 1.0}, {"snapshot": SNAP_A}):
            with self.subTest(metrics=metrics):
                # 只认 data_snapshot：摘要键不能反过来当输入键用。
                self.assertIsNone(rank_lab.summarize_cell(metrics)["snapshot"])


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
            (["--codes-file", self.codes_file,
              "--max-etf-picks", "-1"], "--max-etf-picks"),
            (["--codes-file", self.codes_file,
              "--max-etf-picks", ""], "--max-etf-picks"),
            (["--codes-file", self.codes_file,
              "--max-etf-picks", "1,x"], "--max-etf-picks"),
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
        self.assertNotIn("max_etf_picks", config)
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


# ── ⑧ 配额维度（可选）：--max-etf-picks ────────────────────────────────────

class CapsCliTest(_RankLabCase):
    def test_caps_wire_max_etf_picks_and_keep_zero_absent(self):
        out_path = self.path("caps.json")
        with _patch_engine():
            rc, out, err = _run_cli([
                "--codes-file", self.codes_file, "--pools", "mixed",
                "--modes", "score,random", "--seeds", "1",
                "--max-etf-picks", "0,2", "--json", out_path,
            ])
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        # 顺序 pool→mode→seed→cap；cap=0 不写 config 键，cap=2 才写。
        self.assertEqual(
            [call["selection_rank"] for call in _FakeEngine.calls],
            ["score", "score", "random", "random"])
        self.assertNotIn("max_etf_picks", _FakeEngine.calls[0])
        self.assertEqual(_FakeEngine.calls[1]["max_etf_picks"], 2)
        self.assertNotIn("max_etf_picks", _FakeEngine.calls[2])
        self.assertEqual(_FakeEngine.calls[3]["max_etf_picks"], 2)
        self.assertIn("[1/4] mixed/score/s-/cap=inf", out)
        self.assertIn("[2/4] mixed/score/s-/cap=2", out)
        self.assertIn("[3/4] mixed/random/s1/cap=inf", out)
        header = next(line for line in out.splitlines()
                      if line.startswith("pool"))
        self.assertEqual(header.split()[:3], ["pool", "cap", "mode"])
        self.assertIn("inf", out)
        self.assertIn("格数=4 成功=4 失败=0", out)

        with open(out_path, encoding="utf-8") as handle:
            payload = json.load(handle)
        self.assertEqual([row["cell"]["cap"] for row in payload["cells"]],
                         [0, 2, 0, 2])
        for row in payload["cells"]:
            self.assertEqual(set(row["cell"]), {"mode", "seed", "pool", "cap"})
        self.assertEqual(payload["config"]["max_etf_picks"], [0, 2])
        # 汇总按 cap 分组：数值升序，inf(0) 排最后。
        self.assertEqual([item["cap"] for item in payload["summary"]],
                         [2, 2, 0, 0])

    def test_default_run_has_no_cap_dimension_anywhere(self):
        out_path = self.path("plain.json")
        with _patch_engine():
            rc, out, err = _run_cli([
                "--codes-file", self.codes_file, "--pools", "mixed",
                "--modes", "score,random", "--seeds", "1",
                "--json", out_path,
            ])
        self.assertEqual(rc, 0, err)
        self.assertNotIn("cap", out)
        for call in _FakeEngine.calls:
            self.assertNotIn("max_etf_picks", call)
        with open(out_path, encoding="utf-8") as handle:
            payload = json.load(handle)
        self.assertNotIn("max_etf_picks", payload["config"])
        for row in payload["cells"]:
            self.assertEqual(set(row["cell"]), {"mode", "seed", "pool"})
        for item in payload["summary"]:
            self.assertNotIn("cap", item)
        header = next(line for line in out.splitlines()
                      if line.startswith("pool"))
        self.assertEqual(header.split(), ["pool", "mode", "n", "mean%",
                                          "median%", "stdev%", "min%",
                                          "max%", "beat"])

    def test_cap_column_survives_an_all_failed_run(self):
        # etf 池在 --limit 2 下为空：两格都失败、summary 为空，但表头仍要
        # 按调用方要求保留 cap 列（否则输出会静默丢掉维度）。
        with _patch_engine():
            rc, out, err = _run_cli([
                "--codes-file", self.codes_file, "--limit", "2",
                "--pools", "etf", "--modes", "score",
                "--max-etf-picks", "1,2",
            ])
        self.assertEqual(rc, 1)
        self.assertIn("没有可选代码", err)
        header = next(line for line in out.splitlines()
                      if line.startswith("pool"))
        self.assertEqual(header.split()[:2], ["pool", "cap"])


# ── ⑨ 只读默认：--prefetch-write ──────────────────────────────────────────

class PrefetchReadonlyCliTest(_RankLabCase):
    """实验工具默认只读：缺的 K 线不联网补、不写库。

    2026-11-05 一次 16 格对照期间，`prefetch_bars` 联网补库把 `daily_bars` 的
    16,054 条文档改写成了实验自己的数据 —— 同一参数跑两遍，第二遍读到的已不是
    同一份数据。rank_lab 是尺子，默认路径必须传 `prefetch_write=False`；只有
    显式 `--prefetch-write` 才允许动库。
    """

    def _run(self, *extra):
        with _patch_engine(), mock.patch.object(pool, "build_config",
                                                wraps=pool.build_config) as build:
            rc, out, err = _run_cli([
                "--codes-file", self.codes_file, "--pools", "mixed",
                "--modes", "score,reverse", *extra])
        return rc, out, err, build

    def test_default_passes_false_for_every_cell(self):
        rc, out, err, build = self._run()

        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(len(_FakeEngine.calls), 2)
        for config in _FakeEngine.calls:
            self.assertIs(config["prefetch_write"], False,
                          "默认必须只读，否则实验会改写 daily_bars")
        self.assertTrue(build.call_args_list)
        for call in build.call_args_list:
            self.assertIs(call.kwargs["prefetch_write"], False,
                          "默认路径要显式传 False，而不是把 None 交给 build_config")
        self.assertIn("格数=2 成功=2 失败=0", out)

    def test_explicit_flag_allows_writes(self):
        rc, out, err, build = self._run("--prefetch-write")

        self.assertEqual(rc, 0, err)
        self.assertEqual(len(_FakeEngine.calls), 2)
        for config in _FakeEngine.calls:
            self.assertIs(config["prefetch_write"], True)
        for call in build.call_args_list:
            self.assertIs(call.kwargs["prefetch_write"], True)

    def test_parser_flag_defaults_to_false(self):
        parser = rank_lab._build_parser()

        self.assertIs(parser.parse_args([]).prefetch_write, False)
        self.assertIs(parser.parse_args(["--prefetch-write"]).prefetch_write,
                      True)


# ── ⑩ 数据版本快照对账：snapshot / snapshots / mixed_snapshot ───────────────

class SnapshotReportTest(_RankLabCase):
    """`snapshot_report()` / `format_snapshot_line()`：纯函数口径。"""

    def test_one_snapshot_for_every_cell_is_not_mixed(self):
        rows = [_snapshot_row("score", None, dict(SNAP_A)),
                _snapshot_row("reverse", None, dict(SNAP_A)),
                _snapshot_row("random", 1, dict(SNAP_A))]
        report = rank_lab.snapshot_report(rows)
        self.assertEqual(report["snapshots"], [SNAP_A], "内容相同 → 只留 1 条")
        self.assertEqual(len(report["snapshots"]), 1)
        self.assertIs(report["mixed_snapshot"], False)
        self.assertEqual(
            rank_lab.format_snapshot_line(rows),
            "快照：2026-11-04 16:01:29（16054 行 / 5231 只）")

    def test_two_snapshots_are_mixed_and_sorted_by_timestamp(self):
        # 故意倒着放：输出按 max_updated_at 升序，不是出现顺序。
        rows = [_snapshot_row("score", None, SNAP_B),
                _snapshot_row("reverse", None, SNAP_A)]
        report = rank_lab.snapshot_report(rows)
        self.assertEqual(report["snapshots"], [SNAP_A, SNAP_B])
        self.assertIs(report["mixed_snapshot"], True)
        self.assertEqual(
            rank_lab.format_snapshot_line(rows),
            "快照：不一致（2 个）→ 2026-11-04 16:01:29, 2026-11-05 09:12:00")

    def test_partial_missing_snapshot_is_mixed_with_none_last(self):
        rows = [_snapshot_row("score", None, SNAP_A),
                _snapshot_row("reverse", None, None),
                _snapshot_row("random", 1, None)]
        report = rank_lab.snapshot_report(rows)
        self.assertEqual(report["snapshots"], [SNAP_A, None])
        self.assertIs(report["mixed_snapshot"], True)
        self.assertEqual(
            rank_lab.format_snapshot_line(rows),
            "快照：不一致（2 个）→ 2026-11-04 16:01:29, 未知")

    def test_same_version_two_universes_is_not_reported_as_mixed(self):
        """同一时间戳、两个统计口径：不是「不一致」，只是两组范围。"""
        other = dict(SNAP_A)
        other["codes"] = 86
        rows = [_snapshot_row("score", None, dict(SNAP_A)),
                _snapshot_row("reverse", None, other)]
        report = rank_lab.snapshot_report(rows)
        self.assertEqual(len(report["snapshots"]), 2, "内容不同 → 两条都留")
        self.assertIs(report["mixed_snapshot"], False, "时间戳相同就不是混版本")
        self.assertEqual(
            rank_lab.format_snapshot_line(rows),
            "快照：2026-11-04 16:01:29（2 组统计范围）")

    def test_all_missing_snapshots_are_unknown_not_mixed(self):
        rows = [_snapshot_row("score", None, None),
                _snapshot_row("reverse", None, None)]
        report = rank_lab.snapshot_report(rows)
        self.assertEqual(report["snapshots"], [None])
        self.assertIs(report["mixed_snapshot"], False)
        self.assertEqual(rank_lab.format_snapshot_line(rows), "快照：未知")

    def test_single_snapshot_without_timestamp_prints_unknown(self):
        rows = [_snapshot_row("score", None, {"docs": 10, "codes": 2})]
        self.assertEqual(rank_lab.format_snapshot_line(rows), "快照：未知")
        self.assertEqual(rank_lab.snapshot_report(rows)["snapshots"],
                         [{"docs": 10, "codes": 2}])

    def test_failed_rows_do_not_join_the_audit(self):
        rows = [{"cell": _cell("reverse", None), "error": "RuntimeError: boom"},
                _snapshot_row("score", None, SNAP_A)]
        report = rank_lab.snapshot_report(rows)
        self.assertEqual(report["snapshots"], [SNAP_A])
        self.assertIs(report["mixed_snapshot"], False)

    def test_empty_rows_have_no_line_and_no_mix(self):
        for rows in ([], None):
            with self.subTest(rows=rows):
                self.assertEqual(rank_lab.snapshot_report(rows),
                                 {"snapshots": [], "mixed_snapshot": False})
                self.assertEqual(rank_lab.format_snapshot_line(rows), "")


class SnapshotCliTest(_RankLabCase):
    """`--json` 顶层的 snapshots / mixed_snapshot 与 stdout 的快照行。"""

    def _run_with_snapshots(self, snapshots, *extra, json_out=True):
        _FakeEngine.snapshots = dict(snapshots)
        out_path = self.path("snapshot.json")
        argv = ["--codes-file", self.codes_file, "--pools", "mixed",
                "--modes", "score,reverse", "--quiet", *extra]
        if json_out:
            argv += ["--json", out_path]
        with _patch_engine():
            rc, out, err = _run_cli(argv)
        payload = None
        if json_out:
            with open(out_path, encoding="utf-8") as handle:
                payload = json.load(handle)
        return rc, out, err, payload

    def test_single_snapshot_is_recorded_per_cell_and_not_mixed(self):
        rc, out, err, payload = self._run_with_snapshots(
            {("score", None): SNAP_A, ("reverse", None): SNAP_A})
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        # 每格 metrics 都带原样快照（字段一个不裁），JSON 里它们收成 1 条。
        self.assertEqual(
            [row["metrics"]["snapshot"] for row in payload["cells"]],
            [SNAP_A, SNAP_A])
        self.assertEqual(payload["snapshots"], [SNAP_A])
        self.assertIs(payload["mixed_snapshot"], False)
        self.assertIn("快照：2026-11-04 16:01:29（16054 行 / 5231 只）", out)

    def test_two_snapshots_set_mixed_snapshot_true(self):
        rc, out, err, payload = self._run_with_snapshots(
            {("score", None): SNAP_B, ("reverse", None): SNAP_A})
        self.assertEqual(rc, 0, err)
        self.assertEqual(payload["snapshots"], [SNAP_A, SNAP_B])
        self.assertIs(payload["mixed_snapshot"], True)
        self.assertIn("快照：不一致（2 个）→ 2026-11-04 16:01:29, "
                      "2026-11-05 09:12:00", out)

    def test_partial_snapshot_keeps_none_and_is_mixed(self):
        rc, out, err, payload = self._run_with_snapshots(
            {("score", None): SNAP_A})
        self.assertEqual(rc, 0, err)
        self.assertEqual(payload["snapshots"], [SNAP_A, None])
        self.assertIs(payload["mixed_snapshot"], True)
        self.assertIn("快照：不一致（2 个）→ 2026-11-04 16:01:29, 未知", out)

    def test_snapshot_line_sits_between_header_and_data_rows(self):
        rc, out, err, _payload = self._run_with_snapshots(
            {("score", None): SNAP_A, ("reverse", None): SNAP_A})
        self.assertEqual(rc, 0, err)
        lines = out.splitlines()
        header = next(index for index, line in enumerate(lines)
                      if line.startswith("pool"))
        self.assertTrue(set(lines[header + 1].replace(" ", "")) <= {"-"})
        self.assertTrue(lines[header + 2].startswith("快照："))
        self.assertTrue(lines[header + 3].startswith("mixed"))
        # 键名只落 JSON，控制台只出人读的那一行。
        self.assertNotIn("snapshots", out)
        self.assertNotIn("mixed_snapshot", out)

    def test_stdout_without_json_never_shows_json_keys(self):
        rc, out, err, _payload = self._run_with_snapshots(
            {("score", None): SNAP_A, ("reverse", None): SNAP_A},
            json_out=False)
        self.assertEqual(rc, 0, err)
        self.assertIn("快照：2026-11-04 16:01:29（16054 行 / 5231 只）", out)
        self.assertNotIn("snapshots", out)
        self.assertNotIn("mixed_snapshot", out)

    def test_empty_result_prints_no_snapshot_line(self):
        # etf 池在 --limit 2 下为空：这一格失败，0 个数据行 → 不打印快照行。
        _FakeEngine.snapshots = {("score", None): SNAP_A}
        out_path = self.path("empty.json")
        with _patch_engine():
            rc, out, err = _run_cli([
                "--codes-file", self.codes_file, "--limit", "2",
                "--pools", "etf", "--modes", "score", "--quiet",
                "--json", out_path])
        self.assertEqual(rc, 1)
        self.assertIn("没有可选代码", err)
        self.assertNotIn("快照", out)
        self.assertFalse(
            any(line.startswith("mixed") for line in out.splitlines()))
        with open(out_path, encoding="utf-8") as handle:
            payload = json.load(handle)
        self.assertEqual(payload["cells"], [])
        self.assertEqual(payload["snapshots"], [])
        self.assertIs(payload["mixed_snapshot"], False)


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
