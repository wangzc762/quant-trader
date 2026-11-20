"""`score_cache` 的**数据指纹**：命名空间里的数据版本、写入落字段、旧条目告警。

要防的 bug（2026-11-20 实测）：库里 `daily_bars` 的内容变过（快照被清理、复权口径
改写）之后，`default_namespace()` 一个字都不变 —— 同一段回测开缓存读到 ret −3.99，
冷跑与关缓存都是 −1.85。所以命名空间必须带「数据版本」，且必须在指纹取不到时
保持改造前的形状，否则离线机器/单测里所有缓存都会换名字、等于白跑。

全部用假集合，不连 Mongo。
"""

import contextlib
import types
import unittest
from unittest import mock

import backend.engine as backend_engine
from backend.engine import score_cache as sc

LOGGER = "backend.engine.score_cache"
# 一个真实形状的指纹：<文档数>-<最大日期>
FP = "700385-2026-11-06"


# ---------------------------------------------------------------- 假集合 / 工具
class FakeBars:
    """`daily_bars` 的最小替身：只实现指纹用到的三个接口。"""

    def __init__(self, docs=None, count=0, estimate_error=False,
                 count_error=False, find_error=False):
        self.docs = list(docs or [])
        self.count = count
        self.estimate_error = estimate_error
        self.count_error = count_error
        self.find_error = find_error
        self.calls = {"estimated": 0, "count": 0, "find_one": 0}
        self.last_sort = None

    def estimated_document_count(self):
        self.calls["estimated"] += 1
        if self.estimate_error:
            raise RuntimeError("估算接口不支持")
        return self.count

    def count_documents(self, query):
        self.calls["count"] += 1
        if self.count_error:
            raise RuntimeError("count 也挂了")
        return self.count

    def find_one(self, query, projection=None, sort=None):
        self.calls["find_one"] += 1
        if self.find_error:
            raise RuntimeError("查询挂了")
        matches = [dict(doc) for doc in self.docs if _matches(doc, query)]
        if sort:
            self.last_sort = sort
            for field, direction in reversed(sort):
                matches.sort(key=lambda doc: str(doc.get(field) or ""),
                             reverse=direction < 0)
        return matches[0] if matches else None


def _matches(doc, query):
    """只解释本文件用到的查询算子：等值、$exists、$ne、$in。"""
    for key, expected in query.items():
        if isinstance(expected, dict):
            if "$exists" in expected and (key in doc) != bool(expected["$exists"]):
                return False
            if "$ne" in expected and doc.get(key) == expected["$ne"]:
                return False
            if "$in" in expected and doc.get(key) not in expected["$in"]:
                return False
        elif doc.get(key) != expected:
            return False
    return True


class FakeCacheCollection:
    """`score_cache` 集合替身：find / find_one / bulk_write / create_index。"""

    def __init__(self, docs=None):
        self.docs = list(docs or [])
        self.ops = []
        self.calls = {"find": 0, "find_one": 0, "bulk_write": 0}

    def create_index(self, keys, unique=False):
        return None

    def find(self, query, projection=None):
        self.calls["find"] += 1
        return [{"code": doc["code"], "payload": doc.get("payload")}
                for doc in self.docs if _matches(doc, query)]

    def find_one(self, query, projection=None, sort=None):
        self.calls["find_one"] += 1
        matches = [dict(doc) for doc in self.docs if _matches(doc, query)]
        if sort:
            for field, direction in reversed(sort):
                matches.sort(key=lambda doc: str(doc.get(field) or ""),
                             reverse=direction < 0)
        return matches[0] if matches else None

    def bulk_write(self, ops, ordered=False):
        self.calls["bulk_write"] += 1
        self.ops.extend(ops)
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
    return {"score": score, "evaluable": True,
            "signals": [{"name": "布林线均值回归", "vote": 1}]}


