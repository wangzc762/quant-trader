"""`backend.scripts.backtest_seed_band` 的单元测试：只验契约，不跑真回测。

噪声带脚本的价值全在「读数可信」上，所以这里不测统计量本身，而是测四条契约：
  - `--seeds` 的解析/去重/拒绝（负种子、乱码、空列表必须在跑回测前 rc 2）；
  - 每个种子的配置只差 `selection_random_seed`，其余口径与 A/B 脚本一致；
  - 单格异常只坏一条（不改退出码、不影响其它种子），记录里始终带 `seed`；
  - 摘要按窗口聚合 ret/dd，失败格与缺值不进样本，单样本时 σ 写 None。

真回测要读 Mongo/K 线并跑满窗口，这里一律 patch `BacktestEngine`。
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

from backend.scripts import backtest_seed_band as band


def _metrics(total_return: float = 10.0, max_drawdown: float = -8.0) -> dict:
    return {
        "total_return": total_return,
        "benchmark_return": 3.0,
        "excess_return": total_return - 3.0,
        "max_drawdown": max_drawdown,
        "sharpe": 0.8,
        "total_trades": 12,
    }


class BandTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="seed_band_test_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.codes_path = os.path.join(self.tmp, "codes.txt")
        with open(self.codes_path, "w", encoding="utf-8") as handle:
            handle.write("000001\n600519\n")
        self.out_path = os.path.join(self.tmp, "band.jsonl")

    def _run(self, argv: list[str]):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = band.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def _records(self) -> list[dict]:
        with open(self.out_path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]


class ParseSeedsTest(unittest.TestCase):
    def test_parses_and_dedupes_in_order(self) -> None:
        self.assertEqual(band.parse_seeds("3, 1,3,2"), [3, 1, 2])
        self.assertEqual(band.parse_seeds(["7", " 7 ", "9"]), [7, 9])
        self.assertEqual(band.parse_seeds("5;5"), [5])   # 分号也认

    def test_zero_is_legal_seed(self) -> None:
        self.assertEqual(band.parse_seeds("0"), [0])

    def test_rejects_negative_garbage_and_empty(self) -> None:
        for bad in ("-1", "abc", "1,xx", "", "  ", ",,,"):
            with self.assertRaises(band.BandError):
                band.parse_seeds(bad)

    def test_none_is_empty_list(self) -> None:
        self.assertEqual(band.parse_seeds(None), [])


class BandConfigTest(unittest.TestCase):
    def test_random_rank_and_seed_only_difference(self) -> None:
        a = band.band_config(["000001"], "y3", 11)
        b = band.band_config(["000001"], "y3", 12)
        self.assertEqual(a["selection_rank"], "random")
        self.assertEqual(a["selection_random_seed"], 11)
        self.assertEqual(b["selection_random_seed"], 12)
        self.assertFalse(a["market_regime"])       # 噪声带固定在闸门关闭档
        self.assertFalse(a["prefetch_write"])
        self.assertEqual(a["risk_overrides"], {"max_stocks": 5})
        self.assertEqual(a["start_date"], "2025-11-01")

    def test_risk_override_merges_and_wins(self) -> None:
        config = band.band_config(["000001"], "ytd", 1, max_stocks=3,
                                  extra_risk={"intraday_stops": True,
                                              "max_stocks": 2})
        self.assertEqual(config["risk_overrides"]["intraday_stops"], True)
        self.assertEqual(config["risk_overrides"]["max_stocks"], 2)

    def test_rejects_config_level_override(self) -> None:
        with self.assertRaises(Exception):
            band.band_config(["000001"], "y2", 1,
                             extra_risk={"market_regime": True})

    def test_mode_on_opens_regime_gate(self) -> None:
        off = band.band_config(["000001"], "y2", 7)
        on = band.band_config(["000001"], "y2", 7, mode="on")
        self.assertFalse(off["market_regime"])
        self.assertTrue(on["market_regime"])
        self.assertEqual(on["selection_random_seed"], 7)


class RunBandTest(unittest.TestCase):
    def test_runs_every_window_and_seed_with_its_own_seed(self) -> None:
        seen: list[dict] = []

        def runner(config, task_id):
            seen.append(config)
            return {"metrics": _metrics()}

        records = band.run_band(["000001"], ["y2", "y3"], [1, 2], runner=runner)
        self.assertEqual([(r["win"], r["seed"]) for r in records],
                         [("y2", 1), ("y2", 2), ("y3", 1), ("y3", 2)])
        self.assertEqual([c["selection_random_seed"] for c in seen], [1, 2, 1, 2])
        self.assertEqual([c["start_date"] for c in seen],
                         ["2024-11-01", "2024-11-01", "2025-11-01", "2025-11-01"])
        for record in records:
            self.assertEqual(record["seed"], record["seed"])
            self.assertNotIn("error", record)

    def test_single_failure_does_not_stop_the_batch(self) -> None:
        calls = {"n": 0}

        def runner(config, task_id):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("boom")
            return {"metrics": _metrics()}

        records = band.run_band(["000001"], ["y2"], [1, 2, 3], runner=runner)
        self.assertEqual(len(records), 3)
        self.assertNotIn("error", records[0])
        self.assertIn("boom", records[1]["error"])
        self.assertEqual(records[1]["seed"], 2)
        self.assertNotIn("error", records[2])

    def test_on_record_callback_fires_per_cell(self) -> None:
        got: list[dict] = []
        band.run_band(["000001"], ["y2"], [1, 2],
                      runner=lambda c, t: {"metrics": _metrics()},
                      on_record=got.append)
        self.assertEqual(len(got), 2)
        self.assertEqual([r["seed"] for r in got], [1, 2])


class SummarizeTest(unittest.TestCase):
    def test_mean_stdev_min_max(self) -> None:
        records = [
            {"win": "y3", "ret": 3.0, "dd": -8.0},
            {"win": "y3", "ret": 5.0, "dd": -10.0},
            {"win": "y3", "ret": 10.0, "dd": -6.0},
        ]
        summary = band.summarize_band(records)["y3"]
        self.assertEqual(summary["n"], 3)
        self.assertAlmostEqual(summary["ret_mean"], 6.0)
        self.assertAlmostEqual(summary["ret_min"], 3.0)
        self.assertAlmostEqual(summary["ret_max"], 10.0)
        self.assertIsNotNone(summary["ret_sd"])

    def test_single_sample_has_no_stdev(self) -> None:
        summary = band.summarize_band([{"win": "y2", "ret": 4.0}])
        self.assertEqual(summary["y2"]["n"], 1)
        self.assertEqual(summary["y2"]["ret_mean"], 4.0)
        self.assertIsNone(summary["y2"]["ret_sd"])

    def test_ignores_errors_unknown_windows_and_missing_values(self) -> None:
        records = [
            {"win": "y2", "ret": 4.0},
            {"win": "y2", "error": "boom"},
            {"win": "nope", "ret": 99.0},
            {"win": "y2", "ret": None},
        ]
        summary = band.summarize_band(records)
        self.assertEqual(list(summary), ["y2"])
        self.assertEqual(summary["y2"]["n"], 1)


class FormatBandTest(unittest.TestCase):
    def test_table_has_headers_and_rows(self) -> None:
        table = band.format_band(band.summarize_band([
            {"win": "y2", "ret": 4.0, "dd": -9.0},
            {"win": "y2", "ret": 6.0, "dd": -7.0},
        ]))
        lines = table.splitlines()
        self.assertTrue(lines[0].startswith("win"))
        self.assertIn("ret_sd", lines[0])
        self.assertIn("y2", lines[2])
        self.assertIn("+5.00", lines[2])


class CliTest(BandTestCase):
    def test_rejects_bad_numbers_before_running(self) -> None:
        for argv, needle in (
                (["--seeds", "-1"], "--seeds"),
                (["--cash", "0"], "--cash"),
                (["--top-n", "0"], "--top-n"),
                (["--max-stocks", "0"], "--max-stocks"),
        ):
            code, _, stderr = self._run(
                ["--codes-file", self.codes_path, "--out", self.out_path] + argv)
            self.assertEqual(code, 2, argv)
            self.assertIn(needle, stderr)

    def test_missing_or_empty_codes_file_is_rc2(self) -> None:
        code, _, stderr = self._run(["--codes-file",
                                     os.path.join(self.tmp, "nope.txt"),
                                     "--out", self.out_path])
        self.assertEqual(code, 2)
        self.assertIn("codes-file", stderr)

        empty = os.path.join(self.tmp, "empty.txt")
        open(empty, "w", encoding="utf-8").close()
        code, _, stderr = self._run(["--codes-file", empty, "--out", self.out_path])
        self.assertEqual(code, 2)
        self.assertIn("没有可用代码", stderr)

    def test_happy_path_writes_records_and_summary(self) -> None:
        with mock.patch.object(band, "BacktestEngine") as engine_cls:
            engine_cls.return_value.run.side_effect = [
                {"metrics": _metrics(10.0, -8.0)},
                {"metrics": _metrics(6.0, -10.0)},
                {"metrics": _metrics(2.0, -12.0)},
                {"metrics": _metrics(4.0, -9.0)},
            ]
            code, stdout, stderr = self._run([
                "--codes-file", self.codes_path,
                "--windows", "y2,y3",
                "--seeds", "1,4",
                "--risk-override", "intraday_stops=true",
                "--out", self.out_path,
            ])

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        records = self._records()
        self.assertEqual(len(records), 4)
        self.assertEqual([r["seed"] for r in records], [1, 4, 1, 4])
        self.assertTrue(all(r["mode"] == "off" for r in records))

        configs = [call.args[0] for call in engine_cls.call_args_list]
        self.assertEqual([c["selection_random_seed"] for c in configs], [1, 4, 1, 4])
        self.assertEqual([c["selection_rank"] for c in configs], ["random"] * 4)
        for config in configs:
            self.assertEqual(config["risk_overrides"]["intraday_stops"], True)
            self.assertEqual(config["risk_overrides"]["max_stocks"], 5)
            self.assertFalse(config["prefetch_write"])

        self.assertIn("ret_mean", stdout)
        self.assertIn("y3", stdout)

    def test_modes_on_reaches_engine_config(self) -> None:
        with mock.patch.object(band, "BacktestEngine") as engine_cls:
            engine_cls.return_value.run.return_value = {"metrics": _metrics()}
            code, _, _ = self._run([
                "--codes-file", self.codes_path, "--windows", "y2",
                "--seeds", "1", "--modes", "on",
                "--risk-override", "intraday_stops=true",
                "--out", self.out_path,
            ])
        self.assertEqual(code, 0)
        records = self._records()
        self.assertEqual(records[0]["mode"], "on")
        config = engine_cls.call_args_list[0].args[0]
        self.assertTrue(config["market_regime"])
        self.assertEqual(records[0]["seed"], 1)

    def test_log_file_records_start_and_finish(self) -> None:
        log_path = os.path.join(self.tmp, "band.log")
        with mock.patch.object(band, "BacktestEngine") as engine_cls:
            engine_cls.return_value.run.return_value = {"metrics": _metrics()}
            code, _, _ = self._run([
                "--codes-file", self.codes_path, "--windows", "y2",
                "--seeds", "1", "--out", self.out_path, "--log", log_path,
            ])
        self.assertEqual(code, 0)
        with open(log_path, encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("开始", text)
        self.assertIn("结束", text)


if __name__ == "__main__":
    unittest.main()
