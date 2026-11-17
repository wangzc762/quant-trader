"""``strategy_coverage`` 与「覆盖不足就印 n/a」的单测。

背景：账本 ``account_equity_history`` 只有最近 21 个交易日，而日报要跑 60 个
交易日窗口。旧实现用唯一能拿到的一个点算出 ``0.00%``——「没数据」被渲染成
「收益为零」，今天这个 0 碰巧对，换个窗口就会撒谎。本文件锁三件事：

1. ``strategy_coverage`` 的判定：90% 门槛、按日期去重、脏输入跳过而不抛异常；
2. 覆盖不足时 ``strategy_ret`` / ``excess`` 是 ``None`` 而不是 ``0.0``；
3. 覆盖充足时渲染与旧版逐字节相同（golden 字符串直接取自
   ``test_shadow_benchmark.py`` / ``test_shadow_benchmark_windows.py``），
   不足时才出现 ``现行 n/a（净值覆盖 21/60 天）`` / ``超额 n/a``。

纯函数部分只吃显式输入，不连库、不读文件；端到端用例把 ``load_*`` 与
``simulate`` 全部打桩。
"""
import contextlib
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

from backend.scripts import shadow_benchmark as sb


def _window(count: int, *, end: date = date(2026, 11, 16)) -> list[str]:
    """生成以 ``end`` 结尾、连续 ``count`` 个自然日的升序日期字符串。"""
    return [
        (end - timedelta(days=offset)).isoformat()
        for offset in range(count - 1, -1, -1)
    ]


WINDOW100 = _window(100)
WINDOW60 = _window(60)
WINDOW20 = WINDOW60[-20:]

#: 覆盖充足时的冻结 golden：与 ``test_shadow_benchmark.py`` 里
#: ``test_exact_line_matches_required_format`` 的期望字符串逐字节相同。
GOLDEN_FULL = (
    "影子：近58交易日 被动篮子-8.5%（5只×5次抽签，区间-18.3%~-2.7%/65%仓位）"
    "｜现行规则+0.0%｜超额+8.5pp"
)


def _equity(days, *, total: float = 5600.0) -> list[dict]:
    """给每个交易日造一行总资产不变的账本。"""
    return [{"record_date": day, "total_assets": total} for day in days]


def _report(**overrides) -> dict:
    """一份 60 日窗口报告；默认覆盖不足（21/60），收益与超额都是 ``None``。"""
    report = {
        "start": WINDOW60[0],
        "end": WINDOW60[-1],
        "days": 60,
        "strategy_ret": None,
        "strategy_source": "insufficient-coverage",
        "basket_mean": -2.35,
        "basket_min": -3.9,
        "basket_max": -0.6,
        "n_baskets": 5,
        "invest": 0.65,
        "seeds": [101, 102, 103, 104, 105],
        "excess": None,
        "coverage": {"covered": 21, "required": 60, "sufficient": False},
    }
    report.update(overrides)
    return report


def _ok_report(**overrides) -> dict:
    """一份 20 日窗口、覆盖充足（20/20）的报告，数值对齐旧多窗口单测。"""
    report = {
        "start": WINDOW20[0],
        "end": WINDOW20[-1],
        "days": 20,
        "strategy_ret": -0.0,
        "strategy_source": "equity-history",
        "basket_mean": -3.12,
        "basket_min": -5.0,
        "basket_max": -1.0,
        "n_baskets": 5,
        "invest": 0.65,
        "seeds": [101, 102, 103, 104, 105],
        "excess": 3.12,
        "coverage": {"covered": 20, "required": 20, "sufficient": True},
    }
    report.update(overrides)
    return report


