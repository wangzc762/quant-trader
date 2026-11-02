"""调度管理 API（规格书 §9.1）。

    GET  /api/scheduler/status
    GET  /api/scheduler/jobs
    GET  /api/scheduler/runs?job_id=&status=&limit=
    GET  /api/scheduler/runs/{run_id}
    POST /api/scheduler/jobs/{job_id}/run
    POST /api/scheduler/jobs/{job_id}/enable
    POST /api/scheduler/jobs/{job_id}/disable

安全约束（§9.1）：
- GET 不返回密钥、连接串和完整异常堆栈；
- POST 必须受管理认证保护；**项目暂无可靠认证 → POST 默认关闭**，
  只允许通过服务器本机 CLI 执行（`python -m backend.jobs run ...`）；
- 手动触发必须显式传 dry_run，并生成新的审计记录；
- 绝不提供「手动触发自动实盘成交」接口。
"""
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from backend import admin_auth, jobs, scheduler_store as st

logger = logging.getLogger(__name__)
SHANGHAI = timezone(timedelta(hours=8))

router = APIRouter(prefix="/scheduler", tags=["scheduler"])


def management_api_enabled() -> bool:
    """POST 管理接口是否开放。默认关闭（规格书 §7.1）。"""
    return admin_auth.admin_api_enabled()


def _require_admin(request: Request, job_id: Optional[str] = None,
                   action: str = "write") -> admin_auth.AuthDecision:
    """统一的管理写接口判定（§7.1 / §7.2 / §7.4）。

    403=接口关闭；503=开启但认证未配置（绝不放行）；429=限速；401=Token 错。
    """
    decision = admin_auth.check_auth(request, job_id=job_id, action=action)
    if decision.allowed:
        return decision

    headers = {}
    if decision.retry_after:
        headers["Retry-After"] = str(decision.retry_after)
    raise HTTPException(status_code=decision.http_status,
                        detail=decision.detail, headers=headers or None)


def _ensure_registry():
    from backend import job_defs
    job_defs.register_all()


# ── 状态 ────────────────────────────────────────────────────────────────────

@router.get("/status")
def scheduler_status():
    """调度器整体状态：领导权、当前/下次运行、最近结果、依赖健康。"""
    _ensure_registry()

    holder = st.lease_holder()
    now = datetime.now(SHANGHAI)

    # 调度器是否持有领导权（本进程视角）
    scheduler_running = False
    try:
        from backend import scheduler
        scheduler_running = bool(getattr(scheduler, "_scheduler", None)
                                 and scheduler._scheduler.running)
    except Exception:
        pass

    from backend import health
    try:
        deps = health.check_all(only=["mysql", "mongodb"])
        dep_view = {k: {"ok": v["ok"], "critical": v["critical"],
                        "elapsed_ms": v["elapsed_ms"]}
                    for k, v in deps["dependencies"].items()}
        dep_status = deps["status"]
    except Exception as e:
        logger.warning("依赖健康检查失败: %s", e)
        dep_view, dep_status = {}, "unknown"

    leader_active = bool(holder and not holder.get("expired"))

    try:
        from backend import alerts as al
        active_alert_count = len(al.active_alerts())
    except Exception:
        active_alert_count = 0

    # 环境与存储目标（§8.2）：只给脱敏摘要，不含用户名/连接串
    try:
        from backend import environment as envmod
        target = envmod.target_summary()
        consistency = envmod.consistency_check()
        env_problems = envmod.environment_violations()
    except Exception:
        target, consistency, env_problems = {}, {}, []

    return {
        "server_time": now.isoformat(),
        "timezone": "Asia/Shanghai",
        "scheduler_enabled": _scheduler_enabled(),
        "leader": {
            "active": leader_active,
            "owner_id": holder.get("owner_id") if holder else None,
            "acquired_at": holder.get("acquired_at") if holder else None,
            "expires_at": holder.get("expires_at") if holder else None,
            "expired": holder.get("expired") if holder else None,
        },
        "in_process_scheduler_running": scheduler_running,
        "code_version": jobs.current_code_version(),
        "job_count": len(jobs.all_jobs()),
        "running_runs": len(st.list_runs(status="running", limit=50)),
        "dependencies": dep_view,
        "dependency_status": dep_status,
        "admin_api_enabled": management_api_enabled(),
        "admin_auth": {
            "enabled": management_api_enabled(),
            "configured": admin_auth.auth_configured(),
            # 只给指纹，绝不回显 Token 或哈希全文
            "fingerprint": (admin_auth.token_fingerprint(
                admin_auth.configured_token_hash() or "")
                if management_api_enabled() else None),
            "requires_https": True,
            "manual_jobs": list(admin_auth.MANUAL_SAFE_JOBS),
        },
        "active_alert_count": active_alert_count,
        # §8.2：环境与目标只暴露安全摘要（host/port/database），不含凭据
        "environment": {
            "app_env": target.get("app_env"),
            "targets": {"mongo": target.get("mongo"), "mysql": target.get("mysql")},
            "violations": env_problems,
        },
        "target_consistency": consistency,
        "execution_policy": "实盘任务只分析，不自动成交",
        "ledger_schema_version": st.schema_version(),
    }


