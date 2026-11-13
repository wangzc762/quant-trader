"""交易日历：有日历时精确判断，没有时如实退回工作日判断。

关键是「退回」这条路必须安全 —— 没配 token 的部署不能因此崩掉，
但也不能假装节假日已经处理好了。

跑法：docker exec quant-backend-wsl python -m unittest discover backend/tests -v
"""
import unittest

from backend.engine import trade_calendar as tc


class _NoUpstream:
    """把「没有日历」这件事真的隔离出来。

    _ensure() 见 _days 为空就会去 Mongo 加载、再不行就拉网。真机上库里
    往往已经有日历了，不隔离的话「没有日历」的测试会悄悄变成「有日历」，
    结果就是这些测试在开发机上绿、在部署机上红（或者反过来）。
    """

    def __enter__(self):
        self._orig = tc._load_from_db
        self._try = tc._next_try
        tc._load_from_db = lambda: False
        tc._next_try = float("inf")        # 也别去拉网
        return self

    def __exit__(self, *exc):
        tc._load_from_db = self._orig
        tc._next_try = self._try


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
        """超出日历范围时退回工作日判断，而不是瞎猜或报错。

        降级链是三级：Tushare 日历 → 本地 K 线反推 → 周一到周五。这里把
        **后两级都屏蔽掉**，否则跑在真库上时本地 K 线会覆盖 2020 年
        （2020-01-01 是元旦休市），测的就不是「超出范围退回工作日」了
        —— 这正是它在部署机上红、在开发机上绿的原因。
        """
        save_local = (tc._local_days, tc._local_range, tc._local_at)
        tc._local_days, tc._local_range = set(), None
        tc._local_at = float("inf")
        try:
            self.assertFalse(tc.covers("2020-01-01"))
            self.assertTrue(tc.is_trading_day("2020-01-01"))    # 周三，按工作日算开市
            self.assertFalse(tc.is_trading_day("2020-01-04"))   # 周六
            self.assertIsNone(tc.last_trading_day("2020-01-01"))
        finally:
            tc._local_days, tc._local_range, tc._local_at = save_local

    def test_no_calendar_is_safe(self):
        """两级日历都没有时也不能崩，退回工作日判断。"""
        tc._days, tc._range = None, None
        # 空集合 = 「查过了，库里没有」；None 是「还没查」，会触发重新查库
        tc._local_days, tc._local_range = set(), None
        tc._local_at = float("inf")
        try:
            with _NoUpstream():
                self.assertFalse(tc.covers())
                self.assertIsNone(tc.last_trading_day())
                self.assertIsInstance(tc.is_trading_day("2026-10-01"), bool)
        finally:
            tc._local_days = tc._local_range = None
            tc._local_at = 0.0

    def test_settled_day_excludes_unclosed_today(self):
        """盘中当天的日线还没定稿，基准必须退到上一个交易日。

        踩过：拿 last_trading_day() 当基准，盘中每一只标的都判定为不新鲜，
        每次调用都重新联网 —— 实测 2026-08-07 09:56，库里已是 08-06
        （上游能给的最新也是它），照样全量重拉。
        """
        import datetime as dt
        # 2026-10-12 是开市日，上一个开市日是 10-09
        opening = dt.datetime(2026, 10, 12, 9, 56)
        self.assertEqual(tc.last_settled_trading_day(opening), "2026-10-09")
        closed = dt.datetime(2026, 10, 12, 15, 30)
        self.assertEqual(tc.last_settled_trading_day(closed), "2026-10-12")

    def test_settled_day_on_holiday(self):
        """非交易日当天，最近已收盘的就是上一个开市日，与时刻无关。"""
        import datetime as dt
        for hour in (9, 20):
            d = dt.datetime(2026, 10, 5, hour, 0)      # 国庆休市
            self.assertEqual(tc.last_settled_trading_day(d), "2026-09-30")

    def test_settled_day_at_close_boundary(self):
        import datetime as dt
        self.assertEqual(
            tc.last_settled_trading_day(dt.datetime(2026, 10, 12, 15, 0)),
            "2026-10-12", "15:00 整应视为已收盘")
        self.assertEqual(
            tc.last_settled_trading_day(dt.datetime(2026, 10, 12, 14, 59)),
            "2026-10-09")

    def test_date_normalisation(self):
        """日期格式统一：20261001 / 2026-10-01 / date 对象都要认。"""
        import datetime as dt
        self.assertEqual(tc._d("20261001"), "2026-10-01")
        self.assertEqual(tc._d("2026-10-01"), "2026-10-01")
        self.assertEqual(tc._d(dt.date(2026, 10, 1)), "2026-10-01")
        self.assertFalse(tc.is_trading_day("20261001"))     # 传紧凑格式也要判对


class LocalCalendarFallbackTest(unittest.TestCase):
    """没有 Tushare 日历时，用本地 K线库的日期集合兜底。

    K线库里有哪天，那天就开市 —— 不用任何 API 调用就能得到精确的历史日历。
    """

    def setUp(self):
        self._save = (tc._days, tc._range, tc._local_days, tc._local_range,
                      tc._local_at, tc._warned)
        self._iso = _NoUpstream().__enter__()     # 库里真有日历时也要测得出来
        tc._days, tc._range = None, None          # 没有 Tushare 日历
        # 假装 K线库里有这些日期（国庆休市）
        tc._local_days = {"2026-09-28", "2026-09-29", "2026-09-30", "2026-10-09"}
        tc._local_range = ("2026-09-28", "2026-10-09")
        tc._local_at = float("inf")               # 不触发重新查询

    def tearDown(self):
        self._iso.__exit__()
        (tc._days, tc._range, tc._local_days, tc._local_range,
         tc._local_at, tc._warned) = self._save

    def test_history_is_exact_from_bars(self):
        self.assertTrue(tc.is_trading_day("2026-09-30"))
        self.assertFalse(tc.is_trading_day("2026-10-01"), "国庆，K线库里没有")
        self.assertFalse(tc.is_trading_day("2026-10-05"))
        self.assertTrue(tc.is_trading_day("2026-10-09"))

    def test_last_trading_day_from_bars(self):
        self.assertEqual(tc.last_trading_day("2026-10-05"), "2026-09-30")
        self.assertEqual(tc.last_trading_day("2026-10-09"), "2026-10-09")

    def test_future_falls_back_to_weekday(self):
        """本地库判不了未来 —— 超出范围就退回工作日推断，别假装能判。"""
        self.assertTrue(tc.is_trading_day("2027-10-01"))    # 周五，按工作日算开市
        self.assertFalse(tc.is_trading_day("2027-10-02"))   # 周六

    def test_status_reports_which_source(self):
        s = tc.status()
        self.assertFalse(s["available"])          # Tushare 日历没有
        self.assertEqual(s["source"], "本地K线库")
        self.assertIn("今天是否开市", s["note"])   # 说清楚局限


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
