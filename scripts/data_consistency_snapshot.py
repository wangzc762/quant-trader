#!/usr/bin/env python3
"""数据一致性快照与比对（规格书 §8.3）。

部署前后各取一次快照，比对：
- 数据库与集合数量；
- 关键集合/表文档数量；
- 关键索引数量；
- 最近一条筛选结果/信号/行情日期。

**只读**：不写入 MongoDB / MySQL，只读取计数与时间。

规格书明确：数量差异不能直接解释为成功或失败，必须结合迁移窗口内新增数据。
因此本工具只标记「变化」与「归零」异常，不给出通过/失败结论；
关键集合突然归零会立即告警（那需要回滚）。

用法：
    python scripts/data_consistency_snapshot.py take --label pre-deploy
    python scripts/data_consistency_snapshot.py take --label post-deploy
    python scripts/data_consistency_snapshot.py compare --before <a.json> --after <b.json>
    python scripts/data_consistency_snapshot.py latest
"""
import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

SHANGHAI = timezone(timedelta(hours=8))

# Windows/中文控制台默认 GBK，直接 print emoji 会 UnicodeEncodeError 崩掉。
# 统一在入口把 stdout/stderr 切到 UTF-8，并对不支持的情况降级为 ASCII 标记。
def _force_utf8_output() -> bool:
    ok = True
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            ok = False
    return ok


_UTF8_OK = _force_utf8_output()


def _mark(symbol_utf8: str, ascii_fallback: str) -> str:
    """返回可安全打印的标记。"""
    return symbol_utf8 if _UTF8_OK else ascii_fallback

SNAPSHOT_DIR = Path(os.getenv("SNAPSHOT_DIR")
                    or (REPO / "data" / "audit" / "snapshots"))

# 最近业务时间的探测点（集合名 → 时间字段候选）
FRESHNESS_PROBES = (
    ("screening_results", ("screened_at", "created_at")),
    ("analysis_runs", ("started_at", "created_at")),
    ("news", ("time", "created_at")),
    ("bar_cache", ("date", "updated_at")),
    ("metrics", ("date", "updated_at")),
)


def _now() -> str:
    return datetime.now(SHANGHAI).isoformat()


def _redact(text) -> str:
    from backend.redaction import redact
    return redact(text, max_length=500)


def probe_mongo_freshness() -> dict:
    """最近一条筛选结果/信号/行情的业务时间（§8.3）。只读。"""
    out = {}
    try:
        from backend.db import get_db
        db = get_db()
        if db is None:
            return {"error": "MongoDB 不可用"}
    except Exception as e:
        return {"error": _redact(f"{type(e).__name__}: {e}")}

    for coll, fields in FRESHNESS_PROBES:
        try:
            names = db.list_collection_names()
            if coll not in names:
                out[coll] = {"present": False, "latest": None}
                continue
            latest = None
            for field in fields:
                doc = db[coll].find_one({field: {"$exists": True}},
                                        sort=[(field, -1)],
                                        projection={field: 1, "_id": 0})
                if doc and doc.get(field):
                    latest = {"field": field, "value": str(doc[field])[:40]}
                    break
            count = db[coll].estimated_document_count()
            indexes = 0
            try:
                indexes = len(list(db[coll].list_indexes()))
            except Exception:
                pass
            out[coll] = {"present": True, "count": count,
                         "index_count": indexes, "latest": latest}
        except Exception as e:
            out[coll] = {"error": _redact(f"{type(e).__name__}: {e}")}
    return out


def probe_mysql_freshness() -> dict:
    """最近一条流水/每日盈亏的业务日期。只读。"""
    out = {}
    try:
        from backend import mysql_db
        if not mysql_db.is_available():
            return {"error": "MySQL 不可用"}
    except Exception as e:
        return {"error": _redact(f"{type(e).__name__}: {e}")}

    probes = (
        ("transactions", "purchase_date"),
        ("daily_profit_loss", "record_date"),
    )
    try:
        with mysql_db.get_conn() as conn:
            with conn.cursor() as cur:
                for table, field in probes:
                    try:
                        cur.execute(
                            f"SELECT COUNT(*) AS n, MAX(`{field}`) AS latest "
                            f"FROM `{table}`")
                        row = cur.fetchone() or {}
                        out[table] = {
                            "count": int(row.get("n") or 0),
                            "latest": str(row.get("latest"))[:40]
                            if row.get("latest") else None,
                        }
                    except Exception as e:
                        out[table] = {"error": _redact(f"{type(e).__name__}: {e}")}
    except Exception as e:
        out["error"] = _redact(f"{type(e).__name__}: {e}")
    return out


def take_snapshot(label: str) -> dict:
    from backend import environment as env

    base = env.take_snapshot(label)
    base["mongo_freshness"] = probe_mongo_freshness()
    base["mysql_freshness"] = probe_mysql_freshness()
    base["generated_at"] = _now()
    base["host"] = os.uname().nodename if hasattr(os, "uname") else "unknown"
    return base


