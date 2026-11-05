"""排名实验尺子：同一池子、同一窗口，只换排序口径与随机种子。

为什么要这把尺子
----------------
引擎新增了 `selection_rank`（score / reverse / random）与 `selection_random_seed`。
单跑一次回测说明不了「排序有没有信息量」：score 比 reverse 多赚 3 个点，可能只是
行情配合；random 换个种子收益就翻倍，也可能只是巧合。这把尺子把
「池子 × 排序模式 × 种子」铺成网格，每格跑一遍完整回测，再用同一套口径汇总，
把「哪种排序真有信息量」变成一组可比较的数字，而不是一次回测的叙事。

读数口径
--------
* 统计只取 `total_return`（百分数，引擎已乘 100）。
* `beat_baseline` 数的是「同池里跑赢 baseline 的格数」。baseline 固定为同池
  `mode="score"` 且 `seed=None` 的那格 —— score 不掷骰子，跑一次就够，
  所以它同时是 reverse / random 的对照，也顺带对齐 `--seeds` 的随机性。
  score 行自己的 beat_baseline 因此多半是 0/1，这是刻意留的对照，不是 bug。
* 每格 `n`：random 行等于种子数；score / reverse 行恒为 1 —— 种子对它们无效，
  `build_cells()` 不会为它们铺种子（铺了也只是同一格重复跑）。
* 某格抛异常不算整轮失败：记 `error`、继续下一格，最后退出码 1，并把 `error`
  写进 `--json`。一次跑到底还能保住已完成的部分，长任务里这比「第一格挂了就
  全丢」有用得多。

配额维度（可选）
----------------
`--max-etf-picks 0,1,2` 在「池 × 排序 × 种子」上再叠一层「每日 ETF 持仓上限」，
用来单独回答「仓位是不是挤在 ETF 上」：`cap=0` 表示不限（引擎缺省语义），
`cap=K` 表示每个交易日买入后持仓里的 ETF 至多 K 只。不给这个参数时整条路径
（格数、表头、JSON 字段集合）与加配额维度之前逐字节一致；给了才铺 cap 维度，
汇总表里才有 `cap` 列（`0` 显示为 `inf`，见 `format_table()`）。

只读默认（实验不改数据）
------------------------
回测的 `prefetch_bars` 在库覆盖不足时会联网补 K 线并**写库**：2026-11-05 一次 16 格
对照期间，实验自己改写了 `daily_bars` 里的 16,054 条文档 —— 同一参数跑两遍，第二遍
读到的是第一遍写进去的数据，对照直接失效。这把尺子是测量工具，默认必须只读：构造
config 时传 `prefetch_write=False`（缺的 K 线不联网、不写库）。确实要顺带补库时才加
`--prefetch-write` —— 那是一次显式的「我要改数据」，不是默认行为。

数据版本自证
------------
测量工具还得能证明「这批判读来自同一版数据」。每格的 `summarize_cell()` 把引擎的
`data_snapshot` 原样抄成 `snapshot`；`--json` 顶层再给出 `snapshots`（成功格里去重
后的快照，按 `max_updated_at` 排序、None 排最后）与 `mixed_snapshot`（是否出现过
≥2 个不同的 `max_updated_at`，含「有的格有、有的格没有」），文本摘要在表头下补一行
`快照：…`。2026-11-04 那次「16 格跑到一半数据被后台任务改写」的事故，在这套输出里
会直接表现为 `mixed_snapshot=True` 和 `快照：不一致（N 个）`，而不是留给人事后比对。

复用与分层
----------
`read_codes_file` / `filter_by_type` / `build_config` 直接复用
`backend.scripts.backtest_pool`（那边已经踩过 `risk_overrides.max_stocks`、
`initial_cash` 这些字段坑，抄一份只会多一处漂移点）；引擎调用点也借它的四个
封装函数：延迟 import、测试打桩、preload 不抛，理由都写在那边的注释里。

纯函数（`build_cells` / `summarize_cell` / `summarize` / `format_table`）不碰
引擎、不碰数据库，单测直接调。

退出码
------
0 全部成功；1 有格失败（仍输出已完成部分）；2 参数或文件错误（只打一行错误，
不抛栈）。

用法
----
    .venv\\Scripts\\python.exe -m backend.scripts.rank_lab \\
        --codes-file data/codes3y.txt --limit 20 \\
        --pools mixed,stock,etf --modes score,reverse,random --seeds 1,2,3 \\
        --json rank_lab.json
"""
from __future__ import annotations

import argparse
import datetime
import json
import logging
import os
import re
import statistics
import sys
import time

from backend.scripts import backtest_pool as pool

logger = logging.getLogger(__name__)

# ── 取值与默认值 ────────────────────────────────────────────────────────────

#: 池子名 → `filter_by_type()` 的类型。键序即 `--pools` 默认值的顺序。
POOL_FILTERS = {"mixed": "all", "stock": "stock", "etf": "etf"}
POOLS = tuple(POOL_FILTERS)

#: 汇总表的固定行序：score 是 baseline，reverse 是它的镜像，random 是噪声对照。
MODES = ("score", "reverse", "random")
MODE_ORDER = {mode: index for index, mode in enumerate(MODES)}

BASELINE_MODE = "score"

