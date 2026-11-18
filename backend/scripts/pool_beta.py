"""池子 beta：策略相对「同一标的池等权买入持有」到底承担了多少市场暴露。

为什么需要它
------------
`backtest_walk_forward --pool-bh` 已经给每段记了 `bh`（同池等权买入持有的
区间收益，%）。把 `(ret_i, bh_i)` 配成样本后，`beta` 回答「篮子涨 1 个点，
策略平均涨几个点」；`alpha` 是扣掉这份暴露后的超额；`vol_per_exposure` 是
「每 1 单位市场暴露，策略承担的波动是篮子的几倍」。2026-11 那次诊断里
beta=0.56、alpha≈0、波动/暴露=1.5，就是这三个数一起看出来的：策略不是
「跑赢篮子」，而是「拿了半个篮子的方向、付了一个半篮子的波动」。

口径
----
- 样本标准差、样本协方差一律 ddof=1（与 `backtest_significance` 的
  `statistics.stdev` 同一条口径）；`n < 2` 时 sd 为 None；
- `beta = cov(ret, bh) / var(bh)`，分母是 **bh 的样本方差**（ddof=1）；
  `n < 3` 或 `sd_bh == 0` 时 beta 为 None —— 两个点一定能连出一条直线，
  那种 beta 没有诊断价值，宁可写 n/a；
- `alpha = mean_ret - beta * mean_bh`；beta 为 None 时 alpha 也是 None；
- `r2 = corr(ret, bh) ** 2`，同样要求 `n >= 3` 且两边 sd 都非 0；浮点误差
  可能把 r2 推到 1 以上，结果裁到 [0, 1]；
- `sd_ratio = sd_ret / sd_bh`；`vol_per_exposure = sd_ratio / beta`，含义是
  「每 1 单位市场暴露，策略的波动是篮子的几倍」（beta 为 0/None 时 None）；
- `scaled_bh_mean = beta * mean_bh`、`scaled_bh_sd = beta * sd_bh`：把篮子
  缩放到与策略同样的暴露后，它的收益/波动长什么样；
- 输入收益都是百分数，输出也保持百分数；beta / sd 比是无量纲。

bootstrap
---------
alpha 的 95% 置信区间用**配对重采样**：每次有放回抽 n 个下标，ret 与 bh 用
同一个下标（不能各抽各的，否则配对信息就丢了），重算 beta/alpha，取 2.5% /
97.5% 分位。默认 4000 次，种子固定为 20261118（局部 `random.Random`，不碰
全局随机状态），同一份输入两次运行逐位相同。`--bootstrap` 小于 100 视为非法：
**回落到默认值并 warning**，不抛异常（0 也一样，没有「关掉」这个档位）。
重采样里 beta 算不出来（抽到的 bh 全相等）的那次直接跳过；一次都算不出来时
CI 记 None。

`--vs-bh-from`
--------------
老产物可能没有 `bh` 键。给 `--vs-bh-from B.jsonl` 时，A 里缺 `bh`（或为
null / 非数值）的行按 `label` 从 B 取 `bh` 补上；B 里也找不到的行计入
`skipped_no_bh`。A 自己带合法 `bh` 的行**不会**被 B 覆盖。B 里的失败行
（带 `error`）只要 `bh` 有效就照用 —— walk-forward 的基准与引擎无关，失败段
也有 `bh`。

分段
----
`label[:4]` 是数字就按这四位年份分组，报告末尾多一张小表（year / n /
mean_ret / mean_bh / beta / alpha）；解析不出年份的 label 不进表，但仍进总样本。
跨年段的 label 以起始年份为准（例如 `2023-07-01_2024-01-01` 记在 2023）。

输出
----
文本主体固定五行（窄于 100 列），有年份时末尾追加一张小表；`--json` 只往
stdout 写 JSON（键序固定）。`None` 一律显示 `n/a`，绝不写成 0。

退出码：0 正常；1 文件读不了 / 空文件 / 没有一行同时有 ret 和 bh；2 参数错误
（例如 `--bootstrap abc`）。

用法：
    python -m backend.scripts.pool_beta --jsonl /app/data/f4_base.jsonl
    python -m backend.scripts.pool_beta --jsonl A.jsonl --vs-bh-from B.jsonl
    python -m backend.scripts.pool_beta --jsonl A.jsonl --json

局限：walk-forward 相邻段是重叠窗口，n 段不是 n 个独立样本；bootstrap 区间
因此偏窄。beta/alpha 只描述这段样本里的线性关系，不是因果，也不保证样本外
继续成立。beta 接近 0 时 `vol_per_exposure` 会被放大得没有意义，看这个数之前
先看 beta 和 R²。
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import random
import statistics
import sys
import unicodedata

logger = logging.getLogger(__name__)

DEFAULT_BOOTSTRAP = 4000
MIN_BOOTSTRAP = 100
DEFAULT_SEED = 20261118
#: 95% 区间的两个分位点（与 `backtest_significance` 的 bootstrap 同一条口径）。
CONFIDENCE_LOW = 0.025
CONFIDENCE_HIGH = 0.975

#: `--json` 的键序：先总样本，再 alpha 的区间，最后分段表。
JSON_KEYS = (
    "n", "skipped_no_bh", "mean_ret", "sd_ret", "mean_bh", "sd_bh",
    "beta", "alpha", "alpha_ci_low", "alpha_ci_high", "r2", "sd_ratio",
    "vol_per_exposure", "scaled_bh_mean", "scaled_bh_sd", "by_year",
)
#: 分段表的列（键序 = JSON 里的键序）。
YEAR_KEYS = ("year", "n", "mean_ret", "mean_bh", "beta", "alpha")
YEAR_HEADERS = ("年份", "n", "策略均值", "篮子均值", "beta", "alpha")
YEAR_ALIGNS = ("left", "right", "right", "right", "right", "right")


class Samples(list):
    """`[(label, ret, bh), ...]`，附带缺 bh / 坏行计数（仍然是 list）。"""

    def __init__(self, *args, skipped_no_bh: int = 0,
                 skipped_lines: int = 0, total_lines: int = 0):
        super().__init__(*args)
        self.skipped_no_bh = int(skipped_no_bh)
        self.skipped_lines = int(skipped_lines)
        self.total_lines = int(total_lines)


class Summary(dict):
    """统计结果；`.bootstrap` 记实际用的重采样次数（不进 `--json` 的键）。"""

    def __init__(self, *args, bootstrap: int = DEFAULT_BOOTSTRAP, **kwargs):
        super().__init__(*args, **kwargs)
        self.bootstrap = int(bootstrap)


# ── 小工具 ──────────────────────────────────────────────────────────────────

def _text(value) -> str:
    """转字符串并去空白；None 变空串（不写 "None"）。"""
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


def _round(value, digits: int = 4):
    """四舍五入到 `digits` 位；None / 非有限值返回 None，-0.0 归一成 0.0。"""
    if value is None:
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    rounded = round(number, digits)
    return 0.0 if rounded == 0 else rounded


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


def _display_width(text: str) -> int:
    """中文按 2 列算的显示宽度（只用于表格补齐，不参与 ≤100 列的断言）。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in text)


