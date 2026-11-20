# -*- coding: utf-8 -*-
"""检查调度器进程里跑的是不是最新代码（只读，不重启任何东西）。

为什么需要
----------
生产容器把仓库 bind mount 进去，改文件**不会**重启
``python -m backend.scheduler_service``（PID 1）。2026-11-18 发现调度器已经
5 天没重启：那 5 天合并的深度跳过闸门、三行日报等改动一行都没生效，而监控
全是绿的 —— 进程还活着，只是跑的是旧代码。容器是精简镜像，**没有 git、
没有 ps**，唯一可靠的启动时间信号是 ``/proc/<pid>`` 目录的 mtime（内核在
创建进程时建这个目录，之后不再动它）。

本工具只读：不重启、不写文件、不发网络请求。它把
:mod:`backend.engine.runtime_build` 的判定翻译成三/四行中文结论，并按结论
给退出码：

======  ==========================================================
退出码   含义
======  ==========================================================
0       无需重启（进程已包含最新代码）
3       需要重启（进程启动后有关键文件被改过）
4       需要重启，但守卫拦下了（有任务在跑 / 正在调度窗口内）
1       无法判断（runtime_build 缺失、/proc 读不到等）
2       ``--pid`` 参数不合法
======  ==========================================================

rc=3 沿用仓库里 ``--require-complete-bars`` 的约定：「查出来有问题」既不是
成功也不是崩溃，调用方（CI、看门狗、部署脚本）能单独判它。

重启前的窗口守卫（2026-11-20 加）
--------------------------------
出过事：重启时恰好有调度任务在跑（``post_market_data`` 15:25），进程被
腰斩，重启后那条记录被标成 ``StaleRun`` 失败。所以「确实需要重启」不再
等于「立刻重启」—— 判定为 restart 之后还要过一道守卫：

1. 先看任务库（``--jobs-db``，默认 ``data/scheduler.sqlite3``）里有没有
   ``status='running'`` 的行：有就说明此刻重启必然打断它；
2. 再看时刻表窗口：用 :mod:`backend.engine.job_window` 算 ``now`` 是否落在
   某个任务的时间窗内（前后各留余量）。

任一命中 → 打印原因并返回 :data:`EXIT_BUSY` (4)，调用方据此延后重启。
**守卫查不到东西时一律放行**（``job_window`` / ``schedule_spec`` 没落地、
sqlite 读失败、文件不存在……都只当「没有证据」）：这是运维在事故现场敲的
第一条命令，不能因为守卫自己读不到库就变得不可用。``--force``（明知在窗口
内也要重启）与 ``--no-job-guard``（CI 里完全不查）回到原来的 rc=3。

为什么不在本模块里自己读 /proc
------------------------------
启动时间、文件 mtime、哪些文件算「关键」都由
:mod:`backend.engine.runtime_build` 统一负责（``DEFAULT_TRACKED`` 与
``build_status`` 的字段口径）。调度器启动时也调它记日志 —— 两处必须同一个
口径，否则「日志说陈旧、体检说干净」会让人更不敢信。该模块尚未落地时本工具
**优雅降级**：打印「无法判断（runtime_build 不可用）」并返回 rc=1，绝不抛栈
（这是运维在事故现场敲的第一条命令，不能自己先炸）。

用法::

    python -m backend.scripts.restart_check             # 文本
    python -m backend.scripts.restart_check --json      # 机器可读
    python -m backend.scripts.restart_check --pid 42    # 查别的进程（测试/旁路）
    python -m backend.scripts.restart_check --force     # 忽略守卫，照旧 rc=3
    python -m backend.scripts.restart_check --no-job-guard --jobs-db d.sqlite3
"""
from __future__ import annotations

import argparse
import importlib
import json
import sqlite3
import sys
import unicodedata
from datetime import datetime
from pathlib import Path

#: 需要重启时建议重启的 compose 服务名（与 docker-compose.yml 一致）。
CONTAINER = "quant-scheduler"

#: 被翻译的模块；缺失/半成品时降级，不影响其它功能。
RUNTIME_BUILD_MODULE = "backend.engine.runtime_build"

