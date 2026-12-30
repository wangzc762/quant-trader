"""``backend.scripts.staleness_sweep`` 的单测。

所有取数函数都打桩（``load_codes`` / ``load_calendar`` / ``load_bars`` /
``detect_instrument_type`` / ``collect``），不连 Mongo、不读真实行情。
覆盖：窗口结束日（含日历不足、end 不在交易日）、两条配对路径、
文本报表关键行、JSON 键序与两次运行逐字节一致、rc=1 / rc=2、
样本不足 10 天的窗口不给区间。
"""

from __future__ import annotations

import io
import json
import logging
import re
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, timedelta
from unittest import mock

from backend.scripts import staleness_sweep as sweep
from backend.scripts import staleness_value as sv


# ── 测试数据 ──────────────────────────────────────────────────────────────

def _weekdays(start: date, count: int) -> list[str]:
    """从 ``start`` 起取 ``count`` 个工作日（只用于造日历，不碰真实数据）。"""
    days: list[str] = []
    current = start
    while len(days) < count:
        if current.weekday() < 5:
            days.append(current.isoformat())
        current += timedelta(days=1)
    return days


# 90 个工作日：2026-08-03 ~ 2026-12-04，含 2026-11-24。
_CAL = _weekdays(date(2026, 8, 3), 90)
# 10 个工作日：2026-11-02 ~ 2026-11-13。
_TINY = _weekdays(date(2026, 11, 2), 10)
_CODES = ["600001", "600002"]

_BASE = [
    "--codes-file", "pool.txt",
    "--window-days", "15",
    "--step-days", "5",
    "--windows", "3",
    "--end", "2026-11-24",
    "--lag", "1",
    "--horizon", "1",
    "--k", "2",
    "--bootstrap-iters", "50",
]

_BASE_NO_END = [
    "--codes-file", "pool.txt",
    "--window-days", "15",
    "--step-days", "5",
    "--windows", "3",
    "--lag", "1",
    "--horizon", "1",
    "--k", "2",
    "--bootstrap-iters", "50",
]


def _row(day: str = "2026-11-24", fresh: object = 1.0,
         stale: object = None, pool: object = 0.0,
         control: object = None, overlap: object = None) -> dict:
    """一行 ``staleness_value.collect`` 形状的数据；``control`` 可缺省。"""
    return {
        "day": day,
        "fresh": fresh,
        "stale": stale,
        "pool": pool,
        "control": control,
        "overlap": overlap,
    }


def _report_sequence() -> list[list[dict]]:
    """3 个窗口：全 +1（显著）/ 交替 ±1（均值 0、CI 跨 0）/ 3 行（无 CI）。"""
    first = [_row(fresh=1.0, pool=0.0) for _ in range(20)]
    second = [
        _row(fresh=1.0 if index % 2 == 0 else -1.0, pool=0.0)
        for index in range(20)
    ]
    third = [_row(fresh=1.0, pool=0.0) for _ in range(3)]
    return [first, second, third]


def _collect(*, table: dict | None = None,
             default: tuple = (1.0, 0.0, None),
             sequence: list[list[dict]] | None = None):
    """假 ``collect``：按 ``sequence`` 逐窗返回，或按测量日生成常量行。"""
    calls: list[dict] = []

    def fake(plan, pairs, series, horizon, k, *,
             control_draws=0, control_seed=0):
        calls.append({
            "plan": list(plan),
            "pairs": list(pairs),
            "series": dict(series),
            "horizon": horizon,
            "k": k,
            "control_draws": control_draws,
            "control_seed": control_seed,
        })
        index = len(calls) - 1
        if sequence is not None:
            rows = sequence[index] if index < len(sequence) else []
            return [dict(row) for row in rows]
        rows = []
        for day, _before in plan:
            fresh, pool, control = table.get(day, default) if table else default
            rows.append(_row(day=day, fresh=fresh, pool=pool,
                             control=control))
        return rows

    fake.calls = calls
    return fake


