# -*- coding: utf-8 -*-
"""破坏性脚本的库名守卫：把「一不小心删了生产库」变成一次显式失败。

背景（2026-11-05 真实事故）：一次「在临时库里做只读快照演练」的脚本这样写::

    import os
    os.environ.setdefault("MONGODB_DATABASE", "quant_trader_probe")
    from backend.db import get_db
    db = get_db()
    db["daily_bars"].drop()

容器里本来就设了 ``MONGODB_DATABASE=quant_trader``，``setdefault`` 什么都不做；
``get_db()`` 于是连回生产库，``drop()`` 把 **daily_bars 全表**删掉了（约 30 万
条），只能从 9-16 的备份 + 逐只回补恢复。根因不是「忘了检查」，而是
**「临时库」从来没有被真正校验过**：脚本以为自己连的是 probe，实际是 prod。

本模块把这件事变成两条硬约束：

1. :func:`require_scratch_db`：任何删除/清空类操作前调用。传入库名属于生产库集合
   （:data:`PRODUCTION_DB_NAMES`，可用 ``QT_PRODUCTION_DB_NAMES`` 覆盖）且没有
   显式 ``allow_prod=True`` 时，**直接抛错**，不做任何 IO。
2. :func:`scratch_db_name`：给演练脚本生成一个带前缀的临时库名（如
   ``qt_scratch_20261105_1645``），配合 :func:`open_scratch_db` 使用；后者要求
   环境变量 ``MONGODB_DATABASE`` 确实指向 ``scratch_prefix`` 开头的库，
   否则抛错 —— 也就是「想用临时库，就必须真的把环境变量改对」。

两函数都不 import pymongo、不连库，纯字符串判定，可以在任何脚本里安全使用。
"""
from __future__ import annotations

import os
from datetime import datetime

PRODUCTION_DB_NAMES = frozenset({"quant_trader"})
PRODUCTION_DB_ENV = "QT_PRODUCTION_DB_NAMES"
DEFAULT_SCRATCH_PREFIX = "qt_scratch"

__all__ = [
    "PRODUCTION_DB_NAMES",
    "PRODUCTION_DB_ENV",
    "DEFAULT_SCRATCH_PREFIX",
    "production_db_names",
    "is_production_db",
    "require_scratch_db",
    "scratch_db_name",
    "open_scratch_db",
]


def _split_names(raw: str) -> set[str]:
    """把 ``"a,b c"`` 这类环境变量拆成小写去空的集合；坏值返回空集合。"""
    if not isinstance(raw, str):
        return set()
    parts = raw.replace(",", " ").split()
    return {part.strip().lower() for part in parts if part.strip()}


def production_db_names(environ=None) -> frozenset[str]:
    """生产库名集合：默认 ``{"quant_trader"}``，可用 ``QT_PRODUCTION_DB_NAMES`` 扩展/替换。

    环境变量是**覆盖**语义而不是追加：部署到别的库名时，运维只要把
    ``QT_PRODUCTION_DB_NAMES=quant_prod`` 设上，守卫就跟着换，不需要改代码。
    环境变量为空串/纯空白时退回默认集合（不能因为「配了个空值」就把守卫关掉）。
    """
    source = os.environ if environ is None else environ
    try:
        raw = source.get(PRODUCTION_DB_ENV)
    except Exception:  # noqa: BLE001 - 奇怪的 mapping 也不能让守卫崩掉
        raw = None
    custom = _split_names(raw) if isinstance(raw, str) else set()
    return frozenset(custom) if custom else PRODUCTION_DB_NAMES


def is_production_db(name, environ=None) -> bool:
    """``name`` 是否是生产库名（大小写不敏感；空值一律 False）。"""
    if not isinstance(name, str):
        return False
    return name.strip().lower() in production_db_names(environ)


def require_scratch_db(db_or_name, *, allow_prod: bool = False, environ=None) -> str:
    """破坏性操作前的守卫：生产库必须显式放行，否则抛 ``RuntimeError``。

    Args:
        db_or_name: pymongo ``Database``（读 ``.name``）或库名字符串。
        allow_prod: 只有确认「这次真的要在生产上删」时才传 True。
        environ: 测试注入用；默认读 ``os.environ``。

    Returns:
        规范化后的库名（便于日志打印）。

    Raises:
        RuntimeError: 目标是生产库且 ``allow_prod`` 不是 True。
        TypeError: 既不是字符串也拿不到 ``.name``。
    """
    if isinstance(db_or_name, str):
        name = db_or_name
    else:
        name = getattr(db_or_name, "name", None)
        if not isinstance(name, str):
            raise TypeError(
                "require_scratch_db 需要库名或带 .name 的 Database，"
                f"收到 {type(db_or_name).__name__}")
    normalized = name.strip()
    if is_production_db(normalized, environ) and not allow_prod:
        raise RuntimeError(
            f"拒绝在生产库 {normalized!r} 上执行破坏性操作："
            "请把 MONGODB_DATABASE 指向临时库（见 scratch_db_name），"
            "或在确认要删生产数据时显式传 allow_prod=True")
    return normalized


def scratch_db_name(prefix: str = DEFAULT_SCRATCH_PREFIX, *, now=None) -> str:
    """生成一个临时库名：``<prefix>_YYYYMMDD_HHMM``（本地时间，便于人工辨认）。"""
    base = (prefix or DEFAULT_SCRATCH_PREFIX).strip().rstrip("_") or DEFAULT_SCRATCH_PREFIX
    stamp = (now or datetime.now()).strftime("%Y%m%d_%H%M")
    return f"{base}_{stamp}"


def open_scratch_db(prefix: str = DEFAULT_SCRATCH_PREFIX, *, environ=None):
    """打开临时库：要求 ``MONGODB_DATABASE`` 真的是临时库，否则先失败再连库。

    返回值与 :func:`backend.db.get_db` 相同（pymongo ``Database``）。注意
    **不要**在脚本里用 ``os.environ.setdefault("MONGODB_DATABASE", ...)``：
    容器里本来就设了生产库名，``setdefault`` 是空操作 —— 这正是 11-05 事故的
    直接原因。

    Raises:
        RuntimeError: 环境变量没指向 ``prefix`` 开头的库（或总数就是生产库）。
    """
    from backend.db import get_db  # 延迟 import：本模块要能在无 pymongo 环境被单测导入

    source = os.environ if environ is None else environ
    configured = str(source.get("MONGODB_DATABASE") or "").strip()
    wanted = (prefix or DEFAULT_SCRATCH_PREFIX).strip().rstrip("_") or DEFAULT_SCRATCH_PREFIX
    if not configured.startswith(wanted):
        raise RuntimeError(
            f"MONGODB_DATABASE={configured!r} 不是临时库（应以 {wanted!r} 开头）；"
            f"请用 `MONGODB_DATABASE={scratch_db_name(wanted)} python ...` 启动进程，"
            "不要用 setdefault")
    db = get_db()
    require_scratch_db(db, environ=source)
    return db
