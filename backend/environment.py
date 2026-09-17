"""运行环境与目标一致性守卫（规格书 §8.2 / §8.3）。

解决的问题：生产环境**误连测试库**（或反过来）是最危险的一类配置错误 ——
系统照常运行、健康检查全绿，但数据全写进了错的地方。

三条硬规则：
1. `APP_ENV=production` 时，Mongo/MySQL 主机名含 `test` → readiness **必须失败**；
2. `APP_ENV=test` 时，数据库名必须含明确的测试标记；
3. API 与 scheduler 报告的目标主机必须**一致** —— 不允许一个连这个 Mongo、
   另一个连那个。

健康响应只暴露**安全摘要**（主机、端口、库名），绝不含用户名、密码、连接串。
"""
import hashlib
import logging
import os
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)
SHANGHAI = timezone(timedelta(hours=8))

# 环境取值
ENV_PRODUCTION = "production"
ENV_TEST = "test"
ENV_DEVELOPMENT = "development"

VALID_ENVS = (ENV_PRODUCTION, ENV_TEST, ENV_DEVELOPMENT)

# 主机名里出现这些子串即视为「测试实例」
TEST_HOST_MARKERS = ("test", "qt-test", "staging", "sandbox", "dev")

# 数据库名里必须出现的测试标记（test 环境）
TEST_DB_MARKERS = ("test", "_t_", "sandbox")

# 目标一致性文件的默认位置（API 与 scheduler 共享 data 卷）。
# 每次调用时解析而不是在导入时固化 —— 否则测试与运行时的路径覆盖都不生效。
def target_record_path():
    from pathlib import Path
    configured = os.getenv("TARGET_RECORD_PATH", "").strip()
    if configured:
        return Path(configured)
    data_dir = os.getenv("QUANT_DATA_DIR", "/app/data")
    return Path(data_dir) / "runtime_target.json"


def current_env() -> str:
    """当前运行环境。默认 development（本地不应被当成生产拦截）。"""
    raw = (os.getenv("APP_ENV") or "").strip().lower()
    if raw in VALID_ENVS:
        return raw
    if raw:
        logger.warning("APP_ENV=%r 非法（允许 %s），按 development 处理",
                       raw, "/".join(VALID_ENVS))
    return ENV_DEVELOPMENT


def is_production() -> bool:
    return current_env() == ENV_PRODUCTION


def is_test_env() -> bool:
    return current_env() == ENV_TEST


def _host_looks_like_test(host: str) -> bool:
    low = str(host or "").strip().lower()
    return any(marker in low for marker in TEST_HOST_MARKERS)


# ── 安全摘要（不含任何凭据）────────────────────────────────────────────────

def mongo_summary() -> dict:
    """MongoDB 目标的脱敏摘要。只含 host / port / database。

    `configured` 明确区分「部署方显式配置了主机」与「代码用了默认候选名」——
    生产环境要求显式配置，默认值不算配置（否则漏配会被静默兜住）。
    """
    explicit = (os.getenv("MONGODB_HOST") or "").strip()
    try:
        from backend import db as qdb
        host, port = qdb.mongo_target()
    except Exception:
        host, port = explicit, 27017
    return {
        "host": host or None,
        "port": port,
        "database": os.getenv("MONGODB_DATABASE", "quant_trader"),
        "configured": bool(explicit),
        # 明确不回显：username / password / authSource / 连接串
    }


def mysql_summary() -> dict:
    """MySQL 目标的脱敏摘要。只含 host / port / database。"""
    explicit = (os.getenv("MYSQL_HOST") or "").strip()
    try:
        port = int(os.getenv("MYSQL_PORT", 3306))
    except (TypeError, ValueError):
        port = 3306
    return {
        "host": explicit or None,
        "port": port,
        "database": os.getenv("MYSQL_DATABASE", "home"),
        "configured": bool(explicit),
    }


def target_summary() -> dict:
    """两个存储目标的合并安全摘要。"""
    return {"mongo": mongo_summary(), "mysql": mysql_summary(),
            "app_env": current_env()}


