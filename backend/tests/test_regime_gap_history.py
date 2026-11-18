"""「离买入还差」留痕：一天一行、读得回来、排得成表。

留痕的价值全在**时间序列**（缺口在收窄还是扩大、防御档连续几天），所以这里只
测四件事：①`gap_record` 的键与取值口径（缺数据写 ``None``，不猜）；②落盘去重与
坏行容忍；③读回排序/去重/截尾；④表格不超宽、趋势总结说人话。

`gap_numbers` 是并行落地的：用 `patch.object` 明确覆盖「有」和「缺席」两条路径，
不假设当前仓库里一定有它。

跑法：``.venv\\Scripts\\python.exe -m unittest backend.tests.test_regime_gap_history -v``
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date, datetime, timezone
from unittest import mock

from backend.engine import regime_gap
from backend.engine import regime_gap_history as gh

REGIME = {"regime": "防御", "allow_buy": False, "close": 3976.46,
          "ma20": 4051.0, "ma60": 4327.93, "drawdown_pct": 15.86,
          "breadth": None, "date": "2026-11-17", "source": "库存",
          "degraded": False}
BULL = {"regime": "进攻", "allow_buy": True, "close": 5000.0, "ma20": 4000.0,
        "ma60": 3800.0, "drawdown_pct": 2.0, "breadth": 0.45,
        "date": "2026-11-17", "source": "实时"}
LINE = "离买入还差：均线 +1.87%、回撤 +6.96%"


def _numbers(ma=1.87, dd=6.96, breadth=None):
    return {"ma_gap_pct": ma, "dd_gap_pp": dd, "breadth_gap_pp": breadth}


def _row(day, **overrides):
    """一行历史（键齐全，默认值都可被 overrides 覆盖）。"""
    record = {key: None for key in gh.RECORD_KEYS}
    record.update({"day": day, "regime": "防御", "line": ""})
    record.update(overrides)
    return record


def _line(day, **overrides):
    return json.dumps(_row(day, **overrides), ensure_ascii=False)


def _write_raw(path, lines):
    """按原样写文件（用来造坏行/空行/缺末尾换行）。"""
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("".join(str(line) + "\n" for line in lines))


def _read(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


class _GapTempDirBase(unittest.TestCase):
    """每个用例一个临时目录 —— 绝不往仓库的 data/ 里写。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = self._tmp.name

    def path(self, name="gap.jsonl"):
        return os.path.join(self.dir, name)


