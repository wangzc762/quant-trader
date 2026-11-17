"""影子基准：现行规则 vs 等价被动篮子的同期收益。

为什么需要这个影子比较：现行规则可能长期 100% 空仓，而日报里的「空仓」和
「没在做事」看起来一模一样；用户无法回答「这段空仓到底躲过了下跌，还是错过
了上涨」。本模块用同一窗口、同一笔资金、同一套成本，把「如果当时买一个等价
被动篮子」的收益并排算出来，让空仓的机会成本每天都有一个可复核的数字。

所有行情和账本读取都集中在 ``load_*`` 函数里；下面的纯函数不碰数据库、不碰
网络，单测可以直接注入数据。脚本只读，不下单、不写库。

用法示例::

    python -m backend.scripts.shadow_benchmark --json
    python -m backend.scripts.shadow_benchmark --days 58 --out data/shadow.json
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
from datetime import date, datetime, timedelta
from typing import Callable, Iterable, Sequence

from backend.scripts.basket_replay import simulate

DEFAULT_SEEDS = (101, 102, 103, 104, 105)
DEFAULT_INVEST = 0.65
DEFAULT_DAYS = 60
#: 日报多窗口影子的默认窗口（交易日，小的在前）。单窗口 60 日对窗口边缘极其
#: 敏感（实测 58 个交易日 -4.77% vs 60 个交易日 -7.46%），并排 20 日能看出
#: 短期与中期的方向是否一致。
DEFAULT_WINDOWS = (20, 60)
DEFAULT_CASH = 5600.0

#: 覆盖率下限：窗口里至少 90% 的交易日要有权益快照，才敢报「现行」收益。
#: 账本 ``account_equity_history`` 只有最近 21 个交易日，60 日窗口必然不够；
#: 旧实现拿唯一能拿到的一个点算出 ``0.00%``，把「没数据」印成了「收益为零」。
COVERAGE_MIN_RATIO = 0.9

#: 池文件缺省路径（服务器上是 /app/data/pool_777.txt）。
DEFAULT_POOL = "/app/data/pool_777.txt"
#: 每次抽签抽几只。
PICK = 5
#: 每手股数。
DEFAULT_LOT = 100
#: 佣金、最低佣金、滑点，与现行规则的回放口径保持一致。
DEFAULT_COST_BPS = 3.0
DEFAULT_COMMISSION_MIN = 5.0
DEFAULT_SLIPPAGE_BPS = 10.0
#: 账本历史最多取多少行；60 个交易日只需要其中一小段。
EQUITY_HISTORY_DAYS = 400
#: 找交易日历时向前回看的自然日数（至少覆盖 days 的两倍）。
CALENDAR_LOOKBACK_DAYS = 400


class _ParamError(Exception):
    """命令行参数对应的文件/输入错误，``main`` 翻成 rc 2。"""


class _DataError(Exception):
    """行情或账本不足以确定窗口，``main`` 翻成 rc 1。"""


def _finite(value: object) -> float | None:
    """把值归一成有限 float；None、布尔、非数值、NaN/Inf 都返回 None。"""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _round2(value: object) -> float | None:
    """四舍五入到两位小数，并把 ``-0.0`` 归一成 ``0.0``。"""
    number = _finite(value)
    if number is None:
        return None
    rounded = round(number, 2)
    return 0.0 if rounded == 0 else rounded


def _date_key(value: object) -> str:
    """把 date/datetime/字符串归一成 ``YYYY-MM-DD``。"""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip() if value is not None else ""
    return text[:10] if len(text) >= 10 else text


def window_dates(rows: Iterable[str], days: int) -> list[str]:
    """取交易日列表的最后 ``days`` 个。

    参数:
        rows: 升序交易日字符串；允许为空。
        days: 需要保留的交易日数；``<= 0`` 或非法时返回空列表。

    返回:
        最后 ``days`` 个交易日；不足 ``days`` 时返回全部。
    """
    if not rows:
        return []
    try:
        count = int(days)
    except (TypeError, ValueError):
        return []
    if count <= 0:
        return []
    return [str(day) for day in list(rows)[-count:]]


def _strict_date_key(value: object) -> str:
    """严格归一成 ``YYYY-MM-DD``；不是真实日历日期时返回空串。

    与 :func:`_date_key` 的分工：``_date_key`` 对已信任的行情/账本键做尽力截断，
    图的是「别抛」；覆盖率必须把坏日期算作「缺席」而不是「多一天」，所以这里要
    真解析一遍。``bool``、数字、``None``、``"2026-02-30"`` 这类值都返回空串，
    不抛异常。
    """
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if len(text) < 10:
        return ""
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return ""


def _window_day_list(dates: object) -> list[str]:
    """把窗口交易日归一成 ``YYYY-MM-DD`` 列表；坏值跳过，不可迭代当空。"""
    if dates is None:
        return []
    if isinstance(dates, (str, bytes)):
        items: list[object] = [dates]
    else:
        try:
            items = list(dates)  # type: ignore[call-overload]
        except TypeError:
            return []
    days: list[str] = []
    for item in items:
        key = _strict_date_key(item)
        if key:
            days.append(key)
    return days


def _coverage_int(value: object) -> int:
    """把覆盖率计数归一成非负 int；布尔或非法值当 0。"""
    if isinstance(value, bool):
        return 0
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _coverage_sufficient(coverage: object) -> bool:
    """``coverage`` 是否算覆盖充足；非 dict 或 ``required == 0`` 都算不足。

    优先相信 ``sufficient`` 布尔位（那是 :func:`strategy_coverage` 的结论）；
    手写报告只给了 ``covered`` / ``required`` 时按同一公式重算，免得出现「数字
    不够却标着充足」的自相矛盾报告。
    """
    if not isinstance(coverage, dict):
        return False
    flag = coverage.get("sufficient")
    if isinstance(flag, bool):
        return flag
    covered = _coverage_int(coverage.get("covered"))
    required = _coverage_int(coverage.get("required"))
    needed = max(1, int(round(required * COVERAGE_MIN_RATIO)))
    return required > 0 and covered >= needed


def strategy_coverage(equity_rows: object, dates: object) -> dict:
    """统计窗口里有多少个交易日真的有权益快照。

    为什么需要这个数字：账本 ``account_equity_history`` 只有最近 21 个交易日，
    而日报要跑 60 个交易日窗口。旧实现用唯一能拿到的一个点算出 ``0.00%``——
    「没数据」被渲染成「收益为零」，形态是错的（今天这个 0 碰巧对，换个窗口就
    会撒谎）。覆盖率把「有多少天真的有快照」变成显式数字，调用方据此输出
    ``n/a`` 而不是假数字。

    参数:
        equity_rows: ``load_equity`` 返回的升序记录；每行至少含 ``record_date``
            （``datetime.date`` 或 ``"YYYY-MM-DD"`` 字符串）。``None``、非可迭代
            对象、非 dict 行、缺 ``record_date``、坏日期字符串一律跳过，不抛异常。
        dates: 该窗口的交易日列表（升序字符串）；``None`` / 空 / 不可迭代时
            ``required == 0``。

    返回:
        ``{"covered": int, "required": int, "sufficient": bool}``。``covered``
        按日期去重（同一天多行只算一天），``required`` 是窗口交易日数，
        ``sufficient`` 要求 ``required > 0`` 且覆盖天数达到
        ``max(1, round(required * 0.9))``（即 ≥90%）。
    """
    days = _window_day_list(dates)
    allowed = set(days)
    if equity_rows is None or isinstance(equity_rows, (str, bytes)):
        rows: list[object] = []
    else:
        try:
            rows = list(equity_rows)  # type: ignore[call-overload]
        except TypeError:
            rows = []
    covered_days: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = _strict_date_key(row.get("record_date"))
        if key and key in allowed:
            covered_days.add(key)
    required = len(days)
    needed = max(1, int(round(required * COVERAGE_MIN_RATIO)))
    return {
        "covered": len(covered_days),
        "required": required,
        "sufficient": required > 0 and len(covered_days) >= needed,
    }


def _coverage_gap(coverage: object) -> str | None:
    """覆盖不足时返回 ``"21/60"`` 形式的天数；充足或未提供（``None``）返回 None。"""
    if coverage is None:
        return None
    if _coverage_sufficient(coverage):
        return None
    numbers = coverage if isinstance(coverage, dict) else {}
    covered = _coverage_int(numbers.get("covered"))
    required = _coverage_int(numbers.get("required"))
    return f"{covered}/{required}"


def _normalise_coverage(coverage: object) -> dict:
    """把外部传入的 ``coverage`` 归一成三键 dict（坏值当 0/0/False）。"""
    if not isinstance(coverage, dict):
        return {"covered": 0, "required": 0, "sufficient": False}
    return {
        "covered": _coverage_int(coverage.get("covered")),
        "required": _coverage_int(coverage.get("required")),
        "sufficient": _coverage_sufficient(coverage),
    }


def _equity_value(row: object) -> float | None:
    """从一行 ``get_daily_equity`` 里取 ``total_assets``。"""
    if not isinstance(row, dict):
        return None
    return _finite(row.get("total_assets"))


def strategy_return(
    rows: Sequence[dict], coverage: object = None
) -> tuple[float | None, str]:
    """用账本首尾 ``total_assets`` 算现行规则的区间收益（百分数）。

    现行规则长期 100% 空仓，账本快照仍是判断「这段时间到底赚没赚」最直接的
    依据；没有两行可用快照时按现金处理，收益记 0.0。

    覆盖不足时返回 ``None``（而不是 ``0.0``）：60 日窗口只有 21 天快照时，首尾
    两点算不出这 60 天的收益，用唯一一个点算出的 ``0.00%`` 是「没数据」而不是
    「收益为零」。``coverage`` 为 ``None`` 表示调用方不提供覆盖率信息，按旧口径
    处理（旧单测与旧调用点据此保持逐字节兼容）。

    参数:
        rows: ``get_daily_equity`` 形状的升序记录。
        coverage: :func:`strategy_coverage` 的返回；``None`` 表示不检查覆盖率。

    返回:
        ``(收益百分数, 来源)``；收益为 ``None`` 表示覆盖不足算不出，来源为
        ``"equity-history"`` / ``"cash-only"`` / ``"insufficient-coverage"``。
    """
    if _coverage_gap(coverage) is not None:
        return None, "insufficient-coverage"
    if not isinstance(rows, (list, tuple)) or len(rows) < 2:
        return 0.0, "cash-only"
    first = _equity_value(rows[0])
    last = _equity_value(rows[-1])
    if first is None or last is None or first == 0:
        return 0.0, "cash-only"
    rounded = _round2((last / first - 1.0) * 100.0)
    if rounded is None:
        return 0.0, "cash-only"
    return rounded, "equity-history"


def basket_stats(results: Iterable[dict | None]) -> dict:
    """汇总一批 ``simulate`` 结果，坏项直接忽略。

    参数:
        results: ``simulate`` 返回的 dict，允许混入 ``None`` 或残缺项。

    返回:
        ``{"n", "mean", "min", "max", "per_basket"}``；没有有效项时统计量为
        ``None``，``per_basket`` 为空列表。
    """
    cleaned: list[tuple[float, float]] = []
    for result in results or []:
        if not isinstance(result, dict):
            continue
        ret = _finite(result.get("ret"))
        if ret is None:
            continue
        drawdown = _finite(result.get("dd"))
        cleaned.append((ret, 0.0 if drawdown is None else drawdown))
    if not cleaned:
        return {
            "n": 0,
            "mean": None,
            "min": None,
            "max": None,
            "per_basket": [],
        }
    rets = [ret for ret, _ in cleaned]
    return {
        "n": len(cleaned),
        "mean": _round2(sum(rets) / len(rets)),
        "min": _round2(min(rets)),
        "max": _round2(max(rets)),
        "per_basket": [
            {"ret": _round2(ret), "dd": _round2(drawdown)}
            for ret, drawdown in cleaned
        ],
    }


def build_report(
    *,
    start: str,
    end: str,
    strategy_ret: float | None,
    strategy_source: str,
    basket: dict,
    invest: float,
    seeds: Sequence[int],
    coverage: object = None,
) -> dict:
    """组装影子报告；键集合固定，方便 ``--json`` 稳定输出。

    参数:
        start: 窗口首个交易日。
        end: 窗口最后一个交易日。
        strategy_ret: 现行规则区间收益（百分数）；``None`` 表示覆盖不足算不出。
        strategy_source: ``"equity-history"`` / ``"cash-only"`` /
            ``"insufficient-coverage"``。
        basket: :func:`basket_stats` 的返回；也接受原始结果列表。
        invest: 仓位比例（0, 1]。
        seeds: 本次使用的随机种子。
        coverage: :func:`strategy_coverage` 的返回。传了就在报告里带上
            ``coverage`` 键（``required == 0`` 时也是
            ``{"covered": 0, "required": 0, "sufficient": False}``）；``None``
            表示调用方不提供覆盖率信息，报告保持旧的 11 键集合。

    返回:
        旧口径 11 个键的报告 dict；带 ``coverage`` 时 12 个键。``basket_mean``
        为空时 ``excess`` 也为空；覆盖不足时 ``strategy_ret`` / ``excess`` 一律
        为 ``None``——不拿 ``0.0`` 冒充数字。
    """
    stats = basket if isinstance(basket, dict) else basket_stats(basket)
    mean = _finite(stats.get("mean"))
    minimum = _finite(stats.get("min"))
    maximum = _finite(stats.get("max"))
    if mean is None:
        minimum = None
        maximum = None
    try:
        n_baskets = int(stats.get("n", 0))
    except (TypeError, ValueError):
        n_baskets = 0
    # 覆盖不足时既不报数字也不报 0.0：报告里的 None 会一路渲染成 n/a。
    insufficient = _coverage_gap(coverage) is not None
    strategy_raw = None if insufficient else _finite(strategy_ret)
    if strategy_raw is None and not insufficient:
        strategy_raw = 0.0
    strategy = None if strategy_raw is None else _round2(strategy_raw)
    # 超额按调用方给的原始收益算，避免先把策略收益四舍五入再相减产生 0.01 偏差。
    excess = (
        None
        if mean is None or strategy_raw is None
        else _round2(strategy_raw - mean)
    )
    invest_value = _finite(invest)
    if invest_value is None:
        invest_value = DEFAULT_INVEST
    seed_values: list[int] = []
    for seed in seeds or []:
        try:
            seed_values.append(int(seed))
        except (TypeError, ValueError):
            seed_values.append(seed)  # type: ignore[arg-type]
    report = {
        "start": str(start),
        "end": str(end),
        "strategy_ret": strategy,
        "strategy_source": str(strategy_source),
        "basket_mean": mean,
        "basket_min": minimum,
        "basket_max": maximum,
        "n_baskets": n_baskets,
        "invest": invest_value,
        "seeds": seed_values,
        "excess": excess,
    }
    if coverage is not None:
        report["coverage"] = _normalise_coverage(coverage)
    return report


def format_line(report: dict) -> str:
    """把报告渲染成日报里的一行中文；数据不足时返回空串。

    覆盖充足（或报告不带 ``coverage``）时输出与旧版逐字节相同。覆盖不足时把
    「现行规则+0.0%」换成 ``现行 n/a（净值覆盖 21/60 天）``、把「超额+0.0pp」
    换成 ``超额 n/a``；篮子收益、区间、仓位子句照常。

    参数:
        report: :func:`build_report` 的返回，并额外带 ``days``（交易日数）。

    返回:
        严格格式的一行文本；``basket_mean`` 或 ``days`` 缺失时为空串。覆盖不足
        时不再要求 ``strategy_ret`` / ``excess`` 是数字（它们本就该是 ``None``）。
    """
    if not isinstance(report, dict):
        return ""
    mean = _finite(report.get("basket_mean"))
    excess = _finite(report.get("excess"))
    strategy = _finite(report.get("strategy_ret"))
    invest = _finite(report.get("invest"))
    seed_values = report.get("seeds")
    days = report.get("days")
    n_baskets = report.get("n_baskets")
    gap = _coverage_gap(report.get("coverage"))
    if mean is None:
        return ""
    if gap is None and (excess is None or strategy is None):
        return ""
    if days is None or invest is None or n_baskets is None:
        return ""
    if not isinstance(seed_values, (list, tuple)) or not seed_values:
        return ""
    try:
        day_count = int(days)
        basket_count = int(n_baskets)
    except (TypeError, ValueError):
        return ""
    if day_count < 0 or basket_count < 0:
        return ""
    # 5 只持仓的抽签离散度很大（实测同一窗口 -4.5% ~ -13.0%），只报均值会让
    # 人误以为这是个稳定数字；有两条以上篮子时把区间一起写出来。
    low = _finite(report.get("basket_min"))
    high = _finite(report.get("basket_max"))
    spread = ""
    if basket_count >= 2 and low is not None and high is not None:
        spread = f"，区间{low:+.1f}%~{high:+.1f}%"
    if gap is None:
        strategy_text = f"现行规则{strategy:+.1f}%"
        excess_text = f"超额{excess:+.1f}pp"
    else:
        strategy_text = f"现行 n/a（净值覆盖 {gap} 天）"
        excess_text = "超额 n/a"
    return (
        f"影子：近{day_count}交易日 被动篮子{mean:+.1f}%（{basket_count}只×"
        f"{len(seed_values)}次抽签{spread}/{invest:.0%}仓位）｜{strategy_text}"
        f"｜{excess_text}"
    )


def format_window_segment(report: dict) -> str:
    """把一个窗口的报告渲染成多窗口行里的一段中文。

    与 :func:`format_line` 的差别只有两处：段首是「近N日」而不是「近N交易日」，
    数字保留两位小数（20 日窗口的均值常在 ±1% 内，一位小数会把两段压成同一个
    数字）；分隔符 ``｜``、正负号、单位 ``%`` / ``pp``、``{invest:.0%}仓位`` 的
    写法与 :func:`format_line` 完全一致。

    降级规则与 :func:`format_line` 同一风格：``basket_min`` / ``basket_max``
    任一缺失或非数值时，丢掉「区间X%~Y%」子句、只保留「（65%仓位）」——就像
    ``format_line`` 丢掉 ``spread`` 但保留仓位子句；``n_baskets`` 存在且小于 2 时
    同样不写区间（与 ``format_line`` 的 ``basket_count >= 2`` 一致），缺失时按两
    界处理（本段不印抽签只数，不猜）。``days`` / ``basket_mean`` / ``invest``
    任一缺失时整段返回空串（多窗口行里少一段，好过印一个半截数字）；覆盖充足
    （或报告不带 ``coverage``）时 ``strategy_ret`` / ``excess`` 也必须齐备，覆盖
    不足时它们本就该是 ``None``，改印 ``现行 n/a（净值覆盖 21/60 天）`` 与
    ``超额 n/a``。

    参数:
        report: :func:`build_report` 的返回，并额外带 ``days``（实际交易日数）。

    返回:
        形如 ``近20日 篮子-3.12%（区间-5.00%~-1.00%/65%仓位）｜现行-0.00%``
        ``｜超额-3.12pp`` 的一段文本；关键字段缺失或非法时为空串。
    """
    if not isinstance(report, dict):
        return ""
    days = report.get("days")
    mean = _finite(report.get("basket_mean"))
    strategy = _finite(report.get("strategy_ret"))
    invest = _finite(report.get("invest"))
    excess = _finite(report.get("excess"))
    gap = _coverage_gap(report.get("coverage"))
    if mean is None or invest is None:
        return ""
    if gap is None and (strategy is None or excess is None):
        return ""
    if days is None:
        return ""
    try:
        day_count = int(days)
    except (TypeError, ValueError):
        return ""
    if day_count < 0:
        return ""
    # 区间只描述抽签离散度：两界缺一就只报仓位（避免「区间-5.00%~」这种断头
    # 文本），少于两个篮子也不写（与 format_line 的 basket_count >= 2 对齐）。
    low = _finite(report.get("basket_min"))
    high = _finite(report.get("basket_max"))
    count = _finite(report.get("n_baskets"))
    detail = f"{invest:.0%}仓位"
    if low is not None and high is not None and (count is None or count >= 2):
        detail = f"区间{low:+.2f}%~{high:+.2f}%/{detail}"
    if gap is None:
        tail = f"现行{strategy:+.2f}%｜超额{excess:+.2f}pp"
    else:
        tail = f"现行 n/a（净值覆盖 {gap} 天）｜超额 n/a"
    return f"近{day_count}日 篮子{mean:+.2f}%（{detail}）｜{tail}"


def format_multi_line(reports: Sequence[dict]) -> str:
    """把多份报告拼成日报里的一行；只拼接，不做任何计算。

    参数:
        reports: 若干份 :func:`build_report` 的返回，允许混入非 dict 或缺键项。

    返回:
        ``'影子：'`` + 各段用 ``'；'`` 连接；没有任何可用段时返回空串。
    """
    segments: list[str] = []
    for report in reports or []:
        segment = format_window_segment(report)
        if segment:
            segments.append(segment)
    if not segments:
        return ""
    return "影子：" + "；".join(segments)


# ── 历史留痕（日报每天追加两个窗口的读数） ────────────────────────────────
#
# 日报每天只展示当天的一份缓存，半年后没人说得清「60 日窗口是哪天开始有数字
# 的」「超额是在扩大还是缩小」。这里把每份报告压成一行固定键的 JSONL 追加到
# 长期文件里；写入是幂等的：同一 ``(day, days)`` 重跑不会写出重复行。

#: 历史行固定键与顺序。JSONL 是长期文件，键顺序稳定才方便人眼 diff 与外部脚本。
HISTORY_KEYS = (
    "day",
    "days",
    "strategy_ret",
    "basket_mean",
    "excess",
    "covered",
    "required",
    "sufficient",
)


def _history_days(value: object) -> int | None:
    """``days`` 必须是正整数（``bool`` 不算）；其它类型/非正值返回 None。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _history_count(value: object) -> int | None:
    """把覆盖天数归一成非负 int；None、布尔、小数、非法值返回 None（不编 0）。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer() and value >= 0:
            return int(value)
        return None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
    return None


def _history_day(value: object) -> str:
    """把 day/date 归一成 ``YYYY-MM-DD``；无法识别时返回空串。"""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, str):
        return value.strip()
    # 不用 isinstance(value, date)：测试常 monkeypatch 模块级 date 来冻结「今天」，
    # 那会把 date 换成非类型对象。带 isoformat 的日期对象直接取值即可。
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        try:
            return str(isoformat())
        except (TypeError, ValueError):
            return ""
    return ""


def _history_key(record: object) -> tuple[str, int] | None:
    """取去重键 ``(day, days)``；非 dict、缺键或坏值返回 None。"""
    if not isinstance(record, dict):
        return None
    day = _history_day(record.get("day"))
    days = _history_days(record.get("days"))
    if not day or days is None:
        return None
    return day, days


def history_record(report: dict, *, day: str | None = None) -> dict | None:
    """把一份影子报告压成一行历史记录（八个固定键）。

    只做扁平化，不做任何计算或补零：报告里缺失的数值在历史行里仍是 ``None``
    （落 JSON 是 ``null``），这样「那天没数据」和「那天收益为零」不会混成同一
    个数。``coverage`` 缺失时三个覆盖键都是 ``None``；``days`` 缺失或不是正
    整数时整条记录不可用，返回 ``None`` 让调用方跳过。

    参数:
        report: :func:`build_report` 的返回，并额外带 ``days``；``day`` /
            ``date`` 用于确定记录日期。
        day: 记录日期（``YYYY-MM-DD``）；``None`` 时依次取 ``report["day"]``、
            ``report["date"]``，都没有则用当天。

    返回:
        键顺序固定为 :data:`HISTORY_KEYS` 的 dict；``days`` 不可用时为 ``None``。
    """
    if not isinstance(report, dict):
        return None
    days = _history_days(report.get("days"))
    if days is None:
        return None

    chosen: object = day
    if chosen is None:
        chosen = report.get("day")
        if chosen in (None, ""):
            chosen = report.get("date")
    if chosen in (None, ""):
        chosen = date.today().isoformat()
    day_key = _history_day(chosen)

    coverage = report.get("coverage")
    if isinstance(coverage, dict):
        covered = _history_count(coverage.get("covered"))
        required = _history_count(coverage.get("required"))
        flag = coverage.get("sufficient")
        if isinstance(flag, bool):
            sufficient = flag
        elif covered is None or required is None:
            sufficient = None
        else:
            # 与 build_report 一样相信布尔位；只有计数没有布尔位时按同一公式
            # 重算，避免历史行里出现「数字不够却标着充足」。
            sufficient = _coverage_sufficient(coverage)
    else:
        covered = required = sufficient = None

    return {
        "day": day_key,
        "days": days,
        "strategy_ret": _finite(report.get("strategy_ret")),
        "basket_mean": _finite(report.get("basket_mean")),
        "excess": _finite(report.get("excess")),
        "covered": covered,
        "required": required,
        "sufficient": sufficient,
    }


def history_records(reports, *, day: str | None = None) -> list[dict]:
    """把若干报告压成历史记录，丢掉不可用项并保持输入顺序。

    参数:
        reports: 可迭代的 report；允许混入 ``None`` 或缺少 ``days`` 的坏项。
        day: 统一记录日期；``None`` 时逐条从报告里取/退化为当天。

    返回:
        :func:`history_record` 的非空结果列表；``reports`` 不可迭代时为空列表。
    """
    if reports is None or isinstance(reports, (str, bytes, dict)):
        return []
    try:
        items = list(reports)
    except TypeError:
        return []
    records: list[dict] = []
    for report in items:
        record = history_record(report, day=day)
        if record is not None:
            records.append(record)
    return records


def append_history(path, records) -> int:
    """把记录追加到 JSONL 历史文件；按 ``(day, days)`` 去重并返回实际写入行数。

    已有的坏行（非 JSON、非 dict、缺 ``day`` / ``days``）只跳过、不修改；同一
    批里的重复项也只写第一条。所有待写行先拼成一个字符串，再以追加模式一次
    ``write`` 完成——中途失败不会留下半行。父目录不存在时自动创建；读文件时
    只把 ``FileNotFoundError`` 当作「没有历史」，其余 IO 异常照常上抛。

    参数:
        path: JSONL 文件路径（``str`` 或路径对象）。
        records: 可迭代的记录 dict；坏项跳过。

    返回:
        实际写入的行数；全是重复项时返回 ``0``（此时不创建文件/目录）。
    """
    if records is None or isinstance(records, (str, bytes, dict)):
        items: list[object] = []
    else:
        try:
            items = list(records)
        except TypeError:
            items = []

    existing_text = ""
    try:
        with open(path, encoding="utf-8") as handle:
            existing_text = handle.read()
    except FileNotFoundError:
        existing_text = ""

    seen: set[tuple[str, int]] = set()
    for line in existing_text.splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            record = json.loads(text)
        except (TypeError, ValueError):
            continue
        key = _history_key(record)
        if key is not None:
            seen.add(key)

    lines: list[str] = []
    for record in items:
        key = _history_key(record)
        if key is None or key in seen:
            continue
        lines.append(json.dumps(record, ensure_ascii=False, sort_keys=False) + "\n")
        seen.add(key)
    if not lines:
        return 0

    parent = os.path.dirname(os.fspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    payload = "".join(lines)
    if existing_text and not existing_text.endswith("\n"):
        # 上一行没换行就续写会在同一行拼出坏 JSON；先补一个换行再写。
        payload = "\n" + payload
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(payload)
    return len(lines)


# ── 数据接入（只有这里碰文件/数据库/行情） ────────────────────────────────

def load_pool(path: str) -> list[str]:
    """读代码清单（一行一个，支持 # 注释与 ``code,...`` CSV 行）。"""
    from backend.scripts.basket_replay import _read_codes

    return _read_codes(path)


