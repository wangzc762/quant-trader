"""交易日历：有日历时精确判断，没有时如实退回工作日判断。

关键是「退回」这条路必须安全 —— 没配 token 的部署不能因此崩掉，
但也不能假装节假日已经处理好了。

跑法：docker exec quant-backend-wsl python -m unittest discover backend/tests -v
"""
import unittest

from backend.engine import trade_calendar as tc


class CalendarTest(unittest.TestCase):

    def setUp(self):
        self._save = (tc._days, tc._range, tc._next_try, tc._warned)
        # 造一份小日历：2026-10-01~10-08 国庆休市，前后是正常交易日
        tc._days = {
            "2026-09-28", "2026-09-29", "2026-09-30",      # 节前
            "2026-10-09",                                   # 节后（10-09 周五）
            "2026-10-12", "2026-10-13",
        }
        tc._range = ("2026-09-28", "2026-10-13")

    def tearDown(self):
        tc._days, tc._range, tc._next_try, tc._warned = self._save

    def test_holiday_is_not_trading_day(self):
        """国庆期间是工作日但休市 —— 这正是 weekday()<5 判断错的地方。"""
        for d in ("2026-10-01", "2026-10-02", "2026-10-05", "2026-10-08"):
            self.assertFalse(tc.is_trading_day(d), f"{d} 休市")
        for d in ("2026-09-30", "2026-10-09", "2026-10-12"):
            self.assertTrue(tc.is_trading_day(d), f"{d} 开市")

    def test_last_trading_day_skips_holiday(self):
        self.assertEqual(tc.last_trading_day("2026-10-05"), "2026-09-30")
        self.assertEqual(tc.last_trading_day("2026-10-09"), "2026-10-09")
        self.assertEqual(tc.last_trading_day("2026-09-30"), "2026-09-30")

    def test_out_of_range_falls_back_to_weekday(self):
        """超出日历范围时退回工作日判断，而不是瞎猜或报错。"""
        self.assertFalse(tc.covers("2020-01-01"))
        self.assertTrue(tc.is_trading_day("2020-01-01"))    # 周三，按工作日算开市
        self.assertFalse(tc.is_trading_day("2020-01-04"))   # 周六
        self.assertIsNone(tc.last_trading_day("2020-01-01"))

    def test_no_calendar_is_safe(self):
        """完全没有日历（没配 token）也不能崩，退回工作日判断。"""
        tc._days, tc._range = None, None
        self.assertFalse(tc.covers())
        self.assertIsNone(tc.last_trading_day())
        self.assertIsInstance(tc.is_trading_day("2026-10-01"), bool)

    def test_date_normalisation(self):
        """日期格式统一：20261001 / 2026-10-01 / date 对象都要认。"""
        import datetime as dt
        self.assertEqual(tc._d("20261001"), "2026-10-01")
        self.assertEqual(tc._d("2026-10-01"), "2026-10-01")
        self.assertEqual(tc._d(dt.date(2026, 10, 1)), "2026-10-01")
        self.assertFalse(tc.is_trading_day("20261001"))     # 传紧凑格式也要判对


class FreshnessWithCalendarTest(unittest.TestCase):
    """K线新鲜度接上日历后应变精确：长假期间不再每小时白跑增量。"""

    def setUp(self):
        self._save = (tc._days, tc._range, tc._next_try)
        tc._days = {"2026-09-30", "2026-10-09"}
        tc._range = ("2026-09-28", "2026-10-13")

    def tearDown(self):
        tc._days, tc._range, tc._next_try = self._save

    def test_stale_by_calendar(self):
        from backend.engine import bar_store as bs
        import datetime as dt

        real_ltd = tc.last_trading_day
        tc.last_trading_day = lambda *a, **k: "2026-09-30"
        try:
            # 长假第 6 天，库存停在节前最后一个交易日 —— 应判为「新鲜」，
            # 按 FRESH_DAYS(4) 的老逻辑会误判成过期，每小时白拉一次
            self.assertTrue(bs.is_fresh("2026-09-30"))
            self.assertFalse(bs.is_fresh("2026-09-29"))
        finally:
            tc.last_trading_day = real_ltd


if __name__ == "__main__":
    unittest.main(verbosity=2)
