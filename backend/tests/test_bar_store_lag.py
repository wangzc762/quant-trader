"""`bar_store` 滞后分布（`lag_median` / `lag_p90` / `lag_max`）的口径。

背景：`is_fresh()` 是二值判断（是否等于最后结算日），而每天只刷 300 只的
轮换缓存里 91% 的标的都落在「差一天」那一侧 —— 那个比例只说明今天轮到谁，
说明不了数据健康度。这里钉住新的分布口径：日历算术、分位定义、以及
「算不出就不出现」的缺席语义。

所有用例都 mock 掉 `bar_store._coll`（以及交易日历），不连真实 Mongo。
"""

import contextlib
import unittest
from datetime import datetime
from unittest import mock

from backend.engine import bar_store
from backend.engine import trade_calendar as tc

SETTLED = "2026-11-23"          # 周一
LAG_KEYS = ("lag_median", "lag_p90", "lag_max")


def _weekday_open(day: str) -> bool:
    """测试日历：周一到周五开市，周末休市（不依赖真实日历表）。"""
    return datetime.strptime(day, "%Y-%m-%d").weekday() < 5


def _open_except(*holidays: str):
    """工作日开市、指定日期休市 —— 用来验证节假日不贡献交易日。"""
    closed = set(holidays)

    def _open(day: str) -> bool:
        return _weekday_open(day) and day not in closed

    return _open


class _FakeBarsColl:
    """只暴露 `staleness()` 用到的 `aggregate()`，避免碰真实集合。"""

    def __init__(self, rows=None, error=None):
        self.rows = list(rows or [])
        self.error = error
        self.pipelines = []

    def aggregate(self, pipeline, **kwargs):
        self.pipelines.append(pipeline)
        if self.error is not None:
            raise self.error
        return list(self.rows)


def _rows(pairs):
    return [{"_id": code, "last": last} for code, last in pairs]


class BarStoreLagCase(unittest.TestCase):
    """公共打桩。`_coll` 永远是 Mock —— 任何用例都不许连真实 Mongo。"""

    def setUp(self):
        self.coll_patcher = mock.patch.object(bar_store, "_coll")
        self.coll_mock = self.coll_patcher.start()
        self.addCleanup(self.coll_patcher.stop)
        # core 会走 config/mysql（持仓、自选），测试里清空，避免外部依赖。
        self.core_patcher = mock.patch.object(
            bar_store, "_core_codes", return_value=set())
        self.core_mock = self.core_patcher.start()
        self.addCleanup(self.core_patcher.stop)


class BarStoreLagDaysTest(BarStoreLagCase):
    """`_lag_days()` 的日历算术 —— 只数交易日，周末/节假日贡献 0 天。"""

    def _lag(self, last, settled=SETTLED, is_trading=_weekday_open):
        with mock.patch.object(tc, "is_trading_day", side_effect=is_trading):
            return bar_store._lag_days(last, settled)

    def test_same_day_is_zero(self):
        self.assertEqual(self._lag("2026-11-23"), 0)

    def test_one_trading_day_apart_is_one(self):
        # 周二 → 周三，中间没有周末
        self.assertEqual(self._lag("2026-11-24", "2026-11-25"), 1)
        # 周一 → 周二
        self.assertEqual(self._lag("2026-11-23", "2026-11-24"), 1)

    def test_across_weekend_counts_one(self):
        # 周五 11-20 → 周一 11-23：周六、周日都不是交易日
        self.assertEqual(self._lag("2026-11-20"), 1)

    def test_across_weekend_two_trading_days(self):
        # 周四 11-19 → 周一 11-23：周五 + 周一 = 2，周末只贡献 0 天
        self.assertEqual(self._lag("2026-11-19"), 2)
        # 周五 11-20 → 周二 11-24：周一 + 周二 = 2
        self.assertEqual(self._lag("2026-11-20", "2026-11-24"), 2)

    def test_holiday_is_not_counted(self):
        # 11-16（周一）→ 11-23（周一）正常是 5 个交易日
        self.assertEqual(self._lag("2026-11-16"), 5)
        # 把 11-18（周三）当节假日休市 → 4 个交易日
        self.assertEqual(
            self._lag("2026-11-16", is_trading=_open_except("2026-11-18")), 4)

    def test_dirty_values_return_none(self):
        # None / 空 / 不可解析 / 格式不对 / 非字符串，一律 None（不是 -1、不是 0）
        dirty = (None, "", "   ", "not-a-date", "2026/11/23", "20261123",
                 "2026-13-01", "2026-02-30", 20261123)
        for value in dirty:
            with self.subTest(value=value):
                self.assertIsNone(bar_store._lag_days(value, SETTLED))
                self.assertIsNone(bar_store._lag_days("2026-11-20", value))

    def test_future_date_is_zero(self):
        # 未来日期当「已最新」，不能是负数
        self.assertEqual(self._lag("2026-12-31"), 0)
        self.assertEqual(self._lag("2027-01-04", "2026-11-23"), 0)

    def test_lookback_cap_returns_none(self):
        # 跨度远超 400 天上界：脏日期，算不出而不是猜一个数，也不许空转
        with mock.patch.object(tc, "is_trading_day") as is_open:
            self.assertIsNone(bar_store._lag_days("2023-08-23", SETTLED))
        is_open.assert_not_called()

    def test_is_trading_day_error_returns_none(self):
        with mock.patch.object(tc, "is_trading_day",
                               side_effect=RuntimeError("日历表读不出来")):
            self.assertIsNone(bar_store._lag_days("2026-11-20", SETTLED))

    def test_is_pure_no_collection_no_logging(self):
        # 纯函数：不碰 _coll、不打日志、重复调用结果一致
        with mock.patch.object(tc, "is_trading_day", side_effect=_weekday_open):
            with self.assertNoLogs("backend.engine.bar_store", level="DEBUG"):
                first = bar_store._lag_days("2026-11-19", SETTLED)
                second = bar_store._lag_days("2026-11-19", SETTLED)
        self.assertEqual(first, 2)
        self.assertEqual(first, second)
        self.coll_mock.assert_not_called()


