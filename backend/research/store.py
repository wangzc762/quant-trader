"""研究任务存储：回测元数据与报告文件（规格书 §9.4）。

原则（§9.1）：
- **大结果写文件**，SQLite 只存元数据和摘要；
- 同一策略/日期/样本/模式幂等（唯一约束）；
- 写文件采用**临时文件 + 原子重命名**，防止进程中断留下半个报告。
"""
import hashlib
import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)
SHANGHAI = timezone(timedelta(hours=8))

# 数据根目录：容器内是 /app/data，本地是项目 data/。
# **每次调用时解析**，不在导入时固化 —— 否则 QUANT_DATA_DIR 在导入后变更
# （测试、嵌入式调用、运维改配置）会让「写报告」和「清理报告」指向不同目录，
# 出现报告写到 A 而保留策略删 B 的分裂。
def data_root() -> Path:
    configured = (os.getenv("QUANT_DATA_DIR") or "").strip()
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parent.parent.parent / "data"


def backtest_report_dir() -> Path:
    return data_root() / "reports" / "backtest"


def weekly_report_dir() -> Path:
    return data_root() / "reports" / "weekly"


def _now_iso() -> str:
    return datetime.now(SHANGHAI).isoformat()


def atomic_write_text(path: Path, text: str) -> str:
    """原子写文本：写临时文件 → fsync → 重命名。返回 SHA-256。

    任何一步失败都不会留下半个目标文件（§9.4）。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp-{uuid.uuid4().hex[:8]}")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)          # 原子重命名
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> Optional[str]:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


# ── 回测元数据 ──────────────────────────────────────────────────────────────

def backtest_report_path(backtest_id: str, as_of_date: str) -> Path:
    """data/reports/backtest/YYYY/MM/<backtest_id>.json（§9.4）。"""
    try:
        y, m = as_of_date.split("-")[:2]
    except (ValueError, AttributeError):
        y, m = str(datetime.now(SHANGHAI).year), "01"
    return backtest_report_dir() / y / m / f"{backtest_id}.json"


def ensure_schema() -> None:
    """建研究相关表（幂等）。schema v3。"""
    from backend import scheduler_store as st
    with st.get_conn() as conn:
        conn.executescript(_SCHEMA_V3)
        row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
        current = int(row["v"]) if row and row["v"] is not None else 0
        if current < 3:
            conn.execute(
                "INSERT OR REPLACE INTO schema_version(version, applied_at)"
                " VALUES (?,?)", (3, _now_iso()))


_SCHEMA_V3 = """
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

CREATE TABLE IF NOT EXISTS strategy_versions (
    version_id   TEXT PRIMARY KEY,
    git_commit   TEXT,
    config_hash  TEXT,
    snapshot_json TEXT NOT NULL,
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS weekly_reports (
    report_id    TEXT PRIMARY KEY,
    iso_week     TEXT NOT NULL UNIQUE,
    status       TEXT NOT NULL,
    json_path    TEXT,
    md_path      TEXT,
    summary_json TEXT,
    created_at   TEXT NOT NULL
);
"""


def universe_hash_of(codes) -> str:
    """标的池哈希：排序后哈希，保证同池同键（幂等的前提）。"""
    normalized = sorted({str(c).strip() for c in (codes or []) if str(c).strip()})
    blob = "|".join(normalized)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class DuplicateBacktest(Exception):
    """同一 (strategy_version, as_of_date, universe_hash) 已有**成功**记录。"""

    def __init__(self, backtest_id: str):
        self.backtest_id = backtest_id
        super().__init__(f"回测已存在且幂等: {backtest_id}")


# 被视为「已产出有效结果」的终态：只有这些状态才阻止重跑。
# `failed` **不**阻断重试 —— 否则一次代码缺陷造成的失败会把该
# (版本, 日期, 池) 永久锁死，即便缺陷已修复也无法重跑（实测踩到过）。
_BLOCKING_STATUSES = ("succeeded", "partial")


def start_backtest(strategy_version: str, as_of_date: str,
                   universe_hash: str, allow_rerun_of_failed: bool = True) -> str:
    """登记一次回测，返回 backtest_id。

    幂等语义（§9.1「同一策略、日期、样本和模式必须幂等」）：
    - 已存在 `succeeded` / `partial` 记录 → 抛 DuplicateBacktest（不重复计算）；
    - 已存在 `failed` / `running` 记录 → 默认允许重跑，并**复用同一行**更新，
      避免历史里堆一堆同键的失败行。
    """
    ensure_schema()
    backtest_id = str(uuid.uuid4())
    from backend import scheduler_store as st
    with st.get_conn() as conn:
        existing = conn.execute(
            "SELECT backtest_id, status FROM backtest_runs"
            " WHERE strategy_version=? AND as_of_date=? AND universe_hash=?",
            (strategy_version, as_of_date, universe_hash),
        ).fetchone()

        if existing:
            status = existing["status"]
            if status in _BLOCKING_STATUSES or not allow_rerun_of_failed:
                raise DuplicateBacktest(existing["backtest_id"])
            # 失败/僵死记录：复用该行重跑，清掉旧错误信息
            logger.info("重跑先前的 %s 回测（%s）", status, existing["backtest_id"][:8])
            conn.execute(
                """UPDATE backtest_runs
                   SET status=?, started_at=?, finished_at=NULL, report_path=NULL,
                       report_sha256=NULL, summary_json=NULL,
                       error_type=NULL, error_message=NULL
                   WHERE backtest_id=?""",
                ("running", _now_iso(), existing["backtest_id"]),
            )
            return existing["backtest_id"]

        try:
            conn.execute(
                """INSERT INTO backtest_runs
                   (backtest_id, strategy_version, as_of_date, universe_hash,
                    status, started_at)
                   VALUES (?,?,?,?,?,?)""",
                (backtest_id, strategy_version, as_of_date, universe_hash,
                 "running", _now_iso()),
            )
        except Exception as e:
            if "UNIQUE" in str(e).upper():
                raise DuplicateBacktest(backtest_id) from e
            raise
    return backtest_id


def finish_backtest(backtest_id: str, status: str, report_path: str = None,
                    report_sha256: str = None, summary: dict = None,
                    error_type: str = None, error_message: str = None) -> None:
    from backend import scheduler_store as st
    summary_json = None
    if summary is not None:
        try:
            summary_json = json.dumps(summary, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            summary_json = json.dumps({"_unserializable": True})

    if error_message:
        error_message = _redact(error_message)

    with st.get_conn() as conn:
        conn.execute(
            """UPDATE backtest_runs
               SET status=?, finished_at=?, report_path=?, report_sha256=?,
                   summary_json=?, error_type=?, error_message=?
               WHERE backtest_id=?""",
            (status, _now_iso(), report_path, report_sha256, summary_json,
             error_type, error_message, backtest_id),
        )


def _redact(text: str) -> str:
    from backend.redaction import redact
    return redact(text, max_length=2000)


def get_backtest(backtest_id: str) -> Optional[dict]:
    ensure_schema()
    from backend import scheduler_store as st
    with st.get_conn() as conn:
        row = conn.execute("SELECT * FROM backtest_runs WHERE backtest_id=?",
                           (backtest_id,)).fetchone()
    return _row(row) if row else None


def list_backtests(limit: int = 20) -> list[dict]:
    ensure_schema()
    from backend import scheduler_store as st
    with st.get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM backtest_runs ORDER BY started_at DESC LIMIT ?",
            (max(1, min(int(limit), 200)),)).fetchall()
    return [_row(r) for r in rows]


def latest_backtest() -> Optional[dict]:
    rows = list_backtests(limit=1)
    return rows[0] if rows else None


def _row(row) -> dict:
    d = dict(row)
    raw = d.pop("summary_json", None)
    if raw:
        try:
            d["summary"] = json.loads(raw)
        except (TypeError, ValueError):
            d["summary"] = None
    else:
        d["summary"] = None
    return d


# ── 策略版本持久化 ──────────────────────────────────────────────────────────

def save_strategy_version(snapshot: dict) -> str:
    """保存策略版本快照（幂等：同 version_id 只写一次）。"""
    ensure_schema()
    from backend import scheduler_store as st
    vid = snapshot["version_id"]
    with st.get_conn() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO strategy_versions
               (version_id, git_commit, config_hash, snapshot_json, created_at)
               VALUES (?,?,?,?,?)""",
            (vid, snapshot.get("git_commit"), snapshot.get("config_hash"),
             json.dumps(snapshot, ensure_ascii=False, default=str),
             snapshot.get("created_at") or _now_iso()),
        )
    return vid


