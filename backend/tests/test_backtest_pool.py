"""`backend.scripts.backtest_pool` 的单元测试：不连 Mongo、不跑真回测。

引擎只在 `pool._run_backtest()` 里延迟 import，所以这里可以安全地
`mock.patch("backend.engine.backtest.BacktestEngine")`：既验证了 CLI 的退出码
契约，也不会触碰引擎的 `get_config()` / `bar_store` / 行情缓存。
"""
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from backend.scripts import backtest_pool as pool

HEADER = "code,first,last,bars,tier\n"

FULL_METRICS = {
    "total_return": 29.88,
    "benchmark_return": 11.61,
    "excess_return": 18.27,
    "max_drawdown": 26.58,
    "sharpe": 0.644,
    "total_trades": 60,
    "skipped_no_data": 42,
}
FULL_LINE = ("收益 +29.88% | 基准 +11.61% | 超额 +18.27pp | 回撤 26.58% | "
             "Sharpe 0.644 | 交易 60 笔 | 跳过 42")
EMPTY_LINE = "收益 - | 基准 - | 超额 - | 回撤 - | Sharpe - | 交易 - | 跳过 -"

CACHE_STATS = {"bars_hit": 3, "bars_miss": 1, "eval_hit": 7, "eval_miss": 2,
               "price_hit": 5, "price_miss": 0}
CACHE_LINE = ("缓存：bars 命中 3 / 未命中 1（命中率 75.0%）；"
              "eval 命中 7 / 未命中 2；price 命中 5 / 未命中 0")
ZERO_CACHE_LINE = ("缓存：bars 命中 0 / 未命中 0（命中率 —）；"
                   "eval 命中 0 / 未命中 0；price 命中 0 / 未命中 0")

# `metrics_store.cache_stats()` 的两键；命中率 3/4 = 75%。
METRICS_STATS = {"hit": 3, "miss": 1}
METRICS_CACHE_LINE = "行缓存：hit=3 miss=1（命中率 75%）"
ZERO_METRICS_CACHE_LINE = "行缓存：hit=0 miss=0（命中率 -）"

# `metrics_store.preload()` 的返回值：本次 universe 的代码数与装进快照的行数。
PRELOAD_RESULT = {"codes": 1, "rows": 726}
PRELOAD_LINE = "预载：codes=1 rows=726"
ZERO_PRELOAD_RESULT = {"codes": 0, "rows": 0}
ZERO_PRELOAD_LINE = "预载：codes=0 rows=0"
SNAPSHOT_UNKNOWN = "数据快照：未知"
# 旧产物（没有 window/scope）与引擎新口径（窗口内快照）的两行样例。
SNAPSHOT_LEGACY_LINE = "数据快照：2026-11-04 16:01:29 / 293862 行 / 277 只"
SNAPSHOT_WINDOW = {"start": "2023-11-01", "end": "2024-10-31"}
SNAPSHOT_WINDOW_LINE = ("数据快照：2023-11-05 12:00:00"
                        "（2023-11-01..2024-10-31；126913 行 / 297 只）")


def _write_csv(path, lines, header=HEADER, encoding="utf-8"):
    with open(path, "w", encoding=encoding, newline="") as fh:
        fh.write(header)
        for line in lines:
            fh.write(line + "\n")


def _row(code, bars, tier="3y"):
    return {"code": code, "first": "2015-01-05", "last": "2026-10-31",
            "bars": bars, "tier": tier}


def _run_cli(argv):
    """跑 `main(argv)` 并把 stdout/stderr 收回来（`main` 返回 int，不抛 SystemExit）。"""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = pool.main(argv)
    return rc, out.getvalue(), err.getvalue()


class _TempDirCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="backtest-pool-")

        # `_preload_metrics()` 会去问真 Mongo；CLI 用例统一打桩，免得装了
        # pymongo 的机器上跑单测时意外连库。需要看返回值的用例在自己的作用域
        # 里再 patch 一次即可（内层覆盖外层）。
        preload = mock.patch("backend.engine.metrics_store.preload",
                             return_value=dict(PRELOAD_RESULT))
        preload.start()
        self.addCleanup(preload.stop)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def path(self, name):
        return os.path.join(self.tmpdir, name)


class ParseCoverageTest(_TempDirCase):
    def test_parses_rows_and_normalizes_code(self):
        target = self.path("coverage.csv")
        _write_csv(target, [
            "600519.SH,2015-01-05,2026-10-31,2600,3y",
            "000858,2025-11-03,2026-10-31,240,1y",
        ])

        rows = pool.parse_coverage_csv(target)

        self.assertEqual(rows, [
            {"code": "600519", "first": "2015-01-05", "last": "2026-10-31",
             "bars": 2600, "tier": "3y"},
            {"code": "000858", "first": "2025-11-03", "last": "2026-10-31",
             "bars": 240, "tier": "1y"},
        ])
        self.assertIsInstance(rows[0]["code"], str)
        self.assertIsInstance(rows[0]["bars"], int)

    def test_reads_bom_csv_from_excel(self):
        target = self.path("bom.csv")
        _write_csv(target, ["600519,2015-01-05,2026-10-31,2600,3y"],
                   encoding="utf-8-sig")

        rows = pool.parse_coverage_csv(target)

        self.assertEqual([r["code"] for r in rows], ["600519"])

    def test_skips_rows_with_invalid_code(self):
        target = self.path("dirty.csv")
        _write_csv(target, [
            "ABC,2015-01-05,2026-10-31,100,3y",
            "1234567,2015-01-05,2026-10-31,100,3y",
            "600519,2015-01-05,2026-10-31,2600,3y",
        ])

        rows = pool.parse_coverage_csv(target)

        self.assertEqual([r["code"] for r in rows], ["600519"])

    def test_missing_header_column_raises(self):
        target = self.path("no_tier.csv")
        _write_csv(target, ["600519,2015-01-05,2026-10-31,2600"],
                   header="code,first,last,bars\n")

        with self.assertRaises(pool.CoverageError) as ctx:
            pool.parse_coverage_csv(target)

        self.assertIn("tier", str(ctx.exception))

    def test_missing_file_raises(self):
        with self.assertRaises(pool.CoverageError) as ctx:
            pool.parse_coverage_csv(self.path("nope.csv"))

        self.assertIn("读不了", str(ctx.exception))

    def test_empty_file_raises(self):
        target = self.path("empty.csv")
        with open(target, "w", encoding="utf-8", newline="") as fh:
            fh.write("")

        with self.assertRaises(pool.CoverageError):
            pool.parse_coverage_csv(target)


class SelectCodesTest(unittest.TestCase):
    def test_filters_3y_tier(self):
        rows = [_row("600519", 100), _row("000858", 50, "1y"),
                _row("300750", 10, "none")]

        self.assertEqual(pool.select_codes(rows, tier="3y"), ["600519"])

    def test_filters_1y_tier(self):
        rows = [_row("600519", 100), _row("000858", 50, "1y"),
                _row("300750", 10, "none")]

        self.assertEqual(pool.select_codes(rows, tier="1y"), ["000858"])

    def test_none_tier_matches_none_rows(self):
        rows = [_row("600519", 100), _row("000858", 50, "1y"),
                _row("300750", 10, "none")]

        self.assertEqual(pool.select_codes(rows, tier="none"), ["300750"])

    def test_all_keeps_every_tier(self):
        rows = [_row("600519", 100), _row("000858", 50, "1y"),
                _row("300750", 10, "none")]

        self.assertEqual(pool.select_codes(rows, tier="all"),
                         ["600519", "000858", "300750"])

    def test_sorts_by_bars_desc_then_code_asc(self):
        rows = [_row("600519", 100), _row("000001", 300), _row("600000", 100)]

        self.assertEqual(pool.select_codes(rows, tier="3y"),
                         ["000001", "600000", "600519"])

    def test_limit_truncates_after_sort(self):
        rows = [_row("600519", 10), _row("000001", 300), _row("600000", 200)]

        self.assertEqual(pool.select_codes(rows, tier="3y", limit=2),
                         ["000001", "600000"])

    def test_dedupes_preserving_order(self):
        rows = [
            _row("600519", 10),
            _row("600000", 20),
            _row("600519.SH", 99),      # 同一只票的另一种写法，bars 更高应保留在前
        ]

        self.assertEqual(pool.select_codes(rows, tier="3y"), ["600519", "600000"])

    def test_empty_result(self):
        rows = [_row("600519", 100, "1y")]

        self.assertEqual(pool.select_codes(rows, tier="none"), [])

    def test_invalid_tier_raises(self):
        with self.assertRaises(ValueError):
            pool.select_codes([_row("600519", 100)], tier="2y")

    def test_negative_limit_raises(self):
        with self.assertRaises(ValueError):
            pool.select_codes([_row("600519", 100)], limit=-1)


class BacktestPoolSummarizeTest(unittest.TestCase):
    def test_full_metrics(self):
        self.assertEqual(pool.summarize(FULL_METRICS), FULL_LINE)

    def test_missing_benchmark_blank_spans_both(self):
        metrics = {"total_return": 10.0, "benchmark_return": None,
                   "excess_return": 3.0, "max_drawdown": 5.0}

        line = pool.summarize(metrics)

        self.assertEqual(
            line,
            "收益 +10.00% | 基准 - | 超额 - | 回撤 5.00% | "
            "Sharpe - | 交易 - | 跳过 -")

    def test_all_missing(self):
        self.assertEqual(pool.summarize({}), EMPTY_LINE)
        self.assertEqual(pool.summarize(None), EMPTY_LINE)

    def test_contract_key_names(self):
        metrics = {"sharpe_ratio": -1.2, "trade_count": 0}

        line = pool.summarize(metrics)

        self.assertIn("Sharpe -1.200", line)
        self.assertIn("交易 0 笔", line)

    def test_negative_return_keeps_sign(self):
        self.assertIn("收益 -5.20%", pool.summarize({"total_return": -5.2}))


class FormatCacheStatsTest(unittest.TestCase):
    def test_full_stats_prints_bars_hit_rate(self):
        self.assertEqual(pool.format_cache_stats(CACHE_STATS), CACHE_LINE)

    def test_all_zero_prints_dash_for_rate(self):
        zeros = {key: 0 for key in pool.CACHE_STAT_KEYS}

        self.assertEqual(pool.format_cache_stats(zeros), ZERO_CACHE_LINE)

    def test_missing_keys_default_to_zero(self):
        self.assertEqual(pool.format_cache_stats({}), ZERO_CACHE_LINE)
        self.assertEqual(pool.format_cache_stats(None), ZERO_CACHE_LINE)

    def test_partial_stats_rate_uses_zero_miss(self):
        line = pool.format_cache_stats({"bars_hit": 3})

        self.assertIn("bars 命中 3 / 未命中 0（命中率 100.0%）", line)

    def test_non_int_values_default_to_zero(self):
        stats = {"bars_hit": "3", "bars_miss": 1.5, "eval_hit": None,
                 "eval_miss": True, "price_hit": 4, "price_miss": 0.0}

        line = pool.format_cache_stats(stats)

        self.assertIn("bars 命中 0 / 未命中 0（命中率 —）", line)
        self.assertIn("eval 命中 0 / 未命中 0", line)
        self.assertIn("price 命中 4 / 未命中 0", line)


