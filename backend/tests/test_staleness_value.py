"""``backend/scripts/staleness_value.py`` 的单测（纯 unittest + mock）。

打桩点
------
整套用例只碰到 CLI 的五个取数边界 —— ``staleness_value.load_codes`` /
``load_calendar`` / ``load_bars`` / ``evaluate_symbol`` / ``forward_return``
—— 所以不连 Mongo、不读真行情、不联网。纯函数（``measurement_days`` /
``bar_series`` / ``row_for`` 等）直接调用，不起进程。

日历只留工作日（2026-11-16 ~ 2026-12-01），并把「周末算不算交易日」从测试里
摘出去：窗口测试要数的是**日历下标**，混进周末只会让期望值难核对。

数值口径
--------
``forward_return`` 在多数用例里换成 ``_forward_from_close``：它把日线的
``close`` 列**当成**「该代码当天的未来 H 日收益」原样返回。这样期望值可以写死
（2.0 / -1.5 这种），不用为了凑出一个干净的百分比去反推价格。真接口另有
``test_real_forward_return_uses_percent`` 专门守：价格 100 → 110 必须得到 10.0。
"""
from __future__ import annotations

import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from backend.scripts import staleness_value as sv

#: 仓库根（backend/tests/xxx.py → 上两级）。
_ROOT = Path(__file__).resolve().parents[2]

#: 只含工作日的交易日历（12 天，下标 0 ~ 11）。
_CAL = [
    "2026-11-16", "2026-11-17", "2026-11-18", "2026-11-19", "2026-11-20",
    "2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27",
    "2026-11-30", "2026-12-01",
]

#: 基准用例的三个测量日（``--days 4 --lag 1 --horizon 2 --end 2026-11-30``）。
_MEASURED = ["2026-11-25", "2026-11-26", "2026-11-27"]

#: 基准用例的代码（前两只 = 前 K，后两只只进全池）。
_CODES = ["600001", "600002", "600003", "600004"]

#: 基准参数：days=4 才能让 11-25 落在窗口里（11-30 因 t+horizon 越界被排除）。
_ARGS = [
    "--codes-file", "pool.txt",
    "--days", "4",
    "--lag", "1",
    "--horizon", "2",
    "--k", "2",
    "--end", "2026-11-30",
]

#: 单个测量日（11-26）的窄用例。
_ONE_ARGS = [
    "--codes-file", "pool.txt",
    "--days", "1",
    "--lag", "0",
    "--horizon", "1",
    "--k", "1",
    "--end", "2026-11-26",
]


class _Doc:
    """让假 ``evaluate_symbol`` 原样返回一个对象（测「返回值不是 Mapping」）。"""

    def __init__(self, value):
        self.value = value


def _argv(*extra: str) -> list[str]:
    """基准参数 + 追加项（argparse 后写的覆盖先写的）。"""
    return _ARGS + list(extra)


def _prices(values, days=None) -> dict:
    """造一根日线：``{"date": [...], "close": [...]}``。"""
    return {
        "date": list(_MEASURED if days is None else days),
        "close": list(values),
    }


def _one(value, day: str = _MEASURED[1]) -> dict:
    """只覆盖一个交易日的日线（其余日期缺席 → 那天没有收益）。"""
    return {"date": [day], "close": [value]}


def _book(table) -> dict:
    """``{代码: [每天的数值]}`` → ``{代码: 日线}``（日期取 ``_MEASURED``）。"""
    return {code: _prices(values) for code, values in table.items()}


def _scores(*pairs) -> dict:
    """``(day, {代码: 分数})`` → ``{(代码, day): 分数}``。"""
    table: dict = {}
    for day, mapping in pairs:
        for code, value in mapping.items():
            table[(code, day)] = value
    return table


def _forward_from_close(dates, closes, day, horizon):
    """桩：把 ``close`` 列当成「该代码这天的未来 H 日收益」直接返回。

    ``forward_return`` 的签名里有 dates/closes 但没有「代码」，所以桩只能从
    日线本身取数 —— 这正好也验证了 ``bar_series`` 把日期和收盘价对齐了。
    """
    if day not in dates:
        return None
    return closes[dates.index(day)]


def _happy_scores() -> dict:
    """基准分数：11-24 的前两名是 C/D，其余三天是 A/B。"""
    return _scores(
        ("2026-11-24", {"600001": 0.1, "600002": 0.2,
                        "600003": 0.9, "600004": 0.8}),
        ("2026-11-25", {"600001": 0.9, "600002": 0.8,
                        "600003": 0.7, "600004": 0.6}),
        ("2026-11-26", {"600001": 0.8, "600002": 0.9,
                        "600003": 0.7, "600004": 0.6}),
        ("2026-11-27", {"600001": 0.4, "600002": 0.3,
                        "600003": 0.2, "600004": 0.1}),
    )


def _happy_bars() -> dict:
    """基准收益：前两名与全池的差距都恰好是 2 的倍数，均值可以手算。"""
    return _book({
        "600001": [2.0, 4.0, -2.0],
        "600002": [1.0, 2.0, 0.0],
        "600003": [-1.0, 0.0, 2.0],
        "600004": [-2.0, -2.0, 4.0],
    })


def _run(argv, *, codes=_CODES, calendar=_CAL, bars=None, scores=None,
         forward=_forward_from_close, on_eval=None, extra_patches=(),
         codes_error=None, calendar_error=None):
    """跑一次 ``sv.main(argv)``，五个取数边界全部打桩。

    返回 ``(rc, stdout, stderr)``。``forward=None`` 表示**不打桩**（走真接口）。
    """
    table = dict(scores if scores is not None else _happy_scores())
    bar_map = dict(bars if bars is not None else _happy_bars())
    out, err = io.StringIO(), io.StringIO()

    def fake_load_codes(path):
        if codes_error is not None:
            raise codes_error
        return list(codes)

    def fake_load_calendar(start, end):
        if calendar_error is not None:
            raise calendar_error
        return list(calendar)

    def fake_load_bars(code, start, end):
        return bar_map.get(code)

    def fake_evaluate(code, instrument_type, day):
        if on_eval is not None:
            on_eval(code, day)
        value = table.get((code, day))
        if isinstance(value, Exception):
            raise value
        if isinstance(value, _Doc):
            return value.value
        if isinstance(value, dict):
            return value
        return {"score": value}

    patches = [
        mock.patch.object(sv, "load_codes", fake_load_codes),
        mock.patch.object(sv, "load_calendar", fake_load_calendar),
        mock.patch.object(sv, "load_bars", fake_load_bars),
        mock.patch.object(sv, "detect_instrument_type", lambda code: "stock"),
        mock.patch.object(sv, "evaluate_symbol", fake_evaluate),
    ]
    if forward is not None:
        patches.append(mock.patch.object(sv, "forward_return", forward))
    patches.extend(extra_patches)

    level = logging.getLogger().level
    try:
        with _entered(patches):
            with redirect_stdout(out), redirect_stderr(err):
                code = sv.main(list(argv))
    finally:
        logging.getLogger().setLevel(level)
    return code, out.getvalue(), err.getvalue()


