"""盘前任务的配置开关必须真的生效。

事故背景：设置页有「盘前自动执行 / 仅手动触发」两个开关，写的是
`sim.auto_analyze` / `sim.auto_screen`（real 同构），但调度侧一直用
`run_pre_market(mode, manual=True, fast=...)` 调用 —— `manual` 的语义恰恰是
「忽略 auto_analyze/auto_screen 开关」。结果：

- `sim.auto_analyze=false` 摆了一个多月，每天 08:40 照跑照发邮件；
- 界面上的两个开关从来没有生效过（用户以为关了，其实没关）。

现在调度侧传 `manual=False`，开关说了算；「配置关掉了分析」这种运行会被
记成 `skipped`，而不是一次什么都没做的 `succeeded`。
"""
import sys
import unittest
from unittest import mock

from backend import job_defs
from backend.job_defs import _pre_market_common, _stage


def _fake_ws():
    """把 backend.ws 换成桩模块：本地环境没装 fastapi，容器里有。

    被测代码只用到 broadcast(...) 这一个副作用，换成 MagicMock 不影响断言。
    """
    return mock.patch.dict(sys.modules, {"backend.ws": mock.MagicMock()})


def _cfg(sim=None, real=None):
    return {"sim": sim or {}, "real": real or {}, "screening": {}, "risk": {}}


class ScheduledRunHonoursConfigTest(unittest.TestCase):

    def test_scheduled_run_is_not_manual(self):
        """调度侧必须传 manual=False，否则开关永远是摆设。"""
        seen = {}

        def fake_run(mode, manual=False, fast=False):
            seen.update(mode=mode, manual=manual, fast=fast)
            return {"skipped": False, "analyzed": 0}

        with mock.patch("backend.scheduler.run_pre_market", side_effect=fake_run), \
                mock.patch("backend.jobs.calendar_trusted", return_value=True):
            job_defs._pre_market_common({"fast": False}, "sim")
        self.assertIs(seen.get("manual"), False)

    def test_config_off_skips_instead_of_succeeding(self):
        with mock.patch("backend.scheduler.run_pre_market",
                        return_value={"skipped": True,
                                      "reason": "配置未开启自动分析（sim.auto_analyze=false）"}), \
                mock.patch("backend.jobs.calendar_trusted", return_value=True):
            result = _pre_market_common({"fast": False}, "sim")
        self.assertEqual(result.status, "skipped")
        self.assertIn("auto_analyze", result.summary["reason"])
        self.assertEqual(result.summary["stages"]["analysis"]["status"], "skipped")
        self.assertTrue(result.warnings)

    def test_manual_run_still_ignores_config(self):
        """手动触发（立即分析按钮）仍然要绕过开关。"""
        with mock.patch("backend.scheduler.get_config",
                        return_value=_cfg(sim={"auto_analyze": False})), \
                mock.patch("backend.scheduler.is_trading_day", return_value=True), \
                mock.patch("backend.config.get_watch_codes",
                           return_value=["600519"]), \
                mock.patch("backend.engine.progress.start_task", return_value=None), \
                _fake_ws():
            out = __import__("backend.scheduler", fromlist=["x"])._run_pre_market_impl(
                "sim", manual=True)
        # 配置门没拦住（否则 reason 会写 auto_analyze），停在「同模式任务在运行」
        self.assertEqual(out.get("reason"), "同模式任务已在运行")

    def test_config_off_returns_skip_reason(self):
        from backend import scheduler
        with mock.patch.object(scheduler, "get_config",
                               return_value=_cfg(sim={"auto_analyze": False})), \
                mock.patch.object(scheduler, "is_trading_day", return_value=True), \
                mock.patch("backend.engine.progress.start_task", return_value="task-1"), \
                _fake_ws():
            out = scheduler._run_pre_market_impl("sim", manual=False)
        self.assertTrue(out.get("skipped"))
        self.assertIn("auto_analyze", out.get("reason", ""))


class StageSkipTest(unittest.TestCase):

    def test_stage_records_skipped(self):
        stages = {}
        ok, detail = _stage(stages, "analysis",
                            lambda: {"skipped": True, "reason": "非交易日"},
                            critical=True)
        self.assertTrue(ok)
        self.assertEqual(stages["analysis"]["status"], "skipped")
        self.assertEqual(stages["analysis"]["reason"], "非交易日")
        self.assertEqual(detail["reason"], "非交易日")

    def test_skipped_is_not_a_failure(self):
        stages = {}
        _stage(stages, "analysis", lambda: {"skipped": True, "reason": "x"},
               critical=True)
        self.assertEqual(job_defs._overall(stages), "succeeded")

    def test_empty_dict_is_still_success(self):
        """没有 skipped 标记的普通 dict 不能被误判成跳过。"""
        stages = {}
        _stage(stages, "analysis", lambda: {"ok": True, "n": 3}, critical=True)
        self.assertEqual(stages["analysis"]["status"], "succeeded")


if __name__ == "__main__":
    unittest.main(verbosity=2)