def _run(argv, *, calendar=_CAL, codes=_CODES, bars=None,
         collect_fn=None, codes_error=None, calendar_error=None,
         bars_error=None, detect=None, truncate=True):
    """打桩跑一次 ``sweep.main``，返回 ``(rc, stdout, stderr, calls)``。"""
    out, err = io.StringIO(), io.StringIO()
    calls = {"codes": None, "calendar": None, "bars": [], "detect": []}
    collect_fn = collect_fn or _collect()

    def fake_codes(path):
        calls["codes"] = path
        if codes_error is not None:
            raise codes_error
        return list(codes)

    def fake_calendar(start, end):
        calls["calendar"] = (start, end)
        if calendar_error is not None:
            raise calendar_error
        if not truncate:
            return list(calendar)
        return [day for day in calendar if day <= end]

    def fake_bars(code, start, end):
        calls["bars"].append((code, start, end))
        if bars_error is not None:
            raise bars_error
        if bars is not None:
            return bars
        return {"date": [start], "close": [10.0]}

    def fake_detect(code):
        calls["detect"].append(code)
        if callable(detect):
            return detect(code)
        return detect or "stock"

    with mock.patch.object(sweep, "load_codes", fake_codes), \
            mock.patch.object(sweep, "load_calendar", fake_calendar), \
            mock.patch.object(sweep, "load_bars", fake_bars), \
            mock.patch.object(sweep, "detect_instrument_type", fake_detect), \
            mock.patch.object(sweep, "collect", collect_fn), \
            mock.patch.object(sweep, "quiet_logging", lambda: None):
        with redirect_stdout(out), redirect_stderr(err):
            rc = sweep.main(list(argv))
    return rc, out.getvalue(), err.getvalue(), calls


def _calendar_for(end: str) -> list[str]:
    """与真实 ``load_calendar`` 一样，只返回到 ``end`` 为止的日历。"""
    return [day for day in _CAL if day <= end]


# ── 窗口结束日 ────────────────────────────────────────────────────────────

class StalenessSweepWindowEndsTest(unittest.TestCase):
    def test_end_not_a_trading_day_uses_last_before_it(self):
        # 2026-11-08 是周日 → 基准日 11-06；步长 2 个交易日。
        self.assertEqual(
            sweep.window_ends(_TINY, "2026-11-08", 3, 2),
            ["2026-11-06", "2026-11-04", "2026-11-02"])

    def test_end_exact_trading_day(self):
        self.assertEqual(
            sweep.window_ends(_TINY, "2026-11-13", 3, 1),
            ["2026-11-13", "2026-11-12", "2026-11-11"])

    def test_step_counts_trading_days_not_calendar_days(self):
        # 11-13 往前 5 个交易日是 11-06，不是自然日 11-08。
        self.assertEqual(
            sweep.window_ends(_TINY, "2026-11-13", 2, 5),
            ["2026-11-13", "2026-11-06"])

    def test_calendar_too_short_returns_only_available_windows(self):
        # 下标 9 → 6 → 3 → 0，再往前越界；只拿到 4 个，不是 5 个。
        self.assertEqual(
            sweep.window_ends(_TINY, "2026-11-13", 5, 3),
            ["2026-11-13", "2026-11-10", "2026-11-05", "2026-11-02"])

    def test_end_before_calendar_returns_empty(self):
        self.assertEqual(sweep.window_ends(_TINY, "2026-10-01", 3, 1), [])

    def test_non_positive_windows_or_step_returns_empty(self):
        self.assertEqual(sweep.window_ends(_TINY, "2026-11-13", 0, 1), [])
        self.assertEqual(sweep.window_ends(_TINY, "2026-11-13", 3, 0), [])

    def test_calendar_dirty_items_are_dropped(self):
        calendar = [
            "2026-11-13", "2026-11-02", "2026-11-13", None,
            "bad", "2026-11-31", "2026-11-06",
        ]
        self.assertEqual(
            sweep.window_ends(calendar, "2026-11-13", 2, 1),
            ["2026-11-13", "2026-11-06"])

    def test_invalid_end_returns_empty(self):
        self.assertEqual(sweep.window_ends(_TINY, "not-a-day", 3, 1), [])

    def test_empty_calendar_returns_empty(self):
        self.assertEqual(sweep.window_ends([], "2026-11-13", 3, 1), [])

    def test_calendar_start_uses_window_factor(self):
        expected = (
            date(2026, 11, 24)
            - timedelta(days=(11 * 70 + 70 + 5 + 5) * sv.WINDOW_FACTOR)
        ).isoformat()
        self.assertEqual(
            sweep.calendar_start("2026-11-24", 70, 70, 12, 5, 5),
            expected)


# ── 每窗测量日 ────────────────────────────────────────────────────────────

class StalenessSweepPlansTest(unittest.TestCase):
    def test_plan_days_match_measurement_days(self):
        ends = sweep.window_ends(_TINY, "2026-11-13", 2, 3)
        plans = sweep.window_plans(_TINY, ends, 4, 0, 1)
        self.assertEqual([end for end, _ in plans], ends)
        for end, days in plans:
            self.assertEqual(
                days, sv.measurement_days(_TINY, 4, 0, 1, end))

    def test_empty_ends_returns_empty(self):
        self.assertEqual(sweep.window_plans(_TINY, [], 4, 0, 1), [])

    def test_too_long_window_returns_available_days(self):
        plans = sweep.window_plans(_TINY, ["2026-11-13"], 100, 0, 1)
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0][1], _TINY[:-1])

    def test_horizon_excludes_last_days(self):
        plans = sweep.window_plans(_TINY, ["2026-11-13"], 5, 0, 2)
        self.assertEqual(
            plans[0][1],
            ["2026-11-09", "2026-11-10", "2026-11-11"])

    def test_lag_excludes_days_without_enough_history(self):
        plans = sweep.window_plans(_TINY, ["2026-11-13"], 10, 2, 1)
        days = plans[0][1]
        self.assertEqual(days[0], "2026-11-04")
        self.assertNotIn("2026-11-02", days)
        self.assertNotIn("2026-11-03", days)

    def test_lag_zero_keeps_first_day(self):
        plans = sweep.window_plans(_TINY, ["2026-11-13"], 10, 0, 1)
        self.assertEqual(plans[0][1][0], "2026-11-02")


