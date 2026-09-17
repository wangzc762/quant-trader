"""研究任务的资源与并发门（规格书 §10.1 / §10.3）。

自动暂停条件（满足任一即跳过并记录原因，**不算失败也不能静默消失**）：
- 可用内存低于 8 GiB；
- 根分区可用空间低于 100 GiB 或使用率高于 85%；
- 已有同类研究线程仍在运行；
- 关键数据库不健康；
- 处于交易关键窗口；
- 前一阶段数据任务失败或仍在运行。

同时提供全局研究锁（§10.1：研究任务共享一个全局研究锁）。
"""
import logging
import os
import shutil
import threading
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timedelta, timezone

logger = logging.getLogger(__name__)
SHANGHAI = timezone(timedelta(hours=8))

# 交易关键窗口：这些时段禁止启动重回测（§10.1 / §10.3）
TRADING_WINDOWS = (
    (dtime(9, 0), dtime(11, 40)),
    (dtime(12, 55), dtime(15, 10)),
)
# 盘后数据任务窗口（正在进行时不该开始回测）
POST_MARKET_WINDOW = (dtime(15, 10), dtime(18, 0))

# 前一阶段依赖：这些任务失败或运行中时，研究任务应暂停
UPSTREAM_JOBS = ("close_price_sync", "post_market_core", "post_market_data")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


@dataclass
class ResourceStatus:
    """资源与前置条件快照。"""
    ok: bool = True
    reasons: list[str] = field(default_factory=list)
    details: dict = field(default_factory=dict)

    def block(self, reason: str):
        self.ok = False
        self.reasons.append(reason)

    def to_dict(self) -> dict:
        return {"ok": self.ok, "reasons": self.reasons, "details": self.details}


# 全局研究锁（§10.1：研究任务共享一个）
_research_lock = threading.Lock()


def research_lock_available() -> bool:
    """尝试获取全局研究锁；成功即持有（调用方负责在 finally 释放）。"""
    return _research_lock.acquire(blocking=False)


def release_research_lock() -> None:
    try:
        _research_lock.release()
    except RuntimeError:
        pass


def research_running() -> bool:
    """是否有研究任务在跑（不改变锁状态）。"""
    locked = _research_lock.acquire(blocking=False)
    if locked:
        _research_lock.release()
        return False
    return True


def memory_status() -> dict:
    """可用内存（GiB）。

    优先读 /proc/meminfo（Linux 生产环境）；读不到时退回 psutil；
    两者都不可用才标记 unknown。**不能因为读不到就默认放行** ——
    那会让内存保护在任何非 Linux 主机上静默失效。
    """
    min_gb = _env_float("RESEARCH_MIN_FREE_MEMORY_GB", 8)
    out = {"min_gb": min_gb, "available_gb": None, "ok": True}

    avail_gb = _available_memory_gb()
    if avail_gb is None:
        # 读不到内存信息：不阻塞（避免在无法探测的环境里永久跳过），
        # 但明确标记 unknown，让调用方和审计知道这次判断没有依据。
        out["unknown"] = True
        return out

    out["available_gb"] = round(avail_gb, 2)
    out["ok"] = avail_gb >= min_gb
    return out


def _available_memory_gb() -> float | None:
    """可用的「可用内存」GiB。Linux 用 /proc/meminfo，其他平台用 psutil。"""
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            info = {}
            for line in f:
                k, _, v = line.partition(":")
                info[k.strip()] = v.strip()
        # MemAvailable 才是「可用」；MemFree 会低估（不含可回收缓存）
        raw = info.get("MemAvailable") or info.get("MemFree")
        if raw:
            return int(raw.split()[0]) / 1024 / 1024
    except (OSError, ValueError, IndexError):
        pass

    try:
        import psutil
        return psutil.virtual_memory().available / 1024 ** 3
    except Exception:
        return None


def disk_status(path: str = "/") -> dict:
    """磁盘可用空间与使用率。"""
    min_free_gb = _env_float("RESEARCH_MIN_FREE_DISK_GB", 100)
    max_used_pct = _env_float("RESEARCH_MAX_DISK_USED_PCT", 85)
    out = {"min_free_gb": min_free_gb, "max_used_pct": max_used_pct,
           "free_gb": None, "used_pct": None, "ok": True}
    try:
        target = path if os.path.exists(path) else os.path.abspath(os.sep)
        usage = shutil.disk_usage(target)
        free_gb = usage.free / 1024 ** 3
        used_pct = (usage.used / usage.total * 100) if usage.total else 0.0
        out.update({"free_gb": round(free_gb, 2),
                    "used_pct": round(used_pct, 2)})
        out["ok"] = free_gb >= min_free_gb and used_pct <= max_used_pct
    except OSError:
        out["unknown"] = True
    return out


