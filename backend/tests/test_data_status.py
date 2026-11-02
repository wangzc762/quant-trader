"""盘前「有没有数据可用」的一句话口径。

背景（2026-11-02）：`pre_market_real` 只在 08:50 跑一次，失败后首页仍显示昨天的
候选与信号，用户只能看到「今天没信号」，看不出是「没跑」「跑失败了」还是
「今天不是交易日」。这里把三种情况归一成 `data_status` 与一句原因。
"""
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from backend.api import scheduler_routes as sr

SHANGHAI = timezone(timedelta(hours=8))


def _run(status, *, started_at=None, summary=None, job_id="pre_market_real"):
    return {"run_id": "r1", "job_id": job_id, "status": status,
            "started_at": started_at or datetime.now(SHANGHAI).isoformat(),
            "summary": summary or {}}


def _payload(runs_by_job, *, trading=True):
    def fake_list_runs(job_id=None, limit=10, **kw):
        return runs_by_job.get(job_id) or []

    with mock.patch.object(sr.st, "list_runs", side_effect=fake_list_runs), \
         mock.patch("backend.engine.trade_calendar.is_trading_day",
                    return_value=trading):
        return sr._data_status_payload()


class DataStatusTest(unittest.TestCase):
    def test_nothing_ran_on_trading_day(self):
        out = _payload({})
        self.assertEqual(out["data_status"], "待运行")
        self.assertIn("08:50", out["reason"])

    def test_failed_premarket_says_failed_and_retry(self):
        out = _payload({"pre_market_real": [_run("failed", summary={"reason": "取数失败"})],
                        "screening_real": [_run("succeeded", summary={"candidate_count": 15})]})
        self.assertEqual(out["data_status"], "failed")
        self.assertIn("自动重试", out["reason"])

    def test_succeeded_with_counts(self):
        out = _payload({
            "pre_market_real": [_run("succeeded", summary={"analyzed_count": 15,
                                                           "signals_count": 15})],
            "screening_real": [_run("succeeded", summary={"candidate_count": 15})],
        })
        self.assertEqual(out["data_status"], "ok")
        self.assertIn("已分析 15", out["reason"])

    def test_counts_from_stage_detail(self):
        summary = {"stages": {"analysis": {"status": "succeeded",
                                           "detail": {"analyzed": 15, "signals": 15}}}}
        out = _payload({"pre_market_real": [_run("succeeded", summary=summary)]})
        self.assertEqual(out["pre_market"]["counts"]["analyzed"], 15)
        self.assertIn("已分析 15", out["reason"])
        self.assertIn("出信号 15", out["reason"])

    def test_non_trading_day(self):
        out = _payload({}, trading=False)
        self.assertEqual(out["data_status"], "no_trading_day")
        self.assertIn("交易日", out["reason"])

    def test_old_run_counts_as_stale(self):
        old = (datetime.now(SHANGHAI) - timedelta(days=1)).isoformat()
        out = _payload({"pre_market_real": [_run("succeeded", started_at=old)]})
        self.assertEqual(out["data_status"], "过期")
        self.assertIn("今天还没跑", out["reason"])

    def test_skipped_is_no_job_day(self):
        out = _payload({"pre_market_real": [_run("skipped", summary={"reason": "未到调度时间"})]})
        self.assertEqual(out["data_status"], "no_job_day")

    def test_freshness_uses_fallback_when_no_preflight(self):
        with mock.patch.object(sr.st, "list_runs", return_value=[]), \
             mock.patch("backend.engine.trade_calendar.is_trading_day",
                        return_value=True):
            out = sr.data_freshness()
        self.assertFalse(out["available"])
        self.assertTrue(out["fallback_reason"])
        self.assertIn("08:50", out["fallback_reason"])


if __name__ == "__main__":
    unittest.main()
