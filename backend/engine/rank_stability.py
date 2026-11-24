"""排名稳定性：同一批标的、两套 K 线口径，评分排名还剩多少一致性。

为什么需要这个模块
------------------
2026-11-24 做过一次对照：同一批候选，用「截短 5 个交易日」的 K 线重算技术分，
与当日分的排名 Spearman 只有 -0.29，Top-5 只重合 1/5。也就是说，今天排在前
面的票，很大程度上是「今天最后一根 K 线正好长这样」的结果，而不是稳定的
优劣。一次对照只能说明那一天；要判断这是不是常态，需要按天重复测量、汇总。

这个模块只做度量，不取数：输入是两份 ``{代码: 分数}``，输出是相关系数、
Top-K 重合与多日汇总。不 import 数据库、行情、引擎，也不写任何文件，所以
同一份实验可以在任意窗口/票池上重放，另一个 CLI 脚本直接 import 即可。

口径
----
* ``spearman(xs, ys)``：平均秩（并列取均值）后的 Pearson；只保留两侧都是
  有限实数的配对。bool 不是分数（``True`` 会被当成 1.0），NaN/inf 也不是
  「很大的分」，字符串 / None / 嵌套一律丢弃。可用配对少于 3 对，或任一侧
  零方差（相关系数无定义）→ ``None``。
* ``top_overlap(xs, ys, k)``：两份分数各自按「分数降序、代码升序」取前 k，
  返回代码集合的交集大小。并列时按代码升序是硬要求：否则同样的输入会因为
  dict 插入顺序不同而给出不同答案。``k <= 0`` → 0。
* ``pairwise(today, before)``：两份分数都有的代码，按代码升序排。
* ``summarize(today, before, k)``：单日读数，键序固定为
  ``n / rho / top_overlap / k / top_today / top_before``；``top_*`` 是各自
  字典的前 k，不受交集限制（今天有、之前没有的代码也会出现在 top_today）。
* ``aggregate(rows, k)``：多日汇总。``days`` 是行数（含 rho 为 None 的
  日子），``days_usable`` 才要求 rho 可算；``n_total`` 是各日 n 之和，
  ``top_overlap_mean`` 取所有带合法 ``top_overlap`` 的行（含 rho 为 None
  的行：Top-K 重合不依赖相关系数是否可算）。
* ``ladder(rows, k)``：按 ``lag`` 升序分组的阶梯表，每组一行
  ``lag / days / usable / rho_mean / rho_median / top_overlap_mean``。
  ``days`` 是该 lag 的全部行数（含 rho 为 None 的行），``usable`` 只数
  rho 可算的行；``lag`` 不是正 int 的行整行跳过。

两个容易读错的字段
------------------
* ``runnable_days``：数的是 ``n >= 3`` 的日子 —— 具备算 rho 的最低样本量。
  样本够、但因零方差没算出 rho 的日子仍算 runnable、不算 usable，两者之差
  就是「样本够但分数退化了」的天数。
* ``days_rho_below_half``：数 ``rho < 0.5`` 的可用日（不是 ``|rho|``）。
  负相关同样没达到「+0.5 才算稳定」这条线，且与 CLI 报表「低于 0.5 的
  天数」的读法一致。verdict 另按 ``|rho|`` 判断，理由见 ``aggregate()``。

所有公开函数都是全函数：脏输入只会被丢弃，不会抛异常。实验数据是多路拼出来
的，一条脏值不该让一整天的读数消失。
"""
from __future__ import annotations

import math
import statistics
from typing import Iterable, Mapping

#: 一对配对：(代码, 当天分数, 滞后口径分数)。
Pair = tuple[str, float, float]

#: 少于 3 对样本时 Spearman 只会是 ±1 的噪声，宁可返回 None。
_MIN_PAIRS = 3

