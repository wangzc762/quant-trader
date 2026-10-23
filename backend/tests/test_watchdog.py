"""看门狗（`backend/watchdog.py`）的判定与投递。

动机：2026-10 两次静默事故（选股零候选 5 个交易日、备份停跑 34 天）的共同点
都是「没有任何人在看该发生的事有没有发生」。进程内告警循环救不了自己，
所以要有宿主 cron 驱动的外部节拍检查。
"""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from backend import watchdog as wd

SHANGHAI = timezone(timedelta(hours=8))


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=SHANGHAI)


def _snap(at="2026-10-21T10:30:00", trading=True, health="ok",
          pre=None, intra=None, post=None) -> dict:
    hm = (int(at[11:13]), int(at[14:16]))
    return {
        "at": at,
        "trade_date": at[:10],
        "trading_day": trading,
        "health": health,
        "health_detail": "" if health == "ok" else "失败项：mysql",
        "pre_market": pre if pre is not None else {"status": None, "started_at": None},
        "intraday": intra if intra is not None else {"last_ok_at": None, "age_minutes": None},
        "post_market": post if post is not None else {
            j: {"status": None, "started_at": None} for j in wd.POST_MARKET_JOBS},
        "post_due": hm >= wd.POST_MARKET_DEADLINE,
    }


class _FakeStore:
    def __init__(self, runs=None):
        self.runs = runs or {}

    def list_runs(self, job_id=None, status=None, mode=None, limit=50, offset=0):
        return list(self.runs.get(job_id, []))[:limit]


class NonTradingDayTest(unittest.TestCase):
    def test_weekend_has_no_cadence_findings(self):
        findings = wd.evaluate(_snap(at="2026-10-24T10:30:00", trading=False))
        self.assertEqual(findings, [])

    def test_weekend_does_not_evaluate_cadence_keys(self):
        keys = wd.evaluated_keys(_snap(trading=False))
        self.assertIn(wd.KEY_HEALTH, keys)
        self.assertNotIn(wd.KEY_PRE_MISSING, keys)
        self.assertNotIn(wd.KEY_INTRADAY, keys)

    def test_health_still_checked_on_weekend(self):
        findings = wd.evaluate(_snap(at="2026-10-24T10:30:00", trading=False,
                                     health="unavailable"))
        self.assertEqual([f["key"] for f in findings], [wd.KEY_HEALTH])
        self.assertEqual(findings[0]["severity"], "critical")


class PreMarketTest(unittest.TestCase):
    def test_missing_run_after_deadline(self):
        findings = wd.evaluate(_snap(at="2026-10-21T09:50:00"))
        keys = [f["key"] for f in findings]
        self.assertIn(wd.KEY_PRE_MISSING, keys)
        detail = next(f["detail"] for f in findings if f["key"] == wd.KEY_PRE_MISSING)
        self.assertIn("pre_market_real", detail)

    def test_missing_run_before_deadline_is_not_reported(self):
        findings = wd.evaluate(_snap(at="2026-10-21T09:40:00"))
        self.assertNotIn(wd.KEY_PRE_MISSING, [f["key"] for f in findings])

    def test_failed_run_is_reported(self):
        pre = {"status": "failed", "started_at": "2026-10-21T08:50:00"}
        findings = wd.evaluate(_snap(pre=pre))
        keys = [f["key"] for f in findings]
        self.assertIn(wd.KEY_PRE_FAILED, keys)
        self.assertNotIn(wd.KEY_PRE_MISSING, keys)

    def test_successful_run_is_quiet(self):
        pre = {"status": "succeeded", "started_at": "2026-10-21T08:50:00"}
        findings = wd.evaluate(_snap(pre=pre))
        self.assertNotIn(wd.KEY_PRE_FAILED, [f["key"] for f in findings])
        self.assertNotIn(wd.KEY_PRE_MISSING, [f["key"] for f in findings])

    def test_ledger_error_is_reported_not_swallowed(self):
        findings = wd.evaluate(_snap(pre={"error": "database is locked"}))
        keys = [f["key"] for f in findings]
        self.assertIn(wd.KEY_PRE_MISSING, keys)
        detail = next(f["detail"] for f in findings if f["key"] == wd.KEY_PRE_MISSING)
        self.assertIn("database is locked", detail)


