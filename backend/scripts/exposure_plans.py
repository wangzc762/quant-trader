"""目标仓位计划：按天给出 basket-replay 该拿的总仓位。

为什么需要它
------------
basket-replay 只吃一条固定的仓位曲线，想比较「满仓」「防御」「按波动率缩放」几种
玩法就得改回测代码。这里把常见的减仓规则抽成纯函数，统一产出
``[(YYYY-MM-DD, 目标仓位), ...]``，生成一次 JSON，回测按天查表即可。

口径
----
- 标的取沪深300（代码 ``000300``，K 线库里的 key 是 ``IDX000300``），只读收盘价。
- 计划点跟指数 K 线一一对应：``[start, end]`` 里的每根指数 bar 出一天。不自己推
  交易日历——指数当天没有 bar（停牌或数据缺口）本来就不该产生调仓信号。
- 比例是「目标总仓位」，取值 [0, 1]；0.65 即六成五。
- 规则只用当天收盘及以前的数据，避免未来函数。

用法
----
    .venv\\Scripts\\python.exe -m backend.scripts.exposure_plans --mode regime \\
        --start 2024-01-01 --end 2024-12-31 --out output\\plans\\regime.json

退出码
------
0 成功；1 取数或写文件失败；2 参数不合法。
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import statistics
import sys
from bisect import bisect_right
from datetime import date, datetime

INDEX_CODE = "000300"
INDEX_KEY = "IDX000300"
MODES = ("constant", "regime", "drawdown", "vol", "ma")
DEFAULT_RATIOS = {"进攻": 1.00, "中性": 0.65, "防御": 0.35, "未知": 0.65}

UNKNOWN_REGIME = "未知"
DEFAULT_RATIO = 0.65
DRAWDOWN_WINDOW = 250
VOL_TARGET = 0.15
VOL_WINDOW = 20
MA_FAST = 20
MA_SLOW = 60
TRADING_DAYS = 252

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------- 基础工具


def _iso_day(value) -> str | None:
    """把各种日期写法压成 YYYY-MM-DD；认不出来返回 None。

    只认 ISO 形式（含 pandas 的 Timestamp / datetime.date），``2024/01/02``
    这类脏数据直接丢掉——混进计划的日期回测侧对不上。
    """
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return None


def _finite_float(value) -> float | None:
    """转成有限 float；bool / None / 文本 / NaN / inf 一律视为无效。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _positive_float(value) -> float | None:
    """价格只接受正的有限数；0 和负数都是坏数据。"""
    number = _finite_float(value)
    return number if number is not None and number > 0 else None


def _clamp_ratio(value, fallback: float = DEFAULT_RATIO) -> float:
    """夹到 [0, 1]；不是数就落到 fallback（默认中性仓位）。"""
    number = _finite_float(value)
    if number is None:
        number = fallback
    return min(1.0, max(0.0, number))


def _positive_int(value, fallback: int) -> int:
    """窗口长度只接受正整数；非法值退回默认窗口，避免空窗口切片。"""
    if isinstance(value, bool) or value is None:
        return fallback
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return fallback
    return number if number > 0 else fallback


def _day_list(days) -> list[str]:
    """把 days 收敛成 ISO 日期列表，保留调用方顺序（排序交给 normalize_plan）。"""
    if days is None or isinstance(days, (str, bytes)):
        return []
    try:
        items = list(days)
    except TypeError:
        return []
    return [key for key in (_iso_day(item) for item in items) if key is not None]


def _bar_series(bars) -> tuple[list[str], list[float]]:
    """把 [(日期, 收盘价), ...] 整理成 (升序日期, 收盘价)，同一天保留最后一条。"""
    prices: dict[str, float] = {}
    if bars is None or isinstance(bars, (str, bytes)):
        return [], []
    try:
        items = list(bars)
    except TypeError:
        return [], []
    for item in items:
        if isinstance(item, dict):
            raw_day, raw_close = item.get("date"), item.get("close")
        else:
            try:
                raw_day, raw_close = item[0], item[1]
            except (TypeError, IndexError, KeyError):
                continue
        day = _iso_day(raw_day)
        close = _positive_float(raw_close)
        if day is None or close is None:
            continue
        prices[day] = close
    ordered = sorted(prices)
    return ordered, [prices[day] for day in ordered]


