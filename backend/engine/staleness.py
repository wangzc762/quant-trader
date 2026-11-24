"""分数稳定性的经济价值：把「排名一致性」换算成「超额收益」（纯函数）。

只回答三个问题，不碰取数、不碰数据库：

1. 按分数选出的前 K 只，未来 H 个交易日跑赢全池平均多少（``fresh_excess``）；
2. 用「K 个交易日前的分数」选票，比用当天分数差多少（``decay``）；
3. 如果随便抓 K 只（``random_control``），前 K 只还能剩多少优势（``fresh_vs_control``）。

行（row）的约定（由调用方组装，缺值一律 ``None``）：

    {"day": "2026-11-13", "fresh": -1.88, "stale": 1.94, "pool": -5.68,
     "overlap": 1}

``fresh`` / ``stale`` / ``pool`` 都是「未来 H 日百分比收益」（+1.23 表示 +1.23%）。
开了对照臂时还会多 ``control``（随机 K 只的均值）与 ``control_sd``（各次抽样均值的标准差）。
"""

from __future__ import annotations

import hashlib
import math
import random
from typing import Any, Iterable, Mapping

Row = Mapping[str, Any]

SUMMARY_KEYS = (
    "days",
    "usable",
    "fresh_mean",
    "stale_mean",
    "pool_mean",
    "fresh_excess",
    "stale_excess",
    "decay",
    "overlap_mean",
)

#: 只有开了对照臂（随机 K 只）时才会追加的两个键；``summarize`` 按需产出。
CONTROL_SUMMARY_KEYS = ("control_mean", "fresh_vs_control")


