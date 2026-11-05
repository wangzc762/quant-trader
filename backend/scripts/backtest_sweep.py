"""回测参数网格 sweep CLI：把 max_stocks × top_n × max_hold_days 逐格跑一遍。

为什么需要它
------------
单点回测只能回答「这组参数跑出来什么」，回答不了「参数挪一格会怎样」。手工改
一个数、跑一次、再抄一次指标，既慢又容易把两次的口径记混。本脚本把网格固定
下来：同一份代码清单、同一段区间、同一笔初始资金，逐格
`BacktestEngine(config).run(task_id)`，把每格的关键指标摊平成一行，最后按
`total_return` 排序给出前几名。

`rotation.max_hold_days` 是引擎的新开关（0 = 关闭）。本脚本只负责透传，不实现
任何持仓天数逻辑 —— 回测逻辑一律在 `backend/engine/backtest.py`。

只读默认（prefetch_write）
--------------------------
本脚本是**测量工具**，不是数据修复工具：`prefetch_bars` 在库覆盖不足时会联网补
K 线并写库，于是「同一参数跑两遍」可能读到不同数据（2026-11-05 一次 16 格对照
期间有 16,054 条 `daily_bars` 文档被实验自己改写）。所以这里构造的每一格 config
都显式带 `"prefetch_write": False`（不依赖引擎默认值）：缺的 K 线不联网、不写库。
确实需要在跑之前把数据补齐时，显式加 `--prefetch-write` —— 打开后引擎会写库，
两次运行的可比性由调用方自己负责。

抽样与限流
----------
`--limit` 截的是**清单文件序**（历史行为，用于冒烟），不是抽样器。清单若按 K
线根数降序排，前 N 只就是「历史最长的大市值」，参数扫描会得出与全池相反的结论
（实测 `--limit 60` 的 16 格网格说换仓 90 天最好，全池说腰斩）。要做可复现的
抽样请用 `--sample-size/--sample-seed`，流程固定为：

    filter_by_type → sorted(codes) → --limit 截断（若给）
    → random.Random(seed).sample(codes, k) → sorted()

`k = min(sample_size, len(codes))`；`sample_size <= 0` 或 `>= len(codes)` 时不
抽样，返回全量排序结果。同 seed + 同清单 + 同 filter = 同 universe。`--limit`
在抽样路径里是「先按代码排序再截前 N」；`--sample-size` 未启用时 `--limit` 完全
保持旧语义（过滤后的文件序截断），既有调用方的输出不会因新参数而改变。用到
`--limit` 又没给 `--sample-size` 时，`main()` 会向 stderr 打一行警告提醒这一点
（`--quiet` 时不打）。

分层
----
- `parse_int_list` / `build_cells` / `sample_codes` / `row_from_metrics` /
  `summarize` 是纯函数：不触库、不 import 回测引擎，单测直接调；
- 引擎只在 `_run_cell()` 里延迟 import —— `--help`、参数校验、读清单都不会把
  pandas/akshare 拉起来，测试 `mock.patch("backend.engine.backtest.BacktestEngine")`
  也不需要 Mongo/行情库；
- 代码清单读取与类型过滤直接复用 `backtest_pool.read_codes_file` /
  `filter_by_type`，口径与其它脚本一致，不复制实现。

跑法
----
    python -m backend.scripts.backtest_sweep --codes-file codes.txt
    python -m backend.scripts.backtest_sweep --codes-file codes.txt \\
        --max-stocks 3,5 --top-n 2,3 --hold-days 0,5
    python -m backend.scripts.backtest_sweep --codes-file codes.txt \\
        --filter-type etf --limit 10 --json sweep.json --csv sweep.csv --quiet
    python -m backend.scripts.backtest_sweep --codes-file codes.txt \\
        --sample-size 60 --sample-seed 7 --max-stocks 3,5 --top-n 2,3

输出
----
逐格一行（顺序固定为 m 升序、t 升序、h 升序，与参数书写顺序无关）：

    m=3 t=2 h=0 ret=+12.34 excess=+5.67 dd=18.90 trades=42
    m=3 t=2 h=5 ret=+10.11 excess=+3.44 dd=20.00 trades=38

最后再按 `total_return` 降序打印前 5 格（同分按 m,t,h 升序）。

`--json` 写 `{"rows": [...], "config": {...}}`；`config` 里记录实际 `universe`
与 `filter_type` / `limit` / `sample_size` / `sample_seed`，同 seed 可复现同一
抽样。`--csv` 写固定 11 列表头，`exit_reasons` 用 `k:v|k:v` 拼接（按原因名排序，
两次结果可直接 diff）。

退出码：0 全部成功；1 任一格 status != "done" 或引擎异常（其余格照跑）；
2 参数、代码清单、空网格或写文件错误（stderr 一行中文，不抛栈）。
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import os
import random
import re
import sys
from datetime import datetime

# 只复用纯函数与过滤口径常量；本脚本不 import 回测引擎（只有预载那一步会
# 延迟 import `metrics_store`，`--help`/参数校验/纯函数测试都不碰数据库）。
from backend.scripts.backtest_pool import (
    FILTER_TYPES,
    PRELOAD_KIND,
    filter_by_type,
    read_codes_file,
)

logger = logging.getLogger(__name__)

# 与 backtest_pool / backtest_repeat 的默认口径保持一致，避免同一次 sweep 和
# 正式回测跑在不同区间、不同资金上。
DEFAULT_START = "2023-11-01"
DEFAULT_END = "2026-10-31"
DEFAULT_CASH = 100_000.0
DEFAULT_MAX_STOCKS = "5"
DEFAULT_TOP_N = "3"
DEFAULT_HOLD_DAYS = "0"
DEFAULT_TOP = 5
DEFAULT_SAMPLE_SIZE = 0
DEFAULT_SAMPLE_SEED = 7

# `--limit` 单用时的提醒：原样输出（不带 logging 前缀），便于用户直接搜这行。
SAMPLE_LIMIT_WARNING = ("警告：--limit 截的是清单文件序，不是随机抽样；"
                        "参数扫描请用 --sample-size/--sample-seed")

TASK_PREFIX = "sweep"

# CSV 列顺序即契约：下游（Excel / pandas）按列名取值，这里不随 rows 的键序漂移。
# 列名一个都不能改（下游按名取值）；口径变化只写在注释里。
# - `profit_factor`：**总盈亏比**（总盈利/总亏损），不是「平均盈利/平均亏损」的
#   盈亏比。引擎 `_calc_metrics` 已改成教科书口径，这里沿用列名以免破坏解析。
# - `breakeven_trades`：保本笔数（pnl == 0 的卖出），紧跟 `total_trades` ——
#   三桶（盈利/亏损/保本）挨着读，才看得出 `total_trades` 的构成。
CSV_FIELDS = (
    "max_stocks", "top_n", "max_hold_days",
    "total_return", "excess_return", "max_drawdown",
    "win_rate", "profit_factor", "total_trades", "breakeven_trades",
    "exit_reasons",
)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# `--max-stocks` / `--top-n` / `--hold-days` 的 (选项名, argparse dest)。
AXIS_OPTIONS = (
    ("--max-stocks", "max_stocks"),
    ("--top-n", "top_n"),
    ("--hold-days", "hold_days"),
)


# ── 小工具：数值兜底 ────────────────────────────────────────────────────────

def _as_float(value):
    """转 float；None / 不可转 / inf / nan 一律返回 None。

    `profit_factor` 在「没有亏损单」时是 `inf`。`inf` 写不进严格 JSON
    （`json.dump` 会输出非法的 `Infinity`），也没法在 CSV 里直接读，按「未知」
    处理比让整份报告写不出来更安全。
    """
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _as_int(value):
    number = _as_float(value)
    return None if number is None else int(number)


def _fmt_num(value, digits: int = 2, signed: bool = False) -> str:
    number = _as_float(value)
    if number is None:
        return "-"
    return f"{number:+.{digits}f}" if signed else f"{number:.{digits}f}"


def _fmt_abs(value, digits: int = 2) -> str:
    """回撤只讲幅度，不带正负号；缺值写 `-`。"""
    number = _as_float(value)
    return "-" if number is None else f"{abs(number):.{digits}f}"


# ── 纯函数：参数网格 ────────────────────────────────────────────────────────

def parse_int_list(text) -> list[int]:
    """逗号分隔的整数列表 → 去重保序的 `list[int]`。

    - 空串 / None / 只有空白与逗号 → `[]`（网格为空由 CLI 转成退出码 2）；
    - 任一段不是整数（`abc` / `1.5`）→ `ValueError`，消息带上原始片段；
    - 重复值只保留第一次出现的位置；顺序原样保留，排序交给 `build_cells`。

    范围（max_stocks/top_n ≥ 1、hold_days ≥ 0）不在这里校验：本函数对三个轴
    一视同仁，范围语义属于 CLI 的 `_parse_axes`。
    """
    if text is None:
        return []
    values: list[int] = []
    seen: set[int] = set()
    for token in str(text).split(","):
        raw = token.strip()
        if not raw:
            continue
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise ValueError(f"不是整数：{raw!r}") from None
        if value in seen:
            continue
        seen.add(value)
        values.append(value)
    return values


def _asc_unique(values) -> list[int]:
    """转 int → 去重 → 升序。`build_cells` 的顺序契约全靠它。"""
    try:
        items = [int(value) for value in (values or ())]
    except (TypeError, ValueError):
        raise ValueError(f"网格取值必须是整数，收到 {values!r}") from None
    return sorted(set(items))


def build_cells(max_stocks, top_n, hold_days) -> list[dict]:
    """笛卡尔积 → 格子列表，顺序固定为 m 升序、t 升序、h 升序。

    每个格子是 `{"max_stocks", "top_n", "max_hold_days"}`。输入先各自去重升序，
    所以 `build_cells([5, 3], ...)` 与 `build_cells([3, 5], ...)` 逐格相同 ——
    这是「输出与输入顺序无关」的根。任一轴为空则网格为空（乘积为空）。
    """
    ms = _asc_unique(max_stocks)
    ts = _asc_unique(top_n)
    hs = _asc_unique(hold_days)
    return [
        {"max_stocks": m, "top_n": t, "max_hold_days": h}
        for m in ms
        for t in ts
        for h in hs
    ]


def cell_task_id(cell: dict) -> str:
    """`sweep-m5-t3-h0`：m/t/h 都是格子里的实际值，不带补零。"""
    return (f"{TASK_PREFIX}-m{int(cell['max_stocks'])}"
            f"-t{int(cell['top_n'])}-h{int(cell['max_hold_days'])}")


def build_cell_config(cell: dict, base_config: dict) -> dict:
    """在基础配置上挂本格的 top_n / risk_overrides / rotation。

    每次返回新 dict（universe 也复制一份）：引擎会持有 config 引用，逐格复用
    同一个对象会让上一格的结果被下一格改写。

    `prefetch_write` 由 `main()` 放进 `base_config`，这里整份复制、格子不覆盖它
    —— 只读是**默认**，只有显式 `--prefetch-write` 才会在基础配置里写成 True。
    """
    config = dict(base_config or {})
    config["universe"] = list(config.get("universe") or ())
    config["top_n"] = int(cell["top_n"])
    config["risk_overrides"] = {"max_stocks": int(cell["max_stocks"])}
    config["rotation"] = {"max_hold_days": int(cell["max_hold_days"])}
    return config


# ── 纯函数：确定性抽样 ──────────────────────────────────────────────────────

def sample_codes(codes, size, seed: int = DEFAULT_SAMPLE_SEED) -> list[str]:
    """从代码清单里确定性抽样：排序 → `Random(seed).sample` → 再排序。

    - 先 `sorted(codes)` 再抽：结果只取决于「代码集合 + size + seed」，与清单
      的文件顺序无关（文件顺序恰好是 `--limit` 会依赖的东西，抽样必须摆脱它）；
    - `size <= 0` 或 `size >= len(codes)` 时不抽样，直接返回排序后的全量 ——
      调用方不用先判断边界，`k = min(size, len(codes))` 的语义也在这里兜住；
    - 返回再 `sorted()`：universe 的顺序稳定（与文件序脱钩），两次跑可直接 diff；
    - 同 seed + 同清单 + 同 size = 同结果（`random.Random` 是独立的确定性流，
      不污染全局 `random` 状态）。

    不做类型过滤、不去重：过滤是 `filter_by_type` 的职责，清单里重复的代码原样
    参与抽样（`read_codes_file` 本来也保留重复）。
    """
    ordered = sorted(str(code) for code in (codes or ()))
    try:
        size = int(size)
    except (TypeError, ValueError):
        raise ValueError(f"抽样个数必须是整数，收到 {size!r}") from None
    try:
        seed = int(seed)
    except (TypeError, ValueError):
        raise ValueError(f"抽样种子必须是整数，收到 {seed!r}") from None
    if size <= 0 or size >= len(ordered):
        return ordered
    return sorted(random.Random(seed).sample(ordered, size))


# ── 纯函数：指标行 / 排序 ───────────────────────────────────────────────────

def _exit_reasons(metrics) -> dict[str, int]:
    """`metrics.exit_reasons` → 按原因名排序的 `{str: int}`；缺键/脏值返回 {}。

    排序是为了让两次 sweep 的 JSON 逐字节可比；引擎的插入序取决于成交顺序，
    同分参数下可能不同。
    """
    raw = metrics.get("exit_reasons") if isinstance(metrics, dict) else None
    if not isinstance(raw, dict):
        return {}
    reasons: dict[str, int] = {}
    for key in sorted(raw, key=str):
        number = _as_int(raw[key])
        if number is not None:
            reasons[str(key)] = number
    return reasons


def row_from_metrics(cell: dict, metrics=None,
                     status="done", error=None) -> dict:
    """把一格的结果摊平成一行；缺键/None 兜底成 None（不编造 0 收益）。

    `exit_reasons` 缺省为 `{}`；`total_trades` / `breakeven_trades` /
    `skipped_no_data` 缺省为 None（失败格没有成交笔数，写 0 会被误读成「跑了但
    没交易」）。数值统一转 float/int，`inf`/`nan` 按 None 处理，保证 `--json`
    能写出严格 JSON。

    `breakeven_trades` 的 0 是**真实值**（跑了、且一笔保本都没有），必须原样
    保留 —— 这里一律走 `_as_int()`，不做 `value or None` 这类 falsy 判断。
    """
    return {
        "max_stocks": int(cell["max_stocks"]),
        "top_n": int(cell["top_n"]),
        "max_hold_days": int(cell["max_hold_days"]),
        "status": status,
        "error": error,
        "total_return": _as_float(metrics.get("total_return")
                                  if isinstance(metrics, dict) else None),
        "benchmark_return": _as_float(metrics.get("benchmark_return")
                                      if isinstance(metrics, dict) else None),
        "excess_return": _as_float(metrics.get("excess_return")
                                   if isinstance(metrics, dict) else None),
        "max_drawdown": _as_float(metrics.get("max_drawdown")
                                  if isinstance(metrics, dict) else None),
        "win_rate": _as_float(metrics.get("win_rate")
                              if isinstance(metrics, dict) else None),
        "profit_factor": _as_float(metrics.get("profit_factor")
                                   if isinstance(metrics, dict) else None),
        "total_trades": _as_int(metrics.get("total_trades")
                                if isinstance(metrics, dict) else None),
        "breakeven_trades": _as_int(metrics.get("breakeven_trades")
                                    if isinstance(metrics, dict) else None),
        "exit_reasons": _exit_reasons(metrics),
        "skipped_no_data": _as_int(metrics.get("skipped_no_data")
                                   if isinstance(metrics, dict) else None),
    }


def summarize(rows, top: int = DEFAULT_TOP) -> list[dict]:
    """按 `total_return` 降序取前 `top` 格；同分按 m,t,h 升序。

    - 没有数值 `total_return` 的行（失败格 / 缺指标）不参与排名：把 `-` 排进
      「收益前 5」只会挤掉真正跑完的格子；
    - `top <= 0` 返回全部（与 `--limit 0` 的「不截断」语义一致）；
    - 返回浅拷贝，调用方改结果不会回写入参。
    """
    ranked: list[tuple] = []
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        value = _as_float(row.get("total_return"))
        if value is None:
            continue
        key = (-value,
               _as_int(row.get("max_stocks")) or 0,
               _as_int(row.get("top_n")) or 0,
               _as_int(row.get("max_hold_days")) or 0)
        ranked.append((key, row))
    ranked.sort(key=lambda item: item[0])
    picked = [row for _, row in ranked]
    if top is not None and top > 0:
        picked = picked[:int(top)]
    return [dict(row) for row in picked]


def _fmt_int(value) -> str:
    number = _as_int(value)
    return "-" if number is None else str(number)


def format_row(row: dict) -> str:
    """`m=5 t=3 h=0 ret=+29.88 excess=+18.27 dd=26.58 trades=60`。"""
    return (f"m={row.get('max_stocks')} t={row.get('top_n')} "
            f"h={row.get('max_hold_days')} "
            f"ret={_fmt_num(row.get('total_return'), signed=True)} "
            f"excess={_fmt_num(row.get('excess_return'), signed=True)} "
            f"dd={_fmt_abs(row.get('max_drawdown'))} "
            f"trades={_fmt_int(row.get('total_trades'))}")


def format_exit_reasons(reasons) -> str:
    """`{"止盈": 2, "止损": 1}` → `止损:1|止盈:2`；空/脏值 → 空串。

    排序键转成 str 再比，避免混进非字符串键时 `TypeError`。
    """
    if not isinstance(reasons, dict) or not reasons:
        return ""
    return "|".join(f"{key}:{reasons[key]}" for key in sorted(reasons, key=str))


def _csv_row(row: dict) -> dict:
    """按 CSV 契约挑列；`exit_reasons` 从 dict 拍平成 `k:v|k:v`。

    键必须与 `CSV_FIELDS` 一一对应：`DictWriter` 对缺键会静默写空串，列数虽然
    对得上、值却永远丢失。`breakeven_trades` 的 0 原样传下去（写 `0`，不是空）。
    """
    return {
        "max_stocks": row.get("max_stocks"),
        "top_n": row.get("top_n"),
        "max_hold_days": row.get("max_hold_days"),
        "total_return": row.get("total_return"),
        "excess_return": row.get("excess_return"),
        "max_drawdown": row.get("max_drawdown"),
        "win_rate": row.get("win_rate"),
        "profit_factor": row.get("profit_factor"),
        "total_trades": row.get("total_trades"),
        "breakeven_trades": row.get("breakeven_trades"),
        "exit_reasons": format_exit_reasons(row.get("exit_reasons")),
    }


# ── 引擎调用点 ──────────────────────────────────────────────────────────────

# 同一张网格里各格只改风控/换仓参数，`universe` 是同一份 —— 记下「已经进过
# 快照的 codes 批次」，整张网格就只查一次 `$in`（默认 8 格，多轴也不过几十格）。
# 键用 tuple（list 不可哈希）；顺序即 universe 顺序，顺序不同算不同批次，最坏
# 情况是多查一次，不会出错。
_preloaded_batches: set[tuple[str, ...]] = set()


def _reset_preload_cache() -> None:
    """清空「已预载批次」记录；每次 `main()` 开跑前调用一次。

    这个集合是进程级的，快照却是 `metrics_store.reset_metrics_cache()` 说清就清
    的：不清集合，同一进程里第二次调 `main()`（脚本内复用、单测连跑）就会以为
    「这批早预载过了」，整段回测退回按需缓存 —— 正好是这次要消灭的 miss。
    """
    _preloaded_batches.clear()


def _preload_metrics(codes) -> dict:
    """把本格 universe 的资金流历史行一次取进 `metrics_store` 的池快照。

    延迟 import 的理由同 `_run_cell()`：`--help`、参数校验和纯函数测试都不该
    因为多了预载入口去拉起引擎侧模块。`preload()` 自己承诺不抛（Mongo 不可用
    或查询异常都返回全 0），但预载只是**加速手段**，这里再兜一层：任何异常都
    退回按需缓存，绝不让一格回测因为「省时间的那步」失败。
    """
    from backend.engine import metrics_store

    try:
        result = metrics_store.preload(PRELOAD_KIND, codes)
    except Exception as exc:                    # noqa: BLE001 - 预载失败不影响结果
        logger.debug("指标预载失败，退回按需缓存：%s", exc)
        return {"codes": 0, "rows": 0}
    logger.debug("指标预载完成：%r", result)
    return result


def _run_cell(config: dict, task_id: str) -> dict:
    """唯一的引擎入口：先把本格 universe 预载进快照，再构造引擎并跑。

    延迟 import 只为让测试能在这一层打桩、`--help` 不拉引擎依赖；真正的不变量是
    「预载在 `BacktestEngine(config)` 之前」：放在这一层（而不是 `main()` 的循环
    外）它贴着引擎构造点，任何一次构造之前这格的 `universe` 都已在快照里，以后
    有人绕开 `main()` 直接调 `_run_cell()` 也成立。各格共用同一批 codes，去重后
    整张网格仍只预载一次（`--limit` / `--sample-*` 在 `main()` 里已经落到
    `base_config["universe"]`，这里拿到的就是实际要跑的那批）。
    """
    from backend.engine.backtest import BacktestEngine

    universe = [str(code) for code in (config.get("universe") or ())]
    batch = tuple(universe)
    if universe and batch not in _preloaded_batches:
        # 先记再查：预载失败也不该在后面每一格里重试（每次都要等一次连接超时）。
        _preloaded_batches.add(batch)
        result = _preload_metrics(universe) or {}
        logger.info("指标预载 %s：codes=%s rows=%s", PRELOAD_KIND,
                    result.get("codes"), result.get("rows"))

    return BacktestEngine(config).run(task_id)


# ── CLI ─────────────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.backtest_sweep",
        description=("回测参数网格 sweep：按 max_stocks × top_n × max_hold_days "
                     "逐格回测，汇总收益/回撤并按收益排序。"),
        epilog=("示例：python -m backend.scripts.backtest_sweep --codes-file codes.txt "
                "--max-stocks 3,5 --top-n 2,3 --hold-days 0,5 --csv sweep.csv"),
    )
    parser.add_argument("--codes-file", required=True, metavar="PATH",
                        help="代码清单：每行一个代码，跳过空行与 # 注释（必填）")
    parser.add_argument("--filter-type", default="all",
                        help=f"标的类型过滤：{'/'.join(FILTER_TYPES)}（默认 all）")
    parser.add_argument("--start", default=DEFAULT_START, metavar="YYYY-MM-DD",
                        help=f"回测起始日（默认 {DEFAULT_START}）")
    parser.add_argument("--end", default=DEFAULT_END, metavar="YYYY-MM-DD",
                        help=f"回测结束日（默认 {DEFAULT_END}）")
    parser.add_argument("--cash", type=float, default=DEFAULT_CASH,
                        help=f"初始资金（默认 {DEFAULT_CASH:.0f}）")
    parser.add_argument("--max-stocks", default=DEFAULT_MAX_STOCKS, metavar="LIST",
                        help=f"风控上限网格，逗号分隔（默认 {DEFAULT_MAX_STOCKS}）")
    parser.add_argument("--top-n", default=DEFAULT_TOP_N, metavar="LIST",
                        help=f"每日最多持仓只数网格，逗号分隔（默认 {DEFAULT_TOP_N}）")
    parser.add_argument("--hold-days", default=DEFAULT_HOLD_DAYS, metavar="LIST",
                        help=(f"rotation.max_hold_days 网格，逗号分隔，0 = 关闭"
                              f"（默认 {DEFAULT_HOLD_DAYS}）"))
    parser.add_argument("--json", dest="json_path", default=None, metavar="PATH",
                        help="把 rows/config 另写一份 JSON（父目录自动创建）")
    parser.add_argument("--csv", dest="csv_path", default=None, metavar="PATH",
                        help="把 rows 写成 CSV（固定 11 列，父目录自动创建）")
    parser.add_argument("--limit", type=int, default=0, metavar="N",
                        help=("过滤（及抽样前的排序）后只跑前 N 个代码，便于冒烟"
                              "（0 = 不截断）。注意：截的是清单文件序，"
                              "这不是抽样器；做确定性抽样请用 --sample-size"))
    parser.add_argument("--sample-size", type=int, default=DEFAULT_SAMPLE_SIZE,
                        metavar="N",
                        help=(f"从清单里确定性抽 N 个代码（默认 {DEFAULT_SAMPLE_SIZE}"
                              " = 不抽样，用完整清单）。流程：filter_by_type → "
                              "sorted → --limit（若给）→ random.Random(seed).sample"
                              " → sorted；同 seed + 同清单 + 同 filter = 同 universe"))
    parser.add_argument("--sample-seed", type=int, default=DEFAULT_SAMPLE_SEED,
                        metavar="S",
                        help=(f"抽样随机种子（默认 {DEFAULT_SAMPLE_SEED}），"
                              "仅在 --sample-size > 0 时生效；同 seed 可复现同一 universe"))
    parser.add_argument("--prefetch-write", action="store_true",
                        help=("允许引擎联网补 K 线并写库。默认关闭：实验不能改"
                              "实验数据（prefetch_write=False，缺的 K 线不联网、"
                              "不写库）；确实需要先补数时才显式打开"))
    parser.add_argument("--quiet", action="store_true",
                        help="日志压到 WARNING（逐格结果与排名照常打印）")
    return parser


def _fail(message: str) -> int:
    """致命错误：stderr + 退出码 2（参数/清单/空网格/写文件都走这里）。"""
    print(f"错误：{message}", file=sys.stderr)
    return 2


def _validate_args(args) -> str | None:
    """标量参数的语义校验，返回错误文本；None 表示通过。

    不用 argparse 的 `choices` / 自定义 type：那会抛 `SystemExit`，而 `main()`
    的契约是**返回**退出码，调用方（测试、脚本）拿到的应该是一个 int。
    """
    filter_type = str(args.filter_type).strip()
    if filter_type not in FILTER_TYPES:
        return (f"--filter-type 只能是 {'/'.join(FILTER_TYPES)}，"
                f"收到 {args.filter_type!r}")
    if args.limit < 0:
        return f"--limit 不能为负，收到 {args.limit}"
    if args.sample_size < 0:
        return f"--sample-size 不能为负，收到 {args.sample_size}"
    if not args.cash > 0:
        return f"--cash 必须 > 0，收到 {args.cash!r}"
    for label, value in (("--start", args.start), ("--end", args.end)):
        text = str(value).strip()
        if not _DATE_RE.match(text):
            return f"{label} 需要 YYYY-MM-DD，收到 {value!r}"
        try:
            datetime.strptime(text, "%Y-%m-%d")
        except ValueError:
            return f"{label} 不是合法日期：{value!r}"
    if str(args.start).strip() > str(args.end).strip():
        return f"--start {args.start} 晚于 --end {args.end}"
    return None


def _parse_axes(args):
    """解析三条逗号列表并校验范围，返回 `(axes, error)`。

    范围放在这里而不是 `parse_int_list`：三个轴的范围语义不同
    （max_stocks/top_n ≥ 1，hold_days 允许 0 = 关闭），纯解析函数不该知道。
    """
    axes: dict[str, list[int]] = {}
    for label, attr in AXIS_OPTIONS:
        try:
            axes[attr] = parse_int_list(getattr(args, attr))
        except ValueError as exc:
            return None, f"{label} 需要逗号分隔的整数（{exc}）"

    if any(value < 1 for value in axes["max_stocks"]):
        return None, "--max-stocks 的每个值都必须 ≥ 1"
    if any(value < 1 for value in axes["top_n"]):
        return None, "--top-n 的每个值都必须 ≥ 1"
    if any(value < 0 for value in axes["hold_days"]):
        return None, "--hold-days 的每个值都必须 ≥ 0（0 = 关闭）"
    return axes, None


def _ensure_parent(path: str) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)


def _write_json(path: str, payload: dict) -> None:
    _ensure_parent(path)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def _write_csv(path: str, rows) -> None:
    _ensure_parent(path)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(CSV_FIELDS),
                                extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow(_csv_row(row))


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse 自己已经打过 usage/错误：`--help` 是 0，缺必填项/类型错误是 2。
        return 0 if not exc.code else 2
    logging.basicConfig(level=logging.WARNING if args.quiet else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    problem = _validate_args(args)
    if problem is not None:
        return _fail(problem)

    axes, problem = _parse_axes(args)
    if problem is not None:
        return _fail(problem)

    cells = build_cells(axes["max_stocks"], axes["top_n"], axes["hold_days"])
    if not cells:
        return _fail("网格为空：--max-stocks / --top-n / --hold-days 至少各给一个值")

    filter_type = str(args.filter_type).strip()
    start = str(args.start).strip()
    end = str(args.end).strip()

    try:
        codes = read_codes_file(args.codes_file)
    except OSError as exc:
        return _fail(f"读不了 --codes-file {args.codes_file}：{exc}")
    if not codes:
        return _fail(f"--codes-file {args.codes_file} 里没有可用代码")

    try:
        codes = filter_by_type(codes, filter_type)
    except ValueError as exc:                       # 理论上已被 _validate_args 挡住
        return _fail(str(exc))
    if not codes:
        return _fail(f"--filter-type {filter_type} 过滤后没有可用代码")

    # 顺序（模块 docstring / --help 里是同一份契约）：
    #   filter_by_type → sorted（仅抽样路径）→ --limit（若给）→ sample_codes
    # 抽样时必须先排序再截断：否则抽样池仍由文件序决定，`--limit` 的偏差会从
    # 「先截谁」重新漏回来。`--sample-size` 未启用时保持旧语义：文件序截断、
    # universe 不排序，既有调用方的输出不因新参数而改变。
    if args.limit and not args.sample_size and not args.quiet:
        # 已通过参数校验、清单读取与过滤，即将真正开跑时才提醒。
        print(SAMPLE_LIMIT_WARNING, file=sys.stderr)

    if args.sample_size > 0:
        pool = sorted(codes)
        if args.limit:
            pool = pool[:args.limit]
        codes = sample_codes(pool, args.sample_size, args.sample_seed)
    elif args.limit:
        codes = codes[:args.limit]

    base_config = {
        "universe": list(codes),
        "start_date": start,
        "end_date": end,
        "initial_cash": float(args.cash),
        # 默认只读：实验不能改实验数据（缺的 K 线不联网、不写库）。显式
        # `--prefetch-write` 才会打开；格子配置只覆盖网格轴，不动这个键。
        "prefetch_write": bool(args.prefetch_write),
    }
    report_config = {
        "universe": list(codes),
        "start_date": start,
        "end_date": end,
        "initial_cash": float(args.cash),
        "prefetch_write": bool(args.prefetch_write),
        "max_stocks": sorted(axes["max_stocks"]),
        "top_n": sorted(axes["top_n"]),
        "max_hold_days": sorted(axes["hold_days"]),
        "filter_type": filter_type,
        "limit": int(args.limit),
        "sample_size": int(args.sample_size),
        "sample_seed": int(args.sample_seed),
    }

    # 「一张网格 = 一次 main()」：去重集合跟着一次运行走（原因见 _reset_preload_cache）。
    _reset_preload_cache()

    rows: list[dict] = []
    failed = 0
    for cell in cells:
        config = build_cell_config(cell, base_config)
        task_id = cell_task_id(cell)
        try:
            result = _run_cell(config, task_id)
        except Exception as exc:            # noqa: BLE001 - 单格失败不该中断整张网格
            failed += 1
            detail = f"回测引擎异常：{exc}"
            print(f"错误：格子 {task_id} {detail}", file=sys.stderr)
            logger.debug("格子 %s 异常详情", task_id, exc_info=True)
            row = row_from_metrics(cell, None, status="error", error=detail)
        else:
            if not isinstance(result, dict):
                failed += 1
                detail = f"回测引擎返回了 {type(result).__name__}，不是 dict"
                print(f"错误：格子 {task_id} {detail}", file=sys.stderr)
                row = row_from_metrics(cell, None, status="error", error=detail)
            elif result.get("status") != "done":
                failed += 1
                status = result.get("status")
                detail = (str(result.get("error") or "").strip()
                          or "（引擎未给出错误信息）")
                print(f"错误：格子 {task_id} 回测未完成（status={status!r}）：{detail}",
                      file=sys.stderr)
                row = row_from_metrics(cell, result.get("metrics"),
                                       status=status, error=detail)
            else:
                row = row_from_metrics(cell, result.get("metrics"))

        rows.append(row)
        print(format_row(row))
        logger.info("格子 %s 完成：status=%s", task_id, row.get("status"))

    ranked = summarize(rows, DEFAULT_TOP)
    print()
    print(f"top {len(ranked)} by total_return:")
    for index, row in enumerate(ranked, 1):
        print(f"{index}. {format_row(row)}")

    if args.json_path is not None:
        payload = {"rows": rows, "config": report_config}
        try:
            _write_json(args.json_path, payload)
        except OSError as exc:
            return _fail(f"写不了 --json {args.json_path}：{exc}")

    if args.csv_path is not None:
        try:
            _write_csv(args.csv_path, rows)
        except OSError as exc:
            return _fail(f"写不了 --csv {args.csv_path}：{exc}")

    logger.info("sweep 完成：cells=%d failed=%d", len(rows), failed)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