# ── 两条配对差路径 ────────────────────────────────────────────────────────

class StalenessSweepPairingTest(unittest.TestCase):
    def test_pool_pairing_uses_fresh_minus_pool(self):
        rows = [_row(fresh=3.0, pool=1.0), _row(fresh=2.0, pool=1.0)]
        self.assertEqual(sweep.pair_diffs(rows, "pool"), [2.0, 1.0])

    def test_control_pairing_uses_fresh_minus_control(self):
        rows = [
            _row(fresh=3.0, control=0.5),
            _row(fresh=2.0, control=1.0),
        ]
        self.assertEqual(sweep.pair_diffs(rows, "control"), [2.5, 1.0])

    def test_unknown_right_column_raises(self):
        with self.assertRaises(ValueError):
            sweep.pair_diffs([_row()], "stale")

    def test_missing_and_dirty_values_are_skipped(self):
        rows = [
            _row(fresh=3.0, pool=1.0),
            _row(fresh=None, pool=1.0),
            _row(fresh=2.0, pool=None),
            _row(fresh=True, pool=1.0),
            _row(fresh=float("nan"), pool=1.0),
            _row(fresh=5.0, pool=1.0),
        ]
        self.assertEqual(sweep.pair_diffs(rows, "pool"), [2.0, 4.0])

    def test_cli_none_pairs_with_pool(self):
        rows = [_row(fresh=3.0, pool=1.0, control=0.5)
                for _ in range(15)]
        collect = _collect(sequence=[rows, rows, rows])
        rc, out, err, _ = _run(
            _BASE + ["--json"], collect_fn=collect)
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["windows"][0]["mean"], 2.0)
        self.assertEqual(payload["params"]["paired"], "fresh-pool")
        for call in collect.calls:
            self.assertEqual(call["control_draws"], 0)

    def test_cli_random5_pairs_with_control(self):
        rows = [_row(fresh=3.0, pool=1.0, control=0.5)
                for _ in range(15)]
        collect = _collect(sequence=[rows, rows, rows])
        argv = _BASE + [
            "--json",
            "--control", "random5",
            "--control-draws", "7",
            "--control-seed", "5",
        ]
        rc, out, err, _ = _run(argv, collect_fn=collect)
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["windows"][0]["mean"], 2.5)
        self.assertEqual(payload["params"]["paired"], "fresh-control")
        for call in collect.calls:
            self.assertEqual(call["control_draws"], 7)
            self.assertEqual(call["control_seed"], 5)


# ── 文本报表 ──────────────────────────────────────────────────────────────

