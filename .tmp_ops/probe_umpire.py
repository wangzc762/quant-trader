import json
from backend import scheduler_store, storage

r = [x for x in scheduler_store.list_runs(limit=60) if x.get("job_id") == "pre_market_real"][0]
s = r.get("summary") or {}
for name, st in (s.get("stages") or {}).items():
    d = st.get("detail") if isinstance(st, dict) else None
    print(name, st.get("status") if isinstance(st, dict) else st, str(d)[:200])

rows = [x for x in storage.list_signals(limit=20) if str(x.get("created_at", "")).startswith("2026-10-30")]
print("\numpire per signal:")
for x in rows[:16]:
    print(x.get("id"), x.get("stock_code"), x.get("action"), "| umpire:", str(x.get("umpire"))[:60],
          "| stage:", x.get("decision_stage"), x.get("decision_status"))

