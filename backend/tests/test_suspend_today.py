"""盘前单独抓「当天停牌名单」（round 25）。

为什么需要这一枪：

15:25 的数据阶段抓的是**上一个交易日** —— 因为 PE/资金流这些接口当天还没
发布。但停牌名单不一样：实测 ``suspend_d(trade_date=20261023)`` 在 10-23
当天开盘前就能返回记录（当天 8 条）。盘前如果不单独抓一次，用的就是昨天
的停牌名单，今天停牌的标的照样会被买进/卖出：停牌保护等于按旧名单工作。

这里钉住三件事：
1. 非交易日直接跳过（不浪费一次接口调用）；
2. 抓取成功要写「拉取标记」，否则 ``tradability.status()`` 会把
   「上游有数据、关注名单里没有」误报成「停牌保护未生效」（round 24 的假警报）；
3. 抓取失败要显式返回 ok=False，让 preflight 阶段变 partial，而不是静默成功。
"""
import unittest
from unittest import mock

from backend.engine import metrics_ingest


class SuspendTodayTest(unittest.TestCase):

    def test_non_trading_day_is_skipped(self):
        with mock.patch("backend.engine.trade_calendar.is_trading_day",
                        return_value=False):
            out = metrics_ingest.ingest_suspend_today("2026-10-24")
        self.assertTrue(out["skipped"])
        self.assertEqual(out["date"], "2026-10-24")

    def test_trading_day_writes_marker_with_raw_count(self):
        """上游 8 条、关注名单 0 条时，标记要记 8（否则会被当成保护没生效）。"""
        rows = [{"ts_code": "002731.SZ"}, {"ts_code": "002717.SZ"}]
        marks = []

        def _record(day, fetched, stored):
            marks.append((day, fetched, stored))

        with mock.patch("backend.engine.trade_calendar.is_trading_day",
                        return_value=True), \
             mock.patch.object(metrics_ingest, "_fetch_day", return_value=rows), \
             mock.patch.object(metrics_ingest, "_RAW_MARKET",
                               {"suspend": 8}, create=True), \
             mock.patch.object(metrics_ingest, "_record_suspend_fetch",
                               side_effect=_record), \
             mock.patch("backend.engine.metrics_store.save", return_value=0):
            out = metrics_ingest.ingest_suspend_today("2026-10-23")
        self.assertTrue(out["ok"])
        self.assertEqual(out["取到"], 8)
        self.assertEqual(marks, [("2026-10-23", 8, 0)])

    def test_fetch_failure_reports_not_ok(self):
        with mock.patch("backend.engine.trade_calendar.is_trading_day",
                        return_value=True), \
             mock.patch.object(metrics_ingest, "_fetch_day",
                               side_effect=RuntimeError("上游未返回")):
            out = metrics_ingest.ingest_suspend_today("2026-10-23")
        self.assertFalse(out["ok"])
        self.assertIn("上游未返回", out["error"])

    def test_preflight_has_suspend_stage(self):
        from backend import job_defs
        report = {"status": "ok", "critical_failed": [], "non_critical_failed": [],
                  "dependencies": {}}
        with mock.patch("backend.health.check_all", return_value=report), \
             mock.patch.object(job_defs, "_bars_freshness",
                               return_value={"status": "ok", "target": "2026-10-22",
                                             "checked": 3, "missing": [],
                                             "missing_total": 0}), \
             mock.patch.object(job_defs, "_metrics_freshness",
                               return_value={"status": "ok", "target": "2026-10-22",
                                             "checked": 3, "missing": [],
                                             "missing_total": 0}), \
             mock.patch("backend.engine.metrics_ingest.ingest_suspend_today",
                        return_value={"ok": True, "date": "2026-10-23",
                                      "取到": 8, "入库": 0}), \
             mock.patch("backend.alerts.emit"), mock.patch("backend.alerts.resolve"), \
             mock.patch("backend.alerts.active_alerts", return_value=[]):
            result = job_defs._job_dependency_preflight({"dry_run": False})
        stage = result.summary["stages"]["suspend"]
        self.assertEqual(stage["status"], "ok")
        self.assertEqual(stage["detail"]["取到"], 8)
        self.assertEqual(result.status, "succeeded")

    def test_preflight_suspend_failure_makes_partial(self):
        from backend import job_defs
        report = {"status": "ok", "critical_failed": [], "non_critical_failed": [],
                  "dependencies": {}}
        with mock.patch("backend.health.check_all", return_value=report), \
             mock.patch.object(job_defs, "_bars_freshness",
                               return_value={"status": "ok", "target": "2026-10-22",
                                             "checked": 3, "missing": [],
                                             "missing_total": 0}), \
             mock.patch.object(job_defs, "_metrics_freshness",
                               return_value={"status": "ok", "target": "2026-10-22",
                                             "checked": 3, "missing": [],
                                             "missing_total": 0}), \
             mock.patch("backend.engine.metrics_ingest.ingest_suspend_today",
                        return_value={"ok": False, "date": "2026-10-23",
                                      "error": "上游未返回"}), \
             mock.patch("backend.alerts.emit"), mock.patch("backend.alerts.resolve"), \
             mock.patch("backend.alerts.active_alerts", return_value=[]):
            result = job_defs._job_dependency_preflight({"dry_run": False})
        self.assertEqual(result.status, "partial")
        self.assertTrue(any("停牌名单" in w for w in result.warnings))


if __name__ == "__main__":
    unittest.main()
