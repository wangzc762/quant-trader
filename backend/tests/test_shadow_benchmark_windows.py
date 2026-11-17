"""``shadow_benchmark`` 多窗口影子行（``DEFAULT_WINDOWS``）的单测。

被测的三层都是纯文本函数：``format_window_segment`` / ``format_multi_line`` 不做
任何计算，``shadow_lines`` 只把每个窗口丢给 ``_compute`` 再拼接。所以这里只在
``_compute`` 上打桩，不连库、不读行情、不碰池文件。
"""
import contextlib
import io
import unittest
from unittest import mock

from backend.scripts import shadow_benchmark as sb


def _segment_report(**overrides):
    """一份 20 日窗口的报告；键名与 ``build_report`` 一致，外加 ``days``。

    默认值刻意取负数（-3.12 / -5.00 / -1.00 / -0.00），这样正负号、两位小数和
    负零都会出现在断言里。
    """
    report = {
        "start": "2026-10-19",
        "end": "2026-11-16",
        "days": 20,
        "strategy_ret": -0.0,
        "strategy_source": "equity-history",
        "basket_mean": -3.12,
        "basket_min": -5.0,
        "basket_max": -1.0,
        "n_baskets": 5,
        "invest": 0.65,
        "seeds": [101, 102, 103, 104, 105],
        "excess": -3.12,
    }
    report.update(overrides)
    return report


def _report_for_window(days, mean):
    """按窗口造一份报告；``days`` 走报告字段，模拟 ``_compute`` 填的实际天数。"""
    return _segment_report(days=days, basket_mean=mean, excess=-mean)


def _stub_compute(case, *, fail=(), transform=None):
    """把 ``_compute`` 换成记录参数的桩，返回调用记录。

    参数:
        case: 当前 TestCase，用于登记清理。
        fail: 这些窗口值抛 ``RuntimeError``，模拟单个窗口取数失败。
        transform: 可选，改写桩的返回值（例如换成非 dict）。

    返回:
        每次调用的 kwargs 快照列表，按调用顺序。
    """
    calls = []

    def fake(**kwargs):
        calls.append(dict(kwargs))
        days = kwargs.get("days")
        if days in fail:
            raise RuntimeError(f"窗口 {days} 取数失败")
        report = _report_for_window(days, -(days / 100.0))
        return transform(report) if transform is not None else report

    patcher = mock.patch.object(sb, "_compute", side_effect=fake)
    patcher.start()
    case.addCleanup(patcher.stop)
    return calls


class ShadowWindowSegmentTest(unittest.TestCase):
    """``format_window_segment``：逐字符格式、实际天数、区间降级。"""

    def test_exact_segment_with_range_and_two_decimals(self):
        self.assertEqual(
            sb.format_window_segment(_segment_report()),
            "近20日 篮子-3.12%（区间-5.00%~-1.00%/65%仓位）"
            "｜现行-0.00%｜超额-3.12pp",
        )

    def test_uses_report_days_not_requested_window(self):
        # _compute 只取到 58 个交易日时，段首必须是 58，而不是请求的 60。
        line = sb.format_window_segment(_segment_report(days=58))
        self.assertTrue(line.startswith("近58日 篮子"))
        self.assertNotIn("近60日", line)

    def test_missing_both_bounds_degrades_to_position_only(self):
        line = sb.format_window_segment(
            _segment_report(basket_min=None, basket_max=None)
        )
        self.assertEqual(
            line,
            "近20日 篮子-3.12%（65%仓位）｜现行-0.00%｜超额-3.12pp",
        )
        self.assertNotIn("区间", line)
        self.assertNotIn("/", line)

    def test_one_missing_bound_also_degrades(self):
        report = _segment_report()
        del report["basket_max"]
        self.assertEqual(
            sb.format_window_segment(report),
            "近20日 篮子-3.12%（65%仓位）｜现行-0.00%｜超额-3.12pp",
        )

    def test_non_numeric_bounds_are_ignored(self):
        line = sb.format_window_segment(
            _segment_report(basket_min="N/A", basket_max=float("nan"))
        )
        self.assertNotIn("区间", line)
        self.assertIn("（65%仓位）", line)

    def test_single_basket_omits_range(self):
        # 与 format_line 的 basket_count >= 2 对齐：一个篮子没有离散度可报。
        line = sb.format_window_segment(_segment_report(n_baskets=1))
        self.assertNotIn("区间", line)
        self.assertIn("（65%仓位）", line)

    def test_missing_n_baskets_still_shows_range(self):
        # 段里不印抽签只数，所以 n_baskets 缺失不构成降级理由，按两界输出。
        report = _segment_report()
        del report["n_baskets"]
        self.assertIn("区间-5.00%~-1.00%", sb.format_window_segment(report))

    def test_missing_required_key_returns_empty(self):
        for key in ("days", "basket_mean", "strategy_ret", "invest", "excess"):
            with self.subTest(key=key):
                report = _segment_report()
                del report[key]
                self.assertEqual(sb.format_window_segment(report), "")

    def test_non_dict_report_returns_empty(self):
        for junk in (None, "junk", 42, ["近20日"]):
            with self.subTest(junk=junk):
                self.assertEqual(sb.format_window_segment(junk), "")

    def test_negative_days_returns_empty(self):
        self.assertEqual(
            sb.format_window_segment(_segment_report(days=-1)), ""
        )

    def test_positive_values_get_explicit_plus(self):
        line = sb.format_window_segment(
            _segment_report(
                basket_mean=2.5,
                basket_min=1.0,
                basket_max=4.0,
                strategy_ret=1.25,
                excess=-1.25,
                invest=0.6,
            )
        )
        self.assertEqual(
            line,
            "近20日 篮子+2.50%（区间+1.00%~+4.00%/60%仓位）"
            "｜现行+1.25%｜超额-1.25pp",
        )


