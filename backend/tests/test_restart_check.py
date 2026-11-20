# -*- coding: utf-8 -*-
"""``backend.scripts.restart_check`` 的契约测试。

被测工具是「代码改了没重启」的体检命令：结论错一次，要么白重启一次生产，
要么把 5 天没生效的旧代码当成新的。所以这里守三层：

1. **判定**：文件比进程新 → restart；进程比文件新 → ok；读不到
   ``/proc/<pid>`` → unknown，且 unknown 绝不冒充 restart / ok；
2. **渲染**：文本三/四行、宽度 ≤100（CJK 算 2 列）、``--json`` 键序固定、
   中文不转义；任何一行都不能因为坏路径名换成两行；
3. **降级**：``backend.engine.runtime_build`` 此刻可能还没写完（另一个并行
   任务在维护），模块缺席、import 报错、``build_status`` 抛异常、返回非 dict，
   都只能打印「无法判断」并 rc=1 —— 运维在事故现场敲的第一条命令不能自己
   先抛栈。

所有用例都用 ``patch.dict(sys.modules)`` 注入假模块，不依赖真模块是否已落地；
其中判定类用例用临时目录造假的 ``/proc`` 与假仓库，真跑一遍
``process_started_at → file_mtimes → stale_files → build_status`` 的数据流。
"""
from __future__ import annotations

import contextlib
import datetime as dt
import importlib
import io
import json
import os
import sys
import tempfile
import types
import unicodedata
import unittest
from unittest.mock import Mock, patch

from backend import engine as engine_pkg
from backend.scripts import restart_check

MODULE_NAME = "backend.engine.runtime_build"
STAMP_FMT = "%Y-%m-%dT%H:%M:%S"

STARTED = "2026-11-13T05:00:23"
CHECKED = "2026-11-18T12:00:00"
LATEST = "2026-11-18T11:55:58"

#: 与生产同形的三份被跟踪代码（目录项用来确认会递归展开）。
TRACKED = ("backend/scheduler.py", "backend/job_defs.py", "backend/engine")


def _status(**overrides) -> dict:
    """``build_status`` 的出厂返回：三处改动、需要重启。"""
    data = {
        "pid": 1,
        "started_at": STARTED,
        "checked_at": CHECKED,
        "files": {
            "backend/scheduler.py": "2026-11-18T11:50:00",
            "backend/job_defs.py": LATEST,
            "backend/engine/auth.py": "2026-11-18T11:00:00",
        },
        "stale": [
            "backend/scheduler.py",
            "backend/job_defs.py",
            "backend/engine/auth.py",
        ],
        "up_to_date": False,
    }
    data.update(overrides)
    return data


def _fake_module(status=None, *, side_effect=None) -> types.ModuleType:
    """造一个只有 ``build_status`` 的假 runtime_build。

    ``status`` 可以是 dict（正常返回），也可以直接塞 Mock 的 ``return_value``
    （用于验证「非 dict 也不炸」）；``side_effect`` 模拟运行期抛异常。
    """
    module = types.ModuleType(MODULE_NAME)
    module.build_status = Mock(return_value=status, side_effect=side_effect)
    return module


@contextlib.contextmanager
def _inject(module):
    """注入假模块，并覆盖父包属性，避免 ``from package import sub`` 绕过。

    生产代码走 ``importlib.import_module``，只查 ``sys.modules`` 全名；这里仍
    两处一起打桩，是为了不依赖「真模块有没有被同一个进程先 import 过」。
    """
    with patch.dict(sys.modules, {MODULE_NAME: module}):
        with patch.object(engine_pkg, "runtime_build", module, create=True):
            yield module


@contextlib.contextmanager
def _missing_module():
    """模拟「模块不存在」：``sys.modules`` 标 None，且摘掉父包上的同名属性。"""
    sentinel = object()
    existing = getattr(engine_pkg, "runtime_build", sentinel)
    with contextlib.ExitStack() as stack:
        if existing is not sentinel:
            stack.callback(setattr, engine_pkg, "runtime_build", existing)
            delattr(engine_pkg, "runtime_build")
        stack.enter_context(patch.dict(sys.modules, {MODULE_NAME: None}))
        yield


def _iso(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch).strftime(STAMP_FMT)


