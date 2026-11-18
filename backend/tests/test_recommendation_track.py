"""``backend.engine.recommendation_track`` 的单元测试。

口径与生产一致：入场 = 文档日收盘，出场 = 其后第 n 个交易日收盘（给了基准
序列时，日历就是基准的日期序列，与第 19 轮的复盘脚本相同）；取不到价格就留
``None``，行照出。这里全部用假序列，不碰 Mongo / bar_store。
"""

import json
import os
import statistics
import tempfile
import unittest
from datetime import date, datetime

from backend.engine import recommendation_track as track

DATES = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09"]
CLOSES = [100.0, 101.0, 99.5, 103.0, 104.5]
BENCH_CLOSES = [1000.0, 1005.0, 1010.0, 1015.0, 1020.0]
ETF_CLOSES = [4.0, 3.98, 4.02, 4.05, 4.10]

STOCK_CODE = "600001"
ETF_CODE = "510300"


def _series_for(code):
    """假行情：认两只票，其他一律抛（验证调用方异常会被降级）。"""
    if code == STOCK_CODE:
        return list(DATES), list(CLOSES)
    if code == ETF_CODE:
        return list(DATES), list(ETF_CLOSES)
    raise KeyError(code)


def _candidates():
    return [
        {
            "code": STOCK_CODE,
            "name": "浦发银行",
            "instrument_type": "stock",
            "price": 999.0,          # 盘中快照：留痕的 price 不能取它
            "qbot_strategy_score": 88.5,
            "score": 66.0,
            "can_buy": True,
            "recommend_quantity": 300,
            "detail": {"rank": 1},
        },
        {
            "code": ETF_CODE,
            "name": "沪深300ETF",
            "instrument_type": "etf_broad",
            "qbot_strategy_score": "77",
            "score": None,
            "can_buy": 0,
            "recommend_quantity": None,
        },
    ]


def _doc(**overrides):
    doc = {
        "_id": "65f0c0ffee",
        "date": "2026-01-05",
        "screened_at": datetime(2026, 1, 5, 8, 52),
        "candidates": _candidates(),
    }
    doc.update(overrides)
    return doc


class RecTrackConstantsTest(unittest.TestCase):
    def test_track_keys_order_is_pinned(self):
        self.assertEqual(track.TRACK_KEYS, (
            "day", "code", "name", "instrument_type", "rank", "tech_score",
            "score", "can_buy", "qty", "price", "horizon", "ret_pct",
            "bench_ret_pct", "excess_pct",
        ))

    def test_horizons_are_the_study_periods(self):
        self.assertEqual(track.HORIZONS, (1, 5, 10, 20, 60))


class RecTrackDayIndexTest(unittest.TestCase):
    def test_hits_first_and_last_day(self):
        self.assertEqual(track.day_index(DATES, "2026-01-05"), 0)
        self.assertEqual(track.day_index(DATES, "2026-01-09"), 4)

    def test_hits_middle_day(self):
        self.assertEqual(track.day_index(DATES, "2026-01-07"), 2)

    def test_missing_day_returns_none(self):
        self.assertIsNone(track.day_index(DATES, "2026-01-10"))
        self.assertIsNone(track.day_index(DATES, "2025-12-31"))
        self.assertIsNone(track.day_index([], "2026-01-05"))

    def test_bad_arguments_do_not_raise(self):
        self.assertIsNone(track.day_index(None, "2026-01-05"))
        self.assertIsNone(track.day_index(DATES, None))
        self.assertIsNone(track.day_index(DATES, ""))
        self.assertIsNone(track.day_index(DATES, "不是日期"))
        self.assertIsNone(track.day_index("2026-01-05", "2026-01-05"))
        self.assertIsNone(track.day_index({"2026-01-05": 1}, "2026-01-05"))

    def test_accepts_date_and_datetime_and_timestamp_text(self):
        self.assertEqual(track.day_index(DATES, date(2026, 1, 6)), 1)
        self.assertEqual(track.day_index(DATES, datetime(2026, 1, 6, 15, 0)), 1)
        self.assertEqual(track.day_index(["2026-01-06T15:00:00"], "2026-01-06"), 0)
        self.assertEqual(track.day_index(["2026-01-06 15:00:00"], "2026-01-06"), 0)

    def test_unsorted_dates_keep_their_position(self):
        # 不排序：下标要和 closes 对齐，排了序价格就错位了。
        shuffled = ["2026-01-07", "2026-01-05", "2026-01-06"]
        self.assertEqual(track.day_index(shuffled, "2026-01-05"), 1)


