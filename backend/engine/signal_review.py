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
REGIME_LABELS = {"defense": "防御日", "normal": "非防御日", "unknown": "档位未知"}


def _regime_label(key: str) -> str:
    return REGIME_LABELS.get(key, REGIME_LABELS["unknown"])


def _empty_agg() -> dict:
    return {"n": 0, "hits": 0, "ret_sum": 0.0,
            "beat": 0, "excess_sum": 0.0, "excess_n": 0}


def _is_analysis_signal(sig: dict) -> bool:
    try:
        from backend.engine.signal_history import _is_analysis
        return _is_analysis(str(sig.get("reasoning") or ""))
    except Exception:
        return True


def _forward_from_bars(df, signal_date: str, n: int):
    """返回 (基准价, N 交易日后收盘, 收益%)；K线不足返回 None。

    基准用**信号日开盘价**：盘前信号在开盘前后就该成交，用当日收盘当基准
    等于把信号当天那一段涨跌整个丢掉（盘前看多、当天就涨的信号会被记成
    「没赚到」）。开盘价缺失时退回最近一根 ≤ 信号日的收盘，保持旧行为。
    """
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
    base = None
    if dates.iloc[idx] == signal_date and "open" in df.columns:
        try:
            base = float(df.iloc[idx]["open"])
        except (TypeError, ValueError):
            base = None
    if not base or base <= 0:
        base = float(df.iloc[idx]["close"])
    fwd = float(df.iloc[j]["close"])
    if base <= 0:
        return None
    return base, fwd, round((fwd / base - 1) * 100, 2)


def _forward_gap(df, signal_date: str, n: int) -> str:
    """`_forward_from_bars` 返回 None 的原因：pending 还是 missing。

    盘后复盘跑在收盘后，最近几天发出的信号本来就没走满 N 个交易日；把它们
    和「K 线根本没有」（新股、退市、ETF 没历史）混成一个 skipped，会让
    覆盖率看起来比实际更差，也把「等几天就会自动计入」说成数据缺陷。
    """
    if df is None or len(df) == 0 or "date" not in df.columns:
        return "missing"
    dates = df["date"].astype(str)
    after = int((dates > signal_date).sum())
    return "pending" if after < n else "missing"


def _regime_map(df):
    """沪深300 每根的「大盘档位」：收盘同时低于 MA20/MA60 记为防御日。

    返回 (dates, flags)。用信号日当天及之前的数据算，不偷看未来。
    """
    if df is None or len(df) == 0 or "date" not in df.columns:
        return [], []
    dates = [str(x)[:10] for x in df["date"].tolist()]
    closes = []
    for v in df["close"].tolist():
        try:
            closes.append(float(v))
        except (TypeError, ValueError):
            closes.append(None)
    flags = []
    for i, c in enumerate(closes):
        if c is None or i < 19:
            flags.append(None)
            continue
        ma20 = sum(closes[i - 19:i + 1]) / 20
        if i < 59:
            flags.append(c < ma20)
            continue
        ma60 = sum(closes[i - 59:i + 1]) / 60
        flags.append(c < ma20 and c < ma60)
    return dates, flags


def _regime_at(dates, flags, day: str) -> str:
    """信号日所处档位；该日及之前没有可用 K 线时返回 unknown。"""
    best = "unknown"
    for d, f in zip(dates, flags):
        if d > day:
            break
        if f is not None:
            best = "defense" if f else "normal"
    return best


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


_TYPE_LABELS = {
    "stock": "个股",
    "etf_broad": "宽基ETF",
    "etf_strategy": "策略ETF",
    "etf_sector": "行业ETF",
    "bond_convert": "可转债",
}


def _type_label(raw) -> str:
    """标的类型 → 复盘用的分桶名。

    历史行可能没有 instrument_type（该列 2026-10-26 才落库），退回到
    candidate_type —— 选股候选那一路本来就是带类型的，能救回大部分旧记录。
    两条都没有才归「类型未知」，不能悄悄混进个股桶。
    """
    key = str(raw or "").strip().lower()
    if not key:
        return "类型未知"
    return _TYPE_LABELS.get(key, key)


