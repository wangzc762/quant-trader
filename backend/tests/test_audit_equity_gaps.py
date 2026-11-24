"""``audit_production`` 的净值中间缺口检查（第 23 轮新增）。

背景：``account_equity_history`` 每天由 ``price_sync`` 写一行，日报里的「影子」
行要靠它算「现行规则收益」。原来只查「行数 < 10」和「最新一行超过 7 天」——
两条件都只看两端。一个「隔天跑一次」的坏状态可以永远新鲜、永远有缺口，
所以中间缺几天必须自己喊出来。

口径（与实现同源，改代码前先看这里）：

- 起点是 rows 里**最早**的日期：更早的交易日没有快照是历史遗留，不算缺口；
- 缺口 = 交易日历里 >= 起点、但 rows 里没有记录的日期；非交易日出现在 rows
  里直接忽略；
- 单日缺失容忍（补记失败），**连续段** >= ``EQUITY_GAP_MIN_DAYS``（2）才报
  一条；多段过线也只报最长那段，文案里的总天数仍是全部缺口之和；
- 连续按**交易日历里的位置**判断，不是自然日：周五 + 下周一都缺是一段 2 天，
  不是两段 1 天。

全部纯本地：不连 Mongo/MySQL/行情。``main()`` 的用例用 ``sys.modules`` 里的假
模块顶替 ``shadow_benchmark`` / ``backend.mysql_db``（与 ``test_audit_shadow``
同一手法，这里自带一份，不跨测试模块 import）。
"""

import contextlib
import io
import json
import sys
import types
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

from backend.scripts import audit_production as m

# 一段真实的交易日历：两个完整的交易周（2026-11-02 是周一），中间隔着周末。
CAL = [
    "2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06",
    "2026-11-09", "2026-11-10", "2026-11-11", "2026-11-12", "2026-11-13",
]
# 第一个交易周（11-02 ~ 11-06）：用来构造「只有中间缺两天」的最小场景。
WEEK = CAL[:5]

_ABSENT = object()


# ── 夹具 ───────────────────────────────────────────────────────────────────

def _rows(days):
    """``get_daily_equity`` 形状的记录；日期原样传给 ``record_date``。"""
    return [
        {
            "record_date": day,
            "total_assets": 10000.0 + index,
            "available_cash": 5000.0,
            "market_value": 5000.0,
            "holdings_count": 1,
        }
        for index, day in enumerate(days)
    ]


def _recent_days(count):
    """以今天结尾的 ``count`` 个自然日（升序）。"""
    today = date.today()
    return [today - timedelta(days=count - 1 - index) for index in range(count)]


# ── 固定时钟（CLI 用例）────────────────────────────────────────────────────

class _PinnedDate(date):
    """``today()`` 恒为 :data:`PINNED_TODAY` 的 ``date``。

    为什么 CLI 用例必须钉住时钟：``main()`` 自己算一次 ``date.today()``，
    夹具（``_pinned_days`` 的 12 天、``_green_loaders`` 的日线日期）也必须
    看同一天 —— 两处落在不同的日子上，「最新净值 = 今天」就不成立，缺口 /
    停更 / 日线新鲜度会整体变样。进程时钟被前移时正是这样。
    """

    @classmethod
    def today(cls):
        return PINNED_TODAY


#: 钉住的「今天」。必须是 ``_PinnedDate`` 实例而不是普通 ``date``：
#: ``m.date`` 被 patch 成 :class:`_PinnedDate` 之后，``_parse_date`` 的
#: ``isinstance(value, date)`` 认的就是它 —— 普通 ``date`` 会被判成
#: 「读不出来」（时钟被换成子类的环境下，行日期正是这样整批失效的）。
PINNED_TODAY = _PinnedDate(2026, 11, 17)