def _last_index(day: str, dates: list[str]) -> int:
    """返回「日期 <= day 的最后一根 bar」的下标；一根都没有时返回 -1。"""
    return bisect_right(dates, day) - 1


def _mean(values: list[float]) -> float:
    return sum(values) / len(values)


# ---------------------------------------------------------------- 取数


def _rows_from_bars(frame) -> list:
    """把 DataFrame / dict / 记录列表统一成行列表；没有数据返回 []。"""
    if frame is None:
        return []
    if isinstance(frame, dict):
        return [frame]
    to_dict = getattr(frame, "to_dict", None)
    if callable(to_dict):
        try:
            return list(to_dict("records"))
        except (TypeError, ValueError):
            return []
    try:
        return list(frame)
    except TypeError:
        return []


def load_index_frame(start: str, end: str) -> list[tuple[str, float]]:
    """从 K 线库读沪深300 的 (交易日, 收盘价)，任何失败都退化成空列表。

    为什么惰性 import ``bar_store``：它背后是 Mongo。本模块要能脱离数据库被导入，
    单测和其它离线脚本只 import 时不至于被建连拖住。
    """
    try:
        from backend.engine import bar_store

        frame = bar_store.load_bars(INDEX_KEY, start, end)
    except Exception as exc:  # noqa: BLE001 - 取数失败统一降级，不向上抛
        logger.warning("读取指数 %s 失败，按空序列处理：%s", INDEX_KEY, exc)
        return []

    start_day, end_day = _iso_day(start), _iso_day(end)
    points: dict[str, float] = {}
    for row in _rows_from_bars(frame):
        try:
            if isinstance(row, dict):
                raw_day, raw_close = row.get("date"), row.get("close")
            else:
                raw_day, raw_close = row[0], row[1]
        except (KeyError, IndexError, TypeError):
            continue
        day = _iso_day(raw_day)
        close = _positive_float(raw_close)
        if day is None or close is None:
            continue
        # bar_store 已经按区间过滤过；这里再兜一次，防止测试桩或缓存层忽略了区间。
        if start_day is not None and day < start_day:
            continue
        if end_day is not None and day > end_day:
            continue
        points[day] = close

    if not points:
        logger.warning("指数 %s 在 %s ~ %s 没有可用 K 线", INDEX_KEY, start, end)
        return []
    ordered = sorted(points)
    return [(day, points[day]) for day in ordered]


# ---------------------------------------------------------------- 仓位规则


def plan_constant(ratio: float, days: list[str]) -> list[tuple[str, float]]:
    """每天同一个比例。"""
    value = _clamp_ratio(ratio)
    return [(day, value) for day in _day_list(days)]


def _ratio_mapping(mapping) -> dict[str, float]:
    """归一成 {档位: 比例}；缺的档位用 DEFAULT_RATIOS 补齐。"""
    table = dict(DEFAULT_RATIOS)
    if isinstance(mapping, dict):
        for name, value in mapping.items():
            ratio = _finite_float(value)
            key = str(name or "").strip()
            if not key or ratio is None:
                continue
            table[key] = min(1.0, max(0.0, ratio))
    return table


def _regime_getter():
    """惰性取 ``market_regime.regime_as_of``，拿不到返回 None。

    必须通过模块对象取函数（而不是 from ... import）：单测 monkeypatch 的是
    模块属性，只有走模块对象才打得中。
    """
    try:
        from backend.engine import market_regime
    except Exception as exc:  # noqa: BLE001 - 缺依赖时整体退化成「未知」
        logger.warning("导入 market_regime 失败，regime 模式按未知处理：%s", exc)
        return None
    getter = getattr(market_regime, "regime_as_of", None)
    return getter if callable(getter) else None


