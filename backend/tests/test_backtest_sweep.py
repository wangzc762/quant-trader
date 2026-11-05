"""`backend.scripts.backtest_sweep` 的单元测试：不连 Mongo、不跑真回测。

引擎只在 `sweep._run_cell()` 里延迟 import，所以这里可以安全地
`mock.patch("backend.engine.backtest.BacktestEngine")`：既验证 CLI 的退出码与
配置透传契约，也不会触碰引擎的 `get_config()` / bar_store / 行情缓存。
"""
import csv
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from backend.engine import instrument_kind
from backend.scripts import backtest_sweep as sweep

FULL_METRICS = {
    "total_return": 29.88,
    "benchmark_return": 11.61,
    "excess_return": 18.27,
    "max_drawdown": -26.58,
    "win_rate": 55.0,
    "profit_factor": 1.8,
    "total_trades": 60,
    "exit_reasons": {"止盈": 2, "止损": 1},
    "skipped_no_data": 42,
}
FULL_LINE = "m=5 t=3 h=0 ret=+29.88 excess=+18.27 dd=26.58 trades=60"
EMPTY_LINE = "m=5 t=3 h=0 ret=- excess=- dd=- trades=-"


def _cell(max_stocks=5, top_n=3, max_hold_days=0):
    return {"max_stocks": max_stocks, "top_n": top_n,
            "max_hold_days": max_hold_days}


def _done(metrics=None):
    return {"status": "done", "metrics": metrics or {},
            "orders": [], "nav_curve": []}


def _run_cli(argv):
    """跑 `main(argv)` 并把 stdout/stderr 收回来（`main` 返回 int，不抛 SystemExit）。"""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = sweep.main(argv)
    return rc, out.getvalue(), err.getvalue()


# `metrics_store.preload()` 的返回值形状：codes = 装进快照的代码数，rows = 行数。
PRELOAD_RESULT = {"codes": 2, "rows": 726}


def _install_preload(case, *, result=None, side_effect=None):
    """把 `metrics_store.preload` 打桩成不查库的假实现。

    预载是回测脚本里唯一会真走 `_coll()`（Mongo）的入口，所以凡是会跑到
    `_run_cell()` 的用例都必须先打这一层。默认返回值与真实现同形状
    （`{"codes": N, "rows": M}`）；`side_effect` 用来模拟查库异常。
    """
    patcher = mock.patch(
        "backend.engine.metrics_store.preload",
        return_value=dict(PRELOAD_RESULT) if result is None else result,
        side_effect=side_effect,
    )
    mocked = patcher.start()
    case.addCleanup(patcher.stop)
    return mocked


def _install_engine(case, result_for, calls=None):
    """把 `backend.engine.backtest.BacktestEngine` 换成不触库的假引擎。

    `result_for(task_id)` 返回引擎结果（可以抛异常）；`calls` 给了就逐格追加
    `(task_id, config)`，用来断言配置透传与执行顺序。
    """
    class FakeEngine:
        def __init__(self, config):
            self.config = config

        def run(self, task_id):
            if calls is not None:
                calls.append((task_id, self.config))
            return result_for(task_id)

    patcher = mock.patch("backend.engine.backtest.BacktestEngine", FakeEngine)
    patcher.start()
    case.addCleanup(patcher.stop)
    return calls if calls is not None else []


def _metrics_for_sweep(task_id):
    """m3 格收益更高，用来验证排序与逐格输出。"""
    m3 = task_id.startswith("sweep-m3-")
    return _done({
        "total_return": 20.88 if m3 else 10.11,
        "excess_return": 12.0 if m3 else 2.0,
        "max_drawdown": 5.0,
        "total_trades": 7,
    })


class _SweepTempDirCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="backtest-sweep-")
        # 子类都可能真的跑到 `_run_cell()`：预载必须打桩，CLI 用例不能连 Mongo。
        self.preload_mock = _install_preload(self)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def path(self, name):
        return os.path.join(self.tmpdir, name)

    def codes_file(self, lines=("600519", "000858")):
        target = self.path("codes.txt")
        with open(target, "w", encoding="utf-8", newline="") as fh:
            for line in lines:
                fh.write(line + "\n")
        return target


class ParseIntListTest(unittest.TestCase):
    def test_parses_comma_separated(self):
        self.assertEqual(sweep.parse_int_list("5,3,1"), [5, 3, 1])

    def test_strips_spaces_around_tokens(self):
        self.assertEqual(sweep.parse_int_list(" 5 , 3 "), [5, 3])

    def test_empty_and_blank_return_empty_list(self):
        self.assertEqual(sweep.parse_int_list(""), [])
        self.assertEqual(sweep.parse_int_list("  ,  "), [])
        self.assertEqual(sweep.parse_int_list(None), [])

    def test_dedupes_preserving_first_position(self):
        self.assertEqual(sweep.parse_int_list("5,3,5,3"), [5, 3])

    def test_non_integer_raises(self):
        with self.assertRaises(ValueError) as ctx:
            sweep.parse_int_list("5,abc")

        self.assertIn("abc", str(ctx.exception))

    def test_float_token_raises(self):
        with self.assertRaises(ValueError):
            sweep.parse_int_list("1.5")