def _pinned_days(count):
    """以 :data:`PINNED_TODAY` 结尾的 ``count`` 个自然日（``_PinnedDate`` 实例）。"""
    days = []
    for offset in range(count - 1, -1, -1):
        day = PINNED_TODAY - timedelta(days=offset)
        days.append(_PinnedDate(day.year, day.month, day.day))
    return days


def _cand(price=10.0, score=0.80):
    return {
        "code": "600000",
        "name": "测试600000",
        "price": price,
        "qbot_strategy_score": score,
        "instrument_type": "stock",
    }


def _green_loaders():
    """``main()`` 的四个 load_* 全绿桩：一天有买点、持仓非空、日线新鲜。"""
    today = PINNED_TODAY                     # 与夹具 / m.date 同一个「今天」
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
def _fake_modules(*, equity=None, calendar=_ABSENT, calendar_exc=None):
    """用假模块顶替 shadow_benchmark / backend.mysql_db。

    走 ``sys.modules`` 注入而不是 ``mock.patch.object``：真模块根本不会被
    import，测试也就不依赖行情库/pymysql 是否装好。

    ``calendar`` 省略（默认）时不提供 ``load_trading_dates`` 属性 —— 模拟
    旧版 shadow_benchmark / 手写的假模块，缺口检查应当安静跳过。
    """
    shadow_module = types.ModuleType("backend.scripts.shadow_benchmark")
    shadow_module.DEFAULT_WINDOWS = (20, 60)
    shadow_module._compute = mock.Mock(
        return_value={"days": 60, "excess": -1.0, "strategy_ret": 1.23})
    if calendar_exc is not None:
        shadow_module.load_trading_dates = mock.Mock(side_effect=calendar_exc)
    elif calendar is not _ABSENT:
        shadow_module.load_trading_dates = mock.Mock(
            return_value=list(calendar))
    db_module = types.ModuleType("backend.mysql_db")
    db_module.get_daily_equity = equity if equity is not None else mock.Mock(
        return_value=_rows(_recent_days(12)))
    with mock.patch.dict(sys.modules, {
            "backend.scripts.shadow_benchmark": shadow_module,
            "backend.mysql_db": db_module}):
        yield shadow_module, db_module


def _run_main(argv, loaders=None):
    """跑 main，收走 stdout/stderr，返回 (rc, out, err)。

    ``m.date`` 在这里钉成 :class:`_PinnedDate`：``main()`` 里的
    ``date.today()`` 与 ``_parse_date`` 的 ``isinstance(value, date)`` 都看
    :data:`PINNED_TODAY`。夹具因此和被测代码同源 —— 进程时钟偏多少天，
    这个用例的读数都不变。
    """
    out, err = io.StringIO(), io.StringIO()
    patches = dict(loaders or _green_loaders())
    patches["date"] = _PinnedDate
    with mock.patch.multiple(m, **patches):
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = m.main(argv)
    return rc, out.getvalue(), err.getvalue()


# ── equity_gap_days：纯函数 ────────────────────────────────────────────────

