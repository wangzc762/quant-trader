"""整手 + 现金约束下的等权买入持有回放（只读研究脚本）。

为什么需要它
------------
`pool_buy_hold_detail(codes, start, end)` 给出的是**理论基准**：每只等权、
允许小数股、不整手、不扣现金。真实账户只有 5,600 元，A 股按 100 股一手，
很多标的连一手都买不起。本脚本回答：同样的标的池、按月再平衡，在整手与
现金约束下 calmar 还剩多少。

口径
----
- `ret` / `dd` 都按百分数返回（`12.5` 表示 +12.5%），与
  `pool_buy_hold_detail` 的 `ret` / `dd` 一致；`calmar = ret / dd`，无量纲。
- `dd` 是净值曲线的峰谷回撤（正数）；`dd <= 0` 时 `calmar` 为 `None`。
- 某日缺价的标的按最近一次已知收盘价前向填充；从未有过价格的标的不参与。
- 再平衡日（首个交易日，加上 `rebalance` 里给出的日子）先按当日价卖出全部
  持仓，再用 `allocate` 等权重建；`trades` 记买卖委托笔数（一只一次）。
- 纯标准库核心；真实数据路径才惰性 import `backend.engine.bar_store`，
  单测不需要 pandas，也不连 Mongo。脚本只读，不写库、不联网。

成本模型（`cost_bps` / `slippage_bps`）
--------------------------------------
- `cost_bps` 是佣金，1bp = 万分之一，**买卖双边各收**，按成交金额计。
- `slippage_bps` 是成交价的不利滑点：买入价 × `(1 + bps/10000)`，卖出价 ×
  `(1 - bps/10000)`；`bps >= 10000` 时卖出价按 0 计（不让现金变负）。
- 两者都是 `simulate` 的**仅关键字**参数，默认 `0.0`；默认路径一次成本运算
  都不做（`has_costs` 分支），因此返回与加成本之前逐位一致。
- 非法值 / 负数按 0 处理（`_nonnegative_float`，0 合法）。
- 买入时先用不含成本的现金跑 `allocate`，再按整手把股数下调到「含滑点与佣金
  的全部支出 ≤ 可用现金」；一手都买不起就跳过该只，现金留在账上。所以现金
  不会被成本扣成负数；`trades` 仍只数「真的成交了的委托」（跳过的标的不计）。

仓位比例（`--invest` / `--no-exhaust`）
--------------------------------------
- `invest` 是目标投入比例，只认 `(0, 1]`；可投放上限
  `ceiling = cash * invest`。第一轮每只预算按 `ceiling / n` 算，余数再分配
  同样不许把总支出推过 `ceiling`。成本路径也尊重 `ceiling`：含滑点与佣金的
  支出同样以剩余额度为上限，不会先按全仓买再被成本顶穿。
- `exhaust=False` 时只做第一轮：余款留现金，不再补整手。`exhaust=True`
  （默认）保持旧的「把余数继续分完」。
- 默认 `invest=1.0, exhaust=True` 与加这两个参数之前**逐位一致**：
  `ceiling` 直接复用 `cash`（不做乘法），计算路径与旧算式完全相同。
- 非法 `invest`（`None` / `bool` / 非数值 / `<= 0` / NaN / `> 1`）一律回落
  1.0，不抛异常；`exhaust` 按真值处理。
- 报表在非默认时于表头上方多一行，例如 `invest 0.80 (exhaust off)`；默认
  仍然一个字节都不多。`--json` 的 `params` 也只在非默认时记这两个键。

暴露计划（`--exposure-plan`）
-----------------------------
- 可选的「按再平衡日切换目标投入比例」：计划是一串 `(YYYY-MM-DD, 比例)` 点，
  每个再平衡日取**最后一个日期 ≤ 当日**的点；计划还没开始（所有点都更晚）时
  回落 `invest`。日期只认 `YYYY-MM-DD`，比例夹到 `[0, 1]`。
- 比例 `0` 表示「这次再平衡全换现金」：先清仓（`trades` 记卖出笔数），再一股
  都不买。比例 `1` 与默认全仓同口径。
- 归一化很宽容：非数值 / `NaN` / `None` / 非法日期的点直接跳过，比例越界的
  夹住；一个合法点都没有的计划等同于没给计划（不抛异常）。
- `simulate` 的结果多出 `exposure_plan_name` / `exposure_mean` /
  `exposure_min` / `exposure_max`（没计划时全是 `None`）：均值与极值只统计
  **真的用到的再平衡日比例**（回落值也算），没有再平衡日时仍是 `None`。
- 报表在有计划时于表头上方多一行 `plan regime (mean 0.72, min 0.35, max 1.00)`；
  默认一个字节都不多。`--json` 的 `params` 也只在有计划时记 `plan` 与
  `exposure_mean`，这组字段不进 `result`（默认 JSON 因此逐字节不变）。
- 与 `--invest` 同时给出时**计划优先**：`--invest` 只在计划开始之前兜底；
  `--invest != 1.0` 时向 stderr 打一行 warning。

分段回放（`--segment-months` / `--step-months` / `--out`）
---------------------------------------------------------
- 切窗口径与 `backend.scripts.backtest_walk_forward.generate_segments` 一致：
  起点每 `--step-months` 前进一次，段尾 = 起点 + `--segment-months`；段尾超过
  `--end` 截断到 `--end`，月末夹到当月最后一天；不足 60 个自然日的窗口跳过
  并向 stderr 打一行 warning。label 形如 `2023-01-01_2023-04-01`。
- 每段只用窗口内的交易日、窗口内的月末再平衡日（`--once` 时只建仓）；价格表
  仍按整段加载，窗口之前的收盘价沿用 `simulate` 的前向填充。
- `--out` 写 JSONL：一段一行、逐行 flush，字段 `label` / `start` / `end` /
  `ret` / `dd` / `calmar` / `trades` / `cash_left` / `names`，其中 `names` 是
  该段首日参与分配的标的数（`len(allocate(...))`）。
- 不开分段时走原路径，输出与之前完全一致。

用法
----
    .venv\\Scripts\\python.exe -m backend.scripts.basket_replay \\
        --codes-file codes.txt --start 2023-11-01 --end 2024-10-31 \\
        --cash 5600 --json basket.json
    .venv\\Scripts\\python.exe -m backend.scripts.basket_replay \\
        --codes-file codes.txt --start 2023-11-01 --end 2024-10-31 \\
        --cash 5600 --invest 0.8 --no-exhaust
    .venv\\Scripts\\python.exe -m backend.scripts.basket_replay \\
        --codes-file codes.txt --start 2023-11-01 --end 2024-10-31 \\
        --cash 5600 --exposure-plan plan.json --cost-bps 3 --slippage-bps 10
    .venv\\Scripts\\python.exe -m backend.scripts.basket_replay \\
        --codes-file codes.txt --start 2023-01-01 --end 2026-11-01 \\
        --segment-months 3 --step-months 1 --cost-bps 3 --slippage-bps 10 \\
        --out segments.jsonl
    .venv\\Scripts\\python.exe -m backend.scripts.basket_replay --help

退出码：0 正常；2 参数 / 代码清单 / 暴露计划文件错误（含分段区间里一个可用
窗口都没有）；1 行情数据缺失 / 输出文件写不了。
"""
from __future__ import annotations

import argparse
import calendar
import json
import math
import random
import sys
from datetime import date, datetime

DEFAULT_CASH = 5600.0
DEFAULT_LOT = 100
CALENDAR_CODE = "IDX000300"

#: 成本参数的默认值：0 表示不计成本（默认路径因此与加成本之前逐位一致）。
DEFAULT_COST_BPS = 0.0
DEFAULT_SLIPPAGE_BPS = 0.0
#: 每笔最低佣金（元）。0 = 不设下限，保持默认输出逐字节不变；要跟回测引擎
#: （`matching.commission_min` 默认 5.0）对齐时用 `--commission-min 5`。
DEFAULT_COMMISSION_MIN = 0.0

#: 目标投入比例的默认值：1.0 = 可用现金全部纳入分配（旧行为）。
DEFAULT_INVEST = 1.0

#: 「从池子里挑哪 N 只」的默认策略：`order` = 按代码排序取前 N（旧行为）。
DEFAULT_PICK = "order"
PICK_MODES = ("order", "random")

#: 1bp = 万分之一；bps 换成乘数时用这个基数。
BPS_PER_UNIT = 10_000.0

#: 分段参数的默认值：0/0 表示关闭分段，走原来的整段回放。
DEFAULT_SEGMENT_MONTHS = 0
DEFAULT_STEP_MONTHS = 0

#: 一段至少 60 个自然日才进样本（与 `backtest_walk_forward.MIN_SEGMENT_DAYS`
#: 同口径）：再短的话窗口里可能只有两三个交易日，不是「这一段」的读数。
MIN_SEGMENT_DAYS = 60

#: 现金比较的容差，与 `allocate` / `simulate` 里既有的 `1e-9` 保持一致。
CASH_EPS = 1e-9

#: `allocate` 余数再分配轮数的硬上界。正常输入的轮数由
#: `int(cash // 最便宜一手) + n + 1` 决定，远小于这个数；它只防
#: 「价格极低 + 现金极大」时把进程拖死。
MAX_ALLOC_ROUNDS = 100_000


