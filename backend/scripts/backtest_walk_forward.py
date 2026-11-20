"""滚动重叠窗口（walk-forward）：把「三个窗口的三个点」换成一条窗口分布。

为什么需要它
------------
`backtest_regime_ab` 的四窗口里只有 y2/y3/ytd 三个点可用，且互不重叠：同一配置
在这三个窗口上的 σ 实测 10~14pp。任何「换配置后某窗口差 3~5pp」的读数都落在这条
噪声带里 —— 既证明不了变好，也证明不了变差（第 28 轮的种子带已经量过这件事）。

本脚本把窗口从「4 个固定窗口」换成「一条滚动窗口序列」：起点按 `--step-months`
前进、每段长 `--segment-months`，相邻段重叠。同一个配置因此得到几十个读数，
`summarize` 给出 `n / mean / sd / min / max / win_rate`；两个配置各自跑一份
JSONL，再用 `--compare` 做**逐段配对差分** —— 重叠窗口共享大部分行情，配对后
能把「行情本身」抵消掉一截，这是本脚本存在的唯一理由。

口径
----
- 每段的引擎配置照抄 `backtest_regime_ab.build_config` 的字段顺序与语义：
  `start_date` / `end_date` 用该段起止，`universe` 用 `--codes-file`，
  `initial_cash` / `top_n` / `risk_overrides.max_stocks` / `prefetch_write=False`
  / `market_regime`（`--modes on`）/ `selection_rank` / `selection_random_seed`；
- 成功行复用 `build_record` 做归一（`max_dd` → `max_drawdown` 回落、NaN/inf 记
  None、`status != done` 判失败），只保留本脚本需要的六个数：
  `ret / dd / trades / sharpe / bars_missing / sec`；
- `prefetch_write=False`，只读；除 `--out` / `--log` 不写文件；每次启动重建
  产物（与 A/B、种子带一致，跑批必须一个批次一个 `--out`）。

窗口生成
--------
`generate_segments(start, end, segment_months, step_months)` 返回
`[{"label": "2023-01-01_2023-07-01", "start": ..., "end": ...}, ...]`：

- 月份加法自己写（`datetime` + `calendar`），不引入新依赖；**月末对齐**：
  1-31 + 1 个月 = 2-28（闰年 2-29），3-31 + 1 个月 = 4-30；
- 段尾超过 `--end` 截断到 `--end`（末段因此可以短于 `--segment-months`）；
- 每段至少 60 个自然日，否则跳过并记一条 warning（末尾那几个「只有十几天」的
  残段没有统计意义，硬跑只会往分布里塞一个假点）；
- 最后一段的 `end` 恒等于或早于 `--end`。

配对差分
--------
`paired_diff(a_rows, b_rows)` 按 `label` 求交集，逐段算 `a.ret - b.ret`（main 里
`a` = 本次跑出来的行、`b` = `--compare` 读进来的行）。只有一边有的 label（或
该边是失败行/缺 ret）不参与差分，只计入 `skipped`；`positive_ratio = 差值 > 0
的段数 / n`。判读方式：均值差的方向要和 `positive_ratio` 一致，且 `mean_diff`
明显大于 `sd_diff / sqrt(n)` 才值得当结论。

自检（可选）
------------
`--verify` 打开「跑完自检」：全部段落盘后，用 `backend.scripts.backtest_verify`
的判据读一遍刚写完的 `--out`，把可疑格打到 stdout 并写进日志；确实有可疑格时
再打一行 `WARNING: ...`。它**只报告**：不重跑任何一段、不改退出码（可疑是结论，
不是运行失败）；读文件或体检本身出错也只打一行 warning，不会把整批拖成失败。
阈值用 `--verify-mad-z`（默认 4.0，给 0 关掉这条）/ `--verify-floor`（默认沿用
体检器的 −35）调。不带 `--verify` 时这段逻辑根本不执行，输出与文件逐字节不变。

池子基准（可选）
----------------
`--pool-bh` 打开后，每段额外算一次「同一代码清单、同一窗口的等权买入持有」
收益（%），实现直接复用 `backtest_regime_ab.pool_buy_hold`（不写第二套口径）：

- 每行记录多一个 `bh` 键：算不出来记 `null`（绝不记 0）；基准只依赖 codes 与
  窗口，与引擎无关，所以引擎失败的那一段**照样有** `bh`（失败行仍然没有 `ret`）；
- 汇总表在 `ret_mean` 后多一列 `bh`（有数的段求均值，缺值写 `-`）；
- 日志每段多一行 `[窗口] pool_bh=...`（与 A/B 脚本同格式）；
- 基准自己抛异常只打一行 stderr warning 并记 `null`：**不改退出码、不中断整批**。

不带这个开关时，记录、汇总表、日志与历史产物逐字节一致。

成本读数（可选）
----------------
`--track-costs on` 时每段的引擎配置落 `config["track_costs"] = True`，引擎据此
在 `metrics["costs"]` 里挂 `{"commission", "stamp_duty", "total"}`；该段记录
**末尾**追加两个键（旧键一个都不动）：

- `cost`：`metrics["costs"]["total"]` 四舍五入到分（元）；
- `cost_pct`：`cost / 初始资金 × 100`（初始资金 = 该段的 `--cash`），两位小数；
  资金为 0 或非法时记 `null`（不是 0，也不是省略）。

`metrics["costs"]` 不存在 / 不是 dict / `total` 不是数字（字符串、布尔、NaN、
inf 都算）时**两个键都不出现**：没有读数 ≠ 这段免费，绝不写 0 冒充。失败段仍然
只有 `label`/`error`，不带这两个键。`off`（**默认**）时引擎配置里完全不落
`track_costs` 键，引擎因此不返回 `metrics["costs"]`，记录与历史逐字节一致。
脚本不按开关二次判断「要不要记成本」：引擎给了就记、没给就不记 —— 否则脚本与
引擎会各有一套「有没有读数」的口径，迟早漂移。

闸门回补（可选）
----------------
`--gate-backfill on` 时每段的引擎配置落 `config["gate_backfill"] = True`：
防御档把 top_n 里的候选拦掉后，引擎会**沿当日评分全序**继续往下找
「闸门允许（宽基/策略 ETF）+ 配额允许 + 一手买得起」的标的填补空出的名额，
已选成员的名次不动、被拦掉的候选也不会因此获准买入，并在
`metrics["gate_backfill"]` 里报 `{"enabled", "requested_slots", "added",
"skipped_quota", "skipped_unaffordable"}`。该段记录**末尾**因此追加一个
`backfilled`（int）= `added` —— 判定「这个开关到底有没有生效」不能只看
配置里写了 true。

口径（`_backfilled`，与 `_cost_reading` 同一条）：

- `metrics["gate_backfill"]["added"]` 是**真正的 int 且 ≥ 0** 才落键；
- `metrics` 没有这个键 / 不是 dict / `gate_backfill` 不是 dict / `added` 缺失、
  是 bool（`True` 不是「回补了 1 个」）、字符串、浮点、负数或 NaN 时，
  `backfilled` **整键不出现**：没有读数 ≠ 回补了 0 个，绝不写 0、也绝不写
  null 冒充；
- `added = 0` 是**合法读数**（开关开了但一个都没回补），照记 0 —— 这正是
  「开关生效但无候选可回补」与「引擎根本没给读数」的分界；
- 失败段仍然只有 `label`/`error`，不带这个键。

`off`（**默认**）时引擎配置里完全不落这个键（引擎缺省就是 False），记录与历史
逐字节一致；启动日志记 `gate_backfill=on|off`（`default` 只在程序化调用传
None 时出现），与 `regime_position_scale=` 同格式、紧跟在它后面。

完整 bars 守卫（默认开）
------------------------
`--require-complete-bars on`（**默认**）时，每段跑完立刻看这条记录的
`bars_missing`（引擎预取没覆盖到的标的数，0 = 完整）：

- 大于 0 说明这段的候选池被数据缺口缩过水，读数看着正常但少了一批标的：往
  stderr 打一行 `[incomplete] label=2023-01-01_2023-07-01 bars_missing=382`，
  并给**这一条**记录加 `"incomplete": true`（干净的段不落这个键，老产物形状
  不变）；
- 缺 `bars_missing` 键、或值不是数字（老 JSONL 没有这个字段）按 0 处理 ——
  「不知道」不等于「有缺口」，否则每一份历史对照都会突然变红；
- 照常跑完剩下的段（中途 abort 会让人拿不到剩下的读数），但整批结束后退出码
  是 3 而不是 0；
- 给 `off` 就完全不检查：记录、stderr、退出码与历史一致。这条守卫只回答
  「这批读数敢不敢信」，不重跑任何一段，也不改 `--out` 里的其它字段。

退出码
------
0 正常跑完（含个别/全部段失败）；2 参数、代码清单或输出/对照文件错误
（stderr 一行「错误：...」）；3 有段的 `bars_missing` > 0 且完整 bars 守卫
开着（默认）。`--verify` 的体检结果、`--pool-bh` 的基准失败都不影响退出码。

用法
----
    .venv\\Scripts\\python.exe -m backend.scripts.backtest_walk_forward ^
        --codes-file codes.txt --start 2023-01-01 --end 2026-11-01 ^
        --segment-months 6 --step-months 3 ^
        --risk-override intraday_stops=true --label stops_on ^
        --out /app/data/wf_stops_on.jsonl
    .venv\\Scripts\\python.exe -m backend.scripts.backtest_walk_forward ^
        --codes-file codes.txt --out /app/data/wf_off.jsonl
    .venv\\Scripts\\python.exe -m backend.scripts.backtest_walk_forward ^
        --codes-file codes.txt --out /app/data/wf_on.jsonl ^
        --compare /app/data/wf_off.jsonl
    .venv\\Scripts\\python.exe -m backend.scripts.backtest_walk_forward ^
        --codes-file codes.txt --out /app/data/wf_bh.jsonl --pool-bh
    .venv\\Scripts\\python.exe -m backend.scripts.backtest_walk_forward ^
        --codes-file codes.txt --out /app/data/wf_costs.jsonl --track-costs on
    .venv\\Scripts\\python.exe -m backend.scripts.backtest_walk_forward ^
        --codes-file codes.txt --out /app/data/wf_bf.jsonl --gate-backfill on
"""
from __future__ import annotations

import argparse
import calendar
import json
import math
import os
import statistics
import sys
import time
from contextlib import nullcontext
from datetime import date, datetime

# 模块级 import 是刻意的：测试契约要求
# `patch("backend.scripts.backtest_walk_forward.BacktestEngine")` 能替换构造点。
from backend.engine.backtest import BacktestEngine

