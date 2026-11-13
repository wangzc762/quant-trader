"""`basket_replay` 的单测：整手取整、余数分配、回放、报表与 CLI。

全部纯打桩：不 import pandas、不连 Mongo、不读真实行情。CLI 用例只替换
`_load_prices` / `_load_calendar` / `_theoretical` 三个数据入口。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from backend.scripts import basket_replay as br


def _cost(allocation: dict[str, int], prices: dict[str, float]) -> float:
    """按给定价格算持仓市值（用于验证现金守恒）。"""
    return sum(quantity * prices[code]
               for code, quantity in allocation.items())


class LotQtyTest(unittest.TestCase):
    """`lot_qty`：正常、预算不足、非法输入。"""

    def test_whole_lots(self):
        self.assertEqual(br.lot_qty(1000.0, 3.0), 300)
        self.assertEqual(br.lot_qty(300.0, 3.0), 100)
        self.assertEqual(br.lot_qty(1000.0, 2.5), 400)
        # 手数可配置：150 元一手时 1000 元买 6 手。
        self.assertEqual(br.lot_qty(1000.0, 3.0, lot=50), 300)

    def test_budget_below_one_lot(self):
        self.assertEqual(br.lot_qty(299.99, 3.0), 0)
        self.assertEqual(br.lot_qty(0.0, 3.0), 0)
        self.assertEqual(br.lot_qty(-100.0, 3.0), 0)

    def test_invalid_budget_and_price(self):
        cases = [
            (float("nan"), 3.0),
            (float("inf"), 3.0),
            (1000.0, float("nan")),
            (1000.0, float("inf")),
            (1000.0, 0.0),
            (1000.0, -3.0),
            (None, 3.0),
            (1000.0, None),
        ]
        for budget, price in cases:
            with self.subTest(budget=budget, price=price):
                self.assertEqual(br.lot_qty(budget, price), 0)

    def test_invalid_lot(self):
        for lot in (0, -100, None, float("inf")):
            with self.subTest(lot=lot):
                self.assertEqual(br.lot_qty(1000.0, 3.0, lot=lot), 0)

    def test_underflowing_unit_price_does_not_crash(self):
        # price * lot 下溢成 0 时不能触发 ZeroDivisionError。
        self.assertEqual(br.lot_qty(1e9, 1e-320), 0)

    def test_low_priced_etf_buys_many_lots(self):
        # 0.3 元的 ETF：5600 元买 18600 股（186 手）。
        self.assertEqual(br.lot_qty(5600.0, 0.3), 18600)


class AllocateTest(unittest.TestCase):
    """`allocate`：等权、余数再分配、max_names 与现金守恒。"""

    PRICES = {"a": 3.0, "b": 3.0, "c": 3.0}

    def test_equal_split_three_names(self):
        # 1000 / 3 = 333.33 → 每只 100 股（300 元），共 900 元。
        # 余 100 元不足一手（300 元），因此不再成交。
        allocation = br.allocate(1000.0, self.PRICES)
        self.assertEqual(allocation, {"a": 100, "b": 100, "c": 100})
        self.assertAlmostEqual(_cost(allocation, self.PRICES), 900.0)
        self.assertAlmostEqual(1000.0 - _cost(allocation, self.PRICES), 100.0)

    def test_leftover_buys_extra_lot(self):
        # 同样 3 只 3 元，1200 元：首轮每只 100 股（900 元），
        # 余 300 元正好再买 1 手；按代码序补给出 a。
        allocation = br.allocate(1200.0, self.PRICES)
        self.assertEqual(allocation, {"a": 200, "b": 100, "c": 100})
        self.assertAlmostEqual(_cost(allocation, self.PRICES), 1200.0)

    def test_leftover_100_buys_extra_lot_at_unit_price(self):
        # 题目故事里的「剩 100 元再买 1 手」需要一手 = 100 元；3 元股
        # 一手是 300 元，100 元买不到。这里用 1 元股复现该余数分支。
        prices = {"a": 1.0, "b": 1.0, "c": 1.0}
        allocation = br.allocate(1000.0, prices)
        self.assertEqual(allocation, {"a": 400, "b": 300, "c": 300})
        self.assertAlmostEqual(_cost(allocation, prices), 1000.0)

    def test_leftover_tops_up_zero_lot_names_first(self):
        # 4 只 3 元、1000 元：等权预算 250 元买不起一手，余数逐只补；
        # 三只各补到 100 股后只剩 100 元，第四只仍是 0。
        prices = {"a": 3.0, "b": 3.0, "c": 3.0, "d": 3.0}
        allocation = br.allocate(1000.0, prices)
        self.assertEqual(allocation, {"a": 100, "b": 100, "c": 100, "d": 0})
        self.assertAlmostEqual(_cost(allocation, prices), 900.0)

    def test_max_names_uses_sorted_prefix(self):
        # 字典顺序是 c/b/a，按代码排序后只取 a、b；n=2，预算 300 元/只。
        allocation = br.allocate(
            600.0, {"c": 3.0, "b": 3.0, "a": 3.0}, max_names=2)
        self.assertEqual(allocation, {"a": 100, "b": 100})
        self.assertNotIn("c", allocation)

    def test_invalid_prices_are_ignored(self):
        allocation = br.allocate(1000.0, {
            "a": 0.0, "b": -3.0, "c": float("nan"), "d": 3.0,
        })
        self.assertEqual(allocation, {"d": 300})

    def test_empty_and_nonpositive_cash(self):
        self.assertEqual(br.allocate(1000.0, {}), {})
        self.assertEqual(br.allocate(0.0, self.PRICES), {})
        self.assertEqual(br.allocate(-1.0, self.PRICES), {})
        self.assertEqual(br.allocate(float("nan"), self.PRICES), {})
        self.assertEqual(br.allocate(1000.0, {"a": None}), {})

    def test_max_names_zero_or_negative_returns_empty(self):
        self.assertEqual(br.allocate(1000.0, self.PRICES, max_names=0), {})
        self.assertEqual(br.allocate(1000.0, self.PRICES, max_names=-2), {})

    def test_nothing_affordable_returns_zero_quantities(self):
        # 现金 100 元，3 元股一手 300 元：必须立刻停下，不能死循环。
        allocation = br.allocate(100.0, self.PRICES)
        self.assertEqual(allocation, {"a": 0, "b": 0, "c": 0})

    def test_lot_parameter_is_respected(self):
        allocation = br.allocate(1000.0, {"a": 3.0}, lot=50)
        self.assertEqual(allocation, {"a": 300})

    def test_cash_never_overspent(self):
        for cash in (1.0, 100.0, 299.99, 300.0, 999.0, 1000.0,
                     1200.0, 5600.0):
            with self.subTest(cash=cash):
                allocation = br.allocate(cash, self.PRICES)
                self.assertLessEqual(_cost(allocation, self.PRICES),
                                     cash + 1e-9)

    def test_zero_quantity_keys_are_kept_for_considered_codes(self):
        # 参与分配（价格有效、未被 max_names 截掉）的代码即使 0 股也保留。
        allocation = br.allocate(100.0, {"a": 3.0, "b": 30.0})
        self.assertEqual(set(allocation), {"a", "b"})
        self.assertEqual(allocation, {"a": 0, "b": 0})
        self.assertNotIn("c", br.allocate(
            100.0, {"a": 3.0, "b": 30.0}, max_names=1))


class RebalanceDatesTest(unittest.TestCase):
    """`rebalance_dates` 保持原样返回。"""

    def test_passthrough_and_copy(self):
        dates = ["2024-02-01", "2024-03-01"]
        self.assertEqual(br.rebalance_dates(dates), dates)
        self.assertIsNot(br.rebalance_dates(dates), dates)

    def test_none_and_empty(self):
        self.assertEqual(br.rebalance_dates([]), [])
        self.assertEqual(br.rebalance_dates(None), [])


class SimulateTest(unittest.TestCase):
    """`simulate`：单边行情、前向填充、再平衡与指标分支。"""

    DATES = ["2024-01-02", "2024-01-03", "2024-01-04"]

    def test_uptrend(self):
        prices = {"A": {"2024-01-02": 10.0, "2024-01-03": 11.0,
                        "2024-01-04": 12.0}}
        result = br.simulate(prices, self.DATES, 1000.0)
        self.assertEqual([value for _, value in result["nav"]],
                         [1000.0, 1100.0, 1200.0])
        self.assertAlmostEqual(result["ret"], 20.0)
        self.assertEqual(result["dd"], 0.0)
        self.assertIsNone(result["calmar"])
        self.assertEqual(result["trades"], 1)
        self.assertEqual(result["cash_left"], 0.0)

    def test_downtrend(self):
        prices = {"A": {"2024-01-02": 10.0, "2024-01-03": 9.0,
                        "2024-01-04": 8.0}}
        result = br.simulate(prices, self.DATES, 1000.0)
        self.assertEqual([value for _, value in result["nav"]],
                         [1000.0, 900.0, 800.0])
        self.assertAlmostEqual(result["ret"], -20.0)
        self.assertAlmostEqual(result["dd"], 20.0)
        self.assertAlmostEqual(result["calmar"], -1.0)

    def test_flat(self):
        prices = {"A": {day: 10.0 for day in self.DATES}}
        result = br.simulate(prices, self.DATES, 1000.0)
        self.assertEqual([value for _, value in result["nav"]],
                         [1000.0, 1000.0, 1000.0])
        self.assertEqual(result["ret"], 0.0)
        self.assertEqual(result["dd"], 0.0)
        self.assertIsNone(result["calmar"])

    def test_forward_fill_missing_price(self):
        # 中间一天缺价：按最近一次已知价 10 元盯市，而不是丢掉持仓。
        prices = {"A": {"2024-01-02": 10.0, "2024-01-04": 12.0}}
        result = br.simulate(prices, self.DATES, 1000.0)
        self.assertEqual([value for _, value in result["nav"]],
                         [1000.0, 1000.0, 1200.0])
        self.assertAlmostEqual(result["ret"], 20.0)

    def test_nav_equals_cash_plus_holdings(self):
        # 首日建仓后价格变化：NAV == 剩余现金 + Σ持仓*收盘价。
        prices = {
            "A": {"2024-01-02": 3.0, "2024-01-03": 4.0},
            "B": {"2024-01-02": 5.0, "2024-01-03": 5.0},
        }
        result = br.simulate(prices, ["2024-01-02", "2024-01-03"], 1000.0)
        allocation = br.allocate(1000.0, {"A": 3.0, "B": 5.0})
        cost = _cost(allocation, {"A": 3.0, "B": 5.0})
        cash_left = 1000.0 - cost
        expected = (cash_left + allocation["A"] * 4.0
                    + allocation["B"] * 5.0)
        self.assertEqual(allocation, {"A": 100, "B": 100})
        self.assertEqual(cash_left, 200.0)
        self.assertEqual(result["nav"][1][1], expected)
        self.assertEqual(result["nav"][1][1], 1100.0)

    def test_monthly_rebalance_trades_and_cash_conservation(self):
        dates = ["2024-01-02", "2024-02-01", "2024-03-01"]
        prices = {
            code: {day: 3.0 for day in dates}
            for code in ("A", "B")
        }
        result = br.simulate(
            prices, dates, 1200.0,
            rebalance=["2024-02-01", "2024-03-01"])
        # 建仓 2 笔；每次再平衡先卖 2 笔再买 2 笔，共 2 + 4 + 4 = 10 笔。
        self.assertEqual(result["trades"], 10)
        self.assertEqual([value for _, value in result["nav"]],
                         [1200.0, 1200.0, 1200.0])
        self.assertEqual(result["cash_left"], 0.0)
        self.assertEqual(result["ret"], 0.0)
        self.assertIsNone(result["calmar"])

    def test_once_only_builds_on_first_day(self):
        prices = {"A": {"2024-01-02": 10.0, "2024-01-03": 11.0,
                        "2024-01-04": 12.0}}
        result = br.simulate(prices, self.DATES, 1000.0, rebalance=[])
        self.assertEqual(result["trades"], 1)
        self.assertEqual([value for _, value in result["nav"]],
                         [1000.0, 1100.0, 1200.0])

    def test_dates_are_sorted_and_deduplicated(self):
        prices = {"A": {day: 10.0 for day in self.DATES}}
        result = br.simulate(
            prices, ["2024-01-04", "2024-01-02", "2024-01-03",
                     "2024-01-03"], 1000.0)
        self.assertEqual([day for day, _ in result["nav"]], self.DATES)

    def test_max_names_limits_holdings(self):
        prices = {
            "A": {"2024-01-02": 3.0, "2024-01-03": 3.0},
            "B": {"2024-01-02": 3.0, "2024-01-03": 3.0},
            "C": {"2024-01-02": 3.0, "2024-01-03": 3.0},
        }
        result = br.simulate(
            prices, ["2024-01-02", "2024-01-03"], 900.0, max_names=1)
        # 只买代码序第一只：900 元全仓 300 股。
        self.assertEqual(result["trades"], 1)
        self.assertEqual(result["cash_left"], 0.0)
        self.assertEqual([value for _, value in result["nav"]],
                         [900.0, 900.0])

    def test_empty_dates(self):
        result = br.simulate({}, [], 5600.0)
        self.assertEqual(result["nav"], [])
        self.assertEqual(result["ret"], 0.0)
        self.assertEqual(result["dd"], 0.0)
        self.assertIsNone(result["calmar"])
        self.assertEqual(result["trades"], 0)
        self.assertEqual(result["cash_left"], 5600.0)

    def test_invalid_cash_is_treated_as_zero(self):
        prices = {"A": {day: 10.0 for day in self.DATES}}
        result = br.simulate(prices, self.DATES, float("nan"))
        self.assertEqual(result["cash_left"], 0.0)
        self.assertEqual(result["trades"], 0)
        self.assertEqual([value for _, value in result["nav"]], [0.0] * 3)


class BasketReplayReportTest(unittest.TestCase):
    """`format_report`：定宽、ASCII、行宽与差额列。"""

    def setUp(self):
        self.result = {
            "ret": 12.3456, "dd": 8.9, "calmar": 1.387,
            "trades": 42, "cash_left": 1234.5,
        }
        self.theory = {"ret": 10.0, "dd": 7.5}

    def _lines(self, text: str) -> list[str]:
        return text.splitlines()

    def test_with_theory_lists_actual_theory_and_delta(self):
        text = br.format_report(self.result, self.theory)
        lines = self._lines(text)
        self.assertTrue(all(line.isascii() for line in lines))
        self.assertTrue(all(len(line) <= 100 for line in lines))
        self.assertEqual(len({len(line) for line in lines}), 1)
        self.assertIn("theory", text)
        self.assertIn("delta", text)
        self.assertIn("+12.35%", text)
        self.assertIn("+10.00%", text)
        self.assertIn("+2.35pp", text)
        # 理论 calmar = 10 / 7.5 = 1.333；实际 1.387，差 +0.054。
        self.assertIn("+1.333", text)
        self.assertIn("+0.054", text)

    def test_without_theory_has_only_two_columns(self):
        text = br.format_report(self.result, None)
        lines = self._lines(text)
        self.assertNotIn("theory", text)
        self.assertNotIn("delta", text)
        self.assertTrue(all(line.isascii() for line in lines))
        self.assertTrue(all(len(line) <= 100 for line in lines))
        self.assertEqual(len({len(line) for line in lines}), 1)

    def test_missing_calmar_shows_dash(self):
        result = dict(self.result, calmar=None)
        text = br.format_report(result, self.theory)
        calmar_line = next(line for line in text.splitlines()
                           if line.startswith("| calmar"))
        actual_cell = calmar_line.split("|")[2].strip()
        self.assertEqual(actual_cell, "-")

    def test_empty_result_does_not_crash(self):
        text = br.format_report({}, None)
        self.assertIn("| ret", text)
        self.assertTrue(all(line.isascii() for line in text.splitlines()))
        self.assertTrue(all(len(line) <= 100 for line in text.splitlines()))

    def test_theory_calmar_passthrough(self):
        text = br.format_report(self.result, {"calmar": 2.0})
        self.assertIn("+2.000", text)


class BasketReplayCliTest(unittest.TestCase):
    """CLI：rc 2 参数错、rc 0 正常、rc 1 数据缺失；数据入口全部打桩。"""

    def _codes_file(self, directory: str, text: str = "AAA\nBBB\n") -> str:
        path = os.path.join(directory, "codes.txt")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def test_parser_defaults(self):
        parser = br.build_parser()
        args = parser.parse_args([
            "--codes-file", "x", "--start", "2024-01-01",
            "--end", "2024-01-31",
        ])
        self.assertEqual(args.cash, 5600.0)
        self.assertEqual(args.lot, 100)
        self.assertIsNone(args.max_names)
        self.assertFalse(args.once)
        self.assertFalse(args.monthly)

    def test_monthly_and_once_are_mutually_exclusive(self):
        parser = br.build_parser()
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                parser.parse_args([
                    "--codes-file", "x", "--start", "2024-01-01",
                    "--end", "2024-01-31", "--monthly", "--once",
                ])
        self.assertEqual(ctx.exception.code, 2)

    def test_help_returns_zero(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(br.main(["--help"]), 0)
        self.assertIn("usage", out.getvalue().lower())

    def test_missing_required_arguments_return_2(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(br.main([]), 2)
        self.assertIn("usage", err.getvalue().lower())

    def test_bad_cash_returns_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            codes = self._codes_file(tmp)
            with contextlib.redirect_stderr(io.StringIO()):
                rc = br.main([
                    "--codes-file", codes, "--start", "2024-01-01",
                    "--end", "2024-01-31", "--cash", "0",
                ])
        self.assertEqual(rc, 2)

    def test_bad_date_returns_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            codes = self._codes_file(tmp)
            with contextlib.redirect_stderr(io.StringIO()):
                rc = br.main([
                    "--codes-file", codes, "--start", "2024/01/01",
                    "--end", "2024-01-31",
                ])
        self.assertEqual(rc, 2)

    def test_missing_codes_file_returns_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "nope.txt")
            with contextlib.redirect_stderr(io.StringIO()):
                rc = br.main([
                    "--codes-file", missing, "--start", "2024-01-01",
                    "--end", "2024-01-31",
                ])
        self.assertEqual(rc, 2)

    def test_no_prices_returns_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            codes = self._codes_file(tmp)
            err = io.StringIO()
            with mock.patch.object(br, "_load_prices", return_value={}), \
                    mock.patch.object(br, "_load_calendar", return_value=[]), \
                    contextlib.redirect_stderr(err):
                rc = br.main([
                    "--codes-file", codes, "--start", "2024-01-01",
                    "--end", "2024-01-31",
                ])
        self.assertEqual(rc, 1)
        self.assertIn("no usable", err.getvalue())

    def test_success_with_stubbed_data_and_json(self):
        dates = ["2024-01-02", "2024-01-03"]
        prices = {
            "AAA": {"2024-01-02": 3.0, "2024-01-03": 3.3},
            "BBB": {"2024-01-02": 5.0, "2024-01-03": 5.5},
        }
        with tempfile.TemporaryDirectory() as tmp:
            codes = self._codes_file(tmp)
            out_path = os.path.join(tmp, "basket.json")
            out = io.StringIO()
            with mock.patch.object(br, "_load_prices", return_value=prices), \
                    mock.patch.object(br, "_load_calendar",
                                      return_value=dates), \
                    mock.patch.object(br, "_theoretical",
                                      return_value=None), \
                    contextlib.redirect_stdout(out):
                rc = br.main([
                    "--codes-file", codes, "--start", "2024-01-02",
                    "--end", "2024-01-03", "--cash", "1000",
                    "--json", out_path,
                ])
            self.assertEqual(rc, 0)
            text = out.getvalue()
            self.assertIn("codes: 2", text)
            self.assertIn("trading days: 2", text)
            self.assertIn("trades: 2", text)
            self.assertIn("cash left: 200.00", text)
            with open(out_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)

        self.assertEqual(payload["codes"], 2)
        self.assertEqual(payload["days"], 2)
        self.assertIsNone(payload["theoretical"])
        self.assertEqual(payload["result"]["trades"], 2)
        self.assertEqual(len(payload["result"]["nav"]), 2)

    def test_theoretical_failure_is_skipped(self):
        dates = ["2024-01-02"]
        prices = {"AAA": {"2024-01-02": 3.0}}
        with tempfile.TemporaryDirectory() as tmp:
            codes = self._codes_file(tmp)
            out = io.StringIO()
            with mock.patch.object(br, "_load_prices", return_value=prices), \
                    mock.patch.object(br, "_load_calendar",
                                      return_value=dates), \
                    mock.patch.object(br, "_theoretical",
                                      side_effect=RuntimeError("boom")), \
                    contextlib.redirect_stdout(out):
                rc = br.main([
                    "--codes-file", codes, "--start", "2024-01-02",
                    "--end", "2024-01-02",
                ])
        # `_theoretical` 本身吞异常；即使打桩让它抛，main 也不应该崩。
        self.assertEqual(rc, 0)
        self.assertIn("codes: 1", out.getvalue())

    def test_monthly_rebalances_but_once_does_not(self):
        dates = ["2024-01-31", "2024-02-01"]
        prices = {
            "AAA": {day: 3.0 for day in dates},
            "BBB": {day: 3.0 for day in dates},
        }
        with tempfile.TemporaryDirectory() as tmp:
            codes = self._codes_file(tmp)

            def run(extra):
                out = io.StringIO()
                with mock.patch.object(br, "_load_prices",
                                       return_value=prices), \
                        mock.patch.object(br, "_load_calendar",
                                          return_value=dates), \
                        mock.patch.object(br, "_theoretical",
                                          return_value=None), \
                        contextlib.redirect_stdout(out):
                    rc = br.main([
                        "--codes-file", codes, "--start", "2024-01-31",
                        "--end", "2024-02-01", "--cash", "600",
                    ] + extra)
                self.assertEqual(rc, 0)
                return out.getvalue()

            monthly = run([])
            once = run(["--once"])

        self.assertIn("trades: 6", monthly)
        self.assertIn("trades: 2", once)


if __name__ == "__main__":
    unittest.main()