# ── 小工具 ────────────────────────────────────────────────────────────────


def _positive_float(value) -> float | None:
    """转成正的有限浮点数；非法、NaN、inf、非正数都返回 None。"""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _nonnegative_float(value) -> float:
    """转成非负的有限浮点数；非法、NaN、inf、负数都返回 0.0。

    `_positive_float` 的姊妹版：成本参数（bps）允许 0（= 不计成本），所以不能
    沿用「非正即非法」的判定，否则 `cost_bps=0` 会被当成无效值。
    """
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(number) or number <= 0:
        return 0.0
    return number


def _finite_or_none(value) -> float | None:
    """转成有限浮点数；非法或 NaN/inf 返回 None（格式表里显示 `-`）。"""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _invest_ratio(value) -> float:
    """目标投入比例：只认 (0, 1] 内的有限数，其余一律回落 1.0。

    `None` / `bool`（`True`/`False` 都不当数字）/ 非数值 / `<= 0` / NaN / inf /
    `> 1` 都按 1.0 处理：调用方传错时保持旧的「全仓」行为，而不是抛异常把整个
    回放打断。合法值原样返回（不做任何取整），保证 `invest=1.0` 时后续乘法可
    以被跳过。
    """
    if isinstance(value, bool):
        return 1.0
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 1.0
    if not math.isfinite(number) or number <= 0.0 or number > 1.0:
        return 1.0
    return number


def _pick_mode(value) -> str:
    """挑标的口径：只认 `order` / `random`，其余（含 `None`）一律回落 `order`。

    `order` 是加这两个参数之前的行为（按代码排序取前 N），所以传错值不会让
    旧调用变成随机池子；随机模式在 `seed` 缺失时也回落 `order`（见 `allocate`）。
    """
    text = str(value or "").strip().lower()
    return text if text in PICK_MODES else DEFAULT_PICK


def _date_key(value) -> str:
    """把交易日压成 `YYYY-MM-DD`；带时间的 datetime/Timestamp 只取前 10 位。"""
    text = str(value)
    return text[:10] if len(text) >= 10 else text


def _is_iso_date(value) -> bool:
    """是否可被 `%Y-%m-%d` 解析（参数校验用）。"""
    try:
        datetime.strptime(str(value), "%Y-%m-%d")
    except (TypeError, ValueError):
        return False
    return True


def _plan_ratio_value(value) -> float | None:
    """暴露计划里的单个目标比例：非法 / `None` / `NaN` / `bool` 返回 None。

    与 `_invest_ratio` 有两处关键区别：一是这里**允许 0**（0 = 这次再平衡全
    换现金），二是非法值返回 None 表示「这个点跳过」，而不是回落成 1.0——
    计划里写错一行不该把整段回放悄悄改成满仓。`bool` 不算数字，否则
    `True` 会被当成 1.0。
    """
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    return min(1.0, max(0.0, number))


def _plan_points(value) -> list[tuple[str, float]]:
    """把暴露计划归一到按日期升序的 `[(YYYY-MM-DD, 比例), ...]`。

    接受三种形状：`None`、`[(date, ratio), ...]`、`{"name": str, "points": [...]}`
    （`simulate` 的 `exposure_plan` 与 `--exposure-plan` 的 JSON 同源）。坏点
    （不是二元组、日期不是 `YYYY-MM-DD`、比例非数值 / NaN / None）一律跳过；
    同一天给多个点时保持原顺序，查找取「最后一个日期 ≤ 当日」的点，因此后写
    的覆盖先写的。一个合法点都没有时返回空列表，调用方按「没给计划」处理。
    """
    if value is None:
        return []
    raw = value.get("points") if isinstance(value, dict) else value
    if not isinstance(raw, (list, tuple)):
        return []
    points: list[tuple[str, float]] = []
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        day = _date_key(item[0])
        if not _is_iso_date(day):
            continue
        ratio = _plan_ratio_value(item[1])
        if ratio is None:
            continue
        points.append((day, ratio))
    # `sort` 是稳定的：同一天的多个点保持输入顺序，查找时取最后一个即可覆盖。
    points.sort(key=lambda pair: pair[0])
    return points


def _exposure_plan_name(value) -> str | None:
    """计划名：只有 `{"name": ...}` 形状才有；空串 / 非字符串统一成 None。"""
    if not isinstance(value, dict):
        return None
    name = value.get("name")
    if name is None:
        return None
    text = str(name).strip()
    return text or None


def _plan_ratio(points: list[tuple[str, float]], day,
                fallback: float = DEFAULT_INVEST) -> float:
    """该再平衡日生效的目标比例：最后一个 `日期 <= day` 的点，没有就用 `fallback`。

    `points` 必须已由 `_plan_points` 归一（按日期升序、比例已夹到 [0, 1]）；
    计划比回放开始得晚时（所有点都更晚）走 `fallback`，即旧的 `invest` 口径。
    """
    key = _date_key(day)
    chosen: float | None = None
    for when, ratio in points:
        if when > key:
            break  # 升序：后面的点只会更晚
        chosen = ratio
    return fallback if chosen is None else chosen


def _exposure_stats(ratios) -> tuple[float | None, float | None, float | None]:
    """把「实际用到的比例」收成 `(均值, 最小, 最大)`；一个都没有时全 None。

    均值按 `ret` / `dd` 的口径 round 到 8 位，报表与 JSON 因此可复现。极值也
    一起返回：报表的 `plan regime (...)` 行要打印 min / max，而 `format_report`
    只拿得到结果 dict，所以三个统计量都在 `simulate` 里算好带出来。
    """
    values: list[float] = []
    for item in ratios or ():
        number = _finite_or_none(item)
        if number is not None:
            values.append(number)
    if not values:
        return None, None, None
    mean = round(sum(values) / len(values), 8)
    return mean, round(min(values), 8), round(max(values), 8)


# ── 纯函数 ────────────────────────────────────────────────────────────────


def lot_qty(budget: float, price: float, lot: int = 100) -> int:
    """按整手取整的可买股数：`int(budget // (price * lot)) * lot`。

    预算、价格、手数任一非正，或预算/价格不是有限数，都返回 0。
    """
    budget_value = _positive_float(budget)
    price_value = _positive_float(price)
    try:
        lot_value = int(lot)
    except (TypeError, ValueError, OverflowError):
        return 0
    if budget_value is None or price_value is None or lot_value <= 0:
        return 0

    unit = price_value * lot_value
    if not math.isfinite(unit) or unit <= 0:
        return 0
    lots = budget_value // unit
    if not math.isfinite(lots):
        return 0
    return int(lots) * lot_value


