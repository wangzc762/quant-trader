import json
from collections import Counter, defaultdict

from backend import scheduler_store, storage
import os
from pymongo import MongoClient

runs = scheduler_store.list_runs(limit=400)
print("runs:", len(runs), "latest:", runs[0].get("started_at") if runs else None)

watch = ("pre_market_real", "post_market_core", "daily_report",
         "dependency_preflight", "signal_review", "etf_share_catchup",
         "calendar_refresh", "intraday_sync_am")
by_day = defaultdict(Counter)
for r in runs:
    day = (r.get("started_at") or "")[:10]
    if day >= "2026-10-28":
        by_day[day][(r.get("job_id"), r.get("status"))] += 1

for day in sorted(by_day):
    print(f"\n== {day}")
    for (j, s), n in sorted(by_day[day].items()):
        if j in watch:
            print(f"  {j:22} {s:10} x{n}")

db = MongoClient(os.environ['MONGODB_CONNECTION_STRING'])[os.environ.get('MONGODB_DATABASE','quant_trader')]
print("\nalerts active:", db.alerts.count_documents({"status": "active"}))

conn = storage.get_conn()
rows = conn.execute(
    "SELECT created_at, stock_code, candidate_name, candidate_type, instrument_type,"
    " decision_status, exec_status, final_quantity"
    " FROM signals WHERE created_at >= '2026-10-28' ORDER BY id DESC LIMIT 40").fetchall()
print("\nsignals since 10-28:", len(rows))
for r in rows[:20]:
    print("  ", tuple(r))

cov = Counter((r[2], r[4]) for r in rows)
print("\ntype coverage:", dict(cov))

ord_rows = conn.execute(
    "SELECT date, stock_code, action, quantity, price, status FROM orders"
    " WHERE date >= '2026-10-28' ORDER BY id DESC LIMIT 10").fetchall()
print("\norders since 10-28:", len(ord_rows))
for r in ord_rows:
    print("  ", tuple(r))

sdoc = db.screening_results.find_one(sort=[("screened_at", -1)])
if sdoc:
    cands = sdoc.get("candidates") or []
    types = Counter(c.get("instrument_type") for c in cands)
    print("\nlatest screening:", sdoc.get("screened_at"), sdoc.get("mode"), "cands", len(cands), dict(types))

