"""任务定义与注册（规格书 §6.3 / §7.1）。

每个任务把现有 `backend.engine.*` / `backend.scheduler` 的业务函数包一层，
补上可观测性、阶段状态和幂等 —— **不复制**任何筛选器、风控器、账本或日历。

阶段状态规则（§7.4）：
- 核心阶段失败 → 整体 failed；
- 核心成功、非核心失败 → partial；
- 非交易日 → skipped；
- 全部完成 → succeeded。

实盘边界（§7.3 / §8.4）：实盘任务只生成建议，**绝不**调用 trade_buy/trade_sell，
输出里显式带 `execution_allowed=False`。
"""
import json
import logging
import math
import os
import subprocess
import sys
from datetime import datetime, timezone, timedelta

from backend.config import get_config
from backend.jobs import (MODE_REAL, MODE_SIM, MODE_SYSTEM, Job, JobResult,
                          register)

logger = logging.getLogger(__name__)
SHANGHAI = timezone(timedelta(hours=8))


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _stage(stages: dict, name: str, fn, *, critical: bool, dry_run: bool = False):
    """执行一个阶段并记录结果。

    返回 (ok, detail)。任何异常都被捕获成该阶段失败 —— 但**不会**被悄悄
    吞掉：调用方必须根据 critical 决定整体状态。

    另外：函数**返回的结构化结果**若自报失败，也必须判为失败。
    只看「有没有抛异常」是不够的 —— 真实生产事故里 `run_price_sync()`
    吞掉异常后返回 None，阶段被记成 succeeded，六次盘中任务全部假成功。
    现在约定：返回 dict 且其中出现 `"failed"` 值（或在 `errors` 里非空），
    即视为该阶段失败。
    """
    if dry_run:
        stages[name] = {"status": "dry_run", "critical": critical}
        return True, "dry_run"
    try:
        detail = fn()
    except Exception as e:
        logger.warning("[阶段失败] %s (%s): %s", name,
                       "core" if critical else "non-core", e)
        stages[name] = {"status": "failed", "critical": critical,
                        "error": f"{type(e).__name__}: {e}"[:300]}
        return False, e

    reported = _self_reported_failure(detail)
    if reported:
        logger.warning("[阶段自报失败] %s (%s): %s", name,
                       "core" if critical else "non-core", reported)
        stages[name] = {"status": "failed", "critical": critical,
                        "error": reported[:300],
                        "detail": _brief(detail)}
        return False, detail

    # 阶段主动声明「按配置/时段跳过」：既不是成功也不是失败，必须单独记，
    # 否则「配置关掉了分析」会和「跑完了」在台账里长得一模一样。
    if isinstance(detail, dict) and detail.get("skipped"):
        stages[name] = {"status": "skipped", "critical": critical,
                        "reason": str(detail.get("reason") or "跳过"),
                        "detail": _brief(detail)}
        logger.info("[阶段跳过] %s: %s", name, detail.get("reason") or "跳过")
        return True, detail

    stages[name] = {"status": "succeeded", "critical": critical,
                    "detail": _brief(detail)}
    return True, detail


def _self_reported_failure(detail) -> str | None:
    """检测阶段函数返回的结构化结果里是否自报失败。

    支持两种约定（`run_price_sync` 用第一种）：
      {"price_sync": "failed", "errors": ["..."]}
      {"ok": False, "error": "..."}
    """
    if not isinstance(detail, dict):
        return None
    errs = detail.get("errors")
    if isinstance(errs, (list, tuple)) and len(errs) > 0:
        return "；".join(str(e) for e in errs)
    if detail.get("ok") is False:
        return str(detail.get("error") or "阶段自报失败")
    for k, v in detail.items():
        if v == "failed":
            return f"{k} 失败"
    return None


def _brief(detail):
    """把阶段返回值压成可入库的小摘要，避免把行情/回测结果塞进调度库。

    嵌套字典**不能直接丢掉**：`metrics_ingest.ingest_day` 的每个类别结果都在
    嵌套里，以前被过滤掉，台账只剩一个 `{"date": ...}`，三种指标全失败也
    看不出异常。现在把嵌套压成一段 JSON 字符串（截断），既留证据又不撑大库。
    """
    if detail is None:
        return None
    if isinstance(detail, dict):
        out = {}
        for k, v in list(detail.items())[:14]:
            if isinstance(v, (int, float, str, bool, type(None))):
                out[k] = v
            else:
                try:
                    out[k] = json.dumps(v, ensure_ascii=False, default=str)[:180]
                except Exception:
                    out[k] = str(v)[:180]
        return out
    return str(detail)[:200]


def _overall(stages: dict) -> str:
    """按核心/非核心规则汇总整体状态。"""
    core = [s for s in stages.values() if s.get("critical")]
    other = [s for s in stages.values() if not s.get("critical")]

    core_failed = [s for s in core if s.get("status") == "failed"]
    other_failed = [s for s in other if s.get("status") == "failed"]

    if core_failed:
        return "failed"
    if other_failed:
        return "partial"
    return "succeeded"


# ── calendar_refresh ────────────────────────────────────────────────────────

def _job_calendar_refresh(ctx):
    stages = {}
    from backend.engine import trade_calendar

    ok, detail = _stage(stages, "refresh", lambda: trade_calendar.refresh(),
                        critical=True, dry_run=ctx.get("dry_run"))

    # 07:30 顺手把上一交易日的指标补齐：Tushare 当天数据傍晚才发布，15:25 盘后
    # 阶段抓不到当天，只能抓前一天；而 08:40/08:50 的盘前分析要用的换手率/资金流
    # 必须是「昨天」的 —— 在这里补一次，盘前就不会拿两天前的数据做判断。
    _stage(stages, "metrics", _refresh_metrics, critical=False,
           dry_run=ctx.get("dry_run"))

    # ETF 份额：15:25 抓的那次交易所只发布了一半（2026-10-26 实测 173/361），
    # 而份额变化因子要看 20 个交易日。第二天早上数据已齐，在这里补全。
    _stage(stages, "etf_share_catchup",
           lambda: __import__("backend.engine.metrics_ingest",
                              fromlist=["x"]).catchup_etf_share(),
           critical=False, dry_run=ctx.get("dry_run"))

    status = _overall(stages)
    st = {}
    try:
        st = trade_calendar.status()
    except Exception:
        pass

    warnings = []
    if not st.get("available"):
        warnings.append("交易日历不可用，交易类任务将 fail-closed")
    return JobResult(
        status=status,
        summary={"stages": stages, "calendar": st,
                 "trusted": bool(st.get("available"))},
        warnings=warnings,
        metrics={"days": st.get("days", 0)},
    )


# ── dependency_preflight ────────────────────────────────────────────────────

def _repair_bars(codes: list[str], target: str, limit: int = 20) -> tuple[list[str], list[str]]:
    """发现自己缺上一交易日日线，就当场补一次再报警。

    只测不修会出一种假警报：这根日线在 Mongo 里没有，通常是因为它要等到
    08:50 选股拉因子时才落库 —— 预检 08:20 跑在前面，于是每天都能"发现"
    一个白天自己就会好的缺口。补齐失败的才值得叫人。
    """
    from datetime import date as _date, timedelta as _td

    from backend.engine import bar_store, qbot_strategies, screener

    try:
        start = (_date.fromisoformat(target) - _td(days=10)).isoformat()
        deep_start = (_date.fromisoformat(target) - _td(days=260)).isoformat()
    except Exception:
        return [], list(codes)
    repaired: list[str] = []
    still: list[str] = []
    for code in codes[:limit]:
        try:
            _, _, have = bar_store.coverage(code)
        except Exception:
            have = 0
        # 只补 10 天会把「从没进过库」的标的留成十几天历史：均线/区间类
        # 因子随后就在残缺序列上算出个数字（2026-10-27 实测库里 13 只有
        # 6~37 根，来源正是这条补洞路径）。历史太短时按整段补。
        begin = start if have >= bar_store.MIN_BARS else deep_start
        try:
            itype = screener._code_to_type(code)
            qbot_strategies._fetch_daily_bars_extended(code, begin, target, itype)
        except Exception as e:
            logger.warning("预检补日线失败 %s: %s", code, e)
            still.append(code)
            continue
        last = ""
        try:
            bars = bar_store.load_bars(code)
            if bars is not None and len(bars):
                last = str(bars["date"].iloc[-1])[:10]
        except Exception as e:
            logger.debug("预检补完重读 %s 失败: %s", code, e)
        (repaired if last == target else still).append(code)
    return repaired, still + list(codes[limit:])


def _bars_freshness(limit_report: int = 8, auto_repair: bool = True) -> dict:
    """上一交易日的日线到底到齐了没有。

    盘后 15:25 那次 `bar_warmup` 允许「今天这根还没发布」（`BARS_PUBLISH_DEADLINE`
    之前算 pending，不算失败）。但 pending 只是"先记账"，第二天早上开盘前必须
    有人验证它真的到了 —— 否则「上游一直没发」会被 pending 一路掩盖到下次选股，
    而那天的选股/因子/复盘全用的是旧数据。

    检查对象是真正会进入决策的标的：自选股 + 上一轮实盘候选 + 模拟盘持仓。
    """
    from backend.config import get_watch_codes
    from backend.engine import bar_store, trade_calendar

    target = trade_calendar.last_settled_trading_day()
    # 今天收盘后、16:30 之前手动触发时，target 就是今天，而这根日线本来就还没
    # 发布 —— 按「缺失」报会吓人。注意判据是「target 是不是今天」：次日早上
    # target 已经是昨天，昨晚就该发布，缺了必须报出来（别再拿 pending 掩盖）。
    try:
        if bar_store.bars_publish_pending(target):
            return {"status": "pending", "target": target, "checked": 0,
                    "missing": [], "missing_total": 0,
                    "reason": f"{target} 的日线尚未发布（16:30 前属正常）"}
    except Exception as e:
        logger.debug("pending 判定失败: %s", e)
    codes = set()
    try:
        codes.update(str(c).split(".")[0].zfill(6) for c in (get_watch_codes() or []))
    except Exception as e:
        logger.debug("preflight 取自选股失败: %s", e)
    try:
        from backend.engine import screener
        doc = screener.get_latest_screening("real") or {}
        for c in doc.get("candidates") or []:
            code = str(c.get("code") or "").split(".")[0].zfill(6)
            if code.strip("0"):
                codes.add(code)
    except Exception as e:
        logger.debug("preflight 取最近选股失败: %s", e)
    try:
        from backend import storage
        for p in storage.list_positions():
            code = str(p.get("stock_code") or "").split(".")[0].zfill(6)
            if code.strip("0"):
                codes.add(code)
    except Exception as e:
        logger.debug("preflight 取模拟盘持仓失败: %s", e)

    if not target:
        return {"status": "unknown", "target": None, "checked": 0, "missing": []}
    missing = []
    for code in sorted(codes):
        last = ""
        try:
            bars = bar_store.load_bars(code)
            if bars is not None and len(bars):
                last = str(bars["date"].iloc[-1])[:10]
        except Exception as e:
            logger.debug("preflight 读 %s 日线失败: %s", code, e)
        if last != target:
            missing.append(code)
    repaired: list[str] = []
    repair_attempted = False
    if missing and auto_repair:
        repair_attempted = True
        repaired, missing = _repair_bars(missing, target)
        if repaired:
            logger.info("预检：补齐 %d 只标的的 %s 日线（%s）",
                        len(repaired), target, ",".join(repaired[:5]))
    return {"status": "missing" if missing else "ok", "target": target,
            "checked": len(codes), "missing": missing[:limit_report],
            "missing_total": len(missing), "repaired": repaired,
            "repair_attempted": repair_attempted}


def _metrics_freshness(limit_report: int = 8, auto_repair: bool = True) -> dict:
    """上一交易日的资金流/基本面到底入库了没有。

    15:25 的盘后阶段抓不了当天（Tushare 的 moneyflow/daily_basic 傍晚才发布，
    当天只能回退到上一交易日），真正把「昨天」的指标补进来的是 07:30
    `calendar_refresh` 的 metrics 阶段。它一旦静默落空（阶段还是 succeeded，
    只是抓的是更早的日期），08:50 的盘前分析就会拿旧数据算因子，而台账上
    看不出任何异常 —— 「数据没传到下游」的典型形态。

    这里按关注名单点名：上一交易日缺一只都算缺，先当场补一次再报警。
    ETF 不计入：ETF 的资金流是由成分股加权出来的，本来就没有自己的行。
    """
    from backend.engine import metrics_ingest, metrics_store, trade_calendar

    target = trade_calendar.last_settled_trading_day()
    if not target:
        return {"status": "unknown", "target": None, "checked": 0, "missing": []}

    # 今天收盘后、傍晚发布前手动触发：今天的数据本来就还没发布，不判失败
    now = datetime.now(SHANGHAI)
    if target == now.date().isoformat() and now.hour < 18:
        return {"status": "pending", "target": target, "checked": 0,
                "missing": [], "missing_total": 0,
                "reason": f"{target} 的资金流/基本面尚未发布（18:00 前属正常）"}

    try:
        codes = [c for c in (metrics_ingest.relevant_codes() or [])
                 if not metrics_ingest.is_etf_code(c)]
    except Exception as e:
        logger.debug("preflight 取指标名单失败: %s", e)
        codes = []
    if not codes:
        return {"status": "unknown", "target": target, "checked": 0, "missing": []}

    missing = []
    for kind in ("fund_flow", "basic"):
        missing.extend(metrics_store.missing_codes(kind, target, codes))
    missing = sorted(set(missing))

    repaired: list[str] = []
    repair_attempted = False
    if missing and auto_repair:
        repair_attempted = True
        try:
            metrics_ingest.ingest_day(target)
        except Exception as e:
            logger.warning("预检补指标失败（%s）: %s", target, e)
        still: set[str] = set()
        for kind in ("fund_flow", "basic"):
            still.update(metrics_store.missing_codes(kind, target, codes))
        repaired = [c for c in missing if c not in still]
        missing = sorted(still)
        if repaired:
            logger.info("预检：补齐 %d 只标的的 %s 资金流/基本面", len(repaired), target)

    return {"status": "missing" if missing else "ok", "target": target,
            "checked": len(codes), "missing": missing[:limit_report],
            "missing_total": len(missing), "repaired": repaired,
            "repair_attempted": repair_attempted}


def _job_dependency_preflight(ctx):
    """关键依赖预检：任一关键依赖失败则后续任务不应继续（§7.1）。"""
    from backend import health

    if ctx.get("dry_run"):
        return JobResult(status="succeeded",
                         summary={"stages": {"preflight": {"status": "dry_run"}}},
                         warnings=["dry_run：未实际探测依赖"])

    report = health.check_all()
    # 只有关键依赖失败才算这个阶段失败；非关键依赖降级只是 partial
    critical_failed = report["critical_failed"]
    non_critical_failed = report["non_critical_failed"]

    if critical_failed:
        status = "failed"
    elif non_critical_failed:
        status = "partial"
    else:
        status = "succeeded"

    stages = {"preflight": {
        "status": status,
        "critical": True,
        "detail": {"status": report["status"]},
    }}

    warnings = []
    if non_critical_failed:
        warnings.append("非关键依赖不可用: " + ",".join(non_critical_failed))
    if critical_failed:
        warnings.append("关键依赖不可用: " + ",".join(critical_failed))

    # 数据侧预检：上一交易日日线是否真的到齐（15:25 的 pending 在这里结账）
    bars = _bars_freshness()
    if bars["status"] == "unknown":
        stages["bars"] = {"status": "skipped", "critical": False,
                          "detail": {"reason": "交易日历不可用，无法判定应有哪些日线"}}
        warnings.append("交易日历不可用：无法校验上一交易日日线是否到齐")
    elif bars["status"] == "pending":
        stages["bars"] = {"status": "skipped", "critical": False,
                          "detail": {"target": bars["target"],
                                     "reason": bars.get("reason")}}
        warnings.append(f"{bars['target']} 的日线尚未发布（16:30 前属正常），本次不判定")
    else:
        stages["bars"] = {"status": "ok" if bars["status"] == "ok" else "failed",
                          "critical": False,
                          "detail": {"target": bars["target"], "checked": bars["checked"],
                                     "missing": bars["missing"],
                                     "missing_total": bars.get("missing_total", 0),
                                     "repaired": bars.get("repaired") or [],
                                     "repair_attempted": bool(bars.get("repair_attempted"))}}
        if bars.get("repaired"):
            warnings.append(f"预检自动补齐 {len(bars['repaired'])} 只标的的 {bars['target']} 日线")
        key = f"data:bars_missing:{bars['target']}"
        try:
            from backend import alerts as alerts_mod
            if bars["status"] == "missing":
                if status == "succeeded":
                    status = "partial"
                retry_note = ""
                if bars.get("repair_attempted"):
                    retry_note = (f"（已当场尝试补拉，补上 {len(bars.get('repaired') or [])} 只，"
                                  f"其余仍未取到）")
                warnings.append(
                    f"{bars.get('missing_total', 0)} 只标的缺 {bars['target']} 日线"
                    f"（上一交易日数据未到齐{retry_note}）：{'、'.join(bars['missing'][:6])}")
                alerts_mod.emit([alerts_mod.Alert(
                    key=key, severity=alerts_mod.SEV_WARNING,
                    title=f"上一交易日（{bars['target']}）日线未到齐",
                    detail=(f"检查 {bars['checked']} 只，缺 {bars.get('missing_total', 0)} 只："
                            f"{'、'.join(bars['missing'][:8])}。选股/因子/复盘会用旧数据。"
                            + (f" 已尝试自动补拉，补上 {len(bars.get('repaired') or [])} 只。"
                               if bars.get("repair_attempted") else "")),
                    context={"target": bars["target"], "checked": bars["checked"],
                             "missing": bars["missing"]})])
            else:
                # 顺手清掉历史日期的同类告警（键里带日期，不清会一直挂着）
                stale = [a.get("key") for a in alerts_mod.active_alerts()
                         if str(a.get("key") or "").startswith("data:bars_missing:")
                         and a.get("key") != key]
                if stale:
                    alerts_mod.resolve(stale)
                alerts_mod.resolve([key])
        except Exception as e:
            logger.warning("日线完整性告警失败: %s", e)

    # 指标侧预检：上一交易日的资金流/基本面是否真的到齐。
    # 07:30 的 calendar_refresh 负责把昨天的指标补进来，这里结账：它静默失败
    # （阶段 succeeded、但抓的是更早日期）时，08:50 的分析会用旧数据算因子。
    try:
        met = _metrics_freshness()
    except Exception as e:
        logger.warning("指标完整性预检失败: %s", e)
        met = {"status": "unknown", "target": None, "checked": 0, "missing": []}

    if met["status"] in ("unknown", "pending"):
        stages["metrics"] = {"status": "skipped", "critical": False,
                             "detail": {"target": met.get("target"),
                                        "reason": met.get("reason") or "无法判定"}}
        if met["status"] == "unknown":
            warnings.append("指标完整性无法校验（交易日历或名单不可用）")
    else:
        stages["metrics"] = {"status": "ok" if met["status"] == "ok" else "failed",
                             "critical": False,
                             "detail": {"target": met["target"], "checked": met["checked"],
                                        "missing": met["missing"],
                                        "missing_total": met.get("missing_total", 0),
                                        "repaired": met.get("repaired") or [],
                                        "repair_attempted": bool(met.get("repair_attempted"))}}
        if met.get("repaired"):
            warnings.append(f"预检自动补齐 {len(met['repaired'])} 只标的的 "
                            f"{met['target']} 资金流/基本面")
        key = f"data:metrics_missing:{met['target']}"
        try:
            from backend import alerts as alerts_mod
            if met["status"] == "missing":
                if status == "succeeded":
                    status = "partial"
                retry_note = ""
                if met.get("repair_attempted"):
                    retry_note = (f"（已当场补拉，补上 {len(met.get('repaired') or [])} 只，"
                                  f"其余仍未取到）")
                warnings.append(
                    f"{met.get('missing_total', 0)} 只标的缺 {met['target']} 资金流/基本面"
                    f"（盘前分析会用更旧的数据{retry_note}）："
                    f"{'、'.join(met['missing'][:6])}")
                alerts_mod.emit([alerts_mod.Alert(
                    key=key, severity=alerts_mod.SEV_WARNING,
                    title=f"上一交易日（{met['target']}）资金流/基本面未到齐",
                    detail=(f"检查 {met['checked']} 只，缺 {met.get('missing_total', 0)} 只："
                            f"{'、'.join(met['missing'][:8])}。盘前评分会用到更旧的数据。"
                            + (f" 已尝试自动补拉，补上 {len(met.get('repaired') or [])} 只。"
                               if met.get("repair_attempted") else "")),
                    context={"target": met["target"], "checked": met["checked"],
                             "missing": met["missing"]})])
            else:
                stale = [a.get("key") for a in alerts_mod.active_alerts()
                         if str(a.get("key") or "").startswith("data:metrics_missing:")
                         and a.get("key") != key]
                if stale:
                    alerts_mod.resolve(stale)
                alerts_mod.resolve([key])
        except Exception as e:
            logger.warning("指标完整性告警失败: %s", e)

    # 停牌名单当天就可得（实测 suspend_d(trade_date=今天) 开盘前已有记录），而
    # 15:25 的数据阶段为了 PE/资金流只能抓上一个交易日。不单独补这一枪，盘前用的
    # 就是昨天的停牌名单 —— 今天停牌的标的照样会被买进/卖出。
    try:
        from backend.engine import metrics_ingest
        sus = metrics_ingest.ingest_suspend_today()
        if sus.get("skipped"):
            stages["suspend"] = {"status": "skipped", "critical": False,
                                 "detail": {"reason": sus.get("reason")}}
        else:
            stages["suspend"] = {"status": "ok" if sus.get("ok") else "failed",
                                 "critical": False,
                                 "detail": {k: v for k, v in sus.items() if k != "ok"}}
            if not sus.get("ok"):
                if status == "succeeded":
                    status = "partial"
                warnings.append(f"当日停牌名单抓取失败：{sus.get('error')}")
    except Exception as e:
        stages["suspend"] = {"status": "failed", "critical": False,
                             "detail": {"error": str(e)[:120]}}
        if status == "succeeded":
            status = "partial"
        warnings.append(f"当日停牌名单抓取失败：{str(e)[:80]}")

    return JobResult(
        status=status,
        summary={"stages": stages,
                 "dependencies": {k: {"ok": v["ok"], "critical": v["critical"],
                                      "elapsed_ms": v["elapsed_ms"]}
                                  for k, v in report["dependencies"].items()}},
        warnings=warnings,
        metrics={"critical_failed": len(report["critical_failed"]),
                 "non_critical_failed": len(report["non_critical_failed"])},
    )


