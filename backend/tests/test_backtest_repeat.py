"""`backend.scripts.backtest_repeat` 的单元测试：不连 Mongo、不跑真回测、不发网络。

引擎只在 `repeat._run_backtest()` 里延迟 import，所以这里统一
`mock.patch("backend.engine.backtest.BacktestEngine")` 打桩；纯函数（指纹 / 比对 /
配置）直接调，CLI 用 `main(argv)` 返回值 + redirect 收 stdout/stderr。
"""
import io
import json
import os
import random
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from backend.scripts import backtest_repeat as repeat

CODES = ["600519", "000858", "601318", "159915", "510300"]

# `--limit` 用例的清单：必须比截断值长，才分得清「前 N 只」与「全部」。
# 顺序刻意不是按代码值排序（601318 在 159915 之前），用来证明截的是文件序。
LIMIT_CODES = ["600519", "000858", "601318", "159915", "510300",
               "600036", "000001", "601988"]

ORDERS_A = [
    {"date": "2024-01-02", "code": "600519", "action": "买入",
     "price": 10.0, "quantity": 100, "amount": 1000.0, "commission": 5.0},
    {"date": "2024-02-01", "code": "600519", "action": "卖出",
     "price": 11.0, "quantity": 100, "amount": 1100.0, "pnl": 95.0},
]

# 与 ORDERS_A 内容完全一致，只有键序不同：指纹必须相同。
ORDERS_A_REORDERED = [
    {"commission": 5.0, "amount": 1000.0, "quantity": 100, "price": 10.0,
     "action": "买入", "code": "600519", "date": "2024-01-02"},
    {"pnl": 95.0, "amount": 1100.0, "quantity": 100, "price": 11.0,
     "action": "卖出", "code": "600519", "date": "2024-02-01"},
]

# 只有一笔价格不同：指纹必须不同。
ORDERS_B = [dict(ORDERS_A[0], price=12.0), ORDERS_A[1]]


def _result(orders=None, *, trades=60, total_return=29.88, metrics=None,
            status="done", error=None):
    """造一个引擎返回值的形状：status + metrics + orders。"""
    if metrics is None:
        metrics = {"total_trades": trades, "total_return": total_return}
    return {
        "status": status,
        "metrics": metrics,
        "orders": [] if orders is None else orders,
        "error": error,
    }


def _run_cli(argv):
    """跑 `main(argv)` 并把 stdout/stderr 收回来（`main` 返回 int，不抛 SystemExit）。"""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = repeat.main(argv)
    return rc, out.getvalue(), err.getvalue()


class _RepeatTempDirCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="backtest-repeat-")

        # `_preload_metrics()` 会去问真 Mongo；CLI 用例统一打桩，免得装了
        # pymongo 的机器上跑单测时意外连库。需要看调用细节的用例在自己的
        # 作用域里再 patch 一次即可（内层覆盖外层）。
        preload = mock.patch("backend.engine.metrics_store.preload",
                             return_value={"codes": len(CODES), "rows": 3630})
        preload.start()
        self.addCleanup(preload.stop)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def path(self, name):
        return os.path.join(self.tmpdir, name)

    def write_codes(self, codes, name="codes.txt"):
        target = self.path(name)
        with open(target, "w", encoding="utf-8", newline="\n") as fh:
            for code in codes:
                fh.write(code + "\n")
        return target


# ── 纯函数：指纹 ────────────────────────────────────────────────────────────

class HashOrdersTest(unittest.TestCase):
    def test_same_content_different_key_order_same_hash(self):
        self.assertEqual(repeat.hash_orders(ORDERS_A),
                         repeat.hash_orders(ORDERS_A_REORDERED))

    def test_different_content_different_hash(self):
        self.assertNotEqual(repeat.hash_orders(ORDERS_A),
                            repeat.hash_orders(ORDERS_B))

    def test_none_and_empty_orders_hash_the_same(self):
        self.assertEqual(repeat.hash_orders(None), repeat.hash_orders([]))

    def test_hash_is_16_hex_chars(self):
        digest = repeat.hash_orders(ORDERS_A)

        self.assertEqual(len(digest), 16)
        self.assertTrue(all(ch in "0123456789abcdef" for ch in digest))

    def test_list_order_matters(self):
        # orders 是成交序列，先后顺序属于结果本身，不能被 sort_keys 抹平。
        self.assertNotEqual(repeat.hash_orders(ORDERS_A),
                            repeat.hash_orders(list(reversed(ORDERS_A))))


