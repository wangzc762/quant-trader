"""调度运行台账（规格书 §6.2）。

用独立的 SQLite 文件 `/app/data/scheduler.sqlite3` 存调度元数据，
不依赖当前损坏的 MongoDB，也复用已有的持久化目录。

核心表：
- `scheduled_job_runs`：每次执行的运行记录，唯一约束
  `(job_id, occurrence_key, mode)` —— 同一计划实例只允许执行一次，
  这是幂等性的第二道保护（第一道是 APScheduler 的 max_instances=1）。
- `scheduler_leases`：领导权租约，保证单实例调度。
- `scheduler_events`：任务阶段事件，供任务中心追踪执行轨迹。
- `scheduler_alert_state`：活动告警状态，供 scheduler 与 API 跨进程共享。

设计约束：
- WAL 模式 + busy timeout，允许读写并发；
- 所有写入走短事务，不在事务里做业务计算；
- 只存调度元数据，行情/回测结果不入库；
- 迁移带版本表，可回滚（见 migrations/20260916_01_scheduler_ledger.sql）。
"""
import json
import logging
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

SHANGHAI = timezone(timedelta(hours=8))

# 台账路径可配置，便于隔离测试
DB_PATH = Path(os.getenv("SCHEDULER_DB_PATH")
               or (Path(__file__).parent.parent / "data" / "scheduler.sqlite3"))

SCHEMA_VERSION = 2

# 允许的状态：禁止「跑到函数末尾就算成功」（规格书 §7.4）
STATUS_PENDING = "pending"
STATUS_RUNNING = "running"
STATUS_SUCCEEDED = "succeeded"
STATUS_PARTIAL = "partial"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"

