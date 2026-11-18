"""``backend/scripts/regime_calendar.py`` 的回归测试。

为什么不去连库：这个 CLI 的价值是「任何机器上一条命令复现同一组数字」，
所以逐日档位函数 ``as_of`` 必须可注入。这里所有用例都注入假 ``as_of``、
并用 ``mock.patch.object(bar_store, "load_bars", ...)`` 伪造日线，既不碰
Mongo 也不联网，跑测试不会因为行情断了而红。

失败策略也在用例里钉死：``as_of`` 抛异常向上抛（CLI 捕获成 rc=1 + 一行
stderr），「区间内没有交易日」才是 rc=0 + 「无数据」。
"""
import contextlib
import io
import json
import unittest
import unicodedata
from datetime import date, timedelta
from unittest import mock

from backend.engine import bar_store, market_regime
from backend.scripts import regime_calendar as cal

#: 真实读数的摘要形状（930 个交易日 / 385 / 272 / 273 / 52 天 / 45 天）。
REAL_SUMMARY = {
    "days": 930,
    "counts": {"防御": 385, "中性": 272, "进攻": 273},
    "shares": {"防御": 0.414, "中性": 0.292, "进攻": 0.294},
    "current": {
        "regime": "防御", "days": 52,
        "start_day": "2026-09-01", "end_day": "2026-11-06",
    },
    "longest_defense": {
        "regime": "防御", "days": 52,
        "start_day": "2026-09-01", "end_day": "2026-11-06",
    },
    "longest_allow": {
        "regime": "进攻", "days": 45,
        "start_day": "2024-05-10", "end_day": "2024-07-05",
    },
}


def _bars(*days: str) -> list[dict]:
    """模拟 ``load_bars`` 的行列表（只有 ``date`` 列被用到）。"""
    return [{"date": day} for day in days]


