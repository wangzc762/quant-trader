"""调度时刻的「唯一真相」回归测试。

起因（2026-10-21 巡检）：`pre_market_real` 实际已于 08:50 触发，但
`schedule_hint` 还写着 "09:00 交易日" —— 日志、任务中心、日报都在用这个 hint，
运维看到的就是错的时刻。同时发现 `backend/scheduler.py::start()`（老的
APScheduler 写法）仍然存在且读 `config.yaml` 的 `schedule.pre_market`（08:45），
一旦有人在 `SCHEDULER_ENABLED=true` 的进程里跑 `backend.main`，就会和
`backend/scheduler_service` 的任务注册表形成两套调度 —— 而且 sim/real 被排在
同一分钟，直接丢掉「实盘盘前提前到 08:50 避开 09:00 行情翻转」的结论。

所以这里钉住三件事：
1. 每个任务的 `schedule_hint` 与 `DEFAULT_SCHEDULE` 一致；
2. 老的 `scheduler.start()` 不再存在，`main.py` 也不再调用它；
3. `config.yaml` 里展示用的时刻与注册表一致（避免又出现两个真相）。
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

from backend import job_defs
from backend.schedule_spec import DEFAULT_SCHEDULE

REPO_ROOT = Path(__file__).resolve().parents[2]
HINT_RE = re.compile(r"^(\d{1,2}):(\d{2})\b")


class HintMatchesScheduleTest(unittest.TestCase):
    """hint 是给人看的时刻，必须和实际 cron 一致。"""

    @classmethod
    def setUpClass(cls):
        job_defs.register_all()

    def test_every_hhmm_hint_matches_registry(self):
        from backend.jobs import all_jobs

        checked = []
        for job in all_jobs():
            m = HINT_RE.match(job.schedule_hint or "")
            if not m:
                continue        # 区间/特殊描述（盘中每 5 分钟、当月首个交易日）不参与比对
            spec = DEFAULT_SCHEDULE.get(job.job_id)
            if spec is None:
                continue        # 不按固定时刻排的任务
            checked.append(job.job_id)
            self.assertEqual(
                (int(m.group(1)), int(m.group(2))),
                (int(spec["hour"]), int(spec["minute"])),
                f"{job.job_id} 的 schedule_hint={job.schedule_hint!r} 与 "
                f"DEFAULT_SCHEDULE={spec['hour']:02d}:{spec['minute']:02d} 不一致",
            )
        self.assertGreaterEqual(len(checked), 8, f"只比对了 {checked}，样本太少")

    def test_pre_market_real_is_0850(self):
        from backend.jobs import get_job

        job = get_job("pre_market_real")
        self.assertTrue(job.schedule_hint.startswith("08:50"), job.schedule_hint)
        self.assertEqual(
            (DEFAULT_SCHEDULE["pre_market_real"]["hour"],
             DEFAULT_SCHEDULE["pre_market_real"]["minute"]),
            (8, 50),
        )

    def test_pre_market_sim_and_real_are_not_the_same_minute(self):
        sim, real = DEFAULT_SCHEDULE["pre_market_sim"], DEFAULT_SCHEDULE["pre_market_real"]
        self.assertNotEqual((sim["hour"], sim["minute"]), (real["hour"], real["minute"]),
                            "sim 与 real 排在同一分钟会丢开 08:50 的避让余量")


class LegacySchedulerRemovedTest(unittest.TestCase):
    """老 APScheduler 路径已删除，不能再被悄悄用起来。"""

    def test_start_function_gone(self):
        import backend.scheduler as scheduler

        self.assertFalse(hasattr(scheduler, "start"),
                         "backend.scheduler.start 应已删除（调度只归 scheduler_service）")

    def test_main_does_not_call_legacy_start(self):
        src = (REPO_ROOT / "backend" / "main.py").read_text(encoding="utf-8")
        self.assertNotIn("scheduler.start()", src)

    def test_scheduler_module_no_longer_reads_config_schedule(self):
        src = (REPO_ROOT / "backend" / "scheduler.py").read_text(encoding="utf-8")
        self.assertNotIn('cfg["schedule"]', src)


class ConfigScheduleIsTruthfulTest(unittest.TestCase):
    """config.yaml 里的展示值必须与注册表一致。"""

    def setUp(self):
        import yaml

        data = yaml.safe_load((REPO_ROOT / "config.yaml").read_text(encoding="utf-8"))
        self.schedule = data.get("schedule") or {}

    def _fmt(self, job_id: str) -> str:
        spec = DEFAULT_SCHEDULE[job_id]
        return f"{int(spec['hour']):02d}:{int(spec['minute']):02d}"

    def test_pre_market_values_match(self):
        self.assertEqual(self.schedule.get("pre_market"), self._fmt("pre_market_sim"))
        self.assertEqual(self.schedule.get("pre_market_real"), self._fmt("pre_market_real"))

    def test_post_market_matches_core(self):
        self.assertEqual(self.schedule.get("post_market"), self._fmt("post_market_core"))


if __name__ == "__main__":
    unittest.main()
