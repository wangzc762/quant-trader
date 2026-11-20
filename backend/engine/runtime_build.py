"""运行期代码新鲜度探测：用 `/proc/<pid>` 的目录 mtime 判断进程启动时间。

## 为什么需要这个模块

生产容器跑的是 `python -m backend.scheduler_service`（PID 1），代码目录通过
bind mount 挂进容器。改了代码但**没有重启容器**时，进程内存里仍是旧模块 ——
2026-11 已经真出过一次：新闸门代码上线 5 天，调度器一次都没执行到，期间继续按
旧逻辑空跑深度分析，而且没有任何地方能看出「跑的是旧代码」。

## 为什么从 `/proc` 取启动时间，而不是 git / 代码文件 mtime

容器里没有 git（镜像只装了运行时），也没有 ps；bind mount 的语义是「宿主机改了
文件，容器里立刻能看到新 mtime」。于是各种「看起来能用」的办法都不成立：

- `git log -1`：容器里根本没有 git 可执行文件；
- `os.path.getmtime("backend/scheduler.py")`：这是**最后一次改动/挂载**的时间，
  不是进程启动时间，两者无法区分先后；
- 进程自己记一个「导入时刻」：只有新代码才会写，旧进程里压根没有这条记录，
  重启一次还会丢。

Linux 在创建进程时创建 `/proc/<pid>` 目录，**该目录自身的 mtime 即进程创建
时刻**，与进程里跑的是哪一版代码无关，也不需要容器里有 ps/git。所以唯一可靠的
判据是它。

判定规则只有一句话：**任何被跟踪文件的 mtime 晚于进程启动时间，说明代码是在
进程启动之后才改的，当前进程跑的仍是旧代码。**

## 约束

- 只依赖标准库（`os`、`time`、`datetime`），不连库、不联网，import 时无副作用；
- 所有函数**绝不抛异常**：任何 IO/OS 错误都降级成 `None` / `[]` / `{}`。
  这是给监控/状态端点用的，读不到 `/proc` 就该说「无法判断」，不能把端点带崩；
- 时间统一用 `"%Y-%m-%dT%H:%M:%S"`（本地时区、定宽、零填充）。格式固定后，
  字符串比较结果与时间先后的结果一致，因此比较时不需要再解析成 datetime。
"""

import os
import time
from datetime import datetime

# 统一的时间字符串格式：定宽零填充，字符串序 == 时间序
TS_FORMAT = "%Y-%m-%dT%H:%M:%S"

# 默认跟踪范围：调度器入口、任务表、job_defs 函数内惰性 import 的脚本、以及
# 整个 engine 包（递归展开 *.py）。脚本必须逐个点名：backend/engine 覆盖不到
# backend/scripts，而整目录又会把「没有任何任务 import 的脚本」也算进来，
# 那些改了并不需要重启。刻意不用 "."：仓库根下还有 frontend/node_modules
# 之类几十万文件的目录。
DEFAULT_TRACKED = (
    "backend/scheduler.py",
    "backend/job_defs.py",
    # 与 backend/job_defs.py 里的惰性 import 一一对应，由
    # tests/test_runtime_build.py::RuntimeBuildTrackedScriptsTest 守着。
    "backend/scripts/audit_production.py",
    "backend/scripts/news_quality_report.py",
    "backend/scripts/shadow_benchmark.py",
    # `backend/research` 与 `backend/scripts` 同病：job_defs 在任务函数体内惰性
    # import 它（周报、回测、研究存储等），进程不会因为文件变了就重新加载。
    # 只点名真正被任务 import 的入口，不整目录 —— 整目录会把只被测试引用的
    # 模块也算进来，那些改了不需要重启。
    "backend/research/weekly_report.py",
    "backend/research/backtest.py",
    "backend/research/resources.py",
    "backend/research/store.py",
    "backend/research/strategy_version.py",
    # `backend/config.py` 与 `backend/mysql_db.py` 被 audit_production 用
    # `importlib.import_module("backend.config")` 惰性取（见该文件 2133/2207/2293/
    # 2308 行附近），同属「跑起来才 import、进程不会重载」的一类。
    # 它们不在 backend/engine 下，不点名就永远检测不到。
    "backend/config.py",
    "backend/mysql_db.py",
    "backend/engine",
)