class AuditEquityGapDaysTest(unittest.TestCase):
    def test_complete_series_has_no_gaps(self):
        self.assertEqual(m.equity_gap_days(_rows(CAL), CAL), [])

    def test_earliest_row_is_the_start(self):
        # 只给了后 5 个交易日：起点之前没有快照不算缺口。
        self.assertEqual(m.equity_gap_days(_rows(CAL[5:]), CAL), [])

    def test_single_missing_day_is_listed(self):
        rows = _rows([day for day in CAL if day != "2026-11-05"])
        self.assertEqual(m.equity_gap_days(rows, CAL), ["2026-11-05"])

    def test_multiple_missing_days_are_ascending_and_unique(self):
        rows = _rows([day for day in CAL
                      if day not in ("2026-11-10", "2026-11-04")])
        self.assertEqual(m.equity_gap_days(rows, CAL),
                         ["2026-11-04", "2026-11-10"])

    def test_non_trading_day_in_rows_is_ignored(self):
        # 2026-11-07 是周六：多记了一行既不算缺口，也不能掩盖别的缺口。
        rows = _rows(list(CAL) + ["2026-11-07"])
        self.assertEqual(m.equity_gap_days(rows, CAL), [])

    def test_none_empty_or_unusable_calendar_returns_empty(self):
        rows = _rows(CAL[:3])
        self.assertEqual(m.equity_gap_days(rows, None), [])
        self.assertEqual(m.equity_gap_days(rows, []), [])
        self.assertEqual(m.equity_gap_days(rows, ["not-a-date"]), [])
        # 不可迭代的日历（数字）当作没给，不抛。
        self.assertEqual(m.equity_gap_days(rows, 5), [])

    def test_empty_rows_return_empty(self):
        self.assertEqual(m.equity_gap_days([], CAL), [])
        self.assertEqual(m.equity_gap_days(None, CAL), [])
        # rows 在但一行都读不出日期：没有起点，也就没有「中间」。
        self.assertEqual(m.equity_gap_days([{"record_date": "坏日期"}], CAL), [])
        self.assertEqual(m.equity_gap_days([None, 42], CAL), [])

    def test_mixed_record_date_types_are_parsed(self):
        # date / datetime / 带时分秒的字符串 / 纯字符串混排：统一按 str(...)[:10]。
        rows = [
            {"record_date": date(2026, 11, 2)},
            {"record_date": datetime(2026, 11, 3, 15, 30)},
            {"record_date": "2026-11-04 00:00:00"},
            {"record_date": "2026-11-05"},
            {"record_date": " 2026-11-06 "},          # 两侧空白也要能读
            {"record_date": datetime(2026, 11, 9, 23, 59, 59)},
            {"record_date": "2026-11-10 09:30:00"},
            {"record_date": "2026-11-11"},
            {"record_date": date(2026, 11, 12)},
            {"record_date": "2026-11-13T00:00:00"},   # ISO T 分隔也要能读
        ]
        self.assertEqual(m.equity_gap_days(rows, CAL), [])

    def test_unordered_and_duplicated_calendar(self):
        calendar = list(reversed(CAL)) + ["2026-11-09", "2026-11-02", "2026-11-12"]
        rows = _rows([day for day in CAL
                      if day not in ("2026-11-09", "2026-11-10")])
        self.assertEqual(m.equity_gap_days(rows, calendar),
                         ["2026-11-09", "2026-11-10"])


# ── equity_gap_warnings：连续段与文案 ──────────────────────────────────────