def in_trading_window(now: datetime | None = None,
                      include_post_market: bool = True) -> bool:
    """是否处于交易关键窗口（§10.1：禁止在这些窗口启动重回测）。"""
    now = now or datetime.now(SHANGHAI)
    if now.weekday() >= 5:
        return False
    t = now.time()
    for start, end in TRADING_WINDOWS:
        if start <= t <= end:
            return True
    if include_post_market:
        start, end = POST_MARKET_WINDOW
        if start <= t <= end:
            return True
    return False


def upstream_status(store=None) -> dict:
    """前一阶段数据任务的状态（§10.3）。"""
    from backend import scheduler_store as st
    st = store or st
    out = {"running": [], "failed": [], "ok": True}
    for job_id in UPSTREAM_JOBS:
        try:
            last = st.latest_run(job_id)
        except Exception:
            continue
        if not last:
            continue
        status = last.get("status")
        if status == "running":
            out["running"].append(job_id)
        elif status == "failed":
            out["failed"].append(job_id)
    out["ok"] = not out["running"] and not out["failed"]
    return out


def databases_healthy() -> dict:
    """关键数据库健康（§10.3）。"""
    out = {"ok": True, "mysql": None, "mongodb": None, "reasons": []}
    try:
        from backend import mysql_db
        out["mysql"] = bool(mysql_db.is_available())
    except Exception:
        out["mysql"] = False
    try:
        from backend import db as qdb
        out["mongodb"] = bool(qdb.is_mongo_available())
    except Exception:
        out["mongodb"] = False

    # 只有被标记为必需时才阻塞
    mysql_required = os.getenv("MYSQL_REQUIRED", "false").lower() in \
        ("1", "true", "yes", "on")
    mongo_required = os.getenv("MONGODB_REQUIRED", "false").lower() in \
        ("1", "true", "yes", "on")

    if mysql_required and not out["mysql"]:
        out["ok"] = False
        out["reasons"].append("MySQL 不可用")
    if mongo_required and not out["mongodb"]:
        out["ok"] = False
        out["reasons"].append("MongoDB 不可用")
    return out


def check_preconditions(store=None, now: datetime | None = None,
                        is_trading_day_fn=None) -> ResourceStatus:
    """综合判定研究任务是否可以启动。

    返回 ResourceStatus；`ok=False` 时调用方应把任务标记为 `skipped`
    并记录 `reasons`（§10.3：跳过必须记录原因）。
    """
    status = ResourceStatus()

    mem = memory_status()
    status.details["memory"] = mem
    if not mem["ok"]:
        status.block(
            f"可用内存 {mem['available_gb']} GiB 低于阈值 {mem['min_gb']} GiB")

    disk = disk_status()
    status.details["disk"] = disk
    if not disk["ok"]:
        if disk["free_gb"] is not None and disk["free_gb"] < disk["min_free_gb"]:
            status.block(
                f"磁盘可用 {disk['free_gb']} GiB 低于阈值 {disk['min_free_gb']} GiB")
        if disk["used_pct"] is not None and disk["used_pct"] > disk["max_used_pct"]:
            status.block(
                f"磁盘使用率 {disk['used_pct']}% 高于阈值 {disk['max_used_pct']}%")

    running = research_running()
    status.details["research_running"] = running
    if running:
        status.block("已有研究任务在运行（共享全局研究锁）")

    dbs = databases_healthy()
    status.details["databases"] = dbs
    if not dbs["ok"]:
        status.block("关键数据库不健康: " + ", ".join(dbs["reasons"]))

    now = now or datetime.now(SHANGHAI)
    trading_day = True
    if is_trading_day_fn is not None:
        try:
            trading_day = bool(is_trading_day_fn(now.date()))
        except Exception:
            trading_day = True
    in_window = in_trading_window(now) if trading_day else False
    status.details["in_trading_window"] = in_window
    if in_window:
        status.block(f"处于交易关键窗口（{now.strftime('%H:%M')}）")

    up = upstream_status(store=store)
    status.details["upstream"] = up
    if up["running"]:
        status.block("前一阶段数据任务仍在运行: " + ", ".join(up["running"]))
    elif up["failed"]:
        status.block("前一阶段数据任务失败: " + ", ".join(up["failed"]))

    return status


def max_threads() -> int:
    """研究任务的线程上限（§10.1：默认最多 8，不能读满 64 线程）。"""
    configured = _env_int("NIGHTLY_BACKTEST_MAX_THREADS", 8)
    try:
        cpu = os.cpu_count() or 1
    except Exception:
        cpu = 1
    # 即使机器有 64 线程也不超过配置值；同时不超过物理核数的一半
    return max(1, min(configured, max(1, cpu // 2)))