DEFAULT_CODES_FILE = "/app/data/codes3y.txt"
DEFAULT_START = "2025-11-01"
DEFAULT_END = "2026-10-31"

#: `summarize_cell()` 抄走的 metrics 键；顺序即 JSON 里的键序，方便人眼比对。
#: `snapshot` 放在末尾（后加字段不挤动既有键序，老的比对脚本仍能靠前缀对齐）。
CELL_METRIC_KEYS = (
    "total_return",
    "benchmark_return",
    "excess_return",
    "max_drawdown",
    "total_trades",
    "skipped_no_data",
    "exit_reasons",
    "snapshot",
)

#: 数据版本快照：引擎 metrics 里叫 `data_snapshot`，单格摘要里只叫 `snapshot`
#: （摘要里每个键都已经是一格自己的读数，不必再带 `data_` 前缀）。
SNAPSHOT_KEY = "snapshot"
SNAPSHOT_SOURCE_KEY = "data_snapshot"

#: 汇总表列：表头 / 右对齐。收益类列带 `%`，单位不靠 caption 猜。
TABLE_HEADERS = ("pool", "mode", "n", "mean%", "median%",
                 "stdev%", "min%", "max%", "beat")
TABLE_RIGHT_ALIGNED = (False, False, True, True,
                       True, True, True, True, False)

#: 开了配额维度时的表头/对齐：在 `pool` 后插一列 `cap`（`cap=0` 写 `inf`）。
#: 默认路径继续用上面两组常量，表头与列宽逐字节不变。
TABLE_HEADERS_WITH_CAP = ("pool", "cap") + TABLE_HEADERS[1:]
TABLE_RIGHT_ALIGNED_WITH_CAP = (TABLE_RIGHT_ALIGNED[:1] + (True,)
                                + TABLE_RIGHT_ALIGNED[1:])

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class _UsageError(Exception):
    """参数/清单错误：`main()` 捕获后打一行错误、返回 2，不把栈甩给用户。"""


# ── 小工具 ──────────────────────────────────────────────────────────────────

def _text(value) -> str:
    """转字符串并去空白；None 变空串（不写 "None"）。"""
    return "" if value is None else str(value).strip()


def _items(values) -> list:
    """把「逗号串 / 可迭代」统一成列表；None 变空列表。

    逗号串是为了让纯函数也能直接吃 CLI 的原始值（`--modes score,reverse`），
    不用在两边各写一次 split。
    """
    if values is None:
        return []
    if isinstance(values, str):
        return values.split(",")
    return list(values)


def _unique(values) -> list[str]:
    """去空、去重，保留首次出现的顺序。

    `--pools mixed,,etf` 这种手滑如果被当成一个叫 "" 的池子，后面
    `filter_by_type` 会抛 ValueError，错误信息却指向池子名 —— 很难查。
    """
    result: list[str] = []
    seen: set[str] = set()
    for raw in _items(values):
        text = _text(raw)
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def _unique_seeds(seeds, strict: bool = False) -> list[int]:
    """去重、去负、去非整数，保留首次出现的顺序。

    `strict=True` 时（CLI 路径）脏值直接报错；默认宽容（纯函数路径）跳过 ——
    `build_cells()` 拿到的种子可能来自别处，它只负责铺格，不负责校验。
    """
    result: list[int] = []
    seen: set[int] = set()
    for raw in _items(seeds):
        try:
            seed = int(_text(raw))
        except (TypeError, ValueError):
            if strict:
                raise _UsageError(f"--seeds 需要逗号分隔的整数，收到 {raw!r}") from None
            continue
        if seed < 0:
            if strict:
                raise _UsageError(f"--seeds 不能为负，收到 {raw!r}")
            continue
        if seed in seen:
            continue
        seen.add(seed)
        result.append(seed)
    return result


def _unique_caps(caps, strict: bool = False) -> list[int]:
    """去重、去负、去非整数，保留首次出现的顺序（None/空 → 空列表）。

    配额是 `--max-etf-picks` 的逗号列表，口径与 `--seeds` 一致：
    `strict=True`（CLI 路径）脏值/负数直接报 `_UsageError`；默认宽容
    （纯函数路径）跳过 —— `build_cells()` 只负责铺格，不负责校验。
    `0` 是合法配额（不限），必须与「没给」区分开，所以不能按真值判断。
    """
    result: list[int] = []
    seen: set[int] = set()
    for raw in _items(caps):
        try:
            cap = int(_text(raw))
        except (TypeError, ValueError):
            if strict:
                raise _UsageError(
                    f"--max-etf-picks 需要逗号分隔的非负整数，收到 {raw!r}") from None
            continue
        if cap < 0:
            if strict:
                raise _UsageError(f"--max-etf-picks 不能为负，收到 {raw!r}")
            continue
        if cap in seen:
            continue
        seen.add(cap)
        result.append(cap)
    return result