class GapRecordTest(unittest.TestCase):
    """gap_record：键集合/顺序固定；缺什么写 None，不猜成 False/0。"""

    def test_keys_exact_and_ordered(self):
        record = gh.gap_record(REGIME)
        self.assertEqual(tuple(record), gh.RECORD_KEYS)
        self.assertEqual(set(record), set(gh.RECORD_KEYS))
        self.assertEqual(len(record), 14)

    def test_day_defaults_to_beijing_today(self):
        self.assertEqual(gh.gap_record(REGIME)["day"],
                         datetime.now(gh.SHANGHAI).date().isoformat())

    def test_day_is_beijing_not_process_timezone(self):
        """UTC 16:30 = 北京 00:30（次日）：`day` 必须落在北京那一天。

        `date.today()` 在 UTC 容器里会写前一天，而留痕按 `day` 去重 —— 错位一天
        会让两天互相覆盖不了，报表还会把「同一档位」读成「持续了两天」。
        """

        class _Frozen:
            @staticmethod
            def now(tz=None):
                return datetime(2026, 11, 17, 16, 30, tzinfo=timezone.utc).astimezone(tz)

        with mock.patch.object(gh, "datetime", _Frozen):
            self.assertEqual(gh._today(), "2026-11-18")
            self.assertEqual(gh.gap_record(REGIME)["day"], "2026-11-18")

    def test_today_can_be_pinned(self):
        with mock.patch.object(gh, "_today", return_value="2026-01-02"):
            self.assertEqual(gh.gap_record(REGIME)["day"], "2026-01-02")

    def test_explicit_day_is_used_and_stripped(self):
        self.assertEqual(gh.gap_record(REGIME, day=" 2026-11-18 ")["day"], "2026-11-18")

    def test_compact_day_is_rejected_not_guessed(self):
        # 20261118 在 3.11+ 能被 date.fromisoformat 读懂，但历史文件要的是统一形状。
        self.assertEqual(gh.gap_record(REGIME, day="20261118")["day"], "")

    def test_impossible_day_is_rejected(self):
        self.assertEqual(gh.gap_record(REGIME, day="2026-02-30")["day"], "")

    def test_regime_date_missing_is_none(self):
        self.assertIsNone(gh.gap_record({"regime": "进攻"})["regime_date"])

    def test_regime_date_kept(self):
        self.assertEqual(gh.gap_record(REGIME)["regime_date"], "2026-11-17")

    def test_text_fields_reject_non_text(self):
        record = gh.gap_record({"regime": 1, "source": ["库存"], "date": 20261117})
        self.assertIsNone(record["regime"])
        self.assertIsNone(record["source"])
        self.assertIsNone(record["regime_date"])

    def test_source_kept(self):
        self.assertEqual(gh.gap_record(REGIME)["source"], "库存")

    def test_allow_buy_tristate(self):
        cases = ((True, True), (False, False), (None, None), (1, None), ("false", None))
        for value, expected in cases:
            with self.subTest(value=value):
                record = gh.gap_record({**REGIME, "allow_buy": value})
                self.assertIs(record["allow_buy"], expected)

    def test_degraded_tristate(self):
        cases = ((True, True), (False, False), (None, None), (0, None), ("是", None))
        for value, expected in cases:
            with self.subTest(value=value):
                record = gh.gap_record({**REGIME, "degraded": value})
                self.assertIs(record["degraded"], expected)

    def test_blocked_comes_from_resume_conditions(self):
        self.assertIs(gh.gap_record(REGIME)["blocked"], True)
        self.assertIs(gh.gap_record(BULL)["blocked"], False)

    def test_condition_flags_follow_keys(self):
        record = gh.gap_record(REGIME)
        self.assertIs(record["ma_ok"], False)
        self.assertIs(record["dd_ok"], False)
        # 没有宽度快照时 resume_conditions 判「不阻断」，留痕照抄这个值。
        self.assertIs(record["breadth_ok"], True)

    def test_condition_flags_true_when_all_pass(self):
        record = gh.gap_record(BULL)
        self.assertEqual(
            (record["ma_ok"], record["dd_ok"], record["breadth_ok"]),
            (True, True, True))

    def test_line_taken_verbatim(self):
        self.assertEqual(gh.gap_record(REGIME)["line"], LINE)

    def test_line_is_empty_when_not_blocked(self):
        self.assertEqual(gh.gap_record(BULL)["line"], "")

    def test_non_dict_regime_does_not_raise(self):
        for bad in (None, "防御", 42, ["防御"], object()):
            with self.subTest(bad=type(bad).__name__):
                record = gh.gap_record(bad, day="2026-11-18")
                self.assertEqual(tuple(record), gh.RECORD_KEYS)
                self.assertIsNone(record["allow_buy"])
                self.assertIsNone(record["regime"])
                self.assertIsNone(record["ma_gap_pct"])
                self.assertEqual(record["line"], "")

    def test_empty_dict_follows_resume_conditions_degradation(self):
        """空 dict 不另立判定：照着 resume_conditions 的「缺数据不阻断」写。"""
        record = gh.gap_record({}, day="2026-11-18")
        self.assertIs(record["blocked"], False)
        self.assertEqual(
            (record["ma_ok"], record["dd_ok"], record["breadth_ok"]),
            (True, True, True))
        self.assertEqual(record["line"], "")


