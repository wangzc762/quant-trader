"""机械升级（持有→买入）必须和选股侧「覆盖不足不算可买」保持同一画像。

选股侧已经把核心因子没算全的标的挡在「可买」档之外；审批侧如果只看分数，
就会把同一只标的又升回买入 —— 分母变小、分数天然偏高，等于用一个
更差的证据推翻一个更好的判断。
"""

import unittest
from pathlib import Path

from backend.engine import signal_history


class CeilingCoverageTest(unittest.TestCase):
    def test_low_coverage_blocks_upgrade(self):
        action, reason = signal_history.enforce_ceiling("持有", 0.72, coverage=0.43)
        self.assertEqual(action, "持有")
        self.assertEqual(reason, "")

    def test_full_coverage_allows_upgrade(self):
        action, reason = signal_history.enforce_ceiling("持有", 0.72, coverage=1.0)
        self.assertEqual(action, "买入")
        self.assertIn("自动升级", reason)

    def test_unknown_coverage_keeps_old_behaviour(self):
        action, _ = signal_history.enforce_ceiling("持有", 0.72)
        self.assertEqual(action, "买入")

    def test_nan_coverage_is_unknown_not_zero(self):
        action, _ = signal_history.enforce_ceiling("持有", 0.72, coverage=float("nan"))
        self.assertEqual(action, "买入")

    def test_garbage_coverage_is_unknown(self):
        action, _ = signal_history.enforce_ceiling("持有", 0.72, coverage="abc")
        self.assertEqual(action, "买入")


class CoverageNoteTest(unittest.TestCase):
    def test_note_explains_the_block(self):
        note = signal_history.ceiling_coverage_note(0.72, 0.4286)
        self.assertIn("43%", note)
        self.assertIn("不升级", note)

    def test_no_note_below_buy_line(self):
        self.assertEqual(signal_history.ceiling_coverage_note(0.52, 0.4), "")

    def test_no_note_when_coverage_ok(self):
        self.assertEqual(signal_history.ceiling_coverage_note(0.72, 1.0), "")

    def test_no_note_when_coverage_unknown(self):
        self.assertEqual(signal_history.ceiling_coverage_note(0.72, None), "")


class AnalystPassesCoverageTest(unittest.TestCase):
    def test_both_paths_pass_coverage(self):
        src = Path("backend/engine/analyst.py").read_text(encoding="utf-8")
        self.assertIn('coverage=tech.get("coverage")', src)
        self.assertIn('coverage=tech_eval.get("coverage")', src)

    def test_blocked_upgrade_is_explained_in_reasoning(self):
        src = Path("backend/engine/analyst.py").read_text(encoding="utf-8")
        self.assertGreaterEqual(src.count("ceiling_coverage_note"), 2)


if __name__ == "__main__":
    unittest.main()
