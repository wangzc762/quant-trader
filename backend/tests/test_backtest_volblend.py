"""第 25 轮：`selection_rank="volblend"` —— 综合分与波动分位的连续混合。

设计意图：`lowvol` 完全无视 score（收益 −0.72、回撤 −2.50），`score` 完全无视
波动。volblend 用 λ 把两者连起来：键 = `-(score - λ × 当日波动分位)`，
λ=0 等价 score、λ 越大越接近 lowvol。这里钉住的是「语义边界」而不是数值：

- λ=0 必须与 score **逐字节**一致；
- λ=1 时必须把「波动最低但分数略低」的票排到「波动最高」的前面；
- 取不到波动率的票按分位 1（最差）处理，**但不剔除**；
- 解析口径：缺省 0.1，(0,1] 生效，其余 warning 一次后回落 0.1；
- metrics 只在 volblend 下落 `selection_vol_penalty` 键。
"""
import math
import unittest
from unittest import mock

from backend.engine import backtest as bt


def _scores(*pairs):
    """[(code, score)] → `_rank_candidates` 期望的 [(code, score, result)]。"""
    return [(code, score, {}) for code, score in pairs]


class VolBlendRankTest(unittest.TestCase):
    def _vols(self, mapping):
        def fake(code, date_str, days=20):
            return mapping.get(code)

        return mock.patch.object(bt, "qbot_strategies", None, create=False), \
            mock.patch("backend.engine.qbot_strategies.trailing_volatility",
                       side_effect=fake)

    def test_zero_penalty_matches_score(self):
        scores = _scores(("000001", 0.9), ("000002", 0.8), ("000003", 0.7))
        vols = {"000001": 0.05, "000002": 0.01, "000003": 0.03}
        with mock.patch("backend.engine.qbot_strategies.trailing_volatility",
                        side_effect=lambda c, d, days=20: vols[c]):
            blended = bt._rank_candidates(scores, "volblend", "2024-05-06",
                                          vol_penalty=0.0)
        plain = bt._rank_candidates(scores, "score", "2024-05-06")
        self.assertEqual(blended, plain)

    def test_penalty_prefers_low_vol_within_similar_scores(self):
        # 0.90(高波) vs 0.88(低波)：λ=0.5 时后者应排前面
        scores = _scores(("000001", 0.90), ("000002", 0.88))
        vols = {"000001": 0.05, "000002": 0.01}
        with mock.patch("backend.engine.qbot_strategies.trailing_volatility",
                        side_effect=lambda c, d, days=20: vols[c]):
            ranked = bt._rank_candidates(scores, "volblend", "2024-05-06",
                                         vol_penalty=0.5)
        self.assertEqual([row[0] for row in ranked], ["000002", "000001"])

    def test_penalty_keeps_big_score_gap(self):
        # 分数差 0.30 >> λ=0.1，高波的低分票不该翻盘
        scores = _scores(("000001", 0.90), ("000002", 0.60))
        vols = {"000001": 0.05, "000002": 0.01}
        with mock.patch("backend.engine.qbot_strategies.trailing_volatility",
                        side_effect=lambda c, d, days=20: vols[c]):
            ranked = bt._rank_candidates(scores, "volblend", "2024-05-06",
                                         vol_penalty=0.1)
        self.assertEqual([row[0] for row in ranked], ["000001", "000002"])

    def test_large_penalty_approaches_lowvol(self):
        scores = _scores(("000001", 0.95), ("000002", 0.60), ("000003", 0.62))
        vols = {"000001": 0.05, "000002": 0.01, "000003": 0.02}
        with mock.patch("backend.engine.qbot_strategies.trailing_volatility",
                        side_effect=lambda c, d, days=20: vols[c]):
            blended = bt._rank_candidates(scores, "volblend", "2024-05-06",
                                          vol_penalty=1.0)
            pure = bt._rank_candidates(scores, "lowvol", "2024-05-06")
        self.assertEqual([r[0] for r in blended], [r[0] for r in pure])

    def test_missing_vol_is_last_but_kept(self):
        scores = _scores(("000001", 0.80), ("000002", 0.80), ("000003", 0.80))
        vols = {"000001": 0.02, "000002": None, "000003": 0.01}
        with mock.patch("backend.engine.qbot_strategies.trailing_volatility",
                        side_effect=lambda c, d, days=20: vols[c]):
            ranked = bt._rank_candidates(scores, "volblend", "2024-05-06",
                                         vol_penalty=0.5)
        self.assertEqual(len(ranked), 3)
        self.assertEqual(ranked[-1][0], "000002")

    def test_single_candidate_and_empty(self):
        self.assertEqual(bt._rank_candidates([], "volblend", "2024-05-06"), [])
        one = _scores(("000001", 0.7))
        with mock.patch("backend.engine.qbot_strategies.trailing_volatility",
                        side_effect=lambda c, d, days=20: 0.02):
            ranked = bt._rank_candidates(one, "volblend", "2024-05-06",
                                         vol_penalty=0.5)
        self.assertEqual([r[0] for r in ranked], ["000001"])

    def test_dirty_penalty_falls_back_to_zero(self):
        # λ 的脏值按 0 处理 —— 等价于 score，不做隐式放大
        scores = _scores(("000001", 0.9), ("000002", 0.5))
        with mock.patch("backend.engine.qbot_strategies.trailing_volatility",
                        side_effect=lambda c, d, days=20: 0.5):
            for bad in (None, "0.5", True, -0.3, float("nan"), float("inf")):
                ranked = bt._rank_candidates(scores, "volblend", "2024-05-06",
                                             vol_penalty=bad)
                self.assertEqual([r[0] for r in ranked], ["000001", "000002"], bad)

    def test_composes_with_top_k(self):
        # 先按综合分取前 2，再在两者内做混合排序
        scores = _scores(("000001", 0.90), ("000002", 0.88), ("000003", 0.40))
        vols = {"000001": 0.05, "000002": 0.01, "000003": 0.005}
        with mock.patch("backend.engine.qbot_strategies.trailing_volatility",
                        side_effect=lambda c, d, days=20: vols[c]):
            ranked = bt._rank_candidates(scores, "volblend", "2024-05-06",
                                         top_k=2, vol_penalty=0.5)
        self.assertEqual([r[0] for r in ranked], ["000002", "000001"])


