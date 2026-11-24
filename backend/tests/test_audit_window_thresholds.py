"""``audit_production`` 的影子阈值按窗口取 + 净值覆盖不足告警（第 19 轮新增）。

为什么要单独一个文件：核心行为是「同一个 -7pp 在 20 日窗口要喊、在 60 日窗口
闭嘴」—— 它只由 ``SHADOW_EXCESS_WARN_PP_BY_WINDOW`` 这张表决定。改错一个数字、
或者退回「两个窗口共用一个阈值」，都不会让旧用例变红，只会让体检悄悄安静下来：
20 日窗口的滚动超额 sd 是 3.89pp、60 日是 6.55pp（776 只池、930 个交易日、65%
仓位折算），共用一个 -5.0pp 等于 −1.29σ / −0.76σ，看起来是同一个数，实际说的
不是同一件事。

方向别记反：阈值是负数、条件是 ``excess <= 阈值``，所以**越负越容易响**。
-7pp 在 20 日（阈值 -6.0）是 −1.80σ → 要喊；在 60 日（阈值 -10.0）只有 −1.07σ
→ 不喊。真正只在 20 日响的区间是 (−10.0, -6.0]，例如 -8pp。

只喂纯数据：不连 Mongo/MySQL、不读行情。CLI 用例用 ``sys.modules`` 里的假模块
顶替 ``shadow_benchmark`` / ``backend.mysql_db``（与 ``test_audit_shadow`` 同一
手法，这里自带一份，不跨测试模块 import）。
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


class _FixedDate(date):
    """只覆盖 ``today()`` 的 date 子类：``fromisoformat``/算术仍走标准实现。"""

    @classmethod
    def today(cls):
        return TODAY
_ABSENT = object()


# ── 夹具 ───────────────────────────────────────────────────────────────────

def _report(days, excess, *, coverage=_ABSENT):
    """一份 ``shadow_benchmark._compute`` 形状的多窗口报告。"""
    item = {"days": days, "excess": excess}
    if isinstance(excess, (int, float)) and not isinstance(excess, bool):
        item["strategy_ret"] = 1.23
        item["basket_mean"] = 1.23 - float(excess)
    if coverage is not _ABSENT:
        item["coverage"] = coverage
    return item


def _coverage(covered=21, required=60, sufficient=False):
    return {"covered": covered, "required": required, "sufficient": sufficient}


def _equity_rows(count=12):
    """升序净值记录，最新一行是今天（够长、不过期）。"""
    return [{"record_date": (TODAY - timedelta(days=count - 1 - i)).isoformat(),
             "total_assets": 10000.0 + i,
             "available_cash": 5000.0,
             "market_value": 5000.0,
             "holdings_count": 1}
            for i in range(count)]


def _green_loaders():
    """``main()`` 的四个 load_* 全绿桩：一天有买点、持仓非空、日线新鲜。"""
    return {
        "load_screening_docs": mock.Mock(return_value=[{
            "date": TODAY.isoformat(),
            "candidates": [_cand()],
            "summary": {"regime": "进攻"},
        }]),
        "load_bars_state": mock.Mock(return_value=(TODAY.isoformat(), 2)),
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


def _cand(price=10.0, score=0.80):
    return {"code": "600000", "name": "测试600000", "price": price,
            "qbot_strategy_score": score, "instrument_type": "stock"}


@contextlib.contextmanager
def _fake_modules(reports_by_days, *, equity_rows=None):
    """用假模块顶替 shadow_benchmark / backend.mysql_db。

    走 ``sys.modules`` 注入而不是 ``mock.patch.object``：真模块根本不会被 import，
    测试也就不依赖行情库 / pymysql 是否装好。
    """
    shadow_module = types.ModuleType("backend.scripts.shadow_benchmark")
    shadow_module.DEFAULT_WINDOWS = (20, 60)
    shadow_module._compute = mock.Mock(
        side_effect=lambda days=60, **kwargs: dict(reports_by_days[int(days)]))
    db_module = types.ModuleType("backend.mysql_db")
    rows = _equity_rows() if equity_rows is None else equity_rows
    db_module.get_daily_equity = mock.Mock(return_value=list(rows))
    with mock.patch.dict(sys.modules, {
            "backend.scripts.shadow_benchmark": shadow_module,
            "backend.mysql_db": db_module}):
        yield shadow_module, db_module


def _run_main(argv, loaders):
    """跑 main，收走 stdout/stderr，返回 (rc, out, err)。

    同时把模块里的 ``date`` 钉到 ``TODAY``：``main`` 内部用 ``date.today()``
    算「日线过期几天」，而本文件的好奇度夹具是固定的 2026-11-17 —— 不钉住
    的话，真实日期一旦越过 ``stale_days``，这些用例就会**因为今天几号**而变红
    （2026-11-24 就是这样炸的：多出一条「日线过期 7 天」）。
    """
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.multiple(m, **loaders), \
            mock.patch.object(m, "date", _FixedDate):
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = m.main(argv)
    return rc, out.getvalue(), err.getvalue()


# ── 按窗口取阈值 ───────────────────────────────────────────────────────────

class AuditWindowThresholdPerWindowTest(unittest.TestCase):
    def test_twenty_day_boundary_minus_six_is_inclusive(self):
        self.assertEqual(
            m.shadow_warnings([_report(20, -6.0)]),
            ["影子：近20日 超额-6.00pp 低于阈值-6.0pp（被动篮子为基准）"])

    def test_twenty_day_just_above_minus_six_is_silent(self):
        self.assertEqual(m.shadow_warnings([_report(20, -5.99)]), [])

    def test_sixty_day_boundary_minus_ten_is_inclusive(self):
        self.assertEqual(
            m.shadow_warnings([_report(60, -10.0)]),
            ["影子：近60日 超额-10.00pp 低于阈值-10.0pp（被动篮子为基准）"])

    def test_sixty_day_just_above_minus_ten_is_silent(self):
        # 旧的共用阈值 -5.0pp 下这条会误报；现在 60 日要落后满 10pp 才响。
        self.assertEqual(m.shadow_warnings([_report(60, -9.99)]), [])

    def test_same_minus_seven_loud_on_twenty_but_quiet_on_sixty(self):
        """本轮的核心行为：-7pp 是 20 日的 1.80σ 事件，只是 60 日的 1.07σ 噪声。

        方向别记反（阈值是负数、条件是 ``<=``，越负越容易响）：
        -7.0 <= -6.0（20 日阈值）→ 要喊；-7.0 > -10.0（60 日阈值）→ 不喊。
        旧的共用 -5.0pp 下两个窗口都会喊，这正是要修掉的「同一个数两种含义」。
        """
        self.assertEqual(
            m.shadow_warnings([_report(20, -7.0)]),
            ["影子：近20日 超额-7.00pp 低于阈值-6.0pp（被动篮子为基准）"])
        self.assertEqual(m.shadow_warnings([_report(60, -7.0)]), [])

    def test_discriminating_band_is_minus_ten_to_minus_six(self):
        # (-10.0, -6.0] 这一段只在 20 日窗口响；-11.2pp 两个窗口都响。
        self.assertEqual(len(m.shadow_warnings([_report(20, -8.0)])), 1)
        self.assertEqual(m.shadow_warnings([_report(60, -8.0)]), [])
        self.assertEqual(len(m.shadow_warnings([_report(20, -11.2)])), 1)
        self.assertEqual(len(m.shadow_warnings([_report(60, -11.2)])), 1)

    def test_unknown_window_falls_back_to_the_scalar(self):
        # 表里没有 45：回落到 SHADOW_EXCESS_WARN_PP，而不是「不报」或「猜一个」。
        self.assertEqual(
            m.shadow_warnings([_report(45, -5.0)]),
            ["影子：近45日 超额-5.00pp 低于阈值-5.0pp（被动篮子为基准）"])
        self.assertEqual(m.shadow_warnings([_report(45, -4.99)]), [])

    def test_table_and_scalar_are_the_contract(self):
        self.assertEqual(m.SHADOW_EXCESS_WARN_PP_BY_WINDOW, {20: -6.0, 60: -10.0})
        self.assertEqual(m.SHADOW_EXCESS_WARN_PP, -5.0)

    def test_explicit_threshold_overrides_both_windows(self):
        warnings = m.shadow_warnings(
            [_report(20, -3.0), _report(60, -1.0)], threshold=-2.0)
        self.assertEqual(
            warnings,
            ["影子：近20日 超额-3.00pp 低于阈值-2.0pp（被动篮子为基准）"])

    def test_explicit_threshold_applies_to_unknown_window_too(self):
        self.assertEqual(
            m.shadow_warnings([_report(45, -3.0)], threshold=-2.0),
            ["影子：近45日 超额-3.00pp 低于阈值-2.0pp（被动篮子为基准）"])

    def test_explicit_threshold_boundary_is_inclusive(self):
        self.assertEqual(
            m.shadow_warnings([_report(60, -2.0)], threshold=-2.0),
            ["影子：近60日 超额-2.00pp 低于阈值-2.0pp（被动篮子为基准）"])

    def test_unreadable_threshold_falls_back_to_scalar_not_silence(self):
        # 阈值写成字符串 / NaN / bool 时退回 -5.0pp（而不是 60 日表里的 -10.0）：
        # 调用方写错不该变成「体检全绿」。-6.0pp 正好只在 -5.0 口径下命中。
        for bad in ("oops", float("nan"), True):
            with self.subTest(threshold=bad):
                self.assertEqual(
                    m.shadow_warnings([_report(60, -6.0)], threshold=bad),
                    ["影子：近60日 超额-6.00pp 低于阈值-5.0pp（被动篮子为基准）"])

    def test_windows_sorted_by_days(self):
        warnings = m.shadow_warnings([_report(60, -15.0), _report(20, -9.0)])
        self.assertEqual(warnings, [
            "影子：近20日 超额-9.00pp 低于阈值-6.0pp（被动篮子为基准）",
            "影子：近60日 超额-15.00pp 低于阈值-10.0pp（被动篮子为基准）",
        ])

    def test_none_excess_is_skipped(self):
        # 覆盖不足时 shadow_benchmark 会把 excess 置 None：不能凑一条 -0.00 假警。
        self.assertEqual(m.shadow_warnings([_report(20, None)]), [])

    def test_string_excess_is_skipped_not_parsed(self):
        # "-11.2" 不进 float()：坏数据不能被洗成一条正常读数。
        self.assertEqual(m.shadow_warnings([_report(60, "-11.2")]), [])

    def test_nan_and_inf_excess_are_skipped(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(excess=bad):
                self.assertEqual(m.shadow_warnings([_report(60, bad)]), [])

    def test_invalid_reports_are_skipped(self):
        reports = [
            None,                                   # 非 Mapping
            {},                                     # 两个键都没有
            {"days": 60},                           # 缺 excess
            {"excess": -9.0},                       # 缺 days
            {"days": 0, "excess": -9.0},            # 天数非法
            {"days": 60, "excess": True},           # bool 不是数
        ]
        self.assertEqual(m.shadow_warnings(reports), [])
        self.assertEqual(m.shadow_warnings(None), [])


# ── 净值覆盖不足 ───────────────────────────────────────────────────────────

class AuditWindowThresholdCoverageTest(unittest.TestCase):
    def test_insufficient_coverage_produces_exact_sentence(self):
        warnings = m.shadow_coverage_warnings(
            [_report(60, None, coverage=_coverage(21, 60))])
        self.assertEqual(
            warnings, ["影子：近60日 净值只覆盖 21/60 天，超额不可信"])

    def test_sufficient_coverage_is_silent(self):
        self.assertEqual(
            m.shadow_coverage_warnings(
                [_report(60, None, coverage=_coverage(60, 60, sufficient=True))]),
            [])

    def test_missing_coverage_key_is_silent_and_never_raises(self):
        # 该键由另一路并行 worker 写：旧报告 / 半成品报告不能让体检挂掉。
        self.assertEqual(m.shadow_coverage_warnings([_report(60, None)]), [])
        self.assertEqual(m.shadow_coverage_warnings(None), [])

    def test_dirty_coverage_is_silent(self):
        for dirty in ("21/60", [], {}, {"sufficient": None}, {"sufficient": 0},
                      {"covered": 21, "required": 60}):   # 缺 sufficient ≠ 不足
            with self.subTest(coverage=dirty):
                self.assertEqual(
                    m.shadow_coverage_warnings([_report(60, None, coverage=dirty)]),
                    [])

    def test_missing_numbers_count_as_zero(self):
        warnings = m.shadow_coverage_warnings(
            [_report(60, None, coverage={"sufficient": False})])
        self.assertEqual(
            warnings, ["影子：近60日 净值只覆盖 0/0 天，超额不可信"])

    def test_coverage_warnings_sorted_by_days(self):
        warnings = m.shadow_coverage_warnings([
            _report(60, None, coverage=_coverage(21, 60)),
            _report(20, None, coverage=_coverage(0, 20)),
        ])
        self.assertEqual(warnings, [
            "影子：近20日 净值只覆盖 0/20 天，超额不可信",
            "影子：近60日 净值只覆盖 21/60 天，超额不可信",
        ])

    def test_coverage_and_excess_are_independent(self):
        # 同一窗口既能报「不可信」也能报「差多少」：两条规则互不吞并。
        reports = [_report(60, -11.2, coverage=_coverage(21, 60))]
        self.assertEqual(len(m.shadow_coverage_warnings(reports)), 1)
        self.assertEqual(len(m.shadow_warnings(reports)), 1)


# ── 合并顺序 ───────────────────────────────────────────────────────────────

class AuditWindowThresholdOrderTest(unittest.TestCase):
    def test_coverage_warnings_come_before_excess_warnings(self):
        report = {"warnings": ["甲"]}
        shadow = [
            _report(60, -12.0, coverage=_coverage(21, 60)),
            _report(20, -6.5),
            _report(20, None, coverage=_coverage(0, 20)),
        ]
        got = m.collect_warnings(
            report=report, shadow_reports=shadow, equity_rows=None)
        self.assertEqual(got, [
            "甲",
            "影子：近20日 净值只覆盖 0/20 天，超额不可信",
            "影子：近60日 净值只覆盖 21/60 天，超额不可信",
            "影子：近20日 超额-6.50pp 低于阈值-6.0pp（被动篮子为基准）",
            "影子：近60日 超额-12.00pp 低于阈值-10.0pp（被动篮子为基准）",
        ])
        # 返回新列表，不改入参。
        self.assertEqual(report["warnings"], ["甲"])

    def test_equity_warnings_stay_last(self):
        got = m.collect_warnings(
            report={},
            shadow_reports=[_report(20, -6.5),
                            _report(20, None, coverage=_coverage(0, 20))],
            equity_rows=_equity_rows(3),
            today=TODAY)
        self.assertEqual(len(got), 3)
        self.assertEqual(got[0], "影子：近20日 净值只覆盖 0/20 天，超额不可信")
        self.assertTrue(got[1].startswith("影子：近20日 超额-6.50pp"))
        self.assertEqual(got[2], "净值序列只有 3 行（<10），无法计算区间收益")


# ── main() 接线与 rc ───────────────────────────────────────────────────────

class AuditWindowThresholdCliTest(unittest.TestCase):
    def test_rc_zero_when_all_windows_clear(self):
        reports = {20: _report(20, 1.0), 60: _report(60, -7.0)}
        with _fake_modules(reports):
            rc, out, err = _run_main(["--json"], _green_loaders())
        self.assertEqual(json.loads(out)["warnings"], [])
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")

    def test_sixty_day_minus_seven_no_longer_warns(self):
        # 旧实现（两窗口共用 -5.0）在这里会 rc=1；新实现 60 日阈值是 -10.0pp。
        reports = {20: _report(20, 0.5), 60: _report(60, -7.0)}
        with _fake_modules(reports):
            rc, out, _err = _run_main(["--json"], _green_loaders())
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["warnings"], [])

    def test_insufficient_coverage_makes_exactly_one_warning(self):
        reports = {
            20: _report(20, 0.5, coverage=_coverage(20, 20, sufficient=True)),
            60: _report(60, None, coverage=_coverage(21, 60)),
        }
        with _fake_modules(reports):
            rc, out, _err = _run_main(["--json"], _green_loaders())
        self.assertEqual(
            json.loads(out)["warnings"],
            ["影子：近60日 净值只覆盖 21/60 天，超额不可信"])
        self.assertEqual(rc, 1)

    def test_per_window_threshold_text_reaches_json(self):
        reports = {20: _report(20, -6.5), 60: _report(60, -11.2)}
        with _fake_modules(reports):
            rc, out, _err = _run_main(["--json"], _green_loaders())
        self.assertEqual(json.loads(out)["warnings"], [
            "影子：近20日 超额-6.50pp 低于阈值-6.0pp（被动篮子为基准）",
            "影子：近60日 超额-11.20pp 低于阈值-10.0pp（被动篮子为基准）",
        ])
        self.assertEqual(rc, 1)

    def test_loader_failure_still_returns_two(self):
        loaders = _green_loaders()
        loaders["load_bars_state"] = mock.Mock(side_effect=RuntimeError("boom"))
        with _fake_modules({20: _report(20, 0.5), 60: _report(60, 0.5)}):
            rc, _out, err = _run_main(["--json"], loaders)
        self.assertEqual(rc, 2)
        self.assertIn("审计失败", err)


if __name__ == "__main__":
    unittest.main()
