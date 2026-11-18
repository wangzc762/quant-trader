"""周报生成（规格书 §9.6）。

要求：
- 汇总上一自然周最后一个已结算交易日之前的数据；
- 必须包含 10 项内容（见下方 `_build_payload`）；
- JSON 与 Markdown **由同一数据对象生成**（不能两个口径）；
- 默认存 `data/reports/weekly/YYYY-Www.*`；
- **不自动邮件发送**（除非用户另行配置并授权）；
- 本周缺少关键阶段 → `partial` 并列出缺失项，
  **不能因为 Markdown 文件生成成功就记 succeeded**。
"""
import json
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from backend.engine import recommendation_track as track

logger = logging.getLogger(__name__)
SHANGHAI = timezone(timedelta(hours=8))

# 周报必须覆盖的关键阶段（缺任一 → partial）
KEY_STAGES = (
    "close_price_sync",
    "post_market_core",
    "post_market_data",
    "signal_review",
)

# 醒目标识（§9.6 第 10 项）
DISCLAIMER = "本报告仅供研究参考，不构成投资建议，系统不会自动成交。"

# 推荐留痕台账的默认路径（仓库根下的 data/，与 track_job 写入位置一致）。
# 只读；测试用 `track_path` 参数或 patch 这个常量指到临时文件。
TRACK_PATH = Path(__file__).resolve().parents[2] / "data" / "recommendation_track.jsonl"

# 周报透传的周期统计字段，顺序即 payload 里每个周期 dict 的键序。
RECOMMENDATION_FIELDS = ("n", "mean_ret", "median_ret", "mean_excess",
                         "median_excess", "win_rate", "win_rate_excess")


def iso_week_of(day: date) -> str:
    y, w, _ = day.isocalendar()
    return f"{y}-W{w:02d}"


def iso_week_range(iso_week: str) -> tuple[date, date]:
    """`YYYY-Www` → (周一, 周日)。"""
    year, week = iso_week.split("-W")
    monday = date.fromisocalendar(int(year), int(week), 1)
    return monday, monday + timedelta(days=6)


def previous_iso_week(now: datetime | None = None) -> str:
    """上一自然周的 ISO 周标识。"""
    now = now or datetime.now(SHANGHAI)
    last_week_day = now.date() - timedelta(days=7)
    return iso_week_of(last_week_day)


def _collect_week_data(start: date, end: date, store=None,
                       backtest_store=None) -> dict:
    """采集一周内的任务运行、告警、回测与备份结果。"""
    from backend import scheduler_store as st
    st = store or st

    runs = []
    try:
        runs = st.list_runs(limit=1000)
    except Exception as e:
        logger.warning("读取运行记录失败: %s", e)

    in_week = []
    for r in runs:
        stamp = r.get("started_at") or r.get("created_at") or ""
        d = _parse_date(stamp)
        if d and start <= d <= end:
            in_week.append(r)

    # 1) 各状态计数
    counts = {"succeeded": 0, "partial": 0, "failed": 0, "skipped": 0,
              "running": 0, "pending": 0}
    per_job: dict[str, dict] = {}
    for r in in_week:
        status = r.get("status") or "unknown"
        counts[status] = counts.get(status, 0) + 1
        jid = r.get("job_id") or "?"
        entry = per_job.setdefault(jid, {"total": 0, "failed": 0,
                                         "max_duration_ms": 0, "last_status": None})
        entry["total"] += 1
        if status == "failed":
            entry["failed"] += 1
        dur = r.get("duration_ms") or 0
        entry["max_duration_ms"] = max(entry["max_duration_ms"], dur)
        entry["last_status"] = status

    # 2) 失败任务与最长耗时任务
    failed_jobs = sorted(j for j, v in per_job.items() if v["failed"] > 0)
    slowest = sorted(per_job.items(),
                     key=lambda kv: kv[1]["max_duration_ms"], reverse=True)[:5]
    slowest_list = [{"job_id": j, "max_duration_ms": v["max_duration_ms"]}
                    for j, v in slowest if v["max_duration_ms"] > 0]

    # 3) 告警
    try:
        from backend import alerts
        active_alerts = alerts.active_alerts()
    except Exception:
        active_alerts = []

    alert_events = []
    try:
        with st.get_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM scheduler_events WHERE stage LIKE 'alert%'"
                " ORDER BY id DESC LIMIT 200").fetchall()
        alert_events = [dict(r) for r in rows]
    except Exception:
        pass

    # 4) 备份结果
    backup = None
    try:
        backup = st.latest_run("backup_verify")
    except Exception:
        pass

    # 5) 回测
    backtests = []
    try:
        from backend.research import store as bt_store
        backtests = bt_store.list_backtests(limit=10)
    except Exception as e:
        logger.debug("读取回测记录失败: %s", e)

    # 6) 阶段完整性
    seen_jobs = {r.get("job_id") for r in in_week}
    missing_stages = [j for j in KEY_STAGES if j not in seen_jobs]

    return {
        "counts": counts,
        "per_job": per_job,
        "failed_jobs": failed_jobs,
        "slowest": slowest_list,
        "active_alerts": active_alerts,
        "alert_event_count": len(alert_events),
        "backup": {
            "status": backup.get("status") if backup else None,
            "finished_at": backup.get("finished_at") if backup else None,
        },
        "backtests": [{
            "backtest_id": b["backtest_id"],
            "strategy_version": b.get("strategy_version"),
            "as_of_date": b.get("as_of_date"),
            "status": b.get("status"),
            "summary": (b.get("summary") or {}),
        } for b in backtests[:5]],
        "missing_stages": missing_stages,
        "run_count": len(in_week),
    }


