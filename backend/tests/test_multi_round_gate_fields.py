"""多轮选股文档也要带出门槛口径。

生产 `screening.deep_rounds=5` 时走的是 `run_multi_round_screening` →
`_build_multi_round_doc`，而 buy_line / above_buy_line / min_factor_coverage /
conditions 原来只在单轮路径里写。于是页面永远拿不到「有没有一只可买」，
「量比这条门槛被跳过」也看不见 —— 明明修过，却在生产上不生效。
"""

import unittest

from backend.engine import screener
from backend.engine.screener import _gate_stats, _inherit_screening_conditions


class GateStatsTest(unittest.TestCase):
    def test_counts_only_above_line_with_coverage(self):
        rows = [
            {"code": "A", "qbot_strategy_score": 0.70, "qbot_factor_coverage": 1.0},
            {"code": "B", "qbot_strategy_score": 0.66, "qbot_factor_coverage": 0.43},
            {"code": "C", "qbot_strategy_score": 0.55, "qbot_factor_coverage": 1.0},
        ]
        st = _gate_stats(rows)
        self.assertEqual(st["above_buy_line"], 1)
        self.assertEqual(st["blocked_by_coverage"], 1)

    def test_missing_coverage_counts_as_blocked_not_fine(self):
        rows = [{"code": "A", "qbot_strategy_score": 0.70}]
        st = _gate_stats(rows)
        self.assertEqual(st["above_buy_line"], 0)
        self.assertEqual(st["blocked_by_coverage"], 1)
        self.assertEqual(st["missing_coverage"], 1)

    def test_rows_without_tech_are_not_silently_buyable(self):
        rows = [{"code": "A", "qbot_strategy_score": None}]
        st = _gate_stats(rows)
        self.assertEqual(st["above_buy_line"], 0)
        self.assertTrue(st["no_tech"])

    def test_tech_max_reported(self):
        rows = [{"qbot_strategy_score": 0.4}, {"qbot_strategy_score": 0.58}]
        self.assertAlmostEqual(_gate_stats(rows)["tech_max"], 0.58)

    def test_buy_line_matches_signal_history(self):
        from backend.engine.signal_history import BUY_MIN
        self.assertAlmostEqual(_gate_stats([])["buy_line"], BUY_MIN)


class InheritConditionsTest(unittest.TestCase):
    def test_takes_last_non_empty(self):
        snaps = [{"conditions": {"a": 1}}, {"conditions": {}},
                 {"conditions": {"skipped_gates": [{"gate": "量比≥1.2"}]}}]
        cond = _inherit_screening_conditions(snaps)
        self.assertIn("skipped_gates", cond)

    def test_empty_when_no_conditions(self):
        self.assertEqual(_inherit_screening_conditions([{}, {}]), {})


class MultiRoundDocWiringTest(unittest.TestCase):
    """源码级：多轮文档必须把门槛口径写进 extra（回归守卫）。"""

    def test_extra_carries_gate_fields(self):
        import inspect
        src = inspect.getsource(screener._build_multi_round_doc)
        for key in ('"buy_line"', '"above_buy_line"', '"min_factor_coverage"',
                    '"blocked_by_coverage"', "_inherit_screening_conditions"):
            self.assertIn(key, src, f"多轮文档缺少 {key}")

    def test_zero_buyable_is_loud(self):
        import inspect
        src = inspect.getsource(screener._build_multi_round_doc)
        self.assertIn("本轮分析只可能产出", src)


if __name__ == "__main__":
    unittest.main()
