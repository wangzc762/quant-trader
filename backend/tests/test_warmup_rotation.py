"""预热轮换：库里其它标的按「最后日期最旧优先」刷新，不再按代码字母序。

2026-11-20 实测：库里 777 个代码、`max_refresh` 默认 300，而旧排序（代码
字母序）几乎不随时间变化 —— 当天更新的 285 只里 281 只代码 < 400000，
209 只自 2026-11-05 起再没动过（科创板 688xxx、ETF 5xxxxx 首当其冲），
63.7% 的池子日线陈旧，技术分却照旧在这些旧帧上算出来。

这里全部用 mock 打桩：不连 Mongo、不联网，`time.sleep` 也打掉。
"""

import unittest
from unittest import mock

from backend.engine import bar_store

# 唯一的核心跟踪标的（来自自选池）。它已经够新，预热会直接跳过、不产生
# 任何网络调用 —— 这样 `_fetch_daily_bars` 的调用记录就只剩「其它标的」，
# 断言的就是真实刷新顺序，而不是重新实现一遍排序键。
TARGET = "600519"
TARGET_LAST = "2026-11-21"     # 桩里唯一算「新鲜」的日期，不会和用例数据撞


class WarmupRotationFakeColl:
    """只实现 warmup / _last_date_by_code 用到的那点接口：distinct + aggregate。"""

    def __init__(self, codes, dates=None, error=None, rows=None, counts=None):
        self.codes = list(codes)
        self.dates = dict(dates or {})
        self.counts = dict(counts or {})
        self.error = error
        self.rows = rows            # 非 None 时 aggregate 直接返回它（模拟无文档）
        self.pipelines = []

    def distinct(self, key):
        return list(self.codes)

    def aggregate(self, pipeline):
        self.pipelines.append(pipeline)
        if self.error is not None:
            raise self.error
        if self.rows is not None:
            return list(self.rows)
        wanted = pipeline[0]["$match"]["code"]["$in"]
        return [{"_id": c, "last": self.dates[c],
                 "n": self.counts.get(c, 100)}
                for c in wanted if c in self.dates]


def _run_warmup(codes, dates, *, hot=(), max_refresh=300,
                error=None, rows=None, counts=None, have=None):
    """跑一遍 warmup，返回 (实际调用 _fetch_daily_bars 的代码顺序, 假集合)。

    `have` 可覆盖每只标的的条数（默认 100 = 高于 MIN_BARS，不走「补深」分支）；
    `counts` 是聚合里返回的条数，用于构造「次新股」档位。
    """
    coll = WarmupRotationFakeColl(codes, dates, error=error, rows=rows,
                                  counts=counts)
    have = dict(have or {})

    def _coverage(code):
        last = TARGET_LAST if code == TARGET else dates.get(code, "2026-01-01")
        return "2020-01-01", last, have.get(code, 100)

    fetched = []
    extended = []

    def _fetch(code, *args, **kwargs):
        fetched.append(code)

    def _fetch_extended(code, *args, **kwargs):
        extended.append(code)

    with mock.patch("backend.config.get_watchlist",
                    return_value=[{"code": TARGET, "type": "stock"}]), \
         mock.patch("backend.mysql_db.get_holdings", return_value=[]), \
         mock.patch.object(bar_store, "_coll", return_value=coll), \
         mock.patch.object(bar_store, "coverage", side_effect=_coverage), \
         mock.patch.object(bar_store, "is_fresh",
                           side_effect=lambda d: d == TARGET_LAST), \
         mock.patch.object(bar_store, "_unsettled_latest", return_value=False), \
         mock.patch.object(bar_store, "_unsettled_today",
                           return_value=set(hot)), \
         mock.patch.object(bar_store, "_today_bars_pending",
                           return_value=False), \
         mock.patch.object(bar_store, "stats", return_value={"bars": 0}), \
         mock.patch("backend.engine.qbot_strategies._fetch_daily_bars",
                    side_effect=_fetch), \
         mock.patch("backend.engine.qbot_strategies."
                    "_fetch_daily_bars_extended", side_effect=_fetch_extended), \
         mock.patch("time.sleep", return_value=None):
        bar_store.warmup(years=1, max_refresh=max_refresh)
    return fetched, coll, extended