class FormatMetricsCacheStatsTest(unittest.TestCase):
    """新增的 `format_metrics_cache_stats()`：只读 metrics_store 的两键。"""

    def test_full_stats_prints_hit_rate(self):
        line = pool.format_metrics_cache_stats(METRICS_STATS)

        self.assertEqual(line, METRICS_CACHE_LINE)
        self.assertIn("75%", line)

    def test_zero_denominator_prints_dash(self):
        line = pool.format_metrics_cache_stats({"hit": 0, "miss": 0})

        self.assertEqual(line, ZERO_METRICS_CACHE_LINE)
        self.assertIn("命中率 -）", line)

    def test_missing_and_none_default_to_zero(self):
        self.assertEqual(pool.format_metrics_cache_stats({}),
                         ZERO_METRICS_CACHE_LINE)
        self.assertEqual(pool.format_metrics_cache_stats(None),
                         ZERO_METRICS_CACHE_LINE)
        self.assertEqual(pool.format_metrics_cache_stats({"hit": None}),
                         ZERO_METRICS_CACHE_LINE)

    def test_non_int_and_negative_values_do_not_raise(self):
        line = pool.format_metrics_cache_stats(
            {"hit": "3", "miss": 1.5, "junk": 9})

        self.assertEqual(line, ZERO_METRICS_CACHE_LINE)

        line = pool.format_metrics_cache_stats({"hit": -3, "miss": 1})
        self.assertEqual(line, "行缓存：hit=0 miss=1（命中率 0%）")

    def test_unknown_keys_are_dropped(self):
        self.assertEqual(pool._normalize_metrics_cache_stats(
            {"hit": 3, "miss": 1, "extra": 99}), METRICS_STATS)


class FormatMetricsPreloadTest(unittest.TestCase):
    """`format_metrics_preload()` / `_normalize_metrics_preload()`：只读两键。"""

    def test_full_result_prints_codes_and_rows(self):
        self.assertEqual(pool.format_metrics_preload(PRELOAD_RESULT), PRELOAD_LINE)

    def test_missing_and_dirty_values_default_to_zero(self):
        self.assertEqual(pool.format_metrics_preload(None), ZERO_PRELOAD_LINE)
        self.assertEqual(pool.format_metrics_preload({}), ZERO_PRELOAD_LINE)
        self.assertEqual(pool.format_metrics_preload({"codes": -1, "rows": "9"}),
                         ZERO_PRELOAD_LINE)
        self.assertEqual(pool.format_metrics_preload({"codes": True, "rows": 3}),
                         "预载：codes=0 rows=3")

    def test_normalize_keeps_only_two_keys(self):
        self.assertEqual(
            pool._normalize_metrics_preload(
                {"codes": 277, "rows": 201102, "extra": 1}),
            {"codes": 277, "rows": 201102})
        self.assertEqual(pool._normalize_metrics_preload({"codes": 277}),
                         {"codes": 277, "rows": 0})


class FormatDataSnapshotTest(unittest.TestCase):
    """`format_data_snapshot()`：窗口口径写区间，旧产物保持旧格式，脏值不猜。"""

    def test_legacy_snapshot_keeps_old_format(self):
        # 旧结果文件没有 window/scope：逐字节保持改动前的格式（向后兼容）。
        self.assertEqual(
            pool.format_data_snapshot({"data_snapshot": {
                "max_updated_at": "2026-11-04 16:01:29.123456",
                "docs": 293862, "codes": 277}}),
            SNAPSHOT_LEGACY_LINE)

    def test_window_snapshot_prints_window_and_counts(self):
        # 新口径：max_updated_at 已经是窗口内的，区间与行数/只数写进同一行。
        self.assertEqual(
            pool.format_data_snapshot({"data_snapshot": {
                "max_updated_at": "2023-11-05 12:00:00",
                "docs": 126913, "codes": 297,
                "window": dict(SNAPSHOT_WINDOW), "scope": "window"}}),
            SNAPSHOT_WINDOW_LINE)

    def test_window_snapshot_with_unknown_timestamp(self):
        # 窗口合法但时间戳缺失：只把时间戳写「未知」，区间照写。
        line = pool.format_data_snapshot({"data_snapshot": {
            "docs": 126913, "codes": 297,
            "window": dict(SNAPSHOT_WINDOW)}})
        self.assertEqual(
            line,
            "数据快照：未知（2023-11-01..2024-10-31；126913 行 / 297 只）",
            "scope 不参与判定：只有 window 也走新格式")

    def test_dirty_window_degrades_to_legacy_format(self):
        # 窗口只要有一点不合法就整行退回旧格式：不抛异常、不写半截区间。
        for window in (None, "2023-11-01..2024-10-31",
                       ["2023-11-01", "2024-10-31"], 42, {},
                       {"start": "2023-11-01"}, {"end": "2024-10-31"},
                       {"start": 20231101, "end": "2024-10-31"},
                       {"start": "2023-11-01", "end": 20241031},
                       {"start": None, "end": "2024-10-31"},
                       {"start": "", "end": "2024-10-31"},
                       {"start": "   ", "end": "2024-10-31"}):
            with self.subTest(window=window):
                line = pool.format_data_snapshot({"data_snapshot": {
                    "max_updated_at": "2023-11-05 12:00:00",
                    "docs": 126913, "codes": 297, "window": window}})
                self.assertEqual(
                    line,
                    "数据快照：2023-11-05 12:00:00 / 126913 行 / 297 只")

    def test_missing_metrics_or_snapshot(self):
        self.assertEqual(pool.format_data_snapshot(None), "数据快照：未知")
        self.assertEqual(pool.format_data_snapshot({}), "数据快照：未知")
        self.assertEqual(pool.format_data_snapshot({"data_snapshot": None}),
                         "数据快照：未知")

    def test_dirty_values_are_unknown_not_guessed(self):
        line = pool.format_data_snapshot({"data_snapshot": {
            "max_updated_at": None, "docs": -1, "codes": True}})
        self.assertEqual(line, "数据快照：未知 / 未知 行 / 未知 只")

    def test_partial_snapshot(self):
        line = pool.format_data_snapshot({"data_snapshot": {
            "max_updated_at": "2026-11-04T16:01:29", "docs": 0}})
        self.assertEqual(line, "数据快照：2026-11-04T16:01:29 / 0 行 / 未知 只")


class SnapshotWindowHelperTest(unittest.TestCase):
    """`_snapshot_window()`：控制台与 JSON 共用的窗口校验，只认两份非空字符串。"""

    def test_returns_start_and_end_for_valid_window(self):
        metrics = {"data_snapshot": {
            "docs": 126913, "codes": 297,
            "window": dict(SNAPSHOT_WINDOW), "scope": "window"}}
        self.assertEqual(pool._snapshot_window(metrics), dict(SNAPSHOT_WINDOW))

    def test_drops_extra_keys_inside_window(self):
        self.assertEqual(
            pool._snapshot_window({"data_snapshot": {"window": {
                "start": "2023-11-01", "end": "2024-10-31", "tz": "UTC"}}}),
            {"start": "2023-11-01", "end": "2024-10-31"},
            "落盘的窗口只有 start/end，别的键不外泄")

    def test_legacy_and_dirty_values_return_none(self):
        cases = [
            None, {}, {"data_snapshot": None},
            {"data_snapshot": {"docs": 1, "codes": 1}},      # 旧产物：没有 window
            {"data_snapshot": {"window": None}},
            {"data_snapshot": {"window": ["2023-11-01", "2024-10-31"]}},
            {"data_snapshot": {"window": {"start": "2023-11-01"}}},
            {"data_snapshot": {"window": {"end": "2024-10-31"}}},
            {"data_snapshot": {"window": {"start": 20231101,
                                          "end": "2024-10-31"}}},
            {"data_snapshot": {"window": {"start": "2023-11-01",
                                          "end": None}}},
            {"data_snapshot": {"window": {"start": "", "end": "2024-10-31"}}},
        ]
        for metrics in cases:
            with self.subTest(metrics=metrics):
                self.assertIsNone(pool._snapshot_window(metrics))

    def test_does_not_mutate_metrics(self):
        snap = {"max_updated_at": "2023-11-05 12:00:00",
                "window": dict(SNAPSHOT_WINDOW)}
        metrics = {"data_snapshot": snap}
        pool._snapshot_window(metrics)
        self.assertEqual(snap, {"max_updated_at": "2023-11-05 12:00:00",
                                "window": dict(SNAPSHOT_WINDOW)})


class PoolBuildConfigTest(unittest.TestCase):
    """`build_config()`：rank 总是落盘，seed / cap 只在显式给了才落盘。"""

    def test_rank_defaults_to_score_and_seed_is_absent(self):
        config = pool.build_config(["600519"])

        self.assertEqual(config["selection_rank"], "score")
        self.assertNotIn("selection_random_seed", config)
        self.assertNotIn("max_etf_picks", config, "没传 cap 时不能新增 config 键")
        self.assertEqual(config["universe"], ["600519"])
        self.assertEqual(config["risk_overrides"], {"max_stocks": 5})

    def test_rank_is_lowercased_and_seed_zero_is_kept(self):
        config = pool.build_config(["600519"], selection_rank="Reverse",
                                   selection_random_seed=0)

        self.assertEqual(config["selection_rank"], "reverse")
        self.assertEqual(config["selection_random_seed"], 0,
                         "0 是合法种子，不能按真值丢")

    def test_max_etf_picks_none_is_absent_and_values_are_kept(self):
        self.assertNotIn("max_etf_picks", pool.build_config(
            ["600519"], max_etf_picks=None))

        self.assertEqual(
            pool.build_config(["600519"], max_etf_picks=3)["max_etf_picks"], 3)
        self.assertEqual(
            pool.build_config(["600519"], max_etf_picks=0)["max_etf_picks"], 0,
            "0 是显式不限，必须落盘，不能按真值丢")

    def test_invalid_max_etf_picks_raises_value_error(self):
        for bad in (-1, "abc", "2.5", 2.5, True):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    pool.build_config(["600519"], max_etf_picks=bad)

    def test_prefetch_write_absent_by_default(self):
        # 默认「写」＝不传键：config 字段集合与加这个参数之前逐字节一致。
        self.assertNotIn("prefetch_write", pool.build_config(["600519"]))
        self.assertNotIn("prefetch_write",
                         pool.build_config(["600519"], prefetch_write=None))

    def test_default_key_order_is_frozen(self):
        # 键序也是契约：JSON 里按这个顺序落盘，历史产物才能直接 diff。
        self.assertEqual(
            list(pool.build_config(["600519"])),
            ["universe", "start_date", "end_date", "initial_cash",
             "top_n", "risk_overrides", "selection_rank"])

    def test_prefetch_write_bools_are_written_verbatim(self):
        self.assertIs(
            pool.build_config(["600519"], prefetch_write=False)["prefetch_write"],
            False)
        self.assertIs(
            pool.build_config(["600519"], prefetch_write=True)["prefetch_write"],
            True)

    def test_prefetch_write_ints_are_normalized_by_bool(self):
        # 0/1 这类整型入参按 bool() 归一，落盘值永远是 JSON 布尔。
        self.assertIs(
            pool.build_config(["600519"], prefetch_write=0)["prefetch_write"],
            False, "0 必须归一成 False，不能按真值丢")
        self.assertIs(
            pool.build_config(["600519"], prefetch_write=1)["prefetch_write"],
            True)


