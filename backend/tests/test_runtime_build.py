"""`backend.engine.runtime_build` 回归测试。

## 为什么这样造数据

本机是 Windows，没有 `/proc`；用例也**不允许**读真实 `/proc`（结果取决于
跑测试的那台机器，还会让「进程其实是几天前启动的」这种断言随机失败）。所以每个
用例都用 `tempfile.TemporaryDirectory()` 造两样东西：

- 假的 `proc_root`：`<tmp>/proc/<pid>` 目录，用 `os.utime` 把它自己的 mtime
  设成「进程启动时间」—— 与被测模块依赖的真实机制完全一致；
- 假的代码目录：`<tmp>/code/**`，逐个文件用 `os.utime` 指定 mtime。

期望值一律用 `_ts(epoch)` 现算，不写死 `"2026-11-18T12:00:00"` 之类的字面量 ——
`time.localtime` 依赖本机时区，写死字面量会让测试在别的时区挂掉。

覆盖范围见 `RuntimeBuild*Test` 三个类：启动时间读取、文件扫描、陈旧判定与
`build_status` 汇总。
"""
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

from backend.engine import runtime_build as rb

# 固定基准时刻（2023-11-14T22:13:20Z 附近）：只在同一台机器内做相对比较，
# 具体是几号不重要，重要的是所有用例都用它加减秒数，可读且稳定。
BASE = 1_700_000_000


def _ts(epoch: float) -> str:
    """与模块同源的格式化，避免期望值受本机时区影响。"""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(epoch))


def _write(path: str, epoch: float | None = None, text: str = "x = 1\n") -> str:
    """写一个文件，可选地把 mtime 固定成 epoch 秒。"""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    if epoch is not None:
        os.utime(path, (epoch, epoch))
    return path


def _fake_proc(root: str, pid: int = 1, epoch: float | None = None) -> str:
    """造一个假 `/proc/<pid>`，返回假 proc_root。

    真实环境里 `/proc/<pid>` 目录的 mtime 就是进程创建时刻，这里用 `os.utime`
    复刻同一条路径。注意：之后不要再往该目录里写东西，否则 mtime 会被改写。
    """
    proc = os.path.join(root, "proc")
    target = os.path.join(proc, str(pid))
    os.makedirs(target, exist_ok=True)
    if epoch is not None:
        os.utime(target, (epoch, epoch))
    return proc


