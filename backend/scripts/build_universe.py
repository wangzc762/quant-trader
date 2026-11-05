"""全 A 回测池清单生成：K 线覆盖 × 市场归属 × 上市日。

为什么需要它
------------
`universe_coverage.py` 只按覆盖档位导 CSV（`code,first,last,bars,tier`），
既不带市场过滤、也不带上市日过滤，还不能直接产出 `backtest_pool.py` 吃的 codes
文件；`backtest_pool.py` 的 `--filter-type` 只分「ETF / 个股」，要跑「全 A 池」
得先有一份覆盖 CSV，再手工串三条命令 —— 每次口径都可能不一样。

本脚本把这段固定成一条命令：`daily_bars` 聚合出每只代码的覆盖 → 按档位 /
市场 / 上市日筛 → 写 codes 文件 + 统计 JSON → 打一行摘要。

    池：3y/stock 306 只（sh 92 / sz 111 / star 19 / bj 84；上市日过滤剔除 12）→ /path/codes.txt

口径
----
**档位**（`classify_tier`，与 `universe_coverage.classify` 同一套「首根 + 根数」
双条件，边界含端点）：

档位是**互斥**的：每只标的只落一个档，`--tier` 三选一（`3y` / `1y` / `all`），
不是「至少 N 年」的累进筛选。

- `3y`：首根 ≤ 2023-11-01 **且** 根数 ≥ 700；
- `1y`：首根 ≤ 2025-11-01 **且** 根数 ≥ 230；
- 其余 `none`：两个档都不落，只有 `--tier all` 才收（`all` 不筛档位）。

判定顺序先 `3y` 后 `1y`，所以有 3 年数据的标的归 `3y`、**不会**再落进 `1y`。
`--tier 1y` 拿到的是「够 1y、但不够 3y」的那一批，它是 `1y` 档而不是
「至少一年」—— `--tier 1y --markets stock` 只得到几只个股不是取数少了，
是档位语义如此。要尽可能大的样本请用 `--tier all` + `--listed-before`：
前者不筛档位，后者按上市日剔掉「窗口起点之后才上市」的标的。

注意 `universe_coverage.MIN_BARS_1Y` 目前是 **200**，本脚本按需求口径用 **230**
（1y 档严 30 根）。两者只在 200–229 根之间产生差异；要对齐改这一个常量即可。

`--start` / `--end` 是「这批代码要跑的回测窗口」，只写进 JSON 与 codes 文件头，
**不参与档位判定**（档位只认首根与根数）；`--start` 另有一个用途：
`--listed-before auto` 时它就是上市日截止日。

**市场归属**（`--markets`）只认 `instrument_kind.market_of(code)` 的**代码前缀**，
不读 `stock_meta.market`：2026-11 的 ETF 元数据同步把 84 只个股的 `market` 写成
了 `etf`（见 `backend/engine/instrument_kind.py` 的 `market_of` 注释），按字段
聚合会把贵州茅台算成 ETF。`stock_meta` 在本脚本里只提供 `list_date`，查询只投影
`code` / `list_date` 两列 —— 连读都不读 `market`，就没有信它的可能。

`stock` 是 `sh + sz + star + bj` 的简写；`all` 包含 `etf` 与 `unknown`。
`market_of` 判不出板块的 6 位代码（如 900901）归 `unknown`，只在 `all` 下入池。

**上市日**（`--listed-before`）：按 `stock_meta.list_date` 剔除「截止日之后才
上市」的标的。查不到 `list_date` 的一律**保留**并计入 `meta_missing` —— 因为
元数据没覆盖到不等于它没上市，直接删会引入另一种选择偏差。`stock_meta` 读不到
（Mongo 不可用 / 查询报错）时**跳过**该过滤并 warn，绝不整体失败。

分层
----
- 纯函数（不触库，单测直接调）：`classify_tier` / `normalize_rows` /
  `parse_markets` / `filter_by_listing` / `select_pool` / `summarize_pool` /
  `render_codes` / `render_summary`；
- Mongo 只在两个 loader 里：`load_coverage_rows`（`daily_bars` 聚合）与
  `load_listing_dates`（`stock_meta` 上市日）。测试在这两个入口打桩即可完全
  不碰 Mongo；
- 参数校验不用 argparse 的 `choices` / 自定义 `type`：那会抛 `SystemExit`，
  而 `main()` 的契约是**返回**退出码（`--help` 除外，argparse 自己打 0）。

跑法
----
    python -m backend.scripts.build_universe --out codes.txt
    python -m backend.scripts.build_universe --tier 1y --markets stock,etf --limit 20
    python -m backend.scripts.build_universe --markets all --listed-before auto \\
        --start 2023-11-01 --json universe.json
    python -m backend.scripts.build_universe --markets sh,bj --listed-before 2023-11-01

退出码：0 正常；2 致命（参数非法 / 读不到 `daily_bars` / 空池 / 写文件失败）。
Mongo 取数失败一律 stderr 打 `[fatal] ...` 并返回 2，不抛栈。
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from datetime import datetime

from backend.engine import instrument_kind

logger = logging.getLogger(__name__)

# 分档阈值。3 年窗口按每年约 243 个交易日算 ≈ 729 根，取 700 留出停牌/长假；
# 1 年同理 243，按需求口径取 230。首根日期是硬门槛：晚于窗口起点就意味着窗口
# 头部有一段是空的，均线/回撤类指标在窗口初期的值都不可信；根数门槛抓的是
# 「首根很早但中间有空洞」——`missing_ranges()` 看不见的那类。
# 档位互斥：判定先 3y 后 1y，够 3y 的标的不会再落 1y。
START_3Y = "2023-11-01"
START_1Y = "2025-11-01"
MIN_BARS_3Y = 700
MIN_BARS_1Y = 230

TIER_VALUES = ("3y", "1y", "all")

# `--markets` 的合法取值（CLI 输入面）与判定结果（`market_of` 的输出面）。
MARKET_VALUES = ("sh", "sz", "star", "bj", "etf", "stock", "all")
MARKET_ORDER = ("sh", "sz", "star", "bj", "etf", "unknown")
STOCK_MARKETS = ("sh", "sz", "star", "bj")

DEFAULT_TIER = "3y"
DEFAULT_MARKETS = "stock"          # 「全 A 池」默认只含个股，etf 要显式选
DEFAULT_START = START_3Y
DEFAULT_OUT = "codes.txt"

BARS_COLLECTION = "daily_bars"
META_COLLECTION = "stock_meta"

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class UniverseError(RuntimeError):
    """取数失败（Mongo 不可用 / 聚合报错 / 元数据查询报错）。"""


# ── 小工具：日期 / 计数 / 代码归一 ──────────────────────────────────────────

def _day(value) -> str | None:
    """日期归一成 `YYYY-MM-DD`；无法识别返回 None。

    兼容 `daily_bars.date` 与 `stock_meta.list_date` 的几种历史写法：
    `"2023-11-01"`、`"20231101"`、`"2023/11/01"`、`"2023-11-01 00:00:00"`
    （带时间的只取前半段）、`datetime`（含 pandas `Timestamp`）。
    统一成字符串不只是好看：档位比较、上市日比较都是**字符串字典序**，
    混着 `datetime` 和 `date` 比大小会直接 TypeError。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    text = str(value).strip()
    if not text or text.lower() in ("nan", "nat", "none", "null"):
        return None
    text = text.replace("T", " ").split(" ", 1)[0].strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _count(value) -> int:
    """条数转 int：None / 脏值一律 0，负数也归 0。

    宁可判成「不够」也不要凭空多出 700 根 —— `int("abc")` 抛异常会让整批
    清单生成失败，而脏条数只该让这一只落档。
    """
    try:
        number = int(float(str(value).strip()))
    except (TypeError, ValueError, OverflowError):
        return 0
    return number if number > 0 else 0