class _entered:
    """``with _entered([mock.patch(...)]) as ...``：按序 enter / exit。"""

    def __init__(self, patches):
        self._patches = list(patches)
        self._active = []

    def __enter__(self):
        for patch in self._patches:
            self._active.append(patch.__enter__())
        return self._active

    def __exit__(self, *exc_info):
        for patch in reversed(self._patches):
            patch.__exit__(*exc_info)
        return False


class _StalenessValueBase(unittest.TestCase):
    """公共脚手架：logging 现场保存/恢复 + 几个断言帮手。"""

    def setUp(self):
        self._levels = [(logging.getLogger(), logging.getLogger().level)]
        for name in sv.NOISE_LOGGERS:
            logger = logging.getLogger(name)
            self._levels.append((logger, logger.level))
            logger.setLevel(logging.NOTSET)

    def tearDown(self):
        for logger, level in self._levels:
            logger.setLevel(level)

    def _assert_usage_error(self, argv, needle):
        """rc 2：stderr 恰好一行、带前缀、不含 traceback，且 stdout 为空。"""
        code, out, err = _run(argv)
        self.assertEqual(code, 2, f"应当 rc 2，实际 {code}；stderr={err!r}")
        self.assertEqual(out, "", f"参数错时不该有 stdout：{out!r}")
        lines = [line for line in err.splitlines() if line]
        self.assertEqual(len(lines), 1, f"stderr 应只有一行：{err!r}")
        self.assertTrue(lines[0].startswith("分数稳定性："),
                        f"前缀不对：{lines[0]!r}")
        self.assertIn(needle, lines[0])
        self.assertNotIn("Traceback", err)

    def _json_of(self, argv, **kwargs):
        """跑 ``--json``，断言 rc 0 + 干净的 stderr，返回 ``(payload, 原文)``。"""
        code, out, err = _run(list(argv) + ["--json"], **kwargs)
        self.assertEqual(code, 0, f"应当成功，rc={code}；stderr={err!r}")
        self.assertEqual(err, "", f"成功时 stderr 应为空：{err!r}")
        return json.loads(out), out

    def _text_of(self, argv, **kwargs):
        code, out, err = _run(argv, **kwargs)
        self.assertEqual(code, 0, f"应当成功，rc={code}；stderr={err!r}")
        self.assertEqual(err, "", f"成功时 stderr 应为空：{err!r}")
        return out


class TestArgumentValidation(_StalenessValueBase):
    """参数不合法 / 清单读不到 → rc 2，且一行 stderr。"""

    def test_days_zero(self):
        self._assert_usage_error(_argv("--days", "0"), "--days")

    def test_days_negative(self):
        self._assert_usage_error(_argv("--days", "-3"), "--days")

    def test_lag_negative(self):
        self._assert_usage_error(_argv("--lag", "-1"), "--lag")

    def test_k_zero(self):
        self._assert_usage_error(_argv("--k", "0"), "--k")

    def test_horizon_zero(self):
        self._assert_usage_error(_argv("--horizon", "0"), "--horizon")

    def test_end_with_impossible_month(self):
        self._assert_usage_error(_argv("--end", "2026-13-01"), "--end")

    def test_end_with_impossible_day(self):
        self._assert_usage_error(_argv("--end", "2026-11-31"), "--end")

    def test_end_not_a_date(self):
        self._assert_usage_error(_argv("--end", "下周"), "--end")

    def test_days_not_an_integer(self):
        self._assert_usage_error(_argv("--days", "abc"), "--days")

    def test_codes_file_is_required(self):
        self._assert_usage_error(
            ["--days", "4", "--end", "2026-11-30"], "--codes-file")

    def test_codes_file_unreadable(self):
        code, out, err = _run(_ARGS, codes_error=FileNotFoundError("没有这个文件"))
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("读取代码清单失败", err)
        self.assertIn("没有这个文件", err)

    def test_codes_file_empty(self):
        code, out, err = _run(_ARGS, codes=[])
        self.assertEqual(code, 2, f"空清单该 rc 2，stderr={err!r}")
        self.assertEqual(out, "")
        self.assertEqual(len(err.splitlines()), 1, err)
        self.assertIn("代码清单为空", err)

    def test_validation_happens_before_reading_data(self):
        """参数错就立刻返回，不去碰清单/日历/日线。"""
        err = io.StringIO()
        with mock.patch.object(sv, "load_codes", mock.Mock()) as load_codes, \
                mock.patch.object(sv, "load_calendar", mock.Mock()) as calendar, \
                mock.patch.object(sv, "load_bars", mock.Mock()) as bars, \
                redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = sv.main(["--codes-file", "pool.txt", "--k", "0"])
        self.assertEqual(code, 2)
        load_codes.assert_not_called()
        calendar.assert_not_called()
        bars.assert_not_called()


