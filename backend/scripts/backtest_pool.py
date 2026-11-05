"""回测池 CLI：从覆盖清单挑一批代码，跑一次回测，把结果落成 JSON。

为什么需要它
------------
`universe_coverage.py` 只回答「谁有足够 K 线」，回答不了「这批标的跑出来什么」。
过去验证一个股票池，得临时敲一段 `python -c` 拼 config、调 `BacktestEngine`、
再把结果手动存下来 —— 每次口径都不一样，两次结果也没法对比。

本脚本把这段流程固定下来：覆盖清单（`code,first,last,bars,tier`）→ 选代码 →
`BacktestEngine(config)` → `run(task_id)` → 写
`{"config", "config_echo", "metrics", "snapshot_window", "orders", "nav_curve",
"cache_stats", "metrics_cache_stats", "metrics_preload",
"cache_stats_before_reset"}`。`snapshot_window` 是
`metrics["data_snapshot"]["window"]` 的顶层副本（`{"start", "end"}`，没有/不合法
时为 `null`）：按窗口归档产物时不用先拆 metrics，旧产物也能照读。回测逻辑一律
不在这里实现，真正的引擎是 `backend/engine/backtest.py`。

`config_echo` 是「用户要什么 / 引擎实际收到什么」的对照块：`universe_size` 是去重
后送进引擎的只数，`*_requested` 是 CLI 原值，其余是写进 config 的实际值。它存在
的理由是一次真实事故 —— 16 格回测全部 `无交易日数据`，因为调用方把代码清单放进了
`config["codes"]`（引擎读 `config["universe"]`）、把 `max_etf_picks` 放进了
`risk_overrides`（引擎读顶层键），而产物里没有任何回声，错误只能靠猜。

只读开关（第二次事故的教训）
----------------------------
`prefetch_bars` 在库覆盖不足时会联网补 K 线并**写库**：2026-11-05 一次 16 格对照
期间，实验自己把 `daily_bars` 里的 16,054 条文档改写了 —— 同一组参数跑两遍，第二
遍读到的是第一遍写进去的数据，对照直接失效。引擎侧已支持顶层 `prefetch_write`：
`False` = 缺的 K 线不联网、不写库（只读）；不传 = 沿用引擎默认（写）。

pool 是通用跑批工具，默认保持「写」＝不传这个键，产物字段集合不变；**做对照实验
请加 `--no-prefetch-write`**。`rank_lab.py` 这类测量工具则默认只读。

分层
----
- `parse_coverage_csv` / `select_codes` / `read_codes_file` / `filter_by_type` /
  `build_config` / `build_config_echo` / `summarize` / `format_selection_rank` /
  `format_cache_stats` / `format_config_echo`
  是纯函数：不触库、不 import 回测引擎，
  单测直接调；`is_etf_code` 来自无重依赖的 `backend.engine.instrument_kind`，
  顶层 import 不会拉起 pandas/akshare；
- 引擎与 `qbot_strategies` 只在 `_run_backtest()` / `_reset_runtime_caches()` /
  `_read_cache_stats()` 里延迟 import —— 这样 `--help`、参数校验、CSV 解析都不会
  把 pandas/akshare 那一串重依赖拉起来，测试也只需打桩这几个入口。

跑法
----
    python -m backend.scripts.backtest_pool --coverage coverage.csv
    python -m backend.scripts.backtest_pool --tier all --limit 20 --cash 200000
    python -m backend.scripts.backtest_pool --tier 1y --out pool_1y.json --quiet
    python -m backend.scripts.backtest_pool --codes-file my_codes.txt --filter-type etf
    python -m backend.scripts.backtest_pool --coverage coverage.csv --orders-out orders.json
    python -m backend.scripts.backtest_pool --coverage coverage.csv --cache-stats
    python -m backend.scripts.backtest_pool --tier all --selection-rank reverse
    python -m backend.scripts.backtest_pool --tier all --selection-rank random \\
        --selection-random-seed 7
    python -m backend.scripts.backtest_pool --tier all --no-prefetch-write

退出码：0 正常；2 参数/覆盖清单/代码清单/空代码列表；1 引擎异常或 status != "done"。
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import re
import sys
from datetime import datetime

from backend.engine import instrument_kind

logger = logging.getLogger(__name__)

# 与 universe_coverage.py 的分档保持同一套字面量；`all` 是本脚本额外加的「不筛」。
TIERS = ("3y", "1y", "all", "none")
CSV_FIELDS = ("code", "first", "last", "bars", "tier")

# `--filter-type` 的取值：`all` 不筛，`etf` / `stock` 按代码前缀分流。
FILTER_TYPES = ("all", "etf", "stock")

# `--selection-rank` 的取值：`score` 按分排序（主线，默认），`reverse` 反向，
# `random` 按种子随机（需配 `--selection-random-seed`，否则引擎回退 score）。
SELECTION_RANKS = ("score", "reverse", "random")

# 不传 `--selection-rank` 时的生效口径。argparse 的 default 用 None 而不是这个
# 字面量，是为了区分「没传」与「显式传 score」—— 配置回声里的
# `selection_rank_requested` 只有前者才是 null。
DEFAULT_SELECTION_RANK = "score"

# `qbot_strategies.cache_stats()` 的六键；顺序即打印顺序。
CACHE_STAT_KEYS = ("bars_hit", "bars_miss", "eval_hit", "eval_miss",
                   "price_hit", "price_miss")

# `metrics_store.cache_stats()` 的两键；历史读数行缓存，顺序即打印顺序。
METRICS_CACHE_STAT_KEYS = ("hit", "miss")

# 池快照预载的指标类型：本次 universe 要用的历史读数。
PRELOAD_KIND = "fund_flow"

DEFAULT_COVERAGE = "coverage.csv"
DEFAULT_OUT = "backtest_pool.json"
DEFAULT_START = "2023-11-01"
DEFAULT_END = "2026-10-31"
DEFAULT_CASH = 100_000.0
DEFAULT_TOP_N = 3
DEFAULT_MAX_STOCKS = 5

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CODE_RE = re.compile(r"^\d{6}$")


class CoverageError(Exception):
    """覆盖清单读取失败：文件不存在、不是 UTF-8、表头不全。"""


# ── 小工具 ──────────────────────────────────────────────────────────────────

def _cell(value) -> str:
    """单元格转字符串并去空白；None 变空串（不写 "None"）。"""
    return "" if value is None else str(value).strip()


def _as_int(value, default: int = 0) -> int:
    """条数转 int。兼容 "700" / "700.0" / 脏值；脏值退回 default。"""
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def _norm_code(raw) -> str | None:
    """`600519.SH` → `600519`；`858`（Excel 吃掉前导零）→ `000858`。

    只接受「补零后恰好 6 位数字」：7 位以上或含字母的一律 None，由调用方决定
    是跳过还是报错 —— 把 1234567 静默截成 123456 只会让回测跑在另一只票上。
    `universe_coverage._norm_code` 刻意不补零（那是对用户输入的严格校验），
    这里面对的是 Excel 导出的 CSV，补零才是对的。
    """
    text = _cell(raw).split(".", 1)[0].strip()
    if text.isdigit() and len(text) < 6:
        text = text.zfill(6)
    return text if _CODE_RE.match(text) else None


# ── 纯函数：读清单 / 选代码 / 摘要 ──────────────────────────────────────────

def parse_coverage_csv(path: str) -> list[dict]:
    """读 `universe_coverage.py` 产出的 CSV，返回行 dict 列表。

    表头必须包含 `code,first,last,bars,tier`（顺序不限、大小写不敏感），缺一列
    就抛 `CoverageError` —— 缺列时静默当成空值，会把「tier 没导出来」误读成
    「一只都选不出来」，比直接报错更难查。code 统一成 6 位字符串；`bars` 转
    int；`tier` 转小写。code 不合法的数据行只记 warning 并跳过（单行脏数据
    不该让整批回测跑不起来）。

    编码用 `utf-8-sig`：Excel 另存的 CSV 带 BOM，用 utf-8 读会把首列读成
    `\\ufeffcode`，然后表头检查失败。
    """
    try:
        fh = open(path, "r", encoding="utf-8-sig", newline="")
    except OSError as exc:
        raise CoverageError(f"读不了覆盖清单 {path}：{exc}") from exc

    rows: list[dict] = []
    try:
        with fh:
            reader = csv.DictReader(fh)
            fields = [_cell(name).lower() for name in (reader.fieldnames or [])]
            missing = [name for name in CSV_FIELDS if name not in fields]
            if missing:
                raise CoverageError(
                    f"覆盖清单表头不全 {path}：缺 {','.join(missing)}"
                    f"（需要 {','.join(CSV_FIELDS)}，实际 {reader.fieldnames or []}）")

            for lineno, raw in enumerate(reader, start=2):
                # 表头大小写/空格可能不标准，这里按归一化后的键取值。
                row = {_cell(key).lower(): value for key, value in raw.items()}
                code = _norm_code(row.get("code"))
                if code is None:
                    logger.warning("%s 第 %d 行 code 不合法，已跳过：%r",
                                   path, lineno, raw.get("code"))
                    continue
                rows.append({
                    "code": code,
                    "first": _cell(row.get("first")),
                    "last": _cell(row.get("last")),
                    "bars": _as_int(row.get("bars")),
                    "tier": _cell(row.get("tier")).lower(),
                })
    except UnicodeDecodeError as exc:
        raise CoverageError(f"覆盖清单不是合法 UTF-8：{path}（{exc}）") from exc
    return rows


def read_codes_file(path: str) -> list[str]:
    """读显式代码清单：每行一个代码，去首尾空白，跳过空行与 `#` 开头的注释。

    顺序原样保留（不像 `select_codes` 那样按 bars 排序），重复代码也不去重 ——
    这是用户手写的清单，脚本不替用户改顺序。编码用 `utf-8-sig`，兼容 Excel
    导出带 BOM 的文件。文件不存在时 `FileNotFoundError` 原样抛出，由 CLI 转成
    退出码 2。
    """
    codes: list[str] = []
    with open(path, "r", encoding="utf-8-sig") as fh:
        for line in fh:
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            codes.append(text)
    return codes


def select_codes(rows, tier: str = "3y", limit: int = 0) -> list[str]:
    """按档位挑代码：过滤 → bars 降序 / code 升序 → 去重保序 → 截断。

    - `tier` 为 `3y` / `1y` / `none` 时按 `tier` 列精确匹配；`all` 不筛；
    - `limit > 0` 时只留前 N 只（`0` 表示不截断，负数视为参数错误）；
    - 去重放在截断之前：同一代码的重复行不该白占 `limit` 名额；排序已按 bars
      降序，保留的是同代码里 bars 最多的那一行对应的位置。
    """
    tier = _cell(tier).lower()
    if tier not in TIERS:
        raise ValueError(f"tier 只能是 {'/'.join(TIERS)}，收到 {tier!r}")
    try:
        limit = int(limit or 0)
    except (TypeError, ValueError):
        raise ValueError(f"limit 必须是整数，收到 {limit!r}") from None
    if limit < 0:
        raise ValueError("limit 不能为负")

    picked = [
        row for row in (rows or ())
        if tier == "all" or _cell(row.get("tier")).lower() == tier
    ]
    # code 作次级键：同 bars 的行顺序稳定，两次导出可直接 diff。
    picked.sort(key=lambda row: (-_as_int(row.get("bars")), _cell(row.get("code"))))

    codes: list[str] = []
    seen: set[str] = set()
    for row in picked:
        code = _norm_code(row.get("code"))
        if code is None or code in seen:
            continue
        seen.add(code)
        codes.append(code)

    return codes[:limit] if limit else codes


def filter_by_type(codes, filter_type: str = "all") -> list[str]:
    """按标的类型过滤，保持输入顺序。

    - `all`：原样返回（新列表，不改动入参）；
    - `etf`：只留 `is_etf_code` 为真的代码；
    - `stock`：只留 `is_etf_code` 为假的代码；
    - 其他值抛 `ValueError`（CLI 侧 `_validate_args` 会先挡一次）。

    判定只按代码前缀（见 `backend/engine/instrument_kind.py`），不查类型快照。
    """
    kind = "" if filter_type is None else str(filter_type).strip()
    if kind not in FILTER_TYPES:
        raise ValueError(
            f"filter_type 只能是 {'/'.join(FILTER_TYPES)}，收到 {filter_type!r}")
    items = list(codes or ())
    if kind == "all":
        return items
    if kind == "etf":
        return [code for code in items if instrument_kind.is_etf_code(code)]
    return [code for code in items if not instrument_kind.is_etf_code(code)]


#: 上市日在哪个集合：`sync_stock_meta.py` 写的 `stock_meta.list_date`。
LISTING_COLLECTION = "stock_meta"


def listing_dates(codes, *, coll=None) -> dict:
    """读 `stock_meta` 的 `list_date`，返回 ``{code: "YYYY-MM-DD"}``。

    只返回查得到的；库不可用 / 集合不存在 / 查询报错一律返回空 dict ——
    调用方据此**跳过**上市日过滤（宁可少筛，也不能因为读不到元数据把回测
    整个挡掉）。日期统一截成 10 位，脏值丢弃。
    """
    wanted = [str(c).strip() for c in (codes or ()) if str(c).strip()]
    if not wanted:
        return {}
    try:
        if coll is None:
            from backend.db import get_db
            db = get_db()
            if db is None:
                return {}
            coll = db[LISTING_COLLECTION]
        cursor = coll.find({"code": {"$in": wanted}},
                           {"_id": 0, "code": 1, "list_date": 1})
        found = {}
        for doc in cursor:
            code = str((doc or {}).get("code") or "").strip()
            raw = (doc or {}).get("list_date")
            day = str(raw)[:10] if raw else ""
            if code and len(day) == 10 and day[4] == "-" and day[7] == "-":
                found[code] = day
        return found
    except Exception:                                  # noqa: BLE001 - 元数据是增强，不是必需
        logger.debug("读取 stock_meta 上市日失败，跳过上市日过滤", exc_info=True)
        return {}


def filter_listed_before(codes, before, dates) -> tuple[list[str], list[tuple]]:
    """只保留「在 `before` 之前已上市」的代码，保持输入顺序。

    返回 ``(kept, dropped)``，``dropped`` 是 ``[(code, list_date), ...]``。

    口径：

    - `list_date` 缺失（元数据没覆盖到）→ **保留**并在 `dropped` 之外计数；
      不能因为查不到就把标的删掉，那会变成另一种选择偏差；
    - `list_date > before` → 剔除（回测起点时它还没上市，属于事后可见的
      存活样本）；
    - 非法 `before` → `ValueError`。
    """
    day = str(before or "").strip()
    if len(day) != 10 or day[4] != "-" or day[7] != "-":
        raise ValueError(f"上市日过滤需要 YYYY-MM-DD，收到 {before!r}")
    mapping = dates or {}
    kept, dropped = [], []
    for code in codes or ():
        listed = mapping.get(str(code))
        listed_day = str(listed)[:10] if listed else ""
        valid = (len(listed_day) == 10 and listed_day[4] == "-"
                 and listed_day[7] == "-")
        if not valid:
            kept.append(code)                    # 缺失或脏值都按「未知」保留
        elif listed_day > day:
            dropped.append((code, listed_day))
        else:
            kept.append(code)
    return kept, dropped


def _parse_max_etf_picks(raw):
    """解析 `--max-etf-picks`：None/空串 → None（不写 config），0 → 显式不限。

    负数、非整数、布尔都抛 `ValueError`（文案由 CLI 原样转成 `错误：...`）。
    `0` 是合法值，必须与「没传」区分开，所以不能按真值判断。
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(f"--max-etf-picks 需要非负整数，收到 '{raw}'")
    if isinstance(raw, int):
        value = raw
    else:
        text = str(raw).strip()
        if not text:
            return None
        if not re.fullmatch(r"[+-]?\d+", text):
            raise ValueError(f"--max-etf-picks 需要非负整数，收到 '{raw}'")
        value = int(text)
    if value < 0:
        raise ValueError(f"--max-etf-picks 需要非负整数，收到 '{raw}'")
    return value