def _set_mtime(path: str, stamp: str) -> None:
    epoch = dt.datetime.strptime(stamp, STAMP_FMT).timestamp()
    os.utime(path, (epoch, epoch))


def _runtime_stub() -> types.ModuleType:
    """一个「迷你 runtime_build」：真的去读临时 ``/proc`` 与假仓库。

    它不是生产实现（生产实现由另一个任务维护），只在测试里把
    ``collect`` 的端到端数据流跑通：目录 mtime → 启动时间，文件 mtime →
    最新改动，字符串比较 → 是否陈旧。
    """
    module = types.ModuleType(MODULE_NAME)

    def process_started_at(pid=1, *, proc_root="/proc"):
        path = os.path.join(proc_root, str(pid))
        try:
            stat = os.stat(path)
        except OSError:
            return None
        return _iso(stat.st_mtime)

    def file_mtimes(paths, *, root="."):
        result = {}
        for rel in paths:
            full = os.path.join(root, rel)
            if os.path.isdir(full):
                for dirpath, _dirs, names in os.walk(full):
                    for name in names:
                        if not name.endswith(".py"):
                            continue
                        abs_path = os.path.join(dirpath, name)
                        rel_path = os.path.relpath(abs_path, root)
                        result[rel_path.replace(os.sep, "/")] = _iso(
                            os.stat(abs_path).st_mtime)
            elif os.path.isfile(full):
                result[rel] = _iso(os.stat(full).st_mtime)
        return result

    def stale_files(mtimes, started_at):
        if started_at is None:
            return []
        return sorted(path for path, mtime in mtimes.items()
                      if mtime > started_at)

    def build_status(*, pid=1, paths=TRACKED, root=".", proc_root="/proc",
                     now=None):
        started_at = process_started_at(pid, proc_root=proc_root)
        mtimes = file_mtimes(paths, root=root)
        stale = stale_files(mtimes, started_at)
        return {
            "pid": pid,
            "started_at": started_at,
            "checked_at": now or CHECKED,
            "files": mtimes,
            "stale": stale,
            "up_to_date": None if started_at is None else not stale,
        }

    module.process_started_at = process_started_at
    module.file_mtimes = file_mtimes
    module.stale_files = stale_files
    module.build_status = build_status
    return module


@contextlib.contextmanager
def _fixture(started_at, files):
    """临时造一个 ``/proc`` 根和一个仓库根；``files`` 用正斜杠相对路径。"""
    with tempfile.TemporaryDirectory() as tmp:
        proc_root = os.path.join(tmp, "proc")
        root = os.path.join(tmp, "repo")
        os.makedirs(proc_root)
        os.makedirs(root)
        if started_at is not None:
            pid_dir = os.path.join(proc_root, "1")
            os.makedirs(pid_dir)
            _set_mtime(pid_dir, started_at)
        for rel, stamp in files.items():
            full = os.path.join(root, *rel.split("/"))
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as handle:
                handle.write("x = 1\n")
            _set_mtime(full, stamp)
        yield proc_root, root


def _width(text: str) -> int:
    """显示宽度：CJK 全角算 2 列（与生产实现同口径）。"""
    return sum(2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
               for char in text)


