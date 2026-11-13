"""`backend.scripts.factor_ic` 的单元测试：不连 Mongo、不联网、不跑真回测。

真实数据入口收在 `load_market_data()` 里，所有 CLI 用例统一 patch 它；纯函数
用例直接调模块级函数。断言只钉口径（秩、截断、t 公式、分位切法、ASCII 行宽、
退出码），不钉某个具体的 IC 数值 —— 数值会随数据变，口径不该变。

跑法：
    .venv\\Scripts\\python.exe -m unittest backend.tests.test_factor_ic -v
"""
import io
import json
import os
import statistics
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from backend.scripts import factor_ic


def _run_main(argv):
    """跑 `main(argv)` 并收回 stdout/stderr（`main` 只返回 int，不抛 SystemExit）。"""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = factor_ic.main(argv)
    return rc, out.getvalue(), err.getvalue()


def _day(date, scores, forwards):
    """一天的一组观测：scores/forwards 等长，code 用序号补齐。"""
    return [
        {"date": date, "code": f"{index:06d}", "score": score, "fwd": forward}
        for index, (score, forward) in enumerate(zip(scores, forwards), 1)
    ]


class RankAverageTest(unittest.TestCase):
    """平均秩：并列值共享名次均值，输出顺序跟输入走。"""

    def test_no_ties(self):
        self.assertEqual(factor_ic.rank_average([10.0, 20.0, 30.0]),
                         [1.0, 2.0, 3.0])

    def test_ties_share_average_rank(self):
        # 20 与 20 占第 2、3 名，平均 2.5；30 因此排第 4。
        self.assertEqual(factor_ic.rank_average([10.0, 20.0, 20.0, 30.0]),
                         [1.0, 2.5, 2.5, 4.0])

    def test_all_tied(self):
        # 三个并列占 1~3 名，平均 2。
        self.assertEqual(factor_ic.rank_average([5.0, 5.0, 5.0]),
                         [2.0, 2.0, 2.0])

    def test_single_value(self):
        self.assertEqual(factor_ic.rank_average([7.0]), [1.0])

    def test_empty(self):
        self.assertEqual(factor_ic.rank_average([]), [])

    def test_input_order_preserved(self):
        self.assertEqual(factor_ic.rank_average([30.0, 10.0, 20.0]),
                         [3.0, 1.0, 2.0])


class SpearmanTest(unittest.TestCase):
    """Spearman 的退化分支必须返回 None，不能拿 0 冒充「没算出来」。"""

    def test_perfect_monotonic_nonlinear(self):
        # 秩完全一致，非线性变换不影响秩相关。
        self.assertAlmostEqual(
            factor_ic.spearman([1, 2, 3, 4], [1, 4, 9, 100]), 1.0, places=9)

    def test_reverse_monotonic(self):
        self.assertAlmostEqual(
            factor_ic.spearman([1, 2, 3, 4], [4, 3, 2, 1]), -1.0, places=9)

    def test_known_value(self):
        # 秩 x=[1,2,3,4]、y=[1,3,2,4] → 4 / 5 = 0.8。
        self.assertAlmostEqual(
            factor_ic.spearman([1, 2, 3, 4], [1, 3, 2, 4]), 0.8, places=9)

    def test_ties(self):
        # x 秩 [1, 2.5, 2.5, 4]，y 秩 [1, 2, 3, 4] → 0.948683298…
        self.assertAlmostEqual(
            factor_ic.spearman([1, 2, 2, 3], [1, 2, 3, 4]),
            0.9486832980505138, places=9)

    def test_length_mismatch_returns_none(self):
        self.assertIsNone(factor_ic.spearman([1, 2, 3], [1, 2]))

    def test_too_short_returns_none(self):
        self.assertIsNone(factor_ic.spearman([1, 2], [1, 2]))

    def test_constant_column_returns_none(self):
        self.assertIsNone(factor_ic.spearman([5, 5, 5], [1, 2, 3]))
        self.assertIsNone(factor_ic.spearman([1, 2, 3], [5, 5, 5]))

    def test_non_finite_returns_none(self):
        self.assertIsNone(
            factor_ic.spearman([1.0, 2.0, float("nan")], [1.0, 2.0, 3.0]))