_EXEC_LABELS = ("filled", "rejected", "not_executed", "blocked")

# 风控拦截的理由归一：台账里的原文很长（「大盘防御：沪深300 收盘 4105 同时
# 跌破 MA20(4296) 与 MA60(4497)…」），按关键字聚成几类才看得出拦得对不对。
_BLOCK_REASONS = (
    ("大盘防御", "大盘防御档"),
    ("亏损超限", "单日亏损超限"),
    ("可卖", "T+1 可卖为 0"),
    ("未持有", "未持有"),
    ("置信度", "置信度低于阈值"),
    ("仓位", "资金/仓位不足"),
    ("集中", "集中度超限"),
    ("持仓", "已有持仓"),
    ("涨跌停", "涨跌停"),
)


def _block_reason_label(reason: str) -> str:
    text = str(reason or "")
    for key, label in _BLOCK_REASONS:
        if key in text:
            return label
    return "其他"


def _block_correct(action: str, ret_pct: float) -> bool | None:
    """风控拦截判得对不对。

    买入被拦：之后跌了才算拦对（避免亏损），涨了是错过；
    卖出被拦：之后涨了才算拦对（没卖飞），跌了是少赚了止损。
    """
    if action == "买入":
        return ret_pct < 0
    if action == "卖出":
        return ret_pct > 0
    return None


def _exec_label(raw, row: dict | None = None) -> str:
    """成交状态归一：filled / rejected / not_executed / blocked / unknown。

    unknown 是历史遗留（台账一开始没有 exec_status 列），不能当成「没成交」，
    也不能当成「成交了」。被风控拦下的信号从来没打算下单，单独记 blocked，
    不然全算进「无法判断是否成交」会把统计搅浑。
    """
    v = str(raw or "").strip().lower()
    if v in _EXEC_LABELS:
        return v
    if row is not None:
        if str(row.get("decision_stage") or "") == "blocked" or \
           "风控拦截" in str(row.get("decision_status") or ""):
            return "blocked"
    return "unknown"


def _pct(v) -> str:
    return f"{v * 100:.1f}%" if isinstance(v, (int, float)) else "—"


