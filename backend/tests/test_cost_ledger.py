"""``backend.scripts.cost_ledger`` 的单测：全部用临时 JSONL，不连 Mongo / docker。

覆盖四层：

1. FIFO 配对：整笔、部分卖出（费用按数量摊分）、孤儿卖单、分段独立、
   坏行 / 缺价格的计数口径；
2. 汇总：gross ≤ 0 时 ``cost_share is None``、中位数与胜率的手算值；
3. 分桶：左闭右开、边界值归属、空桶保留、``gross_per_trade`` /
   ``cost_rate`` / ``gross_pct_mean`` 的手算值；
4. 报告与 CLI：定宽 ASCII 表、``None`` 显示成 ``-``、``--json`` 结构、
   缺文件 / 坏 JSON / 非法 edges 的退出码。

跑法：``python -m unittest backend.tests.test_cost_ledger -v``
"""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from backend.scripts import cost_ledger as ledger


def _order(date, code, action, price, quantity, commission=0.0, stamp_duty=0.0):
    """一笔 order，字段与 ``backtest_walk_forward --orders`` 的产物同形。"""
    return {
        "date": date,
        "code": code,
        "action": action,
        "price": price,
        "quantity": quantity,
        "amount": (price * quantity) if isinstance(price, (int, float)) else 0,
        "commission": commission,
        "stamp_duty": stamp_duty,
        "score": 0.66,
        "features": {},
    }


def _write_jsonl(directory, segments):
    """把若干段写成 `{"label", "orders"}` 的 JSONL，返回路径。"""
    path = os.path.join(directory, "orders.jsonl")
    with open(path, "w", encoding="utf-8") as handle:
        for segment in segments:
            handle.write(json.dumps(segment, ensure_ascii=False) + "\n")
    return path


def _trade(notional, gross, cost, hold_days, buy_price=10.0, sell_price=None):
    """构造一笔已算好的 trade，供 summarize / bucket 的纯函数测试用。"""
    return {
        "label": "seg",
        "code": "000001",
        "buy_date": "2023-01-01",
        "sell_date": "2023-01-01",
        "hold_days": hold_days,
        "qty": 100,
        "buy_price": buy_price,
        "sell_price": (buy_price if sell_price is None else sell_price),
        "notional": notional,
        "gross": gross,
        "cost": cost,
        "net": round(gross - cost, 2),
    }


