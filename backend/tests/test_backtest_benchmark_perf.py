"""`backend.scripts.backtest_benchmark` 的单元测试：不连 Mongo、不跑真回测、不发网络。

命名说明：`backend/tests/test_backtest_benchmark.py` 已被「回测指标里的沪深300
基准对照」占用（见该文件），两者同名不同义，所以本文件的模块名带 `_perf` 后缀，
只测**性能基准脚本**，既有测试一个字节都不动。

引擎只在 `bench._run_backtest()` 里延迟 import，`qbot_strategies` 只在
`_reset_runtime_caches()` / `_read_cache_stats()` 里延迟 import，所以这里统一
`mock.patch("backend.engine.backtest.BacktestEngine")` 与
`mock.patch("backend.engine.qbot_strategies.cache_stats")` 打桩；纯函数直接调，
CLI 用 `main(argv)` 的返回值 + redirect 收 stdout/stderr。
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from unittest import mock

from backend.scripts import backtest_benchmark as bench

CODES = ["600519", "000858", "601318", "159915", "510300"]

# 真实 `cache_stats()` 的六键；eval_hit + eval_miss = 1342，正好对上基线口径。
STATS = {
    "bars_hit": 3, "bars_miss": 1,
    "eval_hit": 2, "eval_miss": 1340,
    "price_hit": 5, "price_miss": 0,
}

WALL_RE = re.compile(r"wall=\d+\.\d{2}s")


def _stats(**overrides) -> dict:
    values = dict(STATS)
    values.update(overrides)
    return values


def _result(*, trades=16, total_return=19.76, metrics=None,
            status="done", error=None):
    """造一个引擎返回值的形状：status + metrics。"""
    if metrics is None:
        metrics = {"total_trades": trades, "total_return": total_return}
    return {"status": status, "metrics": metrics, "error": error}


def _record(index=1, wall=37.0, ret=19.76, trades=16, evals=1342, stats=None):
    """造一条 run 记录（与 `_run_record()` 的键一致）。"""
    return {
        "run": index,
        "task_id": f"bench-{index}",
        "wall_s": wall,
        "total_return": ret,
        "total_trades": trades,
        "evals": evals,
        "ms_per_eval": round(wall * 1000.0 / evals, 1) if evals else None,
        "cache_stats": dict(STATS if stats is None else stats),
    }


def _run_cli(argv):
    """跑 `main(argv)` 并把 stdout/stderr 收回来（`main` 返回 int，不抛 SystemExit）。"""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = bench.main(argv)
    return rc, out.getvalue(), err.getvalue()


# `metrics_store.preload()` 的返回值形状：codes = 装进快照的代码数，rows = 行数。
PRELOAD_RESULT = {"codes": len(CODES), "rows": 1200}


def _install_preload(case, *, result=None, side_effect=None):
    """把 `metrics_store.preload` 打桩成不查库的假实现。

    预载是基准脚本里唯一会真走 `_coll()`（Mongo）的入口：只要用例真的跑到
    `build_config()` 之后（也就是会构造引擎），就必须先打这一层。默认返回值与
    真实现同形状（`{"codes": N, "rows": M}`）；`side_effect` 用来模拟查库异常。
    """
    patcher = mock.patch(
        "backend.engine.metrics_store.preload",
        return_value=dict(PRELOAD_RESULT) if result is None else result,
        side_effect=side_effect,
    )
    mocked = patcher.start()
    case.addCleanup(patcher.stop)
    return mocked


@contextmanager
def _patched_engine(result=None, *, side_effect=None, stats=None):
    """打桩引擎构造器 + 缓存统计/清理，产出 (引擎类, cache_stats, reset) 三个 mock。

    `side_effect` 给了就让 `BacktestEngine(...)` 直接抛错（测「引擎异常 → 1」）。
    """
    with mock.patch("backend.engine.backtest.BacktestEngine") as engine_cls, \
            mock.patch("backend.engine.qbot_strategies.cache_stats",
                       return_value=_stats() if stats is None else stats) as cache_stats, \
            mock.patch("backend.engine.qbot_strategies.reset_runtime_caches",
                       return_value={"bars": 0, "evals": 0}) as reset:
        if side_effect is not None:
            engine_cls.side_effect = side_effect
        else:
            engine_cls.return_value.run.return_value = result
        yield engine_cls, cache_stats, reset


class _BenchTempDirCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="backtest-bench-")
        # 子类都可能真的跑到 `build_config()` 之后：预载必须打桩，不能连 Mongo。
        self.preload_mock = _install_preload(self)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def path(self, name):
        return os.path.join(self.tmpdir, name)

    def write_text(self, name, text):
        target = self.path(name)
        with open(target, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        return target

    def write_codes(self, codes, name="codes.txt"):
        return self.write_text(name, "".join(code + "\n" for code in codes))

    def write_json(self, name, payload):
        return self.write_text(name, json.dumps(payload, ensure_ascii=False))

    def argv(self, *extra):
        return ["--codes-file", self.write_codes(CODES), *extra]


# ── 纯函数：读清单 ──────────────────────────────────────────────────────────

class LoadCodesTest(_BenchTempDirCase):
    def test_limit_keeps_first_n_codes_in_order(self):
        path = self.write_codes(CODES)

        self.assertEqual(bench.load_codes(path, limit=2), CODES[:2])

    def test_limit_zero_means_no_truncation(self):
        path = self.write_codes(CODES)

        self.assertEqual(bench.load_codes(path, limit=0), CODES)

    def test_comments_and_blank_lines_are_skipped(self):
        path = self.write_text("c.txt", "# 注释\n\n600519\n  \n000858\n")

        self.assertEqual(bench.load_codes(path, limit=0), ["600519", "000858"])

    def test_negative_limit_raises_value_error(self):
        path = self.write_codes(CODES)

        with self.assertRaises(ValueError):
            bench.load_codes(path, limit=-1)

    def test_missing_file_raises_file_not_found(self):
        with self.assertRaises(FileNotFoundError):
            bench.load_codes(self.path("nope.txt"), limit=10)


# ── 纯函数：汇总 ────────────────────────────────────────────────────────────

class SummarizeRunsTest(unittest.TestCase):
    def test_mean_min_max_of_wall_time(self):
        summary = bench.summarize_runs([
            _record(1, wall=37.0), _record(2, wall=38.0)])

        self.assertEqual(summary["repeat"], 2)
        self.assertEqual(summary["wall_s_mean"], 37.5)
        self.assertEqual(summary["wall_s_min"], 37.0)
        self.assertEqual(summary["wall_s_max"], 38.0)

    def test_ms_per_eval_is_wall_per_evaluation(self):
        summary = bench.summarize_runs([_record(wall=37.5, evals=1342)])

        self.assertEqual(summary["evals"], 1342)
        self.assertEqual(summary["ms_per_eval"], 27.9)   # 37500 / 1342 = 27.94

    def test_return_and_trades_come_from_the_last_run(self):
        summary = bench.summarize_runs([
            _record(1, ret=1.0, trades=1), _record(2, ret=19.76, trades=16)])

        self.assertEqual(summary["total_return"], 19.76)
        self.assertEqual(summary["total_trades"], 16)

    def test_cache_stats_of_last_run_are_normalized_to_six_keys(self):
        summary = bench.summarize_runs([
            _record(1), _record(2, stats={"bars_hit": 7})])

        self.assertEqual(sorted(summary["cache_stats"]), sorted(bench.CACHE_STAT_KEYS))
        self.assertEqual(summary["cache_stats"]["bars_hit"], 7)
        self.assertEqual(summary["cache_stats"]["eval_miss"], 0)

    def test_empty_runs_give_none_skeleton(self):
        summary = bench.summarize_runs([])

        self.assertEqual(summary["repeat"], 0)
        self.assertIsNone(summary["wall_s_mean"])
        self.assertIsNone(summary["wall_s_min"])
        self.assertIsNone(summary["wall_s_max"])
        self.assertIsNone(summary["evals"])
        self.assertIsNone(summary["ms_per_eval"])
        self.assertIsNone(summary["total_return"])
        self.assertIsNone(summary["total_trades"])
        self.assertEqual(summary["runs"], [])

    def test_non_dict_and_dirty_records_do_not_crash(self):
        summary = bench.summarize_runs([None, "x", {"wall_s": "abc", "evals": None}])

        self.assertEqual(summary["repeat"], 1)
        self.assertIsNone(summary["wall_s_mean"])
        self.assertIsNone(summary["evals"])

    def test_zero_evals_has_no_ms_per_eval(self):
        summary = bench.summarize_runs([_record(evals=0)])

        self.assertIsNone(summary["ms_per_eval"])


# ── 纯函数：基线比对 ────────────────────────────────────────────────────────

CURRENT = {"wall_s_mean": 37.0, "total_return": 19.76, "total_trades": 16}


class CompareWithBaselineTest(unittest.TestCase):
    def test_identical_result_matches(self):
        compared = bench.compare_with_baseline(
            CURRENT, {"summary": {"wall_s_mean": 37.0, "total_return": 19.76,
                                  "total_trades": 16}})

        self.assertIs(compared["ret_match"], True)
        self.assertIs(compared["trades_match"], True)

    def test_00001_return_difference_is_not_a_match(self):
        compared = bench.compare_with_baseline(
            {"wall_s_mean": 37.0, "total_return": 19.7601, "total_trades": 16},
            {"summary": {"total_return": 19.76, "total_trades": 16}})

        self.assertIs(compared["ret_match"], False)
        self.assertIs(compared["trades_match"], True)

    def test_trade_count_difference_is_not_a_match(self):
        compared = bench.compare_with_baseline(
            {"total_return": 19.76, "total_trades": 17},
            {"summary": {"total_return": 19.76, "total_trades": 16}})

        self.assertIs(compared["trades_match"], False)
        self.assertIs(compared["ret_match"], True)

    def test_wall_delta_is_negative_when_faster(self):
        compared = bench.compare_with_baseline(
            CURRENT, {"summary": {"wall_s_mean": 38.0}})

        self.assertEqual(compared["wall_delta_pct"], -2.63)   # (37-38)/38

    def test_wall_delta_is_positive_when_slower(self):
        compared = bench.compare_with_baseline(
            {"wall_s_mean": 40.0}, {"summary": {"wall_s_mean": 37.0}})

        self.assertEqual(compared["wall_delta_pct"], 8.11)    # (40-37)/37

    def test_zero_delta_is_normalized_to_positive_zero(self):
        compared = bench.compare_with_baseline(
            CURRENT, {"summary": {"wall_s_mean": 37.0}})

        self.assertEqual(compared["wall_delta_pct"], 0.0)
        self.assertFalse(str(compared["wall_delta_pct"]).startswith("-"))

    def test_missing_baseline_keys_give_none_not_false(self):
        compared = bench.compare_with_baseline(CURRENT, {})

        self.assertIsNone(compared["wall_delta_pct"])
        self.assertIsNone(compared["ret_match"])
        self.assertIsNone(compared["trades_match"])

    def test_baseline_without_wall_time_has_no_delta(self):
        compared = bench.compare_with_baseline(
            CURRENT, {"summary": {"total_return": 19.76}})

        self.assertIsNone(compared["wall_delta_pct"])
        self.assertIs(compared["ret_match"], True)

    def test_zero_baseline_wall_cannot_be_divided(self):
        compared = bench.compare_with_baseline(
            {"wall_s_mean": 37.0}, {"summary": {"wall_s_mean": 0.0}})

        self.assertIsNone(compared["wall_delta_pct"])

    def test_backtest_pool_style_metrics_layer_is_accepted(self):
        compared = bench.compare_with_baseline(
            CURRENT, {"metrics": {"total_return": 19.76, "total_trades": 16}})

        self.assertIs(compared["ret_match"], True)
        self.assertIs(compared["trades_match"], True)

    def test_flat_baseline_is_accepted(self):
        compared = bench.compare_with_baseline(
            CURRENT, {"wall_s": 37.0, "total_return": 19.76, "total_trades": 16})

        self.assertEqual(compared["wall_delta_pct"], 0.0)
        self.assertIs(compared["ret_match"], True)

    def test_baseline_readings_are_echoed_back(self):
        compared = bench.compare_with_baseline(
            CURRENT, {"summary": {"wall_s_mean": 38.0, "total_return": 19.76,
                                  "total_trades": 16}})

        self.assertEqual(compared["baseline_wall_s"], 38.0)
        self.assertEqual(compared["baseline_total_return"], 19.76)
        self.assertEqual(compared["baseline_total_trades"], 16)
        self.assertEqual(compared["wall_delta_s"], -1.0)


# ── 纯函数：渲染 ────────────────────────────────────────────────────────────

class RenderTest(unittest.TestCase):
    def test_full_report_has_one_line_per_run_plus_three_tail_lines(self):
        summary = bench.summarize_runs([_record(1), _record(2, wall=38.0)])

        lines = bench.render(summary).splitlines()

        self.assertEqual(len(lines), 5)
        self.assertTrue(lines[0].startswith("run1 "))
        self.assertTrue(lines[1].startswith("run2 "))
        self.assertTrue(lines[2].startswith("mean wall="))
        self.assertTrue(lines[3].startswith("ret="))
        self.assertTrue(lines[4].startswith("基线"))

    def test_run_line_contains_all_readings(self):
        line = bench.format_run_line(_record(wall=37.02, evals=1342))

        self.assertTrue(WALL_RE.search(line))
        self.assertIn("run1", line)
        self.assertIn("ret=+19.76%", line)
        self.assertIn("trades=16", line)
        self.assertIn("evals=1342", line)
        self.assertIn("ms/eval=27.6", line)
        self.assertIn("bars_hit=3", line)
        self.assertIn("price_hit=5", line)

    def test_render_with_empty_summary_does_not_raise(self):
        text = bench.render({})

        self.assertEqual(len(text.splitlines()), 3)
        self.assertIn("基线", text)          # 中文格式，编码不能炸
        text.encode("utf-8")

    def test_render_with_baseline_shows_match_flags(self):
        summary = bench.summarize_runs([_record()])
        baseline = {"summary": {"wall_s_mean": 38.0, "total_return": 19.7601,
                                "total_trades": 16}}

        line = bench.render(summary, baseline).splitlines()[-1]

        self.assertIn("wall_delta=", line)
        self.assertIn("ret_match=False", line)
        self.assertIn("trades_match=True", line)

    def test_render_without_baseline_still_has_a_baseline_line(self):
        line = bench.render({"runs": []}).splitlines()[-1]

        self.assertTrue(line.startswith("基线"))
        self.assertIn("--baseline-json", line)


# ── CLI ─────────────────────────────────────────────────────────────────────

class MainTest(_BenchTempDirCase):
    def test_missing_required_codes_file_returns_2(self):
        with _patched_engine(_result()) as (engine_cls, _, _):
            rc, out, err = _run_cli([])

        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--codes-file", err)
        engine_cls.assert_not_called()

    def test_nonexistent_codes_file_returns_2(self):
        missing = self.path("nope.txt")
        with _patched_engine(_result()) as (engine_cls, _, _):
            rc, out, err = _run_cli(["--codes-file", missing])

        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("读不了 --codes-file", err)
        self.assertNotIn("Traceback", err)
        engine_cls.assert_not_called()

    def test_empty_codes_file_returns_2(self):
        empty = self.write_text("empty.txt", "# 全被注释掉\n\n")
        with _patched_engine(_result()) as (engine_cls, _, _):
            rc, _, err = _run_cli(["--codes-file", empty])

        self.assertEqual(rc, 2)
        self.assertIn("没有可用代码", err)
        engine_cls.assert_not_called()

    def test_repeat_zero_returns_2(self):
        with _patched_engine(_result()) as (engine_cls, _, _):
            rc, out, err = _run_cli(self.argv("--repeat", "0"))

        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--repeat", err)
        engine_cls.assert_not_called()

    def test_negative_limit_returns_2(self):
        with _patched_engine(_result()) as (engine_cls, _, _):
            rc, _, err = _run_cli(self.argv("--limit", "-1"))

        self.assertEqual(rc, 2)
        self.assertIn("--limit", err)
        engine_cls.assert_not_called()

    def test_non_integer_repeat_returns_2(self):
        rc, _, err = _run_cli(self.argv("--repeat", "abc"))

        self.assertEqual(rc, 2)
        self.assertIn("--repeat", err)

    def test_start_after_end_returns_2(self):
        with _patched_engine(_result()) as (engine_cls, _, _):
            rc, _, err = _run_cli(self.argv(
                "--start", "2025-12-31", "--end", "2025-01-01"))

        self.assertEqual(rc, 2)
        self.assertIn("晚于", err)
        engine_cls.assert_not_called()

    def test_invalid_date_returns_2(self):
        rc, _, err = _run_cli(self.argv("--start", "2025/01/01"))

        self.assertEqual(rc, 2)
        self.assertIn("YYYY-MM-DD", err)

    def test_help_returns_0(self):
        rc, out, _ = _run_cli(["--help"])

        self.assertEqual(rc, 0)
        self.assertIn("--codes-file", out)
        self.assertIn("--baseline-json", out)

    def test_success_returns_0_and_wires_config(self):
        with _patched_engine(_result()) as (engine_cls, cache_stats, reset):
            rc, out, err = _run_cli(self.argv(
                "--start", "2025-01-01", "--end", "2025-12-31",
                "--cash", "100000", "--top-n", "3", "--max-stocks", "5"))

        self.assertEqual(rc, 0, err)
        config = engine_cls.call_args.args[0]
        self.assertEqual(config, {
            "universe": CODES,
            "start_date": "2025-01-01",
            "end_date": "2025-12-31",
            "initial_cash": 100000.0,
            "top_n": 3,
            "risk_overrides": {"max_stocks": 5},
            "prefetch_write": False,
        })
        self.assertEqual(engine_cls.return_value.run.call_args.args, ("bench-1",))
        self.assertEqual(cache_stats.call_count, 1)
        self.assertEqual(reset.call_count, 1)
        self.assertIn("run1 ", out)
        self.assertIn("ret=+19.76% trades=16 evals=1342", out)
        self.assertIn("bars_hit=3 price_hit=5", out)

    def test_defaults_match_documented_baseline(self):
        with _patched_engine(_result()) as (engine_cls, _, _):
            rc, _, err = _run_cli(["--codes-file", self.write_codes(CODES)])

        self.assertEqual(rc, 0, err)
        config = engine_cls.call_args.args[0]
        self.assertEqual(config["start_date"], "2025-01-01")
        self.assertEqual(config["end_date"], "2025-12-31")
        self.assertEqual(config["initial_cash"], 100000.0)
        self.assertEqual(config["top_n"], 3)
        self.assertEqual(config["risk_overrides"], {"max_stocks": 5})

    def test_repeat_two_runs_engine_twice_and_resets_twice(self):
        with _patched_engine(_result()) as (engine_cls, cache_stats, reset):
            rc, out, err = _run_cli(self.argv("--repeat", "2"))

        self.assertEqual(rc, 0, err)
        self.assertEqual(engine_cls.call_count, 2)
        self.assertEqual(reset.call_count, 2)
        self.assertEqual(cache_stats.call_count, 2)
        self.assertEqual(
            [call.args[0] for call in engine_cls.return_value.run.call_args_list],
            ["bench-1", "bench-2"])
        run_lines = [line for line in out.splitlines()
                     if re.match(r"^run\d+ ", line)]   # 别把尾部 runs=2 算进来
        self.assertEqual(len(run_lines), 2)
        self.assertIn("runs=2", out)

    def test_evals_count_sums_cache_hit_and_miss(self):
        with _patched_engine(_result(), stats=_stats(eval_hit=0, eval_miss=1342)):
            rc, out, _ = _run_cli(self.argv())

        self.assertEqual(rc, 0)
        self.assertIn("evals=1342", out)

    def test_limit_is_applied_to_universe(self):
        with _patched_engine(_result()) as (engine_cls, _, _):
            rc, _, err = _run_cli(self.argv("--limit", "2"))

        self.assertEqual(rc, 0, err)
        self.assertEqual(engine_cls.call_args.args[0]["universe"], CODES[:2])

    def test_quiet_prints_exactly_three_lines(self):
        with _patched_engine(_result()):
            rc, out, err = _run_cli(self.argv("--repeat", "2", "--quiet"))

        self.assertEqual(rc, 0, err)
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith("mean wall="))
        self.assertTrue(lines[1].startswith("ret="))
        self.assertTrue(lines[2].startswith("基线"))

    def test_engine_exception_returns_1_without_traceback(self):
        with _patched_engine(side_effect=RuntimeError("boom")):
            rc, out, err = _run_cli(self.argv("--quiet"))

        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("回测引擎异常", err)
        self.assertIn("bench-1", err)
        self.assertIn("boom", err)
        self.assertNotIn("Traceback", err)

    def test_engine_status_error_returns_1(self):
        fake = _result(status="error", error="无交易日数据")
        with _patched_engine(fake):
            rc, out, err = _run_cli(self.argv("--quiet"))

        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("回测未完成", err)
        self.assertIn("无交易日数据", err)

    def test_engine_non_dict_result_returns_1(self):
        with _patched_engine(["not", "a", "dict"]):
            rc, _, err = _run_cli(self.argv("--quiet"))

        self.assertEqual(rc, 1)
        self.assertIn("不是 dict", err)

    def test_missing_metrics_render_as_dashes(self):
        with _patched_engine(_result(metrics={})):
            rc, out, _ = _run_cli(self.argv())

        self.assertEqual(rc, 0)
        self.assertIn("ret=- trades=-", out)

    def test_json_report_structure(self):
        target = self.path(os.path.join("nested", "deep", "bench.json"))
        with _patched_engine(_result()):
            rc, _, err = _run_cli(self.argv("--json", target))

        self.assertEqual(rc, 0, err)
        self.assertTrue(os.path.exists(target))
        with open(target, "r", encoding="utf-8") as fh:
            text = fh.read()
        payload = json.loads(text)
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(sorted(payload),
                         ["baseline", "config", "generated_at", "summary"])

        summary = payload["summary"]
        self.assertEqual(summary["repeat"], 1)
        self.assertEqual(summary["evals"], 1342)
        self.assertEqual(summary["total_return"], 19.76)
        self.assertEqual(summary["total_trades"], 16)
        self.assertEqual(summary["runs"][0]["task_id"], "bench-1")
        self.assertEqual(summary["cache_stats"]["price_hit"], 5)
        self.assertIsNone(payload["baseline"])

    def test_json_write_failure_returns_2(self):
        with _patched_engine(_result()):
            rc, out, err = _run_cli(self.argv("--json", self.tmpdir))

        self.assertEqual(rc, 2)
        self.assertIn("基线", out)                # 报告已经打出来了
        self.assertIn("写不了 --json", err)

    def test_baseline_json_reports_match(self):
        baseline = self.write_json("old.json", {
            "summary": {"wall_s_mean": 37.0, "total_return": 19.76,
                        "total_trades": 16}})

        with _patched_engine(_result()):
            rc, out, err = _run_cli(self.argv("--baseline-json", baseline))

        self.assertEqual(rc, 0, err)
        self.assertIn("ret_match=True", out)
        self.assertIn("trades_match=True", out)

    def test_baseline_mismatch_keeps_exit_0_but_flags_false(self):
        baseline = self.write_json("old.json", {
            "summary": {"wall_s_mean": 37.0, "total_return": 19.7601,
                        "total_trades": 16}})

        with _patched_engine(_result()):
            rc, out, err = _run_cli(self.argv("--baseline-json", baseline))

        self.assertEqual(rc, 0, err)              # 验收读数不改退出码
        self.assertIn("ret_match=False", out)
        self.assertIn("trades_match=True", out)

    def test_baseline_json_is_written_into_report(self):
        baseline = self.write_json("old.json", {
            "summary": {"wall_s_mean": 40.0, "total_return": 19.76,
                        "total_trades": 16}})
        target = self.path("bench.json")

        with _patched_engine(_result()):
            rc, _, err = _run_cli(self.argv(
                "--baseline-json", baseline, "--json", target))

        self.assertEqual(rc, 0, err)
        with open(target, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertIs(payload["baseline"]["ret_match"], True)
        self.assertEqual(payload["baseline"]["baseline_wall_s"], 40.0)
        self.assertLess(payload["baseline"]["wall_delta_pct"], 0)

    def test_missing_baseline_file_returns_2(self):
        with _patched_engine(_result()) as (engine_cls, _, _):
            rc, _, err = _run_cli(self.argv(
                "--baseline-json", self.path("nope.json")))

        self.assertEqual(rc, 2)
        self.assertIn("读不了 --baseline-json", err)
        engine_cls.assert_not_called()

    def test_invalid_baseline_json_returns_2(self):
        bad = self.write_text("bad.json", "{not json")
        rc, _, err = _run_cli(self.argv("--baseline-json", bad))

        self.assertEqual(rc, 2)
        self.assertIn("不是合法 JSON", err)

    def test_baseline_top_level_array_returns_2(self):
        bad = self.write_json("array.json", [{"total_return": 19.76}])
        rc, _, err = _run_cli(self.argv("--baseline-json", bad))

        self.assertEqual(rc, 2)
        self.assertIn("顶层必须是 JSON 对象", err)

    def test_profile_prints_cprofile_rows(self):
        with _patched_engine(_result()):
            rc, out, err = _run_cli(self.argv("--profile"))

        self.assertEqual(rc, 0, err)
        self.assertIn("ncalls", out)
        self.assertIn("cumtime", out)

    def test_profile_with_quiet_keeps_stdout_at_three_lines(self):
        with _patched_engine(_result()):
            rc, out, err = _run_cli(self.argv("--profile", "--quiet"))

        self.assertEqual(rc, 0, err)
        self.assertEqual(len(out.strip().splitlines()), 3)
        self.assertIn("ncalls", err)


class PreloadTest(_BenchTempDirCase):
    """快照预载：计时循环之前一次，`--repeat` 共用，失败不影响基准。"""

    def test_preload_happens_before_engine_construction(self):
        events = []
        self.preload_mock.side_effect = lambda kind, codes: (
            events.append(("preload", kind, list(codes))),
            {"codes": len(list(codes)), "rows": 1200})[1]

        with _patched_engine(_result()) as (engine_cls, _, _):
            # 引擎构造也记一笔：预载必须排在它前面（否则查库时间落进 wall_s）。
            engine_cls.side_effect = lambda config: (
                events.append(("engine",)), engine_cls.return_value)[1]
            rc, _, err = _run_cli(self.argv("--quiet"))

        self.assertEqual(rc, 0, err)
        self.assertEqual([event[0] for event in events], ["preload", "engine"])
        self.assertEqual(events[0], ("preload", "fund_flow", CODES))

    def test_preload_kind_matches_pool_contract(self):
        self.assertEqual(bench.PRELOAD_KIND, "fund_flow")

    def test_preload_receives_the_benchmark_universe(self):
        with _patched_engine(_result()):
            rc, _, err = _run_cli(self.argv("--quiet"))

        self.assertEqual(rc, 0, err)
        self.assertEqual(self.preload_mock.call_count, 1)
        self.assertEqual(self.preload_mock.call_args.args, ("fund_flow", CODES))

    def test_repeat_preloads_once_for_the_shared_universe(self):
        with _patched_engine(_result()) as (engine_cls, _, _):
            rc, _, err = _run_cli(self.argv("--repeat", "3", "--quiet"))

        self.assertEqual(rc, 0, err)
        self.assertEqual(engine_cls.call_count, 3)   # 三轮都跑了
        self.assertEqual(self.preload_mock.call_count, 1)

    def test_preload_uses_universe_after_limit(self):
        with _patched_engine(_result()):
            rc, _, err = _run_cli(self.argv("--limit", "2", "--quiet"))

        self.assertEqual(rc, 0, err)
        self.assertEqual(self.preload_mock.call_args.args,
                         ("fund_flow", CODES[:2]))

    def test_preload_exception_does_not_fail_the_benchmark(self):
        self.preload_mock.side_effect = RuntimeError("mongo down")
        with _patched_engine(_result()) as (engine_cls, _, _):
            rc, out, err = _run_cli(self.argv("--quiet"))

        self.assertEqual(rc, 0, err)
        self.assertEqual(engine_cls.call_count, 1)
        self.assertIn("ret=+19.76%", out)

    def test_preload_zero_result_does_not_fail_the_benchmark(self):
        self.preload_mock.return_value = {"codes": 0, "rows": 0}
        with _patched_engine(_result()) as (engine_cls, _, _):
            rc, out, err = _run_cli(self.argv("--quiet"))

        self.assertEqual(rc, 0, err)
        self.assertEqual(engine_cls.call_count, 1)
        self.assertIn("ret=+19.76%", out)


if __name__ == "__main__":
    unittest.main()
