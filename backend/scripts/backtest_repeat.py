"""回测确定性体检：同一配置重复跑 N 次，比对 orders 指纹。

为什么需要它
------------
回测结果曾因为「同一批标的、不同 universe 顺序」而不一样：排名平票时按插入序
决定先后（`backend/engine/backtest.py`），于是两份本质相同的清单跑出两条不同的
净值曲线。修 tie-break 是一方面，另一方面要有一个能一键复现/证伪这类问题的
工具 —— 本脚本就是那个工具：同一份配置连跑 N 次，每次把 `orders` 归一化后取
sha1，全部相同时退出码 0，出现分歧时退出码 1。

两种体检模式
------------
- 默认（不加 `--shuffle`）：每次运行用**完全相同**的 universe 顺序，检查引擎
  有没有全局状态/随机性导致的「同输入不同输出」；
- `--shuffle`：第 i 次（从 1 开始）运行用 `--seed + i - 1` 作种子打乱 universe，
  检查结果是否依赖标的顺序。种子固定是为了让「这次跑出的分歧」下次还能原样复现；
  每次的种子都写进 `--json` 的 run 记录（未打乱时为 null）。

只读默认（prefetch_write）
--------------------------
本脚本是**测量工具**，不是数据修复工具：`prefetch_bars` 在库覆盖不足时会联网补
K 线并写库，两次「同配置」运行就可能读到不同数据（2026-11-05 一次 16 格对照期间
有 16,054 条 `daily_bars` 文档被实验自己改写），这时 `identical=False` 根本说明
不了引擎不确定。所以 `build_config()` 默认写 `"prefetch_write": False`（不依赖
引擎默认值）：缺的 K 线不联网、不写库。确实需要先补数时显式加
`--prefetch-write` —— 打开后引擎会写库，两次运行的可比性由调用方自己负责。

分层
----
- `hash_orders` / `compare_runs` / `build_config` 是纯函数，不触库、不 import
  回测引擎，单测直接调；
- 引擎只在 `_run_backtest()` 里延迟 import —— 顶层 import 不会拉起 pandas/akshare，
  测试 `mock.patch("backend.engine.backtest.BacktestEngine")` 也不需要 Mongo/行情库；
- 代码清单读取与类型过滤直接复用 `backtest_pool.read_codes_file` /
  `filter_by_type`，口径与本仓库其它脚本一致，不复制实现；
- 每次运行构造引擎前由 `_preload_metrics()` 预载本次 universe 的资金流历史行
  （延迟 import `metrics_store`，失败静默降级）；快照按 code 索引，`--shuffle`
  只改顺序，所以按 codes 集合去重，同一批标的只预载一次。

跑法
----
    python -m backend.scripts.backtest_repeat --codes-file codes.txt
    python -m backend.scripts.backtest_repeat --codes-file codes.txt --runs 5
    python -m backend.scripts.backtest_repeat --codes-file codes.txt --shuffle --runs 3
    python -m backend.scripts.backtest_repeat --codes-file codes.txt --limit 20
    python -m backend.scripts.backtest_repeat --codes-file codes.txt \
        --filter-type etf --json repeat.json --quiet

`--limit N` 只跑清单前 N 只（默认 0 = 不截断）：截的是**清单文件序**，不是
随机抽样、也不按指标重排；先做 `--filter-type` 过滤再截断，落点与
`backtest_pool --codes-file` 的 `codes[:N]` 同一口径。负数按参数错误退出 2。

输出
----
    run1 3f2a1c0b9d8e7f60 trades=60 ret=29.88
    run2 3f2a1c0b9d8e7f60 trades=60 ret=29.88
    identical=True

`ret` 是 `metrics.total_return` 的百分数原值（不带 `%`），缺指标写 `-`。

退出码：0 全部一致；1 出现分歧（或引擎异常/未完成/orders 无法比对）；
2 参数、代码清单或输出文件错误（一律 stderr 一行，不抛栈）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import random
import re
import sys
from datetime import datetime

# 只复用这两个纯函数与过滤口径常量；本脚本不 import 回测引擎。
from backend.scripts.backtest_pool import (
    FILTER_TYPES,
    PRELOAD_KIND,
    filter_by_type,
    read_codes_file,
)

logger = logging.getLogger(__name__)

# 与 `backtest_pool` 的默认口径保持一致，避免同一次体检和正式回测跑在不同区间。
DEFAULT_START = "2023-11-01"
DEFAULT_END = "2026-10-31"
DEFAULT_CASH = 100_000.0
DEFAULT_TOP_N = 3
DEFAULT_MAX_STOCKS = 5

DEFAULT_RUNS = 2
DEFAULT_SEED = 7
HASH_LEN = 16
TASK_PREFIX = "repeat"

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class RepeatError(Exception):
    """单次回测没有产出可比对的结果：非 dict、status != done。"""


# ── 纯函数：配置 / 指纹 / 比对 ──────────────────────────────────────────────

def build_config(codes, start: str = DEFAULT_START, end: str = DEFAULT_END,
                 cash: float = DEFAULT_CASH, top_n: int = DEFAULT_TOP_N,
                 max_stocks: int = DEFAULT_MAX_STOCKS,
                 prefetch_write: bool = False) -> dict:
    """拼 `BacktestEngine` 的 config，字段与 `backtest_pool.py` 完全一致。

    `universe` 复制一份：调用方后续 shuffle、复用原列表都不该改到配置。数值统一
    转 float/int，避免 CLI 的字符串漏进引擎。

    `prefetch_write` 默认 False（只读）：实验不能改实验数据，缺的 K 线不联网、
    不写库；只有显式 `--prefetch-write` 才会写库。这里显式落键，不依赖引擎的
    默认值 —— 引擎以后改默认也不会改变本脚本的语义。
    """
    return {
        "universe": [str(code) for code in (codes or ())],
        "start_date": str(start).strip(),
        "end_date": str(end).strip(),
        "initial_cash": float(cash),
        "top_n": int(top_n),
        "risk_overrides": {"max_stocks": int(max_stocks)},
        "prefetch_write": bool(prefetch_write),
    }


def hash_orders(orders) -> str:
    """orders 的稳定指纹：JSON 键排序 + sha1，取前 16 位十六进制。

    `sort_keys=True` 让「同内容、不同键序」得到同一个指纹；列表顺序仍然参与计算
    —— orders 是成交序列，先后顺序本身就是结果的一部分。`None` 按空列表处理，
    这样引擎缺 `orders` 字段与 `orders=[]` 不会打出两个不同指纹。
    """
    payload = json.dumps(
        orders if orders is not None else [],
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:HASH_LEN]


def compare_runs(results) -> dict:
    """比对每次运行的 `hash`，返回 `{"identical": bool, "runs": [...]}`。

    空结果视为**不一致**：没有可比的运行，不能声称一致。同理，任一 run 缺 hash
    也按不一致处理 —— 把「没拿到指纹」误判成「通过」比不判更危险。
    """
    runs = [dict(item) for item in (results or ())]
    first = runs[0].get("hash") if runs else None
    identical = bool(runs) and bool(first) and all(
        run.get("hash") == first for run in runs)
    return {"identical": identical, "runs": runs}


def _metric(metrics, *names):
    """按顺序取第一个存在的指标，转 float；缺键/None/不可转都返回 None。"""
    if not isinstance(metrics, dict):
        return None
    for name in names:
        if name not in metrics:
            continue
        value = metrics[name]
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    return None


def _as_int(value):
    """指标转 int（trades 是笔数）；不可转返回 None。"""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _fmt_trades(value) -> str:
    if value is None:
        return "-"
    return str(value)


def _fmt_ret(value) -> str:
    if value is None:
        return "-"
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return "-"


def format_run_line(run: dict) -> str:
    """`run1 <hash> trades=60 ret=29.88`；缺值写 `-`。"""
    return (f"run{run.get('run')} {run.get('hash', '-')} "
            f"trades={_fmt_trades(run.get('trades'))} "
            f"ret={_fmt_ret(run.get('total_return'))}")


# ── 单次运行：结果校验 + 记录 ───────────────────────────────────────────────

def _run_record(index: int, task_id: str, result, universe, seed) -> dict:
    """把引擎返回值折成一条 run 记录；契约不符抛 `RepeatError`。

    `hash` 只覆盖 orders；`trades`/`total_return` 来自 metrics，仅用于人读，
    不参与一致性判断（浮点格式化差异不该把「成交序列相同」判成不同）。
    """
    if not isinstance(result, dict):
        raise RepeatError(f"回测引擎返回了 {type(result).__name__}，不是 dict")
    status = result.get("status")
    if status != "done":
        detail = str(result.get("error") or "").strip() or "（引擎未给出错误信息）"
        raise RepeatError(f"回测未完成（status={status!r}）：{detail}")

    metrics = result.get("metrics")
    return {
        "run": index,
        "task_id": task_id,
        "hash": hash_orders(result.get("orders")),
        "trades": _as_int(_metric(metrics, "total_trades", "trade_count")),
        "total_return": _metric(metrics, "total_return"),
        "universe": list(universe),
        "seed": seed,
    }


def _preload_metrics(codes) -> dict:
    """把本次运行 universe 的资金流历史行一次取进 `metrics_store` 的池快照。

    延迟 import 的理由同 `_run_backtest()`：纯函数测试不该因为多了一个预载
    入口就去拉起引擎侧模块。`preload()` 自己承诺不抛异常（Mongo 不可用/查询
    异常都返回全 0），但预载只是**加速手段** —— 这里再兜一层，任何异常都
    退回按需缓存路径，绝不让一次回测因为「省时间的那步」失败。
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


