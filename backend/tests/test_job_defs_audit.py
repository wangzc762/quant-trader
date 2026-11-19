"""日报「账户体检」行：近 N 天可执行天数 / 持仓 / 现金。

背景：生产账户连续多日 0 可执行买点、长期空仓，而日报正文只写「今日筛选 N 只」
—— 于是「一直空仓」和「一直在做」在文本里长得一模一样。``_audit_line_for_report``
把 ``backend.scripts.audit_production`` 的只读取数/判定接进日报；任何一步失败都
让整行消失（绝不出现「现金None元」这种半截文本），并且不改变日报既有行与顺序。

全部用 mock / 假数据：一条也不连 Mongo、MySQL，不写库、不发网络请求。
"""

import contextlib
import re
import sys
import unittest
from datetime import datetime
from unittest import mock

from backend import job_defs, storage
from backend.engine.exec_metrics import summarize_decisions
from backend.jobs import SHANGHAI
from backend.scripts import audit_production
from backend.tests._report_order import assert_before

#: 契约格式（默认 7 天）：全角冒号 + 一个空格，数字不带千分位。
AUDIT_LINE_RE = re.compile(
    r"^体检：近7天 可执行\d+天（只看买得起\d+天）｜持仓\d+只｜现金\d+元$")

_CASH = 12000.4             # 故意带小数：展示要四舍五入且不带千分位
_ACCOUNT = {"total_investment": 30000.0, "available_cash": _CASH,
            "total_current_value": 8000.0}
_HOLDINGS = [{"code": "600000", "count": 100, "current_price": 10.0}]
_STATS = {"days": 7, "with_regime": 7, "affordable_days": 2,
          "zero_affordable_days": 5, "passing_days": 4,
          "executable_now": 2, "executable_affordability_only": 3,
          "executable_defense_etf": 0, "last_date": "2026-11-12", "per_day": []}
_EXPECTED_LINE = "体检：近7天 可执行2天（只看买得起3天）｜持仓1只｜现金12000元"


def _filled(**kwargs) -> dict:
    """已成交的买入决策记录（与 storage.list_signals 同形状）。"""
    base = {"action": "买入", "decision_stage": "executable",
            "decision_status": "AI确认，建议新开仓", "decision_reason": "",
            "exec_status": "filled"}
    base.update(kwargs)
    return base


@contextlib.contextmanager
def _stubbed(*, docs=(), account=None, holdings=None, stats=None, fail=None):
    """把 audit_production 的四个公开函数全部打桩。

    ``account=None`` 用默认账户，``holdings=None`` 用默认一条持仓（``[]`` 才是
    「空仓」）；``fail`` 指定哪个函数抛 RuntimeError（模拟 Mongo/MySQL 不可用）。
    """
    mocks = {
        "load_screening_docs": mock.Mock(return_value=list(docs)),
        "load_account_state": mock.Mock(
            return_value=(dict(_ACCOUNT if account is None else account),
                          list(_HOLDINGS if holdings is None else holdings))),
        # 真实 summarize_screening 需要完整候选文档；这里只验证「怎么用它的输出」。
        "summarize_screening": mock.Mock(
            return_value=dict(_STATS if stats is None else stats)),
        "slot_budget": mock.Mock(return_value=1000.0),
    }
    if fail:
        mocks[fail] = mock.Mock(side_effect=RuntimeError("boom"))
    with mock.patch.multiple(audit_production, **mocks):
        yield mocks


