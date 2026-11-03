"""``llm_usage.summarize`` 扩展字段单测：by_scene / by_model / failures。

全部使用假的 Mongo 集合与假查询结果，不连真实数据库。

跑法：``python -m unittest backend.tests.test_llm_usage_summary -v``
"""
import unittest
from unittest.mock import patch

from backend.engine import llm_usage


def _doc(model, scene, latency_ms, prompt_tokens, completion_tokens,
         ok=True, error=None, created_at="2026-11-03T00:00:00.000+00:00"):
    """一条 ``token_usage`` 文档，字段与 ``record()`` 实际写入的一致。"""
    return {
        "model": model,
        "scene": scene,
        "latency_ms": latency_ms,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "ok": ok,
        "error": error,
        "created_at": created_at,
    }


def _aggregate_rows(docs):
    """模拟生产聚合管道的 ``$group`` 结果：按 model + scene 分组。

    算法与 ``summarize`` 里的 pipeline 一一对应（n / 三个 token 求和 /
    latency_sum / avg_latency_ms / ok_count），排序也一致：
    ``n`` 降序，再按 model、scene 升序。
    """
    buckets: dict = {}
    for doc in docs:
        key = (doc.get("model", ""), doc.get("scene", ""))
        bucket = buckets.setdefault(key, {
            "_id": {"model": key[0], "scene": key[1]},
            "n": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "latency_sum": 0,
            "ok_count": 0,
            "latencies": [],
        })
        bucket["n"] += 1
        bucket["prompt_tokens"] += doc.get("prompt_tokens") or 0
        bucket["completion_tokens"] += doc.get("completion_tokens") or 0
        bucket["total_tokens"] += doc.get("total_tokens") or 0
        bucket["latency_sum"] += doc.get("latency_ms") or 0
        if doc.get("latency_ms") is not None:
            bucket["latencies"].append(doc["latency_ms"])
        if doc.get("ok") is True:
            bucket["ok_count"] += 1

    rows = []
    for bucket in buckets.values():
        latencies = bucket.pop("latencies")
        bucket["avg_latency_ms"] = (sum(latencies) / len(latencies)
                                    if latencies else None)
        rows.append(bucket)
    rows.sort(key=lambda row: (-row["n"], row["_id"]["model"],
                               row["_id"]["scene"]))
    return rows


class _FakeCursor:
    """极简游标：支持 ``sort()`` / ``limit()`` 链式调用和迭代。

    ``honor_sort=False`` 用来模拟「驱动/假对象没按约定排序、截断」，
    验证 ``summarize`` 自己也会按时间倒序兜底。
    """

    def __init__(self, docs, honor_sort=True):
        self.docs = list(docs)
        self.honor_sort = honor_sort
        self.sort_spec = None
        self.limit_n = None

    def sort(self, key, direction):
        self.sort_spec = (key, direction)
        if self.honor_sort:
            self.docs.sort(key=lambda doc: str(doc.get(key) or ""),
                           reverse=direction < 0)
        return self

    def limit(self, n):
        self.limit_n = n
        if self.honor_sort:
            self.docs = self.docs[:n]
        return self

    def __iter__(self):
        return iter(self.docs)


class _FakeCollection:
    """只实现 summarize 用到的 ``aggregate`` / ``find``。"""

    def __init__(self, docs=(), aggregate_rows=None, honor_sort=True):
        self.docs = list(docs)
        self.aggregate_rows = (_aggregate_rows(self.docs)
                               if aggregate_rows is None
                               else list(aggregate_rows))
        self.pipelines: list = []
        self.find_queries: list = []
        self.last_cursor = None
        self.honor_sort = honor_sort

    def aggregate(self, pipeline):
        self.pipelines.append(pipeline)
        return list(self.aggregate_rows)

    def find(self, query):
        self.find_queries.append(query)
        since = (query.get("created_at") or {}).get("$gte")
        docs = [doc for doc in self.docs
                if doc.get("ok") is False
                and (since is None
                     or str(doc.get("created_at") or "") >= since)]
        self.last_cursor = _FakeCursor(docs, honor_sort=self.honor_sort)
        return self.last_cursor

    def insert_one(self, doc):  # summarize 不写库，留着方便调试
        self.docs.append(doc)
        return type("InsertResult", (), {"inserted_id": "fake-id"})()


class _FakeDB:
    def __init__(self, collection):
        self.collection = collection
        self.requested: list = []

    def __getitem__(self, name):
        self.requested.append(name)
        return self.collection


