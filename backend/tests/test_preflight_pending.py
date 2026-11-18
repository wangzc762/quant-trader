"""收盘后、16:30 前手动触发预检时，不该把「今天日线还没发」报成缺失（round 25）。

`_bars_freshness` 取的是 `last_settled_trading_day()`：15:00 之后它返回今天。
15:45 手动跑预检时今天这根日线当然还没发布，按「缺失」报会变成一次假警报
（实测：17 只全报缺，触发 data:bars_missing 告警）。15:25 的 bar_warmup 已经
用 `_today_bars_pending` 承认了这段窗口，预检这里要复用同一判据。
"""
import unittest
from unittest import mock

from backend import job_defs


class BarsPendingNotMissingTest(unittest.TestCase):

    def _run(self, fresh):
        report = {"status": "ok", "critical_failed": [], "non_critical_failed": [],
                  "dependencies": {}}
        with mock.patch("backend.health.check_all", return_value=report), \
             mock.patch.object(job_defs, "_bars_freshness", return_value=fresh), \
             mock.patch.object(job_defs, "_metrics_freshness",
                               return_value={"status": "ok", "target": "2026-10-22",
                                             "checked": 3, "missing": [],
                                             "missing_total": 0}), \
             mock.patch("backend.engine.metrics_ingest.ingest_suspend_today",
                        return_value={"ok": True, "date": "2026-10-23",
                                      "取到": 8, "入库": 0}), \
             mock.patch("backend.alerts.emit") as emit, \
             mock.patch("backend.alerts.resolve"), \
             mock.patch("backend.alerts.active_alerts", return_value=[]):
            return job_defs._job_dependency_preflight({"dry_run": False}), emit

    def test_pending_is_skipped_not_failed(self):
        result, emit = self._run({"status": "pending", "target": "2026-10-23",
                                  "checked": 0, "missing": [], "missing_total": 0,
                                  "reason": "2026-10-23 的日线尚未发布（16:30 前属正常）"})
        stage = result.summary["stages"]["bars"]
        self.assertEqual(stage["status"], "skipped")
        self.assertEqual(result.status, "succeeded")
        self.assertFalse(emit.called)
        self.assertTrue(any("尚未发布" in w for w in result.warnings))

    def test_missing_is_still_failed(self):
        result, emit = self._run({"status": "missing", "target": "2026-10-22",
                                  "checked": 3, "missing": ["510880"],
                                  "missing_total": 1})
        self.assertEqual(result.summary["stages"]["bars"]["status"], "failed")
        self.assertEqual(result.status, "partial")
        self.assertTrue(emit.called)

    def test_only_today_target_is_pending(self):
        """2026-10-27 08:20 的真实 bug：target 是昨天，却被判成「尚未发布」。

        当时 `_bars_freshness` 复用 `_today_bars_pending(target)`，那个函数问的是
        「库里停在上一交易日算不算正常」，对昨天的 target 恒为 True —— 于是
        10-26 的日线明明已经到了，预检仍整段 skipped，等于这道关卡没生效。
        """
        from datetime import datetime, timedelta

        from backend.engine import bar_store

        now = datetime.now().replace(hour=8, minute=20)
        yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
        today = now.strftime("%Y-%m-%d")
        with mock.patch.object(bar_store, "BARS_PUBLISH_DEADLINE", (23, 59)), \
             mock.patch("backend.engine.trade_calendar.is_trading_day",
                        return_value=True):
            self.assertFalse(bar_store.bars_publish_pending(yesterday, now=now))
            self.assertTrue(bar_store.bars_publish_pending(today, now=now))
            self.assertFalse(bar_store.bars_publish_pending(None, now=now))


if __name__ == "__main__":
    unittest.main()
