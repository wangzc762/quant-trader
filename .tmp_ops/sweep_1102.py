import json
from collections import Counter
from backend import scheduler_store, storage
from backend.db import get_db

print("== job runs since 10-30 ==")
runs = [r for r in scheduler_store.list_runs(limit=400)
        if str(r.get("started_at") or r.get("scheduled_for") or "")[:10] >= "2026-10-30"]
by_status = Counter(r.get("status") for r in runs)
print("total", len(runs), "by_status", dict(by_status))
bad = [r for r in runs if r.get("status") in ("failed", "partial")]
for r in bad[:12]:
    print("  ", str(r.get("started_at"))[:16], r.get("job_id"), r.get("status"), str(r.get("error_message") or "")[:90])

print("\n== pre_market_real ==")
for r in [x for x in runs if x.get("job_id") == "pre_market_real"][:6]:
    s = r.get("summary") or {}
    print(" ", str(r.get("started_at"))[:16], r.get("status"), r.get("duration_ms"),
          "analyzed", s.get("analyzed"), "signals", s.get("signals"))

print("\n== dependency_preflight ==")
for r in [x for x in runs if x.get("job_id") == "dependency_preflight"][:4]:
    s = r.get("summary") or {}
    print(" ", str(r.get("started_at"))[:16], r.get("status"),
          {k: (v.get("status") if isinstance(v, dict) else v) for k, v in (s.get("stages") or {}).items()})

print("\n== signals since 10-30 ==")
rows = [x for x in storage.list_signals(limit=200) if str(x.get("created_at"))[:10] >= "2026-10-30"]
print("count", len(rows), "action", dict(Counter(x.get("action") for x in rows)))
print("instrument_type", dict(Counter(x.get("instrument_type") for x in rows)))
print("exec_status", dict(Counter(x.get("exec_status") for x in rows)))
for x in rows[:8]:
    print("  ", x.get("created_at"), x.get("stock_code"), x.get("candidate_name"), x.get("action"),
          x.get("instrument_type"), x.get("decision_status"), "|", str(x.get("reject_reason") or "")[:50])

db = get_db()
if db is not None:
    print("\n== screening latest ==")
    for m in ("real", "sim"):
        d = db.screening_results.find_one({"mode": m}, sort=[("screened_at", -1)])
        if not d:
            print(" ", m, "none")
            continue
        cands = d.get("candidates") or []
        print(" ", m, d.get("screened_at"), "cands", len(cands),
              "types", dict(Counter(c.get("instrument_type") for c in cands)))
        print("   codes:", [c.get("code") for c in cands][:10])
