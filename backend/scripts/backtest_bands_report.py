"""Which bands in a sweep of walk-forward runs actually beat the baseline, and by
how much? `backtest_significance` tests one candidate against a baseline and
`backtest_noise_sweep` asks whether a ranking edge survives random seeds; both
assume a handful of files. This tool is for the other moment: dozens of `--band`
JSONL files produced by the same walk-forward segmentation and one `--base` to
judge them against. For each band it intersects labels with the base and reports
three paired numbers -- `diff` (the mean of band ret - base ret on the shared
windows) with `sd`, the sample stdev of those differences; `dd_diff` (the mean
of band dd - base dd, where positive means the band digs deeper, so smaller is
better); and `win` (the fraction of shared windows the band won) -- next to the
band's own `ret` / `dd` means, so a gain is not mistaken for a level. Those
levels get a risk-aware reading from two more columns: `calmar` is the band's
mean `ret` over its own mean `dd` (bigger is better, `-` unless `dd` is
positive) and `cost` is the mean of the per-segment `cost` field the
walk-forward harness writes only with `--track-costs on` (yuan, `-` when no
compared record carries one). Yuan alone does not say how much of the gain the
fees ate, so `cost%` sits next to it: `cost_share` is
`cost_pct / (ret + cost_pct)`, a 0..1 fraction (0.08 = costs ate 8% of the
gross gain, printed `8.00%`), where `cost_pct` is that harness field as a
percent of the segment's starting cash. The denominator is a sum because `ret`
is the *net* return percent (the engine has already deducted the costs) while
`cost_pct` is the cost percent: only their sum is the gross return, the base a
cost can honestly be a share of. The share is `-` when either mean is missing
or that gross return is not positive -- a band that lost enough to eat its own
fees too has no gain left to take a share of, and dividing by a non-positive
base would print a sign-flipped number. A net return that is merely negative
is still published, as a share above 100% (the gross gain is positive but
smaller than the fee), which is exactly the case the column exists to expose.
The table is sorted by `diff`, so the leader board is the first thing you read,
and a band with fewer than `--min-pairs` overlapping labels is shown with
dashes instead of a mean one window could flip. It describes rather than
tests: walk-forward windows overlap, so n pairs are not n independent samples,
and there is no p-value here -- that is `backtest_significance`'s job.
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys

#: `--min-pairs` default: a band with fewer shared labels than this gets its
#: counts printed but no means (the row shows `n=<k>` and dashes).
DEFAULT_MIN_PAIRS = 8

#: Placeholder for a cell this tool refuses to invent a number for. It is an
#: ASCII hyphen on purpose: the whole report is pure ASCII (see `_ascii_safe`),
#: so an em dash would break `str.isascii()` and cp1252 consoles.
DASH = "-"

#: Widest a band cell may get. A longer basename is clipped with `...` so one
#: pathologically long file name cannot push the table past 100 columns; the
#: untruncated path stays available in `--json`. 28 is what the 11 columns of a
#: nominal row (4 dp numbers, 2 dp percents) need to land on 100 columns:
#: 28 + 1 + 6 + 6 + 6 + 4 + 5 + 7 + 7 + 7 + 3 = 80, plus 10 `  ` separators.
BAND_CELL_WIDTH = 28

#: Table columns in print order: (title, alignment). `calmar`, `cost` and the
#: derived `cost%` sit between the band's own levels and the paired `diff`, so
#: a row reads level -> risk-adjusted level -> cost -> cost share ->
#: comparison. The `n` column switches to `n=<k>` for a band that did not reach
#: `--min-pairs` (see `_table_cells`).
TABLE_COLUMNS = (
    ("band", "left"), ("n", "right"), ("ret", "right"), ("dd", "right"),
    ("calmar", "right"), ("cost", "right"), ("cost%", "right"),
    ("diff", "right"), ("sd", "right"), ("dd_diff", "right"),
    ("win", "right"),
)

#: Keys of one band object in `--json`, in output order. `n` and `pairs` are the
#: same count under two names (the table names the column `n`, `pairs` says what
#: it counts), and `win` is the rate `wins / pairs` those operands produce.
#: `calmar` / `cost` / `cost_share` are null exactly where the table prints `-`;
#: `cost_pct` is the mean the `cost%` column is derived from and has no column
#: of its own, so it is null wherever the other statistics are withheld.
JSON_KEYS = ("band", "n", "ret", "dd", "calmar", "cost", "cost_pct",
             "cost_share", "diff", "sd", "dd_diff", "win", "wins", "pairs")

#: Fixed footnote: the definition of the two difference columns. `--json` omits
#: it (a machine does not need the legend), the table always ends with it.
FOOTNOTE = ("note: diff = band - base; sd is the sample stdev of the paired "
            "differences")

#: Header note: dd is the one column where a bigger number is worse, so the sign
#: of `dd_diff` is spelled out instead of left to the reader.
DD_NOTE = "dd: smaller is better (dd_diff > 0 = band drawdown is deeper)"

#: Header note for the risk-adjusted ratio: unlike `dd`, bigger is better here,
#: and it is the band's own ret / dd -- not a difference against the base.
CALMAR_NOTE = "calmar: ret / dd, bigger is better"

#: Header note for the cost share: a share above 100% is not a bug, it is the
#: normal reading for a band whose net return is negative, so the note says so
#: instead of leaving the reader to wonder whether the arithmetic broke.
COST_SHARE_NOTE = ("cost%: cost_pct / (ret + cost_pct); > 100% = the band lost "
                   "money")


class Band(list):
    """`list[dict]` of usable rows, plus `path` and the skipped-line count."""

    def __init__(self, rows=(), *, path: str = "", skipped: int = 0):
        super().__init__(rows)
        self.path = str(path)
        self.skipped = int(skipped)


# --- loading and coercion -------------------------------------------------

def _text(value) -> str:
    return "" if value is None else str(value).strip()


def _as_float(value):
    """float(value); None / bool / unconvertible / NaN / inf all become None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _round(value, digits: int = 4):
    """Round to `digits`; None / non-finite / non-numeric become None."""
    number = _as_float(value)
    if number is None:
        return None
    rounded = round(number, digits)
    return 0.0 if rounded == 0 else rounded