def _legacy_namespace(extra: str = "") -> str:
    """改造前 `default_namespace` 的实现，逐字符对照用。"""
    try:
        from backend.engine import bar_store

        coll = getattr(bar_store, "COLL", "daily_bars")
    except Exception:  # noqa: BLE001
        coll = "daily_bars"
    base = f"{coll}:{sc.weight_signature()}:{sc.bars_mode_token()}"
    tag = str(extra or "").strip()
    return f"{base}:{tag}" if tag else base


class ScoreCacheFingerprintNamespaceTest(unittest.TestCase):
    """命名空间形状：指纹可用时多一段，取不到时与旧实现逐字符一致。"""

    def setUp(self):
        sc._FINGERPRINTS.clear()
        sc._FINGERPRINT_MISSES.clear()

    def tearDown(self):
        sc._FINGERPRINTS.clear()
        sc._FINGERPRINT_MISSES.clear()

    def test_empty_fingerprint_matches_legacy_implementation(self):
        tag = "w" + sc.weights_signature({"RSRS择时": -0.5})
        with mock.patch("backend.engine.bar_store.COLL", "daily_bars_frozen",
                        create=True), \
                mock.patch.object(sc, "data_fingerprint", return_value=""):
            plain = sc.default_namespace()
            self.assertEqual(plain,
                             f"daily_bars_frozen:{sc.weight_signature()}"
                             f":{sc.bars_mode_token()}")
            for extra in ("", "   ", tag, f"  {tag}  "):
                self.assertEqual(sc.default_namespace(extra=extra),
                                 _legacy_namespace(extra), extra)
            # 不该留下空段（``...:bo0::tag``）
            self.assertNotIn("::", sc.default_namespace(extra=tag))

    def test_fingerprint_goes_after_bars_mode_token(self):
        with mock.patch("backend.engine.bar_store.COLL", "daily_bars_frozen",
                        create=True), \
                mock.patch.object(sc, "data_fingerprint", return_value=FP):
            name = sc.default_namespace()
        self.assertEqual(
            name,
            f"daily_bars_frozen:{sc.weight_signature()}:{sc.bars_mode_token()}:{FP}")
        self.assertRegex(name, r":bo[01]:700385-2026-11-06$")

    def test_extra_stays_last_when_fingerprint_present(self):
        tag = "w" + sc.weights_signature({"RSRS择时": -0.5})
        with mock.patch("backend.engine.bar_store.COLL", "daily_bars_frozen",
                        create=True), \
                mock.patch.object(sc, "data_fingerprint", return_value=FP):
            base = sc.default_namespace()
            with_extra = sc.default_namespace(extra=f"  {tag}  ")
        self.assertEqual(with_extra, f"{base}:{tag}")
        self.assertTrue(with_extra.endswith(f":{FP}:{tag}"), with_extra)

    def test_data_version_change_moves_the_namespace(self):
        """换了一份数据 → 命名空间跟着换：旧条目靠查询过滤就命中不到。"""
        with mock.patch("backend.engine.bar_store.COLL", "daily_bars_frozen",
                        create=True):
            with mock.patch.object(sc, "data_fingerprint", return_value=FP):
                old = sc.default_namespace()
            with mock.patch.object(sc, "data_fingerprint",
                                   return_value="701002-2026-11-07"):
                new = sc.default_namespace()
        self.assertNotEqual(old, new)
        # 差异只在第 4 段；集合名/权重/口径三段必须一模一样
        self.assertEqual(old.split(":")[:3], new.split(":")[:3])


