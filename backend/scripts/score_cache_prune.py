"""评分缓存命名空间审计与清理（默认只读；真删必须显式 ``--delete-stale``）。

为什么需要它
------------
``backend/engine/score_cache.py`` 把「代码 × 日期 → 评分」写进 Mongo 的
``score_cache`` 集合，命名空间形如::

    daily_bars_frozen:ba71fdf25724:bo1:700385-2026-11-06

四段分别是 **K 线集合名 : 全局权重签名 : 取数口径 : 数据指纹**。数据指纹
（``data_fingerprint()`` = ``<文档数>-<最大日期>``）是 2026-11 才加进名字里的：
在那之前写下的命名空间只有前三段，数据一变（补了几根 K 线、换了快照）名字
一个字都不变，而数据指纹一变它们就永远命中不到 —— 这些条目只是白占空间。
现场实测 8 个命名空间、约 210 万份文档，其中一个 69.3 万份的旧键已经作废。

本脚本只做两件事：

1. 把集合里**所有**命名空间列出来（文档数、样本指纹、相对当前默认命名空间的
   状态），让人一眼看出谁在占地方；
2. 加 ``--delete-stale`` 时，只删 ``state == "stale"`` 的命名空间。

三态与删除边界
--------------
- ``current``：名字等于 ``default_namespace()``。**永远不在删除候选里**。
- ``stale``：带指纹（文档里的 ``fingerprint`` 字段，或名字里的指纹段）且不等于
  当前 ``data_fingerprint()``。名字都不对了，缓存不可能再命中；删掉只是以后
  重算，不会让读数变错。
- ``unknown``：没有指纹段，或取不到当前数据指纹（库不可达 / 集合为空）。**默认
  不删**：改造前写的老条目很可能就是当前数据算的，仅凭「没有字段」就删是拿
  可复现性赌博；取不到当前指纹时更是无从比较。

所以 ``--delete-stale`` 只解决「确定作废」的那部分；只要还有 ``unknown``，
退出码就是 3，提示人工判断 —— 这个板本工具不替人拍。

只读优先
--------
不带 ``--delete-stale`` 时**一次写操作都没有**（连索引都不建）。所有对 Mongo 的
调用都收敛到两个模块级函数：``load_namespaces``（取数）与 ``delete_namespace``
（删除）；单测 ``patch.object`` 掉它们即可，不必连库。

连接与集合名
------------
复用 ``backend.db.get_db()`` 与 ``score_cache.COLLECTION_NAME``（与
``ScoreCache._coll`` 同一条路），不另造连接；``--collection`` 只换集合名，
默认仍是 ``score_cache``。

输出
----
- 文本：每行 ≤ ``MAX_WIDTH``（100）显示列，中文按 2 列计，超长截断并加 ``…``；
- ``--json``：顶层键序固定 ``collection`` / ``current_namespace`` /
  ``data_fingerprint`` / ``namespaces`` / ``summary``；真删时在 ``summary``
  之后追加 ``deleted``（``namespaces`` / ``documents``）。

``namespaces`` 是**删除前**的扫描结果，``summary`` 也描述删除前；``deleted``
只记本次真删掉多少，删除后的复查只用于文本输出。

退出码
------
0 成功（含「没有可清理的」）；3 加了 ``--delete-stale`` 但仍有 ``unknown``
命名空间；2 参数错误（含 ``--collection`` 取值非法）；1 运行期异常
（stderr 以「错误：」开头）。

跑法
----
    python -m backend.scripts.score_cache_prune
    python -m backend.scripts.score_cache_prune --json
    python -m backend.scripts.score_cache_prune --delete-stale --json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata

# 与 `score_cache.COLLECTION_NAME` 一致；真正取值时仍优先读那个模块（见
# `default_collection`），这里只是连不上/模块改名时的兜底。
DEFAULT_COLLECTION = "score_cache"
# 文本每行的显示列上限。中文按 2 列算，见 `display_width`。
MAX_WIDTH = 100
# 每个命名空间最多看多少份文档来取指纹样本。老命名空间（693k 份）里没有
# `fingerprint` 字段，用 `find_one` 会扫到最后一个文档才放弃 —— 限定 50 份
# 既够看出「这批文档带什么指纹」，又把开销钉死在常数级。
SAMPLE_DOCS = 50

STATE_CURRENT = "current"
STATE_STALE = "stale"
STATE_UNKNOWN = "unknown"
_STATE_ORDER = {STATE_CURRENT: 0, STATE_STALE: 1, STATE_UNKNOWN: 2}
_LABELS = {STATE_CURRENT: "当前", STATE_STALE: "陈旧", STATE_UNKNOWN: "未知"}

# 数据指纹的形状：`<文档数>-<YYYY-MM-DD>`，例如 700385-2026-11-06。
_FINGERPRINT_RE = re.compile(r"^\d+-\d{4}-\d{2}-\d{2}$")


# ── 文本宽度 ────────────────────────────────────────────────────────────────

def _char_width(char: str) -> int:
    """单个字符的显示列数。

    `east_asian_width` 的 ``A``（ambiguous，例如「」、…）也按 2 列算：
    宁可少写两个字符，也不要在中文终端上让行宽超出去（要求是 ≤100 显示列）。
    """
    return 2 if unicodedata.east_asian_width(char) in ("W", "F", "A") else 1


def display_width(text: str) -> int:
    """按终端显示列算宽度：东亚宽/全角字符算 2 列，其余算 1 列。"""
    return sum(_char_width(char) for char in str(text))


def clip_line(text: str, limit: int = MAX_WIDTH) -> str:
    """把一行截到 ``limit`` 显示列；超长时以 ``…`` 结尾（省略号也计宽）。"""
    text = str(text)
    limit = max(1, int(limit))
    if display_width(text) <= limit:
        return text
    budget = limit - display_width("…")
    used = 0
    kept: list[str] = []
    for char in text:
        need = _char_width(char)
        if used + need > budget:
            break
        kept.append(char)
        used += need
    return "".join(kept) + "…"


# ── 命名空间解析与三态判定 ──────────────────────────────────────────────────

def _text(value) -> str:
    """转成去空白文本；None 返回空串。"""
    return "" if value is None else str(value).strip()


def _count(value) -> int:
    """文档数转 int；脏值按 0 算（不让一条怪记录毁掉整份报告）。"""
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def fingerprint_from_name(namespace: str) -> str:
    """从命名空间名字里取数据指纹段；没有则返回 ``""``。

    名字形状是 ``<bars 集合>:<权重签名>:<bo0|bo1>[:<指纹>][:<extra>]``，
    所以指纹只会出现在第 4 段或更后面；按形状匹配而不是按位置硬取，是为了
    兼容显式传入的命名空间（``--score-cache-namespace`` 那种任意字符串）。
    """
    parts = str(namespace or "").split(":")
    for part in parts[3:]:
        if _FINGERPRINT_RE.match(part):
            return part
    return ""


def fingerprint_evidence(namespace: str, sample_fingerprint="") -> list[str]:
    """这个命名空间「自称」用过的数据指纹（文档字段优先，其次名字里的段）。

    两个来源都算证据：命名空间是历史包袱时，文档字段与名字可能只有一个在，
    也可能互相打架（显式 namespace 跨版本复用就会这样）。只要其中一个不等于
    当前指纹，这批缓存就不是当前数据算的 —— 那正是 stale 的定义。
    """
    values: list[str] = []
    sample = _text(sample_fingerprint)
    if sample:
        values.append(sample)
    from_name = fingerprint_from_name(namespace)
    if from_name and from_name not in values:
        values.append(from_name)
    return values


def namespace_prefix(namespace: str) -> str:
    """命名空间的「配置前缀」：``<bars 集合>:<权重签名>:<bo0|bo1>``。

    为什么需要它：不同 K 线集合（``daily_bars`` 与 ``daily_bars_frozen``）各有各的
    数据指纹，**指纹不同不等于缓存作废** —— 它们服务的是不同的回测口径，删掉只会
    让人重算。所以 stale 只在「同一份配置、数据换了版本」时才成立；换过集合/权重/
    口径的键一律交给人工。

    形状对不上的（显式传入的任意字符串命名空间）整个名字当前缀 —— 那样它永远不等于
    当前配置，于是落到 ``unknown``，不会被自动删除。
    """
    parts = str(namespace or "").split(":")
    if len(parts) >= 3 and parts[2] in ("bo0", "bo1"):
        return ":".join(parts[:3])
    return str(namespace or "")


def is_legacy_prefix(namespace: str, current_namespace: str) -> bool:
    """``namespace`` 是不是当前命名空间的**严格段级前缀**（加指纹段之前的老键）。

    默认查询永远构造当前完整名字，因此这类老键已经命中不到 —— 它们是死数据。
    但删不删仍交给 ``--include-legacy`` 决定：显式传 ``--score-cache-namespace``
    的人可能确实在用某个老名字。
    """
    ns = str(namespace or "")
    current = str(current_namespace or "")
    if not ns or not current or ns == current:
        return False
    return current.startswith(ns + ":")


def classify_namespace(namespace: str, current_namespace: str,
                       current_fingerprint: str,
                       sample_fingerprint="", *, include_legacy: bool = False) -> str:
    """返回 ``current`` / ``stale`` / ``unknown`` 三态之一。

    判定顺序很重要：

    1. 名字等于当前默认命名空间 → ``current``。**先判这个**：哪怕里面有历史
       文档带着别的指纹字段（同一命名空间被两个版本写过），当前键也绝不能
       进删除候选。
    2. 取不到当前数据指纹（库不可达 / 集合为空 / bar_store 不可用）→
       ``unknown``：没有可比对的基准，宁可不动。
    3. 配置前缀不同（换了 K 线集合 / 权重 / 取数口径）→ ``unknown``：
       指纹自然不同，但那不是「这份数据过期」，交给人工判断。
    4. 任一指纹证据不等于当前指纹 → ``stale``。
    5. **``include_legacy`` 打开时**：名字是当前命名空间的严格前缀（例如加指纹段
       之前的老键 ``daily_bars_frozen:<sig>:bo1``）→ ``stale``。这类键的唯一用途
       是「查询时被过滤掉」—— 默认查询永远构造当前完整名字，所以它们再也命中
       不到，等同于死数据。
    6. 其余（没有指纹段、或指纹恰好等于当前但名字不同 —— 例如同一份数据换个
       权重签名/extra 标签）→ ``unknown``：不能证明作废。
    """
    if str(namespace or "") == str(current_namespace or ""):
        return STATE_CURRENT
    current = _text(current_fingerprint)
    if not current:
        return STATE_UNKNOWN
    if include_legacy and is_legacy_prefix(namespace, current_namespace):
        # 段级前缀判定先做：老键可能只有两段（``<集合>:<权重>``），它的
        # ``namespace_prefix`` 就是整个名字，按「配置前缀相等」那道门会被挡掉。
        return STATE_STALE
    if namespace_prefix(namespace) != namespace_prefix(current_namespace):
        return STATE_UNKNOWN
    evidence = fingerprint_evidence(namespace, sample_fingerprint)
    if any(value != current for value in evidence):
        return STATE_STALE
    return STATE_UNKNOWN


# ── 报告组装（纯函数，测试的主力）───────────────────────────────────────────

def build_report(raw_rows, current_namespace: str,
                 current_fingerprint: str, *, include_legacy: bool = False) -> list[dict]:
    """把 ``load_namespaces`` 的原始行补上状态并排序。

    入参每项：``{"namespace", "count", "fingerprint"}``（fingerprint 是文档样本
    字段，可为空）。出参每项键序固定为 ``namespace`` / ``count`` /
    ``fingerprint`` / ``state``，与 JSON 输出一致。

    排序 = 当前 → 陈旧 → 未知，同组内文档多的在前、再按名字升序：占地方最多的
    排最上面，输出稳定可复现。
    """
    rows: list[dict] = []
    for item in raw_rows or ():
        if not isinstance(item, dict):
            continue
        namespace = _text(item.get("namespace"))
        if not namespace:
            continue        # 没有 namespace 的文档 distinct 也不会返回，防一手脏数据
        evidence = fingerprint_evidence(namespace, item.get("fingerprint"))
        rows.append({
            "namespace": namespace,
            "count": _count(item.get("count")),
            "fingerprint": evidence[0] if evidence else "",
            "state": classify_namespace(
                namespace, current_namespace, current_fingerprint,
                item.get("fingerprint"), include_legacy=include_legacy),
        })
    rows.sort(key=lambda row: (_STATE_ORDER[row["state"]],
                               -row["count"], row["namespace"]))
    return rows


def summarize(rows) -> dict:
    """汇总：命名空间数 / 文档数，以及「可清理」的那部分（只算 stale）。"""
    items = list(rows or ())
    stale = [row for row in items if row.get("state") == STATE_STALE]
    return {
        "namespaces": len(items),
        "documents": sum(_count(row.get("count")) for row in items),
        "prunable_namespaces": len(stale),
        "prunable_documents": sum(_count(row.get("count")) for row in stale),
    }


def build_payload(collection: str, current_namespace: str,
                  current_fingerprint: str, rows, summary: dict) -> dict:
    """JSON 的顶层骨架；键序就是契约，不要重排（脚本消费方按位置解析）。"""
    return {
        "collection": collection,
        "current_namespace": current_namespace,
        "data_fingerprint": current_fingerprint,
        "namespaces": [
            {
                "namespace": row["namespace"],
                "count": row["count"],
                "fingerprint": row["fingerprint"],
                "state": row["state"],
            }
            for row in rows or ()
        ],
        "summary": {
            "namespaces": summary["namespaces"],
            "documents": summary["documents"],
            "prunable_namespaces": summary["prunable_namespaces"],
            "prunable_documents": summary["prunable_documents"],
        },
    }


def format_report(collection: str, current_namespace: str,
                  current_fingerprint: str, rows, summary: dict, *,
                  dry_run: bool, deleted: dict | None = None,
                  after_summary: dict | None = None,
                  unknown_left: int = 0) -> list[str]:
    """文本报告：标题 + 每命名空间一行 + 合计行（+ 删除/提示行）。

    每行都过 ``clip_line``，所以调用方直接 print 就不会超过 ``MAX_WIDTH``。
    """
    lines = [f"评分缓存命名空间审计（集合 {collection}）",
             f"当前命名空间 {current_namespace or '-'}",
             f"当前数据指纹 {current_fingerprint or '（取不到）'}",
             ""]
    for row in rows or ():
        label = _LABELS.get(row["state"], row["state"])
        fingerprint = row["fingerprint"] or "-"
        lines.append(f"  {_count(row['count']):>9}  {label}  "
                     f"fp={fingerprint}  {row['namespace']}")
    lines.append("")
    lines.append(f"合计 {summary['namespaces']} 个命名空间 / "
                 f"{summary['documents']} 份文档；"
                 f"可清理 {summary['prunable_namespaces']} 个"
                 f"（{summary['prunable_documents']} 份文档）")
    if dry_run:
        lines.append("dry-run：未删除任何文档（加 --delete-stale 才会真删）")
    else:
        deleted = deleted or {"namespaces": 0, "documents": 0}
        if deleted["namespaces"]:
            lines.append(f"删除 {deleted['namespaces']} 个命名空间 / "
                         f"{deleted['documents']} 份文档")
        else:
            lines.append("没有可清理的「陈旧」命名空间（未删除任何文档）")
        if after_summary is not None:
            lines.append(f"删除后：合计 {after_summary['namespaces']} 个命名空间 / "
                         f"{after_summary['documents']} 份文档")
        if unknown_left:
            lines.append(f"提示：仍有 {unknown_left} 个「未知」命名空间未删除，"
                         "请人工判断")
    return [clip_line(line) if line else "" for line in lines]


# ── 惰性入口（测试可 patch）─────────────────────────────────────────────────

def default_namespace() -> str:
    """当前默认命名空间；惰性 import ``score_cache``，测试可直接替换本函数。"""
    from backend.engine import score_cache

    return _text(score_cache.default_namespace())


def data_fingerprint() -> str:
    """当前数据指纹；取不到时 ``score_cache`` 自己返回 ``""``（不抛）。"""
    from backend.engine import score_cache

    return _text(score_cache.data_fingerprint())


def default_collection() -> str:
    """默认集合名：优先 ``score_cache.COLLECTION_NAME``，读不到用模块常量。"""
    try:
        from backend.engine import score_cache

        return _text(getattr(score_cache, "COLLECTION_NAME", "")) or DEFAULT_COLLECTION
    except Exception:  # noqa: BLE001 - 集合名都拿不到也不能让 --help 崩掉
        return DEFAULT_COLLECTION


# ── Mongo 边界（唯一两处会碰库的函数）──────────────────────────────────────

def _sample_fingerprint(coll, namespace: str) -> str:
    """在命名空间里扫最多 ``SAMPLE_DOCS`` 份文档，返回第一个非空指纹字段。

    不用 ``find_one({"fingerprint": {"$exists": True}})``：老命名空间（69 万份、
    一份都没有这个字段）会因此扫完整个命名空间才返回 None。用 ``limit`` 把
    代价钉死，取不到就交给 ``fingerprint_from_name`` 兜底。
    """
    cursor = coll.find({"namespace": namespace},
                       {"_id": 0, "fingerprint": 1}).limit(SAMPLE_DOCS)
    for doc in cursor:
        value = _text(doc.get("fingerprint"))
        if value:
            return value
    return ""


def load_namespaces(collection: str = DEFAULT_COLLECTION) -> list[dict]:
    """列出集合里的全部命名空间及其文档数、指纹样本（**只读**）。

    返回 ``[{"namespace", "count", "fingerprint"}]``，顺序不保证（报告层会排）。
    连接与集合名复用 ``backend.db.get_db()`` + ``score_cache.COLLECTION_NAME``
    同一条路：``get_db()`` 返回 None（库不可达）就抛错 —— 静默返回空列表会让
    报告显示「没有命名空间」，那比报错更容易骗人。

    开销：``distinct("namespace")`` 走 ``(namespace, date, code)`` 索引前缀；
    每个名字一次 ``count_documents``（同样走索引前缀）；指纹样本最多读 50 份。
    集合上若没有那个索引（例如刚建的空集合），distinct 退化成扫描，这是本
    工具最贵的一步，但相对于「删掉 69 万份作废缓存」仍然值得。
    """
    from backend.db import get_db

    name = _text(collection) or DEFAULT_COLLECTION
    db = get_db()
    if db is None:
        raise RuntimeError(
            f"Mongo 不可用（get_db() 返回 None），读不到集合 {name} 的命名空间")
    coll = db[name]
    try:
        raw_names = coll.distinct("namespace")
    except Exception as exc:                      # noqa: BLE001 - 统一成取数失败
        raise RuntimeError(f"读取 {name}.distinct('namespace') 失败：{exc}") from exc
    rows: list[dict] = []
    for value in raw_names or ():
        namespace = _text(value)
        if not namespace:
            continue
        try:
            count = int(coll.count_documents({"namespace": namespace}))
            sample = _sample_fingerprint(coll, namespace)
        except Exception as exc:                  # noqa: BLE001 - 带上命名空间上下文
            raise RuntimeError(f"统计命名空间 {namespace} 失败：{exc}") from exc
        rows.append({"namespace": namespace, "count": count,
                     "fingerprint": sample})
    return rows


def delete_namespace(collection: str, namespace: str) -> int:
    """删除一个命名空间的**全部**文档，返回 Mongo 报告的删除条数。

    按 ``{"namespace": ...}`` 整段删（不是逐条挑 ``fingerprint`` 不等于当前值的
    文档）：一个 stale 命名空间整体都是另一份数据算的，留下「指纹恰好等于当前」
    的零散文档只会制造混合命名空间；而整段删最多让将来重算一次，不会让读数
    变错。空命名空间一律拒绝 —— 那等于删掉整个集合的未分类文档。
    """
    target = _text(namespace)
    if not target:
        raise ValueError("拒绝删除空命名空间")
    from backend.db import get_db

    name = _text(collection) or DEFAULT_COLLECTION
    db = get_db()
    if db is None:
        raise RuntimeError(f"Mongo 不可用（get_db() 返回 None），无法清理 {name}")
    result = db[name].delete_many({"namespace": target})
    return int(getattr(result, "deleted_count", 0) or 0)


# ── CLI ─────────────────────────────────────────────────────────────────────

def _fail(message: str) -> int:
    """参数/环境错误：写 stderr 并返回 2（与仓库其它脚本一致）。"""
    print(f"错误：{message}", file=sys.stderr)
    return 2


def _force_utf8_output() -> None:
    """Windows 控制台默认 cp936：不切编码，中文会变成乱码。

    只影响本进程；``StringIO``（单测）没有 ``reconfigure``，静默跳过。
    与 ``backend/scripts/warm_score_cache.py`` 同一做法。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def _collection_problem(name: str) -> str:
    """``--collection`` 取值校验；没问题返回空串。"""
    if not name:
        return "--collection 不能为空"
    if "\x00" in name or "$" in name:
        return f"--collection 取值非法（不能含 NUL 或 '$'）：{name!r}"
    if name.startswith("system."):
        return f"--collection 不能指向 system.* 集合：{name}"
    return ""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.score_cache_prune",
        description="评分缓存命名空间审计：默认只读，--delete-stale 才删陈旧命名空间。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python -m backend.scripts.score_cache_prune\n"
            "  python -m backend.scripts.score_cache_prune --json\n"
            "  python -m backend.scripts.score_cache_prune --delete-stale --json\n"
            "\n"
            "只删 state=stale 的命名空间；current 与 unknown 永不删除。\n"
            "退出码：0 成功（含没有可清理的）；2 参数错误；"
            "3 已删除但仍有未知命名空间；1 运行期异常。\n"
        ),
    )
    parser.add_argument(
        "--collection", default=None, metavar="NAME",
        help=f"Mongo 集合名（默认 {DEFAULT_COLLECTION}，与 score_cache 一致）")
    parser.add_argument(
        "--json", action="store_true",
        help="以 JSON 打到 stdout（键序固定，见模块文档）")
    parser.add_argument(
        "--delete-stale", action="store_true",
        help="真删「陈旧」命名空间（默认 dry-run，绝不写库）")
    parser.add_argument(
        "--include-legacy", action="store_true",
        help="连「当前命名空间的严格前缀」老键一起算作陈旧（加指纹段之前写的死数据）")
    return parser


