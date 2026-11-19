"""生产体检的「分析失败」视图：口径、键位、渲染。

背景：``signals`` 里有一类「分析失败」占位行 —— ``action=持有``、
``confidence=0.0``、``reasoning`` 以 ``分析异常`` 开头。分析器没配好（端点没设、
依赖没装）时写下的是失败留痕，不是决策；2026-08 / 2026-09 两个月双双 100%
失败、490 条 real 里 128 条是这种行，体检里却完全看不见「分析器整月没干活」。
这里钉住三件事：

1. 口径：只认 ``reasoning`` 前缀（容忍前导空白）、只认 real 行、窗口
   ``[today - window_days + 1, today]`` 含首尾、``created_at`` 只取前 10 个
   字符；脏行 / 脏日期既不计数也不抛；
2. 键位：``failures`` 只追加在**最末尾**（前 8 个契约键、``funnel`` / ``track``
   的相对顺序一个不动），且**只在窗口内确实有失败行时**出现 —— 没有失败与
   没读到台账都整块省略（既有夹具逐字节不变）；
3. 渲染：``line`` 是整份报表的最后一行，没有失败时整行不出现。

全部在进程内跑：假信号行是手写 dict，不连库、不读写真实文件、不依赖当前
时钟（``today`` 由夹具给定，唯一一条「缺省今天」的用例把北京时间的今天
打桩掉）。
"""

from __future__ import annotations

import unittest
from datetime import date
from unittest import mock

from backend.scripts import audit_production as m

#: 固定的「今天」：报表的 ``today`` 与失败窗口的右端都用它。
DAY = "2026-11-19"
#: 稳定的「窗口外」日期（比 7 天窗口早得多）。
OLD_DAY = "2026-11-01"
#: 与 ``test_audit_contract.CONTRACT_KEYS`` 逐字一致。
CONTRACT_KEYS = ["bars", "screening", "account", "regime", "budget", "warnings",
                 "no_trade_reason", "resume"]
#: 真机上那类失败行的 ``reasoning``（top1 失败原因，见 2026-08/09 的整月失败）。
FAIL_REASON = "分析异常: 使用自定义OpenAI端点需要设置CUSTOM_OPENAI_API_KEY"
#: 2/165 = 1.2%，正是「近 7 天只有 2 条失败、但历史上整月 100% 失败」的形状。
LINE = "分析失败：近 7 天 2/165（1.2%）"

_MISSING = object()


# ── 夹具 ───────────────────────────────────────────────────────────────────

def _row(*, day=DAY, mode="real", reasoning="分析正常：中性档，维持持有",
         created_at=_MISSING, **extra):
    """一条信号行，字段与 ``storage.list_signals`` 的输出同形。

    ``created_at`` 传 ``_MISSING`` 时按 ``day`` 拼一个真实格式的时间戳；要测
    「没有时间戳 / 脏时间戳」就显式传 ``None`` / 垃圾值。
    """
    row = {
        "stock_code": "600000",
        "action": "持有",
        "confidence": 0.0,
        "reasoning": reasoning,
        "mode": mode,
        "created_at": f"{day} 09:31:00" if created_at is _MISSING else created_at,
    }
    row.update(extra)
    return row


def _failed(*, day=DAY, **overrides):
    """一条分析失败占位行（``reasoning`` 以「分析异常」开头）。"""
    return _row(day=day, reasoning=FAIL_REASON, **overrides)


def _healthy(*, day=DAY):
    """一条正常分析出来的行（有动作、有置信度，不进失败数）。"""
    return _row(day=day, reasoning="分析正常：进攻档，放量突破", action="买入",
                confidence=0.63, passed_risk=True)


def _window_rows(failures=2, total=165, *, day=DAY):
    """窗口内 ``total`` 条 real 行，其中 ``failures`` 条是失败占位行。"""
    return ([_failed(day=day) for _ in range(failures)]
            + [_healthy(day=day) for _ in range(total - failures)])


def _build(**overrides):
    """用一组固定的离线假数据组装报告（入参与 ``test_audit_contract._build`` 同）。"""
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


