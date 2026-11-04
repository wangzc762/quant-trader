"""每日指标落库（资金流、筹码分布）。

为什么要自己存
────────────
回测里的资金流因子一直是中性的 —— 历史数据只有东财给，一被限流就没了。
而这些接口按交易日批量取的话，一次调用能拿回全市场 5000+ 行，攒历史的
成本极低：每天 1 次调用。

存下来之后：
- 回测从库里读，不再依赖任何源当天在不在
- 数据是自己的，不受权限变动、限流、账号状态影响
- 和 K线库、新闻库是同一个套路

来源标记
────────
每条都记 src。这些是数值数据，会进因子评分 —— 万一某天发现某个源的数
不对，得能查出哪些数据受影响、影响到哪个时间段。
"""
from __future__ import annotations

import bisect
import logging
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

COLL = "daily_metrics"
_index_ready = False
# 实时路径的最大容忍：指标是盘后采集的，次日早上就该有最新一日；
# 跨周末给到 4 天。超过这个滞后还拿去投票，就是拿「上周的资金流」当今天的证据。
MAX_LIVE_AGE_DAYS = 4

# 各类指标要留下的字段（原始返回几十列，只留用得上的）
KINDS = {
    # 大中小单买卖额全存，主力净占比由它们现算。
    #
    # 刻意不存 net_mf_amount —— 该字段与同一行的分项自相矛盾，实测：
    #   601398  分项算出主力净额 -1.65亿，net_mf_amount 却是 +9.73亿（符号都反）
    #   600519  分项 -0.07亿，net_mf_amount +15.86亿
    # 而分项本身经得起两道独立检验：sum(buy_*) == sum(sell_*) 分毫不差，
    # 且等于当日成交额（与K线库吻合到 0.03%）。所以信分项，不信那个字段。
    # 存下来只会诱使以后又去读它。
    "fund_flow": ("buy_elg_amount", "buy_lg_amount", "buy_md_amount", "buy_sm_amount",
                  "sell_elg_amount", "sell_lg_amount", "sell_md_amount", "sell_sm_amount"),
    "chip": ("winner_rate", "cost_5pct", "cost_15pct", "cost_50pct",
             "cost_85pct", "cost_95pct", "weight_avg"),
    # 停牌：停牌股照样能算出八个因子、照样给买入建议，到下单那一步才发现
    # 挂不进去。卖出同样挂不进去 —— 止损信号更要早知道。
    "suspend": ("suspend_type",),
    # ETF 份额：申赎直接改变份额，是 ETF 自己的真实资金流入（比个股口径
    # 的主力资金流更贴 ETF 本体）。上交所+深交所各一次调用拿回全市场。
    "etf_share": ("share",),
    # 估值：选股时的硬过滤。技术因子看不见「这只 PE 三百倍」。
    "basic": ("pe", "pe_ttm", "pb", "ps_ttm", "dv_ttm",
              "total_mv", "circ_mv", "turnover_rate", "volume_ratio"),
}

# 不做数值转换的字段。suspend_type 是 'S'/'R' 这样的枚举，
# float() 会把它整行丢掉而且毫无提示。
TEXT_FIELDS = {"suspend_type"}

# 全市场批量取的行数下限，低于它判定为截断结果。
# suspend 是 0 —— 没有任何股票停牌的交易日是完全正常的，拿 1000 去卡
# 会把每一个正常日都当成上游故障。
MIN_ROWS = {"fund_flow": 1000, "chip": 1000, "basic": 1000, "suspend": 0,
            "etf_share": 0}

# 算得出结果最少需要哪些字段。回填据此判断某天是不是真的收全了 ——
# 只看「这天有没有行」是不够的：KINDS 改过之后老行会缺字段，
# 缺了就永远算不出来，而回填还以为这天已经收过了。
REQUIRED = {
    "fund_flow": KINDS["fund_flow"],          # 八项缺一档就算不出成交额
    "chip": ("winner_rate", "cost_50pct"),
    "suspend": ("suspend_type",),
    "basic": ("pe_ttm", "pb"),
    "etf_share": ("share",),
}


def complete(kind: str, row: dict | None) -> bool:
    return bool(row) and all(f in row for f in REQUIRED.get(kind, ()))


