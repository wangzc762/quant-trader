"""MongoDB 连接管理，供 TradingAgents-CN 和选股模块使用。

P0-1 背景：生产环境 `MONGODB_HOST=mongodb_container` 指向的容器早已停止，
`quant-backend` 里解析不了这个名字，于是所有 Mongo 读写静默降级 —— 健康检查
却依旧 green，筛选结果和配置根本没落库。

因此这里做三件事：
1. 连接目标集中由 `mongo_target()` 给出，可被健康检查和任务结果引用；
2. 连接失败时记录明确的「不可用」状态（`mongo_status()`），不再只打一条
   warning 了事，让上层能把任务标成 failed/partial；
3. 支持 `MONGODB_HOST` 解析失败时回退到候选主机列表（稳定服务名优先），
   避免继续依赖某个临时容器名。
"""
import logging
import os
import socket
import time

logger = logging.getLogger(__name__)

_client = None
_db = None
# 最近一次连接尝试的结果，供健康检查和任务结果读取
_last_error: str | None = None
_last_ok: bool | None = None
_last_checked_at: float = 0.0

# 回退候选：稳定服务名在前，历史容器名仅作兼容，避免再写死 mongodb_container
DEFAULT_HOST_CANDIDATES = ("quant-mongo", "mongodb", "mongodb_container")


def mongo_target() -> tuple[str, int]:
    """返回当前配置的 Mongo 目标 (host, port)。不回显用户名密码。"""
    host = os.getenv("MONGODB_HOST", "").strip() or DEFAULT_HOST_CANDIDATES[0]
    try:
        port = int(os.getenv("MONGODB_PORT", 27017))
    except (TypeError, ValueError):
        port = 27017
    return host, port


def _candidate_hosts() -> list[str]:
    """按顺序尝试的主机列表：显式配置优先，然后稳定服务名兜底。

    显式配置了就用它打头（尊重部署方选择），但解析不了时继续试候选 ——
    这正是 P0-1 里「写错容器名就一路静默降级」的修复点。
    """
    hosts: list[str] = []
    configured = os.getenv("MONGODB_HOST", "").strip()
    if configured:
        hosts.append(configured)
    if os.getenv("MONGODB_HOST_STRICT", "").strip().lower() in ("1", "true", "yes"):
        return hosts          # 严格要求，不做回退（生产显式固定主机时用）
    for h in DEFAULT_HOST_CANDIDATES:
        if h not in hosts:
            hosts.append(h)
    return hosts


def _host_resolvable(host: str) -> bool:
    try:
        socket.getaddrinfo(host, None)
        return True
    except Exception:
        return False


def reset_client():
    """丢弃缓存连接，下次调用重新建连。"""
    global _client, _db
    _client = None
    _db = None


def get_mongo_client():
    global _client, _last_error, _last_ok, _last_checked_at
    if _client is not None:
        return _client

    try:
        from pymongo import MongoClient
    except Exception as e:
        _last_ok, _last_error = False, f"pymongo 不可用: {e}"
        _last_checked_at = time.time()
        return None

    # 不在代码里保留任何兜底凭据。未启用认证的开发 Mongo 可传 None；
    # 生产 compose 已用 ${VAR:?} 强制要求显式配置。
    user = os.getenv("MONGODB_USERNAME") or None
    pwd = os.getenv("MONGODB_PASSWORD") or None
    auth_src = os.getenv("MONGODB_AUTH_SOURCE", "admin")
    configured_host, port = mongo_target()

    errors: list[str] = []
    for host in _candidate_hosts():
        if not _host_resolvable(host):
            errors.append(f"{host}: DNS 解析失败")
            continue
        try:
            client = MongoClient(
                host=host, port=port,
                username=user, password=pwd,
                authSource=auth_src,
                serverSelectionTimeoutMS=5000,
            )
            client.admin.command("ping")
            _client = client
            _last_ok, _last_error, _last_checked_at = True, None, time.time()
            if host != configured_host:
                logger.warning(
                    "MongoDB 配置主机 %s 不可用，已回退到 %s:%s",
                    configured_host, host, port,
                )
            logger.info("MongoDB 连接成功: %s:%s", host, port)
            return _client
        except Exception as e:
            errors.append(f"{host}: {type(e).__name__}: {e}")
            logger.warning("MongoDB 连接 %s:%s 失败: %s", host, port, e)

    _last_ok, _last_checked_at = False, time.time()
    _last_error = "; ".join(errors) if errors else "无可用候选主机"
    logger.error(
        "MongoDB 全部候选主机不可用（配置主机 %s）→ 依赖 Mongo 的功能将降级: %s",
        configured_host, _last_error,
    )
    return None


def get_db():
    """返回 quant_trader 数据库实例，失败返回 None。"""
    global _db, _last_ok, _last_error, _last_checked_at
    if _db is not None:
        return _db
    client = get_mongo_client()
    if client is None:
        return None
    db_name = os.getenv("MONGODB_DATABASE", "quant_trader")
    _db = client[db_name]
    # 惰性连接成功也要更新状态位。
    # 旧实现只设 _db、不设 _last_ok，导致 mongo_status() 永远报
    # available=false —— 实测生产 Mongo 完全可用（16 集合 / 50738 根 K 线），
    # 状态却显示不可用。用状态位做健康判定会产生**假阴性**。
    _last_ok, _last_error, _last_checked_at = True, None, time.time()
    return _db


def is_mongo_available() -> bool:
    return get_db() is not None


def mongo_status() -> dict:
    """最近一次 Mongo 连接状态，供 /health/ready 和任务结果使用。

    只返回主机与端口，不含用户名、密码、连接串。

    `available` 以「能否真正 ping 通」为准，而不是只看缓存状态位 ——
    否则惰性连接成功、状态位未更新时会误报不可用。
    """
    global _last_ok, _last_error
    host, port = mongo_target()
    db = get_db()
    reachable = False
    if db is not None:
        try:
            db.command("ping")
            reachable = True
        except Exception as e:
            reachable = False
            _last_error = f"ping 失败: {e}"
    _last_ok = reachable
    return {
        "available": reachable,
        "reachable": reachable,
        "host": host,
        "port": port,
        "last_error": _last_error,
        "checked_at": _last_checked_at or None,
    }
