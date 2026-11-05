"""持仓天数体检：把回测 orders 配对成「一笔买卖」，回答「拿了多久、谁在亏」。

为什么需要它
------------
`BacktestEngine.run()` 只给 `metrics.avg_hold_days` 一个平均数，回答不了：

- 持仓到底分布在哪几档？0-7 天的追涨和 90 天以上的套牢混在一个均值里，
  换仓天数该调大还是调小看不出方向；
- 长持仓里谁是亏的？「持有 ≥60 天且收益为负」的清单才是「该不该提前换仓」
  的证据，全仓胜率回答不了；
- 止损 / 止盈 / 到期换仓各打出多少笔、各亏多少？`metrics.exit_reasons` 只
  数笔数，没有收益和持有天数。

本脚本把 `orders`（只读）折成一张持仓天数表：纯函数负责配对与统计，CLI 负责
读 JSON / 跑一次回测 / 打印 / 落盘。回测逻辑一律不在这里实现。

口径
----
- **FIFO 配对**：按代码各自排队，一笔卖出平掉同代码最早的一笔买入（引擎总是
  整仓卖出，这里不做部分平仓拆分）。卖出多于买入的跳过并计数，买入没等到
  卖出的进 `open_positions`；
- **hold_days**：优先用卖出单自带的 `hold_days`（引擎算的是自然日），缺失时
  按 `卖出日 - 买入日` 的自然日补算，两样都拿不到记 0（会落进 0-7 桶，一眼
  能看出是坏数据）；
- **ret_pct**：`(卖出价 - 买入价) / 买入价 × 100`，纯价格口径、不含手续费；
  买入价缺失或 ≤0 时记 0。`pnl` 优先用卖出单的（引擎口径含佣金/印花税），
  缺失时按 `(卖出价 - 买入价) × 数量` 估；
- **win**：`ret_pct > 0` 算赢（与 `long_losers` 的 `ret_pct < 0` 对称；
  0 收益算输）。**win_rate 一律是百分数**（66.7 表示 66.7%），与
  `metrics.win_rate` 同一口径；
- **分桶**：左闭右开，`7` 落进 `7-30` 而不是 `0-7`；最后一个边界只是哨兵
  （默认 `10**6`，等价 +∞），所以最后一桶的 label 写 `180+`；
- **未平仓的 hold_days**：按 `orders` 里最晚的日期算（回测里就是截断日），
  不取今天 —— 纯函数不依赖运行时钟，同一份 JSON 什么时候跑都一样。
- **因子归因**（`factor_buckets`）：只统计已平仓成交，按**买入单** `features`
  里的 `vote_*` 键分 `因子|票向` 桶（`boll|+1` / `boll|-1` / `boll|0`）。票向
  只认 -1/0/1，`None`/缺键/布尔/字符串/越界/非整数一律跳过。这里 **win_rate
  是 0~1 的比例、保留 4 位**，与上面表格的百分数口径故意不同（文本输出时再
  乘 100 显示）；`avg_return` / `median_return` 是百分比保留 2 位。桶按笔数
  降序、同笔数按桶名升序，`orders` 顺序不影响结果。

池过滤（`--filter-type` / `--pool-file`）
-----------------------------------------
`--filter-type {all,etf,stock}`（默认 `all`，与 `backtest_pool` 同名同义）按
代码前缀分个股 / ETF；`--pool-file PATH` 读一份代码清单（每行一个代码，`#`
注释，可带 `.SH` / `.SZ` 后缀，复用 `backtest_pool.read_codes_file`）；两者都
给时取**交集**。

过滤发生在**配对之前**，粒度是**整只标的**：先按代码决定一只票留不留，再整体
保留或整体剔除它的全部 order，最后才走 FIFO 配对。所以不会出现「某只 ETF 的
买单留下、卖单被筛掉」这种假未平仓 —— 留下来的标的，买卖单一定是同一套。

被剔除的 order 记进 `filtered_out`（并按买 / 卖分列，文本里单独一行），**不并
进** `skipped_sells`：后者是「卖出没有对应买入」的脏数据 / 口径错位，两本账
混在一起，事后就分不清是过滤掉了还是数据坏了。

不传这两个参数时一条 order 都不动：stdout 不加「池：」行、`--out` 也不多
`universe` / `filtered_out` 键，输出与改动前逐字节一致。

分层
----
`instruments` / `filter_orders` / `build_universe` / `format_universe` /
`pair_trades` / `hold_buckets` / `reason_bucket` / `by_reason` /
`factor_buckets` / `long_losers` / `summarize` / `load_orders` /
`build_config` 是纯函数：不读文件、不连库、不看系统时钟，单测直接调。
`_read_json` / `_read_pool_file` 才碰文件。

引擎只在 `_run_backtest()` 里延迟 import —— `--help`、参数校验、读 JSON 都不会
把 pandas/akshare 那一串重依赖拉起来，测试也只需打桩这一个入口。代码清单读取
与 ETF / 个股的类型判定复用 `backtest_pool.read_codes_file` / `filter_by_type`
（后者只按 `instrument_kind.is_etf_code` 的前缀口径判定、不查类型快照），口径
与仓库里其它回测脚本一致。

跑法
----
    python -m backend.scripts.backtest_holdstats --json result.json
    python -m backend.scripts.backtest_holdstats --json result.json --min-days 90 --limit 5
    python -m backend.scripts.backtest_holdstats --json result.json --by-factor
    python -m backend.scripts.backtest_holdstats --json result.json --filter-type etf
    python -m backend.scripts.backtest_holdstats --json result.json --pool-file etf.txt
    python -m backend.scripts.backtest_holdstats --json result.json --filter-type stock \\
        --pool-file watch.txt          # 交集：清单里的个股
    python -m backend.scripts.backtest_holdstats --run --codes-file codes.txt \\
        --start 2024-01-01 --end 2024-12-31 --hold-days 30 --out hold30.json
    python -m backend.scripts.backtest_holdstats --run --codes-file codes.txt --quiet

`--run` 会把 `rotation: {"max_hold_days": h}` 下发给引擎（`h` 来自 `--hold-days`，
0 表示不下发）。引擎在收盘判断里把持有自然日 ≥ h 的仓位排到次日开盘卖出，卖出
原因写 `到期换仓 N天`；本脚本的 reason 分桶已认这个前缀，两边口径一致。
`--hold-days` 只对 `--run` 有意义，`--json` 模式是纯统计、不回放。

`--json` 与 `--run` 必须二选一。`--json` 认三种形状（处理顺序即下面这个顺序，
第一个命中就返回）：裸的 orders 列表、顶层带 `orders` 的 dict、包了一层的
`{"result": {"orders": ...}}` / `{"data": {"orders": ...}}`。裸列表就是
`backtest_pool --orders-out PATH` 写出的产物，**可以直接喂进来**，不必手工包成
`{"orders": [...]}`。三种形状里 `orders` 的每一笔都必须是对象（脏条目当场报错、
退出码 2）；`pair_trades` 自己对非 dict 条目仍宽容，那是纯函数层的旧契约。

`--by-factor` 只在文本里多打印一段「按因子归因」；`--out` 的 JSON 顶层恒定
带 `by_factor`（不给 flag 时是 `{}`），配对出的每条 trade 也带买入单的
`features`（没有就是 `{}`），所以落盘的 JSON 可以直接再喂回来做归因。

显式给了 `--filter-type`（含 `all`）或 `--pool-file` 时，文本首行多一行生效口径
（`池：all（277 只）` / `池：stock（86 只）`；用了 `--pool-file` 时口径名写
`pool-file`），`--out` 顶层多 `universe`（`{"filter_type", "pool_size", "codes"}`，
`codes` 按字典序最多列 40 个）与 `filtered_out`。`pool_size` 是**本报告覆盖到
的**标的数（订单里出现过的代码去重），不是池文件的原始行数 —— 池里没成交的
代码不进报告。两个参数都不给时只有 `all` 的语义在生效，但不打印任何新行。

退出码：0 成功；1 引擎异常或 `status != "done"`；2 参数/文件/解析错误
（一律 stderr 一行中文，不抛栈）。
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import numbers
import os
import statistics
import sys
import unicodedata
from collections import deque
from datetime import date, datetime

from backend.engine import instrument_kind
from backend.scripts.backtest_pool import (
    FILTER_TYPES,
    filter_by_type,
    read_codes_file,
)

logger = logging.getLogger(__name__)

# 与 backtest_pool / backtest_repeat 的默认口径保持一致：同一段区间跑出来的
# 结果才能横向比较。
DEFAULT_START = "2023-11-01"
DEFAULT_END = "2026-10-31"
DEFAULT_CASH = 100_000.0
DEFAULT_TOP_N = 3
DEFAULT_MAX_STOCKS = 5
DEFAULT_MIN_DAYS = 60
DEFAULT_LIMIT = 10
DEFAULT_HOLD_DAYS = 0          # 0 = 不下发 rotation

# 默认分桶边界：最后一个 10**6 只是「+∞」的哨兵，不是真实上限。
HOLD_EDGES = (0, 7, 30, 60, 90, 180, 10 ** 6)

# 卖出原因前缀桶；与 `BacktestEngine._count_exit_reasons` 的写法同源，
# 另加「到期换仓」（rotation 接上后的原因）与 unknown。
REASON_PREFIXES = ("止损", "止盈", "到期换仓", "回测结束平仓")
UNKNOWN_REASON = "unknown"

# 买入单 features 里的因子票键前缀（`vote_boll` / `vote_ma` / ...）；归因桶
# 名去掉这个前缀，`boll|+1`。
FACTOR_PREFIX = "vote_"

# `--filter-type` 的默认值：与 `backtest_pool` 同名同义，`all` = 不按类型筛。
DEFAULT_FILTER_TYPE = "all"

# 用了 `--pool-file` 时报告里的口径名（`池：pool-file（N 只）`）。
POOL_FILE_LABEL = "pool-file"

# `--out` 的 `universe.codes` 最多列几个（按字典序取前 N 个）；`pool_size`
# 不受这个上限影响，始终是完整只数。
UNIVERSE_CODE_LIMIT = 40

# 买入/卖出动作的写法：引擎只写中文，历史 JSON 里也可能有英文。
_BUY_ACTIONS = ("买入", "buy")
_SELL_ACTIONS = ("卖出", "sell")


class TradeList(list):
    """`list[dict]`，额外挂两个 FIFO 配对才有的事实。

    `pair_trades` 的契约是「返回成交列表」，但配对天然还有两件事要交代：没等到
    卖出的买入（未平仓）和没买到就卖的卖出（脏数据/口径错位）。把它们挂在列表
    上，调用方既可以直接当 list 用（`len` / 切片 / 遍历 / `json.dump`），也能读
    `.open_positions` / `.skipped_sells`，不用维护 out-param，也不用再算一遍。
    """

    def __init__(self, trades=(), open_positions=(), skipped_sells=0):
        super().__init__(trades)
        self.open_positions = list(open_positions)
        self.skipped_sells = int(skipped_sells)


class FilteredOrders(list):
    """`list[dict]`，额外记录池过滤（`--filter-type` / `--pool-file`）的账。

    过滤是**整只标的**的取舍：先按代码算出去留集合，再整体保留 / 整体剔除每只
    票的全部 order。因此 `kept_codes` / `dropped_codes` 只按代码划分，不会出现
    「买单在、卖单没了」的假未平仓。

    `filtered_out` 是被剔除的 order 条数（`filtered_buys` / `filtered_sells` 按
    买卖分列），与 `TradeList.skipped_sells`（配对阶段「卖出没有买入」）是两
    本账，故意不合并 —— 一个是口径选择，一个是数据问题。
    """

    def __init__(self, orders=(), filtered_out=0, filtered_buys=0,
                 filtered_sells=0, dropped_codes=(), kept_codes=()):
        super().__init__(orders)
        self.filtered_out = int(filtered_out)
        self.filtered_buys = int(filtered_buys)
        self.filtered_sells = int(filtered_sells)
        self.dropped_codes = list(dropped_codes)
        self.kept_codes = list(kept_codes)


# ── 小工具：脏数据一律降级，不抛异常 ────────────────────────────────────────

def _text(value) -> str:
    """转字符串并去首尾空白；None 变空串（不写 "None"）。"""
    return "" if value is None else str(value).strip()


def _num(value, default=None):
    """转 float；None / 布尔 / 不可转的值退回 default。"""
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value, default=None):
    """转 int（"12" / 12.0 / 12.7 → 12）；None / 布尔 / nan / inf 退回 default。"""
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default


def _parse_date(value) -> date | None:
    """ISO 日期（可带时间）→ date；解析不了返回 None。"""
    text = _text(value)
    if not text:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _days_between(start: date | None, end: date | None):
    """两个 date 相差的自然日；任一为 None 返回 None。"""
    if start is None or end is None:
        return None
    return (end - start).days


def _norm_code(value) -> str:
    """`600519.SH` / `sh600519` → `600519`；认不出来就原样保留（不丢单）。"""
    text = _text(value)
    if not text:
        return ""
    return instrument_kind.normalize_code(text) or text


def _side(value):
    """动作归一成 "buy" / "sell"；认不出来返回 None（该单不参与配对）。"""
    text = _text(value).lower()
    if text in _BUY_ACTIONS:
        return "buy"
    if text in _SELL_ACTIONS:
        return "sell"
    return None


def _round1(value):
    return None if value is None else round(float(value), 1)


def _round2(value):
    return None if value is None else round(float(value), 2)


def _edge_text(value) -> str:
    """分桶边界的显示文本：7.0 → `7`，36.5 → `36.5`。"""
    return f"{value:g}"


# ── 纯函数：池过滤（发生在 FIFO 配对之前） ──────────────────────────────────

def instruments(orders) -> list[str]:
    """orders 里出现过的标的代码：归一后去重，按字典序返回。

    非 dict 条目、空代码一律跳过 —— 这些 order 本来也配不成对，不该算进「这
    份报告覆盖了哪些标的」。顺序取字典序（不是首次出现序）：同一份 orders
    换个顺序跑，`universe.codes` 仍逐字节一致。
    """
    seen = set()
    for order in orders or ():
        if not isinstance(order, dict):
            continue
        code = _norm_code(order.get("code"))
        if code:
            seen.add(code)
    return sorted(seen)


def _pool_keep_codes(orders, filter_type: str, pool_codes) -> set[str]:
    """算出「整只保留」的代码集合：`--filter-type` 与 `--pool-file` 取交集。

    类型判定走 `backtest_pool.filter_by_type`（即 `is_etf_code` 的纯前缀口径，
    不查类型快照），与 `--run` 的 universe 过滤是同一套规则。
    """
    codes = instruments(orders)
    if filter_type != DEFAULT_FILTER_TYPE:
        codes = filter_by_type(codes, filter_type)      # 非法值在这里抛 ValueError
    if pool_codes is not None:
        wanted = {_norm_code(code) for code in pool_codes}
        wanted.discard("")
        codes = [code for code in codes if code in wanted]
    return set(codes)


def filter_orders(orders, filter_type: str = DEFAULT_FILTER_TYPE,
                  pool_codes=None) -> FilteredOrders:
    """按池**整只**保留或**整只**剔除 orders；必须在 `pair_trades()` 之前调。

    为什么是整只：一只标的的买单留下、卖单被筛掉，配对时就会凭空多出一笔未平
    仓（反过来是凭空多一笔「跳过卖出」）。所以这里先按代码算出去留集合
    （`_pool_keep_codes`），再让每只票的全部 order 一起走 —— 判定的输入只有
    `code`，同一只票的买卖单不可能分到两边。这是结构上的保证，不依赖遍历顺序。

    - `filter_type == "all"` 且 `pool_codes is None` → 原样返回（同一个列表的
      副本，order 对象不复制不改写），连脏数据的行为都与不传参数时一致；
    - 过滤生效时，代码不在保留集合里的 order 全部剔除（含非 dict 条目、空代码
      —— 它们不属于任何一只保留的标的），条数记进 `filtered_out` 并按买卖分列
      到 `filtered_buys` / `filtered_sells`；认不出 action 的仍计入 `filtered_out`；
    - `filter_type` 不在 `FILTER_TYPES` 里抛 `ValueError`（CLI 侧会先挡一次）。

    `pool_codes` 是 `--pool-file` 的代码（已归一或带 `.SH`/`.SZ` 都行，这里再
    归一一次）；`None` 表示没给池文件，`[]` 表示给了但空 —— 后者保留集合为空，
    所有 order 都被剔除，语义上不特殊照顾。
    """
    items = list(orders or ())
    kind = _text(filter_type) or DEFAULT_FILTER_TYPE
    if kind not in FILTER_TYPES:
        raise ValueError(
            f"filter_type 只能是 {'/'.join(FILTER_TYPES)}，收到 {filter_type!r}")

    if kind == DEFAULT_FILTER_TYPE and pool_codes is None:
        return FilteredOrders(items, kept_codes=instruments(items))

    keep = _pool_keep_codes(items, kind, pool_codes)
    kept, dropped = [], []
    for order in items:
        code = _norm_code(order.get("code")) if isinstance(order, dict) else ""
        if code and code in keep:
            kept.append(order)
        else:
            dropped.append(order)

    buys = sum(1 for order in dropped
               if isinstance(order, dict) and _side(order.get("action")) == "buy")
    sells = sum(1 for order in dropped
                if isinstance(order, dict) and _side(order.get("action")) == "sell")
    return FilteredOrders(
        kept,
        filtered_out=len(dropped),
        filtered_buys=buys,
        filtered_sells=sells,
        dropped_codes=instruments(dropped),
        kept_codes=sorted(keep),
    )


def build_universe(codes, filter_type: str = DEFAULT_FILTER_TYPE) -> dict:
    """`--out` 顶层的 `universe` 块：`{filter_type, pool_size, codes}`。

    `pool_size` 是完整只数；`codes` 只按字典序取前 `UNIVERSE_CODE_LIMIT`（40）
    个 —— 几百只票全写进 JSON 只会让产物难 diff，而「口径对不对」看前 40 个
    就够定位了。`filter_type` 是生效的类型口径（`all` / `etf` / `stock`），用了
    `--pool-file` 时也照写类型，池文件的存在由 CLI 的「池：」行与 `codes` 体现。

    参数只认**字符串代码**：误传 order dict 时 `str(dict)` 不是代码，直接忽略，
    否则 `pool_size` 会悄悄变成订单条数。
    """
    ordered = sorted({code.strip() for code in (codes or ())
                      if isinstance(code, str) and code.strip()})
    return {
        "filter_type": _text(filter_type) or DEFAULT_FILTER_TYPE,
        "pool_size": len(ordered),
        "codes": ordered[:UNIVERSE_CODE_LIMIT],
    }


def format_universe(universe, label=None) -> str:
    """生效口径单行文本：`池：all（277 只）` / `池：stock（86 只）`。

    `label` 是口径名（CLI 在用了 `--pool-file` 时传 `pool-file`），缺省取
    `universe["filter_type"]`。`pool_size` 缺失/脏值按 0 写，不抛异常。
    """
    data = universe if isinstance(universe, dict) else {}
    size = _as_int(data.get("pool_size"), 0) or 0
    name = _text(label) or _text(data.get("filter_type")) or DEFAULT_FILTER_TYPE
    return f"池：{name}（{size} 只）"


def format_filtered(filtered) -> str | None:
    """过滤账的单行文本：`过滤剔除 3 单（买 1 / 卖 2）`；没剔除任何单返回 None。

    返回 None 时调用方不打印这一行 —— 过滤生效但一只都没被筛掉（比如池文件
    恰好覆盖全部标的）时多打一行「剔除 0 单」只是噪音。
    """
    data = filtered
    total = _as_int(getattr(data, "filtered_out", 0), 0) or 0
    if total <= 0:
        return None
    buys = _as_int(getattr(data, "filtered_buys", 0), 0) or 0
    sells = _as_int(getattr(data, "filtered_sells", 0), 0) or 0
    return f"过滤剔除 {total} 单（买 {buys} / 卖 {sells}）"


# ── 纯函数：FIFO 配对 ──────────────────────────────────────────────────────

def _safe_features(value) -> dict:
    """买入单的 features → 只含 JSON 可直接序列化的标量；不是 dict 就 `{}`。

    `--run` 拿到的 orders 可能带着 numpy 标量（引擎内部算出来的），直接原样
    塞进 `--out` 会让 `json.dump` 抛 `TypeError`。这里统一转成 Python 的
    int/float/bool/str/None，认不出来的对象（自定义、Decimal 等）丢掉 ——
    归因只关心 -1/0/1，丢脏数据比让整份报告失败划算。非字符串的键同样丢掉
    （`factor_buckets` 只认 `vote_*` 字符串键）。
    """
    if not isinstance(value, dict):
        return {}
    cleaned = {}
    for key, item in value.items():
        if not isinstance(key, str):
            continue
        if isinstance(item, bool):
            cleaned[key] = item
        elif isinstance(item, numbers.Real):
            number = float(item)
            cleaned[key] = int(number) if number.is_integer() else number
        elif item is None or isinstance(item, str):
            cleaned[key] = item
    return cleaned


def _build_trade(code: str, buy: dict, sell: dict) -> dict:
    """把一对买入/卖出折成一条 trade（键顺序即契约顺序）。"""
    sell_date = _text(sell.get("date"))[:10]
    buy_price = buy["price"] or 0.0
    sell_price = _num(sell.get("price")) or 0.0

    hold_days = _as_int(sell.get("hold_days"))
    if hold_days is None:
        hold_days = _days_between(buy["day"], _parse_date(sell.get("date")))
    if hold_days is None:
        hold_days = 0
    hold_days = max(0, hold_days)

    if buy_price > 0:
        ret_pct = round((sell_price - buy_price) / buy_price * 100, 4)
    else:
        ret_pct = 0.0

    pnl = _num(sell.get("pnl"))
    if pnl is None:
        quantity = _num(sell.get("quantity"))
        if quantity is None:
            quantity = buy["quantity"] or 0.0
        pnl = (sell_price - buy_price) * quantity
    pnl = round(pnl, 2)

    reason = _text(sell.get("exit_reason") or sell.get("reason")
                   or sell.get("note"))

    return {
        "code": code,
        "buy_date": buy["date"],
        "sell_date": sell_date,
        "hold_days": hold_days,
        "buy_price": buy_price,
        "sell_price": sell_price,
        "ret_pct": ret_pct,
        "pnl": pnl,
        "reason": reason,
        "features": _safe_features(buy.get("features")),
    }


def pair_trades(orders) -> TradeList:
    """按代码 FIFO 把 orders 配成买卖对，返回 `TradeList`（`list[dict]`）。

    每条 trade：`{code, buy_date, sell_date, hold_days, buy_price, sell_price,
    ret_pct, pnl, reason, features}`（顺序固定，直接进 JSON 好 diff）。
    `features` 来自买入单（卖出单没有因子），没有就是 `{}`，不参与上面的
    任何统计，只给 `factor_buckets` 用。

    - 卖出多于买入 → 该笔跳过，`skipped_sells` 累加；
    - 买入没等到卖出 → 进 `open_positions`，`hold_days` 按 orders 里最晚日期算
      （解析不了为 None）；
    - 非 dict 的条目、认不出的 action 静默忽略（`orders` 来自历史 JSON，混进
      别的字段是常态，不该让整份报告失败）。

    已知限制：一笔卖出只平掉一笔买入，不做部分平仓拆分 —— 引擎总是整仓卖出。
    """
    queues: dict[str, deque] = {}
    trades = TradeList()
    skipped_sells = 0
    last_day: date | None = None

    for order in orders or ():
        if not isinstance(order, dict):
            continue
        side = _side(order.get("action"))
        if side is None:
            continue
        code = _norm_code(order.get("code"))
        day = _parse_date(order.get("date"))
        if day is not None and (last_day is None or day > last_day):
            last_day = day

        if side == "buy":
            queues.setdefault(code, deque()).append({
                "date": _text(order.get("date"))[:10],
                "day": day,
                "price": _num(order.get("price")) or 0.0,
                "quantity": _num(order.get("quantity")),
                # 因子跟着买入单排队：FIFO 配对到哪笔买入，就带哪笔的 features。
                "features": order.get("features"),
            })
            continue

        queue = queues.get(code)
        if not queue:
            skipped_sells += 1
            continue
        trades.append(_build_trade(code, queue.popleft(), order))

    open_positions = []
    for code, queue in queues.items():
        for buy in queue:
            open_positions.append({
                "code": code,
                "buy_date": buy["date"],
                "buy_price": buy["price"],
                "quantity": buy["quantity"],
                "hold_days": _days_between(buy["day"], last_day),
            })

    trades.open_positions = open_positions
    trades.skipped_sells = skipped_sells
    return trades


# ── 纯函数：分桶 / 原因 / 长持仓亏损 ────────────────────────────────────────

def _check_edges(edges) -> tuple[float, ...]:
    """校验分桶边界：至少两个、严格递增；否则抛 ValueError。"""
    try:
        values = tuple(float(edge) for edge in edges)
    except (TypeError, ValueError):
        raise ValueError("edges 必须是数字序列") from None
    if len(values) < 2:
        raise ValueError("edges 至少要两个边界")
    if any(right <= left for left, right in zip(values, values[1:])):
        raise ValueError(f"edges 必须严格递增，收到 {values!r}")
    return values


def _bucket_index(days, bounds) -> int | None:
    """左闭右开定位：返回桶下标；小于首个边界返回 None。"""
    if days < bounds[0]:
        return None
    for index in range(len(bounds) - 2):
        if days < bounds[index + 1]:
            return index
    return len(bounds) - 2          # 最后一桶吸收剩余（+∞）


def _win_rate(rets) -> float:
    """胜率（百分数，一位小数）：`ret_pct > 0` 算赢；无样本记 0.0。"""
    if not rets:
        return 0.0
    return round(sum(1 for ret in rets if ret > 0) / len(rets) * 100, 1)


def hold_buckets(trades, edges=HOLD_EDGES) -> list[dict]:
    """按持有天数分桶，每桶 `{label, count, win_rate, avg_ret, sum_pnl}`。

    label 左闭右开（`7` 属 `7-30`），最后一桶写 `lo+`（最后一个边界只是 +∞ 的
    哨兵）。所有桶恒定出现，空桶 count=0、其余 0.0 —— CLI 再把空桶显示成 `-`。
    """
    bounds = _check_edges(edges)
    rets: list[list[float]] = [[] for _ in range(len(bounds) - 1)]
    pnls: list[list[float]] = [[] for _ in range(len(bounds) - 1)]
    counts = [0 for _ in range(len(bounds) - 1)]

    for trade in trades or ():
        days = _as_int(trade.get("hold_days"))
        if days is None:
            continue
        index = _bucket_index(days, bounds)
        if index is None:
            continue
        counts[index] += 1
        ret = _num(trade.get("ret_pct"))
        if ret is not None:
            rets[index].append(ret)
        pnl = _num(trade.get("pnl"))
        if pnl is not None:
            pnls[index].append(pnl)

    buckets = []
    for index in range(len(bounds) - 1):
        low, high = bounds[index], bounds[index + 1]
        label = (f"{_edge_text(low)}+" if index == len(bounds) - 2
                 else f"{_edge_text(low)}-{_edge_text(high)}")
        bucket_rets = rets[index]
        buckets.append({
            "label": label,
            "count": counts[index],
            "win_rate": _win_rate(bucket_rets),
            "avg_ret": _round2(sum(bucket_rets) / len(bucket_rets)) if bucket_rets else 0.0,
            "sum_pnl": round(sum(pnls[index]), 2),
        })
    return buckets


def reason_bucket(reason) -> str:
    """原因文本 → 桶名：前缀命中 `止损/止盈/到期换仓/回测结束平仓`，否则 unknown。"""
    text = _text(reason)
    for prefix in REASON_PREFIXES:
        if text.startswith(prefix):
            return prefix
    return UNKNOWN_REASON


def by_reason(trades) -> dict:
    """按卖出原因前缀聚合：`{count, win_rate, avg_ret, avg_hold_days}`。

    五个键恒定出现（含全零的），表格不用按出现顺序重排。原因取自 trade 的
    `reason`（已按 `exit_reason` → `reason` → `note` 兜底）。
    """
    slots = {label: {"count": 0, "rets": [], "holds": []}
             for label in REASON_PREFIXES + (UNKNOWN_REASON,)}

    for trade in trades or ():
        slot = slots[reason_bucket(trade.get("reason"))]
        slot["count"] += 1
        ret = _num(trade.get("ret_pct"))
        if ret is not None:
            slot["rets"].append(ret)
        hold = _as_int(trade.get("hold_days"))
        if hold is not None:
            slot["holds"].append(hold)

    summary = {}
    for label, slot in slots.items():
        rets = slot["rets"]
        holds = slot["holds"]
        summary[label] = {
            "count": slot["count"],
            "win_rate": _win_rate(rets),
            "avg_ret": _round2(sum(rets) / len(rets)) if rets else 0.0,
            "avg_hold_days": (_round1(sum(holds) / len(holds)) if holds else 0.0),
        }
    return summary


def _vote_sign(value):
    """票向归一成 -1 / 0 / 1；`None`、布尔、字符串、越界、非整数一律 None。

    `numbers.Real` 而不是 `(int, float)`：`--run` 的 features 可能带 numpy
    标量（`np.int64(1)` 也是 Real），只认 Python 原生类型会把归因整段丢掉。
    """
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        return None
    number = float(value)
    if not math.isfinite(number) or not number.is_integer():
        return None
    sign = int(number)
    return sign if sign in (-1, 0, 1) else None


def _is_closed(trade) -> bool:
    """是否已平仓：卖出价 > 0，或者有收益数字（未平仓的 trade 两样都没有）。"""
    sell_price = _num(trade.get("sell_price"))
    if sell_price is not None and sell_price > 0:
        return True
    return _num(trade.get("ret_pct")) is not None


def factor_buckets(trades) -> dict:
    """按买入单的 `features` 里的因子票向归因。

    返回 `{"boll|+1": {"n", "win_rate", "avg_return", "median_return"}, ...}`：

    - 只统计**已平仓**成交（`_is_closed`：有卖出价或收益），没有 `features` 的
      跳过 —— 历史 orders 里买入单不一定有因子；
    - 键是 `因子|票向`：因子名取 `vote_*` 去掉前缀（`vote_kdj_macd` →
      `kdj_macd`），票向写作 `+1` / `-1` / `0`；
    - 票向不是 -1/0/1 的值（`None`、布尔、字符串、越界、非整数）跳过；键不是
      `vote_` 前缀或前缀后为空（`vote_`）也跳过；
    - 每桶：`n` 笔数、`win_rate` **0~1 的比例**（保留 4 位，`ret_pct > 0` 算
      赢、0 算输）、`avg_return` / `median_return` 百分比保留 2 位。
      注意 win_rate 的口径与 `hold_buckets` / `by_reason` 的百分数不同，
      这里按需求给比例；
    - 排序：n 降序 → 桶名升序（dict 插入序就是 JSON 输出序），所以打乱 trades
      顺序结果完全一致；空输入 / 没有可归因的票 → `{}`。
    """
    samples: dict[str, list[float]] = {}
    for trade in trades or ():
        if not isinstance(trade, dict) or not _is_closed(trade):
            continue
        ret = _num(trade.get("ret_pct"))
        if ret is None:
            continue
        features = trade.get("features")
        if not isinstance(features, dict):
            continue
        for key, value in features.items():
            if not isinstance(key, str) or not key.startswith(FACTOR_PREFIX):
                continue
            name = key[len(FACTOR_PREFIX):]
            if not name:
                continue
            sign = _vote_sign(value)
            if sign is None:
                continue
            label = f"{name}|{sign:+d}" if sign else f"{name}|0"
            samples.setdefault(label, []).append(ret)

    buckets = {}
    for label, rets in samples.items():
        buckets[label] = {
            "n": len(rets),
            "win_rate": round(sum(1 for ret in rets if ret > 0) / len(rets), 4),
            "avg_return": _round2(sum(rets) / len(rets)),
            "median_return": _round2(statistics.median(rets)),
        }
    order = sorted(buckets, key=lambda label: (-buckets[label]["n"], label))
    return {label: buckets[label] for label in order}


def long_losers(trades, min_days: int = DEFAULT_MIN_DAYS,
                limit: int = DEFAULT_LIMIT) -> list[dict]:
    """持有 ≥min_days 且 `ret_pct < 0` 的成交，按收益升序（最亏的在前）。

    `limit <= 0` 表示不截断。排序加 `(code, buy_date)` 次级键：同收益的两笔在
    不同机器/不同输入顺序下也稳定，`--out` 的 JSON 可以直接 diff。
    """
    days_floor = _as_int(min_days, DEFAULT_MIN_DAYS) or 0
    picked = []
    for trade in trades or ():
        hold = _as_int(trade.get("hold_days"))
        ret = _num(trade.get("ret_pct"))
        if hold is None or ret is None:
            continue
        if hold >= days_floor and ret < 0:
            picked.append(trade)
    picked.sort(key=lambda trade: (_num(trade.get("ret_pct")) or 0.0,
                                   _text(trade.get("code")),
                                   _text(trade.get("buy_date"))))
    cut = _as_int(limit)
    return picked[:cut] if cut and cut > 0 else picked


# ── 纯函数：汇总 ────────────────────────────────────────────────────────────

def _percentile(values, fraction: float):
    """线性插值分位数（与 numpy 的默认 linear 口径一致）；空样本返回 None。"""
    ordered = sorted(values)
    if not ordered:
        return None
    if len(ordered) == 1:
        return float(ordered[0])
    position = (len(ordered) - 1) * max(0.0, min(1.0, fraction))
    low = int(math.floor(position))
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def summarize(orders, min_days: int = DEFAULT_MIN_DAYS,
              limit: int = DEFAULT_LIMIT) -> dict:
    """`orders` → 持仓体检摘要。

    返回 `{trades, open, median_hold_days, p90_hold_days, hold_buckets,
    by_reason, long_losers}`。没有已平仓成交时中位/p90 为 None（不是 0，
    0 天会被读成「都是隔日交易」）。`min_days` / `limit` 只影响 long_losers，
    默认 60 天 / 前 10 条。
    """
    trades = pair_trades(orders)
    holds = []
    for trade in trades:
        hold = _as_int(trade.get("hold_days"))
        if hold is not None:
            holds.append(hold)

    return {
        "trades": len(trades),
        "open": len(trades.open_positions),
        "median_hold_days": _round1(statistics.median(holds)) if holds else None,
        "p90_hold_days": _round1(_percentile(holds, 0.9)) if holds else None,
        "hold_buckets": hold_buckets(trades),
        "by_reason": by_reason(trades),
        "long_losers": long_losers(trades, min_days=min_days, limit=limit),
    }


# ── 读 JSON / 拼引擎配置（纯函数，除 _read_json 外不碰 IO） ─────────────────

# `load_orders` 认的包装层：顶层 → result → data（`None` 表示 payload 自身）。
# 顺序固定，第一个带 `orders` 的容器赢；裸列表在更前面单独处理。
_ORDER_CONTAINERS = (None, "result", "data")


def _as_orders(value) -> list[dict]:
    """校验 `orders` 的值是列表、且每一笔都是对象；返回副本，否则抛 ValueError。

    `backtest_pool --orders-out` 写出的一定是 `[{...}]`，混进数字/字符串只可能
    是拿错了文件；与其静默跳过、最后打印「配对 0 笔」，不如当场指出第几条坏了。
    这是**入口层**的严格校验；`pair_trades` 对非 dict 条目仍然宽容（纯函数直接
    调用时，历史数据里的脏条目照旧跳过），两层契约互不牵连。
    """
    if not isinstance(value, list):
        raise ValueError(f"orders 是 {type(value).__name__}，不是列表")
    for index, order in enumerate(value):
        if not isinstance(order, dict):
            raise ValueError(
                f"orders 第 {index + 1} 条是 {type(order).__name__}，不是对象"
                "（每一笔都必须是 order 对象）")
    return list(value)


def load_orders(payload) -> list[dict]:
    """从回测结果对象 / orders 导出里取 orders。

    认三种形状，处理顺序固定：

    1. **裸列表** `[...]` —— `backtest_pool --orders-out` 直接写出的形状；
    2. **顶层带 `orders` 的 dict**：`{"orders": [...]}`；
    3. **包了一层的 dict**：`{"result": {"orders": ...}}` 或 `{"data": {"orders":
       ...}}`（先试 result、再试 data）。

    三种形状取到的 `orders` 都必须是列表、且每一笔都是对象（见 `_as_orders`），
    否则抛 `ValueError`（CLI 转成退出码 2）。都没有就抛 `ValueError`。`null` 和
    `[]` 必须区分：前者是文件坏了，后者是「一笔都没成交」。顶层是字符串/数字
    等（既不是列表也不是对象）也抛 ValueError。
    """
    if isinstance(payload, list):
        return _as_orders(payload)
    if isinstance(payload, dict):
        for key in _ORDER_CONTAINERS:
            container = payload if key is None else payload.get(key)
            if not isinstance(container, dict) or "orders" not in container:
                continue
            return _as_orders(container["orders"])
        raise ValueError("JSON 里没有 orders 字段（顶层 orders / result.orders / "
                         "data.orders，或者裸列表）")
    raise ValueError(f"JSON 顶层是 {type(payload).__name__}，不是对象或列表")


def _read_json(path: str):
    """读 UTF-8 JSON（兼容 Excel 导出的 BOM）；失败抛 OSError / ValueError。"""
    with open(path, "r", encoding="utf-8-sig") as fh:
        try:
            return json.load(fh)
        except json.JSONDecodeError as exc:
            raise ValueError(f"不是合法 JSON：{exc}") from exc


def build_config(codes, start: str = DEFAULT_START, end: str = DEFAULT_END,
                 cash: float = DEFAULT_CASH, top_n: int = DEFAULT_TOP_N,
                 max_stocks: int = DEFAULT_MAX_STOCKS,
                 hold_days: int = DEFAULT_HOLD_DAYS) -> dict:
    """拼 `BacktestEngine` 的 config；`hold_days > 0` 时下发 rotation。

    字段与 `backtest_pool.build_config` 保持一致（universe/区间/资金/top_n/
    risk_overrides），只多一个 `rotation`。`max_hold_days` 是引擎侧的换仓天数，
    0 表示不启用 —— 不写进 config，免得引擎把 0 当成「当天就换」。
    """
    config = {
        "universe": [str(code) for code in (codes or ())],
        "start_date": _text(start),
        "end_date": _text(end),
        "initial_cash": float(cash),
        "top_n": int(top_n),
        "risk_overrides": {"max_stocks": int(max_stocks)},
    }
    hold = _as_int(hold_days, 0) or 0
    if hold > 0:
        config["rotation"] = {"max_hold_days": hold}
    return config


# ── 人可读输出 ──────────────────────────────────────────────────────────────

def _display_width(text: str) -> int:
    """终端显示宽度：中文/全角算 2，其余算 1（只用于对齐表格）。

    与 `ab_history_replay._display_width` 同一口径，但不 import 那个 1000 行的
    模块 —— 它连着 LLM/回放依赖，本脚本只需要这 3 行。
    """
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in str(text))


def _pad(text, width: int) -> str:
    text = str(text)
    return text + " " * max(0, width - _display_width(text))


def _render_table(headers, rows) -> list[str]:
    """按显示宽度对齐的纯文本表格（返回行列表，方便测试断言）。"""
    cells = [[_one_line(cell) for cell in row] for row in rows]
    widths = [_display_width(header) for header in headers]
    for row in cells:
        for index, cell in enumerate(row[:len(widths)]):
            widths[index] = max(widths[index], _display_width(cell))

    lines = ["  ".join(_pad(header, widths[index])
                       for index, header in enumerate(headers)).rstrip(),
             "-" * (sum(widths) + 2 * (len(widths) - 1))]
    for row in cells:
        lines.append("  ".join(_pad(cell, widths[index])
                               for index, cell in enumerate(row)).rstrip())
    return lines


def _one_line(value) -> str:
    """压成单行：原因里万一带换行，表格不会散架。"""
    return " ".join(_text(value).split())


def _fmt_num(value, digits: int = 2, sign: bool = False) -> str:
    if value is None:
        return "-"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "-"
    return f"{number:+.{digits}f}" if sign else f"{number:.{digits}f}"


def _fmt_pct(value, sign: bool = True) -> str:
    """`+20.00%` / `-8.30%`；缺值或空桶写 `-`。"""
    text = _fmt_num(value, 2, sign=sign)
    return "-" if text == "-" else f"{text}%"


def _fmt_days(value) -> str:
    """持有天数：整数不带小数点，非整数保留一位；None 写 `-`。"""
    if value is None:
        return "-"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "-"
    if number.is_integer():
        return str(int(number))
    return f"{number:.1f}"


def _fmt_hold(value) -> str:
    """摘要行里的持有天数：`30 天`；缺值只写 `-`（不拖一个空单位）。"""
    text = _fmt_days(value)
    return text if text == "-" else f"{text} 天"


def _fmt_sum(value) -> str:
    """金额：`+1,234.00`；缺值写 `-`。"""
    if value is None:
        return "-"
    try:
        return f"{float(value):+,.2f}"
    except (TypeError, ValueError):
        return "-"


def _bucket_table(buckets) -> list[str]:
    rows = []
    for bucket in buckets or ():
        count = _as_int(bucket.get("count"), 0) or 0
        if count:
            rows.append([
                bucket.get("label", "-"), str(count),
                _fmt_pct(bucket.get("win_rate"), sign=False),
                _fmt_pct(bucket.get("avg_ret")),
                _fmt_sum(bucket.get("sum_pnl")),
            ])
        else:
            rows.append([bucket.get("label", "-"), "0", "-", "-", "-"])
    return _render_table(("桶", "笔数", "胜率", "均收益", "合计盈亏"), rows)


def _reason_table(summary) -> list[str]:
    rows = []
    for label, item in (summary or {}).items():
        count = _as_int(item.get("count"), 0) or 0
        if count:
            rows.append([
                label, str(count),
                _fmt_pct(item.get("win_rate"), sign=False),
                _fmt_pct(item.get("avg_ret")),
                f"{_fmt_num(item.get('avg_hold_days'), 1)} 天",
            ])
        else:
            rows.append([label, "0", "-", "-", "-"])
    return _render_table(("原因", "笔数", "胜率", "均收益", "均持有"), rows)


def _loser_table(losers) -> list[str]:
    if not losers:
        return ["没有符合条件的交易。"]
    rows = [[
        trade.get("code", "-"),
        trade.get("buy_date") or "-",
        trade.get("sell_date") or "-",
        _fmt_days(trade.get("hold_days")),
        _fmt_pct(trade.get("ret_pct")),
        trade.get("reason") or "-",
    ] for trade in losers]
    return _render_table(("代码", "买入日", "卖出日", "持有", "收益", "原因"), rows)


def _factor_table(buckets) -> list[str]:
    """因子归因表：每桶一行（`boll|+1` 原样进第一列，便于 grep / 对账）。"""
    if not buckets:
        return ["没有可归因的因子票（买入单没有 features，或票向都不合法）。"]
    rows = []
    for label, item in buckets.items():
        n = _as_int(item.get("n"), 0) or 0
        if not n:
            rows.append([label, "0", "-", "-", "-"])
            continue
        # 函数里 win_rate 是 0~1 的比例，表格沿用全篇的百分数写法。
        win = _num(item.get("win_rate"))
        rows.append([
            label, str(n),
            _fmt_pct(None if win is None else win * 100, sign=False),
            _fmt_pct(item.get("avg_return")),
            _fmt_pct(item.get("median_return")),
        ])
    return _render_table(("因子|票向", "笔数", "胜率", "均收益", "中位收益"), rows)


def format_report(summary, skipped_sells: int = 0,
                  min_days: int = DEFAULT_MIN_DAYS,
                  limit: int = DEFAULT_LIMIT,
                  by_factor=None,
                  universe=None,
                  pool_label: str | None = None,
                  filtered=None) -> list[str]:
    """把 `summarize()` 的结果排成人可读的多行文本（行列表，CLI 逐行 print）。

    `by_factor` 是 `factor_buckets()` 的结果：`None` 表示没给 `--by-factor`，
    整段不打印（保持旧输出逐行不变）；`{}` 表示给了 flag 但没有可归因的票。

    `universe` 是 `build_universe()` 的结果：`None` 表示没做池过滤，**一行都
    不加**（旧输出逐字节不变）；非 None 时首行加「池：…」口径，`filtered` 有
    剔除记录时再加一行「过滤剔除 …」。`pool_label` 覆盖口径名（用了
    `--pool-file` 时传 `pool-file`）。
    """
    summary = summary if isinstance(summary, dict) else {}
    lines = []
    if universe is not None:
        lines.append(format_universe(universe, pool_label))
        filtered_line = format_filtered(filtered)
        if filtered_line:
            lines.append(filtered_line)
    lines.extend([
        f"配对成交 {summary.get('trades', 0)} 笔 | "
        f"未平仓 {summary.get('open', 0)} 笔 | "
        f"跳过卖出 {int(skipped_sells)} 笔",
        f"持有天数 中位 {_fmt_hold(summary.get('median_hold_days'))} | "
        f"p90 {_fmt_hold(summary.get('p90_hold_days'))}",
    ])
    if not summary.get("trades"):
        lines.append("没有已平仓的成交（orders 里没有可配对的买入/卖出）。")
        return lines

    lines.extend(["", "持有天数分布"])
    lines.extend(_bucket_table(summary.get("hold_buckets")))

    lines.extend(["", "卖出原因"])
    lines.extend(_reason_table(summary.get("by_reason")))

    if by_factor is not None:
        lines.extend(["", "按因子归因"])
        lines.extend(_factor_table(by_factor))

    top = f"前 {int(limit)} 条" if int(limit) > 0 else "全部"
    lines.extend(["", f"长持仓亏损（持有 ≥{int(min_days)} 天且收益 <0，"
                      f"按收益升序，{top}）"])
    lines.extend(_loser_table(summary.get("long_losers")))
    return lines


# ── 引擎调用点 ──────────────────────────────────────────────────────────────

def _run_backtest(config: dict, task_id: str) -> dict:
    """唯一的引擎入口：延迟 import，测试在这一层打桩就不用碰 Mongo/行情库。"""
    from backend.engine.backtest import BacktestEngine

    return BacktestEngine(config).run(task_id)


# ── CLI ─────────────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.backtest_holdstats",
        description="把回测 orders 配对成买卖对，统计持仓天数分布、卖出原因和长持仓亏损。",
        epilog=("示例：python -m backend.scripts.backtest_holdstats "
                "--json result.json --min-days 90 --limit 5"),
    )
    parser.add_argument("--json", dest="json_path", default=None, metavar="PATH",
                        help=("读已有回测 JSON，两种输入形状都行：裸 orders 列表 "
                              "[...]（backtest_pool --orders-out 写出的就是它，"
                              "直接可用，不用手动包一层）或带 orders 的 dict"
                              "（顶层 orders / result.orders / data.orders）；"
                              "与 --run 二选一"))
    parser.add_argument("--run", action="store_true",
                        help="现跑一次回测再统计（需要 --codes-file）；与 --json 二选一")
    parser.add_argument("--codes-file", default=None, metavar="PATH",
                        help="代码清单（每行一个，# 开头为注释）；仅 --run 使用")
    parser.add_argument("--filter-type", default=None, metavar="TYPE",
                        help=(f"按标的类型筛池：{'/'.join(FILTER_TYPES)}"
                              f"（默认 {DEFAULT_FILTER_TYPE} = 不筛）；"
                              "在配对之前按代码整只保留 / 整只剔除"))
    parser.add_argument("--pool-file", default=None, metavar="PATH",
                        help=("池文件：每行一个代码，# 开头为注释，可带 .SH/.SZ；"
                              "与 --filter-type 都给时取交集"))
    parser.add_argument("--start", default=DEFAULT_START, metavar="YYYY-MM-DD",
                        help=f"回测起始日（默认 {DEFAULT_START}）")
    parser.add_argument("--end", default=DEFAULT_END, metavar="YYYY-MM-DD",
                        help=f"回测结束日（默认 {DEFAULT_END}）")
    parser.add_argument("--cash", type=float, default=DEFAULT_CASH,
                        help=f"初始资金（默认 {DEFAULT_CASH:.0f}）")
    parser.add_argument("--top-n", type=int, default=DEFAULT_TOP_N, metavar="N",
                        help=f"每日最多持仓只数，传给引擎 top_n（默认 {DEFAULT_TOP_N}）")
    parser.add_argument("--max-stocks", type=int, default=DEFAULT_MAX_STOCKS, metavar="N",
                        help=("风控上限，传给 risk_overrides.max_stocks"
                              f"（默认 {DEFAULT_MAX_STOCKS}）"))
    parser.add_argument("--hold-days", type=int, default=DEFAULT_HOLD_DAYS, metavar="N",
                        help=("换仓天数，下发 rotation.max_hold_days（默认 0 = 不下发）；"
                              "仅 --run 使用"))
    parser.add_argument("--min-days", type=int, default=DEFAULT_MIN_DAYS, metavar="N",
                        help=f"长持仓亏损的天数门槛（默认 {DEFAULT_MIN_DAYS}）")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, metavar="N",
                        help=f"长持仓亏损最多列几条（默认 {DEFAULT_LIMIT}，0 = 全部）")
    parser.add_argument("--by-factor", action="store_true",
                        help=("按买入单 features 的 vote_* 票向归因，"
                              "文本多一段「按因子归因」（--out 的 by_factor 才非空）"))
    parser.add_argument("--out", default=None, metavar="PATH",
                        help="把摘要、配对的成交和未平仓明细另写一份 JSON（父目录自动创建）")
    parser.add_argument("--quiet", action="store_true",
                        help="日志压到 WARNING（摘要与表格照常打印）")
    return parser


def _fail(message: str) -> int:
    """致命错误：stderr + 退出码 2（参数/文件/解析错误都走这里）。"""
    print(f"错误：{message}", file=sys.stderr)
    return 2


def _validate_args(args) -> str | None:
    """语义校验，返回错误文本；None 表示通过。

    不在 argparse 里用 `choices` / 自定义 type：那会抛 `SystemExit`，而 `main()`
    的契约是**返回**退出码，调用方（测试、脚本）拿到的应该是一个 int。
    """
    if args.json_path is not None and args.run:
        return "--json 与 --run 只能给一个"
    if args.json_path is None and not args.run:
        return "必须给 --json（读已有回测）或 --run（现跑一次）"
    if args.json_path is not None and args.codes_file is not None:
        return "--codes-file 只能和 --run 一起用"
    for label, value in (("--min-days", args.min_days),
                         ("--limit", args.limit),
                         ("--hold-days", args.hold_days)):
        if value < 0:
            return f"{label} 不能为负，收到 {value}"
    # 池过滤在 --json / --run 两种模式下都生效，所以 filter-type 的校验必须放在
    # 分叉之前（早期版本只在 --run 分支校验，--json 传脏值会被静默当成 all）。
    filter_type = _text(args.filter_type) or DEFAULT_FILTER_TYPE
    if filter_type not in FILTER_TYPES:
        return (f"--filter-type 只能是 {'/'.join(FILTER_TYPES)}，"
                f"收到 {args.filter_type!r}")

    if not args.run:
        return None

    if args.codes_file is None:
        return "--run 需要 --codes-file"
    if args.top_n < 1:
        return f"--top-n 必须 ≥ 1，收到 {args.top_n}"
    if args.max_stocks < 1:
        return f"--max-stocks 必须 ≥ 1，收到 {args.max_stocks}"
    if not args.cash > 0:
        return f"--cash 必须 > 0，收到 {args.cash!r}"
    for label, value in (("--start", args.start), ("--end", args.end)):
        text = _text(value)
        if _parse_date(text) is None or len(text) != 10:
            return f"{label} 需要 YYYY-MM-DD，收到 {value!r}"
    if _text(args.start) > _text(args.end):
        return f"--start {args.start} 晚于 --end {args.end}"
    return None


def _load_orders_from_file(path: str):
    """读文件 + 取 orders；返回 (orders, 错误文本)。错误文本为 None 表示成功。"""
    try:
        payload = _read_json(path)
    except FileNotFoundError:
        return None, f"读不了 --json {path}：文件不存在"
    except OSError as exc:
        return None, f"读不了 --json {path}：{exc.strerror or exc}"
    except ValueError as exc:
        return None, f"--json {path}：{exc}"
    try:
        return load_orders(payload), None
    except ValueError as exc:
        return None, f"--json {path}：{exc}"


def _read_pool_file(path: str):
    """读 `--pool-file`；返回 (codes, 错误文本)。错误文本为 None 表示成功。

    解析规则（每行一个、`#` 注释、utf-8-sig）与 `--codes-file` 完全一致，直接
    复用 `backtest_pool.read_codes_file`；空文件按参数错误处理 —— 直接跑下去只会
    得到一份「配对成交 0 笔」的报告，不如当场说清楚。
    """
    try:
        codes = read_codes_file(path)
    except FileNotFoundError:
        return None, f"读不了 --pool-file {path}：文件不存在"
    except OSError as exc:
        return None, f"读不了 --pool-file {path}：{exc.strerror or exc}"
    except UnicodeDecodeError:
        return None, f"读不了 --pool-file {path}：不是 UTF-8 文本"
    if not codes:
        return None, f"--pool-file {path} 里没有可用代码"
    return codes, None


def _run_for_orders(args, pool_codes=None):
    """`--run` 分支：读清单 → 拼 config → 跑引擎。返回 (orders, source, 错误, 退出码)。

    `pool_codes` 非 None 时先和 `--codes-file` 取交集再送引擎 —— 报告层还会对
    回来的 orders 再筛一次（幂等），但让引擎只跑池内的票更省时间，也避免
    universe 与报告口径对不上。
    """
    try:
        codes = read_codes_file(args.codes_file)
    except FileNotFoundError:
        return None, None, f"读不了 --codes-file {args.codes_file}：文件不存在", 2
    except OSError as exc:
        return None, None, f"读不了 --codes-file {args.codes_file}：{exc.strerror or exc}", 2
    if not codes:
        return None, None, f"--codes-file {args.codes_file} 里没有可用代码", 2

    filter_type = _text(args.filter_type) or DEFAULT_FILTER_TYPE
    try:
        codes = filter_by_type(codes, filter_type)
    except ValueError as exc:                       # 理论上已被 _validate_args 挡住
        return None, None, str(exc), 2
    if not codes:
        return None, None, f"--filter-type {filter_type} 过滤后没有可用代码", 2

    if pool_codes is not None:
        wanted = {_norm_code(code) for code in pool_codes}
        wanted.discard("")
        codes = [code for code in codes if _norm_code(code) in wanted]
        if not codes:
            return (None, None,
                    f"--codes-file {args.codes_file} 与 --pool-file {args.pool_file} "
                    f"没有交集（filter-type={filter_type}）", 2)

    config = build_config(codes, start=args.start, end=args.end,
                          cash=args.cash, top_n=args.top_n,
                          max_stocks=args.max_stocks, hold_days=args.hold_days)
    task_id = f"holdstats-{_text(args.start)}-{_text(args.end)}"

    try:
        result = _run_backtest(config, task_id)
    except Exception as exc:                        # noqa: BLE001 - 必须原样报出来
        print(f"错误：回测引擎异常（task_id={task_id}）：{exc}", file=sys.stderr)
        logger.debug("回测异常详情", exc_info=True)
        return None, None, None, 1

    if not isinstance(result, dict):
        print(f"错误：回测引擎返回了 {type(result).__name__}，不是 dict",
              file=sys.stderr)
        return None, None, None, 1
    if result.get("status") != "done":
        detail = _text(result.get("error")) or "（引擎未给出错误信息）"
        print(f"错误：回测未完成（status={result.get('status')!r}）：{detail}",
              file=sys.stderr)
        return None, None, None, 1

    orders = result.get("orders") or []
    if not isinstance(orders, list):
        print(f"错误：回测结果 orders 是 {type(orders).__name__}，不是列表",
              file=sys.stderr)
        return None, None, None, 1
    return orders, {"type": "run", "task_id": task_id, "config": config}, None, 0


def _write_out(path: str, payload: dict) -> str | None:
    """写 --out JSON；成功返回 None，失败返回错误文本。"""
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
    except OSError as exc:
        return f"写不了 --out {path}：{exc.strerror or exc}"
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

    filter_type = _text(args.filter_type) or DEFAULT_FILTER_TYPE
    pool_codes = None
    if args.pool_file is not None:
        pool_codes, problem = _read_pool_file(args.pool_file)
        if problem is not None:
            return _fail(problem)

    if args.json_path is not None:
        orders, problem = _load_orders_from_file(args.json_path)
        if problem is not None:
            return _fail(problem)
        source = {"type": "json", "path": args.json_path}
    else:
        orders, source, problem, code = _run_for_orders(args, pool_codes)
        if code:
            return code if problem is None else _fail(problem)

    # 池过滤在这里、**在 pair_trades 之前**做，而且 filter_orders 是整只标的取舍：
    # 留下来的 orders 已经是「这些票的全部买卖单」，后面的配对 / 汇总 / 明细
    # 都只看它，所以不会出现「买单留下、卖单被筛」的假未平仓。
    # 判定「用户声明了池」看的是参数**是否出现**：显式 `--filter-type all` 也打印
    # 「池：all（N 只）」，不传时则一个字都不加（旧输出逐字节不变）。
    filtering = args.filter_type is not None or pool_codes is not None
    if filtering:
        orders = filter_orders(orders, filter_type, pool_codes)
    universe = (build_universe(instruments(orders), filter_type)
                if filtering else None)

    trades = pair_trades(orders)
    summary = summarize(orders, min_days=args.min_days, limit=args.limit)
    # None = 没给 --by-factor：文本不加段、--out 里写 {}（字段恒定存在）。
    factor_report = factor_buckets(trades) if args.by_factor else None
    for line in format_report(summary, skipped_sells=trades.skipped_sells,
                              min_days=args.min_days, limit=args.limit,
                              by_factor=factor_report,
                              universe=universe,
                              pool_label=(POOL_FILE_LABEL
                                          if pool_codes is not None else None),
                              filtered=orders if filtering else None):
        print(line)
    logger.info("持仓体检完成：trades=%d open=%d skipped=%d",
                summary["trades"], summary["open"], trades.skipped_sells)

    if args.out is not None:
        payload = {
            "source": source,
            "summary": summary,
            "trades": list(trades),
            "open_positions": list(trades.open_positions),
            "skipped_sells": trades.skipped_sells,
            "by_factor": factor_report or {},
        }
        # 只有过滤生效时才加这两个键：不传新参数时 --out 与旧版逐字节一致。
        if universe is not None:
            payload["universe"] = universe
            payload["filtered_out"] = {
                "total": orders.filtered_out,
                "buys": orders.filtered_buys,
                "sells": orders.filtered_sells,
            }
        problem = _write_out(args.out, payload)
        if problem is not None:
            return _fail(problem)
        print(f"out={args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
