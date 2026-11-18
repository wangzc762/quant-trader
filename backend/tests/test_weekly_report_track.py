"""周报「推荐留痕」一节（backend/research/weekly_report.py）的测试。

台账用临时 JSONL，`scheduler_store` 用假对象，Mongo / 告警 / 回测 / 策略版本
全部打桩：不连库、不读真 K 线。类名统一以 ``WeeklyTrack`` 开头，避免与其它
测试模块的 TestCase 重名（``backend/tests/test_suite_integrity.py`` 会查）。
"""

import json
import shutil
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from backend.research import weekly_report as wr

WEEK = "2026-W47"
START = "2026-11-16"
END = "2026-11-22"
GENERATED_AT = datetime(2026, 11, 22, 9, 0)

#: 既有 payload 的键序 —— 新键只能追加在最后，一个都不能动。
PAYLOAD_KEYS = (
    "report_type", "iso_week", "generated_at", "status", "disclaimer",
    "summary", "task_statistics", "data_freshness", "accounts", "signals",
    "backtests", "alerts", "backup", "environment", "warnings",
)

#: 块内每个周期只保留这些字段（``sample`` 之类的内部标注不外泄）。
HORIZON_FIELDS = ("n", "mean_ret", "median_ret", "mean_excess",
                  "median_excess", "win_rate", "win_rate_excess")


class _FakeCursor:
    def __init__(self):
        self.rows = []

    def fetchall(self):
        return list(self.rows)


class _FakeConn:
    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def execute(self, *args, **kwargs):
        return _FakeCursor()

    def close(self):
        pass


class _FakeStore:
    """只实现周报读到的接口：本周没有任何任务运行。"""

    def list_runs(self, limit=100, job_id=None):
        return []

    def latest_run(self, job_id):
        return None

    def get_conn(self):
        return _FakeConn()


def _row(day, code, horizon, ret=None, excess=None):
    """一条 ``recommendation_track`` 台账行（字段同 ``TRACK_KEYS``）。"""
    return {
        "day": day,
        "code": code,
        "name": code,
        "instrument_type": "stock",
        "rank": 1,
        "tech_score": 80.0,
        "score": 70.0,
        "can_buy": True,
        "qty": 100,
        "price": 10.0,
        "horizon": horizon,
        "ret_pct": ret,
        "bench_ret_pct": None,
        "excess_pct": excess,
    }


def _write_track(path, rows):
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


