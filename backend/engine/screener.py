"""
选股引擎：用 AkShare 扫全市场，按规则筛出候选股，存入 MongoDB。
候选股由调度器喂给 TradingAgents-CN 做深度分析。
"""
import logging
import json
import math
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, date
from typing import Optional

logger = logging.getLogger(__name__)

# 价格守卫里的「等 1.5 秒再取一次」。单独绑一层而不是直接 `time.sleep`：
# 测试要断言「守卫只睡一次」，若 patch 的是全局 `time.sleep`，同进程里别的
# 重试（Mongo/HTTP 退避）也会被记账 —— 线上容器实测过一次 `call_count=267`
# 的假红。绑成本模块的 `_sleep`，断言才只数守卫自己的那一次。
_sleep = time.sleep

# 跨境品种名称关键词（配合 513 代码前缀一起过滤 QDII/港股/海外指数类）
_QDII_NAME_PAT = (
    "纳指|纳斯达克|标普|道琼斯|美国|德国|法国|日经|日本|印度|越南|沙特|"
    "原油|恒生|香港|港股|中概|全球|海外|欧洲|亚太|东南亚|纽约|亚太低碳"
)

# 行情源条数相对「历史高水位」低于这个比例，判为分页截断（不完整的市场）
UNIVERSE_MIN_RATIO = 0.8
# 因子覆盖率低于这条线 = 「证据不足」：即使技术分过买入线，也不当可买。
# 综合分是已算出的因子的加权平均，3 个因子全多头能拿高分，和 7 个因子一致
# 偏多不是同一件事 —— 前者是「只看得到一部分」，后者才是「都看过了」。
MIN_FACTOR_COVERAGE = 0.6

# 市场宽度（上涨标的占比）只在样本足够时记录：绝对下限 + 相对历史全量的下限
BREADTH_MIN_ROWS = 200
BREADTH_MIN_RATIO = 0.5

# 复核池新闻预热并发：东财新闻是 IO 等待，4 路实测 42s；默认 8 路，可用环境变量覆盖。
DEFAULT_NEWS_PREWARM_WORKERS = 8
NEWS_PREWARM_WORKERS_ENV = "QT_NEWS_PREWARM_WORKERS"
NEWS_PREWARM_MAX_WORKERS = 16


class ScreeningError(Exception):
    """选股流程异常基类（对外可区分，不允许伪装成成功）。"""


class ScreeningDataError(ScreeningError):
    """行情/数据获取失败：本轮无法选股，与「合法零候选」严格区分。"""


class ScreeningSaveError(ScreeningError):
    """最终结果保存失败（Mongo 不可用等）：不得显示「结果已保存」。"""


class ScreeningInvariantError(ScreeningError):
    """落库前组合不变量检查失败：金额/数量/名额等出现矛盾。"""


@dataclass
class AccountContext:
    """选股时用的账户上下文（普通/深度/定时选股统一入口）。

    口径（2026-09-08 起）：
    - 本轮预算 = 可用现金 × deploy_cash_pct
    - 单标总持仓上限 = 账户总资产 × max_position_pct
    - 单标可新增额度 = max(单标总上限 - 该标的已有市值, 0)
    - 新开仓名额 = max(max_stocks - 全部有效已持有标的数, 0)
    ok=False 表示资金/持仓读取失败：必须降级为不可执行推荐，不能当成空仓继续分配。
    """
    mode: str
    ok: bool
    available_cash: float = 0.0
    total_assets: float = 0.0
    market_value: float = 0.0
    holdings: list = field(default_factory=list)   # [{code, quantity, market_value}]
    held_count: int = 0
    error: str = ""


# ── 阶段耗时（只读观测，随选股结果落库） ─────────────────────────────────────
# 盘前真实运行不会走 `scripts/screening_profile.py`（那是个独立探针 CLI），阶段
# 耗时只能靠人翻日志。这里把「本轮四个阶段各花了多久」直接写进选股结果的
# `summary["stage_seconds"]`：盘前日志、前端、事后回查看的是同一份数字。
# 只观测：不参与任何选股判断，不改候选/缓存/网络调用；任何一段失败都不影响
# 本来的失败/降级语义。