class StalenessSweepReportTest(unittest.TestCase):
    def _run_report(self, sequence=None, argv=None, **kwargs):
        collect = _collect(sequence=sequence or _report_sequence())
        return _run(argv or _BASE, collect_fn=collect, **kwargs)

    def test_title_is_first_line(self):
        rc, out, err, _ = self._run_report()
        self.assertEqual(rc, 0, err)
        self.assertEqual(
            out.splitlines()[0],
            "分数稳定性扫描：同一测量窗口 × 多个时间点（收益单位 %）")

    def test_params_line_contains_all_settings(self):
        rc, out, err, _ = self._run_report()
        line = out.splitlines()[1]
        for text in (
            "end=2026-11-24", "window=15", "step=5", "windows=3",
            "lag=1", "horizon=1", "k=2", "control=none",
            "bootstrap=50", "diff=fresh-pool", "codes=pool.txt",
        ):
            self.assertIn(text, line)

    def test_each_window_line_has_end_n_mean_t_ci(self):
        rc, out, err, _ = self._run_report()
        lines = [line for line in out.splitlines() if line.startswith("[")]
        self.assertEqual(len(lines), 3)
        pattern = re.compile(
            r"^\[ ?[1-3]/3\] end=\d{4}-\d{2}-\d{2}  rows=\d+  n=\d+  "
            r"mean=[+-]\d+\.\d{3}  t=(?:[+-]\d+\.\d{2}|None)  "
            r"95% CI (?:\[[+-]\d+\.\d{3}, [+-]\d+\.\d{3}\]|"
            r"未给（n=\d+ < \d+）)$")
        for line in lines:
            self.assertRegex(line, pattern)

    def test_ci_is_rendered_with_brackets(self):
        rc, out, err, _ = self._run_report()
        self.assertIn("95% CI [+1.000, +1.000]", out)
        self.assertIn("95% CI [-0.100, +0.200]", out)

    def test_summary_has_pooled_stats(self):
        rc, out, err, _ = self._run_report()
        self.assertIn("汇总：合并 n=43", out)
        self.assertIn("合并均值=+0.535", out)
        self.assertIn("为正 33/43（76.7%）", out)

    def test_summary_has_window_mean_sd_and_t(self):
        rc, out, err, _ = self._run_report()
        self.assertIn("窗口均值=+0.667 ± 0.577", out)
        self.assertIn("t=+2.00，3 个窗口", out)

    def test_summary_has_window_fractions(self):
        rc, out, err, _ = self._run_report()
        self.assertIn("2/3 个窗口为正", out)
        self.assertIn("1/3 个窗口 CI 不含 0", out)

    def test_small_window_is_marked_without_ci(self):
        sequence = [
            [_row(fresh=1.0, pool=0.0) for _ in range(20)],
            [_row(fresh=1.0, pool=0.0) for _ in range(3)],
            [_row(fresh=1.0, pool=0.0) for _ in range(20)],
        ]
        rc, out, err, _ = self._run_report(sequence=sequence)
        self.assertIn("95% CI 未给（n=3 < 10）", out)
        self.assertIn("1 个窗口样本不足 10 天、未给 95% CI：", out)
        self.assertIn("（n=3）", out)
        self.assertIn("2/3 个窗口 CI 不含 0", out)

    def test_zero_row_window_is_marked_without_ci(self):
        sequence = [
            [_row(fresh=1.0, pool=0.0) for _ in range(20)],
            [],
            [_row(fresh=1.0, pool=0.0) for _ in range(20)],
        ]
        rc, out, err, _ = self._run_report(sequence=sequence)
        self.assertIn("rows=0  n=0", out)
        self.assertIn("95% CI 未给（n=0 < 10）", out)
        self.assertIn("1 个窗口样本不足 10 天", out)

    def test_control_params_are_rendered(self):
        argv = _BASE + [
            "--control", "random5",
            "--control-draws", "7",
            "--control-seed", "5",
        ]
        rows = [_row(fresh=1.0, pool=0.0, control=0.5)
                for _ in range(20)]
        rc, out, err, _ = self._run_report(
            sequence=[rows, rows, rows], argv=argv)
        self.assertEqual(rc, 0, err)
        self.assertIn("control=random5×7  seed=5", out)

    def test_one_window_has_no_window_sd(self):
        collect = _collect(sequence=[_report_sequence()[0]])
        rc, out, err, _ = _run(
            _BASE + ["--windows", "1"], collect_fn=collect)
        self.assertEqual(rc, 0, err)
        self.assertIn("± None（t=None，1 个窗口）", out)

    def test_empty_windows_are_reported_without_error(self):
        text = sweep.format_report(
            {"end": "2026-11-24", "windows": 0},
            [],
            {"pooled_n": 0, "pooled_positive": 0,
             "pooled_positive_share": None, "windows_total": 0,
             "windows_positive": 0, "windows_significant": 0},
        )
        self.assertIn("没有可用的窗口。", text)

    def test_progress_lines_are_on_stderr_only(self):
        rc, out, err, _ = _run(
            _BASE + ["--json"],
            collect_fn=_collect(sequence=_report_sequence()))
        self.assertEqual(rc, 0, err)
        self.assertTrue(out.startswith("{"))
        self.assertNotIn("[1/", out)
        progress = [line for line in err.splitlines() if line.startswith("[")]
        self.assertEqual(len(progress), 3)

    def test_progress_format_has_rows_and_signed_diff(self):
        rc, out, err, _ = self._run_report()
        first = err.splitlines()[0]
        self.assertEqual(
            first, "[1/3] end=2026-11-24 rows=20 diff=+1.000")

    def test_window_count_shortage_is_visible(self):
        argv = [
            "--codes-file", "pool.txt",
            "--window-days", "2",
            "--step-days", "5",
            "--windows", "3",
            "--end", "2026-11-11",
            "--lag", "0",
            "--horizon", "1",
            "--k", "2",
            "--bootstrap-iters", "20",
        ]
        rc, out, err, _ = _run(argv, calendar=_TINY[:8])
        self.assertEqual(rc, 0, err)
        self.assertIn("注意：日历只够 2/3 个窗口结束日", err)
        self.assertIn("found=2", out.splitlines()[1])
        self.assertIn("2/2 个窗口为正", out)
        self.assertIn("2 个窗口样本不足 10 天", out)


