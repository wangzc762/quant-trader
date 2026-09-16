"""交易日与交易时段规则回归（规格书 §11.2）。

覆盖：周末、春节、国庆长假、跨年、日历缺失、日历过期、
当月首个交易日月检、盘中/午休/收盘边界。
"""
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

from backend import jobs

SHANGHAI = timezone(timedelta(hours=8))


def _dt(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=SHANGHAI)


class _FrozenCalendar:
    """可控日历：明确列出开市日，其余都不是。"""

    def __init__(self, days, available=True, source="tushare"):
        self._days = {d.isoformat() if isinstance(d, date) else str(d) for d in days}
        self._available = available
        self._source = source

    def is_trading_day(self, d=None):
        d = d or datetime.now(SHANGHAI).date()
        if isinstance(d, datetime):
            d = d.date()
        return d.isoformat() in self._days

    def status(self):
        return {"available": self._available, "source": self._source,
                "days": len(self._days)}


class WeekendTest(unittest.TestCase):
    def test_saturday_not_trading_day(self):
        cal = _FrozenCalendar(["2026-09-18"])       # 周五
        with mock.patch.object(jobs, "_calendar", return_value=cal):
            self.assertFalse(jobs.is_trading_day(date(2026, 9, 19)))   # 周六
            self.assertFalse(jobs.is_trading_day(date(2026, 9, 20)))   # 周日
            self.assertTrue(jobs.is_trading_day(date(2026, 9, 18)))

    def test_weekend_never_in_session(self):
        cal = _FrozenCalendar(["2026-09-18"])
        with mock.patch.object(jobs, "_calendar", return_value=cal):
            self.assertFalse(jobs.in_trading_session(_dt(2026, 9, 19, 10, 0)))


class HolidayTest(unittest.TestCase):
    def test_spring_festival_closed(self):
        """2026 春节假期，交易日历明确休市。"""
        cal = _FrozenCalendar(["2026-02-13", "2026-02-24"])
        with mock.patch.object(jobs, "_calendar", return_value=cal):
            for day in (16, 17, 18, 19, 20, 23):
                self.assertFalse(
                    jobs.is_trading_day(date(2026, 2, day)),
                    f"2026-02-{day} 应为春节休市",
                )
            self.assertTrue(jobs.is_trading_day(date(2026, 2, 24)))

    def test_national_day_closed(self):
        """国庆长假：10-01 ~ 10-08 休市。"""
        cal = _FrozenCalendar(["2026-09-30", "2026-10-09"])
        with mock.patch.object(jobs, "_calendar", return_value=cal):
            for day in range(1, 9):
                self.assertFalse(jobs.is_trading_day(date(2026, 10, day)))
            self.assertTrue(jobs.is_trading_day(date(2026, 10, 9)))

    def test_holiday_produces_no_executable_advice(self):
        """节假日不得产生可执行交易建议（验收标准 §14.6）。"""
        cal = _FrozenCalendar(["2026-10-09"])
        with mock.patch.object(jobs, "_calendar", return_value=cal):
            # 国庆期间的工作日（周四）也是休市
            self.assertFalse(jobs.is_trading_day(date(2026, 10, 1)))
            self.assertFalse(jobs.in_trading_session(_dt(2026, 10, 1, 10, 0)))


class YearBoundaryTest(unittest.TestCase):
    def test_cross_year(self):
        """跨年：12-31 与次年 01-01 都要能判。"""
        cal = _FrozenCalendar(["2026-12-31", "2027-01-04"])
        with mock.patch.object(jobs, "_calendar", return_value=cal):
            self.assertTrue(jobs.is_trading_day(date(2026, 12, 31)))
            self.assertFalse(jobs.is_trading_day(date(2027, 1, 1)))
            self.assertTrue(jobs.is_trading_day(date(2027, 1, 4)))

    def test_first_trading_day_across_year(self):
        cal = _FrozenCalendar(["2027-01-05"])
        with mock.patch.object(jobs, "_calendar", return_value=cal):
            self.assertEqual(jobs.first_trading_day_of_month(2027, 1),
                             date(2027, 1, 5))


