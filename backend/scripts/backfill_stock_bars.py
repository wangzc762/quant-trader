"""个股日线回补（MongoDB `daily_bars`）：幂等、可限速、按缺口分段。

为什么要它
----------
三年期个股回测缺历史 K 线：`daily_bars` 里 428 只标的只有 4 只有 2026 年前的
序列（HANDOFF.md:668）。日常链路（`bar_store.warmup` / `prefetch_bars`）补的是
「最近一段」，补不了三年前的窗口，所以单独做一个按缺口分段的回补脚本。

取数、写库都复用现有实现
------------------------
- 取数：`qbot_strategies._fetch_daily_bars_extended(code, start, end, itype)`。
  它负责换源（东财 → 新浪 → 腾讯 → BaoStock）、前复权基准校验、除权除息后的
  整段重建。自己写 akshare 调用会绕过这些校验，把不同复权基准的序列混进同一个
  (code, date) —— 那正是 `bar_store` 花大力气在防的事。
  不用 `_fetch_daily_bars`：它的窗口固定为「锚点往前 400 天」且只返回
  `tail(180)`，撑不起三年区间。
- 写库：`bar_store.save_bars(code, df, src)`，唯一写路径。一条文档 =
  一个 (code, date)，`_id = f"{code}_{date}"`，字段：
  `_id / code / date / open / high / low / close / volume / amount / src /
  updated_at / partial`。

幂等
----
`bar_store.coverage(code)` 给出 (最早, 最晚, 条数)：只补头、尾两段缺口，段边界
与库存重叠 `OVERLAP_DAYS` 天（与 `bar_store.gap_start` 的 5 天一致）—— 跨源时
`basis_matches` 要 ≥3 个交易日才能判基准，没有重叠它会直接拒绝落库。
`save_bars` 按 `_id` upsert，重复执行不会产生冗余文档。

边界（写在这里，免得被当成 bug 查）
----------------------------------
- 覆盖判断是**日期口径**：`--end 2026-10-31`（周六）时库存停在 10-30 也算有
  尾部缺口，会多拉一次重叠 5 天的区间。不会重复写库，只多一次请求。要精确到
  交易日就得引交易日历，脚本刻意不依赖它（回测补数要能在离线机器上跑）。
- 只补头尾，不查中间空洞：`coverage()` 只给最早/最晚/条数。中途缺一段（例如
  上次只写了半段）看不出来 —— 用 `--force` 整段重拉。

跑法
----
    python -m backend.scripts.backfill_stock_bars \\
        --codes 600519,000858 --start 2023-01-01 --end 2026-10-31 \\
        [--workers 2] [--sleep 0.2] [--from-file codes.txt] [--limit N] [--force]
"""
from __future__ import annotations

import argparse
import logging
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from backend.engine import bar_store

logger = logging.getLogger(__name__)

DEFAULT_WORKERS = 2       # 并发取数：akshare 单连接够用，再高只会更容易被限流
DEFAULT_SLEEP = 0.2       # 相邻两次请求的最小间隔（秒），全进程共享
DEFAULT_RETRIES = 2       # 首次之外再试 2 次
RETRY_BACKOFF = 1.0       # 指数退避基数：1s、2s、4s……
# 缺口段与库存的重叠天数。与 `bar_store.gap_start(overlap_days=5)` 保持一致：
# 跨源落库前要用重叠区间比前复权基准，而 `basis_matches` 要求至少 3 个交易日，
# 一段完全没重叠的增量会被它判成「无法判定」而整段拒写。
OVERLAP_DAYS = 5

_CODE_RE = re.compile(r"^\d{6}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# ── 入参清洗 ────────────────────────────────────────────────────────────────

def _parse_date(value, field: str) -> str:
    """校验并归一成 YYYY-MM-DD。日期串的比较在本脚本里到处用，格式必须统一。"""
    text = str(value or "").strip()[:10]
    if not _DATE_RE.match(text):
        raise ValueError(f"{field} 需要 YYYY-MM-DD，收到 {value!r}")
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"{field} 不是合法日期：{value!r}") from exc
    return text


def _shift(date_str: str, days: int) -> str:
    return (datetime.strptime(date_str, "%Y-%m-%d")
            + timedelta(days=days)).strftime("%Y-%m-%d")


