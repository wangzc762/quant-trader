import json
import urllib.request

body = {
    "start_date": "2026-05-06",
    "end_date": "2026-10-23",
    "initial_cash": 1000000,
    "universe": ["512890", "563020", "512800", "516310", "512700",
                 "159930", "515290", "159928", "515450", "510880"],
    "top_n": 3,
}
req = urllib.request.Request(
    "http://127.0.0.1:8888/api/backtest",
    data=json.dumps(body).encode(),
    headers={"Content-Type": "application/json"},
    method="POST",
)
print(urllib.request.urlopen(req, timeout=30).read().decode())
