"""`backend.scripts.backtest_matrix` 的单元测试：不连 Mongo、不跑真回测、不起子进程。

引擎只在 worker 的 `_run_backtest()` 里延迟 import，主进程则通过
`subprocess.run` 拉起子进程 —— 两条路径都在这里打桩：主流程统一
`mock.patch("backend.scripts.backtest_matrix.subprocess.run")`，worker 模式
`mock.patch.object(matrix, "_run_backtest")`。纯函数（窗口 / 格子 / 标签 /
配置 / 摘要 / 协议解析）直接调，CLI 用 `main(argv)` 返回值 + redirect 收输出。
"""
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from backend.scripts import backtest_matrix as matrix

CODES = ["600519", "000858", "159915", "510300"]

# `--limit` 用例的清单：必须比截断值长，才分得清「前 N 只」与「全部」。
# 顺序刻意不是按代码值排序（601318 在 159915 之前），用来证明截的是文件序。
LIMIT_CODES = ["600519", "000858", "601318", "159915", "510300",
               "600036", "000001", "601988"]
ORDERS = [
    {"date": "2024-01-02", "code": "600519", "action": "买入",
     "price": 10.0, "quantity": 100},
    {"date": "2024-02-01", "code": "600519", "action": "卖出",
     "price": 11.0, "quantity": 100},
]

WINDOW = {"start": "2024-01-01", "end": "2024-03-01",
          "window": "2024-01-01_2024-03-01"}
WINDOW_2 = {"start": "2024-06-01", "end": "2024-08-31",
            "window": "2024-06-01_2024-08-31"}


def _cell(max_stocks=5, top_n=2, hold_days=0, stop_losers=0, window=WINDOW):
    """造一个完整格子（字段与 build_cells 的产物一致）。"""
    return {
        "window": window["window"],
        "start": window["start"],
        "end": window["end"],
        "max_stocks": max_stocks,
        "top_n": top_n,
        "hold_days": hold_days,
        "stop_losers": stop_losers,
    }


def _row(cell, total_return=10.0, trades=3, sha="abc123", sec=0.01):
    """造一条成功记录（worker 协议里的形状）。"""
    return {
        "cell": cell,
        "metrics": {"total_return": total_return, "total_trades": trades},
        "orders_sha1": sha,
        "sec": sec,
    }


def _bad_row(cell, error="boom"):
    return {"cell": cell, "error": error, "stderr_tail": "RuntimeError: boom"}


def _result_stdout(cell, ret=10.0, trades=3, sha="abc123", sec=0.01,
                   with_logs=True):
    """worker 的 stdout：日志在前，RESULT_JSON 行在最后。"""
    payload = {
        "cell": cell,
        "metrics": {"total_return": ret, "total_trades": trades},
        "orders_sha1": sha,
        "sec": sec,
    }
    line = matrix.RESULT_PREFIX + json.dumps(payload, ensure_ascii=True)
    return f"engine log line\nnoise\n{line}\n" if with_logs else line


def _completed(stdout="", returncode=0, stderr=""):
    """mock `subprocess.run` 的返回值形状。"""
    return mock.Mock(returncode=returncode, stdout=stdout, stderr=stderr)


def _payload_of(command):
    """从子进程命令的最后一个参数读出 payload 文件。"""
    with open(command[-1], "r", encoding="utf-8") as fh:
        return json.load(fh)


def _fake_success(ret=None):
    """按格子返回成功结果；`ret` 是 `cell -> total_return` 的函数。"""
    def fake(command, **kwargs):
        cell = _payload_of(command)["cell"]
        value = ret(cell) if ret is not None else 10.0
        return _completed(_result_stdout(cell, ret=value))
    return fake


def _run_cli(argv):
    """跑 `main(argv)` 并把 stdout/stderr 收回来（`main` 返回 int）。"""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = matrix.main(argv)
    return rc, out.getvalue(), err.getvalue()


class _MatrixTempDirCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="backtest-matrix-")

        # worker 路径的 `_preload_metrics()` 会去问真 Mongo；用例统一打桩，
        # 免得装了 pymongo 的机器上跑单测时意外连库。需要看调用细节的用例
        # 在自己的作用域里再 patch 一次即可（内层覆盖外层）。
        preload = mock.patch("backend.engine.metrics_store.preload",
                             return_value={"codes": len(CODES), "rows": 2})
        preload.start()
        self.addCleanup(preload.stop)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def path(self, name):
        return os.path.join(self.tmpdir, name)

    def write_codes(self, codes=CODES, name="codes.txt"):
        target = self.path(name)
        with open(target, "w", encoding="utf-8", newline="\n") as fh:
            for code in codes:
                fh.write(code + "\n")
        return target

    def argv(self, *extra, codes_file=None, out=None):
        """默认给齐 --codes-file 与 --out（避免往仓库根写默认报告）。"""
        return [
            "--codes-file", codes_file or self.write_codes(),
            "--out", out or self.path("matrix.json"),
            *extra,
        ]


# ── 纯函数：窗口 / 格子 ─────────────────────────────────────────────────────

