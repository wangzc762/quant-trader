"""WebSocket 实时推送（广播给所有连接的前端）。"""
import json
import logging
from typing import Any

from fastapi import WebSocket

logger = logging.getLogger(__name__)
_connections: list[WebSocket] = []


async def connect(ws: WebSocket):
    await ws.accept()
    _connections.append(ws)
    logger.info(f"WebSocket 连接，当前 {len(_connections)} 个")


def disconnect(ws: WebSocket):
    _connections.remove(ws) if ws in _connections else None
    logger.info(f"WebSocket 断开，剩余 {len(_connections)} 个")


def broadcast(data: Any):
    """在非 async 环境中调用（scheduler 线程）。"""
    import asyncio
    msg = json.dumps(data, ensure_ascii=False, default=str)
    dead = []
    for ws in list(_connections):
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                asyncio.ensure_future(ws.send_text(msg))
            else:
                loop.run_until_complete(ws.send_text(msg))
        except Exception:
            dead.append(ws)
    for ws in dead:
        disconnect(ws)


async def broadcast_async(data: Any):
    """在 async 环境中调用。"""
    msg = json.dumps(data, ensure_ascii=False, default=str)
    dead = []
    for ws in list(_connections):
        try:
            await ws.send_text(msg)
        except Exception:
            dead.append(ws)
    for ws in dead:
        disconnect(ws)
