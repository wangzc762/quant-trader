"""``audit_production`` 的影子超额 / 净值序列告警（第 17 轮新增）。

这些用例只喂纯数据：不连 Mongo/MySQL、不读行情，也不 import 真的
``shadow_benchmark`` / ``backend.mysql_db``（用 ``sys.modules`` 里的假模块顶替）。
告警文案是给人看的，先在离线环境里把每个字盯死，比连库跑三遍更有用。
"""

import contextlib
import io
import json
import sys
import types
import unittest
from datetime import date, timedelta
from unittest import mock

from backend.scripts import audit_production as m

TODAY = date(2026, 11, 17)


# ── 夹具 ───────────────────────────────────────────────────────────────────

def _shadow_report(days, excess, strategy_ret=1.23):
    """一份 ``shadow_benchmark._compute`` 形状的多窗口报告。"""
    return {
        "days": days,
        "strategy_ret": strategy_ret,
        "basket_mean": strategy_ret - excess,
        "excess": excess,
    }


def _equity_rows(count, *, newest=None, step=1):
    """升序净值记录：最新一行是 newest（默认今天），逐行向前隔 step 天。"""
    newest = newest or date.today()
    return [
        {
            "record_date": (newest - timedelta(days=step * (count - 1 - i))).isoformat(),
            "total_assets": 10000.0 + i,
            "available_cash": 5000.0,
            "market_value": 5000.0,
            "holdings_count": 1,
        }
        for i in range(count)
    ]


def _cand(price=10.0, score=0.80):
    return {
        "code": "600000",
        "name": "测试600000",
        "price": price,
        "qbot_strategy_score": score,
        "instrument_type": "stock",
    }


def _green_loaders(today=None):
    """main() 的四个 load_* 全绿桩（与既有 CLI 用例同一套口径）。"""
    today = today or date.today()
    return {
        "load_screening_docs": mock.Mock(return_value=[{
            "date": today.isoformat(),
            "candidates": [_cand()],
            "summary": {"regime": "进攻"},
        }]),
        "load_bars_state": mock.Mock(return_value=(today.isoformat(), 2)),
        "load_account_state": mock.Mock(return_value=(
            {"total_investment": 10000.0, "available_cash": 5000.0,
             "total_current_value": 5000.0},
            [{"code": "600000", "current_amount": 5000.0}])),
        "load_regime": mock.Mock(return_value={
            "regime": "进攻", "allow_buy": True, "close": 4000.0,
            "ma20": 3900.0, "ma60": 3800.0, "drawdown_pct": 2.5}),
        # 体检新增「日线陈旧」取数：不桩会连库，无 Mongo 时污染 stderr
        "summarize_staleness": mock.Mock(return_value=None),
    }


@contextlib.contextmanager
def _fake_modules(*, shadow=None, equity=None):
    """用假模块顶替 shadow_benchmark / backend.mysql_db。

    走 ``sys.modules`` 注入而不是 ``mock.patch.object``：真模块根本不会被
    import，测试也就不依赖行情库/pymysql 是否装好。
    """
    shadow_module = types.ModuleType("backend.scripts.shadow_benchmark")
    shadow_module.DEFAULT_WINDOWS = (20, 60)
    shadow_module._compute = shadow if shadow is not None else mock.Mock(
        return_value=_shadow_report(60, -1.0))
    db_module = types.ModuleType("backend.mysql_db")
    db_module.get_daily_equity = equity if equity is not None else mock.Mock(
        return_value=_equity_rows(12))
    with mock.patch.dict(sys.modules, {
            "backend.scripts.shadow_benchmark": shadow_module,
            "backend.mysql_db": db_module}):
        yield shadow_module, db_module


def _run_main(argv, loaders):
    """跑 main，收走 stdout/stderr，返回 (rc, out, err)。"""
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.multiple(m, **loaders):
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = m.main(argv)
    return rc, out.getvalue(), err.getvalue()


# ── 影子超额 ───────────────────────────────────────────────────────────────

