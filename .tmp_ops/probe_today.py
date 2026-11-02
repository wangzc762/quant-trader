import json
from backend import storage

rows = storage.list_signals(limit=40)
today = [r for r in rows if str(r.get("created_at", "")).startswith("2026-10-30")]
print("today signals:", len(today))
for r in today:
    print(r.get("id"), r.get("stock_code"), r.get("candidate_name"), r.get("instrument_type"),
          r.get("action"), "pass=", r.get("passed_risk"), r.get("decision_status"),
          "exec=", r.get("exec_status"), str(r.get("reject_reason"))[:40])