class BuildWindowsTest(unittest.TestCase):
    def test_duplicate_windows_are_collapsed(self):
        windows = matrix.build_windows(
            ["2024-01-01", "2024-01-01"], ["2024-03-01", "2024-03-01"])

        self.assertEqual(len(windows), 1)
        self.assertEqual(windows[0]["window"], "2024-01-01_2024-03-01")

    def test_window_count_mismatch_raises(self):
        with self.assertRaises(ValueError):
            matrix.build_windows(["2024-01-01", "2024-06-01"],
                                 ["2024-03-01"])

    def test_start_after_end_raises(self):
        with self.assertRaises(ValueError):
            matrix.build_windows(["2025-01-01"], ["2024-01-01"])

    def test_bad_date_raises(self):
        with self.assertRaises(ValueError):
            matrix.build_windows(["2024/01/01"], ["2024-03-01"])


class MatrixBuildCellsTest(unittest.TestCase):
    def test_order_is_m_then_t_then_h_then_sl_ascending(self):
        cells = matrix.build_cells(
            [WINDOW], [8, 5], [3, 2], [10, 0], [45, 0])

        combos = [(c["max_stocks"], c["top_n"], c["hold_days"],
                   c["stop_losers"]) for c in cells]
        expected = [(m, t, h, sl)
                    for m in (5, 8)
                    for t in (2, 3)
                    for h in (0, 10)
                    for sl in (0, 45)]
        self.assertEqual(combos, expected)
        self.assertEqual(len(cells), 16)

    def test_duplicate_values_are_deduped(self):
        cells = matrix.build_cells(
            [WINDOW], [8, 5, 8, 5], [2, 2], [0, 0], [0, 0])

        combos = [(c["max_stocks"], c["top_n"]) for c in cells]
        self.assertEqual(combos, [(5, 2), (8, 2)])
        labels = [matrix.cell_label(cell) for cell in cells]
        self.assertEqual(len(labels), len(set(labels)))

    def test_multiple_windows_keep_cli_order_and_prefix(self):
        cells = matrix.build_cells(
            [WINDOW, WINDOW_2], [5, 8], [2], [0], [0])

        self.assertEqual(len(cells), 4)
        self.assertEqual([c["window"] for c in cells],
                         [WINDOW["window"]] * 2 + [WINDOW_2["window"]] * 2)
        self.assertTrue(matrix.cell_label(cells[0]).startswith(
            WINDOW["window"]))
        self.assertTrue(matrix.cell_label(cells[-1]).startswith(
            WINDOW_2["window"]))

    def test_duplicate_windows_are_not_doubled(self):
        cells = matrix.build_cells(
            [WINDOW, dict(WINDOW)], [5, 8], [2], [0], [0])

        self.assertEqual(len(cells), 2)

    def test_empty_dimension_yields_no_cells(self):
        self.assertEqual(
            matrix.build_cells([WINDOW], [], [2], [0], [0]), [])


class CellLabelTest(unittest.TestCase):
    def test_label_format(self):
        self.assertEqual(matrix.cell_label(_cell()),
                         "2024-01-01_2024-03-01 m5 t2 h0 sl0")

    def test_label_is_independent_of_dict_key_order(self):
        plain = _cell(max_stocks=8, top_n=3, hold_days=10, stop_losers=45)
        reordered = {
            "stop_losers": 45, "hold_days": 10, "top_n": 3,
            "max_stocks": 8, "end": "2024-03-01", "start": "2024-01-01",
            "window": "2024-01-01_2024-03-01",
        }

        self.assertEqual(matrix.cell_label(plain),
                         "2024-01-01_2024-03-01 m8 t3 h10 sl45")
        self.assertEqual(matrix.cell_label(plain),
                         matrix.cell_label(reordered))

    def test_label_falls_back_to_start_end(self):
        cell = _cell()
        cell.pop("window")

        self.assertEqual(matrix.cell_label(cell),
                         "2024-01-01_2024-03-01 m5 t2 h0 sl0")


# ── 纯函数：引擎配置 ────────────────────────────────────────────────────────

