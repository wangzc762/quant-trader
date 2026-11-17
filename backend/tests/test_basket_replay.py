"""`basket_replay` 的单测：整手取整、余数分配、回放、报表与 CLI。

全部纯打桩：不 import pandas、不连 Mongo、不读真实行情。CLI 用例只替换
`_load_prices` / `_load_calendar` / `_theoretical` 三个数据入口。
"""
from __future__ import annotations

import calendar
import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import date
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


# ── 成本模型 ──────────────────────────────────────────────────────────────


class BasketReplayCostModelTest(unittest.TestCase):
    """`simulate` 的 `cost_bps` / `slippage_bps`：默认不变、成本让收益变小。"""

    DATES = ["2024-01-02", "2024-02-01", "2024-03-01", "2024-04-01"]
    PRICES = {
        "AAA": {"2024-01-02": 3.0, "2024-02-01": 3.6, "2024-03-01": 4.2,
                "2024-04-01": 4.8},
        "BBB": {"2024-01-02": 5.0, "2024-02-01": 5.5, "2024-03-01": 6.0,
                "2024-04-01": 6.6},
    }
    CASH = 5600.0

    def _run(self, **kwargs):
        return br.simulate(self.PRICES, self.DATES, self.CASH,
                           rebalance=self.DATES[1:], **kwargs)

    def test_zero_cost_default_matches_explicit_zero(self):
        base = self._run()
        # 零成本基准读数（改动前就长这样，钉住它防止默认路径被顺手改掉）。
        self.assertAlmostEqual(base["ret"], 45.357143, places=6)
        self.assertEqual(base["trades"], 14)
        self.assertEqual(base["cash_left"], 340.0)

        for kwargs in ({"cost_bps": 0.0, "slippage_bps": 0.0},
                       {"cost_bps": 0, "slippage_bps": 0},
                       {"cost_bps": -3.0, "slippage_bps": -10.0},
                       {"cost_bps": float("nan"),
                        "slippage_bps": float("inf")}):
            with self.subTest(**kwargs):
                other = self._run(**kwargs)
                # 连 nav 的每个浮点数都逐位相等，不是近似。
                self.assertEqual(other, base)

    def test_commission_reduces_return(self):
        base = self._run()
        comm = self._run(cost_bps=30)
        self.assertAlmostEqual(comm["ret"], 43.209815, places=6)
        self.assertLess(comm["ret"], base["ret"])
        self.assertLess(comm["cash_left"], base["cash_left"])
        # 成本不改「委托笔数」的语义：卖 2 + 买 2 每期照旧。
        self.assertEqual(comm["trades"], base["trades"])

    def test_slippage_reduces_return(self):
        base = self._run()
        slip = self._run(slippage_bps=10)
        self.assertAlmostEqual(slip["ret"], 44.642774, places=6)
        self.assertLess(slip["ret"], base["ret"])
        self.assertLess(slip["cash_left"], base["cash_left"])
        self.assertEqual(slip["trades"], base["trades"])

    def test_combined_costs_reduce_return_more_than_either(self):
        base = self._run()
        comm = self._run(cost_bps=30)
        slip = self._run(slippage_bps=10)
        both = self._run(cost_bps=30, slippage_bps=10)
        self.assertAlmostEqual(both["ret"], 42.491354, places=6)
        self.assertLess(both["ret"], comm["ret"])
        self.assertLess(both["ret"], slip["ret"])
        self.assertLess(comm["ret"], base["ret"])
        self.assertEqual(both["trades"], 14)
        self.assertLess(both["cash_left"], slip["cash_left"])

    def test_costs_never_make_cash_negative(self):
        for kwargs in ({"cost_bps": 30, "slippage_bps": 10},
                       {"cost_bps": 2000, "slippage_bps": 500},
                       {"cost_bps": 100000},
                       {"slippage_bps": 50000},
                       {"cost_bps": 10000, "slippage_bps": 10000}):
            with self.subTest(**kwargs):
                result = self._run(**kwargs)
                self.assertGreaterEqual(result["cash_left"], 0.0)
                self.assertGreaterEqual(min(value for _, value in
                                            result["nav"]), 0.0)
                self.assertGreaterEqual(result["trades"], 0)

    def test_unaffordable_lots_are_skipped_not_bought_on_credit(self):
        # 佣金 10000bp（= 100%）时买入支出翻倍：5600 只够一手 900 股 AAA，
        # 买不起的 BBB 被跳过而不是把现金买成负数。
        result = self._run(cost_bps=100000)
        self.assertEqual(result["trades"], 2)  # 买 1 笔 + 次日卖 1 笔
        self.assertAlmostEqual(result["cash_left"], 200.0, places=6)
        self.assertLess(result["ret"], self._run()["ret"])

    def test_affordable_quantity_caps_to_whole_lots(self):
        # 5600 / (3.0 * 100 * 1.0 * 1.1) = 16 手，但候选只有 10 手。
        self.assertEqual(
            br._affordable_quantity(1000, 3.0, 5600.0, 100, 1.0, 0.1), 1000)
        # 佣金 100%：一手要 600，5600 只买得起 9 手。
        self.assertEqual(
            br._affordable_quantity(1000, 3.0, 5600.0, 100, 1.0, 1.0), 900)
        # 滑点 10bp：一手 300.3，18 手封顶，候选 10 手。
        self.assertEqual(
            br._affordable_quantity(1000, 3.0, 5600.0, 100, 1.001, 0.0),
            1000)
        self.assertEqual(
            br._affordable_quantity(1000, 3.0, 560.0, 100, 1.001, 0.0), 100)
        # 一手都买不起 / 输入非法 → 0，调用方跳过。
        self.assertEqual(
            br._affordable_quantity(1000, 3.0, 300.0, 100, 1.0, 1.0), 0)
        self.assertEqual(
            br._affordable_quantity(0, 3.0, 5600.0, 100, 1.0, 0.0), 0)
        self.assertEqual(
            br._affordable_quantity(1000, 3.0, 5600.0, 0, 1.0, 0.0), 0)

    def test_commission_min_default_matches_engine_off(self):
        """默认 0 = 不设下限：与显式 0 / 负值逐位相同，像没加这个参数。"""
        base = self._run()
        for kwargs in ({"commission_min": 0.0}, {"commission_min": 0},
                       {"commission_min": -5.0},
                       {"commission_min": float("nan")}):
            with self.subTest(**kwargs):
                self.assertEqual(self._run(**kwargs), base)

    def test_commission_min_bites_small_orders(self):
        """小额买单：3bp 佣金只有 0.34 元，5 元起步后实际费率 ≈45bp。"""
        base = self._run(cost_bps=3)
        floored = self._run(cost_bps=3, commission_min=5.0)
        self.assertLess(floored["ret"], base["ret"])
        self.assertLess(floored["cash_left"], base["cash_left"])
        # 一手 1,120 元的 3bp = 0.336 元，被抬到 5 元 ≈ 45bp，量级是 0.78pp。
        self.assertGreater(base["ret"] - floored["ret"], 0.5)

    def test_commission_min_is_capped_by_cash(self):
        """最低佣金不能让现金变负，也不能买出超过预算的手数。"""
        result = self._run(cost_bps=3, commission_min=5.0)
        self.assertGreaterEqual(result["cash_left"], 0.0)

    def test_cost_header_shows_commission_min(self):
        header = br._cost_header(3.0, 10.0, 5.0)
        self.assertEqual(header, "cost 3bp + slip 10bp + min 5.00")
        self.assertEqual(br._cost_header(3.0, 10.0, 0.0),
                         "cost 3bp + slip 10bp")
        self.assertEqual(br._cost_header(0.0, 0.0, 0.0), "")

    def test_cost_rates_and_clamping(self):
        self.assertEqual(br.cost_rates(), (1.0, 1.0, 0.0))
        buy, sell, fee = br.cost_rates(3.0, 10.0)
        self.assertAlmostEqual(buy, 1.001, places=12)
        self.assertAlmostEqual(sell, 0.999, places=12)
        self.assertAlmostEqual(fee, 0.0003, places=12)
        # 非法 / 负数按 0 处理。
        self.assertEqual(br.cost_rates(-1, float("nan")), (1.0, 1.0, 0.0))
        # 滑点 ≥ 10000bp 时卖出乘数夹到 0，回款不会变负。
        self.assertEqual(br.cost_rates(0, 20000)[1], 0.0)
        # 佣金率上夹到 100%：否则卖出净回款会被扣成负数。
        self.assertEqual(br.cost_rates(50000)[2], 1.0)


