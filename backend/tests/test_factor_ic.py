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
import sys
import tempfile
import types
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


# ── 按标的类别分组（--group-by kind）────────────────────────────────────────

#: `--group-by none`（默认）的 JSON 顶层键，冻结在加分组之前的那一组。
FROZEN_NONE_TOP_LEVEL_KEYS = ["config", "diagnostics", "ic", "month_ends",
                              "quantiles"]
#: `kind` 模式只是在上面多一个 `groups`。
FROZEN_KIND_TOP_LEVEL_KEYS = ["config", "diagnostics", "groups", "ic",
                              "month_ends", "quantiles"]
#: `cross_section_ic()` 的返回键；分组里的 `ic` 也必须是这七个。
FROZEN_IC_KEYS = ["ic_by_month", "mean", "median", "n_months", "n_points",
                  "std", "t"]
FROZEN_CONFIG_KEYS = ["codes", "codes_file", "end", "horizon", "limit",
                      "quantiles", "start"]
FROZEN_GROUP_KEYS = ["ic", "n_months", "n_points", "name", "quantiles"]

#: 加分组之前跑出来的黄金报告（`--quantiles 2`，8 个点，两个观测月）。
#: `main()` 用 `print(report)` 输出，所以期望的 stdout 是它再加一个换行。
FROZEN_NONE_REPORT = """\
IC report: technical score vs forward return

summary
metric      value
--------  -------
mean      +1.0000
median    +1.0000
std       +0.0000
t               -
n_months        2
n_points        8

IC by month
month            ic
----------  -------
2024-01-31  +1.0000
2024-02-29  +1.0000

quantile forward returns (percent)
q  n    mean%  median%
-  -  -------  -------
1  4   +8.25%   +6.00%
2  4  +31.75%  +17.00%"""


def _pairs(date, rows):
    """一行一个 `(code, score, fwd)` 的观测点，用于需要真实代码的用例。"""
    return [
        {"date": date, "code": code, "score": score, "fwd": forward}
        for code, score, forward in rows
    ]


def _fake_kind_module(is_etf):
    """`backend.engine.instrument_kind` 的替身：单测绝不加载真引擎。"""
    module = types.ModuleType("backend.engine.instrument_kind")
    module.is_etf_code = is_etf
    return module


