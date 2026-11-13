"""warm_wide_universe.select_universe 的过滤规则测试（不碰网络、不碰库）。"""

import unittest

import pandas as pd

from backend.scripts.warm_wide_universe import select_from_meta, select_universe


def _df(rows):
    return pd.DataFrame(
        [{"code": c, "name": n, "amount": a} for c, n, a in rows]
    )


class SelectUniverseTest(unittest.TestCase):
    def test_keeps_only_six_digit_codes(self):
        df = _df([
            ("600000", "浦发银行", 5e8),
            ("SH600001", "带前缀", 9e8),
            ("12345", "太短", 9e8),
            ("", "空", 9e8),
        ])
        self.assertEqual(select_universe(df, top=10, min_amount=1e8), ["600000"])

    def test_drops_st_and_delisting(self):
        df = _df([
            ("600000", "浦发银行", 5e8),
            ("600001", "*ST 某某", 9e8),
            ("600002", "某某退", 9e8),
        ])
        self.assertEqual(select_universe(df, top=10, min_amount=1e8), ["600000"])

    def test_drops_etf_b_share_and_bse(self):
        df = _df([
            ("600000", "浦发银行", 5e8),
            ("510300", "沪深300ETF", 9e8),
            ("900901", "B 股", 9e8),
            ("830799", "北交所", 9e8),
        ])
        self.assertEqual(select_universe(df, top=10, min_amount=1e8), ["600000"])

    def test_min_amount_gate_and_top_n_order(self):
        df = _df([
            ("600000", "a", 5e8),
            ("600001", "b", 3e8),
            ("600002", "c", 9e7),      # 低于门槛
        ])
        self.assertEqual(select_universe(df, top=10, min_amount=1e8), ["600000", "600001"])
        self.assertEqual(select_universe(df, top=1, min_amount=1e8), ["600000"])

    def test_missing_columns_or_empty_returns_empty(self):
        self.assertEqual(select_universe(None, top=5, min_amount=1e8), [])
        self.assertEqual(select_universe(pd.DataFrame(), top=5, min_amount=1e8), [])
        self.assertEqual(
            select_universe(pd.DataFrame([{"code": "600000"}]), top=5, min_amount=1e8),
            [],
        )

    def test_dedupes_and_handles_nan_amount(self):
        df = _df([
            ("600000", "a", 5e8),
            ("600000", "a", 4e8),
            ("600001", "b", float("nan")),
        ])
        self.assertEqual(select_universe(df, top=10, min_amount=1e8), ["600000"])


class SelectFromMetaTest(unittest.TestCase):
    def test_keeps_stock_prefixes_and_orders_by_list_date(self):
        docs = [
            {"code": "600000", "list_date": "1999-11-10"},
            {"code": "300750", "list_date": "2018-06-11"},
            {"code": "510300", "list_date": "2012-05-28"},
            {"code": "688981", "list_date": "2020-07-16"},
        ]
        self.assertEqual(
            select_from_meta(docs, top=10),
            ["600000", "300750", "688981"],
        )

    def test_top_limit_and_missing_list_date_last(self):
        docs = [
            {"code": "600002", "list_date": ""},
            {"code": "600001", "list_date": "2001-01-01"},
        ]
        self.assertEqual(select_from_meta(docs, top=1), ["600001"])
        self.assertEqual(select_from_meta(docs, top=10), ["600001", "600002"])

    def test_listed_before_filter_and_dedupe(self):
        docs = [
            {"code": "600001", "list_date": "2001-01-01"},
            {"code": "600003", "list_date": "2022-01-01"},
            {"code": "600001", "list_date": "2001-01-01"},
        ]
        self.assertEqual(select_from_meta(docs, top=10, listed_before="2020-01-01"), ["600001"])

    def test_empty_input(self):
        self.assertEqual(select_from_meta(None, top=5), [])
        self.assertEqual(select_from_meta([], top=5), [])


if __name__ == "__main__":
    unittest.main()
