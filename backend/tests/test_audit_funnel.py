"""生产体检的「信号漏斗」视图：口径、键位、渲染。

口径的源头是日报那一行（``backend/job_defs._funnel_line_for_report``）：候选 =
当日信号行数、买入 = 其中动作是「买入」的行、风控通过/被拦按 ``passed_risk``
分、被拦按主要拒绝理由归并（``大盘防御`` → ``单日亏损超限`` → ``置信度不足``
→ ``资金不足`` → ``其它``，并列取靠前的）。这里逐条钉住体检侧的复制实现
（``summarize_funnel`` / ``funnel_reject_label`` / ``funnel_line``）；
``AuditFunnelParity`` 再把日报那边的真函数拉进来做对照（常量、归并结果、
渲染出来的整行），防止两份口径各自漂移。另守住两件事：

1. ``build_report`` 的新键只追加在末尾（前 8 个键的顺序与
   ``backend/tests/test_audit_contract.py`` 的 ``CONTRACT_KEYS`` 一致）；
2. 没有信号行时**整块省略** —— 既不写 ``funnel`` 键，也不渲染漏斗行，
   更不拿 0 冒充「今天一条都没买」。

全部在进程内跑：假信号行是手写 dict，台账读取用 ``mock.patch`` 打桩
（``list_signals`` 一次都不真调），不连 Mongo/MySQL、不读写真实文件、
不依赖当前时钟（``day`` 由夹具给定）。
"""

from __future__ import annotations

import os
import unicodedata
import unittest
from unittest import mock

from backend.scripts import audit_production as m

DAY = "2026-11-19"
FUNNEL = "漏斗：候选 15 → 买入 4 → 风控通过 0/4（大盘防御 4）"

#: 与 ``test_audit_contract.CONTRACT_KEYS`` 逐字一致（下面有一条用例直接比对
#: 那边导出的常量，防止两份清单各自漂移）。
CONTRACT_KEYS = ["bars", "screening", "account", "regime", "budget", "warnings",
                 "no_trade_reason", "resume"]


def _row(code="600000", action="买入", *, day=DAY, passed=True, reason=None,
         created_at=None):
    """一条信号行，字段与 ``storage.list_signals`` 的输出同形。"""
    return {
        "stock_code": code,
        "action": action,
        "passed_risk": passed,
        "reject_reason": reason,
        "created_at": f"{day} 09:31:00" if created_at is None else created_at,
    }


def _funnel_rows():
    """日报那一行的原始数据：15 条候选、4 条买入、4 条全被「大盘防御」拦下。"""
    rows = [_row(f"60000{i}", "买入", passed=False,
                 reason="大盘防御：沪深300 跌破 MA20") for i in range(4)]
    rows += [_row(f"00000{i}", "持有") for i in range(11)]
    return rows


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


