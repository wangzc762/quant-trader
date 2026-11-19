"""档位注入 A/B 的纯函数读数：按日配对两臂的持有 / 买入占比差。

背景
────
每天盘前的候选被分成两臂：一臂的快速分析 prompt 里带「当天大盘档位」
（``signals.market_context = 1``），另一臂不带（``0``）；历史行是 NULL，
表示「不知道」，不参与统计。要回答的问题是：给了档位之后，模型是不是更
倾向「持有」而不是追买 —— 但这必须和「那天行情本来就变了」分开，所以只
比较**同一天**两臂的占比差（按日配对），再看这个差值的均值和 bootstrap
区间。单臂日（那天只有一臂出了信号）不参与配对，只计数。

设计约束
────────
* 纯函数、只用标准库：不读库、不写文件、不 import ``backend.storage`` /
  ``config``，方便 CLI 与测试各自喂数据；
* 所有入口对脏数据降级而不是抛异常（缺列、None、字符串数字、只读 Mapping、
  sqlite3.Row 式对象都见过）；
* 百分数统一 2 位小数、按「四舍五入」处理（``ROUND_HALF_UP``，不是 Python
  ``round`` 的银行家舍入，避免 3.125 → 3.12 这种反直觉结果）；
* ``format_report`` 的每一行不超过 100 个显示列（东亚宽字符按 2 列算）。

``summarize`` 返回的 ``metric`` 固定为 ``None``：调用方（CLI）知道自己在看
持有还是买入，可在展示前把它改成 ``"hold"`` / ``"buy"``；``format_report``
据此选标题，缺省按持有占比渲染。
"""
from __future__ import annotations

import math
import random
import unicodedata
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

MIN_DAYS = 10          # 正式读数的最少交易日
READY_DAYS = 20        # 推荐读数天数（写进提示文案）

ARM_ON = "on"
ARM_OFF = "off"

MAX_WIDTH = 100        # format_report 单行最大显示列数

_HOLD = "持有"
_BUY = "买入"
_SELL = "卖出"
_ACTION_KEYS = {_HOLD: "hold", _BUY: "buy", _SELL: "sell"}

_CENT = Decimal("0.01")
_DEFAULT_SEED = 20261120
_DEFAULT_BOOTSTRAP = 2000

_HOLD_TITLE = "档位注入 A/B：持有占比（按日配对）"
_BUY_TITLE = "档位注入 A/B：买入占比（按日配对）"
_BUY_METRICS = {"buy", "buy_share", "buy_ratio", "买入", "买入占比"}


# ── 取值与归一 ────────────────────────────────────────────────────────

def _field(row: object, key, default=None):
    """从 Mapping / 普通对象 / sqlite3.Row 式对象取一个字段，失败给 default。

    普通对象先试 ``row[key]``（``sqlite3.Row`` 只支持这一条路），不行再退回
    ``getattr``；两条路都失败就返回 ``default``，绝不把异常抛给调用方。
    """
    if row is None:
        return default
    if isinstance(row, Mapping):
        try:
            return row[key]
        except Exception:
            return default
    try:
        return row[key]  # type: ignore[index]
    except Exception:
        pass
    try:
        return getattr(row, key, default)
    except Exception:
        return default


def _iter_items(items):
    """把入参收成可迭代对象；None / 字符串 / 非可迭代对象一律当空。"""
    if items is None or isinstance(items, (str, bytes, bytearray)):
        return ()
    try:
        return iter(items)
    except TypeError:
        return ()


def _as_int(value, default: int) -> int:
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _as_float(value) -> float | None:
    """数值或数字字符串 → 有限 float；其余（含 bool/NaN/inf）→ None。"""
    if isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            result = float(value)
        elif isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            result = float(text)
        else:
            return None
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(result):
        return None
    return result


def _round2(value) -> float | None:
    """四舍五入到 2 位小数（HALF_UP）；非有限值返回 None。"""
    number = _as_float(value)
    if number is None:
        return None
    try:
        rounded = Decimal(str(number)).quantize(_CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, OverflowError):
        return None
    try:
        result = float(rounded)
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(result):
        return None
    return 0.0 if result == 0 else result