def load_band(path) -> Band:
    """Read one band JSONL into a `Band`; unusable lines are skipped and counted.

    A line is usable when it is a JSON object with a non-empty `label`, a
    numeric `ret`, and either no `status` or the literal `done`. The `status`
    rule matters because a segment that is still running (or died before it
    wrote a result) has no reading yet; folding it in as 0 would pull every mean
    toward zero. A null or empty `status` counts as "none recorded" and is
    accepted, so hand-written fixtures need no extra key.

    `dd` is optional: a row with a `ret` but no usable `dd` still counts for the
    ret columns, it just cannot take part in `dd_diff` (see `summarize_band`).

    `cost` is optional too and is kept exactly as the harness wrote it (only
    `--track-costs on` writes the field at all); `summarize_band` coerces and
    averages the usable ones, so a missing or unparsable `cost` never drops a
    row. `cost_pct` (the same cost as a percent of the segment's starting cash)
    follows the identical rule and is likewise left untouched here.

    Unlike `backtest_noise_sweep.load_band`, an empty file returns an empty
    `Band` instead of raising: `--band` is a list, and one empty file must not
    sink the other rows -- the caller decides whether that is fatal. A missing
    file still raises `OSError`.
    """
    band = Band(path=str(path))
    index_of: dict[str, int] = {}
    with open(path, "r", encoding="utf-8-sig", errors="replace") as handle:
        for line in handle:
            text = line.strip()
            if not text:
                band.skipped += 1
                continue
            try:
                row = json.loads(text)
            except (json.JSONDecodeError, TypeError, ValueError):
                band.skipped += 1
                continue
            if not isinstance(row, dict):
                band.skipped += 1
                continue
            label = _text(row.get("label"))
            ret = _as_float(row.get("ret"))
            status = _text(row.get("status"))
            if not label or ret is None or (status and status != "done"):
                band.skipped += 1
                continue
            clean = dict(row)
            clean["label"] = label
            clean["ret"] = ret
            clean["dd"] = _as_float(row.get("dd"))
            if label in index_of:
                # Bands are appended incrementally: re-running a segment adds a
                # newer line at the end of the file instead of rewriting the old
                # one, so the later row carries the newer values and wins. The
                # first position is kept so file order stays stable.
                band[index_of[label]] = clean
            else:
                index_of[label] = len(band)
                band.append(clean)
    return band


# --- pairing and per-band statistics --------------------------------------

