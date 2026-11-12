"""随机抽签噪声带对比：真实排序的优势，到底有没有超出「换种子」的抖动。

为什么需要它
------------
`backtest_walk_forward` 能把一套配置切成几十个重叠窗口，但它只回答「同一配置
在窗口间抖了多少」。真正要判的是另一件事：**score 排序相对随机排序的领先，
是不是比随机种子之间的差距更大**。为此要跑几条只在
`--selection-rank random --selection-seed N` 上不同的 band（null draws）：
它们是同一条策略、同一个池子、同一套风控，唯一的变量是「随机挑哪几只」，
所以它们的均值离散度就是「运气」的尺度。

`sweep_summary` 把这件事压成三个数：

- `advantage` = 基准 band 均值 − 所有 null draw 均值的平均（基准领先多少）；
- `draw_sd_across` = 各 null draw 均值的样本标准差（运气本身能差多少）；
- `ratio` = advantage / draw_sd_across（领先是噪声的几倍）。

判定规则：`advantage >= 3.0` **且** `advantage >= 2 * draw_sd_across` 才叫
`informative`；`advantage < 3.0` **且** `advantage <= 2 * draw_sd_across` 叫
`noise`；其余叫 `inconclusive`。3.0 这个绝对值下限不是拍脑袋：repo 里 3~5pp
的窗口差已被反复证明落在种子噪声内，单靠 σ 仍可能把「1pp 领先、0.2pp 抖动」
吹成结论，所以两道闸门都要过。

口径与局限
----------
- **所有字段一视同仁，本工具不反号**：`dd` 是越小越好，所以 dd 的**正**
  advantage 代表基准回撤更大（更差）；报告与档位提示都会写明方向，由人解读。
  `trades` 只是换手参考，没有优劣方向。
- 逐 band 的 `sd` 是**样本标准差（n-1）**，n<2 记 `0.0` 而不是 None：单个
  窗口没有离散度可谈，但下游要拿它做算术，0.0 比 None 少一堆分支。跨 band 的
  `draw_sd_across` 同理，只有一条 draw 时是 0.0，于是 `ratio` 为 None（不除零）。
- 窗口按 `label` 配对。某个 band 少了某个窗口时它不参与该窗口的统计，但会计进
  `per_window_stats` 的 `missing` —— 静默丢窗口比少几个点危险得多。
- walk-forward 相邻窗口共享行情，n 个窗口不是 n 个独立样本；本工具只描述
  「噪声带有多宽」，不做显著性检验（那件事在 `backtest_significance`）。
- 只读 JSONL：不连 Mongo、不起子进程、不联网，除 stdout/stderr 无副作用。

用法
----
    .venv\\Scripts\\python.exe -m backend.scripts.backtest_noise_sweep ^
        --base wf_score.jsonl ^
        --band wf_random_11.jsonl --band wf_random_12.jsonl ^
        --band wf_random_13.jsonl --field ret
    .venv\\Scripts\\python.exe -m backend.scripts.backtest_noise_sweep ^
        --base wf_score.jsonl --band wf_random_11.jsonl --json

退出码：0 正常；2 参数/文件错误、band 没有任何可用读数、band 与 base 零重叠
（零重叠也会先打一行 warning，让人看到是哪份 band）。
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys

#: `--field` 允许的字段；load_band 只硬性要求 ret/dd，其余字段缺值即跳过该段。
FIELDS = ("ret", "dd", "sharpe", "trades")
DEFAULT_FIELD = "ret"

#: advantage 的绝对下限（百分点）：repo 里 3~5pp 的窗口差已被反复证明落在
#: 种子噪声内，所以「不到 3pp 的领先」不值得当结论，哪怕随机种子的 σ 很小。
ADVANTAGE_FLOOR = 3.0
#: advantage 至少要压过几倍「随机种子之间的样本 σ」。
SIGMA_MULTIPLE = 2.0

VERDICTS = ("informative", "noise", "inconclusive")

#: 报告里的方向提示：算法对所有字段完全相同，**不反号**。
FIELD_NOTES = {
    "ret": "ret: bigger is better",
    "dd": "dd: smaller is better (advantage is NOT inverted)",
    "sharpe": "sharpe: bigger is better",
    "trades": "trades: neutral reference (turnover only)",
}
DEFAULT_NOTE = "field: no direction defined, read the sign yourself"


class Band(list):
    """`list[dict]` + 坏行计数；`skipped` 让 CLI 能提示「这份 band 有 N 行没用」。"""

    def __init__(self, rows=(), *, path: str = "", skipped: int = 0):
        super().__init__(rows)
        self.path = str(path)
        self.skipped = int(skipped)


def _text(value) -> str:
    return "" if value is None else str(value).strip()


def _as_float(value):
    """转 float；None / bool / 不可转 / NaN / inf 一律 None（口径与 repo 一致）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _round(value, digits: int = 4):
    """保留 `digits` 位小数；None / 非有限值 → None；-0.0 归一成 0.0。"""
    if value is None:
        return None
    number = _as_float(value)
    if number is None:
        return None
    rounded = round(number, digits)
    return 0.0 if rounded == 0 else rounded