class TestDataUnavailable(_StalenessValueBase):
    """取数不可用 → rc 1。"""

    def test_empty_calendar(self):
        code, out, err = _run(_ARGS, calendar=[])
        self.assertEqual(code, 1, f"空日历该 rc 1，stderr={err!r}")
        self.assertEqual(out, "")
        self.assertEqual(len(err.splitlines()), 1, err)
        self.assertIn("交易日历不可用", err)

    def test_calendar_failure(self):
        code, out, err = _run(_ARGS, calendar_error=RuntimeError("mongo 掉线"))
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(len(err.splitlines()), 1, err)
        self.assertTrue(err.startswith("分数稳定性："))
        self.assertIn("读取交易日历失败", err)
        self.assertNotIn("Traceback", err)

    def test_no_measurement_day_with_room_for_horizon(self):
        # 窗口只剩 11-30，它后面没有第 2 个交易日。
        code, out, err = _run(_argv("--days", "1"))
        self.assertEqual(code, 1, f"该 rc 1，stderr={err!r}")
        self.assertEqual(out, "")
        self.assertIn("没有可用的测量日", err)
        self.assertNotIn("Traceback", err)

    def test_no_measurement_day_with_enough_history(self):
        code, out, err = _run(_argv("--lag", "11"))
        self.assertEqual(code, 1, f"该 rc 1，stderr={err!r}")
        self.assertIn("没有可用的测量日", err)

    def test_all_codes_without_bars(self):
        code, out, err = _run(_ARGS, bars={})
        self.assertEqual(code, 1, f"该 rc 1，stderr={err!r}")
        self.assertEqual(out, "")
        self.assertIn("都没有日线", err)

    def test_empty_bar_table_counts_as_no_bars(self):
        code, out, err = _run(_ARGS, bars={code: {"date": [], "close": []}
                                         for code in _CODES})
        self.assertEqual(code, 1)
        self.assertIn("都没有日线", err)

    def test_unexpected_error_is_a_single_line(self):
        boom = mock.patch.object(sv, "collect",
                                 mock.Mock(side_effect=RuntimeError("内部炸了")))
        code, out, err = _run(_ARGS, extra_patches=[boom])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(len(err.splitlines()), 1, f"应只有一行：{err!r}")
        self.assertTrue(err.startswith("分数稳定性："))
        self.assertIn("内部炸了", err)
        self.assertNotIn("Traceback", err)


class TestMeasurementWindow(_StalenessValueBase):
    """测量日窗口：日历下标 + 两端余量。"""

    def test_window_is_the_last_days_before_end(self):
        self.assertEqual(
            sv.measurement_days(_CAL, 2, 0, 1, "2026-11-26"),
            ["2026-11-25", "2026-11-26"],
            "应当取 <= end 的最后两个交易日",
        )

    def test_days_after_end_are_ignored(self):
        self.assertEqual(
            sv.measurement_days(_CAL, 2, 0, 1, "2026-11-24"),
            ["2026-11-23", "2026-11-24"],
            "11-25 之后的交易日再完整也不能算进来",
        )

    def test_horizon_tail_is_excluded(self):
        self.assertEqual(
            sv.measurement_days(_CAL, 3, 0, 2, "2026-11-30"),
            ["2026-11-26", "2026-11-27"],
            "11-30 之后没有第 2 个交易日，必须排除",
        )

    def test_lag_head_is_excluded(self):
        self.assertEqual(
            sv.measurement_days(_CAL, 3, 9, 1, "2026-11-30"),
            ["2026-11-27", "2026-11-30"],
            "11-26 之前不够 9 个交易日，必须排除",
        )

    def test_zero_days_returns_empty(self):
        self.assertEqual(sv.measurement_days(_CAL, 0, 0, 1, "2026-11-30"), [])

    def test_zero_lag_needs_no_history(self):
        self.assertEqual(
            sv.measurement_days(_CAL, 1, 0, 1, _CAL[0]), [_CAL[0]],
            "lag=0 时日历第一天就该可用",
        )

    def test_positive_lag_needs_history(self):
        self.assertEqual(sv.measurement_days(_CAL, 1, 1, 1, _CAL[0]), [])

    def test_lag_day_steps_back_by_trading_days(self):
        self.assertEqual(sv.lag_day(_CAL, "2026-11-26", 2), "2026-11-24")
        self.assertEqual(sv.lag_day(_CAL, "2026-11-26", 1), "2026-11-25")

    def test_lag_day_returns_none_without_arm(self):
        self.assertIsNone(sv.lag_day(_CAL, "2026-11-26", 0))
        self.assertIsNone(sv.lag_day(_CAL, "2026-11-26", 99))
        self.assertIsNone(sv.lag_day(_CAL, "2021-01-04", 1))

    def test_rows_are_ascending(self):
        payload, _ = self._json_of(_ARGS)
        days = [row["day"] for row in payload["rows"]]
        self.assertEqual(days, _MEASURED)
        self.assertEqual(days, sorted(days))

    def test_first_calendar_day_runs_with_zero_lag(self):
        payload, _ = self._json_of(
            ["--codes-file", "pool.txt", "--days", "1", "--lag", "0",
             "--horizon", "1", "--k", "1", "--end", _CAL[0]],
            bars={"600001": _one(1.0, _CAL[0])},
            scores=_scores((_CAL[0], {"600001": 1.0})),
        )
        self.assertEqual([row["day"] for row in payload["rows"]], [_CAL[0]])

    def test_first_calendar_day_fails_with_positive_lag(self):
        code, _, err = _run(
            ["--codes-file", "pool.txt", "--days", "1", "--lag", "1",
             "--horizon", "1", "--k", "1", "--end", _CAL[0]],
            bars={"600001": _one(1.0, _CAL[0])},
            scores=_scores((_CAL[0], {"600001": 1.0})),
        )
        self.assertEqual(code, 1, f"该 rc 1，stderr={err!r}")
        self.assertIn("没有可用的测量日", err)

    def test_calendar_window_covers_days_lag_horizon(self):
        """``start = end - (days + lag + horizon) * 3`` 个自然日。"""
        loader = mock.Mock(return_value=list(_CAL))
        err = io.StringIO()
        with mock.patch.object(sv, "load_calendar", loader), \
                mock.patch.object(sv, "load_codes", lambda path: ["600001"]), \
                mock.patch.object(sv, "load_bars",
                                  lambda code, start, end: None), \
                redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = sv.main(_argv("--days", "10", "--lag", "7", "--horizon", "3"))
        self.assertEqual(code, 1, f"没有日线该 rc 1，stderr={err!r}")
        start, end = loader.call_args.args
        self.assertEqual(end, "2026-11-30")
        self.assertEqual(start,
                         (date(2026, 11, 30) - timedelta(days=60)).isoformat())


