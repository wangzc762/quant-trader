import json
from backend.db import get_db
from backend.engine.umpire import Umpire

db = get_db()
d = db.backtest_results.find_one({"task_id": "4c2a80352934"})
buys = [o for o in d.get("orders") or [] if o.get("action") == "买入"]
print("buys", len(buys), "with features", sum(1 for o in buys if o.get("features")))
u = Umpire()
X, y = u._build_dataset()
print("umpire samples", len(X), "positives", int(sum(y)) if y else 0)
print(json.dumps(u.status(), ensure_ascii=False))