# ── 读取与整理 ──────────────────────────────────────────────────────────────

def load_band(path) -> list[dict]:
    """读一份 walk-forward JSONL，返回归一后的行（每行至少 `label/ret/dd`）。

    坏行跳过并计入 `Band.skipped`：空行、非 JSON、非对象、带 `error`（失败段）、
    缺 label、`ret` 或 `dd` 缺失/非数值/NaN/inf 都算坏行 —— 失败段没有读数，
    把它当 0 会污染均值。`ret`/`dd` 能转 float 的字符串（如 `"2.5"`）照收，
    但存成 float。同一 label 重复出现时**以最后一条为准**（正常产物里 label
    唯一，这里只是不让手写对照文件把整次比较炸掉），位置保留第一次出现的。

    没有任何可用行时抛 `ValueError`（空文件/拿错文件不该静默产出全 0 报告）；
    文件打不开时照常抛 `OSError`，由调用方决定怎么报。
    """
    band = Band(path=str(path))
    index_of: dict[str, int] = {}
    with open(path, "r", encoding="utf-8-sig", errors="replace") as handle:
        for line in handle:
            text = line.strip()
            if not text:
                band.skipped += 1
                continue
            try:
                row = json.loads(text)
            except (json.JSONDecodeError, TypeError, ValueError):
                band.skipped += 1
                continue
            if not isinstance(row, dict) or "error" in row:
                band.skipped += 1
                continue
            label = _text(row.get("label"))
            ret = _as_float(row.get("ret"))
            dd = _as_float(row.get("dd"))
            if not label or ret is None or dd is None:
                band.skipped += 1
                continue
            clean = dict(row)
            clean["label"] = label
            clean["ret"] = ret
            clean["dd"] = dd
            if label in index_of:
                # 同 label 后一条覆盖前一条；位置保留第一次出现的地方。
                band[index_of[label]] = clean
            else:
                index_of[label] = len(band)
                band.append(clean)
    if not band:
        raise ValueError(
            f"band 里没有可用读数：{path}（跳过 {band.skipped} 行）")
    return band


def _by_label(rows) -> dict:
    """`label -> row`；只收字典、非失败行、label 非空的行（保序）。"""
    table: dict[str, dict] = {}
    for row in rows or ():
        if not isinstance(row, dict) or "error" in row:
            continue
        label = _text(row.get("label"))
        if label:
            table[label] = row
    return table


def _values(rows, field: str) -> list[float]:
    """按行顺序取该字段的可用数值（同 label 只算一次，取最后一条）。"""
    values: list[float] = []
    for label, row in _by_label(rows).items():
        number = _as_float(row.get(field))
        if number is not None:
            values.append(number)
    return values


# ── 纯函数：窗口统计与配对差分 ──────────────────────────────────────────────

def per_window_stats(bands: list[list[dict]], field: str = "ret") -> list[dict]:
    """逐窗口汇总**所有 band 都参与**的分布，用于发现「某些 band 少跑了几段」。

    对出现在任一 band 里的每个 `label`，返回
    `{"label", "n", "mean", "sd", "min", "max", "missing"}`：

    - `n` = 该窗口在本字段上有可用数值的 band 数；
    - `mean/min/max` 只对可用值计算；`sd` 是样本标准差（n-1），n<2 记 0.0；
    - `missing` = **没有这个 label 的 band 数**（`len(bands) - 含该 label 的
      band 数`）。注意它与 `n` 不一定互补：band 有该 label 但缺该字段时，
      它既不进 `n`，也不算 `missing` —— 两个数都摆出来，谁缺什么一目了然；
    - n=0 时 `mean/min/max` 为 None（不编 0），`sd` 仍是 0.0。

    结果按 `label` 字典序排序（walk-forward 的 label 形如
    `2023-01-01_2023-07-01`，字典序即时间序）。
    """
    tables = [_by_label(band) for band in (bands or ())]
    labels = sorted({label for table in tables for label in table})
    stats: list[dict] = []
    for label in labels:
        values: list[float] = []
        present = 0
        for table in tables:
            row = table.get(label)
            if row is None:
                continue
            present += 1
            number = _as_float(row.get(field))
            if number is not None:
                values.append(number)
        count = len(values)
        stats.append({
            "label": label,
            "n": count,
            "mean": _round(statistics.mean(values)) if count else None,
            "sd": _round(statistics.stdev(values)) if count > 1 else 0.0,
            "min": _round(min(values)) if count else None,
            "max": _round(max(values)) if count else None,
            "missing": len(tables) - present,
        })
    return stats