# 体检器：只读 JSONL 的纯工具（不在 import 期做 I/O）。`--verify` 直接复用它
# 的判据，避免「跑批时一个口径、人工体检时另一个口径」。
from backend.scripts import backtest_verify

# 复用 A/B 脚本的口径与工具，不复制实现：
#   - `parse_risk_overrides` 是 --risk-override 的唯一解析器（本脚本不重写）；
#   - `build_record` 负责引擎返回值归一（status 校验、max_dd 回落、NaN→None）；
#   - `_load_codes` / `_same_path` / `_ensure_parent` / `_default_log_path` /
#     `_write_log` / `_text` / `_as_float` / `_as_int` / `_validate_numbers`
#     是同一套文件与格式化约定，抄一份只会让两边慢慢漂移。
from backend.scripts.backtest_regime_ab import (
    MODE_FLAGS,
    MODES,
    SELECTION_RANKS,
    RegimeAbError,
    _CONFIG_LEVEL_KEYS,
    _as_float,
    _as_int,
    _default_log_path,
    _ensure_parent,
    _load_codes,
    _same_path,
    _text,
    _validate_numbers,
    _write_log,
    build_record,
    parse_risk_overrides,
)

DEFAULT_START = "2023-01-01"
DEFAULT_END = "2026-11-01"
DEFAULT_SEGMENT_MONTHS = 6
DEFAULT_STEP_MONTHS = 3
DEFAULT_CASH = 5600.0
DEFAULT_TOP_N = 3
DEFAULT_MAX_STOCKS = 5
DEFAULT_MODES = "off"
DEFAULT_SELECTION_RANK = "score"
#: `--require-complete-bars` 的默认值：**默认开**。静默产出「少了一批标的」的
#: 收益率是这套脚本最贵的失败方式，宁可让跑批以 rc 3 收场，也不要一条好看的
#: 均值躺在 JSONL 里等人当真。
DEFAULT_REQUIRE_COMPLETE = "on"
#: `--track-costs` 的默认值：**默认 off**。成本读数要求引擎多记一笔账（佣金 +
#: 印花税），不开就是零额外开销；而且 off 时配置里完全不落键，默认产物形状与
#: 历史逐字节一致。
DEFAULT_TRACK_COSTS = "off"
#: `--gate-backfill` 的默认值：**默认 off**。off 时引擎配置里完全不落这个键
#: （引擎缺省就是 False），默认产物形状与历史逐字节一致；on 才落 True，并把
#: 引擎报的 `metrics["gate_backfill"]["added"]` 记进每段记录的 `backfilled`。
DEFAULT_GATE_BACKFILL = "off"
#: `--score-cache-fingerprint` 的默认值：**默认 auto**（沿用
#: `score_cache.default_namespace()` 解析出的命名空间，它带指纹段就带）。
DEFAULT_SCORE_CACHE_FINGERPRINT = "auto"
#: `--score-cache-fingerprint off` 的 WARNING 文案：只在缓存真的开着、且没显式
#: 给 `--score-cache-namespace` 时打。**只告警不改命名空间** —— 命名空间由
#: score_cache 自己拼，脚本这边改写它等于复制一份口径，两边很快就会漂移。
SCORE_CACHE_FINGERPRINT_WARNING = "已禁用缓存数据指纹，命中可能是旧数据算出的分数"

#: 一段至少要有 60 个自然日才进样本：再短的话样本里可能只有两三个交易日，
#: 「这一段的收益」就退化成「某一天恰好买了什么」，不是窗口读数。
MIN_SEGMENT_DAYS = 60

#: 错误文本截断长度（与 A/B 脚本同口径）：太长会把 JSON 行撑爆。
ERROR_LIMIT = 300

TASK_PREFIX = "walk"

#: 汇总表列。`sd` 是**样本标准差（n-1）**，与 `backtest_seed_band` 的 `ret_sd`
#: 同口径：这里把每个窗口当同分布的一次抽样，用 n-1 才是无偏估计。单样本没有
#: 离散度，`sd` 记 None（表里写 `-`），不是 0。
SUMMARY_HEADERS = ("n", "ret_mean", "ret_sd", "ret_min", "ret_max",
                   "win_rate", "dd_mean", "sharpe", "calmar", "errors")

#: `--pool-bh` 打开时汇总表多出的列：`bh` 紧跟在 `ret_mean` 后面，读法是
#: 「策略均值 vs 同池买入持有」；默认路径只用 `SUMMARY_HEADERS`（十列），
#: 所以关掉开关时表格逐字节不变。本脚本的 `_render_table` 全部右对齐，没有
#: A/B 脚本那套 `SUMMARY_RIGHT_ALIGNED`，新增列因此不需要第二份对齐表。
SUMMARY_HEADERS_BH = SUMMARY_HEADERS[:2] + ("bh",) + SUMMARY_HEADERS[2:]

#: `--pool-bh` 的基准失败告警（stderr 一行）：基准是附加读数，算不出来只降级
#: 成 `null`，不能让一段的基准失败把整批回测拖成失败。
POOL_BH_WARNING = "pool_bh 计算失败（{label}）：{error}"

#: 配对差分表列。`skipped` = 并集里没能配成对的 label 数（只有一边、或该边
#: 是失败行/缺 ret）；`positive_ratio` 是差值 > 0 的段数占比。
DIFF_HEADERS = ("n", "mean_diff", "sd_diff", "positive_ratio",
                "worst_diff", "best_diff", "skipped")

#: `--compare-field` 允许的字段。`ret`/`trades`/`sharpe` 越大越好，`dd` 越小越好。
DIFF_FIELDS = ("ret", "dd", "sharpe", "trades")

#: `--verify` 发现可疑格时的告警行（刻意用英文 `WARNING`，便于日志/CI 里 grep）。
VERIFY_WARNING = ("WARNING: {count} suspect cell(s) - "
                  "rerun them before trusting the band")

#: 完整 bars 守卫命中的 stderr 行。前缀固定、一行一段，便于在日志/CI 里 grep；
#: `label` 用窗口 label（与 `--compare` 配对键同一个字符串），别改成序号 ——
#: 人拿到这行要能直接去 JSONL 里定位。
INCOMPLETE_LINE = "[incomplete] label={label} bars_missing={missing}"

#: 守卫命中时的退出码：整批已经跑完，只是「这批读数里有被数据缺口污染的段」。
#: 与 2（参数错误、根本没跑）分开，脚本调用方才能安全地只把 2 当重跑信号。
RC_INCOMPLETE = 3

#: `--risk-override` 里属于顶层配置的键 → 本脚本里的正确写法。前四项与 A/B
#: 脚本的提示不同（它按窗口名，这里按滚动区间），所以复制一份再覆盖。
_CONFIG_LEVEL_HINTS = dict(_CONFIG_LEVEL_KEYS)
_CONFIG_LEVEL_HINTS.update({
    "start_date": "--start / --segment-months / --step-months",
    "end_date": "--end",
    "selection_random_seed": "--selection-seed",
    "market_regime": "--modes on",
    "score_cache": "--score-cache on",
    "score_cache_namespace": "--score-cache-namespace",
    "score_weights": "--weight NAME=VALUE",
})


class WalkForwardError(Exception):
    """参数/输入错误（rc 2）：区间、段长、步长、日期格式、对照文件不可读。"""


# ── 纯函数：日期与窗口生成 ──────────────────────────────────────────────────

def parse_date(value, name: str = "date") -> date:
    """把 `YYYY-MM-DD` / `date` / `datetime` 统一成 `date`；非法值抛错。

    接受 `date` 对象是给单测和程序化调用留的口子（`generate_segments` 内部就
    一直传 `date`），CLI 走字符串。
    """
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = _text(value)
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise WalkForwardError(
            f"{name} 只认 YYYY-MM-DD，收到 {value!r}") from None


def add_months(day: date, months: int) -> date:
    """加 N 个月，**按月末对齐**：1-31 + 1 月 → 2-28（闰年 2-29）。

    不能用 `timedelta(days=30*N)`：月份长度不等会让每一段的边界慢慢漂移，
    重叠窗口就失去「同一个日历锚点」的意义。这里先把 (年, 月) 折成月序号相加，
    再把「日」夹到目标月的最后一天 —— 这就是 `dateutil.relativedelta` 的行为，
    只是不为此多引一个依赖。
    """
    index = day.year * 12 + (day.month - 1) + int(months)
    year, month = divmod(index, 12)
    month += 1
    if not 1 <= year <= 9999:
        raise WalkForwardError(
            f"{day.isoformat()} 加 {months} 个月后超出可表示范围")
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last_day))


def _warn(sink, message: str) -> None:
    """warning 出口：给了回调就交给它（main 用它同时写 stderr 和日志），
    否则打到 stderr。绝不让一条 warning 中断窗口生成。"""
    if sink is not None:
        sink(message)
        return
    print(f"warning：{message}", file=sys.stderr)


def generate_segments(start, end, segment_months: int = DEFAULT_SEGMENT_MONTHS,
                      step_months: int = DEFAULT_STEP_MONTHS,
                      *, on_warning=None) -> list[dict]:
    """生成滚动窗口序列；参数非法抛 `WalkForwardError`。

    - 起点每 `step_months` 前进一次，段尾 = 起点 + `segment_months`；
    - 段尾超过 `end` 截断到 `end`（末段可以短于段长）；
    - 段长 < `MIN_SEGMENT_DAYS` 的残段跳过并 warning（不塞进分布）；
    - 起点正好等于 `end` 的那一段长度为 0，直接不生成（它连残段都不是）；
    - `label` 是 `起点_终点`，也是 `--compare` 配对用的键，**不要改名**。

    终止性：`step_months ≥ 1` 保证每次至少前进 28 天，循环必然结束。
    """
    first = parse_date(start, "--start")
    last = parse_date(end, "--end")
    try:
        segment = int(segment_months)
        step = int(step_months)
    except (TypeError, ValueError):
        raise WalkForwardError(
            f"--segment-months / --step-months 只认整数，收到 "
            f"{segment_months!r} / {step_months!r}") from None
    if segment < 1:
        raise WalkForwardError(
            f"segment_months 必须 ≥ 1（--segment-months），收到 {segment_months!r}")
    if step < 1:
        raise WalkForwardError(
            f"step_months 必须 ≥ 1（--step-months），收到 {step_months!r}")
    if first > last:
        raise WalkForwardError(
            f"--start（{first.isoformat()}）不能晚于 --end（{last.isoformat()}）")

    segments: list[dict] = []
    cursor = first
    # 严格小于：`cursor == last` 时这一段长度是 0 天，永远到不了 60 天，它根本
    # 不是一个「段」。用 `<` 而不是 `<=`，可以让每个非空区间末尾都不多冒一条
    # 「0 个自然日」的假 warning（真·残段仍然会 warning，见下）。
    while cursor < last:
        stop = add_months(cursor, segment)
        if stop > last:
            stop = last
        days = (stop - cursor).days
        label = f"{cursor.isoformat()}_{stop.isoformat()}"
        if days < MIN_SEGMENT_DAYS:
            _warn(on_warning,
                  f"跳过 {label}：只有 {days} 个自然日（< {MIN_SEGMENT_DAYS}）")
        else:
            segments.append({"label": label,
                             "start": cursor.isoformat(),
                             "end": stop.isoformat()})
        cursor = add_months(cursor, step)
    return segments


