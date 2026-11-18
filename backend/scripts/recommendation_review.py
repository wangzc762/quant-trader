"""生产推荐复盘：推荐清单到底有没有跑赢自己的候选池和指数。

为什么需要它
------------
``screening_results`` 每天 08:52 落一份文档，四个月攒了 86 份。日常只看「今天
推荐了什么」，没人回答「这些推荐事后赚钱了吗、比不选还差吗、比指数强吗」。本
脚本把这件事固化成一个**只读** CLI：拿每份文档的候选、文档日的收盘价，以及
``IDX000300`` 的交易日历，算 5/10/20 个交易日后的收益，三个口径并排看。

口径（照此实现，不要按感觉改）
-----------------------------
- **文档日** ``day``：文档里的 ``date`` 字段（ISO 字符串）；``date`` 缺失时
  退回 ``screened_at`` 的日期部分。**不是** ``_id`` 的时间，也不是
  ``screened_at`` 的时分秒。同一 ``day`` 有多份文档时只保留**最后一份**（按
  输入顺序） —— 否则同一天会被重复计入均值。
- **三组**：①``can_buy=True`` 的候选等权；②当天**全部**候选（通常 15 只）
  等权 —— 包括 ``can_buy=False`` 的；③``IDX000300``（沪深300）自身。
- **入场价** = 文档日**收盘价**，取自日线库，**不是**文档里的 ``price`` 字段
  （那是盘中 / 盘前快照，和收盘价不是一个东西）。
- **出场价** = 其后第 n 个交易日的收盘价（n = 5/10/20）。交易日一律以
  ``IDX000300`` 的日期序列为准，**不是**自然日 —— 用自然日会让长假前后全部
  错位。
- **缺价**（文档日没有该标的收盘价，或价格非正 / NaN）与**未来数据不足**
  （日历上第 n 个交易日不存在，或该标的当天没有 K 线）一律**跳过并计数**，
  绝不用 0 或前值填充 —— 填出来的收益会污染均值。
- **日收益** = 组内有效标的的等权平均：先算每只的收益率，再取均值（不是先
  平均价格）。组内一只都没有 → ``None``（渲染成 ``n/a``），不是 0。
- **汇总**的均值 / 胜率都按**日观测**算：均值 = 逐日等权收益的均值，胜率 =
  收益 > 0 的天数占比。对比行用**逐日配对差值**的均值（只有两侧都有值的日子
  才配对），不是「两个均值之差」。
- **重叠窗口**：相邻文档只差 1 个交易日，86 个日观测远不是 86 个独立样本。
  汇总里固定打印 ``≈ N 个独立 5 日块``（N = 有效文档数 / 5，向下取整），免得
  有人把 86 天当成 86 次独立试验。
- **按类型分组**（``--group-by instrument_type``）：在「可买 / 池子」两个口径上
  再按候选的 ``instrument_type`` 拆分，取值 ``stock`` / ``etf_broad`` /
  ``etf_sector`` / ``etf_strategy``；缺失、``None``、空串、``"nan"`` 以及认不
  出的值一律归 ``unknown``。拆分同样**按日聚合**：先算同一天同类型的等权收
  益，再进窗口统计（不是把所有观测直接摊平）；指数不拆。某类型在某周期没有
  有效样本 → ``n/a``（不是 0），该类型行仍按固定顺序保留。

数据来源（全部只读）
-------------------
- 文档：Mongo 集合 ``screening_results``（``load_documents``，惰性 import，
  单测一律打桩，绝不连库）。
- 个股日线：``backend.engine.bar_store.load_bars``。生产容器里用
  ``QUANT_BARS_COLLECTION=daily_bars_frozen`` 指向冻结快照，读数才可横比。
- 指数：``IDX000300``（沪深300）；它的日期序列同时充当交易日历。

用法
----
    python -m backend.scripts.recommendation_review
    python -m backend.scripts.recommendation_review --start 2026-06-25 --end 2026-11-18
    python -m backend.scripts.recommendation_review --horizons 5,10,20 --limit 20
    python -m backend.scripts.recommendation_review --group-by instrument_type
    python -m backend.scripts.recommendation_review --group-by instrument_type --json > review.json

退出码
------
0 正常；2 参数不合法（日期 / ``--horizons`` / ``--limit`` / argparse）；1 没有
可用文档（Mongo 读不到、窗口里没有文档，或全部缺价 / 未来数据不足）。
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import sys
import unicodedata
from collections.abc import Mapping
from datetime import date, datetime

logger = logging.getLogger(__name__)

#: 指数在 K 线库里的键，同时充当交易日历。
INDEX_KEY = "IDX000300"
#: 生产筛选文档的集合名。
COLLECTION = "screening_results"
#: 默认持有期（交易日）。
DEFAULT_HORIZONS = (5, 10, 20)
#: 文本行宽上限（**显示列**，汉字算 2 列）。
LINE_WIDTH = 100

#: 三个口径，顺序即渲染顺序（也决定了 JSON 的键序）。
GROUP_KEYS = ("can_buy", "pool", "index")
GROUP_LABELS = {"can_buy": "可买", "pool": "池子", "index": "指数"}

#: ``--group-by`` 的取值；``none`` 是默认（输出与旧版逐字节一致）。
GROUP_BY_CHOICES = ("none", "instrument_type")

#: 按类型拆分只针对这两个口径（指数不拆），顺序即渲染顺序。
TYPED_GROUP_KEYS = ("can_buy", "pool")

#: 标的类型：顺序固定，``unknown`` 兜底且**永远占一行**（即使样本为 0）。
TYPE_KEYS = ("stock", "etf_broad", "etf_sector", "etf_strategy", "unknown")
#: 分组表的标题（括号里用 JSON 口径键，和 ``--json`` 的键一一对应）。
TYPE_TITLES = {"can_buy": "按类型分组（can_buy）", "pool": "按类型分组（pool）"}

#: 两行对比：(键, 左口径, 右口径, 标签)。标签照需求原文写，和 JSON 键一一对应。
COMPARISONS = (
    ("can_buy_minus_pool", "can_buy", "pool", "can_buy − 池子"),
    ("pool_minus_index", "pool", "index", "池子 − 指数"),
)

#: 跳过计数的固定键序；前两个是复盘最关心的（缺价 / 未来数据不足）。
SKIP_KEYS = (
    "missing_price",
    "short_future",
    "not_trading_day",
    "no_date",
    "no_candidates",
)
SKIP_LABELS = {
    "missing_price": "缺价",
    "short_future": "未来数据不足",
    "not_trading_day": "非交易日",
    "no_date": "无日期",
    "no_candidates": "无候选",
}

#: 空输入时文本报表的唯一一行。
EMPTY_TEXT = "没有可复盘的文档（窗口内没有文档，或全部缺价 / 未来数据不足）"

TABLE_TITLE = "逐日明细（收益单位 %，括号内为该周期有效样本数；n/a = 数据不足）"
SUMMARY_TITLE = "汇总（均值 = 逐日等权收益的均值，胜率 = 收益 > 0 的天数占比；单位 %）"
PAIR_TITLE = "对比（逐日配对差值，只有两侧都有值的日子才配对；单位 %）"


# ── 纯函数：展示宽度与文本工具 ─────────────────────────────────────────────

def display_width(text: str) -> int:
    """字符串的**显示列数**：全角 / 宽字符算 2 列，其余算 1 列。

    为什么不用 ``len()``：``审计`` 是 2 个字符但占 4 列，按 ``len()`` 排版
    会让中文表头与数据列错位，也会让「行宽 <= 100」的契约在终端里失效。
    """
    return sum(
        2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        for char in str(text)
    )


def _pad(text: str, width: int, align: str = "right") -> str:
    """按显示宽度补空格到 ``width`` 列；已经超宽就原样返回（不截断）。"""
    gap = width - display_width(text)
    if gap <= 0:
        return text
    if align == "left":
        return text + " " * gap
    return " " * gap + text


def _clip_width(text: str, width: int = LINE_WIDTH) -> str:
    """按显示宽度截到 ``width`` 列；真截断时用 ``…`` 收尾（截后仍 <= width）。"""
    if display_width(text) <= width:
        return text
    if width <= 0:
        return ""
    kept: list[str] = []
    used = 0
    for char in text:
        size = 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        if used + size > width - 1:
            break
        kept.append(char)
        used += size
    return "".join(kept) + "…"


def _fit(text: str, width: int = LINE_WIDTH) -> list[str]:
    """把多行文本逐行截到 ``width`` 显示列（兜底，正常排版远不到上限）。"""
    return [_clip_width(line, width) for line in str(text).splitlines()]


# ── 纯函数：数值归一化 ─────────────────────────────────────────────────────

def _finite(value) -> float | None:
    """转成有限 float；``None`` / 布尔 / 坏值 / NaN / Inf 一律 None。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _price(value) -> float | None:
    """价格只接受**正的有限数**：0、负数、NaN 都是坏数据（会除以 0）。"""
    number = _finite(value)
    return number if number is not None and number > 0.0 else None