#: 调度窗口守卫依赖的时刻表模块；缺失/导入失败只表示「窗口未知」。
JOB_WINDOW_MODULE = "backend.engine.job_window"

#: 调度时刻表（唯一真相）；守卫只读它的 ``DEFAULT_SCHEDULE``。
SCHEDULE_SPEC_MODULE = "backend.schedule_spec"

#: 任务库默认位置；相对当前工作目录（容器里就是仓库根）。
DEFAULT_JOBS_DB = "data/scheduler.sqlite3"

#: 守卫拦下重启时兜底的一句话（拿不到窗口细节、或 running 行没名字时用）。
JOB_BUSY_LINE = "当前有任务正在运行，重启会打断它"

#: 库里有 running 行、但行里既没 ``job_id`` 也没 ``job_name`` 时的占位。
UNKNOWN_JOB = "未知任务"

#: 打开任务库时最多等多久（秒）：守卫是重启前最后一步，不能在库锁上挂住。
JOBS_DB_TIMEOUT = 2.0

#: 文本输出的显示宽度上限（终端列数，CJK 算 2 列）。
MAX_LINE_WIDTH = 100

#: ``--json`` 的键序（契约的一部分，jq/脚本按位置取字段也稳）。
JSON_KEYS = (
    "pid",
    "started_at",
    "checked_at",
    "latest_file",
    "latest_mtime",
    "stale",
    "up_to_date",
    "verdict",
)

EXIT_OK = 0
EXIT_UNKNOWN = 1
EXIT_USAGE = 2
EXIT_RESTART = 3
#: 确实需要重启，但此刻有任务在跑 / 正在调度窗口内：守卫拒绝。
#: ``--force`` 与 ``--no-job-guard`` 都能绕过它回到 :data:`EXIT_RESTART`。
EXIT_BUSY = 4

#: verdict → 退出码；表里没有的一律按「无法判断」处理。
EXIT_CODES = {"ok": EXIT_OK, "restart": EXIT_RESTART}


def _load_runtime_build():
    """取 ``backend.engine.runtime_build``；缺失或导入失败返回 ``None``。

    用 :func:`importlib.import_module` 而不是 ``from backend.engine import
    runtime_build``：前者先查 ``sys.modules`` 里的全名，测试注入替身后一定
    命中；后者会优先取父包上的同名属性，真模块被同一进程 import 过之后就会
    绕过替身（``test_job_defs_shadow`` 里踩过这个坑）。生产行为两者相同。

    任何异常都吞掉：模块没写完、语法错、导入期缺依赖，都只是「无法判断」，
    不能让体检命令自己抛栈。
    """
    try:
        return importlib.import_module(RUNTIME_BUILD_MODULE)
    except Exception:  # noqa: BLE001 - 缺失/半成品一律降级，绝不抛栈
        return None


class RestartCheckUsageError(Exception):
    """命令行参数错误；由 :func:`main` 转成 rc=2 的中文提示。"""


class RestartCheckParser(argparse.ArgumentParser):
    """把 argparse 的 ``error()`` 改成抛异常，让 :func:`main` 能返回 2。

    默认实现会 ``sys.exit(2)``，那样 ``main(argv) -> int`` 的约定就断了，测试
    也只能断言 ``SystemExit``；改抛异常后参数错误仍是 rc=2，中文提示由
    :func:`main` 统一打印。
    """

    def error(self, message):
        raise RestartCheckUsageError(message)


def _positive_pid(raw: str) -> int:
    """``--pid`` 的类型转换：只接受正整数，错误信息带原值。

    不用 ``type=int`` 是因为 ``--pid 0`` / ``--pid -1`` 能过 int 但毫无意义；
    容器里的调度器是 PID 1，非正数一定是敲错了。
    """
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"PID 必须是正整数，收到 {raw!r}") from None
    if value <= 0:
        raise argparse.ArgumentTypeError(f"PID 必须是正整数，收到 {raw!r}")
    return value


