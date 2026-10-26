"""「今天的日线还没发布」要用交易日算，不能用日历日。

2026-10-26（周一）15:25 的 post_market_data 把 600519/000858 记成 failed：
库里停在 10-23（周五），`stale_days` 按日历日算 = 3，超过「0~1 天」的容差，
于是「只差今天这根」被误判成真缺口。周一和长假后第一天必然复现。
"""

import unittest
from datetime import datetime, timedelta
from unittest import mock

from backend.engine import bar_store

MON = datetime(2026, 10, 26, 15, 25)


class MondayBarsPendingTest(unittest.TestCase):

    def _pending(self, last, now=MON, trading=True, prev="2026-10-23"):
        with mock.patch("backend.engine.trade_calendar.is_trading_day",
                        return_value=trading), \
             mock.patch("backend.engine.trade_calendar.last_trading_day",
                        return_value=prev):
            return bar_store._today_bars_pending(last, now=now)

    def test_friday_bar_on_monday_is_pending_not_failed(self):
        # 10-26 是周一，上一交易日是 10-23（周五）
        self.assertTrue(self._pending("2026-10-23"))

    def test_older_bar_is_a_real_gap(self):
        self.assertFalse(self._pending("2026-10-22"))

    def test_after_publish_deadline_is_no_longer_pending(self):
        late = datetime(2026, 10, 26, 16, 40)
        self.assertFalse(self._pending("2026-10-23", now=late))

    def test_non_trading_day_is_not_pending(self):
        sunday = datetime(2026, 10, 25, 15, 25)
        self.assertFalse(self._pending("2026-10-23", now=sunday, trading=False))

    def test_long_holiday_uses_previous_session(self):
        # 假期后第一天：上一交易日是节前最后一个交易日，不受日历日跨度影响
        after_holiday = datetime(2026, 10, 9, 15, 25)
        self.assertTrue(self._pending("2026-09-30", now=after_holiday,
                                      prev="2026-09-30"))

    def test_empty_bar_is_not_pending(self):
        self.assertFalse(self._pending(None))

    def test_falls_back_to_calendar_days_without_calendar(self):
        with mock.patch("backend.engine.trade_calendar.is_trading_day",
                        return_value=True), \
             mock.patch("backend.engine.trade_calendar.last_trading_day",
                        return_value=None):
            self.assertTrue(bar_store._today_bars_pending(
                (MON - timedelta(days=1)).strftime("%Y-%m-%d"), now=MON))
            self.assertFalse(bar_store._today_bars_pending(
                (MON - timedelta(days=5)).strftime("%Y-%m-%d"), now=MON))


if __name__ == "__main__":
    unittest.main()
