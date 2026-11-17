"""``backend.scripts.shadow_benchmark`` 的单测。

覆盖两层：纯函数只吃显式输入（不连库、不读文件），``main`` 的取数、抽样、
参数错误和输出确定性。所有外部依赖都在模块级 ``load_*`` / ``simulate`` 上打桩，
因此本文件不需要 Mongo、行情库或服务器上的 basket 文件。
"""
import contextlib
import io
import json
import os
import random
import tempfile
import unittest
from unittest import mock

from backend.scripts import shadow_benchmark as sb

DATES = ["2026-08-19", "2026-08-20", "2026-08-21"]
POOL = [f"{index:06d}" for index in range(20)]


def _equity_flat() -> list[dict]:
    """一段总资产不变的账本，现行规则收益为 0。"""
    return [
        {
            "record_date": day,
            "total_assets": 5600.0,
            "available_cash": 5600.0,
            "market_value": 0.0,
            "holdings_count": 0,
        }
        for day in DATES
    ]


def _prices(codes, start, end):
    """给每只代码三条正价格；主流程只关心键是否存在。"""
    return {code: [10.0, 10.5, 11.0] for code in codes}


def _sim_ok(*args, **kwargs):
    """默认的 simulate 桩：每只篮子都赚 1%。"""
    return {"ret": 1.0, "dd": 2.0}


def _patch_all(
    case,
    *,
    dates=DATES,
    pool=POOL,
    prices=None,
    equity=None,
    sim=None,
    patch_pool=True,
):
    """把四个 load_* 与 simulate 全部打桩，返回各 mock。"""
    stack = contextlib.ExitStack()
    case.addCleanup(stack.close)
    mocks = {
        "dates": stack.enter_context(
            mock.patch.object(sb, "load_trading_dates", return_value=dates)
        ),
        "equity": stack.enter_context(
            mock.patch.object(
                sb, "load_equity", return_value=equity or _equity_flat()
            )
        ),
        "pool": None,
        "prices": stack.enter_context(
            mock.patch.object(sb, "load_prices", side_effect=prices or _prices)
        ),
        "simulate": stack.enter_context(
            mock.patch.object(sb, "simulate", side_effect=sim or _sim_ok)
        ),
    }
    if patch_pool:
        mocks["pool"] = stack.enter_context(
            mock.patch.object(sb, "load_pool", return_value=pool)
        )
    return mocks


def _run_main(argv):
    """跑一次 main，捕获 stdout/stderr。"""
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = sb.main(argv)
    return rc, out.getvalue(), err.getvalue()


class ShadowBenchWindowDatesTest(unittest.TestCase):
    """``window_dates``：全取、截断、空与非正天数。"""

    def test_keeps_all_when_days_exceeds_length(self):
        self.assertEqual(sb.window_dates(["a", "b"], 5), ["a", "b"])

    def test_keeps_last_days(self):
        self.assertEqual(sb.window_dates(["a", "b", "c"], 2), ["b", "c"])

    def test_empty_rows_returns_empty(self):
        self.assertEqual(sb.window_dates([], 3), [])

    def test_nonpositive_days_returns_empty(self):
        self.assertEqual(sb.window_dates(["a", "b"], 0), [])


class ShadowBenchStrategyReturnTest(unittest.TestCase):
    """``strategy_return``：正常、空、单行、首值 0、非数值。"""

    def test_normal_history(self):
        rows = [
            {"record_date": DATES[0], "total_assets": 100.0},
            {"record_date": DATES[1], "total_assets": 110.0},
        ]
        self.assertEqual(sb.strategy_return(rows), (10.0, "equity-history"))

    def test_empty_rows_is_cash(self):
        self.assertEqual(sb.strategy_return([]), (0.0, "cash-only"))

    def test_single_row_is_cash(self):
        rows = [{"record_date": DATES[0], "total_assets": 100.0}]
        self.assertEqual(sb.strategy_return(rows), (0.0, "cash-only"))

    def test_zero_first_value_is_cash(self):
        rows = [
            {"record_date": DATES[0], "total_assets": 0.0},
            {"record_date": DATES[1], "total_assets": 110.0},
        ]
        self.assertEqual(sb.strategy_return(rows), (0.0, "cash-only"))

    def test_non_numeric_value_is_cash(self):
        rows = [
            {"record_date": DATES[0], "total_assets": "N/A"},
            {"record_date": DATES[1], "total_assets": 110.0},
        ]
        self.assertEqual(sb.strategy_return(rows), (0.0, "cash-only"))

    def test_return_is_rounded_to_two_decimals(self):
        rows = [
            {"record_date": DATES[0], "total_assets": 100.0},
            {"record_date": DATES[1], "total_assets": 103.333},
        ]
        self.assertEqual(sb.strategy_return(rows), (3.33, "equity-history"))