def load_trading_dates(start: str, end: str) -> list[str]:
    """用现有回放的交易日历（IDX000300）取 ``[start, end]`` 的交易日。"""
    from backend.scripts.basket_replay import _load_calendar

    return _load_calendar(start, end)


def load_prices(codes: list[str], start: str, end: str) -> dict[str, list[float]] | None:
    """读若干代码的收盘价，按窗口交易日对齐成等长列表。

    列表里用 ``0.0`` 表示当天没有价格（停牌/缺数据）；``simulate`` 会忽略
    非正价格并沿用前值，因此不会把停牌误当成跌到 0。
    """
    from backend.scripts.basket_replay import _load_calendar, _load_prices

    raw = _load_prices(list(codes), start, end)
    calendar = _load_calendar(start, end)
    days = [day for day in calendar if start <= day <= end]
    if not days:
        days = sorted({
            day
            for series in raw.values()
            for day in series
            if start <= day <= end
        })
    if not days:
        return None
    return {
        str(code): [series.get(day, 0.0) for day in days]
        for code, series in raw.items()
    }


def load_equity(days: int) -> list[dict]:
    """读账本每日权益快照（升序）；模块级可 mock，单测不连库。"""
    from backend import mysql_db

    return mysql_db.get_daily_equity(days)


# ── 组合计算 ──────────────────────────────────────────────────────────────

