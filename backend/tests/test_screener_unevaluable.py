"""数据不足（K 线不够）不能当「中性 0.5」参与选股与推荐。

背景：`qbot_strategies._evaluate_symbol_uncached` 在 K 线不足时返回
`{"score": 0.5, "evaluable": False, "data_gap": "bars", ...}`。0.5 只是给旧调用
方的占位值，不是评估结论；如果选股侧把它当分数混进加权、再按资金分配，就会
出现「没数据也能拿中性分、甚至被推荐买入」。

这里钉住四件事：
1. 写回 `qbot_evaluable=False` / `data_gap="bars"`，且该行分数留空（不混 0.5）；
2. 该行 recommend_quantity/recommend_amount 为 0，原因写明「K线数据不足」；
3. 正常行（evaluable=True）照常参与，summary.qbot_unevaluable 计数为 0；
4. 旧返回值没有 `evaluable` 键时按 True 兼容。
"""

import math
import unittest
from unittest import mock

import pandas as pd

from backend.engine import screener
from backend.engine.screener import (
    AccountContext, _apply_qbot_strategy_scores, _attach_recommendations,
    _build_screening_doc, _finalize_comparable_scores,
)

GAP_NOTE = "K线数据不足，本轮不参与推荐（data_gap=bars）"


def _ctx(**kw) -> AccountContext:
    base = dict(mode="sim", ok=True, available_cash=100_000.0,
                total_assets=100_000.0, market_value=0.0, holdings=[], held_count=0)
    base.update(kw)
    return AccountContext(**base)


def _frame(codes) -> pd.DataFrame:
    return pd.DataFrame([
        {"code": code, "name": code, "_itype": "stock", "price": 10.0,
         "score": 0.62 + 0.04 * i, "pct_chg": 1.0, "amount": 2_000_000_000.0,
         "vol_ratio": 1.2}
        for i, code in enumerate(codes)
    ])


def _fake(evaluable, score=0.72, data_gap=None, coverage=0.9):
    result = {
        "score": score,
        "summary": "历史K线不足，暂按中性处理" if not evaluable else "因子复核完成",
        "signals": [] if not evaluable else [{"name": "均线/EMA", "vote": 1}],
        "model_extensions": {},
    }
    if evaluable:
        result.update({"evaluable": True, "data_gap": None, "coverage": coverage})
    else:
        result.update({"evaluable": False, "data_gap": data_gap or "bars"})
    return result


def _patch_eval(fake):
    """挡住复核池的新闻/K线预热（单测不联网），并按 code 返回结果。"""
    return [
        mock.patch("backend.engine.news_sentiment.prewarm", return_value={}),
        mock.patch("backend.engine.qbot_strategies.prefetch_bars", return_value=None),
        mock.patch("backend.engine.qbot_strategies.evaluate_symbol", side_effect=fake),
    ]


def _apply(df, fake):
    """只跑复核写回（不跑统一评分），用于检查「0.5 没有被写进分数」。"""
    patches = _patch_eval(fake)
    for p in patches:
        p.start()
    try:
        return _apply_qbot_strategy_scores(df, len(df))
    finally:
        for p in patches:
            p.stop()


def _pipeline(df, fake):
    """复核写回 → 统一评分（与 run_screening 前两步同口径）。"""
    return _finalize_comparable_scores(_apply(df, fake))


def _recommend(out, ctx=None):
    return _attach_recommendations(
        out, ctx or _ctx(), max_position_pct=0.2, max_stocks=5,
        deploy_cash_pct=0.7, lot_size=100)


def _doc(rows, ctx=None):
    return _build_screening_doc(rows, list(rows["code"]), "sim", ctx=ctx or _ctx())