class RecTrackForwardReturnTest(unittest.TestCase):
    def test_one_day_return_is_percent(self):
        self.assertAlmostEqual(
            track.forward_return(DATES, CLOSES, "2026-01-05", 1), 1.0, places=6)

    def test_multi_day_return_uses_close_to_close(self):
        self.assertAlmostEqual(
            track.forward_return(DATES, CLOSES, "2026-01-05", 4), 4.5, places=6)
        self.assertAlmostEqual(
            track.forward_return(DATES, CLOSES, "2026-01-06", 3),
            (104.5 - 101.0) / 101.0 * 100.0, places=6)

    def test_last_day_has_no_future(self):
        self.assertIsNone(track.forward_return(DATES, CLOSES, "2026-01-09", 1))

    def test_horizon_past_the_series_end_returns_none(self):
        self.assertIsNone(track.forward_return(DATES, CLOSES, "2026-01-08", 5))
        self.assertIsNone(track.forward_return(DATES, CLOSES, "2026-01-05", 60))

    def test_day_not_in_series_returns_none(self):
        self.assertIsNone(track.forward_return(DATES, CLOSES, "2026-01-10", 1))

    def test_bad_horizons_return_none(self):
        for horizon in (0, -1, None, "x", True, 1.5):
            self.assertIsNone(
                track.forward_return(DATES, CLOSES, "2026-01-05", horizon),
                msg=f"horizon={horizon!r}")

    def test_zero_or_negative_entry_returns_none(self):
        self.assertIsNone(
            track.forward_return(["2026-01-05", "2026-01-06"], [0.0, 10.0], "2026-01-05", 1))
        self.assertIsNone(
            track.forward_return(["2026-01-05", "2026-01-06"], [-5.0, 10.0], "2026-01-05", 1))

    def test_missing_close_returns_none(self):
        self.assertIsNone(
            track.forward_return(["2026-01-05", "2026-01-06"], [100.0, None], "2026-01-05", 1))
        self.assertIsNone(
            track.forward_return(["2026-01-05", "2026-01-06"], [None, 101.0], "2026-01-05", 1))

    def test_nan_and_inf_return_none(self):
        nan = float("nan")
        inf = float("inf")
        self.assertIsNone(
            track.forward_return(["2026-01-05", "2026-01-06"], [nan, 101.0], "2026-01-05", 1))
        self.assertIsNone(
            track.forward_return(["2026-01-05", "2026-01-06"], [100.0, inf], "2026-01-05", 1))

    def test_bad_containers_do_not_raise(self):
        self.assertIsNone(track.forward_return(None, None, "2026-01-05", 1))
        self.assertIsNone(track.forward_return(DATES, None, "2026-01-05", 1))
        self.assertIsNone(track.forward_return(DATES, {}, "2026-01-05", 1))
        self.assertIsNone(track.forward_return(DATES, "not a series", "2026-01-05", 1))


