"""exposure_plans 的离线单测：不连 Mongo、不联网，日期和 K 线全部是假的。

覆盖重点：
- 五种规则各自的数值边界（回撤分档、波动率夹取、均线排列、regime 映射）；
- normalize_plan / write_plan / read_plan 的清洗口径（排序、去重、夹取、LF）；
- CLI 的退出码与文件产出（load_index_frame 全部打桩）。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from datetime import date, timedelta
from unittest import mock

from backend.scripts import exposure_plans as plans

START = "2024-01-02"


def _days(count: int, start: str = START) -> list[str]:
    first = date.fromisoformat(start)
    return [(first + timedelta(days=offset)).isoformat() for offset in range(count)]


def _run(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = plans.main(argv)
    return code, out.getvalue(), err.getvalue()


class _RecordsFrame:
    """模拟 load_bars 返回的 DataFrame，只走 to_dict("records") 这一条分支。"""

    def __init__(self, rows):
        self._rows = list(rows)
        self.orient = None

    def to_dict(self, orient="records"):
        self.orient = orient
        return list(self._rows)


class ExposurePlanConstantsTest(unittest.TestCase):
    def test_index_and_modes(self):
        self.assertEqual(plans.INDEX_CODE, "000300")
        self.assertEqual(plans.INDEX_KEY, "IDX000300")
        self.assertEqual(plans.MODES, ("constant", "regime", "drawdown", "vol", "ma"))

    def test_default_ratios(self):
        self.assertEqual(
            plans.DEFAULT_RATIOS,
            {"进攻": 1.00, "中性": 0.65, "防御": 0.35, "未知": 0.65},
        )


class ExposurePlanConstantTest(unittest.TestCase):
    def test_shape_and_values(self):
        days = ["2024-01-02", "2024-01-03"]
        points = plans.plan_constant(0.72, days)
        self.assertEqual(points, [("2024-01-02", 0.72), ("2024-01-03", 0.72)])
        self.assertIsInstance(points[0], tuple)

    def test_empty_days(self):
        self.assertEqual(plans.plan_constant(0.5, []), [])

    def test_ratio_clamped(self):
        days = [START]
        self.assertEqual(plans.plan_constant(-1.5, days), [(START, 0.0)])
        self.assertEqual(plans.plan_constant(3.0, days), [(START, 1.0)])

    def test_ratio_not_rounded(self):
        points = plans.plan_constant(0.7234, [START])
        self.assertEqual(points[0][1], 0.7234)

    def test_invalid_ratio_falls_back_to_neutral(self):
        for bad in (None, "abc", float("nan"), float("inf"), True):
            with self.subTest(bad=bad):
                points = plans.plan_constant(bad, [START])
                self.assertEqual(points, [(START, 0.65)])

    def test_keeps_input_order(self):
        days = ["2024-01-03", "2024-01-02"]
        self.assertEqual([day for day, _ in plans.plan_constant(0.5, days)], days)

    def test_drops_non_iso_days(self):
        points = plans.plan_constant(0.5, ["2024-01-02", "2024/01/03", "bad"])
        self.assertEqual(points, [("2024-01-02", 0.5)])


class ExposurePlanNormalizeTest(unittest.TestCase):
    def test_list_input(self):
        points = plans.normalize_plan([("2024-01-02", 0.5), ("2024-01-03", 1)])
        self.assertEqual(points, [("2024-01-02", 0.5), ("2024-01-03", 1.0)])
        self.assertIsInstance(points[0][1], float)

    def test_dict_input(self):
        payload = {"name": "x", "points": [("2024-01-02", 0.5)]}
        self.assertEqual(plans.normalize_plan(payload), [("2024-01-02", 0.5)])

    def test_json_style_lists(self):
        points = plans.normalize_plan([["2024-01-02", 0.5]])
        self.assertEqual(points, [("2024-01-02", 0.5)])

    def test_dict_entries(self):
        points = plans.normalize_plan([{"date": "2024-01-02", "ratio": 0.5}])
        self.assertEqual(points, [("2024-01-02", 0.5)])

    def test_unsorted_input_is_sorted(self):
        points = plans.normalize_plan(
            [("2024-01-04", 0.4), ("2024-01-02", 0.2), ("2024-01-03", 0.3)]
        )
        self.assertEqual(
            points,
            [("2024-01-02", 0.2), ("2024-01-03", 0.3), ("2024-01-04", 0.4)],
        )

    def test_duplicate_dates_last_wins(self):
        points = plans.normalize_plan(
            [("2024-01-02", 0.2), ("2024-01-02", 0.8), ("2024-01-02", 0.5)]
        )
        self.assertEqual(points, [("2024-01-02", 0.5)])

    def test_duplicate_with_invalid_ratio_keeps_previous(self):
        points = plans.normalize_plan(
            [("2024-01-02", 0.4), ("2024-01-02", "nope")]
        )
        self.assertEqual(points, [("2024-01-02", 0.4)])

    def test_clamps_out_of_range(self):
        points = plans.normalize_plan(
            [
                ("2024-01-02", -0.5),
                ("2024-01-03", 1.5),
                ("2024-01-04", 0.0),
                ("2024-01-05", 1.0),
            ]
        )
        self.assertEqual(
            points,
            [
                ("2024-01-02", 0.0),
                ("2024-01-03", 1.0),
                ("2024-01-04", 0.0),
                ("2024-01-05", 1.0),
            ],
        )

    def test_drops_non_iso_dates(self):
        points = plans.normalize_plan(
            [("2024/01/02", 0.5), ("2024-1-3", 0.5), ("2024-01-04", 0.5)]
        )
        self.assertEqual(points, [("2024-01-04", 0.5)])

    def test_drops_bad_ratio_types(self):
        points = plans.normalize_plan(
            [
                ("2024-01-02", None),
                ("2024-01-03", "abc"),
                ("2024-01-04", float("nan")),
                ("2024-01-05", float("inf")),
                ("2024-01-06", True),
            ]
        )
        self.assertEqual(points, [])

    def test_coerces_numeric_strings(self):
        points = plans.normalize_plan([("2024-01-02", "0.5")])
        self.assertEqual(points, [("2024-01-02", 0.5)])
        self.assertIsInstance(points[0][1], float)

    def test_accepts_date_objects_and_timestamps(self):
        points = plans.normalize_plan(
            [
                (date(2024, 1, 2), 0.5),
                ("2024-01-03T09:30:00", 0.6),
            ]
        )
        self.assertEqual(points, [("2024-01-02", 0.5), ("2024-01-03", 0.6)])

    def test_none_and_garbage_input(self):
        for bad in (None, "2024-01-02", b"x", 42, object()):
            with self.subTest(bad=bad):
                self.assertEqual(plans.normalize_plan(bad), [])

    def test_accepts_generators(self):
        points = plans.normalize_plan((item for item in [("2024-01-02", 0.5)]))
        self.assertEqual(points, [("2024-01-02", 0.5)])

    def test_skips_malformed_entries(self):
        points = plans.normalize_plan(
            [None, ("2024-01-02",), ("2024-01-03", 0.5, "extra"), ("2024-01-04", 0.4)]
        )
        self.assertEqual(points, [("2024-01-04", 0.4)])

    def test_does_not_round(self):
        points = plans.normalize_plan([("2024-01-02", 0.72345)])
        self.assertEqual(points[0][1], 0.72345)


class ExposurePlanDrawdownTest(unittest.TestCase):
    def _series(self):
        days = _days(8)
        closes = [100.0, 100.0, 100.0, 100.0, 95.0, 90.0, 80.0, 100.0]
        return days, list(zip(days, closes))

    def test_bucket_transitions(self):
        days, bars = self._series()
        ratios = [ratio for _, ratio in plans.plan_by_drawdown(days, bars, window=4)]
        self.assertEqual(
            ratios, [0.65, 0.65, 0.65, 0.90, 0.65, 0.35, 0.15, 0.90]
        )

    def test_boundaries_fall_into_more_defensive_bucket(self):
        days, bars = self._series()
        ratios = [ratio for _, ratio in plans.plan_by_drawdown(days, bars, window=4)]
        # 回撤恰好 5% / 10% / 20% 时不算「小于」，落到下一档。
        self.assertEqual(ratios[4], 0.65)
        self.assertEqual(ratios[5], 0.35)
        self.assertEqual(ratios[6], 0.15)

    def test_warmup_default(self):
        days, bars = self._series()
        ratios = [ratio for _, ratio in plans.plan_by_drawdown(days, bars, window=4)]
        self.assertEqual(ratios[:3], [0.65, 0.65, 0.65])

    def test_uses_last_bar_on_or_before_day(self):
        bars = [("2024-01-02", 100.0), ("2024-01-03", 100.0), ("2024-01-04", 100.0)]
        # 周六没有 bar，应沿用 01-04 的收盘；01-01 在序列之前，属于热身期。
        ratios = plans.plan_by_drawdown(["2024-01-01", "2024-01-06"], bars, window=2)
        self.assertEqual(ratios, [("2024-01-01", 0.65), ("2024-01-06", 0.90)])

    def test_empty_bars_are_all_neutral(self):
        days = _days(3)
        self.assertEqual(plans.plan_by_drawdown(days, []), [(day, 0.65) for day in days])

    def test_invalid_window_falls_back(self):
        days = _days(3)
        bars = list(zip(days, [100.0, 100.0, 100.0]))
        self.assertEqual(
            plans.plan_by_drawdown(days, bars, window=0),
            [(day, 0.65) for day in days],
        )

    def test_invalid_bar_rows_are_skipped(self):
        days = _days(5)
        bars = [
            (days[0], 100.0),
            (days[1], None),
            (days[2], 100.0),
            ("2024/01/05", 100.0),
            (days[4], 100.0),
        ]
        ratios = [ratio for _, ratio in plans.plan_by_drawdown(days, bars, window=3)]
        self.assertEqual(ratios, [0.65, 0.65, 0.65, 0.65, 0.90])

    def test_duplicate_bar_dates_last_wins(self):
        bars = [
            ("2024-01-02", 100.0),
            ("2024-01-02", 50.0),
            ("2024-01-03", 50.0),
        ]
        ratios = plans.plan_by_drawdown(["2024-01-03"], bars, window=2)
        self.assertEqual(ratios, [("2024-01-03", 0.90)])

    def test_does_not_round(self):
        days, bars = self._series()
        ratio = plans.plan_by_drawdown(days, bars, window=4)[4][1]
        self.assertEqual(ratio, 0.65)


class ExposurePlanVolTest(unittest.TestCase):
    def _alternating(self, count: int = 22):
        days = _days(count)
        bars = [(day, 100.0 if index % 2 == 0 else 101.0) for index, day in enumerate(days)]
        return days, bars

    def test_alternating_series_gives_stable_ratio(self):
        days, bars = self._alternating()
        points = plans.plan_by_vol(days, bars, window=20)
        self.assertEqual([ratio for _, ratio in points[:20]], [0.65] * 20)
        self.assertAlmostEqual(points[-1][1], 0.9255827877552693, places=6)

    def test_ratio_stays_inside_bounds(self):
        days, bars = self._alternating()
        ratios = [ratio for _, ratio in plans.plan_by_vol(days, bars)]
        self.assertTrue(all(0.20 <= ratio <= 1.00 for ratio in ratios))

    def test_tiny_vol_clamps_to_full(self):
        days = _days(22)
        bars = [(day, 100.0 + 0.001 * index) for index, day in enumerate(days)]
        self.assertEqual(plans.plan_by_vol(days, bars)[-1][1], 1.0)

    def test_huge_vol_clamps_to_floor(self):
        days = _days(22)
        bars = [(day, 100.0 if index % 2 == 0 else 300.0) for index, day in enumerate(days)]
        self.assertEqual(plans.plan_by_vol(days, bars)[-1][1], 0.20)

    def test_flat_series_has_zero_vol(self):
        days = _days(22)
        bars = [(day, 100.0) for day in days]
        self.assertEqual(plans.plan_by_vol(days, bars)[-1][1], 1.0)

    def test_warmup_default(self):
        days, bars = self._alternating(20)
        points = plans.plan_by_vol(days, bars, window=20)
        self.assertEqual([ratio for _, ratio in points], [0.65] * 20)

    def test_window_two(self):
        days = _days(3)
        bars = [(days[0], 100.0), (days[1], 110.0), (days[2], 100.0)]
        points = plans.plan_by_vol(days, bars, window=2)
        self.assertEqual([ratio for _, ratio in points[:2]], [0.65, 0.65])
        self.assertEqual(points[-1][1], 0.20)

    def test_target_scales_ratio(self):
        days, bars = self._alternating()
        default_ratio = plans.plan_by_vol(days, bars)[-1][1]
        small_target = plans.plan_by_vol(days, bars, target=0.05)[-1][1]
        self.assertAlmostEqual(small_target, default_ratio / 3.0, places=9)

    def test_invalid_target_falls_back_to_default(self):
        days, bars = self._alternating()
        default_ratio = plans.plan_by_vol(days, bars)[-1][1]
        self.assertEqual(plans.plan_by_vol(days, bars, target=None)[-1][1], default_ratio)

    def test_invalid_window_falls_back(self):
        days, bars = self._alternating()
        self.assertEqual(plans.plan_by_vol(days, bars, window=1)[-1][1], 0.65)

    def test_empty_bars_are_all_neutral(self):
        days = _days(3)
        self.assertEqual(plans.plan_by_vol(days, []), [(day, 0.65) for day in days])


class ExposurePlanMaTest(unittest.TestCase):
    def test_uptrend_is_full(self):
        days = _days(7)
        closes = [100.0, 101.0, 102.0, 103.0, 104.0, 105.0, 106.0]
        ratios = [
            ratio for _, ratio in plans.plan_by_ma(days, list(zip(days, closes)), 3, 5)
        ]
        self.assertEqual(ratios, [0.65, 0.65, 0.65, 0.65, 0.90, 0.90, 0.90])

    def test_downtrend_is_defensive(self):
        days = _days(7)
        closes = [200.0, 199.0, 198.0, 197.0, 196.0, 195.0, 194.0]
        ratios = [
            ratio for _, ratio in plans.plan_by_ma(days, list(zip(days, closes)), 3, 5)
        ]
        self.assertEqual(ratios, [0.65, 0.65, 0.65, 0.65, 0.35, 0.35, 0.35])

    def test_mixed_is_neutral(self):
        days = _days(5)
        closes = [200.0, 190.0, 180.0, 170.0, 176.0]
        ratios = [
            ratio for _, ratio in plans.plan_by_ma(days, list(zip(days, closes)), 3, 5)
        ]
        # 反弹后 close 站上快线，但快线仍在慢线下方 —— 不算多头排列。
        self.assertEqual(ratios, [0.65] * 5)

    def test_warmup_default(self):
        days = _days(4)
        closes = [100.0, 101.0, 102.0, 103.0]
        ratios = [
            ratio for _, ratio in plans.plan_by_ma(days, list(zip(days, closes)), 3, 5)
        ]
        self.assertEqual(ratios, [0.65] * 4)

    def test_flat_series_is_neutral(self):
        days = _days(7)
        bars = [(day, 100.0) for day in days]
        ratios = [ratio for _, ratio in plans.plan_by_ma(days, bars, 3, 5)]
        self.assertEqual(ratios, [0.65] * 7)

    def test_custom_windows(self):
        days = _days(4)
        closes = [100.0, 101.0, 102.0, 103.0]
        ratios = [
            ratio for _, ratio in plans.plan_by_ma(days, list(zip(days, closes)), 2, 3)
        ]
        self.assertEqual(ratios, [0.65, 0.65, 0.90, 0.90])

    def test_default_windows(self):
        days = _days(60)
        closes = [100.0 + index for index in range(60)]
        ratios = [
            ratio for _, ratio in plans.plan_by_ma(days, list(zip(days, closes)))
        ]
        self.assertEqual(ratios[:59], [0.65] * 59)
        self.assertEqual(ratios[-1], 0.90)

    def test_empty_bars_are_all_neutral(self):
        days = _days(3)
        self.assertEqual(plans.plan_by_ma(days, []), [(day, 0.65) for day in days])


class ExposurePlanRegimeTest(unittest.TestCase):
    DAYS = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]

    def test_default_mapping(self):
        table = dict(zip(self.DAYS, ["进攻", "中性", "防御", "未知"]))

        def fake(day):
            return {"regime": table[day]}

        with mock.patch(
            "backend.engine.market_regime.regime_as_of", side_effect=fake
        ):
            points = plans.plan_by_regime(self.DAYS)
        self.assertEqual(
            [ratio for _, ratio in points], [1.00, 0.65, 0.35, 0.65]
        )

    def test_custom_mapping_merges_defaults(self):
        def fake(day):
            return {"regime": "进攻"}

        with mock.patch(
            "backend.engine.market_regime.regime_as_of", side_effect=fake
        ):
            points = plans.plan_by_regime(self.DAYS, {"进攻": 0.90})
        self.assertEqual([ratio for _, ratio in points], [0.90] * 4)

    def test_missing_regime_keys_use_unknown(self):
        values = [{}, {"regime": None}, {"regime": ""}, {"breadth": 0.4}]

        def fake(day):
            return values[self.DAYS.index(day)]

        with mock.patch("backend.engine.market_regime.regime_as_of", side_effect=fake):
            points = plans.plan_by_regime(self.DAYS)
        self.assertEqual([ratio for _, ratio in points], [0.65] * 4)

    def test_raising_getter_uses_unknown_ratio(self):
        def fake(day):
            if day == self.DAYS[1]:
                raise RuntimeError("no breadth")
            return {"regime": "进攻"}

        with mock.patch("backend.engine.market_regime.regime_as_of", side_effect=fake):
            points = plans.plan_by_regime(self.DAYS)
        self.assertEqual([ratio for _, ratio in points], [1.00, 0.65, 1.00, 1.00])

    def test_unknown_regime_name_uses_unknown_ratio(self):
        with mock.patch(
            "backend.engine.market_regime.regime_as_of",
            return_value={"regime": "狂热"},
        ):
            points = plans.plan_by_regime(self.DAYS[:1])
        self.assertEqual(points, [(self.DAYS[0], 0.65)])

    def test_string_return_is_accepted(self):
        with mock.patch(
            "backend.engine.market_regime.regime_as_of", return_value="防御"
        ):
            points = plans.plan_by_regime(self.DAYS[:2])
        self.assertEqual([ratio for _, ratio in points], [0.35, 0.35])

    def test_calls_getter_once_per_day(self):
        with mock.patch(
            "backend.engine.market_regime.regime_as_of",
            return_value={"regime": "中性"},
        ) as getter:
            plans.plan_by_regime(self.DAYS)
        self.assertEqual(getter.call_count, len(self.DAYS))
        self.assertEqual(
            [call.args[0] for call in getter.call_args_list], self.DAYS
        )

    def test_mapping_can_override_unknown(self):
        def fake(day):
            raise ValueError("boom")

        with mock.patch("backend.engine.market_regime.regime_as_of", side_effect=fake):
            points = plans.plan_by_regime(self.DAYS[:2], {"未知": 0.40})
        self.assertEqual([ratio for _, ratio in points], [0.40, 0.40])

    def test_invalid_mapping_values_are_ignored(self):
        with mock.patch(
            "backend.engine.market_regime.regime_as_of",
            return_value={"regime": "进攻"},
        ):
            points = plans.plan_by_regime(self.DAYS[:1], {"进攻": "abc"})
        self.assertEqual(points, [(self.DAYS[0], 1.00)])

    def test_empty_days_never_calls_getter(self):
        with mock.patch(
            "backend.engine.market_regime.regime_as_of",
            return_value={"regime": "进攻"},
        ) as getter:
            self.assertEqual(plans.plan_by_regime([]), [])
        self.assertFalse(getter.called)


class ExposurePlanIoTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="exposure_plans_io_")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _path(self, name: str = "plan.json") -> str:
        return os.path.join(self.tmp, name)

    def test_round_trip(self):
        path = self._path()
        written = plans.write_plan(
            path, "regime", [("2024-01-03", 0.72), ("2024-01-02", 1.0)]
        )
        self.assertEqual(written, 2)
        self.assertEqual(
            plans.read_plan(path),
            ("regime", [("2024-01-02", 1.0), ("2024-01-03", 0.72)]),
        )

    def test_json_has_exactly_two_keys(self):
        path = self._path()
        plans.write_plan(path, "x", [("2024-01-02", 0.5)])
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        self.assertEqual(sorted(payload), ["name", "points"])
        self.assertEqual(payload["name"], "x")
        self.assertEqual(payload["points"], [["2024-01-02", 0.5]])

    def test_ratios_rounded_to_two_decimals(self):
        path = self._path()
        plans.write_plan(
            path, "x", [("2024-01-02", 0.7234), ("2024-01-03", 0.9876)]
        )
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        self.assertEqual(payload["points"][0][1], 0.72)
        self.assertEqual(payload["points"][1][1], 0.99)

    def test_lf_only(self):
        path = self._path()
        plans.write_plan(path, "x", [("2024-01-02", 0.5)])
        with open(path, "rb") as handle:
            data = handle.read()
        self.assertNotIn(b"\r", data)
        self.assertTrue(data.endswith(b"\n"))

    def test_creates_parent_dirs(self):
        path = os.path.join(self.tmp, "nested", "deeper", "plan.json")
        plans.write_plan(path, "x", [("2024-01-02", 0.5)])
        self.assertTrue(os.path.isfile(path))

    def test_write_normalizes_points(self):
        path = self._path()
        written = plans.write_plan(
            path,
            "x",
            [
                ("2024-01-03", 1.5),
                ("2024-01-02", 0.5),
                ("2024-01-03", 0.3),
                ("2024/01/04", 0.9),
            ],
        )
        self.assertEqual(written, 2)
        self.assertEqual(
            plans.read_plan(path),
            ("x", [("2024-01-02", 0.5), ("2024-01-03", 0.3)]),
        )

    def test_empty_plan(self):
        path = self._path()
        self.assertEqual(plans.write_plan(path, "empty", []), 0)
        self.assertEqual(plans.read_plan(path), ("empty", []))

    def test_read_missing_file_raises(self):
        with self.assertRaises(ValueError) as ctx:
            plans.read_plan(self._path("missing.json"))
        self.assertIn("missing.json", str(ctx.exception))

    def test_read_broken_json_raises(self):
        path = self._path()
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("{not json")
        with self.assertRaises(ValueError):
            plans.read_plan(path)

    def test_read_non_utf8_raises(self):
        path = self._path()
        with open(path, "wb") as handle:
            handle.write(b"\xff\xfe\x00\x00")
        with self.assertRaises(ValueError):
            plans.read_plan(path)

    def test_read_wrong_shape_raises(self):
        payloads = [
            "[]",
            '"x"',
            '{"points": []}',
            '{"name": 1, "points": []}',
            '{"name": "x", "points": {}}',
            '{"name": "x", "points": [["2024-01-02"]]}',
            '{"name": "x", "points": [["2024-01-02", "abc"]]}',
            '{"name": "x", "points": [["2024/01/02", 0.5]]}',
            '{"name": "x", "points": [[1, 0.5]]}',
        ]
        for index, payload in enumerate(payloads):
            with self.subTest(payload=payload):
                path = self._path("bad_%d.json" % index)
                with open(path, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(payload)
                with self.assertRaises(ValueError):
                    plans.read_plan(path)

    def test_read_clamps_out_of_range(self):
        path = self._path()
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(
                {"name": "x", "points": [["2024-01-02", 1.5], ["2024-01-03", -0.2]]},
                handle,
            )
        self.assertEqual(
            plans.read_plan(path),
            ("x", [("2024-01-02", 1.0), ("2024-01-03", 0.0)]),
        )

    def test_write_accepts_dict_points(self):
        path = self._path()
        written = plans.write_plan(path, "x", {"points": [["2024-01-02", 0.5]]})
        self.assertEqual(written, 1)
        self.assertEqual(plans.read_plan(path), ("x", [("2024-01-02", 0.5)]))


class ExposurePlanFormatTest(unittest.TestCase):
    def test_format_text(self):
        points = [("2024-01-02", 0.5), ("2024-01-03", 0.7)]
        self.assertEqual(
            plans.format_plan("x", points),
            "plan x (mean 0.60, min 0.50, max 0.70, 2 points)",
        )

    def test_format_empty(self):
        self.assertEqual(plans.format_plan("empty", []), "plan empty (no points)")

    def test_format_normalizes_before_summary(self):
        points = [("2024-01-03", 0.7), ("2024-01-02", 0.5), ("2024-01-02", 0.9)]
        self.assertEqual(
            plans.format_plan("x", points),
            "plan x (mean 0.80, min 0.70, max 0.90, 2 points)",
        )


class ExposurePlanBuildTest(unittest.TestCase):
    def test_constant(self):
        name, points = plans.build_plan("constant", _days(2), ratio=0.5)
        self.assertEqual(name, "constant 0.5")
        self.assertEqual([ratio for _, ratio in points], [0.5, 0.5])

    def test_constant_default_ratio(self):
        name, _ = plans.build_plan("constant", _days(1))
        self.assertEqual(name, "constant 0.65")

    def test_regime(self):
        with mock.patch(
            "backend.engine.market_regime.regime_as_of",
            return_value={"regime": "进攻"},
        ):
            name, points = plans.build_plan("regime", _days(2))
        self.assertEqual(name, "regime")
        self.assertEqual([ratio for _, ratio in points], [1.00, 1.00])

    def test_drawdown(self):
        name, points = plans.build_plan("drawdown", _days(3), bars=[])
        self.assertEqual(name, "drawdown 250")
        self.assertEqual(len(points), 3)

    def test_vol(self):
        name, points = plans.build_plan("vol", _days(3), bars=[])
        self.assertEqual(name, "vol 0.15/20")
        self.assertEqual(len(points), 3)

    def test_ma(self):
        name, points = plans.build_plan("ma", _days(3), bars=[])
        self.assertEqual(name, "ma 20/60")
        self.assertEqual(len(points), 3)

    def test_mode_is_case_insensitive(self):
        name, _ = plans.build_plan("CONSTANT", _days(1))
        self.assertEqual(name, "constant 0.65")

    def test_unknown_mode_raises(self):
        with self.assertRaises(ValueError):
            plans.build_plan("trend", _days(1))

    def test_bars_none_loads_index(self):
        days = _days(2)
        frame = [(days[0], 100.0), (days[1], 101.0)]
        with mock.patch.object(plans, "load_index_frame", return_value=frame) as loader:
            name, points = plans.build_plan("drawdown", days)
        self.assertEqual(name, "drawdown 250")
        loader.assert_called_once_with(days[0], days[-1])
        self.assertEqual(len(points), 2)

    def test_empty_days_skips_index_load(self):
        with mock.patch.object(plans, "load_index_frame") as loader:
            name, points = plans.build_plan("ma", [])
        self.assertEqual((name, points), ("ma 20/60", []))
        loader.assert_not_called()

    def test_rows_tuple_bars_are_used(self):
        days = _days(2)
        bars = [(days[0], 100.0), (days[1], 100.0)]
        with mock.patch.object(plans, "load_index_frame") as loader:
            _, points = plans.build_plan("vol", days, bars=bars)
        self.assertEqual(len(points), 2)
        loader.assert_not_called()


class ExposurePlanLoadTest(unittest.TestCase):
    def test_reads_frame_and_sorts(self):
        rows = [
            {"date": "2024-01-04", "close": 2980.0},
            {"date": "2024-01-02", "close": 3000.0},
            {"date": "2024-01-03", "close": 3010.0},
        ]
        frame = _RecordsFrame(rows)
        with mock.patch(
            "backend.engine.bar_store.load_bars", return_value=frame
        ) as loader:
            points = plans.load_index_frame("2024-01-01", "2024-01-05")
        self.assertEqual(
            points,
            [("2024-01-02", 3000.0), ("2024-01-03", 3010.0), ("2024-01-04", 2980.0)],
        )
        loader.assert_called_once_with(plans.INDEX_KEY, "2024-01-01", "2024-01-05")
        self.assertEqual(frame.orient, "records")

    def test_accepts_plain_tuple_list(self):
        with mock.patch(
            "backend.engine.bar_store.load_bars",
            return_value=[("2024-01-02", 3000.0)],
        ):
            self.assertEqual(
                plans.load_index_frame("2024-01-01", "2024-01-05"),
                [("2024-01-02", 3000.0)],
            )

    def test_drops_invalid_closes(self):
        rows = [
            {"date": "2024-01-02", "close": None},
            {"date": "2024-01-03", "close": "abc"},
            {"date": "2024-01-04", "close": 0},
            {"date": "2024-01-05", "close": -5.0},
            {"date": "2024-01-06", "close": float("nan")},
            {"date": "2024-01-07", "close": 3000.0},
        ]
        with mock.patch(
            "backend.engine.bar_store.load_bars", return_value=_RecordsFrame(rows)
        ):
            self.assertEqual(
                plans.load_index_frame("2024-01-01", "2024-01-31"),
                [("2024-01-07", 3000.0)],
            )

    def test_accepts_date_objects(self):
        rows = [{"date": date(2024, 1, 2), "close": 3000.0}]
        with mock.patch(
            "backend.engine.bar_store.load_bars", return_value=_RecordsFrame(rows)
        ):
            self.assertEqual(
                plans.load_index_frame("2024-01-01", "2024-01-05"),
                [("2024-01-02", 3000.0)],
            )

    def test_filters_out_of_range_rows(self):
        rows = [
            {"date": "2023-12-29", "close": 2900.0},
            {"date": "2024-01-02", "close": 3000.0},
            {"date": "2024-02-01", "close": 3100.0},
        ]
        with mock.patch(
            "backend.engine.bar_store.load_bars", return_value=_RecordsFrame(rows)
        ):
            points = plans.load_index_frame("2024-01-01", "2024-01-31")
        self.assertEqual(points, [("2024-01-02", 3000.0)])

    def test_duplicate_dates_last_wins(self):
        rows = [
            {"date": "2024-01-02", "close": 3000.0},
            {"date": "2024-01-02", "close": 3050.0},
        ]
        with mock.patch(
            "backend.engine.bar_store.load_bars", return_value=_RecordsFrame(rows)
        ):
            self.assertEqual(
                plans.load_index_frame("2024-01-01", "2024-01-05"),
                [("2024-01-02", 3050.0)],
            )

    def test_failure_returns_empty_with_warning(self):
        with mock.patch(
            "backend.engine.bar_store.load_bars",
            side_effect=RuntimeError("mongo down"),
        ):
            with self.assertLogs(
                "backend.scripts.exposure_plans", level="WARNING"
            ) as logs:
                self.assertEqual(
                    plans.load_index_frame("2024-01-01", "2024-01-31"), []
                )
        self.assertTrue(any("mongo down" in line for line in logs.output))

    def test_none_frame_returns_empty(self):
        with mock.patch("backend.engine.bar_store.load_bars", return_value=None):
            self.assertEqual(
                plans.load_index_frame("2024-01-01", "2024-01-31"), []
            )

    def test_empty_frame_warns(self):
        with mock.patch("backend.engine.bar_store.load_bars", return_value=[]):
            with self.assertLogs(
                "backend.scripts.exposure_plans", level="WARNING"
            ) as logs:
                self.assertEqual(
                    plans.load_index_frame("2024-01-01", "2024-01-31"), []
                )
        self.assertTrue(any("没有可用 K 线" in line for line in logs.output))


class ExposurePlanCliTest(unittest.TestCase):
    FRAME = [
        ("2024-01-02", 3000.0),
        ("2024-01-03", 3010.0),
        ("2024-01-04", 2990.0),
    ]

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="exposure_plans_cli_")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _argv(self, *extra: str) -> list[str]:
        return [
            "--start",
            "2024-01-01",
            "--end",
            "2024-01-31",
            "--out",
            os.path.join(self.tmp, "plan.json"),
            *extra,
        ]

    def test_writes_plan_end_to_end(self):
        path = os.path.join(self.tmp, "nested", "plan.json")
        argv = [
            "--mode",
            "constant",
            "--start",
            "2024-01-01",
            "--end",
            "2024-01-31",
            "--out",
            path,
            "--ratio",
            "0.7",
        ]
        with mock.patch.object(
            plans, "load_index_frame", return_value=list(self.FRAME)
        ):
            code, out, err = _run(argv)
        self.assertEqual(code, 0, err)
        self.assertIn("plan constant 0.7", out)
        self.assertIn("wrote 3 points", out)
        self.assertEqual(
            plans.read_plan(path),
            (
                "constant 0.7",
                [
                    ("2024-01-02", 0.7),
                    ("2024-01-03", 0.7),
                    ("2024-01-04", 0.7),
                ],
            ),
        )

    def test_default_ratio(self):
        path = os.path.join(self.tmp, "plan.json")
        with mock.patch.object(
            plans, "load_index_frame", return_value=list(self.FRAME)
        ):
            code, out, _ = _run(
                ["--mode", "constant", "--out", path, "--start", "2024-01-01", "--end", "2024-01-31"]
            )
        self.assertEqual(code, 0)
        self.assertIn("plan constant 0.65", out)

    def test_json_flag_prints_json_only_to_stdout(self):
        path = os.path.join(self.tmp, "plan.json")
        with mock.patch.object(
            plans, "load_index_frame", return_value=list(self.FRAME)
        ):
            code, out, err = _run(
                [
                    "--mode",
                    "constant",
                    "--start",
                    "2024-01-01",
                    "--end",
                    "2024-01-31",
                    "--out",
                    path,
                    "--ratio",
                    "0.5",
                    "--json",
                ]
            )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(sorted(payload), ["name", "points"])
        self.assertEqual(payload["name"], "constant 0.5")
        self.assertEqual(len(payload["points"]), 3)
        self.assertIn("wrote 3 points", err)

    def test_bad_mode_exits_2(self):
        code, _, _ = _run(self._argv("--mode", "trend"))
        self.assertEqual(code, 2)

    def test_missing_mode_exits_2(self):
        code, _, _ = _run(self._argv())
        self.assertEqual(code, 2)

    def test_bad_ratio_exits_2(self):
        code, _, err = _run(self._argv("--mode", "constant", "--ratio", "1.5"))
        self.assertEqual(code, 2)
        self.assertIn("--ratio", err)

    def test_nan_ratio_exits_2(self):
        code, _, _ = _run(self._argv("--mode", "constant", "--ratio", "nan"))
        self.assertEqual(code, 2)

    def test_bad_date_exits_2(self):
        code, _, err = _run(
            ["--mode", "constant", "--start", "2024/01/01", "--end", "2024-02-01", "--out", os.path.join(self.tmp, "p.json")]
        )
        self.assertEqual(code, 2)
        self.assertIn("--start", err)

    def test_start_after_end_exits_2(self):
        code, _, err = _run(
            ["--mode", "constant", "--start", "2024-02-01", "--end", "2024-01-01", "--out", os.path.join(self.tmp, "p.json")]
        )
        self.assertEqual(code, 2)
        self.assertIn("不能晚于", err)

    def test_empty_out_exits_2(self):
        code, _, err = _run(
            ["--mode", "constant", "--start", "2024-01-01", "--end", "2024-01-31", "--out", ""]
        )
        self.assertEqual(code, 2)
        self.assertIn("--out", err)

    def test_no_index_bars_exits_1(self):
        with mock.patch.object(plans, "load_index_frame", return_value=[]):
            code, _, err = _run(self._argv("--mode", "constant"))
        self.assertEqual(code, 1)
        self.assertIn("没有指数", err)

    def test_write_failure_exits_1(self):
        with mock.patch.object(
            plans, "load_index_frame", return_value=list(self.FRAME)
        ):
            code, _, err = _run(
                [
                    "--mode",
                    "constant",
                    "--start",
                    "2024-01-01",
                    "--end",
                    "2024-01-31",
                    "--out",
                    self.tmp,
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn("error:", err)

    def test_help_exits_0(self):
        code, out, _ = _run(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("usage", out.lower())


if __name__ == "__main__":
    unittest.main()