class BuildCellsTest(unittest.TestCase):
    def test_cartesian_product_in_fixed_order(self):
        cells = sweep.build_cells([5, 3], [3, 2], [5, 0])

        self.assertEqual(cells, [
            {"max_stocks": 3, "top_n": 2, "max_hold_days": 0},
            {"max_stocks": 3, "top_n": 2, "max_hold_days": 5},
            {"max_stocks": 3, "top_n": 3, "max_hold_days": 0},
            {"max_stocks": 3, "top_n": 3, "max_hold_days": 5},
            {"max_stocks": 5, "top_n": 2, "max_hold_days": 0},
            {"max_stocks": 5, "top_n": 2, "max_hold_days": 5},
            {"max_stocks": 5, "top_n": 3, "max_hold_days": 0},
            {"max_stocks": 5, "top_n": 3, "max_hold_days": 5},
        ])

    def test_input_order_does_not_change_cells(self):
        self.assertEqual(
            sweep.build_cells([5, 3], [3, 2], [5, 0]),
            sweep.build_cells([3, 5], [2, 3], [0, 5]))

    def test_dedupes_axes(self):
        self.assertEqual(sweep.build_cells([5, 5], [3], [0, 0]),
                         [_cell(5, 3, 0)])

    def test_empty_axis_gives_empty_grid(self):
        self.assertEqual(sweep.build_cells([], [3], [0]), [])
        self.assertEqual(sweep.build_cells([5], [], [0]), [])
        self.assertEqual(sweep.build_cells([5], [3], []), [])

    def test_cell_keys_are_exact(self):
        self.assertEqual(set(sweep.build_cells([5], [3], [0])[0]),
                         {"max_stocks", "top_n", "max_hold_days"})


class SweepSummarizeTest(unittest.TestCase):
    ROWS = [
        {"max_stocks": 5, "top_n": 3, "max_hold_days": 0, "total_return": 10.0},
        {"max_stocks": 3, "top_n": 2, "max_hold_days": 5, "total_return": 10.0},
        {"max_stocks": 3, "top_n": 2, "max_hold_days": 0, "total_return": 10.0},
        {"max_stocks": 5, "top_n": 3, "max_hold_days": 0, "total_return": 20.0},
    ]

    def test_sorts_by_total_return_desc(self):
        ranked = sweep.summarize(self.ROWS)

        self.assertEqual(ranked[0]["total_return"], 20.0)
        self.assertEqual([row["total_return"] for row in ranked],
                         [20.0, 10.0, 10.0, 10.0])

    def test_ties_break_by_m_then_t_then_h(self):
        ranked = sweep.summarize(self.ROWS)

        self.assertEqual(
            [(row["max_stocks"], row["top_n"], row["max_hold_days"])
             for row in ranked],
            [(5, 3, 0), (3, 2, 0), (3, 2, 5), (5, 3, 0)])

    def test_top_truncates_after_sort(self):
        ranked = sweep.summarize(self.ROWS, top=2)

        self.assertEqual([row["total_return"] for row in ranked], [20.0, 10.0])

    def test_top_zero_returns_every_row(self):
        self.assertEqual(len(sweep.summarize(self.ROWS, top=0)), 4)

    def test_skips_rows_without_numeric_return(self):
        rows = self.ROWS + [
            {"max_stocks": 9, "top_n": 9, "max_hold_days": 9, "total_return": None},
            {"max_stocks": 8, "top_n": 8, "max_hold_days": 8},
            {"max_stocks": 7, "top_n": 7, "max_hold_days": 7, "total_return": "x"},
        ]

        ranked = sweep.summarize(rows)

        self.assertEqual(len(ranked), 4)
        self.assertNotIn(9, [row["max_stocks"] for row in ranked])

    def test_empty_rows(self):
        self.assertEqual(sweep.summarize([]), [])
        self.assertEqual(sweep.summarize(None), [])

    def test_does_not_mutate_input(self):
        before = [dict(row) for row in self.ROWS]

        sweep.summarize(self.ROWS, top=1)

        self.assertEqual(self.ROWS, before)


class RowFromMetricsTest(unittest.TestCase):
    def test_maps_every_metric(self):
        row = sweep.row_from_metrics(_cell(), FULL_METRICS)

        self.assertEqual(row["max_stocks"], 5)
        self.assertEqual(row["top_n"], 3)
        self.assertEqual(row["max_hold_days"], 0)
        self.assertEqual(row["status"], "done")
        self.assertIsNone(row["error"])
        self.assertEqual(row["total_return"], 29.88)
        self.assertEqual(row["benchmark_return"], 11.61)
        self.assertEqual(row["excess_return"], 18.27)
        self.assertEqual(row["max_drawdown"], -26.58)
        self.assertEqual(row["win_rate"], 55.0)
        self.assertEqual(row["profit_factor"], 1.8)
        self.assertEqual(row["total_trades"], 60)
        self.assertEqual(row["skipped_no_data"], 42)
        self.assertEqual(row["exit_reasons"], {"止损": 1, "止盈": 2})

    def test_missing_metrics_fall_back_to_none(self):
        row = sweep.row_from_metrics(_cell(), {})

        for key in ("total_return", "benchmark_return", "excess_return",
                    "max_drawdown", "win_rate", "profit_factor",
                    "total_trades", "skipped_no_data"):
            self.assertIsNone(row[key], key)
        self.assertEqual(row["exit_reasons"], {})

    def test_non_dict_metrics_fall_back_to_none(self):
        row = sweep.row_from_metrics(_cell(), None)

        self.assertIsNone(row["total_return"])
        self.assertEqual(row["exit_reasons"], {})

    def test_non_finite_profit_factor_becomes_none(self):
        row = sweep.row_from_metrics(_cell(), {"profit_factor": float("inf")})

        self.assertIsNone(row["profit_factor"])
        # 能写进严格 JSON：不允许 Infinity
        json.dumps(row, allow_nan=False)

    def test_status_and_error_pass_through(self):
        row = sweep.row_from_metrics(_cell(), {}, status="error", error="无交易日数据")

        self.assertEqual(row["status"], "error")
        self.assertEqual(row["error"], "无交易日数据")

    def test_format_row_full_and_missing(self):
        self.assertEqual(sweep.format_row(sweep.row_from_metrics(_cell(), FULL_METRICS)),
                         FULL_LINE)
        self.assertEqual(sweep.format_row(sweep.row_from_metrics(_cell(), {})),
                         EMPTY_LINE)

    def test_format_exit_reasons_sorted_and_flattened(self):
        self.assertEqual(sweep.format_exit_reasons({"止盈": 2, "止损": 1}),
                         "止损:1|止盈:2")
        self.assertEqual(sweep.format_exit_reasons({}), "")
        self.assertEqual(sweep.format_exit_reasons(None), "")