def _day_of(row: object) -> str | None:
    """``row["day"]`` 的字符串形式，只保留前 10 个字符（YYYY-MM-DD）。

    真实 ``signals`` 表里没有 ``day`` 列，只有 ``created_at``（TEXT）；CLI 直接
    把 ``storage.list_signals`` 的行喂进来，所以 ``day`` 缺失时退到
    ``created_at``。两者都有时以 ``day`` 为准（注入 / 回放数据常用它）。
    """
    raw = _field(row, "day")
    if raw is None:
        raw = _field(row, "created_at")
    if raw is None:
        return None
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = bytes(raw).decode("utf-8", "replace")
        except Exception:
            return None
    if not isinstance(raw, str):
        try:
            raw = str(raw)
        except Exception:
            return None
    text = raw.strip()
    return text[:10] or None


# ── 公开 API ──────────────────────────────────────────────────────────

def arm_of(row: object) -> str | None:
    """行的实验臂：``True``/``1`` → ``"on"``，``False``/``0`` → ``"off"``。

    NULL（``None``）与其他一切取值 —— 缺列、字符串 ``"1"``、``2``、``0.5``
    —— 都是「未知」，返回 ``None``，不参与聚合。``bool`` 是 ``int`` 的子类，
    先判 ``bool`` 才不会把 ``True`` 当成整数 1 之外的东西。
    """
    value = _field(row, "market_context")
    if isinstance(value, bool):
        return ARM_ON if value else ARM_OFF
    if isinstance(value, int):
        if value == 1:
            return ARM_ON
        if value == 0:
            return ARM_OFF
        return None
    if isinstance(value, float):
        if value == 1.0:
            return ARM_ON
        if value == 0.0:
            return ARM_OFF
    return None


def action_of(row: object, *, field: str = "action") -> str | None:
    """取 ``row[field]`` 去首尾空白；空串 / None / 非字符串 → None。"""
    value = _field(row, field)
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _new_cell() -> dict[str, int]:
    return {"n": 0, "hold": 0, "buy": 0, "sell": 0}


def day_arm_counts(rows, *, field: str = "action") -> list[dict]:
    """按 ``(day, arm)`` 聚合动作计数，按 day 升序返回。

    每条：``{"day": "YYYY-MM-DD", "on": {"n", "hold", "buy", "sell"},
    "off": {...}}``。只统计 arm 可判定的行；动作只认中文「持有 / 买入 /
    卖出」，其他动作仅计入 ``n``。某臂当天没有行时该臂仍出现，计数全 0。
    day 取其字符串形式的前 10 个字符，所以带时间的 ``created_at`` 会归并到
    同一天；没有 day 的行无法归组，直接跳过。
    """
    buckets: dict[str, dict[str, dict[str, int]]] = {}
    for row in _iter_items(rows):
        arm = arm_of(row)
        if arm is None:
            continue
        day = _day_of(row)
        if day is None:
            continue
        bucket = buckets.get(day)
        if bucket is None:
            bucket = {"on": _new_cell(), "off": _new_cell()}
            buckets[day] = bucket
        cell = bucket[arm]
        cell["n"] += 1
        key = _ACTION_KEYS.get(action_of(row, field=field))
        if key is not None:
            cell[key] += 1
    return [
        {
            "day": day,
            "on": dict(buckets[day]["on"]),
            "off": dict(buckets[day]["off"]),
        }
        for day in sorted(buckets)
    ]


def _pct(count: int, total: int) -> float:
    return _round2(count * 100.0 / total)