def _summarize(collection, days=7):
    """在打桩的 ``get_db`` 下跑 summarize，返回（结果, 假集合）。"""
    db = _FakeDB(collection)
    with patch("backend.engine.llm_usage.get_db", return_value=db):
        result = llm_usage.summarize(days=days)
    return result, collection


class BySceneAndModelTest(unittest.TestCase):
    """三行原始数据：两个 scene、两个 model、其中一条失败。

    ==============  ==============  =========  ======  ==========  ====
    model           scene           latency    tokens  ok          when
    ==============  ==============  =========  ======  ==========  ====
    deepseek-chat   quick_analysis  1000       100/20  True        01:00
    deepseek-chat   deep_analysis   1001       200/40  True        02:00
    qwen-plus       quick_analysis  3000       300/60  False(E1)   03:00
    ==============  ==============  =========  ======  ==========  ====
    """

    DOCS = [
        _doc("deepseek-chat", "quick_analysis", 1000, 100, 20,
             created_at="2026-11-03T01:00:00.000+00:00"),
        _doc("deepseek-chat", "deep_analysis", 1001, 200, 40,
             created_at="2026-11-03T02:00:00.000+00:00"),
        _doc("qwen-plus", "quick_analysis", 3000, 300, 60, ok=False,
             error="APITimeoutError: timeout",
             created_at="2026-11-03T03:00:00.000+00:00"),
    ]

    def setUp(self):
        self.result, self.collection = _summarize(
            _FakeCollection(docs=self.DOCS), days=7)

    def test_by_scene_counts_tokens_and_latency(self):
        by_scene = self.result["by_scene"]
        self.assertEqual(set(by_scene), {"quick_analysis", "deep_analysis"})
        self.assertEqual(by_scene["quick_analysis"], {
            "n": 2,
            "ok": 1,
            "failed": 1,
            "prompt_tokens": 400,          # 100 + 300
            "completion_tokens": 80,       # 20 + 60
            "total_tokens": 480,           # 120 + 360
            "latency_ms_avg": 2000,        # (1000 + 3000) / 2
        })
        self.assertEqual(by_scene["deep_analysis"], {
            "n": 1,
            "ok": 1,
            "failed": 0,
            "prompt_tokens": 200,
            "completion_tokens": 40,
            "total_tokens": 240,
            "latency_ms_avg": 1001,
        })

    def test_by_model_counts_tokens_and_latency(self):
        by_model = self.result["by_model"]
        self.assertEqual(set(by_model), {"deepseek-chat", "qwen-plus"})
        self.assertEqual(by_model["deepseek-chat"], {
            "n": 2,
            "ok": 2,
            "failed": 0,
            "prompt_tokens": 300,
            "completion_tokens": 60,
            "total_tokens": 360,
            # (1000 + 1001) / 2 = 1000.5 → 四舍五入 1001
            # （内置 round 是银行家舍入，会得到 1000，这里顺带守住口径）
            "latency_ms_avg": 1001,
        })
        self.assertEqual(by_model["qwen-plus"], {
            "n": 1,
            "ok": 0,
            "failed": 1,
            "prompt_tokens": 300,
            "completion_tokens": 60,
            "total_tokens": 360,
            "latency_ms_avg": 3000,
        })

    def test_group_keys_are_exactly_contract_fields(self):
        expected = {"n", "ok", "failed", "prompt_tokens", "completion_tokens",
                    "total_tokens", "latency_ms_avg"}
        for group in list(self.result["by_scene"].values()) + \
                list(self.result["by_model"].values()):
            self.assertEqual(set(group), expected)

    def test_rows_and_total_keep_original_shape(self):
        # 既有字段不能被这次扩展破坏：rows / total 的键与数值保持原样。
        self.assertEqual(self.result["days"], 7)
        self.assertNotIn("error", self.result)
        self.assertEqual(len(self.result["rows"]), 3)
        self.assertEqual(set(self.result["rows"][0]),
                         {"model", "scene", "n", "prompt_tokens",
                          "completion_tokens", "total_tokens",
                          "avg_latency_ms", "ok_rate"})

        first = self.result["rows"][0]      # n 降序 → 同 n，按 model/scene 升序
        self.assertEqual((first["model"], first["scene"]),
                         ("deepseek-chat", "deep_analysis"))
        self.assertEqual((first["n"], first["total_tokens"],
                          first["avg_latency_ms"], first["ok_rate"]),
                         (1, 240, 1001.0, 1.0))

        self.assertEqual(self.result["total"]["n"], 3)
        self.assertEqual(self.result["total"]["prompt_tokens"], 600)
        self.assertEqual(self.result["total"]["completion_tokens"], 120)
        self.assertEqual(self.result["total"]["total_tokens"], 720)
        self.assertEqual(self.result["total"]["avg_latency_ms"], 1667.0)
        self.assertEqual(self.result["total"]["ok_rate"], 0.6667)

    def test_aggregation_pipeline_still_grouped_by_model_and_scene(self):
        pipeline = self.collection.pipelines[0]
        self.assertIn("$gte", pipeline[0]["$match"]["created_at"])
        self.assertEqual(pipeline[1]["$group"]["_id"],
                         {"model": "$model", "scene": "$scene"})


