"""统一任务接口与任务注册表（规格书 §6.3 / §7）。

核心约定：
- 每个任务实现 `Job`，返回统一的 `JobResult(status, summary, warnings, metrics)`；
- 同一份业务逻辑只写一遍 —— 调度触发、管理 API、CLI 都走这里；
- 任务必须声明 mode、超时、是否允许 dry_run、是否只读；
- 实盘相关任务**只能分析**：`execution_allowed` 恒为 False，且注册表层面
  禁止任何任务调用成交函数（见 tests/test_job_registry.py 的断言）。

状态规则（§7.4）：核心阶段失败 → failed；核心成功非核心失败 → partial；
非交易日 → skipped；全部完成 → succeeded。**禁止**仅因函数跑到末尾就记 succeeded。
"""
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

logger = logging.getLogger(__name__)

SHANGHAI = timezone(timedelta(hours=8))

# 任务模式
MODE_SIM = "sim"
MODE_REAL = "real"
MODE_SYSTEM = "system"


@dataclass
class JobResult:
    """统一任务返回值。"""
    status: str                                    # succeeded|partial|failed|skipped
    summary: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)
    metrics: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.status not in ("succeeded", "partial", "failed", "skipped"):
            raise ValueError(f"非法任务状态: {self.status}")


@dataclass
class Job:
    """任务定义。

    - `job_id`：稳定 ID，运行台账和 API 都用它；
    - `func`：业务函数，接收 `ctx` dict，返回 JobResult 或 None；
    - `mode`：sim/real/system；
    - `timeout_seconds`：硬超时，超时按 failed 处理；
    - `supports_dry_run`：是否支持试运行；
    - `read_only`：只读任务（不写账本、不成交）；
    - `requires_trading_day`：非交易日直接 skipped；
    - `description` / `schedule_hint`：展示用。
    """
    job_id: str
    func: Callable
    mode: str = MODE_SYSTEM
    description: str = ""
    schedule_hint: str = ""
    timeout_seconds: int = 1800
    supports_dry_run: bool = True
    read_only: bool = False
    requires_trading_day: bool = False
    # 当月首个交易日门（§7.2）。**必须在前置条件里判，不能在任务体里判**：
    # occurrence 在 start_run 时就落唯一键，任务体里返回 skipped 等于把
    # 本月/本周的实例名额用掉，真正的首个交易日反而会被判成重复。
    # 2026-10 的 chip_monthly_check 就是这么被整月吞掉的
    # （10-01 假日 skipped 占掉 202610，10-08 首个交易日进不来）。
    requires_first_trading_day: bool = False
    misfire_grace_seconds: int = 3600
    max_retries: int = 0
    occurrence_granularity: str = "daily"       # daily | minute | monthly | weekly
    # 可重试的异常类型名（规格书 §7.5：网络读取可重试，配置/认证类不重试）
    retry_on: tuple = ("ConnectionError", "TimeoutError", "ReadTimeout",
                       "ConnectTimeout", "ServerSelectionTimeoutError",
                       "OperationalError")

    def __post_init__(self):
        if self.mode not in (MODE_SIM, MODE_REAL, MODE_SYSTEM):
            raise ValueError(f"非法任务模式: {self.mode}")
        if self.occurrence_granularity not in ("daily", "minute", "monthly",
                                               "weekly"):
            raise ValueError(f"非法 occurrence 粒度: {self.occurrence_granularity}")


# ── 全局注册表 ──────────────────────────────────────────────────────────────

_REGISTRY: dict[str, Job] = {}


def register(job: Job) -> Job:
    if job.job_id in _REGISTRY:
        raise ValueError(f"任务 ID 重复注册: {job.job_id}")
    _REGISTRY[job.job_id] = job
    return job


def get_job(job_id: str) -> Optional[Job]:
    return _REGISTRY.get(job_id)


def all_jobs() -> list[Job]:
    return list(_REGISTRY.values())


def job_ids() -> list[str]:
    return list(_REGISTRY)


def clear_registry():
    """仅测试使用。"""
    _REGISTRY.clear()


