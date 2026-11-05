"""混源切换审计（只读）：按代码列出 `daily_bars` 的来源切换点与跳变幅度。

为什么需要它
------------
`daily_bars` 的每条文档都带 `src`（`tx` 腾讯 / `em` 东财 / `bs` BaoStock /
`sina_etf` 新浪 ETF ...），但索引只按 `(code, date)`。同一只标的的历史可能由
多个来源拼成：2026-10-26 300760 从 `tx` 切到 `em`，切换点两侧的复权基准不同，
收盘价直接跳了 3.63% —— 这段跳变会被回测当成真实收益。

之前的盘点只回答「有几只混源」，决定不了「先重建哪几只」：一只混源 0.2% 的
标的和一只混源 3.6% 的标的处置优先级完全不同。本脚本按代码给出段数、来源、
最大跳变与切换点明细（JSON），让排序有依据。

口径
----
- **段**：按日期升序后，连续同源的 bar 合并成一段 `{src, first, last, n}`；
- **切换点**：相邻两段之间一个，`date` 是新源头一根的日期，
  `prev_close` = 前段最后一根的收盘，`next_close` = 新段第一根的收盘，
  `jump_pct = (next_close - prev_close) / prev_close * 100`；
- **缺 close**：缺任意一侧（或前收为 0）时 `jump_pct = None`，不参与
  `max_jump_pct` 与排序；
- **缺 src**：归入 `"unknown"` 段 ——「来源没写」也是一种来源状态，不能当成
  前一段的延续；
- **脏日期**：`datetime` / `2026/10/26` / 带时分秒的字符串都归一成
  `YYYY-MM-DD`；认不出来的日期丢弃（无法排序，硬塞会伪造段边界）；
- **重复日期**：同一日期保留输入顺序里的**最后一条**（upsert 语义：后写的
  覆盖先写的），它的 src 与 close 一起生效；
- **max_jump_pct**：报告内切换点的 `abs(jump_pct)` 最大值。`pure` 只看段数，
  `--min-jump` 只过滤切换点明细，不会把混源标的改判成单源；
- **min-jump**：只保留 `abs(jump_pct) >= PCT` 的切换点（默认 1.0：低于 1% 的
  跳动多半是复权舍入/停牌衔接，不是口径差异）。

分层
----
`source_segments` / `switch_points` / `summarize` / `filter_switches` /
`to_csv` / `build_payload` 都是纯函数，不碰库；`load_rows` 是**唯一**的库读取
入口（一次 `find` + 按 code 分组），`backend.db.get_db` 在函数内延迟 import，
所以 `--help`、纯函数单测、参数错都不会建连。空结果不是错误：没有数据的代码
仍会出现在表里（段数 0），以免「清单里有、库里没有」被静默吞掉。

跑法
----
    python -m backend.scripts.source_mix_audit --codes-file codes.txt
    python -m backend.scripts.source_mix_audit --codes-file codes.txt --min-jump 2
    python -m backend.scripts.source_mix_audit --codes-file codes.txt \\
        --json logs/source_mix.json --csv logs/source_mix.csv --quiet

stdout 表头固定为 `code 段数 源 最大跳变% 切换点数`，最后一行是
`混源 N 只 / 单源 M 只 / 最大跳变 X%（code）`；`--quiet` 只打这一行。JSON 保留
每个通过阈值的切换点，CSV 是与 stdout 同序的按代码汇总（切换点明细放 JSON，
避免一个格子里塞多值）。JSON 不写时间戳：两次导出应当能直接 diff。

退出码：0 正常（空结果也是 0）；2 参数/文件错误、Mongo 不可用或读库失败
（统一在 stderr 打 `[fatal] ...`，不抛栈）。
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import math
import os
import re
import sys
from datetime import date, datetime

from backend.engine import bar_store
from backend.scripts.backtest_pool import read_codes_file

logger = logging.getLogger(__name__)

#: 与 `bar_store.COLL` 同源，避免这里再写一份字面量。
COLL = bar_store.COLL

#: 缺 `src` 的 bar 归入这一段。空串也算缺：`""` 不是来源名。
UNKNOWN_SRC = "unknown"

#: 默认只报告 1% 以上的跳变。低于这个量级多半是复权舍入或停牌衔接。
DEFAULT_MIN_JUMP = 1.0

#: `--csv` 的列顺序（测试钉住它）。
CSV_FIELDS = ("code", "pure", "n_segments", "sources", "max_jump_pct",
              "n_switches")

#: 唯一的投影：审计不需要 open/high/low/volume 这些大字段。
PROJECTION = {"_id": 0, "code": 1, "date": 1, "src": 1, "close": 1}

_DATE_FMT = "%Y-%m-%d"
_COMPACT_DATE_RE = re.compile(r"^\d{8}$")
_CODE_RE = re.compile(r"^\d{6}$")


# ── 纯函数：归一化 ──────────────────────────────────────────────────────────

def _norm_day(value) -> str | None:
    """把各种日期写法归一成 `YYYY-MM-DD`；认不出来返回 None。

    库里正常只存字符串（`bar_store.save_bars` 写的是 `str(date)[:10]`），但
    历史文档里出现过 `datetime`，用户手搓的测试数据里也出现过 `2026/10/26`、
    `2026-10-26 15:00:00`。这些都能确定到唯一一天，归一即可；认不出来的
    （`"not-a-date"` / 空值）返回 None 由调用方丢弃 —— 把脏日期塞进排序会
    静默改变段边界。
    """
    if isinstance(value, datetime):
        return value.strftime(_DATE_FMT)
    if isinstance(value, date):
        return value.strftime(_DATE_FMT)
    text = "" if value is None else str(value).strip()
    if not text:
        return None
    head = text[:10].replace("/", "-")
    try:
        return datetime.strptime(head, _DATE_FMT).strftime(_DATE_FMT)
    except ValueError:
        pass
    if _COMPACT_DATE_RE.match(text):
        try:
            return datetime.strptime(text, "%Y%m%d").strftime(_DATE_FMT)
        except ValueError:
            return None
    return None


def _src_of(row) -> str:
    """一行的来源：缺省/空白 → `"unknown"`；其余转字符串并去空白。"""
    value = row.get("src") if hasattr(row, "get") else None
    if value is None:
        return UNKNOWN_SRC
    text = str(value).strip()
    return text or UNKNOWN_SRC


def _number(value) -> float | None:
    """转有限浮点；`None` / 布尔 / 脏字符串 / NaN / inf 一律 None。

    布尔要单独挡掉：`float(True)` 会得到 1.0，而 `close=True` 是坏数据，
    不是「一块钱」。
    """
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _normalized_rows(rows) -> list[dict]:
    """`rows` → 按日期升序、同日去重的 `[{date, src, close}]`。

    去重按**输入顺序**保留最后一条：Mongo 的 upsert 语义就是后写覆盖先写，
    历史遗留的重复文档也应按这个口径解释。先归一日期再入字典，所以
    `datetime(2026, 10, 26)` 与 `"2026-10-26"` 会落到同一天。
    """
    by_day: dict[str, dict] = {}
    for row in rows or ():
        if not hasattr(row, "get"):
            continue
        day = _norm_day(row.get("date"))
        if day is None:
            continue
        by_day[day] = {"date": day, "src": _src_of(row),
                       "close": row.get("close")}
    return [by_day[day] for day in sorted(by_day)]


# ── 纯函数：段 / 切换点 / 摘要 ──────────────────────────────────────────────

def source_segments(rows) -> list[dict]:
    """把按日期排序后的连续同源 bar 合并成段。

    Args:
        rows: 可迭代的最小映射，至少含 `date`；`src` / `close` 可缺。

    Returns:
        `[{"src", "first", "last", "n"}]`，按日期升序。同一来源分成多段
        （例如 tx → em → tx）会出现多条 `src` 相同的记录，不合并。

    日期认不出来的行被丢弃，重复日期保留最后一条（见 `_normalized_rows`）。
    没有行、或所有行都缺日期时返回 `[]`，不抛异常。
    """
    segments: list[dict] = []
    for row in _normalized_rows(rows):
        src, day = row["src"], row["date"]
        if segments and segments[-1]["src"] == src:
            segments[-1]["last"] = day
            segments[-1]["n"] += 1
            continue
        segments.append({"src": src, "first": day, "last": day, "n": 1})
    return segments


def _jump_pct(prev_close, next_close) -> float | None:
    """`(next - prev) / prev * 100`；任一缺、或前收为 0 时 None。"""
    if prev_close is None or next_close is None:
        return None
    if prev_close == 0:
        return None
    return (next_close - prev_close) / prev_close * 100.0


def switch_points(segments, rows) -> list[dict]:
    """相邻两段之间的切换点。

    Args:
        segments: `source_segments` 的返回值（按日期升序）。
        rows: 原始行（可以乱序、含重复日期）；这里重新归一化后查边界收盘价，
            所以调用方不必先整理。

    Returns:
        `[{"date", "from_src", "to_src", "prev_close", "next_close",
        "jump_pct"}]`，顺序与段顺序一致。`date` 是新源头一根的日期；
        边界缺 close 时对应字段与 `jump_pct` 为 None（不会拿 0 顶替）。
    """
    segs = list(segments or ())
    if len(segs) < 2:
        return []
    closes = {row["date"]: _number(row.get("close"))
              for row in _normalized_rows(rows)}
    points: list[dict] = []
    for prev, nxt in zip(segs, segs[1:]):
        switch_day = nxt.get("first")
        prev_day = prev.get("last")
        prev_close = closes.get(prev_day) if prev_day is not None else None
        next_close = (closes.get(switch_day) if switch_day is not None
                      else None)
        points.append({
            "date": switch_day,
            "from_src": _src_of(prev),
            "to_src": _src_of(nxt),
            "prev_close": prev_close,
            "next_close": next_close,
            "jump_pct": _jump_pct(prev_close, next_close),
        })
    return points


def filter_switches(switches, min_jump_pct: float = DEFAULT_MIN_JUMP) -> list[dict]:
    """只保留 `abs(jump_pct) >= min_jump_pct` 的切换点。

    边界取 `>=`（含端点）：`--min-jump 3` 时正好 3.00% 的切换点要报出来。
    `jump_pct is None` 的切换点一律不报 —— 幅度未知，满足不了任何阈值，
    也不该出现在「按跳变排序」的清单里。
    """
    threshold = (DEFAULT_MIN_JUMP if min_jump_pct is None
                 else float(min_jump_pct))
    kept: list[dict] = []
    for point in switches or ():
        if not hasattr(point, "get"):
            continue
        jump = _number(point.get("jump_pct"))
        if jump is None:
            continue
        if abs(jump) >= threshold:
            kept.append(point)
    return kept


def summarize(code, segments, switches) -> dict:
    """一只标的的摘要。

    Args:
        code: 代码（原样展示，CLI 传入的已是 6 位归一形式）。
        segments: `source_segments` 的结果。
        switches: 切换点列表，**应当已经 `filter_switches` 过**；`max_jump_pct`
            只在这些切换点里取绝对值最大者，所以阈值抬高后它可能变 None。

    Returns:
        `{"code", "pure", "n_segments", "sources", "max_jump_pct",
        "switches"}`：

        - `pure`：段数 ≤ 1。没有数据也算「不构成混源」（`n_segments` 为 0，
          表里一眼能看出是没数据）；
        - `sources`：按**首次出现顺序**去重，保留迁移方向（`["tx", "em"]`
          表示 tx → em），不是字母序；
        - `max_jump_pct`：`abs(jump_pct)` 的最大值（非负），不是带符号值 ——
          报表按它降序排「先重建谁」，正负跳变同样有害；
        - `switches`：原样返回传入的列表。
    """
    segs = list(segments or ())
    points = list(switches or ())
    sources: list[str] = []
    for seg in segs:
        src = _src_of(seg)
        if src not in sources:
            sources.append(src)
    jumps = [_number(point.get("jump_pct")) for point in points
             if hasattr(point, "get")]
    jumps = [abs(jump) for jump in jumps if jump is not None]
    return {
        "code": "" if code is None else str(code).strip(),
        "pure": len(segs) <= 1,
        "n_segments": len(segs),
        "sources": sources,
        "max_jump_pct": max(jumps) if jumps else None,
        "switches": points,
    }


# ── 纯函数：排序 / CSV / JSON ───────────────────────────────────────────────

def _order(items) -> list[dict]:
    """报表顺序：`max_jump_pct` 降序（None 最后），再按 code 升序。"""
    def key(item):
        jump = item.get("max_jump_pct")
        return (jump is None,
                -(jump if jump is not None else 0.0),
                str(item.get("code") or ""))

    return sorted(items or (), key=key)


def _best_jump(items):
    """`(max_jump_pct, code)`：绝对值最大的跳变；同分取 code 小的。

    返回 None 表示没有任何可比较的跳变（全空 / 全被过滤）。
    """
    best = None
    for item in items or ():
        jump = _number(item.get("max_jump_pct"))
        if jump is None:
            continue
        code = str(item.get("code") or "")
        if best is None or jump > best[0] or (jump == best[0] and code < best[1]):
            best = (jump, code)
    return best


def to_csv(items) -> str:
    """按代码汇总的 CSV 文本（无 BOM，行尾 `\\n`，列序见 `CSV_FIELDS`）。

    与 stdout 同一张表、同一个顺序：`pure` 写 1/0（Excel 可直接筛），
    `max_jump_pct` 固定两位小数，None 写成空格子（不写 `None`），
    `sources` 用 `/` 连接。切换点明细不在这里展开 —— 一个代码多个切换点，
    塞进一个格子会变成需要二次解析的字符串；那份明细在 `--json` 里。
    """
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(CSV_FIELDS)
    for item in _order(items):
        jump = _number(item.get("max_jump_pct"))
        writer.writerow([
            str(item.get("code") or ""),
            "1" if item.get("pure") else "0",
            int(item.get("n_segments") or 0),
            "/".join(item.get("sources") or ()),
            "" if jump is None else f"{jump:.2f}",
            len(item.get("switches") or ()),
        ])
    return buf.getvalue()


def _round(value):
    """JSON 里的跳变保留 4 位小数：够用，且不会带出 3.6300000000000003。"""
    number = _number(value)
    return None if number is None else round(number, 4)


def build_payload(items, *, min_jump_pct: float = DEFAULT_MIN_JUMP,
                  codes_file: str = "") -> dict:
    """`--json` 的完整产物（纯函数，便于单测钉结构）。

    结构::

        {"min_jump_pct": 1.0, "codes_file": "...", "n_codes": 3,
         "mixed": 1, "pure": 2,
         "max": {"code": "300760", "max_jump_pct": 3.63} | None,
         "rows": [{"code", "pure", "n_segments", "sources", "max_jump_pct",
                   "n_switches", "switches": [{"date", "from_src", "to_src",
                   "prev_close", "next_close", "jump_pct"}]}]}

    `rows` 已按报表顺序排好；不写 `generated_at`，两次导出可直接 diff。
    """
    rows: list[dict] = []
    for item in _order(items):
        switches = []
        for point in item.get("switches") or ():
            if not hasattr(point, "get"):
                continue
            switches.append({
                "date": point.get("date"),
                "from_src": point.get("from_src"),
                "to_src": point.get("to_src"),
                "prev_close": _number(point.get("prev_close")),
                "next_close": _number(point.get("next_close")),
                "jump_pct": _round(point.get("jump_pct")),
            })
        rows.append({
            "code": str(item.get("code") or ""),
            "pure": bool(item.get("pure")),
            "n_segments": int(item.get("n_segments") or 0),
            "sources": list(item.get("sources") or ()),
            "max_jump_pct": _round(item.get("max_jump_pct")),
            "n_switches": len(switches),
            "switches": switches,
        })
    mixed = sum(1 for row in rows if not row["pure"])
    best = _best_jump(rows)
    return {
        "min_jump_pct": float(min_jump_pct),
        "codes_file": str(codes_file or ""),
        "n_codes": len(rows),
        "mixed": mixed,
        "pure": len(rows) - mixed,
        "max": (None if best is None
                else {"code": best[1], "max_jump_pct": best[0]}),
        "rows": rows,
    }


# ── 唯一的库读取入口 ────────────────────────────────────────────────────────

def load_rows(codes, coll=None) -> dict[str, list[dict]]:
    """一次 `find` 取回所有代码的日线，并按 code 分组。

    Args:
        codes: 代码序列（CLI 传入的已是 6 位归一形式；这里只去空/去重，
            不改写 —— 查询条件必须与调用方看到的代码一致）。
        coll: 测试注入的集合对象；None 时走 `backend.db.get_db()`。

    Returns:
        `{code: [doc, ...]}`，**每个请求的代码都会出现**：库里没有的映射到
        空列表。空结果不是错误 —— 调用方据此在表里打「段数 0」，而不是
        猜「查询失败」还是「真的没有」。

    Raises:
        RuntimeError: Mongo 不可用（`get_db()` 返回 None）或 `find` 抛异常。
            CLI 统一转成 `[fatal] ...` + 退出码 2。

    这是本模块唯一碰库的函数；`backend.db` 在函数内延迟 import，所以
    `--help` / 纯函数单测 / 参数错都不会触发 pymongo 建连。
    """
    ordered: list[str] = []
    seen: set[str] = set()
    for raw in codes or ():
        code = str(raw or "").strip()
        if not code or code in seen:
            continue
        seen.add(code)
        ordered.append(code)
    if not ordered:
        return {}

    if coll is None:
        from backend.db import get_db
        db = get_db()
        if db is None:
            raise RuntimeError(
                f"Mongo 不可用（get_db() 返回 None），取不到 {COLL}")
        coll = db[COLL]

    query = {"code": {"$in": ordered}}
    try:
        docs = list(coll.find(query, PROJECTION))
    except Exception as exc:                       # noqa: BLE001 - 统一成读取失败
        raise RuntimeError(f"读取 {COLL} 失败：{exc}") from exc

    grouped: dict[str, list[dict]] = {code: [] for code in ordered}
    for doc in docs or ():
        if not isinstance(doc, dict):
            continue
        code = str(doc.get("code") or "").strip()
        if code in grouped:
            grouped[code].append(doc)
    return grouped


# ── CLI ─────────────────────────────────────────────────────────────────────

class _ArgError(Exception):
    """argparse 的错误出口：让 `main()` 返回 2，而不是抛 `SystemExit`。"""


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise _ArgError(message)


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="python -m backend.scripts.source_mix_audit",
        description="混源切换审计（只读）：按代码列出 daily_bars 的来源切换点"
                    "与跳变幅度，按最大跳变降序排「先重建哪几只」。",
        epilog="示例：python -m backend.scripts.source_mix_audit "
               "--codes-file codes.txt --min-jump 2 --json mix.json",
    )
    parser.add_argument(
        "--codes-file", required=True, metavar="PATH",
        help="代码清单，每行一个（空行与 # 注释跳过；复用 "
             "backtest_pool.read_codes_file）")
    parser.add_argument(
        "--min-jump", type=float, default=DEFAULT_MIN_JUMP, metavar="PCT",
        help=f"只报告 abs(jump_pct) >= PCT 的切换点（默认 {DEFAULT_MIN_JUMP}）")
    parser.add_argument(
        "--json", default="", metavar="PATH",
        help="把报告结果（含每个通过阈值的切换点）写成 JSON")
    parser.add_argument(
        "--csv", default="", metavar="PATH",
        help="把按代码汇总写成 CSV（列序 "
             f"{','.join(CSV_FIELDS)}）")
    parser.add_argument(
        "--quiet", action="store_true", help="只打最后一行汇总")
    return parser


def _one_line(text: str) -> str:
    """压成一行：异常信息里的换行会把 stderr 的「一行中文」冲散。"""
    return " ".join(str(text).split())


def _fatal(message: str) -> int:
    """致命错误统一走这里：stderr 一行 `[fatal] ...`，返回 2，不抛栈。"""
    print(f"[fatal] {_one_line(message)}", file=sys.stderr)
    return 2


def _path_problem(path: str) -> str | None:
    """输出路径预检：目录存在、且目标不是目录本身。"""
    target = os.path.abspath(path)
    if os.path.isdir(target):
        return f"输出路径指向的是目录：{path}"
    parent = os.path.dirname(target) or "."
    if not os.path.isdir(parent):
        return f"输出目录不存在：{parent}"
    return None


def _write_json(path: str, payload: dict) -> None:
    """写 UTF-8 JSON（无 BOM、行尾 `\\n`，Windows 上不会被翻成 CRLF）。"""
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def _write_csv(path: str, text: str) -> None:
    """写 UTF-8 CSV（`to_csv` 已经用 `\\n`，这里禁止平台换行翻译）。"""
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)


def _norm_code(raw) -> str | None:
    """`600519.SH` → `600519`；`858`（Excel 吃掉前导零）→ `000858`。

    与 `backtest_pool._norm_code` 同一套规则：只接受补零后恰好 6 位数字。
    7 位以上或含字母的一律 None —— 静默截断会让审计跑在另一只票上。
    """
    text = str(raw or "").strip().split(".", 1)[0].strip()
    if text.isdigit() and len(text) < 6:
        text = text.zfill(6)
    return text if _CODE_RE.match(text) else None


def _normalize_codes(values) -> tuple[list[str], list[str]]:
    """清洗代码：去重保序，返回 `(合法, 非法)`；非法的不静默丢弃。"""
    valid: list[str] = []
    invalid: list[str] = []
    seen: set[str] = set()
    for raw in values or ():
        text = str(raw or "").strip()
        if not text or text.startswith("#"):
            continue
        code = _norm_code(text)
        if code is None:
            if text not in invalid:
                invalid.append(text)
            continue
        if code in seen:
            continue
        seen.add(code)
        valid.append(code)
    return valid, invalid


def _table_lines(items) -> list[str]:
    """stdout 表体：表头 + 每只一行（`--quiet` 不用它）。"""
    lines = ["code 段数 源 最大跳变% 切换点数"]
    for item in items:
        sources = "/".join(item.get("sources") or ()) or "-"
        jump = _number(item.get("max_jump_pct"))
        jump_text = "-" if jump is None else f"{jump:.2f}"
        lines.append(
            f"{item.get('code') or ''} {int(item.get('n_segments') or 0)} "
            f"{sources} {jump_text} {len(item.get('switches') or ())}")
    return lines


def _summary_line(items) -> str:
    """最后一行：`混源 N 只 / 单源 M 只 / 最大跳变 X%（code）`。"""
    rows = list(items or ())
    mixed = sum(1 for item in rows if not item.get("pure"))
    best = _best_jump(rows)
    tail = ("最大跳变 -" if best is None
            else f"最大跳变 {best[0]:.2f}%（{best[1]}）")
    return f"混源 {mixed} 只 / 单源 {len(rows) - mixed} 只 / {tail}"


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：返回退出码（0 成功 / 2 参数、文件、连接或读库失败）。"""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except _ArgError as exc:
        return _fatal(f"参数错误：{exc}")

    codes_path = (args.codes_file or "").strip()
    if not codes_path:
        return _fatal("参数错误：--codes-file 不能为空")

    min_jump = args.min_jump
    if min_jump is None or not math.isfinite(min_jump) or min_jump < 0:
        return _fatal(f"参数错误：--min-jump 必须是非负有限数，收到 {min_jump}")

    json_path = (args.json or "").strip()
    csv_path = (args.csv or "").strip()
    for path, flag in ((json_path, "--json"), (csv_path, "--csv")):
        if not path:
            continue
        problem = _path_problem(path)
        if problem:
            return _fatal(f"参数错误：{flag} {problem}")

    # 先读清单再建连：清单错误时连 pymongo 都不该 import。
    try:
        raw = read_codes_file(codes_path)
    except (OSError, UnicodeDecodeError) as exc:
        return _fatal(f"读不了 --codes-file {codes_path}：{exc}")
    codes, invalid = _normalize_codes(raw)
    if invalid:
        logger.warning("跳过 %d 个非法代码（需要 6 位数字，可带 .SH/.SZ）：%s",
                       len(invalid), invalid[:5])
    if not codes:
        return _fatal(
            f"{codes_path} 里没有任何有效代码（需要 6 位数字，可带 .SH/.SZ）")

    logging.basicConfig(level=logging.WARNING if args.quiet else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    try:
        grouped = load_rows(codes)
    except Exception as exc:                       # noqa: BLE001 - 取数失败统一退出 2
        return _fatal(f"取数失败：{type(exc).__name__}: {exc}")

    items = []
    for code in codes:
        rows = grouped.get(code) or []
        segments = source_segments(rows)
        switches = filter_switches(switch_points(segments, rows), min_jump)
        items.append(summarize(code, segments, switches))
    items = _order(items)

    # 先落盘再打表：写失败时 stdout 保持干净，不会出现「报表有了、文件没写」。
    if json_path:
        try:
            _write_json(json_path, build_payload(
                items, min_jump_pct=min_jump, codes_file=codes_path))
        except OSError as exc:
            return _fatal(f"写不了 --json {json_path}：{exc}")
    if csv_path:
        try:
            _write_csv(csv_path, to_csv(items))
        except OSError as exc:
            return _fatal(f"写不了 --csv {csv_path}：{exc}")

    if args.quiet:
        print(_summary_line(items))
    else:
        print("\n".join(_table_lines(items)))
        print()
        print(_summary_line(items))

    if json_path:
        logger.info("JSON 已写入 %s", json_path)
    if csv_path:
        logger.info("CSV 已写入 %s", csv_path)
    logger.info("混源切换审计完成：%d 只（最小报告跳变 %.2f%%）",
                len(items), min_jump)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