class FailuresTest(unittest.TestCase):
    """``failures``：只含 ok=False、按 created_at 倒序、最多 20 条。"""

    @staticmethod
    def _money_docs():
        return [
            _doc("m", "s", 100, 10, 2, ok=True,
                 created_at="2026-11-03T05:00:00.000+00:00"),
            _doc("m", "s", 200, 10, 2, ok=False, error="E1",
                 created_at="2026-11-03T02:00:00.000+00:00"),
            _doc("m", "s", 300, 10, 2, ok=False, error="E2",
                 created_at="2026-11-03T04:00:00.000+00:00"),
            _doc("m", "s", 400, 10, 2, ok=False, error="E3",
                 created_at="2026-11-03T03:00:00.000+00:00"),
        ]

    def test_only_failed_newest_first(self):
        # honor_sort=False：即使驱动没排序，summarize 也要给出时间倒序。
        collection = _FakeCollection(docs=self._money_docs(),
                                     honor_sort=False)
        result, _ = _summarize(collection)

        self.assertEqual([f["error"] for f in result["failures"]],
                         ["E2", "E3", "E1"])
        self.assertTrue(all(f["created_at"] for f in result["failures"]))
        self.assertEqual([f["latency_ms"] for f in result["failures"]],
                         [300, 400, 200])

    def test_failure_item_has_exact_contract_fields(self):
        result, _ = _summarize(_FakeCollection(docs=self._money_docs()))
        self.assertEqual(result["failures"][0], {
            "model": "m",
            "scene": "s",
            "latency_ms": 300,
            "error": "E2",
            "created_at": "2026-11-03T04:00:00.000+00:00",
        })

    def test_query_filters_failed_and_limits_with_desc_sort(self):
        collection = _FakeCollection(docs=self._money_docs())
        _summarize(collection)

        query = collection.find_queries[0]
        self.assertIs(query["ok"], False)
        self.assertIn("$gte", query["created_at"])
        self.assertEqual(collection.last_cursor.sort_spec, ("created_at", -1))
        self.assertEqual(collection.last_cursor.limit_n,
                         llm_usage.FAILURES_LIMIT)

    def test_keeps_only_latest_20(self):
        docs = [
            _doc("m", "s", i, 10, 2, ok=False, error=f"E{i}",
                 created_at=f"2026-11-03T00:{i:02d}:00.000+00:00")
            for i in range(25)
        ]
        for honor_sort in (True, False):
            with self.subTest(honor_sort=honor_sort):
                result, _ = _summarize(
                    _FakeCollection(docs=docs, honor_sort=honor_sort))
                failures = result["failures"]
                self.assertEqual(len(failures), llm_usage.FAILURES_LIMIT)
                self.assertEqual(failures[0]["error"], "E24")   # 最新
                self.assertEqual(failures[-1]["error"], "E5")   # 第 20 条
                self.assertNotIn("E0", [f["error"] for f in failures])


class EmptyDataTest(unittest.TestCase):
    def test_empty_result_has_zero_value_structure(self):
        result, collection = _summarize(_FakeCollection(docs=[]))

        self.assertEqual(set(result), {"days", "rows", "total", "by_scene",
                                       "by_model", "failures"})
        self.assertNotIn("error", result)
        self.assertEqual(result["days"], 7)
        self.assertEqual(result["rows"], [])
        self.assertEqual(result["total"], {
            "n": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "avg_latency_ms": 0.0,
            "ok_rate": 0.0,
        })
        self.assertEqual(result["by_scene"], {})
        self.assertEqual(result["by_model"], {})
        self.assertEqual(result["failures"], [])
        # 空数据也照常查过一次时间窗，便于以后加索引/监控。
        self.assertIn("$gte", collection.find_queries[0]["created_at"])