def _seconds_or_none(value):
    """把耗时归一成有限、非负的 float（三位小数）；不是这个形状就返回 None。

    None 只表示「没量到」，不表示 0 —— 混用会把「这段没计时」读成「快到不花时间」。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return round(seconds, 3)


def _time_stage(times: dict, name: str, func, *args, **kwargs):
    """跑一个阶段，把墙钟（秒）写进 ``times[name]``，原样返回 ``func`` 的结果。

    - 正常结束：写实际墙钟（三位小数）；
    - 抛异常：``times[name] = None`` 后**原样抛出** —— 这里只是观测点，不吞
      异常、不改降级语义（这段要不要继续，由调用方原本的 try 决定）；
    - 只写自己那个键，``times`` 由调用方每轮新建，天然不会串上一轮的值。
    """
    started = time.monotonic()
    try:
        result = func(*args, **kwargs)
    except BaseException:      # noqa: BLE001 - 记一笔再原样抛出，不吞异常
        times[name] = None
        raise
    times[name] = round(time.monotonic() - started, 3)
    return result


def _prewarm_seconds_from_scoring(timing: dict):
    """取评分阶段里**已经量好**的预热墙钟（scoring 的子区间），不重复计时。

    `_prewarm_qbot_review` 是 `_apply_qbot_strategy_scores` 内部调的，那里已经用
    ``prewarm_s`` 记过一遍；在外面再包一层计时就是双算（预热被算进两次）。
    所以这里只做「取用」：

    - 有预热：取 ``prewarm_s``；
    - 本轮没预热（空池/整池复用）：记 0.0 —— 那一段确实没跑，不是没量到；
    - 连评分统计都没拿到（函数被替换/提前失败）：None，不编数字。
    """
    if timing.get("prewarm_s") is None:
        return 0.0 if "wall_s" in timing else None
    return _seconds_or_none(timing.get("prewarm_s"))


def _stage_seconds_summary(times: dict) -> dict:
    """把本轮各阶段墙钟整理成落库用的扁平 dict（固定 6 个键）。

    口径（读的人最容易在这里算错）：
    - ``fetch_spot`` / ``scoring`` / ``llm_news`` 是**并列**墙钟，互不重叠；
    - ``prewarm`` 是 ``scoring`` 的**子区间**（复核池预热在评分函数内部跑），
      所以单给 ``scoring_eval = scoring - prewarm``（纯并发评估段）：否则
      「14s + 12s」会被读成 26s 的评分耗时，而实际只有 14s；
    - 没量到的阶段记 None（不是 0），见 `_seconds_or_none`。
    """
    fetch_spot = _seconds_or_none(times.get("fetch_spot"))
    prewarm = _seconds_or_none(times.get("prewarm"))
    scoring = _seconds_or_none(times.get("scoring"))
    llm_news = _seconds_or_none(times.get("llm_news"))
    total = _seconds_or_none(times.get("total"))
    scoring_eval = (round(scoring - prewarm, 3)
                    if scoring is not None and prewarm is not None else None)
    return {
        "fetch_spot": fetch_spot,
        "prewarm": prewarm,
        "scoring": scoring,
        "scoring_eval": scoring_eval,
        "llm_news": llm_news,
        "total": total,
    }


def _log_stage_seconds(stage_seconds: dict) -> None:
    """打一条固定格式的阶段耗时 info 行（grep / 前端解析都按这个形状）。

    例：``选股阶段：fetch_spot=19.6s prewarm=12.0s scoring=14.0s llm_news=46.5s total=87.2s``

    没量到的阶段打 ``None`` 而不是 0；各阶段原有的日志行保持不动，这条只是汇总。
    """
    def _fmt(key: str) -> str:
        value = stage_seconds.get(key)
        return "None" if value is None else "%.1fs" % value

    logger.info(
        "选股阶段：fetch_spot=%s prewarm=%s scoring=%s llm_news=%s total=%s",
        _fmt("fetch_spot"), _fmt("prewarm"), _fmt("scoring"),
        _fmt("llm_news"), _fmt("total"))


def run_screening(mode: str = "sim", save: bool = True, return_result: bool = False,
                  holdings: list[dict] | None = None):
    """
    执行选股，返回候选股代码列表。
    默认将结果写入 MongoDB quant_trader.screening_results。
    save=False 时只返回本轮结果，不落库；用于多轮深度对比的中间轮次。

    结果真实性：
    - 行情拉取失败 → 抛 ScreeningDataError（不是空结果）；
    - 过滤后合法零候选 → 返回空列表（doc status=no_candidates）；
    - 落库失败 → 抛 ScreeningSaveError（不得显示「结果已保存」）。
    holdings 参数仅保留兼容，账户上下文一律由 _load_account_context(mode) 统一读取。

    本轮各阶段墙钟（fetch_spot / prewarm / scoring / llm_news / total）会写进
    落库文档的 ``summary["stage_seconds"]``，并汇总打一条「选股阶段：…」info 行；
    纯观测，不影响候选与落库结果。
    """
    stage_t0 = time.monotonic()
    stage_times: dict = {}
    from backend.config import get_config
    # 每轮选股重置 AkShare 熔断计数
    try:
        from backend.engine import qbot_strategies, news_sentiment
        qbot_strategies._ak_consecutive_fails = 0
        news_sentiment._news_consecutive_fails = 0
    except Exception:
        pass

    cfg = get_config().get("screening", {})
    if not cfg.get("enabled", True):
        logger.info("选股功能已关闭")
        return [] if not return_result else _empty_doc(mode, "disabled", "选股功能已关闭")

    top_n           = cfg.get("top_n", 15)
    min_amount      = cfg.get("min_amount", 50_000_000)
    min_vol_ratio   = cfg.get("min_volume_ratio", 1.2)
    max_pct_chg     = cfg.get("max_pct_chg", 8.0)
    min_pct_chg     = cfg.get("min_pct_chg", -8.0)
    exclude_st      = cfg.get("exclude_st", True)
    # 标的类型过滤，默认只选 A 股个股
    enabled_types   = set(cfg.get("instrument_types") or ["stock"])
    ctx = _load_account_context(mode)
    max_position_pct = _get_max_position_pct()
    max_stocks = _get_max_stocks()
    deploy_cash_pct = _get_deploy_cash_pct()
    lot_size = _get_lot_size()
    strategy_pool_size = int(cfg.get("strategy_pool_size", max(top_n * 3, top_n)))

    logger.info(
        "选股开始，标的类型=%s，可用资金=%.2f，总资产=%.2f，单标上限=%.1f%%，本轮预算=%.2f",
        enabled_types, ctx.available_cash, ctx.total_assets, max_position_pct * 100,
        ctx.available_cash * deploy_cash_pct,
    )
    df = _time_stage(stage_times, "fetch_spot", _fetch_spot_data, enabled_types)
    if df is None or df.empty:
        raise ScreeningDataError("行情获取失败，无法选股")

    # ── 价格可用性守卫（2026-11-23 事故：有代码、没有价格）──────────────────
    # 当天行情源回来 2995 条（平时 5213）「有代码、没有价格」的快照，第一道
    # 门槛「价格有效」把 2995 条全部刷成 0 → filtered.empty → 落库
    # result_status=no_candidates。下游只会把这个词读成「市场今天没有票达标」，
    # pre_market_real 状态 skipped、日报 succeeded —— 整件事完全静默。
    # 这里在进入列名标准化/类型过滤之前先判定「整列价格不可用」：重试一次，
    # 仍不可用就显式降级（degraded），不再伪装成合法零候选。
    if not _price_column_usable(df):
        logger.error(
            "选股：行情快照价格整列不可用（%d 条，%s），1.5s 后重试 1 次",
            len(df),
            "缺 price 列"
            if "price" not in getattr(df, "columns", ())
            else "price 列全为空/0/非数值",
        )
        _sleep(1.5)
        # 重试自身也可能抛（DNS 超时/连接重置）。这里必须吞掉：守卫的目的是
        # 「把静默的行情故障变成显式降级」，若重试异常直接冒出 run_screening，
        # 盘前任务会变成 failed —— 那是另一种噪音，而且丢掉了「重试前就已
        # 判定价格不可用」这个已知结论。异常只记日志，按第一次快照继续降级。
        try:
            retry_df = _time_stage(
                stage_times, "fetch_spot_retry", _fetch_spot_data, enabled_types)
        except Exception:  # noqa: BLE001 - 任何重试异常都不该改变降级语义
            logger.warning("选股：行情重试失败，按第一次快照判定降级", exc_info=True)
            retry_df = None
        # 重试返回空/None 时保留第一次的快照：universe_rows 记录的是「看到了
        # 多少条」，把它改成 0 会把「行情源掉了一半」误读成「一条都没拉到」。
        if retry_df is not None and not retry_df.empty:
            df = retry_df
        if not _price_column_usable(df):
            conditions = _screening_conditions(
                enabled_types=enabled_types, min_amount=min_amount,
                min_pct_chg=min_pct_chg, max_pct_chg=max_pct_chg,
                min_vol_ratio=min_vol_ratio, exclude_st=exclude_st,
                universe_rows=len(df),
                gates=[("价格有效", 0)], skipped_gates=[],
            )
            doc = _empty_doc(
                mode, "degraded",
                "行情源返回的整列价格为空（已重试 1 次）",
                conditions=conditions, ctx=ctx,
            )
            if save:
                doc["save_status"] = (
                    "saved" if _insert_screening_doc(doc, strict=False)
                    else "failed")
            logger.error(
                "选股降级：行情快照价格整列不可用（universe_rows=%d），"
                "已重试 1 次仍不可用；本轮不出候选，result_status=degraded",
                len(df))
            return [] if not return_result else doc

    # 列名标准化
    col_map = {
        "代码": "code", "名称": "name",
        "最新价": "price", "涨跌幅": "pct_chg",
        "成交量": "volume", "成交额": "amount",
        "量比": "vol_ratio", "换手率": "turnover",
        "市盈率-动态": "pe", "市净率": "pb",
        "总市值": "total_mv",
    }
    df = df.rename(columns={k: v for k, v in col_map.items() if k in df.columns})

    # 强制数值类型
    for col in ["price", "pct_chg", "amount", "vol_ratio", "pe", "pb", "total_mv"]:
        if col in df.columns:
            df[col] = df[col].apply(_to_float)

    # ── 成交额兜底 ───────────────────────────────────────────────
    # 必须在流动性门槛之前：行情源在 09:00 交易日翻转后会把当日成交额整体
    # 归零，而门槛是 `成交额 >= 5000 万`，会让整个市场变成 0 候选。
    # 先按行情源原样留一份全市场成交额快照（兜底前！否则存下去的是兜底值）
    if save:
        _save_universe_amounts(df)
    df = _backfill_amount_from_bars(df)

    # ── 市场宽度记录 ─────────────────────────────────────────────
    _record_breadth(df)

    # ── 标的类型过滤 ───────────────────────────────────────────────
    if "name" in df.columns:
        df["_itype"] = [
            _code_to_type(c, n) for c, n in zip(df["code"], df["name"])
        ]
    else:
        df["_itype"] = df["code"].apply(_code_to_type)
    logger.info("选股：行情类型分布 %s", df["_itype"].value_counts().to_dict())
    keep = df["_itype"].map(lambda t: _type_enabled(t, enabled_types))
    df = df[keep].copy()
    logger.info("选股：类型过滤后剩余 %s 条", len(df))

    # ── 跨境/QDII 过滤 ───────────────────────────────────────────
    # 纳指/恒生/日经这类跟踪海外市场的品种：A股大盘择时（沪深300 档位）、
    # 停牌检查、交易日历对它们全是错位的，且行情源日线口径不同。
    # 513 开头是上交所跨境 ETF 专用段；深圳的跨境品种靠名称关键词识别。
    if cfg.get("exclude_qdii", True) and "name" in df.columns:
        qdii_mask = ~(df["code"].str.startswith("513")
                      | df["name"].str.contains(_QDII_NAME_PAT, na=False,
                                                regex=True))
        n_qdii = int((~qdii_mask).sum())
        if n_qdii:
            logger.info("选股：排除 %d 只跨境/QDII 标的", n_qdii)
        df = df[qdii_mask].copy()

    # ── 非权益 ETF 过滤（债/货币/商品）────────────────────────────
    # 2026-10-30 实测：15 个候选里 4 只是债券 ETF（科创债/公司债/短融/货币），
    # 它们在防御档一律被拦，却照样吃掉深度分析名额。默认剔掉，可用配置关掉。
    n_no_equity = 0
    if cfg.get("exclude_no_equity_etf", True) and "name" in df.columns:
        ne_mask = ~df.apply(
            lambda r: _is_no_equity_etf(r["_itype"], r["name"]), axis=1
        )
        n_no_equity = int((~ne_mask).sum())
        if n_no_equity:
            logger.info("选股：排除 %d 只非权益 ETF（债/货币/商品）", n_no_equity)
            df = df[ne_mask].copy()

    # ── 量化规则过滤 ──────────────────────────────────────────────
    mask = df["price"].notna() & (df["price"] > 0)
    # 逐级剩余数量：唯一能让「整个市场被某个门槛一刀砍光」立刻可见的证据。
    # 2026-10-12~10-16 连续 5 个交易日 0 候选，日志里只有一句「过滤后无候选股」，
    # 分不清是「今天没机会」还是「行情数据坏了」。
    gates: list[tuple[str, int]] = [("价格有效", int(mask.sum()))]
    if n_no_equity:
        gates.insert(0, ("非债/货币/商品ETF", int(len(df))))
    # 配了门槛但本轮跑不起来的，单独记账：否则「配置里写着 量比≥1.2」而它一天都
    # 没执行过，看结果的人会以为候选已经过了这道筛子。
    skipped_gates: list[dict] = []

    if exclude_st and "name" in df.columns:
        mask &= ~df["name"].str.contains("ST|退|N|C", na=False)
        gates.append(("非ST/退市", int(mask.sum())))

    if "pct_chg" in df.columns:
        mask &= df["pct_chg"].between(min_pct_chg, max_pct_chg)
        gates.append((f"涨跌幅∈[{min_pct_chg:g},{max_pct_chg:g}]", int(mask.sum())))

    if "amount" in df.columns:
        mask &= df["amount"] >= min_amount
        gates.append((f"成交额≥{min_amount:g}", int(mask.sum())))

    if "vol_ratio" in df.columns:
        # 腾讯/新浪备用方案没有量比字段；盘前也没有当日成交量，量比本来就无从算起。
        # 以前这里静默跳过：配置里的「量比≥1.2」一次都没执行过，结果里也看不出来。
        #
        # 还有一种更坑的形态：字段在、但整列是 0（行情源刚翻到新的交易日、
        # 全天还没有成交量）。这时量比不是「小」，是「没有意义」，直接拿去
        # 比 1.2 会把整个候选池清零 —— 2026-10-23 09:18 实测就是这么归零的。
        ratio = df["vol_ratio"].apply(_to_float)
        valid_ratio = ratio.notna() & (ratio > 0)
        usable = bool(len(ratio)) and float(valid_ratio.mean()) >= 0.5
        if usable:
            mask &= ~valid_ratio | (ratio >= min_vol_ratio)
            gates.append((f"量比≥{min_vol_ratio:g}", int(mask.sum())))
        else:
            skipped_gates.append({
                "gate": f"量比≥{min_vol_ratio:g}",
                "reason": "量比不可用（盘前无成交或行情源刚翻新交易日，整列为 0/空）",
            })
            logger.info(
                "选股：量比列有效占比 %.0f%%，`量比≥%s` 未生效（不参与筛选）",
                float(valid_ratio.mean()) * 100 if len(ratio) else 0.0, min_vol_ratio,
            )
    else:
        skipped_gates.append({
            "gate": f"量比≥{min_vol_ratio:g}",
            "reason": "行情源无量比字段（备用源不带该列）",
        })
        logger.info("选股：行情源无量比字段，`量比≥%s` 未生效（不参与筛选）", min_vol_ratio)

    # ── 估值过滤 ──────────────────────────────────────────────────
    # 八个技术因子全是价格和成交量的函数，看不见「这只 PE 三百倍」或者
    # 「这家在亏钱」。数据本来就在实时行情里（市盈率-动态/市净率），
    # 之前只是映射了没用上。
    #
    # 默认全关。阈值该取多少得看实际分布，拍脑袋设一个只会凭空砍掉候选 ——
    # 用 /api/screening/valuation-dist 看过分布再定。
    mask &= _valuation_mask(df, cfg)
    gates.append(("估值过滤", int(mask.sum())))

    filtered = df[mask].copy()
    if filtered.empty:
        logger.warning(
            "选股：过滤后无候选股，当前条件 types=%s min_amount=%s pct=[%s,%s] "
            "min_vol_ratio=%s；逐级剩余 %s（起始 %d 条）",
            sorted(enabled_types), min_amount, min_pct_chg, max_pct_chg, min_vol_ratio,
            " → ".join(f"{name}:{n}" for name, n in gates), len(df),
        )
        conditions = _screening_conditions(
            enabled_types=enabled_types, min_amount=min_amount,
            min_pct_chg=min_pct_chg, max_pct_chg=max_pct_chg,
            min_vol_ratio=min_vol_ratio, exclude_st=exclude_st,
            universe_rows=len(df), gates=gates, skipped_gates=skipped_gates,
        )
        # 零候选也必须落库：以前这里直接 return，一个文档都不写，
        # 于是连续 5 个交易日 0 候选在 screening_results 里毫无痕迹。
        doc = _empty_doc(mode, "no_candidates",
                         "筛选条件下无满足条件的标的（零候选）",
                         conditions=conditions, ctx=ctx)
        if save:
            inserted = _insert_screening_doc(doc, strict=False)
            doc["save_status"] = "saved" if inserted else "failed"
        _alert_no_candidates(mode, gates, len(df))
        return [] if not return_result else doc

    # ── Qbot 风格多因子评分：先量化打分，再交给 AI 深度确认 ────────
    filtered = _apply_factor_scores(filtered)
    # 横截面相对强度先算全池：它既是复核池的挑选择优键，也是最终分的独立一项。
    # 以前只对「已算过技术分的 45 只」算，再灌进技术分里 —— 池子按成交额挑，
    # 涨得最好的标的根本没机会被看见。
    filtered = _apply_rel_strength(filtered)
    # 复核池按「相对强度 60% + 因子 40%」挑，池子取 top_n×8（默认 120）：
    # 技术分单次约 35–70ms，120 只串行要 8s，`_apply_qbot_strategy_scores`
    # 里 4 路并发后约 2s —— 换掉的是一整天的「候选不可买」。
    pool = max(strategy_pool_size, top_n * 8)
    # 「谁进复核池」也是排名：平票同样按代码升序，否则进池名单由输入顺序决定。
    filtered = filtered.assign(
        _pool_rank=filtered["_rel_strength"] * 0.6 + filtered["score"] * 0.4,
        _rank_code=_rank_code_key(filtered),
    ).sort_values(["_pool_rank", "_rank_code"], ascending=[False, True],
                  kind="mergesort").drop(columns=["_rank_code"])
    # 评分：prewarm 是 scoring 的子区间，耗时由 `_apply_qbot_strategy_scores`
    # 内部量好后经 `timing` 回填（那里已经有 prewarm_s），这里绝不再包一层计时，
    # 否则预热会被算进两次。
    scoring_timing: dict = {}
    filtered = _time_stage(stage_times, "scoring", _apply_qbot_strategy_scores,
                           filtered, pool, timing=scoring_timing)
    stage_times["prewarm"] = _prewarm_seconds_from_scoring(scoring_timing)
    # ── 新闻情绪分析 ─────────────────────────────────────────────
    # 第 1 层：关键词情绪（无 LLM，快速）
    filtered = _apply_news_sentiment_scores(filtered, top_n)
    # 最终评分唯一口径：技术分 50% + 因子 25% + 相对强度 20% + 新闻 5%，
    # 与分析层的买入线（BUY_MIN）同源，避免「选出来的全部低于买入线」。
    filtered = _finalize_comparable_scores(filtered)
    # 同题材限流：15 个候选名额不该被 3 只银行 / 3 只红利低波占掉，
    # 否则深度分析会把同一件事重复推演，真正不同的机会反而进不来。
    max_per_theme = int(cfg.get("max_per_theme", 2))
    before_theme = list(filtered.head(top_n).index)
    candidates = _diversify_by_theme(filtered, top_n, max_per_theme)
    theme_dedup = {
        "max_per_theme": max_per_theme,
        "replaced": len([i for i in before_theme if i not in set(candidates.index)]),
    }
    # 第 2 层：LLM 批量新闻研判（1 次调用覆盖所有候选，不改分数，只做信息增强）
    candidates = _time_stage(stage_times, "llm_news",
                             _apply_llm_news_assessment, candidates)
    # 新闻研判质量：`_apply_llm_news_assessment` 把本轮统计记在 df.attrs 上，
    # 立刻取走（后面的 df 操作不保证 attrs 还跟着走），落库时写进 summary。
    # 本轮没跑研判时是 None —— 不拿上一轮的数字冒充。
    news_quality = _news_quality_from(candidates)
    # D：硬风险/近期信号冲突先于资金分配；被拦截标的资金按同样约束重新分配
    candidates = _apply_recent_signal_conflicts(candidates, mode)
    # 防御档在风控那一步还会再拦一次（个股/行业 ETF 一律暂停新开仓）：
    # 资金分配就要跳过它们，否则名额和预算被注定买不了的标的占掉。
    regime_info = _current_regime()
    allow_broad = bool(regime_info.get("allow_buy_broad"))
    candidates = _attach_recommendations(
        candidates, ctx=ctx,
        max_position_pct=max_position_pct,
        max_stocks=max_stocks,
        deploy_cash_pct=deploy_cash_pct,
        lot_size=lot_size,
        regime_allow_broad=allow_broad,
        cap_scale=_get_cap_scale(),
    )
    codes = candidates["code"].tolist()

    # ── 结构性零买入必须说出来 ─────────────────────────────────────
    # 分析层的买入线判的是同一个技术分：如果候选里一只都没过线，那么无论
    # 行情好坏，这一轮都只可能产出「持有」。这种「选股成功但注定零买入」
    # 以前完全不可见（只会在邮件里看到「今日无买卖信号」）。
    try:
        from backend.engine.signal_history import BUY_MIN
    except Exception:  # pragma: no cover - 极端情况下的兜底
        BUY_MIN = 0.6
    tech = candidates.get("qbot_strategy_score")
    buyable = candidates.get("_buyable")
    low_cov = candidates.get("_low_coverage")
    if tech is not None:
        tech_pass = tech.fillna(0).astype(float) >= BUY_MIN
        above_buy_line = int(buyable.fillna(False).astype(bool).sum()) if buyable is not None else int(tech_pass.sum())
        tech_max = float(tech.max()) if len(tech) else 0.0
    else:
        tech_pass, above_buy_line, tech_max = None, 0, 0.0
    blocked_by_coverage = 0
    if tech_pass is not None and low_cov is not None:
        blocked_by_coverage = int((tech_pass & low_cov.fillna(False).astype(bool)).sum())
    if above_buy_line == 0:
        if blocked_by_coverage:
            logger.warning(
                "选股：%d 只候选里 %d 只技术分≥%.2f 但因子覆盖不足（<%.0f%%），"
                "按证据不足不计入可买；最高技术分 %.3f",
                len(codes), blocked_by_coverage, BUY_MIN, MIN_FACTOR_COVERAGE * 100, tech_max,
            )
        else:
            logger.warning(
                "选股：%d 只候选没有一只技术分达到买入线 %.2f（最高 %.3f），"
                "本轮分析只可能产出「持有」；请检查复核池/评分口径",
                len(codes), BUY_MIN, tech_max,
            )
    else:
        logger.info("选股：%d/%d 只候选技术分≥买入线 %.2f 且因子覆盖≥%.0f%%（最高 %.3f）",
                    above_buy_line, len(codes), BUY_MIN, MIN_FACTOR_COVERAGE * 100, tech_max)

    # ── 写入 MongoDB ───────────────────────────────────────────────
    result_doc = _build_screening_doc(
        candidates, codes, mode, ctx=ctx,
        conditions=_screening_conditions(
            enabled_types=enabled_types, min_amount=min_amount,
            min_pct_chg=min_pct_chg, max_pct_chg=max_pct_chg,
            min_vol_ratio=min_vol_ratio, exclude_st=exclude_st,
            universe_rows=int(len(df)), gates=gates, skipped_gates=skipped_gates,
        ),
    )
    # affordable_only 打开时，返回给调用方的 codes 也必须同步裁剪：scheduler.py
    # 就是 `screened = run_screening(mode=mode)` 后直接拿 codes 去跑深度分析，
    # 只过滤 doc 而不裁 codes，开关就只改了页面、照样分析买不起的票。
    # 默认关闭时 affordable_filtered=0，codes 原样返回。
    codes = _codes_after_affordable_filter(codes, result_doc)
    result_doc["buy_line"] = BUY_MIN
    result_doc["above_buy_line"] = above_buy_line
    result_doc["min_factor_coverage"] = MIN_FACTOR_COVERAGE
    result_doc["blocked_by_coverage"] = blocked_by_coverage
    result_doc["theme_dedup"] = theme_dedup
    # 防御档在风控那一步还会再拦一次：把「真能买」的只数提前算出来，
    # 否则页面显示「6 只可买」，实际下单只可能成交 2 只。
    allow_broad = bool(regime_info.get("allow_buy_broad"))
    itypes = candidates.get("_itype")
    regime_blocked = 0
    blocked_buyable = 0
    if itypes is not None:
        blocked_mask = itypes.map(lambda t: _blocked_by_regime(t, allow_broad))
        regime_blocked = int(blocked_mask.sum())
        buyable_mask = candidates.get("_buyable")
        if buyable_mask is not None:
            blocked_buyable = int(
                (buyable_mask.fillna(False).astype(bool) & blocked_mask).sum())
    summary = result_doc["summary"]
    # 单标上限有没有乘大盘系数：落库留痕，事后从库里就能判断某天用的是哪套口径
    # （开关打开时 `_allocate` 已经把 cap_scale 写进它自己的 summary，那个 dict 不进
    # 文档；这里补一个持久化字段）。`run_screening` 没有 cap_scale 参数，系数只能
    # 现取一次 `_get_cap_scale()`，与分配阶段的口径同源。
    doc_cap_scale = _get_cap_scale()
    if doc_cap_scale is not None:
        summary["cap_scale"] = float(doc_cap_scale)
        summary["cap_includes_regime_scale"] = True
    summary["regime"] = regime_info.get("regime")
    summary["regime_allow_broad_only"] = allow_broad
    summary["regime_blocked_count"] = regime_blocked
    summary["buyable_in_regime_count"] = max(0, summary.get("buy_count", 0) - blocked_buyable)
    # 名额证据：优先用分配阶段算好的值（`_attach_recommendations` 挂在 attrs 上）；
    # 拿不到（空候选/提前返回/降级）时按同一口径从账户上下文重算 —— 任何返回
    # 路径的 summary["slots"] 都是确定的三个 int。
    _apply_slots_summary(summary, candidates=candidates, ctx=ctx,
                         max_stocks=max_stocks)
    if regime_blocked:
        logger.info("选股：当前 %s，风控将再拦 %d 只（宽基/策略 ETF 才放行）",
                    regime_info.get("regime"), regime_blocked)
    for row in result_doc.get("candidates") or []:
        row["regime_blocked"] = _blocked_by_regime(row.get("instrument_type"), allow_broad)
    # 顶部「建议买入合计」是分到仓位的金额，含未过买入线与防御档会拦的标的；
    # 再给两个更窄的口径，页面才能说清「这堆钱里真能下手的是多少」。
    amount_total, amount_buyable, amount_in_regime = _amount_breakdown(
        result_doc["candidates"])
    summary["total_recommend_amount_allocated"] = amount_total
    summary["total_recommend_amount_buyable"] = amount_buyable
    summary["total_recommend_amount_in_regime"] = amount_in_regime
    if theme_dedup["replaced"]:
        logger.info("选股：同题材最多 %d 只，替换掉 %d 只重复题材候选",
                    max_per_theme, theme_dedup["replaced"])
    if news_quality is not None:
        # 与 stage_seconds 并列的观测键（不改它的 6 键结构）：只在本次真的跑了
        # LLM 新闻研判时写 —— 空输入那一轮没调用，写进去就是上一轮的数字。
        summary["news_quality"] = news_quality
    # 阶段耗时：只在真正产出候选的这条路径上写（零候选/异常路径没有完整的四段，
    # 写进去就是半个键）。total 是进入 run_screening 到落库前的墙钟，不含这次
    # 写入本身 —— 耗时数字要随这次写入带出去，没法把自己算进去。
    stage_times["total"] = round(time.monotonic() - stage_t0, 3)
    summary["stage_seconds"] = _stage_seconds_summary(stage_times)
    _log_stage_seconds(summary["stage_seconds"])
    _check_screening_invariants(result_doc, ctx, max_position_pct, max_stocks,
                                deploy_cash_pct, lot_size)
    if save:
        inserted = _insert_screening_doc(result_doc, strict=True)
        result_doc["save_status"] = "saved" if inserted else "failed"

    slots = summary["slots"]
    logger.info(f"选股完成，候选股 {len(codes)} 只: {codes} "
                f"slots={slots['held']}/{slots['max_stocks']}(new={slots['new_slots']})")
    _resolve_no_candidates(mode)
    if return_result:
        return result_doc
    return codes


def _current_cash(mode: Optional[str]) -> tuple[Optional[float], Optional[str]]:
    """当前实时可用资金（只读，不写库）。

    与生成时快照分离：历史记录的 available_cash/summary 永不因实时账户变化改写。
    返回 (cash, 读取时间戳)。
    """
    try:
        if mode == "real":
            from backend.mysql_db import get_account_summary
            summary = get_account_summary()
            if not summary:
                return None, None
            return float(summary.get("available_cash") or 0), str(summary.get("update_time") or "")
        from backend import storage
        account = storage.get_account()
        if not account:
            return None, None
        return float(account.get("cash") or 0), str(account.get("updated_at") or "")
    except Exception as e:
        logger.warning("读取当前可用资金失败: %s", e)
        return None, None


def get_latest_screening(mode: Optional[str] = None) -> dict:
    """
    读取最近一次选股结果（供 API 查询）。mode=None 时不过滤。

    返回 ``{"candidates": [...], "summary": {...}, "screened_at": ..., "date": ...}``。
    summary 是生成时快照（E：历史数据不随实时账户漂移）；实盘模式的当前可用
    资金放在独立的 current_cash / current_cash_at 字段里。
    """
    from backend.db import get_db
    db = get_db()
    if db is None:
        return {"candidates": [], "summary": {}}
    try:
        query = {"mode": mode} if mode else {}
        doc = db["screening_results"].find_one(
            query, sort=[("screened_at", -1)],
            projection={"_id": 0}
        )
        if not doc:
            return {"candidates": [], "summary": {}}

        cands = doc.get("candidates", [])
        summary = doc.get("summary")

        # 兼容旧文档：没有 summary 时从候选携带的生成时 available_cash 计算，
        # 这是落库的数据，不是实时覆盖（E）
        if not summary and cands:
            total_rec = sum(float(c.get("recommend_amount") or 0) for c in cands)
            avail = float(cands[0].get("available_cash") or 0) if cands else 0
            summary = {
                "available_cash":         round(avail, 2),
                "total_recommend_amount": round(total_rec, 2),
                "remaining_cash":         round(avail - total_rec, 2),
                "usage_pct":              round(total_rec / avail * 100, 2) if avail else 0,
                "buy_count":              sum(1 for c in cands
                                             if c.get("can_buy")
                                             and c.get("buyable", True)),
                "buyable_count":          sum(1 for c in cands
                                             if c.get("buyable", True)),
                "allocatable_count":      sum(1 for c in cands if c.get("can_buy")),
                "total_count":            len(cands),
                "snapshot": True,
            }

        result = {
            "candidates": cands,
            "summary":    summary or {},
            "screened_at": str(doc.get("screened_at", "")),
            "date":       doc.get("date", ""),
            "total":      doc.get("total", 0),
            "analysis_type": doc.get("analysis_type", "single"),
            "rounds": doc.get("rounds"),
            "valid_rounds": doc.get("valid_rounds"),
            "comparison": doc.get("comparison"),
            # 门槛口径必须随结果一起出去：只写进库不返回，前端就只能靠猜，
            # 「15 只全可买」和「15 只全在买入线下面」在页面上长得一模一样。
            "buy_line":            doc.get("buy_line"),
            "above_buy_line":      doc.get("above_buy_line"),
            "min_factor_coverage": doc.get("min_factor_coverage"),
            "blocked_by_coverage": doc.get("blocked_by_coverage"),
            "conditions":          doc.get("conditions") or {},
            "result_status":       doc.get("result_status"),
            "result_message":      doc.get("result_message"),
        }
        # E：当前现金单独字段，不复用历史 available_cash，历史记录不被改写
        eff_mode = mode or doc.get("mode")
        current_cash, current_cash_at = _current_cash(eff_mode)
        if current_cash is not None:
            result["current_cash"] = round(current_cash, 2)
            result["current_cash_at"] = current_cash_at or ""
        return result
    except Exception as e:
        logger.warning(f"读取选股结果失败: {e}")
        return {"candidates": [], "summary": {}}


def get_screening_history(mode: Optional[str] = None, limit: int = 50) -> list[dict]:
    """
    返回选股历史列表（不含 candidates 详情，仅摘要信息），按时间倒序。

    每条记录包含 ``_id, screened_at, date, mode, total, summary``。
    """
    from backend.db import get_db
    db = get_db()
    if db is None:
        return []
    try:
        query = {"mode": mode} if mode else {}
        cursor = db["screening_results"].find(
            query,
            projection={"candidates": 0},  # 不返回大字段
        ).sort("screened_at", -1).limit(limit)

        results = []
        for doc in cursor:
            cands_count = doc.get("total", 0)
            summary = doc.get("summary", {})
            results.append({
                "id":          str(doc["_id"]),
                "screened_at": str(doc.get("screened_at", "")),
                "date":        doc.get("date", ""),
                "mode":        doc.get("mode", ""),
                "total":       cands_count,
                "summary":     summary,
            })
        return results
    except Exception as e:
        logger.warning(f"读取选股历史失败: {e}")
        return []


def get_screening_by_id(screening_id: str) -> dict:
    """按 _id 查询某一次选股的完整结果（含 candidates）。"""
    from backend.db import get_db
    from bson import ObjectId
    db = get_db()
    if db is None:
        return {"candidates": [], "summary": {}}
    try:
        doc = db["screening_results"].find_one(
            {"_id": ObjectId(screening_id)},
            projection={"_id": 0},
        )
        if not doc:
            return {"candidates": [], "summary": {}}

        cands = doc.get("candidates", [])
        summary = doc.get("summary")
        if not summary and cands:
            total_rec = sum(float(c.get("recommend_amount") or 0) for c in cands)
            avail = float(cands[0].get("available_cash") or 0) if cands else 0
            summary = {
                "available_cash":         round(avail, 2),
                "total_recommend_amount": round(total_rec, 2),
                "remaining_cash":         round(avail - total_rec, 2),
                "usage_pct":              round(total_rec / avail * 100, 2) if avail else 0,
                "buy_count":              sum(1 for c in cands
                                             if c.get("can_buy")
                                             and c.get("buyable", True)),
                "buyable_count":          sum(1 for c in cands
                                             if c.get("buyable", True)),
                "allocatable_count":      sum(1 for c in cands if c.get("can_buy")),
                "total_count":            len(cands),
                "snapshot": True,
            }

        result = {
            "candidates": cands,
            "summary":    summary or {},
            "screened_at": str(doc.get("screened_at", "")),
            "date":       doc.get("date", ""),
            "total":      doc.get("total", 0),
            "analysis_type": doc.get("analysis_type", "single"),
            "rounds": doc.get("rounds"),
            "valid_rounds": doc.get("valid_rounds"),
            "comparison": doc.get("comparison"),
            # 门槛口径必须随结果一起出去：只写进库不返回，前端就只能靠猜，
            # 「15 只全可买」和「15 只全在买入线下面」在页面上长得一模一样。
            "buy_line":            doc.get("buy_line"),
            "above_buy_line":      doc.get("above_buy_line"),
            "min_factor_coverage": doc.get("min_factor_coverage"),
            "blocked_by_coverage": doc.get("blocked_by_coverage"),
            "conditions":          doc.get("conditions") or {},
            "result_status":       doc.get("result_status"),
            "result_message":      doc.get("result_message"),
        }
        # E：当前现金单独字段；历史快照永不随实时账户改写
        current_cash, current_cash_at = _current_cash(doc.get("mode"))
        if current_cash is not None:
            result["current_cash"] = round(current_cash, 2)
            result["current_cash_at"] = current_cash_at or ""
        return result
    except Exception as e:
        logger.warning(f"按ID读取选股结果失败: {e}")
        return {"candidates": [], "summary": {}}


def run_multi_round_screening(mode: str = "sim", rounds: Optional[int] = None,
                              round_callback=None) -> dict:
    """
    连续执行多轮选股，中间轮次不落库，只将最终综合结果写入 MongoDB。

    最终结果会把多轮候选按出现频率、平均排名、评分稳定性、策略共振排序，
    然后使用一次一致的资金/持仓/价格输入做统一分配（B 节：逐轮金额/数量只作
    内存中的比较证据，不直接充当最终可执行数量）。

    round_callback(i, phase, label, message)：每轮实际开始/结束/失败时回调，
    供前端进度真实更新（phase ∈ start | end | error）。
    任何一轮失败都会如实记录；全部轮次失败时返回明确的失败文档，不伪装成功。
    最终保存失败抛 ScreeningSaveError。
    """
    if rounds is None:
        from backend.config import get_config
        rounds = get_config().get("screening", {}).get("deep_rounds", 3)
    rounds = max(2, min(int(rounds or 3), 10))
    snapshots = []
    failed_rounds = []
    empty_rounds = 0
    degraded_rounds = 0
    for idx in range(rounds):
        label = f"第 {idx + 1} 轮选股"
        if round_callback:
            round_callback(idx, "start", label, "执行中间轮次，不落库...")
        try:
            doc = run_screening(mode=mode, save=False, return_result=True)
        except Exception as e:
            logger.warning("多轮深度选股：%s 失败：%s", label, e)
            failed_rounds.append(idx + 1)
            if round_callback:
                round_callback(idx, "error", label, f"本轮失败：{str(e)[:80]}")
            continue
        if doc and doc.get("candidates"):
            doc["round_index"] = idx + 1
            snapshots.append(doc)
        elif doc and doc.get("result_status") in ("no_candidates", "disabled", "degraded"):
            # P2-2：合法零候选/选股关闭/行情降级 ≠ 失败 —— 正常跑完，只是没有
            # 符合条件的标的。degraded 单独算失败会让「行情坏了」被记成
            # all_rounds_failed（错误归因），所以走同一分支；另外单独计数，
            # 让聚合文档能把「空」区分为市场结论还是行情坏（2026-11-23 静默事故）。
            empty_rounds += 1
            if doc.get("result_status") == "degraded":
                degraded_rounds += 1
        elif doc is None or not doc.get("candidates"):
            failed_rounds.append(idx + 1)
        if round_callback:
            picked = len(doc.get("candidates", [])) if doc else 0
            round_callback(idx, "end",
                           label,
                           f"选出 {picked} 只候选（未落库）")

    ctx = _load_account_context(mode)
    final_doc = _build_multi_round_doc(
        mode, rounds, snapshots, ctx,
        max_position_pct=_get_max_position_pct(), max_stocks=_get_max_stocks(),
        deploy_cash_pct=_get_deploy_cash_pct(), lot_size=_get_lot_size(),
        failed_rounds=failed_rounds, empty_rounds=empty_rounds,
        degraded_rounds=degraded_rounds,
        regime_allow_broad=bool(_current_regime().get("allow_buy_broad")),
        cap_scale=_get_cap_scale(),
    )
    if final_doc.get("candidates"):
        _check_screening_invariants(final_doc, ctx, _get_max_position_pct(),
                                    _get_max_stocks(), _get_deploy_cash_pct(),
                                    _get_lot_size())
    _insert_screening_doc(final_doc, strict=True)
    final_doc["save_status"] = "saved"
    logger.info(
        "多轮深度选股完成：有效轮次 %s/%s，零候选轮 %s（其中行情降级 %s），失败轮 %s，最终候选 %s 只",
        len(snapshots), rounds, empty_rounds, degraded_rounds, len(failed_rounds),
        final_doc.get("total", 0),
    )
    return final_doc


# ── 私有辅助 ──────────────────────────────────────────────────────

def _screening_conditions(*, enabled_types, min_amount, min_pct_chg, max_pct_chg,
                          min_vol_ratio, exclude_st, universe_rows, gates,
                          skipped_gates) -> dict:
    """本次选股实际执行了哪些门槛、哪些没执行 —— 跟着结果一起落库。

    以前只有「零候选」分支才记条件；正常出候选时，谁也看不出某条门槛根本没跑
    （例：备用行情源没有量比字段，配置里的 量比≥1.2 是空的）。
    """
    return {
        "instrument_types": sorted(enabled_types),
        "min_amount": min_amount,
        "min_volume_ratio": min_vol_ratio,
        "pct_chg_range": [min_pct_chg, max_pct_chg],
        "exclude_st": exclude_st,
        "universe_rows": int(universe_rows),
        "gate_funnel": [{"gate": name, "remaining": n} for name, n in gates],
        "skipped_gates": list(skipped_gates),
    }


def _candidate_gap_fields(row) -> dict:
    """候选 dict 的数据可用性两键：`qbot_evaluable` / `data_gap`。

    旧快照兼容：升级前落库的候选没有这两列（或缺值），这里必须给缺省值，
    不能因此把存量结果打成「没数据」——
    - `qbot_evaluable`：缺列 / NaN / None 一律 True（只有显式 False 才算数据不足）；
    - `data_gap`：空串 / NaN / "nan" 一律 None，其余原样带出。

    抽成纯函数是为了让「DataFrame → 落库候选 dict」这段白名单构造可单测：
    少写一个键，前端就会静默看不到「这只为什么没被推荐」。
    """
    return {
        "qbot_evaluable": _qbot_evaluable_value(row.get("qbot_evaluable")),
        "data_gap": _data_gap_value(row.get("data_gap")),
    }


# ── 一手成本与「买得起」证据（summary / screening.affordable_only）──────────
# 2026-11 生产账户总资产约 5,893 元、max_position_pct=0.20 → 单笔预算（= 单标
# 总持仓上限）约 1,178 元，只有股价 ≤11.79 元的标的买得起 100 股。15 个候选里
# 13 只一手买不起，summary["buyable_count"] 却仍报 2–4 只 —— 页面/日报在骗人。
# 这里给每个候选补 lot_cost（一手成本）、给 summary 补买得起/买不起计数，并加
# 一个默认关闭的 screening.affordable_only 开关（打开才剔除买不起的候选）。
# 纯观测：不改分数/顺序/名额/金额；默认路径只多键，选股结果逐字节一致。

def _lot_cost(price, lot_size: int = 100) -> Optional[float]:
    """一手成本 = round(price × lot_size, 2)；价格非法/≤0/非有限值 → None。

    lot_size 默认 100（A 股/场内 ETF 一手），与 `_money_rule_text` 的
    「每手 lot_size」同口径；调用方传 `_get_lot_size()`。
    """
    value = _to_float(price)
    if value is None or not math.isfinite(value) or value <= 0:
        return None
    try:
        shares = int(lot_size)
    except (TypeError, ValueError):
        shares = 100
    if shares <= 0:
        shares = 100
    raw = value * shares
    if not math.isfinite(raw) or raw <= 0:
        return None
    return round(raw, 2)


def _annotate_affordability(candidates, budget, lot_size: int = 100,
                            *, drop_unaffordable: bool = False):
    """纯函数：给候选补一手成本，统计买得起/买不起，按需剔除买不起的。

    参数：
    - candidates：候选 dict 列表（`_screening_doc_from_records` 的 records）；
    - budget：本轮「单笔预算」= 单标总持仓上限（元），见 `_budget_per_slot`；
    - lot_size：一手股数，默认 100；
    - drop_unaffordable：`screening.affordable_only` 打开时为 True —— 返回的
      list 只留买得起的，被剔除的只数记在 `affordable_filtered`。

    返回 (candidates_after, stats)：
    - candidates_after：新的 list[dict]，原 list / 原 dict 不被改动，每个 dict
      末尾多一个 `lot_cost`；
    - stats：`unaffordable_count` / `affordable_count` / `affordable_filtered`，
      统计的是**返回的** candidates（剔除后 unaffordable_count 自然是 0）。

    边界：
    - price 非法（None/NaN/≤0）→ `lot_cost=None`：既不算买得起，也不算买不起；
    - budget 读不到或 ≤0（账户上下文不可用）→ 无法判断：两个计数都是 0，且
      绝不过滤 —— 账户读取失败不能把候选全剔掉；
    - 一手成本严格大于预算才算买不起，恰好相等算买得起。
    """
    budget_value = _to_float(budget)
    if budget_value is None or not math.isfinite(budget_value) or budget_value <= 0:
        budget_value = None

    annotated: list[dict] = []
    for row in candidates or []:
        item = dict(row)
        item["lot_cost"] = _lot_cost(item.get("price"), lot_size)
        annotated.append(item)

    def _is_unaffordable(item: dict) -> bool:
        cost = item.get("lot_cost")
        return budget_value is not None and cost is not None and cost > budget_value

    kept = annotated
    filtered = 0
    if drop_unaffordable and budget_value is not None:
        kept = [it for it in annotated if not _is_unaffordable(it)]
        filtered = len(annotated) - len(kept)
    unaffordable_count = sum(1 for it in kept if _is_unaffordable(it))
    affordable_count = sum(
        1 for it in kept
        if budget_value is not None and it.get("lot_cost") is not None
        and it["lot_cost"] <= budget_value)
    return kept, {
        "unaffordable_count": int(unaffordable_count),
        "affordable_count": int(affordable_count),
        "affordable_filtered": int(filtered),
    }


def _budget_per_slot(ctx: Optional[AccountContext]) -> float:
    """本轮「单笔预算」= 单标总持仓上限（元），与 `_allocate` 的 stock_cap 同源。

    = 账户总资产 × max_position_pct（`_get_max_position_pct()`，与
    `_attach_recommendations` 一样至少按 0.01 算）；打开
    `screener_cap_includes_regime_scale` 时再乘 `_get_cap_scale()`，与
    `_allocate` 的 cap_scale 完全同口径 —— 不另写一套预算算法。

    账户上下文不可用（ctx.ok=False / 读不到总资产）→ 0.0：调用方据此把
    「买不买得起」判为未知，绝不能把 0 当成「一只都买不起」。
    """
    if ctx is None or not getattr(ctx, "ok", False):
        return 0.0
    total_assets = _to_float(getattr(ctx, "total_assets", 0.0))
    if total_assets is None or not math.isfinite(total_assets) or total_assets <= 0:
        return 0.0
    pct = _to_float(_get_max_position_pct())
    if pct is None or not math.isfinite(pct):
        pct = 0.2
    cap = total_assets * max(pct, 0.01)
    scale = _get_cap_scale()
    if scale is not None:
        scale_value = _to_float(scale)
        if scale_value is None or not math.isfinite(scale_value):
            scale_value = 1.0
        cap *= max(scale_value, 0.0)
    if not math.isfinite(cap) or cap <= 0:
        return 0.0
    return round(cap, 2)


def _get_affordable_only() -> bool:
    """`screening.affordable_only` 开关（默认 False）。

    默认关闭：候选列表与改动前一致，只在 summary 里多写证据键。打开后才把
    「一手成本 > 单笔预算」的候选从 candidates 里剔除，剔除只数写进
    summary["affordable_filtered"]。兼容 YAML 字符串写法（"false"/"0" 是假，
    见 `_config_bool`）。
    """
    try:
        from backend.config import get_config
        screening_cfg = (get_config() or {}).get("screening")
        if not isinstance(screening_cfg, dict):
            return False
        return _config_bool(screening_cfg.get("affordable_only", False))
    except Exception as e:
        logger.warning("读取 affordable_only 失败，按关闭处理: %s", e)
        return False


def _codes_after_affordable_filter(codes: list[str], result_doc: dict) -> list[str]:
    """按需把返回的 codes 裁到 doc 里剩下的候选；未过滤时原样返回。

    `run_screening(..., return_result=False)` 返回的是 codes 而不是 doc，而
    `scheduler.py` 正是拿这份 codes 去跑深度分析。affordable_only 打开时只过滤
    doc 不裁 codes，开关就只改了页面、照样分析买不起的票。
    """
    summary = result_doc.get("summary") or {}
    if not summary.get("affordable_filtered"):
        return codes
    return [r.get("code") for r in result_doc.get("candidates") or []
            if r.get("code")]


def _build_screening_doc(df, codes: list[str], mode: str = "sim",
                         ctx: Optional[AccountContext] = None,
                         deploy_cash_pct: Optional[float] = None,
                         conditions: Optional[dict] = None) -> dict:
    records = []
    for _, row in df.iterrows():
        records.append(_clean_value({
            "code":      str(row.get("code", "")),
            "name":      str(row.get("name", "")),
            "instrument_type": row.get("_itype"),
            "price":     row.get("price"),
            "pct_chg":   row.get("pct_chg"),
            "amount":    row.get("amount"),
            "amount_is_proxy": row.get("amount_is_proxy"),
            # 口径来源：prev_settled_amount（上一交易日定稿成交额）/
            # market_cap（市值）/ shares（最新份额）。前端与推荐理由据此措辞，
            # 避免把「用市值顶替成交额」和「用昨日成交额兜底」说成一回事。
            "amount_proxy_kind": row.get("amount_proxy_kind"),
            "vol_ratio": row.get("vol_ratio"),
            "pe":        row.get("pe"),
            "pb":        row.get("pb"),
            "total_mv":  row.get("total_mv"),
            "score":     row.get("score"),
            "factor_scores": row.get("factor_scores"),
            "rel_strength": _to_float(row.get("rel_strength")),
            "qbot_strategy_score": row.get("qbot_strategy_score"),
            "qbot_strategy_summary": row.get("qbot_strategy_summary"),
            "qbot_strategy_signals": row.get("qbot_strategy_signals"),
            "qbot_model_extensions": row.get("qbot_model_extensions"),
            "qbot_factor_coverage": _to_float(row.get("qbot_factor_coverage")),
            # 数据可用性：False = 本轮因 K 线不足没真正复核，页面/分析层据此
            # 不要把它当「中性分」；data_gap 说明缺的是什么。
            **_candidate_gap_fields(row),
            "news_sentiment_score": _to_float(row.get("news_sentiment_score")),
            "news_sentiment_summary": row.get("news_sentiment_summary"),
            "news_headlines": row.get("news_headlines"),
            "news_llm_sentiment": row.get("news_llm_sentiment"),
            "news_llm_risk_flag": row.get("news_llm_risk_flag"),
            "news_llm_summary": row.get("news_llm_summary"),
            "recommend_amount": row.get("recommend_amount"),
            "recommend_quantity": row.get("recommend_quantity"),
            "recommend_lots": row.get("recommend_lots"),
            "recommend_weight_pct": row.get("recommend_weight_pct"),
            "available_cash": row.get("available_cash"),
            "can_buy": row.get("can_buy"),
            "_is_held": row.get("_is_held"),
            "recommend_reason": row.get("recommend_reason"),
            "detail": row.get("detail"),
        }))

    return _screening_doc_from_records(
        records, codes, mode, ctx=ctx, deploy_cash_pct=deploy_cash_pct,
        extra={"conditions": conditions} if conditions else None,
    )


def _screening_doc_from_records(records: list[dict], codes: list[str], mode: str,
                                extra: Optional[dict] = None,
                                ctx: Optional[AccountContext] = None,
                                deploy_cash_pct: Optional[float] = None) -> dict:
    """汇总字段：生成时快照口径。

    - available_cash / total_recommend_amount / remaining_cash / usage_pct
      全部按生成时的账户上下文计算并落库（历史查询不得改写，见 get_latest_screening）；
    - ctx 提供时附 deploy_budget / budget_used_pct / snapshot=true。
    - 每个候选补 `lot_cost`（一手成本）；summary 补 `unaffordable_count` /
      `affordable_count` / `budget_per_slot` / `affordable_filtered`，并把
      `buyable_count` 再扣掉买不起一手的只数（见 `_annotate_affordability`）。
      `screening.affordable_only` 打开时买不起的候选在这里就被剔除。
    """
    # 「可买」= 真能买（技术分过买入线 + 因子覆盖够）且仓位分得出钱。
    # 以前这里只数 can_buy（分到仓位就算「可买」），于是「0 只越过买入线」的
    # 日子里页面照样显示「15/15 只可买」—— 和真正可买的一天长得一样。
    for r in records:
        r["buyable"] = _row_buyable(r)
    # 一手成本 / 买得起证据：lot_cost 落在每个候选 dict 末尾；买不起的只数从
    # buyable_count 里扣掉。默认关闭 affordable_only 时只加键、不动候选；
    # 打开时在这里就把买不起的剔掉，后面的金额/计数/候选都描述最终列表。
    budget_per_slot = _budget_per_slot(ctx)
    records, afford = _annotate_affordability(
        records, budget_per_slot, lot_size=_get_lot_size(),
        drop_unaffordable=_get_affordable_only())
    affordable_filtered = afford["affordable_filtered"]
    if affordable_filtered:
        logger.info(
            "选股：单笔预算 %.2f 元，%d 只候选一手买不起已剔除（剩余 %d 只）",
            budget_per_slot, affordable_filtered, len(records))
    total_recommend = sum(float(r.get("recommend_amount") or 0) for r in records)
    avail = float(records[0].get("available_cash") or 0) if records else 0
    if ctx is not None and getattr(ctx, "ok", False):
        avail = round(getattr(ctx, "available_cash", 0.0) or 0.0, 2)
    remaining = round(avail - total_recommend, 2)
    allocatable = [r for r in records if r.get("can_buy")]
    buyable = [r for r in records if r.get("buyable")]
    buy_count = len([r for r in allocatable if r.get("buyable")])
    # 本轮因数据不足（K 线不够）被排除的只数：这些标的拿到的 0.5 只是占位分，
    # 不能算进「可买」，所以单独计数给页面/日报解释「为什么候选变少了」。
    qbot_unevaluable = sum(
        1 for r in records if not _qbot_evaluable_value(r.get("qbot_evaluable")))
    summary = {
        "available_cash":         round(avail, 2),
        "total_recommend_amount": round(total_recommend, 2),
        "remaining_cash":         remaining,
        "usage_pct":              round(total_recommend / avail * 100, 2) if avail else 0,
        "buy_count":              buy_count,
        # 「可买」再扣一手买不起：必须在 *buyable 里* 扣，不能拿全体
        # unaffordable_count 去减 —— 后者含本来就不 buyable 的候选，会把真
        # 买得起的那些一起抹掉（2 只可买 + 13 只不可买且买不起 → 减成 0）。
        # 预算未知（budget_per_slot<=0）或价格缺失时一律按「买得起」算，
        # 与 `_annotate_affordability` 的「不知道该不该剔就绝不剔」同口径。
        "buyable_count":          sum(
            1 for r in buyable
            if r.get("lot_cost") is None or budget_per_slot <= 0
            or r["lot_cost"] <= budget_per_slot),
        "allocatable_count":      len(allocatable),
        "qbot_unevaluable":       qbot_unevaluable,
        "total_count":            len(records),
        "snapshot":               True,   # E：本 summary 是生成时快照，不再被实时资金覆盖
    }
    # 名额证据：与候选数/可买数并列 —— 只有候选数时，「今天没信号」和
    # 「今天名额满了」在摘要里长得一模一样。单轮路径随后会用分配阶段算好的
    # 值覆盖这里（见 run_screening），零候选/降级路径就靠这一份兜底。
    _apply_slots_summary(summary, ctx=ctx)
    # 一手成本/买得起证据：追加在既有键（含 slots）之后，关闭 affordable_only
    # 时既有键的位置/顺序一个都不动。buyable_count 已在上面扣掉买不起的只数
    # （生产 15 只候选里有 13 只买不起一手，原来的 2–4 只是假的可买）。
    summary["unaffordable_count"] = afford["unaffordable_count"]
    summary["affordable_count"] = afford["affordable_count"]
    summary["budget_per_slot"] = budget_per_slot
    summary["affordable_filtered"] = affordable_filtered
    if qbot_unevaluable:
        logger.warning(
            "选股：%d 只候选因K线数据不足（data_gap）被排除，本轮不参与推荐",
            qbot_unevaluable)
    if allocatable and not buy_count:
        logger.warning(
            "选股：%d 只候选分得出仓位，但没有一只越过买入线（技术分≥%.2f 且因子覆盖≥%.0f%%），"
            "本轮分析不可能产出「买入」", len(allocatable), _buy_line_value(),
            MIN_FACTOR_COVERAGE * 100)
    if ctx is not None and getattr(ctx, "ok", False) and deploy_cash_pct:
        budget = round((getattr(ctx, "available_cash", 0.0) or 0.0) * deploy_cash_pct, 2)
        summary["deploy_budget"] = budget
        summary["budget_used_pct"] = round(total_recommend / budget * 100, 2) if budget else 0
        summary["total_assets_snapshot"] = round(getattr(ctx, "total_assets", 0.0) or 0.0, 2)
    # 过滤开关打开时 total 必须等于剩下的候选数，否则页面又会出现「15 只候选 /
    # 2 条记录」；默认路径 len(records) == len(codes)，保持原值不动。
    total = len(records) if affordable_filtered else len(codes)
    doc = {
        "screened_at": datetime.now(),
        "date":        date.today().isoformat(),
        "mode":        mode,
        "total":       total,
        "candidates":  _clean_value(records),
        "summary":     summary,
    }
    if extra:
        doc.update(_clean_value(extra))
    return doc


def _alert_no_candidates(mode: str, gates: list[tuple[str, int]], universe_rows: int):
    """选股零候选告警（上升沿：未恢复前只发一次）。

    零候选意味着这套策略今天完全无法动作 —— 和「任务跑成功了」是两件事。
    以前它只在日志里留一行 warning，于是 2026-10-12~10-16 连续 5 个交易日
    零候选、一个文档都没落库，没有任何人发现。
    """
    try:
        from backend import alerts as alerts_mod
    except Exception as e:
        logger.warning("选股零候选告警通道不可用: %s", e)
        return
    funnel = " → ".join(f"{name}:{n}" for name, n in gates)
    try:
        alerts_mod.emit([alerts_mod.Alert(
            key=f"screening:no_candidates:{mode}",
            severity=alerts_mod.SEV_WARNING,
            title=f"选股零候选（{mode}）",
            detail=(f"{mode} 模式选股在全部过滤条件后剩余 0 只"
                    f"（起始行情 {universe_rows} 条）。逐级剩余 {funnel}。"
                    "若某一级直接归零，先查行情源，再怀疑市场。"),
            context={"mode": mode, "universe_rows": universe_rows,
                     "gate_funnel": [{"gate": n, "remaining": c} for n, c in gates]},
        )])
    except Exception as e:
        logger.warning("选股零候选告警发送失败: %s", e)


def _resolve_no_candidates(mode: str):
    """选股重新产出候选后撤销零候选告警。"""
    try:
        from backend import alerts as alerts_mod
        alerts_mod.resolve([f"screening:no_candidates:{mode}"])
    except Exception as e:
        logger.debug("撤销选股零候选告警失败: %s", e)


def _empty_doc(mode: str, status: str, message: str,
               conditions: Optional[dict] = None,
               ctx: Optional[AccountContext] = None) -> dict:
    """明确的状态文档：行情失败/合法零候选/选股关闭都不伪装成正常成功。

    ctx 只用于给 ``summary["slots"]`` 一个准确的已持有数；拿不到（选股关闭那条
    路径还没读账户）时按空仓兜底，三个键仍然是确定值。
    """
    extra = {
        "analysis_type": "single",
        "result_status": status,
        "result_message": message,
    }
    if conditions:
        extra["conditions"] = conditions
    return _screening_doc_from_records([], [], mode, extra, ctx=ctx)


def _insert_screening_doc(doc: dict, strict: bool = False):
    """落库选股结果。strict=True 时失败抛 ScreeningSaveError（保存才算成功）。"""
    from backend.db import get_db
    db = get_db()
    if db is None:
        if strict:
            raise ScreeningSaveError("MongoDB 不可用，选股结果保存失败")
        return None
    try:
        result = db["screening_results"].insert_one(_clean_value(doc))
        return result.inserted_id
    except Exception as e:
        logger.warning(f"写入 MongoDB 失败: {e}")
        if strict:
            raise ScreeningSaveError(f"选股结果保存失败: {e}")
        return None


def _save_to_mongo(df, codes: list[str], mode: str = "sim"):
    return _insert_screening_doc(_build_screening_doc(df, codes, mode))


def _build_multi_round_doc(mode: str, rounds: int, snapshots: list[dict],
                           ctx: AccountContext, *, max_position_pct: float,
                           max_stocks: int, deploy_cash_pct: float,
                           lot_size: int,
                           failed_rounds: Optional[list[int]] = None,
                           empty_rounds: int = 0,
                           degraded_rounds: int = 0,
                           regime_allow_broad: Optional[bool] = None,
                           cap_scale: Optional[float] = None) -> dict:
    """多轮综合文档：比较证据 + 一次一致输入的统一资金分配。

    - 逐轮金额/数量只保留在 multi_round.avg_recommend_* 里作为比较证据，
      不机械平均成最终可执行数量（100/200 股不可能平均成 150）。
    - 最终数量只由 _allocate 用一次一致的资金/持仓/价格输入决定，
      金额 = 价格 × 最终数量并按手数舍入，can_buy/手数/占比/剩余全部同源。
    - 观察/禁止买入标的数量和金额恒为零；AI 复核无法把禁止买入翻成正数建议。
    - ``cap_scale`` 与 `_allocate` 同义（None = 旧口径）；最终分配和 AI 否决后的
      重分配用同一个值，否则两次分配的口径会不一致。
    - 全部轮次失败 → 明确的失败文档（all_rounds_failed），不显示正常成功推荐；
    - P2-2：所有轮次都是合法零候选（无异常）→ result_status=no_candidates
      （正常空结果），与「全部失败」严格区分。
    - 至少一轮行情降级（价格整列不可用）且最终没有候选 → result_status=degraded，
      result_message 说明「N 轮中有 M 轮行情异常」，不得落成 no_candidates
      （否则体检只看最终文档时又是一天静默，2026-11-23 事故的多轮版本）。
    """
    failed_rounds = failed_rounds or []
    if not snapshots:
        doc = None
        if degraded_rounds:
            # 「空」不是市场结论，而是行情坏：至少一轮的价格整列不可用。
            message = (
                f"多轮选股未获得有效候选：{rounds} 轮中有 {degraded_rounds} 轮行情异常"
                "（价格整列不可用，已重试 1 次）"
                + (f"，另有 {len(failed_rounds)} 轮失败" if failed_rounds else "")
                + "，请先检查行情源")
            doc = _empty_doc(
                mode, "degraded", message,
                conditions={"rounds": rounds, "degraded_rounds": degraded_rounds,
                            "failed_rounds": failed_rounds,
                            "empty_rounds": empty_rounds},
                ctx=ctx)
            doc["analysis_type"] = "multi_round"
            doc["comparison"] = {
                "conclusion": message,
                "stable_codes": [], "watch_codes": [], "cautious_codes": [],
                "requested_rounds": rounds, "valid_rounds": 0,
                "failed_rounds": failed_rounds,
                "empty_rounds": empty_rounds,
                "degraded_rounds": degraded_rounds,
                "ai_reviewed": False,
            }
        elif not failed_rounds and empty_rounds >= rounds:
            # 每轮都正常跑完、只是没有符合筛选条件的标的 —— 合法零候选
            message = (
                f"多轮选股均无满足筛选条件的标的（{rounds}/{rounds} 轮合法零候选），"
                "建议放宽筛选条件或稍后重试")
            doc = _empty_doc(
                mode, "no_candidates", message,
                conditions={"rounds": rounds, "empty_rounds": empty_rounds,
                            "failed_rounds": []},
                ctx=ctx)
            doc["analysis_type"] = "multi_round"
            doc["comparison"] = {
                "conclusion": message,
                "stable_codes": [], "watch_codes": [], "cautious_codes": [],
                "requested_rounds": rounds, "valid_rounds": 0,
                "empty_rounds": empty_rounds,
                "ai_reviewed": False,
            }
        else:
            message = (
                f"多轮选股没有获得有效候选（{len(failed_rounds)}/{rounds} 轮失败，"
                f"{empty_rounds} 轮零候选），请检查行情源、筛选条件或稍后重试")
            doc = _empty_doc(
                mode, "all_rounds_failed", message,
                conditions={"rounds": rounds, "failed_rounds": failed_rounds,
                            "empty_rounds": empty_rounds},
                ctx=ctx)
            doc["analysis_type"] = "multi_round"
            # 让前端深选股面板能直接展示失败结论，而不是假装正常成功
            doc["comparison"] = {
                "conclusion": message,
                "stable_codes": [], "watch_codes": [], "cautious_codes": [],
                "requested_rounds": rounds, "valid_rounds": 0,
                "failed_rounds": failed_rounds,
                "empty_rounds": empty_rounds,
                "ai_reviewed": False,
            }
        # 顶层字段与正常多轮文档对齐，前端面板依赖
        doc["rounds"] = rounds
        doc["valid_rounds"] = 0
        doc["empty_rounds"] = empty_rounds
        if degraded_rounds:
            doc["degraded_rounds"] = degraded_rounds
        return doc

    buckets = {}
    max_rank = max((len(s.get("candidates", [])) for s in snapshots), default=1) or 1
    for snap in snapshots:
        round_index = snap.get("round_index")
        for rank, item in enumerate(snap.get("candidates", []), start=1):
            code = item.get("code")
            if not code:
                continue
            stat = buckets.setdefault(code, {
                "code": code,
                "name": item.get("name", ""),
                "items": [],
                "ranks": [],
                "rounds": [],
            })
            stat["items"].append(item)
            stat["ranks"].append(rank)
            stat["rounds"].append(round_index)

    rows = []
    for code, stat in buckets.items():
        items = stat["items"]
        representative = dict(items[-1])
        appear_count = len(items)
        appear_rate = appear_count / max(len(snapshots), 1)
        ranks = stat["ranks"]
        avg_rank = sum(ranks) / len(ranks)
        rank_score = max(0.0, 1 - (avg_rank - 1) / max(max_rank - 1, 1))
        scores = [_to_float(i.get("score")) for i in items if _to_float(i.get("score")) is not None]
        avg_score = sum(scores) / len(scores) if scores else 0
        score_range = max(scores) - min(scores) if len(scores) > 1 else 0
        score_consistency = max(0.0, 1 - score_range / max(abs(avg_score), 1))
        qbot_scores = [_to_float(i.get("qbot_strategy_score")) for i in items if _to_float(i.get("qbot_strategy_score")) is not None]
        avg_qbot = sum(qbot_scores) / len(qbot_scores) if qbot_scores else 0
        news_scores = [_to_float(i.get("news_sentiment_score")) for i in items if _to_float(i.get("news_sentiment_score")) is not None]
        avg_news = sum(news_scores) / len(news_scores) if news_scores else None
        # 比较证据：逐轮建议只用于解释稳定性，绝不充当最终可执行数量（B）
        rec_amounts = [_to_float(i.get("recommend_amount")) or 0 for i in items]
        rec_qtys = [int(i.get("recommend_quantity") or 0) for i in items]
        avg_recommend_amount = sum(rec_amounts) / len(rec_amounts) if rec_amounts else 0
        avg_recommend_quantity = int(sum(rec_qtys) / len(rec_qtys)) if rec_qtys else 0
        stability_score = (
            appear_rate * 0.45 +
            rank_score * 0.25 +
            score_consistency * 0.15 +
            max(0.0, min(avg_qbot or 0, 1.0)) * 0.15
        )
        decision = _multi_round_decision(stability_score, appear_count, len(snapshots), representative)
        representative.update({
            "multi_round": {
                "appear_count": appear_count,
                "valid_rounds": len(snapshots),
                "appear_rate": round(appear_rate * 100, 1),
                "rounds": stat["rounds"],
                "ranks": ranks,
                "avg_rank": round(avg_rank, 2),
                "best_rank": min(ranks),
                "avg_score": round(avg_score, 4),
                "score_range": round(score_range, 4),
                "score_consistency": round(score_consistency * 100, 1),
                "avg_qbot_strategy_score": round(avg_qbot, 4) if qbot_scores else None,
                "avg_news_sentiment_score": round(avg_news, 4) if avg_news is not None else None,
                # 以下两项只作「比较证据」，最终数量由统一分配决定，不从这里取
                "avg_recommend_amount": round(avg_recommend_amount, 2),
                "avg_recommend_quantity": avg_recommend_quantity,
                "stability_score": round(stability_score, 4),
                "decision": decision["label"],
                "reason": decision["reason"],
            },
            "recommend_reason": decision["reason"],
        })
        rows.append(representative)

    # 平票兜底：先按代码升序排一遍，再用稳定排序按多轮口径降序 —— 主键完全
    # 相同时保留的就是代码升序。旧版只排一次，平票保留的是输入顺序：同一批
    # 候选换个顺序进来，名次（以及随后的资金/名额分配）就会跟着变。
    rows.sort(key=lambda r: _norm_code(r.get("code")))
    rows.sort(key=_multi_round_sort_key, reverse=True)
    final_rows = rows[:max_rank]

    # ── B：统一分配（一次一致的资金/持仓/价格输入）──────────────────
    held_by_code = {h.get("code"): h for h in ctx.holdings if h.get("quantity", 0) > 0}
    allow_broad = bool(regime_allow_broad)
    prepared = []
    for r in final_rows:
        price = _to_float(r.get("price")) or 0
        lot_amount = price * lot_size if price > 0 else 0
        code = _norm_code(str(r.get("code", "")))
        held = held_by_code.get(code)
        decision = r.get("multi_round", {}).get("decision", "暂不采用")
        executable = decision in ("优先买入", "重点观察")
        block_note = _multi_round_block_reason(r, executable)
        if not block_note and _blocked_by_regime(_row_type(r), allow_broad,
                                                 code=code):
            block_note = "防御档暂停新开仓（只有宽基/策略 ETF 可买）"
        it = {
            "rank": len(prepared) + 1, "row": r, "code": code,
            "score_norm": 1.0 - len(prepared) / max(len(final_rows), 1),
            "price": price, "lot_amount": lot_amount, "lot_size": lot_size,
            "quantity": 0, "_is_held": bool(held),
            "_pre_blocked": bool(block_note),
            "held_mv": float(held.get("market_value") or 0) if held else 0.0,
            "allocation_note": block_note,
        }
        prepared.append(it)

    alloc = _allocate(prepared, ctx_ok=ctx.ok,
                      available_cash=float(getattr(ctx, "available_cash", 0) or 0),
                      total_assets=float(getattr(ctx, "total_assets", 0) or 0),
                      held_by_code=held_by_code,
                      max_position_pct=max_position_pct, max_stocks=max_stocks,
                      deploy_cash_pct=deploy_cash_pct, lot_size=lot_size,
                      cap_scale=cap_scale)
    deploy_budget = alloc["deploy_budget"]
    budget_remaining = alloc["budget_remaining"]
    held_count = alloc["held_count"]
    new_slots = alloc["new_slots"]
    available_cash = float(getattr(ctx, "available_cash", 0) or 0)
    total_assets = float(getattr(ctx, "total_assets", 0) or 0)
    money_rule = _money_rule_text(total_assets, available_cash, deploy_cash_pct,
                                  max_position_pct, max_stocks, lot_size,
                                  held_count, new_slots, deploy_budget,
                                  cap_scale=cap_scale)

    final_out = []
    for r, it in zip(final_rows, prepared):
        row = dict(r)
        _fill_alloc_row(row, it, available_cash=available_cash,
                        total_assets=total_assets, lot_size=lot_size,
                        money_rule=money_rule, deploy_budget=deploy_budget,
                        budget_remaining=budget_remaining, held_count=held_count,
                        new_slots=new_slots, ctx_ok=ctx.ok, ctx_error=ctx.error)
        final_out.append(row)

    codes = [r.get("code") for r in final_out if r.get("code")]
    conclusion = _multi_round_conclusion(final_out, len(snapshots), rounds)
    ai_review = _llm_multi_round_review(final_out, conclusion, mode, len(snapshots), rounds)
    vetoed: set[str] = set()
    has_ai_summary = False
    if ai_review:
        conclusion, vetoed = _merge_ai_multi_round_review(conclusion, final_out, ai_review)
        has_ai_summary = bool(conclusion.get("ai_summary"))
    else:
        conclusion["ai_reviewed"] = False
        conclusion["ai_degraded"] = True
        conclusion["ai_degraded_note"] = "AI 复核不可用，以上为程序结论。"
    if vetoed:
        # P1-3：AI 否决后按同一约束重新分配释放的额度，再落库校验
        final_out = _reallocate_after_veto(final_out, ctx, vetoed,
                                           max_position_pct=max_position_pct,
                                           max_stocks=max_stocks,
                                           deploy_cash_pct=deploy_cash_pct,
                                           lot_size=lot_size,
                                           cap_scale=cap_scale)
        codes = [r.get("code") for r in final_out if r.get("code")]
        conclusion["ai_vetoed_codes"] = sorted(vetoed)
    # P2-3：复核（含 AI 否决/重分配）结束后，以最终可执行状态刷新顶部结论分组，
    # 保证「优先买入/重点观察/执行顺序」里不会出现数量金额已清零的标的；
    # AI 给过总结文本时保留 AI 文本，否则用程序分组文案
    regroup = _multi_round_conclusion(final_out, len(snapshots), rounds)
    conclusion["stable_codes"] = regroup["stable_codes"]
    conclusion["watch_codes"] = regroup["watch_codes"]
    conclusion["cautious_codes"] = regroup["cautious_codes"]
    if not has_ai_summary:
        conclusion["conclusion"] = regroup["conclusion"]
    if failed_rounds:
        conclusion["failed_rounds"] = failed_rounds
        conclusion["conclusion"] = (
            f"有 {len(failed_rounds)} 轮执行失败（第 {'、'.join(map(str, failed_rounds))} 轮），"
            f"以下结论基于剩余 {len(snapshots)} 轮。{conclusion.get('conclusion', '')}")
    extra = {
        "analysis_type": "multi_round",
        "rounds": rounds,
        "valid_rounds": len(snapshots),
        "failed_rounds": failed_rounds,
        "empty_rounds": empty_rounds,
        "result_status": ("partial_failed" if failed_rounds else "ok"),
        "source_screened_at": [s.get("screened_at") for s in snapshots],
        "comparison": conclusion,
    }
    # ── 门槛口径：多轮路径也必须带出去 ────────────────────────────
    # 生产 `screening.deep_rounds=5`，实际走的就是这条多轮路径；而 buy_line /
    # above_buy_line / min_factor_coverage / conditions 原来只在单轮路径里写。
    # 结果就是页面永远拿不到「这一轮有没有一只可买」「哪条门槛被跳过」，
    # 前端只能显示「15 只候选」这种看起来正常的数字。
    stats = _gate_stats(final_out)
    extra.update({
        "buy_line": stats["buy_line"],
        "above_buy_line": stats["above_buy_line"],
        "min_factor_coverage": stats["min_factor_coverage"],
        "blocked_by_coverage": stats["blocked_by_coverage"],
    })
    inherited = _inherit_screening_conditions(snapshots)
    if inherited:
        inherited["rounds"] = rounds
        extra["conditions"] = inherited
    if stats["no_tech"]:
        logger.warning("选股（多轮）：%d 只候选没有技术分，无法判断是否越过买入线 %.2f",
                       len(final_out), stats["buy_line"])
    elif stats["above_buy_line"] == 0:
        if stats["blocked_by_coverage"]:
            logger.warning(
                "选股（多轮）：%d 只候选里 %d 只技术分≥%.2f 但因子覆盖不足（<%.0f%%）；"
                "最高技术分 %.3f",
                len(final_out), stats["blocked_by_coverage"], stats["buy_line"],
                stats["min_factor_coverage"] * 100, stats["tech_max"])
        else:
            logger.warning(
                "选股（多轮）：%d 只候选没有一只技术分达到买入线 %.2f（最高 %.3f），"
                "本轮分析只可能产出「持有」", len(final_out), stats["buy_line"],
                stats["tech_max"])
    return _screening_doc_from_records(final_out, codes, mode, extra,
                                       ctx=ctx, deploy_cash_pct=deploy_cash_pct)


def _buy_line_value() -> float:
    try:
        from backend.engine.signal_history import BUY_MIN
        return float(BUY_MIN)
    except Exception:  # pragma: no cover
        return 0.6


def _qbot_evaluable_value(value) -> bool:
    """`qbot_evaluable` 的归一化读取：只有显式 False 才算「数据不足」。

    旧返回值 / 老文档没有这个键（None/NaN），必须仍然当作可评估 —— 升级当天
    存量的「未复核」结果不能因此集体变成「不能买」，那是另一头的事故。
    """
    if value is None:
        return True
    try:
        if value != value:  # NaN 不等于自身（不依赖 numpy/pandas 的判定）
            return True
    except Exception:  # pd.NA 的三值逻辑会在 bool() 上抛异常
        pass
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "0", "no")
    try:
        return bool(value)
    except Exception:
        return True


def _data_gap_value(value):
    """`data_gap` 归一化：空串 / NaN / "nan" 一律当「没有缺口」（None）。

    老文档/旧快照可能把缺失写成 NaN（pandas 空值）或字符串 "nan"，原样带给
    页面会渲染成「data_gap=nan」；这里统一归一，其余值原样透传。
    """
    if value is None:
        return None
    try:
        if value != value:  # NaN 不等于自身（不依赖 numpy/pandas 判定）
            return None
    except Exception:  # pd.NA 的三值逻辑会在比较/布尔上抛异常
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text or text.lower() == "nan":
            return None
        return text
    return value


def _qbot_unevaluable_row(row) -> bool:
    """这一行是否因数据不足（K 线不够等）没被真正评估过。"""
    return not _qbot_evaluable_value(row.get("qbot_evaluable"))


def _qbot_unevaluable_note(data_gap=None) -> str:
    """数据不足的固定说明：页面/分析层据此判断「不是风控拦截，是没数据」。"""
    gap = data_gap if isinstance(data_gap, str) and data_gap else "bars"
    return f"K线数据不足，本轮不参与推荐（data_gap={gap}）"


def _row_buyable(row: dict) -> bool:
    """这一行是否「真能买」：技术分 ≥ 买入线，且因子覆盖 ≥ MIN_FACTOR_COVERAGE。

    覆盖率缺失按「证据不足」处理（False），不能因为没算出来就当成覆盖够。
    """
    tech = _to_float(row.get("qbot_strategy_score"))
    if tech is None or tech < _buy_line_value():
        return False
    cov = _to_float(row.get("qbot_factor_coverage"))
    if cov is None:
        return False
    return cov >= MIN_FACTOR_COVERAGE


def _multi_round_sort_key(row: dict):
    """多轮候选的排序口径：先「能不能买」，再「多轮一致性」。

    原来只按 stability_score 排，与买入线/覆盖率完全脱钩 —— 低于买入线的
    标的可以排在越线标的前面，先拿到资金和名额。
    """
    mr = row.get("multi_round") or {}
    return (
        bool(row.get("buyable", True)),
        mr.get("stability_score", 0),
        mr.get("appear_count", 0),
        -(mr.get("avg_rank", 99)),
    )


def _multi_round_block_reason(row: dict, executable: bool) -> str:
    """多轮候选拿不到资金的原因（空字符串=可以分配）。与选股侧同一口径。

    只有「明确不达标」才拦。字段缺失（老文档没有技术分/覆盖率、模拟盘某些
    轮次没算因子）不能因此清零资金 —— 那会变成「缺数据 = 不能买」的新失效
    模式，正是这一类问题反复被修掉的那一面。
    """
    try:
        from backend.engine.signal_history import BUY_MIN
    except Exception:  # pragma: no cover
        BUY_MIN = 0.6
    # 显式标记「数据不足」的标的先出局：它的技术分可能是 0.5 占位值，不能拿
    # 去和 BUY_MIN 比，否则「没数据」会重新变成「通过了买入线」。
    if _qbot_unevaluable_row(row):
        return _qbot_unevaluable_note(row.get("data_gap"))
    tech = _to_float(row.get("qbot_strategy_score"))
    cov = _to_float(row.get("qbot_factor_coverage"))
    if tech is not None and tech < BUY_MIN:
        return f"技术分 {tech:.3f} 未达买入线 {BUY_MIN:.2f}，不分配资金"
    if (tech is not None and tech >= BUY_MIN
            and cov is not None and cov < MIN_FACTOR_COVERAGE):
        return (f"因子覆盖 {cov * 100:.0f}% 低于 "
                f"{MIN_FACTOR_COVERAGE * 100:.0f}%，不分配资金")
    if not executable:
        label = (row.get("multi_round") or {}).get("decision", "暂不采用")
        return f"多轮判定：{label}，不分配资金"
    return ""


def _gate_stats(rows: list[dict]) -> dict:
    """从候选行算出「有几只可买 / 几只被覆盖率挡下 / 最高技术分」。

    与单轮路径同一判据：技术分 ≥ BUY_MIN，且因子覆盖 ≥ MIN_FACTOR_COVERAGE。
    """
    try:
        from backend.engine.signal_history import BUY_MIN
    except Exception:  # pragma: no cover - 极端情况下的兜底
        BUY_MIN = 0.6
    above = 0
    blocked = 0
    techs = []
    missing_cov = 0
    for r in rows or []:
        tech = _to_float(r.get("qbot_strategy_score"))
        if tech is None:
            continue
        techs.append(tech)
        if tech < BUY_MIN:
            continue
        cov = _to_float(r.get("qbot_factor_coverage"))
        if cov is None:
            # 没有覆盖率就别假装它覆盖够：按证据不足处理
            missing_cov += 1
            blocked += 1
        elif cov < MIN_FACTOR_COVERAGE:
            blocked += 1
        else:
            above += 1
    return {
        "buy_line": BUY_MIN,
        "above_buy_line": above,
        "blocked_by_coverage": blocked,
        "min_factor_coverage": MIN_FACTOR_COVERAGE,
        "tech_max": max(techs) if techs else 0.0,
        "no_tech": not techs,
        "missing_coverage": missing_cov,
    }


def _inherit_screening_conditions(snapshots: list[dict]) -> dict:
    """把最后一轮有效快照的门槛条件（跳过的门槛/漏斗/universe 规模）带上来。"""
    for snap in reversed(snapshots or []):
        cond = snap.get("conditions")
        if isinstance(cond, dict) and cond:
            return dict(cond)
    return {}


def _fill_alloc_row(row: dict, it: dict, *, available_cash: float, total_assets: float,
                    lot_size: int, money_rule: str, deploy_budget: float,
                    budget_remaining: float, held_count: int, new_slots: int,
                    ctx_ok: bool, ctx_error: str = "") -> dict:
    """统一回填：数量 → 金额/手数/占比/can_buy/资金测算文案/账户快照。

    单轮与多轮共用同一回填口径，保证「股数→金额→手数→占比→can_buy→剩余」
    全部同源一致。
    """
    qty = it["quantity"]
    price = it["price"]
    note = it["allocation_note"] or ""
    if not ctx_ok:
        note = f"账户数据读取失败（{ctx_error}），本轮不给出可执行建议"
    amount = round(qty * price, 2) if qty > 0 else 0.0
    weight_pct = round(amount / total_assets * 100, 2) if total_assets else 0.0
    row["recommend_amount"] = amount
    row["recommend_quantity"] = qty
    row["recommend_lots"] = qty // lot_size if lot_size else 0
    row["recommend_weight_pct"] = weight_pct
    row["available_cash"] = round(available_cash, 2)
    row["can_buy"] = bool(qty > 0)
    row["_is_held"] = it["_is_held"]
    base_reason = (row.get("recommend_reason") or "") + (
        f" 资金测算：{note}。" if note else " 资金测算：按统一口径分配。")
    row["recommend_reason"] = base_reason
    detail = dict(row.get("detail") if isinstance(row.get("detail"), dict) else {})
    detail["money_rule"] = money_rule
    detail["deploy_budget"] = round(deploy_budget, 2)
    detail["remaining_plan_cash"] = round(budget_remaining, 2)
    detail["account_snapshot"] = {
        "available_cash": round(available_cash, 2),
        "total_assets": round(total_assets, 2),
        "held_count": held_count,
    }
    row["detail"] = detail
    return row


def _reallocate_after_veto(final_out: list[dict], ctx: AccountContext,
                           vetoed: set, *, max_position_pct: float,
                           max_stocks: int, deploy_cash_pct: float,
                           lot_size: int,
                           cap_scale: Optional[float] = None) -> list[dict]:
    """AI 复核否决后重新分配（P1-3）。

    被否决的标的屏蔽出分配池，释放的额度按同一约束（本轮预算、单标总持仓
    上限、新开仓名额）重新分配到其余合格标的；被否决行保持
    can_buy=False、数量金额为 0。
    ``cap_scale`` 必须与首次分配一致（None = 旧口径），否则重分配会换口径。
    """
    if not vetoed:
        return final_out
    held_by_code = {h.get("code"): h for h in ctx.holdings if h.get("quantity", 0) > 0}
    prepared = []
    for i, r in enumerate(final_out):
        price = _to_float(r.get("price")) or 0
        lot_amount = price * lot_size if price > 0 else 0
        code = _norm_code(str(r.get("code", "")))
        held = held_by_code.get(code)
        decision = (r.get("multi_round") or {}).get("decision", "暂不采用")
        executable = decision in ("优先买入", "重点观察")
        blocked = code in vetoed or not executable
        note = ("AI 复核否决，不分配资金" if code in vetoed
                else (f"多轮判定：{decision}，不分配资金" if not executable else ""))
        # 数据不足的标的即使 AI 没否决、多轮判定是「优先买入」，也不能拿到
        # 资金：它的技术分只是 0.5 占位，重分配不能把它重新放回可买集合。
        if _qbot_unevaluable_row(r):
            blocked = True
            unevaluable_note = _qbot_unevaluable_note(r.get("data_gap"))
            note = (f"AI 复核否决，不分配资金；{unevaluable_note}"
                    if code in vetoed else unevaluable_note)
        prepared.append({
            "rank": i + 1, "row": r, "code": code, "score_norm": 0.0,
            "price": price, "lot_amount": lot_amount, "lot_size": lot_size,
            "quantity": 0, "_is_held": bool(held), "_pre_blocked": blocked,
            "held_mv": float(held.get("market_value") or 0) if held else 0.0,
            "allocation_note": note,
        })

    alloc = _allocate(prepared, ctx_ok=ctx.ok,
                      available_cash=float(getattr(ctx, "available_cash", 0) or 0),
                      total_assets=float(getattr(ctx, "total_assets", 0) or 0),
                      held_by_code=held_by_code,
                      max_position_pct=max_position_pct, max_stocks=max_stocks,
                      deploy_cash_pct=deploy_cash_pct, lot_size=lot_size,
                      cap_scale=cap_scale)
    deploy_budget = alloc["deploy_budget"]
    budget_remaining = alloc["budget_remaining"]
    held_count = alloc["held_count"]
    new_slots = alloc["new_slots"]
    available_cash = float(getattr(ctx, "available_cash", 0) or 0)
    total_assets = float(getattr(ctx, "total_assets", 0) or 0)
    money_rule = _money_rule_text(total_assets, available_cash, deploy_cash_pct,
                                  max_position_pct, max_stocks, lot_size,
                                  held_count, new_slots, deploy_budget,
                                  cap_scale=cap_scale)

    out = []
    for r, it in zip(final_out, prepared):
        row = dict(r)
        prev_qty = int(row.get("recommend_quantity") or 0)
        _fill_alloc_row(row, it, available_cash=available_cash,
                        total_assets=total_assets, lot_size=lot_size,
                        money_rule=money_rule, deploy_budget=deploy_budget,
                        budget_remaining=budget_remaining, held_count=held_count,
                        new_slots=new_slots, ctx_ok=ctx.ok, ctx_error=ctx.error)
        if it["quantity"] != prev_qty and row.get("can_buy"):
            row["recommend_reason"] = row["recommend_reason"] + "（AI 复核后重新分配）"
        out.append(row)
    logger.info("AI 复核否决 %d 只标的，已按统一口径重新分配释放额度", len(vetoed))
    return out


def _multi_round_decision(stability_score: float, appear_count: int, valid_rounds: int, item: dict) -> dict:
    can_buy = bool(item.get("can_buy"))
    signal_conflict = (item.get("detail") or {}).get("signal_conflict") if isinstance(item.get("detail"), dict) else None
    if signal_conflict:
        label = "冲突观察"
    elif appear_count == valid_rounds and stability_score >= 0.72 and can_buy:
        label = "优先买入"
    elif stability_score >= 0.58 and can_buy:
        label = "重点观察"
    elif stability_score >= 0.42:
        label = "谨慎观察"
    else:
        label = "暂不采用"
    reason = (
        f"{label}：{valid_rounds} 轮中出现 {appear_count} 次，"
        f"综合稳定分 {stability_score * 100:.0f} 分。"
    )
    if item.get("qbot_strategy_summary"):
        reason += f" 策略共振：{item.get('qbot_strategy_summary')}。"
    if item.get("news_llm_risk_flag"):
        reason += " 新闻研判存在风险预警，仓位需压低。"
    if signal_conflict:
        reason += f" 但近期存在卖出信号（{signal_conflict.get('created_at')}），本轮不建议直接买入。"
    return {"label": label, "reason": reason}


def _multi_round_conclusion(rows: list[dict], valid_rounds: int, requested_rounds: int) -> dict:
    """顶部结论分组（P2-3：必须以最终可执行状态为准）。

    - 优先买入组：程序判定优先买入 且 最终 can_buy=True
      （AI 复核否决的标的 can_buy 已归零，绝不能继续出现在「优先买入」里）；
    - 重点观察组：判定重点观察 且 can_buy=True；
    - 谨慎/冲突观察组：判定谨慎/冲突，或程序判定可执行但被 AI 复核否决 / 未放行
      （这些行数量金额为零，归入观察组并如实呈现）。
    """
    stable = [r for r in rows
              if r.get("multi_round", {}).get("decision") == "优先买入"
              and r.get("can_buy")]
    watch = [r for r in rows
             if r.get("multi_round", {}).get("decision") == "重点观察"
             and r.get("can_buy")]
    cautious = [r for r in rows
                if r.get("multi_round", {}).get("decision") in ("谨慎观察", "冲突观察")
                or r.get("multi_round", {}).get("ai_vetoed")
                or (r.get("multi_round", {}).get("decision") in ("优先买入", "重点观察")
                    and not r.get("can_buy"))]
    if stable:
        lead = "多轮结果存在稳定候选，建议优先关注高频出现且排名靠前的标的。"
    elif watch:
        lead = "多轮结果有可观察候选，但稳定性还没有达到直接买入级别。"
    elif cautious:
        lead = "多轮结果分歧较大，当前更适合等待下一次确认。"
    else:
        lead = "多轮结果没有形成有效共识，暂不建议根据本次选股新增仓位。"
    top_names = "、".join(f"{r.get('name')}({r.get('code')})" for r in rows[:3])
    if top_names:
        lead += f" 本次综合排序靠前：{top_names}。"
    return {
        "requested_rounds": requested_rounds,
        "valid_rounds": valid_rounds,
        "conclusion": lead,
        "stable_codes": [r.get("code") for r in stable],
        "watch_codes": [r.get("code") for r in watch],
        "cautious_codes": [r.get("code") for r in cautious],
    }


# ── 复核池 AI 评审的 token 台账（scene="candidate_review"） ──────────────────
# 复核池评审原来完全不进成本台账：一次评审最多两次 ``llm.invoke``（JSON 解析
# 失败后用 repair_prompt 再修一次），成本是双份的，报表里却看不见。下面几个
# 函数只做旁路计量：不改 prompt、不改解析、不改返回结构，也不改重试触发条件。


def _usage_token_number(value) -> Optional[int]:
    """把 usage 里的一个 token 数字归一成非负 int；脏值返回 ``None``。

    与 ``llm_usage._token_value`` 同口径：``None``、布尔值、负数、无法转 int
    都算「没拿到」；``0`` 是合法值（例如空输出）。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number >= 0 else None


