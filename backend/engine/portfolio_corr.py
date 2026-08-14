"""持仓相关性：几只 ETF 是否真的分散了。

宽基/红利 ETF 高度同涨同跌，持仓数分散只是形式上的。盘后算持仓间
日收益相关系数矩阵，平均两两相关超阈值就在统计页提示「实际分散不足」。
纯本地计算（K线库现成数据），零外部请求。
"""
from __future__ import annotations

import logging
from datetime import datetime

logger = logging.getLogger(__name__)

COLL = "portfolio_corr"
WINDOW = 60           # 用最近 60 个交易日算相关
WARN_AVG = 0.85       # 平均两两相关超过它提示分散不足


def update_real() -> dict:
    """重算实盘持仓相关性并落库。"""
    try:
        from backend.mysql_db import get_holdings
        holdings = get_holdings() or []
    except Exception as e:
        logger.warning("读持仓失败，跳过相关性: %s", e)
        return {"available": False}

    codes = [str(h.get("stock_code") or "").zfill(6)
             for h in holdings if h.get("stock_code")]
    result = _compute(codes)
    if result.get("available"):
        try:
            from backend.db import get_db
            db = get_db()
            if db is not None:
                db[COLL].replace_one({"_id": "latest"}, result, upsert=True)
        except Exception as e:
            logger.warning("相关性落库失败: %s", e)
    return result


def _compute(codes: list[str]) -> dict:
    import pandas as pd
    from backend.engine import bar_store

    if len(codes) < 2:
        return {"available": False, "reason": "持仓不足两只"}
    series: dict[str, pd.Series] = {}
    for c in codes:
        try:
            df = bar_store.load_bars(c)
            if df is None or len(df) < 21:
                continue
            df = df.copy()
            df["date"] = df["date"].astype(str)
            s = (df.set_index("date")["close"].astype(float)
                   .pct_change().dropna().tail(WINDOW))
            if len(s) >= 20:
                series[c] = s
        except Exception:
            continue
    if len(series) < 2:
        return {"available": False, "reason": "K线数据不足"}
    m = pd.DataFrame(series).dropna()
    if m.shape[1] < 2 or len(m) < 10:
        return {"available": False, "reason": "各持仓K线交集太少"}
    corr = m.corr()
    # 平均两两相关 = 上三角均值（不含对角）
    vals = [corr.iloc[i, j] for i in range(corr.shape[0])
            for j in range(i + 1, corr.shape[1])]
    avg = float(sum(vals) / len(vals))
    return {
        "available": True,
        "computed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "codes": list(m.columns),
        "days": len(m),
        "avg_pairwise_corr": round(avg, 3),
        "warning": avg > WARN_AVG,
        "matrix": {c: {k: round(float(v), 3) for k, v in row.items()}
                   for c, row in corr.round(3).to_dict(orient="index").items()},
    }


def latest() -> dict:
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return {"available": False}
        doc = db[COLL].find_one({"_id": "latest"}, {"_id": 0})
        return doc or {"available": False}
    except Exception as e:
        logger.warning("读相关性失败: %s", e)
        return {"available": False}
