"""生产体检的「今日深析」视图：口径、键位、渲染。

背景：调度器支持「随机分配深析名额」之后，``signals`` 里 ``analysis_kind ==
"deep"`` 的行不再能从筛选分数反推 —— 今天深析的是谁，只有分配结果本身知道。
体检为此单列一行 ``深析：今日 N 只（策略 random｜688772、…）``，这里钉住三件事：

1. 口径：只看 ``analysis_kind == "deep"``；日期取 ``created_at`` 的前 10 个
   字符（与漏斗 / 失败率同一口径），缺日期 / 脏日期跳过；代码取 ``stock_code``
   （不是 ``code``），去重、保序、最多留 3 个，``count`` 仍是去重后的总数；
2. 键位：``deep_slot`` 只追加在**最末尾**（``failures`` 之后），且只在当天确实
   有 deep 行时出现 —— 没有 deep 行与没读到台账都整块省略（既有夹具逐字节不变）；
3. 渲染：单只 / 多只 / 超过 3 只的括号文案，策略未知时省略策略段，整行 <=100。

全部在进程内跑：假信号行是手写 dict，不连库、不读写真实文件；需要「缺省今天」
的用例把北京时间的今天打桩掉，其余用例的 ``today`` 一律由夹具给定。
"""

from __future__ import annotations

import unittest
from datetime import date
from unittest import mock

from backend.scripts import audit_production as m

#: 固定的「今天」：报表的 ``today`` 与深析日的右端都用它。
DAY = "2026-11-19"
#: 与 ``test_audit_contract.CONTRACT_KEYS`` 逐字一致。
CONTRACT_KEYS = ["bars", "screening", "account", "regime", "budget", "warnings",
                 "no_trade_reason", "resume"]
#: 合法的深析分配策略（随机抽签）。
STRATEGY = "random"
#: 真机上一条失败占位行的 ``reasoning``（用来验证深析行排在失败率之后）。
FAIL_REASON = "分析异常: 使用自定义OpenAI端点需要设置CUSTOM_OPENAI_API_KEY"

_MISSING = object()


# ── 夹具 ───────────────────────────────────────────────────────────────────

def _row(*, day=DAY, code="688772", kind="deep", created_at=_MISSING, **extra):
    """一条信号行，字段与 ``storage.list_signals`` 的输出同形。

    ``created_at`` 传 ``_MISSING`` 时按 ``day`` 拼一个真实格式的时间戳；要测
    「没有时间戳 / 脏时间戳」就显式传 ``None`` / 垃圾值。
    """
    row = {
        "stock_code": code,
        "analysis_kind": kind,
        "created_at": f"{day} 08:52:00" if created_at is _MISSING else created_at,
    }
    row.update(extra)
    return row


def _failed(*, day=DAY):
    """一条分析失败占位行（``reasoning`` 以「分析异常」开头）。"""
    return {"stock_code": "600000", "action": "持有", "confidence": 0.0,
            "reasoning": FAIL_REASON, "created_at": f"{day} 09:31:00"}


def _deep_view(codes, *, day=DAY, strategy=STRATEGY):
    """用 :func:`summarize_deep_slot` 造一份视图；渲染用例不手拼 dict。"""
    rows = [_row(day=day, code=code) for code in codes]
    return m.summarize_deep_slot(rows, day=day, strategy=strategy)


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


# ── 口径 ───────────────────────────────────────────────────────────────────