def _llm_usage_payload(response) -> Optional[dict]:
    """从 ``response.usage_metadata`` 取 provider 回传的真实用量。

    只认两种键：``{"input_tokens", "output_tokens"}`` 与
    ``{"prompt_tokens", "completion_tokens"}``，且两段都必须能归一成非负
    int。缺一段、布尔值、负数、无法转 int、根本不是 dict —— 一律当「没拿到」
    返回 ``None``，由调用方回退到字符估算：宁可记 estimate，也不把部分真值
    冒充完整真值（与 ``llm_usage._resolve_token_source`` 的口径一致）。
    """
    usage = getattr(response, "usage_metadata", None)
    if not isinstance(usage, dict):
        return None
    for prompt_key, completion_key in (("prompt_tokens", "completion_tokens"),
                                       ("input_tokens", "output_tokens")):
        prompt_tokens = _usage_token_number(usage.get(prompt_key))
        completion_tokens = _usage_token_number(usage.get(completion_key))
        if prompt_tokens is None or completion_tokens is None:
            continue
        return {prompt_key: prompt_tokens, completion_key: completion_tokens}
    return None


def _record_review_usage(llm_cfg: dict, latency_ms: int, prompt_chars: int,
                         completion_chars: int, ok: bool,
                         error: Optional[str], extra: dict,
                         usage: Optional[dict]) -> None:
    """把一次复核池评审调用写进 token_usage 台账（旁路，永不抛）。

    ``usage`` 是 ``_llm_usage_payload`` 的结果：拿到真值就显式声明
    ``token_source="provider"``；没拿到就不传 usage，让 record 按字符估算。
    整个记录动作包在 try/except 里 —— 计量失败只留一条 debug 日志，绝不能
    因为台账把评审结果改掉。
    """
    try:
        from backend.engine import llm_usage

        llm_usage.record(
            model=llm_cfg["quick_model"],
            provider=llm_cfg.get("provider") or "unknown",
            scene="candidate_review",
            latency_ms=int(latency_ms),
            prompt_chars=int(prompt_chars),
            completion_chars=int(completion_chars),
            ok=bool(ok),
            error=None if error is None else str(error)[:200],
            extra=extra,
            usage=usage,
            token_source="provider" if usage is not None else None,
        )
    except Exception as e:  # pragma: no cover - 计量是旁路，不能影响评审
        logger.debug("[llm_usage] 复核池评审计量失败（已忽略）: %s: %s",
                     type(e).__name__, e)


