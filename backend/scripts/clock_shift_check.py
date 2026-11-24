# -*- coding: utf-8 -*-
"""时钟偏移体检：把「今天」整体挪走，找出依赖今天日期的用例。

为什么要有这个工具
------------------
仓库里有一批测试的断言落在「今天」上（体检的 7 天窗口、净值缺口、日线滞后……）。
它们今天绿、换一天可能红，而且红得像代码回归。2026-11-24 用「+365 天」的手法
在 8979 条用例里查出 5 条并修好 —— 但那套手法只是一个临时脚本
（``/tmp/r7_shift_full.py``），没进仓库。也就是说「不再依赖今天」这个性质
**目前没有被守着**：下次谁又写一条 ``date.today()`` 断言，全量照样绿。

本工具把那套手法固化成一条命令，能进 CI、能进看门狗。

机制：为什么必须是子进程
------------------------
被测模块写的是 ``from datetime import date``，import 的那一刻就把类抓走了。
所以在同一个进程里 ``patch("datetime.date")`` 对它们**无效** —— 替换必须赶在
**任何模块 import 之前**。一个进程只有一次这样的机会，所以每个偏移都另起一个
干净的子进程：``python -c`` 内联脚本里先替换、再 ``unittest discover``。

为什么子进程退出码固定 0
------------------------
子进程的退出码只回答「有没有把话说完」，不回答「用例过没过」。用例失败是
**结果**，不是进程故障；``TextTestRunner`` 在 FAILED 时本来会退 1，顺着传出去
父进程就没法区分「有 3 条用例依赖今天」和「子进程崩了」。所以约定：

* 子进程：跑完 → 最后一行打印 ``CLOCK_SHIFT_RESULT <json>`` → 退 0；
  任何异常 → traceback 打到 stderr → **也退 0**（没有结果行，父进程自然记 error）；
* 父进程：只认最后一行协议 + 自己的判定表（见下）。

退出码
------
======  ==========================================================
0       所有偏移都跑完，且没有一条用例依赖今天
3       至少一条用例依赖今天（``--json`` 的 ``broken`` 里点名）
2       ``--offsets`` 等参数不合法
1       工具自身异常 / 子进程超时 / 结果行解析失败（这次体检不算数）
======  ==========================================================

``broken`` 与「子进程没跑成」同时出现时 **rc=1 优先**：那一次体检只覆盖了部分
偏移，不能拿它当「就这几条」的结论。

用法::

    python -m backend.scripts.clock_shift_check                  # 默认 +1 / +365
    python -m backend.scripts.clock_shift_check --offsets 0,-30   # 只看跨年边界
    python -m backend.scripts.clock_shift_check --json
    python -m backend.scripts.clock_shift_check --quiet           # 只留结论行

边界与已知限制
--------------
1. 只偏移 ``datetime.date``，**不偏移** ``datetime.datetime``
   （``datetime.now()`` 照旧）—— 两条时钟一起换会暴露出另一类问题，但改动的
   风险也更大（``_now_iso()`` 与 ``date.today()`` 的一致性会一起动），要单独设计；
2. ``date`` 被换成子类后，``isinstance(基类 date 实例, 新的 date)`` 恒为 False。
   这正是本工具要抓的那类写法（见 ``backend/tests/test_research.py`` 里对
   ``_weekday_calendar`` 鸭子类型的说明），不是工具的 bug；
3. 一个偏移下 **0 条用例**也算 ``ok``（rc=0）：``unittest`` 对空 suite 就是
   「Ran 0 tests / OK」。跑错目录时请先看输出里的 ``Ran`` 数字；
4. 本工具只读：不写文件、不联网、不连数据库，唯一的动作是起子进程跑测试。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import textwrap
import unicodedata

#: 默认偏移（天）。+1 抓「跨日/跨月边界」，+365 抓「今天是哪天」。
DEFAULT_OFFSETS = "1,365"

#: 传给 unittest discover 的文件名模式。
DEFAULT_PATTERN = "test_*.py"

#: 测试目录，相对当前工作目录（仓库约定在仓根跑）。
DEFAULT_START_DIR = "backend/tests"

#: discover 的顶层目录。``"."`` 让 import 名是 ``backend.tests.*``，
#: 与 README 里的全量命令 ``python -m unittest discover -s backend/tests -t .``
#: 完全一致 —— 两处口径不同会让「工具说绿、手工跑红」。
DEFAULT_TOP_LEVEL = "."

#: 单个偏移的超时（秒）。全量约 5 分钟；3600 是给慢机器 / CI 的上限。
DEFAULT_TIMEOUT = 3600

#: 子进程与父进程之间的唯一协议：最后一行以此开头，后面是单行 JSON。
RESULT_PREFIX = "CLOCK_SHIFT_RESULT "

#: 一个偏移的三种结局。``ok`` / ``failed`` 都算「跑完了」；``error`` 表示
#: 没跑成（超时、崩了、结果行解析不了），此时 ``error`` 字段带原因。
STATUS_OK = "ok"
STATUS_FAILED = "failed"
STATUS_ERROR = "error"

#: 单个偏移的字段顺序（``--json`` 契约的一部分：jq / 脚本按位置取字段也稳）。
RECORD_KEYS = ("offset", "today", "ran", "skipped", "status", "broken", "error")

#: 顶层字段顺序。
PAYLOAD_KEYS = ("offsets", "ok")

#: 全部跑通且没有 broken。
EXIT_OK = 0
#: 工具自身异常 / 子进程超时 / 结果行解析失败。
EXIT_INTERNAL = 1
#: 命令行参数不合法。
EXIT_USAGE = 2
#: 跑完了，但存在依赖今天日期的用例（与仓库里 ``restart_check`` 的 rc=3 同义）。
EXIT_BROKEN = 3

#: 文本输出的显示宽度上限（终端列数，CJK 算 2 列）。
MAX_LINE_WIDTH = 100

#: 子进程没跑成时带上的 stderr 字符数。保留**末尾**：traceback 的重点在最后。
ERROR_TAIL_CHARS = 300

#: 子进程内联脚本。它被 ``python -c`` 执行，参数依次是：
#: ``offset / start_dir / pattern / top_level``（``sys.argv[1:]``）。
#:
#: 三个关键点：
#: 1. ``_REAL_DATE`` 必须在替换**之前**抓住 —— ``today()`` 里若写
#:    ``datetime.date.today()``，那时 ``datetime.date`` 已经是子类，会无限递归；
#: 2. ``datetime.date = _ShiftedDate`` 必须发生在 ``import unittest`` 与测试包
#:    之前，否则 ``from datetime import date`` 抓到的还是原类（本工具的立身之本）；
#: 3. 结尾的 ``except BaseException`` 把任何异常都变成「stderr 有栈、退出码 0」，
#:    没有结果行父进程就记 error —— 见模块 docstring 里「退出码固定 0」。
_BOOTSTRAP = textwrap.dedent(
    """\
    import datetime as _dt
    import sys as _sys
    import traceback as _tb

    _REAL_DATE = _dt.date
    _OFFSET = int(_sys.argv[1])


    class _ShiftedDate(_REAL_DATE):
        @classmethod
        def today(cls):
            return _REAL_DATE.today() + _dt.timedelta(days=_OFFSET)


    _dt.date = _ShiftedDate

    import io as _io
    import json as _json
    import unittest as _ut


    def _run():
        start_dir, pattern, top_level = _sys.argv[2], _sys.argv[3], _sys.argv[4]
        suite = _ut.TestLoader().discover(
            start_dir, pattern=pattern, top_level_dir=top_level)
        runner = _ut.TextTestRunner(stream=_io.StringIO(), verbosity=0)
        result = runner.run(suite)
        broken = [case.id() for case, _trace in result.failures]
        broken += [case.id() for case, _trace in result.errors]
        payload = {
            "offset": _OFFSET,
            "today": _dt.date.today().isoformat(),
            "ran": result.testsRun,
            "skipped": len(result.skipped),
            "broken": broken,
        }
        print("CLOCK_SHIFT_RESULT " + _json.dumps(payload), flush=True)


    try:
        _run()
    except BaseException:  # 任何异常都只进 stderr，退出码仍是 0
        _tb.print_exc()
        _sys.exit(0)
    """
)


class ClockShiftCheckUsageError(Exception):
    """命令行 / 参数取值错误；由 :func:`main` 转成 rc=2 的中文提示。"""


class ClockShiftCheckParser(argparse.ArgumentParser):
    """把 argparse 的 ``error()`` 改成抛异常，让 :func:`main` 能返回 2。

    默认实现会 ``sys.exit(2)``，``main(argv) -> int`` 的约定就断了，测试也只能
    断言 ``SystemExit``；改抛异常后参数错误仍是 rc=2，中文提示由 :func:`main`
    统一打印（与 ``backend/scripts/restart_check.py`` 同一个理由）。
    """

    def error(self, message):
        raise ClockShiftCheckUsageError(message)


#: 长得像「负数偏移」的取值：``-30`` / ``-30,0`` / ``-1``。argparse 看到 token
#: 以 ``-`` 开头就当选项，所以这类值要在 ``parse_args`` **之前**粘到选项上。
_NEGATIVE_OFFSETS_RE = re.compile(r"^-\d[\d,\s+-]*$")


def _join_negative_offsets(argv) -> list[str]:
    """把 ``--offsets -30,0`` 改写成 ``--offsets=-30,0``（其余 token 原样）。

    ``--offsets`` 允许负数（``-30`` 表示「30 天前」），但 argparse 会把以 ``-``
    开头的取值当成另一个选项，直接报 ``expected one argument``。这不是用法错
    误，是解析器的习惯，所以在入口处把这两种写法归一。
    只粘「看起来真是数字列表」的取值：``--offsets --json``（忘了给值）仍交给
    argparse 报错，不会把 ``--json`` 吞成偏移。
    """
    tokens = list(argv or [])
    joined: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        following = tokens[index + 1] if index + 1 < len(tokens) else None
        if (token == "--offsets" and following is not None
                and _NEGATIVE_OFFSETS_RE.match(following)):
            joined.append(f"--offsets={following}")
            index += 2
            continue
        joined.append(token)
        index += 1
    return joined


def _positive_seconds(raw: str) -> float:
    """``--timeout`` 的类型转换：只接受正数（秒），错误信息带原值。"""
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(
            f"超时必须是正数（秒），收到 {raw!r}") from None
    if value <= 0:
        raise argparse.ArgumentTypeError(f"超时必须是正数（秒），收到 {raw!r}")
    return value


def build_parser() -> argparse.ArgumentParser:
    """CLI：跑哪些偏移、跑哪批用例、用什么解释器、怎么打印。"""
    parser = ClockShiftCheckParser(
        prog="python -m backend.scripts.clock_shift_check",
        description="把「今天」偏移 N 天后跑一遍全量用例，查出依赖今天日期的测试",
    )
    parser.add_argument(
        "--offsets", default=DEFAULT_OFFSETS, metavar="N,N",
        help=f"逗号分隔的天数偏移，允许负数与 0（默认 {DEFAULT_OFFSETS}）")
    parser.add_argument(
        "--pattern", default=DEFAULT_PATTERN, metavar="GLOB",
        help=f"传给 unittest discover 的文件名模式（默认 {DEFAULT_PATTERN}）")
    parser.add_argument(
        "--start-dir", default=DEFAULT_START_DIR, metavar="DIR",
        help=f"测试目录，相对当前工作目录（默认 {DEFAULT_START_DIR}）")
    parser.add_argument(
        "--top-level", default=DEFAULT_TOP_LEVEL, metavar="DIR",
        help=f"discover 的顶层目录，决定 import 名（默认 {DEFAULT_TOP_LEVEL}）")
    parser.add_argument(
        "--python", default=sys.executable, metavar="EXE",
        help="跑子进程用的解释器（默认当前解释器）")
    parser.add_argument(
        "--timeout", type=_positive_seconds, default=DEFAULT_TIMEOUT, metavar="SEC",
        help=f"单个偏移的超时秒数（默认 {DEFAULT_TIMEOUT}）")
    parser.add_argument(
        "--json", action="store_true",
        help="输出单行 JSON（键序固定，便于 jq / 脚本消费）")
    parser.add_argument(
        "--quiet", action="store_true",
        help="只输出最后一行结论（进度与失败明细都不打）")
    return parser


def parse_offsets(raw) -> list[int]:
    """把 ``--offsets`` 解析成整数列表；重复值只保留第一次出现。

    Args:
        raw: 命令行原文，例如 ``"1,365"``、``" -30 , 0 "``、``"+1"``。

    Returns:
        去重后的偏移列表（保持书写顺序）。

    Raises:
        ClockShiftCheckUsageError: 空串、空项（``"1,,2"``）、非整数。

    不用 argparse 的 ``type=int`` 是因为默认值也得过一遍这个解析：
    ``DEFAULT_OFFSETS`` 被改坏时同样要 rc=2，而不是等到起子进程才炸。
    """
    if raw is None:
        raise ClockShiftCheckUsageError("--offsets 不能为空，例如 1,365")
    text = str(raw).strip()
    if not text:
        raise ClockShiftCheckUsageError("--offsets 不能为空，例如 1,365")

    offsets: list[int] = []
    seen: set[int] = set()
    for part in text.split(","):
        item = part.strip()
        if not item:
            raise ClockShiftCheckUsageError(f"--offsets 里有空项：{text!r}")
        try:
            value = int(item)
        except ValueError:
            raise ClockShiftCheckUsageError(
                f"--offsets 只接受整数：{item!r}") from None
        if value not in seen:
            seen.add(value)
            offsets.append(value)
    return offsets


def _child_env() -> dict[str, str]:
    """子进程环境：强制 UTF-8 输出，父进程才能稳定按 UTF-8 解码。

    中文 Windows 的管道默认是 GBK（cp936）；不指定的话协议行虽然全是 ASCII
    不受影响，但用例 print 的中文会按 GBK 写、父进程按 UTF-8 读成乱码。
    """
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _is_int(value) -> bool:
    """真整数（``bool`` 是 ``int`` 的子类，要排除）。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_count(value) -> bool:
    """非负整数（ran / skipped 用；``bool`` 要排除）。"""
    return _is_int(value) and value >= 0


