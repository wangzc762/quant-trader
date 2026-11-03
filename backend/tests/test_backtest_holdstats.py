"""`backend/scripts/backtest_holdstats.py` 的回归测试。

跑法：

    python -m unittest backend.tests.test_backtest_holdstats -v

分三层：纯函数（配对/分桶/原因/长持仓亏损/汇总）→ CLI 参数与退出码 →
`--run` 主轴（把 `backend.engine.backtest.BacktestEngine` 打桩，不碰 Mongo /
行情库）。所有写盘都落在 `tempfile.mkdtemp()` 里，仓库文件一个都不动。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from backend.scripts import backtest_holdstats as holdstats


# ── 构造 order 的小工具（只写必要字段，脏字段用 **extra 补） ─────────────────

def _buy(date="2024-01-02", code="600519", price=10.0, quantity=100, **extra):
    order = {
        "date": date, "code": code, "action": "买入",
        "price": price, "quantity": quantity, "amount": price * quantity,
        "commission": 5.0, "stamp_duty": 0.0, "score": 1.0,
    }
    order.update(extra)
    return order


def _sell(date="2024-01-31", code="600519", price=11.0, quantity=100, **extra):
    order = {
        "date": date, "code": code, "action": "卖出",
        "price": price, "quantity": quantity, "amount": price * quantity,
        "commission": 5.0, "stamp_duty": 1.1,
    }
    order.update(extra)
    return order


def _trade(**overrides):
    trade = {
        "code": "600519", "buy_date": "2024-01-02", "sell_date": "2024-02-01",
        "hold_days": 30, "buy_price": 10.0, "sell_price": 11.0,
        "ret_pct": 10.0, "pnl": 100.0, "reason": "止盈 10.0%",
    }
    trade.update(overrides)
    return trade


def _run_cli(argv):
    """跑 main(argv)，返回 (rc, stdout, stderr)；main 的契约是不抛 SystemExit。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = holdstats.main(argv)
    return code, out.getvalue(), err.getvalue()


