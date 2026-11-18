"""Unit tests for `backtest_bands_report`: loading, pairing, sorting, report, CLI.

Also pins the derived columns: `calmar` (the band's own ret / dd), `cost` (the
mean per-segment `cost` the walk-forward harness writes with
`--track-costs on`) and `cost%` (`cost_pct / (ret + cost_pct)`: how much of the
gross gain the costs ate, published as a 0..1 fraction and printed as a
percent).

Run (in PowerShell redirect to a file first -- piping to Select-String rewrites
the exit code):
    .venv\\Scripts\\python.exe -m unittest backend.tests.test_backtest_bands_report -v

No Mongo, no network, no subprocess: band files are written into a temporary
directory and the CLI is called through `main(argv)` with stdout/stderr
redirected (the same approach as `test_backtest_noise_sweep`).
"""
import contextlib
import io
import json
import statistics
import tempfile
import unittest
from pathlib import Path

from backend.scripts import backtest_bands_report as bands


def rows(*triples):
    """`(label, ret, dd)` triples -> row dicts, so fixtures read like a table."""
    return [{"label": label, "ret": ret, "dd": dd} for label, ret, dd in triples]


def cost_rows(*quadruples):
    """`(label, ret, dd, cost)` quadruples -> row dicts carrying a `cost`."""
    return [{"label": label, "ret": ret, "dd": dd, "cost": cost}
            for label, ret, dd, cost in quadruples]


def cost_pct_rows(*quintuples):
    """`(label, ret, dd, cost, cost_pct)` -> rows with both cost readings."""
    return [{"label": label, "ret": ret, "dd": dd, "cost": cost,
             "cost_pct": cost_pct}
            for label, ret, dd, cost, cost_pct in quintuples]