# ── 交易日 / 交易时段规则（规格书 §7.2）────────────────────────────────────

SESSION_AM = (9 * 60 + 30, 11 * 60 + 30)     # 09:30 ~ 11:30
SESSION_PM = (13 * 60, 15 * 60)              # 13:00 ~ 15:00


def _calendar():
    from backend.engine import trade_calendar
    return trade_calendar


def is_trading_day(day: Optional[date] = None) -> bool:
    return bool(_calendar().is_trading_day(day))


def calendar_status() -> dict:
    """日历状态：available / source。用于数据质量门（§8.2）。"""
    try:
        return _calendar().status()
    except Exception as e:
        logger.warning("读取交易日历状态失败: %s", e)
        return {"available": False, "source": "unknown", "days": 0}


def calendar_trusted() -> bool:
    """日历是否可信 —— 不可信时不得产生可执行买入数量（§7.2）。"""
    st = calendar_status()
    return bool(st.get("available"))


def in_trading_session(now: Optional[datetime] = None) -> bool:
    """当前是否处于连续竞价时段（不含午休）。

    午休 11:30~13:00 必须返回 False，否则会每 5 分钟重复同步（§7.2）。
    """
    now = now or datetime.now(SHANGHAI)
    if now.weekday() >= 5:
        return False
    if not is_trading_day(now.date()):
        return False
    minutes = now.hour * 60 + now.minute
    return SESSION_AM[0] <= minutes <= SESSION_AM[1] or \
           SESSION_PM[0] <= minutes <= SESSION_PM[1]


def first_trading_day_of_month(year: int, month: int) -> Optional[date]:
    """当月首个有效交易日。

    规格书 §7.2：月检不能只在每月 1 日跑一次就放弃 —— 1 日是周末/节假日时
    要顺延到当月第一个开市日。
    """
    day = date(year, month, 1)
    for _ in range(31):
        if day.month != month:
            return None
        try:
            if is_trading_day(day):
                return day
        except Exception:
            # 日历不可用时退回工作日判断，至少不会整月跳过
            if day.weekday() < 5:
                return day
        day += timedelta(days=1)
    return None


def is_first_trading_day_of_month(day: Optional[date] = None) -> bool:
    day = day or datetime.now(SHANGHAI).date()
    first = first_trading_day_of_month(day.year, day.month)
    return first == day


def occurrence_key_for(job_id: str, when: Optional[datetime] = None,
                       mode: str = MODE_SYSTEM,
                       granularity: str = "daily") -> str:
    """生成计划实例唯一键。

    同一天同任务同模式只允许一次 —— 重复触发会被台账唯一约束挡下。
    """
    when = when or datetime.now(SHANGHAI)
    if granularity == "minute":
        # 盘中 5 分钟任务：每个时间片一个独立 occurrence（验收标准 §12.3）
        stamp = when.strftime("%Y%m%dT%H%M")
    elif granularity == "monthly":
        stamp = when.strftime("%Y%m")
    elif granularity == "weekly":
        iso = when.isocalendar()
        stamp = f"{iso[0]}W{iso[1]:02d}"
    else:
        stamp = when.strftime("%Y%m%d")
    return f"{job_id}:{stamp}:{mode}"


# ── 执行包装 ────────────────────────────────────────────────────────────────

