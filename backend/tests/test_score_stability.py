"""`backend/scripts/score_stability` 的单元测试（全打桩：不联网、不连 Mongo）。

打桩点只有库边界的两处：`score_stability.load_documents` /
`load_trading_dates`（模块属性，`patch.object` 换掉即可），以及
`qbot_strategies.evaluate_symbol`。日历、Spearman、聚合**一律跑真代码** ——
它们才是这个工具的口径，桩掉就等于什么都没测。

几条守则不是顺手加的：

- `test_module_top_level_does_not_import_mongo`：脚本顶层一旦 import
  `backend.db` / pymongo，`--help` 和整套单测都会被动拉起 Mongo；
- `test_lag_day_counts_trading_days_*`：滞后必须数日历里的交易日，
  用 `timedelta(days=K)` 会在周末/长假上错两三天 —— 这个 bug 不会报错，
  只会让「滞后 5 个交易日」悄悄变成「7 个自然日前」；
- 所有 `--json` 断言都走 `json.loads`，不比对整段字符串：键序已固定，
  但缩进/换行属于展示细节，钉死它只会让无关改动到处红。
"""
from __future__ import annotations

import io
import json
import re
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from backend.engine import qbot_strategies
from backend.scripts import score_stability as ss

_REPO_ROOT = Path(__file__).resolve().parents[2]

#: 一份足够长的假交易日历：11-19(四) 11-20(五) 11-23(一) 11-24(二)。
#: 11-21 / 11-22 是周末，**故意不出现** —— 滞后一天就该跨过它们。
_CAL = ["2026-11-19", "2026-11-20", "2026-11-23", "2026-11-24"]

#: 5 只候选的「当天」分数（严格递减，无并列）。
_BASE = {
    "600001": 0.90,
    "600002": 0.80,
    "600003": 0.70,
    "600004": 0.60,
    "600005": 0.50,
}
#: 同一批候选的完全反转分数（Spearman 恰好 -1）。
_REVERSED = {
    "600001": 0.50,
    "600002": 0.60,
    "600003": 0.70,
    "600004": 0.80,
    "600005": 0.90,
}


def _doc(day, codes=None, **extra):
    """构造一份筛选文档（候选都是 stock）。"""
    codes = list(_BASE) if codes is None else codes
    doc = {
        "date": day,
        "candidates": [{"code": code, "instrument_type": "stock"}
                       for code in codes],
    }
    doc.update(extra)
    return doc


def _table(*days_and_scores):
    """``(day, {code: score})`` 若干组 → ``{(code, day): score}`` 打桩表。"""
    table: dict[tuple[str, str], object] = {}
    for day, scores in days_and_scores:
        for code, score in scores.items():
            table[(code, day)] = score
    return table


def _eval_from(table):
    """按 ``{(code, day): score}`` 返回假 `evaluate_symbol`；缺失即抛 KeyError。"""
    def evaluate(code, instrument_type=None, *, as_of_date=None):
        return {"score": table[(code, as_of_date)]}
    return evaluate


def _run(argv, *, docs, calendar, evaluate):
    """跑一次 `main(argv)`，返回 `(退出码, stdout, stderr)`。"""
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(ss, "load_documents",
                           mock.Mock(return_value=docs)) as load_docs, \
            mock.patch.object(ss, "load_trading_dates",
                              mock.Mock(return_value=calendar)) as load_cal, \
            mock.patch.object(qbot_strategies, "evaluate_symbol", evaluate):
        with redirect_stdout(out), redirect_stderr(err):
            code = ss.main(argv)
    _run.last_docs = load_docs.call_args
    _run.last_calendar = load_cal.call_args
    return code, out.getvalue(), err.getvalue()


def _json_of(argv, **kwargs):
    """跑一次 `--json` 并解析；顺带断言退出码 0 且 stderr 干净。"""
    code, out, err = _run(argv, **kwargs)
    assert code == 0, f"期望退出码 0，实际 {code}；stderr={err!r}"
    assert err == "", f"stdout 之外的噪声：{err!r}"
    return json.loads(out), out


