"""回测带体检器：把 walk-forward JSONL 里的「坏格」自动挑出来。

为什么需要它
------------
跑批时偶发某一段读数畸低（实测 2024-10→2025-04 读到 −54.56%，同段单独重跑三次
都是 +5.33%），根因查不出、复跑又稳定，只能当污染处理（HANDOFF §67.5）。此前靠
人眼在十几行 JSONL 里认这一格；批次一多、字段一杂，人就漏了。本脚本把那条约定的
纪律变成一条命令：**ret < −35%、或离中位数超过 15pp、或笔数低得离谱的格子，先当
污染，单独复跑确认后才进统计**。

判定口径
--------
`find_suspects` 逐格看三条，命中任一即登记，理由按固定顺序 `below_floor` /
`far_from_median` / `too_few_trades` 写进 `reason`：

1. `below_floor`：`row[field] < --floor`（默认 −35）；
2. `far_from_median`：`abs(row[field] − 中位数) > --median-gap`（默认 15）；
3. `too_few_trades`：给了 `--min-trades`，且该格 `trades` 不是缺失值、且小于它。

中位数用 `pick_baseline`（`statistics.median`）现算：15 个格子里坏一两个时中位数
几乎不动，均值却会被坏格拽下去 —— 基线不该被要抓的东西污染。缺该字段的行不参与
判定（没有读数就无从判断），但仍算在 `n` 里：`n` 是「这批一共几格」，不是「几格
有读数」。

为什么不自动重跑
----------------
重跑要 BacktestEngine + Mongo + K 线快照，一段几十秒，而且同进程换窗口重跑会互相
污染（HANDOFF §29 记过这件事）。把引擎塞进体检器，它就从「读文本的工具」变成
「必须连库的服务」，`--help` 和单测都跑不动。所以边界是**只读 JSONL**：人（或别的
脚本）把可疑格单独重跑一次、落成另一份 JSONL，再用 `--rerun` 喂回来，
`compare_with_rerun` 做配对取证（`delta = rerun − original`，`moved` 标出真的变了
的段）。替换值仍按 §67.5 的约定另存 `*_fixed.jsonl` 并写 `note`；本工具不改任何
输入文件，也不判断「复跑值该不该替换原值」—— 那是人的决定。

口径细节
--------
- 只用标准库，不 import 仓库内模块、不在 import 期做 I/O —— 可以单独拷走运行；
- 数值字段接受 int/float 和数字字符串，bool、NaN、inf 当缺失（不为 True 编数）；
- 坏行（空行、非 `{` 开头、坏 JSON、解析出来不是对象）静默跳过、顺序保留，
  只有 `--band` / `--rerun` 一行都读不出时才报错；
- 同一 label 重复出现时配对取**最后一条**（正常产物 label 唯一，手写文件别把
  整次比对炸掉）；
- `moved` 判据是**严格大于** `tolerance`（默认 0.01），差值正好等于阈值不算变。

用法
----
    .venv\\Scripts\\python.exe -m backend.scripts.backtest_verify ^
        --band data/wf_gate.jsonl
    .venv\\Scripts\\python.exe -m backend.scripts.backtest_verify ^
        --band data/wf_gate.jsonl --rerun data/wf_gate_fixed.jsonl ^
        --json data/wf_gate_verify.json
    .venv\\Scripts\\python.exe -m backend.scripts.backtest_verify ^
        --band data/wf_gate.jsonl --field dd --median-gap 8 --floor -100 ^
        --min-trades 5

退出码：0 正常（有没有可疑格都算正常 —— 可疑是结论，不是运行失败）；
2 参数/文件有问题（文件不存在、`--band` / `--rerun` 读不出任何行、`--field` 为
空、数值参数非法），错误信息一律 stderr 一行「错误：...」。
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

DEFAULT_FIELD = "ret"
#: 离中位数多少 pp 算可疑。**默认关掉**：真实回测带的窗口间波动本来就有 10–20pp，
#: 固定 pp 阈值会把 15 段里的 5 段都标成可疑（2026-11-12 实测），等于没筛。
#: 需要老口径时显式给 `--median-gap 15`。
DEFAULT_MEDIAN_GAP = None
#: 稳健 z 分数阈值：`0.6745 * |x - 中位数| / MAD`。按「这段相对本批的离散度有多离谱」
#: 判，天然随批次尺度自适应 —— 这是默认判据。
DEFAULT_MAD_Z = 4.0
DEFAULT_FLOOR = -35.0
#: `moved` 的阈值：复跑读数与原始读数差超过 0.01（1 个百分点）才算「真的变了」。
DEFAULT_TOLERANCE = 0.01

#: 三条判据在 `reason` 里的名字（顺序即输出顺序）。
REASON_FLOOR = "below_floor"
REASON_MEDIAN = "far_from_median"
REASON_MAD = "far_from_mad"
REASON_TRADES = "too_few_trades"


# ── 小工具 ──────────────────────────────────────────────────────────────────

def _text(value) -> str:
    """转字符串并去空白；None 变空串（不写 "None"）。"""
    return "" if value is None else str(value).strip()


def _as_float(value):
    """转 float；None / bool / 不可转 / NaN / inf 一律 None（不替脏值编数）。

    不 import math：NaN 自己不等于自己，±inf 用相等比较就能认出来。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _as_count(value):
    """计数型字段（trades）：整数原样，`3.0` → 3，非整数保留 float（脏值也别丢）。"""
    number = _as_float(value)
    if number is None:
        return None
    return int(number) if number.is_integer() else number


