import json
import os
import sqlite3
from collections import Counter

from pymongo import MongoClient

db = MongoClient(os.environ["MONGODB_CONNECTION_STRING"])[os.environ.get("MONGODB_DATABASE", "quant_trader")]
conn = sqlite3.connect("/app/data/quant.db")

rows = conn.execute(
    "SELECT created_at, stock_code, candidate_name, candidate_type, instrument_type,"
    " decision_status, exec_status, final_quantity"
    " FROM signals WHERE created_at >= '2026-10-28' ORDER BY id DESC LIMIT 40").fetchall()
print("signals since 10-28:", len(rows))
for r in rows[:12]:
    print("  ", tuple(r))

filled = conn.execute("SELECT COUNT(*) FROM signals WHERE created_at >= '2026-10-28' AND exec_status='filled'").fetchone()[0]
print("filled since 10-28:", filled)
print("type coverage:", dict(Counter((r[2], r[4]) for r in rows)))

ord_rows = conn.execute(
    "SELECT date, stock_code, action, quantity, price, status FROM orders"
    " WHERE date >= '2026-10-28' ORDER BY id DESC LIMIT 10").fetchall()
print("orders since 10-28:", len(ord_rows))
for r in ord_rows:
    print("  ", tuple(r))

sdoc = db.screening_results.find_one(sort=[("screened_at", -1)])
if sdoc:
    cands = sdoc.get("candidates") or []
    print("latest screening:", sdoc.get("screened_at"), sdoc.get("mode"), "cands", len(cands),
          dict(Counter(c.get("instrument_type") for c in cands)))

run_doc = db.scheduled_job_runs.find_one({"job_id": "daily_report"}, sort=[("started_at", -1)])
if not run_doc:
    print("no daily_report in mongo")
else:
    s = run_doc.get("summary_json") or "{}"
    s = json.loads(s) if isinstance(s, str) else s
    print("latest daily_report:", run_doc.get("started_at"), run_doc.get("status"))
    print("  data_quality:", json.dumps(s.get("data_quality"), ensure_ascii=False)[:400])
