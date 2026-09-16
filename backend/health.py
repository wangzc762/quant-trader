"""依赖健康探测（P0-3）。

规格书 §5 P0-3 要求：
- `/health/live` 只证明进程存活，不碰外部依赖；
- `/health/ready` 逐项检查配置、SQLite、MySQL、MongoDB、AkShare；
- 返回每项状态和耗时，但绝不返回连接串、用户名、密码、Token；
- 关键依赖故障 → readiness 失败；非关键依赖故障 → degraded。

探测结果只保留「能不能用」和「为什么不能用」的脱敏摘要，原始异常文本
要经过 _scrub() 洗一遍才允许进入响应体。
"""
import logging
import os
import re
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# 关键依赖：挂了就不该接流量 / 不该跑交易类任务
CRITICAL = ("config", "sqlite", "mysql")
# MongoDB 是否是 readiness 硬依赖由部署配置决定；生产 Compose 明确设为 true。
NON_CRITICAL = ("mongodb", "akshare")


def _is_critical(name: str) -> bool:
    if name == "mongodb":
        return os.getenv("MONGODB_REQUIRED", "false").strip().lower() in \
            ("1", "true", "yes", "on")
    return name in CRITICAL

# 脱敏：URL 里的凭据、Authorization 头、password=xxx 之类的键值、长 token。
# 顺序有意义：先处理 URL 和 Authorization（它们是「值本身敏感」），再处理
# key=value（否则 `Bearer sk-xxx` 会被 kv 规则误伤成 `Bearer sk-xxx=***`）。
_SCRUB_PATTERNS = (
    re.compile(r"(?i)\b(mongodb(?:\+srv)?|mysql|redis|postgres(?:ql)?)://[^\s\"']+"),
    re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._\-+/=]+"),
    re.compile(r"(?i)\b(password|passwd|pwd|token|secret|api[_-]?key)\b\s*[=:]\s*\S+"),
)


def _scrub(text: str) -> str:
    """抹掉错误信息里可能夹带的凭据。"""
    out = str(text or "")
    out = _SCRUB_PATTERNS[0].sub("***", out)              # 连接串整体替换
    out = _SCRUB_PATTERNS[1].sub(lambda m: m.group(1) + " ***", out)
    out = _SCRUB_PATTERNS[2].sub(lambda m: m.group(1) + "=***", out)
    return out[:300]


def _timed(fn):
    """跑一个探测函数，返回 (ok, detail, elapsed_ms)。异常一律转成脱敏失败。"""
    start = time.perf_counter()
    try:
        ok, detail = fn()
    except Exception as e:  # 探测失败不能把 readiness 接口本身打挂
        ok, detail = False, _scrub(f"{type(e).__name__}: {e}")
    return bool(ok), detail, round((time.perf_counter() - start) * 1000, 1)


def check_config():
    """配置文件可读取且关键小节存在。"""
    try:
        from backend.config import get_config
        cfg = get_config()
    except Exception as e:
        return False, _scrub(f"配置读取失败: {type(e).__name__}: {e}")
    missing = [k for k in ("account", "schedule", "llm") if k not in cfg]
    if missing:
        return False, f"配置缺少小节: {','.join(missing)}"
    return True, "配置可读取"


def check_sqlite():
    """SQLite 可写（模拟盘 / 调度台账都落在这里）。"""
    try:
        from backend import storage
        storage.init_db()
        # 真写一次，只读挂载会在这里暴露
        with storage.get_conn() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS _health_probe (t REAL)")
            conn.execute("INSERT INTO _health_probe VALUES (?)", (time.time(),))
            conn.execute("DELETE FROM _health_probe")
            conn.commit()
        return True, "SQLite 可读写"
    except Exception as e:
        return False, _scrub(f"SQLite 不可写: {type(e).__name__}: {e}")


def check_mysql():
    """MySQL 可用（正式账本）。"""
    try:
        from backend import mysql_db
        if mysql_db.is_available():
            return True, "MySQL 可用"
        return False, "MySQL 不可用"
    except Exception as e:
        return False, _scrub(f"MySQL 检查失败: {type(e).__name__}: {e}")


def check_mongodb():
    """MongoDB 可用。不可用时把解析到的目标主机报出来，便于排查 P0-1 类问题。"""
    try:
        from backend.db import get_db, mongo_target
        db = get_db()
        if db is None:
            host, _port = mongo_target()
            return False, f"MongoDB 不可用（目标主机 {host} 无法解析或连接）"
        db.command("ping")
        return True, "MongoDB 可用"
    except Exception as e:
        return False, _scrub(f"MongoDB 检查失败: {type(e).__name__}: {e}")


def check_akshare():
    """AkShare 代理健康。"""
    try:
        import requests
        base = os.getenv("AKSHARE_API_URL", "http://akshare-api:8079").rstrip("/")
        r = requests.get(f"{base}/health", timeout=5)
        if r.status_code == 200:
            return True, "AkShare 可用"
        return False, f"AkShare 返回 HTTP {r.status_code}"
    except Exception as e:
        return False, _scrub(f"AkShare 检查失败: {type(e).__name__}: {e}")


_PROBES = {
    "config": "check_config",
    "sqlite": "check_sqlite",
    "mysql": "check_mysql",
    "mongodb": "check_mongodb",
    "akshare": "check_akshare",
}


def _resolve_probe(name: str):
    """按名字取探测函数 —— 走模块属性，便于测试替换单个依赖。"""
    attr = _PROBES.get(name)
    return globals().get(attr) if attr else None


def check_all(only: list[str] | None = None) -> dict:
    """逐个探测依赖，返回脱敏后的汇总。

    返回结构：
        {"status": "ok|degraded|unavailable",
         "critical_failed": [...], "dependencies": {name: {...}}}
    """
    names = only or list(_PROBES)
    deps: dict[str, dict] = {}
    for name in names:
        probe = _resolve_probe(name)
        if probe is None:
            deps[name] = {"ok": False, "detail": "未知依赖", "elapsed_ms": 0.0,
                          "critical": False}
            continue
        ok, detail, ms = _timed(probe)
        deps[name] = {
            "ok": ok,
            "detail": detail,
            "elapsed_ms": ms,
            "critical": _is_critical(name),
        }

    failed_critical = [n for n, d in deps.items() if d["critical"] and not d["ok"]]
    failed_other = [n for n, d in deps.items() if not d["critical"] and not d["ok"]]
    if failed_critical:
        status = "unavailable"
    elif failed_other:
        status = "degraded"
    else:
        status = "ok"

    return {
        "status": status,
        "critical_failed": failed_critical,
        "non_critical_failed": failed_other,
        "dependencies": deps,
    }
