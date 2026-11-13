"""配对显著性：两份（或多份）walk-forward JSONL 的逐段差异到底算不算真实。

输入是 `backtest_walk_forward` 每段一行 JSON：`label` / `win` / `ret` / `dd` /
`sharpe` / `trades`。按 `label` 取交集配对，默认比较 **test - base**：
`mean_diff` / `sd_diff` / `min_diff` / `max_diff`、bootstrap 95% 置信区间
（有放回重采样，固定 `--seed` 可复现）、精确二项符号检验的双尾 p 值、胜率。

`--test` 可重复。只给**一次**时走历史路径：报告文本、错误文本、退出码都与旧版
逐字节相同。给**两次及以上**时输出一张对比表，每个候选一行，列依次为 `test`
（文件 basename）、`field`、`n_pairs`、`mean_diff`、`ci_low`、`ci_high`（即
「CI low / CI high」）、`win_rate`、`p_value`、`verdict`；行序 = 命令行里
`--test` 的出现顺序，「重叠窗口」的提醒只在表底打一次。多候选 `--json` 写
`{"base", "field", "rows"}`，每行是单候选 JSON 里那套统计键 + `test`（路径），
单候选 JSON 的键一个不少（`verdict` 只出现在表里，不写进 JSON）。

判定规则（`verdict_of`，只用于多候选表）：符号检验双尾 p < 0.05 **且**（算了
bootstrap 时）95% CI 不含 0 才算显著；显著后按 `mean_diff` 的符号定方向 ——
`ret` / `sharpe` 正差为 `better`，`dd` **反号**（负差 = 回撤更小 = `better`），
`trades` 没有优劣方向、永远 `indistinguishable`。与 base 零重叠的候选写
`no_overlap`：那是「没法比」，不是「比过但不显著」，混成一个词会被误读。

口径：`dd` 越小越好，但本工具**不擅自反号**，只在报告里注明方向，由人解读。
差异是 `test - base`，所以 dd 的负 `mean_diff` 才代表测试组回撤更小。坏行
（非 JSON / 缺 label / 字段非数值 / NaN / inf）跳过并计数，报告末尾打印
`skipped_lines=N`；空行也计入 skipped；同 label 重复出现时最后一条为准。
排序按 base 文件出现顺序，只有两边都有的 label 参与配对。

局限：walk-forward 相邻段共享行情数据，n 段不是 n 个独立样本；报告会提示
「独立样本数远小于 n」，p 值和置信区间只能当参考。多候选表里各行的 p 值也
不是多重比较校正后的结果，横向比「谁的 p 更小」没有意义。

用法：
    python -m backend.scripts.backtest_significance --base a.jsonl --test b.jsonl
    python -m backend.scripts.backtest_significance --base a.jsonl --test b.jsonl \\
        --field dd --bootstrap 0 --seed 7 --json sig.json
    python -m backend.scripts.backtest_significance --base a.jsonl \\
        --test b.jsonl --test c.jsonl --test d.jsonl --field dd
退出码：0 正常；2 参数或文件读写错误。单候选模式保留历史行为：label 交集为空
返回 1。多候选模式把「某份 --test 文件一行可用读数都没有」（整份解析不了）和
「所有候选都与 base 零重叠」当用法错误返回 2；单个候选零重叠只在表里标
`no_overlap`，不中断整张表。
"""
from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import sys
import unicodedata
from pathlib import Path

FIELDS = ("ret", "dd", "sharpe", "trades")
DEFAULT_FIELD = "ret"
DEFAULT_BOOTSTRAP = 10000
DEFAULT_SEED = 7
#: 方向只用于报告提示，不影响计算（尤其不会给 dd 反号）。
DIRECTIONS = {
    "ret": "越大越好（正值 = test 收益更高）",
    "dd": "越小越好（负值 = test 回撤更小；本工具不反号）",
    "sharpe": "越大越好（正值 = test 风险调整收益更高）",
    "trades": "中性参考（只反映换手差异，没有优劣方向）",
}
DEFAULT_DIRECTION = "方向未定义（请人工解读）"

