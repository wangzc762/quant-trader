# -*- coding: utf-8 -*-
"""``clock_shift_check --pattern`` 多 glob 支持的契约测试。

被测能力：``--pattern "a.py,b.py"`` 时**每个偏移下每个 pattern 各起一个子进程**
（N 个 pattern × M 个偏移），结果合成一条记录；单个 pattern 必须与改动前
逐字节一致。这里守五层：

1. **解析**：逗号分隔、去首尾空白、去重保序；整串为空 / 只有逗号空白 → rc=2；
2. **进程数**：N×M 次 ``subprocess.run``，一次都不能合并（合并会丢掉按 pattern
   的 ``ran`` 与 ``broken``，也就分不清是哪个 glob 红了）；
3. **合成**：``ran`` / ``skipped`` 求和、``broken`` 去重、``patterns`` 键序；
4. **渲染**：单 pattern 的文本/JSON 形状不变；多 pattern 打合计行 + 缩进明细，
   每行宽 ≤100 显示列（CJK 算 2）；
5. **退出码**：任一 pattern 有 broken → 3；有 pattern 没跑成 → 1（优先）；参数
   不合法 → 2 且一个子进程都不起。

除最后一条真起子进程的冒烟用例外，全部 mock 掉 ``subprocess.run`` / ``run_offset``
—— 真跑全量要几分钟，且这里断言的是「怎么起进程」，不该靠真跑。

类名统一 ``ClockShiftPatterns`` 前缀：``backend/tests/test_suite_integrity.py``
要求 TestCase 类名全仓库唯一。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from unittest import mock

from backend.scripts import clock_shift_check

#: 冒烟用例写进临时目录的两个模块：只有 ``test_alpha.py`` 会被 ``--pattern`` 选中。
_SMOKE_ALPHA = '''\
import unittest


class SmokeAlphaTest(unittest.TestCase):
    def test_runs(self):
        self.assertTrue(True)
'''

_SMOKE_BETA = '''\
import unittest


class SmokeBetaTest(unittest.TestCase):
    def test_should_not_run(self):
        self.fail("beta 没被 --pattern 选中，不该跑")
'''


def _completed(stdout="", stderr="", returncode=0) -> subprocess.CompletedProcess:
    """``subprocess.run`` 的返回替身（真类，省得 Mock 漏属性）。"""
    return subprocess.CompletedProcess(args=[], returncode=returncode,
                                       stdout=stdout, stderr=stderr)


def _result_line(offset=1, *, today="2026-11-25", ran=45, skipped=0,
                 broken=()) -> str:
    """子进程协议行（形状与 :data:`clock_shift_check.RESULT_PREFIX` 一致）。"""
    return clock_shift_check.RESULT_PREFIX + json.dumps(
        {"offset": offset, "today": today, "ran": ran,
         "skipped": skipped, "broken": list(broken)})


def _record(offset=1, *, today="2026-11-25", ran=45, skipped=0,
            broken=(), status=None, error=None) -> dict:
    """一条形状合法的偏移记录（与 :data:`clock_shift_check.RECORD_KEYS` 同构）。"""
    cases = list(broken)
    if status is None:
        status = (clock_shift_check.STATUS_FAILED if cases
                  else clock_shift_check.STATUS_OK)
    return {"offset": offset, "today": today, "ran": ran, "skipped": skipped,
            "status": status, "broken": cases, "error": error}


def _error_record(offset=1, *, message="子进程超时（7 秒）") -> dict:
    """一个「没跑成」的 record：今天的数量都不知道，全是 ``None``。"""
    return _record(offset, today=None, ran=None, skipped=None,
                   status=clock_shift_check.STATUS_ERROR, error=message)


def _fake_runner(table, calls):
    """假的 ``subprocess.run``：按 ``(offset, pattern)`` 查表返回结果行并记账。

    表值形如 ``(ran, skipped, broken)``。``command`` 的形状由
    :func:`clock_shift_check.run_offset` 决定：``[python, -c, bootstrap,
    offset, start_dir, pattern, top_level]``，所以 pattern 在索引 5。
    """
    def fake_run(command, **kwargs):
        offset, pattern = int(command[3]), command[5]
        calls.append((offset, pattern))
        ran, skipped, broken = table[(offset, pattern)]
        return _completed(stdout=_result_line(
            offset=offset, today=f"2026-11-{24 + offset}", ran=ran,
            skipped=skipped, broken=broken))
    return fake_run


def _width(text: str) -> int:
    """独立的显示宽度计算（CJK 算 2 列）：故意不复用被测模块的实现。"""
    return sum(2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
               for char in text)


@contextlib.contextmanager
def _captured():
    """接住 ``main`` 的 stdout / stderr（``print(file=sys.stderr)`` 也生效）。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        yield out, err