def run_job(job_id: str, context: Optional[dict] = None, *,
            trigger_type: str = "manual", dry_run: bool = False,
            occurrence_key: Optional[str] = None,
            scheduled_for: Optional[str] = None,
            allow_rerun: bool = False,
            store=None) -> dict:
    """执行一个已注册任务，全程写入运行台账。

    返回 dict：{run_id, job_id, status, summary, warnings, metrics, duration_ms,
                duplicate, error}
    """
    from backend import scheduler_store as store_mod
    st = store or store_mod
    ctx = dict(context or {})
    ctx["dry_run"] = bool(dry_run)

    job = get_job(job_id)
    if job is None:
        return {"run_id": None, "job_id": job_id, "status": "failed",
                "summary": {}, "warnings": [], "metrics": {},
                "error": f"未注册的任务: {job_id}", "duplicate": False}

    if dry_run and not job.supports_dry_run:
        return {"run_id": None, "job_id": job_id, "status": "failed",
                "summary": {}, "warnings": [],
                "metrics": {}, "duplicate": False,
                "error": f"任务 {job_id} 不支持 dry_run"}

    # 前置条件：交易日门（§7.2）
    if job.requires_trading_day:
        today = datetime.now(SHANGHAI).date()
        try:
            if not is_trading_day(today):
                return {"run_id": None, "job_id": job_id, "status": "skipped",
                        "summary": {"reason": "非交易日"}, "warnings": [],
                        "metrics": {}, "duplicate": False, "error": None}
        except Exception as e:
            logger.warning("[%s] 交易日判断失败: %s", job_id, e)

    # 前置条件：当月首个交易日门（§7.2）。
    # 刻意放在 start_run 之前：不满足就**不占用** occurrence，
    # 否则本月剩下的日子全被判成重复触发（见 Job.requires_first_trading_day）。
    #
    # 例外：调用方**显式给了 occurrence_key** 时视为运维补跑（catch-up）。
    # 11-02 那次如果因为数据库抖动失败了，11-03 必须还能手工重试 ——
    # 否则整月又失去覆盖，而这正是这个门要防的事。
    catchup = bool(occurrence_key)
    if job.requires_first_trading_day and not dry_run and not catchup:
        today = datetime.now(SHANGHAI).date()
        try:
            if not is_first_trading_day_of_month(today):
                return {"run_id": None, "job_id": job_id, "status": "skipped",
                        "summary": {"reason": "今天不是当月首个交易日（不占用本月实例）",
                                    "date": str(today)},
                        "warnings": [], "metrics": {}, "duplicate": False,
                        "error": None}
        except Exception as e:
            logger.warning("[%s] 当月首个交易日判断失败: %s", job_id, e)

    occ = occurrence_key or occurrence_key_for(
        job_id, mode=job.mode, granularity=job.occurrence_granularity)
    ctx.update({"job_id": job_id, "mode": job.mode, "occurrence_key": occ,
                "catchup": catchup, "trigger_type": trigger_type})

    try:
        run_id = st.start_run(
            job_id, occ, mode=job.mode, trigger_type=trigger_type,
            scheduled_for=scheduled_for, code_version=current_code_version(),
            allow_rerun=allow_rerun,
        )
    except st.DuplicateOccurrence as e:
        logger.info("[%s] 计划实例已执行过，跳过本次触发: %s", job_id, occ)
        return {"run_id": e.run_id, "job_id": job_id, "status": "skipped",
                "summary": {"reason": "occurrence 已执行", "occurrence_key": occ},
                "warnings": [], "metrics": {}, "duplicate": True, "error": None}

    ctx["run_id"] = run_id
    started = time.perf_counter()
    try:
        st.log_event(run_id, job_id, "start", f"任务开始（{trigger_type}）",
                     mode=job.mode)
        result = _invoke_with_policy(job, ctx, run_id, st)

        duration_ms = int((time.perf_counter() - started) * 1000)
        st.finish_run(run_id, result.status, summary=result.summary)
        st.log_event(run_id, job_id, "finish",
                     f"任务结束: {result.status}", mode=job.mode,
                     duration_ms=duration_ms)
        return {"run_id": run_id, "job_id": job_id, "status": result.status,
                "summary": result.summary, "warnings": result.warnings,
                "metrics": result.metrics, "duration_ms": duration_ms,
                "duplicate": False, "error": None}

    except Exception as e:
        duration_ms = int((time.perf_counter() - started) * 1000)
        err_type = type(e).__name__
        err_msg = str(e)
        logger.exception("[%s] 任务异常: %s", job_id, err_msg)
        try:
            st.finish_run(run_id, "failed", summary={"reason": err_msg[:500]},
                          error_type=err_type, error_message=err_msg)
            st.log_event(run_id, job_id, "error", f"{err_type}: {err_msg}",
                         level="error", mode=job.mode, duration_ms=duration_ms)
        except Exception:
            logger.exception("写失败记录时又出错: %s", job_id)
        return {"run_id": run_id, "job_id": job_id, "status": "failed",
                "summary": {"reason": err_msg[:500]}, "warnings": [],
                "metrics": {}, "duration_ms": duration_ms,
                "duplicate": False, "error": f"{err_type}: {err_msg}"}


