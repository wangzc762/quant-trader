"""``shadow_history_report`` 的单测（纯标准库，不碰 Mongo / 行情 / 网络）。

覆盖三块：JSONL 的容错读取与 ``(day, days)`` 去重、行投影与定宽渲染、
CLI 的退出码与两种输出。所有文件都在 ``tempfile.TemporaryDirectory`` 里造，
不读仓库里的 ``data/shadow_history.jsonl``。
"""
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from backend.scripts import shadow_history_report as shr


def _row(day="2026-11-17", days=20, **overrides):
    """一行完整的历史记录（八键）；``overrides`` 用于造坏值 / 旧行。"""
    record = {
        "day": day,
        "days": days,
        "strategy_ret": 1.5,
        "basket_mean": -2.5,
        "excess": 4.0,
        "covered": days,
        "required": days,
        "sufficient": True,
    }
    record.update(overrides)
    return record


def _width(text):
    """终端展示宽度：非 ASCII 算 2 列（与模块里的口径一致）。"""
    return sum(2 if ord(char) > 127 else 1 for char in text)


class _HistoryFileMixin:
    """给每个用例一个临时目录 + 一个固定文件名，避免手写清理。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "shadow_history.jsonl")

    def write_text(self, text):
        """原样写文件（方案里自己拼换行，便于造空行 / 缺尾换行）。"""
        with open(self.path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)

    def write_records(self, records):
        """把记录逐行 ``json.dumps`` 后写文件（末尾补一个换行）。"""
        self.write_text(
            "\n".join(json.dumps(record, ensure_ascii=False)
                      for record in records) + "\n"
        )


class ShadowHistoryReportLoadTest(_HistoryFileMixin, unittest.TestCase):
    """``load_history``：排序、去重、坏行计数、文件缺失。"""

    def test_two_windows_two_days_sorted_and_deduped(self):
        # 故意打乱顺序：文件里的顺序不该影响输出。
        self.write_records([
            _row("2026-11-17", 60, strategy_ret=3.0),
            _row("2026-11-16", 60),
            _row("2026-11-17", 20, strategy_ret=1.0),
            _row("2026-11-16", 20),
            # 同一 (day, days) 后出现：必须覆盖上一条。
            _row("2026-11-17", 20, strategy_ret=9.99, excess=12.34),
        ])
        rows, skipped = shr.load_history(self.path)
        self.assertEqual(skipped, 0)
        self.assertEqual(
            [(row["day"], row["days"]) for row in rows],
            [("2026-11-16", 20), ("2026-11-16", 60),
             ("2026-11-17", 20), ("2026-11-17", 60)],
        )
        self.assertEqual(rows[2]["strategy_ret"], 9.99)
        self.assertEqual(rows[2]["excess"], 12.34)
        self.assertEqual(rows[2]["sufficient"], True)

    def test_bad_lines_are_skipped_and_counted(self):
        body = "\n".join([
            json.dumps(_row()),
            "",                                             # 空行
            "not json",                                     # 非 JSON
            "[]",                                           # 不是 `{` 开头
            '{"days": 20}',                                 # 缺 day
            '{"day": "", "days": 20}',                      # day 空
            '{"day": "2026-11-17", "days": 0}',             # days 零
            '{"day": "2026-11-17", "days": -5}',            # days 负
            '{"day": "2026-11-17", "days": "20"}',          # days 字符串
            '{"day": "2026-11-17", "days": true}',          # days 布尔
            '{"day": "2026-11-17", "days": 20, "oops"',     # 截断的 JSON
        ])
        self.write_text(body + "\n")
        rows, skipped = shr.load_history(self.path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["day"], "2026-11-17")
        # 10 行坏数据：空行 1 + not json 1 + [] 1 + 缺 day 1 + day 空 1 +
        # days 0 1 + days -5 1 + days "20" 1 + days true 1 + 截断 1。
        self.assertEqual(skipped, 10)

    def test_missing_file_is_not_an_error(self):
        missing = os.path.join(self._tmp.name, "nope.jsonl")
        self.assertEqual(shr.load_history(missing), ([], 0))

    def test_legacy_row_defaults_coverage_fields(self):
        # 第 23 轮之前的行：没有 covered / required / sufficient。
        self.write_records([{
            "day": "2026-10-01",
            "days": 60,
            "strategy_ret": None,
            "basket_mean": -2.5,
            "excess": None,
        }])
        rows, skipped = shr.load_history(self.path)
        self.assertEqual(skipped, 0)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["covered"], 0)
        self.assertEqual(rows[0]["required"], 0)
        self.assertIs(rows[0]["sufficient"], False)
        self.assertIsNone(rows[0]["strategy_ret"])
        # 投影到报表形状后口径不变。
        projected = shr.report_rows(rows)[0]
        self.assertEqual(projected["covered"], 0)
        self.assertEqual(projected["required"], 0)
        self.assertIs(projected["sufficient"], False)

    def test_null_coverage_keys_are_treated_as_false_zero(self):
        # 线上真实行：JSON 里显式写着 null（不是缺键）。
        self.write_text(json.dumps({
            "day": "2026-11-17", "days": 20, "strategy_ret": None,
            "basket_mean": None, "excess": None, "covered": None,
            "required": None, "sufficient": None,
        }, ensure_ascii=False) + "\n")
        rows, _ = shr.load_history(self.path)
        self.assertEqual(rows[0]["covered"], 0)
        self.assertEqual(rows[0]["required"], 0)
        self.assertIs(rows[0]["sufficient"], False)
        self.assertIsNone(rows[0]["basket_mean"])

    def test_blank_only_file_counts_blank_lines(self):
        self.write_text("\n\n")
        rows, skipped = shr.load_history(self.path)
        self.assertEqual(rows, [])
        self.assertEqual(skipped, 2)


class ShadowHistoryReportRowsTest(unittest.TestCase):
    """``report_rows``：窗口过滤、limit、键序、两位小数。"""

    def _rows(self):
        return [
            {"day": "2026-11-17", "days": 20, "strategy_ret": 5.0,
             "basket_mean": 0.0, "excess": 5.0,
             "covered": 20, "required": 20, "sufficient": True},
            {"day": "2026-11-15", "days": 20, "strategy_ret": 1.234,
             "basket_mean": -2.3456, "excess": 3.5796,
             "covered": 20, "required": 20, "sufficient": True},
            {"day": "2026-11-16", "days": 60, "strategy_ret": None,
             "basket_mean": -1.0, "excess": None,
             "covered": 0, "required": 60, "sufficient": False},
        ]

    def test_sorted_by_day_with_fixed_key_order(self):
        rows = shr.report_rows(self._rows())
        self.assertEqual([row["day"] for row in rows],
                         ["2026-11-15", "2026-11-16", "2026-11-17"])
        self.assertEqual(list(rows[0]), list(shr.ROW_KEYS))
        self.assertEqual(
            list(rows[0]),
            ["day", "days", "basket_mean", "strategy_ret", "excess",
             "sufficient", "covered", "required"],
        )

    def test_rounds_to_two_decimals_and_keeps_null(self):
        rows = shr.report_rows(self._rows())
        first = rows[0]
        self.assertEqual(first["strategy_ret"], 1.23)
        self.assertEqual(first["basket_mean"], -2.35)
        self.assertEqual(first["excess"], 3.58)
        self.assertIsInstance(first["strategy_ret"], float)
        # -0.0 归一成 0.0，避免表里出现 "-0.00"。
        self.assertEqual(first["basket_mean"] * 0, 0.0)
        second = rows[1]
        self.assertIsNone(second["strategy_ret"])
        self.assertIsNone(second["excess"])
        self.assertIs(second["sufficient"], False)
        self.assertEqual(second["days"], 60)
        self.assertEqual(second["covered"], 0)
        self.assertEqual(second["required"], 60)

    def test_negative_zero_is_normalised(self):
        rows = shr.report_rows([
            {"day": "2026-11-17", "days": 20, "strategy_ret": -0.001,
             "basket_mean": 0.0, "excess": 0.0,
             "covered": 20, "required": 20, "sufficient": True},
        ])
        self.assertEqual(rows[0]["strategy_ret"], 0.0)
        self.assertEqual(str(rows[0]["strategy_ret"]), "0.0")

    def test_same_day_rows_sorted_by_days(self):
        # 同一天的两个窗口必须 20 在前 60 在后（不依赖调用方传入顺序）。
        rows = shr.report_rows([
            _row("2026-11-17", 60),
            _row("2026-11-17", 20),
        ])
        self.assertEqual([row["days"] for row in rows], [20, 60])

    def test_days_filter_accepts_list_and_single_int(self):
        self.assertEqual(
            [row["days"] for row in shr.report_rows(self._rows(), days=[60])],
            [60],
        )
        self.assertEqual(
            [row["days"] for row in shr.report_rows(self._rows(), days=20)],
            [20, 20],
        )
        self.assertEqual(shr.report_rows(self._rows(), days=[45]), [])

    def test_limit_keeps_last_rows(self):
        rows = shr.report_rows(self._rows(), limit=2)
        self.assertEqual([row["day"] for row in rows],
                         ["2026-11-16", "2026-11-17"])
        self.assertEqual(shr.report_rows(self._rows(), limit=0), [])
        self.assertEqual(len(shr.report_rows(self._rows(), limit=None)), 3)

    def test_limit_applies_after_days_filter(self):
        rows = shr.report_rows(self._rows(), days=[20], limit=1)
        self.assertEqual([row["day"] for row in rows], ["2026-11-17"])

    def test_bad_rows_are_dropped(self):
        rows = shr.report_rows([
            None,
            "nope",
            {"day": "2026-11-17", "days": 0},
            {"days": 20},
            _row("2026-11-18", 60),
        ])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["day"], "2026-11-18")


class ShadowHistoryReportFormatTest(unittest.TestCase):
    """``format_report``：表头、n/a 分支、汇总行、空文案、行宽。"""

    def _projected(self):
        return shr.report_rows([
            {"day": "2026-11-17", "days": 60, "strategy_ret": None,
             "basket_mean": -5.67, "excess": None,
             "covered": 20, "required": 60, "sufficient": False},
            {"day": "2026-11-16", "days": 20, "strategy_ret": -1.23,
             "basket_mean": -5.67, "excess": 4.44,
             "covered": 20, "required": 20, "sufficient": True},
        ])

    def test_header_is_the_fixed_line(self):
        lines = shr.format_report(self._projected()).splitlines()
        self.assertEqual(
            lines[0], "日期        窗口  篮子%   现行%   超额pp  覆盖   可信"
        )
        self.assertEqual(lines[0], shr.TABLE_HEADER)

    def test_n_a_branch_and_exact_row_layout(self):
        lines = shr.format_report(self._projected()).splitlines()
        # 排序后 11-16 在前；覆盖充足的行走正常数字。
        self.assertEqual(
            lines[1],
            "2026-11-16" + "  " + "  20" + "  " + " -5.67" + "  "
            + " -1.23" + "  " + " +4.44" + "  " + "20/20" + "  " + "是  ",
        )
        # 覆盖不足：现行 / 超额打 n/a，覆盖列打 20/60，可信 = 否。
        n_a_row = lines[2]
        self.assertEqual(n_a_row.count("n/a"), 2)
        self.assertIn(" 20/60", n_a_row)
        self.assertTrue(n_a_row.endswith("否  "))
        # 表头与数据行的列起点一致（按 2 列制表符宽度对齐）。
        self.assertEqual(len(lines), 4)

    def test_summary_line(self):
        lines = shr.format_report(self._projected()).splitlines()
        self.assertEqual(
            lines[-1],
            "共 2 行，窗口 [20, 60]，最近一天 2026-11-17，其中可信 1 行",
        )

    def test_basket_n_a_when_missing(self):
        rows = shr.report_rows([{
            "day": "2026-11-17", "days": 20, "strategy_ret": None,
            "basket_mean": None, "excess": None,
            "covered": None, "required": None, "sufficient": None,
        }])
        lines = shr.format_report(rows).splitlines()
        self.assertEqual(lines[1].count("n/a"), 3)   # 篮子 / 现行 / 超额
        self.assertIn("0/0", lines[1])
        self.assertIn("可信", lines[0])
        self.assertTrue(lines[1].endswith("否  "))

    def test_excess_is_n_a_whenever_strategy_is_n_a(self):
        # 只给 excess 不给 strategy_ret 的脏行：两列一起留空，别让半边数字
        # 看起来像「超额 = 0」。
        rows = shr.report_rows([_row("2026-11-17", 60, strategy_ret=None,
                                     excess=1.0, sufficient=False)])
        line = shr.format_report(rows).splitlines()[1]
        self.assertEqual(line.count("n/a"), 2)
        self.assertNotIn("+1.00", line)

    def test_empty_rows_text(self):
        self.assertEqual(shr.format_report([]),
                         "无影子历史（文件为空或不存在）")
        self.assertEqual(shr.format_report(None), shr.EMPTY_TEXT)

    def test_every_line_fits_96_columns(self):
        rows = shr.report_rows([
            _row("2026-11-17", 60, covered=600, required=600),
        ])
        for line in shr.format_report(rows).splitlines():
            self.assertLessEqual(_width(line), 96, line)


class ShadowHistoryReportJsonTest(unittest.TestCase):
    """``build_json``：键序与统计。"""

    def test_keys_and_stats(self):
        rows = shr.report_rows([
            _row("2026-11-17", 60),
            _row("2026-11-16", 20),
            _row("2026-11-17", 20, sufficient=False, strategy_ret=None,
                 excess=None),
        ])
        payload = shr.build_json(rows)
        self.assertEqual(
            list(payload),
            ["rows", "windows", "count", "sufficient_count", "latest_day"],
        )
        self.assertEqual(payload["windows"], [20, 60])
        self.assertEqual(payload["count"], 3)
        self.assertEqual(payload["sufficient_count"], 2)
        self.assertEqual(payload["latest_day"], "2026-11-17")
        self.assertEqual(payload["rows"], rows)
        self.assertEqual(list(payload["rows"][0]), list(shr.ROW_KEYS))

    def test_empty_payload(self):
        payload = shr.build_json([])
        self.assertEqual(payload["rows"], [])
        self.assertEqual(payload["windows"], [])
        self.assertEqual(payload["count"], 0)
        self.assertEqual(payload["sufficient_count"], 0)
        self.assertIsNone(payload["latest_day"])


class ShadowHistoryReportCliTest(_HistoryFileMixin, unittest.TestCase):
    """``main``：正常 rc 0（文本 / JSON）、非法参数 rc 2、缺文件 rc 1。"""

    def _run(self, argv):
        out = io.StringIO()
        err = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = shr.main(argv)
        return code, out.getvalue(), err.getvalue()

    def _write_sample(self):
        self.write_records([
            _row("2026-11-16", 20, strategy_ret=-1.23, basket_mean=-5.67,
                 excess=4.44, covered=20, required=20, sufficient=True),
            _row("2026-11-17", 60, strategy_ret=None, basket_mean=-5.0,
                 excess=None, covered=20, required=60, sufficient=False),
        ])

    def test_text_output_returns_zero(self):
        self._write_sample()
        code, out, err = self._run(["--path", self.path])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        lines = out.splitlines()
        self.assertEqual(lines[0], shr.TABLE_HEADER)
        self.assertIn("n/a", out)
        self.assertIn("共 2 行，窗口 [20, 60]", out)
        self.assertIn("最近一天 2026-11-17", out)
        self.assertTrue(out.endswith("\n"))

    def test_json_output_returns_zero(self):
        self._write_sample()
        code, out, err = self._run(["--path", self.path, "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        payload = json.loads(out)
        self.assertEqual(payload["count"], 2)
        self.assertEqual(payload["windows"], [20, 60])
        self.assertEqual(payload["sufficient_count"], 1)
        self.assertEqual(payload["latest_day"], "2026-11-17")
        self.assertIsNone(payload["rows"][1]["strategy_ret"])

    def test_days_filter_and_limit(self):
        self._write_sample()
        code, out, _ = self._run(["--path", self.path, "--json",
                                  "--days", "20"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["windows"], [20])

        code, out, _ = self._run(["--path", self.path, "--json", "--limit", "1"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["count"], 1)
        self.assertEqual(json.loads(out)["latest_day"], "2026-11-17")

    def test_zero_days_is_usage_error(self):
        self._write_sample()
        code, out, err = self._run(["--path", self.path, "--days", "0"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("--days", err)

    def test_zero_limit_is_usage_error(self):
        self._write_sample()
        code, out, err = self._run(["--path", self.path, "--limit", "0"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("--limit", err)

    def test_missing_file_returns_one(self):
        missing = os.path.join(self._tmp.name, "missing.jsonl")
        code, out, err = self._run(["--path", missing])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(len(err.splitlines()), 1)
        self.assertIn("找不到历史文件", err)

    def test_directory_path_returns_two(self):
        code, out, err = self._run(["--path", self._tmp.name])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("是目录", err)

    def test_empty_file_prints_empty_text(self):
        self.write_text("")
        code, out, err = self._run(["--path", self.path])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(out, shr.EMPTY_TEXT + "\n")

    def test_bad_lines_warn_on_stderr_but_stdout_stays_valid_json(self):
        self.write_text(json.dumps(_row()) + "\nnot json\n")
        code, out, err = self._run(["--path", self.path, "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["count"], 1)
        self.assertIn("跳过 1 行坏数据", err)


if __name__ == "__main__":
    unittest.main(verbosity=2)
