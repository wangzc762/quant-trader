"""多轮选股的分配顺序必须与「可买」口径一致。

生产 `deep_rounds=5` 走多轮路径，那里的排序只看 stability_score（多轮一致性），
完全不看买入线和因子覆盖率 —— 于是低于买入线的标的可以排在越线标的前面，
先拿到资金和开仓名额。选股侧算出来的 buyable 到了分配环节就丢了。
"""

import unittest

from backend.engine.screener import (_multi_round_sort_key, _multi_round_block_reason,
                                      MIN_FACTOR_COVERAGE)


def _row(code, tech, cov, buyable, stability=0.5, decision="优先买入", appear=5):
    return {"code": code, "qbot_strategy_score": tech, "qbot_factor_coverage": cov,
            "buyable": buyable,
            "multi_round": {"stability_score": stability, "appear_count": appear,
                            "avg_rank": 1.0, "decision": decision}}


class SortKeyTest(unittest.TestCase):
    def test_buyable_beats_higher_stability(self):
        good = _row("A", 0.66, 1.0, True, stability=0.4)
        shaky = _row("B", 0.66, 1.0, False, stability=0.99)
        ordered = sorted([shaky, good], key=_multi_round_sort_key, reverse=True)
        self.assertEqual([r["code"] for r in ordered], ["A", "B"])

    def test_stability_still_orders_within_tier(self):
        a = _row("A", 0.66, 1.0, True, stability=0.9)
        b = _row("B", 0.66, 1.0, True, stability=0.3)
        ordered = sorted([b, a], key=_multi_round_sort_key, reverse=True)
        self.assertEqual([r["code"] for r in ordered], ["A", "B"])

    def test_missing_buyable_defaults_to_true(self):
        row = {"multi_round": {"stability_score": 0.1}}
        self.assertTrue(_multi_round_sort_key(row)[0])


class BlockReasonTest(unittest.TestCase):
    def test_below_buy_line_blocked(self):
        note = _multi_round_block_reason(_row("A", 0.55, 1.0, False), True)
        self.assertIn("未达买入线", note)

    def test_low_coverage_blocked(self):
        note = _multi_round_block_reason(_row("A", 0.70, MIN_FACTOR_COVERAGE - 0.1, False), True)
        self.assertIn("因子覆盖", note)

    def test_missing_coverage_does_not_zero_out_money(self):
        """字段缺失（老文档/模拟盘某轮没算因子）不能变成「缺数据 = 不能买」。"""
        note = _multi_round_block_reason(_row("A", 0.70, None, False), True)
        self.assertEqual(note, "")

    def test_missing_tech_does_not_zero_out_money(self):
        note = _multi_round_block_reason(_row("A", None, 1.0, False), True)
        self.assertEqual(note, "")

    def test_buyable_but_not_executable_blocked(self):
        note = _multi_round_block_reason(_row("A", 0.70, 1.0, True, decision="暂不采用"), False)
        self.assertIn("多轮判定", note)

    def test_buyable_and_executable_pass(self):
        self.assertEqual(_multi_round_block_reason(_row("A", 0.70, 1.0, True), True), "")


class WiringTest(unittest.TestCase):
    def test_sort_uses_the_key(self):
        import inspect
        from backend.engine import screener
        src = inspect.getsource(screener._build_multi_round_doc)
        self.assertIn("rows.sort(key=_multi_round_sort_key", src)
        self.assertIn("_multi_round_block_reason", src)


if __name__ == "__main__":
    unittest.main()