TERMINAL_STATUSES = (STATUS_SUCCEEDED, STATUS_PARTIAL, STATUS_FAILED, STATUS_SKIPPED)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (
    version    INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scheduled_job_runs (
    run_id          TEXT PRIMARY KEY,
    job_id          TEXT NOT NULL,
    occurrence_key  TEXT NOT NULL,
    mode            TEXT NOT NULL DEFAULT 'system',
    trigger_type    TEXT NOT NULL DEFAULT 'schedule',
    scheduled_for   TEXT,
    started_at      TEXT,
    finished_at     TEXT,
    status          TEXT NOT NULL DEFAULT 'pending',
    attempt         INTEGER NOT NULL DEFAULT 1,
    code_version    TEXT,
    summary_json    TEXT,
    error_type      TEXT,
    error_message   TEXT,
    heartbeat_at    TEXT,
    created_at      TEXT NOT NULL,
    duration_ms     INTEGER
);

-- 同一计划实例只能执行一次：这是重复触发的硬保护
CREATE UNIQUE INDEX IF NOT EXISTS ux_runs_occurrence
    ON scheduled_job_runs(job_id, occurrence_key, mode);

CREATE INDEX IF NOT EXISTS ix_runs_job_started
    ON scheduled_job_runs(job_id, started_at DESC);

CREATE INDEX IF NOT EXISTS ix_runs_status
    ON scheduled_job_runs(status);

CREATE TABLE IF NOT EXISTS scheduler_leases (
    lease_name   TEXT PRIMARY KEY,
    owner_id     TEXT NOT NULL,
    acquired_at  TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scheduler_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id     TEXT,
    job_id     TEXT,
    mode       TEXT,
    stage      TEXT,
    level      TEXT NOT NULL DEFAULT 'info',
    message    TEXT,
    duration_ms INTEGER,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_events_run ON scheduler_events(run_id, id);

CREATE TABLE IF NOT EXISTS scheduler_alert_state (
    alert_key    TEXT PRIMARY KEY,
    severity     TEXT NOT NULL,
    title        TEXT NOT NULL,
    detail       TEXT,
    context_json TEXT,
    created_at   TEXT NOT NULL,
    active       INTEGER NOT NULL DEFAULT 1,
    updated_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_alerts_active
    ON scheduler_alert_state(active, updated_at DESC);
"""


def _now_iso() -> str:
    return datetime.now(SHANGHAI).isoformat()


def _parse_iso(text: Optional[str]) -> Optional[datetime]:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(str(text))
        return dt if dt.tzinfo else dt.replace(tzinfo=SHANGHAI)
    except ValueError:
        return None


def utc_now() -> datetime:
    return datetime.now(SHANGHAI)


class DuplicateOccurrence(Exception):
    """该 (job_id, occurrence_key, mode) 已经存在运行记录。

    调用方应把它当作「这个计划实例已经跑过了」处理 —— 跳过而不是重跑。
    """

    def __init__(self, job_id: str, occurrence_key: str, mode: str, run_id: str = ""):
        self.job_id = job_id
        self.occurrence_key = occurrence_key
        self.mode = mode
        self.run_id = run_id
        super().__init__(
            f"occurrence 已存在: job={job_id} key={occurrence_key} mode={mode}"
            + (f" run_id={run_id}" if run_id else "")
        )


@contextmanager
def get_conn():
    """连接台账数据库。WAL + busy timeout，短事务。

    首次调用会自动建表 —— 所有公开函数都走这里，调用方不需要记得先 init_db。

    `_initialized` 记录的是**哪个路径**已经建过表，而不是一个裸布尔：
    数据库文件被重建（卷重挂、测试换路径）时布尔仍为 True，
    于是 `no such table` 会一直报下去。这里每次都核对实际 schema。
    """
    _ensure_ready()
    with _raw_conn() as conn:
        yield conn


def _ensure_ready() -> None:
    """确保当前 DB_PATH 的表已存在。路径变化或表缺失时重新建表。"""
    global _initialized_path
    if _initialized_path != str(DB_PATH):
        init_db()
        return

    # 同一路径也可能被外部重建（删文件、换卷），核对一次真实 schema
    try:
        with _raw_conn() as conn:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
                " AND name='scheduled_job_runs'").fetchone()
            if row is None:
                logger.warning("台账表缺失（文件被重建？），重新建表: %s", DB_PATH)
                init_db()
    except sqlite3.Error as e:
        logger.warning("台账 schema 核对失败，尝试重建: %s", e)
        init_db()


@contextmanager
def _raw_conn():
    """底层连接。init_db 自己用它，避免与 get_conn 的自动建表互相递归。"""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA synchronous=NORMAL")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# 已建表的 DB 路径（不是布尔：路径变了就必须重建）
_initialized_path: str | None = None
_init_lock = __import__("threading").Lock()


def ensure_initialized() -> None:
    """确保表已建好（幂等）。"""
    init_db()


def init_db() -> None:
    """建表（幂等）。用 _raw_conn，避免与 get_conn 的自动建表递归。"""
    global _initialized_path
    with _raw_conn() as conn:
        conn.executescript(_SCHEMA)
        row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
        current = row["v"] if row and row["v"] is not None else 0
        if current < SCHEMA_VERSION:
            conn.execute(
                "INSERT OR REPLACE INTO schema_version(version, applied_at) VALUES (?,?)",
                (SCHEMA_VERSION, _now_iso()),
            )
    _initialized_path = str(DB_PATH)
    logger.debug("调度台账就绪: %s (schema v%s)", DB_PATH, SCHEMA_VERSION)


def schema_version() -> int:
    try:
        with get_conn() as conn:
            row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
            return int(row["v"]) if row and row["v"] is not None else 0
    except sqlite3.Error:
        return 0


# ── 运行记录 ────────────────────────────────────────────────────────────────

def start_run(job_id: str, occurrence_key: str, mode: str = "system",
              trigger_type: str = "schedule",
              scheduled_for: Optional[str] = None,
              code_version: Optional[str] = None,
              attempt: int = 1,
              allow_rerun: bool = False) -> str:
    """登记一次运行并返回 run_id。

    唯一约束保证同一计划实例只成功插入一次；重复触发抛 DuplicateOccurrence。
    `allow_rerun=True` 用于「恢复执行」——新建一条 attempt+1 的记录，
    但 occurrence_key 加后缀避免撞唯一约束。
    """
    run_id = str(uuid.uuid4())
    if allow_rerun:
        occurrence_key = f"{occurrence_key}#retry{attempt}"

    with get_conn() as conn:
        existing = conn.execute(
            "SELECT run_id FROM scheduled_job_runs"
            " WHERE job_id=? AND occurrence_key=? AND mode=?",
            (job_id, occurrence_key, mode),
        ).fetchone()
        if existing:
            raise DuplicateOccurrence(job_id, occurrence_key, mode, existing["run_id"])

        try:
            conn.execute(
                """INSERT INTO scheduled_job_runs
                   (run_id, job_id, occurrence_key, mode, trigger_type, scheduled_for,
                    started_at, status, attempt, code_version, heartbeat_at, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (run_id, job_id, occurrence_key, mode, trigger_type, scheduled_for,
                 _now_iso(), STATUS_RUNNING, attempt, code_version, _now_iso(), _now_iso()),
            )
        except sqlite3.IntegrityError as e:
            # 并发插入：另一实例抢先了。唯一约束在这里救场（§11.1）
            raise DuplicateOccurrence(job_id, occurrence_key, mode) from e
    return run_id


def finish_run(run_id: str, status: str, summary: Optional[dict] = None,
               error_type: Optional[str] = None,
               error_message: Optional[str] = None) -> None:
    """收尾一次运行：写终态、摘要和脱敏错误。"""
    if status not in TERMINAL_STATUSES:
        raise ValueError(f"非法终态: {status}（允许 {TERMINAL_STATUSES}）")

    summary_json = None
    if summary is not None:
        try:
            summary_json = json.dumps(summary, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            summary_json = json.dumps({"_unserializable": True})

    with get_conn() as conn:
        row = conn.execute(
            "SELECT started_at FROM scheduled_job_runs WHERE run_id=?", (run_id,)
        ).fetchone()
        started = _parse_iso(row["started_at"]) if row else None
        duration_ms = None
        if started:
            duration_ms = int((datetime.now(SHANGHAI) - started).total_seconds() * 1000)

        conn.execute(
            """UPDATE scheduled_job_runs
               SET status=?, finished_at=?, summary_json=?,
                   error_type=?, error_message=?, duration_ms=?, heartbeat_at=?
               WHERE run_id=?""",
            (status, _now_iso(), summary_json,
             _redact(error_type), _redact(error_message), duration_ms, _now_iso(), run_id),
        )


def heartbeat(run_id: str) -> None:
    """长任务心跳，用于识别卡死。"""
    with get_conn() as conn:
        conn.execute(
            "UPDATE scheduled_job_runs SET heartbeat_at=? WHERE run_id=?",
            (_now_iso(), run_id),
        )


def _redact(text: Optional[str]) -> Optional[str]:
    """错误信息脱敏：不允许密码/Token/连接串落库（规格书 §10.1）。"""
    if not text:
        return text
    from backend.redaction import redact
    return redact(text, max_length=2000)


def get_run(run_id: str) -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM scheduled_job_runs WHERE run_id=?", (run_id,)
        ).fetchone()
    return _row_to_run(row) if row else None


def list_runs(job_id: Optional[str] = None, status: Optional[str] = None,
              mode: Optional[str] = None, limit: int = 50,
              offset: int = 0) -> list[dict]:
    sql = "SELECT * FROM scheduled_job_runs WHERE 1=1"
    params: list[Any] = []
    if job_id:
        sql += " AND job_id=?"
        params.append(job_id)
    if status:
        sql += " AND status=?"
        params.append(status)
    if mode:
        sql += " AND mode=?"
        params.append(mode)
    sql += " ORDER BY COALESCE(started_at, created_at) DESC LIMIT ? OFFSET ?"
    params.extend([max(1, min(int(limit), 500)), max(0, int(offset))])

    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_row_to_run(r) for r in rows]


def latest_run(job_id: str, mode: Optional[str] = None) -> Optional[dict]:
    sql = "SELECT * FROM scheduled_job_runs WHERE job_id=?"
    params: list[Any] = [job_id]
    if mode:
        sql += " AND mode=?"
        params.append(mode)
    sql += " ORDER BY COALESCE(started_at, created_at) DESC LIMIT 1"
    with get_conn() as conn:
        row = conn.execute(sql, params).fetchone()
    return _row_to_run(row) if row else None


def occurrence_exists(job_id: str, occurrence_key: str, mode: str) -> bool:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM scheduled_job_runs"
            " WHERE job_id=? AND occurrence_key=? AND mode=? LIMIT 1",
            (job_id, occurrence_key, mode),
        ).fetchone()
    return row is not None


def count_runs_by_status(job_id: Optional[str] = None) -> dict[str, int]:
    """指标：各状态计数（规格书 §10.2）。"""
    sql = "SELECT status, COUNT(*) AS n FROM scheduled_job_runs"
    params: list[Any] = []
    if job_id:
        sql += " WHERE job_id=?"
        params.append(job_id)
    sql += " GROUP BY status"
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    return {r["status"]: r["n"] for r in rows}


def _row_to_run(row: sqlite3.Row) -> dict:
    d = dict(row)
    raw = d.pop("summary_json", None)
    if raw:
        try:
            d["summary"] = json.loads(raw)
        except (TypeError, ValueError):
            d["summary"] = {"_raw": raw[:500]}
    else:
        d["summary"] = None
    return d


# ── 领导权租约 ──────────────────────────────────────────────────────────────

DEFAULT_LEASE = "quant-scheduler"


def acquire_lease(owner_id: str, ttl_seconds: int = 90,
                  lease_name: str = DEFAULT_LEASE) -> bool:
    """尝试获取/续约领导权。返回是否持有。

    租约过期后其他实例可以抢占 —— 这是进程异常退出后的恢复路径（§6.2）。
    """
    now = datetime.now(SHANGHAI)
    expires = now + timedelta(seconds=ttl_seconds)
    with get_conn() as conn:
        # 立即开启写事务，避免两个实例同时读到「无人持有」
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT owner_id, expires_at FROM scheduler_leases WHERE lease_name=?",
            (lease_name,),
        ).fetchone()

        if row is None:
            conn.execute(
                "INSERT INTO scheduler_leases"
                " (lease_name, owner_id, acquired_at, expires_at, heartbeat_at)"
                " VALUES (?,?,?,?,?)",
                (lease_name, owner_id, _now_iso(), expires.isoformat(), _now_iso()),
            )
            return True

        exp = _parse_iso(row["expires_at"])
        if row["owner_id"] == owner_id or exp is None or exp <= now:
            conn.execute(
                "UPDATE scheduler_leases SET owner_id=?, expires_at=?, heartbeat_at=?"
                " WHERE lease_name=?",
                (owner_id, expires.isoformat(), _now_iso(), lease_name),
            )
            return True
        return False


