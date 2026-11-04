"""metrics_store 历史读数缓存：只加速回测路径，实时路径保持查库。

背景（cProfile）：回测里 `get("fund_flow", code, as_of_date)` 被调 5052 次、
累计 5.2s —— 每次都是「kind/code/date<=as_of 排序限一条」的 Mongo 往返。
按 (kind, code) 一次取回全部行、在内存里 bisect，可以把这条路径压到接近 0。

但实时路径（as_of_date=None）不能吃缓存：它依赖 is_live_stale 判断「库里
最新一条是不是上周的数据」。缓存喂它，停更就会被当成「今天还有数据」。

本文件不连 Mongo：`_coll` 一律 mock。
跑法：python -m unittest backend.tests.test_metrics_store_cache -v
"""
import sys
import types
import unittest
from unittest import mock

# `metrics_store.save()` 在函数体里 `from pymongo import UpdateOne`；本机（无生产
# 依赖）跑测试时 pymongo 可能不存在。这里在有真包时不动，缺包时注入最小桩，
# 只为了让 save 走到 `_coll().bulk_write()` —— 本文件从头到尾没有连库。
try:  # pragma: no cover - 取决于运行环境
    import pymongo  # noqa: F401
except Exception:  # pragma: no cover
    _stub = types.ModuleType("pymongo")

    class _StubUpdateOne:  # noqa: D401 - 测试桩，只承载参数
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    _stub.UpdateOne = _StubUpdateOne
    sys.modules.setdefault("pymongo", _stub)

from backend.engine import metrics_store as ms

KIND = "fund_flow"
CODE = "600519"


def _row(date, **kw):
    r = {"kind": KIND, "code": CODE, "date": date, "buy_elg_amount": 100.0}
    r.update(kw)
    return r


class _Cursor:
    """够用的游标：sort / limit，limit 后可直接 list()。"""

    def __init__(self, rows):
        self.rows = list(rows)

    def sort(self, field, direction=1):
        self.rows.sort(key=lambda r: r.get(field) or "",
                       reverse=(direction < 0))
        return self

    def limit(self, n):
        return self.rows[:n]


class _Coll:
    """只实现 get() 用到的语义：kind/code 过滤、date $lte、{"_id": 0} 投影。"""

    def __init__(self, rows=(), error=None):
        self.rows = [dict(r) for r in rows]
        self.error = error
        self.find_calls = []

    def find(self, query=None, projection=None):
        q = dict(query or {})
        self.find_calls.append((q, projection))
        if self.error is not None:
            raise self.error
        rows = self.rows
        if q.get("kind"):
            rows = [r for r in rows if r.get("kind") == q["kind"]]
        if q.get("code"):
            rows = [r for r in rows if r.get("code") == q["code"]]
        if isinstance(q.get("date"), dict) and "$lte" in q["date"]:
            rows = [r for r in rows if r["date"] <= q["date"]["$lte"]]
        if projection == {"_id": 0}:
            rows = [{k: v for k, v in r.items() if k != "_id"} for r in rows]
        return _Cursor(rows)

    def bulk_write(self, ops, ordered=False):
        """save() 用；只有计数被读，所以按 upsert 次数记账即可。"""
        n = len(list(ops))
        return mock.Mock(upserted_count=n, modified_count=0)


class _CacheTest(unittest.TestCase):
    """每个用例前后都清缓存，避免模块级状态串味。"""

    def setUp(self):
        ms.reset_metrics_cache()
        self.addCleanup(ms.reset_metrics_cache)

    def _coll(self, rows=(), error=None):
        coll = _Coll(rows, error)
        p = mock.patch.object(ms, "_coll", return_value=coll)
        p.start()
        self.addCleanup(p.stop)
        return coll


class HistoricalPathTest(_CacheTest):

    def test_second_get_comes_from_cache(self):
        coll = self._coll([_row("2026-07-28"), _row("2026-07-29"),
                           _row("2026-07-30")])

        first = ms.get(KIND, CODE, "2026-07-30")
        self.assertIsNotNone(first)
        self.assertEqual(first["date"], "2026-07-30")
        self.assertEqual(len(coll.find_calls), 1, "第一次必须查库")
        self.assertEqual(ms.cache_stats(), {"hit": 0, "miss": 1})

        second = ms.get(KIND, CODE, "2026-07-30")
        self.assertEqual(second, first)
        self.assertEqual(len(coll.find_calls), 1, "第二次不该再查库")
        self.assertEqual(ms.cache_stats(), {"hit": 1, "miss": 1})

    def test_history_reads_whole_series_without_date_filter(self):
        """一次取回该标的全部行，而不是每次日期一条查询。"""
        coll = self._coll([_row("2026-07-30")])
        ms.get(KIND, CODE, "2026-07-30")
        query, projection = coll.find_calls[0]
        self.assertEqual(query, {"kind": KIND, "code": CODE})
        self.assertNotIn("date", query, "历史路径不该再带 $lte 过滤")
        self.assertEqual(projection, {"_id": 0}, "ObjectId 不能进业务")

    def test_code_suffix_shares_one_entry(self):
        """600519 与 600519.SH 是同一只标的，归一化后应共用一个缓存条目。"""
        coll = self._coll([_row("2026-07-30")])
        ms.get(KIND, "600519.SH", "2026-07-30")
        ms.get(KIND, "600519", "2026-07-30")
        self.assertEqual(len(coll.find_calls), 1)
        self.assertEqual(ms.cache_stats()["hit"], 1)

    def test_rows_are_ascending_and_reused(self):
        coll = self._coll([_row("2026-07-31"), _row("2026-07-29"),
                           _row("2026-07-30")])
        rows = ms._rows_for(KIND, CODE)
        self.assertEqual([r["date"] for r in rows],
                         ["2026-07-29", "2026-07-30", "2026-07-31"],
                         "bisect 要求升序")
        self.assertIs(ms._rows_for(KIND, CODE), rows, "第二次应拿到同一份")
        self.assertEqual(len(coll.find_calls), 1)


