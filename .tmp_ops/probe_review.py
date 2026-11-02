import json
from backend import scheduler_store, storage
from backend.engine import signal_review

rows = [x for x in scheduler_store.list_runs(limit=30) if x.get("job_id") == "signal_review"][:2]
for r in rows:
    print("run", r.get("started_at"), r.get("status"), r.get("duration_ms"),
          str(r.get("summary"))[:160])

out = signal_review.review(save=True)
print("schema", out.get("schema_version"), "analyzed", out.get("analyzed"),
      "pending", out.get("pending"), "missing", out.get("missing"), "excluded", out.get("excluded"))
for k in ("blocked", "execution", "lessons"):
    v = out.get(k)
    if isinstance(v, dict):
        print(k, {kk: v.get(kk) for kk in ("n", "correct", "correct_rate", "avg_ret_pct") if kk in v})
        if k == "execution":
            print("   buckets", v.get("buckets"))
    else:
        print(k, json.dumps(v, ensure_ascii=False)[:300])
