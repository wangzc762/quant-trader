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


# 交易所/板块前缀。顺序有意义：先 ETF/基金（5/15/16/18 开头），再个股。
_STAR_PREFIXES = ("688", "689")
_BJ_PREFIXES = ("8", "4", "92")
_SZ_PREFIXES = ("00", "30", "20")


def market_of(code) -> str:
    """按代码前缀判断「市场归属」：`sh` / `sz` / `star` / `bj` / `etf` / `fund` / `unknown`。

    这是 `stock_meta.market` 的唯一口径来源（也用于修复历史脏数据）。

    为什么不用数据库里的 `market` 字段：2026-11 的 ETF 元数据同步把 84 只个股的
    `market` 写成了 `etf`（`--etf-from-file` 清单里混进了个股），按字段聚合会把
    贵州茅台算成 ETF。代码前缀不会说谎。

    判定顺序：
    1. 场内 ETF（50/51/52/56/57/58/15/16/18）→ `etf`；该前缀口径较粗，
       501xxx 这类 LOF 也会落进 `etf`（与 `is_etf_code` 保持一致，宁可粗不错配）；
    2. 688/689 → `star`；8/4/92 开头 → `bj`；00/30/20 开头 → `sz`；
    3. 其余 6 开头（600/601/603/605…）→ `sh`；
    4. 无法识别 → `unknown`。

    指数代码（000300 等）与个股 000001 前缀相同，本函数**不**区分指数。
    """
    pure = normalize_code(code)
    if pure is None:
        digits = "".join(ch for ch in str(code or "") if ch.isdigit())
        if len(digits) < 6:
            return "unknown"
        pure = digits[:6]
    if is_etf_code(pure):
        return "etf"
    if pure.startswith(_STAR_PREFIXES):
        return "star"
    if pure.startswith(_BJ_PREFIXES):
        return "bj"
    if pure.startswith(_SZ_PREFIXES):
        return "sz"
    if pure.startswith("6"):
        return "sh"
    return "unknown"
