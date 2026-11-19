# -*- coding: utf-8 -*-
"""日报「闸门」一行（第 10 轮）：``_regime_days`` 取数 + ``_streak_line_for_report`` 降级。

为什么单独一个文件：这一行要读指数日线、逐日调 ``regime_as_of``（约 1~2 秒），
是本轮唯一带真实取数的旁路；它的失败路径（没有库存、模块没落地、返回脏值）比
成功路径更值得钉住 —— 日报不能因为一行统计而挂，不显示时正文必须与改动前
逐字节相同。

打桩注意：``_streak_line_for_report`` 里是 ``from backend.engine import
regime_streak``，这个形式**先取包属性**。只 ``patch.dict(sys.modules, …)`` 不够，
必须同时 ``patch.object(backend.engine, "regime_streak", fake)`` —— 与第 24 轮
记录的是同一个坑。
"""

from __future__ import annotations

import inspect
import sys
import types
import unittest
from unittest import mock

from backend import job_defs


class _Frame:
    """最小 DataFrame 替身：只实现 ``frame["date"].tolist()``。"""

    def __init__(self, dates, empty=False):
        self._dates = list(dates)
        self.empty = empty

    def __getitem__(self, name):
        if name != "date":
            raise KeyError(name)
        return types.SimpleNamespace(tolist=lambda: list(self._dates))


def _fake_streak(summary=None, line="闸门：已关 52 天（历史最长防御 52 天）",
                 summarize_error=None, format_error=None):
    module = types.ModuleType("backend.engine.regime_streak")

    def _summarize(rows):
        if summarize_error is not None:
            raise summarize_error
        return summary if summary is not None else {"days": len(rows)}

    def _format(summary_):
        if format_error is not None:
            raise format_error
        return line

    module.summarize = _summarize
    module.format_line = _format
    return module


class JobDefsStreakDaysTest(unittest.TestCase):
    """``_regime_days``：把指数日线变成逐日档位，任何一步失败都返回空列表。"""

    def _patch_bars(self, frame=None, error=None, as_of=None):
        import backend.engine as engine_pkg

        bar_store = types.ModuleType("backend.engine.bar_store")
        if error is not None:
            bar_store.load_bars = mock.Mock(side_effect=error)
        else:
            bar_store.load_bars = mock.Mock(return_value=frame)
        market_regime = types.ModuleType("backend.engine.market_regime")
        market_regime.BAR_KEY = "IDX000300"
        market_regime.regime_as_of = as_of or mock.Mock(
            return_value={"regime": "防御", "allow_buy": False})
        return [
            mock.patch.dict(sys.modules, {"backend.engine.bar_store": bar_store,
                                          "backend.engine.market_regime": market_regime}),
            mock.patch.object(engine_pkg, "bar_store", bar_store, create=True),
            mock.patch.object(engine_pkg, "market_regime", market_regime, create=True),
        ]

    def test_returns_rows_in_day_order_and_keeps_allow_flag(self):
        dates = ["2026-11-06", "2026-11-04", "2026-11-05"]
        as_of = mock.Mock(side_effect=lambda day: {
            "regime": "防御", "allow_buy": False, "day": day})
        patches = self._patch_bars(_Frame(dates), as_of=as_of)
        for p in patches:
            p.start()
        try:
            rows = job_defs._regime_days(limit=0)
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertEqual([r["day"] for r in rows],
                         ["2026-11-04", "2026-11-05", "2026-11-06"])
        self.assertTrue(all(r["allow_buy"] is False for r in rows))
        self.assertTrue(all(r["regime"] == "防御" for r in rows))

    def test_limit_keeps_the_most_recent_days(self):
        dates = [f"2026-11-{i:02d}" for i in range(1, 11)]
        patches = self._patch_bars(_Frame(dates))
        for p in patches:
            p.start()
        try:
            rows = job_defs._regime_days(limit=3)
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertEqual([r["day"] for r in rows],
                         ["2026-11-08", "2026-11-09", "2026-11-10"])

    def test_empty_frame_returns_empty(self):
        patches = self._patch_bars(_Frame([], empty=True))
        for p in patches:
            p.start()
        try:
            self.assertEqual(job_defs._regime_days(), [])
        finally:
            for p in reversed(patches):
                p.stop()

    def test_none_frame_returns_empty(self):
        patches = self._patch_bars(None)
        for p in patches:
            p.start()
        try:
            self.assertEqual(job_defs._regime_days(), [])
        finally:
            for p in reversed(patches):
                p.stop()

    def test_load_bars_error_returns_empty(self):
        patches = self._patch_bars(error=RuntimeError("mongo down"))
        for p in patches:
            p.start()
        try:
            with self.assertLogs(job_defs.logger, level="DEBUG") as logs:
                self.assertEqual(job_defs._regime_days(), [])
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertTrue(any("档位日历" in line for line in logs.output))

    def test_regime_as_of_error_returns_empty(self):
        as_of = mock.Mock(side_effect=ValueError("bad date"))
        patches = self._patch_bars(_Frame(["2026-11-06"]), as_of=as_of)
        for p in patches:
            p.start()
        try:
            with self.assertLogs(job_defs.logger, level="DEBUG"):
                self.assertEqual(job_defs._regime_days(), [])
        finally:
            for p in reversed(patches):
                p.stop()

    def test_rows_without_regime_are_dropped(self):
        as_of = mock.Mock(return_value={"allow_buy": True})
        patches = self._patch_bars(_Frame(["2026-11-06"]), as_of=as_of)
        for p in patches:
            p.start()
        try:
            self.assertEqual(job_defs._regime_days(), [])
        finally:
            for p in reversed(patches):
                p.stop()

    def test_non_dict_regime_result_is_dropped(self):
        as_of = mock.Mock(return_value=["防御"])
        patches = self._patch_bars(_Frame(["2026-11-06"]), as_of=as_of)
        for p in patches:
            p.start()
        try:
            self.assertEqual(job_defs._regime_days(), [])
        finally:
            for p in reversed(patches):
                p.stop()