def _as_int(value) -> int | None:
    """宽松转 int（``"5"`` → 5）；布尔 / 坏值返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(str(value).strip(), 10) if isinstance(value, str) else int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _round(value: float | None, digits: int = 6) -> float | None:
    """四舍五入并把 ``-0.0`` 归一成 ``0.0``（否则文本会出现 ``-0.00``）。"""
    if value is None:
        return None
    rounded = round(float(value), digits)
    return 0.0 if rounded == 0 else rounded


def _mean(values) -> float | None:
    """算术平均；空列表 → None（不是 0）。"""
    items = list(values)
    return sum(items) / len(items) if items else None


def _win_rate(values) -> float | None:
    """胜率 = 严格大于 0 的占比；空列表 → None。"""
    items = list(values)
    if not items:
        return None
    return sum(1 for value in items if value > 0.0) / len(items)


def _iso_day(value) -> str | None:
    """把各种日期写法压成 ``YYYY-MM-DD``；认不出来返回 None。"""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        text = value.strip()
        if len(text) < 10:
            return None
        try:
            return date.fromisoformat(text[:10]).isoformat()
        except ValueError:
            return None
    return None


def _truthy(value) -> bool:
    """落库的布尔字段宽松判定（``True`` / ``1`` / ``"true"`` / ``"1"``）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return _finite(value) == 1.0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "是")
    return False


def _instrument_type(candidate) -> str:
    """候选的标的类型，一律落进 ``TYPE_KEYS`` 之一（认不出 → ``unknown``）。

    缺失 / ``None`` / 空串 / ``"nan"``（pandas 把 object 列的缺失值写成这个
    字符串，JSON 里也可能出现）/ 大写写法都归一；**不抛异常** —— 类型只是
    分组维度，坏值不该让整天的复盘失败。
    """
    if not isinstance(candidate, Mapping):
        return "unknown"
    raw = candidate.get("instrument_type")
    if isinstance(raw, str):
        text = raw.strip().lower()
    elif raw is None:
        text = ""
    else:
        text = str(raw).strip().lower()     # 数字 / 布尔等一律转文本再判
    return text if text in TYPE_KEYS else "unknown"


# ── 纯函数：持有期解析 ─────────────────────────────────────────────────────

def parse_horizons(value) -> list[int]:
    """解析 ``"5,10,20"`` → ``[5, 10, 20]``（升序去重）；非法抛 ``ValueError``。

    CLI 用它做严格校验（非法参数要 rc=2）；纯函数内部的 ``_normalize_horizons``
    则尽量宽容 —— 手工构造的行里混进一个坏周期不该让整张表渲染失败。
    """
    if isinstance(value, str):
        raw = value.split(",")
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        raise ValueError(f"--horizons 需要字符串或列表，得到 {value!r}")

    parsed: list[int] = []
    for item in raw:
        text = str(item).strip()
        if not text:
            raise ValueError("--horizons 里有空项（例如 '5,,10'）")
        try:
            number = int(text, 10)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"--horizons 里的 {item!r} 不是整数") from exc
        if number < 1:
            raise ValueError(f"--horizons 必须都 >= 1，得到 {number}")
        if number not in parsed:
            parsed.append(number)
    if not parsed:
        raise ValueError("--horizons 至少要给一个周期")
    return sorted(parsed)