class ShadowMultiLineTest(unittest.TestCase):
    """``format_multi_line``：拼接、顺序、空列表、坏元素跳过。"""

    def test_single_report_gets_shadow_prefix(self):
        line = sb.format_multi_line([_segment_report()])
        self.assertTrue(line.startswith("影子：近20日 篮子"))
        self.assertEqual(line.count("；"), 0)

    def test_two_reports_keep_order_with_fullwidth_separator(self):
        reports = [_report_for_window(20, -0.2), _report_for_window(60, -0.6)]
        line = sb.format_multi_line(reports)
        self.assertEqual(line.count("；"), 1)
        self.assertLess(line.index("近20日"), line.index("近60日"))
        self.assertEqual(
            line,
            "影子：近20日 篮子-0.20%（区间-5.00%~-1.00%/65%仓位）"
            "｜现行-0.00%｜超额+0.20pp；近60日 篮子-0.60%"
            "（区间-5.00%~-1.00%/65%仓位）｜现行-0.00%｜超额+0.60pp",
        )

    def test_empty_list_returns_empty(self):
        self.assertEqual(sb.format_multi_line([]), "")

    def test_none_returns_empty(self):
        self.assertEqual(sb.format_multi_line(None), "")

    def test_non_dict_elements_are_skipped(self):
        line = sb.format_multi_line([None, "junk", 42, _segment_report()])
        self.assertEqual(
            line,
            "影子：近20日 篮子-3.12%（区间-5.00%~-1.00%/65%仓位）"
            "｜现行-0.00%｜超额-3.12pp",
        )

    def test_report_missing_key_is_skipped(self):
        broken = _segment_report()
        del broken["basket_mean"]
        line = sb.format_multi_line([broken, _report_for_window(60, -0.6)])
        self.assertNotIn("近20日", line)
        self.assertTrue(line.startswith("影子：近60日 篮子"))

    def test_all_unusable_returns_empty(self):
        self.assertEqual(sb.format_multi_line([None, {}, "junk"]), "")

    def test_does_not_call_compute(self):
        with mock.patch.object(sb, "_compute") as compute:
            sb.format_multi_line([_segment_report()])
        compute.assert_not_called()


class ShadowLinesTest(unittest.TestCase):
    """``shadow_lines``：默认窗口与顺序、单窗失败、静默、KeyboardInterrupt。"""

    def test_default_windows_are_20_then_60(self):
        self.assertEqual(sb.DEFAULT_WINDOWS, (20, 60))
        calls = _stub_compute(self)
        line = sb.shadow_lines()
        self.assertEqual([call.get("days") for call in calls], [20, 60])
        self.assertIn("近20日", line)
        self.assertIn("近60日", line)
        self.assertLess(line.index("近20日"), line.index("近60日"))

    def test_explicit_windows_are_passed_through_in_order(self):
        calls = _stub_compute(self)
        sb.shadow_lines((5, 20, 60))
        self.assertEqual([call.get("days") for call in calls], [5, 20, 60])

    def test_one_window_failure_only_drops_that_segment(self):
        calls = _stub_compute(self, fail={60})
        line = sb.shadow_lines()
        self.assertEqual(len(calls), 2)
        self.assertIn("近20日", line)
        self.assertNotIn("近60日", line)
        self.assertEqual(line.count("；"), 0)

    def test_all_windows_failing_returns_empty(self):
        _stub_compute(self, fail={20, 60})
        self.assertEqual(sb.shadow_lines(), "")

    def test_empty_or_unusable_windows_return_empty(self):
        calls = _stub_compute(self)
        self.assertEqual(sb.shadow_lines(()), "")
        self.assertEqual(sb.shadow_lines(None), "")
        # 不可迭代的窗口列表（单个 int）不能把日报打挂，也不该去取数。
        self.assertEqual(sb.shadow_lines(20), "")
        self.assertEqual(calls, [])

    def test_non_dict_report_is_skipped(self):
        _stub_compute(self, transform=lambda report: "junk")
        self.assertEqual(sb.shadow_lines((20,)), "")

    def test_is_silent_on_stdout_and_stderr(self):
        _stub_compute(self)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            line = sb.shadow_lines()
        self.assertTrue(line)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "")

    def test_is_silent_when_windows_fail(self):
        _stub_compute(self, fail={20, 60})
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            line = sb.shadow_lines()
        self.assertEqual(line, "")
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "")

    def test_keyboard_interrupt_propagates(self):
        # 只接 Exception：Ctrl-C 必须能打断日报，而不是被旁路吞掉。
        with mock.patch.object(sb, "_compute", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                sb.shadow_lines((20,))

    def test_format_failure_returns_empty_instead_of_raising(self):
        _stub_compute(self)
        with mock.patch.object(
            sb, "format_multi_line", side_effect=RuntimeError("渲染失败")
        ):
            self.assertEqual(sb.shadow_lines(), "")


if __name__ == "__main__":
    unittest.main()