class TestNumbers(_StalenessValueBase):
    """选票与收益的口径。"""

    def test_happy_path_rows(self):
        payload, _ = self._json_of(_ARGS)
        self.assertEqual(payload["rows"], [
            {"day": "2026-11-25", "fresh": 1.5, "stale": -1.5,
             "pool": 0.0, "overlap": 0},
            {"day": "2026-11-26", "fresh": 3.0, "stale": 3.0,
             "pool": 1.0, "overlap": 2},
            {"day": "2026-11-27", "fresh": -1.0, "stale": -1.0,
             "pool": 1.0, "overlap": 2},
        ])

    def test_happy_path_summary(self):
        payload, _ = self._json_of(_ARGS)
        self.assertEqual(payload["summary"], {
            "days": 3,
            "usable": 3,
            "fresh_mean": 1.166667,
            "stale_mean": 0.166667,
            "pool_mean": 0.666667,
            "fresh_excess": 0.5,
            "stale_excess": -0.5,
            "decay": 1.0,
            "overlap_mean": 1.333333,
        })

    def test_top_code_is_the_highest_score(self):
        """k=1：分数最高的那只决定 fresh。"""
        payload, _ = self._json_of(
            _ONE_ARGS,
            bars={"600001": _one(-1.0), "600002": _one(5.0)},
            scores=_scores(("2026-11-26", {"600001": 9.0, "600002": 1.0})),
        )
        self.assertEqual(payload["rows"][0]["fresh"], -1.0,
                         "600001 分数更高，fresh 应当是它的收益")

    def test_ties_break_by_code_ascending(self):
        """同分取代码小的那只（否则同一份数据两次运行可能选出不同的票）。"""
        payload, _ = self._json_of(
            _ONE_ARGS,
            bars={"600001": _one(-1.0), "600002": _one(5.0)},
            scores=_scores(("2026-11-26", {"600001": 5.0, "600002": 5.0})),
        )
        self.assertEqual(payload["rows"][0]["fresh"], -1.0,
                         "同分时应当选 600001（代码升序）")

    def test_invalid_scores_are_ignored(self):
        payload, _ = self._json_of(
            _ONE_ARGS,
            bars={"600001": _one(-1.0), "600002": _one(2.0),
                  "600003": _one(9.0), "600004": _one(4.0)},
            scores=_scores(("2026-11-26", {
                "600001": None,
                "600002": "not-a-number",
                "600003": float("nan"),
                "600004": 2.0,
            })),
        )
        self.assertEqual(payload["rows"][0]["fresh"], 4.0,
                         "只有 600004 的分数可用")

    def test_document_without_score_is_ignored(self):
        payload, _ = self._json_of(
            _ONE_ARGS,
            bars={"600001": _one(-1.0), "600002": _one(2.0)},
            scores=_scores(("2026-11-26", {"600001": _Doc(["不是字典"]),
                                           "600002": 1.0})),
        )
        self.assertEqual(payload["rows"][0]["fresh"], 2.0)

    def test_score_doc_without_score_key_does_not_crash(self):
        payload, _ = self._json_of(
            _ARGS,
            scores={**_happy_scores(),
                    ("600004", "2026-11-25"): {"error": "无数据"}},
        )
        self.assertEqual(len(payload["rows"]), 3)
        self.assertEqual(payload["rows"][0]["fresh"], 1.5)

    def test_evaluate_failure_drops_only_that_code(self):
        payload, _ = self._json_of(
            _ARGS,
            scores={**_happy_scores(),
                    ("600001", "2026-11-26"): RuntimeError("单只炸了")},
        )
        row = payload["rows"][1]
        self.assertEqual(row["day"], "2026-11-26")
        self.assertEqual(row["fresh"], 1.0,
                         "600001 缺席后前两名是 600002/600003")
        self.assertEqual(row["overlap"], 1)
        self.assertEqual(payload["rows"][0]["fresh"], 1.5,
                         "别的日子不受影响")

    def test_pool_includes_code_without_score(self):
        """600004 没有分数，但有日线 —— 全池必须算它。"""
        scores = {(code, day): value
                  for (code, day), value in _happy_scores().items()
                  if code != "600004"}
        payload, _ = self._json_of(_ARGS, scores=scores)
        self.assertEqual(payload["rows"][0]["pool"], 0.0,
                         "池子是 4 只：(2+1-1-2)/4 = 0")

    def test_pool_excludes_code_without_bars(self):
        payload, _ = self._json_of(
            _ARGS,
            codes=_CODES + ["600009"],
            scores={**_happy_scores(),
                    ("600009", "2026-11-25"): 99.0},
        )
        self.assertEqual(payload["rows"][0]["pool"], 0.0,
                         "没有日线的代码不进池子")
        self.assertEqual(payload["rows"][0]["fresh"], 1.5,
                         "它也不该被选进前 K")

    def test_lag_zero_leaves_stale_and_overlap_null(self):
        payload, _ = self._json_of(_argv("--lag", "0"))
        for row in payload["rows"]:
            self.assertIsNone(row["stale"], row)
            self.assertIsNone(row["overlap"], row)
        self.assertIsNone(payload["summary"]["stale_mean"])
        self.assertIsNone(payload["summary"]["stale_excess"])
        self.assertIsNone(payload["summary"]["decay"])
        self.assertIsNone(payload["summary"]["overlap_mean"])
        self.assertEqual(payload["summary"]["usable"], 3,
                         "可用天数只看 fresh")

    def test_lag_zero_does_not_evaluate_the_lag_day(self):
        seen: set = set()
        self._json_of(_argv("--lag", "0"),
                      on_eval=lambda code, day: seen.add(day))
        self.assertEqual(sorted(seen), _MEASURED,
                         "lag=0 不该去算 11-24 的分数")

    def test_lag_arm_evaluates_the_shifted_day(self):
        seen: set = set()
        self._json_of(_ARGS, on_eval=lambda code, day: seen.add(day))
        self.assertEqual(sorted(seen), sorted(_MEASURED + ["2026-11-24"]),
                         "测量日 + 各自的滞后日")

    def test_missing_return_only_shrinks_the_denominator(self):
        """前 K 里有一只没有收益 → 均值只用剩下的，不补 0。"""
        payload, _ = self._json_of(
            _ONE_ARGS + ["--k", "2"],
            bars={"600001": _one(1.0, "2026-11-25"),   # 11-26 没有这一行
                  "600002": _one(4.0),
                  "600003": _one(-4.0)},
            scores=_scores(("2026-11-26", {"600001": 3.0, "600002": 2.0,
                                           "600003": 1.0})),
        )
        row = payload["rows"][0]
        self.assertEqual(row["fresh"], 4.0, "只对 600002 取均值")
        self.assertEqual(row["pool"], 0.0, "全池 = (4 - 4) / 2")

    def test_all_returns_missing_gives_null(self):
        payload, _ = self._json_of(
            _ARGS, forward=lambda dates, closes, day, horizon: None)
        for row in payload["rows"]:
            self.assertIsNone(row["fresh"], row)
            self.assertIsNone(row["stale"], row)
            self.assertIsNone(row["pool"], row)
        self.assertEqual([row["overlap"] for row in payload["rows"]], [0, 2, 2],
                         "重合只看代码，不看收益")
        summary = payload["summary"]
        self.assertEqual(summary["days"], 3)
        self.assertEqual(summary["usable"], 0)
        for key in ("fresh_mean", "stale_mean", "pool_mean", "fresh_excess",
                    "stale_excess", "decay"):
            self.assertIsNone(summary[key], key)

    def test_real_forward_return_uses_percent(self):
        """不桩 forward_return：价格 100 → 110 必须得到 10.0（百分比）。"""
        payload, _ = self._json_of(
            ["--codes-file", "pool.txt", "--days", "1", "--lag", "0",
             "--horizon", "1", "--k", "1", "--end", "2026-11-26"],
            forward=None,
            bars={
                "600001": {"date": ["2026-11-25", "2026-11-26", "2026-11-27"],
                           "close": [100.0, 100.0, 110.0]},
                "600002": {"date": ["2026-11-25", "2026-11-26", "2026-11-27"],
                           "close": [200.0, 200.0, 190.0]},
            },
            scores=_scores(("2026-11-26", {"600001": 1.0, "600002": 2.0})),
        )
        row = payload["rows"][0]
        self.assertEqual(row["fresh"], -5.0, "600002 分数高：200 → 190")
        self.assertEqual(row["pool"], 2.5, "(+10 - 5) / 2")

    def test_bars_are_sorted_before_forward(self):
        """日线乱序 + 坏日期：喂给 forward 的必须是排序后、成对对齐的序列。"""
        seen: list = []

        def forward(dates, closes, day, horizon):
            seen.append((list(dates), list(closes)))
            return _forward_from_close(dates, closes, day, horizon)

        self._json_of(
            _ONE_ARGS,
            forward=forward,
            bars={"600001": {"date": ["2026-11-27", "bad", "2026-11-25",
                                      "2026-11-26"],
                             "close": [5.0, 99.0, 3.0, 4.0]}},
            scores=_scores(("2026-11-26", {"600001": 1.0})),
        )
        dates, closes = seen[0]
        self.assertEqual(dates, ["2026-11-25", "2026-11-26", "2026-11-27"])
        self.assertEqual(closes, [3.0, 4.0, 5.0],
                         "99.0 的日期非法，应当整行丢掉")

    def test_bar_series_keeps_none_close_for_alignment(self):
        dates, closes = sv.bar_series({
            "date": ["2026-11-25", "2026-11-26", "2026-11-27"],
            "close": [1.0, None, 3.0],
        })
        self.assertEqual(dates, ["2026-11-25", "2026-11-26", "2026-11-27"])
        self.assertEqual(closes, [1.0, None, 3.0],
                         "收盘价缺失要占位，不能把后面的价格前移")

    def test_bar_series_reads_a_dataframe(self):
        import pandas as pd             # 仓库自带依赖，只在需要的那条用例里 import

        frame = pd.DataFrame({
            "date": ["2026-11-26", "2026-11-25"],
            "close": [2.0, 1.0],
            "open": [0.0, 0.0],
        })
        self.assertEqual(sv.bar_series(frame),
                         (["2026-11-25", "2026-11-26"], [1.0, 2.0]))

    def test_bar_series_handles_none_and_empty(self):
        self.assertEqual(sv.bar_series(None), ([], []))
        self.assertEqual(sv.bar_series({"date": [], "close": []}), ([], []))
        self.assertEqual(sv.bar_series({"date": ["2026-11-25"]}), ([], []))

    def test_k_larger_than_the_pool(self):
        payload, _ = self._json_of(_argv("--k", "10"))
        self.assertEqual(payload["rows"][0]["fresh"], 0.0,
                         "全取 4 只：(2+1-1-2)/4 = 0")


