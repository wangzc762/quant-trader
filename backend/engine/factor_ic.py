"""因子有效性评估：IC / RankIC / ICIR / 分层收益。

回答一个问题：8 个因子里，哪些真的有预测力，哪些是噪音。

IC（Information Coefficient）= 某日各标的的因子值 与 其未来 N 日收益 的
横截面相关性。逐日算出 IC 序列后：
  mean_ic     — 平均预测力（正=因子值高的后续涨得多）
  rank_ic     — 用排名算的 IC（Spearman），抗极值、业内更常用
  icir        — mean(IC)/std(IC)，衡量稳定性
  positive_rate — IC>0 的日期占比，衡量方向一致性

分层收益（pooled quintile）：把所有 (标的,日期) 观测按因子值排序均分 5 层，
比较各层平均未来收益。单调递增说明因子可靠。
"""
from __future__ import annotations

import logging
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

_tasks: dict[str, dict] = {}

# 因子名 → 展示顺序（与 FACTOR_CATALOG 一致），综合评分单独列出
_COMPOSITE = "综合评分"
_MIN_STOCKS_PER_DATE = 3      # 单日至少几只标的才能算横截面相关
_QUINTILES = 5
# compute_ic 采样线程数。单点是「取前向收益 + 算因子」的 IO/CPU 混合负载，
# 4 路足够把首次计算的串行等待摊开；模块级常量便于测试直接 patch。
_IC_WORKERS = 4


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = sum((x - mx) ** 2 for x in xs) ** 0.5
    dy = sum((y - my) ** 2 for y in ys) ** 0.5
    if dx == 0 or dy == 0:
        return None      # 因子值或收益全相同，相关性无定义
    return num / (dx * dy)


def _rank(vals: list[float]) -> list[float]:
    """平均秩（并列取均值），用于 Spearman。"""
    order = sorted(range(len(vals)), key=lambda i: vals[i])
    ranks = [0.0] * len(vals)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and vals[order[j + 1]] == vals[order[i]]:
            j += 1
        avg = (i + j) / 2 + 1
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def _spearman(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) < 3:
        return None
    return _pearson(_rank(xs), _rank(ys))


def _mean(v: list[float]) -> float:
    return sum(v) / len(v) if v else 0.0


def _std(v: list[float]) -> float:
    if len(v) < 2:
        return 0.0
    m = _mean(v)
    return (sum((x - m) ** 2 for x in v) / (len(v) - 1)) ** 0.5


def _build_price_map(universe: list[str]) -> dict[str, dict]:
    """symbol -> {"dates": [...], "close": {date: px}}，取自 K 线缓存。"""
    from backend.engine.qbot_strategies import _bars_cache
    out = {}
    for sym in universe:
        cached = _bars_cache.get(sym)
        if not cached or cached[0] is None:
            continue
        df = cached[0]
        if "date" not in df.columns or "close" not in df.columns:
            continue
        dates = df["date"].astype(str).tolist()
        closes = [float(c) for c in df["close"].tolist()]
        out[sym] = {"dates": dates, "close": dict(zip(dates, closes))}
    return out


def _forward_return(pm: dict, date: str, forward_days: int) -> float | None:
    """date 收盘 → date+N 个交易日收盘 的收益率。"""
    dates = pm["dates"]
    try:
        i = dates.index(date)
    except ValueError:
        return None
    j = i + forward_days
    if j >= len(dates):
        return None
    p0, p1 = pm["close"].get(dates[i]), pm["close"].get(dates[j])
    if not p0 or p0 <= 0 or not p1:
        return None
    return (p1 - p0) / p0