def _monthly_rebalance(dates: list[str]) -> list[str]:
    """按月再平衡的日期（首月只建仓）；复用回放模块的同一口径。"""
    from backend.scripts.basket_replay import _monthly_first_days

    return _monthly_first_days(dates)


def _normalise_prices(
    raw: object, dates: list[str]
) -> dict[str, dict[str, float]]:
    """把 ``load_prices`` 的列表/字典两种形状统一成 ``code -> {date: price}``。"""
    result: dict[str, dict[str, float]] = {}
    if not isinstance(raw, dict):
        return result
    allowed = set(dates)
    for code, series in raw.items():
        mapping: dict[str, float] = {}
        if isinstance(series, dict):
            pairs: Iterable[tuple[object, object]] = series.items()
        elif isinstance(series, (list, tuple)):
            pairs = zip(dates, series)
        else:
            continue
        for day, value in pairs:
            key = _date_key(day)
            price = _finite(value)
            if key in allowed and price is not None and price > 0:
                mapping[key] = price
        if mapping:
            result[str(code)] = mapping
    return result


def _row_date(row: object) -> str:
    """取账本行的 ``record_date``，非 dict 返回空串。"""
    if not isinstance(row, dict):
        return ""
    return _date_key(row.get("record_date"))


def _resolve_baskets(
    codes_files: Sequence[str] | None,
    pool: str,
    seeds: Sequence[int],
) -> list[tuple[str, list[str]]]:
    """确定要回放的篮子：显式文件各算一只，否则按 seed 从池里抽 5 只。"""
    if codes_files:
        baskets: list[tuple[str, list[str]]] = []
        for path in codes_files:
            try:
                codes = load_pool(path)
            except Exception as exc:  # noqa: BLE001 - 文件问题统一翻成 rc 2
                raise _ParamError(f"读不了代码清单 {path}：{exc}") from None
            if not codes:
                raise _ParamError(f"代码清单为空：{path}")
            baskets.append((str(path), list(codes)))
        return baskets
    try:
        pool_codes = load_pool(pool)
    except Exception as exc:  # noqa: BLE001 - 池文件缺失/损坏统一翻成 rc 2
        raise _ParamError(f"读不了池文件 {pool}：{exc}") from None
    if not pool_codes:
        raise _ParamError(f"池文件为空：{pool}")
    if len(pool_codes) < PICK:
        raise _ParamError(
            f"池文件只有 {len(pool_codes)} 只，抽 {PICK} 只至少要 {PICK} 只：{pool}"
        )
    baskets = []
    ordered = sorted(pool_codes)
    for seed in seeds:
        picked = random.Random(int(seed)).sample(ordered, PICK)
        baskets.append((f"seed={seed}", picked))
    return baskets


