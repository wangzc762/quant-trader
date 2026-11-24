"""日线 K 线持久化（MongoDB）。

历史日线是不可变数据：1月5日的收盘价今天拉、明年拉都一样。但此前 K 线
只存在进程内存里（1 小时 TTL），后端每次重启（开发期热重载尤其频繁）都
全量重拉，把同一批数据反复请求几百次 —— 这是被行情源限流的根因。

这里落库到 MongoDB：
- 一条文档 = 一个 (代码, 交易日)，`_id` 用 "code_date" 天然去重
- 读库优先；只有缺口才走网络，且只补缺的那一段
- 当日 K 线盘中会变，用 upsert 覆盖即可
- 只写「真的变了」的行：逐行与库里比对，数值/来源/定稿标记都没变的行直接跳过

为什么只写变化的行（2026-11-06）：盘后 warmup 会把三年历史整段重拉一遍。以前
每一行都无条件 `$set`，于是数值一个都没变的行也照样刷新 `updated_at` —— 生产
15:25 的预热实测改写 1.8 万条历史行，把 Mongo CPU 打到 76%。更麻烦的是
`updated_at` 从此分不清「数据真的变了」还是「只是被重写了一遍」：当天就有一个
回测格子因此被污染成 −61.60%（同一配置单独重跑是 +9.17%）。现在没有变化的行
不发 op、也不刷新 `updated_at`，它才重新能当数据版本号用。

体积参考：单条 131 字节，50 只标的 10 年约 15 MB。
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

# 集合名可用环境变量覆盖：只读实验要能钉在一份**冻结快照**上。
# 为什么需要（2026-11-06 实证）：生产的 `bar_warmup`（15:25）与 `_repair_bars`
# 会在回测跑批期间重写历史日线 —— 当天有 18920 条历史行被改写（13 点 8448 条、
# 15 点 3782 条、17 点 6652 条），于是「同一份参数跑两遍」可能读到两份数据。
# 实验时先 `daily_bars` → `daily_bars_frozen` 服务端复制一次，再用
# `QUANT_BARS_COLLECTION=daily_bars_frozen` 跑批，读数才可横比。
COLL = os.environ.get("QUANT_BARS_COLLECTION") or "daily_bars"
# 实验快照默认拒写（2026-11-20 实测）：`COLL` 是**导入期**常量，回测引擎补数据时
# 照样会调 `save_bars()`，它根本不知道自己写的是哪份集合 —— 于是
# `QUANT_BARS_COLLECTION=daily_bars_frozen` 的跑批把线上行情写进了冻结快照。
# 实测 `daily_bars_frozen` 里已经有 790 份 `date > 2026-11-06` 的行、涉及
# 195 个代码，「同一份数据跑两遍」的横比前提就此失效。快照要写必须显式开门。
LIVE_COLLECTION = "daily_bars"
ALLOW_SNAPSHOT_WRITE_ENV = "QUANT_BARS_ALLOW_SNAPSHOT_WRITE"
_write_warned = False
_COLS = ["date", "open", "high", "low", "close", "volume", "amount"]
_index_ready = False

# 最新数据在几天内就算"新鲜"（覆盖周末+短假，长假会触发一次小增量补齐）
FRESH_DAYS = 4
MIN_BARS = 35            # 指标计算所需最少条数
# 首选源（东财）连续不可用超过这些天，就把整段序列切到兜底源（BaoStock）。
# 否则库存会一直冻在限流那天，每次分析都靠内存合并、重启就得重拉。
REBASE_AFTER_DAYS = 10
# 切换到兜底源时，条数至少要有原库存的这个比例，否则不换。
# BaoStock 的 ETF 历史比东财短很多，换过去会把回测需要的深度砍掉。
REBASE_MIN_DEPTH_RATIO = 0.9


def _coll():
    from backend.db import get_db
    db = get_db()
    if db is None:
        return None
    global _index_ready
    c = db[COLL]
    if not _index_ready:
        try:
            c.create_index([("code", 1), ("date", 1)])
            _index_ready = True
        except Exception as e:
            logger.debug("daily_bars 建索引失败: %s", e)
    return c


def _norm(code: str) -> str:
    return str(code).split(".")[0].zfill(6)


def load_bars(code: str, start: str | None = None, end: str | None = None):
    """从库里读 K 线，返回按日期升序的 DataFrame；无数据返回 None。

    **不返回 `partial=True` 的盘中快照**：因子、筹码、复盘都建立在「已定稿
    日线」上，把盘中写到一半的收盘价/成交额喂进去，算出来的信号没有任何意义
    （2026-10-21 盘中选股就写进过 40 根这种 bar，收盘后还被 `is_fresh` 当成
    最新数据跳过修复）。
    """
    c = _coll()
    if c is None:
        return None
    q = {"code": _norm(code), "partial": {"$ne": True}}
    if start or end:
        rng = {}
        if start:
            rng["$gte"] = start
        if end:
            rng["$lte"] = end
        q["date"] = rng
    try:
        # updated_at 要保留：老数据没有 partial 字段，只能靠写入时间判断定稿。
        rows = list(c.find(q, {"_id": 0, "code": 0, "src": 0}).sort("date", 1))
    except Exception as e:
        logger.warning("读取 daily_bars 失败 %s: %s", code, e)
        return None
    # 老数据没有 `partial` 字段（修复前的盘中写入就是这样），只能靠写入时间判断：
    # 当天、且 updated_at 在收盘之前 → 这根仍是盘中快照，不能当定稿用。
    today = datetime.now().strftime("%Y-%m-%d")
    rows = [d for d in rows if _row_settled(d, today)]
    for d in rows:
        d.pop("updated_at", None)      # 只是判据，不进 DataFrame
    if not rows:
        return None
    import pandas as pd
    df = pd.DataFrame(rows)
    for col in _COLS[1:]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    # 列序对齐网络返回的格式，读库/联网两条路径产出同构 DataFrame
    df = df.reindex(columns=[c for c in _COLS if c in df.columns])
    return df.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)


def _is_partial_bar(date_str: str, now: datetime | None = None) -> bool:
    """这根 K 线是不是「当天盘中」写的（收盘前写的一律不算定稿）。"""
    now = now or datetime.now()
    return str(date_str)[:10] == now.strftime("%Y-%m-%d") and \
        now.strftime("%H:%M:%S") < CLOSE_TIME


def _row_settled(doc: dict, today: str) -> bool:
    """一行 K 线是否已定稿（供读路径使用，兼容没有 `partial` 字段的老数据）。"""
    if doc.get("partial") is True:
        return False
    if str(doc.get("date") or "")[:10] == today:
        at = str(doc.get("updated_at") or "")
        if at[:10] == today and at[11:] and at[11:] < CLOSE_TIME:
            return False
    return True


def _row_changed(old: dict | None, doc: dict) -> bool:
    """库里这一行与准备写入的 doc 是否有实质差异（决定要不要发 op）。

    判定顺序（任何一步不同都算「变了」）：
    1. 库里没有这个日期 → 新行，要写；
    2. `src` 不同 → 要写（来源是复权口径的标记，不能悄悄丢）；
    3. `partial` 不同 → 必须写：盘中写的 True 收盘后要翻成 False，数值可能一模一样；
    4. 任一数值列与库里不同 → 要写；老文档缺这个字段而新数据有，也算不同。

    浮点用精确相等：两边来自同一条行情源，重拉同一段历史必然逐位相同；
    真的因为复权而变化了，那就正该写进去。`updated_at` 不参与比较 ——
    它是被判断的结果，不是判断依据。
    """
    if old is None:
        return True
    if old.get("src") != doc.get("src"):
        return True
    if old.get("partial") != doc.get("partial"):
        return True
    for col in _COLS[1:]:
        new = doc.get(col)
        if col not in old:
            # 老文档没有这个字段：新数据有才算变了（两边都没有则视为相同）。
            if new is not None:
                return True
            continue
        cur = old.get(col)
        if cur is None or new is None:
            if cur is not None or new is not None:
                return True
            continue
        try:
            if float(cur) != float(new):
                return True
        except (TypeError, ValueError):
            return True
    return False


def write_allowed() -> bool:
    """当前集合是否允许写入：线上集合恒放行，其它集合默认拒写。

    只对线上集合放行，是因为 `COLL` 在导入期就定死了：一次
    `QUANT_BARS_COLLECTION=daily_bars_frozen` 的跑批里，进程内再也没有别的
    信号能说明「这是快照」，`save_bars()` 会照常把行情源刚拉的线上数据写进去
    （实测污染 790 行 / 195 个代码）。所以非线上集合先在这里被拦下，真需要
    往里写（例如手工重建快照）就显式设 `QUANT_BARS_ALLOW_SNAPSHOT_WRITE=1`。

    环境变量在**调用时**读，不缓存成模块常量：否则同一进程里先跑只读实验、
    再显式开闸补数据就做不到。告警只打一次，免得回测每写一只标的刷一行。
    """
    if COLL == LIVE_COLLECTION:
        return True                     # 线上集合：连环境变量都不看
    value = os.environ.get(ALLOW_SNAPSHOT_WRITE_ENV)
    if value is not None and value.strip().lower() in ("1", "true", "yes", "on"):
        return True
    global _write_warned
    if not _write_warned:
        _write_warned = True
        logger.warning(
            "当前集合 %s 不是线上集合 %s，已拒写（实验快照应保持冻结）；"
            "如确需写入设 %s=1", COLL, LIVE_COLLECTION, ALLOW_SNAPSHOT_WRITE_ENV)
    return False


def save_bars(code: str, df, src: str = "em") -> int:
    """把 DataFrame 落库（按 code_date upsert，重复写不会产生冗余）。

    非线上集合（实验快照）默认整批拒写并返回 0，见 `write_allowed()`。

    src 记录数据来源（em=东财 / bs=BaoStock）。两家的前复权基准不一样，
    混在一条序列里会留下价格接缝，所以必须存下来以便区分。

    同时标记 `partial`：当天收盘前写的这根，成交额只是「到那一刻为止」的
    累计（实测 000858 的 07-30 那根写于 13:30，成交额比全天少 24%）。
    盘前选股会用上一交易日的已定稿成交额兜底，靠的就是能分辨哪根未定稿；
    收盘后 `warmup` 会把带 `partial` 的那根重抓一遍覆盖掉。

    只写真正变化的行：先读一次该标的已有行，数值/`src`/`partial` 都没变的
    那一行直接跳过，不发 op、也不刷新 `updated_at`。盘中写的那根收盘后即使
    数值相同，也会因为 `partial` 从 True 翻成 False 而被重写。
    """
    if df is None or len(df) == 0 or "date" not in df.columns:
        return 0
    # 闸门放在早退检查之后、_coll() 之前：空写入依旧静默返回 0（不告警），
    # 被拦时连库都不碰 —— 不建索引、不读已有行、不 upsert。
    if not write_allowed():
        return 0
    c = _coll()
    if c is None:
        return 0
    symbol = _norm(code)
    now_dt = datetime.now()
    now = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    from pymongo import UpdateOne

    # 先把这个标的已有的行取一次（只取需要的字段，不取 `_id`），逐行比对。
    # 读失败就退回旧行为：全部写。宁可多写几行，不能因为一次读失败漏写。
    existing = None
    try:
        existing = {str(d.get("date"))[:10]: d for d in c.find(
            {"code": symbol},
            {col: 1 for col in _COLS + ["src", "partial", "updated_at"]})}
    except Exception as e:
        logger.debug("读取 %s 已有日线失败，改为全量写入: %s", symbol, e)
    ops = []
    for _, r in df.iterrows():
        d = str(r.get("date"))[:10]
        if not d:
            continue
        doc = {"code": symbol, "date": d, "src": src, "updated_at": now,
               "partial": _is_partial_bar(d, now_dt)}
        ok = True
        for col in _COLS[1:]:
            v = r.get(col)
            try:
                doc[col] = float(v) if v == v and v is not None else None   # NaN → None
            except Exception:
                doc[col] = None
            if col in ("open", "high", "low", "close") and doc[col] is None:
                ok = False
        if not ok:
            continue
        # 数值、来源、定稿标记全都一样：不发 op，`updated_at` 保持原样。
        if existing is not None and not _row_changed(existing.get(d), doc):
            continue
        ops.append(UpdateOne({"_id": f"{symbol}_{d}"}, {"$set": doc}, upsert=True))
    if not ops:
        return 0
    try:
        res = c.bulk_write(ops, ordered=False)
        return (res.upserted_count or 0) + (res.modified_count or 0)
    except Exception as e:
        logger.warning("写入 daily_bars 失败 %s: %s", code, e)
        return 0


def coverage(code: str) -> tuple[str | None, str | None, int]:
    """返回库里该标的的 (最早日期, 最晚日期, 条数)。"""
    c = _coll()
    if c is None:
        return None, None, 0
    symbol = _norm(code)
    try:
        n = c.count_documents({"code": symbol})
        if not n:
            return None, None, 0
        first = c.find({"code": symbol}, {"date": 1}).sort("date", 1).limit(1)[0]["date"]
        last = c.find({"code": symbol}, {"date": 1}).sort("date", -1).limit(1)[0]["date"]
        return first, last, n
    except Exception:
        return None, None, 0


def first_date(code: str) -> str | None:
    """该标的在库里的最早一根日线（没有数据返回 None）。

    只查一条，给「as_of 早于上市日」的短路用：回测里 20% 的 (代码, 日期)
    落在标的上市之前，若每次都走 `load_bars` + 联网回补，一个 6 个月段能白烧
    500 秒，而这些格子本来就注定 evaluable=False。
    """
    c = _coll()
    if c is None:
        return None
    try:
        doc = c.find({"code": _norm(code)}, {"date": 1}).sort("date", 1).limit(1)[0]
        return str(doc.get("date"))
    except Exception:
        return None


def _unsettled_today(now: datetime | None = None) -> set[str]:
    """今天已落库、但还没定稿的代码集合（一次查询，供预热排优先级）。"""
    c = _coll()
    if c is None:
        return set()
    now = now or datetime.now()
    today = now.strftime("%Y-%m-%d")
    try:
        docs = list(c.find({"date": today},
                           {"code": 1, "partial": 1, "updated_at": 1}))
    except Exception:
        return set()
    out = set()
    for d in docs:
        at = str(d.get("updated_at") or "")
        if d.get("partial") is True or (at and at[11:] < CLOSE_TIME):
            out.add(d.get("code"))
    return out


def _unsettled_latest(code: str) -> bool:
    """库里最新那根是不是「盘中写的、还没定稿」的 K 线。

    为什么不能只看 `is_fresh(last)`：选股在盘中也会读 K 线（qbot 因子会顺手
    把候选落库），那根是 13:19 的价格与累计成交额。`is_fresh` 只看日期，
    于是「今天已有那根」= 新鲜，收盘后的预热跳过它，盘中值就被当成定稿值
    永久留在库里（回测、IC、信号复盘全都会读到）。

    判据两条：新写入的带 `partial` 标记；历史存量没有这个字段，就退回
    「写入时间早于当日收盘」—— 与 `settled_amount` 保持同一口径。
    """
    c = _coll()
    if c is None:
        return False
    try:
        doc = c.find_one({"code": _norm(code)}, sort=[("date", -1)])
    except Exception:
        return False
    if not doc:
        return False
    if doc.get("partial") is True:
        return True
    at = str(doc.get("updated_at") or "")
    d = str(doc.get("date") or "")
    return bool(at[:10] == d and at[11:] < CLOSE_TIME)


# 当日日线的发布截止：盘后 15:25 跑预热时，上游常常只到昨天。缺今天这一根
# 是「还没发布」，不是「补不到」—— 以前两者都记 failed，于是一个正常时序
# 让整条盘后阶段每天都是 partial（2026-10-22 实测 600519/000858）。
BARS_PUBLISH_DEADLINE = (16, 30)


def bars_publish_pending(target: str | None, now: datetime | None = None) -> bool:
    """`target` 这一天的日线，现在是否还处在「尚未发布」的时间窗里。

    与 `_today_bars_pending` 的分工（两者常被混用，2026-10-27 08:20 的
    预检就因此把 10-26 的日线报成「尚未发布」而整段 skipped）：

    - `_today_bars_pending(last_date)`：问「库里停在上一交易日算不算正常」，
      给盘后预热分 `waiting` / `stalled` 用。
    - `bars_publish_pending(target)`：问「`target` 这天到底能不能有数据」。
      盘后 15:25 结算当天时 target 就是今天、还没到 16:30 → 待发布；
      次日 08:20 target 已经是昨天，昨晚就该发布，缺了就是真缺。
    """
    n = now or datetime.now()
    if not target or target != n.strftime("%Y-%m-%d"):
        return False
    if (n.hour, n.minute) >= BARS_PUBLISH_DEADLINE:
        return False
    try:
        from backend.engine import trade_calendar
        return bool(trade_calendar.is_trading_day(target))
    except Exception:
        return False


def _today_bars_pending(last_date: str | None, now: datetime | None = None) -> bool:
    """只差今天这根、且还没到发布截止时间 → 视为「等待发布」。

    判据必须是「上一交易日」而不是「日历日」：`stale_days` 按日历日算，
    于是每周一（以及长假后第一天）库里停在周五的标的都会被算成落后 3 天，
    被判成「该更新却没更新」—— 2026-10-26 15:25 的盘后阶段就因此把
    600519/000858 记成 failed，让整条 post_market_data 变成 partial，
    实际只是「今天的日线还没发布」。
    """
    n = now or datetime.now()
    if (n.hour, n.minute) >= BARS_PUBLISH_DEADLINE:
        return False
    try:
        from backend.engine import trade_calendar
        if not trade_calendar.is_trading_day(n.strftime("%Y-%m-%d")):
            return False
        prev = trade_calendar.last_trading_day(
            (n - timedelta(days=1)).strftime("%Y-%m-%d"))
        if prev:
            return last_date == prev
        # 交易日历不可用时退回旧口径：落后 0~1 个日历日。
        # 必须按传入的 now 算，不能用 stale_days（它取系统时钟，
        # 回放/测试注入的基准日后会让判据漂移）。
        try:
            gap = (n - datetime.strptime(last_date, "%Y-%m-%d")).days
        except Exception:
            return False
        return 0 <= gap <= 1
    except Exception:
        return False


# 数据源分两档。序列必须单一来源（各家复权基准不同，混写会留价格接缝），
# 但只有从「有缺陷的源」升到「完整源」才值得整段重建。
#
# 完整源：qfq 复权，开高低收量额齐全
#   em    东财，默认源
#   sina  新浪，字段与 em 一致
# 有缺陷：
#   tx        腾讯，没有成交额
#   sina_etf  新浪 ETF，不复权，且接口不支持传区间
#   bs        BaoStock，复权基准与东财不同，ETF 历史短得多
#
# em 与 sina 之间不互相重建：两者是否同一复权基准没有验证过
# （想验的时候东财正被封，跨分红日比不了），所以既不混写也不折腾 ——
# 假设等价会污染数据，强行重建则是每次东财恢复都全量重下一遍。
FULL_SRC = {"em", "sina"}


def better_src(new: str | None, old: str | None) -> bool:
    """是否该把库里的基准源从 old 换成 new。"""
    return old not in FULL_SRC and new in FULL_SRC


def stored_src(code: str) -> str | None:
    """库里这只标的的数据来源（看最新那根）。空库返回 None。"""
    c = _coll()
    if c is None:
        return None
    try:
        rows = list(c.find({"code": _norm(code)}, {"src": 1}).sort("date", -1).limit(1))
        return (rows[0].get("src") or "em") if rows else None
    except Exception:
        return None


# 滞后统计最多回看的日历日数。脏日期（例如 1900 年）会让逐日回退空转几万次，
# 给它一个上界；真的超过就说明这个日期不可信，按「算不出」处理而不是猜一个数。
LAG_MAX_LOOKBACK_DAYS = 400


def _lag_days(last_date, settled_day) -> int | None:
    """库里最后一根日线比最近结算日落后几个**交易日**。

    返回 `last_date` → `settled_day` 之间的交易日数（含 `settled_day`、
    不含 `last_date`）：

    - 同日 → 0；`last_date` 在未来 → 也按 0（已最新，不能是负数）
    - 周五 → 下周一 → 1（周末不算交易日）
    - 周四 → 下周一 → 2（跨了周末，但周末只贡献 0 天）

    脏日期（空 / 不可解析 / 格式不对）→ `None`（不是 -1，也不是 0）：
    调用方必须把「算不出」和「滞后 0 天」分开，后者是健康信号。

    纯函数：不读库、不打日志、不改模块状态；唯一的外部依赖是
    `trade_calendar.is_trading_day()`。回退最多 `LAG_MAX_LOOKBACK_DAYS`
    个日历日，超出说明日期不可信，同样返回 `None`（此时连日历都不碰）。
    """
    if not last_date or not settled_day:
        return None
    try:
        last = datetime.strptime(str(last_date)[:10], "%Y-%m-%d").date()
        settled = datetime.strptime(str(settled_day)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError, OverflowError):
        return None
    if last >= settled:
        return 0
    span = (settled - last).days
    if span > LAG_MAX_LOOKBACK_DAYS:
        return None
    try:
        from backend.engine import trade_calendar
        lag = 0
        probe = settled
        for _ in range(span):       # 含 settled、不含 last：迭代次数就是日历跨度
            if trade_calendar.is_trading_day(probe.strftime("%Y-%m-%d")):
                lag += 1
            probe -= timedelta(days=1)
    except Exception:
        return None
    return lag


def _lag_stats(rows, settled_day) -> dict[str, int]:
    """把逐标的滞后汇总成「中位 / p90 / 最大」；一只都算不出时返回 {}。

    分位口径是**最近秩**：`values[min(n-1, round(0.9*(n-1)))]`。用排序后取
    元素而不是插值，是因为调用方要的是整数天，「4.4 个交易日」这种粒度
    不存在。中位数在偶数个时按同一口径取中间偏上（`values[n // 2]`），
    与仓库既有 `basis_matches()` 的中位取法一致。

    基数必须是全部「有 last 的标的」（`staleness()` 里与 `stale_count`
    同一个 `rows`），不能只算 core —— 否则滞后分布只反映持仓/自选，
    而线上 777 只里绝大多数是轮换刷新的选股候选。
    """
    if not settled_day:
        return {}
    values = []
    for r in rows:
        lag = _lag_days(r.get("last"), settled_day)
        if lag is not None:
            values.append(lag)
    if not values:
        return {}
    values.sort()
    n = len(values)
    return {
        "lag_median": values[n // 2],
        "lag_p90": values[min(n - 1, round(0.9 * (n - 1)))],
        "lag_max": values[-1],
    }


def staleness() -> dict:
    """K线库有多旧。首选源熔断期间这件事是完全静默的 —— 分析用的是内存里
    的新鲜数据，照常出信号，只有读库的那些（筹码计算、回测、IC、图表）在
    悄悄用旧数据，没有任何提示。

    不写库是设计：各家前复权基准不同，混写会在价格序列里留下接缝。
    但「按设计沉默」和「让人看得见」是两回事。

    2026-11-24 起额外给滞后分布（`lag_median` / `lag_p90` / `lag_max`）：
    `is_fresh()` 只问「是不是等于最后结算日」，在每天只刷 300 只的轮换缓存
    里 91% 的标的都会落在「差一天」这一侧 —— 那个比例只说明今天轮到谁，
    说明不了数据健康度。这三个键算不出时不出现（不写 None，免得下游把
    null 当成 0 混进「最新」）。
    """
    c = _coll()
    if c is None:
        return {"available": False}
    try:
        from backend.engine.trade_calendar import last_trading_day
        ltd = last_trading_day()
        rows = list(c.aggregate([
            {"$group": {"_id": "$code", "last": {"$max": "$date"}}},
        ]))
    except Exception as e:
        logger.debug("统计K线库新鲜度失败: %s", e)
        return {"available": False}
    if not rows:
        return {"available": True, "symbols": 0}
    # 按日期升序 —— 最旧的排前面。按代码排会让「oldest」这个名字骗人。
    # 没有日期（`last` 为空）的先剔掉：`is_fresh(None)` 是 False，留着会进
    # 这个列表，而 `sorted()` 一旦拿 None 和字符串比就抛 TypeError ——
    # 整张读数会退化成 `{"available": False}`，也就是「有只标的没日期」
    # 把「库里到底多旧」这件事变成看不见。
    stale = sorted(((r["last"], r["_id"]) for r in rows
                    if r.get("last") and not is_fresh(r["last"])))
    # 库里大部分是选股候选，它们只在被分析那天更新，「陈旧」是常态 ——
    # 全部混在一起这个比例永远是 1.0，等于没有信息。真正该盯的是每天都要
    # 用到的那些：持仓和自选。
    core = _core_codes()
    core_stale = [(d, c) for d, c in stale if c in core] if core else []
    out = {
        "available": True,
        "symbols": len(rows),
        "last_trading_day": ltd,
        "stale_count": len(stale),
        "stale_ratio": round(len(stale) / len(rows), 3),
        "oldest": [{"code": c, "last": d} for d, c in stale[:8]],
    }
    # 滞后分布接在 oldest 之后、core_* 之前：既有键的名字/顺序/取值一个都
    # 不动，只是多三个键。取不到结算日或每只标的日期都脏 → 三个键都不出现
    # （不写 None：下游会把 null 当成 0，那正好和「最新」混淆）。
    try:
        from backend.engine.trade_calendar import last_settled_trading_day
        settled_day = last_settled_trading_day()
    except Exception:
        settled_day = None
    lag = _lag_stats(rows, settled_day)
    if lag:
        out.update(lag)
        # 滞后的基准日是「最后结算日」，不是 `last_trading_day`（那是今天）。
        # 不把这个日子一起交出去，渲染层只能拿 `last_trading_day` 去拼
        # 「相对 2026-11-24 最长 6 天」—— 基准差一天，读起来就自相矛盾。
        out["lag_basis"] = settled_day
    if core:
        out["core_symbols"] = len(core)
        out["core_stale"] = [{"code": c, "last": d} for d, c in core_stale]
    if core_stale or (not core and stale):
        out["note"] = ("首选源熔断时跨源不写库（前复权基准不同），"
                       "分析用内存里的新鲜数据，但读库的功能会用到旧数据")
    return out


def _core_codes() -> set[str]:
    """每天都要用到的标的：持仓 + 自选。取不到返回空集合。"""
    out: set[str] = set()
    try:
        from backend.config import get_watchlist
        out |= {str(w.get("code", "")).split(".")[0].zfill(6)
                for w in get_watchlist() if w.get("code")}
    except Exception:
        pass
    try:
        from backend.mysql_db import get_holdings
        out |= {str(h.get("stock_code", "")).zfill(6) for h in get_holdings()
                if h.get("stock_code")}
    except Exception:
        pass
    out.discard("000000")
    return out


CLOSE_TIME = "15:00:00"        # A股收盘


def settled_amount(code: str, date: str) -> float:
    """某日已定稿的成交额（元）。盘中抓的那根返回 0。

    盘中拉的 K 线，成交额只是「到那一刻为止」的累计 —— 实测 000858 的
    2026-07-30 那根写于当天 13:30，成交额 45.64 亿，全天实际 56.81 亿，
    差 24%。价格用盘中值是对的（就是要最新价），但成交额当成全天总额
    就错了，拿它去校验别的数据源更是会反过来误杀正确的数据。

    判据是写入时间晚于当日收盘 —— 只用库里已有的字段，不需要联网。
    """
    c = _coll()
    if c is None:
        return 0.0
    try:
        doc = c.find_one({"_id": f"{_norm(code)}_{date}"},
                         {"amount": 1, "updated_at": 1})
    except Exception:
        return 0.0
    if not doc:
        return 0.0
    at = str(doc.get("updated_at") or "")
    if at[:10] == date and at[11:] < CLOSE_TIME:
        return 0.0                     # 当天盘中写的，不算数
    v = doc.get("amount")
    try:
        v = float(v)
    except (TypeError, ValueError):
        return 0.0
    return v if v == v and v > 0 else 0.0


def latest_settled_amounts(as_of: str | None = None) -> dict[str, float]:
    """最近一个已定稿交易日的全市场成交额 {6位代码: 元}，一次查询取全。

    存在理由（2026-10-19 实盘选股连续 5 个交易日 0 候选的根因）：
    新浪 ETF 行情在 09:00 交易日翻转后会把当日「成交额」全部重置为 0，
    而盘前选股的流动性门槛是 `成交额 >= 5000 万`，于是整个市场被 100% 砍掉，
    并被误判成「合法零候选」。盘前本来就还没有当日成交额，用上一交易日的
    定稿成交额做流动性口径才是对的（不是编造数据，是换一个正确的时间口径）。

    判据与 settled_amount() 一致：当天盘中写入的成交额只是「到那一刻为止」
    的累计值，不算定稿（实测 000858 那道差 24%）。
    """
    c = _coll()
    if c is None:
        return {}
    day = as_of or datetime.now().strftime("%Y-%m-%d")
    try:
        row = c.find_one({"date": {"$lt": day}, "amount": {"$gt": 0}},
                         {"date": 1}, sort=[("date", -1)])
    except Exception as e:
        logger.debug("读取最近定稿交易日失败: %s", e)
        return {}
    if not row:
        return {}
    last = str(row.get("date") or "")[:10]
    if not last:
        return {}
    out: dict[str, float] = {}
    try:
        for doc in c.find({"date": last, "amount": {"$gt": 0}},
                          {"code": 1, "amount": 1, "updated_at": 1}):
            code = doc.get("code")
            if not code:
                continue
            at = str(doc.get("updated_at") or "")
            if at[:10] == last and at[11:] < CLOSE_TIME:
                continue                      # 盘中写的，未定稿
            try:
                amt = float(doc.get("amount"))
            except (TypeError, ValueError):
                continue
            if amt == amt and amt > 0:
                out[str(code).zfill(6)] = amt
    except Exception as e:
        logger.warning("批量读取定稿成交额失败: %s", e)
        return {}
    return out


def is_fresh(last_date: str | None, as_of_date: str | None = None) -> bool:
    """库里数据是否够新。

    回测/IC 用 as_of_date 看历史，只要覆盖到那天就够，永远不用联网；
    实时路径要求已经覆盖到最近一个**已收盘**的交易日。

    强调「已收盘」：当天的日线要收盘后才定稿，盘中拿「今天」当基准会让
    每一只标的永远判定为不新鲜 —— 实测 2026-08-07 09:56，库里已是 08-06
    （上游能给的最新也是它），却每次调用都重新联网一遍。

    有交易日历时是精确判断；没有则退回「FRESH_DAYS 天内」的容差 ——
    那个容差是为了兜周末，遇上长假会每小时白跑一次增量拉取。
    """
    if not last_date:
        return False
    if as_of_date:
        return last_date >= as_of_date
    try:
        from backend.engine import trade_calendar
        ltd = trade_calendar.last_settled_trading_day()
        if ltd:
            return last_date >= ltd
    except Exception:
        pass
    try:
        gap = (datetime.now() - datetime.strptime(last_date, "%Y-%m-%d")).days
        return gap <= FRESH_DAYS
    except Exception:
        return False


def stale_days(last_date: str | None) -> int:
    """库里数据落后多少天。取不到日期时返回一个很大的数（视为极旧）。"""
    if not last_date:
        return 10 ** 6
    try:
        return (datetime.now() - datetime.strptime(last_date, "%Y-%m-%d")).days
    except Exception:
        return 10 ** 6


def gap_start(last_date: str | None, overlap_days: int = 5) -> str | None:
    """增量补齐的起点：从库里最后一天往前留几天重叠，防止边界漏数据。"""
    if not last_date:
        return None
    try:
        d = datetime.strptime(last_date, "%Y-%m-%d") - timedelta(days=overlap_days)
        return d.strftime("%Y-%m-%d")
    except Exception:
        return None


# 跨源写库的判定阈值。实测（2026-08-06，重叠 43~47 天）：
#   同源比对          中位偏差 0.0000%
#   ETF 跨源 em↔sina  中位 0.0000%，最差单日 0.39%
#   个股 000858 跨源  中位 0.1176%，43 天里 25 天超 0.1%
# 而真正的前复权基准变化（分红送转后重算）通常是 1~3% 量级，所以 0.5%
# 能把「两家的细微差异」和「基准真的不同」分开。
CROSS_SRC_TOL = 0.005
# 重叠不足这么多**交易日**就不敢判。增量拉取只取缺口，gap_start 往前留
# 5 个日历日 ≈ 3~4 个交易日 —— 定成 5 会让正常的增量永远判不出来
# （实测 159611 重叠 4 天、中位偏差 0.0000%，却因为差一天被判成基准不同）。
# 基准差异是整段系统性偏移，3 天配合中位数足够看出 1~3% 的量级。
MIN_OVERLAP = 3


def basis_matches(old_df, new_df, tol: float = CROSS_SRC_TOL) -> tuple[bool, float, int]:
    """两份数据的前复权基准是否一致。返回 (是否一致, 中位偏差, 重叠天数)。

    用**中位数**而不是最大值：基准真的不同时整段会一起偏移，中位数抓得住；
    单日的数据毛刺（实测 510880 有一天差 0.39%）不该让整批数据作废。
    """
    if old_df is None or new_df is None or len(old_df) == 0 or len(new_df) == 0:
        return False, 0.0, 0
    if "date" not in old_df.columns or "date" not in new_df.columns:
        return False, 0.0, 0
    old_map = {str(r["date"])[:10]: r["close"] for _, r in old_df.iterrows()}
    devs = []
    for _, r in new_df.iterrows():
        prev = old_map.get(str(r["date"])[:10])
        if prev is None:
            continue
        try:
            prev, cur = float(prev), float(r["close"])
        except (TypeError, ValueError):
            continue
        if prev > 0:
            devs.append(abs(cur - prev) / prev)
    if len(devs) < MIN_OVERLAP:
        return False, 0.0, len(devs)
    devs.sort()
    med = devs[len(devs) // 2]
    return med <= tol, med, len(devs)


def adjust_changed(old_df, new_df, tol: float = 0.005) -> bool:
    """重叠日期的收盘价对不上 → 复权因子变了，库存历史必须重建。

    我们存的是前复权价，而前复权会随分红送转把整段历史重算一遍。若只往后
    追加新 K 线，除权日两侧就会留下一个断层，把均线/MACD/ATR 和回测全部
    污染。增量拉取时故意留了几天重叠区间，这里拿它做校验。
    """
    if old_df is None or new_df is None or len(old_df) == 0 or len(new_df) == 0:
        return False
    if "date" not in old_df.columns or "date" not in new_df.columns:
        return False
    old_map = {str(r["date"])[:10]: r["close"] for _, r in old_df.iterrows()}
    common = 0
    for _, r in new_df.iterrows():
        prev = old_map.get(str(r["date"])[:10])
        if prev is None:
            continue
        try:
            prev, cur = float(prev), float(r["close"])
        except (TypeError, ValueError):
            continue
        if prev <= 0:
            continue
        common += 1
        if abs(cur - prev) / prev > tol:
            logger.info("复权校验不一致：%s 旧=%.4f 新=%.4f", str(r["date"])[:10], prev, cur)
            return True
    return False


def purge(code: str) -> int:
    """删除某标的的全部 K 线（复权因子变化后重建用）。"""
    c = _coll()
    if c is None:
        return 0
    try:
        return c.delete_many({"code": _norm(code)}).deleted_count
    except Exception as e:
        logger.warning("清除 daily_bars 失败 %s: %s", code, e)
        return 0


def merge_bars(old_df, new_df):
    """合并新旧 K 线，按日期去重（新数据覆盖旧的，因为当日 K 线会变）。"""
    import pandas as pd
    frames = [d for d in (old_df, new_df) if d is not None and len(d)]
    if not frames:
        return None
    df = pd.concat(frames, ignore_index=True, sort=False)
    if "date" not in df.columns:
        return df
    df["date"] = df["date"].astype(str).str[:10]
    df = df.drop_duplicates(subset=["date"], keep="last").sort_values("date")
    return df.reset_index(drop=True)


def guess_type(code: str) -> str | None:
    """按代码段猜标的类型。持仓表里不带类型，猜错会白跑一次请求。

    ETF：沪 51/56/58 开头，深 15/16 开头。
    """
    c = _norm(code)
    if c[:2] in ("51", "56", "58", "15", "16"):
        return "etf_sector"
    return None


def _last_date_by_code(codes, *, with_counts: bool = False):
    """一次聚合取 {code: 最大日期}；失败返回 {}（调用方回落旧排序）。

    给 `warmup()` 的候选轮换用。以前「库里其它标的」按代码字母序截取
    `max_refresh` 只，而字母序几乎不随时间变化，于是每天被刷的永远是同一批
    字母序靠前的代码（实测库里 777 个代码，209 只自 2026-11-05 起再没更新
    过）。要做到「最旧的先刷」就得知道每只标的的最后日期，逐只 `coverage()`
    是 N 次往返，这里用一条 `$group` + `$max` 一次取完，走 (code, date)
    复合索引。

    任何异常（代码列表为空、集合不可用、文档缺字段）都返回 `{}`：不抛出、
    也不记 warning —— 轮换只是让配额分配更公平，取不到日期就退回原有排序，
    不该因为一个排序优化让整个预热失败。
    """
    try:
        codes = [str(c) for c in codes]
        if not codes:
            return {}
        c = _coll()
        if c is None:
            return {}
        rows = c.aggregate([
            {"$match": {"code": {"$in": list(codes)}}},
            {"$group": {"_id": "$code", "last": {"$max": "$date"},
                        "n": {"$sum": 1}}},
        ])
        if with_counts:
            return {row["_id"]: (row.get("last"), int(row.get("n") or 0))
                    for row in rows}
        return {row["_id"]: row["last"] for row in rows}
    except Exception as e:
        logger.debug("读取各标的最后日线日期失败，回落按代码排序: %s", e)
        return {}


def warmup(years: int = 3, refresh_stored: bool = True,
           max_refresh: int = 300) -> dict:
    """把自选池+持仓的历史日线一次性拉全落库。

    一次性把请求集中付掉，之后选股/分析/回测每天最多补一根当日 K 线。
    refresh_stored=True 时顺带把库里其它标的（选股候选等）也补到最新，
    否则它们会一直停在上次被分析的那天。

    「其它标的」按**最后日期最旧优先**轮换（2026-11-20 改）。原因：这段
    以前按代码字母序排序再取前 `max_refresh` 只，而字母序几乎不随时间变化，
    于是每天被刷的永远是同一批字母序靠前的代码 —— 实测库里 777 个代码、
    `max_refresh` 300，当天更新的 285 只里 281 只代码 < 400000，209 只自
    2026-11-05 起再没动过（科创板 688xxx、ETF 5xxxxx 首当其冲），63.7% 的
    池子日线陈旧，而技术分照旧在这些旧帧上算出来。现在先一次聚合取每只
    标的的最后日期，按日期升序排序后截断，配额就会自然轮转，最陈旧的先补
    上；未定稿（`hot`）的仍排最前，同日期按代码升序，完全取不到日期的
    （`""`）排在同一档最前。聚合失败时**回落旧的字母序排序** —— 轮换是
    配额分配上的优化，不能因为它让预热整体失败。
    """
    import time
    from backend.engine.qbot_strategies import _fetch_daily_bars, _fetch_daily_bars_extended

    targets: dict[str, str | None] = {}
    try:
        from backend.config import get_watchlist
        for w in get_watchlist():
            code = _norm(w.get("code", ""))
            if code and code != "000000":
                targets[code] = w.get("type")
    except Exception as e:
        logger.warning("读取自选池失败: %s", e)
    try:
        from backend.mysql_db import get_holdings
        for h in get_holdings():
            code = _norm(h.get("stock_code", ""))
            if code and code != "000000":
                targets.setdefault(code, None)
    except Exception as e:
        logger.info("读取持仓失败（跳过）: %s", e)

    if not targets:
        return {"ok": False, "message": "自选池和持仓都为空，无标的可预热"}

    end = datetime.now().strftime("%Y-%m-%d")
    start = (datetime.now() - timedelta(days=365 * max(1, years) + 30)).strftime("%Y-%m-%d")
    done = failed = pending = 0
    failures: list[str] = []
    pending_codes: list[str] = []
    for code, itype in targets.items():
        try:
            first, last, _ = coverage(code)
            if first and last and first <= start and is_fresh(last) \
                    and not _unsettled_latest(code):
                done += 1                       # 已经够全够新，不用动
                continue
            _fetch_daily_bars_extended(code, start, end, itype or guess_type(code))
            # 按实际结果算：行情源限流降级时不落库，库存不会前进
            new_first, new_last, _ = coverage(code)
            if (new_first, new_last) != (first, last):
                done += 1                       # 确实补到了新数据
            elif is_fresh(new_last):
                done += 1                       # 没变化但已是最新（多为上市不满 years 年）
            elif _today_bars_pending(new_last):
                # 上游还没发布今天这根：15:25 的盘后阶段缺当日日线是常态，
                # 收盘价同步稍后会补上。这不是缺口，不该让整条阶段变 partial。
                pending += 1
                pending_codes.append(code)
                logger.info("预热 %s：今日日线尚未发布（停在 %s），等收盘价同步补齐",
                            code, new_last or "空")
            else:
                failed += 1                     # 该更新却没更新
                failures.append(f"{code}(停在 {new_last or '空'})")
                # 这一步以前没有任何日志：台账只看到「N 只失败」，查不出是哪只、
                # 停在哪天（2026-10-20 实测 000858 就这样被记成失败）。
                logger.warning("预热 %s 未更新：库存仍停在 %s（行情源限流降级或"
                               "跨源基准校验未通过都可能）", code, new_last or "空")
        except Exception as e:
            logger.warning("预热 %s 失败: %s", code, e)
            failed += 1
            failures.append(f"{code}({str(e)[:40]})")
        time.sleep(0.1)          # 控速，别把行情源打限流

    # 库里其它标的（历次选股候选、图表按需拉的）只需补到最新，不用回填多年
    refreshed = stalled = waiting = 0
    if refresh_stored:
        c = _coll()
        try:
            others = [x for x in (c.distinct("code") if c is not None else [])
                      if x not in targets]
            # 未定稿的排前面：max_refresh 是硬上限，库里 300+ 只候选时
            # 排在后面的会被截掉。盘中写坏的那几根是最该优先重抓的。
            hot = _unsettled_today()
            # 其余按「最后日期升序」轮换（最旧的先刷），同日期按代码升序。
            # 不能只按代码排：那个顺序几乎不随时间变化，配额会被永久砸在
            # 同一批字母序靠前的代码上（实测 209 只自 2026-11-05 起没动过）。
            # 但「最旧优先」会把历史只有十几根的次新标的（日期很新）挤到队尾，
            # 它们本来靠字母序还能轮上一半机会去补深。所以在同一个聚合里把
            # 条数也取回来，给「条数不足 MIN_BARS」单独一档，排在 literally
            # 陈旧的那批之前 —— 否则修好陈旧率的同时会饿死次新股。
            summary = _last_date_by_code(others, with_counts=True)
            if summary:
                def _rotation_key(code):
                    last, have = summary.get(code, ("", 0))
                    return (0 if code in hot else 1,
                            0 if have < MIN_BARS else 1,
                            last or "", code)
                others.sort(key=_rotation_key)
            else:
                # 取不到日期就保持原行为：轮换失效好过预热失败。
                others.sort(key=lambda x: (0 if x in hot else 1, x))
            others = others[:max_refresh]
        except Exception:
            others = []
        for code in others:
            first, last, have = coverage(code)
            # 历史太短的先补深：这类标的多半是「只在预检里补过 10 天」进来的，
            # `is_fresh(last)` 为真就让它们永远停在十几根 K 线上，均线/区间
            # 类因子随后会在残缺序列上算出个看着正常的数字。
            if have < MIN_BARS:
                try:
                    from backend.engine.qbot_strategies import _fetch_daily_bars_extended
                    deep = (datetime.now() - timedelta(days=365 * 2)).strftime("%Y-%m-%d")
                    _fetch_daily_bars_extended(code, deep,
                                               datetime.now().strftime("%Y-%m-%d"),
                                               guess_type(code))
                except Exception as e:
                    logger.debug("补深 %s 失败: %s", code, e)
                _, _, now_have = coverage(code)
                if now_have > have:
                    refreshed += 1
                time.sleep(0.1)
                continue
            # 日期够新还不够：盘中写的那根成交额是累计值，收盘后必须重抓覆盖
            if is_fresh(last) and not _unsettled_latest(code):
                continue
            try:
                _fetch_daily_bars(code, guess_type(code))
            except Exception as e:
                logger.debug("刷新 %s 失败: %s", code, e)
            # 按实际结果计数：行情源限流时会降级到 BaoStock 而不落库，
            # 这时库存不会前进，不能算成"已补齐"
            _, now_last, _ = coverage(code)
            if now_last != last:
                refreshed += 1
            elif _today_bars_pending(now_last):
                # 15:25 跑盘后时，库里的候选十有八九都停在上一交易日 ——
                # 这是等发布，不是行情源卡住。以前全记 stalled，日报于是
                # 每天显示「122 只停滞」，真正的停滞反而看不出来。
                waiting += 1
            else:
                stalled += 1
            time.sleep(0.1)

    s = stats()
    logger.info("K线预热完成：%d 成功 %d 失败 %d 待发布，候选补齐 %d 只"
                "（%d 只等发布 / %d 只未更新），库存 %d 条",
                done, failed, pending, refreshed, waiting, stalled, s.get("bars", 0))
    # pending（核心跟踪的标的）与 waiting（其余候选）是同一件事：今日日线还没到
    # 发布时点。分开数会把日志写成「1 只等…（291 只候选等…）」，直接合并成一句。
    deferred = pending + waiting
    msg = f"预热完成：{done} 只更新"
    if failed:
        msg += f"，{failed} 只失败"
    if refreshed:
        msg += f"，另补齐 {refreshed} 只候选"
    if deferred:
        msg += f"；{deferred} 只等今日日线发布（16:30 前属正常）"
    if stalled:
        msg += f"；{stalled} 只未更新（常见原因：行情源限流降级、停牌或已退市）"

    # ok 必须反映「跟踪的标的里有没有补不上」：以前永远返回 True，于是
    # 2026-10-20 那次「0 只成功、2 只失败」在台账里照样是 succeeded，
    # 数据缺口被记成健康。refreshed/waiting/stalled 只是顺带补的候选，不计入判定。
    ok = failed == 0
    result = {"ok": ok, "warmed": done, "failed": failed, "pending": pending,
              "refreshed": refreshed, "waiting": waiting, "stalled": stalled,
              "message": msg, **s}
    if pending:
        result["pending_codes"] = pending_codes[:10]
    if not ok:
        result["failed_codes"] = failures[:10]
        result["error"] = (f"{failed} 只跟踪标的的日线没能补到最新"
                           f"（{done} 只成功；{'、'.join(failures[:3])}"
                           f"{' 等' if len(failures) > 3 else ''}）")
    return result


def stats() -> dict:
    """库存概览，供 API/前端展示。"""
    c = _coll()
    if c is None:
        return {"available": False}
    try:
        from backend.db import get_db
        total = c.estimated_document_count()
        codes = len(c.distinct("code"))
        size_mb = 0.0
        try:
            size_mb = round(get_db().command("collStats", COLL).get("size", 0) / 1024 / 1024, 2)
        except Exception:
            pass
        newest = oldest = None
        if total:
            newest = c.find({}, {"date": 1}).sort("date", -1).limit(1)[0]["date"]
            oldest = c.find({}, {"date": 1}).sort("date", 1).limit(1)[0]["date"]
        return {"available": True, "bars": total, "codes": codes,
                "size_mb": size_mb, "oldest": oldest, "newest": newest}
    except Exception as e:
        logger.warning("daily_bars 统计失败: %s", e)
        return {"available": False}