def _lesson_lines(result: dict) -> list[dict]:
    """把复盘数字翻成几句人话。

    复盘卡上分块一多，读者各看各的、很难自己下结论；这里只保留「下一步该看
    什么」的判断，按重要性排序、最多 5 条。tone 交给前端配色：ok/warn/info。
    """
    out: list[dict] = []
    overall = result.get("overall") or {}
    buy = overall.get("buy") or {}
    sell = overall.get("sell") or {}
    hold = overall.get("hold") or {}
    analyzed = result.get("analyzed") or 0
    skipped = result.get("skipped") or 0
    pending = result.get("pending") or 0
    missing = result.get("missing")
    if missing is None:                  # 旧快照没有拆分，按整体 skipped 处理
        missing = skipped

    if analyzed and (pending + missing) >= 3:
        covered = max(analyzed - pending - missing, 0)
        if missing >= 3:
            out.append({"tone": "warn", "text": (
                f"{missing} 条信号缺 K 线（新股/退市/无历史），"
                f"统计只覆盖 {covered} 条，结论要打折看")})
        elif pending:
            n_days = result.get("days") or 5
            out.append({"tone": "info", "text": (
                f"{pending} 条信号还没走满 {n_days} 个交易日（最近几天发的），"
                f"走满后自动计入；当前覆盖 {covered} 条")})

    blocked = result.get("blocked") or {}
    if blocked.get("n"):
        ba = blocked.get("by_action") or {}
        parts = []
        b = ba.get("买入") or {}
        if b.get("n"):
            seg = f"买入被拦 {b['n']} 条、拦对 {_pct(b.get('correct_rate'))}"
            if blocked.get("avoided_loss_pct") is not None:
                seg += f"、躲过下跌 {abs(blocked['avoided_loss_pct']):.1f}%"
            if blocked.get("missed_upside_pct") is not None:
                seg += f"、错过上涨 {blocked['missed_upside_pct']:.1f}%"
            parts.append(seg)
        s = ba.get("卖出") or {}
        if s.get("n"):
            parts.append(f"卖出被拦 {s['n']} 条、拦对 {_pct(s.get('correct_rate'))}")
        rate = blocked.get("correct_rate")
        out.append({
            "tone": "warn" if (isinstance(rate, (int, float)) and rate < 0.5) else "info",
            "text": f"风控共拦下 {blocked['n']} 条" + ("：" + "；".join(parts) if parts else ""),
        })

    n_buy = buy.get("n") or 0
    if n_buy:
        hr, ar = buy.get("hit_rate"), buy.get("avg_ret_pct")
        if n_buy >= 3 and isinstance(hr, (int, float)) and hr < 0.5:
            out.append({"tone": "warn", "text": (
                f"买入信号 {n_buy} 条只 {_pct(hr)} 方向对、平均 {ar:+.1f}%，"
                f"选股在这一段还没显出边际")})
        elif isinstance(hr, (int, float)):
            out.append({"tone": "ok" if (hr >= 0.5 and (ar or 0) > 0) else "info", "text": (
                f"买入信号 {n_buy} 条，5 日命中 {_pct(hr)}、平均 {ar:+.1f}%")})

    n_sell = sell.get("n") or 0
    if n_sell and isinstance(sell.get("hit_rate"), (int, float)) \
            and isinstance(sell.get("avg_ret_pct"), (int, float)):
        ar = sell["avg_ret_pct"]
        # 命中率过半但平均收益为正，说明「跌的那几次跌得少、涨的那几次涨得
        # 多」——止损偏早，别用「跌得多」的措辞糊过去。
        tail = ("涨的少数把平均值拉回正数，止损偏早"
                if ar > 0 else "跌得越多说明卖得越及时")
        out.append({"tone": "info", "text": (
            f"卖出信号 {n_sell} 条，{_pct(sell['hit_rate'])} 之后确实在跌、"
            f"平均 {ar:+.1f}%（{tail}）")})

    # 按类型拆分只覆盖 instrument_type 落库之后的新信号，旧行会让「类型未知」虚高。
    unknown = (result.get("by_type") or {}).get("类型未知") or {}
    n_unknown = unknown.get("n") or 0
    if n_unknown and analyzed and n_unknown / analyzed >= 0.3:
        out.append({"tone": "warn", "text": (
            f"{n_unknown} 条历史信号没有标的类型（instrument_type 落库前），"
            f"按类型拆分暂时只代表新信号")})

    execu = result.get("execution") or {}
    if execu.get("unexecuted"):
        out.append({"tone": "info", "text": (
            f"{execu['unexecuted']} 条分析信号从未真实成交，命中率是纸面口径")})

    n_hold = hold.get("n") or 0
    if n_hold and isinstance(hold.get("avg_ret_pct"), (int, float)) and len(out) < 5:
        out.append({"tone": "info", "text": (
            f"持有信号 {n_hold} 条，5 日平均 {hold['avg_ret_pct']:+.1f}%"
            f"（没下单，只反映「拿着不动」这一侧）")})

    return out[:5]