class TestOutput(_StalenessValueBase):
    """文本与 JSON 的形状、确定性。"""

    def test_json_shape_and_key_order(self):
        payload, text = self._json_of(_ARGS)
        self.assertEqual(list(payload), ["params", "rows", "summary"],
                         "顶层键序固定")
        self.assertEqual(list(payload["params"]),
                         ["end", "days", "lag", "horizon", "k", "codes_file"],
                         "默认（--control none）参数键与改动前完全一致："
                         "控制臂三项只在开启时出现，保证 --json 逐字节可比")
        self.assertEqual(payload["params"], {
            "end": "2026-11-30",
            "days": 4,
            "lag": 1,
            "horizon": 2,
            "k": 2,
            "codes_file": "pool.txt",
        })
        self.assertEqual(list(payload["rows"][0]), list(sv.ROW_KEYS),
                         "行键序固定")
        self.assertEqual(list(payload["summary"]), list(sv.SUMMARY_KEYS),
                         "汇总键序固定")
        self.assertTrue(text.endswith("\n"), "JSON 后面要有一个换行")

    def test_json_is_byte_identical_across_two_runs(self):
        _, first = self._json_of(_ARGS)
        _, second = self._json_of(_ARGS)
        self.assertEqual(first, second, "同一份输入两次运行必须逐字节一致")

    def test_json_has_no_nan_or_infinity(self):
        payload, text = self._json_of(
            _ARGS, forward=lambda dates, closes, day, horizon: None)
        for token in ("NaN", "Infinity", "-Infinity", "nan", "inf"):
            self.assertNotIn(token, text, f"JSON 里不该出现 {token}")
        self.assertIn("null", text)
        self.assertIsNone(payload["rows"][0]["fresh"])

    def test_json_does_not_shape_depend_on_lag(self):
        payload, _ = self._json_of(_argv("--lag", "0"))
        self.assertEqual(set(payload), {"params", "rows", "summary"})
        self.assertEqual(set(payload["rows"][0]), set(sv.ROW_KEYS))

    def test_text_report_has_header_table_and_summary(self):
        out = self._text_of(_ARGS)
        first, second = out.splitlines()[0], out.splitlines()[1]
        self.assertEqual(first, "分数稳定性的经济价值（前 K 只 vs 全池；收益单位 %）")
        self.assertEqual(second, "参数：end=2026-11-30  days=4  lag=1  "
                                 "horizon=2  k=2  codes=pool.txt")
        self.assertIn("汇总：天数 3（可用 3）", out)
        self.assertIn("fresh +1.17 vs pool +0.67 => 超额 +0.50", out)
        self.assertIn("stale +0.17 => 超额 -0.50", out)
        self.assertIn("前 K 重合均值 +1.33", out)
        self.assertIn("2026-11-25     +1.50   -1.50   +0.00        0", out)

    def test_text_report_is_deterministic(self):
        self.assertEqual(self._text_of(_ARGS), self._text_of(_ARGS))

    def test_text_report_marks_missing_values(self):
        out = self._text_of(_argv("--lag", "0"))
        self.assertIn("None", out, "stale 缺值要显示 None")
        self.assertIn("      stale None => 超额 None", out)