# 单次扫描的文件数上限。engine 包目前 ~50 个模块，2000 是给「误传了仓库根」
# 兜底用的：宁可少报，也不要把一次状态查询变成几十万次 stat。
MAX_FILES = 2000

# 递归时直接剪掉的目录名（隐藏目录另按前缀判断）
_SKIP_DIRS = frozenset({"__pycache__"})


def _fmt(epoch) -> str | None:
    """把 epoch 秒格式化成统一时间字符串；失败返回 None。

    用 `time.localtime` 而不是 UTC：容器与宿主机同时区，人肉比对日志更直观；
    也因为全流程只用这一种格式，字符串比较仍然成立。
    """
    try:
        return time.strftime(TS_FORMAT, time.localtime(float(epoch)))
    except (OSError, OverflowError, TypeError, ValueError):
        return None


def _parse(value):
    """校验并解析统一格式时间字符串；不合法返回 None。

    先卡长度再 strptime：strptime 对 `2026-1-1T0:0:0` 这种不补零的写法是宽容的，
    而混入不同宽度的字符串会破坏「字符串比较 == 时间比较」这个前提。
    """
    if not isinstance(value, str) or len(value) != len("0000-00-00T00:00:00"):
        return None
    try:
        return datetime.strptime(value, TS_FORMAT)
    except (TypeError, ValueError):
        return None


def process_started_at(pid=1, *, proc_root="/proc") -> str | None:
    """返回 pid 对应进程的启动时间字符串；无法判断时返回 None。

    依据是 `/proc/<pid>` 目录自身的 mtime（见模块 docstring）。目录不存在、
    无权限、proc_root 非法、pid 不是正整数，一律返回 None —— 调用方应把 None
    理解成「不知道」，而不是「很旧」或「很新」。

    pid 用 `isinstance(pid, int)` 严格判断并额外排除 bool：True 虽然是 int 且
    等于 1，但把布尔值当 pid 几乎一定是上游写错了，静默当成 PID 1 更危险。
    """
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    if not isinstance(proc_root, (str, os.PathLike)):
        return None
    try:
        st = os.stat(os.path.join(os.fspath(proc_root), str(pid)))
    except (OSError, TypeError, ValueError):
        return None
    return _fmt(st.st_mtime)


def _record(out: dict, path: str, base: str) -> None:
    """stat 单个文件并记进 out（相对 base、分隔符统一成 "/"）；出错就静默跳过。"""
    try:
        ts = _fmt(os.stat(path).st_mtime)
        if ts is None:
            return
        rel = os.path.relpath(os.path.abspath(path), base)
    except (OSError, TypeError, ValueError):
        return
    out[rel.replace("\\", "/")] = ts


def file_mtimes(paths, *, root=".") -> dict[str, str]:
    """收集被跟踪文件的修改时间，返回 `{相对路径: 时间字符串}`。

    - `paths` 可含文件或目录；目录**递归**展开 `*.py`，跳过 `__pycache__` 与
      隐藏目录（名字以 `.` 开头，如 `.git`、`.venv`）。隐藏**文件**不跳过：
      调用方显式点名一个 `.foo.py` 时没有理由忽略它；
    - 显式传入的文件不看后缀（点名即视为要跟踪），便于把 `config.yaml` 之类
      非 py 文件也纳入新鲜度检查；
    - 相对路径按 `root` 计算（`os.path.relpath`），分隔符统一成 `/`，这样
      Windows 本机与 Linux 容器里的键完全一致；
    - 不存在 / 不可读的条目直接跳过，绝不抛异常；
    - 结果按路径排序；超过 `MAX_FILES` 时**先排序再截断**，保证同一份目录
      每次得到同一批文件（否则截断结果会随 walk 顺序漂移）。
    """
    if paths is None:
        return {}

    # root 非法时退化成当前目录，而不是让整次扫描失败
    try:
        base = os.path.abspath(os.fspath(root)
                               if isinstance(root, (str, os.PathLike)) else ".")
    except (TypeError, ValueError, OSError):
        base = os.getcwd()

    # 传单个字符串是常见手误：按一整条路径处理，绝不要按字符迭代
    if isinstance(paths, (str, os.PathLike)):
        paths = (paths,)
    try:
        items = list(paths)
    except TypeError:
        return {}

    found: dict[str, str] = {}
    for item in items:
        if not isinstance(item, (str, os.PathLike)):
            continue
        try:
            target = os.fspath(item)
            if os.path.isdir(target):
                for dirpath, dirnames, filenames in os.walk(
                        target, onerror=lambda _err: None):
                    # 就地剪枝：隐藏目录与 __pycache__ 不进，既省 IO 也避免把
                    # .venv 里几万个 .py 拖进来占满 MAX_FILES
                    dirnames[:] = sorted(
                        d for d in dirnames
                        if not d.startswith(".") and d not in _SKIP_DIRS)
                    for name in filenames:
                        if name.endswith(".py"):
                            _record(found, os.path.join(dirpath, name), base)
            elif os.path.isfile(target):
                _record(found, target, base)
            # 既不是文件也不是目录（不存在、断链）→ 跳过
        except (OSError, TypeError, ValueError):
            continue

    return {rel: found[rel] for rel in sorted(found)[:MAX_FILES]}