def _rows_by_day(payload):
    return {row["day"]: row for row in payload["rows"]}


class ScoreStabilityScoreCoercionTest(unittest.TestCase):
    """`_as_score`：只收有限数，bool / NaN / inf / 非数一律 None。"""

    def test_float_and_int_are_accepted(self):
        self.assertEqual(ss._as_score(0.62), 0.62)
        self.assertEqual(ss._as_score(1), 1.0)

    def test_numeric_string_is_accepted(self):
        self.assertEqual(ss._as_score("0.71"), 0.71)

    def test_bool_is_rejected(self):
        # True 会被 float() 当成 1.0 —— 混进排名就是一条凭空的满分记录。
        self.assertIsNone(ss._as_score(True))
        self.assertIsNone(ss._as_score(False))

    def test_nan_and_infinities_are_rejected(self):
        self.assertIsNone(ss._as_score(float("nan")))
        self.assertIsNone(ss._as_score(float("inf")))
        self.assertIsNone(ss._as_score(float("-inf")))

    def test_none_and_garbage_are_rejected(self):
        self.assertIsNone(ss._as_score(None))
        self.assertIsNone(ss._as_score("abc"))
        self.assertIsNone(ss._as_score(object()))


class ScoreStabilityCalendarTest(unittest.TestCase):
    """`lag_day`：第 K 个前序**交易日**，不是 K 个自然日前。"""

    def test_lag_day_counts_trading_days_not_calendar_days(self):
        # 2026-11-23 往前 1 个交易日是 11-20（周五），中间隔着周末。
        self.assertEqual(ss.lag_day(_CAL, "2026-11-23", 1), "2026-11-20")

    def test_lag_day_skips_weekend_for_monday(self):
        # 自然日算法会给出 11-22（周日，不存在于日历）。
        lag = ss.lag_day(_CAL, "2026-11-23", 1)
        self.assertNotEqual(lag, "2026-11-22")
        self.assertIn(lag, _CAL)

    def test_lag_day_walks_multiple_trading_days(self):
        self.assertEqual(ss.lag_day(_CAL, "2026-11-24", 3), "2026-11-19")

    def test_lag_day_returns_none_when_history_is_short(self):
        # 11-23 在日历里排第 3 个，往前数 3 个交易日就出界了。
        self.assertEqual(ss.lag_day(_CAL, "2026-11-23", 2), "2026-11-19")
        self.assertIsNone(ss.lag_day(_CAL, "2026-11-23", 3))
        self.assertIsNone(ss.lag_day(_CAL, "2026-11-19", 1))

    def test_lag_day_returns_none_for_day_outside_calendar(self):
        # 不在日历里的日子（周末 / 脏文档）没有唯一的「前 K 个交易日」。
        self.assertIsNone(ss.lag_day(_CAL, "2026-11-22", 1))
        self.assertIsNone(ss.lag_day(_CAL, "2026-11-01", 1))

    def test_lag_day_tolerates_unsorted_and_duplicated_calendar(self):
        noisy = ["2026-11-24", "2026-11-20", "2026-11-23", "2026-11-23"]
        self.assertEqual(ss.lag_day(noisy, "2026-11-24", 1), "2026-11-23")

    def test_empty_calendar_returns_none(self):
        self.assertIsNone(ss.lag_day([], "2026-11-24", 1))


