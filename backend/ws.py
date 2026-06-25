"""WebSocket 实时推送（广播给所有连接的前端）。"""
import asyncio
import json
import logging
from typing import Any

from fastapi import WebSocket

logger = logging.getLogger(__name__)
_connections: list[WebSocket] = []
_main_loop: asyncio.AbstractEventLoop | None = None


async def connect(ws: WebSocket):
    global _main_loop
    await ws.accept()
    _connections.append(ws)
    _main_loop = asyncio.get_running_loop()
    logger.info(f"WebSocket 连接，当前 {len(_connections)} 个")


def disconnect(ws: WebSocket):
    _connections.remove(ws) if ws in _connections else None
    logger.info(f"WebSocket 断开，剩余 {len(_connections)} 个")


def broadcast(data: Any):
    """线程安全的广播，可从 scheduler 等非 async 线程调用。"""
    if not _connections or _main_loop is None or _main_loop.is_closed():
        return
    msg = json.dumps(data, ensure_ascii=False, default=str)
    asyncio.run_coroutine_threadsafe(_do_broadcast(msg), _main_loop)


async def _do_broadcast(msg: str):
    dead = []
    for ws in list(_connections):
        try:
            await ws.send_text(msg)
        except Exception:
            dead.append(ws)
    for ws in dead:
        disconnect(ws)


async def broadcast_async(data: Any):
    """在 async 环境中调用。"""
    msg = json.dumps(data, ensure_ascii=False, default=str)
    await _do_broadcast(msg)
