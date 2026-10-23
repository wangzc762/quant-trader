"""「没取到新闻」不能当成「新闻面没问题」。

2026-10-23 审计背景：`news_sentiment.score_news_sentiment` 在一条新闻都抓不到时
返回 score=0.5（看起来像「中性」），这个 0.5 一路流进分析层：
- `enforce_ceiling` 的新闻确认门槛 BUY_NEWS_MIN=0.45 → 0.5 通过；
- 升级理由还写「新闻面无重大利空」；
- 选股库里存的 `news_sentiment_score` 也是 0.5，事后无法区分「中性」和「没数据」。

于是「今天没有新闻」被系统读成了「今天没有坏新闻，可以买」。这里钉住三层修复：
数据源返回 None、选股层保留 NaN、升级闸门把 None/NaN 都当未知。
"""
import unittest
from unittest.mock import patch

import pandas as pd


class NewsSourceNoneTest(unittest.TestCase):
    def test_no_headlines_returns_none_not_neutral(self):
        from backend.engine import news_sentiment as ns

        with patch.object(ns, "_fetch_news_headlines", return_value=[]):
            out = ns.score_news_sentiment("510880", "etf_broad")
        self.assertIsNone(out["score"], "没有新闻时必须返回 None，不能返回 0.5")
        self.assertEqual(out["headlines"], [])
        self.assertIn("未获取", out["summary"])

    def test_headlines_still_produce_a_score(self):
        from backend.engine import news_sentiment as ns

        heads = [{"title": "资金净流入 2 亿元，份额增长创年内新高",
                  "content": "", "time": "2026-10-22"}]
        with patch.object(ns, "_fetch_news_headlines", return_value=heads):
            out = ns.score_news_sentiment("600519", "stock")
        self.assertIsInstance(out["score"], float)
        self.assertGreater(out["score"], 0.5)


class ScreeningKeepsNaNTest(unittest.TestCase):
    def _df(self):
        return pd.DataFrame({
            "code": ["510880", "512890"],
            "name": ["红利ETF", "低波ETF"],
            "score": [0.5, 0.5],
            "_technical_for_rank": [0.7, 0.7],
            "qbot_strategy_score": [0.7, 0.7],
            "_buyable": [True, True],
        })

    def test_unscored_rows_stay_nan(self):
        from backend.engine import screener

        with patch("backend.engine.news_sentiment.score_news_sentiment",
                   return_value={"score": None, "summary": "未获取到近期新闻",
                                 "headlines": []}):
            out = screener._apply_news_sentiment_scores(self._df(), 5)
        self.assertTrue(pd.isna(out.loc[0, "news_sentiment_score"]),
                        "没取到新闻必须留 NaN，不能写 0.5")

    def test_finalize_keeps_nan_but_scores_neutral(self):
        from backend.engine import screener

        df = self._df()
        df["news_sentiment_score"] = float("nan")
        out = screener._finalize_comparable_scores(df)
        self.assertTrue(pd.isna(out.loc[0, "news_sentiment_score"]),
                        "传给分析层的列要保持 NaN")
        # 0.7*0.5 + 0.5*0.25 + 0.5*0.2 + 0.5(中性)*0.05 = 0.60
        self.assertAlmostEqual(float(out.loc[0, "score"]), 0.60, places=6)

    def test_stored_doc_has_no_nan_score(self):
        from backend.engine import screener

        row = pd.Series({"code": "510880", "name": "红利ETF",
                         "news_sentiment_score": float("nan")})
        self.assertIsNone(screener._to_float(row.get("news_sentiment_score")),
                          "落库前 NaN 必须转成 None，否则 JSON 里会出现 NaN")


class CeilingUnknownNewsTest(unittest.TestCase):
    def test_nan_news_counts_as_unknown(self):
        from backend.engine import signal_history as sh

        act, note = sh.enforce_ceiling("持有", 0.72, news_score=float("nan"))
        self.assertEqual(act, "买入")
        self.assertIn("没有新闻确认", note)
        self.assertNotIn("无重大利空", note)

    def test_none_news_counts_as_unknown(self):
        from backend.engine import signal_history as sh

        act, note = sh.enforce_ceiling("持有", 0.72, news_score=None)
        self.assertEqual(act, "买入")
        self.assertIn("没有新闻确认", note)

    def test_real_neutral_score_still_passes_and_says_so(self):
        from backend.engine import signal_history as sh

        act, note = sh.enforce_ceiling("持有", 0.72, news_score=0.50)
        self.assertEqual(act, "买入")
        self.assertIn("0.50", note)
        self.assertIn("无重大利空", note)

    def test_low_score_blocks_upgrade(self):
        from backend.engine import signal_history as sh

        act, _ = sh.enforce_ceiling("持有", 0.72, news_score=0.30)
        self.assertEqual(act, "持有")


if __name__ == "__main__":
    unittest.main(verbosity=2)