class RecTrackTrackRowsTest(unittest.TestCase):
    def test_key_order_is_exactly_track_keys(self):
        rows = track.track_rows(_doc(), series_for=_series_for, horizons=(1,))
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(tuple(row), track.TRACK_KEYS)

    def test_one_row_per_candidate_per_horizon(self):
        rows = track.track_rows(_doc(), series_for=_series_for, horizons=(1, 5))
        self.assertEqual(len(rows), 4)
        self.assertEqual([row["horizon"] for row in rows], [1, 5, 1, 5])

    def test_default_horizons_expand_to_all_periods(self):
        rows = track.track_rows(_doc(), series_for=_series_for)
        self.assertEqual(len(rows), 2 * len(track.HORIZONS))
        self.assertEqual({row["horizon"] for row in rows}, set(track.HORIZONS))

    def test_values_come_from_the_document(self):
        rows = track.track_rows(_doc(), series_for=_series_for, horizons=(1,))
        stock = rows[0]
        self.assertEqual(stock["day"], "2026-01-05")
        self.assertEqual(stock["code"], STOCK_CODE)
        self.assertEqual(stock["name"], "浦发银行")
        self.assertEqual(stock["instrument_type"], "stock")
        self.assertEqual(stock["rank"], 1)
        self.assertEqual(stock["tech_score"], 88.5)
        self.assertEqual(stock["score"], 66.0)
        self.assertIs(stock["can_buy"], True)
        self.assertEqual(stock["qty"], 300)
        self.assertEqual(stock["horizon"], 1)
        self.assertAlmostEqual(stock["ret_pct"], 1.0, places=6)
        self.assertAlmostEqual(stock["price"], 100.0, places=6)

    def test_price_is_entry_close_not_document_snapshot(self):
        rows = track.track_rows(_doc(), series_for=_series_for, horizons=(1,))
        self.assertEqual(rows[0]["price"], 100.0)   # 文档里写的是 999.0

    def test_missing_future_still_emits_row_with_none(self):
        rows = track.track_rows(_doc(), series_for=_series_for, horizons=(60,))
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertIsNone(row["ret_pct"])
            self.assertIsNone(row["bench_ret_pct"])
            self.assertIsNone(row["excess_pct"])
            self.assertIsNotNone(row["price"])

    def test_bench_returns_and_excess(self):
        rows = track.track_rows(
            _doc(), series_for=_series_for, bench_series=(DATES, BENCH_CLOSES),
            horizons=(1,))
        stock = rows[0]
        self.assertAlmostEqual(stock["bench_ret_pct"], 0.5, places=6)
        self.assertAlmostEqual(stock["excess_pct"], 0.5, places=6)
        etf = rows[1]
        self.assertAlmostEqual(etf["ret_pct"], -0.5, places=6)
        self.assertAlmostEqual(etf["bench_ret_pct"], 0.5, places=6)
        self.assertAlmostEqual(etf["excess_pct"], -1.0, places=6)

    def test_bench_none_leaves_bench_and_excess_none(self):
        rows = track.track_rows(_doc(), series_for=_series_for, horizons=(1,))
        for row in rows:
            self.assertIsNone(row["bench_ret_pct"])
            self.assertIsNone(row["excess_pct"])
            self.assertIsNotNone(row["ret_pct"])

    def test_missing_can_buy_and_qty_default_to_false_and_zero(self):
        doc = _doc(candidates=[{"code": STOCK_CODE}])
        rows = track.track_rows(doc, series_for=_series_for, horizons=(1,))
        self.assertEqual(len(rows), 1)
        self.assertIs(rows[0]["can_buy"], False)
        self.assertEqual(rows[0]["qty"], 0)
        self.assertIsNone(rows[0]["name"])
        self.assertIsNone(rows[0]["instrument_type"])

    def test_rank_falls_back_to_detail_then_position(self):
        doc = _doc(candidates=[
            {"code": STOCK_CODE, "detail": {"rank": 7}},
            {"code": ETF_CODE},
        ])
        rows = track.track_rows(doc, series_for=_series_for, horizons=(1,))
        self.assertEqual(rows[0]["rank"], 7)
        self.assertEqual(rows[1]["rank"], 2)

    def test_missing_series_degrades_to_none_row(self):
        rows = track.track_rows(
            _doc(candidates=[{"code": "000000", "name": "查无此票"}]),
            series_for=_series_for, horizons=(1,))
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["price"])
        self.assertIsNone(rows[0]["ret_pct"])

    def test_series_provider_exception_is_swallowed(self):
        def boom(_code):
            raise RuntimeError("bar_store 挂了")

        rows = track.track_rows(_doc(), series_for=boom, horizons=(1,))
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertIsNone(row["ret_pct"])

    def test_series_provider_accepts_mapping_and_dataframe_shapes(self):
        class Frame:
            def __init__(self, dates, closes):
                self._dates = dates
                self._closes = closes

            def get(self, key):
                return self._dates if key == "date" else self._closes

        mapping_rows = track.track_rows(
            _doc(), series_for=lambda code: {"dates": DATES, "closes": CLOSES},
            horizons=(1,))
        self.assertAlmostEqual(mapping_rows[0]["ret_pct"], 1.0, places=6)
        frame_rows = track.track_rows(
            _doc(), series_for=lambda code: Frame(DATES, CLOSES), horizons=(1,))
        self.assertAlmostEqual(frame_rows[0]["ret_pct"], 1.0, places=6)

    def test_misaligned_series_is_rejected(self):
        rows = track.track_rows(
            _doc(candidates=[{"code": STOCK_CODE}]),
            series_for=lambda code: (DATES, CLOSES[:2]), horizons=(1,))
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["ret_pct"])

    def test_document_day_falls_back_to_screened_at(self):
        doc = _doc(date=None, screened_at=datetime(2026, 1, 6, 8, 52))
        rows = track.track_rows(doc, series_for=_series_for, horizons=(1,))
        self.assertEqual(rows[0]["day"], "2026-01-06")
        self.assertAlmostEqual(rows[0]["ret_pct"], (99.5 - 101.0) / 101.0 * 100.0, places=6)

    def test_document_without_day_yields_no_rows(self):
        self.assertEqual(
            track.track_rows(_doc(date=None, screened_at=None),
                             series_for=_series_for, horizons=(1,)), [])
        self.assertEqual(track.track_rows({}, series_for=_series_for), [])
        self.assertEqual(track.track_rows(None, series_for=_series_for), [])

    def test_document_without_candidates_yields_no_rows(self):
        self.assertEqual(
            track.track_rows(_doc(candidates=None), series_for=_series_for), [])
        self.assertEqual(
            track.track_rows(_doc(candidates={"code": STOCK_CODE}), series_for=_series_for), [])

    def test_bad_candidates_are_skipped_not_fatal(self):
        doc = _doc(candidates=[
            "垃圾",
            {"name": "没有代码"},
            {"code": ""},
            {"code": STOCK_CODE},
        ])
        rows = track.track_rows(doc, series_for=_series_for, horizons=(1,))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["code"], STOCK_CODE)

    def test_horizons_argument_can_be_string(self):
        rows = track.track_rows(_doc(), series_for=_series_for, horizons="1, 5")
        self.assertEqual([row["horizon"] for row in rows], [1, 5, 1, 5])

    def test_horizons_argument_drops_duplicates_and_bad_values(self):
        rows = track.track_rows(
            _doc(candidates=[{"code": STOCK_CODE}]),
            series_for=_series_for, horizons=[5, 5, 0, -3, None, "x", 1])
        self.assertEqual([row["horizon"] for row in rows], [1, 5])


class RecTrackAppendTrackTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "nested", "track.jsonl")

    def _rows(self):
        return track.track_rows(_doc(), series_for=_series_for, horizons=(1,))

    def test_append_creates_parent_directory_and_returns_count(self):
        self.assertFalse(os.path.exists(os.path.dirname(self.path)))
        added = track.append_track(self.path, self._rows())
        self.assertEqual(added, 2)
        self.assertTrue(os.path.isfile(self.path))

    def test_second_run_of_same_batch_adds_nothing(self):
        rows = self._rows()
        self.assertEqual(track.append_track(self.path, rows), 2)
        with open(self.path, encoding="utf-8") as handle:
            first = handle.read()
        self.assertEqual(track.append_track(self.path, rows), 0)
        with open(self.path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), first)

    def test_duplicates_inside_one_batch_are_written_once(self):
        row = self._rows()[0]
        self.assertEqual(track.append_track(self.path, [row, row, dict(row)]), 1)

    def test_bad_rows_are_skipped(self):
        good = self._rows()[0]
        rows = [None, "垃圾", 42, {}, {"day": "2026-01-05"}, good]
        self.assertEqual(track.append_track(self.path, rows), 1)

    def test_none_rows_do_not_create_a_file(self):
        self.assertEqual(track.append_track(self.path, None), 0)
        self.assertFalse(os.path.exists(self.path))
        self.assertFalse(os.path.exists(os.path.dirname(self.path)))

    def test_empty_batch_does_not_create_a_file(self):
        self.assertEqual(track.append_track(self.path, []), 0)
        self.assertFalse(os.path.exists(self.path))

    def test_bad_path_returns_zero(self):
        self.assertEqual(track.append_track(None, self._rows()), 0)
        self.assertEqual(track.append_track("", self._rows()), 0)
        self.assertEqual(track.append_track("   ", self._rows()), 0)

    def test_accepts_generator(self):
        self.assertEqual(track.append_track(self.path, (row for row in self._rows())), 2)

    def test_lines_are_utf8_jsonl_with_trailing_newline(self):
        track.append_track(self.path, self._rows())
        with open(self.path, encoding="utf-8", newline="") as handle:
            text = handle.read()
        self.assertTrue(text.endswith("\n"))
        self.assertNotIn("\r", text)
        self.assertEqual(len(text.splitlines()), 2)
        self.assertIn('"name": "浦发银行"', text)

    def test_appending_to_file_without_trailing_newline_stays_parseable(self):
        rows = self._rows()
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(rows[0], ensure_ascii=False))
        self.assertEqual(track.append_track(self.path, rows[1:]), 1)
        loaded, skipped = track.load_track(self.path)
        self.assertEqual((len(loaded), skipped), (2, 0))

    def test_existing_bad_lines_do_not_block_appending(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("{坏行\n")
        self.assertEqual(track.append_track(self.path, self._rows()), 2)
        loaded, skipped = track.load_track(self.path)
        self.assertEqual((len(loaded), skipped), (2, 1))

    def test_io_error_propagates(self):
        os.makedirs(self.path)  # 路径是个目录，写不进去
        with self.assertRaises(OSError):
            track.append_track(self.path, self._rows())


class RecTrackLoadTrackTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "track.jsonl")

    def test_missing_file_is_empty_not_an_error(self):
        self.assertEqual(track.load_track(self.path), ([], 0))
        self.assertEqual(track.load_track(None), ([], 0))

    def test_roundtrip_preserves_rows_and_key_order(self):
        rows = track.track_rows(_doc(), series_for=_series_for, horizons=(1, 5))
        track.append_track(self.path, rows)
        loaded, skipped = track.load_track(self.path)
        self.assertEqual(skipped, 0)
        self.assertEqual(len(loaded), len(rows))
        self.assertEqual(tuple(loaded[0]), track.TRACK_KEYS)
        self.assertEqual([row["horizon"] for row in loaded], [1, 5, 1, 5])

    def test_bad_lines_count_as_skipped(self):
        good = json.dumps(track.track_rows(_doc(), series_for=_series_for, horizons=(1,))[0])
        with open(self.path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(good + "\n")
            handle.write("{坏行\n")
            handle.write("[1, 2, 3]\n")
            handle.write(json.dumps({"code": "600001"}) + "\n")
            handle.write("\n")
        loaded, skipped = track.load_track(self.path)
        self.assertEqual(len(loaded), 1)
        self.assertEqual(skipped, 3)

    def test_later_line_overrides_earlier_one(self):
        first = dict(track.track_rows(_doc(), series_for=_series_for, horizons=(1,))[0])
        second = dict(first, ret_pct=9.99)
        with open(self.path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(first, ensure_ascii=False) + "\n")
            handle.write(json.dumps(second, ensure_ascii=False) + "\n")
        loaded, skipped = track.load_track(self.path)
        self.assertEqual(skipped, 0)
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0]["ret_pct"], 9.99)

    def test_rows_come_back_in_key_order(self):
        day_two = dict(track.track_rows(_doc(), series_for=_series_for, horizons=(1,))[0],
                       day="2026-01-06")
        day_one = dict(day_two, day="2026-01-05")
        with open(self.path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(day_two, ensure_ascii=False) + "\n")
            handle.write(json.dumps(day_one, ensure_ascii=False) + "\n")
        loaded, _skipped = track.load_track(self.path)
        self.assertEqual([row["day"] for row in loaded],
                         ["2026-01-05", "2026-01-06"])