def _invoke_review_llm(llm, prompt: str, llm_cfg: dict, extra: dict):
    """调用一次复核池评审 LLM 并计量，返回 ``(response, content_text)``。

    ``llm.invoke``（或取正文）抛异常时先记一条 ``ok=False``，再把**原异常**
    向上抛 —— 调用方原来的 try/except 继续负责降级，控制流与加计量之前完全
    一致。
    """
    started = time.monotonic()
    try:
        response = llm.invoke(prompt)
        content = _llm_content_to_text(response.content)
    except Exception as e:
        _record_review_usage(
            llm_cfg, int((time.monotonic() - started) * 1000), len(prompt), 0,
            False, f"{type(e).__name__}: {e}", extra, None)
        raise
    try:
        usage = _llm_usage_payload(response)
    except Exception:  # pragma: no cover - usage_metadata 是脏对象时不许影响评审
        usage = None
    _record_review_usage(
        llm_cfg, int((time.monotonic() - started) * 1000), len(prompt),
        len(content), True, None, extra, usage)
    return response, content


def _llm_multi_round_review(rows: list[dict], comparison: dict, mode: str,
                            valid_rounds: int, requested_rounds: int) -> Optional[dict]:
    """让 LLM 只基于多轮结构化结果做复核解释，不重算原始排名。"""
    if not rows:
        return None

    payload = {
        "mode": mode,
        "requested_rounds": requested_rounds,
        "valid_rounds": valid_rounds,
        "program_conclusion": comparison,
        "candidates": [_candidate_for_llm(r) for r in rows[:8]],
    }
    prompt = (
        "你是A股/ETF量化交易复核助手。程序已经完成多轮选股、稳定性排序和资金测算，"
        "你只能基于输入JSON做解释、风险复核和执行顺序，不得编造外部事实、新闻、财报或未来涨跌。\n\n"
        "复核原则：\n"
        "1. 不要推翻程序排序，只能在风险明显时降低建议强度。\n"
        "2. 优先考虑多轮都出现、平均排名靠前、稳定分高、策略共振较好、新闻风险低的标的。\n"
        "3. 如果多轮分歧大、新闻有风险预警、资金不足或建议数量为0，必须降低建议强度。\n"
        "4. 输出要简洁、可执行，不要使用Markdown表格。\n\n"
        "请严格返回一个JSON对象，不要输出任何解释、Markdown或代码块。格式：\n"
        "{\n"
        '  "ai_summary": "总体结论，80字以内",\n'
        '  "position_advice": "整体仓位建议，60字以内",\n'
        '  "execution_order": ["代码1", "代码2"],\n'
        '  "risk_notes": ["风险提示1", "风险提示2"],\n'
        '  "candidate_reviews": [\n'
        '    {"code": "6位代码", "ai_decision": "优先买入/重点观察/谨慎观察/冲突观察/暂不采用", "ai_reason": "≤80字"}\n'
        "  ]\n"
        "}\n\n"
        f"输入JSON：\n{json.dumps(payload, ensure_ascii=False)}"
    )

    try:
        from backend.config import get_llm_config
        from langchain_openai import ChatOpenAI

        llm_cfg = get_llm_config()
        llm = ChatOpenAI(
            model=llm_cfg["quick_model"],
            base_url=llm_cfg["base_url"],
            api_key=llm_cfg["api_key"],
            temperature=0.2,
            max_tokens=3000,
            default_headers=llm_cfg.get("extra_headers"),
        )
        # attempt=1：首次评审。计量失败不影响评审，invoke 的异常原样上抛。
        _, content = _invoke_review_llm(llm, prompt, llm_cfg, {"attempt": 1})
        data = _parse_llm_json_object(content)
        if data is None and content:
            repair_prompt = (
                "下面内容本应是JSON但解析失败。请只返回修复后的JSON对象，不要输出其他文字：\n"
                f"{content[:4000]}"
            )
            # attempt=2：同一次评审的修复重试，台账上单独一条并标 repair=True，
            # 这样报表能看出「一次评审花了两次钱」。
            _, repaired = _invoke_review_llm(
                llm, repair_prompt, llm_cfg, {"attempt": 2, "repair": True})
            data = _parse_llm_json_object(repaired)
        if not isinstance(data, dict):
            logger.warning("LLM 多轮选股复核返回不可解析内容: %s", content[:300] if content else "<empty>")
            return None
        logger.info("LLM 多轮选股复核完成")
        return data
    except Exception as e:
        logger.warning("LLM 多轮选股复核失败（使用程序结论）: %s", e)
        return None


def _llm_content_to_text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or ""))
            else:
                parts.append(str(item))
        return "\n".join(p for p in parts if p).strip()
    return str(content).strip()


def _parse_llm_json_object(content: str) -> Optional[dict]:
    if not content:
        return None
    text = content.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if fence:
        text = fence.group(1).strip()
    text = re.sub(r"^\s*<think>[\s\S]*?</think>\s*", "", text, flags=re.IGNORECASE).strip()
    candidates = [text]
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        candidates.append(text[start:end + 1])
    for candidate in candidates:
        try:
            data = json.loads(candidate)
            if isinstance(data, dict):
                return data
        except Exception:
            continue
    return None


def _candidate_for_llm(row: dict) -> dict:
    mr = row.get("multi_round", {}) or {}
    detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
    return {
        "code": row.get("code"),
        "name": row.get("name"),
        "program_decision": mr.get("decision"),
        "program_reason": mr.get("reason"),
        "appear_count": mr.get("appear_count"),
        "valid_rounds": mr.get("valid_rounds"),
        "appear_rate": mr.get("appear_rate"),
        "avg_rank": mr.get("avg_rank"),
        "best_rank": mr.get("best_rank"),
        "stability_score": mr.get("stability_score"),
        "avg_score": mr.get("avg_score"),
        "score_consistency": mr.get("score_consistency"),
        "avg_qbot_strategy_score": mr.get("avg_qbot_strategy_score"),
        "avg_news_sentiment_score": mr.get("avg_news_sentiment_score"),
        "price": row.get("price"),
        "pct_chg": row.get("pct_chg"),
        "amount": row.get("amount"),
        "vol_ratio": row.get("vol_ratio"),
        "recommend_amount": row.get("recommend_amount"),
        "recommend_quantity": row.get("recommend_quantity"),
        "can_buy": row.get("can_buy"),
        "qbot_strategy_summary": row.get("qbot_strategy_summary") or detail.get("qbot_strategy_summary"),
        "news_llm_sentiment": row.get("news_llm_sentiment"),
        "news_llm_risk_flag": row.get("news_llm_risk_flag"),
        "news_llm_summary": row.get("news_llm_summary"),
        "signal_conflict": detail.get("signal_conflict"),
    }


def _merge_ai_multi_round_review(comparison: dict, rows: list[dict],
                                 ai_review: dict) -> tuple[dict, set]:
    """合并 AI 复核，返回 (comparison, 被 AI 否决的代码集合)。

    AI 结论是解释层，程序掌握硬约束（P1-3）：
    - 程序已否决（can_buy=False / 信号冲突）的标的，AI 不能翻成买入建议；
    - 程序已放行的标的，若 AI 给出否决级结论（暂不采用/谨慎观察/冲突观察），
      立即取消其执行字段（can_buy=False、数量/金额清零），并交由调用方
      按同一约束重新分配释放的额度 —— 绝不允许「AI 说别买，建议里却仍有
      正数买入」的矛盾输出。
    """
    comparison = dict(comparison or {})
    vetoed: set[str] = set()
    ai_summary = str(ai_review.get("ai_summary") or "").strip()
    if ai_summary:
        comparison["ai_summary"] = ai_summary[:180]
        comparison["conclusion"] = ai_summary[:180]
    position_advice = str(ai_review.get("position_advice") or "").strip()
    if position_advice:
        comparison["position_advice"] = position_advice[:160]
    risk_notes = ai_review.get("risk_notes")
    if isinstance(risk_notes, list):
        comparison["risk_notes"] = [str(x)[:120] for x in risk_notes[:5] if str(x).strip()]

    # AI 否决级结论：低于可执行线（优先买入/重点观察）都算否决
    VETO_LEVELS = ("暂不采用", "谨慎观察", "冲突观察")

    reviews = ai_review.get("candidate_reviews")
    if isinstance(reviews, list):
        by_code = {str(r.get("code", "")).split(".")[0].zfill(6): r for r in rows}
        for review in reviews:
            code = str(review.get("code", "")).split(".")[0].zfill(6)
            row = by_code.get(code)
            if not row:
                continue
            mr = row.setdefault("multi_round", {})
            ai_decision = str(review.get("ai_decision") or "").strip()
            ai_reason = str(review.get("ai_reason") or "").strip()
            # 程序掌管硬约束：信号冲突 / 未放行买入的标的，AI 不能翻成买入建议
            if (row.get("detail") or {}).get("signal_conflict") and ai_decision == "优先买入":
                ai_decision = "冲突观察"
                ai_reason = f"近期存在卖出信号，本轮不建议直接买入。{ai_reason}".strip()
            if not row.get("can_buy") and ai_decision in ("优先买入", "重点观察"):
                ai_decision = "谨慎观察"
                ai_reason = (f"程序未放行买入（资金/风控/名额约束），AI 意见只能作解释，"
                             f"不能绕过执行许可。{ai_reason}").strip()
            # 程序已放行但 AI 给出否决级结论：取消执行字段，交给重分配（P1-3）
            if row.get("can_buy") and ai_decision in VETO_LEVELS:
                vetoed.add(code)
                row["can_buy"] = False
                row["recommend_quantity"] = 0
                row["recommend_amount"] = 0.0
                row["recommend_lots"] = 0
                row["recommend_weight_pct"] = 0.0
                note = (f"AI 复核否决（{ai_decision}），已取消本标的买入建议，"
                        f"其额度将按统一口径重新分配。")
                row["recommend_reason"] = (
                    f"{mr.get('reason', '')} {note} AI复核：{ai_reason}").strip()
                mr["ai_vetoed"] = True
            if ai_decision:
                mr["ai_decision"] = ai_decision[:20]
            if ai_reason and not row.get("multi_round", {}).get("ai_vetoed"):
                mr["ai_reason"] = ai_reason[:180]
                row["recommend_reason"] = f"{mr.get('reason', '')} AI复核：{mr['ai_reason']}".strip()

    # P2-3：AI 执行顺序只保留最终可买（未被否决/未放行）的标的；
    # 必须在 candidate_reviews 处理之后过滤，才能看到被否决后的 can_buy
    execution_order = ai_review.get("execution_order")
    if isinstance(execution_order, list):
        buyable_codes = {str(r.get("code")) for r in rows if r.get("can_buy")}
        comparison["execution_order"] = [
            str(code).split(".")[0].zfill(6)
            for code in execution_order
            if str(code).split(".")[0].zfill(6) in buyable_codes
        ][:8]

    comparison["ai_reviewed"] = True
    return comparison, vetoed


def _load_account_context(mode: str) -> AccountContext:
    """统一入口：按模式读取权威账户接口的资金与持仓（普通/深度/定时选股共用）。

    - real：MySQL account_summary + holdings（同一标的跨模块按组合口径汇总）。
      holdings 用直连 SQL 读取，异常即 ok=False —— 绝不把「读取失败」当成
      「空仓」：mysql_db.get_holdings() 在异常时静默返回 []，用它会把有持仓
      的账户当成 0 持仓，绕过已有持仓与仓位限制（本次修复重点）。
    - sim：SQLite account + 组合现值（列表读取抛异常同样被外层捕获降级）；
    - 任一读取失败 → ok=False + error，调用方必须降级为不可执行推荐。
    """
    try:
        if mode == "real":
            from backend.mysql_db import get_conn
            try:
                with get_conn() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT available_cash, total_current_value "
                            "FROM account_summary WHERE id=1")
                        summary = cur.fetchone()
                        if not summary:
                            return AccountContext(
                                mode, False,
                                error="实盘账户汇总缺失（account_summary 为空）")
                        cash = float(summary.get("available_cash") or 0)
                        market_value = float(summary.get("total_current_value") or 0)
                        cur.execute(
                            "SELECT stock_code, count, avg_cost, current_price, "
                            "current_amount FROM holdings")
                        holdings_raw = cur.fetchall()
            except Exception as e:
                logger.warning("读取实盘账户/持仓失败（降级为不可执行）: %s", e)
                return AccountContext(mode, False,
                                      error=f"读取实盘账户/持仓失败: {str(e)[:100]}")
            total_assets = round(cash + market_value, 2)   # 与 /mysql/stats 同口径
            by_code: dict[str, dict] = {}
            for h in holdings_raw:
                code = _norm_code(h.get("stock_code"))
                if not code:
                    continue
                qty = int(h.get("count") or 0)
                mv = float(h.get("current_amount") or 0)
                if not mv:
                    mv = qty * float(h.get("current_price") or h.get("avg_cost") or 0)
                agg = by_code.setdefault(code, {"code": code, "quantity": 0, "market_value": 0.0})
                agg["quantity"] += qty
                agg["market_value"] += mv
            holdings = list(by_code.values())
            held_count = len([h for h in holdings if h["quantity"] > 0])
            return AccountContext(mode, True, available_cash=cash,
                                  total_assets=total_assets, market_value=market_value,
                                  holdings=holdings, held_count=held_count)

        from backend import storage
        account = storage.get_account()
        if not account:
            return AccountContext(mode, False, error="模拟账户不存在（SQLite account 表为空）")
        cash = float(account.get("cash") or 0)
        try:
            from backend.engine.portfolio import get_portfolio
            pf = get_portfolio()
            market_value = float(pf.market_value)
            total_assets = float(pf.total_assets)
            holdings = [{"code": _norm_code(p.stock_code),
                         "quantity": int(p.quantity or 0),
                         "market_value": float(p.market_value or 0)}
                        for p in pf.positions]
        except Exception as e:
            # 行情源不可用时退回成本口径（cash 是权威值，仍算读取成功）
            positions = storage.list_positions()
            holdings = [{"code": _norm_code(p.get("stock_code")),
                         "quantity": int(p.get("quantity") or 0),
                         "market_value": float(p.get("cost_price") or 0) * int(p.get("quantity") or 0)}
                        for p in positions]
            market_value = sum(h["market_value"] for h in holdings)
            total_assets = round(cash + market_value, 2)
            logger.info("模拟账户现价读取失败，按成本价估值：%s", e)
        held_count = len([h for h in holdings if h["quantity"] > 0])
        return AccountContext(mode, True, available_cash=cash,
                              total_assets=round(total_assets, 2),
                              market_value=round(market_value, 2),
                              holdings=holdings, held_count=held_count)
    except Exception as e:
        logger.warning("读取账户上下文失败：%s", e)
        return AccountContext(mode, False, error=str(e)[:120])