class IntradayTest(unittest.TestCase):
    def test_fresh_sync_is_quiet(self):
        findings = wd.evaluate(_snap(intra={"last_ok_at": "2026-10-21T10:25:00",
                                           "age_minutes": 5.0}))
        self.assertNotIn(wd.KEY_INTRADAY, [f["key"] for f in findings])

    def test_stale_sync_is_reported(self):
        findings = wd.evaluate(_snap(intra={"last_ok_at": "2026-10-21T09:40:00",
                                           "age_minutes": 50.0}))
        keys = [f["key"] for f in findings]
        self.assertIn(wd.KEY_INTRADAY, keys)

    def test_no_successful_sync_today_is_reported(self):
        findings = wd.evaluate(_snap(intra={"last_ok_at": None, "age_minutes": None}))
        self.assertIn(wd.KEY_INTRADAY, [f["key"] for f in findings])

    def test_lunch_break_is_not_judged(self):
        findings = wd.evaluate(_snap(at="2026-10-21T12:10:00"))
        self.assertNotIn(wd.KEY_INTRADAY, [f["key"] for f in findings])

    def test_after_close_is_not_judged(self):
        findings = wd.evaluate(_snap(at="2026-10-21T15:30:00"))
        self.assertNotIn(wd.KEY_INTRADAY, [f["key"] for f in findings])

    def test_afternoon_window_is_judged(self):
        findings = wd.evaluate(_snap(at="2026-10-21T14:30:00",
                                     intra={"last_ok_at": None, "age_minutes": None}))
        self.assertIn(wd.KEY_INTRADAY, [f["key"] for f in findings])


class HealthTest(unittest.TestCase):
    def test_degraded_is_warning(self):
        findings = wd.evaluate(_snap(health="degraded"))
        self.assertEqual(findings[0]["severity"], "warning")

    def test_unavailable_is_critical(self):
        findings = wd.evaluate(_snap(health="unavailable"))
        self.assertEqual(findings[0]["severity"], "critical")

    def test_ok_has_no_health_finding(self):
        findings = wd.evaluate(_snap(pre={"status": "succeeded"},
                                     intra={"age_minutes": 1.0}))
        self.assertEqual(findings, [])


class SnapshotTest(unittest.TestCase):
    def test_reads_today_runs_and_computes_age(self):
        store = _FakeStore({
            "pre_market_real": [{"status": "succeeded",
                                 "started_at": "2026-10-21T08:50:00",
                                 "finished_at": "2026-10-21T09:02:00"}],
            "intraday_sync_am": [{"status": "succeeded",
                                  "started_at": "2026-10-21T10:20:00",
                                  "finished_at": "2026-10-21T10:20:30"}],
            "intraday_sync_pm": [],
        })
        with mock.patch("backend.health.check_all", return_value={"status": "ok",
                                                                 "critical_failed": [],
                                                                 "non_critical_failed": []}):
            snap = wd.take_snapshot(_at("2026-10-21T10:30:00"), store=store)
        self.assertTrue(snap["trading_day"])
        self.assertEqual(snap["pre_market"]["status"], "succeeded")
        self.assertAlmostEqual(snap["intraday"]["age_minutes"], 9.5, places=1)

    def test_ignores_runs_from_other_days(self):
        store = _FakeStore({
            "pre_market_real": [{"status": "failed",
                                 "started_at": "2026-10-20T08:50:00"}],
        })
        with mock.patch("backend.health.check_all", return_value={"status": "ok"}):
            snap = wd.take_snapshot(_at("2026-10-21T09:50:00"), store=store)
        self.assertIsNone(snap["pre_market"]["status"])

    def test_health_probe_failure_does_not_raise(self):
        with mock.patch("backend.health.check_all", side_effect=RuntimeError("boom")):
            snap = wd.take_snapshot(_at("2026-10-21T10:30:00"), store=_FakeStore())
        self.assertEqual(snap["health"], "unknown")
        self.assertIn("boom", snap["health_detail"])


