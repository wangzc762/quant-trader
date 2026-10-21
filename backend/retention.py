"""保留策略：报告、运行台账与阶段事件不得无限增长（规格书 §10.1）。

「单个报告和日志不得无限增长」是明确的硬要求。三类数据各自有增长源：

1. `data/reports/backtest/**/*.json` —— 每天一次夜间回测，一次一份完整报告
   （含净值曲线，可达数百 KB）；
2. `data/reports/weekly/*` —— 每周两份（JSON + Markdown）；
3. `scheduler_events` —— **写入最频繁**：盘中每 5 分钟一次任务，每次至少
   写 start/finish 两条事件；一个交易日的盘中任务就是数百条，
   一年累积数十万行；
4. `scheduled_job_runs` —— 每次运行一条台账（含 summary_json），
   每天约 300 条，一年十余万行。

策略：
- 报告文件按**天数**保留（默认 180 天），按 mtime 删除；
- 台账事件按**条数 + 天数**双重保留，先按天数删，再按条数兜底；
- 运行台账同理，但保留期更长（默认 365 天），因为告警规则要读它；
- 删除后执行 `VACUUM`（可选）回收空间；
- 只在**领导实例**的维护任务里跑，避免多实例并发删同一批文件。

安全边界：只删除 `data/reports/` 下的文件与 `scheduler_events` /
`scheduled_job_runs` 两张表里的过期行。
**绝不**触碰 `data/audit/`（审计证据）、`scheduler.sqlite3` 的其它表、
MySQL / MongoDB 卷。
"""
import logging
import os
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger(__name__)
SHANGHAI = timezone(timedelta(hours=8))

# 默认保留期
DEFAULT_REPORT_KEEP_DAYS = 180
DEFAULT_EVENT_KEEP_DAYS = 90
DEFAULT_EVENT_KEEP_ROWS = 200_000
# 运行台账比事件留得久：它是「任务跑没跑过」的审计依据，告警规则也要读它
DEFAULT_RUN_KEEP_DAYS = 365
DEFAULT_RUN_KEEP_ROWS = 100_000

# 全市场成交额快照（选股兜底用）：每个交易日一份，留一个月足够跨长假
DEFAULT_UNIVERSE_KEEP_DAYS = 30

# 允许清理的报告子目录（白名单，避免误删）
CLEANABLE_REPORT_SUBDIRS = ("backtest", "weekly")

# 明确不清理的目录（审计证据必须保留）
PROTECTED_DIRS = ("audit",)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def reports_root() -> Path:
    from backend.research import store as rstore
    return rstore.data_root() / "reports"


def report_keep_days() -> int:
    return max(1, _env_int("REPORT_KEEP_DAYS", DEFAULT_REPORT_KEEP_DAYS))


def event_keep_days() -> int:
    return max(1, _env_int("EVENT_KEEP_DAYS", DEFAULT_EVENT_KEEP_DAYS))


def event_keep_rows() -> int:
    return max(1000, _env_int("EVENT_KEEP_ROWS", DEFAULT_EVENT_KEEP_ROWS))


def run_keep_days() -> int:
    return max(30, _env_int("RETENTION_RUN_DAYS", DEFAULT_RUN_KEEP_DAYS))


def run_keep_rows() -> int:
    return max(5000, _env_int("RETENTION_RUN_ROWS", DEFAULT_RUN_KEEP_ROWS))


# ── 报告文件 ────────────────────────────────────────────────────────────────

def universe_keep_days() -> int:
    return _env_int("UNIVERSE_SNAPSHOT_KEEP_DAYS", DEFAULT_UNIVERSE_KEEP_DAYS)


def prune_universe_amounts(keep_days: int | None = None,
                           dry_run: bool = False) -> dict:
    """清理 `universe_amounts` 成交额快照，只保留最近 keep_days 天。

    快照是"上一交易日成交额"的来源（选股兜底），容量很小（1700 只 ≈ 40KB/天），
    但它是每天新增一份的，长期不管就是一个只增不减的集合。
    """
    keep_days = keep_days if keep_days is not None else universe_keep_days()
    cutoff = (datetime.now(SHANGHAI) - timedelta(days=keep_days)).strftime("%Y-%m-%d")
    result = {"removed": 0, "kept": 0, "keep_days": keep_days}
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            result["skipped"] = "MongoDB 不可用"
            return result
        coll = db["universe_amounts"]
        stale = [d["_id"] for d in coll.find({"_id": {"$lt": cutoff}}, {"_id": 1})]
        result["kept"] = coll.count_documents({}) - len(stale)
        if stale and not dry_run:
            result["removed"] = coll.delete_many({"_id": {"$in": stale}}).deleted_count
        elif stale:
            result["would_remove"] = len(stale)
        return result
    except Exception as e:
        result["error"] = str(e)[:200]
        return result