def _code(value) -> str | None:
    """任意代码写法 → 6 位纯数字；识别不了返回 None。

    `instrument_kind.normalize_code` 覆盖 `600519.SH` / `sh600519` / `600519`；
    这里额外把整数值的 float（`600519.0`，pandas/Excel 导出常见）还原成 int，
    否则字符串里会多出 `.0` 被判定非法。**不**补前导零：把 `858` 补成 `000858`
    是 `backtest_pool._norm_code` 对 Excel 的宽容，用在这里会把脏数据静默变成
    另一只票。
    """
    if isinstance(value, float):
        if value != value or not value.is_integer():   # NaN / 600519.5
            return None
        value = int(value)
    return instrument_kind.normalize_code(value)


# ── 纯函数：分档 / 归一 / 市场 / 选池 / 汇总 / 出文件 ───────────────────────

def classify_tier(first, n, *, start_3y: str = START_3Y, start_1y: str = START_1Y,
                  min_bars_3y: int = MIN_BARS_3Y,
                  min_bars_1y: int = MIN_BARS_1Y) -> str:
    """按「首根日期 + 根数」分档，返回 `"3y"` / `"1y"` / `"none"`。

    两个条件缺一不可：首根 ≤ 窗口起点（否则窗口头部是空的）、根数 ≥ 阈值
    （否则中间有空洞）。边界取「≤ / ≥」（含端点）。`first` 无法识别直接 `none`。

    档位互斥：先判 `3y` 再判 `1y`，落 `3y` 的不会再落 `1y` —— 返回 `1y` 只表示
    「够 1y 但不够 3y」，不是「至少一年」。
    """
    day = _day(first)
    if day is None:
        return "none"
    bars = _count(n)
    if day <= str(start_3y)[:10] and bars >= _count(min_bars_3y):
        return "3y"
    if day <= str(start_1y)[:10] and bars >= _count(min_bars_1y):
        return "1y"
    return "none"


