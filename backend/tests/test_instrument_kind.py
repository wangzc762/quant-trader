"""`backend.engine.instrument_kind` 的单元测试：代码归一化与基金/ETF 判定。"""
from __future__ import annotations

import unittest

from backend.engine import instrument_kind as ik


class InstrumentKindNormalizeTest(unittest.TestCase):
    def test_plain_six_digits(self):
        self.assertEqual(ik.normalize_code("600519"), "600519")

    def test_prefixed_and_suffixed(self):
        self.assertEqual(ik.normalize_code("sh600519"), "600519")
        self.assertEqual(ik.normalize_code("SZ000001"), "000001")
        self.assertEqual(ik.normalize_code("600519.SH"), "600519")
        self.assertEqual(ik.normalize_code("159915.sz"), "159915")

    def test_whitespace_is_stripped(self):
        self.assertEqual(ik.normalize_code("  159915 "), "159915")

    def test_non_codes(self):
        self.assertIsNone(ik.normalize_code(None))
        self.assertIsNone(ik.normalize_code(""))
        self.assertIsNone(ik.normalize_code("abc"))
        self.assertIsNone(ik.normalize_code("60051"))


class IsEtfCodeTest(unittest.TestCase):
    def test_sh_etf_prefixes(self):
        for code in ("510300", "512890", "515180", "560000", "562500", "588000", "501018"):
            self.assertTrue(ik.is_etf_code(code), code)

    def test_sz_etf_prefixes(self):
        for code in ("159915", "161725", "184801"):
            self.assertTrue(ik.is_etf_code(code), code)

    def test_stocks_are_not_etf(self):
        for code in ("600519", "000001", "300750", "688981", "002594"):
            self.assertFalse(ik.is_etf_code(code), code)

    def test_accepts_decorated_codes(self):
        self.assertTrue(ik.is_etf_code("sh510300"))
        self.assertFalse(ik.is_etf_code("600519.SH"))

    def test_missing_values(self):
        self.assertFalse(ik.is_etf_code(None))
        self.assertFalse(ik.is_etf_code(""))

    def test_non_standard_suffix_falls_back_to_digits(self):
        # 历史库里偶见「510300.XSHG」这类写法，取前 6 位数字仍应判定为 ETF
        self.assertTrue(ik.is_etf_code("510300.XSHG"))


class IsFundCodeTest(unittest.TestCase):
    def test_five_prefix_is_fund(self):
        for code in ("501018", "510300", "588000"):
            self.assertTrue(ik.is_fund_code(code), code)

    def test_sz_fund_prefixes(self):
        for code in ("159915", "161725"):
            self.assertTrue(ik.is_fund_code(code), code)

    def test_stock_is_not_fund(self):
        self.assertFalse(ik.is_fund_code("600519"))
        self.assertFalse(ik.is_fund_code(None))


class KindTest(unittest.TestCase):
    def test_kind(self):
        self.assertEqual(ik.kind("510300"), "etf")
        self.assertEqual(ik.kind("600519"), "stock")
        self.assertEqual(ik.kind("IDX000300"), "unknown")


class ConsistencyWithExistingSites(unittest.TestCase):
    """四处历史实现的行为必须与公共模块一致（行为不变的重构）。"""

    def test_metrics_ingest_matches(self):
        from backend.engine.metrics_ingest import is_etf_code as legacy
        for code in ("510300", "159915", "600519", "000001", "588000", "501018"):
            self.assertEqual(legacy(code), ik.is_etf_code(code), code)

    def test_ta_bridge_fund_scope_matches(self):
        from backend.engine.ta_data_bridge import is_etf as legacy
        for code in ("510300", "159915", "600519", "000001", "501018"):
            self.assertEqual(legacy(code), ik.is_fund_code(code), code)


if __name__ == "__main__":
    unittest.main()