def _requested_text(raw) -> str | None:
    """CLI 请求值的回声文本：None / 空串 → None，其余去空白后**原样**保留。

    `--max-etf-picks` 落成字符串（`"1"` 而不是 `1`）：它记录的是「用户敲了
    什么」，与「配置里实际写了什么」分开才看得出差异。`--selection-rank`
    保留原样大小写 —— 传 `SCORE` 而生效 `score` 正是要看见的东西。
    """
    if raw is None:
        return None
    text = _cell(raw)
    return text or None


def build_config(codes, start: str = DEFAULT_START, end: str = DEFAULT_END,
                 cash: float = DEFAULT_CASH, top_n: int = DEFAULT_TOP_N,
                 max_stocks: int = DEFAULT_MAX_STOCKS,
                 selection_rank: str = "score",
                 selection_random_seed: int | None = None,
                 max_etf_picks: int | None = None,
                 prefetch_write: bool | None = None) -> dict:
    """拼 `BacktestEngine` 的 config（纯函数：不读文件、不看时钟，单测直接调）。

    `selection_rank` **总是**写：缺省 `score` 也落盘，事后才能区分「这轮没传」
    与「这轮明确按分排序」；取值统一小写（大小写不敏感，与 `--tier` 同口径）。

    `selection_random_seed` / `max_etf_picks` **只在显式给了非 None 时**写：
    默认路径的 config 字段集合保持逐字节不变，历史产物仍可直接对比。0 是合法
    种子/上限（0 = 不限），不能按真值判断。

    `prefetch_write` 同理**只在非 None 时**写（`bool()` 归一）：不传就不写键，
    沿用引擎默认的「缺 K 线联网补、补完写库」；传 `False` 才是只读。默认路径
    的键集合/键序因此一字未动。
    """
    rank = _cell(selection_rank).lower()
    config = {
        "universe": [str(code) for code in (codes or ())],
        "start_date": _cell(start),
        "end_date": _cell(end),
        "initial_cash": float(cash),
        "top_n": int(top_n),
        "risk_overrides": {"max_stocks": int(max_stocks)},
        "selection_rank": rank if rank else "score",
    }
    if selection_random_seed is not None:
        config["selection_random_seed"] = int(selection_random_seed)
    cap = _parse_max_etf_picks(max_etf_picks)
    if cap is not None:
        config["max_etf_picks"] = cap
    if prefetch_write is not None:
        config["prefetch_write"] = bool(prefetch_write)
    return config


