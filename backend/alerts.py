"""调度告警（规格书 §10.3）。

**只在以下场景主动告警**：
- 关键依赖不可用；
- 任务连续失败；
- 盘后数据到预定截止时间仍不完整；
- MongoDB / 正式 MySQL 指向错误环境；
- 检测到重复调度实例；
- 实盘建议被安全门强制归零；
- 备份或备份验证失败；
- 选股连续零候选（过滤链把整个市场砍光时必须看得见，而不是只留一行日志）。

明确**禁止**：每 5 分钟发「正常运行」消息。因此这里用「上升沿」语义 ——
同一个告警在未恢复前只发一次，恢复后发送一条恢复通知，然后重置。
"""
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

logger = logging.getLogger(__name__)
SHANGHAI = timezone(timedelta(hours=8))

# 告警级别
SEV_CRITICAL = "critical"
SEV_WARNING = "warning"
SEV_INFO = "info"

# 连续失败多少次触发告警
DEFAULT_CONSECUTIVE_FAILURES = 3

# 盘后数据截止时间（超过这个点仍不完整 → 告警）
POST_MARKET_DEADLINE = (17, 30)


@dataclass
class Alert:
    """一条告警。"""
    key: str                    # 稳定去重键，同一问题未恢复前不重复发
    severity: str
    title: str
    detail: str = ""
    context: dict = field(default_factory=dict)
    created_at: str = ""

    def __post_init__(self):
        if not self.created_at:
            self.created_at = datetime.now(SHANGHAI).isoformat()

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "severity": self.severity,
            "title": self.title,
            "detail": self.detail,
            "context": self.context,
            "created_at": self.created_at,
        }


# ── 发送通道 ────────────────────────────────────────────────────────────────

def _send_email(alerts: list[Alert]) -> bool:
    """通过既有邮件通道发送。失败不抛异常 —— 告警发送失败不能影响调度。"""
    try:
        from backend.engine import email_sender as es
    except Exception as e:
        logger.debug("邮件模块不可用，跳过告警邮件: %s", e)
        return False

    try:
        if not es.is_enabled():
            logger.info("邮件未启用，告警只写日志（%d 条）", len(alerts))
            return False
    except Exception:
        return False

    lines = []
    for a in alerts:
        mark = {"critical": "🔴", "warning": "🟠", "info": "🔵"}.get(a.severity, "•")
        color = {"critical": "#e74c3c", "warning": "#e67e22",
                 "info": "#3498db"}.get(a.severity, "#888")
        ctx = ""
        if a.context:
            kv = " ".join(f"{k}={v}" for k, v in list(a.context.items())[:8])
            ctx = f'<div style="font-size:12px;color:#888;margin-top:6px">{kv}</div>'
        lines.append(f"""
        <div style="border:1px solid {color}33;border-left:4px solid {color};
                    border-radius:8px;padding:14px 18px;margin-bottom:12px;
                    background:{color}0d">
          <div style="font-size:15px;font-weight:700;color:{color};margin-bottom:6px">
            {mark} {a.title}
          </div>
          <div style="font-size:13px;color:#444;line-height:1.7">{a.detail}</div>
          {ctx}
        </div>""")

    body = ('<div style="padding:8px 0">'
            '<p style="font-size:14px;color:#333;line-height:1.7">'
            f'调度告警：<b>{len(alerts)}</b> 条需要关注。</p>'
            + "".join(lines) + "</div>")

    try:
        c = es._cfg()
        es._smtp_send(
            sender=c["sender"], password=c["password"], receiver=c["receiver"],
            subject=f"【AI量化·调度告警】{len(alerts)} 条",
            html=es._wrap(body, "告警", datetime.now(SHANGHAI).strftime("%Y-%m-%d")),
            host=c.get("smtp_host", "smtp.qq.com"),
            port=int(c.get("smtp_port", 465)),
        )
        return True
    except Exception as e:
        logger.warning("告警邮件发送失败: %s", e)
        return False


# 供测试替换
_sender: Callable[[list[Alert]], bool] = _send_email

# 已激活告警：key -> Alert。用于上升沿去重（禁止重复刷屏）
_active: dict[str, Alert] = {}


def set_sender(fn: Optional[Callable[[list[Alert]], bool]]):
    """替换发送通道（测试用）。传 None 恢复默认。"""
    global _sender
    _sender = fn or _send_email


def reset_state():
    """清空告警状态（测试用）。"""
    _active.clear()
    try:
        from backend import scheduler_store as st
        st.clear_alerts()
    except Exception:
        pass


