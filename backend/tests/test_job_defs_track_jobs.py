"""推荐留痕任务（07:50 追加 / 周六 09:10 重建）的接线测试。

盯三件事：

1. 两个任务**注册得上、排得对**（`get_job` 能取到、`schedule_hint` 与
   `DEFAULT_SCHEDULE` 一致、07:50 那个要求交易日）；
2. 任务体把 `track_job` 的返回值原样交给 `_stage`，`dry_run` 不打桩也能跑；
3. **`error` 键必须被翻成阶段失败** —— 否则「Mongo 连不上」会被记成
   succeeded，正是 `_self_reported_failure` 里写的假成功事故形状。
"""
from __future__ import annotations

import unittest
from unittest import mock

from backend import job_defs
from backend.schedule_spec import DEFAULT_SCHEDULE


def _fake_track_job(**overrides):
    """只有 ``run_append`` / ``run_rebuild`` 的假模块。"""
    module = mock.MagicMock()
    module.run_append.return_value = {"start": "2026-11-13", "end": "2026-11-18",
                                      "docs": 3, "rows": 40, "per_doc": [],
                                      "written": 12, "mode": "append"}
    module.run_rebuild.return_value = {"start": "2026-08-01", "end": "2026-11-18",
                                       "docs": 60, "rows": 800, "per_doc": [],
                                       "added": 5, "updated": 700, "kept": 95,
                                       "dropped": 0, "total": 800,
                                       "mode": "rebuild"}
    for key, value in overrides.items():
        setattr(module, key, value)
    return module


class TrackJobsRegisteredTest(unittest.TestCase):
    """任务表里得真有这两个任务，而且时刻与 DEFAULT_SCHEDULE 对齐。"""

    def setUp(self):
        job_defs.register_all()

    def test_track_job_is_registered_before_the_market(self):
        from backend.jobs import get_job

        job = get_job("recommendation_track")
        self.assertIsNotNone(job)
        self.assertTrue(job.schedule_hint.startswith("07:50"), job.schedule_hint)
        self.assertTrue(job.requires_trading_day)
        self.assertFalse(job.read_only)
        spec = DEFAULT_SCHEDULE["recommendation_track"]
        self.assertEqual((spec["hour"], spec["minute"]), (7, 50))
        # 必须晚于 07:30 的 calendar_refresh：早于它，上一交易日的数据还没补齐。
        refresh = DEFAULT_SCHEDULE["calendar_refresh"]
        self.assertGreater((spec["hour"], spec["minute"]),
                           (refresh["hour"], refresh["minute"]))

    def test_rebuild_is_weekly_on_saturday(self):
        from backend.jobs import get_job

        job = get_job("recommendation_rebuild")
        self.assertIsNotNone(job)
        self.assertIn("09:10", job.schedule_hint)
        spec = DEFAULT_SCHEDULE["recommendation_rebuild"]
        self.assertEqual((spec["hour"], spec["minute"]), (9, 10))
        self.assertEqual(spec["days"], "sat")


class TrackJobsBodyTest(unittest.TestCase):
    """任务体：透传结果、dry_run 不触发、error 记成失败。"""

    def test_append_body_passes_result_through(self):
        fake = _fake_track_job()
        with mock.patch.dict("sys.modules",
                             {"backend.engine.track_job": fake}):
            result = job_defs._job_recommendation_track({"dry_run": False})
        stage = result.summary["stages"]["recommendation_track"]
        self.assertEqual(stage["status"], "succeeded")
        self.assertEqual(stage["detail"]["written"], 12)
        fake.run_append.assert_called_once_with()

    def test_rebuild_body_passes_result_through(self):
        fake = _fake_track_job()
        with mock.patch.dict("sys.modules",
                             {"backend.engine.track_job": fake}):
            result = job_defs._job_recommendation_rebuild({"dry_run": False})
        stage = result.summary["stages"]["recommendation_rebuild"]
        self.assertEqual(stage["status"], "succeeded")
        self.assertEqual(stage["detail"]["total"], 800)

    def test_dry_run_does_not_touch_track_job(self):
        fake = _fake_track_job()
        with mock.patch.dict("sys.modules",
                             {"backend.engine.track_job": fake}):
            result = job_defs._job_recommendation_track({"dry_run": True})
        stage = result.summary["stages"]["recommendation_track"]
        self.assertEqual(stage["status"], "dry_run")
        fake.run_append.assert_not_called()

    def test_reported_error_becomes_failed_stage(self):
        """track_job 用 error 键报错 → 阶段必须 failed，而不是 succeeded。"""
        broken = _fake_track_job()
        broken.run_append.return_value = {
            "start": "2026-11-13", "end": "2026-11-18", "docs": 0,
            "rows": 0, "per_doc": [], "written": 0, "mode": "append",
            "error": "ServerSelectionTimeoutError: mongo down",
        }
        with mock.patch.dict("sys.modules",
                             {"backend.engine.track_job": broken}):
            result = job_defs._job_recommendation_track({"dry_run": False})
        stage = result.summary["stages"]["recommendation_track"]
        self.assertEqual(stage["status"], "failed")
        self.assertIn("mongo down", stage["error"])

    def test_non_critical_failure_only_degrades_to_partial(self):
        """非 critical：单阶段失败不该让整班岗 failed，只退到 partial。"""
        broken = _fake_track_job()
        broken.run_append.return_value = {"written": 0, "error": "boom"}
        with mock.patch.dict("sys.modules",
                             {"backend.engine.track_job": broken}):
            result = job_defs._job_recommendation_track({"dry_run": False})
        self.assertEqual(result.status, "partial")


if __name__ == "__main__":
    unittest.main()