class CostLedgerPairingTest(unittest.TestCase):
    """``load_orders``：FIFO、部分卖出、孤儿卖单与坏行计数。"""

    def test_one_round_trip_hand_computed(self) -> None:
        """买 963 元 / 卖 1050 元：gross 87、cost 10.53、net 76.47。"""
        buy = _order("2023-01-05", "000729", "买入", 9.63, 100, 5.0, 0.0)
        sell = _order("2023-02-04", "000729", "卖出", 10.50, 100, 5.0, 0.53)

        with tempfile.TemporaryDirectory() as tmp:
            path = _write_jsonl(tmp, [{"label": "seg-1", "orders": [buy, sell]}])
            trades, stats = ledger.load_orders(path)

        self.assertEqual(len(trades), 1)
        trade = trades[0]
        self.assertEqual(
            list(trade),
            ["label", "code", "buy_date", "sell_date", "hold_days", "qty",
             "buy_price", "sell_price", "notional", "gross", "cost", "net"])
        self.assertEqual(trade["label"], "seg-1")
        self.assertEqual(trade["code"], "000729")
        self.assertEqual(trade["buy_date"], "2023-01-05")
        self.assertEqual(trade["sell_date"], "2023-02-04")
        self.assertEqual(trade["hold_days"], 30)
        self.assertEqual(trade["qty"], 100)
        self.assertAlmostEqual(trade["buy_price"], 9.63)
        self.assertAlmostEqual(trade["sell_price"], 10.50)
        self.assertAlmostEqual(trade["notional"], 963.00)
        self.assertAlmostEqual(trade["gross"], 87.00)
        self.assertAlmostEqual(trade["cost"], 10.53)
        self.assertAlmostEqual(trade["net"], 76.47)

        self.assertEqual(stats, {
            "segments": 1,
            "orders": 2,
            "trades": 1,
            "skipped_orphan_sell": 0,
            "skipped_bad_order": 0,
            "skipped_no_price": 0,
        })

    def test_partial_sell_allocates_fees_by_quantity(self) -> None:
        """买 300 卖 200：买入费用按 2/3 摊，卖出费用按 200/200 摊，剩 100 继续排队。"""
        orders = [
            _order("2023-01-05", "000001", "买入", 10.0, 300, 5.0, 0.0),
            _order("2023-01-10", "000001", "卖出", 11.0, 200, 5.0, 0.55),
            _order("2023-01-15", "000001", "卖出", 12.0, 100, 2.0, 0.30),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_jsonl(tmp, [{"label": "seg", "orders": orders}])
            trades, stats = ledger.load_orders(path)

        self.assertEqual(len(trades), 2)
        first, second = trades

        # 第一笔：5×200/300 = 3.3333 + 5.55 = 8.8833 → 8.88
        self.assertEqual(first["qty"], 200)
        self.assertAlmostEqual(first["notional"], 2000.00)
        self.assertAlmostEqual(first["gross"], 200.00)
        self.assertAlmostEqual(first["cost"], 8.88)
        self.assertAlmostEqual(first["net"], 191.12)
        self.assertEqual(first["hold_days"], 5)

        # 第二笔：5×100/300 = 1.6667 + 2.30 = 3.9667 → 3.97
        self.assertEqual(second["qty"], 100)
        self.assertAlmostEqual(second["notional"], 1000.00)
        self.assertAlmostEqual(second["gross"], 200.00)
        self.assertAlmostEqual(second["cost"], 3.97)
        self.assertAlmostEqual(second["net"], 196.03)
        self.assertEqual(second["hold_days"], 10)

        # 买入腿 5 元被两次卖出正好摊完；总成本 = 5 + 5.55 + 2.30。
        buy_fee_allocated = ((first["cost"] - 5.55) + (second["cost"] - 2.30))
        self.assertAlmostEqual(buy_fee_allocated, 5.00)
        self.assertAlmostEqual(first["cost"] + second["cost"], 12.85)
        self.assertEqual(stats["orders"], 3)
        self.assertEqual(stats["trades"], 2)

    def test_orphan_sell_is_skipped_and_not_counted(self) -> None:
        """段初持仓 / 卖光后再卖：没有买入腿的卖单一律跳过并计数。"""
        orders = [
            _order("2023-01-05", "000001", "卖出", 10.0, 100, 5.0, 0.0),
            _order("2023-01-05", "000002", "买入", 9.0, 100, 5.0, 0.0),
            _order("2023-01-09", "000002", "卖出", 10.0, 100, 5.0, 0.50),
            _order("2023-01-10", "000002", "卖出", 11.0, 100, 5.0, 0.55),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_jsonl(tmp, [{"label": "seg", "orders": orders}])
            trades, stats = ledger.load_orders(path)

        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["code"], "000002")
        self.assertEqual(stats["trades"], 1)
        self.assertEqual(stats["skipped_orphan_sell"], 2)
        self.assertEqual(stats["orders"], 4)

    def test_segments_do_not_share_fifo_queues(self) -> None:
        """上一段的未平仓买单不能和下一段的卖单配对（两段 label 不同）。"""
        segments = [
            {"label": "2023Q1", "orders": [
                _order("2023-01-05", "000001", "买入", 10.0, 100, 5.0, 0.0)]},
            {"label": "2023Q2", "orders": [
                _order("2023-04-05", "000001", "卖出", 12.0, 100, 5.0, 0.60)]},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_jsonl(tmp, segments)
            trades, stats = ledger.load_orders(path)

        self.assertEqual(trades, [])
        self.assertEqual(stats["segments"], 2)
        self.assertEqual(stats["orders"], 2)
        self.assertEqual(stats["skipped_orphan_sell"], 1)

    def test_bad_rows_and_missing_price_are_counted(self) -> None:
        """缺 code / qty=0 / price 非数值 → bad；price 缺失 → no_price。"""
        orders = [
            _order("2023-01-05", "000001", "买入", 10.0, 100, 5.0, 0.0),
            _order("2023-01-09", "000001", "卖出", 10.5, 100, 5.0, 0.53),
            {"date": "2023-01-06", "action": "买入", "price": 10, "quantity": 100},
            {"date": "2023-01-06", "code": "000002", "action": "买入",
             "price": 10, "quantity": 0},
            {"date": "2023-01-06", "code": "000003", "action": "买入",
             "price": "abc", "quantity": 100},
            {"date": "2023-01-06", "code": "000004", "action": "买入",
             "quantity": 100},
            {"date": "2023-01-06", "code": "000005", "action": "买入",
             "price": 10, "quantity": 100, "commission": 5},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_jsonl(tmp, [{"label": "seg", "orders": orders}])
            trades, stats = ledger.load_orders(path)

        self.assertEqual(len(trades), 1)
        self.assertEqual(stats["orders"], 7)
        self.assertEqual(stats["trades"], 1)
        self.assertEqual(stats["skipped_bad_order"], 3)
        self.assertEqual(stats["skipped_no_price"], 1)
        self.assertEqual(stats["skipped_orphan_sell"], 0)

    def test_action_match_uses_substring_not_equality(self) -> None:
        """`action` 含「买」/「卖」即可，不要求刚好等于「买入」/「卖出」。"""
        orders = [
            _order("2023-01-05", "000001", "买入(开仓)", 10.0, 100, 5.0, 0.0),
            _order("2023-01-09", "000001", "卖出(平仓)", 10.5, 100, 5.0, 0.53),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_jsonl(tmp, [{"label": "seg", "orders": orders}])
            trades, _stats = ledger.load_orders(path)

        self.assertEqual(len(trades), 1)
        self.assertAlmostEqual(trades[0]["gross"], 50.00)


class CostLedgerSummaryTest(unittest.TestCase):
    """``summarize``：比例口径与空样本。"""

    def test_negative_gross_has_no_cost_share(self) -> None:
        """gross ≤ 0 时 cost_share 必须是 None，不能拿绝对值凑比例。"""
        trades = [_trade(notional=1000, gross=-10, cost=2, hold_days=5)]
        summary = ledger.summarize(trades)

        self.assertEqual(summary["n"], 1)
        self.assertAlmostEqual(summary["gross"], -10.00)
        self.assertAlmostEqual(summary["cost"], 2.00)
        self.assertAlmostEqual(summary["net"], -12.00)
        self.assertIsNone(summary["cost_share"])
        self.assertAlmostEqual(summary["cost_per_trade_median"], 2.00)
        self.assertAlmostEqual(summary["cost_rate_median"], 0.002)
        self.assertAlmostEqual(summary["gross_win_rate"], 0.0)

    def test_median_cost_rate_and_win_rate(self) -> None:
        """三笔的手算中位数：cost 10、cost/notional 0.01、胜率 2/3。"""
        trades = [
            _trade(notional=2000, gross=50, cost=30, hold_days=30),
            _trade(notional=1000, gross=-10, cost=2, hold_days=5),
            _trade(notional=1000, gross=30, cost=10, hold_days=10),
        ]
        summary = ledger.summarize(trades)

        self.assertEqual(summary["n"], 3)
        self.assertAlmostEqual(summary["gross"], 70.00)
        self.assertAlmostEqual(summary["cost"], 42.00)
        self.assertAlmostEqual(summary["net"], 28.00)
        self.assertAlmostEqual(summary["cost_share"], 0.6)
        self.assertAlmostEqual(summary["cost_per_trade_median"], 10.00)
        self.assertAlmostEqual(summary["cost_rate_median"], 0.01)
        self.assertAlmostEqual(summary["gross_win_rate"], 2 / 3)

    def test_empty_trades(self) -> None:
        """没有成交：数量 / 金额是 0，比例与中位数是 None（不是 0）。"""
        summary = ledger.summarize([])
        self.assertEqual(summary["n"], 0)
        self.assertAlmostEqual(summary["gross"], 0.0)
        self.assertAlmostEqual(summary["cost"], 0.0)
        self.assertAlmostEqual(summary["net"], 0.0)
        self.assertIsNone(summary["cost_share"])
        self.assertIsNone(summary["cost_per_trade_median"])
        self.assertIsNone(summary["cost_rate_median"])
        self.assertIsNone(summary["gross_win_rate"])


class CostLedgerBucketTest(unittest.TestCase):
    """分桶：左闭右开、边界、空桶与手算比率。"""

    def test_notional_buckets_are_left_closed_and_keep_empty(self) -> None:
        trades = [
            _trade(notional=100, gross=5, cost=1, hold_days=1),
            _trade(notional=500, gross=10, cost=1, hold_days=1),     # 边界 500
            _trade(notional=700, gross=20, cost=2, hold_days=1),     # 边界 700
            _trade(notional=1299, gross=10, cost=1, hold_days=1),
            _trade(notional=1300, gross=30, cost=3, hold_days=1),    # 边界 1300
        ]
        buckets = ledger.bucket_by_notional(trades)

        self.assertEqual(len(buckets), 6)
        self.assertEqual([(b["lo"], b["hi"]) for b in buckets], [
            (0, 500), (500, 700), (700, 900), (900, 1100),
            (1100, 1300), (1300, None),
        ])

        self.assertEqual(buckets[0]["n"], 1)
        self.assertAlmostEqual(buckets[0]["gross_per_trade"], 5.00)
        self.assertAlmostEqual(buckets[0]["cost_rate"], 0.01)

        self.assertEqual(buckets[1]["n"], 1)                     # 500 不在 [0,500)
        self.assertAlmostEqual(buckets[1]["gross"], 10.00)
        self.assertAlmostEqual(buckets[1]["cost_rate"], 1 / 500)

        self.assertEqual(buckets[2]["n"], 1)                     # 700 不在 [500,700)
        self.assertEqual(buckets[3]["n"], 0)                     # 空桶保留
        for key in ("gross", "cost", "net", "gross_per_trade", "cost_rate"):
            self.assertIsNone(buckets[3][key], key)

        self.assertEqual(buckets[4]["n"], 1)
        self.assertEqual(buckets[5]["n"], 1)                     # 1300 不在 [1100,1300)
        self.assertAlmostEqual(buckets[5]["gross_per_trade"], 30.00)

    def test_hold_buckets_boundaries_and_gross_pct_mean(self) -> None:
        trades = [
            _trade(1000, 10, 1, 0, buy_price=10, sell_price=12),    # +20%
            _trade(1000, 20, 2, 14, buy_price=10, sell_price=11),   # +10%
            _trade(1000, 30, 3, 15, buy_price=10, sell_price=10.5),
            _trade(1000, 40, 4, 29, buy_price=10, sell_price=10.5),
            _trade(1000, 50, 5, 30, buy_price=10, sell_price=10.5),
            _trade(1000, 60, 6, 45, buy_price=10, sell_price=10.5),
            _trade(1000, 70, 7, 60, buy_price=10, sell_price=10.5),
            _trade(1000, 80, 8, 90, buy_price=10, sell_price=10.5),
        ]
        buckets = ledger.bucket_by_hold(trades)

        self.assertEqual(len(buckets), 6)
        self.assertEqual([b["n"] for b in buckets], [2, 2, 1, 1, 1, 1])
        self.assertEqual(buckets[-1]["hi"], None)
        self.assertEqual(buckets[0]["lo"], 0)
        self.assertEqual(buckets[1]["lo"], 15)                   # 15 不在 [0,15)

        first = buckets[0]
        self.assertAlmostEqual(first["gross"], 30.00)
        self.assertAlmostEqual(first["cost"], 3.00)
        self.assertAlmostEqual(first["net"], 27.00)
        self.assertAlmostEqual(first["gross_per_trade"], 15.00)
        self.assertAlmostEqual(first["cost_rate"], 3 / 2000)
        self.assertAlmostEqual(first["gross_pct_mean"], 15.00)

        second = buckets[1]
        self.assertAlmostEqual(second["gross_per_trade"], 35.00)
        self.assertAlmostEqual(second["gross_pct_mean"], 5.00)

    def test_hold_buckets_keep_empty_buckets(self) -> None:
        buckets = ledger.bucket_by_hold(
            [_trade(1000, 10, 1, 0, buy_price=10, sell_price=10.5)])
        self.assertEqual(len(buckets), 6)
        self.assertEqual(buckets[0]["n"], 1)
        for bucket in buckets[1:]:
            self.assertEqual(bucket["n"], 0)
            self.assertIsNone(bucket["gross"])
            self.assertIsNone(bucket["cost"])
            self.assertIsNone(bucket["net"])
            self.assertIsNone(bucket["gross_per_trade"])
            self.assertIsNone(bucket["cost_rate"])
            self.assertIsNone(bucket["gross_pct_mean"])

    def test_invalid_edges_raise(self) -> None:
        for edges in ((0,), (0, 0), (0, 10, 5)):
            with self.assertRaises(ValueError, msg=edges):
                ledger.bucket_by_notional([], edges)
            with self.assertRaises(ValueError, msg=edges):
                ledger.bucket_by_hold([], edges)


class CostLedgerReportTest(unittest.TestCase):
    """``format_report``：定宽 ASCII、None 显示、行数稳定、样例数值。"""

    def _sample(self):
        """买 963 / 卖 1050 的样例，返回 (summary, notional, hold, stats)。"""
        trades, stats = [], {
            "segments": 1, "orders": 2, "trades": 1,
            "skipped_orphan_sell": 0, "skipped_bad_order": 0,
            "skipped_no_price": 0,
        }
        trades.append({
            "label": "seg", "code": "000729",
            "buy_date": "2023-01-05", "sell_date": "2023-02-04",
            "hold_days": 30, "qty": 100,
            "buy_price": 9.63, "sell_price": 10.50,
            "notional": 963.00, "gross": 87.00,
            "cost": 10.53, "net": 76.47,
        })
        return (ledger.summarize(trades),
                ledger.bucket_by_notional(trades),
                ledger.bucket_by_hold(trades),
                stats)

    def test_sample_report_hand_values(self) -> None:
        summary, notional, hold, stats = self._sample()
        text = ledger.format_report(summary, notional, hold, stats)
        lines = text.splitlines()

        self.assertEqual(lines[0], "segments=1 trades=1")
        self.assertIn("87.00", text)
        self.assertIn("10.53", text)
        self.assertIn("76.47", text)
        self.assertIn("12.10%", text)          # 10.53 / 87
        self.assertIn("1.09%", text)           # 10.53 / 963
        self.assertIn("100.00%", text)         # 胜率
        self.assertIn("9.03%", text)           # 10.50 / 9.63 - 1
        self.assertIn("[900,1100)", text)
        self.assertIn("[30,45)", text)

    def test_none_renders_dash_and_no_none_nan_tokens(self) -> None:
        trades = [_trade(notional=1000, gross=-10, cost=2, hold_days=5)]
        summary = ledger.summarize(trades)
        self.assertIsNone(summary["cost_share"])

        text = ledger.format_report(
            summary, ledger.bucket_by_notional(trades),
            ledger.bucket_by_hold(trades),
            {"segments": 1, "orders": 2, "trades": 1,
             "skipped_orphan_sell": 0, "skipped_bad_order": 0,
             "skipped_no_price": 0})

        self.assertNotIn("None", text)
        self.assertNotIn("nan", text.lower())
        cost_share_line = next(line for line in text.splitlines()
                               if "cost_share" in line)
        self.assertIn("| -", cost_share_line)
        # 空的金额桶也是 `-`，不是 0。
        self.assertIn("[900,1100)", text)

    def test_line_count_is_stable_with_data(self) -> None:
        """空样本 / 有样本、gross 正负都不改变表格行数（空桶不丢）。"""
        empty = ledger.format_report(
            ledger.summarize([]), ledger.bucket_by_notional([]),
            ledger.bucket_by_hold([]),
            {"segments": 0, "orders": 0, "trades": 0,
             "skipped_orphan_sell": 0, "skipped_bad_order": 0,
             "skipped_no_price": 0})

        two = [
            _trade(notional=1000, gross=30, cost=3, hold_days=30),
            _trade(notional=500, gross=-10, cost=2, hold_days=5),
        ]
        full = ledger.format_report(
            ledger.summarize(two), ledger.bucket_by_notional(two),
            ledger.bucket_by_hold(two),
            {"segments": 2, "orders": 4, "trades": 2,
             "skipped_orphan_sell": 0, "skipped_bad_order": 0,
             "skipped_no_price": 0})

        self.assertEqual(len(empty.splitlines()), len(full.splitlines()))
        self.assertEqual(full, ledger.format_report(
            ledger.summarize(two), ledger.bucket_by_notional(two),
            ledger.bucket_by_hold(two),
            {"segments": 2, "orders": 4, "trades": 2,
             "skipped_orphan_sell": 0, "skipped_bad_order": 0,
             "skipped_no_price": 0}))

        borders = [line for line in full.splitlines()
                   if line.startswith("+") and line.endswith("+")]
        self.assertGreaterEqual(len(borders), 9)     # 三张表各至少上下边框

    def test_report_is_pure_ascii_borders(self) -> None:
        summary, notional, hold, stats = self._sample()
        text = ledger.format_report(summary, notional, hold, stats)
        for line in text.splitlines():
            if line.startswith("+") or line.startswith("|"):
                self.assertTrue(all(ord(ch) < 128 for ch in line), line)


class CostLedgerCliTest(unittest.TestCase):
    """``main``：--json 结构、退出码、自定义 edges。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _path(self, segments):
        return _write_jsonl(self.tmp, segments)

    def _run(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = ledger.main(argv)
        return code, out.getvalue(), err.getvalue()

    def _sample_segments(self):
        return [
            {"label": "2023Q1", "orders": [
                _order("2023-01-05", "000729", "买入", 9.63, 100, 5.0, 0.0),
                _order("2023-02-04", "000729", "卖出", 10.50, 100, 5.0, 0.53),
            ]},
            {"label": "2023Q2", "orders": [
                _order("2023-04-05", "000001", "卖出", 10.0, 100, 5.0, 0.0),
            ]},
        ]

    def test_json_output_structure(self) -> None:
        path = self._path(self._sample_segments())
        code, out, err = self._run(["--orders", path, "--json"])

        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        payload = json.loads(out)
        self.assertEqual(list(payload),
                         ["stats", "summary", "by_notional", "by_hold"])
        self.assertEqual(payload["stats"]["segments"], 2)
        self.assertEqual(payload["stats"]["trades"], 1)
        self.assertEqual(payload["stats"]["skipped_orphan_sell"], 1)
        self.assertEqual(payload["summary"]["n"], 1)
        self.assertAlmostEqual(payload["summary"]["cost_share"], 10.53 / 87)
        self.assertEqual(len(payload["by_notional"]), 6)
        self.assertEqual(len(payload["by_hold"]), 6)
        for key in ("lo", "hi", "n", "gross", "cost", "net",
                    "gross_per_trade", "cost_rate"):
            self.assertIn(key, payload["by_notional"][0])
        self.assertIn("gross_pct_mean", payload["by_hold"][0])

    def test_text_output_returns_zero(self) -> None:
        path = self._path(self._sample_segments())
        code, out, err = self._run(["--orders", path])

        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("segments=2 trades=1"), out[:80])
        self.assertIn("summary", out)
        self.assertIn("by buy notional", out)
        self.assertIn("by hold days", out)

    def test_missing_file_returns_two(self) -> None:
        missing = os.path.join(self.tmp, "does-not-exist.jsonl")
        code, out, err = self._run(["--orders", missing])

        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("[cost_ledger]", err)

    def test_malformed_json_line_returns_two(self) -> None:
        path = os.path.join(self.tmp, "bad.jsonl")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{not json}\n")
        code, out, err = self._run(["--orders", path])

        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("不是合法 JSON", err)

    def test_custom_edges(self) -> None:
        path = self._path(self._sample_segments())
        code, out, err = self._run([
            "--orders", path, "--json",
            "--edges-notional", "0,1000", "--edges-hold", "0,10,20",
        ])

        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual([(b["lo"], b["hi"]) for b in payload["by_notional"]],
                         [(0, 1000), (1000, None)])
        self.assertEqual([(b["lo"], b["hi"]) for b in payload["by_hold"]],
                         [(0, 10), (10, 20), (20, None)])

    def test_invalid_edges_return_two(self) -> None:
        path = self._path(self._sample_segments())
        for value in ("0,abc", "0,0", "0,", ""):
            code, _out, err = self._run([
                "--orders", path, "--edges-hold", value])
            self.assertEqual(code, 2, value)
            self.assertIn("[cost_ledger]", err, value)

    def test_missing_required_orders_returns_two(self) -> None:
        code, out, err = self._run([])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("--orders", err)

    def test_negative_gross_json_has_null_cost_share(self) -> None:
        path = self._path([{"label": "seg", "orders": [
            _order("2023-01-05", "000001", "买入", 10.0, 100, 5.0, 0.0),
            _order("2023-01-09", "000001", "卖出", 9.0, 100, 5.0, 0.0),
        ]}])
        code, out, err = self._run(["--orders", path, "--json"])

        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertIsNone(payload["summary"]["cost_share"])
        self.assertLess(payload["summary"]["gross"], 0)
        self.assertLess(payload["summary"]["net"], payload["summary"]["gross"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