class FactorIcGroupingTest(unittest.TestCase):
    """分组纯函数：切点、固定顺序、组内独立算 IC、空组不丢。"""

    @staticmethod
    def _classify(code):
        """测试用判定器：51/15 开头算 ETF；只验证分组路径，不碰真前缀表。"""
        return "etf" if str(code)[:2] in ("51", "15") else "stock"

    def _group(self, points, n=3):
        """注入判定器后跑 `group_statistics()`，全程不 import 引擎。"""
        with mock.patch.object(factor_ic, "classify_code", self._classify):
            return factor_ic.group_statistics(points, n)

    @staticmethod
    def _six(month="2024-01-31"):
        """3 个 ETF + 3 个个股；两组 score 与 fwd 的相关性反号。"""
        return _pairs(month, [
            ("510300", 1.0, 0.01), ("510500", 2.0, 0.02),
            ("159915", 3.0, 0.03),
            ("600519", 1.0, 0.03), ("000001", 2.0, 0.02),
            ("300750", 3.0, 0.01),
        ])

    def test_kind_splits_three_etf_and_three_stock(self):
        etf_codes = {"510300", "510500", "159915"}
        fake = _fake_kind_module(lambda code: str(code) in etf_codes)
        with mock.patch.dict(sys.modules,
                             {"backend.engine.instrument_kind": fake}):
            buckets = factor_ic.split_by_kind(self._six())
        self.assertEqual(len(buckets["etf"]), 3)
        self.assertEqual(len(buckets["stock"]), 3)
        self.assertEqual(len(buckets["etf"]) + len(buckets["stock"]), 6)
        self.assertEqual({point["code"] for point in buckets["etf"]},
                         etf_codes)

    def test_classifier_is_called_once_per_point(self):
        with mock.patch.object(factor_ic, "classify_code",
                               return_value="stock") as classifier:
            buckets = factor_ic.split_by_kind(self._six())
        self.assertEqual(classifier.call_count, 6)
        self.assertEqual(len(buckets["stock"]), 6)
        self.assertEqual(buckets["etf"], [])

    def test_classify_code_delegates_to_instrument_kind(self):
        """判定只走仓库既有函数；假模块顶替，真引擎一次都不 import。"""
        seen = []

        def is_etf(code):
            seen.append(code)
            return str(code).startswith("51")

        fake = _fake_kind_module(is_etf)
        with mock.patch.dict(sys.modules,
                             {"backend.engine.instrument_kind": fake}):
            self.assertEqual(factor_ic.classify_code("510300"), "etf")
            self.assertEqual(factor_ic.classify_code("600519"), "stock")
        self.assertEqual(seen, ["510300", "600519"])

    def test_unknown_classification_falls_back_to_stock(self):
        with mock.patch.object(factor_ic, "classify_code",
                               return_value=None):
            buckets = factor_ic.split_by_kind(self._six())
        self.assertEqual(len(buckets["stock"]), 6)
        self.assertEqual(buckets["etf"], [])

    def test_non_dict_points_are_skipped(self):
        points = self._six() + ["junk", None, 42]
        classifier = mock.Mock(side_effect=self._classify)
        with mock.patch.object(factor_ic, "classify_code", classifier):
            buckets = factor_ic.split_by_kind(points)
        self.assertEqual(sum(len(value) for value in buckets.values()), 6)
        self.assertEqual(classifier.call_count, 6)

    def test_group_order_is_etf_then_stock(self):
        groups = self._group(self._six())
        self.assertEqual([group["name"] for group in groups],
                         ["etf", "stock"])
        for group in groups:
            self.assertEqual(sorted(group), FROZEN_GROUP_KEYS)

    def test_each_group_gets_its_own_monthly_ic(self):
        points = self._six("2024-01-31") + self._six("2024-02-29")
        etf, stock = self._group(points)
        self.assertEqual(etf["n_points"], 6)
        self.assertEqual(stock["n_points"], 6)
        self.assertEqual(etf["n_months"], 2)
        self.assertEqual(stock["n_months"], 2)
        self.assertAlmostEqual(etf["ic"]["mean"], 1.0, places=12)
        self.assertAlmostEqual(stock["ic"]["mean"], -1.0, places=12)
        # 每组仍然按「月内横截面」算：两个月各一个 IC，不是混起来一个。
        self.assertEqual(sorted(etf["ic"]["ic_by_month"]),
                         ["2024-01-31", "2024-02-29"])
        # 混在一起算正负抵消成 0 —— 这正是必须分组算的理由。
        pooled = factor_ic.cross_section_ic(points)
        self.assertAlmostEqual(pooled["mean"], 0.0, places=12)

    def test_each_group_gets_its_own_quantiles(self):
        points = []
        for month in ("2024-01-31", "2024-02-29"):
            points += _pairs(month, [
                ("510300", 1.0, 0.01), ("510500", 2.0, 0.02),
                ("159915", 3.0, 0.03), ("510600", 4.0, 0.04),
                ("600519", 1.0, 0.04), ("600520", 2.0, 0.03),
                ("601398", 3.0, 0.02), ("000001", 4.0, 0.01),
            ])
        etf, stock = self._group(points, n=2)
        self.assertEqual([row["quantile"] for row in etf["quantiles"]], [1, 2])
        self.assertEqual([row["n"] for row in etf["quantiles"]], [4, 4])
        self.assertGreater(etf["quantiles"][1]["mean_fwd"],
                           etf["quantiles"][0]["mean_fwd"])
        self.assertLess(stock["quantiles"][1]["mean_fwd"],
                        stock["quantiles"][0]["mean_fwd"])

    def test_empty_group_is_kept_with_zero_points(self):
        points = _pairs("2024-01-31", [("600519", 1.0, 0.01),
                                       ("000001", 2.0, 0.02),
                                       ("601398", 3.0, 0.03)])
        etf, stock = self._group(points, n=2)
        self.assertEqual(etf["name"], "etf")
        self.assertEqual(etf["n_points"], 0)
        self.assertEqual(etf["n_months"], 0)
        self.assertIsNone(etf["ic"]["mean"])
        self.assertIsNone(etf["ic"]["median"])
        self.assertIsNone(etf["ic"]["std"])
        self.assertIsNone(etf["ic"]["t"])
        self.assertEqual(etf["ic"]["ic_by_month"], {})
        self.assertEqual(etf["quantiles"], [])
        self.assertEqual(stock["n_points"], 3)