def build_parser() -> argparse.ArgumentParser:
    """CLI 参数：查什么（``--pid``）、怎么打印（``--json``）、要不要过守卫。

    守卫的三个旋钮默认都朝「安全」那一侧：查库、查时刻表，命中就拒绝。
    ``--force`` 是运维现场「我知道有任务在跑，但我必须现在重启」的出口；
    ``--no-job-guard`` 是 CI / 沙箱里「任务库和时刻表都不存在」的出口。
    """
    parser = RestartCheckParser(
        prog="python -m backend.scripts.restart_check",
        description="检查调度器进程是否已包含最新代码（只读，不重启任何东西）",
    )
    parser.add_argument(
        "--pid", type=_positive_pid, default=1, metavar="PID",
        help="要检查的进程号（默认 1，即容器里的 scheduler_service）")
    parser.add_argument(
        "--json", action="store_true",
        help="输出单行 JSON（键序固定，便于 jq / 脚本消费）")
    parser.add_argument(
        "--force", action="store_true",
        help="需要重启时不查调度任务，直接返回 3（明知在窗口内也要重启）")
    parser.add_argument(
        "--no-job-guard", dest="no_job_guard", action="store_true",
        help="完全不查任务库与时刻表（CI 用，等价于 --force 的效果）")
    parser.add_argument(
        "--jobs-db", default=DEFAULT_JOBS_DB, metavar="PATH",
        help=f"调度任务库（sqlite）路径，默认 {DEFAULT_JOBS_DB}")
    return parser


def _empty_info(pid: int) -> dict:
    """``collect`` 的初值：在拿到任何外部数据前就是「无法判断」。"""
    return {
        "pid": pid,
        "started_at": None,
        "checked_at": None,
        "files": {},
        "stale": [],
        "up_to_date": None,
        "latest_file": None,
        "latest_mtime": None,
        "verdict": "unknown",
        "reason": "runtime_build 不可用",
    }


def _normalize_status(pid: int, status: dict) -> dict:
    """把 ``build_status`` 的返回值收进本工具的 info 形状。

    只做类型收口，不改判定：字段缺失/类型不对一律当「没有」，避免坏数据让
    文本输出出现 ``None`` 或比较两个不可比的字符串。``pid`` 以模块返回的为准
    （它会回显实际检查的进程），但非法值退回命令行传入的 pid。
    """
    info = _empty_info(pid)

    status_pid = status.get("pid")
    if (isinstance(status_pid, int) and not isinstance(status_pid, bool)
            and status_pid > 0):
        info["pid"] = status_pid

    for key in ("started_at", "checked_at"):
        value = status.get(key)
        if isinstance(value, str) and value:
            info[key] = value

    raw_files = status.get("files")
    files: dict[str, str] = {}
    if isinstance(raw_files, dict):
        for path, mtime in raw_files.items():
            if isinstance(path, str) and path and isinstance(mtime, str) and mtime:
                files[path] = mtime
    info["files"] = files

    raw_stale = status.get("stale")
    if isinstance(raw_stale, (list, tuple)):
        info["stale"] = [item for item in raw_stale
                         if isinstance(item, str) and item]

    up_to_date = status.get("up_to_date")
    if isinstance(up_to_date, bool):
        info["up_to_date"] = up_to_date

    if files:
        # ISO 时间串按字典序比较即按时间比较；同秒时再用路径兜底，
        # 保证「最新改动」在同一份数据上每次都指向同一个文件。
        latest_file, latest_mtime = max(
            files.items(), key=lambda item: (item[1], item[0]))
        info["latest_file"] = latest_file
        info["latest_mtime"] = latest_mtime

    return info


def _decide(info: dict) -> dict:
    """按证据强弱下结论：读不到启动时间 > 明确陈旧 > 明确干净 > 其余。

    「干净」还必须真的扫到过文件：``runtime_build.build_status`` 约定
    ``files`` 为空时 ``up_to_date`` 也算 True（一个文件都没跟踪到，自然没有
    文件比进程新）。对状态端点这是合理的，对体检命令却是假阴性：挂载目录
    不对 / 跑错工作目录时，工具会信誓旦旦地说「进程已包含最新代码」。所以
    这里把「零证据」降级成 unknown，让运维先确认运行位置。
    """
    if info["started_at"] is None:
        info["reason"] = f"读不到 /proc/{info['pid']} 的启动时间"
    elif info["up_to_date"] is False or info["stale"]:
        info["verdict"] = "restart"
        info["reason"] = None
    elif info["up_to_date"] is True:
        if info["files"]:
            info["verdict"] = "ok"
            info["reason"] = None
        else:
            info["reason"] = "没有扫到被跟踪的代码文件（请在仓库根目录运行）"
    else:
        info["reason"] = "没有可比较的代码改动时间"
    return info