def _scheduler_enabled() -> bool:
    try:
        from backend import scheduler
        return scheduler.enabled()
    except Exception:
        return os.getenv("SCHEDULER_ENABLED", "true").strip().lower() not in \
            ("0", "false", "no", "off")


def _disabled_jobs() -> set:
    """从配置读被禁用的任务集合（/enable 与 /disable 写入这里）。"""
    try:
        from backend.config import get_config
        raw = (get_config().get("schedule_jobs") or {})
        return {jid for jid, cfg in raw.items()
                if isinstance(cfg, dict) and cfg.get("enabled") is False}
    except Exception:
        return set()


@router.get("/jobs")
def list_jobs():
    """任务清单：是否启用、计划表达、上一次与下一次执行。"""
    _ensure_registry()

    disabled = _disabled_jobs()
    paused = _paused_jobs_safe()
    next_runs = _next_run_map()

    out = []
    for job in sorted(jobs.all_jobs(), key=lambda j: j.job_id):
        last = st.latest_run(job.job_id)
        out.append({
            "job_id": job.job_id,
            "mode": job.mode,
            "description": job.description,
            "schedule_hint": job.schedule_hint,
            "enabled": job.job_id not in disabled,
            # 暂停（DEFAULT_PAUSED_JOBS）与「被配置禁用」是两件事：
            # 暂停的任务仍可手动触发，但不会自动排期、没有下次执行时间。
            "paused": job.job_id in paused,
            "timeout_seconds": job.timeout_seconds,
            "read_only": job.read_only,
            "requires_trading_day": job.requires_trading_day,
            "supports_dry_run": job.supports_dry_run,
            "next_run_time": next_runs.get(job.job_id),
            "last_run": _run_brief(last),
        })
    return {"jobs": out, "count": len(out)}


def _paused_jobs_safe() -> set:
    """暂停任务集合；取不到时返回空集（展示层不该因此 500）。"""
    try:
        from backend.scheduler_service import paused_jobs
        return set(paused_jobs())
    except Exception:
        return set()


def _next_run_map() -> dict:
    """从 APScheduler 实例取下次执行时间（本进程持有调度器时才有）。"""
    try:
        from backend import scheduler
        sched = getattr(scheduler, "_scheduler", None)
        if sched is not None and sched.running:
            result = {}
            for j in sched.get_jobs():
                nrt = getattr(j, "next_run_time", None)
                result[j.id] = nrt.isoformat() if nrt else None
            return result
    except Exception:
        pass

    # 生产 API 与 scheduler 是两个容器，API 进程没有正在运行的 APScheduler。
    # 使用同一触发器工厂计算计划，避免任务中心永远显示“—”。
    # 必须走 scheduler_service.next_fire_time：它同时排除**暂停**的任务，
    # 否则任务中心会给 nightly_backtest 显示一个永远不会发生的执行时间。
    try:
        from backend.scheduler_service import next_fire_time
        now = datetime.now(SHANGHAI)
        disabled = _disabled_jobs()
        result = {}
        for job in jobs.all_jobs():
            if job.job_id in disabled:
                result[job.job_id] = None
                continue
            nxt = next_fire_time(job.job_id, now)
            result[job.job_id] = nxt.isoformat() if nxt else None
        return result
    except Exception:
        logger.exception("计算下一次任务时间失败")
        return {}


