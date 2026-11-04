"""回测性能基准：量化「因子向量化 / 指标缓存」这类优化的真实收益。

为什么需要它
-----------
一次 60 只 × 全年的回测要几十秒，改完缓存/向量化后「快了没有、快了多少」过去
只能靠体感；更麻烦的是，缓存改错会让回测结果悄悄漂移 —— 快是快了，收益从
+19.76% 变成 +18.31%，比没优化更糟。本脚本把这两件事压进同一条命令：同一份
config 连跑 N 次，逐次记 wall time、收益、成交笔数、`evaluate_symbol` 调用次数
与缓存命中，并能直接对照一份旧结果 JSON。

验收口径
--------
**收益与成交笔数必须逐位不变**（`ret_match` / `trades_match`），wall time 只作为
「快了多少」的读数。基线（容器内、60 只 × 2025 全年、top_n=3 / max_stocks=5 /
10 万）：wall 37.0s、1342 次 evaluate_symbol、+19.76% / 16 笔。

口径说明：`evals` 取 `cache_stats()` 的 `eval_hit + eval_miss` ——
`qbot_strategies.evaluate_symbol` 对每次调用必记且只记一个计数，两者之和就是
真实的调用次数，正好对上「1342 次 evaluate_symbol」这个基线口径。

分层
----
- `load_codes` / `summarize_runs` / `compare_with_baseline` / `render` 是纯函数：
  不触库、不 import 回测引擎，单测直接调；
- 引擎与 `qbot_strategies` 只在 `_run_backtest()` / `_reset_runtime_caches()` /
  `_read_cache_stats()` 里延迟 import —— `--help`、参数校验、纯函数测试都不会把
  pandas/akshare 那一串重依赖拉起来，测试只需打桩这几个入口。快照预载
  `_preload_metrics()` 同样延迟 import，且**在计时循环之外**调用一次（见其
  docstring）：`wall_s` 只包住 `BacktestEngine.run()`，预载不能混进基准时间；
- 代码清单复用 `backtest_pool.read_codes_file`，config 复用
  `backtest_repeat.build_config`（其字段与 `backtest_pool.py:514-521` 逐字段一致），
  保证「基准脚本跑的就是正式回测的口径」，不复制实现。

跑法
----
    python -m backend.scripts.backtest_benchmark --codes-file codes.txt
    python -m backend.scripts.backtest_benchmark --codes-file codes.txt --repeat 3
    python -m backend.scripts.backtest_benchmark --codes-file codes.txt \\
        --baseline-json old.json --json new.json
    python -m backend.scripts.backtest_benchmark --codes-file codes.txt --profile

输出
----
    codes=60 window=2025-01-01..2025-12-31 cash=100000 top_n=3 max_stocks=5 repeat=2
    run1 wall=37.02s ret=+19.76% trades=16 evals=1342 ms/eval=27.6 bars_hit=3 price_hit=5
    run2 wall=36.98s ret=+19.76% trades=16 evals=1342 ms/eval=27.6 bars_hit=3 price_hit=5
    mean wall=37.00s min=36.98s max=37.02s runs=2
    ret=+19.76% trades=16 evals=1342 ms/eval=27.6
    基线 wall_delta=-1.25% ret_match=True trades_match=True

`--quiet` 只打印最后三行（均值 / 指标 / 基线），与上面三行逐字一致。

退出码：0 正常；1 引擎异常或 status != "done"；2 参数、代码清单、基线或输出
文件错误（一律 stderr 一行，不抛栈）。基线不符**不改**退出码 —— 那是验收读数，
不是运行失败；要卡住验收就看 `ret_match`/`trades_match`（也写进 `--json`）。
"""
from __future__ import annotations

import argparse
import io
import json
import logging
import os
import re
import sys
import time
from datetime import datetime

from backend.scripts.backtest_pool import CACHE_STAT_KEYS, PRELOAD_KIND, read_codes_file
from backend.scripts.backtest_repeat import build_config

logger = logging.getLogger(__name__)

