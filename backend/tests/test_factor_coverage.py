"""评分要带上「依据了几个因子」。

`compose_score` 只对**实际出现**的因子做加权平均：某个因子的数据没取到，它就从
分母里消失了 —— 于是「只有 4 个因子可用」算出来的 0.7 分，和「10 个因子全在」
算出来的 0.7 分，在排名和买入线面前长得一模一样。这是「证据变少反而变成优势」。
"""
import unittest
from unittest import mock

import pandas as pd

from backend.engine import qbot_strategies as qs

_CORE_FUNCS = {
    "布林线均值回归": "_bollinger_signal",
    "均线/EMA": "_ma_ema_signal",
    "KDJ+MACD": "_kdj_macd_signal",
    "RSI/StochRSI": "_rsi_stochrsi_signal",
    "ARBR情绪": "_arbr_signal",
    "Aroon趋势": "_aroon_signal",
    "RSRS择时": "_rsrs_signal",
}


def _bars(n=60):
    idx = pd.date_range("2026-06-01", periods=n, freq="D")
    close = pd.Series([10 + i * 0.05 for i in range(n)], index=idx)
    return pd.DataFrame({
        "date": [d.strftime("%Y-%m-%d") for d in idx],
        "open": close - 0.02, "high": close + 0.1, "low": close - 0.1,
        "close": close, "volume": 1e6, "amount": 1e7,
    })


def _real_signal(name, vote=0.5):
    return {"name": name, "vote": vote, "value": 1.0, "desc": "x"}


class FactorCoverageTest(unittest.TestCase):
    def setUp(self):
        # 这组用例共用同一个缓存键（510050 / etf_broad / 空日期）但 mock 的数据不同，
        # 不清缓存的话上一个用例的满覆盖结果会喂给下一个。
        qs.clear_eval_cache()

    def _eval(self, drop=()):
        for name, attr in _CORE_FUNCS.items():
            def fn(df, *a, _n=name, **kw):
                return None if _n in drop else _real_signal(_n)
            p = mock.patch.object(qs, attr, fn)
            p.start()
            self.addCleanup(p.stop)
        with mock.patch.object(qs, "_fetch_daily_bars", return_value=_bars()), \
             mock.patch.object(qs, "_get_custom_weights", return_value=None):
            return qs.evaluate_symbol("510050", "etf_broad")

    def test_full_coverage(self):
        r = self._eval()
        self.assertEqual(r["coverage"], 1.0)
        self.assertEqual(r["missing_factors"], [])
        self.assertNotIn("代表性不足", r["summary"])

    def test_missing_core_is_reported(self):
        r = self._eval(drop=("ARBR情绪", "Aroon趋势"))
        self.assertAlmostEqual(r["coverage"], 5 / 7, places=3)
        self.assertCountEqual(r["missing_factors"], ["ARBR情绪", "Aroon趋势"])
        self.assertIn("核心因子缺失 2/7", r["summary"])

    def test_optional_missing_does_not_lower_coverage(self):
        r = self._eval()
        self.assertEqual(r["coverage"], 1.0)
        # 资金流/份额都是可选的独立数据源（本地取不到就缺席）
        # 筹码分布 2026-11 起已退出评分口径，不再出现在 optional_missing 里
        self.assertIn("ETF份额变化", r["optional_missing"] or [])
        self.assertNotIn("筹码分布", r["optional_missing"] or [])

    def test_no_bars_still_marks_neutral_without_coverage_claim(self):
        with mock.patch.object(qs, "_fetch_daily_bars", return_value=None):
            r = qs.evaluate_symbol("510050", "etf_broad")
        self.assertEqual(r["score"], 0.5)
        self.assertIn("不足", r["summary"])


class ScreeningCoverageColumnTest(unittest.TestCase):
    """覆盖率必须落到选股结果里，否则事后无法判断「这个分数依据几个因子」。"""

    def test_coverage_recorded_on_candidate(self):
        from backend.engine import screener

        df = pd.DataFrame([{"code": "510050", "name": "50ETF",
                            "_itype": "etf_broad", "score": 0.5}])
        fake = {"score": 0.7, "summary": "x", "signals": [], "coverage": 0.857,
                "missing_factors": ["Aroon趋势"], "optional_missing": [],
                "model_extensions": []}
        # 复核池现在会先预热新闻/K线；单测里必须挡住，否则会真联网（慢且看行情源脸色）。
        with mock.patch.object(qs, "evaluate_symbol", return_value=fake), \
                mock.patch("backend.engine.news_sentiment.prewarm", return_value={}), \
                mock.patch("backend.engine.qbot_strategies.prefetch_bars", return_value=None):
            out = screener._apply_qbot_strategy_scores(df, 5)
        row = out.iloc[0]
        self.assertAlmostEqual(float(row["qbot_factor_coverage"]), 0.857, places=3)
        self.assertEqual(float(row["qbot_strategy_score"]), 0.7)

    def test_coverage_appears_in_screening_doc(self):
        from backend.engine import screener

        df = pd.DataFrame([{
            "code": "510050", "name": "50ETF", "_itype": "etf_broad",
            "price": 3.0, "pct_chg": 0.5, "amount": 1e9, "score": 0.6,
            "qbot_strategy_score": 0.62, "qbot_factor_coverage": 0.714,
        }])
        doc = screener._build_screening_doc(df, ["510050"], "sim")
        cand = doc["candidates"][0]
        self.assertAlmostEqual(float(cand["qbot_factor_coverage"]), 0.714, places=3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
