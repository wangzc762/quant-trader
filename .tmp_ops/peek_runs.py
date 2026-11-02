import json
from backend import scheduler_store as st

for jid in ("dependency_preflight", "pre_market_real", "screening_am", "post_market_core", "signal_review", "daily_report"):
    r = st.list_runs(limit=1, job_id=jid)
    if not r:
        print(jid, "none")
        continue
    x = r[0]
    print("==", jid, x.get("status"), x.get("started_at"), (x.get("error_message") or "")[:120])
    print("  ", json.dumps(x.get("summary") or {}, ensure_ascii=False, default=str)[:600])
