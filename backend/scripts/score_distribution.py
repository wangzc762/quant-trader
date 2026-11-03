"""买入线 0.60 卡掉多少候选：分数分布审计（只读，不写库、不改库）。

为什么需要它
------------
选股的买入线（`signal_history.BUY_MIN`，见 `backend/engine/signal_history.py:171`）
是 0.60。但「卡掉多少」这个问题一直没有可核对的数字：看起来每天都有候选，
真正越过线的只有几只，剩余的是「分数不够」还是「数据不足」说不清。
本脚本只做一件事：把买入单 / 候选的分数拉出来，给出分位表和达标占比，
外带一份逐日最高分清单 —— 于是「0.60 到底卡在哪」可以直接看 p90 与 max。

两个来源，口径不同，不能混算
----------------------------
1. `--orders <json>`：`backtest_pool.py` 产出的回测 JSON，形如
   `{"metrics": {...}, "orders": [{"date","code","action","price","quantity",
   "amount","score","features":{"score": ...}}]}`。只取 `action == "买入"`
   的订单：卖出单的 `score` 是**平仓信号**的分，混进来会把分布整体拉低。
   分数优先取 `features["score"]`（`extract_features` 写入的评估分），
   只有 features 缺失或不可用时才退回顶层 `score`
   （见 `backend/engine/backtest.py:314-335`：extract_features 返回 None 时
   订单里根本没有 features 键）。
2. `--mongo`：Mongo `screening_results` 里最近 `--days` 天的文档，
   形如 `{"screened_at", "candidates": [{"code","score","qbot_evaluable",...}]}`。
   跳过 `qbot_evaluable` 显式为 False 的候选 —— 它们的 `score` 是数据不足时
   给的**中性占位分**（`backend/engine/screener.py:1198`），算进去会伪造出
   一条「卡在 0.5 附近」的假分布。

分数口径
--------
- 只接受**有限**数值：None、`"nan"`、`"abc"`、`True/False` 一律跳过。
  NaN 不是「很小的分」，它参与 `>= 0.60` 恒为 False、参与排序会污染 p90。
- `features.score` 不可用（缺失 / None / "nan"）时退回顶层 `score`，而不是
  整单丢弃：这些是历史订单，丢掉等于悄悄缩小分母。
- 分位用线性插值（inclusive 口径，位置 = (n-1) × q），与 numpy.percentile、
  Excel PERCENTILE.INC、`statistics.quantiles(method="inclusive")` 一致。
  自己实现 `_quantile` 只为让 n=1 退化得干净：`statistics.quantiles` 在
  n<2 时直接抛 StatisticsError，调用方还得多写一层分支。
- 边界一律「含端点」：`>= 0.60` 算达标；某天 max 恰好等于 0.60 **不算**
  「低于阈值」（`below_threshold` 用严格 `<`）。分数落库时已 `round(..., 3)`，
  不会出现 0.5999999 这种浮点尾巴。

跑法
----
    python -m backend.scripts.score_distribution --orders backtest.json
    python -m backend.scripts.score_distribution --mongo --days 30 --out daily.csv
    python -m backend.scripts.score_distribution --orders bt.json --threshold 0.65 --quiet

退出码：0 正常；2 参数错误 / 来源缺省或重复 / 回测 JSON 不存在或不是合法 JSON；
1 读库失败或写 CSV 失败。分数为空（例如这段时间没有买入单）算正常结果，退出 0 ——
「一只都没买」本身就是审计要回答的问题，不该被当成错误藏起来。
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import math
import os
import sys
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

BUY_ACTION = "买入"
DEFAULT_THRESHOLD = 0.60
DEFAULT_DAYS = 30
COLLECTION = "screening_results"
CSV_HEADER = ("date", "n", "max", "below_threshold")
PERCENTILE_KEYS = ("min", "p25", "p50", "p75", "p90", "max")
_QUANTILES = (("p25", 0.25), ("p50", 0.50), ("p75", 0.75), ("p90", 0.90))
# 只取统计需要的三个字段：candidates 里的 qbot_evaluable/score 在数组内，
# 整数组投影即可拿到，不必再挑子字段。
_PROJECTION = {"candidates": 1, "date": 1, "screened_at": 1}


# ── 纯函数：取分（测试只需要这一层，不碰库、不碰网络）──────────────────────

def _as_score(value) -> float | None:
    """把各种来源的分数归一成有限 float；不可用返回 None。

    刻意不收 `bool`：`True` 会被 `float()` 当成 1.0，混进分布里就是一条
    凭空出现的满分记录。NaN/±inf 同 None —— 它们不是「很小的分」。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)          # 兼容 numpy.float64 / Decimal / "0.61"
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _iter_buy_orders(payload):
    """按顺序产出买入单 dict。容错处理 None / 裸列表 / 脏 orders。"""
    if isinstance(payload, dict):
        orders = payload.get("orders")
    elif isinstance(payload, (list, tuple)):
        orders = payload               # 允许直接吃 orders 列表（调试时方便）
    else:
        return
    if not isinstance(orders, (list, tuple)):
        return
    for order in orders:
        if not isinstance(order, dict):
            continue
        # 历史导出里出现过 " 买入 "（带空白）—— 不能因此漏掉整笔单
        if str(order.get("action") or "").strip() != BUY_ACTION:
            continue
        yield order


