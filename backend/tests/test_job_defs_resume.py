"""日报「离买入还差」一行的接线测试（第 27 轮）。

契约（另一处并行开发中，本文件只按契约打桩，不 import 真模块）::

    regime_gap.resume_conditions(regime) -> {"blocked", "conditions", "line"}

要钉住三件事：

1. ``_resume_line_for_report`` 的降级：``regime_gap`` 未落地、入口缺失、调用
   抛异常、``get_regime()`` 抛异常、返回非 dict / ``line`` 非字符串或纯空白
   —— 一律返回 ``""``，只记 debug，绝不让日报挂掉；
2. ``_daily_report_text`` 的插入位置：「为什么没买」之后、「影子」之前，且空串
   时与不传该参数**逐字节相同**；既有九段的相对顺序与内容不变；
3. ``_job_daily_report`` 确实把 ``_resume_line_for_report()`` 传进了正文。

打桩注意：``from backend.engine import regime_gap`` 会先读包属性，只
``patch.dict(sys.modules)`` 在容器里会被绕过（第 24 轮踩过），所以模块存在/缺失
两种情况都把 ``sys.modules`` 与 ``backend.engine`` 的包属性一起打。
"""

import inspect
import sys
import types
import unittest
from contextlib import ExitStack
from unittest import mock

import backend.engine
from backend import job_defs
from backend.engine.exec_metrics import summarize_decisions
from backend.tests._report_order import assert_before, index_of

RESUME = "离买入还差：均线 +1.87%、回撤 +6.97%"
NO_TRADE = "为什么没买：防御档拦截 15 只候选（其中买得起 0 只）"
AUDIT = "体检：近7天 可执行0天"
SHADOW = "影子：近20日 篮子-1.09%"
BUDGET = "深度分析预算：未设限"
NEWS = "新闻：解析 3 条（100%）"
MATURITY = "净值已记录 21 个交易日（60 日窗口还差 39 天）"
EXEC = "执行层：决策 2 条，成交 1 笔，买不起一手 1 次"

_FILLED = {
    "action": "买入",
    "decision_stage": "executable",
    "decision_status": "AI确认，建议新开仓",
    "decision_reason": "",
    "exec_status": "filled",
}
_LOT_SKIP = {
    "action": "买入",
    "decision_stage": "blocked",
    "decision_status": "资金不足以成手",
    "decision_reason": "可用资金 ¥5,000.00 不足以买入一手。",
    "exec_status": None,
}


def _fake_gap(**attrs):
    """最小 ``backend.engine.regime_gap`` 假模块。"""
    module = types.ModuleType("backend.engine.regime_gap")
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


def _report_text(**kwargs) -> str:
    """``_daily_report_text`` 的最小输入：标题 + 事实 + 新闻，其余按需传。"""
    return job_defs._daily_report_text(
        "2026-11-17", True, {"x": {"status": "succeeded"}}, [], [], NEWS, **kwargs)


def _call(*, conditions=None, regime=None, days=0, module=None, missing=False,
          get_regime=None):
    """在假 ``regime_gap`` / 假 ``market_regime`` 下调用被测函数。

    Args:
        conditions: 假 ``resume_conditions``；默认返回一条正常文案。
        regime: 直接传入的档位；``None`` 时函数会去调 ``get_regime``。
        days: 透传，用来验证「保留但不使用」。
        module: 直接注入的假模块（用于「入口缺失」这类形状）。
        missing: True 时把模块从 ``sys.modules`` 与包属性上一起摘掉。
        get_regime: 假 ``get_regime``；给了才会打 ``market_regime`` 的桩。
    """
    gap = module
    if gap is None and not missing:
        if conditions is None:
            conditions = lambda _regime: {"blocked": True, "conditions": [],
                                          "line": RESUME}
        gap = _fake_gap(resume_conditions=conditions)

    with ExitStack() as stack:
        if missing:
            stack.enter_context(mock.patch.dict(
                sys.modules, {"backend.engine.regime_gap": None}))
            stack.enter_context(mock.patch.object(
                backend.engine, "regime_gap", None, create=True))
        else:
            stack.enter_context(mock.patch.dict(
                sys.modules, {"backend.engine.regime_gap": gap}))
            stack.enter_context(mock.patch.object(
                backend.engine, "regime_gap", gap, create=True))

        if get_regime is not None:
            fake_regime = types.ModuleType("backend.engine.market_regime")
            fake_regime.get_regime = get_regime
            stack.enter_context(mock.patch.dict(
                sys.modules, {"backend.engine.market_regime": fake_regime}))
            stack.enter_context(mock.patch.object(
                backend.engine, "market_regime", fake_regime, create=True))

        return job_defs._resume_line_for_report(regime=regime, days=days)


