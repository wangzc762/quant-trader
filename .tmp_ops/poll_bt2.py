import json
from backend.db import get_db

db = get_db()
d = db.backtest_results.find_one({"task_id": "4c2a80352934"})
if not d:
    print("no doc")
else:
    print("keys", sorted(d.keys()))
    print("status", d.get("status"), "error", d.get("error"))
    print("orders", len(d.get("orders") or []), "nav", len(d.get("nav_curve") or []))
    print("metrics", json.dumps(d.get("metrics") or {}, ensure_ascii=False))
    print("config", json.dumps(d.get("config") or {}, ensure_ascii=False)[:300])
    print("created", d.get("created_at"))
