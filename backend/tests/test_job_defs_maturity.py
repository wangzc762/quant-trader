"""日报抬头「净值成熟度」与影子历史留痕（第 23 轮）。

三件事各自只影响「多出来的一行/一个文件」，因此这里同时钉住两件事：
1. 缺数据时输出与改动前逐字节相同（不显示半句话）；
2. 有数据时文案与位置固定（抬头紧跟标题行）。
"""

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from backend import job_defs

SB_NAME = "backend.scripts.shadow_benchmark"


def _rows(count, start_day=1):
    return [{"record_date": f"2026-10-{start_day + i:02d}" if start_day + i <= 31
             else f"2026-11-{start_day + i - 31:02d}",
             "total_assets": 5582.36} for i in range(count)]


class FakeModule:
    """最小可用的假 shadow_benchmark（只实现被探测到的入口）。"""

    def __init__(self, reports=None, line="影子：假数据", records=None, written=0):
        self._reports = reports if reports is not None else []
        self._line = line
        self._records = records
        self.appended = []
        self._written = written

    def shadow_reports(self):
        return self._reports

    def format_multi_line(self, reports):
        return self._line

    def shadow_lines(self):
        return self._line

    def history_records(self, reports, day=None):  # noqa: ARG002 - 匹配真实签名
        return self._records if self._records is not None else list(reports)

    def append_history(self, path, records):
        self.appended.append((path, list(records)))
        return self._written


class MaturityLineTest(unittest.TestCase):
    def _call(self, rows=None, exc=None):
        class FakeDb:
            @staticmethod
            def get_daily_equity(days):  # noqa: ARG004 - 与真实签名一致
                if exc is not None:
                    raise exc
                return rows

        import backend

        # 只 patch sys.modules 不够：`from backend import mysql_db` 先取包属性，
        # 容器里真实模块早就 import 过，假模块会被静默忽略（本机过得去、容器红）。
        with patch.dict(sys.modules, {"backend.mysql_db": FakeDb}), \
                patch.object(backend, "mysql_db", FakeDb, create=True):
            return job_defs._equity_maturity_line()

    def test_counts_partial_window(self):
        self.assertEqual(self._call(_rows(21)),
                         "净值已记录 21 个交易日（60 日窗口还差 39 天）")

    def test_full_window_says_full(self):
        self.assertEqual(self._call(_rows(60)),
                         "净值已记录 60 个交易日（60 日窗口已满）")

    def test_over_full_window_still_says_full(self):
        text = self._call(_rows(75))
        self.assertIn("已满", text)
        self.assertNotIn("还差", text)

    def test_empty_rows_is_silent(self):
        self.assertEqual(self._call([]), "")

    def test_failure_is_silent(self):
        self.assertEqual(self._call(exc=RuntimeError("mysql down")), "")

    def test_rows_without_dates_are_ignored(self):
        self.assertEqual(self._call([{"total_assets": 1.0}, {"record_date": "bad"}]),
                         "")

    def test_date_objects_are_accepted(self):
        import datetime as dt

        rows = [{"record_date": dt.date(2026, 11, 16)},
                {"record_date": dt.datetime(2026, 11, 17, 15, 0)}]
        self.assertEqual(self._call(rows),
                         "净值已记录 2 个交易日（60 日窗口还差 58 天）")


class ReportPlacementTest(unittest.TestCase):
    def _text(self, **kwargs):
        return job_defs._daily_report_text(
            "2026-11-17", True, {}, [], [], "新闻行", **kwargs)

    def test_maturity_line_sits_right_after_title(self):
        lines = self._text(maturity_line="净值已记录 21 个交易日（60 日窗口还差 39 天）").split("\n")
        self.assertEqual(lines[0], "2026-11-17 日报（交易日）")
        self.assertTrue(lines[1].startswith("净值已记录 21 个交易日"))

    def test_default_is_byte_identical(self):
        self.assertEqual(self._text(), self._text(maturity_line=""))

    def test_maturity_precedes_audit_and_shadow(self):
        lines = self._text(maturity_line="M", audit_line="A", shadow_line="S").split("\n")
        self.assertEqual(lines[0], "2026-11-17 日报（交易日）")
        self.assertEqual(lines[1], "M")
        self.assertIn("A", lines)
        self.assertLess(lines.index("M"), lines.index("A"))
        self.assertLess(lines.index("A"), lines.index("S"))


