"""盘前 08:20 要替 15:25 的 pending 结账。

盘后预热允许「今天这根日线还没发布」（`BARS_PUBLISH_DEADLINE` 前算 pending，
不算失败）。可是 pending 只是先记账 —— 如果上游那天根本没发数据，第二天早上
没有第二道关卡去验，这天的选股、因子、复盘就会全部悄悄用旧数据，台账上还是
「过」。

所以 `dependency_preflight`（08:20，盘前分析之前）追加一道数据侧预检：
上一交易日的日线在「自选股 + 上一轮实盘候选 + 模拟盘持仓」里是否齐全。
"""

import unittest
from unittest import mock

import pandas as pd

from backend import job_defs


def _bars(last_date):
    return pd.DataFrame({"date": [last_date], "close": [1.0]})


class _Base(unittest.TestCase):
    target = "2026-10-22"

    def setUp(self):
        stack = [
            mock.patch("backend.engine.trade_calendar.last_settled_trading_day",
                       return_value=self.target),
            mock.patch("backend.config.get_watch_codes", return_value=["600519", "000858"]),
            mock.patch("backend.engine.screener.get_latest_screening",
                       return_value={"candidates": [{"code": "510880"}, {"code": "512890"}]}),
            mock.patch("backend.storage.list_positions",
                       return_value=[{"stock_code": "159915.SZ"}]),
            # 预检的 pending 判据是「target 是不是今天」，与机器时钟有关；
            # 这里固定成「不是今天 → 不待发布」。
            mock.patch("backend.engine.bar_store.bars_publish_pending",
                       return_value=False),
        ]
        for p in stack:
            p.start()
            self.addCleanup(p.stop)

    def _bars_side_effect(self, mapping):
        def fn(code):
            if code in mapping:
                return _bars(mapping[code])
            return _bars(self.target)
        return fn


class BarsFreshnessCollectTest(_Base):
    def test_checks_watchlist_candidates_and_positions(self):
        with mock.patch("backend.engine.bar_store.load_bars",
                        side_effect=self._bars_side_effect({})):
            r = job_defs._bars_freshness()
        self.assertEqual(r["checked"], 5)      # 2 自选 + 2 候选 + 1 持仓（去重后）
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["missing"], [])

    def test_missing_last_trading_day_is_reported(self):
        with mock.patch("backend.engine.bar_store.load_bars",
                        side_effect=self._bars_side_effect({"510880": "2026-10-21"})), \
             mock.patch("backend.engine.qbot_strategies._fetch_daily_bars_extended",
                        return_value=None), \
             mock.patch("backend.engine.screener._code_to_type", return_value="etf_broad"):
            r = job_defs._bars_freshness()
        self.assertEqual(r["status"], "missing")
        self.assertEqual(r["missing"], ["510880"])
        self.assertEqual(r["missing_total"], 1)
        self.assertEqual(r["repaired"], [])

    def test_unknown_calendar(self):
        with mock.patch("backend.engine.trade_calendar.last_settled_trading_day",
                        return_value=None):
            r = job_defs._bars_freshness()
        self.assertEqual(r["status"], "unknown")


class BarsRepairDepthTest(_Base):
    """补洞时不能只补 10 天。

    2026-10-27 实测：库里 13 只标的只剩 6~37 根 K 线，全部出自这条补洞路径
    （`_repair_bars` 原来固定从 target-10 天拉）。均线/区间类因子随后就在残缺
    序列上算出一个看起来正常的数字，比缺数据更危险。
    """

    def _run_with_depth(self, have):
        seen = {}
        state = {"fixed": False}

        def _load(code):
            if not state["fixed"]:
                return _bars("2026-10-21")
            return _bars(self.target)

        def _fetch(code, start, end, instrument_type=None):
            state["fixed"] = True
            seen["start"] = start
            return _bars(self.target)

        with mock.patch("backend.engine.bar_store.load_bars", side_effect=_load), \
             mock.patch("backend.engine.bar_store.coverage",
                        return_value=("2026-09-01", "2026-10-21", have)), \
             mock.patch("backend.engine.qbot_strategies._fetch_daily_bars_extended",
                        side_effect=_fetch), \
             mock.patch("backend.engine.screener._code_to_type", return_value="etf_broad"):
            r = job_defs._bars_freshness()
        return r, seen

    def test_shallow_history_is_backfilled_deep(self):
        r, seen = self._run_with_depth(have=8)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(seen["start"], "2026-02-04")   # target - 260 天
        self.assertLessEqual(seen["start"], "2026-02-10")

    def test_normal_history_only_fills_the_gap(self):
        r, seen = self._run_with_depth(have=200)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(seen["start"], "2026-10-12")   # target - 10 天