# ── 超时与重试（规格书 §7.5）────────────────────────────────────────────────

class JobTimeout(Exception):
    """任务超出硬超时。"""


class JobStillRunning(Exception):
    """上一次超时任务的线程仍在执行；拒绝启动重叠副本。"""


_ACTIVE_JOB_THREADS: dict[str, "threading.Thread"] = {}
_ACTIVE_JOB_THREADS_LOCK = __import__("threading").Lock()


# 按异常信息判定可重试的网络/限流标记（§7.5）
_RETRYABLE_MARKERS = (
    "429", "rate limit", "too many requests",
    "timeout", "timed out",
    "connection reset", "connection aborted", "connection refused",
    "temporarily unavailable", "service unavailable", "502", "503", "504",
)


def _invoke_with_policy(job: Job, ctx: dict, run_id: str, st) -> JobResult:
    """按任务的超时与重试策略调用业务函数。

    重试只针对可重试异常（网络类）；配置错误、认证失败不重试（§7.5）。
    只在 dry_run 之外重试有副作用的操作是危险的 —— 因此**只有在任务声明
    max_retries>0 时**才重试，且成交/账本写入依赖幂等键安全重放。
    """
    # dry_run 不重试：没有副作用，重试没有意义
    if ctx.get("dry_run"):
        return _normalize_result(_run_with_timeout(job, ctx))

    attempts = 1
    last_exc: Exception | None = None
    while attempts <= job.max_retries + 1:
        try:
            result = _normalize_result(_run_with_timeout(job, ctx))
            if attempts > 1:
                st.log_event(run_id, job.job_id, "retry_ok",
                             f"第 {attempts} 次尝试成功", mode=job.mode)
            return result
        except JobTimeout:
            # 超时不重试：已经耗掉整个窗口，再跑会拖垮后续任务
            raise
        except Exception as e:
            last_exc = e
            if not _is_retryable(job, e):
                st.log_event(run_id, job.job_id, "no_retry",
                             f"{type(e).__name__} 不可重试，直接失败",
                             level="warning", mode=job.mode)
                raise
            if attempts > job.max_retries:
                break
            delay = _retry_delay(attempts, e)
            st.log_event(run_id, job.job_id, "retry",
                         f"第 {attempts} 次失败（{type(e).__name__}），"
                         f"{delay:.1f}s 后重试", level="warning", mode=job.mode)
            logger.warning("[%s] 第 %d 次尝试失败，%.1fs 后重试: %s",
                           job.job_id, attempts, delay, e)
            time.sleep(delay)
            attempts += 1

    raise last_exc if last_exc else RuntimeError("重试耗尽但无异常")


def _is_retryable(job: Job, exc: Exception) -> bool:
    """按异常类型名判断是否可重试（§7.5）。

    网络读取可重试；4xx 配置错误、认证失败明确不重试。
    """
    name = type(exc).__name__
    msg = str(exc).lower()

    # 明确不可重试：认证/配置/权限错误
    if name in ("ValueError", "KeyError", "TypeError", "AttributeError",
                "FileNotFoundError", "PermissionError", "NotImplementedError"):
        return False
    for marker in ("authentication failed", "access denied", "unauthorized",
                   "invalid api key", "no such table", "unknown column",
                   "does not exist", "config"):
        if marker in msg:
            return False

    if name in job.retry_on:
        return True

    # 按异常信息判断网络/限流类
    return any(marker in msg for marker in _RETRYABLE_MARKERS)


def _retry_delay(attempt: int, exc: Exception) -> float:
    """指数退避 + 随机抖动；若异常里带 Retry-After 则尊重它（§7.5）。"""
    import random
    import re

    msg = str(exc)
    m = re.search(r"retry[-_ ]?after['\"]?\s*[:=]\s*(\d+(?:\.\d+)?)", msg, re.I)
    if m:
        try:
            return min(float(m.group(1)), 300.0)
        except ValueError:
            pass

    base = min(2 ** (attempt - 1), 30)      # 1,2,4,8,16,30 封顶
    return base + random.uniform(0, base * 0.3)