# ── 纯函数：比对 ────────────────────────────────────────────────────────────

class CompareRunsTest(unittest.TestCase):
    def test_identical_when_all_hashes_match(self):
        result = repeat.compare_runs([{"run": 1, "hash": "abc"},
                                      {"run": 2, "hash": "abc"}])

        self.assertTrue(result["identical"])
        self.assertEqual([r["run"] for r in result["runs"]], [1, 2])

    def test_not_identical_when_one_hash_differs(self):
        result = repeat.compare_runs([{"run": 1, "hash": "abc"},
                                      {"run": 2, "hash": "def"}])

        self.assertFalse(result["identical"])

    def test_empty_results_are_not_identical(self):
        # 没有可比的运行，不能声称「一致」。
        self.assertFalse(repeat.compare_runs([])["identical"])

    def test_missing_hash_is_not_identical(self):
        result = repeat.compare_runs([{"run": 1}, {"run": 2}])

        self.assertFalse(result["identical"])

    def test_does_not_mutate_input_results(self):
        source = [{"run": 1, "hash": "abc"}]

        repeat.compare_runs(source)

        self.assertEqual(source, [{"run": 1, "hash": "abc"}])


# ── 纯函数：配置 ────────────────────────────────────────────────────────────

class BuildConfigTest(unittest.TestCase):
    def test_builds_engine_config_with_defaults(self):
        config = repeat.build_config(["600519", "000858"])

        self.assertEqual(config, {
            "universe": ["600519", "000858"],
            "start_date": "2023-11-01",
            "end_date": "2026-10-31",
            "initial_cash": 100000.0,
            "top_n": 3,
            "risk_overrides": {"max_stocks": 5},
            "prefetch_write": False,
        })
        self.assertIsInstance(config["initial_cash"], float)
        self.assertIsInstance(config["top_n"], int)

    def test_prefetch_write_defaults_to_false(self):
        config = repeat.build_config(["600519"])

        self.assertIn("prefetch_write", config)         # 不依赖引擎默认值
        self.assertIs(config["prefetch_write"], False)

    def test_prefetch_write_can_be_enabled(self):
        config = repeat.build_config(["600519"], prefetch_write=True)

        self.assertIs(config["prefetch_write"], True)

    def test_universe_is_a_copy(self):
        codes = ["600519"]
        config = repeat.build_config(codes, cash="250000", top_n="2",
                                     start=" 2024-01-01 ", end="2024-12-31",
                                     max_stocks="4")

        codes.append("000858")

        self.assertEqual(config["universe"], ["600519"])
        self.assertEqual(config["initial_cash"], 250000.0)
        self.assertEqual(config["top_n"], 2)
        self.assertEqual(config["start_date"], "2024-01-01")
        self.assertEqual(config["risk_overrides"], {"max_stocks": 4})


# ── CLI ─────────────────────────────────────────────────────────────────────