class GapNumbersProbeTest(unittest.TestCase):
    """gap_numbers 是并行落地的：有就用、没有/抛错/怪值都不能让留痕断掉。"""

    def test_probe_matches_regime_gap(self):
        if hasattr(regime_gap, "gap_numbers"):
            self.assertIs(gh.gap_numbers, regime_gap.gap_numbers)
        else:
            self.assertIsNone(gh.gap_numbers, "旧部署里没有 gap_numbers 时必须是 None")

    def test_absent_gap_numbers_gives_three_nones(self):
        with mock.patch.object(gh, "gap_numbers", None):
            record = gh.gap_record(REGIME)
        self.assertEqual(
            (record["ma_gap_pct"], record["dd_gap_pp"], record["breadth_gap_pp"]),
            (None, None, None))
        # 数字缺席不影响别的列：结论仍在，布尔仍是三态里的真值。
        self.assertIs(record["blocked"], True)
        self.assertEqual(record["line"], LINE)

    def test_values_are_used(self):
        with mock.patch.object(gh, "gap_numbers", lambda regime: _numbers(1.25, 5.5, 3.0)):
            record = gh.gap_record(REGIME)
        self.assertEqual(
            (record["ma_gap_pct"], record["dd_gap_pp"], record["breadth_gap_pp"]),
            (1.25, 5.5, 3.0))

    def test_exception_gives_nones(self):
        def boom(regime):
            raise RuntimeError("行情源挂了")

        with mock.patch.object(gh, "gap_numbers", boom):
            record = gh.gap_record(REGIME)
        self.assertEqual(
            (record["ma_gap_pct"], record["dd_gap_pp"], record["breadth_gap_pp"]),
            (None, None, None))
        self.assertEqual(record["line"], LINE)

    def test_non_dict_result_gives_nones(self):
        with mock.patch.object(gh, "gap_numbers", lambda regime: [1.25, 5.5, 3.0]):
            record = gh.gap_record(REGIME)
        self.assertIsNone(record["ma_gap_pct"])
        self.assertIsNone(record["dd_gap_pp"])
        self.assertIsNone(record["breadth_gap_pp"])

    def test_garbage_values_become_none(self):
        values = {"ma_gap_pct": float("nan"), "dd_gap_pp": True,
                  "breadth_gap_pp": "1.5"}
        with mock.patch.object(gh, "gap_numbers", lambda regime: values):
            record = gh.gap_record(REGIME)
        self.assertIsNone(record["ma_gap_pct"], "NaN 不是「没有缺口」")
        self.assertIsNone(record["dd_gap_pp"], "bool 是 int 的子类，必须挡住")
        self.assertEqual(record["breadth_gap_pp"], 1.5, "数字字符串按数收")

    def test_real_gap_numbers_are_wired(self):
        if gh.gap_numbers is None:
            self.skipTest("当前 regime_gap 没有 gap_numbers（旧部署）")
        record = gh.gap_record(REGIME)
        self.assertIsNotNone(record["ma_gap_pct"])
        self.assertIsNotNone(record["dd_gap_pp"])
        self.assertIsNone(record["breadth_gap_pp"], "没有宽度快照就没有宽度缺口")