def _summary_brief(summary: dict) -> str:
    """把不同任务的 summary 压成一句话，供任务中心列表展示。

    列表过去只保留 `{"stages": ...}`，而 `daily_report` 的 summary 结构里
    根本没有 stages（它是 jobs/missing/failed/due_stages），于是任务中心
    永远显示「—」——「今天缺了哪一环」这条最该看见的信息被接口丢掉了。
    """
    if not isinstance(summary, dict):
        return ""
    stages = summary.get("stages")
    if isinstance(stages, dict) and stages:
        bad = [
            name for name, info in stages.items()
            if isinstance(info, dict) and info.get("status") == "failed"
        ]
        if bad:
            return f"{len(stages)} 个阶段，失败：{'、'.join(bad[:3])}"
        return f"{len(stages)} 个阶段全部完成"
    if "missing" in summary or "failed" in summary or "jobs" in summary:
        parts = []
        jobs = summary.get("jobs")
        if isinstance(jobs, dict) and jobs:
            parts.append(f"{len(jobs)} 个任务")
        failed = summary.get("failed") or []
        missing = summary.get("missing") or []
        due = summary.get("due_stages") or []
        if failed:
            parts.append(f"失败 {len(failed)} 项：{'、'.join(map(str, failed[:3]))}")
        elif missing:
            parts.append(f"缺 {len(missing)} 项：{'、'.join(map(str, missing[:3]))}")
        elif due:
            parts.append("应跑的都已跑完")
        else:
            parts.append("无需运行的阶段")
        return "，".join(parts)
    return ""


def _stages_digest(stages) -> Optional[dict]:
    """列表里只保留阶段的状态/是否关键/错误，丢掉嵌套 detail。

    完整 detail（新闻来源明细、各类指标计数）在 `/runs/{id}` 里能拿到；
    列表一次 30 条，把这些整包带上纯属浪费带宽。
    """
    if not isinstance(stages, dict):
        return None
    out: dict = {}
    for name, info in stages.items():
        if not isinstance(info, dict):
            out[name] = info
            continue
        item = {"status": info.get("status"), "critical": info.get("critical")}
        if info.get("error"):
            item["error"] = info["error"]
        detail = info.get("detail")
        if isinstance(detail, str) and len(detail) <= 120:
            item["detail"] = detail
        out[name] = item
    return out


def _run_brief(run: Optional[dict]) -> Optional[dict]:
    if not run:
        return None
    return {
        "run_id": run["run_id"],
        "status": run["status"],
        "started_at": run.get("started_at"),
        "finished_at": run.get("finished_at"),
        "duration_ms": run.get("duration_ms"),
        "trigger_type": run.get("trigger_type"),
    }


@router.get("/data-status")
def data_status():
    """盘前到底「有没有数据可用」—— 一句话回答，页面不用自己解析 summary。

    预检（08:20）只覆盖数据齐不齐；这里覆盖的是「盘前/选股今天跑没跑、成没成」：
    08:50 失败时首页仍显示昨天的候选，用户只能看到「没信号」，看不出是失败。
    返回 `data_status`：ok / no_trading_day / 待运行 / no_job_day / failed / 过期。
    """
    return _data_status_payload()


def _data_status_payload() -> dict:
    today = datetime.now(SHANGHAI).date()
    pre = _latest_run(("pre_market_real", "pre_market_sim"))
    scr = _latest_run(("screening_real", "screening_sim"))
    out = {"date": str(today), "is_trading_day": None}
    try:
        from backend.engine.trade_calendar import is_trading_day
        out["is_trading_day"] = bool(is_trading_day(today))
    except Exception:
        pass
    out["pre_market"] = _run_bucket(pre, today, out["is_trading_day"],
                                    count_keys=("analyzed_count", "signals_count",
                                                "analyzed", "signals"))
    out["screening"] = _run_bucket(scr, today, out["is_trading_day"],
                                   count_keys=("candidate_count", "candidates"))
    out["data_status"] = _combine_status(out, today)
    out["reason"] = _status_reason(out)
    return out