class RecTrackSummarizeTest(unittest.TestCase):
    def _row(self, horizon, ret, excess=None, **overrides):
        row = {
            "day": "2026-01-05", "code": "600001", "name": None,
            "instrument_type": None, "rank": 1, "tech_score": None,
            "score": None, "can_buy": False, "qty": 0, "price": 100.0,
            "horizon": horizon, "ret_pct": ret, "bench_ret_pct": None,
            "excess_pct": excess,
        }
        row.update(overrides)
        return row

    def test_empty_input(self):
        self.assertEqual(track.summarize([]), {"horizons": []})
        self.assertEqual(track.summarize(None), {"horizons": []})
        self.assertEqual(track.summarize([None, "x", 3]), {"horizons": []})

    def test_horizon_blocks_are_ordered_and_complete(self):
        summary = track.summarize([self._row(5, 1.0), self._row(1, 2.0)])
        self.assertEqual(list(summary), ["horizons", 1, 5])
        self.assertEqual(summary["horizons"], [1, 5])
        self.assertEqual(
            list(summary[1]),
            ["n", "mean_ret", "median_ret", "win_rate",
             "mean_excess", "median_excess", "win_rate_excess", "sample"])

    def test_stats_match_the_rows(self):
        summary = track.summarize(
            [self._row(1, 2.0, 0.5), self._row(1, -1.0, -0.5),
             self._row(1, 3.0, 1.5), self._row(1, 0.0, 0.0)])
        cell = summary[1]
        self.assertEqual(cell["n"], 4)
        self.assertAlmostEqual(cell["mean_ret"], 1.0, places=6)
        self.assertAlmostEqual(cell["median_ret"], 1.0, places=6)
        self.assertAlmostEqual(cell["win_rate"], 0.5, places=4)
        self.assertAlmostEqual(cell["mean_excess"], 0.375, places=6)
        self.assertAlmostEqual(cell["win_rate_excess"], 0.5, places=4)

    def test_none_returns_are_not_counted(self):
        summary = track.summarize(
            [self._row(1, 2.0), self._row(1, None), self._row(1, float("nan"))])
        self.assertEqual(summary[1]["n"], 1)
        self.assertAlmostEqual(summary[1]["mean_ret"], 2.0, places=6)

    def test_horizon_with_no_valid_return_still_appears(self):
        summary = track.summarize([self._row(60, None)])
        self.assertEqual(summary["horizons"], [60])
        self.assertEqual(summary[60]["n"], 0)
        self.assertIsNone(summary[60]["mean_ret"])
        self.assertEqual(summary[60]["sample"], "insufficient")

    def test_min_sample_marks_insufficient(self):
        rows = [self._row(5, 1.0) for _ in range(4)]
        self.assertEqual(track.summarize(rows)[5]["sample"], "insufficient")
        rows.append(self._row(5, 1.0))
        self.assertEqual(track.summarize(rows)[5]["sample"], "ok")
        self.assertEqual(track.summarize(rows, min_sample=6)[5]["sample"], "insufficient")
        self.assertEqual(track.summarize(rows, min_sample=5)[5]["sample"], "ok")

    def test_zero_samples_are_never_reported_as_ok(self):
        summary = track.summarize([self._row(5, None)], min_sample=0)
        self.assertEqual(summary[5]["sample"], "insufficient")

    def test_bad_min_sample_falls_back_to_default(self):
        rows = [self._row(5, 1.0) for _ in range(4)]
        self.assertEqual(track.summarize(rows, min_sample=None)[5]["sample"], "insufficient")
        self.assertEqual(track.summarize(rows, min_sample="x")[5]["sample"], "insufficient")

    def test_invalid_horizon_rows_are_ignored(self):
        rows = [self._row(None, 1.0), self._row(0, 1.0), self._row("x", 1.0),
                self._row(1, 1.0)]
        summary = track.summarize(rows)
        self.assertEqual(summary["horizons"], [1])
        self.assertEqual(summary[1]["n"], 1)

    def test_excess_stats_use_only_rows_with_excess(self):
        summary = track.summarize(
            [self._row(1, 2.0, 1.0), self._row(1, -1.0, None)])
        cell = summary[1]
        self.assertEqual(cell["n"], 2)
        self.assertAlmostEqual(cell["mean_excess"], 1.0, places=6)
        self.assertAlmostEqual(cell["win_rate_excess"], 1.0, places=4)

    def test_survives_json_roundtrip(self):
        summary = track.summarize([self._row(1, 2.0, 1.0)])
        revived = json.loads(json.dumps(summary))
        self.assertEqual(revived["horizons"], [1])
        self.assertEqual(track.format_summary(revived), track.format_summary(summary))


class RecTrackFormatSummaryTest(unittest.TestCase):
    def _summary(self):
        rows = [
            {"day": "2026-01-05", "code": "600001", "horizon": 1,
             "ret_pct": 2.0, "excess_pct": 0.5},
            {"day": "2026-01-06", "code": "600001", "horizon": 1,
             "ret_pct": -1.0, "excess_pct": -0.5},
            {"day": "2026-01-07", "code": "600001", "horizon": 5,
             "ret_pct": None, "excess_pct": None},
        ]
        return track.summarize(rows, min_sample=2)

    def test_empty_summary(self):
        self.assertEqual(track.format_summary({"horizons": []}), track.EMPTY_TEXT)
        self.assertEqual(track.format_summary(None), track.EMPTY_TEXT)
        self.assertEqual(track.format_summary({}), track.EMPTY_TEXT)

    def test_lines_fit_in_100_columns(self):
        text = track.format_summary(self._summary())
        for line in text.splitlines():
            self.assertLessEqual(track._display_width(line), track.LINE_WIDTH,
                                 msg=f"超宽：{line!r}")

    def test_table_has_header_periods_and_total_last(self):
        lines = track.format_summary(self._summary()).splitlines()
        self.assertIn("周期", lines[1])
        self.assertTrue(any("1日" in line for line in lines))
        self.assertTrue(any("5日" in line for line in lines))
        self.assertTrue(lines[-1].startswith("总计"))

    def test_insufficient_sample_is_visible(self):
        lines = track.format_summary(self._summary()).splitlines()
        five_day = [line for line in lines if "5日" in line]
        self.assertEqual(len(five_day), 1)
        self.assertIn("不足", five_day[0])

    def test_missing_numbers_render_as_placeholder(self):
        text = track.format_summary(self._summary())
        five_day = [line for line in text.splitlines() if "5日" in line][0]
        self.assertIn(track.MISSING, five_day)

    def test_total_row_weights_by_sample_count(self):
        text = track.format_summary(self._summary())
        total = text.splitlines()[-1]
        self.assertIn("+0.50", total)   # (2.0 + (-1.0)) / 2

    def test_wide_summary_is_clipped_not_wrapped(self):
        # 手搓一个 n 长到离谱的汇总：整行必须被截断，而不是折成两行。
        summary = {
            "horizons": [1],
            1: {"n": 10 ** 40, "mean_ret": 1.0, "median_ret": 1.0,
                "win_rate": 1.0, "mean_excess": 0.0,
                "win_rate_excess": 1.0, "sample": "ok"},
        }
        lines = track.format_summary(summary).splitlines()
        for line in lines:
            self.assertLessEqual(track._display_width(line), track.LINE_WIDTH)
        self.assertTrue(lines[-1].startswith("总计"))


