"""日报「信号漏斗」一行（第 53 轮）。

这一行回答的是「今天有多少候选、其中多少想买、多少被风控拦下、拦在哪」。
本文件只测三件事：取数口径与降级、被拒理由归类、以及接线位置 ——
不连 Mongo / MySQL / 真实数据库（``storage.list_signals`` 一律打桩）。
"""
import inspect
import logging
import sys
import unicodedata
import unittest
from datetime import datetime
from unittest import mock

from backend import job_defs

DAY = "2026-11-19"
RESULT = "今日结论：买入 4（600519、600036）｜卖出 0｜持有 11"
FUNNEL = "漏斗：候选 15 → 买入 4 → 风控通过 0/4（大盘防御 4）"


def _row(code, action, *, day=DAY, passed=True, reason=None, created_at=None):
    return {
        "stock_code": code,
        "action": action,
        "passed_risk": passed,
        "reject_reason": reason,
        "created_at": created_at or f"{day} 09:31:00",
    }


def _buy(code, *, passed=False, reason=None, day=DAY):
    return _row(code, "买入", day=day, passed=passed, reason=reason)


def _hold(code, *, day=DAY):
    return _row(code, "持有", day=day)


def _display_width(text: str) -> int:
    """终端显示宽度：全角/宽字符算 2 列，歧义宽度也按 2 列保守估计。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F", "A") else 1
               for ch in text)


class DailyFunnelLineTest(unittest.TestCase):
    """``_funnel_line_for_report``：口径、格式、降级。"""

    def _call(self, rows=(), *, day=DAY):
        with mock.patch("backend.storage.list_signals",
                        return_value=list(rows)) as lister:
            return job_defs._funnel_line_for_report(day), lister

    def test_buy_day_matches_the_spec_format(self):
        rows = [_hold(f"60{i:04d}") for i in range(11)]
        rows += [_buy(f"6005{i}", reason="大盘防御：防御档，停止买入") for i in range(4)]
        line, lister = self._call(rows)
        self.assertEqual(line, FUNNEL)
        self.assertEqual(lister.call_args.kwargs["limit"],
                         job_defs._FUNNEL_SIGNAL_SCAN_LIMIT)

    def test_no_buy_day_has_no_parenthesis(self):
        rows = [_hold(f"60{i:04d}") for i in range(15)]
        line, _ = self._call(rows)
        self.assertEqual(line, "漏斗：候选 15 → 买入 0 → 风控通过 0/0")
        self.assertNotIn("（", line)

    def test_all_buys_passed_has_no_parenthesis(self):
        rows = [_buy("600519", passed=True), _buy("600036", passed=True)]
        line, _ = self._call(rows)
        self.assertEqual(line, "漏斗：候选 2 → 买入 2 → 风控通过 2/2")

    def test_passed_risk_as_int_still_counts(self):
        # SQLite 里 passed_risk 是 INTEGER 0/1，不是 bool
        rows = [dict(_buy("600519"), passed_risk=1),
                dict(_buy("600036"), passed_risk=0, reject_reason="置信度 0.55 低于阈值")]
        line, _ = self._call(rows)
        self.assertEqual(line, "漏斗：候选 2 → 买入 2 → 风控通过 1/2（置信度不足 1）")

    def test_rejected_without_reason_omits_parenthesis(self):
        rows = [_buy("600519", reason=None), _buy("600036", reason="  ")]
        line, _ = self._call(rows)
        self.assertEqual(line, "漏斗：候选 2 → 买入 2 → 风控通过 0/2")

    def test_passed_buy_with_stale_reason_is_not_classified(self):
        # 风控放行却残留了 reject_reason（重试路径）：不该算进「被拒原因」。
        rows = [_buy("600519", passed=True, reason="大盘防御：旧理由")]
        line, _ = self._call(rows)
        self.assertEqual(line, "漏斗：候选 1 → 买入 1 → 风控通过 1/1")

    def test_no_signals_returns_empty(self):
        line, _ = self._call([])
        self.assertEqual(line, "")

    def test_other_days_are_filtered_out(self):
        rows = [_buy("600519", day="2026-11-18"), _hold("600036", day="2026-11-18")]
        line, _ = self._call(rows)
        self.assertEqual(line, "")

    def test_default_day_comes_from_beijing_today(self):
        rows = [_buy("600519", passed=True)]
        with mock.patch("backend.storage.list_signals", return_value=rows), \
                mock.patch.object(job_defs, "datetime") as fake_datetime:
            fake_datetime.now.return_value = datetime(2026, 11, 19, 9, 0, 0)
            line = job_defs._funnel_line_for_report()
        self.assertEqual(line, "漏斗：候选 1 → 买入 1 → 风控通过 1/1")

    def test_storage_failure_degrades_to_empty_with_debug_only(self):
        with mock.patch("backend.storage.list_signals",
                        side_effect=RuntimeError("db gone")):
            with self.assertLogs("backend.job_defs", level="DEBUG") as captured:
                line = job_defs._funnel_line_for_report(DAY)
        self.assertEqual(line, "")
        self.assertTrue(any("信号漏斗行取数失败" in r.getMessage()
                            for r in captured.records), captured.output)
        # 旁路一行，失败只配 DEBUG：WARNING 会在日报里制造噪声告警。
        self.assertEqual([r.levelno for r in captured.records], [logging.DEBUG])

    def test_missing_storage_module_degrades_to_empty(self):
        import backend.storage  # noqa: F401 - 先确保包属性存在，才能模拟「缺席」
        import backend as backend_pkg

        with mock.patch.dict(sys.modules, {"backend.storage": None}), \
                mock.patch.object(backend_pkg, "storage", None):
            with self.assertLogs("backend.job_defs", level="DEBUG") as captured:
                line = job_defs._funnel_line_for_report(DAY)
        self.assertEqual(line, "")
        self.assertTrue(any("信号漏斗行取数失败" in r.getMessage()
                            for r in captured.records), captured.output)


class DailyFunnelReasonTest(unittest.TestCase):
    """被拒理由 → 标签：4 个关键词类各一例，外加「其它」与并列优先级。"""

    def _line(self, reasons):
        rows = [_buy(f"6005{i:02d}", reason=reason)
                for i, reason in enumerate(reasons)]
        with mock.patch("backend.storage.list_signals", return_value=rows):
            return job_defs._funnel_line_for_report(DAY)

    def test_four_reason_classes(self):
        cases = (
            ("大盘防御：防御档，停止买入", "大盘防御"),
            ("单日亏损超限，今日停止交易", "单日亏损超限"),
            ("置信度 0.55 低于买入阈值 0.60", "置信度不足"),
            ("可用资金 ¥1600.00 不足一手（约需 ¥2400.00）", "资金不足"),
            ("资金不足（需 ¥2400，余 ¥1600）", "资金不足"),
            ("现金不够一手", "资金不足"),
            ("涨停无法成交", "其它"),
        )
        for reason, label in cases:
            with self.subTest(reason=reason):
                self.assertEqual(
                    self._line([reason]),
                    f"漏斗：候选 1 → 买入 1 → 风控通过 0/1（{label} 1）")

    def test_most_common_reason_wins(self):
        line = self._line(["置信度 0.55 低于阈值",
                           "大盘防御：防御档",
                           "大盘防御：防御档",
                           "单日亏损超限，今日停止交易"])
        self.assertEqual(line, "漏斗：候选 4 → 买入 4 → 风控通过 0/4（大盘防御 2）")

    def test_tie_uses_fixed_priority(self):
        # 并列时按 _FUNNEL_REJECT_LABELS 的顺序：大盘防御 优先于 置信度不足。
        line = self._line(["置信度 0.55 低于阈值", "大盘防御：防御档"])
        self.assertIn("（大盘防御 1）", line)


class DailyFunnelWidthTest(unittest.TestCase):
    def test_spec_example_fits_in_100_columns(self):
        self.assertLessEqual(_display_width(FUNNEL), 100)

    def test_worst_case_fits_in_100_columns(self):
        # 取数上限 2000 条、全部是买入且被同一类拦下：数字位数与标签都拉满。
        rows = [_buy(f"60{i:04d}", reason="单日亏损超限，今日停止交易")
                for i in range(job_defs._FUNNEL_SIGNAL_SCAN_LIMIT)]
        with mock.patch("backend.storage.list_signals", return_value=rows):
            line = job_defs._funnel_line_for_report(DAY)
        self.assertIn("候选 2000 → 买入 2000 → 风控通过 0/2000", line)
        self.assertIn("（单日亏损超限 2000）", line)
        self.assertLessEqual(_display_width(line), 100, line)


class DailyFunnelReportTextTest(unittest.TestCase):
    """``_daily_report_text``：漏斗行紧跟「今日结论」之后、「为什么没买」之前。"""

    BASE = dict(date=DAY, trading_day=True, jobs={}, missing=[], failed=[],
                news_text="")

    def _text(self, **kwargs) -> str:
        return job_defs._daily_report_text(**self.BASE, **kwargs)

    def test_line_sits_right_after_result_line(self):
        no_trade = "为什么没买：闸门开着，只是没标的"
        lines = self._text(result_text=RESULT, funnel_text=FUNNEL,
                           no_trade_line=no_trade).splitlines()
        self.assertEqual(lines.count(FUNNEL), 1, lines)
        self.assertEqual(lines.index(FUNNEL), lines.index(RESULT) + 1, lines)
        self.assertLess(lines.index(FUNNEL), lines.index(no_trade), lines)

    def test_omitted_and_empty_are_byte_identical(self):
        without = self._text(result_text=RESULT, no_trade_line="为什么没买：x")
        with_empty = self._text(result_text=RESULT, no_trade_line="为什么没买：x",
                                funnel_text="")
        self.assertEqual(with_empty, without)

    def test_without_line_adds_nothing(self):
        text = self._text(result_text=RESULT)
        self.assertNotIn("漏斗", text)
        self.assertEqual(text, self._text(result_text=RESULT, funnel_text=""))

    def test_signature_sits_between_result_and_no_trade(self):
        sig = inspect.signature(job_defs._daily_report_text)
        names = list(sig.parameters)
        self.assertEqual(names.index("funnel_text"),
                         names.index("result_text") + 1)
        self.assertEqual(names.index("funnel_text") + 1,
                         names.index("no_trade_line"))
        self.assertEqual(sig.parameters["funnel_text"].default, "")
        # 既有契约：末三个仍是 audit / shadow / maturity（见 resume/shadow 用例）。
        self.assertEqual(names[-3:], ["audit_line", "shadow_line", "maturity_line"])


class DailyFunnelJobWiringTest(unittest.TestCase):
    """``_job_daily_report`` 的调用点：确实用今天的日期取数并接进正文。"""

    def test_job_passes_today_and_renders_after_result_line(self):
        funnel = mock.Mock(return_value=FUNNEL)
        patches = [
            mock.patch.object(job_defs, "_calendar_trusted", return_value=True),
            mock.patch.object(job_defs, "_safe_is_trading_day", return_value=True),
            mock.patch("backend.scheduler_store.list_runs", return_value=[]),
            mock.patch.object(job_defs, "_stage_due", return_value=False),
            mock.patch.object(job_defs, "_today_regime", return_value={}),
            mock.patch.object(job_defs, "_gap_history_append", return_value=0),
            mock.patch.object(job_defs, "_news_quality_for_report",
                              return_value=(None, "")),
            mock.patch.object(job_defs, "_deep_budget_for_report", return_value={}),
            mock.patch.object(job_defs, "_exec_stats_for_report", return_value={}),
            mock.patch.object(job_defs, "_equity_maturity_line", return_value=""),
            mock.patch.object(job_defs, "_audit_line_for_report", return_value=""),
            mock.patch.object(job_defs, "_shadow_line_for_report", return_value=""),
            mock.patch.object(job_defs, "_no_trade_line_for_report", return_value=""),
            mock.patch.object(job_defs, "_resume_line_for_report", return_value=""),
            mock.patch.object(job_defs, "_streak_line_for_report", return_value=""),
            mock.patch.object(job_defs, "_track_line_for_report", return_value=""),
            mock.patch.object(job_defs, "_result_line_for_report",
                              return_value=RESULT),
            mock.patch.object(job_defs, "_funnel_line_for_report", funnel),
        ]
        for patcher in patches:
            patcher.start()
        try:
            result = job_defs._job_daily_report({"dry_run": False})
        finally:
            for patcher in reversed(patches):
                patcher.stop()

        today = datetime.now(job_defs.SHANGHAI).strftime("%Y-%m-%d")
        funnel.assert_called_once_with(today)
        lines = result.summary["report_text"].splitlines()
        self.assertEqual(lines.index(FUNNEL), lines.index(RESULT) + 1, lines)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(result.warnings, [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main(verbosity=2)
