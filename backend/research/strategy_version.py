"""策略版本快照（规格书 §9.2）。

版本 ID 必须**可复现**：相同代码 + 相同配置 → 相同版本 ID。
同时**秘密不得参与哈希** —— 否则换一个 API Key 就会产生新版本，
让「策略是否变化」这件事失去意义。

包含（§9.2）：
- Git commit SHA；
- 去秘密后的策略配置规范化 JSON 哈希；
- 因子名称/方向/权重哈希；
- 风控阈值哈希；
- 数据源与复权方式；
- Python 与关键依赖版本；
- 创建时间。

规范化（§9.2）：键排序、稳定浮点表示、排除密码/Token/主机凭据。
"""
import hashlib
import json
import logging
import os
import platform
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger(__name__)
SHANGHAI = timezone(timedelta(hours=8))

# 参与版本计算的配置小节（策略语义相关）
STRATEGY_CONFIG_SECTIONS = (
    "screening", "risk", "analysis", "matching", "backtest",
)

# 必须从哈希中剔除的键（秘密/环境/连接信息）
SECRET_KEY_PATTERNS = (
    "password", "passwd", "pwd", "token", "secret", "api_key", "apikey",
    "credential", "private_key", "access_key", "connection_string",
    "host", "port", "username", "user", "dsn", "url", "endpoint",
)

# 参与版本的关键依赖
KEY_DEPENDENCIES = ("pandas", "numpy", "pymongo", "pymysql", "apscheduler",
                    "fastapi", "scipy", "akshare")


def _is_secret_key(key: str) -> bool:
    low = str(key).lower()
    return any(p in low for p in SECRET_KEY_PATTERNS)


def redact_config(obj, depth: int = 0):
    """递归剔除秘密键。列表保留结构，字典按键过滤。"""
    if depth > 20:
        return "<max-depth>"
    if isinstance(obj, dict):
        return {k: redact_config(v, depth + 1)
                for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))
                if not _is_secret_key(k)}
    if isinstance(obj, list):
        return [redact_config(v, depth + 1) for v in obj]
    if isinstance(obj, (str, int, bool)) or obj is None:
        return obj
    if isinstance(obj, float):
        return _stable_float(obj)
    return str(obj)


def _stable_float(value: float):
    """稳定浮点表示：避免 0.1+0.2 之类的表示差异导致哈希漂移。"""
    if value != value:                       # NaN
        return "NaN"
    if value in (float("inf"), float("-inf")):
        return "Infinity" if value > 0 else "-Infinity"
    # 12 位有效数字足够表达策略参数，再多就是浮点噪声
    return round(value, 12)


def canonical_json(obj) -> str:
    """规范化 JSON：键排序、无多余空格、ensure_ascii=False。"""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), default=str)


def sha256_of(obj) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def git_commit(repo: Path | None = None) -> str:
    """当前 commit SHA。取不到时返回 'unknown'（不抛异常）。"""
    repo = repo or Path(__file__).resolve().parent.parent
    env = os.getenv("CODE_VERSION", "").strip()
    if env and len(env) >= 7 and all(c in "0123456789abcdef" for c in env.lower()):
        return env
    try:
        p = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                           capture_output=True, text=True, timeout=5)
        if p.returncode == 0 and p.stdout.strip():
            return p.stdout.strip()
    except Exception:
        pass
    return "unknown"


def dependency_versions() -> dict:
    """关键依赖版本。取不到的记 'unknown'，不影响其余部分。"""
    out = {"python": platform.python_version()}
    try:
        from importlib import metadata
    except ImportError:
        return out
    for name in KEY_DEPENDENCIES:
        try:
            out[name] = metadata.version(name)
        except Exception:
            out[name] = "unknown"
    return out


def factor_fingerprint(config: dict) -> str:
    """因子名称、方向与权重（§9.2）。"""
    scr = (config.get("screening") or {})
    payload = {
        "factors": scr.get("factors"),
        "factor_weights": scr.get("factor_weights"),
        "enabled_factors": scr.get("enabled_factors"),
        "factor_directions": scr.get("factor_directions"),
        "composer": scr.get("composer"),
    }
    return sha256_of(redact_config(payload))


def risk_fingerprint(config: dict) -> str:
    """风控阈值（§9.2）。"""
    return sha256_of(redact_config(config.get("risk") or {}))


def data_source_fingerprint(config: dict) -> str:
    """数据源与复权方式（§9.2）。"""
    payload = {
        "default_china_data_source": os.getenv("DEFAULT_CHINA_DATA_SOURCE", ""),
        "adjust": (config.get("backtest") or {}).get("adjust"),
        "bar_adjust": (config.get("screening") or {}).get("adjust"),
        "source_priority": (config.get("backtest") or {}).get("source_priority"),
    }
    return sha256_of(redact_config(payload))


def compute_version(config: dict | None = None,
                    repo: Path | None = None) -> dict:
    """计算完整策略版本快照。

    返回 dict，其中 `version_id` 是最终的稳定标识。
    相同代码 + 相同配置必然得到相同 version_id（有测试保证）。
    """
    if config is None:
        try:
            from backend.config import get_config
            config = get_config()
        except Exception as e:
            logger.warning("读取配置失败，策略版本将缺少配置哈希: %s", e)
            config = {}

    strategy_cfg = {k: config.get(k) for k in STRATEGY_CONFIG_SECTIONS
                    if k in config}
    redacted = redact_config(strategy_cfg)
    config_hash = sha256_of(redacted)

    snapshot = {
        "git_commit": git_commit(repo),
        "config_hash": config_hash,
        "factor_fingerprint": factor_fingerprint(config),
        "risk_fingerprint": risk_fingerprint(config),
        "data_source_fingerprint": data_source_fingerprint(config),
        "dependencies": dependency_versions(),
    }

    # version_id 只由「策略语义」决定：代码 + 配置 + 因子 + 风控 + 数据源。
    # 依赖版本与创建时间记录在快照里，但**不**参与 version_id，
    # 否则一次无关的库升级就会让所有历史回测无法比对。
    identity = {
        "git_commit": snapshot["git_commit"],
        "config_hash": config_hash,
        "factor_fingerprint": snapshot["factor_fingerprint"],
        "risk_fingerprint": snapshot["risk_fingerprint"],
        "data_source_fingerprint": snapshot["data_source_fingerprint"],
    }
    snapshot["version_id"] = "sv1-" + sha256_of(identity)[:32]
    snapshot["identity"] = identity
    snapshot["created_at"] = datetime.now(SHANGHAI).isoformat()
    return snapshot


def version_id(config: dict | None = None, repo: Path | None = None) -> str:
    return compute_version(config, repo)["version_id"]