class ShadowBenchBasketStatsTest(unittest.TestCase):
    """``basket_stats``：坏项过滤、空、统计量与四舍五入。"""

    def test_mixed_none_and_bad_items_keep_only_valid(self):
        stats = sb.basket_stats([
            None,
            {"ret": 1.0, "dd": 2.0},
            "junk",
            {"ret": "bad", "dd": 9.0},
        ])
        self.assertEqual(stats["n"], 1)
        self.assertEqual(stats["mean"], 1.0)
        self.assertEqual(stats["min"], 1.0)
        self.assertEqual(stats["max"], 1.0)
        self.assertEqual(stats["per_basket"], [{"ret": 1.0, "dd": 2.0}])

    def test_empty_batch_has_none_statistics(self):
        stats = sb.basket_stats([])
        self.assertEqual(stats["n"], 0)
        self.assertIsNone(stats["mean"])
        self.assertIsNone(stats["min"])
        self.assertIsNone(stats["max"])
        self.assertEqual(stats["per_basket"], [])

    def test_statistics_are_rounded(self):
        stats = sb.basket_stats([
            {"ret": 1.234, "dd": 5.678},
            {"ret": 1.236, "dd": 4.444},
            {"ret": 1.238, "dd": 3.333},
        ])
        self.assertEqual(stats["n"], 3)
        self.assertEqual(stats["mean"], 1.24)
        self.assertEqual(stats["min"], 1.23)
        self.assertEqual(stats["max"], 1.24)
        self.assertEqual(
            [item["ret"] for item in stats["per_basket"]],
            [1.23, 1.24, 1.24],
        )
        self.assertEqual(stats["per_basket"][0]["dd"], 5.68)

    def test_given_r1_to_r5_mean_is_minus_8_51(self):
        stats = sb.basket_stats([
            {"ret": ret, "dd": 1.0}
            for ret in (-2.69, -4.10, -18.34, -9.25, -8.15)
        ])
        self.assertEqual(stats["n"], 5)
        self.assertEqual(stats["mean"], -8.51)
        self.assertEqual(stats["min"], -18.34)
        self.assertEqual(stats["max"], -2.69)


class ShadowBenchBuildReportTest(unittest.TestCase):
    """``build_report``：excess 正负、None 传播、固定键集合。"""

    @staticmethod
    def _basket(mean):
        return {
            "n": 0 if mean is None else 5,
            "mean": mean,
            "min": None if mean is None else -18.34,
            "max": None if mean is None else -2.69,
            "per_basket": [],
        }

    def test_positive_excess(self):
        report = sb.build_report(
            start=DATES[0],
            end=DATES[-1],
            strategy_ret=0.0,
            strategy_source="equity-history",
            basket=self._basket(-8.51),
            invest=0.65,
            seeds=(101, 102),
        )
        self.assertEqual(report["excess"], 8.51)
        self.assertEqual(report["strategy_ret"], 0.0)
        self.assertEqual(report["n_baskets"], 5)

    def test_negative_excess(self):
        report = sb.build_report(
            start=DATES[0],
            end=DATES[-1],
            strategy_ret=-5.0,
            strategy_source="equity-history",
            basket=self._basket(2.0),
            invest=0.65,
            seeds=(101,),
        )
        self.assertEqual(report["excess"], -7.0)

    def test_none_mean_gives_none_excess_and_bounds(self):
        report = sb.build_report(
            start=DATES[0],
            end=DATES[-1],
            strategy_ret=0.0,
            strategy_source="cash-only",
            basket=self._basket(None),
            invest=0.65,
            seeds=(),
        )
        self.assertIsNone(report["excess"])
        self.assertIsNone(report["basket_mean"])
        self.assertIsNone(report["basket_min"])
        self.assertIsNone(report["basket_max"])
        self.assertEqual(report["n_baskets"], 0)

    def test_key_set_is_fixed(self):
        report = sb.build_report(
            start=DATES[0],
            end=DATES[-1],
            strategy_ret=0.0,
            strategy_source="cash-only",
            basket=self._basket(None),
            invest=0.65,
            seeds=(101,),
        )
        self.assertEqual(
            set(report),
            {
                "start", "end", "strategy_ret", "strategy_source",
                "basket_mean", "basket_min", "basket_max", "n_baskets",
                "invest", "seeds", "excess",
            },
        )