class BandsReportTestCase(unittest.TestCase):
    """Shared fixture: a temp directory, a JSONL writer, and a `main()` runner."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def write_jsonl(self, name, rows_, extra=()):
        path = self.tmp / name
        lines = [json.dumps(row, ensure_ascii=False) for row in rows_]
        lines.extend(extra)
        path.write_text("\n".join(lines) + ("\n" if lines else ""),
                        encoding="utf-8")
        return path

    def band_file(self, name, values, dd=0.5):
        """`{label: ret}` (or `[(label, ret)]`) -> a minimal band with one dd."""
        items = values.items() if isinstance(values, dict) else values
        return self.write_jsonl(name, [
            {"label": label, "ret": ret, "dd": dd} for label, ret in items])

    def summarize(self, base, band, **kwargs):
        """`summarize_band` with min-pairs=1 so the maths is always visible."""
        kwargs.setdefault("min_pairs", 1)
        return bands.summarize_band(base, band, **kwargs)

    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = bands.main([str(arg) for arg in args])
        return code, out.getvalue(), err.getvalue()

    @staticmethod
    def table_bands(out):
        """Band cells of the table body, in printed order."""
        found = []
        for line in out.splitlines():
            cells = line.split()
            if cells and cells[0].endswith(".jsonl") and not line.startswith("base="):
                found.append(cells[0])
        return found

    def band_line(self, out, name):
        """The single table line of `name`, split into cells."""
        matches = [line.split() for line in out.splitlines()
                   if line.split() and line.split()[0] == name]
        self.assertEqual(len(matches), 1, f"{name} should own exactly one row")
        return matches[0]

    def cli_files(self):
        """Base + three bands whose paired ret diffs are +1, +1/3 and -7/6.

        dd moves the other way: band a is 0.1 shallower, b is equal, c is 0.3
        deeper than the base on every window.
        """
        base = self.write_jsonl("base.jsonl", [
            {"label": "w1", "ret": 1.0, "dd": 0.5},
            {"label": "w2", "ret": 2.0, "dd": 0.6},
            {"label": "w3", "ret": 3.0, "dd": 0.7},
        ])
        good = self.write_jsonl("a.jsonl", [
            {"label": "w1", "ret": 2.0, "dd": 0.4},
            {"label": "w2", "ret": 3.0, "dd": 0.5},
            {"label": "w3", "ret": 4.0, "dd": 0.6},
        ])
        mid = self.write_jsonl("b.jsonl", [
            {"label": "w1", "ret": 1.0, "dd": 0.5},
            {"label": "w2", "ret": 2.0, "dd": 0.6},
            {"label": "w3", "ret": 4.0, "dd": 0.7},
        ])
        bad = self.write_jsonl("c.jsonl", [
            {"label": "w1", "ret": 0.5, "dd": 0.8},
            {"label": "w2", "ret": 1.0, "dd": 0.9},
            {"label": "w3", "ret": 1.0, "dd": 1.0},
        ])
        return base, (good, mid, bad)


class BandsReportLoadTest(BandsReportTestCase):
    """Bad lines are skipped and counted; the usable rows are coerced."""

    def test_bad_rows_are_skipped_and_counted(self):
        path = self.write_jsonl("mixed.jsonl", [
            {"label": "w1", "ret": 1.5, "dd": 2.0},
            {"label": "w2", "ret": "2.5", "dd": "3.0"},   # numeric strings count
        ], [
            "not json",
            json.dumps({"ret": 3.0, "dd": 1.0}),          # no label
            json.dumps({"label": "w3", "dd": 1.0}),       # no ret
            json.dumps({"label": "w4", "ret": "abc", "dd": 1.0}),
            json.dumps({"label": "w5", "ret": float("nan"), "dd": 1.0}),
            "",
        ])
        band = bands.load_band(path)
        self.assertEqual([row["label"] for row in band], ["w1", "w2"])
        self.assertEqual(band[0]["ret"], 1.5)
        self.assertEqual(band[1]["ret"], 2.5)             # stored as float
        self.assertEqual(band[1]["dd"], 3.0)
        self.assertEqual(band.skipped, 6)

    def test_status_gates_unfinished_segments(self):
        path = self.write_jsonl("status.jsonl", [
            {"label": "a", "ret": 1.0, "dd": 0.1, "status": "done"},
            {"label": "b", "ret": 2.0, "dd": 0.2},                 # no status
            {"label": "c", "ret": 3.0, "dd": 0.3, "status": None},  # null = none
            {"label": "d", "ret": 4.0, "dd": 0.4, "status": "running"},
            {"label": "e", "ret": 5.0, "dd": 0.5, "status": "error"},
        ])
        band = bands.load_band(path)
        self.assertEqual([row["label"] for row in band], ["a", "b", "c"])
        self.assertEqual(band.skipped, 2)

    def test_dd_is_optional_but_ret_is_not(self):
        path = self.write_jsonl("dd_optional.jsonl", [
            {"label": "a", "ret": 1.0},                    # no dd at all
            {"label": "b", "ret": 2.0, "dd": "oops"},      # unusable dd
            {"label": "c", "dd": 0.5},                     # no ret -> skipped
        ])
        band = bands.load_band(path)
        self.assertEqual([row["label"] for row in band], ["a", "b"])
        self.assertIsNone(band[0]["dd"])
        self.assertIsNone(band[1]["dd"])
        self.assertEqual(band.skipped, 1)

    def test_duplicate_label_last_wins_keeps_first_position(self):
        path = self.write_jsonl("dup.jsonl", [
            {"label": "a", "ret": 1.0, "dd": 0.1},
            {"label": "b", "ret": 2.0, "dd": 0.2},
            {"label": "a", "ret": 9.0, "dd": 0.9},         # re-run appended later
        ])
        band = bands.load_band(path)
        self.assertEqual([row["label"] for row in band], ["a", "b"])
        self.assertEqual(band[0]["ret"], 9.0)
        self.assertEqual(band[0]["dd"], 0.9)
        self.assertEqual(band.skipped, 0)

    def test_empty_file_is_an_empty_band_not_an_error(self):
        path = self.write_jsonl("empty.jsonl", [], ["", "not json"])
        band = bands.load_band(path)
        self.assertEqual(list(band), [])
        self.assertEqual(band.skipped, 2)
        self.assertFalse(band)

    def test_missing_file_raises_os_error(self):
        with self.assertRaises(OSError):
            bands.load_band(self.tmp / "nope.jsonl")


class BandsReportSummaryTest(BandsReportTestCase):
    """Pairing, the band's own means, sd, dd_diff and the win count."""

    def test_pairing_is_label_intersection_only(self):
        base = rows(("w1", 1.0, 0.1), ("w2", 2.0, 0.2), ("w3", 3.0, 0.3))
        band = rows(("w2", 2.5, 0.25), ("w3", 4.0, 0.35), ("w9", 9.0, 0.9))
        row = self.summarize(base, band)
        self.assertEqual((row["n"], row["pairs"]), (2, 2))
        self.assertEqual(self.summarize(base, rows(("w9", 1.0, 0.1)))["n"], 0)

    def test_band_means_use_only_paired_labels(self):
        base = rows(("w1", 1.0, 0.30), ("w2", 2.0, 0.40))
        band = rows(("w1", 3.0, 0.10), ("w2", 5.0, 0.20), ("w3", 100.0, 9.9))
        row = self.summarize(base, band)
        self.assertAlmostEqual(row["ret"], 4.0)          # not (3+5+100)/3
        self.assertAlmostEqual(row["dd"], 0.15)          # not counting w3

    def test_diff_and_sd_match_the_paired_differences(self):
        base = rows(("w1", 1.0, 0.0), ("w2", 2.0, 0.0), ("w3", 3.0, 0.0))
        band = rows(("w1", 2.0, 0.0), ("w2", 2.0, 0.0), ("w3", 5.0, 0.0))
        row = self.summarize(base, band)
        self.assertAlmostEqual(row["diff"], 1.0)
        self.assertAlmostEqual(row["sd"], statistics.stdev([1.0, 0.0, 2.0]),
                               places=4)

    def test_single_pair_has_zero_sd(self):
        row = self.summarize(rows(("w1", 1.0, 0.5)), rows(("w1", 1.5, 0.4)))
        self.assertEqual(row["n"], 1)
        self.assertEqual(row["sd"], 0.0)
        self.assertAlmostEqual(row["diff"], 0.5)
        self.assertAlmostEqual(row["dd_diff"], -0.1)
        self.assertEqual(row["win"], 1.0)

    def test_dd_diff_is_band_minus_base(self):
        base = rows(("w1", 1.0, 0.5), ("w2", 2.0, 0.6))
        deeper = rows(("w1", 1.0, 0.9), ("w2", 2.0, 1.0))
        shallower = rows(("w1", 1.0, 0.1), ("w2", 2.0, 0.2))
        self.assertAlmostEqual(self.summarize(base, deeper)["dd_diff"], 0.4)
        self.assertAlmostEqual(self.summarize(base, shallower)["dd_diff"], -0.4)
        self.assertEqual(self.summarize(base, deeper)["diff"], 0.0)

    def test_wins_ignore_ties(self):
        base = rows(("w1", 1.0, 0.0), ("w2", 2.0, 0.0), ("w3", 3.0, 0.0))
        band = rows(("w1", 1.0, 0.0), ("w2", 2.5, 0.0), ("w3", 2.0, 0.0))
        row = self.summarize(base, band)
        self.assertEqual(row["wins"], 1)                 # w1 is a tie, not a win
        self.assertEqual(row["win"], round(1 / 3, 4))
        self.assertEqual(self.summarize(base, base)["wins"], 0)

    def test_default_min_pairs_withholds_stats(self):
        base7 = rows(*[(f"w{i}", float(i), 0.5) for i in range(7)])
        band7 = rows(*[(f"w{i}", float(i) + 0.5, 0.4) for i in range(7)])
        self.assertEqual(bands.DEFAULT_MIN_PAIRS, 8)
        thin = bands.summarize_band(base7, band7)
        self.assertFalse(thin["ranked"])
        self.assertEqual(thin["n"], 7)
        for key in ("ret", "dd", "calmar", "cost", "cost_pct", "cost_share",
                    "diff", "sd", "dd_diff", "win"):
            self.assertIsNone(thin[key], key)
        self.assertEqual(thin["wins"], 7)

        base8 = base7 + rows(("w7", 7.0, 0.5))
        band8 = band7 + rows(("w7", 7.5, 0.4))
        fat = bands.summarize_band(base8, band8)
        self.assertTrue(fat["ranked"])
        self.assertAlmostEqual(fat["diff"], 0.5)

    def test_min_pairs_zero_ranks_every_nonempty_band(self):
        base = rows(("w1", 1.0, 0.5))
        band = rows(("w1", 1.5, 0.4))
        row = bands.summarize_band(base, band, min_pairs=0)
        self.assertTrue(row["ranked"])
        self.assertAlmostEqual(row["diff"], 0.5)
        self.assertIsNone(bands.summarize_band(base, [], min_pairs=0)["diff"])

    def test_zero_overlap_gives_an_empty_row(self):
        row = self.summarize(rows(("w1", 1.0, 0.1)), rows(("w9", 2.0, 0.2)))
        self.assertEqual((row["n"], row["pairs"], row["wins"]), (0, 0, 0))
        self.assertIsNone(row["diff"])
        self.assertIsNone(row["win"])
        self.assertFalse(row["ranked"])


