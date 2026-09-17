"""管理写接口认证与授权（规格书 §7）。

设计要点（逐条对应规格书）：
- **默认关闭**：`SCHEDULER_ADMIN_API=false` → 所有写接口 403（§7.1）；
- **开启但认证配置无效**：返回 503 且健康检查标为关键失败 —— 
  **绝不**以「认证未配置」为由退化成无认证放行（§7.1）；
- Bearer Token，服务端只存 SHA-256，用 `secrets.compare_digest` 常量时间比较（§7.2）；
- 只接受 `Authorization: Bearer <token>`，拒绝 query/URL 里的 token（§7.2）；
- 连续失败限速；响应不暴露「差几个字符」（§7.2）；
- 权限边界：只允许启停任务与白名单任务的 dry_run（§7.4）；
- 每次写操作留审计：时间/动作/job_id/结果/IP/Token 指纹/理由/run_id（§7.5）。

原始 Token 绝不写入 Git、SQLite、日志、健康响应、错误响应或运行台账。
"""
import hashlib
import hmac
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)
SHANGHAI = timezone(timedelta(hours=8))

# 手动任务白名单（§7.4）。后端必须校验，不得只依赖前端隐藏按钮。
MANUAL_SAFE_JOBS = (
    "calendar_refresh",
    "dependency_preflight",
    "daily_report",
    "backup_verify",
    "signal_review",
    "portfolio_review",
    "post_market_data",
    "chip_monthly_check",
    "weekly_report",
)
# 明确排除在手动触发之外的（有副作用/时效性强/执行昂贵）
MANUAL_BLOCKED_JOBS = (
    "pre_market_sim",     # 会产生模拟成交
    "pre_market_real",    # 实盘分析，只应由调度器在正确时点触发
    "intraday_sync_am",
    "intraday_sync_pm",
    "close_price_sync",
    "post_market_core",   # 写账本结算
    "nightly_backtest",   # 资源重，仅调度
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

# 认证失败限速：窗口内失败次数上限
RATE_LIMIT_WINDOW_SECONDS = 60
RATE_LIMIT_MAX_FAILURES = 5
RATE_LIMIT_LOCKOUT_SECONDS = 300

# 结果码
AUTH_OK = "ok"
AUTH_DISABLED = "disabled"
AUTH_MISCONFIGURED = "misconfigured"
AUTH_MISSING = "missing"
AUTH_INVALID = "invalid"
AUTH_RATE_LIMITED = "rate_limited"
AUTH_NOT_ALLOWED_JOB = "job_not_allowed"


def admin_api_enabled() -> bool:
    """写接口总开关。默认 false（§7.1）。"""
    return os.getenv("SCHEDULER_ADMIN_API", "false").strip().lower() in \
        ("1", "true", "yes", "on")


def configured_token_hash() -> str | None:
    """配置的 Token SHA-256（小写十六进制）。未配置或格式错误返回 None。"""
    raw = os.getenv("SCHEDULER_ADMIN_TOKEN_SHA256", "").strip().lower()
    if not raw or not _SHA256_RE.match(raw):
        return None
    return raw


def auth_configured() -> bool:
    return configured_token_hash() is not None


def token_fingerprint(token_hash: str) -> str:
    """Token 指纹：哈希前 12 位。用于审计，不可反推原始 Token（§7.5）。"""
    return (token_hash or "")[:12]


def hash_token(token: str) -> str:
    """对请求 Token 做 SHA-256。"""
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def verify_token(token: str, expected_hash: str) -> bool:
    """常量时间比较，避免时序侧信道（§7.2）。"""
    if not token or not expected_hash:
        return False
    try:
        return hmac.compare_digest(hash_token(token), expected_hash)
    except Exception:
        return False


def extract_bearer(header_value: str | None) -> str | None:
    """只从 Authorization: Bearer 取 Token。

    明确拒绝把 token 放在 query/URL 里（§7.2）—— 调用方根本不传 query，
    因此这里只认 header。
    """
    if not header_value:
        return None
    parts = header_value.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


# ── 限速 ────────────────────────────────────────────────────────────────────

class _RateLimiter:
    """按来源 IP 的失败计数限速（§7.2：连续认证失败必须限速）。

    线程安全；只影响写接口，不影响只读接口。
    """

    def __init__(self, max_failures: int = RATE_LIMIT_MAX_FAILURES,
                 window: int = RATE_LIMIT_WINDOW_SECONDS,
                 lockout: int = RATE_LIMIT_LOCKOUT_SECONDS):
        self.max_failures = max_failures
        self.window = window
        self.lockout = lockout
        self._failures: dict[str, list[float]] = {}
        self._locked_until: dict[str, float] = {}
        self._lock = threading.Lock()

    def is_locked(self, key: str) -> bool:
        now = time.time()
        with self._lock:
            until = self._locked_until.get(key)
            if until is None:
                return False
            if until <= now:
                self._locked_until.pop(key, None)
                self._failures.pop(key, None)
                return False
            return True

    def record_failure(self, key: str) -> None:
        now = time.time()
        with self._lock:
            hits = [t for t in self._failures.get(key, [])
                    if now - t < self.window]
            hits.append(now)
            self._failures[key] = hits
            if len(hits) >= self.max_failures:
                self._locked_until[key] = now + self.lockout
                logger.warning("管理接口认证失败过多，已锁定来源 %s（%ds）",
                               _mask_ip(key), self.lockout)

    def record_success(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)
            self._locked_until.pop(key, None)

    def retry_after(self, key: str) -> int:
        with self._lock:
            until = self._locked_until.get(key)
            return max(0, int(until - time.time())) if until else 0

    def reset(self) -> None:
        with self._lock:
            self._failures.clear()
            self._locked_until.clear()


_limiter = _RateLimiter()


def get_rate_limiter() -> _RateLimiter:
    return _limiter


def _mask_ip(ip: str) -> str:
    """审计用：IPv4 掩掉最后一段，IPv6 截断。"""
    ip = str(ip or "unknown")
    if ":" in ip:
        return ip[:16] + "…" if len(ip) > 16 else ip
    parts = ip.split(".")
    if len(parts) == 4:
        return ".".join(parts[:3] + ["x"])
    return ip[:24]


def client_ip(request, trust_proxy: bool = False) -> str:
    """来源 IP。

    只信任**明确配置**的反向代理（§7.5）—— 默认不看 X-Forwarded-For，
    否则任何人都能伪造来源绕过限速。
    """
    if trust_proxy:
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            return fwd.split(",")[0].strip()[:64]
    return getattr(getattr(request, "client", None), "host", "unknown") or "unknown"


def trust_proxy_enabled() -> bool:
    return os.getenv("SCHEDULER_TRUST_PROXY", "false").strip().lower() in \
        ("1", "true", "yes", "on")


# ── 授权决策 ────────────────────────────────────────────────────────────────

@dataclass
class AuthDecision:
    """认证/授权结果。"""
    code: str
    http_status: int
    detail: str = ""
    fingerprint: str = ""
    subject_ip: str = ""
    retry_after: int = 0

    @property
    def allowed(self) -> bool:
        return self.code == AUTH_OK


def check_auth(request, job_id: str | None = None,
               action: str = "write") -> AuthDecision:
    """对一次管理写请求做完整判定。

    顺序很重要：关闭 → 403；配置坏 → 503；限速 → 429；
    无/错 Token → 401；非白名单任务 → 403。
    """
    ip = client_ip(request, trust_proxy=trust_proxy_enabled())
    masked = _mask_ip(ip)

    # 1) 总开关关闭 → 403（§7.1）
    if not admin_api_enabled():
        return AuthDecision(
            code=AUTH_DISABLED, http_status=403, subject_ip=masked,
            detail="写操作接口未启用。请在服务器本机使用 CLI："
                   "python -m backend.jobs run <job_id> --dry-run")

    # 2) 开启但认证未配置/配置坏 → 503，绝不放行（§7.1）
    expected = configured_token_hash()
    if expected is None:
        raw = os.getenv("SCHEDULER_ADMIN_TOKEN_SHA256", "")
        why = ("SCHEDULER_ADMIN_TOKEN_SHA256 未设置"
               if not raw.strip() else
               "SCHEDULER_ADMIN_TOKEN_SHA256 格式非法（需 64 位小写十六进制）")
        logger.error("管理 API 已开启但认证配置无效: %s", why)
        return AuthDecision(
            code=AUTH_MISCONFIGURED, http_status=503, subject_ip=masked,
            detail=f"管理接口认证未正确配置（{why}）。"
                   "为避免无认证访问，写接口已拒绝服务。")

    # 3) 限速（§7.2）
    if _limiter.is_locked(masked):
        retry = _limiter.retry_after(masked)
        return AuthDecision(
            code=AUTH_RATE_LIMITED, http_status=429, subject_ip=masked,
            retry_after=retry,
            detail="认证失败次数过多，请稍后再试")

    # 4) Token 校验（§7.2）
    token = extract_bearer(request.headers.get("authorization"))
    if token is None:
        _limiter.record_failure(masked)
        return AuthDecision(
            code=AUTH_MISSING, http_status=401, subject_ip=masked,
            detail="缺少 Authorization: Bearer <token> 请求头")

    if not verify_token(token, expected):
        _limiter.record_failure(masked)
        # 不回显任何「哪里不对」的信息（§7.2）
        return AuthDecision(
            code=AUTH_INVALID, http_status=401, subject_ip=masked,
            detail="认证失败")

    _limiter.record_success(masked)

    # 5) 任务白名单（§7.4）
    if job_id is not None and action == "run":
        if job_id in MANUAL_BLOCKED_JOBS:
            return AuthDecision(
                code=AUTH_NOT_ALLOWED_JOB, http_status=403, subject_ip=masked,
                fingerprint=token_fingerprint(expected),
                detail=f"任务 {job_id} 不允许手动触发（仅由调度器按计划执行）")
        if job_id not in MANUAL_SAFE_JOBS:
            return AuthDecision(
                code=AUTH_NOT_ALLOWED_JOB, http_status=403, subject_ip=masked,
                fingerprint=token_fingerprint(expected),
                detail=f"任务 {job_id} 不在手动触发白名单中")

    return AuthDecision(code=AUTH_OK, http_status=200,
                        fingerprint=token_fingerprint(expected),
                        subject_ip=masked)


def auth_health() -> dict:
    """给 `/health/ready` 用的认证配置健康状态。

    开启但配置无效 → critical（§7.1：配置健康检查标为关键失败）。
    """
    enabled = admin_api_enabled()
    configured = auth_configured()
    if not enabled:
        return {"ok": True, "critical": False, "enabled": False,
                "detail": "管理写接口已关闭（默认）"}
    if not configured:
        return {"ok": False, "critical": True, "enabled": True,
                "detail": "SCHEDULER_ADMIN_API=true 但 Token 哈希未配置或格式非法"}
    return {"ok": True, "critical": True, "enabled": True,
            "fingerprint": token_fingerprint(configured_token_hash() or ""),
            "detail": "管理写接口已启用且认证已配置"}


# ── 审计（§7.5）─────────────────────────────────────────────────────────────

def record_audit(action: str, job_id: str | None, result: str,
                 decision: AuthDecision, reason: str = "",
                 run_id: str | None = None, store=None) -> None:
    """写一条管理操作审计。

    记录：时间、动作、job_id、结果、来源 IP、Token 指纹、理由、run_id。
    **不记录** Token、密码、连接串或完整请求头。
    """
    entry = {
        "at": datetime.now(SHANGHAI).isoformat(),
        "action": str(action)[:40],
        "job_id": str(job_id)[:64] if job_id else None,
        "result": str(result)[:40],
        "code": decision.code,
        "source_ip": decision.subject_ip,
        "token_fingerprint": decision.fingerprint or None,
        "reason": str(reason)[:200] if reason else None,
        "run_id": run_id,
    }

    logger.info("[审计] action=%s job=%s result=%s ip=%s fp=%s run=%s",
                entry["action"], entry["job_id"], entry["result"],
                entry["source_ip"], entry["token_fingerprint"], entry["run_id"])

    try:
        from backend import scheduler_store as st
        (store or st).log_event(
            run_id=run_id, job_id=job_id, stage=f"admin:{action}",
            message=(f"result={entry['result']} ip={entry['source_ip']} "
                     f"fp={entry['token_fingerprint']} reason={entry['reason']}"),
            level="info" if result in ("ok", "succeeded") else "warning",
            mode="admin",
        )
    except Exception as e:
        logger.warning("写管理审计失败: %s", e)


def reset_rate_limiter() -> None:
    """测试用。"""
    _limiter.reset()