def parse_result_line(stdout) -> dict | None:
    """从子进程 stdout 里取协议行并解析成 dict；取不到 / 坏了返回 ``None``。

    协议要求它在**最后一行**；这里从后往前找第一条带前缀的非空行 —— 协议被
    守住时两者等价，而用例自己 ``print`` 的内容混在中间也不会误伤。
    """
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", "replace")
    for line in reversed(str(stdout or "").splitlines()):
        text = line.strip()
        if not text.startswith(RESULT_PREFIX):
            continue
        try:
            payload = json.loads(text[len(RESULT_PREFIX):])
        except ValueError:
            return None
        return payload if isinstance(payload, dict) else None
    return None


def _stderr_suffix(stderr) -> str:
    """把子进程 stderr 的**末尾** 300 个字符拼成一句后缀；没有就是空串。"""
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
    text = str(stderr or "").strip()
    if not text:
        return ""
    return f"；stderr：{text[-ERROR_TAIL_CHARS:]}"


def _timeout_text(timeout) -> str:
    """超时原因：``3600`` / ``0.5`` 都能格式化。"""
    return f"子进程超时（{timeout:g} 秒）"


def _error_record(offset: int, message: str) -> dict:
    """一个「没跑成」的偏移：字段齐全，原因放 ``error``。

    ``today`` / ``ran`` / ``skipped`` 都留 ``None``（不知道就是不知道），
    不填 0 —— 0 会被下游当成「跑了 0 条且全绿」。
    """
    return {
        "offset": offset,
        "today": None,
        "ran": None,
        "skipped": None,
        "status": STATUS_ERROR,
        "broken": [],
        "error": message,
    }