def _number(value):
    """有意义的浮点数或 None：脏值、NaN、inf 一律 None（别让统计被污染）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _round(value, digits: int = 2):
    """统计值统一保留 2 位；None 原样返回。"""
    return None if value is None else round(value, digits)


def _fmt_pct(value, unit: str = "%") -> str:
    """带符号百分数：`+29.88%` / `-5.20%`；缺值写 `-`。"""
    number = _number(value)
    return "-" if number is None else f"{number:+.2f}{unit}"


def _fmt_int(value) -> str:
    """整数列；缺值/脏值写 `-`。"""
    number = _number(value)
    return "-" if number is None else str(int(number))


def _fmt_cap(cap) -> str:
    """配额列：`0` 写 `inf`（不限），缺值写 `-`，其余写整数。

    `-` 在这张表里已经表示「缺值」，拿它兼表「不限」会把两种情况读混；
    写 `inf` 与引擎「配额无穷大」的语义直接对应。
    """
    number = _number(cap)
    if number is None:
        return "-"
    return "inf" if int(number) == 0 else str(int(number))


def _cell_cap(cell):
    """cell 里的配额：合法非负整数原样返回，缺省/脏值 None。

    `0` 是有效值（不限），不能用 `or` 折叠成 None；bool 不算整数配额。
    """
    if not isinstance(cell, dict):
        return None
    cap = cell.get("cap")
    if isinstance(cap, bool):
        return None
    if isinstance(cap, int):
        return cap if cap >= 0 else None
    return None


def _cell_label(cell) -> str:
    """进度行里的格子标签：`mixed/random/s3`，score/reverse 的种子写 `-`。

    有配额维度时再追加 `/cap=2`、`/cap=inf`（不限）；没有 cap 键时
    与改动前逐字节一致。
    """
    cell = cell if isinstance(cell, dict) else {}
    seed = cell.get("seed")
    label = (f"{_text(cell.get('pool'))}/{_text(cell.get('mode'))}/"
             f"s{'-' if seed is None else seed}")
    cap = _cell_cap(cell)
    return label if cap is None else f"{label}/cap={_fmt_cap(cap)}"


# ── 纯函数：铺格 ────────────────────────────────────────────────────────────

def build_cells(modes, seeds, pools, caps=None) -> list[dict]:
    """铺实验格，顺序固定为 pool → mode → seed → cap（去重、去空）。

    * `caps` 为 None / 空列表时**完全退化**为加配额维度前的行为：cell 里没有
      `"cap"` 键，格数与顺序与旧实现逐项相同。
    * 给了 `caps` 时，每个 (pool, mode, seed) 再展开每个 cap，cell 增加
      `"cap": int`；`cap=0` = 不限（引擎缺省语义），`cap=K>0` = 每天买入后
      持仓里 ETF 至多 K 只。
    * `score` / `reverse` 的 seed 恒为 None：种子对排序不起作用，铺出来只是
      让同一格重复跑，既费时间又会让均值被同一份读数拉偏。
    * `random` 只在给了合法 seed 时才铺格；None 在名单里直接丢掉 —— 引擎对
      random 缺种子会回退 score，那格读数就变成假的 score 样本。
    * 未知的池子名/模式名原样保留（CLI 层会先挡），纯函数只管铺。
    """
    caps = _unique_caps(caps)
    seed_list = _unique_seeds(seeds)
    cells: list[dict] = []
    for pool_name in _unique(pools):
        for mode in _unique(modes):
            if mode == "random":
                for seed in seed_list:
                    _append_cells(cells, pool_name, mode, seed, caps)
                continue
            _append_cells(cells, pool_name, mode, None, caps)
    return cells


def _append_cells(cells: list[dict], pool_name: str, mode: str,
                  seed, caps: list[int]) -> None:
    """把一格（或每格一个 cap 的展开）追加进 `cells`，cap 在最内层。"""
    if not caps:
        cells.append({"mode": mode, "seed": seed, "pool": pool_name})
        return
    for cap in caps:
        cells.append({"mode": mode, "seed": seed, "pool": pool_name, "cap": cap})


# ── 纯函数：单格读数 ────────────────────────────────────────────────────────

def summarize_cell(metrics) -> dict:
    """从一格的引擎 metrics 里抄出统计要用的键；缺键一律 None。

    只抄不算是刻意的：summary 聚合的是收益率，而 `exit_reasons` 这种分布留给
    人看单格就行 —— 聚合它需要另一套口径（按交易数加权还是按格数？），
    这一版不猜。

    `snapshot` 是 `data_snapshot` 的原样副本：整份 dict 照抄、字段一个不裁，
    因为「这些格跑的是不是同一版数据」只能靠 `max_updated_at` / `docs` /
    `codes` / `window` 这些字段自证（2026-11-04 的 16 格混版事故）。
    """
    source = metrics if isinstance(metrics, dict) else {}
    summary = {}
    for key in CELL_METRIC_KEYS:
        if key == SNAPSHOT_KEY:
            summary[key] = source.get(SNAPSHOT_SOURCE_KEY)
            continue
        value = source.get(key)
        if key == "exit_reasons" and isinstance(value, dict):
            # 浅拷贝：改汇总不该反向污染引擎那份 metrics。
            value = dict(value)
        summary[key] = value
    return summary


# ── 纯函数：数据版本快照对账 ────────────────────────────────────────────────

def _snapshot_ts(snapshot):
    """快照的版本标记：`max_updated_at` 转文本；非 dict / 缺键 / 空串 → None。

    版本只认这一个字段：`docs` 行数相同不代表同一版数据（内容被改写可能行数
    不变），而 `max_updated_at` 变了说明窗口内有文档被写过。
    """
    if not isinstance(snapshot, dict):
        return None
    return _text(snapshot.get("max_updated_at")) or None


def _snapshot_sort_key(snapshot) -> tuple[bool, str]:
    """按 `max_updated_at` 字符串升序，None 排最后。"""
    stamp = _snapshot_ts(snapshot)
    return (stamp is None, stamp or "")


def _snapshot_key(snapshot) -> str:
    """去重键：快照内容的规范化 JSON（dict 不可哈希）；转不了退回 repr。

    按内容去重而不是按 `max_updated_at`：同一时刻也可能出现两份字段不同的
    快照（例如行数变了），两份都留在 `snapshots` 里才是如实记录。
    """
    try:
        return json.dumps(snapshot, sort_keys=True, ensure_ascii=False,
                          default=str)
    except (TypeError, ValueError):
        return repr(snapshot)


def _snapshot_count(value) -> str:
    """快照里的计数：合法非负整数写数字，其余写「未知」（不猜）。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return "未知"
    return str(value)