def _normalize_horizons(horizons) -> list[int]:
    """宽容版：丢掉认不出的项，返回升序去重的正整数列表。

    ``"5,10,20"`` 这样的字符串也认（按逗号切），免得调用方多写一行拆分；
    认不出的项只是被丢掉，不抛异常。
    """
    if isinstance(horizons, str):
        raw = horizons.split(",")
    else:
        raw = list(horizons or ())
    found: set[int] = set()
    for item in raw:
        number = _as_int(item.strip() if isinstance(item, str) else item)
        if number is not None and number > 0:
            found.add(number)
    return sorted(found)


# ── 纯函数：前瞻收益 ───────────────────────────────────────────────────────

def forward_return(closes, entry_idx, n):
    """第 ``entry_idx`` 根收盘到其后第 ``n`` 根的收益率（小数）；算不出返回 None。

    Args:
        closes: 按日期升序的收盘价序列（list / tuple；可含 ``None`` / NaN）。
        entry_idx: 入场那根的下标（文档日在交易日历里的位置）。
        n: 持有多少个**交易日**（必须 >= 1）。

    Returns:
        ``(closes[entry_idx + n] - closes[entry_idx]) / closes[entry_idx]``；
        下标越界、``n < 1``、任一端不是正的有限数时返回 ``None``。**不**用 0
        或前值兜底 —— 那样会把「没数据」伪装成「零收益」。
    """
    if isinstance(entry_idx, bool) or isinstance(n, bool):
        return None
    try:
        count = len(closes)
    except TypeError:
        return None
    index = _as_int(entry_idx)
    horizon = _as_int(n)
    if index is None or horizon is None:
        return None
    if horizon < 1 or index < 0:
        return None
    exit_idx = index + horizon
    if index >= count or exit_idx >= count:
        return None
    entry = _price(closes[index])
    exit_price = _price(closes[exit_idx])
    if entry is None or exit_price is None:
        return None
    return (exit_price - entry) / entry


# ── 纯函数：取数结果的形状归一化 ───────────────────────────────────────────

def _series(frame):
    """把 DataFrame / 行列表压成 ``(dates, closes)``；空或坏形状返回 None。

    只认两种输入：``bar_store.load_bars`` 的 DataFrame（``date`` / ``close``
    两列）和测试用的 ``[{"date": ..., "close": ...}, ...]``。日期按升序重排，
    坏日期（认不出 ISO）直接丢掉 —— 它进不了交易日历，留着只会错位。
    """
    if frame is None:
        return None
    if hasattr(frame, "empty"):
        # DataFrame 或等价物：`empty` 为 True 就是「没这一段」。
        if getattr(frame, "empty", True):
            return None
        getter = getattr(frame, "get", None)
        if getter is None:
            return None
        raw_dates, raw_closes = getter("date"), getter("close")
        if raw_dates is None or raw_closes is None:
            return None
        try:
            pairs = list(zip(list(raw_dates), list(raw_closes)))
        except TypeError:
            return None
    elif isinstance(frame, (list, tuple)):
        pairs = []
        for row in frame:
            if isinstance(row, Mapping):
                pairs.append((row.get("date"), row.get("close")))
            elif isinstance(row, (list, tuple)) and len(row) >= 2:
                pairs.append((row[0], row[1]))
            else:
                return None
    else:
        return None

    kept = []
    for raw_day, raw_close in pairs:
        day = _iso_day(raw_day)
        if day is not None:
            kept.append((day, raw_close))
    if not kept:
        return None
    kept.sort(key=lambda item: item[0])
    return [item[0] for item in kept], [item[1] for item in kept]


def _close_map(frame) -> dict[str, float | None] | None:
    """``{日期: 收盘}``；取不到这一段返回 None。同一天重复出现以最后一条为准。"""
    series = _series(frame)
    if series is None:
        return None
    return {day: close for day, close in zip(series[0], series[1])}


def _doc_day(doc) -> str | None:
    """文档日：优先 ``date``，缺失时退回 ``screened_at`` 的日期部分。"""
    if not isinstance(doc, Mapping):
        return None
    for key in ("date", "screened_at"):
        day = _iso_day(doc.get(key))
        if day is not None:
            return day
    return None


def _candidate_rows(doc) -> list[dict]:
    """文档里的候选列表；不是 list 就当空池（不猜、不从 summary 里凑）。"""
    raw = doc.get("candidates") if isinstance(doc, Mapping) else None
    if not isinstance(raw, (list, tuple)):
        return []
    return [row for row in raw if isinstance(row, Mapping)]


def _fetch_frame(bars, code):
    """``bars`` 可以是 ``callable(code)``（生产）或 ``{code: frame}``（测试）。"""
    if callable(bars):
        return bars(code)
    if isinstance(bars, Mapping):
        return bars.get(code)
    return None


def _member_closes(bars, code) -> dict[str, float | None] | None:
    """单个标的的 ``{日期: 收盘}``；取数异常 / 空 frame 一律 None（降级成缺价）。"""
    try:
        frame = _fetch_frame(bars, code)
        return _close_map(frame)
    except Exception as exc:              # noqa: BLE001 - 取数失败只降级，不中断
        logger.debug("读取 %s 日线失败：%s", code, exc)
        return None


# ── 纯函数：逐日复盘 ───────────────────────────────────────────────────────