def collect(pid: int = 1, *, proc_root: str = "/proc", root: str = ".",
            paths=None) -> dict:
    """收集一次体检结果；**永不抛异常**（读不到就返回 ``verdict="unknown"``）。

    Args:
        pid: 进程号；生产是容器里的 1。
        proc_root: ``/proc`` 的替身根（测试用临时目录）。
        root: 仓库根；传给 ``build_status`` 的相对路径都相对它解析。
        paths: 要跟踪的路径；``None`` 表示用
            :data:`backend.engine.runtime_build.DEFAULT_TRACKED`（不在本模块
            复制一份默认值，避免两处口径漂移）。

    Returns:
        与 ``build_status`` 同构的 dict，另加 ``files`` / ``latest_file`` /
        ``latest_mtime`` / ``verdict`` / ``reason``。``verdict`` 为
        ``"restart" | "ok" | "unknown"``；``reason`` 只在 unknown 时非空，
        是给人看的一句中文原因（不进 ``--json``）。
    """
    info = _empty_info(pid)
    module = _load_runtime_build()
    if module is None:
        return info  # reason 初值就是「runtime_build 不可用」

    kwargs = {"pid": pid, "root": root, "proc_root": proc_root}
    if paths is not None:
        kwargs["paths"] = paths

    try:
        status = module.build_status(**kwargs)
    except Exception:  # noqa: BLE001 - 诊断命令不抛栈，坏了我只会说「读不到」
        info["reason"] = "runtime_build 读取失败"
        return info
    if not isinstance(status, dict):
        info["reason"] = "runtime_build 读取失败"
        return info

    return _decide(_normalize_status(pid, status))


def _char_width(char: str) -> int:
    """单个字符的终端宽度；全角/宽字符算 2 列（与仓库其他报表一致）。"""
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _display_width(text: str) -> int:
    """字符串的显示宽度（CJK 算 2）；不是 ``len``。"""
    return sum(_char_width(char) for char in text)


def _fit(line: str, width: int = MAX_LINE_WIDTH) -> str:
    """压成单行并保证显示宽度 ``<= width``（超宽用 ``…`` 收尾）。

    两条防线：``" ".join(split())`` 压掉换行/制表符（坏路径名不能把一行结论
    撑成两行），再按显示宽度截断。CJK 算 2 列，截断后 ``len`` 也必然 ``<=
    width`` —— 两种量法都不会超。
    """
    text = " ".join(str(line).split())
    if _display_width(text) <= width:
        return text
    if width < 2:
        return "-"
    budget = width - 1
    kept: list[str] = []
    used = 0
    for char in text:
        size = _char_width(char)
        if used + size > budget:
            break
        kept.append(char)
        used += size
    return "".join(kept) + "…"


def _process_line(info: dict) -> str:
    """第一行：进程号 + 启动时间（读不到时明说，不编一个时间）。"""
    pid = info.get("pid")
    started_at = info.get("started_at")
    if isinstance(started_at, str) and started_at:
        return f"进程：PID {pid} 启动于 {started_at}"
    return f"进程：PID {pid} 启动时间未知"


def _code_line(info: dict) -> str:
    """第二行：最新被改的文件与时间；一个文件都没读到就写「未知」。"""
    mtime = info.get("latest_mtime")
    path = info.get("latest_file")
    if isinstance(mtime, str) and mtime:
        if isinstance(path, str) and path:
            return f"代码：最新改动 {mtime}（{path}）"
        return f"代码：最新改动 {mtime}"
    return "代码：最新改动未知"


