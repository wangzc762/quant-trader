import json
import urllib.request

raw = urllib.request.urlopen("http://127.0.0.1:8888/api/backtest/4c2a80352934", timeout=30).read()
d = json.loads(raw)
print("top keys", sorted(d.keys()))
print("status", d.get("status"))
res = d.get("result")
print("result type", type(res).__name__, "keys", sorted(res.keys()) if isinstance(res, dict) else res)
if isinstance(res, dict):
    print("orders", len(res.get("orders") or []), "sells", len([o for o in (res.get("orders") or []) if o.get("action") == "卖出"]))
