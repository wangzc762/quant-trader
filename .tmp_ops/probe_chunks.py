from backend.db import get_db

db = get_db()
runs = list(db.analysis_log_runs.find({"mode": "real"}).sort("finished_at", -1).limit(3))
for r in runs:
    rid = r["_id"]
    chunks = list(db.analysis_log_chunks.find({"run_id": rid}).sort("created_at", 1))
    codes = {}
    for c in chunks:
        codes.setdefault(c.get("code") or "-", []).append(c.get("created_at"))
    print("run", r.get("finished_at"), "chunks", len(chunks), "codes", len(codes))
    for code, ts in list(codes.items())[:20]:
        ts = [t for t in ts if t]
        if not ts:
            continue
        first, last = min(ts), max(ts)
        print("  ", code, first, last, round((last - first).total_seconds(), 1), "s", len(ts), "chunks")