class CalendarUnavailableTest(unittest.TestCase):
    """日历缺失/过期时的降级语义（§7.2 / §8.2）。"""

    def test_untrusted_when_unavailable(self):
        cal = _FrozenCalendar([], available=False, source="工作日推断")
        with mock.patch.object(jobs, "_calendar", return_value=cal):
            self.assertFalse(jobs.calendar_trusted())

    def test_trusted_when_available(self):
        cal = _FrozenCalendar(["2026-09-16"], available=True)
        with mock.patch.object(jobs, "_calendar", return_value=cal):
            self.assertTrue(jobs.calendar_trusted())

    def test_status_failure_is_not_trusted(self):
        """日历模块抛异常 → 视为不可信（fail-closed）。"""
        broken = mock.Mock()
        broken.status.side_effect = RuntimeError("日历炸了")
        with mock.patch.object(jobs, "_calendar", return_value=broken):
            self.assertFalse(jobs.calendar_trusted())

    def test_first_trading_day_falls_back_when_calendar_raises(self):
        broken = mock.Mock()
        broken.is_trading_day.side_effect = RuntimeError("无日历")
        with mock.patch.object(jobs, "_calendar", return_value=broken):
            # 2026-08-01 是周六 → 回退到工作日判断应给出 08-03（周一）
            self.assertEqual(jobs.first_trading_day_of_month(2026, 8),
                             date(2026, 8, 3))


class TradingSessionTest(unittest.TestCase):
    """盘中 / 午休 / 收盘边界（§11.2）。"""

    def setUp(self):
        # 2026-09-16 是周三，设为开市日
        self.cal = _FrozenCalendar(["2026-09-16"])
        self._p = mock.patch.object(jobs, "_calendar", return_value=self.cal)
        self._p.start()

    def tearDown(self):
        self._p.stop()

    def test_pre_open_not_in_session(self):
        self.assertFalse(jobs.in_trading_session(_dt(2026, 9, 16, 9, 29)))

    def test_open_boundary_inclusive(self):
        self.assertTrue(jobs.in_trading_session(_dt(2026, 9, 16, 9, 30)))

    def test_morning_session(self):
        self.assertTrue(jobs.in_trading_session(_dt(2026, 9, 16, 10, 30)))

    def test_morning_close_boundary(self):
        self.assertTrue(jobs.in_trading_session(_dt(2026, 9, 16, 11, 30)))

    def test_lunch_break_excluded(self):
        """午休期间不得每 5 分钟重复同步（验收标准 §14.7）。"""
        for hh, mm in ((11, 31), (12, 0), (12, 30), (12, 59)):
            self.assertFalse(jobs.in_trading_session(_dt(2026, 9, 16, hh, mm)),
                             f"{hh:02d}:{mm:02d} 是午休，不应同步")

    def test_afternoon_open_boundary(self):
        self.assertTrue(jobs.in_trading_session(_dt(2026, 9, 16, 13, 0)))

    def test_afternoon_session(self):
        self.assertTrue(jobs.in_trading_session(_dt(2026, 9, 16, 14, 30)))

    def test_close_boundary_inclusive(self):
        self.assertTrue(jobs.in_trading_session(_dt(2026, 9, 16, 15, 0)))

    def test_after_close_excluded(self):
        for hh, mm in ((15, 1), (15, 5), (20, 0)):
            self.assertFalse(jobs.in_trading_session(_dt(2026, 9, 16, hh, mm)))

    def test_holiday_not_in_session(self):
        cal = _FrozenCalendar(["2026-09-17"])
        with mock.patch.object(jobs, "_calendar", return_value=cal):
            self.assertFalse(jobs.in_trading_session(_dt(2026, 9, 16, 10, 0)))