class ScoreStabilityHappyPathTest(unittest.TestCase):
    """两天的完整回放：JSON 里的 rho / top_overlap 必须是已知的精确值。"""

    def _payload(self, k=2, lag=1):
        table = _table(
            ("2026-11-24", _BASE),      # 当天
            ("2026-11-23", _BASE),      # 11-24 的滞后日（与当天相同 → rho=+1）
            ("2026-11-20", _REVERSED),  # 11-23 的滞后日（完全反转 → rho=-1）
        )
        docs = [_doc("2026-11-23"), _doc("2026-11-24")]
        return _json_of(
            ["--days", "2", "--lag", str(lag), "--k", str(k),
             "--end", "2026-11-24", "--json"],
            docs=docs, calendar=_CAL, evaluate=_eval_from(table),
        )[0]

    def test_two_days_are_replayed_with_exact_rho(self):
        rows = _rows_by_day(self._payload())
        self.assertEqual(rows["2026-11-24"]["rho"], 1.0)
        self.assertEqual(rows["2026-11-23"]["rho"], -1.0)

    def test_top_overlap_is_exact(self):
        rows = _rows_by_day(self._payload())
        # k=2：当天/滞后完全相同 → 重合 2；完全反转 → 重合 0。
        self.assertEqual(rows["2026-11-24"]["top_overlap"], 2)
        self.assertEqual(rows["2026-11-23"]["top_overlap"], 0)

    def test_lag_day_comes_from_the_calendar(self):
        rows = _rows_by_day(self._payload())
        self.assertEqual(rows["2026-11-24"]["lag_day"], "2026-11-23")
        # 11-23 往前一个交易日是 11-20：跨过 11-21/11-22 周末。
        self.assertEqual(rows["2026-11-23"]["lag_day"], "2026-11-20")

    def test_n_and_k_match_the_sample(self):
        rows = _rows_by_day(self._payload())
        self.assertEqual(rows["2026-11-24"]["n"], len(_BASE))
        self.assertEqual(rows["2026-11-24"]["k"], 2)

    def test_top_lists_are_the_expected_codes(self):
        rows = _rows_by_day(self._payload())
        top = rows["2026-11-24"]["top_today"]
        self.assertEqual(len(top), 2)
        self.assertIn("600001", str(top))
        self.assertIn("600002", str(top))

    def test_rows_are_in_reverse_chronological_order(self):
        payload = self._payload()
        days = [row["day"] for row in payload["rows"] if "skipped" not in row]
        self.assertEqual(days, ["2026-11-24", "2026-11-23"])

    def test_aggregate_summarizes_the_same_days(self):
        agg = self._payload()["aggregate"]
        self.assertEqual(agg["days"], 2)
        self.assertEqual(agg["n_total"], 2 * len(_BASE))
        self.assertEqual(agg["rho_mean"], 0.0)      # +1 与 -1 的均值
        self.assertEqual(agg["rho_median"], 0.0)
        self.assertEqual(agg["skipped"], 0)

    def test_params_echo_the_cli(self):
        payload = self._payload()
        self.assertEqual(payload["params"], {
            "end": "2026-11-24", "days": 2, "lag": 1, "k": 2,
        })


