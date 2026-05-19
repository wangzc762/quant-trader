import os
import sys
from pathlib import Path
from functools import lru_cache

import yaml
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")

_CONFIG_PATH = Path(__file__).parent.parent / "config" / "config.yaml"


@lru_cache(maxsize=1)
def get_config() -> dict:
    with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def reload_config() -> dict:
    get_config.cache_clear()
    return get_config()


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
    }

    default_url, env_key = provider_defaults.get(provider, (None, "OPENAI_API_KEY"))
    base_url = cfg.get("base_url") or default_url
    api_key = os.getenv(env_key, "")

    return {
        "provider": provider,
        "deep_model": cfg["deep_model"],
        "quick_model": cfg["quick_model"],
        "base_url": base_url,
        "api_key": api_key,
        "max_debate_rounds": cfg.get("max_debate_rounds", 1),
        "max_risk_discuss_rounds": cfg.get("max_risk_discuss_rounds", 1),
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
    "etf_sector":  {"label": "行业ETF",  "lot": 100,  "stamp_duty": False, "has_fundamental": False},
    "bond_convert":{"label": "可转债",   "lot": 10,   "stamp_duty": False, "has_fundamental": False},
    "hk":          {"label": "港股通",   "lot": 100,  "stamp_duty": True,  "has_fundamental": True},
}


def get_instrument_meta(itype: str) -> dict:
    return INSTRUMENT_TYPES.get(itype, INSTRUMENT_TYPES["stock"])


def get_ta_path() -> Path:
    path = os.getenv("TRADING_AGENTS_PATH", "/data/quantitative/TradingAgents-CN")
    p = Path(path)
    if p not in sys.path:
        sys.path.insert(0, str(p))
    return p