class MonthEndTest(unittest.TestCase):
    """月末：每个自然月最后一个交易日，含跨年与最后一个月。"""

    def test_picks_last_trading_day_per_month(self):
        dates = [
            "2023-12-15", "2024-01-02", "2024-01-31", "2024-02-01",
            "2024-02-29", "2023-12-29", "2024-01-05",
        ]
        self.assertEqual(factor_ic.month_ends_from_dates(dates),
                         ["2023-12-29", "2024-01-31", "2024-02-29"])

    def test_includes_last_month(self):
        self.assertEqual(
            factor_ic.month_ends_from_dates(
                ["2024-03-04", "2024-03-28", "2024-03-29"]),
            ["2024-03-29"])

    def test_empty(self):
        self.assertEqual(factor_ic.month_ends_from_dates([]), [])

    def test_invalid_entries_are_ignored(self):
        self.assertEqual(
            factor_ic.month_ends_from_dates(
                ["not-a-date", "2024-01-31", "2024-02-30"]),
            ["2024-01-31"])


class FactorIcForwardReturnTest(unittest.TestCase):
    """前向收益：尾部不足 horizon 的日期不出现，horizon=1 是相邻日收益。"""

    def test_horizon_two_truncates_tail(self):
        closes = [("2024-01-02", 100.0), ("2024-01-03", 110.0),
                  ("2024-01-04", 121.0), ("2024-01-05", 133.1)]
        result = factor_ic.forward_returns(closes, 2)
        self.assertEqual(sorted(result), ["2024-01-02", "2024-01-03"])
        self.assertAlmostEqual(result["2024-01-02"], 0.21, places=12)
        self.assertAlmostEqual(result["2024-01-03"], 0.21, places=12)

    def test_horizon_one(self):
        closes = [("2024-01-02", 100.0), ("2024-01-03", 110.0),
                  ("2024-01-04", 121.0)]
        result = factor_ic.forward_returns(closes, 1)
        self.assertEqual(sorted(result), ["2024-01-02", "2024-01-03"])
        self.assertAlmostEqual(result["2024-01-02"], 0.10, places=12)
        self.assertAlmostEqual(result["2024-01-03"], 0.10, places=12)

    def test_invalid_base_price_is_skipped(self):
        closes = [("2024-01-02", 0.0), ("2024-01-03", 1.0),
                  ("2024-01-04", 2.0)]
        self.assertEqual(factor_ic.forward_returns(closes, 1),
                         {"2024-01-03": 1.0})

    def test_empty(self):
        self.assertEqual(factor_ic.forward_returns([], 5), {})

    def test_horizon_below_one_raises(self):
        with self.assertRaises(ValueError):
            factor_ic.forward_returns([("2024-01-02", 1.0)], 0)
        with self.assertRaises(ValueError):
            factor_ic.forward_returns([("2024-01-02", 1.0)], -3)