class RunCheckTest(unittest.TestCase):
    def _run(self, snap, emitted=None, resolved=None):
        calls = {"emit": [], "resolve": []}

        def emit(alerts):
            calls["emit"].append([a.key for a in alerts])
            return alerts

        def resolve(keys):
            calls["resolve"].append(list(keys))
            return list(keys)
        with mock.patch.object(wd, "take_snapshot", return_value=snap), \
                mock.patch("backend.alerts.emit", side_effect=emit), \
                mock.patch("backend.alerts.resolve", side_effect=resolve):
            result = wd.run_check()
        return result, calls

    def test_normal_day_emits_nothing_and_resolves_stale(self):
        snap = _snap(pre={"status": "succeeded"}, intra={"age_minutes": 3.0})
        result, calls = self._run(snap)
        self.assertEqual(result["findings"], [])
        self.assertEqual(calls["emit"], [])
        # 五条告警（含健康与大盘择时）都评估过且都正常 → 全部解析
        self.assertEqual(sorted(calls["resolve"][0]), sorted(
            [wd.KEY_HEALTH, wd.KEY_PRE_MISSING, wd.KEY_PRE_FAILED, wd.KEY_INTRADAY,
             wd.KEY_REGIME]))

    def test_emits_missing_pre_market_alert(self):
        result, calls = self._run(_snap(at="2026-10-21T10:00:00"))
        self.assertIn(wd.KEY_PRE_MISSING, result["findings"])
        self.assertEqual(calls["emit"][0][0], wd.KEY_PRE_MISSING)

    def test_weekend_does_not_resolve_cadence_alerts(self):
        snap = _snap(at="2026-10-24T10:00:00", trading=False)
        result, calls = self._run(snap)
        resolved = calls["resolve"][0] if calls["resolve"] else []
        self.assertNotIn(wd.KEY_PRE_FAILED, resolved)
        self.assertNotIn(wd.KEY_INTRADAY, resolved)

    def test_emit_failure_does_not_raise(self):
        with mock.patch.object(wd, "take_snapshot",
                               return_value=_snap(at="2026-10-21T10:00:00")), \
                mock.patch("backend.alerts.emit", side_effect=RuntimeError("smtp down")), \
                mock.patch("backend.alerts.resolve", return_value=[]):
            result = wd.run_check()
        self.assertIn(wd.KEY_PRE_MISSING, result["findings"])
        self.assertEqual(result["emitted"], [])


class PostMarketWatchTest(unittest.TestCase):
    """盘后链路也要被看着。

    进程内规则 `post_market:incomplete:*` 只在 17:30 后才判，调度器自己挂了就
    没人判 —— 而宿主 cron 原先只覆盖到 16:xx。盘后任务缺失意味着收盘价、结算、
    新闻、指标、筹码这一天全没入库，第二天的选股建立在旧数据上。
    """

    def _keys(self, snap):
        return [f["key"] for f in wd.evaluate(snap)]

    def test_before_deadline_not_judged(self):
        snap = _snap(at="2026-10-21T15:00:00")
        self.assertNotIn(wd.KEY_POST_MARKET, self._keys(snap))
        self.assertNotIn(wd.KEY_POST_MARKET, wd.evaluated_keys(snap))

    def test_missing_after_deadline_is_critical(self):
        snap = _snap(at="2026-10-21T16:40:00")
        finding = next(f for f in wd.evaluate(snap) if f["key"] == wd.KEY_POST_MARKET)
        self.assertEqual(finding["severity"], "critical")
        # 三个任务都要点名，否则「哪一环没跑」还得再查一遍台账
        for job_id in wd.POST_MARKET_JOBS:
            self.assertIn(job_id, finding["detail"])

    def test_failed_after_deadline_is_warning(self):
        snap = _snap(at="2026-10-21T16:40:00", post={
            "close_price_sync": {"status": "succeeded", "started_at": "2026-10-21T15:05:00"},
            "post_market_core": {"status": "failed", "started_at": "2026-10-21T15:15:00"},
            "post_market_data": {"status": "succeeded", "started_at": "2026-10-21T15:25:00"},
        })
        finding = next(f for f in wd.evaluate(snap) if f["key"] == wd.KEY_POST_MARKET)
        self.assertEqual(finding["severity"], "warning")
        self.assertIn("post_market_core", finding["detail"])

    def test_core_failure_is_caught_even_when_data_succeeds(self):
        """data 成功不代表这条链没问题：core 管的是结算与当日盈亏。"""
        snap = _snap(at="2026-10-21T16:40:00", post={
            "close_price_sync": {"status": "succeeded", "started_at": "2026-10-21T15:05:00"},
            "post_market_core": {"status": "failed", "started_at": "2026-10-21T15:15:00"},
            "post_market_data": {"status": "succeeded", "started_at": "2026-10-21T15:25:00"},
        })
        keys = [f["key"] for f in wd.evaluate(snap)]
        self.assertIn(wd.KEY_POST_MARKET, keys)

    def test_succeeded_is_quiet_but_resolvable(self):
        snap = _snap(at="2026-10-21T16:40:00", post={
            "close_price_sync": {"status": "succeeded", "started_at": "2026-10-21T15:05:00"},
            "post_market_core": {"status": "succeeded", "started_at": "2026-10-21T15:15:00"},
            "post_market_data": {"status": "succeeded", "started_at": "2026-10-21T15:25:00"},
        })
        self.assertNotIn(wd.KEY_POST_MARKET, self._keys(snap))
        self.assertIn(wd.KEY_POST_MARKET, wd.evaluated_keys(snap))

    def test_non_trading_day_not_judged(self):
        snap = _snap(at="2026-10-24T16:40:00", trading=False)
        self.assertNotIn(wd.KEY_POST_MARKET, wd.evaluated_keys(snap))


