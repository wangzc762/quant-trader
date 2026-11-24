"""`backend.engine.staleness` 的纯函数契约。"""

from __future__ import annotations

import unittest

from backend.engine import staleness as st


def _row(day="2026-11-13", fresh=-1.88, stale=1.94, pool=-5.68, overlap=1):
    return {"day": day, "fresh": fresh, "stale": stale, "pool": pool,
            "overlap": overlap}


class TopCodesTest(unittest.TestCase):
    def test_sorts_by_score_desc(self):
        scores = {"a": 0.2, "b": 0.9, "c": 0.5}
        self.assertEqual(st.top_codes(scores, 3), ["b", "c", "a"])

    def test_ties_break_by_code_ascending(self):
        # 同分必须给出确定顺序，否则两次运行的日志没法逐字节比对
        scores = {"600002": 0.5, "600001": 0.5, "600003": 0.5}
        self.assertEqual(st.top_codes(scores, 3), ["600001", "600002", "600003"])

    def test_drops_garbage_scores(self):
        scores = {"a": None, "b": float("nan"), "c": float("inf"),
                  "d": True, "e": "abc", "f": 0.3}
        self.assertEqual(st.top_codes(scores, 5), ["f"])

    def test_numeric_strings_are_accepted(self):
        self.assertEqual(st.top_codes({"a": "0.4", "b": 0.2}, 2), ["a", "b"])

    def test_k_bounds(self):
        scores = {"a": 0.1, "b": 0.2}
        self.assertEqual(st.top_codes(scores, 0), [])
        self.assertEqual(st.top_codes(scores, -3), [])
        self.assertEqual(st.top_codes(scores, 10), ["b", "a"])

    def test_non_mapping_returns_empty(self):
        for bad in (None, [], "abc", 3):
            with self.subTest(bad=bad):
                self.assertEqual(st.top_codes(bad, 3), [])


class MeanTest(unittest.TestCase):
    def test_ignores_missing_and_garbage(self):
        self.assertAlmostEqual(st.mean([1.0, None, 3.0, float("nan"), True]), 2.0)

    def test_all_invalid_is_none(self):
        self.assertIsNone(st.mean([None, "x", float("inf")]))
        self.assertIsNone(st.mean([]))
        self.assertIsNone(st.mean(None))


class StalenessSummarizeTest(unittest.TestCase):
    def test_excess_and_decay(self):
        rows = [_row(fresh=-3.0, stale=-1.0, pool=-4.0),
                _row(day="2026-11-14", fresh=1.0, stale=3.0, pool=0.0)]
        summary = st.summarize(rows)
        self.assertEqual(summary["days"], 2)
        self.assertEqual(summary["usable"], 2)
        self.assertAlmostEqual(summary["fresh_mean"], -1.0)
        self.assertAlmostEqual(summary["stale_mean"], 1.0)
        self.assertAlmostEqual(summary["pool_mean"], -2.0)
        self.assertAlmostEqual(summary["fresh_excess"], 1.0)
        self.assertAlmostEqual(summary["stale_excess"], 3.0)
        self.assertAlmostEqual(summary["decay"], -2.0)
        self.assertAlmostEqual(summary["overlap_mean"], 1.0)

    def test_missing_pool_makes_excess_none_but_keeps_means(self):
        summary = st.summarize([_row(pool=None)])
        self.assertAlmostEqual(summary["fresh_mean"], -1.88)
        self.assertIsNone(summary["pool_mean"])
        self.assertIsNone(summary["fresh_excess"])

    def test_lag_zero_rows_have_no_stale(self):
        rows = [{"day": "2026-11-13", "fresh": 1.0, "stale": None,
                 "pool": -1.0, "overlap": None}]
        summary = st.summarize(rows)
        self.assertIsNone(summary["stale_mean"])
        self.assertIsNone(summary["decay"])
        self.assertAlmostEqual(summary["fresh_excess"], 2.0)

    def test_empty_rows(self):
        summary = st.summarize([])
        self.assertEqual(summary["days"], 0)
        self.assertEqual(summary["usable"], 0)
        self.assertIsNone(summary["fresh_mean"])

    def test_key_order_is_fixed(self):
        self.assertEqual(tuple(st.summarize([])), st.SUMMARY_KEYS)


class FormatReportTest(unittest.TestCase):
    def test_contains_params_and_summary(self):
        text = st.format_report(
            [_row()],
            {"end": "2026-11-24", "days": 1, "lag": 5, "horizon": 5, "k": 5,
             "codes_file": "pool.txt"},
        )
        self.assertIn("参数：end=2026-11-24", text)
        self.assertIn("codes=pool.txt", text)
        self.assertIn("汇总：天数 1（可用 1）", text)
        self.assertIn("超额 +3.80", text)      # -1.88 - (-5.68)
        self.assertIn("decay（fresh − stale）-3.82", text)

    def test_none_values_render_as_none(self):
        text = st.format_report([{"day": "2026-11-13", "fresh": None,
                                  "stale": None, "pool": None,
                                  "overlap": None}], {})
        self.assertIn("None", text)
        self.assertNotIn("nan", text.lower())

    def test_empty_rows_message(self):
        self.assertIn("没有可用的测量日", st.format_report([], {"end": "2026-11-24"}))

    def test_lines_fit_100_columns(self):
        text = st.format_report([_row()], {"end": "2026-11-24", "days": 20,
                                           "lag": 5, "horizon": 5, "k": 5})
        for line in text.splitlines():
            self.assertLessEqual(len(line), 100, line)

    def test_deterministic(self):
        rows = [_row(), _row(day="2026-11-14", fresh=0.5, stale=None)]
        self.assertEqual(st.format_report(rows, {"k": 5}),
                         st.format_report(rows, {"k": 5}))


if __name__ == "__main__":
    unittest.main()
