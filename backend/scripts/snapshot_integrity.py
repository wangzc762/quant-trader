# -*- coding: utf-8 -*-
"""冻结快照越界体检（只读）：快照里有没有混进「快照建立之后」的数据。

为什么需要
----------
``daily_bars_frozen`` 是 ``make_bars_snapshot`` 复制出来给回测钉住用的**某一
时刻**的库。按设计，实验只读它，快照里的 ``date`` 不应晚于建快照那天。
2026-11-06 实测却查出 **790 份** ``date > 2026-11-06`` 的行（195 个代码、
指数 9 份）—— 有实验进程绕过了只读约定，把新数据写进了这份「冻结」快照。
后果和快照本身要防的问题一样：同一份参数今天跑、明天跑会读到不同行，读数
无法横比，而且没人会怀疑一份叫 frozen 的集合。

本工具只做三件事：数总量、数越界行、给一句结论。它**不修数据、不建快照、
不写任何集合**，随时可以对着生产敲。

口径
----
- ``total``：``estimated_document_count()``，快照规模（元数据估算，不扫全表）；
- ``after_cutoff``：``date > cutoff`` 的文档数。**不含 cutoff 当天** ——
  快照建立当天写入的行是合法的，越界指的是「建立之后」；
- ``codes_after_cutoff``：越界行里不同 ``code`` 的个数（服务端聚合去重，
  不把 195 个代码的几十万行搬到 Python 这边）；
- ``index_after_cutoff``：越界行里指数 ``IDX000300`` 的份数，用来区分
  「个别股票补数」和「整市场数据灌进来」；
- ``max_date``：集合里最大的 ``date``；空集合为 ``None``。

退出码（沿用仓库里 ``--require-complete-bars`` 的约定）
-------------------------------------------------------
======  ==========================================================
0       干净（没有越界数据）
3       被污染（``after_cutoff > 0``）
1       数据库不可用（``get_db()`` 返回 ``None``）
2       参数错误（缺 ``--cutoff``、日期格式非法等）
======  ==========================================================

rc=3 让 CI / 看门狗能把「查出来有问题」和「工具自己崩了」分开处理。

用法::

    python -m backend.scripts.snapshot_integrity --cutoff 2026-11-06
    python -m backend.scripts.snapshot_integrity --collection daily_bars_frozen \
        --cutoff 2026-11-06 --json

``--json`` 的键序是契约的一部分（``JSON_KEYS``）：脚本按位置取字段也稳。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
import unicodedata

#: 默认体检的集合：被实验钉住的那份冻结快照。
DEFAULT_COLLECTION = "daily_bars_frozen"

#: 指数 000300 在日线集合里的代码写法；越界行里单列它，便于判断污染范围。
INDEX_CODE = "IDX000300"

#: ``--json`` 的键序（契约的一部分）。
JSON_KEYS = (
    "collection",
    "cutoff",
    "total",
    "after_cutoff",
    "codes_after_cutoff",
    "index_after_cutoff",
    "max_date",
    "clean",
)

#: 文本输出的显示宽度上限（终端列数，CJK 算 2 列）。
MAX_LINE_WIDTH = 100

EXIT_OK = 0
EXIT_UNAVAILABLE = 1
EXIT_USAGE = 2
EXIT_POLLUTED = 3

#: 严格 ``YYYY-MM-DD``：先卡格式，再交给 ``date.fromisoformat`` 验真。
#: 只靠 ``strptime`` 会放过 ``2026-1-1`` 这类非契约写法。
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class SnapshotIntegrityUsageError(Exception):
    """命令行参数错误；由 :func:`main` 转成 rc=2 的中文提示。"""


class SnapshotIntegrityParser(argparse.ArgumentParser):
    """把 argparse 的 ``error()`` 改成抛异常，让 :func:`main` 能返回 2。

    默认实现会 ``sys.exit(2)``，那样 ``main(argv) -> int`` 的约定就断了，
    测试也只能断言 ``SystemExit``；改抛异常后参数错误仍是 rc=2，中文提示由
    :func:`main` 统一打印。
    """

    def error(self, message):
        raise SnapshotIntegrityUsageError(message)


def _parse_cutoff(raw: str) -> str:
    """``--cutoff`` 的类型转换：只接受真实存在的 ``YYYY-MM-DD`` 日期。

    非法日期必须在连库**之前**拦下：``2026-02-30`` 这种字符串一旦进了
    Mongo 查询，只会得到「0 条越界」的假干净结论。
    """
    text = str(raw).strip()
    if not _DATE_RE.fullmatch(text):
        raise argparse.ArgumentTypeError(
            f"--cutoff 必须是 YYYY-MM-DD 格式的日期，收到 {raw!r}")
    try:
        dt.date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"--cutoff 不是合法日期，收到 {raw!r}") from None
    return text


def build_parser() -> argparse.ArgumentParser:
    """CLI 参数：集合、截止日期、JSON 开关，不给运维多余旋钮。"""
    parser = SnapshotIntegrityParser(
        prog="python -m backend.scripts.snapshot_integrity",
        description="检查冻结快照里有没有快照建立之后的越界数据（只读）",
    )
    parser.add_argument(
        "--collection", default=DEFAULT_COLLECTION, metavar="NAME",
        help=f"要体检的集合（默认 {DEFAULT_COLLECTION}）")
    parser.add_argument(
        "--cutoff", required=True, type=_parse_cutoff, metavar="YYYY-MM-DD",
        help="快照建立日期；date 晚于它的文档算越界（必填）")
    parser.add_argument(
        "--json", action="store_true",
        help="输出单行 JSON（键序固定，便于 jq / 脚本消费）")
    return parser


def get_db():
    """惰性取 ``backend.db.get_db()``；模块导入时不碰数据库。

    单独包一层而不是在模块顶层 ``from backend.db import get_db``：

    - 测试可以 ``patch.object(snapshot_integrity, "get_db", ...)`` 注入假库，
      完全不会触发真实 Mongo 连接；
    - 生产导入本模块（比如被测试收集、被脚本复用）也不会在建连上浪费时间，
      更不会因为环境里没有 Mongo 而让 import 失败。
    """
    from backend.db import get_db as _get_db

    return _get_db()


def _as_int(value) -> int:
    """计数转 int；None/脏值一律当 0，不让报表出现 ``None 份``。"""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _day_text(value) -> str | None:
    """把 ``date`` 归一成 ``YYYY-MM-DD`` 文本；空值返回 ``None``。

    正常库里是字符串（``save_bars`` 写 ``str(date)[:10]``），历史数据里也
    出现过 ``datetime``；``--json`` 必须可序列化，所以这里统一收口。
    """
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    text = str(value).strip()
    return text[:10] or None


def _count_codes(coll, cutoff: str) -> int:
    """越界行去重后的代码数；服务端聚合，空结果按 0。"""
    pipeline = [
        {"$match": {"date": {"$gt": cutoff}}},
        {"$group": {"_id": "$code"}},
        {"$count": "n"},
    ]
    rows = list(coll.aggregate(pipeline) or [])
    if not rows:
        return 0
    first = rows[0]
    if not isinstance(first, dict):
        return 0
    return _as_int(first.get("n"))


def _max_date(coll) -> str | None:
    """集合里最大的 ``date``；空集合返回 ``None``。

    走索引排序 + limit 1，不把整列日期拉到客户端。空集合时游标为空，
    不能对 ``next()`` 的结果直接取字段。
    """
    cursor = coll.find({}, {"date": 1}).sort("date", -1).limit(1)
    for doc in cursor:
        if not isinstance(doc, dict):
            return None
        return _day_text(doc.get("date"))
    return None


def collect(db, collection: str = DEFAULT_COLLECTION,
            cutoff: str | None = None) -> dict:
    """对给定集合做一次只读体检，返回 ``JSON_KEYS`` 形状的 dict。

    Args:
        db: ``backend.db.get_db()`` 返回的数据库对象（或测试替身）。
        collection: 集合名。
        cutoff: 快照建立日期，``YYYY-MM-DD``；``date > cutoff`` 算越界。

    Returns:
        含 ``collection/cutoff/total/after_cutoff/codes_after_cutoff/
        index_after_cutoff/max_date/clean`` 的 dict。``clean`` 只由
        ``after_cutoff == 0`` 决定。
    """
    coll = db[collection]
    total = _as_int(coll.estimated_document_count())
    after_cutoff = _as_int(coll.count_documents({"date": {"$gt": cutoff}}))
    codes_after_cutoff = _count_codes(coll, cutoff)
    index_after_cutoff = _as_int(coll.count_documents(
        {"code": INDEX_CODE, "date": {"$gt": cutoff}}))
    max_date = _max_date(coll)
    return {
        "collection": collection,
        "cutoff": cutoff,
        "total": total,
        "after_cutoff": after_cutoff,
        "codes_after_cutoff": codes_after_cutoff,
        "index_after_cutoff": index_after_cutoff,
        "max_date": max_date,
        "clean": after_cutoff == 0,
    }


def _char_width(char: str) -> int:
    """单个字符的终端宽度；全角/宽字符算 2 列（与仓库其他报表一致）。"""
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _display_width(text: str) -> int:
    """字符串的显示宽度（CJK 算 2）；不是 ``len``。"""
    return sum(_char_width(char) for char in text)


def _fit(line: str, width: int = MAX_LINE_WIDTH) -> str:
    """压成单行并保证显示宽度 ``<= width``（超宽用 ``…`` 收尾）。

    集合名由用户传入，可能很长；一行结论被撑成两行会让 ``grep`` / 看板
    解析错位。两条防线：先压掉换行/制表符，再按显示宽度截断。
    """
    text = " ".join(str(line).split())
    if _display_width(text) <= width:
        return text
    if width < 2:
        return "-"
    budget = width - 1
    kept: list[str] = []
    used = 0
    for char in text:
        size = _char_width(char)
        if used + size > budget:
            break
        kept.append(char)
        used += size
    return "".join(kept) + "…"


def format_text(stats: dict) -> str:
    """渲染 3 行中文结论；每行显示宽度 ``<= 100``。

    示例::

        集合 daily_bars_frozen｜共 701175 份｜最大日期 2026-11-19
        越界：date > 2026-11-06 共 790 份、195 个代码（其中指数 9 份）
        结论：被污染（快照建立后有数据写入）

    干净时最后一行换成 ``结论：干净（没有越界数据）``。空集合的
    ``max_date`` 显示为「无」，不编一个日期。
    """
    source = stats if isinstance(stats, dict) else {}
    collection = source.get("collection") or DEFAULT_COLLECTION
    cutoff = source.get("cutoff")
    max_date = source.get("max_date")
    max_text = max_date if isinstance(max_date, str) and max_date else "无"
    after = _as_int(source.get("after_cutoff"))
    codes = _as_int(source.get("codes_after_cutoff"))
    index = _as_int(source.get("index_after_cutoff"))

    lines = [
        f"集合 {collection}｜共 {_as_int(source.get('total'))} 份"
        f"｜最大日期 {max_text}",
        f"越界：date > {cutoff} 共 {after} 份、{codes} 个代码"
        f"（其中指数 {index} 份）",
    ]
    if after == 0:
        lines.append("结论：干净（没有越界数据）")
    else:
        lines.append("结论：被污染（快照建立后有数据写入）")
    return "\n".join(_fit(line) for line in lines)


def format_json(stats: dict) -> str:
    """单行 JSON，键序固定为 :data:`JSON_KEYS`，中文不转义。

    ``clean`` 一律由 ``after_cutoff == 0`` 现算，不信任传入的 ``clean``：
    机器可读输出里的这个布尔值必须和数字自洽，否则看板会同时看到
    「4 条越界」和 ``clean=true``。
    """
    source = stats if isinstance(stats, dict) else {}
    payload = {key: source.get(key) for key in JSON_KEYS}
    payload["clean"] = _as_int(payload.get("after_cutoff")) == 0
    return json.dumps(payload, ensure_ascii=False)


def _print_usage_hint(parser: argparse.ArgumentParser) -> None:
    """参数错误时补一行用法：只说「参数错误」运维还得去翻 --help。"""
    print(
        "用法：python -m backend.scripts.snapshot_integrity "
        "--collection <集合> --cutoff YYYY-MM-DD [--json]",
        file=sys.stderr,
    )
    # argparse 自己的 usage 也打出来，保证新增参数时提示不会过期。
    usage = parser.format_usage().strip()
    if usage:
        print(usage, file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    """入口：返回退出码（0/3/1/2），不在这里 ``sys.exit``。

    ``--help`` 仍会让 argparse 走 ``SystemExit(0)``，这里接住并转成返回值，
    保证 ``main()`` 对调用方永远是「返回 int」，测试也不必接异常。
    """
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SnapshotIntegrityUsageError as exc:
        print(f"参数错误：{exc}", file=sys.stderr)
        _print_usage_hint(parser)
        return EXIT_USAGE
    except SystemExit as exc:  # --help：argparse 已经打印完帮助
        return EXIT_OK if exc.code in (0, None) else EXIT_USAGE

    db = get_db()
    if db is None:
        # 不把「连不上库」当成「0 条越界」——那是假干净，比报错危险得多。
        print("数据库不可用")
        return EXIT_UNAVAILABLE

    stats = collect(db, args.collection, args.cutoff)
    if args.json:
        print(format_json(stats))
    else:
        print(format_text(stats))
    return EXIT_OK if stats.get("clean") else EXIT_POLLUTED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
