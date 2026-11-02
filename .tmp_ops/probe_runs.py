import json
from backend import scheduler_store

runs = [r for r in scheduler_store.list_runs(limit=300) if r.get("job_id") == "pre_market_real"]
print("total", len(runs))
for r in runs[:4]:
    s = r.get("summary") or {}
    print(r.get("started_at"), r.get("finished_at"),
          round((r.get("duration_ms") or 0) / 60000, 1), "min", r.get("status"))
    print("  ", json.dumps(s, ensure_ascii=False)[:400])