def _coll():
    from backend.db import get_db
    db = get_db()
    if db is None:
        return None
    global _index_ready
    c = db[COLL]
    if not _index_ready:
        try:
            c.create_index([("kind", 1), ("code", 1), ("date", 1)])
            c.create_index([("kind", 1), ("date", -1)])
            _index_ready = True
        except Exception as e:
            logger.debug("daily_metrics 建索引失败: %s", e)
    return c


def _norm_code(code) -> str:
    return str(code).split(".")[0].zfill(6)


def _norm_date(d) -> str:
    s = str(d or "")[:10]
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}" if len(s) == 8 and "-" not in s else s


# ── 历史读数缓存 ─────────────────────────────────────────────────────────────
# 回测按「标的 × 日期」反复调 `get(kind, code, as_of_date)`：cProfile 实测
# 5052 次调用、累计 5.2s，全花在每次一条
#   find({kind, code, date <= as_of}).sort(date, -1).limit(1)
# 上。而单个标的的历史行只有几百条 —— 一次取回、之后在内存里 bisect，整条
# 路径的耗时就从「一次 Mongo 往返」掉到接近 0。
#
# 只服务历史路径（as_of_date 非空）。实时路径（as_of_date=None）必须看库里
# 最新的一条来判新鲜度（is_live_stale）：拿缓存喂它，停更的数据就会被当成
# 「今天还有数据」继续投票 —— 那正是「拿上周的资金流当今天的证据」。
#
# 淘汰用 LRU 而不是 FIFO，理由是访问模式：回测是「把一只标的的整段日期跑完、
# 再换下一只」，同一标的会在几秒内被查上几百次。LRU 保住「正在跑的那一批」；
# FIFO 淘汰的是最早写入的，而它很可能正是这批里还在被反复查询的那只 —— 一次
# 全市场扫描（512 只以上）就会把热门池整个冲掉，缓存等于白建。dict 的
# move_to_end 是 O(1)，相对一次 Mongo 往返可以忽略。
_ROWS_CACHE_TTL = 300.0   # 秒。回测一批标的通常几分钟跑完；再长，回填/清理
                          # 删掉的行就会在这段时间里继续被读到。
_ROWS_CACHE_MAX = 512     # 条 (kind, code)。关注名单约 100 只 × 几个 kind，
                          # 再给全市场回测留出余量。
_ROWS_LIMIT = 5000        # 单标的行数上限（约 20 年交易日），倒序取最新的
                          # 一批：防止历史库异常膨胀时把整段读进内存。

_rows_cache: "OrderedDict[tuple[str, str], tuple[list[dict], float]]" = OrderedDict()

# ── 股票池快照 ──────────────────────────────────────────────────────────────
# 512 条的 LRU 装得下「最近查过的一批标的」，装不下「本次回测的全部标的」：
# 277 只 3 年回测里 193 只 ETF 会展开出数千个成分股 code，池内标的（每只约
# 726 行）被反复挤出重取，实测 miss=20470。60 只插桩无淘汰时 miss 恰好等于
# 唯一 key 数 —— 缓存本身没坏，只是容量不够。
#
# 快照按「本次回测的 universe」整体装入：`preload()` 一次 find({$in: codes})
# 取回全部行、按 code 分好组，随后整段回测都是内存命中。它刻意不受 TTL 与
# LRU 约束（那正是它存在的理由），正确性交给 `reset_metrics_cache()` 与
# `_cache_drop()` 保证 —— 写库之后必须让快照一起失效，否则 save → get 复查
# 会读到写之前的旧行。
_snapshot: "dict[tuple[str, str], list[dict]]" = {}

# 一把锁同时保护 _rows_cache、_snapshot 与 _cache_stats：三者都只在极短的
# 临界区里改，且持锁期间不做任何 I/O，没有锁序问题。读库放在锁外，慢查询
# 不会堵住命中。
_cache_lock = threading.Lock()
_cache_stats = {"hit": 0, "miss": 0}


def cache_stats() -> dict:
    """历史行缓存的计数快照（副本）。

    键：hit（命中）、miss（回库）、snapshot_codes（快照里的标的数）。
    hit/miss 的口径不变：快照命中同样记一次 hit，不回库。
    """
    with _cache_lock:
        stats = dict(_cache_stats)
        stats["snapshot_codes"] = len(_snapshot)
        return stats


