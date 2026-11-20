"""`backend.engine.score_cache` 的单元测试（全部用假集合，不连 Mongo）。

这层的契约只有三条，测试就围着它们转：
1. 关闭时任何方法都不该碰库（`_coll` 一次都不调）；
2. 打开时 `prefetch → get` 命中，未命中返回 None 且只计一次 miss；
3. `put` 排队、`flush` 一次 bulk 写，写失败只加 error 不抛。
"""

import contextlib
import os
import sys
import unittest
from unittest import mock

from backend.engine import score_cache as sc

# 这个文件里的用例钉的都是「数据指纹取不到」时的形状与行为（等价于改造前）。
# 不钉住的话，跑测试的机器上只要连得上库、`daily_bars` 里有数据，默认命名空间就
# 会多出一段指纹，`assertRegex(...:bo[01]$)` 这类逐字符断言会随环境漂。
# 指纹本身的用例在 `test_score_cache_fingerprint.py`。
_fingerprint_patcher = None


def setUpModule():
    global _fingerprint_patcher
    _fingerprint_patcher = mock.patch.object(sc, "data_fingerprint", return_value="")
    _fingerprint_patcher.start()


def tearDownModule():
    if _fingerprint_patcher is not None:
        _fingerprint_patcher.stop()


class FakeCollection:
    """够用的假集合：find 返回预置文档，bulk_write 记录 ops。"""

    def __init__(self, docs=None):
        self.docs = list(docs or [])
        self.ops = []
        self.indexes = []
        self.find_calls = []
        self.fail_write = False

    def create_index(self, keys, unique=False):
        self.indexes.append((tuple(keys), unique))

    def find(self, query, projection=None):
        self.find_calls.append(query)
        namespace = query.get("namespace")
        date = query.get("date")
        codes = set((query.get("code") or {}).get("$in") or [])
        out = []
        for doc in self.docs:
            if doc.get("namespace") != namespace or doc.get("date") != date:
                continue
            if codes and doc.get("code") not in codes:
                continue
            out.append({"code": doc["code"], "payload": doc.get("payload")})
        return out

    def bulk_write(self, ops, ordered=False):
        if self.fail_write:
            raise RuntimeError("写挂了")
        self.ops.extend(ops)
        # 真把文档落进 docs：这样「一个口径写、另一个口径读」的用例才有东西可读。
        # 按 (namespace, date, code) 覆盖，与真实集合的唯一索引口径一致。
        for op in ops:
            doc = dict(op._doc["$set"])
            key = (doc.get("namespace"), doc.get("date"), doc.get("code"))
            for index, old in enumerate(self.docs):
                if (old.get("namespace"), old.get("date"),
                        old.get("code")) == key:
                    self.docs[index] = doc
                    break
            else:
                self.docs.append(doc)
        return mock.Mock(upserted_count=len(ops), modified_count=0)


def _payload(score=0.7):
    return {
        "score": score,
        "evaluable": True,
        "data_gap": None,
        "coverage": 1.0,
        "signals": [{"name": "布林线均值回归", "vote": 1}],
        "summary": "给人看的，不该进库",
        "model_extensions": ["x"],
    }


@contextlib.contextmanager
def _offline_env(offline: bool):
    """把 `QUANT_BARS_OFFLINE` 临时钉在某个口径上（离线 / 联网），退出即还原。

    `bars_mode_token` 是**调用时**读环境变量的，所以只有真的翻环境变量才能
    验证「两种口径拿不到同一个命名空间」；这里不碰网络，只改 env。
    """
    env = {key: value for key, value in os.environ.items()
           if key != "QUANT_BARS_OFFLINE"}
    if offline:
        env["QUANT_BARS_OFFLINE"] = "1"
    with mock.patch.dict(os.environ, env, clear=True):
        yield