def snapshot_report(rows) -> dict:
    """成功格的数据版本对账：`{"snapshots": [...], "mixed_snapshot": bool}`。

    * `snapshots`：成功格的 `snapshot` 按内容去重，再按 `max_updated_at`
      字符串升序、None 排最后。部分格缺快照时保留一个 None —— 「有的格拿不到
      快照」本身就是要报的信息，抹掉它会把「一半格没快照」读成「全都没有」。
    * `mixed_snapshot`：所有成功格里出现过 ≥2 种 `max_updated_at`（缺快照算
      一种独立的取值 None）→ True。两版数据混在一轮里，均值就不再是同一个
      宇宙里的读数，必须在产物里显式标出来。

    只数成功格：失败格没跑完，它（可能为空）的快照不该参与「这批读数是不是
    同一版数据」的判断。空输入 / 全失败 → `{"snapshots": [], "mixed_snapshot":
    False}`。
    """
    seen: set[str] = set()
    snapshots: list = []
    stamps: set = set()
    for row in rows or ():
        if not isinstance(row, dict) or "error" in row:
            continue
        metrics = row.get("metrics")
        if not isinstance(metrics, dict):
            continue
        snapshot = metrics.get(SNAPSHOT_KEY)
        stamps.add(_snapshot_ts(snapshot))
        key = _snapshot_key(snapshot)
        if key not in seen:
            seen.add(key)
            snapshots.append(snapshot)
    snapshots.sort(key=_snapshot_sort_key)
    return {"snapshots": snapshots, "mixed_snapshot": len(stamps) > 1}


def format_snapshot_line(rows) -> str:
    """快照对账的单行文本；没有成功格时返回空串（调用方据此不打印）。

    单快照：`快照：2026-11-04 16:01:29（16054 行 / 5231 只）`
    同版本多口径：`快照：2026-11-05 17:16:15（2 组统计范围）`
    多版本：`快照：不一致（2 个）→ 2026-11-04 16:01:29, 2026-11-05 09:12:00`
    都拿不到：`快照：未知`

    「版本」只由 `max_updated_at` 定义，与 `mixed_snapshot` 同源：同一时刻
    跑了两个口径（例如 mixed 池 277 只 vs stock 池 86 只）时，`docs`/`codes`
    不同但版本相同 —— 这时不能写「不一致」，只能写「N 组统计范围」。此前的
    实现按内容条数判断，会把同一时间戳的两个口径打成「不一致 → ts, ts」。
    只有一份快照但缺 `max_updated_at` 时也写「未知」：这行回答的是「哪一版
    数据」，没有版本标记就没有可写的答案，行数/只数留在 JSON 的 `snapshots` 里。
    """
    snapshots = snapshot_report(rows)["snapshots"]
    if not snapshots:
        return ""
    stamps: list = []
    for snapshot in snapshots:
        stamp = _snapshot_ts(snapshot)
        if stamp not in stamps:
            stamps.append(stamp)
    if len(stamps) > 1:
        labels = ", ".join(stamp or "未知" for stamp in stamps)
        return f"快照：不一致（{len(stamps)} 个）→ {labels}"
    stamp = stamps[0]
    if stamp is None:
        return "快照：未知"
    if len(snapshots) == 1:
        snapshot = snapshots[0]
        return (f"快照：{stamp}（{_snapshot_count(snapshot.get('docs'))} 行 / "
                f"{_snapshot_count(snapshot.get('codes'))} 只）")
    return f"快照：{stamp}（{len(snapshots)} 组统计范围）"


# ── 纯函数：分组聚合 ────────────────────────────────────────────────────────

