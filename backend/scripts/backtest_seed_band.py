"""随机排序种子噪声带：先量「抖动有多大」，再谈「某个配置是不是更好」。

为什么需要它
------------
`max_stocks=5` 的组合在一年窗口里只做十几二十笔交易，单窗口收益对「恰好选中哪几只」
极其敏感。第 28 轮实测：同一池子、同一规则、同一 ruler，只把排序从 score 换成随机
种子，y3 就从 +35.78% 掉到 +3.6~4.5%（32pp）。也就是说，之前那些「换配置后某窗口
差 3~5pp」的读数**全部落在噪声里**，只有先拿到分布，才能判断一个改动是否真的有效。

本脚本把同一配置在 K 个随机排序种子上重跑，输出每个窗口的
`mean / stdev / min / max`，并把每条明细落成 JSONL。判读方式：候选配置的四窗口读数
必须**落在基线种子分布内**才叫「没有变差」；要声称「变好」，改善幅度得显著大于 stdev。

口径
----
- 排序固定 `selection_rank="random"`：噪声带的意义是「随机选 5 只」的分布，不是别的；
- 其余全部沿用 `backtest_regime_ab.build_config`（同一窗口表、同一风控、同一闸门开关），
  所以分布与本项目的 A/B 读数可以直接比较；
- `prefetch_write=False`，只读；除 `--out` / `--log` 不写文件；
- 每次启动重建 `--out` / `--log`（与 A/B 脚本一致），**循环跑批必须每个批次一个 --out**。

用法
----
    python -m backend.scripts.backtest_seed_band \\
        --codes-file /app/data/pool_777.txt --windows y2,y3,ytd \\
        --seeds 11,12,13 --max-stocks 5 --cash 100000 \\
        --risk-override intraday_stops=true \\
        --out /app/data/band.jsonl
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time

from backend.engine.backtest import BacktestEngine
from backend.scripts.backtest_regime_ab import (
    WINDOW_NAMES,
    WINDOW_RANGES,
    RegimeAbError,
    _load_codes,
    build_config,
    build_record,
    parse_windows,
)

DEFAULT_SEEDS = "1,2,3"
DEFAULT_CASH = 100000.0
DEFAULT_TOP_N = 3
DEFAULT_MAX_STOCKS = 5
DEFAULT_OUT = "/app/data/seed_band.jsonl"
TASK_PREFIX = "band"

#: 汇总表列：窗口 + 样本数 + 收益/回撤的分布。`σ` 是样本标准差（n-1）。
BAND_HEADERS = ("win", "n", "ret_mean", "ret_sd", "ret_min", "ret_max",
                "dd_mean", "dd_sd")


class BandError(Exception):
    """参数/输入错误（rc 2）。"""


def parse_seeds(values) -> list[int]:
    """把 `1,2,3` 或列表解析成去重保序的正整数种子列表；非法值抛 `BandError`。"""
    if values is None:
        return []
    if isinstance(values, str):
        parts = [part.strip() for part in values.replace(";", ",").split(",")]
    else:
        parts = [str(item).strip() for item in values]
    seeds: list[int] = []
    for part in parts:
        if not part:
            continue
        try:
            seed = int(part)
        except (TypeError, ValueError):
            raise BandError(f"--seeds 只认整数，收到 {part!r}") from None
        if seed < 0:
            raise BandError(f"--seeds 必须 ≥ 0，收到 {seed}")
        if seed not in seeds:
            seeds.append(seed)
    if not seeds:
        raise BandError("--seeds 至少要有一个种子")
    return seeds


def band_config(codes, win: str, seed: int, *, cash: float = DEFAULT_CASH,
                top_n: int = DEFAULT_TOP_N, max_stocks: int = DEFAULT_MAX_STOCKS,
                extra_risk: dict | None = None, mode: str = "off"):
    """随机排序 + 指定种子的一格配置（其余口径全部来自 A/B 脚本）。"""
    return build_config(
        codes, win, mode, cash=cash, top_n=top_n, max_stocks=max_stocks,
        extra_risk=extra_risk, selection_rank="random", selection_seed=seed)


def run_band(codes, windows, seeds, *, cash: float = DEFAULT_CASH,
             top_n: int = DEFAULT_TOP_N, max_stocks: int = DEFAULT_MAX_STOCKS,
             extra_risk: dict | None = None, runner=None,
             on_record=None, mode: str = "off") -> list[dict]:
    """跑 `windows × seeds` 全部格子，返回明细记录（失败格是 `error_record` 形状）。

    `mode` 与 A/B 脚本同义（`off`/`on`，on = 打开大盘闸门）；
    `runner(config, task_id)` 可注入，默认调 `BacktestEngine`；单格异常不中断整批，
    与 A/B 脚本同口径（一条坏格只丢这一格）。
    """
    run = runner or (lambda config, task_id: BacktestEngine(config).run(task_id))
    records: list[dict] = []
    for win in windows:
        for seed in seeds:
            config = band_config(codes, win, seed, cash=cash, top_n=top_n,
                                 max_stocks=max_stocks, extra_risk=extra_risk,
                                 mode=mode)
            started = time.perf_counter()
            try:
                result = run(config, f"{TASK_PREFIX}-{win}-{seed}")
                record = build_record(win, mode, result,
                                      time.perf_counter() - started)
            except Exception as exc:            # noqa: BLE001 - 单格失败不中断整批
                record = {"win": win, "mode": mode, "seed": seed,
                          "error": str(exc)[:300]}
            record["seed"] = seed
            records.append(record)
            if on_record is not None:
                on_record(record)
    return records


def summarize_band(records) -> dict[str, dict]:
    """按窗口聚合 ret/dd：缺值或失败格不计入，n=0 的窗口只留一条空摘要。"""
    summary: dict[str, dict] = {}
    for record in records:
        if not isinstance(record, dict) or "error" in record:
            continue
        win = record.get("win")
        if win not in WINDOW_NAMES:
            continue
        bucket = summary.setdefault(win, {"ret": [], "dd": []})
        for key in ("ret", "dd"):
            value = record.get(key)
            if isinstance(value, (int, float)) and math.isfinite(float(value)):
                bucket[key].append(float(value))
    out: dict[str, dict] = {}
    for win in WINDOW_NAMES:
        if win not in summary:
            continue
        rets = summary[win]["ret"]
        dds = summary[win]["dd"]
        out[win] = {
            "n": len(rets),
            "ret_mean": round(statistics.mean(rets), 2) if rets else None,
            "ret_sd": round(statistics.stdev(rets), 2) if len(rets) > 1 else None,
            "ret_min": round(min(rets), 2) if rets else None,
            "ret_max": round(max(rets), 2) if rets else None,
            "dd_mean": round(statistics.mean(dds), 2) if dds else None,
            "dd_sd": round(statistics.stdev(dds), 2) if len(dds) > 1 else None,
        }
    return out


def _fmt(value) -> str:
    """带符号两位小数：收益/回撤/σ 在这里都读成「正负百分数」，缺值写 `-`。"""
    if value is None:
        return "-"
    return f"{value:+.2f}"


def format_band(summary: dict[str, dict]) -> str:
    """把窗口摘要排成定宽表（与 A/B 脚本的汇总表同一读法）。"""
    rows = [BAND_HEADERS]
    for win, item in summary.items():
        rows.append((
            win, str(item["n"]),
            _fmt(item["ret_mean"]), _fmt(item["ret_sd"]),
            _fmt(item["ret_min"]), _fmt(item["ret_max"]),
            _fmt(item["dd_mean"]), _fmt(item["dd_sd"]),
        ))
    widths = [max(len(str(row[i])) for row in rows) for i in range(len(BAND_HEADERS))]
    lines = []
    for index, row in enumerate(rows):
        cells = [str(cell).rjust(widths[i]) if i >= 1 else str(cell).ljust(widths[i])
                 for i, cell in enumerate(row)]
        lines.append("  ".join(cells).rstrip())
        if index == 0:
            lines.append("  ".join("-" * width for width in widths))
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.backtest_seed_band",
        description="随机排序种子噪声带：同一配置在 K 个随机种子上重跑，"
                    "给出每窗口的 mean/stdev/min/max。")
    parser.add_argument("--codes-file", default=None,
                        help="标的池文件（一行一个代码）")
    parser.add_argument("--windows", default=",".join(WINDOW_NAMES),
                        help=f"逗号分隔，可选 {','.join(WINDOW_NAMES)}")
    parser.add_argument("--seeds", default=DEFAULT_SEEDS,
                        help=f"逗号分隔的随机种子，默认 {DEFAULT_SEEDS}")
    parser.add_argument("--cash", type=float, default=DEFAULT_CASH,
                        help=f"初始资金，默认 {DEFAULT_CASH:g}")
    parser.add_argument("--top-n", type=int, default=DEFAULT_TOP_N,
                        help=f"每日最多买入只数，默认 {DEFAULT_TOP_N}")
    parser.add_argument("--max-stocks", type=int, default=DEFAULT_MAX_STOCKS,
                        help=f"同时持仓上限，默认 {DEFAULT_MAX_STOCKS}")
    parser.add_argument("--modes", default="off", choices=("off", "on"),
                        help="off=原口径，on=打开大盘闸门（同 A/B 脚本的 --modes）")
    parser.add_argument("--risk-override", dest="risk_overrides", action="append",
                        default=None, metavar="KEY=VALUE",
                        help="额外 risk_overrides，可重复；值按字面量解析")
    parser.add_argument("--out", default=DEFAULT_OUT, metavar="PATH",
                        help=f"JSONL 输出，默认 {DEFAULT_OUT}")
    parser.add_argument("--log", default=None, metavar="PATH",
                        help="运行日志，默认与 --out 同目录同名 .log")
    return parser


def _default_log_path(out_path: str) -> str:
    if out_path.endswith(".jsonl"):
        return out_path[:-len(".jsonl")] + ".log"
    if out_path.endswith(".json"):
        return out_path[:-len(".json")] + ".log"
    return out_path + ".log"


def _fail(message: str) -> int:
    print(f"错误：{message}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if not exc.code else 2

    try:
        windows = parse_windows(args.windows)
        seeds = parse_seeds(args.seeds)
    except RegimeAbError as exc:
        return _fail(str(exc))
    except BandError as exc:
        return _fail(str(exc))
    if not (math.isfinite(args.cash) and args.cash > 0):
        return _fail(f"--cash 必须是 > 0 的有限数，收到 {args.cash!r}")
    if args.top_n < 1:
        return _fail(f"--top-n 必须 ≥ 1，收到 {args.top_n}")
    if args.max_stocks < 1:
        return _fail(f"--max-stocks 必须 ≥ 1，收到 {args.max_stocks}")

    codes_path = (args.codes_file or "").strip()
    if not codes_path:
        return _fail("--codes-file 不能为空")
    try:
        codes = _load_codes(codes_path)
    except RegimeAbError as exc:
        return _fail(str(exc))
    if not codes:
        return _fail(f"--codes-file {codes_path} 里没有可用代码")

    out_path = (args.out or "").strip()
    if not out_path:
        return _fail("--out 不能为空")
    log_path = (args.log or "").strip() or _default_log_path(out_path)

    from backend.scripts.backtest_regime_ab import parse_risk_overrides
    try:
        extra_risk = parse_risk_overrides(args.risk_overrides)
    except RegimeAbError as exc:
        return _fail(str(exc))

    try:
        out_fh = open(out_path, "w", encoding="utf-8", newline="\n")
        log_fh = open(log_path, "w", encoding="utf-8", newline="\n")
    except OSError as exc:
        return _fail(f"打不开输出文件（{out_path} / {log_path}）：{exc}")

    records: list[dict] = []

    def _emit(record: dict) -> None:
        line = json.dumps(record, ensure_ascii=False, default=str)
        out_fh.write(line + "\n")
        out_fh.flush()
        print(line, flush=True)

    with out_fh, log_fh:
        log_fh.write(f"开始 windows={','.join(windows)} seeds={seeds} "
                     f"codes={len(codes)} cash={args.cash:g} top_n={args.top_n} "
                     f"max_stocks={args.max_stocks} mode={args.modes} "
                     f"risk_extra={extra_risk} out={out_path}\n")
        log_fh.flush()
        try:
            records = run_band(codes, windows, seeds, cash=args.cash,
                               top_n=args.top_n, max_stocks=args.max_stocks,
                               extra_risk=extra_risk, on_record=_emit,
                               mode=args.modes)
            summary = summarize_band(records)
            table = format_band(summary)
            print(table, flush=True)
            log_fh.write(table + "\n")
            failures = sum(1 for record in records if "error" in record)
            log_fh.write(f"结束：成功 {len(records) - failures} 失败 {failures}\n")
            log_fh.flush()
        except OSError as exc:
            return _fail(f"写输出文件失败（{out_path} / {log_path}）：{exc}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