def _pad(text: str, width: int, align: str) -> str:
    """按显示宽度补齐，左/右对齐。"""
    gap = max(0, width - _display_width(text))
    return text + " " * gap if align == "left" else " " * gap + text


def _fmt_num(value, digits: int, *, signed: bool) -> str:
    """数值格式化；None 一律 `n/a`（不写 0）。"""
    number = _as_float(value)
    if number is None:
        return "n/a"
    return f"{number:+.{digits}f}" if signed else f"{number:.{digits}f}"


def _fmt_pct(value) -> str:
    return _fmt_num(value, 2, signed=True)


def _fmt_sd(value) -> str:
    return _fmt_num(value, 2, signed=False)


def _fmt_ratio(value) -> str:
    return _fmt_num(value, 3, signed=False)


def _fmt_r2(value) -> str:
    return _fmt_num(value, 2, signed=False)


# ── 纯函数：统计 ────────────────────────────────────────────────────────────

def _mean(values):
    return statistics.mean(values) if values else None


def _stdev(values):
    return statistics.stdev(values) if len(values) >= 2 else None


def _covariance(xs, ys):
    """样本协方差（ddof=1）；长度不足或两边不等长时 None。"""
    n = len(xs)
    if n < 2 or len(ys) != n:
        return None
    mean_x, mean_y = statistics.mean(xs), statistics.mean(ys)
    return sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / (n - 1)