def _latest_run(job_ids: tuple) -> Optional[dict]:
    best = None
    for jid in job_ids:
        for run in st.list_runs(job_id=jid, limit=1):
            if best is None or str(run.get("started_at") or "") > str(best.get("started_at") or ""):
                best = run
    return best


def _run_bucket(run: Optional[dict], today, trading_day, count_keys=()) -> dict:
    if not run:
        return {"available": False, "status": "none", "data_status": "待运行",
                "at": None, "counts": {}}
    summary = run.get("summary") or {}
    status = str(run.get("status") or "")
    at = run.get("started_at")
    bucket = {
        "available": True, "status": status, "at": at,
        "job_id": run.get("job_id"),
        "counts": _pick_counts(summary, count_keys),
    }
    if status == "failed":
        bucket["data_status"] = "failed"
    elif "非交易日" in str(summary.get("reason") or ""):
        bucket["data_status"] = "no_trading_day"
    elif status == "skipped":
        bucket["data_status"] = "no_job_day"
    elif _is_stale(at, today):
        bucket["data_status"] = "过期"
    elif status in ("succeeded", "partial"):
        bucket["data_status"] = "ok" if status == "succeeded" else "partial"
    else:
        bucket["data_status"] = "待运行"
    return bucket


def _pick_counts(summary: dict, keys) -> dict:
    """从 summary 里挑计数：先看顶层，再进 stages.*.detail（盘前把计数埋在阶段里）。"""
    out = {}
    for k in keys:
        if summary.get(k) is not None:
            out[k] = summary.get(k)
    if len(out) == len([k for k in keys]):
        return out
    for stage in (summary.get("stages") or {}).values():
        if not isinstance(stage, dict):
            continue
        detail = stage.get("detail")
        if isinstance(detail, str):
            try:
                detail = json.loads(detail)
            except (TypeError, ValueError):
                continue
        if not isinstance(detail, dict):
            continue
        for k in keys:
            if k not in out and detail.get(k) is not None:
                out[k] = detail.get(k)
    return out


def _is_stale(at, today) -> bool:
    try:
        when = datetime.fromisoformat(str(at)).date()
    except (TypeError, ValueError):
        return False
    return when < today


def _combine_status(out: dict, today) -> str:
    if out.get("is_trading_day") is False:
        return "no_trading_day"
    buckets = [b for b in (out.get("pre_market"), out.get("screening")) if b]
    # 没跑过的那个不算「坏消息」：盘前跑成功、选股当天没跑，也不该把结论压成「待运行」。
    live = [b for b in buckets if b.get("available")]
    if not live:
        return "待运行"
    states = {b.get("data_status") for b in live}
    for want in ("failed", "过期", "partial", "待运行", "no_job_day"):
        if want in states:
            return want
    return "ok"


def _status_reason(out: dict) -> str:
    status = out.get("data_status")
    pre = out.get("pre_market") or {}
    scr = out.get("screening") or {}
    if status == "no_trading_day":
        return "今天不是交易日，不会有盘前信号"
    if status == "failed":
        which = "盘前分析" if pre.get("data_status") == "failed" else "选股"
        return f"{which}失败；10 分钟后会自动重试一次，也可在任务中心手动重跑"
    if status == "过期":
        which = "盘前分析" if pre.get("data_status") == "过期" else "选股"
        return f"{which}今天还没跑（最近一次是 {pre.get('at') or scr.get('at')}）"
    if status == "待运行":
        return "今天的盘前还没跑（08:50 开始）"
    if status == "partial":
        return "盘前跑完了但有阶段失败，先看任务中心的阶段明细"
    n = (pre.get("counts") or {}).get("analyzed_count") or (pre.get("counts") or {}).get("analyzed")
    m = (pre.get("counts") or {}).get("signals_count") or (pre.get("counts") or {}).get("signals")
    c = (scr.get("counts") or {}).get("candidate_count") or (scr.get("counts") or {}).get("candidates")
    if n or m or c:
        bits = []
        if n:
            bits.append(f"已分析 {n} 只")
        if m:
            bits.append(f"出信号 {m} 条")
        if c:
            bits.append(f"候选 {c} 只")
        return "今天" + "、".join(bits)
    return "盘前与选股今天都跑完了"