#: 判定「显著」的双尾阈值，与报告里的 95% CI 同一口径（没有别的出处）。
ALPHA = 0.05
VERDICT_BETTER = "better"
VERDICT_WORSE = "worse"
VERDICT_INDISTINGUISHABLE = "indistinguishable"
#: 多候选表专用：该候选与 base 的 label 一个都对不上（是「没法比」而非「不显著」）。
VERDICT_NO_OVERLAP = "no_overlap"
VERDICTS = (VERDICT_BETTER, VERDICT_WORSE, VERDICT_INDISTINGUISHABLE,
            VERDICT_NO_OVERLAP)
#: 对比表的列（标题、对齐）；顺序即输出顺序，值从 `summarize()` 的字典里取。
TABLE_COLUMNS = (
    ("test", "left"), ("field", "left"), ("n_pairs", "right"),
    ("mean_diff", "right"), ("ci_low", "right"), ("ci_high", "right"),
    ("win_rate", "right"), ("p_value", "right"), ("verdict", "left"),
)


class Series(dict):
    """`label -> 数值` 表，附带 `skipped` 坏行计数（仍然是 dict）。"""

    def __init__(self, *args, skipped: int = 0, **kwargs):
        super().__init__(*args, **kwargs)
        self.skipped = skipped


def _text(value) -> str:
    return "" if value is None else str(value).strip()