class GapAppendWriteTest(_GapTempDirBase):
    """append_history：按 day 去重、一次 write、坏记录跳过、IO 异常上抛。"""

    def test_returns_count_and_appends(self):
        path = self.path()
        records = [gh.gap_record(REGIME, day="2026-11-17"),
                   gh.gap_record(REGIME, day="2026-11-18")]
        self.assertEqual(gh.append_history(path, records), 2)
        lines = _read(path).splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(tuple(json.loads(lines[0])), gh.RECORD_KEYS)

    def test_same_day_second_run_writes_nothing(self):
        path = self.path()
        record = gh.gap_record(REGIME, day="2026-11-18")
        self.assertEqual(gh.append_history(path, [record]), 1)
        self.assertEqual(gh.append_history(path, [record]), 0)
        self.assertEqual(len(_read(path).splitlines()), 1)

    def test_batch_duplicate_keeps_first(self):
        path = self.path()
        first = gh.gap_record(REGIME, day="2026-11-18")
        second = gh.gap_record(BULL, day="2026-11-18")
        self.assertEqual(gh.append_history(path, [first, second]), 1)
        self.assertEqual(len(_read(path).splitlines()), 1)
        self.assertEqual(json.loads(_read(path))["regime"], "防御")

    def test_invalid_records_are_skipped(self):
        path = self.path()
        bad = [None, "2026-11-18", 42, {"no": "day"}, {"day": "18/11/2026"},
               {"day": "2026-02-30"}, [("day", "2026-11-18")]]
        self.assertEqual(gh.append_history(path, bad), 0)
        self.assertFalse(os.path.exists(path), "全是坏记录时不该创建文件")

    def test_creates_parent_directories(self):
        path = os.path.join(self.dir, "a", "b", "c.jsonl")
        record = gh.gap_record(REGIME, day="2026-11-18")
        self.assertEqual(gh.append_history(path, [record]), 1)
        self.assertTrue(os.path.isfile(path))

    def test_odd_records_argument_is_empty(self):
        path = self.path()
        for bad in (None, "abc", 42, {"day": "2026-11-18"}, b"jsonl"):
            with self.subTest(bad=type(bad).__name__):
                self.assertEqual(gh.append_history(path, bad), 0)
        self.assertFalse(os.path.exists(path))

    def test_existing_bad_lines_are_kept(self):
        path = self.path()
        _write_raw(path, ["oops", _line("2026-11-17", line="旧")])
        self.assertEqual(
            gh.append_history(path, [gh.gap_record(REGIME, day="2026-11-17")]), 0)
        self.assertIn("oops", _read(path))
        self.assertEqual(
            gh.append_history(path, [gh.gap_record(REGIME, day="2026-11-18")]), 1)
        self.assertIn("oops", _read(path), "坏行原地不动，不该被重写")
        self.assertEqual(len(_read(path).splitlines()), 3)

    def test_missing_trailing_newline_is_repaired(self):
        path = self.path()
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps({"day": "2026-11-17"}, ensure_ascii=False))
        self.assertEqual(
            gh.append_history(path, [gh.gap_record(REGIME, day="2026-11-18")]), 1)
        rows, skipped = gh.load_history(path)
        self.assertEqual([row["day"] for row in rows], ["2026-11-17", "2026-11-18"])
        self.assertEqual(skipped, 0, "续写不该把两行粘成一行坏 JSON")

    def test_writes_lf_not_crlf(self):
        path = self.path()
        gh.append_history(path, [gh.gap_record(REGIME, day="2026-11-18")])
        with open(path, "rb") as handle:
            raw = handle.read()
        self.assertNotIn(b"\r\n", raw, "Windows 上也不能写出 CRLF")
        self.assertTrue(raw.endswith(b"\n"))

    def test_io_error_propagates(self):
        directory = os.path.join(self.dir, "as-dir")
        os.makedirs(directory)
        record = gh.gap_record(REGIME, day="2026-11-18")
        with self.assertRaises(OSError):
            gh.append_history(directory, [record])

    def test_patched_open_error_propagates(self):
        path = self.path()
        record = gh.gap_record(REGIME, day="2026-11-18")
        with mock.patch.object(gh, "open", side_effect=OSError("磁盘满"), create=True):
            with self.assertRaises(OSError):
                gh.append_history(path, [record])