def _merge(patterns, records, offset=1):
    """打桩 ``run_offset`` 后真跑一遍 :func:`run_offset_patterns`。

    返回 ``(合成记录, runner)``；``runner.call_args_list`` 可以断言「每个
    pattern 各调用一次、顺序与书写顺序一致」。
    """
    with mock.patch.object(clock_shift_check, "run_offset",
                           side_effect=list(records)) as runner:
        merged = clock_shift_check.run_offset_patterns(offset, patterns)
    return merged, runner


class ClockShiftPatternsParseTest(unittest.TestCase):
    """``--pattern`` 的解析：逗号分隔、去空白、去重保序、空串 rc=2。"""

    def test_comma_separated_patterns_are_split(self):
        self.assertEqual(
            clock_shift_check.parse_patterns("test_a_*.py,test_b_*.py"),
            ["test_a_*.py", "test_b_*.py"])
        self.assertEqual(clock_shift_check.parse_patterns("a.py,b.py,c.py"),
                         ["a.py", "b.py", "c.py"])

    def test_whitespace_is_stripped_and_duplicates_dropped(self):
        # 去重保序：同一个 glob 跑两遍纯属浪费一遍全量时间
        self.assertEqual(
            clock_shift_check.parse_patterns(" a.py , b.py ,a.py, a.py "),
            ["a.py", "b.py"])

    def test_empty_items_between_commas_are_skipped(self):
        # 尾随逗号 / 连续逗号是手误，跳过后的语义正是用户想要的
        self.assertEqual(clock_shift_check.parse_patterns("a.py,,b.py,"),
                         ["a.py", "b.py"])

    def test_single_pattern_stays_single(self):
        self.assertEqual(clock_shift_check.parse_patterns("test_*.py"),
                         ["test_*.py"])
        # 默认值也得过一遍解析（被改坏时同样要 rc=2，而不是等起子进程才炸）
        self.assertEqual(
            clock_shift_check.parse_patterns(clock_shift_check.DEFAULT_PATTERN),
            [clock_shift_check.DEFAULT_PATTERN])

    def test_empty_pattern_text_raises_usage_error(self):
        for raw in (None, "", "   ", ",", " , ", ",,,", " , ,, "):
            with self.subTest(raw=raw):
                with self.assertRaises(
                        clock_shift_check.ClockShiftCheckUsageError):
                    clock_shift_check.parse_patterns(raw)
        with self.assertRaises(
                clock_shift_check.ClockShiftCheckUsageError) as ctx:
            clock_shift_check.parse_patterns("")
        self.assertIn("不能为空", str(ctx.exception))
        with self.assertRaises(
                clock_shift_check.ClockShiftCheckUsageError) as ctx:
            clock_shift_check.parse_patterns(" , ")
        self.assertIn("有效的 glob", str(ctx.exception))


