import logging
import os
import sys
import time
from pathlib import Path
from typing import Optional

import yaml
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")

_PROJECT_ROOT = Path(__file__).parent.parent
_CONFIG_CANDIDATES = (
    _PROJECT_ROOT / "config" / "config.yaml",
    _PROJECT_ROOT / "config.yaml",
)
_cached: dict | None = None
_cached_at: float = 0.0
# 配置缓存的有效期（秒）。API 与 scheduler 是两个进程，各自持有一份内存缓存：
# 在页面上改一个开关，API 进程自己清了缓存，调度进程却还拿着旧值 —— 用户看到
# 「已保存」，实际要重启容器才生效。2026-10-21 排查盘前开关时踩到：库里已经
# 是 auto_analyze=true，scheduler 进程里还是 false，第二天照样跳过。
# 30 秒的 TTL 让改动最迟半分钟内跨进程生效，而 _load() 只是一次 YAML+一次
# Mongo 查询，对每 5 分钟的调度循环完全无压力。
CACHE_TTL_SECONDS = 30.0
logger = logging.getLogger(__name__)


def get_config() -> dict:
    """返回配置：YAML 提供默认值，MongoDB user_config 覆盖用户自定义部分。"""
    global _cached, _cached_at
    now = time.monotonic()
    if _cached is None or (now - _cached_at) > CACHE_TTL_SECONDS:
        _cached = _load()
        _cached_at = now
    return _cached


def invalidate_cache():
    """丢弃本进程的配置缓存（下一次 get_config 重新读库）。"""
    global _cached, _cached_at
    _cached = None
    _cached_at = 0.0


