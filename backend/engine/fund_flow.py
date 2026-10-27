"""主力资金流数据与因子信号。

数据源：东财个股资金流历史（AkShare stock_individual_fund_flow，约 120 个交易日）。
实时与回测统一口径：取指定日期（或最新一日）的主力净流入净占比。
超出数据范围（更早的回测日期）返回 None，因子按中性处理。
"""
from __future__ import annotations

import logging
import threading
import time

logger = logging.getLogger(__name__)

_cache: dict[str, tuple] = {}     # symbol -> (df | None, ts)
_cache_lock = threading.Lock()
_CACHE_TTL = 3600                 # 资金流数据缓存 1 小时
_ETF_WARNED: set[str] = set()      # 已经报过「ETF 无资金流」的代码（每次进程一次）

_PCT_COL = "主力净流入-净占比"
_AMT_COL = "主力净流入-净额"


def _fetch_fund_flow(symbol: str):
    """拉取单股资金流历史，规范列后返回 DataFrame（失败返回 None）。"""
    market = "sh" if symbol.startswith(("5", "6", "9")) else "sz"
    df = None
    try:
        from backend.engine.akshare_client import stock_individual_fund_flow
        df = stock_individual_fund_flow(stock=symbol, market=market)
    except Exception as e:
        logger.info("资金流获取失败 %s: %s", symbol, e)
        return None
    if df is None or df.empty or _PCT_COL not in df.columns:
        return None
    df = df.copy()
    df["日期"] = df["日期"].astype(str).str[:10]
    return df


def _etf_flow_from_constituents(symbol: str, as_of_date: str | None) -> dict | None:
    """ETF 的资金流由重仓股加权得出。

    moneyflow / 东财个股资金流都是个股接口，不覆盖 ETF —— 实测 5 只 ETF
    持仓里 4 只拿不到，「主力资金流」因子对 ETF 组合基本等于不存在。

    但 ETF 本来就是一篮子股票，它的重仓股在被主力买还是被卖，就是这只 ETF
    的资金面。按持仓权重加权各成分股的净占比，得到的是同一量纲的指标。
    """
    try:
        from backend.engine import metrics_store, company_news
        # 成分股走东财直连，不依赖任何第三方中转。
        holds = company_news.etf_constituents(symbol, top=10)
        if not holds:
            return None
        tot_w = pct_sum = amt_sum = 0.0
        used, latest = 0, ""
        for h in holds:
            row = metrics_store.get("fund_flow", h["code"], as_of_date)
            if not row:
                continue
            flow = _flow_from_row(h["code"], row)
            if not flow:
                continue
            w = float(h.get("weight") or 0)
            if w <= 0:
                continue
            pct_sum += flow["net_pct"] * w
            amt_sum += flow["net_amount"] * w
            tot_w += w
            used += 1
            latest = max(latest, row["date"])
        # 覆盖太少就别硬凑 —— 两三只股票代表不了一篮子
        if used < 3 or tot_w <= 0:
            return None
        return {"date": latest, "net_amount": amt_sum / tot_w,
                "net_pct": round(pct_sum / tot_w, 4),
                "source": f"{used}只重仓股加权"}
    except Exception as e:
        logger.debug("ETF %s 成分股资金流失败: %s", symbol, e)
        return None


def _turnover_from_bars(symbol: str, date: str) -> float:
    """从 K线库取当日**已定稿**的成交额（元）—— 用来校验指标库，不当分母。

    必须是定稿的那根。盘中抓的 K 线成交额只是当时的累计，拿它做基准会
    反过来把正确的数据判成错的：实测 80 天里 79 天两边分毫不差，唯一
    对不上的那天，错的是我们自己盘中写的那根 K 线。
    """
    try:
        from backend.engine import bar_store
        return bar_store.settled_amount(symbol, date)
    except Exception:
        return 0.0


_SIZES = ("elg", "lg", "md", "sm")     # 超大单 / 大单 / 中单 / 小单
_MAIN = 2                              # 前两档（超大单+大单）即「主力」
# 指标库的成交额与 K线库对不上超过这个比例就不采用。实测正常偏差 0.03%，
# 留 10% 是给不同源的口径差留余量，同时仍能挡住量级级别的错误。
_MAX_TURNOVER_DEV = 0.10
# 买边合计与卖边合计的容忍差。实测是分毫不差（每笔成交买卖各记一次），
# 留 1% 只为容忍浮点与四舍五入。
_MAX_SIDE_DEV = 0.01