@router.get("/freshness")
def data_freshness():
    """数据体检：最近一次盘前预检 —— 「今天的分析到底用的是哪天的数据」。

    首页只需要三句话：日线到没到、指标对到哪天、停牌抓没抓到。预检本身在
    08:20 跑（`dependency_preflight`），结论已经在它的阶段 detail 里；这里把
    detail 摊平成一句人话，免得每次要去任务中心翻运行记录。
    """
    runs = st.list_runs(job_id="dependency_preflight", limit=1)
    fallback = _status_reason(_data_status_payload())
    if not runs:
        # 没有预检运行不代表「今天没有数据」——盘前可能已经跑过。
        return {"available": False, "reason": "还没有跑过数据预检",
                "fallback_reason": fallback}
    run = runs[0]
    summary = run.get("summary") or {}
    stages = summary.get("stages") or {}
    age_hours = _hours_since(run.get("started_at"))
    return {
        "available": True,
        "ok": run.get("status") == "succeeded",
        "status": run.get("status"),
        "run_id": run.get("run_id"),
        "checked_at": run.get("started_at"),
        "age_hours": None if age_hours is None else round(age_hours, 1),
        # 超过 26 小时没更新 = 今天的预检没跑（任务被禁用/整体失败），
        # 页面上不能继续把上一轮的绿色当今天的数据体检。
        "stale": age_hours is not None and age_hours > 26,
        "stages": {name: _freshness_stage(stages.get(name), name)
                   for name in ("bars", "metrics", "suspend")},
        "warnings": [w.get("text") for w in (summary.get("warnings") or [])
                     if isinstance(w, dict) and w.get("text")][:3],
        "fallback_reason": fallback,
    }


def _hours_since(ts) -> Optional[float]:
    """`ts` 距今多少小时；解析不了返回 None（不当成过期，宁可少报）。"""
    if not ts:
        return None
    try:
        when = datetime.fromisoformat(str(ts))
    except ValueError:
        return None
    now = datetime.now(when.tzinfo) if when.tzinfo else datetime.now()
    return max(0.0, (now - when).total_seconds() / 3600.0)


def _freshness_stage(info, kind: str | None = None) -> dict:
    """把一个预检阶段压成 {status, note}；detail 允许是二次编码的 JSON 串。

    `kind` 决定措辞：同样是 `checked`，日线说「N 只日线到哪天」，指标说
    「N 只已对到哪天」—— 两者口径不同，混用会让人以为日线是「只」还是「天」。
    """
    if not isinstance(info, dict):
        return {"status": None, "note": "未检查"}
    status = info.get("status")
    detail = info.get("detail")
    if isinstance(detail, str):
        try:
            detail = json.loads(detail)
        except ValueError:
            detail = {"note": detail}
    if not isinstance(detail, dict):
        detail = {}
    target = detail.get("target")
    checked = detail.get("checked")
    if status == "failed":
        note = detail.get("error") or detail.get("reason") or "检查未通过"
        if detail.get("missing_total"):
            note += (f"（{target} 缺 {detail['missing_total']} 只）" if target
                     else f"（缺 {detail['missing_total']} 只）")
    elif detail.get("reason"):
        note = str(detail["reason"])
    elif kind == "bars" and checked is not None:
        if detail.get("missing_total"):
            note = f"{checked} 只已核对，缺 {detail['missing_total']} 只（{target or '—'}）"
        else:
            note = f"{checked} 只日线都到 {target or '—'}"
    elif kind == "metrics" and checked is not None:
        note = f"{checked} 只已对到 {target or '—'}"
        if detail.get("missing_total"):
            note += f"，缺 {detail['missing_total']} 只"
    elif kind == "suspend" and ("date" in detail or detail.get("取到") is not None):
        note = (f"{detail.get('date') or '今日'} 停牌 {detail.get('取到') or 0} 只，"
                f"关注名单 {detail.get('关注') or 0} 只")
    elif checked is not None:
        note = f"{checked} 只（{target or '—'}）"
    elif detail.get("missing_total"):
        note = f"缺 {detail['missing_total']} 只（{target or '—'}）"
    else:
        note = ""
    return {"status": status, "note": note}