class GapHistoryLoadTest(_GapTempDirBase):
    """load_history：升序、同一天留最后一行、limit 截尾、坏行计数。"""

    def test_missing_file_is_empty(self):
        self.assertEqual(gh.load_history(self.path()), ([], 0))

    def test_sorted_ascending(self):
        path = self.path()
        _write_raw(path, [_line("2026-11-18"), _line("2026-11-16"),
                          _line("2026-11-17")])
        rows, skipped = gh.load_history(path)
        self.assertEqual([row["day"] for row in rows],
                         ["2026-11-16", "2026-11-17", "2026-11-18"])
        self.assertEqual(skipped, 0)

    def test_same_day_keeps_last(self):
        path = self.path()
        _write_raw(path, [_line("2026-11-18", regime="防御"),
                          _line("2026-11-18", regime="进攻")])
        rows, skipped = gh.load_history(path)
        self.assertEqual(len(rows), 1, "同一天只保留一行")
        self.assertEqual(rows[0]["regime"], "进攻", "后写的那份才是修正值")
        self.assertEqual(skipped, 0, "被覆盖的那行不算坏行")

    def test_limit_keeps_latest(self):
        path = self.path()
        _write_raw(path, [_line("2026-11-1%d" % i) for i in range(5)])
        rows, _ = gh.load_history(path, limit=2)
        self.assertEqual([row["day"] for row in rows], ["2026-11-13", "2026-11-14"])

    def test_limit_zero_or_negative_is_empty(self):
        path = self.path()
        _write_raw(path, [_line("2026-11-18")])
        self.assertEqual(gh.load_history(path, limit=0)[0], [])
        self.assertEqual(gh.load_history(path, limit=-3)[0], [])

    def test_limit_larger_than_file_returns_all(self):
        path = self.path()
        _write_raw(path, [_line("2026-11-17"), _line("2026-11-18")])
        self.assertEqual(len(gh.load_history(path, limit=99)[0]), 2)

    def test_bad_lines_are_counted(self):
        path = self.path()
        _write_raw(path, ["not json", "[1, 2, 3]", '{"foo": 1}',
                          '{"day": "2026-02-30"}', "", _line("2026-11-18")])
        rows, skipped = gh.load_history(path)
        self.assertEqual(skipped, 4, "空行不是坏行，不计入")
        self.assertEqual([row["day"] for row in rows], ["2026-11-18"])

    def test_rows_are_normalized_to_record_keys(self):
        path = self.path()
        legacy = {"day": "2026-11-18", "regime": "防御", "ma_gap_pct": "1.5",
                  "extra": "手工加的键"}
        _write_raw(path, [json.dumps(legacy, ensure_ascii=False)])
        rows, _ = gh.load_history(path)
        self.assertEqual(tuple(rows[0]), gh.RECORD_KEYS)
        self.assertEqual(rows[0]["ma_gap_pct"], 1.5)
        self.assertIsNone(rows[0]["dd_gap_pp"], "缺的键补 None，不补 0")
        self.assertEqual(rows[0]["line"], "")
        self.assertNotIn("extra", rows[0])


