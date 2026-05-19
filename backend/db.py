"""MongoDB 连接管理，供 TradingAgents-CN 和选股模块使用。"""
import os
import logging
from functools import lru_cache
from typing import Optional

logger = logging.getLogger(__name__)

_client = None
_db = None


def get_mongo_client():
    global _client
    if _client is not None:
        return _client
    try:
        from pymongo import MongoClient
        host     = os.getenv("MONGODB_HOST", "mongodb_container")
        port     = int(os.getenv("MONGODB_PORT", 27017))
        user     = os.getenv("MONGODB_USERNAME", "root")
        pwd      = os.getenv("MONGODB_PASSWORD", "example")
        auth_src = os.getenv("MONGODB_AUTH_SOURCE", "admin")
        _client = MongoClient(
            host=host, port=port,
            username=user, password=pwd,
            authSource=auth_src,
            serverSelectionTimeoutMS=5000,
        )
        _client.admin.command("ping")
        logger.info(f"MongoDB 连接成功: {host}:{port}")
        return _client
    except Exception as e:
        logger.warning(f"MongoDB 连接失败（将降级到 SQLite）: {e}")
        return None


def get_db():
    """返回 quant_trader 数据库实例，失败返回 None。"""
    global _db
    if _db is not None:
        return _db
    client = get_mongo_client()
    if client is None:
        return None
    db_name = os.getenv("MONGODB_DATABASE", "quant_trader")
    _db = client[db_name]
    return _db


def is_mongo_available() -> bool:
    return get_db() is not None