def _earliest(left, right):
    """两个 `YYYY-MM-DD` 里取较早的；None 不参与比较（缺值不等于最早）。"""
    if left is None:
        return right
    if right is None:
        return left
    return left if left <= right else right


def _latest(left, right):
    """两个 `YYYY-MM-DD` 里取较晚的；None 不参与比较。"""
    if left is None:
        return right
    if right is None:
        return left
    return left if left >= right else right


def normalize_rows(docs) -> list[dict]:
    """聚合结果 → 规整行 `{code,n,first,last,tier,market}`，按代码升序。

    - 代码归一成 6 位；认不出的行丢弃并计一条 warning（库里可能混进指数/退市
      代码的历史脏值），不静默消失也不算进池；
    - 同一代码出现多行（`code` 写法不同但归一后相同）合并成一行：`n` 取最大、
      `first` 取最早、`last` 取最晚，合并后**重算档位**；
    - `tier` 与 `market` 都在这里现算，入参里自带的 `tier` / `market` 一律忽略：
      单一真源，避免「上游给了个过期的 3y 标签」把分档带偏；
    - 排序只为可复现：同一份库两次导出的行序必须一致（后续 `select_pool`
      还会按 `-n, code` 重排，这里的顺序不影响入池结果）。
    """
    merged: dict[str, dict] = {}
    skipped = 0
    for doc in docs or ():
        if not isinstance(doc, dict):
            skipped += 1
            continue
        raw_code = doc.get("code")
        if raw_code is None:
            raw_code = doc.get("_id")
        code = _code(raw_code)
        if code is None:
            skipped += 1
            continue
        bars = _count(doc.get("n") if doc.get("n") is not None else doc.get("bars"))
        first = _day(doc.get("first"))
        last = _day(doc.get("last"))
        current = merged.get(code)
        if current is None:
            merged[code] = {"code": code, "n": bars, "first": first, "last": last}
            continue
        current["n"] = max(current["n"], bars)
        current["first"] = _earliest(current["first"], first)
        current["last"] = _latest(current["last"], last)

    rows: list[dict] = []
    for code in sorted(merged):
        row = merged[code]
        row["tier"] = classify_tier(row["first"], row["n"])
        # 市场归属的唯一来源：代码前缀。刻意不读任何 `market` 字段。
        row["market"] = instrument_kind.market_of(code)
        rows.append(row)
    if skipped:
        logger.warning("跳过 %d 条代码无法识别的聚合行（不是 6 位数字）", skipped)
    return rows


def _market_tokens(raw) -> list[str]:
    """把 `--markets` 的字符串 / 序列拆成小写 token（保序、去空）。"""
    if isinstance(raw, str):
        return [token for token in re.split(r"[,;\s]+", raw.strip().lower())
                if token]
    tokens: list[str] = []
    for item in raw or ():
        text = str(item).strip().lower()
        if text:
            tokens.append(text)
    return tokens


def _expand_markets(tokens) -> tuple[str, tuple[str, ...]]:
    """已校验的 token → `(标签, 按 MARKET_ORDER 排序的市场元组)`。"""
    selected: set[str] = set()
    for token in tokens:
        if token == "all":
            selected.update(MARKET_ORDER)
        elif token == "stock":
            selected.update(STOCK_MARKETS)
        else:
            selected.add(token)
    ordered = tuple(market for market in MARKET_ORDER if market in selected)
    if ordered == MARKET_ORDER:
        label = "all"
    elif ordered == STOCK_MARKETS:
        label = "stock"
    else:
        label = ",".join(ordered)
    return label, ordered