def _norm_code(raw) -> str | None:
    """`600519.SH` → `600519`；不是 6 位数字就返回 None。

    刻意不学 `bar_store._norm` 的 `zfill(6)`：那是内部读路径对已有数据的宽容，
    而这里是**用户输入**——把 5 位的 60051 补成 060051 会静默回补另一只票。
    """
    text = str(raw or "").strip().split(".")[0].strip()
    return text if _CODE_RE.match(text) else None


def _normalize_codes(codes) -> tuple[list[str], list[str]]:
    """去重保序，返回 (合法代码, 非法输入)。非法的不静默丢弃，由调用方计数。"""
    if isinstance(codes, str):
        codes = [c for c in re.split(r"[,;\s]+", codes) if c]
    valid: list[str] = []
    invalid: list[str] = []
    seen: set[str] = set()
    for raw in codes or []:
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


# ── 缺口计算 ────────────────────────────────────────────────────────────────

def _merge_ranges(segs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """合并重叠/相邻的段，避免对同一片日期发两次请求。"""
    merged: list[list[str]] = []
    for start, end in sorted(segs):
        if start > end:
            continue
        if merged and start <= _shift(merged[-1][1], 1):
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(s, e) for s, e in merged]


def missing_ranges(code: str, start: str, end: str, *, force: bool = False
                   ) -> list[tuple[str, str]]:
    """算出 `[start, end]` 里还缺的日期段（升序、已合并）。空列表 = 已覆盖。

    只看头尾两段：`coverage()` 只给最早/最晚/条数，查不出中间空洞。
    段边界故意与库存重叠 `OVERLAP_DAYS` 天（见模块注释）。
    """
    if force:
        return [(start, end)]
    first, last, count = bar_store.coverage(code)
    if not count or not first or not last:
        return [(start, end)]                      # 空库：整段都要
    segs: list[tuple[str, str]] = []
    if start < first:                              # 头部缺口
        segs.append((start, min(end, _shift(first, OVERLAP_DAYS))))
    if end > last:                                 # 尾部缺口（日常增量就这一段）
        segs.append((max(start, _shift(last, -OVERLAP_DAYS)), end))
    return _merge_ranges(segs)


# ── 取数与写库（两个薄封装，便于测试打桩）──────────────────────────────────

def _fetch_window(code: str, start: str, end: str,
                  instrument_type: str | None = None):
    """调现有取数函数。返回 DataFrame 或 None（现有实现内部已经落库）。"""
    from backend.engine.qbot_strategies import _fetch_daily_bars_extended
    return _fetch_daily_bars_extended(code, start, end, instrument_type)


def _persist(code: str, df) -> int:
    """用现有写入函数落库（按 `_id = code_date` upsert），返回写入行数。"""
    src = (getattr(df, "attrs", None) or {}).get("source") or "em"
    return bar_store.save_bars(code, df, src=src)


def _rows_in_range(code: str, start: str, end: str) -> int:
    """库里该代码在区间内的定稿 K 线根数（`load_bars` 会滤掉 partial）。"""
    df = bar_store.load_bars(code, start=start, end=end)
    return 0 if df is None else len(df)


class _Pacer:
    """全进程共享的最小请求间隔。

    每个 worker 各自 `sleep(0.2)` 挡不住打点：两个线程会在同一刻发出请求，
    瞬时 QPS 翻倍 —— 限流打的就是瞬时速率。所以间隔要在进程级串起来：
    取到「下一个可发时刻」再各自等待，重试的请求同样受它约束。
    """

    def __init__(self, interval: float):
        self.interval = max(0.0, float(interval or 0.0))
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        if self.interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            delay = self._next - now
            if delay > 0:
                time.sleep(delay)
                now = self._next
            self._next = now + self.interval