class BandsReportCalmarCostTest(BandsReportTestCase):
    """The derived columns: `calmar` (own ret / dd) and `cost` (mean yuan).

    Cell indexes follow `TABLE_COLUMNS`: 0 band, 1 n, 2 ret, 3 dd, 4 calmar,
    5 cost, 6 cost%, 7 diff, 8 sd, 9 dd_diff, 10 win.
    """

    def test_calmar_is_ret_over_dd_rounded_to_2dp(self):
        base = rows(("w1", 0.0, 0.0), ("w2", 0.0, 0.0))
        band = rows(("w1", 1.0, 4.0), ("w2", 3.0, 12.0))
        row = self.summarize(base, band)
        self.assertAlmostEqual(row["ret"], 2.0)
        self.assertAlmostEqual(row["dd"], 8.0)
        self.assertEqual(row["calmar"], 0.25)            # 2.0 / 8.0
        self.assertEqual(bands._table_cells(row)[4], "0.25")
        third = self.summarize(rows(("w1", 0.0, 0.0)),
                               rows(("w1", 1.0, 3.0)))
        self.assertEqual(third["calmar"], 0.33)          # 2 dp, not 0.3333

    def test_calmar_is_none_without_a_positive_dd(self):
        base = rows(("w1", 1.0, 0.5))
        for dd in (0.0, -2.0, None):                     # zero / negative / absent
            with self.subTest(dd=dd):
                row = self.summarize(base, rows(("w1", 2.0, dd)))
                self.assertIsNone(row["calmar"])
                self.assertEqual(bands._table_cells(row)[4], bands.DASH)
        # mixed signs that average to exactly zero are refused too
        zero_mean = self.summarize(
            rows(("w1", 1.0, 0.5), ("w2", 1.0, 0.5)),
            rows(("w1", 2.0, 1.0), ("w2", 2.0, -1.0)))
        self.assertEqual(zero_mean["dd"], 0.0)
        self.assertIsNone(zero_mean["calmar"])

    def test_cost_is_the_mean_when_every_record_has_it(self):
        base = rows(("w1", 1.0, 0.5), ("w2", 1.0, 0.5))
        band = cost_rows(("w1", 1.0, 0.5, 10.0), ("w2", 1.0, 0.5, 15.5))
        row = self.summarize(base, band)
        self.assertEqual(row["cost"], 12.75)
        self.assertEqual(bands._table_cells(row)[5], "12.75")
        # yuan is cut at 2 dp, unlike the 4 dp ratio/return columns
        one = self.summarize(rows(("w1", 1.0, 0.5)),
                             cost_rows(("w1", 1.0, 0.5, 12.3449)))
        self.assertEqual(one["cost"], 12.34)

    def test_cost_averages_only_the_records_that_have_it(self):
        base = rows(("w1", 1.0, 0.5), ("w2", 1.0, 0.5), ("w3", 1.0, 0.5))
        band = [
            {"label": "w1", "ret": 1.0, "dd": 0.5, "cost": 10.0},
            {"label": "w2", "ret": 1.0, "dd": 0.5},             # no cost key
            {"label": "w3", "ret": 1.0, "dd": 0.5, "cost": "20.5"},  # string
        ]
        row = self.summarize(base, band)
        self.assertEqual(row["n"], 3)
        self.assertEqual(row["cost"], 15.25)             # (10 + 20.5) / 2
        self.assertEqual(bands._table_cells(row)[5], "15.25")

    def test_cost_is_none_and_prints_dash_when_never_recorded(self):
        base = rows(("w1", 1.0, 0.5))
        row = self.summarize(base, rows(("w1", 2.0, 0.4)))
        self.assertIsNone(row["cost"])
        self.assertEqual(bands._table_cells(row)[5], bands.DASH)
        # an explicit null or an unusable value counts as "not recorded"
        for cost in (None, "oops"):
            with self.subTest(cost=cost):
                band = [{"label": "w1", "ret": 2.0, "dd": 0.4, "cost": cost}]
                self.assertIsNone(self.summarize(base, band)["cost"])

    def test_band_with_cost_but_no_dd_renders_cost_and_dash_calmar(self):
        base = rows(("w1", 1.0, 0.5))
        band = [{"label": "w1", "ret": 2.0, "cost": 7.25}]   # no dd at all
        row = self.summarize(base, band, path=str(self.tmp / "cost_only.jsonl"))
        self.assertEqual(row["cost"], 7.25)
        self.assertIsNone(row["dd"])
        self.assertIsNone(row["calmar"])
        cells = bands._table_cells(row)
        self.assertEqual(cells[3], bands.DASH)               # dd
        self.assertEqual(cells[4], bands.DASH)               # calmar
        self.assertEqual(cells[5], "7.25")                   # cost still renders
        report = bands.format_table([row], base=str(self.tmp / "base.jsonl"))
        self.assertEqual(self.band_line(report, "cost_only.jsonl")[5], "7.25")
        self.assertTrue(report.isascii())

    def test_cost_ignores_records_outside_the_comparison(self):
        base = rows(("w1", 1.0, 0.5))
        band = cost_rows(("w1", 1.0, 0.5, 10.0), ("w9", 1.0, 0.5, 1000.0))
        row = self.summarize(base, band)
        self.assertEqual(row["n"], 1)
        self.assertEqual(row["cost"], 10.0)              # not (10 + 1000) / 2

    def test_json_carries_calmar_and_cost_as_null_when_unknown(self):
        base = self.write_jsonl("base.jsonl", [
            {"label": "w1", "ret": 1.0, "dd": 2.0}])
        with_cost = self.write_jsonl("with_cost.jsonl", [
            {"label": "w1", "ret": 2.0, "dd": 4.0, "cost": 12.5}])
        no_cost = self.write_jsonl("no_cost.jsonl", [
            {"label": "w1", "ret": 3.0, "dd": 0.0}])
        code, out, err = self.run_main("--base", base, "--band", with_cost,
                                       "--band", no_cost, "--json",
                                       "--min-pairs", "1")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(len(payload["bands"]), 2)
        for row in payload["bands"]:
            self.assertEqual(list(row), list(bands.JSON_KEYS))
        by_name = {Path(row["band"]).name: row for row in payload["bands"]}
        self.assertEqual(by_name["with_cost.jsonl"]["calmar"], 0.5)   # 2 / 4
        self.assertEqual(by_name["with_cost.jsonl"]["cost"], 12.5)
        self.assertIsNone(by_name["no_cost.jsonl"]["cost"])           # no field
        self.assertIsNone(by_name["no_cost.jsonl"]["calmar"])         # dd == 0

    def test_column_and_json_key_order_is_exact(self):
        titles = ["band", "n", "ret", "dd", "calmar", "cost", "cost%", "diff",
                  "sd", "dd_diff", "win"]
        self.assertEqual([title for title, _ in bands.TABLE_COLUMNS], titles)
        # `cost%` is one table column fed by two JSON keys: the fraction
        # (`cost_share`) and its numerator's mean (`cost_pct`).
        self.assertEqual(list(bands.JSON_KEYS),
                         titles[:6] + ["cost_pct", "cost_share"] + titles[7:]
                         + ["wins", "pairs"])
        row = self.summarize(rows(("w1", 1.0, 0.5)), rows(("w1", 1.5, 0.4)),
                             path=str(self.tmp / "band-a.jsonl"))
        # every published key must exist on the row, or --json would print a
        # silent null where the table has a number
        self.assertEqual([key for key in bands.JSON_KEYS if key in row],
                         list(bands.JSON_KEYS))
        report = bands.format_table([row], base=str(self.tmp / "base.jsonl"))
        header = [line for line in report.splitlines()
                  if line.startswith("band ")][0]
        self.assertEqual(header.split(), titles)
        self.assertEqual(len(bands._table_cells(row)), len(titles))
        self.assertEqual(bands.CALMAR_NOTE,
                         "calmar: ret / dd, bigger is better")
        self.assertIn(bands.CALMAR_NOTE, report)
        self.assertIn(bands.DD_NOTE, report)
        self.assertIn(bands.COST_SHARE_NOTE, report)