@router.get("/runs")
def list_runs(
    job_id: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    mode: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    """运行历史。GET 接口只返回脱敏摘要。"""
    runs = st.list_runs(job_id=job_id, status=status, mode=mode,
                        limit=limit, offset=offset)
    return {
        "runs": [_run_view(r, include_summary=False) for r in runs],
        "count": len(runs),
        "counts_by_status": st.count_runs_by_status(job_id=job_id),
    }


@router.get("/runs/{run_id}")
def get_run(run_id: str):
    """单次运行详情，含阶段轨迹。错误信息已脱敏，不含堆栈。"""
    run = st.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="运行记录不存在")
    view = _run_view(run, include_summary=True)
    view["events"] = [
        {"stage": e.get("stage"), "level": e.get("level"),
         "message": e.get("message"), "duration_ms": e.get("duration_ms"),
         "created_at": e.get("created_at")}
        for e in st.list_events(run_id)
    ]
    return view


def _run_view(run: dict, include_summary: bool) -> dict:
    """统一脱敏视图。不回显原始异常堆栈。"""
    view = {
        "run_id": run["run_id"],
        "job_id": run["job_id"],
        "mode": run["mode"],
        "status": run["status"],
        "trigger_type": run.get("trigger_type"),
        "occurrence_key": run.get("occurrence_key"),
        "scheduled_for": run.get("scheduled_for"),
        "started_at": run.get("started_at"),
        "finished_at": run.get("finished_at"),
        "duration_ms": run.get("duration_ms"),
        "attempt": run.get("attempt"),
        "code_version": run.get("code_version"),
        "heartbeat_at": run.get("heartbeat_at"),
    }
    if run.get("error_type"):
        view["error_type"] = run["error_type"]
        view["error_message"] = run.get("error_message")
    if include_summary:
        view["summary"] = run.get("summary")
    else:
        summary = run.get("summary") or {}
        if not summary:
            view["summary"] = None
        else:
            # 列表只给「阶段 + 一句话」：整包嵌套 detail（新闻来源明细、
            # 各类指标计数）在 30 条列表里太重，但不能因为没 stages 就抹成空。
            view["summary"] = {
                "stages": _stages_digest(summary.get("stages")),
                "brief": _summary_brief(summary),
            }
    return view


# ── 写操作（默认关闭 + Bearer 认证）────────────────────────────────────────

class RunRequest(BaseModel):
    dry_run: bool = True                 # 默认 dry_run —— 必须显式关闭
    mode: Optional[str] = None
    date: Optional[str] = None
    fast: Optional[bool] = None
    reason: Optional[str] = None         # 审计用短理由（§7.5）


class ToggleRequest(BaseModel):
    reason: Optional[str] = None         # 审计用短理由（§7.5）


@router.post("/jobs/{job_id}/run")
def trigger_job(job_id: str, body: RunRequest, request: Request):
    """手动触发任务（仅白名单任务，默认 dry_run）。

    权限边界（§7.4）：只允许白名单任务的 dry_run；禁止传函数名/命令/路径/SQL；
    禁止通过请求体覆盖数据库连接、API Key 或台账路径；`mode=real` 不意味着成交。
    """
    _ensure_registry()

    job = jobs.get_job(job_id)
    if job is None:
        # 未知任务也要走认证，避免用 404/403 差异探测任务是否存在
        _require_admin(request, job_id=job_id, action="run")
        raise HTTPException(status_code=404, detail=f"未注册的任务: {job_id}")

    decision = _require_admin(request, job_id=job_id, action="run")

    if body.dry_run and not job.supports_dry_run:
        raise HTTPException(status_code=400,
                            detail=f"任务 {job_id} 不支持 dry_run")

    # 只接受明确允许的上下文字段，杜绝请求体注入调度/连接配置（§7.4）
    ctx = {}
    if body.date:
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", body.date):
            raise HTTPException(status_code=400, detail="date 格式必须为 YYYY-MM-DD")
        ctx["date"] = body.date
    if body.fast is not None:
        ctx["fast"] = bool(body.fast)
    # mode 仅作为展示/审计标注；**不会**被解释为允许真实成交
    if body.mode:
        if body.mode not in ("sim", "real", "system"):
            raise HTTPException(status_code=400, detail="mode 非法")
        ctx["requested_mode"] = body.mode

    occ = f"{job_id}:manual:{datetime.now(SHANGHAI).isoformat()}"
    result = jobs.run_job(job_id, ctx, trigger_type="manual",
                          dry_run=body.dry_run, occurrence_key=occ)

    admin_auth.record_audit(
        action="run", job_id=job_id,
        result=result.get("status") or "unknown",
        decision=decision, reason=body.reason or "",
        run_id=result.get("run_id"),
    )

    return {
        "job_id": job_id,
        "run_id": result.get("run_id"),
        "status": result.get("status"),
        "dry_run": body.dry_run,
        "duplicate": result.get("duplicate", False),
        "warnings": result.get("warnings", []),
        "error": result.get("error"),
        "execution_allowed": False,
        "note": "实盘任务只分析，不自动成交",
    }