class ScoreCacheFingerprintDataTest(unittest.TestCase):
    """`data_fingerprint()`：取值口径 + 任何异常都退化成空串。"""

    NS = "daily_bars_fp"

    def setUp(self):
        sc._FINGERPRINTS.clear()
        sc._FINGERPRINT_MISSES.clear()

    def tearDown(self):
        sc._FINGERPRINTS.clear()
        sc._FINGERPRINT_MISSES.clear()

    @contextlib.contextmanager
    def _fake_bars(self, coll):
        with mock.patch("backend.engine.bar_store.COLL", self.NS, create=True), \
                mock.patch("backend.db.get_db", return_value={self.NS: coll}):
            yield coll

    def test_returns_document_count_and_latest_date(self):
        coll = FakeBars(docs=[{"date": "2024-01-02"}, {"date": "2026-11-06"}],
                        count=700385)
        with self._fake_bars(coll):
            self.assertEqual(sc.data_fingerprint(), "700385-2026-11-06")
        # 最大日期由库按 date 倒序给出，不依赖文档顺序
        self.assertEqual(coll.last_sort, [("date", -1)])

    def test_fingerprint_is_cached_for_the_process(self):
        """一次跑批里命名空间不能变：变了就会把结果写进两个 namespace。"""
        coll = FakeBars(docs=[{"date": "2024-01-02"}], count=10)
        with self._fake_bars(coll):
            self.assertEqual(sc.data_fingerprint(), "10-2024-01-02")
            self.assertEqual(sc.data_fingerprint(), "10-2024-01-02")
        self.assertEqual(coll.calls["estimated"], 1)
        self.assertEqual(coll.calls["find_one"], 1)

    def test_estimated_count_falls_back_to_count_documents(self):
        coll = FakeBars(docs=[{"date": "2024-01-02"}], count=42,
                        estimate_error=True)
        with self._fake_bars(coll):
            self.assertEqual(sc.data_fingerprint(), "42-2024-01-02")
        self.assertEqual(coll.calls["count"], 1)

    def test_missing_collection_attribute_returns_empty(self):
        """`bar_store` 上没有 `COLL`（或为空）→ 空指纹，且不该去连库。"""
        with mock.patch.object(backend_engine, "bar_store",
                               types.SimpleNamespace(), create=True), \
                mock.patch("backend.db.get_db") as get_db:
            self.assertEqual(sc.data_fingerprint(), "")
        get_db.assert_not_called()
        with mock.patch("backend.engine.bar_store.COLL", "", create=True), \
                mock.patch("backend.db.get_db") as get_db:
            self.assertEqual(sc.data_fingerprint(), "")
        get_db.assert_not_called()

    def test_query_errors_return_empty(self):
        with self._fake_bars(FakeBars(docs=[{"date": "2024-01-02"}], count=5,
                                      find_error=True)):
            self.assertEqual(sc.data_fingerprint(), "")
        # 估算与全量 count 都失败：一路抛到外层，仍然只是空指纹
        sc._FINGERPRINT_MISSES.clear()
        with self._fake_bars(FakeBars(count=5, estimate_error=True,
                                      count_error=True)):
            self.assertEqual(sc.data_fingerprint(), "")
        self.assertIn(self.NS, sc._FINGERPRINT_MISSES)

    def test_empty_collection_returns_empty(self):
        with self._fake_bars(FakeBars(count=0)):
            self.assertEqual(sc.data_fingerprint(), "")
        # 有条数但取不到 date（脏文档）同样算「取不到」
        with self._fake_bars(FakeBars(docs=[{"code": "600000"}], count=7)):
            self.assertEqual(sc.data_fingerprint(), "")

    def test_no_database_returns_empty(self):
        with mock.patch("backend.engine.bar_store.COLL", self.NS, create=True), \
                mock.patch("backend.db.get_db", return_value=None):
            self.assertEqual(sc.data_fingerprint(), "")

    def test_failure_cools_down_instead_of_blocking_every_time(self):
        """一次 DNS 抽风既不该把命名空间永久钉回旧形状，也不该让每个实例都等一遍。"""
        coll = FakeBars(docs=[{"date": "2024-01-02"}], count=5, find_error=True)
        with self._fake_bars(coll):
            self.assertEqual(sc.data_fingerprint(), "")
            calls = dict(coll.calls)
            # 冷却期内直接返回，连库都不碰：库不可达时每次重试都是一个完整超时
            self.assertEqual(sc.data_fingerprint(), "")
            self.assertEqual(coll.calls, calls)
            # 冷却到期后自己纠正回来（不重启进程、不换集合名）
            sc._FINGERPRINT_MISSES[self.NS] -= sc.FINGERPRINT_RETRY_SECONDS + 1
            coll.find_error = False
            self.assertEqual(sc.data_fingerprint(), "5-2024-01-02")
        self.assertNotIn(self.NS, sc._FINGERPRINT_MISSES)

    def test_missing_database_cools_down_too(self):
        """`get_db()` 不可达是最贵的一种失败：两个实例只许等一次。"""
        with mock.patch("backend.engine.bar_store.COLL", self.NS, create=True), \
                mock.patch("backend.db.get_db", return_value=None) as get_db:
            self.assertEqual(sc.data_fingerprint(), "")
            self.assertEqual(sc.data_fingerprint(), "")
        self.assertEqual(get_db.call_count, 1)


