"""日报「为什么没买」一行的接线测试（第 26 轮）。

只测 ``backend/job_defs.py`` 的三处接线：

1. ``_no_trade_line_for_report`` 把 ``audit_production.no_trade_reason`` 的结果透传；
2. 取不到数 / 抛异常 / 返回空串时，日报少一行而不是半截文本；
3. ``_daily_report_text`` 的行序：体检 → 为什么没买 → 影子 → 执行层；
   且 ``no_trade_line`` 为空时输出与改动前逐字节相同。

打桩注意：``_no_trade_line_for_report`` 里是
``from backend.scripts.audit_production import ...`` —— 只 ``patch.dict(sys.modules)``
在容器里会被包属性绕过（第 24 轮踩过），所以两条都打。
"""

import sys
import types
import unittest
from unittest import mock

import backend
import backend.scripts
from backend import job_defs
from backend.tests._report_order import assert_before, index_of


def _fake_module(**kwargs):
    mod = types.ModuleType("backend.scripts.audit_production")
    for key, value in kwargs.items():
        setattr(mod, key, value)
    return mod


class NoTradeLineTest(unittest.TestCase):
    def _call(self, reason, *, docs=None, exc=None, cash=5582.36, market_value=0.0,
              seen_budget=None):
        def fake_summarize(docs_arg, budget=None):
            if exc is not None:
                raise exc
            if seen_budget is not None:
                seen_budget.append(budget)
            return {"executable_now": 0, "per_day": []}

        def fake_slot_budget(total, max_position_pct=0.20):
            return {"total_assets": total, "budget": total * max_position_pct}

        fake = _fake_module(
            load_screening_docs=lambda days=7: docs if docs is not None else [{"x": 1}],
            load_account_state=lambda: (
                {"available_cash": cash, "total_current_value": market_value}, []),
            summarize_screening=fake_summarize,
            slot_budget=fake_slot_budget,
            no_trade_reason=reason,
        )
        with mock.patch.dict(sys.modules, {"backend.scripts.audit_production": fake}), \
                mock.patch.object(backend.scripts, "audit_production", fake, create=True):
            return job_defs._no_trade_line_for_report("2026-11-17")

    def test_reason_is_passed_through(self):
        line = self._call(lambda report: "为什么没买：防御档拦截 15 只候选（其中买得起 0 只）")
        self.assertEqual(line, "为什么没买：防御档拦截 15 只候选（其中买得起 0 只）")

    def test_empty_reason_stays_empty(self):
        self.assertEqual(self._call(lambda report: ""), "")

    def test_none_reason_becomes_empty(self):
        self.assertEqual(self._call(lambda report: None), "")

    def test_reason_exception_is_swallowed(self):
        def boom(report):
            raise RuntimeError("boom")

        self.assertEqual(self._call(boom), "")

    def test_loader_exception_is_swallowed(self):
        self.assertEqual(self._call(lambda report: "x", exc=RuntimeError("db")), "")

    def test_report_shape_handed_to_reason(self):
        seen = {}

        def capture(report):
            seen.update(report)
            return ""

        self._call(capture)
        self.assertIn("screening", seen)
        self.assertEqual(seen["screening"]["executable_now"], 0)

    def test_budget_uses_cash_plus_market_value(self):
        # 预算传 0 会让「买得起」恒为 0（2026-11-17 真机上把 2 只说成 0 只），
        # 所以这里钉住「预算 = (现金 + 市值) × 单标的上限」这条同源口径。
        seen_budget = []
        self._call(lambda report: "", cash=5582.36, market_value=0.0,
                   seen_budget=seen_budget)
        self.assertEqual(len(seen_budget), 1)
        self.assertAlmostEqual(seen_budget[0]["budget"], 5582.36 * 0.20, places=2)
        self.assertAlmostEqual(seen_budget[0]["total_assets"], 5582.36, places=2)


def _text(**kwargs) -> str:
    """``_daily_report_text`` 的最小输入：标题 + 事实 + 新闻，其余段落按需传。"""
    return job_defs._daily_report_text(
        "2026-11-17", True, {"x": {"status": "done"}}, [], [], "新闻", **kwargs)


class DailyReportOrderTest(unittest.TestCase):
    def _text(self, **kwargs):
        return _text(**kwargs)

    def test_line_sits_between_audit_and_shadow(self):
        audit = "体检：近7天 可执行0天"
        no_trade = "为什么没买：没有候选过 0.60 线（最高分不足）"
        shadow = "影子：近20日 篮子-1.09%"
        text = self._text(audit_line=audit, no_trade_line=no_trade,
                          shadow_line=shadow)
        lines = text.splitlines()
        # 三行都必须原样生成（少一行就在这里红）。
        for line in (audit, no_trade, shadow):
            self.assertIn(line, lines)
        assert_before(self, lines, "体检：", "为什么没买：")
        assert_before(self, lines, "为什么没买：", "影子：")

    def test_empty_line_is_byte_identical(self):
        with_empty = self._text(audit_line="体检：x", shadow_line="影子：y", no_trade_line="")
        without = self._text(audit_line="体检：x", shadow_line="影子：y")
        self.assertEqual(with_empty, without)

    def test_line_alone_is_appended(self):
        line = "为什么没买：今天没有可买标的（原因未细分）"
        text = self._text(no_trade_line=line)
        lines = text.splitlines()
        self.assertIn(line, lines)
        # 「追加」= 排在事实行之后，而不是插到标题/事实行前面。
        assert_before(self, lines, "已运行任务", "为什么没买：")


class NoTradeNewSectionOrderRobustTest(unittest.TestCase):
    """影子后面再插一段旁路（例如回撤），「为什么没买」的相对顺序仍成立。

    历史故障：``lines[-3] / lines[-2] / lines[-1]`` 把「体检 / 为什么没买 /
    影子」钉成正文末尾三段，只要后面再长出一段就整体变红。这里模拟的正是
    「第 27 轮又加了一段」：把新段落插在影子与执行层之间，旧断言会红，相对
    顺序断言不会。
    """

    def test_new_section_between_shadow_and_exec_keeps_order(self):
        text = _text(
            audit_line="体检：近7天 可执行0天",
            no_trade_line="为什么没买：没有候选过 0.60 线（最高分不足）",
            shadow_line="影子：近20日 篮子-1.09%",
            exec_stats={"total": 1})
        lines = text.splitlines()
        # 生产代码还没有「回撤」这一段，直接插进行列表来模拟它以后出现。
        lines.insert(index_of(lines, "执行层："), "回撤：近20日 -1.2%（最大回撤）")
        assert_before(self, lines, "体检：", "为什么没买：")
        assert_before(self, lines, "为什么没买：", "影子：")
        assert_before(self, lines, "影子：", "回撤：")
        assert_before(self, lines, "回撤：", "执行层：")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