def _record_from_payload(offset: int, payload: dict) -> dict | None:
    """校验子进程 payload 并转成 record；形状不对返回 ``None``。

    校验而不是直接信任：协议行是子进程写的，一个坏掉的测试可以往 stdout 打
    任何东西。只收下类型对得上的值，否则父进程会拿 ``"many"`` 去排版。
    """
    if payload.get("offset") != offset:
        return None
    today = payload.get("today")
    ran, skipped = payload.get("ran"), payload.get("skipped")
    broken = payload.get("broken")
    if not isinstance(today, str) or not today:
        return None
    if not _is_count(ran) or not _is_count(skipped):
        return None
    if not isinstance(broken, list) or not all(isinstance(x, str) for x in broken):
        return None
    return {
        "offset": offset,
        "today": today,
        "ran": ran,
        "skipped": skipped,
        "status": STATUS_FAILED if broken else STATUS_OK,
        "broken": list(broken),
        "error": None,
    }


def run_offset(offset: int, *, python: str | None = None,
               start_dir: str = DEFAULT_START_DIR,
               pattern: str = DEFAULT_PATTERN,
               top_level: str = DEFAULT_TOP_LEVEL,
               timeout=DEFAULT_TIMEOUT) -> dict:
    """起一个子进程，在「今天 + ``offset`` 天」的时钟下跑一遍用例。

    Args:
        offset: 天数偏移，允许负数与 0。
        python: 子进程解释器；``None`` 表示 ``sys.executable``（调用时才取，
            不用 import 期绑定，测试替换 ``sys.executable`` 也能生效）。
        start_dir: 传给 ``discover`` 的测试目录。
        pattern: 传给 ``discover`` 的文件名模式。
        top_level: 传给 ``discover`` 的顶层目录。
        timeout: 子进程超时（秒）。

    Returns:
        与 :data:`RECORD_KEYS` 同构的 dict。**永不抛异常**：超时、起不来、
        结果行解析失败都收成 ``status="error"`` 的记录，由调用方判定 rc。
    """
    python = python or sys.executable
    command = [python, "-c", _BOOTSTRAP, str(offset), start_dir, pattern, top_level]

    try:
        proc = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, env=_child_env())
    except subprocess.TimeoutExpired as exc:
        return _error_record(offset, _timeout_text(timeout) + _stderr_suffix(exc.stderr))
    except (OSError, subprocess.SubprocessError) as exc:
        return _error_record(offset, f"无法启动子进程：{exc}")

    payload = parse_result_line(proc.stdout)
    if payload is None:
        if RESULT_PREFIX.strip() in str(proc.stdout or ""):
            reason = "结果行不是合法 JSON"
        else:
            reason = f"子进程没有输出结果行（退出码 {proc.returncode}）"
        return _error_record(offset, reason + _stderr_suffix(proc.stderr))

    record = _record_from_payload(offset, payload)
    if record is not None:
        return record

    shown = json.dumps(payload, ensure_ascii=False)
    if len(shown) > 80:
        shown = shown[:80] + "…"
    return _error_record(offset, f"结果行字段不合法：{shown}")


