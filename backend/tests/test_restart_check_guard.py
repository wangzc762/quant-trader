# -*- coding: utf-8 -*-
"""``backend.scripts.restart_check`` 重启前窗口守卫的契约测试。

事故背景：重启时恰好有调度任务在跑（``post_market_data`` 15:25），进程被
腰斩，重启后那条记录被标成 ``StaleRun`` 失败。所以「需要重启」不再等于
「立刻能重启」—— 本文件守的是这一问的四条边界：

1. **不触发时零变化**：``verdict`` 不是 ``restart``、或库里没有 running 行
   且当前不在窗口内时，文本与 JSON 必须与加守卫之前**逐字节相同**（监控和
   脚本按行/按键取字段，多一行就错位）；
2. **触发时说清原因**：有 ``status='running'`` 的行、或 ``now`` 落在时刻表
   窗口内 → rc=4（``EXIT_BUSY``），文本末尾多一行、JSON 末尾多 ``job_guard``；
3. **两个逃生口**：``--force`` 与 ``--no-job-guard`` 都回到原来的 rc=3，
   且输出一个字节都不变；
4. **查不到就放行**：任务库不存在 / 没表 / 不是 sqlite、``job_window`` 还没
   落地、``schedule_spec`` 导入失败、窗口函数抛异常 —— 全部静默降级成
   「没有证据」，只打印原来的结论并 rc=3，绝不抛栈、绝不改退出码。

``backend.engine.job_window`` 由另一个任务并行实现，本文件一律在
``sys.modules`` 里塞假模块：既不依赖它是否已经落地，也顺手验证了
``_load_job_window`` 走 importlib 的那条降级路径。
"""
from __future__ import annotations

import contextlib
import datetime as dt
import importlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

MODULE_NAME = "backend.scripts.restart_check"
JOB_WINDOW_NAME = "backend.engine.job_window"
SCHEDULE_SPEC_NAME = "backend.schedule_spec"

STARTED = "2026-11-13T05:00:23"
CHECKED = "2026-11-18T12:00:00"
LATEST = "2026-11-18T11:55:58"

#: 冻结的「现在」：生产事故时刻（post_market_data 15:25）。
NOW = dt.datetime(2026, 11, 20, 15, 25, 30)

#: 假 job_window 算出来的窗口（形状按 ``schedule_windows`` 的契约）。
WINDOW = {
    "job": "post_market_data",
    "start": "15:10",
    "end": "15:40",
    "days": "mon-fri",
    "start_minutes": 15 * 60 + 10,
    "end_minutes": 15 * 60 + 40,
}
WINDOW_LINE = "调度窗口：post_market_data 15:10-15:40（前后各 15 分钟余量）"

#: 守卫拦下重启时的固定文案（措辞进契约，改它必须改测试）。
BUSY_LINE = "当前有任务正在运行，重启会打断它"

#: 与 ``data/scheduler.sqlite3`` 同形的台账（另加 ``job_name`` 便于降级用例）。
JOB_RUNS_DDL = (
    "CREATE TABLE scheduled_job_runs ("
    " run_id TEXT PRIMARY KEY,"
    " job_id TEXT,"
    " job_name TEXT,"
    " status TEXT NOT NULL,"
    " started_at TEXT)"
)


def _restart_info() -> dict:
    """``collect`` 的固定结论：需要重启（文件比进程新）。"""
    return {
        "pid": 1,
        "started_at": STARTED,
        "checked_at": CHECKED,
        "files": {"backend/job_defs.py": LATEST},
        "stale": ["backend/job_defs.py"],
        "latest_file": "backend/job_defs.py",
        "latest_mtime": LATEST,
        "up_to_date": False,
        "verdict": "restart",
        "reason": None,
    }


def _ok_info() -> dict:
    """``collect`` 的固定结论：无需重启。"""
    info = _restart_info()
    info.update(stale=[], up_to_date=True, verdict="ok")
    return info


def _unknown_info() -> dict:
    """``collect`` 的固定结论：无法判断。"""
    info = _restart_info()
    info.update(started_at=None, files={}, stale=[], latest_file=None,
                latest_mtime=None, up_to_date=None, verdict="unknown",
                reason="读不到 /proc/1 的启动时间")
    return info


def _row(job_id, status, started_at="2026-11-20T15:25:01") -> dict:
    """台账里的一行；``job_name`` 留空（真实库只有 ``job_id``）。"""
    return {"job_id": job_id, "status": status, "started_at": started_at}