def _load() -> dict:
    config_path = _resolve_config_path()
    with open(config_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    # 从 MongoDB 读用户已保存的配置，覆盖 YAML 默认值
    try:
        from backend.db import get_db
        db = get_db()
        if db is not None:
            doc = db["user_config"].find_one({"_id": "settings"}, {"_id": 0})
            if doc:
                _deep_update(cfg, doc)
    except Exception as e:
        logger.warning(f"从 MongoDB 加载用户配置失败，使用 YAML 默认值: {e}")
    return cfg


def _resolve_config_path() -> Path:
    for path in _CONFIG_CANDIDATES:
        if path.exists():
            return path
    expected = " or ".join(str(path) for path in _CONFIG_CANDIDATES)
    raise FileNotFoundError(f"配置文件不存在，请创建 {expected}")


def _deep_update(base: dict, override: dict):
    """将 override 递归合并到 base（就地修改）。"""
    for k, v in override.items():
        if k in base and isinstance(base[k], dict) and isinstance(v, dict):
            _deep_update(base[k], v)
        else:
            base[k] = v


def _flatten(d: dict, prefix: str = "") -> dict:
    """把嵌套 dict 展平为 MongoDB dot-notation，list 等非 dict 值保持原样。"""
    result = {}
    for k, v in d.items():
        key = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            result.update(_flatten(v, key))
        else:
            result[key] = v
    return result


def save_config(updates: dict):
    """
    持久化配置到 MongoDB，并刷新内存缓存。
    updates 可以是嵌套 dict，例如：
      save_config({"email": {"enabled": True}})
      save_config({"sim": {"auto_analyze": True}, "real": {"auto_analyze": False}})
    """
    global _cached
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            raise RuntimeError("MongoDB 不可用")
        flat = _flatten(updates)
        db["user_config"].update_one(
            {"_id": "settings"},
            {"$set": flat},
            upsert=True,
        )
        logger.info(f"配置已持久化到 MongoDB: {list(flat.keys())}")
    except Exception as e:
        logger.error(f"MongoDB 保存失败: {e}，配置可能在重启后丢失")
        raise
    finally:
        invalidate_cache()   # 无论成功失败都清缓存，下次读取最新状态


def reload_config() -> dict:
    invalidate_cache()
    return get_config()


# opencode Console Go（zen/go）自 2026-09-05 起强制要求每个请求带
# x-opencode-session 头，缺失返回 400 MissingSessionID（"cannot be routed
# efficiently"）。值用于会话路由亲和：默认按进程生成一个稳定 UUID（同进程
# 多次调用复用，利于路由到同一后端）；可用 OPENCODE_SESSION_ID 显式指定
# 一个固定值（跨进程复用同一会话）。
_opencode_session: Optional[str] = None


def get_opencode_session() -> str:
    """opencode 请求的 x-opencode-session 值：env 可覆盖，否则进程级稳定 UUID。"""
    global _opencode_session
    if _opencode_session is None:
        s = os.getenv("OPENCODE_SESSION_ID", "").strip()
        if not s:
            import uuid
            s = uuid.uuid4().hex
        _opencode_session = s
    return _opencode_session


def get_llm_config() -> dict:
    cfg = get_config()["llm"]
    provider = cfg["provider"].lower()

    provider_defaults = {
        "deepseek":    ("https://api.deepseek.com",           "DEEPSEEK_API_KEY"),
        "kimi":        ("https://api.moonshot.cn/v1",         "MOONSHOT_API_KEY"),
        "minimax":     ("https://api.minimax.chat/v1",        "MINIMAX_API_KEY"),
        "qwen":        ("https://dashscope.aliyuncs.com/compatible-mode/v1", "DASHSCOPE_API_KEY"),
        "siliconflow": ("https://api.siliconflow.cn/v1",      "SILICONFLOW_API_KEY"),
        "openrouter":  ("https://openrouter.ai/api/v1",       "OPENROUTER_API_KEY"),
        "openai":      ("https://api.openai.com/v1",          "OPENAI_API_KEY"),
        "anthropic":   (None,                                  "ANTHROPIC_API_KEY"),
        # OpenCode Zen 的 go 中转套餐（OpenAI 兼容协议）
        "opencode":    ("https://opencode.ai/zen/go/v1",      "OPENCODE_API_KEY"),
    }

    default_url, env_key = provider_defaults.get(provider, (None, "OPENAI_API_KEY"))
    base_url = cfg.get("base_url") or default_url
    # 防呆：有人会把完整 /chat/completions 路径当 base_url 填进来，
    # LangChain 会再拼一次路径，去掉重复段
    if base_url and base_url.rstrip("/").endswith("/chat/completions"):
        base_url = base_url.rstrip("/")[:-len("/chat/completions")]
    api_key = os.getenv(env_key, "")
    # API 与 scheduler 是不同进程；页面保存只更新 API 的环境变量。
    # 每次构造客户端读取持久化密钥，让独立调度器也立即使用最新配置。
    try:
        from backend.db import get_db
        db = get_db()
        if db is not None:
            keys = db["api_keys"].find_one({}, {provider: 1, "_id": 0}) or {}
            if provider in keys:
                api_key = keys[provider] or ""
    except Exception:
        logger.warning("读取最新模型密钥失败，使用进程配置")

    # opencode 需要 x-opencode-session 头（go 套餐强制），统一在此注入
    extra_headers = None
    if provider == "opencode":
        extra_headers = {"x-opencode-session": get_opencode_session()}

    return {
        "provider": provider,
        "deep_model": cfg["deep_model"],
        "quick_model": cfg["quick_model"],
        # 可选第二快速模型：双模型投票用（结论一致加置信、分歧降置信）
        "quick_model2": str(cfg.get("quick_model2") or ""),
        "base_url": base_url,
        "api_key": api_key,
        "extra_headers": extra_headers,
        "max_debate_rounds": cfg.get("max_debate_rounds", 1),
        "max_risk_discuss_rounds": cfg.get("max_risk_discuss_rounds", 1),
        # 单次调用超时。取不到就给 60 秒：宁可判失败换 fallback，也不让 SDK
        # 按 TCP 默认超时把一只标的拖成十几分钟（盘前任务按只串行累加）。
        "timeout_s": float(cfg.get("timeout_s") or 60),
        # 二次意见（quick_model2）单独的超时：它只用来给主模型的结论加/减置信度，
        # 实测一次要 15–19 秒；拿主模型的 60 秒去等它，等于把快速巡检变成慢速巡检。
        # 10 秒是「快的就用、慢的就当没有」的分界：超时降级不降速。
        "second_timeout_s": float(cfg.get("second_timeout_s") or 10),
    }


def get_watchlist() -> list[dict]:
    """返回监控标的列表，兼容旧版 stocks 字段。"""
    cfg = get_config()
    if "watchlist" in cfg and cfg["watchlist"]:
        return cfg["watchlist"]
    # 旧版兼容
    return [{"code": c, "name": c, "type": "stock"} for c in cfg.get("stocks", [])]


def get_watch_codes() -> list[str]:
    """仅返回代码列表（兼容旧逻辑）。"""
    return [w["code"] for w in get_watchlist()]


# 标的类型元数据
INSTRUMENT_TYPES = {
    "stock":       {"label": "A股个股",  "lot": 100,  "stamp_duty": True,  "has_fundamental": True},
    "etf_broad":   {"label": "宽基ETF",  "lot": 100,  "stamp_duty": False, "has_fundamental": False},
    "etf_strategy":{"label": "策略ETF",  "lot": 100,  "stamp_duty": False, "has_fundamental": False},
    "etf_sector":  {"label": "行业ETF",  "lot": 100,  "stamp_duty": False, "has_fundamental": False},
    "bond_convert":{"label": "可转债",   "lot": 10,   "stamp_duty": False, "has_fundamental": False},
    "hk":          {"label": "港股通",   "lot": 100,  "stamp_duty": True,  "has_fundamental": True},
}


def get_instrument_meta(itype: str) -> dict:
    return INSTRUMENT_TYPES.get(itype, INSTRUMENT_TYPES["stock"])


def stamp_duty_rate_for(code: str) -> float:
    """印花税率按标的类型：ETF/可转债免征，个股用配置值（2023-08 起 0.05%）。

    回测和模拟撮合都从这里取 —— 统一口径，别各自硬编码。
    """
    try:
        from backend.engine.screener import _code_to_type
        itype = _code_to_type(str(code))
    except Exception:
        itype = "stock"
    if itype in ("etf_broad", "etf_strategy", "etf_sector", "bond_convert"):
        return 0.0
    try:
        return float(get_config().get("matching", {}).get("stamp_duty_rate", 0.0005))
    except (TypeError, ValueError):
        return 0.0005


def get_ta_path() -> Path:
    path = os.getenv("TRADING_AGENTS_PATH", "/data/quantitative/TradingAgents-CN")
    p = Path(path)
    if p not in sys.path:
        sys.path.insert(0, str(p))
    return p