# 基线口径的默认值（见模块 docstring）：60 只 × 2025 全年、top_n=3、max_stocks=5、10 万。
DEFAULT_LIMIT = 60
DEFAULT_START = "2025-01-01"
DEFAULT_END = "2025-12-31"
DEFAULT_TOP_N = 3
DEFAULT_MAX_STOCKS = 5
DEFAULT_CASH = 100_000.0
DEFAULT_REPEAT = 1

# cProfile 打印的条数；任务号前缀（与 backtest_pool 的 `pool-` 一样只用 ASCII）。
PROFILE_ROWS = 15
TASK_PREFIX = "bench"

# 汇总里恒为三行的尾部：均值行 / 指标行 / 基线行。`--quiet` 直接取这三行。
QUIET_TAIL_LINES = 3

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class BenchError(Exception):
    """单次回测没有产出可用结果：返回非 dict，或 status != "done"。"""


class BaselineError(Exception):
    """基线 JSON 读不了 / 不是合法 JSON / 顶层不是对象。"""


# ── 小工具 ──────────────────────────────────────────────────────────────────

def _cell(value) -> str:
    """转字符串并去空白；None 变空串（不写 "None"）。"""
    return "" if value is None else str(value).strip()


def _as_float(value):
    """转 float；None / bool / 不可转一律 None（统计口径不为 True 编数）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _as_int(value):
    """转 int，兼容 "16" / 16.0；None / bool / 脏值返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


def _cache_count(stats, key: str) -> int:
    """取一个缓存计数：缺键、非 int（含 bool）都按 0。

    统计只是诊断信息，脏值不该让 CLI 崩掉；`bool` 虽然是 `int` 子类，但
    `True` 当成 1 条命中没有意义，这里一并按 0。
    """
    value = stats.get(key) if isinstance(stats, dict) else None
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _normalize_cache_stats(stats) -> dict[str, int]:
    """把 `cache_stats()` 的返回值归一成固定六键，供打印与 JSON 共用。"""
    return {key: _cache_count(stats, key) for key in CACHE_STAT_KEYS}


def _eval_count(stats) -> int:
    """一次运行里 `evaluate_symbol` 的调用次数 = eval_hit + eval_miss。"""
    return _cache_count(stats, "eval_hit") + _cache_count(stats, "eval_miss")


def _ms_per_eval(wall_s, evals) -> float | None:
    """每次 evaluate_symbol 的平均墙钟毫秒；没有 eval 就没有这个指标。"""
    wall = _as_float(wall_s)
    count = _as_int(evals)
    if wall is None or not count or count <= 0:
        return None
    return round(wall * 1000.0 / count, 1)


def _fmt_wall(value) -> str:
    number = _as_float(value)
    return "-" if number is None else f"{number:.2f}s"


def _fmt_pct(value) -> str:
    """带符号百分数：`+19.76%` / `-3.20%`；缺值写 `-`。"""
    number = _as_float(value)
    return "-" if number is None else f"{number:+.2f}%"


def _fmt_int(value) -> str:
    number = _as_int(value)
    return "-" if number is None else str(number)


def _fmt_ms(value) -> str:
    number = _as_float(value)
    return "-" if number is None else f"{number:.1f}"


def _fmt_bool(value) -> str:
    """三态：True / False / `-`（基线缺键时是 None，不能写成 False）。"""
    if value is None:
        return "-"
    return "True" if value else "False"


# ── 纯函数：读清单 / 汇总 / 比对 / 渲染 ─────────────────────────────────────

def load_codes(path: str, limit: int = DEFAULT_LIMIT) -> list[str]:
    """读代码清单并截断到 `limit` 只（`limit <= 0` 表示不截断）。

    薄封装 `backtest_pool.read_codes_file`：那套「每行一个、跳过空行与 `#`
    注释、`utf-8-sig` 兼容 Excel BOM、保留原顺序与重复项」的口径已经在正式
    回测里用了很久，基准脚本必须跑同一份清单。文件不存在时 `FileNotFoundError`
    原样抛出（OSError），由 CLI 转成退出码 2。
    """
    codes = read_codes_file(path)
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        raise ValueError(f"limit 必须是整数，收到 {limit!r}") from None
    if limit < 0:
        raise ValueError(f"limit 不能为负，收到 {limit}")
    return codes[:limit] if limit else codes


