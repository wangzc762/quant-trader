"""日报要把「数据缺口」当成一等字段，而不是只汇总任务状态。

2026-10-26 实测：15:25 的 post_market_data 里 bar_warmup 有 367 只 stalled、
metrics 每天只剩 2 行，台账记一条 partial 就过去了 —— 日报只看任务状态，
这些数字从来没人看见。
"""
import json
import unittest
from datetime import datetime
from unittest import mock

from backend import job_defs


def _run(summary: dict, job_id="post_market_data", status="partial") -> dict:
    today = datetime.now(job_defs.SHANGHAI).date().isoformat()
    return {"job_id": job_id, "status": status,
            "started_at": f"{today}T15:25:00+08:00",
            "summary_json": json.dumps(summary, ensure_ascii=False)}


class StageDetailTest(unittest.TestCase):
    def test_detail_is_unpacked_from_json_string(self):
        run = _run({"stages": {"metrics": {
            "status": "succeeded",
            "detail": json.dumps({"date": "2026-10-23"})}}})
        self.assertEqual(job_defs._run_stage_detail(run, "metrics")["date"], "2026-10-23")

    def test_missing_stage_returns_empty(self):
        self.assertEqual(job_defs._run_stage_detail(_run({"stages": {}}), "chip"), {})
        self.assertEqual(job_defs._run_stage_detail(None, "chip"), {})


class DataQualityTest(unittest.TestCase):
    def test_bar_failure_becomes_a_warning(self):
        run = _run({"stages": {"bar_warmup": {"status": "failed", "detail": {
            "failed": 2, "pending": 0, "stalled": 0, "newest": "2026-10-23"}}}})
        quality, warnings = job_defs._data_quality_from_run(run)
        self.assertEqual(quality["bars"]["failed"], 2)
        self.assertTrue(any("日线未补齐 2 只" in w for w in warnings))

    def test_failed_codes_are_decoded_from_string(self):
        run = _run({"stages": {"bar_warmup": {"status": "failed", "detail": {
            "failed": 2, "stalled": 122,
            "failed_codes": '["600519(停在 2026-10-23)", "000858(停在 2026-10-23)"]'}}}})
        quality, _ = job_defs._data_quality_from_run(run)
        self.assertEqual(len(quality["bars"]["failed_codes"]), 2)
        self.assertIn("600519", quality["bars"]["failed_codes"][0])

    def test_metrics_coverage_shortfall_becomes_a_warning(self):
        cov = json.dumps({"fund_flow": {"stored": 1, "expected": 3}})
        run = _run({"stages": {"metrics": {"status": "succeeded",
                                           "detail": {"date": "2026-10-23",
                                                      "coverage": cov}}}})
        quality, warnings = job_defs._data_quality_from_run(run)
        self.assertEqual(quality["metrics"]["coverage"]["fund_flow"]["stored"], 1)
        self.assertTrue(any("fund_flow 指标覆盖 1/3" in w for w in warnings))

    def test_healthy_run_has_no_warnings(self):
        run = _run({"stages": {
            "bar_warmup": {"status": "succeeded",
                           "detail": {"failed": 0, "pending": 0, "stalled": 0}},
            "metrics": {"status": "succeeded",
                        "detail": {"date": "2026-10-23",
                                   "coverage": {"fund_flow": {"stored": 62,
                                                              "expected": 62}}}},
            "chip": {"status": "succeeded", "detail": {"ok": True}},
        }}, status="succeeded")
        quality, warnings = job_defs._data_quality_from_run(run)
        self.assertEqual(warnings, [])
        self.assertEqual(quality["metrics"]["coverage"]["fund_flow"]["expected"], 62)


class DailyReportTest(unittest.TestCase):
    def _report(self, runs):
        with mock.patch("backend.scheduler_store.list_runs", return_value=runs), \
                mock.patch.object(job_defs, "_stage_due", return_value=False), \
                mock.patch.object(job_defs, "_safe_is_trading_day", return_value=True), \
                mock.patch.object(job_defs, "_streak_line_for_report", return_value=""), \
                mock.patch.object(job_defs, "_result_line_for_report", return_value=""), \
                mock.patch.object(job_defs, "_funnel_line_for_report", return_value=""), \
                mock.patch.object(job_defs, "_calendar_trusted", return_value=True):
            return job_defs._job_daily_report({})

    def test_report_carries_data_quality_and_partial_on_gap(self):
        run = _run({"stages": {"bar_warmup": {"status": "failed", "detail": {
            "failed": 2}}}})
        r = self._report([run])
        self.assertIn("data_quality", r.summary)
        self.assertEqual(r.summary["data_quality"]["bars"]["failed"], 2)
        self.assertTrue(any("日线未补齐" in w for w in r.warnings))
        self.assertEqual(r.status, "partial")

    def test_report_stays_succeeded_when_data_is_complete(self):
        run = _run({"stages": {"bar_warmup": {"status": "succeeded",
                                              "detail": {"failed": 0}}}},
                   status="succeeded")
        r = self._report([run])
        self.assertEqual(r.status, "succeeded")
        self.assertEqual(r.warnings, [])

    def test_report_exposes_quality_as_stages_for_ui(self):
        """任务中心展开日报时只看 summary.stages，缺口必须在这里露出来。"""
        run = _run({"stages": {
            "bar_warmup": {"status": "failed", "detail": {"failed": 2, "stalled": 122}},
            "metrics": {"status": "succeeded", "detail": {
                "date": "2026-10-23",
                "coverage": {"fund_flow": {"stored": 2, "expected": 62}}}},
        }})
        r = self._report([run])
        stages = r.summary["stages"]
        self.assertEqual(stages["bar_warmup"]["status"], "failed")
        self.assertIn("failed=2", stages["bar_warmup"]["error"])
        self.assertEqual(stages["metrics"]["status"], "failed")
        self.assertIn("覆盖不足", stages["metrics"]["error"])

    def test_stalled_bars_show_as_partial_stage_without_warning_blame(self):
        run = _run({"stages": {"bar_warmup": {"status": "succeeded",
                                              "detail": {"failed": 0, "stalled": 3}}}},
                   status="succeeded")
        r = self._report([run])
        self.assertEqual(r.summary["stages"]["bar_warmup"]["status"], "partial")
        self.assertEqual(r.status, "succeeded")


if __name__ == "__main__":
    unittest.main()