def _patch_pipeline(case, *, equity_days) -> None:
    """把 ``load_*`` 与 ``simulate`` 全部打桩：60 个交易日、账本只到 ``equity_days``。"""
    stack = contextlib.ExitStack()
    case.addCleanup(stack.close)
    stack.enter_context(
        mock.patch.object(
            sb, "load_pool", return_value=[f"{index:06d}" for index in range(20)]
        )
    )
    stack.enter_context(
        mock.patch.object(sb, "load_trading_dates", return_value=list(WINDOW60))
    )
    stack.enter_context(
        mock.patch.object(sb, "load_equity", return_value=_equity(equity_days))
    )
    stack.enter_context(
        mock.patch.object(
            sb,
            "load_prices",
            side_effect=lambda codes, start, end: {
                str(code): [10.0] * 60 for code in codes
            },
        )
    )
    stack.enter_context(
        mock.patch.object(
            sb, "simulate", side_effect=lambda *a, **k: {"ret": -2.0, "dd": 1.0}
        )
    )


class ShadowCoverageStrategyCoverageTest(unittest.TestCase):
    """``strategy_coverage``：门槛、去重、日期类型、脏行跳过。"""

    def test_full_coverage_is_sufficient(self):
        self.assertEqual(
            sb.strategy_coverage(_equity(WINDOW20), WINDOW20),
            {"covered": 20, "required": 20, "sufficient": True},
        )

    def test_twenty_one_of_sixty_is_insufficient(self):
        # 生产现状：账本只有最近 21 个交易日，60 日窗口就是 21/60。
        self.assertEqual(
            sb.strategy_coverage(_equity(WINDOW60[-21:]), WINDOW60),
            {"covered": 21, "required": 60, "sufficient": False},
        )

    def test_exactly_90_percent_is_sufficient(self):
        # round(20 * 0.9) == 18，第 18 天就是门槛本身，不多不少。
        self.assertEqual(
            sb.strategy_coverage(_equity(WINDOW20[-18:]), WINDOW20),
            {"covered": 18, "required": 20, "sufficient": True},
        )

    def test_89_percent_is_insufficient(self):
        # 100 个交易日要 90 天，89 天差一天。
        self.assertEqual(
            sb.strategy_coverage(_equity(WINDOW100[-89:]), WINDOW100),
            {"covered": 89, "required": 100, "sufficient": False},
        )

    def test_empty_rows_cover_nothing(self):
        self.assertEqual(
            sb.strategy_coverage([], WINDOW60),
            {"covered": 0, "required": 60, "sufficient": False},
        )

    def test_rows_outside_window_cover_nothing(self):
        outside = _window(10, end=date(2026, 6, 30))
        self.assertEqual(
            sb.strategy_coverage(_equity(outside), WINDOW60),
            {"covered": 0, "required": 60, "sufficient": False},
        )

    def test_duplicate_dates_count_once(self):
        rows = [
            {"record_date": WINDOW20[-1], "total_assets": 5600.0},
            {"record_date": WINDOW20[-1], "total_assets": 5610.0},
            {"record_date": WINDOW20[-1], "total_assets": 5620.0},
            {"record_date": WINDOW20[-2], "total_assets": 5600.0},
        ]
        result = sb.strategy_coverage(rows, WINDOW20)
        self.assertEqual(result["covered"], 2)
        self.assertEqual(result["required"], 20)
        self.assertFalse(result["sufficient"])

    def test_date_objects_are_accepted(self):
        # record_date 可能是 datetime.date，不是 "YYYY-MM-DD" 字符串。
        rows = [
            {"record_date": date(2026, 11, 16), "total_assets": 5600.0},
            {"record_date": date(2026, 11, 15), "total_assets": 5600.0},
        ]
        self.assertEqual(
            sb.strategy_coverage(rows, ["2026-11-15", "2026-11-16"]),
            {"covered": 2, "required": 2, "sufficient": True},
        )

    def test_datetime_objects_are_accepted(self):
        rows = [
            {"record_date": datetime(2026, 11, 16, 15, 30), "total_assets": 5600.0}
        ]
        self.assertEqual(
            sb.strategy_coverage(rows, ["2026-11-16"]),
            {"covered": 1, "required": 1, "sufficient": True},
        )

    def test_dirty_rows_are_skipped(self):
        rows = [
            None,
            "junk",
            42,
            {},
            {"total_assets": 5600.0},
            {"record_date": None},
            {"record_date": "not-a-date"},
            {"record_date": "2026-02-30"},  # 日历上不存在
            {"record_date": 20261116},  # 不是 date/字符串
            {"record_date": "2026-11-16", "total_assets": 5600.0},  # 唯一有效
        ]
        self.assertEqual(
            sb.strategy_coverage(rows, ["2026-11-16"]),
            {"covered": 1, "required": 1, "sufficient": True},
        )

    def test_unusable_rows_container_is_not_an_error(self):
        for rows in (None, 42, "junk"):
            with self.subTest(rows=rows):
                self.assertEqual(
                    sb.strategy_coverage(rows, ["2026-11-16"]),
                    {"covered": 0, "required": 1, "sufficient": False},
                )

    def test_empty_dates_required_is_zero(self):
        for dates in ([], None, 42):
            with self.subTest(dates=dates):
                self.assertEqual(
                    sb.strategy_coverage(_equity(WINDOW20), dates),
                    {"covered": 0, "required": 0, "sufficient": False},
                )