def reset_metrics_cache() -> None:
    """清空历史行缓存与股票池快照，并把计数归零。"""
    with _cache_lock:
        _rows_cache.clear()
        _snapshot.clear()
        _cache_stats["hit"] = 0
        _cache_stats["miss"] = 0


def _cache_drop(kind: str, codes) -> None:
    """写库之后让这些标的的历史行缓存与快照失效。

    不失效的话「save 之后立刻 get」会读到写之前的那份（最多 TTL 那么久）。
    回填正是 save → 再用 get 复查的循环，而 get 的 gap 判定又完全依赖读到的
    行，读到旧行会把刚写进去的那天当成「还没有」。快照不吃 TTL，漏删的话
    旧行会一直复活到下一次 reset 为止。
    """
    with _cache_lock:
        for code in codes:
            key = (kind, _norm_code(code))
            _rows_cache.pop(key, None)
            _snapshot.pop(key, None)


def preload(kind: str, codes, coll=None) -> dict:
    """把股票池的历史行一次取回，按 code 分组写进快照。

    与 `_rows_for()` 的「查一只、缓一只」不同，这里假定「这次要用的就是这些
    标的」：一条 `find({"kind": kind, "code": {"$in": ...}})` 取回全部行，按
    code 分组后放进 `_snapshot`；之后 `_rows_for()` 对每个 code 都直接命中，
    既不会再回库，也不会被 LRU 挤掉。

    - codes 先按 `_norm_code()` 归一、去重（保持首次出现的顺序）；
    - 每只标的最多留 `_ROWS_LIMIT` 行，且与按需路径同口径只留最新的那批；
      行按 date 升序（`get()` 的 bisect 要求升序）；
    - 查库异常 / Mongo 不可用（`_coll()` 返回 None 或抛异常）时返回全 0，
      **不抛异常也不写快照** —— 一次连接抖动不能被当成「这些标的没有历史」，
      否则整段回测会静默地少掉它们；
    - 查库在锁外，写快照在锁内一次完成：慢查询不堵命中，也没有半截状态。

    返回 `{"codes": 标的数, "rows": 行数}`。库里没有数据的标的也会占一个 key
    （空列表）—— 这样 `get()` 对它同样是一次命中，而不是每查一次回一次库。
    """
    normed: list[str] = []
    seen: set[str] = set()
    for code in codes or ():
        text = _norm_code(code)
        if text in seen:
            continue
        seen.add(text)
        normed.append(text)
    if not normed:
        return {"codes": 0, "rows": 0}

    try:
        c = coll if coll is not None else _coll()
        if c is None:
            return {"codes": 0, "rows": 0}
        rows = list(c.find({"kind": kind, "code": {"$in": normed}}, {"_id": 0})
                    .sort([("code", 1), ("date", 1)]))
    except Exception as e:
        logger.debug("预载 daily_metrics 失败 %s: %s", kind, e)
        return {"codes": 0, "rows": 0}

    grouped: dict[str, list[dict]] = {code: [] for code in normed}
    for row in rows:
        if not isinstance(row, dict):
            continue
        bucket = grouped.get(_norm_code(row.get("code") or ""))
        if bucket is not None:              # 只收本次点名的标的
            bucket.append(row)

    total = 0
    for bucket in grouped.values():
        # 与 `_rows_for()` 一样，不信任库里/驱动返回的顺序。
        bucket.sort(key=lambda r: _norm_date(r.get("date")))
        if len(bucket) > _ROWS_LIMIT:
            del bucket[:-_ROWS_LIMIT]       # 只留最新的，与按需路径同口径
        total += len(bucket)

    with _cache_lock:
        for code, bucket in grouped.items():
            _snapshot[(kind, code)] = bucket
    return {"codes": len(grouped), "rows": total}


