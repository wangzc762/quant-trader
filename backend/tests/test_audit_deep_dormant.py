"""生产体检的「深析连续空转」视图：口径、键位、渲染。

背景：生产上「没有可执行候选」时，调度器会把候选**全部降级**成快速分析来省钱。
于是深析这条路径可以连续 24 天一次都没走到，而配置是开的、代码是上的、报表是
空的 —— 看报表的人会以为它在跑。前面那行「深析：今日 N 只」在空转时整行不出现，
和「台账没读到」长得一模一样。这里钉住的是「已经空了多久」：

1. 口径：日子取 ``created_at`` 的**前 10 个字符**（``signals`` 没有 ``day`` 列，
   与漏斗 / 失败率 / 今日深析同一口径）；``day`` 往前只看**台账里出现过**的日
   子，某天有信号却零 deep 行 → 空转 +1；见到第一个有 deep 行的日子就停（再往
   前不算「连续」）；台账里没出现的日子（周末 / 节假日 / 没跑批）既不打断也不
   计数；
2. 键位：``deep_dormant`` 只在 ``days >= DEEP_DORMANT_MIN_DAYS`` 时追加，位置在
   ``deep_slot`` 之后（最末尾）—— 没到门槛就一个键都不加，既有夹具逐字节不变；
3. 渲染：``深析空转：已连续 N 天 0 次（理由）``，理由按当天漏斗归因（候选全被拦下
   才算「跳过闸门」），整行 <=100。

全部在进程内跑：假信号行是手写 dict，不连库、不读写真实文件；需要「缺省今天」
的用例把北京时间的今天打桩掉，其余用例的 ``today`` 一律由夹具给定。
"""

from __future__ import annotations

import unicodedata
import unittest
from datetime import date, datetime
from unittest import mock

from backend.scripts import audit_production as m

#: 固定的「今天」：报表的 ``today`` 与连续空转的右端都用它（周四）。
DAY = "2026-11-19"
#: 与 ``test_audit_contract.CONTRACT_KEYS`` 逐字一致。
CONTRACT_KEYS = ["bars", "screening", "account", "regime", "budget", "warnings",
                 "no_trade_reason", "resume"]

_MISSING = object()


# ── 夹具 ───────────────────────────────────────────────────────────────────

def _row(*, day=DAY, code="688772", kind="fast", created_at=_MISSING, **extra):
    """一条信号行。``kind="deep"`` 才是深析；``created_at`` 显式给 ``None``
    时不会被覆盖（脏值用例靠它）。"""
    row = {
        "stock_code": code,
        "analysis_kind": kind,
        "created_at": f"{day} 08:52:14" if created_at is _MISSING else created_at,
    }
    row.update(extra)
    return row


def _deep(day, *, code="688772", **extra):
    return _row(day=day, code=code, kind="deep", **extra)


def _fast(day, *, code="600000", **extra):
    return _row(day=day, code=code, kind="fast", **extra)


#: 连续 5 天空转、第 6 天有 deep：11-14..11-18 全是 fast，11-13 是 deep。
#: 从 11-19 往前数：18 / 17 / 16 / 15 / 14 空转（5 天），13 有 deep → 停。
DORMANT_DAYS = ("2026-11-14", "2026-11-15", "2026-11-16",
                "2026-11-17", "2026-11-18")
DEEP_DAY = "2026-11-13"


def _dormant_rows():
    """5 天空转 + 1 天 deep 的台账（顺序打乱，口径不该依赖行序）。"""
    rows = [_fast(day) for day in DORMANT_DAYS]
    rows.insert(2, _deep(DEEP_DAY))
    return rows


def _build(**overrides):
    """一份全绿的 ``build_report`` 入参（抄自 ``test_audit_deep_slot``）。"""
    kwargs = {
        "screening_docs": [],
        "bars_newest": "2026-11-14",
        "bars_codes": ["a", "b"],
        "account": {"total_investment": 5893.06, "available_cash": 5582.36,
                    "total_current_value": 0.0},
        "holdings": [],
        "regime": {"regime": "防御"},
        "today": DAY,
        "budget": 1116.47,
    }
    kwargs.update(overrides)
    return m.build_report(**kwargs)


def _display_width(text: str) -> int:
    """终端显示宽度（与 ``test_audit_funnel`` 同一口径）。"""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def _dormant_block(days=5, last=DEEP_DAY, checked=6):
    return {"days": days, "last_deep_day": last, "checked_days": checked}


# ── 口径 ───────────────────────────────────────────────────────────────────