def _conclusion_line(info: dict) -> str:
    """第三行：结论。restart 时带文件数，ok/unknown 用固定措辞。"""
    verdict = info.get("verdict")
    if verdict == "restart":
        stale = info.get("stale") or []
        if stale:
            return (f"结论：需要重启 {CONTAINER}"
                    f"（{len(stale)} 个文件在进程启动后被修改）")
        return f"结论：需要重启 {CONTAINER}（代码早于进程启动）"
    if verdict == "ok":
        return "结论：无需重启（进程已包含最新代码）"
    reason = info.get("reason")
    reason = reason if isinstance(reason, str) and reason else "无法判断"
    return f"结论：无法判断（{reason}）"


def format_text(info: dict) -> str:
    """渲染 3 行（需要重启时 4 行）中文结论；每行显示宽度 ``<= 100``。

    示例::

        进程：PID 1 启动于 2026-11-13T05:00:23
        代码：最新改动 2026-11-18T11:55:58（backend/job_defs.py）
        结论：需要重启 quant-scheduler（3 个文件在进程启动后被修改）
        建议：docker restart quant-scheduler

    无「建议」行就是不用动 —— 「无需重启」与「无法判断」都只给三行，避免
    运维把「读不到」误看成「要重启」。
    """
    source = info if isinstance(info, dict) else {}
    lines = [
        _process_line(source),
        _code_line(source),
        _conclusion_line(source),
    ]
    if source.get("verdict") == "restart":
        lines.append(f"建议：docker restart {CONTAINER}")
    return "\n".join(_fit(line) for line in lines)


def format_json(info: dict) -> str:
    """单行 JSON，键序固定为 :data:`JSON_KEYS`。

    只输出契约里的 8 个键（守卫触发时由 :func:`format_json_with_guard` 在
    末尾追加第 9 个 ``job_guard``）：``files`` 可能很大且运维只关心「哪个
    最新」，``reason`` 是给人看的，都不进机器可读输出。
    """
    source = info if isinstance(info, dict) else {}
    payload = {key: source.get(key) for key in JSON_KEYS}
    stale = payload.get("stale")
    payload["stale"] = list(stale) if isinstance(stale, (list, tuple)) else []
    if not isinstance(payload.get("up_to_date"), bool):
        payload["up_to_date"] = None
    return json.dumps(payload, ensure_ascii=False)


def _guard_active(guard) -> bool:
    """守卫是否真的拦下了这次重启；只有 ``active is True`` 才算。

    ``None`` / 非 dict / ``active`` 是字符串 ``"true"`` 都不算 —— 宁可放行，
    也不要把一次读不到当成「有任务在跑」。
    """
    return isinstance(guard, dict) and guard.get("active") is True


def _guard_payload(guard: dict) -> dict:
    """``--json`` 里的 ``job_guard`` 三键（键序固定：active → reason → job）。"""
    reason = guard.get("reason")
    job = guard.get("job")
    return {
        "active": True,
        "reason": reason if isinstance(reason, str) and reason
        else JOB_BUSY_LINE,
        "job": job if isinstance(job, str) and job else None,
    }


def format_text_with_guard(info: dict, guard: dict | None = None) -> str:
    """``format_text`` + 守卫触发时在**最后**追加一行原因。

    未触发守卫时原样返回 :func:`format_text` —— 守卫不该让原有三/四行的
    任何一个字节发生变化（脚本/监控按行取字段的不能被打乱）。追加行同样过
    :func:`_fit`：窗口行里就算带了奇怪的任务名也不会撑成两行。
    """
    text = format_text(info)
    if not _guard_active(guard):
        return text
    line = guard.get("line")
    line = line if isinstance(line, str) and line.strip() else JOB_BUSY_LINE
    return f"{text}\n{_fit(line)}"


def format_json_with_guard(info: dict, guard: dict | None = None) -> str:
    """``format_json`` + 守卫触发时在**末尾**追加 ``job_guard`` 键。

    未触发时原样返回 :func:`format_json`（键序与字节都不动）。触发时只做
    字符串拼接而不是 ``json.loads`` / ``dumps`` 一轮：原有 8 个键的序列化
    结果因此一个字节都不会变，只是在右花括号前多一段尾巴。
    """
    payload = format_json(info)
    if not _guard_active(guard):
        return payload
    tail = json.dumps(_guard_payload(guard), ensure_ascii=False)
    return payload[:-1] + ', "job_guard": ' + tail + "}"