def allocate(cash: float, prices: dict[str, float], lot: int = 100,
             max_names: int | None = None, *,
             invest: float = DEFAULT_INVEST,
             exhaust: bool = True,
             pick: str = DEFAULT_PICK,
             seed: int | None = None,
             pick_key: str | None = None) -> dict[str, int]:
    """把现金按等权预算换成整手持仓，返回 `{code: qty}`。

    规则
    ----
    1. 只保留有限且为正的价格，按代码排序，再由 `pick` 决定取哪 `max_names`
       个（`None` 表示不限制）；n 是参与分配的标的数。`pick="order"` 取前 N
       （旧行为），`pick="random"` 用 `seed` + `pick_key` 做确定性抽样；
       不是合法值、或 `random` 但没给 `seed` 时一律回落 `order`。
    2. 可投放上限 `ceiling = cash * invest`（`invest` 只认 (0, 1]，非法值按
       1.0 处理）。第一轮：每只预算 `ceiling / n`，按 `lot_qty` 买入。
    3. 余数继续分配（仅 `exhaust=True`）：先补给「一手都还没买到」的标的
       （避免等权预算被整手粒度悄悄挤掉某只），再轮到所有还买得起一手的
       标的；每轮仍按等权预算，且总支出不许超过 `ceiling`。若等分后没人
       买得起一手（金额够、但不够分），就给「持仓手数最少、价格最低、代码
       最小」的标的补一手，打破粒度死锁。
    4. 一轮下来没人能再买就停；`exhaust=False` 时第一轮结束就返回，余款
       留在现金里。

    默认不变
    --------
    `invest=1.0` 时 `ceiling` 直接复用 `cash`（不做乘法），`exhaust=True`
    时第一轮 / 余数再分配的算式与加这两个参数之前逐位相同。

    循环上界
    --------
    第 3 步每轮至少买一手，所以总手数不超过 `ceiling // 最便宜一手`；理论上界
    取 `int(ceiling // min_lot_cost) + n + 1`，再用 `MAX_ALLOC_ROUNDS` 硬顶。

    返回的字典包含所有参与分配（价格有效且在 `max_names` 内）的代码，最终
    一手都没买到的代码值为 0。
    """
    cash_value = _positive_float(cash)
    if cash_value is None or not isinstance(prices, dict):
        return {}

    invest_value = _invest_ratio(invest)
    exhaust_flag = bool(exhaust)
    # invest=1.0 时直接复用 cash：连一次乘法都不做，浮点逐位不变。
    ceiling = cash_value if invest_value == 1.0 else cash_value * invest_value

    considered: list[tuple[str, float]] = []
    for code, price in prices.items():
        price_value = _positive_float(price)
        if price_value is not None:
            considered.append((str(code), price_value))
    considered.sort(key=lambda item: item[0])

    if max_names is not None:
        try:
            limit = int(max_names)
        except (TypeError, ValueError, OverflowError):
            return {}
        if limit <= 0:
            return {}
        if (len(considered) > limit and _pick_mode(pick) == "random"
                and seed is not None):
            # 确定性抽样：同一个 (seed, pick_key, 候选数) 永远挑同一批代码，
            # 挑完再按代码排序，保证「等权分配」的顺序与 pick=order 一致。
            rng = random.Random(f"{seed}|{pick_key or ''}|{len(considered)}")
            chosen = rng.sample(considered, limit)
            chosen.sort(key=lambda item: item[0])
            considered = chosen
        else:
            considered = considered[:limit]
    if not considered:
        return {}

    try:
        lot_value = int(lot)
    except (TypeError, ValueError, OverflowError):
        lot_value = 0
    qty = {code: 0 for code, _ in considered}
    if lot_value <= 0:
        return qty

    remaining = ceiling
    share = remaining / len(considered)

    # 第一轮：等权预算，逐只买整手。
    for code, price in considered:
        bought = lot_qty(share, price, lot_value)
        if bought <= 0:
            continue
        cost = bought * price
        if cost > remaining + 1e-9:
            continue
        qty[code] = bought
        remaining = max(0.0, remaining - cost)

    if not exhaust_flag:
        # 不补余数：第一轮的份额就是最终结果，余款留现金。
        return qty

    min_cost = min(price * lot_value for _, price in considered)
    if min_cost <= 0 or not math.isfinite(min_cost):
        return qty

    try:
        estimated = int(remaining // min_cost)
    except (OverflowError, ValueError):
        estimated = MAX_ALLOC_ROUNDS
    max_rounds = min(MAX_ALLOC_ROUNDS, estimated + len(considered) + 1)

    # 第二轮：余数再分配（只在 ceiling 的剩余额度里花）。每轮至少买一手，
    # 轮数有明确上界。
    for _ in range(max_rounds):
        if remaining < min_cost - 1e-9:
            break

        zero_lot = [
            (code, price) for code, price in considered
            if qty[code] == 0 and price * lot_value <= remaining + 1e-9
        ]
        if zero_lot:
            pool = zero_lot
        else:
            pool = [
                (code, price) for code, price in considered
                if price * lot_value <= remaining + 1e-9
            ]
        if not pool:
            break

        round_share = remaining / len(pool)
        bought_any = False
        for code, price in pool:
            bought = lot_qty(round_share, price, lot_value)
            if bought <= 0:
                continue
            cost = bought * price
            if cost > remaining + 1e-9:
                continue
            qty[code] += bought
            remaining = max(0.0, remaining - cost)
            bought_any = True
        if bought_any:
            continue

        # 等分后谁都不够一手，但池里每只单独都买得起：补一手打破死锁。
        code, price = min(pool, key=lambda item: (qty[item[0]], item[1], item[0]))
        qty[code] += lot_value
        remaining = max(0.0, remaining - price * lot_value)

    return qty


def rebalance_dates(month_ends: list[str]) -> list[str]:
    """把给定的再平衡日原样返回（保持简单，方便调用方替换口径）。

    `simulate` 还会把首个交易日自动算作建仓日；这里的列表只负责「后续」
    的再平衡日。返回新列表，避免调用方改动内部状态。
    """
    return list(month_ends or [])


def cost_rates(cost_bps: float = 0.0,
               slippage_bps: float = 0.0) -> tuple[float, float, float]:
    """把 bps 折成乘数：返回 `(买入价乘数, 卖出价乘数, 佣金率)`。

    - 买入价乘数 = `1 + slippage_bps / 10000`（滑点让买入更贵）；
    - 卖出价乘数 = `1 - slippage_bps / 10000`，下夹到 0（`slippage_bps >=
      10000` 时卖出价按 0 计，否则回款会变成负数）；
    - 佣金率 = `cost_bps / 10000`，买卖两边都按成交金额乘这个率；上夹到
      100%（`cost_bps > 10000` 时按 10000 算），否则卖出净回款会变负。

    非法值 / 负数一律按 0 处理；默认 `0.0 / 0.0` 返回 `(1.0, 1.0, 0.0)`。
    """
    cost_rate = _nonnegative_float(cost_bps) / BPS_PER_UNIT
    slip_rate = _nonnegative_float(slippage_bps) / BPS_PER_UNIT
    buy_multiplier = 1.0 + slip_rate
    sell_multiplier = 1.0 - slip_rate
    if sell_multiplier < 0.0:
        sell_multiplier = 0.0
    if cost_rate > 1.0:
        # 佣金率上夹到 100%（10000bp）：再高卖出净回款就会变成负数，现金会被
        # 「成本」扣穿。夹住之后 `proceeds * (1 - fee_rate) >= 0` 恒成立。
        cost_rate = 1.0
    return buy_multiplier, sell_multiplier, cost_rate


def _gross_buy_cost(quantity: int, price: float, buy_multiplier: float,
                    fee_rate: float, commission_min: float = 0.0) -> float:
    """买入总支出：含滑点的成交额 + 买入边佣金（含每笔最低佣金）。"""
    gross = quantity * price * buy_multiplier
    fee = gross * fee_rate
    if commission_min > 0.0:
        fee = max(fee, commission_min)
    return gross + fee


def _net_sell_proceeds(gross: float, sell_multiplier: float,
                       fee_rate: float, commission_min: float = 0.0) -> float:
    """卖出净回款：先按不利滑点打折，再扣卖出边佣金（含每笔最低佣金）。"""
    proceeds = gross * sell_multiplier
    fee = proceeds * fee_rate
    if commission_min > 0.0:
        fee = max(fee, commission_min)
    if fee > 0:
        proceeds -= fee
    return proceeds


def _affordable_quantity(quantity: int, price: float, cash: float, lot: int,
                         buy_multiplier: float, fee_rate: float,
                         commission_min: float = 0.0) -> int:
    """把 `allocate` 给的股数按整手下调，直到含滑点 + 佣金的支出 ≤ 现金。

    只在成本非零时被调用（默认路径不需要这一层，保证逐位不变）。返回 0 表示
    连一手都买不起，调用方应跳过该只、把现金留在账上。
    """
    if quantity <= 0 or price <= 0 or lot <= 0 or cash <= 0:
        return 0
    per_lot_gross = price * lot * buy_multiplier
    per_lot_fee = per_lot_gross * fee_rate
    if commission_min > 0.0:
        # 最低佣金让「一手成本」不是线性的：小额账户上 5 元最低佣金 ≈ 45bp，
        # 不把这个下限算进去会高估可买手数、进而高估成交。
        per_lot_fee = max(per_lot_fee, commission_min)
    per_lot = per_lot_gross + per_lot_fee
    if not math.isfinite(per_lot) or per_lot <= 0:
        return 0

    try:
        lots = int(quantity) // int(lot)
    except (TypeError, ValueError, OverflowError):
        return 0
    try:
        affordable = int((cash + CASH_EPS) // per_lot)
    except (OverflowError, ValueError):
        affordable = 0
    lots = min(lots, max(0, affordable))

    # `per_lot` 与 `_gross_buy_cost` 的舍入可能差 1 ulp：逐手回退到真买得起为止。
    while lots > 0:
        if _gross_buy_cost(lots * lot, price, buy_multiplier,
                           fee_rate, commission_min) <= cash + CASH_EPS:
            break
        lots -= 1
    return lots * lot


def simulate(prices_by_code: dict[str, dict[str, float]], dates: list[str],
             cash: float, lot: int = 100,
             rebalance: list[str] | None = None,
             max_names: int | None = None, *,
             cost_bps: float = 0.0,
             slippage_bps: float = 0.0,
             commission_min: float = 0.0,
             invest: float = DEFAULT_INVEST,
             exhaust: bool = True,
             pick: str = DEFAULT_PICK,
             seed: int | None = None,
             exposure_plan=None) -> dict:
    """按日盯市回放整手持仓。

    参数
    ----
    prices_by_code : {代码: {交易日: 收盘价}}；缺价日用最近一次已知价格填充。
    dates          : 交易日历（ISO 日期字符串）；内部会排序去重。
    cash           : 初始现金；非正或非法按 0 处理。
    lot            : 每手股数，默认 100。
    rebalance      : 后续再平衡日；首个交易日总是建仓日。
    max_names      : 每次重建时最多参与的标的数（`allocate` 的参数）。
    cost_bps       : 佣金，1bp = 万分之一，买卖**双边各收**；默认 0.0。
    slippage_bps   : 成交价的不利滑点，买入 ×(1+bps/1e4)、卖出 ×(1-bps/1e4)；
                     默认 0.0。
    commission_min : 每笔最低佣金（元，双边各收），默认 0.0 = 不设下限。小额
                     账户上这是主要成本：1,120 元的票按 3bp 只要 0.34 元，但
                     券商 5 元起步 → 实际约 45bp。回测引擎的 `commission_min`
                     默认就是 5.0，篮子要跟它对齐才可比。
    invest         : 目标投入比例，透传给 `allocate`；只认 (0, 1]，非法值按
                     1.0 处理。每次重建的可投上限是「当时现金 × invest」。
    exhaust        : 是否把余数继续补整手（透传给 `allocate`）；`False` 时
                     第一轮结束就停，余款留现金。
    pick           : 挑标的口径（透传给 `allocate`）：`order` 取代码序前 N，
                     `random` 用 `seed` + 当日日期做确定性抽样。
    seed           : `pick="random"` 的随机种子；`None` 时回落 `order`。
    exposure_plan  : 可选的暴露计划（默认 `None` = 关）：`[(日期, 比例), ...]` 或
                     `{"name": str, "points": [...]}`，见下面的「暴露计划」小节。

    成本参数都是仅关键字参数，非法 / 负数按 0 处理。默认 `0.0` 时走
    `has_costs is False` 分支，逐日现金流与未加成本时**完全同一个算式**，
    所以返回逐位一致（连浮点舍入都不动）。

    成本口径
    --------
    - 卖出回款 = 持仓 × 当日价 × 卖出乘数 × (1 - 佣金率)；
    - 买入支出 = 股数 × 当日价 × 买入乘数 × (1 + 佣金率)；
    - 买入先用「不含成本的现金」跑 `allocate` 拿到候选股数，再按整手下调到
      支出 ≤ 现金（`_affordable_quantity`）；一手都买不起就跳过该只、现金留
      在账上。因此现金永远不会被成本扣成负数，`cash_left >= 0`；
    - 有 `invest` 时这一层同样以「可投上限的剩余额度」为上限：含滑点与佣金
      的支出也不会越过 `现金 × invest`；
    - `trades` 仍是**委托笔数**：清仓时每只持仓计 1 笔卖出，实际成交的每只
      买入计 1 笔；因为买不起而跳过的标的不计。

    暴露计划
    --------
    - 每个再平衡日（含首个建仓日）的目标比例取计划里**最后一个日期 ≤ 当日**的
      点；计划还没开始（所有点都更晚）时回落 `invest`；
    - 比例 0 表示「这次再平衡全换现金」：先清仓，再一股都不买。不能直接把 0
      交给 `allocate`——`_invest_ratio` 会把 0 归一回 1.0（见其 docstring）；
    - 归一化宽容：坏点跳过、比例夹到 [0, 1]；一个合法点都没有时按「没给计划」
      处理（等价于旧路径），因此计划文件写坏也不会改掉回放口径；
    - `exposure_*` 只统计**实际用到**的比例：没有再平衡日 / 没计划时都是 None。

    返回
    ----
    `{"nav": [(date, value)], "ret": %, "dd": %, "calmar": ratio|None,
      "trades": int, "cash_left": float, "invest": float, "exhaust": bool,
      "pick": str, "seed": int | None, "exposure_plan_name": str | None,
      "exposure_mean": float | None, "exposure_min": float | None,
      "exposure_max": float | None}`

    `invest` 是**实际使用**的比例（非法值已回落成 1.0），`exhaust` 是规范化
    后的布尔值。`trades` 记委托笔数：清仓时每只持仓计 1 笔卖出，重建时每只
    买入计 1 笔买入；同一只代码在再平衡日先卖后买会各计 1 笔。没有计划时
    `exposure_*` 恒为 None——默认路径只是结果多了这几个空键，算术、舍入与
    返回的其他键都在原来那一个算式里，逐位一致。
    """
    cash_value = _positive_float(cash)
    if cash_value is None:
        cash_value = 0.0
    try:
        lot_value = int(lot)
    except (TypeError, ValueError, OverflowError):
        lot_value = 0

    invest_value = _invest_ratio(invest)
    exhaust_flag = bool(exhaust)
    pick_value = _pick_mode(pick)
    if pick_value == "random" and seed is None:
        # 没有种子就没有可复现的随机，回落旧行为（按代码序取前 N）。
        pick_value = DEFAULT_PICK

    # 暴露计划：归一成升序点位。一个合法点都没有时按「没给计划」处理（连 name
    # 也丢掉），因此 plan_points 为空就严格等价于旧路径。
    plan_points = _plan_points(exposure_plan)
    plan_name = _exposure_plan_name(exposure_plan) if plan_points else None

    buy_multiplier, sell_multiplier, fee_rate = cost_rates(cost_bps,
                                                           slippage_bps)
    # 默认 0/0 时这里恒为 False：下面所有成本算式都不执行，连乘法都不多一次。
    has_costs = buy_multiplier != 1.0 or sell_multiplier != 1.0 \
        or fee_rate > 0 or commission_min > 0.0

    series: dict[str, list[tuple[str, float]]] = {}
    for code, points in (prices_by_code or {}).items():
        if not isinstance(points, dict):
            continue
        clean: list[tuple[str, float]] = []
        for day, price in points.items():
            price_value = _positive_float(price)
            if price_value is not None:
                clean.append((_date_key(day), price_value))
        if clean:
            clean.sort(key=lambda item: item[0])
            series[str(code)] = clean

    timeline = sorted({_date_key(day) for day in (dates or [])})
    rebalance_set = {_date_key(day) for day in (rebalance or [])}
    if timeline:
        rebalance_set.add(timeline[0])

    holdings: dict[str, int] = {}
    cash_left = cash_value
    trades = 0
    nav: list[tuple[str, float]] = []
    used_ratios: list[float] = []  # 计划实际生效的再平衡日比例（无计划时为空）
    cursors = {code: 0 for code in series}
    last_prices: dict[str, float | None] = {code: None for code in series}

    for day in timeline:
        # 前向填充：把该日及之前最近的收盘价推进到 last_prices。
        for code, points in series.items():
            index = cursors[code]
            last = last_prices[code]
            while index < len(points) and points[index][0] <= day:
                last = points[index][1]
                index += 1
            cursors[code] = index
            last_prices[code] = last

        marks = {
            code: price for code, price in last_prices.items()
            if price is not None
        }

        if day in rebalance_set:
            # 先卖：按当日（或前向填充后的）价格清空全部持仓。
            for code, quantity in list(holdings.items()):
                if quantity <= 0:
                    continue
                price = marks.get(code)
                if price is None:
                    continue
                proceeds = quantity * price
                if has_costs:
                    proceeds = _net_sell_proceeds(proceeds, sell_multiplier,
                                                  fee_rate, commission_min)
                cash_left += proceeds
                trades += 1
            holdings = {}

            # 后买：同样的现金按等权整手规则重建；invest<1 时只动可投额度。
            # 有计划时这一天的目标比例换成计划值（0 = 清仓后不再买入）。
            day_invest = (_plan_ratio(plan_points, day, invest_value)
                          if plan_points else invest_value)
            if plan_points:
                used_ratios.append(day_invest)
            # invest=1.0 时 budget_left 与 cash_left 同一个值（不做乘法），
            # 下面的判定与扣减因此与加 invest 之前逐位一致。
            budget_left = (cash_left if day_invest == 1.0
                           else cash_left * day_invest)
            if day_invest > 0.0:
                allocation = allocate(cash_left, marks, lot_value, max_names,
                                      invest=day_invest, exhaust=exhaust_flag,
                                      pick=pick_value, seed=seed,
                                      pick_key=day)
            else:
                # 比例 0 不能交给 `allocate`：`_invest_ratio(0.0)` 会归一回
                # 1.0，把「全换现金」变成满仓买入。
                allocation = {}
            for code, quantity in allocation.items():
                if quantity <= 0:
                    continue
                price = marks.get(code)
                if price is None:
                    continue
                if has_costs:
                    # 额度不够就按整手下调；一手都买不起则跳过该只。
                    quantity = _affordable_quantity(
                        quantity, price, budget_left, lot_value,
                        buy_multiplier, fee_rate, commission_min)
                    if quantity <= 0:
                        continue
                    cost = _gross_buy_cost(quantity, price, buy_multiplier,
                                           fee_rate, commission_min)
                else:
                    cost = quantity * price
                if cost > budget_left + 1e-9:
                    continue
                cash_left = max(0.0, cash_left - cost)
                budget_left = max(0.0, budget_left - cost)
                holdings[code] = quantity
                trades += 1

        value = cash_left + sum(
            quantity * marks[code]
            for code, quantity in holdings.items()
            if quantity > 0 and code in marks
        )
        nav.append((day, value))

    if nav:
        first_value = nav[0][1]
        last_value = nav[-1][1]
        ret = ((last_value / first_value - 1.0) * 100.0
               if first_value > 0 else 0.0)
        peak = nav[0][1]
        max_dd = 0.0
        for _, value in nav:
            peak = max(peak, value)
            if peak > 0:
                max_dd = max(max_dd, (peak - value) / peak)
        dd = max_dd * 100.0
    else:
        ret = 0.0
        dd = 0.0

    ret = round(ret, 8)
    dd = round(dd, 8)
    calmar = round(ret / dd, 8) if dd > 0 else None
    exposure_mean, exposure_min, exposure_max = _exposure_stats(used_ratios)
    return {
        "nav": nav,
        "ret": ret,
        "dd": dd,
        "calmar": calmar,
        "trades": trades,
        "cash_left": max(0.0, cash_left),
        "invest": invest_value,
        "exhaust": exhaust_flag,
        "pick": pick_value,
        "seed": seed,
        "exposure_plan_name": plan_name,
        "exposure_mean": exposure_mean,
        "exposure_min": exposure_min,
        "exposure_max": exposure_max,
    }


# ── 纯函数：分段窗口 ──────────────────────────────────────────────────────


def add_months(day: date, months: int) -> date:
    """加 N 个月并**按月末对齐**：1-31 + 1 月 → 2-28（闰年 2-29）。

    与 `backtest_walk_forward.add_months` 同一个算法：先把 (年, 月) 折成月序号
    相加，再把「日」夹到目标月最后一天。不能用 `timedelta(days=30*N)` —— 月份
    长度不等会让每段边界慢慢漂移，重叠窗口就失去同一个日历锚点。
    """
    index = day.year * 12 + (day.month - 1) + int(months)
    year, month = divmod(index, 12)
    month += 1
    if not 1 <= year <= 9999:
        raise ValueError(f"{day.isoformat()} 加 {months} 个月后超出可表示范围")
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last_day))


