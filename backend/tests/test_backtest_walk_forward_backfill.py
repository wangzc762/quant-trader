"""`--gate-backfill`（每段「闸门回补了几个」）的单元测试。

全部 stub：`BacktestEngine` 换成假引擎，**不连 Mongo、不读 K 线**；本仓库的
引擎侧 `metrics["gate_backfill"]` 字段此刻可能还没落地，所以这里一律按
任务书里写死的契约造假读数，绝不依赖引擎真的实现了它。守五件事：

1. `_backfilled` 是纯函数、口径极窄：`metrics["gate_backfill"]["added"]` 必须是
   真的 `int`（bool 不算）、非负；缺键 / 非 dict / 字符串 / 浮点 / NaN / 负数
   一律 `None`。**0 是合法读数**（开关生效但没东西可回补）。
2. 配置口径：`segment_config(..., gate_backfill=...)` 只在参数非 None 时落键，
   `None` 时键完全不存在（默认产物形状与历史逐字节一致）；键追加在配置末尾。
3. 记录口径：合法读数追加在记录**最末尾**（`bars_missing`/`cost`/`cost_pct`
   之后），脏读数与失败段一个键都不落 —— 没有读数 ≠ 回补了 0 个。
4. CLI：`--gate-backfill on` 把 `True` 落到每段引擎配置、记录里出现 `backfilled`、
   启动日志写 `gate_backfill=on`；默认与显式 `off` 都**完全**不落键、记录里没有
   `backfilled`，日志写 `gate_backfill=off`；取值大小写/空白归一，非法值在碰输出
   文件之前就 rc 2。
5. `off` 与 `on` 两次跑出来的记录，去掉 `backfilled` 后其余键逐个相同；配置去掉
   `gate_backfill` 后也逐个相同 —— 开关只动该动的地方。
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

#: 成功记录的 11 个历史键（顺序也是契约：`backfilled` 只能追加在它们后面）。
BASE_KEYS = ["label", "start", "end", "sec", "ret", "dd", "trades", "sharpe",
             "bars_missing", "lot_skips", "config_label"]


def _metrics(**extra) -> dict:
    """引擎读数：`build_record` 只认这几个键，够用即可。"""
    metrics = {"total_return": 10.0, "max_drawdown": -8.0,
               "sharpe": 0.8, "total_trades": 12}
    metrics.update(extra)
    return metrics


def _backfill(added=2, **extra) -> dict:
    """与任务书契约同形状的回补表：`enabled/requested_slots/added/...`。"""
    info = {"enabled": True, "requested_slots": 4, "added": added,
            "skipped_quota": 1, "skipped_unaffordable": 1}
    info.update(extra)
    return info


def _runner(*results):
    """假 runner：按顺序吐出给定结果（异常对象则抛出）。"""
    pending = list(results)

    def run(config, task_id):
        item = pending.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    return run


class WalkForwardBackfillReadingTest(unittest.TestCase):
    """`_backfilled(result)`：只认真的非负 int，其余一律 None。"""

    def test_normal_value_is_returned(self) -> None:
        for added in (0, 1, 2, 42, 10 ** 9):
            self.assertEqual(
                wf._backfilled({"metrics": _metrics(gate_backfill=_backfill(added))}),
                added, added)

    def test_zero_is_a_real_reading_not_an_absence(self) -> None:
        """开关开着、但没有候选可回补 → `0`；调用点必须用 `is not None` 判。"""
        reading = wf._backfilled(
            {"metrics": _metrics(gate_backfill=_backfill(added=0))})
        self.assertEqual(reading, 0)
        self.assertIsNotNone(reading)

    def test_missing_metrics_or_keys_return_none(self) -> None:
        for result in (None, [], "x", {}, {"metrics": None},
                       {"metrics": []}, {"metrics": {}},
                       {"metrics": {"gate_backfill": None}},
                       {"metrics": {"gate_backfill": []}},
                       {"metrics": {"gate_backfill": {}}},
                       {"metrics": {"gate_backfill": {"enabled": True}}}):
            self.assertIsNone(wf._backfilled(result), result)

    def test_bool_is_rejected(self) -> None:
        """`True` 是 int 子类，但它不等于「回补 1 个」。"""
        for added in (True, False):
            self.assertIsNone(
                wf._backfilled({"metrics": _metrics(
                    gate_backfill=_backfill(added=added))}), added)

    def test_non_int_values_are_rejected(self) -> None:
        for added in ("3", "0", 3.0, 0.5, float("nan"), float("inf"), None,
                      [3], {"value": 3}, object()):
            self.assertIsNone(
                wf._backfilled({"metrics": _metrics(
                    gate_backfill=_backfill(added=added))}), added)

    def test_negative_is_rejected(self) -> None:
        for added in (-1, -10):
            self.assertIsNone(
                wf._backfilled({"metrics": _metrics(
                    gate_backfill=_backfill(added=added))}), added)

    def test_extra_keys_do_not_matter(self) -> None:
        info = _backfill(added=7, unknown_field="whatever")
        self.assertEqual(
            wf._backfilled({"metrics": _metrics(gate_backfill=info)}), 7)

    def test_result_is_not_mutated(self) -> None:
        result = {"metrics": _metrics(gate_backfill=_backfill(added=2))}
        snapshot = json.dumps(result, sort_keys=True)
        self.assertEqual(wf._backfilled(result), 2)
        self.assertEqual(json.dumps(result, sort_keys=True), snapshot)


class WalkForwardBackfillSegmentConfigTest(unittest.TestCase):
    """`segment_config(..., gate_backfill=...)`：落不落键、落什么值。"""

    def test_default_leaves_the_key_absent(self) -> None:
        """不给参数 = 不落键：引擎默认关闭，配置形状与历史一致。"""
        config = wf.segment_config(CODES, "2023-01-01", "2023-04-01")
        self.assertNotIn("gate_backfill", config)

    def test_true_stores_boolean_true(self) -> None:
        config = wf.segment_config(CODES, "2023-01-01", "2023-04-01",
                                   gate_backfill=True)
        self.assertIs(config["gate_backfill"], True)

    def test_false_stores_boolean_false(self) -> None:
        """`False` 是显式落键（不是「没给」）：实验配置必须自证关掉了什么。"""
        config = wf.segment_config(CODES, "2023-01-01", "2023-04-01",
                                   gate_backfill=False)
        self.assertIn("gate_backfill", config)
        self.assertIs(config["gate_backfill"], False)

    def test_value_is_coerced_with_bool(self) -> None:
        """契约是 `bool(gate_backfill)`：1/0/"yes" 都按真值落成布尔。"""
        for raw, expected in ((1, True), (0, False), ("yes", True), ("", False)):
            config = wf.segment_config(CODES, "2023-01-01", "2023-04-01",
                                       gate_backfill=raw)
            self.assertIs(config["gate_backfill"], expected, raw)

    def test_key_lands_at_the_end_after_track_costs(self) -> None:
        """新键追加在配置末尾（`rotation`/`track_costs` 之后），历史键序不动。"""
        config = wf.segment_config(CODES, "2023-01-01", "2023-04-01",
                                   rotation={"turnover_cap": 0.3},
                                   track_costs=True, gate_backfill=True)
        self.assertEqual(list(config)[-3:],
                         ["rotation", "track_costs", "gate_backfill"])


class WalkForwardBackfillRecordTest(unittest.TestCase):
    """`run_segments(..., gate_backfill=...)` 的记录形状。"""

    def test_reading_is_appended_at_the_record_end(self) -> None:
        runner = _runner({"metrics": _metrics(
            gate_backfill=_backfill(added=2),
            costs={"commission": 8.0, "stamp_duty": 160.0, "total": 168.0})})
        records = wf.run_segments(CODES, SEGMENTS[:1], cash=5600,
                                  runner=runner, track_costs=True,
                                  gate_backfill=True)
        record = records[0]
        self.assertEqual(record["backfilled"], 2)
        # 旧键一个不少、顺序不变；成本键先加，回补读数排在它们后面。
        self.assertEqual(list(record)[:len(BASE_KEYS)], BASE_KEYS)
        self.assertEqual(list(record)[-3:],
                         ["cost", "cost_pct", "backfilled"])

    def test_default_run_has_no_backfilled_key(self) -> None:
        """引擎没给 `metrics["gate_backfill"]`（默认 off 的真实形状）→ 不落键。"""
        runner = _runner({"metrics": _metrics()})
        records = wf.run_segments(CODES, SEGMENTS[:1], runner=runner)
        self.assertEqual(list(records[0]), BASE_KEYS)

    def test_added_zero_is_recorded_as_zero(self) -> None:
        """`added=0` 是读数不是缺省：照记 0，不能变成「没有这个键」。"""
        runner = _runner({"metrics": _metrics(
            gate_backfill=_backfill(added=0))})
        records = wf.run_segments(CODES, SEGMENTS[:1], runner=runner,
                                  gate_backfill=True)
        self.assertIn("backfilled", records[0])
        self.assertEqual(records[0]["backfilled"], 0)
        self.assertIn('"backfilled": 0', json.dumps(records[0],
                                                    ensure_ascii=False))

    def test_dirty_readings_never_produce_the_key(self) -> None:
        """脏值一个都不许「修」成读数：键不落，且不抛异常。"""
        dirty = [
            {"gate_backfill": {"added": "2"}},          # 字符串数字
            {"gate_backfill": {"added": 2.0}},          # 浮点
            {"gate_backfill": {"added": True}},         # bool 是 int 子类
            {"gate_backfill": {"added": -1}},           # 负数
            {"gate_backfill": {"added": float("nan")}},
            {"gate_backfill": {"enabled": True}},       # 缺 added
            {"gate_backfill": {"added": None}},
            {"gate_backfill": "2"},
            {"gate_backfill": None},
            {},
        ]
        for payload in dirty:
            runner = _runner({"metrics": _metrics(**payload)})
            records = wf.run_segments(CODES, SEGMENTS[:1], runner=runner,
                                      gate_backfill=True)
            self.assertNotIn("backfilled", records[0], payload)

    def test_engine_reading_is_read_even_when_flag_is_off(self) -> None:
        """读数只看引擎返回值，不按开关二次判断（脚本与引擎只有一套口径）。"""
        runner = _runner({"metrics": _metrics(
            gate_backfill=_backfill(added=3))})
        records = wf.run_segments(CODES, SEGMENTS[:1], runner=runner,
                                  gate_backfill=False)
        self.assertEqual(records[0]["backfilled"], 3)

    def test_gate_backfill_reaches_the_engine_config(self) -> None:
        """透传：True → 每段 config 带 True；None → 一段都不带这个键。"""
        seen = []

        def runner(config, task_id):
            seen.append(config)
            return {"metrics": _metrics()}

        wf.run_segments(CODES, SEGMENTS, runner=runner, gate_backfill=True)
        self.assertEqual([config["gate_backfill"] for config in seen],
                         [True, True])

        seen.clear()
        wf.run_segments(CODES, SEGMENTS, runner=runner)
        self.assertTrue(all("gate_backfill" not in config for config in seen))

    def test_failed_segment_has_no_backfilled_key(self) -> None:
        """失败段只有 label/error：没有读数就不许挂回补键。"""
        runner = _runner(RuntimeError("boom"))
        records = wf.run_segments(CODES, SEGMENTS[:1], runner=runner,
                                  gate_backfill=True)
        self.assertEqual(set(records[0]), {"label", "error"})


class WalkForwardBackfillCliTest(unittest.TestCase):
    """`main([...])` 端到端（引擎 stub 按契约行事，不碰 Mongo）。

    假引擎忠实模拟引擎侧契约：只有 `config["gate_backfill"]` 为真时才往
    `metrics` 里挂 `gate_backfill` —— 默认 off 的真实产物因此一定没有回补键。
    """

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="wf-backfill-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.codes_path = os.path.join(self.tmp, "codes.txt")
        with open(self.codes_path, "w", encoding="utf-8") as handle:
            handle.write("000001\n600519\n")
        self.out_path = os.path.join(self.tmp, "wf.jsonl")
        self.log_path = os.path.join(self.tmp, "wf.log")

    def _run(self, *extra: str, added=(2, 0)):
        """跑两段；假引擎在 config 带 gate_backfill 时返回对应回补读数。

        引擎构造点是 `BacktestEngine(config)`、`run(task_id)` 只收一个参数，
        所以 config 从构造调用里取（`engine.call_args_list`），与真实接线一致。
        """
        stdout, stderr = io.StringIO(), io.StringIO()

        def fake_run(task_id):
            config = engine.call_args_list[-1].args[0]
            metrics = _metrics()
            if config.get("gate_backfill"):
                index = len(engine.return_value.run.call_args_list) - 1
                metrics["gate_backfill"] = _backfill(added=added[index])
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

    def test_default_is_off_and_writes_no_backfilled_key(self) -> None:
        parser = wf._build_parser()
        self.assertEqual(wf.DEFAULT_GATE_BACKFILL, "off")
        self.assertEqual(parser.get_default("gate_backfill"), "off")

        rc, stdout, stderr, seen = self._run()
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, "")
        records = self._records()
        self.assertEqual(len(records), 2)
        for record in records:
            self.assertNotIn("backfilled", record)
            self.assertEqual(list(record), BASE_KEYS)
        # 默认路径连引擎配置都不该多出这个键。
        self.assertTrue(all("gate_backfill" not in config for config in seen))
        self.assertNotIn('"backfilled"', stdout)
        # 启动日志里明确写着 off，且紧跟在 regime_position_scale 后面。
        first_line = self._log().splitlines()[0]
        self.assertIn("regime_position_scale=", first_line)
        self.assertTrue(
            first_line.split("regime_position_scale=", 1)[1].startswith(
                "default gate_backfill=off "), first_line)

    def test_explicit_off_matches_the_default(self) -> None:
        rc, stdout, stderr, seen = self._run("--gate-backfill", "off")
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, "")
        for record in self._records():
            self.assertNotIn("backfilled", record)
        self.assertTrue(all("gate_backfill" not in config for config in seen))
        self.assertIn("gate_backfill=off", self._log().splitlines()[0])
        self.assertNotIn('"backfilled"', stdout)

    def test_on_flag_reaches_engine_and_records(self) -> None:
        rc, stdout, stderr, seen = self._run("--gate-backfill", "on")
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, "")
        # 每段引擎配置都显式带 True（不是「缺键靠引擎默认」）。
        self.assertEqual([config["gate_backfill"] for config in seen],
                         [True, True])
        records = self._records()
        self.assertEqual([record["backfilled"] for record in records], [2, 0])
        for record in records:
            self.assertEqual(list(record)[:len(BASE_KEYS)], BASE_KEYS)
            self.assertEqual(list(record)[-1], "backfilled")
        self.assertIn('"backfilled": 2', stdout)
        self.assertIn("gate_backfill=on", self._log().splitlines()[0])
        # 文件里确实是追加后的形状，不只是内存里的。
        with open(self.out_path, encoding="utf-8") as handle:
            first = json.loads(handle.readline())
        self.assertEqual(first["backfilled"], 2)

    def test_on_differs_from_off_only_in_gate_backfill(self) -> None:
        """同一批输入：on 只是多落了键，其余读数与记录内容逐个相同。"""
        rc_off, stdout_off, _, configs_off = self._run()
        self.assertEqual(rc_off, 0)
        records_off = self._records()

        rc_on, stdout_on, _, configs_on = self._run("--gate-backfill", "on")
        self.assertEqual(rc_on, 0)
        records_on = self._records()

        # 0) stdout 里逐段回显的 JSON 记录：off 没有 `backfilled`，on 有；把
        #    `backfilled` 去掉之后两份记录逐个相同（开关不是读数，别的不许变）。
        off_rows = [json.loads(line) for line in stdout_off.splitlines()
                    if line.startswith("{")]
        on_rows = [json.loads(line) for line in stdout_on.splitlines()
                   if line.startswith("{")]
        self.assertEqual(len(off_rows), 2)
        self.assertEqual(len(on_rows), 2)
        self.assertTrue(all("backfilled" not in row for row in off_rows))
        self.assertEqual([row["backfilled"] for row in on_rows], [2, 0])
        self.assertEqual(
            off_rows,
            [{key: value for key, value in row.items() if key != "backfilled"}
             for row in on_rows])

        # 1) 配置：off 没有这个键；on 是 True。去掉它之后两份配置完全一致。
        self.assertTrue(all("gate_backfill" not in config for config in configs_off))
        self.assertEqual([config["gate_backfill"] for config in configs_on],
                         [True, True])
        stripped_on = [{key: value for key, value in config.items()
                        if key != "gate_backfill"} for config in configs_on]
        self.assertEqual(configs_off, stripped_on)
        self.assertEqual(list(configs_off[0]),
                         list(stripped_on[0]))
        self.assertEqual(list(configs_on[0])[-1], "gate_backfill")

        # 2) 记录：只有 on 的那两次多出 `backfilled`；去掉它之后逐键相同。
        self.assertTrue(all("backfilled" not in record
                            for record in records_off))
        self.assertEqual([record["backfilled"] for record in records_on], [2, 0])
        stripped_records = [{key: value for key, value in record.items()
                             if key != "backfilled"} for record in records_on]
        self.assertEqual(records_off, stripped_records)

    def test_value_is_case_and_space_insensitive(self) -> None:
        """` ON ` / `Off` 是同一个开关（不会静默落回默认值）。"""
        parser = wf._build_parser()
        required = ["--codes-file", "codes.txt", "--out", "wf.jsonl"]
        self.assertEqual(
            parser.parse_args(required + ["--gate-backfill", " ON "]).gate_backfill,
            "on")
        self.assertEqual(
            parser.parse_args(required + ["--gate-backfill", "Off"]).gate_backfill,
            "off")

        rc, _, stderr, seen = self._run("--gate-backfill", " ON ")
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, "")
        self.assertEqual([config["gate_backfill"] for config in seen],
                         [True, True])
        self.assertIn("gate_backfill=on", self._log().splitlines()[0])

    def test_garbage_value_is_rc2_before_touching_output(self) -> None:
        rc, _, stderr, seen = self._run("--gate-backfill", "maybe")
        self.assertEqual(rc, 2)
        self.assertIn("--gate-backfill", stderr)
        self.assertIn("invalid choice", stderr)
        self.assertEqual(seen, [])
        self.assertFalse(os.path.exists(self.out_path))

    def test_help_lists_the_flag_without_crashing(self) -> None:
        """`--help` 里任何 `%` 都会被 argparse 当格式符 —— 帮助串只许出现 `%%`。"""
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = wf.main(["--help"])
        self.assertEqual(rc, 0)
        self.assertIn("--gate-backfill", stdout.getvalue())
        self.assertIn("{on,off}", stdout.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