class TestControlArm(_StalenessValueBase):
    """随机对照臂（``--control random5``）：默认关闭、开启只做加法、可复现。

    对照臂的口径是「从当天有有效收益的代码里随机抽 K 只」；这里用
    ``_happy_bars`` 的 4 只 × 3 天做样本，所以 ``control`` 只可能落在
    当天收益的极值之间 —— 这条不依赖随机数就能断言。
    """

    #: 每天随机 K 只的均值必然落在「当天有收益的代码」的极值之间。
    _CONTROL_BOUNDS = {
        "2026-11-25": (-1.5, 1.5),   # 收益 2/1/-1/-2，抽 2 只
        "2026-11-26": (-1.0, 3.0),   # 收益 4/2/0/-2，抽 2 只
        "2026-11-27": (-1.0, 3.0),   # 收益 -2/0/2/4，抽 2 只
    }

    def test_default_summary_has_only_the_nine_keys(self):
        payload, _ = self._json_of(_ARGS)
        self.assertEqual(list(payload["summary"]), list(sv.SUMMARY_KEYS))
        self.assertEqual(len(payload["summary"]), 9)
        for key in ("control_mean", "fresh_vs_control"):
            self.assertNotIn(key, payload["summary"],
                             f"默认关闭时 summary 不该有 {key}")

    def test_default_rows_have_no_control_keys(self):
        payload, _ = self._json_of(_ARGS)
        for row in payload["rows"]:
            self.assertEqual(list(row), list(sv.ROW_KEYS))
            self.assertNotIn("control", row)
            self.assertNotIn("control_sd", row)

    def test_default_text_has_no_control(self):
        out = self._text_of(_ARGS)
        self.assertNotIn("control", out, "默认关闭时文本里不该出现 control")
        self.assertNotIn("随机对照", out)
        self.assertEqual(out.splitlines()[1],
                         "参数：end=2026-11-30  days=4  lag=1  horizon=2  "
                         "k=2  codes=pool.txt",
                         "参数行不该多出 control=… 尾巴")

    def test_default_params_record_control_settings(self):
        self.assertEqual(sv.DEFAULT_CONTROL, "none")
        self.assertEqual(sv.DEFAULT_CONTROL_DRAWS, 20)
        self.assertEqual(sv.DEFAULT_CONTROL_SEED, 20261124)
        payload, _ = self._json_of(_ARGS)
        self.assertNotIn("control", payload["params"],
                         "默认关闭时 params 不记控制臂设置，--json 与改动前逐字节一致")
        enabled, _ = self._json_of(_ARGS + ["--control", "random5"])
        self.assertEqual(enabled["params"]["control"], "random5")
        self.assertEqual(enabled["params"]["control_draws"],
                         sv.DEFAULT_CONTROL_DRAWS)
        self.assertEqual(enabled["params"]["control_seed"],
                         sv.DEFAULT_CONTROL_SEED)

    def test_random5_appends_control_keys_after_summary_keys(self):
        payload, _ = self._json_of(_ARGS + ["--control", "random5"])
        summary = payload["summary"]
        self.assertEqual(
            list(summary),
            list(sv.SUMMARY_KEYS) + ["control_mean", "fresh_vs_control"],
            "控制键必须按 CONTROL_SUMMARY_KEYS 的顺序追加在末尾")
        self.assertIsNotNone(summary["control_mean"])
        self.assertAlmostEqual(
            summary["fresh_vs_control"],
            summary["fresh_mean"] - summary["control_mean"],
            delta=2e-6,
            msg="fresh_vs_control 必须是 fresh_mean - control_mean")

    def test_random5_rows_carry_control_and_sd(self):
        payload, _ = self._json_of(_ARGS + ["--control", "random5"])
        expected = list(sv.ROW_KEYS) + ["control", "control_sd"]
        for row in payload["rows"]:
            self.assertEqual(list(row), expected,
                             "对照臂的两个键追加在行尾")
            self.assertIsInstance(row["control"], float, row)
            self.assertIsInstance(row["control_sd"], float, row)
            self.assertGreaterEqual(row["control_sd"], 0.0, row)

    def test_random5_control_is_within_pool_bounds(self):
        payload, _ = self._json_of(_ARGS + ["--control", "random5"])
        for row in payload["rows"]:
            low, high = self._CONTROL_BOUNDS[row["day"]]
            self.assertGreaterEqual(row["control"], low, row)
            self.assertLessEqual(row["control"], high, row)

    def test_random5_with_k_equal_to_pool_takes_everything(self):
        """有效代码 <= K 时只取一次：control 就是全池均值，没有抽样波动。"""
        payload, _ = self._json_of(
            _ARGS + ["--control", "random5", "--k", "4"])
        for row in payload["rows"]:
            self.assertEqual(row["control"], row["pool"], row)
            self.assertIsNone(row["control_sd"], row)

    def test_random5_json_is_byte_identical_across_two_runs(self):
        argv = _ARGS + ["--control", "random5"]
        _, first = self._json_of(argv)
        _, second = self._json_of(argv)
        self.assertEqual(first, second,
                         "同一个种子连跑两次，--json 必须逐字节一致")
        self.assertEqual(self._text_of(argv), self._text_of(argv),
                         "文本报表同样要逐字节一致")

    def test_control_draws_zero_is_rejected(self):
        self._assert_usage_error(
            _argv("--control", "random5", "--control-draws", "0"),
            "--control-draws")

    def test_control_draws_negative_is_rejected(self):
        self._assert_usage_error(
            _argv("--control", "random5", "--control-draws", "-3"),
            "--control-draws")

    def test_control_seed_negative_is_rejected(self):
        self._assert_usage_error(
            _argv("--control", "random5", "--control-seed", "-1"),
            "--control-seed")

    def test_control_nonsense_is_rejected(self):
        self._assert_usage_error(_argv("--control", "nonsense"), "--control")

    def test_control_settings_are_ignored_when_disabled(self):
        """没开对照臂时，两个旋钮只是「记录下来的设置」，不该报错。"""
        payload, _ = self._json_of(
            _argv("--control", "none", "--control-draws", "0",
                  "--control-seed", "-1"))
        self.assertNotIn("control", payload["params"],
                         "关闭时 params 里不该出现控制臂三项")
        self.assertEqual(list(payload["summary"]), list(sv.SUMMARY_KEYS))
        self.assertNotIn("control", payload["rows"][0])

    def test_control_validation_happens_before_reading_data(self):
        err = io.StringIO()
        with mock.patch.object(sv, "load_codes", mock.Mock()) as load_codes, \
                mock.patch.object(sv, "load_calendar", mock.Mock()) as calendar, \
                mock.patch.object(sv, "load_bars", mock.Mock()) as bars, \
                redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = sv.main(["--codes-file", "pool.txt",
                            "--control", "random5", "--control-draws", "0"])
        self.assertEqual(code, 2)
        load_codes.assert_not_called()
        calendar.assert_not_called()
        bars.assert_not_called()
        self.assertIn("--control-draws", err.getvalue())

    def test_random5_without_any_return_keeps_null_control(self):
        code, out, err = _run(
            _ARGS + ["--control", "random5", "--json"],
            forward=lambda dates, closes, day, horizon: None)
        self.assertEqual(code, 0, f"控制臂没有有效收益不该整体失败：{err!r}")
        self.assertEqual(err, "")
        payload = json.loads(out)
        for row in payload["rows"]:
            self.assertIsNone(row["control"], row)
            self.assertIsNone(row["control_sd"], row)
        self.assertEqual(list(payload["summary"]), list(sv.SUMMARY_KEYS),
                         "控制臂没有有效值时不追加那两个汇总键")

    def test_random5_does_not_change_the_other_arms(self):
        plain, _ = self._json_of(_ARGS)
        controlled, _ = self._json_of(_ARGS + ["--control", "random5"])
        for left, right in zip(plain["rows"], controlled["rows"]):
            for key in ("day", "fresh", "stale", "pool", "overlap"):
                self.assertEqual(left[key], right[key],
                                 f"对照臂不该改动 {key}")
        for key in sv.SUMMARY_KEYS:
            self.assertEqual(plain["summary"][key], controlled["summary"][key],
                             f"对照臂不该改动汇总里的 {key}")

    def test_random5_adds_control_column_and_summary_line(self):
        def fake(returns, k, *, draws=20, seed=0):
            return 0.5, 0.25

        out = self._text_of(
            _ARGS + ["--control", "random5"],
            extra_patches=[mock.patch.object(sv, "random_control", fake)])
        self.assertIn("control=random5×20  seed=20261124", out,
                      "参数行末尾要标出对照臂与种子")
        header = [line for line in out.splitlines() if line.startswith("day")]
        self.assertEqual(len(header), 1, out)
        self.assertIn("control", header[0], "开了对照臂要加一列")
        self.assertIn("随机对照 +0.50（3 天）=> fresh 相对随机 +0.67（逐日配对 3 天）", out,
                      "汇总要多一行「随机对照 vs fresh」")

    def test_random5_end_to_end_uses_the_control_arm(self):
        def fake(returns, k, *, draws=20, seed=0):
            return 1.5, 0.5

        payload, _ = self._json_of(
            _ARGS + ["--control", "random5"],
            extra_patches=[mock.patch.object(sv, "random_control", fake)])
        self.assertEqual([row["control"] for row in payload["rows"]],
                         [1.5, 1.5, 1.5])
        self.assertEqual([row["control_sd"] for row in payload["rows"]],
                         [0.5, 0.5, 0.5])
        self.assertEqual(payload["summary"]["control_mean"], 1.5)
        self.assertAlmostEqual(payload["summary"]["fresh_vs_control"],
                               -0.333333, delta=2e-6)

    def test_row_for_without_control_has_no_control_key(self):
        row = sv.row_for("2026-11-26", {"600001": 1.0}, None,
                         {"600001": 2.0, "600002": -1.0}, 1)
        self.assertEqual(list(row), list(sv.ROW_KEYS))
        self.assertEqual(row["fresh"], 2.0)
        explicit = sv.row_for("2026-11-26", {"600001": 1.0}, None,
                              {"600001": 2.0, "600002": -1.0}, 1,
                              control_draws=0, control_seed=20261124)
        self.assertEqual(list(explicit), list(sv.ROW_KEYS),
                         "显式 control_draws=0 也不能写出 control 键")

    def test_row_for_with_control_uses_stable_seed(self):
        seen: dict = {}

        def fake(returns, k, *, draws=20, seed=0):
            seen.update(returns=dict(returns), k=k, draws=draws, seed=seed)
            return 1.23456789, 0.0000004

        with mock.patch.object(sv, "random_control", fake):
            row = sv.row_for("2026-11-26", {"600001": 1.0}, None,
                             {"600001": 2.0, "600002": -1.0}, 1,
                             control_draws=7, control_seed=99)

        self.assertEqual(seen["returns"], {"600001": 2.0, "600002": -1.0})
        self.assertEqual(seen["k"], 1)
        self.assertEqual(seen["draws"], 7)
        self.assertEqual(seen["seed"], sv.stable_seed(99, "2026-11-26"),
                         "逐日种子必须是 stable_seed(control_seed, day)")
        self.assertEqual(list(row), list(sv.ROW_KEYS) + ["control", "control_sd"])
        self.assertEqual(row["control"], 1.234568, "控制臂均值也要落 6 位")
        self.assertEqual(row["control_sd"], 0.0,
                         "4e-7 落 6 位是 0.0，而不是 -0.0 / None")

    def test_collect_passes_control_settings_through(self):
        seen: list = []

        def fake_row(day, fresh_scores, stale_scores, returns, k, **kwargs):
            seen.append((day, k, kwargs))
            return {"day": day}

        with mock.patch.object(sv, "row_for", fake_row):
            rows = sv.collect([("2026-11-26", None)], [], {}, 1, 2,
                              control_draws=5, control_seed=7)
        self.assertEqual(rows, [{"day": "2026-11-26"}])
        self.assertEqual(seen, [("2026-11-26", 2,
                                 {"control_draws": 5, "control_seed": 7})])