class ShadowBenchFormatLineTest(unittest.TestCase):
    """``format_line``：逐字符格式与缺字段降级。"""

    def _report(self, **overrides):
        report = {
            "start": "2026-08-19",
            "end": "2026-11-16",
            "days": 58,
            "strategy_ret": 0.0,
            "strategy_source": "cash-only",
            "basket_mean": -8.51,
            "basket_min": -18.34,
            "basket_max": -2.69,
            "n_baskets": 5,
            "invest": 0.65,
            "seeds": [101, 102, 103, 104, 105],
            "excess": 8.51,
        }
        report.update(overrides)
        return report

    def test_exact_line_matches_required_format(self):
        expected = (
            "影子：近58交易日 被动篮子-8.5%（5只×5次抽签，区间-18.3%~-2.7%/65%仓位）"
            "｜现行规则+0.0%｜超额+8.5pp"
        )
        self.assertEqual(sb.format_line(self._report()), expected)

    def test_single_basket_omits_range(self):
        report = self._report(n_baskets=1, seeds=[101])
        self.assertNotIn("区间", sb.format_line(report))

    def test_none_mean_returns_empty(self):
        self.assertEqual(
            sb.format_line(self._report(basket_mean=None, excess=None)), ""
        )

    def test_missing_days_returns_empty(self):
        report = self._report()
        del report["days"]
        self.assertEqual(sb.format_line(report), "")

    def test_missing_excess_returns_empty(self):
        report = self._report()
        del report["excess"]
        self.assertEqual(sb.format_line(report), "")


class ShadowBenchMainTest(unittest.TestCase):
    """``main``：抽样、可复现、参数错误、dry-run、异常篮子。"""

    def test_pool_sampling_is_reproducible(self):
        calls = []

        def fake_sim(prices, dates, cash, **kwargs):
            calls.append(set(prices))
            return {"ret": 1.0, "dd": 2.0}

        _patch_all(self, sim=fake_sim)
        rc1, out1, _ = _run_main(
            ["--days", "3", "--seeds", "101,102", "--json"]
        )
        rc2, out2, _ = _run_main(
            ["--days", "3", "--seeds", "101,102", "--json"]
        )
        self.assertEqual((rc1, rc2), (0, 0))
        self.assertEqual(out1, out2)
        expected = [
            set(random.Random(seed).sample(sorted(POOL), 5))
            for seed in (101, 102)
        ]
        self.assertEqual(calls[:2], expected)
        self.assertEqual(calls[2:], expected)
        report = json.loads(out1)
        self.assertEqual(report["n_baskets"], 2)
        self.assertEqual(report["days"], 3)
        self.assertEqual(report["seeds"], [101, 102])

    def test_different_seeds_pick_different_codes(self):
        calls = []

        def fake_sim(prices, dates, cash, **kwargs):
            calls.append(set(prices))
            return {"ret": 1.0, "dd": 2.0}

        _patch_all(self, sim=fake_sim)
        self.assertEqual(_run_main(["--days", "3", "--seeds", "101"])[0], 0)
        self.assertEqual(_run_main(["--days", "3", "--seeds", "102"])[0], 0)
        self.assertNotEqual(calls[0], calls[1])

    def test_invest_zero_returns_rc2_without_loading(self):
        mocks = _patch_all(self)
        rc, _, err = _run_main(["--invest", "0", "--days", "3"])
        self.assertEqual(rc, 2)
        self.assertIn("--invest", err)
        mocks["dates"].assert_not_called()

    def test_bad_seeds_returns_rc2_without_loading(self):
        mocks = _patch_all(self)
        rc, _, err = _run_main(["--seeds", "a", "--days", "3"])
        self.assertEqual(rc, 2)
        self.assertIn("--seeds", err)
        mocks["dates"].assert_not_called()

    def test_missing_pool_returns_rc2(self):
        mocks = _patch_all(self, patch_pool=False)
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "no_such_pool.txt")
            rc, _, err = _run_main(["--pool", missing, "--days", "3"])
        self.assertEqual(rc, 2)
        self.assertIn("池文件", err)
        mocks["dates"].assert_not_called()
        mocks["prices"].assert_not_called()

    def test_dry_run_does_not_write_out_file(self):
        _patch_all(self)
        with tempfile.TemporaryDirectory() as tmp:
            out_path = os.path.join(tmp, "shadow.json")
            rc, output, _ = _run_main([
                "--days", "3", "--json", "--out", out_path, "--dry-run",
            ])
            self.assertEqual(rc, 0)
            self.assertFalse(os.path.exists(out_path))
        self.assertEqual(json.loads(output)["days"], 3)

    def test_json_output_is_byte_identical_across_runs(self):
        _patch_all(self)
        _, first, _ = _run_main(["--days", "3", "--seeds", "101", "--json"])
        _, second, _ = _run_main(["--days", "3", "--seeds", "101", "--json"])
        self.assertEqual(first.encode("utf-8"), second.encode("utf-8"))
        self.assertTrue(first.endswith("\n"))

    def test_one_bad_basket_is_skipped_with_rc0(self):
        calls = []

        def fake_sim(prices, dates, cash, **kwargs):
            calls.append(set(prices))
            if len(calls) == 1:
                raise RuntimeError("boom")
            return {"ret": 2.5, "dd": 1.0}

        _patch_all(self, sim=fake_sim)
        rc, output, err = _run_main(
            ["--days", "3", "--seeds", "101,102", "--json"]
        )
        self.assertEqual(rc, 0)
        report = json.loads(output)
        self.assertEqual(report["n_baskets"], 1)
        self.assertEqual(report["errors"], 1)
        self.assertEqual(report["basket_mean"], 2.5)
        self.assertIn("boom", err)

    def test_codes_file_mode_uses_each_file_as_one_basket(self):
        calls = []

        def fake_sim(prices, dates, cash, **kwargs):
            calls.append(set(prices))
            return {"ret": 1.0, "dd": 2.0}

        _patch_all(self, sim=fake_sim, patch_pool=False)
        with tempfile.TemporaryDirectory() as tmp:
            first = os.path.join(tmp, "one.txt")
            second = os.path.join(tmp, "two.txt")
            with open(first, "w", encoding="utf-8") as handle:
                handle.write("000001\n000002\n")
            with open(second, "w", encoding="utf-8") as handle:
                handle.write("000003\n")
            rc, output, _ = _run_main([
                "--days", "3", "--codes-file", first,
                "--codes-file", second, "--json",
            ])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(output)["n_baskets"], 2)
        self.assertEqual(calls, [{"000001", "000002"}, {"000003"}])

    def test_out_file_matches_stdout_when_not_dry_run(self):
        _patch_all(self)
        with tempfile.TemporaryDirectory() as tmp:
            out_path = os.path.join(tmp, "shadow.json")
            rc, output, _ = _run_main([
                "--days", "3", "--json", "--out", out_path,
            ])
            self.assertEqual(rc, 0)
            with open(out_path, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), output)


