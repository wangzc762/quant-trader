"""独立调度服务入口（规格书 §6.1）。

    python -m backend.scheduler_service

职责：
1. 用 SQLite 租约竞争领导权，**只有一个实例**能注册并执行任务；
2. 把 §7.1 的任务表注册进 APScheduler，统一 max_instances=1 / coalesce=True；
3. 每次执行都写运行台账，occurrence 幂等由唯一约束兜底；
4. 定期续约 + 回收僵尸运行记录；
5. 优雅停机时释放租约。

即使误起第二个副本，它也会因为拿不到租约而只做旁观，不会重复执行任务。
"""
import argparse
import logging
import os
import signal
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger

logger = logging.getLogger(__name__)
SHANGHAI = timezone(timedelta(hours=8))

LEASE_TTL_SECONDS = int(os.getenv("SCHEDULER_LEASE_TTL", "90"))
LEASE_RENEW_SECONDS = max(10, LEASE_TTL_SECONDS // 3)
HEARTBEAT_FILE = os.getenv("SCHEDULER_HEARTBEAT_FILE", "")

# 时刻表与默认暂停集合的唯一真相在 backend/schedule_spec.py（那边不依赖 APScheduler）。
# 这里再导出一次，保持既有 `from backend.scheduler_service import DEFAULT_SCHEDULE` 可用。
from backend.schedule_spec import DEFAULT_PAUSED_JOBS, DEFAULT_SCHEDULE  # noqa: E402,F401


def _paused_jobs() -> set:
    """当前应暂停自动排期的任务集合。

    环境变量 `SCHEDULER_ENABLE_PAUSED_JOBS` 可临时解除暂停（逗号分隔），
    便于灰度验证；默认仍按 DEFAULT_PAUSED_JOBS 暂停。
    """
    paused = set(DEFAULT_PAUSED_JOBS)
    override = os.getenv("SCHEDULER_ENABLE_PAUSED_JOBS", "")
    for job_id in (j.strip() for j in override.split(",")):
        if job_id:
            paused.discard(job_id)
    return paused


def paused_jobs() -> set:
    """暂停集合的公开读法（任务中心展示用，避免外部依赖私有名）。"""
    return _paused_jobs()


MAX_GATE_HOPS = 45


def _gate_for(job_id: str):
    """任务的前置执行条件；展示「下次执行」时必须一并满足。

    chip_monthly_check 的排期是每天 16:30，但只在当月首个交易日真正执行。
    只算 cron 的话，任务中心会一直显示一个会被前置门跳过的时刻
    （2026-10-19 体检发现：显示「今天 16:30」，而今天不是当月首个交易日）。
    """
    try:
        from backend import jobs as jobs_mod
        job = jobs_mod.get_job(job_id)
    except Exception as e:
        logger.debug("读取任务 %s 前置条件失败: %s", job_id, e)
        return None
    if job is None or not getattr(job, "requires_first_trading_day", False):
        return None
    from backend.jobs import is_first_trading_day_of_month
    return is_first_trading_day_of_month


def next_fire_time(job_id: str, now=None):
    """按**生产排期 + 前置门**算某任务的下一次执行时间；暂停或未排期返回 None。

    存在的意义：任务中心的「下次执行」必须和调度器真实行为一致。
    生产环境 API 进程里没有活的 APScheduler，回退计算时如果只调
    trigger_for_job，会把已暂停的任务（默认 nightly_backtest）算出一个
    永远等不到的时间点 —— 用户看到的是「明天 02:10 会跑」，而调度器
    根本没注册它。

    同样的道理适用于带前置门的任务：排期命中但前置条件不满足时任务会
    skipped（且不占用实例），所以展示必须往后跳到真正会执行的那一次。
    """
    if job_id in _paused_jobs():
        return None
    trigger = trigger_for_job(job_id)
    if trigger is None:
        return None
    if now is None:
        # APScheduler 的 get_next_fire_time 不接受 start_date=None（会 AttributeError），
        # 调用方省掉 now 时在这里补一个当前时刻。
        now = datetime.now(SHANGHAI)
    nxt = trigger.get_next_fire_time(None, now)
    gate = _gate_for(job_id)
    if gate is None or nxt is None:
        return nxt
    hops = 0
    while hops < MAX_GATE_HOPS and nxt is not None:
        try:
            if gate(nxt.date()):
                return nxt
        except Exception as e:
            logger.debug("[%s] 前置条件判断失败，按排期原值展示: %s", job_id, e)
            return nxt
        nxt = trigger.get_next_fire_time(nxt, nxt)
        hops += 1
    if nxt is None:
        return None
    logger.warning("[%s] 向前推算 %d 次仍不满足前置条件，按排期原值展示",
                   job_id, MAX_GATE_HOPS)
    return nxt


def _schedule_for(job_id: str) -> dict:
    """从配置读任务时间；配置里没有就用默认值。"""
    default = DEFAULT_SCHEDULE.get(job_id)
    try:
        from backend.config import get_config
        cfg = (get_config().get("schedule_jobs") or {})
        entry = cfg.get(job_id)
        if isinstance(entry, dict) and "hour" in entry:
            return {
                "hour": int(entry["hour"]),
                "minute": int(entry.get("minute", 0)),
                "days": str(entry.get("days", default.get("days", "*") if default else "*")),
            }
    except Exception as e:
        logger.debug("读取 %s 调度配置失败，用默认值: %s", job_id, e)
    return dict(default) if default else {}


def _job_enabled(job_id: str) -> bool:
    """运行时读取启停状态，让独立 API 容器的启停操作无需重启 scheduler。"""
    try:
        from backend.config import reload_config
        entry = (reload_config().get("schedule_jobs") or {}).get(job_id)
        return not (isinstance(entry, dict) and entry.get("enabled") is False)
    except Exception:
        return True


def trigger_for_job(job_id: str):
    """构造任务触发器；供 scheduler 与 API 使用同一份计划逻辑。"""
    sched = _schedule_for(job_id)
    if job_id == "chip_monthly_check":
        return CronTrigger(hour=16, minute=30, timezone="Asia/Shanghai")
    if job_id == "intraday_sync_am":
        return OrTrigger([
            CronTrigger(day_of_week="mon-fri", hour=9, minute="30-55/5",
                        timezone="Asia/Shanghai"),
            CronTrigger(day_of_week="mon-fri", hour=10, minute="*/5",
                        timezone="Asia/Shanghai"),
            CronTrigger(day_of_week="mon-fri", hour=11, minute="0-30/5",
                        timezone="Asia/Shanghai"),
        ])
    if job_id == "intraday_sync_pm":
        return OrTrigger([
            CronTrigger(day_of_week="mon-fri", hour="13-14", minute="*/5",
                        timezone="Asia/Shanghai"),
            CronTrigger(day_of_week="mon-fri", hour=15, minute=0,
                        timezone="Asia/Shanghai"),
        ])
    if not sched:
        return None
    return CronTrigger(
        day_of_week=(None if sched["days"] == "*" else sched["days"]),
        hour=sched["hour"], minute=sched["minute"], timezone="Asia/Shanghai",
    )


class SchedulerService:
    """持有领导权的调度服务。"""

    # 这些任务失败一次，当天的「候选/信号」就没有了；失败后 10 分钟补跑一次。
    RETRYABLE_JOBS = ("pre_market_real", "pre_market_sim",
                      "screening_real", "screening_sim")
    RETRY_DELAY_MINUTES = 10

    def __init__(self, owner_id: str | None = None):
        self.owner_id = owner_id or f"{os.getenv('HOSTNAME', 'sched')}-{uuid.uuid4().hex[:8]}"
        self.scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
        self._stop = threading.Event()
        self._is_leader = False
        self._renew_thread: threading.Thread | None = None
        self._alert_thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._retried: set = set()

    # ── 领导权 ──────────────────────────────────────────────────────────
    def is_leader(self) -> bool:
        return self._is_leader

    def try_acquire(self) -> bool:
        from backend import scheduler_store as st
        acquired = st.acquire_lease(self.owner_id, ttl_seconds=LEASE_TTL_SECONDS)
        with self._lock:
            self._is_leader = acquired
        return acquired

    def _renew_loop(self):
        """定期续约；续不上就停下本实例的任务（避免脑裂双跑）。"""
        from backend import scheduler_store as st
        while not self._stop.wait(LEASE_RENEW_SECONDS):
            try:
                if st.acquire_lease(self.owner_id, ttl_seconds=LEASE_TTL_SECONDS):
                    with self._lock:
                        was = self._is_leader
                        self._is_leader = True
                    if not was:
                        logger.warning("重新获得调度领导权")
                else:
                    with self._lock:
                        was = self._is_leader
                        self._is_leader = False
                    if was:
                        logger.error("丢失调度领导权 —— 另一个实例接管，本实例停止执行任务")
                        # 规格书 §10.3：检测到重复调度实例必须告警
                        try:
                            from backend import alerts
                            alerts.emit([alerts.Alert(
                                key="sched:leadership_lost",
                                severity=alerts.SEV_CRITICAL,
                                title="调度领导权被其他实例接管",
                                detail=f"本实例 {self.owner_id} 失去领导权，可能启动了第二个 scheduler",
                                context={"owner_id": self.owner_id},
                            )])
                        except Exception:
                            logger.exception("领导权丢失告警发送失败")
                self._touch_heartbeat()
                # 周期性重录目标指纹（§8.2）：启动时记一次不够 ——
                # 配置修正后重启，旧记录会留在共享文件里导致一致性误报。
                try:
                    from backend import environment
                    environment.refresh_target_record("scheduler")
                except Exception:
                    logger.debug("重录目标指纹失败（不影响运行）")
            except Exception:
                logger.exception("续约异常")

    def _alert_loop(self):
        """定期评估告警规则（§10.3）。

        间隔刻意放长 —— 规格书明确禁止每 5 分钟发「正常运行」消息，
        告警本身也只在「上升沿」发送（见 backend/alerts.py）。
        """
        from backend import alerts
        interval = int(os.getenv("SCHEDULER_ALERT_INTERVAL", "300"))
        while not self._stop.wait(interval):
            if not self._is_leader:
                continue        # 只有领导实例负责告警，避免重复通知
            try:
                result = alerts.evaluate()
                if result.get("raised"):
                    logger.warning("本轮新增告警 %d 条", len(result["raised"]))
            except Exception:
                logger.exception("告警评估异常")

    def _touch_heartbeat(self):
        if not HEARTBEAT_FILE:
            return
        try:
            with open(HEARTBEAT_FILE, "w", encoding="utf-8") as f:
                f.write(datetime.now(SHANGHAI).isoformat())
        except OSError as e:
            logger.debug("写心跳文件失败: %s", e)

    # ── 任务注册 ────────────────────────────────────────────────────────
    def _wrap(self, job_id: str):
        """把任务包成 APScheduler 可调用的函数，只在本实例持锁时执行。"""
        def _runner():
            if not self._is_leader:
                logger.info("[%s] 本实例无领导权，跳过执行", job_id)
                return
            if not _job_enabled(job_id):
                logger.info("[%s] 任务已禁用，跳过执行", job_id)
                return
            from backend import jobs
            result = jobs.run_job(job_id, {"fast": self._fast_pre()},
                                  trigger_type="schedule")
            level = logging.INFO if result["status"] in ("succeeded", "skipped") \
                else logging.WARNING
            logger.log(level, "[%s] 调度执行完成: %s (run_id=%s)",
                       job_id, result["status"], result["run_id"])
            if self._should_retry(job_id, result):
                self._schedule_retry(job_id)
        return _runner

    def _should_retry(self, job_id: str, result: dict) -> bool:
        """盘前/选股失败要不要补跑一次：非交易日不补、同一天只补一次。"""
        if job_id not in self.RETRYABLE_JOBS:
            return False
        if (result or {}).get("status") != "failed":
            return False
        summary = (result or {}).get("summary") or {}
        reason = f"{summary.get('reason') or ''}{result.get('error') or ''}"
        if "非交易日" in reason:
            return False
        return job_id not in self._retried

    def _schedule_retry(self, job_id: str):
        """失败后 10 分钟补跑一次（一次性 job，不进周期表）。"""
        from datetime import timedelta

        if job_id in self._retried:
            return
        self._retried.add(job_id)
        run_at = datetime.now(SHANGHAI) + timedelta(minutes=self.RETRY_DELAY_MINUTES)

        def _go():
            if not self._is_leader:
                logger.warning("[%s] 补跑时本实例已无领导权，放弃", job_id)
                return
            from backend import jobs as jobs_mod
            try:
                occ = jobs_mod.occurrence_key_for(job_id) + ":retry"
                r = jobs_mod.run_job(job_id, {"fast": self._fast_pre(), "retry": True},
                                     trigger_type="retry", occurrence_key=occ,
                                     allow_rerun=True)
                logger.log(logging.INFO if r["status"] in ("succeeded", "skipped")
                           else logging.WARNING,
                           "[%s] 自动补跑完成: %s (run_id=%s)",
                           job_id, r["status"], r["run_id"])
            except Exception:
                logger.exception("[%s] 自动补跑失败", job_id)

        try:
            self.scheduler.add_job(
                _go, "date", run_date=run_at,
                id=f"{job_id}:retry", replace_existing=True,
                misfire_grace_time=600, coalesce=True, max_instances=1)
            logger.warning("[%s] 失败，已安排 %s 自动补跑一次", job_id, run_at.isoformat())
        except Exception:
            logger.exception("[%s] 安排自动补跑失败", job_id)

    @staticmethod
    def _fast_pre() -> bool:
        try:
            from backend.config import get_config
            return bool(get_config().get("analysis", {}).get("pre_market_fast", True))
        except Exception:
            return True

    def register_jobs(self):
        """按 §7.1 注册任务。全部 max_instances=1 + coalesce=True。"""
        from backend import job_defs, jobs

        job_defs.register_all()

        paused = _paused_jobs()
        for job in jobs.all_jobs():
            if job.job_id in paused:
                # 默认暂停自动排期（见 DEFAULT_PAUSED_JOBS 的说明）：
                # 质量门未补齐前，不允许夜间回测自动产出"正式研究报告"。
                # 显式打日志，避免又变成"注册了但从不排期"这种静默状态
                # （这正是第一阶段 nightly_backtest 的真实缺陷）。
                logger.warning(
                    "[%s] 自动排期已暂停（质量门未补齐或显式暂停）；"
                    "仍可手动触发：python -m backend.jobs run %s",
                    job.job_id, job.job_id)
                continue

            trigger = trigger_for_job(job.job_id)

            if trigger is None:
                logger.info("[%s] 未配置 cron 表达式，仅支持手动/CLI 触发", job.job_id)
                continue

            self.scheduler.add_job(
                self._wrap(job.job_id),
                trigger,
                id=job.job_id,
                name=job.description or job.job_id,
                replace_existing=True,
                max_instances=1,                      # §7.5
                coalesce=True,                        # 堆积只补跑一次
                misfire_grace_time=job.misfire_grace_seconds,
            )
            logger.info("[%s] 已注册：%s", job.job_id, job.schedule_hint)

    # ── 生命周期 ────────────────────────────────────────────────────────
    def start(self) -> bool:
        """注册任务并竞争租约。旁观实例持续待命，可在租约过期后接管。"""
        from backend import scheduler_store as st

        st.init_db()
        st.reclaim_running()

        # 环境与存储目标守卫（§8.2）：记录本进程目标，供与 API 比对一致性。
        # 生产误连测试实例时明确报错，不静默继续跑任务。
        try:
            from backend import environment
            problems = environment.environment_violations()
            environment.record_target("scheduler")
            if problems:
                logger.error("调度器环境配置违规（readiness 将失败）: %s",
                             "；".join(problems))
            else:
                t = environment.mongo_summary()
                logger.info("调度器环境=%s，MongoDB 目标=%s:%s/%s",
                            environment.current_env(), t["host"], t["port"],
                            t["database"])
        except Exception as e:
            logger.warning("调度器环境守卫初始化失败: %s", e)

        # 所有实例都注册并启动 APScheduler；真正执行前由 _runner 再检查领导权。
        # 这样旁观实例以后抢到租约时无需重启即可接管。
        self.register_jobs()
        self.scheduler.start()

        acquired = self.try_acquire()
        if not acquired:
            holder = st.lease_holder() or {}
            logger.warning(
                "未获得调度领导权（当前持有者 %s，到期 %s）—— 本实例只旁观，不执行任务",
                holder.get("owner_id"), holder.get("expires_at"),
            )
        else:
            logger.info("已获得调度领导权: owner=%s ttl=%ss",
                        self.owner_id, LEASE_TTL_SECONDS)
        self._renew_thread = threading.Thread(
            target=self._renew_loop, name="lease-renew", daemon=True)
        self._renew_thread.start()
        self._touch_heartbeat()
        self._alert_thread = threading.Thread(
            target=self._alert_loop, name="alert-eval", daemon=True)
        self._alert_thread.start()
        logger.info("调度服务已启动：owner=%s，任务数=%d",
                    self.owner_id, len(self.scheduler.get_jobs()))
        return acquired

    def stop(self):
        logger.info("调度服务停止中...")
        self._stop.set()
        try:
            self.scheduler.shutdown(wait=False)
        except Exception:
            pass
        try:
            from backend import scheduler_store as st
            if self._is_leader and st.release_lease(self.owner_id):
                logger.info("已释放调度领导权")
        except Exception:
            logger.exception("释放租约失败")
        self._is_leader = False


def _check_dependencies() -> tuple[bool, list[str]]:
    """探测调度器**自己**的依赖（MySQL / MongoDB）。

    真实生产事故：量化后端与调度器连同一个 MySQL 却用了两套凭据，
    调度器那套 Access denied，从 09:30 起每 5 分钟失败一次，持续数小时。
    容器 healthcheck 全程报 `healthy` —— 因为旧检查只跑 `--healthcheck`，
    那是**进程心跳**，跟数据库通不通毫无关系。

    依赖状态必须由调度器自己探（不能复用 API 容器的 /health/ready：
    那是另一个容器的凭据与网络，正是这次事故里"全绿假象"的来源）。
    """
    problems: list[str] = []

    try:
        from backend.mysql_db import is_available
        if not is_available():
            problems.append("mysql 不可用")
    except Exception as e:
        problems.append(f"mysql 探测异常: {type(e).__name__}: {e}")

    try:
        from backend import db as mongo_db
        # 不能只看 mongo_status()：它反映的是**缓存**状态，
        # 而连接是惰性的 —— 实测生产里 Mongo 完全可用（16 集合/50738 根 K 线），
        # mongo_status() 却报 available=false、checked_at=null。
        # 用它做健康判定会产生**假阴性**，所以这里主动发一次真实查询。
        db = mongo_db.get_db()
        if db is None:
            # get_db() 失败时返回 None。不先判空会抛
            # `AttributeError: 'NoneType' object has no attribute 'command'`，
            # 让"连不上数据库"看起来像"代码有 bug"，掩盖真实原因。
            host, _port = mongo_db.mongo_target()
            problems.append(f"mongodb 不可用（目标 {host} 无法解析或连接）")
        else:
            db.command("ping")
    except Exception as e:
        problems.append(f"mongodb 不可用: {type(e).__name__}: {e}")

    return (not problems), problems


def _run_healthcheck(check_deps: bool = False) -> int:
    """容器 healthcheck：进程能读台账且心跳新鲜（可选：探测依赖）。"""
    try:
        from backend import scheduler_store as st
        st.init_db()
        if HEARTBEAT_FILE and os.path.exists(HEARTBEAT_FILE):
            with open(HEARTBEAT_FILE, encoding="utf-8") as f:
                ts = datetime.fromisoformat(f.read().strip())
            age = (datetime.now(SHANGHAI) - ts).total_seconds()
            if age > LEASE_TTL_SECONDS * 4:
                print(f"心跳过期 {age:.0f}s", file=sys.stderr)
                return 1
    except Exception as e:
        print(f"healthcheck 失败: {e}", file=sys.stderr)
        return 1

    if check_deps:
        ok, problems = _check_dependencies()
        if not ok:
            print("依赖不可用: " + "；".join(problems), file=sys.stderr)
            return 1

    return 0


def _validate_args(parser: argparse.ArgumentParser, args) -> str | None:
    """校验参数组合，返回错误信息（None 表示合法）。

    真实踩坑：`--check-deps` 原本只被 `--healthcheck` 分支消费，
    **单独传入时不会报错，而是继续往下走到启动调度服务主流程**。
    复核时因此意外拉起了两个「观察者」调度进程 —— 虽然租约机制
    阻止了重复执行任务（架构上是安全的），但这是明显的 CLI 陷阱：
    一个看起来像"只做检查"的开关，实际会把服务跑起来。

    CLI 必须做到「要么按预期做事，要么明确报错」，不能静默错义。
    """
    if args.check_deps and not args.healthcheck:
        return ("--check-deps 只能与 --healthcheck 一起使用"
                "（它用于容器 healthcheck 的依赖探测，本身不是独立动作）")
    if args.dry_run and not args.once:
        return "--dry-run 只能与 --once <JOB_ID> 一起使用"
    if args.once and args.healthcheck:
        return "--once 与 --healthcheck 不能同时使用"
    return None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m backend.scheduler_service")
    parser.add_argument("--healthcheck", action="store_true",
                        help="容器健康检查模式（只检查后退出，不启动调度服务）")
    parser.add_argument("--check-deps", action="store_true",
                        help="配合 --healthcheck：同时探测 MySQL/MongoDB")
    parser.add_argument("--once", metavar="JOB_ID",
                        help="只跑一个任务然后退出（调试用）")
    parser.add_argument("--dry-run", action="store_true", help="配合 --once 使用")
    args = parser.parse_args(argv)

    problem = _validate_args(parser, args)
    if problem:
        # argparse 的 error() 会打印用法并以退出码 2 结束 —— 与「检查失败」
        # （退出码 1）区分开，便于容器与脚本判断。
        parser.error(problem)

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    if args.healthcheck:
        # 健康检查是每 30 秒一次的短命进程：让它也往 scheduler.log 里写，
        # 就变成两个进程抢同一个滚动文件（rotation 时会互相踩），而它的输出
        # 本来就由 docker healthcheck 收集，不落盘没关系。
        return _run_healthcheck(check_deps=args.check_deps)

    from backend import logging_setup      # 在 basicConfig 之后挂文件 handler
    logging_setup.configure("scheduler")

    if args.once:
        from backend import jobs, scheduler_store as st
        import backend.job_defs  # noqa: F401  触发注册
        st.init_db()
        result = jobs.run_job(args.once, trigger_type="manual", dry_run=args.dry_run)
        return 0 if result["status"] in ("succeeded", "partial", "skipped") else 1

    service = SchedulerService()

    def _on_signal(signum, _frame):
        logger.info("收到信号 %s，准备退出", signum)
        service.stop()
        sys.exit(0)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass     # 非主线程或平台不支持

    service.start()
    try:
        while True:
            time.sleep(5)
    except (KeyboardInterrupt, SystemExit):
        service.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