def _fetch_segment(code: str, start: str, end: str, instrument_type: str | None,
                   *, pacer: _Pacer, retries: int) -> int:
    """拉一段并落库，返回新增根数。失败重试 `retries` 次，指数退避。

    现有取数函数把网络异常吞在内部：东财失败转 BaoStock，两条路都断就
    **一声不响地返回 None**。所以「返回 None 且库存条数没长」也必须算一次失败
    尝试，否则回补会把「什么都没拉到」记成成功 —— `warmup` 当初把 0 只成功记成
    succeeded 就是这个病。
    """
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        pacer.wait()
        before = bar_store.coverage(code)[2]
        try:
            df = _fetch_window(code, start, end, instrument_type)
        except Exception as exc:                    # noqa: BLE001 - 单只失败不能拖垮整批
            last_err = exc
        else:
            if df is not None:                      # 取数函数返回了数据 → 我们自己落库
                return _persist(code, df)
            added = max(0, bar_store.coverage(code)[2] - before)
            if added:                               # 取数函数内部已落库
                return added
            if _rows_in_range(code, start, end):
                # 段内本来就有数据（重叠段、或 end 落在周末）：这次没新增，不算失败
                return 0
            last_err = RuntimeError("区间内没有任何数据（停牌/退市/上游缺数据）")

        if attempt < retries:
            delay = RETRY_BACKOFF * (2 ** attempt)
            logger.info("重试 %s %s..%s（第 %d/%d 次，%.1fs 后）：%s",
                        code, start, end, attempt + 1, retries, delay, last_err)
            time.sleep(delay)
    raise last_err if last_err is not None else RuntimeError("取数失败")


def _backfill_one(code: str, start: str, end: str, *, pacer: _Pacer,
                  retries: int, force: bool) -> dict:
    """单只标的：算缺口 → 逐段拉取。任何异常都收敛成 failed，不往外抛。"""
    out = {"code": code, "status": "skipped", "rows": 0, "error": None}
    try:
        segments = missing_ranges(code, start, end, force=force)
        if not segments:
            logger.info("跳过 %s：库存已覆盖 %s..%s", code, start, end)
            return out
        itype = bar_store.guess_type(code)           # ETF 代码要走 ETF 取数口径
        rows, errors = 0, []
        for seg_start, seg_end in segments:
            try:
                rows += _fetch_segment(code, seg_start, seg_end, itype,
                                       pacer=pacer, retries=retries)
            except Exception as exc:                 # noqa: BLE001
                errors.append(f"{seg_start}..{seg_end}: {str(exc)[:120]}")
                logger.warning("回补 %s 失败（%s..%s）：%s",
                               code, seg_start, seg_end, exc)
        if errors:
            return {**out, "status": "failed", "rows": rows,
                    "error": "; ".join(errors)}
        logger.info("回补 %s：%d 段，新增 %d 根（%s..%s）",
                    code, len(segments), rows, start, end)
        return {**out, "status": "ok", "rows": rows}
    except Exception as exc:                         # noqa: BLE001
        logger.warning("回补 %s 失败：%s", code, exc)
        return {**out, "status": "failed", "error": str(exc)[:160]}


# ── 公开入口 ────────────────────────────────────────────────────────────────