class AuditShadowWarnTest(unittest.TestCase):
    def test_hit_produces_exact_sentence(self):
        # 阈值按窗口取：60 日是 -10.0pp（20 日是 -6.0pp），见
        # SHADOW_EXCESS_WARN_PP_BY_WINDOW 的 sd 依据。
        warnings = m.shadow_warnings([_shadow_report(60, -10.46)])
        self.assertEqual(
            warnings,
            ["影子：近60日 超额-10.46pp 低于阈值-10.0pp（被动篮子为基准）"])

    def test_above_threshold_is_silent(self):
        self.assertEqual(m.shadow_warnings([_shadow_report(60, -9.99)]), [])

    def test_boundary_equal_to_threshold_counts_as_hit(self):
        # 口径是 <=：正好碰到该窗口的阈值也要喊（20 日阈值 -6.0pp）。
        self.assertEqual(
            m.shadow_warnings([_shadow_report(20, -6.0)]),
            ["影子：近20日 超额-6.00pp 低于阈值-6.0pp（被动篮子为基准）"])

    def test_multiple_windows_sorted_by_days(self):
        warnings = m.shadow_warnings(
            [_shadow_report(60, -10.5), _shadow_report(20, -6.0)])
        self.assertEqual(warnings, [
            "影子：近20日 超额-6.00pp 低于阈值-6.0pp（被动篮子为基准）",
            "影子：近60日 超额-10.50pp 低于阈值-10.0pp（被动篮子为基准）",
        ])

    def test_skips_missing_or_invalid_reports(self):
        reports = [
            None,                                   # 非 Mapping
            {},                                     # 两个键都没有
            {"days": 60},                           # 缺 excess
            {"excess": -9.0},                       # 缺 days
            {"days": 60, "excess": "x"},            # 字符串不是数
            {"days": 60, "excess": True},           # bool 不是数
            {"days": 0, "excess": -9.0},            # 天数非法
        ]
        self.assertEqual(m.shadow_warnings(reports), [])
        self.assertEqual(m.shadow_warnings(None), [])

    def test_custom_threshold_changes_text_and_cutoff(self):
        warnings = m.shadow_warnings(
            [_shadow_report(20, -3.0), _shadow_report(60, -1.0)], threshold=-2.0)
        self.assertEqual(
            warnings,
            ["影子：近20日 超额-3.00pp 低于阈值-2.0pp（被动篮子为基准）"])


# ── 净值序列 ───────────────────────────────────────────────────────────────

class AuditEquityWarnTest(unittest.TestCase):
    def test_short_series_reports_row_count_only(self):
        warnings = m.equity_warnings(_equity_rows(3, newest=TODAY), TODAY)
        self.assertEqual(warnings, ["净值序列只有 3 行（<10），无法计算区间收益"])

    def test_stale_series_reports_latest_date(self):
        newest = TODAY - timedelta(days=9)
        rows = _equity_rows(12, newest=newest)
        self.assertEqual(
            m.equity_warnings(rows, TODAY),
            [f"净值序列最新一天是 {newest.isoformat()}，已 9 天未更新"])

    def test_seven_days_is_fresh_but_eight_is_stale(self):
        fresh = _equity_rows(12, newest=TODAY - timedelta(days=7))
        stale = _equity_rows(12, newest=TODAY - timedelta(days=8))
        self.assertEqual(m.equity_warnings(fresh, TODAY), [])
        self.assertEqual(
            m.equity_warnings(stale, TODAY),
            [f"净值序列最新一天是 {(TODAY - timedelta(days=8)).isoformat()}，"
             f"已 8 天未更新"])

    def test_short_and_stale_both_with_row_count_first(self):
        rows = _equity_rows(3, newest=TODAY - timedelta(days=30))
        warnings = m.equity_warnings(rows, TODAY)
        self.assertEqual(len(warnings), 2)
        self.assertEqual(warnings[0], "净值序列只有 3 行（<10），无法计算区间收益")
        self.assertEqual(
            warnings[1],
            f"净值序列最新一天是 {(TODAY - timedelta(days=30)).isoformat()}，"
            f"已 30 天未更新")

    def test_empty_rows_reports_only_zero_rows(self):
        self.assertEqual(
            m.equity_warnings([], TODAY),
            ["净值序列只有 0 行（<10），无法计算区间收益"])

    def test_unparseable_dates_are_skipped_not_crashing(self):
        rows = [{"record_date": "not-a-date"} for _ in range(12)]
        # 12 行（够长）+ 日期全读不出 → 没有可报的「最新一天」，但也不能崩。
        self.assertEqual(m.equity_warnings(rows, TODAY), [])
        self.assertEqual(
            m.equity_warnings(rows[:3], TODAY),
            ["净值序列只有 3 行（<10），无法计算区间收益"])

    def test_future_date_does_not_report_negative_days(self):
        rows = _equity_rows(12, newest=TODAY + timedelta(days=5))
        self.assertEqual(m.equity_warnings(rows, TODAY), [])

    def test_today_accepts_iso_string(self):
        rows = _equity_rows(12, newest=TODAY - timedelta(days=8))
        self.assertEqual(
            m.equity_warnings(rows, "2026-11-17"),
            m.equity_warnings(rows, TODAY))
        self.assertEqual(len(m.equity_warnings(rows, "2026-11-17")), 1)

    def test_thresholds_can_be_overridden(self):
        today = date(2026, 11, 17)
        rows = _equity_rows(4, newest=today - timedelta(days=3))
        self.assertEqual(m.equity_warnings(rows, today, min_rows=3), [])
        self.assertEqual(
            m.equity_warnings(rows, today, min_rows=3, max_stale_days=2),
            [f"净值序列最新一天是 {(today - timedelta(days=3)).isoformat()}，"
             f"已 3 天未更新"])


# ── 合并 ───────────────────────────────────────────────────────────────────