class ShadowCoverageStrategyReturnTest(unittest.TestCase):
    """覆盖不足时收益是 ``None``，不是 ``0.0``。"""

    def test_insufficient_coverage_returns_none(self):
        coverage = {"covered": 21, "required": 60, "sufficient": False}
        self.assertEqual(
            sb.strategy_return(_equity(WINDOW60[-21:]), coverage),
            (None, "insufficient-coverage"),
        )

    def test_insufficient_coverage_ignores_usable_first_and_last(self):
        # 首尾都有快照也不行：这 21 天描述不了 60 天窗口。
        rows = [
            {"record_date": WINDOW60[-21], "total_assets": 5600.0},
            {"record_date": WINDOW60[-1], "total_assets": 5700.0},
        ]
        coverage = {"covered": 21, "required": 60, "sufficient": False}
        self.assertEqual(
            sb.strategy_return(rows, coverage), (None, "insufficient-coverage")
        )

    def test_sufficient_coverage_keeps_the_number(self):
        rows = [
            {"record_date": WINDOW20[0], "total_assets": 100.0},
            {"record_date": WINDOW20[-1], "total_assets": 110.0},
        ]
        coverage = {"covered": 20, "required": 20, "sufficient": True}
        self.assertEqual(
            sb.strategy_return(rows, coverage), (10.0, "equity-history")
        )

    def test_legacy_call_without_coverage_is_unchanged(self):
        # 旧调用点不传 coverage：空账本仍按现金 0.0，而不是 None。
        self.assertEqual(sb.strategy_return([]), (0.0, "cash-only"))


class ShadowCoverageBuildReportTest(unittest.TestCase):
    """``build_report``：带 ``coverage`` 键，且覆盖不足时收益/超额为 None。"""

    @staticmethod
    def _basket() -> dict:
        return {"n": 5, "mean": -8.51, "min": -18.34, "max": -2.69, "per_basket": []}

    def test_coverage_key_is_added_when_supplied(self):
        report = sb.build_report(
            start=WINDOW20[0],
            end=WINDOW20[-1],
            strategy_ret=0.0,
            strategy_source="equity-history",
            basket=self._basket(),
            invest=0.65,
            seeds=(101,),
            coverage={"covered": 20, "required": 20, "sufficient": True},
        )
        self.assertEqual(
            report["coverage"],
            {"covered": 20, "required": 20, "sufficient": True},
        )
        self.assertEqual(len(report), 12)
        self.assertEqual(report["excess"], 8.51)

    def test_zero_required_coverage_is_reported_as_zeros(self):
        report = sb.build_report(
            start=WINDOW20[0],
            end=WINDOW20[-1],
            strategy_ret=None,
            strategy_source="insufficient-coverage",
            basket=self._basket(),
            invest=0.65,
            seeds=(101,),
            coverage={"covered": 0, "required": 0, "sufficient": False},
        )
        self.assertEqual(
            report["coverage"],
            {"covered": 0, "required": 0, "sufficient": False},
        )
        self.assertIsNone(report["strategy_ret"])
        self.assertIsNone(report["excess"])

    def test_insufficient_forces_none_even_if_caller_passes_zero(self):
        # 覆盖不足时 0.0 是「假数字」：报告里必须是 None。
        report = sb.build_report(
            start=WINDOW60[0],
            end=WINDOW60[-1],
            strategy_ret=0.0,
            strategy_source="equity-history",
            basket=self._basket(),
            invest=0.65,
            seeds=(101,),
            coverage={"covered": 21, "required": 60, "sufficient": False},
        )
        self.assertIsNone(report["strategy_ret"])
        self.assertIsNone(report["excess"])
        self.assertEqual(report["coverage"]["covered"], 21)
        self.assertEqual(report["coverage"]["required"], 60)

    def test_no_coverage_keeps_legacy_key_set(self):
        report = sb.build_report(
            start=WINDOW20[0],
            end=WINDOW20[-1],
            strategy_ret=0.0,
            strategy_source="equity-history",
            basket=self._basket(),
            invest=0.65,
            seeds=(101,),
        )
        self.assertNotIn("coverage", report)
        self.assertEqual(len(report), 11)
        self.assertEqual(report["excess"], 8.51)