class ShellScriptTest(unittest.TestCase):
    """宿主脚本的降级路径是最后一道防线，文本级钉住。

    老版本在「两个应用容器都没起来」时只写一行日志就退出 —— 而那正是最需要
    告警的时刻。这条路径没法在容器里跑单测（要 stop 生产容器），所以用文本断言
    防止它在以后的重构里被顺手删掉。
    """

    @classmethod
    def setUpClass(cls):
        from pathlib import Path
        cls.path = Path(__file__).resolve().parents[2] / "scripts" / "watchdog.sh"
        cls.text = cls.path.read_text(encoding="utf-8")

    def test_has_one_off_container_fallback(self):
        self.assertIn("run_oneoff", self.text)
        self.assertIn("docker network connect", self.text)
        self.assertIn("docker start -a", self.text)

    def test_one_off_sets_timezone(self):
        # 镜像 /etc/localtime 是 UTC，缺 TZ 会让 environment 探针正确地失败
        self.assertIn("-e TZ=Asia/Shanghai", self.text)

    def test_one_off_reads_env_and_mounts_data(self):
        self.assertIn("--env-file .env", self.text)
        self.assertIn("/app/data", self.text)

    def test_no_early_exit_when_containers_are_down(self):
        self.assertNotIn("无法检查", self.text)

    def test_cron_comment_covers_post_market(self):
        self.assertIn("*/20 8-17", self.text)


class StatePathTest(unittest.TestCase):
    """「最近一次检查」状态文件必须可重定向。

    事故：用例构造 2026-10-24（周末）的快照跑 `run_check()`，把状态文件写进了
    生产 `data/watchdog_last_check.json`，人工排查时会看到一个未来时间的检查。
    """

    def test_state_file_follows_env(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "nested", "wd.json")
            with mock.patch.dict(os.environ, {"WATCHDOG_STATE_PATH": path}), \
                    mock.patch.object(wd, "take_snapshot", return_value=_snap()), \
                    mock.patch("backend.alerts.emit", return_value=[]), \
                    mock.patch("backend.alerts.resolve", return_value=[]):
                wd.run_check()
            self.assertTrue(os.path.exists(path), "状态文件没写到 WATCHDOG_STATE_PATH 指定的位置")
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertEqual(data["at"], "2026-10-21T10:30:00")
            self.assertNotIn("snapshot", data)

    def test_default_path_stays_relative(self):
        # 不设环境变量时仍用默认相对路径，方便容器里进入仓库目录直接跑
        self.assertEqual(wd._LAST_CHECK, "data/watchdog_last_check.json")


class RegimeDegradedTest(unittest.TestCase):
    """大盘择时降级必须被看见：未知 regime 时防御判断失效（仓位已压到中性档）。"""

    def _snap(self, degraded=True, trading=True):
        snap = _snap(trading=trading,
                     pre={"status": "succeeded"}, intra={"age_minutes": 3.0})
        snap["regime"] = {"regime": "未知" if degraded else "中性",
                          "degraded": degraded, "source": "无",
                          "position_scale": 0.5,
                          "reason": "指数数据不足，不做大盘过滤"}
        return snap

    def test_degraded_regime_is_reported(self):
        findings = wd.evaluate(self._snap())
        keys = [f["key"] for f in findings]
        self.assertIn(wd.KEY_REGIME, keys)
        detail = [f for f in findings if f["key"] == wd.KEY_REGIME][0]["detail"]
        self.assertIn("不做大盘过滤", detail)
        self.assertIn("中性档", detail)

    def test_healthy_regime_is_silent_but_resolvable(self):
        snap = self._snap(degraded=False)
        self.assertEqual(wd.evaluate(snap), [])
        self.assertIn(wd.KEY_REGIME, wd.evaluated_keys(snap))

    def test_non_trading_day_does_not_judge_regime(self):
        snap = self._snap(degraded=True, trading=False)
        keys = [f["key"] for f in wd.evaluate(snap)]
        self.assertNotIn(wd.KEY_REGIME, keys)
        self.assertNotIn(wd.KEY_REGIME, wd.evaluated_keys(snap))


if __name__ == "__main__":
    unittest.main()
