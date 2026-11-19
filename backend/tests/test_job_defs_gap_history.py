# -*- coding: utf-8 -*-
"""日报留痕：「离买入还差」每天落一行，但不许改动日报正文。

留痕的价值在**时间序列**（缺口在收窄还是扩大、防御档持续几天），所以这里只
测两件事：①写入路径在各种失败下都不抛、②留痕成功与否都不改变日报正文。
"""
from __future__ import annotations

import re
import sys
import unittest
from unittest import mock

from backend import job_defs


def _patched_target(*, record=None, append=None):
    """把 `backend.engine.regime_gap_history` 换成一个可控假模块。"""
    module = mock.Mock()
    module.gap_record = record if record is not None else (lambda regime: {"day": "2026-11-18"})
    module.append_history = append if append is not None else (lambda path, records: len(records))
    return module


class _GapHistoryBase(unittest.TestCase):
    def setUp(self):
        import backend.engine as engine_pkg

        self._engine_pkg = engine_pkg

    def _use(self, module):
        patcher = mock.patch.object(self._engine_pkg, "regime_gap_history", module, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        return module


class GapHistoryAppendTest(_GapHistoryBase):
    REGIME = {"regime": "防御", "allow_buy": False, "close": 3976.46,
              "ma20": 4051.0, "ma60": 4327.93, "drawdown_pct": 15.86,
              "date": "2026-11-17"}

    def test_writes_one_row_and_returns_count(self):
        calls = []

        def append(path, records):
            calls.append((path, records))
            return len(records)

        self._use(_patched_target(append=append))
        self.assertEqual(job_defs._gap_history_append(self.REGIME), 1)
        self.assertEqual(len(calls), 1)
        path, records = calls[0]
        self.assertEqual(path, job_defs.GAP_HISTORY_PATH)
        self.assertEqual(records, [{"day": "2026-11-18"}])

    def test_same_day_second_write_returns_zero(self):
        state = {"written": 0}

        def append(path, records):
            if state["written"]:
                return 0
            state["written"] += 1
            return len(records)

        self._use(_patched_target(append=append))
        self.assertEqual(job_defs._gap_history_append(self.REGIME), 1)
        self.assertEqual(job_defs._gap_history_append(self.REGIME), 0)

    def test_append_return_value_is_cast_to_int(self):
        self._use(_patched_target(append=lambda path, records: "1"))
        self.assertEqual(job_defs._gap_history_append(self.REGIME), 1)

    def test_missing_module_is_silent(self):
        patcher = mock.patch.object(self._engine_pkg, "regime_gap_history", None, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertEqual(job_defs._gap_history_append(self.REGIME), 0)

    def test_missing_entrypoints_are_silent(self):
        module = mock.Mock(spec=[])
        self._use(module)
        self.assertEqual(job_defs._gap_history_append(self.REGIME), 0)

    def test_empty_record_skips_append(self):
        calls = []
        self._use(_patched_target(record=lambda regime: {},
                                  append=lambda path, records: calls.append(records) or 1))
        self.assertEqual(job_defs._gap_history_append(self.REGIME), 0)
        self.assertEqual(calls, [])

    def test_non_dict_regime_skips(self):
        appended = []
        self._use(_patched_target(append=lambda path, records: appended.append(records) or 1))
        for bad in ({}, [], "防御", 42):
            with self.subTest(bad=bad):
                self.assertEqual(job_defs._gap_history_append(bad), 0)
        self.assertEqual(appended, [])

    def test_regime_fetch_when_omitted(self):
        seen = []

        def record(regime):
            seen.append(regime)
            return {"day": "2026-11-18"}

        self._use(_patched_target(record=record))
        with mock.patch.object(job_defs, "_today_regime", return_value=self.REGIME):
            self.assertEqual(job_defs._gap_history_append(), 1)
        self.assertEqual(seen, [self.REGIME])

    def test_fetch_failure_returns_zero(self):
        self._use(_patched_target())
        with mock.patch.object(job_defs, "_today_regime", return_value={}):
            self.assertEqual(job_defs._gap_history_append(), 0)

    def test_append_exception_is_swallowed(self):
        def boom(path, records):
            raise OSError("磁盘满")

        self._use(_patched_target(append=boom))
        self.assertEqual(job_defs._gap_history_append(self.REGIME), 0)

    def test_record_exception_is_swallowed(self):
        def boom(regime):
            raise ValueError("坏输入")

        self._use(_patched_target(record=boom))
        self.assertEqual(job_defs._gap_history_append(self.REGIME), 0)

    def test_path_is_jsonl_and_differs_from_shadow(self):
        self.assertTrue(job_defs.GAP_HISTORY_PATH.endswith(".jsonl"))
        self.assertNotEqual(job_defs.GAP_HISTORY_PATH, job_defs.SHADOW_HISTORY_PATH)


class TodayRegimeTest(_GapHistoryBase):
    def test_returns_dict(self):
        fake = mock.Mock()
        fake.get_regime.return_value = {"regime": "防御"}
        with mock.patch.dict(sys.modules, {"backend.engine.market_regime": fake}):
            with mock.patch.object(self._engine_pkg, "market_regime", fake, create=True):
                self.assertEqual(job_defs._today_regime(), {"regime": "防御"})

    def test_none_becomes_empty_dict(self):
        fake = mock.Mock()
        fake.get_regime.return_value = None
        with mock.patch.dict(sys.modules, {"backend.engine.market_regime": fake}):
            with mock.patch.object(self._engine_pkg, "market_regime", fake, create=True):
                self.assertEqual(job_defs._today_regime(), {})

    def test_exception_becomes_empty_dict(self):
        fake = mock.Mock()
        fake.get_regime.side_effect = RuntimeError("行情源挂了")
        with mock.patch.dict(sys.modules, {"backend.engine.market_regime": fake}):
            with mock.patch.object(self._engine_pkg, "market_regime", fake, create=True):
                self.assertEqual(job_defs._today_regime(), {})

    def test_non_dict_becomes_empty_dict(self):
        fake = mock.Mock()
        fake.get_regime.return_value = ["防御"]
        with mock.patch.dict(sys.modules, {"backend.engine.market_regime": fake}):
            with mock.patch.object(self._engine_pkg, "market_regime", fake, create=True):
                self.assertEqual(job_defs._today_regime(), {})


class DailyReportUnaffectedTest(_GapHistoryBase):
    """留痕不许在日报正文里留下任何痕迹（字节级）。"""

    REGIME = {"regime": "防御", "allow_buy": False, "close": 3976.46,
              "ma20": 4051.0, "ma60": 4327.93, "drawdown_pct": 15.86,
              "date": "2026-11-17"}
    RESUME = "离买入还差：均线 +1.87%、回撤 +6.96%"

    def _text(self, resume_line=None):
        # 只桩到「日报正文」需要的边界：容器里这些取数每次要等 Mongo DNS 超时
        # （各 5s），不桩的话一个模块要跑两分钟。
        from backend import scheduler_store

        if resume_line is None:
            resume_line = self.RESUME
        with mock.patch.object(job_defs, "_today_regime", return_value=self.REGIME), \
                mock.patch.object(job_defs, "_resume_line_for_report", return_value=resume_line), \
                mock.patch.object(job_defs, "_streak_line_for_report", return_value=""), \
                mock.patch.object(job_defs, "_result_line_for_report", return_value=""), \
                mock.patch.object(job_defs, "_funnel_line_for_report", return_value=""), \
                mock.patch.object(job_defs, "_no_trade_line_for_report", return_value=""), \
                mock.patch.object(job_defs, "_audit_line_for_report", return_value=""), \
                mock.patch.object(job_defs, "_shadow_line_for_report", return_value=""), \
                mock.patch.object(job_defs, "_equity_maturity_line", return_value=""), \
                mock.patch.object(job_defs, "_news_quality_for_report", return_value=(None, "")), \
                mock.patch.object(job_defs, "_deep_budget_for_report", return_value={}), \
                mock.patch.object(job_defs, "_exec_stats_for_report", return_value={}), \
                mock.patch.object(job_defs, "_track_line_for_report", return_value=""), \
                mock.patch.object(job_defs, "_calendar_trusted", return_value=False), \
                mock.patch.object(scheduler_store, "list_runs", return_value=[]):
            result = job_defs._job_daily_report({"dry_run": True})
        return result.summary["report_text"]

    def test_text_identical_whether_written_or_not(self):
        self._use(_patched_target(append=lambda path, records: 1))
        written = self._text()
        self._use(_patched_target(append=lambda path, records: 0))
        skipped = self._text()
        self.assertEqual(written, skipped)

    def test_text_identical_when_history_module_explodes(self):
        self._use(_patched_target(record=lambda regime: (_ for _ in ()).throw(RuntimeError("x"))))
        broken = self._text()
        self._use(_patched_target())
        healthy = self._text()
        self.assertEqual(broken, healthy)

    def test_daily_report_appends_once_with_the_same_regime(self):
        seen = []

        def record(regime):
            seen.append(regime)
            return {"day": "2026-11-18"}

        self._use(_patched_target(record=record))
        self._text()
        self.assertEqual(len(seen), 1)
        self.assertIs(seen[0], self.REGIME)

    def test_empty_resume_line_adds_no_row(self):
        self._use(_patched_target())
        text = self._text(resume_line="")
        self.assertIsNone(re.search(r"^\s*离买入", text, re.MULTILINE))

    def test_non_empty_resume_line_appears_exactly_once(self):
        self._use(_patched_target())
        text = self._text()
        self.assertEqual(len(re.findall(r"^\s*离买入", text, re.MULTILINE)), 1)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
