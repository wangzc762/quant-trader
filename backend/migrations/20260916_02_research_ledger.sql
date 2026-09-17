-- 迁移：20260916_02 研究任务台账（schema v3）
--
-- 目标：规格书 §9.4 —— 回测元数据、策略版本快照、周报索引。
--       完整回测结果**写文件**（data/reports/backtest/YYYY/MM/<id>.json），
--       这里只存元数据与摘要（§9.1：大结果不塞进 SQLite）。
--
-- 目标库：调度 SQLite `/app/data/scheduler.sqlite3`（与 v1/v2 同库）。
--         不涉及 MySQL / MongoDB。
--
-- 执行（服务器本机）：
--   sqlite3 /home/wzc/code/quant-trader/data/scheduler.sqlite3 \
--     < 20260916_02_research_ledger.sql
--
-- 也可让应用自建（推荐，幂等）：
--   python -c "from backend.research import store; store.ensure_schema()"
--
-- 回滚（§12.3：调度台账保留用于审计，不强制删除）：
--   保留：不执行任何操作。旧版本代码不读这些表。
--   彻底移除（⚠️ 会丢失历史回测索引，报告文件不受影响）：
--     DROP TABLE IF EXISTS weekly_reports;
--     DROP TABLE IF EXISTS strategy_versions;
--     DROP TABLE IF EXISTS backtest_runs;
--     DELETE FROM schema_version WHERE version = 3;
--   （用 DELETE 而不是 UPDATE：schema_version 的 version 是主键，
--     v1/v2 行已存在，UPDATE 过去会撞主键。）
--   ⛔ 不要删除整个 data 目录；不要动 mysql_db_data / MongoDB 卷；
--      不要删除 data/reports/ 下的报告文件。

PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=15000;

-- 回测元数据：唯一约束保证「同一策略版本/日期/标的池」只跑一次（§9.1 幂等）
CREATE TABLE IF NOT EXISTS backtest_runs (
    backtest_id      TEXT PRIMARY KEY,
    strategy_version TEXT NOT NULL,
    as_of_date       TEXT NOT NULL,
    universe_hash    TEXT NOT NULL,
    status           TEXT NOT NULL,
    started_at       TEXT NOT NULL,
    finished_at      TEXT,
    report_path      TEXT,
    report_sha256    TEXT,
    summary_json     TEXT,
    error_type       TEXT,
    error_message    TEXT,
    UNIQUE(strategy_version, as_of_date, universe_hash)
);

CREATE INDEX IF NOT EXISTS ix_backtest_asof
    ON backtest_runs(as_of_date DESC);

CREATE INDEX IF NOT EXISTS ix_backtest_version
    ON backtest_runs(strategy_version);

-- 策略版本快照（§9.2）：相同代码+配置 → 相同 version_id
CREATE TABLE IF NOT EXISTS strategy_versions (
    version_id    TEXT PRIMARY KEY,
    git_commit    TEXT,
    config_hash   TEXT,
    snapshot_json TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

-- 周报索引（§9.6）：JSON 与 Markdown 由同一数据对象生成
CREATE TABLE IF NOT EXISTS weekly_reports (
    report_id    TEXT PRIMARY KEY,
    iso_week     TEXT NOT NULL UNIQUE,
    status       TEXT NOT NULL,
    json_path    TEXT,
    md_path      TEXT,
    summary_json TEXT,
    created_at   TEXT NOT NULL
);

INSERT OR REPLACE INTO schema_version(version, applied_at)
VALUES (3, strftime('%Y-%m-%dT%H:%M:%S+08:00', 'now', '+8 hours'));