class JobDefsAuditReportTextTest(unittest.TestCase):
    """``_daily_report_text``：为空时逐字节不变，非空时在预算与执行层之间。"""

    def _text(self, **kwargs) -> str:
        return job_defs._daily_report_text(
            "2026-11-12", True, {"pre_market_sim": {"status": "succeeded"}},
            [], [], "", **kwargs)

    def test_empty_audit_line_is_byte_identical(self):
        base = self._text()
        self.assertEqual(self._text(audit_line=""), base)
        self.assertEqual(self._text(budget_text="", exec_stats=None,
                                    audit_line=""), base)
        stats = summarize_decisions([_filled()])
        with_exec = self._text(exec_stats=stats)
        self.assertEqual(self._text(exec_stats=stats, audit_line=""), with_exec)
        budget = "深度分析预算：未设限"
        self.assertEqual(self._text(budget_text=budget, audit_line=""),
                         self._text(budget_text=budget))
        # 不能多出尾随换行或空行（下游整段展示这段文本）。
        self.assertFalse(self._text(audit_line="").endswith("\n"))
        self.assertEqual(len(self._text(audit_line="").splitlines()), 2)

    def test_audit_line_sits_between_budget_and_exec_line(self):
        stats = summarize_decisions([_filled()])
        text = self._text(budget_text="深度分析预算：未设限",
                          exec_stats=stats, audit_line=_EXPECTED_LINE)
        self.assertEqual(text.splitlines(), [
            "2026-11-12 日报（交易日）",
            "已运行任务 1 个；无缺失阶段",
            "深度分析预算：未设限",
            _EXPECTED_LINE,
            "执行层：决策 1 条，成交 1 笔",
        ])

    def test_audit_line_precedes_exec_line_even_without_budget(self):
        stats = summarize_decisions([_filled()])
        lines = self._text(exec_stats=stats,
                           audit_line=_EXPECTED_LINE).splitlines()
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[2], _EXPECTED_LINE)
        self.assertEqual(lines[3], "执行层：决策 1 条，成交 1 笔")