def _display_width(text: str) -> int:
    """显示列宽（全角/宽字符算 2 列），与项目里各报表的宽度口径一致。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F", "A") else 1
               for ch in str(text))


class AuditFunnelRejectLabel(unittest.TestCase):
    """``funnel_reject_label``：优先级、空理由、兜底「其它」。"""

    def test_priority_follows_the_table_order(self):
        # 一句话里同时出现两个键：表里靠前的赢（与日报同一套优先级）。
        self.assertEqual(m.funnel_reject_label("大盘防御：单日亏损超限"), "大盘防御")
        self.assertEqual(m.funnel_reject_label("单日亏损超限：置信度不足"),
                         "单日亏损超限")
        self.assertEqual(m.funnel_reject_label("置信度不足：资金不足"), "置信度不足")

    def test_fund_label_matches_cash_or_fund_words(self):
        self.assertEqual(m.funnel_reject_label("可用现金不足"), "资金不足")
        self.assertEqual(m.funnel_reject_label("资金不足，无法买入"), "资金不足")

    def test_blank_reason_is_empty_not_other(self):
        # 空理由 = 「没写」，不该被算成「其它」这个真实标签。
        for blank in (None, "", "   ", "\n"):
            self.assertEqual(m.funnel_reject_label(blank), "", repr(blank))

    def test_unknown_reason_falls_back_to_other(self):
        self.assertEqual(m.funnel_reject_label("涨跌停无法成交"), "其它")

    def test_non_string_reason_is_read_through_str(self):
        # 日报那边是 ``str(reason or "").strip()``：0 当空，其它读成文本。
        self.assertEqual(m.funnel_reject_label(0), "")
        self.assertEqual(m.funnel_reject_label(123), "其它")
        self.assertEqual(m.funnel_reject_label(True), "其它")


class AuditFunnelSummarize(unittest.TestCase):
    """``summarize_funnel``：候选 / 买入 / 通过 / 被拦 / 理由归并。"""

    def test_matches_the_daily_report_line(self):
        funnel = m.summarize_funnel(_funnel_rows(), day=DAY)
        self.assertEqual(funnel, {
            "day": DAY,
            "candidates": 15,
            "buys": 4,
            "passed": 0,
            "rejected": 4,
            "reject_label": "大盘防御",
            "reject_count": 4,
        })
        self.assertEqual(m.funnel_line({"funnel": funnel}), FUNNEL)

    def test_passed_and_rejected_split_by_passed_risk(self):
        rows = [_row("a"), _row("b", passed=1),
                _row("c", passed=False, reason="置信度不足"),
                _row("d", passed=0, reason="置信度不足"),
                _row("e", passed=False, reason="现金不足")]
        funnel = m.summarize_funnel(rows, day=DAY)
        self.assertEqual((funnel["candidates"], funnel["buys"]), (5, 5))
        self.assertEqual((funnel["passed"], funnel["rejected"]), (2, 3))
        self.assertEqual((funnel["reject_label"], funnel["reject_count"]),
                         ("置信度不足", 2))

    def test_reject_reasons_are_merged_by_label(self):
        # 两条不同的文案归到同一个标签下再比大小。
        rows = [_row("a", passed=False, reason="可用现金不足"),
                _row("b", passed=False, reason="资金不足，无法买入"),
                _row("c", passed=False, reason="大盘防御")]
        funnel = m.summarize_funnel(rows, day=DAY)
        self.assertEqual((funnel["reject_label"], funnel["reject_count"]),
                         ("资金不足", 2))

    def test_tie_goes_to_the_earlier_label(self):
        rows = [_row("a", passed=False, reason="置信度不足"),
                _row("b", passed=False, reason="大盘防御")]
        funnel = m.summarize_funnel(rows, day=DAY)
        self.assertEqual((funnel["reject_label"], funnel["reject_count"]),
                         ("大盘防御", 1))

    def test_no_rejections_means_no_label_and_no_parenthesis(self):
        funnel = m.summarize_funnel([_row("a"), _row("b")], day=DAY)
        self.assertEqual((funnel["passed"], funnel["rejected"]), (2, 0))
        self.assertEqual((funnel["reject_label"], funnel["reject_count"]), ("", 0))
        self.assertEqual(m.funnel_line({"funnel": funnel}),
                         "漏斗：候选 2 → 买入 2 → 风控通过 2/2")

    def test_rejected_without_reason_counts_but_has_no_label(self):
        rows = [_row("a", passed=False), _row("b", passed=False, reason="  ")]
        funnel = m.summarize_funnel(rows, day=DAY)
        self.assertEqual((funnel["rejected"], funnel["reject_label"]), (2, ""))
        line = m.funnel_line({"funnel": funnel})
        self.assertNotIn("（", line)
        self.assertEqual(line, "漏斗：候选 2 → 买入 2 → 风控通过 0/2")

    def test_passed_buy_with_leftover_reason_is_not_counted(self):
        # 放行的行即使残留了 reject_reason 也不进「被拦」。
        funnel = m.summarize_funnel([_row("a", passed=True, reason="大盘防御")],
                                    day=DAY)
        self.assertEqual((funnel["passed"], funnel["rejected"]), (1, 0))
        self.assertEqual(funnel["reject_label"], "")

    def test_only_the_target_day_is_counted(self):
        rows = _funnel_rows() + [
            _row("z", "买入", day="2026-11-18", passed=False, reason="大盘防御")]
        self.assertEqual(m.summarize_funnel(rows, day=DAY)["candidates"], 15)
        self.assertIsNone(m.summarize_funnel(rows, day="2026-11-17"))

    def test_day_defaults_to_today(self):
        from datetime import date

        today = date.today().isoformat()
        rows = [_row("a", created_at=f"{today} 09:31:00")]
        self.assertEqual(m.summarize_funnel(rows)["day"], today)

    def test_day_accepts_date_and_datetime(self):
        from datetime import date, datetime

        self.assertEqual(
            m.summarize_funnel(_funnel_rows(), day=date(2026, 11, 19))["day"], DAY)
        self.assertEqual(
            m.summarize_funnel(_funnel_rows(),
                               day=datetime(2026, 11, 19, 15, 0))["day"], DAY)

    def test_missing_or_empty_rows_means_no_view(self):
        # 「算不出来」一律 None：调用方据此整块省略，不伪造 0。
        for blank in (None, [], (), "x", 3, {"rows": []}):
            self.assertIsNone(m.summarize_funnel(blank, day=DAY), repr(blank))

    def test_missing_fields_are_tolerated(self):
        # 缺 created_at 进不了当日窗口；缺 action 只算候选；缺 passed_risk 的
        # 买入按「被拦」计（bool(None) is False，与日报一致）。
        rows = [{"created_at": f"{DAY} 09:31:00"},
                {"created_at": f"{DAY} 09:31:00", "action": "买入"},
                {"action": "买入"}]
        funnel = m.summarize_funnel(rows, day=DAY)
        self.assertEqual((funnel["candidates"], funnel["buys"]), (2, 1))
        self.assertEqual((funnel["passed"], funnel["rejected"]), (0, 1))
        self.assertEqual(funnel["reject_label"], "")

    def test_non_mapping_rows_are_skipped(self):
        rows = _funnel_rows() + ["脏行", 42, None]
        self.assertEqual(m.summarize_funnel(rows, day=DAY)["candidates"], 15)

    def test_action_must_match_exactly(self):
        # 与日报一致：``action == "买入"`` 精确比较，不 strip、不看大小写。
        rows = [_row("a", action="买入 "), _row("b", action="买入")]
        funnel = m.summarize_funnel(rows, day=DAY)
        self.assertEqual((funnel["candidates"], funnel["buys"]), (2, 1))


class AuditFunnelBuildReport(unittest.TestCase):
    """``build_report(signal_rows=...)``：算得出才追加，且永远挂在末尾。"""

    def test_funnel_is_appended_last(self):
        report = _build(signal_rows=_funnel_rows())
        self.assertEqual(list(report)[:8], CONTRACT_KEYS)
        self.assertEqual(list(report)[-1], "funnel")
        self.assertEqual(report["funnel"]["candidates"], 15)

    def test_funnel_comes_after_track(self):
        # 既有键的相对顺序不动：track 仍在 funnel 之前，funnel 才是最末键。
        report = _build(signal_rows=_funnel_rows(), track={"rows": 1})
        keys = list(report)
        self.assertEqual(keys[-2:], ["track", "funnel"])
        self.assertEqual(keys[:8], CONTRACT_KEYS)

    def test_no_signal_rows_means_no_funnel_key(self):
        for blank in (None, []):
            report = _build(signal_rows=blank)
            self.assertNotIn("funnel", report)
            self.assertEqual(list(report), CONTRACT_KEYS)

    def test_rows_from_another_day_mean_no_funnel_key(self):
        report = _build(signal_rows=[_row("a", day="2026-11-18")])
        self.assertNotIn("funnel", report)

    def test_funnel_uses_the_report_day_not_the_wall_clock(self):
        rows = _funnel_rows()
        self.assertNotIn("funnel", _build(signal_rows=rows, today="2026-11-18"))
        self.assertIn("funnel", _build(signal_rows=rows, today=DAY))

    def test_existing_keys_are_untouched_without_rows(self):
        report = _build()
        self.assertEqual(list(report), CONTRACT_KEYS)
        self.assertEqual(len(report), 8)


class AuditFunnelFormat(unittest.TestCase):
    """``format_report``：漏斗行紧跟「为什么没买」，没有数据时整行不出现。"""

    def test_funnel_line_follows_the_no_trade_line(self):
        lines = m.format_report(_build(signal_rows=_funnel_rows())).split("\n")
        self.assertIn(FUNNEL, lines)
        index = lines.index(FUNNEL)
        self.assertTrue(lines[index - 1].startswith("为什么没买"))
        self.assertEqual(lines[index + 1], m._DIVIDER)

    def test_funnel_adds_exactly_one_line(self):
        base = m.format_report(_build()).split("\n")
        text = m.format_report(_build(signal_rows=_funnel_rows())).split("\n")
        self.assertEqual(len(text), len(base) + 1)
        self.assertEqual([line for line in text if line != FUNNEL], base)

    def test_funnel_line_is_absent_without_rows(self):
        for blank in (None, []):
            text = m.format_report(_build(signal_rows=blank))
            self.assertNotIn("漏斗", text)
            self.assertNotIn("funnel", text)

    def test_funnel_line_without_rows_is_byte_identical(self):
        self.assertEqual(m.format_report(_build()),
                         m.format_report(_build(signal_rows=None)))

    def test_funnel_line_fits_the_width_contract(self):
        line = m.funnel_line(
            {"funnel": m.summarize_funnel(_funnel_rows(), day=DAY)})
        self.assertLessEqual(len(line), m.LINE_WIDTH)
        self.assertLessEqual(_display_width(line), m.LINE_WIDTH)

    def test_worst_case_line_stays_inside_the_width_contract(self):
        # 5 位数字 + 最长标签（「单日亏损超限」）：字符数与显示列宽都还在
        # 100 以内，不会触发 ``_clip_line`` 的省略号。
        line = m.funnel_line({"funnel": {
            "candidates": 99999, "buys": 99999, "passed": 99998,
            "rejected": 1, "reject_label": "单日亏损超限",
            "reject_count": 99999}})
        self.assertLessEqual(len(line), m.LINE_WIDTH)
        self.assertLessEqual(_display_width(line), m.LINE_WIDTH)
        self.assertNotIn("…", line)

    def test_no_parenthesis_when_nothing_was_rejected(self):
        text = m.format_report(_build(signal_rows=[_row("a"), _row("b")]))
        line = [item for item in text.split("\n") if item.startswith("漏斗：")][0]
        self.assertEqual(line, "漏斗：候选 2 → 买入 2 → 风控通过 2/2")
        self.assertNotIn("（", line)

    def test_handwritten_junk_is_not_rendered(self):
        # 数字读不出来 → 不渲染（猜一个 0 比少一行更糟）。
        for junk in ({}, {"candidates": 15},
                     {"candidates": "15", "buys": 4, "passed": 0},
                     {"candidates": 15, "buys": None, "passed": 0}):
            self.assertEqual(m.funnel_line({"funnel": junk}), "", repr(junk))
        self.assertEqual(m.funnel_line({}), "")
        self.assertEqual(m.funnel_line({"funnel": None}), "")
        self.assertEqual(m.funnel_line("不是 dict"), "")
        # 数字齐全但缺 rejected/label：照样渲染，只是不带括号。
        self.assertEqual(
            m.funnel_line({"funnel": {"candidates": 15, "buys": 4, "passed": 0}}),
            "漏斗：候选 15 → 买入 4 → 风控通过 0/4")


class AuditFunnelLoadRows(unittest.TestCase):
    """``load_signal_rows``：台账缺失 / 读失败 → None；不建库、不硬编码路径。"""

    def test_missing_ledger_returns_none_without_touching_storage(self):
        # 路径取自 storage.DB_PATH（这里指到不存在的文件）：连 list_signals
        # 都不该调 —— 否则 get_conn() 会顺手把空库建出来。
        missing = os.path.join("Z:", "no-such-dir", "quant.db")
        with mock.patch("backend.storage.DB_PATH", missing), \
                mock.patch("backend.storage.list_signals",
                           side_effect=AssertionError("台账文件不在，不该连库")):
            self.assertIsNone(m.load_signal_rows())

    def test_read_failure_returns_none(self):
        with mock.patch("backend.storage.DB_PATH", None), \
                mock.patch("backend.storage.list_signals",
                           side_effect=RuntimeError("database is locked")):
            self.assertIsNone(m.load_signal_rows())

    def test_none_rows_returns_none(self):
        with mock.patch("backend.storage.DB_PATH", None), \
                mock.patch("backend.storage.list_signals", return_value=None):
            self.assertIsNone(m.load_signal_rows())

    def test_success_returns_rows_and_uses_the_scan_limit(self):
        rows = [_row("a")]
        with mock.patch("backend.storage.DB_PATH", None), \
                mock.patch("backend.storage.list_signals",
                           return_value=rows) as loader:
            self.assertEqual(m.load_signal_rows(), rows)
        self.assertEqual(loader.call_args.kwargs["limit"],
                         m.FUNNEL_SIGNAL_SCAN_LIMIT)


class AuditFunnelParity(unittest.TestCase):
    """与日报那一行逐条对齐：复制实现最容易悄悄漂移，这里拿真函数做对照。

    ``backend.job_defs`` 只 import、不修改；它读台账的那一步用 ``mock`` 换成
    手写行，所以既不打真库，也不依赖当天有没有信号。
    """

    @staticmethod
    def _daily():
        from backend import job_defs

        return job_defs

    def test_constants_match_the_daily_report(self):
        daily = self._daily()
        self.assertEqual(m.FUNNEL_REJECT_LABELS, daily._FUNNEL_REJECT_LABELS)
        self.assertEqual(m.FUNNEL_SIGNAL_SCAN_LIMIT,
                         daily._FUNNEL_SIGNAL_SCAN_LIMIT)

    def test_reject_label_matches_the_daily_report(self):
        daily = self._daily()
        reasons = (None, "", "   ", "\n", "大盘防御：指数跌破 MA20",
                   "单日亏损超限 3%", "置信度 0.42 不足", "可用现金不足",
                   "资金不足，无法买入", "涨跌停无法成交",
                   "大盘防御 与 亏损超限", "  亏损超限  ", "现金 与 置信度",
                   0, 123, True)
        for reason in reasons:
            self.assertEqual(m.funnel_reject_label(reason),
                             daily._funnel_reject_label(reason), repr(reason))

    def test_rendered_line_matches_the_daily_report(self):
        daily = self._daily()
        cases = (
            ("大盘防御", _funnel_rows()),
            ("全部放行", [_row("a"), _row("b")]),
            ("被拦但没写理由", [_row("a", passed=False),
                                _row("b", passed=False)]),
            ("并列取靠前", [_row("a", passed=False, reason="置信度不足"),
                            _row("b", passed=False, reason="大盘防御")]),
        )
        for name, rows in cases:
            # 日报那边是在函数体里 ``from backend import storage``，所以打桩
            # 要打在 ``backend.storage`` 上（调用时才解析模块属性）。
            with self.subTest(case=name), \
                    mock.patch("backend.storage.list_signals",
                               return_value=list(rows)):
                expected = daily._funnel_line_for_report(DAY)
            actual = m.funnel_line({"funnel": m.summarize_funnel(rows, day=DAY)})
            self.assertEqual(actual, expected, name)
            self.assertIn("漏斗：候选", actual, name)


class AuditFunnelContract(unittest.TestCase):
    """既有键序的守护：前 8 个键与契约测试里的清单一致。"""

    def test_contract_keys_match_the_contract_test(self):
        from backend.tests import test_audit_contract as contract

        self.assertEqual(list(contract.CONTRACT_KEYS), CONTRACT_KEYS)

    def test_first_eight_keys_are_unchanged(self):
        self.assertEqual(list(_build(signal_rows=_funnel_rows()))[:8],
                         CONTRACT_KEYS)

    def test_funnel_is_the_only_added_key(self):
        self.assertEqual(list(_build(signal_rows=_funnel_rows())),
                         list(_build()) + ["funnel"])


if __name__ == "__main__":
    unittest.main()
