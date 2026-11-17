"""vol_profile 的纯逻辑与 CLI 测试（只用标准库，不碰 Mongo / 网络）。

覆盖三块：
- 纯函数：realized_vol / pair_trades / bucketize / load_bands 的口径与边界；
- 行情入口：entry_vol 只看买入日及之前、读不到数据一律 None（打桩 bar_store）；
- CLI：退出码 2 的几条路、--json 的键集合、--label 过滤、表格的 ASCII 与宽度。

CLI 测试一律 monkeypatch `vol_profile.entry_vol`，所以整套用例不需要 Mongo。
"""
import contextlib
import io
import json
import math
import os
import shutil
import statistics
import tempfile
import unittest
from unittest import mock

from backend.engine import bar_store
from backend.scripts import vol_profile

# 两份夹具共用的波动率表：key 是 (code, 买入日)，value 是年化比例。
_FIXTURE_VOLS = {
    ("600519", "2024-01-02"): 0.10,
    ("000001", "2024-02-01"): 0.30,
}


def _run_cli(argv):
    """跑 main() 并收走 stdout / stderr（argparse 的输出也一起收）。"""
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = vol_profile.main(argv)
    return code, out.getvalue(), err.getvalue()


def _order(action, date, code="600519", price=10.0, quantity=100, **extra):
    """造一笔订单；`amount` 默认补齐，`extra` 可以覆盖任意字段。"""
    order = {
        "action": action,
        "code": code,
        "date": date,
        "price": price,
        "quantity": quantity,
        "amount": round(price * quantity, 6),
    }
    order.update(extra)
    return order


def _trade(vol, ret, notional=1000.0, reason="", code="600519",
           buy_date="2024-01-02"):
    """造一条已配对的成交（bucketize 的输入）。"""
    return {
        "code": code,
        "buy_date": buy_date,
        "sell_date": "2024-02-01",
        "buy_price": 10.0,
        "sell_price": 11.0,
        "notional": notional,
        "ret": ret,
        "reason": reason,
        "vol": vol,
    }


class _FakeFrame:
    """只实现 `frame["date"]` / `frame["close"]` 的最小 DataFrame 替身。"""

    def __init__(self, dates, closes):
        self._columns = {"date": list(dates), "close": list(closes)}

    def __getitem__(self, key):
        return self._columns[key]


class VolProfileRealizedVolTest(unittest.TestCase):
    """已实现波动率：样本标准差 × sqrt(252)，窗口右端是最后一根收盘价。"""

    def test_exact_sample_stdev_of_known_returns(self):
        closes = [100.0, 110.0, 99.0, 108.9]
        returns = [110.0 / 100.0 - 1.0, 99.0 / 110.0 - 1.0, 108.9 / 99.0 - 1.0]
        expected = statistics.stdev(returns) * math.sqrt(vol_profile.TRADING_DAYS)
        self.assertAlmostEqual(
            vol_profile.realized_vol(closes, 3), expected, places=12)
        self.assertGreater(vol_profile.realized_vol(closes, 3), 0.0)

    def test_too_few_returns_is_none(self):
        self.assertIsNone(vol_profile.realized_vol([100.0, 101.0], 5))
        self.assertIsNone(vol_profile.realized_vol([], 20))
        self.assertIsNone(vol_profile.realized_vol([100.0], 1))
        self.assertIsNone(vol_profile.realized_vol(None, 20))

    def test_non_positive_closes_are_skipped(self):
        # 0 元那根两侧的收益都不成立：只剩 (102,103)、(103,104) 两个有效收益。
        closes = [100.0, 0.0, 102.0, 103.0, 104.0]
        self.assertIsNone(vol_profile.realized_vol(closes, 3))
        expected = statistics.stdev([103.0 / 102.0 - 1.0, 104.0 / 103.0 - 1.0])
        expected *= math.sqrt(vol_profile.TRADING_DAYS)
        self.assertAlmostEqual(vol_profile.realized_vol(closes, 2), expected, places=12)

    def test_non_numeric_points_are_skipped(self):
        closes = [100.0, "not-a-price", 102.0, 103.0]
        # 脏点两侧的收益都作废，只剩 (102,103) 一个 → 不够 lookback=2
        self.assertIsNone(vol_profile.realized_vol(closes, 2))
        self.assertIsNone(vol_profile.realized_vol(closes, 1))

    def test_lookback_below_two_is_none(self):
        for lookback in (1, 0, -5, "x", None):
            self.assertIsNone(
                vol_profile.realized_vol([100.0, 101.0, 102.0], lookback), lookback)

    def test_uses_only_the_tail_window(self):
        closes = [100.0 + index for index in range(10)]
        tail = [107.0, 108.0, 109.0]
        expected = statistics.stdev([tail[1] / tail[0] - 1.0, tail[2] / tail[1] - 1.0])
        expected *= math.sqrt(vol_profile.TRADING_DAYS)
        self.assertAlmostEqual(vol_profile.realized_vol(closes, 2), expected, places=12)
        self.assertNotAlmostEqual(
            vol_profile.realized_vol(closes, 2),
            vol_profile.realized_vol(closes, 9),
            places=6,
        )


