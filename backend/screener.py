"""
选股引擎：用 AkShare 扫全市场，按规则筛出候选股，存入 MongoDB。
候选股由调度器喂给 TradingAgents-CN 做深度分析。
"""
import logging
from datetime import datetime, date
from typing import Optional

logger = logging.getLogger(__name__)


def run_screening() -> list[str]:
    """
    执行选股，返回候选股代码列表。
    同时将结果写入 MongoDB quant_trader.screening_results。
    """
    from backend.config import get_config
    cfg = get_config().get("screening", {})
    if not cfg.get("enabled", True):
        logger.info("选股功能已关闭")
        return []

    top_n           = cfg.get("top_n", 15)
    min_amount      = cfg.get("min_amount", 50_000_000)
    min_vol_ratio   = cfg.get("min_volume_ratio", 1.2)
    max_pct_chg     = cfg.get("max_pct_chg", 8.0)
    min_pct_chg     = cfg.get("min_pct_chg", -8.0)
    exclude_st      = cfg.get("exclude_st", True)
    # 标的类型过滤，默认只选 A 股个股
    enabled_types   = set(cfg.get("instrument_types") or ["stock"])

    logger.info(f"选股开始，标的类型={enabled_types}，拉取全市场实时行情...")
    try:
        import akshare as ak
        df = ak.stock_zh_a_spot_em()
    except Exception as e:
        logger.error(f"拉取行情失败: {e}")
        return []

    # 列名标准化
    col_map = {
        "代码": "code", "名称": "name",
        "最新价": "price", "涨跌幅": "pct_chg",
        "成交量": "volume", "成交额": "amount",
        "量比": "vol_ratio", "换手率": "turnover",
        "市盈率-动态": "pe", "市净率": "pb",
        "总市值": "total_mv",
    }
    df = df.rename(columns={k: v for k, v in col_map.items() if k in df.columns})

    # 强制数值类型
    for col in ["price", "pct_chg", "amount", "vol_ratio", "pe", "pb", "total_mv"]:
        if col in df.columns:
            df[col] = df[col].apply(_to_float)

    # ── 标的类型过滤 ───────────────────────────────────────────────
    df["_itype"] = df["code"].apply(_code_to_type)
    df = df[df["_itype"].isin(enabled_types)].copy()

    # ── 量化规则过滤 ──────────────────────────────────────────────
    mask = df["price"].notna() & (df["price"] > 0)

    if exclude_st and "name" in df.columns:
        mask &= ~df["name"].str.contains("ST|退|N|C", na=False)

    if "pct_chg" in df.columns:
        mask &= df["pct_chg"].between(min_pct_chg, max_pct_chg)

    if "amount" in df.columns:
        mask &= df["amount"] >= min_amount

    if "vol_ratio" in df.columns:
        mask &= df["vol_ratio"] >= min_vol_ratio

    filtered = df[mask].copy()
    if filtered.empty:
        logger.warning("选股：过滤后无候选股")
        return []

    # ── 综合评分排序（成交额 + 量比 + 涨幅绝对值）──────────────────
    if "amount" in filtered.columns:
        filtered["score"] = (
            filtered["amount"].rank(pct=True) * 0.5 +
            filtered.get("vol_ratio", 1).rank(pct=True) * 0.3 +
            filtered["pct_chg"].abs().rank(pct=True) * 0.2
        )
        filtered = filtered.sort_values("score", ascending=False)

    candidates = filtered.head(top_n)
    codes = candidates["code"].tolist()

    # ── 写入 MongoDB ───────────────────────────────────────────────
    _save_to_mongo(candidates, codes)

    logger.info(f"选股完成，候选股 {len(codes)} 只: {codes}")
    return codes


def get_latest_screening() -> list[dict]:
    """读取最近一次选股结果（供 API 查询）。"""
    from backend.db import get_db
    db = get_db()
    if db is None:
        return []
    try:
        doc = db["screening_results"].find_one(
            {}, sort=[("screened_at", -1)],
            projection={"_id": 0}
        )
        return doc["candidates"] if doc else []
    except Exception as e:
        logger.warning(f"读取选股结果失败: {e}")
        return []


# ── 私有辅助 ──────────────────────────────────────────────────────

def _save_to_mongo(df, codes: list[str]):
    from backend.db import get_db
    db = get_db()
    if db is None:
        return
    try:
        records = []
        for _, row in df.iterrows():
            records.append({
                "code":      str(row.get("code", "")),
                "name":      str(row.get("name", "")),
                "price":     row.get("price"),
                "pct_chg":   row.get("pct_chg"),
                "amount":    row.get("amount"),
                "vol_ratio": row.get("vol_ratio"),
                "pe":        row.get("pe"),
                "pb":        row.get("pb"),
                "total_mv":  row.get("total_mv"),
            })
        db["screening_results"].insert_one({
            "screened_at": datetime.now(),
            "date":        date.today().isoformat(),
            "total":       len(codes),
            "candidates":  records,
        })
    except Exception as e:
        logger.warning(f"写入 MongoDB 失败: {e}")


_BROAD_ETF = {
    '510300','510500','510050','512010','159919','159915',
    '159949','159922','159920','588000','588080','159673',
    '510180','512880','159901','510810','510760','510880',
}

def _code_to_type(code: str) -> str:
    """根据代码规则识别标的类型。"""
    c = str(code).strip()
    if len(c) != 6 or not c.isdigit():
        return "stock"
    if c[:2] in ("11", "12"):
        return "bond_convert"
    if c[:2] in ("50", "51", "52", "15", "16", "18", "58"):
        return "etf_broad" if c in _BROAD_ETF else "etf_sector"
    return "stock"


def _to_float(v):
    try:
        return float(v)
    except Exception:
        return None
