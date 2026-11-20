"""跨进程共享的「代码 × 日期 → 评分」缓存。

为什么需要它：回测的 97% 时间花在 `qbot_strategies.evaluate_symbol`（cProfile：
150 只 × 59 天一格 131s）。同一份 K 线快照 + 同一套因子权重下，同一
`(代码, 日期)` 的技术分是确定的；而 walk-forward 的不同参数变体、重叠的
时间窗、换个风险开关重跑，都会把**同样的**格子再算一遍。于是把结果落到
Mongo，下一次直接命中 —— 这是让「一小时一格」降到「几分钟一格」的唯一办法。

正确性靠三件事：
1. 命名空间写清**K 线快照、全局因子权重与取数口径**（默认由调用方拼成
   ``<bars 集合>:<全局权重签名>:<取数口径 bo0/bo1>``）。换了快照、改了全局权重
   或换了「是否允许联网回补」→ 命名空间变 → 自然不命中，不会读到上一份 K 线
   算出的分。取数口径必须进命名空间的理由见 `bars_mode_token`：同一个集合名下，
   离线跑只读冻结快照，联网跑会把缺失的格子从网上补齐，两者对同一个
   (代码, 日期) 根本不是同一个答案。
2. 单次运行的权重覆盖（消融实验）**不进命名空间**，而是把口径写进每条记录
   （`WEIGHTS_KEY`）。因为 `signals` 与权重无关，不同权重的变体可以共用同一份
   冷跑结果；命中时口径不符就用 `rescore_signals` 就地重算分数。这样「跑一次
   冷缓存、之后所有权重变体都免费」成为可能，也不会把别人的分数当自己的。
3. **数据版本也进命名空间**（`data_fingerprint`）：集合名、权重、口径三段在
   「同一集合的数据被改过」时一个字都不变。实测 2026-11-20：库里有旧条目时同一段
   回测 ret −3.99，而冷跑与关缓存都是 −1.85 —— 差出来的 2.1 个点是旧 K 线算的。
   指纹取「文档数 + 最大日期」，取不到就退回旧形状（与改造前逐字符一致）。
   显式传入 namespace 的调用方不受这条保护（名字由调用方定，改不了），所以这类
   实例在首次 `prefetch` 时会体检一次：同 namespace 里若有 `fingerprint` 字段与
   当前指纹不同的条目，就 warning 一次，提醒「这份缓存是另一份数据算的」。

`evaluable=False` 的结果也缓存：一个 6 个月段里 20% 的 (代码, 日期) 是「K 线
不足 35 根」这类确定性缺口，重算不便宜 —— 缺数据的标的会走联网回补，实测
13,395 次未命中要多花 500 秒。缺口只随名单/快照变化，换了快照命名空间就变，
所以存下来不会把「那一刻缺数据」固化进后续结论。

默认关闭：`config["score_cache"]` 打开才算数，且必须是能连上库的环境；连不上
就静默降级成「不缓存」（只 warning 一次），回测读数与关闭时逐位一致。
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Iterable

logger = logging.getLogger(__name__)

COLLECTION_NAME = "score_cache"
DEFAULT_BATCH = 500
# 进库的字段：回测只需要这些（`backtest._simulate_day` 用 evaluable/score，
# `extract_features` 用 signals 里的 vote）；summary/model_extensions 是给人看的，
# 存下来只是把文档撑大。
_KEPT_KEYS = ("score", "evaluable", "data_gap", "coverage", "signals")
# 这条记录是「哪套权重」算出来的。`signals` 与权重无关，所以不同权重的变体
# 可以共用同一份缓存；命中时若口径不同，用 `rescore_signals` 就地重算分数。
WEIGHTS_KEY = "__w"
DEFAULT_TAG = "default"

_CACHE_DISABLED = "disabled"
_CACHE_READY = "ready"
_CACHE_FAILED = "failed"


def weights_signature(weights: dict | None) -> str:
    """单次权重覆盖的短签名；`None`/空字典 = 默认口径。

    只用来给缓存记录打标签（`WEIGHTS_KEY`），**不进命名空间**：记录里的
    `signals` 与权重无关，读取时按标签判断要不要用 `rescore_signals` 重算。
    """
    if not weights:
        return "default"
    blob = json.dumps(weights, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:12]


def weight_signature() -> str:
    """因子权重的短签名，用来隔离「同一份 K 线、不同权重」的分数。"""
    try:
        from backend.engine.qbot_strategies import _get_custom_weights

        weights = _get_custom_weights()
    except Exception:  # noqa: BLE001 - 权重读不到就按默认口径算
        weights = None
    return weights_signature(weights)


BARS_MODE_ONLINE = "bo0"
BARS_MODE_OFFLINE = "bo1"


def bars_mode_token() -> str:
    """K 线来源口径的短标记：离线钉快照 `bo1`，可联网回补 `bo0`。

    为什么必须进命名空间：集合名相同不代表读到的是同一份 K 线。离线跑
    （`QUANT_BARS_OFFLINE=1`）只读冻结快照，库里没有就认「当时没有」；联网跑会
    走 AkShare/BaoStock 把缺的格子补回来。同一个 (代码, 日期) 在两种口径下可能是
    「数据不足、不算」与「有数据、算出一个分」的差别，所以以前只按集合名共享
    命名空间时，离线跑会静默吃掉联网跑写下的分 —— 读数是别人的。

    口径只取 `bars_offline()` 这个布尔值，**不含任何随时间变化的分量**（快照末日、
    当天日期都不进来）：同一口径的两次跑必须继续共用缓存，否则缓存就没意义了。

    按调用时读取（不缓存、不在 import 时求值），这样测试翻环境变量、脚本中途切
    口径都能立刻生效；读不到该模块时按联网口径（历史默认）降级。
    """
    try:
        from backend.engine.qbot_strategies import bars_offline

        return BARS_MODE_OFFLINE if bars_offline() else BARS_MODE_ONLINE
    except Exception:  # noqa: BLE001 - 读不到就按历史口径（联网）
        return BARS_MODE_ONLINE


# 集合名 → 指纹。进程内缓存不只是省查询，**更是正确性要求**：一次跑批中途若
# 重新取指纹（warmup 补了新的一天、别的进程又写了几万行），命名空间会在跑批
# 中途变一次，前后半段的结果落进两个 namespace，缓存既读不回来也拼不齐。
# 成功结果进程内永久缓存；**失败结果只冷却很短一段时间**（见 FINGERPRINT_RETRY_SECONDS），
# 一次 DNS 抽风不该把整个进程的命名空间永久钉回旧形状。
_FINGERPRINTS: dict[str, str] = {}
# 集合名 → 上次「取不到」的时刻（time.monotonic）。
_FINGERPRINT_MISSES: dict[str, float] = {}
# 取不到指纹后的冷却秒数。库不可达时 `get_db()` 要等**一整个** serverSelection
# 超时：本机实测 6.7s/次。没有冷却，一次回测里每建一个 `ScoreCache` 就再等一遍
# （几十个实例 = 几分钟纯等待）；冷却 60s 既压住了这段等待，又短到服务恢复后
# 同一个进程能自己纠正回来。
FINGERPRINT_RETRY_SECONDS = 60.0
# 已经体检过（且判断得了）的显式命名空间：每进程每个名字只查一次库、只告警一次。
_STALE_CHECKED_NAMESPACES: set[str] = set()


def _document_count(coll) -> int:
    """集合文档数，优先走廉价的元数据估算。

    `estimated_document_count()` 读集合元数据（O(1)）；`count_documents({})` 在
    70 万条的 `daily_bars` 上要扫索引。指纹只是数据版本的粗粒度标记，估算值
    随写入单调变化就够了，不值得为它做全量 count。
    """
    try:
        return int(coll.estimated_document_count())
    except Exception:  # noqa: BLE001 - 老驱动/只读快照/无权限都可能不支持
        return int(coll.count_documents({}))


def data_fingerprint() -> str:
    """当前 K 线集合的数据版本短串：``<文档数>-<最大日期>``（如 ``700385-2026-11-06``）。

    为什么要它：`ScoreCache` 的键只有 ``(namespace, date, code)``，而 namespace 的
    其余分量（集合名、权重签名、取数口径）在「同一集合的数据被改写/清理/补齐」时
    一个字都不变 —— 缓存于是命中旧 K 线算出的分。实测同一段回测：有旧条目时
    ret −3.99，冷跑 −1.85、关缓存 −1.85。

    为什么取这两个量而不是逐条哈希：一次回测要建几十个 `ScoreCache`，指纹不能
    变成每次启动都扫全表。文档数能抓到「快照被清理 / 整段补齐」，最大日期能抓到
    「warmup 又补了新的一天 / 整段重建」。**已知局限**：只改数值、条数与最大日期
    都不动（例如全量重写同一段历史）时指纹不会变 —— 那种情况目前只能靠换集合名
    或显式换 namespace 隔离。

    取不到（没有库、超时、权限、导包失败、集合为空）一律返回 ``""``、**不抛**：
    此时命名空间保持改造前的形状，日志与告警也不新增。这里刻意不记日志：
    「没有指纹」是常态（单测、离线机器），每次构造缓存都刷一行 warning 只会淹没
    真正的告警。

    **也不阻塞**：`get_db()` 在库不可达时要等满一个 serverSelection 超时（本机实测
    6.7s），所以「连不上库/查询抛异常」这类失败会记一笔时间戳，`FINGERPRINT_RETRY_SECONDS`
    内直接返回 ``""``、不再碰库；集合连通但为空/没有 date 属于廉价查询，不进冷却。
    """
    try:
        from backend.engine import bar_store

        name = str(getattr(bar_store, "COLL", "") or "").strip()
    except Exception:  # noqa: BLE001 - 连集合名都拿不到就当没有指纹
        return ""
    if not name:
        return ""
    cached = _FINGERPRINTS.get(name)
    if cached is not None:
        return cached
    missed_at = _FINGERPRINT_MISSES.get(name)
    if missed_at is not None and (time.monotonic() - missed_at) < FINGERPRINT_RETRY_SECONDS:
        return ""
    try:
        from backend.db import get_db

        db = get_db()
        if db is None:
            _FINGERPRINT_MISSES[name] = time.monotonic()
            return ""
        coll = db[name]
        count = _document_count(coll)
        if count <= 0:
            return ""
        latest_doc = coll.find_one({}, {"date": 1}, sort=[("date", -1)])
        latest = str((latest_doc or {}).get("date") or "").strip()
        if not latest:
            return ""
    except Exception:  # noqa: BLE001 - 库不可用/超时/权限都不该挡住回测
        _FINGERPRINT_MISSES[name] = time.monotonic()
        return ""
    fingerprint = f"{count}-{latest}"
    _FINGERPRINTS[name] = fingerprint
    _FINGERPRINT_MISSES.pop(name, None)
    return fingerprint


def default_namespace(extra: str = "") -> str:
    """``<bars 集合>:<权重签名>:<取数口径>[:<数据指纹>][:<extra>]``。

    换快照、换权重、换口径或**换了一份数据**（`data_fingerprint`）都会换掉它，
    所以旧数据算的条目靠查询过滤就命中不到，不依赖任何人记得清缓存。

    指纹取不到（没有库 / 查询超时 / 集合为空）时形状与改造前**逐字符一致**：
    ``<集合>:<权重>:<口径>``，`extra` 仍独占最后一段。
    """
    try:
        from backend.engine import bar_store

        coll = getattr(bar_store, "COLL", "daily_bars")
    except Exception:  # noqa: BLE001
        coll = "daily_bars"
    parts = [f"{coll}:{weight_signature()}:{bars_mode_token()}"]
    fingerprint = data_fingerprint()
    if fingerprint:
        parts.append(fingerprint)
    tag = str(extra or "").strip()
    if tag:
        parts.append(tag)
    return ":".join(parts)


def slim_result(result: dict | None) -> dict:
    """只留回测真正会读的字段（顺序无关，但保持稳定便于比对）。"""
    if not isinstance(result, dict):
        return {}
    kept = {key: result[key] for key in _KEPT_KEYS if key in result}
    if "signals" in kept:
        kept["signals"] = [dict(sig) for sig in kept["signals"] if isinstance(sig, dict)]
    return kept


class ScoreCache:
    """批量读写的评分缓存；`enabled=False` 时所有方法是空操作。"""

    def __init__(self, enabled: bool = False, namespace: str = "",
                 batch_size: int = DEFAULT_BATCH, collection=None,
                 db_factory=None):
        self.enabled = bool(enabled)
        # 显式 namespace = 名字由调用方定，没法把数据指纹拼进去；这类实例需要
        # 体检旧条目（见 `_notify_stale_namespace`）。默认 namespace 已经带指纹，
        # 旧数据落在别的名字下，查询就挡住，不需要任何告警。
        self._explicit_namespace = bool(str(namespace or "").strip())
        self.namespace = namespace or default_namespace()
        self.batch_size = max(1, int(batch_size or DEFAULT_BATCH))
        self._collection = collection
        self._db_factory = db_factory
        self._state = _CACHE_DISABLED if not self.enabled else "new"
        self._memo: dict[str, dict] = {}
        self._memo_date: str | None = None
        self._pending: list[tuple[str, str, dict]] = []
        self._fingerprint: str | None = None
        self._stale_checked = False
        self.hits = 0
        self.misses = 0
        self.writes = 0
        self.errors = 0
        self._warned = False

    def _data_fingerprint(self) -> str:
        """本次实例看到的数据版本（每个实例只取一次，写盘与体检共用同一个值）。"""
        if self._fingerprint is None:
            self._fingerprint = data_fingerprint()
        return self._fingerprint

    # ------------------------------------------------------------------ 连接
    def _coll(self):
        if self._collection is not None:
            return self._collection
        if self._state == _CACHE_FAILED:
            return None
        try:
            factory = self._db_factory
            if factory is None:
                from backend.db import get_db

                factory = get_db
            db = factory()
            self._collection = db[COLLECTION_NAME]
            # 查询固定按 (namespace, date, code) 三元组；建一次索引，之后每格
            # 只是 776 个 key 的等值查询。
            try:
                self._collection.create_index(
                    [("namespace", 1), ("date", 1), ("code", 1)], unique=True)
            except Exception:  # noqa: BLE001 - 老库已有索引/无权限都不致命
                pass
            self._state = _CACHE_READY
            return self._collection
        except Exception as exc:  # noqa: BLE001 - 没有库就当没开缓存
            self._state = _CACHE_FAILED
            if not self._warned:
                self._warned = True
                logger.warning("评分缓存不可用（%s），本次按无缓存跑", exc)
            return None

    # ------------------------------------------------------------ 命名空间体检
    def _notify_stale_namespace(self, coll) -> None:
        """显式 namespace 若装着「另一份数据」算的条目，首次 prefetch 时告警一次。

        默认 namespace 已经拼进当前数据指纹，旧数据写在别的名字下，查询过滤就
        挡住了 —— 不可能命中，也就没什么可提醒的。只有
        ``ScoreCache(..., namespace="xxx")``（命令行 ``--score-cache-namespace``）
        这种名字由调用方定的缓存会跨数据版本复用：名字不变、库里那批条目却是
        上一份 K 线算的，命中后读数会与冷跑不一致。

        改造前写的老文档没有 `fingerprint` 字段 → 版本**未知** → 不告警：只凭
        「字段缺失」就喊「你读到的是旧数据」必然误报（它们很可能就是同一份数据）。
        """
        if not self._explicit_namespace or self._stale_checked:
            return
        self._stale_checked = True
        if self.namespace in _STALE_CHECKED_NAMESPACES:
            return
        current = self._data_fingerprint()
        if not current:
            return                      # 当前数据版本都取不到，无从判断，宁可不报
        find_one = getattr(coll, "find_one", None)
        if not callable(find_one):
            return
        try:
            stale = find_one(
                {"namespace": self.namespace,
                 "fingerprint": {"$exists": True, "$ne": current}},
                {"_id": 1},
            )
        except Exception:  # noqa: BLE001 - 体检失败不该影响主流程
            return
        _STALE_CHECKED_NAMESPACES.add(self.namespace)
        if stale:
            logger.warning(
                "评分缓存命名空间 %s 里的条目是用**另一份数据**算出来的（当前数据指纹 "
                "%s）：直接复用会把旧 K 线的分数当成当前结论。要复现旧读数请换一个"
                "新的 namespace；要当前读数请先清掉这个 namespace 的条目。",
                self.namespace, current)

    # ------------------------------------------------------------------ 读
    def prefetch(self, date_str: str, codes: Iterable[str]) -> int:
        """一次查出「这一天、这批代码」已有的分数，返回命中条数。"""
        if not self.enabled:
            return 0
        if self._state == _CACHE_FAILED:
            return 0
        wanted = [str(code).split(".")[0].zfill(6) for code in codes]
        self._memo = {}
        self._memo_date = date_str
        if not wanted:
            return 0
        coll = self._coll()
        if coll is None:
            return 0
        self._notify_stale_namespace(coll)
        try:
            cursor = coll.find(
                {"namespace": self.namespace, "date": date_str, "code": {"$in": wanted}},
                {"_id": 0, "code": 1, "payload": 1},
            )
            for doc in cursor:
                payload = doc.get("payload")
                if isinstance(payload, dict):
                    self._memo[str(doc.get("code"))] = payload
        except Exception as exc:  # noqa: BLE001 - 读失败退回逐条计算
            self.errors += 1
            logger.warning("评分缓存读取失败（%s），本次逐条计算", exc)
            self._memo = {}
        return len(self._memo)

    def get(self, code: str, date_str: str) -> dict | None:
        """命中返回副本（调用方会就地加工结果），未命中返回 None。

        副本里带 `WEIGHTS_KEY`（这条记录是哪个权重口径算出来的）：调用方口径
        不同时应当用 `signals` 重算分数，而不是直接采信 `score`。
        """
        if not self.enabled or self._memo_date != date_str:
            return None
        key = str(code).split(".")[0].zfill(6)
        payload = self._memo.get(key)
        if payload is None:
            self.misses += 1
            return None
        self.hits += 1
        return {field: (list(value) if isinstance(value, list) else value)
                for field, value in payload.items()}

    # ------------------------------------------------------------------ 写
    def put(self, code: str, date_str: str, result: dict | None,
            tag: str = DEFAULT_TAG) -> None:
        """把刚算出来的结果排队。

        `tag` 写明这份分数用的是哪套权重口径（`DEFAULT_TAG` = 全局配置口径）。

        **`evaluable=False` 的结果也存**：一次回测里 20% 的 (代码, 日期) 落在
        「K 线不足 35 根」这类确定性缺口上，每次都要重新跑 `evaluate_symbol`，
        而它对缺数据的标的是要联网回补的 —— 实测一个 6 个月段 13,395 次 miss
        就要多花 500 秒。缺数据不随时间改变（除了名单/快照本身变），存下来
        不会让第二次跑出不同结论；真变了换的是 `bar_store.COLL` 命名空间。
        """
        if not self.enabled:
            return
        payload = slim_result(result)
        if not payload:
            return
        payload[WEIGHTS_KEY] = str(tag or DEFAULT_TAG)
        key = str(code).split(".")[0].zfill(6)
        if self._memo_date == date_str:
            self._memo[key] = payload
        self._pending.append((date_str, key, payload))
        if len(self._pending) >= self.batch_size:
            self.flush()

    def flush(self) -> int:
        """把排队的条目一次 bulk 写掉，返回写入条数。"""
        if not self.enabled or not self._pending:
            return 0
        coll = self._coll()
        if coll is None:
            self._pending = []
            return 0
        from pymongo import UpdateOne

        # 每条文档记下算它时看的是哪份数据（`fingerprint`）：显式 namespace 的
        # 旧条目体检靠这个字段分辨「同名、不同数据」。取不到指纹就**不写**这个
        # 字段（而不是写空串）—— 缺字段 = 版本未知 = 不告警；写空串会被后续的
        # `$ne: <当前指纹>` 匹配成「旧数据」，那是误报。
        fingerprint = self._data_fingerprint()
        ops = []
        for date_str, code, payload in self._pending:
            fields = {"payload": payload, "namespace": self.namespace,
                      "date": date_str, "code": code}
            if fingerprint:
                fields["fingerprint"] = fingerprint
            ops.append(UpdateOne(
                {"namespace": self.namespace, "date": date_str, "code": code},
                {"$set": fields},
                upsert=True,
            ))
        rows = len(ops)
        written = 0
        try:
            coll.bulk_write(ops, ordered=False)
            written = rows
            self.writes += rows
        except Exception as exc:  # noqa: BLE001 - 缓存写失败不影响回测读数
            self.errors += 1
            logger.warning("评分缓存写入失败（%s），丢弃 %d 条", exc, rows)
        finally:
            self._pending = []
        return written

    # ------------------------------------------------------------------ 汇报
    @property
    def state(self) -> str:
        return self._state

    def metrics(self) -> dict:
        if not self.enabled:
            return {}
        return {
            "enabled": True,
            "namespace": self.namespace,
            "hits": self.hits,
            "misses": self.misses,
            "writes": self.writes,
            "errors": self.errors,
        }
