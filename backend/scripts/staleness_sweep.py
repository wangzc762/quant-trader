"""分数稳定性的多窗口扫描：同一个测量窗口，在多个时间点上各跑一遍。

``staleness_value`` 只回答「**这一个**窗口里，新鲜分数比滞后/随机对照好多少」。
单看一个窗口很危险：第 28 轮手工跑了 12 个季度末窗口，最新窗口是
``fresh - random5 = +1.152``（t=+3.58，CI 不含 0），但 12 个窗口里只有
4 个为正、只有 1 个的 CI 不含 0 —— 只看最新那个窗口会得出相反结论。

这个工具把「一次跑多窗 + 老实报告有几个窗口显著」做成一条命令：

* 窗口结束日从 ``--end`` 开始，按 ``--step-days`` 个**交易日**向前推，
  共 ``--windows`` 个（用 IDX000300 的交易日历，不是自然日）；
* 每个窗口内用 ``measurement_days`` 取测量日，逐窗调用
  ``staleness_value.collect``；
* 配对差：``--control none`` 用 ``fresh - pool``，``--control random5``
  用 ``fresh - control``；
* 每跑完一个窗口往 stderr 打一行进度，stdout 只放最终报表 / JSON；
* 样本不足 ``MIN_BOOTSTRAP_SAMPLES`` 天的窗口不给 95% CI，并在汇总里
  明确写出来 —— 不让 3 个点装出「显著」。

只读：不写库、不写文件、不联网。

返回码：
* ``0``：正常；
* ``1``：取数不可用，或没有任何窗口有可用的配对数据；
* ``2``：参数错误。

用法::

    python -m backend.scripts.staleness_sweep --codes-file /app/data/pool_200.txt \\
        --window-days 70 --step-days 70 --windows 12 --end 2026-11-24 \\
        --lag 5 --horizon 5 --k 5 --control random5 --control-draws 200 \\
        --control-seed 20261124
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta
from typing import Any, Iterable, Mapping, Sequence

from backend.engine.staleness import (
    MIN_BOOTSTRAP_SAMPLES,
    paired_values,
    sweep_summary,
)
from backend.scripts import staleness_value as sv

#: 每个窗口默认测量多少个交易日（与 ``staleness_value --days`` 同口径）。
DEFAULT_WINDOW_DAYS = 70
#: 相邻窗口结束日默认相隔多少个交易日。
DEFAULT_STEP_DAYS = 70
#: 默认跑多少个窗口（第 28 轮手工跑的就是 12 个）。
DEFAULT_WINDOWS = 12
#: 默认滞后交易日数（与 ``staleness_value`` 一致）。
DEFAULT_LAG = 5
#: 默认持有交易日数（与 ``staleness_value`` 一致）。
DEFAULT_HORIZON = 5
#: 默认 Top-K（与 ``staleness_value`` 一致）。
DEFAULT_K = 5
#: 默认关闭随机对照臂。
DEFAULT_CONTROL = "none"
#: 对照臂默认抽多少次（真机命令用的 200）。
DEFAULT_CONTROL_DRAWS = 200
#: 对照臂默认随机种子。
DEFAULT_CONTROL_SEED = 20261124
#: 块重抽样默认迭代次数。
DEFAULT_BOOTSTRAP_ITERS = 2000
#: 所有 stderr 错误行的前缀。
ERROR_PREFIX = "分数稳定性扫描："

#: ``params`` 的键序（JSON 逐字节可比的前提）。
PARAM_KEYS = (
    "end",
    "window_days",
    "step_days",
    "windows",
    "lag",
    "horizon",
    "k",
    "control",
    "control_draws",
    "control_seed",
    "bootstrap_iters",
    "paired",
    "codes_file",
)
#: 逐窗结果的键序。
WINDOW_KEYS = (
    "end",
    "rows",
    "n",
    "mean",
    "sd",
    "positive",
    "t",
    "ci_low",
    "ci_high",
)
#: 汇总结果的键序。
SWEEP_SUMMARY_KEYS = (
    "windows_total",
    "windows_positive",
    "windows_significant",
    "windows_without_ci",
    "pooled_n",
    "pooled_mean",
    "pooled_positive",
    "pooled_positive_share",
    "window_mean",
    "window_sd",
    "window_t",
)


# ── 取数：模块级薄封装（单测打桩点） ──────────────────────────────────────

def load_codes(path: str) -> list[str]:
    """读代码清单；文件读不到时抛 ``OSError``（由 ``_run`` 翻成 rc 2）。"""
    return sv.load_codes(path)


def load_calendar(start: str, end: str) -> list[str]:
    """读 ``[start, end]`` 的交易日历（升序；空列表 = 不可用）。"""
    return sv.load_calendar(start, end)


def load_bars(code: str, start: str, end: str) -> Any:
    """读一只代码的日线（``None`` / 空表都表示没有数据）。"""
    return sv.load_bars(code, start, end)


def detect_instrument_type(code: str) -> str:
    """按代码前缀判标的类型（ETF 必须走 ETF 分支）。"""
    return sv.detect_instrument_type(code)


def collect(plan: Iterable[tuple[str, str | None]],
            pairs: Iterable[tuple[str, Any]] | None,
            series: Mapping[str, tuple[list[str], list[float | None]]],
            horizon: int, k: int, *,
            control_draws: int = 0,
            control_seed: int = 0) -> list[dict[str, Any]]:
    """逐窗组装行，原样转调 :func:`staleness_value.collect`。"""
    return sv.collect(plan, pairs, series, horizon, k,
                      control_draws=control_draws,
                      control_seed=control_seed)


def quiet_logging() -> None:
    """把 root logger 压到 ERROR（ETF 每只会打「无主力资金流数据」）。"""
    sv.quiet_logging()


# ── 纯函数：窗口结束日 / 测量日 / 配对差 ──────────────────────────────────

def calendar_start(end: str, window_days: int, step_days: int, windows: int,
                   lag: int, horizon: int) -> str:
    """取数窗口左端：覆盖最老一个窗口再留 ``WINDOW_FACTOR`` 倍余量。

    结束日之间隔的是**交易日**，所以自然日跨度必须放足（长假、停牌）。
    这里按 ``(最老窗口跨度 + 窗口长度 + lag + horizon) * 3`` 个自然日估，
    多取一点没有副作用（``measurement_days`` 会自己截断）。
    """
    span = ((int(windows) - 1) * int(step_days) + int(window_days)
            + int(lag) + int(horizon)) * sv.WINDOW_FACTOR
    return (date.fromisoformat(end) - timedelta(days=span)).isoformat()


def window_ends(calendar: Iterable[Any] | None, end: str, windows: int,
                step_days: int) -> list[str]:
    """从 ``end`` 起向前推 ``step_days`` 个交易日，取 ``windows`` 个结束日。

    * ``end`` 不在交易日历时，取它之前最近的一个交易日（不猜、不报错）；
    * 返回**新 → 旧**；
    * 日历不够长时只返回拿得到的那些（调用方负责提示「少于请求」）；
    * ``windows`` / ``step_days`` 非正，或 ``end`` 早于日历第一天 → ``[]``。
    """
    if windows is None or step_days is None or windows < 1 or step_days < 1:
        return []
    end_day = sv._iso_day(end)
    if end_day is None:
        return []
    days = sv.calendar_days(calendar)
    if not days:
        return []

    base = None
    for index, day in enumerate(days):
        if day <= end_day:
            base = index
        else:
            break
    if base is None:
        return []

    out: list[str] = []
    for offset in range(int(windows)):
        index = base - offset * int(step_days)
        if index < 0:
            break
        out.append(days[index])
    return out


def window_plans(calendar: Iterable[Any] | None, ends: Iterable[str],
                 window_days: int, lag: int,
                 horizon: int) -> list[tuple[str, list[str]]]:
    """每个窗口结束日 → ``(end, measurement_days(...))``（保持输入顺序）。"""
    return [
        (end, sv.measurement_days(calendar, window_days, lag, horizon, end))
        for end in ends or ()
    ]


def pair_diffs(rows: Iterable[Mapping[str, Any]] | None,
               right: str) -> list[float]:
    """逐日配对差 ``fresh - right``；``right`` 只接受 ``pool`` / ``control``。"""
    if right not in ("pool", "control"):
        raise ValueError(f"未知的配对列：{right!r}")
    return paired_values(rows, "fresh", right)


# ── 纯函数：报表 / JSON ───────────────────────────────────────────────────

def _fmt(value: Any, digits: int = 3, *, signed: bool = True) -> str:
    """浮点 → 固定小数位；``None`` / 脏值 → ``None``（不带正号）。"""
    number = sv._num(value)
    if number is None:
        return "None"
    return f"{number:+.{digits}f}" if signed else f"{number:.{digits}f}"


def _fmt_ci(record: Mapping[str, Any]) -> str:
    """95% CI 一列；样本不足时写明「未给」而不是塞一个假区间。"""
    low, high = record.get("ci_low"), record.get("ci_high")
    if low is None or high is None:
        return (f"未给（n={record.get('n', 0)} < "
                f"{MIN_BOOTSTRAP_SAMPLES}）")
    return f"[{_fmt(low)}, {_fmt(high)}]"


def build_windows(records: Iterable[Mapping[str, Any]],
                  blocks: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """把逐窗记录与 ``sweep_summary`` 的逐窗统计合成固定键序的列表。

    ``records`` 提供 ``end`` / ``rows`` / ``diffs``，``blocks`` 提供
    ``n`` / ``mean`` / ``sd`` / ``positive`` / ``t`` / ``ci_low`` /
    ``ci_high``。浮点统一落 6 位（JSON 逐字节可比）。
    """
    out: list[dict[str, Any]] = []
    for record, block in zip(records, blocks):
        out.append({
            "end": str(record.get("end")),
            "rows": int(record.get("rows") or 0),
            "n": int(block.get("n") or 0),
            "mean": sv._round(block.get("mean")),
            "sd": sv._round(block.get("sd")),
            "positive": int(block.get("positive") or 0),
            "t": sv._round(block.get("t")),
            "ci_low": sv._round(block.get("ci_low")),
            "ci_high": sv._round(block.get("ci_high")),
        })
    return out


def build_summary(stats: Mapping[str, Any] | None) -> dict[str, Any]:
    """``sweep_summary`` 的统计 → 固定键序 + 6 位浮点。

    额外加一个 ``windows_without_ci``：有多少个窗口因为样本 < 10 天而
    没给区间。这个数必须让读者看见，否则「1/12 个窗口显著」会被误读成
    「另外 11 个都不显著」——其中可能有窗口根本没能力给区间。
    """
    stats = stats or {}
    blocks = list(stats.get("windows") or ())
    pooled_n = int(stats.get("pooled_n") or 0)
    pooled_positive = int(stats.get("pooled_positive") or 0)
    without_ci = sum(
        1 for block in blocks
        if block.get("ci_low") is None or block.get("ci_high") is None
    )
    return {
        "windows_total": int(stats.get("windows_total") or len(blocks)),
        "windows_positive": int(stats.get("windows_positive") or 0),
        "windows_significant": int(stats.get("windows_significant") or 0),
        "windows_without_ci": without_ci,
        "pooled_n": pooled_n,
        "pooled_mean": sv._round(stats.get("pooled_mean")),
        "pooled_positive": pooled_positive,
        "pooled_positive_share": (
            sv._round(pooled_positive / pooled_n) if pooled_n else None
        ),
        "window_mean": sv._round(stats.get("window_mean")),
        "window_sd": sv._round(stats.get("window_sd")),
        "window_t": sv._round(stats.get("window_t")),
    }


def build_payload(params: Mapping[str, Any] | None,
                  windows: Iterable[Mapping[str, Any]] | None,
                  summary: Mapping[str, Any] | None) -> dict[str, Any]:
    """JSON 载荷：``{"params", "windows", "summary"}``（键序即输出顺序）。"""
    return {
        "params": {key: (params or {}).get(key) for key in PARAM_KEYS},
        "windows": [
            {key: window.get(key) for key in WINDOW_KEYS}
            for window in windows or ()
        ],
        "summary": {key: (summary or {}).get(key) for key in SWEEP_SUMMARY_KEYS},
    }


def format_report(params: Mapping[str, Any],
                  windows: Iterable[Mapping[str, Any]] | None,
                  summary: Mapping[str, Any]) -> str:
    """文本报表：标题 + 参数行 + 逐窗一行 + 汇总。

    汇总里必须出现四件事：合并 n / 合并均值 / 为正天数占比、
    窗口均值 ± sd 与 t、``X/Y 个窗口为正``、``Z/Y 个窗口 CI 不含 0``；
    有窗口样本不足 10 天时再补一行，点名是哪几个窗口。
    """
    windows = list(windows or ())
    lines = ["分数稳定性扫描：同一测量窗口 × 多个时间点（收益单位 %）"]

    head = (f"参数：end={params.get('end', '-')}  "
            f"window={params.get('window_days', '-')}  "
            f"step={params.get('step_days', '-')}  "
            f"windows={params.get('windows', '-')}  "
            f"lag={params.get('lag', '-')}  "
            f"horizon={params.get('horizon', '-')}  "
            f"k={params.get('k', '-')}")
    control = params.get("control") or DEFAULT_CONTROL
    head += f"  control={control}"
    if control != "none":
        head += (f"×{params.get('control_draws', '-')}"
                 f"  seed={params.get('control_seed', '-')}")
    head += (f"  bootstrap={params.get('bootstrap_iters', '-')}"
             f"  diff={params.get('paired', '-')}")
    if params.get("codes_file"):
        head += f"  codes={params['codes_file']}"
    requested = params.get("windows")
    if requested is not None and len(windows) != requested:
        head += f"  found={len(windows)}"
    lines.append(head)

    if not windows:
        lines.append("没有可用的窗口。")
        return "\n".join(lines)

    total = len(windows)
    for index, window in enumerate(windows, 1):
        lines.append(
            f"[{index:>2}/{total}] end={window.get('end')}  "
            f"rows={window.get('rows', 0)}  n={window.get('n', 0)}  "
            f"mean={_fmt(window.get('mean'))}  "
            f"t={_fmt(window.get('t'), 2)}  "
            f"95% CI {_fmt_ci(window)}"
        )

    pooled_n = int(summary.get("pooled_n") or 0)
    pooled_positive = int(summary.get("pooled_positive") or 0)
    share = summary.get("pooled_positive_share")
    share_text = "None" if share is None else f"{float(share) * 100:.1f}%"
    lines.append(
        f"汇总：合并 n={pooled_n}  "
        f"合并均值={_fmt(summary.get('pooled_mean'))}  "
        f"为正 {pooled_positive}/{pooled_n}（{share_text}）"
    )
    lines.append(
        f"      窗口均值={_fmt(summary.get('window_mean'))} ± "
        f"{_fmt(summary.get('window_sd'), signed=False)}"
        f"（t={_fmt(summary.get('window_t'), 2)}，"
        f"{summary.get('windows_total', total)} 个窗口）"
    )
    lines.append(
        f"      {summary.get('windows_positive', 0)}/{summary.get('windows_total', total)}"
        f" 个窗口为正；"
        f"{summary.get('windows_significant', 0)}/{summary.get('windows_total', total)}"
        f" 个窗口 CI 不含 0"
    )

    without_ci = [
        window for window in windows
        if window.get("ci_low") is None or window.get("ci_high") is None
    ]
    if without_ci:
        shown = "、".join(
            f"{window.get('end')}（n={window.get('n', 0)}）"
            for window in without_ci[:3]
        )
        if len(without_ci) > 3:
            shown += f" 等 {len(without_ci)} 个"
        lines.append(
            f"      {len(without_ci)} 个窗口样本不足 {MIN_BOOTSTRAP_SAMPLES} 天、"
            f"未给 95% CI：{shown}"
        )
    return "\n".join(lines)


# ── 参数 / 入口 ───────────────────────────────────────────────────────────

class UsageError(Exception):
    """argparse 的参数错误（翻成一行 stderr + rc 2，而不是多行 usage）。"""


class _Parser(argparse.ArgumentParser):
    """参数错误只留一行中文：argparse 默认会先打整段 usage。"""

    def error(self, message: str):     # noqa: D401 - 与基类同签名
        raise UsageError(message)


def build_parser() -> argparse.ArgumentParser:
    """构造命令行解析器（单独暴露给单测）。"""
    parser = _Parser(
        prog="python -m backend.scripts.staleness_sweep",
        description="分数稳定性的多窗口扫描：同一个测量窗口在多个时间点上"
                    "各跑一遍，并报告有几个窗口为正 / 显著（只读）。",
        epilog="只读：不写库、不写文件、不联网。",
    )
    parser.add_argument("--codes-file", dest="codes_file", required=True,
                        metavar="PATH",
                        help="代码清单（一行一个；支持 # 注释与 代码,备注）")
    parser.add_argument("--window-days", dest="window_days", type=int,
                        default=DEFAULT_WINDOW_DAYS, metavar="N",
                        help=f"每个窗口测量多少个交易日（默认 "
                             f"{DEFAULT_WINDOW_DAYS}，必须 >= 1）")
    parser.add_argument("--step-days", dest="step_days", type=int,
                        default=DEFAULT_STEP_DAYS, metavar="N",
                        help=f"相邻窗口结束日相隔多少个交易日（默认 "
                             f"{DEFAULT_STEP_DAYS}，必须 >= 1）")
    parser.add_argument("--windows", type=int, default=DEFAULT_WINDOWS,
                        metavar="N",
                        help=f"跑多少个窗口（默认 {DEFAULT_WINDOWS}，"
                             f"必须 >= 1）")
    parser.add_argument("--end", default=None, metavar="YYYY-MM-DD",
                        help="最右窗口的结束日（默认今天，Asia/Shanghai）")
    parser.add_argument("--lag", type=int, default=DEFAULT_LAG, metavar="K",
                        help=f"滞后多少个交易日（默认 {DEFAULT_LAG}，"
                             f"必须 >= 0；0 表示不做滞后臂）")
    parser.add_argument("--horizon", type=int, default=DEFAULT_HORIZON,
                        metavar="H",
                        help=f"持有多少个交易日（默认 {DEFAULT_HORIZON}，"
                             f"必须 >= 1）")
    parser.add_argument("--k", type=int, default=DEFAULT_K, metavar="TOP",
                        help=f"Top-K 口径（默认 {DEFAULT_K}，必须 >= 1）")
    parser.add_argument("--control", choices=("none", "random5"),
                        default=DEFAULT_CONTROL, metavar="{none,random5}",
                        help="配对差的口径（默认 none = fresh-pool；"
                             "random5 = fresh-control，control 是当天随机 "
                             "K 只的均值）")
    parser.add_argument("--control-draws", dest="control_draws", type=int,
                        default=DEFAULT_CONTROL_DRAWS, metavar="N",
                        help=f"对照臂抽多少次（默认 {DEFAULT_CONTROL_DRAWS}；"
                             f"只在 --control 不是 none 时生效，且必须 >= 1）")
    parser.add_argument("--control-seed", dest="control_seed", type=int,
                        default=DEFAULT_CONTROL_SEED, metavar="SEED",
                        help=f"对照臂的随机种子（默认 {DEFAULT_CONTROL_SEED}；"
                             f"必须 >= 0）")
    parser.add_argument("--bootstrap-iters", dest="bootstrap_iters", type=int,
                        default=DEFAULT_BOOTSTRAP_ITERS, metavar="N",
                        help=f"块重抽样迭代次数（默认 "
                             f"{DEFAULT_BOOTSTRAP_ITERS}，必须 >= 1）")
    parser.add_argument("--json", action="store_true",
                        help="输出 JSON（键序固定，便于逐字节比对）")
    return parser


def _validate_args(args: argparse.Namespace) -> str | None:
    """数值参数校验；返回一句人话错误，``None`` 表示通过。"""
    if args.window_days < 1:
        return f"--window-days 必须 >= 1（收到 {args.window_days}）"
    if args.step_days < 1:
        return f"--step-days 必须 >= 1（收到 {args.step_days}）"
    if args.windows < 1:
        return f"--windows 必须 >= 1（收到 {args.windows}）"
    if args.lag < 0:
        return f"--lag 必须 >= 0，0 表示不做滞后臂（收到 {args.lag}）"
    if args.horizon < 1:
        return f"--horizon 必须 >= 1（收到 {args.horizon}）"
    if args.k < 1:
        return f"--k 必须 >= 1（收到 {args.k}）"
    if args.bootstrap_iters < 1:
        return f"--bootstrap-iters 必须 >= 1（收到 {args.bootstrap_iters}）"
    # 对照臂的两个旋钮只在开了对照臂时校验：``--control none`` 下它们只是
    # 「记录下来的设置」，不该因为一个用不到的 0 把整次运行变成 rc 2。
    if args.control not in (None, "", "none"):
        if args.control_draws < 1:
            return f"--control-draws 必须 >= 1（收到 {args.control_draws}）"
        if args.control_seed < 0:
            return f"--control-seed 必须 >= 0（收到 {args.control_seed}）"
    return None


def _fail(message: str, code: int) -> int:
    """stderr 一行原因 + 返回码；不抛栈。"""
    print(f"{ERROR_PREFIX}{message}", file=sys.stderr)
    return code


def _run(argv: Sequence[str] | None) -> int:
    """解析参数 → 取数 → 逐窗计算 → 输出；返回码见模块 docstring。"""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except UsageError as exc:
        return _fail(f"参数不合法：{exc}", 2)
    except SystemExit as exc:          # --help / --version
        return int(exc.code) if isinstance(exc.code, int) else 0

    problem = _validate_args(args)
    if problem:
        return _fail(f"参数不合法：{problem}", 2)

    end = sv._iso_day(args.end) if args.end is not None else sv._today()
    if end is None:
        return _fail(f"参数不合法：--end 必须是 YYYY-MM-DD"
                     f"（收到 {args.end!r}）", 2)

    try:
        codes = load_codes(args.codes_file)
    except Exception as exc:          # noqa: BLE001 - 清单读不到 → 2
        return _fail(f"读取代码清单失败：{exc}", 2)
    codes = [str(code).strip() for code in codes or () if str(code).strip()]
    if not codes:
        return _fail(f"代码清单为空：{args.codes_file}", 2)

    start = calendar_start(end, args.window_days, args.step_days,
                           args.windows, args.lag, args.horizon)
    try:
        calendar = load_calendar(start, end)
    except Exception as exc:          # noqa: BLE001 - 日历读不到 → 1
        return _fail(f"读取交易日历失败：{exc}", 1)
    calendar = sv.calendar_days(calendar)
    if not calendar:
        return _fail("交易日历不可用（IDX000300 没有 K 线）", 1)

    ends = window_ends(calendar, end, args.windows, args.step_days)
    if not ends:
        return _fail(
            f"交易日历不足以定位窗口结束日（{start} ~ {end} 共 "
            f"{len(calendar)} 个交易日）", 1)
    if len(ends) < args.windows:
        print(f"注意：日历只够 {len(ends)}/{args.windows} 个窗口结束日，"
              f"按 {len(ends)} 个窗口继续", file=sys.stderr)

    plans = window_plans(calendar, ends, args.window_days, args.lag,
                         args.horizon)
    if not any(days for _, days in plans):
        return _fail(
            f"没有可用的测量日（--window-days {args.window_days} / "
            f"--lag {args.lag} / --horizon {args.horizon}）", 1)

    bar_start = min(day for _, days in plans for day in days)
    series: dict[str, tuple[list[str], list[float | None]]] = {}
    for code in codes:
        try:
            bars = load_bars(code, bar_start, end)
        except Exception:             # noqa: BLE001 - 单只读不到 = 该只没有日线
            continue
        dates, closes = sv.bar_series(bars)
        if dates:
            series[code] = (dates, closes)
    if not series:
        return _fail(
            f"清单里的 {len(codes)} 只代码都没有日线"
            f"（{bar_start} ~ {end}）", 1)

    pairs = [(code, detect_instrument_type(code)) for code in series]

    control = args.control or DEFAULT_CONTROL
    # ``none`` → 0 次抽样：``row_for`` 见到 0 就完全不产出 control 键。
    control_draws = args.control_draws if control != "none" else 0
    right = "pool" if control == "none" else "control"

    records: list[dict[str, Any]] = []
    for index, (window_end, days) in enumerate(plans, 1):
        plan = [(day, sv.lag_day(calendar, day, args.lag)) for day in days]
        rows = collect(plan, pairs, series, args.horizon, args.k,
                       control_draws=control_draws,
                       control_seed=args.control_seed)
        diffs = pair_diffs(rows, right)
        print(f"[{index}/{len(plans)}] end={window_end} rows={len(rows)} "
              f"diff={_fmt(sv.mean(diffs), 3)}", file=sys.stderr)
        records.append({"end": window_end, "rows": len(rows), "diffs": diffs})

    if not any(record["diffs"] for record in records):
        return _fail("没有任何窗口有可用的配对收益"
                     "（检查分数与日线覆盖）", 1)

    stats = sweep_summary(
        [(record["end"], record["diffs"]) for record in records],
        iters=args.bootstrap_iters, seed=0)
    windows = build_windows(records, stats["windows"])
    summary = build_summary(stats)
    params = {
        "end": end,
        "window_days": args.window_days,
        "step_days": args.step_days,
        "windows": args.windows,
        "lag": args.lag,
        "horizon": args.horizon,
        "k": args.k,
        "control": control,
        "control_draws": args.control_draws,
        "control_seed": args.control_seed,
        "bootstrap_iters": args.bootstrap_iters,
        "paired": "fresh-pool" if right == "pool" else "fresh-control",
        "codes_file": args.codes_file,
    }

    if args.json:
        print(sv.to_json(build_payload(params, windows, summary)))
    else:
        print(format_report(params, windows, summary))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口；返回码见模块 docstring（0 / 1 / 2）。

    最外层再兜一层异常：参数错、数据错都在内层翻译成人话了，但「任何情况下
    都不打印 traceback」是硬要求 —— 兜底路径也只留一行 stderr + rc 1。
    """
    quiet_logging()
    sv._configure_stderr()
    try:
        return _run(argv)
    except Exception as exc:          # noqa: BLE001 - 兜底：不抛栈、不吞掉返回码
        return _fail(f"运行失败：{exc}", 1)


__all__ = [
    "DEFAULT_BOOTSTRAP_ITERS",
    "DEFAULT_CONTROL",
    "DEFAULT_CONTROL_DRAWS",
    "DEFAULT_CONTROL_SEED",
    "DEFAULT_HORIZON",
    "DEFAULT_K",
    "DEFAULT_LAG",
    "DEFAULT_STEP_DAYS",
    "DEFAULT_WINDOW_DAYS",
    "DEFAULT_WINDOWS",
    "ERROR_PREFIX",
    "PARAM_KEYS",
    "SWEEP_SUMMARY_KEYS",
    "UsageError",
    "WINDOW_KEYS",
    "build_parser",
    "build_payload",
    "build_summary",
    "build_windows",
    "calendar_start",
    "collect",
    "detect_instrument_type",
    "format_report",
    "load_bars",
    "load_calendar",
    "load_codes",
    "main",
    "pair_diffs",
    "quiet_logging",
    "window_ends",
    "window_plans",
]


if __name__ == "__main__":
    raise SystemExit(main())