class AuditDeepDormantSummarize(unittest.TestCase):
    """``summarize_deep_dormant``：从今天往前数连续空转天数。"""

    def test_rows_missing_or_not_a_sequence_mean_zero(self):
        for rows in (None, [], (), "", 0, 42, True, object(), {"a": 1}, "junk"):
            with self.subTest(rows=rows):
                got = m.summarize_deep_dormant(rows, day=DAY)
                self.assertEqual(got["days"], 0)
                self.assertIsNone(got["last_deep_day"])
                self.assertEqual(got["checked_days"], 0)

    def test_five_dormant_days_then_a_deep_day(self):
        got = m.summarize_deep_dormant(_dormant_rows(), day=DAY)
        self.assertEqual(got["days"], 5)
        self.assertEqual(got["last_deep_day"], DEEP_DAY)
        # 含最后那个有 deep 的日子：6 个「出现过的日子」都看过了。
        self.assertEqual(got["checked_days"], 6)

    def test_missing_ledger_days_neither_break_nor_count(self):
        # 台账里没有 11-14 / 11-15（周末没跑批）：不许打断连续性，也不许计成空转。
        rows = [_deep(DEEP_DAY),
                _fast("2026-11-16"), _fast("2026-11-17"),
                _fast("2026-11-19"), _fast("2026-11-20")]
        got = m.summarize_deep_dormant(rows, day="2026-11-20")
        # 20 / 19 / 17 / 16 全算空转（4 天）：缺口没有把连续性打断；
        # 也没把 11-18 那条不存在的日子算成空转。
        self.assertEqual(got["days"], 4)
        self.assertEqual(got["checked_days"], 5)
        self.assertEqual(got["last_deep_day"], DEEP_DAY)

    def test_today_has_deep_means_zero(self):
        rows = _dormant_rows() + [_deep(DAY)]
        got = m.summarize_deep_dormant(rows, day=DAY)
        self.assertEqual(got["days"], 0)
        self.assertEqual(got["last_deep_day"], DAY)
        self.assertEqual(got["checked_days"], 1)

    def test_deep_and_fast_mixed_on_one_day_is_not_dormant(self):
        rows = [_deep("2026-11-17"), _fast("2026-11-17"), _fast("2026-11-18")]
        got = m.summarize_deep_dormant(rows, day="2026-11-18")
        self.assertEqual(got["days"], 1)          # 只有 11-18 空转
        self.assertEqual(got["last_deep_day"], "2026-11-17")
        self.assertEqual(got["checked_days"], 2)

    def test_dirty_created_at_is_skipped(self):
        rows = [
            _row(created_at=None),
            _row(created_at=""),
            _row(created_at="not-a-date"),
            _row(created_at=object()),
            _row(created_at=12345),
            _fast("2026-11-18"),
        ]
        got = m.summarize_deep_dormant(rows, day=DAY)
        self.assertEqual(got["days"], 1)
        self.assertEqual(got["checked_days"], 1)
        self.assertIsNone(got["last_deep_day"])

    def test_junk_rows_never_raise(self):
        rows = [None, 1, "x", object(), {1: 2}, {"created_at": object()}]
        got = m.summarize_deep_dormant(rows, day=DAY)   # 不抛即通过
        self.assertEqual(got["days"], 0)

    def test_future_days_are_not_looked_at(self):
        rows = [_fast("2026-11-18"), _fast("2026-11-20"), _deep("2026-11-21")]
        got = m.summarize_deep_dormant(rows, day=DAY)
        self.assertEqual(got["days"], 1)          # 只看了 11-18
        self.assertEqual(got["checked_days"], 1)
        self.assertIsNone(got["last_deep_day"])

    def test_no_deep_at_all_means_none(self):
        rows = [_fast(day) for day in ("2026-11-17", "2026-11-18")]
        got = m.summarize_deep_dormant(rows, day=DAY)
        self.assertEqual(got["days"], 2)
        self.assertEqual(got["checked_days"], 2)
        self.assertIsNone(got["last_deep_day"])

    def test_null_kind_days_are_not_judgeable(self):
        """`analysis_kind` 上线前的日子不能算「空转」。

        字段是 2026-11-19 才上线的：更早的行全是 NULL。若把它们也算成
        「有信号、零深析」，就会得出「已连续 61 天 0 次」这种把四个月历史
        全算进去的读数 —— 那不是「深析没跑」，是「这个字段还不存在」。
        """
        rows = [{"stock_code": "600000", "action": "持有",
                 "reasoning": "分析正常", "created_at": f"{day} 09:31:00"}
                for day in ("2026-11-10", "2026-11-11", "2026-11-12")]
        rows.append(_fast("2026-11-18"))          # 只有这天可判定
        got = m.summarize_deep_dormant(rows, day=DAY)
        self.assertEqual(got["days"], 1)          # 只数 11-18
        self.assertEqual(got["checked_days"], 1)

    def test_one_judgeable_row_makes_the_day_count(self):
        """同一天只要有一条带 ``analysis_kind``，这天就算可判定。"""
        rows = [{"stock_code": "600000", "action": "持有",
                 "reasoning": "分析正常", "created_at": "2026-11-18 09:31:00"},
                _fast("2026-11-18")]
        got = m.summarize_deep_dormant(rows, day=DAY)
        self.assertEqual(got["days"], 1)
        self.assertEqual(got["checked_days"], 1)

    def test_day_accepts_date_and_datetime(self):
        rows = [_fast("2026-11-17"), _fast("2026-11-18")]
        for day in (date(2026, 11, 19), datetime(2026, 11, 19, 23, 59, 59),
                    "2026-11-19", "2026-11-19 08:00:00"):
            with self.subTest(day=day):
                self.assertEqual(
                    m.summarize_deep_dormant(rows, day=day)["days"], 2)

    def test_default_day_is_beijing_today(self):
        with mock.patch.object(m, "_beijing_today",
                               return_value=date(2026, 11, 19)):
            got = m.summarize_deep_dormant([_fast(DAY)])
        self.assertEqual(got["days"], 1)
        self.assertEqual(got["checked_days"], 1)

    def test_key_order(self):
        self.assertEqual(list(m.summarize_deep_dormant([], day=DAY)),
                         ["days", "last_deep_day", "checked_days"])