def summarize_runs(runs) -> dict:
    """把逐次运行的记录折成一份汇总。

    返回的键（也是 `--json` 里 `summary` 的键）：

    - `repeat`：有效运行次数；
    - `wall_s_mean` / `wall_s_min` / `wall_s_max`：wall time 的均值与极值（秒）；
    - `evals`：每次运行 `evaluate_symbol` 调用次数的均值（四舍五入到整数；
      正常情况下每次完全相同，均值就是那个数）；
    - `ms_per_eval`：`wall_s_mean * 1000 / evals`，即「一次评估摊到多少毫秒」，
      这是跨机器比优化收益时唯一可比的单位；
    - `total_return` / `total_trades`：**最后一次**运行的收益与笔数；
    - `cache_stats`：最后一次运行的六项命中的副本；
    - `runs`：归一化后的逐次记录。

    收益取最后一次而不是均值：两次运行一次 +19.76%、一次 +0.00% 时取均值
    会掩盖「结果不稳定」，而基线比对要的正是「现在这套代码跑出来是多少」。
    空输入返回全 None 的骨架而不抛错 —— CLI 保证至少跑 1 次，但纯函数不该
    假设调用方一定给了数据。
    """
    records = [item for item in (runs or ()) if isinstance(item, dict)]
    walls = [value for value in (_as_float(r.get("wall_s")) for r in records)
             if value is not None]
    evals = [value for value in (_as_int(r.get("evals")) for r in records)
             if value is not None]
    last = records[-1] if records else {}

    wall_mean = round(sum(walls) / len(walls), 3) if walls else None
    evals_mean = round(sum(evals) / len(evals), 3) if evals else None
    evals_count = int(round(evals_mean)) if evals_mean is not None else None

    return {
        "repeat": len(records),
        "wall_s_mean": wall_mean,
        "wall_s_min": round(min(walls), 3) if walls else None,
        "wall_s_max": round(max(walls), 3) if walls else None,
        "evals": evals_count,
        "ms_per_eval": _ms_per_eval(wall_mean, evals_count),
        "total_return": _as_float(last.get("total_return")),
        "total_trades": _as_int(last.get("total_trades")),
        "cache_stats": _normalize_cache_stats(last.get("cache_stats")),
        "runs": records,
    }


def _baseline_layers(baseline) -> list[dict]:
    """基线的取值层：优先 `summary` / `metrics` 子对象，最后兜底顶层。

    这样三种旧文件都能直接喂进来：本脚本自己的 `--json`（`summary`）、
    `backtest_pool.py` 的结果（`metrics`）、以及「只有一层标量」的简易 JSON。
    """
    base = baseline if isinstance(baseline, dict) else {}
    layers: list[dict] = []
    for key in ("summary", "metrics"):
        sub = base.get(key)
        if isinstance(sub, dict):
            layers.append(sub)
    layers.append(base)
    return layers


def _baseline_pick(layers, *names):
    """按层、按名字依次取第一个非 None 的值；都没有返回 None。"""
    for layer in layers:
        for name in names:
            if name in layer and layer[name] is not None:
                return layer[name]
    return None


