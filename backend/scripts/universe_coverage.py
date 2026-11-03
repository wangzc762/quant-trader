"""日线覆盖审计（只读）：谁撑得起 3 年回测、谁只够近 1 年、谁完全没数据。

为什么需要它
------------
回测受 K 线覆盖限制：`daily_bars` 只有 428 只标的，其中能追到 2025 年中以前
的只有 33 只。`backfill_stock_bars.missing_ranges()` 只会补头、尾两段缺口，
中间空洞看不出来 —— 所以它回答不了「这只标的到底能不能跑 3 年回测」。
本脚本不补数，只出一份可核对的清单：哪些够 3 年、哪些只够近 1 年、哪些是空壳。

口径（全部来自 `bar_store.coverage`，不联网、不写库）
----------------------------------------------------
`bar_store.coverage(code)` 返回 `(first, last, n)`：最早日期、最晚日期、条数
（见 `backend/engine/bar_store.py:166`）。条数含当日未定稿的那一根（`coverage`
不像 `load_bars` 那样滤 `partial`），对 700/200 这种阈值来说 ±1 根无关紧要。

分档规则见 `classify()`：首根日期与根数**两个条件同时满足**才算够。
只卡首根会把「2015 年上市、库里只剩 30 根」的标的误判成 3 年 —— 中间空洞
正是 `missing_ranges()` 看不见、而这次审计要抓的东西。

代码来源优先级：`--codes-file` > `--codes` > Mongo `daily_bars` 的 distinct `code`
（库名走 `backend.db.get_db()`，集合名走 `bar_store.COLL`）。连不上库时退出码
2，**不会**当成「空库」静默通过 —— 那样报告会显示「全市场都没数据」，比报错
更容易骗过人。

跑法
----
    python -m backend.scripts.universe_coverage --out coverage.csv
    python -m backend.scripts.universe_coverage --codes 600519,000858 --limit 2
    python -m backend.scripts.universe_coverage --codes-file codes.txt --quiet

退出码：0 正常；2 参数或取代码来源失败（含连不上 Mongo）；1 写 CSV 失败。
"""
from __future__ import annotations

import argparse
import csv
import io
import logging
import re
import sys

from backend.engine import bar_store

logger = logging.getLogger(__name__)

# 分档阈值。3 年窗口按每年约 243 个交易日算 ≈ 729 根，取 700 留出停牌/长假；
# 1 年同理 243，取 200（约 82%）容忍停牌。首根日期是硬门槛：晚于窗口起点就
# 意味着窗口头部有一段是空的，均线/回撤类指标在窗口初期的值都不可信。
START_3Y = "2023-11-01"
START_1Y = "2025-11-01"
MIN_BARS_3Y = 700
MIN_BARS_1Y = 200

TIERS = ("3y", "1y", "none")
TIER_ORDER = {tier: i for i, tier in enumerate(TIERS)}
SAMPLE_SIZE = 10             # stdout 每档列出的示例只数
DEFAULT_OUT = "coverage.csv"
_CODE_RE = re.compile(r"^\d{6}$")


# ── 纯函数：分档 / 汇总 / 出表（测试只需这三块）────────────────────────────

def _day(value) -> str | None:
    """日期归一成 `YYYY-MM-DD`；空值返回 None。

    库里正常只存字符串（`save_bars` 写的是 `str(date)[:10]`），但历史数据里
    出现过 datetime —— `str()` 后的前 10 位仍然是对的，顺手兼容掉。
    """
    text = str(value or "").strip()[:10]
    return text or None


def _count(value) -> int:
    """条数转 int。None/脏值一律当 0：宁可判成「不够」也不要凭空多出 700 根。"""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def classify(first, n, *, start_3y: str = START_3Y, start_1y: str = START_1Y,
             min_bars_3y: int = MIN_BARS_3Y, min_bars_1y: int = MIN_BARS_1Y) -> str:
    """按「首根日期 + 根数」分档，返回 `"3y"` / `"1y"` / `"none"`。

    两个条件缺一不可：
    - 首根 ≤ 窗口起点：否则窗口头部是空的；
    - 根数 ≥ 阈值：否则中间有空洞（首根很早、条数很少正是「补过头没补身子」）。

    边界取「≤ / ≥」（含端点）：首根正好等于起点、根数正好等于阈值都算够。
    `first is None`（库里一根都没有）直接 none。
    """
    day = _day(first)
    if day is None:
        return "none"
    bars = _count(n)
    if day <= str(start_3y)[:10] and bars >= _count(min_bars_3y):
        return "3y"
    if day <= str(start_1y)[:10] and bars >= _count(min_bars_1y):
        return "1y"
    return "none"


def _tier_of(row: dict) -> str:
    """取一行的档位：自带合法 `tier` 就用它，否则现算。

    `first is None` 一律 none —— 否则一行 `{"first": None, "tier": "3y"}` 会同时
    被算进 3y 和 missing，破坏「三档互斥」这个前提。
    """
    if _day(row.get("first")) is None:
        return "none"
    tier = str(row.get("tier") or "").strip().lower()
    if tier in TIER_ORDER:
        return tier
    return classify(row.get("first"), row.get("bars"))