# ── 盘前分析 ────────────────────────────────────────────────────────────────

def _pre_market_common(ctx, mode: str):
    """盘前分析共用实现。调度包装、业务逻辑、运行记录三者解耦。"""
    from backend.scheduler import run_pre_market

    dry_run = bool(ctx.get("dry_run"))
    stages = {}
    fast = bool(ctx.get("fast", True))

    # 数据质量门（§8.2）：日历不可信时实盘数量必须为 0
    from backend.jobs import calendar_trusted
    trusted = calendar_trusted()

    warnings = []
    if dry_run:
        stages["analysis"] = {"status": "dry_run", "critical": True}
        return JobResult(
            status="succeeded",
            summary={"stages": stages, "mode": mode, "dry_run": True,
                     "execution_allowed": False},
            warnings=["dry_run：未实际执行分析"], metrics={},
        )

    # 实盘必须 fail-closed。仅在摘要中写“应视为 0”并不能阻止下游读取刚生成的
    # 非零建议，因此日历不可信时根本不运行实盘分析。
    if mode == MODE_REAL and not trusted:
        return JobResult(
            status="failed",
            summary={
                "stages": {"calendar_gate": {
                    "status": "failed", "critical": True,
                    "error": "交易日历不可信，实盘分析已阻止",
                }},
                "mode": mode,
                "calendar_trusted": False,
                "quantity_forced_zero": True,
                "execution_allowed": False,
            },
            warnings=["交易日历不可信：未运行实盘分析，任何既有建议均不可执行"],
        )

    ok, analysis = _stage(stages, "analysis",
                          lambda: run_pre_market(mode, manual=False, fast=fast),
                          critical=True)

    # 配置把分析关掉了（sim.auto_analyze=false 之类）：这次调度什么都没做，
    # 必须整条运行记成 skipped —— 记成 succeeded 等于谎报「今天分析过了」。
    if isinstance(analysis, dict) and analysis.get("skipped"):
        reason = str(analysis.get("reason") or "跳过")
        stages["analysis"]["status"] = "skipped"
        summary = {"stages": stages, "mode": mode, "reason": reason,
                   "calendar_trusted": trusted, "execution_allowed": False}
        return JobResult(status="skipped", summary=summary,
                         warnings=[f"本次未执行分析：{reason}"], metrics={})

    if mode == MODE_REAL:
        # 实盘只分析不成交（§7.3）
        stages["execution_guard"] = {
            "status": "succeeded", "critical": True,
            "detail": "未调用任何成交函数（仅生成建议）",
        }
        if not trusted:
            warnings.append("交易日历不可信：实盘建议数量应视为 0")

    # 买入前的 ML 二次审查缺席时必须说话：裁判没训练/没加载，台账上
    # 「审查通过」和「根本没有审查」长得一样，这是本系统反复出现的失效形态。
    gaps = int((analysis or {}).get("umpire_unavailable") or 0) if isinstance(analysis, dict) else 0
    if gaps:
        stages["umpire"] = {
            "status": "skipped", "critical": False,
            "detail": f"{gaps} 条买入信号没有经过 ML 二次审查（裁判模型不可用）",
        }
        warnings.append(f"ML 裁判未生效：{gaps} 条买入信号未做二次审查，"
                        f"这些信号的「通过」只代表规则风控通过")

    status = _overall(stages)
    summary = {
        "stages": stages,
        "mode": mode,
        "calendar_trusted": trusted,
        "execution_allowed": False,     # 第一阶段恒为 False
    }
    if mode == MODE_REAL and not trusted:
        summary["quantity_forced_zero"] = True
    return JobResult(status=status, summary=summary, warnings=warnings, metrics={})


def _job_pre_market_sim(ctx):
    return _pre_market_common(ctx, MODE_SIM)


def _job_pre_market_real(ctx):
    return _pre_market_common(ctx, MODE_REAL)


# ── 盘中价格同步 ────────────────────────────────────────────────────────────

def _job_intraday_sync(ctx, session: str):
    """盘中同步：只在实际交易时段执行，午休/收盘后一律 skipped（§7.2）。"""
    from backend.jobs import in_trading_session
    from backend.scheduler import run_price_sync

    if not ctx.get("dry_run") and not in_trading_session():
        return JobResult(status="skipped",
                         summary={"reason": f"不在交易时段（{session}）"},
                         warnings=[])

    stages = {}
    # price_sync 是**核心**阶段：它失败意味着持仓价格没有更新，
    # 而这正是这个任务存在的唯一目的。标成 non-core 会让整体只报
    # partial（甚至在被吞异常时报 succeeded）—— 真实事故中六次盘中任务
    # 就是因此被记成成功的。核心阶段失败必须 failed。
    _stage(stages, "price_sync", run_price_sync, critical=True,
           dry_run=ctx.get("dry_run"))
    return JobResult(status=_overall(stages), summary={"stages": stages,
                                                       "session": session})


def _job_intraday_sync_am(ctx):
    return _job_intraday_sync(ctx, "am")


def _job_intraday_sync_pm(ctx):
    return _job_intraday_sync(ctx, "pm")


# ── 收盘价格同步 ────────────────────────────────────────────────────────────

def _job_close_price_sync(ctx):
    from backend.scheduler import run_price_sync
    stages = {}
    _stage(stages, "close_price_sync", run_price_sync, critical=True,
           dry_run=ctx.get("dry_run"))
    return JobResult(status=_overall(stages), summary={"stages": stages})


# ── 盘后流水线（分阶段）─────────────────────────────────────────────────────

def _job_post_market_core(ctx):
    """核心阶段：账本结算、净值、当日盈亏、T+1 解锁。失败则整体 failed。"""
    dry_run = ctx.get("dry_run")
    stages = {}

    def _settle():
        from backend.engine.paper import PaperEngine
        from backend.engine.portfolio import record_daily_nav
        paper = PaperEngine()
        paper.t1_unlock()
        record_daily_nav()
        return {"settled": True}

    def _pnl():
        from backend.engine.price_sync import record_today_pnl
        return record_today_pnl()

    _stage(stages, "settlement", _settle, critical=True, dry_run=dry_run)
    _stage(stages, "daily_pnl", _pnl, critical=True, dry_run=dry_run)

    return JobResult(status=_overall(stages), summary={"stages": stages})


def _previous_trading_day(day: str | None) -> str | None:
    """`day` 之前最近的一个交易日（不含 day 本身）。"""
    if not day:
        return None
    try:
        from backend.engine.trade_calendar import is_trading_day
        cursor = datetime.strptime(day, "%Y-%m-%d").date()
        for _ in range(15):                 # 最长春节/国庆连休
            cursor -= timedelta(days=1)
            if is_trading_day(cursor):
                return cursor.strftime("%Y-%m-%d")
    except Exception as e:
        logger.warning("回推上一交易日失败（%s）: %s", day, e)
    return None


def _refresh_metrics(day: str | None = None) -> dict:
    """汇集基础指标（换手率/资金流/停牌）。

    时点是这里最容易搞错的地方，踩过两次：

    1. Tushare 的 daily_basic/moneyflow 当天要傍晚才发布，15:25 抓今天必然是
       0 行（2026-10-21 实测：basic 与 fund_flow 都是「官方未返回足够数据
       （0 行，要求 1000）」）。所以盘后阶段抓的是 **上一个交易日**，07:30 的
       日历刷新抓 `last_settled_trading_day()`（那时昨天的数据已经发布）。
    2. 以前空结果被当成成功，换手率长期只有零星几天，筹码因子一直算不出来。

    抓不到目标日时再回退一天（只退一次，避免把很久以前的数据当今天写）。
    """
    from backend.engine import metrics_ingest, metrics_store
    target = day
    if not target:
        try:
            from backend.engine.trade_calendar import last_settled_trading_day
            target = last_settled_trading_day()
        except Exception as e:      # 日历不可用时退回今天（宁可空跑也别乱写）
            logger.warning("指标汇集取不到最近交易日，按今天处理: %s", e)
    r = metrics_ingest.ingest_day(target)
    if not r.get("ok"):
        prev = _previous_trading_day(target)
        if prev:
            r2 = metrics_ingest.ingest_day(prev)
            if r2.get("ok"):
                r.update({"ok": True, "fallback_date": prev,
                          "note": f"{target} 的上游数据尚未发布，已补 {prev}"})
            else:
                r["fallback"] = {"date": prev, "error": r2.get("error")}
    metrics_store.prune()
    metrics_store.prune_irrelevant()
    # 数据汇完之后顺手报一次「依赖这些数据的保护/因子到底有没有在工作」。
    # 停牌保护从 2026-10-22 起一直是空转的（suspend_d 连续返回 0 行），
    # 台账上完全看不出来 —— 这类「保护看起来在跑、其实是空的」必须自己说话。
    try:
        from backend.engine import tradability
        st = tradability.status()
        r["guards"] = {"suspend": st}
        if not st.get("active"):
            warns = list(r.get("warnings") or [])
            warns.append(f"停牌保护未生效：{st.get('reason')}")
            r["warnings"] = warns
    except Exception as e:
        logger.debug("停牌保护状态读取失败: %s", e)
    return r


def _metrics_after_close() -> dict:
    """盘后 15:25：抓上一个交易日（当天数据还没发布）。"""
    from backend.engine.trade_calendar import last_settled_trading_day
    return _refresh_metrics(_previous_trading_day(last_settled_trading_day()))


def _job_post_market_data(ctx):
    """数据阶段：K线、新闻、指标、筹码、ETF份额。非核心，失败记 partial。"""
    dry_run = ctx.get("dry_run")
    stages = {}

    _stage(stages, "bar_warmup",
           lambda: __import__("backend.engine.bar_store", fromlist=["x"]).warmup(years=3),
           critical=False, dry_run=dry_run)

    def _news():
        from backend.engine import news_ingest, news_store
        r = news_ingest.ingest(force=True)
        news_store.prune()
        return r
    _stage(stages, "news", _news, critical=False, dry_run=dry_run)

    _stage(stages, "metrics", _metrics_after_close, critical=False, dry_run=dry_run)

    _stage(stages, "chip",
           lambda: __import__("backend.engine.chip_ingest", fromlist=["x"]).refresh(),
           critical=False, dry_run=dry_run)

    _stage(stages, "etf_share",
           lambda: __import__("backend.engine.metrics_ingest",
                              fromlist=["x"]).ingest_etf_share(),
           critical=False, dry_run=dry_run)

    return JobResult(status=_overall(stages), summary={"stages": stages})


def _job_signal_review(ctx):
    stages = {}
    _stage(stages, "signal_review",
           lambda: __import__("backend.engine.signal_review", fromlist=["x"]).review(),
           critical=False, dry_run=ctx.get("dry_run"))
    return JobResult(status=_overall(stages), summary={"stages": stages})


def _job_portfolio_review(ctx):
    stages = {}
    _stage(stages, "portfolio_corr",
           lambda: __import__("backend.engine.portfolio_corr",
                              fromlist=["x"]).update_real(),
           critical=False, dry_run=ctx.get("dry_run"))
    return JobResult(status=_overall(stages), summary={"stages": stages})


def _track_job_result(result):
    """`track_job` 的失败是 ``error`` 键而不是异常；翻成 `_stage` 认的自报失败。

    不翻的话，「Mongo 连不上 → run_append 返回 error」会被记成 succeeded ——
    正是 `_self_reported_failure` 那个 docstring 里写的假成功事故形状。
    """
    if isinstance(result, dict) and result.get("error"):
        return dict(result, ok=False)
    return result


def _job_recommendation_track(ctx):
    """07:50 的留痕追加：补「最近 5 个自然日」里还没写的行（按主键幂等）。

    非 critical：这是旁路观测，Mongo 抖一下不该让盘前那一班岗整体变红；
    取数/落盘失败由 `track_job.run_append` 降级成结果里的 `error`，
    `_track_job_result` 再把它标成该阶段失败（但不拖垮整体）。
    """
    stages = {}
    _stage(stages, "recommendation_track",
           lambda: _track_job_result(
               __import__("backend.engine.track_job",
                          fromlist=["x"]).run_append()),
           critical=False, dry_run=ctx.get("dry_run"))
    return JobResult(status=_overall(stages), summary={"stages": stages})


def _job_recommendation_rebuild(ctx):
    """周六 09:10：90 天窗口重建，把到期的 None 补成真实收益。"""
    stages = {}
    _stage(stages, "recommendation_rebuild",
           lambda: _track_job_result(
               __import__("backend.engine.track_job",
                          fromlist=["x"]).run_rebuild()),
           critical=False, dry_run=ctx.get("dry_run"))
    return JobResult(status=_overall(stages), summary={"stages": stages})


# 日报依赖的阶段时点。正常情况下从 scheduler_service.DEFAULT_SCHEDULE 读，
# 但那个模块会拉起 apscheduler（本地/轻量环境不一定装），所以留一份兜底，
# 并有一条测试在容器里断言两者一致 —— 避免悄悄漂移。
_EXPECTED_STAGE_TIMES = {
    # 08:20 的预检是盘前第一道门：它哪天不再排期，盘前的"一切正常"就没有人
    # 真的查过（日线齐不齐、停牌保护、依赖健康都靠它）。所以也算必需阶段。
    "dependency_preflight": (8, 20),
    "pre_market_sim": (8, 40),
    "pre_market_real": (8, 50),
    "close_price_sync": (15, 5),
    "post_market_core": (15, 15),
    "post_market_data": (15, 25),
    "signal_review": (16, 20),
    # 组合复盘 16:30 —— 不列进来的话，它哪天悄悄不再排期，17:00 的日报依然
    # 会说「没有缺失阶段」，因为日报只看这张表。
    "portfolio_review": (16, 30),
}


def _stage_due(job_id: str, now: datetime, grace_min: int = 30) -> bool:
    """这个阶段此刻是否「本该已经跑完」了。

    日报在 17:00 跑，但同一份代码也可能被手动在 11:00 触发：那时盘后阶段
    （15:15/15:25/16:20）还没到点，把没到点的阶段记成「缺失」是误报。
    """
    hour = minute = None
    try:
        from backend.scheduler_service import DEFAULT_SCHEDULE
        spec = DEFAULT_SCHEDULE.get(job_id) or {}
        hour, minute = int(spec["hour"]), int(spec["minute"])
    except Exception:
        pair = _EXPECTED_STAGE_TIMES.get(job_id)
        if pair:
            hour, minute = pair
    if hour is None:
        return True          # 不知道排期就按旧口径（要求跑过）
    scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return now >= scheduled + timedelta(minutes=grace_min)


def _run_stage_detail(run: dict | None, stage: str) -> dict:
    """从台账的一条运行记录里取出某个阶段的 detail。

    summary_json 在 SQLite 里是字符串，detail 里的 coverage 之类也可能被
    json.dumps 成字符串再塞回去（DoubleEncoded），这里一并解开。
    """
    if not run:
        return {}
    try:
        summary = run.get("summary_json") or run.get("summary") or {}
        if isinstance(summary, str):
            summary = json.loads(summary)
        st = (summary.get("stages") or {}).get(stage)
        if not st:
            return {}
        detail = st.get("detail") or {}
        if isinstance(detail, str):
            detail = json.loads(detail)
        if not isinstance(detail, dict):
            detail = {"detail": detail}
        return {"status": st.get("status"), **detail}
    except Exception as e:
        logger.debug("解析 %s 阶段明细失败: %s", stage, e)
        return {}


def _data_quality_from_run(run: dict | None) -> tuple[dict, list[str]]:
    """把盘后数据阶段的「覆盖到没到齐」提升成日报里的一等字段。

    这些数字以前只活在各阶段的 detail 里：15:25 那次 bar_warmup「367 只 stalled」
    在台账里只是 partial，没人点开就看不见；metrics 只剩 2 行也照样 succeeded。
    日报是唯一每天被看的汇总，所以在这里把缺口翻译成人能读的一行。
    """
    quality: dict = {}
    warnings: list[str] = []
    bars = _run_stage_detail(run, "bar_warmup")
    if bars:
        quality["bars"] = {k: bars.get(k) for k in
                           ("status", "ok", "failed", "pending", "waiting",
                            "stalled", "newest")}
        if bars.get("failed"):
            failed_codes = bars.get("failed_codes") or []
            if isinstance(failed_codes, str):
                try:
                    failed_codes = json.loads(failed_codes)
                except Exception:
                    failed_codes = [failed_codes]
            quality["bars"]["failed_codes"] = failed_codes
            warnings.append(f"日线未补齐 {bars['failed']} 只")
        elif bars.get("stalled"):
            warnings.append(f"日线源停滞 {bars['stalled']} 只（多为停牌/退市）")
    metrics = _run_stage_detail(run, "metrics")
    if metrics:
        cov = metrics.get("coverage")
        if isinstance(cov, str):
            try:
                cov = json.loads(cov)
            except Exception:
                cov = None
        quality["metrics"] = {"date": metrics.get("date"),
                              "coverage": cov,
                              "warnings": metrics.get("warnings")}
        if isinstance(cov, dict):
            for kind, v in cov.items():
                if not isinstance(v, dict):
                    continue
                expected = v.get("expected") or 0
                stored = v.get("stored") or 0
                if expected and stored < expected:
                    warnings.append(f"{kind} 指标覆盖 {stored}/{expected}")
    for st in ("news", "chip", "etf_share"):
        d = _run_stage_detail(run, st)
        if d and d.get("status") not in (None, "succeeded", "skipped"):
            warnings.append(f"{st} 阶段 {d.get('status')}")
    return quality, warnings