def compare_with_baseline(current, baseline) -> dict:
    """当前汇总与旧结果对比。

    返回的键：

    - `wall_delta_pct`：`(当前 wall - 基线 wall) / 基线 wall * 100`，负数是变快。
      基线缺 wall（或基线 wall 为 0，除不了）时为 None；
    - `ret_match` / `trades_match`：**逐位相等**才算 True（`19.76` 与 `19.7601`
      是 False）。任一侧缺值时为 None —— 「没拿到」不等于「不一样」，更不等于
      「一样」，三态比猜一个更安全；
    - `baseline_wall_s` / `baseline_total_return` / `baseline_total_trades` /
      `wall_delta_s`：把基线读数一并带出来，报告里不用再翻旧文件。

    收益/笔数的比较刻意不用浮点容差：验收口径就是「逐位不变」，`math.isclose`
    那种 1e-9 容差正是在放过「差一点点」的漂移。
    """
    cur = current if isinstance(current, dict) else {}
    layers = _baseline_layers(baseline)

    cur_wall = _as_float(_baseline_pick([cur], "wall_s", "wall_s_mean"))
    cur_ret = _as_float(_baseline_pick([cur], "total_return"))
    cur_trades = _as_int(_baseline_pick([cur], "total_trades", "trade_count"))

    base_wall = _as_float(_baseline_pick(layers, "wall_s", "wall_s_mean"))
    base_ret = _as_float(_baseline_pick(layers, "total_return"))
    base_trades = _as_int(_baseline_pick(layers, "total_trades", "trade_count"))

    delta_pct = None
    if cur_wall is not None and base_wall:
        # `+ 0.0` 把 -0.0 归一成 0.0：否则会打出「快了 -0.00%」这种自相矛盾的行。
        delta_pct = round((cur_wall - base_wall) * 100.0 / base_wall, 2) + 0.0

    return {
        "wall_delta_pct": delta_pct,
        "ret_match": (None if cur_ret is None or base_ret is None
                      else cur_ret == base_ret),
        "trades_match": (None if cur_trades is None or base_trades is None
                         else cur_trades == base_trades),
        "wall_delta_s": (round(cur_wall - base_wall, 3)
                         if cur_wall is not None and base_wall is not None else None),
        "baseline_wall_s": base_wall,
        "baseline_total_return": base_ret,
        "baseline_total_trades": base_trades,
    }


def format_run_line(run: dict) -> str:
    """单次运行一行：
    `run1 wall=37.02s ret=+19.76% trades=16 evals=1342 ms/eval=27.6 bars_hit=3 price_hit=5`
    """
    record = run if isinstance(run, dict) else {}
    stats = record.get("cache_stats")
    return (
        f"run{_fmt_int(record.get('run'))} "
        f"wall={_fmt_wall(record.get('wall_s'))} "
        f"ret={_fmt_pct(record.get('total_return'))} "
        f"trades={_fmt_int(record.get('total_trades'))} "
        f"evals={_fmt_int(record.get('evals'))} "
        f"ms/eval={_fmt_ms(record.get('ms_per_eval'))} "
        f"bars_hit={_cache_count(stats, 'bars_hit')} "
        f"price_hit={_cache_count(stats, 'price_hit')}"
    )


def _baseline_line(summary: dict, baseline) -> str:
    """基线行：没给基线也要占一行（`--quiet` 的「最后三行」才是固定三行）。"""
    if baseline is None:
        return "基线 未提供（--baseline-json PATH 可对照旧结果）"
    compared = compare_with_baseline(summary, baseline)
    return (
        f"基线 wall_delta={_fmt_pct(compared['wall_delta_pct'])} "
        f"ret_match={_fmt_bool(compared['ret_match'])} "
        f"trades_match={_fmt_bool(compared['trades_match'])}"
    )


def render(summary, baseline=None) -> str:
    """渲染完整报告：逐次运行 + 固定三行尾部（均值 / 指标 / 基线）。

    尾部恒为三行，`--quiet` 直接取 `splitlines()[-3:]` —— 少一次「哪几行算汇总」
    的判断，也保证 quiet 的输出与非 quiet 的最后三行逐字一致。任何缺值都渲染成
    `-`，不抛异常：报告本身不该因为一个指标缺失而让整轮基准失败。
    """
    data = summary if isinstance(summary, dict) else {}
    runs = data.get("runs")
    lines = [format_run_line(run) for run in (runs or ()) if isinstance(run, dict)]
    lines.append(
        f"mean wall={_fmt_wall(data.get('wall_s_mean'))} "
        f"min={_fmt_wall(data.get('wall_s_min'))} "
        f"max={_fmt_wall(data.get('wall_s_max'))} "
        f"runs={_fmt_int(data.get('repeat'))}")
    lines.append(
        f"ret={_fmt_pct(data.get('total_return'))} "
        f"trades={_fmt_int(data.get('total_trades'))} "
        f"evals={_fmt_int(data.get('evals'))} "
        f"ms/eval={_fmt_ms(data.get('ms_per_eval'))}")
    lines.append(_baseline_line(data, baseline))
    return "\n".join(lines)


# ── 引擎调用点 ──────────────────────────────────────────────────────────────

