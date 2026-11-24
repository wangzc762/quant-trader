# -*- coding: utf-8 -*-
"""``backend/scripts/clock_shift_check`` 的契约测试。

被测工具是「把今天整体挪走再跑全量」的体检命令：它报绿就等于宣称「整个仓库
没有用例依赖今天日期」。结论错一次的代价是假的安心，所以这里守四层：

1. **参数**：``--offsets`` 的合法/非法写法；非法一律 rc=2，且**不起子进程**；
2. **子进程协议**：结果行解析、stderr 尾部 300 字符、超时、解释器起不来 ——
   全部收成 ``status=error`` 的记录，绝不抛异常（体检工具自己崩了比漏报更糟）；
3. **渲染**：文本每行 ≤100 列（CJK 算 2）、失败逐条、结论三种、``--json`` 键序；
4. **退出码**：0 全绿 / 3 有依赖今天 / 2 参数错 / 1 内部错误。

除最后一条真实子进程的冒烟用例外，全部用 mock 替换 ``subprocess.run`` —— 真跑
全量要几分钟（8979 条），不该出现在单测里。
"""
from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
from unittest import mock

from backend.scripts import clock_shift_check

#: 冒烟用例写进临时目录的源码；两个 ``%(...)r`` 由 :func:`str.__mod__` 填。
#: ``SHIFTED`` 给了两天：跨午夜时子进程的「今天」可能已经翻页，不能因此判红。
_SMOKE_SOURCE = '''\
"""临时用例（只写进 tempdir）：验证 bootstrap 真的把今天挪走了。"""
import datetime
import unittest

SHIFTED = %(shifted)r
PINNED = %(pinned)r


class ClockShiftSmokeTest(unittest.TestCase):
    def test_today_is_shifted(self):
        self.assertIn(datetime.date.today().isoformat(), SHIFTED)

    def test_today_is_pinned_to_real_date(self):
        self.assertEqual(datetime.date.today().isoformat(), PINNED)
'''


def _completed(stdout="", stderr="", returncode=0) -> subprocess.CompletedProcess:
    """``subprocess.run`` 的返回替身（真类，省得 Mock 漏属性）。"""
    return subprocess.CompletedProcess(args=[], returncode=returncode,
                                       stdout=stdout, stderr=stderr)


def _result_line(**overrides) -> str:
    """子进程协议行；默认是全绿的一份（ran/skipped 取仓库全量的真实数量）。"""
    payload = {"offset": 365, "today": "2027-11-24", "ran": 8979,
               "skipped": 51, "broken": []}
    payload.update(overrides)
    return clock_shift_check.RESULT_PREFIX + json.dumps(payload)


def _record(offset=365, *, stdout=None, stderr="", returncode=0,
            today="2027-11-24", ran=8979, skipped=51, broken=()):
    """打桩 ``subprocess.run`` 后真跑一遍 :func:`run_offset`（拿到真实形状的记录）。

    ``stdout`` 给定时原样当子进程输出（用来造坏协议）；否则按参数拼一条正常
    结果行。这样渲染类用例的输入不会和解析逻辑各写一套形状。
    """
    line = stdout if stdout is not None else _result_line(
        offset=offset, today=today, ran=ran, skipped=skipped,
        broken=list(broken))
    with mock.patch("backend.scripts.clock_shift_check.subprocess.run",
                    return_value=_completed(stdout=line, stderr=stderr,
                                            returncode=returncode)):
        return clock_shift_check.run_offset(offset)


def _width(text: str) -> int:
    """独立的显示宽度计算（CJK 算 2 列）：故意不复用被测模块的实现。"""
    return sum(2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
               for char in text)


def _real_today() -> datetime.date:
    """不经过 ``datetime.date`` 取「真今天」。

    本模块自己也会在「时钟被挪走」的进程里跑（工具拿全量自查时），那时
    ``datetime.date.today()`` 返回的是**被挪走的**今天；而冒烟用例的子进程
    报回来的是「真今天 + 365」，两边永远差 365 天，断言就会假红 —— 这正是
    本工具要抓的那类写法。``time.localtime()`` 不受偏移影响，用它当参照。
    """
    stamp = time.localtime()
    return datetime.date(stamp.tm_year, stamp.tm_mon, stamp.tm_mday)


