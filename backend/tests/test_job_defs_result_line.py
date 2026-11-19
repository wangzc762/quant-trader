"""日报「今日结论」一行的接线测试（第 52 轮）。

两个函数各自可单测（:mod:`backend.engine.result_line` 与
:func:`backend.job_defs._result_line_for_report`），这里只盯**接线**：
什么时候多出一行、多在哪一行，以及不传参时正文是否与改动前逐字节相同。
"""
import unittest
from unittest import mock

from backend import job_defs


def _row(code, action, day="2026-11-19", created_at=None):
    return {
        "stock_code": code,
        "action": action,
        "created_at": created_at or f"{day} 08:52:00",
    }


class ResultLineHelperTest(unittest.TestCase):
    """``_result_line_for_report``：读台账 → 一行；任何异常都降级成空串。"""

    def _call(self, rows, *, day="2026-11-19", side_effect=None, logs=None):
        kwargs = {"return_value": rows}
        if side_effect is not None:
            kwargs = {"side_effect": side_effect}
        # storage 是函数里惰性 import 的，patch 要打在真模块上
        with mock.patch("backend.storage.list_signals", **kwargs), \
                mock.patch.object(job_defs, "_funnel_line_for_report",
                                  return_value=""):
            # 漏斗行同属日报旁路（第 53 轮加的）：本文件只测「今日结论」，
            # 照例桩成空串，避免以后复用它构造整篇日报时静默多一行。
            if logs is None:
                return job_defs._result_line_for_report(day)
            with self.assertLogs("backend.job_defs", level="WARNING") as captured:
                out = job_defs._result_line_for_report(day)
            logs.extend(captured.output)
            return out

    def test_buy_day_has_line(self):
        rows = [_row("600519", "买入"), _row("600036", "持有")]
        self.assertEqual(self._call(rows), "今日结论：买入 1（600519）｜卖出 0｜持有 1")

    def test_idle_day_is_silent(self):
        # quiet_when_idle=True：只有「持有」的日子不出声
        rows = [_row("600036", "持有"), _row("601398", "持有")]
        self.assertEqual(self._call(rows), "")

    def test_other_days_are_filtered_out(self):
        rows = [_row("600519", "买入", day="2026-11-18"),
                _row("600036", "持有")]
        self.assertEqual(self._call(rows), "")

    def test_storage_failure_degrades_to_empty(self):
        logs = []
        out = self._call(None, side_effect=RuntimeError("db gone"), logs=logs)
        self.assertEqual(out, "")
        self.assertTrue(any("今日结论行取数失败" in line for line in logs), logs)

    def test_non_string_result_degrades_to_empty(self):
        # 引擎被人换掉、返回 None/列表时也不许把非字符串塞进正文
        with mock.patch("backend.storage.list_signals", return_value=[]):
            with mock.patch("backend.engine.result_line.format_line",
                            return_value=object()):
                self.assertEqual(job_defs._result_line_for_report("2026-11-19"), "")

    def test_default_day_comes_from_today(self):
        rows = [_row("600519", "买入", day="2026-11-19")]
        from datetime import datetime
        with mock.patch("backend.storage.list_signals", return_value=rows), \
                mock.patch.object(job_defs, "datetime") as fake_datetime:
            fake_datetime.now.return_value = datetime(2026, 11, 19, 9, 0, 0)
            self.assertIn("买入 1（600519）", job_defs._result_line_for_report())


class ResultLineWiringTest(unittest.TestCase):
    """``_daily_report_text``：result_text 非空时多一行，且排在「为什么没买」之前。"""

    BASE = dict(
        date="2026-11-19",
        trading_day=True,
        jobs={},
        missing=[],
        failed=[],
        news_text="",
        budget_text="",
        exec_stats={"signals": 0, "buys": 0, "sells": 0},
    )

    def _text(self, **overrides):
        kwargs = dict(self.BASE)
        kwargs.update(overrides)
        return job_defs._daily_report_text(**kwargs)

    def test_without_result_text_is_byte_identical(self):
        self.assertEqual(self._text(), self._text(result_text=""))

    def test_result_line_appears_once_before_no_trade(self):
        text = self._text(result_text="今日结论：买入 1（600519）｜卖出 0｜持有 1",
                          no_trade_line="为什么没买：闸门开着，只是没标的")
        lines = text.splitlines()
        idx = [i for i, line in enumerate(lines) if line.startswith("今日结论：")]
        self.assertEqual(len(idx), 1, lines)
        no_trade = [i for i, line in enumerate(lines) if line.startswith("为什么没买：")]
        self.assertEqual(len(no_trade), 1, lines)
        self.assertLess(idx[0], no_trade[0], "今日结论应排在「为什么没买」之前")

    def test_empty_result_text_adds_nothing(self):
        base = self._text(no_trade_line="为什么没买：x")
        with_empty = self._text(no_trade_line="为什么没买：x", result_text="")
        self.assertEqual(base, with_empty)
        self.assertNotIn("今日结论", with_empty)


if __name__ == "__main__":  # pragma: no cover
    unittest.main(verbosity=2)