def paired_diffs(base: list[dict], band: list[dict],
                 field: str = "ret") -> list[float]:
    """按 `label` 取交集，算 `base - band`，**保持 base 的行顺序**。

    只有两边都有该字段可用数值的窗口才参与（失败段、缺值段静默跳过 ——
    调用方要统计缺了哪些窗口，用 `per_window_stats` 的 `missing`）。差值保留
    4 位小数并归一 -0.0。`dd` 的差值为负代表**基准回撤更小**（更好）。
    """
    left = _by_label(base)
    right = _by_label(band)
    diffs: list[float] = []
    for label, row in left.items():
        other = right.get(label)
        if other is None:
            continue
        base_value = _as_float(row.get(field))
        band_value = _as_float(other.get(field))
        if base_value is None or band_value is None:
            continue
        diffs.append(_round(base_value - band_value))
    return diffs


def _verdict(advantage: float, draw_sd_across: float) -> str:
    """三档判定；`draw_sd_across=0` 时永远不给 `informative`（没有噪声尺度）。"""
    if (draw_sd_across > 0 and advantage >= ADVANTAGE_FLOOR
            and advantage >= SIGMA_MULTIPLE * draw_sd_across):
        return "informative"
    if advantage < ADVANTAGE_FLOOR and advantage <= SIGMA_MULTIPLE * draw_sd_across:
        return "noise"
    return "inconclusive"


def sweep_summary(base: list[dict], bands: list[list[dict]],
                  field: str = "ret") -> dict:
    """把「基准 + 若干 null draw」压成一份可判读的摘要。

    返回键（多给了 `base_n` / `n_draws` 便于报告）：

    - `field`；`base_mean` = 基准 band 在该字段上的均值（跨窗口）；
    - `draws` = 每条 band 的 `{"mean", "sd", "n_labels"}`（band 自身的窗口间
      均值/样本 sd；n<2 时 sd=0.0）；
    - `draw_means` = 各 band 均值（顺序同 `bands`）；
    - `draw_mean_overall` = 各 band 均值的平均（随机抽签的期望水平）；
    - `draw_sd_across` = 各 band 均值的**样本标准差**（运气尺度；只有一条
      draw 时为 0.0）；
    - `advantage` = `base_mean - draw_mean_overall`；
    - `ratio` = `advantage / draw_sd_across`，`draw_sd_across == 0` 时为 None；
    - `min_advantage` / `max_advantage` = 基准相对各条 draw 的优势的最小/最大
      值（`base_mean - draw_mean_i`）；因此
      `min_advantage <= advantage <= max_advantage` 恒成立；
    - `verdict` = `informative` / `noise` / `inconclusive`（规则见模块文档）；
      判定用的是**四舍五入后**的 advantage 与 σ，保证「看到的数就是被判定
      的数」。

    所有字段同向处理，`dd` 不反号（见模块文档）。基准或任一 band 在该字段上
    没有可用读数时抛 `ValueError` —— 一条没有读数的 draw 不能算进「运气尺度」。
    """
    base_values = _values(base, field)
    if not base_values:
        raise ValueError(f"基准 band 在字段 {field!r} 上没有可用读数")

    draws: list[dict] = []
    for index, band in enumerate(bands or ()):
        values = _values(band, field)
        if not values:
            raise ValueError(
                f"第 {index + 1} 条对照 band 在字段 {field!r} 上没有可用读数"
                "（无法计入噪声尺度）")
        draws.append({
            "mean": _round(statistics.mean(values)),
            "sd": _round(statistics.stdev(values)) if len(values) > 1 else 0.0,
            "n_labels": len(values),
        })
    if not draws:
        raise ValueError("至少需要一条对照 band（--band）才能量噪声")

    base_mean = statistics.mean(base_values)
    draw_means = [draw["mean"] for draw in draws]
    draw_mean_overall = statistics.mean(draw_means)
    draw_sd_across = (statistics.stdev(draw_means) if len(draw_means) > 1
                      else 0.0)
    advantage = _round(base_mean - draw_mean_overall)
    sigma = _round(draw_sd_across)
    #: 基准相对**每一条** draw 的优势：极值比单个总 advantage 更能说明「最坏
    #: 的一次抽签是否也输给基准」。
    per_draw_edges = [_round(base_mean - mean) for mean in draw_means]
    return {
        "field": field,
        "base_mean": _round(base_mean),
        "base_n": len(base_values),
        "draws": draws,
        "draw_means": list(draw_means),
        "draw_mean_overall": _round(draw_mean_overall),
        "draw_sd_across": sigma,
        "advantage": advantage,
        "ratio": _round(advantage / sigma) if sigma > 0 else None,
        "min_advantage": min(per_draw_edges),
        "max_advantage": max(per_draw_edges),
        "verdict": _verdict(advantage, sigma),
    }