class TestNoise(_StalenessValueBase):
    """ETF 的「无主力资金流数据」不能刷到 stderr。"""

    def test_quiet_logging_lifts_root_level(self):
        logging.getLogger().setLevel(logging.DEBUG)
        sv.quiet_logging()
        self.assertEqual(logging.getLogger().level, logging.ERROR)
        for name in sv.NOISE_LOGGERS:
            self.assertGreaterEqual(logging.getLogger(name).level, logging.ERROR)

    def test_quiet_logging_never_lowers_the_level(self):
        logging.getLogger().setLevel(logging.CRITICAL)
        sv.quiet_logging()
        self.assertEqual(logging.getLogger().level, logging.CRITICAL,
                         "只压不抬：本来就安静就别放开")

    def test_etf_warning_does_not_reach_stderr(self):
        logging.getLogger().setLevel(logging.WARNING)
        noise = logging.getLogger("backend.engine.fund_flow")

        def warn(code, day):
            noise.warning("ETF %s 无主力资金流数据", code)

        code, out, err = _run(
            _ONE_ARGS,
            codes=["510300"],
            bars={"510300": _one(1.0)},
            scores=_scores(("2026-11-26", {"510300": 1.0})),
            on_eval=lambda code, day: warn(code, day),
        )
        self.assertEqual(code, 0, err)
        self.assertIn("分数稳定性的经济价值", out)
        self.assertEqual(err, "", f"stderr 只留自己的错误行：{err!r}")
        self.assertNotIn("无主力资金流数据", err)

    def test_warning_would_leak_without_quieting(self):
        """反向对照：不压日志级别时这条 warning 确实会落到 stderr。

        容器里整仓测试跑过之后，root 上可能已经有别的 handler（绑定在**真实**
        stderr 上），此时 `logging.warning` 不会自动接 `sys.stderr`，
        `redirect_stderr` 就抓不到记录。所以这里在回调里**显式挂一个指向当前
        sys.stderr 的 handler**，让对照组只验证「压静音确实有用」这件事本身。
        """
        logging.getLogger().setLevel(logging.WARNING)
        noise = logging.getLogger("backend.engine.fund_flow")
        noise.setLevel(logging.NOTSET)

        def warn(code, day):
            handler = logging.StreamHandler(sys.stderr)
            noise.addHandler(handler)
            try:
                noise.warning("ETF %s 无主力资金流数据", code)
            finally:
                noise.removeHandler(handler)

        with mock.patch.object(sv, "quiet_logging", lambda: None):
            code, _, err = _run(
                _ONE_ARGS,
                codes=["510300"],
                bars={"510300": _one(1.0)},
                scores=_scores(("2026-11-26", {"510300": 1.0})),
                on_eval=lambda code, day: warn(code, day),
            )
        self.assertEqual(code, 0)
        self.assertIn("无主力资金流数据", err,
                      "对照组必须真的漏出来，否则上一个用例是空转")


