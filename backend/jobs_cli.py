"""任务 CLI（规格书 §6.3）。

用法：
    python -m backend.jobs list
    python -m backend.jobs run pre_market_sim --dry-run
    python -m backend.jobs run post_market_data --date 2026-09-16
    python -m backend.jobs status <run_id>
    python -m backend.jobs runs --job-id pre_market_real --limit 20

CLI 是「无可靠认证时的唯一手动触发通道」（§9.1）：POST 管理接口默认关闭时，
本机 CLI 仍可执行，且每次都会生成新的审计记录。
"""
import argparse
import json
import sys
from datetime import datetime, timedelta, timezone

SHANGHAI = timezone(timedelta(hours=8))

_STATUS_MARK = {
    "succeeded": "[ok]",
    "partial": "[partial]",
    "failed": "[FAILED]",
    "skipped": "[skip]",
    "running": "[..]",
    "pending": "[..]",
}


def _emit(obj, as_json: bool = False):
    if as_json:
        print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))
    else:
        print(obj)


def cmd_list(args):
    from backend import job_defs, jobs
    job_defs.register_all()

    rows = []
    for job in sorted(jobs.all_jobs(), key=lambda j: j.job_id):
        rows.append({
            "job_id": job.job_id,
            "mode": job.mode,
            "description": job.description,
            "schedule_hint": job.schedule_hint,
            "timeout_seconds": job.timeout_seconds,
            "read_only": job.read_only,
            "requires_trading_day": job.requires_trading_day,
        })

    if args.json:
        _emit(rows, True)
        return 0

    print(f"{'JOB ID':<24} {'MODE':<8} {'TIMEOUT':>8}  SCHEDULE")
    print("-" * 78)
    for r in rows:
        print(f"{r['job_id']:<24} {r['mode']:<8} {r['timeout_seconds']:>7}s  "
              f"{r['schedule_hint']}")
    print(f"\n共 {len(rows)} 个任务")
    return 0


def cmd_run(args):
    from backend import job_defs, jobs, scheduler_store as st

    job_defs.register_all()
    st.init_db()

    job = jobs.get_job(args.job_id)
    if job is None:
        print(f"错误：未注册的任务 {args.job_id}", file=sys.stderr)
        print(f"可用任务：{', '.join(sorted(jobs.job_ids()))}", file=sys.stderr)
        return 2

    ctx = {}
    if args.date:
        ctx["date"] = args.date
    if args.fast is not None:
        ctx["fast"] = args.fast
    if args.mode:
        ctx["requested_mode"] = args.mode

    print(f"执行任务 {args.job_id}"
          f"{'（dry_run）' if args.dry_run else ''} ...", file=sys.stderr)

    result = jobs.run_job(
        args.job_id, ctx,
        trigger_type="manual",
        dry_run=args.dry_run,
        occurrence_key=(f"{args.job_id}:manual:{datetime.now(SHANGHAI).isoformat()}"
                        if args.allow_rerun else None),
        allow_rerun=args.allow_rerun,
    )

    if args.json:
        _emit(result, True)
    else:
        mark = _STATUS_MARK.get(result["status"], "[?]")
        print(f"{mark} {result['job_id']}: {result['status']}")
        print(f"  run_id: {result['run_id']}")
        if result.get("duration_ms") is not None:
            print(f"  耗时: {result['duration_ms']} ms")
        if result.get("duplicate"):
            print("  （该计划实例此前已执行，本次跳过）")
        if result.get("warnings"):
            for w in result["warnings"]:
                print(f"  警告: {w}")
        summary = result.get("summary") or {}
        stages = summary.get("stages")
        if stages:
            print("  阶段:")
            for name, info in stages.items():
                smark = _STATUS_MARK.get(info.get("status"), "[?]")
                extra = info.get("error") or info.get("detail") or ""
                print(f"    {smark} {name}: {info.get('status')}"
                      + (f" — {extra}" if extra else ""))
        elif summary:
            print(f"  摘要: {json.dumps(summary, ensure_ascii=False, default=str)[:500]}")
        if result.get("error"):
            print(f"  错误: {result['error']}")

    return 0 if result["status"] in ("succeeded", "partial", "skipped") else 1


def cmd_status(args):
    from backend import scheduler_store as st

    run = st.get_run(args.run_id)
    if run is None:
        print(f"未找到运行记录: {args.run_id}", file=sys.stderr)
        return 2

    if args.json:
        run["events"] = st.list_events(args.run_id)
        _emit(run, True)
        return 0

    mark = _STATUS_MARK.get(run["status"], "[?]")
    print(f"{mark} {run['job_id']}  run_id={run['run_id']}")
    print(f"  状态: {run['status']}  mode={run['mode']}  trigger={run['trigger_type']}")
    print(f"  occurrence: {run['occurrence_key']}")
    print(f"  开始: {run.get('started_at')}   结束: {run.get('finished_at')}")
    if run.get("duration_ms") is not None:
        print(f"  耗时: {run['duration_ms']} ms")
    if run.get("code_version"):
        print(f"  代码版本: {run['code_version']}")
    if run.get("error_type"):
        print(f"  错误: {run['error_type']}: {run.get('error_message')}")
    if run.get("summary"):
        print(f"  摘要: {json.dumps(run['summary'], ensure_ascii=False, default=str)[:800]}")

    events = st.list_events(args.run_id)
    if events:
        print(f"  阶段轨迹（{len(events)} 条）:")
        for e in events[-30:]:
            print(f"    [{e['created_at'][11:19]}] {e.get('stage')}: {e.get('message')}")
    return 0


