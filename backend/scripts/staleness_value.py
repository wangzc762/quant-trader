"""分数稳定性的经济价值：前 K 只的超额收益，与「晚 K 个交易日下单」的代价。

为什么需要它
------------
``backend.engine.staleness`` 只把「排名还站不站得住」数字化（Spearman、
Top-K 重合）；排名掉一半到底值多少钱，它不回答。这个 CLI 把同一批代码的
分数换算成收益，一次给两臂：

1. 按**当天**分数选出的前 K 只，未来 H 个交易日的平均收益比全池平均高多少
   （``fresh_excess``）——「现在的分数」值多少超额；
2. 按 **K 个交易日前的分数**选票，比按当天分数差多少（``decay``）——把
   「算分要用的数据晚到 K 天」这件事换算成百分比；
3. 可选：从**当天有有效收益**的代码里随机抽 K 只、抽 N 次取均值
   （``--control random5``，行里的 ``control``），再看前 K 只比它高多少
   （``fresh_vs_control``）—— 用来区分「打分本身有信息」与「只买 K 只的
   集中度效应」。

前两臂共用同一批测量日、同一批未来收益，所以 ``decay`` 与 ``fresh_excess``
可以直接相减，不需要另做一次实验。

第三臂是**纯加法**：不开（默认 ``--control none``）时行里连 ``control``
这个键都不存在，``rows`` / ``summary`` / 文本报表与没有这组参数时逐字节
一致；只有 ``--json`` 的 ``params`` 会多记三个「控制臂设置」（开没开、
抽多少次、种子多少），否则事后无法从产物里看出这份结果对应哪种口径。

口径
----
- **交易日历**：``shadow_benchmark.load_trading_dates``（底层是 ``IDX000300``
  的日线日期，升序）。取数窗口是 ``end`` 往前 ``(days + lag + horizon) * 3``
  个**自然日** —— 交易日约是自然日的 5/7，再乘 3 是给春节/国庆这类长假留的
  余量；窗口给短了，「历史不够」会被误报成「日历不可用」。
- **测量日**：日历里 ``<= end`` 的最后 ``--days`` 个交易日，再要求「前面还有
  第 ``lag`` 个交易日」且「后面还有第 ``horizon`` 个交易日」。两条都会让实际
  行数少于 ``--days``（最多 ``days - horizon`` 行）：最后 ``horizon`` 个交易日
  的未来还没走完，硬算就是把未知当成 0。判据用**日历下标**，不是自然日差 ——
  周末/长假会让两者差出好几天，滞后口径当场失真。
- **前 K**：``staleness.top_codes``（分数降序、同分按代码升序）。同分按代码
  升序不是洁癖：没有它，同一份分数两次运行可能给出不同的前 K，``--json``
  就没法逐字节比对。非数值 / NaN / ±inf / bool 由它直接丢掉。
- **收益**：``recommendation_track.forward_return``，入场 = 测量日收盘，出场
  = 其后第 H 个交易日收盘，单位是**百分比**（``1.23`` 表示 +1.23%）。缺价 /
  停牌 / 持有期没走完都是 ``None``，``staleness.mean`` 只对有效值取平均 ——
  不能拿 0 顶替，否则「还没走完」会被算成「不涨不跌」，把均值稀释掉。
- **全池**：清单里所有**有日线**的代码，与它们有没有分数无关。前 K 只的超额
  必须对着「同一天的同一个池子」算，否则超额里混进了选样偏差。
- **对照臂**：只在 ``--control random5`` 时算，样本是「当天 ``forward_return``
  有有效值」的代码（与 ``pool`` 同一个池子），按代码排序后由
  ``staleness.random_control`` 抽样；种子是
  ``stable_seed(--control-seed, 当天)`` —— 同一份数据同一个种子，逐日抽样
  可复现。每只代码只在自己的当天参与抽样，不跨日拼接；``control`` 是 N 次
  抽样的均值，``control_sd`` 是这些均值的样本标准差（有效代码不足 K 只、
  或只抽 1 次时没有波动可言，``control_sd`` 为 ``None``）。
- **精度**：逐日三个收益和汇总里的浮点都落 6 位小数（与
  ``recommendation_track`` 的 ``_round`` 同口径）。固定精度既是给人读的，
  也是 ``--json`` 能逐字节比对的前提。

取数
----
全部走真实接口；库边界集中在几个薄封装里，惰性 import，单测直接换掉它们：

- ``shadow_benchmark.load_trading_dates(start, end)`` → 升序日期列表
- ``bar_store.load_bars(code, start, end)`` → DataFrame(``date``/``close``)；
  可能是 ``None`` / 空表
- ``qbot_strategies.evaluate_symbol(code, instrument_type, as_of_date=day)``
  → 取 ``doc["score"]``
- ``recommendation_track.forward_return(dates, closes, day, horizon)``

``evaluate_symbol`` 遇到 ETF 会逐只打一条 ``fund_flow`` 的 warning（「ETF …
无主力资金流数据」）。CLI 入口把 logging 根级别压到 ERROR，保证 stderr 只有
本工具自己的错误行；**不重定向 sys.stdout**，报表照常走标准输出。

用法
----
    python -m backend.scripts.staleness_value --codes-file pool.txt
    python -m backend.scripts.staleness_value --codes-file pool.txt --days 40 --lag 10
    python -m backend.scripts.staleness_value --codes-file pool.txt --lag 0
    python -m backend.scripts.staleness_value --codes-file pool.txt --json
    python -m backend.scripts.staleness_value --codes-file pool.txt --control random5

退出码
------
0 正常；1 取数不可用（交易日历为空 / 没有可用的测量日 / 所有代码都没有
日线）；2 参数不合法（含 ``--control`` 不是 none 时 ``--control-draws`` /
``--control-seed`` 越界）或代码清单读不到（含清单为空）。错误一律是 stderr
一行、以「分数稳定性：」开头，不打印 traceback。
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence

from backend.engine.staleness import (
    CONTROL_SUMMARY_KEYS,
    SUMMARY_KEYS,
    format_report,
    mean,
    random_control,
    stable_seed,
    summarize,
    top_codes,
)

#: 默认测量多少个交易日。
DEFAULT_DAYS = 20
#: 默认不做对照臂（``none`` = 关，输出与没有这组参数时一致）。
DEFAULT_CONTROL = "none"
#: 对照臂默认抽多少次（只在 ``--control`` 不是 none 时生效）。
DEFAULT_CONTROL_DRAWS = 20
#: 对照臂默认种子（与测量日一起经 ``stable_seed`` 压成逐日种子）。
DEFAULT_CONTROL_SEED = 20261124
#: 默认滞后多少个交易日（0 = 不做滞后臂）。
DEFAULT_LAG = 5
#: 默认持有多少个交易日。
DEFAULT_HORIZON = 5
#: 默认 Top-K（与生产「前 5 名」口径一致）。
DEFAULT_TOP = 5
#: 东八区（生产按 Asia/Shanghai 切日）。
SHANGHAI = timezone(timedelta(hours=8))
#: 自然日窗口 = (days + lag + horizon) * 这个系数（长假余量）。
WINDOW_FACTOR = 3
#: 所有 stderr 错误行的前缀（与同目录 score_stability 一致）。
ERROR_PREFIX = "分数稳定性："
#: 落盘精度（与 ``recommendation_track._round`` 一致）。
DIGITS = 6
#: 已知会往 stderr 刷 warning 的 logger（ETF 资金流缺失）。
NOISE_LOGGERS = ("backend.engine.fund_flow",)
#: 一行的键序（JSON 逐字节可比的前提）。
ROW_KEYS = ("day", "fresh", "stale", "pool", "overlap")


# ── 小工具：脏值一律归 None ────────────────────────────────────────────────

def _num(value: Any) -> float | None:
    """只认有限实数；bool / None / 非数 / NaN / ±inf / 溢出 → None。

    ``bool`` 要单独挡：``float(True) == 1.0``，一条「字段缺失写成 False」的
    记录会变成真实的价格/收益。
    """
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _iso_day(value: Any) -> str | None:
    """把日期归一到 ``YYYY-MM-DD``；不合法返回 None。

    mongo 里正常是 ``datetime`` / ``Timestamp``，历史数据里也出现过字符串；
    ``str()`` 后取前 10 位对两者都对。``date.fromisoformat`` 只用于**校验**，
    拒绝 ``2026-11-31`` 这种能过字符串比较、但根本不存在的一天。
    """
    if value is None:
        return None
    text = str(value).strip()
    if len(text) < 10:
        return None
    day = text[:10]
    try:
        date.fromisoformat(day)
    except ValueError:
        return None
    return day


def _today() -> str:
    """今天（Asia/Shanghai）的 ``YYYY-MM-DD``。"""
    return datetime.now(SHANGHAI).date().isoformat()


def _round(value: Any) -> float | None:
    """有限浮点四舍五入到 6 位；``-0.0`` 折成 ``0.0``。

    ``-0.0`` 单独处理：JSON 会把它写成 ``-0.0``，同一个 0 出现两种写法，
    逐字节比对就没法做。
    """
    number = _num(value)
    if number is None:
        return None
    rounded = round(number, DIGITS)
    return 0.0 if rounded == 0 else rounded


# ── 惰性取数：库边界集中在这里（单测打桩点） ──────────────────────────────

def load_codes(path: str) -> list[str]:
    """读代码清单（复用 ``basket_replay._read_codes``）。

    格式与 ``--pool-file`` 完全一致：一行一个代码，``#`` 开头是注释，行尾
    ``#`` 之后与第一个逗号之后的内容忽略，按首次出现去重。文件读不到时
    照常抛 ``OSError``，由 ``main`` 翻成 rc 2。
    """
    from backend.scripts.basket_replay import _read_codes

    return list(_read_codes(path) or ())


def load_calendar(start: str, end: str) -> list[str]:
    """读 ``[start, end]`` 的交易日历（升序；空列表 = 不可用）。"""
    from backend.scripts import shadow_benchmark as sb

    return list(sb.load_trading_dates(start, end) or ())


def load_bars(code: str, start: str, end: str):
    """读一只代码的日线（``None`` / 空表都表示没有数据）。"""
    from backend.engine import bar_store

    return bar_store.load_bars(code, start, end)


def evaluate_symbol(code: str, instrument_type: str | None, day: str) -> Any:
    """按 ``as_of_date=day`` 算一只代码的筛选文档。

    模块路径是 ``backend.engine.qbot_strategies``：``backend`` 包根上没有
    ``qbot_strategies``，写成 ``from backend import qbot_strategies`` 会在
    运行期 ImportError —— 而 :func:`scores_on` 只丢「单只代码」，整块异常
    会被吞成「所有分数都是 None」的沉默空结果（第 23 轮真机就是这么空的）。
    """
    from backend.engine import qbot_strategies as qs

    return qs.evaluate_symbol(code, instrument_type, as_of_date=day)


def forward_return(dates: Sequence[Any], closes: Sequence[Any],
                   day: str, horizon: int) -> float | None:
    """``day`` 收盘买入、第 ``horizon`` 个交易日收盘卖出的百分比收益。"""
    from backend.engine import recommendation_track as rt

    return rt.forward_return(dates, closes, day, horizon)


def detect_instrument_type(code: str) -> str:
    """按代码前缀判标的类型（ETF 必须走 ETF 分支，否则打分口径不同）。

    复用 ``score_stability.detect_instrument_type``：它自己已经会把探测失败
    降级成 ``stock``，这里不再包一层 try。
    """
    from backend.scripts.score_stability import detect_instrument_type as _detect

    return _detect(code)


# ── 纯函数：日历 / 日线 / 分数 → 行 ────────────────────────────────────────

def calendar_days(calendar: Iterable[Any] | None) -> list[str]:
    """日历 → 升序去重的合法 ISO 日（脏项直接丢）。

    排序 + 去重让「下标」有唯一定义：滞后与持有期都必须数日历里的交易日，
    用 ``timedelta(days=K)`` 会在周末/长假上错两三天。
    """
    if calendar is None or isinstance(calendar, (str, bytes)):
        return []
    try:
        items = list(calendar)
    except TypeError:
        return []
    days = {day for day in (_iso_day(item) for item in items) if day is not None}
    return sorted(days)


def measurement_days(calendar: Iterable[Any] | None, days: int, lag: int,
                     horizon: int, end: str) -> list[str]:
    """``<= end`` 的最后 ``days`` 个交易日里，两臂都成立的那些（升序）。

    成立 = 「日历下标 >= ``lag``」（前面还有第 lag 个交易日）且
    「下标 + ``horizon`` 仍在日历内」（未来收益走得完）。后一条会把最后
    ``horizon`` 个交易日筛掉 —— 它们的结果只能等，不能猜。

    ``days < 1`` 返回空列表；``lag == 0`` 时第一条恒真。
    """
    if days < 1:
        return []
    calendar = calendar_days(calendar)
    window = [day for day in calendar if day <= end][-days:]
    position = {day: index for index, day in enumerate(calendar)}
    picked: list[str] = []
    for day in window:
        index = position[day]
        if index < lag:
            continue
        if index + horizon >= len(calendar):
            continue
        picked.append(day)
    return picked


def lag_day(calendar: Iterable[Any] | None, day: str, lag: int) -> str | None:
    """``calendar`` 里 ``day`` 往前第 ``lag`` 个交易日；不够长返回 None。

    ``lag <= 0`` 恒为 None（没有滞后臂）。``day`` 不在日历里时同样返回 None：
    这时「往前第 K 个交易日」没有唯一解释，宁可不猜。
    """
    if lag <= 0:
        return None
    calendar = calendar_days(calendar)
    try:
        index = calendar.index(day)
    except ValueError:
        return None
    if index - lag < 0:
        return None
    return calendar[index - lag]


def _column(bars: Any, name: str) -> list[Any]:
    """从 DataFrame / 映射 / 记录列表里取一列；取不到返回空列表。"""
    try:
        raw = bars.get(name) if isinstance(bars, Mapping) else bars[name]
    except (KeyError, IndexError, TypeError, AttributeError):
        return []
    if raw is None:
        return []
    try:
        return list(raw)
    except TypeError:
        return []


def bar_series(bars: Any) -> tuple[list[str], list[float | None]]:
    """日线 → ``(dates, closes)``；两条列表**等长且对齐**。

    接受 ``bar_store.load_bars`` 的 DataFrame，也接受 ``{"date": [...],
    "close": [...]}`` / 记录列表 —— 单测不必为了造两根 K 线去装 pandas。

    日期不合法的那一行整行丢掉（它不是一个能命名的交易日）；收盘价不合法
    的位置保留 ``None`` 占位：``forward_return`` 遇到 ``None`` 会返回
    ``None``，而**丢掉整行**会让后面的价格前移一位、把收益算到别的日子上。
    """
    if bars is None:
        return [], []
    try:
        if bool(getattr(bars, "empty", False)):
            return [], []
    except Exception:                     # noqa: BLE001 - 脏对象不该让取数失败
        pass

    raw_dates = _column(bars, "date")
    raw_closes = _column(bars, "close")
    if not raw_dates or not raw_closes:
        return [], []

    rows: list[tuple[str, float | None]] = []
    for raw_day, raw_close in zip(raw_dates, raw_closes):
        day = _iso_day(raw_day)
        if day is None:
            continue
        rows.append((day, _num(raw_close)))
    rows.sort(key=lambda item: item[0])   # 成对移动，不会让价格与日期错位
    return [day for day, _ in rows], [close for _, close in rows]


def scores_on(day: str, pairs: Iterable[tuple[str, Any]] | None) -> dict[str, Any]:
    """``[(代码, 类型)]`` → ``{代码: 原始分数}``（当天口径）。

    分数**原样**放进字典，连 ``None`` / 字符串 / NaN 都不在这里筛：过滤口径
    属于 ``top_codes``（它认「有限实数」），这里再筛一遍就有了第二套标准。
    单只代码抛异常只丢它自己，不带崩整天 —— 一只票的 K 线坏了，不该让这一天
    的统计整块消失。
    """
    scores: dict[str, Any] = {}
    for code, instrument_type in pairs or ():
        code = str(code)
        try:
            doc = evaluate_symbol(code, instrument_type, day)
        except Exception:                 # noqa: BLE001 - 单只失败 = 该只不可用
            continue
        if not isinstance(doc, Mapping):
            continue
        scores[code] = doc.get("score")
    return scores


def returns_on(day: str, series: Mapping[str, tuple[list[str], list[float | None]]],
               horizon: int) -> dict[str, float | None]:
    """``day`` 起持有 ``horizon`` 个交易日的收益表（``{代码: 百分比或 None}``）。"""
    returns: dict[str, float | None] = {}
    for code, (dates, closes) in (series or {}).items():
        try:
            returns[str(code)] = forward_return(dates, closes, day, horizon)
        except Exception:                 # noqa: BLE001 - 坏序列 = 该只没有收益
            returns[str(code)] = None
    return returns


def row_for(day: str, fresh_scores: Mapping[str, Any],
            stale_scores: Mapping[str, Any] | None,
            returns: Mapping[str, float | None], k: int, *,
            control_draws: int = 0,
            control_seed: int = 0) -> dict[str, Any]:
    """一天的测量结果（纯函数）：``day/fresh/stale/pool/overlap``。

    ``stale_scores is None`` 表示「不做滞后臂」（``--lag 0``）：此时 ``stale``
    与 ``overlap`` 都是 ``None``，而不是 0 —— 「没测」和「测出来是 0」是两件
    完全不同的事。

    前 K 只的收益取 ``returns.get(code)``：某只票在测量日没有价格（停牌、
    缺数据）就是 ``None``，由 ``mean`` 跳过并缩小分母，**不补 0**。

    ``control_draws > 0`` 时追加对照臂两个键（``control`` = 随机 K 只的均值、
    ``control_sd`` = 各次抽样均值的样本标准差），随机种子是
    ``stable_seed(control_seed, day)``，所以只要输入相同就逐字节可复现。
    ``control_draws <= 0``（默认）时这两个键**完全不出现** —— 不是写成
    ``None``：没测过的臂与「测出来没有值」在 ``--json`` 里必须能区分，
    默认关闭时行也必须与没有这组参数时逐字节一致。
    """
    fresh_top = top_codes(fresh_scores, k)
    stale_top = None if stale_scores is None else top_codes(stale_scores, k)

    fresh = mean(returns.get(code) for code in fresh_top)
    stale = None if stale_top is None else mean(returns.get(code) for code in stale_top)
    pool = mean(returns.values())
    overlap = None if stale_top is None else len(set(fresh_top) & set(stale_top))

    row: dict[str, Any] = {
        "day": day,
        "fresh": _round(fresh),
        "stale": _round(stale),
        "pool": _round(pool),
        "overlap": overlap,
    }
    if control_draws is not None and control_draws > 0:
        control, control_sd = random_control(
            returns, k,
            draws=control_draws,
            seed=stable_seed(control_seed, day),
        )
        row["control"] = _round(control)
        row["control_sd"] = _round(control_sd)
    return row


def collect(plan: Iterable[tuple[str, str | None]],
            pairs: Iterable[tuple[str, Any]] | None,
            series: Mapping[str, tuple[list[str], list[float | None]]],
            horizon: int, k: int, *,
            control_draws: int = 0,
            control_seed: int = 0) -> list[dict[str, Any]]:
    """按 ``[(测量日, 滞后日或 None)]`` 逐天组装行（升序，与 ``plan`` 同序）。

    分数按**日期**缓存：``t`` 的滞后日往往就是 ``t-1``，不缓存的话同一份分数
    会被重算两次（``evaluate_symbol`` 自己有 TTL 缓存，但那属于另一层，不该
    指望它）。缓存只活在这一次运行里，不跨进程。

    ``control_draws`` / ``control_seed`` 原样透传给 :func:`row_for`：``0``
    表示不做对照臂，行里不会多出 ``control`` 键。
    """
    cache: dict[str, dict[str, Any]] = {}

    def day_scores(day: str) -> dict[str, Any]:
        if day not in cache:
            cache[day] = scores_on(day, pairs)
        return cache[day]

    rows: list[dict[str, Any]] = []
    for day, before in plan or ():
        rows.append(row_for(
            day,
            day_scores(day),
            None if before is None else day_scores(before),
            returns_on(day, series, horizon),
            k,
            control_draws=control_draws,
            control_seed=control_seed,
        ))
    return rows


def first_score_error(pairs: Iterable[tuple[str, Any]] | None, day: str) -> str:
    """诊断用：在 ``day`` 上第一次打分**抛错**的原因（正常路径不走这里）。

    只看异常：某只票分数是 ``None`` 很正常（停牌、缺数据），不能当成
    「打分这一环坏了」；但**所有**代码都拿不到非 ``None`` 的分数时，
    说明引擎这一层整体失效，返回一句人话。
    """
    pairs = list(pairs or ())
    if not pairs:
        return "清单为空"
    for code, instrument_type in pairs:
        try:
            doc = evaluate_symbol(str(code), instrument_type, day)
        except Exception as exc:      # noqa: BLE001 - 只为把原因说成人话
            return f"{type(exc).__name__}: {exc}"
        if isinstance(doc, Mapping) and doc.get("score") is not None:
            return None
    return "所有代码的分数都是 None"


def empty_scores_hint(rows: Iterable[Mapping[str, Any]] | None,
                      pairs: Iterable[tuple[str, Any]] | None,
                      days: Iterable[str] | None) -> str | None:
    """所有测量日都没有任何分数时返回一句人话原因，否则 ``None``。

    ``fresh`` / ``stale`` 全空说明打分这一环整体失效（例如 import 路径写错、
    引擎不可用）。此时继续打印一张全是 ``None`` 的表、rc 还是 0，读者只会
    以为「新鲜度没有价值」—— 这正是第 23 轮真机踩到的沉默失败。
    """
    rows = list(rows or ())
    days = list(days or ())
    if not rows or not days:
        return None
    cause = first_score_error(pairs, days[-1])
    if cause is None:
        return None
    return f"所有测量日的打分都不可用（示例：{cause}）"


def build_summary(rows: Iterable[Mapping[str, Any]] | None) -> dict[str, Any]:
    """``staleness.summarize`` + 键序固定 + 浮点落 6 位。

    键序取 ``SUMMARY_KEYS``（``days/usable/.../overlap_mean``），不依赖上游
    dict 的构造顺序；浮点同样落 6 位，省得 JSON 里出现
    ``0.5000000000000001`` 这种尾巴。``days`` / ``usable`` 是计数，原样保留。

    开了对照臂时，``summarize`` 会多出 ``CONTROL_SUMMARY_KEYS`` 两个键；
    这里按同一顺序**追加**在末尾（``control_mean`` / ``fresh_vs_control``）。
    只追加**实际存在于 summary 的**键：控制臂一天有效值都没有时上游不产出
    它们，``--json`` 的 ``summary`` 就保持原来那 9 个键，而不是塞两个 null。
    """
    summary = summarize(rows)
    out: dict[str, Any] = {}
    for key in SUMMARY_KEYS:
        value = summary.get(key)
        out[key] = value if isinstance(value, int) else _round(value)
    for key in CONTROL_SUMMARY_KEYS:
        if key not in summary:
            continue
        value = summary.get(key)
        out[key] = value if isinstance(value, int) else _round(value)
    return out


def build_payload(rows: list[dict[str, Any]],
                  params: Mapping[str, Any]) -> dict[str, Any]:
    """JSON 载荷：``{"params", "rows", "summary"}``（键序即输出顺序）。"""
    return {
        "params": dict(params or {}),
        "rows": list(rows or ()),
        "summary": build_summary(rows),
    }


def to_json(payload: Mapping[str, Any]) -> str:
    """序列化：UTF-8 原样、缩进 2、拒绝 NaN/Infinity。

    ``allow_nan=False`` 是硬开关：万一哪天有 NaN 漏进结果，宁可当场抛错也不
    输出 ``NaN``（它既不是合法 JSON，也会让下游 ``json.loads`` 直接失败）。
    """
    return json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)


# ── 展示 / 入口 ───────────────────────────────────────────────────────────

def quiet_logging() -> None:
    """把 logging 根级别压到 ERROR（只压，不放开）。

    ``evaluate_symbol`` 对每只 ETF 会打一条「ETF … 无主力资金流数据」的
    warning；几百只下来 stderr 全是噪声，真正的错误行反而被埋掉。根级别
    压到 ERROR 就够了（子 logger 的 ``isEnabledFor`` 会走有效级别），
    另外把已知的几个 logger 再钉一次，免得将来有人给它们设了显式级别。

    已经是 CRITICAL 之类更高门槛时保持原样：这里只负责**更安静**，不负责
    让本来就安静的进程变吵。
    """
    root = logging.getLogger()
    level = root.level if root.level >= logging.ERROR else logging.ERROR
    root.setLevel(level)
    for name in NOISE_LOGGERS:
        logging.getLogger(name).setLevel(level)


def _configure_stderr() -> None:
    """把 CLI 的 stderr 统一成 UTF-8。

    Windows PowerShell 5.1 用 UTF-8 解码原生命令的 stderr，而 Python 在
    ``chcp 936`` 下默认按 GBK 写；不统一就会把中文错误行显示成乱码。单测把
    stderr 换成 ``StringIO`` 时没有 ``reconfigure``，自动跳过。
    """
    reconfigure = getattr(sys.stderr, "reconfigure", None)
    if callable(reconfigure):
        try:
            reconfigure(encoding="utf-8")
        except (OSError, ValueError):
            pass


def _fail(message: str, code: int) -> int:
    """stderr 一行原因 + 返回码；不抛栈。"""
    print(f"{ERROR_PREFIX}{message}", file=sys.stderr)
    return code


class UsageError(Exception):
    """argparse 的参数错误（翻成一行 stderr + rc 2，而不是多行 usage）。"""


class _Parser(argparse.ArgumentParser):
    """参数错误只留一行中文：argparse 默认会先打整段 usage。"""

    def error(self, message: str):     # noqa: D401 - 与基类同签名
        raise UsageError(message)


def build_parser() -> argparse.ArgumentParser:
    """构造命令行解析器（单独暴露给单测）。"""
    parser = _Parser(
        prog="python -m backend.scripts.staleness_value",
        description="分数稳定性的经济价值：前 K 只未来 H 日的超额，以及"
                    "「用 K 个交易日前的分数选票」会差多少（只读）。",
        epilog="只读：不写库、不写文件、不联网。",
    )
    parser.add_argument("--codes-file", dest="codes_file", required=True,
                        metavar="PATH",
                        help="代码清单（一行一个；支持 # 注释与 代码,备注）")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS, metavar="N",
                        help=f"测量多少个交易日（默认 {DEFAULT_DAYS}，必须 >= 1）")
    parser.add_argument("--lag", type=int, default=DEFAULT_LAG, metavar="K",
                        help=f"滞后多少个交易日（默认 {DEFAULT_LAG}，必须 >= 0；"
                             "0 表示不做滞后臂）")
    parser.add_argument("--horizon", type=int, default=DEFAULT_HORIZON,
                        metavar="H",
                        help=f"持有多少个交易日（默认 {DEFAULT_HORIZON}，"
                             "必须 >= 1）")
    parser.add_argument("--k", type=int, default=DEFAULT_TOP, metavar="TOP",
                        help=f"Top-K 口径（默认 {DEFAULT_TOP}，必须 >= 1）")
    parser.add_argument("--end", default=None, metavar="YYYY-MM-DD",
                        help="窗口右端（默认今天，Asia/Shanghai）")
    parser.add_argument("--control", choices=("none", "random5"),
                        default=DEFAULT_CONTROL, metavar="{none,random5}",
                        help="随机对照臂（默认 none = 关闭，输出与没有这个参数时"
                             "一致）。random5：从当天有有效收益的代码里随机抽 "
                             "K 只（默认 5，与 --k 同口径）、抽 N 次取均值 —— "
                             "用来区分「打分本身有信息」与「只买 5 只的集中度"
                             "效应」")
    parser.add_argument("--control-draws", dest="control_draws", type=int,
                        default=DEFAULT_CONTROL_DRAWS, metavar="N",
                        help=f"对照臂抽多少次（默认 {DEFAULT_CONTROL_DRAWS}；"
                             "只在 --control 不是 none 时生效，且必须 >= 1）")
    parser.add_argument("--control-seed", dest="control_seed", type=int,
                        default=DEFAULT_CONTROL_SEED, metavar="SEED",
                        help=f"对照臂的随机种子（默认 {DEFAULT_CONTROL_SEED}；"
                             "与测量日一起压成逐日种子，同一份数据同一个种子"
                             "结果可复现；必须 >= 0）")
    parser.add_argument("--json", action="store_true",
                        help="输出 JSON（键序固定，便于逐字节比对）")
    return parser


def _window_start(end: str, days: int, lag: int, horizon: int) -> str:
    """取数窗口左端：``end`` 往前 ``(days + lag + horizon) * 3`` 个自然日。"""
    span = (int(days) + int(lag) + int(horizon)) * WINDOW_FACTOR
    return (date.fromisoformat(end) - timedelta(days=span)).isoformat()


def _run(argv: Sequence[str] | None) -> int:
    """解析参数 → 取数 → 计算 → 输出；返回码见模块 docstring。"""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except UsageError as exc:
        return _fail(f"参数不合法：{exc}", 2)
    except SystemExit as exc:          # --help / --version
        return int(exc.code) if isinstance(exc.code, int) else 0

    if args.days < 1:
        return _fail(f"参数不合法：--days 必须 >= 1（收到 {args.days}）", 2)
    if args.lag < 0:
        return _fail(f"参数不合法：--lag 必须 >= 0，0 表示不做滞后臂"
                     f"（收到 {args.lag}）", 2)
    if args.horizon < 1:
        return _fail(f"参数不合法：--horizon 必须 >= 1（收到 {args.horizon}）", 2)
    if args.k < 1:
        return _fail(f"参数不合法：--k 必须 >= 1（收到 {args.k}）", 2)
    # 对照臂的两个旋钮只在开了对照臂时校验：``--control none`` 下它们只是
    # 「记录下来的设置」，不该因为一个用不到的 0 把整次运行变成 rc 2。
    if args.control not in (None, "", "none"):
        if args.control_draws < 1:
            return _fail(
                f"参数不合法：--control-draws 必须 >= 1（收到 {args.control_draws}）",
                2)
        if args.control_seed < 0:
            return _fail(
                f"参数不合法：--control-seed 必须 >= 0（收到 {args.control_seed}）",
                2)

    end = _iso_day(args.end) if args.end is not None else _today()
    if end is None:
        return _fail(f"参数不合法：--end 必须是 YYYY-MM-DD（收到 {args.end!r}）", 2)

    try:
        codes = load_codes(args.codes_file)
    except Exception as exc:          # noqa: BLE001 - 清单读不到 → 2
        return _fail(f"读取代码清单失败：{exc}", 2)
    codes = [str(code).strip() for code in codes or () if str(code).strip()]
    if not codes:
        return _fail(f"代码清单为空：{args.codes_file}", 2)

    start = _window_start(end, args.days, args.lag, args.horizon)
    try:
        calendar = load_calendar(start, end)
    except Exception as exc:          # noqa: BLE001 - 日历读不到 → 1
        return _fail(f"读取交易日历失败：{exc}", 1)
    calendar = calendar_days(calendar)
    if not calendar:
        return _fail("交易日历不可用（IDX000300 没有 K 线）", 1)

    days = measurement_days(calendar, args.days, args.lag, args.horizon, end)
    if not days:
        return _fail(
            f"{start} ~ {end} 的 {len(calendar)} 个交易日里没有可用的测量日"
            f"（--days {args.days} / --lag {args.lag} / "
            f"--horizon {args.horizon}）", 1)

    series: dict[str, tuple[list[str], list[float | None]]] = {}
    for code in codes:
        try:
            bars = load_bars(code, start, end)
        except Exception:             # noqa: BLE001 - 单只读不到 = 该只没有日线
            continue
        dates, closes = bar_series(bars)
        if dates:
            series[code] = (dates, closes)
    if not series:
        return _fail(
            f"清单里的 {len(codes)} 只代码都没有日线（{start} ~ {end}）", 1)

    pairs = [(code, detect_instrument_type(code)) for code in series]
    plan = [(day, lag_day(calendar, day, args.lag)) for day in days]
    # ``none`` → 0 次抽样：``row_for`` 见到 0 就完全不产出 control 键，
    # 默认关闭时行与没有这组参数时逐字节一致。
    control = args.control or DEFAULT_CONTROL
    control_draws = args.control_draws if control != "none" else 0
    rows = collect(plan, pairs, series, args.horizon, args.k,
                   control_draws=control_draws,
                   control_seed=args.control_seed)
    hint = empty_scores_hint(rows, pairs, days)
    if hint:
        return _fail(hint, 1)

    # 键序：先保持原有的六项，控制臂设置只在**真正开启**时追加在末尾 ——
    # 这样 ``--control none``（默认）的 ``--json`` 与改动前逐字节一致。
    params = {
        "end": end,
        "days": args.days,
        "lag": args.lag,
        "horizon": args.horizon,
        "k": args.k,
        "codes_file": args.codes_file,
    }
    if control != "none":
        params["control"] = control
        params["control_draws"] = args.control_draws
        params["control_seed"] = args.control_seed
    if args.json:
        print(to_json(build_payload(rows, params)))
        return 0
    print(format_report(rows, params))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口；返回码见模块 docstring（0 / 1 / 2）。

    最外层再兜一层异常：参数错、数据错都在内层翻译成人话了，但「任何情况下
    都不打印 traceback」是硬要求 —— 兜底路径也只留一行 stderr + rc 1。
    """
    quiet_logging()
    _configure_stderr()
    try:
        return _run(argv)
    except Exception as exc:          # noqa: BLE001 - 兜底：不抛栈、不吞掉返回码
        return _fail(f"运行失败：{exc}", 1)


__all__ = [
    "DEFAULT_CONTROL",
    "DEFAULT_CONTROL_DRAWS",
    "DEFAULT_CONTROL_SEED",
    "DEFAULT_DAYS",
    "DEFAULT_HORIZON",
    "DEFAULT_LAG",
    "DEFAULT_TOP",
    "ROW_KEYS",
    "UsageError",
    "bar_series",
    "build_payload",
    "build_summary",
    "calendar_days",
    "collect",
    "detect_instrument_type",
    "empty_scores_hint",
    "evaluate_symbol",
    "first_score_error",
    "forward_return",
    "lag_day",
    "load_bars",
    "load_calendar",
    "load_codes",
    "main",
    "measurement_days",
    "quiet_logging",
    "returns_on",
    "row_for",
    "scores_on",
    "to_json",
]


if __name__ == "__main__":
    raise SystemExit(main())
