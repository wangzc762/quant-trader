"""盘前预检：上一交易日的资金流/基本面是否真的到齐。

事故背景：15:25 的盘后阶段抓不了当天（Tushare 傍晚才发布），补「昨天」指标
的是 07:30 `calendar_refresh` 的 metrics 阶段。它一旦静默落空，阶段照样是
succeeded，08:50 的盘前分析却拿着更旧的数据算因子，台账上完全看不出来。
这里按关注名单点名核对，缺就当场补一次再报警。
"""
import unittest
from datetime import datetime
from unittest.mock import patch

from backend import job_defs


class MetricsFreshnessTest(unittest.TestCase):
    TARGET = "2026-10-23"

    def _run(self, missing_by_kind, codes=("600519", "000858", "000001"),
             still_missing_after_repair=None):
        calls = {"ingest": 0}

        def fake_missing(kind, date, cs):
            self.assertEqual(date, self.TARGET)
            if calls["ingest"] and still_missing_after_repair is not None:
                return ([c for c in still_missing_after_repair]
                        if kind == "fund_flow" else [])
            return [c for c in missing_by_kind.get(kind, [])]

        def fake_ingest(day):
            calls["ingest"] += 1
            return {"date": day, "ok": True}

        with patch("backend.engine.trade_calendar.last_settled_trading_day",
                   return_value=self.TARGET), \
             patch("backend.engine.metrics_ingest.relevant_codes",
                   return_value=list(codes) + ["510300"]), \
             patch("backend.engine.metrics_ingest.is_etf_code",
                   side_effect=lambda c: c.startswith("51")), \
             patch("backend.engine.metrics_store.missing_codes",
                   side_effect=fake_missing), \
             patch("backend.engine.metrics_ingest.ingest_day",
                   side_effect=fake_ingest):
            out = job_defs._metrics_freshness()
        return out, calls

    def test_all_present_is_ok_and_no_repair(self):
        out, calls = self._run({})
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["checked"], 3, "ETF 不该计入名单")
        self.assertEqual(calls["ingest"], 0)

    def test_missing_triggers_one_repair_then_recheck(self):
        out, calls = self._run({"fund_flow": ["000001"]}, still_missing_after_repair=[])
        self.assertEqual(calls["ingest"], 1)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["repaired"], ["000001"])

    def test_still_missing_after_repair_is_reported(self):
        out, calls = self._run({"fund_flow": ["000001"]}, still_missing_after_repair=["000001"])
        self.assertEqual(calls["ingest"], 1)
        self.assertEqual(out["status"], "missing")
        self.assertEqual(out["missing"], ["000001"])
        self.assertTrue(out["repair_attempted"])

    def test_basic_kind_counts_too(self):
        out, _ = self._run({"basic": ["600519"]}, still_missing_after_repair=[])
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["repaired"], ["600519"])

    def test_no_codes_is_unknown(self):
        with patch("backend.engine.trade_calendar.last_settled_trading_day",
                   return_value=self.TARGET), \
             patch("backend.engine.metrics_ingest.relevant_codes", return_value=[]):
            out = job_defs._metrics_freshness()
        self.assertEqual(out["status"], "unknown")

    def test_today_before_1800_is_pending(self):
        today = datetime.now(job_defs.SHANGHAI).date().isoformat()
        with patch("backend.engine.trade_calendar.last_settled_trading_day",
                   return_value=today), \
             patch.object(job_defs, "datetime") as fake_dt:
            fake_dt.now.return_value = datetime(2026, 10, 26, 9, 0)
            fake_dt.now.return_value = fake_dt.now.return_value.replace(tzinfo=None)
            out = job_defs._metrics_freshness()
        self.assertEqual(out["status"], "pending")
        self.assertIn("18:00", out["reason"])


class PreflightWiringTest(unittest.TestCase):
    def test_missing_metrics_marks_job_partial(self):
        met = {"status": "missing", "target": "2026-10-23", "checked": 3,
               "missing": ["000001"], "missing_total": 1, "repaired": [],
               "repair_attempted": False}
        with patch("backend.health.check_all",
                   return_value={"status": "ok", "critical_failed": [],
                                 "non_critical_failed": [],
                                 "dependencies": {}}), \
             patch.object(job_defs, "_bars_freshness",
                          return_value={"status": "ok", "target": "2026-10-23",
                                        "checked": 3, "missing": [],
                                        "missing_total": 0}), \
             patch.object(job_defs, "_metrics_freshness", return_value=met), \
             patch("backend.engine.metrics_ingest.ingest_suspend_today",
                   return_value={"ok": True, "fetched": 0, "stored": 0}):
            res = job_defs._job_dependency_preflight({"dry_run": False})
        self.assertEqual(res.status, "partial")
        self.assertEqual(res.summary["stages"]["metrics"]["status"], "failed")
        self.assertTrue(any("资金流/基本面" in w for w in res.warnings))

    def test_pending_metrics_is_skipped_not_failed(self):
        met = {"status": "pending", "target": "2026-10-26", "checked": 0,
               "missing": [], "missing_total": 0, "reason": "尚未发布"}
        with patch("backend.health.check_all",
                   return_value={"status": "ok", "critical_failed": [],
                                 "non_critical_failed": [],
                                 "dependencies": {}}), \
             patch.object(job_defs, "_bars_freshness",
                          return_value={"status": "ok", "target": "2026-10-26",
                                        "checked": 3, "missing": [],
                                        "missing_total": 0}), \
             patch.object(job_defs, "_metrics_freshness", return_value=met), \
             patch("backend.engine.metrics_ingest.ingest_suspend_today",
                   return_value={"ok": True, "fetched": 0, "stored": 0}):
            res = job_defs._job_dependency_preflight({"dry_run": False})
        self.assertEqual(res.summary["stages"]["metrics"]["status"], "skipped")
        self.assertEqual(res.status, "succeeded")


class MissingCodesStoreTest(unittest.TestCase):
    def test_returns_codes_absent_on_that_day(self):
        from backend.engine import metrics_store

        class FakeColl:
            def distinct(self, field, query):
                assert query["kind"] == "fund_flow"
                return ["600519"]

        with patch.object(metrics_store, "_coll", return_value=FakeColl()):
            out = metrics_store.missing_codes("fund_flow", "2026-10-23",
                                              ["600519", "000858"])
        self.assertEqual(out, ["000858"])

    def test_unavailable_db_returns_empty(self):
        from backend.engine import metrics_store
        with patch.object(metrics_store, "_coll", return_value=None):
            self.assertEqual(metrics_store.missing_codes("basic", "2026-10-23",
                                                         ["600519"]), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