def summarize(rows) -> list[dict]:
    """按 (pool, cap, mode) 聚合 `total_return`，pool 升序、cap 升序
    （`0` = 不限当无穷大排最后）、mode 按固定顺序。

    入参 `rows` 是 CLI 攒下来的单格记录：`{"cell": {...}, "metrics": {...}}`；
    带 `error` 的行（失败的格）自然没有可统计的收益，跳过。分组本身仍会登记，
    所以「3 个种子全失败」的 random 行会以 n=0 出现，而不是从表里消失 ——
    表里少了一行比多一行 n=0 更容易被误读成「没跑这个模式」。

    没有 cap 的输入（旧网格 / 不跑配额维度）分组键退化为 (pool, mode)，
    输出行里**不会**出现 `cap` 键 —— 默认路径的 JSON 保持逐字节不变。
    `beat_baseline` 只在同 pool、同 cap 内比较：配额本身就会改变收益，
    跨配额比「跑赢没跑赢」没有意义。

    `beat_baseline` 分母是本组格数（含没跑赢的），分子只数「严格大于 baseline」
    的格：持平不算赢，否则 random 全跟 baseline 打平也会显示 3/3。
    """
    groups: dict[tuple[str, int | None, str], list[float]] = {}
    baselines: dict[tuple[str, int | None], float] = {}
    with_cap = False

    for row in rows or ():
        if not isinstance(row, dict):
            continue
        cell = row.get("cell")
        if not isinstance(cell, dict):
            continue
        pool_name = _text(cell.get("pool"))
        mode = _text(cell.get("mode"))
        if not pool_name or not mode:
            continue

        cap = _cell_cap(cell)
        if cap is not None:
            with_cap = True
        key = (pool_name, cap, mode)
        value = _return_of(row)
        bucket = groups.setdefault(key, [])
        if value is not None:
            bucket.append(value)
        if (mode == BASELINE_MODE and cell.get("seed") is None
                and value is not None):
            # 同池同配额多行 score？只认第一行；正常网格里不会有第二行。
            baselines.setdefault((pool_name, cap), value)

    summary: list[dict] = []
    for key in sorted(groups, key=_group_sort_key):
        pool_name, cap, mode = key
        values = groups[key]
        baseline = baselines.get((pool_name, cap))
        item = {"pool": pool_name}
        if with_cap:
            item["cap"] = cap
        item.update({
            "mode": mode,
            "n": len(values),
            "mean": _round(statistics.fmean(values)) if values else None,
            "median": _round(statistics.median(values)) if values else None,
            "stdev": _round(statistics.stdev(values)) if len(values) > 1 else None,
            "min": _round(min(values)) if values else None,
            "max": _round(max(values)) if values else None,
            "beat_baseline": (None if baseline is None
                              else sum(1 for value in values if value > baseline)),
        })
        summary.append(item)
    return summary


def _return_of(row: dict):
    """单行收益率；没有 metrics / 缺键 / 脏值都返回 None。"""
    metrics = row.get("metrics")
    if not isinstance(metrics, dict):
        return None
    return _number(metrics.get("total_return"))


def _group_sort_key(key: tuple[str, int | None, str]) -> tuple:
    """先 pool 升序，再 cap（`0` = 不限当无穷大排最后），再按固定模式顺序。

    配额列在表里写 `inf`，排序也按「1 → 2 → … → 不限」的阶梯读，避免
    表头下方的 `inf` 夹在 1 和 2 中间。没有 cap 的旧数据统一为 None，排最前。
    """
    pool_name, cap, mode = key
    if cap is None:
        cap_rank = (0, 0)
    elif cap == 0:
        cap_rank = (2, 0)          # 不限当无穷大，排在所有正整数配额之后
    else:
        cap_rank = (1, cap)
    return (pool_name, cap_rank, MODE_ORDER.get(mode, len(MODE_ORDER)), mode)


# ── 纯函数：定宽表 ──────────────────────────────────────────────────────────

def format_table(summary, with_cap=None) -> str:
    """把 `summarize()` 的结果排成定宽文本表（含表头，末行不带换行）。

    列宽由「表头 + 本批数据」取最大值算出来，所以同一批输出里每行等长；
    `n=0` 的行统计列写 `-`，不会因为缺数把列挤歪。

    配额维度：`with_cap=True` 时表头在 `pool` 后插一列 `cap`；`None`
    （默认）从行里自动判断 —— 任一行带 `cap` 键就插列。`cap=0` 表示不限，
    这一列写 `inf`（`-` 已被「缺值」占用，混用会把「不限」读成「没跑到」），
    正整数写它本身。`with_cap=False` 时即使行里带 cap 也不打这一列。
    """
    items = [item for item in (summary or ()) if isinstance(item, dict)]
    if with_cap is None:
        with_cap = any("cap" in item for item in items)
    headers, aligned = _table_headers(bool(with_cap))
    rows = [_table_row(item, bool(with_cap)) for item in items]
    widths = []
    for index, header in enumerate(headers):
        widths.append(max([len(header)] + [len(row[index]) for row in rows]))

    lines = [_table_line(headers, widths, aligned),
             "  ".join("-" * width for width in widths)]
    lines.extend(_table_line(row, widths, aligned) for row in rows)
    return "\n".join(lines)


def _table_with_note(table: str, note: str) -> str:
    """把一行注记插到表头/分隔线之后、数据行之前；`note` 为空则原样返回。

    注记不参与定宽：它是给人看的一行说明（快照对账），插进表里比贴在表尾更
    不容易被漏读，但也不该让 `format_table()` 的定宽契约变得含糊。
    """
    if not note:
        return table
    lines = table.splitlines()
    lines.insert(2, note)
    return "\n".join(lines)


def _table_headers(with_cap: bool) -> tuple[tuple[str, ...], tuple[bool, ...]]:
    """按是否开配额维度取表头与对齐方式；默认路径返回的仍是旧常量。"""
    if with_cap:
        return TABLE_HEADERS_WITH_CAP, TABLE_RIGHT_ALIGNED_WITH_CAP
    return TABLE_HEADERS, TABLE_RIGHT_ALIGNED