class RuntimeBuildProcessTest(unittest.TestCase):
    """process_started_at：从 /proc/<pid> 目录 mtime 取启动时间。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name

    def test_reads_proc_directory_mtime(self):
        proc = _fake_proc(self.tmp, 1, epoch=BASE)
        self.assertEqual(rb.process_started_at(proc_root=proc), _ts(BASE))

    def test_distinguishes_pid(self):
        proc = _fake_proc(self.tmp, 1, epoch=BASE)
        _fake_proc(self.tmp, 42, epoch=BASE + 86400)
        self.assertEqual(rb.process_started_at(1, proc_root=proc), _ts(BASE))
        self.assertEqual(rb.process_started_at(42, proc_root=proc), _ts(BASE + 86400))

    def test_missing_proc_root_returns_none(self):
        absent = os.path.join(self.tmp, "no-such-proc")
        self.assertIsNone(rb.process_started_at(proc_root=absent))

    def test_missing_pid_directory_returns_none(self):
        proc = _fake_proc(self.tmp, 1, epoch=BASE)
        self.assertIsNone(rb.process_started_at(2, proc_root=proc))

    def test_rejects_non_integer_pid(self):
        proc = _fake_proc(self.tmp, 1, epoch=BASE)
        for bad in ("1", 1.0, None, [1], {}):
            self.assertIsNone(rb.process_started_at(bad, proc_root=proc), f"{bad!r}")

    def test_rejects_non_positive_pid(self):
        proc = _fake_proc(self.tmp, 1, epoch=BASE)
        for bad in (0, -1, -999):
            self.assertIsNone(rb.process_started_at(bad, proc_root=proc), f"{bad!r}")

    def test_rejects_bool_pid(self):
        proc = _fake_proc(self.tmp, 1, epoch=BASE)
        # True == 1，静默当成 PID 1 会把「上游传错类型」藏起来
        for bad in (True, False):
            self.assertIsNone(rb.process_started_at(bad, proc_root=proc), f"{bad!r}")

    def test_result_format_is_fixed_width(self):
        proc = _fake_proc(self.tmp, 1, epoch=BASE)
        value = rb.process_started_at(proc_root=proc)
        self.assertEqual(len(value), len("0000-00-00T00:00:00"))
        self.assertNotIn(" ", value)
        self.assertNotIn("/", value)
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%S")  # 不抛即合法

    def test_invalid_proc_root_returns_none(self):
        plain_file = _write(os.path.join(self.tmp, "not-a-dir"), epoch=BASE)
        for bad in (None, 123, plain_file):
            self.assertIsNone(rb.process_started_at(proc_root=bad), f"{bad!r}")


class RuntimeBuildFileScanTest(unittest.TestCase):
    """file_mtimes：递归展开、跳过缓存/隐藏目录、路径归一与上限截断。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name
        self.code = os.path.join(self.tmp, "code")

    def test_directory_expands_only_python_files(self):
        _write(os.path.join(self.code, "a.py"), epoch=BASE)
        _write(os.path.join(self.code, "b.py"), epoch=BASE)
        _write(os.path.join(self.code, "notes.txt"))
        _write(os.path.join(self.code, "data", "c.json"))
        files = rb.file_mtimes([self.code], root=self.code)
        self.assertEqual(sorted(files), ["a.py", "b.py"])
        self.assertEqual(set(files.values()), {_ts(BASE)})
        for key in files:
            self.assertNotIn("\\", key, "路径分隔符必须统一成 /")

    def test_recurses_subdirectories_and_relative_root(self):
        _write(os.path.join(self.code, "pkg", "mod.py"), epoch=BASE)
        _write(os.path.join(self.code, "pkg", "sub", "deep.py"), epoch=BASE)
        files = rb.file_mtimes([self.code], root=self.tmp)
        self.assertEqual(sorted(files), ["code/pkg/mod.py", "code/pkg/sub/deep.py"])

    def test_skips_pycache(self):
        _write(os.path.join(self.code, "pkg", "live.py"), epoch=BASE)
        _write(os.path.join(self.code, "pkg", "__pycache__", "ghost.py"), epoch=BASE)
        self.assertEqual(sorted(rb.file_mtimes([self.code], root=self.code)),
                         ["pkg/live.py"])

    def test_skips_hidden_directories(self):
        _write(os.path.join(self.code, "keep.py"), epoch=BASE)
        _write(os.path.join(self.code, ".git", "sneaky.py"), epoch=BASE)
        _write(os.path.join(self.code, ".venv", "lib", "bad.py"), epoch=BASE)
        self.assertEqual(sorted(rb.file_mtimes([self.code], root=self.code)),
                         ["keep.py"])

    def test_mtime_matches_utime(self):
        path = _write(os.path.join(self.code, "m.py"), epoch=BASE + 77)
        self.assertEqual(rb.file_mtimes([path], root=self.code),
                         {"m.py": _ts(BASE + 77)})

    def test_missing_entries_are_skipped(self):
        real = _write(os.path.join(self.code, "real.py"), epoch=BASE)
        files = rb.file_mtimes([
            os.path.join(self.code, "nope.py"),          # 不存在
            os.path.join(self.code, "no-dir", "x.py"),   # 父目录不存在
            real,
        ], root=self.code)
        self.assertEqual(files, {"real.py": _ts(BASE)})

    def test_invalid_paths_return_empty(self):
        for bad in (None, (), [], 42, 3.5, b"code"):
            self.assertEqual(rb.file_mtimes(bad, root=self.code), {}, f"{bad!r}")

    def test_single_string_path_accepted(self):
        _write(os.path.join(self.code, "a.py"), epoch=BASE)
        # 传字符串要当成一条路径，绝不能按字符拆开
        self.assertEqual(sorted(rb.file_mtimes(self.code, root=self.code)), ["a.py"])

    def test_cap_truncates_after_sorting(self):
        for i in range(12):
            _write(os.path.join(self.code, f"f{i:02d}.py"), epoch=BASE)
        with mock.patch.object(rb, "MAX_FILES", 5):
            files = rb.file_mtimes([self.code], root=self.code)
        self.assertEqual(sorted(files), [f"f{i:02d}.py" for i in range(5)])
        self.assertEqual(rb.MAX_FILES, 2000, "生产上限应固定为 2000")

    def test_explicit_file_ignores_suffix_and_dedupes(self):
        flag = _write(os.path.join(self.code, "config.yaml"), epoch=BASE + 5)
        py = _write(os.path.join(self.code, "a.py"), epoch=BASE)
        files = rb.file_mtimes([self.code, py, flag], root=self.code)
        self.assertEqual(sorted(files), ["a.py", "config.yaml"])
        self.assertEqual(files["config.yaml"], _ts(BASE + 5))
        self.assertEqual(list(files), sorted(files), "结果应按路径排序")