class ClockShiftPatternsSpawnTest(unittest.TestCase):
    """进程数契约：N 个 pattern × M 个偏移 = N×M 次 ``subprocess.run``。"""

    def test_each_pattern_gets_its_own_subprocess(self):
        table = {}
        for offset, sizes in ((1, (45, 75, 30)), (2, (46, 76, 31))):
            for pattern, ran in zip(("test_a_*.py", "test_b_*.py",
                                     "test_c_*.py"), sizes):
                table[(offset, pattern)] = (ran, 0, [])
        calls = []
        with mock.patch("backend.scripts.clock_shift_check.subprocess.run",
                        side_effect=_fake_runner(table, calls)), \
                _captured() as (out, err):
            rc = clock_shift_check.main([
                "--offsets", "1,2",
                "--pattern", "test_a_*.py,test_b_*.py,test_c_*.py"])

        self.assertEqual(rc, 0)
        self.assertEqual(calls, [
            (1, "test_a_*.py"), (1, "test_b_*.py"), (1, "test_c_*.py"),
            (2, "test_a_*.py"), (2, "test_b_*.py"), (2, "test_c_*.py"),
        ])
        lines = out.getvalue().splitlines()
        self.assertEqual(
            lines[0],
            "偏移 +1 天（2026-11-25）：Ran 150 / OK，失败 0（3 个 pattern）")
        self.assertEqual(
            lines[4],
            "偏移 +2 天（2026-11-26）：Ran 153 / OK，失败 0（3 个 pattern）")
        self.assertEqual(sum(1 for line in lines if line.startswith("  - ")), 6)
        # 进度写 stderr；多 pattern 标数量，否则要等 N 倍时间像是挂死
        self.assertEqual(err.getvalue().splitlines(), [
            "偏移 +1 天：运行中…（3 个 pattern）",
            "偏移 +2 天：运行中…（3 个 pattern）",
        ])

    def test_single_pattern_keeps_one_subprocess_per_offset(self):
        table = {(1, "test_*.py"): (45, 0, []), (2, "test_*.py"): (46, 0, [])}
        calls = []
        with mock.patch("backend.scripts.clock_shift_check.subprocess.run",
                        side_effect=_fake_runner(table, calls)), \
                _captured() as (out, err):
            rc = clock_shift_check.main(["--offsets", "1,2"])

        self.assertEqual(rc, 0)
        self.assertEqual(calls, [(1, "test_*.py"), (2, "test_*.py")])
        self.assertEqual(out.getvalue().splitlines(), [
            "偏移 +1 天（2026-11-25）：Ran 45 / OK，失败 0",
            "偏移 +2 天（2026-11-26）：Ran 46 / OK，失败 0",
            "结论：全部偏移下无依赖今天日期的测试",
        ])
        # 单 pattern 的进度行必须与改动前逐字节相同
        self.assertEqual(err.getvalue(), "偏移 +1 天：运行中…\n"
                                        "偏移 +2 天：运行中…\n")