class JobDefsStreakLineTest(unittest.TestCase):
    """``_streak_line_for_report``：透传 + 每一步失败都静默降级成空串。"""

    def _with_module(self, module):
        import backend.engine as engine_pkg

        return [
            mock.patch.dict(sys.modules, {"backend.engine.regime_streak": module}),
            mock.patch.object(engine_pkg, "regime_streak", module, create=True),
        ]

    def _call(self, module, rows=None):
        patches = self._with_module(module)
        for p in patches:
            p.start()
        try:
            return job_defs._streak_line_for_report(rows=rows)
        finally:
            for p in reversed(patches):
                p.stop()

    def test_returns_formatted_line(self):
        rows = [{"day": "2026-11-06", "regime": "防御", "allow_buy": False}]
        self.assertEqual(self._call(_fake_streak(), rows=rows),
                         "闸门：已关 52 天（历史最长防御 52 天）")

    def test_passes_rows_to_summarize(self):
        seen = {}
        module = _fake_streak()

        def _summarize(rows):
            seen["rows"] = rows
            return {"days": len(rows)}

        module.summarize = _summarize
        rows = [{"day": "2026-11-06", "regime": "防御", "allow_buy": False}]
        self._call(module, rows=rows)
        self.assertIs(seen["rows"], rows)

    def test_missing_module_returns_empty(self):
        import backend.engine as engine_pkg

        with mock.patch.dict(sys.modules, {"backend.engine.regime_streak": None}), \
                mock.patch.object(engine_pkg, "regime_streak", None, create=True):
            with self.assertLogs(job_defs.logger, level="DEBUG"):
                self.assertEqual(
                    job_defs._streak_line_for_report(rows=[{"day": "2026-11-06"}]), "")

    def test_summarize_error_returns_empty(self):
        module = _fake_streak(summarize_error=RuntimeError("boom"))
        with self.assertLogs(job_defs.logger, level="DEBUG"):
            self.assertEqual(
                self._call(module, rows=[{"day": "2026-11-06"}]), "")

    def test_format_line_error_returns_empty(self):
        module = _fake_streak(format_error=RuntimeError("boom"))
        with self.assertLogs(job_defs.logger, level="DEBUG"):
            self.assertEqual(
                self._call(module, rows=[{"day": "2026-11-06"}]), "")

    def test_non_string_line_returns_empty(self):
        self.assertEqual(self._call(_fake_streak(line=None),
                                    rows=[{"day": "2026-11-06"}]), "")

    def test_blank_line_returns_empty(self):
        self.assertEqual(self._call(_fake_streak(line="   "),
                                    rows=[{"day": "2026-11-06"}]), "")

    def test_empty_rows_returns_empty_without_calling_summarize(self):
        module = _fake_streak()
        module.summarize = mock.Mock(side_effect=AssertionError("不该被调用"))
        self.assertEqual(self._call(module, rows=[]), "")

    def test_uses_live_rows_when_not_injected(self):
        rows = [{"day": "2026-11-06", "regime": "防御", "allow_buy": False}]
        patches = self._with_module(_fake_streak())
        patches.append(mock.patch.object(job_defs, "_regime_days",
                                         return_value=rows))
        for p in patches:
            p.start()
        try:
            self.assertTrue(job_defs._streak_line_for_report())
        finally:
            for p in reversed(patches):
                p.stop()


