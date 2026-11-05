# -*- coding: utf-8 -*-
"""`market_of`：代码前缀 → 市场归属（stock_meta.market 的唯一口径）。

事故背景：2026-11 的 ETF 元数据同步把 84 只个股（600519 贵州茅台、000001 平安
银行…）的 `market` 写成了 `etf`；任何按该字段聚合的分析都会把个股算成 ETF。
本测试钉住「代码前缀决定市场」这条不变量，防止再被元数据污染。
"""
import unittest

from backend.engine import instrument_kind as ik


class MarketOfEtfTestCase(unittest.TestCase):
    def test_etf_prefixes_are_etf(self):
        for code in ("510300", "510050", "512890", "588000", "159915",
                     "159919", "161725", "180101"):
            with self.subTest(code=code):
                self.assertEqual(ik.market_of(code), "etf")

    def test_prefixed_etf_codes(self):
        self.assertEqual(ik.market_of("sh510300"), "etf")
        self.assertEqual(ik.market_of("159915.SZ"), "etf")


class MarketOfStockTestCase(unittest.TestCase):
    def test_shanghai(self):
        for code in ("600519", "601318", "603259", "605499"):
            with self.subTest(code=code):
                self.assertEqual(ik.market_of(code), "sh")

    def test_shenzhen(self):
        for code in ("000001", "000858", "002594", "300750", "200011"):
            with self.subTest(code=code):
                self.assertEqual(ik.market_of(code), "sz")

    def test_star(self):
        for code in ("688506", "688223", "689009"):
            with self.subTest(code=code):
                self.assertEqual(ik.market_of(code), "star")

    def test_beijing(self):
        for code in ("830799", "430047", "920118", "871981"):
            with self.subTest(code=code):
                self.assertEqual(ik.market_of(code), "bj")

    def test_coarse_prefix_known_limitation(self):
        # 501/160 这类 LOF 也会被前缀口径判成 etf —— 与 is_etf_code 一致，
        # 宁可粗也不错配（运行时路由本来也按同一套前缀走）。
        self.assertEqual(ik.market_of("501090"), "etf")
        self.assertEqual(ik.market_of("160632"), "etf")


class MarketOfEdgeCase(unittest.TestCase):
    def test_invalid(self):
        for value in (None, "", "  ", "abc", "12345", 123):
            with self.subTest(value=value):
                self.assertEqual(ik.market_of(value), "unknown")

    def test_int_input(self):
        self.assertEqual(ik.market_of(600519), "sh")

    def test_consistency_with_is_etf(self):
        """market_of 说 etf ⇔ is_etf_code 为真（两者不能分叉）。"""
        for code in ("510300", "159915", "600519", "000001", "688506",
                     "830799", "501090"):
            with self.subTest(code=code):
                self.assertEqual(ik.market_of(code) == "etf",
                                 ik.is_etf_code(code))


if __name__ == "__main__":
    unittest.main()
