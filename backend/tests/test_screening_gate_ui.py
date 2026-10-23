"""选股页面必须把「哪些门槛真的跑了」显示出来。

后端从 round 13 起就把 buy_line / above_buy_line / blocked_by_coverage /
conditions.skipped_gates 写进了 screening 文档，但前端一个都没渲染 ——
牛市里「15 只全部可买」和「15 只看似可买、其实全在买入线下面」长得一样。
"""

import re
import unittest
from pathlib import Path

VUE = Path("frontend/src/views/Screening.vue")


class ScreeningGateUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = VUE.read_text(encoding="utf-8")

    def test_renders_above_buy_line_notice(self):
        self.assertIn("above_buy_line", self.src)
        self.assertIn("gateNotice", self.src)
        self.assertIn("技术分越过买入线", self.src)

    def test_renders_skipped_gate_reason(self):
        self.assertIn("skipped_gates", self.src)
        self.assertIn("门槛未生效", self.src)

    def test_marks_low_coverage_and_below_buy_line_rows(self):
        self.assertIn("rowFlag", self.src)
        self.assertIn("覆盖", self.src)
        self.assertIn("低于买入线", self.src)

    def test_volume_ratio_column_says_when_it_is_absent(self):
        self.assertIn("volRatioSkipped", self.src)
        self.assertIn("未提供", self.src)

    def test_notice_uses_doc_fields_not_guesses(self):
        # 只能来自后端文档字段，不能在页面里重算门槛
        self.assertNotIn("0.6 &&", self.src)
        for field in ("buy_line", "min_factor_coverage", "blocked_by_coverage"):
            self.assertIn(field, self.src)


class BackendDocCarriesGateFieldsTest(unittest.TestCase):
    def test_result_doc_exposes_gate_fields(self):
        src = Path("backend/engine/screener.py").read_text(encoding="utf-8")
        for field in ('"above_buy_line"', '"buy_line"', '"min_factor_coverage"',
                      '"blocked_by_coverage"'):
            self.assertIn(field, src)
        # 零候选时也要带（否则「没有候选」看不出是被哪道门砍的）
        self.assertIn("_screening_conditions(", src)
        self.assertIn("skipped_gates", src)


if __name__ == "__main__":
    unittest.main()