def target_fingerprint() -> str:
    """目标指纹：用于跨服务一致性比对。不含凭据。

    只取 host/port/database（不含 `configured` 标志）—— 指纹表达的是
    「连到哪里」，而不是「怎么配的」。
    """
    m = mongo_summary()
    y = mysql_summary()
    blob = (f"{m['host']}|{m['port']}|{m['database']}|"
            f"{y['host']}|{y['port']}|{y['database']}")
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


# ── 环境守卫 ────────────────────────────────────────────────────────────────

def environment_violations() -> list[str]:
    """返回环境配置违规列表。空列表 = 通过。

    生产：主机名含 test → 违规（这是最严重的一类）。
    测试：库名不含 test 标记 → 违规（防止测试写进真实库）。
    两处都检查 Mongo 与 MySQL。
    """
    problems: list[str] = []
    mongo = mongo_summary()
    mysql = mysql_summary()
    env = current_env()

    if env == ENV_PRODUCTION:
        if mongo["host"] and _host_looks_like_test(mongo["host"]):
            problems.append(
                f"生产环境 (APP_ENV=production) 的 MONGODB_HOST={mongo['host']!r} "
                f"看起来是测试实例，拒绝启动")
        if mysql["host"] and _host_looks_like_test(mysql["host"]):
            problems.append(
                f"生产环境 (APP_ENV=production) 的 MYSQL_HOST={mysql['host']!r} "
                f"看起来是测试实例，拒绝启动")
        # 生产必须显式配置主机：代码里的默认候选名不算配置，
        # 否则漏配 .env 会被默认值静默兜住，连到意料之外的地方。
        if not mongo.get("configured"):
            problems.append("生产环境未显式配置 MONGODB_HOST")
        if not mysql.get("configured"):
            problems.append("生产环境未显式配置 MYSQL_HOST")

    elif env == ENV_TEST:
        for label, summary in (("MONGODB_DATABASE", mongo),
                               ("MYSQL_DATABASE", mysql)):
            dbname = str(summary.get("database") or "").lower()
            if dbname and not any(mk in dbname for mk in TEST_DB_MARKERS):
                problems.append(
                    f"测试环境 (APP_ENV=test) 的 {label}={summary['database']!r} "
                    f"不含测试标记，拒绝运行以免写入真实库")

    return problems


def environment_ok() -> tuple[bool, str]:
    """健康检查用的环境判定。"""
    problems = environment_violations()
    if problems:
        return False, "；".join(problems)[:300]
    env = current_env()
    mongo = mongo_summary()
    return True, f"环境 {env}，MongoDB 目标 {mongo['host']}:{mongo['port']}"


# ── 跨服务目标一致性（§8.2 第 3、4 条）─────────────────────────────────────

def record_target(role: str, store_path=None) -> dict:
    """把本进程的目标指纹写入共享文件，供另一角色比对。

    API 与 scheduler 都挂载同一个 data 卷，因此这个文件是它们共同可见的。
    只写指纹与安全摘要，不写任何凭据。

    `store_path` 可显式指定记录文件（测试用）。
    """
    import json
    from pathlib import Path

    entry = {
        "role": role,
        "fingerprint": target_fingerprint(),
        "summary": target_summary(),
        "recorded_at": datetime.now(SHANGHAI).isoformat(),
    }
    try:
        path = Path(store_path) if store_path else target_record_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # 合并写：保留另一角色的记录
        data = {}
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                data = {}
        data[role] = entry
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        os.replace(tmp, path)
    except Exception as e:
        logger.debug("写目标指纹失败（不影响运行）: %s", e)
    return entry


def read_recorded_targets(max_age_seconds: int | None = None) -> dict:
    """读取各角色记录的目标。

    **只返回新鲜的记录**：容器崩溃或旧配置遗留的记录会长期留在共享文件里，
    若不设时效，对照出来的「目标不一致」是历史垃圾而非真实故障
    （实测踩到过：scheduler 首次启动未传 MYSQL_* 留下的记录，
    在后续用正确配置重启后仍导致 readiness 误报）。
    """
    import json
    if max_age_seconds is None:
        max_age_seconds = _env_int("TARGET_RECORD_MAX_AGE_SECONDS", 900)
    try:
        path = target_record_path()
        if not path.exists():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}

    now = datetime.now(SHANGHAI)
    fresh = {}
    for role, entry in (data or {}).items():
        if not isinstance(entry, dict):
            continue
        ts = _parse_iso(entry.get("recorded_at"))
        if ts is None:
            continue                       # 无时间戳的旧格式记录一律丢弃
        age = (now - ts).total_seconds()
        if age <= max_age_seconds:
            fresh[role] = entry
        else:
            logger.debug("目标记录已过期（%s，%.0fs 前），忽略", role, age)
    return fresh