class DisabledByDefaultTest(unittest.TestCase):
    def test_disabled_does_nothing(self):
        coll = FakeCollection()
        cache = sc.ScoreCache(enabled=False, namespace="ns", collection=coll)
        self.assertEqual(cache.prefetch("2024-01-02", ["600000"]), 0)
        self.assertIsNone(cache.get("600000", "2024-01-02"))
        cache.put("600000", "2024-01-02", _payload())
        self.assertEqual(cache.flush(), 0)
        self.assertEqual(coll.find_calls, [])
        self.assertEqual(coll.ops, [])
        self.assertEqual(cache.metrics(), {})

    def test_state_is_disabled(self):
        self.assertEqual(sc.ScoreCache(enabled=False).state, "disabled")


class PrefetchAndGetTest(unittest.TestCase):
    def test_prefetch_fills_memo_and_get_returns_copy(self):
        coll = FakeCollection([{"namespace": "ns", "date": "2024-01-02",
                                "code": "600000", "payload": _payload(0.81)}])
        cache = sc.ScoreCache(enabled=True, namespace="ns", collection=coll)
        self.assertEqual(cache.prefetch("2024-01-02", ["600000", "000001"]), 1)
        first = cache.get("600000", "2024-01-02")
        self.assertEqual(first["score"], 0.81)
        self.assertEqual(cache.hits, 1)
        # 调用方就地改结果，不能污染下一次命中
        first["score"] = 0.0
        first["signals"].append({"name": "污染", "vote": 9})
        second = cache.get("600000", "2024-01-02")
        self.assertEqual(second["score"], 0.81)
        self.assertEqual(len(second["signals"]), 1)

    def test_miss_counts_once(self):
        coll = FakeCollection()
        cache = sc.ScoreCache(enabled=True, namespace="ns", collection=coll)
        cache.prefetch("2024-01-02", ["600000"])
        self.assertIsNone(cache.get("600000", "2024-01-02"))
        self.assertEqual(cache.misses, 1)
        self.assertEqual(cache.hits, 0)

    def test_get_for_other_date_is_ignored(self):
        coll = FakeCollection([{"namespace": "ns", "date": "2024-01-02",
                                "code": "600000", "payload": _payload(0.9)}])
        cache = sc.ScoreCache(enabled=True, namespace="ns", collection=coll)
        cache.prefetch("2024-01-02", ["600000"])
        # 没为先取数的日期，memo 属于 01-02：01-03 的 get 不能命中
        self.assertIsNone(cache.get("600000", "2024-01-03"))

    def test_codes_are_normalised(self):
        coll = FakeCollection([{"namespace": "ns", "date": "2024-01-02",
                                "code": "600000", "payload": _payload(0.66)}])
        cache = sc.ScoreCache(enabled=True, namespace="ns", collection=coll)
        cache.prefetch("2024-01-02", ["600000.SH"])
        self.assertEqual(cache.get("600000.SH", "2024-01-02")["score"], 0.66)

    def test_prefetch_query_uses_namespace_and_date(self):
        coll = FakeCollection()
        cache = sc.ScoreCache(enabled=True, namespace="daily_bars_frozen:abc",
                              collection=coll)
        cache.prefetch("2024-01-02", ["600000"])
        query = coll.find_calls[0]
        self.assertEqual(query["namespace"], "daily_bars_frozen:abc")
        self.assertEqual(query["date"], "2024-01-02")
        self.assertEqual(query["code"], {"$in": ["600000"]})