#: `config_echo` 的固定键与顺序；JSON 里按这个顺序落盘，两次产物可直接 diff。
CONFIG_ECHO_KEYS = (
    "universe_size", "universe_first", "universe_last",
    "max_etf_picks", "max_etf_picks_requested",
    "selection_rank", "selection_rank_requested", "selection_random_seed",
    "codes_file", "filter_type", "limit", "start", "end", "top_n", "max_stocks",
)


def _dedupe_codes(codes) -> list[str]:
    """去重保序；非 list/tuple 的脏值当空列表（回声不能因为脏 config 崩掉）。"""
    if not isinstance(codes, (list, tuple)):
        return []
    seen: set[str] = set()
    unique: list[str] = []
    for code in codes:
        text = str(code)
        if text in seen:
            continue
        seen.add(text)
        unique.append(text)
    return unique


def build_config_echo(config, *, max_etf_picks_requested=None,
                      selection_rank_requested=None, codes_file=None,
                      filter_type: str = "all", limit: int = 0,
                      start: str = DEFAULT_START, end: str = DEFAULT_END,
                      top_n: int = DEFAULT_TOP_N,
                      max_stocks: int = DEFAULT_MAX_STOCKS) -> dict:
    """拼配置回声块（纯函数）：把「用户要什么」与「引擎收到什么」放在一处。

    - `universe_*` 取 `config["universe"]` —— 真正送进引擎的那份列表。`size`
      是**去重后**的只数：`select_codes()` 已去过重，`--codes-file` 则保留用户
      手写的重复行（`read_codes_file()` 不去重），去重只影响这三个回声字段，
      不改动送进引擎的列表本身。`first` / `last` 取同一去重列表的首尾，空列表
      一律 None；
    - `max_etf_picks` / `selection_rank` / `selection_random_seed` 取配置里
      **实际写入的值**：没写就是 None（`selection_rank` 例外，`build_config()`
      总是落盘，默认 `score`）；
    - `*_requested` 取 CLI 原值，没传就是 None —— 这正是「我传了 2，config 里
      却没有 max_etf_picks」能被一眼看出来的地方；
    - 其余字段（`codes_file` / `filter_type` / `limit` / `start` / `end` /
      `top_n` / `max_stocks`）是 CLI 侧原值，用来还原这轮到底怎么跑的。

    值为 None 的键**保留**：显式 null 比缺键更能说明「这一项没配」。
    """
    cfg = config if isinstance(config, dict) else {}
    universe = _dedupe_codes(cfg.get("universe"))
    echo = {
        "universe_size": len(universe),
        "universe_first": universe[0] if universe else None,
        "universe_last": universe[-1] if universe else None,
        "max_etf_picks": cfg.get("max_etf_picks"),
        "max_etf_picks_requested": max_etf_picks_requested,
        "selection_rank": cfg.get("selection_rank"),
        "selection_rank_requested": selection_rank_requested,
        "selection_random_seed": cfg.get("selection_random_seed"),
        "codes_file": codes_file,
        "filter_type": filter_type,
        "limit": limit,
        "start": start,
        "end": end,
        "top_n": top_n,
        "max_stocks": max_stocks,
    }
    # 键集合/顺序即契约：`CONFIG_ECHO_KEYS` 是唯一真源，单测按它逐个比对
    # （漏键/多键在测试里暴露，生产路径不拿 assert 兜底）。
    return echo