def _rank_code_key(frame):
    """排名的平票兜底键：归一化代码，升序。

    代码是唯一且与输入顺序无关的稳定键（行情合并时按 code 去重，见
    `_fetch_spot_data`）。没有 code 列时退化为 index 的字符串形式 —— 至少
    同一份输入可复现，不会退回「按输入顺序」。
    """
    if "code" in frame.columns:
        return frame["code"].map(_norm_code)
    return frame.index.to_series().map(str)


def _finalize_comparable_scores(df):
    """统一最终评分口径：技术分 50% + 因子 25% + 相对强度 20% + 新闻 5%。

    设计原则：**排名口径必须和分析层的买入线同源**。
    分析层判买卖用的是 Qbot 技术分（`signal_history.BUY_MIN=0.6` /
    `SELL_MAX=0.4`，见 analyst 的 enforce_floor/enforce_ceiling），所以技术分
    必须在排序里占主导。旧口径（因子 55% + 策略 40% + 新闻 5%，而策略分里
    又只有 60% 是技术分）实测效果是：实盘连续多日选出的 15 只候选技术分只有
    0.35~0.45 —— 全部低于买入线，每天必然全被闸成「持有」；而同一时刻池子里
    有 66 只流动性达标、技术分 ≥0.6 的 ETF 从没进过候选。这不是行情问题，
    是「选股尺子」和「分析闸门」量的是两个不同的东西。

    未进技术复核池的标的没有技术分（NaN）：旧版填中性 0.5，于是「没被评估」
    反而能压过「评估了但不好」；现在填 0.30，确保只有真正算过技术分的标的
    才可能进候选。显式标记 qbot_evaluable=False（K 线不足）的标的按同一口径
    处理：它的 0.5 只是占位分，不算评估结论，也不参与可买。
    """
    df = df.copy()
    if "_factor_score" not in df.columns:
        df["_factor_score"] = df["score"].astype(float)
    if "news_sentiment_score" not in df.columns:
        df["news_sentiment_score"] = float("nan")
    df["news_sentiment_score"] = df["news_sentiment_score"].astype(float)
    # 排序用中性 0.5 补缺，但**保留原始列**（NaN = 没取到新闻），因为这一列
    # 还会传给分析层做买入升级的新闻确认：填成 0.5 就等于替缺失数据作证。
    news_for_score = df["news_sentiment_score"].fillna(0.5)
    if "qbot_strategy_score" not in df.columns:
        df["qbot_strategy_score"] = float("nan")
    df["qbot_strategy_score"] = df["qbot_strategy_score"].astype(float)
    # 「可评估」标记：缺列/缺值（旧返回值、老文档）一律按 True 兼容。
    if "qbot_evaluable" not in df.columns:
        df["qbot_evaluable"] = True
    df["qbot_evaluable"] = df["qbot_evaluable"].map(_qbot_evaluable_value).astype(bool)
    if "data_gap" not in df.columns:
        df["data_gap"] = None
    # 数据不足 ≠ 中性：K 线不够时 qbot_strategies 会给 0.5（只为兼容旧调用方），
    # 那不是「评估结论」。强制置空，让下面「没算过技术分」的统一兜底（0.30）
    # 接管 —— 既不会把 0.5 混进排序被推荐，也不会误判成「评估了但不好」。
    _qbot_unevaluable = ~df["qbot_evaluable"]
    if bool(_qbot_unevaluable.any()):
        df.loc[_qbot_unevaluable, "qbot_strategy_score"] = float("nan")
    if "_rel_strength" not in df.columns:
        df["_rel_strength"] = 0.5
    df["_rel_strength"] = df["_rel_strength"].fillna(0.5).astype(float)

    unscored = 0.30  # 没算过技术分：排序压到真正评估过的标的之下
    technical = df["qbot_strategy_score"].where(df["qbot_strategy_score"].notna(), unscored)
    df["_technical_for_rank"] = technical
    df["score"] = (
        technical * 0.50
        + df["_factor_score"].astype(float) * 0.25
        + df["_rel_strength"] * 0.20
        + news_for_score * 0.05
    ).clip(lower=0, upper=1)

    # 两级排序：先按「过不过买入线」，再按综合分。
    # 只调权重是不够的 —— 综合分里仍有 45% 不是技术分，一个成交额/轮动都拉满
    # 但技术分 0.35 的标的仍能压过技术分 0.65 的标的，于是候选里又全是
    # 「结构上不可能买」的名字。买入线是分析层的硬闸门，排名必须尊重它。
    try:
        from backend.engine.signal_history import BUY_MIN
    except Exception:  # pragma: no cover
        BUY_MIN = 0.6
    df["_buyable"] = technical >= BUY_MIN
    # 数据不足的标的一律「不可买」：0.30 兜底通常已低于买入线，这里再显式与一次，
    # 避免以后调整权重/兜底值时又把「没数据」放回可买集合。
    df["_buyable"] = df["_buyable"] & df["qbot_evaluable"]
    # 覆盖率门槛：因子证据不足的标的即使技术分过线，也不算「可买」。
    # 每只 ETF 的 7 个核心因子里通常有 3~4 个因数据源限制算不出来
    # （fund_flow 只有个股、chip 未过月检、etf_share 只对 ETF），综合分只是
    # 这些「能算的」的加权平均，覆盖率低时高分并不等于强信号。
    cov = df["qbot_factor_coverage"] if "qbot_factor_coverage" in df.columns else None
    if cov is not None:
        cov = df["qbot_factor_coverage"].astype(float).fillna(0.0)
        df["_buyable"] = df["_buyable"] & (cov >= MIN_FACTOR_COVERAGE)
        df["_low_coverage"] = cov < MIN_FACTOR_COVERAGE
    else:
        df["_low_coverage"] = False
    # 落库/前端只看 qbot_strategy_score：把 NaN 补成同一档兜底值，
    # 「是否真的复核过」由 qbot_strategy_summary 文案与 _technical_for_rank 区分。
    df["qbot_strategy_score"] = technical
    # 排名必须与输入顺序无关：同一批候选换个顺序进来，可买名单与顺序都要一致。
    # 旧版 sort_values(["_buyable", "score"]) 没有第三键（pandas 默认 quicksort
    # 也不保证稳定），平票时保留的是输入顺序 —— 于是同一批候选、不同输入序 →
    # 不同的候选清单。现在显式 mergesort + 代码升序兜底把平票钉死；score 为
    # NaN（因子分缺失）时按 pandas 默认排在该组最后，由
    # backend/tests/test_screener_ranking_stable.py 钉住。
    df["_rank_code"] = _rank_code_key(df)
    df = df.sort_values(
        ["_buyable", "score", "_rank_code"],
        ascending=[False, False, True],
        kind="mergesort",
    )
    return df.drop(columns=["_rank_code"])


def _money_rule_text(total_assets, available_cash, deploy_cash_pct, max_position_pct,
                     max_stocks, lot_size, held_count, new_slots, deploy_budget,
                     cap_scale: Optional[float] = None) -> str:
    """口径说明文本。`cap_scale` 非 None 时必须把折算后的真实上限也写出来。

    选股阶段按 `total_assets × max_position_pct` 发名额，下单阶段
    `risk._execute` 再乘大盘档位系数；如果说明里只写未折算的数，用户会看到
    「上限 1,120 元」而实际只下了 560 元 —— 2026-11 的线上账户就是这种口径
    矛盾（见 HANDOFF §65）。
    """
    text = (
        f"本轮预算 = 可用现金 {available_cash:.2f} × {deploy_cash_pct*100:.0f}% ≈ {deploy_budget:.2f} 元；"
        f"单标总持仓上限 = 账户总资产 {total_assets:.2f} × {max_position_pct*100:.0f}% = "
        f"{total_assets * max_position_pct:.2f} 元（2026-09 起按总资产口径，不再是按现金）；"
        f"最多 {max_stocks} 只（已持有 {held_count} 只，可新开仓 {new_slots} 只）；"
        f"每手 {lot_size} 股/份"
    )
    if cap_scale is not None:
        scaled = total_assets * max_position_pct * cap_scale
        text += (f"；已按大盘档位系数 ×{cap_scale:.2f} 折算，实际单标上限 "
                 f"{scaled:.2f} 元（screener_cap_includes_regime_scale 打开）")
    return text


def _config_bool(value) -> bool:
    """配置开关的布尔解析：字符串 "false"/"0" 是假、"true"/"1" 是真，其余按 bool()。

    只用于 `screener_cap_includes_regime_scale` —— YAML 里有人会写成字符串，
    直接 bool("false") 是 True，会把默认关闭的开关意外打开。
    """
    if value is None:
        return False
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("false", "0"):
            return False
        if text in ("true", "1"):
            return True
    return bool(value)


def _get_cap_scale() -> Optional[float]:
    """选股单标上限要不要乘大盘档位系数（`screener_cap_includes_regime_scale`）。

    默认 False → 返回 None，调用方原样走「总资产 × max_position_pct」，
    与改动前逐字节一致。开关为真时返回与下单同口径的
    `RiskEngine.market_position_scale()`；读配置或取系数失败时退回 None / 1.0
    并 warning —— 宁可退回旧口径，也不能让选股因为读不到档位失败。

    开关默认读配置顶层；也兼容放在 `screening:` 段里（`screening` 是选股配置
    的归属，放那里更顺手）。两处都有时顶层优先，避免一个键两个来源各说各话。
    """
    try:
        from backend.config import get_config
        cfg = get_config() or {}
        raw = cfg.get("screener_cap_includes_regime_scale")
        if raw is None:
            screening_cfg = cfg.get("screening")
            if isinstance(screening_cfg, dict):
                raw = screening_cfg.get("screener_cap_includes_regime_scale", False)
            else:
                raw = False
    except Exception as e:
        logger.warning("读取 screener_cap_includes_regime_scale 失败，按关闭处理: %s", e)
        return None
    if not _config_bool(raw):
        return None
    try:
        from backend.engine.risk import RiskEngine
        return float(RiskEngine().market_position_scale())
    except Exception as e:
        logger.warning("选股取大盘仓位系数失败，按 1.0 处理: %s", e)
        return 1.0


def _allocate(prepared: list[dict], *, ctx_ok: bool, available_cash: float,
              total_assets: float, held_by_code: dict,
              max_position_pct: float, max_stocks: int,
              deploy_cash_pct: float, lot_size: int,
              cap_scale: Optional[float] = None) -> dict:
    """统一资金分配（单轮 / 多轮共用同一份预算算法）。

    口径（C）：本轮预算 = 可用现金 × deploy_cash_pct；
    单标总持仓上限 = 账户总资产 × max_position_pct；
    单标可新增额度 = max(上限 - 已有市值, 0)；新开仓名额 = max(max_stocks - 已持有数, 0)。
    只修改 prepared 各 item 的 quantity / allocation_note；返回预算摘要
    （deploy_budget / budget_remaining / held_count / new_slots / max_stocks，
    后三个就是 summary["slots"] 的来源）。
    账户读取失败（ctx_ok=False）→ 全部不可执行，绝不按空仓分配。

    ``cap_scale``（默认 None = 关闭）：
    - None：单标总持仓上限 = 总资产 × max_position_pct，与改动前完全一致；
    - 非 None：上限再乘该系数，与下单金额同口径（防御/中性档通常 0.5）。
      <= 0 按 0 处理（等于所有标的一手都买不了）；> 1 不做上限裁剪。
      取什么值、是否合法是**调用方责任**：这里不查配置/大盘，也不会回头
      修正传入的系数。
    """
    base_cap = total_assets * max_position_pct
    cap_scale_effective: Optional[float] = None
    if cap_scale is None:
        stock_cap = base_cap
    else:
        cap_scale_effective = max(float(cap_scale), 0.0)
        stock_cap = base_cap * cap_scale_effective
    budget_total = available_cash * deploy_cash_pct
    deploy_budget = budget_total
    held_count = len(held_by_code)
    new_slots = max(max_stocks - held_count, 0)
    if not ctx_ok:
        for it in prepared:
            it["quantity"] = 0
        summary = {"deploy_budget": budget_total, "budget_remaining": budget_total,
                   "held_count": held_count, "new_slots": 0,
                   "max_stocks": max_stocks}
        if cap_scale_effective is not None:
            summary["cap_scale"] = cap_scale_effective
        return summary

    for it in prepared:
        it["_addable"] = max(stock_cap - it["held_mv"], 0)
        if it["lot_amount"] > 0:
            it["_max_qty"] = int(it["_addable"] // it["lot_amount"]) * lot_size
        else:
            it["_max_qty"] = 0
        it["_needs_slot"] = bool(not it["_is_held"] and not it["_pre_blocked"])

    # 第一轮：每个合格标的最少一手（预算/名额内，按传入顺序=评分序）
    for it in prepared:
        if it["_pre_blocked"]:
            continue
        if it["lot_amount"] <= 0:
            it["allocation_note"] = "价格数据不足，无法计算一手金额"
            continue
        if it["_max_qty"] < lot_size:
            it["allocation_note"] = ("已持有，已占仓位达到单标总上限（按总资产），暂不加仓"
                                     if it["_is_held"] else "一手金额超过单标总仓位上限")
            continue
        if it["lot_amount"] > deploy_budget:
            it["allocation_note"] = "一手金额超过本轮预算（可用现金×动用比例）"
            continue
        if it["_needs_slot"] and new_slots <= 0:
            if held_count >= max_stocks:
                it["allocation_note"] = (
                    f"已持有 {held_count} 只，达到最多持仓数上限（{max_stocks} 只），不新开仓")
            else:
                # 名额是被本轮排在前面的候选占掉的，说成「已持有 N 只」会误导
                it["allocation_note"] = (
                    f"本轮新开仓名额已排满（最多持仓 {max_stocks} 只，已持有 {held_count} 只），"
                    f"不新开仓")
            continue
        it["quantity"] = lot_size
        deploy_budget -= it["lot_amount"]
        if it["_needs_slot"]:
            new_slots -= 1

    # 第二轮：预算与新开仓名额内，按顺序继续加仓（加仓不新增名额）
    changed = True
    while changed:
        changed = False
        for it in prepared:
            if it["quantity"] <= 0 or it["_pre_blocked"] or it["lot_amount"] <= 0:
                continue
            if it["quantity"] + lot_size > it["_max_qty"]:
                continue
            if it["lot_amount"] > deploy_budget:
                continue
            it["quantity"] += lot_size
            deploy_budget -= it["lot_amount"]
            changed = True

    summary = {"deploy_budget": budget_total,
               "budget_remaining": deploy_budget,
               "held_count": held_count, "new_slots": new_slots,
               "max_stocks": max_stocks}
    if cap_scale_effective is not None:
        summary["cap_scale"] = cap_scale_effective
    return summary


def _current_regime() -> dict:
    """当前大盘档位（取失败按「无档位限制」处理，绝不影响选股主流程）。"""
    try:
        from backend.engine import market_regime
        return market_regime.get_regime() or {}
    except Exception as e:
        logger.debug("选股取大盘档位失败（不影响结果）: %s", e)
        return {}


def _attach_recommendations(df, ctx: AccountContext,
                            max_position_pct: float, max_stocks: int,
                            deploy_cash_pct: float, lot_size: int,
                            regime_allow_broad: bool = False,
                            cap_scale: Optional[float] = None):
    """按统一口径生成建议数量/金额（单轮选股）。

    口径见 AccountContext docstring 与 _allocate。资金/持仓读取失败时所有标的
    降级为不可执行（ctx.ok=False 时 can_buy 恒 False 且有明确原因）。
    只有能说明原因的前置拦截（signal_conflict / 数据不足 / 防御档类型）才不参与
    资金分配；裸的 can_buy=False 会重新评估，并在 detail["pre_stage_note"] 留痕。
    ``cap_scale`` 原样透传给 `_allocate`（None = 旧口径），由调用方按开关取数。
    """
    if df.empty:
        return df
    df = df.copy()
    max_position_pct = max(float(max_position_pct or 0.2), 0.01)
    max_stocks = max(int(max_stocks or len(df)), 1)
    deploy_cash_pct = min(max(float(deploy_cash_pct or 0.7), 0.05), 1.0)
    lot_size = max(int(lot_size or 100), 1)

    ctx_ok = bool(getattr(ctx, "ok", True))
    available_cash = float(getattr(ctx, "available_cash", 0) or 0)
    total_assets = float(getattr(ctx, "total_assets", 0) or 0)
    held_by_code = {h.get("code"): h for h in (getattr(ctx, "holdings", None) or [])
                    if h.get("quantity", 0) > 0}

    score_min = df["score"].min() if "score" in df.columns else 0
    score_max = df["score"].max() if "score" in df.columns else 1

    prepared = []
    for rank, (_, row) in enumerate(df.iterrows(), start=1):
        score = _to_float(row.get("score")) or 0
        if score_max and score_max != score_min:
            score_norm = (score - score_min) / (score_max - score_min)
        else:
            score_norm = 1.0
        price = _to_float(row.get("price")) or 0
        lot_amount = price * lot_size if price > 0 else 0
        code = _norm_code(str(row.get("code", "")))
        held = held_by_code.get(code)
        detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
        raw_can_buy = row.get("can_buy")
        # 注意：np.bool_(False) is False 不成立，必须走 bool() 转换
        # 上一阶段的 can_buy=False 不再无条件继承：能说出原因（信号冲突/数据
        # 不足/防御档类型）的才继续拦；没有原因的重新评估，只留一条 trace。
        # 11-10 正是「类型列读空 → 防御档误判」被当成既成事实，策略 ETF 被清零。
        pre_blocked = False
        allocation_note = ""
        pre_stage_note = ""
        if detail.get("signal_conflict"):
            pre_blocked = True
            allocation_note = "命中近期卖出信号/风控拦截，不分配资金"
        elif raw_can_buy is not None and not bool(raw_can_buy):
            pre_stage_note = "上一阶段已判定不可买（原因未知），本轮重新评估"
            logger.debug("%s 上一阶段 can_buy=False 但无明确原因，重新评估", code)
        # 候选帧的类型列叫 _itype，落库文档才叫 instrument_type；两者都缺时
        # 再由 code 兜底识别（否则防御档会把策略 ETF 当成类型不明全部拦下）。
        regime_blocked = _blocked_by_regime(_row_type(row), regime_allow_broad,
                                            code=code)
        if regime_blocked:
            pre_blocked = True
            if not allocation_note:
                allocation_note = "防御档暂停新开仓（只有宽基/策略 ETF 可买）"
        # 数据不足（K 线不够等）：上游给的 0.5 只是中性占位，不是评估结论。
        # 本轮先清零资金与名额，并把原因（含 data_gap）原样带出去；这不同于
        # 风控拦截，不能复用「命中近期卖出信号/风控拦截」那套文案。
        qbot_evaluable = _qbot_evaluable_value(row.get("qbot_evaluable"))
        data_gap = _data_gap_value(row.get("data_gap"))
        if not qbot_evaluable or data_gap:
            pre_blocked = True
            allocation_note = _qbot_unevaluable_note(data_gap)
        prepared.append({
            "rank": rank, "row": row, "code": code,
            "score_norm": score_norm, "price": price,
            "lot_amount": lot_amount, "lot_size": lot_size,
            "quantity": 0, "_is_held": bool(held), "_pre_blocked": pre_blocked,
            "_regime_blocked": regime_blocked,
            "_qbot_unevaluable": not qbot_evaluable or bool(data_gap),
            "qbot_evaluable": qbot_evaluable,
            "data_gap": data_gap,
            "held_mv": float(held.get("market_value") or 0) if held else 0.0,
            "allocation_note": allocation_note,
        })

    alloc = _allocate(prepared, ctx_ok=ctx_ok, available_cash=available_cash,
                      total_assets=total_assets, held_by_code=held_by_code,
                      max_position_pct=max_position_pct, max_stocks=max_stocks,
                      deploy_cash_pct=deploy_cash_pct, lot_size=lot_size,
                      cap_scale=cap_scale)
    deploy_budget = alloc["deploy_budget"]
    budget_remaining = alloc["budget_remaining"]
    held_count = alloc["held_count"]
    new_slots = alloc["new_slots"]

    rows = []
    for item in prepared:
        rank = item["rank"]
        row = item["row"]
        quantity = item["quantity"]
        price = item["price"]
        lot_amount = item["lot_amount"]
        recommend_amount = round(quantity * price, 2) if quantity > 0 else 0.0
        weight_pct = round(recommend_amount / total_assets * 100, 2) if total_assets else 0.0
        can_buy = bool(quantity > 0)
        is_held = item["_is_held"]

        note = item["allocation_note"] or ""
        if item.get("_qbot_unevaluable"):
            # 数据不足不是风控拦截：原因原样带出去（含 data_gap），账户读取失败
            # 时再补一句，两条信息都不能丢。
            note = _qbot_unevaluable_note(item.get("data_gap"))
            if not ctx_ok:
                note = f"{note}；账户数据读取失败（{ctx.error}），本轮不给出可执行建议"
        elif not ctx_ok:
            note = f"账户数据读取失败（{ctx.error}），本轮不给出可执行建议"

        money_rule = _money_rule_text(total_assets, available_cash, deploy_cash_pct,
                                      max_position_pct, max_stocks, lot_size,
                                      held_count, new_slots, deploy_budget,
                                      cap_scale=cap_scale)
        if item["_pre_blocked"]:
            # 保留冲突函数写好的 reason/detail（含信号冲突信息），只补齐快照字段
            old_detail = dict(row.get("detail") if isinstance(row.get("detail"), dict) else {})
            old_detail["money_rule"] = money_rule
            old_detail["deploy_budget"] = round(deploy_budget, 2)
            old_detail["remaining_plan_cash"] = round(budget_remaining, 2)
            old_detail["account_snapshot"] = {
                "available_cash": round(available_cash, 2),
                "total_assets": round(total_assets, 2),
                "held_count": held_count,
            }
            old_detail["qbot_evaluable"] = item["qbot_evaluable"]
            old_detail["data_gap"] = item.get("data_gap")
            if pre_stage_note:
                old_detail["pre_stage_note"] = pre_stage_note
            row = row.copy()
            row["recommend_amount"] = 0.0
            row["recommend_quantity"] = 0
            row["recommend_lots"] = 0
            row["recommend_weight_pct"] = 0.0
            row["available_cash"] = round(available_cash, 2)
            row["can_buy"] = False
            row["_is_held"] = is_held
            row["qbot_evaluable"] = item["qbot_evaluable"]
            row["data_gap"] = item.get("data_gap")
            row["detail"] = old_detail
            old_reason = row.get("recommend_reason")
            if item.get("_qbot_unevaluable"):
                # 冲突函数可能已写好 reason：数据不足的说明必须仍然可见。
                if not isinstance(old_reason, str) or not old_reason.strip():
                    row["recommend_reason"] = note
                elif "K线数据不足" not in old_reason:
                    row["recommend_reason"] = f"{note} 原选股理由：{old_reason}"
            elif not isinstance(old_reason, str) or not old_reason.strip():
                row["recommend_reason"] = note or "命中近期卖出信号/风控拦截，不分配资金"
            rows.append(row)
            continue

        reasons = _recommend_reason(row, rank, item["score_norm"], can_buy,
                                    lot_amount, available_cash, note)
        detail = {
            "rank": rank,
            "score_level": _score_level(item["score_norm"]),
            "factor_scores": row.get("factor_scores"),
            "rel_strength": _to_float(row.get("rel_strength")),
            "score_reason": _factor_reason(row),
            "qbot_strategy_score": row.get("qbot_strategy_score"),
            "qbot_factor_coverage": _to_float(row.get("qbot_factor_coverage")),
            "qbot_strategy_summary": row.get("qbot_strategy_summary"),
            "qbot_strategy_signals": row.get("qbot_strategy_signals"),
            "qbot_model_extensions": row.get("qbot_model_extensions"),
            "qbot_evaluable": item["qbot_evaluable"],
            "data_gap": item.get("data_gap"),
            "news_sentiment_score": _to_float(row.get("news_sentiment_score")),
            "news_sentiment_summary": row.get("news_sentiment_summary"),
            "news_headlines": row.get("news_headlines"),
            "news_llm_sentiment": row.get("news_llm_sentiment"),
            "news_llm_risk_flag": row.get("news_llm_risk_flag"),
            "news_llm_summary": row.get("news_llm_summary"),
            "liquidity": _liquidity_label(row.get("amount")),
            "momentum": _momentum_label(row.get("pct_chg")),
            "volume": _volume_label(row.get("vol_ratio")),
            "risk_note": _risk_note(row, weight_pct),
            "money_rule": money_rule,
            "min_lot_amount": round(lot_amount, 2) if lot_amount else None,
            "deploy_budget": round(deploy_budget, 2),
            "remaining_plan_cash": round(budget_remaining, 2),
            "account_snapshot": {
                "available_cash": round(available_cash, 2),
                "total_assets": round(total_assets, 2),
                "held_count": held_count,
            },
        }
        if pre_stage_note:
            # 上一阶段判过不可买、本轮又没有明确拦截原因：留痕，便于回溯。
            detail["pre_stage_note"] = pre_stage_note

        row = row.copy()
        row["recommend_amount"] = recommend_amount
        row["qbot_evaluable"] = item["qbot_evaluable"]
        row["data_gap"] = item.get("data_gap")
        row["recommend_quantity"] = quantity
        row["recommend_lots"] = quantity // lot_size if lot_size else 0
        row["recommend_weight_pct"] = weight_pct
        row["available_cash"] = round(available_cash, 2)
        row["can_buy"] = can_buy
        row["_is_held"] = is_held
        row["recommend_reason"] = reasons
        row["detail"] = detail
        rows.append(row)

    out = type(df)(rows)
    # 名额证据：分配阶段已经算好 held_count / max_stocks / new_slots，挂到
    # attrs 上随结果带走（run_screening 据此写 summary["slots"]）。放 attrs 而
    # 不是加列：候选行结构不变，前端/落库字段一个也不多。
    out.attrs["slots_alloc"] = dict(alloc)
    return out


def _check_screening_invariants(result_doc: dict, ctx: Optional[AccountContext],
                                max_position_pct: float, max_stocks: int,
                                deploy_cash_pct: float, lot_size: int) -> None:
    """落库前组合不变量：不透支、禁止标的不分资金、金额=价格×数量、名额受限。"""
    records = result_doc.get("candidates", [])
    total = 0.0
    buy_count = 0
    for r in records:
        qty = int(r.get("recommend_quantity") or 0)
        amount = float(r.get("recommend_amount") or 0)
        can_buy = bool(r.get("can_buy"))
        price = _to_float(r.get("price")) or 0
        code = r.get("code")
        if can_buy != (qty > 0):
            raise ScreeningInvariantError(f"can_buy 与数量矛盾：{code}")
        if not can_buy and (qty or amount):
            raise ScreeningInvariantError(f"禁止买入标的不应有数量/金额：{code}")
        if can_buy:
            expect = round(qty * price, 2)
            if abs(amount - expect) > 0.01:
                raise ScreeningInvariantError(
                    f"金额与 价格×数量 不一致：{code} {amount} vs {expect}")
            total += amount
            buy_count += 1
    if ctx is not None and ctx.ok:
        budget = round(ctx.available_cash * deploy_cash_pct, 2)
        if total > budget + 0.01:
            raise ScreeningInvariantError(
                f"建议金额合计 {total:.2f} 超过本轮预算 {budget:.2f}")
        if buy_count > max(int(max_stocks or 1), 1):
            raise ScreeningInvariantError(
                f"可买标的数 {buy_count} 超过最大持仓数 {max_stocks}")


def _apply_recent_signal_conflicts(df, mode: str):
    """近期高置信卖出信号优先于选股买入建议，避免刚卖又提示买。"""
    if df.empty:
        return df
    conflicts = _recent_sell_signal_map(mode)
    if not conflicts:
        return df

    df = df.copy()
    for idx, row in df.iterrows():
        code = _norm_code(row.get("code"))
        conflict = conflicts.get(code)
        if not conflict:
            continue
        note = (
            f"近期 {conflict.get('created_at')} 出现高置信卖出信号"
            f"（置信度 {float(conflict.get('confidence') or 0) * 100:.0f}%），"
            "本次选股降级为观察，不建议直接追买。"
        )
        detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
        detail = dict(detail or {})
        detail["signal_conflict"] = {
            "action": conflict.get("action"),
            "confidence": conflict.get("confidence"),
            "risk_score": conflict.get("risk_score"),
            "created_at": conflict.get("created_at"),
            "reasoning": str(conflict.get("reasoning") or "")[:300],
            "policy": "recent_sell_blocks_buy",
        }
        old_risk = detail.get("risk_note") or ""
        detail["risk_note"] = f"{old_risk}；{note}" if old_risk else note

        reason = row.get("recommend_reason") or ""
        df.at[idx, "recommend_amount"] = 0.0
        df.at[idx, "recommend_quantity"] = 0
        df.at[idx, "recommend_lots"] = 0
        df.at[idx, "recommend_weight_pct"] = 0.0
        df.at[idx, "can_buy"] = False
        df.at[idx, "recommend_reason"] = f"{note} 原选股理由：{reason}" if reason else note
        df.at[idx, "detail"] = detail
        logger.info("选股冲突降级：%s 命中近期卖出信号 id=%s", code, conflict.get("id"))
    return df


def _recent_sell_signal_map(mode: str) -> dict[str, dict]:
    try:
        from backend import storage
        from backend.config import get_config
        from datetime import timedelta

        cfg = get_config().get("screening", {})
        days = int(cfg.get("signal_conflict_days", 3))
        min_conf = float(cfg.get("signal_conflict_min_confidence", 0.65))
        cutoff = datetime.now() - timedelta(days=max(days, 1))
        result = {}
        for sig in storage.list_signals(limit=300, mode=mode):
            if _action_value(sig.get("action")) != "卖出":
                continue
            if not sig.get("passed_risk"):
                continue
            if float(sig.get("confidence") or 0) < min_conf:
                continue
            created = _parse_dt(sig.get("created_at"))
            if created and created < cutoff:
                continue
            code = _norm_code(sig.get("stock_code"))
            if code and code not in result:
                result[code] = sig
        return result
    except Exception as e:
        logger.warning("读取近期卖出信号失败，跳过冲突校验: %s", e)
        return {}


def _parse_dt(value):
    if not value:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(value), fmt)
        except Exception:
            pass
    return None