def _order_score(order: dict) -> float | None:
    """订单分数：features.score 优先，不可用时退回顶层 score。"""
    features = order.get("features")
    if isinstance(features, dict):
        score = _as_score(features.get("score"))
        if score is not None:
            return score
    return _as_score(order.get("score"))


def scores_from_orders(payload) -> list[float]:
    """回测 JSON → 买入单分数列表（保持订单原顺序）。

    `payload` 可以是完整回测结果 `{"metrics":..., "orders":[...]}`，也可以
    直接是 orders 列表。只收 `action == "买入"`；卖出的 `score` 是平仓信号
    的分，口径完全不同。
    """
    scores: list[float] = []
    for order in _iter_buy_orders(payload):
        score = _order_score(order)
        if score is not None:
            scores.append(score)
    return scores


def _is_unevaluable(value) -> bool:
    """`qbot_evaluable` 是否**显式**表示「数据不足」。

    与 `screener._qbot_evaluable_value`（`backend/engine/screener.py:1198`）
    反着用：只有显式 False（以及历史文档里的 "false"/"0"/"no" 字符串、0）
    才算不可评估；None / 缺键 / NaN 一律当作可评估 —— 老文档没有这个键，
    不能因此把整批候选从分母里抹掉。
    """
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().lower() in ("false", "0", "no")
    if isinstance(value, bool):
        return not value
    try:
        if value != value:             # NaN 不等于自身（不依赖 numpy/pandas）
            return False
    except Exception:                  # pd.NA 的三值逻辑在比较上会抛异常
        return False
    try:
        return not bool(value)
    except Exception:
        return False


def scores_from_screening_docs(docs) -> list[float]:
    """`screening_results` 文档 → 候选分数列表（按文档、候选的原顺序）。

    跳过 `qbot_evaluable` 显式 False 的候选：那是数据不足时的中性占位分，
    计入会让分布多出一堆「恰好 0.5」的假样本。非 dict 文档 / candidates
    不是列表 / 候选不是 dict 一律跳过，不让脏文档打断整批。
    """
    scores: list[float] = []
    for doc in docs or ():
        if not isinstance(doc, dict):
            continue
        candidates = doc.get("candidates")
        if not isinstance(candidates, (list, tuple)):
            continue
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            if _is_unevaluable(candidate.get("qbot_evaluable")):
                continue
            score = _as_score(candidate.get("score"))
            if score is not None:
                scores.append(score)
    return scores


# ── 纯函数：逐日归组 / 分位 / 占比 ──────────────────────────────────────────

