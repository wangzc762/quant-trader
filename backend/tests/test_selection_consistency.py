"""选股口径与分析闸门一致性回归（2026-10-22）。

背景（都是实测数据，不是推演）：
- 实盘 15 只候选的技术分只有 0.35~0.45，全部低于分析层买入线
  `signal_history.BUY_MIN=0.6` → 每天必然全被闸成「持有」；
- 同一时刻池子里有 66 只流动性达标（成交额≥5e7）且技术分≥0.6 的 ETF，
  因为「复核池按成交额挑前 45 只」+「技术分只占最终分 24%」，从来没进过候选；
- `_momentum_score` 在 -2%~+4% 恒返回 0.95（0% 与 +4% 同分）；
- ETF 的 value/quality 因子直接数成交额，与 liquidity 因子同源，
  28%+16%+12% 三份权重都在衡量同一个变量。

这些测试钉住「排名口径 = 闸门口径」这个不变量。
"""

import unittest

import pandas as pd

from backend.engine import screener


class MomentumTest(unittest.TestCase):
    def test_no_plateau_at_zero_and_four(self):
        # 旧版：0.00% 与 +4.00% 都是 0.95，这个断言会失败
        self.assertGreater(_gap(screener._momentum_score(0), screener._momentum_score(4)), 0.01)

    def test_negative_day_below_positive_day(self):
        self.assertLess(screener._momentum_score(-2), screener._momentum_score(1))

    def test_monotone_rising_to_peak(self):
        vals = [screener._momentum_score(p) for p in (-2, -0.5, 0.5, 1.5)]
        self.assertEqual(vals, sorted(vals))
        self.assertAlmostEqual(screener._momentum_score(1.5), 0.95, places=4)

    def test_monotone_falling_after_peak(self):
        vals = [screener._momentum_score(p) for p in (1.5, 3, 6, 10)]
        self.assertEqual(vals, sorted(vals, reverse=True))

    def test_extremes_score_low(self):
        self.assertLess(screener._momentum_score(-8), 0.4)
        self.assertLess(screener._momentum_score(10), 0.4)

    def test_missing_value_is_neutral(self):
        self.assertEqual(screener._momentum_score(None), 0.5)


class EtfFactorNoSizeProxyTest(unittest.TestCase):
    def test_etf_value_ignores_amount(self):
        big = screener._value_score({"_itype": "etf_broad", "amount": 5e9})
        small = screener._value_score({"_itype": "etf_broad", "amount": 1e7})
        self.assertEqual(big, small)

    def test_etf_quality_ignores_amount(self):
        big = screener._quality_score({"_itype": "etf_sector", "amount": 5e9})
        small = screener._quality_score({"_itype": "etf_sector", "amount": 1e7})
        self.assertEqual(big, small)

    def test_broad_etf_quality_not_below_sector(self):
        broad = screener._quality_score({"_itype": "etf_broad", "amount": 1e7})
        sector = screener._quality_score({"_itype": "etf_sector", "amount": 1e9})
        self.assertGreater(broad, sector)

    def test_stock_value_still_uses_pe_pb(self):
        cheap = screener._value_score({"pe": 12, "pb": 1.5})
        expensive = screener._value_score({"pe": 80, "pb": 8})
        self.assertGreater(cheap, expensive)


class FinalScoreConsistencyTest(unittest.TestCase):
    def _df(self, rows):
        return pd.DataFrame(rows)

    def test_technical_dominates_factor_and_rel(self):
        df = self._df([
            {"code": "000001", "_factor_score": 0.20, "_rel_strength": 0.10,
             "qbot_strategy_score": 0.65, "news_sentiment_score": 0.5},
            {"code": "000002", "_factor_score": 0.95, "_rel_strength": 0.95,
             "qbot_strategy_score": 0.35, "news_sentiment_score": 0.5},
        ])
        out = screener._finalize_comparable_scores(df)
        self.assertEqual(list(out["code"]), ["000001", "000002"])

    def test_unscored_rows_do_not_beat_scored_rows(self):
        df = self._df([
            {"code": "hot", "_factor_score": 1.0, "_rel_strength": 1.0,
             "qbot_strategy_score": float("nan"), "news_sentiment_score": 1.0},
            {"code": "scored", "_factor_score": 0.0, "_rel_strength": 0.0,
             "qbot_strategy_score": 0.62, "news_sentiment_score": 0.0},
        ])
        out = screener._finalize_comparable_scores(df)
        # 「没被技术复核」的标的不允许靠成交额/轮动分压过「复核过且过买入线」的
        self.assertEqual(list(out["code"]), ["scored", "hot"])

    def test_buyable_tier_precedes_higher_composite(self):
        """过了买入线的标的，即使综合分更低也排在前面。"""
        df = self._df([
            {"code": "liquid", "_factor_score": 0.95, "_rel_strength": 0.95,
             "qbot_strategy_score": 0.35, "news_sentiment_score": 0.5},
            {"code": "technical", "_factor_score": 0.10, "_rel_strength": 0.10,
             "qbot_strategy_score": 0.61, "news_sentiment_score": 0.5},
        ])
        out = screener._finalize_comparable_scores(df)
        self.assertEqual(out["code"].iloc[0], "technical")
        self.assertGreater(float(out["score"].iloc[0]), 0)  # 两列都算出来了
        self.assertFalse(bool(out["_buyable"].iloc[1]))

    def test_formula_matches_documented_weights(self):
        df = self._df([{
            "code": "X", "_factor_score": 0.6, "_rel_strength": 0.8,
            "qbot_strategy_score": 0.7, "news_sentiment_score": 0.5,
        }])
        score = float(screener._finalize_comparable_scores(df)["score"].iloc[0])
        expected = 0.7 * 0.50 + 0.6 * 0.25 + 0.8 * 0.20 + 0.5 * 0.05
        self.assertAlmostEqual(score, expected, places=6)

    def test_rel_strength_moves_rank(self):
        base = {"_factor_score": 0.5, "qbot_strategy_score": 0.6,
                "news_sentiment_score": 0.5}
        df = self._df([
            {**base, "code": "strong", "_rel_strength": 0.9},
            {**base, "code": "weak", "_rel_strength": 0.1},
        ])
        out = screener._finalize_comparable_scores(df)
        self.assertEqual(out["code"].iloc[0], "strong")