# ── 纯函数：配置与逐段记录 ──────────────────────────────────────────────────

def segment_config(codes, start, end, *, cash: float = DEFAULT_CASH,
                   top_n: int = DEFAULT_TOP_N,
                   max_stocks: int = DEFAULT_MAX_STOCKS,
                   extra_risk: dict | None = None,
                   mode: str = DEFAULT_MODES,
                   selection_rank: str = DEFAULT_SELECTION_RANK,
                   selection_seed: int | None = None,
                   selection_prefilter_top: int | None = None,
                   regime_position_scale: bool | None = None,
                   score_cache: bool | None = None,
                   score_cache_namespace: str | None = None,
                   score_weights: dict | None = None,
                   rotation: dict | None = None,
                   track_costs: bool | None = None,
                   gate_backfill: bool | None = None) -> dict:
    """拼一段的引擎配置（纯函数，单测直接调）。

    字段顺序与语义照抄 `backtest_regime_ab.build_config`；唯一区别是起止日来自
    该段而非固定窗口表，所以不能直接调 `build_config`（它只认 y1a/y2/y3/ytd）。

    显式落 `market_regime`（off=False / on=True）与 `prefetch_write=False`：
    实验配置必须自证，不能靠「键缺失 = 关闭」这种隐式约定。
    `selection_seed` 只在给了非 None 时落键 —— 「random 但没有合法 seed」的退化
    要由引擎自己记录，脚本不替它编种子。
    `selection_prefilter_top` 与它同一条约定：None = **不落键**（引擎缺省不过滤，
    历史产物形状逐字节不变）；给了就落键，`0` 是合法值（显式「先取前 0 名」=
    不过滤，引擎自己这么解释，脚本不二次翻译），负数才是参数错误（与 CLI 的
    rc 2 同一个判据）。
    `track_costs` 同理：None = 不落键（引擎默认不记成本，历史产物形状不变），
    True/False = 显式落键（`bool(track_costs)`）—— 实验配置必须自证。
    `gate_backfill` 与它同一条约定：None = 不落键（引擎默认关闭），显式
    True/False 才落键；`--gate-backfill off`（默认）走的是 None，配置形状因此
    与历史一致。两个键都追加在配置末尾，历史键序一位都不动。
    """
    key = _text(mode).lower()
    if key not in MODE_FLAGS:
        raise RegimeAbError(f"未知模式 {mode!r}（可选：{'/'.join(MODES)}）")
    rank = _text(selection_rank).strip().lower() or DEFAULT_SELECTION_RANK
    if rank not in SELECTION_RANKS:
        raise RegimeAbError(
            f"未知排序口径 {selection_rank!r}（可选：{'/'.join(SELECTION_RANKS)}）")
    seed: int | None = None
    if selection_seed is not None:
        if (not isinstance(selection_seed, int) or isinstance(selection_seed, bool)
                or selection_seed < 0):
            raise RegimeAbError(
                f"selection_seed 必须是非负整数，收到 {selection_seed!r}")
        seed = int(selection_seed)
    # 预筛名额：None = 不落键；0 是合法值（显式不过滤），只有负数/非整数才拒。
    prefilter: int | None = None
    if selection_prefilter_top is not None:
        if (not isinstance(selection_prefilter_top, int)
                or isinstance(selection_prefilter_top, bool)
                or selection_prefilter_top < 0):
            raise RegimeAbError(
                "selection_prefilter_top 必须是非负整数，收到 "
                f"{selection_prefilter_top!r}")
        prefilter = int(selection_prefilter_top)

    risk_overrides = {"max_stocks": int(max_stocks)}
    # 额外开关并进来；`max_stocks` 若在 extra 里重复出现，以 --risk-override 为准
    # （显式覆盖优先，与 A/B 脚本一致）。
    for key_name, value in (extra_risk or {}).items():
        name = str(key_name)
        if name in _CONFIG_LEVEL_HINTS:
            raise RegimeAbError(
                f"--risk-override 不接受顶层配置键 {name!r}（应改用 "
                f"{_CONFIG_LEVEL_HINTS[name]}）；放进 risk_overrides 引擎不会读，"
                "整批回测会静默跑成不含该开关的对照")
        risk_overrides[name] = value

    config = {
        "start_date": parse_date(start, "段起点").isoformat(),
        "end_date": parse_date(end, "段终点").isoformat(),
        "initial_cash": float(cash),
        "top_n": int(top_n),
        "universe": [str(code) for code in (codes or ())],
        "risk_overrides": risk_overrides,
        "prefetch_write": False,
        "market_regime": bool(MODE_FLAGS[key]),
        "selection_rank": rank,
    }
    if seed is not None:
        config["selection_random_seed"] = seed
    # 预筛名额：只在显式给值时落键（含 0），缺省不出现该键，历史键序不变。
    if prefilter is not None:
        config["selection_prefilter_top"] = prefilter
    # 闸门开着时「仓位打不打折」：只在显式给值时落键，None = 沿用引擎默认 True，
    # 历史产物形状不变。
    if regime_position_scale is not None:
        config["regime_position_scale"] = bool(regime_position_scale)
    # 评分缓存：None = 不落键（引擎默认关闭）。命名空间单独给时才落键，
    # 不给就让引擎按 bars 集合 + 权重签名自己拼，避免两处口径不一致。
    if score_cache is not None:
        config["score_cache"] = bool(score_cache)
    if score_cache_namespace:
        config["score_cache"] = True
        config["score_cache_namespace"] = str(score_cache_namespace)
    # 单次因子权重覆盖（消融）：只在真的给了权重时落键，历史产物形状不变。
    # 缺项由引擎侧按内置权重补齐，显式 0 = 关闭该因子，负权重 = 反向。
    if score_weights:
        if not isinstance(score_weights, dict):
            raise RegimeAbError(
                f"score_weights 必须是 {{因子名: 权重}} 字典，收到 {score_weights!r}")
        normalized: dict[str, float] = {}
        for name, value in score_weights.items():
            factor = str(name or "").strip()
            if not factor:
                raise RegimeAbError("score_weights 里不能有空因子名")
            try:
                number = float(value)
            except (TypeError, ValueError):
                raise RegimeAbError(
                    f"score_weights[{factor!r}] 不是数字：{value!r}") from None
            if not math.isfinite(number):
                raise RegimeAbError(
                    f"score_weights[{factor!r}] 必须是有限数字：{value!r}")
            normalized[factor] = number
        config["score_weights"] = normalized
    # 换手旋钮（rotation.*）是顶层配置块，`--risk-override` 读不到它；
    # 显式给值时才落键，默认产物形状不变。
    if rotation:
        if not isinstance(rotation, dict):
            raise RegimeAbError(
                f"rotation 必须是 {{键: 值}} 字典，收到 {rotation!r}")
        config["rotation"] = {str(k): v for k, v in rotation.items()}
    # 成本读数：None = 不落键（引擎默认不记成本）；显式 True/False 才落键。
    # 放在配置末尾，历史键序因此一位都不动。
    if track_costs is not None:
        config["track_costs"] = bool(track_costs)
    # 闸门回补：None = 不落键（引擎默认关闭，历史产物形状不变）；显式 True/False
    # 才落键。同样放在末尾，历史键序一位都不动。
    if gate_backfill is not None:
        config["gate_backfill"] = bool(gate_backfill)
    return config