def _width(text: str) -> int:
    """终端显示宽度：CJK 算 2 列（与实现里的宽度口径一致）。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in text)


def _year_rows() -> list[dict]:
    """2023 年 242 天（防御 140 / 中性 67 / 进攻 35）+ 2024 年 2 天。

    刻意把 2024 的行放在前面：年份分组必须自己排序，不能依赖输入顺序。
    """
    rows: list[dict] = [
        {"day": "2024-01-02", "regime": "防御"},
        {"day": "2024-01-03", "regime": "进攻"},
    ]
    regimes = ["防御"] * 140 + ["中性"] * 67 + ["进攻"] * 35
    for index, regime in enumerate(regimes):
        day = date(2023, 1, 2) + timedelta(days=index)
        rows.append({"day": day.isoformat(), "regime": regime})
    return rows


class _Frame:
    """最小的 DataFrame 替身：只实现 ``columns`` 与 ``__getitem__``。"""

    def __init__(self, days: list[str], columns=("date", "close")):
        self.columns = columns
        self._days = days

    def __getitem__(self, key):
        if key != "date":
            raise KeyError(key)
        return self._days


class RegimeCalendarCollectTest(unittest.TestCase):
    """``collect_days()``：区间过滤、排序去重、注入 ``as_of``、失败策略。"""

    def test_filters_inclusive_range_and_calls_as_of_in_order(self):
        bars = _bars("2026-10-30", "2026-11-02", "2026-11-03",
                     "2026-11-06", "2026-11-09")
        seen: list[str] = []

        def fake(day: str) -> dict:
            seen.append(day)
            return {"regime": "防御", "allow_buy": False}

        with mock.patch.object(bar_store, "load_bars", return_value=bars):
            rows = cal.collect_days("2026-11-02", "2026-11-06", as_of=fake)

        self.assertEqual(seen, ["2026-11-02", "2026-11-03", "2026-11-06"])
        self.assertEqual([row["day"] for row in rows], seen)

    def test_sorts_and_deduplicates_bar_days(self):
        bars = _bars("2026-11-06", "2026-11-02", "2026-11-03", "2026-11-03")
        seen: list[str] = []

        def fake(day: str) -> dict:
            seen.append(day)
            return {"regime": "中性", "allow_buy": True}

        with mock.patch.object(bar_store, "load_bars", return_value=bars):
            rows = cal.collect_days("2026-11-02", "2026-11-06", as_of=fake)

        self.assertEqual(seen, ["2026-11-02", "2026-11-03", "2026-11-06"])
        self.assertEqual([row["day"] for row in rows], seen)

    def test_rows_carry_regime_and_allow_buy(self):
        def fake(day: str) -> dict:
            if day == "2026-11-03":
                return {"regime": "进攻", "allow_buy": True}
            return {"regime": "防御", "allow_buy": False}

        with mock.patch.object(
                bar_store, "load_bars",
                return_value=_bars("2026-11-02", "2026-11-03")):
            rows = cal.collect_days("2026-11-02", "2026-11-03", as_of=fake)

        self.assertEqual(rows, [
            {"day": "2026-11-02", "regime": "防御", "allow_buy": False},
            {"day": "2026-11-03", "regime": "进攻", "allow_buy": True},
        ])
        self.assertEqual(list(rows[0]), ["day", "regime", "allow_buy"])

    def test_uses_bar_key_from_market_regime(self):
        with mock.patch.object(bar_store, "load_bars", return_value=[]) as loader:
            cal.collect_days("2026-11-02", "2026-11-06",
                             as_of=lambda day: {"regime": "中性"})
        loader.assert_called_once_with(getattr(market_regime, "BAR_KEY", "IDX000300"))

    def test_default_as_of_is_market_regime(self):
        def fake(day: str) -> dict:
            return {"regime": "进攻", "allow_buy": True}

        with mock.patch.object(bar_store, "load_bars",
                               return_value=_bars("2026-11-06")), \
                mock.patch.object(market_regime, "regime_as_of",
                                  side_effect=fake) as judge:
            rows = cal.collect_days("2026-11-02", "2026-11-06")

        judge.assert_called_once_with("2026-11-06")
        self.assertEqual(rows, [
            {"day": "2026-11-06", "regime": "进攻", "allow_buy": True},
        ])

    def test_none_bars_mean_no_data(self):
        with mock.patch.object(bar_store, "load_bars", return_value=None):
            self.assertEqual(
                cal.collect_days("2026-11-02", "2026-11-06",
                                 as_of=lambda day: {"regime": "防御"}),
                [],
            )

    def test_empty_bars_mean_no_data(self):
        with mock.patch.object(bar_store, "load_bars", return_value=[]):
            self.assertEqual(
                cal.collect_days("2026-11-02", "2026-11-06",
                                 as_of=lambda day: {"regime": "防御"}),
                [],
            )

    def test_dataframe_like_input_is_accepted(self):
        frame = _Frame(["2026-11-02", "2026-11-06"])
        with mock.patch.object(bar_store, "load_bars", return_value=frame):
            rows = cal.collect_days(
                "2026-11-02", "2026-11-06",
                as_of=lambda day: {"regime": "防御", "allow_buy": False})
        self.assertEqual([row["day"] for row in rows],
                         ["2026-11-02", "2026-11-06"])

    def test_frame_without_date_column_means_no_data(self):
        frame = _Frame([], columns=("close",))
        with mock.patch.object(bar_store, "load_bars", return_value=frame):
            self.assertEqual(
                cal.collect_days("2026-11-02", "2026-11-06",
                                 as_of=lambda day: {"regime": "防御"}),
                [],
            )

    def test_mapping_of_dates_is_accepted(self):
        stored = {"date": ["2026-11-02"], "close": [4000.0]}
        with mock.patch.object(bar_store, "load_bars", return_value=stored):
            rows = cal.collect_days(
                "2026-11-02", "2026-11-06",
                as_of=lambda day: {"regime": "中性", "allow_buy": True})
        self.assertEqual([row["day"] for row in rows], ["2026-11-02"])

    def test_as_of_exception_propagates(self):
        def boom(day: str) -> dict:
            raise RuntimeError("档位计算失败")

        with mock.patch.object(bar_store, "load_bars",
                               return_value=_bars("2026-11-03")):
            with self.assertRaises(RuntimeError):
                cal.collect_days("2026-11-02", "2026-11-06", as_of=boom)

    def test_invalid_start_raises_value_error(self):
        with self.assertRaises(ValueError):
            cal.collect_days("2026-13-01", "2026-11-06",
                             as_of=lambda day: {"regime": "防御"})

    def test_start_after_end_raises_value_error(self):
        with self.assertRaises(ValueError):
            cal.collect_days("2026-11-06", "2026-11-02",
                             as_of=lambda day: {"regime": "防御"})

    def test_missing_allow_buy_falls_back_to_regime(self):
        def fake(day: str) -> dict:
            if day == "2026-11-02":
                return {"regime": "防御"}  # 没有 allow_buy 键
            return {"regime": "中性"}

        with mock.patch.object(bar_store, "load_bars",
                               return_value=_bars("2026-11-02", "2026-11-03")):
            rows = cal.collect_days("2026-11-02", "2026-11-03", as_of=fake)

        self.assertFalse(rows[0]["allow_buy"])
        self.assertTrue(rows[1]["allow_buy"])

    def test_non_mapping_verdict_becomes_unknown(self):
        with mock.patch.object(bar_store, "load_bars",
                               return_value=_bars("2026-11-02")):
            rows = cal.collect_days("2026-11-02", "2026-11-06",
                                    as_of=lambda day: None)
        self.assertEqual(rows, [
            {"day": "2026-11-02", "regime": "", "allow_buy": True},
        ])

    def test_duplicate_bar_days_call_as_of_once(self):
        calls: list[str] = []

        def fake(day: str) -> dict:
            calls.append(day)
            return {"regime": "中性", "allow_buy": True}

        with mock.patch.object(
                bar_store, "load_bars",
                return_value=_bars("2026-11-03", "2026-11-03", "2026-11-03")):
            cal.collect_days("2026-11-02", "2026-11-06", as_of=fake)
        self.assertEqual(calls, ["2026-11-03"])


class RegimeCalendarFormatTest(unittest.TestCase):
    """``format_calendar()``：三段结构、年度行、宽度。"""

    def test_total_line_matches_real_readout(self):
        self.assertIn(
            "区间 930 个交易日｜防御 385 (41%) / 中性 272 (29%) / 进攻 273 (29%)",
            cal.format_calendar(REAL_SUMMARY),
        )

    def test_has_total_year_longest_and_current_sections(self):
        text = cal.format_calendar(REAL_SUMMARY, _year_rows())
        lines = text.splitlines()
        self.assertTrue(lines[0].startswith("区间 930 个交易日｜"))
        self.assertIn("2023: 242 天｜防御 140 (58%) / 中性 67 (28%) / 进攻 35 (14%)",
                      lines)
        self.assertIn("最长防御：52 天（2026-09-01 ~ 2026-11-06）", lines)
        self.assertIn("最长可买：45 天（2024-05-10 ~ 2024-07-05）", lines)
        self.assertIn("当前：防御 52 天（2026-09-01 ~ 2026-11-06）", lines)

    def test_year_lines_are_sorted_regardless_of_input_order(self):
        lines = cal.format_calendar(REAL_SUMMARY, _year_rows()).splitlines()
        years = [line[:4] for line in lines if line[:4].isdigit()]
        self.assertEqual(years, ["2023", "2024"])
        self.assertIn("2024: 2 天｜防御 1 (50%) / 中性 0 (0%) / 进攻 1 (50%)", lines)

    def test_rows_none_omits_year_lines(self):
        text = cal.format_calendar(REAL_SUMMARY)
        self.assertNotIn("2023:", text)
        self.assertEqual(len(text.splitlines()), 4)

    def test_zero_days_returns_empty_text(self):
        self.assertEqual(cal.format_calendar({"days": 0}), "无数据")
        self.assertEqual(cal.format_calendar({}), "无数据")
        self.assertEqual(cal.format_calendar(None), "无数据")

    def test_malformed_summary_does_not_raise(self):
        text = cal.format_calendar({
            "days": 5,
            "counts": None,
            "shares": "bad",
            "current": "bad",
            "longest_defense": {"days": 3},
        })
        self.assertIn("区间 5 个交易日｜防御 0 (0%)", text)
        self.assertIn("最长可买：无", text)
        self.assertIn("当前：无", text)

    def test_every_line_fits_100_columns(self):
        text = cal.format_calendar(REAL_SUMMARY, _year_rows())
        for line in text.splitlines():
            self.assertLessEqual(_width(line), 100, line)
            self.assertLessEqual(len(line), 100, line)

    def test_overlong_line_is_truncated_with_ellipsis(self):
        summary = dict(REAL_SUMMARY)
        summary["current"] = {
            "regime": "防御" * 60,
            "days": 3,
            "start_day": "2026-11-04",
            "end_day": "2026-11-06",
        }
        text = cal.format_calendar(summary)
        current_line = [line for line in text.splitlines() if line.startswith("当前：")][0]
        self.assertLessEqual(_width(current_line), 100)
        self.assertTrue(current_line.endswith("…"))

    def test_embedded_newlines_are_collapsed(self):
        summary = dict(REAL_SUMMARY)
        summary["current"] = {
            "regime": "防御\n第二行",
            "days": 3,
            "start_day": "2026-11-04",
            "end_day": "2026-11-06",
        }
        text = cal.format_calendar(summary)
        self.assertEqual(len(text.splitlines()), 4)
        self.assertIn("当前：防御 第二行 3 天", text)


class RegimeCalendarJsonTest(unittest.TestCase):
    """``build_json()``：固定键序、与摘要同值、缺字段归一。"""

    def test_top_level_key_order_is_fixed(self):
        payload = cal.build_json(REAL_SUMMARY)
        self.assertEqual(
            list(payload),
            ["days", "counts", "shares", "current",
             "longest_defense", "longest_allow"],
        )

    def test_nested_key_order_is_fixed(self):
        payload = cal.build_json(REAL_SUMMARY)
        self.assertEqual(list(payload["counts"]), ["防御", "中性", "进攻"])
        self.assertEqual(list(payload["shares"]), ["防御", "中性", "进攻"])
        self.assertEqual(
            list(payload["current"]),
            ["regime", "days", "start_day", "end_day"],
        )

    def test_values_match_summary(self):
        payload = cal.build_json(REAL_SUMMARY)
        for key in ("days", "counts", "shares", "current",
                    "longest_defense", "longest_allow"):
            self.assertEqual(payload[key], REAL_SUMMARY[key])

    def test_empty_summary_has_full_structure(self):
        payload = cal.build_json({})
        self.assertEqual(payload["days"], 0)
        self.assertEqual(payload["counts"], {"防御": 0, "中性": 0, "进攻": 0})
        self.assertEqual(payload["shares"], {"防御": 0.0, "中性": 0.0, "进攻": 0.0})
        self.assertEqual(payload["current"],
                         {"regime": "", "days": 0, "start_day": "", "end_day": ""})

    def test_missing_shares_are_derived_from_counts(self):
        payload = cal.build_json({"days": 4,
                                  "counts": {"防御": 2, "中性": 1, "进攻": 1}})
        self.assertEqual(payload["shares"],
                         {"防御": 0.5, "中性": 0.25, "进攻": 0.25})

    def test_payload_is_json_serializable(self):
        text = json.dumps(cal.build_json(REAL_SUMMARY), ensure_ascii=False)
        self.assertIn("防御", text)
        self.assertEqual(json.loads(text)["days"], 930)


class RegimeCalendarMainTest(unittest.TestCase):
    """``main()``：退出码、stdout 内容、stderr 一行。"""

    def _run(self, argv, *, rows=None, error=None):
        stdout = io.StringIO()
        stderr = io.StringIO()
        collector = (mock.patch.object(cal, "collect_days", side_effect=error)
                     if error is not None
                     else mock.patch.object(cal, "collect_days", return_value=rows or []))
        with collector as mocked:
            with contextlib.redirect_stdout(stdout), \
                    contextlib.redirect_stderr(stderr):
                code = cal.main(argv)
        return code, stdout.getvalue(), stderr.getvalue(), mocked

    def test_normal_run_prints_calendar_and_returns_zero(self):
        rows = [
            {"day": "2026-11-02", "regime": "防御", "allow_buy": False},
            {"day": "2026-11-03", "regime": "防御", "allow_buy": False},
            {"day": "2026-11-04", "regime": "防御", "allow_buy": False},
        ]
        code, out, err, _ = self._run(
            ["--start", "2026-11-02", "--end", "2026-11-04"], rows=rows)
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertTrue(out.startswith("区间 3 个交易日｜防御 3 (100%)"))
        self.assertIn("当前：防御 3 天（2026-11-02 ~ 2026-11-04）", out)

    def test_json_flag_prints_valid_json(self):
        rows = [
            {"day": "2026-11-02", "regime": "防御", "allow_buy": False},
            {"day": "2026-11-03", "regime": "中性", "allow_buy": True},
        ]
        code, out, err, _ = self._run(
            ["--start", "2026-11-02", "--end", "2026-11-03", "--json"], rows=rows)
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        payload = json.loads(out)
        self.assertEqual(payload["days"], 2)
        self.assertEqual(payload["counts"]["防御"], 1)
        self.assertIn("防御", out)  # ensure_ascii=False，中文不是转义

    def test_invalid_date_returns_two_and_one_stderr_line(self):
        code, out, err, mocked = self._run(
            ["--start", "2026-13-01", "--end", "2026-11-06"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertIn("2026-13-01", err)
        mocked.assert_not_called()

    def test_missing_start_returns_two(self):
        code, out, err, mocked = self._run(["--end", "2026-11-06"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertEqual(len(err.strip().splitlines()), 1)
        mocked.assert_not_called()

    def test_missing_end_returns_two(self):
        code, out, err, _ = self._run(["--start", "2023-01-03"])
        self.assertEqual(code, 2)
        self.assertEqual(len(err.strip().splitlines()), 1)

    def test_start_after_end_returns_two(self):
        code, out, err, _ = self._run(
            ["--start", "2026-11-06", "--end", "2026-11-02"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("晚于", err)

    def test_empty_range_returns_zero_and_prints_no_data(self):
        code, out, err, _ = self._run(
            ["--start", "2026-11-07", "--end", "2026-11-08"], rows=[])
        self.assertEqual(code, 0)
        self.assertEqual(out, "无数据\n")
        self.assertEqual(err, "")

    def test_empty_range_json_returns_zero_and_zero_days(self):
        code, out, err, _ = self._run(
            ["--start", "2026-11-07", "--end", "2026-11-08", "--json"], rows=[])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(json.loads(out)["days"], 0)
        self.assertNotIn("无数据", out)

    def test_collect_failure_returns_one_and_one_stderr_line(self):
        code, out, err, _ = self._run(
            ["--start", "2026-11-02", "--end", "2026-11-06"],
            error=RuntimeError("数据库不可用"))
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertIn("数据库不可用", err)

    def test_unknown_flag_returns_two(self):
        code, _, _, _ = self._run(
            ["--start", "2026-11-02", "--end", "2026-11-06", "--bogus"])
        self.assertEqual(code, 2)

    def test_help_returns_zero(self):
        code, out, _, _ = self._run(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("--start", out)


if __name__ == "__main__":
    unittest.main()