class GapToleranceTest(_CacheTest):
    """max_gap_days 的边界：7 天容忍、8 天不冒充。"""

    def test_gap_7_passes_gap_8_returns_none(self):
        coll = self._coll([_row("2026-07-30")])
        self.assertIsNotNone(ms.get(KIND, CODE, "2026-08-06"), "差 7 天，容忍")
        self.assertIsNone(ms.get(KIND, CODE, "2026-08-07"), "差 8 天，必须 None")
        self.assertEqual(len(coll.find_calls), 1, "两次判定都基于同一份缓存行")

    def test_max_gap_days_zero_requires_same_day(self):
        self._coll([_row("2026-07-30")])
        self.assertIsNotNone(ms.get(KIND, CODE, "2026-07-30", max_gap_days=0))
        self.assertIsNone(ms.get(KIND, CODE, "2026-07-29", max_gap_days=0))


class LivePathTest(_CacheTest):
    """实时路径不碰缓存：每次都查库，计数不增长。"""

    def test_live_read_queries_db_every_time(self):
        coll = self._coll([_row("2026-10-21"), _row("2026-10-20")])
        with mock.patch("backend.engine.trade_calendar.last_settled_trading_day",
                        return_value="2026-10-22"):
            self.assertIsNotNone(ms.get(KIND, CODE))
            self.assertIsNotNone(ms.get(KIND, CODE))
        self.assertEqual(len(coll.find_calls), 2, "实时路径每次都查库")
        self.assertEqual(ms.cache_stats(), {"hit": 0, "miss": 0},
                         "实时路径不该动缓存计数")
        self.assertNotIn("date", coll.find_calls[0][0])

    def test_live_read_still_rejects_stale_row(self):
        """停更数据在实时路径仍必须被拒 —— 缓存不能绕过新鲜度判断。"""
        self._coll([_row("2026-09-25")])
        with mock.patch("backend.engine.trade_calendar.last_settled_trading_day",
                        return_value="2026-10-22"):
            self.assertIsNone(ms.get(KIND, CODE))

    def test_live_read_is_not_served_by_history_cache(self):
        """历史路径先缓存了旧行，实时读取也不能被它影响。"""
        coll = self._coll([_row("2026-09-25")])
        self.assertIsNotNone(ms.get(KIND, CODE, "2026-09-28"), "历史：3 天内")
        with mock.patch("backend.engine.trade_calendar.last_settled_trading_day",
                        return_value="2026-10-22"):
            self.assertIsNone(ms.get(KIND, CODE), "实时：落后 27 天，必须拒")
        self.assertEqual(len(coll.find_calls), 2)


class TTLTest(_CacheTest):

    def test_entry_expires_after_ttl(self):
        coll = self._coll([_row("2026-07-30")])
        clock = mock.MagicMock()
        clock.time.return_value = 1000.0
        with mock.patch.object(ms, "time", clock):
            ms.get(KIND, CODE, "2026-07-30")
            clock.time.return_value = 1000.0 + ms._ROWS_CACHE_TTL - 1
            ms.get(KIND, CODE, "2026-07-30")
            self.assertEqual(len(coll.find_calls), 1, "TTL 内应命中")
            self.assertEqual(ms.cache_stats()["hit"], 1)

            clock.time.return_value = 1000.0 + ms._ROWS_CACHE_TTL
            ms.get(KIND, CODE, "2026-07-30")
        self.assertEqual(len(coll.find_calls), 2, "到期后必须重新查库")
        self.assertEqual(ms.cache_stats(), {"hit": 1, "miss": 2})


