"""按「个股 / ETF」把一份标的池拆成两份 codes 文件。

为什么需要它
------------
回测池是纯文本（一行一个代码，`#` 起注释），本身不带「这是 ETF 还是个股」的
类型字段；`backtest_pool.py --filter-type` 又只认库里的 `stock_meta.type`。
要验证「ETF 与个股的技术分 IC 符号相反」有没有经济意义，得先把同一个池子
（例如服务器上的 `/app/data/pool_777.txt`：776 个代码，约 47% 是 ETF）拆成
「纯股票」「纯 ETF」两份，再用同一套参数各跑一遍 —— 否则「符号相反」可能只是
两类资产在同一个组合里互相抵消出来的假象。

本脚本只做这一件事：读文本 → 按代码前缀分类 → 写两份文本 + 打一张计数表。
不连库、不联网、不 import 回测脚本。

口径
----
类型判定的唯一来源是 `backend.engine.instrument_kind.is_etf_code(code)`（前缀法：
沪市 50/51/52/56/57/58、深市 15/16/18）。刻意**不** import
`backend.scripts.factor_ic`：那会把 pandas 等回测依赖拖进一个只需要文本处理的
小工具里。`instrument_kind` 自己只 import `re`，可以在模块顶层直接 import。

这套前缀是「基金」而不是严格「ETF」的口径，跨组比较时要记得：

- `50xxxx` 里既有 ETF（510/511/512/513/515/516/517/518…），也有 LOF 与老封闭式
  基金（500/501/502），还有 508xxx 的公募 REITs；
- `58xxxx` 里 588xxx 是科创板 ETF，另有历史上的 580xxx 权证（已退市）；
- `15xxxx` 里 159xxx 是深市 ETF，150xxx 是已退场的分级基金子份额；
- `16xxxx` 是深市 LOF / 封闭式基金，`18xxxx` 含深市 REITs（180xxx）与老封闭式
  基金。

也就是说 `etf` 组里混着少量非 ETF 的基金份额。这是沿用 `instrument_kind`
「宁可粗不错配」的口径，不在这里另立一套更细的前缀表 —— 两套口径一旦分叉，
`factor_ic --group-by kind` 与本脚本就会给出互相矛盾的分组，两份结论没法对照。

判定函数抛异常（注入的假函数炸了 / 代码对象奇怪）一律按**个股**处理并计数：
一只代码判不出来不该让整批失败。判不出来的代码同样落 `stock`，于是 `stock`
是「非 ETF 的兜底桶」而不是严格的「个股」—— 这与 `factor_ic.classify_code`
的行为一致。

跑法
----
    python -m backend.scripts.pool_by_kind --source /app/data/pool_777.txt \\
        --out-dir /app/data --prefix pool_777
    python -m backend.scripts.pool_by_kind --source pool_777.txt \\
        --out-dir /tmp/out --json split.json --dry-run

第一条写 `pool_777_stock.txt` / `pool_777_etf.txt`（可直接喂
`backtest_pool.py --codes`），并在终端打一张 `pool / codes / share` 的表。

退出码：0 正常；1 读不到源文件 / 池子为空 / 写不了文件；2 参数用法错误
（argparse）。

分层
----
- 纯函数（不碰文件系统，单测直接调）：`read_codes`（只读输入）、`split_codes`、
  `format_report`；
- 落盘只有 `write_pools` 与 `_write_json` 两处，测试用 `tempfile` 即可完全隔离；
- `main` 只做参数解析 / 错误收口 / 打印，错误一律 `[error]` + 退出码 1，不抛栈。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Iterable

from backend.engine.instrument_kind import is_etf_code

#: 默认输出前缀，得到 `pool_stock.txt` / `pool_etf.txt`。
DEFAULT_PREFIX = "pool"

STOCK_SUFFIX = "_stock.txt"
ETF_SUFFIX = "_etf.txt"

#: 报告表头与对齐方式：池名左对齐，只数 / 占比右对齐（数字按位对齐才好比较）。
REPORT_HEADER = ("pool", "codes", "share")
REPORT_ALIGN = ("l", "r", "r")


# ── 纯函数：读池 / 分类 / 报告 ──────────────────────────────────────────────

def read_codes(path: str) -> list[str]:
    """读标的池文本，返回去重后的代码列表（保序）。

    逐行处理，规则与 `backtest_pool.read_codes_file` 对齐：

    - `#` 及其之后的内容整段丢弃（支持 `600000  # 招商银行` 这种行尾注释）；
    - 去首尾空白，空行 / 只有注释的行跳过；
    - 统一转**大写**（`sh600519` → `SH600519`，`000001.sz` → `000001.SZ`）；
    - 按首次出现去重并保序：同一只代码在池子里出现两次只留第一处的位置，
      下游写出的文件不会再出现重复行。

    编码用 `utf-8-sig`：Excel 导出的清单常带 BOM，用裸 `utf-8` 读会把 BOM 粘在
    第一只代码上（`\\ufeff600000`），后续既去不了重、也判不出类型。

    **不**校验代码格式：判不出类型的（不足 6 位、带奇怪后缀）交给
    `is_etf_code` 判成 `False`，于是按个股处理 —— 与 `factor_ic` 的兜底一致。
    文件不存在 / 不可读时 `OSError` 原样抛出，由 `main` 转成退出码 1。
    """
    codes: list[str] = []
    seen: set[str] = set()
    with open(path, "r", encoding="utf-8-sig") as fh:
        for line in fh:
            text = line.split("#", 1)[0].strip().upper()
            if not text or text in seen:
                continue
            seen.add(text)
            codes.append(text)
    return codes


def split_codes(codes: Iterable[str],
                is_etf: Callable[[str], bool] | None = None) -> dict:
    """把代码分成 `stock` / `etf` / `empty` 三桶，返回 `{桶: [代码], "errors": n}`。

    - `is_etf` 可注入（默认 `instrument_kind.is_etf_code`），测试用假函数即可
      完全不依赖前缀表；
    - 每只代码先去首尾空白：空串（`None` 也算）落 `empty` —— 正常流程里
      `read_codes` 已经把空行挡在外面，这一桶是纯防御，用来暴露脏输入；
    - **不做**大小写归一、也不去重：那是 `read_codes` 的职责，本函数只分类，
      输入什么顺序输出什么顺序（两个桶各自保序），调用方拼起来仍可还原原序；
    - 判定函数抛任何 `Exception` → 该代码按 `stock` 处理，`errors` 加一。
      不吞 `BaseException`：`KeyboardInterrupt` / `SystemExit` 必须照常穿透。

    `errors` 是额外的键（题目要求的三个桶之外），只用于报告尾注：它统计的是
    「判定失败、被迫按个股算」的只数，不是第四类资产，因此**不**进表格的
    `pool` 列（否则 share 会重复计数）。
    """
    classifier = is_etf if is_etf is not None else is_etf_code
    buckets: dict[str, list[str]] = {"stock": [], "etf": [], "empty": []}
    errors = 0
    for raw in codes or ():
        text = "" if raw is None else str(raw).strip()
        if not text:
            buckets["empty"].append(text)
            continue
        try:
            is_etf_item = bool(classifier(text))
        except Exception:                      # noqa: BLE001 - 判定失败按个股兜底
            errors += 1
            is_etf_item = False
        buckets["etf" if is_etf_item else "stock"].append(text)
    return {**buckets, "errors": errors}


def _pool_paths(out_dir: str, prefix: str = DEFAULT_PREFIX) -> dict[str, str]:
    """`out_dir` + `prefix` → `{"stock": 路径, "etf": 路径}`（不建目录、不写盘）。

    干跑（`--dry-run`）与真正写盘共用这一处拼路径，两边的「会写到哪」永远一致。
    """
    base = str(out_dir or ".")
    name = str(prefix or DEFAULT_PREFIX)
    return {"stock": os.path.join(base, name + STOCK_SUFFIX),
            "etf": os.path.join(base, name + ETF_SUFFIX)}


def write_pools(split: dict, out_dir: str, prefix: str = DEFAULT_PREFIX) -> dict[str, str]:
    """把 `stock` / `etf` 两桶写成 `{prefix}_stock.txt` / `{prefix}_etf.txt`。

    - 目录不存在则创建（`exist_ok=True`，已存在不算错）；
    - 每行一个代码、UTF-8、**LF**、结尾换行：`newline="\\n"` 是刻意的，Windows
      默认会写 CRLF，同一份清单在两台机器上 diff 就满屏差异；
    - 桶为空时写出 0 字节文件（没有代码就没有行，不塞空注释行）：文件存在本身
      就是「这一类这次一只都没有」的证据，比缺文件更好排查；
    - 返回 `{"stock": 路径, "etf": 路径}`，与 `_pool_paths` 一致，便于调用方与
      JSON 复用。写失败时 `OSError` 原样抛出，由 `main` 转成退出码 1。
    """
    paths = _pool_paths(out_dir, prefix)
    data = split if isinstance(split, dict) else {}
    os.makedirs(out_dir, exist_ok=True)
    for kind, path in paths.items():
        text = "".join(f"{code}\n" for code in (data.get(kind) or ()))
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
    return paths


def _count(value) -> int:
    """计数：None / 脏值一律 0，负数也归 0（一张表不能因为一个坏值整张崩）。"""
    try:
        number = int(float(str(value).strip()))
    except (TypeError, ValueError, OverflowError):
        return 0
    return number if number > 0 else 0


def _share(count: int, total: int) -> str:
    """占比：百分比一位小数；总数 0 时写 `0.0%`（不除零，也不凭空写 100%）。"""
    if total <= 0:
        return "0.0%"
    return f"{100.0 * count / total:.1f}%"


def _render_table(header, rows) -> str:
    """定宽 ASCII 表：列宽取表头与全部单元格的最大宽度，列间空两格。

    分隔行用 `-`，每个单元格各自补齐到列宽 —— 因此每行的**长度完全相同**，
    `grep` / 肉眼 / 测试都能按固定列位对齐。
    """
    grid = [tuple(str(cell) for cell in header)] + [tuple(str(c) for c in row)
                                                    for row in rows]
    widths = [max(len(row[i]) for row in grid) for i in range(len(header))]

    def line(row) -> str:
        cells = [cell.rjust(widths[i]) if REPORT_ALIGN[i] == "r"
                 else cell.ljust(widths[i]) for i, cell in enumerate(row)]
        return "  ".join(cells)

    out = [line(grid[0]), "  ".join("-" * width for width in widths)]
    out.extend(line(row) for row in grid[1:])
    return "\n".join(out)


def _summarize(split: dict) -> dict:
    """`split_codes` 的三桶 → 报告与 JSON 共用的计数字典（键序即表格行序）。

    `all` = 三桶之和（`read_codes` 已挡掉空行，正常就等于 `stock + etf`）；
    `errors` 是 `stock` 里的子集，只用于尾注，不参与 `all` 的求和。
    """
    data = split if isinstance(split, dict) else {}
    stock = list(data.get("stock") or ())
    etf = list(data.get("etf") or ())
    empty = list(data.get("empty") or ())
    return {
        "all": len(stock) + len(etf) + len(empty),
        "stock": len(stock),
        "etf": len(etf),
        "empty": len(empty),
        "errors": _count(data.get("errors")),
    }


def format_report(summary: dict) -> str:
    """把计数字典排成 `pool / codes / share` 的定宽 ASCII 表。

    行序固定 `all`、`stock`、`etf`、`empty`（`empty` 常态为 0，照样打印：
    「这一类这次没有」比省略更能说明问题，也与 `empty` 这个防御桶的设计对应）。

    `share` 一位小数：`stock` / `etf` / `empty` 相对 `all`，`all` 恒为
    `100.0%`（`all` 为 0 时全表写 `0.0%`，不除零）。`errors > 0` 时表后补一行
    ASCII 尾注 —— 它统计的是「判定失败改按个股算」的只数，与 `stock` 重叠，
    所以不做成表格行（否则 share 列会被重复计数）。

    入参接受 `all` 或 `total` 作为总数键，缺键 / 坏值一律按 0：报告是给人看的
    最后一步，不该因为上游少个键就抛异常。
    """
    data = summary if isinstance(summary, dict) else {}
    total = _count(data.get("all") if data.get("all") is not None
                   else data.get("total"))
    rows = [
        ("all", total),
        ("stock", _count(data.get("stock"))),
        ("etf", _count(data.get("etf"))),
        ("empty", _count(data.get("empty"))),
    ]
    text = _render_table(
        REPORT_HEADER,
        [(name, str(number), _share(number, total)) for name, number in rows])
    errors = _count(data.get("errors"))
    if errors:
        text += (f"\nnote: {errors} codes fell back to stock "
                 "(the classifier raised)")
    return text


# ── 落盘 ────────────────────────────────────────────────────────────────────

def _write_json(path: str, payload) -> None:
    """写统计 JSON：UTF-8、缩进 2、末尾换行（键序按 `main` 里的插入序）。"""
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


# ── CLI ─────────────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.pool_by_kind",
        description="按代码前缀把标的池拆成「纯股票」「纯 ETF」两份 codes 文件。",
        epilog=("示例：python -m backend.scripts.pool_by_kind "
                "--source /app/data/pool_777.txt --out-dir /app/data "
                "--prefix pool_777"),
    )
    parser.add_argument(
        "--source", required=True, metavar="PATH",
        help="源池文件（一行一个代码；# 及其之后为注释，空行跳过）")
    parser.add_argument(
        "--out-dir", required=True, metavar="PATH",
        help="输出目录（不存在则创建）：写 {prefix}_stock.txt 与 {prefix}_etf.txt")
    parser.add_argument(
        "--prefix", default=DEFAULT_PREFIX, metavar="TEXT",
        help=f"输出文件名前缀（默认 {DEFAULT_PREFIX}）")
    parser.add_argument(
        "--json", default=None, metavar="PATH",
        help="可选：把拆分统计写成 JSON（source/prefix/total/stock/etf/两个路径）")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="只打印报告，不写任何文件（--json 也不写）")
    return parser


def _error(message: str) -> int:
    """致命错误：stderr 打一行 `[error] ...`，返回退出码 1（不抛栈）。"""
    print(f"[error] {message}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    """读池 → 分类 → 写文件 / 打报告。返回退出码，不抛异常。

    顺序固定：先读源文件（读不到 / 空池都是 1）→ 再分类 → 干跑只打印 →
    否则写两份 codes（可再加 JSON）→ 最后打印报告与路径。

    先读后写保证「源文件不存在」时不会留下半个输出目录；`--dry-run` 连目录都不
    建（`_pool_paths` 只拼路径），所以它可以在只读目录上跑。
    """
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse 自己已经打过 usage：--help 是 0，缺必填 / 类型错误是 2。
        return 0 if not exc.code else 2

    prefix = str(args.prefix or "").strip()
    if not prefix:
        return _error("--prefix 不能为空（否则会写出 _stock.txt 这种无名文件）")

    source = str(args.source)
    try:
        codes = read_codes(source)
    except (OSError, UnicodeDecodeError) as exc:
        return _error(f"读不了 --source {source}：{exc}")
    if not codes:
        return _error(f"池子为空：{source} 里没有任何代码（只有空行或注释？）")

    split = split_codes(codes)
    summary = _summarize(split)
    out_dir = os.path.abspath(str(args.out_dir))
    paths = _pool_paths(out_dir, prefix)

    if args.dry_run:
        print(format_report(summary))
        print(f"dry-run：没有写任何文件（会写 stock -> {paths['stock']}"
              f"、etf -> {paths['etf']}）")
        return 0

    try:
        paths = write_pools(split, out_dir, prefix=prefix)
    except OSError as exc:
        return _error(f"写不了 --out-dir {out_dir}：{exc}")

    if args.json:
        payload = {
            "source": os.path.abspath(source),
            "prefix": prefix,
            "total": summary["all"],
            "stock": summary["stock"],
            "etf": summary["etf"],
            "stock_codes_path": paths["stock"],
            "etf_codes_path": paths["etf"],
        }
        try:
            _write_json(args.json, payload)
        except OSError as exc:
            return _error(f"写不了 --json {args.json}：{exc}")

    print(format_report(summary))
    print("")
    print(f"stock {summary['stock']} -> {paths['stock']}")
    print(f"etf   {summary['etf']} -> {paths['etf']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