class VolProfilePairTradesTest(unittest.TestCase):
    """FIFO 配对：同代码各自排队，卖出平最早的一笔买入。"""

    def test_fifo_matches_oldest_buy_per_code(self):
        orders = [
            _order("买入", "2024-01-02", price=10.0),
            _order("买入", "2024-01-10", price=20.0),
            _order("卖出", "2024-02-01", price=11.0),
            _order("卖出", "2024-02-10", price=18.0),
        ]
        trades, stats = vol_profile.pair_trades(orders)
        self.assertEqual([trade["buy_price"] for trade in trades], [10.0, 20.0])
        self.assertEqual([trade["sell_price"] for trade in trades], [11.0, 18.0])
        self.assertAlmostEqual(trades[0]["ret"], 0.1)
        self.assertAlmostEqual(trades[1]["ret"], -0.1)
        self.assertEqual(trades[0]["buy_date"], "2024-01-02")
        self.assertEqual(trades[0]["sell_date"], "2024-02-01")
        self.assertEqual(stats, {"unpaired": 0, "skipped": 0})

    def test_queues_are_independent_per_code(self):
        orders = [
            _order("买入", "2024-01-02", code="600519", price=10.0),
            _order("买入", "2024-01-02", code="000001", price=5.0),
            _order("卖出", "2024-01-05", code="000001", price=6.0),
        ]
        trades, stats = vol_profile.pair_trades(orders)
        self.assertEqual([trade["code"] for trade in trades], ["000001"])
        self.assertAlmostEqual(trades[0]["ret"], 0.2)
        self.assertEqual(stats, {"unpaired": 1, "skipped": 0})

    def test_unmatched_sell_is_counted_as_skipped(self):
        trades, stats = vol_profile.pair_trades(
            [_order("卖出", "2024-01-05", price=11.0)])
        self.assertEqual(trades, [])
        self.assertEqual(stats, {"unpaired": 0, "skipped": 1})

    def test_unpaired_buy_is_counted(self):
        trades, stats = vol_profile.pair_trades(
            [_order("买入", "2024-01-05", price=11.0)])
        self.assertEqual(trades, [])
        self.assertEqual(stats, {"unpaired": 1, "skipped": 0})

    def test_stats_counters_mix_with_junk_entries(self):
        orders = [
            "junk",
            {"action": "hold", "code": "600519"},
            _order("买入", "2024-01-02", code="600519"),
            _order("买入", "2024-01-03", code="600519"),
            _order("卖出", "2024-01-04", code="600519"),
            _order("卖出", "2024-01-05", code="000001"),
        ]
        trades, stats = vol_profile.pair_trades(orders)
        self.assertEqual(len(trades), 1)
        self.assertEqual(stats, {"unpaired": 1, "skipped": 1})

    def test_notional_fallback_and_reason(self):
        buy = {"action": "买入", "code": "600519", "date": "2024-01-02",
               "price": 10.0, "quantity": 100}          # 没有 amount 字段
        sell = _order("卖出", "2024-01-05", price=12.0, reason="止损 -20.0%")
        trades, _ = vol_profile.pair_trades([buy, sell])
        self.assertEqual(trades[0]["notional"], 1000.0)
        self.assertEqual(trades[0]["reason"], "止损 -20.0%")
        self.assertAlmostEqual(trades[0]["ret"], 0.2)

        with_amount = _order("买入", "2024-01-03", price=10.0, quantity=100,
                             amount=777.0)
        trades, _ = vol_profile.pair_trades(
            [with_amount, _order("卖出", "2024-01-06", price=11.0)])
        self.assertEqual(trades[0]["notional"], 777.0)

    def test_zero_buy_price_keeps_trade_without_return(self):
        trades, _ = vol_profile.pair_trades([
            _order("买入", "2024-01-02", price=0.0),
            _order("卖出", "2024-01-05", price=11.0),
        ])
        self.assertEqual(len(trades), 1)
        self.assertIsNone(trades[0]["ret"])
        self.assertEqual(trades[0]["notional"], 0.0)