def save_snapshot(snap: dict, label: str) -> Path:
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(SHANGHAI).strftime("%Y%m%d-%H%M%S")
    path = SNAPSHOT_DIR / f"snapshot-{label}-{stamp}.json"
    text = json.dumps(snap, ensure_ascii=False, indent=2, default=str)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return path


def _flat_metrics(snap: dict) -> dict:
    """把快照压成可比较的扁平指标表。"""
    m = {}
    for name, info in ((snap.get("mongodb") or {}).get("collections") or {}).items():
        m[f"mongo.{name}.count"] = info.get("count")
    for name, info in ((snap.get("mysql") or {}).get("tables") or {}).items():
        m[f"mysql.{name}.count"] = info.get("count")
    for name, info in (snap.get("mongo_freshness") or {}).items():
        if isinstance(info, dict):
            m[f"mongo.{name}.index_count"] = info.get("index_count")
            m[f"mongo.{name}.latest"] = (info.get("latest") or {}).get("value") \
                if isinstance(info.get("latest"), dict) else None
    for name, info in (snap.get("mysql_freshness") or {}).items():
        if isinstance(info, dict):
            m[f"mysql.{name}.latest"] = info.get("latest")
    return m


def compare(before: dict, after: dict) -> dict:
    from backend import environment as env

    base = env.compare_snapshots(before, after)
    b, a = _flat_metrics(before), _flat_metrics(after)

    changed = {}
    for key in sorted(set(b) | set(a)):
        bv, av = b.get(key), a.get(key)
        if bv != av:
            changed[key] = {"before": bv, "after": av}

    # 归零检测：environment.compare_snapshots 已按集合/表名报过一轮，
    # 这里只补它覆盖不到的扁平指标（如 freshness），避免同一问题重复告警。
    already = " ".join(base["alarms"])
    for key, delta in changed.items():
        if not key.endswith(".count"):
            continue
        bv, av = delta["before"], delta["after"]
        if isinstance(bv, int) and bv > 0 and av == 0:
            name = key.split(".")[1]
            if name in already:
                continue          # 已告警过，不重复
            base["alarms"].append(
                f"{key} 由 {bv} 归零 —— 关键数据消失，必须立即回滚")

    base["changed"] = changed
    base["changed_count"] = len(changed)
    base["before_at"] = before.get("taken_at") or before.get("generated_at")
    base["after_at"] = after.get("taken_at") or after.get("generated_at")
    return base


def _load(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="数据一致性快照与比对（只读，规格书 §8.3）")
    sub = ap.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("take", help="取一次快照")
    sp.add_argument("--label", default="manual")
    sp.add_argument("--print", dest="do_print", action="store_true")

    sp = sub.add_parser("compare", help="比对两次快照")
    sp.add_argument("--before", required=True)
    sp.add_argument("--after", required=True)
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("latest", help="列出最近的快照文件")

    args = ap.parse_args(argv)

    if args.command == "take":
        snap = take_snapshot(args.label)
        path = save_snapshot(snap, args.label)
        if args.do_print:
            print(json.dumps(snap, ensure_ascii=False, indent=2, default=str))
        else:
            mongo = snap.get("mongodb") or {}
            mysql = snap.get("mysql") or {}
            print(f"快照已保存: {path}")
            print(f"  环境: {snap.get('environment')}  "
                  f"目标指纹: {snap.get('target_fingerprint')}")
            print(f"  MongoDB 可用: {mongo.get('available')}  "
                  f"集合数: {mongo.get('collection_count')}")
            print(f"  MySQL 可用: {mysql.get('available')}")
            for name, info in (mongo.get("collections") or {}).items():
                print(f"    mongo.{name}: {info.get('count')}")
            for name, info in (mysql.get("tables") or {}).items():
                print(f"    mysql.{name}: {info.get('count')}")
        return 0

    if args.command == "compare":
        before, after = _load(args.before), _load(args.after)
        result = compare(before, after)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        else:
            print(f"比对: {result['before_at']} → {result['after_at']}")
            print(f"  变化项: {result['changed_count']}")
            for key, delta in list(result["changed"].items())[:30]:
                print(f"    {key}: {delta['before']} → {delta['after']}")
            if result["alarms"]:
                print(f"\n  {_mark('⛔', '[ALARM]')} 告警：")
                for a in result["alarms"]:
                    print(f"    - {a}")
            else:
                print("\n  无归零告警。（数量差异需结合迁移窗口内新增数据解释，"
                      "不能直接判定成功或失败）")
        return 0

    if args.command == "latest":
        if not SNAPSHOT_DIR.exists():
            print("尚无快照")
            return 0
        files = sorted(SNAPSHOT_DIR.glob("snapshot-*.json"))[-20:]
        if not files:
            print("尚无快照")
            return 0
        for f in files:
            print(f"{f.stat().st_mtime and datetime.fromtimestamp(f.stat().st_mtime, SHANGHAI).isoformat()}  {f}")
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