def paired_rows(base, band) -> list:
    """`[(label, base_row, band_row), ...]` for labels both files carry.

    Pairing is a plain label intersection in base order: a label only the base
    has (the band never ran that window) or only the band has (the base did not)
    cannot be compared, because there is no counterpart to subtract.
    """
    index = {row.get("label"): row for row in band or ()}
    return [(row.get("label"), row, index[row.get("label")])
            for row in base or () if row.get("label") in index]


def _mean(values, digits: int = 4):
    """Rounded mean of `values`, or None when there is nothing to average."""
    return _round(statistics.mean(values), digits) if values else None


def _calmar(ret, dd):
    """`ret / dd` rounded to 2 dp; None unless both exist and `dd` > 0.

    Both operands are already means in percent, so the ratio is dimensionless.
    A non-positive `dd` has no usable reading -- zero would divide by zero, and
    a negative drawdown would turn a loss into a winning-looking ratio -- so it
    prints `-` like a missing value instead of inventing a number.
    """
    ret_value = _as_float(ret)
    dd_value = _as_float(dd)
    if ret_value is None or dd_value is None or dd_value <= 0:
        return None
    return _round(ret_value / dd_value, 2)


def _cost_share(ret, cost_pct):
    """Cost as a share of the gross return: `cost_pct / (ret + cost_pct)`.

    `ret` is the net return percent (the engine has already taken the costs out
    of cash) and `cost_pct` is the cost as a percent of the segment's starting
    cash, so `ret + cost_pct` is the gross return percent -- the only base a
    cost can honestly be a share of. The result is a fraction rounded to 4 dp
    like the other ratios (0.08 = costs ate 8% of the gross gain), never a
    percent: `--json` carries the fraction and `_fmt_share` does the x100 for
    the table.

    None when either operand is missing, or when `ret + cost_pct <= 0`: with no
    positive gross return there is no gain left to take a share of, and the
    ratio would be either a division by zero or a sign-flipped number. A
    *negative* `ret` is fine while the gross return stays positive -- that
    reads as a share above 1.0 (e.g. ret = -0.5, cost_pct = 1.0 -> 2.0, the
    cost was 200% of a 0.5% gross gain), which is exactly the reading the
    column exists to surface.
    """
    ret_value = _as_float(ret)
    pct_value = _as_float(cost_pct)
    if ret_value is None or pct_value is None:
        return None
    gross = ret_value + pct_value
    if gross <= 0:
        return None
    return _round(pct_value / gross, 4)


def _sd(values):
    """Rounded sample stdev; 0.0 for one value, None for none.

    n == 1 is 0.0 rather than None because callers do arithmetic on it: one
    difference really has no spread, and a None would only add a branch (the
    same convention as `backtest_noise_sweep`).
    """
    if len(values) > 1:
        return _round(statistics.stdev(values))
    return 0.0 if values else None