# ── JSON ──────────────────────────────────────────────────────────────────

class StalenessSweepJsonTest(unittest.TestCase):
    def _payload(self, argv=None, sequence=None):
        rc, out, err, _ = _run(
            argv or (_BASE + ["--json"]),
            collect_fn=_collect(sequence=sequence or _report_sequence()))
        self.assertEqual(rc, 0, err)
        return json.loads(out), out

    def test_top_level_keys_and_order(self):
        payload, _ = self._payload()
        self.assertEqual(list(payload), ["params", "windows", "summary"])

    def test_params_keys_and_order(self):
        payload, _ = self._payload()
        self.assertEqual(tuple(payload["params"]), sweep.PARAM_KEYS)

    def test_window_keys_and_order(self):
        payload, _ = self._payload()
        self.assertEqual(tuple(payload["windows"][0]), sweep.WINDOW_KEYS)

    def test_summary_keys_and_order(self):
        payload, _ = self._payload()
        self.assertEqual(tuple(payload["summary"]), sweep.SWEEP_SUMMARY_KEYS)

    def test_two_runs_are_byte_identical(self):
        first = _run(
            _BASE + ["--json"],
            collect_fn=_collect(sequence=_report_sequence()))
        second = _run(
            _BASE + ["--json"],
            collect_fn=_collect(sequence=_report_sequence()))
        self.assertEqual(first[0], 0, first[2])
        self.assertEqual(second[0], 0, second[2])
        self.assertEqual(first[1], second[1])
        self.assertEqual(first[2], second[2])
        self.assertTrue(first[1].strip())

    def test_floats_rounded_to_six_places(self):
        rows = [_row(fresh=1.123456789, pool=0.0) for _ in range(15)]
        payload, _ = self._payload(sequence=[rows, rows, rows])
        self.assertEqual(payload["windows"][0]["mean"], 1.123457)
        self.assertEqual(payload["summary"]["pooled_mean"], 1.123457)

    def test_json_has_no_nan_or_infinity(self):
        _, out = self._payload()
        self.assertNotIn("NaN", out)
        self.assertNotIn("Infinity", out)

    def test_json_still_prints_progress_to_stderr(self):
        rc, out, err, _ = _run(
            _BASE + ["--json"],
            collect_fn=_collect(sequence=_report_sequence()))
        self.assertEqual(rc, 0, err)
        self.assertEqual(len([line for line in err.splitlines()
                              if line.startswith("[")]), 3)
        self.assertNotIn("分数稳定性扫描：", out)

    def test_json_summary_counts_windows_without_ci(self):
        sequence = [
            [_row(fresh=1.0, pool=0.0) for _ in range(20)],
            [_row(fresh=1.0, pool=0.0) for _ in range(3)],
            [_row(fresh=1.0, pool=0.0) for _ in range(20)],
        ]
        payload, _ = self._payload(sequence=sequence)
        self.assertEqual(payload["summary"]["windows_without_ci"], 1)
        self.assertEqual(payload["summary"]["windows_total"], 3)
        self.assertEqual(payload["summary"]["windows_significant"], 2)

    def test_json_shortage_reports_actual_total(self):
        argv = [
            "--codes-file", "pool.txt",
            "--window-days", "2",
            "--step-days", "5",
            "--windows", "3",
            "--end", "2026-11-11",
            "--lag", "0",
            "--horizon", "1",
            "--k", "2",
            "--bootstrap-iters", "20",
            "--json",
        ]
        rc, out, err, _ = _run(argv, calendar=_TINY[:8])
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["params"]["windows"], 3)
        self.assertEqual(payload["summary"]["windows_total"], 2)


# ── 参数错误 rc=2 ─────────────────────────────────────────────────────────