def parse_markets(raw) -> tuple[str, tuple[str, ...]]:
    """解析 `--markets`，返回 `(标签, 市场元组)`；非法值抛 `ValueError`。

    - 可逗号 / 分号 / 空格分隔，大小写与多余空白不敏感，重复值去重；
    - `stock` 展开成 `("sh","sz","star","bj")`，`all` 展开成全部六类
      （含 `unknown`）；`all` 与别的值混用直接报错 —— `all` 已经包含全部，
      再写 `all,etf` 只会让人怀疑是不是「只要 etf」;
    - 标签按 `MARKET_ORDER` 归一（`"bj,sh"` 也写作 `"sh,bj"`），保证同一组
      市场只有一种文字形态；恰好是四类个股时标签写回 `stock`，六类写回 `all`。
    """
    tokens = _market_tokens(raw)
    if not tokens:
        raise ValueError(f"--markets 不能为空；可用值：{'/'.join(MARKET_VALUES)}")
    unknown = [token for token in tokens if token not in MARKET_VALUES]
    if unknown:
        raise ValueError(
            f"未知的市场 {unknown[0]!r}；可用值：{'/'.join(MARKET_VALUES)}")
    if "all" in tokens and len(tokens) > 1:
        raise ValueError("--markets all 不能与其他值混用（all 已包含全部市场）")
    return _expand_markets(tokens)


def _resolve_wanted(markets) -> tuple[str, ...]:
    """`select_pool` 的市场入参 → 市场元组。

    字符串按 CLI 输入面校验（`unknown` 不是用户可写的值）；序列则放行
    `MARKET_ORDER` 全集——主流程传进来的就是 `parse_markets` 的展开结果，
    `--markets all` 天然带 `unknown`，再按 CLI 输入面校验会把它误判成非法值
    （这正是首版 `--markets all` 报 `[fatal]` 的原因）。
    """
    if isinstance(markets, str):
        return parse_markets(markets)[1]
    tokens = _market_tokens(markets)
    if not tokens:
        raise ValueError(f"--markets 不能为空；可用值：{'/'.join(MARKET_VALUES)}")
    allowed = tuple(MARKET_VALUES) + ("unknown",)
    bad = [token for token in tokens if token not in allowed]
    if bad:
        raise ValueError(
            f"未知的市场 {bad[0]!r}；可用值：{'/'.join(MARKET_VALUES)}")
    if "all" in tokens and len(tokens) > 1:
        raise ValueError("--markets all 不能与其他值混用（all 已包含全部市场）")
    return _expand_markets(tokens)[1]


def filter_by_listing(rows, before, dates) -> tuple[list[dict], list[tuple[str, str]], int]:
    """按上市日剔除「`before` 之后才上市」的行，返回 `(保留, 剔除, 缺失数)`。

    口径：

    - `list_date` 缺失 / 非法 → **保留**并计入 `missing`。元数据没覆盖到不等于
      没上市，删掉会引入另一种选择偏差；
    - `list_date > before` → 剔除，`dropped` 里记 `(code, list_date)` 便于核对；
    - `list_date <= before`（含当天）→ 保留：回测起点当天上市也算赶上了；
    - `before` 无法识别 → `ValueError`（CLI 侧已先校验，这里是纯函数入口的防线）。
    """
    day = _day(before)
    if day is None:
        raise ValueError(f"上市日截止日需要 YYYY-MM-DD，收到 {before!r}")
    mapping = dates if isinstance(dates, dict) else {}
    kept: list[dict] = []
    dropped: list[tuple[str, str]] = []
    missing = 0
    for row in rows or ():
        code = str((row or {}).get("code") or "")
        listed = _day(mapping.get(code, mapping.get(str(code))))
        if listed is None:
            missing += 1
            kept.append(row)
        elif listed > day:
            dropped.append((code, listed))
        else:
            kept.append(row)
    return kept, dropped, missing


