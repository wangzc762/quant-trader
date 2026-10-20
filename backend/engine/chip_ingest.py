"""筹码分布：用本地 K 线自己算，不依赖任何外部筹码接口。

来龙去脉
────────
原来走第三方中转的 cyq_perf，2026-08-03 两家 token 同时失效，库存停更。
找免费替代时发现 akshare 的 stock_cyq_em —— 但拆开一看，它根本不是在调
东财的「筹码接口」：它拉的是**普通 K 线**，然后用一段内嵌 JS（CYQCalculator）
在本地算。

也就是说筹码不是外部数据，是 K 线的派生量。而 K 线我们自己就有一库，
还有四源兜底，比 akshare 那个不带 User-Agent 的裸 requests.get 健壮得多
（实测它被东财直接拒连，而同一台机器上其他东财接口全通）。

所以这里直接复用 akshare 装好的那段 JS，喂我们自己的 K 线：
  - 零网络请求，不受任何限流影响
  - 历史深度由本地 K线库决定，不是接口给的 90 天
  - 算法与 akshare 完全一致（用的就是它的代码），结果可比

换手率是必需的
────────────
JS 里 turnoverRate = min(1, hsl/100 || 0)：**hsl 缺失会退成 0**，意味着
老筹码永不衰减，算出来的分布全是错的，而且不会报错。K线库没有这个字段，
从 metrics_store 的 basic（Tushare daily_basic）取。覆盖率不足就跳过该标的
并如实报出来，不拿半截数据凑。
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

WINDOW = 120              # 与 akshare 一致：筹码只看最近 120 根
MIN_BARS = 60             # 少于这么多根算出来没意义
MIN_HSL_COVER = 0.9       # 换手率覆盖率下限
_js = None


def _calculator():
    """拿 akshare 里那段 CYQCalculator。

    不把 6KB 的 JS 抄进本仓库：那是别人的代码，抄过来既要维护又会和上游
    脱节。直接从装好的包里取，akshare 更新算法我们跟着更新。
    """
    global _js
    if _js is not None:
        return _js
    import inspect
    import akshare as ak
    try:
        from py_mini_racer import py_mini_racer
    except ImportError:
        # 新版包把 MiniRacer 直接挂在 py_mini_racer 顶层；老版才有同名子模块
        import py_mini_racer

    src = inspect.getsource(ak.stock_cyq_em)
    i = src.find('html_str = """')
    j = src.find('"""', i + 14)
    if i < 0 or j < 0:
        raise RuntimeError("akshare 的 CYQCalculator 源码结构变了，取不到 JS")
    ctx = py_mini_racer.MiniRacer()
    ctx.eval(src[i + 14:j])
    _js = ctx
    return _js


def _turnover_map(code: str) -> dict[str, float]:
    """date -> 换手率(%)。来自 Tushare daily_basic。"""
    from backend.db import get_db
    from backend.engine import metrics_store
    db = get_db()
    if db is None:
        return {}
    try:
        rows = db[metrics_store.COLL].find(
            {"kind": "basic", "code": code, "turnover_rate": {"$exists": True}},
            {"date": 1, "turnover_rate": 1})
        return {r["date"]: float(r["turnover_rate"]) for r in rows}
    except Exception as e:
        logger.debug("读换手率失败 %s: %s", code, e)
        return {}