def _rows_for(kind: str, code: str, coll=None) -> list[dict]:
    """某标的的全部历史行，按 date 升序；先快照、后 LRU（TTL + 容量上限）。

    投影 {"_id": 0}：ObjectId 不该跟着数据进业务层。
    查询失败返回 [] 且**不写缓存** —— 一次 Mongo 抖动不能被当成「这只标的
    没有历史」缓存 5 分钟，否则这段时间里回测会静默地少掉一只标的。

    返回缓存里那份 list 本身，调用方只读；`get` 会再 dict() 一份给业务层。
    """
    key = (kind, _norm_code(code))
    now = time.time()
    with _cache_lock:
        snap = _snapshot.get(key)
        if snap is not None:
            # 快照是整池预载的：不吃 TTL、不参与 LRU，命中就记一次 hit。
            _cache_stats["hit"] += 1
            return snap
        ent = _rows_cache.get(key)
        if ent is not None and now - ent[1] < _ROWS_CACHE_TTL:
            _rows_cache.move_to_end(key)
            _cache_stats["hit"] += 1
            return ent[0]
        if ent is not None:
            _rows_cache.pop(key, None)          # 过期的不再留着占位
        _cache_stats["miss"] += 1
    c = coll if coll is not None else _coll()
    if c is None:
        return []
    try:
        cur = (c.find({"kind": kind, "code": key[1]}, {"_id": 0})
               .sort("date", -1).limit(_ROWS_LIMIT))
        rows = list(cur)
    except Exception as e:
        logger.debug("读取 daily_metrics 失败: %s", e)
        return []
    # 不论库里/驱动返回什么顺序，bisect 都要求升序，这里统一排一次。
    rows.sort(key=lambda r: _norm_date(r.get("date")))
    with _cache_lock:
        _rows_cache[key] = (rows, now)
        _rows_cache.move_to_end(key)
        while len(_rows_cache) > _ROWS_CACHE_MAX:
            _rows_cache.popitem(last=False)     # 淘汰最久未使用的
    return rows


def save(kind: str, rows: list[dict], src: str = "") -> int:
    """写入某类指标。rows 需含 ts_code/trade_date 或 code/date。"""
    c = _coll()
    if c is None or not rows or kind not in KINDS:
        return 0
    from pymongo import UpdateOne
    fields = KINDS[kind]
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ops = []
    touched = set()
    for r in rows:
        code = _norm_code(r.get("ts_code") or r.get("code") or "")
        date = _norm_date(r.get("trade_date") or r.get("date") or "")
        if not code or code == "000000" or not date:
            continue
        doc = {"kind": kind, "code": code, "date": date, "src": src,
               "updated_at": now}
        has = False
        for f in fields:
            v = r.get(f)
            if v is None or v != v:          # None / NaN
                continue
            if f in TEXT_FIELDS:
                s = str(v).strip()
                if s:
                    doc[f] = s
                    has = True
                continue
            try:
                doc[f] = float(v)
                has = True
            except (TypeError, ValueError):
                continue
        if not has:
            continue
        ops.append(UpdateOne({"_id": f"{kind}_{code}_{date}"},
                             {"$set": doc}, upsert=True))
        touched.add(code)
    if not ops:
        return 0
    try:
        r = c.bulk_write(ops, ordered=False)
        n = (r.upserted_count or 0) + (r.modified_count or 0)
    except Exception as e:
        logger.warning("写入 daily_metrics 失败 %s: %s", kind, e)
        n = 0
    # 写后失效（失败也失效）：让下一次历史读到刚写的行，而不是写之前那份。
    _cache_drop(kind, touched)
    return n


def live_age_days(date_str) -> int:
    """指标日期相对「最近一个已收盘交易日」落后多少天。

    用已收盘交易日做基准而不是自然日：盘中/周末时基准不动，不会因为
    「今天还没收盘」就把昨天的数据误判成过期。
    """
    ref = None
    try:
        from backend.engine import trade_calendar
        ref = trade_calendar.last_settled_trading_day()
    except Exception:
        ref = None
    ref = ref or datetime.now().strftime("%Y-%m-%d")
    try:
        return (datetime.strptime(ref, "%Y-%m-%d")
                - datetime.strptime(_norm_date(date_str), "%Y-%m-%d")).days
    except Exception:
        return 10 ** 6


def is_live_stale(date_str) -> bool:
    """实时场景下这份指标是否已经旧到不该继续投票。"""
    return live_age_days(date_str) > MAX_LIVE_AGE_DAYS