def _literal(value) -> str:
    """label 里的值写法：bool 小写（`true`/`false`），其余 `str`。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def default_label(selection_rank: str = DEFAULT_SELECTION_RANK,
                  extra_risk: dict | None = None, *,
                  max_stocks: int = DEFAULT_MAX_STOCKS) -> str:
    """`--label` 的默认值：`排序口径|风控摘要`（键排序，两次跑可逐字对比）。

    例：`score|intraday_stops=true,max_stocks=5`。它不是配对键（配对用窗口
    `label`），只是让人在 JSONL 与日志里一眼看出这份产物是哪个配置。
    """
    rank = _text(selection_rank).strip().lower() or DEFAULT_SELECTION_RANK
    risk = {"max_stocks": int(max_stocks)}
    risk.update({str(key): value for key, value in (extra_risk or {}).items()})
    pairs = ",".join(f"{key}={_literal(risk[key])}" for key in sorted(risk))
    return f"{rank}|{pairs}" if pairs else rank


def _bars_missing(record) -> int:
    """这条记录的 `bars_missing`；缺键 / 非数字 / 非正数一律按 0（= 完整）。

    为什么缺键按 0：`bars_missing` 是引擎预取那一轮才落进 JSONL 的字段，老产物
    根本没有这个键。把「没有这个字段」当失败，会让每一份历史对照突然变红，而
    它真正的含义是「当时还没统计」——不知道 ≠ 有缺口。真·缺口由引擎自己数
    （`metrics.prefetch.missing_count`），它只会是非负整数；负数、NaN、字符串
    垃圾同样按「没有可用信息」处理，绝不因为脏值把整批判成失败。

    返回 int 而不是 None，是为了让调用点只判断一次 `> 0`。
    """
    if not isinstance(record, dict):
        return 0
    value = _as_int(record.get("bars_missing"))
    if value is None or value <= 0:
        return 0
    return value


def _lot_skips(result) -> int | None:
    """这一段的「买不起」次数：一手门槛 + 现金不足，取不到就 None。

    为什么单独记：真实资金 5,600 元、单标上限 20% 时，股价 > 11.16 元的票一手都
    买不起，引擎静默跳过（仓位没建、候选台账却记 `buyable`）。这个计数是「组合
    为什么长成 ETF 篮子」的直接测量，不该只留在 metrics 里没人看。
    老产物没有这两个键 → 回 None（不知道 ≠ 0）。
    """
    metrics = (result or {}).get("metrics")
    if not isinstance(metrics, dict):
        return None
    lot = metrics.get("lot_size_skips")
    cash = metrics.get("cash_skips")
    if lot is None and cash is None:
        return None
    return (lot or 0) + (cash or 0)


def _cost_reading(result, cash) -> dict | None:
    """这一段「交了多少过路费」：`{"cost": 元, "cost_pct": 占初始资金 %}`。

    只在引擎**真的给了** `metrics["costs"]["total"]` 时才返回两个键；缺键、不是
    dict、`total` 不是数字（字符串 / 布尔 / NaN / inf 都算）一律返回 None ——
    调用点据此一个键都不落：没有读数 ≠ 这段免费，绝不写 0、也绝不写 null 冒充。

    为什么不用 `_as_float`：它会把 `"168.0"` 这类字符串也转成数字，等于替引擎
    把脏值洗成一个「看起来正常」的成本读数。成本是要拿去和收益对照的，宁可缺，
    不可假。

    `cost` 四舍五入到分；`cost_pct` 用**同一个**（已取整的）`cost` 除以该段的
    `cash`（`--cash`，与 `config["initial_cash"]` 同源），再保留两位小数。
    资金为 0 或非法时 `cost_pct` 记 None（除零没有意义），`cost` 照记 ——
    「不知道占比」不该把「交了多少钱」也一起丢掉。
    """
    metrics = result.get("metrics") if isinstance(result, dict) else None
    if not isinstance(metrics, dict):
        return None
    costs = metrics.get("costs")
    if not isinstance(costs, dict):
        return None
    total = costs.get("total")
    # 只认真正的数字：bool 是 int 的子类，`True` 不是「1 元成本」。
    if isinstance(total, bool) or not isinstance(total, (int, float)):
        return None
    try:
        number = float(total)
    except (TypeError, ValueError, OverflowError):  # 天文数字的 int 会 Overflow
        return None
    if not math.isfinite(number):
        return None
    cost = round(number, 2)
    percent = None
    base = None
    if not isinstance(cash, bool):
        try:
            base = float(cash)
        except (TypeError, ValueError, OverflowError):
            base = None
    if base is not None and math.isfinite(base) and base != 0:
        percent = round(cost / base * 100, 2)
        # 极端比值（1e308 元 / 1e-300 元）会溢出成 inf；JSON 里那是不合法的
        # `Infinity`，下游 `json.loads` 直接炸 —— 记 None 比记一个坏数安全。
        if not math.isfinite(percent):
            percent = None
    return {"cost": cost, "cost_pct": percent}


def _backfilled(result) -> int | None:
    """这一段的闸门回补段数：`metrics["gate_backfill"]["added"]`，取不到就 None。

    只在引擎**真的给了**这个读数时返回 int：`metrics` 缺失 / 不是 dict、
    `gate_backfill` 缺失 / 不是 dict、`added` 缺失 / 是 bool（`True` 不是「回补了
    1 个」）/ 是字符串或浮点 / 是负数 / 是 NaN，一律 None —— 调用点据此整键不落：
    没有读数 ≠ 回补了 0 个，绝不写 0、也绝不写 null 冒充。

    为什么不复用 `_as_int`：它会把 `"3"` 与 `3.0` 洗成 3，等于替引擎把脏值修成
    「看起来正常」的回补数。这个数要用来判定「开关到底有没有生效」，宁可缺，
    不可假（与 `_cost_reading` 同一条理由）。

    0 是**合法读数**（开关开了、但没有候选可回补），所以调用点只能用
    `is not None` 判断，不能看真值 —— 否则「回补了 0 个」会被误当成「没读数」。
    """
    metrics = result.get("metrics") if isinstance(result, dict) else None
    if not isinstance(metrics, dict):
        return None
    info = metrics.get("gate_backfill")
    if not isinstance(info, dict):
        return None
    added = info.get("added")
    if isinstance(added, bool) or not isinstance(added, int) or added < 0:
        return None
    return added


def _parse_weight_overrides(items) -> dict[str, float]:
    """解析可重复的 `--weight NAME=VALUE`；重复键**后者覆盖前者**。

    空串、缺 `=`、缺因子名、非数字或非有限值都抛 `WalkForwardError`
    （main 转成 rc 2）。允许负权重（表示反向使用），也允许 0（关闭因子）。
    """
    weights: dict[str, float] = {}
    for raw in items or ():
        text = _text(raw)
        if not text:
            raise WalkForwardError("--weight 不能为空，应形如 因子名=权重")
        name, sep, value = text.partition("=")
        if not sep:
            raise WalkForwardError(
                f"--weight {text!r} 缺少 '='，应形如 因子名=权重"
                "（如 --weight 布林线均值回归=0）")
        name = name.strip()
        if not name:
            raise WalkForwardError(
                f"--weight {text!r} 缺少因子名，应形如 因子名=权重")
        try:
            number = float(value.strip())
        except (TypeError, ValueError):
            raise WalkForwardError(
                f"--weight {text!r} 的权重不是数字：{value.strip()!r}") from None
        if not math.isfinite(number):
            raise WalkForwardError(
                f"--weight {text!r} 的权重必须是有限数字：{value.strip()!r}")
        weights[name] = number
    return weights


def _format_score_weights(weights: dict[str, float] | None) -> str:
    """日志里的权重摘要：`default` 或按因子名排序的 `{名=权重,...}`。"""
    if not weights:
        return "default"
    pairs = ",".join(f"{name}={weights[name]:g}" for name in sorted(weights))
    return "{" + pairs + "}"


def segment_pool_bh(codes, segment) -> float | None:
    """一段的「同池等权买入持有」收益（%）；算不出来一律 `None`。

    实现**复用** `backtest_regime_ab.pool_buy_hold`（首日收盘买、末日收盘卖、
    逐只等权），这里不写第二套口径 —— 否则「跑批时的基准」和「A/B 里的基准」
    会慢慢变成两个数。`import` 放在函数内是任务契约的一部分：那个模块的取数
    路径才 `import bar_store`（要 Mongo），惰性 import 让单测只 patch 模块属性
    就能跑，不必连库。

    **任何异常都只 warning + None**：基准是附加读数，一段算不出来不能让整批
    回测失败（与 `--verify` 同一条契约）；返回 `None`（取不到数据）是正常降级，
    不告警 —— 那是「没有 K 线」，不是「脚本出错」。
    """
    label = _text(segment.get("label")) or "?"
    try:
        from backend.scripts.backtest_regime_ab import pool_buy_hold
        value = pool_buy_hold(codes, segment["start"], segment["end"])
    except Exception as exc:            # noqa: BLE001 - 基准失败不许拖垮整批
        _warn(None, POOL_BH_WARNING.format(label=label, error=exc))
        return None
    # NaN/inf/非数字一律按缺失处理：`json.dumps` 会把 NaN/inf 写成非标准 JSON，
    # 下游严格解析器直接失败。
    return _as_float(value)


def run_segments(codes, segments, *, cash: float = DEFAULT_CASH,
                 top_n: int = DEFAULT_TOP_N,
                 max_stocks: int = DEFAULT_MAX_STOCKS,
                 extra_risk: dict | None = None,
                 mode: str = DEFAULT_MODES,
                 selection_rank: str = DEFAULT_SELECTION_RANK,
                 selection_seed: int | None = None,
                 selection_prefilter_top: int | None = None,
                 regime_position_scale: bool | None = None,
                 score_cache: bool | None = None,
                 score_cache_namespace: str | None = None,
                 score_weights: dict | None = None,
                 rotation: dict | None = None,
                 config_label: str = "", runner=None,
                 on_record=None, entries_sink=None,
                 pool_bh: bool = False,
                 require_complete_bars: bool = False,
                 track_costs: bool | None = None,
                 gate_backfill: bool | None = None) -> list[dict]:
    """逐段跑回测，返回明细记录（失败段是 `{"label", "error"}` 形状）。

    `runner(config, task_id)` 可注入，默认 `BacktestEngine(config).run(task_id)`；
    单段异常只坏这一条（错误文本截到 `ERROR_LIMIT`），**不中断整批**，与 A/B、
    种子带同一条跑批契约。失败行只有 label/error 两个键：它没有读数，不该被
    汇总或差分当成一个 0。

    `entries_sink(label, orders)` 若给出，则每段成功后把该段的 `orders`
    （买/卖流水，含 reason 与 pnl）交给它。失败段不调它 —— 没有成交就别说
    「这段没有买卖」。

    `pool_bh=True`（`--pool-bh`）时每段多算一次同池买入持有，并给**每条**记录
    补一个 `bh` 键（算不出来是 `None`，绝不省略、绝不写 0）：基准只依赖 codes
    与窗口，与引擎无关，所以失败段也带 `bh` —— 失败段仍然没有 `ret`，两个键
    各说各的。默认 False 时记录形状与历史逐字节一致。

    `require_complete_bars=True`（`--require-complete-bars on`，CLI 默认）时，
    `bars_missing > 0` 的段会被打上 `incomplete` 键并往 stderr 打一行
    `[incomplete] ...`，其余行为不变（**不中断**整批）。失败段没有 `bars_missing`
    键 → 按 0 处理，不受这条守卫影响。默认 False 时记录里绝不出现这个键，
    产物与历史逐字节一致。

    `track_costs` 原样透传给 `segment_config`（None = 不落键，True/False =
    显式落键）。记录是否带 `cost`/`cost_pct` **不按这个开关二次判断**，只看
    引擎返回的 `metrics["costs"]`：有就追加在记录最末尾，没有/是脏值就一个键
    都不落（`_cost_reading`）。引擎在 `track_costs` 关闭时本就不挂这个键，所以
    默认路径的记录形状与历史逐字节一致；失败段永远只有 `label`/`error`。

    `gate_backfill` 原样透传给 `segment_config`（None = 不落键）。记录是否带
    `backfilled` 同样**不按这个开关二次判断**，只看引擎返回的
    `metrics["gate_backfill"]["added"]`：合法 int（含 0）就追加在记录最末尾
    （`cost`/`cost_pct` 之后），缺键/脏值就一个键都不落（`_backfilled`）。
    `added=0` 照记 0 —— 「开关生效但无候选可回补」是读数，不是「没有读数」；
    失败段永远没有这个键。默认路径的记录形状与历史逐字节一致。

    `selection_prefilter_top` 原样透传给 `segment_config`（None = 不落键，
    含 0 的合法值 = 显式不过滤，负数在那里就抛 `RegimeAbError`）。
    """
    tag = config_label or default_label(selection_rank, extra_risk,
                                        max_stocks=max_stocks)
    run = runner or (lambda config, task_id: BacktestEngine(config).run(task_id))
    records: list[dict] = []
    for segment in segments:
        label = segment["label"]
        # 基准在计时之前算：它的耗时不该算进这段回测的 `sec`（那是引擎读数）。
        bh = segment_pool_bh(codes, segment) if pool_bh else None
        config = segment_config(
            codes, segment["start"], segment["end"], cash=cash, top_n=top_n,
            max_stocks=max_stocks, extra_risk=extra_risk, mode=mode,
            selection_rank=selection_rank, selection_seed=selection_seed,
            selection_prefilter_top=selection_prefilter_top,
            regime_position_scale=regime_position_scale,
            score_cache=score_cache,
            score_cache_namespace=score_cache_namespace,
            score_weights=score_weights, rotation=rotation,
            track_costs=track_costs, gate_backfill=gate_backfill)
        started = time.perf_counter()
        # 读数兜底值：只有这一段成功、且真的从引擎拿到读数时才会被改写。
        cost_reading = None
        backfilled = None
        try:
            result = run(config, f"{TASK_PREFIX}-{label}")
            base = build_record(label, mode, result,
                                time.perf_counter() - started)
            record = {
                "label": label,
                "start": segment["start"],
                "end": segment["end"],
                "sec": base["sec"],
                "ret": base["ret"],
                "dd": base["dd"],
                "trades": base["trades"],
                "sharpe": base["sharpe"],
                "bars_missing": base["bars_missing"],
                "lot_skips": _lot_skips(result),
                "config_label": tag,
            }
            if entries_sink is not None:
                entries_sink(label, list(result.get("orders") or ()))
            # 成本/回补都放在最后取：`entries_sink` 抛异常时这两行不会执行，记录
            # 退化成失败行，读数键因此绝不会挂到失败行上。
            cost_reading = _cost_reading(result, cash)
            backfilled = _backfilled(result)
        except Exception as exc:            # noqa: BLE001 - 单段失败不中断整批
            record = {"label": label, "error": str(exc)[:ERROR_LIMIT]}
        # 基准与引擎无关，放在 try 外面补键：成功段和失败段都带 `bh`（算不出来
        # 是 None）。放在记录最后，成功行的键顺序因此与历史完全一致。
        if pool_bh:
            record["bh"] = bh
        # 完整 bars 守卫：`bars_missing > 0` 说明这段的候选池被数据缺口缩过水，
        # 读数看着正常其实少了一批标的。只给被污染的段打标（干净段不落键）并打
        # 一行 stderr，然后**照常跑下一段** —— 中途 abort 会让人拿不到剩下的读数。
        # 失败段没有 `bars_missing` 键 → 按 0 处理，与「单段失败不中断整批」并存。
        if require_complete_bars:
            missing = _bars_missing(record)
            if missing:
                record["incomplete"] = True
                print(INCOMPLETE_LINE.format(label=label, missing=missing),
                      file=sys.stderr, flush=True)
        # 成本键追加在**记录最末尾**：既有键（含 `bh`/`incomplete`）一个都不动，
        # 历史键序断言因此不受影响。失败行没有读数 → 一个键都不加。
        if cost_reading is not None and "error" not in record:
            record.update(cost_reading)
        # 回补读数排在成本键**之后**（记录最后一个键）：`0` 是合法读数，所以判
        # `is not None` 而不是真值 —— 「回补了 0 个」与「没有读数」必须分得开。
        if backfilled is not None and "error" not in record:
            record["backfilled"] = backfilled
        records.append(record)
        if on_record is not None:
            on_record(record)
    return records


# ── 纯函数：汇总与配对差分 ──────────────────────────────────────────────────

def summarize(rows) -> dict:
    """汇总 `ret` 分布与风险指标：`n / mean / sd / min / max / win_rate /
    dd_mean / sharpe_mean / calmar_mean`（外加 errors）。

    - 只统计**没有** `error` 且 `ret` 可转成有限数的行（失败段、NaN 行不进样本）；
    - `sd` 是**样本标准差（n-1）**，与 `backtest_seed_band` 的 `ret_sd` 同口径；
      单样本（n=1）没有离散度 → None，不是 0；
    - `win_rate` = `ret > 0` 的段数 / n，是 0~1 的**比例**（表里再乘 100 显示）；
    - `dd_mean` 只统计有 `dd` 的段；`sharpe_mean` 只统计有 `sharpe` 的段；
    - `calmar_mean` = 逐段 `ret / dd` 的均值（dd 为 0 或缺失的段跳过），它回答的
      是「每承受 1% 回撤换回多少收益」，比单看收益更贴合这套策略的真实定位 ——
      历轮读数反复显示它在牛市跑输自己的篮子、在熊市靠空仓/止损少亏；
    - `bh_mean` = **同一批样本**（有 `ret` 的段）里有 `bh` 的段的均值 —— 两列
      同分母，表里 `n` 与 `bh` 才读得通；失败段虽然也带 `bh`（基准与引擎无关），
      但它没有 `ret`，不进汇总。只有 `--pool-bh` 的产物才有这个键，而且它总在
      结果里、只有打开开关时 `format_summary` 才渲染成一列 —— 关掉开关时没人
      读这个键，产物因此逐字节不变；
    - n=0 时所有统计量都是 None（不除零、不编 0），`errors` 照常计数。
    """
    rets: list[float] = []
    dds: list[float] = []
    sharpes: list[float] = []
    calmars: list[float] = []
    bhs: list[float] = []
    errors = 0
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        if "error" in row:
            errors += 1
            continue
        ret = _as_float(row.get("ret"))
        if ret is None:
            continue
        rets.append(ret)
        dd = _as_float(row.get("dd"))
        if dd is not None:
            dds.append(dd)
            if dd > 0:
                calmars.append(ret / dd)
        sharpe = _as_float(row.get("sharpe"))
        if sharpe is not None:
            sharpes.append(sharpe)
        bh = _as_float(row.get("bh"))
        if bh is not None:
            bhs.append(bh)
    n = len(rets)
    return {
        "n": n,
        "mean": round(statistics.mean(rets), 2) if n else None,
        "sd": round(statistics.stdev(rets), 2) if n > 1 else None,
        "min": round(min(rets), 2) if n else None,
        "max": round(max(rets), 2) if n else None,
        "win_rate": round(sum(1 for ret in rets if ret > 0) / n, 4) if n else None,
        "dd_mean": round(statistics.mean(dds), 2) if dds else None,
        "sharpe_mean": round(statistics.mean(sharpes), 3) if sharpes else None,
        "calmar_mean": round(statistics.mean(calmars), 2) if calmars else None,
        "bh_mean": round(statistics.mean(bhs), 2) if bhs else None,
        "errors": errors,
    }


def _ret_by_label(rows, field: str = "ret") -> dict[str, float]:
    """`label → field` 表；失败行、缺 label、值非有限数一律不进表。

    同一 label 重复出现时以**最后一条**为准（正常产物里 label 唯一，这里只是
    不让手写的对照文件把整次比对炸掉）。
    """
    table: dict[str, float] = {}
    for row in rows or ():
        if not isinstance(row, dict) or "error" in row:
            continue
        label = _text(row.get("label"))
        value = _as_float(row.get(field))
        if not label or value is None:
            continue
        table[label] = value
    return table


def paired_diff(a_rows, b_rows, field: str = "ret") -> dict:
    """按 `label` 配对算 `a.<field> - b.<field>` 的分布（默认 `ret`）。

    返回 `n / mean_diff / sd_diff / positive_ratio / worst_diff / best_diff /
    skipped`：

    - `n` = 两侧都有可用数值的 label 数；`skipped` = 并集里没配成对的 label 数
      （只有一边、或该边是失败行/缺值）—— 单边段不参与差分，但也别静默消失；
    - `sd_diff` 同样是样本标准差（n-1），n=1 时 None；
    - `positive_ratio` = `差值 > 0` 的段数 / n（**不含**差值为 0 的段）；
    - n=0 时除 `skipped`/`n` 外全是 None，不抛、不除零。

    对 `dd`（回撤）差分时方向是反的：差值为负代表**本次回撤更小**，判读要看
    `mean_diff < 0` 且 `positive_ratio < 0.5`。
    """
    left = _ret_by_label(a_rows, field)
    right = _ret_by_label(b_rows, field)
    labels = [label for label in left if label in right]
    diffs = [left[label] - right[label] for label in labels]
    n = len(diffs)
    unpaired = len(set(left) | set(right)) - n
    return {
        "n": n,
        "mean_diff": round(statistics.mean(diffs), 2) if n else None,
        "sd_diff": round(statistics.stdev(diffs), 2) if n > 1 else None,
        "positive_ratio": (round(sum(1 for diff in diffs if diff > 0) / n, 4)
                           if n else None),
        "worst_diff": round(min(diffs), 2) if n else None,
        "best_diff": round(max(diffs), 2) if n else None,
        "skipped": unpaired,
    }


# ── 纯函数：定宽表 ──────────────────────────────────────────────────────────

def _fmt_num(value) -> str:
    """带符号两位小数（收益/σ/差值都读成正负百分数）；缺值写 `-`。"""
    number = _as_float(value)
    return "-" if number is None else f"{number:+.2f}"


def _fmt_rate(value) -> str:
    """0~1 的比例 → `75.0%`；缺值写 `-`。"""
    number = _as_float(value)
    return "-" if number is None else f"{number * 100:.1f}%"


def _fmt_count(value) -> str:
    number = _as_int(value)
    return "-" if number is None else str(number)


def _render_table(headers, rows) -> str:
    """定宽表：表头 + 虚线 + 数据行，**全数字列右对齐**（与 A/B 汇总表同读法）。"""
    rows = [tuple(str(cell) for cell in row) for row in rows]
    widths = [
        max([len(headers[index])] + [len(row[index]) for row in rows])
        for index in range(len(headers))
    ]
    lines = []
    for index, row in enumerate([headers, *rows]):
        cells = [cell.rjust(widths[i]) for i, cell in enumerate(row)]
        lines.append("  ".join(cells).rstrip())
        if index == 0:
            lines.append("  ".join("-" * width for width in widths))
    return "\n".join(lines)


def format_summary(summary, *, pool_bh: bool = False) -> str:
    """把 `summarize` 的结果排成一行定宽表（缺值列写 `-`，n=0 也不炸）。

    `pool_bh=True`（`--pool-bh`）时在 `ret_mean` 后插入 `bh` 列 —— 表头用
    `SUMMARY_HEADERS_BH`，单元格用同一个 `_fmt_num`（`+10.00`），读法与其它
    百分数列一致。默认 False 时仍是十列、`SUMMARY_HEADERS` 原样，表格逐字节
    不变（外部断言表头宽度的测试不受影响）。
    """
    summary = summary or {}
    row = [
        _fmt_count(summary.get("n")),
        _fmt_num(summary.get("mean")),
        _fmt_num(summary.get("sd")),
        _fmt_num(summary.get("min")),
        _fmt_num(summary.get("max")),
        _fmt_rate(summary.get("win_rate")),
        _fmt_num(summary.get("dd_mean")),
        _fmt_num(summary.get("sharpe_mean")),
        _fmt_num(summary.get("calmar_mean")),
        _fmt_count(summary.get("errors")),
    ]
    if not pool_bh:
        return _render_table(SUMMARY_HEADERS, [tuple(row)])
    row.insert(2, _fmt_num(summary.get("bh_mean")))
    return _render_table(SUMMARY_HEADERS_BH, [tuple(row)])


def format_paired_diff(diff, *, title: str | None = None) -> str:
    """把 `paired_diff` 的结果排成定宽表；`title` 非空时作为首行。"""
    diff = diff or {}
    row = (
        _fmt_count(diff.get("n")),
        _fmt_num(diff.get("mean_diff")),
        _fmt_num(diff.get("sd_diff")),
        _fmt_rate(diff.get("positive_ratio")),
        _fmt_num(diff.get("worst_diff")),
        _fmt_num(diff.get("best_diff")),
        _fmt_count(diff.get("skipped")),
    )
    table = _render_table(DIFF_HEADERS, [row])
    return f"{title}\n{table}" if title else table


# ── 文件与 CLI ──────────────────────────────────────────────────────────────

def load_rows(path: str) -> list[dict]:
    """读一份 walk-forward JSONL；读不了/坏行抛 `WalkForwardError`（带行号）。

    只认「一行一个 JSON 对象」：空行跳过，其他形状直接报错 —— 拿错文件（比如
    把 A/B 的 `.json` 数组喂进来）时，人需要看到的是「第 1 行不是 JSON 对象」，
    而不是一条静默的空配对结果。
    """
    rows: list[dict] = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for number, line in enumerate(handle, 1):
                text = line.strip()
                if not text:
                    continue
                try:
                    row = json.loads(text)
                except json.JSONDecodeError as exc:
                    raise WalkForwardError(
                        f"--compare {path} 第 {number} 行不是合法 JSON：{exc}"
                    ) from None
                if not isinstance(row, dict):
                    raise WalkForwardError(
                        f"--compare {path} 第 {number} 行不是 JSON 对象")
                rows.append(row)
    except (OSError, UnicodeError) as exc:
        raise WalkForwardError(f"读不了 --compare {path}：{exc}") from None
    return rows


def _run_verification(out_path: str, log_fh, *, mad_z, floor) -> int:
    """体检刚写完的 `--out`，可疑格打到 stdout 并写进日志；返回可疑格数量。

    `--verify` 的全部动作都在这里，方便单测**不跑回测**直接调：

    - 读文件、挑可疑格、排版的判据全部来自 `backtest_verify`（`load_rows` /
      `pick_baseline` / `find_suspects` / `format_suspects`），本脚本不重写一套，
      否则「跑批自检」与「人工体检」会慢慢变成两个口径；
    - `mad_z` / `floor` 原样交给 `find_suspects`：`mad_z=0` 与 `floor=None` 都是
      「关掉那一条」，语义由体检器决定，这里不做二次解释；
    - **没有可疑格时 stdout 一行都不写**（跑批输出保持干净），日志里仍记一行，
      证明这次体检跑过；有可疑格时打印表格 + 一行 `WARNING: ...`；
    - 读文件失败、体检器抛异常、写日志失败都只打一行 warning（**不抛栈**）并返回
      0：体检是跑批的附加动作，不能把一整批回测拖成失败，也不能改退出码。
    """
    count = 0
    try:
        rows = backtest_verify.load_rows(out_path)
        baseline = backtest_verify.pick_baseline(rows)
        suspects = backtest_verify.find_suspects(rows, mad_z=mad_z,
                                                 floor=floor)
        count = len(suspects)
        text = backtest_verify.format_suspects(suspects, baseline=baseline,
                                               n=len(rows))
        warning = VERIFY_WARNING.format(count=count)
        if count:
            print(text, flush=True)
            print(warning, flush=True)
        if log_fh is not None:
            # 先落一行带时间戳的表头，再把同一份文本逐行写进日志：日志每行都有
            # 时间戳（与 `_write_log` 的约定一致），人一眼能看出体检在哪一刻跑的。
            _write_log(log_fh, f"体检（--verify，{out_path}）：可疑格子 "
                               f"{count} 个（共 {len(rows)} 格）")
            for line in text.splitlines():
                _write_log(log_fh, line)
            if count:
                _write_log(log_fh, warning)
    except Exception as exc:            # noqa: BLE001 - 体检失败不许拖垮整批
        message = f"--verify 体检失败（{out_path}）：{exc}"
        print(f"warning：{message}", file=sys.stderr, flush=True)
        try:
            if log_fh is not None:
                _write_log(log_fh, f"warning：{message}")
        except OSError:
            pass                        # 日志也写不了就只剩 stderr，别再抛
        return 0
    return count


def _non_negative_float(value: str) -> float:
    """解析 `--verify-mad-z`：非数字 / NaN / inf / 负数都交给 argparse 报 rc 2。

    0 是合法输入（语义是「关掉 MAD 这条」），所以不能要求「必须 > 0」；
    负数没有意义（体检器一样当关掉处理），宁可当下就报错，别让手滑静默失效。
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"需要数字，收到 {value!r}") from None
    if number != number or number in (float("inf"), float("-inf")):
        raise argparse.ArgumentTypeError(f"需要有限数字，收到 {value!r}")
    if number < 0:
        raise argparse.ArgumentTypeError(f"不能为负数，收到 {value!r}")
    return number