def plan_by_regime(
    days: list[str], mapping: dict[str, float] | None = None
) -> list[tuple[str, float]]:
    """按 ``market_regime`` 给出的市场状态（进攻/中性/防御）映射目标仓位。

    regime 算不出来（抛异常、返回空、返回不认识的档位）时按「未知」仓位处理，
    宁可保持中性也不猜。
    """
    table = _ratio_mapping(mapping)
    fallback = table[UNKNOWN_REGIME]
    getter = _regime_getter()
    points: list[tuple[str, float]] = []
    for day in _day_list(days):
        ratio = fallback
        if getter is not None:
            try:
                detail = getter(day)
            except Exception as exc:  # noqa: BLE001 - 单日失败不拖垮整条计划
                logger.debug("regime_as_of(%s) 失败：%s", day, exc)
                detail = None
            if isinstance(detail, str):
                name = detail.strip()
            elif isinstance(detail, dict):
                name = str(detail.get("regime") or "").strip()
            else:
                name = ""
            if name:
                ratio = table.get(name, fallback)
        points.append((day, ratio))
    return points


def _drawdown_bucket(drawdown: float) -> float:
    """回撤越深仓位越低；边界值落在更保守的一档。"""
    if drawdown < 0.05:
        return 0.90
    if drawdown < 0.10:
        return 0.65
    if drawdown < 0.20:
        return 0.35
    return 0.15


def plan_by_drawdown(
    days: list[str], bars: list[tuple[str, float]], window: int = 250
) -> list[tuple[str, float]]:
    """按「距 rolling window 日收盘高点的回撤」分档。

    未满 window 根 bar 时给中性 0.65：历史不够，回撤没有参考意义。
    """
    span = _positive_int(window, DRAWDOWN_WINDOW)
    dates, closes = _bar_series(bars)
    points: list[tuple[str, float]] = []
    for day in _day_list(days):
        ratio = DEFAULT_RATIO
        index = _last_index(day, dates)
        if index + 1 >= span:
            window_high = max(closes[index + 1 - span : index + 1])
            drawdown = (window_high - closes[index]) / window_high
            ratio = _drawdown_bucket(drawdown)
        points.append((day, ratio))
    return points


def plan_by_vol(
    days: list[str],
    bars: list[tuple[str, float]],
    target: float = 0.15,
    window: int = 20,
) -> list[tuple[str, float]]:
    """按已实现波动率缩放仓位：exposure = target / 年化波动率。

    window 个日对数收益需要 window+1 根收盘价；历史不够给中性 0.65。
    波动率极低时 0.15/vol 会大于 1，夹到满仓；极高时夹到 0.20 的地板。
    """
    target_value = _finite_float(target)
    if target_value is None:
        target_value = VOL_TARGET
    span = _positive_int(window, VOL_WINDOW)
    dates, closes = _bar_series(bars)
    points: list[tuple[str, float]] = []
    for day in _day_list(days):
        ratio = DEFAULT_RATIO
        index = _last_index(day, dates)
        if span >= 2 and index >= span:
            # span 个收益要 span+1 根收盘价：下标 index-span..index。
            tail = closes[index - span : index + 1]
            returns = [math.log(tail[i] / tail[i - 1]) for i in range(1, len(tail))]
            vol = statistics.stdev(returns) * math.sqrt(TRADING_DAYS)
            if vol > 0:
                ratio = min(1.0, max(0.20, target_value / vol))
            else:
                # 零波动：目标 / 0 视为 +∞，夹到满仓。
                ratio = 1.0 if target_value > 0 else 0.20
        points.append((day, ratio))
    return points