class MatrixBuildConfigTest(unittest.TestCase):
    def test_config_matches_engine_contract(self):
        config = matrix.build_config(_cell(), CODES, 100_000)

        self.assertEqual(set(config), {
            "universe", "start_date", "end_date", "initial_cash",
            "top_n", "risk_overrides", "prefetch_write",
        })
        # 引擎只认 risk_overrides.max_stocks；顶层写 max_stocks/cash 会被静默忽略。
        self.assertNotIn("max_stocks", config)
        self.assertNotIn("cash", config)
        self.assertEqual(config["universe"], CODES)
        self.assertEqual(config["start_date"], "2024-01-01")
        self.assertEqual(config["end_date"], "2024-03-01")
        self.assertIsInstance(config["initial_cash"], float)
        self.assertEqual(config["initial_cash"], 100_000.0)
        self.assertEqual(config["top_n"], 2)
        self.assertEqual(config["risk_overrides"], {"max_stocks": 5})
        self.assertIs(config["prefetch_write"], False)  # 默认只读

    def test_prefetch_write_defaults_to_false(self):
        config = matrix.build_config(_cell(), CODES, 100_000)

        self.assertIn("prefetch_write", config)         # 不依赖引擎默认值
        self.assertIs(config["prefetch_write"], False)

    def test_prefetch_write_can_be_enabled(self):
        config = matrix.build_config(_cell(), CODES, 100_000,
                                     prefetch_write=True)

        self.assertIs(config["prefetch_write"], True)

    def test_rotation_omitted_when_both_disabled(self):
        for cell in (_cell(hold_days=0, stop_losers=0),
                     _cell(hold_days=-3, stop_losers=-1)):
            self.assertNotIn("rotation",
                             matrix.build_config(cell, CODES, 100_000))

    def test_rotation_only_carries_positive_buckets(self):
        hold_only = matrix.build_config(_cell(hold_days=10), CODES, 100_000)
        self.assertEqual(hold_only["rotation"], {"max_hold_days": 10})

        stop_only = matrix.build_config(_cell(stop_losers=45), CODES, 100_000)
        self.assertEqual(stop_only["rotation"],
                         {"stop_losers_after_days": 45})

        both = matrix.build_config(_cell(hold_days=10, stop_losers=45),
                                   CODES, 100_000)
        self.assertEqual(both["rotation"],
                         {"max_hold_days": 10, "stop_losers_after_days": 45})


# ── 纯函数：汇总 ────────────────────────────────────────────────────────────

class MatrixSummarizeTest(unittest.TestCase):
    def test_sorted_by_total_return_desc(self):
        summary = matrix.summarize([
            _row(_cell(max_stocks=5), 5.0),
            _row(_cell(max_stocks=8), 20.0),
            _row(_cell(max_stocks=6), -3.0),
        ])

        self.assertEqual([row["cell"]["max_stocks"] for row in summary["rows"]],
                         [8, 5, 6])
        self.assertEqual(summary["cells"], 3)
        self.assertEqual(summary["ok"], 3)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(summary["best"]["total_return"], 20.0)
        self.assertEqual(summary["best"]["label"],
                         "2024-01-01_2024-03-01 m8 t2 h0 sl0")

    def test_ties_broken_by_label_ascending(self):
        summary = matrix.summarize([
            _row(_cell(max_stocks=8), 10.0),
            _row(_cell(max_stocks=5), 10.0),
        ])

        self.assertEqual([row["cell"]["max_stocks"] for row in summary["rows"]],
                         [5, 8])

    def test_failure_rows_are_kept_last_and_counted(self):
        summary = matrix.summarize([
            _bad_row(_cell(max_stocks=9), "worker 退出码 1"),
            _row(_cell(max_stocks=5), 7.0),
        ])

        self.assertEqual(summary["cells"], 2)
        self.assertEqual(summary["ok"], 1)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["rows"][-1]["error"], "worker 退出码 1")
        self.assertEqual(summary["best"]["label"],
                         "2024-01-01_2024-03-01 m5 t2 h0 sl0")

    def test_missing_total_return_sorts_after_numeric_rows(self):
        broken = _row(_cell(max_stocks=9))
        broken["metrics"] = {}
        zero = _row(_cell(max_stocks=5), 0.0)

        summary = matrix.summarize([broken, zero])

        self.assertEqual([row["cell"]["max_stocks"] for row in summary["rows"]],
                         [5, 9])
        self.assertEqual(summary["best"]["total_return"], 0.0)

    def test_empty_rows(self):
        summary = matrix.summarize([])

        self.assertEqual(summary["cells"], 0)
        self.assertEqual(summary["ok"], 0)
        self.assertEqual(summary["failed"], 0)
        self.assertIsNone(summary["best"])
        self.assertEqual(summary["rows"], [])


# ── 纯函数：worker 协议解析 ─────────────────────────────────────────────────

class ParseWorkerOutputTest(unittest.TestCase):
    def test_parses_result_after_log_lines(self):
        line = matrix.RESULT_PREFIX + json.dumps({"ok": 1})
        stdout = f"2026-01-01 INFO start\nengine noise\n{line}\n"

        self.assertEqual(matrix.parse_worker_output(stdout), {"ok": 1})

    def test_ignores_dirty_lines_around_result(self):
        line = matrix.RESULT_PREFIX + json.dumps({"ok": 1})
        stdout = f"\r\nnot json at all\n{line}\ntrailing garbage\n\n"

        self.assertEqual(matrix.parse_worker_output(stdout), {"ok": 1})

    def test_missing_marker_raises(self):
        stdout = "engine log only\nno result here\n"

        with self.assertRaises(matrix.MatrixError):
            matrix.parse_worker_output(stdout)

    def test_invalid_json_raises(self):
        stdout = matrix.RESULT_PREFIX + "{not-json}\n"

        with self.assertRaises(matrix.MatrixError) as ctx:
            matrix.parse_worker_output(stdout)
        self.assertIn("JSON", str(ctx.exception))

    def test_non_object_payload_raises(self):
        stdout = matrix.RESULT_PREFIX + "[1, 2, 3]\n"

        with self.assertRaises(matrix.MatrixError):
            matrix.parse_worker_output(stdout)