def _table_row(item: dict, with_cap: bool = False) -> tuple[str, ...]:
    """一行汇总 → 固定列的字符串元组；`with_cap` 时在 pool 后插 cap 列。"""
    n = item.get("n")
    beat = item.get("beat_baseline")
    values = (
        _text(item.get("pool")) or "-",
        _fmt_cap(item.get("cap")),
        _text(item.get("mode")) or "-",
        str(int(n)) if _number(n) is not None else "-",
        _fmt_pct(item.get("mean"), unit=""),
        _fmt_pct(item.get("median"), unit=""),
        _fmt_pct(item.get("stdev"), unit=""),
        _fmt_pct(item.get("min"), unit=""),
        _fmt_pct(item.get("max"), unit=""),
        "-" if beat is None else f"{_fmt_int(beat)}/{_fmt_int(n)}",
    )
    return values if with_cap else values[:1] + values[2:]


def _table_line(cells, widths, aligned=TABLE_RIGHT_ALIGNED) -> str:
    """按列宽拼一行；数值列右对齐，其余左对齐。"""
    parts = []
    for text, width, right in zip(cells, widths, aligned):
        parts.append(text.rjust(width) if right else text.ljust(width))
    return "  ".join(parts)


# ── 单格执行 ────────────────────────────────────────────────────────────────

def _run_cell(cell, codes, *, start: str, end: str,
              top_n: int, max_stocks: int, cash: float,
              prefetch_write: bool = False) -> dict:
    """跑一格，返回 `{"cell", "metrics", "sec"}` 或 `{"cell", "error", "sec"}`。

    每次调用前清两套缓存并预载池快照：同进程里已经跑过别的格，`metrics_store`
    的行缓存和 qbot 的 K 线缓存都还留着上一格的读数，不清就会把「命中」算进
    这一格，慢得不明不白。

    `prefetch_write` 缺省 `False`：这是测量工具，默认不让缺 K 线的格联网补库
    （否则实验会改写 `daily_bars`，同参数两遍就不是同一份数据了）。
    """
    started = time.monotonic()
    try:
        if not codes:
            raise RuntimeError(
                f"池子 {_text(cell.get('pool'))} 在这份清单里没有可选代码"
                "（检查 --codes-file 与 --limit）")
        config = pool.build_config(
            codes, start=start, end=end, cash=cash, top_n=top_n,
            max_stocks=max_stocks,
            selection_rank=cell.get("mode"),
            selection_random_seed=cell.get("seed"),
            # cap=0（不限）不写这个键：与引擎缺省语义一致，也让默认路径的
            # config 字段集合保持逐字节不变。
            max_etf_picks=_cell_cap(cell) or None,
            # 默认只读：缺 K 线不联网、不写库（事故见模块 docstring）。
            prefetch_write=prefetch_write,
        )
        pool._reset_runtime_caches()
        pool._reset_metrics_cache()
        pool._preload_metrics(config["universe"])
        result = pool._run_backtest(config, _task_id(cell))
        metrics = _metrics_or_raise(result)
    except Exception as exc:                       # noqa: BLE001 - 单格失败不能拖垮整轮
        logger.debug("格 %s 失败", _cell_label(cell), exc_info=True)
        return {"cell": dict(cell), "error": f"{type(exc).__name__}: {exc}",
                "sec": round(time.monotonic() - started, 1)}
    return {"cell": dict(cell), "metrics": summarize_cell(metrics),
            "sec": round(time.monotonic() - started, 1)}


def _metrics_or_raise(result) -> dict:
    """校验引擎返回值：只有 `status == "done"` 且带 metrics 才算这一格成功。

    引擎把业务失败（无数据、无交易日）也包在返回 dict 里（`status="error"`），
    不看 status 直接取 metrics 会得到一份全 None 的读数，混进均值里比报错更糟。
    """
    if not isinstance(result, dict):
        raise RuntimeError(f"回测引擎返回了 {type(result).__name__}，不是 dict")
    status = result.get("status")
    if status != "done":
        detail = _text(result.get("error")) or "（引擎未给出错误信息）"
        raise RuntimeError(f"回测未完成（status={status!r}）：{detail}")
    metrics = result.get("metrics")
    if not isinstance(metrics, dict):
        raise RuntimeError("回测结果里没有 metrics 对象")
    return metrics


def _task_id(cell) -> str:
    """每格一个可读的任务号，出错时能直接对上 `--json` 里的格。

    有配额维度时追加 `-c2` / `-cinf`，否则同 (pool, mode, seed) 的多个 cap
    会共用任务号，日志里分不清是哪一格。
    """
    seed = cell.get("seed")
    cap = _cell_cap(cell)
    return (f"rank-{_text(cell.get('pool'))}-{_text(cell.get('mode'))}-"
            f"s{'-' if seed is None else seed}"
            f"{'' if cap is None else '-c' + _fmt_cap(cap)}")