def _load_job_window():
    """取 ``backend.engine.job_window``；缺失/导入失败返回 ``None``。

    与 :func:`_load_runtime_build` 同一个理由用 ``importlib``：测试往
    ``sys.modules`` 注入替身时一定命中。该模块由另一个任务维护，此刻可能
    还没落地 —— 守卫只能因此「窗口未知」，不能因此抛栈。
    """
    try:
        return importlib.import_module(JOB_WINDOW_MODULE)
    except Exception:  # noqa: BLE001 - 窗口模块缺失一律降级
        return None


def _load_schedule() -> dict | None:
    """取 ``backend.schedule_spec.DEFAULT_SCHEDULE``；取不到返回 ``None``。

    时刻表是「唯一真相」，本模块不复制一份默认值（两处口径必然漂移）。
    导入失败或形状不对都只表示「算不了窗口」。
    """
    try:
        module = importlib.import_module(SCHEDULE_SPEC_MODULE)
        schedule = getattr(module, "DEFAULT_SCHEDULE", {})
    except Exception:  # noqa: BLE001 - 时刻表缺失一律降级
        return None
    return schedule if isinstance(schedule, dict) else None


def _job_label(row: dict) -> str | None:
    """running 行的任务名：优先 ``job_id``，退回 ``job_name``。

    不同部署的台账 schema 不完全一样（有的只有 ``job_name``），取不到就返回
    ``None``，由调用方换成 :data:`UNKNOWN_JOB` 占位 —— 名字缺失不该让守卫
    从「拦住」变成「放行」。
    """
    for key in ("job_id", "job_name"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _running_job(jobs_db: str) -> str | None:
    """任务库里第一条 ``status='running'`` 的任务名；没有/读不到返回 ``None``。

    只读 URI（``file:...?mode=ro``）+ ``timeout=2``：绝不写库、绝不在库锁上
    挂住。文件不存在、没有 ``scheduled_job_runs`` 表、schema 不同、sqlite
    报错，全部静默降级成「没有 running 任务」—— 守卫查不到东西时放行。

    用 ``SELECT *`` 而不是点名 ``job_id, started_at``：多点一列不存在的列
    会让整条查询报错，从而把真正的 running 任务漏掉；``SELECT *`` 只要求
    ``status`` 这一列存在。
    """
    try:
        uri = Path(str(jobs_db)).expanduser().resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=JOBS_DB_TIMEOUT)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            row = conn.execute(
                "SELECT * FROM scheduled_job_runs"
                " WHERE status = 'running' LIMIT 1").fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - 库读不到一律当「没有 running 任务」
        return None
    if row is None:
        return None
    return _job_label(dict(row)) or UNKNOWN_JOB


def _jobs_db_present(jobs_db: str) -> bool:
    """任务库文件是否存在；存在才说明这台机器真的在跑调度。

    窗口守卫只对「本机有调度器」有意义：开发机、CI、临时容器里没有
    ``data/scheduler.sqlite3``，此刻就算落在 15:25 的窗口上也打断不了任何
    东西。以文件存在为门槛，既避免误拦，也让不带库的环境（本地跑单测）
    永远得到与旧版一致的 rc=3。
    """
    try:
        return Path(str(jobs_db)).expanduser().is_file()
    except Exception:  # noqa: BLE001 - 路径异常也当「没有库」
        return False


def _active_window(now) -> dict | None:
    """``now`` 落在某个调度窗口内时返回 ``{job, start, end, line}``，否则 None。

    三重降级：``job_window`` 没落地、``schedule_spec`` 取不到、窗口函数抛
    异常或返回形状不对，一律当「窗口未知」（返回 ``None`` = 不触发守卫）。
    ``schedule_windows`` 的 ``slack_minutes`` 用它自己的默认值（15 分钟），
    本模块不覆盖 —— 窗口宽度是时刻表的属性，不该在这里另立一份。
    """
    module = _load_job_window()
    if module is None:
        return None
    schedule = _load_schedule()
    if schedule is None:
        return None
    try:
        windows = module.schedule_windows(schedule)
        window = module.window_for(now, windows)
    except Exception:  # noqa: BLE001 - 时刻表算不出来一律当「窗口未知」
        return None
    if not isinstance(window, dict):
        return None

    job = window.get("job")
    job = job.strip() if isinstance(job, str) and job.strip() else None
    start, end = window.get("start"), window.get("end")
    try:
        line = module.format_window_line(job, start, end)
    except Exception:  # noqa: BLE001 - 排版失败用兜底一句话，不拦着守卫
        line = None
    if not isinstance(line, str) or not line.strip():
        line = f"调度窗口：{job or UNKNOWN_JOB} 正在窗口内，重启会打断它"
    return {"job": job, "start": start, "end": end, "line": line}