class FactorIcGroupReportTest(unittest.TestCase):
    """分组报告：空组/单月要打 `n/a`，ASCII 定宽，不能静默丢组。"""

    def test_empty_group_reports_na(self):
        report = factor_ic.format_group_report(
            "etf", factor_ic.cross_section_ic([]), [])
        self.assertIn("group: etf", report)
        self.assertIn("n/a: too few observations", report)
        self.assertIn("n_points", report)
        self.assertNotIn("None", report)
        self.assertNotIn("nan", report.lower())
        for line in report.splitlines():
            self.assertLessEqual(len(line), 100, line)
            line.encode("ascii")

    def test_single_month_group_keeps_mean_but_marks_na(self):
        points = _day("2024-01-31", [1, 2, 3], [0.01, 0.02, 0.03])
        report = factor_ic.format_group_report(
            "stock", factor_ic.cross_section_ic(points), [])
        self.assertIn("n/a: too few observations", report)
        # 单月的 mean 算得出来：`n/a` 标的是「样本不足」，不是抹掉读数。
        self.assertIn("+1.0000", report)

    def test_two_month_group_has_no_na_banner(self):
        points = _day("2024-01-31", [1, 2, 3], [0.01, 0.02, 0.03])
        points += _day("2024-02-29", [1, 2, 3], [0.01, 0.02, 0.03])
        report = factor_ic.format_group_report(
            "etf", factor_ic.cross_section_ic(points), [])
        self.assertNotIn("n/a: too few observations", report)
        self.assertIn("+1.0000", report)

    def test_report_tolerates_unknown_shapes(self):
        report = factor_ic.format_group_report("stock", {}, [None, "junk"])
        self.assertIn("group: stock", report)
        self.assertIn("(none)", report)