class AuditEquityGapWarnTest(unittest.TestCase):
    def test_two_consecutive_days_warn_with_dates_and_count(self):
        rows = _rows([day for day in CAL
                      if day not in ("2026-11-09", "2026-11-10")])
        self.assertEqual(
            m.equity_gap_warnings(rows, CAL),
            ["净值序列有 2 天缺口（连续 2026-11-09 ~ 2026-11-10）"])

    def test_single_missing_day_is_tolerated(self):
        rows = _rows([day for day in CAL if day != "2026-11-05"])
        self.assertEqual(m.equity_gap_warnings(rows, CAL), [])

    def test_three_days_split_into_two_segments_report_longest(self):
        # 1 天（11-04）+ 2 天（11-10、11-11）：总缺口 3 天，只报最长那段。
        rows = _rows([day for day in CAL
                      if day not in ("2026-11-04", "2026-11-10", "2026-11-11")])
        self.assertEqual(
            m.equity_gap_warnings(rows, CAL),
            ["净值序列有 3 天缺口（2026-11-10 ~ 2026-11-11，最长连续 2 天）"])

    def test_two_segments_both_over_threshold_report_longest_and_total(self):
        # 2 天（11-03、11-04）+ 3 天（11-09~11-11）：总缺口 5，最长 3。
        missing = ("2026-11-03", "2026-11-04",
                   "2026-11-09", "2026-11-10", "2026-11-11")
        rows = _rows([day for day in CAL if day not in missing])
        self.assertEqual(
            m.equity_gap_warnings(rows, CAL),
            ["净值序列有 5 天缺口（2026-11-09 ~ 2026-11-11，最长连续 3 天）"])

    def test_weekend_does_not_split_a_two_day_gap(self):
        # 周五（11-06）与下周一（11-09）都缺：按交易日历是连续 2 天。
        rows = _rows([day for day in CAL
                      if day not in ("2026-11-06", "2026-11-09")])
        self.assertEqual(
            m.equity_gap_warnings(rows, CAL),
            ["净值序列有 2 天缺口（连续 2026-11-06 ~ 2026-11-09）"])

    def test_min_gap_days_three_ignores_two_day_gap(self):
        rows = _rows([day for day in CAL
                      if day not in ("2026-11-09", "2026-11-10")])
        self.assertEqual(m.equity_gap_warnings(rows, CAL, min_gap_days=3), [])
        # 3 天就过线了：门槛是「最长连续段 >= N」。
        rows = _rows([day for day in CAL
                      if day not in ("2026-11-09", "2026-11-10", "2026-11-11")])
        self.assertEqual(
            m.equity_gap_warnings(rows, CAL, min_gap_days=3),
            ["净值序列有 3 天缺口（连续 2026-11-09 ~ 2026-11-11）"])

    def test_min_gap_days_one_reports_a_single_day(self):
        rows = _rows([day for day in CAL if day != "2026-11-05"])
        self.assertEqual(
            m.equity_gap_warnings(rows, CAL, min_gap_days=1),
            ["净值序列有 1 天缺口（连续 2026-11-05 ~ 2026-11-05）"])

    def test_unreadable_min_gap_days_falls_back_to_default(self):
        rows = _rows([day for day in CAL if day != "2026-11-05"])
        for value in ("x", None, True):
            with self.subTest(value=value):
                self.assertEqual(
                    m.equity_gap_warnings(rows, CAL, min_gap_days=value), [])
        rows = _rows([day for day in CAL
                      if day not in ("2026-11-09", "2026-11-10")])
        self.assertEqual(
            m.equity_gap_warnings(rows, CAL, min_gap_days=None),
            ["净值序列有 2 天缺口（连续 2026-11-09 ~ 2026-11-10）"])

    def test_none_or_empty_calendar_returns_empty(self):
        rows = _rows([day for day in CAL if day != "2026-11-05"])
        self.assertEqual(m.equity_gap_warnings(rows, None), [])
        self.assertEqual(m.equity_gap_warnings(rows, []), [])

    def test_never_raises_on_broken_inputs(self):
        class BrokenCalendar:
            def __iter__(self):
                raise RuntimeError("calendar is on fire")

        self.assertEqual(m.equity_gap_warnings(_rows(CAL), BrokenCalendar()), [])
        self.assertEqual(m.equity_gap_warnings(_rows(CAL), 5), [])
        self.assertEqual(m.equity_gap_warnings("not rows", CAL), [])
        self.assertEqual(m.equity_gap_warnings(None, CAL), [])


# ── collect_warnings：顺序与向后兼容 ───────────────────────────────────────

def _shadow_with_coverage():
    return [{"days": 20, "excess": -6.5, "strategy_ret": 1.23,
             "coverage": {"covered": 0, "required": 20, "sufficient": False}}]


