"""执行层指标（``backend.engine.exec_metrics``）的纯函数用例。

口径假设（与模块 docstring 一致，改口径时两边一起改）：

- 记录字段名按 ``backend/storage.py::save_signal`` / ``backend/scheduler.py``：
  ``action`` / ``decision_stage`` / ``decision_status`` / ``decision_reason`` /
  ``exec_status`` / ``exec_reason``；买入的 ``action`` 是中文 ``"买入"``。
- 成交 = 买入且（记录里有 ``exec_status`` 时）``filled``；没有该列的老记录退回
  ``decision_stage == "executable"``。有 ``exec_status`` 时以撮合结果为准。
- 「买不起一手」= 被『一手/成手』挡住；「现金不足」= 撮合层因现金拒单，且不
  含一手门槛；两类词都沾时按一手门槛算。「未分配额度」单独一桶。
- 中文没有单复数，所以「单复数/整除边界」在这里只指 0 / 1 / 批量计数，以及
  计数取整：0 不输出短语、负数与 None 按 0 处理、``"3"`` 这类字符串按 3 处理。
"""

import copy
import unittest

from backend.engine import exec_metrics
from backend.engine.exec_metrics import format_exec_line, summarize_decisions


def _rec(**kwargs) -> dict:
    """一条默认「买不起一手」的买入决策记录；用例按需覆盖字段。"""
    base = {
        "action": "买入",
        "decision_stage": "blocked",
        "decision_status": "资金不足以成手",
        "decision_reason": "可用资金 ¥5,000.00 不足以买入一手。",
        "exec_status": None,
        "exec_reason": None,
    }
    base.update(kwargs)
    return base


def _filled(**kwargs) -> dict:
    """一条已成交的买入决策记录（决策层可执行 + 撮合 filled）。"""
    base = _rec(decision_stage="executable",
                decision_status="AI确认，建议新开仓",
                decision_reason="", exec_status="filled")
    base.update(kwargs)
    return base