class FailureTest(_CacheTest):

    def test_query_error_is_not_cached_and_is_retried(self):
        coll = self._coll([_row("2026-07-30")], error=RuntimeError("mongo 抖了"))
        self.assertIsNone(ms.get(KIND, CODE, "2026-07-30"))
        self.assertEqual(len(coll.find_calls), 1)
        self.assertEqual(len(ms._rows_cache), 0, "故障不能被写进缓存")
        self.assertEqual(ms.cache_stats()["miss"], 1)

        coll.error = None
        row = ms.get(KIND, CODE, "2026-07-30")
        self.assertIsNotNone(row, "下一次必须重试，不能被故障缓存 5 分钟")
        self.assertEqual(len(coll.find_calls), 2)


class ResetTest(_CacheTest):

    def test_reset_clears_rows_and_counters_then_refills(self):
        coll = self._coll([_row("2026-07-30")])
        ms.get(KIND, CODE, "2026-07-30")
        ms.get(KIND, CODE, "2026-07-30")
        self.assertEqual(ms.cache_stats(), {"hit": 1, "miss": 1})

        ms.reset_metrics_cache()

        self.assertEqual(ms.cache_stats(), {"hit": 0, "miss": 0})
        self.assertEqual(len(ms._rows_cache), 0)
        self.assertIsNotNone(ms.get(KIND, CODE, "2026-07-30"), "清空后还能再填")
        self.assertEqual(len(coll.find_calls), 2)
        self.assertEqual(ms.cache_stats(), {"hit": 0, "miss": 1})

    def test_cache_stats_returns_independent_copy(self):
        snapshot = ms.cache_stats()
        snapshot["hit"] = 999
        snapshot["new_key"] = 1
        current = ms.cache_stats()
        self.assertEqual(current, {"hit": 0, "miss": 0})
        self.assertNotIn("new_key", current)
        self.assertIsNot(ms.cache_stats(), ms.cache_stats(), "每次返回新 dict")


class CapacityTest(_CacheTest):

    def test_lru_cap_keeps_most_recently_used(self):
        self._coll([_row("2026-07-30")])
        for i in range(ms._ROWS_CACHE_MAX):
            ms.get(KIND, f"{i:06d}", "2026-07-30")
        self.assertEqual(len(ms._rows_cache), ms._ROWS_CACHE_MAX)

        # 摸一下最早进来的那条 —— LRU 下它不再是最该淘汰的
        ms.get(KIND, "000000", "2026-07-30")
        ms.get(KIND, "000512", "2026-07-30")     # 第 513 条，必须挤掉一个

        self.assertEqual(len(ms._rows_cache), ms._ROWS_CACHE_MAX, "不能超上限")
        self.assertIn((KIND, "000000"), ms._rows_cache, "刚用过的不该被淘汰")
        self.assertNotIn((KIND, "000001"), ms._rows_cache, "最久未使用的先走")


class RowShapeTest(_CacheTest):

    def test_returned_row_equals_cached_document(self):
        doc = {"_id": "fund_flow_600519_2026-07-30", "kind": KIND,
               "code": CODE, "date": "2026-07-30",
               "buy_elg_amount": 1234.5, "src": "测试"}
        coll = self._coll([doc])

        row = ms.get(KIND, CODE, "2026-07-30")

        self.assertNotIn("_id", row, "投影 {'_id': 0} 不能把 ObjectId 带进业务")
        self.assertEqual(row, {k: v for k, v in doc.items() if k != "_id"})
        self.assertEqual(row["date"], "2026-07-30")
        self.assertEqual(coll.find_calls[0][1], {"_id": 0})

    def test_mutating_returned_row_does_not_poison_cache(self):
        """缓存里的行要活 5 分钟；调用方改一下不该污染后面的读取。"""
        self._coll([_row("2026-07-30", buy_elg_amount=100.0)])
        row = ms.get(KIND, CODE, "2026-07-30")
        row["buy_elg_amount"] = -1.0

        again = ms.get(KIND, CODE, "2026-07-30")

        self.assertIsNot(again, row, "每次返回新的 dict，与缓存解耦")
        self.assertEqual(again["buy_elg_amount"], 100.0)


class SaveInvalidationTest(_CacheTest):
    """save 之后历史读取必须能看见新行，否则回填的 save → get 复查会卡住。"""

    def test_save_invalidates_cached_rows(self):
        coll = self._coll([_row("2026-07-29")])
        self.assertEqual(ms.get(KIND, CODE, "2026-07-30")["date"], "2026-07-29")

        # 库里多了一行（模拟 save 写进去的），save 负责让缓存失效
        coll.rows.append(_row("2026-07-30"))
        n = ms.save(KIND, [{"ts_code": f"{CODE}.SH", "trade_date": "20260730",
                            "buy_elg_amount": 1.0}])
        self.assertEqual(n, 1, "这笔写入应走到 bulk_write")
        self.assertEqual(ms.get(KIND, CODE, "2026-07-30")["date"], "2026-07-30",
                         "save 之后不能还读到旧行")


if __name__ == "__main__":
    unittest.main(verbosity=2)