def _action_value(action) -> str:
    return getattr(action, "value", str(action or ""))


def _norm_code(code) -> str:
    return str(code or "").split(".")[0].zfill(6)


def _get_deploy_cash_pct() -> float:
    try:
        from backend.config import get_config
        value = float(get_config().get("screening", {}).get("deploy_cash_pct", 0.7))
        return min(max(value, 0.05), 1.0)
    except Exception:
        return 0.7


def _apply_factor_scores(df):
    """Score candidates using a small multi-factor model inspired by Qbot's factor flow."""
    df = df.copy()
    df["_factor_liquidity"] = _rank_pct(df, "amount", ascending=True)
    df["_factor_volume"] = _rank_pct(df, "vol_ratio", ascending=True).fillna(0.5)
    df["_factor_momentum"] = df.get("pct_chg", 0).apply(_momentum_score)
    df["_factor_value"] = df.apply(_value_score, axis=1)
    df["_factor_quality"] = df.apply(_quality_score, axis=1)
    df["_factor_risk"] = df.apply(_risk_penalty, axis=1)

    df["score"] = (
        df["_factor_liquidity"] * 0.28 +
        df["_factor_volume"] * 0.14 +
        df["_factor_momentum"] * 0.22 +
        df["_factor_value"] * 0.16 +
        df["_factor_quality"] * 0.12 -
        df["_factor_risk"] * 0.08
    ).clip(lower=0, upper=1)

    df["factor_scores"] = df.apply(lambda r: {
        "liquidity": round(float(r.get("_factor_liquidity") or 0), 3),
        "volume": round(float(r.get("_factor_volume") or 0), 3),
        "momentum": round(float(r.get("_factor_momentum") or 0), 3),
        "value": round(float(r.get("_factor_value") or 0), 3),
        "quality": round(float(r.get("_factor_quality") or 0), 3),
        "risk_penalty": round(float(r.get("_factor_risk") or 0), 3),
    }, axis=1)
    return df


def _rel_strength_scores(codes: list[str]) -> dict[str, float]:
    """横截面相对强度：20 日收益在候选池里的分位（0~1）。

    ETF 市场是轮动市场，「比别人强」本身就是信号。现有八因子全是单标的
    时序因子，看不见横截面排名。数据从 K线库读，零额外网络请求。
    """
    from bisect import bisect_right
    from backend.engine import bar_store

    rets: dict[str, float] = {}
    for c in codes:
        try:
            df = bar_store.load_bars(c)
            if df is None or len(df) < 21:
                continue
            closes = df["close"].astype(float)
            rets[c] = float(closes.iloc[-1] / closes.iloc[-21] - 1)
        except Exception:
            continue
    if len(rets) < 5:
        return {}
    ranked = sorted(rets.values())
    n = len(ranked)
    return {c: round(bisect_right(ranked, r) / n, 3) for c, r in rets.items()}


def _apply_rel_strength(df):
    """给整池算横截面相对强度（20 日收益分位）并单独成列。

    它是独立的评分项（最终分 20%），也是复核池的挑选择优键，
    不再灌进技术分（那会让「技术分」这个名字名不副实）。
    """
    if df.empty:
        return df
    df = df.copy()
    codes = [str(c).split(".")[0].zfill(6) for c in df["code"].tolist()]
    rel = _rel_strength_scores(codes)
    df["_rel_strength"] = [float(rel.get(c, 0.5)) for c in codes]
    # 对外字段：选股结果、邮件、前端都要能看见相对强度。原先只写进 factor_scores
    # 里，候选记录的 `rel_strength` 一直是 None。
    df["rel_strength"] = df["_rel_strength"]
    df["factor_scores"] = df.apply(lambda r: {
        **(r.get("factor_scores") or {}),
        "rel_strength": round(float(r.get("_rel_strength") or 0.5), 3),
    }, axis=1)
    return df


# 复核池预热的日期窗口：200 个自然日 ≈ 140 个交易日，足够铺满指标前置窗口
# （MA120/年线），又不至于让每只都重拉一整年。
QBOT_PREWARM_LOOKBACK_DAYS = 200


def _news_prewarm_workers(raw=None) -> int:
    """解析复核池新闻预热并发数：坏值一律回落默认，绝不为一个环境变量炸掉选股。

    `raw` 缺省（None）读 `QT_NEWS_PREWARM_WORKERS`；空串/非整数/未设置 → 8；
    小于 1 → 1（并发数 0 会让 `ThreadPoolExecutor` 直接抛 ValueError）；
    大于 16 → 16（东财有限流，再高只会把 `failed` 换上去，不会更快）。

    纯函数、永不抛异常：解析失败就当作「没配」。
    """
    if raw is None:
        raw = os.environ.get(NEWS_PREWARM_WORKERS_ENV)
    if raw is None:
        return DEFAULT_NEWS_PREWARM_WORKERS
    try:
        value = int(raw)
    except Exception:       # 非整数/空串/奇怪类型：当作没配，不能让预热拖垮选股
        return DEFAULT_NEWS_PREWARM_WORKERS
    if value < 1:
        return 1
    if value > NEWS_PREWARM_MAX_WORKERS:
        return NEWS_PREWARM_MAX_WORKERS
    return value


def _prewarm_qbot_review(pending) -> None:
    """复核池并行前的网络预热：新闻与 K 线**同时**跑；失败只降速，不影响评分。

    为什么要预热：`evaluate_symbol` 冷缓存时每只标的都要自己去拉 K 线和新闻，
    4 路线程只是把「等网络」叠在一起 —— 实测 20 只 16.87s、40 只更慢。把这两批
    IO 收拢到并发段之前（新闻自带 4 路并发 + 整体超时保护，K 线逐只但有库命中
    短路），之后的 4 路并行里就只剩纯 CPU 的因子计算。

    为什么两段并发：新闻打分与 K 线落库是两套互不相干的缓存，原先串行跑相当于
    把两段网络等待直接相加（实测整段 46s，两段各占一半）。这里各起一个线程同时
    跑，墙钟≈两者较大值。`news_s`/`bars_s` 仍分别记录，但日志里的「耗时」取的是
    整段墙钟，不是两者相加。

    只预热「本次真的要算的行」：`pending` 已经剔掉了 signals 已是 list 的旧行，
    这里若再按全池预取，等于让上游算过的标的重新联网一遍。

    线程安全：codes/types 在主线程准备好，之后只读地传给两个 worker；两段各自
    只读写自己的局部变量，不碰 df、不碰共享状态（logging 本身线程安全）。

    预热永不抛异常：拿不到就让 worker 按旧路径自取，代价只是慢，不能因此让
    整轮选股失败 —— 预热是加速手段，不是前置条件。
    """
    codes: list[str] = []
    types: dict[str, object] = {}
    for _idx, code, itype in pending:
        if code is None:
            continue
        code = str(code)
        if code in types:      # 同一只重复出现只预热一次：多打一次接口没意义
            continue
        codes.append(code)
        types[code] = itype
    if not codes:
        return

    # 失败日志只记「多少只 + 哪几种口径」，不逐只刷屏。
    type_desc = "/".join(sorted({"未知" if t is None else str(t)
                                 for t in types.values()})) or "未知"

    def _prewarm_news():
        """新闻预热：返回 (耗时s, 只数, scored, failed, timeout)；永不抛。"""
        news_s = 0.0
        news_n = 0
        # prewarm 的返回字典原样带进日志：只打「新闻 N 只」看不出是成功还是全超时。
        news_scored = news_failed = news_timeout = None
        try:
            from backend.engine.news_sentiment import prewarm
            t0 = time.monotonic()
            result = prewarm(codes, types, max_workers=_news_prewarm_workers())
            news_s = time.monotonic() - t0
            # prewarm 返回 {"requested", "scored", ...}；桩/旧版拿不到就按提交数算。
            if isinstance(result, dict):
                req = result.get("requested")
                news_n = len(codes) if req is None else int(req or 0)
                news_scored = result.get("scored")
                news_failed = result.get("failed")
                news_timeout = result.get("timeout")
            else:
                news_n = len(codes)
        except Exception as e:     # 新闻源不可用：K 线照预取，worker 回落自取
            news_n = 0
            logger.warning("Qbot 复核新闻预热失败：%d 只（口径 %s），不影响评分: %s",
                           len(codes), type_desc, e)
        return news_s, news_n, news_scored, news_failed, news_timeout

    def _prewarm_bars():
        """K 线预取：返回 (耗时s, 只数)；永不抛。"""
        bars_s = 0.0
        bars_n = 0
        try:
            from backend.engine.qbot_strategies import prefetch_bars
            from datetime import timedelta
            today = date.today()
            start = (today - timedelta(days=QBOT_PREWARM_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
            end = today.strftime("%Y-%m-%d")
            t0 = time.monotonic()
            # instrument_type 传 None：个股/ETF 都能吃预取，函数内部按代码判口径，
            # 且已经有库命中短路，不会为已落库的标的多打接口。
            prefetch_bars(codes, start, end, None)
            bars_s = time.monotonic() - t0
            bars_n = len(codes)
        except Exception as e:
            bars_n = 0
            logger.warning("Qbot 复核K线预取失败：%d 只（口径 %s），不影响评分: %s",
                           len(codes), type_desc, e)
        return bars_s, bars_n

    news_s = bars_s = 0.0
    news_n = bars_n = 0
    news_scored = news_failed = news_timeout = None
    # 墙钟起点：两段并发，总耗时取墙钟（≈较慢那段），不是 news_s + bars_s。
    wall_t0 = time.monotonic()
    try:
        from concurrent.futures import ThreadPoolExecutor
        # 只有两段，两个线程足够：真正等的是网络，不是 CPU，再多只会空转。
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="qbot-prewarm") as pool:
            news_fut = pool.submit(_prewarm_news)
            bars_fut = pool.submit(_prewarm_bars)
            news_s, news_n, news_scored, news_failed, news_timeout = news_fut.result()
            bars_s, bars_n = bars_fut.result()
    except Exception as e:     # 线程池都起不来（极端资源不足）：整体放弃，仍不抛
        logger.warning("Qbot 复核预热线程池不可用：%d 只（口径 %s），不影响评分: %s",
                       len(codes), type_desc, e)
    wall_s = time.monotonic() - wall_t0

    # 分项耗时只进 debug：info 行保持原格式（总耗时是墙钟，不是两项相加）。
    logger.debug("复核池预热分项：新闻 %.1fs / K线 %.1fs（并发，墙钟 %.1fs）",
                 news_s, bars_s, wall_s)
    logger.info("复核池预热 %d 只（新闻 %d 只 / K线 %d 只，耗时 %.1fs；新闻 scored=%s failed=%s timeout=%s）",
                len(codes), news_n, bars_n, wall_s,
                news_scored, news_failed, news_timeout)


# ── 评分阶段统计（只读观测，不参与评分） ──────────────────────────────────
# 生产 cProfile 里 `_apply_qbot_strategy_scores` 累计 52.9s，其中 52.7s 是主
# 线程 `threading.wait` —— 真正的因子计算在工作线程里，profiler 看不到。所以
# 这里只记录「几个 worker / 评估了几只 / 缓存命中多少 / 单只多少毫秒」：评分
# 逻辑、排序、返回的 DataFrame 一个字节都不改，数字一条日志 + 一个只读函数。
_SCORING_STATS_LOCK = threading.Lock()
_LAST_SCORING_STATS: dict = {}


def last_scoring_stats() -> dict:
    """返回最近一次评分阶段统计的**副本**；还没跑过时返回 {}。

    键固定为 ``workers`` / ``evaluated`` / ``skipped`` / ``cache_hit`` /
    ``cache_miss`` / ``wall_s`` / ``per_symbol_ms``：

    - ``workers``：本次线程池大小；0 表示没有待评估标的（没起线程池）。
    - ``evaluated``：worker 里真正调用 `evaluate_symbol` 的次数（带锁自增，
      与 mock 评估函数的调用次数一致）；导入失败不算一次评估。
    - ``skipped``：复核池里没有送去评估的行数（signals 已是 list 的复用行
      + 连行都读不出来的行）。
    - ``cache_hit`` / ``cache_miss``：`qbot_strategies.cache_stats()` 的
      ``eval_hit`` / ``eval_miss`` 在本阶段的差值；读不到计数时为 None。
    - ``wall_s``：整个函数的墙钟耗时（含评分前预热与写回），单位秒。
    - ``per_symbol_ms``：``wall_s * 1000 / evaluated``；evaluated 为 0 时 None。
      注意它含预热（联网）分摊：要看「单只纯评估耗时」，用
      ``eval_wall_s * 1000 / evaluated``。
    - ``prewarm_s`` / ``eval_wall_s``（附加分项）：预热段与并发评估段各自的
      墙钟；没有预热 / 没起线程池时为 None。日志的固定格式里不含这两个键，
      但 profiling 脚本可以用它们把 52.9s 拆成「等网络」和「算因子」。
    """
    with _SCORING_STATS_LOCK:
        return dict(_LAST_SCORING_STATS)


def _read_qbot_cache_stats():
    """读一次 `qbot_strategies.cache_stats()` 快照；拿不到返回 None。"""
    try:
        from backend.engine.qbot_strategies import cache_stats
        return cache_stats()
    except Exception:      # 模块缺失/接口变更：只记 None，不影响评分
        return None


def _qbot_cache_delta(before, after):
    """两个 `cache_stats()` 快照之间的 (eval_hit, eval_miss) 差值。

    任一边读不到 → (None, None)：统计不能因为缓存模块没加载就拖垮评分。
    只取 ``eval_*`` 这一对：`evaluate_symbol` 每次调用恰好自增其中一个，
    所以正常时 hit + miss == evaluated。
    """
    if before is None or after is None:
        return None, None
    return (after.get("eval_hit", 0) - before.get("eval_hit", 0),
            after.get("eval_miss", 0) - before.get("eval_miss", 0))


def _publish_scoring_stats(*, workers: int, evaluated: int, skipped: int,
                           cache_hit, cache_miss, wall_s: float,
                           prewarm_s=None, eval_wall_s=None) -> dict:
    """记录并打一条固定格式的 info 行（便于 grep 与 profiling 脚本解析）。"""
    per_symbol_ms = (wall_s * 1000.0 / evaluated) if evaluated else None
    stats = {
        "workers": workers,
        "evaluated": evaluated,
        "skipped": skipped,
        "cache_hit": cache_hit,
        "cache_miss": cache_miss,
        "wall_s": wall_s,
        "per_symbol_ms": per_symbol_ms,
        # 附加分项（不在这条日志的固定格式里，供 profiling 脚本区分「等网络」
        # 与「算因子」）：`wall_s` 覆盖整个函数，预热（新闻/K 线联网）也在其中，
        # 所以 per_symbol_ms 含预热分摊；单只纯评估耗时看 eval_wall_s/evaluated。
        "prewarm_s": prewarm_s,
        "eval_wall_s": eval_wall_s,
    }
    # 整组数字一次性替换：读的人要么看到完整的一组，要么看到上一组，不会看到
    # 「新 evaluated + 旧 wall_s」这种半截状态。
    with _SCORING_STATS_LOCK:
        _LAST_SCORING_STATS.clear()
        _LAST_SCORING_STATS.update(stats)
    logger.info(
        "评分阶段：workers=%s evaluated=%d skipped=%d cache_hit=%s "
        "cache_miss=%s wall=%.1fs per_symbol=%s",
        workers, evaluated, skipped,
        "None" if cache_hit is None else cache_hit,
        "None" if cache_miss is None else cache_miss,
        wall_s,
        "None" if per_symbol_ms is None else "%.1fms" % per_symbol_ms)
    return stats


def _apply_qbot_strategy_scores(df, max_rows: int, *, timing: Optional[dict] = None):
    """为复核池内的标的计算 Qbot 技术策略分（纯技术分，0~1）。

    这个分数不是「排名装饰」：分析层的买入/卖出线（`signal_history.BUY_MIN`
    0.6 / `SELL_MAX` 0.4）判的就是它。所以它必须原样进入最终排序 ——
    旧版先拿横截面相对强度给它灌水（0.6×技术 + 0.4×相对强度），再只按 40%
    权重混进总分，于是「排名靠前」和「够不够买入线」成了两个不同的数。

    ``timing``（可选出参）：传入 dict 时，本函数把本轮已经量好的 ``wall_s`` /
    ``prewarm_s`` / ``eval_wall_s`` 回填进去，供 `run_screening` 写
    ``summary["stage_seconds"]``。预热耗时就是这里那份 ``prewarm_s``；调用方
    不要再在外面包一层 `_prewarm_qbot_review` 的计时，否则预热会被算进两次。
    """
    # 统计起点放在最前面：`wall_s` 要覆盖预热 + 并发评估 + 写回，才是 cProfile
    # 里看到的那个「整个函数 52.9s」。
    wall_t0 = time.monotonic()
    cache_before = _read_qbot_cache_stats()
    # 两个分项：预热（新闻/K 线的联网等待）与并发评估段各自的墙钟。`wall_s`
    # 覆盖整个函数，只有拆开才知道 52.9s 里多少是等网络、多少是算因子。
    prewarm_s = None
    eval_wall_s = None

    def _record_stats(*, workers: int, evaluated: int, skipped: int) -> None:
        """落一次本阶段统计（顺带取缓存差值）；只观测，不碰 df。"""
        cache_hit, cache_miss = _qbot_cache_delta(cache_before,
                                                  _read_qbot_cache_stats())
        wall_s = time.monotonic() - wall_t0
        if timing is not None:
            # 把本轮分项交给调用方（run_screening 写 summary 用）。这里只回填、
            # 不额外计时：预热耗时就是上面那份 prewarm_s，别处再量一次就是双算。
            timing["wall_s"] = wall_s
            timing["prewarm_s"] = prewarm_s
            timing["eval_wall_s"] = eval_wall_s
        _publish_scoring_stats(
            workers=workers, evaluated=evaluated, skipped=skipped,
            cache_hit=cache_hit, cache_miss=cache_miss,
            wall_s=wall_s,
            prewarm_s=prewarm_s, eval_wall_s=eval_wall_s)

    if df.empty or max_rows <= 0:
        # 空池也落统计：否则 `last_scoring_stats()` 会继续返回上一轮的数字，
        # 读的人会以为这一轮也评估了那么多只。
        _record_stats(workers=0, evaluated=0, skipped=0)
        return df
    df = df.copy()

    # 保存原始因子分（后续 _finalize_comparable_scores 用）
    if "_factor_score" not in df.columns:
        df["_factor_score"] = df["score"].copy()

    if "qbot_strategy_score" not in df.columns:
        df["qbot_strategy_score"] = float("nan")
    if "qbot_strategy_summary" not in df.columns:
        df["qbot_strategy_summary"] = "未进入Qbot策略复核池"
    if "qbot_strategy_signals" not in df.columns:
        df["qbot_strategy_signals"] = None
    if "qbot_model_extensions" not in df.columns:
        df["qbot_model_extensions"] = None
    if "qbot_factor_coverage" not in df.columns:
        df["qbot_factor_coverage"] = float("nan")
    # 数据可用性两列：qbot_evaluable=False 表示上游因数据不足只给了中性占位分，
    # data_gap 记录缺的是什么（当前为 "bars"）。默认 True/None，兼容旧返回值。
    if "qbot_evaluable" not in df.columns:
        df["qbot_evaluable"] = True
    if "data_gap" not in df.columns:
        df["data_gap"] = None

    top_index = list(df.head(max_rows).index)
    # 复核池里每只跑一次本地因子计算（35ms 级/只，池子几十只 → 单轮 1–3 秒）。
    # 这段没有共享写、也没有长事务，所以并发跑；但 pandas 不是线程安全的 ——
    # 线程里只算、不碰 df：主线程先把 (code, _itype) 取成纯 Python 值派给
    # worker，算完按 index 统一写回（写回顺序无关，按 label 落位）。
    pending = []
    for idx in top_index:
        # 已经算过的行（上游填过 / 上一轮算过）不重算，保持原值。
        if isinstance(df.at[idx, "qbot_strategy_signals"], list):
            continue
        try:
            row = df.loc[idx]
            pending.append((idx, row.get("code"), row.get("_itype")))
        except Exception as e:  # 连行都读不出来也只影响这一只
            logger.info("Qbot策略复核失败 %s: %s", idx, e)

    # worker 侧的计数：只有 worker 自己自增（锁包住），主线程在池关闭后读一次。
    # 用局部对象而不是模块级全局：两次调用（测试、多轮选股）天然隔离。
    stats_lock = threading.Lock()
    counters = {"evaluated": 0}

    def _evaluate_one(task):
        """worker：只做纯计算，不写 df、不写任何共享状态。

        唯一的共享写是带 `stats_lock` 的评估计数 —— 纯观测，不参与评分。

        导入放在这里（原先是每个 idx 现导入一次）是为了保住「拿不到
        `qbot_strategies` 也只逐行记日志」的旧语义：导入失败算单只失败。
        """
        idx, code, itype = task
        try:
            from backend.engine.qbot_strategies import evaluate_symbol
            # 先计数再调用：评估函数抛异常时这次调用同样确实发生过，要计。
            with stats_lock:
                counters["evaluated"] += 1
            return idx, code, evaluate_symbol(code, itype), None
        except Exception as e:  # 单标失败不拖垮整池
            return idx, code, None, e

    if pending:
        # 预热必须在起线程之前：网络大头（K 线/新闻）留在并发段之外，
        # 4 路并行才真的只跑 CPU（见 `_prewarm_qbot_review`）。
        prewarm_t0 = time.monotonic()
        _prewarm_qbot_review(pending)
        prewarm_s = time.monotonic() - prewarm_t0

        from concurrent.futures import ThreadPoolExecutor, as_completed

        # 并发度 4：本地 CPU 计算，再多的线程只会抢 GIL，还多占内存。
        # 只在 `pending` 非空时起池，worker 数保持原样（min(4, 复核池行数)）。
        workers = min(4, len(top_index))
        eval_t0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=workers,
                                thread_name_prefix="qbot-eval") as pool:
            futures = {pool.submit(_evaluate_one, task): task for task in pending}
            for fut in as_completed(futures):
                idx, code = futures[fut][0], futures[fut][1]
                try:
                    _idx, _code, result, error = fut.result()
                except Exception as e:  # worker 自身崩了同样只影响这一只
                    logger.info("Qbot策略复核失败 %s: %s", code, e)
                    continue
                if error is not None:
                    logger.info("Qbot策略复核失败 %s: %s", code, error)
                    continue
                try:
                    # 旧返回值没有 evaluable 键 → True；显式 False 才表示数据不足。
                    evaluable = bool(result.get("evaluable", True))
                    data_gap = result.get("data_gap")
                    df.at[idx, "qbot_evaluable"] = evaluable
                    df.at[idx, "data_gap"] = data_gap
                    # 数据不足时上游给的是中性 0.5（score 仍保留在 result 里给旧
                    # 调用方用），但 0.5 不是评估结论：写进分数就等于替缺失数据
                    # 作证。留 NaN，让 _finalize_comparable_scores 按缺失处理。
                    df.at[idx, "qbot_strategy_score"] = (
                        float(result.get("score", 0.5)) if evaluable else float("nan"))
                    df.at[idx, "qbot_strategy_summary"] = result.get("summary")
                    df.at[idx, "qbot_strategy_signals"] = result.get("signals")
                    df.at[idx, "qbot_model_extensions"] = result.get("model_extensions")
                    cov = result.get("coverage")
                    df.at[idx, "qbot_factor_coverage"] = (float(cov) if cov is not None
                                                          else float("nan"))
                except Exception as e:  # 写回失败也只是这一行保持默认值
                    logger.info("Qbot策略复核失败 %s: %s", code, e)
        eval_wall_s = time.monotonic() - eval_t0
    else:
        # 整池都算过（pending 为空）：不起线程池，`workers=0` 表示「本轮无并发」。
        workers = 0

    # 统计落在返回前：读的人拿到 df 的同时就能读到这一轮的数字。
    # evaluated 只由 worker 自增，skipped = 复核池行数 - 真正送评估的行数
    # （signals 已是 list 的复用行 + 连行都读不出来的行）。
    _record_stats(workers=workers,
                  evaluated=counters["evaluated"],
                  skipped=len(top_index) - len(pending))

    # 不在这里混分：最终分只在 _finalize_comparable_scores 算一次，
    # 避免「三个地方各自定义 score」的历史包袱。
    return df


def _apply_news_sentiment_scores(df, max_rows: int):
    """第 1 层：关键词新闻情绪评分，融入总分。

    `news_sentiment_score` 为 NaN 表示「没取到新闻」，不是中性分。取不到就留
    NaN：排序时按 0.5 中性参与，但传给分析层的值仍是 NaN，买入升级的新闻确认
    会把它当「未知」而不是「通过了」（2026-10-23 审计）。
    """
    if df.empty or max_rows <= 0:
        return df
    df = df.copy()

    if "news_sentiment_score" not in df.columns:
        df["news_sentiment_score"] = float("nan")
    if "news_sentiment_summary" not in df.columns:
        df["news_sentiment_summary"] = ""
    if "news_headlines" not in df.columns:
        df["news_headlines"] = None

    top_index = list(df.head(max_rows).index)
    for idx in top_index:
        try:
            from backend.engine.news_sentiment import score_news_sentiment
            row = df.loc[idx]
            result = score_news_sentiment(row.get("code"), row.get("_itype"))
            raw = result.get("score")
            df.at[idx, "news_sentiment_score"] = (
                float("nan") if raw is None else float(raw))
            df.at[idx, "news_sentiment_summary"] = result.get("summary", "")
            df.at[idx, "news_headlines"] = result.get("headlines")
        except Exception as e:
            logger.info("新闻情绪评分失败 %s: %s", df.loc[idx].get("code"), e)

    # 不再在本函数内改 score：新闻分只作为 _finalize_comparable_scores 的
    # 一个 5% 输入项，避免「三个地方各自定义总分」。
    return df