# ── 日报：新闻研判质量（近 7 天） ─────────────────────────────────────────────
#
# 背景：run_screening 每轮把新闻批量研判的质量写进 screening_results 的
# summary.news_quality（batches / scored / parse_failed_batches / wall_s …），
# 但「整批解析失败 → 当作无舆情」这条静默降级只留在单次文档里，跨天没人看得见。
# 日报是每天唯一被读的汇总，所以在这里补一小节：最近 7 天（与其他日均统计同
# 口径，含今天）的运行/批数/覆盖/失败/墙钟，并把同一份数字挂成结构化键。
NEWS_QUALITY_DAYS = 7
# 覆盖率告警线：与 backend/scripts/news_quality_report.py 的 COVERAGE_MIN_PCT 一致。
NEWS_QUALITY_COVERAGE_MIN_PCT = 90.0


def _news_pct_text(value) -> str:
    """覆盖率展示：1 位小数；没有分母（``None``）打 ``—``。"""
    try:
        return "—" if value is None else f"{float(value):.1f}%"
    except (TypeError, ValueError):
        return "—"


def _news_wall_text(value) -> str:
    """墙钟展示：1 位小数 + ``s``；没有样本打 ``—``。"""
    try:
        return "—" if value is None else f"{float(value):.1f}s"
    except (TypeError, ValueError):
        return "—"


def news_quality_section(docs) -> dict:
    """把最近 ``NEWS_QUALITY_DAYS`` 天的 ``screening_results`` 文档压成日报小节。

    纯函数：不碰 Mongo、不发网络，只吃 ``load_docs`` 读回来的假/真文档，便于
    单测。字段归一与聚合复用 ``backend.scripts.news_quality_report`` 的
    ``extract`` / ``summarize``，保证日报和 CLI 报表是同一口径（加权覆盖率
    ``sum(scored) / sum(batch_sizes)``，不是按天平均）。

    Args:
        docs: ``screening_results`` 文档序列（``None`` / 非序列按空处理）。

    Returns:
        ``{"days", "has_data", "runs", "batches", "scored", "batch_total",
        "coverage_pct", "parse_failed_batches", "call_failed_batches",
        "wall_p50", "legacy", "alert"}``：

        - ``has_data``：窗口内是否至少有一次运行带了 ``news_quality``。旧文档
          缺字段（``legacy``）不算有数据 —— 它们没有任何可展示的质量数字；
        - ``runs``：窗口内运行次数（含 legacy，只计一次，不重复计数）；
        - ``coverage_pct``：加权覆盖率（1 位小数），分母为 0 时 ``None``；
        - ``alert``：可执行告警文本，健康时为 ``None``。解析失败 > 0 或覆盖率
          < 90% 各给一句，用「；」连接。
    """
    from backend.scripts import news_quality_report as report

    try:
        docs = list(docs or ())
    except TypeError:
        docs = []
    rows = [report.extract(doc) for doc in docs]
    summary = report.summarize(rows, days=NEWS_QUALITY_DAYS)

    has_data = bool(summary.get("with_quality"))
    section = {
        "days": NEWS_QUALITY_DAYS,
        "has_data": has_data,
        "runs": int(summary.get("runs") or 0),
        "batches": int(summary.get("batches") or 0),
        "scored": int(summary.get("scored") or 0),
        "batch_total": int(summary.get("batch_total") or 0),
        "coverage_pct": summary.get("coverage_pct"),
        "parse_failed_batches": int(summary.get("parse_failed_batches") or 0),
        "call_failed_batches": int(summary.get("call_failed_batches") or 0),
        "wall_p50": summary.get("wall_p50"),
        "legacy": int(summary.get("legacy") or 0),
        "alert": None,
    }

    alerts: list[str] = []
    if has_data:
        parse_failed = section["parse_failed_batches"]
        if parse_failed > 0:
            alerts.append(
                f"新闻研判有 {parse_failed} 批解析失败，这些标的按无舆情处理")
        coverage = section["coverage_pct"]
        if (coverage is not None
                and coverage < NEWS_QUALITY_COVERAGE_MIN_PCT):
            uncovered = max(0, section["batch_total"] - section["scored"])
            alerts.append(
                f"新闻研判覆盖率 {_news_pct_text(coverage)} 低于 "
                f"{NEWS_QUALITY_COVERAGE_MIN_PCT:.0f}%，"
                f"未覆盖的 {uncovered} 只按无舆情处理")
    section["alert"] = "；".join(alerts) or None
    return section


def _news_int(value) -> int:
    """展示用整数：``None`` / 脏值打 0（结构化键里仍保留原始归一结果）。"""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def format_news_quality(section) -> str:
    """把 ``news_quality_section`` 的结果渲染成日报正文里的一行（纯函数）。

    无数据（空库 / 旧文档缺字段 / 取数异常降级）时只写
    「新闻研判质量（近 7 天）：近 7 天没有选股记录」—— 既不报错也不留空白。
    有数据时给出：运行次数、批数、覆盖（scored/sum(batch_sizes)）、解析失败
    批数、调用失败次数、墙钟 p50；``alert`` 非空则作为末句附上。
    """
    data = section if isinstance(section, dict) else {}
    try:
        days = int(data.get("days") or NEWS_QUALITY_DAYS)
    except (TypeError, ValueError):
        days = NEWS_QUALITY_DAYS

    if not data.get("has_data"):
        return f"新闻研判质量（近 {days} 天）：近 {days} 天没有选股记录"

    text = (
        f"新闻研判质量（近 {days} 天）：运行 {_news_int(data.get('runs'))} 次，"
        f"共 {_news_int(data.get('batches'))} 批，"
        f"覆盖 {_news_int(data.get('scored'))}/{_news_int(data.get('batch_total'))}"
        f"（{_news_pct_text(data.get('coverage_pct'))}），"
        f"解析失败 {_news_int(data.get('parse_failed_batches'))} 批，"
        f"调用失败 {_news_int(data.get('call_failed_batches'))} 次，"
        f"墙钟 p50 {_news_wall_text(data.get('wall_p50'))}")
    alert = data.get("alert")
    if isinstance(alert, str) and alert.strip():
        return text + f"。注意：{alert.strip()}。"
    return text + "。"


def _load_news_quality_docs(days: int = NEWS_QUALITY_DAYS) -> list[dict]:
    """读最近 ``days`` 个北京自然日的 ``screening_results``（本模块唯一 IO 点）。

    窗口口径直接复用 ``backend.scripts.news_quality_report.load_docs``：按北京
    零点截断、``created_at`` / ``screened_at`` 两个字段都认。``get_db()`` 返回
    ``None``（Mongo 未配置/未安装/连不上）时抛 ``RuntimeError``，由调用方降级。
    """
    from backend.db import get_db
    from backend.scripts import news_quality_report as report

    db = get_db()
    if db is None:
        raise RuntimeError("MongoDB 不可用（get_db() 返回 None）")
    return report.load_docs(db, days)


def _news_quality_for_report(days: int = NEWS_QUALITY_DAYS):
    """取数 + 降级：返回 ``(section | None, 正文文案)``。

    日报是每天唯一被读的汇总，Mongo 抖动、旧文档缺字段、库为空都不能让它
    生成失败：任何异常只留一行 ``logger.warning``，正文退回「近 7 天没有选股
    记录」，结构化键省略（返回 ``None``）。
    """
    fallback = format_news_quality({"days": days, "has_data": False})
    try:
        docs = _load_news_quality_docs(days)
        section = news_quality_section(docs)
    except Exception as exc:              # noqa: BLE001 - 日报绝不因取数失败而挂
        logger.warning(
            "[日报] 新闻研判质量取数失败，降级为近 %d 天无数据: %s: %s",
            days, type(exc).__name__, exc)
        return None, fallback
    if not isinstance(section, dict) or not section.get("has_data"):
        return None, format_news_quality(section)
    return section, format_news_quality(section)


# ── 日报：深度分析预算（今日） ───────────────────────────────────────────────
#
# 背景：深度分析单次约 11 万 token / 350s，日预算闸门
# （``backend.engine.deep_budget`` 的 ``read_limits`` / ``spend_today`` /
# ``allow``）已经上线并在盘前生效，但「今天用了多少、还剩多少」此前只存在于
# ``/api/llm/usage`` 和容器日志里。日报是每天唯一会被认真读的产物，成本必须
# 在这里可见 —— 而且只占一行，取不到账也只多一句「暂时不可读」。
DEEP_BUDGET_WARN_PCT = 90.0
DEEP_BUDGET_TITLE = "深度分析预算"
#: 年化成本段的口径：近 N 个自然日（含今天）的总花费折成一年，再除账户总资产。
#: 与 ``deep_budget.cost_between(30)`` 的窗口一致（该窗口不含 ``scene`` 过滤）。
_BURN_RATE_WINDOW_DAYS = 30


def _budget_int(value):
    """展示用整数：``None`` 保持 ``None``（未知），脏值按 0（与展示口径一致）。"""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return 0


def _budget_num_text(value) -> str:
    """千分位数字；``None`` 写「未知」（与 ``format_news_quality`` 的风格一致）。"""
    number = _budget_int(value)
    return "未知" if number is None else f"{number:,}"


def _cost_segment(value) -> str:
    """把「今日深度分析花了多少钱」渲染成 ``｜≈10.66 元``；不可信时返回空串。

    ``value`` 来自 :func:`_deep_budget_for_report` 的 ``cost``（单位：元）。
    展示路径的硬约定是「算不出来就不写」：返回 ``""`` 时预算行与没有这个功能
    时**逐字节相同**（既有快照断言依赖这一点）。负值、inf、布尔、非数值一律
    当作没有 —— 一串 ``≈-3.00 元`` 比不显示更糟。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return ""
    amount = float(value)
    if not math.isfinite(amount) or amount < 0:
        return ""
    return "｜≈%s 元" % f"{amount:,.2f}"


def _period_amount_text(value) -> str:
    """本周/本月窗口金额 → ``20.82``；不可信时返回空串。

    口径与 :func:`_cost_segment` 完全一致（布尔、非数值、``NaN`` / ``inf``、
    负数都不算数），只是不含「｜」与「元」—— 周和月要拼进同一段，单位只写
    一次。千分位与金额段一致：周花费上万时 ``1,234.56`` 比 ``1234.56`` 好读。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return ""
    amount = float(value)
    if not math.isfinite(amount) or amount < 0:
        return ""
    return f"{amount:,.2f}"


def _period_segment(week_cost, month_cost) -> str:
    """把周/月金额拼成 ``｜本周≈20.82 元、本月≈79.78 元``；都不可信时空串。

    ``week_cost`` / ``month_cost`` 来自 :func:`_deep_budget_for_report`
    （单位：元，算不出来是 ``None``）。两个都可写时按「周、月」顺序拼，只有
    一个可用就只写那一个 —— 缺一个不写「未知」：周/月是附加信息，不是账本
    字段，写「本周≈未知 元」既难看又容易被读成「这周没花钱」。

    返回 ``""`` 时整行与没有这个功能时**逐字节相同**（既有快照断言依赖）。
    """
    parts = []
    week_text = _period_amount_text(week_cost)
    if week_text:
        parts.append(f"本周≈{week_text} 元")
    month_text = _period_amount_text(month_cost)
    if month_text:
        parts.append(f"本月≈{month_text} 元")
    return "｜" + "、".join(parts) if parts else ""


def format_deep_budget(budget) -> str:
    """把预算 dict 渲染成日报正文里的一行（纯函数）。

    ``budget`` 来自 :func:`_deep_budget_for_report`，键为 ``limit_tokens`` /
    ``used_tokens`` / ``remaining_tokens`` / ``calls`` / ``allow`` /
    ``unavailable``（以及可选的 ``cost`` / ``eta_segment`` / ``week_cost`` /
    ``month_cost``）。四种形态（数字千分位，``None`` 写「未知」）：

    - 已设限额：``深度分析预算：已用 264,498 / 600,000 token（剩余 335,502），
      今日 11 次调用``；
    - 未设限（``limit_tokens == 0``，沿用 ``deep_budget`` 的「0 = 不限」）：
      ``深度分析预算：未设限（今日已用 264,498 token，11 次调用）``；
    - 今日零用量：``深度分析预算：今日尚未使用（限额 600,000 token）``；
    - 取不到账（``unavailable``）：``深度分析预算：暂时不可读（<reason>）``。

    ``week_cost`` / ``month_cost`` 都是合格数值时，在**今日金额段之后、
    ``　⚠ 接近上限`` 之前**插一段 ``｜本周≈20.82 元、本月≈79.78 元``（只有
    一个可用就只写那一个）。两者都不可用时整行与没有这段功能时**逐字节
    相同**。这段只在「已用 / 限额」形态里出现：``今日尚未使用`` / ``限额未知``
    / ``未设限`` 三个分支既没有今日金额段，也不写周/月金额。

    ``budget["burn_rate"]``（``{"nav", "cost", "days"}``，来自
    :func:`_burn_rate_info`）可算时，在**周/月段之后、``　⚠ 接近上限`` 之前**
    再拼一段 ``｜成本≈19%/年（资产 5,582.36 元，近 30 天 87.83 元）``（见
    :func:`_burn_rate_segment`）。它与今日/周/月金额同属「这个窗口花了多少」，
    所以**只在带今日金额的两个分支**拼：``已用 / 限额`` 与 ``未设限``；
    ``今日尚未使用`` / ``暂时不可读`` / ``限额未知`` 没有金额语境，一律不拼。
    键缺失或不可信时是空串，整行与没有这段功能时**逐字节相同**。

    用量达到限额的 ``DEEP_BUDGET_WARN_PCT``（90%）时行尾追加
    ``　⚠ 接近上限``（全角空格分隔，与正文中文标点一致）。这只是展示层提示：
    **不**改变日报的 partial 判定，也不进 ``warnings`` —— 预算描述的是成本，
    不是「今天哪个阶段没跑」。

    ``budget["eta_segment"]`` 是非空字符串时，原样拼在整行最末尾（内容由
    :func:`_deep_eta_segment` 算、由 :func:`_deep_budget_for_report` 取数放进
    dict，本函数仍是纯函数）：``…今日 5 次调用｜按最近 p90 ≈ 还能跑 0 次
    （今日深度分析已停止，其余候选只做快速分析）``。括号里那句只在
    ``left == 0`` 且 ``allow is False``（调度器确实停了）时才出现，见
    :func:`_deep_eta_segment`。为空 / 类型不对 / 整块「暂时不可读」时不拼 ——
    输出与没有这个功能时**逐字节相同**。
    """
    data = budget if isinstance(budget, dict) else {}

    # 尾段只是附加说明：类型不对就当没有，绝不在这里抛异常（展示路径）。
    segment = data.get("eta_segment")
    if data.get("unavailable") or not isinstance(segment, str):
        segment = ""
    # 金额同理：算不出来或不可信时不拼，输出与没有这个功能时逐字节相同。
    # 没有用量就没有钱可算：``used`` 是 ``None``（限额不可读）或 0（今天没跑）
    # 时写「≈0.00 元」只是噪声，与「今日尚未使用」分支的口径保持一致。
    used_tokens = _budget_int(data.get("used_tokens"))
    cost_segment = _cost_segment(data.get("cost")) if used_tokens else ""
    # 年化成本段只在下面两个带今日金额的分支里拼（口径见 docstring）：它回答
    # 的是「这个窗口花掉的钱折成年化是多少」，脱离金额语境就没有意义。
    burn_segment = _burn_rate_segment(data.get("burn_rate"))

    if data.get("unavailable"):
        reason = str(data.get("reason") or "").strip()[:200]
        suffix = f"（{reason}）" if reason else ""
        return f"{DEEP_BUDGET_TITLE}：暂时不可读{suffix}"

    limit = _budget_int(data.get("limit_tokens"))
    used = used_tokens
    calls = _budget_int(data.get("calls"))

    if limit is None:
        # 限额字段缺失/不可读：既不能说「未设限」，也不能假装额度是 0。
        return (f"{DEEP_BUDGET_TITLE}：限额未知"
                f"（今日已用 {_budget_num_text(used)} token，"
                f"{_budget_num_text(calls)} 次调用）" + cost_segment + segment)
    if limit <= 0:
        return (f"{DEEP_BUDGET_TITLE}：未设限"
                f"（今日已用 {_budget_num_text(used)} token，"
                f"{_budget_num_text(calls)} 次调用）" + cost_segment
                + burn_segment + segment)
    if used == 0:
        # 一分钱没花时不写「≈0.00 元」：那是噪声，不是信息。
        return (f"{DEEP_BUDGET_TITLE}：今日尚未使用"
                f"（限额 {_budget_num_text(limit)} token）" + segment)

    line = (f"{DEEP_BUDGET_TITLE}：已用 {_budget_num_text(used)} / "
            f"{_budget_num_text(limit)} token"
            f"（剩余 {_budget_num_text(data.get('remaining_tokens'))}），"
            f"今日 {_budget_num_text(calls)} 次调用")
    line += cost_segment
    # 周/月金额是今日金额的注脚：紧随其后、告警之前（告警与 p90 尾段都属于
    # 「今天怎么样了」，周/月属于「这个窗口花了多少」）。没有合格数值时
    # _period_segment 返回 ""，整行与改动前逐字节相同。
    line += _period_segment(data.get("week_cost"), data.get("month_cost"))
    # 年化成本紧随周/月：同属「这个窗口花了多少」，告警与 p90 尾段则属于
    # 「今天怎么样了」。空串时整行与没有这段功能时逐字节相同。
    line += burn_segment
    # 用乘法比较避免浮点边界：limit=600_000 时 540_000 必须告警。
    if used is not None and used * 100 >= limit * DEEP_BUDGET_WARN_PCT:
        line += "　⚠ 接近上限"
    return line + segment