def summarize_band(base, band, *, path="",
                   min_pairs: int = DEFAULT_MIN_PAIRS) -> dict:
    """One table/JSON row: counts, the band's own means, and the paired stats.

    `n` is the number of labels present in both files with a usable `ret` on
    both sides -- the count `--min-pairs` is compared against. `ret` / `dd` are
    the band's *own* means over exactly those paired labels, not over all of its
    rows: mixing a band mean over 40 windows with a base mean over 8 would
    compare two different samples and call the gap an improvement. `dd` is
    optional, so `dd_diff` may rest on fewer pairs than `n`.

    `diff` is the mean of `band_ret - base_ret` (positive = the band earned
    more) and `dd_diff` the mean of `band_dd - base_dd` (positive = the band's
    drawdown is deeper, i.e. worse). `sd` is `statistics.stdev` of the paired
    ret differences (n-1), which is why it is 0.0 at n == 1. `win` is
    `wins / pairs`, where `wins` counts strictly positive differences -- a tie
    is not a win.

    `calmar` is `ret / dd` on those same own-means: None unless both exist and
    `dd > 0`, otherwise the ratio rounded to 2 dp. `cost` is the mean, in yuan
    and rounded to 2 dp, of the per-segment `cost` field over the compared
    labels that recorded one (the harness writes it only under
    `--track-costs on`, so a band may carry it on some rows or none).

    `cost_pct` is the mean, in percent and rounded to 2 dp, of the per-segment
    `cost_pct` field (`cost / that segment's starting cash * 100`) over the same
    compared labels, skipping the rows that carry no usable value. `cost_share`
    is `cost_pct / (ret + cost_pct)` on those two *means*, a 0..1 fraction
    rounded to 4 dp (0.08 = costs ate 8% of the gross gain), never a percent:
    `--json` keeps the fraction and the table multiplies it by 100 for the
    `cost%` cell. The denominator is the sum because `ret` is the net return
    percent (the engine has already deducted the costs) while `cost_pct` is the
    cost percent, so only `ret + cost_pct` is the gross return the cost was
    paid out of. It is None when either mean is missing, or when
    `ret + cost_pct <= 0`: with no positive gross return a "share" would be a
    division by zero or a sign-flipped number. A net return that is merely
    negative still publishes a value -- a share above 1.0, e.g. ret = -0.5 with
    cost_pct = 1.0 gives 2.0 -- because "the costs ate more than the net gain"
    is exactly what the column is for.

    Every statistic -- `calmar`, `cost`, `cost_pct`, `cost_share` included -- is
    withheld when `ranked` is False, so a row never mixes numbers the table
    publishes with numbers it refuses to.

    `ranked` is the internal flag behind `--min-pairs`: when it is False every
    statistic is None (the table prints dashes) while `n`, `pairs` and `wins`
    stay filled, so "how much data is there" is never hidden by "we refuse to
    summarise it". `--min-pairs 0` brings the numbers back for every band with
    at least one pair.
    """
    band_rets: list[float] = []
    band_dds: list[float] = []
    band_costs: list[float] = []
    band_cost_pcts: list[float] = []
    ret_diffs: list[float] = []
    dd_diffs: list[float] = []
    for _, base_row, band_row in paired_rows(base, band):
        base_ret = _as_float(base_row.get("ret"))
        band_ret = _as_float(band_row.get("ret"))
        if base_ret is None or band_ret is None:
            continue
        band_rets.append(band_ret)
        ret_diffs.append(band_ret - base_ret)
        base_dd = _as_float(base_row.get("dd"))
        band_dd = _as_float(band_row.get("dd"))
        if base_dd is not None and band_dd is not None:
            band_dds.append(band_dd)
            dd_diffs.append(band_dd - base_dd)
        cost = _as_float(band_row.get("cost"))
        if cost is not None:
            band_costs.append(cost)
        cost_pct = _as_float(band_row.get("cost_pct"))
        if cost_pct is not None:
            band_cost_pcts.append(cost_pct)
    n = len(ret_diffs)
    wins = sum(1 for value in ret_diffs if value > 0)
    ranked = n > 0 and n >= int(min_pairs)
    ret_mean = _mean(band_rets) if ranked else None
    dd_mean = _mean(band_dds) if ranked else None
    cost_pct_mean = _mean(band_cost_pcts, 2) if ranked else None
    return {
        "band": str(path or getattr(band, "path", "")),
        "n": n,
        "ret": ret_mean,
        "dd": dd_mean,
        "calmar": _calmar(ret_mean, dd_mean),
        "cost": _mean(band_costs, 2) if ranked else None,
        "cost_pct": cost_pct_mean,
        "cost_share": _cost_share(ret_mean, cost_pct_mean),
        "diff": _mean(ret_diffs) if ranked else None,
        "sd": _sd(ret_diffs) if ranked else None,
        "dd_diff": _mean(dd_diffs) if ranked else None,
        "win": _round(wins / n) if ranked else None,
        "wins": wins,
        "pairs": n,
        "ranked": ranked,
    }


def sort_rows(rows) -> list:
    """`diff` descending; bands without a published diff go last, in input order.

    Sorting is stable, so equal diffs keep the command-line order and the table
    is reproducible run to run. A band under `--min-pairs` has no reported diff
    (the table would print a dash and hide the sort key), so it is parked at the
    bottom instead of shuffling the ranked rows around it.
    """
    def key(row):
        row = row or {}
        diff = _as_float(row.get("diff"))
        if row.get("ranked", True) and diff is not None:
            return (0, -diff)
        return (1, 0.0)

    return sorted(rows or (), key=key)


# --- report ---------------------------------------------------------------

def _basename(path) -> str:
    """Last path component: both `a/b.jsonl` and `a\\b.jsonl` give `b.jsonl`."""
    text = "" if path is None else str(path).strip()
    for separator in ("/", "\\"):
        text = text.rsplit(separator, 1)[-1]
    return text


def _ascii_safe(text) -> str:
    """`text` with every non-ASCII character escaped, so the report is ASCII.

    File names are the only user data the table prints, and a Chinese one would
    otherwise break `isascii()` and cp1252 consoles. The escape is reversible,
    and `--json` keeps the real path anyway.
    """
    return str(text).encode("ascii", "backslashreplace").decode("ascii")