# ── 新闻研判质量（只读观测，随选股结果落库）─────────────────────────────
# 新闻批量研判每轮 20–46s，是选股链路唯一的固定网络成本；它的质量信号原先只
# 写在日志里（批数 / 解析失败批 / 覆盖 / 墙钟），于是「模型输出解析失败 → 按无
# 舆情处理」这条静默降级路径没人看得见。这里读 news_sentiment 的结构化统计，
# 做两件事：打一行固定格式日志、把同一份数字放进 summary 的 `news_quality`。
# 观测是旁路：读统计 / 打日志出错只记 debug，不影响候选与评分。


def _news_quality_from(df) -> dict | None:
    """取 `_apply_llm_news_assessment` 记在 ``df.attrs`` 上的本轮研判质量。

    没有（本轮没真的跑研判，或函数被替换 / 提前失败）返回 None —— 不返回全 0：
    「没跑」和「跑了但一只没成」是两件事，summary 里不该混。返回副本，避免调用
    方改到 DataFrame 上存的那一份。
    """
    try:
        quality = (getattr(df, "attrs", None) or {}).get("news_quality")
    except Exception:                  # attrs 脏了 / 不是 DataFrame：当作没拿到
        return None
    if not isinstance(quality, dict) or not quality:
        return None
    return dict(quality, batch_sizes=list(quality.get("batch_sizes") or []))


def _log_news_quality(quality: dict) -> None:
    """打一条固定格式的新闻研判质量 info 行（grep / 前端解析按这个形状）。

    例：``新闻研判质量：批=2 失败=0 解析失败=1 覆盖=112/120 墙钟=28.4s``

    「失败」是批内调用抛异常的尝试次数（重试各记一次），与「解析失败」分开：
    后者是调用成功但模型没吐 JSON 的批数。覆盖分母取 ``sum(batch_sizes)`` ——
    真正送进 prompt 的标的数（没新闻的候选本来就不在里面）。
    """
    batch_sizes = [int(n) for n in (quality.get("batch_sizes") or [])]
    logger.info(
        "新闻研判质量：批=%d 失败=%d 解析失败=%d 覆盖=%d/%d 墙钟=%.1fs",
        int(quality.get("batches") or 0),
        int(quality.get("call_failed_batches") or 0),
        int(quality.get("parse_failed_batches") or 0),
        int(quality.get("scored") or 0), sum(batch_sizes),
        float(quality.get("wall_s") or 0.0))


def _apply_llm_news_assessment(df):
    """第 2 层：LLM 批量新闻研判，写入候选详情（不改分数，只做信息增强）。

    本轮研判质量（批数 / 失败批 / 覆盖 / 墙钟）记在 ``df.attrs["news_quality"]``
    上，由 `run_screening` 落进 ``summary["news_quality"]``；空输入直接返回，不写
    （那一段没跑，不能拿上一轮的数字冒充本轮）。
    """
    if df.empty:
        return df
    df = df.copy()
    # 先清掉上一轮的数字：只有本次真的跑完研判才会重新写入。
    df.attrs.pop("news_quality", None)
    for col in ["news_llm_sentiment", "news_llm_risk_flag", "news_llm_summary"]:
        if col not in df.columns:
            df[col] = None

    candidate_list = []
    for _, row in df.iterrows():
        candidate_list.append({
            "code": row.get("code"),
            "name": row.get("name"),
            "instrument_type": row.get("_itype"),
            "news_headlines": row.get("news_headlines"),
        })

    try:
        from backend.engine.news_sentiment import (
            last_news_llm_stats, llm_batch_news_assessment)
        assessments = llm_batch_news_assessment(candidate_list)
        # 与这次调用同源：统计在它返回前已整组写好（空输入是全 0）
        quality = last_news_llm_stats()
        for idx, row in df.iterrows():
            code = str(row.get("code", "")).split(".")[0].zfill(6)
            a = assessments.get(code)
            if a:
                df.at[idx, "news_llm_sentiment"] = a.get("sentiment")
                df.at[idx, "news_llm_risk_flag"] = a.get("risk_flag")
                df.at[idx, "news_llm_summary"] = a.get("summary")
    except Exception as e:
        logger.warning("LLM新闻研判失败（不影响选股结果）: %s", e)
    else:
        # 观测是旁路：写 attrs / 打日志失败不能算研判失败（结果已在 df 里了）
        try:
            if quality:
                df.attrs["news_quality"] = quality
                _log_news_quality(quality)
        except Exception as e:
            logger.debug("新闻研判质量统计失败（已忽略）: %s: %s",
                         type(e).__name__, e)
    return df


def _rank_pct(df, col: str, ascending: bool = True):
    if col not in df.columns:
        import pandas as pd
        return pd.Series([0.5] * len(df), index=df.index)
    return df[col].rank(pct=True, ascending=ascending).fillna(0.5)


def _momentum_score(pct) -> float:
    """当日涨跌幅 → 0~1 的连续分，峰值在 +1.5% 左右。

    旧版是阶梯函数：-2%~+4% 一律给 0.95 —— 0.00% 和 +4.00% 同分、跌 2% 也算
    「涨得好」。ETF 池里绝大多数标的都落在 -2%~+4%，这一档恒等于常数，等于
    把 22% 的因子权重直接扔掉，最终排序只剩成交额一个变量。
    """
    pct = _to_float(pct)
    if pct is None:
        return 0.5
    if -4.0 <= pct <= 6.0:
        return round(0.95 - 0.08 * abs(pct - 1.5), 4)
    if pct > 6.0:
        return max(0.15, round(0.59 - 0.06 * (pct - 6.0), 4))
    return max(0.15, round(0.51 - 0.06 * (-4.0 - pct), 4))


def _value_score(row) -> float:
    itype = row.get("_itype")
    if itype in ETF_TYPES:
        # ETF 没有 PE/PB，快照里也没有折溢价率。旧版拿「成交额」当估值分，
        # 与 liquidity 因子完全同源（28%+16%+12% 三份权重都在数成交额），
        # 结果就是「谁成交大谁赢」。这里给中性分，把判断权交回技术分与轮动。
        return 0.5

    pe = _to_float(row.get("pe"))
    pb = _to_float(row.get("pb"))
    pe_score = 0.5
    if pe is not None and pe > 0:
        if pe <= 15:
            pe_score = 0.9
        elif pe <= 30:
            pe_score = 0.72
        elif pe <= 60:
            pe_score = 0.45
        else:
            pe_score = 0.22
    pb_score = 0.5
    if pb is not None and pb > 0:
        if pb <= 2:
            pb_score = 0.85
        elif pb <= 4:
            pb_score = 0.65
        else:
            pb_score = 0.35
    return pe_score * 0.55 + pb_score * 0.45


def _quality_score(row) -> float:
    itype = row.get("_itype")
    amount = _to_float(row.get("amount")) or 0
    total_mv = _to_float(row.get("total_mv")) or 0
    if itype in ETF_TYPES:
        # 宽基天然分散（个股黑天鹅影响小），给一点结构性加分；
        # 红利/低波类分散度也高，略低于纯宽基；行业 ETF 不加。
        # 不再按成交额加档 —— 那是流动性因子的职责，重复计分只会放大单一变量。
        if itype == "etf_broad":
            return 0.55
        return 0.52 if itype == "etf_strategy" else 0.50
    if total_mv >= 100_000_000_000:
        return 0.82
    if total_mv >= 20_000_000_000:
        return 0.68
    if total_mv >= 5_000_000_000:
        return 0.52
    return 0.38


def _risk_penalty(row) -> float:
    pct = abs(_to_float(row.get("pct_chg")) or 0)
    vol_ratio = _to_float(row.get("vol_ratio")) or 1
    penalty = 0.0
    if pct > 6:
        penalty += 0.45
    elif pct > 4:
        penalty += 0.2
    if vol_ratio > 4:
        penalty += 0.25
    if row.get("_itype") == "etf_sector":
        penalty += 0.08
    return min(penalty, 1.0)


def _get_max_position_pct() -> float:
    try:
        from backend.config import get_config
        return float(get_config().get("risk", {}).get("max_position_pct", 0.2))
    except Exception:
        return 0.2


def _get_max_stocks() -> int:
    try:
        from backend.config import get_config
        return int(get_config().get("risk", {}).get("max_stocks", 5))
    except Exception:
        return 5


# ── 名额证据（summary["slots"]）────────────────────────────────────────────
# 回测侧早就有「满仓日」证据（y2 的 243 天里 237 天 slots_free=0），生产选股
# 摘要却只有候选数/可买数 —— 读者分不清「今天没信号」和「今天名额满了」。
# 这里把分配阶段已经算好的三个数带进 summary；纯观测，不参与任何选股判断。
_DEFAULT_MAX_STOCKS = 5


def _int_or_none(value):
    """把值归一成 int；bool/None/不可转换的脏值 → None（不猜）。"""
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _held_count_from_holdings(holdings) -> int:
    """有效持仓只数（quantity > 0）。读不到就按 0 —— 这个数只用于观测。"""
    count = 0
    try:
        for h in holdings or []:
            if not isinstance(h, dict):
                continue
            qty = _int_or_none(h.get("quantity"))
            if qty is not None and qty > 0:
                count += 1
    except Exception:
        return 0
    return count


def _slots_summary(*, alloc=None, holdings=None, max_stocks=None) -> dict:
    """本轮名额证据：已持有几只 / 上限几只 / 还能新开几个仓。

    取值优先级：
    - 分配阶段（`_allocate`）算过就先用它：``held_count`` 是分配时读到的有效
      持仓只数，``new_slots`` 是扣掉本轮新开仓占用的名额之后还剩几个，
      ``max_stocks`` 是分配实际生效的上限（`_attach_recommendations` 里已按
      ``max(int(max_stocks or len(df)), 1)`` 钳过）；
    - 拿不到分配结果（提前返回/空候选/异常降级）时按同一口径重算：
      ``held`` = holdings 里 quantity>0 的只数（读不到就是 0），
      ``max_stocks`` 走 `_get_max_stocks()`，
      ``new_slots = max(max_stocks - held, 0)``。

    ``max_stocks`` 的脏值（None/0/负数/不可转换的字符串）一律退回
    `_get_max_stocks()`；它自己也读不到时用 `_DEFAULT_MAX_STOCKS`。生效上限
    至少 1 只（与分配阶段的钳位一致），名额落在 ``[0, max_stocks]``，不为负。
    观测字段：任何异常都不许让选股失败，返回的三个键恒为 int。
    """
    try:
        alloc = alloc if isinstance(alloc, dict) else {}

        limit = _int_or_none(alloc.get("max_stocks"))
        if limit is None or limit <= 0:
            limit = _int_or_none(max_stocks)
        if limit is None or limit <= 0:
            limit = _int_or_none(_get_max_stocks())
        if limit is None or limit <= 0:
            limit = _DEFAULT_MAX_STOCKS
        limit = max(limit, 1)

        held = _int_or_none(alloc.get("held_count"))
        if held is None or held < 0:
            held = _held_count_from_holdings(holdings)

        new_slots = _int_or_none(alloc.get("new_slots"))
        if new_slots is None:
            new_slots = max(limit - held, 0)
        new_slots = min(max(new_slots, 0), limit)
        return {"held": int(held), "max_stocks": int(limit),
                "new_slots": int(new_slots)}
    except Exception as e:      # pragma: no cover - 兜底，正常路径不会走到
        logger.debug("选股名额摘要计算失败，按空仓/默认上限兜底: %s", e)
        return {"held": 0, "max_stocks": _DEFAULT_MAX_STOCKS,
                "new_slots": _DEFAULT_MAX_STOCKS}


def _apply_slots_summary(summary: dict, *, candidates=None, ctx=None,
                         max_stocks=None) -> dict:
    """把名额证据写进 ``summary["slots"]``（所有返回路径都必须有确定值）。

    分配结果由 `_attach_recommendations` 放在 ``df.attrs["slots_alloc"]``；
    没有这份结果（零候选/提前返回/异常降级/多轮汇总）时按同一口径从账户
    上下文重算，见 `_slots_summary`。只写观测键，不影响候选与落库判定。
    """
    alloc = None
    try:
        attrs = getattr(candidates, "attrs", None)
        if isinstance(attrs, dict):
            alloc = attrs.get("slots_alloc")
    except Exception:
        alloc = None
    summary["slots"] = _slots_summary(
        alloc=alloc,
        holdings=getattr(ctx, "holdings", None),
        max_stocks=max_stocks,
    )
    return summary


def _get_lot_size() -> int:
    try:
        from backend.config import get_config
        return int(get_config().get("matching", {}).get("lot_size", 100))
    except Exception:
        return 100


def _recommend_reason(row, rank: int, score_norm: float, can_buy: bool,
                      lot_amount: float, available_cash: float,
                      allocation_note: str = "") -> str:
    parts = [f"综合评分排名第 {rank}"]
    factor_text = _factor_reason(row)
    if factor_text:
        parts.append(factor_text)
    amount = _to_float(row.get("amount"))
    vol_ratio = _to_float(row.get("vol_ratio"))
    pct = _to_float(row.get("pct_chg"))
    # 成交额可能是代理口径（见 amount_proxy_kind），措辞必须说清是哪种，
    # 否则「规模/份额」会被读成真实成交额。
    kind = str(row.get("amount_proxy_kind") or "")
    is_proxy = bool(row.get("amount_is_proxy"))
    if kind == "prev_settled_amount":
        big, gate = "上一交易日成交额充足，流动性较好", "上一交易日成交额达到筛选门槛"
    elif is_proxy:
        big, gate = "规模/份额充足，流动性代理指标较好", "规模/份额达到筛选门槛"
    else:
        big, gate = "成交额充足，流动性较好", "成交额达到筛选门槛"
    if amount and amount >= 500_000_000:
        parts.append(big)
    elif amount:
        parts.append(gate)
    if vol_ratio and vol_ratio >= 1.5:
        parts.append("量比放大，短线关注度提升")
    if pct is not None:
        if 0 <= pct <= 5:
            parts.append("涨幅温和，未明显追高")
        elif pct < 0:
            parts.append("回调中仍满足流动性条件")
        else:
            parts.append("涨幅偏强，需控制仓位")
    if score_norm >= 0.75:
        parts.append("在当前候选池中优先级较高")
    if not can_buy:
        parts.append(f"暂不建议买入：{allocation_note or f'一手约 {lot_amount:.2f} 元，高于当前资金约束'}")
    return "；".join(parts) + "。"


def _factor_reason(row) -> str:
    scores = row.get("factor_scores") or {}
    if not isinstance(scores, dict):
        return ""
    labels = {
        "liquidity": "流动性",
        "momentum": "动量",
        "value": "估值/规模",
        "rel_strength": "相对强度",
        "quality": "质量/稳定",
    }
    strong = [label for key, label in labels.items() if float(scores.get(key) or 0) >= 0.72]
    weak = [label for key, label in labels.items() if float(scores.get(key) or 0) < 0.4]
    if strong and weak:
        return f"{'、'.join(strong[:2])}因子较强，{'、'.join(weak[:1])}偏弱"
    if strong:
        return f"{'、'.join(strong[:3])}因子较强"
    if weak:
        return f"{'、'.join(weak[:2])}偏弱，需等待 AI 进一步确认"
    return "各因子表现相对均衡"


def _score_level(score_norm: float) -> str:
    if score_norm >= 0.75:
        return "高"
    if score_norm >= 0.4:
        return "中"
    return "观察"


def _liquidity_label(amount) -> str:
    amount = _to_float(amount)
    if amount is None:
        return "未知"
    if amount >= 1_000_000_000:
        return "很强"
    if amount >= 100_000_000:
        return "较好"
    return "一般"


def _momentum_label(pct) -> str:
    pct = _to_float(pct)
    if pct is None:
        return "未知"
    if pct >= 5:
        return "偏强，注意追高"
    if pct > 0:
        return "温和走强"
    if pct == 0:
        return "价格平稳"
    if pct > -3:
        return "小幅回调"
    return "回调较深"


def _volume_label(vol_ratio) -> str:
    vol_ratio = _to_float(vol_ratio)
    if vol_ratio is None:
        return "无量比数据"
    if vol_ratio >= 2:
        return "明显放量"
    if vol_ratio >= 1.2:
        return "温和放量"
    return "量能一般"


def _risk_note(row, weight_pct: float) -> str:
    pct = _to_float(row.get("pct_chg"))
    notes = []
    if weight_pct >= 15:
        notes.append("建议仓位接近单标上限")
    if pct is not None and pct > 5:
        notes.append("涨幅较大，避免一次性重仓")
    itype = row.get("_itype")
    if itype == "etf_broad":
        notes.append("宽基随大盘波动，单边下跌时同样会亏")
    elif itype == "etf_strategy":
        notes.append("红利/低波策略在成长行情里可能阶段性跑输")
    elif itype == "etf_sector":
        notes.append("ETF 仍有行业/主题波动风险")
    return "；".join(notes) or "按小仓位试探，后续结合 AI 深度分析再决定是否加仓"


# ── ETF 类别 ───────────────────────────────────────────────────────
# 2026-10 之前这里只有一张「宽基」白名单，混进了 512010 医药、512880 证券、
# 510810 上海国企这类行业/主题 ETF，而真正的红利/低波 ETF（510880、512890…）
# 又被当成宽基 —— 防御档「只放行宽基半仓」于是放行了错误的标的。
# 现在拆成三类：
#   etf_broad    纯宽基指数（沪深300/中证500/1000/A500/科创50…），防御档放行
#   etf_strategy 分散型策略（红利/低波/股息/价值/现金流），防御档放行
#   etf_sector   行业/主题/债券/商品/跨境，防御档不放行
ETF_TYPES = ("etf_broad", "etf_strategy", "etf_sector")
_DEFENSE_ETF_TYPES = ("etf_broad", "etf_strategy")

_BROAD_ETF = {
    # 沪深300 / 中证500 / 中证1000 / 中证2000 / A500 / 上证系列 / 创业板 / 科创 / 深证100
    '510300', '510330', '159300', '159919',
    '510500', '512500', '159922',
    '512100', '159633', '159845', '560010',
    '159552', '563300',
    '563220', '159361',
    '510050', '510180', '510210', '510760',
    '159915', '159949', '159952',
    '588000', '588080', '588030', '588220',
    '159673', '159901',
}

_STRATEGY_ETF = {
    # 红利 / 低波 / 高股息 / 价值 / 自由现金流
    '510880', '512890', '563020', '515450', '515100', '515300',
    '515080', '515180', '561580', '159307', '159207',
    '159201', '159221', '159263',
}

# 名称关键字：先判「策略型」，再判宽基（否则「300红利低波」会被沪深300 抢走）
_ETF_STRATEGY_NAME_KEYS = ("红利", "低波", "股息", "现金流", "价值")
_ETF_BROAD_NAME_KEYS = (
    "沪深300", "中证300", "中证500", "中证1000", "中证2000", "中证A500",
    "A500", "上证50", "上证180", "上证指数", "创业板", "科创50", "科创100",
    "深证100", "中证100", "中证800",
)
# 债券/货币/商品/跨境：本质不是权益敞口，即便名字里带「红利」也不按策略型放行
_ETF_OPAQUE_NAME_KEYS = (
    "债", "货币", "现金", "黄金", "白银", "上海金", "原油", "石油", "油气",
    "豆粕", "期货", "能源化工", "有色", "商品", "巴西", "美国", "纳指",
    "标普", "日经", "德国", "法国", "恒生", "港股", "中概", "海外",
)

# 非权益 ETF（债券/货币/商品）：风控里一律是 etf_sector（防御档一只都买不了），
# 八个技术因子对它们也基本没有意义。唯一的作用是占掉深度分析名额
# （每只约 4 分钟），把它们从候选池里剔掉。
# 跨境/QDII 不在这里处理 —— 上面已经有独立的 `exclude_qdii` 开关。
_NO_EQUITY_ETF_KEYS = (
    "债", "货币", "现金", "保证金", "添益", "日利", "理财", "存单", "短融",
    "黄金", "白银", "上海金", "原油", "石油", "油气", "豆粕", "期货",
    "能源化工", "商品",
)
_NO_EQUITY_ETF_PAT = re.compile("|".join(_NO_EQUITY_ETF_KEYS))


def _is_no_equity_etf(itype: str, name: str | None) -> bool:
    """非权益 ETF：按类别前缀判断（stock 永不算），再看名称关键字。"""
    if itype == "stock":
        return False
    return bool(_NO_EQUITY_ETF_PAT.search(str(name or "")))



def _classify_etf(code: str, name: str | None = None) -> str:
    """识别 ETF 类别：宽基 / 策略型 / 行业主题。名称优先，代码表兜底。

    顺序：债券/商品/跨境 → 策略型 → 宽基。债券商品先判，避免「科创债价值
    ETF」这种名字里带「价值」的债基被当成权益策略型放行。
    """
    text = str(name or "")
    if text:
        if any(k in text for k in _ETF_OPAQUE_NAME_KEYS):
            return "etf_sector"
        if any(k in text for k in _ETF_STRATEGY_NAME_KEYS):
            return "etf_strategy"
        if any(k in text for k in _ETF_BROAD_NAME_KEYS):
            return "etf_broad"
    if code in _BROAD_ETF:
        return "etf_broad"
    if code in _STRATEGY_ETF:
        return "etf_strategy"
    # 未知 ETF 一律按行业/主题处理：宁可防御档不放行，也不误放行
    return "etf_sector"


def _type_enabled(itype: str, enabled_types) -> bool:
    """策略型 ETF 跟着「任一 ETF 类型」一起启用（配置里通常没有单独的 strategy 选项）。"""
    if itype == "etf_strategy":
        return bool(set(enabled_types) & {"etf_broad", "etf_strategy", "etf_sector"})
    return itype in set(enabled_types)


# 现金管理类：国债/公司债/信用债/货币/保证金/添益…本质是「停泊现金」，
# 防御档一只都买不了，却能把 15 个候选名额占掉一半，所以并成一个题材。
_CASH_LIKE_KEYS = (
    "国债", "政金债", "地方债", "公司债", "信用债", "转债", "债券", "短融", "存单",
    "货币", "现金", "保证金", "添益", "日利", "理财",
)
_THEME_KEYWORDS = (
    "红利低波", "红利", "高股息", "股息", "价值", "现金流",
    "黄金", "白银", "有色", "原油", "能源化工",
    "银行", "证券", "保险", "医药", "消费", "白酒", "食品",
    "科技", "半导体", "芯片", "计算机", "软件", "人工智能", "通信", "新能源",
    "光伏", "军工", "地产", "基建", "煤炭", "钢铁",
    "恒生", "港股", "纳指", "标普", "中概", "日经", "德国", "法国",
    "沪深300", "上证50", "中证500", "中证1000", "创业板", "科创",
)


def _etf_theme(name: str) -> str:
    """把同一题材的 ETF 归成一个键（用于选股结果去重）。

    「红利低波50ETF南方」与「红利低波ETF易方达」是同一件事，先把名字里的数字去掉
    再按关键词取题材；债券/货币这类先归成「债券货币」——它们在防御档一只都买不了，
    但能把名额占满。认不出来的用基名（ETF 之前的部分）前 4 个字。
    """
    raw = str(name or "").strip()
    if not raw:
        return ""
    base = raw.split("ETF")[0] if "ETF" in raw.upper() else raw
    plain = re.sub(r"\s+", "", base)
    plain = re.sub(r"\d+", "", plain)
    if any(k in plain for k in _CASH_LIKE_KEYS):
        return "债券货币"
    for kw in _THEME_KEYWORDS:
        if kw in plain:
            return kw
    return plain[:4] or raw[:4]


_MISSING_TYPE_TEXTS = frozenset(("", "nan", "none", "null", "<na>", "nat", "n/a"))


def _clean_type(value) -> str:
    """标的类型统一成小写字符串；缺失（None/NaN/空）一律返回空串。

    NaN 不能直接 `str()` 后参与判断：`str(float("nan")) == "nan"` 会被当成一种
    未知类型，正是 11-10 防御档把策略 ETF 误判成「类型不明」的触发方式之一。
    """
    if value is None:
        return ""
    text = str(value).strip().lower()
    return "" if text in _MISSING_TYPE_TEXTS else text


def _row_type(row) -> str:
    """取候选行类型：候选帧用 `_itype`，落库文档用 `instrument_type`。

    候选帧只有 `_itype`（建帧时写入），`instrument_type` 只在落库文档里；分配
    阶段直接读 `instrument_type` 会恒为空，防御档于是把策略 ETF 全部拦下。
    """
    try:
        getter = row.get
    except AttributeError:
        return ""
    for key in ("_itype", "instrument_type"):
        itype = _clean_type(getter(key))
        if itype:
            return itype
    return ""


def _blocked_by_regime(itype: str, allow_buy_broad: bool,
                       code: str | None = None) -> bool:
    """防御档会不会把这一类标的拦在门外。

    风控 `risk._check_market_regime` 的口径：防御档只放行宽基/策略型 ETF，
    个股与行业主题 ETF 一律「暂停新开仓」。选股侧先把这条算出来，
    页面上的「N 只可买」才不会把注定买不了的也算进去。

    `code` 可选：类型缺失时（候选帧只有代码、上游没填类型）用代码识别宽基/
    策略 ETF；仍然认不出才按拦处理——宁可少买，也不误放行。
    """
    if not allow_buy_broad:
        return False
    itype = _clean_type(itype)
    if not itype and code is not None:
        try:
            itype = _clean_type(_classify_etf(_norm_code(code)))
        except Exception as e:  # 识别失败按缺失处理，最终仍会保守拦下
            logger.debug("防御档按代码识别 ETF 类型失败（按拦处理）: %s", e)
            itype = ""
    return itype not in _DEFENSE_ETF_TYPES


def _amount_breakdown(rows) -> tuple[float, float, float]:
    """把「分配到的钱」拆成三层：全部分配 / 过了买入线 / 再扣掉防御档会拦的。"""
    def _sum(rs):
        return round(sum(float(r.get("recommend_amount") or 0) for r in rs), 2)
    rows = list(rows or [])
    buyable = [r for r in rows if r.get("buyable")]
    in_regime = [r for r in buyable if not r.get("regime_blocked")]
    return _sum(rows), _sum(buyable), _sum(in_regime)


def _diversify_by_theme(frame, top_n: int, max_per_theme: int):
    """同一题材最多留 max_per_theme 只，空出来的名额用其他题材的高分标的补。

    只调整「选了谁」，不调整分数：最终清单仍按原顺序（分数从高到低）排列。
    题材认不出来（返回空）的标的不过滤，避免把普通个股误合并。
    """
    if frame is None or len(frame) == 0:
        return frame
    if top_n <= 0 or max_per_theme <= 0:
        return frame.head(top_n)
    counts: dict[str, int] = {}
    picked: list = []
    overflow: list = []
    for idx, row in frame.iterrows():
        theme = _etf_theme(row.get("name"))
        if theme and counts.get(theme, 0) >= max_per_theme:
            overflow.append(idx)
            continue
        if theme:
            counts[theme] = counts.get(theme, 0) + 1
        picked.append(idx)
        if len(picked) >= top_n:
            break
    if len(picked) < top_n and overflow:
        picked.extend(overflow[: top_n - len(picked)])
    return frame.loc[picked]


def _price_column_usable(df) -> bool:
    """判断行情快照的 price 列是否「整列废了」——只要有一个正价格就算可用。

    2026-11-23 事故：`_fetch_spot_data()` 返回 2995 条（平时 5213）「有代码、
    没有价格」的行，`price` 整列 None/0 → 门槛「价格有效」把全市场刷成 0 →
    按「合法零候选」落库，调度器/日报完全看不出行情源坏了。

    这里只回答一个问题：整列是不是不可用。口径与 `_to_float` 一致（不另立
    一套数值解释）：能转成有限正数才算「有价格」；None/NaN/0/负数/非数值都
    不算。**部分缺失不算整列不可用** —— 逐行过滤是「价格有效」门槛的职责，
    它本来就会把缺失行算进 gate_funnel；这里若也做部分判定，就会在正常行情
    里对着一两只停牌/无价的票反复重试并降级。

    注意 `_to_float(float("inf"))` 返回 inf（isnan 为 False），所以必须再判
    `math.isfinite`，否则「整列 inf」会被误判成可用。

    只读判定，不修改 df；正常行情下遇到第一个有效价格就返回，不遍历全表。
    """
    if df is None:
        return False
    try:
        # 兼容未标准化的中文列名：本守卫跑在 `col_map` 之前，若某条取数分支
        # 直接返回中文列，只认 `price` 会把「好快照」判成坏快照并降级。
        if "price" in df.columns:
            values = df["price"]
        elif "最新价" in df.columns:
            values = df["最新价"]
        else:
            return False
    except Exception:
        return False
    if len(values) == 0:
        return False
    for raw in values:
        value = _to_float(raw)
        if value is not None and value > 0 and math.isfinite(value):
            return True
    return False