# ── 定宽报告（纯 ASCII，Windows 控制台直出不会乱码） ────────────────────────

def _fmt_num(value, digits: int = 4) -> str:
    """带符号定点数；缺值写 `-`（报告里所有数字列等宽，便于肉眼对齐）。"""
    number = _as_float(value)
    return "-" if number is None else f"{number:+.{digits}f}"


def _fmt_count(value) -> str:
    """整数计数；缺值/坏值写 `-`。"""
    try:
        return str(int(value))
    except (TypeError, ValueError):
        return "-"


def _render_rows(rows) -> str:
    """两列等宽表：标签左对齐补齐，值整体左对齐（报告只有 ASCII，无需宽度计算）。"""
    rows = [(str(label), str(value)) for label, value in rows]
    width = max(len(label) for label, _ in rows)
    return "\n".join(f"{label.ljust(width)}  {value}".rstrip()
                     for label, value in rows)


def format_report(summary) -> str:
    """把 `sweep_summary` 的结果排成定宽文本报告（全 ASCII，每行 < 100 字符）。

    包含：基准均值、每条 draw（均值/窗口间 sd/相对基准的优势/窗口数）、draw
    均值与跨 draw 的 σ、advantage、ratio、advantage 的极值、verdict，以及判定
    规则与方向提示。字段缺失/为 None 时对应格子写 `-`/`n/a`，**不抛异常**：
    报告是给人看的最后一道出口，宁可少一格也不要在这里崩掉。draw 少于两条时
    额外加一行提示，避免把「没有 σ 可比」误读成「策略没有优势」。
    """
    summary = summary or {}
    field = summary.get("field") or DEFAULT_FIELD
    draws = summary.get("draws") or []
    base_mean = summary.get("base_mean")

    rows: list[tuple[str, str]] = [
        ("base mean",
         f"{_fmt_num(base_mean)}  n={_fmt_count(summary.get('base_n'))}"),
    ]
    for index, draw in enumerate(draws, 1):
        draw = draw or {}
        base_value = _as_float(base_mean)
        draw_value = _as_float(draw.get("mean"))
        edge = (base_value - draw_value
                if base_value is not None and draw_value is not None else None)
        rows.append((f"  draw {index}",
                     f"mean={_fmt_num(draw.get('mean'))}  "
                     f"sd={_fmt_num(draw.get('sd'))}  "
                     f"adv={_fmt_num(edge)}  "
                     f"n={_fmt_count(draw.get('n_labels'))}"))
    rows.extend([
        ("draw mean", _fmt_num(summary.get("draw_mean_overall"))),
        ("draw sd across", _fmt_num(summary.get("draw_sd_across"))),
        ("advantage", _fmt_num(summary.get("advantage"))),
        ("ratio",
         "n/a" if _as_float(summary.get("ratio")) is None
         else _fmt_num(summary.get("ratio"))),
        ("min advantage", _fmt_num(summary.get("min_advantage"))),
        ("max advantage", _fmt_num(summary.get("max_advantage"))),
        ("verdict", str(summary.get("verdict") or "inconclusive")),
    ])
    lines = [
        f"noise sweep report  field={field}  draws={len(draws)}",
        "=" * 64,
        _render_rows(rows),
        "-" * 64,
        f"rule: informative if advantage >= {ADVANTAGE_FLOOR:.1f} and "
        f"advantage >= {SIGMA_MULTIPLE:.0f} * draw sd.",
        f"      noise if advantage < {ADVANTAGE_FLOOR:.1f} and "
        f"advantage <= {SIGMA_MULTIPLE:.0f} * draw sd; else inconclusive.",
        "note: advantage = base mean - mean of draw means (positive = base "
        "higher).",
        f"note: {FIELD_NOTES.get(field, DEFAULT_NOTE)}",
    ]
    if len(draws) < 2:
        # 一条 draw 没有跨 draw 离散度，σ=0 会让任何 advantage 都判成
        # inconclusive；这里必须点明「是样本不够」而不是「策略没优势」。
        lines.append(f"note: only {len(draws)} draw(s) -> no spread; "
                     "add more --band to judge.")
    return "\n".join(lines)