def _review_day(day, candidates, pos, calendar, index_closes, horizons, skipped, bars,
                with_types=False):
    """算一天的三组收益；返回明细行（该日已确认落在交易日历上）。

    ``with_types=True`` 时额外算 ``{口径: {类型: {周期: {"ret", "n"}}}}`` 并挂在
    行的 ``by_type`` 上 —— 同一天同一类型多只候选**先取等权均值**，与「三组」
    口径一致；这样汇总到窗口时一天只贡献一个观测。
    """
    members = []
    for candidate in candidates:
        code = candidate.get("code")
        closes = _member_closes(bars, code) if code is not None else None
        entry = _price(closes.get(day)) if closes is not None else None
        if entry is None:
            skipped["missing_price"] += 1
            continue
        members.append({
            "can_buy": _truthy(candidate.get("can_buy")),
            "closes": closes,
            "entry": entry,
            "type": _instrument_type(candidate),
        })

    groups: dict[str, dict[int, dict]] = {name: {} for name in GROUP_KEYS}
    typed: dict[str, dict[str, dict[int, dict]]] = {
        name: {} for name in TYPED_GROUP_KEYS
    } if with_types else {}
    for horizon in horizons:
        exit_idx = pos + horizon
        exit_day = calendar[exit_idx] if exit_idx < len(calendar) else None
        # 先按「标的 × 周期」算一次，再分给两个口径 —— 同一只标的不能因为
        # 同时属于 can_buy 和池子就被计两次「未来数据不足」。
        returns: list[float | None] = []
        for member in members:
            exit_price = (
                _price(member["closes"].get(exit_day))
                if exit_day is not None else None
            )
            if exit_price is None:
                # 日历不够长，或该标的在出场日没有 K 线。
                skipped["short_future"] += 1
                returns.append(None)
                continue
            returns.append((exit_price - member["entry"]) / member["entry"])

        for name in TYPED_GROUP_KEYS:
            picked = [
                value for member, value in zip(members, returns)
                if value is not None and (name == "pool" or member["can_buy"])
            ]
            groups[name][horizon] = {"ret": _round(_mean(picked)), "n": len(picked)}
            if not with_types:
                continue
            # 同一天同一类型先等权平均；没有有效值的类型留空（渲染成 n/a），
            # 但仍然占一行 —— 分组表是「按类型看输赢」，没有样本本身是结论。
            buckets: dict[str, list[float]] = {tkey: [] for tkey in TYPE_KEYS}
            for member, value in zip(members, returns):
                if value is None:
                    continue
                if name == "pool" or member["can_buy"]:
                    buckets[member["type"]].append(value)
            for tkey in TYPE_KEYS:
                typed[name].setdefault(tkey, {})[horizon] = {
                    "ret": _round(_mean(buckets[tkey])),
                    "n": len(buckets[tkey]),
                }
        index_ret = forward_return(index_closes, pos, horizon)
        groups["index"][horizon] = {
            "ret": _round(index_ret),
            "n": 1 if index_ret is not None else 0,
        }

    row = {
        "day": day,
        "candidates": len(candidates),
        "can_buy": sum(1 for row in candidates if _truthy(row.get("can_buy"))),
        "buyable": sum(1 for row in candidates
                       if _truthy(row.get("buyable", True))),
        "regime_blocked": sum(1 for row in candidates
                              if _truthy(row.get("regime_blocked"))),
        "groups": groups,
    }
    if with_types:
        row["by_type"] = typed
    return row


def review_documents(docs, bars, index, horizons, group_by="none") -> dict:
    """把筛选文档 × 日线 × 指数压成逐日明细行（纯函数，不碰 Mongo）。

    Args:
        docs: ``screening_results`` 文档列表（dict）。同日多份只保留最后一份。
        bars: ``callable(code) -> frame | None``，或 ``{code: frame}``。frame 是
            ``bar_store.load_bars`` 的 DataFrame，或 ``[{"date", "close"}]``。
        index: ``IDX000300`` 的 frame；它的日期序列就是交易日历。
        horizons: 持有期（交易日），如 ``[5, 10, 20]``。
        group_by: ``"none"``（默认）或 ``"instrument_type"``。后者会在每行多挂
            一个 ``by_type = {口径: {类型: {周期: {"ret", "n"}}}}``（口径固定
            ``can_buy`` / ``pool``，类型固定 ``TYPE_KEYS`` 顺序），默认不挂 ——
            保证旧版 JSON 逐字节不变。

    Returns:
        ``{"rows": [...], "skipped": {...}}``。``rows`` 按 ``day`` 升序，每行
        固定键 ``day / candidates / can_buy / buyable / regime_blocked /
        groups``（``group_by="instrument_type"`` 时再加 ``by_type``）；
        ``groups[口径][周期] = {"ret": 小数|None, "n": int}``。
        ``skipped`` 是 ``SKIP_KEYS`` 的计数，用来解释「为什么样本少了」。

    返回 dict 而不是裸 list：跳过计数必须和明细一起交出去，否则报表只能
    显示「n/a」，说不出是哪一段缺口。
    """
    periods = _normalize_horizons(horizons)
    with_types = isinstance(group_by, str) and group_by.strip().lower() == "instrument_type"
    skipped = {key: 0 for key in SKIP_KEYS}
    rows: list[dict] = []
    if not periods:
        return {"rows": rows, "skipped": skipped}

    index_series = _series(index)
    if index_series is None:
        return {"rows": rows, "skipped": skipped}
    calendar, index_closes = index_series
    calendar_pos = {day: pos for pos, day in enumerate(calendar)}

    # 先按文档日去重（保留最后一份），跳过计数才不会被同日重复放大。
    picked: list[dict] = []
    slots: dict[str, int] = {}
    for doc in docs or ():
        if not isinstance(doc, Mapping):
            skipped["no_date"] += 1
            continue
        day = _doc_day(doc)
        if day is None:
            skipped["no_date"] += 1
            continue
        if day in slots:
            picked[slots[day]] = doc
        else:
            slots[day] = len(picked)
            picked.append(doc)

    for doc in picked:
        day = _doc_day(doc)
        candidates = _candidate_rows(doc)
        if not candidates:
            skipped["no_candidates"] += 1
            continue
        pos = calendar_pos.get(day)
        if pos is None:
            skipped["not_trading_day"] += 1
            continue
        try:
            row = _review_day(day, candidates, pos, calendar, index_closes,
                              periods, skipped, bars, with_types=with_types)
        except Exception as exc:          # noqa: BLE001 - 单日坏数据不拖垮整表
            logger.warning("复盘 %s 失败，按无数据处理：%s", day, exc)
            skipped["no_date"] += 1
            continue
        rows.append(row)

    rows.sort(key=lambda row: row["day"])
    return {"rows": rows, "skipped": skipped}


# ── 纯函数：汇总 ───────────────────────────────────────────────────────────