class CliTest(_RepeatTempDirCase):
    def setUp(self):
        super().setUp()
        self.codes_path = self.write_codes(CODES)

    def argv(self, *extra):
        return ["--codes-file", self.codes_path, *extra]

    def collect_configs(self, argv):
        """跑一次 CLI，返回 (rc, out, err, 每次构造引擎时的 config)。"""
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = _result(ORDERS_A)
            rc, out, err = _run_cli(argv)
            configs = [call.args[0] for call in eng_cls.call_args_list]
        return rc, out, err, configs

    def test_deterministic_runs_exit_0(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = _result(ORDERS_A)
            rc, out, err = _run_cli(self.argv())

        self.assertEqual(rc, 0, err)
        digest = repeat.hash_orders(ORDERS_A)
        self.assertEqual(out.strip().splitlines(), [
            f"run1 {digest} trades=60 ret=29.88",
            f"run2 {digest} trades=60 ret=29.88",
            "identical=True",
        ])
        self.assertEqual(eng_cls.call_count, 2)
        self.assertEqual(
            [call.args[0] for call in eng_cls.return_value.run.call_args_list],
            ["repeat-1", "repeat-2"])
        configs = [call.args[0] for call in eng_cls.call_args_list]
        self.assertEqual(configs[0], configs[1])
        self.assertEqual(configs[0]["universe"], CODES)

    def test_nondeterministic_runs_exit_1(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.side_effect = [
                _result(ORDERS_A), _result(ORDERS_B)]
            rc, out, err = _run_cli(self.argv())

        self.assertEqual(rc, 1, err)
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], (f"run1 {repeat.hash_orders(ORDERS_A)} "
                                    "trades=60 ret=29.88"))
        self.assertEqual(lines[1], (f"run2 {repeat.hash_orders(ORDERS_B)} "
                                    "trades=60 ret=29.88"))
        self.assertEqual(lines[2], "identical=False")
        self.assertNotEqual(repeat.hash_orders(ORDERS_A),
                            repeat.hash_orders(ORDERS_B))

    def test_single_run_is_trivially_identical(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = _result(ORDERS_A)
            rc, out, _ = _run_cli(self.argv("--runs", "1"))

        self.assertEqual(rc, 0)
        self.assertEqual(len(out.strip().splitlines()), 2)
        self.assertEqual(out.strip().splitlines()[-1], "identical=True")

    def test_runs_zero_returns_2_without_touching_engine(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            rc, out, err = _run_cli(self.argv("--runs", "0"))

        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--runs", err)
        self.assertIn("≥ 1", err)
        eng_cls.assert_not_called()

    def test_non_integer_runs_returns_2(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            rc, out, err = _run_cli(self.argv("--runs", "abc"))

        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--runs", err)
        eng_cls.assert_not_called()

    def test_missing_required_codes_file_returns_2(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            rc, out, err = _run_cli([])

        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--codes-file", err)
        eng_cls.assert_not_called()

    def test_nonexistent_codes_file_returns_2(self):
        missing = self.path("nope.txt")
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            rc, out, err = _run_cli(["--codes-file", missing])

        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("读不了", err)
        self.assertIn(missing, err)
        self.assertNotIn("Traceback", err)
        eng_cls.assert_not_called()

    def test_empty_codes_file_returns_2(self):
        empty = self.path("empty.txt")
        with open(empty, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("# 全被注释掉\n\n")

        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            rc, _, err = _run_cli(["--codes-file", empty])

        self.assertEqual(rc, 2)
        self.assertIn("没有可用代码", err)
        eng_cls.assert_not_called()

    def test_bad_filter_type_returns_2(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            rc, _, err = _run_cli(self.argv("--filter-type", "bond"))

        self.assertEqual(rc, 2)
        self.assertIn("--filter-type", err)
        eng_cls.assert_not_called()

    def test_start_after_end_returns_2(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            rc, _, err = _run_cli(self.argv(
                "--start", "2025-01-01", "--end", "2024-01-01"))

        self.assertEqual(rc, 2)
        self.assertIn("晚于", err)
        eng_cls.assert_not_called()

    def test_invalid_date_returns_2(self):
        rc, _, err = _run_cli(self.argv("--start", "2024/01/01"))

        self.assertEqual(rc, 2)
        self.assertIn("YYYY-MM-DD", err)

    def test_help_returns_0(self):
        rc, out, _ = _run_cli(["--help"])

        self.assertEqual(rc, 0)
        self.assertIn("--codes-file", out)

    def test_filter_type_etf_wires_filtered_universe(self):
        rc, out, err, configs = self.collect_configs(
            self.argv("--filter-type", "etf", "--runs", "1"))

        self.assertEqual(rc, 0, err)
        self.assertEqual(configs[0]["universe"], ["159915", "510300"])

    def test_cli_wires_all_options_into_config(self):
        rc, _, err, configs = self.collect_configs(self.argv(
            "--start", "2024-01-01", "--end", "2024-12-31",
            "--cash", "250000", "--top-n", "2", "--max-stocks", "4",
            "--runs", "1"))

        self.assertEqual(rc, 0, err)
        config = configs[0]
        self.assertEqual(config["start_date"], "2024-01-01")
        self.assertEqual(config["end_date"], "2024-12-31")
        self.assertEqual(config["initial_cash"], 250000.0)
        self.assertEqual(config["top_n"], 2)
        self.assertEqual(config["risk_overrides"], {"max_stocks": 4})

    def test_json_report_structure(self):
        target = self.path(os.path.join("nested", "deep", "report.json"))
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = _result(ORDERS_A)
            rc, _, err = _run_cli(self.argv("--json", target))

        self.assertEqual(rc, 0, err)
        self.assertTrue(os.path.exists(target))
        with open(target, "r", encoding="utf-8") as fh:
            text = fh.read()
        payload = json.loads(text)
        self.assertTrue(text.endswith("\n"))

        self.assertEqual(sorted(payload), ["config", "identical", "runs"])
        self.assertIs(payload["identical"], True)
        self.assertEqual([run["run"] for run in payload["runs"]], [1, 2])

        first = payload["runs"][0]
        self.assertEqual(first["task_id"], "repeat-1")
        self.assertEqual(first["hash"], repeat.hash_orders(ORDERS_A))
        self.assertEqual(first["trades"], 60)
        self.assertEqual(first["total_return"], 29.88)
        self.assertEqual(first["universe"], CODES)
        self.assertIsNone(first["seed"])

        self.assertEqual(payload["config"], repeat.build_config(CODES))

    def test_json_reports_non_identical_result(self):
        target = self.path("report.json")
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.side_effect = [
                _result(ORDERS_A), _result(ORDERS_B)]
            rc, _, _ = _run_cli(self.argv("--json", target))

        self.assertEqual(rc, 1)
        with open(target, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertIs(payload["identical"], False)
        self.assertNotEqual(payload["runs"][0]["hash"],
                            payload["runs"][1]["hash"])

    def test_json_write_failure_returns_2(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = _result(ORDERS_A)
            rc, out, err = _run_cli(self.argv("--json", self.tmpdir))

        self.assertEqual(rc, 2)
        self.assertIn("identical=True", out)      # 结论已经打出来了
        self.assertIn("写不了 --json", err)

    def test_shuffle_seeds_each_run_and_is_reproducible(self):
        target = self.path("shuffle.json")
        argv = self.argv("--shuffle", "--runs", "3", "--seed", "7",
                         "--json", target)

        rc1, _, err1, configs1 = self.collect_configs(argv)
        rc2, _, err2, configs2 = self.collect_configs(argv)

        self.assertEqual(rc1, 0, err1)
        self.assertEqual(rc2, 0, err2)
        expected = []
        for seed in (7, 8, 9):
            order = list(CODES)
            random.Random(seed).shuffle(order)
            expected.append(order)
        self.assertEqual([c["universe"] for c in configs1], expected)
        self.assertEqual([c["universe"] for c in configs2], expected)
        self.assertEqual(sorted(expected[0]), sorted(CODES))
        self.assertNotEqual(expected[0], expected[1])

        with open(target, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertEqual([run["seed"] for run in payload["runs"]], [7, 8, 9])

    def test_without_shuffle_every_run_gets_same_order(self):
        _, _, _, configs = self.collect_configs(self.argv("--runs", "3"))

        self.assertEqual([c["universe"] for c in configs], [CODES] * 3)

    def test_engine_exception_returns_1_without_traceback(self):
        with mock.patch("backend.engine.backtest.BacktestEngine",
                        side_effect=RuntimeError("boom")):
            rc, out, err = _run_cli(self.argv())

        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("回测引擎异常", err)
        self.assertIn("boom", err)
        self.assertNotIn("Traceback", err)

    def test_engine_status_error_returns_1(self):
        fake = _result(status="error", error="无交易日数据")
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = fake
            rc, out, err = _run_cli(self.argv())

        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("回测未完成", err)
        self.assertIn("无交易日数据", err)

    def test_engine_non_dict_result_returns_1(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = ["not", "a", "dict"]
            rc, _, err = _run_cli(self.argv())

        self.assertEqual(rc, 1)
        self.assertIn("不是 dict", err)

    def test_missing_metrics_render_as_dashes(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = _result(
                ORDERS_A, metrics={})
            rc, out, _ = _run_cli(self.argv("--runs", "1"))

        self.assertEqual(rc, 0)
        self.assertEqual(
            out.strip().splitlines()[0],
            f"run1 {repeat.hash_orders(ORDERS_A)} trades=- ret=-")

    def test_trade_count_alias_is_used(self):
        metrics = {"trade_count": 12, "total_return": 1.5}
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = _result(
                ORDERS_A, metrics=metrics)
            rc, out, _ = _run_cli(self.argv("--runs", "1"))

        self.assertEqual(rc, 0)
        self.assertIn("trades=12 ret=1.50", out)

    def test_quiet_keeps_report_and_verdict(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = _result(ORDERS_A)
            rc, out, _ = _run_cli(self.argv("--quiet"))

        self.assertEqual(rc, 0)
        self.assertEqual(len(out.strip().splitlines()), 3)
        self.assertEqual(out.strip().splitlines()[-1], "identical=True")


# ── --limit：清单文件序的前 N 只 ────────────────────────────────────────────

class LimitTest(_RepeatTempDirCase):
    """`--limit N` 截的是清单文件序的前 N 只，不是随机抽样。

    语义对齐 `backtest_pool --codes-file --limit`：落点在 `--filter-type` 过滤
    之后、构造 config 之前；`0` 与不传完全等价；负数按参数错误退出 2。
    """

    def setUp(self):
        super().setUp()
        self.codes_path = self.write_codes(LIMIT_CODES, name="limit-codes.txt")

    def argv(self, *extra):
        return ["--codes-file", self.codes_path, *extra]

    def configs(self, *extra):
        """跑一次 CLI（断言成功），返回每次构造引擎时的 config。"""
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = _result(ORDERS_A)
            rc, _, err = _run_cli(self.argv(*extra))
            configs = [call.args[0] for call in eng_cls.call_args_list]
        self.assertEqual(rc, 0, err)
        return configs

    def test_limit_absent_and_zero_keep_the_full_filtered_list(self):
        for extra in ((), ("--limit", "0")):
            with self.subTest(extra=extra):
                self.assertEqual(self.configs(*extra)[0]["universe"],
                                 LIMIT_CODES)
        # 「完整」指完整过滤结果：先过滤再截断，limit=0 不该把过滤结果截短。
        self.assertEqual(
            self.configs("--filter-type", "etf", "--limit", "0")[0]["universe"],
            ["159915", "510300"])

    def test_limit_takes_first_n_and_keeps_file_order(self):
        universe = self.configs("--limit", "5")[0]["universe"]

        self.assertEqual(universe, LIMIT_CODES[:5])
        # 不是按代码值排序：清单里 601318 在 159915 之前，顺序原样保留。
        self.assertEqual(universe[2:4], ["601318", "159915"])

    def test_limit_larger_than_list_keeps_every_code(self):
        self.assertEqual(self.configs("--limit", "999")[0]["universe"],
                         LIMIT_CODES)

    def test_limit_applies_after_filter_type(self):
        # 过滤后是 [159915, 510300]（ETF），再取前 1 只 → 159915。
        # 若先截断再过滤，600519 会占掉名额并在这里暴露。
        universe = self.configs("--filter-type", "etf", "--limit", "1")[0]["universe"]

        self.assertEqual(universe, ["159915"])

    def test_limit_is_reused_by_every_run(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = _result(ORDERS_A)
            rc, _, err = _run_cli(self.argv("--runs", "3", "--limit", "2"))
            universes = [call.args[0]["universe"]
                         for call in eng_cls.call_args_list]

        self.assertEqual(rc, 0, err)
        self.assertEqual(universes, [LIMIT_CODES[:2]] * 3)

    def test_negative_limit_exits_2(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            rc, out, err = _run_cli(self.argv("--limit", "-1"))

        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--limit", err)
        self.assertIn("非负整数", err)
        eng_cls.assert_not_called()

    def test_non_integer_limit_exits_2(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            rc, out, err = _run_cli(self.argv("--limit", "abc"))

        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--limit", err)
        eng_cls.assert_not_called()

    def test_json_config_records_truncated_universe_without_new_keys(self):
        target = self.path("limit.json")
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = _result(ORDERS_A)
            rc, _, err = _run_cli(self.argv("--limit", "3", "--json", target))

        self.assertEqual(rc, 0, err)
        with open(target, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertEqual(sorted(payload), ["config", "identical", "runs"])
        self.assertEqual(payload["config"]["universe"], LIMIT_CODES[:3])
        self.assertEqual(payload["runs"][0]["universe"], LIMIT_CODES[:3])

    def test_help_documents_limit(self):
        text = "".join(repeat._build_parser().format_help().split())

        self.assertIn("--limit", text)
        self.assertIn("清单文件序", text)
        self.assertIn("不是随机抽样", text)


# ── 只读默认：prefetch_write ────────────────────────────────────────────────

class PrefetchWriteTest(_RepeatTempDirCase):
    """测量工具默认只读：每次 run 的 config 都必须显式带 `prefetch_write`。

    真事故：`prefetch_bars` 在库覆盖不足时会联网补 K 线并写库，两次「同配置」
    运行就可能读到不同数据（2026-11-05 一次 16 格对照期间 16,054 条
    `daily_bars` 被实验自己改写），`identical=False` 便毫无意义。
    """

    def setUp(self):
        super().setUp()
        self.codes_path = self.write_codes(CODES)

    def _configs(self, *extra):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = _result(ORDERS_A)
            rc, _, err = _run_cli(["--codes-file", self.codes_path, *extra])
            configs = [call.args[0] for call in eng_cls.call_args_list]
        self.assertEqual(rc, 0, err)
        return configs

    def test_every_run_is_read_only_by_default(self):
        configs = self._configs()

        self.assertEqual(len(configs), 2)
        for config in configs:
            self.assertIn("prefetch_write", config)
            self.assertIs(config["prefetch_write"], False)

    def test_flag_turns_every_run_writable(self):
        configs = self._configs("--prefetch-write")

        self.assertEqual(len(configs), 2)
        for config in configs:
            self.assertIs(config["prefetch_write"], True)

    def test_json_config_records_the_flag(self):
        target = self.path("report.json")

        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = _result(ORDERS_A)
            rc, _, err = _run_cli(["--codes-file", self.codes_path,
                                   "--prefetch-write", "--json", target])
        self.assertEqual(rc, 0, err)

        with open(target, "r", encoding="utf-8") as fh:
            config = json.load(fh)["config"]
        self.assertIs(config["prefetch_write"], True)

    def test_help_documents_why_read_only_is_the_default(self):
        text = " ".join(repeat._build_parser().format_help().split())

        self.assertIn("--prefetch-write", text)
        self.assertIn("实验不能改实验数据", text)


# ── 池快照预载 ──────────────────────────────────────────────────────────────

class PreloadTest(_RepeatTempDirCase):
    """`metrics_store.preload()`：构造引擎前、按本次 universe、同一集合只调一次。"""

    def setUp(self):
        super().setUp()
        self.codes_path = self.write_codes(CODES)

    def argv(self, *extra):
        return ["--codes-file", self.codes_path, *extra]

    def test_preload_runs_before_engine_with_fund_flow_kind(self):
        order = []

        def fake_preload(kind, codes):
            order.append(("preload", kind, list(codes)))
            return {"codes": len(codes), "rows": 726}

        class FakeEngine:
            def __init__(self, config):
                order.append(("engine", list(config["universe"])))

            def run(self, task_id):
                return _result(ORDERS_A)

        with mock.patch("backend.engine.metrics_store.preload",
                        side_effect=fake_preload) as preload, \
                mock.patch("backend.engine.backtest.BacktestEngine", FakeEngine):
            rc, out, err = _run_cli(self.argv())

        self.assertEqual(rc, 0, err)
        # 两次 run 的 universe 集合相同 → 只预载一次，参数就是本次 codes。
        self.assertEqual(preload.call_args_list, [mock.call("fund_flow", CODES)])
        self.assertEqual([step[0] for step in order],
                         ["preload", "engine", "engine"])
        self.assertTrue(out.strip().endswith("identical=True"))

    def test_shuffled_runs_preload_once_with_the_first_order(self):
        first = list(CODES)
        random.Random(repeat.DEFAULT_SEED).shuffle(first)

        with mock.patch("backend.engine.metrics_store.preload",
                        return_value={"codes": len(CODES), "rows": 726}) as preload, \
                mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = _result(ORDERS_A)
            rc, _, err = _run_cli(self.argv("--shuffle", "--runs", "3"))

        self.assertEqual(rc, 0, err)
        # --shuffle 只改顺序；快照按 code 索引，第二、三次运行不该重复预载。
        preload.assert_called_once_with("fund_flow", first)

    def test_preload_uses_the_filtered_universe(self):
        with mock.patch("backend.engine.metrics_store.preload",
                        return_value={"codes": 2, "rows": 1452}) as preload, \
                mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = _result(ORDERS_A)
            rc, _, err = _run_cli(self.argv("--filter-type", "etf", "--runs", "1"))

        self.assertEqual(rc, 0, err)
        preload.assert_called_once_with("fund_flow", ["159915", "510300"])

    def test_preload_failure_keeps_runs_and_verdict(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = _result(ORDERS_A)
            rc_ok, out_ok, err_ok = _run_cli(self.argv("--runs", "2"))
        self.assertEqual(rc_ok, 0, err_ok)

        with mock.patch("backend.engine.metrics_store.preload",
                        side_effect=RuntimeError("mongo down")), \
                mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = _result(ORDERS_A)
            rc, out, err = _run_cli(self.argv("--runs", "2"))

        # 预载只是加速：失败必须静默退回按需缓存，结果与预载成功时逐字相同。
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, out_ok)
        self.assertIn("identical=True", out)
        self.assertNotIn("Traceback", err)


if __name__ == "__main__":
    unittest.main()