def plan_by_ma(
    days: list[str],
    bars: list[tuple[str, float]],
    fast: int = 20,
    slow: int = 60,
) -> list[tuple[str, float]]:
    """均线多头排列满仓、空头排列轻仓，其余中性。"""
    fast_span = _positive_int(fast, MA_FAST)
    slow_span = _positive_int(slow, MA_SLOW)
    need = max(fast_span, slow_span)
    dates, closes = _bar_series(bars)
    points: list[tuple[str, float]] = []
    for day in _day_list(days):
        ratio = DEFAULT_RATIO
        index = _last_index(day, dates)
        if index + 1 >= need:
            close = closes[index]
            fast_ma = _mean(closes[index + 1 - fast_span : index + 1])
            slow_ma = _mean(closes[index + 1 - slow_span : index + 1])
            if close > fast_ma > slow_ma:
                ratio = 0.90
            elif close < fast_ma < slow_ma:
                ratio = 0.35
        points.append((day, ratio))
    return points


# ---------------------------------------------------------------- 计划文件


def normalize_plan(points) -> list[tuple[str, float]]:
    """把各种来源的计划点收敛成升序、去重、夹在 [0, 1] 的 (日期, 比例)。

    支持 ``[(日期, 比例), ...]`` 和 ``{"points": [...]}``；认不出的点直接丢，
    重复日期保留最后一条（后写的覆盖先写的，和配置文件习惯一致）。
    """
    if isinstance(points, dict):
        points = points.get("points")
    if points is None or isinstance(points, (str, bytes)):
        return []
    try:
        items = list(points)
    except TypeError:
        return []

    merged: dict[str, float] = {}
    for item in items:
        if isinstance(item, dict):
            raw_day, raw_ratio = item.get("date"), item.get("ratio")
        else:
            # 非 dict 的点必须是严格的二元组；多余字段说明来源不对，宁可丢掉。
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                continue
            raw_day, raw_ratio = item[0], item[1]
        day = _iso_day(raw_day)
        ratio = _finite_float(raw_ratio)
        if day is None or ratio is None:
            continue
        merged[day] = min(1.0, max(0.0, ratio))
    ordered = sorted(merged)
    return [(day, merged[day]) for day in ordered]


def _payload(name: str, points) -> dict:
    """计划文件与 --json 的唯一形状：name + points，比例两位小数。"""
    return {
        "name": str(name or ""),
        "points": [[day, round(ratio, 2)] for day, ratio in normalize_plan(points)],
    }


def write_plan(path: str, name: str, points) -> int:
    """写计划 JSON（UTF-8 + LF）；返回实际写入的点数。"""
    payload = _payload(name, points)
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    # newline="\n" 防止 Windows 上把 LF 翻成 CRLF：计划文件要能跨平台对 diff。
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    return len(payload["points"])


def read_plan(path: str) -> tuple[str, list[tuple[str, float]]]:
    """读回 write_plan 写的文件；缺文件或形状不对都抛 ValueError。"""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except OSError as exc:
        raise ValueError(f"读不了计划文件 {path}：{exc}") from exc
    except UnicodeDecodeError as exc:
        raise ValueError(f"计划文件不是 UTF-8 编码：{path}（{exc}）") from exc
    except ValueError as exc:
        raise ValueError(f"计划文件不是合法 JSON：{path}（{exc}）") from exc

    if not isinstance(payload, dict):
        raise ValueError(f"计划文件顶层必须是 JSON 对象：{path}")
    name = payload.get("name")
    raw_points = payload.get("points")
    if not isinstance(name, str):
        raise ValueError(f"计划文件缺少字符串字段 name：{path}")
    if not isinstance(raw_points, list):
        raise ValueError(f"计划文件缺少列表字段 points：{path}")

    cleaned: list[tuple[str, float]] = []
    for index, item in enumerate(raw_points):
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError(f"points[{index}] 必须是 [日期, 比例]：{path}")
        day = _iso_day(item[0])
        ratio = _finite_float(item[1])
        if day is None:
            raise ValueError(f"points[{index}] 的日期不是 YYYY-MM-DD：{item[0]!r}")
        if ratio is None:
            raise ValueError(f"points[{index}] 的比例不是有限数：{item[1]!r}")
        cleaned.append((day, ratio))
    return name, normalize_plan(cleaned)