class RelStrengthColumnTest(unittest.TestCase):
    def test_fills_column_and_factor_scores(self):
        df = pd.DataFrame([
            {"code": "600519", "score": 0.5, "factor_scores": {"liquidity": 0.9}},
            {"code": "000858", "score": 0.5, "factor_scores": None},
        ])
        original = screener._rel_strength_scores
        screener._rel_strength_scores = lambda codes: {"600519": 0.9, "000858": 0.2}
        try:
            out = screener._apply_rel_strength(df)
        finally:
            screener._rel_strength_scores = original
        self.assertEqual(list(out["_rel_strength"]), [0.9, 0.2])
        self.assertEqual(out["factor_scores"].iloc[0]["rel_strength"], 0.9)
        self.assertEqual(out["factor_scores"].iloc[0]["liquidity"], 0.9)
        self.assertEqual(out["factor_scores"].iloc[1]["rel_strength"], 0.2)

    def test_persists_public_rel_strength_column(self):
        """对外字段要落库：候选记录的 `rel_strength` 曾一直是 None。

        2026-10-23 实测生产候选 15 只：factor_scores 里有 rel_strength，
        记录字段 `rel_strength` 却全为 None，前端列和邮件据此都看不见。
        """
        df = pd.DataFrame([{"code": "600519", "score": 0.5,
                            "factor_scores": {"liquidity": 0.9}}])
        original = screener._rel_strength_scores
        screener._rel_strength_scores = lambda codes: {"600519": 0.87}
        try:
            out = screener._apply_rel_strength(df)
        finally:
            screener._rel_strength_scores = original
        self.assertAlmostEqual(float(out["rel_strength"].iloc[0]), 0.87, places=4)

    def test_doc_builder_records_rel_strength(self):
        src = _screener_source()
        marker = '"rel_strength": _to_float(row.get("rel_strength"))'
        self.assertGreaterEqual(src.count(marker), 2,
                                "候选列表与 detail 两处都要带 rel_strength")


class RankingUsesGateScoreTest(unittest.TestCase):
    """源码级不变量：技术分不再被灌水，且最终分只用一处定义。"""

    def test_technical_score_not_inflated_by_rel_strength(self):
        src = _screener_source()
        self.assertNotIn("* 0.6 + rs * 0.4", src)
        self.assertNotIn("_factor_score\"].astype(float) * 0.72", src)

    def test_buy_line_used_for_visibility(self):
        src = _screener_source()
        self.assertIn("from backend.engine.signal_history import BUY_MIN", src)
        self.assertIn("above_buy_line", src)

    def test_pool_rank_combines_rel_and_factor(self):
        src = _screener_source()
        self.assertIn("_pool_rank=filtered[\"_rel_strength\"] * 0.6", src)
        self.assertIn("top_n * 8", src)


class CoverageGateTest(unittest.TestCase):
    """因子证据不足的标的，技术分过线也不算「可买」。

    典型场景：某只 ETF 的 7 个核心因子里只有 3 个算得出来（fund_flow 只有
    个股、chip 未过月检、etf_share 只对 ETF）。综合分是这 3 个的加权平均，
    全多头就能拿高分；但这和「7 个因子一致偏多」不是同一件事。
    """

    def _df(self, cov):
        row = {"code": "X", "_factor_score": 0.9, "_rel_strength": 0.9,
               "qbot_strategy_score": 0.70, "news_sentiment_score": 0.5}
        if cov is not None:
            row["qbot_factor_coverage"] = cov
        return pd.DataFrame([row])

    def test_full_coverage_stays_buyable(self):
        out = screener._finalize_comparable_scores(self._df(1.0))
        self.assertTrue(bool(out["_buyable"].iloc[0]))
        self.assertFalse(bool(out["_low_coverage"].iloc[0]))

    def test_low_coverage_blocks_buyable(self):
        out = screener._finalize_comparable_scores(self._df(0.43))
        self.assertFalse(bool(out["_buyable"].iloc[0]))
        self.assertTrue(bool(out["_low_coverage"].iloc[0]))

    def test_nan_coverage_counts_as_insufficient(self):
        out = screener._finalize_comparable_scores(self._df(float("nan")))
        self.assertFalse(bool(out["_buyable"].iloc[0]))

    def test_missing_column_keeps_previous_behaviour(self):
        # 旧数据/单测里没有覆盖率列时，行为与修复前一致（只看技术分）
        out = screener._finalize_comparable_scores(self._df(None))
        self.assertTrue(bool(out["_buyable"].iloc[0]))

    def test_doc_records_coverage_gate(self):
        src = _screener_source()
        self.assertIn("MIN_FACTOR_COVERAGE", src)
        self.assertIn("blocked_by_coverage", src)


def _gap(a, b):
    return abs(float(a) - float(b))


def _screener_source():
    from pathlib import Path
    return Path(screener.__file__).read_text(encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