def _pick(metrics: dict, *names):
    """按顺序取第一个存在的键；不存在或值为 None 都返回 None。"""
    for name in names:
        if name in metrics:
            return metrics.get(name)
    return None


def _fmt_pct(value, unit: str = "%") -> str:
    """带符号百分数：`+29.88%` / `-5.20%`；缺值写 `-`。"""
    if value is None:
        return "-"
    try:
        return f"{float(value):+.2f}{unit}"
    except (TypeError, ValueError):
        return "-"


def _fmt_drawdown(value) -> str:
    """回撤只讲幅度，不带正负号；缺值写 `-`。"""
    if value is None:
        return "-"
    try:
        return f"{abs(float(value)):.2f}%"
    except (TypeError, ValueError):
        return "-"


def _fmt_num(value, digits: int) -> str:
    if value is None:
        return "-"
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return "-"


def _fmt_int(value) -> str:
    if value is None:
        return "-"
    try:
        return str(int(float(value)))
    except (TypeError, ValueError):
        return "-"


def _segment(label: str, text: str, unit: str = "") -> str:
    """拼一段摘要；占位符 `-` 后面不再挂单位（写 `交易 - 笔` 很怪）。"""
    return f"{label} {text}{unit if text != '-' else ''}"


def summarize(metrics) -> str:
    """一行摘要，例如：

    `收益 +29.88% | 基准 +11.61% | 超额 +18.27pp | 回撤 26.58% | Sharpe 0.644 |
    交易 60 笔 | 跳过 42`

    缺键/None 一律写 `-`；`benchmark_return` 为 None 时基准与超额都写 `-`
    （没有基准就没有超额，单给一个超额数只会误导）。Sharpe 与交易笔数同时
    兼容引擎实际字段（`sharpe` / `total_trades`）和契约名（`sharpe_ratio` /
    `trade_count`）—— `backend/engine/backtest.py::_calc_metrics` 返回的是前者。
    """
    if not isinstance(metrics, dict):
        metrics = {}

    bench_raw = _pick(metrics, "benchmark_return")
    bench = _fmt_pct(bench_raw)
    excess = "-" if bench_raw is None else _fmt_pct(_pick(metrics, "excess_return"), "pp")

    return " | ".join([
        _segment("收益", _fmt_pct(_pick(metrics, "total_return"))),
        _segment("基准", bench),
        _segment("超额", excess),
        _segment("回撤", _fmt_drawdown(_pick(metrics, "max_drawdown"))),
        _segment("Sharpe", _fmt_num(_pick(metrics, "sharpe_ratio", "sharpe"), 3)),
        _segment("交易", _fmt_int(_pick(metrics, "trade_count", "total_trades")), " 笔"),
        _segment("跳过", _fmt_int(_pick(metrics, "skipped_no_data"))),
    ])


def _rank_text(value) -> str:
    """rank 文本归一：小写去空白；缺值写 `-`（不猜）。"""
    return _cell(value).lower() or "-"


def format_selection_rank(metrics, requested_fallback=None) -> str:
    """排序口径的单行文本，例如：

    `排序：reverse（请求 reverse，种子 7）` / `排序：score（请求 random，种子 -）`

    - 生效 rank 取 `metrics["selection_rank"]`：引擎实际怎么排的。缺键写 `-`，
      不拿请求值冒充 —— 写错一个数字比留空更难查。
    - 请求 rank 取 `metrics["selection_rank_requested"]`；只有引擎还没回显该键
      时才退回 `requested_fallback`（CLI 参数），至少能看出这轮传了什么。
    - 种子取 `metrics["selection_random_seed"]`：None 写 `-`，0 照写 `0`。
    """
    if not isinstance(metrics, dict):
        metrics = {}
    effective = _pick(metrics, "selection_rank")
    requested = _pick(metrics, "selection_rank_requested")
    if requested is None:
        requested = requested_fallback
    seed = _pick(metrics, "selection_random_seed")
    seed_text = "-" if seed is None else _fmt_int(seed)
    return (f"排序：{_rank_text(effective)}"
            f"（请求 {_rank_text(requested)}，种子 {seed_text}）")


def _show_selection_rank(metrics, requested: str) -> bool:
    """要不要打印「排序：」行：只有非默认选择才打。

    默认路径（请求 score、无种子、引擎回显 score 或还没回显）不打，保证不传
    新参数时的 stdout 与改动前逐字节一致；reverse / random、random 缺种子被
    引擎回退、以及显式给了种子这几种情况都打 —— 它们正是需要事后核对的实验口径。
    """
    if _rank_text(requested) != "score":
        return True
    if not isinstance(metrics, dict):
        return False
    if metrics.get("selection_random_seed") is not None:
        return True
    return any(_rank_text(metrics.get(key)) not in ("-", "score")
               for key in ("selection_rank", "selection_rank_requested"))