def format_plan(name: str, points) -> str:
    """一行摘要，方便 CLI 和日志里扫一眼。"""
    clean = normalize_plan(points)
    label = str(name or "")
    if not clean:
        return f"plan {label} (no points)"
    values = [ratio for _, ratio in clean]
    return (
        f"plan {label} (mean {sum(values) / len(values):.2f}, "
        f"min {min(values):.2f}, max {max(values):.2f}, {len(clean)} points)"
    )


def build_plan(
    mode: str,
    days: list[str],
    *,
    ratio: float = DEFAULT_RATIO,
    bars: list[tuple[str, float]] | None = None,
    mapping: dict[str, float] | None = None,
) -> tuple[str, list[tuple[str, float]]]:
    """按模式生成 (计划名, 计划点)；bars 缺省时自己读指数。"""
    text = str(mode or "").strip().lower()
    if text not in MODES:
        raise ValueError(f"未知的仓位模式：{mode!r}（可选 {', '.join(MODES)}）")
    day_list = _day_list(days)

    if text == "constant":
        value = _clamp_ratio(ratio)
        return f"constant {value:g}", plan_constant(value, day_list)
    if text == "regime":
        return "regime", plan_by_regime(day_list, mapping)

    series = bars
    if series is None:
        # 空日期列表不必碰数据库：没有点可算。
        series = load_index_frame(day_list[0], day_list[-1]) if day_list else []
    if text == "drawdown":
        return (
            f"drawdown {DRAWDOWN_WINDOW}",
            plan_by_drawdown(day_list, series, DRAWDOWN_WINDOW),
        )
    if text == "vol":
        return (
            f"vol {VOL_TARGET:g}/{VOL_WINDOW}",
            plan_by_vol(day_list, series, VOL_TARGET, VOL_WINDOW),
        )
    return f"ma {MA_FAST}/{MA_SLOW}", plan_by_ma(day_list, series, MA_FAST, MA_SLOW)


# ---------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.exposure_plans",
        description="生成月度目标仓位计划（basket-replay 的仓位方案）。",
        epilog="计划点与指数 K 线一一对应；输出 JSON 可直接喂给 basket-replay。",
    )
    parser.add_argument("--mode", required=True, choices=MODES, help="仓位规则")
    parser.add_argument("--start", required=True, help="起始日期 YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="结束日期 YYYY-MM-DD")
    parser.add_argument("--out", required=True, metavar="PATH", help="输出 JSON 路径")
    parser.add_argument(
        "--ratio",
        type=float,
        default=DEFAULT_RATIO,
        help=f"constant 模式的固定比例（默认 {DEFAULT_RATIO:g}）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="把计划 JSON 打到 stdout（人读摘要改走 stderr）",
    )
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse 已经打过 usage；这里只把退出码交回去，方便单测直接调用。
        return exc.code if isinstance(exc.code, int) else 2

    start, end = _iso_day(args.start), _iso_day(args.end)
    if start is None or end is None:
        print("error: --start / --end 必须是 YYYY-MM-DD", file=sys.stderr)
        return 2
    if start > end:
        print("error: --start 不能晚于 --end", file=sys.stderr)
        return 2
    ratio = _finite_float(args.ratio)
    if ratio is None or not 0.0 <= ratio <= 1.0:
        print("error: --ratio 必须是 [0, 1] 内的有限数", file=sys.stderr)
        return 2
    out_path = str(args.out or "").strip()
    if not out_path:
        print("error: --out 不能为空", file=sys.stderr)
        return 2

    frame = load_index_frame(start, end)
    days = [day for day, _ in frame if start <= day <= end]
    if not days:
        print(f"error: {start} ~ {end} 没有指数 K 线", file=sys.stderr)
        return 1

    try:
        name, points = build_plan(args.mode, days, ratio=ratio, bars=frame)
        written = write_plan(out_path, name, points)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    # --json 时 stdout 只留 JSON，摘要让到 stderr，方便直接重定向消费。
    stream = sys.stderr if args.json else sys.stdout
    print(format_plan(name, points), file=stream)
    print(f"wrote {written} points to {out_path}", file=stream)
    if args.json:
        print(json.dumps(_payload(name, points), ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