# ── 分段窗口 ──────────────────────────────────────────────────────────────


class BasketReplaySegmentWindowTest(unittest.TestCase):
    """`generate_segments` / `add_months` / `segment_record` 的切窗口径。"""

    START = "2023-01-01"
    END = "2026-11-01"
    MONTHS = 3
    STEP = 1

    @staticmethod
    def _shift(day: date, months: int) -> date:
        """独立实现的「加 N 个月、夹到月末」，不复用被测代码。"""
        index = day.year * 12 + (day.month - 1) + months
        year, month = divmod(index, 12)
        month += 1
        return date(year, month,
                    min(day.day, calendar.monthrange(year, month)[1]))

    def _windows(self) -> list[tuple[date, date]]:
        """用真实日历逐窗遍历：不调用 `br.generate_segments` / `add_months`。"""
        cursor = date.fromisoformat(self.START)
        last = date.fromisoformat(self.END)
        windows = []
        while cursor < last:
            stop = min(self._shift(cursor, self.MONTHS), last)
            windows.append((cursor, stop))
            cursor = self._shift(cursor, self.STEP)
        return windows

    def test_three_month_windows_over_four_years(self):
        windows = self._windows()
        # 2023-01-01 起每 1 个月一个起点、3 个月一段，到 2026-11-01 共 46 个
        # 候选窗口；末尾 2026-10-01_2026-11-01 只有 31 天，被 60 天门槛挡掉。
        self.assertEqual(len(windows), 46)
        kept = [(a, b) for a, b in windows if (b - a).days >= br.MIN_SEGMENT_DAYS]
        self.assertEqual(len(kept), 45)

        segments = br.generate_segments(self.START, self.END, self.MONTHS,
                                        self.STEP)
        self.assertEqual(len(segments), 45)
        self.assertEqual(
            [segment["label"] for segment in segments],
            [f"{a.isoformat()}_{b.isoformat()}" for a, b in kept],
        )
        self.assertEqual([segment["start"] for segment in segments],
                         [a.isoformat() for a, _ in kept])
        self.assertEqual([segment["end"] for segment in segments],
                         [b.isoformat() for _, b in kept])

    def test_first_and_last_labels(self):
        segments = br.generate_segments(self.START, self.END, self.MONTHS,
                                        self.STEP)
        self.assertEqual(segments[0]["label"], "2023-01-01_2023-04-01")
        # 末段被 `--end` 截断：09-01 + 3 个月 = 12-01 > 11-01，所以只到 11-01。
        self.assertEqual(segments[-1]["label"], "2026-09-01_2026-11-01")

    def test_short_window_is_skipped_with_warning(self):
        warnings = []
        segments = br.generate_segments(self.START, self.END, self.MONTHS,
                                        self.STEP,
                                        on_warning=warnings.append)
        self.assertEqual(len(warnings), 1)
        self.assertIn("2026-10-01_2026-11-01", warnings[0])
        self.assertIn("31", warnings[0])
        self.assertIn("60", warnings[0])
        labels = {segment["label"] for segment in segments}
        self.assertNotIn("2026-10-01_2026-11-01", labels)

    def test_warning_goes_to_stderr_by_default(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            br.generate_segments(self.START, self.END, self.MONTHS, self.STEP)
        text = err.getvalue()
        self.assertIn("warning:", text)
        self.assertIn("2026-10-01_2026-11-01", text)

    def test_month_end_is_clamped_like_walk_forward(self):
        self.assertEqual(br.add_months(date(2023, 1, 31), 1),
                         date(2023, 2, 28))
        self.assertEqual(br.add_months(date(2024, 1, 31), 1),
                         date(2024, 2, 29))
        self.assertEqual(br.add_months(date(2024, 3, 31), -1),
                         date(2024, 2, 29))
        self.assertEqual(br.add_months(date(2023, 11, 30), 3),
                         date(2024, 2, 29))

    def test_segments_stay_inside_bounds_and_never_short(self):
        segments = br.generate_segments(self.START, self.END, self.MONTHS,
                                        self.STEP)
        start_bound = date.fromisoformat(self.START)
        end_bound = date.fromisoformat(self.END)
        previous = None
        for segment in segments:
            start = date.fromisoformat(segment["start"])
            end = date.fromisoformat(segment["end"])
            self.assertGreaterEqual(start, start_bound)
            self.assertLessEqual(end, end_bound)
            self.assertLess(start, end)
            self.assertGreaterEqual((end - start).days,
                                    br.MIN_SEGMENT_DAYS)
            self.assertEqual(segment["label"],
                             f"{segment['start']}_{segment['end']}")
            if previous is not None:
                self.assertGreater(start, previous)
            previous = start
        self.assertEqual(len({segment["label"] for segment in segments}),
                         len(segments))

    def test_zero_or_half_configuration_is_disabled(self):
        self.assertEqual(br.generate_segments(self.START, self.END, 0, 0), [])
        self.assertEqual(br.generate_segments(self.START, self.END, 3, 0), [])
        self.assertEqual(br.generate_segments(self.START, self.END, 0, 1), [])

    def test_invalid_bounds_raise_value_error(self):
        with self.assertRaises(ValueError):
            br.generate_segments("2023/01/01", self.END, 3, 1)
        with self.assertRaises(ValueError):
            br.generate_segments("2024-01-01", "2023-01-01", 3, 1)

    def test_segment_record_matches_simulate_reading(self):
        dates = [day.isoformat() for day in (
            date(2024, 1, 31), date(2024, 2, 29), date(2024, 3, 29),
            date(2024, 4, 30), date(2024, 6, 28),
        )]
        prices = {
            "AAA": dict(zip(dates, [3.0, 3.2, 3.4, 3.6, 3.8])),
            "BBB": dict(zip(dates, [5.0, 5.1, 5.3, 5.4, 5.6])),
        }
        segments = br.generate_segments("2024-01-01", "2024-04-01", 3, 1)
        segment = segments[0]
        window = [day for day in dates
                  if segment["start"] <= day <= segment["end"]]
        self.assertEqual(window, dates[:3])

        rebalance = br.rebalance_dates(br._monthly_first_days(window))
        if window[0] not in rebalance:
            rebalance.insert(0, window[0])
        result = br.simulate(prices, window, 5600.0, rebalance=rebalance)
        record = br.segment_record(
            segment, result,
            br.segment_names(prices, window[0], 5600.0),
        )

        self.assertEqual(list(record), ["label", "start", "end", "ret", "dd",
                                        "calmar", "trades", "cash_left",
                                        "names"])
        self.assertEqual(record["label"], "2024-01-01_2024-04-01")
        self.assertEqual(record["ret"], result["ret"])  # 百分数，同口径
        self.assertEqual(record["dd"], result["dd"])
        self.assertEqual(record["trades"], result["trades"])
        self.assertEqual(record["cash_left"], result["cash_left"])
        self.assertEqual(record["names"], 2)
        # 只用窗口内的交易日：nav 的天数等于窗口天数。
        self.assertEqual(len(result["nav"]), len(window))


# ── 成本报表 ──────────────────────────────────────────────────────────────


class BasketReplayCostReportTest(unittest.TestCase):
    """`format_report` / `format_segments` 的成本表头与等宽不变式。"""

    def setUp(self):
        self.result = {"ret": 12.3456, "dd": 8.9, "calmar": 1.387,
                       "trades": 42, "cash_left": 1234.5}

    def test_zero_cost_report_is_unchanged(self):
        base = br.format_report(self.result, None)
        explicit = br.format_report(self.result, None, cost_bps=0.0,
                                    slippage_bps=0.0)
        invalid = br.format_report(self.result, None, cost_bps=-5,
                                   slippage_bps=float("nan"))
        self.assertEqual(base, explicit)
        self.assertEqual(base, invalid)
        self.assertNotIn("cost", base)
        self.assertNotIn("slip", base)

    def test_cost_header_line_above_the_unchanged_table(self):
        base = br.format_report(self.result, None)
        text = br.format_report(self.result, None, cost_bps=3,
                                slippage_bps=10)
        lines = text.splitlines()
        self.assertEqual(lines[0].rstrip(), "cost 3bp + slip 10bp")
        self.assertEqual(lines[1:], base.splitlines())
        # 头部行右补空格到表格宽度：所有行仍然等宽。
        self.assertEqual(len({len(line) for line in lines}), 1)
        self.assertTrue(all(line.isascii() for line in lines))

    def test_only_non_zero_parts_are_listed(self):
        cost_only = br.format_report(self.result, None, cost_bps=3)
        slip_only = br.format_report(self.result, None, slippage_bps=2.5)
        self.assertEqual(cost_only.splitlines()[0].rstrip(), "cost 3bp")
        self.assertEqual(slip_only.splitlines()[0].rstrip(), "slip 2.5bp")

    def test_segments_table_has_all_columns(self):
        record = br.segment_record(
            {"label": "2024-01-01_2024-04-01", "start": "2024-01-01",
             "end": "2024-04-01"},
            {"ret": 5.5, "dd": 2.0, "calmar": 2.75, "trades": 7,
             "cash_left": 12.5},
            2,
        )
        text = br.format_segments([record], cost_bps=3, slippage_bps=10)
        lines = text.splitlines()
        self.assertEqual(lines[0].rstrip(), "cost 3bp + slip 10bp")
        self.assertEqual(len({len(line) for line in lines}), 1)
        self.assertIn("2024-01-01_2024-04-01", text)
        self.assertIn("+5.50%", text)
        self.assertIn("+2.750", text)
        self.assertTrue(all(header in lines[2] for header in
                            br.SEGMENT_HEADERS))

    def test_empty_segments_table_does_not_crash(self):
        text = br.format_segments([])
        self.assertIn("label", text)
        self.assertEqual(len({len(line) for line in text.splitlines()}), 1)
        self.assertIn("cost 3bp",
                      br.format_segments([], cost_bps=3).splitlines()[0])


# ── 分段 CLI ──────────────────────────────────────────────────────────────


class BasketReplaySegmentCliTest(unittest.TestCase):
    """`--segment-months` / `--step-months` / `--out`：切窗、warning、JSONL。"""

    START = "2023-01-01"
    END = "2026-11-01"

    def _codes_file(self, directory: str, text: str = "AAA\nBBB\n") -> str:
        path = os.path.join(directory, "codes.txt")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    @staticmethod
    def _month_ends(start=(2023, 1), end=(2026, 10)) -> list[str]:
        """每月的最后一个交易日（这里取自然月最后一天，回放不挑周末）。"""
        days = []
        year, month = start
        while (year, month) <= end:
            day = calendar.monthrange(year, month)[1]
            days.append(f"{year:04d}-{month:02d}-{day:02d}")
            month += 1
            if month > 12:
                year, month = year + 1, 1
        return days

    def _prices(self, dates: list[str]) -> dict[str, dict[str, float]]:
        return {
            "AAA": {day: round(3.0 + index * 0.02, 4)
                    for index, day in enumerate(dates)},
            "BBB": {day: round(5.0 + index * 0.03, 4)
                    for index, day in enumerate(dates)},
        }

    def _run(self, extra: list[str], dates: list[str] | None = None,
             prices: dict | None = None, end: str | None = None):
        dates = dates if dates is not None else self._month_ends()
        prices = prices if prices is not None else self._prices(dates)
        end = end or self.END
        with tempfile.TemporaryDirectory() as tmp:
            codes = self._codes_file(tmp)
            out = io.StringIO()
            err = io.StringIO()
            with mock.patch.object(br, "_load_prices", return_value=prices), \
                    mock.patch.object(br, "_load_calendar",
                                      return_value=dates), \
                    mock.patch.object(br, "_theoretical",
                                      return_value=None), \
                    contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                rc = br.main([
                    "--codes-file", codes, "--start", self.START,
                    "--end", end, "--cash", "5600",
                ] + extra)
            return rc, out.getvalue(), err.getvalue(), tmp

    def _run_with_out(self, extra: list[str], **kwargs):
        """跑一次 CLI 并把 `--out` 的 JSONL 读回来。"""
        with tempfile.TemporaryDirectory() as tmp:
            out_path = os.path.join(tmp, "segments.jsonl")
            rc, stdout, stderr, _ = self._run(extra + ["--out", out_path],
                                              **kwargs)
            records = []
            if os.path.exists(out_path):
                with open(out_path, "r", encoding="utf-8") as handle:
                    records = [json.loads(line) for line in handle]
            return rc, stdout, stderr, records

    def test_segment_jsonl_has_one_line_per_segment(self):
        rc, stdout, stderr, records = self._run_with_out(
            ["--segment-months", "3", "--step-months", "1"])
        self.assertEqual(rc, 0, stderr)
        self.assertIn("segments: 45", stdout)
        self.assertIn("out:", stdout)
        self.assertIn("| label", stdout)
        self.assertEqual(len(records), 45)
        # 唯一的 warning 是末尾 31 天那段（2026-10-01_2026-11-01）。
        self.assertIn("warning:", stderr)
        self.assertIn("2026-10-01_2026-11-01", stderr)

    def test_jsonl_fields_and_values(self):
        rc, _, stderr, records = self._run_with_out(
            ["--segment-months", "3", "--step-months", "1"])
        self.assertEqual(rc, 0, stderr)
        required = ["label", "start", "end", "ret", "dd", "calmar", "trades",
                    "cash_left", "names"]
        for record in records:
            self.assertEqual(list(record), required)
            self.assertEqual(record["label"],
                             f"{record['start']}_{record['end']}")
            self.assertEqual(record["names"], 2)
            self.assertIsInstance(record["trades"], int)
            self.assertIsInstance(record["ret"], float)
            self.assertIsInstance(record["dd"], float)
            self.assertGreaterEqual(record["cash_left"], 0.0)

    def test_segment_bounds_are_respected(self):
        rc, _, stderr, records = self._run_with_out(
            ["--segment-months", "3", "--step-months", "1"])
        self.assertEqual(rc, 0, stderr)
        start_bound = date.fromisoformat(self.START)
        end_bound = date.fromisoformat(self.END)
        previous_start = None
        for record in records:
            start = date.fromisoformat(record["start"])
            end = date.fromisoformat(record["end"])
            self.assertGreaterEqual(start, start_bound)
            self.assertLessEqual(end, end_bound)
            self.assertLess(start, end)
            self.assertGreaterEqual((end - start).days,
                                    br.MIN_SEGMENT_DAYS)
            if previous_start is not None:
                self.assertGreater(start, previous_start)
            previous_start = start

    def test_short_windows_are_skipped_with_warning(self):
        dates = self._month_ends(start=(2023, 1), end=(2024, 1))
        rc, stdout, stderr, records = self._run_with_out(
            ["--segment-months", "3", "--step-months", "1"],
            dates=dates, end="2024-01-15")
        self.assertEqual(rc, 0, stderr)
        # 2023-01 起每步 1 个月到 2024-01-15 共 13 个候选窗口：12-01 起 45 天、
        # 01-01 起 14 天，双双不足 60 天被跳过 → 11 段、2 条 warning。
        self.assertIn("segments: 11", stdout)
        self.assertEqual(len(records), 11)
        self.assertIn("warning:", stderr)
        self.assertIn("2023-12-01_2024-01-15", stderr)
        self.assertIn("2024-01-01_2024-01-15", stderr)
        self.assertNotIn("2023-12-01_2024-01-15",
                         {record["label"] for record in records})

    def test_costs_flow_into_segment_readings(self):
        _, _, _, plain = self._run_with_out(
            ["--segment-months", "3", "--step-months", "1"])
        rc, stdout, stderr, charged = self._run_with_out(
            ["--segment-months", "3", "--step-months", "1",
             "--cost-bps", "30", "--slippage-bps", "10"])
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(len(charged), len(plain))
        self.assertIn("cost 30bp + slip 10bp", stdout)
        for base, cost in zip(plain, charged):
            self.assertEqual(base["label"], cost["label"])
            self.assertLessEqual(cost["ret"], base["ret"])
        # 至少有一段真的被成本压低了（全 0 收益的矩阵不成立）。
        self.assertTrue(any(cost["ret"] < base["ret"]
                            for base, cost in zip(plain, charged)))

    def test_max_names_flows_into_names_column(self):
        rc, _, stderr, records = self._run_with_out(
            ["--segment-months", "3", "--step-months", "1",
             "--max-names", "1"])
        self.assertEqual(rc, 0, stderr)
        self.assertEqual({record["names"] for record in records}, {1})

    def test_out_requires_segments(self):
        rc, _, stderr, _ = self._run_with_out([])
        self.assertEqual(rc, 2)
        self.assertIn("usage", stderr.lower())

    def test_segment_flags_must_come_together(self):
        for extra in (["--segment-months", "3"], ["--step-months", "1"]):
            with self.subTest(extra=extra):
                rc, _, stderr, _ = self._run_with_out(extra)
                self.assertEqual(rc, 2)
                self.assertIn("usage", stderr.lower())

    def test_json_is_rejected_in_segment_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, _, stderr, _ = self._run_with_out(
                ["--segment-months", "3", "--step-months", "1",
                 "--json", os.path.join(tmp, "x.json")])
        self.assertEqual(rc, 2)
        self.assertIn("usage", stderr.lower())

    def test_no_usable_segment_returns_2(self):
        # 2023-01-01 → 2023-02-15：两个候选窗口分别只有 45 / 14 天，全被
        # 60 天门槛挡掉，一段都跑不了 → rc 2，并且不留下空文件。
        rc, _, stderr, records = self._run_with_out(
            ["--segment-months", "3", "--step-months", "1"],
            dates=self._month_ends(start=(2023, 1), end=(2023, 2)),
            end="2023-02-15")
        self.assertEqual(rc, 2)
        self.assertIn("no usable segment", stderr)
        self.assertEqual(records, [])

    def test_unwritable_out_returns_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            codes = self._codes_file(tmp)
            dates = self._month_ends()
            prices = self._prices(dates)
            missing = os.path.join(tmp, "nope", "segments.jsonl")
            err = io.StringIO()
            with mock.patch.object(br, "_load_prices", return_value=prices), \
                    mock.patch.object(br, "_load_calendar",
                                      return_value=dates), \
                    mock.patch.object(br, "_theoretical",
                                      return_value=None), \
                    contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(err):
                rc = br.main([
                    "--codes-file", codes, "--start", self.START,
                    "--end", self.END, "--segment-months", "3",
                    "--step-months", "1", "--out", missing,
                ])
        self.assertEqual(rc, 1)
        self.assertIn("cannot write out", err.getvalue())


# ── 仓位比例（invest / exhaust） ──────────────────────────────────────────


class BasketInvestAllocateTest(unittest.TestCase):
    """`allocate` 的 `invest` / `exhaust`：额度上限与余数口径。"""

    PRICES = {"a": 3.0, "b": 3.0, "c": 3.0}
    UNIT = {"a": 1.0, "b": 1.0, "c": 1.0}

    def test_default_matches_legacy_call(self):
        # 固定小样本：显式默认参数与不带新参数的调用逐位相同。
        for cash in (1000.0, 1200.0, 5600.0):
            with self.subTest(cash=cash):
                legacy = br.allocate(cash, self.PRICES)
                explicit = br.allocate(cash, self.PRICES, invest=1.0,
                                       exhaust=True)
                self.assertEqual(explicit, legacy)
        self.assertEqual(br.allocate(1000.0, self.PRICES),
                         {"a": 100, "b": 100, "c": 100})

    def test_invest_half_caps_spend_and_leaves_cash(self):
        cash = 1000.0
        allocation = br.allocate(cash, self.PRICES, invest=0.5)
        spend = _cost(allocation, self.PRICES)
        self.assertLessEqual(spend, cash * 0.5 + 1e-9)
        self.assertGreaterEqual(cash - spend, cash * 0.5 - 1e-9)
        # 每只预算 500/3 = 166.67，买不起 300 元一手；余数只够补 a 一手。
        self.assertEqual(allocation, {"a": 100, "b": 0, "c": 0})

    def test_no_exhaust_stops_after_first_round(self):
        allocation = br.allocate(1000.0, self.UNIT, invest=0.5,
                                 exhaust=False)
        self.assertEqual(allocation, {"a": 100, "b": 100, "c": 100})
        self.assertEqual(_cost(allocation, self.UNIT), 300.0)
        # 余下 200 元留在现金里（celling 500 元，但整手只花得掉 300）。
        self.assertLessEqual(_cost(allocation, self.UNIT), 500.0)

    def test_exhaust_only_redistributes_the_remainder(self):
        off = br.allocate(1000.0, self.UNIT, invest=0.5, exhaust=False)
        on = br.allocate(1000.0, self.UNIT, invest=0.5, exhaust=True)
        self.assertEqual(set(off), set(on))
        self.assertEqual(on, {"a": 200, "b": 200, "c": 100})
        self.assertEqual(_cost(off, self.UNIT), 300.0)
        self.assertEqual(_cost(on, self.UNIT), 500.0)
        # 两只的差异只有「余数是否再投」：多出来的股数都是整手。
        for code, quantity in off.items():
            self.assertGreaterEqual(on[code], quantity)
            self.assertEqual((on[code] - quantity) % 100, 0)

    def test_no_exhaust_leaves_remainder_even_when_a_lot_is_affordable(self):
        off = br.allocate(1200.0, self.PRICES, exhaust=False)
        on = br.allocate(1200.0, self.PRICES, exhaust=True)
        self.assertEqual(off, {"a": 100, "b": 100, "c": 100})
        self.assertEqual(_cost(off, self.PRICES), 900.0)  # 余 300 留现金
        self.assertEqual(on, {"a": 200, "b": 100, "c": 100})
        self.assertEqual(_cost(on, self.PRICES), 1200.0)

    def test_max_names_still_applies(self):
        allocation = br.allocate(1000.0, self.PRICES, max_names=1,
                                 invest=0.5)
        self.assertEqual(allocation, {"a": 100})

    def test_invalid_invest_falls_back_to_one(self):
        baseline = br.allocate(1000.0, self.PRICES)
        for bad in (None, True, False, 0, -0.5, 1.5, float("nan"),
                    float("inf"), "not-a-number", object()):
            with self.subTest(invest=bad):
                self.assertEqual(
                    br.allocate(1000.0, self.PRICES, invest=bad), baseline)

    def test_invest_ratio_normalizes_quietly(self):
        self.assertEqual(br._invest_ratio(0.5), 0.5)
        self.assertEqual(br._invest_ratio(1), 1.0)
        self.assertEqual(br._invest_ratio("0.25"), 0.25)
        for bad in (None, True, False, 0, -1, 1.0001, float("nan"),
                    float("inf"), "x"):
            with self.subTest(value=bad):
                self.assertEqual(br._invest_ratio(bad), 1.0)


class BasketInvestSimulateTest(unittest.TestCase):
    """`simulate` 的 `invest` / `exhaust`：现金留存、成本与返回值。"""

    DATES = ["2024-01-02", "2024-02-01"]
    FLAT = {
        "AAA": {"2024-01-02": 1.0, "2024-02-01": 1.0},
        "BBB": {"2024-01-02": 1.0, "2024-02-01": 1.0},
        "CCC": {"2024-01-02": 1.0, "2024-02-01": 1.0},
    }

    def _run(self, **kwargs):
        return br.simulate(self.FLAT, self.DATES, 1000.0,
                           rebalance=[self.DATES[1]], **kwargs)

    def test_default_result_matches_legacy_call(self):
        base = self._run()
        explicit = self._run(invest=1.0, exhaust=True)
        self.assertEqual(explicit, base)
        # 默认读数钉住：全仓买满、现金 0、9 笔委托。
        self.assertEqual(base["cash_left"], 0.0)
        self.assertEqual(base["trades"], 9)
        self.assertEqual(base["invest"], 1.0)
        self.assertIs(base["exhaust"], True)
        self.assertTrue(all(value == 1000.0 for _, value in base["nav"]))

    def test_invest_half_holds_half_cash(self):
        result = self._run(invest=0.5)
        self.assertEqual(result["invest"], 0.5)
        self.assertEqual(result["cash_left"], 500.0)
        self.assertEqual(result["trades"], 9)
        self.assertTrue(all(value == 1000.0 for _, value in result["nav"]))

    def test_no_exhaust_difference_is_the_remainder_only(self):
        on = self._run(invest=0.5)
        off = self._run(invest=0.5, exhaust=False)
        self.assertEqual(on["cash_left"], 500.0)
        self.assertEqual(off["cash_left"], 700.0)
        self.assertIs(off["exhaust"], False)
        # 净值完全一样，只是现金 / 持仓构成不同；差额正好是余数 200 元。
        self.assertEqual(on["nav"], off["nav"])
        self.assertEqual(off["cash_left"] - on["cash_left"], 200.0)

    def test_cost_path_respects_invest_ceiling(self):
        prices = {"AAA": {"2024-01-02": 1.0},
                  "BBB": {"2024-01-02": 1.0},
                  "CCC": {"2024-01-02": 1.0}}
        result = br.simulate(prices, ["2024-01-02"], 1000.0, invest=0.5,
                             cost_bps=30, slippage_bps=10)
        # 500 元额度只买得起 a/b 各 200 股，c 被额度挡掉、没有成交。
        self.assertEqual(result["trades"], 2)
        self.assertAlmostEqual(result["cash_left"], 598.3988, places=5)
        spend = 1000.0 - result["cash_left"]
        self.assertLessEqual(spend, 500.0 + 1e-9)
        self.assertGreater(spend, 400.0)
        # 对照全仓：同样成本下买得更多、剩的现金更少。
        full = br.simulate(prices, ["2024-01-02"], 1000.0,
                           cost_bps=30, slippage_bps=10)
        self.assertLess(full["cash_left"], result["cash_left"])

    def test_invalid_invest_reports_effective_one(self):
        base = self._run()
        for bad in (None, True, 0, 2.0, float("nan")):
            with self.subTest(invest=bad):
                result = self._run(invest=bad)
                self.assertEqual(result, base)
                self.assertEqual(result["invest"], 1.0)

    def test_max_names_still_limits_holdings(self):
        prices = {code: {"2024-01-02": 1.0}
                  for code in ("AAA", "BBB", "CCC")}
        result = br.simulate(prices, ["2024-01-02"], 1000.0,
                             max_names=1, invest=0.5)
        self.assertEqual(result["cash_left"], 500.0)
        self.assertEqual(result["trades"], 1)
        self.assertEqual(result["nav"], [("2024-01-02", 1000.0)])


class BasketInvestReportTest(unittest.TestCase):
    """`format_report` / `format_segments` 的仓位摘要行。"""

    RESULT = {"ret": 10.0, "dd": 5.0, "calmar": 2.0, "trades": 4,
              "cash_left": 100.0}
    BORDER = "+------------+------------+"
    EXPECTED = "\n".join([
        BORDER,
        "| metric     | actual     |",
        BORDER,
        "| ret        |    +10.00% |",
        "| dd         |     +5.00% |",
        "| calmar     |     +2.000 |",
        "| trades     |          4 |",
        "| cash_left  |     100.00 |",
        BORDER,
    ])

    def test_default_report_is_byte_identical(self):
        self.assertEqual(br.format_report(self.RESULT, None), self.EXPECTED)
        self.assertEqual(
            br.format_report(self.RESULT, None, invest=1.0, exhaust=True),
            self.EXPECTED)
        # result 里带着默认的 invest/exhaust 也不改变一个字节。
        with_keys = dict(self.RESULT, invest=1.0, exhaust=True)
        self.assertEqual(br.format_report(with_keys, None), self.EXPECTED)
        self.assertNotIn("invest", self.EXPECTED)

    def test_non_default_adds_one_line_above_the_table(self):
        text = br.format_report(self.RESULT, None, invest=0.5)
        lines = text.splitlines()
        self.assertEqual(lines[0].rstrip(), "invest 0.50")
        self.assertEqual("\n".join(lines[1:]), self.EXPECTED)

    def test_exhaust_off_is_called_out(self):
        text = br.format_report(self.RESULT, None, invest=0.8, exhaust=False)
        self.assertEqual(text.splitlines()[0].rstrip(),
                         "invest 0.80 (exhaust off)")

    def test_report_reads_invest_from_result(self):
        result = dict(self.RESULT, invest=0.5, exhaust=False)
        text = br.format_report(result, None)
        self.assertTrue(text.startswith("invest 0.50 (exhaust off)"))

    def test_cost_and_invest_headers_stack_with_equal_width(self):
        text = br.format_report(self.RESULT, None, cost_bps=3,
                                slippage_bps=10, invest=0.8, exhaust=False)
        lines = text.splitlines()
        self.assertEqual(lines[0].rstrip(), "cost 3bp + slip 10bp")
        self.assertEqual(lines[1].rstrip(), "invest 0.80 (exhaust off)")
        self.assertEqual(lines[2], self.BORDER)
        self.assertEqual(len({len(line) for line in lines[:3]}), 1)

    def test_segments_report_header(self):
        records = [{"label": "2024-01-01_2024-04-01", "ret": 5.0,
                    "dd": 2.0, "calmar": 2.5, "trades": 4,
                    "cash_left": 100.0, "names": 2}]
        default = br.format_segments(records)
        self.assertNotIn("invest", default)
        self.assertEqual(default,
                         br.format_segments(records, invest=1.0,
                                            exhaust=True))
        text = br.format_segments(records, invest=0.8, exhaust=False)
        self.assertTrue(text.startswith("invest 0.80 (exhaust off)"))


class BasketInvestCliTest(unittest.TestCase):
    """CLI 的 `--invest` / `--no-exhaust`：校验、现金留存与 JSON。"""

    DATES = ["2024-01-02"]

    def _codes_file(self, directory: str) -> str:
        path = os.path.join(directory, "codes.txt")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("AAA\nBBB\nCCC\n")
        return path

    @staticmethod
    def _flat_prices(price: float, dates: list[str]) -> dict:
        return {code: {day: price for day in dates}
                for code in ("AAA", "BBB", "CCC")}

    def _run(self, extra: list[str], *, prices: dict | None = None,
             dates: list[str] | None = None,
             start: str = "2024-01-02", end: str = "2024-01-02",
             json_path: str | None = None, codes: str | None = None):
        dates = dates if dates is not None else list(self.DATES)
        prices = prices if prices is not None \
            else self._flat_prices(3.0, dates)
        out, err = io.StringIO(), io.StringIO()
        tmp = None
        if codes is None:
            tmp = tempfile.TemporaryDirectory()
            codes = self._codes_file(tmp.name)
        try:
            argv = ["--codes-file", codes, "--start", start,
                    "--end", end] + extra
            if json_path is not None:
                argv += ["--json", json_path]
            with mock.patch.object(br, "_load_prices", return_value=prices), \
                    mock.patch.object(br, "_load_calendar",
                                      return_value=dates), \
                    mock.patch.object(br, "_theoretical",
                                      return_value=None), \
                    contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                rc = br.main(argv)
        finally:
            if tmp is not None:
                tmp.cleanup()
        return rc, out.getvalue(), err.getvalue()

    def test_parser_defaults(self):
        args = br.build_parser().parse_args([
            "--codes-file", "x", "--start", "2024-01-01",
            "--end", "2024-01-31",
        ])
        self.assertEqual(args.invest, 1.0)
        self.assertIs(args.exhaust, True)

    def test_invalid_invest_returns_2(self):
        for value in ("0", "1.5", "-0.5", "nan", "inf"):
            with self.subTest(invest=value):
                rc, _, err = self._run(["--invest", value])
                self.assertEqual(rc, 2)
                self.assertIn("usage", err.lower())

    def test_no_exhaust_keeps_remainder_cash(self):
        rc, out, err = self._run(["--cash", "1200"])
        self.assertEqual(rc, 0, err)
        self.assertIn("cash left: 0.00", out)
        rc, out, err = self._run(["--cash", "1200", "--no-exhaust"])
        self.assertEqual(rc, 0, err)
        self.assertIn("cash left: 300.00", out)

    def test_invest_option_keeps_cash(self):
        prices = self._flat_prices(1.0, list(self.DATES))
        rc, out, err = self._run(["--cash", "1200", "--invest", "0.5"],
                                 prices=prices)
        self.assertEqual(rc, 0, err)
        self.assertIn("cash left: 600.00", out)
        self.assertIn("invest 0.50", out)

    def test_json_default_is_byte_identical(self):
        with tempfile.TemporaryDirectory() as tmp:
            plain = os.path.join(tmp, "plain.json")
            explicit = os.path.join(tmp, "explicit.json")
            # 两次运行共用同一个 codes 路径，params 里的路径才不会变化。
            codes = self._codes_file(tmp)
            rc, _, err = self._run([], json_path=plain, codes=codes)
            self.assertEqual(rc, 0, err)
            rc, _, err = self._run(["--invest", "1.0"], json_path=explicit,
                                   codes=codes)
            self.assertEqual(rc, 0, err)
            with open(plain, "rb") as handle:
                plain_bytes = handle.read()
            with open(explicit, "rb") as handle:
                explicit_bytes = handle.read()
            payload = json.loads(plain_bytes)
        self.assertEqual(plain_bytes, explicit_bytes)
        self.assertNotIn("invest", payload["params"])
        self.assertNotIn("exhaust", payload["params"])
        self.assertNotIn("invest", payload["result"])
        self.assertNotIn("exhaust", payload["result"])

    def test_json_non_default_records_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_path = os.path.join(tmp, "basket.json")
            rc, _, err = self._run(
                ["--cash", "1000", "--invest", "0.5", "--no-exhaust"],
                json_path=out_path)
            self.assertEqual(rc, 0, err)
            with open(out_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        self.assertEqual(payload["params"]["invest"], 0.5)
        self.assertIs(payload["params"]["exhaust"], False)
        self.assertNotIn("invest", payload["result"])
        self.assertNotIn("exhaust", payload["result"])

    def test_segment_report_shows_invest_header(self):
        dates = ["2024-01-02", "2024-04-02"]
        prices = self._flat_prices(1.0, dates)
        rc, out, err = self._run(
            ["--segment-months", "3", "--step-months", "1",
             "--invest", "0.5"],
            prices=prices, dates=dates,
            start="2024-01-01", end="2024-04-02")
        self.assertEqual(rc, 0, err)
        self.assertIn("invest 0.50", out)
        self.assertIn("segments: 2", out)

        rc, out, err = self._run(
            ["--segment-months", "3", "--step-months", "1"],
            prices=prices, dates=dates,
            start="2024-01-01", end="2024-04-02")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("invest", out)


class BasketPickTest(unittest.TestCase):
    """`--pick` / `--seed`：默认顺序口径与确定性随机抽样。"""

    CODES = ("AAA", "BBB", "CCC", "DDD", "EEE")

    @classmethod
    def _prices(cls, price: float = 1.0) -> dict[str, float]:
        return {code: price for code in cls.CODES}

    def test_pick_mode_normalization(self):
        self.assertEqual(br._pick_mode(None), "order")
        self.assertEqual(br._pick_mode("random"), "random")
        self.assertEqual(br._pick_mode(" RANDOM "), "random")
        self.assertEqual(br._pick_mode("bogus"), "order")
        self.assertEqual(br._pick_mode(3), "order")

    def test_default_matches_order(self):
        prices = self._prices()
        self.assertEqual(br.allocate(5000.0, prices, 100, 2),
                         br.allocate(5000.0, prices, 100, 2, pick="order"))

    def test_random_pick_is_deterministic(self):
        prices = self._prices()
        first = br.allocate(5000.0, prices, 100, 2, pick="random", seed=7,
                            pick_key="2024-01-02")
        second = br.allocate(5000.0, prices, 100, 2, pick="random", seed=7,
                             pick_key="2024-01-02")
        self.assertEqual(first, second)
        self.assertLessEqual(len(first), 2)
        self.assertTrue(set(first) <= set(self.CODES))

    def test_random_pick_varies_across_seeds(self):
        prices = self._prices()
        picks = {
            frozenset(br.allocate(5000.0, prices, 100, 2, pick="random",
                                  seed=seed, pick_key="2024-01-02"))
            for seed in range(1, 12)
        }
        self.assertGreater(len(picks), 1)

    def test_random_without_seed_falls_back_to_order(self):
        prices = self._prices()
        self.assertEqual(
            br.allocate(5000.0, prices, 100, 2, pick="random", seed=None),
            br.allocate(5000.0, prices, 100, 2))

    def test_simulate_records_pick_fields(self):
        dates = ["2024-01-02", "2024-01-03"]
        prices = {code: {day: 1.0 for day in dates} for code in self.CODES}
        default = br.simulate(prices, dates, 5000.0, max_names=2)
        self.assertEqual(default["pick"], "order")
        self.assertIsNone(default["seed"])
        chosen = br.simulate(prices, dates, 5000.0, max_names=2,
                             pick="random", seed=5)
        self.assertEqual(chosen["pick"], "random")
        self.assertEqual(chosen["seed"], 5)

    def test_report_header_only_for_random(self):
        result = {"ret": 1.0, "dd": 2.0, "calmar": 0.5, "trades": 3,
                  "cash_left": 10.0}
        self.assertNotIn("pick", br.format_report(result, None))
        text = br.format_report(dict(result, pick="random", seed=101), None)
        self.assertTrue(text.startswith("pick random seed=101"))


class BasketPickCliTest(unittest.TestCase):
    """CLI 的 `--pick` / `--seed`：校验、透传与 JSON。"""

    DATES = ["2024-01-02"]

    def _codes_file(self, directory: str) -> str:
        path = os.path.join(directory, "codes.txt")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("AAA\nBBB\nCCC\n")
        return path

    def _run(self, extra: list[str], *, json_path: str | None = None):
        dates = list(self.DATES)
        prices = {code: {day: 3.0 for day in dates}
                  for code in ("AAA", "BBB", "CCC")}
        out, err = io.StringIO(), io.StringIO()
        tmp = tempfile.TemporaryDirectory()
        try:
            argv = ["--codes-file", self._codes_file(tmp.name),
                    "--start", "2024-01-02", "--end", "2024-01-02"] + extra
            if json_path is not None:
                argv += ["--json", json_path]
            with mock.patch.object(br, "_load_prices", return_value=prices), \
                    mock.patch.object(br, "_load_calendar",
                                      return_value=dates), \
                    mock.patch.object(br, "_theoretical",
                                      return_value=None), \
                    contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                rc = br.main(argv)
        finally:
            tmp.cleanup()
        return rc, out.getvalue(), err.getvalue()

    def test_parser_defaults(self):
        args = br.build_parser().parse_args([
            "--codes-file", "x", "--start", "2024-01-01",
            "--end", "2024-01-31",
        ])
        self.assertEqual(args.pick, "order")
        self.assertIsNone(args.seed)

    def test_random_requires_seed(self):
        rc, _, err = self._run(["--pick", "random"])
        self.assertEqual(rc, 2)
        self.assertIn("seed", err)

    def test_unknown_pick_is_rejected(self):
        rc, _, err = self._run(["--pick", "shuffle"])
        self.assertEqual(rc, 2)
        self.assertIn("invalid", err.lower())

    def test_random_seed_reaches_report(self):
        rc, out, err = self._run(["--pick", "random", "--seed", "101"])
        self.assertEqual(rc, 0, err)
        self.assertIn("pick random seed=101", out)

    def test_json_omits_pick_when_default(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "out.json")
            rc, _, err = self._run([], json_path=path)
            self.assertEqual(rc, 0, err)
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        self.assertNotIn("pick", payload["params"])
        self.assertNotIn("seed", payload["params"])
        self.assertNotIn("pick", payload["result"])

    def test_json_records_random_pick(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "out.json")
            rc, _, err = self._run(["--pick", "random", "--seed", "3"],
                                   json_path=path)
            self.assertEqual(rc, 0, err)
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        self.assertEqual(payload["params"]["pick"], "random")
        self.assertEqual(payload["params"]["seed"], 3)
        self.assertNotIn("pick", payload["result"])


class BasketPlanLookupTest(unittest.TestCase):
    """暴露计划的取点语义：最后一个 ≤ 当日的点、精确命中、晚开始回落投资。"""

    POINTS = br._plan_points([("2024-02-01", 0.4), ("2024-03-01", 0.9)])

    @staticmethod
    def _flat(days: list[str], price: float = 1.0) -> dict:
        return {code: {day: price for day in days}
                for code in ("AAA", "BBB")}

    def test_point_before_and_after_rebalance_date(self):
        # 再平衡日落在两个点之间：用前一个点的比例，而不是后面那个。
        self.assertEqual(br._plan_ratio(self.POINTS, "2024-02-15"), 0.4)
        # 过了最后一个点之后一直沿用最后一个点（计划不会「过期」）。
        self.assertEqual(br._plan_ratio(self.POINTS, "2024-06-30"), 0.9)

    def test_exact_date_match_uses_that_point(self):
        self.assertEqual(br._plan_ratio(self.POINTS, "2024-02-01"), 0.4)
        self.assertEqual(br._plan_ratio(self.POINTS, "2024-03-01"), 0.9)

    def test_plan_starting_later_falls_back_to_invest(self):
        # 计划 2 月才开始：1 月的日期取不到点，回落到调用方给的投资比例。
        points = br._plan_points([("2024-02-01", 0.4)])
        self.assertEqual(br._plan_ratio(points, "2024-01-02", 0.3), 0.3)
        self.assertEqual(br._plan_ratio(points, "2024-02-01", 0.3), 0.4)

    def test_same_day_later_point_wins(self):
        # 同一天给了两个点：后写的覆盖先写的（文档承诺的语义）。
        points = br._plan_points([("2024-02-01", 0.4), ("2024-02-01", 0.7)])
        self.assertEqual(br._plan_ratio(points, "2024-02-01"), 0.7)

    def test_simulate_falls_back_to_invest_before_plan_starts(self):
        days = ["2024-01-02", "2024-02-01"]
        result = br.simulate(
            self._flat(days), days, 1000.0, rebalance=["2024-02-01"],
            exposure_plan=[("2024-02-01", 0.5)])
        # 1 月建仓日没有计划点 -> 回落 invest=1.0 全仓（1000 花光）；
        # 2 月再平衡日计划 0.5 -> 只投 500，留 500 现金。
        self.assertEqual(result["cash_left"], 500.0)
        self.assertEqual(result["trades"], 6)
        self.assertEqual(result["exposure_mean"], 0.75)
        self.assertEqual(result["exposure_min"], 0.5)
        self.assertEqual(result["exposure_max"], 1.0)

    def test_dict_shaped_plan_and_name(self):
        days = ["2024-01-02"]
        plan = {"name": "half-book", "points": [["2024-01-02", 0.5]]}
        result = br.simulate(self._flat(days), days, 1000.0,
                             exposure_plan=plan)
        self.assertEqual(result["exposure_plan_name"], "half-book")
        self.assertEqual(result["cash_left"], 500.0)
        self.assertEqual(result["exposure_mean"], 0.5)
        # 列表形状没有名字：名称只从 dict 的 "name" 来。
        self.assertIsNone(br.simulate(
            self._flat(days), days, 1000.0,
            exposure_plan=[("2024-01-02", 0.5)])["exposure_plan_name"])


class BasketPlanCashTest(unittest.TestCase):
    """比例 0 的现金语义：清仓后不再买入，nav 与 trades 都要对得上。"""

    DAYS = ["2024-01-02", "2024-02-01", "2024-03-01"]
    REBALANCE = ["2024-02-01", "2024-03-01"]

    @classmethod
    def _flat(cls, days: list[str], price: float = 1.0) -> dict:
        return {code: {day: price for day in days}
                for code in ("AAA", "BBB")}

    def test_zero_ratio_sells_everything_and_buys_nothing(self):
        result = br.simulate(
            self._flat(self.DAYS), self.DAYS, 1000.0,
            rebalance=self.REBALANCE,
            exposure_plan={"name": "cash-out",
                           "points": [["2024-02-01", 0.0]]})
        # 1 月全仓买入（2 笔），2 月清仓（2 笔卖出）、比例 0 不再买，3 月空仓。
        self.assertEqual(result["trades"], 4)
        self.assertEqual(result["cash_left"], 1000.0)
        self.assertEqual([value for _, value in result["nav"]],
                         [1000.0, 1000.0, 1000.0])
        # 用到的比例是 [1.0, 0.0, 0.0]（计划从 2 月起一直生效）。
        self.assertEqual(result["exposure_mean"], 0.33333333)
        self.assertEqual(result["exposure_min"], 0.0)
        self.assertEqual(result["exposure_plan_name"], "cash-out")

    def test_ratio_zero_on_build_day_keeps_cash(self):
        single = ["2024-01-02"]
        result = br.simulate(self._flat(single), single, 1000.0,
                             exposure_plan=[("2024-01-02", 0.0)])
        self.assertEqual(result["trades"], 0)
        self.assertEqual(result["cash_left"], 1000.0)
        self.assertEqual(result["nav"], [("2024-01-02", 1000.0)])
        self.assertEqual(result["exposure_mean"], 0.0)
        self.assertEqual(br._exposure_header(result["exposure_mean"],
                                             result["exposure_min"],
                                             result["exposure_max"]),
                         "plan regime (mean 0.00, min 0.00, max 0.00)")

    def test_mean_min_max_over_used_ratios(self):
        days = ["2024-01-02", "2024-02-01"]
        result = br.simulate(
            self._flat(days), days, 1000.0, rebalance=["2024-02-01"],
            exposure_plan=[("2024-02-01", 0.5)])
        # 用到的比例 [1.0, 0.5]：均值 0.75，极值 0.5 / 1.0。
        self.assertEqual(result["exposure_mean"], 0.75)
        self.assertEqual(result["exposure_min"], 0.5)
        self.assertEqual(result["exposure_max"], 1.0)
        report = br.format_report(result, None)
        self.assertTrue(report.startswith(
            "plan regime (mean 0.75, min 0.50, max 1.00)"))


class BasketPlanNormalizeTest(unittest.TestCase):
    """归一化：坏点跳过、比例夹到 [0, 1]、空计划等同没有计划。"""

    def test_bad_points_are_skipped_and_ratios_clamped(self):
        raw = [
            ("2024-01-05", 1.7),     # 上界外 -> 夹到 1.0
            ("2024-01-03", -0.2),    # 下界外 -> 夹到 0.0
            ("2024-01-04", "0.25"),  # 数字字符串可用
            ("2024/01/06", 0.5),     # 非 ISO 日期 -> 跳过
            ("2024-01-07", float("nan")),
            ("2024-01-08", None),
            ("2024-01-09", "abc"),
            ("2024-01-10", True),    # bool 不算数字
            ("2024-01-11",),         # 只有一个元素
        ]
        self.assertEqual(br._plan_points(raw),
                         [("2024-01-03", 0.0), ("2024-01-04", 0.25),
                          ("2024-01-05", 1.0)])

    def test_no_usable_points_is_no_plan(self):
        for raw in (None, [], {}, {"name": "x"}, "junk",
                    [["bad", 0.5]], [("2024-01-02", "abc")]):
            with self.subTest(plan=raw):
                self.assertEqual(br._plan_points(raw), [])
        prices = {"AAA": {"2024-01-02": 1.0}}
        plain = br.simulate(prices, ["2024-01-02"], 1000.0)
        broken = br.simulate(prices, ["2024-01-02"], 1000.0,
                             exposure_plan={"name": "broken", "points": []})
        # 空计划严格等价于旧路径：连 name 都不回显。
        self.assertEqual(broken["trades"], plain["trades"])
        self.assertEqual(broken["cash_left"], plain["cash_left"])
        self.assertIsNone(broken["exposure_plan_name"])
        self.assertIsNone(broken["exposure_mean"])

    def test_name_requires_dict_shape(self):
        self.assertIsNone(br._exposure_plan_name([("2024-01-02", 0.5)]))
        self.assertIsNone(br._exposure_plan_name({"name": "   "}))
        self.assertIsNone(br._exposure_plan_name({"name": None}))
        self.assertEqual(br._exposure_plan_name({"name": " booked "}),
                         "booked")

    def test_default_result_exposes_none_stats(self):
        result = br.simulate({"AAA": {"2024-01-02": 1.0}}, ["2024-01-02"],
                             1000.0)
        for key in ("exposure_plan_name", "exposure_mean",
                    "exposure_min", "exposure_max"):
            self.assertIn(key, result)
            self.assertIsNone(result[key])


class BasketPlanReportTest(unittest.TestCase):
    """报表：有计划才多一行 `plan regime (...)`，默认文本逐字节不变。"""

    RESULT = {"ret": 10.0, "dd": 5.0, "calmar": 2.0, "trades": 4,
              "cash_left": 100.0}
    BORDER = "+------------+------------+"
    EXPECTED = "\n".join([
        BORDER,
        "| metric     | actual     |",
        BORDER,
        "| ret        |    +10.00% |",
        "| dd         |     +5.00% |",
        "| calmar     |     +2.000 |",
        "| trades     |          4 |",
        "| cash_left  |     100.00 |",
        BORDER,
    ])

    def test_header_only_when_plan_used(self):
        plain = br.format_report(dict(self.RESULT), None)
        self.assertNotIn("plan regime", plain)
        planned = dict(self.RESULT, exposure_mean=0.72, exposure_min=0.35,
                       exposure_max=1.0)
        text = br.format_report(planned, None)
        self.assertTrue(text.startswith(
            "plan regime (mean 0.72, min 0.35, max 1.00)"))
        # 摘要行在表格上方，表格本体不变。
        self.assertIn(self.BORDER, text)
        self.assertTrue(text.endswith(self.EXPECTED))

    def test_missing_min_max_lists_available_parts(self):
        self.assertEqual(br._exposure_header(0.5), "plan regime (mean 0.50)")
        self.assertEqual(br._exposure_header(0.5, 0.25),
                         "plan regime (mean 0.50, min 0.25)")
        self.assertEqual(br._exposure_header(None), "")

    def test_default_report_text_is_byte_identical(self):
        # 旧结果 dict（没有 exposure_* 键）必须逐字节等于旧文本。
        self.assertEqual(br.format_report(dict(self.RESULT), None),
                         self.EXPECTED)
        # 新结果 dict 带 exposure_*=None：同样逐字节相同，且不加 plan 行。
        with_none = dict(self.RESULT, exposure_plan_name=None,
                         exposure_mean=None, exposure_min=None,
                         exposure_max=None)
        self.assertEqual(br.format_report(with_none, None), self.EXPECTED)

    def test_segment_report_shows_plan_header(self):
        records = [{"label": "2024-01-01_2024-02-01", "ret": 1.0, "dd": 0.0,
                    "calmar": None, "trades": 2, "cash_left": 0.0,
                    "names": 2}]
        self.assertNotIn("plan regime", br.format_segments(records))
        text = br.format_segments(records, exposure_mean=0.72,
                                  exposure_min=0.35, exposure_max=1.0)
        self.assertTrue(text.startswith(
            "plan regime (mean 0.72, min 0.35, max 1.00)"))
        self.assertIn("| label", text)


class BasketPlanCliTest(unittest.TestCase):
    """CLI 的 `--exposure-plan`：文件错误 rc 2、计划优先、JSON 与分段表头。"""

    DATES = ["2024-01-02"]

    @staticmethod
    def _codes_file(directory: str) -> str:
        path = os.path.join(directory, "codes.txt")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("AAA\nBBB\nCCC\n")
        return path

    @staticmethod
    def _plan_file(directory: str, payload) -> str:
        path = os.path.join(directory, "plan.json")
        with open(path, "w", encoding="utf-8") as handle:
            if isinstance(payload, str):
                handle.write(payload)
            else:
                json.dump(payload, handle)
        return path

    @staticmethod
    def _flat(price: float, dates: list[str]) -> dict:
        return {code: {day: price for day in dates}
                for code in ("AAA", "BBB", "CCC")}

    def _run(self, extra: list[str], *, prices: dict | None = None,
             dates: list[str] | None = None, start: str | None = None,
             end: str | None = None, json_path: str | None = None,
             codes: str | None = None):
        dates = dates if dates is not None else list(self.DATES)
        start = dates[0] if start is None else start
        end = dates[-1] if end is None else end
        prices = prices if prices is not None \
            else self._flat(3.0, dates)
        out, err = io.StringIO(), io.StringIO()
        tmp = None
        if codes is None:
            tmp = tempfile.TemporaryDirectory()
            codes = self._codes_file(tmp.name)
        try:
            argv = ["--codes-file", codes, "--start", start,
                    "--end", end] + extra
            if json_path is not None:
                argv += ["--json", json_path]
            with mock.patch.object(br, "_load_prices", return_value=prices), \
                    mock.patch.object(br, "_load_calendar",
                                      return_value=dates), \
                    mock.patch.object(br, "_theoretical",
                                      return_value=None), \
                    contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                rc = br.main(argv)
        finally:
            if tmp is not None:
                tmp.cleanup()
        return rc, out.getvalue(), err.getvalue()

    def test_missing_plan_file_returns_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "nope.json")
            rc, out, err = self._run(["--exposure-plan", missing])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("usage", err.lower())
        self.assertIn("--exposure-plan", err)

    def test_malformed_json_returns_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            broken = self._plan_file(tmp, "{not json")
            rc, out, err = self._run(["--exposure-plan", broken])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("usage", err.lower())
        self.assertIn("JSON", err)

    def test_plan_without_points_returns_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty = self._plan_file(tmp, {"name": "x", "points": []})
            rc, _, err = self._run(["--exposure-plan", empty])
        self.assertEqual(rc, 2)
        self.assertIn("usage", err.lower())
        self.assertIn("--exposure-plan", err)

    def test_plan_wins_over_invest_and_warns_once(self):
        prices = self._flat(1.0, list(self.DATES))
        with tempfile.TemporaryDirectory() as tmp:
            plan = self._plan_file(
                tmp, {"name": "half", "points": [["2024-01-02", 0.2]]})
            rc, out, err = self._run(
                ["--cash", "1000", "--exposure-plan", plan,
                 "--invest", "0.5"], prices=prices)
        self.assertEqual(rc, 0, err)
        self.assertIn("plan regime (mean 0.20, min 0.20, max 0.20)", out)
        # 计划 0.2 胜出（若 --invest 0.5 生效会留下 500 现金）。
        self.assertIn("cash left: 800.00", out)
        self.assertEqual(err.count("warning:"), 1)
        self.assertIn("--exposure-plan", err)

    def test_no_warning_with_default_invest(self):
        prices = self._flat(1.0, list(self.DATES))
        with tempfile.TemporaryDirectory() as tmp:
            plan = self._plan_file(tmp, [["2024-01-02", 0.5]])
            rc, out, err = self._run(["--cash", "1000",
                                      "--exposure-plan", plan],
                                     prices=prices)
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        self.assertIn("cash left: 500.00", out)

    def test_json_params_only_when_plan_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            codes = self._codes_file(tmp)
            plan = self._plan_file(
                tmp, {"name": "half", "points": [["2024-01-02", 0.2]]})
            with_path = os.path.join(tmp, "with.json")
            plain_path = os.path.join(tmp, "plain.json")
            rc, _, err = self._run(["--cash", "1000",
                                    "--exposure-plan", plan],
                                   json_path=with_path, codes=codes)
            self.assertEqual(rc, 0, err)
            rc, _, err = self._run(["--cash", "1000"], json_path=plain_path,
                                   codes=codes)
            self.assertEqual(rc, 0, err)
            with open(with_path, "r", encoding="utf-8") as handle:
                with_plan = json.load(handle)
            with open(plain_path, "r", encoding="utf-8") as handle:
                plain = json.load(handle)
        self.assertEqual(with_plan["params"]["plan"], "half")
        self.assertEqual(with_plan["params"]["exposure_mean"], 0.2)
        for key in ("exposure_plan_name", "exposure_mean", "exposure_min",
                    "exposure_max"):
            self.assertNotIn(key, with_plan["result"])
            self.assertNotIn(key, plain["result"])
        self.assertNotIn("plan", plain["params"])
        self.assertNotIn("exposure_mean", plain["params"])

    def test_plan_with_costs_and_random_pick(self):
        prices = self._flat(1.0, list(self.DATES))
        with tempfile.TemporaryDirectory() as tmp:
            plan = self._plan_file(
                tmp, {"name": "half", "points": [["2024-01-02", 0.5]]})
            rc, out, err = self._run(
                ["--cash", "1000", "--exposure-plan", plan,
                 "--cost-bps", "3", "--pick", "random", "--seed", "101"],
                prices=prices)
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        # 三行摘要叠加，计划在最上面（与现有 cost / pick 摘要的顺序一致）。
        self.assertTrue(out.startswith(
            "plan regime (mean 0.50, min 0.50, max 0.50)"))
        self.assertIn("cost 3bp", out)
        self.assertIn("pick random seed=101", out)
        self.assertIn("cash left: 599.88", out)

    def test_segment_mode_keeps_plan_header(self):
        dates = ["2024-01-02", "2024-04-02"]
        prices = self._flat(1.0, dates)
        with tempfile.TemporaryDirectory() as tmp:
            plan = self._plan_file(
                tmp, {"name": "half", "points": [["2024-01-01", 0.5]]})
            rc, out, err = self._run(
                ["--segment-months", "3", "--step-months", "1",
                 "--exposure-plan", plan],
                prices=prices, dates=dates)
        self.assertEqual(rc, 0, err)
        self.assertIn("plan regime (mean 0.50, min 0.50, max 0.50)", out)
        self.assertIn("segments: 2", out)


if __name__ == "__main__":
    unittest.main()