@router.post("/jobs/{job_id}/enable")
def enable_job(job_id: str, request: Request,
               body: Optional[ToggleRequest] = None):
    _ensure_registry()
    decision = _require_admin(request, job_id=job_id, action="enable")
    return _set_enabled(job_id, True, decision, body)


@router.post("/jobs/{job_id}/disable")
def disable_job(job_id: str, request: Request,
                body: Optional[ToggleRequest] = None):
    _ensure_registry()
    decision = _require_admin(request, job_id=job_id, action="disable")
    return _set_enabled(job_id, False, decision, body)


def _set_enabled(job_id: str, enabled: bool,
                 decision: Optional[admin_auth.AuthDecision] = None,
                 body: Optional[ToggleRequest] = None):
    _ensure_registry()
    if jobs.get_job(job_id) is None:
        raise HTTPException(status_code=404, detail=f"未注册的任务: {job_id}")

    try:
        from backend.config import get_config, save_config
    except Exception:
        raise HTTPException(status_code=503, detail="配置模块不可用，无法持久化启用状态")

    current = (get_config().get("schedule_jobs") or {})
    entry = dict(current.get(job_id) or {})
    entry["enabled"] = enabled

    try:
        save_config({"schedule_jobs": {job_id: entry}})
    except Exception as e:
        # 配置持久化依赖 MongoDB；失败要明确报错而不是假装成功
        logger.error("持久化任务启用状态失败: %s", e)
        if decision is not None:
            admin_auth.record_audit(
                action="enable" if enabled else "disable", job_id=job_id,
                result="failed", decision=decision,
                reason=(body.reason if body else "") or "")
        raise HTTPException(
            status_code=503,
            detail="配置持久化失败（MongoDB 不可用），启用状态未生效",
        )

    if decision is not None:
        admin_auth.record_audit(
            action="enable" if enabled else "disable", job_id=job_id,
            result="ok", decision=decision,
            reason=(body.reason if body else "") or "")

    logger.info("任务 %s 已%s", job_id, "启用" if enabled else "禁用")
    return {"job_id": job_id, "enabled": enabled}


# ── 指标与告警（§10.2 / §10.3）─────────────────────────────────────────────

@router.get("/alerts")
def scheduler_alerts():
    """当前激活的调度告警。

    只读接口，不触发发送 —— 发送由 quant-scheduler 的评估循环负责，
    避免 GET 产生副作用。
    """
    from backend import alerts as al
    active = al.active_alerts()
    return {"active": active, "count": len(active)}


@router.get("/metrics")
def scheduler_metrics():
    """第一阶段用 API + SQLite 提供指标，不强制上 Prometheus。"""
    _ensure_registry()
    counts = st.count_runs_by_status()

    per_job = {}
    for job in jobs.all_jobs():
        last = st.latest_run(job.job_id)
        success = st.list_runs(job_id=job.job_id, status="succeeded", limit=1)
        per_job[job.job_id] = {
            "counts": st.count_runs_by_status(job_id=job.job_id),
            "last_status": last["status"] if last else None,
            "last_finished_at": last.get("finished_at") if last else None,
            "last_duration_ms": last.get("duration_ms") if last else None,
            "last_success_at": (success[0].get("finished_at")
                                if success else None),
        }

    return {
        "generated_at": datetime.now(SHANGHAI).isoformat(),
        "counts_by_status": counts,
        "total_runs": sum(counts.values()),
        "jobs": per_job,
    }
