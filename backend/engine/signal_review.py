"""信号复盘：每条 AI 信号 N 日后的实际表现。

因子 IC 衡量「因子值」的预测力，这里衡量「最终给出的信号」准不准：
买入信号后涨了没、卖出信号后跌了没。这是评判整套「选股→分析→风控」
链路的终极指标 —— 数据全部来自本地（信号表 + K线库），零外部依赖。

统计口径
────────
- 只统计 AI 分析信号（止盈/止损是机械规则、「分析异常」是报错占位，都不算）
- 信号产生于盘前/盘中，基准价取信号日（含）最近一根已收盘 K 线
- 买入命中 = N 个交易日后收盘 > 基准收盘；卖出命中 = N 日后收盘 < 基准收盘
- 持有不判命中，只记平均收益（持有对不对没有统一基准，不硬凑命中率）
- 结果落 Mongo signal_review（只留最新一份），盘后任务每天重算
"""
from __future__ import annotations

import logging
from datetime import datetime

logger = logging.getLogger(__name__)

COLL = "signal_review"
FORWARD_DAYS = 5           # 默认看 5 个交易日（一周）
LOOKBACK_LIMIT = 600       # 最多复盘最近多少条信号
CONF_BUCKETS = [(0.75, "高置信 ≥0.75"), (0.65, "中置信 0.65~0.75"),
                (0.0, "低置信 <0.65")]


def _is_analysis_signal(sig: dict) -> bool:
    try:
        from backend.engine.signal_history import _is_analysis
        return _is_analysis(str(sig.get("reasoning") or ""))
    except Exception:
        return True


def _forward_from_bars(df, signal_date: str, n: int):
    """返回 (基准收盘, N 交易日后收盘, 收益%)；K线不足返回 None。"""
    if df is None or len(df) == 0 or "date" not in df.columns:
        return None
    dates = df["date"].astype(str)
    # 信号日的最近一根已收盘 K 线
    idx = dates[dates <= signal_date].size - 1
    if idx < 0:
        # 信号日早于库里最早的 K 线 —— 取第一根做基准，往前推收益
        idx = 0
    j = idx + n
    if j >= len(df):
        return None
    base = float(df.iloc[idx]["close"])
    fwd = float(df.iloc[j]["close"])
    if base <= 0:
        return None
    return base, fwd, round((fwd / base - 1) * 100, 2)


def _hit(action: str, ret_pct: float) -> bool | None:
    """买入看涨、卖出看跌，持有不判命中。"""
    if action == "买入":
        return ret_pct > 0
    if action == "卖出":
        return ret_pct < 0
    return None


def _bucket(conf: float) -> str:
    for floor, label in CONF_BUCKETS:
        if conf >= floor:
            return label
    return CONF_BUCKETS[-1][1]


def review(days: int = FORWARD_DAYS, limit: int = LOOKBACK_LIMIT,
           save: bool = True) -> dict:
    """复盘最近 limit 条信号，返回统计并落库。"""
    from backend import storage
    from backend.engine import bar_store

    rows = storage.list_signals(limit=limit)
    analyzed = [r for r in rows if _is_analysis_signal(r)]
    if not analyzed:
        return {"available": False, "reason": "没有可复盘的分析信号"}

    bars_cache: dict[str, object] = {}

    def bars(code: str):
        if code not in bars_cache:
            try:
                bars_cache[code] = bar_store.load_bars(code)
            except Exception as e:
                logger.debug("读 %s K线失败: %s", code, e)
                bars_cache[code] = None
        return bars_cache[code]

    hits, misses, skipped = [], [], 0
    by_action: dict[str, dict] = {}      # 动作 → 汇总
    by_bucket: dict[str, dict] = {}      # 置信度档 → 汇总
    recent_5d: list[dict] = []           # 最近 20 条的明细（前端展示）

    for r in analyzed:
        code = str(r.get("stock_code") or "").zfill(6)
        if not code.isdigit():
            continue
        action = str(r.get("action") or "")
        if action not in ("买入", "卖出", "持有"):
            continue
        day = str(r.get("created_at") or "")[:10]
        try:
            conf = float(r.get("confidence") or 0)
        except (TypeError, ValueError):
            conf = 0.0
        got = _forward_from_bars(bars(code), day, days)
        if got is None:
            skipped += 1
            continue
        base, fwd, ret = got
        is_hit = _hit(action, ret)
        rec = {
            "code": code, "action": action, "confidence": conf,
            "date": day, "ret_pct": ret, "hit": is_hit,
            "reasoning": str(r.get("reasoning") or "")[:60],
        }
        if is_hit is True:
            hits.append(rec)
        elif is_hit is False:
            misses.append(rec)
        for agg in (by_action.setdefault(action, {"n": 0, "hits": 0, "ret_sum": 0.0}),
                    by_bucket.setdefault(_bucket(conf), {"n": 0, "hits": 0, "ret_sum": 0.0})):
            agg["n"] += 1
            agg["hits"] += 1 if is_hit else 0
            agg["ret_sum"] += ret
        if len(recent_5d) < 20:
            recent_5d.append(rec)

    def summarize(agg: dict) -> dict:
        n = agg["n"]
        return {
            "n": n,
            "hit_rate": round(agg["hits"] / n, 3) if n else None,
            "avg_ret_pct": round(agg["ret_sum"] / n, 2) if n else None,
        }

    total = len(hits) + len(misses)
    result = {
        "available": True,
        "days": days,
        "computed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "analyzed": len(analyzed),
        "scored": total,
        "skipped": skipped,
        "overall": {
            "hit_rate": round(len(hits) / total, 3) if total else None,
            "avg_ret_pct": round(sum(r["ret_pct"] for r in hits + misses) / total, 2)
                           if total else None,
            "buy": summarize(by_action.get("买入", {"n": 0, "hits": 0, "ret_sum": 0.0})),
            "sell": summarize(by_action.get("卖出", {"n": 0, "hits": 0, "ret_sum": 0.0})),
            "hold": summarize(by_action.get("持有", {"n": 0, "hits": 0, "ret_sum": 0.0})),
        },
        "by_confidence": {label: summarize(by_bucket[label])
                         for _, label in CONF_BUCKETS if label in by_bucket},
        "recent": recent_5d,
    }

    if save:
        try:
            from backend.db import get_db
            db = get_db()
            if db is not None:
                db[COLL].replace_one({"_id": "latest"}, result, upsert=True)
        except Exception as e:
            logger.warning("信号复盘落库失败: %s", e)

    o = result["overall"]
    logger.info("信号复盘（%d 日）：买入 %d 条命中率 %s、卖出 %d 条命中率 %s、"
                "持有 %d 条；平均收益 %s%%",
                days,
                o["buy"]["n"], o["buy"]["hit_rate"],
                o["sell"]["n"], o["sell"]["hit_rate"],
                o["hold"]["n"], o["avg_ret_pct"])
    return result


def latest() -> dict:
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return {"available": False}
        doc = db[COLL].find_one({"_id": "latest"}, {"_id": 0})
        return doc or {"available": False}
    except Exception as e:
        logger.warning("读信号复盘失败: %s", e)
        return {"available": False}