class CrossSectionICTest(unittest.TestCase):
    """横截面 IC 的 t 值、单月/零方差退化与样本计数。"""

    def test_t_statistic(self):
        # 三个月的 rho 分别是 1、1、-1：mean=1/3，样本 std=2/sqrt(3)，
        # t = (1/3) / (2/sqrt(3)) * sqrt(3) = 0.5。
        points = []
        points += _day("2024-01-31", [1, 2, 3], [1, 2, 3])
        points += _day("2024-02-29", [1, 2, 3], [1, 2, 3])
        points += _day("2024-03-29", [1, 2, 3], [3, 2, 1])
        ic = factor_ic.cross_section_ic(points)

        self.assertEqual(list(ic["ic_by_month"]),
                         ["2024-01-31", "2024-02-29", "2024-03-29"])
        self.assertAlmostEqual(ic["mean"], 1.0 / 3.0, places=12)
        self.assertAlmostEqual(ic["median"], 1.0, places=12)
        self.assertAlmostEqual(ic["std"], (4.0 / 3.0) ** 0.5, places=12)
        self.assertAlmostEqual(ic["t"], 0.5, places=12)
        self.assertEqual(ic["n_months"], 3)
        self.assertEqual(ic["n_points"], 9)

    def test_perfect_ic_has_zero_std_and_no_t(self):
        points = []
        points += _day("2024-01-31", [1, 2, 3, 4], [1, 2, 3, 4])
        points += _day("2024-02-29", [1, 2, 3, 4], [1, 2, 3, 4])
        ic = factor_ic.cross_section_ic(points)

        self.assertEqual(ic["mean"], 1.0)
        self.assertEqual(ic["median"], 1.0)
        self.assertEqual(ic["std"], 0.0)
        self.assertIsNone(ic["t"])
        self.assertEqual(ic["n_months"], 2)
        self.assertEqual(ic["n_points"], 8)

    def test_single_month_has_no_t(self):
        ic = factor_ic.cross_section_ic(_day("2024-01-31",
                                            [1, 2, 3], [1, 2, 3]))
        self.assertAlmostEqual(ic["mean"], 1.0, places=12)
        self.assertEqual(ic["std"], 0.0)
        self.assertIsNone(ic["t"])
        self.assertEqual(ic["n_months"], 1)

    def test_zero_variance_month_is_none(self):
        ic = factor_ic.cross_section_ic(_day("2024-01-31",
                                            [5, 5, 5], [1, 2, 3]))
        self.assertIsNone(ic["ic_by_month"]["2024-01-31"])
        self.assertIsNone(ic["mean"])
        self.assertIsNone(ic["median"])
        self.assertIsNone(ic["std"])
        self.assertIsNone(ic["t"])
        self.assertEqual(ic["n_months"], 0)
        self.assertEqual(ic["n_points"], 3)

    def test_too_few_points_per_date_is_none(self):
        ic = factor_ic.cross_section_ic(_day("2024-01-31", [1, 2], [1, 2]))
        self.assertIsNone(ic["ic_by_month"]["2024-01-31"])
        self.assertIsNone(ic["mean"])
        self.assertEqual(ic["n_points"], 2)

    def test_unusable_points_are_skipped(self):
        points = _day("2024-01-31", [1, 2, 3], [1, 2, 3])
        points += [
            {"date": "2024-01-31", "code": "000004", "score": None, "fwd": 4.0},
            {"date": "2024-01-31", "code": "000005", "score": 4.0},
            "junk",
        ]
        ic = factor_ic.cross_section_ic(points)
        self.assertEqual(ic["n_points"], 3)
        self.assertAlmostEqual(ic["ic_by_month"]["2024-01-31"], 1.0, places=12)

    def test_empty(self):
        ic = factor_ic.cross_section_ic([])
        self.assertEqual(ic, {
            "ic_by_month": {}, "mean": None, "median": None, "std": None,
            "t": None, "n_months": 0, "n_points": 0,
        })