class StalenessSweepCliErrorsTest(unittest.TestCase):
    def _assert_usage_error(self, argv, needle=None):
        rc, out, err, calls = _run(argv)
        self.assertEqual(rc, 2, err)
        self.assertEqual(out, "")
        lines = err.strip().splitlines()
        self.assertEqual(len(lines), 1, err)
        self.assertTrue(lines[0].startswith(sweep.ERROR_PREFIX), lines[0])
        if needle:
            self.assertIn(needle, lines[0])
        return calls

    def test_window_days_zero(self):
        self._assert_usage_error(
            _BASE + ["--window-days", "0"], "--window-days")

    def test_step_days_zero(self):
        self._assert_usage_error(
            _BASE + ["--step-days", "0"], "--step-days")

    def test_windows_zero(self):
        self._assert_usage_error(
            _BASE + ["--windows", "0"], "--windows")

    def test_lag_negative(self):
        self._assert_usage_error(_BASE + ["--lag", "-1"], "--lag")

    def test_horizon_zero(self):
        self._assert_usage_error(
            _BASE + ["--horizon", "0"], "--horizon")

    def test_k_zero(self):
        self._assert_usage_error(_BASE + ["--k", "0"], "--k")

    def test_bootstrap_iters_zero(self):
        self._assert_usage_error(
            _BASE + ["--bootstrap-iters", "0"], "--bootstrap-iters")

    def test_control_draws_zero_with_random5(self):
        self._assert_usage_error(
            _BASE + ["--control", "random5", "--control-draws", "0"],
            "--control-draws")

    def test_control_seed_negative_with_random5(self):
        self._assert_usage_error(
            _BASE + ["--control", "random5", "--control-seed", "-1"],
            "--control-seed")

    def test_control_draws_zero_is_allowed_when_control_none(self):
        rc, out, err, _ = _run(
            _BASE + ["--control-draws", "0", "--control-seed", "-1"])
        self.assertEqual(rc, 0, err)

    def test_invalid_end_day(self):
        self._assert_usage_error(
            _BASE + ["--end", "2026-11-31"], "--end 必须是")

    def test_invalid_end_month(self):
        self._assert_usage_error(
            _BASE + ["--end", "2026-13-01"], "--end 必须是")

    def test_invalid_end_text(self):
        self._assert_usage_error(
            _BASE + ["--end", "not-a-date"], "--end 必须是")

    def test_missing_codes_file_argument(self):
        self._assert_usage_error(_BASE[2:], "--codes-file")

    def test_invalid_control_choice(self):
        self._assert_usage_error(
            _BASE + ["--control", "stale"], "invalid choice")

    def test_unreadable_codes_file(self):
        rc, out, err, _ = _run(
            _BASE, codes_error=OSError("no such file"))
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("读取代码清单失败", err)

    def test_empty_codes_file(self):
        rc, out, err, _ = _run(_BASE, codes=[])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("代码清单为空", err)

    def test_validation_happens_before_loading_codes(self):
        calls = self._assert_usage_error(
            _BASE + ["--window-days", "0"])
        self.assertIsNone(calls["codes"])

    def test_help_exits_zero(self):
        rc, out, err, _ = _run(["--help"])
        self.assertEqual(rc, 0)
        self.assertIn("usage:", out)
        self.assertEqual(err, "")

    def test_end_defaults_to_today(self):
        with mock.patch.object(sv, "_today", return_value="2026-11-24"):
            rc, out, err, _ = _run(
                _BASE_NO_END + ["--json"],
                collect_fn=_collect(sequence=_report_sequence()))
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["params"]["end"], "2026-11-24")


# ── 取数错误 rc=1 ────────────────────────────────────────────────────────

class StalenessSweepDataErrorsTest(unittest.TestCase):
    def _assert_data_error(self, argv=_BASE, needle=None, **kwargs):
        rc, out, err, calls = _run(argv, **kwargs)
        self.assertEqual(rc, 1, err)
        self.assertEqual(out, "")
        lines = err.strip().splitlines()
        self.assertTrue(lines, "rc=1 必须在 stderr 说明原因")
        self.assertTrue(lines[-1].startswith(sweep.ERROR_PREFIX), lines[-1])
        self.assertNotIn("Traceback", err)
        if needle:
            self.assertIn(needle, lines[-1])
        return calls

    def test_empty_calendar_is_rc1(self):
        self._assert_data_error(calendar=[], needle="交易日历不可用")

    def test_calendar_load_error_is_rc1(self):
        self._assert_data_error(
            calendar_error=RuntimeError("db down"),
            needle="读取交易日历失败")

    def test_end_before_calendar_is_rc1(self):
        self._assert_data_error(
            calendar=_TINY, truncate=False,
            argv=_BASE + ["--end", "2026-10-01"],
            needle="不足以定位窗口结束日")

    def test_no_measurement_days_is_rc1(self):
        # 只跑最新一个窗口；窗口里唯一一天没有 horizon 之后的日线。
        self._assert_data_error(
            argv=_BASE + [
                "--end", "2026-11-13",
                "--windows", "1",
                "--window-days", "1",
                "--horizon", "1",
            ],
            needle="没有可用的测量日")

    def test_no_bars_is_rc1(self):
        self._assert_data_error(bars=[], needle="都没有日线")

    def test_bars_load_error_is_rc1(self):
        self._assert_data_error(
            bars_error=RuntimeError("no bars"), needle="都没有日线")

    def test_all_windows_empty_is_rc1(self):
        collect = _collect(sequence=[[], [], []])
        rc, out, err, _ = _run(_BASE, collect_fn=collect)
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("没有任何窗口有可用的配对收益", err)
        self.assertIn("diff=None", err)
        self.assertNotIn("Traceback", err)

    def test_all_fresh_none_is_rc1(self):
        rows = [_row(fresh=None, pool=0.0) for _ in range(5)]
        self._assert_data_error(
            collect_fn=_collect(sequence=[rows, rows, rows]),
            needle="没有任何窗口有可用的配对收益")

    def test_collect_exception_is_rc1(self):
        def boom(*args, **kwargs):
            raise RuntimeError("boom")

        self._assert_data_error(
            collect_fn=boom, needle="运行失败：boom")

    def test_partial_window_still_reports(self):
        sequence = [
            [],
            [_row(fresh=1.0, pool=0.0) for _ in range(20)],
            [_row(fresh=1.0, pool=0.0) for _ in range(20)],
        ]
        rc, out, err, _ = _run(
            _BASE, collect_fn=_collect(sequence=sequence))
        self.assertEqual(rc, 0, err)
        self.assertIn("2/3 个窗口为正", out)
        self.assertIn("2/3 个窗口 CI 不含 0", out)
        self.assertIn("1 个窗口样本不足 10 天", out)