# ── 渲染 ───────────────────────────────────────────────────────────────────

class AuditDeepDormantLine(unittest.TestCase):
    """``deep_dormant_line``：门槛、归因、行宽。"""

    def test_missing_or_junk_block_is_empty(self):
        for report in ({}, {"deep_dormant": None}, {"deep_dormant": "x"},
                       {"deep_dormant": 42}, {"deep_dormant": []},
                       {"deep_dormant": {"days": "3"}}, None):
            with self.subTest(report=report):
                self.assertEqual(m.deep_dormant_line(report), "")

    def test_below_threshold_is_empty(self):
        for days in (2, 1, 0, -5):
            with self.subTest(days=days):
                self.assertEqual(
                    m.deep_dormant_line({"deep_dormant": _dormant_block(days)}),
                    "")

    def test_threshold_renders(self):
        line = m.deep_dormant_line({"deep_dormant": _dormant_block(3)})
        self.assertEqual(line, "深析空转：已连续 3 天 0 次（无深析行）")

    def test_reason_is_the_gate_when_funnel_blocks_everything(self):
        for funnel in ({"passed": 0, "rejected": 4},
                       {"rejected": 4}):      # 缺 passed 按 0 算（漏斗块两个键都有）
            with self.subTest(funnel=funnel):
                line = m.deep_dormant_line({
                    "deep_dormant": _dormant_block(24),
                    "funnel": funnel,
                })
                self.assertEqual(
                    line, "深析空转：已连续 24 天 0 次（跳过闸门：无可执行候选）")

    def test_reason_is_plain_without_a_fully_blocked_funnel(self):
        funnels = [
            "x", [], {},
            {"rejected": 0, "passed": 0},
            {"rejected": 4, "passed": 1},        # 有通过 → 深析本该跑
            {"passed": 0},                        # 缺 rejected → 不归因到闸门
        ]
        for funnel in funnels:
            with self.subTest(funnel=funnel):
                self.assertEqual(
                    m.deep_dormant_line({"deep_dormant": _dormant_block(5),
                                         "funnel": funnel}),
                    "深析空转：已连续 5 天 0 次（无深析行）")
        # funnel 缺失 / 类型不对：退回「无深析行」，不猜一个具体的闸门原因。
        for report in ({"deep_dormant": _dormant_block(5)},
                       {"deep_dormant": _dormant_block(5), "funnel": None}):
            with self.subTest(report=report):
                self.assertEqual(m.deep_dormant_line(report),
                                 "深析空转：已连续 5 天 0 次（无深析行）")

    def test_line_width_fits(self):
        for days in (3, 24, 365):
            with self.subTest(days=days):
                line = m.deep_dormant_line({
                    "deep_dormant": _dormant_block(days),
                    "funnel": {"passed": 0, "rejected": 4},
                })
                self.assertLessEqual(len(line), m.LINE_WIDTH)
                self.assertLessEqual(_display_width(line), m.LINE_WIDTH)

    def test_overlong_line_is_clipped(self):
        line = m.deep_dormant_line({"deep_dormant": {"days": 10 ** 120}})
        self.assertEqual(len(line), m.LINE_WIDTH)
        self.assertTrue(line.endswith("…"))