def _live_row(c, kind: str, code: str) -> dict | None:
    """实时路径：固定查库取最新一条，并按 is_live_stale 判新鲜度。

    刻意不读缓存。实时投票依赖「库里最新那条到底有多旧」这个事实，缓存会把
    它换成本进程上次看到的旧事实 —— 采集停了也看不出来。
    """
    q = {"kind": kind, "code": _norm_code(code)}
    try:
        rows = list(c.find(q, {"_id": 0}).sort("date", -1).limit(1))
    except Exception as e:
        logger.debug("读取 daily_metrics 失败: %s", e)
        return None
    if not rows:
        return None
    row = rows[0]
    if is_live_stale(row.get("date")):
        logger.info("%s %s 指标最新一日 %s 已落后 %d 天，实时投票时不再采用",
                    kind, code, row.get("date"), live_age_days(row.get("date")))
        return None
    return row


def get(kind: str, code: str, as_of_date: str | None = None,
        max_gap_days: int = 7) -> dict | None:
    """取某标的在某日（或最近一日）的指标。

    max_gap_days：回测请求很早的日期时，库里可能根本没有那段数据。
    拿一条差很远的记录冒充会污染回测，所以超出容忍就返回 None。

    实时（as_of_date=None）也要查新鲜度：采集管道停了一天，库里最新的
    那条就是「上周的数据」，不查就会拿它当今天的证据去投票。

    两条路径分开：
    - 有 as_of_date（历史/回测）：走 `_rows_for` 的进程内缓存，该标的的全部
      行只在第一次查时读一次库，之后每次 get 只是一次 bisect。gap 判定用
      找到的那一行算，口径与原来一致。
    - as_of_date 为空（实时）：原样查库 + is_live_stale，不读缓存。
    """
    c = _coll()
    if c is None:
        return None
    if not as_of_date:
        return _live_row(c, kind, code)
    wanted = _norm_date(as_of_date)
    rows = _rows_for(kind, code, c)
    # 按 date 升序，找最后一条 date <= wanted 的；bisect_right 直接给到它后面
    # 那个位置，减一就是所求。key= 只对元素取键，不再另建一份日期列表。
    i = bisect.bisect_right(rows, wanted,
                            key=lambda r: _norm_date(r.get("date"))) - 1
    if i < 0:
        return None
    row = rows[i]
    try:
        gap = (datetime.strptime(wanted, "%Y-%m-%d")
               - datetime.strptime(row["date"], "%Y-%m-%d")).days
        if gap > max_gap_days:
            return None
    except Exception:
        return None
    # 给出副本：缓存里那份要活 5 分钟，调用方顺手改一下就会污染后面所有读取；
    # 而且 get 历来是一次一查、每次拿到新 dict，别在这里偷偷换成共享可变对象。
    return dict(row)


def day_coverage(kind: str, date: str, codes) -> int:
    """这一天在给定关注名单里到底落了多少行。

    回填的判据过去是「探针标的有这行就算这天收完了」，而探针（600519）在
    老日期上一直是齐的 —— 于是关注名单扩大之后（2026-10 把 ETF 成分股并进
    来），新标的在这些日期永远补不上，`chip_ingest` 连 60 天换手率都凑不齐，
    筹码因子对 61/63 只标的直接缺席。判据换成按当前名单点人数。
    """
    c = _coll()
    if c is None:
        return 0
    codes = [_norm_code(x) for x in codes]
    if not codes:
        return 0
    try:
        return c.count_documents({"kind": kind, "date": _norm_date(date),
                                  "code": {"$in": codes}})
    except Exception:
        return 0


def missing_codes(kind: str, date: str, codes) -> list[str]:
    """这一天在名单里缺了哪些标的。

    预检要按名单点名，而不是「探针标的有这行就算齐」：探针（600519）在老
    日期上一直是齐的，但关注名单扩到 62 只之后，昨天的资金流可能只入库了
    探针那两行 —— 阶段照样 succeeded，盘前却拿不到数据。
    """
    c = _coll()
    if c is None:
        return []
    codes = [_norm_code(x) for x in codes]
    if not codes:
        return []
    try:
        have = set(c.distinct("code", {"kind": kind, "date": _norm_date(date),
                                       "code": {"$in": codes}}))
    except Exception:
        return []
    return [x for x in codes if x not in have]


def coverage(kind: str) -> dict:
    c = _coll()
    if c is None:
        return {"available": False}
    try:
        n = c.count_documents({"kind": kind})
        if not n:
            return {"available": True, "rows": 0}
        first = c.find({"kind": kind}, {"date": 1}).sort("date", 1).limit(1)[0]["date"]
        last = c.find({"kind": kind}, {"date": 1}).sort("date", -1).limit(1)[0]["date"]
        return {"available": True, "rows": n, "oldest": first, "newest": last,
                "codes": len(c.distinct("code", {"kind": kind}))}
    except Exception:
        return {"available": False}


