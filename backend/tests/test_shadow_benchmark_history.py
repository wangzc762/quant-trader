"""``shadow_benchmark`` 历史留痕（``history_*`` / ``append_history``）的单测。

被测的都是纯函数或只碰一个临时 JSONL 文件：不连 Mongo/MySQL、不读行情/池
文件。CLI 用例把 ``_compute`` 整体打桩，因此 ``main`` 的取数、抽样、账本读取
都不会发生。
"""
import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import date
from unittest import mock

from backend.scripts import shadow_benchmark as sb


def _report(**overrides) -> dict:
    """一份 ``_compute`` 形状的报告：60 日窗口、覆盖不足（20/60）。"""
    report = {
        "start": "2026-08-25",
        "end": "2026-11-17",
        "day": "2026-11-17",
        "days": 60,
        "strategy_ret": -1.23,
        "strategy_source": "equity-history",
        "basket_mean": -5.67,
        "basket_min": -9.0,
        "basket_max": -2.0,
        "n_baskets": 5,
        "invest": 0.65,
        "seeds": [101, 102, 103, 104, 105],
        "excess": 4.44,
        "coverage": {"covered": 20, "required": 60, "sufficient": False},
    }
    report.update(overrides)
    return report


def _expected_record(**overrides) -> dict:
    """``history_record(_report())`` 的期望值；与 HISTORY_KEYS 同序。"""
    record = {
        "day": "2026-11-17",
        "days": 60,
        "strategy_ret": -1.23,
        "basket_mean": -5.67,
        "excess": 4.44,
        "covered": 20,
        "required": 60,
        "sufficient": False,
    }
    record.update(overrides)
    return record


def _read_lines(path: str) -> list[str]:
    """按 JSONL 读回非空行（保留原始文本，便于检查坏行）。"""
    with open(path, encoding="utf-8") as handle:
        return [line for line in handle.read().splitlines() if line.strip()]


def _run_main(argv) -> tuple[int, str, str]:
    """跑一次 ``main``，捕获 stdout/stderr。"""
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = sb.main(argv)
    return rc, out.getvalue(), err.getvalue()


class ShadowHistoryRecordTest(unittest.TestCase):
    """``history_record``：八个键、扁平化、None 保留、日期来源、days 校验。"""

    def test_history_keys_are_the_eight_contract_keys_in_order(self):
        self.assertEqual(
            sb.HISTORY_KEYS,
            (
                "day", "days", "strategy_ret", "basket_mean",
                "excess", "covered", "required", "sufficient",
            ),
        )

    def test_record_has_exactly_eight_keys_in_contract_order(self):
        record = sb.history_record(_report())
        self.assertIsInstance(record, dict)
        self.assertEqual(list(record), list(sb.HISTORY_KEYS))
        self.assertEqual(len(record), 8)
        self.assertEqual(record, _expected_record())

    def test_missing_numbers_stay_none_instead_of_zero(self):
        report = _report(strategy_ret=None, basket_mean=None, excess=None,
                         coverage=None)
        record = sb.history_record(report)
        self.assertEqual(record, _expected_record(
            strategy_ret=None, basket_mean=None, excess=None,
            covered=None, required=None, sufficient=None,
        ))
        for key in ("strategy_ret", "basket_mean", "excess",
                    "covered", "required", "sufficient"):
            self.assertIsNone(record[key])

    def test_missing_numeric_keys_also_stay_none(self):
        report = _report()
        for key in ("strategy_ret", "basket_mean", "excess"):
            del report[key]
        self.assertEqual(
            sb.history_record(report),
            _expected_record(strategy_ret=None, basket_mean=None, excess=None),
        )

    def test_coverage_none_makes_all_three_coverage_keys_none(self):
        record = sb.history_record(_report(coverage=None))
        self.assertIsNone(record["covered"])
        self.assertIsNone(record["required"])
        self.assertIsNone(record["sufficient"])

    def test_non_numeric_values_become_none(self):
        record = sb.history_record(
            _report(strategy_ret="N/A", basket_mean=float("nan"), excess=True)
        )
        self.assertIsNone(record["strategy_ret"])
        self.assertIsNone(record["basket_mean"])
        self.assertIsNone(record["excess"])

    def test_missing_or_nonpositive_days_returns_none(self):
        for days in ("missing", None, 0, -1, True, False, 20.5, 20.0,
                     "20", "junk"):
            with self.subTest(days=days):
                report = _report()
                if days == "missing":
                    del report["days"]
                else:
                    report["days"] = days
                self.assertIsNone(sb.history_record(report))

    def test_non_dict_report_returns_none(self):
        for junk in (None, "junk", 42, ["2026-11-17"]):
            with self.subTest(junk=junk):
                self.assertIsNone(sb.history_record(junk))

    def test_days_keeps_the_positive_integer_itself(self):
        self.assertEqual(sb.history_record(_report(days=20))["days"], 20)
        self.assertEqual(sb.history_record(_report(days=1))["days"], 1)

    def test_day_comes_from_report_day(self):
        self.assertEqual(sb.history_record(_report())["day"], "2026-11-17")

    def test_day_falls_back_to_report_date(self):
        report = _report()
        del report["day"]
        report["date"] = "2026-11-16"
        self.assertEqual(sb.history_record(report)["day"], "2026-11-16")

    def test_explicit_day_argument_wins_over_report(self):
        self.assertEqual(
            sb.history_record(_report(), day="2026-11-01")["day"],
            "2026-11-01",
        )

    def test_day_defaults_to_today_when_report_has_no_date(self):
        report = _report()
        del report["day"]
        self.assertEqual(
            sb.history_record(report)["day"], date.today().isoformat()
        )

    def test_day_defaults_to_patched_today(self):
        class _FrozenDate:
            @staticmethod
            def today():
                return date(2026, 11, 17)

        report = _report()
        del report["day"]
        with mock.patch.object(sb, "date", _FrozenDate):
            self.assertEqual(
                sb.history_record(report)["day"], "2026-11-17"
            )

    def test_date_object_day_is_normalised(self):
        self.assertEqual(
            sb.history_record(_report(date=date(2026, 11, 17)))["day"],
            "2026-11-17",
        )

    def test_missing_sufficient_is_derived_from_counts(self):
        record = sb.history_record(_report(
            coverage={"covered": 60, "required": 60}
        ))
        self.assertIs(record["sufficient"], True)
        record = sb.history_record(_report(
            coverage={"covered": 20, "required": 60}
        ))
        self.assertIs(record["sufficient"], False)


