import json
import urllib.request as u

for path in ("/api/config", "/api/settings"):
    try:
        with u.urlopen("http://quant-backend:8888" + path, timeout=20) as r:
            d = json.loads(r.read().decode())
        sc = (d.get("screening") or {}) if isinstance(d, dict) else {}
        print(path, "analyze_parallel =", sc.get("analyze_parallel"),
              "deep", sc.get("deep_analyze_limit"))
    except Exception as e:
        print(path, "ERR", e)