def select_pool(rows, markets=DEFAULT_MARKETS, tier=DEFAULT_TIER, limit: int = 0, *,
                listed_before=None, list_dates=None) -> dict:
    """按档位 / 市场 / 上市日选池，返回一份可出文件、可汇总的结果。

    参数：
    - `rows`：聚合行（`normalize_rows` 的输出即可，也接受带 `code/_id` 与
      `n/first` 的原始聚合文档）；
    - `markets`：字符串或市场序列（语义同 `parse_markets`）；
    - `tier`：`3y` / `1y` / `all`（互斥档位三选一；`all` 不筛档位）；
    - `limit`：截断到前 N 只，`0` = 不截断；
    - `listed_before`：上市日截止日（None = 不做上市日过滤）；
    - `list_dates`：`{code: "YYYY-MM-DD"}`，缺失的代码保留并计数。

    顺序（每一步都会影响结果，所以钉死在文档里）：

    1. 档位 + 市场过滤 → 2. 按 `-n, code` 排序（同根数按代码升序，保证两次
    运行逐字节一致）→ 3. 同代码去重（排序后首次出现即 `n` 最大的那条）→
    4. 上市日过滤 → 5. 最后才 `limit` 截断。

    `limit` 放在上市日过滤**之后**：被剔除的标的不会白占名额，`--limit 20`
    的语义始终是「最多 20 只入池」。

    `market` 每次都由 `instrument_kind.market_of(code)` 现算，**不读入参行里的
    `market` 字段** —— 上游（包括 `stock_meta.market`）给什么都影响不了归属。

    返回：
    - `rows`：入选行（含 `tier` / `market`）；
    - `universe`：入选代码（已按最终顺序、已截断）；
    - `counts`：**所选市场**逐类计数（顺序按 `MARKET_ORDER`，0 也保留键）；
    - `excluded_listing`：因上市日被剔除的只数；
    - `excluded`：`[(code, list_date), ...]`，给人和 JSON 之外的排查用；
    - `meta_missing`：保留但查不到上市日的只数。
    """
    tier_text = str(tier or "").strip().lower()
    if tier_text not in TIER_VALUES:
        raise ValueError(f"tier 只能是 {'/'.join(TIER_VALUES)}，收到 {tier!r}")
    try:
        cap = int(limit or 0)
    except (TypeError, ValueError):
        raise ValueError(f"limit 必须是整数，收到 {limit!r}") from None
    if cap < 0:
        raise ValueError("limit 不能为负")

    wanted = _resolve_wanted(markets)

    picked: list[dict] = []
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        raw_code = row.get("code")
        if raw_code is None:
            raw_code = row.get("_id")
        code = _code(raw_code)
        if code is None:
            continue
        market = instrument_kind.market_of(code)     # 前缀判定，唯一口径
        if market not in wanted:
            continue
        bars = _count(row.get("n") if row.get("n") is not None else row.get("bars"))
        first = _day(row.get("first"))
        row_tier = classify_tier(first, bars)
        if tier_text != "all" and row_tier != tier_text:
            continue
        picked.append({
            "code": code,
            "n": bars,
            "first": first,
            "last": _day(row.get("last")),
            "tier": row_tier,
            "market": market,
        })

    picked.sort(key=lambda item: (-item["n"], item["code"]))
    unique: list[dict] = []
    seen: set[str] = set()
    for item in picked:
        if item["code"] in seen:
            continue
        seen.add(item["code"])
        unique.append(item)

    excluded: list[tuple[str, str]] = []
    missing = 0
    if listed_before is not None:
        unique, excluded, missing = filter_by_listing(
            unique, listed_before, list_dates)

    final = unique[:cap] if cap else unique
    counts = {market: 0 for market in wanted}
    for item in final:
        counts[item["market"]] = counts.get(item["market"], 0) + 1
    return {
        "rows": final,
        "universe": [item["code"] for item in final],
        "counts": counts,
        "excluded_listing": len(excluded),
        "excluded": excluded,
        "meta_missing": missing,
    }


def summarize_pool(pool, *, tier, markets, start, end=None, listed_before=None) -> dict:
    """把选池结果拼成 `--json` 的契约结构（键序即落盘顺序，两次运行可 diff）。

    键集合固定为 `tier / markets / start / end / listed_before / universe /
    counts / total / excluded_listing / meta_missing`；`total` 是 `universe`
    长度（截断后的真实入池只数），`counts` 之和应当等于它。

    `markets` 存的是**请求标签**（`stock` / `all` / `sh,bj`），展开后的逐市场
    数量在 `counts` 里；`end` 没给就是 null；`listed_before` 只在过滤**实际
    生效**时才是日期（被跳过时写 null，stderr 里有 warn 说明原因）。
    """
    data = pool if isinstance(pool, dict) else {}
    universe = [str(code) for code in (data.get("universe") or ())]
    counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
    return {
        "tier": str(tier),
        "markets": str(markets),
        "start": str(start),
        "end": end,
        "listed_before": listed_before,
        "universe": universe,
        "counts": {str(key): int(value or 0) for key, value in counts.items()},
        "total": len(universe),
        "excluded_listing": int(data.get("excluded_listing") or 0),
        "meta_missing": int(data.get("meta_missing") or 0),
    }