class ScoreCacheFingerprintWarnTest(unittest.TestCase):
    """显式 namespace 的旧条目体检：该响的时候响一次，不该响的时候绝不出声。"""

    NS = "explicit_frozen"

    def setUp(self):
        sc._FINGERPRINTS.clear()
        sc._FINGERPRINT_MISSES.clear()
        sc._STALE_CHECKED_NAMESPACES.clear()

    def tearDown(self):
        sc._FINGERPRINTS.clear()
        sc._FINGERPRINT_MISSES.clear()
        sc._STALE_CHECKED_NAMESPACES.clear()

    @contextlib.contextmanager
    def _fingerprint(self, value=FP):
        with mock.patch.object(sc, "data_fingerprint", return_value=value):
            yield value

    def test_stale_explicit_namespace_warns_once(self):
        coll = FakeCacheCollection([
            {"namespace": self.NS, "date": "2024-01-02", "code": "600000",
             "payload": _payload(0.11), "fingerprint": "100-2024-01-01"},
        ])
        with self._fingerprint():
            first = sc.ScoreCache(enabled=True, namespace=self.NS, collection=coll)
            with self.assertLogs(LOGGER, level="WARNING") as logs:
                self.assertEqual(first.prefetch("2024-01-02", ["600000"]), 1)
            warnings = [line for line in logs.output if "另一份数据" in line]
            self.assertEqual(len(warnings), 1)
            self.assertIn("新的 namespace", warnings[0])
            # 同一进程里的第二个实例：不再告警，也不再查库（每进程一次）
            second = sc.ScoreCache(enabled=True, namespace=self.NS, collection=coll)
            with self.assertNoLogs(LOGGER, level="WARNING"):
                second.prefetch("2024-01-02", ["600000"])
        self.assertEqual(coll.calls["find_one"], 1)

    def test_legacy_docs_without_fingerprint_do_not_warn(self):
        """改造前的老条目没有 fingerprint 字段 = 版本未知，不能当成旧数据报警。"""
        coll = FakeCacheCollection([
            {"namespace": self.NS, "date": "2024-01-02", "code": "600000",
             "payload": _payload(0.11)},
        ])
        with self._fingerprint():
            cache = sc.ScoreCache(enabled=True, namespace=self.NS, collection=coll)
            with self.assertNoLogs(LOGGER, level="WARNING"):
                self.assertEqual(cache.prefetch("2024-01-02", ["600000"]), 1)
        self.assertEqual(coll.calls["find_one"], 1)      # 体检过，但判断为「未知」

    def test_matching_fingerprint_does_not_warn(self):
        coll = FakeCacheCollection([
            {"namespace": self.NS, "date": "2024-01-02", "code": "600000",
             "payload": _payload(0.11), "fingerprint": FP},
        ])
        with self._fingerprint():
            cache = sc.ScoreCache(enabled=True, namespace=self.NS, collection=coll)
            with self.assertNoLogs(LOGGER, level="WARNING"):
                cache.prefetch("2024-01-02", ["600000"])

    def test_default_namespace_never_warns(self):
        """默认名字里已经有指纹，旧数据落在别的名字下 —— 根本不查、不告警。"""
        coll = FakeCacheCollection()
        with self._fingerprint():
            cache = sc.ScoreCache(enabled=True, collection=coll)
            coll.docs.append({"namespace": cache.namespace, "date": "2024-01-02",
                              "code": "600000", "payload": _payload(0.5),
                              "fingerprint": "1-1999-01-01"})
            with self.assertNoLogs(LOGGER, level="WARNING"):
                self.assertEqual(cache.prefetch("2024-01-02", ["600000"]), 1)
        self.assertEqual(coll.calls["find_one"], 0)

    def test_unknown_current_fingerprint_does_not_warn(self):
        """当前数据版本都拿不到时无从判断，宁可不报。"""
        coll = FakeCacheCollection([
            {"namespace": self.NS, "date": "2024-01-02", "code": "600000",
             "payload": _payload(0.11), "fingerprint": "100-2024-01-01"},
        ])
        with self._fingerprint(""):
            cache = sc.ScoreCache(enabled=True, namespace=self.NS, collection=coll)
            with self.assertNoLogs(LOGGER, level="WARNING"):
                cache.prefetch("2024-01-02", ["600000"])
        self.assertEqual(coll.calls["find_one"], 0)