def _on_off(value: str) -> str:
    """`--gate-backfill` 的取值归一：去首尾空白 + 转小写，未知值仍交给 choices。

    ` ON ` / `Off` 这种写法是同一个开关，不该因为大小写或手滑多打的空格落到
    默认值上（静默跑成 off 的对照是最贵的失败方式）。**不在 type 回调里自己抛
    `ArgumentTypeError`**：`choices` 已经负责「未知值 → rc 2 + 可选值列表」，
    两处各报一次只会让人看到半截文案（与 `--modes` 的 choices 校验同一条路径）。
    """
    return _text(value).lower()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.backtest_walk_forward",
        description="滚动重叠窗口：按 --segment-months/--step-months 切窗，"
                    "逐段跑回测，输出 ret 分布；给 --compare 时做逐段配对差分。",
        epilog=("示例：python -m backend.scripts.backtest_walk_forward "
                "--codes-file codes.txt --out wf.jsonl "
                "--compare baseline.jsonl"),
    )
    parser.add_argument("--codes-file", dest="codes_file", required=True,
                        metavar="PATH",
                        help="代码清单：每行一个代码，跳过空行与 # 注释（必需）")
    parser.add_argument("--start", default=DEFAULT_START, metavar="YYYY-MM-DD",
                        help=f"滚动起点（默认 {DEFAULT_START}）")
    parser.add_argument("--end", default=DEFAULT_END, metavar="YYYY-MM-DD",
                        help=f"滚动终点，末段不会超过它（默认 {DEFAULT_END}）")
    parser.add_argument("--segment-months", dest="segment_months", type=int,
                        default=DEFAULT_SEGMENT_MONTHS, metavar="N",
                        help=f"每段长度（月，默认 {DEFAULT_SEGMENT_MONTHS}）")
    parser.add_argument("--step-months", dest="step_months", type=int,
                        default=DEFAULT_STEP_MONTHS, metavar="N",
                        help=(f"起点步长（月，默认 {DEFAULT_STEP_MONTHS}）；"
                              "小于 --segment-months 即为重叠窗口"))
    parser.add_argument("--cash", type=float, default=DEFAULT_CASH, metavar="N",
                        help=f"初始资金（默认 {DEFAULT_CASH:g}）")
    parser.add_argument("--top-n", dest="top_n", type=int, default=DEFAULT_TOP_N,
                        metavar="N",
                        help=f"每日最多买入只数（默认 {DEFAULT_TOP_N}）")
    parser.add_argument("--max-stocks", dest="max_stocks", type=int,
                        default=DEFAULT_MAX_STOCKS, metavar="N",
                        help=("同时持仓上限，传给 risk_overrides.max_stocks"
                              f"（默认 {DEFAULT_MAX_STOCKS}）"))
    parser.add_argument("--modes", default=DEFAULT_MODES, choices=MODES,
                        metavar="{off,on}",
                        help="off=原口径，on=打开大盘闸门（同 A/B 脚本）")
    parser.add_argument("--selection-rank", dest="selection_rank",
                        default=DEFAULT_SELECTION_RANK, choices=SELECTION_RANKS,
                        metavar="{score,reverse,random,rel20,lowvol}",
                        help=f"选股排序口径（默认 {DEFAULT_SELECTION_RANK}）")
    parser.add_argument("--regime-position-scale", dest="regime_position_scale",
                        choices=("on", "off"), default=None,
                        help="闸门开启时仓位是否跟随档位打折（on=默认，"
                             "off=照旧拦截但系数恒 1.0）")
    parser.add_argument("--gate-backfill", dest="gate_backfill",
                        type=_on_off, choices=("on", "off"),
                        default=DEFAULT_GATE_BACKFILL, metavar="{on,off}",
                        help=("每段的闸门回补开关（引擎 config['gate_backfill']）："
                              "on 时防御档拦掉名额后，引擎沿当日评分全序补"
                              "「闸门允许 + 配额允许 + 一手买得起」的标的，并在 "
                              "metrics.gate_backfill 里报 added；每段记录末尾因此多"
                              "一个 backfilled（= added，引擎没给合法读数时不出现）"
                              "。off（默认）= 配置里完全不落这个键，记录与历史逐"
                              "字节一致"))
    parser.add_argument("--selection-seed", dest="selection_seed", type=int,
                        default=None, metavar="N",
                        help="随机排序的种子（只有 --selection-rank random 用得上）")
    parser.add_argument("--selection-prefilter-top",
                        dest="selection_prefilter_top", type=int,
                        default=None, metavar="N",
                        help=("先按综合分取前 N 名，再在 N 名内按 "
                              "--selection-rank 排序；缺省不过滤（0 也等于不过滤，"
                              "负数按参数错误处理）"))
    parser.add_argument("--score-cache", dest="score_cache",
                        choices=("on", "off"), default=None,
                        help=("跨进程复用「代码×日期→技术分」（on=读写 Mongo 的 "
                              "score_cache；默认 off）。同一份 K 线快照下重跑或换"
                              "参数时，第二格起会大幅变快"))
    parser.add_argument("--score-cache-namespace", dest="score_cache_namespace",
                        default=None, metavar="TEXT",
                        help=("评分缓存的命名空间，默认 `<bars 集合>:<权重签名>`；"
                              "换快照/换权重必须换它，否则会读到别的快照算的分"))
    parser.add_argument("--score-cache-fingerprint",
                        dest="score_cache_fingerprint", type=_on_off,
                        choices=("auto", "off"),
                        default=DEFAULT_SCORE_CACHE_FINGERPRINT,
                        metavar="{auto,off}",
                        help=("评分缓存命名空间里的「数据指纹」段（默认 auto）："
                              "auto=沿用 default_namespace() 解析出的命名空间；"
                              "off=不用指纹段，启动日志标 fingerprint=off、"
                              "stderr 打一条 WARNING（命中可能是旧数据算出的"
                              "分数）。只在 --score-cache on 时有意义，off 时"
                              "忽略且不告警；给了 --score-cache-namespace 时"
                              "命名空间完全由你决定，不再告警"))
    parser.add_argument("--weight", dest="weight_overrides",
                        action="append", default=None, metavar="NAME=VALUE",
                        help=("覆盖单个因子的评分权重，可重复；如 --weight "
                              "布林线均值回归=0 --weight RSRS择时=-0.5。未列出的"
                              "因子沿用内置权重，0=关闭该因子，负值=反向使用；"
                              "不给则完全沿用全局配置（产物与历史一致）"))
    parser.add_argument("--risk-override", dest="risk_overrides",
                        action="append", default=None, metavar="KEY=VALUE",
                        help=("附加风控覆盖，可重复；如 --risk-override "
                              "intraday_stops=true。值按字面量解析"
                              "（true/false/int/float）"))
    parser.add_argument("--rotation", dest="rotation",
                        action="append", default=None, metavar="KEY=VALUE",
                        help=("换手旋钮（顶层 config['rotation']），可重复；如 "
                              "--rotation replace_weakest_gap=0.15 "
                              "--rotation max_hold_days=120。值按字面量解析。"
                              "这些键放进 --risk-override 是静默空转（引擎只读 "
                              "config['rotation']）"))
    parser.add_argument("--out", required=True, metavar="PATH",
                        help="JSONL 输出（一行一段，逐行 flush；必需）")
    parser.add_argument("--log", default=None, metavar="PATH",
                        help="运行日志，默认与 --out 同目录同名 .log")
    parser.add_argument("--compare", default=None, metavar="PATH",
                        help="另一份 walk-forward JSONL；给了就输出逐段配对差分")
    parser.add_argument("--compare-field", dest="compare_field", default="ret",
                        choices=DIFF_FIELDS, metavar="FIELD",
                        help=("配对差分比较哪个字段（默认 ret；dd 越小越好，"
                              "trades 用来看换手）"))
    parser.add_argument("--label", default=None, metavar="TEXT",
                        help=("写进每行的配置标签，用于区分产物（默认用 "
                              "`排序口径|风控摘要`）"))
    parser.add_argument("--orders", default=None, metavar="PATH",
                        help=("逐段导出成交流水（JSONL，一行一段："
                              "`{\"label\", \"orders\": [...]}`）。成交明细不写 "
                              "--out，否则每行会膨胀几百倍；只在需要复盘"
                              "「买了什么、为什么卖」时才加这个开关"))
    parser.add_argument("--verify", action="store_true",
                        help=("跑完自检：全部段落盘后用 backend.scripts."
                              "backtest_verify 的判据读一遍 --out，可疑格打到 "
                              "stdout 并写进日志；只报告，不重跑、不改退出码"))
    parser.add_argument("--verify-mad-z", dest="verify_mad_z",
                        type=_non_negative_float,
                        default=backtest_verify.DEFAULT_MAD_Z, metavar="Z",
                        help=(f"体检的稳健 z 分数阈值（默认 "
                              f"{backtest_verify.DEFAULT_MAD_Z:g}；"
                              "给 0 关掉这条，与体检器自己的口径一致）"))
    parser.add_argument("--verify-floor", dest="verify_floor", type=float,
                        default=None, metavar="PP",
                        help=("体检的硬下限：读数低于它算可疑（默认 None = 沿用"
                              f"体检器的 {backtest_verify.DEFAULT_FLOOR:g}；"
                              "想关掉这条就给个极低值，如 -1e9）"))
    parser.add_argument("--bars-offline", dest="bars_offline", action="store_true",
                        help=("禁止联网回补 K 线（`QUANT_BARS_OFFLINE=1`）：库里没有"
                              "就判数据不足。跑历史段时应当打开 —— 联网补齐会让"
                              "同一段每次跑出不同结果，而且缺数据的格子一次要几秒"))
    parser.add_argument("--require-complete-bars", dest="require_complete_bars",
                        choices=("on", "off"),
                        default=DEFAULT_REQUIRE_COMPLETE,
                        help=("每段跑完检查 bars_missing（引擎预取没覆盖到的标的数，"
                              "0=完整）：大于 0 时给该段记录加 incomplete=true、往 "
                              "stderr 打一行 [incomplete]，整批照常跑完后退出码 3；"
                              "缺键或非数字按 0 处理。默认 on；off=不检查，记录与"
                              "退出码都与历史一致"))
    parser.add_argument("--track-costs", dest="track_costs",
                        choices=("on", "off"), default=DEFAULT_TRACK_COSTS,
                        help=("每段让引擎记交易成本（佣金 + 印花税）：on 时引擎配置落 "
                              "track_costs=true，记录末尾多 cost（元）与 cost_pct"
                              "（占初始资金 %%）两个键；引擎没返回成本读数时两个键"
                              "都不出现。off（默认）= 配置里完全不落这个键，记录与"
                              "历史逐字节一致"))
    parser.add_argument("--pool-bh", dest="pool_bh", action="store_true",
                        help=("每段多算一次「同一代码清单、同一窗口的等权买入持有」"
                              "收益（%%），复用 backtest_regime_ab.pool_buy_hold："
                              "记录多一个 bh 键（算不出来是 null）、汇总表多一列 "
                              "bh（有数的段求均值）、日志每段多一行 pool_bh=...。"
                              "基准要读 K 线，算不出来只 warning、不改退出码。"
                              "默认关闭，记录/表格/日志与历史逐字节一致"))
    return parser


