"""调度告警（规格书 §10.3）。

**只在以下场景主动告警**：
- 关键依赖不可用；
- 任务连续失败；
- 盘后数据到预定截止时间仍不完整；
- MongoDB / 正式 MySQL 指向错误环境；
- 检测到重复调度实例；
- 实盘建议被安全门强制归零；
- 备份或备份验证失败；
- 选股连续零候选（过滤链把整个市场砍光时必须看得见，而不是只留一行日志）；
- 上游行情接口持续熔断（代理自己 degraded 时，依赖检查仍会报 ok）；
- 月度任务在当月执行窗口内始终没有成功运行（漏一次就是整月无覆盖）。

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

# 上游熔断的「持续」判据：同一接口连续 N 轮评估都在熔断才算数。
# 代理的熔断冷却只有 900 秒，一次失败就发信会变成噪音（规格书禁止闲聊式告警）。
BREAKER_STREAK_THRESHOLD = 3        # 3 × SCHEDULER_ALERT_INTERVAL(默认 300s) ≈ 15 分钟

# 进程内的熔断持续时间计数（只有领导实例在评估，不需要跨进程共享）
_breaker_streak: dict = {}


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

# 发送失败待重试：key -> (Alert, 已尝试次数)。
# 告警的唯一出口是邮件，发失败就丢等于「告警中心里红着、人却永远不知道」。
# 评估循环每 300 秒跑一次，正好当作重试节拍。
_pending_emails: dict[str, tuple[Alert, int]] = {}
MAX_EMAIL_ATTEMPTS = 5

# 哪些 key 是「规则产出的」——只有它们才允许由规则评估自动判定为已恢复。
#
# 反过来会出事：`screening:no_candidates:*`（选股零候选）和
# `email:daily_failed:*`（日报没发出去）是由业务代码直接 emit 的，规则集里
# 没有对应规则。评估循环每 5 分钟跑一次，如果无差别回收 `_active` 里所有
# 「本轮没出现」的 key，这些告警会在 5 分钟后自己「恢复」并给用户发一封
# 假的「已恢复」邮件 —— 看起来像自愈，其实故障一直在。
RULE_KEY_PREFIXES = ("dep:", "job:", "post_market:", "env:", "sched:",
                     "safety:", "backup:", "upstream:", "alerts:rule_error:")


def _is_rule_key(key: str) -> bool:
    return any(str(key).startswith(p) for p in RULE_KEY_PREFIXES)


def _queue_emails(alerts: list[Alert]) -> None:
    for a in alerts:
        _pending_emails[a.key] = (a, 0)


def flush_pending_emails() -> int:
    """重发上一次失败的告警邮件，返回成功发出的条数。

    送不出去的告警会一直留在队列里，直到发成功或超过 `MAX_EMAIL_ATTEMPTS`
    次（超限打 ERROR 日志，避免一个坏配置把循环拖死）。
    """
    if not _pending_emails:
        return 0

    # 已经恢复的告警没必要再补发
    for key in [k for k in _pending_emails if k not in _active]:
        _pending_emails.pop(key, None)
    if not _pending_emails:
        return 0

    batch = [a for a, _attempts in _pending_emails.values()]
    try:
        ok = _sender(batch)
    except Exception:
        logger.exception("告警重发通道异常")
        ok = False

    if ok:
        logger.info("告警邮件重发成功（%d 条，第 %d 次尝试）",
                    len(batch), min(n for _a, n in _pending_emails.values()) + 1)
        for a in batch:
            _pending_emails.pop(a.key, None)
        return len(batch)

    for key, (alert, attempts) in list(_pending_emails.items()):
        attempts += 1
        if attempts >= MAX_EMAIL_ATTEMPTS:
            logger.error("告警邮件连续 %d 次发送失败，放弃补发：%s",
                         attempts, alert.title)
            _pending_emails.pop(key, None)
        else:
            _pending_emails[key] = (alert, attempts)
    return 0


def pending_email_count() -> int:
    """待补发的告警邮件条数（供健康检查/测试观察）。"""
    return len(_pending_emails)


def set_sender(fn: Optional[Callable[[list[Alert]], bool]]):
    """替换发送通道（测试用）。传 None 恢复默认。"""
    global _sender
    _sender = fn or _send_email


def reset_state():
    """清空告警状态（测试用）。"""
    _active.clear()
    _pending_emails.clear()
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

    flush_pending_emails()
    sent_fresh = False
    try:
        sent_fresh = bool(_sender(fresh))
    except Exception:
        logger.exception("告警发送通道异常")
    if not sent_fresh:
        _queue_emails(fresh)
        logger.warning("告警邮件未发出，已进入重试队列（%d 条待补发）",
                       pending_email_count())
    for a in fresh:
        logger.warning("[告警·%s] %s — %s", a.severity, a.title, a.detail)
    return fresh


def resolve(keys: list[str]) -> list[str]:
    """标记告警已恢复，返回被清除的 key。

    恢复也走一次通知，但不重复发「正常」消息 —— 只在确实有告警激活时发。

    不能用「本进程内存里有没有」当唯一判据：告警可能是别的进程、或上一次启动
    发出去的，那个进程内存里当然没有它。只看 `_active` 会让恢复变成静默空操作，
    面板上那条告警永远不消失（2026-10-23 实测：零候选告警由探活进程抛出，调度
    进程调 resolve 返回空列表、库里状态没变）。所以先按持久化状态对齐。
    """
    _load_persisted_into_memory()
    try:
        from backend import scheduler_store as st
        persisted = {a.get("key") for a in st.list_active_alerts()}
    except Exception:
        persisted = set()
    recovered = [k for k in keys if k in _active or k in persisted]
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


def _is_trading_day(day) -> Optional[bool]:
    """当天是否交易日。None = 日历不可信，调用方不要据此下结论。

    交易日历不可用时宁可继续报（漏报比误报更贵），所以这里不返回 False。
    """
    try:
        from backend.jobs import calendar_trusted, is_trading_day
        if not calendar_trusted():
            return None
        return bool(is_trading_day(day))
    except Exception:
        return None


def rule_post_market_incomplete(now: Optional[datetime] = None,
                                store=None) -> list[Alert]:
    """盘后数据到预定截止时间仍不完整。

    只在**交易日**判断。周末与节假日根本没有盘后任务，「没排期」不是
    「数据不完整」—— 2026-09-19 起这个规则在 16 个非交易日连续发 CRITICAL，
    这种噪音会训练人忽略告警本身（和日报周末误报 partial 是同一类错误）。
    """
    from backend import scheduler_store as st
    st = store or st

    now = now or datetime.now(SHANGHAI)
    deadline = now.replace(hour=POST_MARKET_DEADLINE[0],
                           minute=POST_MARKET_DEADLINE[1],
                           second=0, microsecond=0)
    if now < deadline:
        return []          # 还没到截止时间，不吵

    if _is_trading_day(now.date()) is False:
        return []          # 非交易日：盘后任务本来就不排期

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


def rule_daily_report_incomplete(now: Optional[datetime] = None,
                                 store=None) -> list[Alert]:
    """17:00 日报自己报 partial 时升一条告警。

    日报把结论写进台账就结束了：没有对外查询接口，partial 也不会触发
    `job:consecutive_failures`（那条只看 failed，且要连续 3 天）。结果就是
    「今天某个阶段没跑」这件事实，只有主动点开运行记录才看得到 —— 和前面
    修过的那些「证据生成了但没送到人手上」是同一类问题。
    """
    from backend import scheduler_store as st
    st = store or st

    now = now or datetime.now(SHANGHAI)
    if now.hour < 17 or (now.hour == 17 and now.minute < 30):
        return []          # 日报 17:00 跑，留 30 分钟余量避免误报

    today = now.strftime("%Y-%m-%d")
    try:
        runs = st.list_runs(job_id="daily_report", limit=5)
    except Exception:
        return []

    latest = None
    for r in runs:
        started = r.get("started_at") or r.get("created_at") or ""
        if started.startswith(today):
            latest = r
            break
    if latest is None:
        # 日报自己没跑：这一格之前是完全静音的（partial 至少还留了台账）。
        return [Alert(
            key="report:daily_incomplete",
            severity=SEV_CRITICAL,
            title="今日日报没有运行",
            detail="%s 17:00 的 daily_report 没有任何运行记录" % today,
            context={"date": today, "missing": ["daily_report"], "failed": []},
        )]
    if latest.get("status") == "failed":
        # 单日失败此前要等 job:consecutive_failures 连续 3 天才出声。
        return [Alert(
            key="report:daily_incomplete",
            severity=SEV_CRITICAL,
            title="今日日报运行失败",
            detail="%s 的 daily_report 状态 failed: %s" % (
                today, (latest.get("error") or "")[:200]),
            context={"date": today, "missing": [], "failed": ["daily_report"],
                     "run_id": latest.get("run_id")},
        )]
    if latest.get("status") != "partial":
        return []

    summary = latest.get("summary") or {}
    missing = summary.get("missing") or []
    failed = summary.get("failed") or []
    return [Alert(
        key="report:daily_incomplete",
        severity=SEV_WARNING,
        title="今日日报不完整：有阶段没跑或没跑成",
        detail="缺失阶段: %s；失败阶段: %s" % (
            "、".join(missing) or "无", "、".join(failed) or "无"),
        context={"date": today, "missing": missing, "failed": failed,
                 "run_id": latest.get("run_id")},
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


def _probe_upstream_breakers() -> dict:
    """问 akshare 代理：哪些上游接口正处于熔断状态。

    用的是我们自己用的同一个代理（`AKSHARE_API_URL`），不额外引入依赖。
    """
    base = os.getenv("AKSHARE_API_URL", "http://akshare-api:8079").rstrip("/")
    import json
    import urllib.request
    with urllib.request.urlopen(f"{base}/health", timeout=5) as resp:   # nosec B310
        body = json.loads((resp.read() or b"{}").decode("utf-8") or "{}")
    return body if isinstance(body, dict) else {}


def rule_upstream_breakers(probe=None) -> list[Alert]:
    """上游行情接口**持续**熔断（akshare 代理的 open_breakers）。

    为什么需要这条规则：熔断只是代理内部的降级策略，代理进程照样返回 200，
    `check_akshare` 照样通过 —— 于是「成交额整列归零 → 全市场选股零候选」
    这类事故只能靠人翻日志发现（2026-10-19 的教训）。
    这里按「连续 N 轮评估都在熔断」判持续，单次抖动不打扰人。
    """
    getter = probe or _probe_upstream_breakers
    try:
        body = getter() or {}
    except Exception as e:
        logger.debug("上游熔断探测失败（不影响其他告警规则）: %s", e)
        return []

    breakers = [str(b).strip() for b in (body.get("open_breakers") or [])
                if str(b).strip()]
    if not breakers:
        _breaker_streak.clear()
        return []

    seen = set(breakers)
    for name in list(_breaker_streak):
        if name not in seen:        # 已恢复的接口立刻清零，重新计数
            _breaker_streak.pop(name, None)

    alerts = []
    for name in breakers:
        streak = _breaker_streak.get(name, 0) + 1
        _breaker_streak[name] = streak
        if streak < BREAKER_STREAK_THRESHOLD:
            continue
        alerts.append(Alert(
            key=f"upstream:breaker:{name}",
            severity=SEV_WARNING,
            title=f"上游行情接口持续熔断：{name}",
            detail=(f"akshare 代理连续 {streak} 轮探测报告 {name} 处于熔断，"
                    "相关行情已降级到备源，成交额/成交量口径可能不完整。"
                    "先确认上游可用性，再相信任何「无信号 / 零候选」的结论。"),
            context={"endpoint": name, "streak": streak,
                     "proxy_status": str(body.get("status") or "")},
        ))
    return alerts


# 需要「本月至少成功一次」的月度任务。这类任务一个月只有一个执行窗口，
# 漏掉一次就是整月无覆盖，而台账里可能只有一条 skipped，没有任何失败信号。
MONTHLY_JOBS = ("chip_monthly_check",)


def rule_monthly_job_missed(store=None, now=None) -> list[Alert]:
    """月度任务过了当月首个交易日仍未成功运行（2026-10 chip 月检漏跑）。

    与 `Job.requires_first_trading_day` 是配套的：任务侧保证「首个交易日一定
    有机会跑」，这条规则保证「万一没跑，人要知道」。
    """
    from backend import jobs as jobs_mod
    from backend import scheduler_store as st
    st = store or st

    today = (now or datetime.now(SHANGHAI)).date()
    try:
        first = jobs_mod.first_trading_day_of_month(today.year, today.month)
    except Exception as e:
        logger.debug("当月首个交易日不可知（交易日历降级），跳过月检告警: %s", e)
        return []
    if not first or today <= first:
        return []       # 首个交易日当天 16:30 才执行，不算漏

    month = f"{today.year:04d}-{today.month:02d}"
    alerts = []
    for job_id in MONTHLY_JOBS:
        try:
            runs = st.list_runs(job_id=job_id, limit=50)
        except Exception:
            continue
        if any(r.get("status") == "succeeded"
               and str(r.get("started_at") or "").startswith(month)
               for r in runs):
            continue
        alerts.append(Alert(
            key=f"job:monthly_missed:{job_id}:{today.year:04d}{today.month:02d}",
            severity=SEV_WARNING,
            title=f"月度任务本月未成功运行：{job_id}",
            detail=(f"{month} 的首个交易日是 {first}，今天已是 {today}，"
                    f"{job_id} 本月仍没有一次成功运行。月度任务一个月只有一个"
                    "执行窗口，漏掉即整月无覆盖。"),
            context={"job_id": job_id, "first_trading_day": str(first),
                     "date": str(today)},
        ))
    return alerts


# ── 统一评估 ────────────────────────────────────────────────────────────────

ALL_RULES = (
    rule_dependencies,
    rule_consecutive_failures,
    rule_post_market_incomplete,
    rule_wrong_environment,
    rule_duplicate_scheduler,
    rule_safety_gate_zeroing,
    rule_backup_failure,
    rule_upstream_breakers,
    rule_monthly_job_missed,
    rule_daily_report_incomplete,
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
    flush_pending_emails()      # 上一轮没发出去的告警先补发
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
            # 规则自己坏掉也是一种故障：它本该发现的问题会永久沉默，
            # 所以把「规则执行失败」本身变成一条告警（下一轮恢复即自动消除）。
            alerts.append(Alert(
                key=f"alerts:rule_error:{getattr(rule, '__name__', rule)}",
                severity=SEV_WARNING,
                title=f"告警规则执行失败：{getattr(rule, '__name__', rule)}",
                detail=(f"规则 {getattr(rule, '__name__', rule)} 抛异常，"
                        f"它负责的那类故障目前无人看守：{errors[-1][:300]}"),
                context={"rule": getattr(rule, "__name__", str(rule))},
            ))

    raised = emit(alerts)

    # 回收：本次没有再次出现的**规则类**告警视为已恢复。
    # 业务代码直接 emit 的告警（选股零候选、日报没发出去）不归规则评估管，
    # 必须由 emit 它的地方显式 resolve（见 RULE_KEY_PREFIXES 的注释）。
    current_keys = {a.key for a in alerts}
    stale = [k for k in list(_active)
             if k not in current_keys and _is_rule_key(k)]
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