def prune_reports(keep_days: int | None = None, dry_run: bool = False) -> dict:
    """删除过期报告文件。返回 {removed, freed_bytes, scanned, skipped}。

    只遍历 `reports/` 下白名单子目录；`audit/` 等保护目录不进入。
    """
    keep_days = keep_days if keep_days is not None else report_keep_days()
    cutoff = datetime.now(SHANGHAI) - timedelta(days=keep_days)
    cutoff_ts = cutoff.timestamp()

    result = {"removed": 0, "freed_bytes": 0, "scanned": 0,
              "skipped": 0, "keep_days": keep_days, "errors": []}

    root = reports_root()
    if not root.exists():
        return result

    for sub in CLEANABLE_REPORT_SUBDIRS:
        target = root / sub
        if not target.exists():
            continue
        if sub in PROTECTED_DIRS:          # 双保险
            continue
        try:
            files = [p for p in target.rglob("*") if p.is_file()]
        except OSError as e:
            result["errors"].append(f"{sub}: {type(e).__name__}")
            continue

        for path in files:
            # 跳过正在写入的临时文件（原子写的中间态）
            if ".tmp" in path.name:
                result["skipped"] += 1
                continue
            result["scanned"] += 1
            try:
                mtime = path.stat().st_mtime
            except OSError:
                result["skipped"] += 1
                continue
            if mtime >= cutoff_ts:
                continue
            try:
                size = path.stat().st_size
                if not dry_run:
                    path.unlink()
                result["removed"] += 1
                result["freed_bytes"] += size
            except OSError as e:
                result["errors"].append(f"{path.name}: {type(e).__name__}")

    if result["removed"]:
        logger.info("报告保留清理：删除 %d 个文件，释放 %.1f MB（保留 %d 天）",
                    result["removed"], result["freed_bytes"] / 1024 / 1024,
                    keep_days)
        _prune_empty_dirs(root)
    return result


def _prune_empty_dirs(root: Path) -> int:
    """删除清理后留下的空目录（保留 reports 根与保护目录）。"""
    removed = 0
    try:
        for sub in CLEANABLE_REPORT_SUBDIRS:
            target = root / sub
            if not target.exists():
                continue
            # 自底向上删空目录
            for path in sorted(target.rglob("*"), key=lambda p: len(p.parts),
                               reverse=True):
                if path.is_dir() and not any(path.iterdir()):
                    try:
                        path.rmdir()
                        removed += 1
                    except OSError:
                        pass
    except OSError:
        pass
    return removed


def reports_usage() -> dict:
    """报告目录占用统计（供监控/报告展示）。"""
    root = reports_root()
    out = {"root": str(root), "exists": root.exists(), "total_bytes": 0,
           "file_count": 0, "by_dir": {}}
    if not root.exists():
        return out
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        out["total_bytes"] += size
        out["file_count"] += 1
        rel = path.relative_to(root).parts[0] if path.relative_to(root).parts else "?"
        entry = out["by_dir"].setdefault(rel, {"bytes": 0, "files": 0})
        entry["bytes"] += size
        entry["files"] += 1
    return out


# ── 阶段事件 ────────────────────────────────────────────────────────────────

def prune_events(keep_days: int | None = None, keep_rows: int | None = None,
                 dry_run: bool = False, store=None) -> dict:
    """清理 `scheduler_events`。先按天数，再按条数兜底。

    `scheduler_events` 是写入最频繁的表（盘中每 5 分钟任务各写 2 条），
    必须双重限制，否则一年会累积数十万行。
    """
    from backend import scheduler_store as st
    st = store or st

    keep_days = keep_days if keep_days is not None else event_keep_days()
    keep_rows = keep_rows if keep_rows is not None else event_keep_rows()
    cutoff = (datetime.now(SHANGHAI) - timedelta(days=keep_days)).isoformat()

    result = {"removed_by_age": 0, "removed_by_rows": 0, "kept": 0,
              "keep_days": keep_days, "keep_rows": keep_rows}

    with st.get_conn() as conn:
        before = conn.execute("SELECT COUNT(*) FROM scheduler_events").fetchone()[0]

        if not dry_run:
            cur = conn.execute(
                "DELETE FROM scheduler_events WHERE created_at < ?", (cutoff,))
            result["removed_by_age"] = cur.rowcount or 0

            # 条数兜底：保留最新 keep_rows 条
            total = conn.execute("SELECT COUNT(*) FROM scheduler_events").fetchone()[0]
            if total > keep_rows:
                excess = total - keep_rows
                cur = conn.execute(
                    "DELETE FROM scheduler_events WHERE id IN ("
                    "  SELECT id FROM scheduler_events ORDER BY id ASC LIMIT ?)",
                    (excess,))
                result["removed_by_rows"] = cur.rowcount or 0

            after = conn.execute("SELECT COUNT(*) FROM scheduler_events").fetchone()[0]
            result["kept"] = after
        else:
            result["kept"] = before

    total_removed = result["removed_by_age"] + result["removed_by_rows"]
    if total_removed:
        logger.info("事件保留清理：删除 %d 条（按龄 %d / 按量 %d），保留 %d 条",
                    total_removed, result["removed_by_age"],
                    result["removed_by_rows"], result["kept"])
    return result