class BreakevenTradesRowTest(unittest.TestCase):
    """`row_from_metrics` 对 `breakeven_trades` 的取值契约。

    引擎把它放在 `total_trades` 之后（三桶挨着读），导出层也要保持这个位置；
    缺键只能是 None，真实的 0 不能被 falsy 判断吞成 None。
    """

    def test_maps_breakeven_trades_from_metrics(self):
        row = sweep.row_from_metrics(
            _cell(), {**FULL_METRICS, "breakeven_trades": 3})

        self.assertEqual(row["breakeven_trades"], 3)
        self.assertEqual(row["total_trades"], 60)

    def test_key_sits_right_after_total_trades(self):
        row = sweep.row_from_metrics(
            _cell(), {**FULL_METRICS, "breakeven_trades": 3})

        keys = list(row)
        self.assertEqual(keys.index("breakeven_trades"),
                         keys.index("total_trades") + 1)

    def test_missing_key_falls_back_to_none(self):
        # 既有 FULL_METRICS 夹具没有这个键（引擎加列之前的结果）：不编造 0。
        self.assertNotIn("breakeven_trades", FULL_METRICS)

        row = sweep.row_from_metrics(_cell(), FULL_METRICS)

        self.assertIsNone(row["breakeven_trades"])
        self.assertEqual(row["total_trades"], 60)       # 其余指标不受影响
        self.assertEqual(row["exit_reasons"], {"止损": 1, "止盈": 2})

    def test_zero_is_kept_not_treated_as_falsy(self):
        row = sweep.row_from_metrics(
            _cell(), {**FULL_METRICS, "breakeven_trades": 0})

        self.assertEqual(row["breakeven_trades"], 0)
        self.assertIsNotNone(row["breakeven_trades"])
        self.assertIsInstance(row["breakeven_trades"], int)
        json.dumps(row, allow_nan=False)                # 0 能写进严格 JSON

    def test_unparsable_value_falls_back_to_none(self):
        for bad in ("n/a", object()):
            with self.subTest(bad=bad):
                row = sweep.row_from_metrics(
                    _cell(), {**FULL_METRICS, "breakeven_trades": bad})

                self.assertIsNone(row["breakeven_trades"])

    def test_non_dict_metrics_falls_back_to_none(self):
        row = sweep.row_from_metrics(_cell(), None)

        self.assertIsNone(row["breakeven_trades"])


class CellConfigTest(unittest.TestCase):
    BASE = {"universe": ["600519"], "start_date": "2024-01-01",
            "end_date": "2024-12-31", "initial_cash": 100_000.0}

    def test_task_id_format(self):
        self.assertEqual(sweep.cell_task_id(_cell(5, 3, 0)), "sweep-m5-t3-h0")
        self.assertEqual(sweep.cell_task_id(_cell(3, 2, 12)), "sweep-m3-t2-h12")

    def test_build_cell_config_carries_grid_axes(self):
        config = sweep.build_cell_config(_cell(3, 2, 5), self.BASE)

        self.assertEqual(config, {
            "universe": ["600519"],
            "start_date": "2024-01-01",
            "end_date": "2024-12-31",
            "initial_cash": 100_000.0,
            "top_n": 2,
            "risk_overrides": {"max_stocks": 3},
            "rotation": {"max_hold_days": 5},
        })
        self.assertIsNot(config, self.BASE)
        self.assertIsNot(config["universe"], self.BASE["universe"])

    def test_cell_configs_do_not_share_mutable_state(self):
        first = sweep.build_cell_config(_cell(3, 2, 0), self.BASE)
        second = sweep.build_cell_config(_cell(5, 3, 5), self.BASE)

        first["universe"].append("000858")

        self.assertEqual(second["universe"], ["600519"])
        self.assertEqual(self.BASE["universe"], ["600519"])


