"""`backend/scripts/regime_gap_report.py` 的回归测试。

这些用例刻意**不依赖** ``backend.engine.regime_gap_history`` 是否已经落地：
每个读文件的用例都用 ``patch.object(report, "gh", None)`` 或显式的假模块把
两条路径钉死。另有一条 ``test_fallback_matches_real_dependency`` 在真模块
在场时对比两边结果，防止「模块在 / 模块缺席」报出两套数字。

所有落盘都在 ``tempfile.TemporaryDirectory()`` 里；``main([])`` 那条还会
``contextlib.chdir`` 进临时目录，确保默认的 ``data/regime_gap_history.jsonl``
不会在仓库里被创建或改写。
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from backend.engine import regime_gap_history as gh
from backend.scripts import regime_gap_report as report


def _row(day, *, regime="防御", allow_buy=False, blocked=True,
         line="离买入还差：均线 +1.87%、回撤 +5.86pp",
         ma=1.87, dd=5.86, breadth=3.2):
    """造一条 14 键齐全的留痕；测试里只覆盖关心的字段。"""
    return {
        "day": day,
        "regime_date": day,
        "regime": regime,
        "allow_buy": allow_buy,
        "blocked": blocked,
        "degraded": False,
        "source": "unit-test",
        "ma_gap_pct": ma,
        "dd_gap_pp": dd,
        "breadth_gap_pp": breadth,
        "ma_ok": not blocked,
        "dd_ok": not blocked,
        "breadth_ok": not blocked,
        "line": line,
    }


def _write_text(path, text):
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _write_rows(path, rows):
    _write_text(path, "".join(
        json.dumps(row, ensure_ascii=False) + "\n" for row in rows))


def _write_bytes(path, payload):
    with open(path, "wb") as handle:
        handle.write(payload)


_ABSENT = object()


def _run(argv, *, gh_marker=_ABSENT):
    """跑 main()，同时抓住 stdout/stderr；默认把依赖钉成 None。"""
    out, err = io.StringIO(), io.StringIO()
    with patch.object(sys, "stdout", out), patch.object(sys, "stderr", err):
        marker = None if gh_marker is _ABSENT else gh_marker
        with patch.object(report, "gh", marker):
            code = report.main(argv)
    return code, out.getvalue(), err.getvalue()


class _ReportFixture:
    """每个用例一个临时目录 + 一个默认留痕路径。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmpdir = self._tmp.name
        self.path = os.path.join(self.tmpdir, "history.jsonl")


# ── 读取 ──────────────────────────────────────────────────────────────────