class VolProfileBucketizeTest(unittest.TestCase):
    """等笔数分桶：升序切 k 份，前 n%k 桶各多一笔，指标统一换算成百分数。"""

    def test_equal_count_split_sorted_by_vol(self):
        trades = [_trade(vol=0.01 * index, ret=0.01 * index)
                  for index in range(1, 8)]
        rows = vol_profile.bucketize(list(reversed(trades)), 3)   # 乱序输入
        self.assertEqual([row["index"] for row in rows], [1, 2, 3])
        self.assertEqual([row["n"] for row in rows], [3, 2, 2])
        self.assertAlmostEqual(rows[0]["vol_mean"], 2.0)     # 1%,2%,3%
        self.assertAlmostEqual(rows[1]["vol_mean"], 4.5)
        self.assertAlmostEqual(rows[2]["vol_mean"], 6.5)
        self.assertAlmostEqual(rows[0]["ret_mean"], 2.0)

    def test_single_trade_spreads_over_five_buckets(self):
        rows = vol_profile.bucketize([_trade(0.25, 0.05, notional=2500.0)], 5)
        self.assertEqual([row["n"] for row in rows], [1, 0, 0, 0, 0])
        self.assertAlmostEqual(rows[0]["vol_mean"], 25.0)
        self.assertAlmostEqual(rows[0]["notional_mean"], 2500.0)
        self.assertAlmostEqual(rows[0]["ret_mean"], 5.0)
        self.assertEqual(rows[0]["stop_share"], 0.0)
        self.assertIsNone(rows[4]["ret_median"])
        self.assertIsNone(rows[4]["notional_mean"])

    def test_identical_vols_split_by_count(self):
        trades = [_trade(0.2, 0.01) for _ in range(4)]
        rows = vol_profile.bucketize(trades, 2)
        self.assertEqual([row["n"] for row in rows], [2, 2])
        self.assertEqual([row["vol_mean"] for row in rows], [20.0, 20.0])
        rows = vol_profile.bucketize(trades, 3)
        self.assertEqual([row["n"] for row in rows], [2, 1, 1])

    def test_median_even_and_odd_counts(self):
        even = [_trade(0.1, 0.01), _trade(0.2, 0.03)]
        row = vol_profile.bucketize(even, 1)[0]
        self.assertAlmostEqual(row["ret_mean"], 2.0)
        self.assertAlmostEqual(row["ret_median"], 2.0)

        odd = [_trade(0.1, 0.10), _trade(0.2, 0.01), _trade(0.3, 0.02)]
        row = vol_profile.bucketize(odd, 1)[0]
        self.assertAlmostEqual(row["ret_median"], 2.0)
        self.assertAlmostEqual(row["ret_mean"], 4.33)

    def test_stop_share_counts_only_stop_loss_reason(self):
        trades = [
            _trade(0.1, 0.01, reason="止损 -8.0%"),
            _trade(0.2, 0.02, reason="止损"),
            _trade(0.3, 0.03, reason="止盈 +12%"),
            _trade(0.4, -0.01, reason=""),
        ]
        row = vol_profile.bucketize(trades, 1)[0]
        self.assertEqual(row["n"], 4)
        self.assertAlmostEqual(row["stop_share"], 50.0)

    def test_empty_trades_and_bad_bucket_count(self):
        rows = vol_profile.bucketize([], 3)
        self.assertEqual([row["n"] for row in rows], [0, 0, 0])
        self.assertIsNone(rows[0]["vol_mean"])
        self.assertIsNone(rows[0]["stop_share"])
        self.assertIsNone(rows[0]["ret_median"])
        for bad in (0, 11, -1, "x"):
            with self.assertRaises(ValueError, msg=bad):
                vol_profile.bucketize([], bad)

    def test_trades_without_vol_are_ignored(self):
        rows = vol_profile.bucketize(
            [_trade(0.1, 0.01), {"code": "x", "ret": 0.5, "notional": 1.0}], 1)
        self.assertEqual(rows[0]["n"], 1)
        self.assertEqual(vol_profile.bucketize([None, "junk"], 1)[0]["n"], 0)