def _clip(text: str, width: int) -> str:
    """Cut `text` to `width` characters, ending in `...` only when it was cut."""
    if width <= 0 or len(text) <= width:
        return text
    if width <= 3:
        return text[:width]
    return text[:width - 3] + "..."


def _pad(text: str, width: int, align: str) -> str:
    """Pad to `width` (plain `len`: the report is ASCII by construction)."""
    gap = max(0, width - len(text))
    return text + " " * gap if align == "left" else " " * gap + text


def _fmt_num(value, digits: int = 4, *, signed: bool = False) -> str:
    """Fixed-point cell; `-` when there is no number.

    `signed` adds an explicit `+`, used by the difference columns so a gain is
    not silently guessed from the absence of a minus. `ret` / `dd` / `calmar` /
    `cost` are levels and print plain; the `cost%` cell is `_fmt_share`'s job
    because it is the one column measured in percent.
    """
    number = _as_float(value)
    if number is None:
        return DASH
    if number == 0:
        number = 0.0                    # never print "-0.0000"
    if signed:
        return f"{number:+.{digits}f}"  # zero prints as +0.0000, not blank
    return f"{number:.{digits}f}"


def _fmt_share(value) -> str:
    """`cost_share` (a 0..1 fraction) as a percent cell; `-` when absent.

    Only this cell multiplies by 100: `--json` keeps the fraction, so the two
    views can never disagree about the unit. A share above 1.0 (the costs ate
    more than the gross gain, which happens while the net return is negative)
    prints as e.g. `200.00%` instead of being clipped at 100 -- that reading is
    the point of the column.
    """
    number = _as_float(value)
    if number is None:
        return DASH
    if number == 0:
        number = 0.0                    # never print "-0.00%"
    return f"{number * 100:.2f}%"


def _table_cells(row) -> list:
    """One row dict -> the 11 cell strings, in `TABLE_COLUMNS` order."""
    row = row or {}
    try:
        n = int(row.get("n") or 0)
    except (TypeError, ValueError):
        n = 0
    ranked = bool(row.get("ranked", True))
    # A band under --min-pairs says how many pairs it has (`n=3`) right where
    # the count column is, instead of just disappearing from the table.
    n_cell = str(n) if ranked else f"n={n}"
    win_cell = DASH
    wins = row.get("wins")
    if ranked and _as_float(row.get("win")) is not None and wins is not None:
        win_cell = f"{int(wins)}/{n}"
    return [
        _clip(_ascii_safe(_basename(row.get("band"))), BAND_CELL_WIDTH),
        n_cell,
        _fmt_num(row.get("ret")),
        _fmt_num(row.get("dd")),
        _fmt_num(row.get("calmar"), 2),
        _fmt_num(row.get("cost"), 2),
        _fmt_share(row.get("cost_share")),
        _fmt_num(row.get("diff"), signed=True),
        _fmt_num(row.get("sd"), signed=True),
        _fmt_num(row.get("dd_diff"), signed=True),
        win_cell,
    ]


def format_table(rows, *, base=None, min_pairs: int = DEFAULT_MIN_PAIRS) -> str:
    """Render the whole report: one pure-ASCII line per band, plus the legend.

    Rows are printed in the order given -- `main` sorts them with `sort_rows` so
    the table and `--json` agree, and this function stays a pure renderer.
    Missing keys and non-finite numbers print as `-` instead of raising: the
    report is a human's last exit, so a broken row must not take the table down.

    `min_pairs` is echoed in the header for reference only: the suppression
    itself already happened in `summarize_band`, so a row can never show dashes
    here and numbers in JSON.
    """
    rows = [row for row in (rows or ()) if isinstance(row, dict)]
    titles = [title for title, _ in TABLE_COLUMNS]
    body = [_table_cells(row) for row in rows]
    widths = [max([len(titles[index])]
                  + [len(cells[index]) for cells in body])
              for index in range(len(titles))]
    table_width = sum(widths) + 2 * (len(widths) - 1)

    def render(cells) -> str:
        return "  ".join(_pad(cell, widths[index], TABLE_COLUMNS[index][1])
                         for index, cell in enumerate(cells)).rstrip()

    lines = [
        f"bands report  base={_ascii_safe(_basename(base))}  "
        f"bands={len(rows)}  min-pairs={int(min_pairs)}",
        DD_NOTE,
        CALMAR_NOTE,
        COST_SHARE_NOTE,
        "=" * table_width,
    ]
    if rows:
        lines.extend([render(titles), "-" * table_width])
        lines.extend(render(cells) for cells in body)
        lines.append("-" * table_width)
    else:
        lines.append("(no bands to compare)")
    withheld = sum(1 for row in rows if not row.get("ranked", True))
    if withheld:
        lines.append(f"note: {withheld} band(s) have no pairs or fewer than "
                     f"{int(min_pairs)} paired labels; stats withheld "
                     f"({DASH}).")
    lines.append(FOOTNOTE)
    return "\n".join(lines)