def _beta(rets, bhs):
    """`cov(ret, bh) / var(bh)`（两者都 ddof=1）；n<3 或 bh 无波动时 None。"""
    n = len(rets)
    if n < 3 or len(bhs) != n:
        return None
    variance = statistics.variance(bhs)
    covariance = _covariance(rets, bhs)
    if variance == 0 or covariance is None:
        return None
    return covariance / variance


def _r2(rets, bhs):
    """`corr(ret, bh) ** 2`；与 beta 同样要求 n>=3、两边都有波动。"""
    n = len(rets)
    if n < 3 or len(bhs) != n:
        return None
    sd_ret, sd_bh = _stdev(rets), _stdev(bhs)
    covariance = _covariance(rets, bhs)
    if not sd_ret or not sd_bh or covariance is None:
        return None
    correlation = covariance / (sd_ret * sd_bh)
    # 浮点误差可能让 corr 略大于 1，R² 必须落在 [0, 1]。
    return min(1.0, max(0.0, correlation * correlation))


def regression(rets, bhs) -> dict:
    """对配对样本 `(ret_i, bh_i)` 算点估计（不含 bootstrap / 分段）。

    返回 `n / mean_ret / sd_ret / mean_bh / sd_bh / beta / alpha / r2 /
    sd_ratio / vol_per_exposure / scaled_bh_mean / scaled_bh_sd`，全部按 4 位
    小数归一。`ret` 与 `bh` 长度不一致是调用方写错，直接 `ValueError`。
    """
    rets = [float(value) for value in rets]
    bhs = [float(value) for value in bhs]
    if len(rets) != len(bhs):
        raise ValueError(
            f"ret 与 bh 的样本数不一致：{len(rets)} != {len(bhs)}")
    n = len(rets)
    mean_ret = _mean(rets)
    mean_bh = _mean(bhs)
    sd_ret = _stdev(rets)
    sd_bh = _stdev(bhs)
    beta = _beta(rets, bhs)
    alpha = None if beta is None else mean_ret - beta * mean_bh
    r2 = _r2(rets, bhs)
    if sd_ret is None or sd_bh is None or sd_bh == 0:
        sd_ratio = None
    else:
        sd_ratio = sd_ret / sd_bh
    if sd_ratio is None or beta is None or beta == 0:
        vol_per_exposure = None
    else:
        vol_per_exposure = sd_ratio / beta
    scaled_bh_mean = None if beta is None else beta * mean_bh
    scaled_bh_sd = None if beta is None or sd_bh is None else beta * sd_bh
    return {
        "n": n,
        "mean_ret": _round(mean_ret),
        "sd_ret": _round(sd_ret),
        "mean_bh": _round(mean_bh),
        "sd_bh": _round(sd_bh),
        "beta": _round(beta),
        "alpha": _round(alpha),
        "r2": _round(r2),
        "sd_ratio": _round(sd_ratio),
        "vol_per_exposure": _round(vol_per_exposure),
        "scaled_bh_mean": _round(scaled_bh_mean),
        "scaled_bh_sd": _round(scaled_bh_sd),
    }


def _year_of(label) -> str | None:
    """`label[:4]` 是数字就返回这四位；否则 None。"""
    head = _text(label)[:4]
    return head if len(head) == 4 and head.isdigit() else None


def group_by_year(samples) -> list:
    """按 `label` 前四位年份分组，返回 `[{YEAR_KEYS...}, ...]`（年份升序）。

    每个年份内部独立重算 beta/alpha；某年不足 3 段时该年的 beta/alpha 是
    None（与总样本同一条门槛）。解析不出年份的 label 不出现。
    """
    buckets: dict[str, list] = {}
    for label, ret, bh in samples:
        year = _year_of(label)
        if year is None:
            continue
        buckets.setdefault(year, []).append((float(ret), float(bh)))
    rows = []
    for year in sorted(buckets):
        pairs = buckets[year]
        stats = regression([ret for ret, _ in pairs], [bh for _, bh in pairs])
        rows.append({
            "year": year,
            "n": stats["n"],
            "mean_ret": stats["mean_ret"],
            "mean_bh": stats["mean_bh"],
            "beta": stats["beta"],
            "alpha": stats["alpha"],
        })
    return rows