class BandsReportCostShareTest(BandsReportTestCase):
    """The `cost%` column: `cost_pct / (ret + cost_pct)` against the gross gain.

    Cell indexes follow `TABLE_COLUMNS`: 0 band, 1 n, 2 ret, 3 dd, 4 calmar,
    5 cost, 6 cost%, 7 diff, 8 sd, 9 dd_diff, 10 win.
    """

    def test_cost_share_is_cost_over_gross_return(self):
        base = rows(("w1", 0.0, 0.0), ("w2", 0.0, 0.0))
        band = cost_pct_rows(("w1", 14.84, 0.5, 72.0, 1.29),
                             ("w2", 14.84, 0.5, 72.0, 1.29))
        row = self.summarize(base, band)
        self.assertAlmostEqual(row["ret"], 14.84)
        self.assertAlmostEqual(row["cost_pct"], 1.29)
        # `ret` is the *net* return and `cost_pct` the cost, so the gross gain
        # is their sum: 1.29 / (14.84 + 1.29) = 1.29 / 16.13 = 0.079975...
        self.assertAlmostEqual(row["cost_share"], 1.29 / 16.13, places=4)
        self.assertEqual(row["cost_share"], 0.08)        # 4 dp, a fraction
        self.assertEqual(bands._table_cells(row)[6], "8.00%")   # x100 for print

    def test_negative_net_return_still_publishes_a_share_above_one(self):
        """The case the column exists for: costs ate 200% of a 0.5% gross gain."""
        base = rows(("w1", 0.0, 0.5))
        band = cost_pct_rows(("w1", -0.5, 0.4, 10.0, 1.0))
        row = self.summarize(base, band)
        self.assertEqual(row["ret"], -0.5)
        self.assertEqual(row["cost_pct"], 1.0)
        # gross = -0.5 + 1.0 = 0.5 > 0, so the ratio is meaningful (and > 1)
        self.assertEqual(row["cost_share"], 2.0)
        self.assertEqual(bands._table_cells(row)[6], "200.00%")

    def test_cost_share_is_none_without_a_positive_gross_return(self):
        base = rows(("w1", 0.0, 0.5))
        for ret in (-2.0, -1.0):            # gross < 0, then gross == 0
            with self.subTest(ret=ret):
                band = cost_pct_rows(("w1", ret, 0.4, 10.0, 1.0))
                row = self.summarize(base, band)
                self.assertIsNone(row["cost_share"])
                self.assertEqual(bands._table_cells(row)[6], bands.DASH)
                # the numerator is still reported: the cost reading is real
                self.assertEqual(row["cost_pct"], 1.0)

    def test_cost_share_is_none_without_any_cost_pct(self):
        base = rows(("w1", 1.0, 0.5), ("w2", 1.0, 0.5))
        band = [
            {"label": "w1", "ret": 2.0, "dd": 0.4},                 # no key
            {"label": "w2", "ret": 3.0, "dd": 0.4, "cost_pct": "oops"},
        ]
        row = self.summarize(base, band)
        self.assertIsNone(row["cost_pct"])
        self.assertIsNone(row["cost_share"])
        self.assertEqual(bands._table_cells(row)[6], bands.DASH)
        # a null / NaN / unparsable reading is "not recorded", never a 0% cost
        for value in (None, float("nan"), "1,29"):
            with self.subTest(value=value):
                band = [{"label": "w1", "ret": 2.0, "dd": 0.4,
                         "cost_pct": value}]
                self.assertIsNone(self.summarize(base[:1], band)["cost_pct"])

    def test_cost_pct_mean_skips_rows_without_it(self):
        base = rows(("w1", 1.0, 0.5), ("w2", 1.0, 0.5), ("w3", 1.0, 0.5))
        band = [
            {"label": "w1", "ret": 1.0, "dd": 0.5, "cost_pct": 1.0},
            {"label": "w2", "ret": 1.0, "dd": 0.5},                 # skipped
            {"label": "w3", "ret": 1.0, "dd": 0.5, "cost_pct": "2.0"},
        ]
        row = self.summarize(base, band)
        self.assertEqual(row["n"], 3)
        self.assertEqual(row["cost_pct"], 1.5)      # (1.0 + 2.0) / 2
        self.assertEqual(row["cost_share"], 0.6)    # 1.5 / (1.0 + 1.5)

    def test_cost_columns_are_withheld_when_not_ranked(self):
        base = rows(("w1", 0.0, 0.5), ("w2", 0.0, 0.5))
        band = cost_pct_rows(("w1", 14.84, 0.4, 72.0, 1.29),
                             ("w2", 14.84, 0.4, 72.0, 1.29))
        row = bands.summarize_band(base, band)          # default min-pairs = 8
        self.assertFalse(row["ranked"])
        self.assertIsNone(row["cost_pct"])
        self.assertIsNone(row["cost_share"])
        self.assertEqual(bands._table_cells(row)[6], bands.DASH)

    def test_table_header_puts_cost_percent_between_cost_and_diff(self):
        titles = [title for title, _ in bands.TABLE_COLUMNS]
        self.assertIn("cost%", titles)
        index = titles.index("cost%")
        self.assertEqual(titles[index - 1:index + 2], ["cost", "cost%", "diff"])
        self.assertEqual(bands.TABLE_COLUMNS[index], ("cost%", "right"))
        row = self.summarize(rows(("w1", 0.0, 0.5)),
                             cost_pct_rows(("w1", 14.78, 0.4, 72.0, 1.29)),
                             path=str(self.tmp / "band-a.jsonl"))
        report = bands.format_table([row], base=str(self.tmp / "base.jsonl"))
        header = [line for line in report.splitlines()
                  if line.startswith("band ")][0]
        self.assertEqual(header.split(), titles)
        # 1.29 / (14.78 + 1.29) = 0.080273... -> 8.03%, and the dash when None
        self.assertEqual(self.band_line(report, "band-a.jsonl")[6], "8.03%")
        self.assertIn(bands.COST_SHARE_NOTE, report)
        self.assertTrue(report.isascii())

    def test_json_carries_cost_pct_and_a_fractional_cost_share(self):
        base = self.write_jsonl("base.jsonl", [
            {"label": "w1", "ret": 0.0, "dd": 0.5}])
        band = self.write_jsonl("band.jsonl", [
            {"label": "w1", "ret": 14.78, "dd": 0.4, "cost": 72.0,
             "cost_pct": 1.29}])
        code, out, err = self.run_main("--base", base, "--band", band,
                                       "--json", "--min-pairs", "1")
        self.assertEqual(code, 0, err)
        row = json.loads(out)["bands"][0]
        self.assertEqual(list(row), list(bands.JSON_KEYS))
        self.assertEqual(row["cost_pct"], 1.29)
        self.assertEqual(row["cost_share"], 0.0803)    # 8.03% as a fraction
        self.assertLess(row["cost_share"], 1.0)        # not 8.03 / not 803

    def test_existing_columns_are_unchanged_by_the_new_column(self):
        """Pre-`cost%` expectations, copied verbatim: the new column must not
        move a single value of ret/dd/calmar/cost/diff/sd/dd_diff/win."""
        base = rows(("w1", 1.0, 0.5), ("w2", 2.0, 0.6), ("w3", 3.0, 0.7))
        band = cost_pct_rows(("w1", 2.0, 0.4, 10.0, 1.0),
                             ("w2", 3.0, 0.5, 20.0, 2.0),
                             ("w3", 4.0, 0.6, None, None))
        row = self.summarize(base, band)
        self.assertEqual(row["ret"], 3.0)        # (2 + 3 + 4) / 3
        self.assertEqual(row["dd"], 0.5)         # (0.4 + 0.5 + 0.6) / 3
        self.assertEqual(row["calmar"], 6.0)     # 3.0 / 0.5
        self.assertEqual(row["cost"], 15.0)      # (10 + 20) / 2
        self.assertEqual(row["diff"], 1.0)       # every window +1.0
        self.assertEqual(row["sd"], 0.0)         # three identical diffs
        self.assertEqual(row["dd_diff"], -0.1)   # every window 0.1 shallower
        self.assertEqual(row["win"], 1.0)        # wins / pairs = 3 / 3
        self.assertEqual((row["n"], row["pairs"], row["wins"]), (3, 3, 3))
        cells = bands._table_cells(row)
        self.assertEqual(cells[2:8], ["3.0000", "0.5000", "6.00", "15.00",
                                      "33.33%", "+1.0000"])
        self.assertEqual(cells[10], "3/3")
        self.assertEqual(len(cells), len(bands.TABLE_COLUMNS))