class RecTrackBadInputTest(unittest.TestCase):
    def test_module_survives_every_bad_document_shape(self):
        bad_docs = [None, "", [], 0, {"date": "不是日期"},
                    {"date": "2026-01-05", "candidates": "不是列表"},
                    {"date": "2026-01-05", "candidates": [None, 1, []]}]
        for doc in bad_docs:
            self.assertEqual(track.track_rows(doc, series_for=_series_for), [],
                             msg=f"doc={doc!r}")

    def test_summarize_survives_bad_rows(self):
        self.assertEqual(track.summarize([None, 1, "x", {}, {"horizon": 1}])["horizons"],
                         [1])

    def test_display_width_counts_cjk_as_two(self):
        self.assertEqual(track._display_width("周期"), 4)
        self.assertEqual(track._display_width("abc"), 3)
        self.assertEqual(track._display_width("1日"), 3)


class RecTrackCalendarTest(unittest.TestCase):
    """交易日历来自基准序列：停牌日不能拿更晚的收盘价凑数。

    第 19 轮的复盘脚本用 IDX000300 的日期序列当日历，出场日 = 日历往后数 n 格
    那一天；该票那天没有 K 线就记「未来数据不足」。这里把这条口径钉住，免得
    有人把「第 n 个交易日」理解成「这只票自己成交的第 n 天」。
    """

    CAL = ["2026-02-02", "2026-02-03", "2026-02-04", "2026-02-05", "2026-02-06"]
    BENCH = [1000.0, 1005.0, 1010.0, 1015.0, 1020.0]
    # 02-03 停牌：该票自己的序列里少了这一天
    GAPPED_DATES = ["2026-02-02", "2026-02-04", "2026-02-05", "2026-02-06"]
    GAPPED_CLOSES = [10.0, 12.0, 13.0, 14.0]

    def _series_for(self, code):
        return list(self.GAPPED_DATES), list(self.GAPPED_CLOSES)

    def _doc(self, day="2026-02-02"):
        return {"date": day, "candidates": [{"code": "600002"}]}

    def test_exit_on_suspension_day_is_none(self):
        rows = track.track_rows(self._doc(), series_for=self._series_for,
                                bench_series=(self.CAL, self.BENCH), horizons=(1,))
        row = rows[0]
        self.assertIsNone(row["ret_pct"])        # 02-03 停牌，不拿 02-04 的 12.0 凑
        self.assertAlmostEqual(row["bench_ret_pct"], 0.5, places=6)
        self.assertIsNone(row["excess_pct"])
        self.assertEqual(row["price"], 10.0)     # 入场仍是文档日收盘

    def test_without_bench_the_stock_series_is_the_calendar(self):
        # 没有基准就只能数该票自己的格子：02-04 的 12.0 成了「第 1 个交易日」。
        rows = track.track_rows(self._doc(), series_for=self._series_for, horizons=(1,))
        self.assertAlmostEqual(rows[0]["ret_pct"], 20.0, places=6)
        self.assertIsNone(rows[0]["bench_ret_pct"])

    def test_exit_beyond_the_calendar_is_none(self):
        # 02-05 是日历第 4 格，+5 已出界；即使该票后面还有 K 线也不能算。
        rows = track.track_rows(self._doc("2026-02-05"), series_for=self._series_for,
                                bench_series=(self.CAL, self.BENCH), horizons=(5,))
        self.assertIsNone(rows[0]["ret_pct"])
        self.assertIsNone(rows[0]["bench_ret_pct"])

    def test_doc_day_absent_from_bench_falls_back_to_stock_series(self):
        rows = track.track_rows(self._doc(), series_for=self._series_for,
                                bench_series=(self.CAL[1:], self.BENCH[1:]),
                                horizons=(1,))
        row = rows[0]
        self.assertIsNone(row["bench_ret_pct"])  # 基准日历上没有 02-02
        self.assertAlmostEqual(row["ret_pct"], 20.0, places=6)

    def test_suspended_entry_day_still_emits_row(self):
        doc = {"date": "2026-02-03", "candidates": [{"code": "600002"}]}
        rows = track.track_rows(doc, series_for=self._series_for,
                                bench_series=(self.CAL, self.BENCH), horizons=(1,))
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["price"])
        self.assertIsNone(rows[0]["ret_pct"])
        self.assertAlmostEqual(rows[0]["bench_ret_pct"], 0.497512, places=5)


