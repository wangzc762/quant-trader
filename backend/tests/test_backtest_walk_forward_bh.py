"""`--pool-bh`（每段同池买入持有基准）的单元测试。

全部 stub：`BacktestEngine` 换成假引擎、`backtest_regime_ab.pool_buy_hold`
换成固定返回值/抛异常的假函数，**不连 Mongo、不读 K 线**（基准实现自己惰性
import `bar_store`，替换掉 `pool_buy_hold` 就碰不到取数层）。

守四件事：

1. 默认关闭时记录形状（含键顺序）、汇总表、CLI stdout 与历史逐字节一致 ——
   多一个键、一列、一行日志都算回归；
2. 打开后每段记录多一个 `bh` 键：数值照抄基准、`None`/NaN 记 `null`、引擎
   失败的段也有（基准与引擎无关）；
3. 基准抛异常只 warning + `null`，整批照跑、退出码不变；
4. 汇总表新增的 `bh` 列位置/宽度/对齐与其它百分数列一致，均值只算有数的段。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from backend.scripts import backtest_regime_ab as ab
from backend.scripts import backtest_walk_forward as wf

CODES = ["000001", "600519"]

SEGMENTS = [
    {"label": "2023-01-01_2023-04-01", "start": "2023-01-01", "end": "2023-04-01"},
    {"label": "2023-04-01_2023-07-01", "start": "2023-04-01", "end": "2023-07-01"},
]

#: 历史（`--pool-bh` 出现之前）的默认汇总表，逐字节钉死。
GOLDEN_SUMMARY = "\n".join([
    "n  ret_mean  ret_sd  ret_min  ret_max  win_rate  dd_mean  sharpe  calmar  errors",
    "-  --------  ------  -------  -------  --------  -------  ------  ------  ------",
    "2     +5.00   +1.41    +4.00    +6.00    100.0%        -       -       -       0",
])

#: 历史默认 CLI 产物（两段、`sec` 用 patch 固定成 0.0），逐字节钉死。
GOLDEN_CLI_STDOUT = "\n".join([
    '{"label": "2023-01-01_2023-04-01", "start": "2023-01-01", '
    '"end": "2023-04-01", "sec": 0.0, "ret": 10.0, "dd": -8.0, '
    '"trades": 12, "sharpe": 0.8, "bars_missing": null, "lot_skips": null, '
    '"config_label": "score|max_stocks=5"}',
    '{"label": "2023-04-01_2023-07-01", "start": "2023-04-01", '
    '"end": "2023-07-01", "sec": 0.0, "ret": 2.0, "dd": -3.0, '
    '"trades": 12, "sharpe": 0.8, "bars_missing": null, "lot_skips": null, '
    '"config_label": "score|max_stocks=5"}',
    "n  ret_mean  ret_sd  ret_min  ret_max  win_rate  dd_mean  sharpe  calmar  errors",
    "-  --------  ------  -------  -------  --------  -------  ------  ------  ------",
    "2     +6.00   +5.66    +2.00   +10.00    100.0%    -5.50   +0.80       -       0",
]) + "\n"


def _metrics(total_return: float = 10.0, max_drawdown: float = -8.0) -> dict:
    """引擎读数：`build_record` 只认这几个键，够用即可。"""
    return {"total_return": total_return, "max_drawdown": max_drawdown,
            "sharpe": 0.8, "total_trades": 12}


def _runner(total_return: float = 10.0, max_drawdown: float = -8.0):
    """假引擎：`run_segments(runner=...)` 注入，永远成功、读数固定。"""
    def run(config, task_id):
        return {"metrics": _metrics(total_return, max_drawdown)}
    return run


def _widths(table: str) -> list[int]:
    """从虚线行量出每列宽度（`_render_table` 用两空格分隔、逐列 rstrip）。"""
    return [len(part) for part in table.splitlines()[1].split("  ")]


def _cells(line: str, widths: list[int]) -> list[str]:
    """按列宽切一行：用来断言「表头与数据落在同一列」。"""
    cells = []
    start = 0
    for width in widths:
        cells.append(line[start:start + width].strip())
        start += width + 2
    return cells


class WalkForwardBhRecordTest(unittest.TestCase):
    """`run_segments(..., pool_bh=...)` 的记录形状。"""

    def test_default_off_keeps_record_shape(self):
        """默认关闭：没有 `bh` 键，键顺序与历史完全一致（JSON 行逐字节不变）。"""
        records = wf.run_segments(CODES, SEGMENTS, runner=_runner())
        self.assertEqual(len(records), 2)
        for record in records:
            self.assertNotIn("bh", record)
        self.assertEqual(
            list(records[0]),
            ["label", "start", "end", "sec", "ret", "dd", "trades", "sharpe",
             "bars_missing", "lot_skips", "config_label"])

    def test_flag_on_stores_benchmark_number(self):
        """打开：每段 `bh` 就是基准的返回值；键追加在末尾，旧键顺序不动。"""
        with mock.patch.object(ab, "pool_buy_hold",
                               side_effect=[12.5, -3.25]) as bench:
            records = wf.run_segments(CODES, SEGMENTS, runner=_runner(),
                                      pool_bh=True)
        self.assertEqual([record["bh"] for record in records], [12.5, -3.25])
        self.assertEqual(list(records[0])[-1], "bh")
        self.assertEqual(bench.call_count, 2)
        self.assertEqual(json.loads(json.dumps(records[0]))["bh"], 12.5)

    def test_missing_benchmark_stores_null(self):
        """`None`（没有 K 线）和 NaN（坏数）都记 `null`，绝不记 0。"""
        with mock.patch.object(ab, "pool_buy_hold", return_value=None):
            records = wf.run_segments(CODES, SEGMENTS, runner=_runner(),
                                      pool_bh=True)
        self.assertEqual([record["bh"] for record in records], [None, None])
        with mock.patch.object(ab, "pool_buy_hold", return_value=float("nan")):
            records = wf.run_segments(CODES, SEGMENTS, runner=_runner(),
                                      pool_bh=True)
        self.assertEqual([record["bh"] for record in records], [None, None])
        # 落盘的是标准 JSON 的 null，不是 NaN。
        self.assertIn('"bh": null', json.dumps(records[0], ensure_ascii=False))

    def test_benchmark_exception_warns_and_stores_null(self):
        """基准抛异常：stderr 一行 warning、记 null、不抛、读数照旧。"""
        stderr = io.StringIO()
        with mock.patch.object(ab, "pool_buy_hold",
                               side_effect=RuntimeError("bar_store 连不上")):
            with contextlib.redirect_stderr(stderr):
                records = wf.run_segments(CODES, SEGMENTS, runner=_runner(),
                                          pool_bh=True)
        self.assertEqual([record["bh"] for record in records], [None, None])
        # 异常没有打断这一批：两段读数都在。
        self.assertEqual([record["ret"] for record in records], [10.0, 10.0])
        text = stderr.getvalue()
        self.assertIn("warning", text)
        self.assertIn("bar_store 连不上", text)
        self.assertIn("2023-01-01_2023-04-01", text)

    def test_benchmark_gets_loaded_universe_and_window(self):
        """传给基准的就是加载出来的 codes 与每段的 start/end；关掉时根本不调。"""
        with mock.patch.object(ab, "pool_buy_hold", return_value=1.0) as bench:
            wf.run_segments(CODES, SEGMENTS, runner=_runner(), pool_bh=True)
        self.assertEqual(
            bench.call_args_list,
            [mock.call(CODES, "2023-01-01", "2023-04-01"),
             mock.call(CODES, "2023-04-01", "2023-07-01")])
        with mock.patch.object(ab, "pool_buy_hold") as unused:
            wf.run_segments(CODES, SEGMENTS, runner=_runner())
        unused.assert_not_called()

    def test_failed_segment_still_carries_bh(self):
        """引擎失败的段也有 `bh`（基准与引擎无关），但仍然没有 `ret`。"""
        def boom(config, task_id):
            raise RuntimeError("engine boom")

        with mock.patch.object(ab, "pool_buy_hold", return_value=7.5):
            records = wf.run_segments(CODES, SEGMENTS, runner=boom,
                                      pool_bh=True)
        for record in records:
            self.assertEqual(set(record), {"label", "error", "bh"})
            self.assertEqual(record["bh"], 7.5)
            self.assertNotIn("ret", record)
        # 关掉时失败行仍是历史形状，一个多余键都没有。
        records = wf.run_segments(CODES, SEGMENTS, runner=boom)
        self.assertEqual(set(records[0]), {"label", "error"})


class WalkForwardBhReuseTest(unittest.TestCase):
    """基准必须**复用** `backtest_regime_ab.pool_buy_hold`，不是抄一份口径。"""

    def test_real_pool_buy_hold_percent_flows_into_record(self):
        """只换掉取数层（`bar_store`）：真实 `pool_buy_hold` 的百分数进记录。

        上面那些用例 patch 的是 `pool_buy_hold` 本身，写死实现也能过；这一条
        把 K 线换成 100 → 110，验证「+10% 记成 10.0」这条路真的走通了。
        """
        class _Store:
            @staticmethod
            def load_bars(code, *, start, end):
                return [{"close": 100.0}, {"close": 110.0}]

        with mock.patch("backend.engine.bar_store", _Store, create=True):
            records = wf.run_segments(CODES, SEGMENTS, runner=_runner(),
                                      pool_bh=True)
        self.assertEqual([record["bh"] for record in records], [10.0, 10.0])


class WalkForwardBhSummaryTest(unittest.TestCase):
    """汇总表：默认逐字节不变，打开后多一列 `bh`。"""

    def test_summary_without_column_is_byte_identical(self):
        summary = wf.summarize([{"ret": 4.0}, {"ret": 6.0}])
        self.assertEqual(wf.format_summary(summary), GOLDEN_SUMMARY)
        self.assertEqual(
            wf.SUMMARY_HEADERS,
            ("n", "ret_mean", "ret_sd", "ret_min", "ret_max", "win_rate",
             "dd_mean", "sharpe", "calmar", "errors"))
        self.assertNotIn("bh", wf.format_summary(summary))

    def test_summary_column_mean_only_over_numeric_bh(self):
        """`bh_mean` 只算有数的段：null、缺键、失败行都不进分母。"""
        summary = wf.summarize([
            {"ret": 1.0, "bh": 10.0},
            {"ret": 2.0, "bh": None},
            {"ret": 3.0},
            {"label": "bad", "error": "boom"},
        ])
        self.assertEqual(summary["n"], 3)
        self.assertEqual(summary["bh_mean"], 10.0)
        table = wf.format_summary(summary, pool_bh=True)
        self.assertEqual(_cells(table.splitlines()[2], _widths(table))[2],
                         "+10.00")

    def test_summary_column_position_and_format(self):
        """`bh` 紧跟 `ret_mean`，单元格与其它百分数列同格式（`+15.00`）。"""
        summary = wf.summarize([{"ret": 4.0, "bh": 10.0},
                                {"ret": 6.0, "bh": 20.0}])
        table = wf.format_summary(summary, pool_bh=True)
        header = table.splitlines()[0].split()
        self.assertEqual(header, list(wf.SUMMARY_HEADERS_BH))
        self.assertEqual(header.index("bh"), header.index("ret_mean") + 1)
        row = _cells(table.splitlines()[2], _widths(table))
        self.assertEqual(row[2], "+15.00")
        self.assertEqual(row[1], "+5.00")       # ret_mean 还在原位
        self.assertEqual(len(row), len(wf.SUMMARY_HEADERS) + 1)

    def test_summary_column_alignment(self):
        """表头、虚线、数据三行的 `bh` 列落在同一段字符上。"""
        summary = wf.summarize([{"ret": 4.0, "bh": -2.5},
                                {"ret": 6.0, "bh": 12.0}])
        table = wf.format_summary(summary, pool_bh=True)
        lines = table.splitlines()
        widths = _widths(table)
        self.assertEqual(len(widths), len(wf.SUMMARY_HEADERS_BH))
        # 每行总宽一致：定宽表不允许某一行悄悄短一截。
        self.assertEqual(len({len(line) for line in lines}), 1)
        self.assertEqual(_cells(lines[0], widths), list(wf.SUMMARY_HEADERS_BH))
        self.assertEqual(_cells(lines[1], widths),
                         ["-" * width for width in widths])
        self.assertEqual(_cells(lines[2], widths)[2], "+4.75")

    def test_summary_empty_with_column_shows_dashes(self):
        """n=0 时 `bh` 列是 `-`（不编 0），表仍是 11 列（末列 errors=0）。"""
        table = wf.format_summary(wf.summarize([]), pool_bh=True)
        cells = _cells(table.splitlines()[2], _widths(table))
        self.assertEqual(cells, ["0"] + ["-"] * 9 + ["0"])


class WalkForwardBhCliTest(unittest.TestCase):
    """`main([...])` 端到端（引擎 stub，不碰 Mongo）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wf-bh-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.codes_path = os.path.join(self.tmp, "codes.txt")
        with open(self.codes_path, "w", encoding="utf-8") as fh:
            fh.write("000001\n600519\n")
        self.out_path = os.path.join(self.tmp, "wf.jsonl")
        self.log_path = os.path.join(self.tmp, "wf.log")

    def _run(self, *extra):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(wf, "BacktestEngine") as engine, \
                mock.patch.object(wf.time, "perf_counter", return_value=0.0), \
                contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            engine.return_value.run.side_effect = [
                {"metrics": _metrics(10.0, -8.0)},
                {"metrics": _metrics(2.0, -3.0)},
            ]
            rc = wf.main([
                "--codes-file", self.codes_path, "--out", self.out_path,
                "--log", self.log_path, "--start", "2023-01-01",
                "--end", "2023-07-01", "--segment-months", "3",
                "--step-months", "3", *extra])
        return rc, stdout.getvalue(), stderr.getvalue()

    def _records(self):
        with open(self.out_path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def _log(self):
        with open(self.log_path, encoding="utf-8") as fh:
            return fh.read()

    def test_help_lists_flag_without_crashing(self):
        """`--help` 能跑通：argparse 对 help 做 `%` 插值，文案里的百分号要写 `%%`。"""
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = wf.main(["--help"])
        self.assertEqual(rc, 0)
        self.assertIn("--pool-bh", stdout.getvalue())

    def test_cli_without_flag_is_byte_identical(self):
        """默认：stdout（记录 + 表格）逐字节等于历史产物，日志里没有 pool_bh。"""
        rc, stdout, stderr = self._run()
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(stdout, GOLDEN_CLI_STDOUT)
        for record in self._records():
            self.assertNotIn("bh", record)
        log = self._log()
        self.assertNotIn("pool_bh", log)
        self.assertNotIn('"bh"', log)

    def test_cli_with_flag_adds_bh_everywhere(self):
        """打开：记录有 `bh`、表格有 `bh` 列、日志每段一行 `pool_bh=...`。"""
        with mock.patch.object(ab, "pool_buy_hold",
                               side_effect=[12.5, None]):
            rc, stdout, stderr = self._run("--pool-bh")
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, "")
        records = self._records()
        self.assertEqual([record["bh"] for record in records], [12.5, None])
        self.assertIn('"bh": null', stdout)
        lines = stdout.splitlines()
        self.assertEqual(lines[2].split()[2], "bh")
        self.assertEqual(_cells(lines[4], _widths("\n".join(lines[2:])))[2],
                         "+12.50")
        log = self._log()
        self.assertIn("[2023-01-01_2023-04-01] pool_bh=12.5", log)
        self.assertIn("[2023-04-01_2023-07-01] pool_bh=None", log)

    def test_cli_flag_survives_benchmark_exception(self):
        """基准整批失败也只是 stderr warning：rc 仍是 0，读数一个不少。"""
        with mock.patch.object(ab, "pool_buy_hold",
                               side_effect=RuntimeError("no bars")):
            rc, stdout, stderr = self._run("--pool-bh")
        self.assertEqual(rc, 0)
        self.assertIn("warning", stderr)
        self.assertIn("no bars", stderr)
        records = self._records()
        self.assertEqual([record["bh"] for record in records], [None, None])
        self.assertEqual([record["ret"] for record in records], [10.0, 2.0])
        lines = stdout.splitlines()
        self.assertEqual(_cells(lines[4], _widths("\n".join(lines[2:])))[2],
                         "-")


if __name__ == "__main__":
    unittest.main(verbosity=2)