# ── 取数 / 计算接线 ───────────────────────────────────────────────────────

class StalenessSweepWiringTest(unittest.TestCase):
    def test_collect_called_once_per_window(self):
        collect = _collect()
        rc, out, err, _ = _run(_BASE, collect_fn=collect)
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(collect.calls), 3)

    def test_plan_carries_lag_days(self):
        collect = _collect()
        rc, out, err, _ = _run(_BASE, collect_fn=collect)
        self.assertEqual(rc, 0, err)
        plan = collect.calls[0]["plan"]
        calendar = _calendar_for("2026-11-24")
        for day, before in plan:
            self.assertEqual(before, sv.lag_day(calendar, day, 1))
        self.assertIsNotNone(plan[0][1])

    def test_control_none_passes_zero_draws(self):
        collect = _collect()
        rc, out, err, _ = _run(_BASE, collect_fn=collect)
        self.assertEqual(rc, 0, err)
        for call in collect.calls:
            self.assertEqual(call["control_draws"], 0)
            self.assertEqual(call["control_seed"], 20261124)

    def test_random5_passes_draws_and_seed(self):
        rows = [_row(fresh=1.0, pool=0.0, control=0.5)
                for _ in range(20)]
        collect = _collect(sequence=[rows, rows, rows])
        argv = _BASE + [
            "--control", "random5",
            "--control-draws", "9",
            "--control-seed", "11",
        ]
        rc, out, err, _ = _run(argv, collect_fn=collect)
        self.assertEqual(rc, 0, err)
        for call in collect.calls:
            self.assertEqual(call["control_draws"], 9)
            self.assertEqual(call["control_seed"], 11)

    def test_bars_loaded_from_earliest_measurement_day(self):
        calendar = _calendar_for("2026-11-24")
        ends = sweep.window_ends(calendar, "2026-11-24", 3, 5)
        plans = sweep.window_plans(calendar, ends, 15, 1, 1)
        expected = min(day for _, days in plans for day in days)
        rc, out, err, calls = _run(_BASE)
        self.assertEqual(rc, 0, err)
        self.assertEqual(
            calls["bars"],
            [(code, expected, "2026-11-24") for code in _CODES])

    def test_detect_instrument_type_called_per_loaded_code(self):
        rc, out, err, calls = _run(_BASE)
        self.assertEqual(rc, 0, err)
        self.assertEqual(calls["detect"], _CODES)

    def test_series_and_pairs_passed_to_collect(self):
        collect = _collect()
        rc, out, err, _ = _run(_BASE, collect_fn=collect)
        self.assertEqual(rc, 0, err)
        call = collect.calls[0]
        self.assertEqual(call["pairs"],
                         [(code, "stock") for code in _CODES])
        self.assertEqual(set(call["series"]), set(_CODES))

    def test_window_ends_are_trading_day_steps(self):
        rc, out, err, _ = _run(_BASE + ["--json"])
        self.assertEqual(rc, 0, err)
        ends = [window["end"] for window in json.loads(out)["windows"]]
        self.assertEqual(ends, ["2026-11-24", "2026-11-17", "2026-11-10"])

    def test_calendar_loader_receives_start_and_end(self):
        rc, out, err, calls = _run(_BASE)
        self.assertEqual(rc, 0, err)
        expected_start = sweep.calendar_start(
            "2026-11-24", 15, 5, 3, 1, 1)
        self.assertEqual(
            calls["calendar"], (expected_start, "2026-11-24"))

    def test_progress_has_one_line_per_window(self):
        rc, out, err, _ = _run(_BASE)
        self.assertEqual(rc, 0, err)
        lines = err.splitlines()
        self.assertEqual(len(lines), 3)
        for line in lines:
            self.assertRegex(line, r"^\[\d/3\] end=\d{4}-\d{2}-\d{2} ")