class RegimeGapReportLoadTest(_ReportFixture, unittest.TestCase):
    def test_rows_sorted_by_day(self):
        _write_rows(self.path, [
            _row("2026-11-23"), _row("2026-11-21"), _row("2026-11-22"),
        ])
        with patch.object(report, "gh", None):
            rows, skipped = report.load_history(self.path)
        self.assertEqual(skipped, 0)
        self.assertEqual([row["day"] for row in rows],
                         ["2026-11-21", "2026-11-22", "2026-11-23"])

    def test_same_day_keeps_last_row(self):
        _write_rows(self.path, [
            _row("2026-11-20", regime="防御", blocked=True),
            _row("2026-11-21", regime="进攻", allow_buy=True, blocked=False),
            _row("2026-11-20", regime="中性", blocked=True),
        ])
        with patch.object(report, "gh", None):
            rows, _ = report.load_history(self.path)
        self.assertEqual([row["day"] for row in rows],
                         ["2026-11-20", "2026-11-21"])
        self.assertEqual(rows[0]["regime"], "中性")

    def test_bad_lines_are_counted_and_blank_lines_ignored(self):
        lines = [
            json.dumps(_row("2026-11-20"), ensure_ascii=False),
            "",
            "   ",
            "{not json",
            "[1, 2]",
            json.dumps({"day": "2026-13-01"}, ensure_ascii=False),
            json.dumps(_row("2026-11-22"), ensure_ascii=False),
        ]
        _write_text(self.path, "\n".join(lines) + "\n")
        with patch.object(report, "gh", None):
            rows, skipped = report.load_history(self.path)
        self.assertEqual([row["day"] for row in rows],
                         ["2026-11-20", "2026-11-22"])
        self.assertEqual(skipped, 3)

    def test_bad_day_variants_are_skipped(self):
        _write_text(self.path, "\n".join([
            json.dumps({"day": "2026-1-01"}),
            json.dumps({"day": "20261120"}),
            json.dumps({"day": "2026-02-30"}),
            json.dumps({"day": None}),
            json.dumps(_row("2026-11-24"), ensure_ascii=False),
        ]) + "\n")
        with patch.object(report, "gh", None):
            rows, skipped = report.load_history(self.path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["day"], "2026-11-24")
        self.assertEqual(skipped, 4)

    def test_rows_are_normalised_to_record_keys(self):
        _write_text(self.path, json.dumps({
            "day": "2026-11-20",
            "regime": "防御",
            "extra": "必须丢掉",
            "line": None,
        }, ensure_ascii=False) + "\n")
        with patch.object(report, "gh", None):
            rows, _ = report.load_history(self.path)
        self.assertEqual(tuple(rows[0]), report.RECORD_KEYS)
        self.assertNotIn("extra", rows[0])
        self.assertEqual(rows[0]["line"], "")
        self.assertIsNone(rows[0]["ma_gap_pct"])

    def test_missing_file_returns_empty(self):
        with patch.object(report, "gh", None):
            self.assertEqual(report.load_history(self.path), ([], 0))

    def test_bom_prefix_makes_first_line_bad(self):
        first = json.dumps(_row("2026-11-20"), ensure_ascii=False).encode("utf-8")
        second = json.dumps(_row("2026-11-24"), ensure_ascii=False).encode("utf-8")
        _write_bytes(self.path, b"\xef\xbb\xbf" + first + b"\n" + second + b"\n")
        with patch.object(report, "gh", None):
            rows, skipped = report.load_history(self.path)
        self.assertEqual(skipped, 1)
        self.assertEqual([row["day"] for row in rows], ["2026-11-24"])

    def test_invalid_utf8_line_does_not_crash(self):
        good = json.dumps(_row("2026-11-24"), ensure_ascii=False).encode("utf-8")
        _write_bytes(self.path, b"\xff\xfe not json\n" + good + b"\n")
        with patch.object(report, "gh", None):
            rows, skipped = report.load_history(self.path)
        self.assertEqual(skipped, 1)
        self.assertEqual(len(rows), 1)

    def test_uses_dependency_loader(self):
        calls = []

        def loader(path):
            calls.append(path)
            return list([_row("2026-11-20")]), 4

        _write_rows(self.path, [_row("2026-11-24")])
        with patch.object(report, "gh", SimpleNamespace(load_history=loader)):
            rows, skipped = report.load_history(self.path)
        self.assertEqual(calls, [self.path])
        self.assertEqual(skipped, 4)
        self.assertEqual(rows[0]["day"], "2026-11-20")

    def test_falls_back_without_loader(self):
        _write_rows(self.path, [_row("2026-11-20")])
        with patch.object(report, "gh", SimpleNamespace()):
            rows, skipped = report.load_history(self.path)
        self.assertEqual((len(rows), skipped), (1, 0))

    def test_falls_back_when_loader_raises(self):
        def loader(path):
            raise RuntimeError("依赖半成品")

        _write_rows(self.path, [_row("2026-11-20")])
        with patch.object(report, "gh", SimpleNamespace(load_history=loader)):
            rows, skipped = report.load_history(self.path)
        self.assertEqual((len(rows), skipped), (1, 0))

    def test_falls_back_on_bad_return_shape(self):
        for result in (None, "oops", ([], True), (("x",), 0)):
            with self.subTest(result=result):
                _write_rows(self.path, [_row("2026-11-20")])
                with patch.object(report, "gh", SimpleNamespace(
                        load_history=lambda path, result=result: result)):
                    rows, skipped = report.load_history(self.path)
                self.assertEqual((len(rows), skipped), (1, 0))

    @unittest.skipUnless(callable(getattr(report.gh, "load_history", None)),
                         "regime_gap_history 尚未落地")
    def test_fallback_matches_real_dependency(self):
        _write_text(self.path, "\n".join([
            json.dumps(_row("2026-11-22"), ensure_ascii=False),
            "",
            json.dumps(_row("2026-11-20"), ensure_ascii=False),
            json.dumps(_row("2026-11-22", regime="中性"), ensure_ascii=False),
            "{broken",
            json.dumps(_row("2026-11-21"), ensure_ascii=False),
        ]) + "\n")
        with patch.object(report, "gh", None):
            fallback = report.load_history(self.path)
        real = report.load_history(self.path)
        self.assertEqual(fallback, real)

    def test_load_history_does_not_pass_limit(self):
        calls = []

        def loader(path, **kwargs):
            calls.append((path, kwargs))
            return [], 0

        with patch.object(report, "gh", SimpleNamespace(load_history=loader)):
            report.load_history(self.path)
        self.assertEqual(calls, [(self.path, {})])