class BandsReportSortTest(BandsReportTestCase):
    """`diff` descending; bands without a published diff are parked last."""

    def test_sort_rows_descends_by_diff_and_parks_thin_bands(self):
        unordered = [
            {"band": "c.jsonl", "n": 9, "diff": -0.2, "ranked": True},
            {"band": "thin.jsonl", "n": 2, "diff": None, "ranked": False},
            {"band": "a.jsonl", "n": 9, "diff": 0.4, "ranked": True},
            {"band": "b.jsonl", "n": 9, "diff": 0.1, "ranked": True},
        ]
        ordered = [row["band"] for row in bands.sort_rows(unordered)]
        self.assertEqual(ordered, ["a.jsonl", "b.jsonl", "c.jsonl", "thin.jsonl"])

    def test_sort_is_stable_for_equal_diffs(self):
        tied = [{"band": "first.jsonl", "n": 9, "diff": 0.1, "ranked": True},
                {"band": "second.jsonl", "n": 9, "diff": 0.1, "ranked": True}]
        ordered = [row["band"] for row in bands.sort_rows(tied)]
        self.assertEqual(ordered, ["first.jsonl", "second.jsonl"])


class BandsReportTableTest(BandsReportTestCase):
    """Report text: exact footnote, dd note, ASCII only, narrow, `-` cells."""

    def test_table_has_exact_footnote_and_dd_note(self):
        row = self.summarize(rows(("w1", 1.0, 0.5)), rows(("w1", 1.5, 0.4)),
                             path=str(self.tmp / "band-a.jsonl"))
        report = bands.format_table([row], base=str(self.tmp / "base.jsonl"))
        self.assertIn(bands.FOOTNOTE, report)
        self.assertIn("note: diff = band - base; sd is the sample stdev "
                      "of the paired differences", report)
        self.assertIn("dd: smaller is better", report)
        self.assertIn("band-a.jsonl", report)
        self.assertNotIn(str(self.tmp / "band-a.jsonl"), report)  # basename only
        self.assertTrue(report.isascii())

    def test_table_is_ascii_and_within_100_columns(self):
        rows_in = [
            self.summarize(rows(("w1", 1.0, 0.5)), rows(("w1", 2.0, 0.4)),
                           path="D:/data/\u5e26.jsonl"),
            self.summarize(rows(("w1", 1.0, 0.5)), rows(("w1", 0.5, 0.9)),
                           path="D:/data/band-" + "x" * 60 + ".jsonl"),
        ]
        report = bands.format_table(rows_in, base="D:/data/base.jsonl")
        self.assertTrue(report.isascii())
        for line in report.splitlines():
            self.assertLessEqual(len(line), 100, line)
        self.assertIn("...", report)          # the long name was clipped

    def test_thin_band_shows_count_and_dashes(self):
        base = rows(("w1", 1.0, 0.5), ("w2", 2.0, 0.6), ("w3", 3.0, 0.7))
        band = rows(("w1", 1.5, 0.4), ("w2", 2.5, 0.5))
        row = bands.summarize_band(base, band,
                                   path=str(self.tmp / "thin.jsonl"),
                                   min_pairs=3)
        report = bands.format_table([row], base=str(self.tmp / "base.jsonl"),
                                    min_pairs=3)
        cells = [line for line in report.splitlines()
                 if line.startswith("thin.jsonl")][0].split()
        self.assertEqual(cells[1], "n=2")
        self.assertEqual(cells[2:], [bands.DASH] * 9)
        self.assertIn("stats withheld", report)

    def test_ascii_safe_escapes_non_ascii(self):
        escaped = bands._ascii_safe("band-\u5e26.jsonl")
        self.assertTrue(escaped.isascii())
        self.assertNotIn("\u5e26", escaped)
        self.assertTrue(escaped.startswith("band-"))
        self.assertEqual(bands._ascii_safe("plain.jsonl"), "plain.jsonl")

    def test_table_without_rows_still_renders(self):
        report = bands.format_table([], base="base.jsonl")
        self.assertIn("no bands", report)
        self.assertIn(bands.FOOTNOTE, report)
        self.assertTrue(report.isascii())