# ── CLI ─────────────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.rank_lab",
        description="排名模式 × 池子 × 种子：每格跑一次回测，汇总收益率与胜率。",
        epilog="示例：python -m backend.scripts.rank_lab --limit 20 "
               "--pools mixed,stock,etf --seeds 1,2,3 --json rank_lab.json",
    )
    parser.add_argument("--codes-file", default=DEFAULT_CODES_FILE, metavar="PATH",
                        help=f"代码清单，一行一个，# 开头为注释"
                             f"（默认 {DEFAULT_CODES_FILE}）")
    parser.add_argument("--start", default=DEFAULT_START, metavar="YYYY-MM-DD",
                        help=f"回测起始日（默认 {DEFAULT_START}）")
    parser.add_argument("--end", default=DEFAULT_END, metavar="YYYY-MM-DD",
                        help=f"回测结束日（默认 {DEFAULT_END}）")
    parser.add_argument("--top-n", type=int, default=pool.DEFAULT_TOP_N, metavar="N",
                        help=f"每日选股数，传给引擎 top_n（默认 {pool.DEFAULT_TOP_N}）")
    parser.add_argument("--max-stocks", type=int, default=pool.DEFAULT_MAX_STOCKS,
                        metavar="N",
                        help="风控持仓上限，传给 risk_overrides.max_stocks"
                             f"（默认 {pool.DEFAULT_MAX_STOCKS}）")
    parser.add_argument("--cash", type=float, default=pool.DEFAULT_CASH, metavar="AMT",
                        help=f"初始资金（默认 {pool.DEFAULT_CASH:.0f}）")
    parser.add_argument("--pools", default="mixed,stock,etf", metavar="LIST",
                        help=f"池子，逗号分隔：{'/'.join(POOLS)}"
                             "（默认 mixed,stock,etf）")
    parser.add_argument("--modes", default="score,reverse,random", metavar="LIST",
                        help=f"排序模式，逗号分隔：{'/'.join(MODES)}"
                             "（默认 score,reverse,random）")
    parser.add_argument("--seeds", default="1,2,3", metavar="LIST",
                        help="random 模式的种子，逗号分隔的非负整数"
                             "（默认 1,2,3；score/reverse 不使用种子）")
    parser.add_argument("--max-etf-picks", dest="max_etf_picks", default=None,
                        metavar="LIST",
                        help="ETF 持仓配额，逗号分隔的非负整数：0 = 不限，"
                             "K>0 = 每天买入后持仓 ETF 至多 K 只；"
                             "给了就按「配额 × 种子」铺格（默认不启用该维度）")
    parser.add_argument("--limit", type=int, default=0, metavar="N",
                        help="只取清单前 N 只代码（0 = 全量；仅调试，截断后读数不可比）")
    parser.add_argument("--prefetch-write", action="store_true",
                        help="允许缺 K 线的格联网补齐并写库（默认只读：实验不改数据；"
                             "只有在确实要顺带补库时才加）")
    parser.add_argument("--json", dest="json_path", default=None, metavar="PATH",
                        help="把本次结果写成 JSON（含 cells / failed / summary）")
    parser.add_argument("--quiet", action="store_true",
                        help="不打逐格进度；汇总表、失败信息与退出码不变")
    return parser


def _fail(message: str) -> int:
    """致命错误：stderr + 退出码 2（参数/清单/空代码列表都走这里）。"""
    print(f"错误：{message}", file=sys.stderr)
    return 2


def _parse_date(value, label: str):
    """`YYYY-MM-DD` → date；格式/合法性不对抛 `_UsageError`。"""
    text = _text(value)
    if not _DATE_RE.match(text):
        raise _UsageError(f"{label} 需要 YYYY-MM-DD，收到 {value!r}")
    try:
        return datetime.datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        raise _UsageError(f"{label} 不是合法日期：{value!r}") from None


def _plan(args) -> dict:
    """解析三张逗号列表与日期，做完全部语义校验。

    不在 argparse 里用 `choices` / 自定义 type：那会抛 `SystemExit`，而
    `main()` 的契约是**返回**退出码，调用方（测试、批处理脚本）该拿到 int。
    """
    if not _text(args.codes_file):
        raise _UsageError("--codes-file 不能为空")

    start = _parse_date(args.start, "--start")
    end = _parse_date(args.end, "--end")
    if start > end:
        raise _UsageError(f"--start {args.start} 晚于 --end {args.end}")

    if args.top_n < 1:
        raise _UsageError(f"--top-n 必须 ≥ 1，收到 {args.top_n}")
    if args.max_stocks < 1:
        raise _UsageError(f"--max-stocks 必须 ≥ 1，收到 {args.max_stocks}")
    if not args.cash > 0:
        raise _UsageError(f"--cash 必须 > 0，收到 {args.cash!r}")
    if args.limit < 0:
        raise _UsageError(f"--limit 不能为负，收到 {args.limit}")

    pools = [name.lower() for name in _unique(args.pools)]
    if not pools:
        raise _UsageError("--pools 不能为空")
    unknown = [name for name in pools if name not in POOL_FILTERS]
    if unknown:
        raise _UsageError(f"--pools 只认 {'/'.join(POOLS)}，收到 {unknown[0]!r}")

    modes = [name.lower() for name in _unique(args.modes)]
    if not modes:
        raise _UsageError("--modes 不能为空")
    unknown = [name for name in modes if name not in MODES]
    if unknown:
        raise _UsageError(f"--modes 只认 {'/'.join(MODES)}，收到 {unknown[0]!r}")

    seeds = _unique_seeds(args.seeds, strict=True)
    # random 缺种子不是「跑出来不好看」，而是这格根本不成立：引擎会回退 score，
    # 读数会被记成 random。这里直接当参数错误，别产出假样本。
    if "random" in modes and not seeds:
        raise _UsageError("--modes 含 random 时 --seeds 至少要有一个非负整数")

    # None / 未给参数 → []：不铺配额维度，输出与改动前逐字节一致。
    caps = _unique_caps(args.max_etf_picks, strict=True)

    return {"pools": pools, "modes": modes, "seeds": seeds, "caps": caps,
            "start": start.isoformat(), "end": end.isoformat()}