class MonthlyCheckTest(unittest.TestCase):
    """月检必须在当月首个交易日执行（§7.2 / 验收标准 §14.8）。"""

    def test_first_day_is_weekend_shifts_forward(self):
        """2026-08-01 是周六 → 月检应在 08-03（周一）。"""
        cal = _FrozenCalendar([d for d in
                               (date(2026, 8, 3), date(2026, 8, 4))])
        with mock.patch.object(jobs, "_calendar", return_value=cal):
            self.assertEqual(jobs.first_trading_day_of_month(2026, 8),
                             date(2026, 8, 3))

    def test_first_day_is_holiday_shifts_forward(self):
        """1 日是节假日 → 顺延到当月第一个开市日，不能整月跳过。"""
        cal = _FrozenCalendar([date(2026, 5, 6)])
        with mock.patch.object(jobs, "_calendar", return_value=cal):
            self.assertEqual(jobs.first_trading_day_of_month(2026, 5),
                             date(2026, 5, 6))

    def test_is_first_trading_day_true_on_first(self):
        cal = _FrozenCalendar([date(2026, 8, 3), date(2026, 8, 4)])
        with mock.patch.object(jobs, "_calendar", return_value=cal):
            self.assertTrue(jobs.is_first_trading_day_of_month(date(2026, 8, 3)))

    def test_is_first_trading_day_false_later(self):
        cal = _FrozenCalendar([date(2026, 8, 3), date(2026, 8, 4)])
        with mock.patch.object(jobs, "_calendar", return_value=cal):
            self.assertFalse(jobs.is_first_trading_day_of_month(date(2026, 8, 4)))

    def test_month_with_no_trading_day_returns_none(self):
        cal = _FrozenCalendar([])
        with mock.patch.object(jobs, "_calendar", return_value=cal):
            self.assertIsNone(jobs.first_trading_day_of_month(2026, 8))

    def test_chip_monthly_job_skips_other_days(self):
        """月检任务在非首个交易日应 skipped。"""
        from backend import job_defs
        cal = _FrozenCalendar([date(2026, 8, 3), date(2026, 8, 4)])
        with mock.patch.object(jobs, "_calendar", return_value=cal):
            ctx = {"dry_run": False}
            with mock.patch("backend.job_defs.datetime") as dt:
                dt.now.return_value = datetime(2026, 8, 4, 16, 30, tzinfo=SHANGHAI)
                result = job_defs._job_chip_monthly_check(ctx)
        self.assertEqual(result.status, "skipped")

    def test_chip_monthly_job_runs_on_first_trading_day(self):
        from backend import job_defs
        cal = _FrozenCalendar([date(2026, 8, 3), date(2026, 8, 4)])
        with mock.patch.object(jobs, "_calendar", return_value=cal):
            # job_defs 用的是自己模块里的 datetime，要打到那里
            with mock.patch("backend.job_defs.datetime") as dt, \
                 mock.patch("backend.scheduler.run_chip_monthly_check",
                            return_value={"ok": True}) as run:
                dt.now.return_value = datetime(2026, 8, 3, 16, 30, tzinfo=SHANGHAI)
                result = job_defs._job_chip_monthly_check({"dry_run": False})
        self.assertTrue(run.called, "首个交易日应执行月检")
        self.assertEqual(result.status, "succeeded")

    def test_chip_monthly_job_skips_when_not_first_trading_day(self):
        """反向确认：非首个交易日必须 skipped，且不调用业务函数。"""
        from backend import job_defs
        cal = _FrozenCalendar([date(2026, 8, 3), date(2026, 8, 4)])
        with mock.patch.object(jobs, "_calendar", return_value=cal):
            with mock.patch("backend.job_defs.datetime") as dt, \
                 mock.patch("backend.scheduler.run_chip_monthly_check") as run:
                dt.now.return_value = datetime(2026, 8, 4, 16, 30, tzinfo=SHANGHAI)
                result = job_defs._job_chip_monthly_check({"dry_run": False})
        self.assertFalse(run.called, "非首个交易日不应调用月检")
        self.assertEqual(result.status, "skipped")


class OccurrenceKeyTest(unittest.TestCase):
    def test_key_varies_by_day_and_mode(self):
        when = _dt(2026, 9, 16, 8, 40)
        k1 = jobs.occurrence_key_for("pre_market_sim", when, "sim")
        k2 = jobs.occurrence_key_for("pre_market_sim", when, "real")
        k3 = jobs.occurrence_key_for("pre_market_sim", _dt(2026, 9, 17, 8, 40), "sim")
        self.assertNotEqual(k1, k2)
        self.assertNotEqual(k1, k3)

    def test_key_stable_for_same_inputs(self):
        when = _dt(2026, 9, 16, 8, 40)
        self.assertEqual(jobs.occurrence_key_for("j", when, "sim"),
                         jobs.occurrence_key_for("j", when, "sim"))

    def test_sim_and_real_do_not_start_same_second(self):
        """模拟和实盘分析不得同一秒启动（§7.1）—— occurrence 必须区分。"""
        when = _dt(2026, 9, 16, 8, 40)
        self.assertNotEqual(
            jobs.occurrence_key_for("pre_market_sim", when, "sim"),
            jobs.occurrence_key_for("pre_market_real", when, "real"),
        )


if __name__ == "__main__":
    unittest.main()
