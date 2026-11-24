"""时钟偏移体检任务（周六 10:00）的接线测试。

盯四件事：

1. 任务**注册得上、排得对**（``read_only`` / ``timeout_seconds`` /
   ``schedule_hint`` 与 ``DEFAULT_SCHEDULE`` 一致）；
2. ``subprocess.run`` 的四种 rc（0/3/1/2）都翻成正确的台账结论 ——
   **全部打桩，不起真子进程**（真跑一遍要几分钟，还会把 CI 变成环境探测）；
3. rc=3 时摘要点名坏用例，超过 5 条截断成「… 等 N 条」；
4. 超时 / JSON 坏掉 / 子进程起不来都只记一条失败，**不抛异常** ——
   调度器要的是「体检失败」，不是一个没人接的 traceback。
"""
from __future__ import annotations

import json
import subprocess
import unittest
from unittest import mock

from backend import job_defs
from backend.schedule_spec import DEFAULT_SCHEDULE


def _record(*, offset: int = 1, ran: int = 0, skipped: int = 0,
            status: str = "ok", broken=None, error=None) -> dict:
    """一条 offset 记录（字段与工具 ``--json`` 的契约一致）。"""
    return {"offset": offset, "today": "2026-11-25", "ran": ran,
            "skipped": skipped, "status": status,
            "broken": list(broken or ()), "error": error}


def _payload(*records, ok: bool = False) -> str:
    """工具 ``--json`` 打在 stdout 上的那一行。"""
    return json.dumps({"offsets": list(records), "ok": ok}, ensure_ascii=False)


def _completed(returncode: int, stdout: str = "", stderr: str = ""):
    """``subprocess.run`` 的替身返回值。"""
    proc = subprocess.CompletedProcess(args=["python"], returncode=returncode)
    proc.stdout = stdout
    proc.stderr = stderr
    return proc


class JobClockShiftRegisteredTest(unittest.TestCase):
    """任务表里得真有这个任务，而且时刻/超时/只读都与约定一致。"""

    def setUp(self):
        job_defs.register_all()

    def test_registered_as_read_only_system_job(self):
        from backend.jobs import MODE_SYSTEM, get_job

        job = get_job("clock_shift_check")
        self.assertIsNotNone(job, "clock_shift_check 未注册")
        self.assertEqual(job.mode, MODE_SYSTEM)
        self.assertTrue(job.read_only)
        self.assertEqual(job.timeout_seconds, 1800)
        self.assertEqual(job.schedule_hint, "10:00 周六")
        self.assertIn("时钟偏移体检", job.description)

    def test_scheduled_saturday_1000(self):
        spec = DEFAULT_SCHEDULE["clock_shift_check"]
        self.assertEqual((spec["hour"], spec["minute"]), (10, 0))
        self.assertEqual(spec["days"], "sat")

    def test_subprocess_timeout_is_below_job_timeout(self):
        """子进程超时必须先于线程硬超时到点，否则摘要只剩一句「任务超出硬超时」。"""
        from backend.jobs import get_job

        self.assertGreater(job_defs.CLOCK_SHIFT_SUBPROCESS_TIMEOUT, 0)
        self.assertLess(job_defs.CLOCK_SHIFT_SUBPROCESS_TIMEOUT,
                        get_job("clock_shift_check").timeout_seconds)


class JobClockShiftMappingTest(unittest.TestCase):
    """rc → 台账结论（subprocess.run 全部打桩）。"""

    def _run(self, completed=None, side_effect=None):
        with mock.patch.object(job_defs.subprocess, "run", return_value=completed,
                               side_effect=side_effect) as run:
            result = job_defs._job_clock_shift_check({"dry_run": False})
        return result, run

    def test_rc0_is_success_and_sums_ran(self):
        done = _completed(0, _payload(_record(ran=40), _record(ran=2), ok=True))
        result, run = self._run(done)

        self.assertEqual(result.status, "succeeded")
        self.assertTrue(result.summary["ok"])
        self.assertEqual(result.summary["rc"], 0)
        self.assertEqual(result.summary["ran"], 42)
        self.assertIn("时钟体检通过：+1 天，Ran 42", result.summary["result"])
        self.assertEqual(result.warnings, [])

        cmd = run.call_args[0][0]
        self.assertEqual(cmd[1], "-m")
        self.assertEqual(cmd[2], "backend.scripts.clock_shift_check")
        self.assertEqual(cmd[3:5], ["--offsets", "1"])
        self.assertEqual(cmd[cmd.index("--pattern") + 1],
                         job_defs.CLOCK_SHIFT_PATTERNS)
        self.assertIn("--json", cmd)
        self.assertEqual(run.call_args.kwargs["cwd"], job_defs._repo_root())
        self.assertTrue(run.call_args.kwargs["capture_output"])
        self.assertTrue(run.call_args.kwargs["text"])

    def test_rc3_fails_and_names_the_broken_case(self):
        case = "backend.tests.test_x.Y.test_z"
        done = _completed(3, _payload(_record(ran=10, status="failed",
                                              broken=[case])))
        result, _ = self._run(done)

        self.assertEqual(result.status, "failed")
        self.assertFalse(result.summary["ok"])
        self.assertEqual(result.summary["rc"], 3)
        self.assertEqual(result.summary["broken"], [case])
        text = result.summary["result"]
        self.assertIn("1 条用例依赖今天", text)
        self.assertIn(case, text)
        self.assertEqual(result.warnings, [text])

    def test_rc3_truncates_after_five_cases(self):
        cases = [f"backend.tests.test_x.Case{i}.test_t" for i in range(7)]
        done = _completed(3, _payload(_record(broken=cases)))
        result, _ = self._run(done)

        text = result.summary["result"]
        self.assertEqual(result.summary["broken_total"], 7)
        for case in cases[:5]:
            self.assertIn(case, text)
        self.assertNotIn(cases[5], text)
        self.assertIn("… 等 7 条", text)

    def test_rc3_without_json_names_rc_and_keeps_stderr_tail(self):
        done = _completed(3, "", "结论行没打出来")
        result, _ = self._run(done)

        self.assertEqual(result.status, "failed")
        self.assertIn("rc=3", result.summary["result"])
        self.assertIn("结论行没打出来", result.summary["result"])

    def test_rc1_failure_carries_rc_and_stderr_tail(self):
        stderr = "x" * 300 + "内部错误：traceback tail"
        done = _completed(1, "", stderr)
        result, _ = self._run(done)

        self.assertEqual(result.status, "failed")
        self.assertFalse(result.summary["ok"])
        self.assertEqual(result.summary["rc"], 1)
        self.assertIn("rc=1", result.summary["result"])
        self.assertIn("内部错误：traceback tail", result.summary["result"])
        # 只留末尾 200 字：开头的进度/噪声不该把摘要撑长。
        self.assertNotIn("x" * 200, result.summary["result"])

    def test_rc2_usage_error_is_failed(self):
        done = _completed(2, "", "参数错误：--offsets 不能为空")
        result, _ = self._run(done)

        self.assertEqual(result.status, "failed")
        self.assertEqual(result.summary["rc"], 2)
        self.assertIn("rc=2", result.summary["result"])
        self.assertIn("参数错误", result.summary["result"])


