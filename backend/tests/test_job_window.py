# -*- coding: utf-8 -*-
"""``backend/engine/job_window.py`` 的离线单测（纯函数，不用 mock、不碰外部）。

四条约束（改这个文件时别破坏）
============================
1. **只传参、不打桩**：模块本身不连库、不读环境变量、不发网络、不打印，
   仓库也禁止用 ``unittest.mock.patch`` 去改它的行为。
2. **类名统一 ``JobWindow*`` 前缀**：``backend/tests/test_suite_integrity.py``
   要求全仓库 TestCase 类名唯一。
3. **不依赖本机时区**：``window_for`` 只看传入 ``datetime`` 的字段；下面所有
   时间字面量都是 naive datetime，日期写死 2026-11-16（周一）等。
4. **宽度独立复核**：本文件自带 ``_width``，不复用模块的私有宽度函数做断言；
   这样「CJK 算 2 列」的口径写错时测试才会红。

跑法：``python -m unittest backend.tests.test_job_window -v``
"""
import unicodedata
import unittest
from datetime import date, datetime, time, timedelta, timezone

from backend.engine import job_window as jw
from backend.schedule_spec import DEFAULT_SCHEDULE

# 2026-11-16 周一；11-17 周二；11-20 周五；11-21 周六；11-22 周日。
MONDAY = datetime(2026, 11, 16)
TUESDAY = datetime(2026, 11, 17)
FRIDAY = datetime(2026, 11, 20)
SATURDAY = datetime(2026, 11, 21)
SUNDAY = datetime(2026, 11, 22)

#: 固定文案里除 job / start / end 之外的显示宽度：49 列。
#: = 8（当前处在）+ 1（空格）+ 1（空格）+ 10（的调度窗口）+ 2（左括号）
#:   + 2（右括号）+ 1（en dash）+ 2（中文逗号）+ 12（重启会打断它）
#:   + 5（start）+ 5（end）。
_FIXED_WIDTH = 49


def _at(day, hour, minute=0):
    """同一天的指定时刻（naive，不做时区换算）。"""
    return day.replace(hour=hour, minute=minute)