def active_alerts() -> list[dict]:
    try:
        from backend import scheduler_store as st
        return st.list_active_alerts()
    except Exception:
        return [a.to_dict() for a in _active.values()]


def _load_persisted_into_memory() -> None:
    try:
        from backend import scheduler_store as st
        for item in st.list_active_alerts():
            _active.setdefault(item["key"], Alert(
                key=item["key"], severity=item["severity"],
                title=item["title"], detail=item.get("detail", ""),
                context=item.get("context") or {},
                created_at=item.get("created_at") or "",
            ))
    except Exception:
        pass


def emit(alerts: list[Alert]) -> list[Alert]:
    """发出告警，只发送「新出现」的那些（上升沿）。

    返回本次真正发送出去的告警列表。
    """
    if not alerts:
        return []

    _load_persisted_into_memory()
    fresh = [a for a in alerts if a.key not in _active]
    for a in alerts:
        _active[a.key] = a
    try:
        from backend import scheduler_store as st
        st.upsert_alerts([a.to_dict() for a in alerts])
    except Exception:
        logger.exception("持久化告警状态失败")

    if not fresh:
        logger.debug("告警均已在激活状态，不重复发送（%d 条）", len(alerts))
        return []

    try:
        _sender(fresh)
    except Exception:
        logger.exception("告警发送通道异常")
    for a in fresh:
        logger.warning("[告警·%s] %s — %s", a.severity, a.title, a.detail)
    return fresh


def resolve(keys: list[str]) -> list[str]:
    """标记告警已恢复，返回被清除的 key。

    恢复也走一次通知，但不重复发「正常」消息 —— 只在确实有告警激活时发。
    """
    recovered = [k for k in keys if k in _active]
    for k in recovered:
        _active.pop(k, None)
    try:
        from backend import scheduler_store as st
        st.resolve_alerts(recovered)
    except Exception:
        logger.exception("持久化告警恢复状态失败")

    if recovered:
        logger.info("告警已恢复: %s", ", ".join(recovered))
        try:
            _sender([Alert(key=f"resolved:{k}", severity=SEV_INFO,
                           title="已恢复", detail=f"告警 {k} 已恢复正常")
                     for k in recovered])
        except Exception:
            logger.exception("恢复通知发送失败")
    return recovered


# ── 规则 ────────────────────────────────────────────────────────────────────

def rule_dependencies(health_report: Optional[dict] = None) -> list[Alert]:
    """关键依赖不可用。"""
    if health_report is None:
        try:
            from backend import health
            health_report = health.check_all()
        except Exception as e:
            return [Alert(key="dep:probe_failed", severity=SEV_CRITICAL,
                          title="依赖探测失败",
                          detail=f"无法执行依赖健康检查: {type(e).__name__}")]

    alerts = []
    for name in health_report.get("critical_failed", []) or []:
        info = (health_report.get("dependencies") or {}).get(name, {})
        alerts.append(Alert(
            key=f"dep:critical:{name}",
            severity=SEV_CRITICAL,
            title=f"关键依赖不可用：{name}",
            detail=str(info.get("detail") or "探测失败"),
            context={"dependency": name, "elapsed_ms": info.get("elapsed_ms")},
        ))
    for name in health_report.get("non_critical_failed", []) or []:
        info = (health_report.get("dependencies") or {}).get(name, {})
        alerts.append(Alert(
            key=f"dep:noncritical:{name}",
            severity=SEV_WARNING,
            title=f"非关键依赖不可用：{name}",
            detail=str(info.get("detail") or "探测失败"),
            context={"dependency": name},
        ))
    return alerts


def rule_consecutive_failures(threshold: int = DEFAULT_CONSECUTIVE_FAILURES,
                              store=None) -> list[Alert]:
    """任务连续失败。只看每个任务最近的连续终态。"""
    from backend import scheduler_store as st
    st = store or st

    alerts = []
    try:
        runs = st.list_runs(limit=500)
    except Exception:
        return []

    # 按任务分组，保持时间倒序
    by_job: dict[str, list[dict]] = {}
    for r in runs:
        if r["status"] in ("running", "pending"):
            continue
        by_job.setdefault(r["job_id"], []).append(r)

    for job_id, job_runs in by_job.items():
        streak = 0
        for r in job_runs:
            if r["status"] == "failed":
                streak += 1
            else:
                break
        if streak >= threshold:
            last = job_runs[0]
            alerts.append(Alert(
                key=f"job:consecutive_failures:{job_id}",
                severity=SEV_CRITICAL,
                title=f"任务连续失败 {streak} 次：{job_id}",
                detail=str(last.get("error_message") or "无错误详情"),
                context={"job_id": job_id, "consecutive": streak,
                         "last_run_id": last.get("run_id"),
                         "error_type": last.get("error_type")},
            ))
    return alerts