class BarsAutoRepairTest(_Base):
    """缺了就补，补上了就不再报警 —— 否则每天 08:20 都会"发现"一个 08:50 自己会好的缺口。"""

    def test_gap_is_repaired_before_reporting(self):
        state = {"fixed": False}

        def _load(code):
            if code == "510880" and not state["fixed"]:
                return _bars("2026-10-21")
            return _bars(self.target)

        def _fetch(code, start, end, instrument_type=None):
            state["fixed"] = True
            return _bars(self.target)

        with mock.patch("backend.engine.bar_store.load_bars", side_effect=_load), \
             mock.patch("backend.engine.qbot_strategies._fetch_daily_bars_extended",
                        side_effect=_fetch), \
             mock.patch("backend.engine.screener._code_to_type", return_value="etf_broad"):
            r = job_defs._bars_freshness()
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["repaired"], ["510880"])
        self.assertEqual(r["missing"], [])

    def test_unrepairable_gap_still_reported(self):
        def _fetch(code, start, end, instrument_type=None):
            raise RuntimeError("upstream down")

        with mock.patch("backend.engine.bar_store.load_bars",
                        side_effect=self._bars_side_effect({"510880": "2026-10-21"})), \
             mock.patch("backend.engine.qbot_strategies._fetch_daily_bars_extended",
                        side_effect=_fetch), \
             mock.patch("backend.engine.screener._code_to_type", return_value="etf_broad"):
            r = job_defs._bars_freshness()
        self.assertEqual(r["status"], "missing")
        self.assertEqual(r["missing"], ["510880"])
        self.assertEqual(r["repaired"], [])

    def test_no_repair_when_disabled(self):
        with mock.patch("backend.engine.bar_store.load_bars",
                        side_effect=self._bars_side_effect({"510880": "2026-10-21"})), \
             mock.patch("backend.engine.qbot_strategies._fetch_daily_bars_extended") as fetch:
            r = job_defs._bars_freshness(auto_repair=False)
        self.assertEqual(r["status"], "missing")
        fetch.assert_not_called()


class PreflightBarsStageTest(_Base):
    HEALTH_OK = {"status": "ok", "critical_failed": [], "non_critical_failed": [],
                 "dependencies": {}}
    HEALTH_DEGRADED = {"status": "degraded", "critical_failed": [],
                       "non_critical_failed": ["mongodb"], "dependencies": {}}

    def _run(self, freshness, health=None):
        calls = {"emit": [], "resolve": []}

        def _emit(items):
            calls["emit"].extend(items)

        def _resolve(keys):
            calls["resolve"].extend(keys)

        with mock.patch("backend.health.check_all", return_value=health or self.HEALTH_OK), \
             mock.patch.object(job_defs, "_bars_freshness", return_value=freshness), \
             mock.patch("backend.engine.metrics_ingest.ingest_suspend_today",
                        return_value={"ok": True, "date": self.target, "取到": 0, "入库": 0}), \
             mock.patch("backend.alerts.emit", side_effect=_emit), \
             mock.patch("backend.alerts.resolve", side_effect=_resolve), \
             mock.patch("backend.alerts.active_alerts", return_value=[]):
            result = job_defs._job_dependency_preflight({"dry_run": False})
        return result, calls

    def test_clean_bars_keep_status_and_resolve(self):
        result, calls = self._run({"status": "ok", "target": self.target, "checked": 3,
                                   "missing": [], "missing_total": 0})
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(result.summary["stages"]["bars"]["status"], "ok")
        self.assertIn(f"data:bars_missing:{self.target}", calls["resolve"])

    def test_missing_bars_downgrade_to_partial_and_alert(self):
        result, calls = self._run({"status": "missing", "target": self.target, "checked": 3,
                                   "missing": ["510880"], "missing_total": 1})
        self.assertEqual(result.status, "partial")
        self.assertTrue(any("缺 2026-10-22 日线" in w for w in result.warnings))
        al = calls["emit"][0]
        self.assertEqual(al.key, f"data:bars_missing:{self.target}")
        self.assertEqual(al.severity, "warning")
        self.assertIn("510880", al.detail)

    def test_repair_attempt_is_reported_in_warning_and_alert(self):
        """补过还是缺，报警里必须写清楚"试过了" —— 否则看图的人会以为是没去补。"""
        result, calls = self._run({"status": "missing", "target": self.target, "checked": 3,
                                   "missing": ["510880"], "missing_total": 1,
                                   "repaired": [], "repair_attempted": True})
        self.assertEqual(result.status, "partial")
        self.assertTrue(any("已当场尝试补拉" in w for w in result.warnings))
        self.assertIn("已尝试自动补拉", calls["emit"][0].detail)
        self.assertTrue(result.summary["stages"]["bars"]["detail"]["repair_attempted"])

    def test_critical_failure_stays_failed(self):
        result, _ = self._run({"status": "missing", "target": self.target, "checked": 3,
                               "missing": ["510880"], "missing_total": 1},
                              health={"status": "unavailable", "critical_failed": ["mysql"],
                                      "non_critical_failed": [], "dependencies": {}})
        self.assertEqual(result.status, "failed")

    def test_unknown_calendar_is_skipped_with_warning(self):
        result, calls = self._run({"status": "unknown", "target": None, "checked": 0,
                                   "missing": []})
        self.assertEqual(result.summary["stages"]["bars"]["status"], "skipped")
        self.assertTrue(any("交易日历不可用" in w for w in result.warnings))
        self.assertEqual(calls["emit"], [])

    def test_dry_run_skips_everything(self):
        result = job_defs._job_dependency_preflight({"dry_run": True})
        self.assertEqual(result.status, "succeeded")
        self.assertNotIn("bars", result.summary["stages"])


if __name__ == "__main__":
    unittest.main()
