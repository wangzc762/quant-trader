"""`--score-cache-fingerprint` 的「可见性」契约（`--score-cache` 启动行）。

背景：评分缓存的命名空间决定命中哪些条目，而**同一段回测在默认命名空间与冷
命名空间下读数就不同**（实测 ret −3.99 vs −1.85）。也就是说跑批结果依赖缓存
状态，可命令行输出里以前一个字都看不出来。这个开关要保证：

1. 启动日志的 `score_cache=` 那一段**永远**回显本次用的是哪种指纹口径
   （`fingerprint=auto|off`），而且只追加、不动原有字段的顺序与文案；
2. `--score-cache on --score-cache-fingerprint off` 时 stderr 有且只有**一条**
   WARNING（「命中可能是旧数据算出的分数」），日志里有对应的一行；
3. `--score-cache off`（含默认不传）时指纹开关**没有意义**：忽略、不告警、
   日志仍按 `fingerprint=auto` 记（默认路径除了追加这一段，输出逐字节不变）；
4. 给了 `--score-cache-namespace` 时命名空间完全由调用方决定，不再告警；
5. 非法值在碰输出文件之前就 rc 2。

全部 stub `run_segments`：不跑回测、不构造引擎、不连 Mongo。断言只看
stdout / stderr / 日志 / `--out` JSONL 的可观测字符，不依赖 score_cache 内部
是否真的把指纹拼进了命名空间（那是它自己的测试）。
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

#: 两段窗口：3 个月一段、步长 3 个月 → label 可预期、不用 mock 时间。
WINDOW_ARGS = ["--start", "2023-01-01", "--end", "2023-07-01",
               "--segment-months", "3", "--step-months", "3"]

#: 成功记录的历史键（顺序也是契约：本开关只该动日志，不该动记录）。
BASE_KEYS = ["label", "start", "end", "sec", "ret", "dd", "trades", "sharpe",
             "bars_missing", "lot_skips", "config_label"]

WARNING_MARK = "warning："


def _record(label: str) -> dict:
    """与 `run_segments` 成功行同形状的一条记录（键序也照抄）。"""
    return {
        "label": label,
        "start": label.split("_")[0],
        "end": label.split("_")[1],
        "sec": 1.5,
        "ret": 2.0,
        "dd": -1.0,
        "trades": 3,
        "sharpe": 0.5,
        "bars_missing": 0,
        "lot_skips": 0,
        "config_label": "score|max_stocks=5",
    }


class WalkCacheLineCliTest(unittest.TestCase):
    """`main([...])` 端到端：跑批主体整个换掉，只观察命令行可观测的那几行。"""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="wf-cache-line-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.codes_path = os.path.join(self.tmp, "codes.txt")
        with open(self.codes_path, "w", encoding="utf-8") as handle:
            handle.write("000001\n600519\n")
        self.out_path = os.path.join(self.tmp, "wf.jsonl")
        self.log_path = os.path.join(self.tmp, "wf.log")

    # ------------------------------------------------------------- 跑批脚手架
    def _run(self, *extra: str):
        """跑一次 `main`，返回 `(rc, stdout, stderr, run_segments 收到的 kwargs)`。"""
        stdout, stderr = io.StringIO(), io.StringIO()
        seen: dict = {}

        def fake_run_segments(codes, segments, **kwargs):
            seen["codes"] = list(codes)
            seen["segments"] = [dict(segment) for segment in segments]
            seen.update(kwargs)
            records = [_record(segment["label"]) for segment in segments]
            # 真 `run_segments` 是逐段回调 `on_record` 的（`--out`/日志就靠它），
            # stub 也照办，否则「产物形状不变」这类断言会看着空文件通过。
            on_record = kwargs.get("on_record")
            for record in records:
                if on_record is not None:
                    on_record(record)
            return records

        with mock.patch.object(wf, "run_segments",
                               side_effect=fake_run_segments), \
                contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            rc = wf.main(["--codes-file", self.codes_path,
                          "--out", self.out_path, "--log", self.log_path,
                          *WINDOW_ARGS, *extra])
        return rc, stdout.getvalue(), stderr.getvalue(), seen

    # ------------------------------------------------------------------ 读产物
    def _log_text(self) -> str:
        with open(self.log_path, encoding="utf-8") as handle:
            return handle.read()

    def _start_line(self) -> str:
        """启动日志第一行：`<时间戳> 开始 ...`（时间戳本身不参与断言）。"""
        first = self._log_text().splitlines()[0]
        stamp, _, payload = first.partition(" ")
        self.assertRegex(stamp, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")
        self.assertTrue(payload.startswith("开始 "), first)
        return payload

    def _out_rows(self) -> list[dict]:
        with open(self.out_path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    @staticmethod
    def _warning_lines(text: str) -> list[str]:
        """stderr 的告警行（无时间戳，`warning：` 打头）。"""
        return [line for line in text.splitlines()
                if line.startswith(WARNING_MARK)]

    @staticmethod
    def _log_warning_lines(text: str) -> list[str]:
        """日志里的告警行（`_write_log` 会加时间戳，所以只按包含判断）。"""
        return [line for line in text.splitlines()
                if WARNING_MARK in line]

    # ------------------------------------------------------------- 三条主路径
    def test_cache_off_with_fingerprint_off_is_ignored_silently(self) -> None:
        """缓存没开：指纹开关无所谓 —— 不告警，日志也只按 auto 记。"""
        rc, _, stderr, seen = self._run("--score-cache", "off",
                                        "--score-cache-fingerprint", "off")
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(self._log_warning_lines(self._log_text()), [])
        start = self._start_line()
        self.assertIn("fingerprint=auto", start)
        self.assertNotIn("fingerprint=off", start)
        # 缓存确实没开（run_segments 收到 False），指纹开关因此没有可说的。
        self.assertIs(seen["score_cache"], False)
        self.assertNotIn("warning：已禁用缓存数据指纹",
                         self._log_text())

    def test_cache_on_auto_logs_auto_without_warning(self) -> None:
        rc, _, stderr, seen = self._run(
            "--score-cache", "on", "--score-cache-fingerprint", "auto")
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(self._log_warning_lines(self._log_text()), [])
        self.assertIn("fingerprint=auto", self._start_line())
        self.assertIs(seen["score_cache"], True)
        # 命名空间没给 → 交给 score_cache 的 default_namespace()（透传 None）。
        self.assertIsNone(seen["score_cache_namespace"])

    def test_cache_on_off_logs_off_and_warns_exactly_once(self) -> None:
        rc, _, stderr, seen = self._run(
            "--score-cache", "on", "--score-cache-fingerprint", "off")
        self.assertEqual(rc, 0)
        self.assertIs(seen["score_cache"], True)
        start = self._start_line()
        self.assertIn("fingerprint=off", start)
        # stderr：有且只有一条 WARNING，文案就是「命中可能是旧数据算出的分数」。
        warnings = self._warning_lines(stderr)
        self.assertEqual(len(warnings), 1, stderr)
        self.assertIn(wf.SCORE_CACHE_FINGERPRINT_WARNING, warnings[0])
        self.assertIn("旧数据算出的分数", warnings[0])
        # 日志里同样只落一条（写在 开始 行之后的告警块里，带时间戳）。
        log_warnings = self._log_warning_lines(self._log_text())
        self.assertEqual(len(log_warnings), 1, log_warnings)
        self.assertIn(wf.SCORE_CACHE_FINGERPRINT_WARNING, log_warnings[0])
        # 告警不改跑批主体：缓存照样开着、命名空间照样透传 None。
        self.assertIsNone(seen["score_cache_namespace"])

    # ------------------------------------------------------------------ 默认值
    def test_default_value_is_auto(self) -> None:
        """不传这个参数 = `auto`：解析器默认值、日志、产物三处都对得上。"""
        parser = wf._build_parser()
        self.assertEqual(wf.DEFAULT_SCORE_CACHE_FINGERPRINT, "auto")
        self.assertEqual(parser.get_default("score_cache_fingerprint"), "auto")

        rc, stdout, stderr, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, "")
        self.assertIn("fingerprint=auto", self._start_line())
        default_rows = self._out_rows()

        # 与显式 auto（缓存也开着）比：stdout 与 --out 的记录逐字节相同 ——
        # 追加的那一段只进日志文件，不进跑批读数。
        rc_auto, stdout_auto, stderr_auto, _ = self._run(
            "--score-cache", "on", "--score-cache-fingerprint", "auto")
        self.assertEqual(rc_auto, 0)
        self.assertEqual(stderr_auto, "")
        self.assertEqual(stdout, stdout_auto)
        self.assertEqual(default_rows, self._out_rows())

    def test_explicit_auto_and_default_differ_only_in_cache_fields(self) -> None:
        """`--score-cache on` 的 auto 跑法：除了 score_cache 字段，启动行不变。"""
        self._run("--score-cache", "on")
        on_line = self._start_line()
        self._run()
        default_line = self._start_line()
        self.assertIn("score_cache=on", on_line)
        self.assertIn("score_cache=default", default_line)
        self.assertIn("fingerprint=auto", on_line)
        self.assertIn("fingerprint=auto", default_line)
        self.assertEqual(
            on_line.replace("score_cache=on", "score_cache=default"),
            default_line)

    # --------------------------------------------------------------- 边界情形
    def test_explicit_namespace_suppresses_the_warning(self) -> None:
        """给了 --score-cache-namespace：命名空间你说了算，不再告警。"""
        rc, _, stderr, seen = self._run(
            "--score-cache-namespace", "daily_bars_frozen:w:bo1",
            "--score-cache-fingerprint", "off")
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(self._warning_lines(self._log_text()), [])
        self.assertIn("fingerprint=off", self._start_line())
        self.assertIn("score_cache_namespace=daily_bars_frozen:w:bo1",
                      self._start_line())
        # 命名空间透传、缓存被它隐含打开（与历史接线一致，本开关不动它）。
        self.assertEqual(seen["score_cache_namespace"], "daily_bars_frozen:w:bo1")
        self.assertIs(seen["score_cache"], True)

    def test_invalid_value_is_rc2_before_touching_output(self) -> None:
        rc, _, stderr, seen = self._run("--score-cache", "on",
                                        "--score-cache-fingerprint", "maybe")
        self.assertEqual(rc, 2)
        self.assertIn("--score-cache-fingerprint", stderr)
        self.assertIn("invalid choice", stderr)
        self.assertEqual(seen, {})
        self.assertFalse(os.path.exists(self.out_path))
        self.assertFalse(os.path.exists(self.log_path))

    def test_no_warning_when_validation_fails_before_the_run(self) -> None:
        """告警只在「真要开跑」时打：参数错的那次不该多一条缓存 warning。"""
        rc, _, stderr, _ = self._run("--score-cache", "on",
                                     "--score-cache-fingerprint", "off",
                                     "--segment-months", "0")
        self.assertEqual(rc, 2)
        self.assertNotIn("缓存数据指纹", stderr)
        self.assertIn("segment_months", stderr)

    def test_value_is_case_and_space_insensitive(self) -> None:
        """` OFF ` 与 `off` 是同一个开关（不会静默落回 auto）。"""
        parser = wf._build_parser()
        base = ["--codes-file", "codes.txt", "--out", "wf.jsonl"]
        self.assertEqual(
            parser.parse_args(base + ["--score-cache-fingerprint", " OFF "]
                              ).score_cache_fingerprint,
            "off")
        self.assertEqual(
            parser.parse_args(base + ["--score-cache-fingerprint", "Auto"]
                              ).score_cache_fingerprint,
            "auto")

        rc, _, stderr, _ = self._run("--score-cache", "on",
                                     "--score-cache-fingerprint", " OFF ")
        self.assertEqual(rc, 0)
        self.assertIn("fingerprint=off", self._start_line())
        self.assertEqual(len(self._warning_lines(stderr)), 1)

    # ------------------------------------------------------- 只追加、不改格式
    def test_start_line_only_appends_the_fingerprint_field(self) -> None:
        """新字段紧跟在 score_cache_namespace 后面，原有字段一字未动。"""
        self._run("--score-cache", "on", "--score-cache-fingerprint", "off")
        start = self._start_line()
        self.assertIn(
            "score_cache=on score_cache_namespace=- fingerprint=off "
            "track_costs=off ", start)
        # 顺序与文案未变：gate_backfill 仍在 score_cache 前面，track_costs 仍在
        # 后面；`fingerprint=` 在启动行里只出现一次（不重复回显）。
        self.assertIn("gate_backfill=off score_cache=on ", start)
        self.assertEqual(start.count("fingerprint="), 1)

    def test_out_lines_and_records_keep_their_shape(self) -> None:
        """`--out` 的 JSONL 一行一段、键序与历史一致，且没有指纹键。"""
        rc, stdout, _, _ = self._run("--score-cache", "on",
                                     "--score-cache-fingerprint", "off")
        self.assertEqual(rc, 0)
        rows = self._out_rows()
        self.assertEqual([row["label"] for row in rows],
                         ["2023-01-01_2023-04-01", "2023-04-01_2023-07-01"])
        for row in rows:
            self.assertEqual(list(row), BASE_KEYS)
            self.assertNotIn("fingerprint", row)
        stdout_rows = [json.loads(line) for line in stdout.splitlines()
                       if line.startswith("{")]
        self.assertEqual(stdout_rows, rows)

    def test_help_lists_the_flag_without_crashing(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = wf.main(["--help"])
        self.assertEqual(rc, 0)
        text = stdout.getvalue()
        self.assertIn("--score-cache-fingerprint", text)
        self.assertIn("{auto,off}", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