def _cell(row, name, horizon) -> dict:
    """取 ``row["groups"][name][horizon]``；缺失 / 坏形状一律 ``{"ret": None, "n": 0}``。"""
    empty = {"ret": None, "n": 0}
    groups = row.get("groups") if isinstance(row, Mapping) else None
    if not isinstance(groups, Mapping):
        return empty
    bucket = groups.get(name)
    if not isinstance(bucket, Mapping):
        return empty
    cell = bucket.get(horizon)
    if cell is None:
        # JSON 往返后周期键会变成字符串，顺手兼容一下。
        cell = bucket.get(str(horizon))
    if not isinstance(cell, Mapping):
        return empty
    count = cell.get("n")
    return {
        "ret": _finite(cell.get("ret")),
        "n": count if isinstance(count, int) and not isinstance(count, bool)
        and count >= 0 else 0,
    }


def _row_has_value(row, names) -> bool:
    """这一行在任一给定口径的任一周期上有没有算出数。"""
    groups = row.get("groups") if isinstance(row, Mapping) else None
    if not isinstance(groups, Mapping):
        return False
    for name in names:
        bucket = groups.get(name)
        if not isinstance(bucket, Mapping):
            continue
        for horizon in bucket:
            if _cell(row, name, horizon)["ret"] is not None:
                return True
    return False


