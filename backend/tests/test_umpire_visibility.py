"""买入前的 ML 二次审查（裁判）缺位时必须可见。

裁判模型没训练/没加载时，`umpire.available` 为假，scheduler 直接跳过审查 ——
台账上一条「风控通过」的买入信号，看不出它到底过了两道审查还是一道。
"""

import unittest
from unittest import mock

from backend.engine import umpire


class UmpireReasonTest(unittest.TestCase):
    def test_missing_model_explains_itself(self):
        u = umpire.UmpireFilter()
        u._bundle = None
        with mock.patch.object(umpire, "MODEL_PATH", umpire.Path("data/__nope__.joblib")):
            self.assertFalse(u.available)
            self.assertIn("未训练", u.reason)

    def test_available_has_no_reason(self):
        u = umpire.UmpireFilter()
        u._bundle = {"n_samples": 40}
        self.assertEqual(u.reason, "")

    def test_load_error_is_carried(self):
        u = umpire.UmpireFilter()
        u._bundle = None
        u._load_error = "裁判模型加载失败：bad pickle"
        with mock.patch.object(umpire, "MODEL_PATH", umpire.Path("backend/__init__.py")):
            self.assertIn("bad pickle", u.reason)


class SchedulerRecordsUnavailableUmpireTest(unittest.TestCase):
    def test_scheduler_writes_unavailable_state(self):
        from pathlib import Path
        src = Path("backend/scheduler.py").read_text(encoding="utf-8")
        self.assertIn('"verdict": "unavailable"', src)
        self.assertIn('"umpire_unavailable"', src)

    def test_stage_warns_when_buy_bypassed_umpire(self):
        from backend import job_defs
        with mock.patch("backend.scheduler.run_pre_market",
                        return_value={"skipped": False, "analyzed": 2, "failed": 0,
                                      "signals": 2, "screened": False,
                                      "umpire_unavailable": 2}), \
                mock.patch("backend.jobs.calendar_trusted", return_value=True):
            res = job_defs._pre_market_common({"dry_run": False}, "sim")
        self.assertTrue(any("ML 裁判未生效" in w for w in res.warnings))
        self.assertEqual(res.summary["stages"]["umpire"]["status"], "skipped")

    def test_no_warning_when_umpire_worked(self):
        from backend import job_defs
        with mock.patch("backend.scheduler.run_pre_market",
                        return_value={"skipped": False, "analyzed": 2, "failed": 0,
                                      "signals": 2, "screened": False,
                                      "umpire_unavailable": 0}), \
                mock.patch("backend.jobs.calendar_trusted", return_value=True):
            res = job_defs._pre_market_common({"dry_run": False}, "sim")
        self.assertNotIn("umpire", res.summary["stages"])
        self.assertFalse(any("ML 裁判" in w for w in res.warnings))


if __name__ == "__main__":
    unittest.main()
