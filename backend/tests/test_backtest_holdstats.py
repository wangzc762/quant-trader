"""`backend/scripts/backtest_holdstats.py` 的回归测试。

跑法：

    python -m unittest backend.tests.test_backtest_holdstats -v

分三层：纯函数（配对/分桶/原因/因子归因/长持仓亏损/汇总）→ CLI 参数与退出码 →
`--run` 主轴（把 `backend.engine.backtest.BacktestEngine` 打桩，不碰 Mongo /
行情库）。所有写盘都落在 `tempfile.mkdtemp()` 里，仓库文件一个都不动。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import random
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
        "features": {},
    }
    trade.update(overrides)
    return trade


def _factor_orders():
    """两笔已平仓、买入单都带 vote_* 因子：boll|+1 一胜一负，ma|0 一胜。"""
    return [
        _buy("2024-01-02", code="600519", price=10.0,
             features={"vote_boll": 1, "vote_ma": 0}),
        _sell("2024-02-01", code="600519", price=11.0, hold_days=30),
        _buy("2024-01-03", code="000001", price=5.0,
             features={"vote_boll": 1}),
        _sell("2024-02-02", code="000001", price=4.5, hold_days=30),
    ]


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

    def test_buy_features_carried_into_trade(self):
        """买入单的 features 跟着 FIFO 进 trade；卖出单的因子不作数。"""
        orders = [
            _buy("2024-01-02", price=10.0, features={"vote_boll": 1}),
            _buy("2024-01-10", price=20.0, features={"vote_boll": -1}),
            _sell("2024-02-01", price=11.0, features={"vote_boll": 0}),
        ]
        trades = holdstats.pair_trades(orders)
        self.assertEqual(trades[0]["features"], {"vote_boll": 1},
                         "FIFO 配到第一笔买入，就带它的因子")
        self.assertEqual(list(trades[0])[-1], "features",
                         "新字段追加在末尾，旧字段顺序不变")
        self.assertEqual(list(trades[0])[:9],
                         ["code", "buy_date", "sell_date", "hold_days",
                          "buy_price", "sell_price", "ret_pct", "pnl",
                          "reason"])

    def test_missing_or_dirty_features_degrade_to_empty_dict(self):
        """没有 / 非 dict / 带不可序列化值的 features 都降级成 {}，不炸 JSON。"""
        for bad in (None, [], "vote_boll=1", 3):
            trade = holdstats.pair_trades([_buy(features=bad), _sell()])[0]
            self.assertEqual(trade["features"], {}, f"{bad!r} → 空 dict")

        trade = holdstats.pair_trades([
            _buy(features={1: "非字符串键", "vote_boll": object(),
                           "vote_ma": None, "note": "ok"}),
            _sell(),
        ])[0]
        self.assertEqual(trade["features"], {"vote_ma": None, "note": "ok"},
                         "认不出的对象丢掉，None/str 保留，保证 --out 能落盘")
        json.dumps(trade["features"], ensure_ascii=False)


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


# ── factor_buckets ─────────────────────────────────────────────────────────

class TestFactorBuckets(unittest.TestCase):
    """因子归因：只统计已平仓成交，桶名 `因子|票向`，win_rate 是 0~1 的比例。"""

    def test_empty_inputs_return_empty_dict(self):
        self.assertEqual(holdstats.factor_buckets([]), {})
        self.assertEqual(holdstats.factor_buckets(None), {})
        self.assertEqual(holdstats.factor_buckets([_trade(features={})]), {})
        self.assertEqual(holdstats.factor_buckets(["junk", None, 42]), {},
                         "非 dict 条目静默跳过")
        self.assertEqual(holdstats.factor_buckets([{"code": "600519"}]), {},
                         "没有卖出价/收益的 trade 不算已平仓")

    def test_bucket_metrics_exact(self):
        """4 笔人工 trade：n / win_rate / avg / median 全钉死。"""
        trades = [
            _trade(ret_pct=10.0, features={"vote_boll": 1}),
            _trade(ret_pct=0.0, features={"vote_boll": 1}),
            _trade(ret_pct=-5.0, features={"vote_boll": -1}),
            _trade(ret_pct=25.5, features={"vote_boll": -1}),
        ]
        buckets = holdstats.factor_buckets(trades)
        self.assertEqual(list(buckets), ["boll|+1", "boll|-1"],
                         "笔数相同（2:2）按桶名升序")
        self.assertEqual(buckets["boll|+1"],
                         {"n": 2, "win_rate": 0.5,
                          "avg_return": 5.0, "median_return": 5.0},
                         "ret=0 算输，win_rate 是 0~1 的比例")
        self.assertEqual(buckets["boll|-1"],
                         {"n": 2, "win_rate": 0.5,
                          "avg_return": 10.25, "median_return": 10.25})

    def test_zero_vote_is_a_separate_bucket(self):
        """票向 0 是独立桶（`ma|0`），不能并进 +1 / -1。"""
        trades = [
            _trade(ret_pct=4.0, features={"vote_ma": 0}),
            _trade(ret_pct=-4.0, features={"vote_ma": 0}),
            _trade(ret_pct=8.0, features={"vote_ma": 1}),
        ]
        buckets = holdstats.factor_buckets(trades)
        self.assertEqual(list(buckets), ["ma|0", "ma|+1"], "n 降序：0 票有 2 笔")
        self.assertEqual(buckets["ma|0"], {"n": 2, "win_rate": 0.5,
                                           "avg_return": 0.0,
                                           "median_return": 0.0})
        self.assertEqual(buckets["ma|+1"], {"n": 1, "win_rate": 1.0,
                                            "avg_return": 8.0,
                                            "median_return": 8.0})

    def test_rounding_and_odd_median(self):
        """win_rate 保留 4 位、收益保留 2 位；奇数样本的中位数取中间那笔。"""
        trades = [_trade(ret_pct=ret, features={"vote_rsi": 1})
                  for ret in (10.0, 0.0, -2.0)]
        bucket = holdstats.factor_buckets(trades)["rsi|+1"]
        self.assertEqual(bucket["n"], 3)
        self.assertEqual(bucket["win_rate"], 0.3333, "1/3 保留 4 位")
        self.assertEqual(bucket["avg_return"], 2.67, "8/3 保留 2 位")
        self.assertEqual(bucket["median_return"], 0.0, "中位数是 0，不是均值 2.67")

    def test_invalid_votes_are_skipped(self):
        """票向不是 -1/0/1（None/字符串/布尔/越界/非整数）一律跳过。"""
        trades = [_trade(ret_pct=5.0, features={
            "vote_boll": None, "vote_ma": 2, "vote_rsi": -2,
            "vote_kdj_macd": 1.5, "vote_arbr": "1", "vote_aroon": True,
            "vote_fund_flow": False, "vote_rsrs": 1,
            "vote_": 1, "score": 1, 3: 1,
        })]
        buckets = holdstats.factor_buckets(trades)
        self.assertEqual(list(buckets), ["rsrs|+1"],
                         "只有合法票向 rsrs=1 计数")
        self.assertEqual(buckets["rsrs|+1"]["n"], 1)

    def test_non_dict_features_and_open_trades_are_skipped(self):
        """未平仓的 trade、features 不是 dict 的 trade 都不进桶。"""
        trades = [
            _trade(ret_pct=None, sell_price=None,
                   features={"vote_boll": 1}),          # 未平仓
            _trade(features=None),
            _trade(features=[]),
            _trade(features="vote_boll=1"),
            _trade(ret_pct=3.0, features={"vote_boll": -1}),   # 唯一有效
        ]
        buckets = holdstats.factor_buckets(trades)
        self.assertEqual(list(buckets), ["boll|-1"])
        self.assertEqual(buckets["boll|-1"], {"n": 1, "win_rate": 1.0,
                                              "avg_return": 3.0,
                                              "median_return": 3.0})

    def test_one_trade_counts_in_every_vote_bucket(self):
        """同一笔 trade 的多个因子各进各的桶。"""
        trades = [_trade(ret_pct=12.0, features={"vote_boll": 1,
                                                 "vote_ma": -1,
                                                 "vote_rsi": 0})]
        buckets = holdstats.factor_buckets(trades)
        self.assertEqual(list(buckets), ["boll|+1", "ma|-1", "rsi|0"],
                         "n 都是 1，按桶名升序")
        for label in ("boll|+1", "ma|-1", "rsi|0"):
            self.assertEqual(buckets[label], {"n": 1, "win_rate": 1.0,
                                              "avg_return": 12.0,
                                              "median_return": 12.0})

    def test_n_desc_then_name_asc(self):
        trades = [
            _trade(ret_pct=1.0, features={"vote_ma": 1}),
            _trade(ret_pct=2.0, features={"vote_ma": 1, "vote_kdj_macd": -1}),
            _trade(ret_pct=3.0, features={"vote_kdj_macd": -1}),
            _trade(ret_pct=4.0, features={"vote_boll": 0}),
        ]
        buckets = holdstats.factor_buckets(trades)
        self.assertEqual(list(buckets), ["kdj_macd|-1", "ma|+1", "boll|0"],
                         "笔数降序；同为 2 笔时 kdj_macd < ma")
        self.assertEqual([buckets[label]["n"] for label in buckets], [2, 2, 1])

    def test_order_independent(self):
        """打乱 trades 顺序，结果（含键顺序）完全一致。"""
        base = [
            _trade(ret_pct=10.0, features={"vote_boll": 1, "vote_ma": 0}),
            _trade(ret_pct=-3.0, features={"vote_boll": -1, "vote_ma": 0}),
            _trade(ret_pct=7.5, features={"vote_boll": 1, "vote_ma": 1}),
            _trade(ret_pct=-1.5, features={"vote_kdj_macd": -1}),
        ]
        expected = holdstats.factor_buckets(base)
        self.assertEqual(list(expected),
                         ["boll|+1", "ma|0", "boll|-1", "kdj_macd|-1", "ma|+1"],
                         "顺序被钉死：n 降序 → 桶名升序")
        self.assertEqual(holdstats.factor_buckets(list(reversed(base))),
                         expected)
        shuffled = list(base)
        random.Random(0).shuffle(shuffled)
        self.assertEqual(holdstats.factor_buckets(shuffled), expected)
        self.assertEqual(list(holdstats.factor_buckets(shuffled)), list(expected))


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
                                       "open_positions", "skipped_sells",
                                       "by_factor"])
        self.assertEqual(saved["source"], {"type": "json", "path": path})
        self.assertEqual(saved["summary"]["trades"], 1)
        self.assertEqual(saved["summary"]["open"], 1)
        self.assertEqual(saved["skipped_sells"], 0)
        self.assertEqual(saved["by_factor"], {}, "没给 --by-factor 时是空 dict")
        self.assertEqual(len(saved["trades"]), 1)
        self.assertEqual(list(saved["trades"][0]), ["code", "buy_date", "sell_date",
                                                    "hold_days", "buy_price",
                                                    "sell_price", "ret_pct",
                                                    "pnl", "reason", "features"])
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


# ── CLI：--by-factor ───────────────────────────────────────────────────────

class TestCliByFactor(_HoldstatsTempDirCase):
    def _run_with_out(self, argv):
        """跑 main(argv + --out)，返回 (stdout, 落盘 JSON)。"""
        out_path = self.path("out.json")
        rc, out, err = _run_cli([*argv, "--out", out_path])
        self.assertEqual(rc, 0, err)
        with open(out_path, "r", encoding="utf-8") as fh:
            return out, json.load(fh)

    def test_flag_prints_section_and_fills_json(self):
        path = self.write_json({"orders": _factor_orders()})
        out, saved = self._run_with_out(["--json", path, "--by-factor"])
        self.assertIn("按因子归因", out)
        self.assertIn("boll|+1", out, "每桶一行，桶名原样进表格")
        self.assertIn("ma|0", out)
        self.assertLess(out.index("卖出原因"), out.index("按因子归因"))
        self.assertLess(out.index("按因子归因"), out.index("长持仓亏损"),
                        "新段落插在卖出原因与长持仓亏损之间")

        self.assertEqual(list(saved["by_factor"]), ["boll|+1", "ma|0"])
        self.assertEqual(saved["by_factor"]["boll|+1"],
                         {"n": 2, "win_rate": 0.5,
                          "avg_return": 0.0, "median_return": 0.0})
        self.assertEqual(saved["by_factor"]["ma|0"],
                         {"n": 1, "win_rate": 1.0,
                          "avg_return": 10.0, "median_return": 10.0})
        self.assertEqual(json.loads(json.dumps(saved["by_factor"])),
                         saved["by_factor"], "落盘 JSON 能原样读回")
        self.assertEqual(saved["trades"][0]["features"],
                         {"vote_boll": 1, "vote_ma": 0},
                         "trade 带买入单因子，落盘后可再喂回来归因")

    def test_without_flag_json_is_empty_and_text_unchanged(self):
        path = self.write_json({"orders": _factor_orders()})
        out, saved = self._run_with_out(["--json", path])
        self.assertNotIn("按因子归因", out, "没给 flag 不新增段落")
        self.assertEqual(saved["by_factor"], {})
        self.assertEqual(list(saved), ["source", "summary", "trades",
                                       "open_positions", "skipped_sells",
                                       "by_factor"])
        self.assertIn("配对成交 2 笔 | 未平仓 0 笔 | 跳过卖出 0 笔", out)
        self.assertIn("持有天数 中位 30 天 | p90 30 天", out)
        positions = [out.index(text) for text in
                     ("持有天数分布", "卖出原因", "长持仓亏损")]
        self.assertEqual(positions, sorted(positions), "原有段落顺序不变")

    def test_flag_without_features_says_nothing_to_attribute(self):
        path = self.write_json({"orders": [_buy(), _sell()]})
        out, saved = self._run_with_out(["--json", path, "--by-factor"])
        self.assertIn("按因子归因", out)
        self.assertIn("没有可归因的因子票", out, "空桶要有一句人话，不是空表")
        self.assertEqual(saved["by_factor"], {})

    def test_run_mode_also_attributes(self):
        codes = self.write_text("600519\n")
        out_path = self.path("run.json")
        with mock.patch("backend.engine.backtest.BacktestEngine") as engine_cls:
            engine_cls.return_value.run.return_value = {
                "status": "done", "error": None, "orders": _factor_orders()}
            rc, out, err = _run_cli(["--run", "--codes-file", codes,
                                     "--by-factor", "--out", out_path])
        self.assertEqual(rc, 0, err)
        self.assertIn("按因子归因", out)
        with open(out_path, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(list(saved["by_factor"]), ["boll|+1", "ma|0"])
        self.assertEqual(saved["source"]["type"], "run")


# ── 池过滤：纯函数 ─────────────────────────────────────────────────────────

# 510300 / 159915 走 `is_etf_code` 的前缀口径（51 / 15），600519 / 000001 是个股。
ETF_CODE, ETF_CODE2 = "510300", "159915"
STOCK_CODE, STOCK_CODE2 = "600519", "000001"


def _mixed_orders():
    """一只 ETF 一笔完整买卖 + 一只个股一笔完整买卖（配对前一共 4 单）。"""
    return [
        _buy("2024-01-02", code=ETF_CODE, price=4.0),
        _sell("2024-02-01", code=ETF_CODE, price=4.4),
        _buy("2024-01-03", code=STOCK_CODE, price=10.0),
        _sell("2024-02-02", code=STOCK_CODE, price=11.0),
    ]


class TestPoolFilterPure(unittest.TestCase):
    def test_instruments_normalizes_dedups_and_sorts(self):
        """`instruments` 归一后缀、去重、字典序；非 dict / 空代码不进清单。"""
        orders = [
            _buy(code="600519.SH"), _buy(code="sh600519"), _buy(code="000001"),
            {"action": "买入"}, "不是 dict", _buy(code=""),
        ]
        self.assertEqual(holdstats.instruments(orders), ["000001", "600519"])
        self.assertEqual(holdstats.instruments([]), [])
        self.assertEqual(holdstats.instruments(None), [])

    def test_filter_orders_identity_without_flags(self):
        """`all` + 没池文件 = 原样返回（同一个 order 对象，不动任何一单）。"""
        orders = _mixed_orders()
        filtered = holdstats.filter_orders(orders)
        self.assertEqual(list(filtered), orders)
        self.assertIs(filtered[0], orders[0])
        self.assertEqual(filtered.filtered_out, 0)
        self.assertIsInstance(filtered, holdstats.FilteredOrders)

    def test_filter_orders_keeps_whole_instrument(self):
        """按代码整只取舍：ETF 的买单和卖单一起走，不会只留买单。"""
        orders = _mixed_orders()
        filtered = holdstats.filter_orders(orders, "stock")
        self.assertEqual([o["code"] for o in filtered], [STOCK_CODE, STOCK_CODE])
        self.assertEqual(filtered.filtered_out, 2)
        self.assertEqual(filtered.filtered_buys, 1)
        self.assertEqual(filtered.filtered_sells, 1)
        self.assertEqual(filtered.dropped_codes, [ETF_CODE])
        self.assertEqual(filtered.kept_codes, [STOCK_CODE])

        trades = holdstats.pair_trades(filtered)
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["code"], STOCK_CODE)
        self.assertEqual(trades.skipped_sells, 0, "被筛掉的卖单不算脏数据")
        self.assertEqual(len(trades.open_positions), 0, "不能产生假未平仓")

    def test_filter_orders_pool_codes_intersect_with_type(self):
        """池文件与类型过滤是交集：`stock` + 只列 ETF 的池文件 = 空。"""
        orders = _mixed_orders()
        filtered = holdstats.filter_orders(orders, "stock", [ETF_CODE])
        self.assertEqual(list(filtered), [])
        self.assertEqual(filtered.filtered_out, 4)
        self.assertEqual(filtered.dropped_codes, sorted([STOCK_CODE, ETF_CODE]))
        self.assertEqual(filtered.kept_codes, [])

    def test_filter_orders_pool_codes_accept_suffix(self):
        """池文件里的 `.SH` / `sh` 前缀都要能对上归一后的代码。"""
        orders = _mixed_orders()
        filtered = holdstats.filter_orders(orders, "all",
                                           ["600519.SH", "sh510300", "# 注释"])
        self.assertEqual(sorted(o["code"] for o in filtered),
                         [ETF_CODE, ETF_CODE, STOCK_CODE, STOCK_CODE])
        self.assertEqual(filtered.filtered_out, 0)

    def test_filter_type_keeps_every_etf_prefix(self):
        """51 / 15 两个前缀都算 ETF（判定走 is_etf_code 的前缀口径）。"""
        orders = [
            _buy("2024-01-02", code=ETF_CODE), _sell("2024-02-01", code=ETF_CODE),
            _buy("2024-01-03", code=ETF_CODE2), _sell("2024-02-02", code=ETF_CODE2),
            _buy("2024-01-04", code=STOCK_CODE), _sell("2024-02-03", code=STOCK_CODE),
        ]
        filtered = holdstats.filter_orders(orders, "etf")
        self.assertEqual(sorted({o["code"] for o in filtered}),
                         sorted([ETF_CODE, ETF_CODE2]))
        self.assertEqual(filtered.filtered_out, 2, "个股那一对整只剔除")
        self.assertEqual(len(holdstats.pair_trades(filtered)), 2)

    def test_filter_orders_rejects_bad_type(self):
        with self.assertRaises(ValueError):
            holdstats.filter_orders(_mixed_orders(), "bond")

    def test_build_universe_caps_codes_at_40(self):
        """`codes` 按字典序最多 40 个，`pool_size` 仍是完整只数。"""
        codes = [f"{100000 + i}" for i in range(45)]
        universe = holdstats.build_universe(reversed(codes), "stock")
        self.assertEqual(universe["filter_type"], "stock")
        self.assertEqual(universe["pool_size"], 45)
        self.assertEqual(len(universe["codes"]), 40)
        self.assertEqual(universe["codes"], sorted(codes)[:40])
        self.assertEqual(holdstats.build_universe([{"code": "600519"}])["pool_size"],
                         0, "误传 order dict 不能变成 str(dict) 的伪代码")

    def test_format_universe_and_filtered_lines(self):
        """口径行 / 过滤行的原文；没有剔除时过滤行不出现。"""
        universe = holdstats.build_universe(["600519"], "all")
        self.assertEqual(holdstats.format_universe(universe), "池：all（1 只）")
        self.assertEqual(holdstats.format_universe(universe, "pool-file"),
                         "池：pool-file（1 只）")

        filtered = holdstats.filter_orders(_mixed_orders(), "stock")
        self.assertEqual(holdstats.format_filtered(filtered),
                         "过滤剔除 2 单（买 1 / 卖 1）")
        self.assertIsNone(holdstats.format_filtered(holdstats.filter_orders([])))


# ── CLI：池过滤（--filter-type / --pool-file） ─────────────────────────────

class TestCliPoolFilter(_HoldstatsTempDirCase):
    def _run_with_out(self, argv, orders=None):
        """跑 main(argv + --out)，返回 (stdout, 落盘 JSON)。"""
        path = self.write_json({"orders": orders if orders is not None else _mixed_orders()})
        out_path = self.path("out.json")
        rc, out, err = _run_cli(["--json", path, *argv, "--out", out_path])
        self.assertEqual(rc, 0, err)
        with open(out_path, "r", encoding="utf-8") as fh:
            return out, json.load(fh)

    def test_filter_type_etf_keeps_only_etf(self):
        out, saved = self._run_with_out(["--filter-type", "etf"])
        self.assertIn("池：etf（1 只）", out, "首行打印生效口径")
        self.assertIn("过滤剔除 2 单（买 1 / 卖 1）", out)
        self.assertIn("配对成交 1 笔 | 未平仓 0 笔 | 跳过卖出 0 笔", out)
        self.assertEqual([t["code"] for t in saved["trades"]], [ETF_CODE])
        self.assertEqual(saved["trades"][0]["buy_price"], 4.0)
        self.assertEqual(saved["trades"][0]["sell_price"], 4.4, "卖单不能被筛掉")
        self.assertEqual(saved["open_positions"], [], "不能留下假未平仓")
        self.assertEqual(saved["universe"],
                         {"filter_type": "etf", "pool_size": 1, "codes": [ETF_CODE]})
        self.assertEqual(saved["filtered_out"], {"total": 2, "buys": 1, "sells": 1})

    def test_filter_type_stock_keeps_only_stock(self):
        out, saved = self._run_with_out(["--filter-type", "stock"])
        self.assertIn("池：stock（1 只）", out)
        self.assertEqual([t["code"] for t in saved["trades"]], [STOCK_CODE])
        self.assertEqual(saved["universe"]["filter_type"], "stock")
        self.assertEqual(saved["universe"]["codes"], [STOCK_CODE])

    def test_pool_file_alone_uses_pool_file_label(self):
        pool = self.write_text("# 只留一只\n510300.SH\n", name="pool.txt")
        out, saved = self._run_with_out(["--pool-file", pool])
        self.assertIn("池：pool-file（1 只）", out)
        self.assertEqual([t["code"] for t in saved["trades"]], [ETF_CODE])
        self.assertEqual(saved["universe"],
                         {"filter_type": "all", "pool_size": 1, "codes": [ETF_CODE]})

    def test_pool_file_and_filter_type_intersect(self):
        """`--filter-type stock` + 池文件（ETF + 个股 + 清单里没有的票）= 交集。"""
        pool = self.write_text("# ETF 不要，000002 不在 orders 里\n"
                               "510300\n600519.SH\n000002\n", name="pool.txt")
        out, saved = self._run_with_out(["--filter-type", "stock", "--pool-file", pool])
        self.assertIn("池：pool-file（1 只）", out, "交集只剩 600519")
        self.assertEqual(saved["universe"]["filter_type"], "stock")
        self.assertEqual(saved["universe"]["codes"], [STOCK_CODE])
        self.assertEqual([t["code"] for t in saved["trades"]], [STOCK_CODE])

    def test_whole_instrument_drop_has_no_fake_open_position(self):
        """③ 某只 ETF 有买有卖（还多一笔未平仓）→ 整只剔除，不产生假未平仓。"""
        orders = [
            _buy("2024-01-02", code=ETF_CODE, price=4.0),
            _buy("2024-03-01", code=ETF_CODE, price=4.1),
            _sell("2024-02-01", code=ETF_CODE, price=4.4),
            _buy("2024-01-03", code=STOCK_CODE, price=10.0),
            _sell("2024-02-02", code=STOCK_CODE, price=11.0),
        ]
        out, saved = self._run_with_out(["--filter-type", "stock"], orders=orders)
        self.assertIn("配对成交 1 笔 | 未平仓 0 笔 | 跳过卖出 0 笔", out)
        self.assertEqual(saved["summary"]["open"], 0)
        self.assertEqual(saved["open_positions"], [])
        self.assertEqual(saved["skipped_sells"], 0)
        self.assertEqual(saved["filtered_out"], {"total": 3, "buys": 2, "sells": 1},
                         "ETF 的两笔买单 + 一笔卖单整只剔除")
        self.assertEqual([t["code"] for t in saved["trades"]], [STOCK_CODE])

    def test_filtered_sells_do_not_pollute_skipped_sells(self):
        """被筛掉的卖出记 filtered_out，不记 skipped_sells（两本账）。"""
        orders = [
            _sell("2024-01-05", code=ETF_CODE, price=4.1),   # 无买入的 ETF 卖出
            _buy("2024-01-03", code=STOCK_CODE, price=10.0),
            _sell("2024-02-02", code=STOCK_CODE, price=11.0),
        ]
        out, saved = self._run_with_out(["--filter-type", "stock"], orders=orders)
        self.assertIn("跳过卖出 0 笔", out)
        self.assertIn("过滤剔除 1 单（买 0 / 卖 1）", out)
        self.assertEqual(saved["skipped_sells"], 0)
        self.assertEqual(saved["filtered_out"], {"total": 1, "buys": 0, "sells": 1})

    def test_no_flags_keeps_output_and_json_unchanged(self):
        """⑤ 不传新参数：不加「池」行、JSON 不多键（现有金标即逐字节契约）。"""
        out, saved = self._run_with_out([])
        self.assertNotIn("池：", out)
        self.assertNotIn("过滤剔除", out)
        self.assertEqual(list(saved), ["source", "summary", "trades",
                                       "open_positions", "skipped_sells",
                                       "by_factor"])
        self.assertIn("配对成交 2 笔 | 未平仓 0 笔 | 跳过卖出 0 笔", out)

    def test_explicit_all_prints_universe_without_dropping_anything(self):
        """显式 `--filter-type all`：一行都不筛，但要打印「池：all（N 只）」。"""
        out, saved = self._run_with_out(["--filter-type", "all"])
        self.assertIn("池：all（2 只）", out)
        self.assertNotIn("过滤剔除", out, "没剔除任何单就不打噪音行")
        self.assertEqual(saved["summary"]["trades"], 2)
        self.assertEqual(saved["filtered_out"], {"total": 0, "buys": 0, "sells": 0})
        self.assertEqual(saved["universe"],
                         {"filter_type": "all", "pool_size": 2,
                          "codes": [ETF_CODE, STOCK_CODE]})

    def test_universe_json_structure(self):
        """⑥ `universe` 三个键、类型对、codes 字典序且 ≤40。

        `pool_size` 数的是**报告里出现过的**标的（orders 去重），不是池文件的
        行数 —— 池文件里的 000002 没成交，不该算进这只池的规模。
        """
        pool = self.write_text("600519\n510300\n000002\n", name="pool.txt")
        _, saved = self._run_with_out(["--pool-file", pool])
        universe = saved["universe"]
        self.assertEqual(list(universe), ["filter_type", "pool_size", "codes"])
        self.assertEqual(universe["filter_type"], "all")
        self.assertEqual(universe["pool_size"], 2)
        self.assertEqual(universe["codes"], [ETF_CODE, STOCK_CODE],
                         "codes 按字典序")
        self.assertLessEqual(len(universe["codes"]), 40)
        self.assertEqual(json.loads(json.dumps(universe)), universe, "可原样读回")

    def test_bad_filter_type_exits_2_in_json_mode(self):
        """④ 非法 filter-type 在 --json 模式也退出 2（旧版只在 --run 校验）。"""
        path = self.write_json({"orders": _mixed_orders()})
        rc, out, err = _run_cli(["--json", path, "--filter-type", "bond"])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--filter-type", err)
        self.assertNotIn("Traceback", err)

    def test_pool_file_missing_exits_2(self):
        path = self.write_json({"orders": _mixed_orders()})
        rc, _, err = _run_cli(["--json", path, "--pool-file", self.path("nope.txt")])
        self.assertEqual(rc, 2)
        self.assertIn("--pool-file", err)
        self.assertNotIn("Traceback", err)

    def test_pool_file_empty_exits_2(self):
        path = self.write_json({"orders": _mixed_orders()})
        pool = self.write_text("# 只有注释\n\n", name="empty.txt")
        rc, _, err = _run_cli(["--json", path, "--pool-file", pool])
        self.assertEqual(rc, 2)
        self.assertIn("没有可用代码", err)

    def test_run_mode_filters_before_engine(self):
        """`--run`：代码清单先和池文件（∩ 类型）求交，引擎只收到交集。"""
        codes = self.write_text("510300\n600519\n000001\n", name="codes.txt")
        pool = self.write_text("600519\n510300\n", name="pool.txt")
        out_path = self.path("run.json")
        with mock.patch("backend.engine.backtest.BacktestEngine") as engine_cls:
            engine_cls.return_value.run.return_value = {
                "status": "done", "error": None, "orders": _mixed_orders()}
            rc, out, err = _run_cli(["--run", "--codes-file", codes,
                                     "--pool-file", pool, "--filter-type", "stock",
                                     "--out", out_path])
        self.assertEqual(rc, 0, err)
        self.assertEqual(engine_cls.call_args[0][0]["universe"], [STOCK_CODE])
        self.assertIn("池：pool-file（1 只）", out)
        self.assertIn("配对成交 1 笔", out)


# ── CLI：--json 的输入形状（裸列表 / 带 orders 的 dict） ────────────────────

class TestCliJsonOrderShapes(_HoldstatsTempDirCase):
    """钉住 `backtest_pool --orders-out` 的裸列表契约与非法形状的退出码。

    认这几种形状：裸列表 `[...]`、`{"orders": [...]}`、`{"result": {"orders":
    ...}}`、`{"data": {"orders": ...}}`。非法形状（dict 里没有 orders、orders
    里混非 dict、顶层是字符串/数字）一律 stderr 一行中文 + 退出码 2，不抛栈。
    """

    def test_bare_list_from_orders_out_pairs(self):
        """① 裸列表（2 买 1 卖）：直接可读，FIFO 正确配对，不需要手工包 dict。"""
        orders = [
            _buy("2024-01-02", code="600519", price=10.0),
            _buy("2024-01-10", code="000001", price=5.0),
            _sell("2024-02-01", code="600519", price=12.0, hold_days=30,
                  reason="止盈 20.0%"),
        ]
        path = self.write_json(orders, name="orders.json")   # 顶层就是列表
        out_path = self.path("out.json")
        rc, out, err = _run_cli(["--json", path, "--out", out_path])
        self.assertEqual(rc, 0, err)
        self.assertNotIn("错误：", err)
        self.assertIn("配对成交 1 笔 | 未平仓 1 笔 | 跳过卖出 0 笔", out)

        with open(out_path, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(saved["summary"]["trades"], 1)
        self.assertEqual(len(saved["trades"]), 1)
        trade = saved["trades"][0]
        self.assertEqual(trade["code"], "600519")
        self.assertEqual(trade["buy_date"], "2024-01-02")
        self.assertEqual(trade["sell_date"], "2024-02-01")
        self.assertEqual(trade["hold_days"], 30)
        self.assertEqual(trade["ret_pct"], 20.0, "10 → 12 应配出 +20%")
        self.assertEqual([p["code"] for p in saved["open_positions"]], ["000001"],
                         "没等到卖出的买入进未平仓")

    def test_empty_orders_list_reports_zero(self):
        """② `{"orders": []}`：合法空结果（不是坏文件），打印「配对 0 笔」。"""
        path = self.write_json({"orders": []})
        rc, out, err = _run_cli(["--json", path])
        self.assertEqual(rc, 0, err)
        self.assertNotIn("错误：", err)
        self.assertIn("配对成交 0 笔 | 未平仓 0 笔 | 跳过卖出 0 笔", out)
        self.assertIn("没有已平仓的成交", out)

    def test_dict_without_orders_exits_2(self):
        """③ 非法形状 `{"foo": 1}`：退出 2 + 中文错误，不抛栈。"""
        rc, out, err = _run_cli(["--json", self.write_json({"foo": 1})])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertTrue(err.startswith("错误："), err)
        self.assertIn("没有 orders 字段", err)
        self.assertNotIn("Traceback", err, "不能抛栈")

    def test_top_level_scalar_exits_2(self):
        """④ 顶层是字符串 / 数字：退出 2（既不是列表也不是对象）。"""
        for name, text in (("string.json", '"orders"'), ("number.json", "42")):
            with self.subTest(payload=text):
                path = self.write_text(text, name=name)
                rc, out, err = _run_cli(["--json", path])
                self.assertEqual(rc, 2)
                self.assertEqual(out, "")
                self.assertTrue(err.startswith("错误："), err)
                self.assertIn("不是对象或列表", err)
                self.assertNotIn("Traceback", err)

    def test_bare_list_with_non_dict_element_exits_2(self):
        """⑤ 裸列表里的非 dict 元素被拒：指出第几条，比「配对 0 笔」更早暴露坏文件。"""
        path = self.write_json([_buy(), "not-an-order", _sell()], name="junk.json")
        rc, out, err = _run_cli(["--json", path])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertTrue(err.startswith("错误："), err)
        self.assertIn("第 2 条", err)
        self.assertIn("不是对象", err)
        self.assertNotIn("Traceback", err)

    def test_dict_orders_with_non_dict_element_exits_2(self):
        """`{"orders": [...]}` 里混非 dict 同样拒绝 —— 入口层对三种形状一视同仁。"""
        payload = {"orders": [_buy(), 42]}
        rc, out, err = _run_cli(["--json", self.write_json(payload)])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("第 2 条", err)
        self.assertNotIn("Traceback", err)

    def test_json_accepts_data_orders(self):
        """`{"data": {"orders": ...}}` 也认（接口 / 任务结果的信封形状）。"""
        payload = {"code": 0, "data": {"orders": [_buy(), _sell()]}}
        rc, out, err = _run_cli(["--json", self.write_json(payload)])
        self.assertEqual(rc, 0, err)
        self.assertIn("配对成交 1 笔", out)

    def test_load_orders_unit_shapes(self):
        """纯函数：形状优先级、空列表，以及非法元素在入口层一律拒绝。

        顶层 `orders` 优先于 `result` / `data`（旧行为）；`orders` 里的非 dict
        条目由 `load_orders` 抛 ValueError（CLI 转退出码 2），而 `pair_trades`
        自己仍会跳过它们 —— 两层契约分开钉住，互不牵连。
        """
        self.assertEqual(holdstats.load_orders([]), [])
        self.assertEqual(holdstats.load_orders({"orders": []}), [])
        self.assertEqual(holdstats.load_orders({"result": {"orders": []}}), [])
        self.assertEqual(holdstats.load_orders({"data": {"orders": []}}), [])

        nested = {"orders": [{"code": "A"}],
                  "result": {"orders": [{"code": "B"}]}}
        self.assertEqual(holdstats.load_orders(nested), [{"code": "A"}],
                         "顶层 orders 优先")

        for bad in (["junk"], {"orders": [_buy(), "junk"]},
                    {"result": {"orders": [None]}}, {"orders": None},
                    {"orders": [1, 2]}):
            with self.subTest(payload=bad):
                with self.assertRaises(ValueError):
                    holdstats.load_orders(bad)

        self.assertEqual(len(holdstats.pair_trades(["junk", _buy(), _sell()])), 1,
                         "纯函数层仍容忍非 dict 条目（旧契约不变）")


if __name__ == "__main__":
    unittest.main()