def _fetch_spot_data(enabled_types: set[str] | None = None):
    """
    按启用的标的类型组合拉取实时行情：
    - stock: 东方财富 HTTP（失败降级腾讯/BaoStock）
    - etf_*: ETF 专用行情（东财 fund_etf_spot_em，失败降级新浪）
    两路各自独立获取后合并，任一类型失败不影响另一类型。
    """
    import pandas as pd

    enabled_types = enabled_types or {"stock"}
    frames = []

    if "stock" in enabled_types:
        stock_df = _fetch_stock_spot_em()
        if stock_df is None or stock_df.empty:
            logger.warning("东方财富股票行情失败，改用备用行情方案...")
            stock_df = _fetch_via_baostock_tencent()
        if stock_df is not None and not stock_df.empty:
            frames.append(stock_df)

    if enabled_types & set(ETF_TYPES):
        etf_df = _fetch_via_akshare_etf()
        if etf_df is not None and not etf_df.empty:
            frames.append(etf_df)
        else:
            logger.warning("ETF 行情拉取失败，本轮选股将缺少 ETF 候选")

    if not frames:
        return None
    if len(frames) == 1:
        return frames[0]
    return pd.concat(frames, ignore_index=True, sort=False).drop_duplicates(subset=["code"], keep="first")


def _fetch_stock_spot_em():
    """东方财富 HTTP 全市场 A 股实时行情（仅股票板块）。"""
    import pandas as pd
    import requests

    em_urls = [
        "http://push2.eastmoney.com/api/qt/clist/get",
        "http://14.push2.eastmoney.com/api/qt/clist/get",
    ]
    base_params = {
        "pn": "1", "pz": "5000", "po": "1", "np": "1",
        "ut": "bd1d9ddb04089700cf9c27f6f7426281",
        "fltt": "2", "invt": "2", "fid": "f3",
        "fs": "m:0 t:6,m:0 t:80,m:1 t:2,m:1 t:23,m:0 t:81 s:2048",
        "fields": "f12,f14,f2,f3,f6,f10,f9,f23,f20",
    }
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
               "Referer": "https://quote.eastmoney.com/"}

    for url in em_urls:
        try:
            all_diff = []
            page = 1
            while True:
                params = {**base_params, "pn": str(page)}
                r = requests.get(url, params=params, headers=headers, timeout=12)
                r.raise_for_status()
                data = r.json().get("data", {})
                diff = data.get("diff", [])
                if not diff:
                    break
                all_diff.extend(diff)
                if len(all_diff) >= int(data.get("total", 0)):
                    break
                page += 1
                if page > 30:
                    break

            if all_diff:
                col_map = {
                    "f12":"code","f14":"name","f2":"price","f3":"pct_chg",
                    "f6":"amount","f10":"vol_ratio","f9":"pe","f23":"pb","f20":"total_mv"
                }
                rows = []
                for row in all_diff:
                    r2 = {}
                    for fk, col in col_map.items():
                        v = row.get(fk)
                        r2[col] = None if v in ("-", None) else v
                    rows.append(r2)
                df = pd.DataFrame(rows)
                logger.info(f"东方财富 HTTP 拉取股票行情成功，共 {len(df)} 条（{url}）")
                return df
        except Exception as e:
            logger.warning(f"东方财富 {url} 失败: {e}")
    return None


def _universe_plausible(n: int, source: str) -> bool:
    """行情条数与「历史高水位」比较，明显偏少就判为分页截断。

    存在理由（2026-10-12~10-16 根因之一）：分页行情源被限流时会静默返回
    残缺市场 —— 实测同一接口全量 1706 条，盘前降到 858 条，被限流后只有
    5 条，而调用方全部当成「完整的全市场」。只靠「某页返回空」判断列表
    结束抓不住这种截断（残缺的最后一页看起来就是正常的最后一页）。
    高水位按源分别记录：不同源的全集大小不一样，混用会互相误杀。
    """
    from backend.db import get_db
    db = get_db()
    key = f"etf_universe:{source}"
    mark = 0
    if db is not None:
        try:
            doc = db["market_meta"].find_one({"_id": key}) or {}
            mark = int(doc.get("max_rows") or 0)
        except Exception as e:
            logger.debug("读取 ETF 全市场高水位失败: %s", e)
    if mark and n < mark * UNIVERSE_MIN_RATIO:
        logger.warning(
            "ETF 行情源 %s 只返回 %d 条，低于历史高水位 %d 条的 %.0f%% —— "
            "判定为分页截断，不当作完整市场使用",
            source, n, mark, UNIVERSE_MIN_RATIO * 100)
        return False
    if db is not None and n > mark:
        try:
            db["market_meta"].update_one(
                {"_id": key},
                {"$set": {"max_rows": n, "at": time.time(), "source": source}},
                upsert=True)
        except Exception as e:
            logger.debug("更新 ETF 全市场高水位失败: %s", e)
    return True


def _universe_reference_rows() -> int:
    """历史见过的最大全量（各源高水位取最大）。没有记录就返回 0。"""
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return 0
        mark = 0
        for doc in db["market_meta"].find({"max_rows": {"$gt": 0}}, {"max_rows": 1}):
            try:
                mark = max(mark, int(doc.get("max_rows") or 0))
            except (TypeError, ValueError):
                continue
        return mark
    except Exception:
        return 0


def _record_breadth(df) -> None:
    """记录「上涨标的占比」，供大盘择时（market_regime）做第二输入。

    必须只写可信样本：行情源分页被掐断时（新浪限流实测出现过 5 条和 401 条），
    这个比例毫无意义，而它会把 regime 直接推成「防御」或「进攻」，
    进而影响第二天的开仓决策。样本不够宁可不记录。
    """
    try:
        if df is None or "pct_chg" not in getattr(df, "columns", ()):
            return
        rows = int(len(df))
        reference = _universe_reference_rows()
        floor = max(BREADTH_MIN_ROWS, int(reference * BREADTH_MIN_RATIO))
        if rows < floor:
            logger.warning(
                "市场宽度不记录：样本只有 %d 条（历史全量 %d 条，至少要 %d 条）"
                " —— 残缺样本算出来的上涨占比会把大盘择时带偏",
                rows, reference, floor)
            return
        up = float((df["pct_chg"] > 0).mean())
        from backend.db import get_db
        db = get_db()
        if db is not None:
            db["market_meta"].update_one(
                {"_id": "breadth"},
                {"$set": {"breadth": up, "rows": rows, "at": time.time()}},
                upsert=True)
        logger.info("市场宽度（上涨标的占比）：%.1f%%（样本 %d 条）", up * 100, rows)
    except Exception as e:
        logger.debug("市场宽度记录失败: %s", e)


def _fetch_via_akshare_etf():
    """拉取 ETF 专用实时行情，作为东方财富全市场失败后的 ETF 备用源。"""
    import pandas as pd
    from backend.engine.akshare_client import fund_etf_spot_em

    try:
        df = fund_etf_spot_em()
        if df is None or df.empty:
            raise RuntimeError("fund_etf_spot_em returned empty data")
        df = _normalize_etf_spot(df)
        if not _universe_plausible(len(df), "AkShare"):
            raise RuntimeError(f"行情条数异常（{len(df)} 条），疑似截断")
        logger.info("AkShare ETF 行情拉取成功，共 %s 条", len(df))
        return df
    except Exception as e:
        logger.warning("AkShare ETF 行情失败: %s，尝试新浪 ETF 行情", e)

    from backend.engine.etf_spot import sina_spot, tencent_spot
    for source, fetch in (("新浪 JSON", sina_spot), ("腾讯/同花顺代码表", tencent_spot)):
        try:
            df = _normalize_etf_spot(fetch())
            if not _universe_plausible(len(df), source):
                continue
            logger.info("ETF 实时行情备源 %s 成功，共 %s 条", source, len(df))
            return df
        except Exception as e:
            logger.warning("ETF 实时行情备源 %s 失败: %s", source, e)
    return None


def _normalize_etf_spot(df):
    """Normalize ETF quote columns and provide pre-market fallbacks."""
    import pandas as pd

    df = df.copy()
    if "代码" in df.columns:
        df["code"] = df["代码"].astype(str).str.replace(r"^(sh|sz)", "", regex=True).str.zfill(6)
    if "名称" in df.columns:
        df["name"] = df["名称"]

    price = pd.to_numeric(df.get("最新价"), errors="coerce") if "最新价" in df.columns else None
    prev_close = pd.to_numeric(df.get("昨收"), errors="coerce") if "昨收" in df.columns else None
    if price is not None:
        df["price"] = price
        if prev_close is not None:
            df["price"] = df["price"].fillna(prev_close)

    if "涨跌幅" in df.columns:
        df["pct_chg"] = pd.to_numeric(df["涨跌幅"], errors="coerce").fillna(0)
    if "量比" in df.columns:
        df["vol_ratio"] = pd.to_numeric(df["量比"], errors="coerce")
    if "成交额" in df.columns:
        df["amount"] = pd.to_numeric(df["成交额"], errors="coerce")
    df["amount_is_proxy"] = False
    df["amount_proxy_kind"] = ""
    for fallback in ("流通市值", "总市值", "最新份额"):
        if fallback in df.columns:
            fallback_value = pd.to_numeric(df[fallback], errors="coerce")
            amount = df.get("amount", fallback_value)
            missing_amount = amount.isna()
            df["amount"] = amount.fillna(fallback_value)
            filled = missing_amount & fallback_value.notna()
            df.loc[filled, "amount_is_proxy"] = True
            kind = "shares" if fallback == "最新份额" else "market_cap"
            df.loc[filled, "amount_proxy_kind"] = kind
            break
    if "总市值" in df.columns:
        df["total_mv"] = pd.to_numeric(df["总市值"], errors="coerce")
    elif "流通市值" in df.columns:
        df["total_mv"] = pd.to_numeric(df["流通市值"], errors="coerce")
    cols = ["code", "name", "price", "pct_chg", "amount", "amount_is_proxy",
            "amount_proxy_kind", "vol_ratio", "total_mv"]
    return df[[c for c in cols if c in df.columns]].copy()


def _fetch_via_baostock_tencent():
    """BaoStock 拉全量代码，腾讯财经批量拉实时价格，组合成行情 DataFrame。"""
    import pandas as pd
    import requests
    import baostock as bs

    # 1. 从 BaoStock 获取全量上市股票/ETF 代码
    try:
        lg = bs.login()
        if lg.error_code != "0":
            logger.error(f"BaoStock 登录失败: {lg.error_msg}")
            return None
        rs = bs.query_stock_basic()
        bs_codes = []
        while rs.next():
            row = rs.get_row_data()
            # row: [code, code_name, ipoDate, outDate, type, status]
            # type=1股票 type=3基金(ETF), status=1上市
            if len(row) >= 6 and row[5] == "1" and row[4] in ("1", "3"):
                bs_codes.append(row[0])  # sh.600000 格式
        bs.logout()
        logger.info(f"BaoStock 获取代码 {len(bs_codes)} 只")
    except Exception as e:
        logger.error(f"BaoStock 获取代码失败: {e}")
        return None

    if not bs_codes:
        return None

    # 2. 腾讯财经多线程批量拉实时价格（200只/批，10线程并发）
    tencent_codes = [c.replace(".", "").lower() for c in bs_codes]
    batch_size = 200
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    batches = [tencent_codes[i : i + batch_size] for i in range(0, len(tencent_codes), batch_size)]

    def fetch_batch(batch):
        try:
            r = requests.get(
                f"http://qt.gtimg.cn/q={','.join(batch)}",
                headers=headers, timeout=15,
            )
            result = []
            for segment in r.text.strip().split(";"):
                segment = segment.strip()
                if '"' not in segment or "~" not in segment:
                    continue
                try:
                    inner = segment.split('"')[1]
                    parts = inner.split("~")
                    if len(parts) < 7:
                        continue
                    name  = parts[1]
                    code  = parts[2]
                    price = float(parts[3])
                    yest  = float(parts[4])
                    vol   = float(parts[6])
                    if price <= 0 or yest <= 0:
                        continue
                    pct_chg = round((price - yest) / yest * 100, 2)
                    amount  = price * vol * 100
                    result.append({
                        "code": code, "name": name,
                        "price": price, "pct_chg": pct_chg,
                        "amount": amount,
                        "vol_ratio": None,
                    })
                except (ValueError, IndexError):
                    pass
            return result
        except Exception as e:
            logger.warning(f"腾讯行情批次失败: {e}")
            return []

    from concurrent.futures import ThreadPoolExecutor, as_completed
    rows = []
    with ThreadPoolExecutor(max_workers=10) as pool:
        futures = {pool.submit(fetch_batch, b): i for i, b in enumerate(batches)}
        for fut in as_completed(futures):
            rows.extend(fut.result())

    if not rows:
        logger.error("腾讯财经全部批次失败")
        return None

    df = pd.DataFrame(rows)
    logger.info(f"腾讯财经行情拉取完成，共 {len(df)} 条（{len(batches)} 批/10线程）")
    return df


def _code_to_type(code: str, name: str | None = None) -> str:
    """根据代码规则识别标的类型；ETF 再按名称/白名单细分宽基、策略型、行业主题。"""
    c = str(code).strip()
    if len(c) != 6 or not c.isdigit():
        return "stock"
    if c[:2] in ("11", "12"):
        return "bond_convert"
    if c[:2] in ("50", "51", "52", "56", "57", "15", "16", "18", "58"):
        return _classify_etf(c, name)
    return "stock"


def _to_float(v):
    try:
        import math
        value = float(v)
        return None if math.isnan(value) else value
    except Exception:
        return None


UNIVERSE_AMOUNTS_COLL = "universe_amounts"
UNIVERSE_SNAPSHOT_MIN_ROWS = 100
UNIVERSE_SNAPSHOT_MIN_RATIO = 0.5


def _save_universe_amounts(df, day: str | None = None) -> int:
    """把本次行情的全市场成交额存一份快照，供下一交易日盘前兜底。

    为什么需要：`bar_store.latest_settled_amounts()` 只覆盖 K 线库里那几百只
    （关注名单 + 历次候选），ETF 选股池有 1600+ 只。2026-10-12~16 的事故是
    行情源在 09:00 交易日翻转时把整列成交额置 0 —— 只有 K 线兜底的话，
    整个 ETF 池照样会被 `成交额 >= min_amount` 一次性砍光。

    只存“看起来像真实行情”的快照：成交额 > 0 的行数必须达到
    `max(MIN_ROWS, MIN_RATIO * 总行数)`，否则不写 —— 否则 09:00 那一刻
    抓到的一整列 0 会把前一天的好快照覆盖掉。
    """
    import pandas as pd
    if df is None or df.empty or "amount" not in df.columns or "code" not in df.columns:
        return 0
    amounts = pd.to_numeric(df["amount"], errors="coerce")
    ok = amounts > 0
    n_ok = int(ok.sum())
    floor = max(UNIVERSE_SNAPSHOT_MIN_ROWS,
                int(len(df) * UNIVERSE_SNAPSHOT_MIN_RATIO))
    if n_ok < floor:
        logger.warning(
            "选股：本次行情只有 %d/%d 条成交额>0，低于快照门槛 %d，"
            "不覆盖上一交易日的成交额快照（疑似行情源交易日翻转）",
            n_ok, len(df), floor)
        return 0

    from datetime import datetime
    day = day or datetime.now().strftime("%Y-%m-%d")
    payload = {
        str(c).split(".")[0].zfill(6): float(a)
        for c, a in zip(df.loc[ok, "code"], amounts[ok])
    }
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return 0
        db[UNIVERSE_AMOUNTS_COLL].update_one(
            {"_id": day},
            {"$set": {"amounts": payload, "rows": len(payload),
                      "at": datetime.now().isoformat(timespec="seconds")}},
            upsert=True)
        return len(payload)
    except Exception as e:
        logger.warning("选股：保存成交额快照失败: %s", e)
        return 0


def _latest_universe_amounts(before: str | None = None) -> dict:
    """取 `before`（默认今天）之前最近一份成交额快照：{code: amount}。

    盘前用它补齐 K 线库覆盖不到的标的，口径同样是“上一交易日成交额”。
    """
    from datetime import datetime
    before = before or datetime.now().strftime("%Y-%m-%d")
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return {}
        doc = db[UNIVERSE_AMOUNTS_COLL].find_one(
            {"_id": {"$lt": before}}, sort=[("_id", -1)])
        if not doc:
            return {}
        amounts = doc.get("amounts") or {}
        return {str(k).zfill(6): float(v) for k, v in amounts.items()}
    except Exception as e:
        logger.warning("选股：读取成交额快照失败: %s", e)
        return {}


def _backfill_amount_from_bars(df):
    """当日成交额缺失/为 0 时，用上一交易日「已定稿」成交额兜底。

    存在理由（2026-10-12~10-16 实盘选股连续 5 个交易日 0 候选的根因）：
    新浪 ETF 行情在 09:00 交易日翻转后会把当日「成交额」整列重置为 0，
    而量化规则里的流动性门槛是 `成交额 >= min_amount`（5000 万），
    于是整个市场 100% 被砍掉，还被归类成「合法零候选」——
    真实的信号是「行情源在盘前没有成交额」，不是「今天没有机会」。

    盘前本来就不存在当日成交额，用上一交易日定稿成交额做流动性口径才是
    正确的（不是编造：同一标的、同一个指标，只是换到最近一个完整交易日）。
    兜底过的行标记 amount_is_proxy=True，便于日志和前端区分口径。
    """
    import pandas as pd
    if df is None or df.empty or "amount" not in df.columns or "code" not in df.columns:
        return df
    df = df.copy()

    amount = pd.to_numeric(df["amount"], errors="coerce")
    need = amount.isna() | (amount <= 0)
    n_need = int(need.sum())
    if n_need == 0:
        return df

    prev: dict = {}
    try:
        from backend.engine import bar_store
        prev = bar_store.latest_settled_amounts()
    except Exception as e:
        logger.warning("选股：读取上一交易日成交额失败: %s", e)
    # K 线库只覆盖几百只，ETF 全市场靠上一交易日的整表快照补齐
    try:
        snapshot = _latest_universe_amounts()
        if snapshot:
            prev = {**snapshot, **prev}
    except Exception as e:
        logger.warning("选股：读取成交额快照失败: %s", e)

    if not prev:
        logger.warning(
            "选股：%d 只标的当日成交额为 0/缺失，且本地 K 线库里没有可用的"
            "上一交易日成交额 —— 流动性门槛会把它们全部排除", n_need)
        return df

    codes = df["code"].astype(str).str.split(".").str[0].str.zfill(6)
    filled = codes.map(prev)
    use = need & filled.notna()
    if not use.any():
        logger.warning(
            "选股：%d 只标的当日成交额为 0/缺失，但都没有对应的上一交易日"
            "成交额可用", n_need)
        return df

    df.loc[use, "amount"] = pd.to_numeric(filled[use], errors="coerce")
    if "amount_is_proxy" not in df.columns:
        df["amount_is_proxy"] = False
    df["amount_is_proxy"] = df["amount_is_proxy"].fillna(False).astype(bool)
    df.loc[use, "amount_is_proxy"] = True
    if "amount_proxy_kind" not in df.columns:
        df["amount_proxy_kind"] = ""
    df["amount_proxy_kind"] = df["amount_proxy_kind"].fillna("").astype(str)
    # 只有真正用上一交易日成交额顶上的行才改口径标签；
    # 源侧用市值/份额顶过的行保留原 kind，不要被这里覆盖。
    df.loc[use, "amount_proxy_kind"] = "prev_settled_amount"
    logger.warning(
        "选股：%d/%d 只标的当日成交额=0 或缺失，已用上一交易日定稿成交额兜底"
        "（行情源交易日翻转后归零；另有 %d 只无历史成交额可兜底）",
        int(use.sum()), len(df), n_need - int(use.sum()))
    if n_need >= len(df) * 0.8:
        # 整个市场都归零不是个股问题，是行情源翻到了新交易日 / 分页被限流。
        # 这种天气下「成交额」这一列完全不可信，必须留下显式痕迹，
        # 否则又会被读成「今天全市场都没有机会」。
        logger.warning(
            "选股：全市场 %.0f%% 的标的当日成交额为 0 —— 判定为行情源"
            "交易日翻转（或分页限流），本次流动性门槛使用的是上一交易日口径",
            100.0 * n_need / max(1, len(df)))
    return df


_BASIC_CACHE: tuple | None = None      # (date, {code: {pe_ttm, pb}})
_BASIC_TTL = 6 * 3600


def _basic_valuation() -> dict:
    """全市场估值（Tushare daily_basic），按天缓存。

    为什么不直接用实时行情里的 PE/PB：那两列只有东财给。东财一被限流，
    行情就换源到新浪/腾讯，PE/PB 整列消失，估值过滤跟着静默失效 ——
    实测就是这个状态。Tushare 这条是独立链路，不受换源影响。

    一天 1 次调用拿回全市场 5500 行，不落库（选股只看当天，
    存全市场一年就是 140 万行）。
    """
    global _BASIC_CACHE
    import time
    from datetime import datetime
    today = datetime.now().strftime("%Y-%m-%d")
    rows: list[dict] = []
    if _BASIC_CACHE and _BASIC_CACHE[0] == today and \
            time.time() - _BASIC_CACHE[2] < _BASIC_TTL:
        return _BASIC_CACHE[1]
    out: dict[str, dict] = {}
    try:
        from datetime import timedelta
        from backend.engine import tushare_pro
        from backend.engine.trade_calendar import is_trading_day, last_trading_day
        # 当日估值收盘后才发布，而选股跑在盘前/盘中 —— 直接要「最近一个开市日」
        # 会落到今天然后拿到空。往前找最近一个真有数据的交易日；估值变化慢，
        # 用昨天的 PE 判断今天能不能进候选池没有问题。
        d = last_trading_day() or today
        for _ in range(7):
            rows = tushare_pro.call("daily_basic",
                                    {"trade_date": d.replace("-", "")})
            if rows:
                break
            prev = datetime.strptime(d, "%Y-%m-%d") - timedelta(days=1)
            while not is_trading_day(prev.strftime("%Y-%m-%d")):
                prev -= timedelta(days=1)
            d = prev.strftime("%Y-%m-%d")
        for r in rows:
            code = str(r.get("ts_code") or "").split(".")[0].zfill(6)
            if code and code != "000000":
                out[code] = {"pe": _to_float(r.get("pe_ttm")),
                             "pb": _to_float(r.get("pb"))}
        if out:
            logger.info("估值数据（Tushare daily_basic）：%d 只 @ %s", len(out), d)
    except Exception as e:
        logger.info("取全市场估值失败，本次不做估值过滤: %s", str(e)[:90])
    _BASIC_CACHE = (today, out, time.time())
    return out


def _valuation_mask(df, cfg: dict):
    """估值过滤掩码。全部默认关闭，配了才生效。

    配置项（config.yaml 的 screening 段）：
      exclude_loss  true 时排除 PE<=0，也就是亏损企业
      max_pe        市盈率上限（TTM 优先，退回动态），0 表示不限
      max_pb        市净率上限，0 表示不限

    数据缺失一律放行 —— 拿「查不到」当「不合格」会在换源时把候选池整个清空。
    """
    import pandas as pd
    mask = pd.Series(True, index=df.index)
    exclude_loss = bool(cfg.get("exclude_loss", False))
    max_pe = float(cfg.get("max_pe", 0) or 0)
    max_pb = float(cfg.get("max_pb", 0) or 0)
    if not (exclude_loss or max_pe > 0 or max_pb > 0):
        return mask                       # 没配就别去拉数据

    # 实时行情没给 PE/PB 时（东财以外的源都不给），从 Tushare 补
    if "pe" not in df.columns or df["pe"].isna().all():
        basic = _basic_valuation()
        if basic:
            df = df.copy()
            df["pe"] = df["code"].map(lambda c: (basic.get(str(c).zfill(6))
                                                 or {}).get("pe"))
            df["pb"] = df["code"].map(lambda c: (basic.get(str(c).zfill(6))
                                                 or {}).get("pb"))

    if "pe" in df.columns and (exclude_loss or max_pe > 0):
        pe = df["pe"]
        known = pe.notna()
        if exclude_loss:
            mask &= ~known | (pe > 0)
        if max_pe > 0:
            # 只卡上限，负值交给 exclude_loss 管 —— 两件事混在一起的话，
            # 「PE 上限 50」会顺带把所有亏损股也放行（负数 < 50）。
            mask &= ~known | (pe <= max_pe) | (pe <= 0)
    if "pb" in df.columns and max_pb > 0:
        pb = df["pb"]
        known = pb.notna()
        mask &= ~known | (pb <= max_pb)
    return mask


def valuation_distribution(sample: int = 0) -> dict:
    """当前候选池的 PE/PB 分布 —— 定阈值之前先看数据，别拍脑袋。

    注意：ETF（债/宽基/行业）没有 PE/PB，配成纯 ETF 时这两个字段天然无值。
    这时要明确说「不适用」，而不是回一个「无有效值」让人以为数据断了。
    """
    from backend.config import get_config
    cfg = get_config().get("screening", {})
    types = set(cfg.get("instrument_types") or ["stock"])
    only_etf = "stock" not in types
    df = _fetch_spot_data(types)
    if df is None or df.empty:
        return {"error": "拉取行情失败"}
    df = df.rename(columns={"代码": "code", "名称": "name",
                            "市盈率-动态": "pe", "市净率": "pb"})
    if "code" not in df.columns:
        return {"error": "行情缺少代码列"}
    if "name" in df.columns:
        df["_itype"] = [
            _code_to_type(c, n) for c, n in zip(df["code"], df["name"])
        ]
    else:
        df["_itype"] = df["code"].apply(_code_to_type)
    keep = df["_itype"].map(lambda t: _type_enabled(t, types))
    df = df[keep]
    has_quote_pe = ("pe" in df.columns and df["pe"].notna().any()
                    or "pb" in df.columns and df["pb"].notna().any())
    basic = {} if (only_etf and not has_quote_pe) else _basic_valuation()
    if has_quote_pe:
        source = "实时行情"
    elif only_etf:
        source = "不适用（ETF 无 PE/PB）"
    elif basic:
        source = f"Tushare daily_basic（{len(basic)} 只）"
    else:
        source = "无"
    out = {"样本": len(df), "标的类型": sorted(types), "估值来源": source}
    for col in ("pe", "pb"):
        if col in df.columns and df[col].notna().any():
            series = df[col]
        elif basic:
            series = df["code"].map(
                lambda c: (basic.get(str(c).zfill(6)) or {}).get(col))
        else:
            out[col] = ("ETF 没有 PE/PB，估值筛选只对股票有意义"
                        if only_etf else "无数据")
            continue
        v = sorted(x for x in (_to_float(x) for x in series) if x is not None)
        if not v:
            out[col] = ("ETF 没有 PE/PB，估值筛选只对股票有意义"
                        if only_etf else "无有效值")
            continue
        n = len(v)
        neg = sum(1 for x in v if x <= 0)
        pos = [x for x in v if x > 0]
        q = (lambda p: round(pos[int(len(pos) * p)], 2)) if pos else (lambda p: None)
        out[col] = {"有效": n, "非正数占比": f"{neg / n * 100:.1f}%",
                    "P10": q(0.10), "中位": q(0.50), "P75": q(0.75),
                    "P90": q(0.90), "P99": q(0.99)}
    return out


def _clean_value(value):
    import math

    if isinstance(value, dict):
        return {k: _clean_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean_value(v) for v in value]
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    try:
        import numpy as np
        if isinstance(value, np.generic):
            return _clean_value(value.item())
    except Exception:
        pass
    return value