def _main_net_and_turnover(row: dict) -> tuple[float, float]:
    """从分项算出 (主力净额, 当日成交额)，单位元；分项不全返回 (0, 0)。

    两个坑都在这里：

    1. 分母是 sum(buy_*)，**不是**八项相加。每笔成交买卖各记一次，所以
       买边合计 == 卖边合计 == 全天成交额（实测 600519：买 97.15亿、
       卖 97.15亿、K线 97.12亿）。八项相加是重复计算，分母会翻一倍。
    2. 分子自己算，不读 net_mf_amount —— 那个字段和分项对不上（见
       metrics_store.KINDS 里的实测记录）。

    分子分母都取自同一行同一口径，比例是自洽的；K线成交额留作独立校验。
    """
    vals: dict[str, float] = {}
    for side in ("buy", "sell"):
        for s in _SIZES:
            v = row.get(f"{side}_{s}_amount")
            try:
                vals[f"{side}_{s}"] = float(v)
            except (TypeError, ValueError):
                return 0.0, 0.0          # 缺一档就没法算，宁可没有也别算错
    net = (sum(vals[f"buy_{s}"] for s in _SIZES[:_MAIN])
           - sum(vals[f"sell_{s}"] for s in _SIZES[:_MAIN]))
    buy = sum(vals[f"buy_{s}"] for s in _SIZES)
    sell = sum(vals[f"sell_{s}"] for s in _SIZES)
    # 买卖两边不等说明口径不是我们以为的那个（比如换成了主动买/主动卖的
    # 分类），那样 sum(buy_*) 就不再是成交额，整个占比会错一倍。
    # 这道检查不花钱、不依赖外部数据，且正是当初查出问题的那一道。
    if buy <= 0 or abs(buy - sell) / buy > _MAX_SIDE_DEV:
        logger.warning("资金流口径异常：买边 %.2f亿 != 卖边 %.2f亿，"
                       "sum(buy_*) 可能已不是成交额", buy / 1e4, sell / 1e4)
        return 0.0, 0.0
    return net * 1e4, buy * 1e4          # 原始单位是万元


def _flow_from_row(symbol: str, row: dict) -> dict | None:
    """把指标库的一行算成 {date, net_amount, net_pct}，校验不过返回 None。"""
    net, turnover = _main_net_and_turnover(row)
    if not turnover:
        return None
    real = _turnover_from_bars(symbol, row.get("date", ""))
    if real and abs(turnover - real) / real > _MAX_TURNOVER_DEV:
        # 成交额和自己的 K线库差太多，说明这行数据不对，不能拿去投票。
        logger.info("资金流数据存疑 %s %s：成交额 %.2f亿 vs K线 %.2f亿，不采用",
                    symbol, row.get("date"), turnover / 1e8, real / 1e8)
        return None
    return {"date": row["date"], "net_amount": net,
            "net_pct": round(net / turnover * 100, 4), "source": ""}


def _flow_source(df) -> str:
    """这份数据来自哪个源。东财主力口径 vs 同花顺全单口径不是一回事。"""
    if df is not None and "数据源" in df.columns and len(df):
        return str(df.iloc[-1]["数据源"])
    return ""


def _get_df(symbol: str):
    with _cache_lock:
        cached = _cache.get(symbol)
        if cached and time.time() - cached[1] < _CACHE_TTL:
            return cached[0]
    df = _fetch_fund_flow(symbol)
    with _cache_lock:
        _cache[symbol] = (df, time.time())
    return df


def get_fund_flow(code: str, as_of_date: str | None = None) -> dict | None:
    """返回指定日期（或最新一日）的主力资金流 {date, net_amount, net_pct}。

    as_of_date 早于数据范围或当日无记录时取 <= as_of_date 的最近一日；
    完全取不到返回 None。
    """
    symbol = str(code).split(".")[0].zfill(6)

    # 先查本地指标库。回测尤其依赖这里 —— 历史资金流只有个别源提供，
    # 一被限流回测的资金流因子就整段变中性；库里的数据是自己攒的，
    # 不受任何源当天状态影响。
    try:
        from backend.engine import metrics_store
        row = metrics_store.get("fund_flow", symbol, as_of_date)
        if row:
            flow = _flow_from_row(symbol, row)
            if flow:
                return flow
    except Exception as e:
        logger.debug("指标库读取资金流失败 %s: %s", symbol, e)

    # ETF 没有个股资金流：东财个股口径不覆盖，直接走重仓股加权。
    # 这一步必须放在 `_get_df` 之前 —— 否则每只 ETF 都要请求一次注定失败的
    # 个股接口（实测每次 ~10 秒），选股池上百只时能把盘前跑成四十分钟
    # （2026-10-27 实测：盘前 08:50→09:30 共 40 分钟，前一日 19 分钟）。
    from backend.engine.metrics_ingest import is_etf_code
    if is_etf_code(symbol):
        flow = _etf_flow_from_constituents(symbol, as_of_date)
        if flow is None:
            # 这条以前完全静默：ETF 的资金流因子对绝大多数候选都取不到，
            # 组合分里就少了一票，而台账上看不出任何异常。每只 ETF 只报一次，
            # 但全名单 367 只 ETF 里只有 50 只算得出来（2026-10-27 实测），
            # 逐只 warning 会把日志刷屏，所以只对前 20 只报 warning，其余降到 debug。
            if symbol not in _ETF_WARNED:
                _ETF_WARNED.add(symbol)
                n = len(_ETF_WARNED)
                logger.log(
                    logging.WARNING if n <= 20 else logging.DEBUG,
                    "ETF %s 无主力资金流数据（东财个股口径不覆盖 ETF，成分股也"
                    "不在指标库里）—— 该因子不参与投票", symbol)
                if n == 21:
                    logger.info(
                        "ETF 资金流缺失已超过 20 只，相同情况后续按 debug 记录"
                        "（覆盖口径见 metrics_ingest / 交接说明）")
        return flow

    df = _get_df(symbol)
    if df is not None and not df.empty:
        rows = df if as_of_date is None else df[df["日期"] <= as_of_date]
        if not rows.empty:
            row = rows.iloc[-1]
            try:
                return {
                    "date": str(row["日期"]),
                    "net_amount": float(row.get(_AMT_COL) or 0),
                    "net_pct": float(row.get(_PCT_COL) or 0),
                    "source": _flow_source(df),
                }
            except Exception:
                pass

    return None