# ── worker 模式 ─────────────────────────────────────────────────────────────

class WorkerModeTest(_MatrixTempDirCase):
    def payload(self):
        return {"cell": _cell(), "universe": CODES, "cash": 100_000.0}

    def test_bad_inline_json_returns_2(self):
        rc, out, err = _run_cli(["--worker-json", "{oops"])

        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("JSON", err)
        self.assertNotIn("Traceback", err)

    def test_missing_payload_file_returns_2(self):
        rc, out, err = _run_cli(
            ["--worker", "--payload", self.path("nope.json")])

        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("载荷", err)
        self.assertNotIn("Traceback", err)

    def test_worker_reads_payload_file_and_emits_result(self):
        path = self.path("payload.json")
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(self.payload(), fh)
        fake = {"status": "done", "metrics": {"total_return": 1.5},
                "orders": ORDERS}

        with mock.patch.object(matrix, "_run_backtest", return_value=fake):
            rc, out, err = _run_cli(["--worker", "--payload", path])

        self.assertEqual(rc, 0, err)
        record = matrix.parse_worker_output(out)
        self.assertEqual(record["cell"], _cell())
        self.assertEqual(record["metrics"]["total_return"], 1.5)
        self.assertEqual(record["orders_sha1"], matrix.hash_orders(ORDERS))
        self.assertIsInstance(record["sec"], float)

    def test_worker_preloads_cell_universe_before_engine(self):
        path = self.path("payload.json")
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(self.payload(), fh)
        order = []

        def fake_preload(kind, codes):
            order.append(("preload", kind, list(codes)))
            return {"codes": len(codes), "rows": 726}

        def fake_run(config, task_id):
            order.append(("engine", list(config["universe"])))
            return {"status": "done", "metrics": {"total_return": 1.5},
                    "orders": ORDERS}

        with mock.patch("backend.engine.metrics_store.preload",
                        side_effect=fake_preload) as preload, \
                mock.patch.object(matrix, "_run_backtest", side_effect=fake_run):
            rc, out, err = _run_cli(["--worker", "--payload", path])

        self.assertEqual(rc, 0, err)
        # worker 在自己进程里、构造引擎前预载该格 payload 的 universe。
        self.assertEqual(preload.call_args, mock.call("fund_flow", CODES))
        self.assertEqual([step[0] for step in order], ["preload", "engine"])
        self.assertEqual(matrix.parse_worker_output(out)["metrics"]["total_return"],
                         1.5)

    def test_worker_preload_failure_still_emits_result(self):
        fake = {"status": "done", "metrics": {"total_return": 1.5},
                "orders": ORDERS}

        with mock.patch("backend.engine.metrics_store.preload",
                        side_effect=RuntimeError("mongo down")), \
                mock.patch.object(matrix, "_run_backtest", return_value=fake):
            rc, out, err = _run_cli(
                ["--worker-json", json.dumps(self.payload())])

        # 预载只是加速：失败静默退回按需缓存，格子照样成功。
        self.assertEqual(rc, 0, err)
        self.assertEqual(matrix.parse_worker_output(out)["metrics"]["total_return"],
                         1.5)
        self.assertNotIn("Traceback", err)

    def test_worker_reads_prefetch_write_from_payload(self):
        captured = {}

        def fake_run(config, task_id):
            captured["config"] = config
            return {"status": "done", "metrics": {"total_return": 1.5},
                    "orders": ORDERS}

        payload = dict(self.payload(), prefetch_write=True)
        with mock.patch.object(matrix, "_run_backtest", side_effect=fake_run):
            rc, _, err = _run_cli(["--worker-json", json.dumps(payload)])

        self.assertEqual(rc, 0, err)
        config = captured["config"]
        self.assertIn("prefetch_write", config)
        self.assertIs(config["prefetch_write"], True)

    def test_worker_defaults_missing_prefetch_write_to_read_only(self):
        captured = {}

        def fake_run(config, task_id):
            captured["config"] = config
            return {"status": "done", "metrics": {"total_return": 1.5},
                    "orders": ORDERS}

        # 旧载荷没有这个键：必须按只读处理，不能因为缺字段就允许写库。
        self.assertNotIn("prefetch_write", self.payload())
        with mock.patch.object(matrix, "_run_backtest", side_effect=fake_run):
            rc, _, err = _run_cli(["--worker-json", json.dumps(self.payload())])

        self.assertEqual(rc, 0, err)
        self.assertIs(captured["config"]["prefetch_write"], False)

    def test_worker_engine_status_error_returns_1_with_error_line(self):
        fake = {"status": "error", "error": "无交易日数据"}

        with mock.patch.object(matrix, "_run_backtest", return_value=fake):
            rc, out, _ = _run_cli(
                ["--worker-json", json.dumps(self.payload())])

        self.assertEqual(rc, 1)
        record = matrix.parse_worker_output(out)
        self.assertIn("无交易日数据", record["error"])

    def test_worker_engine_exception_returns_1_with_error_line(self):
        with mock.patch.object(matrix, "_run_backtest",
                               side_effect=RuntimeError("boom")):
            rc, out, _ = _run_cli(
                ["--worker-json", json.dumps(self.payload())])

        self.assertEqual(rc, 1)
        record = matrix.parse_worker_output(out)
        self.assertIn("RuntimeError", record["error"])
        self.assertIn("boom", record["error"])