class JobDefsStreakReportTest(unittest.TestCase):
    """正文接线：位置、幂等、以及「没有这一行时逐字节不变」。"""

    BASE = dict(date="2026-11-18", trading_day=True, jobs={}, missing=[], failed=[],
                news_text="")

    def test_line_sits_between_resume_and_shadow(self):
        text = job_defs._daily_report_text(
            **self.BASE, no_trade_line="为什么没买：防御档拦截 15 只",
            resume_line="离买入还差：均线 +1.87%",
            streak_line="闸门：已关 52 天（历史最长防御 52 天）",
            shadow_line="影子：篮子 -1.09%")
        lines = text.splitlines()
        self.assertEqual(sum("闸门：" in line for line in lines), 1)
        self.assertLess(lines.index("离买入还差：均线 +1.87%"),
                        lines.index("闸门：已关 52 天（历史最长防御 52 天）"))
        self.assertLess(lines.index("闸门：已关 52 天（历史最长防御 52 天）"),
                        lines.index("影子：篮子 -1.09%"))

    def test_empty_line_is_byte_identical(self):
        with_empty = job_defs._daily_report_text(
            **self.BASE, resume_line="离买入还差：均线 +1.87%", streak_line="")
        without = job_defs._daily_report_text(
            **self.BASE, resume_line="离买入还差：均线 +1.87%")
        self.assertEqual(with_empty, without)

    def test_last_three_params_stay_audit_shadow_maturity(self):
        params = list(inspect.signature(job_defs._daily_report_text).parameters)
        self.assertEqual(params[-3:], ["audit_line", "shadow_line", "maturity_line"])

    def test_window_constant_is_sane(self):
        self.assertGreaterEqual(job_defs.STREAK_WINDOW_DAYS, 600)
        self.assertLessEqual(job_defs.STREAK_WINDOW_DAYS, 2000)

    def test_job_daily_report_passes_the_line(self):
        with mock.patch.object(job_defs, "_safe_is_trading_day", return_value=True), \
                mock.patch.object(job_defs, "_calendar_trusted", return_value=True), \
                mock.patch.object(job_defs, "_stage_due", return_value=False), \
                mock.patch("backend.scheduler_store.list_runs", return_value=[]), \
                mock.patch.object(job_defs, "_today_regime", return_value={}), \
                mock.patch.object(job_defs, "_resume_line_for_report", return_value=""), \
                mock.patch.object(job_defs, "_gap_history_append", return_value=0), \
                mock.patch.object(job_defs, "_audit_line_for_report", return_value=""), \
                mock.patch.object(job_defs, "_shadow_line_for_report", return_value=""), \
                mock.patch.object(job_defs, "_no_trade_line_for_report", return_value=""), \
                mock.patch.object(job_defs, "_equity_maturity_line", return_value=""), \
                mock.patch.object(job_defs, "_news_quality_for_report",
                                  return_value=(None, "")), \
                mock.patch.object(job_defs, "_deep_budget_for_report", return_value={}), \
                mock.patch.object(job_defs, "_exec_stats_for_report", return_value={}), \
                mock.patch.object(job_defs, "_track_line_for_report", return_value=""), \
                mock.patch.object(job_defs, "_result_line_for_report", return_value=""), \
                mock.patch.object(job_defs, "_funnel_line_for_report", return_value=""), \
                mock.patch.object(job_defs, "_streak_line_for_report",
                                  return_value="闸门：已关 52 天（历史最长防御 52 天）"):
            result = job_defs._job_daily_report({"dry_run": False})
        self.assertIn("闸门：已关 52 天（历史最长防御 52 天）",
                      result.summary["report_text"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