def _cap_text(value) -> str:
    """cap 文本：`0` 写 `不限`；缺值/脏值（含 bool、负数、字符串）写 `-`。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return "-"
    return "不限" if value == 0 else str(value)


def format_max_etf_picks(metrics, requested) -> str:
    """ETF 上限的单行文本，例如：

    `ETF 上限：2（生效 2）` / `ETF 上限：不限（生效 不限）`

    - 请求值来自 CLI（已由 `_parse_max_etf_picks` 校验）。
    - 生效值优先取 `metrics["max_etf_picks"]`：引擎实际生效的 K。引擎把 `0`
      和 `None` 都归一成「不限」回显，所以值为 None 时写 `不限`。缺键（旧引擎
      或 metrics 不完整）时退回请求值 —— CLI 只写合法整数，按引擎口径请求值
      就是生效值；脏回显（bool/负数/字符串）仍写 `-`，不猜。
    """
    if not isinstance(metrics, dict):
        metrics = {}
    if "max_etf_picks" in metrics:
        effective = metrics["max_etf_picks"]
        effective_text = "不限" if effective is None else _cap_text(effective)
    else:
        effective_text = _cap_text(requested)
    return (f"ETF 上限：{_cap_text(requested)}"
            f"（生效 {effective_text}）")


def format_config_echo(echo) -> str:
    """配置回声的单行文本，例如：

    `引擎配置：universe=277 只 | max_etf_picks=1 | rank=score(seed=-)`

    - `universe` 取 `universe_size`：去重后的只数（`--codes-file` 的重复行只
      计一次，口径见 `build_config_echo()`）；
    - `max_etf_picks` 取配置里**实际写入**的值：没配写 `-`，`0` 照写 `0`
      （0 = 不限，语义由同轮 `format_max_etf_picks()` 的「不限」行解释）；
    - `rank` / `seed` 同样取配置里的实际值，缺值写 `-`，种子 `0` 照写 `0`。

    缺值写 `-`；非数字的脏值也写 `-`（`_fmt_int` 兜底，不抛异常）—— 这行是
    给人核对配置用的，不是第二个真相来源（真相在 JSON 的 `config_echo` 里）。
    """
    data = echo if isinstance(echo, dict) else {}
    return (f"引擎配置：universe={_fmt_int(data.get('universe_size'))} 只"
            f" | max_etf_picks={_fmt_int(data.get('max_etf_picks'))}"
            f" | rank={_rank_text(data.get('selection_rank'))}"
            f"(seed={_fmt_int(data.get('selection_random_seed'))})")


def _show_config_echo(echo) -> bool:
    """要不要打印「引擎配置：」行：只有显式请求了配额/排序才打。

    默认路径（没传 `--max-etf-picks` / `--selection-rank` /
    `--selection-random-seed`）不打，保证不传这些参数时的 stdout 与改动前
    逐字节一致 —— 既有快照测试是按行比的。JSON 侧不受影响：`config_echo`
    无条件落盘。
    """
    if not isinstance(echo, dict):
        return False
    return (echo.get("max_etf_picks_requested") is not None
            or echo.get("selection_rank_requested") is not None
            or echo.get("selection_random_seed") is not None)


def _cache_count(stats, key: str) -> int:
    """取一个缓存计数：缺键、非 int（含 bool）都按 0。

    统计只是诊断信息，脏值不该让 CLI 崩掉；`bool` 虽然是 `int` 子类，但
    `True` 当成 1 条命中没有意义，这里一并按 0。
    """
    value = stats.get(key) if isinstance(stats, dict) else None
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _normalize_cache_stats(stats) -> dict[str, int]:
    """把 `cache_stats()` 的返回值归一成固定六键，供打印与 JSON 共用。"""
    return {key: _cache_count(stats, key) for key in CACHE_STAT_KEYS}


def _hit_rate(hit: int, miss: int) -> str:
    """命中率文本：`75.0%`；分母为 0 时写 `—`（没有请求就没有命中率）。"""
    total = hit + miss
    if total <= 0:
        return "—"
    return f"{round(hit / total * 100, 1)}%"


def format_cache_stats(stats: dict) -> str:
    """缓存统计单行文本，例如：

    `缓存：bars 命中 3 / 未命中 1（命中率 75.0%）；eval 命中 7 / 未命中 2；
    price 命中 5 / 未命中 0`

    只有 bars 带命中率：`bars_*` 统计 `_cached_frame_for` 的取数请求，
    「窗口覆盖守卫让回测多取了多少数据」正是看这一项；eval/price 只报绝对
    次数，便于判断量级。缺键、非 int 一律按 0 处理，分母为 0 时命中率写 `—`。
    """
    counts = _normalize_cache_stats(stats)
    rate = _hit_rate(counts["bars_hit"], counts["bars_miss"])
    return (
        f"缓存：bars 命中 {counts['bars_hit']} / 未命中 {counts['bars_miss']}"
        f"（命中率 {rate}）；"
        f"eval 命中 {counts['eval_hit']} / 未命中 {counts['eval_miss']}；"
        f"price 命中 {counts['price_hit']} / 未命中 {counts['price_miss']}"
    )


def _metrics_cache_count(stats, key: str) -> int:
    """取一个行缓存计数：缺键、None、负数、非 int（含 bool）都按 0。

    与 `_cache_count()` 同口径，只是多了「负数按 0」：行缓存的计数只该随
    命中/回库自增，出现负数只可能是上游脏值；诊断信息不该让 CLI 崩掉，也
    不该把 -3 当成「欠了 3 次回库」算进命中率分母。
    """
    value = stats.get(key) if isinstance(stats, dict) else None
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value if value > 0 else 0


def _normalize_metrics_cache_stats(stats) -> dict[str, int]:
    """把 `metrics_store.cache_stats()` 的返回值归一成固定两键。

    未知键丢弃：JSON 顶层字段的键必须稳定，多出来的键只说明上游改了口径，
    而这里的打印/落盘口径不跟着漂。
    """
    return {key: _metrics_cache_count(stats, key)
            for key in METRICS_CACHE_STAT_KEYS}


def _metrics_hit_rate(hit: int, miss: int) -> str:
    """行缓存命中率文本：`75%` / `66.7%`；分母为 0 时写 `-`。

    与 `_hit_rate()` 同一套「保留一位小数」的算法，只是整数百分比不再补
    `.0`（统计行里 `75%` 比 `75.0%` 好读），占位符用 ASCII `-`。脏值已在
    `_normalize_metrics_cache_stats()` 归零，这里不会再遇到负数。
    """
    total = hit + miss
    if total <= 0:
        return "-"
    text = f"{round(hit / total * 100, 1):.1f}"
    if text.endswith(".0"):
        text = text[:-2]
    return f"{text}%"


def format_metrics_cache_stats(stats) -> str:
    """历史读数行缓存的单行文本，例如：

    `行缓存：hit=3 miss=1（命中率 75%）`

    `hit` = `metrics_store.get(kind, code, as_of_date)` 命中进程内行缓存，
    `miss` = 回库取该标的的全部历史行。它回答的是「这次回测省掉了多少次
    Mongo 往返」，和 `format_cache_stats()` 的 K 线/评估/价格缓存是两套账。
    缺键、None、负数、非 int 一律按 0；分母为 0 时命中率写 `-`。
    """
    counts = _normalize_metrics_cache_stats(stats)
    rate = _metrics_hit_rate(counts["hit"], counts["miss"])
    return (f"行缓存：hit={counts['hit']} miss={counts['miss']}"
            f"（命中率 {rate}）")


def _normalize_metrics_preload(result) -> dict[str, int]:
    """把 `preload()` 的返回值归一成固定两键：codes（标的数）、rows（行数）。

    与 `_normalize_metrics_cache_stats()` 同口径：缺键、None、负数、非 int
    （含 bool）一律按 0。预载是诊断信息，失败时上游给的就是全 0；归一化只是
    保证 JSON 顶层字段的键稳定、脏值不会漏进契约。
    """
    return {key: _metrics_cache_count(result, key) for key in ("codes", "rows")}


def format_metrics_preload(result) -> str:
    """池快照预载的单行文本，例如 `预载：codes=277 rows=201102`。

    `codes` = 本次 universe 的标的数，`rows` = 一次 `find($in)` 取回并分组
    进快照的总行数。两者都为 0 说明预载失败（Mongo 不可用 / 查询异常），
    回测会退回按需缓存的老路径 —— 结果不受影响，只是 miss 会变多。
    """
    counts = _normalize_metrics_preload(result)
    return f"预载：codes={counts['codes']} rows={counts['rows']}"


def _snapshot_int(value) -> str:
    """快照里的计数：合法非负 int 才写成数字，其余一律「未知」。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return "未知"
    return str(value)