class TestCodesFileAndHygiene(_StalenessValueBase):
    """清单解析（走真的 basket_replay._read_codes）与模块卫生。"""

    def test_load_codes_parses_comments_and_remarks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "pool.txt")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("# 池子\n"
                             "600001\n"
                             "600002  # 行尾注释\n"
                             "600003,备注\n"
                             "\n"
                             "600001\n")
            self.assertEqual(sv.load_codes(path),
                             ["600001", "600002", "600003"],
                             "注释/逗号/重复行都要按口径处理")

    def test_load_codes_raises_for_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(OSError):
                sv.load_codes(os.path.join(tmp, "nope.txt"))

    def test_module_does_not_import_the_data_layer(self):
        script = (
            "import sys;"
            "import backend.scripts.staleness_value;"
            "print(','.join(n for n in "
            "('pymongo','qbot_strategies','pandas','requests') "
            "if n in sys.modules))"
        )
        proc = subprocess.run([sys.executable, "-c", script], cwd=str(_ROOT),
                              capture_output=True, text=True, timeout=180)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "",
                         "顶层不该 import 取数库（--help 也不该连库）")

    def test_source_has_no_write_side_effects(self):
        source = (Path(sv.__file__)).read_text(encoding="utf-8")
        for needle in ("insert_one", "update_one", "delete_one", "open(",
                       "date.today(", "requests."):
            self.assertNotIn(needle, source, f"只读工具不该出现 {needle!r}")


class TestScoreWiring(_StalenessValueBase):
    """打分入口的模块路径与「全天无分」的沉默失败（第 23 轮真机事故）。"""

    def test_evaluate_symbol_uses_the_engine_module(self):
        from backend.engine import qbot_strategies as qs

        seen = []

        def fake(code, instrument_type=None, **kwargs):
            seen.append((code, instrument_type, kwargs.get("as_of_date")))
            return {"score": 0.5}

        with mock.patch.object(qs, "evaluate_symbol", fake):
            doc = sv.evaluate_symbol("600001", "stock", "2026-11-24")

        self.assertEqual(doc, {"score": 0.5},
                         "代理必须真的走到 backend.engine.qbot_strategies")
        self.assertEqual(seen, [("600001", "stock", "2026-11-24")],
                         "as_of_date 必须是关键字传入")

    def test_wrong_module_path_is_caught_as_a_single_line(self):
        """把代理指到不存在的模块路径时，必须 rc 1 + 一行人话，而不是空表。"""
        table = {key: None for key in _happy_scores()}
        code, out, err = _run(["--codes-file", "pool.txt", "--lag", "5"],
                              scores=table)
        self.assertEqual(code, 1, f"全天无分必须 rc 1，实际 {code}；out={out!r}")
        self.assertEqual(out, "", "失败时不该打印一张全 None 的表")
        lines = [line for line in err.splitlines() if line]
        self.assertEqual(len(lines), 1, f"stderr 应只有一行：{err!r}")
        self.assertIn("打分都不可用", lines[0])
        self.assertIn("所有代码的分数都是 None", lines[0])
        self.assertNotIn("Traceback", err)

    def test_empty_scores_hint_is_none_when_any_score_exists(self):
        rows = [{"day": "2026-11-24", "fresh": 1.0, "stale": None}]
        with mock.patch.object(sv, "evaluate_symbol",
                               lambda code, itype, day: {"score": 0.5}):
            hint = sv.empty_scores_hint(rows, [("600001", "stock")],
                                        ["2026-11-24"])
        self.assertIsNone(hint)

    def test_empty_scores_hint_reports_the_exception(self):
        def boom(code, instrument_type, day):
            raise ImportError("cannot import name 'qbot_strategies'")

        with mock.patch.object(sv, "evaluate_symbol", boom):
            hint = sv.empty_scores_hint(
                [{"day": "2026-11-24", "fresh": None, "stale": None}],
                [("600001", "stock")], ["2026-11-24"])

        self.assertIsNotNone(hint)
        self.assertIn("ImportError", hint)
        self.assertIn("qbot_strategies", hint)


if __name__ == "__main__":
    unittest.main(verbosity=2)
