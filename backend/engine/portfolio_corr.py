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
    """重算实盘持仓相关性并落库。

    **失败要自报**：读持仓失败、落库失败都返回 ``ok=False``，否则调度层的
    ``_stage`` 只看到「函数跑完了」，把一次什么都没算出来的运行记成 succeeded
    （相关性页面继续显示上一次的旧值，没人知道它没更新）。
    """
    try:
        from backend.mysql_db import get_holdings
        holdings = get_holdings() or []
    except Exception as e:
        logger.warning("读持仓失败，跳过相关性: %s", e)
        return {"available": False, "ok": False,
                "error": f"读持仓失败，相关性没有更新: {str(e)[:180]}"}

    codes = [str(h.get("stock_code") or "").zfill(6)
             for h in holdings if h.get("stock_code")]
    result = _compute(codes)
    if result.get("available"):
        try:
            from backend.db import get_db
            db = get_db()
            if db is None:
                raise RuntimeError("MongoDB 不可用")
            db[COLL].replace_one({"_id": "latest"}, result, upsert=True)
        except Exception as e:
            logger.warning("相关性落库失败: %s", e)
            result["ok"] = False
            result["error"] = (f"相关性算出来了但落库失败，页面仍显示旧值: "
                               f"{str(e)[:180]}")
    return result


def _compute(codes: list[str]) -> dict:
    import pandas as pd
    from backend.engine import bar_store

    if len(codes) < 2:
        return {"available": False, "reason": "持仓不足两只"}
    series: dict[str, pd.Series] = {}
    read_errors: list[str] = []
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
        except Exception as e:
            read_errors.append(f"{c}: {str(e)[:60]}")
            continue
    if len(series) < 2:
        out = {"available": False, "reason": "K线数据不足"}
        # 全都读不出来 ≠ 数据本来就不够：前者是故障，必须让台账看见
        if read_errors and len(read_errors) >= len(codes):
            out["ok"] = False
            out["error"] = f"全部持仓的K线都读不出来：{read_errors[0]}"
        return out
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
