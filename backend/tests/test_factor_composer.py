"""因子组合评分：负权重 = 反指反号。

IC 检验发现布林/KDJ+MACD/均线是反指（因子值越高后续越跌）。反指也是
预测力 —— 正确用法是负权重把投票取反，而不是降权把预测力扔掉。

跑法：docker exec quant-backend-wsl python -m unittest discover backend/tests -v
"""
import unittest

from backend.engine.factor_composer import compose_score


def _sig(name, vote):
    return {"name": name, "vote": vote}


class ComposeScoreTest(unittest.TestCase):

    def test_negative_weight_flips_vote(self):
        """反指因子给负权重：看空投票（负）贡献正分、看多投票（正）贡献负分。"""
        w = {"X": -1.0}
        bearish = compose_score([_sig("X", -1.0)], w)
        bullish = compose_score([_sig("X", 1.0)], w)
        self.assertLess(bullish, 0.5)
        self.assertGreater(bearish, 0.5)

    def test_zero_weight_excluded(self):
        self.assertEqual(compose_score([_sig("X", 1.0)], {"X": 0.0}), 0.5)
        self.assertEqual(compose_score([_sig("X", 1.0)], {}), 0.5)

    def test_mixed_weights_normalize_by_abs(self):
        w = {"X": -2.0, "Y": 1.0}
        s = compose_score([_sig("X", -1.0), _sig("Y", 1.0)], w)
        # (-2×-1 + 1×1) / 3 = 1.0 → 0.5 + 0.35 = 0.85
        self.assertAlmostEqual(s, 0.85, places=6)

    def test_sign_symmetry(self):
        """正负权重地位对等：-w 与 w 对同一投票给出关于 0.5 对称的评分。"""
        up = compose_score([_sig("X", 1.0)], {"X": 1.0})
        dn = compose_score([_sig("X", 1.0)], {"X": -1.0})
        self.assertAlmostEqual(up - 0.5, 0.5 - dn, places=6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