def summarize(rows, horizons) -> dict:
    """按口径 × 周期汇总均值 / 胜率，并给出「独立 5 日块」提示。

    Args:
        rows: ``review_documents`` 的 ``rows``。
        horizons: 持有期列表。

    Returns:
        ``{"horizons": [...], "groups": {口径: {周期: {"mean", "win_rate",
        "days", "obs"}}}, "comparisons": {对比键: {周期: {"mean", "win_rate",
        "days"}}}, "overlap": {"valid_days", "block", "blocks"}}``。

        均值 / 胜率都只统计**有值**的日观测；``days`` 是参与统计的日数，
        ``obs`` 是标的观测数（同日多只只算一天，但 obs 会更大）。
        ``overlap.blocks = valid_days // 5`` —— 重叠窗口下别把日观测当独立样本。
    """
    periods = _normalize_horizons(horizons)
    items = [row for row in (rows or ()) if isinstance(row, Mapping)]

    groups: dict[str, dict[int, dict]] = {}
    for name in GROUP_KEYS:
        groups[name] = {}
        for horizon in periods:
            values, obs = [], 0
            for row in items:
                cell = _cell(row, name, horizon)
                if cell["ret"] is None:
                    continue          # 没有收益就没有观测，别把 n 也算进 obs
                obs += cell["n"]
                values.append(cell["ret"])
            groups[name][horizon] = {
                "mean": _round(_mean(values)),
                "win_rate": _round(_win_rate(values), 4),
                "days": len(values),
                "obs": obs,
            }

    comparisons: dict[str, dict[int, dict]] = {}
    for key, left, right, _label in COMPARISONS:
        comparisons[key] = {}
        for horizon in periods:
            diffs = []
            for row in items:
                one = _cell(row, left, horizon)["ret"]
                other = _cell(row, right, horizon)["ret"]
                if one is not None and other is not None:
                    diffs.append(one - other)
            comparisons[key][horizon] = {
                "mean": _round(_mean(diffs)),
                "win_rate": _round(_win_rate(diffs), 4),
                "days": len(diffs),
            }

    valid_days = sum(1 for row in items if _row_has_value(row, ("can_buy", "pool")))
    return {
        "horizons": list(periods),
        "groups": groups,
        "comparisons": comparisons,
        "overlap": {"valid_days": valid_days, "block": 5, "blocks": valid_days // 5},
    }


def _type_cell(row, name, tkey, horizon) -> dict:
    """取 ``row["by_type"][name][tkey][horizon]``；缺失 / 坏形状 → 空单元。"""
    empty = {"ret": None, "n": 0}
    typed = row.get("by_type") if isinstance(row, Mapping) else None
    if not isinstance(typed, Mapping):
        return empty
    bucket = typed.get(name)
    if not isinstance(bucket, Mapping):
        return empty
    cells = bucket.get(tkey)
    if not isinstance(cells, Mapping):
        return empty
    cell = cells.get(horizon)
    if cell is None:
        # JSON 往返后周期键会变成字符串，顺手兼容一下。
        cell = cells.get(str(horizon))
    if not isinstance(cell, Mapping):
        return empty
    count = cell.get("n")
    return {
        "ret": _finite(cell.get("ret")),
        "n": count if isinstance(count, int) and not isinstance(count, bool)
        and count >= 0 else 0,
    }


def summarize_by_type(rows, horizons) -> dict:
    """按标的类型汇总「可买 / 池子」两个口径的均值 / 胜率 / 样本数。

    逐日明细里的 ``by_type`` 已经**按日等权**（同一天同一类型多只候选先取
    均值），所以这里每个有值的天只贡献一个观测 —— 与 ``summarize`` 的「日
    观测」口径一致，不会因为某类型一天里候选多就被放大权重。

    Args:
        rows: ``review_documents(..., group_by="instrument_type")`` 的 ``rows``。
        horizons: 持有期列表。

    Returns:
        ``{口径: {类型: {周期: {"mean", "win_rate", "days", "obs"}}}}``，
        口径固定 ``can_buy`` / ``pool``，类型固定 ``TYPE_KEYS`` 顺序且**总是
        全部出现**（没有样本的类型每个周期都是 ``mean=None`` / ``days=0``）。
        ``days`` 是该类型在该周期有值的天数，``obs`` 是标的观测数。
    """
    periods = _normalize_horizons(horizons)
    items = [row for row in (rows or ()) if isinstance(row, Mapping)]

    summary: dict[str, dict[str, dict[int, dict]]] = {}
    for name in TYPED_GROUP_KEYS:
        summary[name] = {}
        for tkey in TYPE_KEYS:
            summary[name][tkey] = {}
            for horizon in periods:
                values, obs = [], 0
                for row in items:
                    cell = _type_cell(row, name, tkey, horizon)
                    if cell["ret"] is None:
                        continue      # 没有收益就没有观测，别把 n 也算进 obs
                    obs += cell["n"]
                    values.append(cell["ret"])
                summary[name][tkey][horizon] = {
                    "mean": _round(_mean(values)),
                    "win_rate": _round(_win_rate(values), 4),
                    "days": len(values),
                    "obs": obs,
                }
    return summary


# ── 纯函数：渲染 ───────────────────────────────────────────────────────────

def _horizons_of(row) -> list[int]:
    """从一行里反推它有哪些周期（``format_table(rows)`` 只有 rows 一个参数）。"""
    groups = row.get("groups") if isinstance(row, Mapping) else None
    if not isinstance(groups, Mapping):
        return []
    found: set[int] = set()
    for bucket in groups.values():
        if not isinstance(bucket, Mapping):
            continue
        for key in bucket:
            number = _as_int(key)
            if number is not None and number > 0:
                found.add(number)
    return sorted(found)


def _pct(value, digits: int = 2, signed: bool = True) -> str:
    """小数 → 百分数文本；``None`` 打 ``n/a``。"""
    number = _finite(value)
    if number is None:
        return "n/a"
    return f"{number * 100:+.{digits}f}" if signed else f"{number * 100:.{digits}f}"


def _ret_cell(cell: dict, with_count: bool = True) -> str:
    """明细单元格：``+1.23(3)``；无值打 ``n/a``（不补 ``(0)``）。"""
    if cell["ret"] is None:
        return "n/a"
    text = _pct(cell["ret"])
    return f"{text}({cell['n']})" if with_count else text


def format_table(rows) -> str:
    """逐日明细表：每天三行（可买 / 池子 / 指数），每格带该周期样本数。

    Args:
        rows: ``review_documents`` 的 ``rows``（周期从行内容反推）。

    Returns:
        定宽文本；每行 <= 100 显示列。没有行时返回 ``EMPTY_TEXT``。
    """
    items = [row for row in (rows or ()) if isinstance(row, Mapping)]
    periods: list[int] = []
    for row in items:
        for horizon in _horizons_of(row):
            if horizon not in periods:
                periods.append(horizon)
    periods.sort()
    if not items or not periods:
        return EMPTY_TEXT

    cell_width = 12
    header = (_pad("日期", 10, "left") + "  " + _pad("口径", 4, "left") + "  "
              + "  ".join(_pad(f"{day}日", cell_width) for day in periods))
    lines = [TABLE_TITLE, header]
    for row in items:
        for index, name in enumerate(GROUP_KEYS):
            day_cell = (_pad(str(row.get("day") or "-"), 10, "left")
                        if index == 0 else " " * 10)
            cells = [
                _ret_cell(_cell(row, name, horizon), with_count=name != "index")
                for horizon in periods
            ]
            lines.append(
                day_cell + "  " + _pad(GROUP_LABELS[name], 4, "left") + "  "
                + "  ".join(_pad(cell, cell_width) for cell in cells)
            )
    return "\n".join(_fit("\n".join(lines)))


def format_summary(summary) -> str:
    """汇总表 + 两行对比 + 「独立 5 日块」提示。

    Args:
        summary: ``summarize`` 的输出。

    Returns:
        定宽文本；每行 <= 100 显示列。缺字段时按 ``n/a`` 渲染，不抛异常。
    """
    data = summary if isinstance(summary, Mapping) else {}
    periods = _normalize_horizons(data.get("horizons"))
    groups = data.get("groups") if isinstance(data.get("groups"), Mapping) else {}
    comparisons = (data.get("comparisons")
                   if isinstance(data.get("comparisons"), Mapping) else {})
    overlap = data.get("overlap") if isinstance(data.get("overlap"), Mapping) else {}

    if not periods:
        return EMPTY_TEXT

    # 标签列按最长的对比标签自适应，保证「can_buy − 池子」这类中英混排不出错位。
    label_width = max([12] + [display_width(item[3]) for item in COMPARISONS])
    mean_width, rate_width = 10, 7

    def _block(values: dict) -> str:
        parts = []
        for horizon in periods:
            cell = values.get(horizon) if isinstance(values, Mapping) else None
            cell = cell if isinstance(cell, Mapping) else {}
            parts.append(_pad(_pct(cell.get("mean")), mean_width)
                         + "  " + _pad(_pct(cell.get("win_rate"), digits=1), rate_width))
        return "  ".join(parts)

    head = _pad("口径", label_width, "left") + "  " + "  ".join(
        _pad(f"{day}日 均值", mean_width) + "  " + _pad("胜率", rate_width)
        for day in periods
    )
    lines = [SUMMARY_TITLE, head]
    for name in GROUP_KEYS:
        lines.append(
            _pad(GROUP_LABELS[name], label_width, "left") + "  "
            + _block(groups.get(name) if isinstance(groups, Mapping) else {})
        )

    pool_days = [str((groups.get("pool") or {}).get(day, {}).get("days", 0))
                 for day in periods] if isinstance(groups.get("pool"), Mapping) else []
    if pool_days:
        lines.append(
            _pad("样本天数", label_width, "left") + "  "
            + "  ".join(_pad(f"{day}日 {count}", mean_width) for day, count in
                        zip(periods, pool_days))
        )

    lines.append(PAIR_TITLE)
    for key, _left, _right, label in COMPARISONS:
        lines.append(
            _pad(label, label_width, "left") + "  "
            + _block(comparisons.get(key) if isinstance(comparisons, Mapping) else {})
        )

    valid = overlap.get("valid_days")
    blocks = overlap.get("blocks")
    if not isinstance(valid, int) or isinstance(valid, bool):
        valid = 0
    if not isinstance(blocks, int) or isinstance(blocks, bool):
        blocks = valid // 5
    lines.append(
        f"提示：日观测是重叠窗口，≈ {blocks} 个独立 5 日块（{valid} 个有效文档 / 5）。"
    )
    return "\n".join(_fit("\n".join(lines)))


def format_by_type(by_type, horizons) -> str:
    """按 ``instrument_type`` 拆分的两张汇总表（``can_buy`` / ``pool``）。

    Args:
        by_type: ``summarize_by_type`` 的输出（``--json`` 里的同名键）。
        horizons: 持有期列表（``payload["horizons"]``）。

    Returns:
        定宽文本，列与汇总表一致（均值 / 胜率 / 样本数），每行 <= 100 显示列。
        ``by_type`` 为空或没有周期时返回 ``""``，调用方据此决定是否追加。

    ``n`` 列 = 该类型在**各周期中最大的样本天数**：数据完整时就是天数；某个
    周期样本更少（例如日历末尾凑不满 20 日）也不会让 n 变小。某类型在某周期
    没有有效样本 → 该格 ``n/a``，该行仍按 ``TYPE_KEYS`` 顺序保留。
    """
    data = by_type if isinstance(by_type, Mapping) else {}
    periods = _normalize_horizons(horizons)
    if not periods or not data:
        return ""

    # 类型列宽按最长的 ``etf_strategy``（12 列）与汇总表对齐。
    label_width = max([12] + [display_width(key) for key in TYPE_KEYS])
    count_width, mean_width, rate_width = 5, 10, 7

    def _cell_of(buckets, tkey, horizon) -> dict:
        cells = buckets.get(tkey) if isinstance(buckets, Mapping) else None
        if not isinstance(cells, Mapping):
            return {}
        cell = cells.get(horizon)
        if cell is None:
            # JSON 往返后周期键会变成字符串，顺手兼容一下。
            cell = cells.get(str(horizon))
        return cell if isinstance(cell, Mapping) else {}

    head = _pad("类型", label_width, "left") + "  " + _pad("n", count_width)
    for horizon in periods:
        head += ("  " + _pad(f"{horizon}日 均值", mean_width)
                 + "  " + _pad("胜率", rate_width))

    blocks: list[str] = []
    for name in TYPED_GROUP_KEYS:
        buckets = data.get(name)
        buckets = buckets if isinstance(buckets, Mapping) else {}
        lines = [TYPE_TITLES[name], head]
        for tkey in TYPE_KEYS:
            cells, days = [], []
            for horizon in periods:
                cell = _cell_of(buckets, tkey, horizon)
                cells.append(_pad(_pct(cell.get("mean")), mean_width)
                             + "  " + _pad(_pct(cell.get("win_rate"), digits=1),
                                           rate_width))
                count = cell.get("days")
                if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                    days.append(count)
            lines.append(
                _pad(tkey, label_width, "left") + "  "
                + _pad(str(max(days) if days else 0), count_width) + "  "
                + "  ".join(cells)
            )
        blocks.append("\n".join(lines))
    return "\n".join(_fit("\n".join(blocks)))


def build_payload(*, rows, summary, skipped, horizons, documents,
                  start=None, end=None, by_type=None) -> dict:
    """``--json`` 的唯一形状（键序固定，两次运行逐字节相同）。

    ``by_type`` 只在 ``--group-by instrument_type`` 时传入；为 ``None`` 时
    **不**添加这个键，默认 JSON 的键集合与旧版逐字节一致。
    """
    payload = {
        "start": start,
        "end": end,
        "horizons": list(_normalize_horizons(horizons)),
        "documents": int(documents),
        "usable_documents": int(
            (summary.get("overlap") or {}).get("valid_days") or 0
        ),
        "rows": list(rows or ()),
        "summary": summary,
        "skipped": {key: int((skipped or {}).get(key) or 0) for key in SKIP_KEYS},
    }
    if by_type is not None:
        payload["by_type"] = by_type
    return payload


def format_report(payload) -> str:
    """文本总报表：标题 + 覆盖/跳过摘要 + 逐日明细 + 汇总。"""
    data = payload if isinstance(payload, Mapping) else {}
    rows = data.get("rows") or []
    summary = data.get("summary") or {}
    skipped = data.get("skipped") if isinstance(data.get("skipped"), Mapping) else {}
    start = data.get("start") or "-"
    end = data.get("end") or "-"
    documents = data.get("documents")
    usable = data.get("usable_documents")

    skip_bits = "、".join(
        f"{SKIP_LABELS[key]} {int(skipped.get(key) or 0)}" for key in SKIP_KEYS
    )
    lines = [
        f"生产推荐复盘 {start} ~ {end}",
        f"文档 {documents} 份，可用 {usable} 份",
        f"跳过：{skip_bits}",
        "（缺价按标的计，未来数据不足按标的×周期计；跳过的样本不进均值）",
        format_table(rows),
        format_summary(summary),
    ]
    if isinstance(data.get("by_type"), Mapping):
        block = format_by_type(data.get("by_type"), data.get("horizons"))
        if block:
            lines.append(block)
    return "\n".join(_fit("\n".join(lines)))


# ── 取数（惰性 import；单测一律打桩，绝不连库）──────────────────────────────

def load_documents(start: str | None = None, end: str | None = None,
                   limit: int | None = None,
                   collection: str = COLLECTION) -> list[dict]:
    """读 ``screening_results`` 文档（只读，按 ``date`` 升序）。

    Args:
        start / end: 文档日 ``[start, end]``（ISO 字符串，含端点）。
        limit: 只保留最近 N 份（升序切片取尾部）。
        collection: 集合名（默认 ``screening_results``）。

    Raises:
        RuntimeError: Mongo 不可用（``get_db()`` 返回 None）。
    """
    from backend.db import get_db

    db = get_db()
    if db is None:
        raise RuntimeError("MongoDB 不可用（get_db() 返回 None）")

    query: dict = {}
    day_range: dict = {}
    if start:
        day_range["$gte"] = start
    if end:
        day_range["$lte"] = end
    if day_range:
        query["date"] = day_range
    projection = {"date": 1, "screened_at": 1, "candidates": 1,
                  "summary": 1, "result_status": 1}
    cursor = db[collection].find(query, projection).sort("date", 1)
    docs = [doc for doc in cursor if isinstance(doc, dict)]
    if limit:
        docs = docs[-int(limit):]
    return docs


def load_index(start: str | None = None):
    """读 ``IDX000300`` 的日线（交易日历 + 指数收益都来自它）。"""
    from backend.engine import bar_store

    return bar_store.load_bars(INDEX_KEY, start=start)


def build_bar_loader(start: str | None = None):
    """返回 ``code -> frame`` 的只读取数器（带缓存；失败一律 None）。

    ``load_bars`` 返回 DataFrame 或 None；这里**不**用 ``if frame`` 判空
    （DataFrame 的真值是模糊的），交给 ``_series`` 用 ``empty`` 判断。
    """
    from backend.engine import bar_store

    cache: dict[str, object] = {}

    def loader(code):
        key = "" if code is None else str(code).strip()
        if not key:
            return None
        if key in cache:
            return cache[key]
        try:
            frame = bar_store.load_bars(key, start=start)
        except Exception as exc:          # noqa: BLE001 - 单只失败只降级
            logger.warning("读取 %s 日线失败：%s", key, exc)
            frame = None
        cache[key] = frame
        return frame

    return loader


# ── CLI ────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    """构造命令行解析器（单独暴露给单测）。"""
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.recommendation_review",
        description="生产推荐复盘：推荐清单 vs 候选池 vs 沪深300 的 n 日收益。",
        epilog="只读：不写库、不联网。窗口默认取 screening_results 的全部文档。",
    )
    parser.add_argument("--start", metavar="YYYY-MM-DD", help="文档日下界（含）")
    parser.add_argument("--end", metavar="YYYY-MM-DD", help="文档日上界（含）")
    parser.add_argument(
        "--horizons", default="5,10,20", metavar="5,10,20",
        help="持有期（交易日），逗号分隔，默认 5,10,20",
    )
    parser.add_argument("--limit", type=int, default=None, metavar="N",
                        help="只取最近 N 份文档")
    parser.add_argument(
        "--group-by", choices=GROUP_BY_CHOICES, default="none",
        help="分组口径：none（默认，三组汇总）或 instrument_type"
             "（按标的类型拆 can_buy / 池子）",
    )
    parser.add_argument("--json", action="store_true",
                        help="输出 JSON（键序固定，便于逐字节比对）")
    return parser