# ── worker 命令行拼装 ──────────────────────────────────────────────────────

class WorkerCommandTest(unittest.TestCase):
    """回归：父进程拼出的 worker 命令行必须能被 worker 自己的 argparse 接受。

    线上第一次真跑矩阵时，每格都以 `unrecognized arguments: cell-001.json`
    退出 2 —— 原因是命令写成 `--worker <payload>`，而 `--worker` 是布尔开关，
    载荷得走 `--payload PATH`。旧单测只直接调 `_run_cli()`，覆盖不到拼装路径。
    """

    def test_command_uses_payload_flag_not_positional(self):
        cmd = matrix._worker_command("/tmp/cell-001.json")

        self.assertEqual(cmd[1:], ["-m", matrix.WORKER_MODULE,
                                   "--worker", "--payload",
                                   "/tmp/cell-001.json"])

    def test_command_is_accepted_by_worker_parser(self):
        cmd = matrix._worker_command("/tmp/cell-001.json")

        # 去掉解释器与 `-m module` 两段，剩下的就是 worker 视角的 argv。
        args = matrix._build_parser().parse_args(cmd[3:])

        self.assertTrue(args.worker)
        self.assertEqual(args.payload, "/tmp/cell-001.json")

    def test_run_cell_writes_prefetch_write_into_payload(self):
        cell = _cell()
        done = mock.Mock(returncode=0, stderr="",
                         stdout=matrix.RESULT_PREFIX + json.dumps(_row(cell)))

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(matrix.subprocess, "run", return_value=done):
                matrix._run_cell(cell, CODES, 100_000.0, 30, tmp, 1)
                with open(os.path.join(tmp, "cell-001.json"), "r",
                          encoding="utf-8") as fh:
                    # 默认只读：父进程不传就是 False，不是「省略」。
                    self.assertIs(json.load(fh)["prefetch_write"], False)

            with mock.patch.object(matrix.subprocess, "run", return_value=done):
                matrix._run_cell(cell, CODES, 100_000.0, 30, tmp, 2,
                                 prefetch_write=True)
                with open(os.path.join(tmp, "cell-002.json"), "r",
                          encoding="utf-8") as fh:
                    self.assertIs(json.load(fh)["prefetch_write"], True)

    def test_run_cell_spawns_worker_with_payload_flag(self):
        cell = _cell()
        payload = {"cell": cell, "metrics": {"total_return": 1.0},
                   "orders_sha1": "abc", "sec": 0.1}
        done = mock.Mock(returncode=0, stderr="",
                         stdout=matrix.RESULT_PREFIX + json.dumps(payload))

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(matrix.subprocess, "run",
                                   return_value=done) as run:
                record = matrix._run_cell(cell, CODES, 100_000.0, 30, tmp, 1)

            expected_payload = os.path.join(tmp, "cell-001.json")
            self.assertTrue(os.path.exists(expected_payload))

        cmd = run.call_args.args[0]
        self.assertEqual(cmd, matrix._worker_command(expected_payload))
        self.assertIn("--payload", cmd)
        self.assertEqual(record["metrics"], {"total_return": 1.0})
        self.assertEqual(record["orders_sha1"], "abc")


# ── CLI 编排 ────────────────────────────────────────────────────────────────