def _day(value) -> str | None:
    """日期归一成 `YYYY-MM-DD`；空值返回 None。

    库里正常是 `datetime`（`screener._build_doc`），回测里是字符串；`str()`
    后的前 10 位对两者都对。历史文档里还出现过 "2026-09-08 18:44:54"。
    """
    if value is None:
        return None
    text = str(value).strip()
    return text[:10] if text else None


def scores_by_date_from_orders(payload) -> dict[str, list[float]]:
    """回测 JSON → `{日期: [买入分数]} `。没有日期的订单只进全局分布，不进逐日表。"""
    grouped: dict[str, list[float]] = {}
    for order in _iter_buy_orders(payload):
        score = _order_score(order)
        day = _day(order.get("date"))
        if score is None or day is None:
            continue
        grouped.setdefault(day, []).append(score)
    return grouped


def scores_by_date_from_screening_docs(docs) -> dict[str, list[float]]:
    """筛选文档 → `{日期: [候选分数]}`。日期取 `date`，缺失时退回 `screened_at`。

    同一天可能有多份快照（real / sim 等不同 mode），这里合并统计 —— 逐日表
    关心的是「这一天最好的一只多少分」，而不是某个 mode 的分数。
    """
    grouped: dict[str, list[float]] = {}
    for doc in docs or ():
        if not isinstance(doc, dict):
            continue
        day = _day(doc.get("date")) or _day(doc.get("screened_at"))
        if day is None:
            continue
        for candidate in doc.get("candidates") or ():
            if not isinstance(candidate, dict):
                continue
            if _is_unevaluable(candidate.get("qbot_evaluable")):
                continue
            score = _as_score(candidate.get("score"))
            if score is None:
                continue
            grouped.setdefault(day, []).append(score)
    return grouped


def _quantile(ordered: list[float], q: float) -> float:
    """已排序列表的 q 分位（线性插值，inclusive 口径）。

    位置 `pos = (n-1) * q`，落在 `lo` 与 `hi` 之间按小数部分线性插值；
    n==1 时直接返回该值（调用方已保证非空）。
    """
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * q
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def percentiles(values) -> dict:
    """分位表 `{"n","min","p25","p50","p75","p90","max"}`。

    空输入时除 `n=0` 外全为 None —— 不用 0.0：0 分和「没有数据」是两件事。
    n==1 时所有分位都等于该值（`_quantile` 的退化分支）。
    """
    ordered = sorted(values or ())
    if not ordered:
        return {"n": 0, "min": None, "p25": None, "p50": None,
                "p75": None, "p90": None, "max": None}
    result = {"n": len(ordered), "min": ordered[0]}
    for key, q in _QUANTILES:
        result[key] = _quantile(ordered, q)
    result["max"] = ordered[-1]
    return result


def above_share(values, threshold: float = DEFAULT_THRESHOLD) -> float | None:
    """`>= threshold` 的占比（0~1）；空列表返回 None（不是 0.0）。

    边界含端点：正好 0.60 算达标。空输入返回 None 是为了让调用方能区分
    「没有候选」和「候选全都没过线」—— 后者是 0.0，是个有价值的结论。
    """
    data = list(values or ())
    if not data:
        return None
    hits = sum(1 for value in data if value >= threshold)
    return hits / len(data)


def daily_max(scores_by_date: dict[str, list[float]],
              threshold: float = DEFAULT_THRESHOLD) -> list[dict]:
    """逐日一行 `{"date","n","max","below_threshold"}`，按日期升序。

    `below_threshold` = 当天 max **严格小于**阈值：max 恰好等于 0.60 的那天
    有票达标，不能算「低于阈值」。空列表的日期不出行（当天没有可统计的分数），
    否则会出现 max=None 的行，CSV 里也没法解释。
    """
    rows: list[dict] = []
    for day, values in (scores_by_date or {}).items():
        clean = [value for value in (_as_score(v) for v in values or ())
                 if value is not None]
        if not clean:
            continue
        date_str = _day(day)
        if date_str is None:
            continue
        top = max(clean)
        rows.append({"date": date_str, "n": len(clean), "max": top,
                     "below_threshold": top < threshold})
    rows.sort(key=lambda row: row["date"])
    return rows