def cmd_runs(args):
    from backend import scheduler_store as st

    runs = st.list_runs(job_id=args.job_id, status=args.status,
                        mode=args.mode, limit=args.limit)

    if args.json:
        _emit(runs, True)
        return 0

    if not runs:
        print("没有匹配的运行记录")
        return 0

    print(f"{'STARTED':<26} {'JOB':<22} {'STATUS':<10} {'DUR':>8}")
    print("-" * 72)
    for r in runs:
        dur = f"{r['duration_ms']}ms" if r.get("duration_ms") is not None else "-"
        print(f"{(r.get('started_at') or '-')[:25]:<26} {r['job_id']:<22} "
              f"{r['status']:<10} {dur:>8}")
    print(f"\n共 {len(runs)} 条")
    return 0


def cmd_metrics(args):
    from backend import scheduler_store as st

    counts = st.count_runs_by_status(job_id=args.job_id)
    data = {"counts_by_status": counts,
            "total": sum(counts.values())}
    if args.job_id:
        latest = st.latest_run(args.job_id)
        data["latest"] = latest
    _emit(data, True)
    return 0


def cmd_backfill(args):
    """回填指标历史（换手率/资金流等）。

    为什么放进 CLI：管理写接口默认关闭（`SCHEDULER_ADMIN_API=false`，这是
    有意的安全取舍），所以这类「一次性写库」操作过去只能靠手敲
    `docker exec ... python -c`。2026-10 就是没人知道要这么敲，换手率
    历史只有 11 天，筹码因子连着几个月算不出东西。

    写库操作必须显式 `--yes`；`--dry-run` 只报告会做什么。
    """
    kinds = [k.strip() for k in (args.kinds or "").split(",") if k.strip()]
    if args.dry_run:
        _emit({"action": "backfill", "days": args.days,
               "kinds": kinds or "全部（fund_flow/basic）",
               "force": bool(args.force), "write": False}, args.json)
        return 0
    if not args.yes:
        print("这是写库操作：确认后加 --yes 再执行（先用 --dry-run 看看会做什么）")
        return 2
    from backend.engine import metrics_ingest
    out = metrics_ingest.backfill(days=args.days, kinds=kinds or None,
                                  force=bool(args.force))
    _emit(out, args.json)
    return 0


def cmd_chip(args):
    """重算筹码因子（依赖换手率历史，缺失会明确报出来）。"""
    if not args.yes and not args.dry_run:
        print("这是写库操作：确认后加 --yes 再执行（先用 --dry-run 看看会做什么）")
        return 2
    if args.dry_run:
        _emit({"action": "chip_refresh", "write": False}, args.json)
        return 0
    from backend.engine import chip_ingest
    _emit(chip_ingest.refresh(), args.json)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m backend.jobs",
        description="Quant Trader 任务管理 CLI",
    )
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("list", help="列出所有已注册任务")
    sp.add_argument("--json", action="store_true", help="以 JSON 输出")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("run", help="执行一个任务")
    sp.add_argument("job_id", help="任务 ID")
    sp.add_argument("--dry-run", action="store_true",
                    help="试运行：不产生副作用，只记录审计")
    sp.add_argument("--date", help="指定业务日期 YYYY-MM-DD")
    sp.add_argument("--mode", help="指定模式 sim/real")
    sp.add_argument("--fast", dest="fast", action="store_true", default=None,
                    help="盘前快速分析")
    sp.add_argument("--no-fast", dest="fast", action="store_false",
                    help="盘前深度分析")
    sp.add_argument("--allow-rerun", action="store_true",
                    help="允许同一任务重复执行（新建审计记录，不做幂等跳过）")
    sp.add_argument("--json", action="store_true", help="以 JSON 输出")
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("status", help="查看单次运行详情")
    sp.add_argument("run_id", help="运行 ID")
    sp.add_argument("--json", action="store_true", help="以 JSON 输出")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("runs", help="查询运行历史")
    sp.add_argument("--job-id", dest="job_id", help="按任务过滤")
    sp.add_argument("--status", help="按状态过滤")
    sp.add_argument("--mode", help="按模式过滤")
    sp.add_argument("--limit", type=int, default=50, help="返回条数（默认 50）")
    sp.add_argument("--json", action="store_true", help="以 JSON 输出")
    sp.set_defaults(func=cmd_runs)

    sp = sub.add_parser("metrics", help="运行指标汇总")
    sp.add_argument("--job-id", dest="job_id", help="按任务过滤")
    sp.set_defaults(func=cmd_metrics)

    sp = sub.add_parser("backfill", help="回填指标历史（写库，需要 --yes）")
    sp.add_argument("--days", type=int, default=180, help="回填自然日数（默认 180）")
    sp.add_argument("--kinds", help="逗号分隔，如 basic,fund_flow（默认全部）")
    sp.add_argument("--force", action="store_true", help="跳过「这天收过了吗」的判断")
    sp.add_argument("--dry-run", action="store_true", help="只报告会做什么")
    sp.add_argument("--yes", action="store_true", help="确认写库")
    sp.add_argument("--json", action="store_true", help="以 JSON 输出")
    sp.set_defaults(func=cmd_backfill)

    sp = sub.add_parser("chip", help="重算筹码因子（写库，需要 --yes）")
    sp.add_argument("--dry-run", action="store_true", help="只报告会做什么")
    sp.add_argument("--yes", action="store_true", help="确认写库")
    sp.add_argument("--json", action="store_true", help="以 JSON 输出")
    sp.set_defaults(func=cmd_chip)

    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
