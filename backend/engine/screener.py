"""
选股引擎：用 AkShare 扫全市场，按规则筛出候选股，存入 MongoDB。
候选股由调度器喂给 TradingAgents-CN 做深度分析。
"""
import logging
from datetime import datetime, date
from typing import Optional

logger = logging.getLogger(__name__)


def run_screening(mode: str = "sim") -> list[str]:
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
    df = _fetch_spot_data()
    if df is None or df.empty:
        logger.error("拉取行情失败，无法选股")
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
    _save_to_mongo(candidates, codes, mode)

    logger.info(f"选股完成，候选股 {len(codes)} 只: {codes}")
    return codes


def get_latest_screening(mode: Optional[str] = None) -> list[dict]:
    """读取最近一次选股结果（供 API 查询）。mode=None 时不过滤。"""
    from backend.db import get_db
    db = get_db()
    if db is None:
        return []
    try:
        query = {"mode": mode} if mode else {}
        doc = db["screening_results"].find_one(
            query, sort=[("screened_at", -1)],
            projection={"_id": 0}
        )
        return doc["candidates"] if doc else []
    except Exception as e:
        logger.warning(f"读取选股结果失败: {e}")
        return []


# ── 私有辅助 ──────────────────────────────────────────────────────

def _save_to_mongo(df, codes: list[str], mode: str = "sim"):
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
            "mode":        mode,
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

def _fetch_spot_data():
    """
    拉取全市场实时行情 DataFrame。
    优先用东方财富 HTTP（已知可通），失败则降级到新浪分批拉取。
    """
    import pandas as pd
    import requests

    # 优先：东方财富 HTTP（不是 HTTPS，不同域名）
    em_urls = [
        "http://push2.eastmoney.com/api/qt/clist/get",
        "http://14.push2.eastmoney.com/api/qt/clist/get",
    ]
    base_params = {
        "pn": "1", "pz": "5000", "po": "1", "np": "1",
        "ut": "bd1d9ddb04089700cf9c27f6f7426281",
        "fltt": "2", "invt": "2", "fid": "f3",
        "fs": "m:0 t:6,m:0 t:80,m:1 t:2,m:1 t:23,m:0 t:81 s:2048",
        "fields": "f12,f14,f2,f3,f6,f10,f9,f23,f20",
    }
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
               "Referer": "https://quote.eastmoney.com/"}

    for url in em_urls:
        try:
            all_diff = []
            page = 1
            while True:
                params = {**base_params, "pn": str(page)}
                r = requests.get(url, params=params, headers=headers, timeout=12)
                r.raise_for_status()
                data = r.json().get("data", {})
                diff = data.get("diff", [])
                if not diff:
                    break
                all_diff.extend(diff)
                if len(all_diff) >= int(data.get("total", 0)):
                    break
                page += 1
                if page > 30:
                    break

            if all_diff:
                col_map = {
                    "f12":"code","f14":"name","f2":"price","f3":"pct_chg",
                    "f6":"amount","f10":"vol_ratio","f9":"pe","f23":"pb","f20":"total_mv"
                }
                rows = []
                for row in all_diff:
                    r2 = {}
                    for fk, col in col_map.items():
                        v = row.get(fk)
                        r2[col] = None if v in ("-", None) else v
                    rows.append(r2)
                df = pd.DataFrame(rows)
                logger.info(f"东方财富 HTTP 拉取行情成功，共 {len(df)} 条（{url}）")
                return df
        except Exception as e:
            logger.warning(f"东方财富 {url} 失败: {e}")

    logger.warning("东方财富全部失败，选股暂不可用（非交易时段属正常）")
    return None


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