def check_job_guard(jobs_db: str = DEFAULT_JOBS_DB, *, now=None) -> dict:
    """重启前的窗口守卫：返回 ``{active, reason, job, line}`` 四键判定。

    只在 :func:`collect` 已经判定 ``verdict == "restart"`` 之后调用：守卫要
    回答的不是「要不要重启」，而是「**现在**能不能重启」。顺序即证据强弱：

    1. 库里有 ``status='running'`` 的行 —— 此刻重启必然腰斩它（生产事故就是
       这么来的：``post_market_data`` 被重启打断，记录被标成 ``StaleRun``）；
    2. 否则看 ``now`` 是否落在时刻表窗口内 —— 任务可能刚起步或正在收尾，
       台账上却还没有 running 行。

    ``now`` 为 ``None`` 时用 :func:`datetime.now`（本地时区，与时刻表同口径）。
    任何一步查不到都只意味着「这一步没有证据」：守卫的最后一道原则是
    **查不到就放行**，绝不能把体检命令变成不可用。

    时间窗口这一支还多一道门槛：**任务库文件不存在时整支跳过**。没有库说明
    这台机器没在跑调度器，窗口再对也打断不了任何东西（开发机/CI 因此不会被
    15:25 的窗口误拦）。running 那一支本来就是读库，库不存在自然查不到。
    """
    if now is None:
        now = datetime.now()

    label = _running_job(jobs_db)
    if label is not None:
        return {
            "active": True,
            "reason": f"有任务正在运行：{label}",
            "job": None if label == UNKNOWN_JOB else label,
            "line": JOB_BUSY_LINE,
        }

    if not _jobs_db_present(jobs_db):
        return {"active": False, "reason": None, "job": None, "line": None}

    window = _active_window(now)
    if window is None:
        return {"active": False, "reason": None, "job": None, "line": None}
    return {
        "active": True,
        "reason": f"当前处于调度窗口内：{window['job'] or UNKNOWN_JOB}",
        "job": window["job"],
        "line": window["line"],
    }


def main(argv: list[str] | None = None) -> int:
    """入口：返回退出码（0/3/4/1/2），不在这里 ``sys.exit``。

    ``--help`` 仍会让 argparse 走 ``SystemExit(0)``，这里接住并转成返回值，
    保证 ``main()`` 对调用方永远是「返回 int」，测试也不必接异常。

    守卫只在 ``verdict == "restart"`` 时跑（其它结论本来就不用重启，查任务库
    纯属浪费）：命中且没给 ``--force`` / ``--no-job-guard`` 就返回
    :data:`EXIT_BUSY`，输出照旧，只在末尾多一行（文本）或一个键（JSON）。
    """
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except RestartCheckUsageError as exc:
        print(f"参数错误：{exc}", file=sys.stderr)
        return EXIT_USAGE
    except SystemExit as exc:  # --help：argparse 已经打印完帮助
        return EXIT_OK if exc.code in (0, None) else EXIT_USAGE

    info = collect(args.pid)
    guard = None
    if (info.get("verdict") == "restart"
            and not args.force and not args.no_job_guard):
        guard = check_job_guard(args.jobs_db)

    if args.json:
        print(format_json_with_guard(info, guard))
    else:
        print(format_text_with_guard(info, guard))

    if _guard_active(guard):
        return EXIT_BUSY
    return EXIT_CODES.get(info.get("verdict"), EXIT_UNKNOWN)


if __name__ == "__main__":
    raise SystemExit(main())