class ErrorPathTest(unittest.TestCase):
    def _assert_empty_aggregates(self, result):
        self.assertEqual(result["rows"], [])
        self.assertEqual(result["total"], {})
        self.assertEqual(result["by_scene"], {})
        self.assertEqual(result["by_model"], {})
        self.assertEqual(result["failures"], [])
        self.assertIn("error", result)

    def test_db_exception_returns_error_with_empty_aggregates(self):
        with patch("backend.engine.llm_usage.get_db",
                   side_effect=RuntimeError("mongo down")):
            result = llm_usage.summarize(days=3)

        self._assert_empty_aggregates(result)
        self.assertEqual(result["days"], 3)
        self.assertIn("mongo down", result["error"])

    def test_db_none_returns_error_with_empty_aggregates(self):
        with patch("backend.engine.llm_usage.get_db", return_value=None):
            result = llm_usage.summarize()

        self._assert_empty_aggregates(result)
        self.assertEqual(result["days"], 7)
        self.assertEqual(result["error"], "MongoDB 不可用")

    def test_exception_mid_aggregation_leaves_no_partial_groups(self):
        # 第一条能聚合，第二条是脏数据 → 整体走异常路径，不能漏出半截聚合。
        rows = [_aggregate_rows([_doc("m1", "s1", 100, 10, 2)])[0], "boom"]
        collection = _FakeCollection(docs=[], aggregate_rows=rows)
        result, _ = _summarize(collection)

        self._assert_empty_aggregates(result)
        self.assertIn("AttributeError", result["error"])


class UnknownKeyTest(unittest.TestCase):
    def test_blank_model_and_scene_fall_into_unknown(self):
        docs = [
            _doc("", "", 500, 10, 2),
            _doc("deepseek-chat", "quick_analysis", 700, 10, 2),
        ]
        result, _ = _summarize(_FakeCollection(docs=docs))

        self.assertEqual(set(result["by_scene"]),
                         {"(unknown)", "quick_analysis"})
        self.assertEqual(set(result["by_model"]),
                         {"(unknown)", "deepseek-chat"})
        self.assertEqual(result["by_scene"]["(unknown)"]["n"], 1)
        self.assertEqual(result["by_scene"]["(unknown)"]["latency_ms_avg"], 500)
        # rows 保持原样：空 scene 仍是空字符串，不被改名。
        self.assertIn("", [row["scene"] for row in result["rows"]])


class ZeroValueTest(unittest.TestCase):
    def test_missing_or_none_fields_count_as_zero(self):
        # 历史文档可能缺 token / 延迟字段（或显式 None），一律按 0 处理。
        rows = [{
            "_id": {"model": None, "scene": None},
            "n": 2,
            "prompt_tokens": None,
            "completion_tokens": None,
            "total_tokens": None,
            "latency_sum": None,
            "avg_latency_ms": None,
            "ok_count": 1,
        }]
        result, _ = _summarize(
            _FakeCollection(docs=[], aggregate_rows=rows))

        expected = {
            "n": 2,
            "ok": 1,
            "failed": 1,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "latency_ms_avg": 0,
        }
        self.assertEqual(result["by_scene"]["(unknown)"], expected)
        self.assertEqual(result["by_model"]["(unknown)"], expected)


class LatencyAverageTest(unittest.TestCase):
    def test_latency_average_rounds_half_up(self):
        rows = [
            {"_id": {"model": "a", "scene": "s1"}, "n": 2,
             "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
             "latency_sum": 2001, "avg_latency_ms": 1000.5, "ok_count": 2},
            {"_id": {"model": "b", "scene": "s2"}, "n": 3,
             "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
             "latency_sum": 1000, "avg_latency_ms": 333.3, "ok_count": 3},
        ]
        result, _ = _summarize(
            _FakeCollection(docs=[], aggregate_rows=rows))

        # 1000.5 → 1001（银行家舍入会得到 1000）；333.33… → 333。
        self.assertEqual(result["by_scene"]["s1"]["latency_ms_avg"], 1001)
        self.assertEqual(result["by_scene"]["s2"]["latency_ms_avg"], 333)


if __name__ == "__main__":
    unittest.main()