class MatrixCliTest(_MatrixTempDirCase):
    def test_help_returns_0(self):
        rc, out, _ = _run_cli(["--help"])

        self.assertEqual(rc, 0)
        self.assertIn("--codes-file", out)
        self.assertIn("--max-stocks", out)
        self.assertIn("--workers", out)
        self.assertIn("--timeout", out)

    def test_prefetch_write_flag_reaches_every_worker_payload(self):
        payloads = []

        def fake(command, **kwargs):
            payload = _payload_of(command)
            payloads.append(payload)
            return _completed(_result_stdout(payload["cell"]))

        with mock.patch("backend.scripts.backtest_matrix.subprocess.run",
                        side_effect=fake):
            rc, _, err = _run_cli(self.argv(
                "--max-stocks", "5,6", "--workers", "1"))
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(payloads), 2)
        for payload in payloads:
            self.assertIn("prefetch_write", payload)
            self.assertIs(payload["prefetch_write"], False)

        payloads.clear()
        with mock.patch("backend.scripts.backtest_matrix.subprocess.run",
                        side_effect=fake):
            rc, _, err = _run_cli(self.argv(
                "--max-stocks", "5,6", "--workers", "1", "--prefetch-write"))
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(payloads), 2)
        for payload in payloads:
            self.assertIs(payload["prefetch_write"], True)

    def test_help_documents_why_read_only_is_the_default(self):
        text = " ".join(matrix._build_parser().format_help().split())

        self.assertIn("--prefetch-write", text)
        self.assertIn("实验不能改实验数据", text)

    def test_missing_codes_file_returns_2(self):
        with mock.patch("backend.scripts.backtest_matrix.subprocess.run") as run:
            rc, out, err = _run_cli(["--out", self.path("m.json")])

        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--codes-file", err)
        run.assert_not_called()

    def test_nonexistent_codes_file_returns_2(self):
        with mock.patch("backend.scripts.backtest_matrix.subprocess.run") as run:
            rc, out, err = _run_cli([
                "--codes-file", self.path("nope.txt"),
                "--out", self.path("m.json"),
            ])

        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("读不了", err)
        self.assertNotIn("Traceback", err)
        run.assert_not_called()

    def test_empty_codes_file_returns_2(self):
        empty = self.path("empty.txt")
        with open(empty, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("# 全被注释掉\n\n")

        with mock.patch("backend.scripts.backtest_matrix.subprocess.run") as run:
            rc, _, err = _run_cli(self.argv(
                codes_file=empty, out=self.path("m.json")))

        self.assertEqual(rc, 2)
        self.assertIn("没有可用代码", err)
        run.assert_not_called()

    def test_negative_grid_value_returns_2(self):
        with mock.patch("backend.scripts.backtest_matrix.subprocess.run") as run:
            rc, out, err = _run_cli(self.argv("--max-stocks=5,-1"))

        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--max-stocks", err)
        run.assert_not_called()

    def test_workers_below_one_returns_2(self):
        with mock.patch("backend.scripts.backtest_matrix.subprocess.run") as run:
            rc, _, err = _run_cli(self.argv("--workers", "0"))

        self.assertEqual(rc, 2)
        self.assertIn("--workers", err)
        run.assert_not_called()

    def test_bad_filter_type_returns_2(self):
        with mock.patch("backend.scripts.backtest_matrix.subprocess.run") as run:
            rc, _, err = _run_cli(self.argv("--filter-type", "bond"))

        self.assertEqual(rc, 2)
        self.assertIn("--filter-type", err)
        run.assert_not_called()

    def test_window_count_mismatch_returns_2(self):
        with mock.patch("backend.scripts.backtest_matrix.subprocess.run") as run:
            rc, _, err = _run_cli(self.argv(
                "--start", "2024-01-01,2024-06-01",
                "--end", "2024-03-01"))

        self.assertEqual(rc, 2)
        self.assertIn("一一对应", err)
        run.assert_not_called()

    def test_success_reports_and_exits_0(self):
        with mock.patch("backend.scripts.backtest_matrix.subprocess.run",
                        side_effect=_fake_success()) as run:
            rc, out, err = _run_cli(self.argv(
                "--max-stocks", "5", "--top-n", "2", "--workers", "1"))

        self.assertEqual(rc, 0, err)
        self.assertIn("cells=1 ok=1 failed=0", out)
        self.assertIn("m5 t2 h0 sl0", out)
        self.assertEqual(run.call_count, 1)
        # 子进程必须以仓库根为 cwd，否则 `-m backend...` 找不到包。
        self.assertEqual(run.call_args.kwargs["cwd"], str(matrix.REPO_ROOT))
        self.assertEqual(run.call_args.kwargs["timeout"], matrix.DEFAULT_TIMEOUT)

    def test_parent_process_does_not_preload(self):
        # 快照是进程内字典：父进程预载不会被子进程继承，只会白跑一次查询。
        with mock.patch("backend.scripts.backtest_matrix.subprocess.run",
                        side_effect=_fake_success()) as run, \
                mock.patch("backend.engine.metrics_store.preload") as preload:
            rc, _, err = _run_cli(self.argv(
                "--max-stocks", "5", "--workers", "1"))

        self.assertEqual(rc, 0, err)
        self.assertEqual(run.call_count, 1)
        preload.assert_not_called()

    def test_out_json_structure_and_window_prefix(self):
        target = self.path(os.path.join("nested", "matrix.json"))
        argv = self.argv(
            "--start", "2024-01-01,2024-06-01",
            "--end", "2024-03-01,2024-08-31",
            "--max-stocks", "5,8", "--top-n", "2", "--workers", "1",
            out=target)

        def ret(cell):
            base = 10.0 + cell["max_stocks"]
            return base + (100.0 if cell["window"].startswith("2024-06") else 0)

        with mock.patch("backend.scripts.backtest_matrix.subprocess.run",
                        side_effect=_fake_success(ret)):
            rc, _, err = _run_cli(argv)

        self.assertEqual(rc, 0, err)
        with open(target, "r", encoding="utf-8") as fh:
            text = fh.read()
        self.assertTrue(text.endswith("\n"))
        payload = json.loads(text)

        self.assertEqual(set(payload), {
            "codes", "cash", "workers", "timeout", "windows", "grid",
            "summary", "rows",
        })
        self.assertEqual([w["window"] for w in payload["windows"]],
                         [WINDOW["window"], WINDOW_2["window"]])
        self.assertEqual(payload["grid"]["max_stocks"], [5, 8])
        self.assertEqual(payload["summary"]["cells"], 4)
        self.assertEqual(payload["summary"]["ok"], 4)
        self.assertEqual(payload["summary"]["failed"], 0)
        self.assertTrue(payload["summary"]["best"]["label"].startswith(
            WINDOW_2["window"]))

        self.assertEqual(len(payload["rows"]), 4)
        for row in payload["rows"]:
            self.assertEqual(set(row), {"cell", "metrics", "orders_sha1", "sec"})
            self.assertIn(row["cell"]["window"],
                          [WINDOW["window"], WINDOW_2["window"]])
        # 收益降序：6 月窗口（+100）排在前，同窗口内 m8 高于 m5。
        self.assertEqual([row["cell"]["window"] for row in payload["rows"]],
                         [WINDOW_2["window"], WINDOW_2["window"],
                          WINDOW["window"], WINDOW["window"]])
        self.assertEqual([row["cell"]["max_stocks"] for row in payload["rows"]],
                         [8, 5, 8, 5])

    def test_subprocess_failure_is_recorded_and_others_continue(self):
        good_cell = _cell(max_stocks=8)
        side_effect = [
            _completed(stdout="", returncode=1,
                       stderr="Traceback (most recent call last):\n"
                              "RuntimeError: boom"),
            _completed(stdout=_result_stdout(good_cell)),
        ]
        target = self.path("matrix.json")
        argv = self.argv("--max-stocks", "5,8", "--top-n", "2",
                         "--workers", "1", out=target)

        with mock.patch("backend.scripts.backtest_matrix.subprocess.run",
                        side_effect=side_effect) as run:
            rc, out, err = _run_cli(argv)

        self.assertEqual(rc, 1)
        self.assertEqual(run.call_count, 2)          # 失败没有中断后面的格子
        self.assertIn("错误", err)
        self.assertIn("cells=2 ok=1 failed=1", out)

        with open(target, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        failed = payload["rows"][-1]
        self.assertEqual(set(failed), {"cell", "error", "stderr_tail"})
        self.assertEqual(failed["cell"]["max_stocks"], 5)
        self.assertIn("退出码 1", failed["error"])
        self.assertIn("boom", failed["stderr_tail"])
        self.assertEqual(payload["summary"]["failed"], 1)

    def test_missing_result_marker_is_recorded_as_failure(self):
        target = self.path("matrix.json")
        argv = self.argv("--max-stocks", "5", "--workers", "1", out=target)

        with mock.patch("backend.scripts.backtest_matrix.subprocess.run",
                        return_value=_completed(stdout="engine log only\n")):
            rc, _, err = _run_cli(argv)

        self.assertEqual(rc, 1)
        self.assertIn("RESULT_JSON", err)
        with open(target, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertIn("RESULT_JSON", payload["rows"][0]["error"])

    def test_timeout_is_recorded_as_failure(self):
        argv = self.argv("--max-stocks", "5", "--workers", "1",
                         "--timeout", "1")

        with mock.patch(
                "backend.scripts.backtest_matrix.subprocess.run",
                side_effect=matrix.subprocess.TimeoutExpired(["python"], 1)):
            rc, out, _ = _run_cli(argv)

        self.assertEqual(rc, 1)
        self.assertIn("cells=1 ok=0 failed=1", out)
        with open(self.path("matrix.json"), "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertIn("超时", payload["rows"][0]["error"])

    def test_worker_concurrency_never_exceeds_limit(self):
        lock = threading.Lock()
        state = {"current": 0, "peak": 0}

        def fake(command, **kwargs):
            cell = _payload_of(command)["cell"]
            with lock:
                state["current"] += 1
                state["peak"] = max(state["peak"], state["current"])
            time.sleep(0.08)
            with lock:
                state["current"] -= 1
            return _completed(_result_stdout(cell))

        argv = self.argv("--max-stocks", "5,6,7", "--top-n", "2,3",
                         "--workers", "3")

        with mock.patch("backend.scripts.backtest_matrix.subprocess.run",
                        side_effect=fake) as run:
            rc, out, err = _run_cli(argv)

        self.assertEqual(rc, 0, err)
        self.assertEqual(run.call_count, 6)
        self.assertLessEqual(state["peak"], 3)
        self.assertGreaterEqual(state["peak"], 2)   # 确实并发，不是串行
        self.assertIn("cells=6 ok=6 failed=0", out)

    def test_quiet_suppresses_per_cell_lines(self):
        with mock.patch("backend.scripts.backtest_matrix.subprocess.run",
                        side_effect=_fake_success()):
            rc, out, _ = _run_cli(self.argv(
                "--max-stocks", "5", "--workers", "1", "--quiet"))

        self.assertEqual(rc, 0)
        self.assertNotIn("[1/", out)
        self.assertIn("cells=1 ok=1 failed=0", out)

    def test_out_write_failure_returns_2(self):
        with mock.patch("backend.scripts.backtest_matrix.subprocess.run",
                        side_effect=_fake_success()):
            rc, out, err = _run_cli(self.argv(
                "--max-stocks", "5", "--workers", "1",
                out=self.tmpdir))

        self.assertEqual(rc, 2)
        self.assertIn("cells=1 ok=1 failed=0", out)   # 报告先打，再报写失败
        self.assertIn("写不了 --out", err)


# ── --limit：父进程截断，随 cell 下发 ──────────────────────────────────────

class MatrixLimitTest(_MatrixTempDirCase):
    """`--limit N` 截的是清单文件序的前 N 只，不是随机抽样。

    落点与 `backtest_pool --codes-file --limit` 一致（类型过滤之后）；差别只在
    父子进程：截断发生在父进程，截断后的清单随 cell 写进 payload["universe"]，
    worker 不会再读清单文件、也不会再截一次。
    """

    def setUp(self):
        super().setUp()
        self.codes_path = self.write_codes(LIMIT_CODES, name="limit-codes.txt")

    def universes(self, *extra):
        """跑一次矩阵（断言成功），返回每个 worker 载荷里的 universe。"""
        payloads = []

        def fake(command, **kwargs):
            payload = _payload_of(command)
            payloads.append(payload)
            return _completed(_result_stdout(payload["cell"]))

        with mock.patch("backend.scripts.backtest_matrix.subprocess.run",
                        side_effect=fake):
            rc, _, err = _run_cli(self.argv(
                "--max-stocks", "5,6", "--workers", "1",
                *extra, codes_file=self.codes_path))
        self.assertEqual(rc, 0, err)
        return [payload["universe"] for payload in payloads]

    def test_limit_absent_and_zero_send_the_full_filtered_list(self):
        for extra in ((), ("--limit", "0")):
            with self.subTest(extra=extra):
                self.assertEqual(self.universes(*extra),
                                 [LIMIT_CODES, LIMIT_CODES])
        # 「完整」指完整过滤结果：先过滤再截断，limit=0 不该把过滤结果截短。
        self.assertEqual(
            self.universes("--filter-type", "etf", "--limit", "0"),
            [["159915", "510300"]] * 2)

    def test_limit_takes_first_n_in_file_order_for_every_cell(self):
        universes = self.universes("--limit", "5")

        self.assertEqual(universes, [LIMIT_CODES[:5]] * 2)
        # 不是按代码值排序：清单里 601318 在 159915 之前，顺序原样保留。
        self.assertEqual(universes[0][2:4], ["601318", "159915"])

    def test_limit_larger_than_list_keeps_every_code(self):
        self.assertEqual(self.universes("--limit", "999"),
                         [LIMIT_CODES] * 2)

    def test_limit_applies_after_filter_type(self):
        # 过滤后是 [159915, 510300]（ETF），再取前 1 只 → 159915。
        self.assertEqual(self.universes("--filter-type", "etf", "--limit", "1"),
                         [["159915"]] * 2)

    def test_report_codes_are_truncated_without_new_keys(self):
        target = self.path("limit.json")
        with mock.patch("backend.scripts.backtest_matrix.subprocess.run",
                        side_effect=_fake_success()):
            rc, _, err = _run_cli(self.argv(
                "--max-stocks", "5", "--workers", "1", "--limit", "3",
                codes_file=self.codes_path, out=target))

        self.assertEqual(rc, 0, err)
        with open(target, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertEqual(set(payload), {
            "codes", "cash", "workers", "timeout", "windows", "grid",
            "summary", "rows",
        })
        self.assertEqual(payload["codes"], LIMIT_CODES[:3])

    def test_worker_uses_payload_universe_verbatim(self):
        # worker 没有 --codes-file / --limit：universe 只能来自 payload。
        # 父进程截断后下发的就是这一份，子进程不会再截。
        seen = {}

        def fake_run(config, task_id):
            seen["universe"] = list(config["universe"])
            return {"status": "done", "metrics": {"total_return": 1.5},
                    "orders": ORDERS}

        path = self.path("limit-payload.json")
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump({"cell": _cell(), "universe": LIMIT_CODES[:2],
                       "cash": 100_000.0}, fh)

        with mock.patch.object(matrix, "_run_backtest", side_effect=fake_run):
            rc, _, err = _run_cli(["--worker", "--payload", path])

        self.assertEqual(rc, 0, err)
        self.assertEqual(seen["universe"], LIMIT_CODES[:2])

    def test_negative_limit_exits_2(self):
        with mock.patch("backend.scripts.backtest_matrix.subprocess.run") as run:
            rc, out, err = _run_cli(self.argv(
                "--limit", "-1", codes_file=self.codes_path))

        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--limit", err)
        self.assertIn("非负整数", err)
        run.assert_not_called()

    def test_non_integer_limit_exits_2(self):
        with mock.patch("backend.scripts.backtest_matrix.subprocess.run") as run:
            rc, out, err = _run_cli(self.argv(
                "--limit", "abc", codes_file=self.codes_path))

        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--limit", err)
        run.assert_not_called()

    def test_help_documents_limit(self):
        text = "".join(matrix._build_parser().format_help().split())

        self.assertIn("--limit", text)
        self.assertIn("清单文件序", text)
        self.assertIn("不是随机抽样", text)


if __name__ == "__main__":
    unittest.main()
