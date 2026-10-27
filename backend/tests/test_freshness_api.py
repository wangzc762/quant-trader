"""数据体检接口（/api/scheduler/freshness）。

首页那条「日线 ✓ / 指标 ✓ / 停牌 ✓」来自 08:20 的 `dependency_preflight` 运行记录。
这层最容易坏的地方是「阶段 detail 被压成一句人话」的映射：detail 既可能是 dict，
也可能是二次编码的 JSON 串（`_stage` 会把嵌套结构 json.dumps 一次），字段名还按
阶段各不同。这里固定这几种形态，免得首页要么空着、要么显示 `{'target': ...}`。
"""
import json
import unittest
from unittest import mock

from backend.api import scheduler_routes


def _run(stages, status="succeeded", warnings=None):
    return {
        "run_id": "r-1",
        "job_id": "dependency_preflight",
        "status": status,
        "started_at": "2026-10-27T08:20:00.100000+08:00",
        "summary": {"stages": stages, "warnings": warnings or []},
    }


def _stage(status, detail):
    return {"status": status, "critical": False, "detail": detail}


class FreshnessApiTest(unittest.TestCase):
    def _call(self, runs):
        with mock.patch.object(scheduler_routes.st, "list_runs", return_value=runs):
            return scheduler_routes.data_freshness()

    def test_no_run_yet(self):
        out = self._call([])
        self.assertFalse(out["available"])
        self.assertIn("预检", out["reason"])

    def test_typical_morning(self):
        out = self._call([_run({
            "preflight": _stage("succeeded", {"status": "ok"}),
            "bars": _stage("skipped", {"target": "2026-10-26",
                                       "reason": "2026-10-26 的日线尚未发布（16:30 前属正常）"}),
            "metrics": _stage("ok", {"target": "2026-10-26", "checked": 62,
                                     "missing": [], "missing_total": 0}),
            "suspend": _stage("ok", {"date": "2026-10-27", "取到": 7, "关注": 0, "入库": 0}),
        })])
        self.assertTrue(out["available"])
        self.assertTrue(out["ok"])
        self.assertEqual(out["checked_at"], "2026-10-27T08:20:00.100000+08:00")
        self.assertEqual(out["stages"]["bars"]["status"], "skipped")
        # skipped 要说人话，不能把整个 detail 糊上去
        self.assertIn("16:30", out["stages"]["bars"]["note"])
        self.assertEqual(out["stages"]["metrics"]["note"], "62 只已对到 2026-10-26")
        self.assertIn("停牌 7 只", out["stages"]["suspend"]["note"])
        self.assertIn("关注名单 0 只", out["stages"]["suspend"]["note"])

    def test_bars_ok_after_close(self):
        out = self._call([_run({
            "bars": _stage("ok", {"target": "2026-10-26", "checked": 17,
                                  "missing": [], "missing_total": 0}),
        })])
        self.assertEqual(out["stages"]["bars"]["note"], "17 只日线都到 2026-10-26")

    def test_bars_missing_after_close(self):
        out = self._call([_run({
            "bars": _stage("missing", {"target": "2026-10-26", "checked": 17,
                                       "missing": ["512890"], "missing_total": 1}),
        }, status="partial")])
        self.assertIn("缺 1 只", out["stages"]["bars"]["note"])

    def test_failed_metrics_reports_count(self):
        out = self._call([_run({
            "metrics": _stage("failed", {"target": "2026-10-26", "checked": 62,
                                         "missing_total": 12}),
        }, status="partial")])
        self.assertFalse(out["ok"])
        self.assertIn("2026-10-26 缺 12 只", out["stages"]["metrics"]["note"])

    def test_double_encoded_detail(self):
        out = self._call([_run({
            "metrics": _stage("ok", json.dumps({"target": "2026-10-26", "checked": 62})),
        })])
        self.assertEqual(out["stages"]["metrics"]["note"], "62 只已对到 2026-10-26")

    def test_warnings_pass_through(self):
        out = self._call([_run({"preflight": _stage("succeeded", {"status": "ok"})},
                               warnings=[{"text": "12 只标的缺 2026-10-26 资金流", "level": "warn"}])])
        self.assertEqual(out["warnings"], ["12 只标的缺 2026-10-26 资金流"])

    def test_stale_run_is_flagged(self):
        run = _run({"bars": _stage("ok", {"target": "2026-10-26", "checked": 17})})
        run["started_at"] = "2026-10-20T08:20:00+08:00"
        out = self._call([run])
        self.assertTrue(out["stale"])
        self.assertGreater(out["age_hours"], 26)

    def test_fresh_run_is_not_stale(self):
        from datetime import datetime
        now = datetime.now().astimezone().isoformat()
        run = _run({"bars": _stage("ok", {"target": "2026-10-26", "checked": 17})})
        run["started_at"] = now
        out = self._call([run])
        self.assertFalse(out["stale"])
        self.assertLess(out["age_hours"], 1)

    def test_unparsable_timestamp_is_not_stale(self):
        run = _run({"bars": _stage("ok", {"target": "2026-10-26", "checked": 17})})
        run["started_at"] = "garbage"
        out = self._call([run])
        self.assertFalse(out["stale"])
        self.assertIsNone(out["age_hours"])
        self.assertFalse(scheduler_routes._freshness_stage(None)["status"])

    def test_stage_missing(self):
        self.assertEqual(scheduler_routes._freshness_stage(None)["note"], "未检查")
        self.assertEqual(scheduler_routes._freshness_stage({})["note"], "")


if __name__ == "__main__":
    unittest.main()