def stats() -> dict:
    out = {k: coverage(k) for k in KINDS}
    try:
        from backend.db import get_db
        out["size_mb"] = round(
            get_db().command("collStats", COLL).get("size", 0) / 1024 / 1024, 2)
    except Exception:
        out["size_mb"] = 0.0
    return out


def prune(keep_days: int = 400) -> int:
    """回测最多看一两年，更早的没必要留。"""
    c = _coll()
    if c is None:
        return 0
    cutoff = (datetime.now() - timedelta(days=keep_days)).strftime("%Y-%m-%d")
    try:
        return c.delete_many({"date": {"$lt": cutoff}}).deleted_count
    except Exception:
        return 0


def thin_days(kind: str, ratio: float = 0.5) -> list[tuple[str, int]]:
    """找出「有数据但明显不全」的交易日。

    上游偶尔会把全市场查询截断（实测某天只返回 60 行）。这种天最危险的
    地方不是数据少，而是它看起来像已完成 —— 回填的判据是探针标的在不在，
    截断结果里恰好有探针的话，这天就永远补不上了。

    判据用各天完整行数的中位数，而不是当前关注列表的大小 —— 关注范围
    本来就会随时间变化，拿今天的名单去衡量三个月前的天会误杀。
    """
    c = _coll()
    if c is None or kind not in KINDS:
        return []
    req = REQUIRED.get(kind, ())
    if not req:
        return []
    try:
        rows = c.aggregate([
            {"$match": {"kind": kind, req[-1]: {"$exists": True}}},
            {"$group": {"_id": "$date", "n": {"$sum": 1}}},
        ])
        counts = sorted((r["_id"], r["n"]) for r in rows)
    except Exception as e:
        logger.warning("统计 %s 每日行数失败: %s", kind, e)
        return []
    if len(counts) < 5:
        return []
    ns = sorted(n for _, n in counts)
    floor = ns[len(ns) // 2] * ratio
    return [(d, n) for d, n in counts if n < floor]


def prune_thin_days(kind: str, ratio: float = 0.5) -> int:
    """删掉截断的那些天，让回填下次能重新取。

    删的是可以随时重取的派生数据，且它们本来就算不出完整结果；
    留着反而会挡住补全。
    """
    c = _coll()
    if c is None:
        return 0
    bad = thin_days(kind, ratio)
    if not bad:
        return 0
    logger.info("清理 %s 的 %d 个残缺日：%s", kind, len(bad),
                [d for d, _ in bad[:8]])
    try:
        return c.delete_many({"kind": kind,
                              "date": {"$in": [d for d, _ in bad]}}).deleted_count
    except Exception as e:
        logger.warning("清理残缺日失败: %s", e)
        return 0


def prune_irrelevant() -> int:
    """清掉不在关注范围内的标的。

    批量接口一次返回全市场 5000+ 只，早期版本全存了 —— 4 个月就 192 MB，
    折合一年 0.64 GB，其中 99% 永远不会被读到。
    """
    c = _coll()
    if c is None:
        return 0
    try:
        from backend.engine.metrics_ingest import ever_relevant, relevant_codes
        keep, complete = relevant_codes(with_status=True)
        if not keep:
            return 0
        if not complete:
            # 名单没查全就删「不在名单里的」，等于按一份残缺名单做删除 ——
            # ETF 成分股查失败那次会顺手把它们全删掉。宁可这次不清。
            logger.info("关注名单未查全，跳过本次清理")
            return 0
        # 按「曾经关注过的」删，不是「此刻关注的」。
        #
        # 这个函数是为了挡住全市场 5000 只的倾泻（一年 0.64 GB），不是为了
        # 回收前成分股。ETF 持仓按季调整、自选池会变，按此刻的名单删会让
        # 历史随之抖动 —— 实测一次就删掉 149 只标的、10490 行，而那正是
        # 筹码 IC 分析用的样本。曾经关注过的一共几百只，留着才几 MB。
        keep = keep | ever_relevant()
        return c.delete_many({"code": {"$nin": list(keep)}}).deleted_count
    except Exception as e:
        logger.warning("清理无关标的失败: %s", e)
        return 0