def _round(value, digits: int = 4):
    """四舍五入并把 `-0.0` 归一成 `0.0`（JSON 里不出现负零）。"""
    if value is None:
        return None
    rounded = round(float(value), digits)
    return 0.0 if rounded == 0 else rounded


def _fmt_num(value) -> str:
    """两位小数；缺值写 `-`。"""
    number = _as_float(value)
    return "-" if number is None else f"{number:.2f}"


def _fmt_signed(value) -> str:
    """带符号两位小数（差值用：`+59.89` / `-0.50`）；缺值写 `-`。"""
    number = _as_float(value)
    return "-" if number is None else f"{number:+.2f}"


def _fmt_count(value) -> str:
    """计数：整数原样，非整数两位小数；缺值写 `-`。"""
    number = _as_count(value)
    if number is None:
        return "-"
    return str(number) if isinstance(number, int) else f"{number:.2f}"


def _same_file(left: str, right: str) -> bool:
    """两个路径是否指向同一个文件（路径不存在也按字面比较，不抛错）。"""
    try:
        return Path(left).resolve() == Path(right).resolve()
    except OSError:
        return Path(left).absolute() == Path(right).absolute()


# ── 纯函数：读入与基线 ──────────────────────────────────────────────────────

def load_rows(path) -> list[dict]:
    """读一份 JSONL，返回其中的 JSON 对象（保持文件顺序）；坏行静默跳过。

    跳过：空行、strip 后不以 `{` 开头的行（数组 / 裸值 / 注释）、坏 JSON、
    解析出来不是 dict 的行。**读文件本身失败**（不存在、权限、坏路径）不吞，
    直接抛 `OSError`，由 CLI 转成 rc 2 —— 静默返回空表会让人对着空报告下结论。

    按 `utf-8-sig` 读（Windows 记事本存过的文件带 BOM），坏字节用替换字符兜底：
    一行脏字节只坏一行，不该让整批读数都看不见。
    """
    rows: list[dict] = []
    with Path(path).open("r", encoding="utf-8-sig", errors="replace") as handle:
        for line in handle:
            text = line.strip()
            if not text or not text.startswith("{"):
                continue
            try:
                row = json.loads(text)
            except (ValueError, TypeError):
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows


def pick_baseline(rows, field: str = DEFAULT_FIELD) -> float | None:
    """取 `field` 的中位数当这一批的基线；没有任何可用读数时返回 None。

    用中位数而不是均值：一小撮坏格能把均值拽下去（本轮 −54.56 那一格就把 15 段
    的均值拉低 4pp），中位数则几乎不动。字段缺失 / 非数值 / NaN / inf 都不进样本；
    空列表、全无该字段 → None（不是 0：0 是一个合法的基线，None 才是「算不出」）。
    """
    values = []
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        number = _as_float(row.get(field))
        if number is not None:
            values.append(number)
    if not values:
        return None
    return float(statistics.median(values))


# ── 纯函数：可疑格 ──────────────────────────────────────────────────────────