class _HoldstatsTempDirCase(unittest.TestCase):
    """每个用例一个临时目录，用例结束删干净。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="holdstats-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def path(self, name):
        return os.path.join(self.tmp, name)

    def write_json(self, payload, name="result.json"):
        path = self.path(name)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        return path

    def write_text(self, text, name="codes.txt"):
        path = self.path(name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path


# ── pair_trades ────────────────────────────────────────────────────────────

class TestPairTrades(unittest.TestCase):
    def test_fifo_pairs_same_code_in_order(self):
        """同一代码两次买入两次卖出：先买的先平（FIFO），价格不能串。"""
        orders = [
            _buy("2024-01-02", price=10.0),
            _buy("2024-01-10", price=20.0),
            _sell("2024-02-01", price=11.0, reason="止盈 10.0%"),
            _sell("2024-02-10", price=18.0, reason="止损 -10.0%"),
        ]
        trades = holdstats.pair_trades(orders)
        self.assertEqual(len(trades), 2, f"应配出 2 笔，实际 {len(trades)}")
        self.assertEqual([t["buy_price"] for t in trades], [10.0, 20.0], "FIFO 顺序")
        self.assertEqual([t["sell_price"] for t in trades], [11.0, 18.0])
        self.assertEqual(trades[0]["buy_date"], "2024-01-02")
        self.assertEqual(trades[1]["buy_date"], "2024-01-10")
        self.assertEqual(trades[0]["ret_pct"], 10.0)
        self.assertEqual(trades[1]["ret_pct"], -10.0)

    def test_sell_without_buy_is_skipped_and_counted(self):
        """卖出多于买入：多出来的跳过并计数，不能凭空造一笔负收益。"""
        orders = [_sell("2024-01-05", code="600000"),
                  _buy("2024-01-02", code="600519"),
                  _sell("2024-02-01", code="600519"),
                  _sell("2024-02-02", code="600519")]
        trades = holdstats.pair_trades(orders)
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["code"], "600519")
        self.assertEqual(trades.skipped_sells, 2, "两笔无买入的卖出应被计数")

    def test_open_positions_counted_with_last_date(self):
        """买入没等到卖出：进 open_positions，持有天数按 orders 里最晚日期算。"""
        orders = [
            _buy("2024-01-02", code="600519", quantity=100),
            _buy("2024-01-10", code="000001", quantity=200),
            _buy("2024-01-20", code="600519", quantity=300),
            _sell("2024-02-01", code="600519"),
            _buy("2024-03-01", code="600036"),
        ]
        trades = holdstats.pair_trades(orders)
        self.assertEqual(len(trades), 1)
        self.assertEqual(len(trades.open_positions), 3)
        by_code = {(p["code"], p["buy_date"]): p for p in trades.open_positions}
        self.assertEqual(by_code[("600519", "2024-01-20")]["hold_days"], 41)
        self.assertEqual(by_code[("000001", "2024-01-10")]["hold_days"], 51)
        self.assertEqual(by_code[("600036", "2024-03-01")]["hold_days"], 0)
        self.assertEqual(by_code[("600519", "2024-01-20")]["quantity"], 300)
        self.assertEqual(holdstats.summarize(orders)["open"], 3)

    def test_hold_days_falls_back_to_date_diff(self):
        """卖出单没有 hold_days（历史 JSON）：按自然日差补算，跨月也对。"""
        orders = [_buy("2024-01-31"), _sell("2024-03-01", price=12.0)]
        trades = holdstats.pair_trades(orders)
        self.assertEqual(trades[0]["hold_days"], 30, "2024-01-31 → 2024-03-01 = 30 天")

        # 卖出单自带 hold_days 时优先用它，哪怕和日期差不一致（引擎口径为准）。
        orders = [_buy("2024-01-31"), _sell("2024-03-01", hold_days=7)]
        self.assertEqual(holdstats.pair_trades(orders)[0]["hold_days"], 7)

    def test_pnl_estimated_from_price_when_missing(self):
        """pnl 缺失时用 (卖-买)×数量 估；卖出单的 pnl 优先。"""
        orders = [_buy(price=10.0, quantity=100), _sell(date="2024-02-01", price=11.5)]
        self.assertEqual(holdstats.pair_trades(orders)[0]["pnl"], 150.0)

        orders = [_buy(price=10.0, quantity=100),
                  _sell(date="2024-02-01", price=11.5, pnl=120.37)]
        self.assertEqual(holdstats.pair_trades(orders)[0]["pnl"], 120.37, "自带 pnl 优先")

    def test_reason_fallbacks_and_unknown(self):
        """reason 依次取 exit_reason → reason → note；都没有则空串（汇总时归 unknown）。"""
        cases = [
            ({"exit_reason": "止损(ATR) -6.0%", "reason": "止盈 1%"}, "止损(ATR) -6.0%"),
            ({"reason": "止盈 9.5%"}, "止盈 9.5%"),
            ({"note": "回测结束平仓"}, "回测结束平仓"),
            ({}, ""),
        ]
        for extra, expected in cases:
            trade = holdstats.pair_trades([_buy(), _sell(**extra)])[0]
            self.assertEqual(trade["reason"], expected, f"{extra} → {trade['reason']!r}")

    def test_garbage_orders_are_ignored(self):
        """非 dict / 认不出的 action / 缺价格：跳过或降级，绝不抛异常。"""
        orders = [
            "not-a-dict", None, 42,
            {"date": "2024-01-02", "code": "600519", "action": "分红"},
            {"date": "2024-01-03", "code": "", "action": "买入", "price": None},
            {"code": "600036", "action": "买入"},
            _buy("2024-01-02", code="000001"),
        ]
        trades = holdstats.pair_trades(orders)
        self.assertEqual(len(trades.open_positions), 3, "空代码、无价格、无日期也都进未平仓")
        by_code = {p["code"]: p for p in trades.open_positions}
        self.assertIsNone(by_code["600036"]["hold_days"], "没日期就没天数")
        self.assertEqual(by_code[""]["hold_days"], 0)
        self.assertEqual(by_code[""]["buy_price"], 0.0)

        trade = holdstats.pair_trades([
            {"date": "2024-01-02", "code": "600519", "action": "buy"},
            {"date": "2024-02-01", "code": "600519", "action": "sell"},
        ])[0]
        self.assertEqual(trade["buy_price"], 0.0)
        self.assertEqual(trade["ret_pct"], 0.0, "买入价缺失时收益记 0，不能除零")

    def test_codes_normalized_across_suffixes(self):
        """`600519.SH` 买入、`sh600519` 卖出要能配成同一笔。"""
        orders = [_buy(code="600519.SH", date="2024-01-02"),
                  _sell(code="sh600519", date="2024-02-01")]
        trades = holdstats.pair_trades(orders)
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["code"], "600519")
        self.assertEqual(trades.skipped_sells, 0)


# ── hold_buckets ───────────────────────────────────────────────────────────

class TestHoldBuckets(unittest.TestCase):
    def test_boundaries_are_left_closed(self):
        """7 落 7-30、30 落 30-60、6 落 0-7、0 落 0-7、180 落 180+。"""
        trades = [_trade(hold_days=0), _trade(hold_days=6), _trade(hold_days=7),
                  _trade(hold_days=29), _trade(hold_days=30), _trade(hold_days=180),
                  _trade(hold_days=999)]
        counts = {b["label"]: b["count"] for b in holdstats.hold_buckets(trades)}
        self.assertEqual(counts, {"0-7": 2, "7-30": 2, "30-60": 1,
                                  "60-90": 0, "90-180": 0, "180+": 2})

    def test_labels_cover_every_bucket(self):
        labels = [b["label"] for b in holdstats.hold_buckets([])]
        self.assertEqual(labels, ["0-7", "7-30", "30-60", "60-90", "90-180", "180+"])

    def test_win_rate_counts_zero_as_loss(self):
        """win_rate 是百分数且 ret=0 不算赢：1 胜 1 平 1 负 → 33.3。"""
        trades = [_trade(ret_pct=10.0), _trade(ret_pct=0.0), _trade(ret_pct=-5.0)]
        bucket = holdstats.hold_buckets(trades)[2]        # 30 天 → 30-60
        self.assertEqual(bucket["count"], 3)
        self.assertEqual(bucket["win_rate"], 33.3)
        self.assertAlmostEqual(bucket["avg_ret"], 1.67, places=2)
        self.assertAlmostEqual(bucket["sum_pnl"], 300.0, places=2)

    def test_empty_bucket_is_zeroed(self):
        bucket = holdstats.hold_buckets([_trade(hold_days=5)])[4]   # 90-180
        self.assertEqual(bucket, {"label": "90-180", "count": 0,
                                  "win_rate": 0.0, "avg_ret": 0.0, "sum_pnl": 0.0})

    def test_invalid_edges_raise(self):
        with self.assertRaises(ValueError):
            holdstats.hold_buckets([], edges=(0, 7, 7))
        with self.assertRaises(ValueError):
            holdstats.hold_buckets([], edges=(0,))


# ── by_reason ──────────────────────────────────────────────────────────────

class TestByReason(unittest.TestCase):
    def test_prefixes_bucket_separately(self):
        trades = [
            _trade(reason="止损(固定) -5.0%，线 ¥9.50", ret_pct=-5.0, pnl=-50.0),
            _trade(reason="止损(ATR) -8.0%", ret_pct=-8.0, pnl=-80.0),
            _trade(reason="止盈 20.0%", ret_pct=20.0, pnl=200.0),
            _trade(reason="到期换仓 30 天", ret_pct=3.0, pnl=30.0),
            _trade(reason="回测结束平仓", ret_pct=-1.0, pnl=-10.0),
            _trade(reason="", ret_pct=1.0, pnl=10.0),
            _trade(reason="别的东西", ret_pct=2.0, pnl=20.0),
        ]
        summary = holdstats.by_reason(trades)
        self.assertEqual(list(summary), ["止损", "止盈", "到期换仓",
                                         "回测结束平仓", "unknown"])
        self.assertEqual(summary["止损"]["count"], 2)
        self.assertEqual(summary["止损"]["win_rate"], 0.0)
        self.assertEqual(summary["止损"]["avg_ret"], -6.5)
        self.assertEqual(summary["止盈"]["count"], 1)
        self.assertEqual(summary["止盈"]["win_rate"], 100.0)
        self.assertEqual(summary["到期换仓"]["count"], 1)
        self.assertEqual(summary["回测结束平仓"]["count"], 1)
        self.assertEqual(summary["unknown"]["count"], 2, "空串和别的原因都归 unknown")

    def test_averages_and_empty_buckets(self):
        summary = holdstats.by_reason([
            _trade(reason="止损 -1%", hold_days=10),
            _trade(reason="止损 -3%", hold_days=41),
        ])
        self.assertEqual(summary["止损"]["avg_hold_days"], 25.5)
        self.assertEqual(summary["止损"]["avg_ret"], 10.0, "两笔默认 ret 都是 10")
        self.assertEqual(summary["止盈"], {"count": 0, "win_rate": 0.0,
                                          "avg_ret": 0.0, "avg_hold_days": 0.0})


# ── long_losers ────────────────────────────────────────────────────────────

class TestLongLosers(unittest.TestCase):
    def test_filters_by_days_and_negative_return_then_sorts(self):
        trades = [
            _trade(code="A", hold_days=90, ret_pct=-20.0),
            _trade(code="B", hold_days=70, ret_pct=-5.0),
            _trade(code="C", hold_days=60, ret_pct=-10.0),
            _trade(code="D", hold_days=59, ret_pct=-50.0),   # 天数不够
            _trade(code="E", hold_days=200, ret_pct=30.0),   # 不亏
        ]
        picked = holdstats.long_losers(trades, min_days=60, limit=10)
        self.assertEqual([t["code"] for t in picked], ["A", "C", "B"],
                         "按 ret_pct 升序（最亏在前）")
        self.assertEqual(len(holdstats.long_losers(trades)), 3, "默认 min_days=60")

    def test_limit_and_zero_limit(self):
        trades = [_trade(code=chr(65 + i), hold_days=80, ret_pct=-(i + 1))
                  for i in range(5)]
        self.assertEqual(len(holdstats.long_losers(trades, limit=2)), 2)
        self.assertEqual(len(holdstats.long_losers(trades, limit=0)), 5, "0 = 全部")

    def test_ties_sorted_by_code(self):
        trades = [_trade(code="600000", hold_days=80, ret_pct=-10.0),
                  _trade(code="000001", hold_days=80, ret_pct=-10.0)]
        self.assertEqual([t["code"] for t in holdstats.long_losers(trades)],
                         ["000001", "600000"], "同收益按代码稳定排序")


# ── summarize ──────────────────────────────────────────────────────────────

class TestSummarize(unittest.TestCase):
    def test_keys_and_counts(self):
        orders = [_buy("2024-01-02"), _sell("2024-02-01"),
                  _buy("2024-02-02", code="000001")]
        summary = holdstats.summarize(orders)
        self.assertEqual(list(summary), ["trades", "open", "median_hold_days",
                                         "p90_hold_days", "hold_buckets",
                                         "by_reason", "long_losers"])
        self.assertEqual(summary["trades"], 1)
        self.assertEqual(summary["open"], 1)
        self.assertEqual(summary["median_hold_days"], 30.0)
        self.assertEqual(len(summary["hold_buckets"]), 6)
        self.assertIn("止损", summary["by_reason"])
        self.assertEqual(summary["long_losers"], [])

    def test_median_and_p90_on_even_sample(self):
        """偶数样本中位数取中间两个的均值；p90 用线性插值。"""
        orders = []
        for index, days in enumerate((10, 20, 30, 40)):
            code = f"60000{index}"
            orders += [_buy("2024-01-02", code=code),
                       _sell("2024-02-01", code=code, price=11.0, hold_days=days)]
        summary = holdstats.summarize(orders)
        self.assertEqual(summary["median_hold_days"], 25.0)
        self.assertEqual(summary["p90_hold_days"], 37.0)

    def test_empty_orders(self):
        summary = holdstats.summarize([])
        self.assertEqual(summary["trades"], 0)
        self.assertEqual(summary["open"], 0)
        self.assertIsNone(summary["median_hold_days"], "空样本不是 0 天")
        self.assertIsNone(summary["p90_hold_days"])
        self.assertEqual([b["count"] for b in summary["hold_buckets"]],
                         [0, 0, 0, 0, 0, 0])
        self.assertEqual(summary["long_losers"], [])

    def test_min_days_and_limit_forwarded(self):
        orders = [
            _buy("2024-01-02", code="600519"), _sell("2024-02-01", code="600519",
                                                      price=9.9, hold_days=100),
            _buy("2024-01-02", code="000001"), _sell("2024-02-01", code="000001",
                                                      price=9.8, hold_days=95),
        ]
        summary = holdstats.summarize(orders, min_days=99, limit=1)
        self.assertEqual([t["code"] for t in summary["long_losers"]], ["600519"])
        self.assertEqual(len(holdstats.summarize(orders, min_days=90,
                                                 limit=5)["long_losers"]), 2)


# ── CLI：--json ────────────────────────────────────────────────────────────

class TestCliJson(_HoldstatsTempDirCase):
    def test_json_ok_prints_summary(self):
        payload = {"status": "done", "orders": [
            _buy("2024-01-02", code="600519", price=10.0),
            _sell("2024-02-01", code="600519", price=9.0, hold_days=30,
                  reason="止损 -10.0%", pnl=-100.0),
            _buy("2024-01-03", code="000001", price=5.0),
        ]}
        path = self.write_json(payload)
        rc, out, err = _run_cli(["--json", path])
        self.assertEqual(rc, 0, err)
        self.assertIn("配对成交 1 笔 | 未平仓 1 笔 | 跳过卖出 0 笔", out)
        self.assertIn("持有天数 中位 30 天 | p90 30 天", out)
        self.assertIn("持有天数分布", out)
        self.assertIn("卖出原因", out)
        self.assertIn("0-7", out)
        self.assertIn("止损", out)
        self.assertIn("长持仓亏损", out)
        self.assertEqual(err, "", "正常路径 stderr 应为空")

    def test_json_accepts_nested_result_orders(self):
        payload = {"status": "done",
                   "result": {"orders": [_buy("2024-01-02"), _sell("2024-02-01")]}}
        rc, out, err = _run_cli(["--json", self.write_json(payload)])
        self.assertEqual(rc, 0, err)
        self.assertIn("配对成交 1 笔", out)

    def test_json_without_orders_exits_2(self):
        path = self.write_json({"status": "done", "nav_curve": []})
        rc, out, err = _run_cli(["--json", path])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertTrue(err.startswith("错误："), err)
        self.assertIn("orders", err)
        self.assertNotIn("Traceback", err, "不能抛栈")

    def test_json_file_missing_exits_2(self):
        rc, out, err = _run_cli(["--json", self.path("nope.json")])
        self.assertEqual(rc, 2)
        self.assertIn("错误：", err)
        self.assertIn("nope.json", err)
        self.assertNotIn("Traceback", err)

    def test_json_broken_exits_2(self):
        path = self.path("broken.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        rc, _, err = _run_cli(["--json", path])
        self.assertEqual(rc, 2)
        self.assertIn("不是合法 JSON", err)

    def test_json_and_run_together_exits_2(self):
        rc, _, err = _run_cli(["--json", "x.json", "--run",
                               "--codes-file", "codes.txt"])
        self.assertEqual(rc, 2)
        self.assertIn("只能给一个", err)

    def test_no_source_exits_2(self):
        rc, _, err = _run_cli([])
        self.assertEqual(rc, 2)
        self.assertIn("--json", err)

    def test_bad_int_flag_exits_2(self):
        rc, _, err = _run_cli(["--json", "x.json", "--limit", "abc"])
        self.assertEqual(rc, 2)
        self.assertIn("invalid int value", err)

    def test_quiet_still_prints_summary(self):
        path = self.write_json({"orders": [_buy(), _sell()]})
        rc, out, _ = _run_cli(["--json", path, "--quiet"])
        self.assertEqual(rc, 0)
        self.assertIn("配对成交 1 笔", out)


# ── CLI：--run（引擎打桩） ─────────────────────────────────────────────────

class TestCliRun(_HoldstatsTempDirCase):
    def _fake_result(self, status="done", orders=None, error=None):
        return {"task_id": "t", "status": status, "error": error,
                "orders": orders if orders is not None else [_buy(), _sell()],
                "metrics": {}, "nav_curve": []}

    def test_run_ok_builds_config_and_prints(self):
        codes = self.write_text("# 注释\n600519.SH\n\n000001\n")
        with mock.patch("backend.engine.backtest.BacktestEngine") as engine_cls:
            engine_cls.return_value.run.return_value = self._fake_result()
            rc, out, err = _run_cli(["--run", "--codes-file", codes,
                                     "--start", "2024-01-01", "--end", "2024-06-30",
                                     "--cash", "50000", "--top-n", "2",
                                     "--max-stocks", "4", "--hold-days", "30"])
        self.assertEqual(rc, 0, err)
        self.assertIn("配对成交 1 笔", out)

        config = engine_cls.call_args[0][0]
        task_id = engine_cls.return_value.run.call_args[0][0]
        self.assertEqual(config["universe"], ["600519.SH", "000001"])
        self.assertEqual(config["start_date"], "2024-01-01")
        self.assertEqual(config["end_date"], "2024-06-30")
        self.assertEqual(config["initial_cash"], 50000.0)
        self.assertEqual(config["top_n"], 2)
        self.assertEqual(config["risk_overrides"], {"max_stocks": 4})
        self.assertEqual(config["rotation"], {"max_hold_days": 30},
                         "--hold-days 要下发 rotation")
        self.assertEqual(task_id, "holdstats-2024-01-01-2024-06-30")

    def test_run_without_hold_days_has_no_rotation(self):
        codes = self.write_text("600519\n")
        with mock.patch("backend.engine.backtest.BacktestEngine") as engine_cls:
            engine_cls.return_value.run.return_value = self._fake_result(orders=[])
            rc, _, err = _run_cli(["--run", "--codes-file", codes])
        self.assertEqual(rc, 0, err)
        config = engine_cls.call_args[0][0]
        self.assertNotIn("rotation", config, "0 表示不下发")
        self.assertEqual(config["risk_overrides"], {"max_stocks": 5})

    def test_run_engine_error_status_exits_1(self):
        codes = self.write_text("600519\n")
        with mock.patch("backend.engine.backtest.BacktestEngine") as engine_cls:
            engine_cls.return_value.run.return_value = self._fake_result(
                status="error", error="行情拉取失败")
            rc, out, err = _run_cli(["--run", "--codes-file", codes])
        self.assertEqual(rc, 1, "status != done 是 1，不是 2")
        self.assertEqual(out, "", "失败时不打半截摘要")
        self.assertIn("status='error'", err)
        self.assertIn("行情拉取失败", err)
        self.assertNotIn("Traceback", err)

    def test_run_engine_exception_exits_1(self):
        codes = self.write_text("600519\n")
        with mock.patch("backend.engine.backtest.BacktestEngine") as engine_cls:
            engine_cls.return_value.run.side_effect = RuntimeError("boom")
            rc, _, err = _run_cli(["--run", "--codes-file", codes])
        self.assertEqual(rc, 1)
        self.assertIn("boom", err)
        self.assertNotIn("Traceback", err)

    def test_run_needs_codes_file(self):
        rc, _, err = _run_cli(["--run"])
        self.assertEqual(rc, 2)
        self.assertIn("--codes-file", err)

    def test_run_codes_file_missing_exits_2(self):
        rc, _, err = _run_cli(["--run", "--codes-file", self.path("nope.txt")])
        self.assertEqual(rc, 2)
        self.assertIn("错误：", err)
        self.assertNotIn("Traceback", err)

    def test_run_empty_codes_file_exits_2(self):
        codes = self.write_text("# 只有注释\n\n")
        rc, _, err = _run_cli(["--run", "--codes-file", codes])
        self.assertEqual(rc, 2)
        self.assertIn("没有可用代码", err)

    def test_run_bad_filter_type_exits_2(self):
        codes = self.write_text("600519\n")
        rc, _, err = _run_cli(["--run", "--codes-file", codes,
                               "--filter-type", "bond"])
        self.assertEqual(rc, 2)
        self.assertIn("--filter-type", err)

    def test_run_start_after_end_exits_2(self):
        codes = self.write_text("600519\n")
        rc, _, err = _run_cli(["--run", "--codes-file", codes,
                               "--start", "2024-06-01", "--end", "2024-01-01"])
        self.assertEqual(rc, 2)
        self.assertIn("晚于", err)


# ── CLI：--out ─────────────────────────────────────────────────────────────

class TestCliOut(_HoldstatsTempDirCase):
    def test_out_writes_structure(self):
        payload = {"orders": [
            _buy("2024-01-02", code="600519"),
            _sell("2024-03-01", code="600519", price=9.0, reason="止损 -10.0%",
                  pnl=-100.0),
            _buy("2024-03-02", code="000001"),
        ]}
        path = self.write_json(payload)
        out_path = self.path(os.path.join("nested", "summary.json"))
        rc, out, err = _run_cli(["--json", path, "--out", out_path,
                                 "--min-days", "30", "--limit", "3"])
        self.assertEqual(rc, 0, err)
        self.assertIn(f"out={out_path}", out)
        self.assertTrue(os.path.isfile(out_path), "父目录应自动创建")

        with open(out_path, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(list(saved), ["source", "summary", "trades",
                                       "open_positions", "skipped_sells"])
        self.assertEqual(saved["source"], {"type": "json", "path": path})
        self.assertEqual(saved["summary"]["trades"], 1)
        self.assertEqual(saved["summary"]["open"], 1)
        self.assertEqual(saved["skipped_sells"], 0)
        self.assertEqual(len(saved["trades"]), 1)
        self.assertEqual(list(saved["trades"][0]), ["code", "buy_date", "sell_date",
                                                    "hold_days", "buy_price",
                                                    "sell_price", "ret_pct",
                                                    "pnl", "reason"])
        self.assertEqual(saved["trades"][0]["code"], "600519")
        self.assertEqual(saved["trades"][0]["hold_days"], 59)
        self.assertEqual(saved["open_positions"][0]["code"], "000001")

    def test_out_includes_run_source(self):
        codes = self.write_text("600519\n")
        out_path = self.path("run.json")
        with mock.patch("backend.engine.backtest.BacktestEngine") as engine_cls:
            engine_cls.return_value.run.return_value = {
                "status": "done", "error": None, "orders": [_buy(), _sell()]}
            rc, _, err = _run_cli(["--run", "--codes-file", codes, "--out", out_path])
        self.assertEqual(rc, 0, err)
        with open(out_path, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(saved["source"]["type"], "run")
        self.assertEqual(saved["source"]["config"]["universe"], ["600519"])
        self.assertEqual(saved["summary"]["trades"], 1)


if __name__ == "__main__":
    unittest.main()