class ShadowCoverageFormatLineTest(unittest.TestCase):
    """``format_line``：充足逐字节不变，不足印 n/a。"""

    def test_full_coverage_golden_is_byte_identical(self):
        report = _ok_report(
            days=58,
            basket_mean=-8.51,
            basket_min=-18.34,
            basket_max=-2.69,
            strategy_ret=0.0,
            excess=8.51,
            coverage={"covered": 58, "required": 58, "sufficient": True},
        )
        self.assertEqual(sb.format_line(report), GOLDEN_FULL)

    def test_sufficient_coverage_matches_report_without_coverage(self):
        with_coverage = _ok_report()
        without = dict(with_coverage)
        del without["coverage"]
        self.assertEqual(
            sb.format_line(with_coverage), sb.format_line(without)
        )
        self.assertNotIn("n/a", sb.format_line(with_coverage))

    def test_insufficient_renders_na_exactly(self):
        self.assertEqual(
            sb.format_line(_report()),
            "影子：近60交易日 被动篮子-2.4%（5只×5次抽签，区间-3.9%~-0.6%/65%仓位）"
            "｜现行 n/a（净值覆盖 21/60 天）｜超额 n/a",
        )

    def test_insufficient_keeps_basket_range_and_position(self):
        # 只有「现行」和「超额」降级；篮子收益、区间、仓位照常。
        line = sb.format_line(_report())
        self.assertIn("被动篮子-2.4%", line)
        self.assertIn("区间-3.9%~-0.6%", line)
        self.assertIn("/65%仓位", line)

    def test_zero_required_renders_na_with_zeros(self):
        line = sb.format_line(
            _report(coverage={"covered": 0, "required": 0, "sufficient": False})
        )
        self.assertIn("现行 n/a（净值覆盖 0/0 天）", line)
        self.assertIn("超额 n/a", line)

    def test_insufficient_renders_even_though_numbers_are_none(self):
        # 旧实现在 excess/strategy_ret 为 None 时返回空串；覆盖不足不该丢整行。
        self.assertNotEqual(sb.format_line(_report()), "")

    def test_insufficient_still_needs_a_basket_mean(self):
        self.assertEqual(sb.format_line(_report(basket_mean=None)), "")