def pick_mad(rows, field: str = DEFAULT_FIELD) -> float | None:
    """取这一批的 MAD（中位数绝对偏差），用来把「离群多少」换算成「几倍离散度」。

    MAD = median(|x - median(x)|)。真实读数里常有一两个坏格，标准差会被它们撑大、
    自证清白；MAD 只看到「典型偏离」，坏格反而更容易露出来。全批读数相同 → MAD 是 0，
    此时稳健 z 无定义，调用方按「不判离群」处理（返回 None）。
    """
    values = []
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        number = _as_float(row.get(field))
        if number is not None:
            values.append(number)
    if not values:
        return None
    middle = statistics.median(values)
    deviations = [abs(value - middle) for value in values]
    spread = float(statistics.median(deviations))
    return spread if spread > 0 else None


def robust_zscore(value, baseline, mad) -> float | None:
    """稳健 z 分数：`0.6745 * (value - baseline) / mad`；mad 为 0/None 时返回 None。

    0.6745 是正态下 MAD 与标准差的换算系数，所以 z≈4 大致等于「4 个标准差的离群」，
    但被坏格压不弯 —— 这正是用 MAD 而不是 sd 的理由。
    """
    number = _as_float(value)
    middle = _as_float(baseline)
    spread = _as_float(mad)
    if number is None or middle is None or not spread:
        return None
    return 0.6745 * (number - middle) / spread


def find_suspects(rows, *, field: str = DEFAULT_FIELD,
                  median_gap=DEFAULT_MEDIAN_GAP, floor=DEFAULT_FLOOR,
                  min_trades=None, mad_z=DEFAULT_MAD_Z) -> list[dict]:
    """逐格判定，返回可疑格列表（保持输入顺序），每项带命中的理由。

    每项形状固定：`{"label", "reason", "ret", "dd", "trades"}`。`reason` 是
    命中条件的名字，顺序恒为 `below_floor` → `far_from_median` → `too_few_trades`；
    `ret` / `dd` / `trades` 取该行原始读数（缺失即 None），所以即使 `--field dd`
    结果里也仍能看到同格的收益，便于人判断要不要复跑。

    `median_gap=None` / `floor=None` / `mad_z=None` 表示**关掉**那一条（给换字段
    体检留的出口，例如 `--field sharpe` 时 15pp 的阈值没有意义）；`min_trades=None`
    表示不按笔数判。全批读数完全相同（MAD=0）时 `far_from_mad` 不判 —— 没有离散度
    就没有「几倍离散度」可言。三条都算不出来（缺字段且没给 min_trades）的格子
    不算可疑 —— 没有读数是一个数据缺口，不是一条畸低读数。

    `mad_z` 默认 4.0，是**主判据**：真实回测带 15 段的读数本来就在 ±20pp 里晃，
    固定 pp 阈值（原默认 15）会把 5 段标成可疑、变成噪声；稳健 z 分数按本批离散度
    自适应，实测同一批文件的可疑格从 5 个降到 1 个，且抓到的还是那一格 −54.56。

    中位数由 `pick_baseline` 在**同一批行**上现算（含可疑格本身）：几个坏格拉不动
    中位数，这正是用它的理由；每次调用都重算，不依赖调用方传进来的陈旧基线。
    """
    cells = [row for row in (rows or ()) if isinstance(row, dict)]
    baseline = pick_baseline(cells, field)
    mad = pick_mad(cells, field)
    gap = None if median_gap is None else float(median_gap)
    lower = None if floor is None else float(floor)
    trades_floor = None if min_trades is None else float(min_trades)
    # `mad_z=0` 与 `None` 一样表示关掉这条：0 若被当成阈值，任何非零 z 都会命中，
    # 等于「全部可疑」，那不是使用者给 0 时想要的。
    z_limit = float(mad_z) if mad_z not in (None,) and float(mad_z) > 0 else None

    suspects: list[dict] = []
    for row in cells:
        value = _as_float(row.get(field))
        trades = _as_count(row.get("trades"))
        reasons: list[str] = []
        if value is not None and lower is not None and value < lower:
            reasons.append(REASON_FLOOR)
        if (value is not None and gap is not None and baseline is not None
                and abs(value - baseline) > gap):
            reasons.append(REASON_MEDIAN)
        if value is not None and z_limit is not None:
            score = robust_zscore(value, baseline, mad)
            if score is not None and abs(score) > z_limit:
                reasons.append(REASON_MAD)
        if (trades_floor is not None and trades is not None
                and trades < trades_floor):
            reasons.append(REASON_TRADES)
        if not reasons:
            continue
        suspects.append({
            "label": _text(row.get("label")),
            "reason": reasons,
            "ret": _as_float(row.get("ret")),
            "dd": _as_float(row.get("dd")),
            "trades": trades,
        })
    return suspects