def _num(value: Any) -> float | None:
    """只认有限实数；bool / None / 字符串垃圾 / NaN / inf / 溢出 → None。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(out):
        return None
    return out


def top_codes(scores: Mapping[str, Any], k: int = 5) -> list[str]:
    """分数最高的前 ``k`` 个代码（分数降序、同分按代码升序）。

    无效分数（非数值 / bool / NaN / inf / 溢出）直接丢弃；``k <= 0`` 返回空。
    同分时按代码升序是为了让结果**确定**——否则同一份数据两次运行可能给出
    不同的前 K，日志就没法逐字节比对。
    """
    if not isinstance(scores, Mapping) or k is None or k <= 0:
        return []
    usable: list[tuple[float, str]] = []
    for code, value in scores.items():
        score = _num(value)
        if score is None:
            continue
        usable.append((-score, str(code)))
    usable.sort()
    return [code for _, code in usable[: int(k)]]


def mean(values: Iterable[Any] | None) -> float | None:
    """有效值的算术平均；没有有效值返回 ``None``。"""
    if values is None:
        return None
    nums = [value for value in (_num(item) for item in values) if value is not None]
    if not nums:
        return None
    return sum(nums) / len(nums)


def stable_seed(seed: Any, day: Any) -> int:
    """把 ``(种子, 日期)`` 压成一个可复现的整数随机种子。

    用 ``sha256`` 而不是 ``hash()``：后者受 ``PYTHONHASHSEED`` 影响，同一份数据
    换个进程就会抽出不同的随机 K 只，日志就不可复现了。
    """
    text = f"{seed}:{day}"
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big")


def random_control(returns: Mapping[str, Any] | None, k: int = 5, *,
                   draws: int = 20, seed: int = 0) -> tuple[float | None, float | None]:
    """随机抓 ``k`` 只、抽 ``draws`` 次的对照臂：返回 ``(均值, 各次均值的样本 sd)``。

    - 只用「当天有有效收益」的代码，并**按代码排序后抽样**，保证同一份数据同一
      个种子永远抽出同一批组合；
    - 有效代码不足 ``k`` 只时只取一次（全取），``sd`` 为 ``None``；
    - ``draws <= 0`` 或没有任何有效收益 → ``(None, None)``。

    随机 ``k`` 只子集的期望等于全池均值，所以这个臂和 ``pool`` 应当很接近；
    两者差得远说明抽样实现有问题，而不是市场有问题。
    """
    if not isinstance(returns, Mapping) or k is None or k <= 0:
        return (None, None)
    if draws is None or draws <= 0:
        return (None, None)
    pool: list[float] = []
    for code in sorted(returns, key=str):
        value = _num(returns[code])
        if value is not None:
            pool.append(value)
    if not pool:
        return (None, None)
    size = int(k)
    if len(pool) <= size:
        return (sum(pool) / len(pool), None)

    rng = random.Random(int(seed))
    means = [sum(rng.sample(pool, size)) / size for _ in range(int(draws))]
    if len(means) < 2:
        return (means[0], None)
    average = sum(means) / len(means)
    variance = sum((value - average) ** 2 for value in means) / (len(means) - 1)
    return (average, math.sqrt(variance))


def _column(rows: Iterable[Row], key: str) -> list[float]:
    return [
        value
        for value in (_num((row or {}).get(key)) for row in rows)
        if value is not None
    ]


def summarize(rows: Iterable[Row] | None) -> dict[str, float | int | None]:
    """逐列均值与三个差值。

    - ``fresh_excess`` = ``fresh_mean - pool_mean``（当天分数选票的超额）
    - ``stale_excess`` = ``stale_mean - pool_mean``（滞后分数选票的超额）
    - ``decay`` = ``fresh_mean - stale_mean``（新鲜度值多少）
    - ``usable`` 是「``fresh`` 有值」的行数；``days`` 是全部行数（含缺值行）。
    """
    rows = list(rows or ())
    fresh = mean(_column(rows, "fresh"))
    stale = mean(_column(rows, "stale"))
    pool = mean(_column(rows, "pool"))
    overlaps = _column(rows, "overlap")
    controls = _column(rows, "control")

    def diff(left: float | None, right: float | None) -> float | None:
        if left is None or right is None:
            return None
        return left - right

    summary: dict[str, float | int | None] = {
        "days": len(rows),
        "usable": len(_column(rows, "fresh")),
        "fresh_mean": fresh,
        "stale_mean": stale,
        "pool_mean": pool,
        "fresh_excess": diff(fresh, pool),
        "stale_excess": diff(stale, pool),
        "decay": diff(fresh, stale),
        "overlap_mean": mean(overlaps),
    }
    if controls:
        control_mean = mean(controls)
        summary["control_mean"] = control_mean
        # 逐日配对差再取均值：``fresh`` 与 ``control`` 可能覆盖不同的天数集合
        # （某天有控制臂却没有分数时），直接相减两个均值会混进「天数不同」的偏差。
        paired: list[float] = []
        for row in rows:
            fresh_value = _num(row.get("fresh"))
            control_value = _num(row.get("control"))
            if fresh_value is None or control_value is None:
                continue
            paired.append(fresh_value - control_value)
        summary["fresh_vs_control"] = mean(paired)
    return summary


def _pct(value: Any) -> str:
    number = _num(value)
    return "   None" if number is None else f"{number:+7.2f}"


def format_report(rows: Iterable[Row] | None, params: Mapping[str, Any] | None = None) -> str:
    """人类可读报表：参数一行 + 逐日表 + 汇总两行。"""
    params = dict(params or {})
    rows = list(rows or ())
    summary = summarize(rows)

    lines = ["分数稳定性的经济价值（前 K 只 vs 全池；收益单位 %）"]
    head = "参数：end={end}  days={days}  lag={lag}  horizon={horizon}  k={k}".format(
        end=params.get("end", "-"),
        days=params.get("days", "-"),
        lag=params.get("lag", "-"),
        horizon=params.get("horizon", "-"),
        k=params.get("k", "-"),
    )
    if params.get("codes_file"):
        head += f"  codes={params['codes_file']}"
    control = params.get("control")
    if control not in (None, "", "none"):
        head += (
            f"  control={control}×{params.get('control_draws', '-')}"
            f"  seed={params.get('control_seed', '-')}"
        )
    lines.append(head)

    if not rows:
        lines.append("没有可用的测量日。")
        return "\n".join(lines)

    lines.append(f"{'day':<12}{'fresh':>8}{'stale':>8}{'pool':>8}{'overlap':>9}")
    has_control = any(_num(row.get("control")) is not None for row in rows)
    if has_control:
        lines[-1] = f"{'day':<12}{'fresh':>8}{'stale':>8}{'pool':>8}{'control':>8}{'overlap':>9}"
    for row in rows:
        overlap = row.get("overlap")
        overlap_text = "-" if overlap is None else str(overlap)
        control_text = f"{_pct(row.get('control')):>8}" if has_control else ""
        lines.append(
            f"{str(row.get('day', '-')):<12}{_pct(row.get('fresh')):>8}"
            f"{_pct(row.get('stale')):>8}{_pct(row.get('pool')):>8}{control_text}{overlap_text:>9}"
        )

    def show(key: str) -> str:
        value = summary.get(key)
        return "None" if value is None else f"{value:+.2f}"

    lines.append(
        f"汇总：天数 {summary['days']}（可用 {summary['usable']}）；"
        f"fresh {show('fresh_mean')} vs pool {show('pool_mean')} "
        f"=> 超额 {show('fresh_excess')}"
    )
    lines.append(
        f"      stale {show('stale_mean')} => 超额 {show('stale_excess')}；"
        f"decay（fresh − stale）{show('decay')}；"
        f"前 K 重合均值 {show('overlap_mean')}"
    )
    if has_control:
        control_days = len(_column(rows, "control"))
        paired_days = sum(
            1
            for row in rows
            if _num(row.get("fresh")) is not None
            and _num(row.get("control")) is not None
        )
        lines.append(
            f"      随机对照 {show('control_mean')}（{control_days} 天）=> "
            f"fresh 相对随机 {show('fresh_vs_control')}（逐日配对 {paired_days} 天）"
        )
    return "\n".join(lines)


__all__ = [
    "CONTROL_SUMMARY_KEYS",
    "SUMMARY_KEYS",
    "format_report",
    "mean",
    "random_control",
    "stable_seed",
    "summarize",
    "top_codes",
]