def _compute(
    *,
    codes_files: Sequence[str] | None = None,
    pool: str = DEFAULT_POOL,
    seeds: Sequence[int] = DEFAULT_SEEDS,
    invest: float = DEFAULT_INVEST,
    days: int = DEFAULT_DAYS,
    cash: float = DEFAULT_CASH,
    lot: int = DEFAULT_LOT,
    cost_bps: float = DEFAULT_COST_BPS,
    commission_min: float = DEFAULT_COMMISSION_MIN,
    slippage_bps: float = DEFAULT_SLIPPAGE_BPS,
    monthly: bool = True,
    today: date | None = None,
    warn: Callable[[str], None] | None = None,
) -> dict:
    """跑一次影子比较，返回报告（含 ``days``/``errors`` 两个运行期键）。

    这个函数会调用 ``load_*`` 和 ``simulate``，不是纯函数；纯函数只有
    ``window_dates`` / ``strategy_coverage`` / ``strategy_return`` /
    ``basket_stats`` / ``build_report`` / ``format_line``。
    """
    count = max(1, int(days))
    current = today or date.today()
    lookback = max(CALENDAR_LOOKBACK_DAYS, count * 2 + 30)
    end_hint = current.isoformat()
    start_hint = (current - timedelta(days=lookback)).isoformat()

    # 先解析篮子文件：池文件不存在属于参数错误（rc 2），应在任何行情/账本
    # 访问之前失败，这样离线环境下也能得到确定的参数错误。
    baskets = _resolve_baskets(codes_files, pool, seeds)

    try:
        trading_days = load_trading_dates(start_hint, end_hint)
    except Exception as exc:  # noqa: BLE001 - 数据层失败统一翻成 rc 1
        raise _DataError(f"读交易日历失败：{exc}") from None
    window = window_dates(trading_days, count)
    if not window:
        raise _DataError("交易日历为空，无法确定影子窗口")
    start, end = window[0], window[-1]

    try:
        equity_rows = load_equity(EQUITY_HISTORY_DAYS)
    except Exception:  # noqa: BLE001 - 账本读不到时按现金 0% 处理
        equity_rows = []
    if not isinstance(equity_rows, (list, tuple)):
        equity_rows = []
    # 先算覆盖率再算收益：21/60 天快照时 strategy_return 会返回 None，日报据此
    # 印 n/a，而不是拿唯一一个点算出的 0.00% 冒充「这段没赚没亏」。
    coverage = strategy_coverage(equity_rows, window)
    window_rows = [
        row for row in equity_rows
        if start <= _row_date(row) <= end
    ]
    strategy_ret, strategy_source = strategy_return(window_rows, coverage)

    all_codes = sorted({code for _, codes in baskets for code in codes})
    try:
        raw_prices = load_prices(all_codes, start, end)
    except Exception as exc:  # noqa: BLE001 - 单批价格失败只让篮子全跳过
        if warn is not None:
            warn(f"读价格失败，本次篮子全部跳过：{type(exc).__name__}: {exc}")
        raw_prices = None
    price_maps = _normalise_prices(raw_prices, window)

    rebalance = _monthly_rebalance(window) if monthly else []
    results: list[dict] = []
    errors = 0
    for label, codes in baskets:
        missing = [code for code in codes if code not in price_maps]
        if missing:
            errors += 1
            if warn is not None:
                warn(f"跳过篮子 {label}：缺少价格 {','.join(missing)}")
            continue
        subset = {code: price_maps[code] for code in codes}
        try:
            result = simulate(
                subset,
                window,
                cash,
                lot=lot,
                rebalance=rebalance,
                cost_bps=cost_bps,
                slippage_bps=slippage_bps,
                commission_min=commission_min,
                invest=invest,
            )
        except Exception as exc:  # noqa: BLE001 - 单只篮子失败不影响其他篮子
            errors += 1
            if warn is not None:
                warn(f"跳过篮子 {label}：{type(exc).__name__}: {exc}")
            continue
        if not isinstance(result, dict):
            errors += 1
            if warn is not None:
                warn(f"跳过篮子 {label}：simulate 返回了非 dict")
            continue
        results.append(result)

    stats = basket_stats(results)
    report = build_report(
        start=start,
        end=end,
        strategy_ret=strategy_ret,
        strategy_source=strategy_source,
        basket=stats,
        invest=invest,
        seeds=seeds,
        coverage=coverage,
    )
    report["days"] = len(window)
    report["errors"] = errors
    return report