def _deep_eta_segment(limits: dict, spend: dict, *, allow=None) -> str:
    """「按最近 p90 估算今天还能跑几次」的尾段；算不出确定的次数就返回空串。

    返回形如 ``｜按最近 p90 ≈ 还能跑 3 次``：次数 **0 也要写**（那正是「今天
    到此为止」的有效信息）。``left == 0`` 且 ``allow is False`` 时再补一句结论
    —— ``｜按最近 p90 ≈ 还能跑 0 次（今日深度分析已停止，其余候选只做快速分析）``。
    只写「0 次」会被读成「p90 算不出来」或「额度还够但今天不跑了」；补上这句
    才能说清「深度分析已经停了，剩下的候选走快速分析」。

    **为什么必须同时看 ``allow``**：``left`` 来自
    ``runs_left(limits, spend, reserve)``，``reserve`` 是按最近 p90 估的单次
    成本，所以 ``left`` 只是「按一次 p90 还能跑满几次」（整除、向下取整）；而
    调度器真正看的是 ``allow(spend, limits)``。两者会在「账上还有钱、但不够
    一次 p90」时分开：

    - ``tokens_left = 50_000``：``allow()`` 的口径，账上确实还剩 5 万；
    - ``reserve = 120_000``：最近 p90 单次成本；
    - ``runs_left = 0``：``50_000 // 120_000``；
    - ``allow = True``：``allow()`` 只看「已用是否达到限额」，没到就放行。

    此时调度器**还会继续跑**，写「今日深度分析已停止」是事实错误。所以短语的
    条件是 ``left == 0 and allow is False``：

    - ``allow is True`` → 不追加：只是「按 p90 一次都跑不满」，不是停机；
    - ``allow is None`` → 不追加。省略该参数（老调用点）等于「停机与否未知」；
      「已经停机」是事实断言，不知道就不说；
    - ``left > 0`` → 与从前完全一样（次数不是 0，谈不上停不停）。

    判断一律用 ``is False`` / ``is True``：``0`` / ``""`` 这类假值不是「已停机」
    的证据，按真值判断会把它们当成 ``False`` 写出假话。

    ``allow`` 由调用方从**已经算过**的 ``deep_budget.allow()`` 决策里取
    （见 :func:`_deep_budget_for_report`），本函数不再查一次：日报不为一句
    附注多打一趟库。

    数据来源全部在 :mod:`backend.engine.deep_budget`，日报不自己再算一套：

    - ``reserve_from_history()``：按最近若干次深度调用的 p90 估算「单次要吃
      多少 token」；
    - ``runs_left(limits=..., spend=..., reserve=...)``：真实账本 + 该 p90 →
      剩余可跑次数。

    之所以必须按最近的 p90 而不是静态预估：静态 12 万/次把 60 万额度当成能跑
    5 次，实际每次 42~57 万，当天烧到 257 万（4.28×）后才停 —— 「还能跑几次」
    写错比不写更糟。

    ``deep_budget`` / ``runs_left`` / ``reserve_from_history`` 任一缺失（旧部署、
    测试里被摘掉）或抛异常，以及返回值不是非负 ``int``（``None`` / ``bool`` /
    ``float`` / 负数）都降级成 ``""``：这只是展示层附加说明，绝不能因为它让
    日报少一行，更不能让日报变 partial。惰性 import：本模块导入时不碰
    ``deep_budget``。
    """
    try:
        from backend.engine import deep_budget
    except Exception as exc:          # noqa: BLE001 - 预算模块缺失只少一段话
        logger.debug("[日报] 深度分析 p90 余量推算不可用: %s: %s",
                     type(exc).__name__, exc)
        return ""
    runs_left = getattr(deep_budget, "runs_left", None)
    reserve_from_history = getattr(deep_budget, "reserve_from_history", None)
    if not callable(runs_left) or not callable(reserve_from_history):
        return ""
    try:
        reserve = reserve_from_history()
        left = runs_left(limits=limits, spend=spend, reserve=reserve)
    except Exception as exc:          # noqa: BLE001 - 推算失败只少一段话
        logger.debug("[日报] 深度分析 p90 余量推算失败，跳过该段: %s: %s",
                     type(exc).__name__, exc)
        return ""
    # bool 是 int 的子类：True 不该被写成「还能跑 1 次」。
    if isinstance(left, bool) or not isinstance(left, int) or left < 0:
        return ""
    text = f"｜按最近 p90 ≈ 还能跑 {left} 次"
    if left == 0 and allow is False:
        # 「0 次」是结论不是数据：读者要知道剩下的候选改走快速分析，而不是
        # 「日报少了一行数字」。但「已停止」是事实断言，只有调度器真的不放行
        # （allow is False）才能写：left 是按 p90 单次成本整除出来的，账上
        # 还剩 5 万、p90 是 12 万时 left 也是 0，而 allow() 仍会放行。
        # allow is True = 只是不够一次 p90；allow is None = 不知道停没停，
        # 两者都不写。left > 0 与所有降级路径保持原样。
        text += "（今日深度分析已停止，其余候选只做快速分析）"
    return text


def deep_budget_section(budget) -> str:
    """带标题的一段（纯函数）：标题行「深度分析预算（今日）」+ 明细行。

    与 :func:`format_deep_budget` 共用同一份文案，只是把「深度分析预算：」
    这个前缀换成点明口径（上海自然日）的标题，避免正文里同一句话出现两次。
    日报正文为了让成本只占一行，直接插 ``format_deep_budget`` 的输出；需要
    单独成段的场景（邮件摘要 / 控制台）用本函数。
    """
    detail = format_deep_budget(budget)
    prefix = f"{DEEP_BUDGET_TITLE}："
    if detail.startswith(prefix):
        detail = detail[len(prefix):]
    return f"{DEEP_BUDGET_TITLE}（今日）\n{detail}"


def _period_cost(name: str) -> float | None:
    """取 ``deep_budget`` 的窗口金额（``week_cost`` / ``month_cost``），单位元。

    与 :func:`_deep_eta_segment` 同一套降级口径：这只是日报里的附加信息，
    绝不能因为它让整行降级、更别说让日报失败。以下情况一律返回 ``None``，
    由展示层决定「不写这一段」：

    - 模块缺失（``backend.engine.deep_budget`` import 失败）—— 老部署 / 测试里
      被摘掉；
    - 函数缺失（不是 callable，包括 ``None`` 这个「明确摘掉」的桩）；
    - 调用抛异常；
    - 返回值不是**有限非负**数值：``None``、``bool``（``True`` 会被 ``float()``
      当成 1，写成「本周≈1.00 元」比不写更糟）、``str``、``NaN`` / ``inf``、
      负数。

    惰性 import：本模块导入时不碰 ``deep_budget``，普通任务不必为日报多背
    一次 Mongo 连接。
    """
    try:
        from backend.engine import deep_budget
        getter = getattr(deep_budget, name, None)
        if not callable(getter):
            return None
        value = getter()
    except Exception as exc:          # noqa: BLE001 - 周/月金额只少一段话
        logger.debug("[日报] 深度分析 %s 取数失败，跳过该段: %s: %s",
                     name, type(exc).__name__, exc)
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _burn_rate_segment(info) -> str:
    """把「近 N 天推理花费折成年化、占账户总资产多少」渲染成一段（纯函数）。

    ``info`` 来自 :func:`_burn_rate_info`，形如
    ``{"nav": 5582.36, "cost": 87.83, "days": 30}``：

    - ``nav``：账户总资产（元，必须为正）；
    - ``cost``：近 ``days`` 天（含今天）的总花费（元，非负）；
    - ``days``：窗口天数，缺省 :data:`_BURN_RATE_WINDOW_DAYS`（30）。

    年化 = ``cost / days * 365``；占比 = ``年化 / nav * 100``。返回
    ``｜成本≈19%/年（资产 5,582.36 元，近 30 天 87.83 元）``。

    百分比小于 1 时保留一位小数（``≈0.4%/年``）：一个每天烧几毛钱的小账户
    折成年化可能只有零点几个百分点，``0%/年`` 会把它写成「免费」，而这条
    信息的全部价值就在于「它不是免费的」。

    任何不可信输入（``None`` / 非 dict / 布尔 / 非数值 / ``NaN`` / ``inf`` /
    ``nav <= 0`` / ``cost < 0`` / ``days <= 0``）都返回 ``""`` —— 返回空串时
    预算行与没有这个功能时**逐字节相同**（既有快照断言依赖这一点）。这与
    :func:`_cost_segment` / :func:`_period_segment` 的降级口径一致：展示路径
    宁可少一段话，也不写一串自己都不信的百分比。
    """
    if not isinstance(info, dict):
        return ""
    nav = info.get("nav")
    if isinstance(nav, bool) or not isinstance(nav, (int, float)):
        return ""
    nav = float(nav)
    if not math.isfinite(nav) or nav <= 0:
        return ""
    cost = info.get("cost")
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        return ""
    cost = float(cost)
    if not math.isfinite(cost) or cost < 0:
        return ""
    days = info.get("days", _BURN_RATE_WINDOW_DAYS)
    if isinstance(days, bool) or not isinstance(days, (int, float)):
        return ""
    days = float(days)
    if not math.isfinite(days) or days <= 0:
        return ""
    try:
        pct = cost / days * 365 / nav * 100
    except (OverflowError, ZeroDivisionError):   # 极端值不该让日报挂
        return ""
    if not math.isfinite(pct):                   # cost 极大时年化可能溢出成 inf
        return ""
    pct_text = f"{pct:.1f}" if pct < 1 else f"{pct:.0f}"
    return (f"｜成本≈{pct_text}%/年"
            f"（资产 {nav:,.2f} 元，近 {days:g} 天 {cost:,.2f} 元）")


def _burn_rate_info() -> dict | None:
    """取「近 30 天花费 + 账户总资产」，供年化成本段使用；取不到返回 ``None``。

    两个数来自两个不同的库，任一读不到就整段不写（半句话不如没有）：

    - 花费：``deep_budget.cost_between(30)``（元；``None`` 表示读不到账，**不是
      0**）。注意它的口径是「这段时间一共烧了多少钱」—— 含快速分析与
      ``ok=False`` 的失败调用，不按 ``scene`` 过滤；
    - 资产：``mysql_db.get_daily_equity(1)`` 的**最近一行** ``total_assets``
      （与 :func:`_equity_maturity_line` 同一个取数入口；``get_daily_equity``
      返回按日期升序，所以「最近」是最后一行的值）。

    两个模块都是惰性 import：本模块导入时不碰 Mongo / MySQL，普通任务不必为
    日报多背一次连接。任何异常（模块缺失、函数缺失、抛异常、缺字段、脏值）
    都只记一条 ``logger.debug`` 并返回 ``None``，**绝不抛** —— 年化成本只是
    日报里的一句附注，取不到就不说。
    """
    # 先读账：读不到就不用再白连一次 MySQL（无库环境下每次连接都要等超时）。
    try:
        from backend.engine import deep_budget

        cost_between = getattr(deep_budget, "cost_between", None)
        if not callable(cost_between):
            logger.debug("[日报] deep_budget 没有 cost_between，跳过年化成本段")
            return None
        cost = cost_between(_BURN_RATE_WINDOW_DAYS)
    except Exception as exc:          # noqa: BLE001 - 年化成本只少一段话
        logger.debug("[日报] 深度分析近 %d 天花费读取失败，跳过年化成本段: %s: %s",
                     _BURN_RATE_WINDOW_DAYS, type(exc).__name__, exc)
        return None
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        logger.debug("[日报] 近 %d 天花费不是数值（%r），跳过年化成本段",
                     _BURN_RATE_WINDOW_DAYS, cost)
        return None
    cost = float(cost)
    if not math.isfinite(cost) or cost < 0:
        logger.debug("[日报] 近 %d 天花费不是有效的非负数（%r），跳过年化成本段",
                     _BURN_RATE_WINDOW_DAYS, cost)
        return None

    try:
        from backend import mysql_db

        rows = mysql_db.get_daily_equity(1) or []
    except Exception as exc:          # noqa: BLE001 - 同上，只是少一段话
        logger.debug("[日报] 账户总资产读取失败，跳过年化成本段: %s: %s",
                     type(exc).__name__, exc)
        return None
    if not rows:
        logger.debug("[日报] 权益快照为空，跳过年化成本段")
        return None
    try:
        nav = rows[-1].get("total_assets")
    except Exception as exc:          # noqa: BLE001 - 形状不对也只是少一段话
        logger.debug("[日报] 权益快照形状异常，跳过年化成本段: %s: %s",
                     type(exc).__name__, exc)
        return None
    if isinstance(nav, bool) or not isinstance(nav, (int, float)):
        logger.debug("[日报] 权益快照缺 total_assets 或不是数值（%r），"
                     "跳过年化成本段", nav)
        return None
    nav = float(nav)
    if not math.isfinite(nav) or nav <= 0:
        logger.debug("[日报] 账户总资产不是有效的正数（%r），跳过年化成本段", nav)
        return None
    return {"nav": nav, "cost": cost, "days": _BURN_RATE_WINDOW_DAYS}


def _deep_budget_for_report() -> dict:
    """取数 + 降级：返回日报用的预算块（本模块唯一碰预算 IO 的点）。

    调 ``deep_budget.read_limits()`` 与 ``deep_budget.spend_today()``。
    ``spend_today`` 自己已经保证「读不到账」时返回 ``unavailable=True`` 而
    不是抛异常，但这里仍整体包一层 try/except，并且把
    ``spend["unavailable"]`` 也当成取数失败：账本读不到时写「今日尚未使用」
    会是假话，宁可显示「暂时不可读」。

    Returns:
        正常时 ``{"limit_tokens", "used_tokens", "remaining_tokens", "calls",
        "allow", "eta_segment", "unavailable": False}``（``remaining_tokens`` 在
        未设限时为 ``None``，与 ``deep_budget.allow`` 的 ``tokens_left`` 同义；
        ``eta_segment`` 是「｜按最近 p90 ≈ 还能跑 N 次」尾段（``allow`` 取自
        同一个 ``decision`` 一并传进去，见 :func:`_deep_eta_segment`），
        算不出来时为空串；另有两个附加键 ``week_cost`` /
        ``month_cost``：本周（周一 00:00 起）/本月（1 日 00:00 起）至今的
        总花费，单位元，取不到时均为 ``None``，见 :func:`_period_cost`；
        以及**可选的** ``burn_rate``：``{"nav", "cost", "days"}``（近 N 天
        花费与账户总资产，见 :func:`_burn_rate_info`），**算不出来时这个键
        根本不存在** —— 展示层据此保持老输出逐字节不变）；
        任何异常/读不到账时 ``{"unavailable": True, "reason": str(exc)[:200]}``。
        **永不抛异常**：预算只是日报的旁路信息，取不到就少一行数字。

    周/月金额与 ``cost`` 一样只是附注：先调 ``deep_budget.week_cost()`` /
    ``month_cost()``，拿不到（老部署 / 读库失败 / 脏值）就写 ``None``，不会
    把整块降级成「暂时不可读」—— 今天的账读得到，就没有理由因为周窗口读不到
    而说「暂时不可读」。
    """
    from backend.engine import deep_budget

    try:
        limits = deep_budget.read_limits()
        spend = deep_budget.spend_today()
        if not isinstance(spend, dict):
            spend = {}
        if spend.get("unavailable"):
            raise RuntimeError("token_usage 读不到：Mongo 未配置或查询失败")
        decision = deep_budget.allow(spend, limits)
        # p90 尾段只是附加说明：即便 _deep_eta_segment 违反「永不抛异常」的
        # 契约，也只该少一段话，不能让整行降级成「暂时不可读」。
        # allow 取自上面同一个 decision：既保证「已停止」与调度器的判断同源，
        # 也避免为一句附注再调一次 allow()（那可能又去读库）。
        try:
            eta_segment = _deep_eta_segment(limits, spend,
                                            allow=decision.get("allow"))
        except Exception:             # noqa: BLE001 - 附注失败就当作没有
            eta_segment = ""
        # 金额也是附注：计价器缺失/异常只该少一段话（老部署没有 cost_of_spend）。
        try:
            cost_of_spend = getattr(deep_budget, "cost_of_spend", None)
            cost = float(cost_of_spend(spend)) if callable(cost_of_spend) else None
            if cost is not None and not math.isfinite(cost):
                cost = None
        except Exception:             # noqa: BLE001
            cost = None
        # 周/月金额同样是附注：函数缺失（老部署）或读库失败都只写 None，
        # 由 format_deep_budget 决定不写那一段。
        week_cost = _period_cost("week_cost")
        month_cost = _period_cost("month_cost")
        # 年化成本同样是附注（近 30 天花费 ÷ 账户总资产），而且它在**能算出来
        # 时才有键**：算不出来就不加，保证老输出逐字节不变。
        try:
            burn_rate = _burn_rate_info()
        except Exception as exc:      # noqa: BLE001 - 附注失败就当作没有
            logger.debug("[日报] 深度分析年化成本取数失败，跳过该段: %s: %s",
                         type(exc).__name__, exc)
            burn_rate = None
        budget = {
            "limit_tokens": int((limits or {}).get("token_limit") or 0),
            "used_tokens": int(spend.get("tokens") or 0),
            # allow() 对「未设限」返回 None，展示层据此写「未设限」。
            "remaining_tokens": decision.get("tokens_left"),
            "calls": int(spend.get("calls") or 0),
            "allow": bool(decision.get("allow")),
            "eta_segment": eta_segment,
            "cost": cost,
            "week_cost": week_cost,
            "month_cost": month_cost,
            "unavailable": False,
        }
        if burn_rate:
            budget["burn_rate"] = burn_rate
        return budget
    except Exception as exc:          # noqa: BLE001 - 日报绝不因预算取数失败而挂
        logger.warning(
            "[日报] 深度分析预算取数失败，降级为「暂时不可读」: %s: %s",
            type(exc).__name__, exc)
        return {"unavailable": True, "reason": str(exc)[:200]}


#: 日报执行层统计的取数上限：signals 表按 id 倒序取最近 N 条再按日期过滤。
#: 一天的决策记录通常几十条（每轮分析每只标的一条），300 足够覆盖当日全部批次。
_EXEC_SIGNAL_SCAN_LIMIT = 300


def _exec_stats_for_report(day: str) -> dict | None:
    """取当日决策记录并汇总执行层指标；取不到数就返回 None（纯旁路）。

    数据源是 ``backend.storage`` 的 signals 表（``save_signal`` 写、``list_signals``
    读，实盘/模拟盘的决策都落在那里）：调度器给「买不起一手」的买入写一条
    ``decision_status="资金不足以成手"`` 的决策记录，但此前日报完全不体现。
    这里**只读一次**、按 ``created_at`` 前缀过滤当日记录，再交给
    ``exec_metrics.summarize_decisions`` 汇总。

    任何异常（库不存在、表结构旧、Mongo/SQLite 不可用）都降级为 None 并记
    warning —— 日报不该因为多一行统计而失败，也不改变日报的 status/warnings。

    Args:
        day: 日期前缀，形如 ``"2026-11-12"``（与 ``storage._now()`` 同格式）。

    Returns:
        非空统计字典（``total > 0``）；当日没有决策或取数失败时返回 None。
    """
    try:
        from backend import storage
        from backend.engine.exec_metrics import summarize_decisions

        rows = storage.list_signals(limit=_EXEC_SIGNAL_SCAN_LIMIT) or []
    except Exception as exc:          # noqa: BLE001 - 日报绝不因旁路统计而挂
        logger.warning(
            "[日报] 执行层统计取数失败，跳过该行: %s: %s",
            type(exc).__name__, exc)
        return None

    today_rows = [
        row for row in rows
        if isinstance(row, dict)
        and str(row.get("created_at") or "").startswith(day)
    ]
    if not today_rows:
        return None
    try:
        stats = summarize_decisions(today_rows)
    except Exception as exc:          # noqa: BLE001 - 统计失败同样只少一行
        logger.warning(
            "[日报] 执行层统计汇总失败，跳过该行: %s: %s",
            type(exc).__name__, exc)
        return None
    return stats if stats.get("total") else None


# ── 日报：账户体检（近 N 天可执行 / 持仓 / 现金） ────────────────────────────
#
# 生产账户连续多日 0 可执行买点、长期空仓，而日报正文只有「今日筛选 N 只」——
# 「一直空仓」和「一直在做」在文本里长得一模一样。这一行把账户状态直接写进
# 日报：近 N 天有几天真的下得了单、持仓几只、现金多少。
#
# 取数与判定复用 ``backend.scripts.audit_production``（同一套口径，不再复制一遍
# 「买得起」的算法），但只在函数体内惰性 import：那个模块会连 Mongo/MySQL，
# 普通任务不该为日报多背一个启动依赖，也避免与 scripts 层形成循环 import。