def get_strategy_version(version_id: str) -> Optional[dict]:
    ensure_schema()
    from backend import scheduler_store as st
    with st.get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM strategy_versions WHERE version_id=?",
            (version_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    try:
        d["snapshot"] = json.loads(d.pop("snapshot_json"))
    except (TypeError, ValueError):
        d["snapshot"] = None
    return d


# ── 周报 ────────────────────────────────────────────────────────────────────

def weekly_report_paths(iso_week: str) -> tuple[Path, Path]:
    """data/reports/weekly/YYYY-Www.json|md（§9.6）。"""
    return (weekly_report_dir() / f"{iso_week}.json",
            weekly_report_dir() / f"{iso_week}.md")


def save_weekly_report(iso_week: str, status: str, payload: dict,
                       markdown: str) -> dict:
    """JSON 与 Markdown 由**同一数据对象**生成并原子落盘（§9.6）。"""
    ensure_schema()
    json_path, md_path = weekly_report_paths(iso_week)

    json_text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    sha_json = atomic_write_text(json_path, json_text)
    sha_md = atomic_write_text(md_path, markdown)

    report_id = str(uuid.uuid4())
    from backend import scheduler_store as st
    with st.get_conn() as conn:
        conn.execute(
            """INSERT INTO weekly_reports
               (report_id, iso_week, status, json_path, md_path,
                summary_json, created_at)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(iso_week) DO UPDATE SET
                 status=excluded.status, json_path=excluded.json_path,
                 md_path=excluded.md_path, summary_json=excluded.summary_json,
                 created_at=excluded.created_at""",
            (report_id, iso_week, status, str(json_path), str(md_path),
             json.dumps(payload.get("summary") or {}, ensure_ascii=False,
                        default=str),
             _now_iso()),
        )

    return {"report_id": report_id, "iso_week": iso_week, "status": status,
            "json_path": str(json_path), "md_path": str(md_path),
            "json_sha256": sha_json, "md_sha256": sha_md}


def get_weekly_report(iso_week: str) -> Optional[dict]:
    ensure_schema()
    from backend import scheduler_store as st
    with st.get_conn() as conn:
        row = conn.execute("SELECT * FROM weekly_reports WHERE iso_week=?",
                           (iso_week,)).fetchone()
    return dict(row) if row else None


def list_weekly_reports(limit: int = 20) -> list[dict]:
    ensure_schema()
    from backend import scheduler_store as st
    with st.get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM weekly_reports ORDER BY iso_week DESC LIMIT ?",
            (max(1, min(int(limit), 200)),)).fetchall()
    return [dict(r) for r in rows]
