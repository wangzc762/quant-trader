"""``_stale_code_suffix`` 与体检行拼接的单元测试（第 17 轮）。"""
import os
import unittest
from unittest import mock

from backend import job_defs


class _FakeRuntimeBuild:
    """替身：提供 ``build_status`` 与 ``DEFAULT_TRACKED``。"""

    DEFAULT_TRACKED = ("backend/scheduler.py",)

    def __init__(self, status):
        self._status = status
        self.calls = []

    def build_status(self, **kwargs):
        self.calls.append(kwargs)
        return self._status


class JobStaleCodeTest(unittest.TestCase):
    """「代码早于进程」后缀：只在确认为陈旧时出现。"""

    def _patch(self, fake):
        return mock.patch.object(
            __import__("backend.engine", fromlist=["x"]), "runtime_build", fake,
            create=True)

    def test_stale_returns_count_suffix(self):
        fake = _FakeRuntimeBuild({"up_to_date": False,
                                  "stale": ["backend/scheduler.py",
                                            "backend/job_defs.py"],
                                  "started_at": "2026-11-13T05:00:23"})
        with self._patch(fake):
            self.assertEqual(job_defs._stale_code_suffix(),
                             "｜代码早于进程(2)")

    def test_up_to_date_returns_empty(self):
        with self._patch(_FakeRuntimeBuild({"up_to_date": True, "stale": []})):
            self.assertEqual(job_defs._stale_code_suffix(), "")

    def test_unknown_returns_empty(self):
        # 无法判断（例如 Windows 没有 /proc）绝不能提示重启。
        with self._patch(_FakeRuntimeBuild({"up_to_date": None, "stale": []})):
            self.assertEqual(job_defs._stale_code_suffix(), "")

    def test_stale_flag_without_files_returns_empty(self):
        # up_to_date=False 但没有具体文件：没有可数的东西，不提示。
        with self._patch(_FakeRuntimeBuild({"up_to_date": False, "stale": []})):
            self.assertEqual(job_defs._stale_code_suffix(), "")

    def test_missing_module_returns_empty(self):
        with mock.patch.object(
                __import__("backend.engine", fromlist=["x"]),
                "runtime_build", None, create=True):
            self.assertEqual(job_defs._stale_code_suffix(), "")

    def test_exception_returns_empty(self):
        class Boom:
            @staticmethod
            def build_status(**kwargs):
                raise RuntimeError("no /proc")

        with self._patch(Boom()):
            self.assertEqual(job_defs._stale_code_suffix(), "")

    def test_pid_is_current_process_and_root_is_repo(self):
        fake = _FakeRuntimeBuild({"up_to_date": True, "stale": []})
        with self._patch(fake):
            job_defs._stale_code_suffix()
        kwargs, = [fake.calls[0]]
        self.assertEqual(kwargs["pid"], os.getpid())
        self.assertTrue(os.path.isdir(os.path.join(kwargs["root"], "backend")))

    def test_repo_root_contains_backend_package(self):
        self.assertTrue(os.path.isdir(os.path.join(job_defs._repo_root(),
                                                   "backend")))


class JobAuditLineStaleSuffixTest(unittest.TestCase):
    """体检行后缀：接在既有文本末尾，不改其它字符。"""

    def test_suffix_appended_to_audit_line(self):
        base = ("体检：近7天 可执行2天（只看买得起3天）"
                "｜持仓0只｜现金12000元")
        with mock.patch.object(job_defs, "_stale_code_suffix",
                               return_value="｜代码早于进程(3)"):
            # 复用 _audit_line_for_report 的返回拼装：直接验证它在返回前调用。
            with mock.patch.object(job_defs, "_audit_num", return_value=12000):
                with mock.patch("backend.scripts.audit_production"
                                ".load_screening_docs", return_value=[]), \
                     mock.patch("backend.scripts.audit_production"
                                ".load_account_state",
                                return_value=({"available_cash": 12000,
                                               "total_current_value": 0}, [])), \
                     mock.patch("backend.scripts.audit_production"
                                ".slot_budget", return_value=2400), \
                     mock.patch("backend.scripts.audit_production"
                                ".summarize_screening",
                                return_value={"executable_now": 2,
                                              "executable_affordability_only": 3,
                                              "zero_affordable_days": 1}):
                    line = job_defs._audit_line_for_report("2026-11-18")
        self.assertEqual(line, base + "｜代码早于进程(3)")

    def test_no_suffix_when_fresh(self):
        with mock.patch.object(job_defs, "_stale_code_suffix",
                               return_value=""):
            with mock.patch.object(job_defs, "_audit_num", return_value=12000):
                with mock.patch("backend.scripts.audit_production"
                                ".load_screening_docs", return_value=[]), \
                     mock.patch("backend.scripts.audit_production"
                                ".load_account_state",
                                return_value=({"available_cash": 12000,
                                               "total_current_value": 0}, [])), \
                     mock.patch("backend.scripts.audit_production"
                                ".slot_budget", return_value=2400), \
                     mock.patch("backend.scripts.audit_production"
                                ".summarize_screening",
                                return_value={"executable_now": 2,
                                              "executable_affordability_only": 3,
                                              "zero_affordable_days": 1}):
                    line = job_defs._audit_line_for_report("2026-11-18")
        self.assertEqual(line, "体检：近7天 可执行2天（只看买得起3天）"
                               "｜持仓0只｜现金12000元")


if __name__ == "__main__":
    unittest.main()