def evaluate_symbol(symbol: str, **kwargs) -> dict:
    """`qbot_strategies.evaluate_symbol` 的模块级入口（内部懒加载）。

    单独包一层而不是在 `compute_ic` 里 `from ... import`：函数内的局部 import
    会把名字绑成局部变量，`mock.patch("backend.engine.factor_ic.evaluate_symbol")`
    就替换不到它。真正的实现仍在调用时 import，factor_ic 模块导入时不会顺带
    把 qbot_strategies / 行情依赖一起拉起来。
    """
    from backend.engine.qbot_strategies import evaluate_symbol as _evaluate
    return _evaluate(symbol, **kwargs)


def compute_ic(universe: list[str], start_date: str, end_date: str,
               forward_days: int = 5, step: int = 2,
               progress_cb=None) -> dict:
    """核心计算。step=每隔几个交易日采样一次（相邻日因子高度相关，采样省算力）。"""
    from backend.engine.qbot_strategies import prefetch_bars

    universe = [str(c).split(".")[0].zfill(6) for c in universe]
    if progress_cb:
        progress_cb(2, "预取K线数据...")
    # 指标需要前置窗口，多拉 300 天；拉到今天避免污染共享缓存
    fetch_start = (datetime.strptime(start_date, "%Y-%m-%d") - timedelta(days=300)).strftime("%Y-%m-%d")
    fetch_end = max(end_date, datetime.now().strftime("%Y-%m-%d"))
    prefetch_bars(universe, fetch_start, fetch_end)

    price_map = _build_price_map(universe)
    if not price_map:
        return {"error": "无法获取K线数据，请检查标的代码或行情源"}

    # 交易日：取各标的日期并集，限定区间
    all_dates = set()
    for pm in price_map.values():
        all_dates.update(pm["dates"])
    dates = [d for d in sorted(all_dates) if start_date <= d <= end_date]
    dates = dates[::max(1, step)]
    if len(dates) < 5:
        return {"error": f"区间内交易日过少（{len(dates)} 天），请扩大日期范围"}

    if progress_cb:
        progress_cb(8, f"开始评估 {len(price_map)} 只标的 × {len(dates)} 个采样日...")

    # obs[factor] = [(date, factor_value, forward_return), ...]
    #
    # 采样点之间彼此独立，按 (日期, 标的) 切成任务并行跑：单点只做「取前向收益 +
    # 评分」，不在任务线程里写共享 dict（`setdefault` + `append` 不是原子操作，
    # 行序也会随线程调度漂移）。主线程按提交顺序收结果再写入，所以行序与串行版
    # 完全一致，同一份输入两次调用结果可重放。
    def _collect_point(date: str, sym: str) -> list[tuple[str, float, float]]:
        pm = price_map[sym]
        fwd = _forward_return(pm, date, forward_days)
        if fwd is None:
            return []              # 该标的当日无数据或未来窗口不足
        res = evaluate_symbol(sym, as_of_date=date)
        # 不可评标的的 score 是占位 0.5，记进 IC 会偏置综合评分；旧返回值无该键 → 按可评兼容
        if not res.get("evaluable", True):
            return []
        sigs = res.get("signals") or []
        if not sigs:
            return []              # 无信号时原逻辑也不记综合评分
        entries = []
        for s in sigs:
            name = s.get("name")
            if not name:
                continue
            entries.append((name, float(s.get("vote", 0)), fwd))
        entries.append((_COMPOSITE, float(res.get("score", 0.5)), fwd))
        return entries

    def _safe_point(date: str, sym: str) -> list[tuple[str, float, float]]:
        """单点异常只丢这一个点：某只/某天数据有问题不该拖垮整轮 IC。"""
        try:
            return _collect_point(date, sym)
        except Exception as e:
            logger.warning("IC 采样点失败，跳过 %s @ %s: %s", sym, date, e)
            return []

    obs: dict[str, list] = {}
    total = len(dates)
    with ThreadPoolExecutor(max_workers=_IC_WORKERS) as pool:
        # 先全部提交再按序收结果：主线程等第 1 天时，后面几天已经在算了。
        pending = [
            [(sym, pool.submit(_safe_point, date, sym)) for sym in price_map]
            for date in dates
        ]
        for idx, (date, day_futs) in enumerate(zip(dates, pending)):
            for _sym, fut in day_futs:
                for name, value, fwd in fut.result():
                    obs.setdefault(name, []).append((date, value, fwd))
            if progress_cb and ((idx + 1) % max(1, total // 12) == 0 or idx == total - 1):
                progress_cb(8 + int(84 * (idx + 1) / total),
                            f"评估进度 {idx+1}/{total}（{date}）")

    if not obs:
        return {"error": "未采集到有效样本，可能是K线不足或区间过早"}

    if progress_cb:
        progress_cb(94, "计算 IC 指标...")

    factors = []
    for name, rows in obs.items():
        # ── 横截面 IC：按日期分组 ──────────────────────────
        by_date: dict[str, list] = {}
        for d, v, f in rows:
            by_date.setdefault(d, []).append((v, f))
        ics, rics = [], []
        for d, pairs in by_date.items():
            if len(pairs) < _MIN_STOCKS_PER_DATE:
                continue
            xs = [p[0] for p in pairs]
            ys = [p[1] for p in pairs]
            ic = _pearson(xs, ys)
            ric = _spearman(xs, ys)
            if ic is not None:
                ics.append(ic)
            if ric is not None:
                rics.append(ric)

        mean_ic = _mean(ics)
        std_ic = _std(ics)
        mean_ric = _mean(rics)
        icir = (mean_ic / std_ic) if std_ic > 0 else 0.0
        pos_rate = (sum(1 for x in ics if x > 0) / len(ics) * 100) if ics else 0.0

        # ── 分层收益（pooled，小样本更稳）──────────────────
        quintiles = []
        pooled = sorted(rows, key=lambda r: r[1])
        if len(pooled) >= _QUINTILES * 3:
            size = len(pooled) // _QUINTILES
            for q in range(_QUINTILES):
                lo = q * size
                hi = (q + 1) * size if q < _QUINTILES - 1 else len(pooled)
                seg = pooled[lo:hi]
                quintiles.append({
                    "q": q + 1,
                    "avg_return": round(_mean([r[2] for r in seg]) * 100, 3),
                    "n": len(seg),
                })
        spread = (round(quintiles[-1]["avg_return"] - quintiles[0]["avg_return"], 3)
                  if len(quintiles) == _QUINTILES else None)

        factors.append({
            "name": name,
            "mean_ic": round(mean_ic, 4),
            "rank_ic": round(mean_ric, 4),
            "icir": round(icir, 3),
            "positive_rate": round(pos_rate, 1),
            "n_dates": len(ics),
            "n_obs": len(rows),
            "quintiles": quintiles,
            "spread": spread,
            "direction": _direction(mean_ric or mean_ic),
            "grade": _grade(mean_ric or mean_ic, icir),
            "suggest_weight": _suggest_weight(mean_ric or mean_ic),
        })

    # 综合评分排最后，其余按 |RankIC| 降序
    factors.sort(key=lambda f: (f["name"] == _COMPOSITE, -abs(f["rank_ic"])))

    n_stocks = len(price_map)
    warnings = []
    if n_stocks < 8:
        warnings.append(f"标的池仅 {n_stocks} 只，横截面 IC 噪音较大，建议 15 只以上以获得可靠结论")
    if len(dates) < 20:
        warnings.append(f"采样日仅 {len(dates)} 个，建议区间放宽到 6 个月以上")
    # 有哪些因子完全没取到数据（如资金流接口限流、ETF无该数据）
    try:
        from backend.engine.factor_composer import FACTOR_CATALOG
        got = {f["name"] for f in factors}
        missing = [f["name"] for f in FACTOR_CATALOG if f["name"] not in got]
        if missing:
            warnings.append(
                f"以下因子本次未取到数据、未参与评估：{'、'.join(missing)}"
                f"（可能是数据源限流或该类标的无此数据，稍后重跑即可）")
    except Exception:
        pass

    if progress_cb:
        progress_cb(100, "完成")
    return {
        "factors": factors,
        "meta": {
            "universe_size": n_stocks,
            "start_date": start_date, "end_date": end_date,
            "forward_days": forward_days, "step": step,
            "sample_dates": len(dates),
            "min_stocks_per_date": _MIN_STOCKS_PER_DATE,
        },
        "warnings": warnings,
    }


def _direction(ic: float) -> str:
    """因子方向：正向=因子值高后续涨得多；反向=因子值高反而跌（反指）。"""
    if abs(ic) < 0.02:
        return "无方向"
    return "正向" if ic > 0 else "反向"


def _grade(ic: float, icir: float) -> str:
    """按业内经验阈值给因子定性评级（日频 A 股）。

    反向因子单独标注：它有预测力，但当前投票体系里方向是反的，
    直接加权会起负作用。
    """
    a = abs(ic)
    if a < 0.02:
        return "噪音"
    if ic < 0:
        return "反向(反指)" if a >= 0.03 else "偏反向"
    if a >= 0.05 and abs(icir) >= 0.3:
        return "强"
    if a >= 0.05:
        return "有效"
    if a >= 0.03:
        return "弱有效"
    return "偏弱"


def _suggest_weight(ic: float) -> float:
    """按 IC 映射到权重，供『按IC设权重』一键应用。

    正向因子给正权重（IC/0.05 映射到 0.3~2.0）。负 IC 是反向指标 ——
    投票体系支持负权重（投票取反，见 factor_composer.compose_score），
    所以反指给**负权重**而不是关闭：|IC| 同比例映射后取负号。
    只有 |IC| < 0.02 的噪音才建议 0（关闭）。
    """
    a = abs(ic)
    if a < 0.02:
        return 0.0
    w = min(2.0, round(a / 0.05, 1))
    w = max(0.3, w)
    return w if ic > 0 else -w


# ── 后台任务封装 ──────────────────────────────────────────

def run_ic_task(config: dict) -> str:
    task_id = uuid.uuid4().hex[:12]
    _tasks[task_id] = {"status": "running",
                       "progress": {"pct": 0, "message": "初始化..."},
                       "result": None, "config": config,
                       "created_at": datetime.now().isoformat()}

    def _worker():
        t = _tasks[task_id]
        def cb(pct, msg):
            t["progress"] = {"pct": pct, "message": msg}
            logger.info("[IC %s] %d%% %s", task_id[:6], pct, msg)
        try:
            res = compute_ic(
                universe=config["universe"],
                start_date=config["start_date"], end_date=config["end_date"],
                forward_days=config.get("forward_days", 5),
                step=config.get("step", 2),
                progress_cb=cb,
            )
            if res.get("error"):
                t["status"] = "error"
                t["result"] = res
            else:
                t["status"] = "done"
                t["result"] = res
                _save_result(task_id, config, res)
        except Exception as e:
            logger.error("IC 任务 %s 失败: %s", task_id, e, exc_info=True)
            t["status"] = "error"
            t["result"] = {"error": str(e)}

    threading.Thread(target=_worker, daemon=True).start()
    return task_id


def get_ic_task(task_id: str) -> dict | None:
    return _tasks.get(task_id)


def _save_result(task_id: str, config: dict, result: dict):
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return
        db["factor_ic_results"].insert_one({
            "task_id": task_id, "config": config,
            "factors": result.get("factors"), "meta": result.get("meta"),
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        })
    except Exception as e:
        logger.error("保存 IC 结果失败: %s", e)


def get_latest_ic() -> dict | None:
    """最近一次 IC 分析结果（页面进入时回显）。"""
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return None
        doc = db["factor_ic_results"].find_one({}, sort=[("created_at", -1)])
        if doc:
            doc.pop("_id", None)
        return doc
    except Exception:
        return None
