import json
from backend.engine.backtest import BacktestEngine
codes = [l.strip() for l in open('/app/data/codes3y.txt') if l.strip()]
cfg = {
    "universe": codes, "start_date": "2024-11-01", "end_date": "2025-10-31",
    "initial_cash": 100000, "top_n": 3, "record_candidates": True, "prefetch_write": False,
    "risk_overrides": {"max_stocks": 5},
}
res = BacktestEngine(cfg).run("r25-y2-reasons")
m = res["metrics"]
print("RET", round(m["total_return"], 2), "TRADES", m["total_trades"], "SKIP", m.get("skipped_no_data"))
print("REASONS", m.get("candidate_reasons"))
days = m.get("candidate_days") or []
print("DAYS", len(days))
for d in days[:12]:
    print(d["date"], "held", d["held"], "slots", d["slots_free"], "passed", d["passed"], "top", d["top_score"], "buy", d["buyable"], "reason", d["reason"], "unbuy", d["top_unbuyable_score"])