"""配对台账（``data/deep_paired.jsonl``）在体检里的那一行：口径、键位、渲染。

三条新契约：

1. **读不到就是没有这一行**：文件缺席（``([], None)``）与读失败
   （``([], 错误文本)``）都不新增告警、不改 rc，也不把「攒了 0 对」渲染出来
   —— 空台账和「不知道」在报表上长得一样，都是不显示。
2. **统计只搬运、不重写**：一律复用 ``backend.engine.pair_compare.summarize``，
   本文件用一个 spy 钉住这件事（``summarize_pairs`` 必须真的调它）。
3. **位置是末尾**：``build_report(pairs=...)`` 的键排在所有既有键之后；
   ``format_report`` 的那一行排在所有既有行之后（当前最后一行动态行是
   「深析空转」，配对行在它后面）。

注意 ``pair_compare`` 的真实键名与任务描述不同：没有 ``comparable`` /
``agreement_hits``，对应的是 ``with_both`` / ``agree_action``；区间在
``agreement_ci["low"|"high"]`` 里。``wilson_interval(1, 2)`` 是
``(0.095, 0.905)``，两位小数后是 ``0.10–0.91`` —— 不是 ``0.05–0.95``。
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unicodedata
import unittest
from contextlib import redirect_stdout
from unittest import mock

from backend.engine import pair_compare
from backend.scripts import audit_production as m

DAY = "2026-11-18"
CONTRACT_KEYS = ["bars", "screening", "account", "regime", "budget", "warnings",
                 "no_trade_reason", "resume"]

#: 3 对 / 可比 2 / 一致 1 时的真实渲染（Wilson(1, 2) 两位小数）。
REAL_LINE = "配对：3/10 次（一致 1/2，95% 区间 0.10–0.91）"
#: 任务书给的字面量：只有区间被手写成 0.05/0.95 时才可能（Wilson 不会给出）。
SPEC_LINE = "配对：3/10 次（一致 1/2，95% 区间 0.05–0.95）"
NO_COMPARABLE_TEXT = "配对：3/10 次（暂无可比样本）"

PAIRS = {
    "n": 3,
    "comparable": 2,
    "agreement_hits": 1,
    "ci_low": 0.095,
    "ci_high": 0.905,
    "last_day": "2026-11-18",
}


def _row(day, code, *, deep="买入", fast="买入", agree=True, delta=0.1):
    """一条台账行：键位照 ``deep_paired.py`` 写盘的实际形状。"""
    return {
        "day": day,
        "code": code,
        "deep_action": deep,
        "fast_action": fast,
        "deep_confidence": None if deep is None else 0.7,
        "fast_confidence": None if fast is None else 0.6,
        "agree_action": agree,
        "agree_raw_action": agree,
        "delta_confidence": delta,
    }


def _three_pairs():
    """3 对、2 对可比、1 对一致；第三对缺 deep → 不可比。"""
    return [
        _row("2026-11-18", "600000", deep="买入", fast="买入", agree=True),
        _row("2026-11-17", "600001", deep="持有", fast="买入", agree=False),
        _row("2026-11-16", "600002", deep=None, fast="买入", agree=None),
    ]


def _write_ledger(directory, rows):
    path = os.path.join(directory, "deep_paired.jsonl")
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return path


def _report_kwargs(**overrides):
    kwargs = {
        "screening_docs": [],
        "bars_newest": "2026-11-18",
        "bars_codes": 5200,
        "account": {
            "total_investment": 10000.0,
            "available_cash": 1179.0,
            "total_current_value": 0.0,
        },
        "holdings": [],
        "regime": {
            "regime": "防御",
            "allow_buy": False,
            "close": 3900.0,
            "ma20": 3950.0,
            "ma60": 4000.0,
            "drawdown_pct": 12.5,
        },
        "today": DAY,
        "budget": 235.8,
    }
    kwargs.update(overrides)
    return kwargs


def _build(**overrides):
    return m.build_report(**_report_kwargs(**overrides))


def _display_width(text):
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1
               for ch in text)


def _tempdir(test):
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    return tmp.name


class _OfflineImport:
    """替身 ``importlib``：任何 import 都失败（净值取数 → 一条确定性告警）。"""

    @staticmethod
    def import_module(name, *args, **kwargs):
        raise ImportError(name)


def _run_main(argv, *, pairs=([], None), track=None):
    """跑一次 ``main``：四个取数 + 两张台账都打桩，import 一律失败（离线）。"""
    if isinstance(pairs, Exception):
        pairs_stub = mock.Mock(side_effect=pairs)
    else:
        pairs_stub = mock.Mock(return_value=pairs)
    stubs = {
        "load_screening_docs": mock.Mock(return_value=[]),
        "load_bars_state": mock.Mock(return_value=(DAY, 5200)),
        "load_account_state": mock.Mock(
            return_value=({"total_investment": 10000.0,
                            "available_cash": 1179.0,
                            "total_current_value": 0.0}, [])),
        "load_regime": mock.Mock(return_value={"regime": "防御", "allow_buy": False}),
        "load_equity_trading_dates": mock.Mock(return_value=None),
        "load_track_state": mock.Mock(return_value=track),
        "load_pairs": pairs_stub,
        "importlib": _OfflineImport(),
    }
    out = io.StringIO()
    with mock.patch.multiple(m, **stubs), redirect_stdout(out):
        rc = m.main(argv)
    return rc, out.getvalue()


class AuditPairsConstants(unittest.TestCase):
    """路径与门槛常量：默认路径按仓库根拼绝对路径。"""

    def test_default_path_is_repo_relative(self):
        self.assertEqual(m.PAIR_LEDGER_REL, "data/deep_paired.jsonl")
        self.assertEqual(m.PAIR_TARGET, 10)
        default = m._default_pair_path()
        self.assertTrue(os.path.isabs(default))
        self.assertEqual(os.path.normpath(default),
                         os.path.join(m._REPO_ROOT, "data",
                                      "deep_paired.jsonl"))


class AuditPairsLoad(unittest.TestCase):
    """``load_pairs``：缺文件 / 坏行 / 读失败，全部不抛。"""

    def test_missing_file_is_not_an_error(self):
        tmp = _tempdir(self)
        path = os.path.join(tmp, "deep_paired.jsonl")
        self.assertEqual(m.load_pairs(path), ([], None))

    def test_bad_line_is_skipped(self):
        tmp = _tempdir(self)
        good = _row("2026-11-18", "600000")
        path = os.path.join(tmp, "deep_paired.jsonl")
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(good, ensure_ascii=False) + "\n")
            handle.write("{bad\n")
        rows, error = m.load_pairs(path)
        self.assertIsNone(error)
        self.assertEqual(rows, [good])

    def test_blank_and_non_object_lines_are_skipped(self):
        tmp = _tempdir(self)
        good = _row("2026-11-18", "600000")
        path = os.path.join(tmp, "deep_paired.jsonl")
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("\n")
            handle.write(json.dumps(good, ensure_ascii=False) + "\n")
            handle.write("[1, 2]\n")
            handle.write("null\n")
            handle.write("   \n")
        self.assertEqual(m.load_pairs(path), ([good], None))

    def test_all_bad_lines_are_not_an_error(self):
        tmp = _tempdir(self)
        path = os.path.join(tmp, "deep_paired.jsonl")
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("{bad\n{also bad\n")
        self.assertEqual(m.load_pairs(path), ([], None))

    def test_unreadable_path_reports_error_instead_of_raising(self):
        # 目录当文件读：open() 抛异常（Windows 是 PermissionError），
        # 必须变成错误文本而不是把体检带崩。
        tmp = _tempdir(self)
        rows, error = m.load_pairs(tmp)
        self.assertEqual(rows, [])
        self.assertIsInstance(error, str)
        self.assertTrue(error)

    def test_real_file_round_trips(self):
        tmp = _tempdir(self)
        rows = _three_pairs()
        path = _write_ledger(tmp, rows)
        self.assertEqual(m.load_pairs(path), (rows, None))


class AuditPairsSummarize(unittest.TestCase):
    """``summarize_pairs``：只搬运 ``pair_compare.summarize`` 的键。"""

    def test_empty_rows_return_none(self):
        for junk in (None, [], (), 0, "x"):
            self.assertIsNone(m.summarize_pairs(junk))

    def test_view_reuses_the_engine_numbers(self):
        summary = m.summarize_pairs(_three_pairs())
        self.assertEqual(summary, PAIRS)

    def test_view_key_order_is_fixed(self):
        summary = m.summarize_pairs(_three_pairs())
        self.assertEqual(list(summary), ["n", "comparable", "agreement_hits",
                                         "ci_low", "ci_high", "last_day"])

    def test_n_counts_rows_not_comparable_pairs(self):
        summary = m.summarize_pairs(_three_pairs())
        self.assertEqual(summary["n"], 3)
        self.assertEqual(summary["comparable"], 2)

    def test_no_comparable_pair_has_no_interval(self):
        rows = [_row("2026-11-18", "600000", deep=None, agree=None),
                _row("2026-11-17", "600001", deep=None, agree=None)]
        summary = m.summarize_pairs(rows)
        self.assertEqual(summary["comparable"], 0)
        self.assertIsNone(summary["ci_low"])
        self.assertIsNone(summary["ci_high"])

    def test_last_day_is_the_maximum_day(self):
        rows = [_row("2026-11-10", "600000"),
                _row("2026-11-18", "600001"),
                _row("2026-11-14", "600002"),
                {"day": None, "code": "600003"},
                {"day": 20261113, "code": "600004"}]
        self.assertEqual(m.summarize_pairs(rows)["last_day"], "2026-11-18")

    def test_no_day_at_all_gives_empty_last_day(self):
        rows = [{"code": "600000", "deep_action": "买入", "fast_action": "买入",
                 "agree_action": True}]
        self.assertEqual(m.summarize_pairs(rows)["last_day"], "")

    def test_statistics_come_from_pair_compare(self):
        # 复用而不是重写：summarize 必须真的被调用一次。
        with mock.patch.object(pair_compare, "summarize",
                               wraps=pair_compare.summarize) as spy:
            summary = m.summarize_pairs(_three_pairs())
        spy.assert_called_once()
        self.assertEqual(summary["n"], 3)


class AuditPairsLine(unittest.TestCase):
    """``pairs_line``：三种文案 + 宽度 + 空输入。"""

    def test_no_pairs_view_renders_nothing(self):
        for report in ({}, {"pairs": None}, {"pairs": "x"}, {"pairs": 3},
                       {"pairs": {"n": 0}}, {"pairs": {"n": 0, "comparable": 0}}):
            self.assertEqual(m.pairs_line(report), "")

    def test_non_mapping_report_renders_nothing(self):
        for junk in (None, "x", 3, ["pairs"]):
            self.assertEqual(m.pairs_line(junk), "")

    def test_three_pairs_exact_text(self):
        view = m.summarize_pairs(_three_pairs())
        self.assertEqual(m.pairs_line({"pairs": view}), REAL_LINE)

    def test_spec_literal_when_interval_is_written_by_hand(self):
        # 任务书要求的那句文案：区间按两位小数渲染（这里手写 0.05/0.95）。
        view = dict(PAIRS, ci_low=0.05, ci_high=0.95)
        self.assertEqual(m.pairs_line({"pairs": view}), SPEC_LINE)

    def test_no_comparable_text(self):
        view = {"n": 3, "comparable": 0, "agreement_hits": 0,
                "ci_low": None, "ci_high": None}
        self.assertEqual(m.pairs_line({"pairs": view}), NO_COMPARABLE_TEXT)

    def test_interval_is_omitted_when_bounds_are_missing(self):
        view = {"n": 3, "comparable": 2, "agreement_hits": 1,
                "ci_low": None, "ci_high": None}
        self.assertEqual(m.pairs_line({"pairs": view}),
                         "配对：3/10 次（一致 1/2）")

    def test_interval_needs_both_bounds(self):
        view = {"n": 3, "comparable": 2, "agreement_hits": 1,
                "ci_low": 0.1, "ci_high": None}
        self.assertNotIn("区间", m.pairs_line({"pairs": view}))

    def test_line_width_holds(self):
        views = [
            PAIRS,
            dict(PAIRS, ci_low=0.0, ci_high=1.0),
            {"n": 10 ** 6, "comparable": 999999, "agreement_hits": 999999,
             "ci_low": 0.0, "ci_high": 1.0},
            {"n": 3, "comparable": 0, "agreement_hits": 0,
             "ci_low": None, "ci_high": None},
        ]
        for view in views:
            line = m.pairs_line({"pairs": view})
            self.assertLessEqual(len(line), m.LINE_WIDTH)
            self.assertLessEqual(_display_width(line), m.LINE_WIDTH)


class AuditPairsBuildReport(unittest.TestCase):
    """``build_report(pairs=...)``：新键追加在末尾，既有键序一格不动。"""

    def test_without_pairs_key_is_absent(self):
        self.assertEqual(list(_build()), CONTRACT_KEYS)
        self.assertNotIn("pairs", _build(pairs=None))

    def test_pairs_is_appended_after_every_contract_key(self):
        report = _build(pairs=PAIRS)
        self.assertEqual(list(report)[:-1], CONTRACT_KEYS)
        self.assertEqual(list(report)[-1], "pairs")

    def test_pairs_is_appended_after_optional_views(self):
        # 有留痕时也必须是最后一键（track 自己也是追加键）。
        before = list(_build(track={"rows": 3}))
        after = list(_build(track={"rows": 3}, pairs=PAIRS))
        self.assertEqual(after[:-1], before)
        self.assertEqual(after[-1], "pairs")

    def test_pairs_view_is_not_copied(self):
        report = _build(pairs=PAIRS)
        self.assertIs(report["pairs"], PAIRS)


class AuditPairsFormatReport(unittest.TestCase):
    """``format_report``：只多一行，且在最后一行之后。"""

    def test_without_pairs_is_byte_identical(self):
        self.assertEqual(m.format_report(_build(pairs=None)),
                         m.format_report(_build()))

    def test_adds_exactly_one_line_at_the_end(self):
        without = m.format_report(_build())
        with_pairs = m.format_report(_build(pairs=PAIRS))
        self.assertEqual(with_pairs, without + "\n" + REAL_LINE)
        self.assertEqual(with_pairs.count("配对："), 1)

    def test_line_comes_after_deep_dormant(self):
        rows = [{"stock_code": "600001", "analysis_kind": "fast",
                 "created_at": f"{day} 09:30:00"}
                for day in ("2026-11-15", "2026-11-16", "2026-11-17")]
        report = _build(signal_rows=rows, pairs=PAIRS)
        self.assertIn("deep_dormant", report)
        lines = [line for line in m.format_report(report).split("\n")
                 if line.strip()]
        dormant = [index for index, line in enumerate(lines)
                   if line.startswith("深析空转：")]
        self.assertEqual(len(dormant), 1)
        self.assertEqual(lines[-1], REAL_LINE)
        self.assertLess(dormant[0], len(lines) - 1)

    def test_line_width_holds_with_warnings(self):
        report = _build(pairs=PAIRS)
        report["warnings"] = ["x" * 400]
        rendered = m.format_report(report)
        self.assertLessEqual(max(len(line) for line in rendered.split("\n")),
                             m.LINE_WIDTH)
        self.assertTrue(rendered.split("\n")[-1] == REAL_LINE)


class AuditPairsMain(unittest.TestCase):
    """``main``：读不到就整行不出现，不新增告警、不动 rc。"""

    def test_missing_ledger_is_silent(self):
        # 缺文件 = 没有这一行、没有新告警、rc 仍只看 warnings。
        rc, out = _run_main(["--json", "--no-shadow"], pairs=([], None))
        payload = json.loads(out)
        self.assertNotIn("pairs", payload)
        self.assertNotIn("配对", out)
        self.assertEqual(rc, 1 if payload["warnings"] else 0)

    def test_ledger_makes_exactly_one_line(self):
        _, out_none = _run_main(["--no-shadow"], pairs=([], None))
        _, out_pairs = _run_main(["--no-shadow"], pairs=(_three_pairs(), None))
        self.assertEqual(out_none.count("配对："), 0)
        self.assertEqual(out_pairs.count("配对："), 1)
        self.assertEqual(out_pairs.replace(REAL_LINE + "\n", "", 1), out_none)

    def test_read_failure_is_silent(self):
        rc_ok, out_ok = _run_main(["--json", "--no-shadow"], pairs=([], None))
        rc_bad, out_bad = _run_main(["--json", "--no-shadow"],
                                    pairs=([], "PermissionError: denied"))
        self.assertEqual(rc_ok, rc_bad)
        self.assertEqual(json.loads(out_bad), json.loads(out_ok))

    def test_engine_exception_is_silent(self):
        rc_ok, out_ok = _run_main(["--json", "--no-shadow"], pairs=([], None))
        rc_bad, out_bad = _run_main(["--json", "--no-shadow"],
                                    pairs=RuntimeError("pair_compare 缺失"))
        self.assertEqual(rc_ok, rc_bad)
        self.assertEqual(json.loads(out_bad), json.loads(out_ok))

    def test_json_gains_only_the_pairs_key(self):
        _, out_none = _run_main(["--json", "--no-shadow"], pairs=([], None))
        _, out_pairs = _run_main(["--json", "--no-shadow"],
                                 pairs=(_three_pairs(), None))
        payload_none = json.loads(out_none)
        payload_pairs = json.loads(out_pairs)
        self.assertNotIn("pairs", payload_none)
        self.assertEqual(payload_pairs["pairs"], PAIRS)
        self.assertEqual(set(payload_pairs) - {"pairs"}, set(payload_none))
        self.assertEqual(payload_none["warnings"], payload_pairs["warnings"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