def _as_float(value):
    """转 float；None / bool / 不可转 / NaN / inf 一律 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def load_series(path, field: str) -> dict:
    """读 JSONL 返回 `{label: float}`；坏行跳过并计入 `.skipped`。

    非 JSON、非对象、带 `error`、缺 label、字段缺失/非数值/NaN/inf 都算坏行；
    空行也计入 skipped；同一 label 重复出现时后一条覆盖前一条。
    """
    table = Series()
    with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
        for line in fh:
            text = line.strip()
            if not text:
                table.skipped += 1
                continue
            try:
                row = json.loads(text)
            except (json.JSONDecodeError, TypeError, ValueError):
                table.skipped += 1
                continue
            if not isinstance(row, dict) or "error" in row:
                table.skipped += 1
                continue
            label = _text(row.get("label"))
            value = _as_float(row.get(field))
            if not label or value is None:
                table.skipped += 1
                continue
            table[label] = value
    return table


def pair(base: dict, test: dict) -> list:
    """按 base 出现顺序取交集，返回 `[(label, base_value, test_value), ...]`。"""
    return [(label, base[label], test[label]) for label in base if label in test]


def _percentile(sorted_values, q: float):
    """线性插值分位数；空列表返回 None。"""
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    position = (len(sorted_values) - 1) * q
    lower, upper = math.floor(position), math.ceil(position)
    if lower == upper:
        return float(sorted_values[lower])
    weight = position - lower
    return sorted_values[lower] * (1.0 - weight) + sorted_values[upper] * weight


def bootstrap_ci(diffs, n: int, seed: int):
    """对 `mean(diffs)` 做 n 次有放回重采样，返回 95% 百分位区间。

    `n <= 0` 或没有差异时返回 `(None, None)`（跳过）。固定 seed 时完全可复现：
    使用局部 `random.Random`，不碰全局随机状态。
    """
    values = [float(value) for value in diffs]
    if n is None or int(n) <= 0 or not values:
        return (None, None)
    rng = random.Random(seed)
    size = len(values)
    means = []
    for _ in range(int(n)):
        total = 0.0
        for _ in range(size):
            total += values[rng.randrange(size)]
        means.append(total / size)
    means.sort()
    return (_percentile(means, 0.025), _percentile(means, 0.975))


def sign_test(diffs) -> dict:
    """精确二项符号检验（双尾，不用正态近似）。

    零差异不参与符号计数（`zero` 单独返回）；n=0 时约定 `p_value=1.0`：
    没有有效符号就没有拒绝原假设的证据，调用方也不必处理异常。
    """
    positive = sum(1 for value in diffs if value > 0)
    negative = sum(1 for value in diffs if value < 0)
    zero = sum(1 for value in diffs if value == 0)
    n = positive + negative
    if n == 0:
        return {"positive": positive, "negative": negative, "zero": zero,
                "n": 0, "p_value": 1.0, "method": "exact_binomial"}
    tail = sum(math.comb(n, i) for i in range(min(positive, negative) + 1))
    return {"positive": positive, "negative": negative, "zero": zero, "n": n,
            "p_value": min(1.0, 2.0 * tail / float(2 ** n)), "method": "exact_binomial"}


def _round(value, digits: int = 4):
    if value is None:
        return None
    number = float(value)
    rounded = round(number, digits) if math.isfinite(number) else None
    return 0.0 if rounded == 0 else rounded


def summarize(pairs, *, field: str = DEFAULT_FIELD,
              bootstrap: int = DEFAULT_BOOTSTRAP, seed: int = DEFAULT_SEED,
              skipped_lines: int = 0) -> dict:
    """把 `pair()` 的结果汇成报告/JSON 共用的字典（差异 = test - base）。"""
    diffs = [float(test_value) - float(base_value)
             for _, base_value, test_value in list(pairs)]
    n = len(diffs)
    resamples = max(0, int(bootstrap or 0))
    sign = sign_test(diffs)
    skipped = resamples <= 0 or n == 0
    ci_low = ci_high = None
    if not skipped:
        ci_low, ci_high = bootstrap_ci(diffs, resamples, seed)
    return {
        "field": field,
        "diff_definition": "test - base",
        "direction": DIRECTIONS.get(field, DEFAULT_DIRECTION),
        "n": n,
        "mean_diff": _round(statistics.mean(diffs)) if n else None,
        "sd_diff": _round(statistics.stdev(diffs)) if n > 1 else None,
        "min_diff": _round(min(diffs)) if n else None,
        "max_diff": _round(max(diffs)) if n else None,
        "bootstrap": {"resamples": resamples, "seed": int(seed),
                      "ci_low": _round(ci_low), "ci_high": _round(ci_high),
                      "skipped": skipped},
        "sign_test": {
            "positive": sign["positive"], "negative": sign["negative"],
            "zero": sign["zero"], "n": sign["n"],
            "p_value": _round(sign["p_value"], 6),
            "method": sign["method"],
        },
        "win_rate": _round(sign["positive"] / n) if n else None,
        "skipped_lines": int(skipped_lines or 0),
    }


def _display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _render_rows(rows) -> str:
    """两列等宽表：中文按显示宽度补齐，避免中英文混排错位。"""
    width = max(_display_width(label) for label, _ in rows)
    return "\n".join((label + " " * (width - _display_width(label) + 4) + value)
                     .rstrip() for label, value in rows)


def _fmt_num(value, digits: int = 4) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "-"
    return f"{number:+.{digits}f}" if math.isfinite(number) else "-"


def format_report(summary: dict) -> str:
    """输出等宽表格 + 中文标签；末尾固定 `skipped_lines=N`。"""
    summary = summary or {}
    field = summary.get("field") or DEFAULT_FIELD
    direction = summary.get("direction") or DIRECTIONS.get(field, DEFAULT_DIRECTION)
    n = int(summary.get("n") or 0)
    boot = summary.get("bootstrap") or {}
    sign = summary.get("sign_test") or {}
    if boot.get("skipped") or boot.get("ci_low") is None:
        ci_text = "skipped"
    else:
        ci_text = f"[{_fmt_num(boot.get('ci_low'))}, {_fmt_num(boot.get('ci_high'))}]"
    if boot.get("skipped"):
        boot_text = "skipped" if int(boot.get("resamples") or 0) <= 0 else "skipped (n=0)"
    else:
        boot_text = f"{boot.get('resamples')}（seed={boot.get('seed')}）"
    p_value = sign.get("p_value")
    rate = summary.get("win_rate")
    rows = [
        ("n（配对段数）", str(n)),
        ("差异口径", "test - base"),
        ("mean_diff（均值）", _fmt_num(summary.get("mean_diff"))),
        ("sd_diff（样本标准差）", _fmt_num(summary.get("sd_diff"))),
        ("min_diff", _fmt_num(summary.get("min_diff"))),
        ("max_diff", _fmt_num(summary.get("max_diff"))),
        ("bootstrap 95% CI", ci_text),
        ("bootstrap 重采样", boot_text),
        ("符号检验 正/负/零", "%s / %s / %s" % (sign.get("positive", 0),
                                                sign.get("negative", 0),
                                                sign.get("zero", 0))),
        ("符号检验 双尾 p", "n/a" if p_value is None else f"{float(p_value):.6f}"),
        ("胜率（正段占比）",
         "-" if rate is None else f"{float(rate) * 100:.1f}%"),
    ]
    header = ["配对显著性报告（差异 = test - base）", f"字段: {field} -- {direction}",
              "=" * 60]
    if n > 1:
        warning = (
            f"注意：{n} 段是重叠窗口（walk-forward 相邻段共享数据），"
            "独立样本数远小于 n；\n"
            "      bootstrap 区间偏窄、符号检验 p 值偏小，"
            "不要当成独立重复实验的证据。")
    else:
        warning = (f"注意：只有 {n} 段，统计量不足以判断；"
                   "而且 walk-forward 的段间仍是重叠窗口。")
    return "\n".join(header + [_render_rows(rows), "-" * 60, warning,
                               f"skipped_lines={summary.get('skipped_lines', 0)}"])


def verdict_of(summary: dict) -> str:
    """把一份 `summarize()` 结果判成 better / worse / indistinguishable。

    规则：符号检验双尾 `p_value < ALPHA`，**且**（算了 bootstrap 时）95% CI 不含
    0，才算显著；显著后按 `mean_diff` 的符号定方向 —— `ret` / `sharpe` 正差更好，
    `dd` 反号（**负**差 = 回撤更小 = 更好），`trades` 只反映换手、没有优劣方向，
    永远 `indistinguishable`。`n == 0` 返回 `no_overlap`：零重叠是「没法比」，
    不是「比过但不显著」。

    缺键/坏值一律落到 `indistinguishable`，不抛异常 —— 多候选表不能因为某一行
    少个字段就整张崩掉。
    """
    summary = summary or {}
    try:
        n = int(summary.get("n") or 0)
    except (TypeError, ValueError):
        n = 0
    if n <= 0:
        return VERDICT_NO_OVERLAP
    field = summary.get("field") or DEFAULT_FIELD
    sign = summary.get("sign_test") or {}
    p_number = _as_float(sign.get("p_value"))
    mean_number = _as_float(summary.get("mean_diff"))
    if p_number is None or mean_number is None:
        return VERDICT_INDISTINGUISHABLE
    if p_number >= ALPHA or mean_number == 0:
        return VERDICT_INDISTINGUISHABLE
    boot = summary.get("bootstrap") or {}
    low = _as_float(boot.get("ci_low"))
    high = _as_float(boot.get("ci_high"))
    if low is not None and high is not None and low <= 0.0 <= high:
        return VERDICT_INDISTINGUISHABLE
    if field == "trades":
        # 换手差没有优劣方向：显著也只能说「不一样」，不能说「更好」。
        return VERDICT_INDISTINGUISHABLE
    better_if_positive = field != "dd"
    return VERDICT_BETTER if (mean_number > 0) == better_if_positive else VERDICT_WORSE


def _basename(path) -> str:
    """只取文件名：`a/b.jsonl` 和 `a\\b.jsonl` 都得到 `b.jsonl`。"""
    text = str(path or "").strip()
    for separator in ("/", "\\"):
        text = text.rsplit(separator, 1)[-1]
    return text


def _pad(text: str, width: int, align: str) -> str:
    """按显示宽度补齐（中文占 2 列），左/右对齐。"""
    gap = max(0, width - _display_width(text))
    return text + " " * gap if align == "left" else " " * gap + text


def _table_cells(row: dict) -> list:
    """一行结果 → 与 `TABLE_COLUMNS` 对齐的 9 个单元格；缺值写占位符。"""
    row = row or {}
    boot = row.get("bootstrap") or {}
    sign = row.get("sign_test") or {}
    try:
        n_pairs = str(int(row.get("n") or 0))
    except (TypeError, ValueError):
        n_pairs = "-"
    rate = _as_float(row.get("win_rate"))
    p_value = _as_float(sign.get("p_value"))
    return [
        _basename(row.get("test")),
        str(row.get("field") or DEFAULT_FIELD),
        n_pairs,
        _fmt_num(row.get("mean_diff")),
        _fmt_num(boot.get("ci_low")),
        _fmt_num(boot.get("ci_high")),
        "-" if rate is None else f"{rate * 100:.1f}%",
        "n/a" if p_value is None else f"{p_value:.6f}",
        verdict_of(row),
    ]


def format_table(results, base=None) -> str:
    """多候选对比表（纯函数：只吃 `[{**summarize(), "test": 路径}, ...]`）。

    行序原样保留（= 命令行里 `--test` 的出现顺序），一行一个候选；列见
    `TABLE_COLUMNS`。`base` 给了就多打一行 `base: ...`，报告离手后还能认出来源。
    「重叠窗口」提醒只打一次、固定在表底；零重叠的候选额外在表下点名（它们仍
    在表里有 `n_pairs=0` / `no_overlap` 一行，不中断整张表）。

    空列表返回一行「没有候选行」的提示；缺键/坏值写 `-`/`n/a`，都不抛异常 ——
    这是给人看的最后一道出口，宁可少一格也不要在这里崩。
    """
    if isinstance(results, dict):
        results = [results]
    rows = [row for row in (results or ()) if isinstance(row, dict)]
    field = str(rows[0].get("field") or DEFAULT_FIELD) if rows else DEFAULT_FIELD
    direction = DIRECTIONS.get(field, DEFAULT_DIRECTION)
    titles = [title for title, _ in TABLE_COLUMNS]
    body = [_table_cells(row) for row in rows]
    widths = [max([_display_width(titles[index])]
                  + [_display_width(cells[index]) for cells in body])
              for index in range(len(titles))]
    table_width = sum(widths) + 2 * (len(widths) - 1)

    def render(cells) -> str:
        return "  ".join(_pad(cell, widths[index], TABLE_COLUMNS[index][1])
                         for index, cell in enumerate(cells)).rstrip()

    lines = [f"配对显著性对比（差异 = test - base）  候选={len(rows)}"]
    if base:
        lines.append(f"base: {base}")
    lines.append(f"字段: {field} -- {direction}")
    lines.append("=" * table_width)
    if not rows:
        lines.append("（没有候选行：至少给一个 --test）")
        return "\n".join(lines)
    lines.extend([render(titles), "-" * table_width])
    lines.extend(render(cells) for cells in body)
    lines.append("-" * table_width)
    lost = [cells[0] for cells in body if cells[2] == "0"]
    if lost:
        lines.append("警告：以下候选与 base 零重叠（label 一个都对不上），"
                     "只在表里占一行 no_overlap：")
        lines.append("      " + "、".join(lost))
    lines.extend([
        f"规则：better/worse 需同时满足「符号检验双尾 p < {ALPHA:g}」与"
        "「bootstrap 95% CI 不含 0」",
        "      （--bootstrap 0 时只有 p 值这一道闸门）；dd 负差算更好，"
        "ret/sharpe 正差算更好，",
        "      trades 没有优劣方向；no_overlap = 该候选与 base 的 label 一个都对不上。",
        "注意：每个候选的 n 段都是重叠窗口（walk-forward 相邻段共享数据），"
        "独立样本数远小于 n；",
        "      bootstrap 区间偏窄、符号检验 p 值偏小，"
        "不要当成独立重复实验的证据。",
    ])
    return "\n".join(lines)


def _field_type(value: str) -> str:
    if value not in FIELDS:
        raise argparse.ArgumentTypeError(
            "未知字段 %r；可选：%s" % (value, ", ".join(FIELDS)))
    return value


def _bootstrap_type(value: str) -> int:
    try:
        count = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("bootstrap 次数必须是整数")
    if count < 0:
        raise argparse.ArgumentTypeError("bootstrap 次数必须 >= 0")
    return count


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.backtest_significance",
        description="按 label 配对两份 walk-forward JSONL，检验逐段差异是否显著；"
                    "--test 可重复，给多次时输出多候选对比表。")
    parser.add_argument("--base", required=True, metavar="PATH",
                        help="基准组 JSONL（差异 = test - base）")
    parser.add_argument("--test", dest="tests", required=True, action="append",
                        metavar="PATH",
                        help="测试组 JSONL；可重复：给一次 = 单组报告（与旧版逐字节"
                             "相同），给两次及以上 = 多候选对比表")
    parser.add_argument("--field", default=DEFAULT_FIELD, type=_field_type,
                        metavar="FIELD",
                        help="比较字段：ret（默认）/ dd / sharpe / trades")
    parser.add_argument("--bootstrap", default=DEFAULT_BOOTSTRAP,
                        type=_bootstrap_type, metavar="N",
                        help="bootstrap 重采样次数，0 = 跳过（默认 10000）")
    parser.add_argument("--seed", default=DEFAULT_SEED, type=int, metavar="SEED",
                        help="bootstrap 随机种子（默认 7，固定即可复现）")
    parser.add_argument("--json", dest="json_path", metavar="PATH",
                        help="把同一份结果写成 JSON（多候选时是 {base, field, rows}）")
    return parser


def _run_single(args, test_path) -> int:
    """单候选：历史路径，报告/错误文本/退出码都保持原样（逐字节）。"""
    try:
        base = load_series(args.base, args.field)
    except OSError as exc:
        print(f"错误：无法读取 --base 文件 {args.base}：{exc}", file=sys.stderr)
        return 2
    try:
        test = load_series(test_path, args.field)
    except OSError as exc:
        print(f"错误：无法读取 --test 文件 {test_path}：{exc}", file=sys.stderr)
        return 2

    pairs = pair(base, test)
    if not pairs:
        print("错误：两份文件的 label 交集为空，无法配对"
              f"（base 有效 {len(base)} 段，test 有效 {len(test)} 段）。",
              file=sys.stderr)
        print("提示：确认 --base / --test 来自同一套段划分，label 形如 "
              "2023-01-01_2023-07-01。", file=sys.stderr)
        print(f"skipped_lines={base.skipped + test.skipped}", file=sys.stderr)
        return 1

    summary = summarize(pairs, field=args.field, bootstrap=args.bootstrap,
                        seed=args.seed,
                        skipped_lines=base.skipped + test.skipped)
    print(format_report(summary))
    if args.json_path:
        payload = {"base": args.base, "test": test_path, **summary}
        try:
            Path(args.json_path).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8")
        except OSError as exc:
            print(f"错误：写入 --json 失败 {args.json_path}：{exc}", file=sys.stderr)
            return 2
    return 0


def _run_multi(args, test_paths) -> int:
    """多候选：一张对比表 + 一份 `{"base", "field", "rows"}` JSON。

    与单候选的差别只在这条路径上：整份文件没有一行可用读数（解析不了）和「所有
    候选都零重叠」当用法错误（rc 2）；单个候选零重叠只标 `no_overlap` 行，不中断
    整张表 —— 一份候选少了几段不该让另外几份的比较白跑。
    """
    try:
        base = load_series(args.base, args.field)
    except OSError as exc:
        print(f"错误：无法读取 --base 文件 {args.base}：{exc}", file=sys.stderr)
        return 2
    if not base:
        # 基准一行可用读数都没有：所有候选都会变成零重叠，表本身没有意义。
        print(f"错误：--base 文件里没有可用读数：{args.base}"
              f"（跳过 {base.skipped} 行）", file=sys.stderr)
        return 2

    rows, broken, total_skipped = [], [], base.skipped
    for path in test_paths:
        try:
            series = load_series(path, args.field)
        except OSError as exc:
            print(f"错误：无法读取 --test 文件 {path}：{exc}", file=sys.stderr)
            return 2
        total_skipped += series.skipped
        if not series:
            broken.append((path, series.skipped))
            continue
        pairs = pair(base, series)
        rows.append({"test": str(path),
                     **summarize(pairs, field=args.field,
                                 bootstrap=args.bootstrap, seed=args.seed,
                                 skipped_lines=base.skipped + series.skipped)})
    if broken:
        for path, skipped in broken:
            print(f"错误：--test 文件里没有可用读数：{path}（跳过 {skipped} 行）",
                  file=sys.stderr)
        return 2

    if not any(int(row.get("n") or 0) for row in rows):
        print("错误：所有候选与 --base 的 label 交集都为空，无法配对"
              f"（base 有效 {len(base)} 段）。", file=sys.stderr)
        print("提示：确认 --base / --test 来自同一套段划分，label 形如 "
              "2023-01-01_2023-07-01。", file=sys.stderr)
        print(f"skipped_lines={total_skipped}", file=sys.stderr)
        return 2

    print(format_table(rows, base=args.base))
    print(f"skipped_lines={total_skipped}")
    if args.json_path:
        payload = {"base": args.base, "field": args.field, "rows": rows}
        try:
            Path(args.json_path).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8")
        except OSError as exc:
            print(f"错误：写入 --json 失败 {args.json_path}：{exc}", file=sys.stderr)
            return 2
    return 0


def main(argv=None) -> int:
    try:
        args = _build_parser().parse_args(argv)
    except SystemExit as exc:  # argparse 的参数错误统一返回 2，不向外抛
        return int(exc.code or 0)
    test_paths = [str(path) for path in (args.tests or ())]
    if len(test_paths) == 1:
        return _run_single(args, test_paths[0])
    return _run_multi(args, test_paths)


if __name__ == "__main__":
    raise SystemExit(main())