def format_suspects(suspects, *, baseline, n=None) -> str:
    """把 `find_suspects` 的结果排成可读文本，一行一段。

    行格式：`<label>  ret=..  dd=..  trades=..  原因: a,b`；缺字段写 `-`，所以
    老产物（没有 `dd` / `trades`）也能直接打印。没有可疑格时返回**单行**
    `未发现可疑格子（中位数 X.XX，n=..）`。

    `n` 只用于这一行汇总：本函数手里只有可疑格，不知道这批一共几格，所以由调用方
    传（`build_report` / CLI 传总格数）；不传就写 `-`。
    """
    items = [item for item in (suspects or ()) if isinstance(item, dict)]
    if not items:
        count_text = "-" if n is None else str(int(n))
        return f"未发现可疑格子（中位数 {_fmt_num(baseline)}，n={count_text}）"
    lines = []
    for item in items:
        reasons = ",".join(str(reason) for reason in (item.get("reason") or ()))
        lines.append(
            f"{_text(item.get('label'))}"
            f"  ret={_fmt_num(item.get('ret'))}"
            f"  dd={_fmt_num(item.get('dd'))}"
            f"  trades={_fmt_count(item.get('trades'))}"
            f"  原因: {reasons}")
    return "\n".join(lines)


# ── 纯函数：复跑配对 ────────────────────────────────────────────────────────

def _value_by_label(rows, field: str) -> dict[str, float]:
    """`label → field` 表；缺 label / 缺数值的行不进表，同 label 后一条覆盖前一条。"""
    table: dict[str, float] = {}
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        label = _text(row.get("label"))
        value = _as_float(row.get(field))
        if not label or value is None:
            continue
        table[label] = value
    return table


def compare_with_rerun(rows, rerun_rows, *, field: str = DEFAULT_FIELD,
                       tolerance=DEFAULT_TOLERANCE) -> list[dict]:
    """按 label 配对新旧两份读数，返回逐段差异（`delta = rerun - original`）。

    - 只返回**两边都有**的 label（单边读数算不出差，也不该被当成 0），
      按 label 字典序排序 —— label 是 `YYYY-MM-DD_YYYY-MM-DD`，字典序即时间序；
    - `moved = abs(delta) > tolerance`（默认 0.01；正好等于阈值不算变）；
    - 缺 label、或该边缺这个字段的数值的行不参与配对；
    - 同一 label 重复出现时以最后一条为准（正常产物 label 唯一）。
    """
    original = _value_by_label(rows, field)
    rerun = _value_by_label(rerun_rows, field)
    limit = float(tolerance)
    comparison: list[dict] = []
    for label in sorted(set(original) & set(rerun)):
        before = original[label]
        after = rerun[label]
        delta = after - before
        comparison.append({
            "label": label,
            "original": before,
            "rerun": after,
            "delta": _round(delta),
            "moved": abs(delta) > limit,
        })
    return comparison


def format_rerun_comparison(comparison, *, tolerance=DEFAULT_TOLERANCE,
                            rerun=None) -> str:
    """把配对差异排成可读文本；没有可配对段时给一行说明而不是空输出。

    首行是汇总（配了几段、几段 `moved`），其后一行一段。`moved=是` 就是「这格
    复跑后和原始读数对不上，原值大概被污染了」。
    """
    items = [item for item in (comparison or ()) if isinstance(item, dict)]
    source = f"rerun={_text(rerun)}" if rerun else "rerun"
    if not items:
        return (f"配对复跑（{source}）：没有可配对的 label"
                "（两份文件要是同一套段划分，label 形如 2023-01-01_2023-07-01）")
    moved = sum(1 for item in items if item.get("moved"))
    lines = [
        f"配对复跑（{source}，delta = rerun - original，"
        f"容差 {_fmt_num(tolerance)}）：配对 {len(items)} 段，变动 {moved} 段",
    ]
    for item in items:
        lines.append(
            f"{_text(item.get('label'))}"
            f"  original={_fmt_num(item.get('original'))}"
            f"  rerun={_fmt_num(item.get('rerun'))}"
            f"  delta={_fmt_signed(item.get('delta'))}"
            f"  moved={'是' if item.get('moved') else '否'}")
    return "\n".join(lines)