class AuditEquityGapCollectTest(unittest.TestCase):
    TODAY = date(2026, 11, 4)          # 让「停更」不响，只看缺口/行数两条

    def _equity_rows(self):
        # 3 行：11-02、11-03、11-06 → 中间缺 11-04、11-05（连续 2 天）。
        return _rows([CAL[0], CAL[1], CAL[4]])

    def test_gap_warning_sits_between_excess_and_equity(self):
        report = {"warnings": ["甲", "乙"]}
        got = m.collect_warnings(
            report=report,
            shadow_reports=_shadow_with_coverage(),
            equity_rows=self._equity_rows(),
            trading_dates=WEEK,          # 只到 11-06，缺口才只有中间两天
            today=self.TODAY,
        )
        self.assertEqual(got, [
            "甲", "乙",
            "影子：近20日 净值只覆盖 0/20 天，超额不可信",
            "影子：近20日 超额-6.50pp 低于阈值-6.0pp（被动篮子为基准）",
            "净值序列有 2 天缺口（连续 2026-11-04 ~ 2026-11-05）",
            # 覆盖率紧跟缺口：5 个期望交易日只记了 3 行（60% < 80%）
            "净值只记录了 3/5 个交易日（覆盖率 60%）",
            "净值序列只有 3 行（<10），无法计算区间收益",
        ])
        # 返回新列表，不改入参。
        self.assertEqual(report["warnings"], ["甲", "乙"])

    def test_without_trading_dates_output_is_unchanged(self):
        # 不传 trading_dates = 改动前的行为：既有 + 覆盖 + 超额 + 净值序列。
        shadow = _shadow_with_coverage()
        rows = self._equity_rows()
        expected = (["甲", "乙"]
                    + m.shadow_coverage_warnings(shadow)
                    + m.shadow_warnings(shadow)
                    + m.equity_warnings(rows, self.TODAY))
        got = m.collect_warnings(
            report={"warnings": ["甲", "乙"]},
            shadow_reports=shadow,
            equity_rows=rows,
            today=self.TODAY,
        )
        self.assertEqual(got, expected)
        self.assertFalse(any("缺口" in item for item in got))

    def test_none_equity_rows_skips_gap_even_with_calendar(self):
        # main() 在净值读取失败时传 None：缺口检查没有数据，不能凭空报警。
        got = m.collect_warnings(
            report={},
            shadow_reports=_shadow_with_coverage(),
            equity_rows=None,
            trading_dates=CAL,
            today=self.TODAY,
        )
        self.assertEqual(got, [
            "影子：近20日 净值只覆盖 0/20 天，超额不可信",
            "影子：近20日 超额-6.50pp 低于阈值-6.0pp（被动篮子为基准）",
        ])

    def test_broken_calendar_does_not_break_other_rules(self):
        class BrokenCalendar:
            def __iter__(self):
                raise RuntimeError("calendar is on fire")

        got = m.collect_warnings(
            report={"warnings": ["甲"]},
            shadow_reports=_shadow_with_coverage(),
            equity_rows=self._equity_rows(),
            trading_dates=BrokenCalendar(),
            today=self.TODAY,
        )
        self.assertEqual(got, [
            "甲",
            "影子：近20日 净值只覆盖 0/20 天，超额不可信",
            "影子：近20日 超额-6.50pp 低于阈值-6.0pp（被动篮子为基准）",
            "净值序列只有 3 行（<10），无法计算区间收益",
        ])

    def test_empty_calendar_is_a_noop(self):
        got = m.collect_warnings(
            report={"warnings": ["甲"]},
            shadow_reports=(),
            equity_rows=self._equity_rows(),
            trading_dates=[],
            today=self.TODAY,
        )
        self.assertEqual(got, ["甲", "净值序列只有 3 行（<10），无法计算区间收益"])


# ── load_equity_trading_dates：日历取数（失败静默）─────────────────────────

