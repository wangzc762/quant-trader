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

覆盖范围见 `RuntimeBuild*Test` 四个类：启动时间读取、文件扫描、陈旧判定与
`build_status` 汇总，以及「job_defs 惰性 import 的脚本必须进 DEFAULT_TRACKED」
守卫（`RuntimeBuildTrackedScriptsTest`）。
"""
import os
import re
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from backend.engine import runtime_build as rb

#: 仓库根：守卫用例要读**真实**的 job_defs.py，不能依赖跑测试时的当前目录。
REPO_ROOT = Path(__file__).resolve().parents[2]
JOB_DEFS_SOURCE = REPO_ROOT / "backend" / "job_defs.py"

# 固定基准时刻（2023-11-14T22:13:20Z 附近）：只在同一台机器内做相对比较，
# 具体是几号不重要，重要的是所有用例都用它加减秒数，可读且稳定。
BASE = 1_700_000_000

#: job_defs.py 里惰性 import 脚本的两种写法：
#:     from backend.scripts import shadow_benchmark as sb
#:     from backend.scripts.audit_production import (
#:         load_account_state, ...)
#: 括号体可以换行，所以第二组用 ``\([^)]*\)`` 整体吃掉；只认 ``from`` 形式，
#: 与任务声明的扫描口径一致。
_LAZY_SCRIPT_IMPORT_RE = re.compile(
    r"^[ \t]*from[ \t]+backend\.scripts(?:\.([A-Za-z_][A-Za-z0-9_]*))?"
    r"[ \t]+import[ \t]+(\([^)]*\)|[^\n]+)",
    re.MULTILINE,
)


def _lazy_script_imports(source: str) -> set[str]:
    """返回源码里所有 ``backend.scripts`` 惰性 import 的模块名（去重）。"""
    names: set[str] = set()
    for match in _LAZY_SCRIPT_IMPORT_RE.finditer(source):
        module = match.group(1)
        if module:
            names.add(module)
            continue
        body = match.group(2).strip().strip("()")
        for part in body.split(","):
            # 别名（`x as y`）只取真实模块名；`*` 不是具体脚本，忽略
            name = re.split(r"\s+as\s+", part.strip())[0].strip()
            if name and name != "*":
                names.add(name)
    return names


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

class RuntimeBuildTrackedScriptsTest(unittest.TestCase):
    """守卫：job_defs 惰性 import 的脚本必须逐个进 DEFAULT_TRACKED。

    为什么必须测：`backend/job_defs.py` 在函数体内 `from backend.scripts import ...`，
    这些模块只在**任务真正跑起来的那一次**才会被 import。运行中的进程不会因为
    脚本文件变了就重新加载，而 `backend/engine` 这个目录项覆盖不到
    `backend/scripts/*` —— 漏登记的后果是 `restart_check` 在跑旧脚本时报「ok」。
    所以清单不能手抄在测试里（会和源码一起忘），而是每次扫源码现算。
    """

    def test_scan_handles_both_import_forms(self):
        # 先证明扫描器本身没坏：别名、括号换行、纯 import 都要按预期处理
        source = (
            "from backend.scripts import shadow_benchmark as sb\n"
            "from backend.scripts.audit_production import (\n"
            "    load_account_state, load_screening_docs)\n"
            "from backend.scripts import news_quality_report\n"
            "import backend.scripts.unused_by_any_job\n"
        )
        self.assertEqual(
            _lazy_script_imports(source),
            {"shadow_benchmark", "audit_production", "news_quality_report"})

    def test_every_lazily_imported_script_is_tracked(self):
        modules = _lazy_script_imports(JOB_DEFS_SOURCE.read_text(encoding="utf-8"))
        # 空集合往往意味着正则被改坏了（或文件搬走了），不能让它静默通过
        self.assertTrue(modules, f"从 {JOB_DEFS_SOURCE} 扫不到任何 backend.scripts import")
        missing = sorted(name for name in modules
                         if f"backend/scripts/{name}.py" not in rb.DEFAULT_TRACKED)
        self.assertEqual(
            missing, [],
            f"job_defs 惰性 import 了但 DEFAULT_TRACKED 没登记：{missing}")

    def test_scanned_scripts_exist_on_disk(self):
        # 扫出来的名字必须对得上真实文件，否则 tracked 里加的是死路径
        for name in sorted(_lazy_script_imports(
                JOB_DEFS_SOURCE.read_text(encoding="utf-8"))):
            path = REPO_ROOT / "backend" / "scripts" / f"{name}.py"
            self.assertTrue(path.is_file(), f"job_defs 引用了不存在的脚本：{path}")

    def test_tracked_file_entries_scan_with_repo_root(self):
        # 路径相对仓库根（与生产 restart_check 的 root 一致）；给绝对路径扫描，
        # 断言 5 个显式文件都真实存在且归一出来的键与常量里写的一字不差
        tracked_files = [p for p in rb.DEFAULT_TRACKED if p.endswith(".py")]
        self.assertIn("backend/scripts/audit_production.py", tracked_files)
        self.assertIn("backend/scripts/news_quality_report.py", tracked_files)
        self.assertIn("backend/scripts/shadow_benchmark.py", tracked_files)
        files = rb.file_mtimes([str(REPO_ROOT / p) for p in tracked_files],
                               root=str(REPO_ROOT))
        self.assertEqual(sorted(files), sorted(tracked_files))

    def test_scripts_directory_is_not_tracked_wholesale(self):
        # 整目录会跟踪到没有任何任务 import 的脚本，改了就误报「需要重启」
        self.assertNotIn("backend/scripts", rb.DEFAULT_TRACKED)
        self.assertNotIn("backend/scripts/", rb.DEFAULT_TRACKED)


#: `backend/job_defs.py` 里惰性 import 研究层的写法：
#:     from backend.research import weekly_report as wr
#:     from backend.research.backtest import (BacktestConfig, ...)
#: 与脚本那条规则同构 —— 只认 `from` 形式，括号体可以换行。
_LAZY_RESEARCH_IMPORT_RE = re.compile(
    r"^[ \t]*from[ \t]+backend\.research(?:\.([A-Za-z_][A-Za-z0-9_]*))?"
    r"[ \t]+import[ \t]+(\([^)]*\)|[^\n]+)",
    re.MULTILINE,
)


def _lazy_research_imports(source: str) -> set[str]:
    """返回源码里所有 ``backend.research`` 惰性 import 的模块名（去重）。

    只收**模块**名：`from backend.research import weekly_report` 收
    ``weekly_report``；`from backend.research.backtest import X`` 收 ``backtest``；
    从包里取符号（`from backend.research import __all__` 这类）不会出现，
    真出现了也只会多报一个不存在的文件，由「文件必须存在」那条用例兜住。
    """
    names: set[str] = set()
    for match in _LAZY_RESEARCH_IMPORT_RE.finditer(source):
        module = match.group(1)
        if module:
            names.add(module)
            continue
        body = match.group(2).strip().strip("()")
        for part in body.split(","):
            name = re.split(r"\s+as\s+", part.strip())[0].strip()
            if name and name != "*":
                names.add(name)
    return names


class RuntimeBuildTrackedResearchTest(unittest.TestCase):
    """守卫：job_defs 惰性 import 的研究层模块必须逐个进 DEFAULT_TRACKED。

    背景（2026-11-20 实测）：`backend/research/weekly_report.py` 改了、
    `restart_check` 仍报「无需重启」—— 因为 `DEFAULT_TRACKED` 里既没有
    `backend/research` 这个目录项，也没有点名该文件。周六 09:00 的周报会继续
    跑旧代码。与 `backend/scripts` 是同一个坑，只是换了个包。
    """

    def test_scan_handles_both_import_forms(self):
        source = (
            "from backend.research import weekly_report as wr\n"
            "from backend.research.backtest import (\n"
            "    BacktestConfig, BacktestEngine)\n"
            "import backend.research.unused_by_any_job\n"
        )
        self.assertEqual(
            _lazy_research_imports(source), {"weekly_report", "backtest"})

    def test_every_lazily_imported_module_is_tracked(self):
        modules = _lazy_research_imports(
            JOB_DEFS_SOURCE.read_text(encoding="utf-8"))
        self.assertTrue(
            modules, f"从 {JOB_DEFS_SOURCE} 扫不到任何 backend.research import")
        missing = sorted(
            name for name in modules
            if f"backend/research/{name}.py" not in rb.DEFAULT_TRACKED)
        self.assertEqual(
            missing, [],
            f"job_defs 惰性 import 了但 DEFAULT_TRACKED 没登记：{missing}")

    def test_scanned_modules_exist_on_disk(self):
        for name in sorted(_lazy_research_imports(
                JOB_DEFS_SOURCE.read_text(encoding="utf-8"))):
            path = REPO_ROOT / "backend" / "research" / f"{name}.py"
            self.assertTrue(path.is_file(), f"job_defs 引用了不存在的模块：{path}")



#: `importlib.import_module("backend.<mod>")` —— 连 from 形式都不写的惰性取，
#: 出现在 audit_production 里（config / mysql_db / shadow_benchmark）。只认字面量
#: 字符串，拼接出来的动态名扫不到，那属于超出静态检查能力的情况。
_DYNAMIC_BACKEND_IMPORT_RE = re.compile(
    r"""import_module\(\s*["']backend\.([A-Za-z_][A-Za-z0-9_.]*)["']""",
)


def _dynamic_backend_imports(source: str) -> set[str]:
    """返回源码里 ``import_module("backend.x.y")`` 引用到的模块名（去重）。

    只保留第一段之后的模块名，例如 ``backend.config`` → ``config``、
    ``backend.scripts.shadow_benchmark`` → ``scripts.shadow_benchmark``。
    """
    return {match.group(1) for match in
            _DYNAMIC_BACKEND_IMPORT_RE.finditer(source)}


def _is_tracked_module(module: str) -> bool:
    """模块名是否落在 DEFAULT_TRACKED 的覆盖范围内（显式文件或目录项）。"""
    dotted = module.replace(".", "/")
    for entry in rb.DEFAULT_TRACKED:
        if entry.endswith(".py"):
            if entry == f"backend/{dotted}.py":
                return True
        elif entry.rstrip("/") in (f"backend/{dotted}",):
            return True
        elif f"backend/{dotted}".startswith(entry.rstrip("/") + "/"):
            return True
    return False


class RuntimeBuildTrackedBackendModulesTest(unittest.TestCase):
    """守卫：`import_module("backend.x")` 形式取的后端模块也要进 DEFAULT_TRACKED。

    背景（2026-11-20 实测）：audit_production 用
    ``importlib.import_module("backend.config")`` / ``("backend.mysql_db")`` 惰性取
    配置与数据库封装。这两个文件不在 ``backend/engine`` 下，此前既没进
    ``DEFAULT_TRACKED``、也没有任何守卫盯着 —— 改了它们，`restart_check` 照样报
    「无需重启」，而进程内部已缓存的旧模块不会再读一次。

    与前两条守卫的分工：那条管 ``from backend.scripts`` 与 ``from backend.research``
    的函数体 import，这条只管 ``import_module("backend...")`` 的字符串形式。
    """

    def test_scan_handles_dynamic_imports(self):
        source = (
            'config_module = importlib.import_module("backend.config")\n'
            "shadow = importlib.import_module(\n"
            '    "backend.scripts.shadow_benchmark")\n'
            'mysql_db = importlib.import_module("backend.mysql_db")\n'
            "other = importlib.import_module(NAME)\n"
        )
        self.assertEqual(
            _dynamic_backend_imports(source),
            {"config", "scripts.shadow_benchmark", "mysql_db"})

    def test_every_dynamic_import_is_tracked(self):
        sources = [JOB_DEFS_SOURCE]
        for entry in rb.DEFAULT_TRACKED:
            if entry.endswith(".py"):
                sources.append(REPO_ROOT / entry)
        modules: set[str] = set()
        for path in sources:
            if path.is_file():
                modules |= _dynamic_backend_imports(
                    path.read_text(encoding="utf-8"))
        self.assertTrue(modules, "从 job_defs 与已跟踪文件里扫不到任何 import_module")
        missing = sorted(name for name in modules if not _is_tracked_module(name))
        self.assertEqual(
            missing, [],
            f"import_module 取了但 DEFAULT_TRACKED 没登记：{missing}")

    def test_dynamic_import_targets_exist_on_disk(self):
        sources = [JOB_DEFS_SOURCE]
        for entry in rb.DEFAULT_TRACKED:
            if entry.endswith(".py"):
                sources.append(REPO_ROOT / entry)
        for path in sources:
            if not path.is_file():
                continue
            for name in sorted(_dynamic_backend_imports(
                    path.read_text(encoding="utf-8"))):
                module_path = REPO_ROOT / "backend" / f"{name.replace('.', '/')}.py"
                package_path = REPO_ROOT / "backend" / name.replace(".", "/") / "__init__.py"
                self.assertTrue(
                    module_path.is_file() or package_path.is_file(),
                    f"{path.name} 引用了不存在的后端模块：{name}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