def _print_progress(index: int, total: int, row: dict) -> None:
    """逐格进度：成功走 stdout，失败走 stderr（`--quiet` 也不吞失败）。"""
    label = _cell_label(row.get("cell") or {})
    if "error" in row:
        print(f"[{index}/{total}] {label} 失败：{row.get('error')}", file=sys.stderr)
        return
    metrics = row.get("metrics") or {}
    print(f"[{index}/{total}] {label} "
          f"ret={_fmt_pct(metrics.get('total_return'))} "
          f"excess={_fmt_pct(metrics.get('excess_return'))} "
          f"trades={_fmt_int(metrics.get('total_trades'))} "
          f"sec={row.get('sec')}")


def _write_json(path: str, payload: dict) -> None:
    """写 JSON（父目录不存在就建）；失败抛 OSError，由 main() 转成退出码 2。"""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse 自己已经打过 usage/错误：`--help` 是 0，类型错误（--limit abc）
        # 是 2。转成返回值，`main(argv)` 就始终返回 int，不抛 SystemExit。
        return 0 if not exc.code else 2

    logging.basicConfig(level=logging.WARNING if args.quiet else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    try:
        plan = _plan(args)
    except _UsageError as exc:
        return _fail(str(exc))

    try:
        codes = pool.read_codes_file(args.codes_file)
    except (OSError, UnicodeDecodeError) as exc:
        return _fail(f"读不了 --codes-file {args.codes_file}：{exc}")
    if args.limit:
        codes = codes[:args.limit]
    if not codes:
        return _fail(f"--codes-file {args.codes_file} 里没有可用代码")

    # 过滤发生在 --limit 截断之后（与 backtest_pool 的 select→limit→filter 同序），
    # 这样 `--limit 20` 永远是「清单前 20 只」这个可复现的宇宙。
    pool_codes: dict[str, list[str]] = {}
    for name in plan["pools"]:
        pool_codes[name] = pool.filter_by_type(codes, POOL_FILTERS[name])

    cells = build_cells(plan["modes"], plan["seeds"], plan["pools"],
                        plan["caps"])
    rows: list[dict] = []
    for index, cell in enumerate(cells, 1):
        row = _run_cell(cell, pool_codes[cell["pool"]],
                        start=plan["start"], end=plan["end"],
                        top_n=args.top_n, max_stocks=args.max_stocks,
                        cash=args.cash,
                        prefetch_write=args.prefetch_write)
        rows.append(row)
        if not args.quiet or "error" in row:
            _print_progress(index, len(cells), row)

    ok_rows = [row for row in rows if "error" not in row]
    failed_rows = [row for row in rows if "error" in row]
    summary = summarize(ok_rows)
    snapshots = snapshot_report(ok_rows)

    # 快照行只在有数据行时出现：空表下面跟一句「快照：未知」只会把人往
    # 「这次跑了但没拿到快照」上引，实际是「一格都没成」。
    note = format_snapshot_line(ok_rows) if summary else ""
    # 显式传 with_cap：即使所有格都失败（summary 为空），给了参数也要有 cap 列。
    print(_table_with_note(
        format_table(summary, with_cap=bool(plan["caps"])), note))
    print(f"格数={len(rows)} 成功={len(ok_rows)} 失败={len(failed_rows)}")

    run_config = {
        "codes_file": args.codes_file,
        "codes": len(codes),
        "pool_sizes": {name: len(items) for name, items in pool_codes.items()},
        "start": plan["start"],
        "end": plan["end"],
        "top_n": args.top_n,
        "max_stocks": args.max_stocks,
        "cash": args.cash,
        "limit": args.limit,
        "pools": plan["pools"],
        "modes": plan["modes"],
        "seeds": plan["seeds"],
    }
    if plan["caps"]:
        # 只在启用配额维度时写：默认路径的 config 字段集合逐字节不变。
        run_config["max_etf_picks"] = plan["caps"]
    payload = {
        "config": run_config,
        "cells": ok_rows,
        "failed": failed_rows,
        "summary": summary,
        # 数据版本自证：不传 --json 时这两个键没有落盘的地方，stdout 也不打印
        # 它们的键名（文本只出下面那行「快照：…」）。
        "snapshots": snapshots["snapshots"],
        "mixed_snapshot": snapshots["mixed_snapshot"],
    }
    if args.json_path:
        try:
            _write_json(args.json_path, payload)
        except OSError as exc:
            print(f"错误：写不了 --json {args.json_path}：{exc}", file=sys.stderr)
            return 2
    return 0 if not failed_rows else 1


if __name__ == "__main__":
    sys.exit(main())
