import time
from concurrent.futures import ThreadPoolExecutor
from backend.engine.analyst import analyze_stock

CODES = ["512890", "159307", "515450", "561580"]


def one(code):
    t0 = time.time()
    try:
        sig = analyze_stock(code, "2026-10-30", instrument_type="etf_strategy")
        return code, round(time.time() - t0, 1), sig.action.value, round(sig.confidence, 2)
    except Exception as e:  # noqa
        return code, round(time.time() - t0, 1), "ERR", str(e)[:80]


t0 = time.time()
with ThreadPoolExecutor(max_workers=4) as pool:
    for row in pool.map(one, CODES):
        print(row, flush=True)
print("wall", round(time.time() - t0, 1), "s for", len(CODES), "codes")