class BandsReportCliTest(BandsReportTestCase):
    """CLI: rc 0/2, sorted table, dashes, warnings, skipped_lines counter."""

    def test_cli_table_is_sorted_and_rc0(self):
        base, (good, mid, bad) = self.cli_files()
        code, out, err = self.run_main(
            "--base", base, "--band", bad, "--band", good, "--band", mid,
            "--min-pairs", "2")
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(self.table_bands(out),
                         ["a.jsonl", "b.jsonl", "c.jsonl"])
        self.assertIn("+1.0000", out)
        self.assertIn("3/3", out)
        self.assertIn(bands.FOOTNOTE, out)
        self.assertIn("skipped_lines=0", out)
        self.assertTrue(out.isascii())
        # a: ret mean 3.0 over dd mean 0.5 -> calmar 6.00; no cost recorded
        self.assertEqual(self.band_line(out, "a.jsonl")[4], "6.00")
        self.assertEqual(self.band_line(out, "a.jsonl")[5], bands.DASH)

    def test_cli_default_min_pairs_withholds_stats(self):
        base, (good, _, _) = self.cli_files()
        code, out, err = self.run_main("--base", base, "--band", good)
        self.assertEqual(code, 0, err)
        cells = self.band_line(out, "a.jsonl")
        self.assertEqual(cells[1], "n=3")
        self.assertEqual(cells[2:], [bands.DASH] * 9)
        self.assertNotIn("+1.0000", out)

    def test_cli_zero_pair_band_is_reported_rc0(self):
        base, (good, _, _) = self.cli_files()
        lost = self.band_file("lost.jsonl", {"w8": 5.0, "w9": 6.0})
        code, out, err = self.run_main("--base", base, "--band", lost,
                                       "--band", good, "--min-pairs", "2")
        self.assertEqual(code, 0)
        self.assertIn("shares 0 labels", err)     # warning, not fatal
        self.assertEqual(self.band_line(out, "lost.jsonl")[1], "n=0")
        self.assertEqual(self.table_bands(out), ["a.jsonl", "lost.jsonl"])

    def test_cli_all_bands_zero_overlap_rc2(self):
        base, _ = self.cli_files()
        lost = self.band_file("lost.jsonl", {"w8": 5.0})
        code, out, err = self.run_main("--base", base, "--band", lost)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("shares 0 labels", err)
        self.assertIn("error:", err)

    def test_cli_empty_band_file_is_reported_rc0(self):
        base, (good, _, _) = self.cli_files()
        empty = self.write_jsonl("empty.jsonl", [], ["", "not json"])
        code, out, err = self.run_main("--base", base, "--band", empty,
                                       "--band", good, "--min-pairs", "2")
        self.assertEqual(code, 0)
        self.assertIn("shares 0 labels", err)
        self.assertEqual(self.band_line(out, "empty.jsonl")[1], "n=0")
        self.assertIn("skipped_lines=2", out)

    def test_cli_empty_base_rc2(self):
        empty = self.write_jsonl("base_empty.jsonl", [], ["", "not json"])
        band = self.band_file("band.jsonl", {"w1": 1.0})
        code, out, err = self.run_main("--base", empty, "--band", band)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("no usable rows", err)

    def test_cli_missing_required_args_rc2(self):
        base, (good, _, _) = self.cli_files()
        for args in (["--band", str(good)], ["--base", str(base)]):
            with self.subTest(args=args):
                code, out, err = self.run_main(*args)
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertTrue(err)

    def test_cli_bad_min_pairs_rc2(self):
        base, (good, _, _) = self.cli_files()
        for value in ("-1", "abc"):
            with self.subTest(value=value):
                code, out, err = self.run_main(
                    "--base", base, "--band", good, "--min-pairs", value)
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertIn("--min-pairs", err)

    def test_cli_unreadable_files_rc2(self):
        base, (good, _, _) = self.cli_files()
        missing = self.tmp / "nope.jsonl"
        code, out, err = self.run_main("--base", base, "--band", missing)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("cannot read --band", err)
        code, out, err = self.run_main("--base", missing, "--band", good)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("cannot read --base", err)

    def test_cli_table_escapes_non_ascii_file_names(self):
        base = self.band_file("base.jsonl", {"w1": 1.0})
        weird = self.band_file("band-\u5e26.jsonl", {"w1": 2.0})
        code, out, err = self.run_main("--base", base, "--band", weird,
                                       "--min-pairs", "1")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.isascii())
        self.assertIn("band-\\u5e26.jsonl", out)


