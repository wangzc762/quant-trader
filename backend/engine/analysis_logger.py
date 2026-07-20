"""分析日志捕获：把一次分析期间的全部控制台日志按运行分组存入 MongoDB。

挂载一个 Handler 到 root logger（TA 与 backend 的日志器都 propagate 到 root），
捕获期间产生的所有日志行，效果等同 docker logs 的控制台输出。

存储结构：
- analysis_log_runs:   {run_id, mode, trigger, started_at, finished_at, status, total_lines}
- analysis_log_chunks: {run_id, seq, lines: [str, ...]}   # 每块 ≤ CHUNK_SIZE 行
"""
from __future__ import annotations

import logging
import threading
import uuid
from datetime import datetime

CHUNK_SIZE = 500          # 每个 Mongo 文档存多少行
MAX_LINES = 50_000        # 单次运行日志上限，超出丢弃
KEEP_RUNS = 50            # 最多保留的历史运行数

# 噪音日志器：uvicorn 访问日志、文件监视、Mongo 驱动自身（防递归）
_EXCLUDE_PREFIXES = (
    "uvicorn.access", "watchfiles", "pymongo", "urllib3",
    "apscheduler.executors", "httpcore", "httpx", "openai._base_client",
)

_local = threading.local()   # 防止 Mongo 写入自身产生的日志递归


class _CaptureHandler(logging.Handler):
    def __init__(self, run_id: str):
        super().__init__(level=logging.INFO)
        self.run_id = run_id
        self.buffer: list[str] = []
        self.seq = 0
        self.total = 0
        self.lock_ = threading.Lock()
        self.setFormatter(logging.Formatter(
            "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
            datefmt="%H:%M:%S"))

    def emit(self, record: logging.LogRecord):
        if getattr(_local, "in_capture", False):
            return
        name = record.name or ""
        for prefix in _EXCLUDE_PREFIXES:
            if name.startswith(prefix):
                return
        try:
            line = self.format(record)
        except Exception:
            return
        with self.lock_:
            if self.total >= MAX_LINES:
                return
            self.total += 1
            if self.total == MAX_LINES:
                line += "\n... 日志达到上限，后续行已丢弃 ..."
            self.buffer.append(line)
            should_flush = len(self.buffer) >= CHUNK_SIZE
            if should_flush:
                lines, self.buffer = self.buffer, []
                seq = self.seq
                self.seq += 1
        if should_flush:
            self._write_chunk(seq, lines)

    def flush_remaining(self):
        with self.lock_:
            if not self.buffer:
                return
            lines, self.buffer = self.buffer, []
            seq = self.seq
            self.seq += 1
        self._write_chunk(seq, lines)

    def _write_chunk(self, seq: int, lines: list[str]):
        _local.in_capture = True
        try:
            from backend.db import get_db
            db = get_db()
            if db is not None:
                db["analysis_log_chunks"].insert_one(
                    {"run_id": self.run_id, "seq": seq, "lines": lines})
        except Exception:
            pass
        finally:
            _local.in_capture = False


_active: dict[str, _CaptureHandler] = {}
_active_lock = threading.Lock()


def start_run(mode: str, trigger: str = "manual",
              stage: str = "analysis") -> str | None:
    """开始捕获一次运行的日志，返回 run_id。Mongo 不可用返回 None。

    stage: analysis(盘前分析) / screen(选股) / screen_deep(深度选股)
    """
    # TradingAgents 首次初始化会 root_logger.handlers.clear()，
    # 必须先让它完成初始化，再挂载捕获 handler
    try:
        from tradingagents.utils.logging_manager import get_logger_manager
        get_logger_manager()
    except Exception:
        pass
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return None
        run_id = uuid.uuid4().hex[:12]
        db["analysis_log_runs"].insert_one({
            "run_id": run_id,
            "mode": mode,
            "trigger": trigger,
            "stage": stage,
            "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "finished_at": None,
            "status": "running",
            "total_lines": 0,
        })
        handler = _CaptureHandler(run_id)
        with _active_lock:
            _active[run_id] = handler
        logging.getLogger().addHandler(handler)
        _cleanup_old_runs(db)
        return run_id
    except Exception:
        return None


def ensure_attached():
    """保活：若捕获 handler 被第三方库清掉（如 root.handlers.clear()），重新挂回。"""
    root = logging.getLogger()
    with _active_lock:
        for h in _active.values():
            if h not in root.handlers:
                root.addHandler(h)


def mark_stale_runs():
    """启动时把上个进程遗留的 running 状态标记为已中断。"""
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return
        db["analysis_log_runs"].update_many(
            {"status": "running"},
            {"$set": {"status": "interrupted",
                      "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}})
    except Exception:
        pass


def end_run(run_id: str | None, status: str = "done"):
    """结束捕获：卸载 handler、落盘剩余行、更新运行状态。"""
    if not run_id:
        return
    with _active_lock:
        handler = _active.pop(run_id, None)
    if handler is None:
        return
    try:
        logging.getLogger().removeHandler(handler)
        handler.flush_remaining()
        from backend.db import get_db
        db = get_db()
        if db is not None:
            db["analysis_log_runs"].update_one(
                {"run_id": run_id},
                {"$set": {
                    "status": status,
                    "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "total_lines": handler.total,
                }})
    except Exception:
        pass


def _cleanup_old_runs(db):
    """只保留最近 KEEP_RUNS 次运行。"""
    try:
        ids = [d["run_id"] for d in
               db["analysis_log_runs"].find({}, {"run_id": 1})
               .sort("started_at", -1).skip(KEEP_RUNS)]
        if ids:
            db["analysis_log_runs"].delete_many({"run_id": {"$in": ids}})
            db["analysis_log_chunks"].delete_many({"run_id": {"$in": ids}})
    except Exception:
        pass


# ── 查询 ────────────────────────────────────────────────────────────

def list_runs(limit: int = 50) -> list[dict]:
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return []
        runs = list(db["analysis_log_runs"].find({}, {"_id": 0})
                    .sort("started_at", -1).limit(limit))
        # 运行中的任务补充当前行数
        with _active_lock:
            for r in runs:
                h = _active.get(r["run_id"])
                if h is not None:
                    r["total_lines"] = h.total
        return runs
    except Exception:
        return []


def get_run_logs(run_id: str, after: int = -1) -> dict | None:
    """返回 seq > after 的日志块；运行中的任务附带未落盘的缓冲行。"""
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return None
        run = db["analysis_log_runs"].find_one({"run_id": run_id}, {"_id": 0})
        if not run:
            return None
        chunks = list(db["analysis_log_chunks"]
                      .find({"run_id": run_id, "seq": {"$gt": after}},
                            {"_id": 0, "seq": 1, "lines": 1})
                      .sort("seq", 1))
        last_seq = chunks[-1]["seq"] if chunks else after
        pending: list[str] = []
        with _active_lock:
            h = _active.get(run_id)
            if h is not None:
                run["status"] = "running"
                run["total_lines"] = h.total
                with h.lock_:
                    # 只有当缓冲区尚未被 flush 成块时才返回（seq 即将写入的块号 > last_seq）
                    if h.seq > last_seq or not chunks:
                        pending = list(h.buffer)
        return {"run": run, "chunks": chunks, "last_seq": last_seq, "pending": pending}
    except Exception:
        return None


def clear_all() -> int:
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return 0
        with _active_lock:
            active_ids = list(_active.keys())
        r = db["analysis_log_runs"].delete_many({"run_id": {"$nin": active_ids}})
        db["analysis_log_chunks"].delete_many({"run_id": {"$nin": active_ids}})
        return r.deleted_count
    except Exception:
        return 0