# ── CLI ─────────────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.backtest_repeat",
        description="同一份回测配置重复跑 N 次，比对 orders 指纹，检查结果是否确定。",
        epilog=("示例：python -m backend.scripts.backtest_repeat "
                "--codes-file codes.txt --shuffle --runs 3"),
    )
    parser.add_argument("--codes-file", required=True, metavar="PATH",
                        help="代码清单：每行一个代码，跳过空行与 # 注释（必填）")
    parser.add_argument("--filter-type", default="all",
                        help=f"标的类型过滤：{'/'.join(FILTER_TYPES)}（默认 all）")
    parser.add_argument("--limit", type=int, default=0, metavar="N",
                        help=("只跑清单前 N 只（0 = 不截断）；截的是清单文件序，"
                              "不是随机抽样：先做 --filter-type 过滤再取前 N 只"))
    parser.add_argument("--start", default=DEFAULT_START, metavar="YYYY-MM-DD",
                        help=f"回测起始日（默认 {DEFAULT_START}）")
    parser.add_argument("--end", default=DEFAULT_END, metavar="YYYY-MM-DD",
                        help=f"回测结束日（默认 {DEFAULT_END}）")
    parser.add_argument("--cash", type=float, default=DEFAULT_CASH,
                        help=f"初始资金（默认 {DEFAULT_CASH:.0f}）")
    parser.add_argument("--top-n", type=int, default=DEFAULT_TOP_N, metavar="N",
                        help=f"每日最多持仓只数，传给引擎 top_n（默认 {DEFAULT_TOP_N}）")
    parser.add_argument("--max-stocks", type=int, default=DEFAULT_MAX_STOCKS, metavar="N",
                        help=("风控上限，传给 risk_overrides.max_stocks"
                              f"（默认 {DEFAULT_MAX_STOCKS}）"))
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS, metavar="N",
                        help=f"重复次数，必须 ≥ 1（默认 {DEFAULT_RUNS}）")
    parser.add_argument("--shuffle", action="store_true",
                        help="每次运行前打乱 universe（第 i 次用 seed+i-1 作种子）")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, metavar="N",
                        help=f"打乱 universe 的基准种子（默认 {DEFAULT_SEED}）")
    parser.add_argument("--json", dest="json_path", default=None, metavar="PATH",
                        help="把完整报告另写一份 JSON（父目录自动创建）")
    parser.add_argument("--prefetch-write", action="store_true",
                        help=("允许引擎联网补 K 线并写库。默认关闭：实验不能改"
                              "实验数据（prefetch_write=False，缺的 K 线不联网、"
                              "不写库）；确实需要先补数时才显式打开"))
    parser.add_argument("--quiet", action="store_true",
                        help="日志压到 WARNING（run 行与 identical 结论照常打印）")
    return parser