class CliTest(_SweepTempDirCase):
    def _argv(self, *extra):
        return ["--codes-file", self.codes_file(), "--quiet", *extra]

    def test_success_prints_cells_then_top_ranking(self):
        calls = []
        _install_engine(self, _metrics_for_sweep, calls)

        rc, out, err = _run_cli(self._argv(
            "--max-stocks", "5,3", "--top-n", "2", "--hold-days", "0"))

        self.assertEqual(rc, 0, err)
        self.assertEqual([task_id for task_id, _ in calls],
                         ["sweep-m3-t2-h0", "sweep-m5-t2-h0"])
        self.assertEqual(out.splitlines(), [
            "m=3 t=2 h=0 ret=+20.88 excess=+12.00 dd=5.00 trades=7",
            "m=5 t=2 h=0 ret=+10.11 excess=+2.00 dd=5.00 trades=7",
            "",
            "top 2 by total_return:",
            "1. m=3 t=2 h=0 ret=+20.88 excess=+12.00 dd=5.00 trades=7",
            "2. m=5 t=2 h=0 ret=+10.11 excess=+2.00 dd=5.00 trades=7",
        ])

    def test_output_does_not_depend_on_input_order(self):
        _install_engine(self, _metrics_for_sweep)

        rc_a, out_a, err_a = _run_cli(self._argv(
            "--max-stocks", "3,5", "--top-n", "2,3", "--hold-days", "0,5"))
        rc_b, out_b, err_b = _run_cli(self._argv(
            "--max-stocks", "5,3", "--top-n", "3,2", "--hold-days", "5,0"))

        self.assertEqual(rc_a, 0, err_a)
        self.assertEqual(rc_b, 0, err_b)
        self.assertEqual(out_a, out_b)

    def test_config_passed_to_engine(self):
        calls = []
        _install_engine(self, lambda task_id: _done({}), calls)

        rc, _, err = _run_cli([
            "--codes-file", self.codes_file(["600519"]),
            "--max-stocks", "3", "--top-n", "2", "--hold-days", "5",
            "--start", "2024-01-01", "--end", "2024-12-31",
            "--cash", "250000", "--quiet"])

        self.assertEqual(rc, 0, err)
        self.assertEqual(len(calls), 1)
        task_id, config = calls[0]
        self.assertEqual(task_id, "sweep-m3-t2-h5")
        self.assertEqual(config, {
            "universe": ["600519"],
            "start_date": "2024-01-01",
            "end_date": "2024-12-31",
            "initial_cash": 250000.0,
            "prefetch_write": False,
            "top_n": 2,
            "risk_overrides": {"max_stocks": 3},
            "rotation": {"max_hold_days": 5},
        })

    def test_limit_takes_first_n_codes(self):
        calls = []
        _install_engine(self, lambda task_id: _done({}), calls)

        rc, _, err = _run_cli([
            "--codes-file", self.codes_file(["600519", "000858", "300750"]),
            "--limit", "2", "--quiet"])

        self.assertEqual(rc, 0, err)
        self.assertEqual(calls[0][1]["universe"], ["600519", "000858"])

    def test_limit_applies_after_filter(self):
        calls = []
        _install_engine(self, lambda task_id: _done({}), calls)

        rc, _, err = _run_cli([
            "--codes-file", self.codes_file(["600519", "510300", "159915"]),
            "--filter-type", "etf", "--limit", "1", "--quiet"])

        self.assertEqual(rc, 0, err)
        self.assertEqual(calls[0][1]["universe"], ["510300"])

    def test_json_structure_and_cell_order(self):
        json_path = self.path(os.path.join("nested", "sweep.json"))
        _install_engine(self, _metrics_for_sweep)

        rc, _, err = _run_cli(self._argv(
            "--max-stocks", "5,3", "--top-n", "2", "--hold-days", "0",
            "--json", json_path))

        self.assertEqual(rc, 0, err)
        with open(json_path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)

        self.assertEqual(sorted(payload), ["config", "rows"])
        self.assertEqual([row["max_stocks"] for row in payload["rows"]], [3, 5])
        self.assertEqual([row["top_n"] for row in payload["rows"]], [2, 2])
        self.assertEqual([row["status"] for row in payload["rows"]], ["done", "done"])
        self.assertEqual(payload["rows"][0]["total_return"], 20.88)
        self.assertIsNone(payload["rows"][0]["benchmark_return"])
        self.assertEqual(payload["config"], {
            "universe": ["600519", "000858"],
            "start_date": "2023-11-01",
            "end_date": "2026-10-31",
            "initial_cash": 100_000.0,
            "prefetch_write": False,
            "max_stocks": [3, 5],
            "top_n": [2],
            "max_hold_days": [0],
            "filter_type": "all",
            "limit": 0,
            "sample_size": 0,
            "sample_seed": 7,
        })

    def test_csv_header_order_and_exit_reasons(self):
        csv_path = self.path(os.path.join("nested", "sweep.csv"))

        def result_for(task_id):
            m3 = task_id.startswith("sweep-m3-")
            return _done({
                "total_return": 20.88 if m3 else 10.11,
                "excess_return": 12.0 if m3 else 2.0,
                "max_drawdown": 5.0,
                "win_rate": 55.0,
                "profit_factor": 1.8,
                "total_trades": 7,
                "exit_reasons": {"止盈": 2, "止损": 1},
            })

        _install_engine(self, result_for)

        rc, _, err = _run_cli(self._argv(
            "--max-stocks", "5,3", "--top-n", "2", "--hold-days", "0",
            "--csv", csv_path))

        self.assertEqual(rc, 0, err)
        with open(csv_path, "r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            self.assertEqual(reader.fieldnames, list(sweep.CSV_FIELDS))
            rows = list(reader)

        self.assertEqual([row["max_stocks"] for row in rows], ["3", "5"])
        self.assertEqual(rows[0]["total_return"], "20.88")
        self.assertEqual(rows[0]["max_drawdown"], "5.0")
        self.assertEqual(rows[0]["profit_factor"], "1.8")
        self.assertEqual(rows[0]["total_trades"], "7")
        self.assertEqual(rows[0]["exit_reasons"], "止损:1|止盈:2")

    def test_single_cell_status_error_returns_1_but_keeps_running(self):
        json_path = self.path("sweep.json")

        def result_for(task_id):
            if task_id == "sweep-m3-t2-h0":
                return {"status": "error", "error": "无交易日数据", "metrics": {}}
            return _done({"total_return": 10.0})

        _install_engine(self, result_for)

        rc, out, err = _run_cli(self._argv(
            "--max-stocks", "3,5", "--top-n", "2", "--hold-days", "0",
            "--json", json_path))

        self.assertEqual(rc, 1)
        self.assertIn("无交易日数据", err)
        self.assertIn("sweep-m3-t2-h0", err)
        lines = out.splitlines()
        self.assertEqual(lines[0], "m=3 t=2 h=0 ret=- excess=- dd=- trades=-")
        self.assertEqual(lines[1], "m=5 t=2 h=0 ret=+10.00 excess=- dd=- trades=-")
        self.assertIn("top 1 by total_return:", lines)
        self.assertEqual(lines[-1],
                         "1. m=5 t=2 h=0 ret=+10.00 excess=- dd=- trades=-")

        with open(json_path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertEqual([row["status"] for row in payload["rows"]],
                         ["error", "done"])
        self.assertEqual(payload["rows"][0]["error"], "无交易日数据")
        self.assertIsNone(payload["rows"][0]["total_return"])

    def test_engine_exception_returns_1_and_continues(self):
        calls = []

        def result_for(task_id):
            if task_id == "sweep-m3-t2-h0":
                raise RuntimeError("boom")
            return _done({"total_return": 1.0})

        _install_engine(self, result_for, calls)

        rc, out, err = _run_cli(self._argv(
            "--max-stocks", "3,5", "--top-n", "2", "--hold-days", "0"))

        self.assertEqual(rc, 1)
        self.assertIn("boom", err)
        self.assertIn("回测引擎异常", err)
        self.assertEqual(len(calls), 2)          # 第一格炸了，第二格照跑
        self.assertEqual(out.splitlines()[0],
                         "m=3 t=2 h=0 ret=- excess=- dd=- trades=-")

    def test_missing_codes_file_returns_2(self):
        missing = self.path("nope.txt")

        rc, _, err = _run_cli(["--codes-file", missing, "--quiet"])

        self.assertEqual(rc, 2)
        self.assertIn("--codes-file", err)
        self.assertIn(missing, err)

    def test_empty_codes_file_returns_2(self):
        target = self.path("empty.txt")
        with open(target, "w", encoding="utf-8", newline=""):
            pass

        rc, _, err = _run_cli(["--codes-file", target, "--quiet"])

        self.assertEqual(rc, 2)
        self.assertIn("没有可用代码", err)

    def test_filter_removing_every_code_returns_2(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            rc, _, err = _run_cli([
                "--codes-file", self.codes_file(["600519"]),
                "--filter-type", "etf", "--quiet"])

        self.assertEqual(rc, 2)
        self.assertIn("--filter-type", err)
        eng_cls.assert_not_called()

    def test_empty_grid_returns_2(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            rc, _, err = _run_cli([
                "--codes-file", self.codes_file(), "--max-stocks", "", "--quiet"])

        self.assertEqual(rc, 2)
        self.assertIn("网格为空", err)
        eng_cls.assert_not_called()

    def test_invalid_list_token_returns_2(self):
        rc, _, err = _run_cli(self._argv("--max-stocks", "3,abc"))

        self.assertEqual(rc, 2)
        self.assertIn("--max-stocks", err)
        self.assertIn("abc", err)

    def test_out_of_range_axes_return_2(self):
        codes = self.codes_file()
        for extra, needle in (
            (["--max-stocks", "0"], "--max-stocks"),
            (["--top-n", "0"], "--top-n"),
            (["--hold-days", "-1"], "--hold-days"),
        ):
            with self.subTest(extra=extra):
                rc, _, err = _run_cli(["--codes-file", codes, "--quiet", *extra])

                self.assertEqual(rc, 2)
                self.assertIn(needle, err)

    def test_bad_date_returns_2(self):
        rc, _, err = _run_cli(self._argv("--start", "2023/11/01"))

        self.assertEqual(rc, 2)
        self.assertIn("--start", err)

    def test_bad_filter_type_returns_2(self):
        rc, _, err = _run_cli(self._argv("--filter-type", "fund"))

        self.assertEqual(rc, 2)
        self.assertIn("--filter-type", err)

    def test_negative_limit_returns_2(self):
        rc, _, err = _run_cli(self._argv("--limit", "-1"))

        self.assertEqual(rc, 2)
        self.assertIn("--limit", err)

    def test_argparse_type_error_returns_2(self):
        rc, _, err = _run_cli(["--codes-file", self.codes_file(), "--limit", "abc"])

        self.assertEqual(rc, 2)
        self.assertIn("invalid int value", err)

    def test_json_write_failure_returns_2(self):
        _install_engine(self, lambda task_id: _done({}))

        rc, _, err = _run_cli(self._argv("--json", self.tmpdir))

        self.assertEqual(rc, 2)
        self.assertIn("写不了 --json", err)


# ── breakeven_trades 的 CSV 导出契约 ────────────────────────────────────────

class CsvBreakevenColumnTest(_SweepTempDirCase):
    """`--csv`：`breakeven_trades` 紧跟 `total_trades`，表头与数据行列数一致。"""

    def _csv_table(self, result_for):
        csv_path = self.path(os.path.join("nested", "sweep.csv"))
        _install_engine(self, result_for)

        rc, _, err = _run_cli([
            "--codes-file", self.codes_file(),
            "--max-stocks", "3,5", "--top-n", "2", "--hold-days", "0",
            "--csv", csv_path, "--quiet"])

        self.assertEqual(rc, 0, err)
        with open(csv_path, "r", encoding="utf-8", newline="") as fh:
            table = list(csv.reader(fh))
        self.assertEqual(len(table), 3)                 # 表头 + 两格
        return table[0], table[1:]

    @staticmethod
    def _by_name(header, row):
        return dict(zip(header, row))

    def test_header_has_breakeven_right_after_total_trades(self):
        header, _ = self._csv_table(lambda task_id: _done({"breakeven_trades": 1}))

        self.assertIn("breakeven_trades", header)
        self.assertEqual(header.index("breakeven_trades"),
                         header.index("total_trades") + 1)

    def test_header_is_the_documented_field_tuple(self):
        header, _ = self._csv_table(lambda task_id: _done({}))

        self.assertEqual(header, list(sweep.CSV_FIELDS))
        self.assertEqual(len(header), 11)               # 旧 10 列 + breakeven_trades
        # 新列插在 total_trades 之后，不是追加到末尾：exit_reasons 仍是最后一列。
        self.assertEqual(header[-1], "exit_reasons")

    def test_every_row_matches_header_width(self):
        def result_for(task_id):
            if task_id.startswith("sweep-m3-"):
                return _done({**FULL_METRICS, "breakeven_trades": 2})
            return _done({})                            # 全空指标：None 也占一列

        header, rows = self._csv_table(result_for)

        self.assertEqual(len(rows), 2)
        for index, row in enumerate(rows):
            self.assertEqual(len(row), len(header), index)

    def test_zero_breakeven_is_written_as_zero(self):
        header, rows = self._csv_table(
            lambda task_id: _done({"total_trades": 7, "breakeven_trades": 0}))

        row = self._by_name(header, rows[0])
        self.assertEqual(row["breakeven_trades"], "0")  # 不是 ""，也不是 None
        self.assertEqual(row["total_trades"], "7")

    def test_missing_breakeven_is_written_as_empty_cell(self):
        header, rows = self._csv_table(
            lambda task_id: _done({"total_trades": 7}))  # 旧引擎：没有该键

        row = self._by_name(header, rows[0])
        self.assertEqual(row["breakeven_trades"], "")
        self.assertEqual(row["total_trades"], "7")

    def test_values_land_in_the_right_columns(self):
        header, rows = self._csv_table(
            lambda task_id: _done({**FULL_METRICS, "breakeven_trades": 1}))

        row = self._by_name(header, rows[0])
        self.assertEqual(row["profit_factor"], "1.8")
        self.assertEqual(row["total_trades"], "60")
        self.assertEqual(row["breakeven_trades"], "1")
        self.assertEqual(row["exit_reasons"], "止损:1|止盈:2")


# ── 确定性抽样 ──────────────────────────────────────────────────────────────

# 50 只纯股票代码（60xxxx），用于 `sample_codes` 的确定性断言。
SAMPLE_POOL = [f"{600000 + index:06d}" for index in range(50)]

# CLI 抽样用例的清单：14 只（7 股票 + 7 ETF），文件序刻意不是字典序 ——
# `--limit` 的旧语义依赖文件序，抽样必须证明自己已经摆脱了它。
MIXED_CODES = (
    "300750", "510300", "600519", "159915", "000858", "512880", "601318",
    "588000", "600036", "560010", "000001", "518880", "002594", "515050",
)


class SampleCodesTest(unittest.TestCase):
    """`sample_codes`：排序 → Random(seed).sample → 再排序。"""

    def test_same_seed_twice_is_identical_and_sorted(self):
        first = sweep.sample_codes(SAMPLE_POOL, 10, 7)
        second = sweep.sample_codes(SAMPLE_POOL, 10, 7)

        self.assertEqual(first, second)
        self.assertEqual(len(first), 10)
        self.assertEqual(first, sorted(first))

    def test_same_seed_ignores_file_order(self):
        self.assertEqual(sweep.sample_codes(list(reversed(SAMPLE_POOL)), 10, 7),
                         sweep.sample_codes(SAMPLE_POOL, 10, 7))

    def test_different_seeds_give_different_samples(self):
        self.assertNotEqual(sweep.sample_codes(SAMPLE_POOL, 10, 7),
                            sweep.sample_codes(SAMPLE_POOL, 10, 8))

    def test_default_seed_is_seven(self):
        self.assertEqual(sweep.sample_codes(SAMPLE_POOL, 10),
                         sweep.sample_codes(SAMPLE_POOL, 10, 7))

    def test_zero_size_returns_full_sorted_list(self):
        self.assertEqual(sweep.sample_codes(SAMPLE_POOL, 0), sorted(SAMPLE_POOL))

    def test_negative_size_returns_full_sorted_list(self):
        self.assertEqual(sweep.sample_codes(SAMPLE_POOL, -5), sorted(SAMPLE_POOL))

    def test_size_at_or_above_universe_returns_everything(self):
        self.assertEqual(sweep.sample_codes(SAMPLE_POOL, len(SAMPLE_POOL)),
                         sorted(SAMPLE_POOL))
        self.assertEqual(sweep.sample_codes(SAMPLE_POOL, len(SAMPLE_POOL) + 10),
                         sorted(SAMPLE_POOL))

    def test_empty_pool(self):
        self.assertEqual(sweep.sample_codes([], 5), [])
        self.assertEqual(sweep.sample_codes(None, 5), [])

    def test_sample_is_a_subset_of_the_pool(self):
        picked = sweep.sample_codes(SAMPLE_POOL, 10, 7)

        self.assertEqual(len(set(picked)), 10)
        self.assertTrue(set(picked) <= set(SAMPLE_POOL))

    def test_input_is_not_mutated(self):
        before = list(SAMPLE_POOL)

        sweep.sample_codes(SAMPLE_POOL, 10, 7)

        self.assertEqual(SAMPLE_POOL, before)


class CliSampleTest(_SweepTempDirCase):
    """`--sample-size/--sample-seed` 的 CLI 契约（引擎打桩，不跑真回测）。"""

    def _codes(self):
        return self.codes_file(MIXED_CODES)

    def test_sampled_universe_passed_to_engine(self):
        calls = []
        _install_engine(self, _metrics_for_sweep, calls)

        rc, _, err = _run_cli([
            "--codes-file", self._codes(),
            "--sample-size", "5", "--sample-seed", "7", "--quiet"])

        self.assertEqual(rc, 0, err)
        expected = sweep.sample_codes(MIXED_CODES, 5, 7)
        self.assertEqual(len(expected), 5)
        self.assertTrue(calls)                        # 网格跑过，每格 universe 一致
        for _, config in calls:
            self.assertEqual(config["universe"], expected)

    def test_limit_truncates_sorted_codes_before_sampling(self):
        calls = []
        _install_engine(self, lambda task_id: _done({}), calls)

        rc, _, err = _run_cli([
            "--codes-file", self._codes(), "--limit", "6",
            "--sample-size", "3", "--sample-seed", "7", "--quiet"])

        self.assertEqual(rc, 0, err)
        documented = sweep.sample_codes(sorted(MIXED_CODES)[:6], 3, 7)
        legacy_order = sweep.sample_codes(MIXED_CODES[:6], 3, 7)
        self.assertEqual(calls[0][1]["universe"], documented)
        # 文件序先截会得到另一批代码：文档里的顺序（先排序再截断）确实生效了。
        self.assertNotEqual(documented, legacy_order)

    def test_json_config_records_sample_fields(self):
        json_path = self.path(os.path.join("nested", "sweep.json"))
        _install_engine(self, lambda task_id: _done({}))

        rc, _, err = _run_cli([
            "--codes-file", self._codes(), "--limit", "6",
            "--sample-size", "3", "--sample-seed", "11",
            "--json", json_path, "--quiet"])

        self.assertEqual(rc, 0, err)
        with open(json_path, "r", encoding="utf-8") as fh:
            config = json.load(fh)["config"]

        self.assertEqual(config["universe"],
                         sweep.sample_codes(sorted(MIXED_CODES)[:6], 3, 11))
        self.assertEqual(config["sample_size"], 3)
        self.assertEqual(config["sample_seed"], 11)
        self.assertEqual(config["filter_type"], "all")
        self.assertEqual(config["limit"], 6)

    def test_limit_alone_warns_on_stderr(self):
        _install_engine(self, lambda task_id: _done({}))

        rc, _, err = _run_cli(["--codes-file", self._codes(), "--limit", "2"])

        self.assertEqual(rc, 0, err)
        self.assertEqual(err.count(sweep.SAMPLE_LIMIT_WARNING), 1)

    def test_no_warning_when_sampling(self):
        _install_engine(self, lambda task_id: _done({}))

        rc, _, err = _run_cli([
            "--codes-file", self._codes(), "--limit", "6",
            "--sample-size", "3"])

        self.assertEqual(rc, 0, err)
        self.assertNotIn("警告", err)

    def test_no_warning_when_quiet(self):
        _install_engine(self, lambda task_id: _done({}))

        rc, _, err = _run_cli([
            "--codes-file", self._codes(), "--limit", "2", "--quiet"])

        self.assertEqual(rc, 0, err)
        self.assertNotIn("警告", err)

    def test_no_warning_without_limit(self):
        _install_engine(self, lambda task_id: _done({}))

        rc, _, err = _run_cli(["--codes-file", self._codes()])

        self.assertEqual(rc, 0, err)
        self.assertNotIn("警告", err)

    def test_etf_filter_and_sample_yield_only_etfs(self):
        calls = []
        _install_engine(self, lambda task_id: _done({}), calls)

        rc, _, err = _run_cli([
            "--codes-file", self._codes(), "--filter-type", "etf",
            "--sample-size", "5", "--sample-seed", "7", "--quiet"])

        self.assertEqual(rc, 0, err)
        universe = calls[0][1]["universe"]
        etfs = [code for code in MIXED_CODES
                if instrument_kind.is_etf_code(code)]
        self.assertEqual(len(etfs), 7)                # 5 < 7，确实发生了抽样
        self.assertEqual(universe, sweep.sample_codes(etfs, 5, 7))
        self.assertEqual(len(universe), 5)
        for code in universe:
            self.assertTrue(instrument_kind.is_etf_code(code), code)

    def test_negative_sample_size_returns_2(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            rc, _, err = _run_cli([
                "--codes-file", self._codes(), "--sample-size", "-1", "--quiet"])

        self.assertEqual(rc, 2)
        self.assertIn("--sample-size", err)
        eng_cls.assert_not_called()


class SampleHelpTest(unittest.TestCase):
    """`--help` 必须写清抽样语义与「--limit 不是抽样器」。"""

    def test_help_documents_sampling_semantics(self):
        text = " ".join(sweep._build_parser().format_help().split())

        self.assertIn("--sample-size", text)
        self.assertIn("--sample-seed", text)
        self.assertIn("这不是抽样器", text)
        self.assertIn("sorted", text)
        self.assertIn("random.Random(seed).sample", text)


class PreloadBeforeEngineTest(_SweepTempDirCase):
    """`_run_cell()` 先把本格 universe 预载进快照，再构造引擎。

    预载落在引擎调用点（而不是 `main()` 循环外），所以顺序保证可以直接在这一层
    断言：任何一次 `BacktestEngine(config)` 之前，这格的行已经在快照里；同时同一
    张网格共用一批 codes，去重后整张网格只预载一次。
    """

    def _argv(self, *extra, codes=("600519", "000858")):
        return ["--codes-file", self.codes_file(codes), "--quiet", *extra]

    def test_preload_happens_before_engine_construction(self):
        events = []

        class OrderEngine:
            def __init__(self, config):
                events.append(("engine", list(config["universe"])))
                self.config = config

            def run(self, task_id):
                events.append(("run", task_id))
                return _done({})

        self.preload_mock.side_effect = lambda kind, codes: (
            events.append(("preload", kind, list(codes))),
            {"codes": len(list(codes)), "rows": 726})[1]

        with mock.patch("backend.engine.backtest.BacktestEngine", OrderEngine):
            rc, _, err = _run_cli(self._argv(
                "--max-stocks", "3,5", "--top-n", "2", "--hold-days", "0"))

        self.assertEqual(rc, 0, err)
        self.assertEqual([event[0] for event in events],
                         ["preload", "engine", "run", "engine", "run"])
        self.assertEqual(events[0], ("preload", "fund_flow", ["600519", "000858"]))
        self.assertEqual(events[1], ("engine", ["600519", "000858"]))

    def test_preload_kind_matches_pool_contract(self):
        self.assertEqual(sweep.PRELOAD_KIND, "fund_flow")

    def test_preload_called_once_for_the_whole_grid(self):
        calls = []
        _install_engine(self, lambda task_id: _done({}), calls)

        rc, _, err = _run_cli(self._argv(
            "--max-stocks", "3,5", "--top-n", "2,3", "--hold-days", "0"))

        self.assertEqual(rc, 0, err)
        self.assertEqual(len(calls), 4)              # 4 格都跑了
        self.assertEqual(self.preload_mock.call_count, 1)
        self.assertEqual(self.preload_mock.call_args.args,
                         ("fund_flow", ["600519", "000858"]))

    def test_preload_gets_the_truncated_universe(self):
        """`--limit` / `--sample-*` 之后的实际 universe 才是预载对象。"""
        _install_engine(self, lambda task_id: _done({}))

        rc, _, err = _run_cli(self._argv(
            "--limit", "1", "--max-stocks", "3", "--top-n", "2", "--hold-days", "0"))

        self.assertEqual(rc, 0, err)
        self.assertEqual(self.preload_mock.call_args.args,
                         ("fund_flow", ["600519"]))

    def test_preload_failure_does_not_fail_the_cell(self):
        self.preload_mock.side_effect = RuntimeError("mongo down")
        calls = []
        _install_engine(self, lambda task_id: _done({"total_return": 5.0}), calls)

        rc, out, err = _run_cli(self._argv(
            "--max-stocks", "3", "--top-n", "2", "--hold-days", "0"))

        self.assertEqual(rc, 0, err)
        self.assertEqual(len(calls), 1)              # 引擎照跑，格子不出错
        self.assertIn("ret=+5.00", out)
        self.assertEqual(self.preload_mock.call_count, 1)

    def test_preload_zero_result_does_not_fail_the_cell(self):
        self.preload_mock.return_value = {"codes": 0, "rows": 0}
        calls = []
        _install_engine(self, lambda task_id: _done({"total_return": 5.0}), calls)

        rc, out, err = _run_cli(self._argv(
            "--max-stocks", "3", "--top-n", "2", "--hold-days", "0"))

        self.assertEqual(rc, 0, err)
        self.assertEqual(len(calls), 1)
        self.assertIn("ret=+5.00", out)

    def test_second_main_in_same_process_preloads_again(self):
        """两次 `main()` 之间快照可能被 reset，去重集合必须跟着一次运行清零。"""
        _install_engine(self, lambda task_id: _done({}))

        for _ in range(2):
            rc, _, err = _run_cli(self._argv(
                "--max-stocks", "3", "--top-n", "2", "--hold-days", "0"))
            self.assertEqual(rc, 0, err)

        self.assertEqual(self.preload_mock.call_count, 2)


# ── 只读默认：prefetch_write ────────────────────────────────────────────────

class PrefetchWriteTest(_SweepTempDirCase):
    """测量工具默认只读：`prefetch_write` 必须显式落到引擎 config。

    真事故：`prefetch_bars` 在库覆盖不足时会联网补 K 线并写库，同一参数跑两遍
    读到不同数据（2026-11-05 一次 16 格对照期间 16,054 条 `daily_bars` 被实验
    自己改写）。所以默认必须是 `False`，只有 `--prefetch-write` 才打开。
    """

    def _argv(self, *extra):
        return ["--codes-file", self.codes_file(["600519"]),
                "--max-stocks", "3", "--quiet", *extra]

    def test_engine_config_is_read_only_by_default(self):
        calls = []
        _install_engine(self, lambda task_id: _done({}), calls)

        rc, _, err = _run_cli(self._argv())

        self.assertEqual(rc, 0, err)
        self.assertEqual(len(calls), 1)
        config = calls[0][1]
        self.assertIn("prefetch_write", config)         # 不依赖引擎默认值
        self.assertIs(config["prefetch_write"], False)

    def test_flag_turns_engine_config_writable(self):
        calls = []
        _install_engine(self, lambda task_id: _done({}), calls)

        rc, _, err = _run_cli(self._argv("--prefetch-write"))

        self.assertEqual(rc, 0, err)
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0][1]["prefetch_write"], True)

    def test_json_config_records_the_flag(self):
        json_path = self.path("sweep.json")
        _install_engine(self, lambda task_id: _done({}))

        rc, _, err = _run_cli(self._argv("--json", json_path))
        self.assertEqual(rc, 0, err)
        with open(json_path, "r", encoding="utf-8") as fh:
            config = json.load(fh)["config"]
        self.assertIs(config["prefetch_write"], False)

        rc, _, err = _run_cli(self._argv("--json", json_path, "--prefetch-write"))
        self.assertEqual(rc, 0, err)
        with open(json_path, "r", encoding="utf-8") as fh:
            config = json.load(fh)["config"]
        self.assertIs(config["prefetch_write"], True)

    def test_help_documents_why_read_only_is_the_default(self):
        text = " ".join(sweep._build_parser().format_help().split())

        self.assertIn("--prefetch-write", text)
        self.assertIn("实验不能改实验数据", text)


if __name__ == "__main__":
    unittest.main()