def to_csv(rows) -> str:
    """逐日表 → CSV 文本（无 BOM、行尾 `\\n`，Windows 上直接跟 Excel 打交道也不乱）。

    分位数固定 4 位小数：分数本身最多 4 位（回测 round 到 3 位，筛选到 4 位），
    多出来的只是浮点尾巴。`below_threshold` 写 `true`/`false` 小写，
    pandas/Excel 都能直接认成布尔。
    """
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(CSV_HEADER)
    for row in rows or ():
        top = row.get("max")
        writer.writerow([
            str(row.get("date") or ""),
            int(row.get("n") or 0),
            "" if top is None else f"{float(top):.4f}",
            "true" if row.get("below_threshold") else "false",
        ])
    return buf.getvalue()


# ── 数据来源 ────────────────────────────────────────────────────────────────

def _load_docs_from_mongo(days: int) -> list[dict]:
    """读最近 `days` 天的 `screening_results` 文档。

    **延迟 import**：`backend.db` 会拉起 pymongo（生产机上还要建连）。`--orders`
    分支和整个单测都不该碰它 —— 本函数之外的任何 import 都把这条路堵死了，
    单测里 `test_module_top_level_does_not_import_mongo` 就是钉这一点的。

    库名口径与 `backend/db.py:137` 的 `get_db()` 保持一致（`MONGODB_DATABASE`，
    默认 `quant_trader`）；刻意不直接调 `get_db()`：它会把 `_db` 缓存起来，
    排查「这次到底连的哪个库」时反而多一层遮蔽。连不上就抛错，绝不返回空列表 ——
    空列表会被报告读成「这段时间没有候选」，那是最容易被当成结论的一种失败。
    """
    from backend.db import get_mongo_client      # noqa: PLC0415 - 只走 --mongo 分支

    client = get_mongo_client()
    if client is None:
        raise RuntimeError("Mongo 不可用（get_mongo_client() 返回 None）")

    db_name = os.getenv("MONGODB_DATABASE", "quant_trader")
    collection = client[db_name][COLLECTION]

    since = datetime.now() - timedelta(days=days)
    # 生产文档写的是 datetime，但历史文档里出现过字符串时间。Mongo 的 $gte
    # 只跟同类型比较，所以两条边界都要给；字符串边界必须用同样的
    # "%Y-%m-%d %H:%M:%S" 格式 —— 用 ISO 的 'T' 会让同一天的字符串文档
    # 因为 ' '(0x20) < 'T'(0x54) 而全部漏掉。
    query = {"$or": [
        {"screened_at": {"$gte": since}},
        {"screened_at": {"$gte": since.strftime("%Y-%m-%d %H:%M:%S")}},
    ]}
    return list(collection.find(query, projection=_PROJECTION))


def _write_csv(path: str, rows: list[dict]) -> None:
    """写逐日 CSV（UTF-8 无 BOM，`newline=""` 防止 Windows 把 `\\n` 翻成 `\\r\\n`）。"""
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(to_csv(rows))


# ── 报告 ────────────────────────────────────────────────────────────────────

def _fmt(value, digits: int = 4) -> str:
    """分数格式化；None 打成 `—`，避免和 0.0000 混淆。"""
    return "—" if value is None else f"{value:.{digits}f}"


def _print_report(scores, daily, threshold: float, *,
                  quiet: bool, source: str) -> None:
    """stdout：分位表 + 达标占比 + 低于阈值的天数占比（`--quiet` 只留后两行）。"""
    stats = percentiles(scores)
    if not quiet:
        print(f"分数分布（来源：{source}；买入线 {threshold:.2f}）")
        for key in ("n",) + PERCENTILE_KEYS:
            print(f"  {key:<5}{_fmt(stats[key]) if key != 'n' else stats['n']}")

    share = above_share(scores, threshold)
    share_text = "无数据" if share is None else f"{share * 100:.1f}%"
    print(f">= {threshold:.2f} 占比 {share_text}（n={len(scores)}）")

    total_days = len(daily)
    below_days = sum(1 for row in daily if row["below_threshold"])
    day_text = "无数据" if not total_days else f"{below_days / total_days * 100:.1f}%"
    print(f"低于阈值的天数占比 {day_text}（{below_days}/{total_days} 天）")