class AuditEquityGapCalendarTest(unittest.TestCase):
    def test_empty_rows_skip_the_calendar_read(self):
        with _fake_modules(calendar=CAL) as (shadow_module, _db_module):
            got = m.load_equity_trading_dates([], today=date(2026, 11, 17))
        self.assertIsNone(got)
        shadow_module.load_trading_dates.assert_not_called()

    def test_span_is_earliest_row_to_today(self):
        rows = _rows([CAL[2], CAL[0], CAL[1]])          # 乱序：取最早 11-02
        with _fake_modules(calendar=CAL) as (shadow_module, _db_module):
            got = m.load_equity_trading_dates(rows, today=date(2026, 11, 17))
        self.assertEqual(got, CAL)
        shadow_module.load_trading_dates.assert_called_once_with(
            "2026-11-02", "2026-11-17")

    def test_calendar_failure_is_silent(self):
        boom = mock.Mock(side_effect=RuntimeError("bar_store down"))
        with _fake_modules(calendar_exc=boom):
            got = m.load_equity_trading_dates(_rows(CAL), today=date(2026, 11, 17))
        self.assertIsNone(got)

    def test_missing_loader_or_odd_return_value_is_silent(self):
        # 假模块 / 旧版 shadow_benchmark 没有 load_trading_dates。
        with _fake_modules() as (shadow_module, _db_module):
            self.assertIsNone(
                m.load_equity_trading_dates(_rows(CAL), today=date(2026, 11, 17)))
        shadow_module.load_trading_dates = mock.Mock(return_value=mock.Mock())
        # 返回一个不可迭代的 Mock（既有假模块就是这个形状）：必须吞掉。
        with mock.patch.dict(sys.modules, {
                "backend.scripts.shadow_benchmark": shadow_module}):
            self.assertIsNone(
                m.load_equity_trading_dates(_rows(CAL), today=date(2026, 11, 17)))

    def test_future_rows_make_an_inverted_span_and_return_none(self):
        future = [(date.today() + timedelta(days=30)).isoformat()]
        with _fake_modules(calendar=CAL) as (shadow_module, _db_module):
            self.assertIsNone(m.load_equity_trading_dates(_rows(future)))
        shadow_module.load_trading_dates.assert_not_called()


# ── main() 接线 ────────────────────────────────────────────────────────────

class AuditEquityGapCliTest(unittest.TestCase):
    def _rows_with_gap(self, base):
        """今天结尾的 12 天里挖掉 base[6]、base[7] 两天（连续）。"""
        return _rows([day for day in base[0:6] + base[8:]])

    def test_main_reports_gap_from_loaded_calendar(self):
        base = _pinned_days(12)                  # 钉住今天的 12 个自然日为日历
        rows = self._rows_with_gap(base)         # 10 行，中间缺连续 2 天
        calendar = [day.isoformat() for day in base]
        with _fake_modules(equity=mock.Mock(return_value=rows),
                           calendar=calendar) as (shadow_module, _db_module):
            rc, out, err = _run_main(["--no-shadow", "--json"])
        self.assertEqual(err, "")
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out)["warnings"], [
            f"净值序列有 2 天缺口（连续 {base[6].isoformat()} ~ "
            f"{base[7].isoformat()}）"])
        shadow_module.load_trading_dates.assert_called_once_with(
            base[0].isoformat(), PINNED_TODAY.isoformat())

    def test_main_calendar_failure_stays_green(self):
        base = _pinned_days(12)
        rows = self._rows_with_gap(base)
        boom = mock.Mock(side_effect=RuntimeError("bar_store down"))
        with _fake_modules(equity=mock.Mock(return_value=rows),
                           calendar_exc=boom):
            rc, out, err = _run_main(["--no-shadow", "--json"])
        self.assertEqual(err, "")
        self.assertEqual(rc, 0)                  # 取不到日历经 = 跳过，不是 rc 2
        self.assertEqual(json.loads(out)["warnings"], [])

    def test_main_without_calendar_loader_stays_green(self):
        # 旧版 shadow_benchmark（没有 load_trading_dates）也不能让体检变红。
        base = _pinned_days(12)
        rows = self._rows_with_gap(base)
        with _fake_modules(equity=mock.Mock(return_value=rows)):
            rc, out, _err = _run_main(["--no-shadow", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["warnings"], [])


if __name__ == "__main__":
    unittest.main()