def _baseline_text():
    """没有漏斗、也没有失败行的报表文本（用来比「多了几行」）。"""
    return m.format_report(_build(signal_rows=[_healthy(day="2026-11-18")]))


# ── 口径 ───────────────────────────────────────────────────────────────────

class AuditFailureSummarize(unittest.TestCase):
    """``summarize_failures``：窗口、分母、比例与脏输入的兜底。"""

    def test_key_order_is_fixed(self):
        self.assertEqual(
            list(m.summarize_failures([], today=DAY)),
            ["window_days", "total", "failures", "ratio", "last_failure_day"])

    def test_no_rows_means_no_sample(self):
        # 「一行都没读到」不能写成 0.0%：那是「一条都没失败」的意思。
        for rows in ([], (), None, {"x": 1}, "rows"):
            with self.subTest(rows=rows):
                got = m.summarize_failures(rows, today=DAY)
                self.assertEqual(got, {"window_days": 7, "total": 0,
                                       "failures": 0, "ratio": None,
                                       "last_failure_day": None})

    def test_all_rows_failed(self):
        got = m.summarize_failures([_failed() for _ in range(3)], today=DAY)
        self.assertEqual((got["total"], got["failures"]), (3, 3))
        self.assertEqual(got["ratio"], 100.0)
        self.assertEqual(got["last_failure_day"], DAY)

    def test_ratio_is_a_percentage_with_one_decimal(self):
        got = m.summarize_failures(_window_rows(2, 165), today=DAY)
        self.assertEqual(got, {"window_days": 7, "total": 165, "failures": 2,
                               "ratio": 1.2, "last_failure_day": DAY})

    def test_ratio_rounds_to_one_decimal(self):
        # 1/3 = 33.33…% → 33.3，不把长尾小数带进报表。
        got = m.summarize_failures(_window_rows(1, 3), today=DAY)
        self.assertEqual(got["ratio"], 33.3)

    def test_window_edges_are_inclusive(self):
        # 7 天窗口、today=11-19 → [11-13, 11-19]：首尾两天都要算进来。
        rows = [_failed(day="2026-11-13"), _failed(day="2026-11-19"),
                _failed(day="2026-11-12"),      # 早一天：窗口外
                _failed(day="2026-11-20")]      # 晚一天：时钟偏差也不猜
        got = m.summarize_failures(rows, today=DAY)
        self.assertEqual((got["total"], got["failures"]), (2, 2))
        self.assertEqual(got["last_failure_day"], DAY)

    def test_window_is_anchored_on_today(self):
        # 同一个日期，换一个 today 就从窗口内滑到窗口外 —— 不看墙上的时钟。
        rows = [_failed(day="2026-11-10")]
        self.assertEqual(
            m.summarize_failures(rows, today="2026-11-16")["failures"], 1)
        self.assertEqual(
            m.summarize_failures(rows, today="2026-11-19")["failures"], 0)

    def test_custom_window_days(self):
        rows = [_failed(day="2026-10-25")]
        got = m.summarize_failures(rows, today=DAY, window_days=30)
        self.assertEqual(got["window_days"], 30)
        self.assertEqual((got["total"], got["failures"]), (1, 1))

    def test_invalid_window_days_fall_back_to_default(self):
        # 参数传错不许静默变成「窗口为空、零失败」。
        for days in (0, -3, None, "x", True):
            with self.subTest(window_days=days):
                got = m.summarize_failures([_failed()], today=DAY,
                                          window_days=days)
                self.assertEqual(got["window_days"], m.FAILURE_WINDOW_DAYS)

    def test_last_failure_day_is_the_newest_inside_the_window(self):
        rows = [_failed(day="2026-11-13"), _failed(day="2026-11-17"),
                _failed(day="2026-11-14"), _failed(day=OLD_DAY)]
        got = m.summarize_failures(rows, today=DAY)
        self.assertEqual(got["last_failure_day"], "2026-11-17")

    def test_out_of_window_rows_do_not_move_the_ratio(self):
        # 窗口外的失败不进分子也不进分母：历史整月失败是「发生过」，不是
        # 「现在还在发生」；窗口内 1/2 才是这一行要报的读数。
        rows = _window_rows(1, 2) + [_failed(day=OLD_DAY) for _ in range(50)]
        got = m.summarize_failures(rows, today=DAY)
        self.assertEqual((got["total"], got["failures"], got["ratio"]),
                         (2, 1, 50.0))

    def test_dirty_created_at_is_skipped_without_raising(self):
        rows = [_failed(created_at=value) for value in
                (None, "", "   ", "昨天", "2026-11-xx", "2026-13-01",
                 12345, True, ["2026-11-19"])]
        rows.append(_failed(day="2026-11-18"))
        got = m.summarize_failures(rows, today=DAY)
        self.assertEqual((got["total"], got["failures"]), (1, 1))
        self.assertEqual(got["last_failure_day"], "2026-11-18")

    def test_created_at_only_needs_the_first_ten_characters(self):
        rows = [_failed(created_at="2026-11-19"),
                _failed(created_at="2026-11-19T09:31:00+08:00"),
                _failed(created_at="  2026-11-19 09:31:00  ")]
        got = m.summarize_failures(rows, today=DAY)
        self.assertEqual((got["total"], got["failures"]), (3, 3))

    def test_non_mapping_rows_are_skipped(self):
        rows = [None, "x", 1, ["a"], {"created_at": None}, _healthy()]
        got = m.summarize_failures(rows, today=DAY)
        self.assertEqual((got["total"], got["failures"]), (1, 0))

    def test_reasoning_must_be_a_string_starting_with_the_prefix(self):
        cases = {
            "分析异常": True,                       # 只有前缀也算
            "\n  分析异常: boom": True,             # 前导空白容忍
            "分析正常：分析异常只是个词": False,    # 前缀不在开头
            "": False,
            None: False,
            123: False,
            True: False,
        }
        for reasoning, expected in cases.items():
            with self.subTest(reasoning=reasoning):
                got = m.summarize_failures([_row(reasoning=reasoning)], today=DAY)
                self.assertEqual(got["failures"], int(expected))

    def test_sim_rows_are_excluded(self):
        # 模拟盘的分析失败与实盘可靠性无关：既不进分子也不进分母。
        rows = [_failed(mode="sim"), _failed(mode=None), _failed(mode=""),
                _failed(mode="real")]
        got = m.summarize_failures(rows, today=DAY)
        self.assertEqual((got["total"], got["failures"]), (3, 3))
        self.assertEqual(
            m.summarize_failures([_failed(mode="sim")], today=DAY)["total"], 0)

    def test_default_today_is_beijing_today(self):
        rows = [_failed(day=DAY), _failed(day="2026-11-20")]
        with mock.patch.object(m, "_beijing_today",
                              return_value=date(2026, 11, 19)):
            got = m.summarize_failures(rows)
        self.assertEqual((got["total"], got["failures"]), (1, 1))

    def test_never_raises_on_junk(self):
        junk = [None, 1, "x", object(), {"created_at": object()}, {1: 2}]
        for rows in (None, junk, 42):
            with self.subTest(rows=rows):
                m.summarize_failures(rows, today=DAY)          # 不抛即通过