# ── CLI ─────────────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.score_distribution",
        description="买入线 0.60 卡掉多少候选：回测订单 / 筛选候选的分数分布审计（只读）。",
        epilog=("示例：python -m backend.scripts.score_distribution "
                "--orders backtest.json --out daily.csv"),
    )
    parser.add_argument("--orders", default="", metavar="JSON",
                        help="回测 JSON 路径（backtest_pool.py 的产出）")
    parser.add_argument("--mongo", action="store_true",
                        help="改从 Mongo screening_results 读最近 --days 天")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS,
                        help=f"只统计最近 N 天（仅 --mongo 有效，默认 {DEFAULT_DAYS}）")
    parser.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD,
                        help=f"买入线阈值（默认 {DEFAULT_THRESHOLD:.2f}）")
    parser.add_argument("--out", default="", metavar="CSV",
                        help="逐日表 CSV 输出路径（可选）")
    parser.add_argument("--quiet", action="store_true",
                        help="不打分位表，只打两行结论")
    return parser


def _fail(message: str) -> int:
    """致命错误统一走这里：写 stderr 并返回退出码 2。

    刻意不用 `parser.error()`：它抛 SystemExit，`main()` 就没法「返回」退出码，
    而调用方（和单测）要的是一个 int。
    """
    print(f"错误：{message}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING if args.quiet else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    # 来源必须恰好一个：两个都算会把「回测里的分」和「筛选里的分」混进同一个
    # 分母 —— 两套来源的分数口径不同，混出来的占比没有意义。
    if args.orders and args.mongo:
        return _fail("--orders 与 --mongo 只能给一个（两套来源口径不同，不能混算）")
    if not args.orders and not args.mongo:
        return _fail("必须给一个来源：--orders <回测 JSON> 或 --mongo")
    if args.days <= 0:
        return _fail("--days 必须为正整数")

    if args.orders:
        path = args.orders
        if not os.path.isfile(path):
            return _fail(f"回测 JSON 不存在或不是文件：{path}")
        try:
            # utf-8-sig：兼容从 Excel/Windows 导出时带的 BOM
            with open(path, "r", encoding="utf-8-sig") as handle:
                payload = json.load(handle)
        except OSError as exc:
            return _fail(f"读不了 --orders {path}：{exc}")
        except ValueError as exc:
            return _fail(f"--orders {path} 不是合法 JSON：{exc}")
        scores = scores_from_orders(payload)
        grouped = scores_by_date_from_orders(payload)
        source = f"--orders {path}"
    else:
        try:
            docs = _load_docs_from_mongo(args.days)
        except Exception as exc:                # noqa: BLE001 - 读库失败统一退出 1
            print(f"错误：读取 Mongo {COLLECTION} 失败：{exc}", file=sys.stderr)
            return 1
        scores = scores_from_screening_docs(docs)
        grouped = scores_by_date_from_screening_docs(docs)
        source = f"--mongo 近 {args.days} 天"
        logger.info("读到 %d 份筛选文档，%d 个可评估候选", len(docs), len(scores))

    daily = daily_max(grouped, args.threshold)
    _print_report(scores, daily, args.threshold, quiet=args.quiet, source=source)

    if args.out:
        try:
            _write_csv(args.out, daily)
        except OSError as exc:
            print(f"错误：写不了 --out {args.out}：{exc}", file=sys.stderr)
            return 1
        print(f"逐日表已写入 {args.out}")

    logger.info("分数分布审计完成：%d 个分数，%d 天，来源 %s",
                len(scores), len(daily), source)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