def _share_diff(rows, field: str, action_key: str) -> tuple[list[dict], int]:
    items = list(_iter_items(rows))
    counts = day_arm_counts(items, field=field)
    # 有信号、但那一臂根本判不出来（例如 market_context 还是 NULL）的日子：
    # 它们不会出现在 day_arm_counts 里，如果只按「单臂」记跳过，这些天就会
    # 彻底消失 —— 上线头几天正是这个形状，报表上会看不出「为什么是 0 天」。
    seen_days = {day for day in (_day_of(row) for row in items) if day}
    classified_days = {item["day"] for item in counts}
    diffs: list[dict] = []
    skipped = len(seen_days - classified_days)
    for item in counts:
        on = item["on"]
        off = item["off"]
        on_n = on["n"]
        off_n = off["n"]
        if on_n <= 0 or off_n <= 0:
            # 只有一臂有信号：无法配对，只记一笔跳过。
            skipped += 1
            continue
        on_share = _pct(on[action_key], on_n)
        off_share = _pct(off[action_key], off_n)
        diffs.append({
            "day": item["day"],
            "n_on": on_n,
            "n_off": off_n,
            "on_share": on_share,
            "off_share": off_share,
            "diff": _round2(on_share - off_share),
        })
    return diffs, skipped


def hold_share_diff(rows, *, field: str = "action") -> tuple[list[dict], int]:
    """两臂都有人出信号的交易日里，「持有」占比差（on - off，单位 pp）。

    返回 ``(diffs, skipped_days)``。diffs 每条含 day / n_on / n_off /
    on_share / off_share / diff，占比与差值都是 2 位小数的百分数；
    skipped_days 是**用不上的交易日**：只有一臂的日子，加上「有信号但连
    实验臂都判不出来」的日子（后者上线初期很常见）。
    """
    return _share_diff(rows, field, "hold")


def buy_share_diff(rows, *, field: str = "action") -> tuple[list[dict], int]:
    """同 :func:`hold_share_diff`，份额换成「买入」占比。"""
    return _share_diff(rows, field, "buy")


def _valid_diffs(diffs) -> list[float]:
    """把 diffs 里的 ``diff`` 收成有限 float 列表；脏条目跳过。

    Mapping / 普通对象取 ``diff`` 字段；裸数值或数字字符串也接受（调用方
    可能已经把 diffs 简化成数字列表）。None、NaN、inf、缺键、非数字都跳过。
    """
    values: list[float] = []
    for item in _iter_items(diffs):
        if isinstance(item, Mapping):
            raw = _field(item, "diff")
        elif isinstance(item, (bool, int, float, str)):
            raw = item
        else:
            raw = _field(item, "diff")
        value = _as_float(raw)
        if value is not None:
            values.append(value)
    return values


def _percentile(sorted_values: list[float], q: float) -> float | None:
    """线性插值分位数（与常见 bootstrap 实现一致）。"""
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return sorted_values[0]
    position = q * (len(sorted_values) - 1)
    low = int(math.floor(position))
    high = int(math.ceil(position))
    if low == high:
        return sorted_values[low]
    fraction = position - low
    return sorted_values[low] * (1.0 - fraction) + sorted_values[high] * fraction


def _build_verdict(days: int, ci_low: float | None,
                   ci_high: float | None, ready_days: int) -> str:
    tail = f"（建议至少 {ready_days} 天再读数）" if days < ready_days else ""
    if days < MIN_DAYS:
        return f"样本不足（{days}/{MIN_DAYS} 天），不作结论{tail}"
    if ci_low is None or ci_high is None:
        return f"差异不显著：置信区间不可用{tail}"
    if ci_low > 0:
        return f"差异显著：on 更高{tail}"
    if ci_high < 0:
        return f"差异显著：on 更低{tail}"
    return f"差异不显著：95% 区间含 0{tail}"