# ── 键位 ───────────────────────────────────────────────────────────────────

class AuditFailureBuildReport(unittest.TestCase):
    """``build_report``：``failures`` 只在有失败行时出现，且永远在最后。"""

    def test_no_signal_rows_means_no_failures_key(self):
        report = _build()
        self.assertNotIn("failures", report)
        self.assertEqual(list(report), CONTRACT_KEYS)

    def test_rows_without_failures_mean_no_key(self):
        # 0 失败不写一行 0.0%：那会被读成「分析一切正常」的读数，而它只是旁注。
        report = _build(signal_rows=[_healthy(day="2026-11-18"),
                                     _healthy(day="2026-11-17")])
        self.assertNotIn("failures", report)
        self.assertEqual(list(report), CONTRACT_KEYS)

    def test_junk_signal_rows_mean_no_key(self):
        for junk in ([], (), {}, "x", 0):
            with self.subTest(signal_rows=junk):
                self.assertNotIn("failures", _build(signal_rows=junk))

    def test_failures_key_and_line(self):
        report = _build(signal_rows=_window_rows(2, 165))
        self.assertEqual(list(report)[-1], "failures")
        self.assertEqual(
            list(report["failures"]),
            ["window_days", "total", "failures", "ratio",
             "last_failure_day", "line"])
        self.assertEqual(report["failures"], {
            "window_days": 7, "total": 165, "failures": 2, "ratio": 1.2,
            "last_failure_day": DAY, "line": LINE})

    def test_failures_is_appended_after_funnel(self):
        rows = _window_rows(1, 3)                 # 全部是 DAY 的行 → 漏斗也在
        report = _build(signal_rows=rows)
        self.assertEqual(list(report)[:8], CONTRACT_KEYS)
        self.assertEqual(list(report)[-2:], ["funnel", "failures"])

    def test_failures_is_appended_after_track(self):
        # 失败行放在 today 之前：这一天没有信号行，漏斗不出现，只剩 track。
        rows = [_failed(day="2026-11-18"), _healthy(day="2026-11-17")]
        report = _build(track={"rows": 1}, signal_rows=rows)
        self.assertEqual(list(report)[-2:], ["track", "failures"])

    def test_existing_keys_are_untouched(self):
        baseline = list(_build())
        report = _build(signal_rows=_window_rows(1, 3))
        self.assertEqual(list(report)[:8], baseline)
        self.assertEqual(list(report)[8:], ["funnel", "failures"])

    def test_window_follows_the_report_day_not_the_wall_clock(self):
        rows = [_failed(day="2026-11-10")]
        self.assertIn("failures", _build(today="2026-11-16", signal_rows=rows))
        self.assertNotIn("failures", _build(today="2026-11-19", signal_rows=rows))


