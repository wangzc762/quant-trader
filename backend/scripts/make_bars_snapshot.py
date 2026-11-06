"""把 `daily_bars` 复制成一份冻结快照，供只读实验使用。

为什么需要：生产的 `bar_warmup`（盘后 15:25）和 `_repair_bars` 会在回测跑批
期间重写历史日线。2026-11-06 实测当天被改写的**历史行有 18920 条**（13 点
8448 条、15 点 3782 条、17 点 6652 条），来源在新浪/腾讯/东财之间切换。于是
「同一份参数跑两遍」可能读到两份数据，读数无法横比 —— 当天就出现过两个
−61.60% / −39.25% 的「坏格」，单独重跑都不复现。

用法（在容器里跑，复制在 Mongo 服务端完成，不搬数据）：

    python -m backend.scripts.make_bars_snapshot                 # 建/覆盖冻结快照
    python -m backend.scripts.make_bars_snapshot --dry-run       # 只看会做什么

跑批时钉住快照：

    docker exec -e QUANT_BARS_COLLECTION=daily_bars_frozen ...

注意：快照是**某一时刻**的库，隔天必须重建；`prefetch_write=False` 让实验
不会反过来写它。
"""
from __future__ import annotations

import argparse
import sys

from backend.db import get_db

SOURCE = "daily_bars"
TARGET = "daily_bars_frozen"


def _stats(coll) -> dict:
    """集合规模 + 最新日期 + 标的数，用来确认快照真的和源一致。"""
    total = coll.estimated_document_count()
    newest = None
    for doc in coll.find({}, {"_id": 0, "date": 1}).sort("date", -1).limit(1):
        newest = doc.get("date")
    codes = coll.distinct("code")
    return {"docs": total, "newest": newest, "codes": len(codes)}


def build_snapshot(db, *, source: str = SOURCE, target: str = TARGET,
                   force: bool = False, dry_run: bool = False) -> dict:
    """把 source 集合整体复制到 target（Mongo 服务端 `$out`）。

    返回 {"ok","source","target","action","source_stats","target_stats"}。
    `$out` 会先清空 target 再写入，所以它不是原子的：实验期间别重建快照。
    """
    if db is None:
        raise RuntimeError("Mongo 不可用（get_db() 返回 None）")
    src = db[source]
    src_stats = _stats(src)
    if not src_stats["docs"]:
        raise RuntimeError(f"源集合 {source} 是空的，不建快照")
    exists = target in db.list_collection_names()
    if exists and not force:
        return {"ok": False, "source": source, "target": target,
                "action": "exists", "source_stats": src_stats,
                "target_stats": _stats(db[target])}
    if dry_run:
        return {"ok": True, "source": source, "target": target,
                "action": "dry-run", "source_stats": src_stats,
                "target_stats": _stats(db[target]) if exists else None}

    # 服务端聚合复制：$out 覆盖目标集合。比逐条 insert 快两个数量级，
    # 也不会把 200 万行文档搬到 Python 这边。
    list(src.aggregate([{"$out": target}], allowDiskUse=True))
    dst = db[target]
    target_stats = _stats(dst)
    ok = (target_stats["docs"] == src_stats["docs"]
          and target_stats["newest"] == src_stats["newest"])
    return {"ok": ok, "source": source, "target": target,
            "action": "rebuilt", "source_stats": src_stats,
            "target_stats": target_stats}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="冻结一份 daily_bars 快照供只读实验使用")
    parser.add_argument("--source", default=SOURCE)
    parser.add_argument("--target", default=TARGET)
    parser.add_argument("--force", action="store_true",
                        help=f"{TARGET} 已存在时仍然重建（$out 会覆盖）")
    parser.add_argument("--dry-run", action="store_true", help="只打印计划，不复制")
    args = parser.parse_args(argv)

    if args.source == args.target:
        print("source 与 target 不能相同", file=sys.stderr)
        return 2
    try:
        result = build_snapshot(get_db(), source=args.source, target=args.target,
                                force=args.force, dry_run=args.dry_run)
    except RuntimeError as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return 1
    print(f"源  {result['source']}: {result['source_stats']}")
    print(f"目标 {result['target']}: {result['target_stats']}")
    if result["action"] == "exists":
        print(f"目标已存在，未改动（加 --force 覆盖）", file=sys.stderr)
        return 1
    if result["action"] == "dry-run":
        print("dry-run：未复制")
        return 0
    print("完成" if result["ok"] else "复制后核对不一致，请检查", file=sys.stderr if not result["ok"] else sys.stdout)
    print(f"跑批时加： docker exec -e QUANT_BARS_COLLECTION={result['target']} ...")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
