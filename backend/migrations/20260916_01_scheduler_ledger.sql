-- 迁移：20260916_01 调度运行台账（scheduler ledger）
--
-- 目标：规格书 §6.2 的持久化运行台账。使用**独立 SQLite 文件**
--       `/app/data/scheduler.sqlite3`，不依赖 MongoDB，也避免污染
--       MySQL 正式账本库。
--
-- 重要：本迁移不由后端启动自动执行，而是由调度台账模块自行建表
--       （`backend/scheduler_store.py::init_db()`，幂等 CREATE IF NOT EXISTS）。
--       本文件是等价的 DDL 留档，供审计与手工恢复使用。
--
-- 执行（服务器本机）：
--   sqlite3 /home/wzc/code/quant-trader/data/scheduler.sqlite3 < 20260916_01_scheduler_ledger.sql
--
-- 也可让应用自建（推荐）：
--   python -c "from backend import scheduler_store as s; s.init_db(); print(s.schema_version())"
--
-- 回退（§12.3：调度 SQLite 可以保留用于审计，不强制删除）：
--   保留：不执行任何操作。旧版本代码不会读这些表，不影响回滚。
--   彻底移除：
--     DROP TABLE IF EXISTS scheduler_alert_state;
--     DROP TABLE IF EXISTS scheduler_events;
--     DROP TABLE IF EXISTS scheduler_leases;
--     DROP TABLE IF EXISTS scheduled_job_runs;
--     DROP TABLE IF EXISTS schema_version;
--   ⚠️ 不要删除整个 data 目录；不要动 mysql_db_data / MongoDB 卷。

PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=15000;

CREATE TABLE IF NOT EXISTS schema_version (
    version    INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

-- 运行台账：唯一约束 (job_id, occurrence_key, mode) 保证同一计划实例只执行一次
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

CREATE UNIQUE INDEX IF NOT EXISTS ux_runs_occurrence
    ON scheduled_job_runs(job_id, occurrence_key, mode);

CREATE INDEX IF NOT EXISTS ix_runs_job_started
    ON scheduled_job_runs(job_id, started_at DESC);

CREATE INDEX IF NOT EXISTS ix_runs_status
    ON scheduled_job_runs(status);

-- 领导权租约：单实例调度 + 进程异常退出后的过期恢复
CREATE TABLE IF NOT EXISTS scheduler_leases (
    lease_name   TEXT PRIMARY KEY,
    owner_id     TEXT NOT NULL,
    acquired_at  TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL
);

-- 阶段轨迹：任务中心展示用
CREATE TABLE IF NOT EXISTS scheduler_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT,
    job_id      TEXT,
    mode        TEXT,
    stage       TEXT,
    level       TEXT NOT NULL DEFAULT 'info',
    message     TEXT,
    duration_ms INTEGER,
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_events_run ON scheduler_events(run_id, id);

-- 告警激活状态：API 与独立 scheduler 容器跨进程共享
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

INSERT OR REPLACE INTO schema_version(version, applied_at)
VALUES (2, strftime('%Y-%m-%dT%H:%M:%S+08:00', 'now', '+8 hours'));
