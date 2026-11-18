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

本工具只读：不重启、不写文件、不连库、不发网络请求。它把
:mod:`backend.engine.runtime_build` 的判定翻译成三/四行中文结论，并按结论
给退出码：

======  ==========================================================
退出码   含义
======  ==========================================================
0       无需重启（进程已包含最新代码）
3       需要重启（进程启动后有关键文件被改过）
1       无法判断（runtime_build 缺失、/proc 读不到等）
2       ``--pid`` 参数不合法
======  ==========================================================

rc=3 沿用仓库里 ``--require-complete-bars`` 的约定：「查出来有问题」既不是
成功也不是崩溃，调用方（CI、看门狗、部署脚本）能单独判它。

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
"""
from __future__ import annotations

import argparse
import importlib
import json
import sys
import unicodedata

#: 需要重启时建议重启的 compose 服务名（与 docker-compose.yml 一致）。
CONTAINER = "quant-scheduler"

#: 被翻译的模块；缺失/半成品时降级，不影响其它功能。
RUNTIME_BUILD_MODULE = "backend.engine.runtime_build"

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
    """CLI 参数：只有 ``--pid`` 与 ``--json``，不给运维多余旋钮。"""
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

    只输出契约里的 9 个键：``files`` 可能很大且运维只关心「哪个最新」，
    ``reason`` 是给人看的，都不进机器可读输出。
    """
    source = info if isinstance(info, dict) else {}
    payload = {key: source.get(key) for key in JSON_KEYS}
    stale = payload.get("stale")
    payload["stale"] = list(stale) if isinstance(stale, (list, tuple)) else []
    if not isinstance(payload.get("up_to_date"), bool):
        payload["up_to_date"] = None
    return json.dumps(payload, ensure_ascii=False)


def main(argv: list[str] | None = None) -> int:
    """入口：返回退出码（0/3/1/2），不在这里 ``sys.exit``。

    ``--help`` 仍会让 argparse 走 ``SystemExit(0)``，这里接住并转成返回值，
    保证 ``main()`` 对调用方永远是「返回 int」，测试也不必接异常。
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
    if args.json:
        print(format_json(info))
    else:
        print(format_text(info))
    return EXIT_CODES.get(info.get("verdict"), EXIT_UNKNOWN)


if __name__ == "__main__":
    raise SystemExit(main())