def compute_for(code: str) -> list[dict]:
    """算一只标的的筹码序列。数据不足返回空列表。"""
    from backend.engine import bar_store

    df = bar_store.load_bars(code)
    if df is None or len(df) < MIN_BARS:
        return []
    hsl = _turnover_map(code)
    if not hsl:
        return []

    # 只取有换手率的那一段。K线库往往比换手率深得多（实测 K线 175 根、
    # 换手率 102 天），按全长算覆盖率会得到 57% 然后把每只都判成不合格 ——
    # 而那段没换手率的历史本来就用不上，不该参与判定。
    start = min(hsl)
    rows = [r for r in df.itertuples(index=False) if str(r.date)[:10] >= start]
    if len(rows) < MIN_BARS:
        return []

    recs, missing = [], 0
    for i, r in enumerate(rows):
        d = str(r.date)[:10]
        if d not in hsl:
            missing += 1
        recs.append({"date": d, "open": float(r.open), "close": float(r.close),
                     "high": float(r.high), "low": float(r.low),
                     "hsl": hsl.get(d, 0.0), "index": i})
    cover = 1 - missing / len(recs)
    if cover < MIN_HSL_COVER:
        logger.info("跳过 %s：换手率覆盖率只有 %.0f%%（%d 根K线里缺 %d 天），"
                    "算出来的筹码是错的", code, cover * 100, len(recs), missing)
        return []

    js = _calculator()
    out = []
    for i in range(len(recs)):
        if i < MIN_BARS:                      # 前置窗口不够，跳过
            continue
        try:
            m = js.call("CYQCalculator", i, recs[max(0, i - WINDOW + 1): i + 1])
        except Exception as e:
            logger.debug("筹码计算失败 %s %s: %s", code, recs[i]["date"], e)
            continue
        p70 = m["percentChips"]["70"]["priceRange"]
        p90 = m["percentChips"]["90"]["priceRange"]
        out.append({
            "code": code, "date": recs[i]["date"],
            # benefitPart 是 0~1 的比例，cyq_perf 的 winner_rate 是百分数
            "winner_rate": round(float(m["benefitPart"]) * 100, 4),
            "weight_avg": round(float(m["avgCost"]), 4),
            "cost_5pct": round(float(p90[0]), 4),
            "cost_95pct": round(float(p90[1]), 4),
            "cost_15pct": round(float(p70[0]), 4),
            "cost_85pct": round(float(p70[1]), 4),
        })
    return out


def refresh(codes: list[str] | None = None, limit: int = 0) -> dict:
    """把有 K 线和换手率的标的算一遍入库。纯本地，不发任何网络请求。"""
    from backend.engine import metrics_store
    from backend.engine.metrics_ingest import relevant_codes

    if codes is None:
        codes = sorted(relevant_codes())
    # ETF 不是股票，没有筹码分布可言
    codes = [c for c in codes if c[:2] not in ("51", "56", "58", "15", "16")]
    if limit:
        codes = codes[:limit]

    done = saved = skipped = 0
    for code in codes:
        try:
            rows = compute_for(code)
        except Exception as e:
            logger.info("筹码计算异常 %s: %s", code, str(e)[:80])
            skipped += 1
            continue
        if not rows:
            skipped += 1
            continue
        saved += metrics_store.save("chip", rows, src="本地算")
        done += 1

    out = {"标的": len(codes), "算出": done, "跳过": skipped, "入库": saved}
    logger.info("筹码汇集（本地）：%s", out)
    # 一只都没算出来却记 succeeded 是假绿：筹码输入是「K线 + 换手率」，
    # 换手率来自 metrics 的 basic 类。实测 2026-10-20 之前库里只有 11 天
    # 换手率（回填从没跑过、管理写接口默认关闭），筹码因此连续多天
    # 标的3/算出0/入库0 全绿。判据和补救办法都写进 error，别让人再猜。
    if codes and done == 0:
        sample = codes[0]
        try:
            from backend.engine import bar_store
            bars = len(bar_store.load_bars(sample) or [])
        except Exception:
            bars = 0
        try:
            hsl_days = len(_turnover_map(sample))
        except Exception:
            hsl_days = 0
        out["ok"] = False
        out["sample"] = sample
        out["bars"] = bars
        out["hsl_days"] = hsl_days
        out["error"] = (
            f"{len(codes)} 只标的全部算不出筹码：换手率历史 {hsl_days} 天、"
            f"K线 {bars} 根（需要 ≥{MIN_BARS} 根且换手率覆盖 ≥{int(MIN_HSL_COVER * 100)}%）。"
            f"换手率来自 metrics basic 类，先回填："
            f"metrics_ingest.backfill(days=180, kinds=['basic'])"
        )
        logger.warning("筹码汇集无结果：%s", out["error"])
    elif codes:
        out["ok"] = True
    return out