# ── 渲染 ───────────────────────────────────────────────────────────────────

class AuditFailureFormat(unittest.TestCase):
    """``format_report`` / ``failures_line``：位置、字节、宽度的守卫。"""

    def test_line_is_the_very_last_line(self):
        text = m.format_report(_build(signal_rows=_window_rows(2, 165)))
        self.assertEqual(text.split("\n")[-1], LINE)

    def test_line_is_appended_exactly_once(self):
        rows = [_failed(day="2026-11-18")] + [_healthy(day="2026-11-18") for _ in range(4)]
        text = m.format_report(_build(signal_rows=rows))
        self.assertEqual(text, _baseline_text() + "\n" + "分析失败：近 7 天 1/5（20.0%）")

    def test_line_absent_without_failures(self):
        for rows in (None, [], [_healthy()], [_failed(day=OLD_DAY)]):
            with self.subTest(rows=rows):
                self.assertNotIn("分析失败", m.format_report(_build(signal_rows=rows)))

    def test_report_is_byte_identical_without_failures(self):
        base = m.format_report(_build())
        self.assertEqual(
            m.format_report(_build(signal_rows=[_healthy(day="2026-11-18")])), base)

    def test_failures_line_helper(self):
        self.assertEqual(m.failures_line({"failures": {"line": LINE}}), LINE)
        for junk in ({}, {"failures": None}, {"failures": {"line": ""}},
                     {"failures": {"line": 123}}, None, "x", 0):
            with self.subTest(report=junk):
                self.assertEqual(m.failures_line(junk), "")

    def test_line_fits_the_width(self):
        lines = m.format_report(_build(signal_rows=_window_rows(2, 165))).split("\n")
        self.assertLessEqual(len(lines[-1]), m.LINE_WIDTH)

    def test_line_is_not_confused_with_the_funnel(self):
        # 同一天既有漏斗又有失败：漏斗留在「单笔预算」后面，失败仍是最后一行。
        rows = _window_rows(1, 3)
        lines = m.format_report(_build(signal_rows=rows)).split("\n")
        self.assertEqual(lines[-1], "分析失败：近 7 天 1/3（33.3%）")
        funnel_index = next(index for index, line in enumerate(lines)
                            if line.startswith("漏斗："))
        self.assertLess(funnel_index, len(lines) - 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