def _audit_num(value) -> float | None:
    """账本数值字段 → float；``None`` / ``bool`` / 空串 / 非有限值一律 None（未知）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _audit_holdings_value(holdings) -> float:
    """持仓市值（元）：优先 ``current_amount``，否则 ``count * current_price``。"""
    total = 0.0
    for row in holdings:
        if not isinstance(row, dict):
            continue
        amount = _audit_num(row.get("current_amount"))
        if amount is None or amount <= 0:
            amount = ((_audit_num(row.get("count")) or 0.0)
                      * (_audit_num(row.get("current_price")) or 0.0))
        total += amount
    return total


def _repo_root() -> str:
    """仓库根目录：跟踪路径（``backend/scheduler.py`` 等）的基准。

    不从 cwd 推 —— 日报既可能在调度器进程里跑（镜像是 WORKDIR），也可能在
    ``docker exec -w /app`` 的临时进程里跑，两处 cwd 不同会得出不同结论。
    """
    try:
        import backend as _backend_pkg
        return os.path.dirname(os.path.dirname(
            os.path.abspath(_backend_pkg.__file__)))
    except Exception:                 # noqa: BLE001 - 推不出来就退回 cwd
        return "."


def _stale_code_suffix() -> str:
    """进程启动后代码又被改过 → 返回体检行后缀；否则空串。

    生产代码通过 bind mount 进容器，改文件不会重启进程（2026-11-18 发现进程
    已经 5 天没重启，那 5 天的改动一行都没生效）。容器里没有 git，唯一可靠的
    信号是「文件 mtime 晚于进程启动时间」——启动时间取 ``/proc/<pid>`` 目录的
    mtime，pid 用**当前进程**：日报就跑在调度器里，它的启动时间就是服务的启动
    时间；在测试/CLI 里则自然等于本进程启动时刻，不会误报。

    只在**确认为陈旧**时返回内容，其余（无法判断、模块缺失、异常）一律空串：
    日报的既有断言与生产日志都按「没这回事就逐字节不变」的约定维护。
    """
    try:
        from backend.engine import runtime_build

        root = _repo_root()
        # 绝对路径 + root：file_mtimes 用给定路径做存在性检查（相对 cwd），
        # root 只负责把返回键变回相对形式。只传 root 会在 cwd≠仓库根时扫空。
        paths = tuple(os.path.join(root, p)
                      for p in runtime_build.DEFAULT_TRACKED)
        status = runtime_build.build_status(pid=os.getpid(), paths=paths,
                                            root=root)
        stale = status.get("stale") or []
        if status.get("up_to_date") is False and stale:
            return f"｜代码早于进程({len(stale)})"
    except Exception as exc:          # noqa: BLE001 - 一行提示不值得让日报失败
        logger.debug("[日报] 代码陈旧检查不可用: %s: %s", type(exc).__name__, exc)
    return ""


def _audit_line_for_report(day: str, *, days: int = 7) -> str:
    """日报体检行：近 ``days`` 天可执行天数 + 持仓只数 + 可用现金。

    输出固定一行（全角冒号后一个空格，数字不带千分位）：

        体检：近7天 可执行2天（只看买得起3天）｜持仓1只｜现金12000元

    口径全部来自 :mod:`backend.scripts.audit_production`：天数取
    ``summarize_screening`` 的 ``executable_now`` /
    ``executable_affordability_only``，预算按「可用现金 + 持仓市值」×
    单标的上限（``slot_budget``）算 —— 与生产审计命令同一个数，不另立口径。

    函数**只读、绝不抛异常**：模块缺失、Mongo/MySQL 不可用、字段缺失、
    ``summarize_screening`` 返回空 dict，一律返回 ``""``（日报少一行）并记
    ``logger.debug`` —— 宁可没有这一行，也不能出现「现金None元」这种半截文本。
    不写库、不发网络请求、不调 LLM，也不改变日报的 status/warnings。

    Args:
        day: 日报日期（``"2026-11-12"`` 形式），只用于日志定位。
        days: 回看窗口（自然日，含今天）。

    Returns:
        一行体检文本；取不到数时为空串。
    """
    try:
        from backend.scripts.audit_production import (
            load_account_state, load_screening_docs, slot_budget,
            summarize_screening)

        window = max(1, int(days))
        docs = load_screening_docs(days=window)
        account, holdings = load_account_state()
        account = account if isinstance(account, dict) else {}
        holdings = list(holdings) if isinstance(holdings, (list, tuple, set)) else []

        cash = _audit_num(account.get("available_cash"))
        if cash is None:
            # 现金读不出来就整行不要：缺这一格的体检比没有体检更容易误导。
            return ""
        market_value = _audit_num(account.get("total_current_value"))
        if market_value is None:
            market_value = _audit_num(account.get("market_value"))
        if market_value is None or market_value <= 0:
            market_value = _audit_holdings_value(holdings)

        stats = summarize_screening(
            docs or [], budget=slot_budget(cash + market_value))
        if not isinstance(stats, dict) or not stats:
            logger.debug("[日报] %s 账户体检汇总结果为空，跳过该行", day)
            return ""
        for key in ("executable_now", "executable_affordability_only",
                    "zero_affordable_days"):
            if key not in stats:
                logger.debug("[日报] %s 账户体检字段缺失（%s），跳过该行", day, key)
                return ""

        executable = int(stats["executable_now"])
        affordable_only = int(stats["executable_affordability_only"])
        return (f"体检：近{window}天 可执行{executable}天"
                f"（只看买得起{affordable_only}天）"
                f"｜持仓{len(holdings)}只｜现金{round(cash)}元"
                f"{_stale_code_suffix()}")
    except Exception as exc:          # noqa: BLE001 - 日报绝不因体检而挂
        logger.debug("[日报] %s 账户体检降级，跳过该行: %s: %s",
                     day, type(exc).__name__, exc)
        return ""


# ── 日报：影子对比（不空仓的等价被动篮子同期收益） ──────────────────────────
#
# 生产已连续空仓 58 个交易日，日报正文每天都长成「今天筛了 N 只、可执行 0 天」——
# 「一直空仓」和「一直在做」在文本上一模一样，于是「这套机器值不值得维护」永远
# 只能靠感觉回答。影子对比把「如果当时按等价被动篮子持仓」的同期收益并排写进
# 日报，这个比较每天可见。
#
# 计算本身在 ``backend.scripts.shadow_benchmark``（由并行的另一个模块维护），
# 本模块只负责「取一行文本 + 落盘缓存」。因此那个模块**只在函数体内惰性
# import**：它会读行情数据，日报任务不该为一行文本多背一个启动依赖，也避免与
# scripts 层形成循环 import；模块还没落地时，这里只是安静地少一行。

#: 影子对比行的缓存文件（相对仓库根目录）。6 小时内复用，避免同一天两次日报
#: 各算一遍 60 天回放。测试里 monkeypatch 这个常量到临时目录。
SHADOW_CACHE_PATH = "data/shadow_report.json"
# 影子行的输出格式版本：多窗口（20 日 + 60 日）是第 2 版。写缓存时带上，
# 读到版本不符就当未命中重算 —— 否则改了格式后旧文本还会继续被展示 6 小时。
# 老缓存（没有 version 键）仍然命中：升级那一刻不该让日报突然空一行。
SHADOW_CACHE_VERSION = 2


def _shadow_cache_read(cache_hours: float) -> str:
    """读影子对比缓存；缺失 / 过期 / 损坏 / ``line`` 为空一律返回 ``""``（未命中）。

    Args:
        cache_hours: 缓存有效期（小时）。``<= 0`` 表示永不命中。

    Returns:
        缓存里的那一行文本；未命中时为空串。
    """
    if cache_hours <= 0:
        return ""
    path = SHADOW_CACHE_PATH
    try:
        mtime = os.path.getmtime(path)
        age_hours = (datetime.now(timezone.utc)
                     - datetime.fromtimestamp(mtime, timezone.utc)
                     ).total_seconds() / 3600.0
        if max(0.0, age_hours) > cache_hours:
            logger.debug("[日报] 影子对比缓存已过期（%.1f 小时 > %.1f 小时），重算",
                         age_hours, cache_hours)
            return ""
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
    except FileNotFoundError:
        return ""
    except Exception as exc:          # noqa: BLE001 - 缓存坏了只当未命中
        logger.debug("[日报] 影子对比缓存不可读，按未命中处理: %s: %s",
                     type(exc).__name__, exc)
        return ""
    line = payload.get("line") if isinstance(payload, dict) else None
    if not isinstance(line, str) or not line.strip():
        logger.debug("[日报] 影子对比缓存里没有有效 line，按未命中处理")
        return ""
    version = payload.get("version")
    if version is not None and version != SHADOW_CACHE_VERSION:
        logger.debug("[日报] 影子对比缓存格式版本 %s 与当前 %s 不符，重算",
                     version, SHADOW_CACHE_VERSION)
        return ""
    return line


def _shadow_cache_write(line: str) -> None:
    """把影子对比行写入 :data:`SHADOW_CACHE_PATH`；失败只记 debug。"""
    path = SHADOW_CACHE_PATH
    payload = {"line": line,
               "version": SHADOW_CACHE_VERSION,
               "saved_at": datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")}
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
            fh.write("\n")
    except Exception as exc:          # noqa: BLE001 - 缓存写不进去不影响日报
        logger.debug("[日报] 影子对比缓存写入失败（不影响日报）: %s: %s",
                     type(exc).__name__, exc)


def _shadow_source_line(days: int) -> str:
    """惰性 import ``backend.scripts.shadow_benchmark`` 并取一行文本。

    入口按 ``shadow_lines()``（多窗口：20 日 + 60 日）→ ``shadow_line(days=...)``
    → ``build_line(days=...)`` 的顺序探测；多窗口那版返回空串时才退回单窗口，
    保证老模块仍可用。都没有、import 失败、调用抛异常、返回非字符串或空白串，
    一律返回 ``""``。
    """
    try:
        from backend.scripts import shadow_benchmark as sb
    except Exception as exc:          # noqa: BLE001 - 模块缺席只是少一行
        logger.debug("[日报] 影子对比模块不可用，跳过该行: %s: %s",
                     type(exc).__name__, exc)
        return ""
    # 多窗口版优先：20 日与 60 日并列，避免窗口边缘（58 vs 60 交易日差 2.7pp）
    # 让日报数字忽大忽小。老版本模块只有 shadow_line(days=...) 时退回单窗口。
    multi = getattr(sb, "shadow_lines", None)
    if callable(multi):
        try:
            line = multi()
        except Exception as exc:      # noqa: BLE001 - 旁路一行，失败就当没有
            logger.debug("[日报] 多窗口影子对比失败，退回单窗口: %s: %s",
                         type(exc).__name__, exc)
            line = ""
        if isinstance(line, str) and line.strip():
            return line
    entry = getattr(sb, "shadow_line", None)
    if not callable(entry):
        entry = getattr(sb, "build_line", None)
    if not callable(entry):
        logger.debug("[日报] 影子对比模块既无 shadow_line 也无 build_line，跳过该行")
        return ""
    try:
        line = entry(days=days)
    except Exception as exc:          # noqa: BLE001 - 旁路一行，失败就当没有
        logger.debug("[日报] 影子对比取数失败，跳过该行: %s: %s",
                     type(exc).__name__, exc)
        return ""
    if not isinstance(line, str) or not line.strip():
        logger.debug("[日报] 影子对比返回空行，跳过该行")
        return ""
    return line


def _shadow_line_for_report(*, days: int = 60,
                            cache_hours: float = 6.0) -> str:
    """日报影子对比行：等价被动篮子的同期收益（只读旁路，绝不抛异常）。

    先看缓存：``SHADOW_CACHE_PATH`` 存在、``mtime`` 在 ``cache_hours`` 内、且
    里面的 ``line`` 是非空字符串，就直接返回它（**不重算**）。否则调
    :func:`_shadow_source_line` 拿一行；拿到非空就写缓存再返回，拿到空就直接
    返回 ``""`` 且不写缓存（避免把「今天算不出来」缓存成 6 小时的空白）。

    不做网络请求、不写库、不调 LLM；除缓存外没有任何 IO，也不改变日报的
    status/warnings。

    Args:
        days: 回看窗口（自然日），透传给 ``shadow_benchmark`` 的入口。
        cache_hours: 缓存有效期（小时）；``0`` 表示永不命中、每次都重算。

    Returns:
        一行影子对比文本；数组件缺失 / 取数为空 / 任何异常时为空串。
    """
    try:
        window = max(1, int(days))
    except (TypeError, ValueError):
        window = 60
    try:
        hours = float(cache_hours)
    except (TypeError, ValueError):
        hours = 6.0
    cached = _shadow_cache_read(hours)
    if cached:
        return cached
    line, reports = _shadow_fresh_line(window)
    if not line:
        return ""
    _shadow_cache_write(line)
    # 只在「今天真的算过一遍」时留痕：命中缓存的日子不重复算、也不重复写。
    _shadow_history_append(reports)
    return line


def _shadow_fresh_line(window: int) -> tuple[str, list | None]:
    """算一份新的影子文本，顺带把报告带出来供历史留痕。

    优先走 ``shadow_benchmark.shadow_reports()``（一次算完两个窗口，既渲染又留痕）；
    模块没有这个入口（老版本）就退回 :func:`_shadow_source_line`，此时报告为
    ``None``，历史留痕自然跳过。任何异常都返回 ``("", None)``。
    """
    try:
        from backend.scripts import shadow_benchmark as sb
    except Exception as exc:          # noqa: BLE001 - 模块缺席只是少一行
        logger.debug("[日报] 影子对比模块不可用，跳过该行: %s: %s",
                     type(exc).__name__, exc)
        return "", None
    gather = getattr(sb, "shadow_reports", None)
    if callable(gather):
        try:
            reports = gather()
        except Exception as exc:      # noqa: BLE001 - 旁路一行，失败就当没有
            logger.debug("[日报] 影子报告计算失败: %s: %s",
                         type(exc).__name__, exc)
            reports = None
        if isinstance(reports, list) and reports:
            render = getattr(sb, "format_multi_line", None)
            try:
                text = render(reports) if callable(render) else sb.shadow_lines()
            except Exception as exc:  # noqa: BLE001 - 渲染失败退回空行
                logger.debug("[日报] 影子多窗口渲染失败: %s: %s",
                             type(exc).__name__, exc)
                text = ""
            if isinstance(text, str) and text.strip():
                return text.strip(), reports
    return _shadow_source_line(window), None


def _equity_maturity_line(window: int = 60) -> str:
    """日报抬头句：净值序列已经记录了多少个交易日、离窗口够用还差几天。

    读者看到影子行里的 ``n/a（净值覆盖 20/60 天）`` 会问「还要等多久」，这行
    直接回答。行数就是「有记录的交易日个数」（``account_equity_history`` 每天
    一行，缺口由体检的缺口检测负责，不在这里重复判断）。

    拿不到库、行数为 0、任何异常 → 返回 ``""``（抬头退回原样，不显示半句话）。
    """
    try:
        span = max(1, int(window))
    except (TypeError, ValueError):
        span = 60
    try:
        from backend import mysql_db

        rows = mysql_db.get_daily_equity(400) or []
    except Exception as exc:          # noqa: BLE001 - 抬头一句，读不到就当没有
        logger.debug("[日报] 净值序列读取失败，抬头不显示成熟度: %s: %s",
                     type(exc).__name__, exc)
        return ""
    days = 0
    for row in rows:
        try:
            text = str(row.get("record_date") or "")[:10]
        except AttributeError:
            continue
        if len(text) == 10 and text[4] == "-":
            days += 1
    if days <= 0:
        return ""
    if days >= span:
        return f"净值已记录 {days} 个交易日（{span} 日窗口已满）"
    return f"净值已记录 {days} 个交易日（{span} 日窗口还差 {span - days} 天）"


SHADOW_HISTORY_PATH = "data/shadow_history.jsonl"
# 「离买入还差」的时间序列：一天一行，用来回答「缺口在收窄还是扩大」。
# 与影子历史分开两个文件：一个记录**能不能买**的距阈值距离，一个记录**买了会怎样**。
GAP_HISTORY_PATH = "data/regime_gap_history.jsonl"


def _today_regime() -> dict:
    """当前大盘档位（拿不到就给空 dict，绝不抛）。"""
    try:
        from backend.engine import market_regime

        data = market_regime.get_regime()
        return data if isinstance(data, dict) else {}
    except Exception as exc:          # noqa: BLE001 - 档位拿不到只是少一行留痕
        logger.debug("[日报] 读取大盘档位失败: %s: %s", type(exc).__name__, exc)
        return {}


def _gap_history_append(regime=None) -> int:
    """把今天的「离买入还差」追加到 :data:`GAP_HISTORY_PATH`，返回新写入条数。

    动机：日报里那一行是**快照**，明天就被覆盖。没有序列就回答不了「缺口在
    收窄还是在扩大」「防御档一般持续几天」，也就没资格谈「提前一天知道有没有
    价值」。留痕与正文完全解耦：失败静默、成功也不往日报里加任何字符。

    `regime` 为 None 时自己去取（同一份 dict 能复用就不要读两次，行情源冷启动
    一次要几秒）。
    """
    try:
        from backend.engine import regime_gap_history as history

        build = getattr(history, "gap_record", None)
        append = getattr(history, "append_history", None)
        if not callable(build) or not callable(append):
            return 0
        target = _today_regime() if regime is None else regime
        if not isinstance(target, dict) or not target:
            return 0
        record = build(target)
        if not isinstance(record, dict) or not record:
            return 0
        return int(append(GAP_HISTORY_PATH, [record]) or 0)
    except Exception as exc:          # noqa: BLE001 - 留痕失败只是少一条历史
        logger.debug("[日报] 离买入留痕写入失败，跳过: %s: %s",
                     type(exc).__name__, exc)
        return 0


def _shadow_history_append(reports=None) -> int:
    """把影子读数追加到 :data:`SHADOW_HISTORY_PATH`，返回写入条数。

    留痕的动机：日报只有当天一行缓存，明天覆盖上来之后，没人说得清「60 日窗口
    是哪天开始有数字的」「超额在扩大还是缩小」。文件是 JSONL，一行一个窗口。

    失败静默（模块缺席、没有 ``history_records``/``append_history``、IO 异常），
    绝不影响日报；``reports`` 为 None 时自己去算（``shadow_reports``）。
    """
    try:
        from backend.scripts import shadow_benchmark as sb

        record = getattr(sb, "history_records", None)
        append = getattr(sb, "append_history", None)
        if not callable(record) or not callable(append):
            return 0
        items = reports
        if items is None:
            gather = getattr(sb, "shadow_reports", None)
            if not callable(gather):
                return 0
            items = gather()
        records = record(items)
        if not records:
            return 0
        return int(append(SHADOW_HISTORY_PATH, records) or 0)
    except Exception as exc:          # noqa: BLE001 - 留痕失败只是少一条历史
        logger.debug("[日报] 影子历史写入失败，跳过: %s: %s",
                     type(exc).__name__, exc)
        return 0


def _no_trade_line_for_report(day: str, *, days: int = 7) -> str:
    """日报「为什么没买」一行：空仓时把拦截原因压成一句话。

    形状（由 :func:`backend.scripts.audit_production.no_trade_reason` 决定）::

        为什么没买：防御档拦截 15 只候选（其中买得起 0 只）

    与 :func:`_audit_line_for_report` 同一个取数口径（``load_screening_docs`` +
    ``summarize_screening``），但**不读账户**：判定只需要候选与档位。
    只读、绝不抛异常，取不到数或「今天其实买得动」时返回 ``""``。
    """
    try:
        from backend.scripts.audit_production import (
            load_account_state, load_screening_docs, no_trade_reason, slot_budget,
            summarize_screening)

        window = max(1, int(days))
        docs = load_screening_docs(days=window)
        account, holdings = load_account_state()
        account = account if isinstance(account, dict) else {}
        holdings = list(holdings) if isinstance(holdings, (list, tuple, set)) else []
        cash = _audit_num(account.get("available_cash")) or 0.0
        market_value = _audit_num(account.get("total_current_value"))
        if market_value is None:
            market_value = _audit_num(account.get("market_value"))
        if market_value is None or market_value <= 0:
            market_value = _audit_holdings_value(holdings)
        # 预算必须与体检行同源（现金 + 持仓市值）× 单标的上限：
        # 预算传 0 会让「买得起」恒为 0，把「防御档拦了 15 只里买得起 2 只」
        # 说成「买得起 0 只」——这行字就是错的。
        stats = summarize_screening(
            docs or [], budget=slot_budget(cash + (market_value or 0.0)))
        if not isinstance(stats, dict) or not stats:
            logger.debug("[日报] %s 无可执行原因：筛选汇总为空，跳过该行", day)
            return ""
        line = no_trade_reason({"screening": stats})
        return str(line or "")
    except Exception as exc:          # noqa: BLE001 - 日报绝不因这一行而挂
        logger.debug("[日报] %s 无可执行原因降级，跳过该行: %s: %s",
                     day, type(exc).__name__, exc)
        return ""


def _resume_line_for_report(*, regime=None, days: int = 0) -> str:
    """日报「离买入还差」一行：防御档时把还差多少写清楚。

    文案由 :func:`backend.engine.regime_gap.resume_conditions` 决定::

        离买入还差：均线 +1.87%、回撤 +6.97%

    ``regime`` 不传时惰性调 ``market_regime.get_regime()``；``regime_gap`` 是与
    日报并行开发的旁路模块，尚未落地时这里必须当作「没有这一行」：import 失败、
    调用入口缺失、调用抛异常、返回非 dict、``line`` 非字符串或纯空白，一律返回
    ``""`` 且只留一条 debug 日志 —— 日报不能因为一句话而挂，模块不在时正文必须
    与今天逐字节相同。

    ``days`` 只为与其它 ``_*_for_report`` 的签名保持一致（有的按窗口取数）；
    本行不使用它：「离买入还差」是此刻的事，与回看窗口无关。
    """
    try:
        if regime is None:
            from backend.engine import market_regime

            regime = market_regime.get_regime()
    except Exception as exc:          # noqa: BLE001 - 日报旁路，失败就当没有
        logger.debug("[日报] 市场档位取不到，跳过「离买入还差」: %s: %s",
                     type(exc).__name__, exc)
        return ""

    try:
        from backend.engine import regime_gap

        result = regime_gap.resume_conditions(regime)
    except Exception as exc:          # noqa: BLE001 - 模块未落地/入口缺失/调用失败
        logger.debug("[日报] 「离买入还差」不可用，跳过该行: %s: %s",
                     type(exc).__name__, exc)
        return ""

    if not isinstance(result, dict):
        return ""
    line = result.get("line")
    return line.strip() if isinstance(line, str) else ""


STREAK_WINDOW_DAYS = 900


def _regime_days(limit: int = STREAK_WINDOW_DAYS) -> list[dict]:
    """把指数日线变成「逐日档位」列表，供 :func:`_streak_line_for_report` 用。

    为什么不用留痕文件 ``data/regime_gap_history.jsonl``：它从 2026-11-18 才开始
    写，现在只有两行，读它只能说「已关 1 天」，而人真正想知道的是「这次关得比
    历史上任何一次都久吗」——那需要历史。``market_regime.regime_as_of()`` 只读
    库存、不联网、不写库，与线上判定共用同一段阈值代码（第 24 轮就是为回测做的），
    正是这里要的口径。

    成本：进程内第一次 ~0.6 秒（指数序列只读一次），之后每 ~0.5 毫秒/天；900 天
    约 1~2 秒，而日报每天只跑一次。取不到数（库存空、列名不对、调用抛异常）一律
    返回 ``[]``，调用方据此不显示这一行 —— 日报不能为一行统计而挂。

    ``limit`` 只保留最近若干交易日：900 ≈ 3.5 年，够覆盖 2023 年以来的样本；
    传 0 或负数表示不截断（测试用）。
    """
    try:
        from backend.engine import bar_store, market_regime

        key = getattr(market_regime, "BAR_KEY", "IDX000300")
        frame = bar_store.load_bars(key)
        if frame is None or getattr(frame, "empty", True):
            return []
        raw = frame["date"].tolist()
    except Exception as exc:          # noqa: BLE001 - 旁路统计，失败就当没有
        logger.debug("[日报] 档位日历取数失败，跳过闸门行: %s: %s",
                     type(exc).__name__, exc)
        return []

    days = sorted({str(item)[:10] for item in raw if str(item)[:4].isdigit()})
    if limit and limit > 0:
        days = days[-limit:]

    rows: list[dict] = []
    try:
        for day in days:
            data = market_regime.regime_as_of(day)
            if isinstance(data, dict) and data.get("regime"):
                rows.append({"day": day,
                             "regime": str(data["regime"]),
                             "allow_buy": bool(data.get("allow_buy"))})
    except Exception as exc:          # noqa: BLE001 - 同上
        logger.debug("[日报] 档位日历逐日判定失败，跳过闸门行: %s: %s",
                     type(exc).__name__, exc)
        return []
    return rows


def _streak_line_for_report(*, rows=None) -> str:
    """日报「闸门」一行：这次关了多少天、历史上最长多少天。

    文案由 :func:`backend.engine.regime_streak.format_line` 决定::

        闸门：已关 52 天（历史最长防御 52 天）

    为什么日报需要它：2023 年以来 41% 的交易日都是防御档（第 10 轮 analyze 量的
    930 天里 385 天），空仓是常态；没有这句话，读者每天看到「没有可执行买点」都
    会怀疑系统坏了。有了它，读者一眼能判断「这次是不是异常」。

    ``rows`` 不传时调 :func:`_regime_days`；``regime_streak`` 尚未落地 / import
    失败 / 返回非 dict / 文案非字符串或空白，一律返回 ``""`` —— 与其它旁路一样，
    正文在不显示这一行时必须与改动前逐字节相同。
    """
    try:
        from backend.engine import regime_streak
    except Exception as exc:          # noqa: BLE001 - 模块未落地，跳过该行
        logger.debug("[日报] 闸门统计不可用，跳过该行: %s: %s",
                     type(exc).__name__, exc)
        return ""

    try:
        data = rows if rows is not None else _regime_days()
        if not data:
            return ""
        summary = regime_streak.summarize(data)
        line = regime_streak.format_line(summary)
    except Exception as exc:          # noqa: BLE001 - 同上
        logger.debug("[日报] 闸门统计失败，跳过该行: %s: %s",
                     type(exc).__name__, exc)
        return ""
    return line.strip() if isinstance(line, str) else ""


def _track_line_for_report() -> str:
    """日报「推荐留痕」一行：我的推荐清单最近赚没赚（只读旁路，绝不抛异常）。

    台账 ``data/recommendation_track.jsonl`` 每天 07:50 追加、周六 09:10 重建；
    这一行只是把 :func:`backend.scripts.audit_production.load_track_state` 的
    汇总交给同模块的 :func:`backend.scripts.audit_production.track_line` 渲染，
    不在日报里另算一份数字 —— 周报、体检 CLI 与日报因此读的是同一份视图。

    台账不存在 / 读不到（``load_track_state`` 返回 ``None``）、模块缺席、返回
    非 dict、渲染抛异常，一律返回 ``""``：与其它旁路一样，正文在不显示这一行
    时必须与改动前逐字节相同。不做网络请求、不写库，也不改变日报的
    status/warnings。
    """
    try:
        from backend.scripts.audit_production import load_track_state, track_line

        state = load_track_state()
        if not isinstance(state, dict):
            return ""
        line = track_line({"track": state})
        return line if isinstance(line, str) else ""
    except Exception as exc:          # noqa: BLE001 - 旁路一行，失败就当没有
        logger.warning("[日报] 推荐留痕行取数失败，跳过该行: %s: %s",
                       type(exc).__name__, exc)
        return ""


def _result_line_for_report(day: str = "") -> str:
    """日报「今日结论」一行：今天买了几只、卖了几只、哪几只（只读旁路，绝不抛异常）。

    读的是同一张信号台账（SQLite ``signals``），渲染交给
    :func:`backend.engine.result_line.format_line`，``quiet_when_idle=True``：
    买卖都是 0 的日子返回空串 —— 那种日子「为什么没买」那一段已经在解释原因，
    再挂一行「买入 0｜卖出 0｜持有 15」只是噪声。

    ``day`` 为空时按 ``_today()`` 取；查询失败、模块缺席、返回非 str，一律 ``""``，
    保证正文在不显示这一行时与改动前逐字节相同。
    """
    try:
        from backend import storage
        from backend.engine import result_line

        target = str(day or datetime.now(SHANGHAI).date().isoformat())[:10]
        rows = storage.list_signals(limit=_EXEC_SIGNAL_SCAN_LIMIT) or []
        line = result_line.format_line(rows, day=target, quiet_when_idle=True)
        return line if isinstance(line, str) else ""
    except Exception as exc:          # noqa: BLE001 - 旁路一行，失败就当没有
        logger.warning("[日报] 今日结论行取数失败，跳过该行: %s: %s",
                       type(exc).__name__, exc)
        return ""


#: 日报「信号漏斗」的取数上限：signals 表按 id 倒序取最近 N 条再按日期过滤。
#: 一天的台账是「每个候选一条」（同一代码在不同批次各算一条），几百条量级；
#: 2000 足够覆盖当日全部分批，又不至于把历史整表拉进内存。
_FUNNEL_SIGNAL_SCAN_LIMIT = 2000

#: 被拒买入按 ``reject_reason`` 归类：元组顺序即并列时的优先级（先命中先算）。
#: 文案来源见 ``backend/engine/risk.py``：「大盘防御：…」「单日亏损超限…」
#: 「置信度 0.55 低于买入阈值 0.60」「可用资金 ¥… 不足一手」。
#: 最后一项「其它」没有关键词，是归不进前四类时的兜底，优先级也最低。
_FUNNEL_REJECT_LABELS = (
    ("大盘防御", ("大盘防御",)),
    ("单日亏损超限", ("亏损超限",)),
    ("置信度不足", ("置信度",)),
    ("资金不足", ("现金", "资金")),
    ("其它", ()),
)


def _funnel_reject_label(reason: object) -> str:
    """被拒理由 → 固定标签；空理由返回 ``""``（不参与归类，也不占「其它」）。"""
    text = str(reason or "").strip()
    if not text:
        return ""
    for label, keys in _FUNNEL_REJECT_LABELS:
        if any(key in text for key in keys):
            return label
    return "其它"


def _funnel_line_for_report(day: str = "") -> str:
    """日报「信号漏斗」一行：候选 → 买入 → 风控通过（+ 被拒最多的一类原因）。

    读的是同一张信号台账（SQLite ``signals``），口径与正文其余段落一致：

    * ``candidates`` = 当日台账行数。台账本来就是「一条决策一行」，同一代码在
      不同批次/轮次会各记一条，这里**不去重** —— 这样「候选 15 → 买入 4」能与
      台账逐行对上，读者不会怀疑数字被合并过。
    * ``buys`` = ``action == "买入"`` 的行数；``passed`` = 其中 ``passed_risk``
      为真的行数（风控放行，不代表成交）；``rejected = buys - passed``。
    * 被拒的买入按 ``reject_reason`` 归类，取条数最多的一类；并列时按
      ``_FUNNEL_REJECT_LABELS`` 的固定顺序取靠前者，保证同一天多次渲染一致。
      全部理由为空时只报通过数，不硬塞「其它 0」。

    ``day`` 为空时用北京时间的今天；当日无信号、取数异常、模块缺席一律 ``""``
    （只记 ``logger.debug``），保证「不显示这一行」时正文与改动前逐字节相同。
    行宽由上限 2000 条/四个数字与 5 字标签约束在 ~70 列内，不会顶破 100 列。
    """
    try:
        from backend import storage

        target = str(day or datetime.now(SHANGHAI).date().isoformat())[:10]
        rows = storage.list_signals(limit=_FUNNEL_SIGNAL_SCAN_LIMIT) or []
        today_rows = [row for row in rows
                      if str(row.get("created_at") or "")[:10] == target]
        if not today_rows:
            return ""
        buys = [row for row in today_rows if row.get("action") == "买入"]
        rejected_rows = [row for row in buys if not bool(row.get("passed_risk"))]
        passed = len(buys) - len(rejected_rows)
        line = (f"漏斗：候选 {len(today_rows)} → 买入 {len(buys)} → "
                f"风控通过 {passed}/{len(buys)}")
        if rejected_rows:
            counts: dict[str, int] = {}
            for row in rejected_rows:
                label = _funnel_reject_label(row.get("reject_reason"))
                if label:
                    counts[label] = counts.get(label, 0) + 1
            top_label, top_count = "", 0
            for label, _keys in _FUNNEL_REJECT_LABELS:
                if counts.get(label, 0) > top_count:
                    top_label, top_count = label, counts[label]
            if top_label:
                line += f"（{top_label} {top_count}）"
        return line
    except Exception as exc:          # noqa: BLE001 - 旁路一行，失败就当没有
        logger.debug("[日报] 信号漏斗行取数失败，跳过该行: %s: %s",
                     type(exc).__name__, exc)
        return ""


def _daily_report_text(date: str, trading_day: bool, jobs: dict,
                       missing, failed, news_text: str,
                       budget_text: str = "",
                       exec_stats: dict | None = None,
                       result_text: str = "",
                       funnel_text: str = "",
                       no_trade_line: str = "",
                       resume_line: str = "",
                       streak_line: str = "",
                       track_line: str = "",
                       audit_line: str = "",
                       shadow_line: str = "",
                       maturity_line: str = "") -> str:
    """拼日报正文（纯函数）：任务概况 + 缺失/失败 + 新闻研判质量 + 深度分析预算
    + 账户体检 + 影子对比 + 执行层统计。

    正文落到 ``summary["report_text"]``，是任务中心展开运行记录时人会读的那段
    字符串；同一份数字仍分别挂在 ``summary`` 的 ``missing`` / ``failed`` /
    ``data_quality`` 上，正文只负责把它们排成人话。

    ``exec_stats`` 走可选参数而不是在这里查库：拿不到（默认 None）、空字典或
    统计全 0 时，输出与没有这个参数时**逐字节相同**。

    ``audit_line`` 同理：为空时输出与改动前逐字节相同；非空时插在预算行之后、
    执行层统计行之前（顺序：新闻 → 预算 → 体检 → 执行层）。

    ``shadow_line`` 也走可选参数：为空时输出与改动前逐字节相同；非空时插在
    体检行之后、执行层统计行之前（顺序：新闻 → 预算 → 体检 → 影子 → 执行层）。
    它是「如果当时按等价被动篮子持仓」的同期收益，与体检行并排看才有意义。

    ``maturity_line`` 为空时同样逐字节不变；非空时紧跟标题行（第一行）之后，
    用来回答「净值还要记多久才够 60 日窗口」。

    ``no_trade_line`` 为空时逐字节不变；非空时紧跟体检行之后（顺序：新闻 →
    预算 → 体检 → 为什么没买 → 影子 → 执行层）：空仓时读者第一个想问的是
    「为什么没买」，它比影子对比更靠前。

    ``result_text`` 走同一套约定：为空时逐字节不变；非空时插在「为什么没买」
    之前 —— 先告诉读者「今天买了几只、卖了几只」，再解释没买的原因。

    ``funnel_text`` 同样为空时逐字节不变；非空时**紧跟在「今日结论」之后**、
    「为什么没买」之前：先给结论（今天买了几只），再给漏斗（候选多少、买入
    多少被风控拦下、拦在哪个理由），最后才是「为什么没买」那段长解释。

    ``resume_line`` 为空时同样逐字节不变；非空时紧跟「为什么没买」之后、
    影子行之前（顺序：新闻 → 预算 → 体检 → 为什么没买 → 离买入还差 → 影子 →
    执行层）：它回答的是「为什么没买」之后紧接着的「那还差多少」。

    ``streak_line`` 为空时逐字节不变；非空时紧跟「离买入还差」之后、影子行之前
    （顺序：…… → 离买入还差 → 闸门 → 影子 → 执行层）：「还差多少」回答的是
    「今天」，闸门回答的是「这次关了多久、历史上算不算久」。

    ``track_line`` 为空时同样逐字节不变；非空时紧跟「闸门」之后、影子行之前
    （顺序：…… → 闸门 → 推荐留痕 → 影子 → 执行层）：它回答「我的推荐清单
    最近赚没赚」，与影子行并排看才知道推荐本身和等价被动篮子谁更好。
    """
    jobs = jobs if isinstance(jobs, dict) else {}
    failed = [str(j) for j in (failed or ())]
    missing = [str(j) for j in (missing or ())]
    lines = [f"{date} 日报（{'交易日' if trading_day else '非交易日'}）"]
    if maturity_line:
        lines.append(str(maturity_line))

    facts = [f"已运行任务 {len(jobs)} 个"]
    if failed:
        facts.append(f"失败 {len(failed)} 个（{'、'.join(failed)}）")
    if missing:
        facts.append(f"缺失阶段 {len(missing)} 个（{'、'.join(missing)}）")
    else:
        facts.append("无缺失阶段")
    lines.append("；".join(facts))

    if news_text:
        lines.append(str(news_text))
    if budget_text:
        lines.append(str(budget_text))
    if audit_line:
        lines.append(str(audit_line))
    if result_text:
        lines.append(str(result_text))
    if funnel_text:
        lines.append(str(funnel_text))
    if no_trade_line:
        lines.append(str(no_trade_line))
    if resume_line:
        lines.append(str(resume_line))
    if streak_line:
        lines.append(str(streak_line))
    if track_line:
        lines.append(str(track_line))
    if shadow_line:
        lines.append(str(shadow_line))
    if exec_stats:
        try:
            from backend.engine.exec_metrics import format_exec_line

            exec_line = format_exec_line(exec_stats)
        except Exception as exc:       # noqa: BLE001 - 旁路一行，失败就当没有
            logger.warning(
                "[日报] 执行层统计格式化失败，跳过该行: %s: %s",
                type(exc).__name__, exc)
            exec_line = ""
        if exec_line:
            lines.append(exec_line)
    return "\n".join(lines)


def _job_daily_report(ctx):
    """汇总当日各任务状态，明确列出缺失阶段（§7.1）。

    两个曾经把日报变成「每天一条 partial」的口径问题：

    1. 非交易日（周末/节假日）盘前盘后任务本来就不排期，却把它们全记成
       missing → 周末连续 partial，人就会开始忽略日报。现在非交易日直接
       skipped，并写明原因。
    2. 只要求「此刻本该跑完」的阶段（按 DEFAULT_SCHEDULE + 30 分钟宽限），
       手动在盘后阶段之前触发时不再误报缺失。

    另外日报不汇总自己：它自己的运行记录此刻必然还是 running，
    出现在 jobs 里只会让人以为卡住了。
    """
    from backend import scheduler_store as st

    now = datetime.now(SHANGHAI)
    today_d = now.date()
    today = today_d.strftime("%Y-%m-%d")
    trusted = _calendar_trusted()
    try:
        trading_day = _safe_is_trading_day(today_d)
    except Exception:
        trading_day = True

    runs = st.list_runs(limit=200)
    today_runs = [r for r in runs
                  if (r.get("started_at") or "").startswith(today)
                  or (r.get("created_at") or "").startswith(today)]
    metrics = {"runs_today": len(today_runs)}

    if trusted and not trading_day:
        return JobResult(
            status="skipped",
            summary={"date": today, "trading_day": False, "calendar_trusted": trusted,
                     "reason": "非交易日（周末/休市），盘前盘后阶段不排期，不生成日报"},
            warnings=[],
            metrics=metrics,
        )

    by_job: dict[str, dict] = {}
    for r in today_runs:
        jid = r["job_id"]
        if jid == "daily_report":      # 不汇总自己
            continue
        prev = by_job.get(jid)
        if prev is None or (r.get("started_at") or "") > (prev.get("started_at") or ""):
            by_job[jid] = r

    expected = ["pre_market_sim", "pre_market_real", "close_price_sync",
                "post_market_core", "post_market_data", "signal_review"]
    due = [j for j in expected if _stage_due(j, now)]
    missing = [j for j in due if j not in by_job]
    failed = [j for j, r in by_job.items() if r["status"] == "failed"]

    warnings = []
    if missing:
        warnings.append("当日缺失阶段: " + ",".join(missing))
    if failed:
        warnings.append("当日失败任务: " + ",".join(failed))

    quality, quality_warnings = _data_quality_from_run(by_job.get("post_market_data"))
    warnings.extend(quality_warnings)

    # 新闻研判质量（近 7 天）：跨天看「整批解析失败 → 当作无舆情」。取不到数
    # 只降级成一句「近 7 天没有选股记录」，不改变日报状态、不进 warnings ——
    # 它描述的是选股质量，不是今天哪个阶段没跑（后者才是 partial 的依据）。
    news_section, news_text = _news_quality_for_report()
    if news_section is not None:
        quality["news_quality"] = news_section

    # 深度分析预算（今日）：单次约 11 万 token / 350s，闸门已经在盘前生效，
    # 但「花了多少」此前只有接口看得见。日报加一行，成本才是可见的。取不到
    # 账只写「暂时不可读」（_deep_budget_for_report 内部已记 warning），
    # 不进 warnings、不改变 status —— 预算不是「今天哪个阶段没跑」。
    budget = _deep_budget_for_report()
    if budget.get("unavailable"):
        quality["deep_budget"] = {"unavailable": True}
    else:
        quality["deep_budget"] = budget
    budget_text = format_deep_budget(budget)

    # 执行层统计（今日）：决策多少条、成交多少笔、有多少名额是被「买不起一手」
    # 吃掉的。取不到数只少一行文本，不进 warnings、不改变 status —— 与预算
    # 同一口径：它描述的不是「今天哪个阶段没跑」。
    exec_stats = _exec_stats_for_report(today)

    # 任务中心展开一条运行记录时读的是 summary.stages（daily_report 原本没有
    # stages，于是「日线缺 2 只」「指标覆盖 12/62」这些缺口在界面上完全不可见）。
    # 把数据质量翻译成两个阶段视图，status/error 就是界面上那两列。
    stages: dict[str, dict] = {}
    bars_q = quality.get("bars")
    if bars_q:
        bars_bad = bool(bars_q.get("failed")) or bool(bars_q.get("stalled"))
        stages["bar_warmup"] = {
            "status": "failed" if bars_q.get("failed") else (
                "partial" if bars_q.get("stalled") else "succeeded"),
            "detail": bars_q,
            "error": (f"failed={bars_q.get('failed')} stalled={bars_q.get('stalled')}"
                      if bars_bad else None),
        }
    metrics_q = quality.get("metrics")
    if metrics_q:
        cov = metrics_q.get("coverage") or {}
        short = {k: v for k, v in cov.items()
                 if isinstance(v, dict) and (v.get("stored") or 0) < (v.get("expected") or 0)}
        stages["metrics"] = {
            "status": "failed" if short else "succeeded",
            "detail": metrics_q,
            "error": (f"覆盖不足 {short}" if short else None),
        }

    status = "succeeded"
    if failed or missing:
        status = "partial"
    elif quality.get("bars", {}).get("failed") or any("覆盖" in w for w in quality_warnings):
        # 数据缺口也是 partial：日线/指标没到齐，选股与复盘用的就是旧数
        status = "partial"

    # 档位只取一次：日报的「离买入还差」与留痕用的是同一份快照，否则两处可能
    # 在行情源刚刷新时显出不一致的数字。
    regime_now = _today_regime()
    resume_line = _resume_line_for_report(regime=regime_now or None)
    _gap_history_append(regime_now)

    report_text = _daily_report_text(today, trading_day, by_job,
                                     missing, failed, news_text,
                                     budget_text, exec_stats,
                                     audit_line=_audit_line_for_report(today),
                                     shadow_line=_shadow_line_for_report(),
                                     maturity_line=_equity_maturity_line(),
                                     result_text=_result_line_for_report(today),
                                     funnel_text=_funnel_line_for_report(today),
                                     no_trade_line=_no_trade_line_for_report(today),
                                     resume_line=resume_line,
                                     streak_line=_streak_line_for_report(),
                                     track_line=_track_line_for_report())

    return JobResult(
        status=status,
        summary={"date": today,
                 "trading_day": trading_day,
                 "calendar_trusted": trusted,
                 "jobs": {j: r["status"] for j, r in by_job.items()},
                 "due_stages": due,
                 "missing": missing, "failed": failed,
                 "stages": stages,
                 "data_quality": quality,
                 "report_text": report_text},
        warnings=warnings,
        metrics=metrics,
    )


# ── 备份校验 ────────────────────────────────────────────────────────────────

def _job_backup_verify(ctx):
    """必须验证备份可读，而不只是创建了文件（§7.1）。

    2026-10 的教训：`BACKUP_TARGET` 一直没配，这个任务每天 02:00 记一条
    skipped；而真正的备份脚本（scripts/backup.sh）也从没进过 crontab ——
    一个月没有新备份，却没有任何告警。所以除了「文件存在且非空」，这里
    还要做三件事：

    1. 只认数据文件（.tar.gz / .archive / .sql / .db …）：备份目录里还有
       .sha256 边车、manifest、日志，按 mtime 取「最新文件」会取到边车，
       验证就变成验证一个几百字节的文本。
    2. 有 .sha256 边车就比对摘要 —— 能发现「文件还在但内容坏了」。
    3. 检查时效：最新备份超过 BACKUP_MAX_AGE_HOURS（默认 48h）说明备份
       已经停了，直接判失败（backup_failure 告警规则会把它变成 CRITICAL）。
    """
    import hashlib
    import os
    import re
    import time

    dry_run = ctx.get("dry_run")
    src = os.getenv("BACKUP_SOURCE", "/app/data")
    dst = os.getenv("BACKUP_TARGET", "")
    max_age_hours = float(os.getenv("BACKUP_MAX_AGE_HOURS", "48") or 48)
    data_exts = (".tar.gz", ".tgz", ".tar", ".gz", ".zip",
                 ".sql", ".archive", ".db", ".dump")

    stages = {}
    if not dst:
        # 「没配 = 跳过」正是这件事能藏一个月的原因：一个每天 skipped 的任务
        # 在台账里跟健康长一个样，没人会去看。没有备份目标等于没有备份，
        # 所以这里报 partial（非 critical，但会让 backup_failure 规则发告警），
        # 让配置漂移立刻变成看得见的红灯。
        stages["backup"] = {"status": "failed", "critical": False,
                            "detail": "未配置 BACKUP_TARGET：无法验证备份，等于没有备份"}
        return JobResult(status="partial", summary={"stages": stages},
                         warnings=["BACKUP_TARGET 未配置：备份验证无法进行"])

    if dry_run:
        return JobResult(status="succeeded",
                         summary={"stages": {"backup": {"status": "dry_run"}},
                                  "target": dst},
                         warnings=["dry_run：未实际备份"])

    def _do():
        if not os.path.isdir(src):
            raise FileNotFoundError(f"备份源不存在: {src}")
        if not os.path.isdir(dst):
            raise FileNotFoundError(f"备份目标不存在: {dst}")
        candidates = []
        for root, _dirs, files in os.walk(dst):
            for name in files:
                path = os.path.join(root, name)
                try:
                    stat = os.stat(path)
                except OSError:
                    continue
                if stat.st_size <= 0:
                    continue
                candidates.append((stat.st_mtime, stat.st_size, path))
        if not candidates:
            raise FileNotFoundError("备份目标中没有可验证的备份文件")

        data_files = [c for c in candidates if c[2].lower().endswith(data_exts)]
        _mtime, size, latest = max(data_files or candidates)

        digest = hashlib.sha256()
        with open(latest, "rb") as fh:
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        hexdigest = digest.hexdigest()

        digest_checked = False
        sidecar = latest + ".sha256"
        if os.path.isfile(sidecar):
            expected = ""
            with open(sidecar, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    parts = line.split()
                    if parts and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
                        expected = parts[0].lower()
                        break
            if expected:
                if hexdigest != expected:
                    raise ValueError(
                        f"备份摘要不匹配（文件可能已损坏）: {os.path.basename(latest)}")
                digest_checked = True

        age_hours = (time.time() - _mtime) / 3600.0
        if age_hours > max_age_hours:
            raise ValueError(
                f"最新备份是 {age_hours:.1f} 小时前（{os.path.basename(latest)}），"
                f"超过 {max_age_hours:.0f} 小时阈值 —— 备份可能已经停止运行")

        return {
            "verified_file": os.path.basename(latest),
            "bytes": size,
            "sha256": hexdigest,
            "digest_checked": digest_checked,
            "age_hours": round(age_hours, 1),
        }

    _stage(stages, "backup", _do, critical=False)
    warnings = []
    detail = stages["backup"].get("detail") or {}
    if stages["backup"].get("status") == "succeeded" and isinstance(detail, dict):
        if not detail.get("digest_checked"):
            warnings.append("最新备份没有 .sha256 边车，只验证了文件可读")
    return JobResult(status=_overall(stages), summary={"stages": stages},
                     warnings=warnings)


# ── 筹码月检（当月首个交易日）──────────────────────────────────────────────

def _job_chip_monthly_check(ctx):
    """月检必须在当月首个有效交易日执行，不能只在 1 日跑一次（§7.2）。

    注意：调度路径的日子门已经提到 `run_job` 的前置条件里（Job.
    requires_first_trading_day）。这里保留自检是为了手动/CLI 触发也走同一口径 ——
    但**调度路径绝不能再依赖这里返回 skipped**：任务体一返回就说明 occurrence
    已经落库，本月再也不会重试（2026-10 整整一个月没跑就是这么来的）。
    运维补跑（`ctx["catchup"]`，即显式指定 occurrence_key）允许在任何交易日执行，
    否则首个交易日跑失败后整月就没人能补。
    """
    from backend.jobs import is_first_trading_day_of_month
    from backend.scheduler import run_chip_monthly_check

    today = datetime.now(SHANGHAI).date()
    if (not ctx.get("dry_run") and not ctx.get("catchup")
            and not is_first_trading_day_of_month(today)):
        return JobResult(
            status="skipped",
            summary={"reason": "今天不是当月首个交易日", "date": str(today)},
            warnings=[],
        )

    stages = {}
    _stage(stages, "chip_ic", run_chip_monthly_check, critical=False,
           dry_run=ctx.get("dry_run"))
    return JobResult(status=_overall(stages),
                     summary={"stages": stages, "date": str(today)})


# ── 夜间回测（规格书 §9.3）─────────────────────────────────────────────────

def _default_universe() -> tuple:
    """标的池：**执行日前已经存在的快照**（§9.3）。

    必须是自选/持仓等「当下就存在」的来源，禁止拿今天筛出的股票回填过去。
    返回 (codes, source_label)。
    """
    codes: list[str] = []
    source = "unknown"
    try:
        from backend.config import get_watch_codes
        codes = [str(c) for c in (get_watch_codes() or [])]
        source = "watchlist"
    except Exception as e:
        logger.debug("读取自选池失败: %s", e)

    if not codes:
        try:
            from backend.mysql_db import get_holdings
            codes = [str(h.get("stock_code")) for h in (get_holdings() or [])
                     if h.get("stock_code")]
            source = "holdings"
        except Exception as e:
            logger.debug("读取持仓失败: %s", e)

    return tuple(dict.fromkeys(c for c in codes if c)), source


def _job_nightly_backtest(ctx):
    """夜间回测（§9.3）。

    只有前一已结算交易日的数据完整时才执行；资源不足或处于交易窗口则
    **跳过并记录原因**（§10.3），不算失败也不静默消失。
    """
    from backend.research import resources as res
    from backend.research import store as rstore
    from backend.research import strategy_version as sv
    from backend.research.backtest import (BacktestConfig, BacktestEngine,
                                           DataView, apply_quality_gates)

    dry_run = bool(ctx.get("dry_run"))
    stages: dict = {}

    if not _truthy_env("NIGHTLY_BACKTEST_ENABLED", True):
        return JobResult(status="skipped",
                         summary={"reason": "NIGHTLY_BACKTEST_ENABLED=false"})

    if dry_run:
        stages["preconditions"] = {"status": "dry_run", "critical": True}
        stages["backtest"] = {"status": "dry_run", "critical": True}
        return JobResult(
            status="succeeded",
            summary={"stages": stages, "dry_run": True,
                     "note": "dry_run：未实际回测"},
            warnings=["dry_run：未实际回测"])

    # 资源与前置条件门（§10.3）
    gate = res.check_preconditions(
        store=None, is_trading_day_fn=_safe_is_trading_day)
    if not gate.ok:
        logger.info("夜间回测跳过：%s", "；".join(gate.reasons))
        return JobResult(
            status="skipped",
            summary={"reason": "资源或前置条件不满足", "reasons": gate.reasons,
                     "details": gate.details},
            warnings=gate.reasons)

    if not res.research_lock_available():
        return JobResult(status="skipped",
                         summary={"reason": "未能获取全局研究锁"})
    entered = True
    try:
        stages["preconditions"] = {"status": "succeeded", "critical": True,
                                   "detail": gate.to_dict()}

        cfg = _build_backtest_config(ctx)
        snapshot = sv.compute_version()
        rstore.save_strategy_version(snapshot)
        version = snapshot["version_id"]

        codes = cfg.universe
        if not codes:
            stages["backtest"] = {"status": "skipped", "critical": True,
                                  "detail": "标的池为空"}
            return JobResult(
                status="skipped",
                summary={"stages": stages, "reason": "标的池为空（无自选也无持仓）",
                         "strategy_version": version},
                warnings=["标的池为空：未执行回测"])

        uh = rstore.universe_hash_of(codes)

        # 幂等：同一 (版本, as_of, 池) 只跑一次（§9.1）
        try:
            backtest_id = rstore.start_backtest(version, cfg.as_of_date, uh)
        except rstore.DuplicateBacktest as e:
            stages["backtest"] = {"status": "skipped", "critical": True,
                                  "detail": f"已存在回测 {e.backtest_id[:8]}"}
            return JobResult(
                status="skipped",
                summary={"stages": stages, "backtest_id": e.backtest_id,
                         "reason": "同一策略版本/日期/标的池已完成，幂等跳过",
                         "strategy_version": version})

        started = datetime.now(SHANGHAI).isoformat()
        try:
            # with 保证任务结束后释放线程池与数据引用（§10.1）
            data_view = DataView(_as_date(cfg.as_of_date))
            with BacktestEngine(cfg, data=data_view) as engine:
                result = engine.run()
            # 把 data 传进质量门：缺口率/复权口径/基准收益都需要原始行情，
            # 只看 summary 无法校验（§9.5）。
            result = apply_quality_gates(
                result, cfg, strategy_version_id=version,
                calendar_trusted=_calendar_trusted(), data=data_view)

            # 大结果写文件，SQLite 只存元数据与摘要（§9.1）
            report_path = None
            report_sha = None
            if result.get("summary") is not None or result.get("status") == "failed":
                try:
                    report = {
                        "backtest_id": backtest_id,
                        "strategy_version": version,
                        "as_of_date": cfg.as_of_date,
                        "config": {
                            "lookback_days": cfg.lookback_days,
                            "initial_cash": cfg.initial_cash,
                            "slippage_bp": cfg.slippage_bp,
                            "commission_rate": cfg.commission_rate,
                            "stamp_duty_rate": cfg.stamp_duty_rate,
                            "universe_source": cfg.universe_source,
                            "universe_size": len(codes),
                        },
                        "status": result["status"],
                        "summary": result.get("summary"),
                        "warnings": result.get("warnings") or [],
                        "reason": result.get("reason"),
                        "equity_curve": result.get("equity_curve") or [],
                        "trades": result.get("trades") or [],
                    }
                    path = rstore.backtest_report_path(backtest_id, cfg.as_of_date)
                    text = json.dumps(report, ensure_ascii=False, indent=2,
                                      default=str)
                    report_sha = rstore.atomic_write_text(path, text)
                    report_path = str(path)
                except Exception as e:
                    logger.warning("回测报告写出失败: %s", e)
                    result["status"] = "failed"
                    result["reason"] = f"报告写出失败: {type(e).__name__}"

            rstore.finish_backtest(
                backtest_id, result["status"], report_path=report_path,
                report_sha256=report_sha, summary=result.get("summary"),
                error_type=None if result["status"] != "failed" else "BacktestError",
                error_message=result.get("reason"))

            stages["backtest"] = {
                "status": result["status"], "critical": True,
                "detail": {"backtest_id": backtest_id,
                           "report": report_path,
                           "strategy_version": version},
            }
            if result.get("reason"):
                stages["backtest"]["error"] = str(result["reason"])[:300]

            return JobResult(
                status=_overall(stages),
                summary={"stages": stages, "backtest_id": backtest_id,
                         "strategy_version": version,
                         "as_of_date": cfg.as_of_date,
                         "metrics": result.get("summary")},
                warnings=result.get("warnings") or [],
                metrics={"trades": (result.get("summary") or {}).get("trade_count", 0)})
        except Exception as e:
            logger.exception("回测执行异常")
            rstore.finish_backtest(backtest_id, "failed",
                                   error_type=type(e).__name__,
                                   error_message=str(e))
            raise
    finally:
        if entered:
            res.release_research_lock()


def _build_backtest_config(ctx):
    """从环境与自选池构造回测配置。初始资金只用于模拟（§9.3）。"""
    from backend.research.backtest import DEFAULT_SLIPPAGE_BP, BacktestConfig

    today = datetime.now(SHANGHAI).date()
    as_of = ctx.get("date") or _last_settled_date() or today.isoformat()
    codes, source = _default_universe()

    try:
        cfg = get_config()
        matching = cfg.get("matching") or {}
        commission = float(matching.get("commission_rate", 0.00025))
        stamp = float(matching.get("stamp_duty_rate", 0.0005))
    except Exception:
        commission, stamp = 0.00025, 0.0005

    # 基准标的（§9.5 要求给出基准与超额收益）。
    # 旧实现从不设置这个字段，`BacktestConfig.benchmark` 声明后一直是 None，
    # 于是 compute_benchmark 永远走"未配置"分支，报告里没有超额收益。
    # 默认用沪深300；K 线库里指数以 `IDX` 前缀存储（实测 IDX000300），
    # 因此允许用环境变量覆盖以适配不同数据源命名。
    benchmark = os.getenv("NIGHTLY_BACKTEST_BENCHMARK", "IDX000300").strip() or None

    return BacktestConfig(
        as_of_date=str(as_of),
        lookback_days=_env_int("NIGHTLY_BACKTEST_LOOKBACK_DAYS", 252),
        initial_cash=float(_env_int("NIGHTLY_BACKTEST_INITIAL_CASH", 1_000_000)),
        slippage_bp=_env_int("NIGHTLY_BACKTEST_SLIPPAGE_BP", DEFAULT_SLIPPAGE_BP),
        max_threads=_env_int("NIGHTLY_BACKTEST_MAX_THREADS", 8),
        timeout_seconds=_env_int("NIGHTLY_BACKTEST_TIMEOUT_SECONDS", 7200),
        universe=codes,
        universe_source=source,
        commission_rate=commission,
        stamp_duty_rate=stamp,
        benchmark=benchmark,
    )


def _last_settled_date() -> str | None:
    try:
        from backend.engine.trade_calendar import last_settled_trading_day
        return last_settled_trading_day()
    except Exception:
        return None


def _as_date(value):
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return datetime.now(SHANGHAI).date()


def _calendar_trusted() -> bool:
    try:
        from backend.jobs import calendar_trusted
        return calendar_trusted()
    except Exception:
        return False


def _safe_is_trading_day(day) -> bool:
    try:
        from backend.jobs import is_trading_day
        return bool(is_trading_day(day))
    except Exception:
        return True


def _truthy_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


# ── 周报（规格书 §9.6）─────────────────────────────────────────────────────

def _job_weekly_report(ctx):
    """每周报告。缺关键阶段必须 partial（§9.6）。"""
    from backend.research import weekly_report as wr

    dry_run = bool(ctx.get("dry_run"))
    if not _truthy_env("WEEKLY_REPORT_ENABLED", True):
        return JobResult(status="skipped",
                         summary={"reason": "WEEKLY_REPORT_ENABLED=false"})

    if dry_run:
        return JobResult(status="succeeded",
                         summary={"stages": {"report": {"status": "dry_run"}},
                                  "dry_run": True},
                         warnings=["dry_run：未生成报告"])

    stages: dict = {}
    try:
        info = wr.generate(ctx.get("week"))
    except Exception as e:
        logger.exception("周报生成失败")
        stages["report"] = {"status": "failed", "critical": True,
                            "error": f"{type(e).__name__}: {e}"[:300]}
        return JobResult(status="failed", summary={"stages": stages},
                         warnings=["周报生成失败"])

    payload = info["payload"]
    status = payload["status"]          # succeeded / partial
    stages["report"] = {"status": status, "critical": True,
                        "detail": {"iso_week": info["iso_week"],
                                   "json": info["json_path"],
                                   "md": info["md_path"]}}

    return JobResult(
        status=status,
        summary={"stages": stages, "iso_week": info["iso_week"],
                 "json_path": info["json_path"], "md_path": info["md_path"],
                 "missing_stages": payload["summary"]["missing_stages"],
                 "note": "未自动发送邮件（§9.6）"},
        warnings=payload.get("warnings") or [],
    )


# ── 保留清理（规格书 §10.1）───────────────────────────────────────────────

def _job_retention_maintenance(ctx):
    """报告与台账的保留清理。

    规格书 §10.1：「单个报告和日志不得无限增长」。
    `scheduler_events` 写入最频繁（盘中任务每次至少 2 条），
    必须定期清理，否则一年累积数十万行。
    """
    from backend import retention

    dry_run = bool(ctx.get("dry_run"))
    stages: dict = {}

    if dry_run:
        preview = retention.prune_all(dry_run=True)
        stages["retention"] = {"status": "dry_run", "critical": False,
                               "detail": {"reports_removed":
                                          preview["reports"]["removed"],
                                          "events_would_keep":
                                          preview["events"]["kept"],
                                          "runs_would_keep":
                                          preview["runs"]["kept"]}}
        return JobResult(status="succeeded",
                         summary={"stages": stages, "dry_run": True,
                                  "preview": preview},
                         warnings=["dry_run：未实际删除"])

    result = retention.prune_all()
    # 保留清理是纯维护任务，没有「非核心」之说：两个阶段任一失败，
    # 整体就是 failed —— 否则日志无限增长会被 partial 掩盖（§10.1）。
    stages["reports"] = {
        "status": "succeeded", "critical": True,
        "detail": {"removed": result["reports"]["removed"],
                   "freed_mb": round(result["reports"]["freed_bytes"] / 1024 / 1024, 2)},
    }
    if result["reports"].get("errors"):
        stages["reports"]["status"] = "failed"
        stages["reports"]["error"] = "; ".join(result["reports"]["errors"])[:300]

    stages["events"] = {
        "status": "succeeded", "critical": True,
        "detail": {"removed_by_age": result["events"]["removed_by_age"],
                   "removed_by_rows": result["events"]["removed_by_rows"],
                   "kept": result["events"]["kept"]},
    }
    if result["events"].get("error"):
        stages["events"]["status"] = "failed"
        stages["events"]["error"] = result["events"]["error"]

    stages["runs"] = {
        "status": "succeeded", "critical": True,
        "detail": {"removed_by_age": result["runs"]["removed_by_age"],
                   "removed_by_rows": result["runs"]["removed_by_rows"],
                   "kept": result["runs"]["kept"]},
    }
    if result["runs"].get("error"):
        stages["runs"]["status"] = "failed"
        stages["runs"]["error"] = result["runs"]["error"]

    universe = result.get("universe_amounts") or {}
    stages["universe_amounts"] = {
        "status": "succeeded", "critical": False,
        "detail": {"removed": universe.get("removed", 0),
                   "kept": universe.get("kept", 0),
                   "keep_days": universe.get("keep_days")},
    }
    if universe.get("error") or universe.get("skipped"):
        # 快照清理失败不致命（容量很小），但要让它在台账里看得见
        stages["universe_amounts"]["status"] = "failed"
        stages["universe_amounts"]["error"] = (
            universe.get("error") or universe.get("skipped"))

    return JobResult(
        status=_overall(stages),
        summary={"stages": stages, "ledger": result.get("ledger"),
                 "reports_usage": result.get("reports_usage")},
        metrics={"events_kept": result["events"]["kept"],
                 "runs_kept": result["runs"]["kept"],
                 "reports_removed": result["reports"]["removed"]},
    )


# ── 时钟偏移体检（周六 10:00）────────────────────────────────────────────────
#
# `backend/scripts/clock_shift_check.py` 把「今天」整体挪走再跑测试，找出那些
# 今天绿、换一天就红的用例（`date.today()` 断言）。这里把它接进调度器，每周末
# 体检一次 —— 不跑全量：全量是两个偏移 × 约 5 分钟，而且大量用例要连
# Mongo/MySQL。只跑日期敏感、副作用低的那几个文件。

#: 传给工具 `--pattern` 的用例文件（逗号分隔）。
#:
#: 选这几个的共同点：都在算「今天/本周」的窗口，且不依赖外部服务 —— 体检自己
#: 要起子进程跑测试，把一个要 Mongo 的用例拖进来，等于把「日期体检」变成
#: 「环境探测」，红了你也不知道该改哪边。
CLOCK_SHIFT_PATTERNS = ("test_audit_*.py,test_research*.py,test_job_window*.py,"
                        "test_weekly_report*.py,test_shadow*.py")

#: 子进程超时（秒）。必须**小于** `Job.timeout_seconds`（1800）：外层是线程硬
#: 超时，它先到的话任务体来不及把「超时」写成一条可读的失败摘要（只剩一句
#: "任务超出硬超时"），而这正是最需要看清楚的一种失败。
CLOCK_SHIFT_SUBPROCESS_TIMEOUT = 1200

#: 摘要里最多点名几条坏用例；更多的用「… 等 N 条」收尾（N 是总数）。
CLOCK_SHIFT_MAX_BROKEN = 5


def _clock_shift_text(value, limit: int = 200) -> str:
    """取 stderr 的**末尾** ``limit`` 字符；空则给一句占位。

    保留末尾：参数错误与 traceback 的重点都在最后，开头通常只有进度行
    （「偏移 +1 天：运行中…」）。
    """
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    text = str(value or "").strip()
    return text[-limit:] if text else "（无 stderr）"


def _clock_shift_payload(stdout):
    """从工具 stdout 里取那行 JSON，返回 ``(payload, corrupt)``。

    工具只把结论打 stdout（``--json`` 是一行）、进度打 stderr，所以从**后往前**
    找第一条以 ``{`` 开头的行：

    - 解析成 dict → ``(dict, False)``；
    - 一行都没有 → ``(None, False)``：调用方退回按 rc 判（rc 是工具的正式契约）；
    - 有像 JSON 却解析不了 → ``(None, True)``：协议坏了，不能拿 rc 当结论。
    """
    for line in reversed(str(stdout or "").splitlines()):
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            payload = json.loads(text)
        except (TypeError, ValueError):
            return None, True
        return (payload, False) if isinstance(payload, dict) else (None, True)
    return None, False


def _clock_shift_records(payload) -> list:
    """从 payload 里取 ``offsets`` 列表；形状不对给空列表。"""
    if not isinstance(payload, dict):
        return []
    records = payload.get("offsets")
    return records if isinstance(records, list) else []


def _clock_shift_ids(records) -> list[str]:
    """各 offset 的 ``broken`` 用例 id 去重（保持首次出现顺序）。

    同一个用例在多个偏移下都红只算「一条依赖今天的用例」—— 与工具自己的
    ``_broken_ids`` 口径一致。
    """
    ids: list[str] = []
    seen: set[str] = set()
    for record in records or ():
        if not isinstance(record, dict):
            continue
        broken = record.get("broken")
        if not isinstance(broken, (list, tuple)):
            continue
        for case in broken:
            text = str(case or "").strip()
            if text and text not in seen:
                seen.add(text)
                ids.append(text)
    return ids


def _clock_shift_ran(records) -> int:
    """所有 offset 的 ``ran`` 之和（取不到/脏值按 0）。"""
    total = 0
    for record in records or ():
        if not isinstance(record, dict):
            continue
        try:
            total += int(record.get("ran") or 0)
        except (TypeError, ValueError):
            continue
    return total


def _clock_shift_result(ok: bool, text: str, *, rc, records=None,
                        extra: dict | None = None) -> JobResult:
    """把结论翻成 JobResult：状态只有 succeeded / failed，摘要里留证据。"""
    records = records if isinstance(records, list) else []
    broken = _clock_shift_ids(records)
    summary = {
        "ok": bool(ok),
        "rc": rc,
        "result": text,
        "offset": "+1",
        "ran": _clock_shift_ran(records),
        "broken": broken[:20],
        "broken_total": len(broken),
        "patterns": CLOCK_SHIFT_PATTERNS,
    }
    if extra:
        summary.update(extra)
    return JobResult(
        status="succeeded" if ok else "failed",
        summary=summary,
        # 失败的那句话同时进 warnings：不少界面只展示 warnings，
        # 让「哪条用例依赖今天」不用点开 summary 才看得到。
        warnings=[] if ok else [text],
        metrics={"ran": summary["ran"], "broken": len(broken)},
    )


def _job_clock_shift_check(ctx) -> JobResult:
    """周六 10:00：把「今天」挪一天，只跑日期敏感、副作用低的用例。

    为什么是子进程：被测模块写的是 ``from datetime import date``，import 那一刻
    就把类抓走了，同进程里 patch ``datetime.date`` 对它们无效 —— 替换必须赶在
    任何模块 import 之前，一个进程只有一次机会。工具内部会为每个偏移再起一个
    干净的子进程，这里只负责把 rc / JSON 翻成一条调度台账。

    **任何路径都不许抛异常**：体检失败本身就是最有价值的产出，异常抛出去只会
    让调度器记一条「任务异常」，反而看不到「哪条用例依赖今天」。
    """
    if ctx.get("dry_run"):
        return JobResult(
            status="succeeded",
            summary={"dry_run": True, "patterns": CLOCK_SHIFT_PATTERNS},
            warnings=["dry_run：未运行时钟体检（它会起子进程跑测试）"])

    timeout = CLOCK_SHIFT_SUBPROCESS_TIMEOUT
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "backend.scripts.clock_shift_check",
             "--offsets", "1", "--pattern", CLOCK_SHIFT_PATTERNS, "--json"],
            cwd=_repo_root(), capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        return _clock_shift_result(
            False,
            f"时钟体检未能完成（子进程超时 >{timeout}s，无 rc）："
            f"{_clock_shift_text(getattr(exc, 'stderr', None))}",
            rc=None, extra={"timeout": True})
    except Exception as exc:            # noqa: BLE001 - 调度器要记录，不要异常
        return _clock_shift_result(
            False,
            f"时钟体检未能完成（子进程起不来，{type(exc).__name__}）："
            f"{_clock_shift_text(exc)}",
            rc=None, extra={"spawn_failed": True})

    rc = proc.returncode
    payload, corrupt = _clock_shift_payload(proc.stdout)
    records = _clock_shift_records(payload)

    if corrupt:
        return _clock_shift_result(
            False,
            f"时钟体检未能完成（rc={rc}，stdout 的 JSON 解析失败）："
            f"{_clock_shift_text(proc.stderr)}",
            rc=rc, records=records, extra={"parse_failed": True})

    if rc == 0:
        if payload is None:
            # 工具没打 JSON（比如被谁改坏了输出）：rc 仍是正式契约，按它判绿，
            # 但摘要里明说 Ran 没取到，避免把「0 条用例」当成「跑过了」。
            return _clock_shift_result(
                True, "时钟体检通过：+1 天（rc=0，未取到 JSON 的 Ran）",
                rc=rc, records=records)
        return _clock_shift_result(
            True, f"时钟体检通过：+1 天，Ran {_clock_shift_ran(records)}",
            rc=rc, records=records)

    if rc == 3:
        broken = _clock_shift_ids(records)
        if not broken:
            return _clock_shift_result(
                False,
                f"时钟体检失败（rc=3，但 JSON 里没有坏用例名单）："
                f"{_clock_shift_text(proc.stderr)}",
                rc=rc, records=records)
        shown = "、".join(broken[:CLOCK_SHIFT_MAX_BROKEN])
        if len(broken) > CLOCK_SHIFT_MAX_BROKEN:
            shown += f" … 等 {len(broken)} 条"
        return _clock_shift_result(
            False,
            f"时钟体检失败：{len(broken)} 条用例依赖今天（{shown}）",
            rc=rc, records=records)

    return _clock_shift_result(
        False, f"时钟体检未能完成（rc={rc}）：{_clock_shift_text(proc.stderr)}",
        rc=rc, records=records)


# ── 注册 ────────────────────────────────────────────────────────────────────

def register_all():
    """注册全部任务（幂等：重复调用不报错）。"""
    from backend.jobs import get_job

    specs = [
        Job(job_id="calendar_refresh", func=_job_calendar_refresh,
            mode=MODE_SYSTEM, description="刷新交易日历",
            schedule_hint="07:30 每日", timeout_seconds=600, read_only=True),
        Job(job_id="dependency_preflight", func=_job_dependency_preflight,
            mode=MODE_SYSTEM, description="依赖健康预检",
            schedule_hint="08:20 每日", timeout_seconds=300, read_only=True,
            misfire_grace_seconds=900),
        Job(job_id="pre_market_sim", func=_job_pre_market_sim,
            mode=MODE_SIM, description="盘前模拟分析",
            schedule_hint="08:40 交易日", timeout_seconds=3600,
            requires_trading_day=True, misfire_grace_seconds=1800),
        Job(job_id="pre_market_real", func=_job_pre_market_real,
            mode=MODE_REAL, description="盘前实盘分析（只分析，不成交）",
            schedule_hint="08:50 交易日", timeout_seconds=3600,
            requires_trading_day=True, misfire_grace_seconds=1800),
        Job(job_id="intraday_sync_am", func=_job_intraday_sync_am,
            mode=MODE_SYSTEM, description="上午盘中价格同步",
            schedule_hint="09:30-11:30 每5分钟", timeout_seconds=240,
            requires_trading_day=True, misfire_grace_seconds=120,
            occurrence_granularity="minute"),
        Job(job_id="intraday_sync_pm", func=_job_intraday_sync_pm,
            mode=MODE_SYSTEM, description="下午盘中价格同步",
            schedule_hint="13:00-15:00 每5分钟", timeout_seconds=240,
            requires_trading_day=True, misfire_grace_seconds=120,
            occurrence_granularity="minute"),
        Job(job_id="close_price_sync", func=_job_close_price_sync,
            mode=MODE_SYSTEM, description="收盘价格同步",
            schedule_hint="15:05 交易日", timeout_seconds=900,
            requires_trading_day=True, misfire_grace_seconds=1800),
        Job(job_id="post_market_core", func=_job_post_market_core,
            mode=MODE_SYSTEM, description="盘后核心结算",
            schedule_hint="15:15 交易日", timeout_seconds=1800,
            requires_trading_day=True, misfire_grace_seconds=3600),
        Job(job_id="post_market_data", func=_job_post_market_data,
            mode=MODE_SYSTEM, description="盘后数据汇集",
            schedule_hint="15:25 交易日", timeout_seconds=3600,
            requires_trading_day=True, misfire_grace_seconds=7200),
        Job(job_id="signal_review", func=_job_signal_review,
            mode=MODE_SYSTEM, description="信号复盘",
            schedule_hint="16:20 交易日", timeout_seconds=1800,
            misfire_grace_seconds=7200),
        Job(job_id="portfolio_review", func=_job_portfolio_review,
            mode=MODE_SYSTEM, description="组合相关性复盘",
            schedule_hint="16:30 交易日", timeout_seconds=1200,
            misfire_grace_seconds=7200),
        Job(job_id="recommendation_track", func=_job_recommendation_track,
            mode=MODE_SYSTEM, description="推荐留痕（到期收益追加）",
            schedule_hint="07:50 交易日", timeout_seconds=900,
            requires_trading_day=True, misfire_grace_seconds=7200),
        Job(job_id="recommendation_rebuild", func=_job_recommendation_rebuild,
            mode=MODE_SYSTEM, description="推荐留痕重建（补到期收益）",
            schedule_hint="周六 09:10", timeout_seconds=1800,
            misfire_grace_seconds=86400),
        Job(job_id="clock_shift_check", func=_job_clock_shift_check,
            mode=MODE_SYSTEM, description="时钟偏移体检（测试是否依赖今天）",
            schedule_hint="10:00 周六", timeout_seconds=1800, read_only=True),
        Job(job_id="daily_report", func=_job_daily_report,
            mode=MODE_SYSTEM, description="当日汇总报告",
            schedule_hint="17:00 每日", timeout_seconds=300, read_only=True),
        Job(job_id="backup_verify", func=_job_backup_verify,
            mode=MODE_SYSTEM, description="备份与校验",
            schedule_hint="02:00 每日", timeout_seconds=3600, read_only=False),
        Job(job_id="chip_monthly_check", func=_job_chip_monthly_check,
            mode=MODE_SYSTEM, description="筹码因子月检（当月首个交易日）",
            schedule_hint="当月首个交易日 16:30", timeout_seconds=1800,
            misfire_grace_seconds=86400, occurrence_granularity="monthly",
            # 2026-10 事故：10-01 是假日，16:30 那轮被任务体判成 skipped，
            # 却已经把 202610 这个 occurrence 名额用掉了；10-08 真正的首个
            # 交易日一触发就被判「计划实例已执行过」，整个月一次没跑。
            # 门必须放在 start_run 之前（见 Job.requires_first_trading_day）。
            requires_first_trading_day=True),
        # ── 第二阶段：研究任务（规格书 §9）──────────────────────────────
        Job(job_id="nightly_backtest", func=_job_nightly_backtest,
            mode=MODE_SYSTEM, description="夜间回测（只供研究，不自动改参数）",
            schedule_hint="02:10 每日检查", timeout_seconds=7200,
            read_only=False, misfire_grace_seconds=3600,
            occurrence_granularity="daily"),
        Job(job_id="weekly_report", func=_job_weekly_report,
            mode=MODE_SYSTEM, description="周报（JSON+Markdown，不自动发送）",
            schedule_hint="周六 09:00", timeout_seconds=900,
            read_only=True, misfire_grace_seconds=21600,
            occurrence_granularity="weekly"),
        # 规格书 §10.1：报告与日志不得无限增长
        Job(job_id="retention_maintenance", func=_job_retention_maintenance,
            mode=MODE_SYSTEM, description="报告与台账保留清理",
            schedule_hint="03:30 每日", timeout_seconds=1200,
            read_only=False, misfire_grace_seconds=7200),
    ]

    for job in specs:
        if get_job(job.job_id) is None:
            register(job)
    return [j.job_id for j in specs]