def _run(argv):
    """跑 ``main``，返回 ``(rc, stdout, stderr)``。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = restart_check.main(argv)
    return rc, out.getvalue(), err.getvalue()


class RestartCheckCollectTest(unittest.TestCase):
    """``collect`` 的判定与容错：这是唯一决定 rc 与文案的地方。"""

    def test_restart_when_file_newer_than_process(self):
        files = {
            "backend/scheduler.py": "2026-11-18T11:50:00",
            "backend/job_defs.py": LATEST,
            "backend/engine/auth.py": "2026-11-18T11:00:00",
        }
        with _fixture(STARTED, files) as (proc_root, root):
            with _inject(_runtime_stub()):
                info = restart_check.collect(1, proc_root=proc_root, root=root)
        self.assertEqual(info["verdict"], "restart")
        self.assertEqual(sorted(info["stale"]), sorted(files))
        self.assertEqual(len(info["stale"]), 3)
        self.assertEqual(info["started_at"], STARTED)
        self.assertEqual(info["latest_file"], "backend/job_defs.py")
        self.assertEqual(info["latest_mtime"], LATEST)
        self.assertIs(info["up_to_date"], False)

    def test_ok_when_process_is_newer_than_code(self):
        files = {
            "backend/scheduler.py": "2026-11-18T11:50:00",
            "backend/job_defs.py": LATEST,
            "backend/engine/auth.py": "2026-11-18T11:00:00",
        }
        with _fixture(CHECKED, files) as (proc_root, root):
            with _inject(_runtime_stub()):
                info = restart_check.collect(1, proc_root=proc_root, root=root)
        self.assertEqual(info["verdict"], "ok")
        self.assertEqual(info["stale"], [])
        self.assertIs(info["up_to_date"], True)
        self.assertEqual(info["latest_file"], "backend/job_defs.py")

    def test_unknown_when_proc_dir_absent(self):
        files = {"backend/job_defs.py": LATEST}
        with _fixture(None, files) as (proc_root, root):
            with _inject(_runtime_stub()):
                info = restart_check.collect(1, proc_root=proc_root, root=root)
        self.assertEqual(info["verdict"], "unknown")
        self.assertIsNone(info["started_at"])
        self.assertIn("读不到 /proc/1 的启动时间", info["reason"])

    def test_forwards_pid_roots_and_paths(self):
        module = _fake_module(_status(pid=7))
        with _inject(module):
            info = restart_check.collect(
                7, proc_root="/proc-fake", root="/tmp/repo",
                paths=["backend/scheduler.py"])
        module.build_status.assert_called_once_with(
            pid=7, root="/tmp/repo", proc_root="/proc-fake",
            paths=["backend/scheduler.py"])
        self.assertEqual(info["pid"], 7)

    def test_omits_paths_so_module_default_tracked_applies(self):
        module = _fake_module(_status())
        with _inject(module):
            restart_check.collect(1, proc_root="/p", root="/r")
        _args, kwargs = module.build_status.call_args
        self.assertNotIn("paths", kwargs)
        self.assertEqual(kwargs["pid"], 1)

    def test_build_status_exception_degrades_to_unknown(self):
        module = _fake_module(side_effect=RuntimeError("boom"))
        with _inject(module):
            info = restart_check.collect(1)
        self.assertEqual(info["verdict"], "unknown")
        self.assertIn("runtime_build 读取失败", info["reason"])

    def test_missing_module_degrades_to_unknown(self):
        with _missing_module():
            info = restart_check.collect(1)
        self.assertEqual(info["verdict"], "unknown")
        self.assertIn("runtime_build 不可用", info["reason"])

    def test_import_error_degrades_to_unknown(self):
        boom = Mock(side_effect=ImportError("cannot import name"))
        with patch.object(importlib, "import_module", boom):
            info = restart_check.collect(1)
        self.assertEqual(info["verdict"], "unknown")
        self.assertIn("runtime_build 不可用", info["reason"])
        boom.assert_called_once_with(MODULE_NAME)

    def test_non_dict_and_bad_pid_status_are_tolerated(self):
        for bad_status in ("not-a-dict", None, ["files"]):
            with self.subTest(status=bad_status):
                with _inject(_fake_module(bad_status)):
                    info = restart_check.collect(5)
                self.assertEqual(info["verdict"], "unknown")
                self.assertEqual(info["pid"], 5)

    def test_normalizes_bad_fields_without_crashing(self):
        dirty = _status(
            pid=True,
            files={"ok.py": LATEST, "bad.py": 123, "": LATEST},
            stale=[None, "", 7, "ok.py"],
            up_to_date="yes",
        )
        with _inject(_fake_module(dirty)):
            info = restart_check.collect(9)
        self.assertEqual(info["pid"], 9)          # bool 不是 PID
        self.assertEqual(info["files"], {"ok.py": LATEST})
        self.assertEqual(info["stale"], ["ok.py"])
        self.assertIsNone(info["up_to_date"])     # 非 bool 一律「不知道」

    def test_latest_tie_break_is_deterministic(self):
        same = "2026-11-18T11:55:58"
        status = _status(files={"a/x.py": same, "b/x.py": same})
        with _inject(_fake_module(status)):
            info = restart_check.collect(1)
        self.assertEqual(info["latest_file"], "b/x.py")

    def test_up_to_date_none_is_unknown_but_stale_list_wins(self):
        with _inject(_fake_module(_status(up_to_date=None))):
            info = restart_check.collect(1)
        self.assertEqual(info["verdict"], "restart")

        quiet = _status(files={"backend/job_defs.py": LATEST}, stale=[],
                        up_to_date=None)
        with _inject(_fake_module(quiet)):
            info = restart_check.collect(1)
        self.assertEqual(info["verdict"], "unknown")
        self.assertIn("没有可比较的代码改动时间", info["reason"])

    def test_empty_scan_is_unknown_not_ok(self):
        """一个文件都没扫到 ≠ 代码没变：零证据只能给 unknown。"""
        empty = _status(files={}, stale=[], up_to_date=True)
        with _inject(_fake_module(empty)):
            info = restart_check.collect(1)
        self.assertEqual(info["verdict"], "unknown")
        self.assertIn("没有扫到被跟踪的代码文件", info["reason"])
        text = restart_check.format_text(info)
        self.assertIn("结论：无法判断", text)
        self.assertNotIn("无需重启", text)


class RestartCheckTextTest(unittest.TestCase):
    """``format_text``：三/四行、措辞、宽度。"""

    def test_restart_exact_four_lines(self):
        info = {
            "pid": 1, "started_at": STARTED, "checked_at": CHECKED,
            "files": {}, "stale": ["a.py", "b.py", "c.py"],
            "latest_file": "backend/job_defs.py", "latest_mtime": LATEST,
            "up_to_date": False, "verdict": "restart", "reason": None,
        }
        self.assertEqual(
            restart_check.format_text(info),
            f"进程：PID 1 启动于 {STARTED}\n"
            f"代码：最新改动 {LATEST}（backend/job_defs.py）\n"
            "结论：需要重启 quant-scheduler（3 个文件在进程启动后被修改）\n"
            "建议：docker restart quant-scheduler")

    def test_ok_has_three_lines_and_no_suggestion(self):
        info = _status(stale=[], up_to_date=True)
        info.update(verdict="ok", latest_file="backend/job_defs.py",
                    latest_mtime=LATEST, reason=None)
        text = restart_check.format_text(info)
        lines = text.split("\n")
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[2], "结论：无需重启（进程已包含最新代码）")
        self.assertNotIn("建议", text)

    def test_unknown_started_at_exact_line(self):
        info = {"pid": 1, "started_at": None, "checked_at": CHECKED,
                "files": {}, "stale": [], "latest_file": None,
                "latest_mtime": None, "up_to_date": None,
                "verdict": "unknown",
                "reason": "读不到 /proc/1 的启动时间"}
        text = restart_check.format_text(info)
        self.assertIn("进程：PID 1 启动时间未知", text)
        self.assertIn("代码：最新改动未知", text)
        self.assertIn("结论：无法判断（读不到 /proc/1 的启动时间）", text)
        self.assertEqual(len(text.split("\n")), 3)

    def test_unknown_missing_module_message(self):
        with _missing_module():
            info = restart_check.collect(1)
        text = restart_check.format_text(info)
        self.assertIn("结论：无法判断（runtime_build 不可用）", text)
        self.assertNotIn("建议", text)

    def test_every_line_within_100_columns_and_single_line(self):
        long_path = "backend/engine/" + "深" * 80 + "\n/tail.py"
        info = {"pid": 1, "started_at": STARTED, "checked_at": CHECKED,
                "files": {long_path: LATEST}, "stale": [long_path] * 3,
                "latest_file": long_path, "latest_mtime": LATEST,
                "up_to_date": False, "verdict": "restart", "reason": None}
        lines = restart_check.format_text(info).split("\n")
        self.assertEqual(len(lines), 4)
        for line in lines:
            self.assertLessEqual(_width(line), restart_check.MAX_LINE_WIDTH,
                                 msg=line)
            self.assertLessEqual(len(line), restart_check.MAX_LINE_WIDTH,
                                 msg=line)


class RestartCheckJsonTest(unittest.TestCase):
    """``format_json``：键序、null 口径、不转义中文。"""

    def test_key_order_and_extra_keys_ignored(self):
        info = _status(stale=["a.py"], up_to_date=False)
        info.update(verdict="restart", latest_file="a.py",
                    latest_mtime=LATEST, reason="不该出现")
        payload = json.loads(restart_check.format_json(info))
        self.assertEqual(list(payload.keys()), list(restart_check.JSON_KEYS))
        self.assertEqual(payload["verdict"], "restart")
        self.assertEqual(payload["latest_file"], "a.py")
        self.assertNotIn("files", payload)
        self.assertNotIn("reason", payload)

    def test_unknown_uses_nulls_and_empty_list(self):
        info = {"pid": 1, "started_at": None, "checked_at": CHECKED,
                "files": {}, "stale": None, "latest_file": "后端/深.py",
                "latest_mtime": None, "up_to_date": None,
                "verdict": "unknown", "reason": "读不到"}
        line = restart_check.format_json(info)
        self.assertNotIn("\n", line)
        payload = json.loads(line)
        self.assertEqual(payload["stale"], [])
        self.assertIsNone(payload["up_to_date"])
        self.assertIsNone(payload["started_at"])
        self.assertEqual(payload["verdict"], "unknown")
        # ensure_ascii=False：中文原样输出，jq / 日志都能直接看
        self.assertIn("后端/深.py", line)


class RestartCheckMainTest(unittest.TestCase):
    """``main``：rc 映射、stdout/stderr 分流、参数错误。"""

    def setUp(self):
        """把窗口守卫钉成「不拦」：本类测的是 rc 映射，不该随时钟变化。

        生产容器里 ``data/scheduler.sqlite3`` 确实存在，若在 15:25–15:40 之间
        跑这份单测，真实守卫会把 rc 从 3 变成 4。守卫自身的行为由
        ``backend/tests/test_restart_check_guard.py`` 覆盖，这里只关心原有映射。
        """
        patcher = patch.object(
            restart_check, "check_job_guard",
            return_value={"active": False, "reason": None,
                          "job": None, "line": None})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _main_with(self, status, argv):
        with _inject(_fake_module(status)):
            return _run(argv)

    def test_restart_rc3_text_has_suggestion(self):
        rc, out, err = self._main_with(_status(), [])
        self.assertEqual(rc, 3)
        self.assertIn("建议：docker restart quant-scheduler", out)
        self.assertEqual(err, "")

    def test_ok_rc0_and_unknown_rc1(self):
        rc, out, _err = self._main_with(_status(stale=[], up_to_date=True), [])
        self.assertEqual(rc, 0)
        self.assertIn("无需重启", out)
        with _missing_module():
            rc, out, err = _run([])
        self.assertEqual(rc, 1)
        self.assertIn("无法判断", out)
        self.assertEqual(err, "")

    def test_json_flag_is_single_line_with_all_keys(self):
        rc, out, _err = self._main_with(_status(), ["--json"])
        self.assertEqual(rc, 3)
        self.assertEqual(out.count("\n"), 1)
        payload = json.loads(out)
        self.assertEqual(list(payload.keys()), list(restart_check.JSON_KEYS))

    def test_bad_pid_is_rc2_chinese_stderr(self):
        for raw in ("0", "-3", "abc", "1.5", ""):
            with self.subTest(pid=raw):
                rc, out, err = _run(["--pid", raw])
                self.assertEqual(rc, 2)
                self.assertEqual(out, "")
                self.assertIn("参数错误", err)
                self.assertIn("正整数", err)
                self.assertNotIn("Traceback", err)

    def test_missing_pid_value_is_rc2(self):
        rc, _out, err = _run(["--pid"])
        self.assertEqual(rc, 2)
        self.assertIn("参数错误", err)

    def test_pid_defaults_to_1_and_is_forwarded(self):
        seen = []

        def fake_collect(pid=1, **_kwargs):
            seen.append(pid)
            return dict(_status(stale=[], up_to_date=True), verdict="ok")

        with patch.object(restart_check, "collect", fake_collect):
            rc, _out, _err = _run(["--json"])
            self.assertEqual(rc, 0)
            rc, _out, _err = _run(["--json", "--pid", "7"])
            self.assertEqual(rc, 0)
        self.assertEqual(seen, [1, 7])

    def test_help_returns_zero(self):
        rc, out, _err = _run(["--help"])
        self.assertEqual(rc, 0)
        self.assertIn("restart_check", out)

    def test_unknown_verdict_maps_to_rc1(self):
        status = dict(_status(), started_at=None, up_to_date=None, stale=[])
        rc, out, _err = self._main_with(status, ["--json"])
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out)["verdict"], "unknown")


if __name__ == "__main__":
    unittest.main()