def _parse_date(stamp: str):
    try:
        return datetime.fromisoformat(str(stamp)[:19]).date()
    except (ValueError, TypeError):
        return None


def _brief_reports(st, start, end) -> dict:
    """模拟/实盘分析摘要 —— 明确两者不可混用（§9.6 第 4 项）。

    必须取「本周区间内」的最后一次运行，不能用 `latest_run`：周报在周六早上
    生成、报的是上一个完整周，那时最新一次运行已经是本周的了，落在区间之外，
    两个模式会永远显示「未运行」（2026-10-17 生成的 W41 就是这样，实际那周
    盘前任务每天都在跑）。
    """
    out = {"sim": None, "real": None,
           "note": "模拟与实盘账户口径不同，不可混用或相加。"}
    for mode, job_id in (("sim", "pre_market_sim"), ("real", "pre_market_real")):
        last = None
        try:
            for cand in st.list_runs(job_id=job_id, limit=200):
                stamp = _parse_date(cand.get("started_at")
                                    or cand.get("created_at") or "")
                if stamp and start <= stamp <= end:
                    last = cand          # 列表新→旧，第一个命中就是本周最后一次
                    break
        except Exception:
            last = None
        if not last:
            continue
        summary = last.get("summary") or {}
        out[mode] = {
            "status": last.get("status"),
            "finished_at": last.get("finished_at"),
            "execution_allowed": summary.get("execution_allowed", False),
            "calendar_trusted": summary.get("calendar_trusted"),
            "conflicts_blocked": summary.get("conflicts_blocked"),
            "quantity_forced_zero": summary.get("quantity_forced_zero"),
        }
    return out


def _day_in_range(day, start: date, end: date) -> bool:
    """``day`` 是否落在 ``[start, end]``；认不出来（含 ``None``）一律不算。"""
    try:
        parsed = date.fromisoformat(str(day)[:10])
    except (TypeError, ValueError):
        return False
    return start <= parsed <= end


def _track_periods(summary) -> list[int]:
    """``summarize()`` 结果里的持有期（升序；兼容 JSON 往返后的字符串键）。"""
    raw = summary.get("horizons") if isinstance(summary, dict) else None
    found = set()
    for item in raw or []:
        try:
            horizon = int(item)
        except (TypeError, ValueError):
            continue
        if horizon >= 1:
            found.add(horizon)
    return sorted(found)