def backfill(codes, start: str, end: str, *, batch_sleep: float = 0.0,
             workers: int = DEFAULT_WORKERS, retries: int = DEFAULT_RETRIES,
             force: bool = False) -> dict:
    """按缺口回补个股日线，返回 `{"ok", "skipped", "failed", "rows"}`。

    - `ok`      本次成功补齐的标的数
    - `skipped` 库存已覆盖整段、一次请求都没发的标的数
    - `failed`  重试后仍失败（含非法代码、区间内取不到任何数据）的标的数
    - `rows`    本次新增的 K 线根数（幂等：同一条命令第二次跑 `rows=0`）

    `batch_sleep` 是相邻两次请求的最小间隔（秒），由 `_Pacer` 在进程级串起来，
    重试请求也算一次；`workers` 是并发数，单只失败只记日志、不影响其它标的；
    `force=True` 忽略库存覆盖整段重拉（用于中途空洞）。
    """
    start = _parse_date(start, "start")
    end = _parse_date(end, "end")
    if start > end:
        raise ValueError(f"start={start} 晚于 end={end}")

    symbols, invalid = _normalize_codes(codes)
    stats = {"ok": 0, "skipped": 0, "failed": len(invalid), "rows": 0}
    for bad in invalid:
        logger.warning("非法代码 %r：需要 6 位数字（可带 .SH/.SZ 后缀）", bad)
    if not symbols:
        logger.warning("没有可回补的代码")
        return stats

    retries = max(0, int(retries))
    workers = max(1, min(int(workers or 1), len(symbols)))
    pacer = _Pacer(batch_sleep)
    logger.info("回补开始：%d 只，%s..%s，workers=%d，间隔 %.2fs，重试 %d 次%s",
                len(symbols), start, end, workers, pacer.interval, retries,
                "，force" if force else "")

    if workers == 1:
        results = [_backfill_one(c, start, end, pacer=pacer,
                                 retries=retries, force=force) for c in symbols]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(
                lambda c: _backfill_one(c, start, end, pacer=pacer,
                                        retries=retries, force=force),
                symbols))

    failures = []
    for item in results:
        stats[item["status"]] += 1
        stats["rows"] += int(item["rows"] or 0)
        if item["status"] == "failed":
            failures.append(f"{item['code']}({item['error']})")
    logger.info("回补完成：ok=%d skipped=%d failed=%d rows=%d",
                stats["ok"], stats["skipped"], stats["failed"], stats["rows"])
    if failures:
        logger.warning("失败 %d 只：%s%s", len(failures), "；".join(failures[:10]),
                       " 等" if len(failures) > 10 else "")
    return stats


# ── CLI ─────────────────────────────────────────────────────────────────────

def _read_codes_file(path: str) -> list[str]:
    """读代码文件：每行一个，空行与 `#` 注释跳过。utf-8-sig 兼容 Excel 导出。"""
    out: list[str] = []
    with open(path, "r", encoding="utf-8-sig") as fh:
        for line in fh:
            text = line.strip()
            if text and not text.startswith("#"):
                out.append(text)
    return out


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.backfill_stock_bars",
        description="个股日线回补：按 daily_bars 的缺口分段拉取，幂等、可限速。",
        epilog="示例：python -m backend.scripts.backfill_stock_bars "
               "--codes 600519,000858 --start 2023-01-01 --end 2026-10-31 "
               "--workers 2 --sleep 0.2",
    )
    parser.add_argument("--codes", default="",
                        help="逗号分隔的代码，如 600519,000858.SZ")
    parser.add_argument("--from-file", default="", metavar="PATH",
                        help="代码文件，每行一个（# 开头为注释）")
    parser.add_argument("--start", required=True, help="起始日 YYYY-MM-DD（含）")
    parser.add_argument("--end", required=True, help="结束日 YYYY-MM-DD（含）")
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS,
                        help=f"并发数（默认 {DEFAULT_WORKERS}）")
    parser.add_argument("--sleep", type=float, default=DEFAULT_SLEEP,
                        help=f"每次请求之间的最小间隔秒数（默认 {DEFAULT_SLEEP}）")
    parser.add_argument("--retries", type=int, default=DEFAULT_RETRIES,
                        help=f"失败重试次数（默认 {DEFAULT_RETRIES}，指数退避）")
    parser.add_argument("--limit", type=int, default=0,
                        help="最多处理前 N 只（0 = 全部，便于小批量试跑）")
    parser.add_argument("--force", action="store_true",
                        help="忽略库存覆盖整段重拉（补中间空洞用）")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    codes = [c for c in re.split(r"[,;\s]+", args.codes or "") if c]
    if args.from_file:
        try:
            codes += _read_codes_file(args.from_file)
        except OSError as exc:
            parser.error(f"读不了 --from-file {args.from_file}：{exc}")
    if not codes:
        parser.error("至少给出 --codes 或 --from-file")
    if args.workers < 1:
        parser.error("--workers 至少为 1")
    if args.limit < 0:
        parser.error("--limit 不能为负")
    if args.limit:
        codes = codes[:args.limit]

    try:
        stats = backfill(codes, args.start, args.end, batch_sleep=args.sleep,
                         workers=args.workers, retries=args.retries,
                         force=args.force)
    except ValueError as exc:
        parser.error(str(exc))

    print(f"回补完成 ok={stats['ok']} skipped={stats['skipped']} "
          f"failed={stats['failed']} rows={stats['rows']}")
    return 0 if stats["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