# ── 纯函数：报告 ────────────────────────────────────────────────────────────

def build_report(band, rows, *, field: str = DEFAULT_FIELD,
                 median_gap=DEFAULT_MEDIAN_GAP, floor=DEFAULT_FLOOR,
                 min_trades=None, mad_z=DEFAULT_MAD_Z, rerun=None,
                 rerun_rows=None, tolerance=DEFAULT_TOLERANCE) -> dict:
    """拼报告 dict（stdout 与 `--json` 共用这一份，避免两处各算一遍）。

    形状：`band`（路径）/ `field` / `n`（格子数）/ `baseline`（中位数）/ `mad` /
    `thresholds` / `suspects` / `rerun`（路径，没有则 None）/ `rerun_comparison`。
    没有复跑数据时 `rerun_comparison` 是**空列表**（不是 None），下游不用判两种形状。
    """
    cells = [row for row in (rows or ()) if isinstance(row, dict)]
    baseline = pick_baseline(cells, field)
    mad = pick_mad(cells, field)
    suspects = find_suspects(cells, field=field, median_gap=median_gap,
                             floor=floor, min_trades=min_trades, mad_z=mad_z)
    comparison: list[dict] = []
    if rerun_rows is not None:
        comparison = compare_with_rerun(cells, rerun_rows, field=field,
                                        tolerance=tolerance)
    return {
        "band": _text(band),
        "field": field,
        "n": len(cells),
        "baseline": baseline,
        "mad": mad,
        "thresholds": {
            "median_gap": None if median_gap is None else float(median_gap),
            "floor": None if floor is None else float(floor),
            "min_trades": None if min_trades is None else _as_count(min_trades),
            "mad_z": None if mad_z is None else float(mad_z),
        },
        "suspects": suspects,
        "rerun": _text(rerun) or None,
        "rerun_comparison": comparison,
    }


# ── CLI ─────────────────────────────────────────────────────────────────────