def _snapshot_window(metrics) -> dict[str, str] | None:
    """取快照的窗口区间：合法就返回 `{"start": ..., "end": ...}`，否则 None。

    `data_snapshot["window"]` 是引擎的新口径（窗口内最大 `updated_at` + 窗口内
    行数，配合 `"scope": "window"`）；老结果文件里没有这个键。控制台那一行和
    `--out` 的 `snapshot_window` 共用这一份校验，两边对「什么算合法窗口」的判断
    才不会漂移。

    合法 = `data_snapshot` 是 dict、`window` 是 dict、`start`/`end` 都是非空字符串。
    其余（缺 `window`、`window` 不是 dict、缺一边、数字/日期对象、空串）一律
    None，由调用方退回旧口径 —— 兼容旧产物，也不让一个脏字段把整份产物写坏。
    """
    snap = metrics.get("data_snapshot") if isinstance(metrics, dict) else None
    if not isinstance(snap, dict):
        return None
    window = snap.get("window")
    if not isinstance(window, dict):
        return None
    start = window.get("start")
    end = window.get("end")
    if not isinstance(start, str) or not isinstance(end, str):
        return None
    if not start.strip() or not end.strip():
        # 空串比缺键更糟：拼进去会得到「..」这种读不出区间的东西。
        return None
    return {"start": start, "end": end}


def format_data_snapshot(metrics) -> str:
    """数据版本快照的单行文本。带窗口（引擎新口径）：

    `数据快照：2023-11-05 12:00:00（2023-11-01..2024-10-31；126913 行 / 297 只）`

    不带窗口（旧产物，向后兼容）：

    `数据快照：2026-11-04 16:01:29 / 293862 行 / 277 只`

    `metrics["data_snapshot"]` 由引擎写入（`max_updated_at`/`docs`/`codes`/
    `window`/`scope`），回答的是「这次读数用的 K 线是哪一版」。同一配置在不同
    数据版本下会给出不同收益（11-04 当天实测 y1a 从 +16.51% 变 +8.24%），没有
    这一行事后就无法解释差异。缺键 / None / 脏值写「未知」，不猜；窗口走
    `_snapshot_window()`，不合法就整行退回旧格式，不写半截区间也不抛异常。
    """
    snap = metrics.get("data_snapshot") if isinstance(metrics, dict) else None
    if not isinstance(snap, dict):
        return "数据快照：未知"
    updated = snap.get("max_updated_at")
    updated_text = str(updated)[:19] if updated else "未知"
    counts = (f"{_snapshot_int(snap.get('docs'))} 行 / "
              f"{_snapshot_int(snap.get('codes'))} 只")
    window = _snapshot_window(metrics)
    if window is None:
        return f"数据快照：{updated_text} / {counts}"
    return (f"数据快照：{updated_text}"
            f"（{window['start']}..{window['end']}；{counts}）")


# ── 引擎调用点 ──────────────────────────────────────────────────────────────

def _run_backtest(config: dict, task_id: str) -> dict:
    """唯一的引擎入口：延迟 import，测试在这一层打桩就不用碰 Mongo/行情库。"""
    from backend.engine.backtest import BacktestEngine

    return BacktestEngine(config).run(task_id)


def _reset_runtime_caches() -> dict:
    """清零进程内缓存与命中计数，返回被清掉的条数。

    延迟 import 的理由同 `_run_backtest()`：`--help` / 参数校验 / 纯函数测试
    都不该拉起 `qbot_strategies` 及其依赖。
    """
    from backend.engine import qbot_strategies

    return qbot_strategies.reset_runtime_caches()


def _read_cache_stats() -> dict:
    """读本次回测的缓存命中计数（`cache_stats()` 返回的是副本）。"""
    from backend.engine import qbot_strategies

    return qbot_strategies.cache_stats()


def _reset_metrics_cache() -> None:
    """清零历史读数行缓存与其计数。

    延迟 import 的理由同上：`metrics_store` 顶层不连库，但没必要让纯函数
    测试也跟着拉起引擎侧模块。
    """
    from backend.engine import metrics_store

    metrics_store.reset_metrics_cache()


def _read_metrics_cache_stats() -> dict:
    """读本次回测的历史读数行缓存计数（`cache_stats()` 返回的是副本）。"""
    from backend.engine import metrics_store

    return metrics_store.cache_stats()


def _preload_metrics(codes) -> dict:
    """把本次 universe 的资金流历史行一次取进 `metrics_store` 的池快照。

    延迟 import 的理由同 `_reset_metrics_cache()`：纯函数测试不该因为多了一个
    预载入口就去拉起引擎侧模块。`preload()` 自己不抛异常，失败时返回
    `{"codes": 0, "rows": 0}`，回测退回按需缓存路径。
    """
    from backend.engine import metrics_store

    return metrics_store.preload(PRELOAD_KIND, codes)