class QuantileReturnsTest(unittest.TestCase):
    """分层：组内按 score 切 n 份，最后一组吃余数，跨月合并同分位。"""

    def test_quintiles_follow_score_order(self):
        returns = [0.01, 0.02, 0.03, 0.04, 0.05]
        result = factor_ic.quantile_returns(
            _day("2024-01-31", [1, 2, 3, 4, 5], returns), 5)
        self.assertEqual([row["quantile"] for row in result], [1, 2, 3, 4, 5])
        self.assertEqual([row["n"] for row in result], [1, 1, 1, 1, 1])
        for row, expected in zip(result, returns):
            self.assertAlmostEqual(row["mean_fwd"], expected, places=12)
            self.assertAlmostEqual(row["median_fwd"], expected, places=12)

    def test_remainder_goes_to_last_group(self):
        # 7 个点切 5 份：size=1，前四组各 1 个，最后一组吃 3 个。
        result = factor_ic.quantile_returns(
            _day("2024-01-31", list(range(1, 8)),
                 [value / 100.0 for value in range(1, 8)]), 5)
        self.assertEqual([row["n"] for row in result], [1, 1, 1, 1, 3])
        self.assertAlmostEqual(result[0]["mean_fwd"], 0.01, places=12)
        self.assertAlmostEqual(result[4]["mean_fwd"],
                               statistics.fmean([0.05, 0.06, 0.07]), places=12)
        self.assertAlmostEqual(result[4]["median_fwd"], 0.06, places=12)

    def test_pools_same_quantile_across_months(self):
        points = _day("2024-01-31", [1, 2, 3, 4, 5],
                      [0.01, 0.02, 0.03, 0.04, 0.05])
        points += _day("2024-02-29", [1, 2, 3, 4, 5],
                       [0.02, 0.03, 0.04, 0.05, 0.06])
        result = factor_ic.quantile_returns(points, 5)
        self.assertEqual([row["n"] for row in result], [2, 2, 2, 2, 2])
        self.assertAlmostEqual(result[0]["mean_fwd"], 0.015, places=12)
        self.assertAlmostEqual(result[4]["mean_fwd"], 0.055, places=12)

    def test_dates_with_too_few_points_are_skipped(self):
        # 3 个点切不出 5 份；硬切会把全天的点塞进最后一组，制造假曲线。
        self.assertEqual(
            factor_ic.quantile_returns(
                _day("2024-01-31", [1, 2, 3], [0.01, 0.02, 0.03]), 5),
            [])

    def test_unusable_points_are_ignored(self):
        points = _day("2024-01-31", [1, 2, 3, 4, 5],
                      [0.01, 0.02, 0.03, 0.04, 0.05])
        points.append({"date": "2024-01-31", "code": "000006",
                       "score": 6.0, "fwd": None})
        result = factor_ic.quantile_returns(points, 5)
        self.assertEqual([row["n"] for row in result], [1, 1, 1, 1, 1])

    def test_quantile_count_below_one_raises(self):
        with self.assertRaises(ValueError):
            factor_ic.quantile_returns([], 0)


class FactorIcReportTest(unittest.TestCase):
    """报告是 ASCII 定宽表，行宽不得超过 100。"""

    def _report(self):
        points = _day("2024-01-31", [1, 2, 3, 4, 5],
                      [0.01, 0.02, 0.03, 0.04, 0.05])
        ic = factor_ic.cross_section_ic(points)
        quant = factor_ic.quantile_returns(points, 5)
        return factor_ic.format_report(ic, quant)

    def test_line_width_and_ascii(self):
        report = self._report()
        for line in report.splitlines():
            self.assertLessEqual(len(line), 100, line)
            line.encode("ascii")           # 非 ASCII 会抛 UnicodeEncodeError
        self.assertIn("IC report", report)
        self.assertIn("2024-01-31", report)
        self.assertIn("quantile forward returns", report)
        self.assertNotIn("None", report)

    def test_empty_report_is_ascii_and_finite(self):
        report = factor_ic.format_report({}, [])
        for line in report.splitlines():
            self.assertLessEqual(len(line), 100, line)
            line.encode("ascii")
        self.assertIn("(none)", report)
        self.assertNotIn("None", report)

    def test_none_metrics_render_as_dash(self):
        report = factor_ic.format_report(
            {"mean": None, "median": None, "std": None, "t": None,
             "n_months": 0, "n_points": 0, "ic_by_month": {}},
            [],
        )
        self.assertIn("mean", report)
        self.assertNotIn("nan", report.lower())