class AuditDeepSlotSummarize(unittest.TestCase):
    """``summarize_deep_slot``：日期、代码去重与脏输入的兜底。"""

    def test_key_order_is_fixed(self):
        self.assertEqual(
            list(m.summarize_deep_slot([], day=DAY)),
            ["day", "count", "codes", "strategy", "strategy_known"])

    def test_no_deep_rows_means_empty_view(self):
        # 没有 deep 行 / 只有 fast / 只有别的日期 / 根本没读到台账，都是 0。
        cases = ([], (), None, {"x": 1}, "rows",
                 [_row(kind="fast")], [_row(kind=None)],
                 [_row(day="2026-11-18")])
        for rows in cases:
            with self.subTest(rows=rows):
                got = m.summarize_deep_slot(rows, day=DAY)
                self.assertEqual(got["count"], 0)
                self.assertEqual(got["codes"], [])
                self.assertEqual(got["day"], DAY)

    def test_single_deep_row(self):
        got = m.summarize_deep_slot([_row()], day=DAY)
        self.assertEqual(got["count"], 1)
        self.assertEqual(got["codes"], ["688772"])
        self.assertEqual(got["day"], DAY)
        self.assertIsNone(got["strategy"])
        self.assertFalse(got["strategy_known"])

    def test_duplicates_are_deduped_in_row_order(self):
        # 同一只当天可能被写多行：代码按首次出现顺序去重，count 是去重后的数。
        rows = [_row(code="688772"), _row(code="688411"),
                _row(code="688772"), _row(code="688518"),
                _row(code="688411")]
        got = m.summarize_deep_slot(rows, day=DAY)
        self.assertEqual(got["codes"], ["688772", "688411", "688518"])
        self.assertEqual(got["count"], 3)

    def test_codes_are_capped_at_three_but_count_is_not(self):
        codes = ["688772", "688411", "688518", "688981", "688111"]
        got = m.summarize_deep_slot([_row(code=code) for code in codes], day=DAY)
        self.assertEqual(got["codes"], codes[:3])
        self.assertEqual(got["count"], 5)

    def test_rows_of_other_days_are_excluded(self):
        rows = [_row(day="2026-11-18", code="688772"),
                _row(day=DAY, code="688411")]
        got = m.summarize_deep_slot(rows, day=DAY)
        self.assertEqual(got["codes"], ["688411"])
        self.assertEqual(got["count"], 1)

    def test_date_comes_from_the_first_ten_characters(self):
        # ``created_at`` 是 ``YYYY-MM-DD HH:MM:SS``：日期部分对就算当天。
        got = m.summarize_deep_slot(
            [_row(created_at=f"{DAY} 08:52:00")], day=DAY)
        self.assertEqual(got["count"], 1)
        # 带 T 分隔的 ISO 串也取前 10 个字符，同样算当天。
        got = m.summarize_deep_slot(
            [_row(created_at=f"{DAY}T08:52:00")], day=DAY)
        self.assertEqual(got["count"], 1)

    def test_dirty_created_at_is_skipped_not_raised(self):
        values = (None, "", "   ", "昨天", "2026-13-01", "2026-11-32 08:52:00",
                  12345, True, object(), ["2026-11-19"], {"a": 1})
        for value in values:
            with self.subTest(created_at=value):
                got = m.summarize_deep_slot(
                    [_row(created_at=value), _row(code="688411")], day=DAY)
                self.assertEqual(got["codes"], ["688411"])
                self.assertEqual(got["count"], 1)

    def test_rows_without_a_code_are_skipped(self):
        rows = [_row(code=None), _row(code=""), _row(code="   "),
                _row(code=12345), _row(code="688411")]
        got = m.summarize_deep_slot(rows, day=DAY)
        self.assertEqual(got["codes"], ["688411"])
        self.assertEqual(got["count"], 1)

    def test_uses_stock_code_not_code(self):
        # ``signals`` 的主键列叫 stock_code；只带 code 的行不能被当成标的。
        rows = [{"code": "688772", "analysis_kind": "deep",
                 "created_at": f"{DAY} 08:52:00"}]
        got = m.summarize_deep_slot(rows, day=DAY)
        self.assertEqual((got["count"], got["codes"]), (0, []))

    def test_non_mapping_rows_are_skipped(self):
        rows = [None, "x", 1, ["a"], object(), _row(code="688411")]
        got = m.summarize_deep_slot(rows, day=DAY)
        self.assertEqual((got["count"], got["codes"]), (1, ["688411"]))

    def test_strategy_is_carried_through_with_known_flag(self):
        cases = {
            "random": True,
            "top": True,
            "nope": False,          # 未知策略：原样带回，但标记为不知道
            "": False,
            None: False,
            "RANDOM": False,        # 不猜大小写：配置写错了就该暴露
        }
        for strategy, known in cases.items():
            with self.subTest(strategy=strategy):
                got = m.summarize_deep_slot([], day=DAY, strategy=strategy)
                self.assertEqual(got["strategy"], strategy)
                self.assertIs(got["strategy_known"], known)

    def test_default_day_is_beijing_today(self):
        with mock.patch.object(m, "_beijing_today",
                               return_value=date(2026, 11, 19)):
            got = m.summarize_deep_slot([_row(day=DAY)])
        self.assertEqual(got["day"], DAY)
        self.assertEqual(got["count"], 1)

    def test_never_raises_on_junk(self):
        junk = [None, 1, "x", object(), {"created_at": object()}, {1: 2}]
        for rows in (None, junk, 42, True):
            with self.subTest(rows=rows):
                m.summarize_deep_slot(rows, day=DAY)           # 不抛即通过