# ── CLI ─────────────────────────────────────────────────────────────────────

def _force_utf8_output() -> None:
    """容器 UTF-8、Windows 本地 GBK：不切编码，中文报错会乱码甚至抛异常。

    报告本身是纯 ASCII，切编码只为让「错误：...」这类中文提示在 cp936/cp1252
    控制台上也打得出来；`StringIO`（单测）没有 reconfigure，静默跳过即可。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def _field_type(value: str) -> str:
    if value not in FIELDS:
        raise argparse.ArgumentTypeError(
            "未知字段 %r；可选：%s" % (value, ", ".join(FIELDS)))
    return value


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.backtest_noise_sweep",
        description="把若干「只换随机种子」的 walk-forward band 当噪声带，"
                    "判断基准 band 的领先是否大于随机抽签的抖动。",
        epilog="示例：python -m backend.scripts.backtest_noise_sweep "
               "--base wf_score.jsonl --band wf_seed11.jsonl "
               "--band wf_seed12.jsonl --field ret")
    parser.add_argument("--base", required=True, metavar="PATH",
                        help="基准 band 的 walk-forward JSONL（如 score 排序）")
    parser.add_argument("--band", dest="bands", required=True, action="append",
                        metavar="PATH",
                        help="作为 null draw 的 band JSONL，可重复；至少给一条")
    parser.add_argument("--field", default=DEFAULT_FIELD, type=_field_type,
                        metavar="{ret,dd,sharpe,trades}",
                        help=f"比较哪个字段（默认 {DEFAULT_FIELD}）；所有字段"
                             "同向处理，dd 不反号")
    parser.add_argument("--json", dest="as_json", action="store_true",
                        help="打印一行机器可读 JSON（代替表格）")
    return parser


def _fail(message: str) -> int:
    """致命错误：stderr 一行「错误：...」+ 退出码 2（不抛栈）。"""
    print(f"错误：{message}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：0 成功，2 用法/文件/零重叠 band（argparse 的 --help 仍返回 0）。"""
    _force_utf8_output()
    try:
        args = _build_parser().parse_args(argv)
    except SystemExit as exc:  # argparse 已打过 usage/错误，这里只转成返回值
        return 0 if not exc.code else 2

    try:
        base = load_band(args.base)
    except OSError as exc:
        return _fail(f"无法读取 --base 文件 {args.base}：{exc}")
    except ValueError as exc:
        return _fail(str(exc))

    loaded = []
    for path in args.bands:
        try:
            loaded.append((path, load_band(path)))
        except OSError as exc:
            return _fail(f"无法读取 --band 文件 {path}：{exc}")
        except ValueError as exc:
            return _fail(str(exc))

    # 零重叠：band 与 base 一个窗口都对不上时它无法参与任何比较。先逐条打
    # warning（人得看到是哪份文件），再按用法错误退出。
    base_labels = set(_by_label(base))
    lost = [path for path, band in loaded
            if not (set(_by_label(band)) & base_labels)]
    for path in lost:
        print(f"warning: band {path} shares 0 windows with the base",
              file=sys.stderr)
    if lost:
        return _fail(
            "以下 band 与 --base 没有重叠窗口（label 一个都对不上）："
            + "、".join(lost))

    try:
        summary = sweep_summary(base, [band for _, band in loaded], args.field)
    except ValueError as exc:
        return _fail(str(exc))

    payload = {
        "base": args.base,
        "bands": [path for path, _ in loaded],
        "skipped_lines": base.skipped + sum(band.skipped for _, band in loaded),
        **summary,
    }
    if args.as_json:
        # 一行 JSON：值全部是有限数或 None，不会出现 NaN（非标准 JSON）。
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(format_report(summary))
        print(f"skipped_lines={payload['skipped_lines']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
