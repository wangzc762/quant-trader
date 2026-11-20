"""周报「机会成本」一节（backend/research/weekly_report.py）的测试。

引擎、筛选文档、行情取数器、账户资产全部注入：不连 Mongo / MySQL / 行情库，
也不读真 K 线。「与改前一模一样」用 ``git show HEAD:...`` 载入旧模块逐字节
比对（仓库既有做法见 ``backend/tests/test_analysis_value.py``）。
类名统一以 ``WeeklyHoldCost`` 开头，避免与其它测试模块的 TestCase 重名
（``backend/tests/test_suite_integrity.py`` 会查）。
"""

import atexit
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from datetime import date, datetime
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

#: 机会成本这一节（编号由 ``SECTION_TITLES`` 决定，这里只是期望值）。
SECTION_HEADING = "## 12. 机会成本"

#: 加这一节之前的最后一次提交：HEAD 一旦带上新节，对照回退到这里。
BASELINE_REV = "ecec589"

#: 示例数字与探针同口径：1/5/10 日三周期。
PROBE_HORIZONS = {
    1: {"affordable": {"mean": -0.30, "win": 50.0, "n": 30},
        "top": {"mean": -0.06, "win": 44.7, "n": 38},
        "index": {"mean": -0.25, "win": 55.8, "n": 43}},
    5: {"affordable": {"mean": -1.49, "win": 30.4, "n": 23},
        "top": {"mean": -0.33, "win": 37.5, "n": 32},
        "index": {"mean": -1.42, "win": 41.0, "n": 39}},
    10: {"affordable": {"mean": -3.67, "win": 20.0, "n": 20},
         "top": {"mean": -2.23, "win": 25.0, "n": 28},
         "index": {"mean": -2.52, "win": 29.4, "n": 34}},
}

#: 推荐留痕块（打桩，只为验证新节排在它后面、既有输出不变）。
TRACK_BLOCK = {
    "start": START,
    "end": END,
    "rows": 3,
    "horizons": {1: {"n": 3, "mean_ret": 0.5, "median_ret": 0.5,
                     "mean_excess": 0.2, "median_excess": 0.2,
                     "win_rate_excess": 0.667}},
}

_HEADING_RE = re.compile(r"^## (\d+)\. (.+)$")

_REV_DIRS: list[str] = []


def _engine_payload(days=5, affordable_days=5):
    """假引擎输出：结构与 ``holding_cost.summarize`` 一致（百分数）。"""
    horizons = {
        horizon: {arm: dict(stats) for arm, stats in cell.items()}
        for horizon, cell in PROBE_HORIZONS.items()
    }
    return {"days": days, "affordable_days": affordable_days,
            "horizons": horizons}


class _FakeEngine:
    """假引擎：``summarize`` 返回注入结果或抛注入异常。"""

    def __init__(self, result=None, error=None):
        self.result = _engine_payload() if result is None else result
        self.error = error
        self.calls: list[dict] = []

    def summarize(self, documents, series_for, *, cash=0.0):
        self.calls.append({"documents": documents, "series_for": series_for,
                           "cash": cash})
        if self.error is not None:
            raise self.error
        return self.result


class _FakeCursor:
    def fetchall(self):
        return []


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


def _display_width(text) -> int:
    """测试侧独立实现的显示宽度（不 import 周报里的版本，免得自己验自己）。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in str(text))


def _headings(markdown) -> list[tuple[int, str]]:
    """``## N. 标题`` 列表（按出现顺序）。"""
    found = []
    for line in markdown.split("\n"):
        match = _HEADING_RE.match(line)
        if match:
            found.append((int(match.group(1)), match.group(2)))
    return found


def _section_lines(markdown) -> list[str]:
    """``## 12.`` 到页脚 ``---`` 之间的行；没有这一节返回空列表。"""
    lines = markdown.split("\n")
    if SECTION_HEADING not in lines:
        return []
    start = lines.index(SECTION_HEADING)
    if "---" not in lines[start:]:
        return lines[start:]
    return lines[start:lines.index("---", start)]