class JobClockShiftFallbackTest(unittest.TestCase):
    """stdout 不是 JSON 时退回 rc；JSON 坏掉时不信 rc=0。"""

    def _run(self, completed):
        with mock.patch.object(job_defs.subprocess, "run", return_value=completed):
            return job_defs._job_clock_shift_check({"dry_run": False})

    def test_garbage_stdout_falls_back_to_rc_zero(self):
        result = self._run(_completed(0, "CLOCK_SHIFT_RESULT 不是 JSON\n"))

        self.assertEqual(result.status, "succeeded")
        self.assertTrue(result.summary["ok"])
        self.assertEqual(result.summary["ran"], 0)
        # 明说没取到 Ran，别把「0 条」伪装成「跑过了」。
        self.assertIn("rc=0", result.summary["result"])
        self.assertIn("未取到 JSON", result.summary["result"])

    def test_garbage_stdout_falls_back_to_rc_one(self):
        result = self._run(_completed(1, "nothing useful", "kaboom"))

        self.assertEqual(result.status, "failed")
        self.assertIn("rc=1", result.summary["result"])
        self.assertIn("kaboom", result.summary["result"])

    def test_corrupt_json_is_not_treated_as_pass(self):
        """rc=0 但 JSON 被截断：协议坏了，不能当成绿。"""
        result = self._run(_completed(0, '{"offsets": [', ""))

        self.assertEqual(result.status, "failed")
        self.assertFalse(result.summary["ok"])
        self.assertTrue(result.summary["parse_failed"])
        self.assertIn("JSON 解析失败", result.summary["result"])
        self.assertIn("rc=0", result.summary["result"])

    def test_malformed_offsets_shape_does_not_raise(self):
        result = self._run(_completed(0, '{"offsets": 42, "ok": true}'))

        self.assertEqual(result.status, "succeeded")
        self.assertEqual(result.summary["ran"], 0)
        self.assertEqual(result.summary["broken"], [])

    def test_dry_run_does_not_spawn_subprocess(self):
        with mock.patch.object(job_defs.subprocess, "run") as run:
            result = job_defs._job_clock_shift_check({"dry_run": True})

        run.assert_not_called()
        self.assertEqual(result.status, "succeeded")
        self.assertTrue(result.summary["dry_run"])


class JobClockShiftTimeoutTest(unittest.TestCase):
    """超时 / 起不来：都只记一条失败，绝不抛给调度器。"""

    def test_timeout_is_a_failed_result_not_an_exception(self):
        expired = subprocess.TimeoutExpired(
            cmd=["python"], timeout=job_defs.CLOCK_SHIFT_SUBPROCESS_TIMEOUT,
            stderr="偏移 +1 天：运行中…")
        with mock.patch.object(job_defs.subprocess, "run", side_effect=expired):
            result = job_defs._job_clock_shift_check({"dry_run": False})

        self.assertEqual(result.status, "failed")
        self.assertTrue(result.summary["timeout"])
        self.assertIsNone(result.summary["rc"])
        self.assertIn("超时", result.summary["result"])
        self.assertIn(str(job_defs.CLOCK_SHIFT_SUBPROCESS_TIMEOUT),
                      result.summary["result"])
        self.assertIn("运行中", result.summary["result"])

    def test_missing_interpreter_is_a_failed_result(self):
        with mock.patch.object(job_defs.subprocess, "run",
                               side_effect=FileNotFoundError("no python")):
            result = job_defs._job_clock_shift_check({"dry_run": False})

        self.assertEqual(result.status, "failed")
        self.assertTrue(result.summary["spawn_failed"])
        self.assertIn("起不来", result.summary["result"])
        self.assertIn("FileNotFoundError", result.summary["result"])


if __name__ == "__main__":
    unittest.main()