def _normalize_record(record) -> dict:
    """把任意来源的偏移结果收成 :data:`RECORD_KEYS` 顺序 + 合法类型。

    宽松收口（缺字段、类型不对一律降级），因为排版函数不该因为一条脏数据
    抛异常；唯一会「改判」的是 status 与 broken 自相矛盾的情况：声称 ``ok``
    却带着 broken，按 ``failed`` 算。
    """
    source = record if isinstance(record, dict) else {}
    offset = source.get("offset")
    status = source.get("status")
    if status not in (STATUS_OK, STATUS_FAILED, STATUS_ERROR):
        status = STATUS_ERROR
    today = source.get("today")
    error = source.get("error")
    broken = source.get("broken")
    cases = ([item for item in broken if isinstance(item, str)]
             if isinstance(broken, list) else [])
    if status == STATUS_OK and cases:
        status = STATUS_FAILED
    return {
        "offset": offset if _is_int(offset) else None,
        "today": today if isinstance(today, str) and today else None,
        "ran": source.get("ran") if _is_count(source.get("ran")) else None,
        "skipped": source.get("skipped") if _is_count(source.get("skipped")) else None,
        "status": status,
        "broken": cases,
        "error": error if isinstance(error, str) and error else None,
    }


def build_payload(records) -> dict:
    """把若干偏移记录收成 ``{"offsets": [...], "ok": bool}``。

    ``ok`` 只在「至少跑了一个偏移，且每个都是 :data:`STATUS_OK`」时为真：
    空列表不算通过（那是一次什么都没验的体检）。
    """
    items = [_normalize_record(record) for record in (records or [])]
    ok = bool(items) and all(item["status"] == STATUS_OK for item in items)
    return {"offsets": items, "ok": ok}


