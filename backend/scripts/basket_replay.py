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

用法
----
    .venv\\Scripts\\python.exe -m backend.scripts.basket_replay \\
        --codes-file codes.txt --start 2023-11-01 --end 2024-10-31 \\
        --cash 5600 --json basket.json
    .venv\\Scripts\\python.exe -m backend.scripts.basket_replay --help

退出码：0 正常；2 参数 / 代码清单错误；1 行情数据缺失。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime

DEFAULT_CASH = 5600.0
DEFAULT_LOT = 100
CALENDAR_CODE = "IDX000300"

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


def _finite_or_none(value) -> float | None:
    """转成有限浮点数；非法或 NaN/inf 返回 None（格式表里显示 `-`）。"""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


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
             max_names: int | None = None) -> dict[str, int]:
    """把现金按等权预算换成整手持仓，返回 `{code: qty}`。

    规则
    ----
    1. 只保留有限且为正的价格，按代码排序，取前 `max_names` 个（`None` 表示
       不限制）；n 是参与分配的标的数。
    2. 第一轮：每只预算 `cash / n`，按 `lot_qty` 买入。
    3. 余数继续分配：先补给「一手都还没买到」的标的（避免等权预算被整手
       粒度悄悄挤掉某只），再轮到所有还买得起一手的标的；每轮仍按等权
       预算。若等分后没人买得起一手（金额够、但不够分），就给「持仓手数
       最少、价格最低、代码最小」的标的补一手，打破粒度死锁。
    4. 一轮下来没人能再买就停。

    循环上界
    --------
    第 3 步每轮至少买一手，所以总手数不超过 `cash // 最便宜一手`；理论上界
    取 `int(cash // min_lot_cost) + n + 1`，再用 `MAX_ALLOC_ROUNDS` 硬顶。

    返回的字典包含所有参与分配（价格有效且在 `max_names` 内）的代码，最终
    一手都没买到的代码值为 0。
    """
    cash_value = _positive_float(cash)
    if cash_value is None or not isinstance(prices, dict):
        return {}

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

    remaining = cash_value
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

    min_cost = min(price * lot_value for _, price in considered)
    if min_cost <= 0 or not math.isfinite(min_cost):
        return qty

    try:
        estimated = int(remaining // min_cost)
    except (OverflowError, ValueError):
        estimated = MAX_ALLOC_ROUNDS
    max_rounds = min(MAX_ALLOC_ROUNDS, estimated + len(considered) + 1)

    # 第二轮：余数再分配。每轮至少买一手，轮数有明确上界。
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


def simulate(prices_by_code: dict[str, dict[str, float]], dates: list[str],
             cash: float, lot: int = 100,
             rebalance: list[str] | None = None,
             max_names: int | None = None) -> dict:
    """按日盯市回放整手持仓。

    参数
    ----
    prices_by_code : {代码: {交易日: 收盘价}}；缺价日用最近一次已知价格填充。
    dates          : 交易日历（ISO 日期字符串）；内部会排序去重。
    cash           : 初始现金；非正或非法按 0 处理。
    lot            : 每手股数，默认 100。
    rebalance      : 后续再平衡日；首个交易日总是建仓日。
    max_names      : 每次重建时最多参与的标的数（`allocate` 的参数）。

    返回
    ----
    `{"nav": [(date, value)], "ret": %, "dd": %, "calmar": ratio|None,
      "trades": int, "cash_left": float}`

    `trades` 记委托笔数：清仓时每只持仓计 1 笔卖出，重建时每只买入计 1 笔
    买入；同一只代码在再平衡日先卖后买会各计 1 笔。
    """
    cash_value = _positive_float(cash)
    if cash_value is None:
        cash_value = 0.0
    try:
        lot_value = int(lot)
    except (TypeError, ValueError, OverflowError):
        lot_value = 0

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
                cash_left += quantity * price
                trades += 1
            holdings = {}

            # 后买：同样的现金按等权整手规则重建。
            allocation = allocate(cash_left, marks, lot_value, max_names)
            for code, quantity in allocation.items():
                if quantity <= 0:
                    continue
                price = marks.get(code)
                if price is None:
                    continue
                cost = quantity * price
                if cost > cash_left + 1e-9:
                    continue
                cash_left = max(0.0, cash_left - cost)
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
    return {
        "nav": nav,
        "ret": ret,
        "dd": dd,
        "calmar": calmar,
        "trades": trades,
        "cash_left": max(0.0, cash_left),
    }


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


def format_report(result: dict, theoretical: dict | None) -> str:
    """把回放结果排成定宽 ASCII 表；有理论值时并排列出实际值与差额。

    理论值口径来自 `pool_buy_hold_detail`（`ret` / `dd`，百分数）；它没有
    `calmar` 时由 `ret / dd` 补算。所有行宽都 ≤ 100，且只含 ASCII 字符。
    """
    result = result if isinstance(result, dict) else {}
    theory = theoretical if isinstance(theoretical, dict) else None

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
    return "\n".join(lines)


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

    rebalance = [] if args.once else rebalance_dates(
        _monthly_first_days(dates))
    result = simulate(
        prices, dates, args.cash, lot=args.lot,
        rebalance=rebalance, max_names=args.max_names,
    )
    try:
        theoretical = _theoretical(codes, args.start, args.end)
    except Exception:  # noqa: BLE001 - 理论值只是对照，任何失败都跳过
        theoretical = None

    print(format_report(result, theoretical))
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
            },
            "codes": len(prices),
            "days": len(dates),
            "theoretical": theoretical,
            "result": result,
        }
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