def _preload_metrics(codes) -> dict:
    """把本次运行的 universe 一次取进 `metrics_store` 的池快照（资金流历史行）。

    调用点在 `main()` 的计时循环**之前**，不是 `_run_backtest()` 里面：本脚本的
    `wall_s` 只包住 `BacktestEngine.run()`（口径见 `_run_record()`），一次
    `find($in)` 塞进 run1 会让「快了没有」的读数失真；`--repeat` 各轮共用同一份
    config/universe，循环外调一次正好满足「只预载一次」。

    延迟 import 的理由同 `_run_backtest()`：纯函数测试不该多拉起引擎侧模块。
    `preload()` 自己承诺不抛（Mongo 不可用或查询异常都返回全 0），但预载只是
    **加速手段**，这里再兜一层：任何异常都退回按需缓存，绝不让基准跑黄。
    """
    from backend.engine import metrics_store

    try:
        result = metrics_store.preload(PRELOAD_KIND, codes)
    except Exception as exc:                    # noqa: BLE001 - 预载失败不影响结果
        logger.debug("指标预载失败，退回按需缓存：%s", exc)
        return {"codes": 0, "rows": 0}
    logger.debug("指标预载完成：%r", result)
    return result


def _run_backtest(config: dict, task_id: str) -> dict:
    """唯一的引擎入口：延迟 import，测试在这一层打桩就不用碰 Mongo/行情库。"""
    from backend.engine.backtest import BacktestEngine

    return BacktestEngine(config).run(task_id)


def _reset_runtime_caches() -> dict:
    """清零进程内缓存与命中计数（跨 run 的计数必须从零开始，否则混在一起）。

    延迟 import 的理由同 `_run_backtest()`：`--help` / 参数校验 / 纯函数测试
    都不该拉起 `qbot_strategies` 及其依赖。
    """
    from backend.engine import qbot_strategies

    return qbot_strategies.reset_runtime_caches()


def _read_cache_stats() -> dict:
    """读本次运行的缓存计数（`cache_stats()` 返回的是副本）。"""
    from backend.engine import qbot_strategies

    return qbot_strategies.cache_stats()


def _run_record(index: int, task_id: str, result, wall_s, stats) -> dict:
    """把引擎返回值折成一条 run 记录；契约不符抛 `BenchError`。

    `wall_s` 只包住 `BacktestEngine.run()`：reset 是准备动作、读统计是收尾，
    把它们算进基准时间会让「优化收益」被固定开销稀释。
    """
    if not isinstance(result, dict):
        raise BenchError(f"回测引擎返回了 {type(result).__name__}，不是 dict")
    status = result.get("status")
    if status != "done":
        detail = _cell(result.get("error")) or "（引擎未给出错误信息）"
        raise BenchError(f"回测未完成（status={status!r}）：{detail}")

    metrics = result.get("metrics")
    if not isinstance(metrics, dict):
        metrics = {}
    evals = _eval_count(stats)
    return {
        "run": index,
        "task_id": task_id,
        "wall_s": round(float(wall_s), 3),
        "total_return": _as_float(metrics.get("total_return")),
        "total_trades": _as_int(metrics.get("total_trades",
                                            metrics.get("trade_count"))),
        "evals": evals,
        "ms_per_eval": _ms_per_eval(wall_s, evals),
        "cache_stats": _normalize_cache_stats(stats),
    }


def _profile_text(profiler, limit: int = PROFILE_ROWS) -> str:
    """cProfile 统计文本（按 cumulative 排序，默认只打前 15 条）。"""
    import pstats

    stream = io.StringIO()
    pstats.Stats(profiler, stream=stream).sort_stats("cumulative").print_stats(limit)
    return stream.getvalue().rstrip()