# ── 文本表 ────────────────────────────────────────────────────────────────

class RegimeGapReportRenderTest(_ReportFixture, unittest.TestCase):
    def test_header_and_columns(self):
        _write_rows(self.path, [
            _row("2026-11-20"),
            _row("2026-11-24", regime="进攻", allow_buy=True,
                 blocked=False, line=""),
        ])
        with patch.object(report, "gh", None):
            rows, skipped = report.load_history(self.path)
        text = report.format_text(self.path, rows, skipped)
        lines = text.splitlines()
        self.assertEqual(lines[0],
                         f"regime gap 留痕 {self.path}（2 行，跳过 0 行）")
        self.assertEqual(lines[1].split(),
                         ["日期", "档位", "均线", "回撤", "宽度", "结论"])
        self.assertEqual(len(lines), 6)

    def test_signed_number_cells(self):
        self.assertEqual(report._signed(1.87, "%"), "+1.87%")
        self.assertEqual(report._signed(5.86, "pp"), "+5.86pp")
        self.assertEqual(report._signed(-2.5, "%"), "-2.50%")
        self.assertEqual(report._signed(None, "%"), "-")
        self.assertEqual(report._signed("bad", "pp"), "-")

    def test_zero_keeps_positive_sign(self):
        self.assertEqual(report._signed(0, "pp"), "+0.00pp")
        self.assertEqual(report._signed(-0.0, "pp"), "+0.00pp")

    def test_missing_values_render_dash(self):
        cells = report._row_cells({
            "day": "2026-11-20", "regime": None,
            "ma_gap_pct": None, "dd_gap_pp": None,
            "breadth_gap_pp": None, "line": "",
        })
        self.assertEqual(cells,
                         ("2026-11-20", "-", "-", "-", "-", "可以买"))

    def test_conclusion_falls_back_to_buyable(self):
        self.assertEqual(report._conclusion_text({"line": ""}), "可以买")
        self.assertEqual(report._conclusion_text({"line": None}), "可以买")
        self.assertEqual(report._conclusion_text({"line": "差 1 个点"}), "差 1 个点")

    def test_long_values_are_truncated(self):
        _write_rows(self.path, [
            _row("2026-11-20", regime="防御" * 20, line="均线" * 60),
        ])
        with patch.object(report, "gh", None):
            rows, skipped = report.load_history(self.path)
        text = report.format_text(self.path, rows, skipped)
        self.assertIn("…", text)
        for line in text.splitlines():
            self.assertLessEqual(report._disp_width(line), 100, line)

    def test_every_line_within_100_columns(self):
        rows = [
            _row("2026-11-20", regime="防御" * 30, line="回撤" * 80),
            _row("2026-11-21", regime="进攻", allow_buy=True,
                 blocked=False, line=""),
        ]
        text = report.format_text(self.path, rows, 0)
        self.assertLessEqual(
            max(report._disp_width(line) for line in text.splitlines()), 100)

    def test_multiline_conclusion_is_flattened(self):
        rows = [_row("2026-11-20", line="第一行\n第二行")]
        text = report.format_text(self.path, rows, 0)
        self.assertEqual(len(text.splitlines()), 6)
        self.assertIn("第一行 第二行", text)

    def test_empty_history_text(self):
        self.assertEqual(report.format_text(self.path, [], 0), "暂无留痕")

    def test_single_row_has_sample_hint(self):
        rows = [_row("2026-11-20")]
        text = report.format_text(self.path, rows, 0)
        lines = text.splitlines()
        self.assertEqual(lines[-1], "样本不足（1 行）")
        self.assertEqual(lines[-2], "最近转档：无")

    def test_title_reports_display_rows_and_skipped(self):
        rows = [_row("2026-11-20"), _row("2026-11-24")]
        text = report.format_text(self.path, rows, 7)
        self.assertEqual(
            text.splitlines()[0],
            f"regime gap 留痕 {self.path}（2 行，跳过 7 行）")

    def test_invalid_day_in_record_renders_dash(self):
        cells = report._row_cells({"day": "2026-1-01", "regime": "防御"})
        self.assertEqual(cells[0], "-")