def _width(text):
    """独立的显示宽度实现：East Asian Wide/Fullwidth 算 2 列。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in text)


def _fixture_windows():
    """三个手写窗口，边界写死，不经过 ``schedule_windows``。"""
    return [
        {"job": "post_market_data", "start": "15:25", "end": "15:40",
         "days": "mon-fri", "start_minutes": 925, "end_minutes": 940},
        {"job": "nightly_backup", "start": "23:50", "end": "00:20",
         "days": "*", "start_minutes": 1430, "end_minutes": 1460},
        {"job": "weekly_report", "start": "09:00", "end": "09:15",
         "days": "sat", "start_minutes": 540, "end_minutes": 555},
    ]


class JobWindowParseTest(unittest.TestCase):
    """parse_entry：合法项转三元组，非法项一律 None（不抛）。"""

    def test_parses_valid_entry(self):
        self.assertEqual(
            jw.parse_entry({"hour": 15, "minute": 25, "days": "mon-fri"}),
            (15, 25, "mon-fri"))

    def test_accepts_every_supported_days_value(self):
        for days in ("*", "mon-fri", "sat"):
            with self.subTest(days=days):
                self.assertEqual(
                    jw.parse_entry({"hour": 0, "minute": 0, "days": days}),
                    (0, 0, days))

    def test_midnight_and_last_minute_are_valid(self):
        self.assertEqual(
            jw.parse_entry({"hour": 0, "minute": 0, "days": "*"}),
            (0, 0, "*"))
        self.assertEqual(
            jw.parse_entry({"hour": 23, "minute": 59, "days": "sat"}),
            (23, 59, "sat"))

    def test_rejects_out_of_range_hour(self):
        for hour in (24, -1, 100):
            with self.subTest(hour=hour):
                self.assertIsNone(
                    jw.parse_entry({"hour": hour, "minute": 0, "days": "*"}))

    def test_rejects_out_of_range_minute(self):
        for minute in (60, -1, 100):
            with self.subTest(minute=minute):
                self.assertIsNone(
                    jw.parse_entry({"hour": 9, "minute": minute, "days": "*"}))

    def test_rejects_non_integer_clock_fields(self):
        for value in ("15", 15.0, 15.5, None):
            with self.subTest(value=value):
                self.assertIsNone(
                    jw.parse_entry({"hour": value, "minute": 0, "days": "*"}))
                self.assertIsNone(
                    jw.parse_entry({"hour": 9, "minute": value, "days": "*"}))

    def test_rejects_bool_clock_fields(self):
        # bool 是 int 的子类：True 会被当成 1，必须显式排掉。
        for field in ("hour", "minute"):
            for value in (True, False):
                entry = {"hour": 9, "minute": 0, "days": "*"}
                entry[field] = value
                with self.subTest(field=field, value=value):
                    self.assertIsNone(jw.parse_entry(entry))

    def test_rejects_non_string_days(self):
        for days in (5, None, True, ["mon-fri"]):
            with self.subTest(days=days):
                self.assertIsNone(
                    jw.parse_entry({"hour": 9, "minute": 0, "days": days}))

    def test_rejects_non_mapping_entry(self):
        for entry in (None, [], "15:25", (15, 25, "mon-fri"), 42):
            with self.subTest(entry=entry):
                self.assertIsNone(jw.parse_entry(entry))

    def test_rejects_missing_fields(self):
        for entry in ({}, {"hour": 9}, {"hour": 9, "minute": 0}):
            with self.subTest(entry=entry):
                self.assertIsNone(jw.parse_entry(entry))

    def test_unknown_days_value_still_parses(self):
        # 未知 days 不是「解析失败」：由 window_for 判定为永不匹配。
        self.assertEqual(
            jw.parse_entry({"hour": 9, "minute": 0, "days": "sun"}),
            (9, 0, "sun"))


class JobWindowScheduleTest(unittest.TestCase):
    """schedule_windows：展开、排序、跳过坏项、slack 回落、跨午夜。"""

    def test_expands_entry_to_contract_window(self):
        windows = jw.schedule_windows(
            {"post_market_data": {"hour": 15, "minute": 25, "days": "mon-fri"}})
        self.assertEqual(windows, [{
            "job": "post_market_data",
            "start": "15:25",
            "end": "15:40",
            "days": "mon-fri",
            "start_minutes": 925,
            "end_minutes": 940,
        }])

    def test_custom_slack_extends_end(self):
        window = jw.schedule_windows(
            {"post_market_data": {"hour": 15, "minute": 25, "days": "mon-fri"}},
            slack_minutes=30,
        )[0]
        self.assertEqual(window["end"], "15:55")
        self.assertEqual(window["end_minutes"], 955)

    def test_cross_midnight_end_is_next_day(self):
        window = jw.schedule_windows(
            {"nightly_backup": {"hour": 23, "minute": 50, "days": "*"}},
            slack_minutes=30,
        )[0]
        self.assertEqual(window["start"], "23:50")
        self.assertEqual(window["end"], "00:20")
        self.assertEqual(window["start_minutes"], 1430)
        self.assertEqual(window["end_minutes"], 1460)  # 1430 + 30，允许 > 1440

    def test_empty_schedule_returns_empty_list(self):
        self.assertEqual(jw.schedule_windows({}), [])

    def test_non_mapping_schedule_returns_empty_list(self):
        for schedule in (None, [], "schedule", 42, (("job", {}),)):
            with self.subTest(schedule=schedule):
                self.assertEqual(jw.schedule_windows(schedule), [])

    def test_skips_invalid_entries_keeps_valid_ones(self):
        schedule = {
            "bad_hour": {"hour": 24, "minute": 0, "days": "*"},
            "bad_minute": {"hour": 9, "minute": -1, "days": "*"},
            "bad_hour_type": {"hour": "9", "minute": 0, "days": "*"},
            "bad_bool": {"hour": True, "minute": 0, "days": "*"},
            "bad_days": {"hour": 9, "minute": 0, "days": 5},
            "bad_shape": ["hour", 9],
            "good": {"hour": 9, "minute": 5, "days": "sat"},
        }
        self.assertEqual([w["job"] for w in jw.schedule_windows(schedule)],
                         ["good"])

    def test_skips_non_string_job_names(self):
        # 窗口契约里 job 是 str；这里不做 str() 隐式转换。
        schedule = {
            1: {"hour": 9, "minute": 0, "days": "*"},
            "good": {"hour": 10, "minute": 0, "days": "*"},
        }
        self.assertEqual([w["job"] for w in jw.schedule_windows(schedule)],
                         ["good"])

    def test_invalid_slack_falls_back_to_default(self):
        schedule = {"job": {"hour": 23, "minute": 50, "days": "*"}}
        canonical = jw.schedule_windows(schedule)
        for slack in (0, -1, True, False, "30", None, 2.5):
            with self.subTest(slack=slack):
                self.assertEqual(
                    jw.schedule_windows(schedule, slack_minutes=slack),
                    canonical)

    def test_positive_slack_is_used_as_is(self):
        window = jw.schedule_windows(
            {"job": {"hour": 0, "minute": 0, "days": "*"}},
            slack_minutes=1,
        )[0]
        self.assertEqual(window["end"], "00:01")
        self.assertEqual(window["end_minutes"], 1)

    def test_sorted_by_start_minutes(self):
        schedule = {
            "late": {"hour": 23, "minute": 50, "days": "*"},
            "early": {"hour": 2, "minute": 0, "days": "*"},
            "noon": {"hour": 12, "minute": 0, "days": "*"},
        }
        self.assertEqual([w["job"] for w in jw.schedule_windows(schedule)],
                         ["early", "noon", "late"])

    def test_same_start_sorted_by_job_name(self):
        schedule = {
            "b_task": {"hour": 9, "minute": 0, "days": "*"},
            "a_task": {"hour": 9, "minute": 0, "days": "*"},
        }
        self.assertEqual([w["job"] for w in jw.schedule_windows(schedule)],
                         ["a_task", "b_task"])


class JobWindowMatchTest(unittest.TestCase):
    """window_for：days 匹配、左闭右开、跨午夜、重叠取最早。"""

    def test_non_datetime_returns_none(self):
        for now in (None, "2026-11-16 15:30", date(2026, 11, 16),
                    time(15, 30), 1758000000):
            with self.subTest(now=now):
                self.assertIsNone(jw.window_for(now, _fixture_windows()))

    def test_inside_window_returns_it(self):
        window = jw.window_for(_at(MONDAY, 15, 30), _fixture_windows())
        self.assertIsNotNone(window)
        self.assertEqual(window["job"], "post_market_data")

    def test_start_is_inclusive(self):
        window = jw.window_for(_at(MONDAY, 15, 25), _fixture_windows())
        self.assertIsNotNone(window)
        self.assertEqual(window["job"], "post_market_data")

    def test_end_is_exclusive(self):
        self.assertIsNone(jw.window_for(_at(MONDAY, 15, 40), _fixture_windows()))

    def test_minute_before_start_does_not_match(self):
        self.assertIsNone(jw.window_for(_at(MONDAY, 15, 24), _fixture_windows()))

    def test_minute_before_end_matches(self):
        window = jw.window_for(_at(MONDAY, 15, 39), _fixture_windows())
        self.assertIsNotNone(window)
        self.assertEqual(window["job"], "post_market_data")

    def test_cross_midnight_before_midnight_matches(self):
        window = jw.window_for(_at(MONDAY, 23, 55), _fixture_windows())
        self.assertIsNotNone(window)
        self.assertEqual(window["job"], "nightly_backup")

    def test_cross_midnight_after_midnight_matches(self):
        # 00:05 → 5 + 1440 = 1445，落在 [1430, 1460)。
        window = jw.window_for(_at(TUESDAY, 0, 5), _fixture_windows())
        self.assertIsNotNone(window)
        self.assertEqual(window["job"], "nightly_backup")

    def test_cross_midnight_end_is_exclusive(self):
        self.assertIsNone(jw.window_for(_at(TUESDAY, 0, 20), _fixture_windows()))

    def test_cross_midnight_before_start_does_not_match(self):
        self.assertIsNone(jw.window_for(_at(MONDAY, 23, 49), _fixture_windows()))

    def test_mon_fri_matches_each_weekday(self):
        for offset in range(5):
            day = MONDAY + timedelta(days=offset)
            with self.subTest(day=day):
                window = jw.window_for(_at(day, 15, 30), _fixture_windows())
                self.assertIsNotNone(window)
                self.assertEqual(window["job"], "post_market_data")

    def test_mon_fri_rejects_weekend(self):
        for day in (SATURDAY, SUNDAY):
            with self.subTest(day=day):
                self.assertIsNone(
                    jw.window_for(_at(day, 15, 30), _fixture_windows()))

    def test_sat_matches_saturday_only(self):
        window = jw.window_for(_at(SATURDAY, 9, 5), _fixture_windows())
        self.assertIsNotNone(window)
        self.assertEqual(window["job"], "weekly_report")

    def test_sat_rejects_weekday_and_sunday(self):
        for day in (FRIDAY, SUNDAY):
            with self.subTest(day=day):
                self.assertIsNone(
                    jw.window_for(_at(day, 9, 5), _fixture_windows()))

    def test_star_matches_every_day(self):
        for day in (MONDAY, SATURDAY, SUNDAY):
            with self.subTest(day=day):
                window = jw.window_for(_at(day, 23, 55), _fixture_windows())
                self.assertIsNotNone(window)
                self.assertEqual(window["job"], "nightly_backup")

    def test_unknown_days_never_matches(self):
        windows = [{
            "job": "weird", "start": "12:00", "end": "12:15",
            "days": "", "start_minutes": 720, "end_minutes": 735,
        }]
        for days in ("sun", "", "MON-FRI", "all"):
            windows[0]["days"] = days
            with self.subTest(days=days):
                self.assertIsNone(jw.window_for(_at(MONDAY, 12, 5), windows))

    def test_overlapping_windows_returns_earliest_start(self):
        windows = [
            {"job": "late_start", "start": "09:30", "end": "09:45",
             "days": "*", "start_minutes": 570, "end_minutes": 585},
            {"job": "early_start", "start": "09:00", "end": "09:45",
             "days": "*", "start_minutes": 540, "end_minutes": 585},
        ]
        window = jw.window_for(_at(MONDAY, 9, 40), windows)
        self.assertIsNotNone(window)
        self.assertEqual(window["job"], "early_start")

    def test_same_start_returns_first_in_list(self):
        windows = [
            {"job": "first", "start": "09:00", "end": "09:15",
             "days": "*", "start_minutes": 540, "end_minutes": 555},
            {"job": "second", "start": "09:00", "end": "09:15",
             "days": "*", "start_minutes": 540, "end_minutes": 555},
        ]
        window = jw.window_for(_at(MONDAY, 9, 5), windows)
        self.assertIsNotNone(window)
        self.assertEqual(window["job"], "first")

    def test_empty_windows_returns_none(self):
        self.assertIsNone(jw.window_for(_at(MONDAY, 15, 30), []))

    def test_none_windows_returns_none(self):
        self.assertIsNone(jw.window_for(_at(MONDAY, 15, 30), None))

    def test_malformed_windows_are_skipped(self):
        windows = [
            "not a window",
            {"job": "no_start", "days": "*"},
            {"job": "bad_start", "start_minutes": "925",
             "end_minutes": 940, "days": "*"},
            {"job": "bad_days", "start_minutes": 925, "end_minutes": 940,
             "days": None},
            {"job": "good", "start": "15:25", "end": "15:40",
             "days": "*", "start_minutes": 925, "end_minutes": 940},
        ]
        window = jw.window_for(_at(MONDAY, 15, 30), windows)
        self.assertIsNotNone(window)
        self.assertEqual(window["job"], "good")

    def test_aware_datetime_uses_local_fields_without_conversion(self):
        # 不做时区换算：字段是 15:30 就算 15:30，哪怕 tzinfo 是 UTC。
        now = datetime(2026, 11, 16, 15, 30, tzinfo=timezone.utc)
        window = jw.window_for(now, _fixture_windows())
        self.assertIsNotNone(window)
        self.assertEqual(window["job"], "post_market_data")


class JobWindowFormatTest(unittest.TestCase):
    """format_window_line：固定文案、参数校验、100 列上限、截断收尾。"""

    def test_formats_expected_line(self):
        line = jw.format_window_line("post_market_data", "15:25", "15:40")
        self.assertEqual(
            line,
            "当前处在 post_market_data 的调度窗口（15:25–15:40），重启会打断它")
        # en dash（U+2013），不是 ASCII 连字符。
        self.assertIn("15:25\u201315:40", line)

    def test_rejects_empty_strings(self):
        valid = ("job", "09:00", "09:15")
        for index in range(3):
            parts = list(valid)
            parts[index] = ""
            with self.subTest(index=index):
                self.assertEqual(jw.format_window_line(*parts), "")

    def test_rejects_non_string_parts(self):
        valid = ("job", "09:00", "09:15")
        for index in range(3):
            for bad in (None, 123, 9.0, b"job", ["job"]):
                parts = list(valid)
                parts[index] = bad
                with self.subTest(index=index, bad=bad):
                    self.assertEqual(jw.format_window_line(*parts), "")

    def test_display_width_counts_cjk_as_two(self):
        self.assertEqual(jw._display_width(""), 0)
        self.assertEqual(jw._display_width("abc"), 3)
        self.assertEqual(jw._display_width("中文"), 4)
        self.assertEqual(jw._display_width("a中"), 3)

    def test_twenty_chinese_char_job_stays_within_limit(self):
        # 需求点名用 20 个中文字符的 job 名。它只占 40 列，整行 89 列，
        # 还不到 100 —— 所以这里断言「不截断」，真正的超宽用例见下一个。
        job = "任务" * 10  # 20 个中文字符
        line = jw.format_window_line(job, "15:25", "15:40")
        self.assertEqual(_width(line), _FIXED_WIDTH + 40)
        self.assertEqual(_width(line), 89)
        self.assertLessEqual(_width(line), 100)
        self.assertNotIn("…", line)
        self.assertTrue(line.endswith("重启会打断它"))

    def test_exactly_100_columns_is_not_truncated(self):
        job = "a" * 51  # 49 + 51 = 100，正好压线
        line = jw.format_window_line(job, "15:25", "15:40")
        self.assertEqual(_width(line), 100)
        self.assertNotIn("…", line)

    def test_overwide_line_truncated_with_ellipsis(self):
        job = "任务" * 20  # 40 个中文字符 = 80 列，整行 129 列
        line = jw.format_window_line(job, "15:25", "15:40")
        self.assertLessEqual(_width(line), 100)
        self.assertTrue(line.endswith("…"))
        self.assertTrue(line.startswith("当前处在 "))

    def test_ascii_job_longer_than_limit_is_truncated(self):
        line = jw.format_window_line("x" * 90, "15:25", "15:40")
        self.assertLessEqual(_width(line), 100)
        self.assertTrue(line.endswith("…"))

    def test_width_boundary_is_respected(self):
        for size in (45, 48, 50, 51, 52, 60, 80):
            line = jw.format_window_line("a" * size, "15:25", "15:40")
            with self.subTest(size=size):
                self.assertLessEqual(_width(line), 100)
                self.assertEqual(line.endswith("…"),
                                  _FIXED_WIDTH + size > 100)


class JobWindowDefaultScheduleTest(unittest.TestCase):
    """真实 DEFAULT_SCHEDULE 的端到端形状（16 项，含重叠与周末）。"""

    def test_expands_every_default_job(self):
        windows = jw.schedule_windows(DEFAULT_SCHEDULE)
        self.assertEqual(len(DEFAULT_SCHEDULE), 16)
        self.assertEqual(len(windows), 16)
        self.assertEqual({w["job"] for w in windows}, set(DEFAULT_SCHEDULE))

    def test_default_windows_are_sorted(self):
        starts = [w["start_minutes"]
                  for w in jw.schedule_windows(DEFAULT_SCHEDULE)]
        self.assertEqual(starts, sorted(starts))
        self.assertEqual(starts[0], 120)    # 02:00 backup_verify
        self.assertEqual(starts[-1], 1020)  # 17:00 daily_report

    def test_first_window_is_backup_verify(self):
        windows = jw.schedule_windows(DEFAULT_SCHEDULE)
        self.assertEqual(windows[0]["job"], "backup_verify")

    def test_friday_afternoon_selects_post_market_data(self):
        windows = jw.schedule_windows(DEFAULT_SCHEDULE)
        window = jw.window_for(_at(FRIDAY, 15, 30), windows)
        self.assertIsNotNone(window)
        self.assertEqual(window["job"], "post_market_data")

    def test_overlapping_default_windows_choose_earlier_start(self):
        # 15:29 同时在 post_market_core（15:15–15:30）与 post_market_data
        # （15:25–15:40）里，取开始更早的 core。
        windows = jw.schedule_windows(DEFAULT_SCHEDULE)
        window = jw.window_for(_at(FRIDAY, 15, 29), windows)
        self.assertIsNotNone(window)
        self.assertEqual(window["job"], "post_market_core")

    def test_saturday_morning_prefers_weekly_report(self):
        # 周六 09:10 同时在 weekly_report（09:00–09:15）与
        # recommendation_rebuild（09:10–09:25）里，取更早开始的周报。
        windows = jw.schedule_windows(DEFAULT_SCHEDULE)
        window = jw.window_for(_at(SATURDAY, 9, 10), windows)
        self.assertIsNotNone(window)
        self.assertEqual(window["job"], "weekly_report")

    def test_sunday_afternoon_has_no_default_window(self):
        windows = jw.schedule_windows(DEFAULT_SCHEDULE)
        self.assertIsNone(jw.window_for(_at(SUNDAY, 15, 30), windows))

    def test_default_slack_is_15(self):
        self.assertEqual(jw.DEFAULT_SLACK_MINUTES, 15)
        for window in jw.schedule_windows(DEFAULT_SCHEDULE):
            with self.subTest(job=window["job"]):
                self.assertEqual(
                    window["end_minutes"] - window["start_minutes"], 15)


if __name__ == "__main__":
    unittest.main(verbosity=2)