def render_codes(universe, *, tier, markets, start, end=None,
                 listed_before=None) -> str:
    """生成 codes 文件文本：`#` 头注释 + 每行一个代码 + 末尾换行。

    注释行记录这轮的口径（`backtest_pool.read_codes_file` 会跳过 `#` 行），
    事后拿到一份 `codes.txt` 能直接看出它是什么条件生成的。**不**写时间戳：
    同一输入两次运行必须逐字节相同，diff 时不该出现「只是跑了一遍」的噪声。
    """
    header = (
        f"# build_universe tier={tier} markets={markets} start={start}"
        f" end={end or '-'} listed_before={listed_before or '-'}\n"
        "# 每行一个代码；# 开头为注释（backend.scripts.backtest_pool"
        ".read_codes_file 可直接读）\n"
    )
    return header + "".join(f"{code}\n" for code in universe or ())


def render_summary(payload, out_path, *, filter_skipped: bool = False) -> str:
    """写盘后的一行摘要，例如：

    `池：3y/stock 306 只（sh 92 / sz 111 / star 19 / bj 84；上市日过滤剔除 12）→ /path/codes.txt`

    计数按 `payload["counts"]` 的插入顺序（= 所选市场的规范顺序），0 也打印
    （`bj 0` 说明「这一类这次没有」，比省略更能说明问题）。上市日相关的补充
    只在相关时出现：过滤被跳过时写原因，剔除>0 时写只数，还有缺失时写
    「已保留」的只数 —— 看摘要的人不必再去翻 JSON。
    """
    data = payload if isinstance(payload, dict) else {}
    counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
    detail = " / ".join(f"{market} {int(counts[market] or 0)}" for market in counts)
    if filter_skipped:
        detail += "；上市日过滤未生效（stock_meta 不可用）"
    elif data.get("listed_before") is not None:
        detail += f"；上市日过滤剔除 {int(data.get('excluded_listing') or 0)}"
        if int(data.get("meta_missing") or 0):
            detail += f"；上市日缺失 {int(data['meta_missing'])} 已保留"
    return (f"池：{data.get('tier')}/{data.get('markets')} "
            f"{int(data.get('total') or 0)} 只（{detail}）→ {out_path}")


def write_codes_file(path, universe, *, tier, markets, start, end=None,
                     listed_before=None) -> None:
    """按 `render_codes` 的文本写文件（UTF-8、LF、末尾换行）。

    `newline="\\n"` 是刻意的：Windows 上默认会写 CRLF，同一份清单在两台机器上
    就 diff 出满屏差异，而这份文件是要进版本库/给下游读的。
    """
    text = render_codes(universe, tier=tier, markets=markets, start=start,
                        end=end, listed_before=listed_before)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def write_json(path, payload) -> None:
    """写统计 JSON：UTF-8、缩进 2、末尾换行（键序按 `summarize_pool` 的插入序）。"""
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


# ── Mongo loader（全脚本仅此两处触库）──────────────────────────────────────

def _mongo_collection(name: str):
    """取集合；Mongo 不可用直接抛 `UniverseError`（不返回 None 让调用方猜）。"""
    from backend.db import get_db
    db = get_db()
    if db is None:
        raise UniverseError(f"Mongo 不可用（get_db() 返回 None），取不到 {name}")
    return db[name]


def load_coverage_rows(coll=None) -> list[dict]:
    """`daily_bars` 按 `code` 聚合出覆盖，返回 `normalize_rows` 的规整行。

    管道刻意只有三步：

    1. `$match` 去掉没有 `code` 的脏文档（空串 / 非 6 位代码留给纯函数洗，
       不在库里猜——库里的 `$regex` 只会把「哪只代码被丢了」藏起来）；
    2. `$group`：`_id=code`、`n=$sum(1)`、`first=$min(date)`、`last=$max(date)`；
    3. `$project` 把 `_id` 改名成 `code`，输出就是 `{code,n,first,last}`。

    `allowDiskUse=True`：5000+ 代码、百万级文档的 `$group` 会超过 100MB 内存
    上限，不放开磁盘 spill 会直接报错退出。聚合异常包成 `UniverseError`，
    由 CLI 转成 `[fatal]` + 退出码 2。
    """
    collection = coll if coll is not None else _mongo_collection(BARS_COLLECTION)
    pipeline = [
        {"$match": {"code": {"$exists": True, "$ne": None}}},
        {"$group": {
            "_id": "$code",
            "n": {"$sum": 1},
            "first": {"$min": "$date"},
            "last": {"$max": "$date"},
        }},
        {"$project": {"_id": 0, "code": "$_id", "n": 1, "first": 1, "last": 1}},
    ]
    try:
        docs = list(collection.aggregate(pipeline, allowDiskUse=True))
    except Exception as exc:                      # noqa: BLE001 - 统一成取数失败
        raise UniverseError(f"聚合 {BARS_COLLECTION} 失败：{exc}") from exc
    return normalize_rows(docs)