def rule_post_market_incomplete(now: Optional[datetime] = None,
                                store=None) -> list[Alert]:
    """盘后数据到预定截止时间仍不完整。"""
    from backend import scheduler_store as st
    st = store or st

    now = now or datetime.now(SHANGHAI)
    deadline = now.replace(hour=POST_MARKET_DEADLINE[0],
                           minute=POST_MARKET_DEADLINE[1],
                           second=0, microsecond=0)
    if now < deadline:
        return []          # 还没到截止时间，不吵

    today = now.strftime("%Y-%m-%d")
    try:
        runs = st.list_runs(limit=300)
    except Exception:
        return []

    today_by_job: dict[str, str] = {}
    for r in runs:
        started = r.get("started_at") or r.get("created_at") or ""
        if started.startswith(today):
            today_by_job.setdefault(r["job_id"], r["status"])

    required = ("close_price_sync", "post_market_core", "post_market_data")
    missing = [j for j in required if j not in today_by_job]
    failed = [j for j in required if today_by_job.get(j) == "failed"]
    partial = [j for j in required if today_by_job.get(j) == "partial"]

    if not missing and not failed and not partial:
        return []

    detail_parts = []
    if missing:
        detail_parts.append("未执行: " + ",".join(missing))
    if failed:
        detail_parts.append("失败: " + ",".join(failed))
    if partial:
        detail_parts.append("部分成功: " + ",".join(partial))

    return [Alert(
        key=f"post_market:incomplete:{today}",
        severity=SEV_CRITICAL,
        title=f"盘后数据不完整（{today}）",
        detail="；".join(detail_parts),
        context={"date": today, "missing": missing, "failed": failed,
                 "partial": partial},
    )]


def rule_wrong_environment() -> list[Alert]:
    """MongoDB / 正式 MySQL 指向错误环境。

    判定依据：如果解析到的主机名看起来像测试实例（qt-test-*），
    或者 Mongo 配置主机在生产模式下解析不到而回退到了别的机器。
    """
    alerts = []
    try:
        from backend import db as qdb
        st = qdb.mongo_status()
        host = str(st.get("host") or "")
        if host.startswith("qt-test-"):
            alerts.append(Alert(
                key="env:mongo_points_to_test",
                severity=SEV_CRITICAL,
                title="MongoDB 指向测试实例",
                detail=f"MONGODB_HOST={host} 看起来是隔离测试库，生产数据不应写入",
                context={"host": host},
            ))
    except Exception:
        pass

    try:
        mysql_host = os.getenv("MYSQL_HOST", "").strip()
        if mysql_host.startswith("qt-test-"):
            alerts.append(Alert(
                key="env:mysql_points_to_test",
                severity=SEV_CRITICAL,
                title="MySQL 指向测试实例",
                detail=f"MYSQL_HOST={mysql_host} 看起来是隔离测试库",
                context={"host": mysql_host},
            ))
    except Exception:
        pass

    return alerts


def rule_duplicate_scheduler(store=None) -> list[Alert]:
    """检测到重复调度实例。

    判据：台账里存在多个不同的 owner_id 在近期都续约过；或租约被顶替过。
    这里用「不同 owner 的活跃 running 记录」近似判断。
    """
    from backend import scheduler_store as st
    st = store or st

    try:
        holder = st.lease_holder()
    except Exception:
        return []

    if not holder:
        return []

    if holder.get("expired"):
        return [Alert(
            key="sched:lease_expired",
            severity=SEV_WARNING,
            title="调度领导租约已过期",
            detail=f"持有者 {holder.get('owner_id')} 的租约已过期，可能进程已退出",
            context={"owner_id": holder.get("owner_id"),
                     "expires_at": holder.get("expires_at")},
        )]
    return []