class GapHistoryFormatTest(unittest.TestCase):
    """format_history：六列、每行 ≤100 列、缺数字打 `-`、末尾一行趋势。"""

    def test_empty(self):
        self.assertEqual(gh.format_history([]), "暂无留痕")
        self.assertEqual(gh.format_history(None), "暂无留痕")
        self.assertEqual(gh.format_history("oops"), "暂无留痕")

    def test_header(self):
        header = gh.format_history([_row("2026-11-18")]).splitlines()[0]
        for word in ("日期", "档位", "均线", "回撤", "宽度", "结论"):
            self.assertIn(word, header)

    def test_signed_numbers_and_missing_dash(self):
        text = gh.format_history([_row("2026-11-18", ma_gap_pct=1.8745,
                                       dd_gap_pp=5.859, breadth_gap_pp=None)])
        self.assertIn("+1.87%", text)
        self.assertIn("+5.86pp", text)
        self.assertIn("+1.87%  +5.86pp  -", text, "宽度缺失该是 -，不是 0")

    def test_zero_gap_is_signed_positive(self):
        text = gh.format_history([_row("2026-11-18", ma_gap_pct=0.0)])
        self.assertIn("+0.00%", text)
        self.assertNotIn("-0.00%", text)

    def test_negative_gap_is_signed(self):
        text = gh.format_history([_row("2026-11-18", ma_gap_pct=-0.5)])
        self.assertIn("-0.50%", text)

    def test_missing_numbers_render_dashes(self):
        line = gh.format_history([_row("2026-11-18")]).splitlines()[1]
        self.assertIn(" - ", line)
        self.assertNotIn("0.00", line)

    def test_missing_regime_renders_dash(self):
        text = gh.format_history([_row("2026-11-18", regime=None)])
        self.assertIn("2026-11-18  - ", text)

    def test_conclusion_uses_line_or_default(self):
        text = gh.format_history([_row("2026-11-18", line="离买入还差：均线 +1.87%"),
                                  _row("2026-11-19", line="")])
        self.assertIn("离买入还差：均线 +1.87%", text)
        self.assertIn("可以买", text)

    def test_single_row_says_sample_too_small(self):
        text = gh.format_history([_row("2026-11-18", dd_gap_pp=6.96)])
        self.assertIn("样本不足（1 行）", text)

    def test_three_rows_trend_narrows(self):
        rows = [_row("2026-11-16", dd_gap_pp=6.96), _row("2026-11-17", dd_gap_pp=5.86),
                _row("2026-11-18", dd_gap_pp=4.10)]
        text = gh.format_history(rows)
        self.assertIn("近 3 行：回撤缺口 6.96 → 5.86 → 4.10（收窄 2.86pp）", text)

    def test_two_rows_trend_widens(self):
        text = gh.format_history([_row("2026-11-17", dd_gap_pp=4.10),
                                  _row("2026-11-18", dd_gap_pp=5.00)])
        self.assertIn("近 2 行：回撤缺口 4.10 → 5.00（走阔 0.90pp）", text)

    def test_flat_trend(self):
        text = gh.format_history([_row("2026-11-17", dd_gap_pp=2.0),
                                  _row("2026-11-18", dd_gap_pp=2.0)])
        self.assertIn("（持平）", text)

    def test_trend_window_is_last_three(self):
        rows = [_row("2026-11-1%d" % i, dd_gap_pp=float(i + 1)) for i in range(4)]
        text = gh.format_history(rows)
        self.assertIn("近 3 行：回撤缺口 2.00 → 3.00 → 4.00", text)

    def test_trend_falls_back_to_ma_gap(self):
        rows = [_row("2026-11-17", ma_gap_pct=1.87), _row("2026-11-18", ma_gap_pct=1.20)]
        text = gh.format_history(rows)
        self.assertIn("近 2 行：均线缺口 1.87 → 1.20（收窄 0.67%）", text)

    def test_no_numbers_at_all_is_sample_too_small(self):
        text = gh.format_history([_row("2026-11-17"), _row("2026-11-18")])
        self.assertIn("样本不足（2 行）", text)

    def test_every_line_at_most_100_columns(self):
        long_line = "离买入还差：" + "均线 +1.87%、" * 40
        rows = [_row("2026-11-18", line=long_line, dd_gap_pp=6.96),
                _row("2026-11-19", regime="超长档位名称" * 4, line=long_line,
                     dd_gap_pp=5.86)]
        text = gh.format_history(rows)
        for line in text.splitlines():
            with self.subTest(line=line):
                self.assertLessEqual(len(line), 100)
                self.assertLessEqual(gh._display_width(line), 100)
        self.assertIn("…", text, "超宽的内容要截断并留省略号")

    def test_newlines_in_line_do_not_break_table(self):
        text = gh.format_history([_row("2026-11-18", line="第一行\n第二行")])
        self.assertEqual(len(text.splitlines()), 3, "表头 + 1 行 + 趋势")
        self.assertNotIn("\n", text.splitlines()[1])

    def test_non_dict_rows_are_ignored(self):
        text = gh.format_history([None, _row("2026-11-18"), "x", 42])
        self.assertEqual(len(text.splitlines()), 3)

    def test_order_is_preserved(self):
        lines = gh.format_history([_row("2026-11-18"), _row("2026-11-16")]).splitlines()
        self.assertIn("2026-11-18", lines[1])
        self.assertIn("2026-11-16", lines[2])


# ── 渲染去重：共用拼装函数 ────────────────────────────────────────────────