def load_listing_dates(codes, coll=None) -> dict | None:
    """读 `stock_meta` 的 `list_date`，返回 ``{code: "YYYY-MM-DD"}``。

    返回值的三态是刻意的，调用方必须分开处理：

    - `dict`（可能为空）：查询**成功**。空 dict 意味着「这些代码一只都没查到
      上市日」——按口径全部保留并计入 `meta_missing`，不是失败；
    - `None`：查询**失败**（Mongo 不可用 / 查询报错）。调用方据此跳过整个
      上市日过滤并 warn，绝不因为读不到元数据把池子挡掉。

    查询只投影 `code` 与 `list_date`，**不取 `market`**：市场归属一律由
    `market_of(code)` 判定，`stock_meta.market` 在本脚本里没有任何读者。
    日期用 `_day` 归一，脏值（如 `2020-02-30`）当作缺失。
    """
    wanted = sorted({code for code in (_code(item) for item in codes or ()) if code})
    if not wanted:
        return {}
    try:
        collection = coll if coll is not None else _mongo_collection(META_COLLECTION)
        cursor = collection.find({"code": {"$in": wanted}},
                                 {"_id": 0, "code": 1, "list_date": 1})
        found: dict[str, str] = {}
        for doc in cursor:
            if not isinstance(doc, dict):
                continue
            code = _code(doc.get("code"))
            day = _day(doc.get("list_date"))
            if code and day:
                found[code] = day
        return found
    except Exception as exc:                      # noqa: BLE001 - 元数据是增强不是必需
        logger.warning("读取 %s 上市日失败（跳过上市日过滤）：%s",
                       META_COLLECTION, exc)
        return None


# ── CLI ─────────────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.build_universe",
        description="聚合日线覆盖，按档位/市场/上市日生成回测 codes 清单与统计 JSON。",
        epilog=("示例：python -m backend.scripts.build_universe --tier 3y "
                "--markets stock --json universe.json"),
    )
    parser.add_argument(
        "--tier", default=DEFAULT_TIER,
        help=(f"覆盖档位（互斥，三选一）：{'/'.join(TIER_VALUES)}"
              f"（默认 {DEFAULT_TIER}）。"
              f"3y = 首根≤{START_3Y} 且根数≥{MIN_BARS_3Y}；"
              f"1y = 首根≤{START_1Y} 且根数≥{MIN_BARS_1Y}；all = 不限。"
              "档位互斥：够 3y 的标的归 3y，不会再落进 1y —— 所以 1y 不是"
              "「至少一年」。"
              "要尽可能大的样本请用 --tier all + --listed-before"))
    parser.add_argument("--markets", default=DEFAULT_MARKETS, metavar="LIST",
                        help=f"市场过滤，逗号多选：{'/'.join(MARKET_VALUES)}"
                             f"（stock = sh+sz+star+bj；默认 {DEFAULT_MARKETS}）")
    parser.add_argument("--listed-before", default=None, metavar="DATE|auto",
                        help="只保留 list_date ≤ 该日期的标的（auto = 用 --start）；"
                             "查不到上市日的标的保留并计数；stock_meta 读不到时"
                             "跳过该过滤（不失败）")
    parser.add_argument("--start", default=DEFAULT_START, metavar="YYYY-MM-DD",
                        help=f"回测窗口起点，写入 JSON/清单头；--listed-before auto "
                             f"用它（默认 {DEFAULT_START}）")
    parser.add_argument("--end", default=None, metavar="YYYY-MM-DD",
                        help="回测窗口终点（只记录，不参与档位判定；不传则 JSON 为 null）")
    parser.add_argument("--out", default=DEFAULT_OUT, metavar="PATH",
                        help=f"codes 文件路径（每行一个代码，# 为注释；默认 {DEFAULT_OUT}）")
    parser.add_argument("--json", default=None, metavar="PATH",
                        help="统计 JSON 路径（不传则不写）")
    parser.add_argument("--limit", type=int, default=0,
                        help="最多入池 N 只（0 = 不截断；在上市日过滤之后截断）")
    parser.add_argument("--quiet", action="store_true",
                        help="日志压到 WARNING（摘要行仍打印）")
    return parser


def _fatal(message: str) -> int:
    """致命错误：stderr 打 `[fatal] ...` 并返回退出码 2（不抛栈）。"""
    print(f"[fatal] {message}", file=sys.stderr)
    return 2