# ── 统计 / 转档 / 趋势 ────────────────────────────────────────────────────

class RegimeGapReportSummaryTest(unittest.TestCase):
    def test_counts_only_known_states(self):
        rows = [
            _row("2026-11-20", blocked=True),
            _row("2026-11-21", regime="进攻", allow_buy=True,
                 blocked=False, line=""),
            _row("2026-11-22", regime=None, allow_buy=None,
                 blocked=None, line=None),
        ]
        self.assertEqual(report._summary_counts(rows), (1, 1))

    def test_transition_detected(self):
        rows = [
            _row("2026-11-20", blocked=True),
            _row("2026-11-24", regime="进攻", allow_buy=True,
                 blocked=False, line=""),
        ]
        self.assertEqual(report._last_transition(rows), {
            "from_day": "2026-11-20",
            "to_day": "2026-11-24",
            "from_regime": "防御",
            "to_regime": "可以买",
            "gap_rows": 1,
        })
        self.assertEqual(
            report._transition_text(report._last_transition(rows)),
            "最近转档：2026-11-20 防御 → 2026-11-24 可以买（间隔 1 行）")

    def test_no_transition_when_reversed(self):
        rows = [
            _row("2026-11-20", regime="进攻", allow_buy=True,
                 blocked=False, line=""),
            _row("2026-11-24", blocked=True),
        ]
        self.assertIsNone(report._last_transition(rows))
        self.assertEqual(report._transition_text(None), "最近转档：无")

    def test_transition_reports_start_of_defense_run(self):
        rows = [
            _row("2026-11-20", blocked=True),
            _row("2026-11-21", blocked=True),
            _row("2026-11-22", blocked=True),
            _row("2026-11-23", blocked=True),
            _row("2026-11-24", regime="进攻", allow_buy=True,
                 blocked=False, line=""),
        ]
        transition = report._last_transition(rows)
        self.assertEqual((transition["from_day"], transition["to_day"],
                          transition["gap_rows"]),
                         ("2026-11-20", "2026-11-24", 4))
        self.assertEqual(
            report._transition_text(transition),
            "最近转档：2026-11-20 防御 → 2026-11-24 可以买（间隔 4 行）")

    def test_multiple_transitions_takes_latest(self):
        rows = [
            _row("2026-11-20", blocked=True),
            _row("2026-11-21", regime="进攻", allow_buy=True,
                 blocked=False, line=""),
            _row("2026-11-22", blocked=True),
            _row("2026-11-23", regime="进攻", allow_buy=True,
                 blocked=False, line=""),
        ]
        transition = report._last_transition(rows)
        self.assertEqual((transition["from_day"], transition["to_day"],
                          transition["gap_rows"]),
                         ("2026-11-22", "2026-11-23", 1))

    def test_transition_skips_unknown_rows_but_keeps_row_gap(self):
        rows = [
            _row("2026-11-20", blocked=True),
            _row("2026-11-21", regime=None, allow_buy=None,
                 blocked=None, line=None),
            _row("2026-11-24", regime="进攻", allow_buy=True,
                 blocked=False, line=""),
        ]
        transition = report._last_transition(rows)
        self.assertEqual((transition["from_day"], transition["to_day"],
                          transition["gap_rows"]),
                         ("2026-11-20", "2026-11-24", 2))

    def test_trend_narrows(self):
        rows = [
            _row("2026-11-20", dd=5.86, ma=1.87, breadth=3.2),
            _row("2026-11-24", dd=3.20, ma=1.20, breadth=2.0),
        ]
        self.assertEqual(report._trend(rows),
                         "近 2 行：回撤缺口 5.86 → 3.20（收窄 2.66pp）")

    def test_trend_widens(self):
        rows = [
            _row("2026-11-20", dd=3.20),
            _row("2026-11-24", dd=5.86),
        ]
        self.assertEqual(report._trend(rows),
                         "近 2 行：回撤缺口 3.20 → 5.86（走阔 2.66pp）")

    def test_trend_flat(self):
        rows = [
            _row("2026-11-20", dd=3.20),
            _row("2026-11-24", dd=3.20),
        ]
        self.assertEqual(report._trend(rows), "近 2 行：回撤缺口 3.20 → 3.20（持平）")

    def test_trend_prefers_drawdown_then_ma(self):
        rows = [
            _row("2026-11-20", dd=None, ma=2.0),
            _row("2026-11-24", dd=None, ma=1.0),
        ]
        self.assertEqual(report._trend(rows),
                         "近 2 行：均线缺口 2.00 → 1.00（收窄 1.00%）")

    def test_trend_uses_last_three_rows(self):
        rows = [
            _row("2026-11-20", dd=10.0),
            _row("2026-11-21", dd=8.0),
            _row("2026-11-22", dd=6.0),
            _row("2026-11-23", dd=4.0),
        ]
        self.assertEqual(
            report._trend(rows),
            "近 3 行：回撤缺口 8.00 → 6.00 → 4.00（收窄 4.00pp）")

    def test_trend_sample_insufficient(self):
        self.assertEqual(report._trend([_row("2026-11-20")]),
                         "样本不足（1 行）")
        self.assertEqual(report._trend([]), "暂无留痕")
        no_numbers = [
            _row("2026-11-20", ma=None, dd=None, breadth=None),
            _row("2026-11-24", ma=None, dd=None, breadth=None),
        ]
        self.assertEqual(report._trend(no_numbers), "样本不足（2 行）")


