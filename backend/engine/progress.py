"""任务进度管理（按模式隔离），通过 WebSocket 推送给前端。

每个模式（sim/real）拥有独立的任务槽、进度与历史：
- 实盘选股运行中启动模拟选股，两者并存、互不覆盖进度；
- 实盘任务结束只结束实盘槽位，不会把仍在运行的模拟任务标成完成；
- 同一模式内任何任务（普通选股/深度选股/盘前分析）仍然互斥。
"""
import threading
import time
import logging
from dataclasses import dataclass, field
from typing import Optional
from datetime import datetime

logger = logging.getLogger(__name__)


@dataclass
class TaskStep:
    stock:   str
    status:  str        # pending | running | done | error | skipped
    message: str = ""
    result:  str = ""
    started: float = field(default_factory=time.time)
    elapsed: float = 0.0


@dataclass
class TaskProgress:
    task_id:    str
    stage:      str     # screening | analyzing
    mode:       str     # sim | real
    total:      int = 0
    current:    int = 0
    status:     str = "running"   # running | done | error
    message:    str = ""
    steps:      list = field(default_factory=list)
    started_at: str = field(default_factory=lambda: datetime.now().strftime("%H:%M:%S"))
    finished_at: str = ""

    @property
    def pct(self) -> int:
        return int(self.current / self.total * 100) if self.total else 0


# 每模式一个当前任务槽 + 每模式历史；start/finish 全部走锁，
# 防止「先检查忙碌 → 后台线程再登记」的竞态与跨模式误操作
_tasks: dict[str, TaskProgress] = {}
_history: dict[str, list[TaskProgress]] = {}
_lock = threading.Lock()


def start_task(task_id: str, stage: str, mode: str, total: int,
               message: str = "") -> Optional[TaskProgress]:
    """原子占用指定模式的任务槽位。

    检查+登记在同一把锁内完成。该模式已有任何任务在运行时返回 None
    （未登记、不覆盖他人进度）；其他模式的任务不受影响。
    """
    with _lock:
        if mode in _tasks:
            cur = _tasks[mode]
            logger.warning(
                "任务槽被占用（%s/%s 运行中），拒绝重复占用（%s/%s）",
                cur.stage, cur.mode, stage, mode)
            return None
        task = TaskProgress(task_id=task_id, stage=stage, mode=mode,
                            total=total, message=message)
        _tasks[mode] = task
    _push(mode=mode)
    return task


def update_step(stock: str, status: str, message: str = "", result: str = "",
                mode: Optional[str] = None):
    """更新指定模式当前任务的步骤状态并推送。mode 缺失时直接忽略。"""
    if not mode:
        return
    with _lock:
        task = _tasks.get(mode)
        if task is None:
            return
        for s in task.steps:
            if s["stock"] == stock:
                s["status"]  = status
                s["message"] = message
                s["result"]  = result
                if status in ("done", "error", "skipped"):
                    s["elapsed"] = round(time.time() - s["started"], 1)
                break
        else:
            task.steps.append({
                "stock": stock, "status": status,
                "message": message, "result": result,
                "started": time.time(), "elapsed": 0,
            })
        if status in ("done", "error", "skipped"):
            task.current += 1
        task.message = message
        snapshot = _asdict(task)
    _push(snapshot=snapshot, mode=mode)


def update_total(new_total: int, mode: Optional[str] = None):
    """动态更新指定模式任务的总步骤数（例如选股完后知道分析数量）。"""
    if not mode:
        return
    with _lock:
        task = _tasks.get(mode)
        if task is None:
            return
        task.total = new_total
        snapshot = _asdict(task)
    _push(snapshot=snapshot, mode=mode)


def finish_task(message: str = "完成", task_id: Optional[str] = None,
                mode: Optional[str] = None):
    """结束指定模式的任务。跨模式绝不误结束：只操作 _tasks[mode]。"""
    with _lock:
        task = _tasks.get(mode or "")
        if task is None:
            return
        if task_id is not None and task.task_id != task_id:
            return   # 旧任务收尾时该模式已有新任务占用，不清掉别人的进度
        task.status     = "done"
        task.message    = message
        task.finished_at = datetime.now().strftime("%H:%M:%S")
        _history.setdefault(mode, []).append(task)
        if len(_history[mode]) > 10:
            _history[mode].pop(0)
        del _tasks[mode]
        snapshot = _asdict(task)   # P2：广播已结束任务的快照，而不是 null
    _push(snapshot=snapshot, mode=mode)


def fail_task(message: str = "失败", task_id: Optional[str] = None,
              mode: Optional[str] = None):
    """任务异常结束：状态标记为 error 并结束进度（F：异常必须结束进度状态）。"""
    with _lock:
        task = _tasks.get(mode or "")
        if task is None:
            return
        if task_id is not None and task.task_id != task_id:
            return
        task.status     = "error"
        task.message    = message
        task.finished_at = datetime.now().strftime("%H:%M:%S")
        _history.setdefault(mode, []).append(task)
        if len(_history[mode]) > 10:
            _history[mode].pop(0)
        del _tasks[mode]
        snapshot = _asdict(task)
    _push(snapshot=snapshot, mode=mode)


def screen_task_busy(mode: str) -> bool:
    """指定模式已有选股任务在运行（/screen 与 /screen/deep 互斥）。"""
    with _lock:
        task = _tasks.get(mode)
        if task is None:
            return False
        return task.stage in ("screening", "screen-deep")


def get_current(mode: Optional[str] = None) -> Optional[dict]:
    """指定模式的当前任务；mode=None 时返回任意一个（兼容旧调用，优先模拟）。"""
    with _lock:
        if mode:
            task = _tasks.get(mode)
            return _asdict(task) if task else None
        if not _tasks:
            return None
        m = "sim" if "sim" in _tasks else next(iter(_tasks))
        return _asdict(_tasks[m])


def get_history(mode: Optional[str] = None) -> list[dict]:
    """指定模式的历史；mode=None 时合并各模式最近 10 条。"""
    with _lock:
        if mode:
            return [_asdict(t) for t in _history.get(mode, [])]
        merged: list[TaskProgress] = []
        for lst in _history.values():
            merged.extend(lst)
        return [_asdict(t) for t in merged[-10:]]


def _asdict(t: TaskProgress) -> dict:
    return {
        "task_id":    t.task_id,
        "stage":      t.stage,
        "mode":       t.mode,
        "total":      t.total,
        "current":    t.current,
        "pct":        t.pct,
        "status":     t.status,
        "message":    t.message,
        "steps":      t.steps,
        "started_at": t.started_at,
        "finished_at":t.finished_at,
    }


def _push(snapshot: Optional[dict] = None, mode: Optional[str] = None):
    """通过 WS 推送指定模式的进度。

    snapshot 用于任务结束瞬间：槽位清空后仍要把已结束任务的 done/error
    快照发给前端（否则前端只收到 data:null，完成通知/历史更新全部丢失）。
    """
    try:
        from backend.ws import broadcast
        if snapshot is not None:
            data = snapshot
        elif mode and mode in _tasks:
            data = _asdict(_tasks[mode])
        else:
            data = None
        broadcast({"type": "progress", "data": data})
    except Exception as e:
        logger.debug(f"progress push 失败: {e}")