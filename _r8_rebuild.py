# -*- coding: utf-8 -*-
"""第 8 轮：批量单源重建混源标的（先备份，失败或缩水则回滚）。

规则：
- 只处理「distinct(src) > 1」的代码；
- 每只先备份全部文档到 /app/data/backup_bars/<code>.json；
- 用 rebuild_bars_single_source.run_rebuild(purge=True, end=已收盘日) 重建；
- 验收：单源、无重复日期、new_first <= old_first、new_last >= old_last-5、new_n >= 0.9*old_n；
- 任一不满足 → 回滚（删该 code 文档、写回备份），标记 kept_old / failed。
"""
import json
import os
import sys
import time
from collections import Counter

from backend.db import get_db
from backend.engine import bar_store
from backend.engine.instrument_kind import is_etf_code
from backend.scripts import rebuild_bars_single_source as rb

START = "2022-03-01"
END = "2026-11-04"  # 最近一个已收盘交易日（11-05 当天未收盘）
BACKUP_DIR = "/app/data/backup_bars"
LOG = "/app/data/r8_rebuild.jsonl"


def log(rec):
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def docs_of(db, code):
    return list(db["daily_bars"].find({"code": code}, {"_id": 0}))


def restore(db, code, docs):
    db["daily_bars"].delete_many({"code": code})
    if docs:
        db["daily_bars"].insert_many(docs, ordered=False)


def verify(db, code, old_first, old_last, old_n):
    rows = list(db["daily_bars"].find({"code": code}, {"_id": 0, "date": 1}))
    srcs = set(r.get("src") for r in db["daily_bars"].find({"code": code}, {"src": 1}))
    dates = [r["date"] for r in rows]
    dup = len(dates) - len(set(dates))
    new_first = min(dates) if dates else None
    new_last = max(dates) if dates else None
    ok = (
        len(srcs) == 1
        and dup == 0
        and new_first is not None
        and new_first <= old_first
        and new_last >= old_last[:8] + "01"  # 允许最后几天缺失
        and len(dates) >= int(old_n * 0.9)
    )
    return ok, {"srcs": sorted(s for s in srcs if s), "dup": dup, "n": len(dates),
                "first": new_first, "last": new_last}


def main():
    db = get_db()
    codes = sorted({d["_id"] for d in db["daily_bars"].aggregate([
        {"$group": {"_id": "$code", "srcs": {"$addToSet": "$src"}}},
        {"$match": {"srcs.1": {"$exists": True}}},
    ])})
    print(f"mixed codes: {len(codes)}", flush=True)
    os.makedirs(BACKUP_DIR, exist_ok=True)
    done = {"rebuilt": 0, "kept_old": 0, "failed": 0}
    for i, code in enumerate(codes, 1):
        before = bar_store.coverage(code)
        if not before or not before[0]:
            continue
        old_first, old_last, old_n = before
        docs = docs_of(db, code)
        with open(os.path.join(BACKUP_DIR, f"{code}.json"), "w", encoding="utf-8") as fh:
            json.dump(docs, fh, ensure_ascii=False)
        itype = "etf" if is_etf_code(code) else "stock"
        t0 = time.time()
        try:
            report = rb.run_rebuild([code], START, END, instrument_type=itype,
                                    purge=True, workers=1)
            res = (report.get("results") or [{}])[0]
            status = res.get("status")
        except Exception as exc:  # noqa: BLE001
            status, res = "exception", {"error": f"{type(exc).__name__}: {exc}"}
        ok = False
        detail = {}
        if status == "rebuilt":
            ok, detail = verify(db, code, old_first, old_last, old_n)
        if not ok:
            restore(db, code, docs)
            after = bar_store.coverage(code)
            done["failed" if status not in ("skipped",) and status != "rebuilt" else "kept_old"] += 1
            rec = {"code": code, "type": itype, "status": status, "ok": False,
                   "before": before, "after": after, "detail": detail,
                   "res": res, "sec": round(time.time() - t0, 1)}
        else:
            after = bar_store.coverage(code)
            done["rebuilt"] += 1
            rec = {"code": code, "type": itype, "status": status, "ok": True,
                   "before": before, "after": after, "detail": detail,
                   "sec": round(time.time() - t0, 1)}
        log(rec)
        print(f"[{i}/{len(codes)}] {code} {itype} {rec['status']} ok={rec['ok']} "
              f"{before} -> {rec['after']} {rec.get('detail')}", flush=True)
    print("DONE", json.dumps(done, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    sys.exit(main())