class JobDefsAuditLineTest(unittest.TestCase):
    """``_audit_line_for_report``：固定格式 + 每一步失败都静默降级。"""

    def test_normal_path_matches_fixed_format(self):
        with _stubbed() as patched:
            line = job_defs._audit_line_for_report("2026-11-12")
        self.assertEqual(line, _EXPECTED_LINE)
        self.assertRegex(line, AUDIT_LINE_RE)
        self.assertEqual(patched["load_screening_docs"].call_args.kwargs["days"], 7)

    def test_budget_is_slot_budget_of_cash_plus_holdings_value(self):
        with _stubbed() as patched:
            job_defs._audit_line_for_report("2026-11-12")
        total_assets = patched["slot_budget"].call_args.args[0]
        self.assertAlmostEqual(total_assets, _CASH + 8000.0, places=6)
        self.assertEqual(
            patched["summarize_screening"].call_args.kwargs["budget"], 1000.0)

    def test_holdings_value_fills_in_when_account_value_missing(self):
        cases = [
            ({"available_cash": 1000.0}, _HOLDINGS, 2000.0),
            ({"available_cash": 1000.0},
             [{"code": "600000", "current_amount": 1500.0}], 2500.0),
        ]
        for account, holdings, expected in cases:
            with self.subTest(holdings=holdings):
                with _stubbed(account=account, holdings=holdings) as patched:
                    job_defs._audit_line_for_report("2026-11-12")
                self.assertAlmostEqual(
                    patched["slot_budget"].call_args.args[0], expected, places=6)

    def test_days_is_forwarded_and_shown(self):
        with _stubbed() as patched:
            line = job_defs._audit_line_for_report("2026-11-12", days=3)
        patched["load_screening_docs"].assert_called_once_with(days=3)
        self.assertTrue(line.startswith("体检：近3天 可执行2天"), line)

    def test_empty_holdings_render_zero(self):
        with _stubbed(holdings=[]):
            line = job_defs._audit_line_for_report("2026-11-12")
        self.assertIn("｜持仓0只｜", line)
        self.assertNotIn("持仓1只", line)

    def test_missing_or_none_cash_degrades(self):
        cases = [
            {"total_investment": 30000.0},                       # 字段缺失
            {"available_cash": None, "total_current_value": 8000.0},
            {"available_cash": "n/a", "total_current_value": 8000.0},
        ]
        for account in cases:
            with self.subTest(account=account):
                with _stubbed(account=account) as patched:
                    line = job_defs._audit_line_for_report("2026-11-12")
                self.assertEqual(line, "")
                self.assertNotIn("None", line)
                # 现金都读不出来就不该再去汇总筛选（免得拿错预算）。
                patched["summarize_screening"].assert_not_called()

    def test_screening_load_failure_degrades(self):
        with _stubbed(fail="load_screening_docs"):
            with self.assertLogs("backend.job_defs", level="DEBUG") as logs:
                line = job_defs._audit_line_for_report("2026-11-12")
        self.assertEqual(line, "")
        self.assertTrue(any("账户体检" in item for item in logs.output), logs.output)

    def test_account_load_failure_degrades(self):
        with _stubbed(fail="load_account_state"):
            with self.assertLogs("backend.job_defs", level="DEBUG") as logs:
                line = job_defs._audit_line_for_report("2026-11-12")
        self.assertEqual(line, "")
        self.assertTrue(any("账户体检" in item for item in logs.output), logs.output)

    def test_summarize_failure_degrades(self):
        with _stubbed(fail="summarize_screening"):
            with self.assertLogs("backend.job_defs", level="DEBUG") as logs:
                line = job_defs._audit_line_for_report("2026-11-12")
        self.assertEqual(line, "")
        self.assertTrue(any("账户体检" in item for item in logs.output), logs.output)

    def test_empty_summary_degrades(self):
        with _stubbed(stats={}):
            with self.assertLogs("backend.job_defs", level="DEBUG") as logs:
                line = job_defs._audit_line_for_report("2026-11-12")
        self.assertEqual(line, "")
        self.assertTrue(any("汇总结果为空" in item for item in logs.output),
                        logs.output)

    def test_missing_summary_field_degrades(self):
        for key in ("executable_now", "executable_affordability_only",
                    "zero_affordable_days"):
            broken = {k: v for k, v in _STATS.items() if k != key}
            with self.subTest(key=key):
                with _stubbed(stats=broken):
                    self.assertEqual(
                        job_defs._audit_line_for_report("2026-11-12"), "")

    def test_read_only_no_storage_writes_no_db_access(self):
        writes = ("init_db", "save_signal", "save_order", "update_cash",
                  "upsert_position", "save_nav")
        write_mocks = {name: mock.Mock() for name in writes}
        with mock.patch("backend.db.get_db") as mongo, \
                mock.patch.multiple(storage, **write_mocks), \
                _stubbed() as stubs:
            line = job_defs._audit_line_for_report("2026-11-12")
        self.assertEqual(line, _EXPECTED_LINE)
        # 体检只读：storage 的写接口一个都没被调用，也没自己去找 Mongo 连接。
        for name in writes:
            write_mocks[name].assert_not_called()
        mongo.assert_not_called()
        # 真正发生的只有两次只读取数（且都已被打桩）。
        stubs["load_screening_docs"].assert_called_once()
        stubs["load_account_state"].assert_called_once()


class JobDefsAuditImportFailureTest(unittest.TestCase):
    """模块缺失（部署裁剪 / 依赖没装）也只能少一行，不能把日报打挂。"""

    def test_missing_module_degrades_without_raising(self):
        with mock.patch.dict(sys.modules,
                             {"backend.scripts.audit_production": None}):
            with self.assertLogs("backend.job_defs", level="DEBUG") as logs:
                line = job_defs._audit_line_for_report("2026-11-12")
        self.assertEqual(line, "")
        self.assertTrue(any("账户体检" in item for item in logs.output), logs.output)

    def test_import_failure_does_not_leak_half_line(self):
        with mock.patch.dict(sys.modules,
                             {"backend.scripts.audit_production": None}):
            line = job_defs._audit_line_for_report("2026-11-12")
        # 不能返回「体检：近7天 …」这种半截字符串。
        self.assertFalse(line.startswith("体检："))