def _insert_job_name_only(conn) -> None:
    """只有 ``job_name`` 的部署：守卫得靠它报出任务名。"""
    conn.execute(
        "INSERT INTO scheduled_job_runs (run_id, job_name, status,"
        " started_at) VALUES ('r1', 'dependency_preflight', 'running',"
        " '2026-11-20T08:20:03')")


def _insert_nameless(conn) -> None:
    """连任务名都没有的台账：守卫仍要拦住，名字用占位。"""
    conn.execute(
        "INSERT INTO scheduled_job_runs (run_id, status)"
        " VALUES ('r1', 'running')")


@contextlib.contextmanager
def _jobs_db(rows=None, *, ddl=JOB_RUNS_DDL, insert=None):
    """临时任务库；``rows`` 每项是 :func:`_row` 的返回值。

    ``ddl=""`` 造一个没有表的空库；``insert`` 给 schema 不同的用例自己写行。
    连接显式关闭：Windows 上没关的连接会让 ``TemporaryDirectory`` 删不掉。
    """
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "scheduler.sqlite3")
        conn = sqlite3.connect(path)
        try:
            if ddl:
                conn.execute(ddl)
            if insert is not None:
                insert(conn)
            for index, row in enumerate(rows or ()):
                conn.execute(
                    "INSERT INTO scheduled_job_runs"
                    " (run_id, job_id, job_name, status, started_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (f"run-{index}", row.get("job_id"), row.get("job_name"),
                     row["status"], row.get("started_at")))
            conn.commit()
        finally:
            conn.close()
        yield path


def _window_module(*, window=None, line=WINDOW_LINE, windows=(WINDOW,),
                   window_error=None, line_error=None):
    """假 job_window：三个契约函数都是 Mock。

    默认行为是「时刻表算得出来，但 ``now`` 不在任何窗口内」（
    ``window_for -> None``），这样不触发守卫的用例走的是真实判定路径。
    """
    module = types.ModuleType(JOB_WINDOW_NAME)
    module.schedule_windows = Mock(return_value=list(windows))
    module.window_for = Mock(return_value=window, side_effect=window_error)
    module.format_window_line = Mock(return_value=line, side_effect=line_error)
    return module


@contextlib.contextmanager
def _inject_window(**kwargs):
    """把假 job_window 塞进 ``sys.modules``；生产代码走 importlib，必命中。"""
    module = _window_module(**kwargs)
    with patch.dict(sys.modules, {JOB_WINDOW_NAME: module}):
        yield module


@contextlib.contextmanager
def _absent_window():
    """模拟 job_window 还没落地：``sys.modules`` 里标 None，import 必抛。"""
    with patch.dict(sys.modules, {JOB_WINDOW_NAME: None}):
        yield


def _blocking(blocked: str):
    """``importlib.import_module`` 替身：``blocked`` 抛 ImportError，其余照旧。"""
    real = importlib.import_module

    def fake(name, *args, **kwargs):
        if name == blocked:
            raise ImportError(f"cannot import {name}")
        return real(name, *args, **kwargs)

    return fake


@contextlib.contextmanager
def _frozen(module, info, now=NOW):
    """``collect`` 换成固定结论；``datetime`` 冻在 ``now``（守卫取时间用它）。"""
    with patch.object(module, "collect", Mock(return_value=info)):
        with patch.object(module, "datetime") as fake_datetime:
            fake_datetime.now.return_value = now
            yield