class RecTrackMergeTrackTest(unittest.TestCase):
    """``merge_track``：允许覆盖（补到期数据），但绝不冲掉已测出的收益。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "nested", "track.jsonl")

    def _row(self, horizon=1, ret=None, code="600000", day="2026-02-02"):
        row = {key: None for key in track.TRACK_KEYS}
        row.update({"day": day, "code": code, "horizon": horizon, "ret_pct": ret})
        return row

    def test_creates_file_and_counts_added(self):
        stats = track.merge_track(self.path, [self._row(ret=1.5)])
        self.assertEqual(stats["added"], 1)
        self.assertEqual(stats["total"], 1)
        rows, skipped = track.load_track(self.path)
        self.assertEqual(skipped, 0)
        self.assertAlmostEqual(rows[0]["ret_pct"], 1.5)

    def test_none_is_upgraded_to_measured_value(self):
        track.merge_track(self.path, [self._row(ret=None)])
        stats = track.merge_track(self.path, [self._row(ret=2.5)])
        self.assertEqual(stats["updated"], 1)
        rows, _ = track.load_track(self.path)
        self.assertAlmostEqual(rows[0]["ret_pct"], 2.5)

    def test_measured_value_is_never_overwritten_by_none(self):
        track.merge_track(self.path, [self._row(ret=3.0)])
        stats = track.merge_track(self.path, [self._row(ret=None)])
        self.assertEqual(stats["kept"], 1)
        self.assertEqual(stats["updated"], 0)
        rows, _ = track.load_track(self.path)
        self.assertAlmostEqual(rows[0]["ret_pct"], 3.0)

    def test_rebuild_is_idempotent(self):
        rows = [self._row(ret=1.0), self._row(code="600002", ret=-2.0)]
        track.merge_track(self.path, rows)
        stats = track.merge_track(self.path, rows)
        self.assertEqual(stats["total"], 2)
        self.assertEqual(stats["added"], 0)
        self.assertEqual(track.load_track(self.path)[1], 0)

    def test_bad_lines_are_cleaned_up_on_rebuild(self):
        track.merge_track(self.path, [self._row(ret=1.0)])
        with open(self.path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write("{not json\n")
        self.assertEqual(track.load_track(self.path)[1], 1)
        track.merge_track(self.path, [self._row(ret=1.0)])
        self.assertEqual(track.load_track(self.path)[1], 0)

    def test_empty_rows_keeps_existing_file(self):
        track.merge_track(self.path, [self._row(ret=1.0)])
        stats = track.merge_track(self.path, [])
        self.assertEqual(stats["total"], 1)
        self.assertEqual(len(track.load_track(self.path)[0]), 1)

    def test_bad_path_returns_zero_stats(self):
        stats = track.merge_track(None, [self._row(ret=1.0)])
        self.assertEqual(stats["total"], 0)


# ---------------------------------------------------------------------------
# 汇总增强：median_excess / group_rows / format_median_excess_line
# 类名统一 TrackSummaryExtra 前缀：test_suite_integrity 要求全仓库 TestCase 类名唯一。
# ---------------------------------------------------------------------------


class TrackSummaryExtraMedianExcessTest(unittest.TestCase):
    """``median_excess``：真正的逐位中位数，不是均值的别名。"""

    def _row(self, horizon, ret=None, excess=None):
        return {
            "day": "2026-03-02", "code": "600010", "name": None,
            "instrument_type": "stock", "rank": 1, "tech_score": None,
            "score": None, "can_buy": True, "qty": 100, "price": 10.0,
            "horizon": horizon, "ret_pct": ret, "bench_ret_pct": None,
            "excess_pct": excess,
        }

    def test_matches_statistics_median_not_the_mean(self):
        values = [1.0, 2.0, 100.0]   # 中位数 2.0，均值 34.33…，两者必须明显不同
        cell = track.summarize(
            [self._row(1, ret=value, excess=value) for value in values])[1]
        self.assertEqual(cell["median_excess"], statistics.median(values))
        self.assertEqual(cell["median_excess"], 2.0)
        self.assertAlmostEqual(cell["mean_excess"], 34.333333, places=6)
        self.assertNotEqual(cell["median_excess"], round(cell["mean_excess"], 6))

    def test_even_sample_uses_the_middle_two(self):
        values = [-0.5, 0.0, 2.0, 100.0]   # 中位数 (0.0+2.0)/2，均值 25.375
        cell = track.summarize(
            [self._row(5, ret=1.0, excess=value) for value in values])[5]
        self.assertEqual(cell["median_excess"], statistics.median(values))
        self.assertEqual(cell["median_excess"], 1.0)
        self.assertAlmostEqual(cell["mean_excess"], 25.375, places=6)

    def test_key_sits_right_after_mean_excess(self):
        keys = list(track.summarize([self._row(1, 1.0, 0.5)])[1])
        position = keys.index("median_excess")
        self.assertEqual(keys[position - 1], "mean_excess")
        self.assertEqual(keys[position + 1], "win_rate_excess")
        self.assertEqual(
            keys, ["n", "mean_ret", "median_ret", "win_rate", "mean_excess",
                   "median_excess", "win_rate_excess", "sample"])

    def test_missing_excess_is_none_but_ret_stats_still_count(self):
        # excess_pct 全为 None：中位数是 None（不是 0），n / 均值仍按 ret_pct 算。
        rows = [self._row(1, ret=value, excess=None) for value in (1.0, 2.0, 3.0)]
        cell = track.summarize(rows, min_sample=1)[1]
        self.assertIsNone(cell["median_excess"])
        self.assertIsNone(cell["mean_excess"])
        self.assertEqual(cell["n"], 3)
        self.assertAlmostEqual(cell["mean_ret"], 2.0, places=6)
        self.assertAlmostEqual(cell["median_ret"], 2.0, places=6)
        self.assertEqual(cell["sample"], "ok")

    def test_mixed_none_excess_is_ignored(self):
        # 只算有超额的行（1.0 与 3.0）；n 仍按 ret_pct 的三行算。
        rows = [self._row(10, ret=1.0, excess=1.0),
                self._row(10, ret=5.0, excess=None),
                self._row(10, ret=9.0, excess=3.0)]
        cell = track.summarize(rows, min_sample=1)[10]
        self.assertEqual(cell["n"], 3)
        self.assertEqual(cell["median_excess"], 2.0)
        self.assertAlmostEqual(cell["mean_excess"], 2.0, places=6)


class TrackSummaryExtraGroupRowsTest(unittest.TestCase):
    """``group_rows``：只收 Mapping、脏值进 unknown、组名升序且 unknown 最后。"""

    def test_normal_groups_are_sorted(self):
        rows = [
            {"code": "A", "instrument_type": "stock"},
            {"code": "B", "instrument_type": "etf"},
            {"code": "C", "instrument_type": "stock"},
        ]
        groups = track.group_rows(rows)
        self.assertIs(type(groups), dict)      # 普通 dict 而不是 defaultdict
        self.assertEqual(list(groups), ["etf", "stock"])
        self.assertEqual([row["code"] for row in groups["stock"]], ["A", "C"])
        self.assertEqual([row["code"] for row in groups["etf"]], ["B"])

    def test_missing_key_goes_to_unknown_and_stays_last(self):
        rows = [
            {"code": "A", "instrument_type": "zzz"},     # 字典序在 unknown 之后
            {"code": "B"},                               # 缺键
            {"code": "C", "instrument_type": ""},        # 空串
            {"code": "D", "instrument_type": "   "},     # 空白
            {"code": "E", "instrument_type": 3},         # 非字符串
            {"code": "F", "instrument_type": None},      # None
            {"code": "G", "instrument_type": ["x"]},     # 非字符串容器
        ]
        groups = track.group_rows(rows)
        self.assertEqual(list(groups), ["zzz", "unknown"])
        self.assertEqual([row["code"] for row in groups["unknown"]],
                         ["B", "C", "D", "E", "F", "G"])

    def test_dirty_rows_do_not_raise(self):
        rows = [None, "2026-01-05", 3, [], {"code": "A", "instrument_type": "stock"}]
        groups = track.group_rows(rows)
        self.assertEqual(list(groups), ["stock"])
        self.assertEqual(len(groups["stock"]), 1)
        self.assertEqual(track.group_rows([None, "x", 1]), {})

    def test_custom_group_by_key(self):
        rows = [{"market": "sh"}, {"market": "sz"}, {"market": "sh"},
                {"instrument_type": "stock"}]
        groups = track.group_rows(rows, group_by="market")
        self.assertEqual(list(groups), ["sh", "sz", "unknown"])
        self.assertEqual(len(groups["sh"]), 2)
        self.assertEqual(len(groups["unknown"]), 1)

    def test_rows_are_returned_by_reference_and_not_modified(self):
        row = {"code": "A", "instrument_type": "stock"}
        before = dict(row)
        groups = track.group_rows([row])
        self.assertIs(groups["stock"][0], row)   # 原引用，不是复制
        self.assertEqual(row, before)            # 没有写回任何键

    def test_empty_and_non_batch_input(self):
        self.assertEqual(track.group_rows([]), {})
        self.assertEqual(track.group_rows(None), {})
        # 单个 dict 是「一行」，不是「一批行」，按空批处理。
        self.assertEqual(track.group_rows({"instrument_type": "stock"}), {})


class TrackSummaryExtraFormatLineTest(unittest.TestCase):
    """``format_median_excess_line``：一行、带符号、缺值是 ``-``、超宽截断。"""

    def _summary(self, values):
        summary = {"horizons": list(values)}
        for horizon, value in values.items():
            summary[horizon] = {"n": 10, "median_excess": value}
        return summary

    def test_formats_all_periods_with_signs(self):
        line = track.format_median_excess_line(self._summary(
            {1: 0.42, 5: 0.61, 10: 0.88, 20: -0.30, 60: -0.95}))
        self.assertEqual(
            line,
            "超额中位数：1 日 +0.42 ｜ 5 日 +0.61 ｜ 10 日 +0.88"
            " ｜ 20 日 -0.30 ｜ 60 日 -0.95")
        self.assertIn("+0.42", line)
        self.assertIn("-0.95", line)

    def test_none_value_renders_as_the_placeholder(self):
        line = track.format_median_excess_line(self._summary({1: None}))
        self.assertEqual(line, f"超额中位数：1 日 {track.MISSING}")

    def test_empty_summary_returns_empty_string(self):
        self.assertEqual(track.format_median_excess_line(None), "")
        self.assertEqual(track.format_median_excess_line({}), "")
        self.assertEqual(track.format_median_excess_line({"horizons": []}), "")

    def test_long_line_is_clipped_to_line_width(self):
        values = {horizon: 1234.5678 for horizon in range(1, 41)}
        line = track.format_median_excess_line(self._summary(values))
        self.assertLessEqual(track._display_width(line), track.LINE_WIDTH)
        self.assertTrue(line.endswith("…"))    # 确实截断了，而不是恰好没超
        self.assertTrue(line.startswith("超额中位数："))

    def test_json_roundtrip_string_keys(self):
        summary = json.loads(json.dumps(self._summary({1: 0.42, 5: -0.61})))
        line = track.format_median_excess_line(summary)
        self.assertIn("+0.42", line)
        self.assertIn("-0.61", line)

    def test_periods_follow_summary_horizons(self):
        # 复用 _summary_horizons：乱序 / 字符串 / 重复的 horizons 归一成升序。
        summary = {"horizons": ["60", 1, 5, "1"],
                   1: {"median_excess": 1.0},
                   5: {"median_excess": 5.0},
                   60: {"median_excess": 60.0}}
        self.assertEqual(
            track.format_median_excess_line(summary),
            "超额中位数：1 日 +1.00 ｜ 5 日 +5.00 ｜ 60 日 +60.00")


if __name__ == "__main__":
    unittest.main()