# ── 默认值 / 纯函数组装 ───────────────────────────────────────────────────

class StalenessSweepDefaultsTest(unittest.TestCase):
    def test_parser_defaults_match_spec(self):
        args = sweep.build_parser().parse_args(["--codes-file", "x"])
        self.assertEqual(args.window_days, 70)
        self.assertEqual(args.step_days, 70)
        self.assertEqual(args.windows, 12)
        self.assertEqual(args.lag, 5)
        self.assertEqual(args.horizon, 5)
        self.assertEqual(args.k, 5)
        self.assertEqual(args.control, "none")
        self.assertEqual(args.control_draws, 200)
        self.assertEqual(args.control_seed, 20261124)
        self.assertEqual(args.bootstrap_iters, 2000)
        self.assertFalse(args.json)
        self.assertIsNone(args.end)

    def test_help_mentions_window_days(self):
        text = sweep.build_parser().format_help()
        self.assertIn("--window-days", text)
        self.assertIn("--step-days", text)
        self.assertIn("--windows", text)


class StalenessSweepBuildTest(unittest.TestCase):
    def test_build_windows_rounds_floats(self):
        records = [{"end": "2026-11-24", "rows": 20}]
        blocks = [{
            "n": 15, "mean": 1.23456789, "sd": 0.0, "positive": 15,
            "t": None, "ci_low": 1.23456789, "ci_high": 1.23456789,
        }]
        window = sweep.build_windows(records, blocks)[0]
        self.assertEqual(window["mean"], 1.234568)
        self.assertEqual(window["ci_low"], 1.234568)
        self.assertEqual(tuple(window), sweep.WINDOW_KEYS)

    def test_build_windows_normalizes_negative_zero(self):
        records = [{"end": "2026-11-24", "rows": 1}]
        blocks = [{
            "n": 1, "mean": -0.0, "sd": None, "positive": 0,
            "t": None, "ci_low": None, "ci_high": None,
        }]
        window = sweep.build_windows(records, blocks)[0]
        self.assertEqual(window["mean"], 0.0)
        self.assertEqual(window["n"], 1)
        self.assertIsNone(window["ci_low"])

    def test_build_summary_counts_windows_without_ci(self):
        stats = {
            "windows": [
                {"ci_low": None, "ci_high": None},
                {"ci_low": 0.1, "ci_high": 0.2},
            ],
            "windows_total": 2,
            "windows_positive": 1,
            "windows_significant": 1,
            "pooled_n": 10,
            "pooled_mean": 0.5,
            "pooled_positive": 4,
            "window_mean": 0.25,
            "window_sd": 0.1,
            "window_t": 2.5,
        }
        summary = sweep.build_summary(stats)
        self.assertEqual(summary["windows_without_ci"], 1)
        self.assertEqual(summary["pooled_positive_share"], 0.4)
        self.assertEqual(tuple(summary), sweep.SWEEP_SUMMARY_KEYS)

    def test_build_summary_empty_stats(self):
        summary = sweep.build_summary({})
        self.assertEqual(summary["windows_total"], 0)
        self.assertEqual(summary["windows_without_ci"], 0)
        self.assertEqual(summary["pooled_n"], 0)
        self.assertIsNone(summary["pooled_positive_share"])
        self.assertIsNone(summary["pooled_mean"])

    def test_build_payload_orders_keys(self):
        payload = sweep.build_payload({}, [], {})
        self.assertEqual(list(payload), ["params", "windows", "summary"])
        self.assertEqual(tuple(payload["params"]), sweep.PARAM_KEYS)
        self.assertEqual(tuple(payload["summary"]), sweep.SWEEP_SUMMARY_KEYS)


# ── 日志 ──────────────────────────────────────────────────────────────────

class StalenessSweepLoggingTest(unittest.TestCase):
    def setUp(self):
        self.root = logging.getLogger()
        self.root_level = self.root.level
        self.noise_levels = {
            name: logging.getLogger(name).level
            for name in sv.NOISE_LOGGERS
        }

    def tearDown(self):
        self.root.setLevel(self.root_level)
        for name, level in self.noise_levels.items():
            logging.getLogger(name).setLevel(level)

    def test_quiet_logging_drops_root_to_error(self):
        self.root.setLevel(logging.WARNING)
        sweep.quiet_logging()
        self.assertEqual(self.root.level, logging.ERROR)
        for name in sv.NOISE_LOGGERS:
            self.assertEqual(logging.getLogger(name).level, logging.ERROR)

    def test_quiet_logging_keeps_higher_threshold(self):
        self.root.setLevel(logging.CRITICAL)
        sweep.quiet_logging()
        self.assertEqual(self.root.level, logging.CRITICAL)


if __name__ == "__main__":
    unittest.main()
