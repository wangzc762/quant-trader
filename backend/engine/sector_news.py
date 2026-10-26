"""ETF 行业新闻解析：把 ETF 代码映射到行业/主题关键词，用于拉取行业层面新闻。

ETF 本身没有公司新闻，但它跟踪的行业/主题（及龙头成分股）有大量新闻。
本模块从 ETF 名称提取主题关键词（如 酒ETF→酒、创业板ETF→创业板），
供选股新闻情绪与深度分析新闻分析师复用，两处口径一致。
"""
from __future__ import annotations

import re
import time
import logging

logger = logging.getLogger(__name__)

_name_cache: dict[str, tuple] = {}   # code -> (name, ts)
_NAME_TTL = 6 * 3600

# 名称里需要剥离的基金结构词（关键词 = 主题词，取 ETF 等词之前的部分）
_STRIP_RE = re.compile(r"(ETF|LOF|QDII|指数|基金|联接|增强|发起式).*$")
# 常见基金公司后缀（个别名称主题词在后、公司在前的兜底清理）
_COMPANY_RE = re.compile(
    r"(华夏|易方达|南方|嘉实|华泰柏瑞|国泰|博时|广发|富国|汇添富|鹏华|工银|"
    r"银华|招商|天弘|华宝|平安|建信|景顺长城|大成|中欧|万家|永赢|华安)$")


def is_etf(code: str, instrument_type: str | None = None) -> bool:
    if (instrument_type or "") in ("etf_broad", "etf_strategy", "etf_sector"):
        return True
    try:
        from backend.engine.screener import _code_to_type
        return _code_to_type(code) in ("etf_broad", "etf_strategy", "etf_sector")
    except Exception:
        c = str(code).split(".")[0].zfill(6)
        return c[:2] in ("50", "51", "56", "58", "15", "16", "52")


def sector_keyword_from_name(name: str | None) -> str | None:
    """从 ETF 名称提取行业/主题关键词。"""
    if not name:
        return None
    base = _STRIP_RE.sub("", str(name)).strip()
    base = _COMPANY_RE.sub("", base).strip()
    # 去掉纯交易所/规模冗余词
    base = base.replace("场内", "").strip()
    return base or None


def _lookup_name(code: str) -> str:
    symbol = str(code).split(".")[0].zfill(6)
    cached = _name_cache.get(symbol)
    if cached and time.time() - cached[1] < _NAME_TTL:
        return cached[0]
    name = ""
    try:
        from backend.feed import get_batch_quotes
        q = get_batch_quotes([symbol]) or {}
        name = (q.get(symbol) or {}).get("name") or ""
    except Exception:
        pass
    _name_cache[symbol] = (name, time.time())
    return name


def resolve_sector_query(code: str, instrument_type: str | None = None,
                         name: str | None = None) -> str | None:
    """ETF → 行业关键词；非 ETF 返回 None（调用方沿用按代码查新闻）。"""
    if not is_etf(code, instrument_type):
        return None
    kw = sector_keyword_from_name(name) if name else None
    if not kw:
        kw = sector_keyword_from_name(_lookup_name(code))
    return kw
