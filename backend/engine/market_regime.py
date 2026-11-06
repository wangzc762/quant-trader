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

另提供 `regime_as_of(as_of_date)` 供回测用：只读库存里已有的指数 K 线，按
日期截断后复算「那天收盘时能看到」的档位，不联网、不落库、不写 `_cache`。
"""
from __future__ import annotations

import logging
import math
import threading
import time
from datetime import datetime, timedelta

from backend.engine import bar_store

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

# 历史回放的指数序列缓存：bar_store.load_bars() 单次实测约 0.6 秒，回测按交易日
# 逐日调用 regime_as_of，一个 242 天的窗口光读库就要 145 秒，而整轮回测里指数
# 历史并不变。存 tuple 而不是 list/dict：调用方只会按日期切片，不能改到缓存。
_history_cache: tuple[tuple[str, float], ...] | None = None

# 判定阈值
MA_SHORT, MA_LONG = 20, 60
DEEP_DRAWDOWN = 0.10              # 距 60 日高点回撤超过这个算深回撤
NEUTRAL_POSITION_SCALE = 0.5      # 中性档仓位打几折
DEFENSE_POSITION_SCALE = 0.5      # 防御档例外：宽基指数 ETF 的仓位系数

# 历史回放时，最后可得 K 线比 as_of_date 落后超过这么多日历日才提示一句。
# 阈值取 5 是为了跨过周末和短假（正常情况最多落后 3~4 天）；更长的空档说明
# 停牌、数据缺失或交易日历错位 —— 结论照给，但必须让人知道它建立在更早的
# 行情上，否则回测会以为「当天有数据」。长假（如国庆 8 天）也会被标出来，
# 这是可接受的：只是提示，不改变档位。
HISTORY_LAG_WARN_DAYS = 5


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


def _insufficient_reason(rows: int) -> str:
    """「指数数据不足」的标准文案（线上与历史回放共用，避免两处漂移）。"""
    return (f"指数数据不足（{rows} 根，需 {MA_LONG} 根），无法判断大盘"
            f"趋势：不做方向过滤，但仓位降到 "
            f"{int(NEUTRAL_POSITION_SCALE * 100)}%")


def _judge(closes: list[float], breadth: float | None) -> dict:
    """三档判定的唯一实现（纯函数）：只吃收盘价序列与市场宽度。

    抽出来是为了让 `get_regime()`（回答「今天」）与 `regime_as_of()`（回答
    「某个历史交易日」）共用同一段阈值代码 —— 两套判定各自维护，迟早会在
    某次调参后给出不同档位，而回测正是拿它当买入闸门。

    纯：不读全局、不联网、不写 `_cache`。`breadth=None` 表示不做宽度调整
    （历史时点没有当时的宽度快照，宁可不判）。`closes` 必须已按日期升序，
    且由调用方保证数据量足够；下面仍保留兜底，是为了让坏输入返回「未知」，
    而不是在残缺窗口上算出 MA60。
    """
    if len(closes) < MA_LONG:
        # 兜底：调用方本应先处理「数据不足」。`_ma()` 在不足时返回 None，
        # 直接格式化会 TypeError —— 回测要跑几百个日期，不能因为一根坏 K 线中断。
        return {"regime": "未知", "allow_buy": True,
                "position_scale": NEUTRAL_POSITION_SCALE,
                "allow_buy_broad": False, "reason": _insufficient_reason(len(closes)),
                "close": None, "ma20": None, "ma60": None, "drawdown_pct": None,
                "degraded": True, "breadth": None}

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
    if breadth is not None:
        if breadth < 0.20 and regime != "防御":
            regime, allow, scale = "防御", False, 0.0
            reason += (f"；市场宽度极差（上涨标的仅 {breadth*100:.0f}%）—— 全市场暂停新开仓"
                       f"（宽基/策略型 ETF 的半仓例外也取消）")
        elif breadth < 0.35 and regime == "进攻":
            regime, scale = "中性", NEUTRAL_POSITION_SCALE
            reason += f"；市场宽度偏弱（上涨标的 {breadth*100:.0f}%）—— 仓位打 {int(NEUTRAL_POSITION_SCALE*100)}%"

    return {"regime": regime, "allow_buy": allow, "position_scale": scale,
            # 防御档不禁止「宽基指数 ETF / 分散型策略 ETF」新开仓（2026-10-26 用户决定），
            # 由风控按下单标的类型放行，仓位用 position_scale 打折。scale=0 时
            # （市场宽度极差）这类也一并不开 —— 否则会出现「风控放行、但只能买 0 股」。
            "allow_buy_broad": regime == "防御" and scale > 0,
            "reason": reason, "close": round(close, 2),
            "ma20": round(ma_s, 2), "ma60": round(ma_l, 2),
            "drawdown_pct": round(drawdown * 100, 2), "degraded": False,
            "breadth": round(breadth, 3) if breadth is not None else None}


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
             "reason": _insufficient_reason(len(bars)),
             "allow_buy": True, "position_scale": NEUTRAL_POSITION_SCALE,
             "degraded": True}
        with _lock:
            _cache = (r, time.time())
        return r

    # 三档判定只此一份（_judge），历史回放 regime_as_of() 走的是同一段代码。
    # 键序保持与原实现一致：下游有地方把这份 dict 直接序列化给前端。
    judged = _judge([b["close"] for b in bars], _breadth())
    r = {"regime": judged["regime"], "allow_buy": judged["allow_buy"],
         "position_scale": judged["position_scale"],
         "allow_buy_broad": judged["allow_buy_broad"],
         "reason": judged["reason"], "source": source, "date": bars[-1]["date"],
         "close": judged["close"], "ma20": judged["ma20"], "ma60": judged["ma60"],
         "drawdown_pct": judged["drawdown_pct"], "degraded": False,
         "breadth": judged["breadth"]}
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


def _history_rows(stored) -> list[dict]:
    """把 `bar_store.load_bars()` 的返回值归一成按日期升序的 [{date, close}]。

    `load_bars()` 正常返回 DataFrame，但历史接口不该假设这一点：被替换或
    降级过的实现可能给 list[dict]。两种形态都容忍；缺日期、缺收盘价、NaN、
    非正数一律跳过 —— 回测宁可少一根，也不能拿坏行去算均线。
    """
    if stored is None:
        return []
    try:
        if len(stored) == 0:
            return []
        rows = ([r for _, r in stored.iterrows()]
                if hasattr(stored, "iterrows") else list(stored))
    except Exception as e:
        logger.warning("指数库存形态无法解析（%s）: %s", type(stored).__name__, e)
        return []

    out: list[dict] = []
    for r in rows:
        try:
            # 归一成零填充的 YYYY-MM-DD：之后按字符串比较日期，混入 "2025-3-1"
            # 这种写法会把排序和截断弄错（"2025-04-01" 会被判成晚于它）。
            d = datetime.strptime(str(r["date"])[:10], "%Y-%m-%d").strftime("%Y-%m-%d")
            c = float(r["close"])
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        # NaN/inf 会把整条均线污染成 nan，非正数不是指数价格。
        if not math.isfinite(c) or c <= 0:
            continue
        out.append({"date": d, "close": c})
    out.sort(key=lambda x: x["date"])
    return out


def _cached_history_rows() -> tuple[tuple[str, float], ...]:
    """取指数历史（按日期升序的 (date, close)），进程内只读一次库存。

    为什么缓存：`bar_store.load_bars()` 单次约 0.6 秒，回测每个交易日问一次
    档位，一个 242 天的窗口就是 145 秒纯读库开销 —— 而整轮回测里入库的指数
    历史并不会变。这里只缓存 `regime_as_of` 用到的序列，`get_regime()` 要
    实时行情，继续走它自己的 CACHE_TTL，两者互不影响。

    并发：0.6 秒的 IO 故意放在锁外，否则其他线程连 `get_regime` 的缓存读都
    要排队等网络。代价是并发首次调用可能各读一次库，但结果相同；赋值时先到
    先得，后到的直接复用已有 tuple。读库抛异常时不写缓存（异常向上抛），
    下一次调用会重新尝试，不会把一次网络故障固化成永久「无数据」。
    """
    global _history_cache
    cached = _history_cache
    if cached is not None:
        return cached

    stored = bar_store.load_bars(BAR_KEY)     # 异常上抛，不缓存失败结果
    rows = tuple((r["date"], r["close"]) for r in _history_rows(stored))
    with _lock:
        if _history_cache is None:
            _history_cache = rows
        return _history_cache


def reset_history_cache() -> None:
    """清空指数历史缓存（只在历史回放路径使用）。

    缓存没有 TTL：`regime_as_of` 假设「一轮回测期间库存不变」以省掉每天
    0.6 秒的读库。库存被外部改写（补数、重建、换源）后必须手动调用一次，
    否则后续回测会一直用旧序列；测试之间也要调，避免上一个用例的行情泄漏
    到下一个。
    """
    global _history_cache
    with _lock:
        _history_cache = None


def _valid_breadth(breadth: float | None) -> float | None:
    """校验历史回放传入的市场宽度；不可信的值按「没有宽度」处理。

    `_breadth()` 本身只认 (0, 1]（再加样本量、两天时效两道闸）；历史回放的
    值来自外部数据，一个越界数（0、5、NaN）足以把档位从「进攻」翻成
    「防御 0 仓」。宁可不做宽度调整，也不能用一个坏数改闸门。
    """
    if breadth is None:
        return None
    try:
        b = float(breadth)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(b) or not 0 < b <= 1:
        logger.debug("regime_as_of 收到不可信的 breadth=%r，忽略", breadth)
        return None
    return b


def _day_gap(last_date: str, as_of: str) -> int | None:
    """两个 YYYY-MM-DD 相差几个日历日；格式不对返回 None（不猜）。"""
    try:
        return (datetime.strptime(as_of, "%Y-%m-%d")
                - datetime.strptime(last_date, "%Y-%m-%d")).days
    except (TypeError, ValueError):
        return None


def _history_unknown(as_of: str, last_date: str | None,
                     breadth: float | None, reason: str) -> dict:
    """历史口径的「未知」档（键与 `get_regime()` 对齐，另带 as_of）。"""
    return {"regime": "未知", "allow_buy": True,
            "position_scale": NEUTRAL_POSITION_SCALE,
            "allow_buy_broad": False, "reason": reason, "source": "库存(历史)",
            "date": last_date, "close": None, "ma20": None, "ma60": None,
            "drawdown_pct": None, "degraded": True,
            "breadth": round(breadth, 3) if breadth is not None else None,
            "as_of": as_of}


def regime_as_of(as_of_date: str, *, breadth: float | None = None) -> dict:
    """按 as_of_date 当日及之前已入库的指数 K 线判定大盘档位（只读）。

    为什么不能复用 `get_regime()`：它回答的是「今天」—— 会调 `_load_bars()`
    换源联网并 `save_bars` 落库、写进程级 `_cache`、读 Mongo 里的实时宽度
    文档。回测按交易日逐日问档位时，这三件事既慢（每天一次网络/落库）又会
    把当前时点的数据泄漏进历史（前视偏差）。

    这里只读 `bar_store.load_bars(BAR_KEY)`，按日期截断后交给 `_judge()`，
    与线上判定共用同一段阈值代码；不联网、不写库、不写 `_cache`、不改判定
    相关的全局状态，同一个 as_of 多次调用结果稳定。指数序列在进程内只从库存
    读一次（内部 `_history_cache`；0.6 秒/次，回测逐日调用扛不住），库存被
    改写后调 `reset_history_cache()` 失效。

    `breadth` 为 None 时不做宽度调整：历史时点没有当时的宽度快照，与其编
    一个，不如不判。传了就按线上同一规则（<0.20 压到防御 0 仓，<0.35 把
    进攻压到中性）；越界的值按 None 处理（见 `_valid_breadth`）。

    读库本身抛异常时直接上抛（不回退成「未知」）：回测要把「取不到数」与
    「历史不足（未知）」分开计数，吞掉异常会让两种故障看起来一样。
    """
    raw = str(as_of_date or "").strip()[:10]
    try:
        # 归一成零填充的 YYYY-MM-DD 再比较：混入 "2025-4-1" 这种写法时，
        # 字典序会把 5 月的 K 线也判成「过去」（'0' < '4'）—— 又是前视偏差。
        as_of = datetime.strptime(raw, "%Y-%m-%d").strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        # 非法日期绝不能退化成「不截断」：那样 as_of 之后（未来）的 K 线会被
        # 算进来，正是回测最怕的前视偏差。按「一根可用数据都没有」处理。
        return _history_unknown(
            raw, None, _valid_breadth(breadth),
            f"as_of_date={as_of_date!r} 不是 YYYY-MM-DD 格式，无法按历史日期取数："
            f"不做方向过滤，但仓位降到 {int(NEUTRAL_POSITION_SCALE * 100)}%")

    # 只读库存（且进程内只读一次），不调 _load_bars()：后者会换源联网、
    # 并把新数据写回 daily_bars。
    rows = [r for r in _cached_history_rows() if r[0] <= as_of]
    if len(rows) < MA_LONG:
        return _history_unknown(
            as_of, rows[-1][0] if rows else None, _valid_breadth(breadth),
            f"as_of_date 前只有 {len(rows)} 根（截至 {as_of}），需 {MA_LONG} 根"
            f"才能判断大盘趋势：不做方向过滤，但仓位降到 "
            f"{int(NEUTRAL_POSITION_SCALE * 100)}%")

    judged = _judge([r[1] for r in rows], _valid_breadth(breadth))
    reason = judged["reason"]
    last_date = rows[-1][0]
    # 最后一行远早于 as_of（停牌/数据缺失/交易日历错位）：照常按最后一行判，
    # 但不能让调用方以为这是「as_of 当天」的结论。
    lag = _day_gap(last_date, as_of)
    if lag is not None and lag > HISTORY_LAG_WARN_DAYS:
        reason += (f"；注意：最后可得 K 线为 {last_date}（比 as_of_date 早 "
                   f"{lag} 天），结论基于该日及之前的行情")
    return {"regime": judged["regime"], "allow_buy": judged["allow_buy"],
            "position_scale": judged["position_scale"],
            "allow_buy_broad": judged["allow_buy_broad"], "reason": reason,
            "source": "库存(历史)", "date": last_date,
            "close": judged["close"], "ma20": judged["ma20"],
            "ma60": judged["ma60"], "drawdown_pct": judged["drawdown_pct"],
            "degraded": judged["degraded"], "breadth": judged["breadth"],
            "as_of": as_of}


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