@contextlib.contextmanager
def _captured():
    """接住 ``main`` 的 stdout / stderr（``print(file=sys.stderr)`` 也生效）。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        yield out, err


class ClockShiftCheckParseOffsetsTest(unittest.TestCase):
    """``--offsets`` 的解析：合法的收下、非法的 rc=2 而不是起子进程。"""

    def test_plain_offsets_are_parsed(self):
        self.assertEqual(clock_shift_check.parse_offsets("1,365"), [1, 365])
        self.assertEqual(
            clock_shift_check.parse_offsets(clock_shift_check.DEFAULT_OFFSETS),
            [1, 365])

    def test_negative_and_zero_are_allowed(self):
        self.assertEqual(clock_shift_check.parse_offsets("-30,0"), [-30, 0])
        self.assertEqual(clock_shift_check.parse_offsets("365"), [365])

    def test_spaces_duplicates_and_plus_sign_are_normalized(self):
        # 重复值只保留第一次出现：同一个偏移跑两遍纯属浪费全量时间
        self.assertEqual(clock_shift_check.parse_offsets(" 1 , 1 , +365 "),
                         [1, 365])
        self.assertEqual(clock_shift_check.parse_offsets("-0"), [0])

    def test_invalid_offsets_raise_usage_error(self):
        for raw in ("abc", "", "   ", "1,,2", "1.5", "1;365", None):
            with self.subTest(raw=raw):
                with self.assertRaises(clock_shift_check.ClockShiftCheckUsageError):
                    clock_shift_check.parse_offsets(raw)
        with self.assertRaises(clock_shift_check.ClockShiftCheckUsageError) as ctx:
            clock_shift_check.parse_offsets("")
        self.assertIn("不能为空", str(ctx.exception))
        with self.assertRaises(clock_shift_check.ClockShiftCheckUsageError) as ctx:
            clock_shift_check.parse_offsets("abc")
        self.assertIn("整数", str(ctx.exception))


class ClockShiftCheckRunOffsetTest(unittest.TestCase):
    """子进程协议：命令形状、payload 校验、失败一律收成 error。"""

    def test_command_shape_and_success_record(self):
        with mock.patch.object(clock_shift_check, "_BOOTSTRAP", "print(1)"), \
                mock.patch("backend.scripts.clock_shift_check.subprocess.run",
                           return_value=_completed(stdout=_result_line())) as run:
            record = clock_shift_check.run_offset(
                365, python="py-test", start_dir="some/tests",
                pattern="p_*.py", top_level=".", timeout=12)

        self.assertEqual(run.call_args.args[0], [
            "py-test", "-c", "print(1)", "365", "some/tests", "p_*.py", "."])
        kwargs = run.call_args.kwargs
        self.assertEqual(kwargs["timeout"], 12)
        self.assertTrue(kwargs["capture_output"])
        self.assertEqual(kwargs["encoding"], "utf-8")
        # 子进程被强制 UTF-8，父进程才能按同一编码解码协议行
        self.assertEqual(kwargs["env"]["PYTHONIOENCODING"], "utf-8")

        self.assertEqual(list(record), list(clock_shift_check.RECORD_KEYS))
        self.assertEqual(record["status"], "ok")
        self.assertEqual(record["today"], "2027-11-24")
        self.assertEqual((record["ran"], record["skipped"]), (8979, 51))
        self.assertEqual(record["broken"], [])
        self.assertIsNone(record["error"])

    def test_broken_cases_mark_status_failed(self):
        cases = ["backend.tests.test_a.ATest.test_x",
                 "backend.tests.test_b.BTest.test_y"]
        record = _record(broken=cases)
        self.assertEqual(record["status"], "failed")
        self.assertEqual(record["broken"], cases)
        self.assertIsNone(record["error"])

    def test_missing_prefix_records_stderr_tail(self):
        # stderr 前半段是无关噪音、末尾 300 字符是重点：只许留下末尾那截
        stderr = "Traceback (most recent call last):\n" + "-" * 100 + "Z" * 300
        record = _record(stdout="用例自己 print 的东西\n", stderr=stderr,
                         returncode=1)
        self.assertEqual(record["status"], "error")
        self.assertIn("没有输出结果行", record["error"])
        self.assertIn("退出码 1", record["error"])
        self.assertTrue(record["error"].endswith("Z" * 300))
        self.assertNotIn("-" * 20, record["error"])
        self.assertLessEqual(len(record["error"]), 400)
        # 没跑成就是不知道：不能填 0，0 会被读成「跑了 0 条且全绿」
        self.assertIsNone(record["today"])
        self.assertIsNone(record["ran"])
        self.assertIsNone(record["skipped"])

    def test_bad_json_and_malformed_payload_are_errors(self):
        prefix = clock_shift_check.RESULT_PREFIX
        cases = {
            "坏 JSON": prefix + "{not json",
            "ran 类型不对": prefix + json.dumps(
                {"offset": 1, "today": "2026-11-25", "ran": "many",
                 "skipped": 0, "broken": []}),
            "offset 不匹配": prefix + json.dumps(
                {"offset": 7, "today": "2026-11-25", "ran": 1,
                 "skipped": 0, "broken": []}),
        }
        for label, stdout in cases.items():
            with self.subTest(label=label):
                record = _record(offset=1, stdout=stdout)
                self.assertEqual(record["status"], "error")
                self.assertTrue(record["error"])

    def test_timeout_and_start_failure_are_errors(self):
        with mock.patch("backend.scripts.clock_shift_check.subprocess.run",
                        side_effect=subprocess.TimeoutExpired(cmd="x", timeout=5)):
            timeout = clock_shift_check.run_offset(1, timeout=5)
        self.assertEqual(timeout["status"], "error")
        self.assertIn("超时", timeout["error"])
        self.assertIn("5 秒", timeout["error"])

        with mock.patch("backend.scripts.clock_shift_check.subprocess.run",
                        side_effect=FileNotFoundError("no such python")):
            missing = clock_shift_check.run_offset(1)
        self.assertEqual(missing["status"], "error")
        self.assertIn("无法启动", missing["error"])


class ClockShiftCheckReportTest(unittest.TestCase):
    """文本渲染：每偏移一行、失败逐条、结论行，且每行宽 ≤100。"""

    def test_offset_line_format_and_width(self):
        text = clock_shift_check.format_report(
            clock_shift_check.build_payload([_record()]))
        lines = text.splitlines()
        self.assertEqual(
            lines[0], "偏移 +365 天（2027-11-24）：Ran 8979 / OK，失败 0")
        self.assertEqual(lines[-1], "结论：全部偏移下无依赖今天日期的测试")
        for line in lines:
            with self.subTest(line=line):
                self.assertLessEqual(_width(line),
                                     clock_shift_check.MAX_LINE_WIDTH)

    def test_long_case_id_is_truncated(self):
        case = "backend.tests.test_somewhere.SomeTest." + "t" * 120
        payload = clock_shift_check.build_payload([
            _record(offset=1, today="2026-11-25", broken=[case])])
        fail_line = next(line for line in
                         clock_shift_check.format_report(payload).splitlines()
                         if line.startswith("  失败："))
        self.assertLessEqual(_width(fail_line), clock_shift_check.MAX_LINE_WIDTH)
        self.assertTrue(fail_line.endswith("…"))
        self.assertNotIn("t" * 100, fail_line)

    def test_quiet_report_keeps_only_conclusion(self):
        payload = clock_shift_check.build_payload([_record()])
        quiet = clock_shift_check.format_report(payload, quiet=True)
        self.assertEqual(quiet, "结论：全部偏移下无依赖今天日期的测试")
        self.assertNotIn("\n", quiet)

    def test_broken_conclusion_counts_unique_cases(self):
        first = "backend.tests.test_a.ATest.test_x"
        second = "backend.tests.test_b.BTest.test_y"
        payload = clock_shift_check.build_payload([
            _record(offset=1, today="2026-11-25", broken=[first]),
            _record(offset=365, broken=[first, second]),
        ])
        text = clock_shift_check.format_report(payload)
        # 同一个用例在两个偏移下都红：列三行，但结论只算「两条用例」
        self.assertEqual(text.count("  失败："), 3)
        self.assertEqual(text.splitlines()[-1],
                         "结论：2 条用例依赖今天日期（rc=3）")

    def test_error_offset_is_explained(self):
        payload = clock_shift_check.build_payload([
            _record(), _record(offset=-30, stdout="oops")])
        lines = clock_shift_check.format_report(payload).splitlines()
        self.assertIn("偏移 -30 天（日期未知）：无法完成", lines)
        self.assertTrue(any(line.startswith("  错误：") for line in lines))
        self.assertEqual(lines[-1], "结论：1 个偏移未能完成，无法判断（rc=1）")


class ClockShiftCheckPayloadTest(unittest.TestCase):
    """``--json`` 契约：键序固定、``ok`` 的语义、error 记录的空值。"""

    def test_json_key_order_and_ok_flag(self):
        green = _record()
        failed = _record(offset=1, today="2026-11-25", broken=["x.Y.test_z"])
        crashed = _record(offset=-30, stdout="nothing")
        payload = clock_shift_check.build_payload([green, failed, crashed])
        text = clock_shift_check.format_json(payload)
        self.assertNotIn("\n", text)

        data = json.loads(text)
        self.assertEqual(list(data), ["offsets", "ok"])
        for record in data["offsets"]:
            self.assertEqual(list(record), list(clock_shift_check.RECORD_KEYS))
        self.assertEqual([record["status"] for record in data["offsets"]],
                         ["ok", "failed", "error"])
        self.assertFalse(data["ok"])
        self.assertIsNone(data["offsets"][0]["error"])
        self.assertEqual(data["offsets"][1]["broken"], ["x.Y.test_z"])
        self.assertIsNone(data["offsets"][2]["today"])
        self.assertIsNone(data["offsets"][2]["ran"])
        self.assertTrue(data["offsets"][2]["error"])

        only_green = json.loads(clock_shift_check.format_json(
            clock_shift_check.build_payload([green])))
        self.assertTrue(only_green["ok"])


class ClockShiftCheckExitCodeTest(unittest.TestCase):
    """rc 契约：0 全绿 / 3 有 broken / 2 参数错 / 1 内部错误。"""

    def _run_main(self, records, argv):
        """把 ``run_offset`` 换成「按顺序吐出这些记录」的替身，再跑 ``main``。"""
        with mock.patch.object(clock_shift_check, "run_offset",
                               side_effect=records) as runner, \
                _captured() as (out, err):
            rc = clock_shift_check.main(argv)
        return rc, out.getvalue(), err.getvalue(), runner

    def test_all_green_returns_zero(self):
        record = _record()
        rc, out, err, runner = self._run_main([record], ["--offsets", "365"])
        self.assertEqual(rc, 0)
        self.assertEqual(runner.call_count, 1)
        self.assertIn("偏移 +365 天（2027-11-24）：Ran 8979 / OK，失败 0", out)
        self.assertIn("结论：全部偏移下无依赖今天日期的测试", out)
        # 进度写 stderr：全量要几分钟，stdout 一个字不出现会让人以为挂死
        self.assertIn("运行中", err)

        rc, out, err, _ = self._run_main([record], ["--offsets", "365", "--quiet"])
        self.assertEqual(rc, 0)
        self.assertEqual(out, "结论：全部偏移下无依赖今天日期的测试\n")
        self.assertEqual(err, "")

        rc, out, _, _ = self._run_main([record], ["--offsets", "365", "--json"])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out)["ok"])

    def test_broken_and_negative_offsets_return_three(self):
        record = _record(offset=1, today="2026-11-25",
                         broken=["a.B.test_c"])
        rc, out, _, _ = self._run_main([record], ["--offsets", "1"])
        self.assertEqual(rc, 3)
        self.assertIn("  失败：a.B.test_c", out)
        self.assertIn("（rc=3）", out)

        # 负数偏移：argparse 会把 ``-30,0`` 当成选项，入口处必须归一后才能跑
        rc, out, _, runner = self._run_main(
            [_record(offset=-30, today="2026-10-25", broken=["a.B.test_c"]),
             _record(offset=0)],
            ["--offsets", "-30,0"])
        self.assertEqual(rc, 3)
        self.assertEqual([call.args[0] for call in runner.call_args_list],
                         [-30, 0])
        self.assertIn("偏移 -30 天", out)

    def test_bad_offsets_return_two(self):
        with mock.patch.object(clock_shift_check, "run_offset") as runner, \
                _captured() as (out, err):
            rc = clock_shift_check.main(["--offsets", "abc"])
        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(len(err.getvalue().splitlines()), 1)
        self.assertTrue(err.getvalue().startswith("参数错误："))
        # 参数就不对，一个子进程都不该起
        runner.assert_not_called()

        # 缺省值本身坏掉：同样是 rc=2，不能等起子进程才炸
        with mock.patch.object(clock_shift_check, "DEFAULT_OFFSETS", "abc"), \
                _captured() as (out, err):
            rc = clock_shift_check.main([])
        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertTrue(err.getvalue().startswith("参数错误："))

        # 超时也得是正数
        with _captured() as (_, err):
            rc = clock_shift_check.main(["--offsets", "1", "--timeout", "0"])
        self.assertEqual(rc, 2)
        self.assertIn("参数错误：", err.getvalue())

        # 负数归一不能贪嘴：``--offsets`` 后面忘了给值时要报参数错，
        # 而不是把 ``--json`` 当成一个偏移吞掉
        with mock.patch.object(clock_shift_check, "run_offset") as runner, \
                _captured() as (out, err):
            rc = clock_shift_check.main(["--offsets", "--json"])
        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(len(err.getvalue().splitlines()), 1)
        runner.assert_not_called()

    def test_internal_error_returns_one(self):
        with mock.patch.object(clock_shift_check, "run_offset",
                               side_effect=RuntimeError("boom")), \
                _captured() as (out, err):
            rc = clock_shift_check.main(["--offsets", "365"])
        self.assertEqual(rc, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("内部错误", err.getvalue())
        self.assertIn("boom", err.getvalue())


class ClockShiftCheckBootstrapTest(unittest.TestCase):
    """唯一真起子进程的用例：内联 bootstrap 必须真的换掉 ``datetime.date``。

    替身测不出这一点（替身只会相信父进程的解析），所以留一条极轻量的端到端：
    临时目录里两个用例，一个断言「今天已经偏移」、一个断言「今天还是原来的
    今天」—— 前者必须绿、后者必须被点名，``today`` 字段等于「真今天 + 365」。

    参照日必须用 :func:`_real_today` 取：本模块要能在被挪走时钟的进程里照样
    绿（否则工具一自查就报「本工具自己的用例依赖今天」）。
    """

    def test_bootstrap_shifts_today_before_import(self):
        real = _real_today()
        expected = [(real + datetime.timedelta(days=365)).isoformat(),
                    (real + datetime.timedelta(days=366)).isoformat()]
        with tempfile.TemporaryDirectory(prefix="clock_shift_smoke_") as tmp:
            source = _SMOKE_SOURCE % {"shifted": tuple(expected),
                                      "pinned": real.isoformat()}
            path = os.path.join(tmp, "test_clock_smoke.py")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(source)
            record = clock_shift_check.run_offset(
                365, python=sys.executable, start_dir=tmp,
                pattern="test_*.py", top_level=tmp, timeout=120)

        self.assertEqual(record["status"], "failed", record["error"])
        self.assertEqual(record["ran"], 2)
        self.assertIn(record["today"], expected)
        self.assertEqual(len(record["broken"]), 1)
        self.assertTrue(record["broken"][0].endswith(
            "test_today_is_pinned_to_real_date"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