# ── 渲染 ───────────────────────────────────────────────────────────────────

class AuditDeepSlotLine(unittest.TestCase):
    """``deep_slot_line``：括号文案、策略省略与行宽。"""

    def test_missing_or_empty_view_renders_empty(self):
        for report in ({}, None, "x", 0, {"deep_slot": None},
                       {"deep_slot": {}}, {"deep_slot": {"count": 0}},
                       {"deep_slot": {"count": -1}},
                       {"deep_slot": {"count": 3}}):     # 有数没代码也不硬凑
            with self.subTest(report=report):
                self.assertEqual(m.deep_slot_line(report), "")

    def test_single_with_strategy(self):
        self.assertEqual(
            m.deep_slot_line({"deep_slot": _deep_view(["688772"])}),
            "深析：今日 1 只（策略 random｜688772）")

    def test_single_without_strategy(self):
        cases = (m.summarize_deep_slot([_row()], day=DAY),          # 没配置
                 _deep_view(["688772"], strategy=None),
                 _deep_view(["688772"], strategy="nope"))           # 未知策略
        for view in cases:
            with self.subTest(view=view):
                self.assertEqual(
                    m.deep_slot_line({"deep_slot": view}),
                    "深析：今日 1 只（688772）")

    def test_three_codes(self):
        view = _deep_view(["688772", "688411", "688518"])
        self.assertEqual(
            m.deep_slot_line({"deep_slot": view}),
            "深析：今日 3 只（策略 random｜688772、688411、688518）")

    def test_more_than_three_codes_gets_the_tail(self):
        view = _deep_view(["688772", "688411", "688518", "688981", "688111"])
        self.assertEqual(
            m.deep_slot_line({"deep_slot": view}),
            "深析：今日 5 只（策略 random｜688772、688411、688518 等 5 只）")

    def test_hand_written_view_is_also_renderable(self):
        # 只读 report，不重新读台账：手写 dict 也能渲染（与 --json 同源）。
        view = {"day": DAY, "count": 5, "codes": ["a", "b", "c"],
                "strategy": "top", "strategy_known": True}
        self.assertEqual(
            m.deep_slot_line({"deep_slot": view}),
            "深析：今日 5 只（策略 top｜a、b、c 等 5 只）")

    def test_line_fits_the_width(self):
        cases = ({"deep_slot": _deep_view(["688772"])},
                 {"deep_slot": _deep_view(["688772", "688411", "688518"])},
                 {"deep_slot": _deep_view(["1" * 80, "2" * 80, "3" * 80])},
                 {"deep_slot": {"count": 123456, "codes": ["9" * 60] * 3,
                                "strategy": "random", "strategy_known": True}})
        for report in cases:
            with self.subTest(report=report):
                line = m.deep_slot_line(report)
                self.assertLessEqual(len(line), m.LINE_WIDTH)

    def test_unknown_strategy_does_not_leak_into_the_line(self):
        view = _deep_view(["688772"], strategy="nope")
        line = m.deep_slot_line({"deep_slot": view})
        self.assertNotIn("策略", line)
        self.assertNotIn("nope", line)


# ── 键位 ───────────────────────────────────────────────────────────────────