class WeeklyTrackFixture(unittest.TestCase):
    """临时目录 + 打桩后的周报环境（本身没有 test_*，只作基类）。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="qt-weekly-track-")
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)
        self.track_path = Path(self.tmpdir) / "recommendation_track.jsonl"
        self.missing_path = Path(self.tmpdir) / "absent.jsonl"
        self.store = _FakeStore()
        for target, kwargs in (
            ("backend.alerts.active_alerts", {"return_value": []}),
            ("backend.research.store.list_backtests", {"return_value": []}),
            ("backend.db.get_db", {"return_value": None}),
            ("backend.research.strategy_version.version_id",
             {"return_value": "test-version"}),
        ):
            patcher = mock.patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def build(self, **kwargs):
        kwargs.setdefault("store", self.store)
        kwargs.setdefault("generated_at", GENERATED_AT)
        return wr.build_payload(WEEK, **kwargs)

    def build_without_track(self):
        """默认台账路径（测试里指向不存在的文件）→ 基线 payload。"""
        with mock.patch.object(wr, "TRACK_PATH", self.missing_path):
            return self.build()

    def write_sample(self):
        """4 条窗口内 + 2 条窗口外；周期 1 有 3 条已到期，周期 5 未到期。"""
        rows = [
            _row("2026-11-16", "600001", 1, 1.0, 0.5),
            _row("2026-11-16", "600002", 1, -2.0, -1.0),
            _row("2026-11-17", "600001", 1, 3.0, 2.0),
            _row("2026-11-17", "600001", 5, None, None),
            _row("2026-11-10", "600009", 1, 99.0, 50.0),
            _row("2026-11-25", "600009", 1, 88.0, 40.0),
        ]
        _write_track(self.track_path, rows)
        return rows

    def sample_payload(self):
        self.write_sample()
        return self.build(track_path=self.track_path)


class WeeklyTrackPayloadTest(WeeklyTrackFixture):
    def test_block_present_with_all_fields(self):
        payload = self.sample_payload()
        block = payload["recommendations"]
        self.assertEqual(set(block), {"start", "end", "rows", "horizons"})
        self.assertEqual(block["start"], START)
        self.assertEqual(block["end"], END)
        self.assertEqual(block["rows"], 4)
        self.assertEqual(sorted(block["horizons"]), [1, 5])
        for horizon, cell in block["horizons"].items():
            self.assertEqual(set(cell), set(HORIZON_FIELDS), horizon)

    def test_horizon_values_come_from_summarize(self):
        block = self.sample_payload()["recommendations"]
        one = block["horizons"][1]
        self.assertEqual(one["n"], 3)
        self.assertAlmostEqual(one["mean_ret"], 2.0 / 3, places=6)
        self.assertEqual(one["median_ret"], 1.0)
        self.assertAlmostEqual(one["mean_excess"], 0.5, places=6)
        self.assertEqual(one["median_excess"], 0.5)
        self.assertAlmostEqual(one["win_rate_excess"], 2.0 / 3, places=4)
        # 未到期的周期保留在 horizons 里，但 n=0、收益为 None
        five = block["horizons"][5]
        self.assertEqual(five["n"], 0)
        self.assertIsNone(five["mean_ret"])

    def test_only_rows_inside_window_are_counted(self):
        block = self.sample_payload()["recommendations"]
        # 窗口外的 99.0 / 88.0 两条不计入 rows，也不进周期统计
        self.assertEqual(block["rows"], 4)
        self.assertEqual(block["horizons"][1]["n"], 3)
        self.assertAlmostEqual(block["horizons"][1]["mean_ret"], 2.0 / 3,
                               places=6)

    def test_block_is_appended_after_existing_keys(self):
        payload = self.sample_payload()
        self.assertEqual(tuple(payload)[:len(PAYLOAD_KEYS)], PAYLOAD_KEYS)
        self.assertEqual(tuple(payload)[len(PAYLOAD_KEYS):],
                         ("recommendations",))

    def test_status_and_warnings_unchanged(self):
        baseline = self.build_without_track()
        payload = self.sample_payload()
        self.assertNotIn("recommendations", baseline)
        self.assertIn("recommendations", payload)
        self.assertEqual(payload["status"], baseline["status"])
        self.assertEqual(payload["warnings"], baseline["warnings"])
        for key in PAYLOAD_KEYS:
            self.assertEqual(payload[key], baseline[key], key)


class WeeklyTrackMissingDataTest(WeeklyTrackFixture):
    def test_missing_ledger_omits_block_and_matches_default(self):
        default_payload = self.build_without_track()
        explicit_payload = self.build(track_path=self.missing_path)
        self.assertNotIn("recommendations", default_payload)
        self.assertNotIn("recommendations", explicit_payload)
        self.assertEqual(tuple(explicit_payload), PAYLOAD_KEYS)
        # 不传 track_path（默认台账也不存在）与显式指向缺失文件逐字节一致
        self.assertEqual(
            json.dumps(default_payload, ensure_ascii=False),
            json.dumps(explicit_payload, ensure_ascii=False))

    def test_empty_ledger_omits_block(self):
        self.track_path.write_text("", encoding="utf-8")
        payload = self.build(track_path=self.track_path)
        self.assertNotIn("recommendations", payload)

    def test_load_track_error_omits_block(self):
        baseline = self.build_without_track()
        self.write_sample()
        with mock.patch.object(wr.track, "load_track",
                               side_effect=RuntimeError("boom")):
            payload = self.build(track_path=self.track_path)
        self.assertNotIn("recommendations", payload)
        self.assertEqual(payload["status"], baseline["status"])
        self.assertEqual(payload["warnings"], baseline["warnings"])
        self.assertEqual(json.dumps(payload, ensure_ascii=False),
                         json.dumps(baseline, ensure_ascii=False))

    def test_rows_outside_window_omit_block(self):
        _write_track(self.track_path,
                     [_row("2026-11-10", "600001", 1, 1.0, 0.5)])
        payload = self.build(track_path=self.track_path)
        self.assertNotIn("recommendations", payload)

    def test_unparseable_day_rows_are_ignored(self):
        _write_track(self.track_path, [
            _row("not-a-date", "600001", 1, 1.0, 0.5),
            {"code": "600002", "horizon": 1},          # 连 day 都没有
            _row("2026-11-18", "600003", 1, 2.0, 1.0),
        ])
        block = self.build(track_path=self.track_path)["recommendations"]
        self.assertEqual(block["rows"], 1)
        self.assertEqual(block["horizons"][1]["n"], 1)


class WeeklyTrackMarkdownTest(WeeklyTrackFixture):
    def test_section_and_table_present(self):
        md = wr.render_markdown(self.sample_payload())
        self.assertIn("## 11. 推荐留痕", md)
        self.assertIn("本周 2026-11-16 ~ 2026-11-22，4 行", md)
        self.assertIn(
            "| 周期 | n | 均值 | 中位数 | 超额均值 | 超额中位数 | 超额胜率 |",
            md)
        self.assertIn("| 1 日 | 3 | +0.67 | +1.00 | +0.50 | +0.50 | 66.67% |",
                      md)
        self.assertIn("| 5 日 | 0 | n/a | n/a | n/a | n/a | n/a |", md)

    def test_section_omitted_without_block(self):
        md = wr.render_markdown(self.build_without_track())
        self.assertNotIn("推荐留痕", md)
        self.assertNotIn("## 11.", md)
        self.assertNotIn("本周 2026-11-16 ~ 2026-11-22，", md)

    def test_section_follows_warnings_and_precedes_footer(self):
        md = wr.render_markdown(self.sample_payload())
        self.assertIn("## 10. 警告", md)
        self.assertLess(md.index("## 10. 警告"), md.index("## 11. 推荐留痕"))
        self.assertLess(md.index("## 11. 推荐留痕"), md.rindex(wr.DISCLAIMER))
        self.assertLess(md.index("## 11. 推荐留痕"), md.rindex("\n---\n"))

    def test_json_round_trip_renders_same_table(self):
        payload = json.loads(json.dumps(self.sample_payload(),
                                        ensure_ascii=False))
        md = wr.render_markdown(payload)
        self.assertIn("| 1 日 | 3 | +0.67 | +1.00 | +0.50 | +0.50 | 66.67% |",
                      md)
        self.assertIn("| 5 日 | 0 | n/a | n/a | n/a | n/a | n/a |", md)

    def test_missing_cells_render_as_na(self):
        payload = self.sample_payload()
        payload["recommendations"]["horizons"] = {1: {"n": 2, "mean_ret": 1.5}}
        md = wr.render_markdown(payload)
        self.assertIn("| 1 日 | 2 | +1.50 | n/a | n/a | n/a | n/a |", md)

    def test_empty_horizons_omits_section(self):
        payload = self.sample_payload()
        payload["recommendations"]["horizons"] = {}
        md = wr.render_markdown(payload)
        self.assertNotIn("## 11. 推荐留痕", md)

    def test_sixty_day_label(self):
        _write_track(self.track_path,
                     [_row("2026-11-18", "600003", 60, 2.0, 1.0)])
        md = wr.render_markdown(self.build(track_path=self.track_path))
        self.assertIn("| 60 日 | 1 | +2.00 | +2.00 | +1.00 | +1.00 | 100.00% |",
                      md)