def _finite_float(value: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(
            f"需要数字，收到 {value!r}") from None
    if number != number or number in (float("inf"), float("-inf")):
        raise argparse.ArgumentTypeError(f"需要有限数字，收到 {value!r}")
    return number


def _non_negative_float(value: str) -> float:
    number = _finite_float(value)
    if number < 0:
        raise argparse.ArgumentTypeError(f"不能为负数，收到 {value!r}")
    return number


def _non_negative_int(value: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(
            f"需要整数，收到 {value!r}") from None
    if number < 0:
        raise argparse.ArgumentTypeError(f"不能为负数，收到 {value!r}")
    return number


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.backtest_verify",
        description="回测带体检：读 walk-forward JSONL，按中位数与硬阈值挑出可疑格；"
                    "给了 --rerun 时按 label 配对，标出复跑后变动的段。",
        epilog=("示例：python -m backend.scripts.backtest_verify "
                "--band wf.jsonl --rerun wf_fixed.jsonl --json verify.json"))
    parser.add_argument("--band", required=True, metavar="PATH",
                        help="待体检的 walk-forward JSONL（一行一段；必需）")
    parser.add_argument("--rerun", default=None, metavar="PATH",
                        help="复跑产物 JSONL；给了就按 label 配对并标出 moved 的段")
    parser.add_argument("--field", default=DEFAULT_FIELD, metavar="FIELD",
                        help=f"用哪个字段判定与配对（默认 {DEFAULT_FIELD}；"
                             "换 dd/sharpe 时记得同时改 --median-gap/--floor）")
    parser.add_argument("--mad-z", dest="mad_z", type=_non_negative_float,
                        default=DEFAULT_MAD_Z, metavar="Z",
                        help=f"稳健 z 分数（0.6745*|x-中位数|/MAD）超过这个值算可疑"
                             f"（默认 {DEFAULT_MAD_Z:g}；给 0 会关掉这条）")
    parser.add_argument("--median-gap", dest="median_gap",
                        type=_non_negative_float, default=DEFAULT_MEDIAN_GAP,
                        metavar="PP",
                        help="离中位数超过这么多 pp 算可疑（默认不给：真实带的窗口"
                             "间波动就有 10–20pp，固定阈值误报太多）")
    parser.add_argument("--floor", type=_finite_float, default=DEFAULT_FLOOR,
                        metavar="PP",
                        help=f"低于这个读数直接算可疑（默认 {DEFAULT_FLOOR:g}）")
    parser.add_argument("--min-trades", dest="min_trades",
                        type=_non_negative_int, default=None, metavar="N",
                        help="笔数低于 N 算可疑（默认不给：不按笔数判）")
    parser.add_argument("--json", dest="json_path", default=None, metavar="PATH",
                        help="把同一份报告写成 JSON（UTF-8，不转义中文）")
    return parser


def _fail(message: str) -> int:
    """致命错误：stderr 一行「错误：...」+ 退出码 2（不抛栈）。"""
    print(f"错误：{message}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    try:
        args = _build_parser().parse_args(argv)
    except SystemExit as exc:
        # argparse 已经打过 usage/错误：--help 是 0，缺值/类型错是 2。
        # 转成返回值，main(argv) 的契约始终是「返回 int」。
        return 0 if not exc.code else 2

    band_path = _text(args.band)
    if not band_path:
        return _fail("--band 不能为空")
    field = _text(args.field)
    if not field:
        return _fail("--field 不能为空字符串（默认 ret）")
    rerun_path = _text(args.rerun)
    json_path = _text(args.json_path)

    # 路径冲突要在读/写之前挡住：--rerun 指回 --band 会得到一整列「0 变动」的
    # 假结论；--json 指回输入会把原产物覆盖成报告（不可逆）。
    if rerun_path and _same_file(band_path, rerun_path):
        return _fail(f"--rerun 不能与 --band 是同一个文件：{rerun_path}")
    if json_path:
        for name, other in (("--band", band_path), ("--rerun", rerun_path)):
            if other and _same_file(json_path, other):
                return _fail(f"--json 不能与 {name} 是同一个文件：{json_path}")

    try:
        rows = load_rows(band_path)
    except (OSError, UnicodeError) as exc:
        return _fail(f"读不了 --band {band_path}：{exc}")
    if not rows:
        return _fail(f"--band {band_path} 里没有一行可用的 JSON 对象"
                     "（每行须以 { 开头且是合法 JSON 对象）")

    rerun_rows = None
    if rerun_path:
        try:
            rerun_rows = load_rows(rerun_path)
        except (OSError, UnicodeError) as exc:
            return _fail(f"读不了 --rerun {rerun_path}：{exc}")
        if not rerun_rows:
            return _fail(f"--rerun {rerun_path} 里没有一行可用的 JSON 对象")

    report = build_report(
        band_path, rows, field=field, median_gap=args.median_gap,
        floor=args.floor, min_trades=args.min_trades, mad_z=args.mad_z,
        rerun=rerun_path or None, rerun_rows=rerun_rows)

    if rerun_rows is not None and not report["rerun_comparison"]:
        print("warning：--band 与 --rerun 没有共同的 label，配对为空"
              "（确认两份文件来自同一套段划分）", file=sys.stderr)

    suspects = report["suspects"]
    min_trades_text = "-" if args.min_trades is None else str(args.min_trades)
    lines = [
        f"回测体检  band={band_path}",
        f"字段={field}  格子数={report['n']}  "
        f"基线（中位数）={_fmt_num(report['baseline'])}",
        f"阈值  floor={_fmt_num(args.floor)}  "
        f"mad-z={_fmt_num(args.mad_z)}  "
        f"median-gap={_fmt_num(args.median_gap)}  "
        f"min-trades={min_trades_text}",
        "",
    ]
    if suspects:
        lines.append(f"可疑格子 {len(suspects)} 个（共 {report['n']} 格）：")
    lines.append(format_suspects(suspects, baseline=report["baseline"],
                                 n=report["n"]))
    if rerun_rows is not None:
        lines.append("")
        lines.append(format_rerun_comparison(
            report["rerun_comparison"], tolerance=DEFAULT_TOLERANCE,
            rerun=rerun_path))
    print("\n".join(lines))

    if json_path:
        target = Path(json_path)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8")
        except OSError as exc:
            return _fail(f"写不了 --json {json_path}：{exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
