"""日志落盘回归。

`docker logs` 会随容器重建清空，事故现场只能靠文件日志。这里守住三件事：
能写出文件、重复调用不叠 handler、目录不可写时不影响进程启动。
"""
import logging
import os
import tempfile
import unittest
from pathlib import Path

from backend import logging_setup


class LoggingSetupTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._old_dir = os.environ.get("APP_LOG_DIR")
        os.environ["APP_LOG_DIR"] = self._tmp.name
        logging_setup._configured.clear()
        self._root = logging.getLogger()
        self._handlers_before = list(self._root.handlers)
        self.addCleanup(self._restore)

    def _restore(self):
        for h in list(self._root.handlers):
            if h not in self._handlers_before:
                self._root.removeHandler(h)
                h.close()
        logging_setup._configured.clear()
        if self._old_dir is None:
            os.environ.pop("APP_LOG_DIR", None)
        else:
            os.environ["APP_LOG_DIR"] = self._old_dir

    def test_writes_records_to_file(self):
        path = logging_setup.configure("api")
        self.assertIsNotNone(path)
        logging.getLogger("test.logging").warning("落盘验证 %s", 42)
        text = Path(path).read_text(encoding="utf-8")
        self.assertIn("落盘验证 42", text)

    def test_second_call_does_not_stack_handlers(self):
        logging_setup.configure("api")
        count = sum(isinstance(h, logging.FileHandler) for h in self._root.handlers)
        self.assertIsNone(logging_setup.configure("api"), "同一角色只挂一次")
        after = sum(isinstance(h, logging.FileHandler) for h in self._root.handlers)
        self.assertEqual(count, after)

    def test_roles_get_separate_files(self):
        """api 与 scheduler 不能写同一个文件：滚动时会互相踩。"""
        api = logging_setup.configure("api")
        sch = logging_setup.configure("scheduler")
        self.assertNotEqual(api, sch)
        self.assertTrue(Path(api).name.endswith("api.log"))
        self.assertTrue(Path(sch).name.endswith("scheduler.log"))

    def test_unwritable_dir_does_not_break_startup(self):
        blocker = Path(self._tmp.name) / "not-a-dir"
        blocker.write_text("x", encoding="utf-8")
        os.environ["APP_LOG_DIR"] = str(blocker)
        self.assertIsNone(logging_setup.configure("api"),
                          "日志不可写只能降级，不能抛异常")


class LoggingWiringTest(unittest.TestCase):
    """两个入口都必须真的调用它，否则文件日志形同虚设。"""

    def test_api_entrypoint_configures_file_logging(self):
        src = (Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8")
        self.assertIn('logging_setup.configure("api")', src)

    def test_scheduler_entrypoint_configures_file_logging(self):
        src = (Path(__file__).resolve().parent.parent
               / "scheduler_service.py").read_text(encoding="utf-8")
        self.assertIn('logging_setup.configure("scheduler")', src)

    def test_healthcheck_process_does_not_write_the_shared_file(self):
        """健康检查每 30 秒一次：它写同一个文件就会和主进程抢 rotation。"""
        src = (Path(__file__).resolve().parent.parent
               / "scheduler_service.py").read_text(encoding="utf-8")
        self.assertLess(src.index("if args.healthcheck:"),
                        src.index('logging_setup.configure("scheduler")'),
                        "健康检查必须在挂文件 handler 之前返回")

    def test_roles_do_not_share_one_file(self):
        """两个进程写同一个文件会在滚动时互相踩。"""
        src = (Path(__file__).resolve().parent.parent
               / "logging_setup.py").read_text(encoding="utf-8")
        self.assertIn('f"{role}.log"', src)


if __name__ == "__main__":
    unittest.main()