class VolBlendConfigTest(unittest.TestCase):
    def _engine(self, extra=None):
        config = {"start_date": "2024-01-02", "end_date": "2024-01-31",
                  "universe": []}
        config.update(extra or {})
        return bt.BacktestEngine(config)

    def test_default_and_valid(self):
        self.assertEqual(self._engine().selection_vol_penalty, 0.1)
        self.assertEqual(
            self._engine({"selection_vol_penalty": 0.5}).selection_vol_penalty,
            0.5)
        self.assertEqual(
            self._engine({"selection_vol_penalty": 1}).selection_vol_penalty,
            1.0)

    def test_invalid_warns_once_and_falls_back(self):
        with self.assertLogs("backend.engine.backtest", level="WARNING") as logs:
            engine = self._engine({"selection_vol_penalty": "0.5"})
        self.assertEqual(engine.selection_vol_penalty, 0.1)
        self.assertEqual(len(logs.records), 1)

    def test_out_of_range_falls_back(self):
        for bad in (0, -1, 1.5, float("nan"), float("inf"), True):
            with self.assertLogs("backend.engine.backtest", level="WARNING"):
                engine = self._engine({"selection_vol_penalty": bad})
            self.assertEqual(engine.selection_vol_penalty, 0.1, bad)

    def test_volblend_is_a_known_rank(self):
        engine = self._engine({"selection_rank": "volblend"})
        self.assertEqual(engine.selection_rank, "volblend")


if __name__ == "__main__":
    unittest.main()
