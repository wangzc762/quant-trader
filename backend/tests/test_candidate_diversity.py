"""选股候选的同题材限流。

10-27 的 15 只候选里有 3 只银行、3 只红利低波、3 只国债 —— 名额被同一件事占满，
深度分析重复推演，真正的不同机会进不来。这里验证题材归并与名额替换。
"""
import unittest

import pandas as pd

from backend.engine import screener


def _frame(rows):
    return pd.DataFrame(rows, columns=["code", "name", "score"]).set_index(
        pd.Index([f"r{i}" for i in range(len(rows))], name="idx"))


class ThemeKeyTest(unittest.TestCase):
    def test_same_theme_with_digits(self):
        self.assertEqual(screener._etf_theme("红利低波50ETF南方"), "红利低波")
        self.assertEqual(screener._etf_theme("红利低波ETF易方达"), "红利低波")

    def test_plain_keywords(self):
        self.assertEqual(screener._etf_theme("红利ETF华泰柏瑞"), "红利")
        self.assertEqual(screener._etf_theme("银行ETF华宝"), "银行")
        self.assertEqual(screener._etf_theme("高股息"), "高股息")

    def test_cash_like_merged(self):
        # 国债/公司债/货币/保证金本质相同：防御档一只都买不了，不该各占一个名额
        for name in ("30年国债ETF鹏扬", "国债ETF华夏", "公司债ETF易方达",
                     "保证金", "华宝添益", "短融ETF", "银华日利"):
            self.assertEqual(screener._etf_theme(name), "债券货币", name)

    def test_unknown_falls_back_to_prefix(self):
        self.assertEqual(screener._etf_theme("某某主题ETF"), "某某主题")
        self.assertEqual(screener._etf_theme(""), "")


class ThemeLimitTest(unittest.TestCase):
    def test_caps_same_theme(self):
        df = _frame([
            ("512800", "银行ETF华宝", 0.90),
            ("516310", "银行ETF易方达", 0.89),
            ("512700", "银行ETF南方", 0.88),
            ("512890", "红利低波ETF华泰柏瑞", 0.87),
            ("563020", "红利低波ETF易方达", 0.86),
            ("511090", "30年国债ETF鹏扬", 0.85),
        ])
        out = screener._diversify_by_theme(df, top_n=4, max_per_theme=2)
        self.assertEqual(list(out["code"]),
                         ["512800", "516310", "512890", "563020"])

    def test_fills_with_other_themes(self):
        df = _frame([
            ("512800", "银行ETF华宝", 0.90),
            ("516310", "银行ETF易方达", 0.89),
            ("512700", "银行ETF南方", 0.88),
            ("510880", "红利ETF华泰柏瑞", 0.87),
            ("511090", "30年国债ETF鹏扬", 0.86),
            ("159928", "消费ETF", 0.85),
        ])
        out = screener._diversify_by_theme(df, top_n=4, max_per_theme=2)
        self.assertEqual(list(out["code"]),
                         ["512800", "516310", "510880", "511090"])

    def test_backfills_when_not_enough_themes(self):
        df = _frame([
            ("512800", "银行ETF华宝", 0.90),
            ("516310", "银行ETF易方达", 0.89),
            ("512700", "银行ETF南方", 0.88),
        ])
        out = screener._diversify_by_theme(df, top_n=3, max_per_theme=2)
        self.assertEqual(list(out["code"]), ["512800", "516310", "512700"])

    def test_disabled_cap_keeps_original(self):
        df = _frame([
            ("512800", "银行ETF华宝", 0.90),
            ("516310", "银行ETF易方达", 0.89),
        ])
        out = screener._diversify_by_theme(df, top_n=2, max_per_theme=0)
        self.assertEqual(list(out["code"]), ["512800", "516310"])


class RegimeBlockTest(unittest.TestCase):
    def test_defense_blocks_sector_and_stock(self):
        self.assertTrue(screener._blocked_by_regime("etf_sector", True))
        self.assertTrue(screener._blocked_by_regime("stock", True))

    def test_defense_passes_broad_and_strategy(self):
        self.assertFalse(screener._blocked_by_regime("etf_broad", True))
        self.assertFalse(screener._blocked_by_regime("etf_strategy", True))

    def test_other_regime_blocks_nothing(self):
        self.assertFalse(screener._blocked_by_regime("etf_sector", False))
        self.assertFalse(screener._blocked_by_regime("stock", False))


class AmountBreakdownTest(unittest.TestCase):
    def test_three_layers(self):
        rows = [
            {"recommend_amount": 100.0, "buyable": True, "regime_blocked": False},
            {"recommend_amount": 200.0, "buyable": True, "regime_blocked": True},
            {"recommend_amount": 300.0, "buyable": False, "regime_blocked": False},
            {"recommend_amount": None, "buyable": True, "regime_blocked": False},
        ]
        total, buyable, in_regime = screener._amount_breakdown(rows)
        self.assertEqual(total, 600.0)
        self.assertEqual(buyable, 300.0)
        self.assertEqual(in_regime, 100.0)

    def test_empty(self):
        self.assertEqual(screener._amount_breakdown([]), (0.0, 0.0, 0.0))
        self.assertEqual(screener._amount_breakdown(None), (0.0, 0.0, 0.0))


if __name__ == "__main__":
    unittest.main()
