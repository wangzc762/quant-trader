"""排名平票必须与输入顺序无关（2026-11-03）。

背景：同一批候选、不同输入序 → 不同的可买名单。两个排序点都缺第三键：
- `_finalize_comparable_scores` 的 `sort_values(["_buyable", "score"])`：
  没有第三键，平票保留输入顺序（pandas 默认 quicksort 也不保证稳定）；
- `_build_multi_round_doc` 的 `rows.sort(key=_multi_round_sort_key)`：同理。

这里钉住四件事：
1. 同一批候选打乱输入顺序，`_finalize_comparable_scores` 的输出顺序不变；
2. 同分标的按代码升序；
3. `_buyable=False` 永远排在 `_buyable=True` 之后；score 为 NaN 时排在该组最后；
4. 多轮排序（`_multi_round_sort_key`）在打乱输入后结果不变。

全部用纯函数 / 小 DataFrame，不连数据库、不发网络请求（LLM 复核被 mock）。
"""

import unittest
from unittest import mock

import pandas as pd

from backend.engine import screener
from backend.engine.screener import AccountContext, _finalize_comparable_scores


def _candidate(code, *, tech=0.62, factor=0.40, rel=0.50, news=0.50):
    """一只候选行：默认技术分 0.62（过买入线 0.6），其余各项同分。"""
    return {
        "code": code,
        "qbot_strategy_score": tech,
        "_factor_score": factor,
        "_rel_strength": rel,
        "news_sentiment_score": news,
    }


class FinalizeOrderStableTest(unittest.TestCase):
    """`_finalize_comparable_scores` 的输出只取决于候选集合，不取决于输入序。"""

    def _codes(self, rows):
        return list(_finalize_comparable_scores(pd.DataFrame(rows))["code"])

    def test_same_batch_any_input_order_same_ranking(self):
        tied = [_candidate("600001"), _candidate("600002"), _candidate("600003")]
        higher = _candidate("600005", factor=0.90)   # 同可买档，综合分更高
        below = _candidate("600004", tech=0.35)      # 低于买入线 → 不可买
        batch = tied + [higher, below]
        orders = [
            batch,
            list(reversed(batch)),
            [batch[i] for i in (2, 4, 0, 3, 1)],
            [batch[i] for i in (4, 1, 3, 0, 2)],
        ]
        results = [self._codes(rows) for rows in orders]
        for got in results[1:]:
            self.assertEqual(results[0], got, "同一批候选换个输入序，排名就变了")
        # 可买且分高的 600005 第一；同分三只按代码升序；不可买的 600004 垫底
        self.assertEqual(
            results[0], ["600005", "600001", "600002", "600003", "600004"])

    def test_tied_scores_sorted_by_code_ascending(self):
        rows = [_candidate("600010"), _candidate("600002"), _candidate("600001")]
        self.assertEqual(self._codes(rows), ["600001", "600002", "600010"])
        self.assertEqual(self._codes(list(reversed(rows))),
                         ["600001", "600002", "600010"])

    def test_not_buyable_always_after_buyable(self):
        # 不可买标的综合分更高（因子/相对强度/新闻拉满），仍必须排在可买标的之后。
        hot_unbuyable = _candidate("600000", tech=0.35, factor=1.0, rel=1.0, news=1.0)
        weak_buyable = _candidate("999999", tech=0.61, factor=0.0, rel=0.0, news=0.0)
        out = _finalize_comparable_scores(
            pd.DataFrame([hot_unbuyable, weak_buyable]))
        self.assertEqual(list(out["code"]), ["999999", "600000"])
        self.assertTrue(bool(out["_buyable"].iloc[0]))
        self.assertFalse(bool(out["_buyable"].iloc[1]))
        # 分数本身确实是「不可买那只更高」—— 证明顺序来自 _buyable，不是分数
        self.assertGreater(float(out["score"].iloc[1]), float(out["score"].iloc[0]))

    def test_nan_score_sorts_last_within_its_tier(self):
        # 因子分缺失 → score 为 NaN；pandas 默认 na_position="last"，
        # 即使 ascending=False 也排在该组最后（不是当成 0 分）。
        nan_row = _candidate("600001", factor=float("nan"))
        finite = _candidate("600002")
        out = _finalize_comparable_scores(pd.DataFrame([nan_row, finite]))
        self.assertEqual(list(out["code"]), ["600002", "600001"])
        self.assertTrue(pd.isna(out["score"].iloc[-1]))
        # 排序不能把 NaN 洗成 0 或别的值
        self.assertTrue(pd.isna(out.loc[out["code"] == "600001", "score"].iloc[0]))

    def test_rank_code_helper_column_does_not_leak(self):
        out = _finalize_comparable_scores(pd.DataFrame([_candidate("600001")]))
        self.assertNotIn("_rank_code", out.columns)


