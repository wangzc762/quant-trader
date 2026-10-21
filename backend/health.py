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
from datetime import datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

# 关键依赖：挂了就不该接流量 / 不该跑交易类任务
CRITICAL = ("config", "sqlite", "mysql", "admin_auth", "environment",
            "target_consistency")
# MongoDB 是否是 readiness 硬依赖由部署配置决定；生产 Compose 明确设为 true。
NON_CRITICAL = ("mongodb", "akshare")


def _is_critical(name: str) -> bool:
    if name == "mongodb":
        return os.getenv("MONGODB_REQUIRED", "false").strip().lower() in \
            ("1", "true", "yes", "on")
    return name in CRITICAL

def _scrub(text: str) -> str:
    """抹掉错误信息里可能夹带的凭据。统一走 backend.redaction。"""
    from backend.redaction import scrub_for_log
    return scrub_for_log(text, max_length=300)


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
    """AkShare 代理健康。

    只探代理进程存活是不够的：2026-10-19 体检发现代理 200 可达，但它对东财
    ETF 现货接口的连续失败已累积到熔断（`open_breakers` 非空），全市场选股
    因此整条降级到备源 —— 而 /health 仍一片 ok，运维看不到。
    这里把熔断状态带进 detail：代理自己说 degraded，我们就必须显示出来。
    """
    try:
        import requests
        base = os.getenv("AKSHARE_API_URL", "http://akshare-api:8079").rstrip("/")
        r = requests.get(f"{base}/health", timeout=5)
        if r.status_code != 200:
            return False, f"AkShare 返回 HTTP {r.status_code}"
        try:
            body = r.json() or {}
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        raw_breakers = body.get("open_breakers")
        if isinstance(raw_breakers, (list, tuple, set)):
            breakers = [str(b) for b in raw_breakers if b]
        else:
            breakers = []
        if breakers or str(body.get("status") or "") == "degraded":
            names = "、".join(breakers) or "未知接口"
            return True, (f"AkShare 代理可达，但上游接口熔断中: {names}"
                          "（相关行情已降级到备源；先查上游可用性，再看行情结论）")
        return True, "AkShare 可用"
    except Exception as e:
        return False, _scrub(f"AkShare 检查失败: {type(e).__name__}: {e}")


def check_admin_auth():
    """管理写接口认证配置（规格书 §7.1）。

    `SCHEDULER_ADMIN_API=true` 但 Token 哈希未配置或格式非法时必须失败 ——
    绝不允许以「认证未配置」为由退化成无认证访问。
    """
    try:
        from backend import admin_auth
        st = admin_auth.auth_health()
    except Exception as e:
        return False, _scrub(f"认证配置检查失败: {type(e).__name__}: {e}")
    return bool(st.get("ok")), str(st.get("detail") or "")


def _timezone_problem(now=None) -> str:
    """本地时区必须是 Asia/Shanghai（+08:00），否则返回问题描述。

    为什么值得当成依赖故障：镜像里的 `/etc/localtime` 是 UTC，只有 compose 的
    `TZ` 环境变量把本地时间拨到 CST。一旦有人用 `docker run` 起、或新加的服务
    忘了抄 `TZ`，`datetime.now()` 就退回 UTC：任务实例键（`YYYYMMDD`）、「今天」、
    盘前/盘后时间窗全部整体偏移 8 小时，而且**没有任何报错** —— 通常第二天才发现
    「昨天那个任务没跑」。
    """
    if now is None:
        # 注意：`datetime.now()` 本身是 naive 的（tzinfo 为空），直接对它调用
        # `utcoffset()` 恒为 None —— 必须先 `astimezone()` 按系统本地时区补偏移，
        # 否则这条守卫会在所有正常环境里误报（第一版就是这么错的）。
        now = datetime.now().astimezone()
    off = now.utcoffset()
    if off is None:
        return "本地时间是 naive datetime（没有时区信息），任务键与日期会漂移"
    if off != timedelta(hours=8):
        minutes = int(off.total_seconds() // 60)
        return (f"本地时区偏移 {minutes:+d} 分钟，应为 +480（Asia/Shanghai）；"
                "容器缺 TZ 时会退回镜像里的 UTC，任务键与时间窗会整体偏移")
    return ""


def check_environment():
    """运行环境与目标守卫（规格书 §8.2）。

    生产环境误连测试实例、或测试环境连到真实库 → 必须失败。
    这是「系统照常运行但数据全写错地方」这类事故的唯一防线。
    另外把「本地时区不是 +08:00」也判为失败：那等于所有日期键都错位，
    但表面上一切正常。
    """
    try:
        from backend import environment
        ok, detail = environment.environment_ok()
    except Exception as e:
        return False, _scrub(f"环境检查失败: {type(e).__name__}: {e}")
    tz = _timezone_problem()
    if tz:
        return False, _scrub(f"{detail}；{tz}")
    return ok, detail


def check_target_consistency():
    """API 与 scheduler 的目标一致性（§8.2 第 3、4 条）。

    两者都记录过且目标不同 → 失败；只有一个记录过 → 通过（单容器部署场景）。
    """
    try:
        from backend import environment
        return environment.consistency_ok()
    except Exception as e:
        return False, _scrub(f"目标一致性检查失败: {type(e).__name__}: {e}")


_PROBES = {
    "config": "check_config",
    "sqlite": "check_sqlite",
    "mysql": "check_mysql",
    "mongodb": "check_mongodb",
    "akshare": "check_akshare",
    "admin_auth": "check_admin_auth",
    "environment": "check_environment",
    "target_consistency": "check_target_consistency",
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