class JobResumeLineTest(unittest.TestCase):
    """``_resume_line_for_report``：透传 + 每一步失败都静默降级。"""

    def test_line_is_passed_through(self):
        self.assertEqual(_call(regime={"label": "防御"}), RESUME)

    def test_line_is_stripped(self):
        self.assertEqual(
            _call(conditions=lambda _r: {"line": "  " + RESUME + "\n"},
                  regime={"label": "防御"}),
            RESUME)

    def test_fetches_regime_when_not_given(self):
        seen = []

        def get_regime():
            seen.append("called")
            return {"label": "防御"}

        def conditions(regime):
            self.assertEqual(regime, {"label": "防御"})
            return {"blocked": True, "conditions": [], "line": RESUME}

        self.assertEqual(_call(conditions=conditions, get_regime=get_regime),
                         RESUME)
        self.assertEqual(seen, ["called"])

    def test_given_regime_skips_get_regime(self):
        def boom():
            raise AssertionError("不应再取一次档位")

        self.assertEqual(_call(regime={"label": "防御"}, get_regime=boom), RESUME)

    def test_blank_line_is_empty(self):
        for value in ("", "   ", "\n\t"):
            self.assertEqual(_call(conditions=lambda _r, v=value: {"line": v},
                                   regime={"label": "防御"}), "", repr(value))

    def test_none_line_is_empty(self):
        self.assertEqual(_call(conditions=lambda _r: {"line": None},
                               regime={"label": "防御"}), "")

    def test_non_string_line_is_empty(self):
        for value in (0, 3.14, True, ["x"], {"y": "z"}):
            self.assertEqual(_call(conditions=lambda _r, v=value: {"line": v},
                                   regime={"label": "防御"}), "", repr(value))

    def test_non_dict_result_is_empty(self):
        for value in (None, "", RESUME, ["x"]):
            self.assertEqual(_call(conditions=lambda _r, v=value: v,
                                   regime={"label": "防御"}), "", repr(value))

    def test_missing_module_is_silent(self):
        with self.assertLogs("backend.job_defs", level="DEBUG") as logs:
            self.assertEqual(_call(missing=True, regime={"label": "防御"}), "")
        self.assertTrue(any("离买入还差" in line for line in logs.output), logs.output)

    def test_module_without_entry_point_is_silent(self):
        module = _fake_gap(something_else=lambda: None)
        self.assertEqual(_call(module=module, regime={"label": "防御"}), "")

    def test_non_callable_entry_point_is_silent(self):
        module = _fake_gap(resume_conditions="not a function")
        self.assertEqual(_call(module=module, regime={"label": "防御"}), "")

    def test_resume_conditions_exception_is_silent(self):
        def boom(_regime):
            raise RuntimeError("regime_gap down")

        with self.assertLogs("backend.job_defs", level="DEBUG") as logs:
            self.assertEqual(_call(conditions=boom, regime={"label": "防御"}), "")
        self.assertTrue(any("离买入还差" in line for line in logs.output), logs.output)

    def test_get_regime_exception_is_silent(self):
        def boom():
            raise RuntimeError("指数行情取不到")

        with self.assertLogs("backend.job_defs", level="DEBUG") as logs:
            self.assertEqual(_call(get_regime=boom), "")
        self.assertTrue(any("市场档位" in line for line in logs.output), logs.output)

    def test_days_is_accepted_but_ignored(self):
        # 签名与其它 _*_for_report 对齐，但「还差多少」是此刻的事，不该因窗口变化。
        self.assertEqual(
            _call(regime={"label": "防御"}, days=0),
            _call(regime={"label": "防御"}, days=180))

    def test_signature_matches_other_report_helpers(self):
        sig = inspect.signature(job_defs._resume_line_for_report)
        self.assertEqual(list(sig.parameters), ["regime", "days"])
        for param in sig.parameters.values():
            self.assertEqual(param.kind, param.KEYWORD_ONLY)
        self.assertIsNone(sig.parameters["regime"].default)
        self.assertEqual(sig.parameters["days"].default, 0)
        self.assertEqual(sig.return_annotation, str)