class ScoreStabilitySkipTest(unittest.TestCase):
    """跳过的日子要被记录、被计数，而且不占 `--days` 配额。"""

    def test_day_with_two_usable_candidates_is_skipped(self):
        # 5 只候选里只有 2 只能算出分：Spearman 会是 ±1 的噪声，不如跳过。
        table = _table(("2026-11-23", _BASE), ("2026-11-20", _BASE),
                       ("2026-11-24", {"600001": 0.9, "600002": 0.8}))
        docs = [_doc("2026-11-23"), _doc("2026-11-24")]
        payload, _ = _json_of(
            ["--days", "2", "--lag", "1", "--end", "2026-11-24", "--json"],
            docs=docs, calendar=_CAL, evaluate=_eval_from(table))
        rows = _rows_by_day(payload)
        self.assertEqual(rows["2026-11-24"]["skipped"], ss.SKIP_THIN)
        self.assertNotIn("skipped", rows["2026-11-23"])
        self.assertEqual(payload["aggregate"]["skipped"], 1)

    def test_exactly_three_usable_candidates_is_enough(self):
        codes = ["600001", "600002", "600003", "600004", "600005"]
        table = _table(
            ("2026-11-24", {c: 0.9 - i / 10 for i, c in enumerate(codes[:3])}),
            ("2026-11-23", {c: 0.9 - i / 10 for i, c in enumerate(codes[:3])}),
        )
        payload, _ = _json_of(
            ["--days", "1", "--lag", "1", "--end", "2026-11-24", "--json"],
            docs=[_doc("2026-11-24", codes)], calendar=_CAL,
            evaluate=_eval_from(table))
        row = payload["rows"][0]
        self.assertEqual(row["n"], 3)
        self.assertNotIn("skipped", row)

    def test_non_trading_doc_day_is_skipped_with_reason(self):
        table = _table(("2026-11-23", _BASE), ("2026-11-20", _BASE))
        # 日历里**没有** 11-24（模拟脏文档日 / 临时休市）。
        docs = [_doc("2026-11-23"), _doc("2026-11-24")]
        calendar = ["2026-11-19", "2026-11-20", "2026-11-23"]
        payload, _ = _json_of(
            ["--days", "2", "--lag", "1", "--end", "2026-11-24", "--json"],
            docs=docs, calendar=calendar, evaluate=_eval_from(table))
        rows = _rows_by_day(payload)
        self.assertEqual(rows["2026-11-24"]["skipped"], ss.SKIP_NOT_TRADING)
        self.assertNotIn("skipped", rows["2026-11-23"])

    def test_day_without_previous_trading_day_is_skipped(self):
        table = _table(("2026-11-23", _BASE), ("2026-11-20", _BASE))
        docs = [_doc("2026-11-19"), _doc("2026-11-23")]
        # 11-19 是日历第一天：往前数不出第 1 个交易日。
        calendar = ["2026-11-19", "2026-11-20", "2026-11-23"]
        payload, _ = _json_of(
            ["--days", "2", "--lag", "1", "--end", "2026-11-24", "--json"],
            docs=docs, calendar=calendar, evaluate=_eval_from(table))
        rows = _rows_by_day(payload)
        self.assertEqual(rows["2026-11-19"]["skipped"], ss.SKIP_NO_LAG_DAY)
        self.assertNotIn("skipped", rows["2026-11-23"])

    def test_skipped_days_do_not_consume_the_days_quota(self):
        table = _table(
            ("2026-11-20", _BASE), ("2026-11-19", _BASE),
        )
        # 最新的两天候选不足（各 2 只），再往前一天可评估。
        docs = [_doc("2026-11-19"), _doc("2026-11-20"),
                _doc("2026-11-22", list(_BASE)[:2]),
                _doc("2026-11-23", list(_BASE)[:2])]
        calendar = ["2026-11-19", "2026-11-20", "2026-11-22", "2026-11-23"]
        payload, _ = _json_of(
            ["--days", "1", "--lag", "1", "--end", "2026-11-24", "--json"],
            docs=docs, calendar=calendar, evaluate=_eval_from(table))
        self.assertEqual(
            [r["day"] for r in payload["rows"] if "skipped" not in r],
            ["2026-11-20"])
        self.assertEqual(payload["aggregate"]["skipped"], 2)


class ScoreStabilityScoreShapeTest(unittest.TestCase):
    """`result["score"]` 缺失 / NaN / bool / 抛异常：只丢那只票，不整块消失。"""

    def _row(self, evaluate):
        docs = [_doc("2026-11-24", list(_BASE) + ["600009"])]
        payload, _ = _json_of(
            ["--days", "1", "--lag", "1", "--k", "2",
             "--end", "2026-11-24", "--json"],
            docs=docs, calendar=_CAL, evaluate=evaluate)
        return payload["rows"][0]

    def test_missing_score_key_drops_only_that_code(self):
        def evaluate(code, instrument_type=None, *, as_of_date=None):
            if code == "600009":
                return {}                       # 没有 score 键
            return {"score": _BASE[code]}

        row = self._row(evaluate)
        self.assertEqual(row["n"], 5)
        self.assertNotIn("600009", str(row["top_today"]))

    def test_nan_score_drops_only_that_code(self):
        def evaluate(code, instrument_type=None, *, as_of_date=None):
            if code == "600009":
                return {"score": float("nan")}
            return {"score": _BASE[code]}

        self.assertEqual(self._row(evaluate)["n"], 5)

    def test_bool_score_drops_only_that_code(self):
        def evaluate(code, instrument_type=None, *, as_of_date=None):
            if code == "600009":
                return {"score": True}
            return {"score": _BASE[code]}

        self.assertEqual(self._row(evaluate)["n"], 5)

    def test_non_dict_result_drops_only_that_code(self):
        def evaluate(code, instrument_type=None, *, as_of_date=None):
            if code == "600009":
                return None
            return {"score": _BASE[code]}

        self.assertEqual(self._row(evaluate)["n"], 5)

    def test_evaluate_exception_drops_only_that_code(self):
        def evaluate(code, instrument_type=None, *, as_of_date=None):
            if code == "600009":
                raise RuntimeError("K 线坏了")
            return {"score": _BASE[code]}

        self.assertEqual(self._row(evaluate)["n"], 5)

    def test_code_without_both_dates_is_not_paired(self):
        # 600009 只有当天有分、滞后日没有：不能单边进样本。
        def evaluate(code, instrument_type=None, *, as_of_date=None):
            if code == "600009":
                if as_of_date == "2026-11-23":
                    return {"score": None}
                return {"score": 0.99}
            return {"score": _BASE[code]}

        self.assertEqual(self._row(evaluate)["n"], 5)