# ── CLI ─────────────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.backtest_pool",
        description="按覆盖清单里的档位挑代码，跑一次回测并把结果写成 JSON。",
        epilog="示例：python -m backend.scripts.backtest_pool --tier all --limit 20",
    )
    parser.add_argument("--coverage", default=DEFAULT_COVERAGE, metavar="PATH",
                        help=f"universe_coverage.py 产出的 CSV（默认 {DEFAULT_COVERAGE}）")
    parser.add_argument("--tier", default="3y",
                        help=f"档位：{'/'.join(TIERS)}（默认 3y）")
    parser.add_argument("--limit", type=int, default=0,
                        help="最多取 N 只（0 = 不截断）")
    parser.add_argument("--codes-file", default=None, metavar="PATH",
                        help="显式代码清单（每行一个，# 开头为注释）；给了就不再读 --coverage")
    parser.add_argument("--filter-type", default="all",
                        help=f"标的类型过滤：{'/'.join(FILTER_TYPES)}（默认 all）")
    parser.add_argument("--listed-before", default=None, metavar="DATE|auto",
                        help="只保留上市日 ≤ 该日期的标的（auto = 用 --start）："
                             "剔除「回测起点时还没上市」的事后样本；"
                             "stock_meta 里查不到上市日的标的保留并计数")
    parser.add_argument("--orders-out", default=None, metavar="PATH",
                        help="把回测结果的 orders 列表另写一份 JSON（父目录自动创建）")
    parser.add_argument("--start", default=DEFAULT_START, metavar="YYYY-MM-DD",
                        help=f"回测起始日（默认 {DEFAULT_START}）")
    parser.add_argument("--end", default=DEFAULT_END, metavar="YYYY-MM-DD",
                        help=f"回测结束日（默认 {DEFAULT_END}）")
    parser.add_argument("--cash", type=float, default=DEFAULT_CASH,
                        help=f"初始资金（默认 {DEFAULT_CASH:.0f}）")
    parser.add_argument("--top-n", type=int, default=DEFAULT_TOP_N, metavar="N",
                        help=f"每日最多持仓只数，传给引擎 top_n（默认 {DEFAULT_TOP_N}）")
    parser.add_argument("--max-stocks", type=int, default=DEFAULT_MAX_STOCKS, metavar="N",
                        help=f"风控上限，传给 risk_overrides.max_stocks（默认 {DEFAULT_MAX_STOCKS}）")
    parser.add_argument("--max-etf-picks", default=None, metavar="K",
                        help="每日 top_n 内最多保留几只 ETF：0 = 不限；不传则不写 "
                             "config.max_etf_picks（沿用引擎默认）")
    parser.add_argument("--selection-rank", default=None,
                        metavar="RANK",
                        help=f"候选排序口径：{'/'.join(SELECTION_RANKS)}"
                             f"（默认 {DEFAULT_SELECTION_RANK}；reverse 用于反向对照，"
                             f"random 需配 --selection-random-seed，否则引擎回退 "
                             f"{DEFAULT_SELECTION_RANK}）")
    parser.add_argument("--selection-random-seed", type=int, default=None,
                        metavar="N",
                        help="random 排序的随机种子（对照实验：在过线候选里按该"
                             "种子随机挑；买入线仍看真实分数，只打乱排序，用于"
                             "检验评分的排序信息量）")
    parser.add_argument("--prefetch-write", action=argparse.BooleanOptionalAction,
                        default=None,
                        help="缺 K 线时是否联网补齐并把结果写库（config.prefetch_write）："
                             "--no-prefetch-write = 只读，不联网不写库；不传则沿用"
                             "引擎默认（写）。做对照实验请加 --no-prefetch-write，"
                             "否则实验会改写 daily_bars")
    parser.add_argument("--out", default=DEFAULT_OUT, metavar="PATH",
                        help=f"结果 JSON 路径（默认 {DEFAULT_OUT}）")
    parser.add_argument("--cache-stats", action="store_true",
                        help="额外打印本次回测的缓存命中统计（qbot 六键 + "
                             "metrics_store 行缓存与池快照预载；JSON 恒带 "
                             "cache_stats / metrics_cache_stats / metrics_preload）")
    parser.add_argument("--quiet", action="store_true",
                        help="只打必要输出（日志压到 WARNING）")
    return parser


def _fail(message: str) -> int:
    """致命错误：stderr + 退出码 2（参数/清单/空代码列表都走这里）。"""
    print(f"错误：{message}", file=sys.stderr)
    return 2