def stale_files(mtimes, started_at) -> list[str]:
    """返回修改时间晚于 `started_at` 的路径，排序后返回。

    `started_at` 为 None / 空串 / 格式不对时返回 `[]`：没有可信的启动时间就
    没有判定依据，宁可**不报**也不能误报（误报会让运维反复重启生产容器）。

    两个时间都是同格式定宽字符串，所以直接 `>` 比较即可；比较前仍逐个校验
    格式，避免把 `"garbage" > "2026-..."` 这种脏数据当成「陈旧」。

    注意是严格大于：文件 mtime 与进程启动落在同一秒时不算陈旧（重启后立刻
    被挂载戳一下 mtime 的边界情况，不该报）。
    """
    if _parse(started_at) is None:
        return []
    if not isinstance(mtimes, dict):
        return []
    stale = []
    for path, ts in mtimes.items():
        if not isinstance(path, str) or _parse(ts) is None:
            continue
        if ts > started_at:
            stale.append(path)
    return sorted(stale)


def _checked_at(now) -> str:
    """把 `now`（datetime / epoch 秒 / None）格式化成检查时间字符串。

    非法值（字符串等）退化成当前时间：这个字段只用于展示「什么时候检查的」，
    不值得为它让整个状态查询失败。
    """
    try:
        if isinstance(now, datetime):
            # 带时区的按本地时区归一，保证和 started_at 同一坐标系
            dt = now.astimezone() if now.tzinfo is not None else now
            return dt.strftime(TS_FORMAT)
        if now is None or isinstance(now, bool):
            return _fmt(time.time()) or ""
        if isinstance(now, (int, float)):
            return _fmt(now) or ""
    except (OSError, OverflowError, TypeError, ValueError):
        pass
    return _fmt(time.time()) or ""


def build_status(*, pid=1, paths=DEFAULT_TRACKED, root=".",
                 proc_root="/proc", now=None) -> dict:
    """汇总一次代码新鲜度检查，键序固定：

    `{"pid": int, "started_at": str|None, "checked_at": str,
       "files": dict, "stale": list, "up_to_date": bool|None}`

    - `pid` 恒为 int：非法 pid（字符串、0、负数、bool）归一成 0，同时
      `started_at` 必然是 None —— 不假装自己知道；
    - `started_at is None` 时 `up_to_date` 是 None（无法判断）、`stale` 是 []，
      但 `files` 仍照常扫描：前端可以照样显示「已跟踪哪些文件」；
    - `up_to_date` 的语义是「没有任何被跟踪文件晚于进程启动」；`files` 为空
      （路径全不存在）时也算 True，调用方若在意「一个都没扫到」请自己看 `files`；
    - 整函数**不抛任何异常**：任何未预料的探测失败都退化成
      `started_at=None / files={} / stale=[] / up_to_date=None`，端点照常返回。
    """
    norm_pid = pid if (isinstance(pid, int) and not isinstance(pid, bool)
                       and pid > 0) else 0
    try:
        started_at = process_started_at(pid, proc_root=proc_root)
        files = file_mtimes(paths, root=root)
        stale = stale_files(files, started_at) if started_at else []
        return {
            "pid": norm_pid,
            "started_at": started_at,
            "checked_at": _checked_at(now),
            "files": files,
            "stale": stale,
            "up_to_date": None if started_at is None else not stale,
        }
    except Exception:  # 兜底：状态端点绝不允许因为探测本身而 500
        return {
            "pid": norm_pid,
            "started_at": None,
            "checked_at": _checked_at(now),
            "files": {},
            "stale": [],
            "up_to_date": None,
        }