def _char_width(char: str) -> int:
    """单个字符的终端宽度；全角/宽字符算 2 列（与仓库其他报表一致）。"""
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _display_width(text: str) -> int:
    """字符串的显示宽度（CJK 算 2）；不是 ``len``。"""
    return sum(_char_width(char) for char in text)


def _fit(line: str, width: int = MAX_LINE_WIDTH) -> str:
    """压成单行并保证显示宽度 ``<= width``；超宽用 ``…`` 收尾。

    两条防线：``" ".join(split())`` 压掉换行/制表符（坏用例 id 不能把一行
    结论撑成两行），再按显示宽度截断。**行首缩进保留**：失败明细靠它缩进。
    """
    raw = str(line)
    text = " ".join(raw.split())
    if not text:
        return ""
    indent = raw[:len(raw) - len(raw.lstrip())]
    if set(indent) - {" "}:
        indent = ""
    text = indent + text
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


def _signed(offset) -> str:
    """偏移的符号化写法：``+365`` / ``-30`` / ``+0``（0 也带号，避免读成缺失）。"""
    if not isinstance(offset, int) or isinstance(offset, bool):
        return "?"
    return f"+{offset}" if offset >= 0 else str(offset)


def _offset_line(record: dict) -> str:
    """一个偏移一行，例如 ``偏移 +365 天（2027-11-24）：Ran 8979 / OK，失败 0``。"""
    when = record["today"] or "日期未知"
    ran = record["ran"]
    ran_text = str(ran) if isinstance(ran, int) else "?"
    if record["status"] == STATUS_OK:
        tail = f"Ran {ran_text} / OK，失败 0"
    elif record["status"] == STATUS_FAILED:
        tail = f"Ran {ran_text} / FAILED，失败 {len(record['broken'])}"
    else:
        tail = "无法完成"
    return f"偏移 {_signed(record['offset'])} 天（{when}）：{tail}"


