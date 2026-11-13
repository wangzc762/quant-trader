"""跨进程共享的「代码 × 日期 → 评分」缓存。

为什么需要它：回测的 97% 时间花在 `qbot_strategies.evaluate_symbol`（cProfile：
150 只 × 59 天一格 131s）。同一份 K 线快照 + 同一套因子权重下，同一
`(代码, 日期)` 的技术分是确定的；而 walk-forward 的不同参数变体、重叠的
时间窗、换个风险开关重跑，都会把**同样的**格子再算一遍。于是把结果落到
Mongo，下一次直接命中 —— 这是让「一小时一格」降到「几分钟一格」的唯一办法。

正确性靠命名空间：`namespace` 里必须写清快照与权重口径（默认由调用方拼成
``<bars 集合>:<权重签名>``）。换了快照或改了因子权重 → 命名空间变 → 自然
不命中，不会读到上一份 K 线算出的分。

只缓存 `evaluable=True` 的结果：K 线不足的结果重算极便宜（一次取数就返回），
存下来只会把库撑大、还会把「那一刻缺数据」固化成一天的结论。

默认关闭：`config["score_cache"]` 打开才算数，且必须是能连上库的环境；连不上
就静默降级成「不缓存」（只 warning 一次），回测读数与关闭时逐位一致。
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Iterable

logger = logging.getLogger(__name__)

COLLECTION_NAME = "score_cache"
DEFAULT_BATCH = 500
# 进库的字段：回测只需要这些（`backtest._simulate_day` 用 evaluable/score，
# `extract_features` 用 signals 里的 vote）；summary/model_extensions 是给人看的，
# 存下来只是把文档撑大。
_KEPT_KEYS = ("score", "evaluable", "data_gap", "coverage", "signals")

_CACHE_DISABLED = "disabled"
_CACHE_READY = "ready"
_CACHE_FAILED = "failed"


def weights_signature(weights: dict | None) -> str:
    """显式权重覆盖的短签名；`None`/空字典 = 默认口径。

    回测把「本次运行的权重覆盖」折进命名空间，缓存里存的是**分数本身**，不同
    权重的分数混进同一个命名空间就是直接复用错误结果。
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


def default_namespace(extra: str = "") -> str:
    """``<bars 集合>:<权重签名>``，换快照或换权重都会换掉它。

    `extra` 是可选附加分量（如本次单次权重覆盖的签名）：为空时返回的字符串与
    历史逐字节一致（既有用例与已落库的缓存都依赖它），非空时追加 `:<extra>`。
    """
    try:
        from backend.engine import bar_store

        coll = getattr(bar_store, "COLL", "daily_bars")
    except Exception:  # noqa: BLE001
        coll = "daily_bars"
    base = f"{coll}:{weight_signature()}"
    tag = str(extra or "").strip()
    return f"{base}:{tag}" if tag else base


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
        self.namespace = namespace or default_namespace()
        self.batch_size = max(1, int(batch_size or DEFAULT_BATCH))
        self._collection = collection
        self._db_factory = db_factory
        self._state = _CACHE_DISABLED if not self.enabled else "new"
        self._memo: dict[str, dict] = {}
        self._memo_date: str | None = None
        self._pending: list[tuple[str, str, dict]] = []
        self.hits = 0
        self.misses = 0
        self.writes = 0
        self.errors = 0
        self._warned = False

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
        """命中返回副本（调用方会就地加工结果），未命中返回 None。"""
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
    def put(self, code: str, date_str: str, result: dict | None) -> None:
        """把刚算出来的结果排队；evaluable=False 的不存。"""
        if not self.enabled:
            return
        if isinstance(result, dict) and result.get("evaluable") is False:
            return
        payload = slim_result(result)
        if not payload:
            return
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

        ops = []
        for date_str, code, payload in self._pending:
            ops.append(UpdateOne(
                {"namespace": self.namespace, "date": date_str, "code": code},
                {"$set": {"payload": payload, "namespace": self.namespace,
                          "date": date_str, "code": code}},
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