class ScoreCacheFingerprintWriteTest(unittest.TestCase):
    """写入路径把数据版本落到文档上；默认命名空间下旧数据的条目读不到。"""

    def setUp(self):
        sc._FINGERPRINTS.clear()
        sc._FINGERPRINT_MISSES.clear()
        sc._STALE_CHECKED_NAMESPACES.clear()

    def tearDown(self):
        sc._FINGERPRINTS.clear()
        sc._FINGERPRINT_MISSES.clear()
        sc._STALE_CHECKED_NAMESPACES.clear()

    def test_flush_stores_fingerprint_on_every_doc(self):
        coll = FakeCacheCollection()
        with mock.patch.object(sc, "data_fingerprint", return_value=FP):
            cache = sc.ScoreCache(enabled=True, namespace="frozen", collection=coll)
            cache.put("600000", "2024-01-02", _payload())
            cache.put("000001", "2024-01-02", _payload())
            self.assertEqual(cache.flush(), 2)
        self.assertEqual([doc["fingerprint"] for doc in coll.docs], [FP, FP])

    def test_flush_omits_fingerprint_when_unknown(self):
        """拿不到版本就不写字段：写空串会被 `$ne` 认成「旧数据」，是误报。"""
        coll = FakeCacheCollection()
        with mock.patch.object(sc, "data_fingerprint", return_value=""):
            cache = sc.ScoreCache(enabled=True, namespace="frozen", collection=coll)
            cache.put("600000", "2024-01-02", _payload())
            self.assertEqual(cache.flush(), 1)
        self.assertNotIn("fingerprint", coll.docs[0])

    def test_entries_from_another_data_version_are_not_hit(self):
        """回归用例：数据变了之后，同一段回测不能再命中旧数据算的条目。"""
        coll = FakeCacheCollection()
        with mock.patch.object(sc, "data_fingerprint", return_value=FP):
            writer = sc.ScoreCache(enabled=True, collection=coll)
            writer.put("600000", "2024-01-02", _payload(0.93))
            self.assertEqual(writer.flush(), 1)
            # 同一份数据再看一次：命中（说明不是把写入弄丢了）
            self.assertEqual(sc.ScoreCache(enabled=True, collection=coll)
                             .prefetch("2024-01-02", ["600000"]), 1)
        with mock.patch.object(sc, "data_fingerprint",
                               return_value="701002-2026-11-07"):
            reader = sc.ScoreCache(enabled=True, collection=coll)
            self.assertEqual(reader.prefetch("2024-01-02", ["600000"]), 0)
            self.assertIsNone(reader.get("600000", "2024-01-02"))
        self.assertNotEqual(writer.namespace, reader.namespace)
        self.assertEqual(coll.docs[0]["namespace"], writer.namespace)


if __name__ == "__main__":
    unittest.main()