def _warn(message: str, sink=None) -> None:
    """warning 出口：给了回调就交给它，否则打到 stderr；绝不中断窗口生成。"""
    if sink is not None:
        sink(message)
        return
    print(f"warning: {message}", file=sys.stderr)


def generate_segments(start, end, segment_months: int = 0,
                      step_months: int = 0, *, on_warning=None) -> list[dict]:
    """生成滚动窗口序列 `[{"label", "start", "end"}, ...]`；`0/0` 表示关闭。

    口径与 `backtest_walk_forward.generate_segments` 逐条对齐：

    - 起点每 `step_months` 前进一次，段尾 = 起点 + `segment_months`；
    - 段尾超过 `end` 截断到 `end`（末段因此可以短于段长）；
    - 段长 < `MIN_SEGMENT_DAYS`（60 个自然日）的窗口跳过，并发一条 warning；
    - 起点 == `end` 的那一段长度为 0，直接不生成（连残段都不是）；
    - `label` 是 `起点_终点`，与 walk_forward 的 `--compare` 配对键同名同形。

    `segment_months` / `step_months` 任一 ≤ 0 都视为关闭，返回 `[]`。日期非法
    或月份加法溢出抛 `ValueError`（`main` 把它翻成 rc 2）。

    终止性：`step_months ≥ 1` 保证每次至少前进 28 天，循环必然结束。
    """
    try:
        segment = int(segment_months)
        step = int(step_months)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(
            "--segment-months / --step-months 只认整数，收到 "
            f"{segment_months!r} / {step_months!r}") from None
    if segment <= 0 or step <= 0:
        return []

    try:
        first = datetime.strptime(_date_key(start), "%Y-%m-%d").date()
        last = datetime.strptime(_date_key(end), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise ValueError(f"--start / --end 只认 YYYY-MM-DD，收到 "
                         f"{start!r} / {end!r}") from None
    if first > last:
        raise ValueError(
            f"--start（{first.isoformat()}）不能晚于 --end（{last.isoformat()}）")

    segments: list[dict] = []
    cursor = first
    # 严格小于：`cursor == last` 时这一段长度是 0 天，永远到不了 60 天。
    while cursor < last:
        stop = add_months(cursor, segment)
        if stop > last:
            stop = last
        days = (stop - cursor).days
        label = f"{cursor.isoformat()}_{stop.isoformat()}"
        if days < MIN_SEGMENT_DAYS:
            _warn(f"跳过 {label}：只有 {days} 个自然日"
                  f"（< {MIN_SEGMENT_DAYS}）", on_warning)
        else:
            segments.append({"label": label,
                             "start": cursor.isoformat(),
                             "end": stop.isoformat()})
        cursor = add_months(cursor, step)
    return segments


def _marks_asof(prices_by_code: dict[str, dict[str, float]],
                day: str) -> dict[str, float]:
    """取 `day` 当日或之前最近一次有效收盘价（与 `simulate` 前向填充同口径）。"""
    cutoff = _date_key(day)
    marks: dict[str, float] = {}
    for code, points in (prices_by_code or {}).items():
        if not isinstance(points, dict):
            continue
        last = None
        for when, price in points.items():
            key = _date_key(when)
            if key > cutoff:
                continue
            price_value = _positive_float(price)
            if price_value is None:
                continue
            if last is None or key >= last[0]:
                last = (key, price_value)
        if last is not None:
            marks[str(code)] = last[1]
    return marks


def segment_names(prices_by_code: dict[str, dict[str, float]], day: str,
                  cash: float, lot: int = 100,
                  max_names: int | None = None) -> int:
    """该段首日参与分配的标的数：`len(allocate(...))`（含 0 股的在册代码）。

    口径与 `simulate` 在首日重建时喂给 `allocate` 的 `marks` 一致：用前向填充
    拿到当日可用的收盘价，所以窗口开始前有价、窗口内停牌的标的也算参与。
    """
    return len(allocate(cash, _marks_asof(prices_by_code, day),
                        lot, max_names))


# ── 报表 ──────────────────────────────────────────────────────────────────


def _fmt_pct(value) -> str:
    number = _finite_or_none(value)
    return "-" if number is None else f"{number:+.2f}%"


def _fmt_ratio(value) -> str:
    number = _finite_or_none(value)
    return "-" if number is None else f"{number:+.3f}"


def _fmt_delta_pct(actual, theoretical) -> str:
    left = _finite_or_none(actual)
    right = _finite_or_none(theoretical)
    if left is None or right is None:
        return "-"
    return f"{left - right:+.2f}pp"


def _fmt_delta_ratio(actual, theoretical) -> str:
    left = _finite_or_none(actual)
    right = _finite_or_none(theoretical)
    if left is None or right is None:
        return "-"
    return f"{left - right:+.3f}"


def _fmt_int(value) -> str:
    number = _finite_or_none(value)
    return "-" if number is None else f"{int(number)}"


def _fmt_money(value) -> str:
    number = _finite_or_none(value)
    return "-" if number is None else f"{number:.2f}"


def _table_line(cells: tuple[str, ...], widths: list[int],
                left_aligned: list[bool]) -> str:
    """拼一行定宽表格；所有行长度一致。"""
    parts = []
    for cell, width, left in zip(cells, widths, left_aligned):
        parts.append(cell.ljust(width) if left else cell.rjust(width))
    return "| " + " | ".join(parts) + " |"


def _fmt_bps(value) -> str:
    """bps 的紧凑写法：`3` / `2.5` / `0`（非法或负数按 0 显示）。"""
    number = _finite_or_none(value)
    if number is None or number <= 0:
        return "0"
    return f"{number:g}"


def _cost_header(cost_bps=0.0, slippage_bps=0.0, commission_min=0.0) -> str:
    """成本模型的一行摘要，例如 `cost 3bp + slip 10bp`（只列非零项）。

    两项都 ≤ 0（默认）时返回**空串**：默认路径的报表因此逐字节不变，既有断言
    （所有行等宽）也不会被这行摘要打破。
    """
    cost_value = _finite_or_none(cost_bps)
    slip_value = _finite_or_none(slippage_bps)
    min_value = _finite_or_none(commission_min)
    has_cost = cost_value is not None and cost_value > 0
    has_slip = slip_value is not None and slip_value > 0
    has_min = min_value is not None and min_value > 0
    parts = []
    if has_cost:
        parts.append(f"cost {_fmt_bps(cost_value)}bp")
    if has_slip:
        parts.append(f"slip {_fmt_bps(slip_value)}bp")
    if has_min:
        parts.append(f"min {min_value:.2f}")
    return " + ".join(parts)


def _invest_header(invest=DEFAULT_INVEST, exhaust: bool = True) -> str:
    """仓位控制的一行摘要，例如 `invest 0.80 (exhaust off)`。

    `invest=1.0` 且 `exhaust=True`（默认）时返回**空串**：默认路径的报表
    因此逐字节不变。比例按两位小数显示（`0.8` → `0.80`），非法值先按
    `_invest_ratio` 归一到 1.0。
    """
    invest_value = _invest_ratio(invest)
    exhaust_flag = bool(exhaust)
    if invest_value == 1.0 and exhaust_flag:
        return ""
    text = f"invest {invest_value:.2f}"
    if not exhaust_flag:
        text += " (exhaust off)"
    return text


def _pick_header(pick=DEFAULT_PICK, seed: int | None = None) -> str:
    """挑标的口径摘要，例如 `pick random seed=101`。

    `pick="order"`（默认）返回**空串**，默认报表因此逐字节不变；`random`
    但没给种子时也不打这一行（`simulate` 会把它回落成 `order`）。
    """
    pick_value = _pick_mode(pick)
    if pick_value == DEFAULT_PICK or seed is None:
        return ""
    return f"pick {pick_value} seed={seed}"


def _exposure_header(exposure_mean=None, exposure_min=None,
                     exposure_max=None) -> str:
    """暴露计划的一行摘要，例如 `plan regime (mean 0.72, min 0.35, max 1.00)`。

    `exposure_mean` 为 None（没计划 / 没有再平衡日）时返回**空串**：默认报表
    因此逐字节不变。min / max 缺失时只列算得出来的项，不会打出 `-`；均值按
    两位小数，与 `invest` 摘要同一口径。
    """
    mean = _finite_or_none(exposure_mean)
    if mean is None:
        return ""
    parts = [f"mean {mean:.2f}"]
    low = _finite_or_none(exposure_min)
    if low is not None:
        parts.append(f"min {low:.2f}")
    high = _finite_or_none(exposure_max)
    if high is not None:
        parts.append(f"max {high:.2f}")
    return "plan regime (" + ", ".join(parts) + ")"


def _prepend_header(table: str, header: str) -> str:
    """把摘要行放到表格上方；比表格窄时右补空格，保持「所有行等宽」。

    允许 `header` 含多行（成本摘要 + 仓位摘要）：逐行补齐到表格宽度，
    单行时的结果与旧版完全一致。
    """
    if not header:
        return table
    width = max(len(line) for line in table.splitlines())
    lines = [line.ljust(width) if len(line) < width else line
             for line in header.splitlines()]
    return "\n".join(lines) + "\n" + table


def format_report(result: dict, theoretical: dict | None, *,
                  cost_bps: float = 0.0,
                  slippage_bps: float = 0.0,
                  commission_min: float = 0.0,
                  invest: float | None = None,
                  exhaust: bool | None = None,
                  pick: str | None = None,
                  seed: int | None = None,
                  exposure_mean: float | None = None,
                  exposure_min: float | None = None,
                  exposure_max: float | None = None) -> str:
    """把回放结果排成定宽 ASCII 表；有理论值时并排列出实际值与差额。

    理论值口径来自 `pool_buy_hold_detail`（`ret` / `dd`，百分数）；它没有
    `calmar` 时由 `ret / dd` 补算。所有行宽都 ≤ 100，且只含 ASCII 字符。

    成本参数只影响**表头上方那一行**（`cost 3bp + slip 10bp`）；`invest` /
    `exhaust` 同理（`invest 0.80 (exhaust off)`）。全默认时不加任何摘要行，
    返回与加这些参数之前逐字节相同的表格。`invest` / `exhaust` 传 None 时
    回落到 `result` 里的同名字段（`simulate` 会写回实际使用的值）。
    `exposure_mean` / `exposure_min` / `exposure_max` 也一样：None 时回落到
    `result` 里的 `exposure_*`，只有计划真的生效时才会多出
    `plan regime (mean ..., min ..., max ...)` 这一行。
    """
    result = result if isinstance(result, dict) else {}
    theory = theoretical if isinstance(theoretical, dict) else None

    if invest is None:
        invest = result.get("invest", DEFAULT_INVEST)
    if exhaust is None:
        exhaust = result.get("exhaust", True)
    if pick is None:
        pick = result.get("pick", DEFAULT_PICK)
    if seed is None:
        seed = result.get("seed")
    if exposure_mean is None:
        exposure_mean = result.get("exposure_mean")
    if exposure_min is None:
        exposure_min = result.get("exposure_min")
    if exposure_max is None:
        exposure_max = result.get("exposure_max")

    actual_ret = _finite_or_none(result.get("ret"))
    actual_dd = _finite_or_none(result.get("dd"))
    actual_calmar = _finite_or_none(result.get("calmar"))

    theory_ret = theory_dd = theory_calmar = None
    if theory is not None:
        theory_ret = _finite_or_none(theory.get("ret"))
        theory_dd = _finite_or_none(theory.get("dd"))
        theory_calmar = _finite_or_none(theory.get("calmar"))
        if (theory_calmar is None and theory_ret is not None
                and theory_dd is not None and theory_dd > 0):
            theory_calmar = theory_ret / theory_dd

    rows = [
        ("ret", _fmt_pct(actual_ret), _fmt_pct(theory_ret),
         _fmt_delta_pct(actual_ret, theory_ret)),
        ("dd", _fmt_pct(actual_dd), _fmt_pct(theory_dd),
         _fmt_delta_pct(actual_dd, theory_dd)),
        ("calmar", _fmt_ratio(actual_calmar), _fmt_ratio(theory_calmar),
         _fmt_delta_ratio(actual_calmar, theory_calmar)),
        ("trades", _fmt_int(result.get("trades")), "-", "-"),
        ("cash_left", _fmt_money(result.get("cash_left")), "-", "-"),
    ]

    has_theory = bool(theory)
    headers = ("metric", "actual", "theory", "delta") if has_theory \
        else ("metric", "actual")
    body = [row if has_theory else (row[0], row[1]) for row in rows]

    widths = [
        max(10, len(headers[index]), *(len(row[index]) for row in body))
        for index in range(len(headers))
    ]
    left_aligned = [True] + [False] * (len(headers) - 1)

    border = "+" + "+".join("-" * (width + 2) for width in widths) + "+"
    lines = [border,
             _table_line(headers, widths, [True] * len(headers)),
             border]
    for row in body:
        lines.append(_table_line(row, widths, left_aligned))
    lines.append(border)
    table = "\n".join(lines)
    header = "\n".join(part for part in (
        _exposure_header(exposure_mean, exposure_min, exposure_max),
        _cost_header(cost_bps, slippage_bps, commission_min),
        _invest_header(invest, exhaust),
        _pick_header(pick, seed),
    ) if part)
    return _prepend_header(table, header)


#: 分段报表的列；`names` 是该段参与分配的标的数（见 `segment_names`）。
SEGMENT_HEADERS = ("label", "ret", "dd", "calmar", "trades", "cash_left",
                   "names")


def segment_record(segment: dict, result: dict, names: int) -> dict:
    """拼一行 JSONL 记录（字段顺序即写盘顺序，与文档一致）。"""
    return {
        "label": segment.get("label"),
        "start": segment.get("start"),
        "end": segment.get("end"),
        "ret": _finite_or_none(result.get("ret")),
        "dd": _finite_or_none(result.get("dd")),
        "calmar": _finite_or_none(result.get("calmar")),
        "trades": _fmt_trades(result.get("trades")),
        "cash_left": _finite_or_none(result.get("cash_left")),
        "names": int(names),
    }


def _fmt_trades(value) -> int:
    """把 `trades` 收成整数（非法按 0），JSONL 里要的是 int 不是 float。"""
    number = _finite_or_none(value)
    return 0 if number is None else int(number)


def format_segments(records: list[dict], *, cost_bps: float = 0.0,
                    slippage_bps: float = 0.0,
                    commission_min: float = 0.0,
                    invest: float | None = None,
                    exhaust: bool | None = None,
                    pick: str | None = None,
                    seed: int | None = None,
                    exposure_mean: float | None = None,
                    exposure_min: float | None = None,
                    exposure_max: float | None = None) -> str:
    """把分段结果排成定宽 ASCII 表；成本 / 仓位非默认时表头上方多摘要行。

    `invest` / `exhaust` 传 None 时按默认（1.0 / True）处理：分段记录里不带
    仓位字段，摘要由调用方（`_run_segmented`）显式传进来。暴露计划同理：
    `exposure_*` 全 None 时不加行，有计划时多一行 `plan regime (...)`。
    """
    rows: list[tuple[str, ...]] = []
    for record in records or ():
        if not isinstance(record, dict):
            continue
        rows.append((
            str(record.get("label") or "-"),
            _fmt_pct(record.get("ret")),
            _fmt_pct(record.get("dd")),
            _fmt_ratio(record.get("calmar")),
            _fmt_int(record.get("trades")),
            _fmt_money(record.get("cash_left")),
            _fmt_int(record.get("names")),
        ))

    widths = [
        max([len(SEGMENT_HEADERS[index])]
            + [len(row[index]) for row in rows])
        for index in range(len(SEGMENT_HEADERS))
    ]
    left_aligned = [True] + [False] * (len(SEGMENT_HEADERS) - 1)

    border = "+" + "+".join("-" * (width + 2) for width in widths) + "+"
    lines = [border,
             _table_line(SEGMENT_HEADERS, widths, [True] * len(SEGMENT_HEADERS)),
             border]
    for row in rows:
        lines.append(_table_line(row, widths, left_aligned))
    lines.append(border)
    table = "\n".join(lines)
    header = "\n".join(part for part in (
        _exposure_header(exposure_mean, exposure_min, exposure_max),
        _cost_header(cost_bps, slippage_bps, commission_min),
        _invest_header(DEFAULT_INVEST if invest is None else invest,
                       True if exhaust is None else exhaust),
        _pick_header(DEFAULT_PICK if pick is None else pick, seed),
    ) if part)
    return _prepend_header(table, header)


# ── 真实数据接入（惰性 import，单测打桩） ─────────────────────────────────


def _read_codes(path: str) -> list[str]:
    """读代码清单：一行一个，忽略空行/`#` 注释，支持 `code,...` 的 CSV 行。"""
    codes: list[str] = []
    seen: set[str] = set()
    with open(path, "r", encoding="utf-8-sig") as handle:
        for line in handle:
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            if "#" in text:
                text = text.split("#", 1)[0].strip()
            if not text:
                continue
            if "," in text:
                text = text.split(",", 1)[0].strip()
            if not text or text in seen:
                continue
            seen.add(text)
            codes.append(text)
    return codes


def _load_exposure_plan(path) -> dict:
    """读 `--exposure-plan` 的 JSON：`{"name": str, "points": [[date, ratio], ...]}`。

    返回 `{"name": str | None, "points": [...]}`，点位已由 `_plan_points` 归一
    （升序、坏点已跳过、比例已夹到 [0, 1]）。文件读不了 / JSON 坏了 / 一个合法
    点位都没有都抛 `ValueError`（中文消息），由 `_validate_args` 翻成
    `parser.error` -> rc 2：坏计划宁可当场报错，也不要静默跑成满仓。
    """
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            payload = json.load(handle)
    except OSError as exc:
        raise ValueError(f"读不了 --exposure-plan 文件 {path}：{exc}") from None
    except ValueError as exc:
        # json.JSONDecodeError / UnicodeDecodeError 都是 ValueError 的子类。
        raise ValueError(
            f"--exposure-plan 不是合法 JSON（{path}）：{exc}") from None

    if not isinstance(payload, (dict, list)):
        raise ValueError(
            "--exposure-plan 需要 {\"name\": ..., \"points\": [...]} 或点位数组"
            f"（{path}）")
    points = _plan_points(payload)
    if not points:
        raise ValueError(
            f"--exposure-plan 里没有一个可用点位（{path}）：points 需要 "
            "[[\"YYYY-MM-DD\", 0~1 的比例], ...]")
    return {"name": _exposure_plan_name(payload), "points": points}


def _rows_from_bars(bars) -> list:
    """把 DataFrame / 记录列表统一成可迭代的行；没有数据返回空列表。"""
    if bars is None:
        return []
    if isinstance(bars, dict):
        return [bars]
    if hasattr(bars, "to_dict"):
        try:
            return bars.to_dict("records")
        except (TypeError, ValueError):
            return []
    try:
        return list(bars)
    except TypeError:
        return []


def _prices_from_rows(rows: list) -> dict[str, float]:
    """从行里取 `date` / `close`；缺列或非法价格跳过。"""
    prices: dict[str, float] = {}
    for row in rows:
        try:
            if isinstance(row, dict):
                day = row.get("date")
                close = row.get("close")
            else:
                day = row["date"]
                close = row["close"]
        except (KeyError, TypeError, IndexError):
            continue
        price = _positive_float(close)
        if day is None or price is None:
            continue
        prices[_date_key(day)] = price
    return prices


def _load_prices(codes: list[str], start: str,
                 end: str) -> dict[str, dict[str, float]]:
    """按代码读 `load_bars` 的 `date`/`close`，构造 `prices_by_code`。"""
    from backend.engine import bar_store

    result: dict[str, dict[str, float]] = {}
    for code in codes:
        try:
            bars = bar_store.load_bars(code, start, end)
        except Exception:  # noqa: BLE001 - 单只失败不该毁掉整个回放
            continue
        prices = _prices_from_rows(_rows_from_bars(bars))
        if prices:
            result[str(code)] = prices
    return result


def _load_calendar(start: str, end: str) -> list[str]:
    """用 `IDX000300` 的 K 线日期做交易日历；拿不到返回空列表。"""
    try:
        from backend.engine import bar_store
        bars = bar_store.load_bars(CALENDAR_CODE, start, end)
    except Exception:  # noqa: BLE001 - 日历缺失时由 main 回退到价格日期并集
        return []

    days: set[str] = set()
    for row in _rows_from_bars(bars):
        try:
            day = row.get("date") if isinstance(row, dict) else row["date"]
        except (KeyError, TypeError, IndexError):
            continue
        if day is None:
            continue
        key = _date_key(day)
        if len(key) >= 8:
            days.add(key)
    return sorted(days)


def _theoretical(codes: list[str], start: str,
                 end: str) -> dict | None:
    """可选的等权理论基准；导入或取数失败都返回 None，不报错。"""
    try:
        from backend.scripts.backtest_regime_ab import pool_buy_hold_detail
        detail = pool_buy_hold_detail(codes, start, end)
    except Exception:  # noqa: BLE001 - 理论值只是对照，拿不到就跳过
        return None
    if not isinstance(detail, dict):
        return None

    ret = _finite_or_none(detail.get("ret"))
    dd = _finite_or_none(detail.get("dd"))
    calmar = _finite_or_none(detail.get("calmar"))
    if ret is None and dd is None and calmar is None:
        return None
    payload: dict[str, float] = {}
    if ret is not None:
        payload["ret"] = ret
    if dd is not None:
        payload["dd"] = dd
    if calmar is not None:
        payload["calmar"] = calmar
    return payload


def _monthly_first_days(dates: list[str]) -> list[str]:
    """每月第一个交易日（首月只建仓，不返回）；等价于月末信号次日开盘。"""
    result: list[str] = []
    seen: set[str] = set()
    for day in sorted({_date_key(value) for value in dates}):
        month = day[:7]
        if month in seen:
            continue
        seen.add(month)
        result.append(day)
    return result[1:]


# ── CLI ───────────────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    """构造命令行参数解析器（单独暴露给单测）。"""
    parser = argparse.ArgumentParser(
        prog="basket_replay",
        description="整手 + 现金约束下的等权买入持有回放（只读）。",
    )
    parser.add_argument("--codes-file", required=True,
                        help="代码清单，一行一个（支持 # 注释）")
    parser.add_argument("--start", required=True, help="起始日 YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="结束日 YYYY-MM-DD")
    parser.add_argument("--cash", type=float, default=DEFAULT_CASH,
                        help=f"初始现金，默认 {DEFAULT_CASH:.0f}")
    parser.add_argument("--lot", type=int, default=DEFAULT_LOT,
                        help=f"每手股数，默认 {DEFAULT_LOT}")
    parser.add_argument("--max-names", type=int, default=None,
                        help="每次重建最多参与的标的数（默认不限制）")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--monthly", action="store_true",
                       help="按月再平衡（默认）")
    group.add_argument("--once", action="store_true",
                       help="只在首日建仓，之后不再平衡")
    parser.add_argument("--json", dest="json_path", default=None,
                        help="把参数、理论值和回放结果写到该 JSON 文件")
    parser.add_argument("--cost-bps", dest="cost_bps", type=float,
                        default=DEFAULT_COST_BPS,
                        help="佣金 bps，1bp = 万分之一，买卖双边各收，默认 0")
    parser.add_argument("--commission-min", dest="commission_min", type=float,
                        default=DEFAULT_COMMISSION_MIN,
                        help="每笔最低佣金（元，双边各收）；默认 0 = 不设下限。"
                             "与回测引擎 commission_min 对齐后两边才可比")
    parser.add_argument("--slippage-bps", dest="slippage_bps", type=float,
                        default=DEFAULT_SLIPPAGE_BPS,
                        help="成交价不利滑点 bps（买入价上浮、卖出价下调），"
                             "默认 0")
    parser.add_argument("--invest", dest="invest", type=float,
                        default=DEFAULT_INVEST,
                        help="目标投入比例，取值 (0, 1]，默认 1.0（全仓）")
    parser.add_argument("--no-exhaust", dest="exhaust", action="store_false",
                        default=True,
                        help="余数不再补整手，留着当现金（默认会把余数补完）")
    parser.add_argument("--exposure-plan", dest="exposure_plan", default=None,
                        help="暴露计划 JSON：{\"name\": str, \"points\": "
                             "[[\"YYYY-MM-DD\", 0.72], ...]}；每个再平衡日取"
                             "最后一个日期 ≤ 当日的比例，0 = 全换现金")
    parser.add_argument("--pick", dest="pick", choices=PICK_MODES,
                        default=DEFAULT_PICK,
                        help="从池子里挑哪 N 只：order=按代码序取前 N（默认），"
                             "random=按 --seed 做确定性抽样")
    parser.add_argument("--seed", dest="seed", type=int, default=None,
                        help="--pick random 的随机种子（必填，保证可复现）")
    parser.add_argument("--segment-months", dest="segment_months", type=int,
                        default=DEFAULT_SEGMENT_MONTHS,
                        help="分段回放：每段长度（月）。0 表示关闭分段")
    parser.add_argument("--step-months", dest="step_months", type=int,
                        default=DEFAULT_STEP_MONTHS,
                        help="分段回放：相邻段起点步进（月），小于段长即为"
                             "重叠窗口。0 表示关闭分段")
    parser.add_argument("--out", dest="out_path", default=None,
                        help="分段模式下把每段一行写进该 JSONL 文件")
    return parser


def _validate_args(parser: argparse.ArgumentParser,
                   args: argparse.Namespace) -> None:
    """参数语义校验；失败走 `parser.error`（rc 2）。"""
    if not _is_iso_date(args.start) or not _is_iso_date(args.end):
        parser.error("--start / --end 必须是 YYYY-MM-DD")
    if args.start > args.end:
        parser.error("--start 不能晚于 --end")
    if not math.isfinite(args.cash) or args.cash <= 0:
        parser.error("--cash 必须为正数")
    if args.lot <= 0:
        parser.error("--lot 必须为正整数")
    if args.max_names is not None and args.max_names <= 0:
        parser.error("--max-names 必须为正整数")
    for flag, value in (("--cost-bps", args.cost_bps),
                        ("--commission-min", args.commission_min),
                        ("--slippage-bps", args.slippage_bps)):
        if not math.isfinite(value) or value < 0:
            parser.error(f"{flag} 必须是非负数（0 = 不计成本）")
    if not math.isfinite(args.invest) or not 0 < args.invest <= 1:
        parser.error("--invest 必须是 (0, 1] 内的有限数")
    if args.exposure_plan:
        try:
            args.exposure_plan_data = _load_exposure_plan(args.exposure_plan)
        except ValueError as exc:
            parser.error(str(exc))
        if args.invest != DEFAULT_INVEST:
            # 计划优先：--invest 只在计划开始之前兜底。两者允许共存，但非默认
            # 的 --invest 多半不是本意，因此在 stderr 明确提示一次。
            print(f"warning: --exposure-plan 与 --invest {args.invest:g} "
                  "同时给出；计划优先，--invest 只作兜底", file=sys.stderr)
    if _pick_mode(args.pick) == "random" and args.seed is None:
        parser.error("--pick random 必须同时给 --seed（否则结果不可复现）")
    if args.segment_months < 0 or args.step_months < 0:
        parser.error("--segment-months / --step-months 不能为负")
    if (args.segment_months > 0) != (args.step_months > 0):
        parser.error("--segment-months 与 --step-months 必须同时为正"
                     "（0/0 = 关闭分段）")
    if args.out_path is not None and args.segment_months <= 0:
        parser.error("--out 只在 --segment-months/--step-months 开启时有效")
    if args.json_path and args.segment_months > 0:
        parser.error("分段模式下不支持 --json（每段一行请用 --out）")


def _run_segmented(args: argparse.Namespace, prices: dict[str, dict[str, float]],
                   dates: list[str]) -> int:
    """分段回放主路径：切窗 → 逐段 `simulate` → 可选 JSONL；返回退出码。

    每段只用窗口内的交易日和窗口内的再平衡日（首个交易日 + 每月的第一个交易
    日，`--once` 时只建仓）；价格表仍是整段加载的，窗口之前的收盘价由
    `simulate` 的前向填充沿用。`--max-names` 与成本参数照原样传下去。
    """
    try:
        segments = generate_segments(args.start, args.end,
                                     args.segment_months, args.step_months)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not segments:
        print("error: no usable segment in window（每段至少 "
              f"{MIN_SEGMENT_DAYS} 个自然日）", file=sys.stderr)
        return 2

    # 先把「窗口 → 窗口内交易日」算完：既能在建文件之前就判定有没有可用段，
    # 也能让空窗口的 warning 在写盘之前全部落 stderr。
    plan = getattr(args, "exposure_plan_data", None)
    plan_points = _plan_points(plan)
    plan_ratios: list[float] = []  # 表头摘要用：各段再平衡日实际生效的比例
    planned: list[tuple[dict, list[str]]] = []
    for segment in segments:
        window = [day for day in dates
                  if segment["start"] <= day <= segment["end"]]
        if not window:
            print(f"warning: {segment['label']} has no trading days; "
                  "skipped", file=sys.stderr)
            continue
        planned.append((segment, window))
    if not planned:
        print("error: none of the segments has trading days", file=sys.stderr)
        return 2

    handle = None
    if args.out_path:
        try:
            handle = open(args.out_path, "w", encoding="utf-8")
        except OSError as exc:
            print(f"error: cannot write out: {exc}", file=sys.stderr)
            return 1

    records: list[dict] = []
    try:
        for segment, window in planned:
            if args.once:
                rebalance: list[str] = []
            else:
                rebalance = rebalance_dates(_monthly_first_days(window))
                if window[0] not in rebalance:
                    rebalance.insert(0, window[0])
            if plan_points:
                # 与 `simulate` 同口径：窗口首日也是再平衡日（--once 时只有它）。
                plan_ratios.extend(
                    _plan_ratio(plan_points, day, _invest_ratio(args.invest))
                    for day in sorted({window[0], *rebalance}))
            result = simulate(
                prices, window, args.cash, lot=args.lot,
                rebalance=rebalance, max_names=args.max_names,
                cost_bps=args.cost_bps, slippage_bps=args.slippage_bps,
                commission_min=args.commission_min,
                invest=args.invest, exhaust=args.exhaust,
                pick=args.pick, seed=args.seed,
                exposure_plan=plan,
            )
            names = segment_names(prices, window[0], args.cash, args.lot,
                                  args.max_names)
            record = segment_record(segment, result, names)
            records.append(record)
            if handle is not None:
                handle.write(json.dumps(record, ensure_ascii=False,
                                        allow_nan=False))
                handle.write("\n")
                handle.flush()  # 逐行 flush：跑到一半被打断也能拿到完整前缀
    finally:
        if handle is not None:
            handle.close()

    exposure_mean, exposure_min, exposure_max = _exposure_stats(plan_ratios)
    print(format_segments(records, cost_bps=args.cost_bps,
                          slippage_bps=args.slippage_bps,
                          commission_min=args.commission_min,
                          invest=args.invest, exhaust=args.exhaust,
                          pick=args.pick, seed=args.seed,
                          exposure_mean=exposure_mean,
                          exposure_min=exposure_min,
                          exposure_max=exposure_max))
    print(f"segments: {len(records)}")
    if args.out_path:
        print(f"out: {args.out_path}")
    return 0


def main(argv=None) -> int:
    """CLI 入口：0 正常，2 参数错误，1 行情数据缺失。"""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        _validate_args(parser, args)
    except SystemExit as exc:  # --help / parser.error 都从这里返回
        return exc.code if isinstance(exc.code, int) else 0

    try:
        codes = _read_codes(args.codes_file)
    except (OSError, UnicodeError) as exc:
        print(f"error: cannot read codes file: {exc}", file=sys.stderr)
        return 2
    if not codes:
        print("error: codes file is empty", file=sys.stderr)
        return 2

    try:
        prices = _load_prices(codes, args.start, args.end)
    except Exception as exc:  # noqa: BLE001 - 数据层任何失败都归为「缺数据」
        print(f"error: loading bars failed: {exc}", file=sys.stderr)
        return 1
    if not prices:
        print("error: no usable close prices in window", file=sys.stderr)
        return 1

    try:
        calendar = _load_calendar(args.start, args.end)
    except Exception:  # noqa: BLE001 - 日历失败时回退到价格日期并集
        calendar = []
    dates = [day for day in calendar if args.start <= day <= args.end]
    if not dates:
        dates = sorted({
            day
            for series in prices.values()
            for day in series
            if args.start <= day <= args.end
        })
        if dates:
            print("warning: IDX000300 calendar unavailable; "
                  "using price-date union", file=sys.stderr)
    if not dates:
        print("error: no trading days in window", file=sys.stderr)
        return 1

    plan = getattr(args, "exposure_plan_data", None)
    # 分段模式走独立路径；默认（0/0）不进这个分支，下面的整段回放逐字节不变。
    if args.segment_months > 0 or args.step_months > 0:
        return _run_segmented(args, prices, dates)

    rebalance = [] if args.once else rebalance_dates(
        _monthly_first_days(dates))
    result = simulate(
        prices, dates, args.cash, lot=args.lot,
        rebalance=rebalance, max_names=args.max_names,
        cost_bps=args.cost_bps, slippage_bps=args.slippage_bps,
        invest=args.invest, exhaust=args.exhaust,
        pick=args.pick, seed=args.seed,
        exposure_plan=plan,
    )
    try:
        theoretical = _theoretical(codes, args.start, args.end)
    except Exception:  # noqa: BLE001 - 理论值只是对照，任何失败都跳过
        theoretical = None

    print(format_report(result, theoretical,
                        cost_bps=args.cost_bps,
                        slippage_bps=args.slippage_bps,
                        commission_min=args.commission_min))
    print(f"codes: {len(prices)}")
    print(f"trading days: {len(dates)}")
    print(f"trades: {result['trades']}")
    print(f"cash left: {result['cash_left']:.2f}")

    if args.json_path:
        payload = {
            "params": {
                "codes_file": args.codes_file,
                "start": args.start,
                "end": args.end,
                "cash": args.cash,
                "lot": args.lot,
                "max_names": args.max_names,
                "monthly": not args.once,
                "cost_bps": args.cost_bps,
                "slippage_bps": args.slippage_bps,
                "commission_min": args.commission_min,
            },
            "codes": len(prices),
            "days": len(dates),
            "theoretical": theoretical,
            # 逐字节兼容：仓位 / 挑标的 / 暴露计划字段只出现在非默认的 params
            # 里；result 里的同名字段是给调用方读的，不写进 JSON（默认输出不变）。
            "result": {
                key: value for key, value in result.items()
                if key not in ("invest", "exhaust", "pick", "seed",
                               "exposure_plan_name", "exposure_mean",
                               "exposure_min", "exposure_max")
            },
        }
        if result["invest"] != DEFAULT_INVEST or not result["exhaust"]:
            payload["params"]["invest"] = result["invest"]
            payload["params"]["exhaust"] = result["exhaust"]
        if result.get("pick") not in (None, DEFAULT_PICK):
            payload["params"]["pick"] = result["pick"]
            payload["params"]["seed"] = result.get("seed")
        if plan is not None:
            # 有计划才写这两个键：默认 JSON 因此逐字节不变。
            payload["params"]["plan"] = result.get("exposure_plan_name")
            payload["params"]["exposure_mean"] = result.get("exposure_mean")
        try:
            with open(args.json_path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False,
                          indent=2, allow_nan=False)
                handle.write("\n")
        except (OSError, ValueError) as exc:
            print(f"error: cannot write json: {exc}", file=sys.stderr)
            return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
