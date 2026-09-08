"""全局任务进度管理，通过 WebSocket 推送给前端。"""
import threading
import time
import logging
from dataclasses import dataclass, field, asdict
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


# 全局当前任务（同一时刻只允许一个；start/finish 全部走锁，防止
# 「先检查忙碌 → 后台线程再登记」的竞态，重复启动在入口原子占用）
_current: Optional[TaskProgress] = None
_history: list[TaskProgress] = []
_lock = threading.Lock()


def start_task(task_id: str, stage: str, mode: str, total: int,
               message: str = "") -> Optional[TaskProgress]:
    """原子占用任务槽位。

    P2-1/P1：检查+登记在同一把锁内完成。同一模式下任何任务（普通选股、
    深度选股、盘前分析共用一条进度条/一档内存进度）都互斥 —— 普通 → 深度
    → 普通 连续启动只会第一个成功。占用失败返回 None（未登记、不覆盖他人
    进度），调用方应拒绝本次启动。
    """
    global _current
    with _lock:
        if _current is not None and _current.mode == mode:
            logger.warning(
                "同模式任务已在运行（%s/%s），拒绝重复占用（当前任务 %s/%s）",
                stage, mode, _current.stage, _current.mode)
            return None
        _current = TaskProgress(task_id=task_id, stage=stage, mode=mode,
                                total=total, message=message)
    _push()
    return _current


def update_step(stock: str, status: str, message: str = "", result: str = ""):
    """更新当前步骤状态并推送。"""
    global _current
    if not _current:
        return
    # 找到或创建该股票的 step
    for s in _current.steps:
        if s["stock"] == stock:
            s["status"]  = status
            s["message"] = message
            s["result"]  = result
            if status in ("done", "error", "skipped"):
                s["elapsed"] = round(time.time() - s["started"], 1)
            break
    else:
        _current.steps.append({
            "stock": stock, "status": status,
            "message": message, "result": result,
            "started": time.time(), "elapsed": 0,
        })
    if status in ("done", "error", "skipped"):
        _current.current += 1
    _current.message = message
    _push()


def update_total(new_total: int):
    """动态更新任务总步骤数（例如选股完后知道分析数量）。"""
    global _current
    if not _current:
        return
    _current.total = new_total
    _push()


def finish_task(message: str = "完成", task_id: Optional[str] = None):
    global _current
    with _lock:
        if _current is None:
            return
        if task_id is not None and _current.task_id != task_id:
            return   # 旧任务收尾时已有新任务占用，不清掉别人的进度
        _current.status     = "done"
        _current.message    = message
        _current.finished_at = datetime.now().strftime("%H:%M:%S")
        done = _current
        _history.append(done)
        if len(_history) > 10:
            _history.pop(0)
        _current = None
        snapshot = _asdict(done)   # P2：广播已结束任务的快照，而不是 null
    _push(snapshot=snapshot)


def fail_task(message: str = "失败", task_id: Optional[str] = None):
    """任务异常结束：状态标记为 error 并结束进度（F：异常必须结束进度状态）。"""
    global _current
    with _lock:
        if _current is None:
            return
        if task_id is not None and _current.task_id != task_id:
            return
        _current.status     = "error"
        _current.message    = message
        _current.finished_at = datetime.now().strftime("%H:%M:%S")
        done = _current
        _history.append(done)
        if len(_history) > 10:
            _history.pop(0)
        _current = None
        snapshot = _asdict(done)   # P2：广播已结束任务的快照，而不是 null
    _push(snapshot=snapshot)


def screen_task_busy(mode: str) -> bool:
    """同模式已有选股任务在运行（/screen 与 /screen/deep 互斥，防进度互相覆盖）。"""
    with _lock:
        if _current is None:
            return False
        if _current.mode != mode:
            return False
        return _current.stage in ("screening", "screen-deep")


def get_current() -> Optional[dict]:
    return _asdict(_current) if _current else None


def get_history() -> list[dict]:
    return [_asdict(t) for t in _history]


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


def _push(snapshot: Optional[dict] = None):
    """通过 WS 推送当前进度。

    snapshot 用于任务结束瞬间：清空 _current 后仍要把已结束任务的
    done/error 快照发给前端（否则前端只收到 data:null，完成通知/历史
    更新全部丢失）。
    """
    try:
        from backend.ws import broadcast
        data = snapshot if snapshot is not None \
            else (_asdict(_current) if _current else None)
        broadcast({"type": "progress", "data": data})
    except Exception as e:
        logger.debug(f"progress push 失败: {e}")