class ShadowCoverageWindowSegmentTest(unittest.TestCase):
    """``format_window_segment``：同一套 n/a 规则，两位小数。"""

    def test_insufficient_segment_exact(self):
        self.assertEqual(
            sb.format_window_segment(_report()),
            "近60日 篮子-2.35%（区间-3.90%~-0.60%/65%仓位）"
            "｜现行 n/a（净值覆盖 21/60 天）｜超额 n/a",
        )

    def test_sufficient_segment_is_unchanged(self):
        self.assertEqual(
            sb.format_window_segment(_ok_report()),
            "近20日 篮子-3.12%（区间-5.00%~-1.00%/65%仓位）"
            "｜现行-0.00%｜超额+3.12pp",
        )

    def test_insufficient_degrades_missing_bounds_like_before(self):
        self.assertEqual(
            sb.format_window_segment(_report(basket_min=None, basket_max=None)),
            "近60日 篮子-2.35%（65%仓位）｜现行 n/a（净值覆盖 21/60 天）｜超额 n/a",
        )

    def test_insufficient_negative_days_is_still_empty(self):
        self.assertEqual(sb.format_window_segment(_report(days=-1)), "")


class ShadowCoverageMultiLineTest(unittest.TestCase):
    """``format_multi_line``：一行里同时出现真数字和 n/a。"""

    def test_mixed_windows_share_one_line(self):
        line = sb.format_multi_line([_ok_report(), _report()])
        self.assertEqual(
            line,
            "影子：近20日 篮子-3.12%（区间-5.00%~-1.00%/65%仓位）"
            "｜现行-0.00%｜超额+3.12pp；近60日 篮子-2.35%"
            "（区间-3.90%~-0.60%/65%仓位）｜现行 n/a（净值覆盖 21/60 天）｜超额 n/a",
        )
        self.assertEqual(line.count("；"), 1)
        self.assertIn("现行-0.00%", line)
        self.assertIn("现行 n/a（净值覆盖 21/60 天）", line)

    def test_all_insufficient_segments_keep_both(self):
        line = sb.format_multi_line([
            _report(),
            _report(
                days=58,
                coverage={"covered": 21, "required": 58, "sufficient": False},
            ),
        ])
        self.assertEqual(line.count("n/a"), 4)  # 两段各两个 n/a
        self.assertEqual(line.count("；"), 1)


class ShadowCoverageShadowLinesTest(unittest.TestCase):
    """``shadow_lines`` / ``shadow_line``：默认 20+60 窗口的混合输出。"""

    def test_default_windows_put_numbers_and_na_in_one_line(self):
        reports = {20: _ok_report(), 60: _report()}
        with mock.patch.object(
            sb, "_compute", side_effect=lambda **kwargs: reports[kwargs["days"]]
        ):
            line = sb.shadow_lines()
        self.assertIn("近20日 篮子-3.12%", line)
        self.assertIn("现行-0.00%", line)
        self.assertIn("近60日 篮子-2.35%", line)
        self.assertIn("现行 n/a（净值覆盖 21/60 天）", line)
        self.assertIn("超额 n/a", line)
        self.assertEqual(line.count("；"), 1)

    def test_end_to_end_60_day_window_is_na(self):
        # 真跑 _compute：60 个交易日窗口 + 只有 21 行账本 → 60 日段必须是 n/a。
        _patch_pipeline(self, equity_days=WINDOW60[-21:])
        line = sb.shadow_lines()
        self.assertTrue(line.startswith("影子："))
        self.assertIn("现行 n/a（净值覆盖 21/60 天）", line)
        self.assertIn("超额 n/a", line)
        # 20 日窗口覆盖充足，仍然输出真数字。
        self.assertIn("现行+0.00%", line)
        self.assertLess(line.index("近20日"), line.index("近60日"))

    def test_single_window_shadow_line_is_na(self):
        _patch_pipeline(self, equity_days=WINDOW60[-21:])
        line = sb.shadow_line(days=60)
        self.assertNotEqual(line, "")
        self.assertIn("现行 n/a（净值覆盖 21/60 天）", line)
        self.assertIn("超额 n/a", line)
        self.assertNotIn("现行规则", line)

    def test_single_window_sufficient_keeps_legacy_text(self):
        _patch_pipeline(self, equity_days=WINDOW60[-21:])
        line = sb.shadow_line(days=20)
        self.assertIn("现行规则+0.0%", line)
        self.assertNotIn("n/a", line)


if __name__ == "__main__":
    unittest.main()