class ParseMaxEtfPicksTest(unittest.TestCase):
    """`_parse_max_etf_picks()`：None/空串不请求，0 是显式不限，脏值报错。"""

    def test_unset_values_mean_no_request(self):
        for raw in (None, ""):
            with self.subTest(raw=raw):
                self.assertIsNone(pool._parse_max_etf_picks(raw))

    def test_zero_is_explicit_unlimited(self):
        self.assertEqual(pool._parse_max_etf_picks("0"), 0)
        self.assertEqual(pool._parse_max_etf_picks(0), 0)

    def test_positive_values(self):
        self.assertEqual(pool._parse_max_etf_picks("3"), 3)
        self.assertEqual(pool._parse_max_etf_picks(3), 3)

    def test_illegal_values_raise_value_error(self):
        for raw in ("-1", "abc", "2.5", -1, 2.5, True, False):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError) as ctx:
                    pool._parse_max_etf_picks(raw)
                self.assertIn("--max-etf-picks 需要非负整数", str(ctx.exception))


class FormatMaxEtfPicksTest(unittest.TestCase):
    """`format_max_etf_picks()`：请求值与生效值都要可见，缺回显不冒充。"""

    def test_full_echo(self):
        self.assertEqual(
            pool.format_max_etf_picks({"max_etf_picks": 2}, 2),
            "ETF 上限：2（生效 2）")

    def test_zero_and_none_echo_mean_unlimited(self):
        self.assertEqual(
            pool.format_max_etf_picks({"max_etf_picks": 0}, 0),
            "ETF 上限：不限（生效 不限）")
        # 引擎对 config=0 的回显是 None（None = 不限），不是 0。
        self.assertEqual(
            pool.format_max_etf_picks({"max_etf_picks": None}, 0),
            "ETF 上限：不限（生效 不限）")

    def test_missing_echo_falls_back_to_requested(self):
        for metrics in ({}, None):
            with self.subTest(metrics=metrics):
                self.assertEqual(pool.format_max_etf_picks(metrics, 2),
                                 "ETF 上限：2（生效 2）")

    def test_dirty_effective_writes_dash(self):
        for metrics in ({"max_etf_picks": True},
                        {"max_etf_picks": -1}, {"max_etf_picks": "2"}):
            with self.subTest(metrics=metrics):
                self.assertEqual(pool.format_max_etf_picks(metrics, 2),
                                 "ETF 上限：2（生效 -）")


class FormatSelectionRankTest(unittest.TestCase):
    """`format_selection_rank()`：生效/请求/种子三段都取自 metrics。"""

    def test_full_metrics(self):
        self.assertEqual(
            pool.format_selection_rank({
                "selection_rank": "reverse",
                "selection_rank_requested": "reverse",
                "selection_random_seed": 7}),
            "排序：reverse（请求 reverse，种子 7）")

    def test_missing_metrics_write_dashes(self):
        for metrics in ({}, None):
            self.assertEqual(pool.format_selection_rank(metrics),
                             "排序：-（请求 -，种子 -）")

    def test_fallback_requested_when_engine_has_not_echoed(self):
        self.assertEqual(
            pool.format_selection_rank({}, requested_fallback="random"),
            "排序：-（请求 random，种子 -）",
            "生效 rank 不拿请求值冒充，缺键就写 -")

    def test_zero_seed_and_uppercase_rank(self):
        self.assertEqual(
            pool.format_selection_rank({
                "selection_rank": "Random",
                "selection_rank_requested": "RANDOM",
                "selection_random_seed": 0}),
            "排序：random（请求 random，种子 0）")