class ShadowHistoryRecordsTest(unittest.TestCase):
    """``history_records``：批量压扁、跳过坏项、保持顺序、统一日期。"""

    def test_skips_unusable_reports_and_keeps_order(self):
        good20 = _report(days=20)
        good60 = _report(days=60)
        broken = _report()
        del broken["days"]
        records = sb.history_records([good60, None, broken, "junk", good20])
        self.assertEqual([record["days"] for record in records], [60, 20])

    def test_day_argument_is_applied_to_every_record(self):
        records = sb.history_records(
            [_report(days=20), _report(days=60)], day="2026-11-17"
        )
        self.assertEqual(
            [record["day"] for record in records],
            ["2026-11-17", "2026-11-17"],
        )

    def test_empty_or_non_iterable_input_returns_empty_list(self):
        for junk in (None, [], (), 42, "junk", {"days": 60}):
            with self.subTest(junk=junk):
                self.assertEqual(sb.history_records(junk), [])


class ShadowHistoryAppendTest(unittest.TestCase):
    """``append_history``：建目录、JSONL、去重、坏行跳过、返回值、异常。"""

    def test_creates_parent_directories_and_writes_one_line_per_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "nested", "deeper", "history.jsonl")
            records = [_expected_record(), _expected_record(days=20)]
            written = sb.append_history(path, records)

            self.assertEqual(written, 2)
            self.assertTrue(os.path.isfile(path))
            lines = _read_lines(path)
            self.assertEqual(len(lines), 2)
            self.assertEqual(json.loads(lines[0]), records[0])
            self.assertEqual(json.loads(lines[1]), records[1])

    def test_file_lines_are_json_and_keep_none_as_null(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "history.jsonl")
            record = _expected_record(
                strategy_ret=None, basket_mean=None, excess=None,
                covered=None, required=None, sufficient=None,
            )
            self.assertEqual(sb.append_history(path, [record]), 1)
            with open(path, encoding="utf-8") as handle:
                raw = handle.read()
            self.assertIn("null", raw)
            self.assertTrue(raw.endswith("\n"))
            self.assertEqual(json.loads(raw.splitlines()[0]), record)

    def test_duplicate_in_same_batch_is_written_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "history.jsonl")
            records = [
                _expected_record(),
                _expected_record(),          # 完全重复
                _expected_record(days=20),   # 同一天不同窗口
            ]
            self.assertEqual(sb.append_history(path, records), 2)
            self.assertEqual(len(_read_lines(path)), 2)

    def test_duplicate_against_existing_file_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "history.jsonl")
            self.assertEqual(sb.append_history(path, [_expected_record()]), 1)
            self.assertEqual(sb.append_history(path, [_expected_record()]), 0)
            self.assertEqual(len(_read_lines(path)), 1)

    def test_same_day_different_windows_are_not_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "history.jsonl")
            records = [_expected_record(days=20), _expected_record(days=60)]
            self.assertEqual(sb.append_history(path, records), 2)
            self.assertEqual(len(_read_lines(path)), 2)

    def test_bad_existing_lines_are_skipped_without_raising(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "history.jsonl")
            with open(path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write("not json\n")
                handle.write("[]\n")
                handle.write('{"day": "2026-11-16"}\n')       # 缺 days
                handle.write('{"days": 60}\n')                # 缺 day
                handle.write('{"day": "2026-11-16", "days": 60}\n')
                handle.write("\n")
            written = sb.append_history(path, [_expected_record()])
            self.assertEqual(written, 1)
            lines = _read_lines(path)
            self.assertEqual(lines[0], "not json")
            self.assertEqual(lines[1], "[]")
            self.assertEqual(json.loads(lines[-1]), _expected_record())

    def test_bad_input_records_are_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "history.jsonl")
            records = [
                None,
                "junk",
                [],
                {"day": "2026-11-17"},          # 缺 days
                {"days": 60},                   # 缺 day
            ]
            self.assertEqual(sb.append_history(path, records), 0)
            self.assertFalse(os.path.exists(path))

    def test_empty_records_returns_zero_without_creating_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "history.jsonl")
            self.assertEqual(sb.append_history(path, []), 0)
            self.assertFalse(os.path.exists(path))
            self.assertEqual(sb.append_history(path, None), 0)

    def test_existing_line_without_trailing_newline_is_not_merged(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "history.jsonl")
            first = _expected_record(day="2026-11-16", days=20)
            with open(path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(first, ensure_ascii=False))
            self.assertEqual(sb.append_history(path, [_expected_record()]), 1)
            lines = _read_lines(path)
            self.assertEqual(json.loads(lines[0]), first)
            self.assertEqual(json.loads(lines[1]), _expected_record())

    def test_ensure_ascii_is_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "history.jsonl")
            record = _expected_record(note="影子")
            self.assertEqual(sb.append_history(path, [record]), 1)
            with open(path, encoding="utf-8") as handle:
                raw = handle.read()
            self.assertIn("影子", raw)
            self.assertNotIn("\\u5f71", raw)

    def test_io_error_propagates(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocker = os.path.join(tmp, "blocker")
            with open(blocker, "w", encoding="utf-8") as handle:
                handle.write("not a directory")
            path = os.path.join(blocker, "history.jsonl")
            with self.assertRaises(OSError):
                sb.append_history(path, [_expected_record()])


class ShadowHistoryCliTest(unittest.TestCase):
    """``main --append-history``：写文件、打印条数、JSON 字段、默认不写。"""

    def test_append_history_writes_file_and_prints_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "data", "shadow_history.jsonl")
            with mock.patch.object(
                sb, "_compute", return_value=_report()
            ) as compute:
                rc, out, err = _run_main(["--append-history", path])

            self.assertEqual(rc, 0)
            compute.assert_called_once()
            self.assertEqual(err, "")
            lines = out.splitlines()
            self.assertEqual(len(lines), 2)
            self.assertTrue(lines[0].startswith("影子："))
            self.assertEqual(lines[-1], f"历史：写入 1 条 → {path}")
            self.assertEqual(
                [json.loads(line) for line in _read_lines(path)],
                [_expected_record()],
            )

    def test_json_output_includes_history_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "history.jsonl")
            with mock.patch.object(sb, "_compute", return_value=_report()):
                rc, out, _ = _run_main(
                    ["--json", "--append-history", path]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(out)
            self.assertEqual(
                payload["history"], {"path": path, "written": 1}
            )
            self.assertEqual(len(_read_lines(path)), 1)

    def test_second_run_on_same_day_writes_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "history.jsonl")
            with mock.patch.object(sb, "_compute", return_value=_report()):
                first = _run_main(["--append-history", path])
                second = _run_main(["--append-history", path])
            self.assertEqual(first[0], 0)
            self.assertEqual(second[0], 0)
            self.assertIn("历史：写入 1 条", first[1])
            self.assertIn("历史：写入 0 条", second[1])
            self.assertEqual(len(_read_lines(path)), 1)

    def test_without_flag_output_has_no_history_and_keeps_old_format(self):
        report = _report()
        with mock.patch.object(sb, "_compute", return_value=report):
            rc, out, _ = _run_main([])
        self.assertEqual(rc, 0)
        self.assertEqual(out, sb.format_line(report) + "\n")
        self.assertNotIn("历史：", out)

    def test_without_flag_json_has_no_history_key(self):
        with mock.patch.object(sb, "_compute", return_value=_report()):
            rc, out, _ = _run_main(["--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertNotIn("history", payload)
        self.assertEqual(set(payload), {
            "start", "end", "day", "days", "strategy_ret", "strategy_source",
            "basket_mean", "basket_min", "basket_max", "n_baskets",
            "invest", "seeds", "excess", "coverage",
        })

    def test_unwritable_history_path_returns_rc1(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(sb, "_compute", return_value=_report()):
                rc, out, err = _run_main(["--append-history", tmp])
            self.assertEqual(rc, 1)
            self.assertEqual(out, "")
            self.assertIn("写不了历史文件", err)


if __name__ == "__main__":
    unittest.main()