def _parse_iso(text):
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(str(text))
        return dt if dt.tzinfo else dt.replace(tzinfo=SHANGHAI)
    except (ValueError, TypeError):
        return None


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def refresh_target_record(role: str, store_path=None) -> dict:
    """重新记录本进程目标（供定期心跳调用）。

    启动时记一次不够：容器可能在配置修正后重启，而记录文件里留着旧指纹。
    由 scheduler 的续约循环周期性重录，保证文档与运行实例一致。
    """
    return record_target(role, store_path=store_path)


def consistency_check() -> dict:
    """比对 API 与 scheduler 记录的目标是否一致。

    - 两者都记录过（且记录新鲜）且指纹相同 → 一致
    - 两者都记录过但指纹不同 → 不一致（§8.2）
    - **只剩一个角色记录** → 生产模式下判**失败**

    第三点是一次真实生产事故的教训：API 只在启动时 `record_target("api")`
    写一次，而记录时效是 900s；scheduler 每 30s 刷新自己那份。
    于是部署约 15 分钟后 api 记录必然过期，比对退化成「只有 scheduler」，
    而老实现返回 `consistent=None`，`consistency_ok()` 又把非 False 都当通过
    —— 双容器一致性检查**永久静默失效**，readiness 依旧全绿。
    """
    data = read_recorded_targets()
    api = data.get("api")
    sched = data.get("scheduler")
    out = {
        "api": (api or {}).get("summary"),
        "scheduler": (sched or {}).get("summary"),
        "consistent": None,
        "detail": "",
    }
    if not api or not sched:
        missing = [r for r, v in (("api", api), ("scheduler", sched)) if not v]
        out["missing_roles"] = missing
        # 生产模式下必须两个新鲜记录同时在：缺任何一个都意味着
        # 「另一个角色连的是什么」这件事当前不可验证，不能算通过。
        if current_env() == "production":
            out["consistent"] = False
            out["detail"] = (
                "生产模式下无法完成目标比对（缺失新鲜记录: " +
                ",".join(missing) + "）；该角色可能未启动或记录已过期，"
                "无法排除数据分裂风险")
            logger.error("[严重] %s", out["detail"])
        else:
            out["detail"] = ("仅有一个角色记录过目标（缺失: " +
                             ",".join(missing) + "），暂无法比对"
                             "（非生产环境不判失败）")
            logger.warning("%s", out["detail"])
        return out

    if api.get("fingerprint") == sched.get("fingerprint"):
        out["consistent"] = True
        out["detail"] = "API 与 scheduler 目标一致"
    else:
        out["consistent"] = False
        out["detail"] = "API 与 scheduler 连接了不同的存储目标，存在数据分裂风险"
        logger.error("[严重] %s", out["detail"])
    return out


def consistency_ok() -> tuple[bool, str]:
    """健康检查用的一致性判定。

    - `True`  → 通过；
    - `False` → 失败（不一致，或**生产下缺失记录**）；
    - `None`  → 信息不足。**生产下判失败**（不能把「无法比对」当没问题，
      那正是真实生产事故的成因）；非生产下放宽，避免单容器开发误报。

    环境判断集中在 consistency_check()，这里只做一次幂等的兜底，
    保证任何调用路径都不会把 None 当成通过。
    """
    result = consistency_check()
    if result["consistent"] is True:
        return True, result["detail"] or "目标一致"
    if result["consistent"] is None and current_env() != "production":
        return True, result["detail"] or "目标一致性不适用（非生产）"
    return False, result["detail"] or "目标一致性无法确认"


# ── 数据一致性快照（§8.3）──────────────────────────────────────────────────

# 关键集合/表。**以代码实际引用为准**，不凭文档臆造。
KEY_MONGO_COLLECTIONS = (
    "user_config",
    "screening_results",
    "analysis_runs",
    "news",
    "metrics",
    "bar_cache",
)