def _wired_report(audit_mock, *, shadow_line="", no_trade_line=""):
    """跑一次 ``_job_daily_report``：只验体检行的接线，其余旁路按需打桩。

    ``shadow_line`` / ``no_trade_line`` 默认空串（本机口径：算不出来就是空）；
    传非空串就是容器里的真实形态 —— 体检行后面会多出段落，正好用来验证
    「多一段旁路也不会把顺序断言挤红」。
    """
    patches = [
        mock.patch.object(job_defs, "_calendar_trusted", return_value=True),
        mock.patch.object(job_defs, "_safe_is_trading_day", return_value=True),
        mock.patch("backend.scheduler_store.list_runs", return_value=[]),
        mock.patch.object(job_defs, "_stage_due", return_value=False),
        # 新闻/预算/执行层都要连库；这里只验体检行的接线。
        mock.patch.object(job_defs, "_news_quality_for_report",
                          return_value=(None, "")),
        mock.patch.object(job_defs, "_deep_budget_for_report",
                          return_value={"unavailable": True,
                                        "reason": "test"}),
        mock.patch("backend.storage.list_signals", return_value=[]),
        mock.patch.object(job_defs, "_audit_line_for_report", audit_mock),
        # 影子行与「为什么没买」都接在体检行之后；默认桩成空串，正文里就只剩
        # 体检行。以前正是这两条在容器里非空，把「最后一行是体检行」挤红。
        mock.patch.object(job_defs, "_shadow_line_for_report",
                          return_value=shadow_line),
        mock.patch.object(job_defs, "_no_trade_line_for_report",
                          return_value=no_trade_line),
        # 闸门统计（第 10 轮）也在体检之后，桩空串保持一致。
        mock.patch.object(job_defs, "_streak_line_for_report",
                          return_value=""),
        mock.patch.object(job_defs, "_result_line_for_report", return_value=""),
        # 漏斗行也接在「今日结论」之后；本文件只验体检行的接线，桩空串。
        mock.patch.object(job_defs, "_funnel_line_for_report", return_value=""),
    ]
    for p in patches:
        p.start()
    try:
        return job_defs._job_daily_report({"dry_run": False})
    finally:
        for p in reversed(patches):
            p.stop()


class JobDefsAuditReportWiringTest(unittest.TestCase):
    """调用点：``_job_daily_report`` 用当天的日期变量把体检行接进正文。"""

    def _report(self, audit_mock):
        return _wired_report(audit_mock)

    def test_report_contains_audit_line_for_today(self):
        fake = mock.Mock(return_value=_EXPECTED_LINE)
        result = self._report(fake)
        today = datetime.now(SHANGHAI).strftime("%Y-%m-%d")
        fake.assert_called_once_with(today)
        lines = result.summary["report_text"].splitlines()
        # 体检行必须原样生成，且排在预算行之后；后面再有什么段落都不影响这条。
        self.assertIn(_EXPECTED_LINE, lines)
        assert_before(self, lines, "深度分析预算：", "体检：")

    def test_empty_audit_line_changes_nothing(self):
        result = self._report(mock.Mock(return_value=""))
        text = result.summary["report_text"]
        self.assertNotIn("体检", text)
        self.assertNotIn("\n\n", text)


class JobDefsAuditNewSectionOrderRobustTest(unittest.TestCase):
    """体检行后面再长出段落（容器里的真实形态）也不打碎顺序断言。

    历史故障：``lines[-1] == 体检行`` 在本机绿、在容器红 —— 容器里影子行和
    「为什么没买」都算得出来，体检行后面就多了两段。换成相对顺序后，这两段
    在不在都不影响「预算 → 体检」这条断言，而「体检行没生成」仍然会红。
    """

    def test_extra_sections_after_audit_keep_relative_order(self):
        fake = mock.Mock(return_value=_EXPECTED_LINE)
        result = _wired_report(
            fake,
            shadow_line="影子：近20日 篮子-1.09%",
            no_trade_line="为什么没买：没有候选过 0.60 线（最高分不足）")
        lines = result.summary["report_text"].splitlines()
        self.assertIn(_EXPECTED_LINE, lines)
        assert_before(self, lines, "深度分析预算：", "体检：")
        assert_before(self, lines, "体检：", "为什么没买：")
        assert_before(self, lines, "为什么没买：", "影子：")


if __name__ == "__main__":
    unittest.main(verbosity=2)
