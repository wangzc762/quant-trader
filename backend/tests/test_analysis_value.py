"""``backend/scripts/analysis_value.py`` 的单元测试。

全部用假 signals + 假 K 线序列，不连 Mongo、不读真库、不依赖系统日期。
"""
from __future__ import annotations

import atexit
import importlib.util
import io
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from collections import OrderedDict
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from backend.engine.recommendation_track import _display_width
from backend.scripts import analysis_value as av


def _series(days, closes):
    return list(days), list(closes)


def _record(day, code, action, confidence=0.5):
    return {
        "day": day,
        "stock_code": code,
        "action": action,
        "confidence": confidence,
    }


def _kind_record(day, code, action, confidence=0.5, kind=None):
    """带 ``analysis_kind`` 的信号行；``kind=None`` 表示写 NULL。"""
    record = _record(day, code, action, confidence)
    record["analysis_kind"] = kind
    return record


def _run(argv, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = av.main(argv, **kwargs)
    return code, out.getvalue(), err.getvalue()


class AnalysisValueParsingTest(unittest.TestCase):
    def test_parse_horizons_normalises_and_sorts(self):
        self.assertEqual(av.parse_horizons("5,1,5,10"), (1, 5, 10))
        self.assertEqual(av.parse_horizons((3, 3, 1)), (1, 3))
        self.assertEqual(av.parse_horizons(["20", "5"]), (5, 20))
        self.assertEqual(av.parse_horizons(None), av.DEFAULT_HORIZONS)

    def test_parse_horizons_rejects_bad_values(self):
        for value in ("0", "-1", "1.5", "a", "", "1,,2", [], [1, 0]):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    av.parse_horizons(value)

    def test_parse_day_is_strict(self):
        self.assertEqual(av.parse_day("2026-01-05"), "2026-01-05")
        self.assertEqual(av.parse_day(" 2024-02-29 "), "2024-02-29")
        for value in (None, "", "2026-1-05", "2026/01/05", "2026-13-01", "2026-02-29"):
            with self.subTest(value=value):
                self.assertIsNone(av.parse_day(value))

    def test_action_aliases_and_ordinals(self):
        self.assertEqual(av.canonical_action("BUY"), "买入")
        self.assertEqual(av.canonical_action(" Hold "), "持有")
        self.assertEqual(av.canonical_action("卖出"), "卖出")
        self.assertIsNone(av.canonical_action("加仓"))
        self.assertEqual(av.action_ordinal("买入"), 2)
        self.assertEqual(av.action_ordinal("持有"), 1)
        self.assertEqual(av.action_ordinal("卖出"), 0)
        self.assertIsNone(av.action_ordinal("unknown"))

    def test_bucket_boundaries_are_right_closed(self):
        self.assertEqual(av.bucket_index(None), 0)
        self.assertEqual(av.bucket_index(0.4999), 0)
        self.assertEqual(av.bucket_index(0.50), 1)
        self.assertEqual(av.bucket_index(0.5999), 1)
        self.assertEqual(av.bucket_index(0.60), 2)
        self.assertEqual(av.bucket_index(0.6999), 2)
        self.assertEqual(av.bucket_index(0.70), 3)
        self.assertEqual(av.bucket_index(1.0), 3)

    def test_normalise_signal_accepts_day_or_created_at(self):
        first = av.normalise_signal(
            {
                "day": "2026-01-05",
                "stock_code": "000001",
                "action": "buy",
                "confidence": "0.66",
            }
        )
        self.assertEqual(
            first,
            {
                "day": "2026-01-05",
                "code": "000001",
                "action": "买入",
                "confidence": 0.66,
                "kind": "unknown",
            },
        )
        second = av.normalise_signal(
            {
                "created_at": "2026-01-06 09:00:00",
                "code": "000002",
                "action": "持有",
            }
        )
        self.assertEqual(
            second,
            {
                "day": "2026-01-06",
                "code": "000002",
                "action": "持有",
                "confidence": 0.0,
                "kind": "unknown",
            },
        )

    def test_normalise_signal_drops_bad_rows(self):
        self.assertIsNone(av.normalise_signal(None))
        self.assertIsNone(av.normalise_signal("not-a-mapping"))
        self.assertIsNone(av.normalise_signal({"day": "bad", "stock_code": "A", "action": "买入"}))
        self.assertIsNone(av.normalise_signal({"day": "2026-01-05", "action": "买入"}))
        self.assertIsNone(
            av.normalise_signal(
                {"day": "2026-01-05", "stock_code": "A", "action": "加仓"}
            )
        )


class AnalysisValueStatsTest(unittest.TestCase):
    def test_summarise(self):
        self.assertEqual(
            av.summarise([1, 2, 3, 4]),
            {"n": 4, "mean": 2.5, "median": 2.5, "win_rate": 100.0},
        )
        self.assertEqual(
            av.summarise([-1, 0, 1]),
            {"n": 3, "mean": 0.0, "median": 0.0, "win_rate": 33.3},
        )
        self.assertEqual(
            av.summarise([None, 2, None]),
            {"n": 1, "mean": 2.0, "median": 2.0, "win_rate": 100.0},
        )
        self.assertEqual(
            av.summarise([]),
            {"n": 0, "mean": None, "median": None, "win_rate": None},
        )

    def test_tier_rows_are_fixed_and_keep_action_order(self):
        items = [
            {"action": "买入", "ret": 10.0},
            {"action": "买入", "ret": 20.0},
            {"action": "持有", "ret": -5.0},
        ]
        rows = av.tier_rows(items)
        self.assertEqual([row["action"] for row in rows], ["买入", "持有", "卖出"])
        self.assertEqual([row["ordinal"] for row in rows], [2, 1, 0])
        self.assertEqual(rows[0]["n"], 2)
        self.assertEqual(rows[0]["mean"], 15.0)
        self.assertEqual(rows[0]["median"], 15.0)
        self.assertEqual(rows[0]["win_rate"], 100.0)
        self.assertEqual(rows[1]["mean"], -5.0)
        self.assertEqual(rows[1]["win_rate"], 0.0)
        self.assertEqual(rows[2]["n"], 0)
        self.assertIsNone(rows[2]["mean"])

    def test_excess_rows_ignore_missing_benchmark(self):
        items = [
            {"action": "买入", "excess": 9.0},
            {"action": "买入", "excess": None},
            {"action": "持有", "excess": -6.0},
        ]
        rows = {row["action"]: row for row in av.excess_rows(items)}
        self.assertEqual(rows["买入"]["n"], 1)
        self.assertEqual(rows["买入"]["mean"], 9.0)
        self.assertEqual(rows["持有"]["mean"], -6.0)
        self.assertEqual(rows["卖出"]["n"], 0)

    def test_observations_adds_return_and_excess(self):
        records = [
            {"day": "2026-01-05", "code": "A", "action": "买入", "confidence": 0.8}
        ]
        series = _series(
            ["2026-01-05", "2026-01-06", "2026-01-07"], [10.0, 11.0, 12.1]
        )
        bench = _series(
            ["2026-01-05", "2026-01-06", "2026-01-07"], [100.0, 101.0, 102.01]
        )
        items = av.observations(records, lambda code: series, bench, 2)
        self.assertEqual(len(items), 1)
        self.assertAlmostEqual(items[0]["ret"], 21.0, places=6)
        self.assertAlmostEqual(items[0]["excess"], 18.99, places=6)

    def test_observations_drops_missing_day_and_unmatured_horizon(self):
        records = [
            {"day": "2026-01-05", "code": "A", "action": "买入", "confidence": 0.8}
        ]
        series = _series(["2026-01-05", "2026-01-06"], [10.0, 11.0])
        self.assertEqual(av.observations(records, lambda code: series, None, 5), [])
        self.assertEqual(av.observations(records, lambda code: None, None, 1), [])
        other_day = [
            {"day": "2026-01-09", "code": "A", "action": "买入", "confidence": 0.8}
        ]
        self.assertEqual(av.observations(other_day, lambda code: series, None, 1), [])

    def test_observations_accepts_dict_and_dataframe_like_series(self):
        records = [
            {"day": "2026-01-05", "code": "A", "action": "买入", "confidence": 0.8}
        ]
        data = {
            "dates": ["2026-01-05", "2026-01-06"],
            "closes": [10.0, 12.0],
        }
        self.assertEqual(
            av.observations(records, lambda code: data, None, 1)[0]["ret"], 20.0
        )

        class FakeFrame:
            def get(self, key):
                return {
                    "date": ["2026-01-05", "2026-01-06"],
                    "close": [10.0, 15.0],
                }[key]

        self.assertEqual(
            av.observations(records, lambda code: FakeFrame(), None, 1)[0]["ret"], 50.0
        )


class AnalysisValueCrossSectionTest(unittest.TestCase):
    def _items(self, day="2026-01-05"):
        return [
            {
                "day": day,
                "code": f"C{index}",
                "action": action,
                "confidence": confidence,
                "ret": ret,
            }
            for index, (action, confidence, ret) in enumerate(
                [
                    ("卖出", 0.1, 1.0),
                    ("持有", 0.2, 2.0),
                    ("买入", 0.3, 3.0),
                    ("持有", 0.4, 4.0),
                    ("卖出", 0.5, 5.0),
                ]
            )
        ]

    def test_cross_section_ic_confidence_is_positive(self):
        ic = av.cross_section_ic(self._items())
        self.assertEqual(ic["min_obs"], 5)
        self.assertEqual(ic["sections"], 1)
        self.assertEqual(ic["days"], 1)
        self.assertEqual(ic["confidence"]["n"], 1)
        self.assertAlmostEqual(ic["confidence"]["mean"], 1.0, places=6)
        self.assertEqual(ic["confidence"]["positive"], 1)
        self.assertEqual(ic["action"]["n"], 1)
        self.assertAlmostEqual(ic["action"]["mean"], 0.0, places=6)
        self.assertEqual(ic["action"]["positive"], 0)

    def test_cross_section_ic_skips_short_days(self):
        one = self._items()[:1]
        four = self._items()[:4]
        for items in (one, four, []):
            ic = av.cross_section_ic(items)
            self.assertEqual(ic["sections"], 0)
            self.assertEqual(ic["days"], 0)

    def test_cross_section_ic_counts_days_without_defined_ic(self):
        items = [
            {
                "day": "2026-01-05",
                "code": f"C{index}",
                "action": "持有",
                "confidence": 0.5,
                "ret": float(index),
            }
            for index in range(5)
        ]
        ic = av.cross_section_ic(items)
        self.assertEqual(ic["sections"], 1)
        self.assertEqual(ic["days"], 0)
        self.assertEqual(ic["confidence"]["n"], 0)
        self.assertEqual(ic["action"]["n"], 0)

    def test_confidence_buckets_exact_boundaries_and_demean(self):
        returns = [10.0, 20.0, 30.0, 40.0, 50.0, 60.0]
        confidences = [0.4999, 0.50, 0.5999, 0.60, 0.6999, 0.70]
        items = [
            {
                "day": "2026-01-05",
                "code": f"C{index}",
                "action": "持有",
                "confidence": confidence,
                "ret": ret,
            }
            for index, (confidence, ret) in enumerate(zip(confidences, returns))
        ]
        rows = av.confidence_buckets(items)
        self.assertEqual(
            [row["bucket"] for row in rows],
            ["<0.50", "0.50-0.60", "0.60-0.70", ">=0.70"],
        )
        self.assertEqual([row["n"] for row in rows], [1, 2, 2, 1])
        self.assertEqual([row["mean"] for row in rows], [-25.0, -10.0, 10.0, 25.0])
        self.assertEqual([row["win_rate"] for row in rows], [0.0, 0.0, 100.0, 100.0])

    def test_confidence_buckets_demean_per_day(self):
        items = [
            {
                "day": "2026-01-05",
                "code": "A",
                "action": "持有",
                "confidence": 0.50,
                "ret": 0.0,
            },
            {
                "day": "2026-01-05",
                "code": "B",
                "action": "持有",
                "confidence": 0.70,
                "ret": 10.0,
            },
            {
                "day": "2026-01-06",
                "code": "A",
                "action": "持有",
                "confidence": 0.50,
                "ret": 100.0,
            },
            {
                "day": "2026-01-06",
                "code": "B",
                "action": "持有",
                "confidence": 0.70,
                "ret": 110.0,
            },
        ]
        rows = {row["bucket"]: row for row in av.confidence_buckets(items)}
        self.assertEqual(rows["0.50-0.60"]["n"], 2)
        self.assertEqual(rows["0.50-0.60"]["mean"], -5.0)
        self.assertEqual(rows[">=0.70"]["mean"], 5.0)

    def test_analyse_end_to_end_with_fake_series(self):
        days = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08"]
        frames = {
            "A": _series(days, [10.0, 11.0, 12.0, 13.0]),
            "B": _series(days, [20.0, 20.0, 20.0, 20.0]),
            "C": _series(days, [30.0, 27.0, 24.0, 21.0]),
            "IDX000300": _series(days, [100.0, 101.0, 102.0, 103.0]),
        }
        signals = [
            _record("2026-01-05", "A", "买入", 0.80),
            _record("2026-01-05", "B", "持有", 0.55),
            _record("2026-01-05", "C", "卖出", 0.51),
            _record("2026-01-06", "A", "买入", 0.80),
            _record("2026-01-06", "B", "持有", 0.55),
            _record("2026-01-06", "C", "卖出", 0.51),
        ]
        payload = av.analyse(
            signals, lambda code: frames.get(code), horizons=(1,)
        )
        self.assertEqual(payload["rows"], 6)
        self.assertEqual(payload["days"], 2)
        self.assertEqual(payload["first_day"], "2026-01-05")
        self.assertEqual(payload["last_day"], "2026-01-06")
        self.assertTrue(payload["benchmark_available"])
        section = payload["horizons"][0]
        self.assertEqual(section["horizon"], 1)
        self.assertEqual(section["observations"], 6)
        tiers = {row["action"]: row for row in section["tiers"]}
        self.assertEqual(tiers["买入"]["n"], 2)
        self.assertEqual(tiers["买入"]["mean"], 9.55)
        self.assertEqual(tiers["买入"]["median"], 9.55)
        self.assertEqual(tiers["持有"]["n"], 2)
        self.assertEqual(tiers["持有"]["mean"], 0.0)
        self.assertEqual(tiers["卖出"]["n"], 2)
        self.assertEqual(tiers["卖出"]["mean"], -10.56)
        excess = {row["action"]: row for row in section["excess"]["rows"]}
        self.assertEqual(excess["买入"]["n"], 2)
        self.assertEqual(excess["买入"]["mean"], 8.55)
        self.assertEqual(section["ic"]["days"], 0)
        buckets = section["buckets"]
        self.assertEqual([bucket["n"] for bucket in buckets], [0, 4, 0, 2])
        self.assertEqual(buckets[1]["mean"], -4.94)
        self.assertEqual(buckets[3]["mean"], 9.88)

    def test_analyse_does_not_deduplicate_identical_rows(self):
        signals = [
            _record("2026-01-05", "A", "买入", 0.8),
            _record("2026-01-05", "A", "买入", 0.8),
        ]
        series = _series(["2026-01-05", "2026-01-06"], [10.0, 11.0])
        payload = av.analyse(
            signals, lambda code: series if code == "A" else None, horizons=(1,)
        )
        self.assertEqual(payload["rows"], 2)
        self.assertEqual(payload["days"], 1)
        self.assertEqual(payload["horizons"][0]["observations"], 2)
        self.assertEqual(payload["horizons"][0]["tiers"][0]["n"], 2)

    def test_analyse_without_benchmark_keeps_tiers(self):
        signals = [_record("2026-01-05", "A", "买入", 0.8)]
        series = _series(["2026-01-05", "2026-01-06"], [10.0, 11.0])
        payload = av.analyse(signals, lambda code: series if code == "A" else None, horizons=(1,))
        self.assertFalse(payload["benchmark_available"])
        section = payload["horizons"][0]
        self.assertEqual(section["tiers"][0]["n"], 1)
        self.assertEqual(section["tiers"][0]["mean"], 10.0)
        self.assertFalse(section["excess"]["available"])
        self.assertEqual(section["excess"]["rows"][0]["n"], 0)
        self.assertEqual(section["ic"]["days"], 0)

    def test_analyse_drops_missing_stock_and_unknown_action(self):
        signals = [
            _record("2026-01-05", "A", "买入", 0.8),
            _record("2026-01-05", "MISSING", "买入", 0.8),
            {"day": "2026-01-05", "stock_code": "A", "action": "加仓"},
        ]
        series = _series(["2026-01-05", "2026-01-06"], [10.0, 11.0])
        payload = av.analyse(
            signals,
            lambda code: series if code == "A" else None,
            horizons=(1,),
            benchmark="",
        )
        self.assertEqual(payload["rows"], 2)
        self.assertEqual(payload["horizons"][0]["observations"], 1)
        self.assertEqual(payload["horizons"][0]["tiers"][0]["n"], 1)

    def test_analyse_empty_and_unmatured(self):
        empty = av.analyse([], lambda code: None, horizons=(1,))
        self.assertEqual(empty["rows"], 0)
        self.assertEqual(empty["days"], 0)
        self.assertIsNone(empty["first_day"])
        self.assertIsNone(empty["last_day"])
        section = empty["horizons"][0]
        self.assertEqual(section["observations"], 0)
        self.assertEqual(section["tiers"][0]["n"], 0)
        self.assertEqual(section["ic"]["days"], 0)
        self.assertEqual([bucket["n"] for bucket in section["buckets"]], [0, 0, 0, 0])

        signals = [_record("2026-01-05", "A", "买入", 0.8)]
        short = _series(["2026-01-05", "2026-01-06"], [10.0, 11.0])
        payload = av.analyse(signals, lambda code: short, horizons=(5,))
        self.assertEqual(payload["horizons"][0]["observations"], 0)

    def test_analyse_horizon_order_and_invalid(self):
        self.assertEqual(
            [section["horizon"] for section in av.analyse([], lambda code: None, horizons=(20, 1, 5))["horizons"]],
            [1, 5, 20],
        )
        with self.assertRaises(ValueError):
            av.analyse([], lambda code: None, horizons=(0,))

    def test_analyse_is_deterministic(self):
        days = ["2026-01-05", "2026-01-06"]
        signals = [
            _record("2026-01-05", "A", "买入", 0.8),
            _record("2026-01-05", "B", "卖出", 0.4),
        ]
        frames = {
            "A": _series(days, [10.0, 11.0]),
            "B": _series(days, [20.0, 19.0]),
            "IDX000300": _series(days, [100.0, 101.0]),
        }
        first = av.analyse(signals, lambda code: frames.get(code), horizons=(1,))
        second = av.analyse(signals, lambda code: frames.get(code), horizons=(1,))
        self.assertEqual(first, second)


class AnalysisValueLoaderTest(unittest.TestCase):
    def test_make_series_for_caches_and_degrades(self):
        calls = []

        def fake_load(code):
            calls.append(code)
            if code == "BAD":
                raise RuntimeError("mongo down")
            return (["2026-01-05"], [10.0])

        with mock.patch.object(av.bar_store, "load_bars", side_effect=fake_load):
            series_for = av.make_series_for()
            self.assertEqual(series_for("A"), (["2026-01-05"], [10.0]))
            self.assertEqual(series_for("A"), (["2026-01-05"], [10.0]))
            self.assertIsNone(series_for("BAD"))
            self.assertIsNone(series_for("BAD"))
        self.assertEqual(calls, ["A", "BAD"])

    def test_make_series_for_switches_collection_and_restores(self):
        original = av.bar_store.COLL
        calls = []

        def fake_load(code):
            calls.append((code, av.bar_store.COLL))
            if code == "BAD":
                raise RuntimeError("mongo down")
            return (["2026-01-05"], [10.0])

        with mock.patch.object(av.bar_store, "load_bars", side_effect=fake_load):
            series_for = av.make_series_for(collection="TEST_COLLECTION")
            self.assertEqual(series_for("A"), (["2026-01-05"], [10.0]))
            self.assertEqual(series_for("A"), (["2026-01-05"], [10.0]))
            self.assertIsNone(series_for("BAD"))

        self.assertEqual(
            calls,
            [("A", "TEST_COLLECTION"), ("BAD", "TEST_COLLECTION")],
        )
        self.assertEqual(av.bar_store.COLL, original)
        self.assertEqual(av.DEFAULT_BARS_COLLECTION, "daily_bars_frozen")

    def test_load_signals_is_filtered_and_ordered(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "signals.db"
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE signals (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "stock_code TEXT, action TEXT, confidence REAL, mode TEXT, created_at TEXT)"
            )
            rows = [
                ("000001", "买入", 0.8, "real", "2026-01-05 09:00:00"),
                ("000002", "持有", 0.5, "real", "2026-01-06 09:00:00"),
                ("000003", "买入", 0.9, "sim", "2026-01-07 09:00:00"),
                ("000004", "加仓", 0.7, "real", "2026-01-08 09:00:00"),
                ("000005", "卖出", 0.6, "real", "2026-01-09 09:00:00"),
            ]
            conn.executemany(
                "INSERT INTO signals (stock_code, action, confidence, mode, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()
            conn.close()

            loaded = av.load_signals(db_path=path)
            self.assertEqual([row["stock_code"] for row in loaded], ["000001", "000002", "000005"])
            self.assertEqual([row["action"] for row in loaded], ["买入", "持有", "卖出"])

            since = av.load_signals(since="2026-01-06", db_path=path)
            self.assertEqual([row["stock_code"] for row in since], ["000002", "000005"])

    def test_load_signals_missing_database_is_readable_error(self):
        with tempfile.TemporaryDirectory() as temp:
            missing = Path(temp) / "missing.db"
            with self.assertRaises(av.SignalDataError):
                av.load_signals(db_path=missing)


class AnalysisValueCliTest(unittest.TestCase):
    def test_empty_data_is_rc_zero(self):
        code, out, err = _run(["--json"], signals_loader=lambda since=None: [])
        self.assertEqual(code, 0)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(list(payload.keys()), list(av.PAYLOAD_KEYS))
        self.assertEqual(payload["rows"], 0)
        self.assertEqual(payload["horizons"], [])
        self.assertIsNone(payload["error"])
        self.assertIn("没有可分析的信号", err)

    def test_empty_text_is_readable(self):
        code, out, _err = _run([], signals_loader=lambda since=None: [])
        self.assertEqual(code, 0)
        self.assertIn("没有可分析的信号", out)

    def test_invalid_horizons_return_two_without_loading(self):
        def loader(since=None):
            raise AssertionError("loader should not be called")

        code, _out, _err = _run(["--horizons", "0,-1"], signals_loader=loader)
        self.assertEqual(code, 2)

    def test_invalid_since_returns_two(self):
        code, _out, _err = _run(["--since", "2026-13-01"], signals_loader=lambda since=None: [])
        self.assertEqual(code, 2)

    def test_loader_failure_is_rc_zero_with_error(self):
        def loader(since=None):
            raise RuntimeError("db locked")

        code, out, err = _run(["--json"], signals_loader=loader)
        self.assertEqual(code, 0)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(list(payload.keys()), list(av.PAYLOAD_KEYS))
        self.assertIn("db locked", payload["error"])
        self.assertIn("读取信号失败", err)
        self.assertEqual(payload["rows"], 0)

    def test_series_factory_failure_is_rc_zero(self):
        signals = [_record("2026-01-05", "A", "买入", 0.8)]

        def factory():
            raise RuntimeError("mongo down")

        code, out, err = _run(
            ["--json", "--horizons", "1"],
            signals_loader=lambda since=None: signals,
            series_for_factory=factory,
        )
        self.assertEqual(code, 0)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(payload["rows"], 1)
        self.assertFalse(payload["benchmark_available"])
        self.assertEqual(payload["horizons"][0]["observations"], 0)
        self.assertIn("取数器初始化失败", err)

    def test_json_key_order_is_fixed(self):
        days = ["2026-01-05", "2026-01-06"]
        signals = [
            _record("2026-01-05", "A", "买入", 0.8),
            _record("2026-01-05", "B", "卖出", 0.4),
        ]
        frames = {
            "A": _series(days, [10.0, 11.0]),
            "B": _series(days, [20.0, 19.0]),
            "IDX000300": _series(days, [100.0, 101.0]),
        }
        code, out, err = _run(
            ["--json", "--horizons", "1"],
            signals_loader=lambda since=None: signals,
            series_for_factory=lambda: (lambda code: frames.get(code)),
        )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(list(payload.keys()), list(av.PAYLOAD_KEYS))
        section = payload["horizons"][0]
        self.assertEqual(list(section.keys()), list(av.SECTION_KEYS))
        self.assertEqual(list(section["tiers"][0].keys()), list(av.TIER_KEYS))
        self.assertEqual([row["action"] for row in section["tiers"]], ["买入", "持有", "卖出"])
        self.assertEqual(list(section["excess"].keys()), list(av.EXCESS_KEYS))
        self.assertEqual(list(section["ic"].keys()), list(av.IC_KEYS))
        self.assertEqual(
            list(section["ic"]["confidence"].keys()), list(av.METRIC_KEYS)
        )
        self.assertEqual(list(section["buckets"][0].keys()), list(av.BUCKET_KEYS))

    def test_json_output_is_deterministic(self):
        days = ["2026-01-05", "2026-01-06"]
        signals = [_record("2026-01-05", "A", "买入", 0.8)]
        frames = {
            "A": _series(days, [10.0, 11.0]),
            "IDX000300": _series(days, [100.0, 101.0]),
        }
        kwargs = {
            "signals_loader": lambda since=None: signals,
            "series_for_factory": lambda: (lambda code: frames.get(code)),
        }
        first = _run(["--json", "--horizons", "1"], **kwargs)
        second = _run(["--json", "--horizons", "1"], **kwargs)
        self.assertEqual(first[0], 0)
        self.assertEqual(first[1], second[1])


class AnalysisValueRenderTest(unittest.TestCase):
    def _payload(self):
        days = ["2026-01-05", "2026-01-06", "2026-01-07"]
        signals = [
            _record("2026-01-05", "A", "买入", 0.8),
            _record("2026-01-05", "B", "持有", 0.55),
            _record("2026-01-05", "C", "卖出", 0.51),
        ]
        frames = {
            "A": _series(days, [10.0, 11.0, 12.0]),
            "B": _series(days, [20.0, 20.0, 20.0]),
            "C": _series(days, [30.0, 27.0, 24.0]),
            "IDX000300": _series(days, [100.0, 101.0, 102.0]),
        }
        return av.analyse(signals, lambda code: frames.get(code), horizons=(1, 2))

    def test_text_report_has_all_sections(self):
        lines = av.render_text(self._payload())
        text = "\n".join(lines)
        self.assertIn("horizon 1", text)
        self.assertIn("分层均值", text)
        self.assertIn("超额", text)
        self.assertIn("rank IC", text)
        self.assertIn("置信度分位", text)
        self.assertIn("买入", text)

    def test_text_lines_fit_display_width(self):
        out = io.StringIO()
        with redirect_stdout(out):
            av._emit(av.render_text(self._payload()))
        for line in out.getvalue().splitlines():
            with self.subTest(line=line):
                self.assertLessEqual(_display_width(line), av.LINE_WIDTH)

    def test_text_without_benchmark_and_without_bars(self):
        payload = av.analyse(
            [_record("2026-01-05", "A", "买入", 0.8)],
            lambda code: None,
            horizons=(5,),
        )
        text = "\n".join(av.render_text(payload))
        self.assertIn("基准无 K 线", text)
        self.assertIn("没有可用收益", text)
        self.assertIn("没有可用 K 线", text)

    def test_text_error_payload(self):
        payload = av._empty_payload(None, av.DEFAULT_BENCHMARK, error="读不了")
        text = "\n".join(av.render_text(payload))
        self.assertIn("错误：读不了", text)


class AnalysisValueKindTest(unittest.TestCase):
    """``--by-kind``：归一规则、三桶 n 守恒、统计拆分与输出契约。"""

    def test_normalise_kind_matrix(self):
        for value, expected in (
            ("deep", "deep"),
            ("Deep", "deep"),
            ("DEEP", "deep"),
            (" deep ", "deep"),
            ("fast", "fast"),
            ("FAST", "fast"),
            (" fast\n", "fast"),
            (None, "unknown"),
            ("", "unknown"),
            ("   ", "unknown"),
            ("unknown", "unknown"),
            ("full", "unknown"),
            ("deep_analysis", "unknown"),
            (0, "unknown"),
            (True, "unknown"),
            (b"deep", "unknown"),
            (["deep"], "unknown"),
        ):
            with self.subTest(value=value):
                self.assertEqual(av.normalise_kind(value), expected)

    def test_normalise_signal_carries_canonical_kind(self):
        first = av.normalise_signal(
            {
                "day": "2026-01-05",
                "stock_code": "A",
                "action": "买入",
                "analysis_kind": "DEEP",
            }
        )
        self.assertEqual(first["kind"], "deep")
        second = av.normalise_signal(
            {
                "day": "2026-01-05",
                "stock_code": "A",
                "action": "买入",
                "analysis_kind": " Fast ",
            }
        )
        self.assertEqual(second["kind"], "fast")
        missing = av.normalise_signal(
            {"day": "2026-01-05", "stock_code": "A", "action": "买入"}
        )
        self.assertEqual(missing["kind"], "unknown")
        empty = av.normalise_signal(
            {
                "day": "2026-01-05",
                "stock_code": "A",
                "action": "买入",
                "analysis_kind": "",
            }
        )
        self.assertEqual(empty["kind"], "unknown")

    def _payload(self):
        days = ["2026-01-05", "2026-01-06"]
        frames = {
            "A": _series(days, [10.0, 11.0]),
            "B": _series(days, [20.0, 22.0]),
            "C": _series(days, [30.0, 24.0]),
            "IDX000300": _series(days, [100.0, 101.0]),
        }
        signals = [
            _kind_record("2026-01-05", "A", "买入", 0.8, kind="deep"),
            _kind_record("2026-01-05", "B", "买入", 0.7, kind="FAST"),
            _kind_record("2026-01-05", "C", "卖出", 0.4, kind=" Deep "),
            _kind_record("2026-01-05", "B", "持有", 0.5, kind=None),
        ]
        return av.analyse(
            signals,
            lambda code: frames.get(code),
            horizons=(1,),
            by_kind=True,
        )

    def test_kind_buckets_fixed_order_and_n_sum(self):
        payload = self._payload()
        kinds = payload["kinds"]
        self.assertEqual(list(kinds), list(av.KINDS_KEYS))
        buckets = kinds["buckets"]
        self.assertEqual(
            [bucket["kind"] for bucket in buckets], ["deep", "fast", "unknown"]
        )
        self.assertEqual([bucket["n"] for bucket in buckets], [2, 1, 1])
        self.assertEqual(sum(bucket["n"] for bucket in buckets), payload["rows"])
        self.assertEqual(payload["rows"], 4)

        per_bucket_obs = [
            bucket["horizons"][0]["observations"] for bucket in buckets
        ]
        self.assertEqual(per_bucket_obs, [2, 1, 1])
        self.assertEqual(
            sum(per_bucket_obs), payload["horizons"][0]["observations"]
        )

    def test_kind_stats_match_manual_split(self):
        payload = self._payload()
        kinds = {bucket["kind"]: bucket for bucket in payload["kinds"]["buckets"]}

        deep = kinds["deep"]["horizons"][0]
        self.assertEqual(list(deep), list(av.KIND_SECTION_KEYS))
        deep_tiers = {row["action"]: row for row in deep["tiers"]}
        self.assertEqual(deep_tiers["买入"]["n"], 1)
        self.assertEqual(deep_tiers["买入"]["mean"], 10.0)
        self.assertEqual(deep_tiers["卖出"]["mean"], -20.0)
        deep_excess = {row["action"]: row for row in deep["excess"]["rows"]}
        self.assertTrue(deep["excess"]["available"])
        self.assertEqual(deep_excess["买入"]["mean"], 9.0)
        self.assertEqual(deep_excess["卖出"]["mean"], -21.0)

        fast = kinds["fast"]["horizons"][0]
        fast_tiers = {row["action"]: row for row in fast["tiers"]}
        self.assertEqual(fast_tiers["买入"]["n"], 1)
        self.assertEqual(fast_tiers["买入"]["mean"], 10.0)
        self.assertEqual(fast_tiers["持有"]["n"], 0)

        unknown = kinds["unknown"]["horizons"][0]
        unknown_tiers = {row["action"]: row for row in unknown["tiers"]}
        self.assertEqual(unknown_tiers["持有"]["n"], 1)
        self.assertEqual(unknown_tiers["持有"]["mean"], 10.0)
        self.assertEqual(unknown_tiers["卖出"]["n"], 0)

    def test_missing_kind_column_all_rows_unknown(self):
        signals = [
            _record("2026-01-05", "A", "买入", 0.8),
            _record("2026-01-05", "B", "持有", 0.5),
        ]
        payload = av.analyse(
            signals, lambda code: None, horizons=(1,), by_kind=True
        )
        buckets = payload["kinds"]["buckets"]
        self.assertEqual(
            [bucket["kind"] for bucket in buckets], ["deep", "fast", "unknown"]
        )
        self.assertEqual([bucket["n"] for bucket in buckets], [0, 0, 2])
        self.assertEqual(sum(bucket["n"] for bucket in buckets), payload["rows"])

    def test_by_kind_text_has_note_and_fixed_order(self):
        payload = self._payload()
        lines = av.render_text(payload)
        text = "\n".join(lines)
        self.assertIn("按 analysis_kind 分组", text)
        self.assertIn("选择偏差", text)
        self.assertIn("不能直接比较", text)
        self.assertIn(av.KIND_NOTE, text)
        self.assertLessEqual(_display_width(av.KIND_NOTE), av.LINE_WIDTH)
        counts = text.index(
            "分组行数：deep=2  fast=1  unknown=1（合计 4）"
        )
        self.assertGreater(counts, text.index("按 analysis_kind 分组"))
        self.assertIn("horizon 1 交易日 · 按 analysis_kind", text)
        self.assertIn("超额均值", text)
        for line in lines:
            with self.subTest(line=line):
                self.assertLessEqual(_display_width(line), av.LINE_WIDTH)

    def test_flags_off_keeps_legacy_payload_and_text(self):
        days = ["2026-01-05", "2026-01-06"]
        signals = [_kind_record("2026-01-05", "A", "买入", 0.8, kind="deep")]
        frames = {"A": _series(days, [10.0, 11.0])}

        off = av.analyse(signals, lambda code: frames.get(code), horizons=(1,))
        explicit = av.analyse(
            signals,
            lambda code: frames.get(code),
            horizons=(1,),
            by_kind=False,
            stability=False,
        )
        self.assertEqual(off, explicit)
        self.assertEqual(list(off), list(av.PAYLOAD_KEYS))
        self.assertNotIn("kinds", off)
        self.assertNotIn("stability", off)
        self.assertEqual(
            list(av._empty_payload(None, av.DEFAULT_BENCHMARK)),
            list(av.PAYLOAD_KEYS),
        )
        text = "\n".join(av.render_text(off))
        self.assertNotIn("analysis_kind", text)
        self.assertNotIn("动作稳定性", text)

    def test_json_new_keys_are_appended_in_order(self):
        days = ["2026-01-05", "2026-01-06"]
        signals = [
            _kind_record("2026-01-05", "A", "买入", 0.8, kind="deep"),
            _kind_record("2026-01-05", "B", "卖出", 0.4, kind="fast"),
        ]
        frames = {
            "A": _series(days, [10.0, 11.0]),
            "B": _series(days, [20.0, 19.0]),
            "IDX000300": _series(days, [100.0, 101.0]),
        }
        code, out, err = _run(
            ["--json", "--horizons", "1", "--by-kind", "--stability"],
            signals_loader=lambda since=None: signals,
            series_for_factory=lambda: (lambda code: frames.get(code)),
        )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(
            list(payload),
            list(av.PAYLOAD_KEYS) + ["kinds", "stability"],
        )
        kinds = payload["kinds"]
        self.assertEqual(list(kinds), list(av.KINDS_KEYS))
        for bucket in kinds["buckets"]:
            self.assertEqual(list(bucket), list(av.KIND_KEYS))
            self.assertEqual(
                list(bucket["horizons"][0]), list(av.KIND_SECTION_KEYS)
            )
            self.assertEqual(
                list(bucket["horizons"][0]["tiers"][0]), list(av.TIER_KEYS)
            )
            self.assertEqual(
                list(bucket["horizons"][0]["excess"]), list(av.EXCESS_KEYS)
            )
        stability = payload["stability"]
        self.assertEqual(list(stability), list(av.STABILITY_KEYS))
        self.assertEqual(
            list(stability["overall"]), list(av.STABILITY_STAT_KEYS)
        )
        # 旧键序没有被新块挤动：horizons 仍在 error 之前。
        self.assertLess(
            list(payload).index("horizons"), list(payload).index("error")
        )

    def test_empty_data_with_both_flags(self):
        code, out, err = _run(
            ["--json", "--by-kind", "--stability"],
            signals_loader=lambda since=None: [],
        )
        self.assertEqual(code, 0)
        self.assertIn("没有可分析的信号", err)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(
            list(payload),
            list(av.PAYLOAD_KEYS) + ["kinds", "stability"],
        )
        buckets = payload["kinds"]["buckets"]
        self.assertEqual(
            [bucket["kind"] for bucket in buckets], ["deep", "fast", "unknown"]
        )
        self.assertEqual([bucket["n"] for bucket in buckets], [0, 0, 0])
        self.assertEqual([bucket["horizons"] for bucket in buckets], [[], [], []])
        self.assertEqual(
            payload["stability"]["overall"],
            {
                "signals": 0,
                "sequences": 0,
                "flips": 0,
                "runs": 0,
                "mean_run": None,
            },
        )
        self.assertEqual(payload["stability"]["by_kind"], [])

    def test_single_row_signal_with_both_flags(self):
        days = ["2026-01-05", "2026-01-06"]
        signals = [_kind_record("2026-01-05", "A", "买入", 0.8, kind="deep")]
        frames = {"A": _series(days, [10.0, 11.0])}
        payload = av.analyse(
            signals,
            lambda code: frames.get(code),
            horizons=(1,),
            by_kind=True,
            stability=True,
        )
        self.assertEqual(payload["rows"], 1)
        self.assertEqual(payload["horizons"][0]["observations"], 1)
        self.assertEqual(
            [bucket["n"] for bucket in payload["kinds"]["buckets"]],
            [1, 0, 0],
        )
        self.assertEqual(
            payload["stability"]["overall"],
            {
                "signals": 1,
                "sequences": 1,
                "flips": 0,
                "runs": 1,
                "mean_run": 1.0,
            },
        )
        self.assertEqual(
            [row["kind"] for row in payload["stability"]["by_kind"]],
            ["deep"],
        )

    def test_load_signals_reads_analysis_kind_when_present(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "kinds.db"
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE signals (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "stock_code TEXT, action TEXT, confidence REAL, mode TEXT, "
                "created_at TEXT, analysis_kind TEXT)"
            )
            conn.executemany(
                "INSERT INTO signals (stock_code, action, confidence, mode, "
                "created_at, analysis_kind) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    ("000001", "买入", 0.8, "real", "2026-01-05 09:00:00", "Deep"),
                    ("000002", "持有", 0.5, "real", "2026-01-06 09:00:00", "FAST"),
                    ("000003", "卖出", 0.6, "real", "2026-01-07 09:00:00", None),
                    ("000004", "买入", 0.7, "real", "2026-01-08 09:00:00", ""),
                ],
            )
            conn.commit()
            conn.close()

            loaded = av.load_signals(db_path=path)
            self.assertEqual(
                [av.normalise_kind(row["analysis_kind"]) for row in loaded],
                ["deep", "fast", "unknown", "unknown"],
            )
            self.assertEqual(
                [row["kind"] for row in map(av.normalise_signal, loaded)],
                ["deep", "fast", "unknown", "unknown"],
            )

    def test_load_signals_without_analysis_kind_column_still_works(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "legacy.db"
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE signals (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "stock_code TEXT, action TEXT, confidence REAL, mode TEXT, "
                "created_at TEXT)"
            )
            conn.execute(
                "INSERT INTO signals (stock_code, action, confidence, mode, "
                "created_at) VALUES ('000001', '买入', 0.8, 'real', "
                "'2026-01-05 09:00:00')"
            )
            conn.commit()
            conn.close()

            loaded = av.load_signals(db_path=path)
            self.assertEqual(len(loaded), 1)
            self.assertNotIn("analysis_kind", loaded[0])
            record = av.normalise_signal(loaded[0])
            self.assertEqual(record["kind"], "unknown")


class AnalysisValueStabilityTest(unittest.TestCase):
    """``--stability``：flips / runs / mean_run 的定义与输出契约。"""

    def test_reference_sequence_aabb(self):
        ref = av.sequence_stability(["A", "A", "B", "B", "B"])
        self.assertEqual(
            ref,
            {"signals": 5, "flips": 1, "runs": 2, "mean_run": 2.5},
        )
        self.assertEqual(list(ref), ["signals", "flips", "runs", "mean_run"])
        self.assertEqual(ref["flips"], ref["runs"] - 1)
        self.assertEqual(ref["mean_run"], ref["signals"] / ref["runs"])

    def test_sequence_stability_boundaries(self):
        self.assertEqual(
            av.sequence_stability([]),
            {"signals": 0, "flips": 0, "runs": 0, "mean_run": None},
        )
        self.assertEqual(
            av.sequence_stability(["A"]),
            {"signals": 1, "flips": 0, "runs": 1, "mean_run": 1.0},
        )
        self.assertEqual(
            av.sequence_stability(["A", "B", "A", "B"]),
            {"signals": 4, "flips": 3, "runs": 4, "mean_run": 1.0},
        )
        self.assertEqual(
            av.sequence_stability(["A", "A", "A", "A"]),
            {"signals": 4, "flips": 0, "runs": 1, "mean_run": 4.0},
        )

    def test_action_sequences_sort_by_day_and_keep_input_order(self):
        records = [
            {"day": "2026-01-03", "code": "A", "action": "卖出"},
            {"day": "2026-01-01", "code": "A", "action": "买入"},
            {"day": "2026-01-02", "code": "A", "action": "持有"},
            {"day": "2026-01-02", "code": "A", "action": "买入"},
            {"day": "2026-01-01", "code": "B", "action": "卖出"},
        ]
        sequences = av.action_sequences(records)
        self.assertEqual(list(sequences), ["A", "B"])
        self.assertEqual(sequences["A"], ["买入", "持有", "买入", "卖出"])
        self.assertEqual(sequences["B"], ["卖出"])

    def test_stability_stats_pool_mean_run(self):
        records = [
            {"day": "2026-01-01", "code": "A", "action": "买入"},
            {"day": "2026-01-02", "code": "A", "action": "持有"},
            {"day": "2026-01-03", "code": "A", "action": "持有"},
            {"day": "2026-01-01", "code": "B", "action": "卖出"},
            {"day": "2026-01-02", "code": "B", "action": "卖出"},
        ]
        self.assertEqual(
            av.stability_stats(records),
            {
                "signals": 5,
                "sequences": 2,
                "flips": 1,
                "runs": 3,
                "mean_run": 1.67,
            },
        )

    def test_stability_report_splits_by_kind(self):
        records = [
            {"day": "2026-01-01", "code": "A", "action": "买入", "kind": "deep"},
            {"day": "2026-01-02", "code": "A", "action": "持有", "kind": "deep"},
            {"day": "2026-01-01", "code": "B", "action": "卖出", "kind": "fast"},
            {"day": "2026-01-01", "code": "C", "action": "持有", "kind": "unknown"},
        ]
        report = av.stability_report(records)
        self.assertEqual(list(report), list(av.STABILITY_KEYS))
        self.assertEqual(
            report["overall"],
            {
                "signals": 4,
                "sequences": 3,
                "flips": 1,
                "runs": 4,
                "mean_run": 1.0,
            },
        )
        self.assertEqual(
            [row["kind"] for row in report["by_kind"]],
            ["deep", "fast", "unknown"],
        )
        for row in report["by_kind"]:
            self.assertEqual(list(row), list(av.STABILITY_KIND_KEYS))
        deep = report["by_kind"][0]
        self.assertEqual(deep["signals"], 2)
        self.assertEqual(deep["sequences"], 1)
        self.assertEqual(deep["flips"], 1)
        self.assertEqual(deep["runs"], 2)
        self.assertEqual(deep["mean_run"], 1.0)

    def test_stability_report_missing_kind_only_unknown(self):
        records = [
            {"day": "2026-01-01", "code": "A", "action": "买入"},
            {"day": "2026-01-02", "code": "A", "action": "卖出"},
        ]
        report = av.stability_report(records)
        self.assertEqual(report["overall"]["signals"], 2)
        self.assertEqual(
            [row["kind"] for row in report["by_kind"]], ["unknown"]
        )
        self.assertEqual(report["by_kind"][0]["flips"], 1)

    def test_stability_counts_rows_even_without_bars(self):
        signals = [
            _kind_record("2026-01-05", "A", "买入", 0.8, kind="deep"),
            _kind_record("2026-01-06", "A", "持有", 0.8, kind="deep"),
            _kind_record("2026-01-05", "B", "卖出", 0.4, kind="fast"),
        ]
        payload = av.analyse(
            signals,
            lambda code: None,
            horizons=(1,),
            stability=True,
        )
        self.assertEqual(payload["rows"], 3)
        self.assertEqual(payload["horizons"][0]["observations"], 0)
        overall = payload["stability"]["overall"]
        self.assertEqual(overall["signals"], payload["rows"])
        self.assertEqual(overall["sequences"], 2)
        self.assertEqual(overall["flips"], 1)
        self.assertEqual(overall["runs"], 3)
        self.assertEqual(overall["mean_run"], 1.0)
        self.assertEqual(
            [row["kind"] for row in payload["stability"]["by_kind"]],
            ["deep", "fast"],
        )

    def test_stability_text_block_and_width(self):
        days = ["2026-01-05", "2026-01-06", "2026-01-07"]
        frames = {"A": _series(days, [10.0, 11.0, 12.0])}
        signals = [
            _kind_record("2026-01-05", "A", "买入", 0.8, kind="deep"),
            _kind_record("2026-01-06", "A", "卖出", 0.6, kind="deep"),
        ]
        payload = av.analyse(
            signals,
            lambda code: frames.get(code),
            horizons=(1,),
            stability=True,
        )
        lines = av.render_text(payload)
        text = "\n".join(lines)
        self.assertIn("动作稳定性（同一 code 按日排序）", text)
        self.assertIn("全样本", text)
        self.assertIn("deep", text)
        self.assertIn("平均段长", text)
        out = io.StringIO()
        with redirect_stdout(out):
            av._emit(lines)
        for line in out.getvalue().splitlines():
            with self.subTest(line=line):
                self.assertLessEqual(_display_width(line), av.LINE_WIDTH)

    def test_stability_empty_input(self):
        payload = av.analyse(
            [], lambda code: None, horizons=(1,), stability=True
        )
        self.assertEqual(
            payload["stability"],
            {
                "overall": {
                    "signals": 0,
                    "sequences": 0,
                    "flips": 0,
                    "runs": 0,
                    "mean_run": None,
                },
                "by_kind": [],
            },
        )
        empty = av._empty_payload(None, av.DEFAULT_BENCHMARK, stability=True)
        self.assertEqual(list(empty), list(av.PAYLOAD_KEYS) + ["stability"])
        self.assertEqual(empty["stability"], payload["stability"])

    def test_stability_cli_json_both_flags(self):
        days = ["2026-01-05", "2026-01-06", "2026-01-07"]
        signals = [
            _kind_record("2026-01-05", "A", "买入", 0.8, kind="deep"),
            _kind_record("2026-01-06", "A", "持有", 0.8, kind="deep"),
            _kind_record("2026-01-05", "B", "卖出", 0.4, kind="fast"),
        ]
        frames = {
            "A": _series(days, [10.0, 11.0, 12.0]),
            "B": _series(days, [20.0, 19.0, 18.0]),
        }
        code, out, err = _run(
            ["--json", "--horizons", "1", "--by-kind", "--stability"],
            signals_loader=lambda since=None: signals,
            series_for_factory=lambda: (lambda code: frames.get(code)),
        )
        self.assertEqual(code, 0)
        self.assertIn("基准 IDX000300 没有 K 线", err)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(
            list(payload),
            list(av.PAYLOAD_KEYS) + ["kinds", "stability"],
        )
        overall = payload["stability"]["overall"]
        self.assertEqual(overall["signals"], payload["rows"])
        self.assertEqual(overall["sequences"], 2)
        self.assertEqual(overall["flips"], 1)
        self.assertEqual(overall["runs"], 3)
        self.assertEqual(
            [row["kind"] for row in payload["stability"]["by_kind"]],
            ["deep", "fast"],
        )
        deep = payload["stability"]["by_kind"][0]
        self.assertEqual(deep["mean_run"], 1.0)
        self.assertEqual(
            [bucket["n"] for bucket in payload["kinds"]["buckets"]],
            [2, 1, 0],
        )


# ---------------------------------------------------------------------------
# --by-source：按结论来源分组
# ---------------------------------------------------------------------------

_NO_COLUMN = object()

# 旧版（--by-source 之前）默认关闭时的完整文本输出，逐字节基准。改动
# ``render_text`` 的既有行都会让这个字符串对不上——这是故意的。任务一给 IC
# 表加了「分数」行（数据没有 candidate_score，所以整列 n/a），是基准里唯一
# 相对 HEAD 的变化。
_LEGACY_TEXT = """\
analysis_value  信号=3  信号日=2  2026-01-05 ~ 2026-01-06
基准 IDX000300：可用
========================================================================================

horizon 1 交易日 · 有效观测 3
分层均值（%）
动作         n       均值       中位      胜率
----------------------------------------------
买入         2      +9.55      +9.55    100.0%
持有         1      +0.00      +0.00      0.0%
卖出         0        n/a        n/a       n/a

超额（相对 IDX000300，pp）
动作         n       均值       中位      胜率
----------------------------------------------
买入         2      +8.55      +8.55    100.0%
持有         1      -1.00      -1.00      0.0%
卖出         0        n/a        n/a       n/a

同日横截面 rank IC（单日 >=5 条；动作序数 买入=2/持有=1/卖出=0）
指标          截面≥5    有效天       均值       中位      正/总
---------------------------------------------------------------
置信度             0         0        n/a        n/a          -
动作               0         0        n/a        n/a          -
分数               0         0        n/a        n/a          -

置信度分位（同日 demean，%）
区间               n       均值       中位      胜率
----------------------------------------------------
<0.50              0        n/a        n/a       n/a
0.50-0.60          1      -5.00      -5.00      0.0%
0.60-0.70          0        n/a        n/a       n/a
>=0.70             2      +2.50      +2.50     50.0%

horizon 2 交易日 · 有效观测 3
分层均值（%）
动作         n       均值       中位      胜率
----------------------------------------------
买入         2     +19.09     +19.09    100.0%
持有         1      -5.00      -5.00      0.0%
卖出         0        n/a        n/a       n/a

超额（相对 IDX000300，pp）
动作         n       均值       中位      胜率
----------------------------------------------
买入         2     +17.10     +17.10    100.0%
持有         1      -7.00      -7.00      0.0%
卖出         0        n/a        n/a       n/a

同日横截面 rank IC（单日 >=5 条；动作序数 买入=2/持有=1/卖出=0）
指标          截面≥5    有效天       均值       中位      正/总
---------------------------------------------------------------
置信度             0         0        n/a        n/a          -
动作               0         0        n/a        n/a          -
分数               0         0        n/a        n/a          -

置信度分位（同日 demean，%）
区间               n       均值       中位      胜率
----------------------------------------------------
<0.50              0        n/a        n/a       n/a
0.50-0.60          1     -12.50     -12.50      0.0%
0.60-0.70          0        n/a        n/a       n/a
>=0.70             2      +6.25      +6.25     50.0%
"""


def _source_record(
    day,
    code,
    action,
    confidence=0.5,
    source=_NO_COLUMN,
    reasoning=None,
    score=_NO_COLUMN,
):
    """带 / 不带 ``decision_source``、可选 ``reasoning`` / ``candidate_score``。

    ``source=_NO_COLUMN``（默认）表示老库：行里没有这一列；``score`` 同理，
    默认表示老库没有 ``candidate_score`` 列（传 ``None`` 才是「列在、值为 NULL」）。
    """
    record = _record(day, code, action, confidence)
    if source is not _NO_COLUMN:
        record["decision_source"] = source
    if reasoning is not None:
        record["reasoning"] = reasoning
    if score is not _NO_COLUMN:
        record["candidate_score"] = score
    return record


def _source_market():
    """三日行情：A 涨、B 跌、基准小涨；返回 (days, frames, series_for)。"""
    days = ["2026-01-05", "2026-01-06", "2026-01-07"]
    frames = {
        "A": _series(days, [10.0, 11.0, 12.0]),
        "B": _series(days, [20.0, 19.0, 18.0]),
        "IDX000300": _series(days, [100.0, 101.0, 102.0]),
    }
    return days, frames, (lambda code: frames.get(code))


class AnalysisValueSourceTest(unittest.TestCase):
    """``--by-source``：来源归一、逐行口径、分组与报告块。"""

    def test_normalise_source_value_matrix(self):
        self.assertEqual(av.normalise_source_value("model"), "model")
        self.assertEqual(av.normalise_source_value(" Model "), "model")
        self.assertEqual(
            av.normalise_source_value("RULE_UPGRADE"), "rule_upgrade"
        )
        self.assertEqual(av.normalise_source_value("rule_floor"), "rule_floor")
        for value in (None, "", "   ", "unknown", "manual", 1, True, ["model"]):
            with self.subTest(value=value):
                self.assertIsNone(av.normalise_source_value(value))

    def test_normalise_source_auto_infers_per_row(self):
        # 行里没有 decision_source 字段（老库）→ 推断，组名带 (推断)。
        self.assertEqual(
            av.normalise_source({"reasoning": "［自动升级］ 规则命中"}),
            "rule_upgrade(推断)",
        )
        self.assertEqual(
            av.normalise_source({"reasoning": "评分不足"}), "model(推断)"
        )
        self.assertEqual(av.normalise_source({}), "model(推断)")
        # 逐行口径：字段在、但这一行「没写」（NULL / 空串 / 纯空白）同样回退
        # 推断 —— 历史行永远不会有真实值，不能因为字段存在就记 unknown。
        self.assertEqual(
            av.normalise_source({"decision_source": None}), "model(推断)"
        )
        self.assertEqual(
            av.normalise_source({"decision_source": ""}), "model(推断)"
        )
        self.assertEqual(
            av.normalise_source({"decision_source": "   "}), "model(推断)"
        )
        self.assertEqual(
            av.normalise_source(
                {"decision_source": None, "reasoning": "［自动升级］"}
            ),
            "rule_upgrade(推断)",
        )
        # 「列里写了但看不懂」≠「没写」：非空认不出的值记 unknown，不推断。
        self.assertEqual(
            av.normalise_source(
                {"decision_source": "unknown", "reasoning": "［自动升级］"}
            ),
            "unknown",
        )
        self.assertEqual(
            av.normalise_source(
                {"decision_source": "加仓", "reasoning": "［自动升级］"}
            ),
            "unknown",
        )
        self.assertEqual(
            av.normalise_source({"decision_source": " model "}), "model"
        )
        # 非 Mapping 一律 unknown。
        self.assertEqual(av.normalise_source(None), "unknown")
        self.assertEqual(av.normalise_source(["model"]), "unknown")

    def test_normalise_source_never_guesses_rule_floor(self):
        for text in (
            "［自动降级］ 置信度不足",
            "评分不足，降级",
            "rule_floor",
            "",
            None,
            123,
        ):
            with self.subTest(text=text):
                self.assertEqual(
                    av.normalise_source({"reasoning": text}), "model(推断)"
                )
        # 只认中文全角方括号的升级标记，半角不认。
        self.assertEqual(
            av.normalise_source({"reasoning": "[自动升级] 半角"}),
            "model(推断)",
        )
        self.assertEqual(
            av.normalise_source({"reasoning": "前面［自动升级］后面"}),
            "rule_upgrade(推断)",
        )

    def test_normalise_source_infer_override(self):
        row = {"reasoning": "［自动升级］"}
        self.assertEqual(
            av.normalise_source(row, infer=True), "rule_upgrade(推断)"
        )
        self.assertEqual(av.normalise_source(row, infer=False), "unknown")
        row = {"reasoning": "x", "decision_source": "rule_upgrade"}
        self.assertEqual(av.normalise_source(row, infer=False), "rule_upgrade")
        self.assertEqual(av.normalise_source(row, infer=True), "model(推断)")

    def test_source_is_inferred_truth_table(self):
        # 逐行语义：是否存在任何一行「只能靠推断」。空表没有这样的行。
        self.assertFalse(av.source_is_inferred([]))
        self.assertTrue(av.source_is_inferred([{"reasoning": "x"}]))
        self.assertTrue(av.source_is_inferred([{"decision_source": None}]))
        self.assertTrue(av.source_is_inferred([{"decision_source": ""}]))
        self.assertTrue(av.source_is_inferred([{"decision_source": "   "}]))
        self.assertFalse(av.source_is_inferred([{"decision_source": "model"}]))
        # 非空但认不出的值属于「写了但看不懂」，不是「没有写」，不算需要推断。
        self.assertFalse(
            av.source_is_inferred([{"decision_source": "unknown"}])
        )
        self.assertFalse(
            av.source_is_inferred([{"decision_source": "加仓"}])
        )
        # 混表：只要有一行只能推断就是 True（旧的整表口径在这里给 False）。
        self.assertTrue(
            av.source_is_inferred(
                [{"decision_source": None}, {"decision_source": "rule_floor"}]
            )
        )
        self.assertTrue(
            av.source_is_inferred(
                [{"decision_source": "model"}, {"reasoning": "x"}]
            )
        )

    def test_source_groups_fixed_order_and_no_empty_groups(self):
        rows = [
            {"decision_source": None},
            {"decision_source": "rule_floor"},
            {"decision_source": "model"},
            {"decision_source": "rule_upgrade"},
            {"decision_source": "MODEL"},
        ]
        groups = av.source_groups(rows)
        # 逐行口径：NULL 行回退推断（没有 reasoning → model(推断)），不再是
        # unknown；列口径组与推断组按 SOURCE_ORDER 的固定顺序并存。
        self.assertEqual(
            [name for name, _ in groups],
            ["model", "rule_upgrade", "rule_floor", "model(推断)"],
        )
        self.assertEqual([len(items) for _, items in groups], [2, 1, 1, 1])
        self.assertEqual(sum(len(items) for _, items in groups), len(rows))

    def test_source_groups_mixed_column_and_inferred_rows(self):
        """一行真实列值不再把同表的历史 NULL 行钉成 unknown。

        这正是本轮要修的口径：字段开始写入那天，既往行不能集体作废。
        """
        rows = [
            {"decision_source": "model", "reasoning": "［自动升级］"},
            {"decision_source": None, "reasoning": "［自动升级］ 规则命中"},
            {"decision_source": None, "reasoning": "评分不足"},
            {"reasoning": "［自动升级］ 老库没这列"},
            {"decision_source": "加仓", "reasoning": "［自动升级］"},
        ]
        groups = av.source_groups(rows)
        self.assertEqual(
            [name for name, _ in groups],
            [
                "model",
                "rule_upgrade(推断)",
                "model(推断)",
                "unknown",
            ],
        )
        self.assertEqual([len(items) for _, items in groups], [1, 2, 1, 1])
        self.assertEqual(sum(len(items) for _, items in groups), len(rows))

    def test_source_groups_inferred_when_column_missing(self):
        groups = av.source_groups(
            [
                {"reasoning": "［自动升级］ 规则命中"},
                {"reasoning": "评分不足"},
                {},
            ]
        )
        self.assertEqual(
            [name for name, _ in groups], ["rule_upgrade(推断)", "model(推断)"]
        )
        self.assertEqual([len(items) for _, items in groups], [1, 2])
        self.assertTrue(all(name.endswith("(推断)") for name, _ in groups))

    def test_source_report_direct(self):
        records = [
            {
                "day": "2026-01-05",
                "code": "A",
                "action": "买入",
                "confidence": 0.8,
                "kind": "unknown",
                "source": "model",
            },
            {
                "day": "2026-01-05",
                "code": "B",
                "action": "卖出",
                "confidence": 0.4,
                "kind": "unknown",
                "source": "rule_upgrade",
            },
        ]
        items = [
            {**records[0], "ret": 1.0, "excess": None},
            {**records[1], "ret": 3.0, "excess": None},
        ]
        report = av.source_report(records, {1: items}, (1,), False)
        self.assertEqual(list(report), list(av.SOURCES_KEYS))
        self.assertEqual(
            [bucket["source"] for bucket in report["buckets"]],
            ["model", "rule_upgrade"],
        )
        self.assertEqual([bucket["n"] for bucket in report["buckets"]], [1, 1])
        self.assertFalse(report["inferred"])
        section = report["buckets"][0]["horizons"][0]
        self.assertEqual(list(section), list(av.SOURCE_SECTION_KEYS))
        self.assertEqual(section["horizon"], 1)
        self.assertEqual(section["observations"], 1)
        self.assertEqual(list(section["summary"]), list(av.SOURCE_SUMMARY_KEYS))
        self.assertEqual(section["summary"]["mean"], 1.0)
        self.assertEqual(section["summary"]["win_rate"], 100.0)
        self.assertFalse(section["excess"]["available"])

    def test_source_report_marks_inferred(self):
        report = av.source_report(
            [{"source": "model(推断)"}, {"source": "rule_upgrade(推断)"}],
            {},
            (),
            False,
        )
        self.assertTrue(report["inferred"])
        self.assertEqual([bucket["n"] for bucket in report["buckets"]], [1, 1])
        self.assertEqual(report["note"], av.SOURCE_NOTE)
        # 逐行语义：只要有一组是推断出来的就算 inferred（旧实现要求整表都推断）。
        report = av.source_report(
            [{"source": "model"}, {"source": "model(推断)"}], {}, (), False
        )
        self.assertTrue(report["inferred"])
        # 整表只有一行 unknown（认不出）时不算推断。
        report = av.source_report([{"source": "unknown"}], {}, (), False)
        self.assertFalse(report["inferred"])
        # 空块也没有推断行。
        report = av.source_report([], {}, (), False)
        self.assertFalse(report["inferred"])

    def test_analyse_by_source_counts_sum_to_rows(self):
        _, _, series_for = _source_market()
        signals = [
            _source_record("2026-01-05", "A", "买入", 0.8, source="model"),
            _source_record(
                "2026-01-05", "B", "卖出", 0.4, source="rule_upgrade"
            ),
            _source_record("2026-01-06", "A", "买入", 0.7, source=None),
            # 逐行口径：这一行读不到列值，reasoning 的升级标记要采纳；它不再
            # 因为同表别的新行有真实值而被钉成 unknown。
            _source_record(
                "2026-01-06",
                "B",
                "卖出",
                0.6,
                source="",
                reasoning="［自动升级］ 该被采纳",
            ),
        ]
        payload = av.analyse(
            signals, series_for, horizons=(1,), by_source=True
        )
        self.assertEqual(list(payload), list(av.PAYLOAD_KEYS) + ["sources"])
        buckets = payload["sources"]["buckets"]
        self.assertEqual(
            [bucket["source"] for bucket in buckets],
            ["model", "rule_upgrade", "rule_upgrade(推断)", "model(推断)"],
        )
        self.assertEqual([bucket["n"] for bucket in buckets], [1, 1, 1, 1])
        self.assertEqual(sum(bucket["n"] for bucket in buckets), payload["rows"])
        self.assertTrue(payload["sources"]["inferred"])

    def test_analyse_by_source_off_by_default(self):
        _, _, series_for = _source_market()
        signals = [_source_record("2026-01-05", "A", "买入", 0.8)]
        payload = av.analyse(signals, series_for, horizons=(1,))
        self.assertEqual(list(payload), list(av.PAYLOAD_KEYS))
        self.assertNotIn("sources", payload)
        explicit = av.analyse(
            signals, series_for, horizons=(1,), by_source=False
        )
        self.assertEqual(payload, explicit)

    def test_empty_payload_with_by_source(self):
        empty = av._empty_payload(None, av.DEFAULT_BENCHMARK, by_source=True)
        self.assertEqual(list(empty), list(av.PAYLOAD_KEYS) + ["sources"])
        self.assertEqual(
            empty["sources"],
            {"buckets": [], "inferred": False, "note": av.SOURCE_NOTE},
        )
        payload = av.analyse([], lambda code: None, horizons=(1,), by_source=True)
        self.assertEqual(payload["sources"], empty["sources"])

    def test_source_note_and_text_lines_fit_display_width(self):
        self.assertLessEqual(_display_width(av.SOURCE_NOTE), av.LINE_WIDTH)
        _, _, series_for = _source_market()
        signals = [
            _source_record("2026-01-05", "A", "买入", 0.8, source="model"),
            _source_record(
                "2026-01-05", "B", "卖出", 0.4, source="rule_upgrade"
            ),
        ]
        payload = av.analyse(
            signals, series_for, horizons=(1, 5), by_source=True
        )
        lines = av.render_text(payload)
        for line in lines:
            self.assertLessEqual(_display_width(line), av.LINE_WIDTH, line)
        self.assertTrue(
            any(
                line.startswith("model  观测 1 条（组内 1 行）  1 日 +10.00%")
                for line in lines
            )
        )


class AnalysisValueSourceCliTest(unittest.TestCase):
    """``--by-source`` 的 CLI 契约：缺列回退、列口径、JSON 追加、旧输出逐字节兼容。"""

    def test_legacy_text_is_byte_identical_when_flag_off(self):
        days = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08"]
        frames = {
            "A": _series(days, [10.0, 11.0, 12.0, 13.0]),
            "B": _series(days, [20.0, 20.0, 19.0, 18.0]),
            "IDX000300": _series(days, [100.0, 101.0, 102.0, 103.0]),
        }
        signals = [
            _kind_record("2026-01-05", "A", "买入", 0.80, kind="deep"),
            _kind_record("2026-01-05", "B", "持有", 0.55, kind=None),
            _record("2026-01-06", "A", "买入", 0.70),
        ]
        code, out, err = _run(
            ["--horizons", "1,2"],
            signals_loader=lambda since=None: signals,
            series_for_factory=lambda: (lambda code: frames.get(code)),
        )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(out, _LEGACY_TEXT)
        self.assertEqual(len(out.splitlines()), 63)
        # 任务一新增的第三行：数据没有 candidate_score，整列 n/a 但行必须在。
        self.assertIn(
            "分数               0         0        n/a        n/a          -",
            out.splitlines(),
        )

    def test_flag_off_keeps_text_and_json_without_sources(self):
        _, _, series_for = _source_market()
        signals = [
            _source_record("2026-01-05", "A", "买入", 0.8, source="model")
        ]
        code, out, err = _run(
            ["--horizons", "1"],
            signals_loader=lambda since=None: signals,
            series_for_factory=lambda: series_for,
        )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertNotIn("按结论来源分组", out)
        code, out, err = _run(
            ["--json", "--horizons", "1"],
            signals_loader=lambda since=None: signals,
            series_for_factory=lambda: series_for,
        )
        self.assertEqual(code, 0)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(list(payload), list(av.PAYLOAD_KEYS))
        self.assertNotIn("sources", payload)

    def test_cli_by_source_text_block_is_appended(self):
        _, _, series_for = _source_market()
        signals = [
            _source_record("2026-01-05", "A", "买入", 0.8, source="model"),
            _source_record(
                "2026-01-05", "B", "卖出", 0.4, source="rule_upgrade"
            ),
            _source_record("2026-01-06", "A", "买入", 0.7, source=None),
        ]
        argv = ["--horizons", "1"]
        code, baseline, _ = _run(
            argv,
            signals_loader=lambda since=None: signals,
            series_for_factory=lambda: series_for,
        )
        self.assertEqual(code, 0)
        code, out, err = _run(
            argv + ["--by-source"],
            signals_loader=lambda since=None: signals,
            series_for_factory=lambda: series_for,
        )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        # 旧内容原样保留，新块只追加在末尾。
        self.assertTrue(out.startswith(baseline))
        extra = out[len(baseline):].splitlines()
        self.assertEqual(extra[0], "")
        self.assertEqual(extra[1], (
            "按结论来源分组（decision_source；缺列/NULL/空串时按 reasoning 推断）"
        ))
        self.assertEqual(extra[2], av.SOURCE_NOTE)
        self.assertEqual(
            extra[3], "来源行数：model=1  rule_upgrade=1  model(推断)=1（合计 3）"
        )
        self.assertEqual(
            extra[4:],
            [
                "model  观测 1 条（组内 1 行）  1 日 +10.00% 胜率 100.0%",
                "rule_upgrade  观测 1 条（组内 1 行）  1 日 -5.00% 胜率 0.0%",
                "model(推断)  观测 1 条（组内 1 行）  1 日 +9.09% 胜率 100.0%",
            ],
        )
        for line in out.splitlines():
            self.assertLessEqual(_display_width(line), av.LINE_WIDTH, line)

    def test_cli_by_source_shows_group_rows_when_horizon_unexpired(self):
        """信号落在行情最后一天：观测 0 条，但分组行数必须照实显示 1 行。

        真机第一次跑 --by-source 就撞上这个场景：来源行数写着 2，明细却印「0 条」，
        看着像分组数错了 —— 其实是「还没到期」。两件事必须并列显示。
        """
        _, _, series_for = _source_market()
        signals = [_source_record("2026-01-07", "A", "买入", 0.8, source="model")]
        code, out, err = _run(
            ["--horizons", "1", "--by-source"],
            signals_loader=lambda since=None: signals,
            series_for_factory=lambda: series_for,
        )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("来源行数：model=1（合计 1）", out)
        self.assertIn("model  观测 0 条（组内 1 行）  1 日", out)

    def test_cli_by_source_json_appends_sources_last(self):
        _, _, series_for = _source_market()
        signals = [
            _source_record("2026-01-05", "A", "买入", 0.8, source="model"),
            _source_record(
                "2026-01-05", "B", "卖出", 0.4, source="rule_upgrade"
            ),
            _source_record("2026-01-06", "A", "买入", 0.7, source=None),
        ]
        code, out, err = _run(
            ["--json", "--horizons", "1", "--by-kind", "--stability", "--by-source"],
            signals_loader=lambda since=None: signals,
            series_for_factory=lambda: series_for,
        )
        self.assertEqual(code, 0)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(
            list(payload),
            list(av.PAYLOAD_KEYS) + ["kinds", "stability", "sources"],
        )
        sources = payload["sources"]
        self.assertEqual(list(sources), list(av.SOURCES_KEYS))
        for bucket in sources["buckets"]:
            self.assertEqual(list(bucket), list(av.SOURCE_KEYS))
            self.assertEqual(
                list(bucket["horizons"][0]), list(av.SOURCE_SECTION_KEYS)
            )
            self.assertEqual(
                list(bucket["horizons"][0]["summary"]),
                list(av.SOURCE_SUMMARY_KEYS),
            )
        self.assertEqual(
            [bucket["source"] for bucket in sources["buckets"]],
            ["model", "rule_upgrade", "model(推断)"],
        )
        self.assertEqual(
            sum(bucket["n"] for bucket in sources["buckets"]), payload["rows"]
        )
        self.assertTrue(sources["inferred"])

    def test_source_counts_include_rows_without_bars(self):
        _, _, series_for = _source_market()
        signals = [
            _source_record("2026-01-07", "A", "买入", 0.8, source="model"),
            _source_record(
                "2026-01-07", "B", "卖出", 0.4, source="rule_upgrade"
            ),
        ]
        payload = av.analyse(
            signals, series_for, horizons=(5,), by_source=True
        )
        self.assertEqual(payload["rows"], 2)
        buckets = payload["sources"]["buckets"]
        self.assertEqual([bucket["n"] for bucket in buckets], [1, 1])
        self.assertEqual(
            [bucket["horizons"][0]["observations"] for bucket in buckets],
            [0, 0],
        )
        self.assertEqual(sum(bucket["n"] for bucket in buckets), payload["rows"])
        self.assertIsNone(buckets[0]["horizons"][0]["summary"]["mean"])

    def test_cli_without_decision_source_column_infers(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "legacy_source.db"
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE signals (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "stock_code TEXT, action TEXT, confidence REAL, mode TEXT, "
                "created_at TEXT, reasoning TEXT)"
            )
            conn.executemany(
                "INSERT INTO signals (stock_code, action, confidence, mode, "
                "created_at, reasoning) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (
                        "A",
                        "买入",
                        0.8,
                        "real",
                        "2026-01-05 09:00:00",
                        "［自动升级］ 规则命中",
                    ),
                    (
                        "B",
                        "卖出",
                        0.4,
                        "real",
                        "2026-01-05 09:00:00",
                        "［自动降级］ 评分不足",
                    ),
                    ("A", "买入", 0.7, "real", "2026-01-06 09:00:00", None),
                ],
            )
            conn.commit()
            conn.close()

            loaded = av.load_signals(db_path=path)
            self.assertEqual(len(loaded), 3)
            self.assertNotIn("decision_source", loaded[0])
            self.assertEqual(
                [av.normalise_source(row) for row in loaded],
                ["rule_upgrade(推断)", "model(推断)", "model(推断)"],
            )

            _, _, series_for = _source_market()
            code, out, err = _run(
                ["--horizons", "1", "--by-source"],
                signals_loader=lambda since=None: av.load_signals(db_path=path),
                series_for_factory=lambda: series_for,
            )
            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertIn("按结论来源分组", out)
            self.assertIn(
                "来源行数：rule_upgrade(推断)=1  model(推断)=2（合计 3）",
                out,
            )
            # 逐行口径下所有行都回退推断，不该出现 unknown 组；note 文案里
            # 的「认不出记 unknown」不算组。
            self.assertNotIn("unknown=", out)

    def test_cli_with_decision_source_column_groups_per_row(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "sources.db"
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE signals (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "stock_code TEXT, action TEXT, confidence REAL, mode TEXT, "
                "created_at TEXT, decision_source TEXT, reasoning TEXT)"
            )
            conn.executemany(
                "INSERT INTO signals (stock_code, action, confidence, mode, "
                "created_at, decision_source, reasoning) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        "A",
                        "买入",
                        0.8,
                        "real",
                        "2026-01-05 09:00:00",
                        "model",
                        None,
                    ),
                    (
                        "B",
                        "卖出",
                        0.4,
                        "real",
                        "2026-01-05 09:00:00",
                        "RULE_UPGRADE",
                        None,
                    ),
                    (
                        "A",
                        "买入",
                        0.7,
                        "real",
                        "2026-01-06 09:00:00",
                        None,
                        "［自动升级］ 逐行回退推断",
                    ),
                ],
            )
            conn.commit()
            conn.close()

            loaded = av.load_signals(db_path=path)
            self.assertEqual(len(loaded), 3)
            # 逐行口径：这一行 NULL 要推断，所以表级标志为 True。
            self.assertTrue(av.source_is_inferred(loaded))
            self.assertEqual(
                [av.normalise_source(row) for row in loaded],
                ["model", "rule_upgrade", "rule_upgrade(推断)"],
            )
            _, _, series_for = _source_market()
            code, out, err = _run(
                ["--json", "--horizons", "1", "--by-source"],
                signals_loader=lambda since=None: av.load_signals(db_path=path),
                series_for_factory=lambda: series_for,
            )
            self.assertEqual(code, 0)
            payload = json.loads(out, object_pairs_hook=OrderedDict)
            buckets = payload["sources"]["buckets"]
            self.assertEqual(
                [bucket["source"] for bucket in buckets],
                ["model", "rule_upgrade", "rule_upgrade(推断)"],
            )
            self.assertEqual([bucket["n"] for bucket in buckets], [1, 1, 1])
            self.assertTrue(payload["sources"]["inferred"])

    def test_all_null_column_falls_back_to_reasoning(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "null_source.db"
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE signals (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "stock_code TEXT, action TEXT, confidence REAL, mode TEXT, "
                "created_at TEXT, decision_source TEXT, reasoning TEXT)"
            )
            conn.executemany(
                "INSERT INTO signals (stock_code, action, confidence, mode, "
                "created_at, decision_source, reasoning) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        "A",
                        "买入",
                        0.8,
                        "real",
                        "2026-01-05 09:00:00",
                        None,
                        "［自动升级］ 规则命中",
                    ),
                    (
                        "B",
                        "卖出",
                        0.4,
                        "real",
                        "2026-01-05 09:00:00",
                        None,
                        "［自动升级］ 也是升级",
                    ),
                    ("A", "买入", 0.7, "real", "2026-01-06 09:00:00", None, "评分不足"),
                ],
            )
            conn.commit()
            conn.close()

            loaded = av.load_signals(db_path=path)
            # 逐行口径下整列 NULL 也是每行回退推断；这里三行都没写列值，结果与
            # 旧的整表回退一致（单行看字段在不在会误判成 unknown）。
            self.assertTrue(av.source_is_inferred(loaded))
            self.assertEqual(
                [name for name, _ in av.source_groups(loaded)],
                ["rule_upgrade(推断)", "model(推断)"],
            )
            _, _, series_for = _source_market()
            payload = av.analyse(
                loaded, series_for, horizons=(1,), by_source=True
            )
            self.assertTrue(payload["sources"]["inferred"])
            self.assertEqual(
                [bucket["source"] for bucket in payload["sources"]["buckets"]],
                ["rule_upgrade(推断)", "model(推断)"],
            )
            self.assertEqual(
                sum(
                    bucket["n"] for bucket in payload["sources"]["buckets"]
                ),
                payload["rows"],
            )

    def test_cli_empty_data_with_by_source(self):
        code, out, err = _run(
            ["--by-source"], signals_loader=lambda since=None: []
        )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("没有可分析的信号", out)
        self.assertIn("按结论来源分组", out)
        self.assertIn("来源行数：无（合计 0）", out)
        code, out, err = _run(
            ["--json", "--by-source"], signals_loader=lambda since=None: []
        )
        self.assertEqual(code, 0)
        self.assertIn("没有可分析的信号", err)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(list(payload), list(av.PAYLOAD_KEYS) + ["sources"])
        self.assertEqual(payload["sources"]["buckets"], [])
        self.assertFalse(payload["sources"]["inferred"])


# ---------------------------------------------------------------------------
# --action：按动作过滤（在 analyse() 之前一次性过滤）
# ---------------------------------------------------------------------------

class AnalysisValueActionFilterTest(unittest.TestCase):
    """``--action``：过滤点、文本/JSON 契约、``--by-source`` 口径。

    这一组守的是「来源差异不能混进动作差异」：``rule_upgrade`` 天然只出现在
    买入，而 ``model`` 组里大量是持有，不过滤时比较两组的均值其实是拿
    「持有 vs 买入」冒充「来源差异」。
    """

    def series_for(self):
        days = ["2026-01-05", "2026-01-06", "2026-01-07"]
        frames = {
            "A": _series(days, [10.0, 11.0, 12.0]),
            "B": _series(days, [20.0, 19.0, 18.0]),
            "IDX000300": _series(days, [100.0, 101.0, 102.0]),
        }
        return lambda code: frames.get(code)

    def signals(self):
        """买入 1 条 + 持有 2 条（动作分布正是真库里的样子）。"""
        return [
            _record("2026-01-05", "A", "买入", 0.8),
            _record("2026-01-05", "B", "持有", 0.55),
            _record("2026-01-06", "B", "持有", 0.5),
        ]

    def run_cli(self, argv, signals=None):
        return _run(
            argv,
            signals_loader=(
                lambda since=None: self.signals() if signals is None else signals
            ),
            series_for_factory=lambda: self.series_for(),
        )

    def test_filter_by_action_keeps_only_matching_rows(self):
        rows = self.signals()
        self.assertEqual(av.filter_by_action(rows, None), rows)
        self.assertEqual(len(av.filter_by_action(rows, "买入")), 1)
        self.assertEqual(
            [row["stock_code"] for row in av.filter_by_action(rows, "持有")],
            ["B", "B"],
        )
        self.assertEqual(av.filter_by_action(rows, "卖出"), [])
        # 行里的动作按 canonical_action 归一，英文别名也命中。
        self.assertEqual(
            len(av.filter_by_action([{"action": "BUY"}], "买入")), 1
        )
        # 归不出的动作在过滤阶段就丢掉（analyse 本来也会丢）。
        self.assertEqual(av.filter_by_action([{"action": "加仓"}], "买入"), [])
        self.assertEqual(av.filter_by_action([None, "x"], "买入"), [])

    def test_cli_action_keeps_only_that_action(self):
        code, out, err = self.run_cli(
            ["--json", "--horizons", "1", "--action", "买入"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(payload["rows"], 1)
        self.assertEqual(payload["days"], 1)
        self.assertEqual(payload["first_day"], "2026-01-05")
        self.assertEqual(payload["last_day"], "2026-01-05")
        section = payload["horizons"][0]
        self.assertEqual(section["observations"], 1)
        tiers = {row["action"]: row for row in section["tiers"]}
        self.assertEqual(tiers["买入"]["n"], 1)
        self.assertEqual(tiers["买入"]["mean"], 10.0)
        self.assertEqual(tiers["持有"]["n"], 0)
        self.assertEqual(tiers["卖出"]["n"], 0)
        self.assertEqual(sum(row["n"] for row in section["tiers"]), 1)

    def test_filter_runs_before_analyse_for_stability_and_kinds(self):
        code, out, err = self.run_cli(
            [
                "--json",
                "--horizons",
                "1",
                "--stability",
                "--by-kind",
                "--action",
                "持有",
            ]
        )
        self.assertEqual(code, 0)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(payload["rows"], 2)
        # 稳定性 / by-kind 都只看到过滤后的两行持有。
        self.assertEqual(payload["stability"]["overall"]["signals"], 2)
        self.assertEqual(
            [bucket["n"] for bucket in payload["kinds"]["buckets"]], [0, 0, 2]
        )

    def test_invalid_action_returns_two_without_loading(self):
        def loader(since=None):
            raise AssertionError("loader should not be called")

        for argv in (
            ["--action", "加仓"],
            ["--action", "buy"],
            ["--action", ""],
        ):
            with self.subTest(argv=argv):
                code, out, err = _run(argv, signals_loader=loader)
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertIn("--action", err)

    def test_default_output_has_no_action_marker(self):
        code, out, err = self.run_cli(["--horizons", "1"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertNotIn("动作：", out)
        self.assertNotIn("action=", out)

        code, out, err = self.run_cli(["--json", "--horizons", "1"])
        self.assertEqual(code, 0)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(list(payload), list(av.PAYLOAD_KEYS))
        self.assertNotIn("action", payload)

    def test_json_action_is_appended_last(self):
        code, out, err = self.run_cli(
            [
                "--json",
                "--horizons",
                "1",
                "--by-kind",
                "--stability",
                "--by-source",
                "--action",
                "买入",
            ]
        )
        self.assertEqual(code, 0)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(
            list(payload),
            list(av.PAYLOAD_KEYS) + ["kinds", "stability", "sources", "action"],
        )
        self.assertEqual(list(payload)[-1], "action")
        self.assertEqual(payload["action"], "买入")
        # 旧键序没有被改动：horizons 仍在 error 之前。
        self.assertLess(
            list(payload).index("horizons"), list(payload).index("error")
        )

    def test_text_action_line_follows_title(self):
        code, out, err = self.run_cli(["--horizons", "1", "--action", "持有"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("analysis_value"))
        self.assertEqual(lines[1], "动作：仅持有")
        self.assertIn("基准 IDX000300", lines[2])
        for line in lines:
            self.assertLessEqual(_display_width(line), av.LINE_WIDTH, line)

    def test_by_source_counts_match_action_rows(self):
        signals = [
            _source_record("2026-01-05", "A", "买入", 0.8, source="model"),
            _source_record(
                "2026-01-06", "A", "买入", 0.7, source="rule_upgrade"
            ),
            _source_record("2026-01-05", "B", "持有", 0.5, source="model"),
        ]
        code, out, err = self.run_cli(
            ["--json", "--horizons", "1", "--by-source", "--action", "买入"],
            signals=signals,
        )
        self.assertEqual(code, 0)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(payload["rows"], 2)
        buckets = payload["sources"]["buckets"]
        self.assertEqual(
            [bucket["source"] for bucket in buckets], ["model", "rule_upgrade"]
        )
        self.assertEqual([bucket["n"] for bucket in buckets], [1, 1])
        # 来源行数之和 == 买入信号数（这正是这轮要解决的口径问题）。
        self.assertEqual(
            sum(bucket["n"] for bucket in buckets), payload["rows"]
        )
        # 同一批信号不过滤时是 3 行，持有会被混进 model 组。
        unfiltered = av.analyse(
            signals, self.series_for(), horizons=(1,), by_source=True
        )
        self.assertEqual(unfiltered["rows"], 3)
        self.assertEqual(
            [bucket["n"] for bucket in unfiltered["sources"]["buckets"]],
            [2, 1],
        )

    def test_filter_to_zero_rows_uses_existing_empty_path(self):
        code, out, err = self.run_cli(["--horizons", "1", "--action", "卖出"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("动作：仅卖出", out)
        self.assertIn("没有可分析的信号", out)

        code, out, err = self.run_cli(
            ["--json", "--horizons", "1", "--by-source", "--action", "卖出"]
        )
        self.assertEqual(code, 0)
        self.assertIn("没有可分析的信号", err)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(
            list(payload), list(av.PAYLOAD_KEYS) + ["sources", "action"]
        )
        self.assertEqual(payload["rows"], 0)
        self.assertEqual(payload["horizons"], [])
        self.assertEqual(payload["action"], "卖出")

    def test_empty_payload_action_is_optional_and_last(self):
        self.assertEqual(
            list(av._empty_payload(None, av.DEFAULT_BENCHMARK)),
            list(av.PAYLOAD_KEYS),
        )
        self.assertEqual(
            list(av._empty_payload(None, av.DEFAULT_BENCHMARK, action="买入")),
            list(av.PAYLOAD_KEYS) + ["action"],
        )
        self.assertEqual(
            list(
                av._empty_payload(
                    None,
                    av.DEFAULT_BENCHMARK,
                    by_kind=True,
                    stability=True,
                    by_source=True,
                    action="买入",
                )
            ),
            list(av.PAYLOAD_KEYS) + ["kinds", "stability", "sources", "action"],
        )


# ---------------------------------------------------------------------------
# --by-source：分数分布（candidate_score）与小样本提示
# ---------------------------------------------------------------------------

class AnalysisValueScoreUnitTest(unittest.TestCase):
    """分数归一 / 统计 / 小样本判定的纯函数。"""

    def test_normalise_score_accepts_only_finite_numbers(self):
        for value in (0.6394, 0, 1, -0.25, 3):
            with self.subTest(value=value):
                self.assertEqual(av.normalise_score(value), float(value))
        for value in (
            None,
            True,
            False,
            "0.6394",
            "",
            float("nan"),
            float("inf"),
            float("-inf"),
            object(),
            [0.5],
        ):
            with self.subTest(value=value):
                self.assertIsNone(av.normalise_score(value))

    def test_score_summary_mean_median_and_missing(self):
        summary = av.score_summary(
            [
                {"score": 0.6394},
                {"score": 0.6398},
                {"score": None},
                {},
                {"score": True},
                {"score": "0.7"},
                {"score": float("nan")},
                {"candidate_score": 0.2},
            ]
        )
        self.assertEqual(list(summary), list(av.SOURCE_SCORE_KEYS))
        self.assertEqual(summary["n"], 3)
        self.assertEqual(summary["missing"], 5)
        self.assertEqual(summary["mean"], 0.4931)
        self.assertEqual(summary["median"], 0.6394)

    def test_score_summary_returns_none_without_any_valid_value(self):
        self.assertIsNone(av.score_summary([]))
        self.assertIsNone(av.score_summary([{"score": None}, {"score": False}]))
        self.assertIsNone(av.score_summary([{}, {"score": float("inf")}]))
        self.assertIsNone(av.score_summary([{"candidate_score": "0.6"}]))

    def test_is_small_sample_uses_min_observations(self):
        self.assertTrue(av.is_small_sample({"horizons": []}))
        self.assertTrue(
            av.is_small_sample({"horizons": [{"observations": 19}]})
        )
        self.assertFalse(
            av.is_small_sample({"horizons": [{"observations": 20}]})
        )
        self.assertTrue(
            av.is_small_sample(
                {"horizons": [{"observations": 20}, {"observations": 3}]}
            )
        )
        self.assertFalse(
            av.is_small_sample(
                {"horizons": [{"observations": 27}, {"observations": 20}]}
            )
        )


class AnalysisValueScoreReportTest(unittest.TestCase):
    """``source_report`` / ``analyse`` 的 score 与 small_sample 键。"""

    def test_source_report_appends_score_keys_only_when_scored(self):
        records = [
            {"source": "model", "score": 0.6394},
            {"source": "model", "score": 0.6398},
            {"source": "rule_floor", "score": None},
        ]
        report = av.source_report(records, {1: []}, (1,), False)
        self.assertEqual(list(report), list(av.SOURCES_FULL_KEYS))
        self.assertEqual(report["small_sample_min"], 20)
        model, floor = report["buckets"]
        self.assertEqual(list(model), list(av.SOURCE_FULL_KEYS))
        self.assertEqual(list(model["score"]), list(av.SOURCE_SCORE_KEYS))
        self.assertEqual(
            model["score"],
            {"mean": 0.6396, "median": 0.6396, "n": 2, "missing": 0},
        )
        self.assertTrue(model["small_sample"])
        self.assertIsNone(floor["score"])
        self.assertTrue(floor["small_sample"])

    def test_source_report_without_scores_keeps_legacy_keys(self):
        records = [
            {"source": "model"},
            {"source": "model", "candidate_score": None},
        ]
        items = [
            {"source": "model", "action": "买入", "ret": 0.1, "excess": None}
        ]
        report = av.source_report(records, {1: items}, (1,), False)
        self.assertEqual(list(report), list(av.SOURCES_KEYS))
        self.assertEqual(list(report["buckets"][0]), list(av.SOURCE_KEYS))
        self.assertNotIn("small_sample", report["buckets"][0])

    def test_analyse_by_source_score_text_matches_json(self):
        _, _, series_for = _source_market()
        signals = [
            _source_record(
                "2026-01-05", "A", "买入", 0.8, source="model", score=0.60
            ),
            _source_record(
                "2026-01-05", "B", "卖出", 0.4, source="model", score=0.70
            ),
            _source_record(
                "2026-01-05",
                "B",
                "卖出",
                0.4,
                source="rule_upgrade",
                score=None,
            ),
        ]
        payload = av.analyse(signals, series_for, horizons=(1,), by_source=True)
        sources = payload["sources"]
        self.assertEqual(list(sources), list(av.SOURCES_FULL_KEYS))
        model = sources["buckets"][0]
        self.assertEqual(list(model), list(av.SOURCE_FULL_KEYS))
        self.assertEqual(
            model["score"],
            {"mean": 0.65, "median": 0.65, "n": 2, "missing": 0},
        )
        self.assertTrue(model["small_sample"])
        floor = sources["buckets"][1]
        self.assertIsNone(floor["score"])
        self.assertTrue(floor["small_sample"])

        lines = av.render_text(payload)
        self.assertIn(
            "model  观测 2 条（组内 2 行）  1 日 +2.50% 胜率 50.0%", lines
        )
        self.assertIn(
            "分数 均值 0.6500 中位 0.6500（n=2，缺 0）"
            + av.SOURCE_SMALL_MARK,
            lines,
        )
        self.assertIn("分数 无可用值", lines)
        self.assertIn("rule_upgrade  " + av.SOURCE_SMALL_TEXT, lines)
        for line in lines:
            self.assertLessEqual(_display_width(line), av.LINE_WIDTH, line)

    def test_analyse_all_null_scores_keeps_legacy_shape(self):
        _, _, series_for = _source_market()
        signals = [
            _source_record(
                "2026-01-05", "A", "买入", 0.8, source="model", score=None
            ),
            _source_record(
                "2026-01-06", "A", "买入", 0.7, source="model", score=None
            ),
        ]
        payload = av.analyse(signals, series_for, horizons=(1,), by_source=True)
        self.assertEqual(list(payload["sources"]), list(av.SOURCES_KEYS))
        self.assertEqual(
            list(payload["sources"]["buckets"][0]), list(av.SOURCE_KEYS)
        )
        text = "\n".join(av.render_text(payload))
        # 来源块的分数行仍不出现；IC 表的「分数」行是任务一的固定行，另算。
        self.assertNotIn("分数 均值", text)
        self.assertNotIn("分数 无可用值", text)
        self.assertNotIn("样本不足", text)

    def test_small_sample_marker_disappears_at_20_observations(self):
        payload = {
            "sources": {
                "buckets": [
                    {
                        "source": "model",
                        "n": 27,
                        "horizons": [
                            {
                                "horizon": 1,
                                "observations": 20,
                                "summary": {
                                    "n": 20,
                                    "mean": 1.0,
                                    "median": 1.0,
                                    "win_rate": 50.0,
                                },
                            }
                        ],
                        "score": {
                            "mean": 0.6394,
                            "median": 0.6398,
                            "n": 27,
                            "missing": 0,
                        },
                        "small_sample": False,
                    }
                ],
                "inferred": False,
                "note": av.SOURCE_NOTE,
                "small_sample_min": 20,
            }
        }
        lines = av._source_block(payload)
        self.assertEqual(
            lines[-1], "分数 均值 0.6394 中位 0.6398（n=27，缺 0）"
        )
        self.assertNotIn(av.SOURCE_SMALL_MARK, lines[-1])
        for line in lines:
            self.assertLessEqual(_display_width(line), av.LINE_WIDTH, line)


class AnalysisValueScoreCliTest(unittest.TestCase):
    """CLI / SQLite：缺列兼容、candidate_score 读取、键序。"""

    def test_load_signals_reads_candidate_score_column(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "scored.db"
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE signals (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "stock_code TEXT, action TEXT, confidence REAL, mode TEXT, "
                "created_at TEXT, decision_source TEXT, candidate_score REAL)"
            )
            conn.executemany(
                "INSERT INTO signals (stock_code, action, confidence, mode, "
                "created_at, decision_source, candidate_score) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        "A",
                        "买入",
                        0.8,
                        "real",
                        "2026-01-05 09:00:00",
                        "model",
                        0.6,
                    ),
                    (
                        "B",
                        "卖出",
                        0.4,
                        "real",
                        "2026-01-05 09:00:00",
                        "rule_upgrade",
                        0.7,
                    ),
                    (
                        "A",
                        "买入",
                        0.7,
                        "real",
                        "2026-01-06 09:00:00",
                        None,
                        None,
                    ),
                ],
            )
            conn.commit()
            conn.close()

            loaded = av.load_signals(db_path=path)
            self.assertEqual(
                [row["candidate_score"] for row in loaded], [0.6, 0.7, None]
            )

            _, _, series_for = _source_market()
            code, out, err = _run(
                ["--horizons", "1", "--by-source"],
                signals_loader=lambda since=None: av.load_signals(db_path=path),
                series_for_factory=lambda: series_for,
            )
            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertIn(
                "model  观测 1 条（组内 1 行）  1 日 +10.00% 胜率 100.0%",
                out,
            )
            self.assertIn(
                "分数 均值 0.6000 中位 0.6000（n=1，缺 0）"
                + av.SOURCE_SMALL_MARK,
                out,
            )
            self.assertIn("分数 无可用值", out)
            self.assertIn("model(推断)  " + av.SOURCE_SMALL_TEXT, out)

    def test_cli_without_candidate_score_column_keeps_old_output(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "legacy_score.db"
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE signals (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "stock_code TEXT, action TEXT, confidence REAL, mode TEXT, "
                "created_at TEXT, decision_source TEXT)"
            )
            conn.executemany(
                "INSERT INTO signals (stock_code, action, confidence, mode, "
                "created_at, decision_source) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    ("A", "买入", 0.8, "real", "2026-01-05 09:00:00", "model"),
                    (
                        "B",
                        "卖出",
                        0.4,
                        "real",
                        "2026-01-05 09:00:00",
                        "rule_upgrade",
                    ),
                ],
            )
            conn.commit()
            conn.close()

            loaded = av.load_signals(db_path=path)
            self.assertNotIn("candidate_score", loaded[0])

            _, _, series_for = _source_market()
            code, out, err = _run(
                ["--horizons", "1", "--by-source"],
                signals_loader=lambda since=None: av.load_signals(db_path=path),
                series_for_factory=lambda: series_for,
            )
            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            # 来源块不出现分数行；IC 表的「分数」行照旧有（n/a）。
            self.assertNotIn("分数 均值", out)
            self.assertNotIn("分数 无可用值", out)
            self.assertIn(
                "分数               0         0        n/a        n/a          -",
                out.splitlines(),
            )
            self.assertNotIn("样本不足", out)

            code, out, err = _run(
                ["--json", "--horizons", "1", "--by-source"],
                signals_loader=lambda since=None: av.load_signals(db_path=path),
                series_for_factory=lambda: series_for,
            )
            self.assertEqual(code, 0)
            payload = json.loads(out, object_pairs_hook=OrderedDict)
            self.assertEqual(list(payload["sources"]), list(av.SOURCES_KEYS))
            for bucket in payload["sources"]["buckets"]:
                self.assertEqual(list(bucket), list(av.SOURCE_KEYS))

    def test_cli_json_score_keys_are_appended_in_order(self):
        _, _, series_for = _source_market()
        signals = [
            _source_record(
                "2026-01-05", "A", "买入", 0.8, source="model", score=0.6394
            )
        ]
        code, out, err = _run(
            ["--json", "--horizons", "1", "--by-source"],
            signals_loader=lambda since=None: signals,
            series_for_factory=lambda: series_for,
        )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        sources = payload["sources"]
        self.assertEqual(list(sources), list(av.SOURCES_FULL_KEYS))
        self.assertEqual(list(sources)[-1], "small_sample_min")
        bucket = sources["buckets"][0]
        self.assertEqual(list(bucket), list(av.SOURCE_FULL_KEYS))
        self.assertEqual(list(bucket["score"]), list(av.SOURCE_SCORE_KEYS))
        self.assertEqual(bucket["score"]["mean"], 0.6394)
        self.assertEqual(
            list(bucket), ["source", "n", "horizons", "score", "small_sample"]
        )


# --- --by-raw-action -------------------------------------------------------

_RAW_UPGRADE = (
    "［自动升级］量化因子综合评分 0.700 已达买入线 0.65，无重大利空，"
    "原结论「持有」升为「买入」。"
)
_RAW_DOWNGRADE_UNHELD = "［自动降级］当前未持有该标的，「卖出」没有执行含义，已降为「持有」。"
_RAW_DOWNGRADE_BUY = (
    "［自动降级］量化因子综合评分 0.100 未达买入线 0.65，原结论「买入」降为「持有」。"
)


def _raw_record(
    day,
    code,
    action,
    confidence=0.5,
    raw=_NO_COLUMN,
    reasoning=None,
    score=_NO_COLUMN,
):
    """带 / 不带 ``raw_action`` 列的信号行。

    ``raw=_NO_COLUMN``（默认）表示老库：行里根本没有这一列；``raw=None`` 表示
    列在、值是 NULL；``raw=""`` 表示列在、空串。``score`` 同 ``_source_record``。
    """
    record = _record(day, code, action, confidence)
    if raw is not _NO_COLUMN:
        record["raw_action"] = raw
    if reasoning is not None:
        record["reasoning"] = reasoning
    if score is not _NO_COLUMN:
        record["candidate_score"] = score
    return record


class AnalysisValueRawActionInferenceTest(unittest.TestCase):
    """``raw_action`` 缺列 / NULL 时的推理规则（纯函数）。"""

    def test_upgrade_mark_means_original_hold(self):
        row = {"action": "买入", "reasoning": _RAW_UPGRADE}
        self.assertEqual(av.infer_raw_action(row), "持有")
        self.assertTrue(av.raw_action_is_inferred(row))
        self.assertEqual(av.normalise_raw_action(row), "持有(推断)")

    def test_downgrade_unheld_means_original_sell(self):
        row = {"action": "持有", "reasoning": _RAW_DOWNGRADE_UNHELD}
        self.assertEqual(av.infer_raw_action(row), "卖出")
        self.assertEqual(av.normalise_raw_action(row), "卖出(推断)")

    def test_downgrade_buy_means_original_buy(self):
        row = {"action": "持有", "reasoning": _RAW_DOWNGRADE_BUY}
        self.assertEqual(av.infer_raw_action(row), "买入")
        self.assertEqual(av.normalise_raw_action(row), "买入(推断)")

    def test_without_marker_raw_equals_final_action(self):
        for action in av.ACTION_ORDER:
            with self.subTest(action=action):
                row = {"action": action, "reasoning": "趋势走弱，按计划调仓。"}
                self.assertEqual(av.infer_raw_action(row), action)
                self.assertEqual(
                    av.normalise_raw_action(row), action + av.RAW_ACTION_INFERRED_SUFFIX
                )
        # reasoning 整列缺失也一样：没有标记就当没被改写。
        self.assertEqual(av.infer_raw_action({"action": "卖出"}), "卖出")

    def test_marker_without_known_caption_is_unknown(self):
        row = {"action": "持有", "reasoning": "［自动升级］评分触发，但文案不认识。"}
        self.assertEqual(av.infer_raw_action(row), "unknown")
        self.assertEqual(av.normalise_raw_action(row), "unknown(推断)")

    def test_half_width_brackets_are_not_markers(self):
        row = {"action": "买入", "reasoning": "[自动升级] 原结论「持有」升为「买入」"}
        self.assertEqual(av.infer_raw_action(row), "买入")
        self.assertEqual(av.normalise_raw_action(row), "买入(推断)")

    def test_column_value_wins_over_reasoning(self):
        row = {
            "raw_action": "持有",
            "action": "买入",
            "reasoning": _RAW_UPGRADE,
        }
        self.assertFalse(av.raw_action_is_inferred(row))
        self.assertEqual(av.normalise_raw_action(row), "持有")

    def test_null_blank_or_missing_raw_action_falls_back_to_inference(self):
        for raw in (_NO_COLUMN, None, "", "   "):
            with self.subTest(raw=raw):
                row = {"action": "持有", "reasoning": _RAW_DOWNGRADE_UNHELD}
                if raw is not _NO_COLUMN:
                    row["raw_action"] = raw
                self.assertTrue(av.raw_action_is_inferred(row))
                self.assertEqual(av.normalise_raw_action(row), "卖出(推断)")

    def test_unrecognised_column_value_is_unknown_not_inferred(self):
        row = {"raw_action": "加仓", "action": "持有"}
        self.assertFalse(av.raw_action_is_inferred(row))
        self.assertIsNone(av.raw_action_value(row))
        self.assertEqual(av.normalise_raw_action(row), "unknown")

    def test_force_infer_flag_overrides_detection(self):
        self.assertEqual(
            av.normalise_raw_action(
                {"raw_action": "买入", "action": "卖出"}, infer=True
            ),
            "卖出(推断)",
        )
        # infer=False 只看列；列里没有就 unknown（不再拿 reasoning 猜）。
        self.assertEqual(
            av.normalise_raw_action({"action": "买入", "reasoning": _RAW_UPGRADE},
                                    infer=False),
            "unknown",
        )

    def test_non_mapping_rows_are_unknown(self):
        for row in (None, "买入", 1):
            with self.subTest(row=row):
                self.assertEqual(av.infer_raw_action(row), "unknown")
                self.assertEqual(av.normalise_raw_action(row), "unknown")
                self.assertTrue(av.raw_action_is_inferred(row))


class AnalysisValueRawActionGroupTest(unittest.TestCase):
    """``--by-raw-action`` 的分组键序、行数守恒与报告结构。"""

    def test_group_order_is_fixed(self):
        rows = [
            _raw_record("2026-01-05", "A", "持有", raw=None,
                        reasoning="［自动升级］不完整文案"),
            _raw_record("2026-01-05", "B", "卖出", raw="卖出"),
            _raw_record("2026-01-05", "A", "买入", raw=None,
                        reasoning=_RAW_UPGRADE),
            _raw_record("2026-01-05", "B", "持有", raw="持有"),
            _raw_record("2026-01-05", "A", "买入", raw="买入"),
            _raw_record("2026-01-05", "B", "持有", raw=None),
            _raw_record("2026-01-05", "A", "持有", raw=None,
                        reasoning=_RAW_DOWNGRADE_UNHELD),
        ]
        groups = av.raw_action_groups(rows)
        self.assertEqual(
            [name for name, _ in groups],
            [
                "买入",
                "持有",
                "持有(推断)",
                "卖出",
                "卖出(推断)",
                "unknown(推断)",
            ],
        )
        self.assertEqual(sum(len(items) for _, items in groups), len(rows))
        self.assertEqual(
            [name for name, _ in groups],
            [name for name in av.RAW_ACTION_ORDER
             if name in {n for n, _ in groups}],
        )

    def test_group_sizes_sum_to_input_even_with_bad_rows(self):
        rows = [
            _raw_record("2026-01-05", "A", "买入", raw="买入"),
            _raw_record("2026-01-05", "B", "持有", raw="加仓"),
            None,
        ]
        groups = av.raw_action_groups(rows)
        self.assertEqual(sum(len(items) for _, items in groups), len(rows))
        self.assertEqual([name for name, _ in groups],
                         ["买入", "unknown"])

    def test_report_counts_match_rows_and_horizon_observations(self):
        records = [
            {"raw_action": "买入", "score": 0.71},
            {"raw_action": "买入", "score": None},
            {"raw_action": "卖出(推断)", "score": 0.33},
            {"raw_action": "unknown", "score": None},
        ]
        items = {
            1: [
                {"raw_action": "买入", "ret": 2.0},
                {"raw_action": "买入", "ret": -1.0},
                {"raw_action": "卖出(推断)", "ret": 1.0},
            ]
        }
        report = av.raw_action_report(records, items, (1,))
        self.assertEqual(
            [bucket["raw_action"] for bucket in report["buckets"]],
            ["买入", "卖出(推断)", "unknown"],
        )
        self.assertEqual(sum(bucket["n"] for bucket in report["buckets"]), 4)
        self.assertEqual(report["buckets"][0]["horizons"][0]["observations"], 2)
        self.assertEqual(report["buckets"][0]["horizons"][0]["summary"]["mean"], 0.5)
        self.assertTrue(report["inferred"])
        self.assertEqual(list(report), list(av.RAW_ACTIONS_FULL_KEYS))
        self.assertEqual(list(report["buckets"][0]), list(av.RAW_ACTION_FULL_KEYS))
        self.assertEqual(
            list(report["buckets"][0]["horizons"][0]),
            list(av.RAW_ACTION_SECTION_KEYS),
        )
        self.assertEqual(
            list(report["buckets"][0]["horizons"][0]["summary"]),
            list(av.RAW_ACTION_SUMMARY_KEYS),
        )
        self.assertTrue(report["buckets"][0]["small_sample"])

    def test_report_without_score_column_omits_score_keys(self):
        records = [{"raw_action": "买入"}, {"raw_action": "卖出"}]
        items = {1: [{"raw_action": "买入", "ret": 1.0}]}
        report = av.raw_action_report(records, items, (1,))
        self.assertEqual(list(report), list(av.RAW_ACTIONS_KEYS))
        for bucket in report["buckets"]:
            self.assertEqual(list(bucket), list(av.RAW_ACTION_KEYS))
        self.assertFalse(report["inferred"])
        self.assertEqual(
            [bucket["raw_action"] for bucket in report["buckets"]],
            ["买入", "卖出"],
        )


def _raw_db(path, rows, *, raw_column=True, score_column=True):
    """临时 SQLite：``raw_column=False`` / ``score_column=False`` 模拟缺列老库。"""
    names = [
        "stock_code",
        "action",
        "confidence",
        "mode",
        "created_at",
        "reasoning",
    ]
    if score_column:
        names.append("candidate_score")
    if raw_column:
        names.append("raw_action")
    columns = ", ".join(
        [
            "id INTEGER PRIMARY KEY AUTOINCREMENT",
            "stock_code TEXT",
            "action TEXT",
            "confidence REAL",
            "mode TEXT",
            "created_at TEXT",
            "reasoning TEXT",
        ]
        + (["candidate_score REAL"] if score_column else [])
        + (["raw_action TEXT"] if raw_column else [])
    )
    conn = sqlite3.connect(path)
    try:
        conn.execute(f"CREATE TABLE signals ({columns})")
        placeholders = ", ".join("?" for _ in names)
        conn.executemany(
            f"INSERT INTO signals ({', '.join(names)}) VALUES ({placeholders})",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def _raw_db_rows():
    """7 行覆盖：列口径 / 三类推断 / 不认识的列值 / unknown(推断)。"""
    return [
        ("A", "买入", 0.8, "real", "2026-01-05 09:00:00", "", 0.71, "买入"),
        ("B", "买入", 0.7, "real", "2026-01-05 09:01:00", _RAW_UPGRADE, None, None),
        ("A", "持有", 0.5, "real", "2026-01-05 09:02:00", _RAW_DOWNGRADE_UNHELD, None, None),
        ("B", "持有", 0.4, "real", "2026-01-05 09:03:00", _RAW_DOWNGRADE_BUY, None, None),
        ("A", "卖出", 0.6, "real", "2026-01-05 09:04:00", "", 0.33, "卖出"),
        ("B", "持有", 0.5, "real", "2026-01-05 09:05:00", "", None, "加仓"),
        ("A", "持有", 0.5, "real", "2026-01-05 09:06:00", "［自动升级］不完整文案", None, None),
    ]


class AnalysisValueRawActionCliTest(unittest.TestCase):
    """CLI：文本块、JSON 键序、与 --action / --by-source 叠加、缺列降级。"""

    def test_cli_text_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "signals.db")
            _raw_db(path, _raw_db_rows(), raw_column=True)
            _, _, series_for = _source_market()
            code, out, err = _run(
                ["--horizons", "1", "--by-raw-action"],
                signals_loader=lambda since=None: av.load_signals(db_path=path),
                series_for_factory=lambda: series_for,
            )
            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertIn("按模型原始判断分组", out)
            self.assertIn("模型原判行数：", out)
            self.assertIn("分数 均值 0.7100", out)
            self.assertIn("样本不足", out)
            block = out[out.index("按模型原始判断分组"):]
            names = [
                "买入",
                "买入(推断)",
                "持有(推断)",
                "卖出",
                "卖出(推断)",
                "unknown",
                "unknown(推断)",
            ]
            positions = []
            for name in names:
                marker = name + "  "
                self.assertIn(marker, block)
                positions.append(block.index(marker))
            self.assertEqual(positions, sorted(positions))
            for line in out.splitlines():
                self.assertLessEqual(_display_width(line), 100, line)

    def test_cli_json_appends_raw_actions_after_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "signals.db")
            _raw_db(path, _raw_db_rows(), raw_column=True)
            _, _, series_for = _source_market()
            code, out, err = _run(
                ["--json", "--horizons", "1", "--by-source", "--by-raw-action"],
                signals_loader=lambda since=None: av.load_signals(db_path=path),
                series_for_factory=lambda: series_for,
            )
            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            payload = json.loads(out, object_pairs_hook=OrderedDict)
            self.assertEqual(
                list(payload),
                list(av.PAYLOAD_KEYS) + ["sources", "raw_actions"],
            )
            raw = payload["raw_actions"]
            self.assertEqual(list(raw), list(av.RAW_ACTIONS_FULL_KEYS))
            self.assertTrue(raw["inferred"])
            self.assertEqual(
                [bucket["raw_action"] for bucket in raw["buckets"]],
                [
                    "买入",
                    "买入(推断)",
                    "持有(推断)",
                    "卖出",
                    "卖出(推断)",
                    "unknown",
                    "unknown(推断)",
                ],
            )
            for bucket in raw["buckets"]:
                self.assertEqual(list(bucket), list(av.RAW_ACTION_FULL_KEYS))
                self.assertEqual(
                    list(bucket["horizons"][0]),
                    list(av.RAW_ACTION_SECTION_KEYS),
                )
            self.assertEqual(
                sum(bucket["n"] for bucket in raw["buckets"]), payload["rows"]
            )

    def test_cli_action_filter_composes_and_action_stays_last(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "signals.db")
            _raw_db(path, _raw_db_rows(), raw_column=True)
            _, _, series_for = _source_market()
            code, out, err = _run(
                ["--json", "--horizons", "1", "--by-raw-action",
                 "--action", "买入"],
                signals_loader=lambda since=None: av.load_signals(db_path=path),
                series_for_factory=lambda: series_for,
            )
            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            payload = json.loads(out, object_pairs_hook=OrderedDict)
            self.assertEqual(
                list(payload),
                list(av.PAYLOAD_KEYS) + ["raw_actions", "action"],
            )
            self.assertEqual(payload["action"], "买入")
            self.assertEqual(payload["rows"], 2)
            names = [
                bucket["raw_action"] for bucket in payload["raw_actions"]["buckets"]
            ]
            self.assertEqual(names, ["买入", "持有(推断)"])
            self.assertEqual(
                sum(bucket["n"] for bucket in payload["raw_actions"]["buckets"]),
                payload["rows"],
            )

    def test_cli_missing_raw_action_column_degrades_to_inference(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "signals.db")
            rows = []
            for row in _raw_db_rows():
                # 老库：没有 raw_action 列，其余列照旧（去掉最后一项）。
                rows.append(row[:-1])
            _raw_db(path, rows, raw_column=False)

            loaded = av.load_signals(db_path=path)
            self.assertTrue(loaded)
            for row in loaded:
                self.assertNotIn("raw_action", row)

            _, _, series_for = _source_market()
            code, out, err = _run(
                ["--horizons", "1", "--by-raw-action"],
                signals_loader=lambda since=None: av.load_signals(db_path=path),
                series_for_factory=lambda: series_for,
            )
            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertIn("持有(推断)", out)
            self.assertIn("卖出(推断)", out)
            self.assertIn("买入(推断)", out)
            self.assertIn("unknown(推断)", out)
            for line in out.splitlines():
                self.assertLessEqual(_display_width(line), 100, line)

            code, out, err = _run(
                ["--json", "--horizons", "1", "--by-raw-action"],
                signals_loader=lambda since=None: av.load_signals(db_path=path),
                series_for_factory=lambda: series_for,
            )
            self.assertEqual(code, 0)
            payload = json.loads(out, object_pairs_hook=OrderedDict)
            raw = payload["raw_actions"]
            self.assertTrue(raw["inferred"])
            self.assertEqual(
                sum(bucket["n"] for bucket in raw["buckets"]), payload["rows"]
            )
            for bucket in raw["buckets"]:
                self.assertTrue(
                    bucket["raw_action"].endswith(av.RAW_ACTION_INFERRED_SUFFIX)
                )

    def test_cli_without_score_column_omits_score_keys_and_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "signals.db")
            # 两个新列都没有：raw_action 走推断，candidate_score 整列缺。
            rows = [row[:6] for row in _raw_db_rows()]
            _raw_db(path, rows, raw_column=False, score_column=False)
            _, _, series_for = _source_market()
            code, out, err = _run(
                ["--json", "--horizons", "1", "--by-raw-action"],
                signals_loader=lambda since=None: av.load_signals(db_path=path),
                series_for_factory=lambda: series_for,
            )
            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            payload = json.loads(out, object_pairs_hook=OrderedDict)
            raw = payload["raw_actions"]
            self.assertEqual(list(raw), list(av.RAW_ACTIONS_KEYS))
            for bucket in raw["buckets"]:
                self.assertEqual(list(bucket), list(av.RAW_ACTION_KEYS))

            code, out, err = _run(
                ["--horizons", "1", "--by-raw-action"],
                signals_loader=lambda since=None: av.load_signals(db_path=path),
                series_for_factory=lambda: series_for,
            )
            self.assertEqual(code, 0)
            block = out[out.index("按模型原始判断分组"):]
            self.assertNotIn("分数", block)
            self.assertNotIn("样本不足", block)
            self.assertIn("（合计 7）", block)

    def test_cli_empty_payload_keeps_raw_actions_block(self):
        _, _, series_for = _source_market()
        code, out, err = _run(
            ["--json", "--by-raw-action"],
            signals_loader=lambda since=None: [],
            series_for_factory=lambda: series_for,
        )
        self.assertEqual(code, 0)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(
            list(payload), list(av.PAYLOAD_KEYS) + ["raw_actions"]
        )
        self.assertEqual(payload["raw_actions"]["buckets"], [])
        self.assertFalse(payload["raw_actions"]["inferred"])

        code, out, err = _run(
            ["--by-raw-action"],
            signals_loader=lambda since=None: [],
            series_for_factory=lambda: series_for,
        )
        self.assertEqual(code, 0)
        self.assertIn("按模型原始判断分组", out)
        self.assertIn("模型原判行数：无（合计 0）", out)


_BASELINE_REV = "6990de4"

# 本轮把 --by-source 从整表口径改成逐行口径，标题和 note 文案随之重写。旧模块
# 对照测试要抹掉这两处**有意**的文案差异，其余输出（分组 / 键序 / 行数 / 收益）
# 仍逐字节对比 —— 不能因为改文案就把整块对照删掉或放宽。
_SOURCE_TITLE_LEGACY = (
    "按结论来源分组（decision_source；缺列/整列 NULL 时按 reasoning 推断）"
)
_SOURCE_NOTE_LEGACY = (
    "缺列或整列 NULL 时按 reasoning 推断；只认［自动升级］，其余一律 "
    "model(推断)，不猜 rule_floor。"
)
_SOURCE_TITLE_CURRENT = (
    "按结论来源分组（decision_source；缺列/NULL/空串时按 reasoning 推断）"
)


def _align_source_wording(capture):
    """对照测试用：把 ``--by-source`` 有意改写的标题 / note 还原成旧文案。"""
    code, out, err = capture
    out = out.replace(av.SOURCE_NOTE, _SOURCE_NOTE_LEGACY)
    out = out.replace(_SOURCE_TITLE_CURRENT, _SOURCE_TITLE_LEGACY)
    return code, out, err

# 对照测试载入的旧模块临时目录：留在进程里、由 atexit 统一清理，避免模块被回收
# 时抛出的 ResourceWarning 污染其它用例对 stderr 的断言。
_REV_TEMPDIRS: list = []


def _load_rev_module(rev, name):
    """把 ``rev`` 版本的 analysis_value.py 当独立模块载入（对照测试用）。

    ``git show <rev>:backend/scripts/analysis_value.py`` 取源码，落到临时目录
    再 import，所以和仓库里现在的模块互不影响；git 不可用（没有 .git、浅克隆
    缺这个提交…）时整组对照测试 SkipTest，不误报失败。
    """

    repo = Path(__file__).resolve().parents[2]
    try:
        completed = subprocess.run(
            ["git", "show", f"{rev}:backend/scripts/analysis_value.py"],
            cwd=repo,
            capture_output=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise unittest.SkipTest(f"git 不可用，跳过旧模块对照：{exc}")
    directory = tempfile.TemporaryDirectory()
    path = Path(directory.name) / f"{name}.py"
    path.write_bytes(completed.stdout)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    # 目录活到进程结束、并显式 cleanup：若只挂在模块对象上，模块被回收时会由
    # TemporaryDirectory 的析构函数抛 ResourceWarning，而这条 warning 会写进
    # stderr，把「随后某个断言 stderr 为空」的用例打成假红（取决于 GC 时机）。
    module._test_tempdir = directory
    _REV_TEMPDIRS.append(directory)
    atexit.register(directory.cleanup)
    return module


def _load_head_module():
    """把**基线提交**的 analysis_value.py 当独立模块载入（对照测试用）。

    基线固定为引入「分数 IC」之前的那一版（``6990de4``），而不是 ``HEAD``：
    这几组测试要证明的是「新代码相对旧代码只多了什么」。一旦用 ``HEAD``，
    功能提交之后旧模块就等于新模块，对照会退化成自己比自己、永远通过。
    """

    return _load_rev_module(_BASELINE_REV, "analysis_value_head")


def _is_score_ic_row(line: str) -> bool:
    """IC 表的「分数」行：``分数  截面数  有效天  均值  中位  正/总``。

    来源 / 档位 / 风控块也有 ``分数 均值 …`` / ``分数 无可用值`` 行，那些是
    HEAD 就有的内容，不能剥，所以要求第二、三列都是整数。
    """
    parts = line.split()
    return (
        len(parts) >= 3
        and parts[0] == "分数"
        and parts[1].isdigit()
        and parts[2].isdigit()
    )


def _strip_score_ic(capture):
    """剥掉任务一给 IC 新增的「分数」行 / ``score`` 键，再和 HEAD 对照。

    HEAD 还没有这一行 / 这个键，所以 compat 测试先剥掉它，剩下的部分仍要求
    逐字节相等——这样才能证明除任务一外，默认与既有开关的输出没有别的变化。
    """
    code, out, err = capture
    if out.lstrip().startswith("{"):
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        for section in payload.get("horizons") or []:
            ic = section.get("ic")
            if isinstance(ic, dict):
                ic.pop("score", None)
        rendered = json.dumps(
            payload, ensure_ascii=False, indent=2, allow_nan=False
        )
        return code, rendered + ("\n" if out.endswith("\n") else ""), err
    lines = [line for line in out.splitlines() if not _is_score_ic_row(line)]
    return code, "\n".join(lines) + ("\n" if out.endswith("\n") else ""), err


class AnalysisValueRawActionCompatTest(unittest.TestCase):
    """不带 ``--by-raw-action`` 时，输出必须与 HEAD 旧模块逐字节一致。"""

    @classmethod
    def setUpClass(cls):
        cls.old = _load_head_module()

    def _capture(self, module, argv, signals, series_for):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = module.main(
                argv,
                signals_loader=lambda since=None: signals,
                series_for_factory=lambda: series_for,
            )
        return code, out.getvalue(), err.getvalue()

    def test_default_and_existing_flags_match_head_module_byte_for_byte(self):
        _, _, series_for = _source_market()
        signals = [
            _source_record("2026-01-05", "A", "买入", 0.8, source="model",
                           reasoning="量化评分 0.8，趋势向上。", score=0.71),
            _source_record("2026-01-05", "B", "卖出", 0.3, source="rule_floor",
                           reasoning="量化评分 0.1，触发下限。", score=0.23),
            _source_record("2026-01-05", "A", "持有", 0.5, source="rule_upgrade",
                           reasoning=_RAW_UPGRADE),
            _source_record("2026-01-06", "B", "买入", 0.6, source="model"),
        ]
        for argv in (
            ["--horizons", "1"],
            ["--horizons", "1", "--json"],
            ["--horizons", "1", "--by-source", "--json"],
            ["--horizons", "5", "--action", "卖出"],
            ["--horizons", "1", "--by-kind", "--stability"],
        ):
            with self.subTest(argv=argv):
                old = _align_source_wording(
                    self._capture(self.old, argv, signals, series_for)
                )
                new = _align_source_wording(
                    self._capture(av, argv, signals, series_for)
                )
                self.assertEqual(
                    _strip_score_ic(old), _strip_score_ic(new)
                )
        # 不带参数时文本里不该出现新块。
        _, text, _ = self._capture(av, ["--horizons", "1"], signals, series_for)
        self.assertNotIn("按模型原始判断分组", text)


_REGIME_NO_CREATED_AT = object()


def _regime_record(
    day,
    code,
    action,
    confidence=0.5,
    *,
    created_at=_REGIME_NO_CREATED_AT,
    score=_NO_COLUMN,
    raw=_NO_COLUMN,
    source=_NO_COLUMN,
):
    """带 ``created_at`` / ``candidate_score`` / ``raw_action`` 的信号行。

    ``created_at=_REGIME_NO_CREATED_AT``（默认）表示行里根本没有这一列（老库
    或 ``_record`` 注入的行）；档位分组此时退到归一后的 ``day``。``score`` /
    ``raw`` / ``source`` 的 ``_NO_COLUMN`` 语义同 ``_source_record``。
    """
    record = _record(day, code, action, confidence)
    if created_at is not _REGIME_NO_CREATED_AT:
        record["created_at"] = created_at
    if score is not _NO_COLUMN:
        record["candidate_score"] = score
    if raw is not _NO_COLUMN:
        record["raw_action"] = raw
    if source is not _NO_COLUMN:
        record["decision_source"] = source
    return record


def _regime_lookup_from(table):
    """``{day: 档位}`` → ``regime_as_of`` 替身；查不到返回数据不足的「未知」。"""
    return lambda day: {"regime": table.get(day, "未知")}


def _patch_regime(replacement):
    """patch ``market_regime.regime_as_of``（惰性 import 取模块属性）。"""
    return mock.patch(
        "backend.engine.market_regime.regime_as_of",
        side_effect=replacement,
    )


class AnalysisValueRegimeGroupTest(unittest.TestCase):
    """``--by-regime``：档位归一、缓存、分组与报告块（不碰真库）。"""

    def test_groups_three_regimes_and_counts_sum_to_rows(self):
        _, _, series_for = _source_market()
        signals = [
            _regime_record(
                "2026-01-05", "A", "买入",
                created_at="2026-01-05 09:30:00",
            ),
            _regime_record(
                "2026-01-05", "B", "卖出",
                created_at="2026-01-05 10:00:00",
            ),
            _regime_record(
                "2026-01-06", "A", "持有",
                created_at="2026-01-06 09:30:00",
            ),
            _regime_record(
                "2026-01-07", "B", "买入",
                created_at="2026-01-07 09:30:00",
            ),
        ]
        table = {
            "2026-01-05": "进攻",
            "2026-01-06": "中性",
            "2026-01-07": "防御",
        }
        with _patch_regime(_regime_lookup_from(table)) as as_of:
            payload = av.analyse(
                signals, series_for, horizons=(1,), by_regime=True
            )
        block = payload["regimes"]
        self.assertEqual(list(block), list(av.REGIMES_KEYS))
        buckets = block["buckets"]
        self.assertEqual(
            [bucket["regime"] for bucket in buckets],
            ["进攻", "中性", "防御"],
        )
        self.assertEqual([bucket["n"] for bucket in buckets], [2, 1, 1])
        self.assertEqual(payload["rows"], 4)
        self.assertEqual(
            sum(bucket["n"] for bucket in buckets), payload["rows"]
        )
        self.assertEqual(as_of.call_count, 3)
        for bucket in buckets:
            self.assertEqual(list(bucket), list(av.REGIME_KEYS))
            self.assertEqual(len(bucket["horizons"]), 1)
            section = bucket["horizons"][0]
            self.assertEqual(list(section), list(av.REGIME_SECTION_KEYS))
            self.assertEqual(section["horizon"], 1)
        # 2026-01-07 是行情最后一天，1 日持有期没有下一天 → 0 观测。
        self.assertEqual(
            [
                section["observations"]
                for bucket in buckets
                for section in bucket["horizons"]
            ],
            [2, 1, 0],
        )
        self.assertEqual(block["buckets"][2]["horizons"][0]["summary"]["mean"],
                         None)

    def test_regime_as_of_exception_is_unknown_and_never_raises(self):
        _, _, series_for = _source_market()
        signals = [
            _regime_record(
                "2026-01-05", "A", "买入",
                created_at="2026-01-05 09:30:00",
            ),
            _regime_record(
                "2026-01-06", "B", "卖出",
                created_at="2026-01-06 09:30:00",
            ),
        ]
        with _patch_regime(RuntimeError("bar_store 读库失败")):
            payload = av.analyse(
                signals, series_for, horizons=(1,), by_regime=True
            )
        buckets = payload["regimes"]["buckets"]
        self.assertEqual([bucket["regime"] for bucket in buckets],
                         ["unknown"])
        self.assertEqual(buckets[0]["n"], 2)
        self.assertEqual(buckets[0]["horizons"][0]["observations"], 2)
        self.assertEqual(payload["rows"], 2)

    def test_non_dict_and_unrecognised_values_fall_back_to_unknown(self):
        _, _, series_for = _source_market()
        days = [
            "2026-01-05",
            "2026-01-06",
            "2026-01-07",
            "2026-01-08",
            "2026-01-09",
        ]
        signals = [
            _regime_record(day, "A", "买入", created_at=f"{day} 09:30:00")
            for day in days
        ]
        replies = {
            "2026-01-05": None,                  # 非 dict
            "2026-01-06": "进攻",                 # 非 dict 的字符串
            "2026-01-07": {"regime": "未知"},     # 数据不足时的哨兵值
            "2026-01-08": {"regime": "进攻 "},    # 带空格，不算三档之一
            "2026-01-09": {},                     # 缺 regime 键
        }
        with _patch_regime(lambda day: replies[day]):
            payload = av.analyse(
                signals, series_for, horizons=(1,), by_regime=True
            )
        buckets = payload["regimes"]["buckets"]
        self.assertEqual([bucket["regime"] for bucket in buckets],
                         ["unknown"])
        self.assertEqual(buckets[0]["n"], 5)

    def test_each_signal_day_is_judged_only_once(self):
        _, _, series_for = _source_market()
        signals = [
            _regime_record(
                "2026-01-05", "A", "买入",
                created_at="2026-01-05 09:30:00",
            ),
            _regime_record(
                "2026-01-05", "B", "卖出",
                created_at="2026-01-05 15:00:00",
            ),
            _regime_record(
                "2026-01-06", "A", "持有",
                created_at="2026-01-06 09:30:00",
            ),
        ]
        table = {"2026-01-05": {"regime": "进攻"},
                 "2026-01-06": {"regime": "中性"}}
        with _patch_regime(table.get) as as_of:
            payload = av.analyse(
                signals, series_for, horizons=(1,), by_regime=True
            )
        self.assertEqual(as_of.call_count, 2)
        self.assertEqual(
            [call.args for call in as_of.call_args_list],
            [("2026-01-05",), ("2026-01-06",)],
        )
        self.assertEqual(payload["rows"], 3)

    def test_regime_day_is_created_at_prefix_not_row_day(self):
        _, _, series_for = _source_market()
        signals = [
            _regime_record(
                "2026-01-06", "A", "买入",
                created_at="2026-01-05T23:59:59",
            ),
        ]
        table = {"2026-01-05": "进攻"}
        with _patch_regime(_regime_lookup_from(table)) as as_of:
            payload = av.analyse(
                signals, series_for, horizons=(1,), by_regime=True
            )
        as_of.assert_called_once_with("2026-01-05")
        self.assertEqual(
            [bucket["regime"]
             for bucket in payload["regimes"]["buckets"]],
            ["进攻"],
        )

    def test_regime_day_helper_shapes(self):
        self.assertEqual(
            av.regime_day({"created_at": "2026-01-05 09:30:00"}),
            "2026-01-05",
        )
        self.assertEqual(
            av.regime_day({"created_at": "2026-01-05T09:30:00"}),
            "2026-01-05",
        )
        self.assertEqual(av.regime_day({"created_at": "2026-01-05"}),
                         "2026-01-05")
        self.assertEqual(av.regime_day({"created_at": None}), "")
        self.assertEqual(av.regime_day({}), "")
        self.assertEqual(av.regime_day(None), "")
        # 整列不存在时才退到归一后的 day。
        self.assertEqual(av.regime_day({"day": "2026-01-06"}), "")
        self.assertEqual(
            av.regime_day({"day": "2026-01-06"}, {"day": "2026-01-06"}),
            "2026-01-06",
        )
        # 列在但为空串：以列口径为准，不偷偷退回 day。
        self.assertEqual(
            av.regime_day(
                {"created_at": "", "day": "2026-01-06"},
                {"day": "2026-01-06"},
            ),
            "",
        )

    def test_regime_groups_fixed_order_and_unknown_fallback(self):
        groups = av.regime_groups(
            [
                {"regime": "防御"},
                {"regime": "进攻"},
                {"regime": "暴涨"},
                {},
                {"regime": "中性"},
            ]
        )
        self.assertEqual(
            [name for name, _ in groups],
            ["进攻", "中性", "防御", "unknown"],
        )
        self.assertEqual([len(rows) for _, rows in groups], [1, 1, 1, 2])

    def test_score_keys_only_when_candidate_score_present(self):
        _, _, series_for = _source_market()
        signals = [
            _regime_record(
                "2026-01-05", "A", "买入",
                created_at="2026-01-05 09:30:00", score=55,
            ),
            _regime_record(
                "2026-01-06", "B", "卖出",
                created_at="2026-01-06 09:30:00", score=45.5,
            ),
        ]
        table = {"2026-01-05": "进攻", "2026-01-06": "中性"}
        with _patch_regime(_regime_lookup_from(table)):
            payload = av.analyse(
                signals, series_for, horizons=(1,), by_regime=True
            )
        block = payload["regimes"]
        self.assertEqual(list(block), list(av.REGIMES_FULL_KEYS))
        self.assertEqual(block["small_sample_min"], av.SMALL_SAMPLE_MIN)
        for bucket in block["buckets"]:
            self.assertEqual(list(bucket), list(av.REGIME_FULL_KEYS))
            self.assertTrue(bucket["small_sample"])
            self.assertEqual(list(bucket["score"]),
                             list(av.SOURCE_SCORE_KEYS))
            self.assertEqual(bucket["score"]["n"], 1)
        self.assertEqual(
            [bucket["score"]["mean"] for bucket in block["buckets"]],
            [55.0, 45.5],
        )

    def test_no_score_keys_when_column_absent(self):
        _, _, series_for = _source_market()
        signals = [
            _regime_record(
                "2026-01-05", "A", "买入",
                created_at="2026-01-05 09:30:00",
            ),
        ]
        table = {"2026-01-05": "进攻"}
        with _patch_regime(_regime_lookup_from(table)):
            payload = av.analyse(
                signals, series_for, horizons=(1,), by_regime=True
            )
        block = payload["regimes"]
        self.assertEqual(list(block), list(av.REGIMES_KEYS))
        self.assertEqual(list(block["buckets"][0]), list(av.REGIME_KEYS))


class AnalysisValueRegimeCliTest(unittest.TestCase):
    """``--by-regime`` 的文本 / JSON 输出，以及和既有开关的组合。"""

    def _signals(self):
        return [
            _regime_record(
                "2026-01-05", "A", "买入",
                created_at="2026-01-05 09:30:00", score=55,
                source="model", raw="买入",
            ),
            _regime_record(
                "2026-01-05", "B", "卖出",
                created_at="2026-01-05 10:00:00", score=45,
                source="rule_floor", raw="卖出",
            ),
            _regime_record(
                "2026-01-06", "A", "持有",
                created_at="2026-01-06 09:30:00",
                source="model", raw="持有",
            ),
            _regime_record(
                "2026-01-07", "B", "买入",
                created_at="2026-01-07 09:30:00", score=70,
                source="model", raw="买入",
            ),
        ]

    def _run_regime(self, argv, signals=None, table=None):
        signals = self._signals() if signals is None else signals
        if table is None:
            table = {
                "2026-01-05": "进攻",
                "2026-01-06": "中性",
                "2026-01-07": "防御",
            }
        _, _, series_for = _source_market()
        with _patch_regime(_regime_lookup_from(table)):
            return _run(
                argv,
                signals_loader=lambda since=None: signals,
                series_for_factory=lambda: series_for,
            )

    def test_text_block_title_counts_and_group_order(self):
        code, out, err = self._run_regime(
            ["--horizons", "1", "--by-regime"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        lines = out.splitlines()
        title = "按大盘档位分组（regime；取不到的归 unknown）"
        counts = "档位行数：进攻=2  中性=1  防御=1（合计 4）"
        self.assertIn(title, lines)
        self.assertIn(counts, lines)
        self.assertLess(lines.index(title), lines.index(counts))
        group_lines = [
            line for line in lines[lines.index(counts) + 1:]
            if "观测" in line
        ]
        self.assertEqual(
            group_lines,
            [
                "进攻  观测 2 条（组内 2 行）  1 日 +2.50% 胜率 50.0%",
                "中性  观测 1 条（组内 1 行）  1 日 +9.09% 胜率 100.0%",
                "防御  观测 0 条（组内 1 行）  1 日 n/a 胜率 n/a",
            ],
        )
        score_lines = [
            line for line in lines[lines.index(counts) + 1:]
            if line.startswith("分数 均值 ")
        ]
        self.assertEqual(len(score_lines), 2)
        self.assertTrue(
            score_lines[0].startswith(
                "分数 均值 50.0000 中位 50.0000（n=2，缺 0）"
            )
        )
        self.assertIn("分数 无可用值", lines)
        for line in lines:
            self.assertLessEqual(_display_width(line), av.LINE_WIDTH)

    def test_zero_observation_horizon_prints_na(self):
        signals = [
            _regime_record(
                "2026-01-07", "A", "买入",
                created_at="2026-01-07 09:30:00",
            ),
        ]
        code, out, err = self._run_regime(
            ["--horizons", "5", "--by-regime"],
            signals=signals,
            table={"2026-01-07": "进攻"},
        )
        self.assertEqual(code, 0)
        self.assertIn(
            "进攻  观测 0 条（组内 1 行）  5 日 n/a 胜率 n/a",
            out.splitlines(),
        )
        # 没有 candidate_score 列时节末的分数行不出现；IC 表的「分数」行照旧。
        self.assertNotIn("分数 无可用值", out)
        self.assertIn(
            "分数               0         0        n/a        n/a          -",
            out.splitlines(),
        )

    def test_regime_exception_degrades_to_unknown_without_crash(self):
        signals = self._signals()
        _, _, series_for = _source_market()
        with _patch_regime(RuntimeError("bar_store 读库失败")):
            code, out, err = _run(
                ["--horizons", "1", "--by-regime"],
                signals_loader=lambda since=None: signals,
                series_for_factory=lambda: series_for,
            )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        lines = out.splitlines()
        self.assertIn("档位行数：unknown=4（合计 4）", lines)
        self.assertIn(
            "unknown  观测 3 条（组内 4 行）  1 日 +4.70% 胜率 66.7%",
            lines,
        )

    def test_json_appends_regimes_after_raw_actions(self):
        code, out, err = self._run_regime(
            [
                "--horizons", "1", "--json", "--by-kind", "--stability",
                "--by-source", "--by-raw-action", "--by-regime",
            ]
        )
        self.assertEqual(code, 0)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(
            list(payload),
            list(av.PAYLOAD_KEYS)
            + ["kinds", "stability", "sources", "raw_actions", "regimes"],
        )
        self.assertEqual(list(payload)[-1], "regimes")
        self.assertLess(
            list(payload).index("raw_actions"),
            list(payload).index("regimes"),
        )
        block = payload["regimes"]
        self.assertEqual(list(block), list(av.REGIMES_FULL_KEYS))
        for bucket in block["buckets"]:
            self.assertEqual(list(bucket), list(av.REGIME_FULL_KEYS))
            for section in bucket["horizons"]:
                self.assertEqual(list(section),
                                 list(av.REGIME_SECTION_KEYS))

    def test_action_key_stays_last_after_regimes(self):
        code, out, err = self._run_regime(
            ["--horizons", "1", "--json", "--action", "买入", "--by-regime"]
        )
        self.assertEqual(code, 0)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(list(payload)[-1], "action")
        self.assertEqual(list(payload)[-2], "regimes")
        self.assertEqual(payload["action"], "买入")

    def test_combines_with_source_and_raw_action_blocks(self):
        code, out, err = self._run_regime(
            [
                "--horizons", "1", "--by-source", "--by-raw-action",
                "--by-regime",
            ]
        )
        self.assertEqual(code, 0)
        lines = out.splitlines()
        source_title = (
            "按结论来源分组（decision_source；缺列/NULL/空串时按 reasoning "
            "推断）"
        )
        raw_title = (
            "按模型原始判断分组（raw_action；缺列/NULL 时按 reasoning 推断）"
        )
        regime_title = "按大盘档位分组（regime；取不到的归 unknown）"
        for title in (source_title, raw_title, regime_title):
            self.assertIn(title, lines)
        self.assertLess(
            lines.index(source_title), lines.index(raw_title)
        )
        self.assertLess(
            lines.index(raw_title), lines.index(regime_title)
        )
        self.assertEqual(
            [line for line in lines if line.startswith("档位行数：")],
            ["档位行数：进攻=2  中性=1  防御=1（合计 4）"],
        )

    def test_empty_data_with_regime_flag(self):
        code, out, err = self._run_regime(["--by-regime"], signals=[])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        lines = out.splitlines()
        self.assertIn("没有可分析的信号（mode='real'，action 买入/持有/卖出）。",
                      lines)
        self.assertIn("按大盘档位分组（regime；取不到的归 unknown）", lines)
        self.assertIn("档位行数：无（合计 0）", lines)

        code, out, err = self._run_regime(
            ["--json", "--by-regime"], signals=[]
        )
        self.assertEqual(code, 0)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(list(payload),
                         list(av.PAYLOAD_KEYS) + ["regimes"])
        self.assertEqual(
            payload["regimes"],
            {"buckets": [], "note": av.REGIME_NOTE},
        )
        self.assertIn("没有可分析的信号", err)

    def test_flag_off_keeps_output_and_never_touches_market_regime(self):
        signals = self._signals()
        _, _, series_for = _source_market()
        with _patch_regime(AssertionError("默认不该判档位")) as as_of:
            code, out, err = _run(
                ["--horizons", "1"],
                signals_loader=lambda since=None: signals,
                series_for_factory=lambda: series_for,
            )
            code_json, out_json, err_json = _run(
                ["--horizons", "1", "--json"],
                signals_loader=lambda since=None: signals,
                series_for_factory=lambda: series_for,
            )
        self.assertEqual((code, code_json), (0, 0))
        self.assertEqual(as_of.call_count, 0)
        self.assertNotIn("按大盘档位分组", out)
        self.assertNotIn("档位行数", out)
        payload = json.loads(out_json, object_pairs_hook=OrderedDict)
        self.assertEqual(list(payload), list(av.PAYLOAD_KEYS))
        self.assertNotIn("regimes", payload)


class AnalysisValueRegimeCompatTest(unittest.TestCase):
    """不带 ``--by-regime`` 时，输出必须与 HEAD 旧模块逐字节一致。"""

    @classmethod
    def setUpClass(cls):
        cls.old = _load_head_module()

    def _capture(self, module, argv, signals, series_for):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = module.main(
                argv,
                signals_loader=lambda since=None: signals,
                series_for_factory=lambda: series_for,
            )
        return code, out.getvalue(), err.getvalue()

    def test_default_and_existing_flags_match_head_module_byte_for_byte(self):
        _, _, series_for = _source_market()
        signals = [
            _regime_record(
                "2026-01-05", "A", "买入", 0.8,
                created_at="2026-01-05 09:30:00",
                source="model", raw="买入", score=0.71,
            ),
            _regime_record(
                "2026-01-05", "B", "卖出", 0.3,
                created_at="2026-01-05 10:00:00",
                source="rule_floor", raw="卖出", score=0.23,
            ),
            _regime_record(
                "2026-01-06", "A", "持有", 0.5,
                created_at="2026-01-06 09:30:00",
                source="rule_upgrade", raw=None,
            ),
            _regime_record(
                "2026-01-06", "B", "买入", 0.6,
                created_at="2026-01-06 14:00:00",
                source="model", raw="买入",
            ),
        ]
        for argv in (
            [],
            ["--horizons", "1"],
            ["--horizons", "1", "--json"],
            ["--horizons", "1", "--by-kind", "--stability"],
            ["--horizons", "1", "--by-source", "--by-raw-action", "--json"],
            ["--horizons", "5", "--action", "卖出"],
            ["--horizons", "1", "--since", "2026-01-06", "--by-source"],
        ):
            with self.subTest(argv=argv):
                old = _align_source_wording(
                    self._capture(self.old, argv, signals, series_for)
                )
                new = _align_source_wording(
                    self._capture(av, argv, signals, series_for)
                )
                self.assertEqual(
                    _strip_score_ic(old), _strip_score_ic(new)
                )
        # 默认关闭时文本里不该出现档位块。
        _, text, _ = self._capture(
            av, ["--horizons", "1"], signals, series_for
        )
        self.assertNotIn("按大盘档位分组", text)
        self.assertNotIn("档位行数", text)


_RISK_NO_COLUMN = object()


def _risk_record(
    day,
    code,
    action,
    confidence=0.5,
    passed_risk=_RISK_NO_COLUMN,
    reject_reason=_RISK_NO_COLUMN,
):
    """带 / 不带 ``passed_risk``、``reject_reason`` 的信号行。

    ``passed_risk=_RISK_NO_COLUMN``（默认）模拟老库：整批行里没有这一列。
    传 ``None`` 才是「列在、值为 NULL」。
    """
    record = _record(day, code, action, confidence)
    if passed_risk is not _RISK_NO_COLUMN:
        record["passed_risk"] = passed_risk
    if reject_reason is not _RISK_NO_COLUMN:
        record["reject_reason"] = reject_reason
    return record


def _risk_market_signals():
    """覆盖 通过 / 被拦 / unknown 三组；配合 ``_source_market`` 三日行情。"""
    return [
        _risk_record(
            "2026-01-05", "A", "买入", 0.8,
            passed_risk=1, reject_reason=None,
        ),
        _risk_record(
            "2026-01-05", "B", "卖出", 0.3,
            passed_risk=0, reject_reason="仓位超限",
        ),
        _risk_record("2026-01-06", "A", "持有", 0.5, passed_risk=True),
        _risk_record("2026-01-07", "B", "买入", 0.6, passed_risk=None),
    ]


def _risk_rows():
    """``_risk_db`` 的三行：通过 1、被拦 0、unknown NULL。"""
    return [
        {
            "stock_code": "A",
            "action": "买入",
            "confidence": 0.8,
            "mode": "real",
            "created_at": "2026-01-05 09:00:00",
            "reasoning": "",
            "passed_risk": 1,
            "reject_reason": None,
        },
        {
            "stock_code": "B",
            "action": "卖出",
            "confidence": 0.3,
            "mode": "real",
            "created_at": "2026-01-05 10:00:00",
            "reasoning": "",
            "passed_risk": 0,
            "reject_reason": "仓位超限",
        },
        {
            "stock_code": "A",
            "action": "持有",
            "confidence": 0.5,
            "mode": "real",
            "created_at": "2026-01-06 09:00:00",
            "reasoning": "",
            "passed_risk": None,
            "reject_reason": None,
        },
    ]


def _risk_db(path, rows, *, risk_column=True, reason_column=True):
    """临时 SQLite：``risk_column`` / ``reason_column`` 为假时模拟缺列老库。"""
    names = [
        "stock_code",
        "action",
        "confidence",
        "mode",
        "created_at",
        "reasoning",
    ]
    if risk_column:
        names.append("passed_risk")
    if reason_column:
        names.append("reject_reason")
    columns = ", ".join(
        [
            "id INTEGER PRIMARY KEY AUTOINCREMENT",
            "stock_code TEXT",
            "action TEXT",
            "confidence REAL",
            "mode TEXT",
            "created_at TEXT",
            "reasoning TEXT",
        ]
        + (["passed_risk INTEGER"] if risk_column else [])
        + (["reject_reason TEXT"] if reason_column else [])
    )
    conn = sqlite3.connect(path)
    try:
        conn.execute(f"CREATE TABLE signals ({columns})")
        placeholders = ", ".join("?" for _ in names)
        conn.executemany(
            f"INSERT INTO signals ({', '.join(names)}) VALUES ({placeholders})",
            [tuple(row.get(name) for name in names) for row in rows],
        )
        conn.commit()
    finally:
        conn.close()


class AnalysisValueRiskUnitTest(unittest.TestCase):
    """``--by-risk``：取值归一、可选列读取、分组守恒与报告结构。"""

    def test_normalise_risk_three_values(self):
        self.assertEqual(av.normalise_risk(1), av.RISK_PASS)
        self.assertEqual(av.normalise_risk(True), av.RISK_PASS)
        self.assertEqual(av.normalise_risk(0), av.RISK_BLOCKED)
        self.assertEqual(av.normalise_risk(False), av.RISK_BLOCKED)
        # 只认 SQLite 会给出的 bool / 0|1 整数，其它一律 unknown，不猜。
        for value in (
            None, "1", "0", "true", "通过", 2, -1, 1.0, 0.0, [], {}, ["1"],
        ):
            with self.subTest(value=value):
                self.assertEqual(av.normalise_risk(value), av.RISK_UNKNOWN)

    def test_load_signals_reads_risk_columns_when_present(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "risk.db"
            _risk_db(path, _risk_rows())
            loaded = av.load_signals(db_path=path)
            self.assertEqual(len(loaded), 3)
            self.assertIn("passed_risk", loaded[0])
            self.assertIn("reject_reason", loaded[0])
            self.assertEqual(
                [row["passed_risk"] for row in loaded], [1, 0, None]
            )
            self.assertIsNone(loaded[0]["reject_reason"])
            self.assertEqual(loaded[1]["reject_reason"], "仓位超限")
            self.assertIsNone(loaded[2]["reject_reason"])

    def test_load_signals_omits_risk_columns_when_absent(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "old.db"
            rows = [
                {
                    key: value
                    for key, value in row.items()
                    if key not in ("passed_risk", "reject_reason")
                }
                for row in _risk_rows()
            ]
            _risk_db(path, rows, risk_column=False, reason_column=False)
            loaded = av.load_signals(db_path=path)
            self.assertEqual(len(loaded), 3)
            for row in loaded:
                self.assertNotIn("passed_risk", row)
                self.assertNotIn("reject_reason", row)

    def test_risk_groups_cover_every_row_once(self):
        records = [
            {"risk": av.normalise_risk(value)}
            for value in (1, True, 0, False, None, 2, "1")
        ]
        records.append({})  # 没有 risk 标记 → unknown
        groups = av.risk_groups(records)
        self.assertEqual(
            [name for name, _ in groups],
            [av.RISK_PASS, av.RISK_BLOCKED, av.RISK_UNKNOWN],
        )
        counts = {name: len(subset) for name, subset in groups}
        self.assertEqual(
            counts,
            {av.RISK_PASS: 2, av.RISK_BLOCKED: 2, av.RISK_UNKNOWN: 4},
        )
        self.assertEqual(sum(counts.values()), len(records))
        by_id = sorted(
            id(record) for _, subset in groups for record in subset
        )
        self.assertEqual(by_id, sorted(id(record) for record in records))
        # risk_of 对缺标记 / 非 Mapping 一律 unknown。
        self.assertEqual(av.risk_of({}), av.RISK_UNKNOWN)
        self.assertEqual(av.risk_of(None), av.RISK_UNKNOWN)
        self.assertEqual(
            av.risk_of({"risk": av.RISK_BLOCKED}), av.RISK_BLOCKED
        )

    def test_risk_report_skips_empty_groups_and_keeps_action_keys(self):
        records = [
            {"action": "买入", "risk": av.RISK_PASS},
            {"action": "持有", "risk": av.RISK_PASS},
            {"action": "卖出", "risk": av.RISK_BLOCKED},
        ]
        items = {
            1: [dict(record, ret=1.0) for record in records],
            5: [],
        }
        report = av.risk_report(records, items, (1, 5))
        self.assertEqual(list(report), ["buckets", "note"])
        self.assertEqual(report["note"], av.RISK_NOTE)
        self.assertEqual(
            [bucket["risk"] for bucket in report["buckets"]],
            [av.RISK_PASS, av.RISK_BLOCKED],
        )
        passed = report["buckets"][0]
        self.assertEqual(list(passed), ["risk", "n", "horizons", "actions"])
        self.assertEqual(passed["n"], 2)
        self.assertEqual(
            passed["actions"], {"买入": 1, "持有": 1, "卖出": 0}
        )
        self.assertEqual(
            [section["horizon"] for section in passed["horizons"]], [1, 5]
        )
        self.assertEqual(
            [section["observations"] for section in passed["horizons"]],
            [2, 0],
        )
        self.assertEqual(
            passed["horizons"][1]["summary"], av.summarise([])
        )


class AnalysisValueRiskReportTest(unittest.TestCase):
    """文本块：计数行、组行、动作分布、无观测与缺列省略。"""

    def _run_risk(self, argv, signals=None):
        signals = _risk_market_signals() if signals is None else signals
        _, _, series_for = _source_market()
        return _run(
            argv,
            signals_loader=lambda since=None: signals,
            series_for_factory=lambda series_for=series_for: series_for,
        )

    def test_text_block_counts_groups_and_actions(self):
        code, out, err = self._run_risk(
            ["--horizons", "1,5", "--by-risk"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        lines = out.splitlines()
        self.assertIn(av.RISK_TITLE, lines)
        self.assertIn(
            "风控行数：通过=2  被拦=1  unknown=1（合计 4）", lines
        )
        self.assertIn(
            "通过  观测 2 条（组内 2 行）  "
            "1 日 均值 +9.55% 胜率 100.0%  5 日 无观测",
            lines,
        )
        self.assertIn(
            "被拦  观测 1 条（组内 1 行）  "
            "1 日 均值 -5.00% 胜率 0.0%  5 日 无观测",
            lines,
        )
        self.assertIn(
            "unknown  观测 0 条（组内 1 行）  "
            "1 日 无观测  5 日 无观测",
            lines,
        )
        block = lines[lines.index(av.RISK_TITLE):]
        self.assertEqual(
            [line for line in block if line.startswith("动作 ")],
            [
                "动作 买入=1  持有=1",
                "动作 卖出=1",
                "动作 买入=1",
            ],
        )
        for line in lines:
            self.assertLessEqual(_display_width(line), av.LINE_WIDTH, line)

    def test_block_omitted_when_column_missing(self):
        signals = [
            _record("2026-01-05", "A", "买入", 0.8),
            _record("2026-01-06", "B", "卖出", 0.4),
        ]
        code, out, err = self._run_risk(
            ["--horizons", "1", "--by-risk"], signals=signals
        )
        self.assertEqual(code, 0)
        self.assertNotIn(av.RISK_TITLE, out)
        self.assertNotIn("风控行数", out)
        code, out, err = self._run_risk(
            ["--horizons", "1", "--json", "--by-risk"], signals=signals
        )
        self.assertEqual(code, 0)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(list(payload), list(av.PAYLOAD_KEYS))
        self.assertNotIn("risks", payload)

    def test_actions_line_prints_none_when_all_zero(self):
        payload = {
            "risks": {
                "buckets": [
                    {
                        "risk": av.RISK_UNKNOWN,
                        "n": 1,
                        "horizons": [
                            {
                                "horizon": 1,
                                "observations": 0,
                                "summary": av.summarise([]),
                            }
                        ],
                        "actions": {"买入": 0, "持有": 0, "卖出": 0},
                    }
                ],
                "note": av.RISK_NOTE,
            }
        }
        lines = av._risk_block(payload)
        self.assertIn("动作 无", lines)
        self.assertIn(
            "unknown  观测 0 条（组内 1 行）  1 日 无观测", lines
        )
        self.assertIn(
            "风控行数：通过=0  被拦=0  unknown=1（合计 1）", lines
        )
        for line in lines:
            self.assertLessEqual(_display_width(line), av.LINE_WIDTH, line)

    def test_many_horizons_wrap_within_line_width(self):
        code, out, err = self._run_risk(
            ["--horizons", "1,2,5,10,20", "--by-risk"]
        )
        self.assertEqual(code, 0)
        self.assertIn("风控行数：通过=2  被拦=1  unknown=1（合计 4）", out)
        for line in out.splitlines():
            self.assertLessEqual(_display_width(line), av.LINE_WIDTH, line)


class AnalysisValueRiskCliTest(unittest.TestCase):
    """SQLite / CLI：列读取、返回码、JSON 键序与叠加开关。"""

    def _run_db(
        self, argv, *, risk_column=True, reason_column=True, table=None
    ):
        with tempfile.TemporaryDirectory() as temp:
            path = str(Path(temp) / "risk.db")
            _risk_db(
                path,
                _risk_rows(),
                risk_column=risk_column,
                reason_column=reason_column,
            )
            _, _, series_for = _source_market()
            if table is None:
                return _run(
                    argv,
                    signals_loader=lambda since=None: av.load_signals(
                        db_path=path
                    ),
                    series_for_factory=lambda: series_for,
                )
            with _patch_regime(_regime_lookup_from(table)):
                return _run(
                    argv,
                    signals_loader=lambda since=None: av.load_signals(
                        db_path=path
                    ),
                    series_for_factory=lambda: series_for,
                )

    def test_cli_text_block(self):
        code, out, err = self._run_db(
            ["--horizons", "1", "--by-risk"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        lines = out.splitlines()
        self.assertIn(av.RISK_TITLE, lines)
        self.assertIn(
            "风控行数：通过=1  被拦=1  unknown=1（合计 3）", lines
        )
        self.assertIn(
            "通过  观测 1 条（组内 1 行）  "
            "1 日 均值 +10.00% 胜率 100.0%",
            lines,
        )
        self.assertIn(
            "被拦  观测 1 条（组内 1 行）  "
            "1 日 均值 -5.00% 胜率 0.0%",
            lines,
        )
        self.assertIn(
            "unknown  观测 1 条（组内 1 行）  "
            "1 日 均值 +9.09% 胜率 100.0%",
            lines,
        )
        self.assertIn("动作 买入=1", lines)
        self.assertIn("动作 卖出=1", lines)
        self.assertIn("动作 持有=1", lines)

    def test_cli_json_appends_risks_last(self):
        table = {
            "2026-01-05": "进攻",
            "2026-01-06": "中性",
            "2026-01-07": "防御",
        }
        code, out, err = self._run_db(
            [
                "--horizons", "1", "--json", "--by-kind", "--stability",
                "--by-source", "--by-raw-action", "--by-regime", "--by-risk",
            ],
            table=table,
        )
        self.assertEqual(code, 0)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(
            list(payload),
            list(av.PAYLOAD_KEYS)
            + [
                "kinds",
                "stability",
                "sources",
                "raw_actions",
                "regimes",
                "risks",
            ],
        )
        self.assertEqual(list(payload)[-1], "risks")
        block = payload["risks"]
        self.assertEqual(list(block), ["buckets", "note"])
        self.assertEqual(block["note"], av.RISK_NOTE)
        self.assertEqual(
            [bucket["risk"] for bucket in block["buckets"]],
            [av.RISK_PASS, av.RISK_BLOCKED, av.RISK_UNKNOWN],
        )
        self.assertEqual(
            sum(bucket["n"] for bucket in block["buckets"]),
            payload["rows"],
        )
        for bucket in block["buckets"]:
            self.assertEqual(
                list(bucket), ["risk", "n", "horizons", "actions"]
            )
            self.assertEqual(
                list(bucket["actions"]), ["买入", "持有", "卖出"]
            )
            for section in bucket["horizons"]:
                self.assertEqual(
                    list(section),
                    ["horizon", "observations", "summary"],
                )

    def test_cli_json_risks_last_with_action(self):
        code, out, err = self._run_db(
            ["--horizons", "1", "--json", "--action", "买入", "--by-risk"]
        )
        self.assertEqual(code, 0)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(
            list(payload), list(av.PAYLOAD_KEYS) + ["action", "risks"]
        )
        self.assertEqual(payload["rows"], 1)
        self.assertEqual(
            [bucket["risk"] for bucket in payload["risks"]["buckets"]],
            [av.RISK_PASS],
        )

    def test_cli_missing_column_omits_block(self):
        code, out, err = self._run_db(
            ["--horizons", "1", "--by-risk"],
            risk_column=False,
            reason_column=False,
        )
        self.assertEqual(code, 0)
        self.assertNotIn(av.RISK_TITLE, out)
        self.assertNotIn("风控行数", out)
        code, out, err = self._run_db(
            ["--horizons", "1", "--json", "--by-risk"],
            risk_column=False,
            reason_column=False,
        )
        self.assertEqual(code, 0)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(list(payload), list(av.PAYLOAD_KEYS))

    def test_cli_empty_data_keeps_risks_block(self):
        code, out, err = _run(
            ["--by-risk"],
            signals_loader=lambda since=None: [],
        )
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertIn(av.RISK_TITLE, lines)
        self.assertIn(
            "风控行数：通过=0  被拦=0  unknown=0（合计 0）", lines
        )
        code, out, err = _run(
            ["--json", "--by-risk"],
            signals_loader=lambda since=None: [],
        )
        self.assertEqual(code, 0)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(
            list(payload), list(av.PAYLOAD_KEYS) + ["risks"]
        )
        self.assertEqual(
            payload["risks"],
            {"buckets": [], "note": av.RISK_NOTE},
        )

    def test_cli_loader_error_returns_zero(self):
        def boom(since=None):
            raise av.SignalDataError("库挂了")

        code, out, err = _run(["--json", "--by-risk"], signals_loader=boom)
        self.assertEqual(code, 0)
        self.assertIn("库挂了", err)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(
            list(payload), list(av.PAYLOAD_KEYS) + ["risks"]
        )
        self.assertIn("库挂了", payload["error"])
        self.assertEqual(payload["risks"]["buckets"], [])

        code, out, err = _run(["--by-risk"], signals_loader=boom)
        self.assertEqual(code, 0)
        self.assertIn("错误：", out)
        self.assertNotIn(av.RISK_TITLE, out)

    def test_cli_invalid_horizons_returns_two(self):
        code, out, err = _run(
            ["--horizons", "0", "--by-risk"],
            signals_loader=lambda since=None: [],
        )
        self.assertEqual(code, 2)


class AnalysisValueRiskCompatTest(unittest.TestCase):
    """不带 ``--by-risk`` 时，输出必须与 HEAD 旧模块逐字节一致。"""

    @classmethod
    def setUpClass(cls):
        cls.old = _load_head_module()

    def _capture(self, module, argv, signals, series_for):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = module.main(
                argv,
                signals_loader=lambda since=None: signals,
                series_for_factory=lambda: series_for,
            )
        return code, out.getvalue(), err.getvalue()

    def test_flag_off_matches_head_module_byte_for_byte(self):
        _, _, series_for = _source_market()
        signals = _risk_market_signals()
        for argv in (
            [],
            ["--horizons", "1"],
            ["--horizons", "1", "--json"],
            ["--horizons", "1", "--by-source", "--json"],
            ["--horizons", "1", "--by-kind", "--stability"],
            ["--horizons", "5", "--action", "卖出"],
        ):
            with self.subTest(argv=argv):
                old = _align_source_wording(
                    self._capture(self.old, argv, signals, series_for)
                )
                new = _align_source_wording(
                    self._capture(av, argv, signals, series_for)
                )
                self.assertEqual(
                    _strip_score_ic(old), _strip_score_ic(new)
                )
        _, text, _ = self._capture(
            av, ["--horizons", "1"], signals, series_for
        )
        self.assertNotIn(av.RISK_TITLE, text)
        self.assertNotIn("风控行数", text)


# ---------------------------------------------------------------------------
# 任务一：candidate_score 成为 IC 的第三个排序变量
# ---------------------------------------------------------------------------

def _score_market():
    """A–E 两日收益按 10%/日 递增；基准只涨 1%，超额照常可用。"""
    days = ["2026-01-05", "2026-01-06", "2026-01-07"]
    frames = {}
    for code, step in zip(
        ("A", "B", "C", "D", "E"), (10.0, 20.0, 30.0, 40.0, 50.0)
    ):
        frames[code] = _series(
            days, [100.0, 100.0 + step, 100.0 + 2 * step]
        )
    frames["IDX000300"] = _series(days, [100.0, 101.0, 102.0])
    return days, frames, (lambda code: frames.get(code))


def _score_signals():
    """置信度递减、动作序数递减、分数递增，三个变量方向互不相同。"""
    rows = [
        ("A", "买入", 0.90, 0.10),
        ("B", "买入", 0.70, 0.20),
        ("C", "持有", 0.50, 0.30),
        ("D", "卖出", 0.30, 0.40),
        ("E", "卖出", 0.10, 0.50),
    ]
    return [
        {
            "day": "2026-01-05",
            "stock_code": code,
            "action": action,
            "confidence": confidence,
            "candidate_score": score,
        }
        for code, action, confidence, score in rows
    ]


class AnalysisValueScoreIcTest(unittest.TestCase):
    """分数列：独立剔除脏值、追加为第三行、全空时维持旧结构。"""

    @classmethod
    def setUpClass(cls):
        cls.old = _load_head_module()

    def test_score_is_third_sort_variable(self):
        _, _, series_for = _score_market()
        payload = av.analyse(_score_signals(), series_for, horizons=(1,))
        ic = payload["horizons"][0]["ic"]
        self.assertEqual(list(ic), list(av.IC_FULL_KEYS))
        self.assertEqual(list(ic["score"]), list(av.METRIC_KEYS))
        # 分数与收益同序：IC = +1；置信度反向（不在这里断言具体数字，
        # 由下面的 HEAD 对照测试保证没变）。
        self.assertEqual(
            ic["score"],
            {"n": 1, "mean": 1.0, "median": 1.0, "positive": 1},
        )
        self.assertEqual(ic["confidence"]["n"], 1)
        self.assertEqual(ic["action"]["n"], 1)

    def test_dirty_scores_are_skipped_only_for_score_column(self):
        _, _, series_for = _score_market()
        signals = _score_signals()
        signals[1]["candidate_score"] = None   # 缺失
        signals[3]["candidate_score"] = "0.4"  # 非数（字符串不许强转）
        payload = av.analyse(signals, series_for, horizons=(1,))
        ic = payload["horizons"][0]["ic"]
        # 只剩 3 行有分数，低于截面门槛（5）→ 这一天的分数 IC 不定义。
        # 置信度 / 动作两列不受影响，仍按整组 5 行算。
        self.assertEqual(
            ic["score"],
            {"n": 0, "mean": None, "median": None, "positive": 0},
        )
        # 另两列拿旧模块对同一批观测复算，数字必须完全一致。
        records = [av.normalise_signal(raw) for raw in signals]
        items = av.observations(records, series_for, None, 1)
        old = self.old.cross_section_ic(items)
        self.assertEqual(ic["confidence"], old["confidence"])
        self.assertEqual(ic["action"], old["action"])
        self.assertEqual(ic["days"], old["days"])
        self.assertEqual(ic["sections"], old["sections"])

    def test_dirty_scores_still_count_when_enough_rows_left(self):
        """门槛按「有分数的行」算：5 行有效就照算，脏值只从分数列剔除。"""
        _, _, series_for = _score_market()
        signals = _score_signals()
        signals[0]["candidate_score"] = None    # 少一行，剩 4 行
        payload = av.analyse(signals, series_for, horizons=(1,))
        self.assertEqual(payload["horizons"][0]["ic"]["score"]["n"], 0)
        # 补一行同样有分数的记录（收益方向与分数一致）→ 恢复到 5 行。
        signals.append({
            "day": "2026-01-05",
            "stock_code": "F",
            "action": "买入",
            "confidence": 0.5,
            "candidate_score": 0.60,
        })
        market = _score_market()[1]
        market["F"] = _series(
            ["2026-01-05", "2026-01-06", "2026-01-07"], [100.0, 160.0, 220.0]
        )
        payload = av.analyse(signals, lambda code: market.get(code), horizons=(1,))
        score = payload["horizons"][0]["ic"]["score"]
        self.assertEqual(score["n"], 1)
        self.assertEqual(score["mean"], 1.0)

    def test_fewer_than_three_valid_scores_leave_score_undefined(self):
        _, _, series_for = _score_market()
        signals = _score_signals()
        # 只有 2 行带有限分数：Spearman 至少要 3 对，分数 IC 定义不了；但置信度 /
        # 动作两列仍按 5 行整截面计算，不受影响。
        for raw in signals[2:]:
            raw["candidate_score"] = None
        payload = av.analyse(signals, series_for, horizons=(1,))
        ic = payload["horizons"][0]["ic"]
        self.assertEqual(list(ic), list(av.IC_FULL_KEYS))
        self.assertEqual(
            ic["score"],
            {"n": 0, "mean": None, "median": None, "positive": 0},
        )
        self.assertEqual(ic["sections"], 1)
        self.assertEqual(ic["confidence"]["n"], 1)
        self.assertEqual(ic["action"]["n"], 1)

    def test_non_numeric_scores_are_ignored_not_coerced(self):
        for value in (
            True, False, float("nan"), float("inf"), "0.5", [0.5], {"x": 1}
        ):
            with self.subTest(value=value):
                self.assertIsNone(av.normalise_score(value))

    def test_all_variables_empty_keeps_legacy_ic_structure(self):
        _, _, series_for = _score_market()
        # 同一日只有 2 行，不构成截面：三个变量都没有有效天。
        payload = av.analyse(_score_signals()[:2], series_for, horizons=(1,))
        ic = payload["horizons"][0]["ic"]
        self.assertEqual(list(ic), list(av.IC_KEYS))
        self.assertNotIn("score", ic)
        # 文本表仍固定三行，分数行显示 n/a。
        text = "\n".join(av.render_text(payload))
        self.assertIn(
            "分数               0         0        n/a        n/a          -",
            text,
        )

    def test_missing_scores_keep_score_key_with_zero_rows(self):
        _, _, series_for = _score_market()
        signals = _score_signals()
        for raw in signals:
            raw.pop("candidate_score")
        payload = av.analyse(signals, series_for, horizons=(1,))
        ic = payload["horizons"][0]["ic"]
        # 置信度 / 动作有数据 ⇒ score 键要出现，只是 n=0。
        self.assertEqual(list(ic), list(av.IC_FULL_KEYS))
        self.assertEqual(
            ic["score"],
            {"n": 0, "mean": None, "median": None, "positive": 0},
        )

    def test_text_score_row_is_aligned_and_within_width(self):
        _, _, series_for = _score_market()
        payload = av.analyse(_score_signals(), series_for, horizons=(1,))
        lines = av.render_text(payload)
        header = "指标          截面≥5    有效天       均值       中位      正/总"
        self.assertIn(header, lines)
        # 表头之后是分隔线，再依次是置信度 / 动作 / 分数。
        score_row = lines[lines.index(header) + 4]
        self.assertTrue(score_row.startswith("分数"))
        self.assertIn("1", score_row.split())
        for line in lines:
            self.assertLessEqual(_display_width(line), av.LINE_WIDTH)

    def test_cli_json_appends_score_after_action(self):
        _, _, series_for = _score_market()
        code, out, err = _run(
            ["--json", "--horizons", "1"],
            signals_loader=lambda since=None: _score_signals(),
            series_for_factory=lambda: series_for,
        )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        ic = payload["horizons"][0]["ic"]
        self.assertEqual(list(ic), list(av.IC_FULL_KEYS))
        self.assertEqual(list(ic)[-1], "score")
        # 旧两列的每个数字都必须与 HEAD 相同。
        records = [av.normalise_signal(raw) for raw in _score_signals()]
        items = av.observations(records, series_for, None, 1)
        old = self.old.cross_section_ic(items)
        self.assertEqual({key: ic[key] for key in av.IC_KEYS}, old)


class AnalysisValueScoreIcCompatTest(unittest.TestCase):
    """默认输出相对 HEAD 只多 IC「分数」行 / ``score`` 键，别的字节不变。"""

    @classmethod
    def setUpClass(cls):
        cls.old = _load_head_module()

    def _capture(self, module, argv):
        _, _, series_for = _score_market()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = module.main(
                argv,
                signals_loader=lambda since=None: _score_signals(),
                series_for_factory=lambda: series_for,
            )
        return code, out.getvalue(), err.getvalue()

    def test_default_text_diff_is_exactly_one_score_row(self):
        old = self._capture(self.old, ["--horizons", "1"])
        new = self._capture(av, ["--horizons", "1"])
        old_lines = old[1].splitlines()
        new_lines = new[1].splitlines()
        self.assertEqual(len(new_lines), len(old_lines) + 1)
        self.assertFalse(any(_is_score_ic_row(line) for line in old_lines))
        self.assertEqual(
            sum(1 for line in new_lines if _is_score_ic_row(line)), 1
        )
        self.assertEqual(_strip_score_ic(new), old)

    def test_default_json_diff_is_exactly_the_score_key(self):
        old = self._capture(self.old, ["--horizons", "1", "--json"])
        new = self._capture(av, ["--horizons", "1", "--json"])
        old_ic = json.loads(old[1])["horizons"][0]["ic"]
        new_ic = json.loads(new[1])["horizons"][0]["ic"]
        self.assertEqual(list(old_ic), list(av.IC_KEYS))
        self.assertEqual(list(new_ic), list(av.IC_FULL_KEYS))
        self.assertEqual({key: new_ic[key] for key in av.IC_KEYS}, old_ic)
        self.assertEqual(_strip_score_ic(new), old)


# ---------------------------------------------------------------------------
# 任务二：--by-type 按候选的 instrument_type 分组
# ---------------------------------------------------------------------------

def _type_record(day, code, action, confidence=0.5, type_value=_NO_COLUMN):
    """带 / 不带 ``candidate_type`` 的信号行；``_NO_COLUMN`` 表示缺列。"""
    record = _record(day, code, action, confidence)
    if type_value is not _NO_COLUMN:
        record["candidate_type"] = type_value
    return record


def _type_signals():
    return [
        _type_record("2026-01-05", "A", "买入", 0.8, "etf_sector"),
        _type_record("2026-01-05", "B", "卖出", 0.3, "etf_broad"),
        _type_record("2026-01-06", "A", "买入", 0.7, "stock"),
        _type_record("2026-01-06", "B", "卖出", 0.4, None),
        _type_record("2026-01-06", "A", "持有", 0.6, ""),
    ]


class AnalysisValueTypeTest(unittest.TestCase):
    """candidate_type 归一、固定顺序与 unknown 兜底。"""

    def test_normalise_type_matrix(self):
        cases = (
            ("etf_sector", "etf_sector"),
            (" ETF_BROAD ", "etf_broad"),
            ("Etf_Strategy", "etf_strategy"),
            ("stock", "stock"),
            ("unknown", "unknown"),
            ("etf_index", "unknown"),
            ("", "unknown"),
            ("   ", "unknown"),
            (None, "unknown"),
            (1, "unknown"),
            (True, "unknown"),
            (["stock"], "unknown"),
        )
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(av.normalise_type(value), expected)

    def test_type_of_falls_back_to_unknown(self):
        self.assertEqual(av.type_of({"type": "stock"}), "stock")
        self.assertEqual(av.type_of({}), "unknown")
        self.assertEqual(av.type_of({"type": "etf_index"}), "unknown")
        self.assertEqual(av.type_of(None), "unknown")
        self.assertEqual(av.type_of("stock"), "unknown")

    def test_type_groups_fixed_order_and_disjoint(self):
        records = [
            {"type": "stock"},
            {"type": "etf_sector"},
            {},
            {"type": "bogus"},
            {"type": "etf_strategy"},
            {"type": "etf_broad"},
        ]
        groups = av.type_groups(records)
        self.assertEqual([name for name, _ in groups], list(av.TYPE_ORDER))
        self.assertEqual(sum(len(subset) for _, subset in groups), len(records))
        self.assertEqual([len(subset) for _, subset in groups], [1, 1, 1, 1, 2])


class AnalysisValueTypeReportTest(unittest.TestCase):
    """``--by-type`` 的报告块：键序、固定顺序、计数、文本块。"""

    def test_analyse_by_type_appends_types_last(self):
        _, _, series_for = _source_market()
        payload = av.analyse(
            _type_signals(), series_for, horizons=(1,), by_type=True
        )
        self.assertEqual(list(payload), list(av.PAYLOAD_KEYS) + ["types"])
        block = payload["types"]
        self.assertEqual(list(block), list(av.TYPES_KEYS))
        self.assertEqual(block["note"], av.TYPE_NOTE)
        buckets = block["buckets"]
        self.assertEqual(
            [bucket["type"] for bucket in buckets],
            ["etf_sector", "etf_broad", "stock", "unknown"],
        )
        self.assertEqual([bucket["n"] for bucket in buckets], [1, 1, 1, 2])
        self.assertEqual(sum(bucket["n"] for bucket in buckets), payload["rows"])
        for bucket in buckets:
            self.assertEqual(list(bucket), list(av.TYPE_KEYS))
            for section in bucket["horizons"]:
                self.assertEqual(list(section), list(av.TYPE_SECTION_KEYS))

    def test_flag_off_does_not_change_payload(self):
        _, _, series_for = _source_market()
        off = av.analyse(_type_signals(), series_for, horizons=(1,))
        explicit = av.analyse(
            _type_signals(), series_for, horizons=(1,), by_type=False
        )
        self.assertEqual(off, explicit)
        self.assertEqual(list(off), list(av.PAYLOAD_KEYS))
        self.assertNotIn("types", off)

    def test_missing_or_null_type_column_lands_in_unknown(self):
        _, _, series_for = _source_market()
        signals = [
            _record("2026-01-05", "A", "买入", 0.8),
            _record("2026-01-05", "B", "卖出", 0.3),
        ]
        payload = av.analyse(signals, series_for, horizons=(1,), by_type=True)
        self.assertEqual(
            [bucket["type"] for bucket in payload["types"]["buckets"]],
            ["unknown"],
        )
        self.assertEqual(payload["types"]["buckets"][0]["n"], 2)
        text = "\n".join(av.render_text(payload))
        self.assertIn(av.TYPE_TITLE, text)
        self.assertIn("unknown  观测 2 条（组内 2 行）", text)

    def test_text_block_counts_and_rows(self):
        _, _, series_for = _source_market()
        payload = av.analyse(
            _type_signals(), series_for, horizons=(1,), by_type=True
        )
        lines = av.render_text(payload)
        self.assertIn(av.TYPE_TITLE, lines)
        counts = lines[lines.index(av.TYPE_TITLE) + 1]
        self.assertTrue(counts.startswith(av.TYPE_COUNTS_PREFIX))
        self.assertIn("（合计 5）", counts)
        for part in (
            "etf_sector=1",
            "etf_broad=1",
            "etf_strategy=0",
            "stock=1",
            "unknown=2",
        ):
            self.assertIn(part, counts)
        self.assertIn(
            "etf_sector  观测 1 条（组内 1 行）  1 日 均值 +10.00% 胜率 100.0%",
            lines,
        )
        for line in lines:
            self.assertLessEqual(_display_width(line), av.LINE_WIDTH)

    def test_empty_payload_types_block(self):
        payload = av._empty_payload(None, av.DEFAULT_BENCHMARK, by_type=True)
        self.assertEqual(list(payload), list(av.PAYLOAD_KEYS) + ["types"])
        self.assertEqual(
            payload["types"], {"buckets": [], "note": av.TYPE_NOTE}
        )
        lines = av.render_text(payload)
        self.assertIn(av.TYPE_TITLE, lines)
        self.assertIn("（合计 0）", "\n".join(lines))
        # 空数据 + --action + --by-risk 同用时仍是 action → risks → types。
        payload = av._empty_payload(
            None,
            av.DEFAULT_BENCHMARK,
            by_risk=True,
            by_type=True,
            action="买入",
        )
        self.assertEqual(
            list(payload),
            list(av.PAYLOAD_KEYS) + ["action", "risks", "types"],
        )


class AnalysisValueTypeCliTest(unittest.TestCase):
    """``--by-type`` 的 CLI 契约：默认关逐字节不变、JSON 追加在最后。"""

    @classmethod
    def setUpClass(cls):
        cls.old = _load_head_module()

    def _capture(self, module, argv):
        _, _, series_for = _source_market()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = module.main(
                argv,
                signals_loader=lambda since=None: _type_signals(),
                series_for_factory=lambda: series_for,
            )
        return code, out.getvalue(), err.getvalue()

    def test_text_block_is_appended_only_with_flag(self):
        base = self._capture(av, ["--horizons", "1"])
        self.assertNotIn(av.TYPE_TITLE, base[1])
        code, out, err = self._capture(av, ["--horizons", "1", "--by-type"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertTrue(out.startswith(base[1]))
        self.assertIn(av.TYPE_TITLE, out)
        self.assertIn(av.TYPE_COUNTS_PREFIX, out)

    def test_json_types_is_after_risks_and_action(self):
        code, out, err = self._capture(
            av,
            ["--json", "--horizons", "1", "--by-type", "--action", "买入"],
        )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(
            list(payload), list(av.PAYLOAD_KEYS) + ["action", "types"]
        )
        self.assertEqual(payload["types"]["buckets"][0]["type"], "etf_sector")
        _, out, _ = self._capture(av, ["--json", "--horizons", "1", "--by-type"])
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(list(payload), list(av.PAYLOAD_KEYS) + ["types"])

    def test_flag_off_matches_head_except_score_row(self):
        old = self._capture(self.old, ["--horizons", "1"])
        new = self._capture(av, ["--horizons", "1"])
        self.assertEqual(_strip_score_ic(old), _strip_score_ic(new))
        self.assertNotIn("types", new[1])
        old_json = self._capture(self.old, ["--horizons", "1", "--json"])
        new_json = self._capture(av, ["--horizons", "1", "--json"])
        self.assertEqual(_strip_score_ic(old_json), _strip_score_ic(new_json))
        self.assertNotIn("types", json.loads(new_json[1]))

    def test_json_types_stays_last_with_risk_and_action(self):
        # --action 过滤 + --by-risk + --by-type 同用时，types 仍是最后一个键。
        _, _, series_for = _source_market()
        signals = [dict(raw, passed_risk=True) for raw in _type_signals()]
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = av.main(
                [
                    "--json",
                    "--horizons",
                    "1",
                    "--by-type",
                    "--by-risk",
                    "--action",
                    "买入",
                ],
                signals_loader=lambda since=None: signals,
                series_for_factory=lambda: series_for,
            )
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        payload = json.loads(out.getvalue(), object_pairs_hook=OrderedDict)
        self.assertEqual(
            list(payload),
            list(av.PAYLOAD_KEYS) + ["action", "risks", "types"],
        )
        self.assertEqual(payload["types"]["buckets"][0]["type"], "etf_sector")


class AnalysisValueTypeLoaderTest(unittest.TestCase):
    """``candidate_type`` 列：有就随行读出，老库缺列时不报错也不补键。"""

    def _db(self, path, with_column):
        conn = sqlite3.connect(path)
        extra = ", candidate_type TEXT" if with_column else ""
        conn.execute(
            "CREATE TABLE signals (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "stock_code TEXT, action TEXT, confidence REAL, mode TEXT, "
            "created_at TEXT" + extra + ")"
        )
        if with_column:
            conn.execute(
                "INSERT INTO signals (stock_code, action, confidence, mode, "
                "created_at, candidate_type) VALUES "
                "('000001', '买入', 0.8, 'real', '2026-01-05 09:00:00', "
                "'etf_sector')"
            )
            conn.execute(
                "INSERT INTO signals (stock_code, action, confidence, mode, "
                "created_at, candidate_type) VALUES "
                "('000002', '卖出', 0.3, 'real', '2026-01-05 09:10:00', NULL)"
            )
        else:
            conn.execute(
                "INSERT INTO signals (stock_code, action, confidence, mode, "
                "created_at) VALUES ('000001', '买入', 0.8, 'real', "
                "'2026-01-05 09:00:00')"
            )
        conn.commit()
        conn.close()

    def test_load_signals_reads_candidate_type(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "signals.db"
            self._db(path, with_column=True)
            loaded = av.load_signals(db_path=path)
        self.assertEqual(loaded[0]["candidate_type"], "etf_sector")
        self.assertIsNone(loaded[1]["candidate_type"])
        # 列在但值为 NULL：analyse 归 unknown，不报错。
        payload = av.analyse(
            loaded, lambda code: None, horizons=(1,), by_type=True
        )
        self.assertEqual(
            [bucket["type"] for bucket in payload["types"]["buckets"]],
            ["etf_sector", "unknown"],
        )

    def test_load_signals_without_candidate_type_column(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "signals.db"
            self._db(path, with_column=False)
            loaded = av.load_signals(db_path=path)
        self.assertNotIn("candidate_type", loaded[0])
        payload = av.analyse(
            loaded, lambda code: None, horizons=(1,), by_type=True
        )
        self.assertEqual(
            [bucket["type"] for bucket in payload["types"]["buckets"]],
            ["unknown"],
        )


# ---------------------------------------------------------------------------
# 任务三：--by-context 按 market_context（档位有没有交给模型）分组
# ---------------------------------------------------------------------------

_CONTEXT_BASELINE_REV = "3691c70"


def _load_context_baseline():
    """载入引入 ``--by-context`` 之前的那一版（``3691c70``）当独立模块。

    ``3691c70`` 已经含 ``--by-type`` / 分数 IC，所以对照时**不需要**
    ``_strip_score_ic``：不传 ``--by-context`` 时 rc / stdout / stderr 必须与
    它逐字节相同（这是任务给 ``--by-context`` 定的硬约束）。
    """

    return _load_rev_module(
        _CONTEXT_BASELINE_REV, "analysis_value_context_base"
    )


def _context_record(day, code, action, confidence=0.5, context=_NO_COLUMN):
    """带 / 不带 ``market_context`` 的信号行；``_NO_COLUMN`` 表示缺列。"""
    record = _record(day, code, action, confidence)
    if context is not _NO_COLUMN:
        record["market_context"] = context
    return record


def _context_signals():
    """5 行：给了 2、没给 1、未知 2（NULL 与脏值各一条）。"""
    return [
        _context_record("2026-01-05", "A", "买入", 0.8, 1),
        _context_record("2026-01-05", "B", "卖出", 0.3, True),
        _context_record("2026-01-06", "A", "买入", 0.7, 0),
        _context_record("2026-01-06", "B", "卖出", 0.4, None),
        _context_record("2026-01-06", "A", "持有", 0.6, "yes"),
    ]


class AnalysisValueContextTest(unittest.TestCase):
    """``normalise_context`` 三态、``context_of`` 兜底、``context_groups`` 顺序。"""

    def test_normalise_context_matrix(self):
        # 任务点名的 9 种输入：4 给 / 4 没给 / 1 未知（bool 必须先于 int 判）。
        cases = (
            (True, av.CONTEXT_GIVEN),
            (1, av.CONTEXT_GIVEN),
            (1.0, av.CONTEXT_GIVEN),
            ("1", av.CONTEXT_GIVEN),
            (False, av.CONTEXT_NOT_GIVEN),
            (0, av.CONTEXT_NOT_GIVEN),
            (0.0, av.CONTEXT_NOT_GIVEN),
            ("0", av.CONTEXT_NOT_GIVEN),
            (None, av.CONTEXT_UNKNOWN),
        )
        self.assertEqual(len(cases), 9)
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(av.normalise_context(value), expected)

    def test_normalise_context_rejects_other_values(self):
        for value in (
            "yes",
            2,
            -1,
            0.5,
            "",
            "   ",
            "1.0",
            float("nan"),
            float("inf"),
            b"1",
            [],
            {},
        ):
            with self.subTest(value=value):
                self.assertEqual(
                    av.normalise_context(value), av.CONTEXT_UNKNOWN
                )
        # 老库缺列：raw 行里连键都没有，get() 给 None。
        self.assertEqual(
            av.normalise_context({}.get("market_context")),
            av.CONTEXT_UNKNOWN,
        )

    def test_context_of_falls_back_to_unknown(self):
        self.assertEqual(av.context_of({"context": "给了"}), "给了")
        self.assertEqual(av.context_of({"context": "没给"}), "没给")
        self.assertEqual(av.context_of({}), av.CONTEXT_UNKNOWN)
        self.assertEqual(av.context_of({"context": "随便"}), av.CONTEXT_UNKNOWN)
        self.assertEqual(av.context_of({"context": None}), av.CONTEXT_UNKNOWN)
        self.assertEqual(av.context_of(None), av.CONTEXT_UNKNOWN)
        self.assertEqual(av.context_of("给了"), av.CONTEXT_UNKNOWN)

    def test_context_groups_fixed_order_and_tags_every_row(self):
        records = [
            {"market_context": 1},
            {"market_context": True},
            {"market_context": 0},
            {},
            {"market_context": "yes"},
            {"market_context": None},
        ]
        groups = av.context_groups(records)
        self.assertEqual(
            [name for name, _ in groups], list(av.CONTEXT_ORDER)
        )
        self.assertEqual([len(subset) for _, subset in groups], [2, 1, 3])
        self.assertEqual(
            sum(len(subset) for _, subset in groups), len(records)
        )
        # 每行都就地打标（纯函数入口也成立），缺列 / 脏值落「未知」。
        self.assertEqual(
            [record["context"] for record in records],
            ["给了", "给了", "没给", "未知", "未知", "未知"],
        )

    def test_context_groups_skips_empty_groups(self):
        self.assertEqual(av.context_groups([]), [])
        groups = av.context_groups([{"market_context": 1}])
        self.assertEqual([name for name, _ in groups], [av.CONTEXT_GIVEN])
        groups = av.context_groups([{"context": "没给"}])
        self.assertEqual([name for name, _ in groups], ["没给"])


class AnalysisValueContextReportTest(unittest.TestCase):
    """``--by-context`` 报告块：键序、固定顺序、计数、文本块、宽度。"""

    def test_analyse_by_context_appends_contexts_last(self):
        _, _, series_for = _source_market()
        payload = av.analyse(
            _context_signals(), series_for, horizons=(1,), by_context=True
        )
        self.assertEqual(list(payload), list(av.PAYLOAD_KEYS) + ["contexts"])
        block = payload["contexts"]
        self.assertEqual(list(block), list(av.CONTEXTS_KEYS))
        self.assertEqual(block["note"], av.CONTEXT_NOTE)
        buckets = block["buckets"]
        self.assertEqual(
            [bucket["context"] for bucket in buckets],
            ["给了", "没给", "未知"],
        )
        self.assertEqual([bucket["n"] for bucket in buckets], [2, 1, 2])
        self.assertEqual(
            sum(bucket["n"] for bucket in buckets), payload["rows"]
        )
        self.assertEqual(payload["rows"], 5)
        for bucket in buckets:
            # 两臂都有行时 给了 / 没给 多一个 composition（文本那段同判据）；
            # 「未知」永远不带它。
            if bucket["context"] in av.CONTEXT_COMPOSITION_ARMS:
                self.assertEqual(list(bucket), list(av.CONTEXT_FULL_KEYS))
                self.assertEqual(list(bucket["composition"]),
                                 list(av.COMPOSITION_KEYS))
            else:
                self.assertEqual(list(bucket), list(av.CONTEXT_KEYS))
            self.assertEqual(len(bucket["horizons"]), 1)
            for section in bucket["horizons"]:
                self.assertEqual(list(section), list(av.CONTEXT_SECTION_KEYS))

    def test_flag_off_does_not_change_payload(self):
        _, _, series_for = _source_market()
        off = av.analyse(_context_signals(), series_for, horizons=(1,))
        explicit = av.analyse(
            _context_signals(), series_for, horizons=(1,), by_context=False
        )
        self.assertEqual(off, explicit)
        self.assertEqual(list(off), list(av.PAYLOAD_KEYS))
        self.assertNotIn("contexts", off)

    def test_missing_column_lands_in_unknown(self):
        _, _, series_for = _source_market()
        signals = [
            _record("2026-01-05", "A", "买入", 0.8),
            _record("2026-01-05", "B", "卖出", 0.3),
        ]
        payload = av.analyse(
            signals, series_for, horizons=(1,), by_context=True
        )
        self.assertEqual(
            [bucket["context"] for bucket in payload["contexts"]["buckets"]],
            ["未知"],
        )
        self.assertEqual(payload["contexts"]["buckets"][0]["n"], 2)
        text = "\n".join(av.render_text(payload))
        self.assertIn(av.CONTEXT_TITLE, text)
        self.assertIn("未知  观测 2 条（组内 2 行）", text)

    def test_text_block_title_counts_and_groups(self):
        _, _, series_for = _source_market()
        payload = av.analyse(
            _context_signals(), series_for, horizons=(1,), by_context=True
        )
        lines = av.render_text(payload)
        self.assertIn(av.CONTEXT_TITLE, lines)
        counts = lines[lines.index(av.CONTEXT_TITLE) + 1]
        self.assertTrue(counts.startswith(av.CONTEXT_COUNTS_PREFIX))
        for part in ("给了=2", "没给=1", "未知=2", "（合计 5）"):
            self.assertIn(part, counts)
        text = "\n".join(lines)
        for bucket in payload["contexts"]["buckets"]:
            first = bucket["horizons"][0]
            # horizons=(1,) 时三组都到期可算：观测数 == 组内行数。
            self.assertEqual(first["observations"], bucket["n"])
            self.assertIn(
                "{}  观测 {} 条（组内 {} 行）".format(
                    bucket["context"], first["observations"], bucket["n"]
                ),
                text,
            )
            self.assertIn(
                "1 日 均值 {}".format(
                    av._signed_percent(first["summary"]["mean"])
                ),
                text,
            )
        for line in lines:
            self.assertLessEqual(_display_width(line), av.LINE_WIDTH)

    def test_text_block_without_bars_says_no_observations(self):
        payload = av.analyse(
            _context_signals(), lambda code: None, horizons=(1,),
            by_context=True,
        )
        text = "\n".join(av.render_text(payload))
        for bucket in payload["contexts"]["buckets"]:
            self.assertIn(
                "{}  观测 0 条（组内 {} 行）  1 日 无观测".format(
                    bucket["context"], bucket["n"]
                ),
                text,
            )

    def test_empty_payload_contexts_block(self):
        payload = av._empty_payload(
            None, av.DEFAULT_BENCHMARK, by_context=True
        )
        self.assertEqual(list(payload), list(av.PAYLOAD_KEYS) + ["contexts"])
        self.assertEqual(
            payload["contexts"], {"buckets": [], "note": av.CONTEXT_NOTE}
        )
        text = "\n".join(av.render_text(payload))
        self.assertIn(av.CONTEXT_TITLE, text)
        self.assertIn("给了=0", text)
        self.assertIn("没给=0", text)
        self.assertIn("未知=0", text)
        self.assertIn("（合计 0）", text)
        # 空数据 + --action + --by-risk + --by-type 同用：contexts 仍是最后。
        payload = av._empty_payload(
            None,
            av.DEFAULT_BENCHMARK,
            by_risk=True,
            by_type=True,
            by_context=True,
            action="买入",
        )
        self.assertEqual(
            list(payload),
            list(av.PAYLOAD_KEYS) + ["action", "risks", "types", "contexts"],
        )

    def test_action_filter_totals_match(self):
        _, _, series_for = _source_market()
        signals = av.filter_by_action(_context_signals(), "买入")
        payload = av.analyse(
            signals, series_for, horizons=(1,), by_context=True
        )
        self.assertEqual(payload["rows"], 2)
        self.assertEqual(
            sum(bucket["n"] for bucket in payload["contexts"]["buckets"]),
            payload["rows"],
        )
        self.assertEqual(
            [
                (bucket["context"], bucket["n"])
                for bucket in payload["contexts"]["buckets"]
            ],
            [("给了", 1), ("没给", 1)],
        )


class AnalysisValueContextCliTest(unittest.TestCase):
    """``--by-context`` 的 CLI 契约：默认关逐字节不变、JSON 追加在最后。"""

    @classmethod
    def setUpClass(cls):
        cls.baseline = _load_context_baseline()

    def _capture(self, module, argv, signals):
        _, _, series_for = _source_market()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = module.main(
                argv,
                signals_loader=lambda since=None: signals,
                series_for_factory=lambda: series_for,
            )
        return code, out.getvalue(), err.getvalue()

    def test_text_block_is_appended_only_with_flag(self):
        signals = _context_signals()
        base = self._capture(av, ["--horizons", "1"], signals)
        self.assertNotIn(av.CONTEXT_TITLE, base[1])
        code, out, err = self._capture(
            av, ["--horizons", "1", "--by-context"], signals
        )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertTrue(out.startswith(base[1]))
        self.assertIn(av.CONTEXT_TITLE, out)
        self.assertIn(av.CONTEXT_COUNTS_PREFIX, out)

    def test_flag_off_matches_baseline_byte_for_byte(self):
        signals = _context_signals()
        # --by-regime 第一次 import market_regime 时可能往 stderr 打一条 Mongo
        # 不可用提示（进程级只打一次）。先热身一次，免得「谁先跑谁多一条」，
        # 对照就变成比较 import 顺序而不是比较输出。
        self._capture(av, ["--horizons", "1", "--by-regime"], signals)
        for argv in (
            ["--horizons", "1"],
            ["--json", "--horizons", "1"],
            ["--horizons", "5", "--action", "卖出"],
            ["--json", "--horizons", "1", "--by-type", "--by-risk"],
            [
                "--horizons",
                "1",
                "--by-kind",
                "--stability",
                "--by-source",
                "--by-raw-action",
                "--by-regime",
            ],
        ):
            with self.subTest(argv=argv):
                old = _align_source_wording(
                    self._capture(self.baseline, argv, signals)
                )
                new = _align_source_wording(
                    self._capture(av, argv, signals)
                )
                # rc / stdout / stderr 三个都比；3691c70 已含分数 IC，无需剥离。
                self.assertEqual(new, old)

    def test_json_contexts_is_last_after_types(self):
        signals = _context_signals()
        code, out, err = self._capture(
            av,
            ["--json", "--horizons", "1", "--by-context"],
            signals,
        )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(list(payload), list(av.PAYLOAD_KEYS) + ["contexts"])
        code, out, err = self._capture(
            av,
            ["--json", "--horizons", "1", "--by-type", "--by-context"],
            signals,
        )
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(
            list(payload), list(av.PAYLOAD_KEYS) + ["types", "contexts"]
        )
        self.assertEqual(
            [bucket["context"] for bucket in payload["contexts"]["buckets"]],
            ["给了", "没给", "未知"],
        )
        self.assertEqual(
            sum(bucket["n"] for bucket in payload["contexts"]["buckets"]),
            payload["rows"],
        )
        # 与 --action 同用：action → types → contexts。
        code, out, err = self._capture(
            av,
            [
                "--json",
                "--horizons",
                "1",
                "--by-type",
                "--by-context",
                "--action",
                "买入",
            ],
            signals,
        )
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(
            list(payload),
            list(av.PAYLOAD_KEYS) + ["action", "types", "contexts"],
        )
        self.assertEqual(
            sum(bucket["n"] for bucket in payload["contexts"]["buckets"]),
            payload["rows"],
        )


class AnalysisValueContextLoaderTest(unittest.TestCase):
    """``market_context`` 列：有就随行读出；老库缺列时 --by-context 仍返回 0。"""

    def _db(self, path, contexts):
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE signals (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "stock_code TEXT, action TEXT, confidence REAL, mode TEXT, "
            "created_at TEXT, analysis_kind TEXT, decision_source TEXT, "
            "raw_action TEXT, reasoning TEXT, candidate_score REAL, "
            "candidate_type TEXT, passed_risk INTEGER, reject_reason TEXT, "
            "market_context INTEGER)"
        )
        for index, value in enumerate(contexts):
            conn.execute(
                "INSERT INTO signals (stock_code, action, confidence, mode, "
                "created_at, market_context) VALUES (?, '买入', 0.5, 'real', "
                "?, ?)",
                (
                    "00000{}".format(index + 1),
                    "2026-01-05 09:0{}:00".format(index),
                    value,
                ),
            )
        conn.commit()
        conn.close()

    def test_load_signals_reads_market_context(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "signals.db"
            self._db(path, [1, 0, None])
            loaded = av.load_signals(db_path=path)
        self.assertEqual(
            [raw["market_context"] for raw in loaded], [1, 0, None]
        )
        payload = av.analyse(
            loaded, lambda code: None, horizons=(1,), by_context=True
        )
        self.assertEqual(
            [
                (bucket["context"], bucket["n"])
                for bucket in payload["contexts"]["buckets"]
            ],
            [("给了", 1), ("没给", 1), ("未知", 1)],
        )

    def test_old_database_without_column_still_returns_zero(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "signals.db"
            self._db(path, [1, 0, None])
            conn = sqlite3.connect(path)
            conn.execute("ALTER TABLE signals DROP COLUMN market_context")
            conn.commit()
            conn.close()
            loaded = av.load_signals(db_path=path)
            self.assertNotIn("market_context", loaded[0])
            code, out, err = _run(
                ["--json", "--horizons", "1", "--by-context"],
                signals_loader=lambda since=None: loaded,
                series_for_factory=lambda: lambda code: None,
            )
        self.assertEqual(code, 0)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(list(payload), list(av.PAYLOAD_KEYS) + ["contexts"])
        self.assertEqual(
            [
                (bucket["context"], bucket["n"])
                for bucket in payload["contexts"]["buckets"]
            ],
            [("未知", 3)],
        )
        self.assertEqual(
            sum(bucket["n"] for bucket in payload["contexts"]["buckets"]),
            payload["rows"],
        )

    def test_old_database_text_mode_still_returns_zero(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "signals.db"
            self._db(path, [1, 0, None])
            conn = sqlite3.connect(path)
            conn.execute("ALTER TABLE signals DROP COLUMN market_context")
            conn.commit()
            conn.close()
            loaded = av.load_signals(db_path=path)
            code, out, err = _run(
                ["--horizons", "1", "--by-context"],
                signals_loader=lambda since=None: loaded,
                series_for_factory=lambda: lambda code: None,
            )
        self.assertEqual(code, 0)
        self.assertIn(av.CONTEXT_TITLE, out)
        self.assertIn("未知=3", out)
        self.assertIn("（合计 3）", out)


# ---------------------------------------------------------------------------
# 两臂构成：给了 / 没给都至少 1 行时，文本多一段、JSON 每个 bucket 多一个
# composition；只有一臂时两个出口都不出现。
# ---------------------------------------------------------------------------

def _composition_record(
    day,
    code,
    action,
    context=_NO_COLUMN,
    *,
    confidence=0.5,
    price=_NO_COLUMN,
    type_name=_NO_COLUMN,
    score=_NO_COLUMN,
):
    """构成段用的信号行；价格 / 类型 / 分数都能整键缺省（模拟老库缺列）。"""
    record = _record(day, code, action, confidence)
    if context is not _NO_COLUMN:
        record["market_context"] = context
    if price is not _NO_COLUMN:
        record["candidate_price"] = price
    if type_name is not _NO_COLUMN:
        record["candidate_type"] = type_name
    if score is not _NO_COLUMN:
        record["candidate_score"] = score
    return record


def _composition_signals():
    """两臂都有：给了 3 行（10.00 / 11.20 买得起、12.00 买不起）、没给 2 行。"""
    return [
        _composition_record(
            "2026-01-05", "A", "买入", 1,
            price=10.0, type_name="etf_sector", score=0.6,
        ),
        _composition_record(
            "2026-01-05", "B", "卖出", True,
            price=12.0, type_name="stock", score=0.7,
        ),
        _composition_record(
            "2026-01-06", "A", "持有", 1,
            price=11.2, type_name="etf_sector", score=0.5,
        ),
        _composition_record(
            "2026-01-06", "B", "卖出", 0,
            price=20.0, type_name="etf_broad", score=0.4,
        ),
        _composition_record(
            "2026-01-06", "A", "持有", 0, type_name="etf_strategy",
        ),
    ]


class AnalysisValueCompositionReportTest(unittest.TestCase):
    """两臂构成：出现条件、数值口径、脏值兜底、文本形状。"""

    def test_two_arms_append_composition_in_json_and_text(self):
        _, _, series_for = _source_market()
        payload = av.analyse(
            _composition_signals(), series_for, horizons=(1,),
            by_context=True,
        )
        buckets = payload["contexts"]["buckets"]
        self.assertEqual(
            [bucket["context"] for bucket in buckets], ["给了", "没给"]
        )
        given, not_given = buckets
        # 键序固定：bucket 内 context → n → horizons → composition。
        self.assertEqual(list(given), list(av.CONTEXT_FULL_KEYS))
        self.assertEqual(
            given["composition"],
            {
                "rows": 3,
                # 分母只算有价格的行：10.00 与 11.20 各 100 股 <= 1120 元。
                "buyable_ratio": 66.7,
                "types": {
                    "etf_sector": 2,
                    "etf_broad": 0,
                    "etf_strategy": 0,
                    "stock": 1,
                    "unknown": 0,
                },
                # fmean([0.6, 0.7, 0.5]) = 0.6，保留 3 位。
                "score_mean": 0.6,
            },
        )
        self.assertEqual(
            not_given["composition"],
            {
                "rows": 2,
                # 20.00 一手 2000 元超预算 → 0.0%；缺价格那行不进分母。
                "buyable_ratio": 0.0,
                "types": {
                    "etf_sector": 0,
                    "etf_broad": 1,
                    "etf_strategy": 1,
                    "stock": 0,
                    "unknown": 0,
                },
                "score_mean": 0.4,
            },
        )
        lines = av.render_text(payload)
        self.assertIn(av.CONTEXT_COMPOSITION_TITLE, lines)
        # 构成段接在分组收益行之后，前面空一行（与其它段一致）。
        self.assertEqual(
            lines[lines.index(av.CONTEXT_COMPOSITION_TITLE) - 1], ""
        )
        text = "\n".join(lines)
        self.assertIn(
            "给了  3 行｜可买 66.7%｜类型 etf_sector 67% stock 33%"
            "｜分数 0.600",
            text,
        )
        self.assertIn(
            "没给  2 行｜可买 0.0%｜类型 etf_broad 50% etf_strategy 50%"
            "｜分数 0.400",
            text,
        )
        # 类型按 TYPE_ORDER 顺序、0 个的类型不印。
        self.assertLess(
            text.index("给了  3 行"), text.index("没给  2 行")
        )

    def test_one_arm_omits_composition_everywhere(self):
        signals = [
            _composition_record(
                "2026-01-05", "A", "买入", 1,
                price=10.0, type_name="etf_sector", score=0.6,
            ),
            # 第二行落「未知」，于是只有「给了」一臂。
            _composition_record(
                "2026-01-06", "B", "卖出", None,
                price=20.0, type_name="stock", score=0.4,
            ),
        ]
        _, _, series_for = _source_market()
        payload = av.analyse(
            signals, series_for, horizons=(1,), by_context=True
        )
        buckets = payload["contexts"]["buckets"]
        self.assertEqual(
            [bucket["context"] for bucket in buckets], ["给了", "未知"]
        )
        for bucket in buckets:
            self.assertNotIn("composition", bucket)
            self.assertEqual(list(bucket), list(av.CONTEXT_KEYS))
        lines = av.render_text(payload)
        self.assertNotIn(av.CONTEXT_COMPOSITION_TITLE, lines)
        text = "\n".join(lines)
        # 原收益行照常。
        self.assertIn("给了  观测 1 条（组内 1 行）", text)
        self.assertIn("未知  观测 1 条（组内 1 行）", text)

    def test_dirty_values_do_not_raise(self):
        signals = [
            _composition_record(
                "2026-01-05", "A", "买入", 1,
                price=-5.0, type_name="?", score=None,
            ),
            _composition_record(
                "2026-01-05", "B", "卖出", True,
                price="12.0", score="bad",
            ),
            _composition_record(
                "2026-01-06", "A", "持有", 0,
                price=0.0, type_name=None, score=float("nan"),
            ),
            _composition_record(
                "2026-01-06", "B", "卖出", 0,
                price=float("nan"), score=float("inf"),
            ),
        ]
        _, _, series_for = _source_market()
        payload = av.analyse(
            signals, series_for, horizons=(1,), by_context=True
        )
        for bucket in payload["contexts"]["buckets"]:
            composition = bucket["composition"]
            self.assertEqual(list(composition), list(av.COMPOSITION_KEYS))
            self.assertIsNone(composition["buyable_ratio"])
            self.assertIsNone(composition["score_mean"])
            # 类型全是脏值 / 缺失 → 全部归 unknown。
            self.assertEqual(
                composition["types"]["unknown"], composition["rows"]
            )
            self.assertEqual(composition["types"]["etf_sector"], 0)
        text = "\n".join(av.render_text(payload))
        self.assertEqual(text.count("可买 n/a"), 2)
        self.assertEqual(text.count("分数 n/a"), 2)
        self.assertIn("类型 unknown 100%", text)
        # 脏值走 CLI + JSON 也不抛（null 可以正常序列化）。
        code, out, err = _run(
            ["--json", "--horizons", "1", "--by-context"],
            signals_loader=lambda since=None: signals,
            series_for_factory=lambda: series_for,
        )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        decoded = json.loads(out)
        self.assertIsNone(
            decoded["contexts"]["buckets"][0]["composition"]["buyable_ratio"]
        )

    def test_buyable_ratio_matches_hand_calculation(self):
        # 单标预算 1120 元、一手 100 股：10.00 / 11.20 买得起，
        # 11.21 / 20.00 买不起；价格脏值 / ≤0 / 缺失不进分母。
        composition = av.composition_of(
            [
                {"candidate_price": 10.0, "candidate_type": "etf_sector",
                 "candidate_score": 0.6},
                {"candidate_price": 11.2, "candidate_type": "etf_sector",
                 "candidate_score": 0.7},
                {"candidate_price": 11.21, "candidate_type": "stock",
                 "candidate_score": 0.5},
                {"candidate_price": 20.0, "candidate_type": "stock",
                 "candidate_score": 0.4},
                {"candidate_price": -1.0, "candidate_type": "etf_broad"},
                {"candidate_price": "12.0"},
                {},
                # 非 Mapping 的脏行整行跳过（不抛、也不进 rows）。
                "not-a-row",
            ]
        )
        self.assertEqual(composition["rows"], 7)
        # 分母 4（两个脏价格剔掉），买得起 2 → 50.0%。
        self.assertEqual(composition["buyable_ratio"], 50.0)
        self.assertEqual(
            composition["types"],
            {
                "etf_sector": 2,
                "etf_broad": 1,
                "etf_strategy": 0,
                "stock": 2,
                "unknown": 2,
            },
        )
        self.assertEqual(composition["score_mean"], 0.55)
        # 边界就压在一手成本等于预算的那一分钱上（整数分判定）。
        self.assertTrue(av._lot_affordable(11.2))
        self.assertFalse(av._lot_affordable(11.21))
        self.assertFalse(av._lot_affordable(0.0))
        self.assertEqual(av.COMPOSITION_BUDGET, 1120.0)

    def test_composition_text_folds_within_line_width(self):
        rows = []
        for context, total in ((1, 190), (0, 200)):
            for index in range(total):
                rows.append(
                    _composition_record(
                        "2026-01-05",
                        "A" if index % 2 == 0 else "B",
                        "买入" if index % 3 else "卖出",
                        context,
                        price=5.0 + index,
                        type_name=av.TYPE_ORDER[
                            index % len(av.TYPE_ORDER)
                        ],
                        score=0.5,
                    )
                )
        _, _, series_for = _source_market()
        payload = av.analyse(
            rows, series_for, horizons=(1,), by_context=True
        )
        lines = av.render_text(payload)
        self.assertIn(av.CONTEXT_COMPOSITION_TITLE, lines)
        for line in lines:
            self.assertLessEqual(_display_width(line), av.LINE_WIDTH)
        block = av._context_block(payload)
        self.assertLessEqual(
            max(_display_width(line) for line in block), av.LINE_WIDTH
        )
        # 五种类型都出现时一行放不下，分数折到缩进 2 列的续行。
        self.assertTrue(
            any(
                line.startswith("  分数 0.500")
                for line in block
            )
        )


class AnalysisValueCompositionJsonTest(unittest.TestCase):
    """``--json`` 里的键序：composition 在 bucket 内，contexts 仍是最后顶层键。"""

    def test_composition_key_order(self):
        signals = _composition_signals()
        _, _, series_for = _source_market()
        code, out, err = _run(
            ["--json", "--horizons", "1", "--by-type", "--by-context"],
            signals_loader=lambda since=None: signals,
            series_for_factory=lambda: series_for,
        )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(
            list(payload), list(av.PAYLOAD_KEYS) + ["types", "contexts"]
        )
        self.assertEqual(list(payload["contexts"]), list(av.CONTEXTS_KEYS))
        buckets = payload["contexts"]["buckets"]
        self.assertEqual(
            [bucket["context"] for bucket in buckets], ["给了", "没给"]
        )
        for bucket in buckets:
            self.assertEqual(list(bucket), list(av.CONTEXT_FULL_KEYS))
            self.assertEqual(
                list(bucket["composition"]), list(av.COMPOSITION_KEYS)
            )
            self.assertEqual(
                list(bucket["composition"]["types"]), list(av.TYPE_ORDER)
            )
        self.assertEqual(list(payload)[-1], "contexts")


# 两臂构成段（``CONTEXT_COMPOSITION_TITLE``）是 ``3db1eac`` 引进来的；这里要的是
# 「有 --by-context、但还没有构成段」的那一版，固定成 ``3db1eac`` 的父提交
# ``936076a``（--by-context / --by-type / 风控 / 档位 / 分数 IC 都已齐备）。
# **不能再用 HEAD**：``3db1eac`` 提交之后 HEAD 就等于当前模块，
# ``new.startswith(old)`` 退化成自己比自己、suffix 恒为空 —— 该用例曾经因此在
# HEAD 上恒红（'' 里找不到构成标题）。也不能用更早的 ``3691c70``：它缺
# --by-type / 分数 IC，flag-off 的逐字节对照会反过来红。
_COMPOSITION_BASELINE_REV = "936076a"


class AnalysisValueCompositionBaselineTest(unittest.TestCase):
    """不传 ``--by-context`` 时 rc / stdout / stderr 与引入构成段之前逐字节相同。"""

    @classmethod
    def setUpClass(cls):
        cls.head = _load_rev_module(
            _COMPOSITION_BASELINE_REV, "analysis_value_composition_head"
        )

    def _capture(self, module, argv, signals):
        _, _, series_for = _source_market()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = module.main(
                argv,
                signals_loader=lambda since=None: signals,
                series_for_factory=lambda: series_for,
            )
        return code, out.getvalue(), err.getvalue()

    def test_flag_off_matches_head_byte_for_byte(self):
        signals = _context_signals()
        # 与既有 CLI 对照测试同理：先热身，避免 import 顺序带来的 stderr 差异。
        self._capture(av, ["--horizons", "1", "--by-regime"], signals)
        for argv in (
            ["--horizons", "1"],
            ["--json", "--horizons", "1"],
            ["--horizons", "5", "--action", "卖出"],
            ["--json", "--horizons", "1", "--by-type", "--by-risk"],
            [
                "--horizons",
                "1",
                "--by-kind",
                "--stability",
                "--by-source",
                "--by-raw-action",
                "--by-regime",
            ],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(
                    _align_source_wording(self._capture(av, argv, signals)),
                    _align_source_wording(
                        self._capture(self.head, argv, signals)
                    ),
                )

    def test_one_arm_by_context_matches_head_byte_for_byte(self):
        # 只有一臂：原收益行与 HEAD 完全一致，构成段不出现。
        signals = [
            _composition_record("2026-01-05", "A", "买入", 1, price=10.0),
            _composition_record(
                "2026-01-06", "B", "卖出", None, price=20.0
            ),
        ]
        for argv in (
            ["--horizons", "1", "--by-context"],
            ["--json", "--horizons", "1", "--by-context"],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(
                    _align_source_wording(self._capture(av, argv, signals)),
                    _align_source_wording(
                        self._capture(self.head, argv, signals)
                    ),
                )

    def test_two_arms_text_is_head_output_plus_composition(self):
        # 两臂：既有行（收益行 / 计数行）一字不改，只在末尾追加构成段。
        signals = _composition_signals()
        argv = ["--horizons", "1", "--by-context"]
        old = self._capture(self.head, argv, signals)[1]
        new = self._capture(av, argv, signals)[1]
        self.assertTrue(new.startswith(old))
        suffix = new[len(old):]
        self.assertIn(av.CONTEXT_COMPOSITION_TITLE, suffix)
        self.assertIn("给了  3 行", suffix)
        self.assertIn("没给  2 行", suffix)


class AnalysisValueCompositionLoaderTest(unittest.TestCase):
    """``signals.candidate_price``：有列就随行读出、进构成；缺列时写 n/a。"""

    def _db(self, path, rows):
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE signals (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "stock_code TEXT, action TEXT, confidence REAL, mode TEXT, "
            "created_at TEXT, analysis_kind TEXT, decision_source TEXT, "
            "raw_action TEXT, reasoning TEXT, candidate_score REAL, "
            "candidate_type TEXT, candidate_price REAL, passed_risk INTEGER, "
            "reject_reason TEXT, market_context INTEGER)"
        )
        conn.executemany(
            "INSERT INTO signals (stock_code, action, confidence, mode, "
            "created_at, candidate_score, candidate_type, candidate_price, "
            "market_context) VALUES (?, ?, ?, 'real', ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
        conn.close()

    def _rows(self):
        return [
            ("000001", "买入", 0.8, "2026-01-05 09:00:00", 0.6,
             "etf_sector", 10.0, 1),
            ("000002", "卖出", 0.3, "2026-01-05 09:05:00", 0.4,
             "stock", 20.0, 0),
        ]

    def test_load_signals_reads_candidate_price_into_composition(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "signals.db"
            self._db(path, self._rows())
            loaded = av.load_signals(db_path=path)
        self.assertEqual(
            [raw["candidate_price"] for raw in loaded], [10.0, 20.0]
        )
        payload = av.analyse(
            loaded, lambda code: None, horizons=(1,), by_context=True
        )
        given, not_given = payload["contexts"]["buckets"]
        # 10.00 一手 1000 元 <= 1120 买得起；20.00 一手 2000 元买不起。
        self.assertEqual(given["composition"]["buyable_ratio"], 100.0)
        self.assertEqual(given["composition"]["score_mean"], 0.6)
        self.assertEqual(not_given["composition"]["buyable_ratio"], 0.0)
        self.assertEqual(not_given["composition"]["score_mean"], 0.4)

    def test_old_database_without_price_column_writes_na(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "signals.db"
            self._db(path, self._rows())
            conn = sqlite3.connect(path)
            conn.execute("ALTER TABLE signals DROP COLUMN candidate_price")
            conn.commit()
            conn.close()
            loaded = av.load_signals(db_path=path)
            self.assertNotIn("candidate_price", loaded[0])
        payload = av.analyse(
            loaded, lambda code: None, horizons=(1,), by_context=True
        )
        for bucket in payload["contexts"]["buckets"]:
            self.assertIsNone(bucket["composition"]["buyable_ratio"])
        text = "\n".join(av.render_text(payload))
        self.assertEqual(text.count("可买 n/a"), 2)
        # 类型 / 分数不受缺价格列影响。
        self.assertIn("类型 etf_sector 100%", text)
        self.assertIn("分数 0.600", text)


# ---------------------------------------------------------------------------
# 任务四：默认剔除「分析失败」占位行（--include-failures 可还原）
# ---------------------------------------------------------------------------

# 生产库 signals 里失败占位行的原样：action=持有 + confidence=0.0 + reasoning
# 以「分析异常」开头 + 固定的 reject_reason。它们不是决策，旧口径却把它们当
# 「持有 + 低置信度」记进每一张统计表（490 条 real 里 128 条）。
FAILURE_REASONING = "分析异常：TimeoutError: 模型调用超时"
FAILURE_REJECT = "分析失败，禁止作为交易建议"

# 引入过滤之前的模块：`git show HEAD:`；HEAD 已经带 FAILURE_PREFIX（本功能提交
# 之后）就退回固定基线 2c04841 —— 否则 --include-failures 的逐字节对照会退化成
# 「自己比自己」。两个版本都取不到（浅克隆）时 _load_rev_module 会 SkipTest。
_FAILURE_BASELINE_REV = "2c04841"


def _load_pre_failure_module():
    """载入**还没有**失败行过滤的那一版 analysis_value.py（逐字节对照用）。"""

    module = _load_rev_module("HEAD", "analysis_value_pre_failure_head")
    if hasattr(module, "FAILURE_PREFIX"):
        module = _load_rev_module(
            _FAILURE_BASELINE_REV, "analysis_value_pre_failure_base"
        )
    return module


def _failure_record(
    day, code, action="持有", confidence=0.0, reasoning=FAILURE_REASONING
):
    """生产库口径的「分析失败」占位行。"""

    record = _record(day, code, action, confidence)
    record["reasoning"] = reasoning
    record["reject_reason"] = FAILURE_REJECT
    return record


def _failure_signals():
    """5 行：2 条失败占位行夹在中间 + 3 条真决策（买入 / 卖出 / 持有）。"""

    return [
        _failure_record("2026-01-05", "A"),
        _record("2026-01-05", "A", "买入", 0.8),
        _failure_record("2026-01-06", "B"),
        _record("2026-01-06", "B", "卖出", 0.4),
        _record("2026-01-07", "A", "持有", 0.55),
    ]


def _bucket_sum(block):
    """一个分组块里各桶 ``n`` 之和（``n`` 是信号行数，应恒等于 ``rows``）。"""

    return sum(int(bucket.get("n") or 0) for bucket in block["buckets"])


class AnalysisValueFailureRowTest(unittest.TestCase):
    """失败行的判定与拆分：只看 ``reasoning``，脏输入一律不抛异常。"""

    def test_constants_and_flag_wiring(self):
        self.assertEqual(av.FAILURE_PREFIX, "分析异常")
        self.assertEqual(av.PAYLOAD_FAILURES_KEY, "failures")
        self.assertEqual(
            av.FAILURE_FILTER_LINE.format(128),
            "已排除分析失败 128 行（--include-failures 可还原）",
        )
        parser = av.build_parser()
        self.assertFalse(parser.parse_args([]).include_failures)
        self.assertTrue(
            parser.parse_args(["--include-failures"]).include_failures
        )

    def test_is_failure_row_accepts_production_shape(self):
        row = _failure_record("2026-01-05", "A")
        self.assertEqual(row["action"], "持有")
        self.assertEqual(row["confidence"], 0.0)
        self.assertEqual(row["reject_reason"], FAILURE_REJECT)
        self.assertTrue(av.is_failure_row(row))

    def test_is_failure_row_true_with_leading_whitespace(self):
        for reasoning in (
            "分析异常",
            "分析异常：TimeoutError",
            "分析异常: 模型返回空",
            "  分析异常：x",
            "\n\t 分析异常：x",
            "\u3000分析异常（全角空格开头）",
        ):
            with self.subTest(reasoning=reasoning):
                self.assertTrue(av.is_failure_row({"reasoning": reasoning}))

    def test_is_failure_row_false_for_non_mapping(self):
        for row in (None, 0, 1.5, True, [], ["分析异常"], object(),
                    "分析异常：x", b"\xe5\x88\x86"):
            with self.subTest(row=row):
                self.assertFalse(av.is_failure_row(row))

    def test_is_failure_row_false_for_bad_reasoning(self):
        for row in (
            {},
            {"reasoning": None},
            {"reasoning": 0},
            {"reasoning": b"analysis failed"},
            {"reasoning": ["分析异常"]},
            {"reasoning": ""},
            {"reasoning": "   "},
            {"reasoning": "\n\t"},
            {"reasoning": "此前分析异常"},
            {"reasoning": "【分析异常】"},
            {"reasoning": "分析 异常"},
            {"reasoning": "分析正常，未发现异常"},
            {"confidence": 0.0, "action": "持有", "reasoning": None},
            {"confidence": 0.0, "action": "持有",
             "reject_reason": FAILURE_REJECT},
        ):
            with self.subTest(row=row):
                self.assertFalse(av.is_failure_row(row))

    def test_is_failure_row_ignores_confidence(self):
        # 正常给分正好 0 不能误伤；反过来失败行也不靠 confidence 判。
        self.assertFalse(
            av.is_failure_row(_record("2026-01-05", "A", "持有", 0.0))
        )
        self.assertFalse(
            av.is_failure_row(
                {
                    "action": "持有",
                    "confidence": 0.0,
                    "reasoning": "量化评分 0.00，趋势向下，暂不参与",
                }
            )
        )
        self.assertTrue(
            av.is_failure_row({"reasoning": "分析异常：x", "confidence": 0.83})
        )

    def test_split_failures_keeps_order_and_identity(self):
        signals = _failure_signals()
        kept, failures = av.split_failures(signals)
        self.assertEqual([row["stock_code"] for row in kept], ["A", "B", "A"])
        self.assertEqual(
            [row["action"] for row in kept], ["买入", "卖出", "持有"]
        )
        self.assertEqual(
            [row["stock_code"] for row in failures], ["A", "B"]
        )
        # 原顺序 + 同一个对象（不复制、不重排）。
        self.assertIs(failures[0], signals[0])
        self.assertIs(failures[1], signals[2])
        self.assertIs(kept[0], signals[1])
        self.assertIs(kept[1], signals[3])
        self.assertIs(kept[2], signals[4])

    def test_split_failures_puts_non_mapping_in_kept(self):
        failure = _failure_record("2026-01-05", "A")
        rows = [
            None,
            failure,
            42,
            {"reasoning": "量化评分 0.8"},
            "分析异常：字符串不是行",
        ]
        kept, failures = av.split_failures(rows)
        self.assertEqual(len(kept), 4)
        self.assertEqual(failures, [failure])
        self.assertIs(failures[0], failure)
        self.assertEqual(kept[0], None)
        self.assertEqual(kept[1], 42)
        self.assertEqual(kept[2], {"reasoning": "量化评分 0.8"})
        self.assertEqual(kept[3], "分析异常：字符串不是行")

    def test_split_failures_handles_empty_and_lazy_inputs(self):
        for rows in (None, (), [], iter(())):
            with self.subTest(rows=rows):
                self.assertEqual(av.split_failures(rows), ([], []))
        kept, failures = av.split_failures(iter(_failure_signals()))
        self.assertEqual([row["action"] for row in kept], ["买入", "卖出", "持有"])
        self.assertEqual(len(failures), 2)

    def test_split_failures_counts_match_is_failure_row(self):
        rows = _failure_signals() + [None, 7]
        kept, failures = av.split_failures(rows)
        self.assertEqual(
            len(failures), sum(1 for row in rows if av.is_failure_row(row))
        )
        self.assertEqual(len(kept), len(rows) - len(failures))


class AnalysisValueFailureCliTest(unittest.TestCase):
    """默认剔除 + 提示行 / ``failures`` 键；``--include-failures`` 回到旧口径。"""

    def setUp(self):
        _, _, self.series_for = _source_market()

    def _capture(self, argv, signals, module=av):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = module.main(
                argv,
                signals_loader=lambda since=None: signals,
                series_for_factory=lambda: self.series_for,
            )
        return code, out.getvalue(), err.getvalue()

    def _json(self, argv, signals, module=av):
        code, out, err = self._capture(argv, signals, module)
        self.assertEqual((code, err), (0, ""))
        return json.loads(out, object_pairs_hook=OrderedDict)

    def test_default_text_notes_excluded_rows_before_first_table(self):
        code, out, err = self._capture(["--horizons", "1"], _failure_signals())
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("analysis_value"))
        self.assertIn("信号=3", lines[0])
        self.assertIn("信号日=3", lines[0])
        self.assertEqual(lines[1], av.FAILURE_FILTER_LINE.format(2))
        self.assertEqual(lines[1], "已排除分析失败 2 行（--include-failures 可还原）")
        self.assertTrue(lines[2].startswith("基准"))
        self.assertEqual(lines[3], "=" * 88)
        # 提示行不会把表格顶出线宽（数字位数变了也一样）。
        for count in (1, 2, 128, 490):
            with self.subTest(count=count):
                self.assertLessEqual(
                    _display_width(av.FAILURE_FILTER_LINE.format(count)), 100
                )

    def test_default_json_drops_rows_and_appends_failures_key(self):
        payload = self._json(
            ["--json", "--horizons", "1", "--by-type", "--by-context"],
            _failure_signals(),
        )
        self.assertEqual(
            list(payload),
            list(av.PAYLOAD_KEYS) + ["types", "contexts", "failures"],
        )
        self.assertEqual(payload["rows"], 3)
        self.assertEqual(payload["failures"], 2)
        self.assertEqual(payload["error"], None)
        # 失败行不再冒充「持有 + 低置信度」。
        tiers = {row["action"]: row for row in payload["horizons"][0]["tiers"]}
        self.assertEqual(tiers["持有"]["n"], 0)
        buckets = {
            row["bucket"]: row for row in payload["horizons"][0]["buckets"]
        }
        self.assertEqual(buckets["<0.50"]["n"], 1)

    def test_include_failures_restores_low_confidence_and_hold_counts(self):
        payload = self._json(
            ["--json", "--horizons", "1", "--include-failures"],
            _failure_signals(),
        )
        self.assertEqual(list(payload), list(av.PAYLOAD_KEYS))
        self.assertNotIn("failures", payload)
        self.assertEqual(payload["rows"], 5)
        tiers = {row["action"]: row for row in payload["horizons"][0]["tiers"]}
        self.assertEqual(tiers["持有"]["n"], 2)
        buckets = {
            row["bucket"]: row for row in payload["horizons"][0]["buckets"]
        }
        self.assertEqual(buckets["<0.50"]["n"], 3)

    def test_note_follows_action_line(self):
        code, out, err = self._capture(
            ["--horizons", "1", "--action", "卖出"], _failure_signals()
        )
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertEqual(lines[1], av.ACTION_FILTER_LINE.format("卖出"))
        self.assertEqual(lines[2], av.FAILURE_FILTER_LINE.format(2))
        self.assertTrue(lines[3].startswith("基准"))

    def test_reported_count_is_independent_of_action_filter(self):
        # 计数在 --action 之前取：报的是「库里剔掉了多少行」。
        payload = self._json(
            ["--json", "--horizons", "1", "--action", "卖出"],
            _failure_signals(),
        )
        self.assertEqual(payload["rows"], 1)
        self.assertEqual(payload["failures"], 2)
        self.assertEqual(list(payload)[-2:], ["action", "failures"])

    def test_all_failure_rows_hit_empty_path_with_note(self):
        signals = [
            _failure_record("2026-01-05", "A"),
            _failure_record("2026-01-06", "B"),
        ]
        code, out, err = self._capture(["--horizons", "1"], signals)
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertIn("信号=0", lines[0])
        self.assertEqual(lines[1], av.FAILURE_FILTER_LINE.format(2))
        self.assertIn("没有可分析的信号", out)
        # --json 的空库分支照旧往 stderr 写一句提示（既有行为，未改动）。
        code, out, err = self._capture(["--json", "--horizons", "1"], signals)
        self.assertEqual(code, 0)
        self.assertIn("没有可分析的信号", err)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(list(payload), list(av.PAYLOAD_KEYS) + ["failures"])
        self.assertEqual(payload["rows"], 0)
        self.assertEqual(payload["failures"], 2)

    def test_include_failures_is_byte_identical_to_old_module(self):
        signals = _failure_signals()
        old = _load_pre_failure_module()
        # 先热身：避免首次 import / 首次建缓存带来的 stderr 差异（既有 CLI
        # 对照测试也是这么做的）。
        self._capture(["--horizons", "1", "--include-failures"], signals)
        self._capture(["--horizons", "1"], signals, old)
        for argv in (
            ["--horizons", "1"],
            ["--json", "--horizons", "1"],
            ["--horizons", "5", "--action", "卖出"],
            ["--json", "--horizons", "1", "--by-type", "--by-risk"],
            [
                "--horizons",
                "1",
                "--by-kind",
                "--stability",
                "--by-source",
                "--by-raw-action",
            ],
            ["--horizons", "1", "--by-context"],
        ):
            with self.subTest(argv=argv):
                new = _align_source_wording(
                    self._capture(argv + ["--include-failures"], signals)
                )
                self.assertEqual(
                    new,
                    _align_source_wording(self._capture(argv, signals, old)),
                )
                self.assertEqual(new[0], 0)
        # 对照不是自欺：这两种口径下默认输出确实和旧版不同（错了 2 行 /
        # 多一个 failures 键）；--action 卖出 那一档两条失败行本来就会被动作
        # 过滤掉，默认与旧版相同是正确行为。
        for argv in (
            ["--horizons", "1"],
            ["--json", "--horizons", "1"],
        ):
            with self.subTest(contrast=argv):
                self.assertNotEqual(
                    self._capture(argv, signals),
                    self._capture(argv + ["--include-failures"], signals),
                )

    def test_include_failures_is_byte_identical_with_regime_block(self):
        signals = _failure_signals()
        old = _load_pre_failure_module()
        table = {
            "2026-01-05": "进攻",
            "2026-01-06": "中性",
            "2026-01-07": "防御",
        }
        argv = ["--json", "--horizons", "1", "--by-regime"]
        with _patch_regime(_regime_lookup_from(table)):
            new = self._capture(argv + ["--include-failures"], signals)
        with _patch_regime(_regime_lookup_from(table)):
            previous = self._capture(argv, signals, old)
        self.assertEqual(new, previous)
        payload = json.loads(new[1], object_pairs_hook=OrderedDict)
        self.assertEqual(_bucket_sum(payload["regimes"]), 5)

    def test_include_failures_has_no_note_in_text(self):
        code, out, err = self._capture(
            ["--horizons", "1", "--include-failures"], _failure_signals()
        )
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("已排除分析失败", out)
        self.assertIn("信号=5", out.splitlines()[0])

    def test_clean_data_is_verbatim_legacy_output(self):
        # 一行失败都没有时默认输出必须与旧版逐字节一致（不打印提示、不落键），
        # 否则老库 / 干净库上所有既有黄金文本都会漂移。
        signals = [
            _record("2026-01-05", "A", "买入", 0.8),
            _record("2026-01-06", "B", "卖出", 0.4),
        ]
        old = _load_pre_failure_module()
        self._capture(["--horizons", "1"], signals)
        self._capture(["--horizons", "1"], signals, old)
        for argv in (["--horizons", "1"], ["--json", "--horizons", "1"]):
            with self.subTest(argv=argv):
                self.assertEqual(
                    self._capture(argv, signals),
                    self._capture(argv, signals, old),
                )
        payload = self._json(["--json", "--horizons", "1"], signals)
        self.assertNotIn("failures", payload)
        self.assertEqual(list(payload), list(av.PAYLOAD_KEYS))

    def test_every_group_and_stability_sees_filtered_rows(self):
        # 过滤发生在 main() 取数之后、统计之前：所有分组 / 稳定性只应看到 3 行。
        table = {
            "2026-01-05": "进攻",
            "2026-01-06": "中性",
            "2026-01-07": "防御",
        }
        argv = [
            "--json",
            "--horizons",
            "1",
            "--by-kind",
            "--stability",
            "--by-source",
            "--by-raw-action",
            "--by-regime",
            "--by-type",
            "--by-context",
        ]
        with _patch_regime(_regime_lookup_from(table)):
            payload = self._json(argv, _failure_signals())
        self.assertEqual(payload["rows"], 3)
        self.assertEqual(payload["failures"], 2)
        for key in (
            "kinds",
            "sources",
            "raw_actions",
            "regimes",
            "types",
            "contexts",
        ):
            with self.subTest(block=key):
                self.assertEqual(_bucket_sum(payload[key]), 3)
        self.assertEqual(payload["stability"]["overall"]["signals"], 3)
        # 失败行不会作为「持有」进任何一张动作分层表。
        for section in payload["horizons"]:
            tiers = {row["action"]: row["n"] for row in section["tiers"]}
            self.assertEqual(tiers["持有"], 0)

    def test_risk_report_uses_filtered_rows(self):
        signals = [
            _risk_record("2026-01-05", "A", "买入", 0.8, 1),
            _failure_record("2026-01-05", "B"),
            _risk_record("2026-01-06", "B", "卖出", 0.4, 0),
            _risk_record("2026-01-07", "A", "持有", 0.6, 1),
        ]
        payload = self._json(["--json", "--horizons", "1", "--by-risk"], signals)
        self.assertEqual(payload["rows"], 3)
        self.assertEqual(payload["failures"], 1)
        self.assertEqual(_bucket_sum(payload["risks"]), 3)
        payload = self._json(
            ["--json", "--horizons", "1", "--by-risk", "--include-failures"],
            signals,
        )
        self.assertEqual(payload["rows"], 4)
        self.assertEqual(_bucket_sum(payload["risks"]), 4)


class AnalysisValueFailureLoaderTest(unittest.TestCase):
    """真 SQLite：``reasoning`` 随行读出，失败行在 ``main()`` 里被剔掉。"""

    def _db(self, path, rows):
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE signals (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "stock_code TEXT, action TEXT, confidence REAL, mode TEXT, "
            "created_at TEXT, reasoning TEXT, reject_reason TEXT)"
        )
        conn.executemany(
            "INSERT INTO signals (stock_code, action, confidence, mode, "
            "created_at, reasoning, reject_reason) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
        conn.close()

    def _rows(self):
        return [
            ("A", "买入", 0.8, "real", "2026-01-05 09:30:00",
             "量化评分 0.80", None),
            ("B", "持有", 0.0, "real", "2026-01-05 09:31:00",
             "分析异常：TimeoutError", FAILURE_REJECT),
            ("B", "卖出", 0.4, "real", "2026-01-06 09:30:00",
             "量化评分 0.40", None),
            ("A", "持有", 0.55, "real", "2026-01-06 09:31:00",
             "  \n分析异常：ContextWindowExceeded", FAILURE_REJECT),
            ("C", "买入", 0.9, "backtest", "2026-01-06 09:32:00",
             "量化评分 0.90", None),
        ]

    def _capture(self, argv, module=av):
        _, _, series_for = _source_market()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = module.main(argv, series_for_factory=lambda: series_for)
        return code, out.getvalue(), err.getvalue()

    def test_loader_keeps_reasoning_and_main_drops_failures(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "signals.db"
            self._db(path, self._rows())
            loaded = av.load_signals(db_path=path)
            self.assertEqual(len(loaded), 4)  # backtest 行本来就进不来
            self.assertEqual(
                loaded[1]["reasoning"], "分析异常：TimeoutError"
            )
            with mock.patch("backend.storage.DB_PATH", path):
                code, out, err = self._capture(
                    ["--json", "--horizons", "1"]
                )
                self.assertEqual((code, err), (0, ""))
                payload = json.loads(out, object_pairs_hook=OrderedDict)
                self.assertEqual(
                    list(payload), list(av.PAYLOAD_KEYS) + ["failures"]
                )
                self.assertEqual(payload["rows"], 2)
                self.assertEqual(payload["failures"], 2)
                # 前置空白 / 换行的那条失败行（真库原样落库的样子）也被剔掉。
                code, out, err = self._capture(["--horizons", "1"])
            self.assertEqual((code, err), (0, ""))
            lines = out.splitlines()
            self.assertEqual(lines[1], av.FAILURE_FILTER_LINE.format(2))
            self.assertIn("信号=2", lines[0])

    def test_include_failures_is_byte_identical_through_real_database(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "signals.db"
            self._db(path, self._rows())
            old = _load_pre_failure_module()
            argv = ["--json", "--horizons", "1", "--by-type"]
            # 热身：首次读库 / 首次 import 可能各写一次 stderr。
            with mock.patch("backend.storage.DB_PATH", path):
                self._capture(argv + ["--include-failures"])
            with mock.patch("backend.storage.DB_PATH", path):
                self._capture(argv, old)
            with mock.patch("backend.storage.DB_PATH", path):
                new = self._capture(argv + ["--include-failures"])
            with mock.patch("backend.storage.DB_PATH", path):
                previous = self._capture(argv, old)
            self.assertEqual(new, previous)
            payload = json.loads(new[1], object_pairs_hook=OrderedDict)
            self.assertEqual(payload["rows"], 4)
            self.assertNotIn("failures", payload)

    def test_old_database_without_reasoning_column_has_no_failures(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "signals.db"
            self._db(path, self._rows())
            conn = sqlite3.connect(path)
            conn.execute("ALTER TABLE signals DROP COLUMN reasoning")
            conn.commit()
            conn.close()
            loaded = av.load_signals(db_path=path)
            self.assertNotIn("reasoning", loaded[0])
            with mock.patch("backend.storage.DB_PATH", path):
                code, out, err = self._capture(
                    ["--json", "--horizons", "1"]
                )
                self.assertEqual((code, err), (0, ""))
                payload = json.loads(out, object_pairs_hook=OrderedDict)
                self.assertEqual(list(payload), list(av.PAYLOAD_KEYS))
                self.assertEqual(payload["rows"], 4)
                # 缺 reasoning 列：没有可判的失败行，默认输出与旧版一致。
                code, out, err = self._capture(["--horizons", "1"])
            self.assertEqual((code, err), (0, ""))
            self.assertNotIn("已排除分析失败", out)


# ---------------------------------------------------------------------------
# 按月切分横截面 IC（monthly_ic / --by-month）
# ---------------------------------------------------------------------------


def _monthly_ic_item(day, code, ret, confidence=0.5, action="持有", score=None):
    item = {
        "day": day,
        "code": code,
        "ret": ret,
        "confidence": confidence,
        "action": action,
    }
    if score is not None:
        item["score"] = score
    return item


def _monthly_day_items(day, *, base=0.0):
    """一天 5 条：置信度/分数/动作序数都与收益同向，IC 应为 +1。"""
    actions = ("卖出", "卖出", "持有", "买入", "买入")
    return [
        _monthly_ic_item(
            day,
            code,
            base + index * 0.01,
            confidence=0.1 + index * 0.2,
            action=actions[index],
            score=0.1 + index * 0.1,
        )
        for index, code in enumerate(("A", "B", "C", "D", "E"))
    ]


def _monthly_market():
    """跨 1/2 月的日线；1 月两个信号日、2 月一个，horizon=1 都有收益。"""
    days = ["2026-01-29", "2026-01-30", "2026-02-02", "2026-02-03"]
    frames = {}
    for code, step in zip(
        ("A", "B", "C", "D", "E"), (2.0, 4.0, 6.0, 8.0, 10.0)
    ):
        frames[code] = _series(
            days, [100.0 + step * index for index in range(len(days))]
        )
    frames["IDX000300"] = _series(days, [100.0, 100.5, 101.0, 101.5])
    return days, frames, lambda code: frames.get(code)


def _monthly_signals(*, all_buy=False):
    actions = (
        ("买入",) * 5
        if all_buy
        else ("买入", "买入", "持有", "卖出", "卖出")
    )
    rows = []
    for day in ("2026-01-29", "2026-01-30", "2026-02-02"):
        for index, code in enumerate(("A", "B", "C", "D", "E")):
            rows.append(
                {
                    "day": day,
                    "stock_code": code,
                    "action": actions[index],
                    "confidence": 0.9 - index * 0.2,
                    "candidate_score": 0.1 + index * 0.1,
                }
            )
    return rows


class AnalysisValueMonthlyIcTest(unittest.TestCase):
    """``monthly_ic`` 与 ``--by-month``：分月、保空月、脏 day、默认不变。"""

    # 基线模块只在需要它的那一个用例里加载：容器里没有 git，如果在
    # setUpClass 里加载，整组 12 个用例都会被 SkipTest 吞掉，等于新代码
    # 在容器全量里完全没有被测过。

    def _capture(self, argv, signals, module=av):
        _, _, series_for = _monthly_market()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = module.main(
                argv,
                signals_loader=lambda since=None: signals,
                series_for_factory=lambda: series_for,
            )
        return code, out.getvalue(), err.getvalue()

    def _json(self, argv, signals):
        code, out, err = self._capture(argv, signals)
        self.assertEqual((code, err), (0, ""))
        return json.loads(out, object_pairs_hook=OrderedDict)

    def test_groups_by_month_and_matches_cross_section_ic(self):
        jan = _monthly_day_items("2026-01-05")
        feb = _monthly_day_items("2026-02-03", base=0.05)
        result = av.monthly_ic(jan + feb)
        self.assertEqual(
            [entry["month"] for entry in result["months"]],
            ["2026-01", "2026-02"],
        )
        for entry, group in zip(result["months"], (jan, feb)):
            self.assertEqual(entry["sections"], 1)
            expected = av.cross_section_ic(group)
            for key in av.MONTHLY_METRIC_KEYS:
                self.assertEqual(entry["metrics"][key], expected[key])

    def test_months_are_sorted_ascending(self):
        items = (
            _monthly_day_items("2026-07-01")
            + _monthly_day_items("2026-05-01")
            + _monthly_day_items("2026-06-01")
        )
        result = av.monthly_ic(items)
        self.assertEqual(
            [entry["month"] for entry in result["months"]],
            ["2026-05", "2026-06", "2026-07"],
        )

    def test_month_without_valid_section_is_kept(self):
        items = _monthly_day_items("2026-06-05") + _monthly_day_items(
            "2026-07-01"
        )[:2]
        result = av.monthly_ic(items)
        self.assertEqual(
            [entry["month"] for entry in result["months"]],
            ["2026-06", "2026-07"],
        )
        july = result["months"][1]
        self.assertEqual(july["sections"], 0)
        for key in av.MONTHLY_METRIC_KEYS:
            self.assertEqual(
                july["metrics"][key],
                {"n": 0, "mean": None, "median": None, "positive": 0},
            )

    def test_empty_input_returns_no_months(self):
        expected = {"months": [], "note": av.MONTHLY_NOTE}
        self.assertEqual(av.monthly_ic([]), expected)
        self.assertEqual(av.monthly_ic(iter(())), expected)

    def test_single_month_single_day(self):
        result = av.monthly_ic(_monthly_day_items("2026-06-05"))
        self.assertEqual(len(result["months"]), 1)
        entry = result["months"][0]
        self.assertEqual((entry["month"], entry["sections"]), ("2026-06", 1))
        self.assertEqual(entry["metrics"]["confidence"]["n"], 1)
        self.assertEqual(entry["metrics"]["confidence"]["mean"], 1.0)
        self.assertEqual(entry["metrics"]["score"]["mean"], 1.0)

    def test_dirty_days_go_to_unknown_month(self):
        items = list(_monthly_day_items("2026-06-05"))
        dirty_days = [None] * 5 + [
            20260605,
            "2026/06/05",
            "2026-13-05",
            "2026-00-05",
        ]
        for index, day in enumerate(dirty_days):
            items.append(
                _monthly_ic_item(
                    day,
                    f"X{index}",
                    0.01 * index,
                    confidence=0.1 + 0.05 * index,
                    action=("卖出", "持有", "买入")[index % 3],
                    score=0.1 + 0.05 * index,
                )
            )
        items.append("not-a-mapping")
        result = av.monthly_ic(items)
        self.assertEqual(
            [entry["month"] for entry in result["months"]],
            ["2026-06", "unknown"],
        )
        unknown = result["months"][-1]
        self.assertEqual(unknown["sections"], 1)
        self.assertEqual(unknown["metrics"]["confidence"]["n"], 1)
        self.assertEqual(unknown["metrics"]["confidence"]["mean"], 1.0)
        self.assertNotIn(
            "2026-13", [entry["month"] for entry in result["months"]]
        )

    def test_metric_keys_selects_and_orders_metrics(self):
        items = _monthly_day_items("2026-06-05")
        selected = av.monthly_ic(items, metric_keys=("confidence",))
        self.assertEqual(
            list(selected["months"][0]["metrics"]), ["confidence"]
        )
        self.assertEqual(
            selected["months"][0]["metrics"]["confidence"]["mean"], 1.0
        )
        unknown = av.monthly_ic(items, metric_keys=("bogus",))
        self.assertEqual(
            unknown["months"][0]["metrics"]["bogus"],
            {"n": 0, "mean": None, "median": None, "positive": 0},
        )
        as_string = av.monthly_ic(items, metric_keys="score")
        self.assertEqual(list(as_string["months"][0]["metrics"]), ["score"])

    def test_by_month_appends_text_block(self):
        code, out, err = self._capture(
            ["--horizons", "1", "--by-month"], _monthly_signals()
        )
        self.assertEqual((code, err), (0, ""))
        self.assertIn(av.MONTHLY_TITLE, out)
        lines = out.splitlines()
        start = lines.index(av.MONTHLY_TITLE)
        month_lines = [
            line
            for line in lines[start + 1 :]
            if line.startswith(("2026-", "unknown"))
        ]
        self.assertEqual(len(month_lines), 2)
        self.assertIn("2026-01", month_lines[0])
        self.assertIn("截面 2", month_lines[0])
        self.assertIn("分数", month_lines[0])
        self.assertIn("置信度", month_lines[0])
        self.assertIn("2026-02", month_lines[1])
        self.assertIn("截面 1", month_lines[1])
        for line in lines:
            self.assertLessEqual(_display_width(line), av.LINE_WIDTH)

        payload = av.analyse(
            _monthly_signals(),
            _monthly_market()[2],
            horizons=(1,),
            by_month=True,
        )
        raw_month_lines = [
            line
            for line in av.render_text(payload)
            if line.startswith(("2026-", "unknown"))
        ]
        self.assertTrue(raw_month_lines)
        for line in raw_month_lines:
            self.assertLessEqual(_display_width(line), av.LINE_WIDTH)

    def test_json_months_is_last_key_and_shape(self):
        payload = self._json(
            ["--json", "--horizons", "1", "--by-month"], _monthly_signals()
        )
        self.assertEqual(list(payload)[-1], "months")
        self.assertEqual(len(payload["months"]), 1)
        block = payload["months"][0]
        self.assertEqual(list(block), ["horizon", "months", "note"])
        self.assertEqual((block["horizon"], block["note"]), (1, av.MONTHLY_NOTE))
        months = block["months"]
        self.assertEqual(
            [entry["month"] for entry in months], ["2026-01", "2026-02"]
        )
        self.assertEqual([entry["sections"] for entry in months], [2, 1])
        self.assertEqual(list(months[0]), ["month", "sections", "metrics"])
        self.assertEqual(
            list(months[0]["metrics"]), ["score", "confidence", "action"]
        )

    def test_months_stays_last_after_failures_and_action(self):
        signals = _monthly_signals(all_buy=True)
        signals.insert(0, _failure_record("2026-01-29", "F"))
        payload = self._json(
            [
                "--json",
                "--horizons",
                "1",
                "--by-month",
                "--by-context",
                "--action",
                "买入",
            ],
            signals,
        )
        keys = list(payload)
        self.assertEqual(keys[-1], "months")
        self.assertEqual(keys[-2], "failures")
        self.assertEqual(payload["action"], "买入")
        self.assertIn("contexts", payload)
        months = payload["months"][0]["months"]
        self.assertEqual([entry["sections"] for entry in months], [2, 1])

    def test_default_output_matches_baseline_module(self):
        signals = _monthly_signals()
        for argv in (["--horizons", "1"], ["--json", "--horizons", "1"]):
            with self.subTest(argv=argv):
                old = self._capture(argv, signals, _load_head_module())
                new = self._capture(argv, signals)
                self.assertEqual(_strip_score_ic(new), _strip_score_ic(old))

    def test_flag_defaults_off_and_analyse_omits_months(self):
        parser = av.build_parser()
        self.assertFalse(parser.parse_args([]).by_month)
        self.assertTrue(parser.parse_args(["--by-month"]).by_month)
        payload = av.analyse(
            _monthly_signals(), _monthly_market()[2], horizons=(1,)
        )
        self.assertNotIn("months", payload)


# ---------------------------------------------------------------------------
# --bench pool：同日候选池等权基准
# ---------------------------------------------------------------------------

# 引入 --bench 之前的那一版（固定 revision；用 HEAD 会变成新模块比自己）。
_POOL_BENCH_BASELINE_REV = "cdad0cf"

_POOL_BENCH_CALENDAR = (
    "2026-01-05",
    "2026-01-06",
    "2026-01-07",
    "2026-01-08",
    "2026-01-09",
    "2026-01-12",
)
_POOL_BENCH_DAY = "2026-01-05"
# day 之后第 3 个交易日：index 0 + 3 = calendar[3]。
_POOL_BENCH_EXIT_3 = "2026-01-08"


def _load_pool_bench_module():
    """``--bench`` 落地前的那一版 analysis_value.py（固定 ``cdad0cf``）。"""
    return _load_rev_module(
        _POOL_BENCH_BASELINE_REV, "analysis_value_pool_bench_base"
    )


def _pool_bench_series(returns, day=_POOL_BENCH_DAY, exit_day=_POOL_BENCH_EXIT_3):
    """``code -> {day: 100, exit_day: 100*(1+r)}``；``returns`` 是小数收益率。"""
    return {
        f"S{index}": {day: 100.0, exit_day: 100.0 * (1.0 + rate)}
        for index, rate in enumerate(returns)
    }


def _pool_bench_document(day, codes, **extra):
    """一份筛选文档：``{"date": day, "candidates": [{"code": ...}]}``。"""
    document = {"date": day, "candidates": [{"code": code} for code in codes]}
    document.update(extra)
    return document


def _pool_bench_market():
    """``series_for`` 夹具：5 只票 + 指数（FFF 故意没有行情）。"""
    dates = list(_POOL_BENCH_CALENDAR)
    closes = {
        "AAA": [100.0, 100.0, 100.0, 100.0, 100.0, 105.0],
        "BBB": [100.0, 100.0, 100.0, 100.0, 100.0, 102.0],
        "CCC": [100.0, 100.0, 100.0, 100.0, 100.0, 101.0],
        "DDD": [100.0, 100.0, 100.0, 100.0, 100.0, 99.0],
        "EEE": [100.0, 100.0, 100.0, 100.0, 100.0, 103.0],
        "IDX000300": [3000.0, 3000.0, 3000.0, 3000.0, 3000.0, 3003.0],
    }

    def series_for(code):
        if code not in closes:
            return None
        return _series(dates, closes[code])

    return series_for


def _pool_bench_flat_market():
    """3 日周期的市场：day1 / day2 两个信号日的收益都是 +1%。"""
    dates = list(_POOL_BENCH_CALENDAR)
    closes = [100.0, 100.0, 100.0, 101.0, 101.0, 101.0]

    def series_for(code):
        if code != "AAA":
            return None
        return _series(dates, closes)

    return series_for


def _pool_bench_signals():
    """5 条信号：4 条有行情、1 条（FFF）没有，覆盖买入 / 持有 / 卖出。"""
    return [
        _record(_POOL_BENCH_DAY, "AAA", "买入", 0.9),
        _record(_POOL_BENCH_DAY, "BBB", "买入", 0.8),
        _record(_POOL_BENCH_DAY, "CCC", "持有", 0.7),
        _record(_POOL_BENCH_DAY, "DDD", "卖出", 0.6),
        _record(_POOL_BENCH_DAY, "FFF", "买入", 0.5),
    ]


class AnalysisValuePoolBenchMathTest(unittest.TestCase):
    """``pool_returns`` 纯函数：等权、样本门槛、坏输入、百分数量纲。"""

    def test_constants_are_pinned(self):
        self.assertEqual(av.BENCH_CHOICES, ("index", "pool"))
        self.assertEqual((av.BENCH_INDEX, av.BENCH_POOL), ("index", "pool"))
        self.assertEqual(av.MIN_POOL_SIZE, 5)
        self.assertEqual(
            av.BENCH_POOL_LINE,
            "基准：同日候选池（等权，池子不足 5 只的日子不计）",
        )
        self.assertEqual(av.BENCH_INDEX_LINE, "基准：沪深300")

    def test_normalise_bench_and_label(self):
        for value, expected in (
            ("pool", "pool"),
            (" POOL ", "pool"),
            ("Pool", "pool"),
            ("index", "index"),
            ("", "index"),
            (None, "index"),
            (3, "index"),
        ):
            with self.subTest(value=value):
                self.assertEqual(av.normalise_bench(value), expected)
        self.assertEqual(av.bench_label("pool"), av.BENCH_POOL_LINE)
        self.assertEqual(av.bench_label("index"), av.BENCH_INDEX_LINE)

    def test_equal_weight_mean_is_percent(self):
        series = _pool_bench_series([0.01, 0.02, 0.03, 0.04, 0.05])
        document = _pool_bench_document(_POOL_BENCH_DAY, list(series))
        result = av.pool_returns(
            [document], series.get, list(_POOL_BENCH_CALENDAR), (3,)
        )
        # 百分数：1..5% 的等权均值是 3.0，不是 0.03。
        self.assertEqual(result, {_POOL_BENCH_DAY: {3: 3.0}})

    def test_mean_is_not_fraction(self):
        series = _pool_bench_series([0.04] * 6)
        document = _pool_bench_document(_POOL_BENCH_DAY, list(series))
        result = av.pool_returns(
            [document], series.get, list(_POOL_BENCH_CALENDAR), (3,)
        )
        self.assertEqual(result[_POOL_BENCH_DAY][3], 4.0)

    def test_below_min_pool_size_omits_day(self):
        series = _pool_bench_series([0.01, 0.02, 0.03])
        document = _pool_bench_document(_POOL_BENCH_DAY, list(series))
        result = av.pool_returns(
            [document], series.get, list(_POOL_BENCH_CALENDAR), (3,)
        )
        self.assertEqual(result, {})
        self.assertNotIn(_POOL_BENCH_DAY, result)

    def test_candidate_without_return_is_excluded_from_mean(self):
        series = _pool_bench_series([0.01, 0.02, 0.03, 0.04, 0.05, 0.06])
        # 第 6 只只有入场价、没有出场价：不进均值，且 5 只仍然够门槛。
        del series["S5"][_POOL_BENCH_EXIT_3]
        document = _pool_bench_document(_POOL_BENCH_DAY, list(series))
        result = av.pool_returns(
            [document], series.get, list(_POOL_BENCH_CALENDAR), (3,)
        )
        self.assertEqual(result[_POOL_BENCH_DAY][3], 3.0)

    def test_missing_returns_can_drop_below_threshold(self):
        series = _pool_bench_series([0.01, 0.02, 0.03, 0.04, 0.05])
        del series["S4"][_POOL_BENCH_EXIT_3]
        document = _pool_bench_document(_POOL_BENCH_DAY, list(series))
        result = av.pool_returns(
            [document], series.get, list(_POOL_BENCH_CALENDAR), (3,)
        )
        self.assertEqual(result, {})

    def test_bad_documents_are_skipped_without_raising(self):
        series = _pool_bench_series([0.01, 0.02, 0.03, 0.04, 0.05])
        documents = [
            None,
            "not-a-document",
            {},
            {"date": None, "candidates": [{"code": "S0"}]},
            # 缺 candidates：
            {"date": _POOL_BENCH_DAY},
            # candidates 不是列表：
            {"date": _POOL_BENCH_DAY, "candidates": "nope"},
            # 日期非法：
            {"date": "2026-13-01", "candidates": [{"code": "S0"}]},
            # 日期不在 calendar 里（定位不了出场日）：
            {"date": "2025-12-31", "candidates": [{"code": "S0"}]},
        ]
        result = av.pool_returns(
            documents, series.get, list(_POOL_BENCH_CALENDAR), (3,)
        )
        self.assertEqual(result, {})

    def test_garbage_arguments_return_empty_dict(self):
        self.assertEqual(av.pool_returns([], None, None, None), {})
        self.assertEqual(
            av.pool_returns(iter(()), None, list(_POOL_BENCH_CALENDAR), (3,)),
            {},
        )
        self.assertEqual(av.pool_returns(None, None, [], (3,)), {})
        # horizons 里的脏值被跳过；calendars 缺失时直接空结果。
        self.assertEqual(
            av.pool_returns([], None, list(_POOL_BENCH_CALENDAR), ("bad", 0)),
            {},
        )

    def test_document_needs_a_known_day(self):
        series = _pool_bench_series([0.01] * 5)
        codes = list(series)
        # trade_date 也能认。
        trade_date = _pool_bench_document("ignored", codes)
        trade_date.pop("date")
        trade_date["trade_date"] = _POOL_BENCH_DAY
        result = av.pool_returns(
            [trade_date], series.get, list(_POOL_BENCH_CALENDAR), (3,)
        )
        self.assertEqual(result[_POOL_BENCH_DAY][3], 1.0)

    def test_first_document_of_the_day_wins(self):
        first = _pool_bench_series([0.01, 0.02, 0.03, 0.04, 0.05])
        # 第二份文档换成另一批代码：如果它被采用，均值会是 10%。
        second = {
            f"T{index}": {"2026-01-05": 100.0, "2026-01-08": 110.0}
            for index in range(5)
        }
        documents = [
            _pool_bench_document(_POOL_BENCH_DAY, list(first)),
            _pool_bench_document(_POOL_BENCH_DAY, list(second)),
        ]
        merged = {**first, **second}
        result = av.pool_returns(
            documents, merged.get, list(_POOL_BENCH_CALENDAR), (3,)
        )
        self.assertEqual(result[_POOL_BENCH_DAY][3], 3.0)

    def test_first_document_without_candidates_blocks_the_day(self):
        series = _pool_bench_series([0.01, 0.02, 0.03, 0.04, 0.05])
        documents = [
            {"date": _POOL_BENCH_DAY, "candidates": None},
            _pool_bench_document(_POOL_BENCH_DAY, list(series)),
        ]
        result = av.pool_returns(
            documents, series.get, list(_POOL_BENCH_CALENDAR), (3,)
        )
        self.assertEqual(result, {})

    def test_exit_day_beyond_calendar_is_skipped(self):
        series = _pool_bench_series([0.01] * 5)
        document = _pool_bench_document(_POOL_BENCH_DAY, list(series))
        result = av.pool_returns(
            [document], series.get, list(_POOL_BENCH_CALENDAR), (20,)
        )
        self.assertEqual(result, {})

    def test_series_pair_shape_is_accepted(self):
        dates = list(_POOL_BENCH_CALENDAR)
        closes = [100.0, 100.0, 100.0, 101.0, 101.0, 101.0]

        def series_for(code):
            return _series(dates, closes)

        document = _pool_bench_document(
            _POOL_BENCH_DAY, [f"P{index}" for index in range(5)]
        )
        result = av.pool_returns(
            [document], series_for, dates, (3,)
        )
        self.assertEqual(result[_POOL_BENCH_DAY][3], 1.0)


class AnalysisValuePoolBenchCliTest(unittest.TestCase):
    """``--bench pool`` 的接线：analyse 注入、文本两行、JSON 键序、降级。"""

    def _pool_analyse(self, signals, pool_means, horizons=(5,)):
        return av.analyse(
            signals,
            _pool_bench_market(),
            horizons=horizons,
            bench=av.BENCH_POOL,
            pool_means=pool_means,
        )

    def test_excess_uses_pool_mean_and_keeps_ret(self):
        payload = self._pool_analyse(
            [_record(_POOL_BENCH_DAY, "AAA", "买入")],
            {_POOL_BENCH_DAY: {5: 2.0}},
        )
        section = payload["horizons"][0]
        # ret 还是原始收益 5%，excess = 5 - 2 = 3（pp）。
        buy = {row["action"]: row for row in section["tiers"]}["买入"]
        self.assertEqual((buy["n"], buy["mean"]), (1, 5.0))
        excess = {row["action"]: row for row in section["excess"]["rows"]}
        self.assertEqual((excess["买入"]["n"], excess["买入"]["mean"]), (1, 3.0))
        self.assertTrue(section["excess"]["available"])
        self.assertEqual(payload["pool_unmatched"], 0)
        self.assertEqual(payload["bench"], "pool")
        # 未配平原因拆分（out_of_range / no_pool）与取数集合都在 bench 之前，
        # bench 仍必须是最后一个键。
        self.assertEqual(
            list(payload)[-5:],
            [
                "pool_unmatched",
                "pool_out_of_range",
                "pool_no_pool",
                "bench_bars",
                "bench",
            ],
        )

    def test_unmatched_day_counts_once_per_signal(self):
        signals = [
            _record("2026-01-05", "AAA", "买入"),
            _record("2026-01-06", "AAA", "买入"),
        ]
        payload = av.analyse(
            signals,
            _pool_bench_flat_market(),
            horizons=(3,),
            bench=av.BENCH_POOL,
            pool_means={"2026-01-05": {3: 0.5}},
        )
        section = payload["horizons"][0]
        # 两条信号都算出了原始收益（观测 2 条），但只有 day1 配得上池子。
        self.assertEqual(section["observations"], 2)
        self.assertEqual(payload["rows"], 2)
        self.assertEqual(payload["pool_unmatched"], 1)
        excess = {row["action"]: row for row in section["excess"]["rows"]}
        self.assertEqual((excess["买入"]["n"], excess["买入"]["mean"]), (1, 0.5))
        buy = {row["action"]: row for row in section["tiers"]}["买入"]
        self.assertEqual((buy["n"], buy["mean"]), (2, 1.0))

    def test_text_has_bench_and_match_lines_before_index_line(self):
        payload = av.analyse(
            [
                _record("2026-01-05", "AAA", "买入"),
                _record("2026-01-06", "AAA", "买入"),
            ],
            _pool_bench_flat_market(),
            horizons=(3,),
            bench=av.BENCH_POOL,
            pool_means={"2026-01-05": {3: 0.5}},
        )
        lines = av.render_text(payload)
        self.assertEqual(lines[1], av.BENCH_POOL_LINE)
        self.assertEqual(lines[2], "池内基准取数：daily_bars_frozen")
        self.assertEqual(lines[3], "配平：1/2（池子缺失 1）")
        self.assertTrue(lines[4].startswith("基准 IDX000300："))
        self.assertIn("超额（相对 同日候选池，pp）", lines)

    def test_pool_unavailable_text_reason(self):
        payload = av.analyse(
            [_record(_POOL_BENCH_DAY, "AAA", "买入")],
            _pool_bench_market(),
            horizons=(5,),
            bench=av.BENCH_POOL,
            pool_means={},
        )
        section = payload["horizons"][0]
        self.assertFalse(section["excess"]["available"])
        self.assertEqual(payload["pool_unmatched"], 1)
        lines = av.render_text(payload)
        self.assertIn("超额（相对 同日候选池）：池子不可用，已跳过", lines)

    def test_analyse_default_bench_is_index(self):
        payload = av.analyse(
            [_record(_POOL_BENCH_DAY, "AAA", "买入")],
            _pool_bench_market(),
            horizons=(5,),
        )
        self.assertNotIn("bench", payload)
        self.assertNotIn("pool_unmatched", payload)
        self.assertEqual(list(payload), list(av.PAYLOAD_KEYS))

    def test_empty_payload_pool_keys_are_last(self):
        payload = av._empty_payload(
            None, av.DEFAULT_BENCHMARK, bench=av.BENCH_POOL
        )
        self.assertEqual(
            list(payload)[-5:],
            [
                "pool_unmatched",
                "pool_out_of_range",
                "pool_no_pool",
                "bench_bars",
                "bench",
            ],
        )
        self.assertEqual(payload["pool_unmatched"], 0)
        self.assertEqual(payload["pool_out_of_range"], 0)
        self.assertEqual(payload["pool_no_pool"], 0)
        self.assertEqual(payload["bench_bars"], av.BENCH_BARS_FROZEN)
        self.assertEqual(payload["bench"], "pool")
        index_payload = av._empty_payload(None, av.DEFAULT_BENCHMARK)
        self.assertEqual(list(index_payload), list(av.PAYLOAD_KEYS))

    def test_pool_means_for_degrades_when_index_missing(self):
        means = av.pool_means_for(
            lambda code: None, _pool_bench_signals(), (5,)
        )
        self.assertEqual(means, {})

    def test_pool_means_for_reads_screening_documents(self):
        from backend.scripts import recommendation_review

        series = _pool_bench_series([0.01, 0.02, 0.03, 0.04, 0.05])
        calendar = list(_POOL_BENCH_CALENDAR)
        index_closes = [3000.0] * len(calendar)

        def series_for(code):
            if code == av.DEFAULT_BENCHMARK:
                return _series(calendar, index_closes)
            return series.get(code)

        documents = [
            _pool_bench_document(_POOL_BENCH_DAY, list(series)),
        ]
        with mock.patch.object(
            recommendation_review, "load_documents", return_value=documents
        ) as loader:
            means = av.pool_means_for(
                series_for, _pool_bench_signals(), (3,)
            )
        self.assertEqual(means, {_POOL_BENCH_DAY: {3: 3.0}})
        self.assertEqual(loader.call_count, 1)
        self.assertEqual(
            loader.call_args.kwargs.get("start"), _POOL_BENCH_DAY
        )

    def _run_pool(self, argv, pool_means, signals=None):
        with mock.patch.object(av, "pool_means_for", return_value=pool_means):
            return _run(
                argv,
                signals_loader=lambda since=None: (
                    _pool_bench_signals() if signals is None else signals
                ),
                series_for_factory=_pool_bench_market,
            )

    def test_json_pool_bench_is_last_key(self):
        code, out, err = self._run_pool(
            ["--json", "--bench", "pool", "--horizons", "5"],
            {_POOL_BENCH_DAY: {5: 2.0}},
        )
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        self.assertEqual(list(payload)[-1], "bench")
        self.assertEqual(list(payload)[-2], "bench_bars")
        self.assertEqual(list(payload)[-5], "pool_unmatched")
        self.assertEqual(payload["bench"], "pool")
        self.assertEqual(payload["pool_unmatched"], 0)
        self.assertEqual(payload["pool_out_of_range"], 0)
        self.assertEqual(payload["pool_no_pool"], 0)
        section = payload["horizons"][0]
        excess = {row["action"]: row for row in section["excess"]["rows"]}
        # AAA +5 → 3pp，BBB +2 → 0pp，买入均值 1.5pp。
        self.assertEqual((excess["买入"]["n"], excess["买入"]["mean"]), (2, 1.5))

    def test_json_pool_unmatched_when_pool_empty(self):
        code, out, err = self._run_pool(
            ["--json", "--bench", "pool", "--horizons", "5"], {}
        )
        self.assertEqual(code, 0)
        self.assertIn("同日候选池取不到", err)
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        # 池子全空：5 条信号都配不上（FFF 没有 K 线也算，配平看的是池子）。
        self.assertEqual(payload["pool_unmatched"], 5)
        self.assertFalse(payload["horizons"][0]["excess"]["available"])

    def test_json_index_has_no_bench_key(self):
        for argv in (
            ["--json", "--horizons", "5"],
            ["--json", "--horizons", "5", "--bench", "index"],
        ):
            with self.subTest(argv=argv):
                code, out, err = _run(
                    argv,
                    signals_loader=lambda since=None: _pool_bench_signals(),
                    series_for_factory=_pool_bench_market,
                )
                self.assertEqual((code, err), (0, ""))
                payload = json.loads(out, object_pairs_hook=OrderedDict)
                self.assertNotIn("bench", payload)
                self.assertNotIn("pool_unmatched", payload)
                self.assertEqual(list(payload), list(av.PAYLOAD_KEYS))

    def test_text_index_mode_prints_no_pool_lines(self):
        code, out, err = _run(
            ["--horizons", "5", "--bench", "index"],
            signals_loader=lambda since=None: _pool_bench_signals(),
            series_for_factory=_pool_bench_market,
        )
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn(av.BENCH_INDEX_LINE, out)
        self.assertNotIn(av.BENCH_POOL_LINE, out)
        self.assertNotIn("配平：", out)

    def test_text_pool_cli_lines_are_ordered(self):
        code, out, err = self._run_pool(
            ["--bench", "pool", "--horizons", "5"],
            {_POOL_BENCH_DAY: {5: 2.0}},
        )
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        pool_at = lines.index(av.BENCH_POOL_LINE)
        index_at = next(
            position
            for position, line in enumerate(lines)
            if line.startswith("基准 IDX000300")
        )
        self.assertLess(pool_at, index_at)
        # 基准行之后紧跟取数注记，再是配平；全部配上时不写括号。
        self.assertEqual(lines[pool_at + 1], "池内基准取数：daily_bars_frozen")
        self.assertEqual(lines[pool_at + 2], "配平：5/5")

    def test_json_pool_keeps_bench_last_with_action_and_months(self):
        code, out, err = self._run_pool(
            [
                "--json",
                "--bench",
                "pool",
                "--horizons",
                "5",
                "--by-month",
                "--action",
                "买入",
            ],
            {_POOL_BENCH_DAY: {5: 2.0}},
        )
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out, object_pairs_hook=OrderedDict)
        keys = list(payload)
        self.assertEqual(keys[-1], "bench")
        self.assertEqual(keys[-2], "bench_bars")
        self.assertEqual(keys[-3], "pool_no_pool")
        self.assertEqual(keys[-4], "pool_out_of_range")
        self.assertEqual(keys[-5], "pool_unmatched")
        self.assertEqual(keys[-6], "months")
        self.assertEqual(keys[-7], "action")
        self.assertEqual(payload["action"], "买入")

    def test_cli_rejects_unknown_bench(self):
        code, out, err = _run(
            ["--bench", "nope"],
            signals_loader=lambda since=None: [],
            series_for_factory=_pool_bench_market,
        )
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("invalid choice", err)

    def test_parser_defaults_to_index(self):
        parser = av.build_parser()
        self.assertEqual(parser.parse_args([]).bench, "index")
        self.assertEqual(
            parser.parse_args(["--bench", "pool"]).bench, "pool"
        )
        self.assertEqual(parser.parse_args(["--bench", "index"]).bench, "index")


class AnalysisValuePoolBenchCompatTest(unittest.TestCase):
    """``--bench`` 落地前的旧模块（固定 ``cdad0cf``）与现在的 index 输出逐字节一致。"""

    @classmethod
    def setUpClass(cls):
        cls.old = _load_pool_bench_module()

    def _capture(self, module, argv):
        series_for = _pool_bench_market()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = module.main(
                argv,
                signals_loader=lambda since=None: _pool_bench_signals(),
                series_for_factory=lambda: series_for,
            )
        return code, out.getvalue(), err.getvalue()

    def test_index_mode_matches_pre_bench_module(self):
        for argv in (
            ["--horizons", "5"],
            ["--json", "--horizons", "5"],
            ["--horizons", "5", "--by-kind"],
            ["--horizons", "5", "--stability", "--by-source"],
            ["--json", "--horizons", "5", "--by-month", "--action", "买入"],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(
                    _align_source_wording(self._capture(av, argv)),
                    _align_source_wording(self._capture(self.old, argv)),
                )

    def test_explicit_index_flag_matches_old_default(self):
        argv = ["--json", "--horizons", "5", "--by-month"]
        self.assertEqual(
            self._capture(av, ["--bench", "index"] + argv),
            self._capture(self.old, argv),
        )

    def test_old_module_has_no_bench_argument(self):
        # 基线确实没有 --bench：这条保证上面的对照不是「新模块比自己」。
        self.assertFalse(hasattr(self.old, "BENCH_POOL"))
        code, _, err = self._capture(self.old, ["--bench", "pool"])
        self.assertEqual(code, 2)
        self.assertIn("unrecognized arguments: --bench", err)


# ---------------------------------------------------------------------------
# --bench pool：分组块的「池内超额」补充行
# ---------------------------------------------------------------------------

# "  池内超额 +1.76%（中位 +3.75，胜率 63.6%，n=11）"；逐周期的块
# （--by-source 等）不带周期前缀，多周期拼一行的块（--by-risk 等）带 "5 日"。
_POOL_EXCESS_TEXT_RE = re.compile(
    r"^  池内超额(?: (?P<horizon>\d+) 日)? "
    r"(?P<mean>[+-]\d+\.\d{2})%（中位 (?P<median>[+-]\d+\.\d{2})，"
    r"胜率 (?P<win_rate>\d+\.\d)%，n=(?P<n>\d+)）$"
)
_POOL_EXCESS_NA_RE = re.compile(r"^  池内超额(?: (?P<horizon>\d+) 日)? n/a$")


class AnalysisValuePoolBenchGroupExcessTest(unittest.TestCase):
    """``--bench pool`` 下六个分组块的「池内超额」补充行。

    分组行印的是裸收益（``summary``），``--bench pool`` 只换了主报表的基准；
    不补这一行，读者会以为分组行也做了池内对齐。补充行缩进两格，数值来自
    payload 的 ``pool_excess``（组内全部动作的池内超额汇总）。``--bench
    index``（默认）下既不落键也不出行，文本与 JSON 都要和旧版逐字节一致。
    """

    _FLAGS = (
        "--by-source",
        "--by-raw-action",
        "--by-regime",
        "--by-risk",
        "--by-type",
        "--by-context",
    )
    # block 键 -> 组名键
    _BLOCKS = (
        ("sources", "source"),
        ("raw_actions", "raw_action"),
        ("regimes", "regime"),
        ("risks", "risk"),
        ("types", "type"),
        ("contexts", "context"),
    )
    # 一行一个周期、补充行紧跟其后的块。
    _PER_HORIZON_BLOCKS = ("sources", "raw_actions", "regimes")
    # 多个周期拼成一行、补充行带「N 日」前缀的块。
    _PACKED_BLOCKS = ("risks", "types", "contexts")
    _REGIME_TABLE = {_POOL_BENCH_DAY: "进攻"}

    @classmethod
    def setUpClass(cls):
        cls.old = _load_pool_bench_module()

    # -- 夹具 ---------------------------------------------------------

    def _signals(self):
        """5 行信号：六个分组维度都有料；FFF 没有行情（有行、0 条观测）。"""

        def signal(code, action, confidence, **extra):
            record = _record(_POOL_BENCH_DAY, code, action, confidence)
            record.update(extra)
            return record

        return [
            signal(
                "AAA",
                "买入",
                0.9,
                decision_source="model",
                raw_action="买入",
                candidate_type="stock",
                passed_risk=1,
                market_context=1,
                candidate_price=10.0,
                candidate_score=0.66,
                created_at=_POOL_BENCH_DAY + " 09:30:00",
            ),
            signal(
                "BBB",
                "买入",
                0.8,
                decision_source="rule_upgrade",
                raw_action="持有",
                candidate_type="etf_sector",
                passed_risk=1,
                market_context=0,
                candidate_price=20.0,
                candidate_score=0.72,
                created_at=_POOL_BENCH_DAY + " 09:31:00",
            ),
            signal(
                "CCC",
                "持有",
                0.7,
                decision_source="rule_floor",
                raw_action="卖出",
                candidate_type="etf_broad",
                passed_risk=0,
                market_context=1,
                candidate_price=5.0,
                candidate_score=0.55,
                created_at=_POOL_BENCH_DAY + " 09:32:00",
            ),
            signal(
                "DDD",
                "卖出",
                0.6,
                decision_source="model",
                raw_action="卖出",
                candidate_type="etf_strategy",
                passed_risk=0,
                market_context=0,
                candidate_price=None,
                candidate_score=None,
                created_at=_POOL_BENCH_DAY + " 09:33:00",
            ),
            signal(
                "FFF",
                "买入",
                0.5,
                decision_source="model",
                raw_action="买入",
                candidate_type=None,
                passed_risk=None,
                market_context=None,
                created_at=_POOL_BENCH_DAY + " 09:34:00",
            ),
        ]

    # -- 运行与取值 ---------------------------------------------------

    def _capture(self, module, argv, pool_means=None):
        series_for = _pool_bench_market()
        out, err = io.StringIO(), io.StringIO()
        # 旧模块把池子均值算在 main 里，没有 pool_means_for；只在喂均值时打补丁。
        patcher = (
            mock.patch.object(module, "pool_means_for", return_value=pool_means)
            if pool_means is not None
            else nullcontext()
        )
        with _patch_regime(_regime_lookup_from(self._REGIME_TABLE)):
            with patcher:
                with redirect_stdout(out), redirect_stderr(err):
                    code = module.main(
                        argv,
                        signals_loader=lambda since=None: self._signals(),
                        series_for_factory=lambda: series_for,
                    )
        return code, out.getvalue(), err.getvalue()

    def _text(self, argv, pool_means=None, *, strict=True):
        code, out, err = self._capture(av, argv, pool_means)
        self.assertEqual(code, 0, err)
        if strict:
            self.assertEqual(err, "")
        return out

    def _payload(self, argv, pool_means=None, *, strict=True):
        return json.loads(
            self._text(argv + ["--json"], pool_means, strict=strict),
            object_pairs_hook=OrderedDict,
        )

    # -- 断言辅助 -----------------------------------------------------

    @staticmethod
    def _label(match):
        horizon = match.group("horizon")
        return "池内超额" if horizon is None else f"池内超额 {horizon} 日"

    def _check_excess_line(self, line, label, stats):
        """补充行格式 + 标签 + 与 payload 的数值逐项一致。"""
        if stats is None:
            match = _POOL_EXCESS_NA_RE.match(line)
            self.assertIsNotNone(match, line)
            self.assertEqual(self._label(match), label)
            return
        match = _POOL_EXCESS_TEXT_RE.match(line)
        self.assertIsNotNone(match, line)
        self.assertEqual(self._label(match), label)
        self.assertEqual(int(match.group("n")), stats["n"])
        self.assertAlmostEqual(
            float(match.group("mean")), stats["mean"], places=2
        )
        self.assertAlmostEqual(
            float(match.group("median")), stats["median"], places=2
        )
        self.assertAlmostEqual(
            float(match.group("win_rate")), stats["win_rate"], places=1
        )

    def _group_line_index(self, lines, name, start=0):
        prefix = f"{name}  观测 "
        for index in range(start, len(lines)):
            if lines[index].startswith(prefix):
                return index
        self.fail(f"找不到分组行：{name}")

    def _excess_after(self, lines, index):
        for offset in range(index + 1, len(lines)):
            if lines[offset].startswith("  " + av.POOL_EXCESS_LABEL):
                return offset, lines[offset]
        self.fail("分组行后没有池内超额行")

    def _sections(self, payload):
        """按文本顺序产出 (block, 组名键, bucket, section, 标签)。"""
        for block_key, name_key in self._BLOCKS:
            if block_key not in payload:
                continue
            for bucket in payload[block_key]["buckets"]:
                for section in bucket["horizons"]:
                    label = av.POOL_EXCESS_LABEL
                    if block_key not in self._PER_HORIZON_BLOCKS:
                        label = f"{label} {section['horizon']} 日"
                    yield block_key, name_key, bucket, section, label

    # -- 用例 ---------------------------------------------------------

    def test_index_mode_text_has_no_pool_excess(self):
        for tail in [[flag] for flag in self._FLAGS] + [list(self._FLAGS)]:
            with self.subTest(argv=tail):
                text = self._text(["--horizons", "5"] + tail)
                self.assertNotIn(av.POOL_EXCESS_LABEL, text)
                raw = self._text(["--json", "--horizons", "5"] + tail)
                self.assertNotIn(av.POOL_EXCESS_KEY, raw)

    def test_index_mode_matches_old_module(self):
        # 默认口径逐字节不变：文本与 JSON 都与 --bench 落地前那版一致。
        for tail in (
            ["--horizons", "5"] + list(self._FLAGS),
            ["--json", "--horizons", "5"] + list(self._FLAGS),
        ):
            with self.subTest(argv=tail):
                self.assertEqual(
                    _align_source_wording(self._capture(av, tail)),
                    _align_source_wording(self._capture(self.old, tail)),
                )
        # 显式 --bench index 也必须等于旧版默认输出（JSON 连键序一起锁）。
        json_argv = ["--json", "--horizons", "5"] + list(self._FLAGS)
        self.assertEqual(
            _align_source_wording(
                self._capture(av, ["--bench", "index"] + json_argv)
            ),
            _align_source_wording(self._capture(self.old, json_argv)),
        )

    def test_pool_mode_follows_each_group_line(self):
        argv = ["--bench", "pool", "--horizons", "5"] + list(self._FLAGS)
        pool_means = {_POOL_BENCH_DAY: {5: 2.0}}
        payload = self._payload(argv, pool_means)
        lines = self._text(argv, pool_means).splitlines()
        cursor = 0
        for _, name_key, bucket, section, label in self._sections(payload):
            self.assertIn(av.POOL_EXCESS_KEY, section)
            stats = section[av.POOL_EXCESS_KEY]
            if stats is not None:
                self.assertEqual(list(stats), list(av.POOL_EXCESS_KEYS))
            index = self._group_line_index(lines, bucket[name_key], cursor)
            offset, line = self._excess_after(lines, index)
            self.assertLessEqual(offset - index, 2, line)
            self._check_excess_line(line, label, stats)
            cursor = index + 1

    def test_pool_mode_numbers_match_excess_rows(self):
        # 与同一份 payload 的 sources...excess.rows 对账：n 相加、均值/胜率
        # 按 n 加权。行内数字是 2 位小数，加权回去有 ±0.005 的取整误差。
        payload = self._payload(
            ["--bench", "pool", "--horizons", "5", "--by-source"],
            {_POOL_BENCH_DAY: {5: 2.0}},
        )
        for bucket in payload["sources"]["buckets"]:
            for section in bucket["horizons"]:
                rows = [row for row in section["excess"]["rows"] if row["n"]]
                stats = section[av.POOL_EXCESS_KEY]
                self.assertIsNotNone(stats, bucket["source"])
                total = sum(row["n"] for row in rows)
                self.assertEqual(stats["n"], total)
                self.assertAlmostEqual(
                    stats["mean"],
                    sum(row["n"] * row["mean"] for row in rows) / total,
                    delta=0.01,
                )
                self.assertAlmostEqual(
                    stats["win_rate"],
                    sum(row["n"] * row["win_rate"] for row in rows) / total,
                    delta=0.06,
                )
        # 分组行的 summary 仍是裸收益，补充行才是池内超额（口径不能混）。
        model = next(
            bucket
            for bucket in payload["sources"]["buckets"]
            if bucket["source"] == "model"
        )
        section = model["horizons"][0]
        self.assertAlmostEqual(section["summary"]["mean"], 2.0)
        self.assertEqual(section["summary"]["n"], 2)
        self.assertAlmostEqual(section["pool_excess"]["mean"], 0.0)
        self.assertEqual(section["pool_excess"]["n"], 2)

    def test_pool_mode_n_a_when_no_observation(self):
        # 1) 组内有行、0 条超额观测（FFF 没有行情，落在 unknown 组）。
        argv = [
            "--bench",
            "pool",
            "--horizons",
            "5",
            "--by-risk",
            "--by-type",
            "--by-context",
        ]
        pool_means = {_POOL_BENCH_DAY: {5: 2.0}}
        payload = self._payload(argv, pool_means)
        lines = self._text(argv, pool_means).splitlines()
        cursor = 0
        missing = 0
        for _, name_key, bucket, section, label in self._sections(payload):
            stats = section[av.POOL_EXCESS_KEY]
            if stats is not None:
                continue
            missing += 1
            index = self._group_line_index(lines, bucket[name_key], cursor)
            offset, line = self._excess_after(lines, index)
            self.assertEqual(line, f"  {label} n/a")
            cursor = index + 1
        self.assertGreaterEqual(missing, 3)

        # 2) 池子整份不可用（pool_means 空）→ 每条分组行后都是 n/a，
        #    不许拿 0 冒充。空池会在 stderr 提示「池子不可用」，所以放宽。
        argv = ["--bench", "pool", "--horizons", "5", "--by-type"]
        payload = self._payload(argv, {}, strict=False)
        lines = self._text(argv, {}, strict=False).splitlines()
        expected = sum(
            len(bucket["horizons"]) for bucket in payload["types"]["buckets"]
        )
        excess = [
            line
            for line in lines
            if line.startswith("  " + av.POOL_EXCESS_LABEL)
        ]
        self.assertEqual(len(excess), expected)
        for line in excess:
            self.assertIsNotNone(_POOL_EXCESS_NA_RE.match(line), line)

    def test_pool_mode_lines_fit_line_width(self):
        argv = ["--bench", "pool", "--horizons", "5"] + list(self._FLAGS)
        pool_means = {_POOL_BENCH_DAY: {5: 2.0}}
        payload = self._payload(argv, pool_means)
        lines = av.render_text(payload)
        self.assertTrue(
            any(line.startswith("  " + av.POOL_EXCESS_LABEL) for line in lines)
        )
        for line in lines:
            self.assertLessEqual(_display_width(line), av.LINE_WIDTH, line)
        for line in self._text(argv, pool_means).splitlines():
            self.assertLessEqual(_display_width(line), av.LINE_WIDTH, line)

    def test_pool_mode_labels_each_horizon(self):
        # 两个周期：逐周期的块行后各跟一行（不带周期前缀）；拼行的块
        # （--by-risk / --by-type / --by-context）每个周期各一行、带 "N 日"。
        argv = [
            "--bench",
            "pool",
            "--horizons",
            "5,3",
            "--by-source",
            "--by-risk",
            "--by-type",
            "--by-context",
        ]
        pool_means = {_POOL_BENCH_DAY: {3: 0.0, 5: 2.0}}
        payload = self._payload(argv, pool_means)
        lines = self._text(argv, pool_means).splitlines()
        order = [
            ("sources", _SOURCE_TITLE_CURRENT),
            ("risks", av.RISK_TITLE),
            ("types", av.TYPE_TITLE),
            ("contexts", av.CONTEXT_TITLE),
        ]
        positions = [lines.index(title) for _, title in order]
        for position, (block_key, _) in enumerate(order):
            start = positions[position]
            end = (
                positions[position + 1]
                if position + 1 < len(order)
                else len(lines)
            )
            expected = []
            for bucket in payload[block_key]["buckets"]:
                for section in bucket["horizons"]:
                    if block_key in self._PACKED_BLOCKS:
                        expected.append(f"池内超额 {section['horizon']} 日")
                    else:
                        expected.append(av.POOL_EXCESS_LABEL)
            actual = []
            for line in lines[start:end]:
                if not line.startswith("  " + av.POOL_EXCESS_LABEL):
                    continue
                match = _POOL_EXCESS_TEXT_RE.match(line) or (
                    _POOL_EXCESS_NA_RE.match(line)
                )
                self.assertIsNotNone(match, line)
                actual.append(self._label(match))
            self.assertEqual(actual, expected, block_key)


# ---------------------------------------------------------------------------
# --dual-bench：池内分组块再补一行「指数超额」，看两组差异里有多少是池 beta
# ---------------------------------------------------------------------------

# 本功能落地前的最后一版（固定 revision；用 HEAD 会随提交退化成新模块比自己）。
_DUAL_BENCH_BASELINE_REV = "804f3ed"

# "  指数超额 +1.65%（中位 +1.40，胜率 75.0%，n=4）"；逐周期的块不带周期
# 前缀，多周期拼一行的块（--by-risk 等）带 "5 日"，与池内行格式一致。
_DUAL_BENCH_TEXT_RE = re.compile(
    r"^  指数超额(?: (?P<horizon>\d+) 日)? "
    r"(?P<mean>[+-]\d+\.\d{2})%（中位 (?P<median>[+-]\d+\.\d{2})，"
    r"胜率 (?P<win_rate>\d+\.\d)%，n=(?P<n>\d+)）$"
)
_DUAL_BENCH_NA_RE = re.compile(r"^  指数超额(?: (?P<horizon>\d+) 日)? n/a$")

_DUAL_BENCH_FLAGS = (
    "--by-source",
    "--by-raw-action",
    "--by-regime",
    "--by-risk",
    "--by-type",
    "--by-context",
)
_DUAL_BENCH_BLOCKS = (
    ("sources", "source"),
    ("raw_actions", "raw_action"),
    ("regimes", "regime"),
    ("risks", "risk"),
    ("types", "type"),
    ("contexts", "context"),
)
_DUAL_BENCH_PER_HORIZON_BLOCKS = ("sources", "raw_actions", "regimes")


def _dual_bench_signals():
    """5 行信号：六个分组维度都有料；FFF 没有行情（有行、0 条观测）。"""

    def signal(code, action, confidence, **extra):
        record = _record(_POOL_BENCH_DAY, code, action, confidence)
        record.update(extra)
        return record

    return [
        signal(
            "AAA",
            "买入",
            0.9,
            decision_source="model",
            raw_action="买入",
            candidate_type="stock",
            passed_risk=1,
            market_context=1,
            candidate_price=10.0,
            candidate_score=0.66,
            created_at=_POOL_BENCH_DAY + " 09:30:00",
        ),
        signal(
            "BBB",
            "买入",
            0.8,
            decision_source="rule_upgrade",
            raw_action="持有",
            candidate_type="etf_sector",
            passed_risk=1,
            market_context=0,
            candidate_price=20.0,
            candidate_score=0.72,
            created_at=_POOL_BENCH_DAY + " 09:31:00",
        ),
        signal(
            "CCC",
            "持有",
            0.7,
            decision_source="rule_floor",
            raw_action="卖出",
            candidate_type="etf_broad",
            passed_risk=0,
            market_context=1,
            candidate_price=5.0,
            candidate_score=0.55,
            created_at=_POOL_BENCH_DAY + " 09:32:00",
        ),
        signal(
            "DDD",
            "卖出",
            0.6,
            decision_source="model",
            raw_action="卖出",
            candidate_type="etf_strategy",
            passed_risk=0,
            market_context=0,
            candidate_price=None,
            candidate_score=None,
            created_at=_POOL_BENCH_DAY + " 09:33:00",
        ),
        signal(
            "FFF",
            "买入",
            0.5,
            decision_source="model",
            raw_action="买入",
            candidate_type=None,
            passed_risk=None,
            market_context=None,
            created_at=_POOL_BENCH_DAY + " 09:34:00",
        ),
    ]


class AnalysisValueDualBenchBase(unittest.TestCase):
    """共用夹具：固定基线模块、5 行信号、池子均值，以及文本/JSON 抓取。

    行情：指数 5 日 +0.1%，个股 AAA +5% / BBB +2% / CCC +1% / DDD -1%，
    所以指数超额（pp）分别是 4.9 / 1.9 / 0.9 / -1.1；FFF 没有行情，只落在
    「有行、0 条观测」的空组块里。池子均值注入 5 日 2.0 / 10 日 1.0，池内
    超额因此是 3.0 / 0.0 / -1.0 / -3.0——两行数字必须互不相同，才能证明
    「指数超额」不是把池内行原样抄了一遍。
    """

    _FLAGS = _DUAL_BENCH_FLAGS
    _BLOCKS = _DUAL_BENCH_BLOCKS
    _PER_HORIZON_BLOCKS = _DUAL_BENCH_PER_HORIZON_BLOCKS
    _REGIME_TABLE = {_POOL_BENCH_DAY: "进攻"}
    _POOL_MEANS = {_POOL_BENCH_DAY: {5: 2.0, 10: 1.0}}

    @classmethod
    def setUpClass(cls):
        cls.old = _load_rev_module(
            _DUAL_BENCH_BASELINE_REV, "analysis_value_dual_bench_base"
        )

    # -- 运行与取值 ---------------------------------------------------

    def _capture(self, module, argv, pool_means=None, series_for=None):
        series_for = series_for or _pool_bench_market()
        out, err = io.StringIO(), io.StringIO()
        patcher = (
            mock.patch.object(module, "pool_means_for", return_value=pool_means)
            if pool_means is not None
            else nullcontext()
        )
        with _patch_regime(_regime_lookup_from(self._REGIME_TABLE)):
            with patcher:
                with redirect_stdout(out), redirect_stderr(err):
                    code = module.main(
                        argv,
                        signals_loader=lambda since=None: _dual_bench_signals(),
                        series_for_factory=lambda: series_for,
                    )
        return code, out.getvalue(), err.getvalue()

    def _text(self, argv, pool_means=None, *, strict=True, series_for=None):
        code, out, err = self._capture(
            av, argv, pool_means, series_for=series_for
        )
        self.assertEqual(code, 0, err)
        if strict:
            self.assertEqual(err, "")
        return out

    def _payload(self, argv, pool_means=None, *, strict=True, series_for=None):
        return json.loads(
            self._text(
                argv + ["--json"],
                pool_means,
                strict=strict,
                series_for=series_for,
            ),
            object_pairs_hook=OrderedDict,
        )

    # -- 断言辅助 -----------------------------------------------------

    @staticmethod
    def _name_key(block_key):
        return dict(_DUAL_BENCH_BLOCKS)[block_key]

    def _sections(self, payload):
        """按文本顺序产出 (block, 组名键, bucket, section, 指数行标签)。"""
        for block_key, name_key in self._BLOCKS:
            if block_key not in payload:
                continue
            for bucket in payload[block_key]["buckets"]:
                for section in bucket["horizons"]:
                    if block_key in self._PER_HORIZON_BLOCKS:
                        label = av.DUAL_BENCH_LABEL
                    else:
                        label = f"{av.DUAL_BENCH_LABEL} {section['horizon']} 日"
                    yield block_key, name_key, bucket, section, label

    def _line_label(self, line):
        match = _DUAL_BENCH_TEXT_RE.match(line) or _DUAL_BENCH_NA_RE.match(line)
        self.assertIsNotNone(match, line)
        horizon = match.group("horizon")
        if horizon is None:
            return av.DUAL_BENCH_LABEL
        return f"{av.DUAL_BENCH_LABEL} {horizon} 日"

    def _check_index_line(self, line, label, stats):
        if stats is None:
            self.assertIsNotNone(_DUAL_BENCH_NA_RE.match(line), line)
            self.assertEqual(self._line_label(line), label)
            return
        match = _DUAL_BENCH_TEXT_RE.match(line)
        self.assertIsNotNone(match, line)
        self.assertEqual(self._line_label(line), label)
        self.assertEqual(int(match.group("n")), stats["n"])
        self.assertAlmostEqual(float(match.group("mean")), stats["mean"], places=2)
        self.assertAlmostEqual(
            float(match.group("median")), stats["median"], places=2
        )
        self.assertAlmostEqual(
            float(match.group("win_rate")), stats["win_rate"], places=1
        )


class AnalysisValueDualBenchConstantsTest(AnalysisValueDualBenchBase):
    """常量、CLI 标志与 ``index_excess_summary`` 纯函数。"""

    def test_constants_are_pinned(self):
        self.assertEqual(av.DUAL_BENCH_LABEL, "指数超额")
        self.assertEqual(av.INDEX_EXCESS_KEY, "index_excess")
        self.assertEqual(av.INDEX_EXCESS_KEYS, ("n", "mean", "median", "win_rate"))
        self.assertEqual(av.INDEX_EXCESS_KEYS, av.POOL_EXCESS_KEYS)
        # 文案模板与池内行同一套：只换标签。
        self.assertEqual(av.INDEX_EXCESS_FULL_LINE, av.POOL_EXCESS_FULL_LINE)
        self.assertEqual(av.INDEX_EXCESS_EMPTY_LINE, av.POOL_EXCESS_EMPTY_LINE)

    def test_dual_flag_is_parsed(self):
        parser = av.build_parser()
        self.assertFalse(parser.parse_args([]).dual_bench)
        self.assertTrue(parser.parse_args(["--dual-bench"]).dual_bench)
        self.assertIn("--dual-bench", parser.format_help())

    def test_index_excess_summary_isomorphic_to_pool(self):
        items = [{"excess": 1.5}, {"excess": -0.5}, {"excess": 2.5}, {}]
        self.assertEqual(
            av.index_excess_summary(items), av.pool_excess_summary(items)
        )
        self.assertEqual(
            av.index_excess_summary(items),
            {"n": 3, "mean": 1.17, "median": 1.5, "win_rate": 66.7},
        )

    def test_index_excess_summary_skips_none_and_non_finite(self):
        for items in (
            [],
            [{"excess": None}],
            [{}],
            [{"excess": "1.0"}],
            [{"excess": float("nan")}],
            [{"excess": float("inf")}],
            [{"excess": float("-inf")}],
            [{"excess": True}],
            ["不是 dict"],
            [{"excess": None}, {"excess": "x"}, {"excess": float("nan")}],
        ):
            with self.subTest(items=items):
                self.assertIsNone(av.index_excess_summary(items))
        self.assertEqual(
            av.index_excess_summary([{"excess": 3}, {"excess": None}]),
            {"n": 1, "mean": 3.0, "median": 3.0, "win_rate": 100.0},
        )

    def test_attach_index_excess_only_when_data(self):
        section = {}
        self.assertIs(av.attach_index_excess(section, []), section)
        self.assertNotIn(av.INDEX_EXCESS_KEY, section)
        section = {}
        av.attach_index_excess(section, [{"excess": 2.0}])
        self.assertEqual(list(section), [av.INDEX_EXCESS_KEY])
        self.assertEqual(
            section[av.INDEX_EXCESS_KEY],
            {"n": 1, "mean": 2.0, "median": 2.0, "win_rate": 100.0},
        )


class AnalysisValueDualBenchBaselineCompatTest(AnalysisValueDualBenchBase):
    """默认路径逐字节不变：不传标志等于旧版；--bench index 下标志完全无效果。"""

    def test_pool_mode_without_flag_matches_old_module_byte_for_byte(self):
        for tail in ((), tuple(self._FLAGS)):
            with self.subTest(tail=tail):
                argv = ["--bench", "pool", "--horizons", "5,10"] + list(tail)
                self.assertEqual(
                    self._capture(av, argv, self._POOL_MEANS),
                    self._capture(self.old, argv, self._POOL_MEANS),
                )
                json_argv = argv + ["--json"]
                self.assertEqual(
                    self._capture(av, json_argv, self._POOL_MEANS),
                    self._capture(self.old, json_argv, self._POOL_MEANS),
                )

    def test_pool_mode_without_flag_has_no_index_trace(self):
        argv = ["--bench", "pool", "--horizons", "5,10"] + list(self._FLAGS)
        text = self._text(argv, self._POOL_MEANS)
        self.assertNotIn(av.DUAL_BENCH_LABEL, text)
        payload = self._payload(argv, self._POOL_MEANS)
        for _, _, _, section, _ in self._sections(payload):
            self.assertNotIn(av.INDEX_EXCESS_KEY, section)

    def test_dual_flag_is_inert_with_index_bench(self):
        for tail in ((), tuple(self._FLAGS)):
            for extra in ((), ("--json",)):
                with self.subTest(tail=tail, extra=extra):
                    base = (
                        ["--bench", "index", "--horizons", "5,10"]
                        + list(tail)
                        + list(extra)
                    )
                    self.assertEqual(
                        self._capture(av, base),
                        self._capture(av, base + ["--dual-bench"]),
                    )
        # JSON 里也不许多键。
        payload = self._payload(
            ["--bench", "index", "--dual-bench", "--horizons", "5", "--by-source"]
        )
        for bucket in payload["sources"]["buckets"]:
            for section in bucket["horizons"]:
                self.assertNotIn(av.INDEX_EXCESS_KEY, section)


class AnalysisValueDualBenchGroupLinesTest(AnalysisValueDualBenchBase):
    """pool + dual：每个分组块恰好一行指数超额，位置、数值、键序都要对。"""

    def _dual_payload(self):
        argv = (
            ["--bench", "pool", "--dual-bench", "--horizons", "5,10"]
            + list(self._FLAGS)
        )
        return argv, self._payload(argv, self._POOL_MEANS)

    def test_adds_exactly_one_index_line_per_section(self):
        argv, payload = self._dual_payload()
        lines = self._text(argv, self._POOL_MEANS).splitlines()
        sections = list(self._sections(payload))
        index_lines = [
            line
            for line in lines
            if line.startswith("  " + av.DUAL_BENCH_LABEL)
        ]
        self.assertEqual(len(index_lines), len(sections))

        labels = []
        populated = 0
        for _, _, _, section, label in sections:
            stats = section.get(av.INDEX_EXCESS_KEY)
            if stats is None:
                labels.append(label)
                continue
            populated += 1
            labels.append(label)
            self.assertEqual(list(stats), list(av.INDEX_EXCESS_KEYS))
        self.assertGreater(populated, 0)
        self.assertEqual([self._line_label(line) for line in index_lines], labels)
        self.assertEqual(
            sum(1 for line in index_lines if _DUAL_BENCH_TEXT_RE.match(line)),
            populated,
        )

        # 指数行紧跟同组同周期的池内行之前：过滤两种行后必须严格交替。
        excess_lines = [
            line
            for line in lines
            if line.startswith("  " + av.DUAL_BENCH_LABEL)
            or line.startswith("  " + av.POOL_EXCESS_LABEL)
        ]
        actual = []
        for line in excess_lines:
            if line.startswith("  " + av.DUAL_BENCH_LABEL):
                actual.append(("index", self._line_label(line)))
            else:
                pool_label = self._line_label(
                    line.replace(
                        av.POOL_EXCESS_LABEL, av.DUAL_BENCH_LABEL, 1
                    )
                )
                actual.append(("pool", pool_label))
        expected = []
        for _, _, _, section, label in sections:
            expected.append(("index", label))
            expected.append(("pool", label))
        self.assertEqual(actual, expected)

    def test_numbers_match_manual_index_excess(self):
        argv, payload = self._dual_payload()
        lines = self._text(argv, self._POOL_MEANS).splitlines()
        index_lines = [
            line
            for line in lines
            if line.startswith("  " + av.DUAL_BENCH_LABEL)
        ]
        for (_, _, _, section, label), line in zip(
            self._sections(payload), index_lines
        ):
            self._check_index_line(line, label, section.get(av.INDEX_EXCESS_KEY))

        # 手算：指数 5 日 +0.1%，个股 5 日 AAA +5 / BBB +2 / CCC +1 / DDD -1。
        expected = {
            ("sources", "model"): (2, 1.9),
            ("raw_actions", "买入"): (1, 4.9),
            ("regimes", "进攻"): (4, 1.65),
            ("risks", "通过"): (2, 3.4),
            ("types", "stock"): (1, 4.9),
            ("contexts", "给了"): (2, 2.9),
        }
        for (block_key, name), (n, mean) in expected.items():
            with self.subTest(block=block_key, name=name):
                name_key = self._name_key(block_key)
                bucket = next(
                    bucket
                    for bucket in payload[block_key]["buckets"]
                    if bucket[name_key] == name
                )
                section = next(
                    section
                    for section in bucket["horizons"]
                    if section["horizon"] == 5
                )
                stats = section[av.INDEX_EXCESS_KEY]
                self.assertEqual(stats["n"], n)
                self.assertAlmostEqual(stats["mean"], mean, places=2)

        # 同一组信号，用 index_excess_summary 手工汇总也应是 1.65。
        manual = av.index_excess_summary(
            [{"excess": value} for value in (4.9, 1.9, 0.9, -1.1)]
        )
        self.assertEqual(manual["n"], 4)
        self.assertAlmostEqual(manual["mean"], 1.65, places=2)

    def test_main_excess_table_stays_pool_based(self):
        # 补指数行不能把主报表/--by-kind 的「超额」口径从池内换成指数。
        _, payload = self._dual_payload()
        model = next(
            bucket
            for bucket in payload["sources"]["buckets"]
            if bucket["source"] == "model"
        )
        section = next(
            section for section in model["horizons"] if section["horizon"] == 5
        )
        rows = {row["action"]: row for row in section["excess"]["rows"] if row["n"]}
        self.assertAlmostEqual(rows["买入"]["mean"], 3.0)  # 5 - 2.0
        self.assertAlmostEqual(rows["卖出"]["mean"], -3.0)  # -1 - 2.0
        # 指数口径则是另外一套数（4.9 / -1.1），两行不可混。
        self.assertAlmostEqual(
            section[av.INDEX_EXCESS_KEY]["mean"], 1.9, places=2
        )

    def test_json_index_excess_precedes_pool_excess(self):
        _, payload = self._dual_payload()
        seen = 0
        for _, _, _, section, _ in self._sections(payload):
            keys = list(section)
            self.assertIn(av.POOL_EXCESS_KEY, keys)
            if av.INDEX_EXCESS_KEY not in keys:
                # 无数据时不落键（池内键仍在，值为 None）。
                self.assertIsNone(section[av.POOL_EXCESS_KEY])
                continue
            seen += 1
            position = keys.index(av.INDEX_EXCESS_KEY)
            self.assertEqual(keys[position + 1], av.POOL_EXCESS_KEY)
            self.assertEqual(
                list(section[av.INDEX_EXCESS_KEY]),
                list(av.INDEX_EXCESS_KEYS),
            )
        self.assertGreater(seen, 0)

    def test_empty_section_prints_n_a_without_key(self):
        argv = (
            ["--bench", "pool", "--dual-bench", "--horizons", "5,10"]
            + ["--by-risk", "--by-type", "--by-context"]
        )
        payload = self._payload(argv, self._POOL_MEANS)
        lines = self._text(argv, self._POOL_MEANS).splitlines()
        missing = [
            (block, bucket, section)
            for block, _, bucket, section, _ in self._sections(payload)
            if section.get(av.INDEX_EXCESS_KEY) is None
        ]
        # 10 日整份没有观测；5 日的 unknown 组只有 FFF（有行、无行情）。
        self.assertGreaterEqual(len(missing), 6)
        for _, _, section in missing:
            self.assertNotIn(av.INDEX_EXCESS_KEY, section)
            self.assertIsNone(section[av.POOL_EXCESS_KEY])
        na_lines = [
            line
            for line in lines
            if _DUAL_BENCH_NA_RE.match(line) is not None
        ]
        self.assertEqual(len(na_lines), len(missing))
        self.assertTrue(
            any(
                line.strip()
                in (
                    f"{av.DUAL_BENCH_LABEL} 5 日 n/a",
                    f"{av.DUAL_BENCH_LABEL} 10 日 n/a",
                )
                for line in na_lines
            )
        )

    def test_missing_index_series_prints_n_a_but_pool_line_survives(self):
        market = _pool_bench_market()

        def series_for(code):
            if code == "IDX000300":
                return None
            return market(code)

        argv = ["--bench", "pool", "--dual-bench", "--horizons", "5", "--by-type"]
        payload = self._payload(
            argv, self._POOL_MEANS, strict=False, series_for=series_for
        )
        lines = self._text(
            argv, self._POOL_MEANS, strict=False, series_for=series_for
        ).splitlines()
        index_lines = [
            line
            for line in lines
            if line.startswith("  " + av.DUAL_BENCH_LABEL)
        ]
        self.assertTrue(index_lines)
        for line in index_lines:
            self.assertIsNotNone(_DUAL_BENCH_NA_RE.match(line), line)
        for bucket in payload["types"]["buckets"]:
            for section in bucket["horizons"]:
                self.assertNotIn(av.INDEX_EXCESS_KEY, section)
                # 池内基准照旧可用：不能因为指数缺数据把池内行也打成 n/a。
                # （unknown 组只有 FFF，0 条观测，池内本来就是 None。）
                if section["summary"]["n"]:
                    self.assertIsNotNone(section[av.POOL_EXCESS_KEY])
        pool_lines = [
            line
            for line in lines
            if _POOL_EXCESS_TEXT_RE.match(line) is not None
        ]
        self.assertTrue(pool_lines)

    def test_lines_fit_line_width(self):
        argv = (
            ["--bench", "pool", "--dual-bench", "--horizons", "5"]
            + list(self._FLAGS)
        )
        payload = self._payload(argv, self._POOL_MEANS)
        lines = av.render_text(payload, dual_bench=True)
        self.assertTrue(
            any(line.startswith("  " + av.DUAL_BENCH_LABEL) for line in lines)
        )
        for line in lines:
            self.assertLessEqual(_display_width(line), av.LINE_WIDTH, line)
        for line in self._text(argv, self._POOL_MEANS).splitlines():
            self.assertLessEqual(_display_width(line), av.LINE_WIDTH, line)

    def test_render_text_without_dual_ignores_payload_key(self):
        # 内部调用方不传 dual_bench 时保持旧形状，即使 payload 里已有指数键。
        argv = ["--bench", "pool", "--dual-bench", "--horizons", "5", "--by-type"]
        payload = self._payload(argv, self._POOL_MEANS)
        self.assertIn(
            av.INDEX_EXCESS_KEY, payload["types"]["buckets"][0]["horizons"][0]
        )
        lines = av.render_text(payload)
        self.assertFalse(
            any(line.startswith("  " + av.DUAL_BENCH_LABEL) for line in lines)
        )