# ── 接进报表 ───────────────────────────────────────────────────────────────

class AuditDeepDormantBuildReport(unittest.TestCase):
    """``build_report``：``deep_dormant`` 只在 days>=3 时挂在最末尾。"""

    def test_key_is_appended_last_when_threshold_met(self):
        report = _build(signal_rows=_dormant_rows())
        self.assertEqual(list(report)[-1], "deep_dormant")
        self.assertEqual(report["deep_dormant"],
                         {"days": 5, "last_deep_day": DEEP_DAY,
                          "checked_days": 6})
        # 今天（11-19）没有 deep 行 → 今日深析整块缺席，顺序仍是「追加在末尾」。
        self.assertNotIn("deep_slot", report)

    def test_keys_keep_contract_order(self):
        report = _build(signal_rows=_dormant_rows())
        keys = list(report)
        self.assertEqual(keys[:len(CONTRACT_KEYS)], CONTRACT_KEYS)
        self.assertEqual(keys[len(CONTRACT_KEYS):], ["deep_dormant"])

    def test_key_is_absent_below_threshold(self):
        cases = [
            None,
            [],
            [_fast("2026-11-18")],                       # 1 天
            [_fast("2026-11-17"), _fast("2026-11-18")],  # 2 天
            [_fast("2026-11-19")],                       # 今天有行但没到门槛
        ]
        for rows in cases:
            with self.subTest(signal_rows=rows):
                self.assertNotIn("deep_dormant", _build(signal_rows=rows))

    def test_key_follows_deep_slot(self):
        # 真实数据里两个键**互斥**（今天有 deep 行时 days 必然是 0），所以这里把
        # 今日深析打桩成「有」，只钉「谁在谁后面」这一条顺序契约。
        fake_slot = {"day": DAY, "count": 1, "codes": ["688772"],
                     "strategy": None, "strategy_known": False}
        with mock.patch.object(m, "summarize_deep_slot", return_value=fake_slot):
            report = _build(signal_rows=_dormant_rows())
        self.assertEqual(list(report)[-2:], ["deep_slot", "deep_dormant"])
        self.assertLess(list(report).index("deep_slot"),
                        list(report).index("deep_dormant"))

    def test_today_with_deep_keeps_deep_slot_last(self):
        report = _build(signal_rows=_dormant_rows() + [_deep(DAY)])
        self.assertEqual(list(report)[-1], "deep_slot")
        self.assertNotIn("deep_dormant", report)


class AuditDeepDormantFormat(unittest.TestCase):
    """``format_report``：那一行是最后一行，没有就逐字节不变。"""

    def test_dormant_line_is_last(self):
        report = _build(signal_rows=_dormant_rows())
        lines = [line for line in m.format_report(report).split("\n") if line.strip()]
        self.assertEqual(lines[-1], "深析空转：已连续 5 天 0 次（无深析行）")

    def test_dormant_line_follows_the_deep_slot_line(self):
        report = dict(_build(signal_rows=_dormant_rows()),
                      deep_slot={"day": DAY, "count": 1, "codes": ["688772"],
                                 "strategy": None, "strategy_known": False})
        lines = [line for line in m.format_report(report).split("\n") if line.strip()]
        self.assertEqual(lines[-1], "深析空转：已连续 5 天 0 次（无深析行）")
        self.assertEqual(lines[-2], "深析：今日 1 只（688772）")

    def test_reason_uses_the_funnel(self):
        report = dict(_build(signal_rows=_dormant_rows()),
                      funnel={"passed": 0, "rejected": 4})
        lines = [line for line in m.format_report(report).split("\n") if line.strip()]
        self.assertEqual(lines[-1], "深析空转：已连续 5 天 0 次（跳过闸门：无可执行候选）")

    def test_no_line_below_threshold(self):
        base = m.format_report(_build())
        self.assertEqual(
            m.format_report(_build(signal_rows=[_fast("2026-11-18")])), base)
        self.assertNotIn("深析", m.format_report(
            _build(signal_rows=[_fast("2026-11-17"), _fast("2026-11-18")])))


if __name__ == "__main__":
    unittest.main(verbosity=2)