def release_lease(owner_id: str, lease_name: str = DEFAULT_LEASE) -> bool:
    """主动释放领导权（优雅停机用）。"""
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM scheduler_leases WHERE lease_name=? AND owner_id=?",
            (lease_name, owner_id),
        )
        return cur.rowcount > 0


def lease_holder(lease_name: str = DEFAULT_LEASE) -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM scheduler_leases WHERE lease_name=?", (lease_name,)
        ).fetchone()
    if not row:
        return None
    d = dict(row)
    exp = _parse_iso(d["expires_at"])
    d["expired"] = bool(exp and exp <= datetime.now(SHANGHAI))
    return d


# ── 轨迹事件 ────────────────────────────────────────────────────────────────

def log_event(run_id: Optional[str], job_id: Optional[str], stage: str,
              message: str, level: str = "info", mode: Optional[str] = None,
              duration_ms: Optional[int] = None) -> None:
    """记录阶段事件，供任务中心展示。"""
    try:
        with get_conn() as conn:
            conn.execute(
                """INSERT INTO scheduler_events
                   (run_id, job_id, mode, stage, level, message, duration_ms, created_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (run_id, job_id, mode, stage, level, _redact(message)[:1000] if message else None,
                 duration_ms, _now_iso()),
            )
    except sqlite3.Error as e:
        logger.warning("写调度事件失败: %s", e)


def list_events(run_id: str, limit: int = 200) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM scheduler_events WHERE run_id=? ORDER BY id ASC LIMIT ?",
            (run_id, max(1, min(int(limit), 1000))),
        ).fetchall()
    return [dict(r) for r in rows]


def reclaim_running(owner_stale_seconds: int = 600) -> int:
    """把心跳过期的 running 记录标成 failed（进程崩溃/被 kill 的残留）。

    返回回收条数。避免台账里永远躺着「运行中」的僵尸记录。
    """
    cutoff = datetime.now(SHANGHAI) - timedelta(seconds=owner_stale_seconds)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT run_id, COALESCE(heartbeat_at, started_at) AS hb"
            " FROM scheduled_job_runs WHERE status=?", (STATUS_RUNNING,)
        ).fetchall()
        stale = [r["run_id"] for r in rows
                 if (_parse_iso(r["hb"]) or cutoff) < cutoff]
        for rid in stale:
            conn.execute(
                """UPDATE scheduled_job_runs
                   SET status=?, finished_at=?, error_type=?, error_message=?
                   WHERE run_id=?""",
                (STATUS_FAILED, _now_iso(), "StaleRun",
                 "进程未正常结束，运行记录被租约回收", rid),
            )
    if stale:
        logger.warning("回收 %d 条僵尸运行记录", len(stale))
    return len(stale)


# ── 跨进程告警状态 ─────────────────────────────────────────────────────────

def upsert_alerts(alerts: list[dict]) -> None:
    """持久化当前激活告警，使 API 与独立 scheduler 容器看到同一状态。"""
    if not alerts:
        return
    with get_conn() as conn:
        for alert in alerts:
            conn.execute(
                """INSERT INTO scheduler_alert_state
                   (alert_key,severity,title,detail,context_json,created_at,active,updated_at)
                   VALUES (?,?,?,?,?,?,1,?)
                   ON CONFLICT(alert_key) DO UPDATE SET
                     severity=excluded.severity,title=excluded.title,
                     detail=excluded.detail,context_json=excluded.context_json,
                     active=1,updated_at=excluded.updated_at""",
                (alert.get("key"), alert.get("severity", "warning"),
                 alert.get("title", ""), _redact(alert.get("detail")),
                 json.dumps(alert.get("context") or {}, ensure_ascii=False, default=str),
                 alert.get("created_at") or _now_iso(), _now_iso()),
            )


def resolve_alerts(keys: list[str]) -> None:
    if not keys:
        return
    placeholders = ",".join("?" for _ in keys)
    with get_conn() as conn:
        conn.execute(
            f"UPDATE scheduler_alert_state SET active=0, updated_at=? "
            f"WHERE alert_key IN ({placeholders})",
            [_now_iso(), *keys],
        )


def list_active_alerts() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM scheduler_alert_state WHERE active=1 ORDER BY updated_at DESC"
        ).fetchall()
    result = []
    for row in rows:
        d = dict(row)
        try:
            context = json.loads(d.get("context_json") or "{}")
        except (TypeError, ValueError):
            context = {}
        result.append({
            "key": d["alert_key"], "severity": d["severity"],
            "title": d["title"], "detail": d.get("detail") or "",
            "context": context, "created_at": d["created_at"],
        })
    return result


def clear_alerts() -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM scheduler_alert_state")