def review(days: int = FORWARD_DAYS, limit: int = LOOKBACK_LIMIT,
           save: bool = True) -> dict:
    """复盘最近 limit 条信号，返回统计并落库。"""
    from backend import storage
    from backend.engine import bar_store

    # 先对一遍「实盘建议到底有没有成交」：只有等 MySQL 流水落库后才知道，
    # 而复盘本身又按 exec_status 分桶，所以必须在读信号之前做。
    sync_stats = {}
    try:
        from backend.engine.execution_sync import sync_real_executions
        sync_stats = sync_real_executions()
    except Exception as e:
        logger.debug("执行对账失败（不影响复盘）: %s", e)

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

    # 基准：沪深300 同期收益。普涨日里「命中」没有信息量，跑赢指数才算数。
    bench_df = bars("IDX000300")
    regime_dates, regime_flags = _regime_map(bench_df)

    hits, misses, skipped = [], [], 0
    pending = 0                          # 还没走满 N 个交易日（不是数据缺陷）
    missing = 0                          # K 线缺失/太短（数据缺陷）
    hold_excluded = 0                    # 持有信号：不进置信度分档
    by_action: dict[str, dict] = {}      # 动作 → 汇总
    by_bucket: dict[str, dict] = {}      # 置信度档 → 汇总
    by_mode: dict[str, dict] = {}        # 模式 → 汇总（模拟盘与实盘口径不同）
    by_exec: dict[str, dict] = {}        # 成交状态 → 汇总（命中率是否代表真实战绩）
    by_regime: dict[str, dict] = {}      # 信号日大盘档位 → 汇总（防御日的买入到底值不值）
    by_type: dict[str, dict] = {}        # 标的类型 → 汇总（宽基 ETF 与行业 ETF 的胜率不是一回事）
    recent_5d: list[dict] = []           # 最近 20 条的明细（前端展示）
    by_block_reason: dict[str, dict] = {}   # 风控拦截理由 → 拦得对不对
    blocked_recs: list[dict] = []        # 被拦截的买入/卖出明细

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
            if _forward_gap(bars(code), day, days) == "pending":
                pending += 1
            else:
                missing += 1
            continue
        base, fwd, ret = got
        bench_ret = None
        if bench_df is not None:
            bg = _forward_from_bars(bench_df, day, days)
            bench_ret = bg[2] if bg else None
        excess = round(ret - bench_ret, 2) if bench_ret is not None else None
        is_hit = _hit(action, ret)
        # 相对基准：买入要跑赢指数、卖出后要跑输指数
        is_beat = None
        if excess is not None and action in ("买入", "卖出"):
            is_beat = excess > 0 if action == "买入" else excess < 0
        rec = {
            "code": code, "action": action, "confidence": conf,
            "date": day, "ret_pct": ret, "hit": is_hit,
            "bench_ret_pct": bench_ret, "excess_pct": excess, "beat": is_beat,
            "reasoning": str(r.get("reasoning") or "")[:60],
            "mode": str(r.get("mode") or "unknown"),
            "exec_status": _exec_label(r.get("exec_status"), r),
            # 标的类型：防御档「只放行宽基 ETF」这条规则的对错，只能靠
            # 「宽基 ETF 的实际命中率」来判，不分类型就永远看不到。
            "instrument_type": (r.get("instrument_type") or r.get("candidate_type")),
            "type_label": _type_label(r.get("instrument_type")
                                      or r.get("candidate_type")),
        }
        # 风控拦截复盘：被拦下的买入/卖出，事后看是「拦对了」还是「错过」。
        # 这些条目在台账里 passed_risk=0、decision_status=「风控拦截」，过去
        # 只混在买入/卖出的命中率里（按「假设成交」算），看不出风控本身的价值：
        # 大盘防御连续拦截时，真正要判断的是「不买到底躲过了多少跌幅」。
        status_text = str(r.get("decision_status") or "")
        reason_text = str(r.get("reject_reason") or "")
        is_blocked = ("风控拦截" in status_text
                      or (str(r.get("passed_risk") or "") == "0" and reason_text
                          and "分析失败" not in status_text))
        if is_blocked and action in ("买入", "卖出"):
            br_label = _block_reason_label(reason_text)
            bcorrect = _block_correct(action, ret)
            bagg = by_block_reason.setdefault(
                br_label, {"n": 0, "correct": 0, "ret_sum": 0.0})
            bagg["n"] += 1
            bagg["ret_sum"] += ret
            bagg["correct"] += 1 if bcorrect else 0
            blocked_recs.append({
                "code": code, "action": action, "date": day,
                "ret_pct": ret, "correct": bcorrect, "reason": br_label,
                "type_label": rec["type_label"],
                "detail": reason_text[:80],
            })

        m = by_mode.setdefault(rec["mode"], {"n": 0, "scored": 0, "hits": 0})
        m["n"] += 1
        if is_hit is not None:
            m["scored"] += 1
            m["hits"] += 1 if is_hit else 0
            e = by_exec.setdefault(rec["exec_status"], {"scored": 0, "hits": 0})
            e["scored"] += 1
            e["hits"] += 1 if is_hit else 0
        if is_hit is True:
            hits.append(rec)
        elif is_hit is False:
            misses.append(rec)
        by_action.setdefault(action, _empty_agg())
        aggs = [by_action[action]]
        # 置信度分档只统计判过命中的动作（买入/卖出）。持有不判命中，
        # 把它塞进分档会让「低置信」一栏被持有信号灌满：命中率恒为 0、
        # 平均收益只是大盘漂移，看起来像「低置信反而更准」。
        if is_hit is not None:
            aggs.append(by_bucket.setdefault(_bucket(conf), _empty_agg()))
            aggs.append(by_regime.setdefault(
                _regime_label(_regime_at(regime_dates, regime_flags, day)),
                _empty_agg()))
            aggs.append(by_type.setdefault(rec["type_label"], _empty_agg()))
        else:
            hold_excluded += 1
        for agg in aggs:
            agg["n"] += 1
            agg["hits"] += 1 if is_hit else 0
            agg["ret_sum"] += ret
            if is_beat is not None:
                agg["beat"] += 1 if is_beat else 0
                agg["excess_sum"] += excess
                agg["excess_n"] += 1
        if len(recent_5d) < 20:
            recent_5d.append(rec)

    def summarize(agg: dict) -> dict:
        n = agg["n"]
        ne = agg.get("excess_n", 0)
        return {
            "n": n,
            "hit_rate": round(agg["hits"] / n, 3) if n else None,
            "avg_ret_pct": round(agg["ret_sum"] / n, 2) if n else None,
            "beat_rate": round(agg["beat"] / ne, 3) if ne else None,
            "avg_excess_pct": round(agg["excess_sum"] / ne, 2) if ne else None,
        }

    total = len(hits) + len(misses)
    scored = hits + misses

    def _ex(label: str):
        agg = by_exec.get(label, {"scored": 0, "hits": 0})
        n = agg["scored"]
        return n, (round(agg["hits"] / n, 3) if n else None)

    n_filled, hr_filled = _ex("filled")
    n_rejected, hr_rejected = _ex("rejected")
    n_never, hr_never = _ex("not_executed")
    n_blocked, hr_blocked = _ex("blocked")
    n_unknown, hr_unknown = _ex("unknown")
    unexecuted = n_rejected + n_never
    parts = []
    if total and (unexecuted or n_unknown or n_blocked):
        # 分桶页面已经单独摆出来了，这里只说影响：命中率是「假设全额成交」的纸面口径。
        parts.append(f"命中率按「信号日开盘价全额成交」计算；计入的 {total} 条里 "
                     f"已成交 {n_filled} 条")
        if n_blocked:
            parts.append(f"风控拦下未下单 {n_blocked} 条")
        if unexecuted:
            parts.append(f"未成交 {unexecuted} 条（模拟盘被拒 {n_rejected}、"
                         f"实盘根本没下单 {n_never}）")
        if n_unknown:
            parts.append(f"无成交台账 {n_unknown} 条")
    exec_caveat = None
    if parts:
        exec_caveat = ("；".join(parts) +
                       "。未成交与无台账条目既没有费用也没有滑点，命中率不代表真实战绩")
    beat_n = sum(1 for r in scored if r.get("beat") is not None)
    overall_excess = (round(sum(r["excess_pct"] for r in scored
                                if r.get("excess_pct") is not None) / beat_n, 2)
                      if beat_n else None)
    overall_beat = (round(sum(1 for r in scored if r.get("beat")) / beat_n, 3)
                    if beat_n else None)
    blocked_n = len(blocked_recs)
    blocked_correct = sum(1 for b in blocked_recs if b["correct"])
    blocked_ret_sum = sum(b["ret_pct"] for b in blocked_recs)
    avoided = [b["ret_pct"] for b in blocked_recs
               if b["action"] == "买入" and b["ret_pct"] < 0]
    missed = [b["ret_pct"] for b in blocked_recs
              if b["action"] == "买入" and b["ret_pct"] > 0]
    # 买入和卖出的「拦对」是反方向的（买被拦后跌才算对、卖被拦后涨才算对），
    # 混在一起算一个总拦对率没有意义，必须分开报。
    blocked_by_action: dict[str, dict] = {}
    for b in blocked_recs:
        a = blocked_by_action.setdefault(
            b["action"], {"n": 0, "correct": 0, "ret_sum": 0.0})
        a["n"] += 1
        a["ret_sum"] += b["ret_pct"]
        a["correct"] += 1 if b["correct"] else 0
    blocked_block = {
        "n": blocked_n,
        "correct": blocked_correct,
        "correct_rate": (round(blocked_correct / blocked_n, 3)
                         if blocked_n else None),
        "avg_ret_pct": (round(blocked_ret_sum / blocked_n, 2)
                        if blocked_n else None),
        "by_action": {
            a: {
                "n": agg["n"],
                "correct_rate": (round(agg["correct"] / agg["n"], 3)
                                 if agg["n"] else None),
                "avg_ret_pct": (round(agg["ret_sum"] / agg["n"], 2)
                                if agg["n"] else None),
            }
            for a, agg in blocked_by_action.items()
        },
        # 被拦买入的两个方向分开看：躲过的跌幅（拦对时）与错过的涨幅（拦错时）。
        # 只看平均收益会把「躲了 -8%」和「错过 +8%」抵成 0。
        "avoided_loss_pct": (round(sum(avoided) / len(avoided), 2)
                             if avoided else None),
        "missed_upside_pct": (round(sum(missed) / len(missed), 2)
                              if missed else None),
        "by_reason": {
            label: {
                "n": agg["n"],
                "correct_rate": (round(agg["correct"] / agg["n"], 3)
                                 if agg["n"] else None),
                "avg_ret_pct": (round(agg["ret_sum"] / agg["n"], 2)
                                if agg["n"] else None),
            }
            for label, agg in by_block_reason.items()
            if label in ("大盘防御档", "单日亏损超限", "T+1 可卖为 0", "未持有",
                         "置信度低于阈值", "资金/仓位不足", "集中度超限",
                         "已有持仓", "涨跌停", "其他")
        },
        "recent": sorted(blocked_recs, key=lambda x: x["date"],
                         reverse=True)[:8],
        "basis": ("被风控拦下的买入/卖出：买入被拦后跌=拦对、卖出被拦后涨=拦对；"
                  "收益按信号日开盘价起算 5 个交易日"),
    }

    result = {
        "available": True,
        "schema_version": SCHEMA_VERSION,
        "days": days,
        "computed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "analyzed": len(analyzed),
        "scored": total,
        "skipped": skipped,
        "pending": pending,      # 还没走满 days 个交易日（会自动计入）
        "missing": missing,      # K 线缺失/太短（数据缺陷）
        "overall": {
            "hit_rate": round(len(hits) / total, 3) if total else None,
            "avg_ret_pct": round(sum(r["ret_pct"] for r in scored) / total, 2)
                           if total else None,
            # 相对沪深300：买入跑赢指数才算、卖出后跑输指数才算
            "beat_rate": overall_beat,
            "avg_excess_pct": overall_excess,
            "buy": summarize(by_action.get("买入", _empty_agg())),
            "sell": summarize(by_action.get("卖出", _empty_agg())),
            "hold": summarize(by_action.get("持有", _empty_agg())),
        },
        "by_confidence": {label: summarize(by_bucket[label])
                         for _, label in CONF_BUCKETS if label in by_bucket},
        # 信号当日的大盘档位：同一个模型在防御日和非防御日的成绩可能完全不同，
        # 混成一个命中率会把「防御日拦对了」和「选股没边际」混在一起看不清。
        "by_regime": {label: summarize(by_regime[label])
                      for label in ("防御日", "非防御日", "档位未知")
                      if label in by_regime},
        # 按标的类型拆：防御档「宽基 ETF 半仓放行」这条例外的价值，全看
        # 宽基 ETF 的买入信号到底赢不赢，行业 ETF 与个股混在一起算不出来。
        "by_type": {label: summarize(by_type[label])
                    for label in ("个股", "宽基ETF", "策略ETF", "行业ETF",
                                  "可转债", "类型未知")
                    if label in by_type},
        # 模拟盘与实盘的标的池/仓位口径完全不同，混在一个命中率里会互相污染：
        # 至少让数字能按口径拆开看。
        "by_mode": {
            mode: {
                "n": v["n"],
                "scored": v["scored"],
                "hit_rate": round(v["hits"] / v["scored"], 3) if v["scored"] else None,
            }
            for mode, v in by_mode.items()
        },
        # 分档的口径必须写进结果里：看到 n 变小的时候，要能解释清楚
        # 是因为「持有信号不判命中」被排除，而不是数据丢了。
        "by_confidence_basis": "仅买入/卖出（持有不判命中，不计入分档）",
        "by_confidence_scored": total,
        "hold_excluded": hold_excluded,
        # 命中率是「假设全部成交」算出来的：实盘当前只出建议、模拟盘也会因资金/
        # 可卖为 0 被拒。不把这些条目单独拆出来，「买入胜率 52%」就会被读成
        # 真实战绩。
        "execution": {
            "filled": n_filled,
            "rejected": n_rejected,
            "not_executed": n_never,
            "blocked": n_blocked,
            "unknown": n_unknown,
            "filled_hit_rate": hr_filled,
            "rejected_hit_rate": hr_rejected,
            "not_executed_hit_rate": hr_never,
            "blocked_hit_rate": hr_blocked,
            "unexecuted": unexecuted,
            "basis": "命中率按「信号日开盘价全额成交」计算，未成交条目不含费用与滑点",
        },
        "execution_caveat": exec_caveat,
        # 风控拦截的「事后对错」：连拦了几天的时候，最需要回答的就是
        # 「是躲过了下跌，还是错过了反弹」。
        "blocked": blocked_block,
        "recent": recent_5d,
    }
    if sync_stats:
        result["execution_sync"] = sync_stats
    # 数字之外给几句结论：卡片上分块再多，读者还是想先知道「这说明什么」。
    result["lessons"] = _lesson_lines(result)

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


