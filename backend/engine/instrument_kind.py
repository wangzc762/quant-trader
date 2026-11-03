"""标的代码的「基金 / ETF」判定：单一源头。

历史上有四处各自维护一份 ETF 前缀表（`metrics_ingest`、`sector_news`、
`ta_data_bridge`、`scripts/ab_history_replay`），口径不完全一致。本模块只提供
代码层面的判定，不依赖数据库、行情或类型快照，供各处 import。

两套口径是刻意保留的：
- `is_etf_code`：A 股场内 ETF 的代码前缀（50/51/52/56/57/58、15/16/18）。
  用于「这只代码是不是 ETF」的业务判断。
- `is_fund_code`：更宽的「基金代码」口径（5 开头、15/16 开头），
  `ta_data_bridge` 历史上用它把 ETF 请求路由到库存，行为保持不变。
"""
from __future__ import annotations

import re

# 场内 ETF：沪市 50/51/52/56/57/58、深市 15/16/18
ETF_PREFIXES = ("50", "51", "52", "56", "57", "15", "16", "18", "58")

# 更宽的基金代码口径（ta_data_bridge 历史行为）
FUND_PREFIXES = ("5", "15", "16")

_CODE_RE = re.compile(r"(?:(?:sh|sz)\.?)?(\d{6})(?:\.(?:SH|SZ))?", re.I)


def normalize_code(value) -> str | None:
    """`sh600519` / `600519.SH` / `600519` → `600519`；无法识别返回 None。"""
    if value is None:
        return None
    match = _CODE_RE.fullmatch(str(value).strip())
    return match.group(1) if match else None


def is_etf_code(code) -> bool:
    """按代码前缀判断是否场内 ETF（不查类型快照）。"""
    pure = normalize_code(code)
    if pure is None:
        # 兼容带后缀但非标准写法的历史数据：取前 6 位数字
        digits = "".join(ch for ch in str(code or "") if ch.isdigit())
        if len(digits) < 6:
            return False
        pure = digits[:6]
    return pure[:2] in ETF_PREFIXES


def is_fund_code(value) -> bool:
    """更宽的基金代码口径（ta_data_bridge 路由用），行为与历史实现一致。"""
    pure = normalize_code(value)
    if pure is None:
        return False
    return pure.startswith(FUND_PREFIXES)


def kind(code) -> str:
    """粗分类：`etf` / `stock`（指数代码不在此判定，避免与 000001 这类个股冲突）。"""
    if normalize_code(code) is None:
        return "unknown"
    return "etf" if is_etf_code(code) else "stock"