def _strip_section(markdown) -> str:
    """去掉新节（含它前面的空行），用来和改前版本逐字节比对。"""
    lines = markdown.split("\n")
    if SECTION_HEADING not in lines:
        return markdown
    start = lines.index(SECTION_HEADING)
    end = lines.index("---", start)
    return "\n".join(lines[:start] + lines[end:])


def _rev_dir() -> str:
    directory = tempfile.mkdtemp(prefix="qt-weekly-holdcost-")
    _REV_DIRS.append(directory)
    return directory


def _cleanup_rev_dirs():
    for directory in _REV_DIRS:
        shutil.rmtree(directory, ignore_errors=True)


atexit.register(_cleanup_rev_dirs)


def _load_rev_module(rev: str):
    """把 ``rev`` 里的 weekly_report.py 载成独立模块（不污染工作区）。"""
    repo = Path(__file__).resolve().parents[2]
    try:
        source = subprocess.run(
            ["git", "show", f"{rev}:backend/research/weekly_report.py"],
            cwd=repo, capture_output=True, check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as e:
        raise unittest.SkipTest(f"取不到 {rev} 的 weekly_report.py：{e}")
    name = f"_weekly_report_rev_{rev.replace('-', '_')}"
    path = Path(_rev_dir()) / f"{name}.py"
    path.write_bytes(source)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _load_baseline_module():
    """改前版本的周报模块：HEAD 已带新节时回退到固定的基线提交。"""
    module = _load_rev_module("HEAD")
    if "机会成本" in getattr(module, "SECTION_TITLES", ()):
        module = _load_rev_module(BASELINE_REV)
    return module


class WeeklyHoldCostFixture(unittest.TestCase):
    """周报环境全部打桩（本身没有 test_*，只作基类）。

    四个旋钮：``self.documents``（筛选文档）、``self.cash``（总资产）、
    ``self.series``（行情取数器）、``self.engine``（引擎，``None`` 表示缺席）。
    """

    def setUp(self):
        self.store = _FakeStore()
        self.documents = [{"date": START,
                           "candidates": [{"code": "600001", "score": 80.0}]}]
        self.cash = 5582.36
        self.series = mock.Mock(return_value={START: 10.0})
        self.engine = _FakeEngine()
        self.track_block = TRACK_BLOCK
        status = ("backend.alerts.active_alerts", {"return_value": []})
        backtests = ("backend.research.store.list_backtests",
                     {"return_value": []})
        mongo = ("backend.db.get_db", {"return_value": None})
        version = ("backend.research.strategy_version.version_id",
                   {"return_value": "test-version"})
        for target, kwargs in (status, backtests, mongo, version):
            patcher = mock.patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

        self._patch("_holding_cost_module", lambda: self.engine)
        self._patch("_load_documents",
                    lambda start, end: self.documents)
        self._patch("_total_assets", lambda: self.cash)
        self._patch("_make_series_for", lambda: self.series)
        self._patch("_track_block",
                    lambda start, end, track_path=None: self.track_block)

    def _patch(self, name, func):
        patcher = mock.patch.object(wr, name, func)
        patcher.start()
        self.addCleanup(patcher.stop)

    def build(self, **kwargs):
        kwargs.setdefault("store", self.store)
        kwargs.setdefault("generated_at", GENERATED_AT)
        return wr.build_payload(WEEK, **kwargs)

    def markdown(self):
        return wr.render_markdown(self.build())

    def assert_section_omitted(self, payload=None):
        """整节省略：payload 没有键、markdown 没有节、也不抛。"""
        payload = self.build() if payload is None else payload
        self.assertNotIn("holding_cost", payload)
        self.assertEqual(tuple(payload), PAYLOAD_KEYS + ("recommendations",))
        markdown = wr.render_markdown(payload)
        self.assertNotIn("机会成本", markdown)
        self.assertNotIn("## 12.", markdown)
        return markdown


class WeeklyHoldCostSectionTest(WeeklyHoldCostFixture):
    """有数据时：新节在最后、编号正确、内容与宽度符合约定。"""

    def test_heading_number_follows_section_titles(self):
        expected = wr.SECTION_TITLES.index("机会成本") + 1
        self.assertEqual(expected, 12)
        markdown = self.markdown()
        self.assertIn(f"## {expected}. 机会成本", markdown)
        self.assertNotIn("## 13.", markdown)

    def test_recommendations_heading_keeps_its_number(self):
        markdown = self.markdown()
        expected = wr.SECTION_TITLES.index("推荐留痕") + 1
        self.assertEqual(expected, 11)
        self.assertIn(f"## {expected}. 推荐留痕", markdown)

    def test_section_renders_probe_numbers(self):
        lines = _section_lines(self.markdown())
        self.assertEqual(lines[0], SECTION_HEADING)
        self.assertEqual(lines[1], "")
        self.assertEqual(
            "\n".join(lines[2:4]),
            "本周 5 个交易日：买得起 5 日 -1.49%（胜 30.4%，n=23）"
            "｜前 5 只 -0.33%（n=32）\n"
            "  沪深300 -1.42%（n=39）｜现金 0.00%")

    def test_section_sits_between_recommendations_and_footer(self):
        lines = self.markdown().split("\n")
        track = lines.index("## 11. 推荐留痕")
        holding = lines.index(SECTION_HEADING)
        footer = lines.index("---", holding)
        self.assertLess(track, holding)
        self.assertLess(holding, footer)
        self.assertEqual(lines[footer + 1], "")
        self.assertTrue(lines[footer + 2].startswith("**本报告仅供研究参考"))

    def test_win_rate_only_on_affordable_arm(self):
        section = "\n".join(_section_lines(self.markdown()))
        self.assertEqual(section.count("胜 "), 1)
        self.assertIn("买得起 5 日 -1.49%（胜 30.4%，n=23）", section)
        self.assertIn("前 5 只 -0.33%（n=32）", section)
        self.assertIn("沪深300 -1.42%（n=39）", section)

    def test_section_lines_fit_100_columns(self):
        for line in _section_lines(self.markdown()):
            self.assertLessEqual(_display_width(line), wr.LINE_WIDTH, line)

    def test_long_content_wraps_instead_of_overflowing(self):
        payload = _engine_payload(days=45, affordable_days=45)
        for cell in payload["horizons"].values():
            for stats in cell.values():
                stats["n"] = 1234
        self.engine = _FakeEngine(result=payload)
        lines = _section_lines(self.markdown())
        data = [line for line in lines if line.strip()]
        self.assertGreaterEqual(len(data), 3)  # 标题 + 至少两行数据
        self.assertTrue(data[1].startswith("本周 45 个交易日："), data[1])
        for line in lines:
            self.assertLessEqual(_display_width(line), wr.LINE_WIDTH, line)

    def test_empty_block_renders_nothing(self):
        self.assertEqual(wr._render_holding_cost(None), [])
        self.assertEqual(wr._render_holding_cost({}), [])
        empty = {"days": 0, "horizons": PROBE_HORIZONS}
        self.assertEqual(wr._render_holding_cost(empty), [])
        blank = {"days": 5, "horizons": {1: {
            "affordable": {"mean": None, "win": None, "n": 0},
            "top": {"mean": None, "win": None, "n": 0},
            "index": {"mean": None, "win": None, "n": 0}}}}
        self.assertEqual(wr._render_holding_cost(blank), [])

    def test_summarize_receives_total_assets(self):
        self.build()
        self.assertEqual(len(self.engine.calls), 1)
        self.assertAlmostEqual(self.engine.calls[0]["cash"], self.cash)
        self.assertEqual(self.engine.calls[0]["documents"], self.documents)
        self.assertIs(self.engine.calls[0]["series_for"], self.series)


class WeeklyHoldCostMissingDataTest(WeeklyHoldCostFixture):
    """拿不到数据 → 整节省略，不打印 0，更不抛。"""

    def test_no_documents_omits_section(self):
        self.documents = []
        self.assert_section_omitted()
        self.assertEqual(self.engine.calls, [], "没有文档就不该调引擎")

    def test_no_account_assets_omits_section(self):
        self.cash = None
        self.assert_section_omitted()
        self.assertEqual(self.engine.calls, [])

    def test_zero_account_assets_omits_section(self):
        self.cash = 0.0
        self.assert_section_omitted()
        self.assertEqual(self.engine.calls, [])

    def test_engine_reports_zero_days_omits_section(self):
        self.engine = _FakeEngine(
            result=_engine_payload(days=0, affordable_days=0))
        self.assert_section_omitted()

    def test_engine_raises_omits_section(self):
        self.engine = _FakeEngine(error=RuntimeError("boom"))
        with self.assertLogs(wr.logger, level="WARNING") as logs:
            markdown = self.assert_section_omitted()
        self.assertNotIn("## 12.", markdown)
        self.assertTrue(any("机会成本" in line for line in logs.output))

    def test_engine_absent_omits_section(self):
        self.engine = None
        self.assert_section_omitted()

    def test_engine_returns_garbage_omits_section(self):
        self.engine = _FakeEngine(result="not a dict")
        self.assert_section_omitted()

    def test_series_builder_absent_omits_section(self):
        self.series = None
        self.assert_section_omitted()

    def test_all_groups_empty_omits_section(self):
        self.engine = _FakeEngine(result={
            "days": 5, "affordable_days": 0,
            "horizons": {h: {"affordable": {"mean": None, "win": None, "n": 0},
                             "top": {"mean": None, "win": None, "n": 0},
                             "index": {"mean": None, "win": None, "n": 0}}
                         for h in (1, 5, 10)}})
        self.assert_section_omitted()


class WeeklyHoldCostPayloadTest(WeeklyHoldCostFixture):
    """JSON 侧：``holding_cost`` 只在有数据时出现，且永远是最后一个键。"""

    def test_key_appended_after_recommendations(self):
        payload = self.build()
        self.assertEqual(tuple(payload),
                         PAYLOAD_KEYS + ("recommendations", "holding_cost"))
        self.assertEqual(tuple(payload)[-1], "holding_cost")

    def test_key_last_even_without_track_block(self):
        self.track_block = None
        payload = self.build()
        self.assertEqual(tuple(payload), PAYLOAD_KEYS + ("holding_cost",))

    def test_key_absent_without_data(self):
        self.documents = []
        self.assert_section_omitted()

    def test_block_shape(self):
        block = self.build()["holding_cost"]
        self.assertEqual(set(block), {"days", "affordable_days", "horizons"})
        self.assertEqual(block["days"], 5)
        self.assertEqual(block["affordable_days"], 5)
        self.assertEqual(sorted(block["horizons"]), [1, 5, 10])
        self.assertTrue(all(isinstance(h, int) for h in block["horizons"]))
        days = block["horizons"][5]
        self.assertEqual(set(days), {"affordable", "top", "index"})
        self.assertEqual(days["affordable"],
                         {"mean": -1.49, "win": 30.4, "n": 23})
        self.assertEqual(days["index"], {"mean": -1.42, "win": 41.0, "n": 39})

    def test_engine_extras_are_dropped(self):
        raw = _engine_payload()
        raw["note"] = "debug"
        raw["horizons"][5]["affordable"]["sample"] = True
        raw["horizons"][5]["affordable"]["mean"] = -1.4899999
        self.engine = _FakeEngine(result=raw)
        cell = self.build()["holding_cost"]["horizons"][5]["affordable"]
        self.assertEqual(cell, {"mean": -1.49, "win": 30.4, "n": 23})

    def test_string_horizon_keys_are_normalised(self):
        raw = _engine_payload()
        raw["horizons"] = {str(k): v for k, v in raw["horizons"].items()}
        self.engine = _FakeEngine(result=raw)
        horizons = self.build()["holding_cost"]["horizons"]
        self.assertEqual(sorted(horizons), [1, 5, 10])

    def test_json_roundtrip_renders_same_section(self):
        payload = self.build()
        restored = json.loads(json.dumps(payload, ensure_ascii=False))
        self.assertEqual(wr.render_markdown(restored),
                         wr.render_markdown(payload))

    def test_missing_horizons_key_omits_section(self):
        self.engine = _FakeEngine(result={"days": 5, "affordable_days": 5})
        self.assert_section_omitted()


class WeeklyHoldCostBaselineTest(WeeklyHoldCostFixture):
    """既有各节逐字节不变：拿改前版本当对照。"""

    def test_section_is_the_only_difference(self):
        baseline = _load_baseline_module()
        payload = self.build()
        new_markdown = wr.render_markdown(payload)
        old_markdown = baseline.render_markdown(payload)
        self.assertIn(SECTION_HEADING, new_markdown)
        self.assertNotIn("机会成本", old_markdown)
        self.assertEqual(_strip_section(new_markdown), old_markdown)

    def test_markdown_without_data_matches_baseline_exactly(self):
        baseline = _load_baseline_module()
        self.documents = []
        payload = self.build()
        new_markdown = wr.render_markdown(payload)
        old_markdown = baseline.render_markdown(payload)
        self.assertNotIn("机会成本", new_markdown)
        self.assertEqual(new_markdown, old_markdown)

    def test_existing_headings_keep_number_and_order(self):
        baseline = _load_baseline_module()
        payload = self.build()
        new_pairs = _headings(wr.render_markdown(payload))
        old_pairs = _headings(baseline.render_markdown(payload))
        numbers = [number for number, _ in new_pairs]
        self.assertEqual(numbers, sorted(numbers))
        for number, title in new_pairs:
            self.assertEqual(wr.SECTION_TITLES[number - 1], title)
        self.assertEqual(new_pairs[-1], (12, "机会成本"))
        self.assertEqual(new_pairs[:-1], old_pairs)

    def test_old_module_has_no_holding_cost_section(self):
        baseline = _load_baseline_module()
        self.assertFalse(hasattr(baseline, "SECTION_TITLES"))
        self.assertFalse(hasattr(baseline, "_render_holding_cost"))


def _real_engine():
    """真实引擎（可能还没落地）：拿不到就返回 ``None``。"""
    try:
        from backend.research import holding_cost
    except Exception:  # noqa: BLE001 - 缺引擎只是跳过集成用例
        return None
    return holding_cost if hasattr(holding_cost, "summarize") else None


class WeeklyHoldCostEngineTest(WeeklyHoldCostFixture):
    """真引擎 + 注入行情：只验周报这一侧的口径与降级，不验引擎算法。"""

    def setUp(self):
        super().setUp()
        engine = _real_engine()
        if engine is None:
            self.skipTest("holding_cost 引擎尚未落地")
        # 基类把引擎打桩成假对象；这一组要真引擎，盖掉那层补丁。
        self._patch("_holding_cost_module", lambda: engine)

    @staticmethod
    def _series_for(code):
        if code == "IDX000300":
            return {"2026-11-16": 100.0, "2026-11-17": 101.0}
        if code == "600001":
            return {"2026-11-16": 10.0, "2026-11-17": 11.0}
        return None

    def test_real_engine_numbers_through_weekly_block(self):
        block = wr._holding_cost_block(
            date(2026, 11, 16), date(2026, 11, 22),
            documents=[{"date": START,
                        "candidates": [{"code": "600001", "score": 90.0}]}],
            series_for=self._series_for, cash=100000.0)
        self.assertIsNotNone(block)
        self.assertEqual(block["days"], 1)
        self.assertEqual(block["affordable_days"], 1)
        self.assertEqual(sorted(block["horizons"]), [1, 5, 10])
        one = block["horizons"][1]
        self.assertEqual(one["affordable"], {"mean": 10.0, "win": 100.0, "n": 1})
        self.assertEqual(one["top"], {"mean": 10.0, "win": 100.0, "n": 1})
        self.assertEqual(one["index"], {"mean": 1.0, "win": 100.0, "n": 1})
        five = block["horizons"][5]["affordable"]
        self.assertEqual(five, {"n": 0})
        self.assertNotIn("mean", five)

    def test_real_engine_renders_available_horizon(self):
        block = wr._holding_cost_block(
            date(2026, 11, 16), date(2026, 11, 22),
            documents=[{"date": START,
                        "candidates": [{"code": "600001", "score": 90.0}]}],
            series_for=self._series_for, cash=100000.0)
        lines = wr._render_holding_cost(block)
        self.assertEqual(lines[0], SECTION_HEADING)
        text = "\n".join(lines)
        self.assertTrue(text.split("\n")[2].startswith("本周 1 个交易日："), text)
        self.assertIn("买得起 1 日 +10.00%（胜 100.0%，n=1）", text)
        self.assertIn("沪深300 +1.00%（n=1）", text)
        for line in lines:
            self.assertLessEqual(_display_width(line), wr.LINE_WIDTH, line)

    def test_real_engine_without_index_series(self):
        def series_for(code):
            return None if code == "IDX000300" else self._series_for(code)

        block = wr._holding_cost_block(
            date(2026, 11, 16), date(2026, 11, 22),
            documents=[{"date": START,
                        "candidates": [{"code": "600001", "score": 90.0}]}],
            series_for=series_for, cash=100000.0)
        text = "\n".join(wr._render_holding_cost(block))
        self.assertIn("买得起 1 日 +10.00%", text)
        self.assertNotIn("沪深300", text)


class WeeklyHoldCostPickTest(WeeklyHoldCostFixture):
    """周期选择与胜率口径的边界。"""

    def test_prefers_five_day(self):
        self.assertEqual(wr._holding_cost_pick(PROBE_HORIZONS), 5)

    def test_falls_back_to_smallest_available_horizon(self):
        horizons = {h: {arm: {"mean": None, "win": None, "n": 0}
                        for arm in cell}
                    for h, cell in PROBE_HORIZONS.items()}
        horizons[1]["top"] = {"mean": 2.0, "win": 100.0, "n": 1}
        horizons[10]["top"] = {"mean": 3.0, "win": 100.0, "n": 1}
        self.assertEqual(wr._holding_cost_pick(horizons), 1)

    def test_returns_none_when_no_mean(self):
        horizons = {h: {arm: {"mean": None, "win": None, "n": 0}
                        for arm in cell}
                    for h, cell in PROBE_HORIZONS.items()}
        self.assertIsNone(wr._holding_cost_pick(horizons))

    def test_fraction_win_rate_is_rescaled(self):
        self.assertEqual(wr._holding_cost_win(0.304), "30.4%")
        self.assertEqual(wr._holding_cost_win(30.4), "30.4%")
        self.assertIsNone(wr._holding_cost_win(None))

    def test_affordable_arm_omitted_when_mean_missing(self):
        raw = _engine_payload()
        raw["horizons"][5]["affordable"] = {"mean": None, "win": None, "n": 0}
        self.engine = _FakeEngine(result=raw)
        section = "\n".join(_section_lines(self.markdown()))
        self.assertNotIn("买得起", section)
        self.assertIn("前 5 只 -0.33%（n=32）", section)
        self.assertIn("现金 0.00%", section)


class WeeklyHoldCostLiveCollectionTest(unittest.TestCase):
    """机会成本必须读线上库 `daily_bars`，不能读冻结快照。"""

    def test_make_series_for_uses_live_collection(self):
        from unittest import mock

        from backend.research import weekly_report
        from backend.scripts import analysis_value

        seen = {}

        def fake_make(collection=None):
            seen["collection"] = collection
            return lambda code: {}

        with mock.patch.object(analysis_value, "make_series_for", fake_make):
            weekly_report._make_series_for()

        self.assertEqual(seen.get("collection"), weekly_report.LIVE_BARS_COLLECTION)
        self.assertEqual(weekly_report.LIVE_BARS_COLLECTION, "daily_bars")

    def test_adapter_failure_is_swallowed(self):
        from unittest import mock

        from backend.research import weekly_report
        from backend.scripts import analysis_value

        with mock.patch.object(
            analysis_value, "make_series_for", side_effect=RuntimeError("boom")
        ):
            self.assertIsNone(weekly_report._make_series_for())



if __name__ == "__main__":
    unittest.main()