class RegimeRenderSharedHelpersTest(unittest.TestCase):
    """`render_table` / `trend_sentence` 是留痕表与 CLI 报表唯一的一份拼装实现。

    这里锁的是「共用」本身：字节、参数化的列宽/对齐、空句归属，以及
    「留痕表滤掉坏行、报表如实渲染」这个故意的差异。
    """

    ROWS = [
        _row("2026-11-16", ma_gap_pct=1.87, dd_gap_pp=6.96, breadth_gap_pp=3.2,
             line="离买入还差：均线 +1.87%"),
        _row("2026-11-17", ma_gap_pct=1.20, dd_gap_pp=5.86, breadth_gap_pp=2.4,
             line="离买入还差：均线 +1.20%"),
        _row("2026-11-18", regime="中性", allow_buy=True, ma_gap_pct=0.95,
             dd_gap_pp=4.10, line=""),
    ]

    def test_history_bytes_unchanged(self):
        self.assertEqual(
            gh.format_history(self.ROWS),
            "日期        档位  均线    回撤     宽度     结论\n"
            "2026-11-16  防御  +1.87%  +6.96pp  +3.20pp  离买入还差：均线 +1.87%\n"
            "2026-11-17  防御  +1.20%  +5.86pp  +2.40pp  离买入还差：均线 +1.20%\n"
            "2026-11-18  中性  +0.95%  +4.10pp  -        可以买\n"
            "近 3 行：回撤缺口 6.96 → 5.86 → 4.10（收窄 2.86pp）")

    def test_format_history_is_table_plus_trend(self):
        self.assertEqual(
            gh.format_history(self.ROWS),
            "\n".join([gh.render_table(self.ROWS), gh.trend_sentence(self.ROWS)]))

    def test_empty_contract_belongs_to_the_caller(self):
        self.assertEqual(gh.render_table([]), "")
        self.assertEqual(gh.format_history([]), gh.EMPTY_TEXT)
        self.assertEqual(gh.trend_sentence([]), gh.EMPTY_TEXT)

    def test_render_table_takes_width_and_alignment_policy(self):
        rows = [_row("2026-11-18", ma_gap_pct=1.0, line="x")]
        table = gh.render_table(
            rows, widths=(10, 6, 8, 8, 8, 20),
            aligns=("left", "left", "right", "right", "right", "left"))
        self.assertEqual(table.splitlines()[1],
                         "2026-11-18  防御      +1.00%         -         -  x")

    def test_fitted_widths_stay_within_max_width(self):
        cells = [gh.row_cells(row) for row in self.ROWS]
        widths = gh._fit_widths(cells, gh._CELL_LIMITS, gh._MAX_WIDTH)
        self.assertLessEqual(sum(widths) + 2 * (len(widths) - 1), gh._MAX_WIDTH)
        self.assertEqual(widths[-1], gh._MAX_WIDTH - sum(widths[:-1]) - 2 * 5)

    def test_trend_sentence_short_samples(self):
        self.assertEqual(gh.trend_sentence(self.ROWS[:1]), "样本不足（1 行）")
        self.assertEqual(gh.trend_sentence([]), gh.EMPTY_TEXT)

    def test_trend_prefers_drawdown_over_ma(self):
        rows = [_row("2026-11-17", dd_gap_pp=3.0, ma_gap_pct=2.0),
                _row("2026-11-18", dd_gap_pp=1.0, ma_gap_pct=1.0)]
        self.assertEqual(gh.trend_sentence(rows),
                         "近 2 行：回撤缺口 3.00 → 1.00（收窄 2.00pp）")

    def test_display_width_alias_and_wide_chars(self):
        self.assertIs(gh._display_width, gh.display_width)
        self.assertEqual(gh.display_width("日期"), 4)
        self.assertEqual(gh.display_width("ab"), 2)

    def test_signed_and_conclusion_cells(self):
        self.assertEqual(gh.signed_cell(1.234, "pp"), "+1.23pp")
        self.assertEqual(gh.signed_cell(None, "pp"), gh.MISSING_CELL)
        self.assertEqual(gh.signed_cell(True, "pp"), gh.MISSING_CELL)
        self.assertEqual(gh.conclusion_cell({"line": "  "}), "可以买")

    def test_only_format_history_drops_non_dict_rows(self):
        self.assertEqual(gh.render_table([None]).count("\n"), 1)
        self.assertEqual(gh.format_history([None]), gh.EMPTY_TEXT)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
