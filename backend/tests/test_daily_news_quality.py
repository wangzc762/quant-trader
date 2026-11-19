"""日报里的「新闻研判质量（近 7 天）」小节。

背景：``run_screening`` 每轮把新闻批量研判的质量写进 ``screening_results`` 的
``summary.news_quality``（``batches`` / ``scored`` / ``parse_failed_batches`` /
``wall_s`` …），但「整批解析失败 → 当作无舆情」这条静默降级只留在单次文档里，
跨天没人看得见。日报是每天唯一被读的汇总，所以把最近 7 天的失败批数与覆盖率
写进正文，并挂一个结构化键（``summary.data_quality.news_quality``）。

本文件全部用假文档 + mock：不连 Mongo、不发网络。跑法：

    python -X utf8 -m unittest backend.tests.test_daily_news_quality -v
"""
import unittest
from unittest import mock

from backend import job_defs

# 固定时间：UTC 03:00 = 北京 11:00，落在 2026-11-03（summarize 不按时间过滤，
# 只用于 extract 归出 date，固定值让测试不随真实时间漂移）。
CREATED = "2026-11-03T03:00:00.000+00:00"

_MISSING = object()


def _quality(**overrides) -> dict:
    """一份正常的 news_quality；默认覆盖 40/50 = 80.0%。"""
    quality = {
        "batches": 2,
        "workers": 2,
        "scored": 40,
        "call_failed_batches": 0,
        "parse_failed_batches": 0,
        "wall_s": 28.4,
        "batch_sizes": [20, 30],
    }
    quality.update(overrides)
    return quality


def _doc(quality=_MISSING, *, created_at=CREATED) -> dict:
    """一条 ``screening_results`` 假文档。

    - 默认（``_MISSING``）：有 ``summary`` 但**没有** ``news_quality``（旧文档）；
    - ``quality=None``：连 ``summary`` 都没有；
    - 其余：``summary.news_quality = quality``。
    """
    doc = {"mode": "sim"}
    if created_at is not None:
        doc["created_at"] = created_at
    if quality is _MISSING:
        doc["summary"] = {"stage_seconds": {"news": 1.0}}
    elif quality is not None:
        doc["summary"] = {"news_quality": dict(quality)}
    return doc


def _section_keys() -> set:
    return {"days", "has_data", "runs", "batches", "scored", "batch_total",
            "coverage_pct", "parse_failed_batches", "call_failed_batches",
            "wall_p50", "legacy", "alert"}