class AuditDeepSlotBuildReport(unittest.TestCase):
    """``build_report``：``deep_slot`` 只在有 deep 行时出现，且永远在最后。"""

    def test_no_deep_rows_means_no_key(self):
        # 没有台账 / 空台账：键集合仍是 8 个契约键。
        for rows in (None, []):
            with self.subTest(signal_rows=rows):
                report = _build(signal_rows=rows)
                self.assertNotIn("deep_slot", report)
                self.assertEqual(list(report), CONTRACT_KEYS)
        # 有行但不是 deep / 不是当天：deep_slot 仍不出现（这些行可能有 funnel）。
        for rows in ([_row(kind="fast")], [_row(day="2026-11-18")]):
            with self.subTest(signal_rows=rows):
                self.assertNotIn("deep_slot", _build(signal_rows=rows))

    def test_key_present_and_last_after_failures(self):
        rows = [_failed(), _row(code="688772")]
        report = _build(signal_rows=rows)
        self.assertEqual(list(report)[:8], CONTRACT_KEYS)
        # 同一天的行也会让 funnel 出现，所以只钉「最后两个」的相对顺序。
        self.assertEqual(list(report)[-2:], ["failures", "deep_slot"])
        self.assertEqual(
            {key: report["deep_slot"][key]
             for key in ("day", "count", "codes")},
            {"day": DAY, "count": 1, "codes": ["688772"]})

    def test_strategy_parameter_reaches_the_view(self):
        report = _build(signal_rows=[_row()], deep_slot_strategy=STRATEGY)
        self.assertEqual(report["deep_slot"]["strategy"], STRATEGY)
        self.assertTrue(report["deep_slot"]["strategy_known"])
        report = _build(signal_rows=[_row()], deep_slot_strategy="nope")
        self.assertEqual(report["deep_slot"]["strategy"], "nope")
        self.assertFalse(report["deep_slot"]["strategy_known"])

    def test_day_follows_the_report_day_not_the_wall_clock(self):
        rows = [_row(day="2026-11-18")]
        report = _build(today="2026-11-18", signal_rows=rows)
        self.assertEqual(report["deep_slot"]["day"], "2026-11-18")
        self.assertNotIn("deep_slot", _build(today=DAY, signal_rows=rows))

    def test_existing_keys_are_untouched(self):
        report = _build(signal_rows=[_row()])
        self.assertEqual(list(report)[:8], CONTRACT_KEYS)
        # 同日 deep 行同时也是漏斗候选：funnel 在前，deep_slot 永远最后。
        self.assertEqual(list(report)[-2:], ["funnel", "deep_slot"])


# ── 报表 ───────────────────────────────────────────────────────────────────

class AuditDeepSlotFormat(unittest.TestCase):
    """``format_report``：深析行是最后一行，没有 deep 行时整行不出现。"""

    def test_line_is_the_very_last_line(self):
        text = m.format_report(_build(signal_rows=[_row()]))
        self.assertEqual(text.split("\n")[-1], "深析：今日 1 只（688772）")

    def test_line_is_absent_without_deep_rows(self):
        for rows in (None, [], [_row(kind="fast")],
                     [_row(day="2026-11-18")]):
            with self.subTest(signal_rows=rows):
                self.assertNotIn("深析", m.format_report(_build(signal_rows=rows)))

    def test_line_is_appended_after_failures(self):
        rows = [_failed(), _row(code="688772")]
        text = m.format_report(_build(signal_rows=rows))
        # 深析行本身也是一条 real 信号行，所以失败率的分母是 2。
        self.assertTrue(text.endswith(
            "\n分析失败：近 7 天 1/2（50.0%）"
            "\n深析：今日 1 只（688772）"))

    def test_report_is_byte_identical_without_deep_rows(self):
        base = m.format_report(_build())
        self.assertEqual(m.format_report(_build(signal_rows=[])), base)
        # 有行但不是当天的 deep：漏斗 / 失败率 / 深析都不出现，输出逐字节不变。
        self.assertEqual(
            m.format_report(_build(
                signal_rows=[_row(kind="fast", day="2026-11-18")])), base)


if __name__ == "__main__":
    unittest.main(verbosity=2)