class BandsReportJsonTest(BandsReportTestCase):
    """`--json`: one line, exact key set, values matching the table."""

    def test_json_shape_and_values(self):
        base, (good, _, _) = self.cli_files()
        code, out, err = self.run_main("--base", base, "--band", good,
                                       "--json", "--min-pairs", "2")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip().count("\n"), 0)      # one line
        payload = json.loads(out)
        self.assertEqual(payload["base"], str(base))
        self.assertEqual(len(payload["bands"]), 1)
        row = payload["bands"][0]
        self.assertEqual(list(row), list(bands.JSON_KEYS))
        self.assertEqual(row["band"], str(good))
        self.assertEqual((row["n"], row["pairs"], row["wins"]), (3, 3, 3))
        self.assertAlmostEqual(row["ret"], 3.0)
        self.assertAlmostEqual(row["dd"], 0.5)
        self.assertEqual(row["calmar"], 6.0)              # 3.0 / 0.5
        self.assertIsNone(row["cost"])                    # never recorded
        self.assertIsNone(row["cost_pct"])                # never recorded either
        self.assertIsNone(row["cost_share"])              # so no share
        self.assertAlmostEqual(row["diff"], 1.0)
        self.assertEqual(row["sd"], 0.0)
        self.assertAlmostEqual(row["dd_diff"], -0.1)
        self.assertAlmostEqual(row["win"], 1.0)

    def test_json_withholds_stats_below_min_pairs(self):
        base, (good, _, _) = self.cli_files()
        code, out, err = self.run_main("--base", base, "--band", good, "--json")
        self.assertEqual(code, 0, err)
        row = json.loads(out)["bands"][0]
        self.assertEqual((row["n"], row["pairs"], row["wins"]), (3, 3, 3))
        for key in ("ret", "dd", "calmar", "cost", "cost_pct", "cost_share",
                    "diff", "sd", "dd_diff", "win"):
            self.assertIsNone(row[key], key)

    def test_json_keeps_non_ascii_path_round_trip(self):
        base = self.band_file("base.jsonl", {"w1": 1.0})
        weird = self.band_file("band-\u5e26.jsonl", {"w1": 2.0})
        code, out, err = self.run_main("--base", base, "--band", weird,
                                       "--json", "--min-pairs", "1")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.isascii())
        self.assertEqual(json.loads(out)["bands"][0]["band"], str(weird))


if __name__ == "__main__":
    unittest.main()