def _run(args, collection: str) -> int:
    """扫描 →（可选）删除 → 输出。异常由 ``main`` 统一转成 rc 1。"""
    json_mode = bool(getattr(args, "json", False))
    delete_mode = bool(getattr(args, "delete_stale", False))
    include_legacy = bool(getattr(args, "include_legacy", False))

    current_namespace = default_namespace()
    current_fingerprint = data_fingerprint()

    rows = build_report(load_namespaces(collection),
                        current_namespace, current_fingerprint,
                        include_legacy=include_legacy)
    summary = summarize(rows)
    unknown_rows = [row for row in rows if row["state"] == STATE_UNKNOWN]

    deleted = None
    after_summary = None
    if delete_mode:
        # 双保险：即使判定逻辑将来被改坏，当前命名空间也不进删除候选。
        candidates = [row for row in rows
                      if row["state"] == STATE_STALE
                      and row["namespace"] != current_namespace]
        removed: list[tuple[str, int]] = []
        for row in candidates:
            count = int(delete_namespace(collection, row["namespace"]) or 0)
            removed.append((row["namespace"], count))
        deleted = {
            "namespaces": len(candidates),
            "documents": sum(count for _ns, count in removed),
        }
        if candidates:
            # 删除前后各统计一次：JSON 报删除前的快照 + 实际删除数，
            # 文本里再打一行删除后的复查，方便人工确认没有残留。
            try:
                after_rows = build_report(load_namespaces(collection),
                                          current_namespace, current_fingerprint,
                                          include_legacy=include_legacy)
                after_summary = summarize(after_rows)
            except Exception as exc:              # noqa: BLE001 - 已删完，别报成失败
                print(f"警告：删除后复查失败：{type(exc).__name__}: {exc}",
                      file=sys.stderr)

    hint = ""
    if delete_mode and unknown_rows:
        hint = (f"提示：仍有 {len(unknown_rows)} 个「未知」命名空间"
                "（没有指纹段或指纹不可比），未删除，请人工判断")

    if json_mode:
        payload = build_payload(collection, current_namespace,
                                current_fingerprint, rows, summary)
        if deleted is not None:
            payload["deleted"] = deleted
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        if hint:
            print(hint, file=sys.stderr)
    else:
        lines = format_report(collection, current_namespace, current_fingerprint,
                              rows, summary, dry_run=not delete_mode,
                              deleted=deleted, after_summary=after_summary,
                              unknown_left=len(unknown_rows) if delete_mode else 0)
        for line in lines:
            print(line)

    # 只有「真删过（哪怕一个没删）且仍有 unknown」才用 3：dry-run 不制造
    # 非零退出码，否则定时任务里的只读巡检会被这条规则误判成失败。
    if delete_mode and unknown_rows:
        return 3
    return 0


def main(argv: list[str] | None = None) -> int:
    _force_utf8_output()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:                     # --help / argparse 参数错
        return 0 if not exc.code else 2

    try:
        # 区分「没给 --collection」与「给了空值」：前者用默认集合，后者是参数错误。
        raw_collection = getattr(args, "collection", None)
        collection = (default_collection() if raw_collection is None
                      else _text(raw_collection))
        problem = _collection_problem(collection)
        if problem:
            return _fail(problem)
        return _run(args, collection)
    except Exception as exc:                      # noqa: BLE001 - 统一 rc 1
        print(f"错误：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
