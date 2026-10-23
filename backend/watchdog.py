"""宿主侧节拍看门狗：检查「该发生的事」有没有真的发生。

为什么需要它
────────────
进程内的告警循环（`alerts.evaluate`）只能发现**它自己还活着时**的问题。
如果调度器的 APScheduler 线程意外停摆、领导租约却还握在手里，
`/health/ready` 依然全绿、页面照常打开、告警中心一条都没有 ——
直到用户发现「今天怎么没收到邮件」。

这类故障 2026-10 已经出现过两次（选股零候选 5 个交易日没人知道、
备份停跑 34 天没人知道），共同点都是：**没有任何人在看「该发生的事有没有发生」**。

本模块只做判定与投递，不常驻、不建线程。由宿主 cron 每 20 分钟调一次：

    docker exec -w /app quant-backend python -m backend.watchdog --check

判据（只看节拍，不看细节）
────────────────────────
1. 依赖：`health.check_all()` 的 status 不是 ok
2. 盘前：交易日 09:45 之后，`pre_market_real` 今天必须有运行记录且不是 failed
3. 盘中：交易日的盘中时段，最近一次 `intraday_sync_*` 的成功运行不超过 30 分钟

非交易日不判 2、3（也**不解析**它们的告警）—— 说不清的时段就不要动状态，
否则周五的失败会在周六被一条假的「已恢复」盖掉。
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone

SHANGHAI = timezone(timedelta(hours=8))

# ── 阈值（改这里就够） ────────────────────────────────────────────────────────

PRE_MARKET_DEADLINE = (9, 45)      # 这个点之后还没有盘前实盘运行就算异常
INTRADAY_STALE_MIN = 30            # 盘中同步超过这么久没成功就算停摆
INTRADAY_WINDOWS = ((9, 35, 11, 35), (13, 5, 15, 5))   # 上午/下午两个时段
POST_MARKET_DEADLINE = (16, 30)    # 这个点之后还没有盘后数据任务就算异常
# 盘后链路的三个任务：收盘价（结算/估值靠它）→ 结算与当日盈亏 → 新闻/指标/筹码。
# 只盯最后一个是不够的：core 失败了 data 仍可能成功，而 core 管的是钱。
POST_MARKET_JOBS = ("close_price_sync", "post_market_core", "post_market_data")

KEY_HEALTH = "watchdog:health_degraded"
KEY_PRE_MISSING = "watchdog:pre_market_missing"
KEY_PRE_FAILED = "watchdog:pre_market_failed"
KEY_INTRADAY = "watchdog:intraday_stale"
KEY_POST_MARKET = "watchdog:post_market_missing"
KEY_REGIME = "watchdog:regime_degraded"

_LAST_CHECK = "data/watchdog_last_check.json"


def _now(now: datetime | None = None) -> datetime:
    return now or datetime.now(SHANGHAI)


def _minutes_between(earlier: str, later: datetime) -> float | None:
    """两个 ISO 时间相差几分钟。解析不了返回 None（不猜）。"""
    if not earlier:
        return None
    try:
        dt = datetime.fromisoformat(str(earlier).replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        return (later.replace(tzinfo=None) - dt).total_seconds() / 60.0
    return (later - dt).total_seconds() / 60.0


def _is_trading_day(day) -> bool:
    """日历不可信时按工作日算 —— 看门狗宁可多看一眼，也不要静默。"""
    try:
        from backend.engine.trade_calendar import is_trading_day
        return bool(is_trading_day(day))
    except Exception:
        return day.weekday() < 5


def _in_intraday(now: datetime) -> bool:
    hm = (now.hour, now.minute)
    for h1, m1, h2, m2 in INTRADAY_WINDOWS:
        if (h1, m1) <= hm <= (h2, m2):
            return True
    return False


# ── 快照 ──────────────────────────────────────────────────────────────────────

def _runs_today(store, job_id: str, today: str, limit: int = 6) -> list[dict]:
    runs = store.list_runs(job_id=job_id, limit=limit) or []
    return [r for r in runs if str(r.get("started_at") or "")[:10] == today]


def take_snapshot(now: datetime | None = None, store=None) -> dict:
    """采集判定所需的事实。任何一项取不到就记成 None，不抛异常。"""
    now = _now(now)
    today = now.strftime("%Y-%m-%d")
    snap: dict = {
        "at": now.isoformat(timespec="seconds"),
        "trade_date": today,
        "weekday": now.weekday(),
        "trading_day": _is_trading_day(today),
        "health": None,
        "health_detail": "",
        "pre_market": None,
        "intraday": None,
        "post_market": None,
        "post_due": (now.hour, now.minute) >= POST_MARKET_DEADLINE,
    }
    try:
        from backend import health
        report = health.check_all()
        snap["health"] = report.get("status")
        bad = list(report.get("critical_failed") or []) + \
            list(report.get("non_critical_failed") or [])
        snap["health_detail"] = ("失败项：" + "、".join(bad)) if bad else ""
    except Exception as e:                                   # pragma: no cover
        snap["health"] = "unknown"
        snap["health_detail"] = f"健康检查本身失败: {str(e)[:120]}"

    if store is None:
        from backend import scheduler_store as store_mod
        store = store_mod
    try:
        runs = _runs_today(store, "pre_market_real", today)
        if runs:
            latest = runs[0]
            snap["pre_market"] = {
                "status": latest.get("status"),
                "started_at": latest.get("started_at"),
            }
        else:
            snap["pre_market"] = {"status": None, "started_at": None}
    except Exception as e:
        snap["pre_market"] = {"error": str(e)[:120]}

    try:
        last_ok = None
        for job_id in ("intraday_sync_pm", "intraday_sync_am"):
            for r in _runs_today(store, job_id, today, limit=80):
                if r.get("status") != "succeeded":
                    continue
                done = r.get("finished_at") or r.get("started_at")
                if last_ok is None or str(done) > str(last_ok):
                    last_ok = done
        snap["intraday"] = {
            "last_ok_at": last_ok,
            "age_minutes": _minutes_between(last_ok, now) if last_ok else None,
        }
    except Exception as e:
        snap["intraday"] = {"error": str(e)[:120]}

    try:
        post = {}
        for job_id in POST_MARKET_JOBS:
            runs = _runs_today(store, job_id, today, limit=4)
            latest = runs[0] if runs else {}
            post[job_id] = {
                "status": latest.get("status"),
                "started_at": latest.get("started_at"),
            }
        snap["post_market"] = post
    except Exception as e:
        snap["post_market"] = {"error": str(e)[:120]}

    try:
        from backend.engine import market_regime
        reg = market_regime.get_regime() or {}
        snap["regime"] = {
            "regime": reg.get("regime"),
            "degraded": bool(reg.get("degraded")),
            "source": reg.get("source"),
            "reason": reg.get("reason"),
        }
    except Exception as e:
        snap["regime"] = {"error": str(e)[:120]}
    return snap


# ── 判定（纯函数，便于测试） ───────────────────────────────────────────────────

def evaluate(snap: dict) -> list[dict]:
    """把快照翻译成发现列表。每项 {key, severity, title, detail, context}。"""
    out: list[dict] = []
    at = str(snap.get("at") or "")

    status = snap.get("health")
    if status and status != "ok":
        out.append({
            "key": KEY_HEALTH,
            "severity": "warning" if status == "degraded" else "critical",
            "title": f"看门狗：依赖健康异常（{status}）",
            "detail": (f"{snap.get('health_detail') or '详见 /health/ready'}。"
                       "这条由宿主 cron 每 20 分钟探测一次，进程内告警循环可能已经不在运行。"),
            "context": {"status": status, "at": at},
        })

    if not snap.get("trading_day"):
        return out

    now_hm = None
    at_dt = None
    try:
        at_dt = datetime.fromisoformat(at)
        now_hm = (at_dt.hour, at_dt.minute)
    except Exception:
        now_hm = None
        at_dt = None

    pre = snap.get("pre_market") or {}
    overdue = now_hm is not None and now_hm >= PRE_MARKET_DEADLINE
    if overdue:
        if pre.get("error"):
            out.append({
                "key": KEY_PRE_MISSING,
                "severity": "warning",
                "title": "看门狗：盘前实盘任务状态查不到",
                "detail": f"读取运行台账失败：{pre['error']}",
                "context": {"at": at},
            })
        elif pre.get("status") is None:
            out.append({
                "key": KEY_PRE_MISSING,
                "severity": "critical",
                "title": "看门狗：今天没有盘前实盘任务",
                "detail": (f"交易日 {snap.get('trade_date')} 已过 09:45，"
                           "台账里没有 pre_market_real 的运行记录。"
                           "调度器可能没在跑，或领导租约卡住了 —— "
                           "页面会显示一切正常，这正是要盯的形态。"),
                "context": {"at": at},
            })
        elif pre.get("status") == "failed":
            out.append({
                "key": KEY_PRE_FAILED,
                "severity": "warning",
                "title": "看门狗：盘前实盘任务失败",
                "detail": f"pre_market_real 今天的状态是 failed（开始于 {pre.get('started_at')}）。",
                "context": {"at": at, "started_at": pre.get("started_at")},
            })

    intra = snap.get("intraday") or {}
    if at_dt is not None and _in_intraday(at_dt):
        age = intra.get("age_minutes")
        if intra.get("error"):
            out.append({
                "key": KEY_INTRADAY,
                "severity": "warning",
                "title": "看门狗：盘中同步状态查不到",
                "detail": f"读取盘中运行记录失败：{intra['error']}",
                "context": {"at": at},
            })
        elif age is None or age > INTRADAY_STALE_MIN:
            out.append({
                "key": KEY_INTRADAY,
                "severity": "warning",
                "title": "看门狗：盘中同步停摆",
                "detail": (f"盘中时段内最近一次成功的 intraday_sync 是 "
                           f"{(f'{age:.0f} 分钟前' if age is not None else '今天没有成功记录')}"
                           f"（阈值 {INTRADAY_STALE_MIN} 分钟）。"),
                "context": {"at": at, "age_minutes": age},
            })

    # 大盘择时降级：指数数据不足时 regime 为「未知」—— 防御判断（跌破均线/
    # 深回撤）全部失效。仓位已被压到中性档（不是满仓），但「今天到底该不该买」
    # 这个判断仍然缺席，必须有人知道。
    reg = snap.get("regime") or {}
    if reg.get("degraded"):
        out.append({
            "key": KEY_REGIME,
            "severity": "warning",
            "title": "看门狗：大盘择时降级（不做大盘过滤）",
            "detail": (f"指数数据不足，regime=未知（来源 {reg.get('source')}）："
                       f"{reg.get('reason') or '未说明'}。防御信号在这段时间不会生效，"
                       "买入不再受大盘限制（仓位已按中性档压到 "
                       f"{reg.get('position_scale')}）。"),
            "context": {"at": at, "source": reg.get("source")},
        })

    # 盘后链路：15:05 收盘价 → 15:15 结算 → 15:25 数据/新闻/指标/筹码。
    # 进程内规则 `post_market:incomplete:*` 只在 17:30 之后才判，而且调度器自己
    # 挂了就没人判 —— 宿主 cron 必须覆盖到这个时段（`*/20 8-17`）。
    post = snap.get("post_market") or {}
    if snap.get("post_due") and post:
        if post.get("error"):
            out.append({
                "key": KEY_POST_MARKET,
                "severity": "warning",
                "title": "看门狗：盘后数据任务状态查不到",
                "detail": f"读取运行台账失败：{post['error']}",
                "context": {"at": at},
            })
        else:
            missing = [j for j in POST_MARKET_JOBS
                       if (post.get(j) or {}).get("status") is None]
            failed = [j for j in POST_MARKET_JOBS
                      if (post.get(j) or {}).get("status") == "failed"]
            deadline = f"{POST_MARKET_DEADLINE[0]:02d}:{POST_MARKET_DEADLINE[1]:02d}"
            if missing:
                out.append({
                    "key": KEY_POST_MARKET,
                    "severity": "critical",
                    "title": "看门狗：今天没有盘后数据任务",
                    "detail": (f"交易日 {snap.get('trade_date')} 已过 {deadline}，"
                               f"台账里没有这些任务的运行记录：{'、'.join(missing)}。"
                               "收盘价/结算/新闻/指标/筹码这一天都没写进库，"
                               "第二天的选股与因子会建立在旧数据上。"),
                    "context": {"at": at, "missing": missing},
                })
            elif failed:
                out.append({
                    "key": KEY_POST_MARKET,
                    "severity": "warning",
                    "title": "看门狗：盘后数据任务失败",
                    "detail": (f"这些任务今天的状态是 failed：{'、'.join(failed)}"
                               f"（开始于 {post.get(failed[0], {}).get('started_at')}），"
                               "详情见任务中心。"),
                    "context": {"at": at, "failed": failed},
                })
    return out


# ── 执行 ──────────────────────────────────────────────────────────────────────

def evaluated_keys(snap: dict) -> set[str]:
    """本次实际评估过的 key。只有它们才允许被 resolve ——

    非交易日不评估盘前/盘中，于是也不能解析它们的告警：说不清的时段不要动状态。
    """
    keys = {KEY_HEALTH}
    if snap.get("trading_day"):
        keys |= {KEY_PRE_MISSING, KEY_PRE_FAILED, KEY_INTRADAY, KEY_REGIME}
        if snap.get("post_due"):
            keys.add(KEY_POST_MARKET)
    return keys


def run_check(now: datetime | None = None, store=None, emit=None, resolve=None) -> dict:
    snap = take_snapshot(now, store=store)
    findings = evaluate(snap)
    keys = evaluated_keys(snap)

    from backend.alerts import Alert, SEV_CRITICAL, SEV_WARNING
    if emit is None or resolve is None:
        from backend import alerts as alerts_mod
        emit = emit or alerts_mod.emit
        resolve = resolve or alerts_mod.resolve

    alerts = [Alert(key=f["key"],
                    severity=SEV_CRITICAL if f["severity"] == "critical" else SEV_WARNING,
                    title=f["title"],
                    detail=f["detail"],
                    context=f.get("context") or {})
              for f in findings]
    emitted = []
    if alerts:
        try:
            emitted = emit(alerts) or []
        except Exception as e:
            print(f"告警投递失败: {e}", file=sys.stderr)

    resolved = []
    stale = sorted(keys - {f["key"] for f in findings})
    if stale:
        try:
            resolved = resolve(stale) or []
        except Exception as e:
            print(f"告警恢复失败: {e}", file=sys.stderr)

    result = {
        "at": snap.get("at"),
        "trading_day": snap.get("trading_day"),
        "findings": [f["key"] for f in findings],
        "emitted": [getattr(a, "key", str(a)) for a in emitted],
        "resolved": list(resolved),
        "snapshot": snap,
    }
    _remember(result)
    return result


def _remember(result: dict) -> None:
    """留一份最近检查结果，方便人肉排查（失败不影响主流程）。

    路径可用 `WATCHDOG_STATE_PATH` 覆盖：测试套件会构造任意日期的快照，
    写进 `data/` 会让人以为真有一次未来时间的检查。
    """
    try:
        from pathlib import Path
        path = Path(os.getenv("WATCHDOG_STATE_PATH") or _LAST_CHECK)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({k: v for k, v in result.items()
                                    if k != "snapshot"}, ensure_ascii=False,
                                   indent=2), encoding="utf-8")
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in argv
    dry = "--dry-run" in argv
    if dry:
        snap = take_snapshot()
        findings = evaluate(snap)
        print(json.dumps({"snapshot": snap, "findings": findings},
                         ensure_ascii=False, indent=2, default=str))
        return 0
    if want_json:
        print(json.dumps(take_snapshot(), ensure_ascii=False, indent=2, default=str))
        return 0
    result = run_check()
    print(f"[{result['at']}] 交易日={result['trading_day']} "
          f"发现={result['findings'] or '无'} 新增告警={result['emitted'] or '无'} "
          f"已恢复={result['resolved'] or '无'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