class WarmupRotationLastDateTest(unittest.TestCase):
    """`_last_date_by_code`：一次聚合取 {code: 最大日期}，失败一律回 {}-"""

    def test_returns_last_date_per_code(self):
        coll = WarmupRotationFakeColl(
            ["000001", "510300", "688772"],
            {"000001": "2026-11-20", "510300": "2026-09-10"})
        with mock.patch.object(bar_store, "_coll", return_value=coll):
            out = bar_store._last_date_by_code(["000001", "510300", "688772"])
        # 688772 在库里一行都没有 → 不出现在结果里（不是 None 值）
        self.assertEqual(out, {"000001": "2026-11-20", "510300": "2026-09-10"})
        # 查询形状：一次 $match + 一次 $group，不是逐只查
        pipeline = coll.pipelines[0]
        self.assertEqual(len(coll.pipelines), 1)
        self.assertEqual(pipeline[0],
                         {"$match": {"code": {"$in": ["000001", "510300", "688772"]}}})
        self.assertEqual(pipeline[1],
                         {"$group": {"_id": "$code", "last": {"$max": "$date"},
                                     "n": {"$sum": 1}}})

    def test_with_counts_returns_last_and_count(self):
        coll = WarmupRotationFakeColl(
            ["000001", "510300"], {"000001": "2026-11-20", "510300": "2026-09-10"},
            counts={"000001": 120, "510300": 8})
        with mock.patch.object(bar_store, "_coll", return_value=coll):
            out = bar_store._last_date_by_code(["000001", "510300"],
                                               with_counts=True)
        # 次新股（8 根）要能拿到真实条数，否则「补深」档位分不出来
        self.assertEqual(out, {"000001": ("2026-11-20", 120),
                               "510300": ("2026-09-10", 8)})

    def test_aggregate_failure_returns_empty_without_raising(self):
        coll = WarmupRotationFakeColl(["000001"],
                                      error=RuntimeError("Mongo 不可用"))
        with mock.patch.object(bar_store, "_coll", return_value=coll), \
             mock.patch.object(bar_store.logger, "warning") as warn:
            out = bar_store._last_date_by_code(["000001"])
        self.assertEqual(out, {})
        # 兜底路径不能刷 warning：预热的排序降级不该被当成故障告警。
        warn.assert_not_called()
        # 集合整个不可用（_coll 返回 None）同样只回 {}。
        with mock.patch.object(bar_store, "_coll", return_value=None):
            self.assertEqual(bar_store._last_date_by_code(["000001"]), {})

    def test_empty_collection_returns_empty(self):
        # 没有代码可查：连库都不碰
        with mock.patch.object(bar_store, "_coll") as coll:
            self.assertEqual(bar_store._last_date_by_code([]), {})
        coll.assert_not_called()
        # 库是空的 / 这些代码一行都没有：聚合返回空游标 → {}
        empty = WarmupRotationFakeColl([], rows=[])
        with mock.patch.object(bar_store, "_coll", return_value=empty):
            self.assertEqual(bar_store._last_date_by_code(["000001", "510300"]), {})


class WarmupRotationOrderTest(unittest.TestCase):
    """排序语义：hot 最前 → 最后日期升序（最旧先刷）→ 同日期按代码升序。"""

    def test_oldest_code_is_refreshed_first(self):
        # 需求给的定值用例：2026-11-05 / 2026-11-20 / 2026-09-10
        dates = {"688772": "2026-11-05",
                 "000001": "2026-11-20",
                 "510300": "2026-09-10"}
        fetched, _, _ = _run_warmup(["688772", "000001", "510300"], dates)
        self.assertEqual(fetched, ["510300", "688772", "000001"])

    def test_hot_member_stays_first_even_if_newest(self):
        dates = {"688772": "2026-09-10",      # 最旧
                 "000001": "2026-11-20"}      # 最新，但未定稿
        fetched, _, _ = _run_warmup(["688772", "000001"], dates, hot={"000001"})
        self.assertEqual(fetched, ["000001", "688772"])

    def test_missing_dates_fall_back_to_old_alphabetical_order(self):
        dates = {"688772": "2026-11-05",
                 "000001": "2026-11-20",
                 "510300": "2026-09-10"}
        # 聚合成功但一个日期都取不到（例如这些代码都不在库里）
        fetched, coll, _ = _run_warmup(["688772", "000001", "510300"], dates,
                                    rows=[])
        self.assertEqual(len(coll.pipelines), 1, "应尝试过聚合，只是没取到日期")
        self.assertEqual(fetched, ["000001", "510300", "688772"])
        # 与改动前的排序完全一致
        self.assertEqual(fetched, sorted(["688772", "000001", "510300"]))

    def test_max_refresh_truncates_after_sorting(self):
        dates = {"600000": "2026-10-01",
                 "000002": "2026-08-01",       # 第二旧
                 "510300": "2026-09-15",
                 "688772": "2026-11-05",
                 "300750": "2026-07-01"}       # 最旧
        fetched, _, _ = _run_warmup(list(dates), dates, max_refresh=2)
        self.assertEqual(fetched, ["300750", "000002"])

    def test_shallow_history_is_not_starved_by_oldest_first(self):
        """次新股的日期很新，按「最旧优先」会被挤到队尾、永远补不了深。

        它本来靠字母序还能轮上一半机会，所以必须单独占一个档位。
        """
        dates = {"688981": "2026-11-20",      # 次新：日期最新、只有 8 根
                 "510300": "2026-09-10",      # 真正陈旧
                 "000001": "2026-11-18"}      # 深度够、日期新
        counts = {"688981": 8, "510300": 200, "000001": 400}
        have = {"688981": 8, "510300": 200, "000001": 400}
        fetched, _, extended = _run_warmup(
            ["688981", "510300", "000001"], dates,
            counts=counts, have=have, max_refresh=1)
        # 配额只有 1 个：先给「历史不足」的次新股（走补深分支），而不是最旧的
        self.assertEqual(extended, ["688981"])
        self.assertEqual(fetched, [])


if __name__ == "__main__":
    unittest.main()
