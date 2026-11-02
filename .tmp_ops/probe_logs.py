import datetime as dt
from backend.db import get_db

db = get_db()
runs = list(db.analysis_log_runs.find({"mode": "real"}).sort("created_at", -1).limit(20))
print("recent real runs:", len(runs))
for r in runs[:12]:
    print(r.get("created_at"), "->", r.get("finished_at"), r.get("code"), r.get("status"),
          r.get("rounds"), r.get("error_type"))
