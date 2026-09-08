"""real_account 输入校验与规范化（纯逻辑，无数据库）。"""
import math
import unittest

from backend.engine import real_account as ra


class NormalizeCodeTest(unittest.TestCase):

    def test_zfill_and_suffix(self):
        self.assertEqual(ra.normalize_code("600519"), "600519")
        self.assertEqual(ra.normalize_code("7000"), "007000")
        # 后缀保留，纯数字部分沿用旧口径补零到 6 位
        self.assertEqual(ra.normalize_code("00700.HK"), "000700.HK")
        self.assertEqual(ra.normalize_code("sh600519"), "SH600519")

    def test_non_digit_unchanged(self):
        self.assertEqual(ra.normalize_code("AABB"), "AABB")


class ValidatePriceTest(unittest.TestCase):

    def test_finite_positive_ok(self):
        self.assertEqual(ra.validate_price(10.5), 10.5)
        self.assertEqual(ra.validate_price("12.3"), 12.3)

    def test_rejects_zero_negative(self):
        for bad in (0, -1, -0.01):
            with self.assertRaises(ra.TradeError):
                ra.validate_price(bad)

    def test_rejects_nan_inf(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ra.TradeError):
                ra.validate_price(bad)

    def test_rejects_non_numeric(self):
        with self.assertRaises(ra.TradeError):
            ra.validate_price("abc")
        with self.assertRaises(ra.TradeError):
            ra.validate_price(None)


class ValidateQuantityTest(unittest.TestCase):

    def test_positive_int_ok(self):
        self.assertEqual(ra.validate_quantity(100), 100)

    def test_rejects_zero_negative(self):
        for bad in (0, -100):
            with self.assertRaises(ra.TradeError):
                ra.validate_quantity(bad)

    def test_rejects_float_bool(self):
        for bad in (100.0, 1.5, True):
            with self.assertRaises(ra.TradeError):
                ra.validate_quantity(bad)


class ValidatePurchaseDateTest(unittest.TestCase):

    def test_none_ok(self):
        self.assertIsNone(ra.validate_purchase_date(None))

    def test_valid_format(self):
        self.assertEqual(ra.validate_purchase_date("2026-01-05"), "2026-01-05")

    def test_rejects_bad_format(self):
        for bad in ("2026/01/05", "2026-1-5", "20260105", "昨天"):
            with self.assertRaises(ra.TradeError):
                ra.validate_purchase_date(bad)

    def test_rejects_future_date(self):
        from datetime import date, timedelta
        future = (date.today() + timedelta(days=1)).isoformat()
        with self.assertRaises(ra.TradeError):
            ra.validate_purchase_date(future)


class IdempotencyKeyTest(unittest.TestCase):

    def test_none_and_blank_are_none(self):
        self.assertIsNone(ra._normalize_key(None))
        self.assertIsNone(ra._normalize_key("   "))

    def test_too_long_rejected(self):
        with self.assertRaises(ra.TradeError):
            ra._normalize_key("x" * (ra._IDEMPOTENCY_MAX_LEN + 1))

    def test_payload_hash_deterministic_and_sensitive(self):
        a = ra._payload_hash(kind="buy", stock_code="600519", quantity=100,
                             price=10.0, purchase_date="2026-01-05", module=ra.MANUAL_MODULE)
        b = ra._payload_hash(kind="buy", stock_code="600519", quantity=100,
                             price=10.0, purchase_date="2026-01-05", module=ra.MANUAL_MODULE)
        c = ra._payload_hash(kind="buy", stock_code="600519", quantity=200,
                             price=10.0, purchase_date="2026-01-05", module=ra.MANUAL_MODULE)
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)


if __name__ == "__main__":
    unittest.main(verbosity=2)