def shadow_line(days: int = DEFAULT_DAYS) -> str:
    """日报调用的静默入口：返回一行影子文本，失败时返回空串且绝不抛异常。

    不打印任何内容、不写文件；行情/账本读取仍只发生在 ``load_*`` 内。
    """
    try:
        count = max(1, int(days))
    except (TypeError, ValueError):
        count = DEFAULT_DAYS
    try:
        return format_line(_compute(days=count))
    except Exception:  # noqa: BLE001 - 日报旁路一行，失败就当没有
        return ""


#: 兼容旧入口名（job_defs 会按 ``shadow_line`` → ``build_line`` 探测）。
build_line = shadow_line


def shadow_lines(windows: Sequence[int] = DEFAULT_WINDOWS) -> str:
    """日报静默入口（多窗口）：每个窗口各算一份报告，再拼成一行。

    与 :func:`shadow_line` 一样静默：不打印、不写文件、不写日志。单个窗口的
    ``_compute`` 抛异常（行情缺失、账本读不到、参数非法……）只丢那一段，其余
    窗口照常输出；全部失败返回空串。这里只接 ``Exception``，``KeyboardInterrupt``
    等 ``BaseException`` 仍然向上冒泡，不会被日报旁路吞掉。

    参数:
        windows: 要比较的交易日窗口；默认 :data:`DEFAULT_WINDOWS`。

    返回:
        :func:`format_multi_line` 的一行文本；没有任何可用窗口时为空串。
    """
    try:
        requested = list(windows) if windows is not None else []
    except TypeError:  # 传了不可迭代的窗口列表（如单个 int），当作没有窗口
        return ""
    reports: list[dict] = []
    for days in requested:
        try:
            reports.append(_compute(days=days))
        except Exception:  # noqa: BLE001 - 日报旁路一段，失败就当这个窗口没有
            continue
    try:
        return format_multi_line(reports)
    except Exception:  # noqa: BLE001 - 兜底：渲染失败也不抛，免得拖垮日报
        return ""


