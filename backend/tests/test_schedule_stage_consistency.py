"""日报「必需阶段」与调度器实际排期的交叉校验。

`_EXPECTED_STAGE_TIMES` 曾两次漏掉真实任务（16:30 的 portfolio_review、
08:20 的 dependency_preflight），后果是那些阶段静默停摆时日报照样报
"完整"。这个测试把两张表钉在一起：日报要检查的阶段，必须是调度器里
真的排了期的任务。
"""

import unittest

from backend.jobs import get_job
from backend import job_defs
from backend.schedule_spec import DEFAULT_SCHEDULE
from backend.job_defs import _EXPECTED_STAGE_TIMES


class ExpectedStagesAreRealJobsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        job_defs.register_all()

    def test_every_expected_stage_is_a_registered_job(self):
        missing = [job_id for job_id in _EXPECTED_STAGE_TIMES
                   if get_job(job_id) is None]
        self.assertEqual(
            missing, [],
            f"日报在等这些阶段，但它们不是已注册任务: {missing}")

    def test_every_expected_stage_has_a_schedule(self):
        unscheduled = [job_id for job_id in _EXPECTED_STAGE_TIMES
                       if job_id not in DEFAULT_SCHEDULE]
        self.assertEqual(
            unscheduled, [],
            f"日报在等这些阶段，但调度器没有排期（永远不会跑）: {unscheduled}")

    def test_paused_jobs_are_not_silently_expected(self):
        """被有意暂停的任务不进日报，否则日报永远 partial。"""
        from backend.schedule_spec import DEFAULT_PAUSED_JOBS
        both = [job_id for job_id in _EXPECTED_STAGE_TIMES
                if job_id in set(DEFAULT_PAUSED_JOBS)]
        self.assertEqual(
            both, [],
            f"这些任务已暂停，不该再被日报期望: {both}")


if __name__ == "__main__":
    unittest.main()