class PutAndFlushTest(unittest.TestCase):
    def test_put_queues_then_flush_writes(self):
        coll = FakeCollection()
        cache = sc.ScoreCache(enabled=True, namespace="ns", collection=coll,
                              batch_size=10)
        cache.put("600000", "2024-01-02", _payload())
        self.assertEqual(coll.ops, [])
        self.assertEqual(cache.flush(), 1)
        self.assertEqual(cache.writes, 1)
        self.assertEqual(len(coll.ops), 1)

    def test_batch_size_triggers_auto_flush(self):
        coll = FakeCollection()
        cache = sc.ScoreCache(enabled=True, namespace="ns", collection=coll,
                              batch_size=2)
        cache.put("600000", "2024-01-02", _payload())
        cache.put("000001", "2024-01-02", _payload())
        self.assertEqual(len(coll.ops), 2)
        self.assertEqual(cache._pending, [])

    def test_unevaluable_results_are_cached_too(self):
        """缺数据的格子也要存：重算会走联网回补，一个段能省几分钟。"""
        coll = FakeCollection()
        cache = sc.ScoreCache(enabled=True, namespace="ns", collection=coll)
        cache.put("600000", "2024-01-02",
                  {"score": 0.5, "evaluable": False, "data_gap": "bars"})
        self.assertEqual(cache.flush(), 1)
        payload = coll.ops[0]._doc["$set"]["payload"]
        self.assertIs(payload["evaluable"], False)
        self.assertEqual(payload["data_gap"], "bars")

    def test_slim_payload_drops_display_fields(self):
        payload = sc.slim_result(_payload())
        self.assertNotIn("summary", payload)
        self.assertNotIn("model_extensions", payload)
        self.assertEqual(payload["score"], 0.7)

    def test_write_failure_only_counts_error(self):
        coll = FakeCollection()
        coll.fail_write = True
        cache = sc.ScoreCache(enabled=True, namespace="ns", collection=coll)
        cache.put("600000", "2024-01-02", _payload())
        with self.assertLogs("backend.engine.score_cache", level="WARNING"):
            self.assertEqual(cache.flush(), 0)   # 失败不返回「写了 0 条」以外的异常
        self.assertEqual(cache.errors, 1)
        self.assertEqual(cache.writes, 0)
        self.assertEqual(cache._pending, [])


class NamespaceTest(unittest.TestCase):
    def test_default_namespace_mentions_collection_weights_and_bars_mode(self):
        with mock.patch("backend.engine.bar_store.COLL", "daily_bars_frozen", create=True):
            name = sc.default_namespace()
        # 集合名仍是第一段（运维按前缀 grep 命名空间清缓存，不能挪位）
        self.assertTrue(name.startswith("daily_bars_frozen:"), name)
        # 形状固定为 集合 : 权重签名 : 取数口径，末段恒为 bo0/bo1
        self.assertRegex(name, r"^daily_bars_frozen:[^:]+:bo[01]$")

    def test_weight_signature_is_stable(self):
        self.assertEqual(sc.weight_signature(), sc.weight_signature())