class FactorIcGroupCliTest(unittest.TestCase):
    """CLI 契约：none 逐字节不变、kind 的 groups 结构与顺序、bogus → rc 2。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.codes_path = os.path.join(self.tmp.name, "codes.txt")
        with open(self.codes_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("510300\n510500\n600519\n000001\n")

    def _argv(self, *extra):
        return ["--codes-file", self.codes_path, *extra]

    @staticmethod
    def _classify(code):
        return "etf" if str(code)[:2] in ("51", "15") else "stock"

    @staticmethod
    def _frozen_points():
        """与 `FROZEN_NONE_REPORT` 同一份输入：4 个代码 × 2 个月。"""
        codes = ["510300", "510500", "600519", "000001"]
        points = []
        for month, forwards in (("2024-01-31", [0.01, 0.02, 0.03, 0.04]),
                                ("2024-02-29", [0.10, 0.20, 0.30, 0.90])):
            for code, score, forward in zip(codes, [1.0, 2.0, 3.0, 4.0],
                                            forwards):
                points.append({"date": month, "code": code,
                               "score": score, "fwd": forward})
        return points

    def test_none_mode_report_matches_frozen_baseline(self):
        """黄金文本：加分组之前跑出来的报告，逐字节不许变。"""
        with mock.patch("backend.scripts.factor_ic.load_market_data",
                        return_value={"points": self._frozen_points()}):
            rc, out, err = _run_main(self._argv("--quantiles", "2"))
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertEqual(out, FROZEN_NONE_REPORT + "\n")

    def test_none_mode_json_keys_are_frozen(self):
        json_path = os.path.join(self.tmp.name, "none.json")
        with mock.patch("backend.scripts.factor_ic.load_market_data",
                        return_value={"points": self._frozen_points()}):
            rc, out, err = _run_main(
                self._argv("--quantiles", "2", "--json", json_path))
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertNotIn("group:", out)
        with open(json_path, encoding="utf-8") as fh:
            document = json.load(fh)
        self.assertEqual(sorted(document), FROZEN_NONE_TOP_LEVEL_KEYS)
        self.assertEqual(sorted(document["ic"]), FROZEN_IC_KEYS)
        self.assertEqual(sorted(document["config"]), FROZEN_CONFIG_KEYS)
        self.assertNotIn("groups", document)
        self.assertEqual(document["ic"], {
            "ic_by_month": {"2024-01-31": 1.0, "2024-02-29": 1.0},
            "mean": 1.0,
            "median": 1.0,
            "std": 0.0,
            "t": None,
            "n_months": 2,
            "n_points": 8,
        })

    def test_explicit_group_by_none_is_byte_identical_to_default(self):
        first = os.path.join(self.tmp.name, "default.json")
        second = os.path.join(self.tmp.name, "explicit.json")
        stub = {"points": self._frozen_points()}
        with mock.patch("backend.scripts.factor_ic.load_market_data",
                        return_value=stub):
            rc_a, out_a, err_a = _run_main(
                self._argv("--quantiles", "2", "--json", first))
            rc_b, out_b, err_b = _run_main(
                self._argv("--group-by", "none", "--quantiles", "2",
                           "--json", second))
        self.assertEqual((rc_a, rc_b), (0, 0))
        self.assertEqual(out_a, out_b)
        self.assertEqual(err_a, err_b)
        with open(first, "rb") as handle_a, open(second, "rb") as handle_b:
            self.assertEqual(handle_a.read(), handle_b.read())

    def test_kind_mode_json_has_groups_in_fixed_order(self):
        json_path = os.path.join(self.tmp.name, "kind.json")
        classifier = mock.Mock(side_effect=self._classify)
        with mock.patch("backend.scripts.factor_ic.load_market_data",
                        return_value={"points": self._frozen_points()}):
            with mock.patch("backend.scripts.factor_ic.classify_code",
                            classifier):
                rc, out, err = _run_main(self._argv(
                    "--quantiles", "2", "--group-by", "kind",
                    "--json", json_path))
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        # 每个点判定一次：8 个点，不能重复判定、也不能漏判。
        self.assertEqual(classifier.call_count, 8)
        self.assertIn("group: etf", out)
        self.assertIn("group: stock", out)
        # 总体先打，小组按 etf、stock 依次跟在后面。
        self.assertLess(out.index("IC report"), out.index("group: etf"))
        self.assertLess(out.index("group: etf"), out.index("group: stock"))
        with open(json_path, encoding="utf-8") as fh:
            document = json.load(fh)
        self.assertEqual(sorted(document), FROZEN_KIND_TOP_LEVEL_KEYS)
        groups = document["groups"]
        self.assertEqual([group["name"] for group in groups],
                         ["etf", "stock"])
        for group in groups:
            self.assertEqual(sorted(group), FROZEN_GROUP_KEYS)
            self.assertEqual(sorted(group["ic"]), FROZEN_IC_KEYS)
            self.assertEqual(group["n_points"], group["ic"]["n_points"])
            self.assertEqual(group["n_months"], group["ic"]["n_months"])
        self.assertEqual([group["n_points"] for group in groups], [4, 4])
        self.assertEqual(document["ic"]["n_points"], 8)

    def test_empty_group_appears_in_report_and_json(self):
        json_path = os.path.join(self.tmp.name, "empty_group.json")
        points = _pairs("2024-01-31", [("600519", 1.0, 0.01),
                                       ("000001", 2.0, 0.02),
                                       ("601398", 3.0, 0.03)])
        with mock.patch("backend.scripts.factor_ic.load_market_data",
                        return_value={"points": points}):
            with mock.patch("backend.scripts.factor_ic.classify_code",
                            self._classify):
                rc, out, err = _run_main(
                    self._argv("--group-by", "kind", "--json", json_path))
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertIn("group: etf", out)
        self.assertIn("group: stock", out)
        self.assertIn("n/a", out)
        with open(json_path, encoding="utf-8") as fh:
            document = json.load(fh)
        etf = document["groups"][0]
        self.assertEqual(etf["name"], "etf")
        self.assertEqual(etf["n_points"], 0)
        self.assertEqual(etf["n_months"], 0)
        self.assertIsNone(etf["ic"]["mean"])
        self.assertEqual(etf["quantiles"], [])
        self.assertEqual(document["groups"][1]["n_points"], 3)
        for line in out.splitlines():
            self.assertLessEqual(len(line), 100, line)
            line.encode("ascii")

    def test_kind_mode_with_no_points_prints_both_groups(self):
        with mock.patch("backend.scripts.factor_ic.load_market_data",
                        return_value={"points": []}):
            with mock.patch("backend.scripts.factor_ic.classify_code",
                            self._classify):
                rc, out, err = _run_main(self._argv("--group-by", "kind"))
        self.assertEqual(rc, 0)
        self.assertIn("no usable observations", err)
        self.assertIn("group: etf", out)
        self.assertIn("group: stock", out)
        self.assertEqual(out.count("n/a: too few observations"), 2)

    def test_group_by_bogus_returns_2(self):
        with mock.patch("backend.scripts.factor_ic.load_market_data") as provider:
            rc, _out, err = _run_main(self._argv("--group-by", "bogus"))
        self.assertEqual(rc, 2)
        self.assertIn("bogus", err)
        provider.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