def _fail(message: str) -> int:
    """致命错误：stderr 一行「错误：...」+ 退出码 2（不抛栈）。"""
    print(f"错误：{message}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse 已经打过 usage/错误：--help 是 0，缺值/类型错是 2。
        # 转成返回值，main(argv) 的契约始终是「返回 int」。
        return 0 if not exc.code else 2

    try:
        extra_risk = parse_risk_overrides(args.risk_overrides)
    except RegimeAbError as exc:
        return _fail(str(exc))
    # on/off → bool；None 表示「不落这个键」，沿用引擎默认（True）。
    regime_scale = None
    if getattr(args, "regime_position_scale", None) is not None:
        regime_scale = args.regime_position_scale == "on"
    # 闸门回补：on → 每段落 `config["gate_backfill"] = True`；off（默认）→ **完全
    # 不落键**。`None` 而不是 `False` 是刻意的：`False` 也是「显式落键」，默认
    # 产物会多一个键（引擎那边两者等价，但配置要拿去对照）。日志的 `default`
    # 只在程序化调用把 parser 默认值改成 None 时出现，与 regime_position_scale
    # 的 `default|on|off` 同一个读法。
    raw_gate = getattr(args, "gate_backfill", DEFAULT_GATE_BACKFILL)
    if raw_gate is None:
        gate_backfill_flag = None
        gate_backfill_text = "default"
    else:
        gate_backfill_on = _text(raw_gate).lower() == "on"
        gate_backfill_flag = True if gate_backfill_on else None
        gate_backfill_text = "on" if gate_backfill_on else "off"
    # 评分缓存：on/off → bool，None = 不落键（引擎默认关）。
    cache_flag = None
    if getattr(args, "score_cache", None) is not None:
        cache_flag = args.score_cache == "on"
    cache_namespace = _text(getattr(args, "score_cache_namespace", "") or "").strip() or None
    if cache_namespace:
        cache_flag = True
    # 数据指纹：只有缓存真的开着、且没显式给 namespace 时才谈得上「用不用指纹」。
    # `off` **不改 score_cache 的行为**（`default_namespace()` 自己拼命名空间，
    # 脚本这边改写它等于复制一份口径，两边迟早漂移），只做两件可观测的事：
    # stderr 一条 WARNING + 启动日志标 `fingerprint=off`。缓存没开时这个开关没有
    # 意义 —— 一律按 auto 记、不告警，默认输出因此只多出 `fingerprint=auto`。
    fingerprint_requested = (
        _text(getattr(args, "score_cache_fingerprint",
                      DEFAULT_SCORE_CACHE_FINGERPRINT)).lower()
        or DEFAULT_SCORE_CACHE_FINGERPRINT)
    fingerprint_mode = "auto"
    fingerprint_warning: str | None = None
    if cache_flag is True and fingerprint_requested == "off":
        fingerprint_mode = "off"
        if not cache_namespace:
            fingerprint_warning = SCORE_CACHE_FINGERPRINT_WARNING
    # 成本读数：on → 每段落 `config["track_costs"] = True`；off（默认）→ **完全
    # 不落键**。传 None 而不是 False 是刻意的：`False` 也是「显式落键」，会让
    # 默认产物的配置形状与历史差一个键（引擎那边两者等价，但配置是要拿去对照的）。
    track_costs_on = getattr(args, "track_costs", DEFAULT_TRACK_COSTS) == "on"
    track_costs_flag = True if track_costs_on else None
    track_costs_text = "on" if track_costs_on else "off"
    # 预筛名额：None（默认）= 键不落、日志片段为空（启动日志与历史逐字节一致）；
    # 非 None（含 0）→ 落键并在 `selection_seed=` 之后回显。负数在下面统一挡。
    prefilter_top = getattr(args, "selection_prefilter_top", None)
    prefilter_log = (f"selection_prefilter_top={prefilter_top} "
                     if prefilter_top is not None else "")
    # 单次因子权重覆盖：空 dict = 不落键（与历史产物逐字节一致）。
    try:
        weight_overrides = _parse_weight_overrides(
            getattr(args, "weight_overrides", None))
    except WalkForwardError as exc:
        return _fail(str(exc))
    # `--verify-floor` 的 None = 「不覆盖」，沿用体检器自己的硬下限（−35）；显式
    # 给值才覆盖。在这里解析一次，跑批循环里就不用再判断 None。
    verify_floor = (backtest_verify.DEFAULT_FLOOR
                    if getattr(args, "verify_floor", None) is None
                    else float(args.verify_floor))
    # 换手旋钮走顶层 config['rotation']：放进 risk_overrides 同样读不到。
    try:
        rotation_overrides = parse_risk_overrides(
            getattr(args, "rotation", None))
    except RegimeAbError as exc:
        return _fail(str(exc))
    for name in rotation_overrides:
        if name in extra_risk:
            return _fail(
                f"rotation 键 {name!r} 同时出现在 --risk-override 里；"
                "这两个来源指向不同的配置块，请只保留 --rotation 那份")

    # 顶层配置键放进 risk_overrides 是昂贵的静默空转（引擎根本不读），
    # 在跑第一段之前就挡住，别拿几十段回测换一个「读数和没加开关逐位相同」。
    for name in extra_risk:
        if name in _CONFIG_LEVEL_HINTS:
            return _fail(
                f"--risk-override 不接受顶层配置键 {name!r}（应改用 "
                f"{_CONFIG_LEVEL_HINTS[name]}）；放进 risk_overrides 引擎不会读，"
                "整批回测会静默跑成不含该开关的对照")

    problem = _validate_numbers(args)
    if problem is not None:
        return _fail(problem)
    if args.selection_seed is not None and args.selection_seed < 0:
        return _fail(f"--selection-seed 必须 ≥ 0，收到 {args.selection_seed}")
    # 预筛名额：None = 不落键；0 合法（= 显式不过滤）；负数才是参数错误。
    if prefilter_top is not None and prefilter_top < 0:
        return _fail(
            f"--selection-prefilter-top 必须 ≥ 0，收到 {prefilter_top}")

    # 离线取数：`qbot_strategies` 在取数时读环境变量，所以必须在跑第一段之前设好。
    if getattr(args, "bars_offline", False):
        os.environ["QUANT_BARS_OFFLINE"] = "1"

    warnings: list[str] = []

    def _warn_sink(message: str) -> None:
        warnings.append(message)
        print(f"warning：{message}", file=sys.stderr)

    try:
        segments = generate_segments(args.start, args.end, args.segment_months,
                                     args.step_months, on_warning=_warn_sink)
    except WalkForwardError as exc:
        return _fail(str(exc))
    if not segments:
        return _fail(
            f"在 {args.start}..{args.end} 里没有可用段"
            f"（每段至少 {MIN_SEGMENT_DAYS} 个自然日）")

    codes_path = _text(args.codes_file)
    if not codes_path:
        return _fail("--codes-file 不能为空")
    out_path = _text(args.out)
    if not out_path:
        return _fail("--out 不能为空")
    log_path = _text(args.log) or _default_log_path(out_path)
    compare_path = _text(args.compare)
    orders_path = _text(getattr(args, "orders", ""))

    if _same_path(out_path, log_path):
        return _fail(f"--out 与 --log 不能是同一个文件：{out_path}")
    if _same_path(out_path, codes_path) or _same_path(log_path, codes_path):
        return _fail(f"产物不能与 --codes-file 是同一个文件：{codes_path}")
    if compare_path:
        if _same_path(compare_path, out_path):
            return _fail(f"--compare 不能与 --out 是同一个文件：{compare_path}")
        if _same_path(compare_path, log_path):
            return _fail(f"--compare 不能与 --log 是同一个文件：{compare_path}")
    if orders_path:
        for other_name, other in (("--out", out_path), ("--log", log_path),
                                  ("--codes-file", codes_path)):
            if _same_path(orders_path, other):
                return _fail(f"--orders 不能与 {other_name} 是同一个文件：{orders_path}")
        if compare_path and _same_path(orders_path, compare_path):
            return _fail(f"--orders 不能与 --compare 是同一个文件：{orders_path}")

    try:
        codes = _load_codes(codes_path)
    except RegimeAbError as exc:
        return _fail(str(exc))
    if not codes:
        return _fail(f"--codes-file {codes_path} 里没有可用代码")

    # 对照文件必须在以 "w" 打开 --out 之前读完：否则手滑把 --compare 指到
    # --out（路径不同但指向同一文件）时，会先把自己的基线清空再报读不到。
    compare_rows: list[dict] | None = None
    if compare_path:
        try:
            compare_rows = load_rows(compare_path)
        except WalkForwardError as exc:
            return _fail(str(exc))

    config_label = _text(args.label) or default_label(
        args.selection_rank, extra_risk, max_stocks=args.max_stocks)

    try:
        _ensure_parent(out_path)
        _ensure_parent(log_path)
        out_fh = open(out_path, "w", encoding="utf-8", newline="\n")
        try:
            log_fh = open(log_path, "w", encoding="utf-8", newline="\n")
        except OSError:
            out_fh.close()
            raise
        if orders_path:
            try:
                _ensure_parent(orders_path)
                orders_fh = open(orders_path, "w", encoding="utf-8", newline="\n")
            except OSError:
                out_fh.close()
                log_fh.close()
                raise
        else:
            orders_fh = None
    except OSError as exc:
        return _fail(f"打不开输出文件（--out {out_path} / --log {log_path}）：{exc}")

    records: list[dict] = []

    # 池子基准是纯附加读数：关掉时记录/表格/日志里不出现任何相关字符（默认
    # 路径与历史逐字节一致）；打开时每段多算一次同池买入持有。
    pool_bh_on = bool(getattr(args, "pool_bh", False))

    # 完整 bars 守卫：默认 on，只有显式写 off 才关（拼错的值由 argparse 的
    # choices 挡在 rc 2，绝不会被当成 off —— 静默关掉守卫比报错危险得多）。
    require_complete = args.require_complete_bars == "on"

    def _emit(record: dict) -> None:
        # 基准行先于记录行：与 A/B 脚本「先报这段池子基准、再报这一格的读数」
        # 同序，看日志的人先有对照再看收益。`None` 照原样打出来（与 A/B 一致），
        # 一眼能看出这段基准缺数据。
        if pool_bh_on:
            _write_log(log_fh, f"[{record.get('label')}] pool_bh={record.get('bh')}")
        line = json.dumps(record, ensure_ascii=False, default=str)
        # 先落盘再 stdout：stdout 管道断了也不丢这一条；两边都立刻 flush。
        out_fh.write(line + "\n")
        out_fh.flush()
        print(line, flush=True)
        _write_log(log_fh, f"[{record.get('label')}] {line}")

    def _emit_orders(label: str, orders: list) -> None:
        """把一段的成交流水写成一行。逐行 flush：进程被杀也留得下已跑完的段。"""
        if orders_fh is None:
            return
        line = json.dumps({"label": label, "orders": orders},
                          ensure_ascii=False, default=str)
        orders_fh.write(line + "\n")
        orders_fh.flush()

    with out_fh, log_fh, (nullcontext() if orders_fh is None else orders_fh):
        try:
            # 指纹告警在「真的要开跑」之后才打：参数错 / 打不开产物时应当只看到
            # 那一条错误，不该多一条关于缓存的 warning。它落在 开始 行之后的
            # 告警块里（与 generate_segments 的告警同一处），stderr 立刻可见。
            if fingerprint_warning is not None:
                _warn_sink(fingerprint_warning)
            _write_log(
                log_fh,
                f"开始 segments={len(segments)} start={args.start} "
                f"end={args.end} segment_months={args.segment_months} "
                f"step_months={args.step_months} codes={len(codes)} "
                f"cash={args.cash:g} top_n={args.top_n} "
                f"max_stocks={args.max_stocks} mode={args.modes} "
                f"selection_rank={args.selection_rank} "
                f"selection_seed={args.selection_seed} "
                f"{prefilter_log}"
                f"regime_position_scale={args.regime_position_scale or 'default'} "
                f"gate_backfill={gate_backfill_text} "
                f"score_cache={args.score_cache or 'default'} "
                f"score_cache_namespace={cache_namespace or '-'} "
                f"fingerprint={fingerprint_mode} "
                f"track_costs={track_costs_text} "
                f"score_weights={_format_score_weights(weight_overrides)} "
                f"bars_offline={'on' if getattr(args, 'bars_offline', False) else 'off'} "
                f"label={config_label} "
                f"rotation={json.dumps(rotation_overrides, ensure_ascii=False, default=str)} "
                f"risk_extra={json.dumps(extra_risk, ensure_ascii=False, default=str)} "
                f"out={out_path} "
                f"orders={orders_path or '-'} "
                f"compare={compare_path or '-'}")
            for message in warnings:
                _write_log(log_fh, f"warning：{message}")

            records = run_segments(
                codes, segments, cash=args.cash, top_n=args.top_n,
                max_stocks=args.max_stocks, extra_risk=extra_risk,
                mode=args.modes, selection_rank=args.selection_rank,
                selection_seed=args.selection_seed,
                selection_prefilter_top=prefilter_top,
                regime_position_scale=regime_scale,
                score_cache=cache_flag,
                score_cache_namespace=cache_namespace,
                score_weights=weight_overrides,
                rotation=rotation_overrides,
                config_label=config_label, on_record=_emit,
                entries_sink=_emit_orders if orders_fh is not None else None,
                pool_bh=pool_bh_on,
                require_complete_bars=require_complete,
                track_costs=track_costs_flag,
                gate_backfill=gate_backfill_flag)

            summary = summarize(records)
            table = format_summary(summary, pool_bh=pool_bh_on)
            print(table, flush=True)
            for line in table.splitlines():
                _write_log(log_fh, line)

            if compare_rows is not None:
                field = getattr(args, "compare_field", "ret") or "ret"
                diff = paired_diff(records, compare_rows, field)
                better = "越小越好" if field == "dd" else "越大越好"
                diff_table = format_paired_diff(
                    diff,
                    title=(f"配对差分（本次 {config_label} − 基线 {compare_path}；"
                           f"字段 {field}（{better}），按窗口 label 取交集）"))
                print(diff_table, flush=True)
                for line in diff_table.splitlines():
                    _write_log(log_fh, line)

            failures = sum(1 for record in records if "error" in record)
            succeeded = len(records) - failures

            # 体检放在最后一步：所有段都已逐行 flush 进 --out，此刻文件才是完整的
            # 一批。一段都没成功时跳过 —— 全是 error 行的产物没有读数可体检，报
            # 「未发现可疑格子」只会让人误以为这批干净。`_run_verification` 自己
            # 吞掉所有异常并返回可疑格数，这里刻意不看返回值：结论不影响退出码。
            if getattr(args, "verify", False) and succeeded:
                _run_verification(out_path, log_fh,
                                  mad_z=args.verify_mad_z, floor=verify_floor)

            _write_log(
                log_fh,
                f"结束：成功 {succeeded} 失败 {failures} "
                f"segments={len(segments)}")
        except OSError as exc:
            return _fail(f"写输出文件失败（{out_path} / {log_path}）：{exc}")

    # 退出码 3 的聚合点：进程只有一个退出码，所以「哪几段缺 bars」只能看 stderr 的
    # `[incomplete]` 行与 JSONL 里的 `incomplete` 键，这里只把「有」折成 3。守卫关掉
    # 时记录里根本没有这个键，rc 因此与历史完全一致；段失败（error 行）照旧不影响
    # 退出码 —— 那是「这一段没跑成」，不是「这一段的数据被污染了」。
    if any(record.get("incomplete") for record in records):
        return RC_INCOMPLETE
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
