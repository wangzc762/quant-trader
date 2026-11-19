# -*- coding: utf-8 -*-
"""日报「推荐留痕」一行：旁路取数 + 正文接线。

为什么单独一个文件：``_track_line_for_report`` 是日报里新增的只读旁路 ——
台账可能不存在、模块可能没装、读盘可能抛异常，这些失败路径都必须安静地
退化成「没有这一行」，否则日报会因为一行展示信息而挂掉。正文在不显示这一行
时必须与改动前逐字节相同，这条也在这里钉住。

打桩注意：``_track_line_for_report`` 里是 ``from backend.scripts.audit_production
import load_track_state, track_line``，所以模块缺席要往 ``sys.modules`` 里塞
``None``；正常路径则打桩 ``backend.scripts.audit_production`` 的两个属性。
"""

from __future__ import annotations

import inspect
import sys
import unittest
from unittest import mock

from backend import job_defs

#: 最小输入：标题 + 任务概况，其余段落按需传。
BASE = dict(date="2026-11-18", trading_day=True, jobs={}, missing=[],
            failed=[], news_text="")

TRACK = "留痕：4440 行｜最新 2026-11-18｜5 日超额 +0.73pp（n=642）"


def _text(**kwargs) -> str:
    return job_defs._daily_report_text(**BASE, **kwargs)


class DailyTrackLineTextTest(unittest.TestCase):
    """``_daily_report_text``：插入位置、恰好一次、空串零影响。"""

    def test_omitted_and_empty_are_byte_identical(self):
        kwargs = dict(
            audit_line="体检：近 7 天 可执行 0 天",
            no_trade_line="为什么没买：防御档拦截 15 只",
            resume_line="离买入还差：均线 +1.87%",
            streak_line="闸门：已关 52 天（历史最长防御 52 天）",
            shadow_line="影子：篮子 -1.09%",
        )
        without = _text(**kwargs)
        with_empty = _text(track_line="", **kwargs)
        self.assertEqual(with_empty, without)
        self.assertNotIn("留痕：", with_empty)

    def test_line_appears_once_between_streak_and_shadow(self):
        text = _text(
            streak_line="闸门：已关 52 天（历史最长防御 52 天）",
            track_line=TRACK,
            shadow_line="影子：篮子 -1.09%",
        )
        self.assertEqual(text.count(TRACK), 1)
        self.assertEqual(sum("留痕：" in line for line in text.splitlines()), 1)
        # 只断言相对顺序：这条流水线以后还会长行，绝对行号不是契约。
        self.assertLess(text.index("闸门："), text.index(TRACK))
        self.assertLess(text.index(TRACK), text.index("影子："))

    def test_signature_sits_between_streak_and_shadow(self):
        sig = inspect.signature(job_defs._daily_report_text)
        names = list(sig.parameters)
        self.assertLess(names.index("streak_line"), names.index("track_line"))
        self.assertLess(names.index("track_line"), names.index("shadow_line"))
        self.assertEqual(sig.parameters["track_line"].default, "")


