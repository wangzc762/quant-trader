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
import logging
from datetime import datetime, timezone, timedelta

from backend.jobs import (MODE_REAL, MODE_SIM, MODE_SYSTEM, Job, JobResult,
                          register)

logger = logging.getLogger(__name__)
SHANGHAI = timezone(timedelta(hours=8))


def _stage(stages: dict, name: str, fn, *, critical: bool, dry_run: bool = False):
    """执行一个阶段并记录结果。

    返回 (ok, detail)。任何异常都被捕获成该阶段失败 —— 但**不会**被悄悄
    吞掉：调用方必须根据 critical 决定整体状态。
    """
    if dry_run:
        stages[name] = {"status": "dry_run", "critical": critical}
        return True, "dry_run"
    try:
        detail = fn()
        stages[name] = {"status": "succeeded", "critical": critical,
                        "detail": _brief(detail)}
        return True, detail
    except Exception as e:
        logger.warning("[阶段失败] %s (%s): %s", name,
                       "core" if critical else "non-core", e)
        stages[name] = {"status": "failed", "critical": critical,
                        "error": f"{type(e).__name__}: {e}"[:300]}
        return False, e


def _brief(detail):
    """把阶段返回值压成可入库的小摘要，避免把行情/回测结果塞进调度库。"""
    if detail is None:
        return None
    if isinstance(detail, dict):
        return {k: v for k, v in list(detail.items())[:12]
                if isinstance(v, (int, float, str, bool, type(None)))}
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

    ok, _ = _stage(stages, "analysis",
                   lambda: run_pre_market(mode, manual=True, fast=fast),
                   critical=True)

    if mode == MODE_REAL:
        # 实盘只分析不成交（§7.3）
        stages["execution_guard"] = {
            "status": "succeeded", "critical": True,
            "detail": "未调用任何成交函数（仅生成建议）",
        }
        if not trusted:
            warnings.append("交易日历不可信：实盘建议数量应视为 0")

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
    _stage(stages, "price_sync", run_price_sync, critical=False,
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

    def _metrics():
        from backend.engine import metrics_ingest, metrics_store
        r = metrics_ingest.ingest_day()
        metrics_store.prune()
        metrics_store.prune_irrelevant()
        return r
    _stage(stages, "metrics", _metrics, critical=False, dry_run=dry_run)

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


def _job_daily_report(ctx):
    """汇总当日各任务状态，明确列出缺失阶段（§7.1）。"""
    from backend import scheduler_store as st

    dry_run = ctx.get("dry_run")
    today = datetime.now(SHANGHAI).strftime("%Y-%m-%d")

    runs = st.list_runs(limit=200)
    today_runs = [r for r in runs
                  if (r.get("started_at") or "").startswith(today)
                  or (r.get("created_at") or "").startswith(today)]

    by_job: dict[str, dict] = {}
    for r in today_runs:
        jid = r["job_id"]
        prev = by_job.get(jid)
        if prev is None or (r.get("started_at") or "") > (prev.get("started_at") or ""):
            by_job[jid] = r

    expected = ["pre_market_sim", "pre_market_real", "close_price_sync",
                "post_market_core", "post_market_data", "signal_review"]
    missing = [j for j in expected if j not in by_job]
    failed = [j for j, r in by_job.items() if r["status"] == "failed"]

    warnings = []
    if missing:
        warnings.append("当日缺失阶段: " + ",".join(missing))
    if failed:
        warnings.append("当日失败任务: " + ",".join(failed))

    status = "succeeded"
    if failed or missing:
        status = "partial"
    if missing and not today_runs:
        status = "skipped"

    return JobResult(
        status=status,
        summary={"date": today,
                 "jobs": {j: r["status"] for j, r in by_job.items()},
                 "missing": missing, "failed": failed},
        warnings=warnings,
        metrics={"runs_today": len(today_runs)},
    )


# ── 备份校验 ────────────────────────────────────────────────────────────────

def _job_backup_verify(ctx):
    """必须验证备份可读，而不只是创建了文件（§7.1）。"""
    import os
    import hashlib

    dry_run = ctx.get("dry_run")
    src = os.getenv("BACKUP_SOURCE", "/app/data")
    dst = os.getenv("BACKUP_TARGET", "")

    stages = {}
    if not dst:
        stages["backup"] = {"status": "skipped", "critical": False,
                            "detail": "未配置 BACKUP_TARGET，跳过"}
        return JobResult(status="skipped", summary={"stages": stages},
                         warnings=["BACKUP_TARGET 未配置"])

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
                    candidates.append((os.path.getmtime(path), path))
                except OSError:
                    continue
        if not candidates:
            raise FileNotFoundError("备份目标中没有可验证的备份文件")
        _mtime, latest = max(candidates)
        digest = hashlib.sha256()
        size = 0
        with open(latest, "rb") as fh:
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                size += len(chunk)
        if size == 0:
            raise ValueError(f"最新备份文件为空: {latest}")
        return {
            "verified_file": os.path.basename(latest),
            "bytes": size,
            "sha256": digest.hexdigest(),
        }

    _stage(stages, "backup", _do, critical=False)
    return JobResult(status=_overall(stages), summary={"stages": stages})


# ── 筹码月检（当月首个交易日）──────────────────────────────────────────────

def _job_chip_monthly_check(ctx):
    """月检必须在当月首个有效交易日执行，不能只在 1 日跑一次（§7.2）。"""
    from backend.jobs import is_first_trading_day_of_month
    from backend.scheduler import run_chip_monthly_check

    today = datetime.now(SHANGHAI).date()
    if not ctx.get("dry_run") and not is_first_trading_day_of_month(today):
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
            schedule_hint="09:00 交易日", timeout_seconds=3600,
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
        Job(job_id="daily_report", func=_job_daily_report,
            mode=MODE_SYSTEM, description="当日汇总报告",
            schedule_hint="17:00 每日", timeout_seconds=300, read_only=True),
        Job(job_id="backup_verify", func=_job_backup_verify,
            mode=MODE_SYSTEM, description="备份与校验",
            schedule_hint="02:00 每日", timeout_seconds=3600, read_only=False),
        Job(job_id="chip_monthly_check", func=_job_chip_monthly_check,
            mode=MODE_SYSTEM, description="筹码因子月检（当月首个交易日）",
            schedule_hint="当月首个交易日 16:30", timeout_seconds=1800,
            misfire_grace_seconds=86400, occurrence_granularity="monthly"),
    ]

    for job in specs:
        if get_job(job.job_id) is None:
            register(job)
    return [j.job_id for j in specs]