#: verdict 的阈值：5 个可用日是「能下结论」的下限；中位 rho 与平均 Top-K
#: 重合是「排名站得住」的两条线（与 2026-11-24 的对照口径一致）。
_MIN_USABLE_DAYS = 5
_STABLE_RHO = 0.5
_STABLE_OVERLAP = 3.0


# ── 小工具：脏值一律归 None ────────────────────────────────────────────────

def _finite_float(value) -> float | None:
    """有限 float，否则 None；bool 显式拒绝。

    ``isinstance(True, int)`` 为真，不拦住的话 ``True`` 会变成 1.0 混进
    排名。只接 int/float：字符串「0.61」在取数层就该被转好，这里不替它猜，
    也避免把错误格式静默当成合法分数。超出 float 范围的大整数同样丢弃。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _as_k(k) -> int:
    """Top-K 的 k：只认 int；bool / 其它类型按 0 处理（不猜调用方意图）。"""
    if isinstance(k, bool) or not isinstance(k, int):
        return 0
    return k


def _as_count(value) -> int | None:
    """非负计数（n / top_overlap）：只认 int，bool 与负数归 None。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _as_lag(value) -> int | None:
    """交易日滞后：只认大于 0 的真 int，bool 与浮点一律 None。

    ``lag`` 是「几个交易日」，语义上必须是 int：``True`` 会被当成 1 混进
    分组；``5.0`` 这类整值浮点也不替调用方取整 —— 5.5 天没有意义，而
    「5.0 还是 5」说明上游没把类型收干净，宁可整行跳过也不猜。
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _get_cell(row, key):
    """按 Mapping 语义取一行的一列；不是 Mapping / 取不到时返回 None。

    ``row.get`` 是鸭子类型：dict / Mapping 都行；list、字符串、None 没有
    这个方法，统一归 None（``ladder`` 的签名是 Mapping，但全函数不能假设）。
    """
    try:
        return row.get(key)
    except (AttributeError, TypeError):
        return None


def _mean(values: list[float]) -> float | None:
    """算术平均；空列表或极端值导致溢出时返回 None（不抛）。"""
    if not values:
        return None
    try:
        return math.fsum(values) / len(values)
    except (OverflowError, ValueError):
        return None


# ── 秩与配对 ────────────────────────────────────────────────────────────────

def _average_ranks(values: list[float]) -> list[float]:
    """平均秩：从小到大排，并列的一段取位置均值（1 起）。

    例：``[1, 2, 2, 3]`` → ``[1.0, 2.5, 2.5, 4.0]``。并列取均值而不是
    按出现顺序发牌，是 Spearman 在存在重复分数时仍然无偏的前提。
    """
    order = sorted(range(len(values)), key=values.__getitem__)
    ranks = [0.0] * len(values)
    start = 0
    while start < len(order):
        end = start + 1
        while end < len(order) and values[order[end]] == values[order[start]]:
            end += 1
        # 这一组占 0 起的 start..end-1，换算成 1 起的平均名次。
        rank = (start + end - 1) / 2.0 + 1.0
        for index in order[start:end]:
            ranks[index] = rank
        start = end
    return ranks


def _usable_pairs(xs, ys) -> list[tuple[float, float]]:
    """按位置配对，丢掉任一侧不是有限数的项。

    先过滤再算秩：过滤后仍保持原来的配对关系，样本量也以过滤后的为准。
    ``zip`` 遇到非可迭代对象会抛 TypeError（None / 数字），这里吞掉返回空，
    满足「坏输入不抛」的契约。
    """
    try:
        raw = list(zip(xs, ys))
    except TypeError:
        return []
    pairs: list[tuple[float, float]] = []
    for left, right in raw:
        x = _finite_float(left)
        y = _finite_float(right)
        if x is not None and y is not None:
            pairs.append((x, y))
    return pairs


# ── 公开 API ────────────────────────────────────────────────────────────────

def spearman(xs: Iterable[object], ys: Iterable[object]) -> float | None:
    """Spearman 秩相关：并列用平均秩，只保留两侧都有限的配对。

    返回 ``None`` 的情形：可用配对 < 3；任一侧零方差（全同分，秩全相等，
    相关系数无定义）。其余情况返回 ``[-1.0, 1.0]`` 内的 float。输入里的
    bool / NaN / inf / 字符串 / None / 嵌套结构只丢弃，不抛异常。
    """
    pairs = _usable_pairs(xs, ys)
    if len(pairs) < _MIN_PAIRS:
        return None
    ranks_x = _average_ranks([x for x, _ in pairs])
    ranks_y = _average_ranks([y for _, y in pairs])
    n = len(pairs)
    mean_x = math.fsum(ranks_x) / n
    mean_y = math.fsum(ranks_y) / n
    covariance = math.fsum(
        (x - mean_x) * (y - mean_y) for x, y in zip(ranks_x, ranks_y))
    variance_x = math.fsum((x - mean_x) ** 2 for x in ranks_x)
    variance_y = math.fsum((y - mean_y) ** 2 for y in ranks_y)
    if variance_x <= 0.0 or variance_y <= 0.0:
        return None
    # 先乘再开方（而不是 sqrt(vx) * sqrt(vy)）：完全单调时方差乘积常是
    # 完全平方数，开出来正好是整数，±1.0 才是精确值而不是 0.9999999999。
    rho = covariance / math.sqrt(variance_x * variance_y)
    return max(-1.0, min(1.0, rho))


def _valid_scores(scores) -> dict[str, float]:
    """``{代码: 分数}`` → 只留 str 代码与有限分数；坏容器返回空字典。

    ``.items()`` 是鸭子类型：dict / Mapping 都行；list、字符串、None 没有
    这个方法，统一归空（``top_overlap`` 的签名是 dict，但全函数不能假设）。
    """
    try:
        items = list(scores.items())
    except (AttributeError, TypeError):
        return {}
    valid: dict[str, float] = {}
    for code, raw in items:
        if not isinstance(code, str):
            continue
        score = _finite_float(raw)
        if score is not None:
            valid[code] = score
    return valid


def _top_codes(scores: dict[str, float], k: int) -> list[str]:
    """按「分数降序、代码升序」取前 k 个代码；k <= 0 返回空列表。

    代码升序的 tie-break 让结果与 dict 插入顺序无关，同一份分数永远得到
    同一份名单（汇总、对比、写快照都靠这条确定性）。
    """
    if k <= 0:
        return []
    ordered = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    return [code for code, _ in ordered[:k]]


def top_overlap(xs: dict[str, float], ys: dict[str, float],
                k: int = 5) -> int:
    """两份分数各自 Top-k 的代码交集大小。

    非有限分数（含 bool、NaN、±inf、字符串）不参与排名；并列按代码升序，
    因此同一输入的结果可重放。``k <= 0`` → 0，``k`` 大于任一侧的代码数时
    按实际数量取。
    """
    limit = _as_k(k)
    if limit <= 0:
        return 0
    return len(set(_top_codes(_valid_scores(xs), limit))
               & set(_top_codes(_valid_scores(ys), limit)))


def pairwise(today: dict[str, float], before: dict[str, float]) -> list[Pair]:
    """两份分数都有的代码 → ``[(代码, 当天分, 之前分)]``，按代码升序。

    只在一边出现、或任一侧分数不可用的代码不进入结果：换样本会让「排名
    变化」混进「股票池变化」，读数就不可比了。
    """
    today_scores = _valid_scores(today)
    before_scores = _valid_scores(before)
    return [(code, today_scores[code], before_scores[code])
            for code in sorted(set(today_scores) & set(before_scores))]


def summarize(today: dict[str, float], before: dict[str, float],
              k: int = 5) -> dict:
    """单日读数：``n`` / ``rho`` / ``top_overlap`` / ``k`` / 两份 Top 名单。

    键序固定（JSON / 文本报表直接按这个顺序读）。``n`` 是交集里可用的代码
    数；``rho`` 用的是严格配对后的样本，与 ``n`` 同源。``top_today`` /
    ``top_before`` 分别是各自字典的前 k 个代码，不受交集限制 —— 池子里换了
    一只票，也要能在名单里看见。
    """
    limit = _as_k(k)
    today_scores = _valid_scores(today)
    before_scores = _valid_scores(before)
    pairs = [(code, today_scores[code], before_scores[code])
             for code in sorted(set(today_scores) & set(before_scores))]
    return {
        "n": len(pairs),
        "rho": spearman([pair[1] for pair in pairs],
                        [pair[2] for pair in pairs]),
        "top_overlap": len(set(_top_codes(today_scores, limit))
                           & set(_top_codes(before_scores, limit))),
        "k": limit,
        "top_today": _top_codes(today_scores, limit),
        "top_before": _top_codes(before_scores, limit),
    }


def aggregate(rows, k: int = 5) -> dict:
    """多日汇总：均值 / 中位数 / 不稳定天数 / 结论。

    入参是 ``summarize()`` 返回的 dict 列表（可以带额外键，如 ``day``）。
    坏行（非 dict、bool、负数、NaN）只影响它自己能贡献的字段，不会抛异常。

    统计口径：
    * ``days``：行数，含 ``rho is None`` 的日子；``days_usable`` 只数
      算出了 rho 的日子。``n_total`` 是所有合法 ``n`` 的和。
    * ``runnable_days``：``n >= 3`` 的行数（具备算 rho 的最低样本量）；
      零方差导致 rho 为 None 的行算 runnable 不算 usable。
    * ``top_overlap_mean``：所有合法 ``top_overlap`` 的均值，含 rho 为
      None 的行 —— Top-K 重合本来就不需要相关系数可算。
    * ``days_rho_below_half``：``rho < 0.5`` 的可用日数（负相关同样没到线）。

    verdict：
    * ``insufficient``：可用日 < 5，样本不够下结论；
    * ``stable``：中位 rho >= 0.5 且平均 Top-K 重合 >= 3；
    * ``unstable``：其余情况，包括中位 ``|rho|`` 高但中位 rho < 0.5 的
      正负混杂 —— 排名方向来回翻，同样不能叫稳定。

    ``k`` 只为与 ``summarize()`` 对齐而保留：每行已带自己的 ``top_overlap``，
    汇总阶段不再重算，避免两处口径漂移。
    """
    try:
        items = list(rows)
    except TypeError:
        items = []

    days = len(items)
    n_total = 0
    rhos: list[float] = []
    overlaps: list[int] = []
    days_usable = 0
    days_below_half = 0
    runnable_days = 0

    for row in items:
        if not isinstance(row, dict):
            continue
        n = _as_count(row.get("n"))
        if n is not None:
            n_total += n
            if n >= _MIN_PAIRS:
                runnable_days += 1
        rho = _finite_float(row.get("rho"))
        if rho is not None:
            days_usable += 1
            rhos.append(rho)
            if rho < _STABLE_RHO:
                days_below_half += 1
        overlap = _as_count(row.get("top_overlap"))
        if overlap is not None:
            overlaps.append(overlap)

    rho_mean = _mean(rhos)
    rho_median = statistics.median(rhos) if rhos else None
    # 「中位 |rho|」是中位数的绝对值口径（先取绝对值再取中位），不是
    # 「中位 rho 的绝对值」：方向对半翻时两者会差很多。
    rho_median_abs = (statistics.median([abs(rho) for rho in rhos])
                      if rhos else None)
    top_overlap_mean = _mean(overlaps)

    if days_usable < _MIN_USABLE_DAYS or rho_median is None:
        verdict = "insufficient"
    elif (
        (rho_median_abs is not None and rho_median_abs < _STABLE_RHO)
        or top_overlap_mean is None
        or top_overlap_mean < _STABLE_OVERLAP
    ):
        verdict = "unstable"
    elif rho_median >= _STABLE_RHO:
        verdict = "stable"
    else:
        # 中位 |rho| 不低、但中位 rho 达不到 +0.5：正负方向混杂，判不稳定。
        verdict = "unstable"

    return {
        "days": days,
        "n_total": n_total,
        "rho_mean": rho_mean,
        "rho_median": rho_median,
        "days_rho_below_half": days_below_half,
        "top_overlap_mean": top_overlap_mean,
        "days_usable": days_usable,
        "runnable_days": runnable_days,
        "verdict": verdict,
    }


def ladder(rows: Iterable[Mapping[str, object]], k: int = 5) -> list[dict]:
    """把逐日测量行按 ``lag`` 升序摆成阶梯表：每个滞后一行汇总。

    入参是一批「滞后 → 当日读数」的行，每行至少要有 ``lag``、``rho``、
    ``top_overlap``（``n`` 可有可无，阶梯表不按样本量汇总）。输出每个
    lag 一个 dict，键序固定为
    ``lag / days / usable / rho_mean / rho_median / top_overlap_mean``，
    便于报表按顺序直接读。

    统计口径：
    * ``days``：该 lag 的**全部**行数，含 rho 为 None 的行 —— 那天确实
      测了，只是没算出相关系数；
    * ``usable``：rho 可算的行数。``rho`` 走 ``_finite_float``，None /
      NaN / ±inf / bool / 字符串都算「不可用」；
    * ``rho_mean`` / ``rho_median``：只用非 None 的 rho；``usable == 0``
      时都是 None（不是 0.0，也不是空值参与平均）；
    * ``top_overlap_mean``：非 None 的 ``top_overlap`` 的平均，一个都没
      有时 None。与 ``aggregate()`` 同口径：Top-K 重合不依赖 rho 可算，
      所以 rho 为 None 的行照样贡献重合度。

    跳过边界（整行丢弃，不进任何分组、不计入任何 ``days``）：
    * ``lag`` 不是大于 0 的真 int —— 0 / 负数 / ``"x"`` / None / bool /
      浮点（含 ``5.0``）。见 ``_as_lag()``；
    * 行本身不是 Mapping（None、数字、字符串、list）。

    排序：lag 升序；同一 lag 的行按输入顺序合并（均值 / 中位数与顺序
    无关，合并保持稳定只是为了让同一份输入的结果可重放）。空输入、
    None、不可迭代对象都返回 ``[]``；不修改入参，不缓存。

    ``k`` 只为与 ``top_overlap()`` / ``summarize()`` 的默认 Top-K 对齐而
    保留：每行已带自己的 ``top_overlap``，阶梯阶段不再重算，避免两处口径
    漂移。
    """
    try:
        items = list(rows)
    except TypeError:
        return []

    grouped: dict[int, list] = {}
    for row in items:
        lag = _as_lag(_get_cell(row, "lag"))
        if lag is None:
            continue
        grouped.setdefault(lag, []).append(row)

    ladder_rows: list[dict] = []
    for lag in sorted(grouped):
        group = grouped[lag]
        rhos: list[float] = []
        overlaps: list[int] = []
        for row in group:
            rho = _finite_float(_get_cell(row, "rho"))
            if rho is not None:
                rhos.append(rho)
            overlap = _as_count(_get_cell(row, "top_overlap"))
            if overlap is not None:
                overlaps.append(overlap)
        ladder_rows.append({
            "lag": lag,
            "days": len(group),
            "usable": len(rhos),
            "rho_mean": _mean(rhos),
            "rho_median": statistics.median(rhos) if rhos else None,
            "top_overlap_mean": _mean(overlaps),
        })
    return ladder_rows