# ── CLI ─────────────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.backtest_benchmark",
        description="回测性能基准：重复跑同一份配置，记录 wall time / 收益 / 笔数 / "
                    "evaluate_symbol 次数，可与旧结果 JSON 对照。",
        epilog=("示例：python -m backend.scripts.backtest_benchmark "
                "--codes-file codes.txt --repeat 3 --baseline-json old.json"),
    )
    parser.add_argument("--codes-file", required=True, metavar="PATH",
                        help="代码清单：每行一个代码，跳过空行与 # 注释（必填）")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, metavar="N",
                        help=f"最多取清单前 N 只，0 = 不截断（默认 {DEFAULT_LIMIT}）")
    parser.add_argument("--start", default=DEFAULT_START, metavar="YYYY-MM-DD",
                        help=f"回测起始日（默认 {DEFAULT_START}）")
    parser.add_argument("--end", default=DEFAULT_END, metavar="YYYY-MM-DD",
                        help=f"回测结束日（默认 {DEFAULT_END}）")
    parser.add_argument("--top-n", type=int, default=DEFAULT_TOP_N, metavar="N",
                        help=f"每日最多持仓只数，传给引擎 top_n（默认 {DEFAULT_TOP_N}）")
    parser.add_argument("--max-stocks", type=int, default=DEFAULT_MAX_STOCKS, metavar="N",
                        help=("风控上限，传给 risk_overrides.max_stocks"
                              f"（默认 {DEFAULT_MAX_STOCKS}）"))
    parser.add_argument("--cash", type=float, default=DEFAULT_CASH,
                        help=f"初始资金（默认 {DEFAULT_CASH:.0f}）")
    parser.add_argument("--repeat", type=int, default=DEFAULT_REPEAT, metavar="N",
                        help=f"重复次数，必须 ≥ 1（默认 {DEFAULT_REPEAT}）")
    parser.add_argument("--profile", action="store_true",
                        help=("用 cProfile 剖析回测循环，打印累计耗时前 "
                              f"{PROFILE_ROWS} 条（--quiet 时改走 stderr，"
                              "以保证 stdout 只有最后三行）"))
    parser.add_argument("--baseline-json", dest="baseline_json", default=None,
                        metavar="PATH",
                        help="旧结果 JSON（本脚本的 --json 或 backtest_pool 输出），"
                             "用于输出 wall_delta_pct / ret_match / trades_match")
    parser.add_argument("--json", dest="json_path", default=None, metavar="PATH",
                        help="把完整报告另写一份 JSON（父目录自动创建）")
    parser.add_argument("--quiet", action="store_true",
                        help="只打印最后三行（均值 / 指标 / 基线）")
    return parser


def _fail(message: str) -> int:
    """致命错误：stderr + 退出码 2（参数/清单/基线/输出文件都走这里）。"""
    print(f"错误：{message}", file=sys.stderr)
    return 2


def _validate_args(args) -> str | None:
    """语义校验，返回错误文本；None 表示通过。

    不用 argparse 的 `choices` / 自定义 type：那会抛 `SystemExit`，而 `main()`
    的契约是**返回**退出码，调用方（测试、脚本）拿到的应该是一个 int。
    """
    if args.limit < 0:
        return f"--limit 不能为负，收到 {args.limit}"
    if args.repeat < 1:
        return f"--repeat 必须 ≥ 1，收到 {args.repeat}"
    if args.top_n < 1:
        return f"--top-n 必须 ≥ 1，收到 {args.top_n}"
    if args.max_stocks < 1:
        return f"--max-stocks 必须 ≥ 1，收到 {args.max_stocks}"
    if not args.cash > 0:
        return f"--cash 必须 > 0，收到 {args.cash!r}"
    for label, value in (("--start", args.start), ("--end", args.end)):
        text = _cell(value)
        if not _DATE_RE.match(text):
            return f"{label} 需要 YYYY-MM-DD，收到 {value!r}"
        try:
            datetime.strptime(text, "%Y-%m-%d")
        except ValueError:
            return f"{label} 不是合法日期：{value!r}"
    if _cell(args.start) > _cell(args.end):
        return f"--start {args.start} 晚于 --end {args.end}"
    return None