class CliSelectionRankTest(_TempDirCase):
    """`--selection-rank` / `--selection-random-seed` 的 CLI 契约。

    引擎侧 `metrics["selection_rank"]` 由另一个改动提供，这里全部用假 metrics
    打桩，不依赖 `backend/engine/backtest.py` 此刻的字段。
    """

    def _coverage(self):
        target = self.path("coverage.csv")
        _write_csv(target, ["600519,2015-01-05,2026-10-31,2600,3y"])
        return target

    def _argv(self, *extra):
        return ["--coverage", self._coverage(), "--out", self.path("out.json"),
                "--quiet", *extra]

    def _run(self, result, *extra):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = result
            rc, out, err = _run_cli(self._argv(*extra))
        return rc, out, err, eng_cls

    def _done(self, metrics, config=None):
        return {"status": "done", "config": config or {}, "metrics": metrics,
                "orders": [], "nav_curve": []}

    def _payload(self):
        with open(self.path("out.json"), "r", encoding="utf-8") as fh:
            return json.load(fh)

    def test_reverse_rank_wired_into_config_and_printed(self):
        fake = self._done({
            "selection_rank": "reverse",
            "selection_rank_requested": "reverse",
            "selection_random_seed": None,
        })

        rc, out, err, eng_cls = self._run(fake, "--selection-rank", "reverse")

        self.assertEqual(rc, 0, err)
        cfg = eng_cls.call_args.args[0]
        self.assertEqual(cfg["selection_rank"], "reverse")
        self.assertNotIn("selection_random_seed", cfg)
        self.assertEqual(out.strip().splitlines(),
                         [EMPTY_LINE,
                          "引擎配置：universe=1 只 | max_etf_picks=- | "
                          "rank=reverse(seed=-)",
                          "排序：reverse（请求 reverse，种子 -）",
                          SNAPSHOT_UNKNOWN,
                          f"codes=1 out={self.path('out.json')}"])

    def test_default_rank_is_score_and_prints_no_rank_line(self):
        fake = self._done(dict(FULL_METRICS, selection_rank="score",
                               selection_rank_requested="score",
                               selection_random_seed=None))

        rc, out, err, eng_cls = self._run(fake)

        self.assertEqual(rc, 0, err)
        self.assertEqual(eng_cls.call_args.args[0]["selection_rank"], "score")
        self.assertNotIn("排序：", out, "默认路径不新增输出行")
        self.assertEqual(out.strip().splitlines(),
                         [FULL_LINE, SNAPSHOT_UNKNOWN,
                          f"codes=1 out={self.path('out.json')}"])

    def test_random_without_seed_warns_on_stderr_but_still_succeeds(self):
        # 引擎会回退 score，并在 metrics 里回显 requested=random。
        fake = self._done({
            "selection_rank": "score",
            "selection_rank_requested": "random",
            "selection_random_seed": None,
        })

        rc, out, err, eng_cls = self._run(fake, "--selection-rank", "random")

        self.assertEqual(rc, 0, "缺种子只是警告，退出码仍是 0")
        self.assertIn("警告：--selection-rank random 未配 "
                      "--selection-random-seed，引擎将回退按分排序", err)
        cfg = eng_cls.call_args.args[0]
        self.assertEqual(cfg["selection_rank"], "random")
        self.assertNotIn("selection_random_seed", cfg)
        self.assertIn("排序：score（请求 random，种子 -）", out)

    def test_negative_seed_with_random_rank_returns_2(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            rc, _, err = _run_cli(self._argv(
                "--selection-rank", "random", "--selection-random-seed", "-1"))

        self.assertEqual(rc, 2)
        self.assertIn("--selection-random-seed", err)
        eng_cls.assert_not_called()

    def test_out_json_config_and_metrics_carry_rank_fields(self):
        def _echo(task_id):
            config = eng_cls.call_args.args[0]
            return self._done({
                "selection_rank": "reverse",
                "selection_rank_requested": "reverse",
                "selection_random_seed": 3,
            }, config=dict(config))

        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.side_effect = _echo
            rc, _, err = _run_cli(self._argv(
                "--selection-rank", "reverse", "--selection-random-seed", "3"))

        self.assertEqual(rc, 0, err)
        payload = self._payload()
        self.assertIn("metrics", payload, "JSON 顶层必须有 metrics")
        self.assertEqual(payload["config"]["selection_rank"], "reverse")
        self.assertEqual(payload["config"]["selection_random_seed"], 3)
        self.assertEqual(payload["metrics"]["selection_rank"], "reverse")
        self.assertEqual(payload["metrics"]["selection_rank_requested"], "reverse")
        self.assertEqual(payload["metrics"]["selection_random_seed"], 3)

    def test_invalid_rank_returns_2(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            rc, _, err = _run_cli(self._argv("--selection-rank", "bogus"))

        self.assertEqual(rc, 2)
        self.assertIn("--selection-rank", err)
        self.assertIn("bogus", err)
        eng_cls.assert_not_called()


class CliMaxEtfPicksTest(_TempDirCase):
    """`--max-etf-picks` 的 CLI 契约；引擎全部打桩，不依赖引擎侧字段。"""

    def _coverage(self):
        target = self.path("coverage.csv")
        _write_csv(target, ["600519,2015-01-05,2026-10-31,2600,3y"])
        return target

    def _argv(self, *extra):
        return ["--coverage", self._coverage(), "--out", self.path("out.json"),
                "--quiet", *extra]

    def _run(self, metrics, *extra):
        def _echo(task_id):
            config = eng_cls.call_args.args[0]
            return {"status": "done", "config": dict(config),
                    "metrics": metrics, "orders": [], "nav_curve": []}

        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.side_effect = _echo
            rc, out, err = _run_cli(self._argv(*extra))
        return rc, out, err, eng_cls

    def _payload(self):
        with open(self.path("out.json"), "r", encoding="utf-8") as fh:
            return json.load(fh)

    def test_absent_keeps_config_and_stdout_unchanged(self):
        rc, out, err, eng_cls = self._run(dict(FULL_METRICS))

        self.assertEqual(rc, 0, err)
        cfg = eng_cls.call_args.args[0]
        self.assertNotIn("max_etf_picks", cfg)
        self.assertNotIn("ETF 上限", out, "没传参数时不能新增输出行")
        self.assertEqual(out.strip().splitlines(),
                         [FULL_LINE, SNAPSHOT_UNKNOWN,
                          f"codes=1 out={self.path('out.json')}"])
        self.assertNotIn("max_etf_picks", self._payload()["config"])

    def test_positive_cap_wired_into_config_and_printed(self):
        metrics = dict(FULL_METRICS, max_etf_picks=2)

        rc, out, err, eng_cls = self._run(
            metrics, "--max-etf-picks", "2")

        self.assertEqual(rc, 0, err)
        self.assertEqual(eng_cls.call_args.args[0]["max_etf_picks"], 2)
        self.assertEqual(out.strip().splitlines(),
                         [FULL_LINE,
                          "引擎配置：universe=1 只 | max_etf_picks=2 | "
                          "rank=score(seed=-)",
                          "ETF 上限：2（生效 2）",
                          SNAPSHOT_UNKNOWN,
                          f"codes=1 out={self.path('out.json')}"])
        self.assertEqual(self._payload()["config"]["max_etf_picks"], 2)

    def test_zero_cap_written_and_printed_as_unlimited(self):
        # 引擎把 config=0 归一成 None（不限）回显，这里按真实约定打桩。
        metrics = dict(FULL_METRICS, max_etf_picks=None)

        rc, out, err, eng_cls = self._run(
            metrics, "--max-etf-picks", "0")

        self.assertEqual(rc, 0, err)
        self.assertEqual(eng_cls.call_args.args[0]["max_etf_picks"], 0,
                         "0 必须原样写进 config")
        self.assertEqual(out.strip().splitlines(),
                         [FULL_LINE,
                          "引擎配置：universe=1 只 | max_etf_picks=0 | "
                          "rank=score(seed=-)",
                          "ETF 上限：不限（生效 不限）",
                          SNAPSHOT_UNKNOWN,
                          f"codes=1 out={self.path('out.json')}"])
        self.assertEqual(self._payload()["config"]["max_etf_picks"], 0)

    def test_invalid_values_return_2_with_exact_message(self):
        for raw in ("-1", "abc", "2.5"):
            with self.subTest(raw=raw):
                with mock.patch(
                        "backend.engine.backtest.BacktestEngine") as eng_cls:
                    rc, _, err = _run_cli(
                        self._argv("--max-etf-picks", raw))

                self.assertEqual(rc, 2)
                self.assertEqual(
                    err.strip(),
                    f"错误：--max-etf-picks 需要非负整数，收到 '{raw}'")
                eng_cls.assert_not_called()


class CliPrefetchWriteTest(_TempDirCase):
    """`--prefetch-write / --no-prefetch-write` 的 CLI 契约。

    这不是装饰性开关：2026-11-05 一次 16 格对照期间，`prefetch_bars` 联网补 K 线
    并写库，把 `daily_bars` 里 16,054 条文档改写成了实验自己的数据 —— 同一参数
    跑两遍，第二遍读到的已经不是同一份库。`--no-prefetch-write` 必须真的把
    `config["prefetch_write"] = False` 交给引擎。
    """

    def _coverage(self):
        target = self.path("coverage.csv")
        _write_csv(target, ["600519,2015-01-05,2026-10-31,2600,3y"])
        return target

    def _argv(self, *extra):
        return ["--coverage", self._coverage(), "--out", self.path("out.json"),
                "--quiet", *extra]

    def _run(self, *extra):
        """返回 (rc, out, err, 引擎收到的 config, build_config 的 kwargs)。"""
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls, \
                mock.patch.object(pool, "build_config",
                                  wraps=pool.build_config) as build:
            eng_cls.return_value.run.return_value = {
                "status": "done", "config": {},
                "metrics": dict(FULL_METRICS), "orders": [], "nav_curve": []}
            rc, out, err = _run_cli(self._argv(*extra))
        return rc, out, err, eng_cls.call_args.args[0], build.call_args.kwargs

    def test_default_passes_none_and_keeps_key_out_of_config(self):
        rc, out, err, cfg, kwargs = self._run()

        self.assertEqual(rc, 0, err)
        self.assertIsNone(kwargs["prefetch_write"],
                          "默认必须是 None：pool 是通用跑批工具，默认沿用引擎的「写」")
        self.assertNotIn("prefetch_write", cfg,
                         "默认路径不能新增 config 键，否则历史产物无法逐字节对比")
        self.assertEqual(out.strip().splitlines(),
                         [FULL_LINE, SNAPSHOT_UNKNOWN,
                          f"codes=1 out={self.path('out.json')}"])

    def test_no_prefetch_write_passes_false(self):
        rc, out, err, cfg, kwargs = self._run("--no-prefetch-write")

        self.assertEqual(rc, 0, err)
        self.assertIs(kwargs["prefetch_write"], False)
        self.assertIs(cfg["prefetch_write"], False,
                      "只读必须落到引擎 config，不能只是解析层的一个值")
        self.assertNotIn("prefetch", out.lower(), "开关本身不新增输出行")

    def test_prefetch_write_passes_true(self):
        rc, out, err, cfg, kwargs = self._run("--prefetch-write")

        self.assertEqual(rc, 0, err)
        self.assertIs(kwargs["prefetch_write"], True)
        self.assertIs(cfg["prefetch_write"], True)

    def test_parser_default_is_none_and_both_flags_bind_bools(self):
        parser = pool._build_parser()

        self.assertIsNone(parser.parse_args([]).prefetch_write)
        self.assertIs(parser.parse_args(["--no-prefetch-write"]).prefetch_write,
                      False)
        self.assertIs(parser.parse_args(["--prefetch-write"]).prefetch_write,
                      True)


class CliTest(_TempDirCase):
    def _coverage(self, lines=None):
        target = self.path("coverage.csv")
        _write_csv(target, lines if lines is not None else [
            "600519,2015-01-05,2026-10-31,2600,3y",
            "000858,2013-01-04,2026-10-31,3000,3y",
        ])
        return target

    def _argv(self, *extra):
        return ["--coverage", self._coverage(), "--out", self.path("out.json"),
                "--quiet", *extra]

    def test_bad_tier_returns_2(self):
        rc, out, err = _run_cli(["--tier", "2y"])

        self.assertEqual(rc, 2)
        self.assertIn("--tier", err)

    def test_negative_limit_returns_2(self):
        rc, _, err = _run_cli(["--limit", "-1"])

        self.assertEqual(rc, 2)
        self.assertIn("--limit", err)

    def test_negative_selection_seed_returns_2(self):
        rc, _, err = _run_cli(["--selection-random-seed", "-1"])

        self.assertEqual(rc, 2)
        self.assertIn("--selection-random-seed", err)

    def test_selection_seed_is_wired_into_config(self):
        fake = {"status": "done", "config": {}, "metrics": {},
                "orders": [], "nav_curve": []}
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = fake
            rc, _, _ = _run_cli(self._argv("--selection-random-seed", "7"))

        self.assertEqual(rc, 0)
        cfg = eng_cls.call_args.args[0]
        self.assertEqual(cfg["selection_random_seed"], 7)

    def test_selection_seed_absent_when_not_given(self):
        fake = {"status": "done", "config": {}, "metrics": {},
                "orders": [], "nav_curve": []}
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = fake
            rc, _, _ = _run_cli(self._argv())

        self.assertEqual(rc, 0)
        cfg = eng_cls.call_args.args[0]
        self.assertNotIn("selection_random_seed", cfg)

    def test_bad_date_returns_2(self):
        rc, _, err = _run_cli(["--start", "2023/11/01"])

        self.assertEqual(rc, 2)
        self.assertIn("--start", err)

    def test_argparse_type_error_returns_2(self):
        rc, _, err = _run_cli(["--limit", "abc"])

        self.assertEqual(rc, 2)
        self.assertIn("invalid int value", err)

    def test_missing_coverage_returns_2(self):
        rc, _, err = _run_cli(["--coverage", self.path("nope.csv")])

        self.assertEqual(rc, 2)
        self.assertIn("读不了", err)

    def test_empty_selection_returns_2(self):
        target = self.path("only_1y.csv")
        _write_csv(target, ["000858,2025-11-03,2026-10-31,240,1y"])

        rc, _, err = _run_cli(["--coverage", target, "--tier", "3y"])

        self.assertEqual(rc, 2)
        self.assertIn("tier=3y", err)

    def test_engine_exception_returns_1(self):
        out_path = self.path("out.json")
        with mock.patch("backend.engine.backtest.BacktestEngine",
                        side_effect=RuntimeError("boom")):
            rc, _, err = _run_cli(self._argv())

        self.assertEqual(rc, 1)
        self.assertIn("boom", err)
        self.assertIn("回测引擎异常", err)
        self.assertFalse(os.path.exists(out_path))

    def test_status_not_done_returns_1(self):
        fake = {"status": "error", "error": "无交易日数据",
                "metrics": {}, "orders": [], "nav_curve": []}
        out_path = self.path("out.json")
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = fake
            rc, _, err = _run_cli(self._argv())

        self.assertEqual(rc, 1)
        self.assertIn("无交易日数据", err)
        self.assertIn("status='error'", err)
        self.assertFalse(os.path.exists(out_path))

    def test_non_dict_result_returns_1(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = ["not", "a", "dict"]
            rc, _, err = _run_cli(self._argv())

        self.assertEqual(rc, 1)
        self.assertIn("不是 dict", err)

    def test_success_writes_json_with_defaults(self):
        out_path = self.path("out.json")
        fake = {
            "status": "done",
            "config": {"universe": ["000858", "600519"]},
            "metrics": dict(FULL_METRICS),
            "orders": [{"date": "2024-01-02", "code": "600519",
                        "action": "买入", "price": 10.0, "quantity": 100,
                        "amount": 1000.0, "score": 0.8, "features": {}}],
            "nav_curve": [{"date": "2024-01-02", "nav": 1.0}],
        }
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = fake
            rc, out, _ = _run_cli(self._argv())

        self.assertEqual(rc, 0)

        with open(out_path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertEqual(sorted(payload),
                         ["cache_stats", "cache_stats_before_reset",
                          "config", "config_echo", "metrics",
                          "metrics_cache_stats", "metrics_preload",
                          "nav_curve", "orders", "snapshot_window"])
        self.assertEqual(payload["metrics"], FULL_METRICS)
        self.assertIsNone(payload["snapshot_window"],
                          "没有 data_snapshot 的产物也要带这个键（值为 null）")
        self.assertEqual(payload["orders"], fake["orders"])
        self.assertEqual(payload["nav_curve"], fake["nav_curve"])

        cfg = eng_cls.call_args.args[0]
        self.assertEqual(cfg["universe"], ["000858", "600519"])
        self.assertEqual(cfg["start_date"], "2023-11-01")
        self.assertEqual(cfg["end_date"], "2026-10-31")
        self.assertEqual(cfg["initial_cash"], 100000.0)
        self.assertEqual(cfg["top_n"], 3)
        self.assertEqual(cfg["risk_overrides"], {"max_stocks": 5})
        eng_cls.return_value.run.assert_called_once_with(
            "pool-3y-2023-11-01-2026-10-31")

        lines = out.strip().splitlines()
        self.assertEqual(lines, [FULL_LINE, SNAPSHOT_UNKNOWN,
                                 f"codes=2 out={out_path}"])

    def test_success_wires_cli_options(self):
        out_path = self.path("out.json")
        fake = {"status": "done", "config": {}, "metrics": {},
                "orders": [], "nav_curve": []}
        argv = ["--coverage", self._coverage(), "--out", out_path, "--quiet",
                "--tier", "all", "--limit", "1", "--start", "2024-01-01",
                "--end", "2024-12-31", "--cash", "250000", "--top-n", "2",
                "--max-stocks", "4"]
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = fake
            rc, out, err = _run_cli(argv)

        self.assertEqual(rc, 0, err)
        cfg = eng_cls.call_args.args[0]
        self.assertEqual(cfg["universe"], ["000858"])       # 3000 根 > 2600 根，limit=1
        self.assertEqual(cfg["initial_cash"], 250000.0)
        self.assertEqual(cfg["top_n"], 2)
        self.assertEqual(cfg["risk_overrides"], {"max_stocks": 4})
        eng_cls.return_value.run.assert_called_once_with(
            "pool-all-2024-01-01-2024-12-31")
        self.assertEqual(out.strip().splitlines()[-1],
                         f"codes=1 out={out_path}")

        with open(out_path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertEqual(sorted(payload),
                         ["cache_stats", "cache_stats_before_reset",
                          "config", "config_echo", "metrics",
                          "metrics_cache_stats", "metrics_preload",
                          "nav_curve", "orders", "snapshot_window"])
        self.assertEqual(payload["metrics"], {})


class CliSnapshotWindowTest(_TempDirCase):
    """`--out` 的 `snapshot_window`：键恒定存在，有窗口写区间，否则 null。"""

    def _argv(self):
        coverage = self.path("coverage.csv")
        _write_csv(coverage, ["600519,2015-01-05,2026-10-31,2600,3y"])
        return ["--coverage", coverage, "--out", self.path("out.json"),
                "--quiet"]

    def _run_with_metrics(self, metrics):
        fake = {"status": "done", "config": {}, "metrics": metrics,
                "orders": [], "nav_curve": []}
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = fake
            rc, out, err = _run_cli(self._argv())
        return rc, out, err

    def _payload(self):
        with open(self.path("out.json"), "r", encoding="utf-8") as fh:
            return json.load(fh)

    def test_window_is_written_right_after_metrics(self):
        rc, out, err = self._run_with_metrics({"data_snapshot": {
            "max_updated_at": "2023-11-05 12:00:00",
            "docs": 126913, "codes": 297,
            "window": dict(SNAPSHOT_WINDOW), "scope": "window"}})

        self.assertEqual(rc, 0, err)
        payload = self._payload()
        # 键序是契约：新键紧跟 metrics，其余键与改动前逐一相同。
        self.assertEqual(list(payload), [
            "config", "config_echo", "metrics", "snapshot_window", "orders",
            "nav_curve", "cache_stats", "metrics_cache_stats",
            "metrics_preload", "cache_stats_before_reset"])
        self.assertEqual(payload["snapshot_window"], dict(SNAPSHOT_WINDOW),
                         "只落 start/end，scope 等额外键不进 payload")
        self.assertEqual(payload["metrics"]["data_snapshot"]["scope"],
                         "window", "metrics 原样落盘，不该被裁剪")
        self.assertIn(SNAPSHOT_WINDOW_LINE, out)

    def test_legacy_snapshot_writes_null(self):
        rc, out, err = self._run_with_metrics({"data_snapshot": {
            "max_updated_at": "2026-11-04 16:01:29",
            "docs": 293862, "codes": 277}})

        self.assertEqual(rc, 0, err)
        self.assertIsNone(self._payload()["snapshot_window"],
                          "旧产物没有 window，落 null 而不是编一个区间")
        self.assertIn(SNAPSHOT_LEGACY_LINE, out)

    def test_missing_snapshot_writes_null(self):
        rc, _, err = self._run_with_metrics(dict(FULL_METRICS))

        self.assertEqual(rc, 0, err)
        self.assertIsNone(self._payload()["snapshot_window"])

    def test_dirty_window_writes_null(self):
        for window in (None, "2023-11-01..2024-10-31", {},
                       {"start": "2023-11-01"},
                       {"start": 20231101, "end": "2024-10-31"}):
            with self.subTest(window=window):
                rc, _, err = self._run_with_metrics({"data_snapshot": {
                    "max_updated_at": "2023-11-05 12:00:00",
                    "docs": 1, "codes": 1, "window": window}})
                self.assertEqual(rc, 0, err)
                self.assertIsNone(self._payload()["snapshot_window"])


class CliCacheStatsTest(_TempDirCase):
    """`--cache-stats` 的打印 / JSON 契约；引擎与缓存函数全部打桩。"""

    FAKE = {"status": "done", "config": {}, "metrics": {}, "orders": [],
            "nav_curve": []}
    RESET_RETURN = {"bars": 2, "evals": 5}

    def _argv(self, *extra):
        coverage = self.path("coverage.csv")
        _write_csv(coverage, ["600519,2015-01-05,2026-10-31,2600,3y"])
        return ["--coverage", coverage, "--out", self.path("out.json"),
                "--quiet", *extra]

    def _run(self, argv, reset_return=None, stats=None, metrics_stats=None):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls, \
             mock.patch("backend.engine.qbot_strategies.reset_runtime_caches",
                        return_value=(self.RESET_RETURN if reset_return is None
                                      else reset_return)), \
             mock.patch("backend.engine.qbot_strategies.cache_stats",
                        return_value=(dict(CACHE_STATS) if stats is None
                                      else stats)), \
             mock.patch("backend.engine.metrics_store.reset_metrics_cache"), \
             mock.patch("backend.engine.metrics_store.cache_stats",
                        return_value=(dict(METRICS_STATS)
                                      if metrics_stats is None
                                      else metrics_stats)):
            eng_cls.return_value.run.return_value = dict(self.FAKE)
            rc, out, err = _run_cli(argv)
        return rc, out, err, eng_cls

    def _payload(self):
        with open(self.path("out.json"), "r", encoding="utf-8") as fh:
            return json.load(fh)

    def test_flag_prints_cache_line(self):
        out_path = self.path("out.json")

        rc, out, err, _ = self._run(self._argv("--cache-stats"))

        self.assertEqual(rc, 0, err)
        # 摘要 → 行缓存 → 预载 → qbot 缓存 → codes：原有「缓存：」行不丢，
        # 新增两行都在它前面，且相对顺序固定。
        self.assertEqual(out.strip().splitlines(),
                         [EMPTY_LINE, SNAPSHOT_UNKNOWN, METRICS_CACHE_LINE,
                          PRELOAD_LINE, CACHE_LINE,
                          f"codes=1 out={out_path}"])
        self.assertIn("行缓存", out)
        self.assertIn("预载", out)
        self.assertIn("缓存：", out)

    def test_no_flag_hides_line_but_json_keeps_stats(self):
        out_path = self.path("out.json")

        rc, out, err, _ = self._run(self._argv())

        self.assertEqual(rc, 0, err)
        self.assertNotIn("缓存：", out)
        self.assertEqual(out.strip().splitlines(),
                         [EMPTY_LINE, SNAPSHOT_UNKNOWN, f"codes=1 out={out_path}"])

        payload = self._payload()
        self.assertEqual(payload["cache_stats"], CACHE_STATS)
        self.assertEqual(payload["cache_stats_before_reset"],
                         {"bars": 2, "evals": 5})

    def test_reset_runs_before_engine(self):
        manager = mock.Mock()
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls, \
             mock.patch("backend.engine.qbot_strategies.reset_runtime_caches",
                        return_value={"bars": 0, "evals": 0}) as reset_mock, \
             mock.patch("backend.engine.qbot_strategies.cache_stats",
                        return_value=dict(CACHE_STATS)):
            eng_cls.return_value.run.return_value = dict(self.FAKE)
            manager.attach_mock(reset_mock, "reset")
            manager.attach_mock(eng_cls, "engine")
            rc, _, err = _run_cli(self._argv())

        self.assertEqual(rc, 0, err)
        reset_mock.assert_called_once_with()
        names = [call[0] for call in manager.mock_calls]
        self.assertIn("reset", names)
        self.assertIn("engine", names)
        self.assertLess(names.index("reset"), names.index("engine"))

    def test_json_normalizes_missing_and_non_int_stats(self):
        rc, _, err, _ = self._run(
            self._argv(), stats={"bars_hit": 3, "eval_miss": "7"})

        self.assertEqual(rc, 0, err)
        self.assertEqual(self._payload()["cache_stats"], {
            "bars_hit": 3, "bars_miss": 0, "eval_hit": 0, "eval_miss": 0,
            "price_hit": 0, "price_miss": 0,
        })

    def test_reset_return_normalized_to_two_keys(self):
        rc, _, err, _ = self._run(self._argv(), reset_return={"bars": 2})

        self.assertEqual(rc, 0, err)
        self.assertEqual(self._payload()["cache_stats_before_reset"],
                         {"bars": 2, "evals": 0})


class CliMetricsCacheStatsTest(_TempDirCase):
    """`metrics_store` 行缓存：跑前 reset、跑后计数进控制台与 JSON。"""

    FAKE = {"status": "done", "config": {}, "metrics": {}, "orders": [],
            "nav_curve": []}

    def _argv(self, *extra):
        coverage = self.path("coverage.csv")
        _write_csv(coverage, ["600519,2015-01-05,2026-10-31,2600,3y"])
        return ["--coverage", coverage, "--out", self.path("out.json"),
                "--quiet", *extra]

    def _patches(self, metrics_stats=None):
        """qbot 两套缓存 + metrics_store 行缓存全部打桩，引擎也打桩。"""
        return (
            mock.patch("backend.engine.backtest.BacktestEngine"),
            mock.patch("backend.engine.qbot_strategies.reset_runtime_caches",
                       return_value={"bars": 0, "evals": 0}),
            mock.patch("backend.engine.qbot_strategies.cache_stats",
                       return_value=dict(CACHE_STATS)),
            mock.patch("backend.engine.metrics_store.reset_metrics_cache"),
            mock.patch("backend.engine.metrics_store.cache_stats",
                       return_value=(dict(METRICS_STATS)
                                     if metrics_stats is None else metrics_stats)),
        )

    def _payload(self):
        with open(self.path("out.json"), "r", encoding="utf-8") as fh:
            return json.load(fh)

    def test_reset_called_once_before_engine(self):
        manager = mock.Mock()
        engine_patch, qbot_reset_patch, qbot_stats_patch, \
            metrics_reset_patch, metrics_stats_patch = self._patches()
        with engine_patch as eng_cls, qbot_reset_patch, qbot_stats_patch, \
                metrics_reset_patch as metrics_reset, metrics_stats_patch:
            eng_cls.return_value.run.return_value = dict(self.FAKE)
            manager.attach_mock(metrics_reset, "metrics_reset")
            manager.attach_mock(eng_cls, "engine")
            rc, _, err = _run_cli(self._argv())

        self.assertEqual(rc, 0, err)
        metrics_reset.assert_called_once_with()
        names = [call[0] for call in manager.mock_calls]
        self.assertLess(names.index("metrics_reset"), names.index("engine"))

    def test_json_always_has_metrics_cache_stats(self):
        engine_patch, qbot_reset_patch, qbot_stats_patch, \
            metrics_reset_patch, metrics_stats_patch = self._patches()
        with engine_patch as eng_cls, qbot_reset_patch, qbot_stats_patch, \
                metrics_reset_patch, metrics_stats_patch:
            eng_cls.return_value.run.return_value = dict(self.FAKE)
            rc, out, err = _run_cli(self._argv())      # 没开 --cache-stats

        self.assertEqual(rc, 0, err)
        self.assertNotIn("行缓存", out)
        payload = self._payload()
        self.assertIn("metrics_cache_stats", payload)
        self.assertEqual(payload["metrics_cache_stats"], METRICS_STATS)
        # 原有 cache_stats 六键不受影响。
        self.assertEqual(payload["cache_stats"], CACHE_STATS)

    def test_json_normalizes_dirty_metrics_stats(self):
        engine_patch, qbot_reset_patch, qbot_stats_patch, \
            metrics_reset_patch, metrics_stats_patch = self._patches(
                metrics_stats={"hit": -2, "miss": "1", "extra": 7})
        with engine_patch as eng_cls, qbot_reset_patch, qbot_stats_patch, \
                metrics_reset_patch, metrics_stats_patch:
            eng_cls.return_value.run.return_value = dict(self.FAKE)
            rc, _, err = _run_cli(self._argv())

        self.assertEqual(rc, 0, err)
        self.assertEqual(self._payload()["metrics_cache_stats"],
                         {"hit": 0, "miss": 0})

    def test_flag_prints_metrics_line_without_losing_cache_line(self):
        engine_patch, qbot_reset_patch, qbot_stats_patch, \
            metrics_reset_patch, metrics_stats_patch = self._patches()
        with engine_patch as eng_cls, qbot_reset_patch, qbot_stats_patch, \
                metrics_reset_patch, metrics_stats_patch:
            eng_cls.return_value.run.return_value = dict(self.FAKE)
            rc, out, err = _run_cli(self._argv("--cache-stats"))

        self.assertEqual(rc, 0, err)
        lines = out.strip().splitlines()
        self.assertEqual(lines[1], SNAPSHOT_UNKNOWN)   # 摘要之后先讲数据版本
        self.assertEqual(lines[2], METRICS_CACHE_LINE)
        self.assertIn("行缓存：hit=3 miss=1（命中率 75%）", lines)
        self.assertIn(CACHE_LINE, lines)               # 原有行不丢


class CliMetricsPreloadTest(_TempDirCase):
    """池快照预载：reset 之后、引擎之前调一次，结果无条件进 JSON。"""

    FAKE = {"status": "done", "config": {}, "metrics": {}, "orders": [],
            "nav_curve": []}

    def _argv(self, *extra):
        coverage = self.path("coverage.csv")
        _write_csv(coverage, ["600519,2015-01-05,2026-10-31,2600,3y",
                              "000858,2015-01-05,2026-10-31,3000,3y"])
        return ["--coverage", coverage, "--out", self.path("out.json"),
                "--quiet", *extra]

    def _payload(self):
        with open(self.path("out.json"), "r", encoding="utf-8") as fh:
            return json.load(fh)

    def test_preload_called_once_between_reset_and_engine(self):
        manager = mock.Mock()
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls, \
             mock.patch("backend.engine.qbot_strategies.reset_runtime_caches",
                        return_value={"bars": 0, "evals": 0}), \
             mock.patch("backend.engine.qbot_strategies.cache_stats",
                        return_value=dict(CACHE_STATS)), \
             mock.patch("backend.engine.metrics_store.reset_metrics_cache") as reset, \
             mock.patch("backend.engine.metrics_store.cache_stats",
                        return_value=dict(METRICS_STATS)), \
             mock.patch("backend.engine.metrics_store.preload",
                        return_value=dict(PRELOAD_RESULT)) as preload:
            eng_cls.return_value.run.return_value = dict(self.FAKE)
            manager.attach_mock(reset, "reset")
            manager.attach_mock(preload, "preload")
            manager.attach_mock(eng_cls, "engine")
            rc, _, err = _run_cli(self._argv())

        self.assertEqual(rc, 0, err)
        # 参数的 codes 就是本次 universe（按 bars 降序、已归一）。
        preload.assert_called_once_with("fund_flow", ["000858", "600519"])
        names = [call[0] for call in manager.mock_calls]
        self.assertEqual(names.count("preload"), 1, "预载只做一次，别逐只查")
        self.assertLess(names.index("reset"), names.index("preload"))
        self.assertLess(names.index("preload"), names.index("engine"))
        self.assertEqual(self._payload()["metrics_preload"], PRELOAD_RESULT)

    def test_json_keeps_zero_preload_when_it_failed(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls, \
             mock.patch("backend.engine.metrics_store.preload",
                        return_value=dict(ZERO_PRELOAD_RESULT)):
            eng_cls.return_value.run.return_value = dict(self.FAKE)
            rc, out, err = _run_cli(self._argv())      # 没开 --cache-stats

        self.assertEqual(rc, 0, err)
        self.assertEqual(self._payload()["metrics_preload"], ZERO_PRELOAD_RESULT,
                         "预载失败也要写键，值是全 0")
        self.assertNotIn("预载", out, "没开 --cache-stats 就不打印")

    def test_dirty_preload_result_is_normalised(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls, \
             mock.patch("backend.engine.metrics_store.preload",
                        return_value={"codes": "277", "rows": -1, "extra": 3}):
            eng_cls.return_value.run.return_value = dict(self.FAKE)
            rc, _, err = _run_cli(self._argv())

        self.assertEqual(rc, 0, err)
        self.assertEqual(self._payload()["metrics_preload"], ZERO_PRELOAD_RESULT)

    def test_flag_prints_preload_line_before_cache_line(self):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls, \
             mock.patch("backend.engine.qbot_strategies.cache_stats",
                        return_value=dict(CACHE_STATS)):
            eng_cls.return_value.run.return_value = dict(self.FAKE)
            rc, out, err = _run_cli(self._argv("--cache-stats"))

        self.assertEqual(rc, 0, err)
        lines = out.strip().splitlines()
        self.assertIn(PRELOAD_LINE, lines)
        self.assertLess(lines.index(PRELOAD_LINE), lines.index(CACHE_LINE),
                        "预载行紧跟在行缓存之后，原有输出行的相对顺序不变")
        self.assertEqual(lines[-1], f"codes=2 out={self.path('out.json')}")


class ReadCodesFileTest(_TempDirCase):
    def test_reads_codes_in_order_skipping_blank_and_comments(self):
        target = self.path("codes.txt")
        with open(target, "w", encoding="utf-8", newline="") as fh:
            fh.write("# 自选池\n")
            fh.write("\n")
            fh.write("  600519  \n")
            fh.write("\t000858\n")
            fh.write("510300\n")
            fh.write("   # 沪深300ETF\n")
            fh.write("159915")                     # 末行没有换行

        self.assertEqual(pool.read_codes_file(target),
                         ["600519", "000858", "510300", "159915"])

    def test_missing_file_raises_file_not_found(self):
        with self.assertRaises(FileNotFoundError):
            pool.read_codes_file(self.path("nope.txt"))

    def test_empty_file_returns_empty_list(self):
        target = self.path("empty.txt")
        with open(target, "w", encoding="utf-8", newline=""):
            pass

        self.assertEqual(pool.read_codes_file(target), [])


class FilterByTypeTest(unittest.TestCase):
    CODES = ["600519", "510300", "000001", "159915", "300750", "588000"]

    def test_all_returns_input_unchanged(self):
        self.assertEqual(pool.filter_by_type(self.CODES, "all"), self.CODES)

    def test_all_is_default(self):
        self.assertEqual(pool.filter_by_type(self.CODES), self.CODES)

    def test_etf_keeps_only_etf_codes_in_order(self):
        self.assertEqual(pool.filter_by_type(self.CODES, "etf"),
                         ["510300", "159915", "588000"])

    def test_stock_keeps_only_stock_codes_in_order(self):
        self.assertEqual(pool.filter_by_type(self.CODES, "stock"),
                         ["600519", "000001", "300750"])

    def test_empty_input_stays_empty(self):
        self.assertEqual(pool.filter_by_type([], "etf"), [])

    def test_invalid_filter_type_raises(self):
        with self.assertRaises(ValueError) as ctx:
            pool.filter_by_type(self.CODES, "fund")

        self.assertIn("filter_type", str(ctx.exception))


class CliCodesFileTest(_TempDirCase):
    ORDERS = [{"date": "2024-01-02", "code": "600519", "action": "买入",
               "price": 10.0, "quantity": 100, "amount": 1000.0,
               "score": 0.8, "features": {}}]

    def _codes_file(self, lines):
        target = self.path("codes.txt")
        with open(target, "w", encoding="utf-8", newline="") as fh:
            for line in lines:
                fh.write(line + "\n")
        return target

    def _done(self, orders=None):
        return {"status": "done", "config": {}, "metrics": {},
                "orders": self.ORDERS if orders is None else orders,
                "nav_curve": []}

    def _run_with_engine(self, argv, result=None):
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.return_value = (
                self._done() if result is None else result)
            rc, out, err = _run_cli(argv)
        return rc, out, err, eng_cls

    def test_codes_file_overrides_missing_coverage(self):
        codes_path = self._codes_file(["# 自选池", "", "600519", "000858"])
        out_path = self.path("out.json")
        argv = ["--coverage", self.path("nope.csv"), "--codes-file", codes_path,
                "--out", out_path, "--quiet"]

        rc, out, err, eng_cls = self._run_with_engine(argv)

        self.assertEqual(rc, 0, err)
        cfg = eng_cls.call_args.args[0]
        self.assertEqual(cfg["universe"], ["600519", "000858"])
        self.assertEqual(out.strip().splitlines()[-1],
                         f"codes=2 out={out_path}")

    def test_codes_file_with_limit_takes_first_n(self):
        codes_path = self._codes_file(["600519", "000858", "300750"])
        out_path = self.path("out.json")
        argv = ["--codes-file", codes_path, "--limit", "2",
                "--out", out_path, "--quiet"]

        rc, _, err, eng_cls = self._run_with_engine(argv)

        self.assertEqual(rc, 0, err)
        self.assertEqual(eng_cls.call_args.args[0]["universe"],
                         ["600519", "000858"])

    def test_filter_type_etf_filters_selected_codes(self):
        codes_path = self._codes_file(["600519", "510300", "159915"])
        out_path = self.path("out.json")
        argv = ["--codes-file", codes_path, "--filter-type", "etf",
                "--out", out_path, "--quiet"]

        rc, out, err, eng_cls = self._run_with_engine(argv)

        self.assertEqual(rc, 0, err)
        self.assertEqual(eng_cls.call_args.args[0]["universe"],
                         ["510300", "159915"])
        self.assertEqual(out.strip().splitlines()[-1],
                         f"codes=2 out={out_path}")

    def test_filter_type_stock_filters_selected_codes(self):
        codes_path = self._codes_file(["600519", "510300", "159915"])
        argv = ["--codes-file", codes_path, "--filter-type", "stock",
                "--out", self.path("out.json"), "--quiet"]

        rc, _, err, eng_cls = self._run_with_engine(argv)

        self.assertEqual(rc, 0, err)
        self.assertEqual(eng_cls.call_args.args[0]["universe"], ["600519"])

    def test_filter_type_with_coverage_selection(self):
        coverage = self.path("coverage.csv")
        _write_csv(coverage, [
            "600519,2015-01-05,2026-10-31,2600,3y",
            "510300,2015-01-05,2026-10-31,2600,3y",
        ])
        argv = ["--coverage", coverage, "--filter-type", "etf",
                "--out", self.path("out.json"), "--quiet"]

        rc, _, err, eng_cls = self._run_with_engine(argv)

        self.assertEqual(rc, 0, err)
        self.assertEqual(eng_cls.call_args.args[0]["universe"], ["510300"])

    def test_invalid_filter_type_returns_2(self):
        rc, _, err = _run_cli(["--filter-type", "fund"])

        self.assertEqual(rc, 2)
        self.assertIn("--filter-type", err)
        self.assertIn("fund", err)

    def test_missing_codes_file_returns_2(self):
        missing = self.path("nope.txt")
        rc, _, err = _run_cli(["--codes-file", missing,
                               "--out", self.path("out.json")])

        self.assertEqual(rc, 2)
        self.assertIn("--codes-file", err)
        self.assertIn(missing, err)

    def test_empty_codes_file_returns_2(self):
        codes_path = self._codes_file(["# 只有注释", ""])
        rc, _, err = _run_cli(["--codes-file", codes_path,
                               "--out", self.path("out.json")])

        self.assertEqual(rc, 2)
        self.assertIn("没有可用代码", err)

    def test_filter_removing_every_code_returns_2(self):
        codes_path = self._codes_file(["600519"])
        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            rc, _, err = _run_cli(["--codes-file", codes_path,
                                   "--filter-type", "etf",
                                   "--out", self.path("out.json"), "--quiet"])

        self.assertEqual(rc, 2)
        self.assertIn("--filter-type", err)
        eng_cls.assert_not_called()

    def test_orders_out_writes_orders_json_and_creates_parent(self):
        orders_path = self.path(os.path.join("nested", "orders.json"))
        out_path = self.path("out.json")
        codes_path = self._codes_file(["600519"])
        argv = ["--codes-file", codes_path, "--out", out_path,
                "--orders-out", orders_path, "--quiet"]

        rc, _, err, _ = self._run_with_engine(argv)

        self.assertEqual(rc, 0, err)
        self.assertTrue(os.path.exists(orders_path))
        with open(orders_path, "r", encoding="utf-8") as fh:
            raw = fh.read()
        self.assertEqual(json.loads(raw), self.ORDERS)
        self.assertIn("买入", raw)                 # ensure_ascii=False
        self.assertTrue(raw.startswith("[\n {"))   # indent=1

        with open(out_path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertEqual(payload["orders"], self.ORDERS)

    def test_orders_out_defaults_to_empty_list(self):
        orders_path = self.path("orders.json")
        result = {"status": "done", "config": {}, "metrics": {}, "nav_curve": []}
        argv = ["--codes-file", self._codes_file(["600519"]),
                "--out", self.path("out.json"),
                "--orders-out", orders_path, "--quiet"]

        rc, _, err, _ = self._run_with_engine(argv, result)

        self.assertEqual(rc, 0, err)
        with open(orders_path, "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), [])

    def test_orders_out_not_written_when_backtest_fails(self):
        orders_path = self.path("orders.json")
        argv = ["--codes-file", self._codes_file(["600519"]),
                "--out", self.path("out.json"),
                "--orders-out", orders_path, "--quiet"]
        with mock.patch("backend.engine.backtest.BacktestEngine",
                        side_effect=RuntimeError("boom")):
            rc, _, err = _run_cli(argv)

        self.assertEqual(rc, 1)
        self.assertIn("boom", err)
        self.assertFalse(os.path.exists(orders_path))


# ---------------------------------------------------------------------------
# 配置回声：`build_config_echo()` / `format_config_echo()` / `--out` 里同一份。
#
# 事故复盘：调用方把代码清单塞进 `config["codes"]`（引擎读 `config["universe"]`）、
# 把 `max_etf_picks` 塞进 `risk_overrides`（引擎读顶层键），16 格回测全「无交易日
# 数据」，产物里却没有任何「用户要什么 vs 引擎收到什么」的记录。下面这组用例锁的
# 就是这份回声：它必须来自**真正交给引擎的那份 config**，而不是事后从结果反推。
# ---------------------------------------------------------------------------
class BuildConfigEchoTest(unittest.TestCase):
    def _echo(self, codes=(), config_kwargs=None, **echo_kwargs):
        return pool.build_config_echo(
            pool.build_config(codes, **(config_kwargs or {})), **echo_kwargs)

    def test_key_set_and_order_match_the_documented_contract(self):
        echo = self._echo(["600519"])

        self.assertEqual(tuple(echo), pool.CONFIG_ECHO_KEYS)
        self.assertEqual(set(echo), {
            "universe_size", "universe_first", "universe_last",
            "max_etf_picks", "max_etf_picks_requested",
            "selection_rank", "selection_rank_requested",
            "selection_random_seed",
            "codes_file", "filter_type", "limit", "start", "end",
            "top_n", "max_stocks",
        })
        self.assertEqual(len(echo), 15)

    def test_universe_size_counts_deduped_codes_in_engine_order(self):
        echo = self._echo(["600519", "000858", "600519", "159915"])

        self.assertEqual(echo["universe_size"], 3)
        self.assertEqual(echo["universe_first"], "600519")
        self.assertEqual(echo["universe_last"], "159915")

    def test_empty_universe_echoes_zero_and_explicit_nulls(self):
        echo = self._echo([])

        self.assertEqual(echo["universe_size"], 0)
        self.assertIn("universe_first", echo)      # 显式 null，不是缺键
        self.assertIn("universe_last", echo)
        self.assertIsNone(echo["universe_first"])
        self.assertIsNone(echo["universe_last"])

    def test_absent_quota_and_rank_are_none_but_rank_echoes_score(self):
        echo = self._echo(["600519"])

        self.assertIsNone(echo["max_etf_picks"])
        self.assertIsNone(echo["max_etf_picks_requested"])
        self.assertEqual(echo["selection_rank"], "score")   # build_config 总是写
        self.assertIsNone(echo["selection_rank_requested"])
        self.assertIsNone(echo["selection_random_seed"])

    def test_written_quota_is_echoed_next_to_requested(self):
        echo = self._echo(["600519"],
                          config_kwargs={"max_etf_picks": 2},
                          max_etf_picks_requested="2")

        self.assertEqual(echo["max_etf_picks"], 2)
        self.assertEqual(echo["max_etf_picks_requested"], "2")

    def test_requested_but_missing_quota_is_the_accident_signature(self):
        # 事故形态：CLI 传了 2，config 顶层却没有 max_etf_picks（被塞进
        # risk_overrides）。回声把两边并排摆出来，断链一眼可见。
        config = pool.build_config(["600519"])
        config["risk_overrides"]["max_etf_picks"] = 2

        echo = pool.build_config_echo(config, max_etf_picks_requested="2")

        self.assertNotIn("max_etf_picks", config)   # 引擎读不到
        self.assertIsNone(echo["max_etf_picks"])
        self.assertEqual(echo["max_etf_picks_requested"], "2")

    def test_rank_and_seed_are_echoed_as_written(self):
        echo = self._echo(["600519"],
                          config_kwargs={"selection_rank": "REVERSE",
                                         "selection_random_seed": 0},
                          selection_rank_requested="REVERSE")

        self.assertEqual(echo["selection_rank"], "reverse")   # 落盘统一小写
        self.assertEqual(echo["selection_rank_requested"], "REVERSE")
        self.assertEqual(echo["selection_random_seed"], 0)    # 0 是合法种子

    def test_cli_values_are_copied_verbatim(self):
        echo = pool.build_config_echo(
            pool.build_config(["600519"], start="2024-01-01",
                              end="2024-12-31", top_n=2, max_stocks=4),
            codes_file="/app/data/codes3y.txt", filter_type="etf", limit=7,
            start="2024-01-01", end="2024-12-31", top_n=2, max_stocks=4)

        self.assertEqual(echo["codes_file"], "/app/data/codes3y.txt")
        self.assertEqual(echo["filter_type"], "etf")
        self.assertEqual(echo["limit"], 7)
        self.assertEqual(echo["start"], "2024-01-01")
        self.assertEqual(echo["end"], "2024-12-31")
        self.assertEqual(echo["top_n"], 2)
        self.assertEqual(echo["max_stocks"], 4)

    def test_dirty_config_never_raises(self):
        for config in (None, [], {"universe": None}, {"universe": 42},
                       {"universe": "600519"}):
            with self.subTest(config=config):
                echo = pool.build_config_echo(config)

                self.assertEqual(echo["universe_size"], 0)
                self.assertIsNone(echo["universe_first"])
                self.assertIsNone(echo["universe_last"])

    def test_non_string_codes_are_stringified(self):
        echo = pool.build_config_echo({"universe": [600519, 159915]})

        self.assertEqual(echo["universe_first"], "600519")
        self.assertEqual(echo["universe_last"], "159915")

    def test_duplicate_codes_count_once(self):
        # `read_codes_file()` 保留用户手写的重复行，所以引擎收到的 universe
        # 可能带重复；`universe_size` 按去重口径算（与 first/last 同源）。
        config = pool.build_config(["600519", "600519", "000858"])

        echo = pool.build_config_echo(config)

        self.assertEqual(config["universe"], ["600519", "600519", "000858"])
        self.assertEqual(echo["universe_size"], 2)
        self.assertEqual(echo["universe_first"], "600519")
        self.assertEqual(echo["universe_last"], "000858")


class FormatConfigEchoTest(unittest.TestCase):
    def _echo(self, **overrides):
        base = {"universe_size": 277, "max_etf_picks": 1,
                "selection_rank": "score", "selection_random_seed": None,
                "max_etf_picks_requested": "1"}
        base.update(overrides)
        return base

    def test_full_echo_prints_one_line(self):
        self.assertEqual(
            pool.format_config_echo(self._echo()),
            "引擎配置：universe=277 只 | max_etf_picks=1 | rank=score(seed=-)")

    def test_zero_is_printed_as_zero_not_dash(self):
        line = pool.format_config_echo(
            self._echo(max_etf_picks=0, selection_random_seed=0))

        self.assertIn("max_etf_picks=0", line)
        self.assertIn("rank=score(seed=0)", line)

    def test_missing_values_are_dashes(self):
        self.assertEqual(
            pool.format_config_echo({}),
            "引擎配置：universe=- 只 | max_etf_picks=- | rank=-(seed=-)")

    def test_dirty_values_do_not_raise(self):
        line = pool.format_config_echo({"universe_size": "abc",
                                        "max_etf_picks": "many",
                                        "selection_rank": None,
                                        "selection_random_seed": "x"})

        self.assertIn("universe=- 只", line)
        self.assertIn("max_etf_picks=-", line)
        self.assertIn("rank=-(seed=-)", line)

    def test_show_only_when_something_was_requested(self):
        self.assertFalse(pool._show_config_echo(self._echo(
            max_etf_picks_requested=None)))
        for key, value in (("max_etf_picks_requested", "0"),
                           ("selection_rank_requested", "score"),
                           ("selection_random_seed", 0)):
            with self.subTest(key=key):
                self.assertTrue(
                    pool._show_config_echo(self._echo(**{key: value})))

    def test_show_is_false_for_non_dict(self):
        self.assertFalse(pool._show_config_echo(None))


class CliConfigEchoTest(_TempDirCase):
    """CLI 侧：默认路径带 echo 且 stdout 不变；显式请求才多打一行。"""

    def _coverage(self):
        target = self.path("coverage.csv")
        _write_csv(target, [
            "600519,2015-01-05,2026-10-31,2600,3y",
            "000858,2013-01-04,2026-10-31,3000,3y",
        ])
        return target

    def _codes_file(self, lines):
        target = self.path("codes.txt")
        with open(target, "w", encoding="utf-8", newline="") as fh:
            for line in lines:
                fh.write(line + "\n")
        return target

    def _argv(self, *extra, coverage=True):
        argv = ["--out", self.path("out.json"), "--quiet", *extra]
        if coverage:
            argv = ["--coverage", self._coverage(), *argv]
        return argv

    def _run(self, argv):
        # 引擎把构造时拿到的 config 原样回显，payload["config"] 才是真东西：
        # 回声要能直接和它对照（而不是和空 dict 对照）。
        def _run(task_id):
            return {"status": "done",
                    "config": dict(eng_cls.call_args.args[0]),
                    "metrics": dict(FULL_METRICS),
                    "orders": [], "nav_curve": []}

        with mock.patch("backend.engine.backtest.BacktestEngine") as eng_cls:
            eng_cls.return_value.run.side_effect = _run
            rc, out, err = _run_cli(argv)
        return rc, out, err, eng_cls

    def _payload(self):
        with open(self.path("out.json"), "r", encoding="utf-8") as fh:
            return json.load(fh)

    def test_default_payload_carries_echo_matching_the_engine_universe(self):
        rc, out, err, eng_cls = self._run(self._argv())

        self.assertEqual(rc, 0, err)
        payload = self._payload()
        echo = payload["config_echo"]
        cfg = eng_cls.call_args.args[0]

        self.assertEqual(echo["universe_size"], len(cfg["universe"]))
        self.assertEqual(echo["universe_size"], 2)
        self.assertEqual(echo["universe_first"], cfg["universe"][0])
        self.assertEqual(echo["universe_last"], cfg["universe"][-1])
        self.assertEqual((echo["universe_first"], echo["universe_last"]),
                         ("000858", "600519"))      # bars 降序，与引擎同序
        # payload["config"] 是引擎回显的那份 config：两边 universe 同源。
        self.assertEqual(payload["config"]["universe"], cfg["universe"])
        self.assertIsNone(echo["max_etf_picks"])
        self.assertIsNone(echo["max_etf_picks_requested"])
        self.assertEqual(echo["selection_rank"], "score")
        self.assertIsNone(echo["selection_rank_requested"])
        self.assertIsNone(echo["selection_random_seed"])
        self.assertIsNone(echo["codes_file"])
        self.assertEqual(echo["filter_type"], "all")
        self.assertEqual(echo["limit"], 0)
        self.assertEqual(echo["start"], "2023-11-01")
        self.assertEqual(echo["end"], "2026-10-31")
        self.assertEqual(echo["top_n"], 3)
        self.assertEqual(echo["max_stocks"], 5)
        self.assertEqual(list(echo), list(pool.CONFIG_ECHO_KEYS))
        # `config` 本身没被塞进回声键：payload 顶层并列，不污染引擎回显。
        self.assertNotIn("config_echo", payload["config"])

    def test_first_and_last_follow_the_filtered_universe_order(self):
        codes_path = self._codes_file(["600519", "510300", "159915"])
        rc, _, err, eng_cls = self._run(self._argv(
            "--codes-file", codes_path, "--filter-type", "etf",
            coverage=False))

        self.assertEqual(rc, 0, err)
        cfg = eng_cls.call_args.args[0]
        echo = self._payload()["config_echo"]

        self.assertEqual(cfg["universe"], ["510300", "159915"])
        self.assertEqual(echo["universe_size"], 2)
        self.assertEqual(echo["universe_first"], "510300")
        self.assertEqual(echo["universe_last"], "159915")
        self.assertEqual(echo["filter_type"], "etf")
        self.assertEqual(echo["codes_file"], codes_path)

    def test_limit_is_echoed_verbatim(self):
        codes_path = self._codes_file(["600519", "000858", "300750"])
        rc, _, err, _ = self._run(self._argv(
            "--codes-file", codes_path, "--limit", "2", coverage=False))

        self.assertEqual(rc, 0, err)
        echo = self._payload()["config_echo"]

        self.assertEqual(echo["limit"], 2)
        self.assertEqual(echo["universe_size"], 2)
        self.assertEqual(echo["universe_last"], "000858")

    def test_codes_file_duplicates_count_once_in_echo(self):
        codes_path = self._codes_file(["600519", "600519", "000858"])
        rc, _, err, eng_cls = self._run(self._argv(
            "--codes-file", codes_path, coverage=False))

        self.assertEqual(rc, 0, err)
        cfg = eng_cls.call_args.args[0]
        echo = self._payload()["config_echo"]

        self.assertEqual(cfg["universe"], ["600519", "600519", "000858"])
        self.assertEqual(echo["universe_size"], 2)      # 去重口径
        self.assertEqual(echo["universe_last"], "000858")

    def test_max_etf_picks_two_is_echoed_both_sides_and_printed(self):
        rc, out, err, eng_cls = self._run(self._argv("--max-etf-picks", "2"))

        self.assertEqual(rc, 0, err)
        cfg = eng_cls.call_args.args[0]
        echo = self._payload()["config_echo"]

        self.assertEqual(cfg["max_etf_picks"], 2)
        self.assertEqual(echo["max_etf_picks"], 2)
        self.assertEqual(echo["max_etf_picks_requested"], "2")
        # 引擎回显的那份 config 与回声块同一口径。
        self.assertEqual(self._payload()["config"]["max_etf_picks"], 2)
        self.assertIn("引擎配置：universe=2 只 | max_etf_picks=2 | "
                      "rank=score(seed=-)", out.splitlines())

    def test_explicit_default_rank_is_distinguishable_from_not_passing_it(self):
        rc, out, err, _ = self._run(self._argv("--selection-rank", "score"))

        self.assertEqual(rc, 0, err)
        echo = self._payload()["config_echo"]

        self.assertEqual(echo["selection_rank"], "score")
        self.assertEqual(echo["selection_rank_requested"], "score")
        self.assertIn("引擎配置：universe=2 只 | max_etf_picks=- | "
                      "rank=score(seed=-)", out.splitlines())

    def test_random_rank_and_zero_seed_are_echoed(self):
        rc, out, err, _ = self._run(self._argv(
            "--selection-rank", "random", "--selection-random-seed", "0"))

        self.assertEqual(rc, 0, err)
        echo = self._payload()["config_echo"]

        self.assertEqual(echo["selection_rank"], "random")
        self.assertEqual(echo["selection_rank_requested"], "random")
        self.assertEqual(echo["selection_random_seed"], 0)
        self.assertIn("rank=random(seed=0)", out)

    def test_default_stdout_is_unchanged(self):
        rc, out, err, _ = self._run(self._argv())

        self.assertEqual(rc, 0, err)
        self.assertNotIn("引擎配置：", out, "默认路径不能新增 stdout 行")
        self.assertEqual(out.strip().splitlines(),
                         [FULL_LINE, SNAPSHOT_UNKNOWN,
                          f"codes=2 out={self.path('out.json')}"])

    def test_echo_survives_json_roundtrip_unchanged(self):
        rc, _, err, _ = self._run(self._argv(
            "--max-etf-picks", "2", "--selection-rank", "reverse",
            "--selection-random-seed", "7"))

        self.assertEqual(rc, 0, err)
        payload = self._payload()
        echo = payload["config_echo"]
        dumped = json.dumps(payload, ensure_ascii=False)

        self.assertIn('"config_echo"', dumped)      # ensure_ascii=False 可读
        self.assertIn('"universe_size"', dumped)
        self.assertEqual(json.loads(dumped), payload)
        self.assertEqual(json.loads(dumped)["config_echo"], echo)
        self.assertEqual(json.loads(json.dumps(echo, ensure_ascii=False)), echo)


if __name__ == "__main__":
    unittest.main()