class RuntimeBuildStatusTest(unittest.TestCase):
    """stale_files / build_status：陈旧判定、降级与键序。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name
        self.code = os.path.join(self.tmp, "code")
        self.proc = _fake_proc(self.tmp, 1, epoch=BASE)

    def _code_file(self, name: str = "a.py", epoch: float | None = None) -> str:
        return _write(os.path.join(self.code, name), epoch=epoch)

    def test_stale_when_files_newer(self):
        self._code_file("a.py", epoch=BASE + 3600)
        status = rb.build_status(paths=(self.code,), root=self.code,
                                 proc_root=self.proc, now=BASE + 7200)
        self.assertEqual(status["started_at"], _ts(BASE))
        self.assertEqual(status["files"], {"a.py": _ts(BASE + 3600)})
        self.assertEqual(status["stale"], ["a.py"])
        self.assertFalse(status["up_to_date"])

    def test_up_to_date_when_process_newer(self):
        self._code_file("a.py", epoch=BASE - 3600)
        status = rb.build_status(paths=(self.code,), root=self.code,
                                 proc_root=self.proc, now=BASE + 60)
        self.assertEqual(status["stale"], [])
        self.assertTrue(status["up_to_date"])

    def test_stale_list_is_sorted(self):
        self._code_file("z.py", epoch=BASE + 7200)
        self._code_file("a.py", epoch=BASE + 1800)
        self._code_file("m.py", epoch=BASE + 60)
        status = rb.build_status(paths=(self.code,), root=self.code,
                                 proc_root=self.proc)
        self.assertEqual(status["stale"], ["a.py", "m.py", "z.py"])

    def test_unknown_started_at_returns_empty(self):
        mtimes = {"a.py": _ts(BASE + 9999)}
        for bad in (None, "", "2026/11/18 12:00:00", "2026-13-01T00:00:00",
                    "2026-11-18T12:00", 12345):
            self.assertEqual(rb.stale_files(mtimes, bad), [], f"{bad!r}")
        self.assertEqual(rb.stale_files(None, _ts(BASE)), [])
        self.assertEqual(rb.stale_files([], _ts(BASE)), [])

    def test_bad_mtime_values_are_ignored(self):
        # 脏数据（乱码时间、非字符串键）不能被当成「陈旧」
        mtimes = {"garbage.py": "not-a-time", "ok.py": _ts(BASE + 1), 123: _ts(BASE + 2)}
        self.assertEqual(rb.stale_files(mtimes, _ts(BASE)), ["ok.py"])

    def test_equal_timestamp_is_not_stale(self):
        self.assertEqual(rb.stale_files({"a.py": _ts(BASE)}, _ts(BASE)), [])

    def test_status_key_order_is_fixed(self):
        status = rb.build_status(paths=(), root=self.code, proc_root=self.proc)
        self.assertEqual(list(status), ["pid", "started_at", "checked_at",
                                        "files", "stale", "up_to_date"])
        self.assertIsInstance(status["pid"], int)
        self.assertEqual(status["pid"], 1)

    def test_missing_proc_degrades_to_unknown(self):
        self._code_file("a.py", epoch=BASE + 3600)
        status = rb.build_status(
            pid="1",                     # 坏 pid：字符串
            paths=(self.code,), root=self.code,
            proc_root=os.path.join(self.tmp, "no-such-proc"))
        self.assertEqual(status["pid"], 0)
        self.assertIsNone(status["started_at"])
        self.assertEqual(status["stale"], [])
        self.assertIsNone(status["up_to_date"])
        # 无法判断启动时间，但文件仍照常扫描（前端要能显示跟踪了什么）
        self.assertEqual(status["files"], {"a.py": _ts(BASE + 3600)})

    def test_checked_at_from_datetime(self):
        naive = datetime(2026, 11, 18, 12, 30, 5)
        status = rb.build_status(paths=(), proc_root=self.proc, now=naive)
        self.assertEqual(status["checked_at"], "2026-11-18T12:30:05")

        aware = datetime(2026, 11, 18, 4, 30, 5, tzinfo=timezone.utc)
        status = rb.build_status(paths=(), proc_root=self.proc, now=aware)
        self.assertEqual(status["checked_at"],
                         aware.astimezone().strftime("%Y-%m-%dT%H:%M:%S"))

    def test_checked_at_from_epoch(self):
        status = rb.build_status(paths=(), proc_root=self.proc, now=BASE + 12345)
        self.assertEqual(status["checked_at"], _ts(BASE + 12345))
        # 非法 now 退化成当前时间，仍是可解析的定宽字符串
        bad = rb.build_status(paths=(), proc_root=self.proc, now="yesterday")
        self.assertRegex(bad["checked_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")

    def test_paths_none_yields_empty_files(self):
        status = rb.build_status(paths=None, root=self.code, proc_root=self.proc)
        self.assertEqual(status["files"], {})
        self.assertEqual(status["stale"], [])
        # 一个文件都没扫到、但启动时间已知：没有发现陈旧，按 API 约定为 True
        self.assertTrue(status["up_to_date"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