def bootstrap_alpha_ci(rets, bhs, resamples: int = DEFAULT_BOOTSTRAP,
                       seed: int = DEFAULT_SEED):
    """配对 bootstrap 的 alpha 95% 区间；n<3 或没有一次可算时 `(None, None)`。

    固定 seed 时完全可复现：用局部 `random.Random`，不碰全局随机状态。每次
    重采样 ret 与 bh 共用同一组下标；抽到的 bh 全相等（beta 无定义）的那次
    跳过，不计入分位数。
    """
    rets = [float(value) for value in rets]
    bhs = [float(value) for value in bhs]
    n = len(rets)
    if n < 3 or len(bhs) != n or resamples is None or int(resamples) <= 0:
        return (None, None)
    rng = random.Random(seed)
    alphas = []
    for _ in range(int(resamples)):
        indices = [rng.randrange(n) for _ in range(n)]
        sample_rets = [rets[index] for index in indices]
        sample_bhs = [bhs[index] for index in indices]
        beta = _beta(sample_rets, sample_bhs)
        if beta is None:
            continue
        alphas.append(statistics.mean(sample_rets)
                      - beta * statistics.mean(sample_bhs))
    if not alphas:
        return (None, None)
    alphas.sort()
    return (_percentile(alphas, CONFIDENCE_LOW),
            _percentile(alphas, CONFIDENCE_HIGH))


def resolve_bootstrap(count) -> int:
    """把 bootstrap 次数归一：None → 默认；小于 100 → 默认 + warning。"""
    if count is None:
        return DEFAULT_BOOTSTRAP
    try:
        value = int(count)
    except (TypeError, ValueError):
        value = 0
    if value < MIN_BOOTSTRAP:
        logger.warning("bootstrap 次数 %r 非法（小于 %d），改用默认 %d",
                       count, MIN_BOOTSTRAP, DEFAULT_BOOTSTRAP)
        return DEFAULT_BOOTSTRAP
    return value


def summarize(samples, *, bootstrap: int = DEFAULT_BOOTSTRAP,
              seed: int = DEFAULT_SEED, skipped_no_bh: int = 0) -> Summary:
    """把 `[(label, ret, bh), ...]` 折成报告/JSON 共用的 `Summary`。

    键与 `JSON_KEYS` 完全一致；实际用的 bootstrap 次数挂在 `.bootstrap` 上
    （不占 JSON 键）。`bootstrap < 100` 会 warning 并回落到默认值。
    """
    samples = list(samples)
    resamples = resolve_bootstrap(bootstrap)
    rets = [float(ret) for _, ret, _ in samples]
    bhs = [float(bh) for _, _, bh in samples]
    stats = regression(rets, bhs)
    ci_low, ci_high = bootstrap_alpha_ci(rets, bhs, resamples, seed)
    return Summary({
        "n": stats["n"],
        "skipped_no_bh": int(skipped_no_bh or 0),
        "mean_ret": stats["mean_ret"],
        "sd_ret": stats["sd_ret"],
        "mean_bh": stats["mean_bh"],
        "sd_bh": stats["sd_bh"],
        "beta": stats["beta"],
        "alpha": stats["alpha"],
        "alpha_ci_low": _round(ci_low),
        "alpha_ci_high": _round(ci_high),
        "r2": stats["r2"],
        "sd_ratio": stats["sd_ratio"],
        "vol_per_exposure": stats["vol_per_exposure"],
        "scaled_bh_mean": stats["scaled_bh_mean"],
        "scaled_bh_sd": stats["scaled_bh_sd"],
        "by_year": group_by_year(samples),
    }, bootstrap=resamples)


# ── 纯函数：读文件 / 渲染 ───────────────────────────────────────────────────

