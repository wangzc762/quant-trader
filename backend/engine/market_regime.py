"""大盘择时。

原来系统完全没有市场层面的过滤 —— 指数暴跌时照样按个股信号买入。八个技术
因子都是个股维度的，它们看不到「整个市场在跌」这件事，而 A 股里个股跟大盘
的相关性很高，大盘转熊时再好的个股信号胜率也会塌。

用沪深300 判三档：
  进攻  收盘 > MA20 > MA60 且回撤浅   —— 正常买
  中性  介于两者之间                 —— 减半仓位
  防御  收盘 < MA20 且 < MA60，或深回撤 —— 停止新开仓（卖出/止损不受影响）

数据源：新浪 → 腾讯 → 东财，全部免费直连，按序换源（第三方中转已于
2026-08 移除）。每份新数据都要过 _sane 校验才认。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

# 市场宽度至少要这么多只标的的样本才可信（与 screener.BREADTH_MIN_ROWS 对齐）
MIN_BREADTH_ROWS = 200

INDEX = "000300"                  # 沪深300
BAR_KEY = "IDX000300"             # 存进 K线库时的键，避开和个股代码撞车
CACHE_TTL = 1800

_lock = threading.Lock()
_cache: tuple | None = None       # (regime dict, ts)
_degraded_warned = False          # 指数数据缺失的 warning 只打一次
_stale_warned = False             # 「用的过期库存」warning 也只打一次

# 判定阈值
MA_SHORT, MA_LONG = 20, 60
DEEP_DRAWDOWN = 0.10              # 距 60 日高点回撤超过这个算深回撤
NEUTRAL_POSITION_SCALE = 0.5      # 中性档仓位打几折
DEFENSE_POSITION_SCALE = 0.5      # 防御档例外：宽基指数 ETF 的仓位系数


def _sane(new_rows: list[dict], known_close: float | None) -> bool:
    """新拿到的指数数据是否可信。

    校验是必须的：指数直接决定「今天还开不开仓」，被改了不会有任何征兆。
    用库里已知的收盘价对一下，差太多就宁可不用。
    """
    if not new_rows:
        return False
    try:
        closes = [float(r["close"]) for r in new_rows if r.get("close")]
    except (TypeError, ValueError):
        return False
    if not closes:
        return False
    # 指数不可能是负数或极端值
    if any(c <= 0 or c > 100000 for c in closes):
        logger.warning("指数数据有越界值，拒绝采用")
        return False
    # 相邻日涨跌超过 20% —— A股指数没有这种事，多半是数据错了
    for a, b in zip(closes, closes[1:]):
        if a > 0 and abs(b - a) / a > 0.20:
            logger.warning("指数数据相邻日跳变 %.1f%%，拒绝采用", abs(b - a) / a * 100)
            return False
    if known_close and known_close > 0:
        drift = abs(closes[-1] - known_close) / known_close
        if drift > 0.15:
            logger.warning("指数最新收盘 %.2f 与库存 %.2f 差 %.1f%%，拒绝采用",
                           closes[-1], known_close, drift * 100)
            return False
    return True


def _from_sina():
    import akshare as ak
    df = ak.stock_zh_index_daily(symbol="sh" + INDEX)
    return _norm(df, ("date", "open", "high", "low", "close")), "sina"


def _from_tx():
    import akshare as ak
    df = ak.stock_zh_index_daily_tx(symbol="sh" + INDEX)
    return _norm(df, ("date", "open", "high", "low", "close")), "tx"


def _from_em():
    import akshare as ak
    end = datetime.now().strftime("%Y%m%d")
    start = (datetime.now() - timedelta(days=400)).strftime("%Y%m%d")
    df = ak.index_zh_a_hist(symbol=INDEX, period="daily",
                            start_date=start, end_date=end)
    if df is not None and not df.empty:
        df = df.rename(columns={"日期": "date", "开盘": "open", "最高": "high",
                                "最低": "low", "收盘": "close"})
    return _norm(df, ("date", "open", "high", "low", "close")), "em"


def _norm(df, cols) -> list[dict]:
    if df is None or len(df) == 0:
        return []
    out = []
    for _, r in df.iterrows():
        try:
            out.append({"date": str(r[cols[0]])[:10],
                        "open": float(r[cols[1]]), "high": float(r[cols[2]]),
                        "low": float(r[cols[3]]), "close": float(r[cols[4]])})
        except Exception:
            continue
    out.sort(key=lambda x: x["date"])
    return out


def _load_bars() -> tuple[list[dict], str]:
    """按 新浪→腾讯→东财 取指数日线，落库累积。"""
    from backend.engine import bar_store

    stored = bar_store.load_bars(BAR_KEY)
    known = None
    if stored is not None and len(stored):
        last = stored.iloc[-1]
        known = float(last["close"])
        if bar_store.is_fresh(str(last["date"])):
            return [{"date": str(r["date"]), "open": float(r["open"]),
                     "high": float(r["high"]), "low": float(r["low"]),
                     "close": float(r["close"])}
                    for _, r in stored.iterrows()], "库存"

    for fn, label in ((_from_sina, "新浪"), (_from_tx, "腾讯"),
                      (_from_em, "东财")):
        try:
            rows, src = fn()
        except Exception as e:
            logger.info("指数数据 %s 不可用: %s", label, str(e)[:80])
            continue
        if not rows:
            continue
        # 每个源都过校验 —— 指数直接决定开不开仓，坏数据拦不住就是真事故
        if not _sane(rows[-120:], known):
            logger.warning("指数数据 %s 未通过校验，跳过", label)
            continue
        try:
            import pandas as pd
            # 全量落库，不再只留最近 500 根：回测基准（同窗口沪深300）要回溯到
            # 2023 甚至更早，只存 500 根会让基准历史从 2024-08 才开始，超额收益
            # 直接算错（upsert 幂等，多存不产生冗余行）。
            bar_store.save_bars(BAR_KEY, pd.DataFrame(rows), src=src)
        except Exception as e:
            logger.debug("指数落库失败: %s", e)
        return rows, label

    if stored is not None and len(stored):
        logger.info("所有指数源都不可用，沿用库存（可能已过期）")
        return [{"date": str(r["date"]), "open": float(r["open"]),
                 "high": float(r["high"]), "low": float(r["low"]),
                 "close": float(r["close"])} for _, r in stored.iterrows()], "库存(过期)"
    return [], "无"


def _ma(closes: list[float], n: int) -> float | None:
    return sum(closes[-n:]) / n if len(closes) >= n else None


def get_regime(force: bool = False) -> dict:
    """当前市场状态。"""
    global _cache, _degraded_warned
    with _lock:
        if not force and _cache and time.time() - _cache[1] < CACHE_TTL:
            return _cache[0]

    bars, source = _load_bars()
    if len(bars) < MA_LONG:
        _warn_degraded(len(bars), source)
        # 「数据不够」不等于「大盘没有风险」。这里原先 allow_buy=True 且
        # position_scale=1.0：指数源一挂、或库存被重建，唯一那道择时闸门就
        # 悄悄失效，而且是以「满仓」的方式失效 —— 与本模块宽度分支的原则
        # （宁可少买不能乱买）正好相反。保留放行（数据缺失不该变成交易禁令），
        # 但仓位降到中性档，并向看门狗暴露 degraded。
        r = {"regime": "未知", "source": source,
             "reason": (f"指数数据不足（{len(bars)} 根，需 {MA_LONG} 根），无法判断大盘"
                        f"趋势：不做方向过滤，但仓位降到 "
                        f"{int(NEUTRAL_POSITION_SCALE * 100)}%"),
             "allow_buy": True, "position_scale": NEUTRAL_POSITION_SCALE,
             "degraded": True}
        with _lock:
            _cache = (r, time.time())
        return r

    closes = [b["close"] for b in bars]
    close = closes[-1]
    ma_s, ma_l = _ma(closes, MA_SHORT), _ma(closes, MA_LONG)
    high60 = max(closes[-MA_LONG:])
    drawdown = (high60 - close) / high60 if high60 else 0.0

    if close > ma_s > ma_l and drawdown < DEEP_DRAWDOWN:
        regime, allow, scale = "进攻", True, 1.0
        reason = f"沪深300 收盘 {close:.0f} 站上 MA20({ma_s:.0f}) 与 MA60({ma_l:.0f})，趋势向上"
    elif close < ma_s and close < ma_l:
        regime, allow, scale = "防御", False, DEFENSE_POSITION_SCALE
        reason = (f"沪深300 收盘 {close:.0f} 同时跌破 MA20({ma_s:.0f}) 与 MA60({ma_l:.0f})，"
                  f"距60日高点回撤 {drawdown*100:.1f}% —— 暂停新开仓（宽基/策略型 ETF 例外：半仓）")
    elif drawdown >= DEEP_DRAWDOWN:
        regime, allow, scale = "防御", False, DEFENSE_POSITION_SCALE
        reason = (f"沪深300 距60日高点回撤 {drawdown*100:.1f}%，超过 {DEEP_DRAWDOWN*100:.0f}% "
                  f"—— 暂停新开仓（宽基/策略型 ETF 例外：半仓）")
    else:
        regime, allow, scale = "中性", True, NEUTRAL_POSITION_SCALE
        reason = (f"沪深300 收盘 {close:.0f}，MA20 {ma_s:.0f} / MA60 {ma_l:.0f} 方向不明，"
                  f"仓位打 {int(NEUTRAL_POSITION_SCALE*100)}%")

    # ── 市场宽度（涨跌家数占比）作为第二输入 ─────────────────────
    # 指数还在均线上方但大部分标的在跌时，说明是指数成分在扛、市场广度
    # 恶化 —— 提前降档。只降级不升级：宽度数据坏掉时宁可少买不能乱买。
    breadth = _breadth()
    if breadth is not None:
        if breadth < 0.20 and regime != "防御":
            regime, allow, scale = "防御", False, 0.0
            reason += (f"；市场宽度极差（上涨标的仅 {breadth*100:.0f}%）—— 全市场暂停新开仓"
                       f"（宽基/策略型 ETF 的半仓例外也取消）")
        elif breadth < 0.35 and regime == "进攻":
            regime, scale = "中性", NEUTRAL_POSITION_SCALE
            reason += f"；市场宽度偏弱（上涨标的 {breadth*100:.0f}%）—— 仓位打 {int(NEUTRAL_POSITION_SCALE*100)}%"

    r = {"regime": regime, "allow_buy": allow, "position_scale": scale,
         # 防御档不禁止「宽基指数 ETF / 分散型策略 ETF」新开仓（2026-10-26 用户决定），
         # 由风控按下单标的类型放行，仓位用 position_scale 打折。scale=0 时
         # （市场宽度极差）这类也一并不开 —— 否则会出现「风控放行、但只能买 0 股」。
         "allow_buy_broad": regime == "防御" and scale > 0,
         "reason": reason, "source": source, "date": bars[-1]["date"],
         "close": round(close, 2), "ma20": round(ma_s, 2), "ma60": round(ma_l, 2),
         "drawdown_pct": round(drawdown * 100, 2), "degraded": False,
         "breadth": round(breadth, 3) if breadth is not None else None}
    # 「顺着过期库存算出来的防御/进攻」和「今天真实的大盘」是两件事：前者可能
    # 已经失真三天，但下游只看到一个 allow_buy。标成 degraded 让看门狗与前端
    # 都能看见，同时不改 allow_buy —— 数据坏掉时乱改闸门比不改更危险。
    if source == "库存(过期)":
        r["degraded"] = True
        r["stale"] = True
        r["reason"] += (f"；注意：指数行情取自过期库存（最后 {bars[-1]['date']}），"
                        f"大盘判断可能已失真")
        _warn_stale(bars[-1]["date"])
    with _lock:
        _cache = (r, time.time())
    _degraded_warned = False
    return r


def _warn_stale(last_date: str) -> None:
    """过期库存只提醒一次，避免每轮缓存刷新刷一行 warning。"""
    global _stale_warned
    if _stale_warned:
        return
    _stale_warned = True
    logger.warning("大盘择时用了过期指数库存（最后 %s）：所有指数源都不可用，"
                   "按均线/回撤算出的档位可能已失真，务必检查 000300 行情源", last_date)


def _warn_degraded(rows: int, source: str) -> None:
    """指数数据不足时只提醒一次，避免每 5 分钟刷一行。

    这条很重要：拿不到指数就等于「不做大盘过滤」，防御信号（跌破均线/回撤）
    会全部失效，而下游看到的只是一句「未知」，不会拦任何买入。
    """
    global _degraded_warned
    if _degraded_warned:
        return
    _degraded_warned = True
    logger.warning("大盘择时降级：指数数据不足（来源 %s，只有 %d 根，需要 %d 根），"
                   "本轮不做大盘过滤 —— 防御信号不会生效", source, rows, MA_LONG)


def _breadth() -> float | None:
    """市场宽度：最近一次选股记录的上涨标的占比（2 天内有效，超期忽略）。

    `rows` 缺失或过小的文档一律不用：那是行情源被限流时算出来的残缺样本
    （实测出现过 5 条样本给出 100% 的情况），拿它判 regime 会直接把仓位
    关死或放开。
    """
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return None
        doc = db["market_meta"].find_one({"_id": "breadth"})
        if not doc or not doc.get("breadth"):
            return None
        rows = doc.get("rows")
        if rows is None or int(rows) < MIN_BREADTH_ROWS:
            return None
        age_days = (time.time() - float(doc.get("at") or 0)) / 86400
        if age_days > 2:
            return None
        b = float(doc["breadth"])
        return b if 0 < b <= 1 else None
    except Exception:
        return None
