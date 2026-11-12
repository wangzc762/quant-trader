"""配对显著性：两份 walk-forward JSONL 的逐段差异到底算不算真实。

输入是 `backtest_walk_forward` 每段一行 JSON：`label` / `win` / `ret` / `dd` /
`sharpe` / `trades`。按 `label` 取交集配对，默认比较 **test - base**：
`mean_diff` / `sd_diff` / `min_diff` / `max_diff`、bootstrap 95% 置信区间
（有放回重采样，固定 `--seed` 可复现）、精确二项符号检验的双尾 p 值、胜率。

口径：`dd` 越小越好，但本工具**不擅自反号**，只在报告里注明方向，由人解读。
差异是 `test - base`，所以 dd 的负 `mean_diff` 才代表测试组回撤更小。坏行
（非 JSON / 缺 label / 字段非数值 / NaN / inf）跳过并计数，报告末尾打印
`skipped_lines=N`；空行也计入 skipped；同 label 重复出现时最后一条为准。
排序按 base 文件出现顺序，只有两边都有的 label 参与配对。

局限：walk-forward 相邻段共享行情数据，n 段不是 n 个独立样本；报告会提示
「独立样本数远小于 n」，p 值和置信区间只能当参考。

用法：
    python -m backend.scripts.backtest_significance --base a.jsonl --test b.jsonl
    python -m backend.scripts.backtest_significance --base a.jsonl --test b.jsonl \\
        --field dd --bootstrap 0 --seed 7 --json sig.json
退出码：0 正常；1 交集为空/数据不足；2 参数或文件读写错误。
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
        description="按 label 配对两份 walk-forward JSONL，检验逐段差异是否显著。")
    parser.add_argument("--base", required=True, metavar="PATH",
                        help="基准组 JSONL（差异 = test - base）")
    parser.add_argument("--test", required=True, metavar="PATH", help="测试组 JSONL")
    parser.add_argument("--field", default=DEFAULT_FIELD, type=_field_type,
                        metavar="FIELD",
                        help="比较字段：ret（默认）/ dd / sharpe / trades")
    parser.add_argument("--bootstrap", default=DEFAULT_BOOTSTRAP,
                        type=_bootstrap_type, metavar="N",
                        help="bootstrap 重采样次数，0 = 跳过（默认 10000）")
    parser.add_argument("--seed", default=DEFAULT_SEED, type=int, metavar="SEED",
                        help="bootstrap 随机种子（默认 7，固定即可复现）")
    parser.add_argument("--json", dest="json_path", metavar="PATH",
                        help="把同一份结果写成 JSON")
    return parser


def main(argv=None) -> int:
    try:
        args = _build_parser().parse_args(argv)
    except SystemExit as exc:  # argparse 的参数错误统一返回 2，不向外抛
        return int(exc.code or 0)
    try:
        base = load_series(args.base, args.field)
    except OSError as exc:
        print(f"错误：无法读取 --base 文件 {args.base}：{exc}", file=sys.stderr)
        return 2
    try:
        test = load_series(args.test, args.field)
    except OSError as exc:
        print(f"错误：无法读取 --test 文件 {args.test}：{exc}", file=sys.stderr)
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
        payload = {"base": args.base, "test": args.test, **summary}
        try:
            Path(args.json_path).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8")
        except OSError as exc:
            print(f"错误：写入 --json 失败 {args.json_path}：{exc}", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