class ClockShiftPatternsMergeTest(unittest.TestCase):
    """合成契约：求和、去重、键序、单 pattern 原样透传。"""

    PATTERNS = ("test_a_*.py", "test_b_*.py", "test_c_*.py")

    def test_ran_is_sum_and_keys_follow_contract(self):
        merged, runner = _merge(list(self.PATTERNS), [
            _record(ran=45, skipped=1),
            _record(ran=75, skipped=2),
            _record(ran=30, skipped=3),
        ])
        self.assertEqual(merged["ran"], 150)
        self.assertEqual(merged["skipped"], 6)
        self.assertEqual(merged["status"], clock_shift_check.STATUS_OK)
        # 基础七键在前、patterns 追加在后：单 pattern 的键序不能被动到
        self.assertEqual(list(merged),
                         list(clock_shift_check.RECORD_KEYS) + ["patterns"])
        self.assertEqual([entry["pattern"] for entry in merged["patterns"]],
                         list(self.PATTERNS))
        for entry in merged["patterns"]:
            self.assertEqual(list(entry),
                             list(clock_shift_check.PATTERN_KEYS))
        # 每个 pattern 各调用一次 run_offset，顺序 = 书写顺序
        self.assertEqual(runner.call_count, 3)
        self.assertEqual([call.args[0] for call in runner.call_args_list],
                         [1, 1, 1])
        self.assertEqual([call.kwargs["pattern"]
                          for call in runner.call_args_list],
                         list(self.PATTERNS))

    def test_any_broken_pattern_makes_offset_failed(self):
        first = "backend.tests.test_a.ATest.test_x"
        second = "backend.tests.test_b.BTest.test_y"
        merged, _ = _merge(list(self.PATTERNS), [
            _record(ran=45),
            _record(ran=75, broken=[first, second]),
            _record(ran=30),
        ])
        self.assertEqual(merged["status"], clock_shift_check.STATUS_FAILED)
        self.assertEqual(merged["broken"], [first, second])
        self.assertEqual(merged["ran"], 150)
        self.assertIsNone(merged["error"])

    def test_broken_ids_are_deduped_across_patterns(self):
        same = "backend.tests.test_a.ATest.test_x"
        merged, _ = _merge(["a.py", "b.py"], [
            _record(broken=[same]),
            _record(broken=[same]),
        ])
        # 结论行数的是**用例**，不是「用例 × pattern」
        self.assertEqual(merged["broken"], [same])
        self.assertEqual(
            [entry["broken"] for entry in merged["patterns"]],
            [[same], [same]])

    def test_unknown_count_makes_the_total_unknown(self):
        merged, _ = _merge(["a.py", "b.py"], [
            _error_record(message="子进程超时（7 秒）"),
            _record(ran=45, skipped=2),
        ])
        self.assertEqual(merged["status"], clock_shift_check.STATUS_ERROR)
        # 有一项不知道就不拿部分和冒充总数（45 不是「合计」）
        self.assertIsNone(merged["ran"])
        self.assertIsNone(merged["skipped"])
        # 错误按「pattern：原因」点名：records[0] 是 a.py 的超时
        self.assertIn("a.py：子进程超时（7 秒）", merged["error"])
        self.assertNotIn("b.py：", merged["error"])
        # 今天取第一个已知的：报错那条给不出日期，不影响另一条
        self.assertEqual(merged["today"], "2026-11-25")
        self.assertEqual([entry["status"] for entry in merged["patterns"]],
                         [clock_shift_check.STATUS_ERROR,
                          clock_shift_check.STATUS_OK])

    def test_single_pattern_is_passed_through(self):
        single = _record(ran=8979, skipped=51)
        merged, runner = _merge(["test_*.py"], [single])
        self.assertEqual(merged, single)
        self.assertNotIn("patterns", merged)
        self.assertEqual(runner.call_count, 1)
        self.assertEqual(runner.call_args.kwargs["pattern"], "test_*.py")

    def test_empty_pattern_list_is_a_usage_error(self):
        with mock.patch.object(clock_shift_check, "run_offset") as runner:
            with self.assertRaises(
                    clock_shift_check.ClockShiftCheckUsageError):
                clock_shift_check.run_offset_patterns(1, ["  ", ""])
        runner.assert_not_called()