class NewsQualitySectionTest(unittest.TestCase):
    """``news_quality_section``：文档 → 结构化小节（纯函数）。"""

    def test_shape_and_weighted_totals(self):
        docs = [
            _doc(_quality(scored=48, batch_sizes=[20, 30], wall_s=28.4)),
            _doc(_quality(batches=1, scored=10, batch_sizes=[10], wall_s=10.0)),
        ]
        section = job_defs.news_quality_section(docs)
        self.assertEqual(set(section), _section_keys())
        self.assertEqual(section["days"], 7)
        self.assertTrue(section["has_data"])
        self.assertEqual(section["runs"], 2)
        self.assertEqual(section["batches"], 3)
        self.assertEqual(section["scored"], 58)
        self.assertEqual(section["batch_total"], 60)
        # 加权覆盖率 = 58/60，而不是两次运行覆盖率的平均。
        self.assertEqual(section["coverage_pct"], 96.7)
        self.assertEqual(section["parse_failed_batches"], 0)
        self.assertEqual(section["call_failed_batches"], 0)
        self.assertEqual(section["legacy"], 0)
        # 墙钟 p50：sorted([10.0, 28.4]) 的线性插值中点。
        self.assertEqual(section["wall_p50"], 19.2)
        self.assertIsNone(section["alert"])

    def test_empty_docs_is_no_data(self):
        section = job_defs.news_quality_section([])
        self.assertFalse(section["has_data"])
        self.assertEqual(section["runs"], 0)
        self.assertIsNone(section["coverage_pct"])
        self.assertIsNone(section["alert"])
        self.assertIn("近 7 天没有选股记录",
                      job_defs.format_news_quality(section))

    def test_legacy_docs_are_counted_once_and_have_no_data(self):
        docs = [_doc(), _doc(None)]          # 有 summary 没字段 + 连 summary 都没有
        section = job_defs.news_quality_section(docs)
        self.assertFalse(section["has_data"])
        self.assertEqual(section["runs"], 2)       # 文档数，不是 2×2
        self.assertEqual(section["legacy"], 2)
        self.assertEqual(section["batches"], 0)
        self.assertEqual(section["scored"], 0)
        self.assertEqual(section["batch_total"], 0)
        self.assertIn("近 7 天没有选股记录",
                      job_defs.format_news_quality(section))

    def test_mixed_legacy_and_quality_counts_each_doc_once(self):
        docs = [_doc(), _doc(_quality(batches=1, scored=10,
                                      batch_sizes=[10], wall_s=12.0))]
        section = job_defs.news_quality_section(docs)
        self.assertTrue(section["has_data"])
        self.assertEqual(section["runs"], 2)
        self.assertEqual(section["legacy"], 1)
        self.assertEqual(section["batches"], 1)
        self.assertEqual(section["batch_total"], 10)
        self.assertEqual(section["coverage_pct"], 100.0)

    def test_low_coverage_triggers_actionable_alert(self):
        section = job_defs.news_quality_section(
            [_doc(_quality(scored=4, batch_sizes=[10]))])
        self.assertEqual(section["coverage_pct"], 40.0)
        self.assertIsNotNone(section["alert"])
        self.assertIn("覆盖率 40.0% 低于 90%", section["alert"])
        self.assertIn("未覆盖的 6 只按无舆情处理", section["alert"])
        text = job_defs.format_news_quality(section)
        self.assertIn("注意：", text)
        self.assertIn("按无舆情处理", text)

    def test_parse_failed_batches_trigger_alert(self):
        section = job_defs.news_quality_section(
            [_doc(_quality(scored=50, parse_failed_batches=2))])
        self.assertEqual(section["coverage_pct"], 100.0)
        self.assertIn("有 2 批解析失败", section["alert"])
        self.assertIn("这些标的按无舆情处理", section["alert"])
        self.assertIn("有 2 批解析失败",
                      job_defs.format_news_quality(section))

    def test_healthy_section_has_no_alert(self):
        section = job_defs.news_quality_section(
            [_doc(_quality(scored=50))])
        self.assertEqual(section["coverage_pct"], 100.0)
        self.assertIsNone(section["alert"])
        text = job_defs.format_news_quality(section)
        self.assertNotIn("注意：", text)
        self.assertIn("100.0%", text)

    def test_percentage_is_one_decimal(self):
        section = job_defs.news_quality_section(
            [_doc(_quality(batches=1, scored=1, batch_sizes=[3]))])
        self.assertEqual(section["coverage_pct"], 33.3)
        text = job_defs.format_news_quality(section)
        self.assertIn("33.3%", text)
        self.assertNotIn("33.33", text)

    def test_zero_denominator_shows_dash(self):
        section = job_defs.news_quality_section(
            [_doc(_quality(scored=0, batch_sizes=[]))])
        self.assertTrue(section["has_data"])        # 有 news_quality，只是没送研
        self.assertEqual(section["batch_total"], 0)
        self.assertIsNone(section["coverage_pct"])
        self.assertIn("覆盖 0/0（—）",
                      job_defs.format_news_quality(section))

    def test_format_without_data_mentions_last_seven_days(self):
        text = job_defs.format_news_quality({"days": 7, "has_data": False})
        self.assertIn("新闻研判质量（近 7 天）", text)
        self.assertIn("近 7 天没有选股记录", text)

    def test_format_tolerates_none_section(self):
        # 降级路径可能拿到 None，展示层不能因此抛异常。
        self.assertIn("近 7 天没有选股记录", job_defs.format_news_quality(None))

    def test_format_tolerates_sparse_section(self):
        # 手工构造/旧版本section 可能缺字段：按 0 / — 展示，绝不 KeyError。
        text = job_defs.format_news_quality({"has_data": True})
        self.assertIn("运行 0 次", text)
        self.assertIn("覆盖 0/0（—）", text)
        self.assertIn("墙钟 p50 —", text)


class LoaderDegradeTest(unittest.TestCase):
    """取数失败必须降级成「没有记录」，且只留一行 warning。"""

    def test_loader_error_degrades_with_warning(self):
        with mock.patch.object(job_defs, "_load_news_quality_docs",
                               side_effect=RuntimeError("mongodb down")):
            with self.assertLogs("backend.job_defs", level="WARNING") as logs:
                section, text = job_defs._news_quality_for_report()
        self.assertIsNone(section)
        self.assertIn("近 7 天没有选股记录", text)
        self.assertTrue(any("新闻研判质量取数失败" in line
                            and "mongodb down" in line for line in logs.output))

    def test_get_db_returning_none_degrades(self):
        # Mongo 不可用（pymongo 没装 / 连不上）时 get_db() 返回 None，不能抛栈。
        with mock.patch("backend.db.get_db", return_value=None):
            with self.assertLogs("backend.job_defs", level="WARNING"):
                section, text = job_defs._news_quality_for_report()
        self.assertIsNone(section)
        self.assertIn("近 7 天没有选股记录", text)

    def test_empty_docs_returns_no_structured_key(self):
        with mock.patch.object(job_defs, "_load_news_quality_docs",
                               return_value=[]):
            section, text = job_defs._news_quality_for_report()
        self.assertIsNone(section)
        self.assertIn("近 7 天没有选股记录", text)