def summarize(diffs, skipped_days: int, *, ready_days: int = MIN_DAYS,
              seed: int = _DEFAULT_SEED,
              bootstrap: int = _DEFAULT_BOOTSTRAP) -> dict:
    """把按日配对的差值收成均值 + bootstrap 置信区间 + 结论。

    * ``days`` = 有效 diff 的条数；``mean_diff`` 为算术均值（无数据 None）；
    * ``days < MIN_DAYS`` 时不算区间（ci 一律 None），结论固定为样本不足；
    * 区间用 ``random.Random(seed)`` 有放回抽样 ``bootstrap`` 次，取 2.5% /
      97.5% 分位；``bootstrap <= 0`` 时区间不可用，按「不显著」处理；
    * ``ready = days >= ready_days``；``days < ready_days`` 时结论末尾追加
      「（建议至少 {ready_days} 天再读数）」。
    """
    values = _valid_diffs(diffs)
    days = len(values)
    skipped = _as_int(skipped_days, 0)
    if skipped < 0:
        skipped = 0
    ready_after = _as_int(ready_days, MIN_DAYS)

    mean_diff = _round2(math.fsum(values) / days) if days else None

    ci_low: float | None = None
    ci_high: float | None = None
    if days >= MIN_DAYS:
        rounds = _as_int(bootstrap, _DEFAULT_BOOTSTRAP)
        if rounds > 0:
            rng = random.Random(_as_int(seed, _DEFAULT_SEED))
            boot_means: list[float] = []
            for _ in range(rounds):
                total = 0.0
                for _ in range(days):
                    total += values[rng.randrange(days)]
                boot_means.append(total / days)
            boot_means.sort()
            ci_low = _round2(_percentile(boot_means, 0.025))
            ci_high = _round2(_percentile(boot_means, 0.975))

    positive_days = sum(1 for value in values if value > 0)
    verdict = _build_verdict(days, ci_low, ci_high, ready_after)
    return {
        "metric": None,
        "days": days,
        "skipped_days": skipped,
        "mean_diff": mean_diff,
        "ci_low": ci_low,
        "ci_high": ci_high,
        "positive_days": positive_days,
        "ready": days >= ready_after,
        "verdict": verdict,
    }


# ── 文本报告 ──────────────────────────────────────────────────────────

def _char_width(char: str) -> int:
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _display_width(text: str) -> int:
    return sum(_char_width(char) for char in text)


def _fit_line(text: str, width: int = MAX_WIDTH) -> str:
    """把一行压到 ``width`` 个显示列以内（超出时截断并加省略号）。"""
    line = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    if _display_width(line) <= width:
        return line
    kept: list[str] = []
    used = 0
    for char in line:
        char_width = _char_width(char)
        if used + char_width > width - 1:
            break
        kept.append(char)
        used += char_width
    return "".join(kept) + "…"


def _title_for(metric) -> str:
    if isinstance(metric, str) and metric.strip().lower() in _BUY_METRICS:
        return _BUY_TITLE
    return _HOLD_TITLE


def format_report(diffs, summary) -> str:
    """渲染固定结构的纯文本报告，空 diffs 也能正常输出。

    行结构：标题 / 交易日与跳过数 / 均值差（有数据时）/ 95% 区间（区间可用
    时）/ 结论。每行不超过 100 个显示列，超长截断为「…」。
    """
    values = _valid_diffs(diffs)
    data = summary if isinstance(summary, Mapping) else {}

    days = _as_int(_field(data, "days"), len(values))
    if days < 0:
        days = 0
    skipped = _as_int(_field(data, "skipped_days"), 0)
    if skipped < 0:
        skipped = 0

    mean = _as_float(_field(data, "mean_diff"))
    if mean is None and values:
        mean = _round2(math.fsum(values) / len(values))
    ci_low = _as_float(_field(data, "ci_low"))
    ci_high = _as_float(_field(data, "ci_high"))

    verdict = _field(data, "verdict")
    if not isinstance(verdict, str) or not verdict.strip():
        verdict = _build_verdict(days, ci_low, ci_high, MIN_DAYS)

    lines = [_title_for(_field(data, "metric"))]
    if days == 0:
        lines.append("交易日 0 天（还没有两臂齐全的日子）")
    else:
        lines.append(f"交易日 {days} 天（跳过的单臂日 {skipped} 天）")
    if mean is not None and days > 0:
        lines.append(f"均值差 {mean:+.2f}pp")
        if ci_low is not None and ci_high is not None:
            lines.append(f"95% 区间 [{ci_low:+.2f}, {ci_high:+.2f}]")
    lines.append(verdict)
    return "\n".join(_fit_line(line) for line in lines)