def _track_block(start: date, end: date, track_path=None) -> dict | None:
    """本周的推荐留痕（**只读**台账）。没有可用数据时返回 ``None``。

    台账缺失 / 空 / 读挂了（含 ``load_track`` 抛错）都让整块消失，而不是返回
    空 dict：周报的 ``status`` 与 ``warnings`` 只由任务运行情况决定，旁路观测
    缺数据不能把一份完整的周报标成 partial。
    """
    try:
        rows, _skipped = track.load_track(
            TRACK_PATH if track_path is None else track_path)
        in_week = [row for row in rows
                   if isinstance(row, dict)
                   and _day_in_range(row.get("day"), start, end)]
        if not in_week:
            return None
        summary = track.summarize(in_week)
        horizons = {}
        for horizon in _track_periods(summary):
            cell = summary.get(horizon)
            if not isinstance(cell, dict):
                cell = summary.get(str(horizon))
            if not isinstance(cell, dict):
                continue
            kept = {key: cell[key] for key in RECOMMENDATION_FIELDS if key in cell}
            if kept:
                horizons[horizon] = kept
        if not horizons:
            return None
        return {"start": start.isoformat(), "end": end.isoformat(),
                "rows": len(in_week), "horizons": horizons}
    except Exception as e:  # noqa: BLE001 - 留痕是旁路，坏了不能拖垮周报
        logger.warning("读取推荐留痕失败: %s", e)
        return None


def build_payload(iso_week: str, store=None,
                  generated_at: datetime | None = None,
                  track_path=None) -> dict:
    """构造周报数据对象。JSON 与 Markdown 都由它生成（§9.6）。

    ``track_path`` 只覆盖推荐留痕台账的路径（测试用），不传就用 ``TRACK_PATH``。
    """
    from backend import scheduler_store as st
    st = store or st

    start, end = iso_week_range(iso_week)
    generated_at = generated_at or datetime.now(SHANGHAI)

    data = _collect_week_data(start, end, store=st)
    reports = _brief_reports(st, start, end)

    # 数据新鲜度
    freshness = {}
    for job_id in ("close_price_sync", "post_market_data"):
        try:
            last = st.latest_run(job_id)
            freshness[job_id] = last.get("finished_at") if last else None
        except Exception:
            freshness[job_id] = None

    # 策略版本
    strategy_version = None
    try:
        from backend.research import strategy_version as sv
        strategy_version = sv.version_id()
    except Exception:
        pass

    missing = list(data["missing_stages"])
    status = "partial" if missing else "succeeded"
    if data["counts"].get("failed"):
        status = "partial"

    warnings = []
    if missing:
        warnings.append("本周缺少关键阶段: " + ", ".join(missing))
    if data["counts"].get("failed"):
        warnings.append(f"本周有 {data['counts']['failed']} 次任务失败")
    if data["active_alerts"]:
        warnings.append(f"仍有 {len(data['active_alerts'])} 条告警未恢复")

    summary = {
        "week": iso_week,
        "range": {"start": start.isoformat(), "end": end.isoformat()},
        "counts": data["counts"],
        "failed_jobs": data["failed_jobs"],
        "missing_stages": missing,
        "active_alert_count": len(data["active_alerts"]),
        "backup_status": data["backup"]["status"],
        "strategy_version": strategy_version,
        "backtest_count": len(data["backtests"]),
    }

    payload = {
        "report_type": "weekly",
        "iso_week": iso_week,
        "generated_at": generated_at.isoformat(),
        "status": status,
        "disclaimer": DISCLAIMER,
        "summary": summary,
        "task_statistics": {
            "counts": data["counts"],
            "per_job": data["per_job"],
            "failed_jobs": data["failed_jobs"],
            "slowest_jobs": data["slowest"],
            "total_runs": data["run_count"],
        },
        "data_freshness": freshness,
        "accounts": reports,
        "signals": _signal_stats(st, start, end),
        "backtests": data["backtests"],
        "alerts": {
            "active": data["active_alerts"],
            "active_count": len(data["active_alerts"]),
        },
        "backup": data["backup"],
        "environment": {
            "strategy_version": strategy_version,
            "generated_at": generated_at.isoformat(),
        },
        "warnings": warnings,
    }

    # 推荐留痕追加在末尾：没有数据时连键都不出现，既有键序一个不动。
    block = _track_block(start, end, track_path)
    if block is not None:
        payload["recommendations"] = block
    return payload