def summarize(rows: list[dict]) -> dict:
    """统计各档只数：`{"total","3y","1y","none","missing"}`。

    - `3y` / `1y` / `none` 互斥，三者相加 == `total`；
    - `missing` 是 `none` 的**子集**：`first is None`（一根都没有）的只数。
      单列是因为「完全没数据」和「有一点但不够」的处置完全不同：前者要去补，
      后者要判断是不是停牌/次新股。
    """
    out = {"total": 0, "3y": 0, "1y": 0, "none": 0, "missing": 0}
    for row in rows or ():
        out["total"] += 1
        out[_tier_of(row)] += 1
        if _day(row.get("first")) is None:
            out["missing"] += 1
    return out


def _ordered(rows: list[dict]) -> list[dict]:
    """清单顺序：档位（3y → 1y → none）、同档根数降序、再按代码升序。

    末位的代码键只是为了让同分行的顺序稳定 —— 否则同一份库两次导出的清单
    行序可能不一样，diff 起来全是噪声。
    """
    return sorted(rows or (), key=lambda r: (
        TIER_ORDER[_tier_of(r)], -_count(r.get("bars")), str(r.get("code") or "")))


def to_csv(rows: list[dict]) -> str:
    """生成 CSV 文本（无 BOM，行尾 `\\n`）：表头 `code,first,last,bars,tier`。

    按 tier（3y > 1y > none）再按 bars 降序 —— 打开清单第一眼看到的就是能跑
    3 年回测的那批。缺日期写成空单元格（不是 `None`），Excel/pandas 读进来
    不会被当成字符串。
    """
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["code", "first", "last", "bars", "tier"])
    for row in _ordered(rows):
        writer.writerow([
            str(row.get("code") or ""),
            _day(row.get("first")) or "",
            _day(row.get("last")) or "",
            _count(row.get("bars")),
            _tier_of(row),
        ])
    return buf.getvalue()


# ── 代码来源 ────────────────────────────────────────────────────────────────

def _norm_code(raw) -> str | None:
    """`600519.SH` → `600519`；不是 6 位数字返回 None。

    刻意不学 `bar_store._norm` 的 `zfill(6)`：那是对**库里已有数据**的宽容。
    这里处理的是用户输入，把 5 位的 60051 补成 060051 会静默审计成另一只票。
    """
    text = str(raw or "").strip().split(".")[0].strip()
    return text if _CODE_RE.match(text) else None


def _normalize_codes(values) -> tuple[list[str], list[str]]:
    """清洗代码：去重保序，返回 (合法, 非法)。非法的不静默丢弃，由调用方计数。"""
    if isinstance(values, str):
        values = [c for c in re.split(r"[,;\s]+", values) if c]
    valid: list[str] = []
    invalid: list[str] = []
    seen: set[str] = set()
    for raw in values or ():
        text = str(raw or "").strip()
        if not text or text.startswith("#"):
            continue
        code = _norm_code(text)
        if code is None:
            if text not in invalid:
                invalid.append(text)
            continue
        if code in seen:
            continue
        seen.add(code)
        valid.append(code)
    return valid, invalid


def _read_codes_file(path: str) -> list[str]:
    """读代码文件：每行一个，空行与 `#` 注释跳过。utf-8-sig 兼容 Excel 导出。"""
    with open(path, "r", encoding="utf-8-sig") as fh:
        return [line.strip() for line in fh
                if line.strip() and not line.strip().startswith("#")]


def _load_codes_from_db() -> list[str]:
    """Mongo `daily_bars` 里的全部 distinct `code`（已清洗、升序）。

    库名/集合名都复用现有代码：`backend.db.get_db()`（库名取 `MONGODB_DATABASE`，
    默认 `quant_trader`）+ `bar_store.COLL`。刻意不用 `bar_store._coll()`：
    它会 `create_index`，而本脚本是只读的。

    连不上就抛 `RuntimeError` —— 静默返回空列表会让报告显示「全市场都没数据」，
    那是最容易被当成「终于查清楚了」的一种失败。排序是为了 `--limit` 可复现：
    `distinct` 自身不保证顺序。
    """
    from backend.db import get_db
    db = get_db()
    if db is None:
        raise RuntimeError(
            "Mongo 不可用（get_db() 返回 None），取不到 daily_bars 的代码清单")
    try:
        raw = db[bar_store.COLL].distinct("code")
    except Exception as exc:                       # noqa: BLE001 - 统一成取源失败
        raise RuntimeError(f"读取 daily_bars.distinct('code') 失败：{exc}") from exc
    codes, invalid = _normalize_codes(raw)
    if invalid:
        logger.warning("库里 %d 个 code 不是 6 位数字，已跳过：%s",
                       len(invalid), invalid[:5])
    return sorted(codes)


# ── 逐只统计 ────────────────────────────────────────────────────────────────

def _coverage(code: str):
    """唯一的库读取入口（薄封装）。测试在这里打桩，就不必碰 Mongo。"""
    return bar_store.coverage(code)