class RankCodeKeyTest(unittest.TestCase):
    def test_normalizes_codes_to_six_digit_strings(self):
        key = screener._rank_code_key(
            pd.DataFrame([{"code": "1"}, {"code": "600000.SH"}]))
        self.assertEqual(list(key), ["000001", "600000"])

    def test_falls_back_to_index_without_code_column(self):
        key = screener._rank_code_key(pd.DataFrame({"score": [0.5, 0.4]}))
        self.assertEqual(list(key), ["0", "1"])


def _snapshot(round_index, codes):
    return {
        "round_index": round_index,
        "screened_at": f"2026-11-0{round_index}",
        "candidates": [
            {
                "code": code, "name": code, "price": 10.0,
                "score": 0.5, "qbot_strategy_score": 0.7,
                "qbot_factor_coverage": 1.0, "buyable": True,
                "instrument_type": "stock",
                "recommend_amount": 1000.0, "recommend_quantity": 100,
            }
            for code in codes
        ],
    }


def _ctx():
    return AccountContext(mode="sim", ok=True, available_cash=100_000.0,
                          total_assets=100_000.0, market_value=0.0,
                          holdings=[], held_count=0)


def _multi_round_codes(snapshots):
    """跑真实的多轮文档构建（只 mock 掉 LLM 复核），返回最终候选顺序。"""
    with mock.patch.object(screener, "_llm_multi_round_review", return_value=None):
        doc = screener._build_multi_round_doc(
            "sim", 2, snapshots, _ctx(),
            max_position_pct=0.2, max_stocks=5, deploy_cash_pct=0.7, lot_size=100)
    return [c["code"] for c in doc["candidates"]]


class MultiRoundOrderStableTest(unittest.TestCase):
    """`_multi_round_sort_key` 的排序在打乱输入后结果不变。"""

    def test_tied_rows_follow_code_when_rounds_are_shuffled(self):
        # 两轮里两只标的的排名互为镜像 → avg_rank / appear_count / 稳定分全相同，
        # 多轮排序键完全平票，只能靠代码兜底决定顺序。
        s1 = _snapshot(1, ["600001", "600002"])
        s2 = _snapshot(2, ["600002", "600001"])
        forward = _multi_round_codes([s1, s2])
        backward = _multi_round_codes([s2, s1])
        self.assertEqual(forward, ["600001", "600002"])
        self.assertEqual(backward, forward, "打乱轮次输入顺序后多轮排名变了")

    def test_key_components_are_unchanged(self):
        # 兜底排序不能改变主排序语义：可买 > 不可买，再按稳定分。
        buyable = {"code": "600002", "buyable": True,
                   "multi_round": {"stability_score": 0.4, "appear_count": 2,
                                   "avg_rank": 2.0}}
        not_buyable = {"code": "600001", "buyable": False,
                       "multi_round": {"stability_score": 0.99, "appear_count": 5,
                                       "avg_rank": 1.0}}
        self.assertEqual(screener._multi_round_sort_key(buyable),
                         (True, 0.4, 2, -2.0))
        self.assertEqual(screener._multi_round_sort_key(not_buyable),
                         (False, 0.99, 5, -1.0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