def _signal_stats(st, start: date, end: date) -> dict:
    """候选、卖出信号、冲突归零数量（§9.6 第 5 项）。"""
    out = {"candidates": None, "sell_signals": None, "conflicts_blocked": 0}
    try:
        last = st.latest_run("pre_market_real") or st.latest_run("pre_market_sim")
        if last:
            summary = last.get("summary") or {}
            out["conflicts_blocked"] = summary.get("conflicts_blocked") or 0
    except Exception:
        pass
    try:
        db = None
        from backend.db import get_db
        db = get_db()
        if db is not None:
            doc = db["screening_results"].find_one(
                {}, sort=[("screened_at", -1)],
                projection={"candidates": 1, "screened_at": 1})
            if doc:
                out["candidates"] = len(doc.get("candidates") or [])
    except Exception:
        pass
    return out


# ── Markdown 渲染（同一数据对象）────────────────────────────────────────────

def _track_number(value) -> str:
    """收益率单元格：两位小数、正数带 ``+``、缺值 ``n/a``。"""
    if value is None:
        return "n/a"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "n/a"
    return f"{number:+.2f}"


def _track_rate(value) -> str:
    """胜率单元格：``66.67%``；缺值 ``n/a``（胜率不是正负号的概念）。"""
    if value is None:
        return "n/a"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "n/a"
    return f"{number * 100:.2f}%"


def _track_count(value) -> str:
    """样本数单元格：整数；缺值 ``n/a``。"""
    if value is None:
        return "n/a"
    try:
        return str(int(value))
    except (TypeError, ValueError):
        return "n/a"


