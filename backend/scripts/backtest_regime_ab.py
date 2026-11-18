"""大盘闸门开/关的四窗口 A/B：把一次性实验口径固化成可复跑脚本。

为什么需要它
------------
回测引擎的大盘闸门默认关闭（`config["market_regime"]` 缺省 False）：生产上防御
档会拦截或缩减买入，而默认回测一路满仓选股。拿默认读数和生产对账，会同时出现
两种偏差 —— 熊市窗口里「没有闸门」的策略多亏一截，读数偏悲观；牛市窗口里
「有闸门」的生产可能踏空一段，回测读数又偏乐观。偏差方向随窗口翻转，单看某一
窗口的绝对收益永远说不清是选股还是闸门造成的。

本脚本把 2026-11 那次一次性实验（生产机 `/app/data/r23_rw.py`）的口径固化下来：
固定四窗口 × 闸门 off/on，同一份代码清单、同一套资金/风控参数，逐条跑完整回测，
逐条落一条 JSON。两个模式的差就是闸门在该窗口的净效果，且每个窗口都能单独对照。

四窗口口径（照抄实验脚本，不要改）
----------------------------------
    y1a  2023-11-01 .. 2024-10-31
    y2   2024-11-01 .. 2025-10-31
    y3   2025-11-01 .. 2026-10-31
    ytd  2026-01-05 .. 2026-10-31

`on` 模式给 config 加 `"market_regime": True`；`off` 显式写 `False`，不依赖引擎
默认值（引擎以后改默认也不会改变本脚本的 A/B 语义）。闸门指标从
`metrics["market_regime"]` 读；旧引擎没有这个键时整份 `regime` 记 None，**不编
零、不崩** —— 「这个版本还没有闸门」与「闸门一次都没拦截」是两件事。
`regime_days` 是四桶 dict（进攻/中性/防御/未知，恒在且含 0），必须原样保留：
压成一个总数会丢掉「闸门在哪一档生效」这个最关键的读数。

只读
----
`prefetch_write=False` 显式落键（缺 K 线不联网补、不写库）；脚本只调用
`BacktestEngine(config).run()`，不碰 `backtest_results` 的保存路径，也不调用任何
save/insert/update。除 `--out` / `--log` 外不写文件。

断点可观察
----------
每跑完一条先追加到 `--out` 并 flush，再 flush 一行 JSON 到 stdout；生产机跑批
被杀时，已完成的行仍在文件里，`tail` 就能看到跑到哪一窗口。`--out` 是 **JSONL**
（一行一条记录），不是一个大 JSON 数组：数组写到一半被杀会留下坏文件，逐行追加
则任何时刻都是可读的部分结果。每次启动会重建 `--out` / `--log`，不做跨次续跑。

容错
----
单个窗口抛异常只把该条记成 `{"win", "mode", "error": str(e)[:300]}` 并继续下一条；
其余行照常产出。退出码仍是 0（这是跑批契约：读数全失败也完成了「跑一轮」这件事），
失败数在汇总里显式给出：`DONE n` 的 n 是本次尝试的格数（含失败行），减去
「失败 N」就是成功条数 —— 把 DONE 当批次完成哨兵，而不是成功计数。

退出码
------
0 正常跑完（含个别/全部窗口失败）；2 参数、代码清单或输出文件错误（stderr 一行）。

用法
----
    .venv\\Scripts\\python.exe -m backend.scripts.backtest_regime_ab ^
        --codes-file /app/data/codes3y.txt --out /app/data/regime_ab.json
    .venv\\Scripts\\python.exe -m backend.scripts.backtest_regime_ab ^
        --codes-file codes.txt --windows y1a,y2 --modes off,on --cash 200000
    tail -f /app/data/regime_ab.json
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from datetime import datetime

# 模块级 import 是刻意的：测试契约要求
# `patch("backend.scripts.backtest_regime_ab.BacktestEngine")` 能替换构造点。
# `backend.engine.backtest` 顶层只拉起 config/instrument_kind，不 import 行情库。
from backend.engine.backtest import BacktestEngine
from backend.scripts.backtest_pool import read_codes_file

DEFAULT_CODES_FILE = "/app/data/codes3y.txt"
DEFAULT_OUT = "/app/data/regime_ab.json"
DEFAULT_CASH = 100_000.0
DEFAULT_TOP_N = 3
DEFAULT_MAX_STOCKS = 5
DEFAULT_WINDOWS = "y1a,y2,y3,ytd"
DEFAULT_MODES = "off,on"

#: 固定窗口表（名字 → 起止日）。名字与日期都来自 `r23_rw.py`，改它等于改历史结论。
WINDOWS = (
    ("y1a", "2023-11-01", "2024-10-31"),
    ("y2", "2024-11-01", "2025-10-31"),
    ("y3", "2025-11-01", "2026-10-31"),
    ("ytd", "2026-01-05", "2026-10-31"),
)
WINDOW_RANGES = {name: (start, end) for name, start, end in WINDOWS}
WINDOW_NAMES = tuple(WINDOW_RANGES)

#: 模式名 → 是否开启大盘闸门。`on` 是唯一会写 `market_regime=True` 的模式。
MODES = ("off", "on")
MODE_FLAGS = {"off": False, "on": True}

#: 选股排序口径（顶层 config `selection_rank`，不是 risk_overrides）。
#: `score` = 默认按评分从高到低；`reverse` = 从低到高（用来判定「评分到底有没有
#: 排序信息」—— 若反着买和不反着买差不多，说明分数是噪声，继续调权重没有意义）；
#: `random` 与引擎同口径，缺 seed 时引擎会落回 score，脚本不替它编种子；
#: `rel20` = 按 20 日动量从高到低排，验证「横截面动量排序是否比技术分排序有
#: 信息」——买入线仍是 0.60，只换过线之后的排序。
SELECTION_RANKS = ("score", "reverse", "random", "rel20", "lowvol", "volblend")
DEFAULT_SELECTION_RANK = "score"

#: 成功记录固定的 15 个键；顺序即 JSON 行里的键序，方便跨窗口按列对齐。
#: `pool_bh` = 同一窗口、同一标的池的等权买入持有收益（%）：策略赚 10% 而池子
#: 自己涨 40% 时，这个数就是「策略到底有没有跑赢自己的篮子」的唯一直接证据。
#: `bars_missing` = 本次预取没覆盖到的标的数（`metrics.prefetch.missing_count`，
#: 没跑预取或不含该键时记 None）。**这是判断一格读数是否被数据缺口污染的唯一
#: 线索**：没覆盖的标的会被下游当「K线不足」跳过，候选池静默缩水。
RECORD_KEYS = (
    "win", "mode", "sec", "ret", "bench", "excess", "dd", "sharpe",
    "trades", "skip_data", "exits", "regime", "snapshot", "pool_bh",
    "bars_missing",
)

#: 引擎 `regime_days` 的四个桶，顺序与 `backend.engine.backtest._REGIME_BUCKETS`
#: 一致。「未知」是真实档位（指数数据不足），不是「没算」；取档失败只进
#: `regime_errors`，不落桶。
REGIME_BUCKETS = ("进攻", "中性", "防御", "未知")

#: 错误文本截断长度：太长会把 JSON 行撑爆，300 足够看出异常类型和首行信息。
ERROR_LIMIT = 300

#: 汇总表里错误列的可见宽度（完整错误仍在 JSON 行里）。
SUMMARY_ERROR_LIMIT = 60

TASK_PREFIX = "regime"

#: 判断「返回值本身就是 metrics」的探针键：只在 `result` 没有 `metrics` 子对象时用。
_METRIC_PROBE_KEYS = ("total_return", "total_trades", "sharpe", "max_drawdown",
                      "max_dd")

#: 汇总表的固定列；`atk/neu/def/unk` 是引擎 regime_days 的四个桶，
#: `blocked/scaled/rerr` 是闸门计数，`error` 只在失败行有值。`bh` = 同一标的池
#: 的等权买入持有收益（策略自己的篮子），`bench` 仍是沪深 300。
SUMMARY_HEADERS = ("win", "mode", "sec", "ret", "bench", "excess", "bh", "dd",
                   "sharpe", "trades", "skip", "atk", "neu", "def", "unk",
                   "blocked", "scaled", "rerr", "error")
SUMMARY_RIGHT_ALIGNED = (False, False) + (True,) * 16 + (False,)


class RegimeAbError(Exception):
    """用法错误（未知窗口/模式、参数越界）或不可用的引擎返回值。"""


# ── 小工具 ──────────────────────────────────────────────────────────────────

def _text(value) -> str:
    """转字符串并去空白；None 变空串（不写 "None"）。"""
    return "" if value is None else str(value).strip()


def _items(values) -> list:
    """把「逗号串 / 可迭代」统一成列表；None 变空列表。"""
    if values is None:
        return []
    if isinstance(values, str):
        return values.split(",")
    return list(values)


def _as_float(value):
    """转 float；None / bool / 不可转 / NaN / inf 一律 None。

    NaN/inf 会让 `json.dumps` 写出非标准 JSON（`NaN` / `Infinity`），下游严格
    解析器直接失败；A/B 的七个读数字段都不该出现无穷，按缺失处理最安全。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _as_int(value):
    """转 int，兼容 "4" / 4.0；None / bool / 脏值返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


def _as_bool(value):
    """只认真正的 bool：`1` / "true" 这类脏值返回 None（不替引擎猜语义）。"""
    return value if isinstance(value, bool) else None


def _metric(metrics: dict, *names):
    """按顺序取第一个存在且非 None 的指标；都没有返回 None。"""
    for name in names:
        if name in metrics and metrics[name] is not None:
            return metrics[name]
    return None


# ── 纯函数：参数 / 配置 ─────────────────────────────────────────────────────

def parse_windows(values) -> list[str]:
    """解析 `--windows`：逗号串或可迭代对象，返回去重后的 canonical 名字。

    未知名字抛 `RegimeAbError`，报错里同时给出原值和可选窗口 —— 手滑敲
    `--windows y4` 时，人需要看到的是「y4 不存在、可选 y1a/y2/y3/ytd」，
    而不是若干条全空记录。
    """
    names: list[str] = []
    for raw in _items(values):
        text = _text(raw).lower()
        if not text:
            continue
        if text not in WINDOW_RANGES:
            raise RegimeAbError(
                f"未知窗口 {text!r}（可选：{'/'.join(WINDOW_NAMES)}）")
        if text not in names:
            names.append(text)
    if not names:
        raise RegimeAbError(
            f"--windows 不能为空（可选：{'/'.join(WINDOW_NAMES)}）")
    return names


def parse_modes(values) -> list[str]:
    """解析 `--modes`：只认 off/on，去重保序；未知模式抛 `RegimeAbError`。"""
    modes: list[str] = []
    for raw in _items(values):
        text = _text(raw).lower()
        if not text:
            continue
        if text not in MODE_FLAGS:
            raise RegimeAbError(
                f"未知模式 {text!r}（可选：{'/'.join(MODES)}）")
        if text not in modes:
            modes.append(text)
    if not modes:
        raise RegimeAbError(f"--modes 不能为空（可选：{'/'.join(MODES)}）")
    return modes


def parse_risk_overrides(values) -> dict:
    """解析可重复的 `--risk-override KEY=VALUE`，返回要并进 risk_overrides 的字典。

    值按字面量解析：`true/false` → bool，能转 int 就 int，否则 float，再不行原样
    字符串。键必须非空、必须带 `=`；重复键以后写的为准（命令行顺序即覆盖顺序）。
    这里不做**白名单**校验 —— 引擎自己会对未知键发告警（`_KNOWN_RISK_OVERRIDES`），
    实验脚本不该抢着拒绝新开关，否则每加一个风控键都要改两处。
    """
    extra: dict = {}
    for raw in values or ():
        text = _text(raw)
        if not text or "=" not in text:
            raise RegimeAbError(f"--risk-override 需要 KEY=VALUE：{raw!r}")
        key, _, raw_value = text.partition("=")
        key = key.strip()
        if not key:
            raise RegimeAbError(f"--risk-override 的键不能为空：{raw!r}")
        value = raw_value.strip()
        lowered = value.lower()
        if lowered in ("true", "false"):
            extra[key] = lowered == "true"
            continue
        try:
            extra[key] = int(value)
            continue
        except ValueError:
            pass
        try:
            extra[key] = float(value)
            continue
        except ValueError:
            pass
        extra[key] = value
    return extra


#: 属于 **顶层 config** 而不是 `risk_overrides` 的键。`--risk-override
#: market_regime=true` 是个昂贵的静默空转：引擎根本不读 risk_overrides 里的这个
#: 键，整批回测照旧跑，读数与不加该开关逐位相同 —— 2026-11-06 第 26 轮真踩过
#: （16 格跑完才发现是 cap-only 的重跑）。所以在拼配置时直接拒绝，并指路替代写法。
_CONFIG_LEVEL_KEYS = {
    "market_regime": "--modes on",
    "prefetch_write": "（实验固定 False）",
    "universe": "（用 --codes-file）",
    "start_date": "（用 --windows）",
    "end_date": "（用 --windows）",
    "initial_cash": "--cash",
    "top_n": "--top-n",
    "selection_rank": "--selection-rank",
    "selection_random_seed": "--selection-seed",
    "selection_prefilter_top": "--selection-prefilter-top",
    "regime_position_scale": "--regime-position-scale",
}


def build_config(codes, win: str, mode: str, cash: float = DEFAULT_CASH,
                 top_n: int = DEFAULT_TOP_N,
                 max_stocks: int = DEFAULT_MAX_STOCKS,
                 extra_risk: dict | None = None,
                 selection_rank: str = DEFAULT_SELECTION_RANK,
                 selection_seed: int | None = None,
                 selection_prefilter_top: int | None = None,
                 regime_position_scale: bool | None = None) -> dict:
    """拼一条回测配置（纯函数，单测直接调）。

    字段顺序照抄实验脚本：`start_date` / `end_date` / `initial_cash` / `top_n` /
    `universe` / `risk_overrides` / `prefetch_write`，最后追加 `market_regime`。

    `prefetch_write` 显式写 False：只读实验不能因为引擎默认值变化而开始补库。
    `market_regime` 两个模式都写（off=False / on=True）：对照实验的配置必须
    自证，而不是靠「键缺失 = 关闭」这种隐式约定。
    `selection_rank` 同样显式落键（默认 "score"）：它是顶层配置，写进
    risk_overrides 引擎不读 —— 正是 `_CONFIG_LEVEL_KEYS` 要挡的那类静默空转。
    `selection_seed` 只在给了非 None 时落键：引擎把「random 但没有合法 seed」
    落回 score，这个退化必须由引擎自己记录（requested 字段），脚本不能替它编
    一个种子 —— 否则「随机」会变成一条固定的伪随机曲线，看着像对照其实不是。
    `selection_prefilter_top` 同样只在给了非 None 时落键：None = 引擎缺省不过滤，
    历史批次的配置形状不变；给了（含 `0`）就落键，`0` 是合法值（显式「不过滤」，
    由引擎解释），负数是参数错误（与 CLI 的 rc 2 同一个判据）。
    """
    key = _text(mode).lower()
    if key not in MODE_FLAGS:
        raise RegimeAbError(f"未知模式 {mode!r}（可选：{'/'.join(MODES)}）")
    rank = _text(selection_rank).strip().lower() or DEFAULT_SELECTION_RANK
    if rank not in SELECTION_RANKS:
        raise RegimeAbError(
            f"未知排序口径 {selection_rank!r}（可选：{'/'.join(SELECTION_RANKS)}）")
    seed: int | None = None
    if selection_seed is not None:
        if (not isinstance(selection_seed, int) or isinstance(selection_seed, bool)
                or selection_seed < 0):
            raise RegimeAbError(
                f"selection_seed 必须是非负整数，收到 {selection_seed!r}")
        seed = int(selection_seed)
    prefilter: int | None = None
    if selection_prefilter_top is not None:
        if (not isinstance(selection_prefilter_top, int)
                or isinstance(selection_prefilter_top, bool)
                or selection_prefilter_top < 0):
            raise RegimeAbError(
                "selection_prefilter_top 必须是非负整数，收到 "
                f"{selection_prefilter_top!r}")
        prefilter = int(selection_prefilter_top)
    name = _text(win).lower()
    if name not in WINDOW_RANGES:
        raise RegimeAbError(
            f"未知窗口 {win!r}（可选：{'/'.join(WINDOW_NAMES)}）")
    start, end = WINDOW_RANGES[name]
    risk_overrides = {"max_stocks": int(max_stocks)}
    # 额外的风控开关（如 intraday_stops / max_sector_etf）并进来；`max_stocks`
    # 若在 extra 里重复出现，以命令行 --risk-override 为准（显式覆盖优先）。
    for key_name, value in (extra_risk or {}).items():
        name = str(key_name)
        if name in _CONFIG_LEVEL_KEYS:
            raise RegimeAbError(
                f"--risk-override 不接受顶层配置键 {name!r}（应改用 "
                f"{_CONFIG_LEVEL_KEYS[name]}）；放进 risk_overrides 引擎不会读，"
                "整批回测会静默跑成不含该开关的对照")
        risk_overrides[name] = value
    config = {
        "start_date": start,
        "end_date": end,
        "initial_cash": float(cash),
        "top_n": int(top_n),
        "universe": [str(code) for code in (codes or ())],
        "risk_overrides": risk_overrides,
        "prefetch_write": False,
        "market_regime": bool(MODE_FLAGS[key]),
        "selection_rank": rank,
    }
    if seed is not None:
        config["selection_random_seed"] = seed
    # 预筛名额：只在显式给值时落键（含 0），缺省不出现该键，历史键序不变。
    if prefilter is not None:
        config["selection_prefilter_top"] = prefilter
    # `regime_position_scale`：闸门开着时「仓位打不打折」。只在显式给了布尔值
    # 时落键 —— None 表示沿用引擎默认（True），历史批次的配置形状不变。
    if regime_position_scale is not None:
        config["regime_position_scale"] = bool(regime_position_scale)
    return config


# ── 纯函数：引擎返回值 → 固定字段记录 ───────────────────────────────────────

def normalize_regime(value):
    """把 `metrics["market_regime"]` 归一到固定五键；不是 dict 就整份 None。

    `regime_days` 在引擎里是**四桶 dict**（进攻/中性/防御/未知，恒在且含 0），
    必须原样保留，不能当整数转 —— 压成一个总数会丢掉「闸门在哪一档生效」这个
    最关键的读数。这里逐桶 `_as_int` 浅归一；老口径若给标量也照抄（JSON 保留
    数值，汇总表四桶显示 `-`，不硬塞进某一桶）。其余计数缺失记 None，而不是
    伪造 0（「没开启」≠「0 次拦截」）。`enabled` 只认 bool，避免 "false"
    字符串被 `bool()` 当成 True。
    """
    if not isinstance(value, dict):
        return None
    days = value.get("regime_days")
    if isinstance(days, dict):
        days = {str(name): _as_int(count) for name, count in days.items()}
    elif days is not None:
        days = _as_int(days)
    return {
        "enabled": _as_bool(value.get("enabled")),
        "regime_days": days,
        "blocked_buys": _as_int(value.get("blocked_buys")),
        "scaled_buys": _as_int(value.get("scaled_buys")),
        "regime_errors": _as_int(value.get("regime_errors")),
    }


def normalize_snapshot(value):
    """抄 `data_snapshot` 的 max_updated_at/docs/mixed；缺失 → None。

    `max_updated_at` 统一转文本：Mongo 里可能是 datetime，直接进 JSON 会炸；
    转成字符串后既保留版本信息，又保证产物是标准 JSON。
    """
    if not isinstance(value, dict):
        return None
    stamp = value.get("max_updated_at")
    if stamp is not None and not isinstance(stamp, str):
        stamp = str(stamp)
    return {
        "max_updated_at": stamp,
        "docs": _as_int(value.get("docs")),
        "mixed": _as_bool(value.get("mixed")),
    }


def _prefetch_missing(metrics: dict):
    """`metrics.prefetch.missing_count`：没跑预取/老口径没有这个键时回 None。

    单独抽成函数是为了让 `build_record` 保持「一个键一行」的可读性，也方便
    测试直接钉这条回落规则（None 不是 0 —— 「不知道」和「缺口为零」必须分开）。
    """
    prefetch = metrics.get("prefetch")
    if not isinstance(prefetch, dict):
        return None
    return prefetch.get("missing_count")


def normalize_exits(value):
    """`exit_reasons` 浅拷贝并把计数归一成 int；不是 dict 返回 None。"""
    if not isinstance(value, dict):
        return None
    return {str(reason): _as_int(count) for reason, count in value.items()}


def pool_buy_hold(codes, start: str, end: str) -> float | None:
    """同一标的池的等权买入持有收益（%）：首日收盘买、末日收盘卖，逐只等权。

    为什么需要它：现有 `bench` 是沪深 300，但池子 70% 是 ETF/行业 ETF，拿沪深 300
    比会把「beta 不同」读成「alpha 不同」。第 28 轮实测显示策略在 277/398 股/232 ETF
    三个池子上都跑输自己的篮子 —— 这个对照必须写进每一行记录，否则「均值改善 3pp」
    永远无法判断是不是只是押对了资产类别。

    取不到数据（无 K 线/库不可用）返回 None，绝不让整批回测失败。
    """
    try:
        from backend.engine import bar_store  # 惰性：本地跑测试时不需要行情库
    except Exception:  # noqa: BLE001
        return None
    returns = []
    for code in codes or ():
        try:
            bars = bar_store.load_bars(code, start=start, end=end)
        except Exception:  # noqa: BLE001 - 单只取数失败不该毁掉整个基准
            continue
        if bars is None:
            continue
        if hasattr(bars, "to_dict"):
            rows = bars.to_dict("records")
        else:
            rows = list(bars)
        closes = []
        for row in rows:
            try:
                closes.append(float(row["close"]))
            except (KeyError, TypeError, ValueError):
                continue
        if len(closes) < 2 or closes[0] <= 0:
            continue
        returns.append(closes[-1] / closes[0] - 1.0)
    if not returns:
        return None
    return round(sum(returns) / len(returns) * 100.0, 2)


def pool_buy_hold_detail(codes, start: str, end: str) -> dict | None:
    """池子等权买入持有的「收益 + 最大回撤」，用来做风险调整后的对照。

    为什么要有回撤：`pool_buy_hold` 只给裸收益，于是「策略 1.81% vs 篮子 3.18%」这种
    读数无法判断谁更值得持有 —— 篮子可能是用双倍回撤换来的。这里按同一批 K 线构造
    一条**等权、每日再平衡**的净值曲线（每只先归一到自己的首日收盘，缺数据的标的当天
    不参与、权重自然重新分配），再取首末收益与峰谷回撤。

    只认 `close`，日期列缺失时退回行序（测试里的假数据只有收盘价）。
    取不到任何可用标的返回 None；单只失败只跳过。
    """
    try:
        from backend.engine import bar_store  # 惰性：本地跑测试时不需要行情库
    except Exception:  # noqa: BLE001
        return None
    series = []
    for code in codes or ():
        try:
            bars = bar_store.load_bars(code, start=start, end=end)
        except Exception:  # noqa: BLE001 - 单只取数失败不该毁掉整个基准
            continue
        if bars is None:
            continue
        if hasattr(bars, "to_dict"):
            rows = bars.to_dict("records")
        else:
            rows = list(bars)
        points = []
        for index, row in enumerate(rows):
            try:
                close = float(row["close"])
            except (KeyError, TypeError, ValueError):
                continue
            if close <= 0:
                continue
            key = row.get("date")
            points.append((str(key) if key is not None else index, close))
        if len(points) < 2:
            continue
        base = points[0][1]
        series.append([(key, close / base) for key, close in points])
    if not series:
        return None

    # 时间轴取并集；每只按「最近一次已知值」补齐（前向填充），再逐日等权平均。
    keys = sorted({key for points in series for key, _ in points},
                  key=lambda value: (isinstance(value, str), value))
    latest = [None] * len(series)
    cursors = [0] * len(series)
    curve = []
    for key in keys:
        for index, points in enumerate(series):
            while cursors[index] < len(points) and points[cursors[index]][0] <= key:
                latest[index] = points[cursors[index]][1]
                cursors[index] += 1
        available = [value for value in latest if value is not None]
        if available:
            curve.append(sum(available) / len(available))
    if len(curve) < 2 or curve[0] <= 0:
        return None

    peak = curve[0]
    max_dd = 0.0
    for value in curve:
        peak = max(peak, value)
        if peak > 0:
            max_dd = max(max_dd, (peak - value) / peak)
    return {
        "ret": round((curve[-1] / curve[0] - 1.0) * 100.0, 2),
        "dd": round(max_dd * 100.0, 2),
    }


def pool_buy_hold(codes, start: str, end: str) -> float | None:
    """同一标的池的等权买入持有收益（%）；回撤口径见 `pool_buy_hold_detail`。

    保留这个薄封装是为了让既有调用/测试不用改：内部改走 detail 的口径。
    """
    detail = pool_buy_hold_detail(codes, start, end)
    return None if detail is None else detail["ret"]


def build_record(win: str, mode: str, result, seconds: float,
                 pool_bh: float | None = None) -> dict:
    """把一次 `run()` 的返回值折成固定 13 键记录；契约不符抛 `RegimeAbError`。

    - `status` 显式非 "done" → 错误（带引擎给的 error 文案）；缺失 `status`
      按成功处理，兼容只回 `{"metrics": ...}` 的替身/旧口径；
    - `metrics` 优先取子对象；没有子对象但顶层就是指标表时按指标表读（实验脚本
      里 `m = res["metrics"]` 是主口径，这里只是不让替身把它写成一条全空行）；
    - `dd` 先读实验脚本里的 `max_dd`，再回落引擎实际字段 `max_drawdown`；
    - `regime` / `snapshot` 缺失都记 None，绝不因为新键没上线而崩。
    """
    if not isinstance(result, dict):
        raise RegimeAbError(
            f"回测引擎返回了 {type(result).__name__}，不是 dict")
    status = result.get("status")
    if status is not None and status != "done":
        detail = _text(result.get("error")) or "（引擎未给出错误信息）"
        raise RegimeAbError(f"回测未完成（status={status!r}）：{detail}")

    metrics = result.get("metrics")
    if not isinstance(metrics, dict):
        if any(key in result for key in _METRIC_PROBE_KEYS):
            metrics = result
        else:
            raise RegimeAbError("回测返回值缺少 metrics 对象")

    return {
        "win": win,
        "mode": mode,
        "sec": round(float(seconds), 2),
        "ret": _as_float(_metric(metrics, "total_return")),
        "bench": _as_float(_metric(metrics, "benchmark_return")),
        "excess": _as_float(_metric(metrics, "excess_return")),
        "dd": _as_float(_metric(metrics, "max_dd", "max_drawdown")),
        "sharpe": _as_float(_metric(metrics, "sharpe")),
        "trades": _as_int(_metric(metrics, "total_trades")),
        "skip_data": _as_int(_metric(metrics, "skipped_no_data")),
        "exits": normalize_exits(_metric(metrics, "exit_reasons")),
        "regime": normalize_regime(_metric(metrics, "market_regime")),
        "snapshot": normalize_snapshot(_metric(metrics, "data_snapshot")),
        "pool_bh": _as_float(pool_bh),
        # 预取缺口：新引擎才有的 metrics.prefetch；老口径/替身缺这个键就记 None，
        # 不因此把整行判失败。
        "bars_missing": _as_int(_prefetch_missing(metrics)),
    }


def error_record(win: str, mode: str, exc) -> dict:
    """失败行只有三个键（契约要求），错误文本截到 `ERROR_LIMIT`。"""
    return {"win": win, "mode": mode, "error": str(exc)[:ERROR_LIMIT]}


# ── 纯函数：汇总表 ──────────────────────────────────────────────────────────

def _fmt_sec(value) -> str:
    number = _as_float(value)
    return "-" if number is None else f"{number:.2f}s"


def _fmt_pct(value) -> str:
    """带符号百分数：`+19.76%` / `-3.20%`；缺值写 `-`。"""
    number = _as_float(value)
    return "-" if number is None else f"{number:+.2f}%"


def _fmt_sharpe(value) -> str:
    number = _as_float(value)
    return "-" if number is None else f"{number:.3f}"


def _fmt_count(value) -> str:
    number = _as_int(value)
    return "-" if number is None else str(number)


def _one_line(value, limit: int = SUMMARY_ERROR_LIMIT) -> str:
    """把可能带换行的错误文本压成单行并截断，避免把汇总表撕成多行。"""
    text = " ".join(_text(value).split())
    if len(text) <= limit:
        return text
    return text[:limit - 1] + "…"


def _summary_row(record: dict) -> tuple[str, ...]:
    """一条记录 → 汇总表的一行（所有单元格已是字符串）。

    `regime` 缺失（off 模式、或引擎未带该键）时，三个计数与四个桶都显示 `-`；
    桶计数只有 `regime_days` 是 dict 时才拆开，标量老口径不硬塞进某一桶。
    """
    regime = record.get("regime")
    counts = regime if isinstance(regime, dict) else {}
    days = counts.get("regime_days")
    if isinstance(days, dict):
        buckets = tuple(_fmt_count(days.get(name)) for name in REGIME_BUCKETS)
    else:
        buckets = ("-",) * len(REGIME_BUCKETS)
    return (
        _text(record.get("win")) or "-",
        _text(record.get("mode")) or "-",
        _fmt_sec(record.get("sec")),
        _fmt_pct(record.get("ret")),
        _fmt_pct(record.get("bench")),
        _fmt_pct(record.get("excess")),
        _fmt_pct(record.get("pool_bh")),
        _fmt_pct(record.get("dd")),
        _fmt_sharpe(record.get("sharpe")),
        _fmt_count(record.get("trades")),
        _fmt_count(record.get("skip_data")),
        *buckets,
        _fmt_count(counts.get("blocked_buys")),
        _fmt_count(counts.get("scaled_buys")),
        _fmt_count(counts.get("regime_errors")),
        _one_line(record.get("error")) if "error" in record else "",
    )


def _summary_line(cells, widths, right_aligned) -> str:
    padded = [
        cell.rjust(width) if right else cell.ljust(width)
        for cell, width, right in zip(cells, widths, right_aligned)
    ]
    return "  ".join(padded).rstrip()


def format_summary(records) -> str:
    """渲染逐窗口 × 模式的汇总表，末行 `DONE n`（n = 本次尝试的格数）。

    失败行的 sec/收益列写 `-`、`error` 列写截断后的异常；失败明细另起一行，
    显式给出「失败 N」。`DONE` 是批次完成哨兵：n 恒等于窗口数 × 模式数，含
    失败行；成功条数 = `DONE` 减「失败 N」，两个数一起读不会把「跑完」误当
    「全成功」。
    """
    items = [record for record in (records or ()) if isinstance(record, dict)]
    rows = [_summary_row(record) for record in items]
    widths = [
        max([len(header)] + [len(row[index]) for row in rows])
        for index, header in enumerate(SUMMARY_HEADERS)
    ]
    lines = [
        _summary_line(SUMMARY_HEADERS, widths, SUMMARY_RIGHT_ALIGNED),
        "  ".join("-" * width for width in widths),
    ]
    lines.extend(_summary_line(row, widths, SUMMARY_RIGHT_ALIGNED) for row in rows)

    failures = [record for record in items if "error" in record]
    if failures:
        details = " | ".join(
            f"{_text(record.get('win'))}/{_text(record.get('mode'))}："
            f"{_one_line(record.get('error'), 80)}"
            for record in failures
        )
        lines.append(f"失败 {len(failures)}：{details}")
    lines.append(f"DONE {len(items)}")
    return "\n".join(lines)


# ── 文件与 CLI ──────────────────────────────────────────────────────────────

def _default_log_path(out_path: str) -> str:
    """`--log` 默认与 `--out` 同目录同名、扩展名换 `.log`。"""
    root, _extension = os.path.splitext(out_path)
    return root + ".log"


def _same_path(left: str, right: str) -> bool:
    """两个路径是否指向同一文件（Windows 下大小写不敏感）。"""
    return os.path.normcase(os.path.abspath(left)) == os.path.normcase(
        os.path.abspath(right))


def _ensure_parent(path: str) -> None:
    """建父目录；失败抛 OSError（由 main 转成退出码 2）。"""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)


def _write_log(handle, message: str) -> None:
    """带秒级时间戳追加一行日志并立刻 flush（跑批被杀也能看到最后进度）。"""
    stamp = datetime.now().isoformat(timespec="seconds")
    handle.write(f"{stamp} {message}\n")
    handle.flush()


def _load_codes(path: str) -> list[str]:
    """读代码清单；读不了/编码坏了抛 `RegimeAbError`（文案带路径，便于核对挂载）。"""
    try:
        return read_codes_file(path)
    except (OSError, UnicodeError) as exc:
        raise RegimeAbError(f"读不了 --codes-file {path}：{exc}") from exc


def _validate_numbers(args) -> str | None:
    """数值参数校验；返回错误文本，None 表示通过。"""
    if not (math.isfinite(args.cash) and args.cash > 0):
        return f"--cash 必须是 > 0 的有限数，收到 {args.cash!r}"
    if args.top_n < 1:
        return f"--top-n 必须 ≥ 1，收到 {args.top_n}"
    if args.max_stocks < 1:
        return f"--max-stocks 必须 ≥ 1，收到 {args.max_stocks}"
    return None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.backtest_regime_ab",
        description="大盘闸门开/关的四窗口 A/B：固定 y1a/y2/y3/ytd 窗口，"
                    "逐窗口逐模式跑回测，逐条落 JSONL。",
        epilog=("示例：python -m backend.scripts.backtest_regime_ab "
                "--codes-file /app/data/codes3y.txt "
                "--out /app/data/regime_ab.json"),
    )
    parser.add_argument("--codes-file", dest="codes_file",
                        default=DEFAULT_CODES_FILE, metavar="PATH",
                        help=("代码清单：每行一个 6 位代码，跳过空行与 # 注释"
                              f"（默认 {DEFAULT_CODES_FILE}）"))
    parser.add_argument("--windows", default=DEFAULT_WINDOWS, metavar="NAMES",
                        help=("逗号分隔的窗口名，可选 "
                              f"{'/'.join(WINDOW_NAMES)}（默认 {DEFAULT_WINDOWS}）"))
    parser.add_argument("--cash", type=float, default=DEFAULT_CASH, metavar="N",
                        help=f"初始资金（默认 {DEFAULT_CASH:.0f}）")
    parser.add_argument("--top-n", dest="top_n", type=int, default=DEFAULT_TOP_N,
                        metavar="N",
                        help=f"每日最多持仓只数，传给引擎 top_n（默认 {DEFAULT_TOP_N}）")
    parser.add_argument("--max-stocks", dest="max_stocks", type=int,
                        default=DEFAULT_MAX_STOCKS, metavar="N",
                        help=("风控上限，传给 risk_overrides.max_stocks"
                              f"（默认 {DEFAULT_MAX_STOCKS}）"))
    parser.add_argument("--risk-override", dest="risk_overrides",
                        action="append", default=[], metavar="KEY=VALUE",
                        help=("附加风控覆盖，可重复；如 --risk-override "
                              "intraday_stops=true。值按字面量解析（true/false/"
                              "int/float），并进每个模式的 risk_overrides"))
    parser.add_argument("--modes", default=DEFAULT_MODES, metavar="NAMES",
                        help=("逗号分隔：off=关闭大盘闸门，on=开启"
                              f"（config.market_regime=True；默认 {DEFAULT_MODES}）"))
    parser.add_argument("--selection-rank", dest="selection_rank",
                        default=DEFAULT_SELECTION_RANK, metavar="MODE",
                        help=("选股排序口径，写顶层 config.selection_rank："
                              f"{'/'.join(SELECTION_RANKS)}"
                              f"（默认 {DEFAULT_SELECTION_RANK}）。reverse 用来验证"
                              "「评分有没有排序信息」"))
    parser.add_argument("--selection-seed", dest="selection_seed", type=int,
                        default=None, metavar="N",
                        help=("随机排序的种子（只有 --selection-rank random 用得上）。"
                              "不给时引擎会落回 score 并在 requested 里记 random"))
    parser.add_argument("--selection-prefilter-top",
                        dest="selection_prefilter_top", type=int,
                        default=None, metavar="N",
                        help=("先按综合分取前 N 名，再在 N 名内按 "
                              "--selection-rank 排序；缺省不过滤（0 也等于不过滤，"
                              "负数按参数错误处理）"))
    parser.add_argument("--out", default=DEFAULT_OUT, metavar="PATH",
                        help=("逐条 JSON 落盘路径（JSONL，一行一条；默认 "
                              f"{DEFAULT_OUT}）"))
    parser.add_argument("--log", default=None, metavar="PATH",
                        help="运行日志路径，默认与 --out 同目录同名 .log")
    return parser


def _fail(message: str) -> int:
    """致命错误：stderr 一行「错误：...」+ 退出码 2（不抛栈）。"""
    print(f"错误：{message}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse 已经打过 usage/错误：--help 是 0，缺值/类型错是 2。
        # 转成返回值，main(argv) 的契约始终是「返回 int」。
        return 0 if not exc.code else 2

    # 先校验窗口/模式，再读代码文件：`--windows bogus` 的报错必须指向窗口名，
    # 而不是被「默认代码清单不存在」抢先变成另一条错误。
    try:
        windows = parse_windows(args.windows)
        modes = parse_modes(args.modes)
        extra_risk = parse_risk_overrides(args.risk_overrides)
    except RegimeAbError as exc:
        return _fail(str(exc))

    problem = _validate_numbers(args)
    if problem is not None:
        return _fail(problem)
    if _text(args.selection_rank).strip().lower() not in SELECTION_RANKS:
        return _fail(f"--selection-rank 只认 {'/'.join(SELECTION_RANKS)}，"
                     f"收到 {args.selection_rank!r}")
    if args.selection_seed is not None and args.selection_seed < 0:
        return _fail(f"--selection-seed 必须 ≥ 0，收到 {args.selection_seed}")
    # 预筛名额：None = 不落键、日志不出现这一项；0 合法（= 显式不过滤）。
    prefilter_top = args.selection_prefilter_top
    if prefilter_top is not None and prefilter_top < 0:
        return _fail(
            f"--selection-prefilter-top 必须 ≥ 0，收到 {prefilter_top}")
    prefilter_log = (f"selection_prefilter_top={prefilter_top} "
                     if prefilter_top is not None else "")

    out_path = _text(args.out)
    if not out_path:
        return _fail("--out 不能为空")
    log_path = _text(args.log) or _default_log_path(out_path)
    if _same_path(out_path, log_path):
        return _fail(f"--out 与 --log 不能是同一个文件：{out_path}")

    # 代码清单是输入。显式挡住「--out/--log 指到代码清单」这种手滑：
    # 本脚本会以 "w" 打开产物，真撞上就会先读完再把它清空。
    codes_path = _text(args.codes_file)
    if not codes_path:
        return _fail("--codes-file 不能为空")
    if _same_path(out_path, codes_path):
        return _fail(f"--out 不能与 --codes-file 是同一个文件：{out_path}")
    if _same_path(log_path, codes_path):
        return _fail(f"--log 不能与 --codes-file 是同一个文件：{log_path}")

    try:
        codes = _load_codes(codes_path)
    except RegimeAbError as exc:
        return _fail(str(exc))
    if not codes:
        return _fail(f"--codes-file {codes_path} 里没有可用代码")

    try:
        _ensure_parent(out_path)
        _ensure_parent(log_path)
        out_fh = open(out_path, "w", encoding="utf-8", newline="\n")
        try:
            log_fh = open(log_path, "w", encoding="utf-8", newline="\n")
        except OSError:
            out_fh.close()
            raise
    except OSError as exc:
        return _fail(f"打不开输出文件（--out {out_path} / --log {log_path}）：{exc}")

    records: list[dict] = []
    with out_fh, log_fh:
        try:
            _write_log(
                log_fh,
                f"开始 windows={','.join(windows)} modes={','.join(modes)} "
                f"codes={len(codes)} cash={args.cash:g} top_n={args.top_n} "
                f"max_stocks={args.max_stocks} "
                f"selection_rank={args.selection_rank} "
                f"selection_seed={args.selection_seed} "
                f"{prefilter_log}"
                f"risk_extra={json.dumps(extra_risk, ensure_ascii=False, default=str)} "
                f"out={out_path}")
            for win in windows:
                # 每个窗口只在开跑前算一次池子基准（同一批的所有模式共用）：
                # 它与引擎无关，只依赖 codes 与窗口边界。
                bh_start, bh_end = WINDOW_RANGES[win]
                window_bh = pool_buy_hold(codes, bh_start, bh_end)
                _write_log(log_fh, f"[{win}] pool_bh={window_bh}")
                for mode in modes:
                    config = build_config(
                        codes, win, mode, cash=args.cash, top_n=args.top_n,
                        max_stocks=args.max_stocks, extra_risk=extra_risk,
                        selection_rank=args.selection_rank,
                        selection_seed=args.selection_seed,
                        selection_prefilter_top=prefilter_top)
                    task_id = f"{TASK_PREFIX}-{win}-{mode}"
                    started = time.perf_counter()
                    try:
                        result = BacktestEngine(config).run(task_id)
                        record = build_record(
                            win, mode, result, time.perf_counter() - started,
                            pool_bh=window_bh)
                    except Exception as exc:        # noqa: BLE001 - 单格失败不中断整批
                        record = error_record(win, mode, exc)

                    records.append(record)
                    line = json.dumps(record, ensure_ascii=False, default=str)
                    # 先落盘再 stdout：stdout 管道断了（tail 被杀）也不丢这一条，
                    # 被杀后从 --out 里仍能接着数。两边都立刻 flush。
                    out_fh.write(line + "\n")
                    out_fh.flush()
                    print(line, flush=True)
                    _write_log(log_fh, f"[{win}/{mode}] {line}")

            summary = format_summary(records)
            print(summary, flush=True)
            for line in summary.splitlines():
                _write_log(log_fh, line)
            failures = sum(1 for record in records if "error" in record)
            _write_log(
                log_fh,
                f"结束：成功 {len(records) - failures} 失败 {failures}")
        except OSError as exc:
            return _fail(f"写输出文件失败（{out_path} / {log_path}）：{exc}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