class VolProfileLoadBandsTest(unittest.TestCase):
    """JSONL 解析：坏行跳过，不让一行脏数据带走整份报告。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="volprofile-bands-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _write(self, text, name="bands.jsonl", encoding="utf-8"):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding=encoding) as handle:
            handle.write(text)
        return path

    def test_reads_valid_lines_and_skips_blanks(self):
        text = (
            "\n"
            + json.dumps({"label": "a", "orders": [{"x": 1}]}) + "\n"
            + "\n   \n"
            + json.dumps({"label": "b", "orders": []}) + "\n"
        )
        bands = vol_profile.load_bands(self._write(text))
        self.assertEqual([band["label"] for band in bands], ["a", "b"])
        self.assertEqual(bands[0]["orders"], [{"x": 1}])

    def test_invalid_json_is_tolerated(self):
        text = ("{not json\n"
                + json.dumps({"label": "ok", "orders": []}) + "\n"
                + "[1, 2, 3]\n")
        bands = vol_profile.load_bands(self._write(text))
        self.assertEqual([band["label"] for band in bands], ["ok"])

    def test_missing_or_non_list_orders_is_skipped(self):
        lines = [
            {"label": "no-orders"},
            {"label": "orders-not-list", "orders": {"a": 1}},
            {"orders": []},                              # 缺 label → 补空串
        ]
        path = self._write("".join(json.dumps(line) + "\n" for line in lines))
        bands = vol_profile.load_bands(path)
        self.assertEqual(len(bands), 1)
        self.assertEqual(bands[0]["label"], "")

    def test_utf8_bom_is_accepted(self):
        path = self._write(
            "\ufeff" + json.dumps({"label": "bom", "orders": []}) + "\n")
        self.assertEqual([band["label"] for band in vol_profile.load_bands(path)],
                         ["bom"])

    def test_missing_file_raises_oserror(self):
        with self.assertRaises(FileNotFoundError):
            vol_profile.load_bands(os.path.join(self.tmp, "missing.jsonl"))


class VolProfileEntryVolTest(unittest.TestCase):
    """行情入口：只读买入日及之前，任何读取失败都降级成 None。"""

    def test_uses_bars_up_to_buy_date_only(self):
        dates = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]
        closes = [100.0, 110.0, 99.0, 900.0]        # 最后一根在买入日之后
        frame = _FakeFrame(dates, closes)
        with mock.patch.object(bar_store, "load_bars", return_value=frame) as loader:
            vol = vol_profile.entry_vol("600519", "2024-01-04", 2)

        expected = vol_profile.realized_vol([100.0, 110.0, 99.0], 2)
        self.assertAlmostEqual(vol, expected, places=12)
        with_future = vol_profile.realized_vol([100.0, 110.0, 99.0, 900.0], 3)
        self.assertNotAlmostEqual(vol, with_future, places=6)

        loader.assert_called_once()
        code, start, end = loader.call_args.args
        self.assertEqual(code, "600519")
        self.assertEqual(end, "2024-01-04")
        self.assertLess(start, end)

    def test_load_bars_error_returns_none(self):
        with mock.patch.object(bar_store, "load_bars",
                               side_effect=RuntimeError("mongo down")):
            self.assertIsNone(vol_profile.entry_vol("600519", "2024-01-04", 20))

    def test_missing_frame_returns_none(self):
        with mock.patch.object(bar_store, "load_bars", return_value=None):
            self.assertIsNone(vol_profile.entry_vol("600519", "2024-01-04", 20))

    def test_bad_date_returns_none_without_loading(self):
        with mock.patch.object(bar_store, "load_bars") as loader:
            self.assertIsNone(vol_profile.entry_vol("600519", "not-a-date", 20))
            self.assertIsNone(vol_profile.entry_vol("600519", "", 20))
        loader.assert_not_called()


class VolProfileCliTest(unittest.TestCase):
    """CLI：退出码、--json 形状、--label 过滤、表格的 ASCII 与行宽。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="volprofile-cli-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _write(self, payload, name="orders.jsonl"):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as handle:
            for item in payload:
                handle.write(json.dumps(item, ensure_ascii=False) + "\n")
        return path

    def _fixture(self):
        """两个 label、两笔已平仓成交：band-a +10%、band-b -10%。"""
        return [
            {"label": "band-a", "orders": [
                _order("买入", "2024-01-02", code="600519", price=10.0),
                _order("卖出", "2024-01-10", code="600519", price=11.0),
            ]},
            {"label": "band-b", "orders": [
                _order("买入", "2024-02-01", code="000001", price=5.0),
                _order("卖出", "2024-02-10", code="000001", price=4.5),
            ]},
        ]

    def _run(self, argv, vols=None):
        """跑 CLI，把 entry_vol 换成查表（不碰 Mongo）。"""
        table = dict(_FIXTURE_VOLS if vols is None else vols)
        with mock.patch.object(
                vol_profile, "entry_vol",
                side_effect=lambda code, day, lookback: table.get((code, day))):
            return _run_cli(argv)

    def test_missing_orders_is_rc2(self):
        code, out, err = _run_cli([])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("--orders", err)

    def test_unreadable_file_is_rc2(self):
        code, out, err = self._run(
            ["--orders", os.path.join(self.tmp, "nope.jsonl")])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("读不了", err)

    def test_no_matched_trades_is_rc2(self):
        path = self._write([{"label": "band",
                             "orders": [_order("买入", "2024-01-02")]}])
        code, out, err = self._run(["--orders", path])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("已平仓", err)

    def test_all_vols_missing_is_rc2(self):
        path = self._write(self._fixture())
        code, out, err = self._run(["--orders", path], vols={})
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("波动率", err)

    def test_bad_buckets_and_lookback_are_rc2(self):
        path = self._write(self._fixture())
        cases = (
            (["--buckets", "0"], "错误："),
            (["--buckets", "11"], "错误："),
            (["--buckets", "abc"], "invalid int value"),   # argparse 自己挡下
            (["--lookback", "1"], "错误："),
            (["--lookback", "0"], "错误："),
        )
        for extra, marker in cases:
            code, out, err = self._run(["--orders", path] + extra)
            self.assertEqual(code, 2, extra)
            self.assertEqual(out, "", extra)
            self.assertIn(marker, err, extra)

    def test_json_shape(self):
        path = self._write(self._fixture())
        code, out, err = self._run(["--orders", path, "--buckets", "2", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        payload = json.loads(out)

        self.assertEqual(payload["orders"], path)
        self.assertEqual(payload["lookback"], 20)
        self.assertEqual(payload["bucket_count"], 2)
        self.assertEqual(payload["labels"], ["band-a", "band-b"])
        self.assertEqual(set(payload["totals"]), {
            "n", "vol_mean", "notional_mean", "ret_mean", "ret_median",
            "stop_share", "trades", "unpaired", "skipped", "skipped_vol"})
        self.assertEqual(payload["totals"]["n"], 2)
        self.assertEqual(payload["totals"]["trades"], 2)
        self.assertEqual(payload["totals"]["unpaired"], 0)
        self.assertEqual(payload["totals"]["skipped"], 0)
        self.assertEqual(payload["totals"]["skipped_vol"], 0)

        self.assertEqual(len(payload["buckets"]), 2)
        for row in payload["buckets"]:
            self.assertEqual(set(row), {
                "index", "n", "vol_mean", "notional_mean", "ret_mean",
                "ret_median", "stop_share"})
        self.assertEqual([row["index"] for row in payload["buckets"]], [1, 2])
        self.assertAlmostEqual(payload["buckets"][0]["vol_mean"], 10.0)
        self.assertAlmostEqual(payload["buckets"][0]["notional_mean"], 1000.0)
        self.assertAlmostEqual(payload["buckets"][0]["ret_mean"], 10.0)
        self.assertAlmostEqual(payload["buckets"][1]["vol_mean"], 30.0)
        self.assertAlmostEqual(payload["buckets"][1]["ret_mean"], -10.0)

    def test_json_counts_skipped_vol(self):
        payload = [
            {"label": "band", "orders": [
                _order("买入", "2024-01-02", code="600519"),
                _order("卖出", "2024-01-10", code="600519", price=11.0),
                _order("买入", "2024-01-03", code="000001"),
                _order("卖出", "2024-01-11", code="000001", price=5.0),
            ]},
        ]
        path = self._write(payload)
        code, out, _ = self._run(["--orders", path, "--json"],
                                 vols={("600519", "2024-01-02"): 0.2})
        self.assertEqual(code, 0)
        body = json.loads(out)
        self.assertEqual(body["totals"]["trades"], 2)
        self.assertEqual(body["totals"]["skipped_vol"], 1)
        self.assertEqual(body["totals"]["n"], 1)

    def test_label_filter(self):
        path = self._write(self._fixture())
        code, out, err = self._run(
            ["--orders", path, "--label", "band-b", "--buckets", "1", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        payload = json.loads(out)
        self.assertEqual(payload["labels"], ["band-b"])
        self.assertEqual(payload["totals"]["n"], 1)
        self.assertAlmostEqual(payload["buckets"][0]["vol_mean"], 30.0)
        self.assertAlmostEqual(payload["buckets"][0]["ret_mean"], -10.0)

        code, out, _ = self._run(["--orders", path, "--label", "band-a"])
        self.assertEqual(code, 0)
        self.assertIn("label~band-a", out)
        self.assertIn("labels=1", out)

    def test_label_without_match_is_rc2(self):
        path = self._write(self._fixture())
        code, out, err = self._run(["--orders", path, "--label", "nope"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("没有匹配", err)

    def test_table_report_is_ascii_and_narrow(self):
        path = self._write(self._fixture())
        code, out, err = self._run(["--orders", path, "--buckets", "2"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        lines = out.splitlines()

        self.assertIn("vol_profile orders=", lines[0])
        self.assertIn("lookback=20", lines[0])
        self.assertIn("buckets=2", lines[0])
        self.assertIn("lines=2", lines[0])
        self.assertIn("trades=2", lines[0])
        self.assertIn("matched=2", lines[1])
        self.assertIn("skipped_vol=0", lines[1])
        self.assertIn("vol%", lines[2])
        self.assertIn("ret_med%", lines[2])
        self.assertTrue(any(line.startswith("TOTAL") for line in lines))
        self.assertIn("low(b1) vs high(b2)", lines[-1])
        self.assertIn("notional 0.50x", lines[-1])

        bucket_one = lines[4]                    # 0/1 是输入行，2 是表头，3 是分隔线
        self.assertTrue(bucket_one.startswith("1 "), bucket_one)
        self.assertIn("10.00", bucket_one)
        self.assertIn("1000.00", bucket_one)
        self.assertIn("+10.00", bucket_one)

        for line in lines:
            self.assertLessEqual(len(line), 100, line)
            self.assertTrue(line.isascii(), line)

    def test_entry_vol_is_cached_per_code_and_date(self):
        path = self._write([{"label": "band", "orders": [
            _order("买入", "2024-01-02", code="600519", price=10.0),
            _order("买入", "2024-01-02", code="600519", price=10.0),
            _order("卖出", "2024-01-05", code="600519", price=11.0),
            _order("卖出", "2024-01-06", code="600519", price=9.0),
            _order("买入", "2024-01-03", code="000001", price=5.0),
            _order("卖出", "2024-01-04", code="000001", price=5.5),
        ]}])
        entry = mock.Mock(return_value=0.2)
        with mock.patch.object(vol_profile, "entry_vol", entry):
            code, out, err = _run_cli(
                ["--orders", path, "--buckets", "1", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(entry.call_count, 2)        # 3 笔成交只有 2 个 (code, date)
        self.assertEqual(json.loads(out)["totals"]["n"], 3)


if __name__ == "__main__":
    unittest.main()
