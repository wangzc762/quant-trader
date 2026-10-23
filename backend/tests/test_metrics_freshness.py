"""指标数据新鲜度：实时路径不能拿几周前的指标当今天的证据。

盘后采集一旦断掉，库里最新的那条就是「上周的数据」。旧代码在实时
（as_of_date=None）分支只取最新一条、不查日期，于是资金流/份额/筹码
会继续按一套几周前的数值投票，而台账上看不出任何异常。
"""

import unittest
from unittest import mock

from backend.engine import chip_signal, fund_flow, metrics_store


class _FakeCursor:
    def __init__(self, rows):
        self._rows = list(rows)

    def sort(self, *args, **kwargs):
        return self

    def limit(self, n):
        return self._rows[:n]


class _FakeColl:
    def __init__(self, rows):
        self.rows = list(rows)

    def find(self, query=None, projection=None):
        return _FakeCursor(self.rows)


class _FakeDB:
    def __init__(self, rows):
        self._coll = _FakeColl(rows)

    def __getitem__(self, name):
        return self._coll


def _row(date, **kw):
    row = {"kind": "etf_share", "code": "510050", "date": date}
    row.update(kw)
    return row


class LiveAgeTest(unittest.TestCase):
    def _with_ref(self, ref):
        return mock.patch("backend.engine.trade_calendar.last_settled_trading_day",
                          return_value=ref)

    def test_age_counts_from_last_settled_day(self):
        with self._with_ref("2026-10-22"):
            self.assertEqual(metrics_store.live_age_days("2026-10-22"), 0)
            self.assertEqual(metrics_store.live_age_days("2026-10-18"), 4)

    def test_stale_boundary(self):
        with self._with_ref("2026-10-22"):
            self.assertFalse(metrics_store.is_live_stale("2026-10-18"))  # 4 天，容忍
            self.assertTrue(metrics_store.is_live_stale("2026-10-15"))   # 7 天，过期

    def test_missing_date_is_stale(self):
        with self._with_ref("2026-10-22"):
            self.assertTrue(metrics_store.is_live_stale(None))
            self.assertTrue(metrics_store.is_live_stale("not-a-date"))


class MetricsGetFreshnessTest(unittest.TestCase):
    def test_live_read_returns_row_when_fresh(self):
        rows = [_row("2026-10-21", share=100.0)]
        with mock.patch.object(metrics_store, "_coll", return_value=_FakeColl(rows)), \
                mock.patch("backend.engine.trade_calendar.last_settled_trading_day",
                           return_value="2026-10-22"):
            self.assertIsNotNone(metrics_store.get("etf_share", "510050"))

    def test_live_read_rejects_stale_row(self):
        rows = [_row("2026-09-25", share=100.0)]
        with mock.patch.object(metrics_store, "_coll", return_value=_FakeColl(rows)), \
                mock.patch("backend.engine.trade_calendar.last_settled_trading_day",
                           return_value="2026-10-22"):
            self.assertIsNone(metrics_store.get("etf_share", "510050"))

    def test_backtest_read_ignores_live_freshness(self):
        # 回测按 as_of_date 判定，不受「实时新鲜度」影响
        rows = [_row("2026-09-25", share=100.0)]
        with mock.patch.object(metrics_store, "_coll", return_value=_FakeColl(rows)), \
                mock.patch("backend.engine.trade_calendar.last_settled_trading_day",
                           return_value="2026-10-22"):
            self.assertIsNotNone(metrics_store.get("etf_share", "510050", "2026-09-28"))


class EtfShareSignalFreshnessTest(unittest.TestCase):
    def _rows(self, latest_date):
        dates = ["2026-10-0%d" % (i % 9 + 1) for i in range(6)]
        rows = [_row(d, share=100.0 + i) for i, d in enumerate(reversed(dates))]
        rows.insert(0, _row(latest_date, share=120.0))
        return rows

    def test_stale_share_data_does_not_vote(self):
        rows = self._rows("2026-09-01")
        with mock.patch("backend.db.get_db", return_value=_FakeDB(rows)), \
                mock.patch("backend.engine.trade_calendar.last_settled_trading_day",
                           return_value="2026-10-22"):
            self.assertIsNone(fund_flow.etf_share_signal("510050"))

    def test_fresh_share_data_still_votes(self):
        rows = self._rows("2026-10-21")
        with mock.patch("backend.db.get_db", return_value=_FakeDB(rows)), \
                mock.patch("backend.engine.trade_calendar.last_settled_trading_day",
                           return_value="2026-10-22"):
            sig = fund_flow.etf_share_signal("510050")
            self.assertIsNotNone(sig)
            self.assertEqual(sig["name"], "ETF份额变化")


class ChipSignalFreshnessTest(unittest.TestCase):
    def _rows(self, latest_date):
        rows = [_row(latest_date, winner_rate=50.0)]
        rows += [_row("2026-08-%02d" % (i + 1), winner_rate=40.0 + i * 0.5) for i in range(30)]
        return rows

    def test_stale_chip_data_does_not_vote(self):
        meta = {"factor": "winner_rate", "direction": 1, "rank_ic": 0.05}
        with mock.patch.object(chip_signal, "_validated", return_value=meta), \
                mock.patch("backend.db.get_db", return_value=_FakeDB(self._rows("2026-09-01"))), \
                mock.patch("backend.engine.trade_calendar.last_settled_trading_day",
                           return_value="2026-10-22"):
            self.assertIsNone(chip_signal.chip_signal("600519"))


if __name__ == "__main__":
    unittest.main()