class UnevaluableScoreWriteBackTest(unittest.TestCase):
    def test_marks_column_and_does_not_blend_neutral_score(self):
        """K 线不足：写回 qbot_evaluable=False / data_gap=bars，分数留空。"""
        fake = {
            "600000": _fake(False),
            "600001": _fake(True),
        }
        written = _apply(_frame(["600000", "600001"]),
                         lambda code, itype: fake[code])
        bad_written = written.loc[written["code"] == "600000"].iloc[0]
        # 写回阶段：0.5 只是上游占位分，绝不能被当成「评估结论」写进分数
        self.assertFalse(bool(bad_written["qbot_evaluable"]))
        self.assertEqual(bad_written["data_gap"], "bars")
        self.assertTrue(math.isnan(float(bad_written["qbot_strategy_score"])))

        out = _finalize_comparable_scores(written)
        bad = out.loc[out["code"] == "600000"].iloc[0]
        good = out.loc[out["code"] == "600001"].iloc[0]

        # 统一评分阶段：按「技术分缺失」兜底 0.30，而不是中性 0.5，且不可买
        self.assertAlmostEqual(float(bad["qbot_strategy_score"]), 0.30, places=6)
        self.assertFalse(bool(bad["_buyable"]))

        self.assertTrue(bool(good["qbot_evaluable"]))
        self.assertIsNone(good["data_gap"])
        self.assertAlmostEqual(float(good["qbot_strategy_score"]), 0.72, places=6)
        self.assertTrue(bool(good["_buyable"]))


class UnevaluableRecommendationTest(unittest.TestCase):
    def test_zero_quantity_with_reason_and_data_gap_field(self):
        """数据不足的标的本轮不分配资金，原因与 data_gap 要能被页面看到。"""
        fake = {
            "600000": _fake(False),
            "600001": _fake(True),
        }
        out = _pipeline(_frame(["600000", "600001"]),
                        lambda code, itype: fake[code])
        rows = _recommend(out)
        doc = _doc(rows)
        cand = {c["code"]: c for c in doc["candidates"]}

        bad = cand["600000"]
        self.assertEqual(bad["recommend_quantity"], 0)
        self.assertEqual(bad["recommend_amount"], 0)
        self.assertFalse(bad["can_buy"])
        self.assertIn("K线数据不足", bad["recommend_reason"])
        self.assertIn(GAP_NOTE, bad["recommend_reason"])
        self.assertEqual(bad["data_gap"], "bars")
        self.assertFalse(bad["qbot_evaluable"])
        self.assertEqual(doc["summary"]["qbot_unevaluable"], 1)

        # 同一轮里的正常标的仍应正常拿到仓位，不能被「数据不足」连坐
        good = cand["600001"]
        self.assertGreater(good["recommend_quantity"], 0)
        self.assertGreater(good["recommend_amount"], 0)
        self.assertTrue(good["qbot_evaluable"])


class UnevaluableCompatTest(unittest.TestCase):
    def test_normal_rows_count_zero(self):
        """全部可评估 → qbot_unevaluable 计数为 0，正常参与分配。"""
        out = _pipeline(_frame(["600002"]), lambda code, itype: _fake(True))
        rows = _recommend(out)
        doc = _doc(rows)
        self.assertEqual(doc["summary"]["qbot_unevaluable"], 0)
        cand = doc["candidates"][0]
        self.assertTrue(cand["qbot_evaluable"])
        self.assertIsNone(cand["data_gap"])
        self.assertGreater(cand["recommend_quantity"], 0)

    def test_old_return_without_evaluable_key_counts_as_true(self):
        """旧返回值没有 evaluable 键：按 True 兼容，不能把存量结果全打成不可买。"""
        old = {
            "score": 0.70,
            "summary": "旧口径复核",
            "signals": [{"name": "均线/EMA", "vote": 1}],
            "model_extensions": {},
            "coverage": 0.9,
        }
        out = _pipeline(_frame(["600003"]), lambda code, itype: old)
        row = out.iloc[0]
        self.assertTrue(bool(row["qbot_evaluable"]))
        self.assertIsNone(row["data_gap"])
        self.assertAlmostEqual(float(row["qbot_strategy_score"]), 0.70, places=6)

        doc = _doc(_recommend(out))
        self.assertEqual(doc["summary"]["qbot_unevaluable"], 0)
        self.assertTrue(doc["candidates"][0]["qbot_evaluable"])
        self.assertGreater(doc["candidates"][0]["recommend_quantity"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
