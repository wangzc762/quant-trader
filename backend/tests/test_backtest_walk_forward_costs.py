"""`--track-costs`（每段「交了多少过路费」）的单元测试。

全部 stub：`BacktestEngine` 换成假引擎，**不连 Mongo、不读 K 线**。守四件事：

1. 配置口径：`segment_config(..., track_costs=...)` 只在参数非 None 时落键，
   `None` 时键完全不存在（默认产物形状与历史逐字节一致），显式值一律
   `bool(...)`；键追加在配置末尾，历史键序一位都不动。
2. 记录口径：**只看引擎返回的 `metrics["costs"]`** —— 存在且是 dict、`total`
   是真数字时，记录**末尾**追加 `cost`（元，两位小数）与 `cost_pct`（占该段
   初始资金的百分数，两位小数）；缺键 / 非 dict / `total` 是字符串、布尔、
   NaN、inf 时两个键**都不出现**（没有读数 ≠ 这段免费，绝不写 0 冒充）。
3. 失败段（只有 `label`/`error`）永远不带这两个键；`cash` 为 0 或非法时
   `cost` 照记、`cost_pct` 记 `null`（不知道占比 ≠ 不知道花了多少钱）。
4. CLI：`--track-costs on` 能把 `config["track_costs"] = True` 落到每段的引擎
   配置并跑完写盘，启动日志里有 `track_costs=on`；`off`（默认）完全不落键、
   记录里没有成本键；非法取值在碰输出文件之前就 rc 2。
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

from backend.scripts import backtest_walk_forward as wf

CODES = ["000001", "600519"]

SEGMENTS = [
    {"label": "2023-01-01_2023-04-01", "start": "2023-01-01", "end": "2023-04-01"},
    {"label": "2023-04-01_2023-07-01", "start": "2023-04-01", "end": "2023-07-01"},
]

#: 成功记录的 11 个历史键（顺序也是契约：成本键只能追加在它们后面）。
BASE_KEYS = ["label", "start", "end", "sec", "ret", "dd", "trades", "sharpe",
             "bars_missing", "lot_skips", "config_label"]


def _metrics(**extra) -> dict:
    """引擎读数：`build_record` 只认这几个键，够用即可。"""
    metrics = {"total_return": 10.0, "max_drawdown": -8.0,
               "sharpe": 0.8, "total_trades": 12}
    metrics.update(extra)
    return metrics


def _costs(commission: float = 8.0, stamp_duty: float = 160.0,
           total: float = 168.0) -> dict:
    """与引擎契约同形状的成本表：`{commission, stamp_duty, total}`。"""
    return {"commission": commission, "stamp_duty": stamp_duty,
            "total": total}


def _runner(*results):
    """假 runner：按顺序吐出给定结果（异常对象则抛出）。"""
    pending = list(results)

    def run(config, task_id):
        item = pending.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    return run


class CostRecordSegmentConfigTest(unittest.TestCase):
    """`segment_config(..., track_costs=...)`：落不落键、落什么值。"""

    def test_default_leaves_the_key_absent(self) -> None:
        """不给参数 = 不落键：引擎默认不记成本，配置形状与历史一致。"""
        config = wf.segment_config(CODES, "2023-01-01", "2023-04-01")
        self.assertNotIn("track_costs", config)

    def test_true_stores_boolean_true(self) -> None:
        config = wf.segment_config(CODES, "2023-01-01", "2023-04-01",
                                   track_costs=True)
        self.assertIs(config["track_costs"], True)

    def test_false_stores_boolean_false(self) -> None:
        """`False` 是显式落键（不是「没给」）：实验配置必须自证关掉了什么。"""
        config = wf.segment_config(CODES, "2023-01-01", "2023-04-01",
                                   track_costs=False)
        self.assertIn("track_costs", config)
        self.assertIs(config["track_costs"], False)

    def test_value_is_coerced_with_bool(self) -> None:
        """契约是 `bool(track_costs)`：1/0/"yes" 都按真值落成布尔。"""
        for raw, expected in ((1, True), (0, False), ("yes", True), ("", False)):
            config = wf.segment_config(CODES, "2023-01-01", "2023-04-01",
                                       track_costs=raw)
            self.assertIs(config["track_costs"], expected, raw)

    def test_key_lands_at_the_end_after_rotation(self) -> None:
        """新键追加在配置末尾：历史键序（含 rotation）一位都不动。"""
        config = wf.segment_config(CODES, "2023-01-01", "2023-04-01",
                                   rotation={"turnover_cap": 0.3},
                                   track_costs=True)
        self.assertEqual(list(config)[-2:], ["rotation", "track_costs"])


class CostRecordRunSegmentsTest(unittest.TestCase):
    """`run_segments(..., track_costs=...)` 的记录形状与 `cost_pct` 算法。"""

    def test_costs_are_appended_at_the_record_end(self) -> None:
        runner = _runner({"metrics": _metrics(costs=_costs())})
        records = wf.run_segments(CODES, SEGMENTS[:1], cash=5600,
                                  runner=runner, track_costs=True)
        record = records[0]
        self.assertEqual(record["cost"], 168.0)
        self.assertEqual(record["cost_pct"], 3.0)
        # 旧键一个不少、顺序不变，两个成本键追加在最后。
        self.assertEqual(list(record)[:len(BASE_KEYS)], BASE_KEYS)
        self.assertEqual(list(record)[-2:], ["cost", "cost_pct"])

    def test_default_run_has_no_cost_keys(self) -> None:
        """引擎没给 `metrics["costs"]`（默认 off 的真实形状）→ 两个键都不出现。"""
        runner = _runner({"metrics": _metrics()})
        records = wf.run_segments(CODES, SEGMENTS[:1], runner=runner)
        self.assertEqual(list(records[0]), BASE_KEYS)

    def test_cost_pct_is_cost_over_segment_cash(self) -> None:
        """`cost / cash * 100`：168 元 / 5600 元 = 3.0%（两位小数）。"""
        runner = _runner({"metrics": _metrics(costs=_costs(total=168.0))})
        records = wf.run_segments(CODES, SEGMENTS[:1], cash=5600,
                                  runner=runner)
        self.assertEqual(records[0]["cost_pct"], 3.0)

        runner = _runner({"metrics": _metrics(costs=_costs(total=168.0))})
        records = wf.run_segments(CODES, SEGMENTS[:1], cash=10000,
                                  runner=runner)
        self.assertEqual(records[0]["cost_pct"], 1.68)

    def test_cash_is_read_per_segment(self) -> None:
        """`cost_pct` 的分母是**本次调用**的 cash，不是写死的 5600。"""
        for cash, expected in ((2800, 2.0), (11200, 0.5)):
            runner = _runner({"metrics": _metrics(costs=_costs(total=56.0))},
                             {"metrics": _metrics(costs=_costs(total=56.0))})
            records = wf.run_segments(CODES, SEGMENTS, cash=cash, runner=runner)
            self.assertEqual([record["cost_pct"] for record in records],
                             [expected, expected], cash)

    def test_cost_is_rounded_to_cents(self) -> None:
        """`cost` 四舍五入到分；`cost_pct` 用**已取整**的 cost 算。"""
        runner = _runner({"metrics": _metrics(costs=_costs(total=12.3456))})
        records = wf.run_segments(CODES, SEGMENTS[:1], cash=5600,
                                  runner=runner)
        self.assertEqual(records[0]["cost"], 12.35)
        self.assertEqual(records[0]["cost_pct"], round(12.35 / 5600 * 100, 2))

    def test_zero_cash_keeps_cost_but_nulls_pct(self) -> None:
        """资金为 0：除零没有意义 → `cost_pct` 记 null，`cost` 照记。"""
        runner = _runner({"metrics": _metrics(costs=_costs())})
        records = wf.run_segments(CODES, SEGMENTS[:1], cash=0, runner=runner)
        self.assertEqual(records[0]["cost"], 168.0)
        self.assertIsNone(records[0]["cost_pct"])
        self.assertIn('"cost_pct": null', json.dumps(records[0],
                                                    ensure_ascii=False))

    def test_invalid_cash_nulls_pct_only(self) -> None:
        """`run_segments` 的 cash 非法会在 `segment_config` 里先炸（`float(cash)`），
        所以「非法 cash」这条防线只在纯函数里可达 —— 直接钉 `_cost_reading`。"""
        reading = wf._cost_reading({"metrics": {"costs": _costs()}}, "abc")
        self.assertEqual(reading, {"cost": 168.0, "cost_pct": None})
        self.assertEqual(wf._cost_reading({"metrics": {"costs": _costs()}}, None),
                         {"cost": 168.0, "cost_pct": None})
        self.assertEqual(wf._cost_reading({"metrics": {"costs": _costs()}}, True),
                         {"cost": 168.0, "cost_pct": None})

    def test_dirty_costs_never_produce_keys(self) -> None:
        """脏值一个都不许「修」成读数：两键全缺，且不抛异常。"""
        dirty = [
            {"costs": {"commission": 1.0}},            # 缺 total
            {"costs": {"total": "168.0"}},             # 字符串数字
            {"costs": {"total": None}},
            {"costs": {"total": True}},                # bool 是 int 子类
            {"costs": {"total": float("nan")}},
            {"costs": {"total": float("inf")}},
            {"costs": {"total": -float("inf")}},
            {"costs": {"total": object()}},
            {"costs": [("total", 168.0)]},             # 不是 dict
            {"costs": None},
            {"costs": "168"},
            {},                                        # 连 metrics 都没有
        ]
        for payload in dirty:
            result = {"metrics": _metrics(**payload)} if "metrics" not in payload \
                else payload
            runner = _runner(result)
            records = wf.run_segments(CODES, SEGMENTS[:1], cash=5600,
                                      runner=runner)
            record = records[0]
            self.assertNotIn("cost", record, payload)
            self.assertNotIn("cost_pct", record, payload)

    def test_engine_costs_are_read_even_when_flag_is_off(self) -> None:
        """读数只看引擎返回值，不按开关二次判断（脚本与引擎只有一套口径）。"""
        runner = _runner({"metrics": _metrics(costs=_costs())})
        records = wf.run_segments(CODES, SEGMENTS[:1], cash=5600,
                                  runner=runner, track_costs=False)
        self.assertEqual(records[0]["cost"], 168.0)

    def test_failed_segment_has_no_cost_keys(self) -> None:
        """失败段只有 label/error：没有读数就不许有成本键。"""
        runner = _runner(RuntimeError("boom"))
        records = wf.run_segments(CODES, SEGMENTS[:1], cash=5600,
                                  runner=runner, track_costs=True)
        self.assertEqual(set(records[0]), {"label", "error"})

    def test_track_costs_reaches_the_engine_config(self) -> None:
        """透传：`track_costs=True` → 每段 config 带 True；默认 → 不带键。"""
        seen = []

        def runner(config, task_id):
            seen.append(config)
            return {"metrics": _metrics()}

        wf.run_segments(CODES, SEGMENTS, runner=runner, track_costs=True)
        self.assertEqual([config["track_costs"] for config in seen], [True, True])

        seen.clear()
        wf.run_segments(CODES, SEGMENTS, runner=runner)
        self.assertTrue(all("track_costs" not in config for config in seen))

    def test_cost_reading_helper_is_strict(self) -> None:
        """直接钉纯函数：非 dict 输入、非数字 total 一律 None。"""
        self.assertEqual(wf._cost_reading({"metrics": {"costs": _costs()}}, 5600),
                         {"cost": 168.0, "cost_pct": 3.0})
        self.assertIsNone(wf._cost_reading(None, 5600))
        self.assertIsNone(wf._cost_reading({"metrics": None}, 5600))
        self.assertIsNone(wf._cost_reading({"metrics": {"costs": {"total": "1"}}},
                                          5600))
        self.assertEqual(wf._cost_reading({"metrics": {"costs": {"total": 1}}},
                                          5600),
                         {"cost": 1.0, "cost_pct": 0.02})
        # 极端比值溢出成 inf 时 pct 记 None：JSON 里不许出现 Infinity。
        self.assertEqual(
            wf._cost_reading({"metrics": {"costs": {"total": 1e308}}}, 1e-300),
            {"cost": 1e308, "cost_pct": None})


class CostRecordCliTest(unittest.TestCase):
    """`main([...])` 端到端（引擎 stub 按契约行事，不碰 Mongo）。

    假引擎忠实模拟引擎侧契约：只有 `config["track_costs"]` 为真时才往
    `metrics` 里挂 `costs` —— 默认 off 的真实产物因此一定没有成本键。
    """

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="wf-costs-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.codes_path = os.path.join(self.tmp, "codes.txt")
        with open(self.codes_path, "w", encoding="utf-8") as handle:
            handle.write("000001\n600519\n")
        self.out_path = os.path.join(self.tmp, "wf.jsonl")
        self.log_path = os.path.join(self.tmp, "wf.log")

    def _run(self, *extra: str, totals=(168.0, 56.0)):
        """跑两段；假引擎在 config 带 track_costs 时返回对应成本。

        引擎构造点是 `BacktestEngine(config)`、`run(task_id)` 只收一个参数，
        所以 config 从构造调用里取（`engine.call_args_list`），与真实接线一致。
        """
        stdout, stderr = io.StringIO(), io.StringIO()

        def fake_run(task_id):
            config = engine.call_args_list[-1].args[0]
            metrics = _metrics()
            if config.get("track_costs"):
                index = len(engine.return_value.run.call_args_list) - 1
                metrics["costs"] = _costs(total=totals[index])
            return {"metrics": metrics}

        with mock.patch.object(wf, "BacktestEngine") as engine, \
                mock.patch.object(wf.time, "perf_counter", return_value=0.0), \
                contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            engine.return_value.run.side_effect = fake_run
            rc = wf.main([
                "--codes-file", self.codes_path, "--out", self.out_path,
                "--log", self.log_path, "--start", "2023-01-01",
                "--end", "2023-07-01", "--segment-months", "3",
                "--step-months", "3", *extra])
            seen = [call.args[0] for call in engine.call_args_list]
        return rc, stdout.getvalue(), stderr.getvalue(), seen

    def _records(self) -> list[dict]:
        with open(self.out_path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def _log(self) -> str:
        with open(self.log_path, encoding="utf-8") as handle:
            return handle.read()

    def test_default_is_off_and_writes_no_cost_keys(self) -> None:
        parser = wf._build_parser()
        self.assertEqual(wf.DEFAULT_TRACK_COSTS, "off")
        self.assertEqual(parser.get_default("track_costs"), "off")

        rc, stdout, stderr, seen = self._run()
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, "")
        records = self._records()
        self.assertEqual(len(records), 2)
        for record in records:
            self.assertNotIn("cost", record)
            self.assertNotIn("cost_pct", record)
            self.assertEqual(list(record), BASE_KEYS)
        # 默认路径连引擎配置都不该多出这个键。
        self.assertTrue(all("track_costs" not in config for config in seen))
        self.assertNotIn('"cost"', stdout)
        # 启动日志里明确写着 off（与 score_cache=... 同一行的同一格式）。
        first_line = self._log().splitlines()[0]
        self.assertIn("score_cache=", first_line)
        self.assertIn("track_costs=off", first_line)

    def test_explicit_off_matches_the_default(self) -> None:
        rc, stdout, stderr, seen = self._run("--track-costs", "off")
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, "")
        for record in self._records():
            self.assertNotIn("cost", record)
        self.assertTrue(all("track_costs" not in config for config in seen))
        self.assertIn("track_costs=off", self._log().splitlines()[0])

    def test_on_flag_reaches_engine_and_records(self) -> None:
        rc, stdout, stderr, seen = self._run("--track-costs", "on")
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, "")
        # 每段引擎配置都显式带 True（不是「缺键靠默认」）。
        self.assertEqual([config["track_costs"] for config in seen], [True, True])
        records = self._records()
        self.assertEqual([record["cost"] for record in records], [168.0, 56.0])
        self.assertEqual([record["cost_pct"] for record in records], [3.0, 1.0])
        for record in records:
            self.assertEqual(list(record)[-2:], ["cost", "cost_pct"])
        self.assertIn('"cost": 168.0', stdout)
        self.assertIn("track_costs=on", self._log().splitlines()[0])
        # 文件里确实是追加后的形状，不只是内存里的。
        with open(self.out_path, encoding="utf-8") as handle:
            first = json.loads(handle.readline())
        self.assertEqual((first["cost"], first["cost_pct"]), (168.0, 3.0))

    def test_garbage_value_is_rc2_before_touching_output(self) -> None:
        rc, _, stderr, seen = self._run("--track-costs", "maybe")
        self.assertEqual(rc, 2)
        self.assertIn("--track-costs", stderr)
        self.assertIn("invalid choice", stderr)
        self.assertEqual(seen, [])
        self.assertFalse(os.path.exists(self.out_path))

    def test_help_lists_the_flag_without_crashing(self) -> None:
        """`--help` 里任何 `%` 都会被 argparse 当格式符 —— 帮助串只许出现 `%%`。"""
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = wf.main(["--help"])
        self.assertEqual(rc, 0)
        self.assertIn("--track-costs", stdout.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
