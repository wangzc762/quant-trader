"""ETF 三分类：宽基 / 策略型（红利低波等）/ 行业主题。

背景（2026-10-26）：原 `_BROAD_ETF` 白名单混进了 512010 医药、512880 证券、
510810 上海国企，而真正的红利 ETF（510880）又被标成宽基 —— 防御档「只放行
宽基」于是放行了行业 ETF、拦住了红利 ETF。这里锁住拆分后的口径：
- etf_broad    纯宽基指数，防御档放行
- etf_strategy 红利/低波/股息/价值/现金流，防御档放行
- etf_sector   行业/主题/债券/商品/跨境，防御档不放行（未知 ETF 也按此处理）
"""
import unittest

from backend.config import get_instrument_meta, stamp_duty_rate_for
from backend.engine import screener
from backend.engine import signal_review


class ClassifyEtfTest(unittest.TestCase):
    def test_broad_codes(self):
        for code in ("510300", "510050", "510500", "159919", "588000",
                     "512500", "159361", "510180", "159915"):
            self.assertEqual(screener._code_to_type(code), "etf_broad", code)

    def test_strategy_codes(self):
        for code in ("510880", "512890", "563020", "515450", "515100",
                     "515300", "515080", "515180", "561580", "159307",
                     "159207", "159201", "159221", "159263"):
            self.assertEqual(screener._code_to_type(code), "etf_strategy", code)

    def test_sector_codes(self):
        # 512010/512880/510810 曾错误地留在宽基白名单里
        for code in ("512010", "512880", "510810", "512700", "512800",
                     "511090", "159981", "518880", "159930"):
            self.assertEqual(screener._code_to_type(code), "etf_sector", code)

    def test_name_takes_priority(self):
        # 不在白名单里的新 ETF：按名称归类
        self.assertEqual(
            screener._code_to_type("560999", "红利低波ETF测试"), "etf_strategy")
        self.assertEqual(
            screener._code_to_type("560998", "沪深300ETF测试"), "etf_broad")
        self.assertEqual(
            screener._code_to_type("560997", "创新药ETF测试"), "etf_sector")

    def test_strategy_keyword_beats_broad_keyword(self):
        # 「300红利低波」同时含「300」与「红利」——必须先判策略型
        self.assertEqual(
            screener._code_to_type("515300", "300红利低波ETF嘉实"), "etf_strategy")

    def test_bond_and_commodity_names_stay_sector(self):
        # 名字里带「价值」的债基也不能当策略型放行（债/商品关键字先判）
        self.assertEqual(
            screener._code_to_type("511999", "科创债价值ETF测试"), "etf_sector")
        self.assertEqual(
            screener._code_to_type("511998", "30年国债ETF测试"), "etf_sector")
        self.assertEqual(
            screener._code_to_type("518999", "黄金ETF测试"), "etf_sector")

    def test_unknown_etf_defaults_to_sector(self):
        self.assertEqual(screener._code_to_type("517777"), "etf_sector")

    def test_non_etf_unchanged(self):
        self.assertEqual(screener._code_to_type("600519"), "stock")
        self.assertEqual(screener._code_to_type("110059"), "bond_convert")
        self.assertEqual(screener._code_to_type("abc"), "stock")


class TypeEnabledTest(unittest.TestCase):
    def test_strategy_follows_any_etf_toggle(self):
        self.assertTrue(screener._type_enabled("etf_strategy", {"etf_broad"}))
        self.assertTrue(screener._type_enabled("etf_strategy", {"etf_sector"}))
        self.assertTrue(
            screener._type_enabled("etf_strategy", {"etf_broad", "etf_sector"}))

    def test_strategy_off_when_no_etf_toggle(self):
        self.assertFalse(screener._type_enabled("etf_strategy", {"stock"}))

    def test_plain_types_unchanged(self):
        self.assertTrue(screener._type_enabled("etf_broad", {"etf_broad"}))
        self.assertFalse(screener._type_enabled("etf_sector", {"etf_broad"}))
        self.assertFalse(screener._type_enabled("stock", {"etf_broad"}))


class ScriptedPathsTest(unittest.TestCase):
    def test_instrument_meta_has_strategy(self):
        meta = get_instrument_meta("etf_strategy")
        self.assertEqual(meta["label"], "策略ETF")
        self.assertEqual(meta["lot"], 100)
        self.assertFalse(meta["stamp_duty"])

    def test_stamp_duty_zero_for_strategy(self):
        self.assertEqual(stamp_duty_rate_for("510880"), 0.0)

    def test_review_label_for_strategy(self):
        self.assertEqual(signal_review._type_label("etf_strategy"), "策略ETF")

    def test_defense_types_constant(self):
        self.assertIn("etf_strategy", screener._DEFENSE_ETF_TYPES)
        self.assertNotIn("etf_sector", screener._DEFENSE_ETF_TYPES)


if __name__ == "__main__":
    unittest.main()