def _collect_rows(codes) -> list[dict]:
    """逐只取 `coverage(code)` → 一行清单。单只异常只记日志，不中断整批。"""
    rows: list[dict] = []
    for code in codes:
        try:
            first, last, bars = _coverage(code)
        except Exception as exc:                   # noqa: BLE001 - 单只失败不能拖垮整批
            logger.warning("读取 %s 覆盖失败：%s", code, exc)
            first, last, bars = None, None, 0
        row = {"code": code, "first": _day(first), "last": _day(last),
               "bars": _count(bars)}
        row["tier"] = classify(row["first"], row["bars"])
        rows.append(row)
    return rows


# ── CLI ─────────────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.universe_coverage",
        description="日线覆盖审计（只读）：统计哪些标的撑得起 3 年 / 1 年回测。",
        epilog="示例：python -m backend.scripts.universe_coverage --out coverage.csv",
    )
    parser.add_argument("--codes-file", default="", metavar="PATH",
                        help="代码文件，每行一个（# 开头为注释），优先级最高")
    parser.add_argument("--codes", default="",
                        help="逗号分隔的代码，如 600519,000858")
    parser.add_argument("--out", default=DEFAULT_OUT, metavar="PATH",
                        help=f"CSV 输出路径（默认 {DEFAULT_OUT}）")
    parser.add_argument("--limit", type=int, default=0,
                        help="只审计前 N 只（0 = 全部，调试用）")
    parser.add_argument("--quiet", action="store_true",
                        help="只打一行汇总，不列每档示例、不打进度日志")
    return parser


def _fail(message: str) -> int:
    """致命错误统一走这里：写 stderr 并返回退出码 2。

    刻意不用 `parser.error()`：它抛 `SystemExit`，`main()` 就没法「返回」退出码，
    而调用方要的是一个 int。
    """
    print(f"错误：{message}", file=sys.stderr)
    return 2


def _resolve_codes(args) -> tuple[list[str], int | None]:
    """按优先级取代码，返回 `(代码清单, 退出码)`；退出码非 None 表示该中止。"""
    if args.limit < 0:
        return [], _fail("--limit 不能为负")

    if args.codes_file:
        try:
            raw = _read_codes_file(args.codes_file)
        except OSError as exc:
            return [], _fail(f"读不了 --codes-file {args.codes_file}：{exc}")
        if args.codes:
            logger.info("同时给了 --codes 与 --codes-file，按优先级只用文件里的代码")
    elif args.codes:
        raw = list(re.split(r"[,;\s]+", args.codes))
    else:
        logger.info("未指定代码来源，从 Mongo daily_bars 读 distinct code")
        try:
            raw = _load_codes_from_db()
        except Exception as exc:                   # noqa: BLE001 - 连不上库必须报错
            return [], _fail(str(exc))

    codes, invalid = _normalize_codes(raw)
    if invalid:
        logger.warning("跳过 %d 个非法代码（需要 6 位数字，可带 .SH/.SZ）：%s",
                       len(invalid), invalid[:5])
    if not codes:
        origin = "给定的代码" if (args.codes_file or args.codes) else "daily_bars"
        return [], _fail(f"{origin} 里没有任何合法代码（需要 6 位数字）")
    if args.limit:
        codes = codes[:args.limit]
    return codes, None


def _print_report(summary: dict, rows: list[dict], out_path: str,
                  *, quiet: bool = False) -> None:
    """stdout 汇总：一行总数 + 每档前 `SAMPLE_SIZE` 只示例（`--quiet` 只要前者）。"""
    total = summary["total"]
    ratio = f"{summary['3y'] / total * 100:.1f}%" if total else "0.0%"
    print(f"覆盖审计：{total} 只标的 → 3y {summary['3y']}（{ratio}）、"
          f"1y {summary['1y']}、none {summary['none']}"
          f"（其中完全无数据 {summary['missing']}）")
    print(f"清单已写入 {out_path}")
    if quiet:
        return
    ordered = _ordered(rows)
    for tier in TIERS:
        sample = [r for r in ordered if _tier_of(r) == tier][:SAMPLE_SIZE]
        if not sample:
            continue
        parts = []
        for row in sample:
            day = _day(row.get("first"))
            span = f"{day} 起" if day else "无数据"
            parts.append(f"{row.get('code')}({span}, {_count(row.get('bars'))} 根)")
        print(f"  [{tier}] 前 {len(sample)} 只：" + "、".join(parts))


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING if args.quiet else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    codes, rc = _resolve_codes(args)
    if rc is not None:
        return rc

    rows = _collect_rows(codes)
    summary = summarize(rows)

    try:
        with open(args.out, "w", encoding="utf-8", newline="") as fh:
            fh.write(to_csv(rows))
    except OSError as exc:
        print(f"错误：写不了 --out {args.out}：{exc}", file=sys.stderr)
        return 1

    _print_report(summary, rows, args.out, quiet=args.quiet)
    logger.info("覆盖审计完成：%d 只 → 3y=%d 1y=%d none=%d（完全无数据 %d），已写入 %s",
                summary["total"], summary["3y"], summary["1y"],
                summary["none"], summary["missing"], args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
