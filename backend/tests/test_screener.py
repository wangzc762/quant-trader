"""选股器：横截面相对强度 + QDII 名称过滤。"""
import re
import unittest

import pandas as pd

from backend.engine import screener


class RelStrengthTest(unittest.TestCase):
    """相对强度 = 20 日收益在候选池里的分位。"""

    def _stub(self, rets):
        def fake_load(code):
            if code not in rets:
                return None
            closes = [1.0]
            for _ in range(21):
                closes.append(closes[-1] * (1 + rets[code]))
            closes.pop(0)
            return pd.DataFrame(
                {"date": [f"2026-08-{i:02d}" for i in range(1, 22)],
                 "close": closes})
        return fake_load

    def test_percentile_ranks(self):
        from backend.engine import bar_store
        real = bar_store.load_bars
        bar_store.load_bars = self._stub(
            {"A": 0.01, "B": 0.02, "C": 0.03, "D": 0.04, "E": 0.05})
        try:
            out = screener._rel_strength_scores(["A", "B", "C", "D", "E"])
        finally:
            bar_store.load_bars = real
        self.assertEqual(out["A"], 0.2)
        self.assertEqual(out["E"], 1.0)
        self.assertLess(out["B"], out["D"])

    def test_too_few_codes_no_score(self):
        from backend.engine import bar_store
        real = bar_store.load_bars
        bar_store.load_bars = self._stub({"A": 0.01, "B": 0.02})
        try:
            self.assertEqual(screener._rel_strength_scores(["A", "B"]), {})
        finally:
            bar_store.load_bars = real


class QdiiNameTest(unittest.TestCase):

    def test_cross_border_names_match(self):
        pat = re.compile(screener._QDII_NAME_PAT)
        for name in ("纳指ETF", "纳斯达克100ETF", "恒生ETF", "香港证券ETF",
                     "日经225ETF", "标普500ETF", "美国50ETF", "中概互联ETF",
                     "亚太低碳ETF", "沙特ETF"):
            self.assertTrue(pat.search(name), name)

    def test_domestic_names_do_not_match(self):
        pat = re.compile(screener._QDII_NAME_PAT)
        for name in ("A500ETF", "红利ETF", "芯片ETF", "证券ETF", "电力ETF",
                     "创业板ETF", "军工ETF", "白酒ETF"):
            self.assertFalse(pat.search(name), name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
