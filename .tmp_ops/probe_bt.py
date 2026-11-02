import json
from backend.db import get_db

db = get_db()
docs = list(db.backtest_results.find({}))
print("docs", len(docs))
for d in docs:
    orders = d.get("orders") or []
    sells = [o for o in orders if o.get("action") == "卖出" and o.get("pnl") is not None]
    wins = [o for o in sells if (o.get("pnl") or 0) > 0]
    print(d.get("_id"), d.get("created_at"), "status=", d.get("status"),
          "orders", len(orders), "sells", len(sells), "wins", len(wins),
          "buy_with_feat", sum(1 for o in orders if o.get("action") == "买入" and o.get("features")))