def _read_baseline(path: str) -> dict:
    """读旧结果 JSON；读不了 / 不是合法 JSON / 顶层不是对象都抛 `BaselineError`。

    非 dict 的基线是「喂错了文件」（比如把 orders 数组传进来），得当参数错误
    报出来，而不是静默算出一堆 None。
    """
    try:
        with open(path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except OSError as exc:
        raise BaselineError(f"读不了 --baseline-json {path}：{exc}") from exc
    except json.JSONDecodeError as exc:
        raise BaselineError(f"--baseline-json 不是合法 JSON：{path}（{exc}）") from exc
    if not isinstance(payload, dict):
        raise BaselineError(
            f"--baseline-json 顶层必须是 JSON 对象：{path}"
            f"（实际 {type(payload).__name__}）")
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse 自己已经打过 usage/错误：`--help` 是 0，缺必填项/类型错误是 2。
        # 转成返回值，`main(argv)` 的契约就始终是「返回 int」而不是抛异常。
        return 0 if not exc.code else 2
    logging.basicConfig(level=logging.WARNING if args.quiet else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    problem = _validate_args(args)
    if problem is not None:
        return _fail(problem)

    try:
        codes = load_codes(args.codes_file, args.limit)
    except OSError as exc:
        return _fail(f"读不了 --codes-file {args.codes_file}：{exc}")
    except ValueError as exc:
        return _fail(str(exc))
    if not codes:
        return _fail(f"--codes-file {args.codes_file} 里没有可用代码")

    baseline = None
    if args.baseline_json is not None:
        try:
            baseline = _read_baseline(args.baseline_json)
        except BaselineError as exc:
            return _fail(str(exc))

    config = build_config(
        codes,
        start=args.start,
        end=args.end,
        cash=args.cash,
        top_n=args.top_n,
        max_stocks=args.max_stocks,
    )

    if not args.quiet:
        print(f"codes={len(codes)} "
              f"window={config['start_date']}..{config['end_date']} "
              f"cash={config['initial_cash']:.0f} top_n={config['top_n']} "
              f"max_stocks={config['risk_overrides']['max_stocks']} "
              f"repeat={args.repeat}")

    # 快照预载：一次 `find($in)` 走循环外，`--repeat` 各轮共享这份 universe，
    # 所以只预载一次，run1 的 wall_s 也不含查库时间（口径见 _preload_metrics）。
    preload = _preload_metrics(list(config.get("universe") or ()))
    logger.info("指标预载 %s：codes=%s rows=%s", PRELOAD_KIND,
                preload.get("codes"), preload.get("rows"))

    profiler = None
    if args.profile:
        import cProfile

        profiler = cProfile.Profile()

    runs: list[dict] = []
    for index in range(1, args.repeat + 1):
        task_id = f"{TASK_PREFIX}-{index}"
        # 同进程里已经跑过上一轮：先清零，后面读到的才是这一轮的计数。
        _reset_runtime_caches()
        started = time.perf_counter()
        if profiler is not None:
            profiler.enable()
        try:
            result = _run_backtest(config, task_id)
        except Exception as exc:                  # noqa: BLE001 - 必须原样报出来
            print(f"错误：回测引擎异常（task_id={task_id}）：{exc}", file=sys.stderr)
            logger.debug("回测异常详情", exc_info=True)
            return 1
        finally:
            if profiler is not None:
                profiler.disable()
        wall_s = time.perf_counter() - started

        stats = _read_cache_stats()
        try:
            record = _run_record(index, task_id, result, wall_s, stats)
        except BenchError as exc:
            print(f"错误：{exc}（task_id={task_id}）", file=sys.stderr)
            return 1
        runs.append(record)
        if not args.quiet:
            print(format_run_line(record))
        logger.info("run%d 完成：wall=%.2fs evals=%s",
                    index, record["wall_s"], record["evals"])

    summary = summarize_runs(runs)
    report = render(summary, baseline)
    # 逐次运行的明细行在非 quiet 时已经边跑边打过了，这里只收尾。
    # 尾部恒为三行（均值 / 指标 / 基线），quiet 与非 quiet 的最后三行逐字一致。
    print("\n".join(report.splitlines()[-QUIET_TAIL_LINES:]))

    if profiler is not None:
        # quiet 时走 stderr：stdout 的「最后三行」契约不能被剖析输出打断。
        print(_profile_text(profiler), file=sys.stderr if args.quiet else sys.stdout)

    if args.json_path is not None:
        payload = {
            "config": config,
            "summary": summary,
            "baseline": (compare_with_baseline(summary, baseline)
                         if baseline is not None else None),
            "generated_at": datetime.now().isoformat(timespec="seconds"),
        }
        try:
            parent = os.path.dirname(args.json_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(args.json_path, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
        except OSError as exc:
            return _fail(f"写不了 --json {args.json_path}：{exc}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
