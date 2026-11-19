"""``backend/scripts/analysis_value.py`` 的单元测试。

全部用假 signals + 假 K 线序列，不连 Mongo、不读真库、不依赖系统日期。
"""
from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from collections import OrderedDict
from contextlib import redirect_stderr, redirect_stdout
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
            {"day": "2026-01-05", "code": "000001", "action": "买入", "confidence": 0.66},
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
            {"day": "2026-01-06", "code": "000002", "action": "持有", "confidence": 0.0},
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