def load_bh_table(path) -> dict:
    """读 JSONL 返回 `{label: bh}`；坏行跳过，同 label 后一条覆盖前一条。

    失败行（带 `error`）只要 `bh` 有效就收 —— walk-forward 的池子基准与引擎
    无关，引擎失败的段照样有 `bh`。
    """
    table: dict[str, float] = {}
    with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
        for line in fh:
            text = line.strip()
            if not text:
                continue
            try:
                row = json.loads(text)
            except (json.JSONDecodeError, TypeError, ValueError):
                continue
            if not isinstance(row, dict):
                continue
            label = _text(row.get("label"))
            bh = _as_float(row.get("bh"))
            if label and bh is not None:
                table[label] = bh
    return table


def load_samples(path, bh_table=None) -> Samples:
    """读 A 的 JSONL，返回 `[(label, ret, bh), ...]` 并计数。

    - 带 `error` 的行、非 JSON、缺 label、`ret` 非数值/NaN/inf：`skipped_lines`；
    - `bh` 缺失 / null / 非数值：先按 label 从 `bh_table` 补，补不上才计入
      `skipped_no_bh`（这是唯一会让「有 ret 的段」进不了样本的原因）；
    - `total_lines` 是物理行数（含空行），用于区分「空文件」和「全是坏行」。
    """
    table = bh_table or {}
    samples = Samples()
    with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
        for line in fh:
            samples.total_lines += 1
            text = line.strip()
            if not text:
                samples.skipped_lines += 1
                continue
            try:
                row = json.loads(text)
            except (json.JSONDecodeError, TypeError, ValueError):
                samples.skipped_lines += 1
                continue
            if not isinstance(row, dict) or "error" in row:
                samples.skipped_lines += 1
                continue
            label = _text(row.get("label"))
            ret = _as_float(row.get("ret"))
            if not label or ret is None:
                samples.skipped_lines += 1
                continue
            bh = _as_float(row.get("bh"))
            if bh is None:
                bh = _as_float(table.get(label))
            if bh is None:
                samples.skipped_no_bh += 1
                continue
            samples.append((label, ret, bh))
    return samples


def _format_year_table(by_year) -> list:
    """分段小表：按显示宽度补齐，中文列名不会把数字挤歪。"""
    rows = []
    for row in by_year:
        rows.append((
            str(row.get("year") or "?"),
            str(int(row.get("n") or 0)),
            _fmt_pct(row.get("mean_ret")),
            _fmt_pct(row.get("mean_bh")),
            _fmt_ratio(row.get("beta")),
            _fmt_pct(row.get("alpha")),
        ))
    widths = [
        max([_display_width(header)]
            + [_display_width(row[index]) for row in rows])
        for index, header in enumerate(YEAR_HEADERS)
    ]

    def render(cells) -> str:
        return "  ".join(_pad(cell, widths[index], YEAR_ALIGNS[index])
                         for index, cell in enumerate(cells)).rstrip()

    width = sum(widths) + 2 * (len(widths) - 1)
    return ["按年份", render(YEAR_HEADERS), "-" * width] + [
        render(row) for row in rows]


def format_report(summary) -> str:
    """文本报告：主体五行 + 可选分段表；`None` 一律 `n/a`。"""
    summary = summary or {}
    n = int(summary.get("n") or 0)
    skipped = int(summary.get("skipped_no_bh") or 0)
    bootstrap = int(getattr(summary, "bootstrap", DEFAULT_BOOTSTRAP)
                    or DEFAULT_BOOTSTRAP)
    low = summary.get("alpha_ci_low")
    high = summary.get("alpha_ci_high")
    if low is None or high is None:
        ci_text = "n/a"
    else:
        ci_text = f"[{_fmt_pct(low)}, {_fmt_pct(high)}]"
    lines = [
        f"样本 {n} 段（跳过 {skipped} 段：缺 bh）",
        "收益   策略 %s (sd %s)   篮子 %s (sd %s)" % (
            _fmt_pct(summary.get("mean_ret")), _fmt_sd(summary.get("sd_ret")),
            _fmt_pct(summary.get("mean_bh")), _fmt_sd(summary.get("sd_bh"))),
        "beta   %s  R² %s   sd 比 %s" % (
            _fmt_ratio(summary.get("beta")), _fmt_r2(summary.get("r2")),
            _fmt_ratio(summary.get("sd_ratio"))),
        "alpha  %s  95%% CI %s（bootstrap %d）" % (
            _fmt_pct(summary.get("alpha")), ci_text, bootstrap),
        "每单位暴露的波动 %s× 篮子（同样暴露下篮子应给 %s / 波动 %s）" % (
            _fmt_sd(summary.get("vol_per_exposure")),
            _fmt_pct(summary.get("scaled_bh_mean")),
            _fmt_sd(summary.get("scaled_bh_sd"))),
    ]
    by_year = summary.get("by_year") or []
    if by_year:
        lines.append("")
        lines.extend(_format_year_table(by_year))
    return "\n".join(lines)