def _run_with_timeout(job: Job, ctx: dict):
    """在独立线程里跑任务，超时抛 JobTimeout。

    用线程而非信号：任务内部大量使用线程池和阻塞网络 IO，
    信号方案在非主线程会失败，也打断不了阻塞调用。
    """
    import threading

    box: dict = {}

    with _ACTIVE_JOB_THREADS_LOCK:
        previous = _ACTIVE_JOB_THREADS.get(job.job_id)
        if previous is not None and previous.is_alive():
            raise JobStillRunning(
                f"任务 {job.job_id} 的上一次超时执行仍未结束，拒绝重叠运行")
        if previous is not None:
            _ACTIVE_JOB_THREADS.pop(job.job_id, None)

    def _target():
        try:
            box["result"] = job.func(ctx)
        except BaseException as e:       # noqa: BLE001 - 原样带回主线程
            box["error"] = e

    th = threading.Thread(target=_target, name=f"job-{job.job_id}", daemon=True)
    with _ACTIVE_JOB_THREADS_LOCK:
        _ACTIVE_JOB_THREADS[job.job_id] = th
    th.start()
    th.join(timeout=job.timeout_seconds)

    if th.is_alive():
        # 注意：Python 无法安全强杀线程。这里标记失败并放弃等待，
        # 线程会在下一次网络/IO 调用时随进程退出或自然结束。
        raise JobTimeout(
            f"任务超出硬超时 {job.timeout_seconds}s（后台线程仍在收尾）")

    with _ACTIVE_JOB_THREADS_LOCK:
        if _ACTIVE_JOB_THREADS.get(job.job_id) is th:
            _ACTIVE_JOB_THREADS.pop(job.job_id, None)

    if "error" in box:
        raise box["error"]
    return box.get("result")


def _normalize_result(result) -> JobResult:
    """把业务函数返回值统一成 JobResult。非法值一律按失败处理（§7.4）。"""
    if result is None:
        return JobResult(status="failed",
                         summary={"reason": "任务未返回结果"},
                         warnings=["任务函数返回 None"])
    if isinstance(result, JobResult):
        return result
    if isinstance(result, dict):
        return JobResult(
            status=result.get("status", "failed"),
            summary=result.get("summary", {}) or {},
            warnings=result.get("warnings", []) or [],
            metrics=result.get("metrics", {}) or {},
        )
    return JobResult(status="failed",
                     summary={"reason": f"非法的返回值类型 {type(result).__name__}"})


def current_code_version() -> str:
    """当前代码版本（Git commit 或镜像标签），写进运行台账便于追溯。

    解析顺序（容器里通常**没有** .git，也没有 git 命令，必须靠前两项）：
    1. `CODE_VERSION` 环境变量 —— 部署/构建时注入，最可靠；
    2. 仓库根的 `CODE_VERSION` 文件 —— 镜像构建时写入；
    3. `git rev-parse` —— 仅在开发机上有效。

    规格书 §12.3 要求「日报、周报和回测的提交号/策略版本正确」，
    所以这里绝不能安静地返回 unknown 而不给部署方留注入点。
    """
    env = os.getenv("CODE_VERSION", "").strip()
    if env:
        return env

    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    for candidate in (os.path.join(repo, "CODE_VERSION"),
                      "/app/CODE_VERSION"):
        try:
            with open(candidate, encoding="utf-8") as f:
                text = f.read().strip()
            if text:
                return text[:40]
        except OSError:
            continue

    try:
        import subprocess
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=repo, capture_output=True, text=True, timeout=5,
        )
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()[:40]
    except Exception:
        pass
    return "unknown"


if __name__ == "__main__":
    # `python -m backend.jobs ...` → 转发到 CLI（规格书 §6.3 建议的命令形式）
    import sys
    from backend.jobs_cli import main
    sys.exit(main())
