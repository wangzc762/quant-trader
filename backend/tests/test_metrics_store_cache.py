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


def _pool_row(code, date, **kw):
    """池快照用的行：code 自己指定，日期照样是 ISO 串。"""
    r = {"kind": KIND, "code": code, "date": date, "buy_elg_amount": 1.0}
    r.update(kw)
    return r


class _Cursor:
    """够用的游标：sort / limit，可 list()，limit() 后直接是 list。"""

    def __init__(self, rows):
        self.rows = list(rows)
        self.sort_spec = None

    def __iter__(self):
        return iter(self.rows)

    def sort(self, spec, direction=1):
        """`sort("date", -1)` 与 `sort([("code", 1), ("date", 1)])` 都支持。

        pymongo 的多键排序是「先按第一个键，相同再比第二个」：从次要键到主要
        键逐键稳定排序即可复现。
        """
        keys = [(spec, direction)] if isinstance(spec, str) else list(spec)
        self.sort_spec = spec
        for field, direc in reversed(keys):
            self.rows.sort(key=lambda r: r.get(field) or "",
                           reverse=(direc < 0))
        return self

    def limit(self, n):
        return self.rows[:n]


class _Coll:
    """只实现被测代码用到的语义：kind/code（含 $in）过滤、date $lte、投影。"""

    def __init__(self, rows=(), error=None):
        self.rows = [dict(r) for r in rows]
        self.error = error
        self.find_calls = []
        self.cursors = []

    def find(self, query=None, projection=None):
        q = dict(query or {})
        self.find_calls.append((q, projection))
        if self.error is not None:
            raise self.error
        rows = self.rows
        if q.get("kind"):
            rows = [r for r in rows if r.get("kind") == q["kind"]]
        code = q.get("code")
        if isinstance(code, dict) and "$in" in code:
            wanted = set(code["$in"])
            rows = [r for r in rows if r.get("code") in wanted]
        elif code:
            rows = [r for r in rows if r.get("code") == code]
        if isinstance(q.get("date"), dict) and "$lte" in q["date"]:
            rows = [r for r in rows if r["date"] <= q["date"]["$lte"]]
        if projection == {"_id": 0}:
            rows = [{k: v for k, v in r.items() if k != "_id"} for r in rows]
        cursor = _Cursor(rows)
        self.cursors.append(cursor)
        return cursor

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
        self.assertEqual(ms.cache_stats(), {"hit": 0, "miss": 1, "snapshot_codes": 0})

        second = ms.get(KIND, CODE, "2026-07-30")
        self.assertEqual(second, first)
        self.assertEqual(len(coll.find_calls), 1, "第二次不该再查库")
        self.assertEqual(ms.cache_stats(), {"hit": 1, "miss": 1, "snapshot_codes": 0})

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
        self.assertEqual(ms.cache_stats(), {"hit": 0, "miss": 0, "snapshot_codes": 0},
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
        self.assertEqual(ms.cache_stats(), {"hit": 1, "miss": 2, "snapshot_codes": 0})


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
        self.assertEqual(ms.cache_stats(), {"hit": 1, "miss": 1, "snapshot_codes": 0})

        ms.reset_metrics_cache()

        self.assertEqual(ms.cache_stats(), {"hit": 0, "miss": 0, "snapshot_codes": 0})
        self.assertEqual(len(ms._rows_cache), 0)
        self.assertIsNotNone(ms.get(KIND, CODE, "2026-07-30"), "清空后还能再填")
        self.assertEqual(len(coll.find_calls), 2)
        self.assertEqual(ms.cache_stats(), {"hit": 0, "miss": 1, "snapshot_codes": 0})

    def test_cache_stats_returns_independent_copy(self):
        snapshot = ms.cache_stats()
        snapshot["hit"] = 999
        snapshot["new_key"] = 1
        current = ms.cache_stats()
        self.assertEqual(current, {"hit": 0, "miss": 0, "snapshot_codes": 0})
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


class PreloadTest(_CacheTest):
    """股票池快照：整池一次 find 取回，之后全部命中，不吃 TTL / LRU。

    背景：277 只 / 3 年的回测里，193 只 ETF 会展开出数千个成分股 code，512 条
    LRU 把池内标的（每只约 726 行）反复挤出重取，实测 miss=20470。快照按
    「本次 universe」整体装入，命中路径与 LRU 共用 hit 计数。
    """

    def test_single_find_with_normalised_deduped_codes(self):
        coll = self._coll([_pool_row("600519", "2026-07-30"),
                           _pool_row("000001", "2026-07-29")])

        result = ms.preload(KIND, ["600519.SH", "000001", 600519, "600519"])

        self.assertEqual(result, {"codes": 2, "rows": 2})
        self.assertEqual(len(coll.find_calls), 1, "整池只发一次 find，不是逐只查")
        query, projection = coll.find_calls[0]
        self.assertEqual(query, {"kind": KIND,
                                 "code": {"$in": ["600519", "000001"]}},
                         "去重、保序、归一后再进 $in")
        self.assertEqual(projection, {"_id": 0})
        self.assertEqual(coll.cursors[0].sort_spec, [("code", 1), ("date", 1)])
        self.assertEqual(ms.cache_stats()["snapshot_codes"], 2)

    def test_get_after_preload_hits_snapshot_without_requery(self):
        coll = self._coll([_pool_row("600519", "2026-07-28"),
                           _pool_row("600519", "2026-07-30"),
                           _pool_row("000001", "2026-07-30")])
        ms.preload(KIND, ["600519", "000001"])

        self.assertEqual(ms.get(KIND, "600519.SH", "2026-07-30")["date"], "2026-07-30")
        self.assertEqual(ms.get(KIND, "600519", "2026-07-29")["date"], "2026-07-28",
                         "bisect 仍按 date<=as_of 取最近一条")
        self.assertIsNone(ms.get(KIND, "600519", "2026-09-30"), "gap 超限仍是 None")
        self.assertEqual(ms.get(KIND, "000001", "2026-07-30")["date"], "2026-07-30")

        self.assertEqual(len(coll.find_calls), 1, "快照命中一次都不该回库")
        stats = ms.cache_stats()
        self.assertEqual(stats["hit"], 4)
        self.assertEqual(stats["miss"], 0, "命中快照不能记 miss")
        self.assertEqual(len(ms._rows_cache), 0, "快照不占 LRU 的名额")

    def test_snapshot_ignores_ttl(self):
        coll = self._coll([_pool_row("600519", "2026-07-30")])
        clock = mock.MagicMock()
        clock.time.return_value = 1000.0
        with mock.patch.object(ms, "time", clock):
            ms.preload(KIND, ["600519"])
            clock.time.return_value = 1000.0 + ms._ROWS_CACHE_TTL * 10
            self.assertEqual(ms.get(KIND, "600519", "2026-07-30")["date"],
                             "2026-07-30")
        self.assertEqual(len(coll.find_calls), 1)
        self.assertEqual(ms.cache_stats()["miss"], 0)

    def test_snapshot_is_not_evicted_by_lru_capacity(self):
        codes = ["600519", "000001", "000002", "000003"]
        self._coll([_pool_row(c, "2026-07-30") for c in codes])
        with mock.patch.object(ms, "_ROWS_CACHE_MAX", 2):
            ms.preload(KIND, codes)
            for code in codes:
                self.assertIsNotNone(ms.get(KIND, code, "2026-07-30"))
        self.assertEqual(len(ms._rows_cache), 0, "桶都从快照来，LRU 里一条都没有")
        self.assertEqual(len(ms._snapshot), 4, "快照不参与 512 条淘汰")

    def test_preload_overwrites_previous_snapshot_for_same_key(self):
        coll = self._coll([_pool_row("600519", "2026-07-30", buy_elg_amount=1.0)])
        ms.preload(KIND, ["600519"])
        self.assertEqual(
            ms.get(KIND, "600519", "2026-07-30")["buy_elg_amount"], 1.0)

        # 库里数据变了（例如回填又跑了一遍），再预载必须覆盖同 key 的旧快照
        coll.rows[:] = [_pool_row("600519", "2026-07-30", buy_elg_amount=2.0)]
        ms.preload(KIND, ["600519"])

        self.assertEqual(
            ms.get(KIND, "600519", "2026-07-30")["buy_elg_amount"], 2.0)
        self.assertEqual(len(coll.find_calls), 2)

    def test_rows_ascending_and_capped_to_latest(self):
        rows = [_pool_row("600519", f"2026-07-{d:02d}")
                for d in (31, 29, 30, 27, 28)]
        self._coll(rows)
        with mock.patch.object(ms, "_ROWS_LIMIT", 3):
            result = ms.preload(KIND, ["600519"])

        self.assertEqual(result, {"codes": 1, "rows": 3})
        self.assertEqual([r["date"] for r in ms._snapshot[(KIND, "600519")]],
                         ["2026-07-29", "2026-07-30", "2026-07-31"],
                         "只留最新的 _ROWS_LIMIT 行，且升序（bisect 要求）")

    def test_empty_universe_does_not_query(self):
        coll = self._coll([_pool_row("600519", "2026-07-30")])
        self.assertEqual(ms.preload(KIND, []), {"codes": 0, "rows": 0})
        self.assertEqual(ms.preload(KIND, None), {"codes": 0, "rows": 0})
        self.assertEqual(coll.find_calls, [], "空池不该发出 $in: [] 查询")
        self.assertEqual(ms.cache_stats()["snapshot_codes"], 0)

    def test_code_without_history_is_still_a_hit_not_a_requery(self):
        coll = self._coll([_pool_row("600519", "2026-07-30")])
        self.assertEqual(ms.preload(KIND, ["600519", "000001"]),
                         {"codes": 2, "rows": 1})
        self.assertIsNone(ms.get(KIND, "000001", "2026-07-30"), "库里没数据就是 None")
        self.assertEqual(len(coll.find_calls), 1, "空标的也由快照回答，不回库")
        self.assertEqual(ms.cache_stats()["hit"], 1)

    def test_snapshot_codes_counts_kind_and_code_pairs(self):
        self._coll([_pool_row("600519", "2026-07-30"),
                    _pool_row("000001", "2026-07-30")])
        ms.preload(KIND, ["600519", "000001"])
        ms.preload("index_flow", ["600519"])

        stats = ms.cache_stats()
        self.assertEqual(stats["snapshot_codes"], len(ms._snapshot))
        self.assertEqual(stats["snapshot_codes"], 3, "(kind, code) 才算一个 key")


class PreloadFailureTest(_CacheTest):
    """预载失败只许降级，不许抛异常、不许写空快照。"""

    def test_mongo_unavailable_returns_zero_and_lru_still_works(self):
        coll = _Coll([_row("2026-07-30")])
        answers = [None, coll]
        with mock.patch.object(ms, "_coll", side_effect=lambda: answers.pop(0)):
            self.assertEqual(ms.preload(KIND, [CODE]), {"codes": 0, "rows": 0})
            self.assertEqual(ms.cache_stats()["snapshot_codes"], 0,
                             "失败不能留下「这些标的没有历史」的空快照")
            self.assertIsNotNone(ms.get(KIND, CODE, "2026-07-30"),
                                 "预载失败后退回按需缓存路径")

        self.assertEqual(len(coll.find_calls), 1)
        self.assertEqual(ms.cache_stats()["miss"], 1)

    def test_coll_factory_exception_is_swallowed(self):
        with mock.patch.object(ms, "_coll", side_effect=RuntimeError("没有 db")):
            self.assertEqual(ms.preload(KIND, ["600519"]), {"codes": 0, "rows": 0})
        self.assertEqual(ms.cache_stats(), {"hit": 0, "miss": 0,
                                            "snapshot_codes": 0})

    def test_query_error_keeps_existing_snapshot(self):
        self._coll([_pool_row("600519", "2026-07-30")])
        ms.preload(KIND, ["600519"])
        self.assertEqual(ms.cache_stats()["snapshot_codes"], 1)

        bad = _Coll([], error=RuntimeError("mongo 抖了"))
        with mock.patch.object(ms, "_coll", return_value=bad):
            self.assertEqual(ms.preload(KIND, ["600519"]),
                             {"codes": 0, "rows": 0})

        self.assertEqual(len(bad.find_calls), 1)
        self.assertEqual(ms.cache_stats()["snapshot_codes"], 1,
                         "失败不能清掉已经装好的快照")
        self.assertEqual(ms.get(KIND, "600519", "2026-07-30")["date"], "2026-07-30")


class SnapshotInvalidationTest(_CacheTest):
    """快照不吃 TTL，所以 save / _cache_drop / reset 必须显式让它失效。"""

    def test_reset_clears_snapshot(self):
        coll = self._coll([_pool_row("600519", "2026-07-30")])
        ms.preload(KIND, ["600519"])
        self.assertEqual(ms.cache_stats()["snapshot_codes"], 1)

        ms.reset_metrics_cache()

        self.assertEqual(ms._snapshot, {})
        self.assertEqual(ms.cache_stats(),
                         {"hit": 0, "miss": 0, "snapshot_codes": 0})
        self.assertIsNotNone(ms.get(KIND, "600519", "2026-07-30"))
        self.assertEqual(len(coll.find_calls), 2, "清空后回到按需路径")

    def test_cache_drop_removes_snapshot_entry(self):
        coll = self._coll([_pool_row("600519", "2026-07-30")])
        ms.preload(KIND, ["600519"])

        ms._cache_drop(KIND, ["600519.SH"])          # 带后缀也要归一

        self.assertNotIn((KIND, "600519"), ms._snapshot)
        self.assertEqual(ms.cache_stats()["snapshot_codes"], 0)
        self.assertIsNotNone(ms.get(KIND, "600519", "2026-07-30"))
        self.assertEqual(len(coll.find_calls), 2)

    def test_save_invalidates_snapshot(self):
        coll = self._coll([_pool_row("600519", "2026-07-29")])
        ms.preload(KIND, ["600519"])
        self.assertEqual(ms.get(KIND, "600519", "2026-07-30")["date"], "2026-07-29")

        coll.rows.append(_pool_row("600519", "2026-07-30"))
        n = ms.save(KIND, [{"ts_code": "600519.SH", "trade_date": "20260730",
                            "buy_elg_amount": 1.0}])

        self.assertEqual(n, 1)
        self.assertNotIn((KIND, "600519"), ms._snapshot,
                         "save 之后快照不能留着旧行")
        self.assertEqual(ms.get(KIND, "600519", "2026-07-30")["date"], "2026-07-30",
                         "快照里的旧行不能复活")


if __name__ == "__main__":
    unittest.main(verbosity=2)