def _fail(message: str) -> int:
    """致命错误：stderr + 退出码 2（参数/清单/输出文件都走这里）。"""
    print(f"错误：{message}", file=sys.stderr)
    return 2


def _validate_args(args) -> str | None:
    """语义校验，返回错误文本；None 表示通过。

    不用 argparse 的 `choices` / 自定义 type：那会抛 `SystemExit`，而 `main()` 的
    契约是**返回**退出码，调用方（测试、脚本）拿到的应该是一个 int。
    """
    filter_type = str(args.filter_type).strip()
    if filter_type not in FILTER_TYPES:
        return (f"--filter-type 只能是 {'/'.join(FILTER_TYPES)}，"
                f"收到 {args.filter_type!r}")
    # 非整数由 argparse 的 `type=int` 挡下（同样退出 2，stderr 带 `--limit`）；
    # 负数只有到这里才看得出来，两条路径的 stderr 都以 `--limit` 打头。
    if args.limit < 0:
        return f"--limit 需要非负整数，收到 '{args.limit}'"
    if args.runs < 1:
        return f"--runs 必须 ≥ 1，收到 {args.runs}"
    if args.top_n < 1:
        return f"--top-n 必须 ≥ 1，收到 {args.top_n}"
    if args.max_stocks < 1:
        return f"--max-stocks 必须 ≥ 1，收到 {args.max_stocks}"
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
        codes = read_codes_file(args.codes_file)
    except OSError as exc:
        return _fail(f"读不了 --codes-file {args.codes_file}：{exc}")
    if not codes:
        return _fail(f"--codes-file {args.codes_file} 里没有可用代码")

    filter_type = str(args.filter_type).strip()
    try:
        codes = filter_by_type(codes, filter_type)
    except ValueError as exc:                       # 理论上已被 _validate_args 挡住
        return _fail(str(exc))
    if not codes:
        return _fail(f"--filter-type {filter_type} 过滤后没有可用代码")

    # `--limit` 的落点：类型过滤之后、构造 config 之前。截的是 `read_codes_file()`
    # 原样保留的清单文件序（不排序、不抽样），所以「前 N 只」两次运行指同一批
    # 标的，换清单才会换批次。0 = 不截断，与不传完全一致。
    if args.limit > 0:
        codes = codes[:args.limit]

    # 基准配置保留「清单原顺序」；打乱后的实际顺序逐条记在 run["universe"]。
    base_config = build_config(
        codes,
        start=args.start,
        end=args.end,
        cash=args.cash,
        top_n=args.top_n,
        max_stocks=args.max_stocks,
        prefetch_write=args.prefetch_write,
    )

    results: list[dict] = []
    # 快照按 (kind, code) 索引，与 universe 顺序无关；`--shuffle` 每次只改顺序，
    # 同一批标的重复预载只是白跑一次 `$in` 查询。按 codes 集合去重，首次出现的
    # 那份顺序原样交给 `preload()`（它的去重/排序不影响快照内容）。
    preloaded: set[frozenset[str]] = set()
    for index in range(1, args.runs + 1):
        seed = int(args.seed) + index - 1 if args.shuffle else None
        universe = list(codes)
        if seed is not None:
            random.Random(seed).shuffle(universe)
        config = build_config(
            universe,
            start=args.start,
            end=args.end,
            cash=args.cash,
            top_n=args.top_n,
            max_stocks=args.max_stocks,
            prefetch_write=args.prefetch_write,
        )
        task_id = f"{TASK_PREFIX}-{index}"

        # 预载必须在构造引擎之前：`_rows_for()` 先查快照，晚一步就白跑一遍缓存。
        # 失败也记下：同进程里再试一次大概率还是失败，只是多等一次连接超时。
        preload_key = frozenset(config["universe"])
        if preload_key not in preloaded:
            _preload_metrics(config["universe"])
            preloaded.add(preload_key)

        try:
            result = _run_backtest(config, task_id)
        except Exception as exc:                    # noqa: BLE001 - 必须原样报出来
            print(f"错误：回测引擎异常（task_id={task_id}）：{exc}", file=sys.stderr)
            logger.debug("回测异常详情", exc_info=True)
            return 1

        try:
            record = _run_record(index, task_id, result, universe, seed)
        except RepeatError as exc:
            print(f"错误：{exc}（task_id={task_id}）", file=sys.stderr)
            return 1
        except (TypeError, ValueError) as exc:
            # orders 里混进不可 JSON 序列化的值：报一行，不把栈甩给用户。
            print(f"错误：orders 无法序列化（task_id={task_id}）：{exc}",
                  file=sys.stderr)
            logger.debug("orders 序列化异常详情", exc_info=True)
            return 1

        results.append(record)
        print(format_run_line(record))
        logger.info("run%d 完成：hash=%s", index, record["hash"])

    comparison = compare_runs(results)
    print(f"identical={comparison['identical']}")

    if args.json_path is not None:
        payload = {
            "identical": comparison["identical"],
            "runs": comparison["runs"],
            "config": base_config,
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

    return 0 if comparison["identical"] else 1


if __name__ == "__main__":
    sys.exit(main())
