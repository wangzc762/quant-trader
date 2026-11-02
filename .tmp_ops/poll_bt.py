import json
import sys
import urllib.request

task = sys.argv[1] if len(sys.argv) > 1 else "4c2a80352934"
d = json.load(urllib.request.urlopen(f"http://127.0.0.1:8888/api/backtest/{task}", timeout=30))
print(d.get("status"), d.get("progress"))
r = d.get("result") or {}
orders = r.get("orders") or []
sells = [o for o in orders if o.get("action") == "卖出"]
print("orders", len(orders), "sells", len(sells))
print("metrics", json.dumps(r.get("metrics") or {}, ensure_ascii=False))
for o in sells[:5]:
    print("  ", o.get("date"), o.get("code"), o.get("reason"), o.get("pnl"))