class ClockShiftPatternsReportTest(unittest.TestCase):
    """文本渲染：合计数、缩进明细、失败挂在 pattern 下、每行宽 ≤100。"""

    def test_multi_pattern_text_has_total_and_indented_lines(self):
        merged, _ = _merge(list(ClockShiftPatternsMergeTest.PATTERNS), [
            _record(ran=45), _record(ran=75), _record(ran=30)])
        text = clock_shift_check.format_report(
            clock_shift_check.build_payload([merged]))
        self.assertEqual(text.splitlines(), [
            "偏移 +1 天（2026-11-25）：Ran 150 / OK，失败 0（3 个 pattern）",
            "  - test_a_*.py：Ran 45 / OK",
            "  - test_b_*.py：Ran 75 / OK",
            "  - test_c_*.py：Ran 30 / OK",
            "结论：全部偏移下无依赖今天日期的测试",
        ])

    def test_single_pattern_text_is_unchanged(self):
        text = clock_shift_check.format_report(
            clock_shift_check.build_payload([_record(ran=8979)]))
        self.assertEqual(text.splitlines(), [
            "偏移 +1 天（2026-11-25）：Ran 8979 / OK，失败 0",
            "结论：全部偏移下无依赖今天日期的测试",
        ])

    def test_broken_detail_is_nested_under_its_pattern(self):
        case = "backend.tests.test_b.BTest.test_y"
        merged, _ = _merge(list(ClockShiftPatternsMergeTest.PATTERNS), [
            _record(ran=45),
            _record(ran=75, broken=[case]),
            _record(ran=30),
        ])
        text = clock_shift_check.format_report(
            clock_shift_check.build_payload([merged]))
        lines = text.splitlines()
        self.assertEqual(
            lines[0],
            "偏移 +1 天（2026-11-25）：Ran 150 / FAILED，失败 1（3 个 pattern）")
        index = lines.index("  - test_b_*.py：Ran 75 / FAILED，失败 1")
        self.assertEqual(lines[index + 1], f"    失败：{case}")
        # 挂在 pattern 下面就不该在偏移层面再重复一次
        self.assertEqual(text.count(f"失败：{case}"), 1)

    def test_error_pattern_is_explained_under_the_offset(self):
        merged, _ = _merge(["a.py", "b.py"], [
            _error_record(message="子进程超时（7 秒）"),
            _record(ran=45),
        ])
        text = clock_shift_check.format_report(
            clock_shift_check.build_payload([merged]))
        lines = text.splitlines()
        self.assertEqual(
            lines[0], "偏移 +1 天（2026-11-25）：无法完成（2 个 pattern）")
        self.assertIn("  - a.py：无法完成", lines)
        self.assertIn("  - b.py：Ran 45 / OK", lines)
        self.assertTrue(any(
            line.startswith("  错误：") and "a.py：子进程超时（7 秒）" in line
            for line in lines))
        self.assertEqual(lines[-1],
                         "结论：1 个偏移未能完成，无法判断（rc=1）")

    def test_multi_pattern_lines_fit_display_width(self):
        long_patterns = ["test_" + "a" * 80 + "_*.py",
                         "test_" + "b" * 80 + "_*.py"]
        long_case = "backend.tests.test_deep.SomeTest." + "t" * 120
        merged, _ = _merge(long_patterns, [
            _record(ran=45, broken=[long_case]),
            _record(ran=75),
        ])
        text = clock_shift_check.format_report(
            clock_shift_check.build_payload([merged]))
        lines = [line for line in text.splitlines() if line]
        for line in lines:
            with self.subTest(line=line[:40]):
                self.assertLessEqual(
                    _width(line), clock_shift_check.MAX_LINE_WIDTH)
        # 超宽的行必须靠「…」收尾，而不是硬切
        detail = next(line for line in lines if line.lstrip().startswith("失败："))
        self.assertTrue(detail.endswith("…"))

    def test_quiet_multi_pattern_keeps_only_conclusion(self):
        merged, _ = _merge(["a.py", "b.py"], [_record(), _record()])
        quiet = clock_shift_check.format_report(
            clock_shift_check.build_payload([merged]), quiet=True)
        self.assertEqual(quiet, "结论：全部偏移下无依赖今天日期的测试")
        self.assertNotIn("\n", quiet)