REQUIRED_BLOCKS = ("execution", "by_regime", "by_type", "blocked", "lessons")
# 口径版本：字段含义变了（而不只是多了个分块）就自增，逼旧快照重算一次。
# 2 = skipped 拆成 pending（没走满 N 日）/ missing（K 线缺失）。
SCHEMA_VERSION = 2
REFRESH_AFTER_DAYS = 2


def _snapshot_expired(doc: dict) -> bool:
    """落库快照是否过期。

    时效判断不能用「有没有这个字段」顶替：抓不到时间戳就当它新鲜（宁可少算
    一次，也不因为解析失败天天重算）；能解析出来才比较天数。
    """
    raw = (doc.get("computed_at") or doc.get("generated_at")
           or doc.get("reviewed_at") or doc.get("updated_at") or "")
    if not raw:
        return False
    try:
        from datetime import datetime, timedelta, timezone
        ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone(timedelta(hours=8)))
        age = datetime.now(ts.tzinfo) - ts
        return age > timedelta(days=REFRESH_AFTER_DAYS)
    except Exception:
        return False


def latest() -> dict:
    """读最近一次落库的复盘结果。

    口径字段追加之后，旧落库文档里没有 `execution` 分块 —— 如果直接返回，
    看板会拿旧口径的数字冒充新口径。这里检测到缺字段就现场重算一次并覆盖，
    宁可多算一秒，也不让「不知道是否成交」的数据看起来是成交口径。
    """
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return {"available": False}
        doc = db[COLL].find_one({"_id": "latest"}, {"_id": 0})
        if not doc:
            return {"available": False}
        missing = [k for k in REQUIRED_BLOCKS if k not in doc]
        if doc.get("available") and missing:
            logger.info("信号复盘落库缺分块 %s，现场重算", missing)
            return review()
        if doc.get("available") and int(doc.get("schema_version") or 0) < SCHEMA_VERSION:
            logger.info("信号复盘快照口径过旧（v%s < v%s），现场重算",
                        doc.get("schema_version"), SCHEMA_VERSION)
            return review()
        if doc.get("available") and _snapshot_expired(doc):
            logger.info("信号复盘落库已过期（>%s 天），现场重算",
                        REFRESH_AFTER_DAYS)
            return review()
        return doc
    except Exception as e:
        logger.warning("读信号复盘失败: %s", e)
        return {"available": False}