# --- CLI ------------------------------------------------------------------

def _min_pairs_type(value: str) -> int:
    """`--min-pairs N` as a non-negative int (argparse turns a raise into rc 2)."""
    try:
        count = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("--min-pairs must be an integer")
    if count < 0:
        raise argparse.ArgumentTypeError("--min-pairs must be >= 0")
    return count


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.backtest_bands_report",
        description="Pair every --band walk-forward JSONL against one --base by "
                    "label and print one table sorted by diff "
                    "(= band ret - base ret).",
        epilog="exit codes: 0 = table printed, 2 = bad args, unreadable file, "
               "empty --base, or no --band sharing a label with --base. "
               "Example: python -m backend.scripts.backtest_bands_report "
               "--base wf_base.jsonl --band wf_a.jsonl --band wf_b.jsonl --json")
    parser.add_argument("--base", required=True, metavar="PATH",
                        help="baseline walk-forward JSONL every band is paired "
                             "against")
    parser.add_argument("--band", dest="bands", required=True, action="append",
                        metavar="PATH",
                        help="band JSONL, repeatable; one table row per file")
    parser.add_argument("--min-pairs", dest="min_pairs", type=_min_pairs_type,
                        default=DEFAULT_MIN_PAIRS, metavar="N",
                        help=f"bands with fewer paired labels print dashes "
                             f"(default {DEFAULT_MIN_PAIRS})")
    parser.add_argument("--json", dest="as_json", action="store_true",
                        help="print one line of JSON instead of the table")
    return parser


def _fail(message: str) -> int:
    """Fatal input problem: one `error:` line on stderr and exit code 2."""
    print(f"error: {message}", file=sys.stderr)
    return 2


def main(argv=None) -> int:
    """CLI entry: 0 = report printed, 2 = bad args / unreadable input / no pairs.

    A single band with zero pairs is *not* fatal: it is a row of the table with
    `n=0` (and a warning on stderr), because one broken file among twenty should
    not waste the other nineteen. Only when no band shares a single label with
    the base is there nothing to report at all -- that is a usage error.
    """
    try:
        args = _build_parser().parse_args(argv)
    except SystemExit as exc:  # argparse already printed usage; only map the rc
        return 0 if not exc.code else 2

    try:
        base = load_band(args.base)
    except OSError as exc:
        return _fail(f"cannot read --base file {args.base}: {exc}")
    if not base:
        return _fail(f"--base file has no usable rows: {args.base}")

    loaded = []
    for path in args.bands:
        try:
            loaded.append((path, load_band(path)))
        except OSError as exc:
            return _fail(f"cannot read --band file {path}: {exc}")

    base_labels = {row["label"] for row in base}
    paired = 0
    for path, band in loaded:
        if {row["label"] for row in band} & base_labels:
            paired += 1
        else:
            print(f"warning: band {path} shares 0 labels with the base",
                  file=sys.stderr)
    if not paired:
        return _fail(f"no --band file shares a label with --base "
                     f"({len(base)} usable labels in the base); nothing to pair")

    rows = sort_rows([
        summarize_band(base, band, path=path, min_pairs=args.min_pairs)
        for path, band in loaded
    ])
    skipped = base.skipped + sum(band.skipped for _, band in loaded)

    if args.as_json:
        payload = {"base": str(args.base),
                   "bands": [{key: row.get(key) for key in JSON_KEYS}
                             for row in rows]}
        # One line, ASCII-only: a non-ASCII path becomes \uXXXX escapes, which
        # json.loads turns straight back into the original string.
        print(json.dumps(payload, ensure_ascii=True))
    else:
        print(format_table(rows, base=args.base, min_pairs=args.min_pairs))
        print(f"skipped_lines={skipped}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
