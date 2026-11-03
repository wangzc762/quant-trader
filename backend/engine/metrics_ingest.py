"""每日指标汇集：资金流、筹码分布。

按交易日批量取 —— 一次调用拿回全市场 5000+ 行，比按标的逐个取省两三个
数量级。日常只需每天 1 次；回填历史时按交易日循环。
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timedelta

from backend.engine import instrument_kind

logger = logging.getLogger(__name__)

# 筹码不在这里 —— 它改由本地 K 线自算（见 chip_ingest），形状是
# 「按标的取 90 天」而不是「按日取全市场」。
APIS = {"fund_flow": "moneyflow",
        "suspend": "suspend_d", "basic": "daily_basic"}
THROTTLE = 0.35
_codes_cache: tuple | None = None
_CODES_TTL = 3600
# 全市场一天至少这么多行，低于这个判定为截断 —— 实测上游偶发只返回
# 60 行，收进来会让大部分标的没有数据而毫无察觉。
# 下限按 kind 分别设（见 metrics_store.MIN_ROWS）：停牌那类必须是 0，
# 没有任何股票停牌的交易日是完全正常的。
MIN_MARKET_ROWS = 1000
# 判断某天收没收全用的探针标的。挑贵州茅台：不会退市、不会长期停牌，
# 任何一份全市场数据里都该有它。
PROBE = "600519"
# 能回填的类别。suspend 不在内 —— 探针恰恰是「不会停牌」的股票，
# 它永远查不到停牌记录，每次回填都会把所有日期重取一遍。
# 停牌只用于「今天这只还能不能交易」，每日增量收就够了。
BACKFILL_KINDS = ["fund_flow", "basic"]


BASELINE_ID = "relevant_codes"     # 关注名单的落库位置
# 停牌数据「拉取过」的标记。停牌只存关注名单，正常日子入库 0 行才是对的；
# 不记拉取结果，就永远分不清「今天没人停牌」和「接口/权限坏了」。
SUSPEND_FETCH_ID = "suspend_fetch"
# 每个类别「上游返回了多少行」（过滤前）。停牌只存关注名单，过滤后常见的 0
# 行并不等于数据源没应答，判断保护是否生效要用这个数。
_RAW_MARKET: dict[str, int] = {}

# ETF 代码前缀（场内基金），单一源头见 instrument_kind.ETF_PREFIXES。
# 与 screener._code_to_type / sector_news.is_etf 的判定范围保持一致：52 段
# （如 520870 中证A50ETF）也是 ETF，漏掉它会让「应覆盖的个股」永远多 1 只
# （Tushare 个股口径查不到 ETF，覆盖率恒差 1）。
ETF_PREFIXES = instrument_kind.ETF_PREFIXES
# 为「要下决策的 ETF」展开成分股的上限。每只冷启动要 8~12 秒（有 Mongo
# 缓存后是毫秒级），一期选股候选通常 15 只，留这个上限是为了防止某次候选
# 异常膨胀时把 07:30 的任务拖成十几分钟。
MAX_CANDIDATE_ETFS = 25
# 候选只认最近这么多天的：模拟盘的 screening_results 实测停在 2026-09-08，
# 拿它的候选去展开成分股只会把一堆早就没在看的标的拉进收集范围。
CANDIDATE_MAX_AGE_DAYS = 7
# 没有股票持仓的 ETF（债券/货币/商品期货类）：东财持仓明细返回空是正常的，
# 不能当成「上游没应答」。这类 ETF 的资金流本来就算不出来，跳过展开即可。
_NO_EQUITY_ETF_PAT = re.compile(
    r"黄金|白银|上海金|金ETF|原油|豆粕|期货|能源化工|国债|债|货币|现金"
    r"|保证金|短融|理财|添利|日利")


def is_etf_code(code) -> bool:
    # 前缀表已收敛到 instrument_kind；这里保留原表达式而不直接委托
    # instrument_kind.is_etf_code，是因为历史口径只按 "." 切分、不做 sh/sz
    # 前缀归一化（`sh510300` 旧实现判 False，直接委托会变成 True）。
    return str(code or "").split(".")[0].zfill(6)[:2] in ETF_PREFIXES


def is_no_equity_etf(name: str) -> bool:
    """按名称判断这只 ETF 是否持有股票（债券/商品类返回 False）。"""
    return bool(_NO_EQUITY_ETF_PAT.search(str(name or "")))


def _analysis_etf_codes(limit: int = MAX_CANDIDATE_ETFS) -> dict[str, str]:
    """最近一期选股候选里的 ETF：{代码: 名称}。

    这批才是真的要下决策的标的。以前成分股只按「持仓 + 自选」展开，而
    实盘/模拟盘的候选全是 ETF（2026-10 实测 15 只候选 15 只 ETF）、持仓
    与自选里一只 ETF 都没有 —— 于是成分股从来没进过指标库，ETF 的
    「主力资金流」因子（`fund_flow._etf_flow_from_constituents`，要求至少
    3 只有数据的成分股）对每一只候选都返回 None，整条因子等于不存在。

    只读库、不发请求；拿不到候选就返回空字典，不影响原有名单。
    """
    out: dict[str, str] = {}
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return out
        cutoff = datetime.now() - timedelta(days=CANDIDATE_MAX_AGE_DAYS)
        for mode in ("sim", "real"):
            doc = db["screening_results"].find_one(
                {"mode": mode}, sort=[("screened_at", -1)])
            if not doc:
                continue
            try:
                ts = datetime.fromisoformat(
                    str(doc.get("screened_at") or "").replace("Z", "+00:00"))
                if ts.tzinfo is not None:
                    ts = ts.replace(tzinfo=None)
                if ts < cutoff:
                    logger.info("%s 选股候选已过期（%s），不展开成分股",
                                mode, doc.get("screened_at"))
                    continue
            except (TypeError, ValueError):
                pass          # 时间戳解析不了就不拦，与旧行为一致
            for c in doc.get("candidates") or []:
                code = str(c.get("code") or "").split(".")[0].zfill(6)
                itype = str(c.get("instrument_type") or "")
                if code.isdigit() and (itype.startswith("etf")
                                       or is_etf_code(code)):
                    out[code] = str(c.get("name") or "")
                if len(out) >= limit:
                    return out
    except Exception as e:
        logger.debug("读取选股候选 ETF 失败: %s", e)
    return out


def _baseline() -> set[str]:
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return set()
        doc = db["metrics_meta"].find_one({"_id": BASELINE_ID}) or {}
        return set(doc.get("codes") or [])
    except Exception:
        return set()


def _save_baseline(codes: set[str]) -> None:
    try:
        from backend.db import get_db
        db = get_db()
        if db is not None:
            db["metrics_meta"].update_one(
                {"_id": BASELINE_ID},
                {"$set": {"codes": sorted(codes),
                          "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
                 # ever 只增不减：清理数据时按它来，免得关注范围一抖动
                 # 就把历史删掉（见 metrics_store.prune_irrelevant）
                 "$addToSet": {"ever": {"$each": sorted(codes)}}},
                upsert=True)
    except Exception as e:
        logger.debug("保存关注名单失败: %s", e)


def ever_relevant() -> set[str]:
    """曾经关注过的全部标的。只增不减。"""
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return set()
        doc = db["metrics_meta"].find_one({"_id": BASELINE_ID}) or {}
        return set(doc.get("ever") or doc.get("codes") or [])
    except Exception:
        return set()


def relevant_codes(with_status: bool = False):
    """只存我们真的会看的标的。

    批量接口一次返回全市场 5000+ 只，但这套系统实际只分析一百来只
    （自选池 + 持仓 + K线库里的历次选股候选 + ETF成分股）。全存下来
    一年要 0.64 GB，其中 99% 永远不会被读到 —— 存这些没有意义。

    K线库是自动扩张的：某只标的一旦被分析过就会进库，之后它的指标也
    跟着开始收，不用手工维护名单。

    名单会落库。ETF 成分股要向东财查，那一步失败过一次就会让名单缩水
    几十只，而缩水是完全静默的 —— 实测 7 月因此只收了 147 只（2~6 月
    都是 187 只），ETF 的资金流因子直接变成「无数据」。所以：查全了就
    更新基线，没查全就用基线兜底，绝不让一次抖动改变收集范围。
    """
    global _codes_cache
    import time
    if _codes_cache and time.time() - _codes_cache[1] < _CODES_TTL:
        return (_codes_cache[0], _codes_cache[2]) if with_status else _codes_cache[0]

    codes: set[str] = set()
    core: set[str] = set()          # 每天真的要做决策的那些（持仓 + 自选）
    complete = True                 # 所有来源都答上了才算完整
    # K线库：包含自选、持仓和历次被分析过的选股候选
    try:
        from backend.db import get_db
        from backend.engine.bar_store import COLL as BAR_COLL
        db = get_db()
        if db is not None:
            codes |= {str(c).zfill(6) for c in db[BAR_COLL].distinct("code")
                      if str(c).isdigit() and len(str(c)) <= 6}
    except Exception as e:
        logger.debug("读取K线库代码失败: %s", e)
        complete = False
    try:
        from backend.config import get_watchlist
        core |= {str(w.get("code", "")).split(".")[0].zfill(6)
                 for w in get_watchlist() if w.get("code")}
    except Exception:
        complete = False
    try:
        from backend.mysql_db import get_holdings
        core |= {str(h.get("stock_code", "")).zfill(6) for h in get_holdings()
                 if h.get("stock_code")}
    except Exception:
        complete = False
    codes |= core

    # ETF 成分股：展开持仓、自选，以及**最近一期选股候选**里的 ETF。
    #
    # 不能对 K线库里所有 ETF 都展开 —— 选股器历次分析过的候选都在库里，
    # 实测 90 只标的里 85 只形似 ETF，每只查成分股要 8~12 秒，冷启动就是
    # 850 秒（还会顺带把八百多只成分股拉进收集范围）。但「一期候选」是有界
    # 的（15 只左右）：它们才是真要买的那批，成分股资金流只为它们准备。
    # 成分股走东财直连 + Mongo 缓存。
    from backend.engine import company_news
    expand = {c for c in core if is_etf_code(c)}
    cand = _analysis_etf_codes()          # {代码: 名称}
    # 债券/货币/商品期货 ETF 没有股票持仓，东财明细返回空是正常的：跳过展开，
    # 既不算「没查全」，也不再刷那条吓人的告警（511090/511130 就在当期候选里）。
    no_equity = {c for c, name in cand.items() if is_no_equity_etf(name)}
    extra = set(cand) - expand - no_equity
    if extra:
        logger.info("为选股候选 ETF 展开成分股：%d 只（%s）",
                    len(extra), "、".join(sorted(extra)[:8]))
    expand |= extra
    codes |= set(cand)          # 要分析的 ETF 本身也在名单里
    for c in sorted(expand):
        try:
            holds = company_news.etf_constituents(c, top=10)
        except Exception as e:
            logger.warning("展开 %s 成分股失败: %s", c, e)
            complete = False
            continue
        if not holds:
            # 空结果也是没查到，不能当成「这只没成分股」。这条必须显眼：
            # 它静默发生过一次，结果是 7 月整月的 ETF 资金流因子消失。
            logger.warning("取不到 %s 的成分股，该 ETF 的资金流因子将缺失", c)
            complete = False
            continue
        codes |= {str(h["code"]).zfill(6) for h in holds
                  if str(h.get("code", "")).isdigit()}

    codes.discard("000000")
    base = _baseline()
    if complete:
        # 查全了：以这次结果为准，落库成新基线（此时才允许缩小）
        _save_baseline(codes)
    elif base - codes:
        # 没查全：用基线补上缺的，别让一次抖动缩小收集范围
        logger.warning("关注名单未查全，用基线补回 %d 只", len(base - codes))
        codes |= base
    _codes_cache = (codes, time.time(), complete)
    logger.log(logging.INFO if complete else logging.WARNING,
               "指标汇集范围：%d 只标的（%s）",
               len(codes), "完整" if complete else "不完整，本次不清理旧数据")
    return (codes, complete) if with_status else codes


def _fetch_day(api: str, date: str, kind: str = "") -> list[dict]:
    """按交易日拉全市场，只保留关注的标的。

    批量取仍然是 1 次调用（比按标的逐个取省两个数量级），过滤只发生在
    落库前 —— 省的是硬盘，不是请求数。

    数据全部走 Tushare 官方。第三方中转已于 2026-08 移除（两家 token
    过期且不再续），官方给不够就直接报错，不拿残缺数据冒充完整数据。
    """
    from backend.engine import metrics_store, tushare_pro
    params = {"trade_date": date.replace("-", "")}
    floor = metrics_store.MIN_ROWS.get(kind, MIN_MARKET_ROWS)
    rows: list[dict] = []
    got_official = False
    if tushare_pro.enabled():
        try:
            rows = tushare_pro.call(api, params)
            got_official = True
        except Exception as e:
            logger.debug("官方 %s %s 失败: %s", api, date, str(e)[:80])
    # floor 为 0 的类别（停牌）只要官方答应过就采用，哪怕是空的 ——
    # 「今天没有停牌股」和「没取到数据」必须区分开。
    if not (got_official and len(rows) >= floor):
        raise RuntimeError(
            f"{api}: 官方未返回足够数据（{len(rows)} 行，要求 {floor}）")
    keep = relevant_codes()
    if not keep:
        _RAW_MARKET[kind] = len(rows)
        return rows
    kept = [r for r in rows
            if str(r.get("ts_code") or "").split(".")[0].zfill(6) in keep]
    # 上游到底回了多少行，过滤前先记下来：过滤后为 0 只说明「关注名单里没有」，
    # 不代表数据源没应答（2026-10-24 就是被这个混淆误导过一次）。
    _RAW_MARKET[kind] = len(rows)
    return kept


def ingest_suspend_today(day: str | None = None) -> dict:
    """盘前单独拉一次「今天哪些标的停牌」。

    15:25 的数据阶段抓的是上一个交易日（PE/资金流当天还没发布），但停牌名单
    当天开盘前就有 —— 实测 suspend_d(trade_date=20261023) 在 10-23 当天返回 8
    行。不单独拉这一枪，盘前用的就是昨天的名单：今天停牌的标的照样会被买进或
    卖出，停牌保护等于按旧名单在工作。
    """
    from backend.engine import metrics_store
    from backend.engine.trade_calendar import is_trading_day

    d = day or datetime.now().strftime("%Y-%m-%d")
    if not is_trading_day(d):
        return {"skipped": True, "date": d, "reason": "非交易日"}
    try:
        rows = _fetch_day("suspend_d", d, "suspend")
    except Exception as e:
        logger.warning("当日停牌名单抓取失败 %s: %s", d, str(e)[:80])
        return {"date": d, "ok": False, "error": str(e)[:120]}
    n = metrics_store.save("suspend", rows, src="tushare")
    raw = _RAW_MARKET.get("suspend", len(rows))
    _record_suspend_fetch(d, raw, n)
    logger.info("当日停牌名单 %s：上游 %d 条，关注名单 %d 条", d, raw, n)
    return {"date": d, "ok": True, "取到": raw, "关注": len(rows), "入库": n}


def _record_suspend_fetch(day: str, fetched: int, stored: int) -> None:
    """记下「停牌数据源在这一天确实被问过、并且回来了多少」。

    2026-10-24 实测：`suspend_d(trade_date=20261022)` 全市场返回 8 行，
    但关注名单（ETF + 两只自选股）里没人停牌 → 入库 0 行。而
    `tradability.status()` 用「库里有几行」判断保护是否在工作，于是把
    「今天没人停牌」误报成「停牌保护未生效」，还写进了台账 warnings。
    这里把拉取结果落一条标记，让判断依据变成「数据源是否真的应答」。
    """
    try:
        from backend.db import get_db
        get_db()["market_meta"].update_one(
            {"_id": SUSPEND_FETCH_ID},
            {"$set": {"date": day, "fetched": int(fetched),
                      "stored": int(stored),
                      "at": datetime.now().isoformat(timespec="seconds")}},
            upsert=True)
    except Exception as e:
        logger.debug("停牌拉取标记写入失败: %s", e)


def ingest_day(date: str | None = None) -> dict:
    """收一个交易日的全部指标。"""
    from backend.engine import metrics_store
    from backend.engine.trade_calendar import is_trading_day

    d = date or datetime.now().strftime("%Y-%m-%d")
    if not is_trading_day(d):
        return {"skipped": True, "date": d, "reason": "非交易日"}

    out = {"date": d}
    errors = []
    empty = []
    for kind, api in APIS.items():
        try:
            rows = _fetch_day(api, d, kind)
        except Exception as e:
            out[kind] = {"error": str(e)[:90]}
            errors.append(f"{kind} 拉取失败: {str(e)[:60]}")
            continue
        n = metrics_store.save(kind, rows, src="tushare")
        out[kind] = {"取到": len(rows), "入库": n}
        if kind == "suspend":
            _record_suspend_fetch(d, _RAW_MARKET.get(kind, len(rows)), n)
        # 停牌允许 0 行（今天没人停牌是正常的），其余类别 0 行就是没数据
        if n == 0 and kind != "suspend":
            empty.append(kind)
        time.sleep(THROTTLE)

    # 三个类别全挂在指标库上都不会抛异常，阶段却会显示 succeeded ——
    # 以前台账里只剩一个 {"date": ...}，看不出任何异常（见 _brief 的修复）。
    if errors:
        out["ok"] = False
        out["error"] = "；".join(errors)[:200]
    elif empty:
        out["ok"] = False
        out["error"] = (f"{'、'.join(empty)} 一行都没入库"
                        f"（上游返回空或全是关注名单外的标的）")
    else:
        out["ok"] = True
    # 覆盖率：fund_flow / basic 都是 Tushare 个股口径，ETF 永远不会出现在
    # 返回里。关注名单里 369 只有 366 只是 ETF，于是每天「取到 2 入库 2」也
    # 判 succeeded —— 台账上完全看不出 99% 的标的没有任何指标。ETF 的资金流
    # 靠成分股加权（fund_flow._etf_flow_from_constituents），所以这里只拿
    # 非 ETF 标的当分母。
    coverage: dict[str, dict] = {}
    try:
        universe = {c for c in relevant_codes() if not is_etf_code(c)}
        for kind in ("fund_flow", "basic"):
            item = out.get(kind)
            if not isinstance(item, dict) or "入库" not in item:
                continue
            got = int(item["入库"])
            coverage[kind] = {"stored": got, "expected": len(universe)}
            if universe and got < len(universe) * 0.5:
                out.setdefault("warnings", []).append(
                    f"{kind} 只覆盖 {got}/{len(universe)} 只个股"
                    f"（ETF 不在 Tushare 个股口径内，其资金流靠成分股加权）")
    except Exception as e:
        logger.debug("指标覆盖率统计失败: %s", e)
    if coverage:
        out["coverage"] = coverage
    if out["ok"]:
        logger.info("指标汇集完成 %s: %s", d,
                    {k: v for k, v in out.items()
                     if isinstance(v, dict) and "入库" in v})
    else:
        logger.warning("指标汇集不完整 %s: %s", d, out["error"])
    return out


def _fetch_sse_scale(ds: str):
    """上交所 ETF 份额：STAT_DATE 未发布时向前翻最多 5 天。

    akshare 的原函数对「当天数据未发布」直接抛 KeyError —— 这里自己
    实现并向前回溯，拿到最近一个已发布的统计日期。
    """
    import requests
    import pandas as pd
    day = datetime.strptime(ds, "%Y%m%d")
    for i in range(5):
        d = day - timedelta(days=i)
        try:
            r = requests.get(
                "https://query.sse.com.cn/commonQuery.do",
                params={"isPagination": "true", "pageHelp.pageSize": "10000",
                        "pageHelp.pageNo": "1", "pageHelp.beginPage": "1",
                        "pageHelp.cacheSize": "1", "pageHelp.endPage": "1",
                        "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L",
                        "STAT_DATE": d.strftime("%Y-%m-%d")},
                headers={"Referer": "https://www.sse.com.cn/",
                         "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
                timeout=30)
            result = (r.json() or {}).get("result") or []
            if not result:
                continue
            df = pd.DataFrame(result)
            if "SEC_CODE" not in df.columns or "TOT_VOL" not in df.columns:
                continue
            out = df.rename(columns={"SEC_CODE": "基金代码",
                                     "TOT_VOL": "基金份额",
                                     "STAT_DATE": "统计日期"})
            out["_src_date"] = d.strftime("%Y%m%d")
            return out
        except Exception as e:
            logger.debug("SSE 份额 %s 失败: %s", d.date(), str(e)[:60])
    return None


def _fetch_szse_scale():
    """深交所 ETF 份额：akshare 在 pandas 2.x 下 read_excel(bytes) 会炸，
    用 BytesIO 包一层。"""
    import io
    import requests
    import pandas as pd
    try:
        r = requests.get(
            "https://fund.szse.cn/api/report/ShowReport",
            params={"SHOWTYPE": "xlsx", "CATALOGID": "1000_lf",
                    "TABKEY": "tab1", "random": "0.0761"},
            headers={"Referer": "https://fund.szse.cn/marketdata/fundslist/index.html",
                     "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            timeout=30)
        df = pd.read_excel(io.BytesIO(r.content), engine="openpyxl",
                           dtype={"基金代码": str})
        if "基金代码" not in df.columns:
            return None
        return df.rename(columns={"当前规模(份)": "基金份额"})
    except Exception as e:
        logger.info("SZSE 份额拉取失败: %s", str(e)[:100])
        return None


def _share_rows_from(df, ds: str) -> list[dict]:
    """把交易所份额表整理成 daily_metrics 的行（日期优先取表里的统计日期）。"""
    rows: list[dict] = []
    for _, r in df.iterrows():
        code = str(r.get("基金代码") or "").split(".")[0].zfill(6)
        if not code.isdigit() or code == "000000":
            continue
        try:
            share = float(str(r.get("基金份额") or "").replace(",", ""))
        except (TypeError, ValueError):
            continue
        if share <= 0:
            continue
        d = str(r.get("_src_date") or ds)
        raw = str(r.get("统计日期") or "").replace("-", "")[:8]
        if len(raw) == 8:
            d = raw.replace(raw, f"{raw[:4]}-{raw[4:6]}-{raw[6:]}")
        rows.append({"ts_code": code, "trade_date": d, "share": share})
    return rows


def ingest_etf_share(date: str | None = None) -> dict:
    """ETF 份额：上交所 + 深交所各一次调用拿回全市场，只留关注标的。

    份额变化是 ETF 自己的真实资金流入（申赎直接改变份额），比个股口径
    的主力资金流更贴 ETF 本体。落 daily_metrics(kind=etf_share)，
    因子按近 20 日份额变化率投票（见 fund_flow.etf_share_signal）。
    """
    ds = (date or datetime.now().strftime("%Y-%m-%d")).replace("-", "")
    rows: list[dict] = []
    errors: list[str] = []
    for fetcher, label in ((_fetch_sse_scale, "sse"),
                           (_fetch_szse_scale, "szse")):
        try:
            df = fetcher(ds) if label == "sse" else fetcher()
        except Exception as e:
            errors.append(f"{label}: {str(e)[:80]}")
            logger.warning("ETF份额 %s 拉取失败: %s", label, str(e)[:80])
            continue
        if df is None or df.empty:
            continue
        rows.extend(_share_rows_from(df, ds))
    if not rows:
        out = {"取到": 0, "入库": 0}
        if errors:
            # 两个交易所都抛异常 → 不是「今天没数据」，是取数坏了。份额因子
            # 会停在旧值上，必须让台账看见（以前这里只 return 0 行，记成功）。
            out["ok"] = False
            out["error"] = ("ETF 份额两个交易所都没取到：" + "；".join(errors))
        else:
            out["reason"] = "两个交易所都返回空（可能当日份额尚未发布）"
        return out
    from backend.engine import metrics_store
    keep = relevant_codes()
    if keep:
        rows = [r for r in rows if r["ts_code"] in keep]
    n = metrics_store.save("etf_share", rows, src="sse_szse")
    out = {"取到": len(rows), "入库": n, "ok": True}
    if errors:
        out["errors"] = errors
    return out


# 份额补全：交易所 15:25 只发布了一半（2026-10-26 实测 173/361），而份额
# 变化因子要看 20 个交易日，缺口会把窗口拉长、把变化率算歪。15:25 那次抓完，
# 第二天早上数据已经齐了 —— 由 07:30 的日历刷新补一次（深交所接口没有日期
# 参数、只能拿最新快照，所以这里补的是上交所那一半；深交所的次日会随快照落到新日期）。
ETF_SHARE_CATCHUP_DAYS = 3
ETF_SHARE_MIN_RATIO = 0.8


def _etf_share_day_counts(limit_days: int = 10) -> dict:
    """最近几天各自存了多少条 ETF 份额（按日期倒序）."""
    from backend.engine import metrics_store
    c = metrics_store._coll()
    if c is None:
        return {}
    try:
        rows = c.aggregate([
            {"$match": {"kind": "etf_share"}},
            {"$group": {"_id": "$date", "n": {"$sum": 1}}},
            {"$sort": {"_id": -1}},
            {"$limit": limit_days},
        ])
        return {str(r["_id"]): int(r["n"]) for r in rows if r.get("_id")}
    except Exception as e:
        logger.debug("读取 ETF 份额日期分布失败: %s", e)
        return {}


def catchup_etf_share(days: int = ETF_SHARE_CATCHUP_DAYS) -> dict:
    """把最近几天「只发布了一半」的 ETF 份额补全。

    判据：某天的条数 < 最近最全那天的 80% → 认为交易所当天发布不全。
    今天的跳过（15:25 刚抓，等明天再补），避免把半天的数据反复写。
    """
    from backend.engine import metrics_store
    counts = _etf_share_day_counts(limit_days=days + 5)
    if not counts:
        return {"checked": 0, "filled": [], "ok": True}
    full = max(counts.values())
    today = datetime.now().strftime("%Y-%m-%d")
    filled: list[dict] = []
    for d in sorted(counts, reverse=True)[:days]:
        if d == today:
            continue
        before = counts[d]
        if before >= full * ETF_SHARE_MIN_RATIO:
            continue
        try:
            df = _fetch_sse_scale(d.replace("-", ""))
        except Exception as e:
            logger.warning("ETF 份额补全 %s 失败: %s", d, str(e)[:80])
            filled.append({"date": d, "before": before, "added": 0,
                           "error": str(e)[:120]})
            continue
        if df is None or getattr(df, "empty", True):
            filled.append({"date": d, "before": before, "added": 0,
                           "error": "上交所当日无数据"})
            continue
        rows = _share_rows_from(df, d.replace("-", ""))
        keep = relevant_codes()
        if keep:
            rows = [r for r in rows if r["ts_code"] in keep]
        n = metrics_store.save("etf_share", rows, src="sse_catchup")
        filled.append({"date": d, "before": before, "after": before + n,
                       "added": n})
        logger.info("ETF 份额补全 %s：%d → %d", d, before, before + n)
    return {"checked": len(counts), "filled": filled, "ok": True}


def backfill(days: int = 180, kinds: list[str] | None = None,
             force: bool = False) -> dict:
    """回填历史。

    回测的资金流因子一直是中性的 —— 没有历史。回填一次就能用上，之后
    每天增量。180 个自然日约 120 个交易日，按 0.35s 节流约 1.5 分钟。

    force：跳过「这天收过了吗」的判断，整段重收。

    什么时候需要它：**关注范围扩大之后**。完整性探针只看一只标的
    （PROBE），它对老日期是齐的，于是整天被跳过 —— 新加进来的标的
    （比如 ETF 成分股刚能解析出来）在那些日期就永远补不上。实测泸州老窖
    这批成分股的 07-30 行还停留在只有大单字段的老格式，算不出成交额，
    导致酒ETF 的成分股加权凑不够 3 只。
    """
    from backend.engine import metrics_store
    from backend.engine.trade_calendar import is_trading_day

    kinds = kinds or BACKFILL_KINDS
    today = datetime.now()
    done = {k: {"days": 0, "rows": 0, "跳过": 0} for k in kinds}
    errors: list[str] = []
    streak = 0                 # 连续失败数。个别天取不到很正常，别为此中止整轮

    # 判据：这一天在「当前关注名单」里是否已经齐了。
    # 以前看的是单个探针标的（PROBE）—— 探针在老日期上是齐的，于是关注范围
    # 扩大之后新标的在这些日期被永久跳过（2026-10 把 ETF 成分股并进来之后，
    # chip 只有 2/63 只标的能算出筹码，就是这条导致的）。
    try:
        expected = [c for c in relevant_codes() if not is_etf_code(c)]
    except Exception as e:
        logger.warning("回填取关注名单失败，退回探针判据: %s", e)
        expected = []
    need = max(1, (len(expected) * 9 + 9) // 10) if expected else 0

    for i in range(days):
        d = (today - timedelta(days=i)).strftime("%Y-%m-%d")
        if not is_trading_day(d):
            continue
        for kind in kinds:
            # 已经收全就跳过，回填可以中断后重跑。判据是「关注名单里有几行」，
            # 而不是「探针有没有这条」—— KINDS 加过字段之后老行是残缺的，光看
            # 有没有行会把它们当成已完成，那些天就永远补不上。
            covered = (metrics_store.day_coverage(kind, d, expected)
                       if expected else 0)
            if not force:
                if need and covered >= need:
                    continue
                # 拿不到关注范围时才退回老口径：探针齐了就算齐
                if not need and metrics_store.complete(
                        kind, metrics_store.get(kind, PROBE, d, max_gap_days=0)):
                    continue
            try:
                rows = _fetch_day(APIS[kind], d, kind)
            except Exception as e:
                # 某天取不到（含判定为截断）就跳过这天，留着下次重跑再补 ——
                # 宁可缺一天，也不要往库里塞一天残缺数据冒充完整。
                errors.append(f"{d} {kind}: {str(e)[:60]}")
                done[kind]["跳过"] += 1
                streak += 1
                if streak >= 10:
                    logger.warning("回填连续 %d 天失败，中止", streak)
                    return {"stopped": True, "done": done, "errors": errors[-5:]}
                time.sleep(THROTTLE)
                continue
            streak = 0
            n = metrics_store.save(kind, rows, src="tushare")
            done[kind]["days"] += 1
            done[kind]["rows"] += n
            time.sleep(THROTTLE)

    logger.info("指标回填完成：%s", done)
    return {"done": done, "errors": errors[-5:], **metrics_store.stats()}