class ClockShiftPatternsJsonTest(unittest.TestCase):
    """``--json`` 契约：单 pattern 无 ``patterns`` 键；多 pattern 追加且 ran 求和。"""

    PATTERNS = ("test_a_*.py", "test_b_*.py")

    def test_multi_json_appends_patterns_and_sums_ran(self):
        table = {(1, "test_a_*.py"): (45, 0, []),
                 (1, "test_b_*.py"): (75, 1, [])}
        calls = []
        with mock.patch("backend.scripts.clock_shift_check.subprocess.run",
                        side_effect=_fake_runner(table, calls)), \
                _captured() as (out, _err):
            rc = clock_shift_check.main([
                "--offsets", "1",
                "--pattern", "test_a_*.py,test_b_*.py", "--json"])

        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue().count("\n"), 1)
        data = json.loads(out.getvalue())
        self.assertEqual(list(data), list(clock_shift_check.PAYLOAD_KEYS))
        item = data["offsets"][0]
        self.assertEqual(list(item),
                         list(clock_shift_check.RECORD_KEYS) + ["patterns"])
        self.assertEqual(item["ran"], 120)  # 45 + 75，不是覆盖成最后一条
        self.assertEqual(item["skipped"], 1)
        self.assertEqual(item["status"], clock_shift_check.STATUS_OK)
        self.assertEqual([entry["pattern"] for entry in item["patterns"]],
                         list(self.PATTERNS))
        for entry in item["patterns"]:
            self.assertEqual(list(entry),
                             list(clock_shift_check.PATTERN_KEYS))
        self.assertTrue(data["ok"])

    def test_json_ok_is_all_patterns_all_offsets(self):
        table = {}
        for offset in (1, 2):
            table[(offset, "test_a_*.py")] = (45, 0, [])
            table[(offset, "test_b_*.py")] = (75, 0, [])
        calls = []
        with mock.patch("backend.scripts.clock_shift_check.subprocess.run",
                        side_effect=_fake_runner(table, calls)), \
                _captured() as (out, _err):
            rc = clock_shift_check.main([
                "--offsets", "1,2",
                "--pattern", "test_a_*.py,test_b_*.py", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out.getvalue())
        self.assertTrue(data["ok"])
        self.assertEqual([item["ran"] for item in data["offsets"]], [120, 120])

        # 任一 pattern 红：该项 failed、顶层 ok 为假、rc=3
        table[(2, "test_b_*.py")] = (75, 0, ["backend.tests.test_b.B.test_y"])
        calls = []
        with mock.patch("backend.scripts.clock_shift_check.subprocess.run",
                        side_effect=_fake_runner(table, calls)), \
                _captured() as (out, _err):
            rc = clock_shift_check.main([
                "--offsets", "1,2",
                "--pattern", "test_a_*.py,test_b_*.py", "--json"])
        self.assertEqual(rc, 3)
        data = json.loads(out.getvalue())
        self.assertFalse(data["ok"])
        self.assertEqual(data["offsets"][1]["status"],
                         clock_shift_check.STATUS_FAILED)
        self.assertEqual(data["offsets"][1]["broken"],
                         ["backend.tests.test_b.B.test_y"])

    def test_single_pattern_json_has_no_patterns_key(self):
        with mock.patch.object(clock_shift_check, "run_offset",
                               return_value=_record()), \
                _captured() as (out, _err):
            rc = clock_shift_check.main([
                "--offsets", "1", "--pattern", "test_*.py", "--json"])
        self.assertEqual(rc, 0)
        item = json.loads(out.getvalue())["offsets"][0]
        self.assertEqual(list(item), list(clock_shift_check.RECORD_KEYS))
        self.assertNotIn("patterns", item)


class ClockShiftPatternsExitCodeTest(unittest.TestCase):
    """rc 契约：0 全绿 / 3 任一 broken / 2 参数错且不起进程 / 1 有偏移没跑成。"""

    def _run_main(self, records, argv):
        with mock.patch.object(clock_shift_check, "run_offset",
                               side_effect=list(records)) as runner, \
                _captured() as (out, err):
            rc = clock_shift_check.main(argv)
        return rc, out.getvalue(), err.getvalue(), runner

    def test_all_green_multi_returns_zero(self):
        rc, out, _err, runner = self._run_main(
            [_record(), _record()],
            ["--offsets", "1", "--pattern", "a.py,b.py"])
        self.assertEqual(rc, 0)
        self.assertEqual(runner.call_count, 2)
        self.assertIn("Ran 90 / OK，失败 0（2 个 pattern）", out)
        self.assertIn("结论：全部偏移下无依赖今天日期的测试", out)

    def test_any_broken_pattern_returns_three(self):
        case = "backend.tests.test_b.BTest.test_y"
        rc, out, _err, runner = self._run_main(
            [_record(ran=45), _record(ran=75, broken=[case])],
            ["--offsets", "1", "--pattern", "a.py,b.py"])
        # 2 个 offset×pattern 组合，但只有一个是 broken：rc 仍是 3
        self.assertEqual(runner.call_count, 2)
        self.assertEqual(rc, 3)
        self.assertIn(f"    失败：{case}", out)
        self.assertIn("（rc=3）", out)

    def test_error_pattern_returns_one(self):
        rc, out, _err, _runner = self._run_main(
            [_record(ran=45), _error_record()],
            ["--offsets", "1", "--pattern", "a.py,b.py"])
        # error 优先于 broken（这里没有 broken，但覆盖范围不全就不能算绿）
        self.assertEqual(rc, 1)
        self.assertIn("无法判断", out)

    def test_broken_and_error_together_return_one(self):
        rc, out, _err, _runner = self._run_main(
            [_record(broken=["a.B.test_c"]), _error_record()],
            ["--offsets", "1", "--pattern", "a.py,b.py"])
        self.assertEqual(rc, 1)
        self.assertIn("未能完成", out)
        self.assertIn("rc=1", out)

    def test_bad_pattern_returns_two_without_spawning(self):
        for raw in ("", "   ", ",", " , ", ",,,", " , ,, "):
            with self.subTest(raw=raw):
                with mock.patch(
                        "backend.scripts.clock_shift_check.subprocess.run"
                ) as spawn, _captured() as (out, err):
                    rc = clock_shift_check.main(["--pattern", raw])
                self.assertEqual(rc, 2)
                self.assertEqual(out.getvalue(), "")
                self.assertEqual(len(err.getvalue().splitlines()), 1)
                self.assertTrue(err.getvalue().startswith("参数错误："))
                # 参数就不对，一个子进程都不该起
                spawn.assert_not_called()

        # 默认值本身坏掉：同样是 rc=2，不能等起子进程才炸
        with mock.patch.object(clock_shift_check, "DEFAULT_PATTERN", " , "), \
                mock.patch(
                    "backend.scripts.clock_shift_check.subprocess.run") as spawn, \
                _captured() as (out, err):
            rc = clock_shift_check.main([])
        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("参数错误：", err.getvalue())
        spawn.assert_not_called()


class ClockShiftPatternsSmokeTest(unittest.TestCase):
    """唯一真起子进程的用例：``--pattern`` 只选中一个模块时真的只跑那一个。

    替身测不出「pattern 有没有原样传给 discover」，所以留一条极轻量的端到端：
    临时目录里一个必须跑、一个绝不该跑（跑就红），``--pattern test_alpha.py``
    下 ``Ran 1 / OK`` 才能证明过滤生效。
    """

    def test_single_module_pattern_runs_real_subprocess(self):
        with tempfile.TemporaryDirectory(prefix="clock_shift_patterns_") as tmp:
            for name, source in (("test_alpha.py", _SMOKE_ALPHA),
                                 ("test_beta.py", _SMOKE_BETA)):
                with open(os.path.join(tmp, name), "w",
                          encoding="utf-8") as handle:
                    handle.write(source)
            with _captured() as (out, err):
                rc = clock_shift_check.main([
                    "--offsets", "1", "--pattern", "test_alpha.py",
                    "--start-dir", tmp, "--top-level", tmp,
                    "--python", sys.executable, "--timeout", "120"])

        text = out.getvalue()
        self.assertEqual(rc, 0, text + err.getvalue())
        lines = text.splitlines()
        self.assertRegex(
            lines[0], r"^偏移 \+1 天（\d{4}-\d{2}-\d{2}）：Ran 1 / OK，失败 0$")
        self.assertEqual(lines[-1], "结论：全部偏移下无依赖今天日期的测试")
        # 单 pattern：没有「N 个 pattern」的合计尾巴，也没有缩进明细
        self.assertNotIn("pattern", text)
        self.assertNotIn("SmokeBetaTest", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