class DailyTrackLineBypassTest(unittest.TestCase):
    """``_track_line_for_report``：透传一行；任何失败都退化成空串。"""

    def test_none_state_returns_empty(self):
        with mock.patch("backend.scripts.audit_production.load_track_state",
                        return_value=None):
            self.assertEqual(job_defs._track_line_for_report(), "")

    def test_missing_module_returns_empty(self):
        with mock.patch.dict(sys.modules,
                             {"backend.scripts.audit_production": None}):
            with self.assertLogs(job_defs.logger, level="WARNING") as logs:
                self.assertEqual(job_defs._track_line_for_report(), "")
        self.assertTrue(any("推荐留痕行取数失败" in line for line in logs.output))

    def test_load_state_exception_is_swallowed(self):
        with mock.patch("backend.scripts.audit_production.load_track_state",
                        side_effect=RuntimeError("mongo down")):
            with self.assertLogs(job_defs.logger, level="WARNING") as logs:
                self.assertEqual(job_defs._track_line_for_report(), "")
        self.assertTrue(any("RuntimeError" in line for line in logs.output))

    def test_non_dict_state_returns_empty(self):
        for junk in ("x", ["x"], 3):
            with mock.patch("backend.scripts.audit_production.load_track_state",
                            return_value=junk):
                self.assertEqual(job_defs._track_line_for_report(), "")

    def test_line_is_passed_through(self):
        state = {"rows": 4440, "latest_day": "2026-11-18", "horizons": {}}
        with mock.patch("backend.scripts.audit_production.load_track_state",
                        return_value=state), \
                mock.patch("backend.scripts.audit_production.track_line",
                           return_value="留痕：X") as render:
            self.assertEqual(job_defs._track_line_for_report(), "留痕：X")
        render.assert_called_once_with({"track": state})

    def test_overlong_line_is_clipped_by_track_line(self):
        state = {"rows": 4440,
                 "latest_day": "2026-11-18" + "x" * 200,
                 "horizons": {5: {"n": 642, "mean_excess": 0.73}}}
        with mock.patch("backend.scripts.audit_production.load_track_state",
                        return_value=state):
            line = job_defs._track_line_for_report()
        self.assertIsInstance(line, str)
        self.assertTrue(line.startswith("留痕："))
        self.assertLessEqual(len(line), 100)
        self.assertNotIn("\n", line)


class DailyTrackLineWiringTest(unittest.TestCase):
    """``_job_daily_report`` 的调用点：确实取数并传进正文。"""

    def _report_text(self, line: str) -> str:
        patches = [
            mock.patch.object(job_defs, "_safe_is_trading_day", return_value=True),
            mock.patch.object(job_defs, "_calendar_trusted", return_value=True),
            mock.patch.object(job_defs, "_stage_due", return_value=False),
            mock.patch("backend.scheduler_store.list_runs", return_value=[]),
            mock.patch.object(job_defs, "_today_regime", return_value={}),
            mock.patch.object(job_defs, "_resume_line_for_report", return_value=""),
            mock.patch.object(job_defs, "_gap_history_append", return_value=0),
            mock.patch.object(job_defs, "_audit_line_for_report", return_value=""),
            mock.patch.object(job_defs, "_shadow_line_for_report", return_value=""),
            mock.patch.object(job_defs, "_no_trade_line_for_report", return_value=""),
            mock.patch.object(job_defs, "_equity_maturity_line", return_value=""),
            mock.patch.object(job_defs, "_news_quality_for_report",
                              return_value=(None, "")),
            mock.patch.object(job_defs, "_deep_budget_for_report", return_value={}),
            mock.patch.object(job_defs, "_exec_stats_for_report", return_value={}),
            mock.patch.object(job_defs, "_streak_line_for_report", return_value=""),
            mock.patch.object(job_defs, "_track_line_for_report", return_value=line),
            mock.patch.object(job_defs, "_result_line_for_report", return_value=""),
            # 漏斗行（第 53 轮加的）插在「今日结论」之后；本文件不关心它，桩空串。
            mock.patch.object(job_defs, "_funnel_line_for_report", return_value=""),
        ]
        for patch_ in patches:
            patch_.start()
        try:
            result = job_defs._job_daily_report({"dry_run": False})
        finally:
            for patch_ in reversed(patches):
                patch_.stop()
        return result.summary["report_text"]

    def test_track_line_reaches_the_report_text(self):
        text = self._report_text(TRACK)
        self.assertIn(TRACK, text)
        self.assertEqual(text.count("留痕："), 1)

    def test_track_line_is_the_only_difference(self):
        with_line = self._report_text(TRACK)
        without_line = self._report_text("")
        lines_with = with_line.splitlines()
        self.assertEqual(lines_with.count(TRACK), 1)
        self.assertEqual([line for line in lines_with if line != TRACK],
                         without_line.splitlines())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