def shadow_reports(windows: Sequence[int] = DEFAULT_WINDOWS) -> list[dict]:
    """日报静默入口（只要报告，不要文本）：失败窗口直接丢掉。

    :func:`shadow_lines` 的「只差一层渲染」版本。日报需要同一批报告做两件事：
    拼一行文本给人看、把八个键追加进 ``data/shadow_history.jsonl`` 留痕。先算
    文本再倒推报告是不可能的，所以这里把报告本身暴露出来。

    与其它静默入口一样：不打印、不写文件、不写日志；单个窗口失败只丢那一段，
    全部失败返回空列表；``BaseException``（如 ``KeyboardInterrupt``）照常冒泡。

    参数:
        windows: 要比较的交易日窗口；默认 :data:`DEFAULT_WINDOWS`。

    返回:
        按 ``windows`` 顺序排列的报告列表（可能为空）。
    """
    try:
        requested = list(windows) if windows is not None else []
    except TypeError:
        return []
    reports: list[dict] = []
    for days in requested:
        try:
            report = _compute(days=days)
        except Exception:  # noqa: BLE001 - 日报旁路一段，失败就当这个窗口没有
            continue
        if isinstance(report, dict):
            reports.append(report)
    return reports


# ── CLI ───────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    """构造命令行解析器（单独暴露给单测）。"""
    parser = argparse.ArgumentParser(
        prog="shadow_benchmark",
        description="现行规则 vs 等价被动篮子的同期收益（只读影子比较）。",
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--codes-file",
        action="append",
        metavar="PATH",
        help="显式篮子文件，可重复；与 --pool 二选一",
    )
    source.add_argument(
        "--pool",
        default=DEFAULT_POOL,
        metavar="PATH",
        help=f"代码池文件，默认 {DEFAULT_POOL}",
    )
    parser.add_argument(
        "--seeds",
        default=",".join(str(seed) for seed in DEFAULT_SEEDS),
        help="逗号分隔的随机种子，默认 101,102,103,104,105",
    )
    parser.add_argument("--invest", type=float, default=DEFAULT_INVEST,
                        help=f"仓位比例，默认 {DEFAULT_INVEST}")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS,
                        help=f"回看的交易日数，默认 {DEFAULT_DAYS}")
    parser.add_argument("--cash", type=float, default=DEFAULT_CASH,
                        help=f"初始现金，默认 {DEFAULT_CASH:.0f}")
    parser.add_argument("--lot", type=int, default=DEFAULT_LOT,
                        help=f"每手股数，默认 {DEFAULT_LOT}")
    parser.add_argument("--cost-bps", type=float, default=DEFAULT_COST_BPS,
                        help=f"佣金 bps（双边），默认 {DEFAULT_COST_BPS}")
    parser.add_argument("--commission-min", type=float,
                        default=DEFAULT_COMMISSION_MIN,
                        help=f"每笔最低佣金，默认 {DEFAULT_COMMISSION_MIN:.0f}")
    parser.add_argument("--slippage-bps", type=float,
                        default=DEFAULT_SLIPPAGE_BPS,
                        help=f"滑点 bps，默认 {DEFAULT_SLIPPAGE_BPS}")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--monthly", dest="monthly", action="store_true",
                      default=True, help="按月再平衡（默认）")
    mode.add_argument("--once", dest="monthly", action="store_false",
                      help="只在首日建仓，之后不再平衡")
    parser.add_argument("--json", action="store_true",
                        help="输出确定性的 JSON（sort_keys）")
    parser.add_argument("--out", metavar="PATH", default=None,
                        help="把同一份输出写入文件（--dry-run 时不写）")
    parser.add_argument("--append-history", metavar="PATH", default=None,
                        help="把本次窗口读数追加到 JSONL 历史文件（默认不写）")
    parser.add_argument("--dry-run", action="store_true",
                        help="只计算并打印，不写 --out 文件")
    return parser