def to_json(summary) -> dict:
    """只保留 `JSON_KEYS`，并固定键序（`by_year` 里的键序也固定）。"""
    summary = summary or {}
    payload = {key: summary.get(key) for key in JSON_KEYS}
    payload["by_year"] = [
        {key: row.get(key) for key in YEAR_KEYS}
        for row in (summary.get("by_year") or [])
        if isinstance(row, dict)
    ]
    return payload


# ── CLI ─────────────────────────────────────────────────────────────────────

def _force_utf8_output() -> None:
    """Windows 本地 stdout 是 GBK：不切编码，中文和 `R²` 会直接崩。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def _bootstrap_type(value: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("bootstrap 次数必须是整数") from None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.pool_beta",
        description="量策略相对同池等权买入持有的 beta / alpha / 波动暴露；"
                    "输入是 backtest_walk_forward 的 JSONL（每段一行，含 ret 与 bh）。")
    parser.add_argument("--jsonl", required=True, metavar="PATH",
                        help="walk-forward 结果 JSONL（每行至少 label / ret；bh 可缺）")
    parser.add_argument("--vs-bh-from", dest="vs_bh_from", metavar="PATH",
                        help="缺 bh 时按 label 从这份 JSONL 取 bh 补上")
    parser.add_argument("--bootstrap", default=DEFAULT_BOOTSTRAP,
                        type=_bootstrap_type, metavar="N",
                        help=f"alpha 的 bootstrap 次数（默认 {DEFAULT_BOOTSTRAP}；"
                             f"小于 {MIN_BOOTSTRAP} 回落到默认值）")
    parser.add_argument("--json", action="store_true",
                        help="只把统计结果写成 JSON 到 stdout")
    return parser


def main(argv=None) -> int:
    _force_utf8_output()
    try:
        args = _build_parser().parse_args(argv)
    except SystemExit as exc:  # argparse 的参数错误统一返回 2，不向外抛
        return int(exc.code or 0)

    bh_table = {}
    if args.vs_bh_from:
        try:
            bh_table = load_bh_table(args.vs_bh_from)
        except OSError as exc:
            print(f"错误：无法读取 --vs-bh-from 文件 {args.vs_bh_from}：{exc}",
                  file=sys.stderr)
            return 1
        if not bh_table:
            logger.warning("--vs-bh-from 文件里没有可用 bh：%s", args.vs_bh_from)

    try:
        samples = load_samples(args.jsonl, bh_table)
    except OSError as exc:
        print(f"错误：无法读取 --jsonl 文件 {args.jsonl}：{exc}", file=sys.stderr)
        return 1

    if samples.skipped_lines:
        logger.warning(
            "跳过 %d 行不可用记录（失败段 / 非 JSON / 缺 label / ret 非数值）",
            samples.skipped_lines)

    if not samples:
        if samples.total_lines == 0:
            print(f"错误：--jsonl 文件是空的：{args.jsonl}", file=sys.stderr)
        else:
            hint = ("；缺 bh 的行可以用 --vs-bh-from 从另一份 JSONL 补"
                    if samples.skipped_no_bh else "")
            print(f"错误：--jsonl 文件里没有一行同时有 ret 和 bh：{args.jsonl}"
                  f"（坏行 {samples.skipped_lines}，缺 bh {samples.skipped_no_bh}）"
                  f"{hint}。", file=sys.stderr)
        return 1

    summary = summarize(samples, bootstrap=args.bootstrap,
                        skipped_no_bh=samples.skipped_no_bh)
    if args.json:
        print(json.dumps(to_json(summary), ensure_ascii=False, indent=2))
    else:
        print(format_report(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