class FreshLineTest(unittest.TestCase):
    def _with_module(self, module):
        import backend.scripts as scripts_pkg

        return patch.dict(sys.modules, {SB_NAME: module}), \
            patch.object(scripts_pkg, "shadow_benchmark", module, create=True)

    def test_uses_shadow_reports_and_returns_them(self):
        module = FakeModule(reports=[{"days": 20}, {"days": 60}], line="L")
        a, b = self._with_module(module)
        with a, b:
            line, reports = job_defs._shadow_fresh_line(60)
        self.assertEqual(line, "L")
        self.assertEqual([r["days"] for r in reports], [20, 60])

    def test_falls_back_when_module_has_no_reports(self):
        class Legacy(FakeModule):
            shadow_reports = None   # 老版本模块没有这个入口

        module = Legacy(reports=[], line="L")
        a, b = self._with_module(module)
        with a, b:
            line, reports = job_defs._shadow_fresh_line(60)
        self.assertEqual(line, "L")
        self.assertIsNone(reports)

    def test_empty_module_returns_empty(self):
        module = FakeModule(reports=[], line="")
        a, b = self._with_module(module)
        with a, b:
            line, reports = job_defs._shadow_fresh_line(60)
        self.assertEqual(line, "")
        self.assertIsNone(reports)


class HistoryAppendTest(unittest.TestCase):
    @staticmethod
    def _ctx(module):
        import backend.scripts as scripts_pkg

        return patch.dict(sys.modules, {SB_NAME: module}), \
            patch.object(scripts_pkg, "shadow_benchmark", module, create=True)

    def test_append_uses_history_path_and_returns_count(self):
        module = FakeModule(records=[{"day": "2026-11-17", "days": 20}], written=2)
        a, b = self._ctx(module)
        with a, b:
            written = job_defs._shadow_history_append([{"days": 20}])
        self.assertEqual(written, 2)
        path, records = module.appended[0]
        self.assertEqual(path, job_defs.SHADOW_HISTORY_PATH)
        self.assertEqual(records, [{"day": "2026-11-17", "days": 20}])

    def test_gathers_reports_when_none(self):
        module = FakeModule(reports=[{"days": 20}], records=[{"days": 20}], written=1)
        a, b = self._ctx(module)
        with a, b:
            self.assertEqual(job_defs._shadow_history_append(), 1)
        self.assertEqual(module.appended[0][0], job_defs.SHADOW_HISTORY_PATH)

    def test_missing_hooks_are_silent(self):
        class NoHistory(FakeModule):
            history_records = None

        module = NoHistory()
        a, b = self._ctx(module)
        with a, b:
            self.assertEqual(job_defs._shadow_history_append([{"days": 20}]), 0)
        self.assertEqual(module.appended, [])

    def test_exception_is_silent(self):
        class Boom(FakeModule):
            def append_history(self, path, records):  # noqa: ARG002
                raise OSError("disk full")

        module = Boom(records=[{"days": 20}])
        a, b = self._ctx(module)
        with a, b:
            self.assertEqual(job_defs._shadow_history_append([{"days": 20}]), 0)

    def test_writes_into_tmp_path(self):
        """真写盘一遍：路径参数被真正传给 append_history。"""
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "shadow_history.jsonl")
            module = FakeModule(records=[{"days": 20}], written=1)
            a, b = self._ctx(module)
            with a, b, patch.object(job_defs, "SHADOW_HISTORY_PATH", target):
                job_defs._shadow_history_append([{"days": 20}])
            self.assertEqual(module.appended[0][0], target)


if __name__ == "__main__":
    unittest.main()
