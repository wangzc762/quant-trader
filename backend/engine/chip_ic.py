"""筹码分布因子的 IC 检验 —— 只度量，不投票。

为什么先测再用
────────────
现有八个因子做过一次 IC 分析，结果是只有两个有正向预测力，Aroon 甚至是
反向的。在这个基础上再往投票里塞新因子而不先验证，等于继续往一个已经
被稀释的信号里掺水。所以筹码数据从一开始就只落库不投票。

候选因子（都来自 cyq_perf 的原始字段）
──────────────────────────────────
  winner_rate   获利盘比例。高获利盘意味着抛压重（反向）还是走势强（正向），
                这正是要测的东西，不该先验假设
  price_pos     收盘价在筹码分布中的位置 (close - cost_5) / (cost_95 - cost_5)
  premium       收盘价相对平均成本的溢价 (close - weight_avg) / weight_avg
  concentration 筹码集中度 (cost_85 - cost_15) / cost_50，越小越集中

数据现状
───────
cyq_perf 曾只有第三方中转提供，官方无此权限。2026-08-03 两个中转 token
同时失效，该库停在 2026-07-30；此后筹码改由本地 K 线自算（chip_ingest）。
这里的结论只用于回答「筹码因子值不值得投票」，不是一个能立刻上线的因子。
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

FORWARD_DAYS = 5
MIN_PER_DAY = 8          # 单日横截面至少这么多标的，否则那天的 IC 是噪音
MIN_DAYS = 15            # 至少这么多天，否则 ICIR 没有意义


def _factors(row: dict, close: float) -> dict[str, float]:
    """从一行筹码数据 + 当日收盘价算出候选因子值。"""
    def g(k):
        v = row.get(k)
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    wr, c5, c15, c50, c85, c95 = (g("winner_rate"), g("cost_5pct"),
                                  g("cost_15pct"), g("cost_50pct"),
                                  g("cost_85pct"), g("cost_95pct"))
    wa = g("weight_avg")
    out: dict[str, float] = {}
    if wr is not None:
        out["winner_rate"] = wr
    if c5 is not None and c95 is not None and c95 > c5 and close:
        out["price_pos"] = (close - c5) / (c95 - c5)
    if wa and close:
        out["premium"] = (close - wa) / wa
    # 东财的筹码接口不给中位成本，退到平均成本做分母 —— 两者量纲一致，
    # 而集中度是个比值，换分母只影响绝对水平，不影响横截面排序（IC 看的是排序）。
    denom = c50 or wa
    if c15 is not None and c85 is not None and denom:
        out["concentration"] = (c85 - c15) / denom
    return out


def compute(forward_days: int = FORWARD_DAYS, step: int = 1) -> dict:
    """算各候选因子的 IC / RankIC / ICIR。"""
    from backend.db import get_db
    from backend.engine import bar_store, metrics_store
    from backend.engine.factor_ic import _mean, _spearman, _std

    db = get_db()
    if db is None:
        return {"error": "数据库不可用"}

    chip_codes = set(db[metrics_store.COLL].distinct("code", {"kind": "chip"}))
    bar_codes = set(db[bar_store.COLL].distinct("code"))
    universe = sorted(chip_codes & bar_codes)
    if len(universe) < MIN_PER_DAY:
        return {"error": f"可用标的只有 {len(universe)} 只，不足以算横截面 IC",
                "筹码标的": len(chip_codes), "K线标的": len(bar_codes)}

    # 价格序列：一次性读出来，按标的建索引
    px: dict[str, dict] = {}
    for code in universe:
        df = bar_store.load_bars(code)
        if df is None or not len(df):
            continue
        dates = df["date"].astype(str).tolist()
        px[code] = {"dates": dates,
                    "close": dict(zip(dates, [float(c) for c in df["close"]]))}

    rows = list(db[metrics_store.COLL].find({"kind": "chip",
                                             "code": {"$in": universe}}))
    by_date: dict[str, list] = {}
    for r in rows:
        by_date.setdefault(r["date"], []).append(r)

    names = ("winner_rate", "price_pos", "premium", "concentration")
    daily: dict[str, list[float]] = {n: [] for n in names}
    daily_rank: dict[str, list[float]] = {n: [] for n in names}
    used_days = 0

    for i, date in enumerate(sorted(by_date)):
        if i % step:
            continue
        vals: dict[str, list] = {n: [] for n in names}
        rets: dict[str, list] = {n: [] for n in names}
        for r in by_date[date]:
            code = r["code"]
            p = px.get(code)
            if not p or date not in p["close"]:
                continue
            fr = _fwd(p, date, forward_days)
            if fr is None:
                continue
            for n, v in _factors(r, p["close"][date]).items():
                vals[n].append(v)
                rets[n].append(fr)
        hit = False
        for n in names:
            if len(vals[n]) < MIN_PER_DAY:
                continue
            ic = _pearson_safe(vals[n], rets[n])
            ric = _spearman(vals[n], rets[n])
            if ic is not None:
                daily[n].append(ic)
            if ric is not None:
                daily_rank[n].append(ric)
            hit = True
        used_days += 1 if hit else 0

    if used_days < MIN_DAYS:
        return {"error": f"只有 {used_days} 个有效交易日，不足 {MIN_DAYS} 天，"
                         f"算出来的 ICIR 是噪音", "标的数": len(universe)}

    out = {"标的数": len(universe), "有效交易日": used_days,
           "前向天数": forward_days, "因子": {}}
    for n in names:
        ics, rics = daily[n], daily_rank[n]
        if len(ics) < MIN_DAYS:
            out["因子"][n] = {"跳过": f"只有 {len(ics)} 天"}
            continue
        m, s = _mean(ics), _std(ics)
        out["因子"][n] = {
            "IC": round(m, 4),
            "RankIC": round(_mean(rics), 4) if rics else None,
            "ICIR": round(m / s, 3) if s else None,
            "IC>0 占比": f"{sum(1 for x in ics if x > 0) / len(ics) * 100:.0f}%",
            "样本天数": len(ics),
        }
    out["结论"] = _verdict(out["因子"])
    return out


def _fwd(p: dict, date: str, n: int) -> float | None:
    dates = p["dates"]
    try:
        i = dates.index(date)
    except ValueError:
        return None
    j = i + n
    if j >= len(dates):
        return None
    p0, p1 = p["close"].get(dates[i]), p["close"].get(dates[j])
    if not p0 or p0 <= 0 or not p1:
        return None
    return (p1 - p0) / p0


def _pearson_safe(xs, ys):
    from backend.engine.factor_ic import _pearson
    try:
        return _pearson(xs, ys)
    except Exception:
        return None


def _verdict(factors: dict) -> str:
    """判断哪些因子像是真信号。

    光看 |IC| 会被少数极端值骗到 —— 实测 winner_rate 的 IC 有 +0.0466，
    可 RankIC 只有 0.0042，两者差一个数量级，说明是几个离群点撑起来的。
    所以要求 IC 与 RankIC **同号**且 |RankIC| 也达标；RankIC 用的是秩相关，
    对离群值不敏感，它才是更该信的那个。
    """
    ok, noisy = [], []
    for n, d in factors.items():
        ic, ric = d.get("IC"), d.get("RankIC")
        if not isinstance(ic, float) or not isinstance(ric, float):
            continue
        if ic * ric > 0 and abs(ric) >= 0.03:
            ok.append(f"{n}({'正' if ic > 0 else '负'}向 RankIC {ric:+.3f})")
        elif abs(ic) >= 0.03:
            noisy.append(f"{n}(IC {ic:+.3f} 但 RankIC {ric:+.3f}，不一致)")
    parts = []
    if ok:
        parts.append(f"像真信号的：{'、'.join(ok)}")
    if noisy:
        parts.append(f"疑似离群值撑起来的：{'、'.join(noisy)}")
    if not parts:
        return "没有一个因子的 IC 与 RankIC 同时达标 —— 筹码因子暂不值得投票"
    return "；".join(parts)
