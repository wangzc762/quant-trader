"""盘前/选股失败后的自动补跑判定。

背景（2026-11-02）：`pre_market_real` 只在 08:50 跑一次，失败当天就没有候选、
没有信号；调度器此前只把失败写进台账，没有任何兜底。这里锁住三条规则：
非交易日不补、只有真失败才补、同一天只补一次。
"""
import unittest

from backend.scheduler_service import SchedulerService


def _svc():
    # 不 start：只测判定与排期，不启动 APScheduler 的线程
    return SchedulerService(owner_id="test")


class ShouldRetryTest(unittest.TestCase):
    def test_failed_premarket_is_retried(self):
        svc = _svc()
        self.assertTrue(svc._should_retry("pre_market_real", {"status": "failed"}))

    def test_succeeded_is_not_retried(self):
        svc = _svc()
        self.assertFalse(svc._should_retry("pre_market_real", {"status": "succeeded"}))

    def test_stale_occurrence_skip_is_not_retried(self):
        svc = _svc()
        result = {"status": "skipped", "summary": {"reason": "非交易日"}}
        self.assertFalse(svc._should_retry("pre_market_real", result))

    def test_non_trading_day_error_is_not_retried(self):
        svc = _svc()
        result = {"status": "failed", "error": "非交易日，跳过"}
        self.assertFalse(svc._should_retry("pre_market_real", result))

    def test_only_one_retry_per_day(self):
        svc = _svc()
        svc._retried.add("pre_market_real")
        self.assertFalse(svc._should_retry("pre_market_real", {"status": "failed"}))

    def test_unrelated_job_is_not_retried(self):
        svc = _svc()
        self.assertFalse(svc._should_retry("daily_report", {"status": "failed"}))

    def test_schedule_retry_registers_one_shot_job(self):
        svc = _svc()
        svc._schedule_retry("pre_market_real")
        job = svc.scheduler.get_job("pre_market_real:retry")
        self.assertIsNotNone(job)
        self.assertIn("pre_market_real", svc._retried)
        # 重复安排不会堆出第二个
        svc._schedule_retry("pre_market_real")
        self.assertEqual(
            len([j for j in svc.scheduler.get_jobs() if j.id == "pre_market_real:retry"]), 1)


if __name__ == "__main__":
    unittest.main()