def prune_runs(keep_days: int | None = None, keep_rows: int | None = None,
               dry_run: bool = False, store=None) -> dict:
    """清理 `scheduled_job_runs`（运行台账），按天数 + 条数双重保留。

    台账每天新增约 300 条（盘中 5 分钟任务各写一条运行记录），一年十余万行。
    保留期比 `scheduler_events` 宽松得多（默认 365 天）：它是「任务跑没跑过」
    的审计依据，月度任务漏跑、连续失败等告警规则都要读它。

    正在运行的行（`finished_at IS NULL`）永远不删。
    """
    from backend import scheduler_store as st
    st = store or st

    keep_days = keep_days if keep_days is not None else run_keep_days()
    keep_rows = keep_rows if keep_rows is not None else run_keep_rows()
    cutoff = (datetime.now(SHANGHAI) - timedelta(days=keep_days)).isoformat()

    result = {"removed_by_age": 0, "removed_by_rows": 0, "kept": 0,
              "keep_days": keep_days, "keep_rows": keep_rows}

    try:
        with st.get_conn() as conn:
            result["kept"] = conn.execute(
                "SELECT COUNT(*) FROM scheduled_job_runs").fetchone()[0]
            if dry_run:
                return result

            cur = conn.execute(
                "DELETE FROM scheduled_job_runs "
                "WHERE started_at < ? AND finished_at IS NOT NULL", (cutoff,))
            result["removed_by_age"] = cur.rowcount or 0

            total = conn.execute(
                "SELECT COUNT(*) FROM scheduled_job_runs").fetchone()[0]
            if total > keep_rows:
                excess = total - keep_rows
                cur = conn.execute(
                    "DELETE FROM scheduled_job_runs WHERE finished_at IS NOT NULL "
                    "AND run_id IN (SELECT run_id FROM scheduled_job_runs "
                    "  WHERE finished_at IS NOT NULL "
                    "  ORDER BY started_at ASC LIMIT ?)",
                    (excess,))
                result["removed_by_rows"] = cur.rowcount or 0

            result["kept"] = conn.execute(
                "SELECT COUNT(*) FROM scheduled_job_runs").fetchone()[0]
    except sqlite3.Error as e:
        result["error"] = f"{type(e).__name__}: {e}"
        logger.warning("运行台账清理失败: %s", e)
        return result

    removed = result["removed_by_age"] + result["removed_by_rows"]
    if removed:
        logger.info("台账运行记录清理：删除 %d 条（按龄 %d / 按量 %d），保留 %d 条",
                    removed, result["removed_by_age"],
                    result["removed_by_rows"], result["kept"])
    return result


def vacuum(store=None) -> dict:
    """回收 SQLite 空间。返回删除前后的页数。

    VACUUM 会重写整个库，**只在领导实例的低峰期执行**。
    """
    from backend import scheduler_store as st
    st = store or st

    out = {"ok": False, "before_pages": None, "after_pages": None}
    try:
        with st.get_conn() as conn:
            out["before_pages"] = conn.execute("PRAGMA page_count").fetchone()[0]
        # VACUUM 不能在事务里跑，用独立连接
        with st._raw_conn() as conn:      # noqa: SLF001 - 同模块协作
            conn.execute("VACUUM")
            out["after_pages"] = conn.execute("PRAGMA page_count").fetchone()[0]
        out["ok"] = True
        logger.info("台账 VACUUM 完成：%s → %s 页",
                    out["before_pages"], out["after_pages"])
    except sqlite3.Error as e:
        out["error"] = f"{type(e).__name__}: {e}"
        logger.warning("台账 VACUUM 失败: %s", e)
    return out


def ledger_stats(store=None) -> dict:
    """台账规模统计（供监控与报告）。"""
    from backend import scheduler_store as st
    st = store or st

    out = {"runs": 0, "events": 0, "leases": 0, "db_bytes": 0}
    try:
        with st.get_conn() as conn:
            out["runs"] = conn.execute(
                "SELECT COUNT(*) FROM scheduled_job_runs").fetchone()[0]
            out["events"] = conn.execute(
                "SELECT COUNT(*) FROM scheduler_events").fetchone()[0]
            out["leases"] = conn.execute(
                "SELECT COUNT(*) FROM scheduler_leases").fetchone()[0]
        out["db_bytes"] = st.DB_PATH.stat().st_size if st.DB_PATH.exists() else 0
    except (sqlite3.Error, OSError) as e:
        out["error"] = f"{type(e).__name__}"
    return out


def prune_all(store=None, dry_run: bool = False,
              do_vacuum: bool | None = None) -> dict:
    """执行完整保留清理。供每日维护任务调用。"""
    if do_vacuum is None:
        do_vacuum = os.getenv("LEDGER_VACUUM", "true").strip().lower() in \
            ("1", "true", "yes", "on")

    result = {
        "reports": prune_reports(dry_run=dry_run),
        "events": prune_events(dry_run=dry_run, store=store),
        "runs": prune_runs(dry_run=dry_run, store=store),
        "universe_amounts": prune_universe_amounts(dry_run=dry_run),
    }
    if do_vacuum and not dry_run:
        result["vacuum"] = vacuum(store=store)
    result["ledger"] = ledger_stats(store=store)
    result["reports_usage"] = reports_usage()
    return result