class ExecMetricsSummarizeTest(unittest.TestCase):
    def test_empty_input(self):
        for records in (None, [], ()):
            stats = summarize_decisions(records)
            self.assertEqual(stats["total"], 0)
            self.assertEqual(stats["by_status"], {})
            self.assertEqual(stats["buy_total"], 0)
            self.assertEqual(stats["buy_ok"], 0)
            self.assertEqual(
                (stats["lot_skips"], stats["cash_skips"], stats["alloc_skips"]),
                (0, 0, 0))
            self.assertEqual(format_exec_line(stats), "", records)

    def test_only_successful_decisions(self):
        records = [
            _filled(),
            _filled(),
            _rec(action="卖出", decision_stage="executable",
                 decision_status="AI确认，建议清仓", decision_reason=""),
            _rec(action="持有", decision_stage="watch",
                 decision_status="继续观察", decision_reason=""),
        ]
        stats = summarize_decisions(records)
        self.assertEqual(stats["total"], 4)
        self.assertEqual(stats["buy_total"], 2)
        self.assertEqual(stats["buy_ok"], 2)
        self.assertEqual(stats["lot_skips"], 0)
        self.assertEqual(stats["by_status"]["AI确认，建议新开仓"], 2)
        self.assertEqual(format_exec_line(stats), "执行层：决策 4 条，成交 2 笔")

    def test_mixed_buckets(self):
        records = [_filled() for _ in range(3)]
        records += [_rec() for _ in range(7)]
        records += [
            _rec(decision_stage="executable", decision_status="AI确认，建议新开仓",
                 decision_reason="", exec_status="rejected",
                 exec_reason="资金不足（需 1,200.00，余 300.00）")
            for _ in range(2)
        ]
        stats = summarize_decisions(records)
        self.assertEqual(stats["total"], 12)
        self.assertEqual(stats["buy_total"], 12)
        self.assertEqual(stats["buy_ok"], 3)
        self.assertEqual(stats["lot_skips"], 7)
        self.assertEqual(stats["cash_skips"], 2)
        self.assertEqual(stats["alloc_skips"], 0)
        self.assertEqual(
            format_exec_line(stats),
            "执行层：决策 12 条，成交 3 笔，买不起一手 7 次，现金不足 2 次")

    def test_unknown_status_is_counted_in_total_only(self):
        # 「仓位已满」是一条 blocked 的买入信号：它不进钱的三桶，但按
        # other_skips 的口径仍要出现在报表里（否则「有信号、没成交」不可对账）；
        # 具体原因仍保留在 by_status 里。
        records = [_rec(decision_status="仓位已满，暂不建议加仓", decision_reason="")]
        stats = summarize_decisions(records)
        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["by_status"], {"仓位已满，暂不建议加仓": 1})
        self.assertEqual(
            (stats["lot_skips"], stats["cash_skips"], stats["alloc_skips"]),
            (0, 0, 0))
        self.assertEqual(stats["other_skips"], 1)
        self.assertEqual(format_exec_line(stats),
                         "执行层：决策 1 条，其他未成交 1 次")

    def test_missing_status_falls_into_placeholder_bucket(self):
        stats = summarize_decisions([
            {"action": "买入"},
            {"action": "买入", "decision_status": "   "},
        ])
        self.assertEqual(stats["by_status"],
                         {exec_metrics.STATUS_UNKNOWN: 2})
        self.assertEqual(stats["total"], 2)

    def test_by_status_is_ordered_by_count_then_name(self):
        stats = summarize_decisions([
            _rec(), _rec(),
            _rec(decision_status="继续观察", decision_reason=""),
        ])
        self.assertEqual(list(stats["by_status"]),
                         ["资金不足以成手", "继续观察"])

    def test_non_record_entries_are_skipped(self):
        stats = summarize_decisions(
            [None, "垃圾", 3, {"action": "买入"}, _rec()])
        self.assertEqual(stats["total"], 2)

    def test_input_is_not_mutated(self):
        records = [_rec(), _rec(action="卖出")]
        before = copy.deepcopy(records)
        summarize_decisions(records)
        self.assertEqual(records, before)

    def test_exec_status_filled_wins_over_executable_stage(self):
        # 决策层说「可执行」，撮合层说被拒：以撮合结果为准，不算成交。
        rejected = _rec(decision_stage="executable",
                        decision_status="AI确认，建议新开仓",
                        decision_reason="",
                        exec_status="rejected",
                        exec_reason="资金不足（需 1,200.00，余 300.00）")
        stats = summarize_decisions([rejected])
        self.assertEqual(stats["buy_ok"], 0)
        self.assertEqual(stats["cash_skips"], 1)
        self.assertEqual(stats["lot_skips"], 0)

    def test_old_records_without_exec_status_use_executable_stage(self):
        stats = summarize_decisions([
            _rec(decision_stage="executable",
                 decision_status="AI确认，建议新开仓", decision_reason=""),
        ])
        self.assertEqual(stats["buy_ok"], 1)
        self.assertEqual(stats["lot_skips"], 0)
        self.assertEqual(format_exec_line(stats), "执行层：决策 1 条，成交 1 笔")

    def test_sell_blocked_is_not_an_execution_skip(self):
        stats = summarize_decisions([
            _rec(action="卖出", decision_stage="blocked",
                 decision_status="无可卖数量，暂不执行", decision_reason=""),
        ])
        self.assertEqual(stats["buy_total"], 0)
        self.assertEqual(stats["buy_ok"], 0)
        self.assertEqual(
            (stats["lot_skips"], stats["cash_skips"], stats["alloc_skips"]),
            (0, 0, 0))

    def test_attribute_records_are_supported(self):
        class _FakeSignalRow:
            action = "买入"
            decision_stage = "blocked"
            decision_status = "资金不足以成手"
            decision_reason = "可用资金 ¥800.00 不足以买入一手。"

        stats = summarize_decisions([_FakeSignalRow()])
        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["buy_total"], 1)
        self.assertEqual(stats["lot_skips"], 1)


