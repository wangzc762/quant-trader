"""``_log_build_status`` 的单元测试（第 17 轮）。"""
import unittest
from unittest import mock

from backend import scheduler


class _FakeRuntimeBuild:
    DEFAULT_TRACKED = ("backend/scheduler.py",)
    def __init__(self, status=None, error=None):
        self._status = status or {}
        self._error = error
        self.calls = []

    def build_status(self, **kwargs):
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._status


def _engine_package():
    import backend.engine as pkg
    return pkg


class SchedulerBuildLogTest(unittest.TestCase):
    """盘前一行的「代码陈旧」提示：只在陈旧时 WARNING。"""

    def _patch(self, fake):
        return mock.patch.object(_engine_package(), "runtime_build", fake,
                                 create=True)

    def test_stale_logs_warning_with_count_and_files(self):
        fake = _FakeRuntimeBuild({
            "up_to_date": False,
            "started_at": "2026-11-13T05:00:23",
            "stale": ["backend/scheduler.py", "backend/job_defs.py",
                      "backend/engine/deep_gate.py"],
        })
        with self._patch(fake), \
             self.assertLogs(scheduler.logger, level="WARNING") as captured:
            scheduler._log_build_status("real")
        text = "\n".join(captured.output)
        self.assertIn("进程启动于 2026-11-13T05:00:23", text)
        self.assertIn("3 个文件", text)
        self.assertIn("docker restart quant-scheduler", text)
        self.assertIn("backend/scheduler.py", text)

    def test_fresh_logs_nothing_at_warning(self):
        fake = _FakeRuntimeBuild({"up_to_date": True, "stale": []})
        with self._patch(fake):
            with self.assertNoLogs(scheduler.logger, level="WARNING"):
                scheduler._log_build_status("real")

    def test_unknown_state_logs_nothing_at_warning(self):
        # Windows 开发机没有 /proc：up_to_date=None，绝不能喊「需要重启」。
        fake = _FakeRuntimeBuild({"up_to_date": None, "stale": []})
        with self._patch(fake):
            with self.assertNoLogs(scheduler.logger, level="WARNING"):
                scheduler._log_build_status("real")

    def test_exception_is_swallowed(self):
        fake = _FakeRuntimeBuild(error=RuntimeError("no /proc"))
        with self._patch(fake):
            with self.assertNoLogs(scheduler.logger, level="WARNING"):
                scheduler._log_build_status("real")   # 不抛即通过

    def test_missing_module_is_swallowed(self):
        with mock.patch.object(_engine_package(), "runtime_build", None,
                               create=True):
            with self.assertNoLogs(scheduler.logger, level="WARNING"):
                scheduler._log_build_status("sim")

    def test_passes_current_pid_and_repo_root(self):
        fake = _FakeRuntimeBuild({"up_to_date": True, "stale": []})
        with self._patch(fake):
            scheduler._log_build_status("real")
        kwargs, = fake.calls
        self.assertEqual(kwargs["pid"], __import__("os").getpid())
        self.assertTrue(kwargs["root"])
        import os
        self.assertTrue(os.path.isdir(os.path.join(kwargs["root"], "backend")))

    def test_repo_root_points_at_backend_parent(self):
        import os
        root = scheduler._repo_root()
        self.assertTrue(os.path.isdir(os.path.join(root, "backend")))
        self.assertTrue(os.path.isfile(os.path.join(root, "backend",
                                                    "scheduler.py")))


if __name__ == "__main__":
    unittest.main()