def _horizon_number(value) -> int:
    """周期键归一成 int（JSON 往返后键会变成字符串）。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _render_recommendations(block) -> list[str]:
    """``## 11. 推荐留痕`` 一节；没有可用数据时返回空列表（整节省略）。"""
    if not isinstance(block, dict):
        return []
    horizons = block.get("horizons")
    if not isinstance(horizons, dict) or not horizons:
        return []
    lines = [
        "## 11. 推荐留痕",
        "",
        f"本周 {block.get('start')} ~ {block.get('end')}，"
        f"{_track_count(block.get('rows'))} 行",
        "",
        "| 周期 | n | 均值 | 中位数 | 超额均值 | 超额中位数 | 超额胜率 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for key in sorted(horizons, key=_horizon_number):
        cell = horizons.get(key)
        if not isinstance(cell, dict):
            continue
        lines.append(
            f"| {_horizon_number(key)} 日 | {_track_count(cell.get('n'))} | "
            f"{_track_number(cell.get('mean_ret'))} | "
            f"{_track_number(cell.get('median_ret'))} | "
            f"{_track_number(cell.get('mean_excess'))} | "
            f"{_track_number(cell.get('median_excess'))} | "
            f"{_track_rate(cell.get('win_rate_excess'))} |")
    lines.append("")
    return lines


def render_markdown(payload: dict) -> str:
    """把周报数据对象渲染为 Markdown。不得引入 payload 之外的数据。"""
    s = payload["summary"]
    ts = payload["task_statistics"]
    counts = ts["counts"]

    lines = [
        f"# Quant Trader 周报 · {payload['iso_week']}",
        "",
        f"> **{payload['disclaimer']}**",
        "",
        f"- 数据区间：{s['range']['start']} ~ {s['range']['end']}",
        f"- 生成时间：{payload['generated_at']}",
        f"- 本周状态：**{_status_zh(payload['status'])}**",
        f"- 策略版本：`{s.get('strategy_version') or '未知'}`",
        "",
        "## 1. 任务执行统计",
        "",
        "| 状态 | 次数 |",
        "|---|---:|",
        f"| 成功 | {counts.get('succeeded', 0)} |",
        f"| 部分成功 | {counts.get('partial', 0)} |",
        f"| 失败 | {counts.get('failed', 0)} |",
        f"| 跳过 | {counts.get('skipped', 0)} |",
        f"| **合计** | **{ts.get('total_runs', 0)}** |",
        "",
    ]

    if s["missing_stages"]:
        lines += [
            "> ⚠️ **本周缺少关键阶段**：" +
            "、".join(f"`{x}`" for x in s["missing_stages"]),
            "> 因此本报告标记为 partial，不代表本周数据完整。",
            "",
        ]

    lines += ["## 2. 失败与耗时", ""]
    if ts["failed_jobs"]:
        lines.append("失败任务：" + "、".join(f"`{j}`" for j in ts["failed_jobs"]))
    else:
        lines.append("本周无失败任务。")
    lines.append("")
    if ts["slowest_jobs"]:
        lines += ["| 任务 | 最长耗时 |", "|---|---:|"]
        for item in ts["slowest_jobs"]:
            lines.append(f"| `{item['job_id']}` | {item['max_duration_ms']} ms |")
        lines.append("")

    lines += ["## 3. 数据新鲜度（截至目前，不限本周）", "", "| 数据 | 最近完成 |", "|---|---|"]
    for k, v in (payload.get("data_freshness") or {}).items():
        lines.append(f"| `{k}` | {v or '—'} |")
    lines.append("")

    acct = payload.get("accounts") or {}
    lines += [
        "## 4. 账户分析摘要",
        "",
        f"> {acct.get('note', '')}",
        "",
        "| 模式 | 状态 | 完成时间 | 允许成交 | 日历可信 | 冲突归零 |",
        "|---|---|---|---|---|---|",
    ]
    for mode, label in (("sim", "模拟"), ("real", "实盘")):
        a = acct.get(mode) or {}
        lines.append(
            f"| {label} | {_status_zh(a.get('status')) if a else '未运行'} | "
            f"{a.get('finished_at') or '—'} | "
            f"{'否' if a.get('execution_allowed') is False else '—'} | "
            f"{a.get('calendar_trusted') if a else '—'} | "
            f"{a.get('conflicts_blocked') or 0} |")
    lines.append("")

    sig = payload.get("signals") or {}
    lines += [
        "## 5. 信号与安全门",
        "",
        f"- 最新候选数量：{sig.get('candidates') if sig.get('candidates') is not None else '—'}",
        f"- 冲突强制归零数量：{sig.get('conflicts_blocked', 0)}",
        "",
    ]

    lines += ["## 6. 回测", ""]
    if payload.get("backtests"):
        lines += ["| 回测 | 策略版本 | as_of | 状态 |", "|---|---|---|---|"]
        for b in payload["backtests"]:
            lines.append(f"| `{str(b['backtest_id'])[:8]}` | "
                         f"`{str(b.get('strategy_version'))[:20]}` | "
                         f"{b.get('as_of_date')} | {_status_zh(b.get('status'))} |")
    else:
        lines.append("本周无回测记录。")
    lines.append("")

    al = payload.get("alerts") or {}
    lines += ["## 7. 告警", "",
              f"仍激活：**{al.get('active_count', 0)}** 条", ""]
    for a in (al.get("active") or [])[:20]:
        lines.append(f"- [{a.get('severity')}] {a.get('title')} — "
                     f"{a.get('detail') or ''}")
    lines.append("")

    bk = payload.get("backup") or {}
    lines += [
        "## 8. 备份",
        "",
        f"- 状态：{_status_zh(bk.get('status'))}",
        f"- 完成时间：{bk.get('finished_at') or '—'}",
        "",
        "## 9. 版本信息",
        "",
        f"- 策略版本：`{s.get('strategy_version') or '未知'}`",
        f"- 报告生成时间：{payload['generated_at']}",
        "",
    ]

    if payload.get("warnings"):
        lines += ["## 10. 警告", ""]
        for w in payload["warnings"]:
            lines.append(f"- {w}")
        lines.append("")

    lines += _render_recommendations(payload.get("recommendations"))

    lines += ["---", "", f"**{payload['disclaimer']}**", ""]
    return "\n".join(lines)


def _status_zh(status) -> str:
    return {"succeeded": "成功", "partial": "部分成功", "failed": "失败",
            "skipped": "跳过", "running": "运行中", "pending": "等待",
            None: "—"}.get(status, str(status))


def generate(iso_week: str | None = None, store=None) -> dict:
    """生成周报（不发送邮件 —— §9.6：除非另行配置并授权通知渠道）。"""
    from backend.research import store as rstore
    iso_week = iso_week or previous_iso_week()
    payload = build_payload(iso_week, store=store)
    markdown = render_markdown(payload)
    info = rstore.save_weekly_report(iso_week, payload["status"],
                                     payload, markdown)
    return {**info, "payload": payload}
