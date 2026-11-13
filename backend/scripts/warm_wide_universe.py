"""把「更宽的股票宇宙」的日线拉进一个独立集合，供回测做对照实验。

为什么要这个脚本
----------------
`bar_store` 里只有 777 只（其中 368 只是 ETF），而生产选股抓的是全市场 5,000+ 只。
回测能评估的宇宙因此被卡在 777 只上 —— 第 28–29 轮量到「换池子比换旋钮有效」时，
能换的池子也就这 777 只内部的子集。要回答「技术分在更大的股票池里有没有 alpha」，
必须先把更多股票的历史日线拿进库里。

为什么不复用 `bar_store.warmup()`
--------------------------------
`warmup()` 只预热自选池 + 持仓，并且写死到生产集合 `daily_bars`。
这里要的是「按成交额取前 N 只 + 写到独立集合」，两件事都不满足。
因此本脚本自己取宇宙，并把 `bar_store.COLL` 指到 `--collection`（默认
`daily_bars_wide`），完全不碰生产集合。

用法
----
    python -m backend.scripts.warm_wide_universe --dry-run
    python -m backend.scripts.warm_wide_universe --top 1200 --out /app/data/pool_wide2.txt

拉完再冻结一份快照（回测一律钉快照）：

    python -m backend.scripts.make_bars_snapshot --from daily_bars_wide \
        --collection daily_bars_wide_frozen --force
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timedelta

import pandas as pd

from backend.engine import bar_store

# 只取 A 股主体：沪市主板/科创板 + 深市主板/中小板/创业板。
# 用白名单而不是黑名单 —— ETF（51/56/58/159/588）、B 股（900/200）、北交所（8xx/4xx）
# 的代码段太杂，黑名单式排除很容易漏（第一版就漏了 510300 沪深300ETF）。
_STOCK_PREFIXES = (
    "600", "601", "603", "605", "688",              # 沪市
    "000", "001", "002", "003", "300", "301",       # 深市
)


def select_universe(df, *, top: int, min_amount: float) -> list[str]:
    """从全市场快照里挑出「成交额够大、能正常交易」的前 top 只股票代码。

    过滤顺序：6 位数字代码 → 剔除 ST/退市 → 剔除 ETF/指数/北交所 → 成交额门槛 → 按成交额降序。
    纯函数，方便单测（不碰网络、不碰库）。
    """
    if df is None or len(df) == 0:
        return []
    frame = df.copy()
    if "code" not in frame.columns or "amount" not in frame.columns:
        return []
    frame["code"] = frame["code"].astype(str).str.strip()
    frame = frame[frame["code"].str.fullmatch(r"\d{6}", na=False)]
    if "name" in frame.columns:
        name = frame["name"].astype(str)
        frame = frame[~name.str.contains("ST|退", na=False)]
    frame = frame[frame["code"].str.startswith(_STOCK_PREFIXES)]
    amount = pd.to_numeric(frame["amount"], errors="coerce")
    frame = frame.assign(_amount=amount)
    frame = frame[frame["_amount"].fillna(0) >= float(min_amount)]
    frame = frame.sort_values("_amount", ascending=False)
    out: list[str] = []
    for code in frame["code"].tolist():
        if code not in out:
            out.append(code)
        if len(out) >= max(0, int(top)):
            break
    return out


def select_from_meta(docs, *, top: int, listed_before: str = "") -> list[str]:
    """从 `stock_meta` 的文档里挑代码：只要 A 股主体，按上市日升序（老票优先）。

    为什么按上市日而不是成交额：东财快照接口在本机/容器里经常被掐（
    `RemoteDisconnected`），拿不到全市场成交额；`stock_meta` 是本地已有的全 A 名单，
    上市日越早、历史越长，越适合做多窗口回测。纯函数，方便单测。
    """
    out: list[str] = []
    seen: set[str] = set()
    rows = []
    for doc in docs or []:
        code = str((doc or {}).get("code") or "").strip()
        if not code.startswith(_STOCK_PREFIXES) or code in seen:
            continue
        listed = str((doc or {}).get("list_date") or "")[:10]
        if listed_before and listed and listed >= listed_before:
            continue
        seen.add(code)
        rows.append((listed or "9999-99-99", code))
    rows.sort()
    for _listed, code in rows:
        out.append(code)
        if len(out) >= max(0, int(top)):
            break
    return out


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="预热更宽的股票宇宙到独立集合")
    p.add_argument("--source", choices=("spot", "meta"), default="meta",
                   help="宇宙来源：spot=东财快照（需联网）；meta=本地 stock_meta 名单（默认）")
    p.add_argument("--listed-before", default="", help="meta 来源时只要这个日期之前上市的")
    p.add_argument("--top", type=int, default=1200, help="按成交额取前 N 只（默认 1200）")
    p.add_argument("--min-amount", type=float, default=1e8, help="成交额下限（默认 1 亿）")
    p.add_argument("--years", type=int, default=3, help="回补年数（默认 3）")
    p.add_argument("--collection", default="daily_bars_wide", help="目标集合名")
    p.add_argument("--out", default="", help="把选出的代码写到这个文件（每行一只）")
    p.add_argument("--sleep", type=float, default=0.1, help="每只之间的间隔秒数")
    p.add_argument("--limit", type=int, default=0, help="只拉前多少只（0=全部，便于试跑）")
    p.add_argument("--dry-run", action="store_true", help="只打印将要做什么")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.top <= 0:
        print("--top 必须为正数", file=sys.stderr)
        return 2

    from backend.engine.qbot_strategies import _fetch_daily_bars_extended

    bar_store.COLL = args.collection        # 之后所有 save_bars 都写到这里
    print(f"target collection = {bar_store.COLL}")

    if args.source == "meta":
        from backend.db import get_db
        docs = list(get_db()["stock_meta"].find({}, {"code": 1, "list_date": 1}))
        codes = select_from_meta(docs, top=args.top, listed_before=args.listed_before)
        print(f"stock_meta docs={len(docs)} selected={len(codes)}")
    else:
        from backend.engine.screener import _fetch_stock_spot_em
        spot = _fetch_stock_spot_em()
        codes = select_universe(spot, top=args.top, min_amount=args.min_amount)
        print(f"spot rows={0 if spot is None else len(spot)} selected={len(codes)}")
    if not codes:
        print("没有选出任何代码（快照为空或门槛太严）", file=sys.stderr)
        return 1
    if args.limit > 0:
        codes = codes[: args.limit]
        print(f"限流试跑，只处理前 {len(codes)} 只")

    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write("\n".join(codes) + "\n")
        print(f"写出 {args.out}（{len(codes)} 行）")

    if args.dry_run:
        print("dry-run：前 10 只 =", ", ".join(codes[:10]))
        return 0

    end = datetime.now().strftime("%Y-%m-%d")
    start = (datetime.now() - timedelta(days=365 * max(1, args.years) + 30)).strftime("%Y-%m-%d")
    ok = failed = 0
    failures: list[str] = []
    for i, code in enumerate(codes, 1):
        try:
            _fetch_daily_bars_extended(code, start, end, "stock")
            ok += 1
        except Exception as exc:                      # 单只失败不该中断整批
            failed += 1
            failures.append(f"{code}({str(exc)[:60]})")
        if i % 50 == 0:
            print(f"  {i}/{len(codes)} ok={ok} failed={failed}", flush=True)
        time.sleep(max(0.0, args.sleep))

    print(f"done ok={ok} failed={failed}")
    for line in failures[:20]:
        print("  fail:", line)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