def _broken_ids(records: list[dict]) -> list[str]:
    """所有偏移的 broken 去重（保持首次出现顺序）。

    同一用例在 +1 与 +365 下都红只算「一条依赖今天日期的用例」—— 结论行
    数的是**用例**，不是「用例×偏移」。
    """
    seen: set[str] = set()
    ids: list[str] = []
    for record in records:
        for case in record["broken"]:
            if case not in seen:
                seen.add(case)
                ids.append(case)
    return ids


def _conclusion_line(records: list[dict]) -> str:
    """最后一行结论：全绿 / N 条依赖今天 / N 个偏移没跑成（rc=1）。"""
    errors = sum(1 for record in records if record["status"] == STATUS_ERROR)
    cases = _broken_ids(records)
    if errors and cases:
        return (f"结论：{errors} 个偏移未能完成，另有 {len(cases)} 条用例依赖今天日期"
                f"（rc={EXIT_INTERNAL}）")
    if errors:
        return f"结论：{errors} 个偏移未能完成，无法判断（rc={EXIT_INTERNAL}）"
    if cases:
        return f"结论：{len(cases)} 条用例依赖今天日期（rc={EXIT_BROKEN}）"
    if not records:
        return f"结论：没有可跑的偏移，无法判断（rc={EXIT_INTERNAL}）"
    return "结论：全部偏移下无依赖今天日期的测试"


def _records_of(payload) -> list[dict]:
    """从 payload 里取出记录列表（顺手统一形状）；坏输入给空列表。"""
    source = payload if isinstance(payload, dict) else {}
    records = source.get("offsets")
    if not isinstance(records, list):
        return []
    return [_normalize_record(record) for record in records]