class FactorIcCliTest(unittest.TestCase):
    """CLI 契约：参数错误 rc 2；打桩 provider 下 rc 0、JSON 落盘。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.codes_path = os.path.join(self.tmp.name, "codes.txt")
        with open(self.codes_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("# comment line\n"
                     "000001\n"
                     "000002  # inline comment\n"
                     "\n"
                     "000003\n"
                     "000001\n")

    def _argv(self, *extra):
        return ["--codes-file", self.codes_path, *extra]

    def test_missing_codes_file_returns_2(self):
        rc, _out, err = _run_main([])
        self.assertEqual(rc, 2)
        self.assertIn("codes-file", err)

    def test_horizon_zero_returns_2(self):
        rc, _out, err = _run_main(self._argv("--horizon", "0"))
        self.assertEqual(rc, 2)
        self.assertIn("horizon", err)

    def test_quantiles_one_returns_2(self):
        rc, _out, err = _run_main(self._argv("--quantiles", "1"))
        self.assertEqual(rc, 2)
        self.assertIn("quantiles", err)

    def test_negative_limit_returns_2(self):
        rc, _out, err = _run_main(self._argv("--limit", "-1"))
        self.assertEqual(rc, 2)
        self.assertIn("limit", err)

    def test_bad_date_returns_2(self):
        rc, _out, err = _run_main(self._argv("--start", "2024-1-1"))
        self.assertEqual(rc, 2)
        self.assertIn("--start", err)

    def test_start_after_end_returns_2(self):
        rc, _out, err = _run_main(self._argv("--start", "2024-02-01",
                                            "--end", "2024-01-01"))
        self.assertEqual(rc, 2)
        self.assertIn("after", err)

    def test_missing_file_returns_2(self):
        rc, _out, err = _run_main(
            ["--codes-file", os.path.join(self.tmp.name, "nope.txt")])
        self.assertEqual(rc, 2)
        self.assertIn("cannot read", err)

    def test_help_returns_0_without_provider(self):
        with mock.patch("backend.scripts.factor_ic.load_market_data") as provider:
            rc, out, _err = _run_main(["--help"])
        self.assertEqual(rc, 0)
        self.assertIn("usage:", out)
        provider.assert_not_called()

    def test_stubbed_provider_returns_0(self):
        points = _day("2024-01-31", [1, 2, 3, 4, 5],
                      [0.01, 0.02, 0.03, 0.04, 0.05])
        json_path = os.path.join(self.tmp.name, "out", "ic.json")
        stub = {"month_ends": ["2024-01-31"], "points": points,
                "diagnostics": {"codes": 3}}
        with mock.patch("backend.scripts.factor_ic.load_market_data",
                               return_value=stub) as provider:
            rc, out, err = _run_main(
                self._argv("--limit", "2", "--json", json_path))

        self.assertEqual(rc, 0)
        self.assertIn("IC report", out)
        self.assertEqual(err, "")
        provider.assert_called_once()
        args = provider.call_args.args
        self.assertEqual(args[0], ["000001", "000002"])
        self.assertEqual(args[1], factor_ic.DEFAULT_START)
        self.assertEqual(args[2], factor_ic.DEFAULT_END)
        self.assertEqual(args[3], factor_ic.DEFAULT_HORIZON)

        with open(json_path, "r", encoding="utf-8") as fh:
            document = json.load(fh)
        self.assertEqual(document["ic"]["n_points"], 5)
        self.assertEqual(document["config"]["codes"], 2)
        self.assertEqual(document["month_ends"], ["2024-01-31"])
        self.assertEqual(len(document["quantiles"]), 5)

    def test_provider_error_returns_2(self):
        with mock.patch("backend.scripts.factor_ic.load_market_data",
                               side_effect=RuntimeError("boom")):
            rc, _out, err = _run_main(self._argv())
        self.assertEqual(rc, 2)
        self.assertIn("boom", err)
        self.assertNotIn("Traceback", err)

    def test_empty_points_returns_0_with_warning(self):
        with mock.patch("backend.scripts.factor_ic.load_market_data",
                               return_value={"points": []}):
            rc, out, err = _run_main(self._argv())
        self.assertEqual(rc, 0)
        self.assertIn("n_points", out)
        self.assertIn("no usable observations", err)

    def test_json_write_failure_returns_2(self):
        points = _day("2024-01-31", [1, 2, 3], [0.01, 0.02, 0.03])
        with mock.patch("backend.scripts.factor_ic.load_market_data",
                               return_value={"points": points}):
            with mock.patch("backend.scripts.factor_ic._write_json",
                            side_effect=OSError("disk full")):
                rc, _out, err = _run_main(
                    self._argv("--json",
                               os.path.join(self.tmp.name, "ic.json")))
        self.assertEqual(rc, 2)
        self.assertIn("disk full", err)


if __name__ == "__main__":
    unittest.main(verbosity=2)
