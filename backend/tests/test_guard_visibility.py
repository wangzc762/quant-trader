"""「保护看起来在跑、其实是空的」必须自己说话。

两类：
1. 停牌保护：`suspend_d` 连续多个交易日返回 0 行时，「今天没人停牌」和
   「没有权限、永远查不到」在库里一模一样，保护实际是空转的。
2. K 线预热：盘后 15:25 缺「今天这根」是上游还没发布，不该记成补不到。
"""

import unittest
from unittest import mock

from backend.engine import bar_store, tradability


class TradabilityStatusTest(unittest.TestCase):
    def test_no_rows_means_inactive(self):
        # 生产库里有历史拉取标记，必须一起打成空，否则用例依赖线上状态
        with mock.patch("backend.engine.metrics_store.coverage",
                        return_value={"available": True, "rows": 0}), \
                mock.patch.object(tradability, "_fetch_marker", return_value={}):
            st = tradability.status()
        self.assertFalse(st["active"])
        self.assertIn("从未成功拉取过停牌数据", st["reason"])

    def test_stale_rows_mean_inactive(self):
        # 标记过期同样要判未生效（标记是「拉过没」，不是「拉的数据新不新」）
        with mock.patch("backend.engine.metrics_store.coverage",
                        return_value={"available": True, "rows": 12, "newest": "2026-09-01"}), \
                mock.patch("backend.engine.metrics_store.is_live_stale", return_value=True), \
                mock.patch.object(tradability, "_fetch_marker",
                                  return_value={"date": "2026-09-01", "fetched": 12}):
            st = tradability.status()
        self.assertFalse(st["active"])
        self.assertIn("已过期", st["reason"])

    def test_fresh_rows_mean_active(self):
        with mock.patch("backend.engine.metrics_store.coverage",
                        return_value={"available": True, "rows": 12, "newest": "2026-10-21"}), \
                mock.patch("backend.engine.metrics_store.is_live_stale", return_value=False):
            st = tradability.status()
        self.assertTrue(st["active"])
        self.assertEqual(st["newest"], "2026-10-21")


class TodayBarsPendingTest(unittest.TestCase):
    def test_after_deadline_is_not_pending(self):
        with mock.patch.object(bar_store, "BARS_PUBLISH_DEADLINE", (0, 0)):
            self.assertFalse(bar_store._today_bars_pending("2026-10-21"))

    def test_one_day_behind_before_deadline_is_pending(self):
        # 判据是「上一交易日」：库里停在上一交易日 = 只差今天这根
        with mock.patch.object(bar_store, "BARS_PUBLISH_DEADLINE", (23, 59)), \
                mock.patch("backend.engine.trade_calendar.is_trading_day", return_value=True), \
                mock.patch("backend.engine.trade_calendar.last_trading_day",
                           return_value="2026-10-21"):
            self.assertTrue(bar_store._today_bars_pending("2026-10-21"))

    def test_many_days_behind_is_a_real_gap(self):
        with mock.patch.object(bar_store, "BARS_PUBLISH_DEADLINE", (23, 59)), \
                mock.patch("backend.engine.trade_calendar.is_trading_day", return_value=True), \
                mock.patch("backend.engine.trade_calendar.last_trading_day",
                           return_value="2026-10-23"):
            self.assertFalse(bar_store._today_bars_pending("2026-10-10"))

    def test_non_trading_day_is_not_pending(self):
        with mock.patch.object(bar_store, "BARS_PUBLISH_DEADLINE", (23, 59)), \
                mock.patch("backend.engine.trade_calendar.is_trading_day", return_value=False), \
                mock.patch.object(bar_store, "stale_days", return_value=1):
            self.assertFalse(bar_store._today_bars_pending("2026-10-18"))


class MetricsStageGuardTest(unittest.TestCase):
    def test_inactive_guard_is_reported_in_stage_detail(self):
        from backend import job_defs
        with mock.patch("backend.engine.metrics_ingest.ingest_day",
                        return_value={"ok": True, "date": "2026-10-21"}), \
                mock.patch("backend.engine.metrics_store.prune", return_value=0), \
                mock.patch("backend.engine.metrics_store.prune_irrelevant", return_value=0), \
                mock.patch("backend.engine.tradability.status",
                           return_value={"active": False, "rows": 0,
                                         "newest": None, "reason": "从未入库"}):
            r = job_defs._refresh_metrics("2026-10-21")
        self.assertFalse(r["guards"]["suspend"]["active"])
        self.assertTrue(any("停牌保护未生效" in w for w in r["warnings"]))

    def test_active_guard_adds_no_warning(self):
        from backend import job_defs
        with mock.patch("backend.engine.metrics_ingest.ingest_day",
                        return_value={"ok": True, "date": "2026-10-21"}), \
                mock.patch("backend.engine.metrics_store.prune", return_value=0), \
                mock.patch("backend.engine.metrics_store.prune_irrelevant", return_value=0), \
                mock.patch("backend.engine.tradability.status",
                           return_value={"active": True, "rows": 9,
                                         "newest": "2026-10-21", "reason": ""}):
            r = job_defs._refresh_metrics("2026-10-21")
        self.assertTrue(r["guards"]["suspend"]["active"])
        self.assertFalse(r.get("warnings"))


if __name__ == "__main__":
    unittest.main()