class BarStoreLagStalenessTest(BarStoreLagCase):
    """`staleness()` 里三个新键的取值、键序与缺席语义。"""

    def _staleness(self, rows, *, settled=SETTLED, settled_error=None,
                   trading_day=SETTLED):
        self.coll_mock.return_value = _FakeBarsColl(rows)
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                tc, "last_trading_day", return_value=trading_day))
            stack.enter_context(mock.patch.object(
                tc, "is_trading_day", side_effect=_weekday_open))
            if settled_error is not None:
                stack.enter_context(mock.patch.object(
                    tc, "last_settled_trading_day", side_effect=settled_error))
            else:
                stack.enter_context(mock.patch.object(
                    tc, "last_settled_trading_day", return_value=settled))
            return bar_store.staleness()

    def test_lag_distribution_matches_constructed_data(self):
        # 滞后 0 / 1 / 1 / 4 / 6（相对 11-23 周一）
        rows = _rows([
            ("000000", "2026-11-23"),
            ("000001", "2026-11-20"),
            ("000002", "2026-11-20"),
            ("000003", "2026-11-17"),
            ("000004", "2026-11-13"),
        ])
        out = self._staleness(rows)
        self.assertTrue(out["available"])
        self.assertEqual(out["symbols"], 5)
        self.assertEqual(out["stale_count"], 4)     # 只有 11-23 那只是 fresh
        self.assertEqual(out["lag_median"], 1)
        self.assertEqual(out["lag_p90"], 6)         # n=5 → round(0.9*4)=4
        self.assertEqual(out["lag_max"], 6)
        for key in LAG_KEYS:
            self.assertIsInstance(out[key], int)

    def test_existing_keys_keep_names_order_and_values(self):
        rows = _rows([
            ("000002", "2026-11-13"),
            ("000001", "2026-11-20"),
            ("000000", "2026-11-23"),
        ])
        out = self._staleness(rows)
        # 键序稳定：oldest 之后、note 之前就是三个新键
        self.assertEqual(list(out), [
            "available", "symbols", "last_trading_day", "stale_count",
            "stale_ratio", "oldest", "lag_median", "lag_p90", "lag_max",
            "lag_basis", "note",
        ])
        # 既有键的名字与取值一个都没动
        self.assertIs(out["available"], True)
        self.assertEqual(out["symbols"], 3)
        self.assertEqual(out["last_trading_day"], SETTLED)
        self.assertEqual(out["stale_count"], 2)
        self.assertEqual(out["stale_ratio"], round(2 / 3, 3))
        self.assertEqual(out["oldest"], [
            {"code": "000002", "last": "2026-11-13"},
            {"code": "000001", "last": "2026-11-20"},
        ])
        self.assertIn("跨源", out["note"])
        # 滞后值 [0, 1, 6]：中位取中间那个；p90 最近秩 round(1.8)=2 → 6
        self.assertEqual((out["lag_median"], out["lag_p90"], out["lag_max"]),
                         (1, 6, 6))

    def test_missing_last_date_does_not_blank_the_report(self):
        """库里有一条没有日期时，读数不能整张退化成 `available: False`。

        2026-11-24 修：`stale = sorted(...)` 会把 `last=None` 的文档一起排，
        `None` 和字符串比直接抛 TypeError，`staleness()` 捕获后返回
        `{"available": False}` —— 也就是「有一只标的没写日期」让「库有多旧」
        这件事彻底看不见。没有日期的文档现在在排序前就被剔掉。
        """
        out = self._staleness(_rows([
            ("000001", None),
            ("000002", "2026-11-20"),
        ]))
        self.assertIs(out["available"], True)
        self.assertEqual(out["symbols"], 2)
        self.assertEqual(out["stale_count"], 1)      # 只有 000002 算陈旧
        self.assertEqual(out["oldest"],
                         [{"code": "000002", "last": "2026-11-20"}])
        self.assertEqual(out["lag_max"], 1)

    def test_all_dirty_last_dates_omit_lag_keys(self):
        rows = _rows([
            ("000001", ""),
            ("000002", "not-a-date"),
            ("000003", "2026/11/20"),
        ])
        out = self._staleness(rows)
        for key in LAG_KEYS:
            self.assertNotIn(key, out)
        # 既有键照常返回
        self.assertIs(out["available"], True)
        self.assertEqual(out["symbols"], 3)
        self.assertIn("stale_count", out)
        self.assertIn("oldest", out)

    def test_settled_day_error_omits_lag_keys(self):
        out = self._staleness(_rows([("000001", "2026-11-20")]),
                              settled_error=RuntimeError("交易日历表丢了"))
        for key in LAG_KEYS:
            self.assertNotIn(key, out)
        self.assertIs(out["available"], True)
        self.assertEqual(out["symbols"], 1)
        self.assertEqual(out["last_trading_day"], SETTLED)
        self.assertIn("oldest", out)

    def test_settled_day_none_omits_lag_keys(self):
        out = self._staleness(_rows([("000001", "2026-11-20")]), settled=None)
        for key in LAG_KEYS:
            self.assertNotIn(key, out)
        self.assertIs(out["available"], True)
        self.assertEqual(out["symbols"], 1)

    def test_empty_collection_shape_unchanged(self):
        self.coll_mock.return_value = _FakeBarsColl([])
        with mock.patch.object(tc, "last_trading_day", return_value=SETTLED):
            with mock.patch.object(tc, "last_settled_trading_day") as settled_mock:
                out = bar_store.staleness()
        # 空集合的既有返回形状不变，而且不该白算一次结算日
        self.assertEqual(out, {"available": True, "symbols": 0})
        settled_mock.assert_not_called()

    def test_collection_unavailable_shape_unchanged(self):
        self.coll_mock.return_value = None
        self.assertEqual(bar_store.staleness(), {"available": False})

    def test_aggregate_error_shape_unchanged(self):
        # 查询抛异常时既有行为是 {"available": False}，不许多带任何新键
        self.coll_mock.return_value = _FakeBarsColl(error=RuntimeError("集合炸了"))
        with mock.patch.object(tc, "last_trading_day", return_value=SETTLED):
            out = bar_store.staleness()
        self.assertEqual(out, {"available": False})

    def test_single_symbol_lag_stats(self):
        out = self._staleness(_rows([("000001", "2026-11-13")]))
        self.assertEqual((out["lag_median"], out["lag_p90"], out["lag_max"]),
                         (6, 6, 6))

    def test_p90_nearest_rank_and_even_median(self):
        # 滞后 0..9 各一只：n=10
        dates = ["2026-11-23", "2026-11-20", "2026-11-19", "2026-11-18",
                 "2026-11-17", "2026-11-16", "2026-11-13", "2026-11-12",
                 "2026-11-11", "2026-11-10"]
        rows = _rows([(f"{i:06d}", d) for i, d in enumerate(dates)])
        out = self._staleness(rows)
        # 最近秩：p90 → round(0.9*9)=round(8.1)=8 → values[8]=8
        self.assertEqual(out["lag_p90"], 8)
        # 偶数个同口径取中间偏上：values[10//2]=values[5]=5
        self.assertEqual(out["lag_median"], 5)
        self.assertEqual(out["lag_max"], 9)

    def test_lag_base_includes_non_core_symbols(self):
        # core 只有一只且滞后 0；若基数只算 core，lag_max 会是 0
        self.core_mock.return_value = {"600000"}
        rows = _rows([
            ("600000", "2026-11-23"),
            ("000001", "2026-11-20"),
            ("000002", "2026-11-20"),
            ("000003", "2026-11-17"),
            ("000004", "2026-11-13"),
        ])
        out = self._staleness(rows)
        self.assertEqual(out["core_symbols"], 1)
        self.assertEqual(out["lag_max"], 6)
        self.assertEqual(out["lag_median"], 1)
        self.assertEqual(out["lag_p90"], 6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