KEY_MYSQL_TABLES = (
    "holdings",
    "transactions",
    "account_summary",
    "daily_profit_loss",
    "trade_idempotency",
)


def snapshot_mongo() -> dict:
    """MongoDB 数据快照：库/集合数量、关键集合文档数、最新业务时间。"""
    out = {"available": False, "database": None, "collection_count": 0,
           "collections": {}, "error": None}
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            out["error"] = "MongoDB 不可用"
            return out
        out["available"] = True
        out["database"] = db.name
        names = list(db.list_collection_names())
        out["collection_count"] = len(names)
        for name in KEY_MONGO_COLLECTIONS:
            if name not in names:
                out["collections"][name] = {"present": False, "count": 0}
                continue
            try:
                count = db[name].estimated_document_count()
            except Exception:
                count = None
            out["collections"][name] = {"present": True, "count": count}
    except Exception as e:
        out["error"] = f"{type(e).__name__}"
    return out


def snapshot_mysql() -> dict:
    """MySQL 数据快照：关键表行数。只读，不写。"""
    out = {"available": False, "database": None, "tables": {}, "error": None}
    try:
        from backend import mysql_db
        if not mysql_db.is_available():
            out["error"] = "MySQL 不可用"
            return out
        out["available"] = True
        out["database"] = os.getenv("MYSQL_DATABASE", "home")
        with mysql_db.get_conn() as conn:
            with conn.cursor() as cur:
                for table in KEY_MYSQL_TABLES:
                    try:
                        cur.execute(f"SELECT COUNT(*) AS n FROM `{table}`")
                        row = cur.fetchone()
                        n = row["n"] if isinstance(row, dict) else row[0]
                        out["tables"][table] = {"present": True, "count": int(n)}
                    except Exception:
                        out["tables"][table] = {"present": False, "count": None}
    except Exception as e:
        out["error"] = f"{type(e).__name__}"
    return out


def take_snapshot(label: str = "manual") -> dict:
    """取一次完整快照。部署前后各取一次用于比对（§8.3）。"""
    return {
        "label": label,
        "taken_at": datetime.now(SHANGHAI).isoformat(),
        "environment": current_env(),
        "target": target_summary(),
        "target_fingerprint": target_fingerprint(),
        "mongodb": snapshot_mongo(),
        "mysql": snapshot_mysql(),
    }


def compare_snapshots(before: dict, after: dict) -> dict:
    """比对两次快照。

    §8.3 明确：**数量差异不能直接解释为成功或失败**，必须结合迁移窗口内
    的新增数据。因此这里只标记变化与「归零」异常，不给出通过/失败结论。
    """
    result = {"deltas": {}, "alarms": [], "notes": []}

    if before.get("target_fingerprint") != after.get("target_fingerprint"):
        result["alarms"].append(
            "目标指纹发生变化：部署前后连接的不是同一个存储目标")

    b_mongo = (before.get("mongodb") or {}).get("collections") or {}
    a_mongo = (after.get("mongodb") or {}).get("collections") or {}
    deltas = {}
    for name in KEY_MONGO_COLLECTIONS:
        b = (b_mongo.get(name) or {}).get("count")
        a = (a_mongo.get(name) or {}).get("count")
        if b is None and a is None:
            continue
        deltas[f"mongo.{name}"] = {"before": b, "after": a}
        # 关键集合突然归零 → 立即告警（§8.3）
        if b and b > 0 and a == 0:
            result["alarms"].append(f"关键集合 {name} 由 {b} 归零，必须立即回滚")

    b_my = (before.get("mysql") or {}).get("tables") or {}
    a_my = (after.get("mysql") or {}).get("tables") or {}
    for name in KEY_MYSQL_TABLES:
        b = (b_my.get(name) or {}).get("count")
        a = (a_my.get(name) or {}).get("count")
        if b is None and a is None:
            continue
        deltas[f"mysql.{name}"] = {"before": b, "after": a}
        if b and b > 0 and a == 0:
            result["alarms"].append(f"关键表 {name} 由 {b} 归零，必须立即回滚")

    result["deltas"] = deltas
    result["notes"].append(
        "数量差异需结合迁移窗口内新增数据解释，不能直接判定成功或失败")
    return result