def _fail(message: str, code: int) -> int:
    """stderr 一行原因 + 返回码；不抛栈。"""
    print(f"推荐复盘：{message}", file=sys.stderr)
    return code


def _tolerant_streams() -> None:
    """把 stdout / stderr 的编码错误降级成替换字符。

    控制台代码页不认中文时（例如 cp1252），``print`` 会抛 UnicodeEncodeError，
    整条命令崩在最后一秒。降级成 ``?`` 比丢掉整张表好。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue                  # StringIO / 管道包装：没有 reconfigure 就跳过
        try:
            reconfigure(errors="replace")
        except Exception:             # noqa: BLE001 - 编码设置失败不该影响复盘
            pass


def _apply_limit(docs, limit: int | None) -> list[dict]:
    """只保留最近 N 份文档（按文档日升序，缺失日期的排在最前）。"""
    items = [doc for doc in (docs or ()) if isinstance(doc, Mapping)]
    if limit is None:
        return items
    if limit <= 0:
        return []
    items.sort(key=lambda doc: _doc_day(doc) or "")
    return items[-limit:]


def main(argv=None) -> int:
    """命令行入口；返回码见模块 docstring（0 / 1 / 2）。"""
    parser = build_parser()
    _tolerant_streams()               # 放在 parse_args 前：--help 也要能打印中文
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    start = _iso_day(args.start)
    if args.start is not None and start is None:
        return _fail("--start 必须是 YYYY-MM-DD", 2)
    end = _iso_day(args.end)
    if args.end is not None and end is None:
        return _fail("--end 必须是 YYYY-MM-DD", 2)
    if start and end and start > end:
        return _fail("--start 不能晚于 --end", 2)

    try:
        horizons = parse_horizons(args.horizons)
    except ValueError as exc:
        return _fail(str(exc), 2)

    if args.limit is not None and args.limit <= 0:
        return _fail("--limit 必须是正整数", 2)

    try:
        docs = load_documents(start=start, end=end, limit=args.limit)
    except Exception as exc:              # noqa: BLE001 - 取数失败 → 没有文档
        return _fail(f"读取 {COLLECTION} 失败：{exc}", 1)
    docs = _apply_limit(docs, args.limit)
    if not docs:
        span = f"{start or '最早'} ~ {end or '最新'}"
        return _fail(f"{span} 没有 {COLLECTION} 文档", 1)

    # 日线只从最早的文档日往后取：入场价在文档日，更早的 K 线这一遍用不上。
    # 不这么收口的话，86 份文档 × 15 只候选会把每只标的的四年日线全拉一遍。
    day_hints = [day for day in (_doc_day(doc) for doc in docs) if day]
    bar_start = start or (min(day_hints) if day_hints else None)

    try:
        index = load_index(start=bar_start)
    except Exception as exc:              # noqa: BLE001 - 指数缺失 → 建不了日历
        return _fail(f"读取指数 {INDEX_KEY} 失败：{exc}", 1)
    if _series(index) is None:
        return _fail(f"指数 {INDEX_KEY} 没有 K 线，建不了交易日历", 1)

    try:
        bars = build_bar_loader(start=bar_start)
    except Exception as exc:              # noqa: BLE001 - 与指数同属取数失败
        return _fail(f"日线取数器初始化失败：{exc}", 1)

    result = review_documents(docs, bars, index, horizons,
                              group_by=args.group_by)
    rows = result["rows"]
    skipped = result["skipped"]
    summary = summarize(rows, horizons)
    usable = int((summary.get("overlap") or {}).get("valid_days") or 0)
    by_type = (summarize_by_type(rows, horizons)
               if args.group_by == "instrument_type" else None)

    payload = build_payload(
        rows=rows, summary=summary, skipped=skipped, horizons=horizons,
        documents=len(docs), start=start, end=end, by_type=by_type,
    )

    if usable == 0:
        bits = "、".join(f"{SKIP_LABELS[key]} {skipped[key]}" for key in SKIP_KEYS)
        return _fail(
            f"{len(docs)} 份文档没有一份算出收益（{bits}）；"
            "检查 bar_store 的集合（生产应为 daily_bars_frozen）与日期窗口",
            1,
        )

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))
        return 0

    print(format_report(payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