def _validate_args(args) -> str | None:
    """语义校验，返回错误文本；None 表示通过。

    不在 argparse 里用 `choices` / 自定义 type：那会抛 `SystemExit`，而 `main()`
    的契约是**返回**退出码，调用方（测试、脚本）拿到的应该是一个 int。
    """
    tier = _cell(args.tier).lower()
    if tier not in TIERS:
        return f"--tier 只能是 {'/'.join(TIERS)}，收到 {args.tier!r}"
    filter_type = _cell(args.filter_type)
    if filter_type not in FILTER_TYPES:
        return (f"--filter-type 只能是 {'/'.join(FILTER_TYPES)}，"
                f"收到 {args.filter_type!r}")
    if args.limit < 0:
        return "--limit 不能为负"
    if args.listed_before is not None:
        raw = str(args.listed_before).strip()
        if raw.lower() != "auto" and (
                len(raw) != 10 or raw[4] != "-" or raw[7] != "-"):
            return (f"--listed-before 需要 YYYY-MM-DD 或 auto，"
                    f"收到 {args.listed_before!r}")
    if args.top_n < 1:
        return "--top-n 必须 ≥ 1"
    if args.max_stocks < 1:
        return "--max-stocks 必须 ≥ 1"
    # `--selection-rank` 的 default 是 None（= 没传，引擎按 score 走）；
    # 显式传了才校验，空串仍按非法值报错，与改动前一致。
    if args.selection_rank is not None:
        rank = _cell(args.selection_rank).lower()
        if rank not in SELECTION_RANKS:
            return (f"--selection-rank 只能是 {'/'.join(SELECTION_RANKS)}，"
                    f"收到 {args.selection_rank!r}")
    if args.selection_random_seed is not None and args.selection_random_seed < 0:
        return "--selection-random-seed 不能为负"
    if not args.cash > 0:
        return f"--cash 必须 > 0，收到 {args.cash!r}"
    for label, value in (("--start", args.start), ("--end", args.end)):
        text = _cell(value)
        if not _DATE_RE.match(text):
            return f"{label} 需要 YYYY-MM-DD，收到 {value!r}"
        try:
            datetime.strptime(text, "%Y-%m-%d")
        except ValueError:
            return f"{label} 不是合法日期：{value!r}"
    if _cell(args.start) > _cell(args.end):
        return f"--start {args.start} 晚于 --end {args.end}"
    return None


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse 自己已经打过 usage/错误：`--help` 是 0，类型错误（如 --limit abc）
        # 是 2。转成返回值，`main(argv)` 的契约就始终是「返回 int」而不是抛异常。
        return 0 if not exc.code else 2
    logging.basicConfig(level=logging.WARNING if args.quiet else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    problem = _validate_args(args)
    if problem is not None:
        return _fail(problem)

    # cap 的校验放在读清单/跑回测之前：非法值直接以参数错误退出，不碰引擎。
    try:
        max_etf_picks = _parse_max_etf_picks(args.max_etf_picks)
    except ValueError as exc:
        return _fail(str(exc))

    # 回声用的请求值：argparse 的 default 都是 None，所以「没传」与「显式传了
    # 默认值」在这里可区分（`--selection-rank score` 的 requested 是 "score"，
    # 不传才是 null）。
    max_etf_picks_requested = _requested_text(args.max_etf_picks)
    selection_rank_requested = _requested_text(args.selection_rank)

    tier = _cell(args.tier).lower()
    filter_type = _cell(args.filter_type)
    if args.codes_file is not None:
        # 显式清单优先：完全不碰 --coverage，文件不存在按参数错误处理。
        try:
            codes = read_codes_file(args.codes_file)
        except OSError as exc:
            return _fail(f"读不了 --codes-file {args.codes_file}：{exc}")
        if args.limit:
            codes = codes[:args.limit]
        if not codes:
            return _fail(f"--codes-file {args.codes_file} 里没有可用代码")
    else:
        try:
            rows = parse_coverage_csv(args.coverage)
        except CoverageError as exc:
            return _fail(str(exc))

        try:
            codes = select_codes(rows, tier=tier, limit=args.limit)
        except ValueError as exc:                   # 理论上已被 _validate_args 挡住
            return _fail(str(exc))
        if not codes:
            return _fail(f"覆盖清单 {args.coverage} 在 tier={tier} 下没有可用代码")

    # 过滤发生在选池（含 --limit 截断）之后、拼 config 之前。
    try:
        codes = filter_by_type(codes, filter_type)
    except ValueError as exc:                       # 理论上已被 _validate_args 挡住
        return _fail(str(exc))
    if not codes:
        return _fail(f"--filter-type {filter_type} 过滤后没有可用代码")

    # 上市日过滤：剔除「回测起点时还没上市」的标的（存活偏差里最硬的一类）。
    # 元数据读不到时**跳过**过滤并在 stderr 说明，绝不让回测直接失败。
    listed_before = None
    excluded_listed = []
    if args.listed_before:
        before = (args.start if str(args.listed_before).strip().lower() == "auto"
                  else str(args.listed_before).strip())
        dates = listing_dates(codes)
        if not dates:
            print("警告：读不到 stock_meta 上市日，跳过 --listed-before 过滤",
                  file=sys.stderr)
        else:
            try:
                codes, excluded_listed = filter_listed_before(codes, before, dates)
            except ValueError as exc:               # 理论上已被 _validate_args 挡住
                return _fail(str(exc))
            listed_before = before
            if not codes:
                return _fail(f"--listed-before {before} 过滤后没有可用代码")
            if not args.quiet:
                print(f"上市日过滤（≤ {before}）：剔除 {len(excluded_listed)} 只，"
                      f"保留 {len(codes)} 只")

    config = build_config(
        codes,
        start=args.start,
        end=args.end,
        cash=args.cash,
        top_n=args.top_n,
        max_stocks=args.max_stocks,
        selection_rank=args.selection_rank,
        selection_random_seed=args.selection_random_seed,
        max_etf_picks=max_etf_picks,
        prefetch_write=args.prefetch_write,
    )
    # 只记「做了什么」，不塞引擎不认识的键：listed_before 也是给复盘看的。
    if listed_before:
        config["listed_before"] = listed_before
    # 配置回声：与 config 同一时刻生成（就是这一份 config 交给引擎），不是事后
    # 从引擎结果里反推 —— 事故里缺的正是「我送出去的到底是什么」。
    config_echo = build_config_echo(        config,
        max_etf_picks_requested=max_etf_picks_requested,
        selection_rank_requested=selection_rank_requested,
        codes_file=args.codes_file,
        filter_type=filter_type,
        limit=args.limit,
        start=args.start,
        end=args.end,
        top_n=args.top_n,
        max_stocks=args.max_stocks,
    )
    # random 缺种子不是参数错误：引擎会自己回退 score 并在 metrics 里回显
    # requested，这里只提醒一句（退出码仍是 0），免得实验悄无声息地跑了主线。
    if (config["selection_rank"] == "random"
            and args.selection_random_seed is None):
        print("警告：--selection-rank random 未配 --selection-random-seed，"
              "引擎将回退按分排序", file=sys.stderr)
    task_id = f"pool-{tier}-{config['start_date']}-{config['end_date']}"

    # 同进程里可能已经跑过别的任务：先清零，后面读到的才是本次回测的计数。
    # 两套缓存各清各的：qbot 的 K 线/评估/价格缓存，和 metrics_store 的历史
    # 读数行缓存（`get(kind, code, as_of_date)` 的回库结果）。
    cache_before_reset = _reset_runtime_caches()
    _reset_metrics_cache()
    # 快照预载：整池一次取回，避免 512 条 LRU 在几百只标的里来回淘汰 ——
    # 277 只 / 3 年的实测里，池内标的被反复踢出重取，miss 到 20470。
    metrics_preload = _preload_metrics(codes)

    try:
        result = _run_backtest(config, task_id)
    except Exception as exc:                        # noqa: BLE001 - 必须原样报出来
        print(f"错误：回测引擎异常（task_id={task_id}）：{exc}", file=sys.stderr)
        logger.debug("回测异常详情", exc_info=True)
        return 1

    if not isinstance(result, dict):
        print(f"错误：回测引擎返回了 {type(result).__name__}，不是 dict", file=sys.stderr)
        return 1

    status = result.get("status")
    if status != "done":
        detail = _cell(result.get("error")) or "（引擎未给出错误信息）"
        print(f"错误：回测未完成（status={status!r}）：{detail}", file=sys.stderr)
        return 1

    stats = _read_cache_stats()
    metrics_stats = _read_metrics_cache_stats()
    metrics = result.get("metrics")
    # `config_echo` 紧挨着 `config` 落盘：对照「我送的」与「引擎回的」时不用翻文件。
    payload = {"config": result.get("config"), "config_echo": config_echo}
    payload["metrics"] = metrics
    # `snapshot_window` 紧跟 `metrics`：窗口口径与快照同源，挨着读省得回头翻；
    # 旧产物没有窗口就写 null，键恒定存在，下游不用先判断产物版本。
    payload["snapshot_window"] = _snapshot_window(metrics)
    payload.update({key: result.get(key) for key in ("orders", "nav_curve")})
    payload["cache_stats"] = _normalize_cache_stats(stats)
    payload["metrics_cache_stats"] = _normalize_metrics_cache_stats(metrics_stats)
    payload["metrics_preload"] = _normalize_metrics_preload(metrics_preload)
    payload["cache_stats_before_reset"] = {
        "bars": _cache_count(cache_before_reset, "bars"),
        "evals": _cache_count(cache_before_reset, "evals"),
    }
    try:
        with open(args.out, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
    except OSError as exc:
        print(f"错误：写不了 --out {args.out}：{exc}", file=sys.stderr)
        return 1

    if args.orders_out is not None:
        # 单独一份 orders：给下游复盘/画图用，格式按契约固定 indent=1。
        try:
            parent = os.path.dirname(args.orders_out)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(args.orders_out, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(result.get("orders") or [], fh,
                          ensure_ascii=False, indent=1)
        except OSError as exc:
            print(f"错误：写不了 --orders-out {args.orders_out}：{exc}",
                  file=sys.stderr)
            return 1

    print(summarize(metrics))
    # 只有显式请求了配额/排序才多打这一行；默认路径的 stdout 与改动前逐字节一致。
    if _show_config_echo(config_echo):
        print(format_config_echo(config_echo))
    # 非默认排序才多打一行：默认路径的 stdout 保持不变（既有快照测试逐字节比）。
    if _show_selection_rank(metrics, config["selection_rank"]):
        print(format_selection_rank(metrics, config["selection_rank"]))
    # 只有显式传了 --max-etf-picks 才多打一行；没传时 stdout 与改动前一致。
    if max_etf_picks is not None:
        print(format_max_etf_picks(metrics, max_etf_picks))
    print(format_data_snapshot(metrics))
    if args.cache_stats:
        print(format_metrics_cache_stats(metrics_stats))
        print(format_metrics_preload(metrics_preload))
        print(format_cache_stats(stats))
    print(f"codes={len(codes)} out={args.out}")
    logger.info("回测池完成：tier=%s codes=%d task_id=%s out=%s",
                tier, len(codes), task_id, args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