# ── JSON ─────────────────────────────────────────────────────────────────

class RegimeGapReportJsonTest(_ReportFixture, unittest.TestCase):
    def test_json_shape_and_types(self):
        _write_rows(self.path, [
            _row("2026-11-20"),
            _row("2026-11-24", regime="进攻", allow_buy=True,
                 blocked=False, line=""),
        ])
        code, out, err = _run(["--path", self.path, "--json"])
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out)
        self.assertEqual(set(payload), {"path", "rows", "skipped", "summary"})
        self.assertEqual(payload["path"], self.path)
        self.assertIsInstance(payload["skipped"], int)
        self.assertIsInstance(payload["rows"], list)
        self.assertTrue(all(isinstance(row, dict) for row in payload["rows"]))
        self.assertEqual(set(payload["summary"]),
                         {"defense_rows", "buyable_rows",
                          "last_transition", "trend"})
        self.assertIsInstance(payload["summary"]["defense_rows"], int)
        self.assertIsInstance(payload["summary"]["buyable_rows"], int)
        self.assertIsInstance(payload["summary"]["last_transition"], dict)
        self.assertIsInstance(payload["summary"]["trend"], str)
        self.assertIn("防御", out)

    def test_json_rows_are_full_records(self):
        _write_text(self.path, json.dumps({
            "day": "2026-11-20", "regime": "防御", "extra": "x",
        }, ensure_ascii=False) + "\n")
        code, out, _ = _run(["--path", self.path, "--json"])
        self.assertEqual(code, 0)
        row = json.loads(out)["rows"][0]
        self.assertEqual(list(row), list(report.RECORD_KEYS))
        self.assertNotIn("extra", row)

    def test_json_missing_file_payload(self):
        code, out, err = _run(["--path", self.path, "--json"])
        self.assertEqual((code, err), (1, ""))
        self.assertEqual(json.loads(out), {
            "path": self.path,
            "rows": [],
            "skipped": 0,
            "error": "missing",
        })

    def test_json_empty_file_payload(self):
        _write_text(self.path, "")
        code, out, _ = _run(["--path", self.path, "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["rows"], [])
        self.assertEqual(payload["skipped"], 0)
        self.assertEqual(payload["summary"], {
            "defense_rows": 0,
            "buyable_rows": 0,
            "last_transition": None,
            "trend": "暂无留痕",
        })

    def test_json_days_filter_only_counts_selected(self):
        _write_text(self.path, "\n".join([
            json.dumps(_row("2026-11-20", blocked=True), ensure_ascii=False),
            json.dumps(_row("2026-11-21", regime="进攻", allow_buy=True,
                            blocked=False, line=""), ensure_ascii=False),
            json.dumps(_row("2026-11-22", blocked=True), ensure_ascii=False),
            "{broken",
        ]) + "\n")
        code, out, _ = _run(["--path", self.path, "--days", "2", "--json"])
        payload = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(payload["skipped"], 1)
        self.assertEqual([row["day"] for row in payload["rows"]],
                         ["2026-11-21", "2026-11-22"])
        self.assertEqual(payload["summary"]["defense_rows"], 1)
        self.assertEqual(payload["summary"]["buyable_rows"], 1)
        self.assertIsNone(payload["summary"]["last_transition"])


# ── CLI ──────────────────────────────────────────────────────────────────

class RegimeGapReportCliTest(_ReportFixture, unittest.TestCase):
    def test_days_zero_rc2(self):
        code, out, err = _run(["--days", "0"])
        self.assertEqual((code, out), (2, ""))
        self.assertIn("--days 必须是正整数", err)

    def test_days_negative_rc2(self):
        code, _, err = _run(["--days", "-3"])
        self.assertEqual(code, 2)
        self.assertIn("--days 必须是正整数", err)

    def test_days_not_integer_rc2(self):
        code, out, err = _run(["--days", "2.5"])
        self.assertEqual((code, out), (2, ""))
        self.assertIn("usage:", err)

    def test_unknown_argument_rc2(self):
        code, _, err = _run(["--nope"])
        self.assertEqual(code, 2)
        self.assertIn("usage:", err)

    def test_missing_file_text_rc1(self):
        code, out, err = _run(["--path", self.path])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(err, f"没有留痕文件：{self.path}\n")

    def test_empty_file_rc0(self):
        _write_text(self.path, "")
        code, out, err = _run(["--path", self.path])
        self.assertEqual((code, out, err), (0, "暂无留痕\n", ""))

    def test_days_with_empty_file_rc0(self):
        _write_text(self.path, "")
        code, out, _ = _run(["--path", self.path, "--days", "5"])
        self.assertEqual((code, out), (0, "暂无留痕\n"))

    def test_days_larger_than_rows_keeps_all(self):
        _write_rows(self.path, [
            _row("2026-11-20"),
            _row("2026-11-21"),
            _row("2026-11-22"),
        ])
        code, out, _ = _run(["--path", self.path, "--days", "99"])
        self.assertEqual(code, 0)
        self.assertIn("（3 行，跳过 0 行）", out)
        self.assertEqual(out.count("2026-11-2"), 3)

    def test_days_filter_title_uses_full_skipped_count(self):
        _write_text(self.path, "\n".join([
            json.dumps(_row("2026-11-20"), ensure_ascii=False),
            json.dumps(_row("2026-11-21"), ensure_ascii=False),
            json.dumps(_row("2026-11-22"), ensure_ascii=False),
            "{broken",
        ]) + "\n")
        code, out, _ = _run(["--path", self.path, "--days", "2"])
        self.assertEqual(code, 0)
        self.assertIn("（2 行，跳过 1 行）", out)
        self.assertNotIn("2026-11-20", out)
        self.assertIn("2026-11-21", out)
        self.assertIn("2026-11-22", out)

    def test_default_path_runs_in_temp_cwd_without_pollution(self):
        with contextlib.chdir(self.tmpdir):
            code, out, err = _run([])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(
            err, "没有留痕文件：data/regime_gap_history.jsonl\n")
        self.assertFalse(os.path.exists(os.path.join(self.tmpdir, "data")))

    def test_directory_path_rc2(self):
        code, out, err = _run(["--path", self.tmpdir])
        self.assertEqual((code, out), (2, ""))
        self.assertIn("--path 是目录", err)


# ── 依赖缺席 / 半成品 ────────────────────────────────────────────────────

class RegimeGapReportFallbackTest(_ReportFixture, unittest.TestCase):
    def test_gh_none_reads_file(self):
        _write_rows(self.path, [_row("2026-11-20")])
        with patch.object(report, "gh", None):
            rows, skipped = report.load_history(self.path)
        self.assertEqual((len(rows), skipped), (1, 0))

    def test_gh_without_loader_reads_file(self):
        _write_rows(self.path, [_row("2026-11-20")])
        with patch.object(report, "gh", SimpleNamespace()):
            rows, skipped = report.load_history(self.path)
        self.assertEqual((len(rows), skipped), (1, 0))

    def test_fallback_ignores_extra_keys(self):
        _write_text(self.path, json.dumps({
            "day": "2026-11-20", "extra": {"nested": True},
        }) + "\n")
        with patch.object(report, "gh", None):
            rows, _ = report.load_history(self.path)
        self.assertEqual(tuple(rows[0]), report.RECORD_KEYS)

    def test_dependency_boolean_skipped_is_rejected(self):
        _write_rows(self.path, [_row("2026-11-20")])

        def loader(path):
            return [], True

        with patch.object(report, "gh", SimpleNamespace(load_history=loader)):
            rows, skipped = report.load_history(self.path)
        self.assertEqual((len(rows), skipped), (1, 0))

    def test_loader_returning_string_falls_back(self):
        _write_rows(self.path, [_row("2026-11-20")])

        def loader(path):
            return "not-a-pair"

        with patch.object(report, "gh", SimpleNamespace(load_history=loader)):
            rows, skipped = report.load_history(self.path)
        self.assertEqual((len(rows), skipped), (1, 0))


# ── 渲染去重：报表只提供列宽/对齐策略 ────────────────────────────────────

class RegimeRenderReportLayoutTest(unittest.TestCase):
    """报表的表格与趋势句都编译自 engine 的共用实现，本文件只挑列宽/对齐。

    两处输出**故意不同**：留痕表自适应列宽、全左对齐、总宽 ≤100 且趋势句
    接在表格末尾；报表固定列宽、数字右对齐、文本模式不重复渲染趋势句。
    差别走 ``widths`` / ``aligns`` 参数，不是两份文案。
    """

    ROWS = [
        _row("2026-11-20"),
        _row("2026-11-21", dd=4.10, ma=0.95, line="离买入还差：均线 +0.95%"),
        _row("2026-11-24", regime="进攻", allow_buy=True, blocked=False,
             ma=None, dd=None, breadth=None, line=""),
    ]

    def test_table_bytes_unchanged(self):
        self.assertEqual(
            report.render_table(self.ROWS),
            "日期        档位        均线      回撤      宽度  结论\n"
            "2026-11-20  防御      +1.87%   +5.86pp   +3.20pp  离买入还差：均线 +1.87%、回撤 +5.86pp\n"
            "2026-11-21  防御      +0.95%   +4.10pp   +3.20pp  离买入还差：均线 +0.95%\n"
            "2026-11-24  进攻           -         -         -  可以买")

    def test_table_is_shared_renderer_with_fixed_policy(self):
        self.assertEqual(
            report.render_table(self.ROWS),
            gh.render_table(self.ROWS, widths=report.COLUMN_WIDTHS,
                            aligns=report._COLUMN_ALIGN))

    def test_helpers_are_aliases_not_second_copies(self):
        self.assertIs(report._signed, gh.signed_cell)
        self.assertIs(report._row_cells, gh.row_cells)
        self.assertIs(report._conclusion_text, gh.conclusion_cell)
        self.assertIs(report._disp_width, gh.display_width)
        self.assertIs(report._trend, gh.trend_sentence)

    def test_empty_history_contract(self):
        self.assertEqual(report.render_table([]), "")
        self.assertEqual(report.format_text("p", [], 0), "暂无留痕")

    def test_layout_difference_is_deliberate(self):
        report_lines = report.render_table(self.ROWS).splitlines()
        history_lines = gh.format_history(self.ROWS).splitlines()
        self.assertEqual(len(history_lines), len(report_lines) + 1,
                         "趋势句只接在留痕表末尾，报表文本模式不重复渲染")
        self.assertNotEqual(report_lines[0], history_lines[0],
                            "留痕表自适应列宽，报表固定列宽")

    def test_summary_trend_is_the_shared_sentence(self):
        self.assertEqual(report.build_summary(self.ROWS)["trend"],
                         gh.trend_sentence(self.ROWS))


if __name__ == "__main__":
    unittest.main(verbosity=2)