def _run(module, argv):
    """跑一次 ``main``，返回 ``(rc, stdout, stderr)``。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = module.main(list(argv))
    return rc, out.getvalue(), err.getvalue()


class RestartGuardCase(unittest.TestCase):
    """公共脚手架：固定结论 + 冻住时钟 + 假 job_window。"""

    now = NOW

    def setUp(self):
        # 用 importlib 载入被测模块：patch 一定打在 main 看到的那个模块对象上。
        self.module = importlib.import_module(MODULE_NAME)

    @contextlib.contextmanager
    def rig(self, info, *, window=None, window_line=WINDOW_LINE,
            windows=(WINDOW,), window_error=None, line_error=None,
            absent_window=False):
        """只装脚手架、不跑 main；需要拿假模块断言调用时用这个。"""
        with contextlib.ExitStack() as stack:
            stack.enter_context(_frozen(self.module, info, self.now))
            if absent_window:
                stack.enter_context(_absent_window())
                yield None
            else:
                module = stack.enter_context(_inject_window(
                    window=window, line=window_line, windows=windows,
                    window_error=window_error, line_error=line_error))
                yield module

    def call(self, info, argv=(), **kwargs):
        """在脚手架里跑一次 ``main``，返回 ``(rc, stdout, stderr)``。"""
        with self.rig(info, **kwargs):
            return _run(self.module, argv)

    def restart_text(self) -> str:
        """当前实现渲染出的「需要重启」四行（对拍基准）。"""
        return self.module.format_text(_restart_info())

    def assert_silent_success(self, rc, out, err, info):
        """未触发守卫的完整断言：rc=3、无 stderr、文本逐字节不变。"""
        self.assertEqual(rc, 3)
        self.assertEqual(err, "")
        self.assertEqual(out, self.module.format_text(info) + "\n")


class RestartGuardBaselineTest(RestartGuardCase):
    """不触发守卫时：输出必须与加守卫之前逐字节相同。"""

    def test_ok_never_consults_guard(self):
        """verdict=ok 永不查库：哪怕库里真有 running 行也是 rc=0。"""
        module = self.module
        with _jobs_db([_row("post_market_data", "running")]) as db, \
                self.rig(_ok_info()), \
                patch.object(module, "check_job_guard", Mock()) as guard:
            rc, out, err = _run(module, ["--jobs-db", db])
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertEqual(out, module.format_text(_ok_info()) + "\n")
        guard.assert_not_called()

    def test_ok_json_is_byte_identical(self):
        rc, out, err = self.call(_ok_info(), ["--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertEqual(out, self.module.format_json(_ok_info()) + "\n")
        self.assertNotIn("job_guard", out)

    def test_unknown_keeps_rc1_and_never_consults_guard(self):
        module = self.module
        with _jobs_db([_row("post_market_data", "running")]) as db, \
                self.rig(_unknown_info()), \
                patch.object(module, "check_job_guard", Mock()) as guard:
            rc, out, err = _run(module, ["--json", "--jobs-db", db])
        self.assertEqual(rc, 1)
        self.assertEqual(err, "")
        self.assertEqual(out, module.format_json(_unknown_info()) + "\n")
        guard.assert_not_called()

    def test_restart_without_blockers_is_byte_identical(self):
        """空库 + 不在窗口内：rc=3，文本一行不多一行不少。"""
        info = _restart_info()
        with _jobs_db([]) as db:
            rc, out, err = self.call(info, ["--jobs-db", db])
        self.assert_silent_success(rc, out, err, info)
        self.assertEqual(len(out.rstrip("\n").split("\n")), 4)

    def test_restart_text_matches_literal_four_lines(self):
        """钉死历史文案：守卫没触发时连一个空格都不该变。"""
        with _jobs_db([]) as db:
            _rc, out, _err = self.call(_restart_info(), ["--jobs-db", db])
        self.assertEqual(
            out,
            f"进程：PID 1 启动于 {STARTED}\n"
            f"代码：最新改动 {LATEST}（backend/job_defs.py）\n"
            "结论：需要重启 quant-scheduler"
            "（1 个文件在进程启动后被修改）\n"
            "建议：docker restart quant-scheduler\n")

    def test_restart_json_without_blockers_has_only_old_keys(self):
        """未触发时 JSON 仍是原来的 8 键、原来的字节（第 9 键只在触发时加）。"""
        module = self.module
        with _jobs_db([]) as db:
            rc, out, _err = self.call(_restart_info(), ["--json",
                                                       "--jobs-db", db])
        self.assertEqual(rc, 3)
        self.assertEqual(
            out,
            '{"pid": 1, "started_at": "2026-11-13T05:00:23",'
            ' "checked_at": "2026-11-18T12:00:00",'
            ' "latest_file": "backend/job_defs.py",'
            ' "latest_mtime": "2026-11-18T11:55:58",'
            ' "stale": ["backend/job_defs.py"], "up_to_date": false,'
            ' "verdict": "restart"}\n')
        payload = json.loads(out)
        self.assertEqual(list(payload), list(module.JSON_KEYS))
        self.assertEqual(len(payload), 8)
        self.assertNotIn("job_guard", payload)


class RestartGuardRunningJobTest(RestartGuardCase):
    """库里 ``status='running'`` 的行是最硬的证据：此刻重启必然腰斩它。"""

    def test_running_row_blocks_with_rc4(self):
        with _jobs_db([_row("post_market_data", "running")]) as db:
            rc, out, err = self.call(_restart_info(), ["--jobs-db", db])
        self.assertEqual(rc, 4)
        self.assertEqual(err, "")
        self.assertIn("有任务正在运行", out)
        lines = out.rstrip("\n").split("\n")
        self.assertEqual(len(lines), 5)
        self.assertEqual(lines[-1], BUSY_LINE)
        self.assertEqual(lines[-2], "建议：docker restart quant-scheduler")
        # 原有四行一个字节都不动，只是尾巴多一行
        self.assertTrue(out.startswith(self.restart_text() + "\n"))

    def test_running_row_json_has_job_guard(self):
        module = self.module
        with _jobs_db([_row("post_market_data", "running")]) as db:
            rc, out, _err = self.call(_restart_info(), ["--json",
                                                       "--jobs-db", db])
        self.assertEqual(rc, 4)
        payload = json.loads(out)
        self.assertEqual(list(payload), list(module.JSON_KEYS) + ["job_guard"])
        self.assertEqual(len(payload), 9)
        self.assertIs(payload["job_guard"]["active"], True)
        self.assertEqual(payload["job_guard"]["job"], "post_market_data")
        self.assertEqual(payload["job_guard"]["reason"],
                         "有任务正在运行：post_market_data")
        self.assertEqual(list(payload["job_guard"]),
                         ["active", "reason", "job"])
        # 原有 8 键的序列化字节不变，只是在右花括号前插了一段尾巴
        self.assertTrue(out.startswith(
            module.format_json(_restart_info())[:-1] + ', "job_guard": '))

    def test_running_row_wins_over_window(self):
        """顺序即证据强弱：有 running 行时不该再拿窗口说事。"""
        with _jobs_db([_row("post_market_data", "running")]) as db:
            rc, out, _err = self.call(_restart_info(), ["--json",
                                                       "--jobs-db", db],
                                      window=WINDOW)
        self.assertEqual(rc, 4)
        guard = json.loads(out)["job_guard"]
        self.assertEqual(guard["reason"], "有任务正在运行：post_market_data")
        self.assertTrue(out.count("调度窗口") == 0)

    def test_finished_rows_do_not_block(self):
        """success/failed/pending 都不是 running：照旧 rc=3。"""
        rows = [
            _row("post_market_data", "success", "2026-11-19T15:25:00"),
            _row("close_price_sync", "failed", "2026-11-20T15:05:00"),
            _row("daily_report", "pending", "2026-11-20T17:00:00"),
        ]
        info = _restart_info()
        with _jobs_db(rows) as db:
            rc, out, err = self.call(info, ["--jobs-db", db])
        self.assert_silent_success(rc, out, err, info)

    def test_running_row_without_job_id_uses_job_name(self):
        module = self.module
        ddl = ("CREATE TABLE scheduled_job_runs (run_id TEXT PRIMARY KEY,"
               " job_name TEXT, status TEXT, started_at TEXT)")
        with _jobs_db(ddl=ddl, insert=_insert_job_name_only) as db:
            rc, out, _err = self.call(_restart_info(), ["--json",
                                                       "--jobs-db", db])
        self.assertEqual(rc, 4)
        guard = json.loads(out)["job_guard"]
        self.assertEqual(guard["job"], "dependency_preflight")
        self.assertEqual(guard["reason"], "有任务正在运行：dependency_preflight")
        self.assertEqual(module.JSON_KEYS[-1], "verdict")  # 键序没被改动

    def test_running_row_without_any_name_uses_placeholder(self):
        ddl = ("CREATE TABLE scheduled_job_runs (run_id TEXT PRIMARY KEY,"
               " status TEXT)")
        with _jobs_db(ddl=ddl, insert=_insert_nameless) as db:
            rc, out, _err = self.call(_restart_info(), ["--json",
                                                       "--jobs-db", db])
        self.assertEqual(rc, 4)
        guard = json.loads(out)["job_guard"]
        self.assertIsNone(guard["job"])
        self.assertEqual(guard["reason"], "有任务正在运行：未知任务")

    def test_force_ignores_running_row(self):
        info = _restart_info()
        with _jobs_db([_row("post_market_data", "running")]) as db:
            rc, out, err = self.call(info, ["--jobs-db", db, "--force"])
        self.assert_silent_success(rc, out, err, info)
        self.assertNotIn("job_guard", out)

    def test_no_job_guard_skips_guard_entirely(self):
        """``--no-job-guard`` 连库都不碰（CI 里没有任务库）。"""
        module = self.module
        with _jobs_db([_row("post_market_data", "running")]) as db, \
                self.rig(_restart_info()), \
                patch.object(module, "check_job_guard", Mock()) as guard:
            rc, out, err = _run(module, ["--no-job-guard", "--jobs-db", db])
        self.assertEqual(rc, 3)
        self.assertEqual(err, "")
        self.assertEqual(out, module.format_text(_restart_info()) + "\n")
        guard.assert_not_called()


class RestartGuardWindowTest(RestartGuardCase):
    """台账里没有 running 行时，退一步看时刻表窗口。"""

    def test_window_hit_blocks_with_rc4(self):
        info = _restart_info()
        with _jobs_db([]) as db:
            rc, out, err = self.call(info, ["--jobs-db", db], window=WINDOW)
        self.assertEqual(rc, 4)
        self.assertEqual(err, "")
        self.assertIn("调度窗口", out)
        lines = out.rstrip("\n").split("\n")
        self.assertEqual(len(lines), 5)
        self.assertEqual(lines[-1], WINDOW_LINE)

    def test_window_hit_json_has_job_guard(self):
        with _jobs_db([]) as db:
            rc, out, _err = self.call(_restart_info(), ["--json",
                                                        "--jobs-db", db],
                                      window=WINDOW)
        self.assertEqual(rc, 4)
        guard = json.loads(out)["job_guard"]
        self.assertIs(guard["active"], True)
        self.assertEqual(guard["job"], "post_market_data")
        self.assertIn("调度窗口", guard["reason"])
        self.assertIn("post_market_data", guard["reason"])

    def test_window_uses_frozen_now_and_window_fields(self):
        """``now`` 来自 ``datetime.now()``，窗口三字段原样传给排版函数。"""
        with _jobs_db([]) as db:
            with self.rig(_restart_info(), window=WINDOW) as window_mod:
                rc, _out, _err = _run(self.module, ["--jobs-db", db])
        self.assertEqual(rc, 4)
        window_mod.window_for.assert_called_once()
        self.assertEqual(window_mod.window_for.call_args[0][0], NOW)
        window_mod.format_window_line.assert_called_once_with(
            "post_market_data", "15:10", "15:40")

    def test_window_line_failure_falls_back(self):
        """排版函数抛异常也要拦住：换成自带的那句话，不改变 rc。"""
        with _jobs_db([]) as db:
            rc, out, err = self.call(_restart_info(), ["--jobs-db", db],
                                     window=WINDOW,
                                     line_error=RuntimeError("boom"))
        self.assertEqual(rc, 4)
        self.assertEqual(err, "")
        last = out.rstrip("\n").split("\n")[-1]
        self.assertIn("调度窗口", last)
        self.assertIn("post_market_data", last)

    def test_window_lookup_failure_degrades(self):
        """``window_for`` 抛异常 = 窗口未知 = 放行（否则体检命令不可用）。"""
        info = _restart_info()
        with _jobs_db([]) as db:
            rc, out, err = self.call(info, ["--jobs-db", db],
                                     window_error=RuntimeError("boom"))
        self.assert_silent_success(rc, out, err, info)

    def test_non_dict_window_degrades(self):
        info = _restart_info()
        with _jobs_db([]) as db:
            rc, out, err = self.call(info, ["--jobs-db", db],
                                     window="not-a-window")
        self.assert_silent_success(rc, out, err, info)

    def test_no_window_keeps_restart_bytes(self):
        """守卫真的跑了（window_for 被调用），只是没命中：输出不变。"""
        info = _restart_info()
        with _jobs_db([]) as db:
            with self.rig(info) as window_mod:
                rc, out, err = _run(self.module, ["--jobs-db", db])
        self.assert_silent_success(rc, out, err, info)
        window_mod.window_for.assert_called_once()

    def test_force_ignores_window(self):
        info = _restart_info()
        with _jobs_db([]) as db:
            rc, out, err = self.call(info, ["--jobs-db", db, "--force"],
                                     window=WINDOW)
        self.assert_silent_success(rc, out, err, info)


class RestartGuardDegradeTest(RestartGuardCase):
    """查不到东西时放行：绝不抛栈、绝不改退出码。"""

    def test_missing_jobs_db_is_silent_rc3(self):
        info = _restart_info()
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "no-such.sqlite3")
            rc, out, err = self.call(info, ["--jobs-db", missing])
            self.assertFalse(os.path.exists(missing))  # 只读：不会顺手建库
        self.assert_silent_success(rc, out, err, info)

    def test_missing_jobs_db_ignores_schedule_window(self):
        """没有任务库 = 这台机器没在跑调度，窗口再对也不拦（开发机/CI 不被误伤）。

        这是对「必须存在 ``data/scheduler.sqlite3`` 才看时间窗口」这条门槛的
        直接断言：否则在 15:25 这个时段跑一遍本机单测，就会莫名其妙变成 rc=4。
        """
        info = _restart_info()
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "no-such.sqlite3")
            with _inject_window(window=WINDOW):
                rc, out, err = self.call(info, ["--jobs-db", missing])
        self.assert_silent_success(rc, out, err, info)

    def test_jobs_db_without_table_degrades(self):
        info = _restart_info()
        with _jobs_db([], ddl="") as db:  # 空库：没有 scheduled_job_runs
            rc, out, err = self.call(info, ["--jobs-db", db])
        self.assert_silent_success(rc, out, err, info)

    def test_jobs_db_that_is_not_sqlite_degrades(self):
        info = _restart_info()
        with tempfile.TemporaryDirectory() as tmp:
            bogus = os.path.join(tmp, "scheduler.sqlite3")
            with open(bogus, "wb") as handle:
                handle.write(b"this is definitely not a sqlite file\n" * 8)
            rc, out, err = self.call(info, ["--jobs-db", bogus])
        self.assert_silent_success(rc, out, err, info)

    def test_job_window_import_error_degrades(self):
        info = _restart_info()
        with _jobs_db([]) as db:
            with self.rig(info) as _window_mod:
                with patch.object(importlib, "import_module",
                                  _blocking(JOB_WINDOW_NAME)):
                    rc, out, err = _run(self.module, ["--jobs-db", db])
        self.assert_silent_success(rc, out, err, info)

    def test_job_window_absent_degrades(self):
        info = _restart_info()
        with _jobs_db([]) as db:
            rc, out, err = self.call(info, ["--jobs-db", db],
                                     absent_window=True)
        self.assert_silent_success(rc, out, err, info)

    def test_schedule_spec_import_error_degrades(self):
        """时刻表取不到：连 windows 都不该算，直接放行。"""
        info = _restart_info()
        with _jobs_db([]) as db:
            with self.rig(info, window=WINDOW) as window_mod:
                with patch.object(importlib, "import_module",
                                  _blocking(SCHEDULE_SPEC_NAME)):
                    rc, out, err = _run(self.module, ["--jobs-db", db])
        window_mod.schedule_windows.assert_not_called()
        window_mod.window_for.assert_not_called()
        self.assert_silent_success(rc, out, err, info)


class RestartGuardArgsTest(RestartGuardCase):
    """参数层：两个逃生口能同时给，``--jobs-db`` 会真的传下去。"""

    def test_force_and_no_job_guard_can_be_combined(self):
        info = _restart_info()
        with _jobs_db([_row("post_market_data", "running")]) as db:
            rc, out, err = self.call(
                info, ["--jobs-db", db, "--force", "--no-job-guard"])
        self.assert_silent_success(rc, out, err, info)

    def test_defaults(self):
        args = self.module.build_parser().parse_args([])
        self.assertFalse(args.force)
        self.assertFalse(args.no_job_guard)
        self.assertEqual(args.jobs_db, "data/scheduler.sqlite3")
        self.assertEqual(args.pid, 1)

    def test_jobs_db_is_forwarded_to_guard(self):
        module = self.module
        with _jobs_db([]) as db, \
                self.rig(_restart_info()), \
                patch.object(module, "check_job_guard",
                             Mock(return_value={"active": False})) as guard:
            rc, _out, _err = _run(module, ["--jobs-db", db])
        self.assertEqual(rc, 3)
        guard.assert_called_once_with(db)

    def test_help_lists_guard_flags(self):
        rc, out, _err = self.call(_restart_info(), ["--help"])
        self.assertEqual(rc, 0)
        self.assertIn("--force", out)
        self.assertIn("--no-job-guard", out)
        self.assertIn("--jobs-db", out)
        self.assertIn("data/scheduler.sqlite3", out)

    def test_force_does_not_touch_other_verdicts(self):
        rc, out, _err = self.call(_ok_info(), ["--force"])
        self.assertEqual(rc, 0)
        self.assertEqual(out, self.module.format_text(_ok_info()) + "\n")
        rc, out, _err = self.call(_unknown_info(), ["--force"])
        self.assertEqual(rc, 1)
        self.assertEqual(out, self.module.format_text(_unknown_info()) + "\n")


if __name__ == "__main__":
    unittest.main()