def format_report(payload, *, quiet: bool = False) -> str:
    """渲染文本报告：每个偏移一行 + 失败/错误明细 + 结论行；每行宽 ``<= 100``。

    ``quiet=True`` 时只返回结论行（rc 仍由 :func:`main` 决定）。

    示例::

        偏移 +1 天（2026-11-25）：Ran 8979 / OK，失败 0
        偏移 +365 天（2027-11-24）：Ran 8979 / FAILED，失败 1
          失败：backend.tests.test_audit.EquityGapTest.test_window_covers_today
        结论：1 条用例依赖今天日期（rc=3）
    """
    records = _records_of(payload)
    if quiet:
        return _fit(_conclusion_line(records))
    lines: list[str] = []
    for record in records:
        lines.append(_offset_line(record))
        if record["status"] == STATUS_ERROR and record["error"]:
            lines.append(f"  错误：{record['error']}")
        for case in record["broken"]:
            lines.append(f"  失败：{case}")
    lines.append(_conclusion_line(records))
    return "\n".join(_fit(line) for line in lines)


def format_json(payload) -> str:
    """单行 JSON，键序固定为 :data:`PAYLOAD_KEYS` / :data:`RECORD_KEYS`。

    只输出契约里的字段：``error`` 只在 ``status="error"`` 时非空，
    ``today`` / ``ran`` / ``skipped`` 在那时是 ``null``（不知道就不编）。
    """
    source = payload if isinstance(payload, dict) else {}
    ordered = {"offsets": _records_of(source), "ok": bool(source.get("ok"))}
    return json.dumps({key: ordered[key] for key in PAYLOAD_KEYS},
                      ensure_ascii=False)


def _exit_code(payload) -> int:
    """由 payload 判 rc：没跑成 > 有 broken > 全绿。

    ``error`` 优先于 ``broken``：只要有偏移没跑完，这次体检就只覆盖了一部分，
    不能拿它当「就这几条」的结论（rc=1 让调用方知道「重跑一次」而不是「改代码」）。
    """
    records = _records_of(payload)
    if any(record["status"] == STATUS_ERROR for record in records):
        return EXIT_INTERNAL
    if any(record["broken"] for record in records):
        return EXIT_BROKEN
    if not records:
        return EXIT_INTERNAL
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    """入口：返回退出码（0/3/2/1），不在这里 ``sys.exit``。

    ``--help`` 仍会让 argparse 走 ``SystemExit(0)``，这里接住并转成返回值，
    保证 ``main()`` 对调用方永远是「返回 int」，测试也不必接异常。

    进度行写 stderr（全量一次要几分钟，stdout 上什么都不出现会让人以为挂死）；
    ``--quiet`` 连进度都不打。``--json`` 与 ``--quiet`` 同时给时以 ``--json``
    为准（机器可读输出本身就只有一行）。
    """
    parser = build_parser()
    # argv=None 表示「按真实命令行跑」：这里自己取 sys.argv[1:] 是因为下面要
    # 先做一次 token 归一（``--offsets -30,0`` 这类负数取值），不能再交给
    # argparse 去隐式读取。
    raw_argv = sys.argv[1:] if argv is None else argv
    try:
        args = parser.parse_args(_join_negative_offsets(raw_argv))
    except ClockShiftCheckUsageError as exc:
        print(f"参数错误：{exc}", file=sys.stderr)
        return EXIT_USAGE
    except SystemExit as exc:  # --help：argparse 已经打印完帮助
        return EXIT_OK if exc.code in (0, None) else EXIT_USAGE

    try:
        offsets = parse_offsets(args.offsets)
    except ClockShiftCheckUsageError as exc:
        print(f"参数错误：{exc}", file=sys.stderr)
        return EXIT_USAGE

    try:
        records = []
        for offset in offsets:
            if not args.quiet:
                print(f"偏移 {_signed(offset)} 天：运行中…", file=sys.stderr, flush=True)
            records.append(run_offset(
                offset, python=args.python, start_dir=args.start_dir,
                pattern=args.pattern, top_level=args.top_level,
                timeout=args.timeout))
        payload = build_payload(records)
    except Exception as exc:  # noqa: BLE001 - 工具自身异常一律 rc=1
        print(f"内部错误：{exc}", file=sys.stderr)
        return EXIT_INTERNAL

    if args.json:
        print(format_json(payload))
    else:
        print(format_report(payload, quiet=args.quiet))
    return _exit_code(payload)


if __name__ == "__main__":
    raise SystemExit(main())