def fund_flow_vote(net_pct: float) -> tuple[float, str]:
    """主力净占比 → 投票值与理由（纯函数，可单测）。"""
    if net_pct >= 5:
        return 1.0, f"主力大幅净流入（净占比 +{net_pct:.1f}%）"
    if net_pct >= 2:
        return 0.6, f"主力温和净流入（净占比 +{net_pct:.1f}%）"
    if net_pct <= -5:
        return -1.0, f"主力大幅净流出（净占比 {net_pct:.1f}%）"
    if net_pct <= -2:
        return -0.6, f"主力温和净流出（净占比 {net_pct:.1f}%）"
    return 0.0, f"主力资金进出均衡（净占比 {net_pct:+.1f}%）"


def fund_flow_signal(code: str, as_of_date: str | None = None) -> dict | None:
    """生成「主力资金流」因子信号（qbot signals 格式），无数据返回 None。

    注意：回测早于资金流数据范围（约 120 交易日）时返回 None，因子中性。
    """
    flow = get_fund_flow(code, as_of_date)
    if flow is None:
        return None
    # 回测精确性保护：要求数据日期与请求日期不超过 7 天（停牌容忍），
    # 否则说明该日期无资金流数据（超出范围），不投票
    if as_of_date and flow["date"] < as_of_date:
        from datetime import datetime
        try:
            gap = (datetime.strptime(as_of_date, "%Y-%m-%d")
                   - datetime.strptime(flow["date"], "%Y-%m-%d")).days
            if gap > 7:
                return None
        except Exception:
            return None
    vote, reason = fund_flow_vote(flow["net_pct"])
    value = {"净占比": flow["net_pct"], "净额(万)": round(flow["net_amount"] / 1e4, 1)}
    src = flow.get("source") or ""
    if src:
        # 备用源是全单口径，投票阈值是按东财主力口径标定的，不能装作同一回事。
        # 打出来让人看见，而不是悄悄按同一套阈值投票。
        reason += f"（数据源：{src}，与主力口径不同，仅供参考）"
        value["数据源"] = src
    return {
        "name": "主力资金流",
        "vote": vote,
        "reason": reason,
        "value": value,
    }


def share_change_vote(chg_pct: float) -> float:
    """份额变化率 → 投票值（纯函数，可单测）。±5% 为满票。"""
    return max(-1.0, min(1.0, chg_pct / 5.0))


def etf_share_signal(code: str, as_of_date: str | None = None) -> dict | None:
    """「ETF份额变化」因子：近 20 个交易日份额变化率 → 投票。

    份额变化是 ETF 自己的真实资金流入（申赎直接改变份额），比个股口径
    的主力资金流更贴 ETF 本体。数据由 metrics_ingest.ingest_etf_share
    盘后收集；不足 5 个交易日的数据不投票。
    """
    try:
        from backend.db import get_db
        from backend.engine import metrics_store
        db = get_db()
        if db is None:
            return None
        code = str(code).split(".")[0].zfill(6)
        q: dict = {"kind": "etf_share", "code": code}
        if as_of_date:
            # 回测/IC 会传历史日期 —— 绝不能读比它更新的份额数据（前瞻偏差）
            q["date"] = {"$lte": as_of_date}
        rows = list(db[metrics_store.COLL].find(
            q, {"date": 1, "share": 1, "_id": 0}
        ).sort("date", -1).limit(25))
        if len(rows) < 5:
            return None
        if not as_of_date and metrics_store.is_live_stale(rows[0].get("date")):
            # 份额采集断了：这份「近 20 日变化」可能是几周前的，不能当今天的证据
            logger.info("ETF份额 %s 最新一日 %s 已落后，本次不投票",
                        code, rows[0].get("date"))
            return None
        latest = float(rows[0].get("share") or 0)
        base = float(rows[-1].get("share") or 0)
        if latest <= 0 or base <= 0:
            return None
        chg = (latest / base - 1) * 100
        vote = share_change_vote(chg)
        return {
            "name": "ETF份额变化",
            "vote": round(vote, 2),
            "reason": f"近{len(rows) - 1}日份额 {'+' if chg >= 0 else ''}{chg:.1f}%"
                      f"（申赎口径的真实资金流向）",
        }
    except Exception as e:
        logger.debug("ETF份额信号失败 %s: %s", code, e)
        return None