class ScoreStabilityArgumentTest(unittest.TestCase):
    """参数校验：不合法一律退出码 2，且不碰库。"""

    def _assert_bad(self, argv):
        load_docs = mock.Mock(return_value=[])
        with mock.patch.object(ss, "load_documents", load_docs), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(ss.main(argv), 2)
        load_docs.assert_not_called()

    def test_days_zero_is_rejected(self):
        self._assert_bad(["--days", "0"])

    def test_days_negative_is_rejected(self):
        self._assert_bad(["--days", "-1"])

    def test_lag_zero_is_rejected(self):
        self._assert_bad(["--lag", "0"])

    def test_k_zero_is_rejected(self):
        self._assert_bad(["--k", "0"])

    def test_bad_end_date_is_rejected(self):
        self._assert_bad(["--end", "2026-13-01"])

    def test_garbage_end_date_is_rejected(self):
        self._assert_bad(["--end", "not-a-date"])

    def test_non_integer_days_is_rejected(self):
        # argparse 自己抛 SystemExit(2)；main() 必须把它变成返回值。
        self._assert_bad(["--days", "abc"])

    def test_help_returns_zero(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(ss.main(["--help"]), 0)
        self.assertIn("score_stability", out.getvalue())


class ScoreStabilityExitCodeTest(unittest.TestCase):
    """0 / 1 / 2 的边界。"""

    def test_zero_runnable_days_exits_one(self):
        table = _table(("2026-11-24", {"600001": 0.9}),
                       ("2026-11-23", {"600001": 0.8}))
        code, out, err = _run(
            ["--days", "1", "--lag", "1", "--end", "2026-11-24"],
            docs=[_doc("2026-11-24")], calendar=_CAL,
            evaluate=_eval_from(table))
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("没有一天可评估", err)

    def test_no_documents_exits_one(self):
        code, out, err = _run(
            ["--days", "1", "--end", "2026-11-24"],
            docs=[], calendar=_CAL, evaluate=_eval_from({}))
        self.assertEqual(code, 1)
        self.assertIn("没有 screening_results 文档", err)

    def test_mongo_unavailable_exits_one_without_traceback(self):
        boom = mock.Mock(side_effect=RuntimeError("MongoDB 不可用（get_db() 返回 None）"))
        err = io.StringIO()
        with mock.patch.object(ss, "load_documents", boom), \
                mock.patch.object(ss, "load_trading_dates",
                                  mock.Mock(return_value=_CAL)), \
                redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = ss.main(["--days", "1", "--end", "2026-11-24"])
        self.assertEqual(code, 1)
        self.assertIn("读取 screening_results 失败", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())

    def test_empty_calendar_exits_one(self):
        code, out, err = _run(
            ["--days", "1", "--end", "2026-11-24"],
            docs=[_doc("2026-11-24")], calendar=[],
            evaluate=_eval_from(_table(("2026-11-24", _BASE))))
        self.assertEqual(code, 1)
        self.assertIn("交易日历不可用", err)

    def test_calendar_failure_exits_one(self):
        err = io.StringIO()
        with mock.patch.object(
                ss, "load_documents",
                mock.Mock(return_value=[_doc("2026-11-24")])), \
                mock.patch.object(
                    ss, "load_trading_dates",
                    mock.Mock(side_effect=RuntimeError("IDX000300 读不到"))), \
                redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = ss.main(["--days", "1", "--end", "2026-11-24"])
        self.assertEqual(code, 1)
        self.assertIn("读取交易日历失败", err.getvalue())


class ScoreStabilityOutputTest(unittest.TestCase):
    """输出契约：JSON 形状、确定性、无 ANSI、无告警噪声。"""

    def _fixture(self):
        table = _table(("2026-11-24", _BASE), ("2026-11-23", _BASE))
        return dict(docs=[_doc("2026-11-24")], calendar=_CAL,
                    evaluate=_eval_from(table))

    def test_json_has_exactly_the_documented_top_level_keys(self):
        payload, _ = _json_of(
            ["--days", "1", "--lag", "1", "--end", "2026-11-24", "--json"],
            **self._fixture())
        self.assertEqual(list(payload), ["params", "rows", "aggregate"])
        self.assertEqual(set(payload["params"]), {"end", "days", "lag", "k"})
        self.assertIn("verdict", payload["aggregate"])

    def test_json_is_parseable_and_has_no_nan_tokens(self):
        payload, out = _json_of(
            ["--days", "1", "--lag", "1", "--end", "2026-11-24", "--json"],
            **self._fixture())
        self.assertNotIn("NaN", out)
        self.assertNotIn("Infinity", out)
        self.assertIsInstance(payload["aggregate"]["rho_mean"], (int, float))

    def test_stdout_has_no_ansi_escapes(self):
        _, out = _json_of(
            ["--days", "1", "--lag", "1", "--end", "2026-11-24", "--json"],
            **self._fixture())
        self.assertNotIn("\x1b", out)

    def test_text_mode_prints_per_day_and_aggregate_blocks(self):
        code, out, err = _run(
            ["--days", "1", "--lag", "1", "--k", "2",
             "--end", "2026-11-24"],
            **self._fixture())
        self.assertEqual(code, 0)
        self.assertIn("逐日", out)
        self.assertIn("汇总", out)
        self.assertIn("结论", out)
        self.assertIn("2026-11-24", out)
        self.assertIn("2026-11-23", out)      # 滞后日
        self.assertNotIn("\x1b", out)
        self.assertEqual(err, "")

    def test_text_mode_uses_fixed_precision(self):
        code, out, _ = _run(
            ["--days", "1", "--lag", "1", "--k", "2", "--end", "2026-11-24"],
            **self._fixture())
        self.assertEqual(code, 0)
        # 不允许出现 0.30000000000000004 这种浮点尾巴。
        self.assertIsNone(re.search(r"\d\.\d{6,}", out))

    def test_output_is_deterministic(self):
        argv = ["--days", "1", "--lag", "1", "--k", "2",
                "--end", "2026-11-24", "--json"]
        _, first = _json_of(argv, **self._fixture())
        _, second = _json_of(argv, **self._fixture())
        self.assertEqual(first, second)

    def test_text_output_is_deterministic(self):
        argv = ["--days", "1", "--lag", "1", "--end", "2026-11-24"]
        first = _run(argv, **self._fixture())
        second = _run(argv, **self._fixture())
        self.assertEqual(first, second)

    def test_skipped_row_is_visible_in_text_output(self):
        table = _table(("2026-11-24", _BASE), ("2026-11-23", _BASE))
        code, out, _ = _run(
            ["--days", "2", "--lag", "1", "--end", "2026-11-24"],
            docs=[_doc("2026-11-23", ["600001"]), _doc("2026-11-24")],
            calendar=_CAL, evaluate=_eval_from(table))
        self.assertEqual(code, 0)
        self.assertIn("跳过", out)
        self.assertIn(ss.SKIP_LABELS[ss.SKIP_THIN], out)


class ScoreStabilityWindowTest(unittest.TestCase):
    """窗口与默认值：默认 end 取东八区今天，查询窗口随 days/lag 放大。"""

    def test_default_end_is_shanghai_today(self):
        today = ss._today()
        before = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
        table = _table((today, _BASE), (before, _BASE))
        payload, _ = _json_of(
            ["--days", "1", "--lag", "1", "--json"],
            docs=[_doc(today)], calendar=[before, today],
            evaluate=_eval_from(table))
        self.assertEqual(payload["params"]["end"], today)

    def test_today_helper_uses_utc_plus_eight(self):
        expected = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
        self.assertEqual(ss._today(), expected)

    def test_document_window_is_at_least_sixty_days(self):
        table = _table(("2026-11-24", _BASE), ("2026-11-23", _BASE))
        _json_of(["--days", "1", "--lag", "1", "--end", "2026-11-24", "--json"],
                 docs=[_doc("2026-11-24")], calendar=_CAL,
                 evaluate=_eval_from(table))
        args = _run.last_docs.args
        self.assertEqual(args[1], "2026-11-24")
        span = (date.fromisoformat("2026-11-24")
                - date.fromisoformat(args[0])).days
        self.assertGreaterEqual(span, 60)

    def test_window_grows_with_days_and_lag(self):
        self.assertGreater(ss._window_days(60, 60), ss._window_days(10, 5))
        self.assertEqual(ss._window_days(1, 1), ss.WINDOW_DAYS_MIN)

    def test_documents_after_end_are_ignored(self):
        table = _table(("2026-11-24", _BASE), ("2026-11-23", _BASE))
        docs = [_doc("2026-11-24"), _doc("2026-12-01")]
        payload, _ = _json_of(
            ["--days", "5", "--lag", "1", "--end", "2026-11-24", "--json"],
            docs=docs, calendar=_CAL, evaluate=_eval_from(table))
        self.assertEqual([row["day"] for row in payload["rows"]],
                         ["2026-11-24"])

    def test_duplicate_documents_for_one_day_use_the_last(self):
        table = _table(("2026-11-24", _BASE), ("2026-11-23", _BASE))
        docs = [_doc("2026-11-24", ["600001"]), _doc("2026-11-24")]
        payload, _ = _json_of(
            ["--days", "1", "--lag", "1", "--end", "2026-11-24", "--json"],
            docs=docs, calendar=_CAL, evaluate=_eval_from(table))
        self.assertEqual(payload["rows"][0]["n"], len(_BASE))


class ScoreStabilityReadOnlyTest(unittest.TestCase):
    """只读与惰性 import：顶层不许把 Mongo / qbot 拉起来。"""

    def test_module_top_level_does_not_import_mongo(self):
        # 只看 import 语句本身：docstring 里提「不会 import 出 pymongo」不算违规。
        source = Path(ss.__file__).read_text(encoding="utf-8")
        for statement in ("import pymongo", "from pymongo",
                          "import backend.db", "from backend.db"):
            self.assertNotIn(statement, source)

    def test_source_has_no_date_today(self):
        source = Path(ss.__file__).read_text(encoding="utf-8")
        self.assertNotIn("date.today(", source)

    def test_importing_module_does_not_touch_mongo_or_qbot(self):
        script = (
            "import sys\n"
            "import backend.scripts.score_stability as m\n"
            "print('mongo', 'backend.db' in sys.modules or 'pymongo' in sys.modules)\n"
            "print('qbot', 'backend.engine.qbot_strategies' in sys.modules)\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script], cwd=str(_REPO_ROOT),
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("mongo False", result.stdout)
        self.assertIn("qbot False", result.stdout)

    def test_no_write_operations_in_source(self):
        # 只读脚本不该碰写库 / 写文件 API。
        source = Path(ss.__file__).read_text(encoding="utf-8")
        # 注意用 "json.dump(" 而不是 "json.dump"：后者是 "json.dumps(" 的前缀。
        for token in ("insert_one", "update_one", "delete_one",
                      "open(", "to_csv", "json.dump("):
            self.assertNotIn(token, source, f"疑似写操作：{token}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
