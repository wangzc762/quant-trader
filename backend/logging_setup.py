"""把日志同时落到磁盘。

`docker logs` 只活在容器里：每次重建容器（部署、`compose up`）历史就从零开始。
2026-10 的几次事故复盘都卡在同一件事上 —— 事故发生时的日志已经查不到了，
只能靠台账和数据库反推。这里给每个进程挂一个滚动文件，日志随 `data/` 一起
留在宿主机上。

两个进程（api / scheduler）各写各的文件：`RotatingFileHandler` 不做跨进程锁，
两个进程写同一个文件会在滚动时互相踩。
"""
import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

MAX_BYTES = 20 * 1024 * 1024     # 单文件 20MB
BACKUP_COUNT = 5                 # 保留 5 个历史文件，约 120MB 上限

_configured: set[str] = set()


def _log_dir() -> Path:
    base = os.getenv("APP_LOG_DIR")
    if base:
        return Path(base)
    # backend/logging_setup.py -> 仓库根/data/logs
    return Path(__file__).resolve().parent.parent / "data" / "logs"


def configure(role: str = "api", level: str | None = None) -> str | None:
    """给 root logger 挂一个滚动文件 handler。

    返回日志文件路径；目录不可写时返回 None 并只保留 stdout —— 日志落盘
    失败绝不能影响进程启动。
    """
    if role in _configured:
        return None
    _configured.add(role)

    try:
        directory = _log_dir()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{role}.log"
        handler = RotatingFileHandler(
            path, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        root = logging.getLogger()
        root.setLevel(level or os.getenv("LOG_LEVEL", "INFO"))
        root.addHandler(handler)
        logging.getLogger(__name__).info("日志文件已启用: %s", path)
        return str(path)
    except Exception as e:
        logging.getLogger(__name__).warning("日志文件不可用，仅输出到 stdout: %s", e)
        return None