class JobResumeReportOrderTest(unittest.TestCase):
    """``_daily_report_text``：插入位置、恰好一次、空串零影响、旧段落不变。"""

    def test_line_appears_once_between_no_trade_and_shadow(self):
        text = _report_text(audit_line=AUDIT, no_trade_line=NO_TRADE,
                            resume_line=RESUME, shadow_line=SHADOW)
        lines = text.splitlines()
        self.assertEqual(lines.count(RESUME), 1)
        self.assertIn(NO_TRADE, lines)
        self.assertIn(SHADOW, lines)
        assert_before(self, lines, "为什么没买：", "离买入还差：")
        assert_before(self, lines, "离买入还差：", "影子：")
        assert_before(self, lines, "体检：", "离买入还差：")

    def test_empty_line_is_byte_identical(self):
        base = _report_text(audit_line=AUDIT, no_trade_line=NO_TRADE,
                            shadow_line=SHADOW)
        with_empty = _report_text(audit_line=AUDIT, no_trade_line=NO_TRADE,
                                  resume_line="", shadow_line=SHADOW)
        self.assertEqual(with_empty, base)
        self.assertNotIn("离买入还差", with_empty)

    def test_line_alone_is_after_facts(self):
        lines = _report_text(resume_line=RESUME).splitlines()
        self.assertEqual(lines.count(RESUME), 1)
        assert_before(self, lines, "已运行任务", "离买入还差：")

    def test_existing_sections_keep_order_and_content(self):
        stats = summarize_decisions([_FILLED, _LOT_SKIP])
        text = _report_text(
            budget_text=BUDGET, exec_stats=stats,
            audit_line=AUDIT,
            no_trade_line=NO_TRADE,
            resume_line=RESUME,
            shadow_line=SHADOW,
            maturity_line=MATURITY)
        lines = text.splitlines()
        # 标题 → 成熟度 → 事实 → 新闻 → 预算 → 体检 → 为什么没买 → 离买入还差
        # → 影子 → 执行层：十行全非空时一段都不能少、顺序不能换。
        self.assertEqual(len(lines), 10)
        self.assertEqual(lines[0], "2026-11-17 日报（交易日）")
        self.assertEqual(lines[1], MATURITY)
        self.assertEqual(lines[-1], EXEC)
        for first, second in (
            ("2026-11-17 日报", "净值已记录"),
            ("净值已记录", "已运行任务"),
            ("已运行任务", "新闻："),
            ("新闻：", "深度分析预算："),
            ("深度分析预算：", "体检："),
            ("体检：", "为什么没买："),
            ("为什么没买：", "离买入还差："),
            ("离买入还差：", "影子："),
            ("影子：", "执行层："),
        ):
            assert_before(self, lines, first, second)
        self.assertEqual(lines.count(RESUME), 1)
        self.assertEqual(index_of(lines, "执行层："), len(lines) - 1)

    def test_signature_keeps_existing_tail_contract(self):
        names = list(inspect.signature(job_defs._daily_report_text).parameters)
        # 新增参数插在中间：既有「末三个是 audit/shadow/maturity」的契约仍然成立。
        self.assertEqual(names[names.index("no_trade_line") + 1], "resume_line")
        self.assertLess(names.index("no_trade_line"), names.index("resume_line"))
        self.assertLess(names.index("resume_line"), names.index("shadow_line"))
        self.assertEqual(names[-3:], ["audit_line", "shadow_line", "maturity_line"])
        sig = inspect.signature(job_defs._daily_report_text)
        self.assertEqual(sig.parameters["resume_line"].default, "")


class JobResumeDailyReportWiringTest(unittest.TestCase):
    """``_job_daily_report`` 的调用点：确实取数并传进正文。"""

    def _report(self, resume: str) -> str:
        patches = [
            mock.patch.object(job_defs, "_calendar_trusted", return_value=True),
            mock.patch.object(job_defs, "_safe_is_trading_day", return_value=True),
            mock.patch("backend.scheduler_store.list_runs", return_value=[]),
            mock.patch.object(job_defs, "_stage_due", return_value=False),
            mock.patch.object(job_defs, "_news_quality_for_report",
                             return_value=(None, "")),
            mock.patch.object(job_defs, "_deep_budget_for_report",
                             return_value={"unavailable": True, "reason": "test"}),
            mock.patch("backend.storage.list_signals", return_value=[]),
            mock.patch.object(job_defs, "_audit_line_for_report",
                             return_value=AUDIT),
            mock.patch.object(job_defs, "_shadow_line_for_report",
                             return_value=SHADOW),
            mock.patch.object(job_defs, "_equity_maturity_line",
                             return_value=MATURITY),
            mock.patch.object(job_defs, "_no_trade_line_for_report",
                             return_value=NO_TRADE),
            mock.patch.object(job_defs, "_resume_line_for_report",
                             return_value=resume),
            mock.patch.object(job_defs, "_streak_line_for_report",
                             return_value=""),
            mock.patch.object(job_defs, "_exec_stats_for_report",
                             return_value=""),
            mock.patch.object(job_defs, "_track_line_for_report",
                             return_value=""),
            mock.patch.object(job_defs, "_result_line_for_report",
                             return_value=""),
            # 漏斗行插在「今日结论」之后、「为什么没买」之前；本文件只验后者，
            # 桩空串，免得容器里真实台账多出一行把相对顺序挤开。
            mock.patch.object(job_defs, "_funnel_line_for_report",
                             return_value=""),
        ]
        with ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            result = job_defs._job_daily_report({"dry_run": False})
        return result.summary["report_text"]

    def test_resume_line_reaches_report(self):
        lines = self._report(RESUME).splitlines()
        self.assertEqual(lines.count(RESUME), 1)
        assert_before(self, lines, "为什么没买：", "离买入还差：")
        assert_before(self, lines, "离买入还差：", "影子：")

    def test_empty_resume_line_is_not_rendered(self):
        text = self._report("")
        self.assertNotIn("离买入还差", text)
        self.assertIn(NO_TRADE, text)
        self.assertIn(SHADOW, text)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