class BarsModeNamespaceTest(unittest.TestCase):
    """命名空间必须带 K 线来源口径：同一个集合名下，离线快照与联网补齐不是一份数据。

    离线跑只读冻结快照，缺的格子认「当时没有」；联网跑会把缺的格子补回来再算。
    以前两者共用 `<集合>:<权重>`，于是离线跑能静默读到联网跑写下的分。
    """

    def test_offline_and_online_namespaces_differ(self):
        with mock.patch("backend.engine.bar_store.COLL", "daily_bars_frozen",
                        create=True):
            with _offline_env(True):
                offline_name = sc.default_namespace()
            with _offline_env(False):
                online_name = sc.default_namespace()
        self.assertNotEqual(offline_name, online_name)
        # 差异只来自口径标记：集合名与权重签名两段必须完全一样
        self.assertEqual(offline_name.rsplit(":", 1)[0],
                         online_name.rsplit(":", 1)[0])
        self.assertTrue(offline_name.endswith(":bo1"), offline_name)
        self.assertTrue(online_name.endswith(":bo0"), online_name)

    def test_namespace_is_stable_within_one_mode(self):
        with mock.patch("backend.engine.bar_store.COLL", "daily_bars_frozen",
                        create=True):
            with _offline_env(True):
                first = sc.default_namespace()
                second = sc.default_namespace()
                # 空 namespace 的 ScoreCache 走同一个默认值（构造时不连库）
                from_cache = sc.ScoreCache(enabled=False).namespace
                exact = f"daily_bars_frozen:{sc.weight_signature()}:bo1"
        self.assertEqual(first, second)
        self.assertEqual(from_cache, first)
        # 逐字节钉死形状：口径是布尔值，不含时间/快照末日之类会漂的分量
        self.assertEqual(first, exact)

    def test_extra_suffix_is_appended_after_mode_token(self):
        tag = "w" + sc.weights_signature({"RSRS择时": -0.5})
        with mock.patch("backend.engine.bar_store.COLL", "daily_bars_frozen",
                        create=True):
            with _offline_env(True):
                base = sc.default_namespace()
                exact = sc.default_namespace(extra=tag)
                padded = sc.default_namespace(extra=f"  {tag}  ")
                blank = sc.default_namespace(extra=" ")   # 空 extra 不追加
        # 完整形状：<集合>:<权重>:<口径>:<extra>，extra 在新标记之后
        self.assertEqual(exact,
                         f"daily_bars_frozen:{sc.weight_signature()}:bo1:{tag}")
        self.assertEqual(exact, f"{base}:{tag}")
        self.assertEqual(padded, exact)          # extra 两端空白照旧被 strip
        self.assertEqual(blank, base)

    def test_entry_written_in_one_mode_is_invisible_in_the_other(self):
        """离线口径写下的分，联网口径必须一条都读不到（查询过滤就不同）。"""
        coll = FakeCollection()
        with mock.patch("backend.engine.bar_store.COLL", "daily_bars_frozen",
                        create=True):
            with _offline_env(True):
                offline_ns = sc.default_namespace()
                writer = sc.ScoreCache(enabled=True, collection=coll)
                writer.put("600000", "2024-01-02", _payload(0.93))
                self.assertEqual(writer.flush(), 1)
                # 同一口径自己还读得到，说明不是把写入弄丢了
                self.assertEqual(
                    sc.ScoreCache(enabled=True, collection=coll)
                    .prefetch("2024-01-02", ["600000"]), 1)
            with _offline_env(False):
                online_ns = sc.default_namespace()
                reader = sc.ScoreCache(enabled=True, collection=coll)
                self.assertEqual(reader.prefetch("2024-01-02", ["600000"]), 0)
                self.assertIsNone(reader.get("600000", "2024-01-02"))
        self.assertNotEqual(offline_ns, online_ns)
        self.assertEqual(writer.namespace, offline_ns)
        self.assertEqual(reader.namespace, online_ns)
        self.assertEqual(coll.docs[0]["namespace"], offline_ns)
        # 挡住它的是查询里的 namespace 过滤，不是 payload 比对
        self.assertEqual(coll.find_calls[0]["namespace"], offline_ns)
        self.assertEqual(coll.find_calls[-1]["namespace"], online_ns)

    def test_mode_token_falls_back_to_online(self):
        """读不到 qbot_strategies（导入失败）时按历史口径降级，不能抛。"""
        with mock.patch.dict(sys.modules,
                             {"backend.engine.qbot_strategies": None}):
            self.assertEqual(sc.bars_mode_token(), "bo0")


class MetricsTest(unittest.TestCase):
    def test_metrics_shape_when_enabled(self):
        cache = sc.ScoreCache(enabled=True, namespace="ns", collection=FakeCollection())
        metrics = cache.metrics()
        self.assertTrue(metrics["enabled"])
        self.assertEqual(metrics["namespace"], "ns")
        for key in ("hits", "misses", "writes", "errors"):
            self.assertIn(key, metrics)

    def test_unavailable_database_disables_silently(self):
        def boom():
            raise RuntimeError("没有库")

        cache = sc.ScoreCache(enabled=True, namespace="ns", db_factory=boom)
        with self.assertLogs("backend.engine.score_cache", level="WARNING"):
            self.assertEqual(cache.prefetch("2024-01-02", ["600000"]), 0)
        self.assertEqual(cache.state, "failed")
        self.assertIsNone(cache.get("600000", "2024-01-02"))


if __name__ == "__main__":
    unittest.main()
