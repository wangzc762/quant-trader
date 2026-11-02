import json
import urllib.request

d = json.load(urllib.request.urlopen("http://127.0.0.1:8888/api/backtest/4c2a80352934", timeout=30))
orders = d.get("orders") or []
for o in orders:
    print(o.get("date"), o.get("action"), o.get("code"), o.get("reason"), "pnl=", o.get("pnl"), "hold=", o.get("hold_days"))
sells = [o for o in orders if o.get("action") == "卖出"]
print("sells", len(sells), "end-close", sum(1 for o in sells if "回测结束" in str(o.get("reason"))))
print("metrics", json.dumps(d.get("metrics") or {}, ensure_ascii=False))
