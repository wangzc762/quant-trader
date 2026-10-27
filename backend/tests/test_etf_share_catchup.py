"""ETF 份额补全：交易所 15:25 只发布一半，第二天早上要能补齐。

2026-10-26 实测：15:25 那次只拿到 173 条（平时 361），而份额变化因子看
20 个交易日 —— 缺口会把窗口拉长，把「份额变化」算歪。
"""
import unittest
from datetime import datetime
from unittest import mock

from backend.engine import metrics_ingest as mi


def _df(rows):
    import pandas as pd
    return pd.DataFrame(rows)


class ShareRowsTest(unittest.TestCase):
    def test_uses_stat_date(self):
        df = _df([{"基金代码": "510300.SH", "基金份额": "1,234",
                   "统计日期": "2026-10-23"}])
        rows = mi._share_rows_from(df, "20261027")
        self.assertEqual(rows, [{"ts_code": "510300",
                                 "trade_date": "2026-10-23",
                                 "share": 1234.0}])

    def test_falls_back_to_requested_date(self):
        df = _df([{"基金代码": "510300", "基金份额": "100"}])
        rows = mi._share_rows_from(df, "20261027")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["trade_date"], "20261027")

    def test_skips_bad_rows(self):
        df = _df([{"基金代码": "", "基金份额": "1"},
                  {"基金代码": "510300", "基金份额": "-1"},
                  {"基金代码": "510500", "基金份额": ""}])
        self.assertEqual(mi._share_rows_from(df, "20261027"), [])


class CatchupTest(unittest.TestCase):
    def _counts(self):
        return {"2026-10-27": 173, "2026-10-26": 361, "2026-10-23": 361}

    def test_only_thin_days_are_refetched(self):
        df = _df([{"基金代码": "510300", "基金份额": "100",
                   "统计日期": "2026-10-27"}])
        with mock.patch.object(mi, "_etf_share_day_counts",
                               return_value=self._counts()), \
                mock.patch.object(mi, "_fetch_sse_scale",
                                  return_value=df) as fetch, \
                mock.patch.object(mi, "relevant_codes",
                                  return_value={"510300"}), \
                mock.patch.object(mi, "datetime") as dt, \
                mock.patch("backend.engine.metrics_store.save",
                           return_value=1) as save:
            dt.now.return_value = datetime(2026, 10, 28, 7, 30)
            out = mi.catchup_etf_share()
        self.assertTrue(out["ok"])
        fetch.assert_called_once_with("20261027")
        self.assertEqual(save.call_count, 1)
        self.assertEqual(len(out["filled"]), 1)
        self.assertEqual(out["filled"][0]["date"], "2026-10-27")
        self.assertEqual(out["filled"][0]["added"], 1)

    def test_complete_days_are_left_alone(self):
        with mock.patch.object(mi, "_etf_share_day_counts",
                               return_value=self._counts()), \
                mock.patch.object(mi, "relevant_codes", return_value=set()), \
                mock.patch.object(mi, "_fetch_sse_scale") as fetch, \
                mock.patch.object(mi, "datetime") as dt:
            dt.now.return_value = datetime(2026, 10, 28, 7, 30)
            out = mi.catchup_etf_share(days=2)     # 只审最近 2 天
        # 最近两天是 10-27(薄) 与 10-26(满) —— 10-26 不该被重取
        self.assertEqual([c.args[0] for c in fetch.call_args_list if c.args],
                         ["20261027"])
        self.assertEqual(len(out["filled"]), 1)

    def test_today_is_skipped(self):
        counts = {"2026-10-28": 10, "2026-10-27": 361}
        with mock.patch.object(mi, "_etf_share_day_counts",
                               return_value=counts), \
                mock.patch.object(mi, "relevant_codes", return_value=set()), \
                mock.patch.object(mi, "_fetch_sse_scale") as fetch, \
                mock.patch.object(mi, "datetime") as dt:
            dt.now.return_value = datetime(2026, 10, 28, 15, 25)
            out = mi.catchup_etf_share(days=2)
        fetch.assert_not_called()
        self.assertEqual(out["filled"], [])

    def test_fetch_error_is_recorded_not_raised(self):
        with mock.patch.object(mi, "_etf_share_day_counts",
                               return_value=self._counts()), \
                mock.patch.object(mi, "_fetch_sse_scale",
                                  side_effect=RuntimeError("boom")), \
                mock.patch.object(mi, "datetime") as dt:
            dt.now.return_value = datetime(2026, 10, 28, 7, 30)
            out = mi.catchup_etf_share()
        self.assertTrue(out["ok"])
        self.assertEqual(len(out["filled"]), 1)
        self.assertIn("boom", out["filled"][0]["error"])

    def test_no_database_is_not_an_error(self):
        with mock.patch.object(mi, "_etf_share_day_counts", return_value={}), \
                mock.patch.object(mi, "_fetch_sse_scale") as fetch:
            out = mi.catchup_etf_share()
        self.assertEqual(out, {"checked": 0, "filled": [], "ok": True})
        fetch.assert_not_called()


class CalendarRefreshWiringTest(unittest.TestCase):
    def test_catchup_stage_is_in_calendar_refresh(self):
        from backend import job_defs
        res = job_defs._job_calendar_refresh({"dry_run": True})
        self.assertIn("etf_share_catchup", res.summary["stages"])


if __name__ == "__main__":
    unittest.main()