class ShadowBenchShadowLineTest(unittest.TestCase):
    """``shadow_line``：日报静默入口，绝不打印、失败返回空串。"""

    def test_returns_exact_line_without_printing(self):
        _patch_all(self)
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            line = sb.shadow_line(days=3)
        self.assertEqual(
            line,
            "影子：近3交易日 被动篮子+1.0%（5只×5次抽签，区间+1.0%~+1.0%/65%仓位）"
            "｜现行规则+0.0%｜超额-1.0pp",
        )
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "")

    def test_failure_returns_empty_string(self):
        with (
            mock.patch.object(sb, "load_pool", return_value=POOL),
            mock.patch.object(
                sb, "load_trading_dates", side_effect=RuntimeError("down")
            ),
        ):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                line = sb.shadow_line(days=3)
        self.assertEqual(line, "")
        self.assertEqual(out.getvalue(), "")

    def test_build_line_is_an_alias(self):
        self.assertIs(sb.build_line, sb.shadow_line)


class ShadowBenchPurityTest(unittest.TestCase):
    """纯函数不得触碰任何 ``load_*``。"""

    def test_pure_functions_never_call_loaders(self):
        report = {
            "start": DATES[0],
            "end": DATES[-1],
            "days": 3,
            "strategy_ret": 0.0,
            "strategy_source": "cash-only",
            "basket_mean": 1.0,
            "basket_min": 1.0,
            "basket_max": 1.0,
            "n_baskets": 1,
            "invest": 0.65,
            "seeds": [101],
            "excess": -1.0,
        }
        with (
            mock.patch.object(sb, "load_pool") as load_pool,
            mock.patch.object(sb, "load_prices") as load_prices,
            mock.patch.object(sb, "load_equity") as load_equity,
            mock.patch.object(sb, "load_trading_dates") as load_dates,
        ):
            sb.window_dates(DATES, 2)
            sb.strategy_return(_equity_flat())
            sb.basket_stats([{"ret": 1.0, "dd": 1.0}])
            built = sb.build_report(
                start=DATES[0],
                end=DATES[-1],
                strategy_ret=0.0,
                strategy_source="cash-only",
                basket={"n": 1, "mean": 1.0, "min": 1.0, "max": 1.0},
                invest=0.65,
                seeds=(101,),
            )
            built["days"] = 3
            sb.format_line(report)
            for loader in (load_pool, load_prices, load_equity, load_dates):
                loader.assert_not_called()


if __name__ == "__main__":
    unittest.main()