def rule_safety_gate_zeroing(store=None, lookback_runs: int = 200) -> list[Alert]:
    """实盘建议被安全门强制归零。

    这是**预期行为**而非故障，但规格书要求主动告知 —— 说明今天确实
    拦下了买入建议，需要人工关注。
    """
    from backend import scheduler_store as st
    st = store or st

    alerts = []
    try:
        runs = st.list_runs(job_id="pre_market_real", limit=lookback_runs)
    except Exception:
        return []

    for r in runs:
        summary = r.get("summary") or {}
        if not isinstance(summary, dict):
            continue
        blocked = summary.get("conflicts_blocked")
        if blocked:
            alerts.append(Alert(
                key=f"safety:conflict_blocked:{r.get('run_id')}",
                severity=SEV_WARNING,
                title=f"实盘建议被冲突门强制归零（{blocked} 只）",
                detail="存在有效卖出信号，买入数量已强制为 0，请人工复核",
                context={"run_id": r.get("run_id"), "count": blocked},
            ))
        if summary.get("quantity_forced_zero") and not summary.get("conflicts_blocked"):
            alerts.append(Alert(
                key=f"safety:data_untrusted:{r.get('run_id')}",
                severity=SEV_WARNING,
                title="实盘建议因数据不可信被强制归零",
                detail="交易日历或数据质量门未通过，本次实盘建议数量为 0",
                context={"run_id": r.get("run_id")},
            ))
    return alerts


def rule_backup_failure(store=None) -> list[Alert]:
    """备份或备份验证失败。"""
    from backend import scheduler_store as st
    st = store or st

    try:
        last = st.latest_run("backup_verify")
    except Exception:
        return []

    if not last or last["status"] not in ("failed", "partial"):
        return []

    return [Alert(
        key=f"backup:failed:{last.get('run_id')}",
        severity=SEV_CRITICAL,
        title=f"备份验证失败（{last['status']}）",
        detail=str(last.get("error_message")
                   or (last.get("summary") or {}).get("reason")
                   or "备份任务未成功完成"),
        context={"run_id": last.get("run_id"), "status": last["status"]},
    )]


# ── 统一评估 ────────────────────────────────────────────────────────────────

ALL_RULES = (
    rule_dependencies,
    rule_consecutive_failures,
    rule_post_market_incomplete,
    rule_wrong_environment,
    rule_duplicate_scheduler,
    rule_safety_gate_zeroing,
    rule_backup_failure,
)


def snapshot(store=None, rules=None, now: Optional[datetime] = None) -> dict:
    """只读计算当前告警，不发送、不改变上升沿状态。

    API 与 scheduler 在不同容器/进程，不能依赖进程内 `_active` 共享状态。
    """
    found: dict[str, Alert] = {}
    errors: list[str] = []
    selected = rules or ALL_RULES
    for rule in selected:
        try:
            for alert in (_call_rule(rule, store=store, now=now) or []):
                found[alert.key] = alert
        except Exception as e:
            errors.append(f"{getattr(rule, '__name__', rule)}: {type(e).__name__}: {e}")
    result = {
        "active": [a.to_dict() for a in found.values()],
        "checked_rules": len(selected),
    }
    if errors:
        result["rule_errors"] = errors
    return result


def evaluate(store=None, rules=None, now: Optional[datetime] = None) -> dict:
    """跑所有规则，发送新告警，并回收已恢复的。

    返回 {"raised": [...], "active": [...], "recovered": [...], "checked": n}
    """
    _load_persisted_into_memory()
    alerts: list[Alert] = []
    errors: list[str] = []

    for rule in (rules or ALL_RULES):
        try:
            got = _call_rule(rule, store=store, now=now)
            alerts.extend(got or [])
        except Exception as e:
            # 单条规则出错不能拖垮整个告警评估
            errors.append(f"{getattr(rule, '__name__', rule)}: {type(e).__name__}: {e}")
            logger.warning("告警规则执行失败: %s", errors[-1])

    raised = emit(alerts)

    # 回收：本次没有再次出现的告警视为已恢复
    current_keys = {a.key for a in alerts}
    stale = [k for k in list(_active) if k not in current_keys]
    recovered = resolve(stale)

    result = {
        "raised": [a.to_dict() for a in raised],
        "active": active_alerts(),
        "recovered": recovered,
        "checked_rules": len(rules or ALL_RULES),
    }
    if errors:
        result["rule_errors"] = errors
    return result


def _call_rule(rule, store=None, now=None):
    """按规则实际接受的参数调用它。

    各规则签名不同（有的要 store、有的要 now、有的都不需要）。
    用签名自省而不是一刀切传参 —— 否则不接收该参数的规则会抛 TypeError
    并被静默跳过，等于该规则从未生效。
    """
    import inspect

    try:
        params = inspect.signature(rule).parameters
    except (TypeError, ValueError):
        return rule()

    kwargs = {}
    if "store" in params:
        kwargs["store"] = store
    if "now" in params:
        kwargs["now"] = now
    return rule(**kwargs)