def _validate_args(args) -> str | None:
    """语义校验，返回错误文本；None 表示通过。

    不用 argparse 的 `choices` / 自定义 `type`：那会抛 `SystemExit`，而
    `main()` 的契约是**返回**退出码（测试与脚本调用方拿到的都该是 int）。
    """
    tier = str(args.tier or "").strip().lower()
    if tier not in TIER_VALUES:
        return f"--tier 只能是 {'/'.join(TIER_VALUES)}，收到 {args.tier!r}"
    try:
        parse_markets(args.markets)
    except ValueError as exc:
        return str(exc)
    if args.limit < 0:
        return "--limit 不能为负"
    for label, value, required in (("--start", args.start, True),
                                   ("--end", args.end, False)):
        text = str(value or "").strip()
        if not text and not required:
            continue
        if not _DATE_RE.match(text) or _day(text) is None:
            return f"{label} 需要 YYYY-MM-DD，收到 {value!r}"
    start = str(args.start or "").strip()
    end = str(args.end or "").strip()
    if end and start > end:
        return f"--start {args.start} 晚于 --end {args.end}"
    if args.listed_before:
        raw = str(args.listed_before).strip().lower()
        if raw != "auto" and (not _DATE_RE.match(raw) or _day(raw) is None):
            return (f"--listed-before 需要 YYYY-MM-DD 或 auto，"
                    f"收到 {args.listed_before!r}")
    return None


def main(argv: list[str] | None = None) -> int:
    """判断 → 取数 → 选池 → 写盘 → 摘要。返回退出码，不抛异常。"""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse 已打过 usage：--help 是 0，类型错误（如 --limit abc）是 2。
        return 0 if not exc.code else 2
    logging.basicConfig(level=logging.WARNING if args.quiet else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    problem = _validate_args(args)
    if problem is not None:
        return _fatal(problem)

    tier = str(args.tier).strip().lower()
    label, markets = parse_markets(args.markets)
    start = str(args.start).strip()
    end = str(args.end).strip() if args.end else None
    requested_before = None
    if args.listed_before:
        raw = str(args.listed_before).strip()
        requested_before = start if raw.lower() == "auto" else raw

    # 唯一的覆盖读取入口。任何异常（Mongo 不可用 / 聚合失败 / 意外）都在这里
    # 收口成 [fatal] + 2，绝不让栈打到终端。
    try:
        rows = load_coverage_rows()
    except Exception as exc:                      # noqa: BLE001 - 统一成取数失败
        return _fatal(f"读取 {BARS_COLLECTION} 覆盖失败：{exc}")
    if not rows:
        return _fatal(f"{BARS_COLLECTION} 里没有任何可识别的 6 位代码")

    applied_before = requested_before
    dates: dict | None = {}
    if requested_before:
        try:
            dates = load_listing_dates([row["code"] for row in rows])
        except Exception as exc:                  # noqa: BLE001 - 元数据失败不挡池
            logger.warning("读取 %s 上市日失败（跳过上市日过滤）：%s",
                           META_COLLECTION, exc)
            dates = None
        if dates is None:
            applied_before = None
            logger.warning("读不到 %s 上市日，跳过 --listed-before 过滤",
                           META_COLLECTION)
        elif not dates:
            logger.warning("%s 里一只标的的上市日都没匹配到，全部按未知保留",
                           META_COLLECTION)

    try:
        pool = select_pool(rows, markets=markets, tier=tier, limit=args.limit,
                           listed_before=applied_before, list_dates=dates)
    except ValueError as exc:                     # 理论上已被 _validate_args 挡住
        return _fatal(str(exc))

    if not pool["universe"]:
        detail = f"tier={tier} markets={label}"
        if applied_before:
            detail += f" listed_before={applied_before}"
        return _fatal(f"池为空：{detail}；放宽条件后再试")

    try:
        write_codes_file(args.out, pool["universe"], tier=tier, markets=label,
                         start=start, end=end, listed_before=applied_before)
    except OSError as exc:
        return _fatal(f"写不了 --out {args.out}：{exc}")

    payload = summarize_pool(pool, tier=tier, markets=label, start=start,
                             end=end, listed_before=applied_before)
    if args.json:
        try:
            write_json(args.json, payload)
        except OSError as exc:
            return _fatal(f"写不了 --json {args.json}：{exc}")

    print(render_summary(payload, args.out,
                         filter_skipped=bool(requested_before and not applied_before)))
    logger.info("构建池完成：tier=%s markets=%s total=%d out=%s",
                tier, label, payload["total"], args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