class _ReportMixin:
    """跑一次 ``_job_daily_report``：台账、日历、取数全部打桩。"""

    def _report(self, docs=None, *, loader_error=None, rows=None):
        patches = [
            mock.patch("backend.scheduler_store.list_runs",
                       return_value=list(rows or [])),
            mock.patch.object(job_defs, "_stage_due", return_value=False),
            mock.patch.object(job_defs, "_safe_is_trading_day", return_value=True),
            mock.patch.object(job_defs, "_calendar_trusted", return_value=True),
            # 闸门统计（第 10 轮）会读真库/真日线；本组用例只关心新闻品质。
            mock.patch.object(job_defs, "_streak_line_for_report", return_value=""),
            mock.patch.object(job_defs, "_result_line_for_report", return_value=""),
            # 漏斗行插在「今日结论」之后；本文件只关心新闻品质，桩空串。
            mock.patch.object(job_defs, "_funnel_line_for_report", return_value=""),
        ]
        if loader_error is not None:
            patches.append(mock.patch.object(
                job_defs, "_load_news_quality_docs", side_effect=loader_error))
        else:
            patches.append(mock.patch.object(
                job_defs, "_load_news_quality_docs",
                return_value=list(docs or [])))
        for patcher in patches:
            patcher.start()
        try:
            return job_defs._job_daily_report({})
        finally:
            for patcher in patches:
                patcher.stop()


class DailyReportNewsQualityTest(_ReportMixin, unittest.TestCase):
    """日报正文 + 结构化键：用户实际会读的那一侧。"""

    def test_report_body_contains_news_quality_numbers(self):
        docs = [_doc(_quality(scored=48, batch_sizes=[20, 30]))]
        result = self._report(docs)
        text = result.summary["report_text"]
        self.assertIn("新闻研判质量（近 7 天）", text)
        self.assertIn("运行 1 次", text)
        self.assertIn("共 2 批", text)
        self.assertIn("覆盖 48/50（96.0%）", text)
        self.assertIn("解析失败 0 批", text)
        self.assertIn("调用失败 0 次", text)
        self.assertIn("墙钟 p50 28.4s", text)
        # 结构化键与正文是同一份数字。
        section = result.summary["data_quality"]["news_quality"]
        self.assertEqual(set(section), _section_keys())
        self.assertEqual(section["coverage_pct"], 96.0)
        self.assertEqual(section["batch_total"], 50)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(result.warnings, [])

    def test_report_body_falls_back_when_empty(self):
        result = self._report([])
        text = result.summary["report_text"]
        self.assertIn("近 7 天没有选股记录", text)
        self.assertNotIn("news_quality", result.summary["data_quality"])
        self.assertEqual(result.status, "succeeded")

    def test_report_survives_loader_exception(self):
        with mock.patch("backend.scheduler_store.list_runs", return_value=[]), \
                mock.patch.object(job_defs, "_stage_due", return_value=False), \
                mock.patch.object(job_defs, "_safe_is_trading_day",
                                  return_value=True), \
                mock.patch.object(job_defs, "_calendar_trusted",
                                  return_value=True), \
                mock.patch.object(job_defs, "_load_news_quality_docs",
                                  side_effect=RuntimeError("mongo gone")), \
                mock.patch.object(job_defs, "_result_line_for_report", return_value=""), \
                mock.patch.object(job_defs, "_funnel_line_for_report", return_value=""), \
                self.assertLogs("backend.job_defs", level="WARNING"):
            result = job_defs._job_daily_report({})
        self.assertIn("近 7 天没有选股记录", result.summary["report_text"])
        self.assertNotIn("news_quality", result.summary["data_quality"])
        self.assertEqual(result.status, "succeeded")

    def test_alert_is_in_body_but_does_not_flip_status(self):
        """解析失败/低覆盖是选股质量问题，不该把日报判成 partial。"""
        docs = [_doc(_quality(scored=4, batch_sizes=[10],
                              parse_failed_batches=1))]
        result = self._report(docs)
        text = result.summary["report_text"]
        self.assertIn("注意：", text)
        self.assertIn("有 1 批解析失败", text)
        self.assertIn("覆盖率 40.0% 低于 90%", text)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(result.warnings, [])

    def test_body_also_carries_missing_stages(self):
        """正文不是只为新闻质量生成的：缺失阶段仍要出现在同一段字符串里。"""
        result = self._report([], rows=[])
        self.assertIn("日报", result.summary["report_text"])
        self.assertIn("已运行任务 0 个", result.summary["report_text"])


if __name__ == "__main__":
    unittest.main()
