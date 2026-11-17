"""净值覆盖率告警（第 23 轮）：补「每段只缺 1 天」的隔天落库形状。

缺口规则按「连续段 >= 2 天」判，隔天写一次时每段都只有 1 天，永远不响；
覆盖率按总量判，正好抓住这一类。这里钉住阈值、样本下限、文案与并入顺序。
"""

import datetime as dt
import unittest

from backend.scripts import audit_production as ap

CAL = [f"2026-11-{d:02d}" for d in (2, 3, 4, 5, 6, 9, 10, 11, 12, 13,
                                    16, 17, 18, 19, 20)]


def _rows(days, start=None):
    """按交易日历取前 ``days`` 个交易日造记录（默认从 CAL 首个交易日开始）。

    ``start`` 给了就跳过日历里早于它的日子 —— 「上线日晚于窗口起点」的形状。
    """
    picked = [d for d in CAL if start is None or d >= start]
    return [{"record_date": d, "total_assets": 5582.36} for d in picked[:days]]


class CoverageStatsTest(unittest.TestCase):
    def test_full_series_is_ratio_one(self):
        stats = ap.equity_coverage(_rows(15), CAL)
        self.assertEqual(stats, {"recorded": 15, "expected": 15, "ratio": 1.0})

    def test_alternating_days_half(self):
        days = ["2026-11-02", "2026-11-04", "2026-11-06", "2026-11-10",
                "2026-11-12", "2026-11-16", "2026-11-18", "2026-11-20"]
        stats = ap.equity_coverage([{"record_date": d} for d in days], CAL)
        self.assertEqual(stats["recorded"], 8)
        self.assertEqual(stats["expected"], 15)
        self.assertAlmostEqual(stats["ratio"], 8 / 15)

    def test_empty_inputs(self):
        self.assertEqual(ap.equity_coverage([], CAL), {})
        self.assertEqual(ap.equity_coverage(_rows(3), []), {})
        self.assertEqual(ap.equity_coverage([], []), {})

    def test_calendar_before_first_row_is_ignored(self):
        stats = ap.equity_coverage(_rows(2, start="2026-11-19"), CAL)
        self.assertEqual(stats["expected"], 2)
        self.assertEqual(stats["ratio"], 1.0)

    def test_non_trading_records_do_not_inflate(self):
        rows = [{"record_date": "2026-11-07"}, {"record_date": "2026-11-02"}]
        stats = ap.equity_coverage(rows, CAL)
        self.assertEqual(stats["recorded"], 1)
        self.assertEqual(stats["expected"], 15)

    def test_bad_rows_are_skipped(self):
        rows = [{"record_date": "bad"}, {"total_assets": 1.0}, ("x", 1),
                {"record_date": dt.date(2026, 11, 3)}]
        stats = ap.equity_coverage(rows, CAL)
        self.assertEqual(stats["recorded"], 1)

    def test_exception_is_swallowed(self):
        self.assertEqual(ap.equity_coverage(_rows(3), object()), {})


class CoverageWarningTest(unittest.TestCase):
    def test_full_series_no_warning(self):
        self.assertEqual(ap.equity_coverage_warnings(_rows(15), CAL), [])

    def test_alternating_days_warns_once(self):
        days = ["2026-11-02", "2026-11-04", "2026-11-06", "2026-11-10",
                "2026-11-12", "2026-11-16", "2026-11-18", "2026-11-20"]
        out = ap.equity_coverage_warnings([{"record_date": d} for d in days], CAL)
        self.assertEqual(out, ["净值只记录了 8/15 个交易日（覆盖率 53%）"])

    def test_small_sample_is_silent(self):
        # 只有 3 个期望日，即使缺 1 天（67%）也不报：序列还没长出来
        cal = ["2026-11-02", "2026-11-03", "2026-11-04"]
        rows = [{"record_date": "2026-11-02"}, {"record_date": "2026-11-03"}]
        self.assertEqual(ap.equity_coverage_warnings(rows, cal), [])

    def test_threshold_is_configurable(self):
        rows = [{"record_date": d} for d in CAL[:14]]
        self.assertEqual(ap.equity_coverage_warnings(rows, CAL, min_ratio=0.5), [])
        self.assertEqual(len(ap.equity_coverage_warnings(rows, CAL, min_ratio=0.99)), 1)

    def test_bad_threshold_falls_back_to_default(self):
        rows = [{"record_date": d} for d in CAL[:14]]
        for bad in (None, "0.5", True, 0, -1, 2.0, float("nan")):
            self.assertEqual(
                ap.equity_coverage_warnings(rows, CAL, min_ratio=bad),
                ap.equity_coverage_warnings(rows, CAL),
                msg=f"min_ratio={bad!r}")

    def test_no_calendar_no_warning(self):
        self.assertEqual(ap.equity_coverage_warnings(_rows(15), None), [])
        self.assertEqual(ap.equity_coverage_warnings(_rows(15), []), [])

    def test_empty_rows_no_warning(self):
        self.assertEqual(ap.equity_coverage_warnings([], CAL), [])


class CollectOrderTest(unittest.TestCase):
    def test_coverage_sits_after_gap_and_before_equity(self):
        drop = {"2026-11-03", "2026-11-04", "2026-11-09", "2026-11-10"}
        rows = [{"record_date": d} for d in CAL[:14] if d not in drop]
        report = {"warnings": ["既有"]}
        out = ap.collect_warnings(report=report, shadow_reports=(),
                                  equity_rows=rows, trading_dates=CAL,
                                  today="2026-11-20")
        self.assertEqual(out[0], "既有")
        gap = [i for i, w in enumerate(out) if "缺口" in w]
        cov = [i for i, w in enumerate(out) if "覆盖率" in w]
        self.assertTrue(gap, out)
        self.assertTrue(cov, out)
        self.assertLess(gap[0], cov[0])

    def test_without_calendar_is_unchanged(self):
        rows = [{"record_date": d} for d in CAL]
        self.assertEqual(
            ap.collect_warnings(report={}, shadow_reports=(), equity_rows=rows,
                                today="2026-11-20"),
            ap.collect_warnings(report={}, shadow_reports=(), equity_rows=rows,
                                trading_dates=None, today="2026-11-20"))
        self.assertEqual(ap.collect_warnings(report={}, equity_rows=rows,
                                             today="2026-11-20"), [])


if __name__ == "__main__":
    unittest.main()