class ExecMetricsFormatTest(unittest.TestCase):
    def test_all_zero_returns_empty_string(self):
        zeros = {"total": 0, "by_status": {}, "buy_total": 0, "buy_ok": 0,
                 "lot_skips": 0, "cash_skips": 0, "alloc_skips": 0}
        self.assertEqual(format_exec_line(zeros), "")
        self.assertEqual(format_exec_line(None), "")
        self.assertEqual(format_exec_line({}), "")

    def test_zero_buckets_are_omitted(self):
        stats = summarize_decisions([
            _filled(),
            _rec(decision_stage="executable",
                 decision_status="AI确认，建议新开仓", decision_reason="",
                 exec_status="rejected",
                 exec_reason="资金不足（需 1,200.00，余 300.00）"),
        ])
        self.assertEqual(
            format_exec_line(stats),
            "执行层：决策 2 条，成交 1 笔，现金不足 1 次")

    def test_alloc_bucket_is_reported(self):
        stats = summarize_decisions([
            _rec(decision_status="选股未分配买入额度", decision_reason=""),
        ])
        self.assertEqual(format_exec_line(stats),
                         "执行层：决策 1 条，未分配额度 1 次")

    def test_count_boundaries(self):
        """0 不输出；1 与 100 照写；负数 / None / 非数字按 0 处理。"""
        one = summarize_decisions([_filled()])
        self.assertEqual(format_exec_line(one), "执行层：决策 1 条，成交 1 笔")

        hundred = summarize_decisions([_filled()] * 100)
        self.assertEqual(format_exec_line(hundred),
                         "执行层：决策 100 条，成交 100 笔")

        dirty = {"total": -5, "buy_total": None, "buy_ok": "3",
                 "lot_skips": 0, "cash_skips": "abc"}
        self.assertEqual(format_exec_line(dirty), "执行层：成交 3 笔")

    def test_non_mapping_input_returns_empty_string(self):
        for bad in ([], "执行层", 3):
            self.assertEqual(format_exec_line(bad), "", bad)


class ExecMetricsOtherBucketTest(unittest.TestCase):
    """``other_skips``：买入信号没成交、原因又不在钱的三桶里（风控/待确认）。"""

    def test_regime_blocked_buy_lands_in_other(self):
        # 2026-11-12 实盘真实形状：防御档把唯一一条买入信号拦在风控层。
        stats = summarize_decisions([
            _rec(decision_stage="blocked", decision_status="风控拦截",
                 decision_reason="大盘防御档，禁止新开仓", exec_status=None),
        ])
        self.assertEqual(stats["buy_total"], 1)
        self.assertEqual(stats["buy_ok"], 0)
        self.assertEqual(stats["lot_skips"], 0)
        self.assertEqual(stats["other_skips"], 1)
        self.assertEqual(format_exec_line(stats),
                         "执行层：决策 1 条，其他未成交 1 次")

    def test_buckets_account_for_every_buy_signal(self):
        """不变量：buy_total == buy_ok + lot + cash + alloc + other。"""
        records = [
            _filled(),
            _rec(),                                            # 一手门槛
            _rec(decision_stage="executable",
                 decision_status="AI确认，建议新开仓", decision_reason="",
                 exec_status="rejected", exec_reason="现金不足（余 30.00）"),
            _rec(decision_status="选股未分配买入额度", decision_reason=""),
            _rec(decision_stage="blocked", decision_status="风控拦截",
                 decision_reason="大盘防御档"),
            _rec(action="卖出", decision_stage="blocked",
                 decision_status="止损触发"),                   # 卖出不计入任何买入桶
        ]
        stats = summarize_decisions(records)
        self.assertEqual(stats["buy_total"], 5)
        self.assertEqual(
            stats["buy_total"],
            stats["buy_ok"] + stats["lot_skips"] + stats["cash_skips"]
            + stats["alloc_skips"] + stats["other_skips"])

    def test_other_bucket_sits_after_alloc_in_line(self):
        stats = summarize_decisions([
            _rec(decision_status="选股未分配买入额度", decision_reason=""),
            _rec(decision_stage="blocked", decision_status="风控拦截",
                 decision_reason="大盘防御档"),
        ])
        self.assertEqual(
            format_exec_line(stats),
            "执行层：决策 2 条，未分配额度 1 次，其他未成交 1 次")

    def test_no_other_bucket_when_every_buy_is_explained(self):
        stats = summarize_decisions([_filled(), _rec()])
        self.assertEqual(stats["other_skips"], 0)
        self.assertNotIn("其他未成交", format_exec_line(stats))

    def test_negative_other_is_clamped(self):
        """脏台账（同一记录既算成交又算丢单）不能让余量变负。"""
        stats = summarize_decisions([_filled(), _filled(), _rec()])
        self.assertEqual(stats["other_skips"], 0)


if __name__ == "__main__":
    unittest.main()