def _parse_seeds(text: str) -> tuple[int, ...]:
    """解析逗号分隔的整数种子；空项或非整数抛 ``ValueError``。"""
    parts = [part.strip() for part in str(text).split(",")]
    if not parts or any(not part for part in parts):
        raise ValueError("--seeds 需要逗号分隔的整数，例如 101,102")
    values: list[int] = []
    for part in parts:
        try:
            values.append(int(part))
        except ValueError:
            raise ValueError(
                f"--seeds 里的 {part!r} 不是整数，例如 101,102"
            ) from None
    return tuple(values)


def _validated_seeds(parser: argparse.ArgumentParser, text: str) -> tuple[int, ...]:
    """解析种子，失败时走 ``parser.error``（rc 2）。"""
    try:
        return _parse_seeds(text)
    except ValueError as exc:
        parser.error(str(exc))
        raise AssertionError("parser.error 不会返回") from None


def _validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """校验数值参数；非法值一律 ``parser.error``（rc 2）。"""
    if not (0.0 < args.invest <= 1.0):
        parser.error("--invest 必须在 (0, 1] 之间")
    if args.days <= 0:
        parser.error("--days 必须是正整数")
    if not math.isfinite(args.cash) or args.cash <= 0:
        parser.error("--cash 必须大于 0")
    if args.lot <= 0:
        parser.error("--lot 必须是正整数")
    for name in ("cost_bps", "commission_min", "slippage_bps"):
        value = getattr(args, name)
        if not math.isfinite(value) or value < 0:
            parser.error(f"--{name.replace('_', '-')} 不能为负")


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口。

    参数:
        argv: 参数列表；``None`` 时读 ``sys.argv[1:]``。

    返回:
        ``0`` 成功；``2`` 参数/池文件错误；``1`` 数据不足或输出失败。
    """
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        seeds = _validated_seeds(parser, args.seeds)
        _validate_args(parser, args)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0

    try:
        report = _compute(
            codes_files=args.codes_file,
            pool=args.pool,
            seeds=seeds,
            invest=args.invest,
            days=args.days,
            cash=args.cash,
            lot=args.lot,
            cost_bps=args.cost_bps,
            commission_min=args.commission_min,
            slippage_bps=args.slippage_bps,
            monthly=args.monthly,
            warn=lambda message: print(f"影子基准：{message}", file=sys.stderr),
        )
    except _ParamError as exc:
        print(f"影子基准：{exc}", file=sys.stderr)
        return 2
    except _DataError as exc:
        print(f"影子基准：{exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI 最外层兜底，避免堆栈噪声
        print(f"影子基准：运行失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    # 历史留痕：本命令一次只算一个窗口（--days），所以这里是一份报告；日报那
    # 侧会把 20/60 两个窗口的报告一起交给 history_records。写失败按输出失败处理
    # （rc 1），但不影响已经算出来的 stdout —— 顺序上先写历史再渲染。
    reports = [report]
    history_written: int | None = None
    if args.append_history:
        try:
            history_written = append_history(
                args.append_history, history_records(reports)
            )
        except OSError as exc:
            print(
                f"影子基准：写不了历史文件 {args.append_history}：{exc}",
                file=sys.stderr,
            )
            return 1

    if args.json:
        payload = report
        if history_written is not None:
            payload = dict(report)
            payload["history"] = {
                "path": args.append_history,
                "written": history_written,
            }
        try:
            text = json.dumps(
                payload, ensure_ascii=False, sort_keys=True, allow_nan=False
            ) + "\n"
        except (TypeError, ValueError) as exc:
            print(f"影子基准：JSON 序列化失败：{exc}", file=sys.stderr)
            return 1
    else:
        line = format_line(report)
        text = line + "\n" if line else ""
        if history_written is not None:
            text += (
                f"历史：写入 {history_written} 条 → {args.append_history}\n"
            )

    if text:
        sys.stdout.write(text)
    if args.out and not args.dry_run:
        try:
            with open(args.out, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
        except OSError as exc:
            print(f"影子基准：写不了 {args.out}：{exc}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