class AuditCollectWarningsTest(unittest.TestCase):
    def test_existing_warnings_keep_order_before_new_ones(self):
        report = {"warnings": ["甲", "乙"]}
        got = m.collect_warnings(
            report=report,
            shadow_reports=[_shadow_report(60, -10.46)],
            equity_rows=_equity_rows(3, newest=TODAY),
            today=TODAY,
        )
        self.assertEqual(got, [
            "甲", "乙",
            "影子：近60日 超额-10.46pp 低于阈值-10.0pp（被动篮子为基准）",
            "净值序列只有 3 行（<10），无法计算区间收益",
        ])
        # 返回新列表，不改入参。
        self.assertEqual(report["warnings"], ["甲", "乙"])

    def test_missing_warnings_key_starts_empty(self):
        got = m.collect_warnings(
            report={}, shadow_reports=(),
            equity_rows=_equity_rows(12, newest=TODAY), today=TODAY)
        self.assertEqual(got, [])
        self.assertIsInstance(got, list)

    def test_no_shadow_reports_means_no_shadow_warning(self):
        got = m.collect_warnings(
            report={"warnings": ["甲"]}, shadow_reports=(),
            equity_rows=_equity_rows(12, newest=TODAY), today=TODAY)
        self.assertEqual(got, ["甲"])

    def test_invalid_warnings_value_is_treated_as_empty(self):
        got = m.collect_warnings(
            report={"warnings": None}, shadow_reports=(),
            equity_rows=_equity_rows(12, newest=TODAY), today=TODAY)
        self.assertEqual(got, [])

    def test_none_equity_rows_skips_equity_rules(self):
        # main() 在「读取失败」时传 None：失败已单独报警，这里不该再补一条
        # 误导性的「只有 0 行」。
        got = m.collect_warnings(
            report={}, shadow_reports=[_shadow_report(60, -10.2)],
            equity_rows=None)
        self.assertEqual(
            got, ["影子：近60日 超额-10.20pp 低于阈值-10.0pp（被动篮子为基准）"])

    def test_all_returned_items_are_str(self):
        got = m.collect_warnings(
            report={"warnings": [123]}, shadow_reports=[_shadow_report(20, -6.0)],
            equity_rows=_equity_rows(12, newest=TODAY), today=TODAY)
        self.assertEqual(got[0], "123")
        self.assertTrue(all(isinstance(item, str) for item in got))


# ── main() 接线 ────────────────────────────────────────────────────────────

class AuditShadowCliTest(unittest.TestCase):
    def test_no_shadow_skips_compute_and_stays_green(self):
        with _fake_modules() as (shadow_module, _db_module):
            rc, out, err = _run_main(["--no-shadow"], _green_loaders())
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertNotIn("影子", out)
        shadow_module._compute.assert_not_called()

    def test_shadow_failure_becomes_exactly_one_warning(self):
        boom = mock.Mock(side_effect=RuntimeError("pool missing"))
        with _fake_modules(shadow=boom):
            rc, out, _err = _run_main(["--json"], _green_loaders())
        payload = json.loads(out)
        self.assertEqual(payload["warnings"], ["影子：计算失败（RuntimeError）"])
        self.assertEqual(rc, 1)

    def test_equity_read_failure_becomes_warning(self):
        boom = mock.Mock(side_effect=RuntimeError("db down"))
        with _fake_modules(equity=boom):
            rc, out, _err = _run_main(["--no-shadow", "--json"], _green_loaders())
        warnings = json.loads(out)["warnings"]
        self.assertEqual(warnings, ["净值：读取失败（RuntimeError）"])
        self.assertEqual(rc, 1)

    def test_rc_matches_warning_count(self):
        boom = mock.Mock(side_effect=RuntimeError("pool missing"))
        with _fake_modules(shadow=boom,
                           equity=mock.Mock(return_value=_equity_rows(3))):
            rc, out, _err = _run_main(["--json"], _green_loaders())
        warnings = json.loads(out)["warnings"]
        self.assertEqual(len(warnings), 2)
        self.assertIn("影子：计算失败（RuntimeError）", warnings)
        self.assertIn("净值序列只有 3 行（<10），无法计算区间收益", warnings)
        self.assertEqual(rc, 1 if warnings else 0)

    def test_equity_days_flag_is_passed_through(self):
        with _fake_modules() as (_shadow_module, db_module):
            _run_main(["--no-shadow"], _green_loaders())
        db_module.get_daily_equity.assert_called_once_with(days=60)
        with _fake_modules() as (_shadow_module, db_module):
            _run_main(["--no-shadow", "--equity-days", "20"], _green_loaders())
        db_module.get_daily_equity.assert_called_once_with(days=20)

    def test_equity_days_must_be_positive(self):
        with _fake_modules():
            rc, _out, err = _run_main(["--equity-days", "0"], _green_loaders())
        self.assertEqual(rc, 2)
        self.assertIn("--equity-days", err)


if __name__ == "__main__":
    unittest.main()

