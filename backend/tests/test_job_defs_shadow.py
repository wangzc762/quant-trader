"""日报「影子对比」行：插入位置 + 取数/缓存契约。

背景：生产已连续空仓 58 个交易日，日报每天都是「今天筛了 N 只、可执行 0 天」。
「一直空仓」和「一直在做」在文本上一模一样，于是「这套机器值不值得维护」只能
靠感觉回答。影子对比把「如果当时按等价被动篮子持仓」的同期收益并排写进日报，
让这个比较每天可见。

本文件守住三件事：

1. 插入位置：空串时正文逐字节不变；非空时落在体检行之后、执行层之前；
2. 缓存：新鲜命中不重算；过期 / 损坏 / ``line`` 为空都当未命中；只有拿到非空
   的一行才落盘（不把「今天算不出来」缓存 6 小时）；
3. 绝不抛异常：模块缺席、import 失败、入口抛异常、返回空串或非字符串，都只
   是安静地少一行，不影响日报的 status/warnings。

``backend.scripts.shadow_benchmark`` 由另一个并行任务维护（本仓库里此刻可能
还不存在），所以所有用例都用 ``sys.modules`` 注入假模块：既能断言「入口没被
调用」，也不会在真模块落地后变成「其实测的是真实现」。
"""
import inspect
import json
import os
import sys
import tempfile
import types
import unittest
from contextlib import ExitStack
from unittest.mock import Mock, patch

from backend import job_defs
from backend import scripts as scripts_pkg
from backend.tests._report_order import assert_before, assert_has

SB_NAME = "backend.scripts.shadow_benchmark"

AUDIT_LINE = "体检：近7天 可执行0天（只看买得起2天）｜持仓0只｜现金12000元"
SHADOW_LINE = "影子：等价被动篮子 近60天 +3.2%（同期空仓 0.0%）"
EXEC_LINE = "执行层：决策 1 条，成交 1 笔"


def _fake_sb(**entries) -> types.ModuleType:
    """造一个假 ``backend.scripts.shadow_benchmark``（只带给定的入口）。"""
    module = types.ModuleType(SB_NAME)
    for name, fn in entries.items():
        setattr(module, name, fn)
    return module


def _inject(module) -> ExitStack:
    """把假模块塞进 ``sys.modules``，并覆盖 ``backend.scripts`` 上的同名属性。

    只塞 ``sys.modules`` 不够：``from package import submodule`` 会优先取父包
    属性 —— 一旦真模块在同一个测试进程里被 import 过（例如它自己的测试），
    父包上就有这个属性，假模块会被绕过、用例变成「测真实现」。两处一起打桩，
    结果就不依赖「谁先跑」。
    """
    stack = ExitStack()
    stack.enter_context(patch.dict(sys.modules, {SB_NAME: module}))
    stack.enter_context(
        patch.object(scripts_pkg, "shadow_benchmark", module, create=True))
    return stack


def _blocked_import() -> ExitStack:
    """模拟「模块缺席」：``sys.modules`` 里是 None，且父包上没有同名属性。

    只打 ``builtins.__import__`` 是拦不住的 —— ``from package import sub`` 的
    子模块那一步由 importlib 内部的 ``_gcd_import`` 完成，绕过了补丁。所以这
    里直接按契约的方式把 ``sys.modules`` 标成 None；同时摘掉父包属性，否则
    ``hasattr`` 会命中真模块、根本不查 ``sys.modules``（真模块落地并被别的
    用例 import 过时，这种用例会悄悄变成「测真实现」）。
    """
    stack = ExitStack()
    sentinel = object()
    existing = getattr(scripts_pkg, "shadow_benchmark", sentinel)
    if existing is not sentinel:
        stack.callback(setattr, scripts_pkg, "shadow_benchmark", existing)
        delattr(scripts_pkg, "shadow_benchmark")
    stack.enter_context(patch.dict(sys.modules, {SB_NAME: None}))
    return stack


class JobDefsShadowReportTextTest(unittest.TestCase):
    """``_daily_report_text`` 的插入位置与「空串零影响」。"""

    def _text(self, *, exec_stats=True, **kwargs) -> str:
        if exec_stats:
            stats_patch = patch(
                "backend.engine.exec_metrics.format_exec_line",
                return_value=EXEC_LINE)
            stats_patch.start()
            self.addCleanup(stats_patch.stop)
        return job_defs._daily_report_text(
            "2026-11-17", True, {"pre_market_sim": {"status": "succeeded"}},
            [], [], "新闻：解析 3 条（100%）", "预算：今日已用 1/3 次",
            {"total": 1} if exec_stats else None,
            audit_line=AUDIT_LINE, **kwargs)

    def test_empty_shadow_line_is_byte_identical(self):
        expected = ("2026-11-17 日报（交易日）\n"
                    "已运行任务 1 个；无缺失阶段\n"
                    "新闻：解析 3 条（100%）\n"
                    "预算：今日已用 1/3 次\n"
                    + AUDIT_LINE + "\n" + EXEC_LINE)
        # 不传 / 显式空串 / None 都不能多出任何字节。
        self.assertEqual(self._text(), expected)
        self.assertEqual(self._text(shadow_line=""), expected)
        self.assertEqual(self._text(shadow_line=None), expected)
        self.assertFalse(self._text(shadow_line="").endswith("\n"))

    def test_shadow_line_sits_between_audit_and_exec(self):
        lines = self._text(shadow_line=SHADOW_LINE).splitlines()
        audit_at = lines.index(AUDIT_LINE)
        shadow_at = lines.index(SHADOW_LINE)
        exec_at = lines.index(EXEC_LINE)
        self.assertEqual(shadow_at, audit_at + 1)
        self.assertEqual(exec_at, shadow_at + 1)
        self.assertEqual(lines[audit_at:exec_at + 1],
                         [AUDIT_LINE, SHADOW_LINE, EXEC_LINE])

    def test_shadow_line_precedes_exec_without_audit_line(self):
        text = job_defs._daily_report_text(
            "2026-11-17", True, {}, [], [], "", "",
            {"total": 1}, shadow_line=SHADOW_LINE)
        lines = text.splitlines()
        self.assertIn(SHADOW_LINE, lines)
        # 没有体检行时，影子行仍然排在执行层之前；执行层之后还有没有别的
        # 段落不归这条断言管（那是以后新增旁路的自由）。
        assert_before(self, lines, "影子：", "执行层：")

    def test_empty_shadow_line_without_exec_stats_is_unchanged(self):
        base = job_defs._daily_report_text("2026-11-17", True, {}, [], [], "", "")
        with_empty = job_defs._daily_report_text(
            "2026-11-17", True, {}, [], [], "", "", shadow_line="")
        self.assertEqual(base, with_empty)
        self.assertEqual(len(with_empty.splitlines()), 2)


class JobDefsShadowCacheTest(unittest.TestCase):
    """缓存命中/过期/损坏，以及「拿到非空才落盘」。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache_path = os.path.join(tmp.name, "data", "shadow_report.json")
        os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
        patcher = patch.object(job_defs, "SHADOW_CACHE_PATH", self.cache_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    # ── helpers ──────────────────────────────────────────────────────────
    def _write_raw(self, text: str, age_hours: float = 0.0) -> None:
        with open(self.cache_path, "w", encoding="utf-8") as fh:
            fh.write(text)
        self._age(age_hours)

    def _write_payload(self, payload, age_hours: float = 0.0) -> None:
        self._write_raw(json.dumps(payload, ensure_ascii=False), age_hours)

    def _age(self, hours: float) -> None:
        stamp = os.path.getmtime(self.cache_path) - hours * 3600.0
        os.utime(self.cache_path, (stamp, stamp))

    def _read_payload(self) -> dict:
        with open(self.cache_path, encoding="utf-8") as fh:
            return json.load(fh)

    # ── 缓存命中 ─────────────────────────────────────────────────────────
    def test_fresh_cache_is_used_without_calling_source(self):
        self._write_payload({"line": "影子：缓存行", "saved_at": "2026-11-17 09:00:00"})
        entry = Mock(return_value="影子：不该被调用")
        with _inject(_fake_sb(shadow_line=entry)):
            line = job_defs._shadow_line_for_report()
        self.assertEqual(line, "影子：缓存行")
        entry.assert_not_called()

    def test_stale_cache_recomputes_once(self):
        self._write_payload({"line": "影子：旧行"}, age_hours=7.0)
        entry = Mock(return_value="影子：新行")
        with _inject(_fake_sb(shadow_line=entry)):
            line = job_defs._shadow_line_for_report()
        self.assertEqual(line, "影子：新行")
        entry.assert_called_once_with(days=60)
        # 重算后缓存也被刷新成新行。
        self.assertEqual(self._read_payload()["line"], "影子：新行")

    def test_zero_cache_hours_never_hits(self):
        self._write_payload({"line": "影子：旧行"})
        entry = Mock(return_value="影子：新行")
        with _inject(_fake_sb(shadow_line=entry)):
            line = job_defs._shadow_line_for_report(cache_hours=0)
        self.assertEqual(line, "影子：新行")
        entry.assert_called_once_with(days=60)

    # ── 缓存格式版本 ─────────────────────────────────────────────────────
    def test_version_mismatch_forces_recompute(self):
        """改了输出格式后，旧版本缓存必须当未命中，否则旧文本继续展示 6 小时。"""
        self._write_payload({"line": "影子：旧格式行", "version": 1})
        entry = Mock(return_value="影子：新格式行")
        with _inject(_fake_sb(shadow_line=entry)):
            line = job_defs._shadow_line_for_report()
        self.assertEqual(line, "影子：新格式行")
        entry.assert_called_once_with(days=60)
        self.assertEqual(self._read_payload()["version"], job_defs.SHADOW_CACHE_VERSION)

    def test_payload_without_version_still_hits(self):
        """升级那一刻的老缓存（没有 version 键）仍然命中：不该让日报突然空一行。"""
        self._write_payload({"line": "影子：老缓存行", "saved_at": "2026-11-17 09:00:00"})
        entry = Mock(return_value="影子：不该被调用")
        with _inject(_fake_sb(shadow_line=entry)):
            line = job_defs._shadow_line_for_report()
        self.assertEqual(line, "影子：老缓存行")
        entry.assert_not_called()

    # ── 写缓存 ───────────────────────────────────────────────────────────
    def test_non_empty_source_line_is_cached(self):
        entry = Mock(return_value=SHADOW_LINE)
        with _inject(_fake_sb(shadow_line=entry)):
            line = job_defs._shadow_line_for_report()
        self.assertEqual(line, SHADOW_LINE)
        self.assertTrue(os.path.isfile(self.cache_path))
        payload = self._read_payload()
        self.assertEqual(payload["line"], SHADOW_LINE)
        self.assertRegex(payload["saved_at"],
                         r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        with open(self.cache_path, "rb") as fh:
            self.assertTrue(fh.read().endswith(b"\n"))

    def test_empty_source_line_is_not_cached(self):
        entry = Mock(return_value="")
        with _inject(_fake_sb(shadow_line=entry)):
            self.assertEqual(job_defs._shadow_line_for_report(), "")
        entry.assert_called_once_with(days=60)
        self.assertFalse(os.path.exists(self.cache_path))

    def test_non_string_source_line_is_not_cached(self):
        for bad in (None, 42, ["影子"]):
            entry = Mock(return_value=bad)
            with _inject(_fake_sb(shadow_line=entry)):
                self.assertEqual(job_defs._shadow_line_for_report(), "")
            self.assertFalse(os.path.exists(self.cache_path))

    # ── 降级 ─────────────────────────────────────────────────────────────
    def test_source_exception_returns_empty(self):
        entry = Mock(side_effect=RuntimeError("replay blew up"))
        with _inject(_fake_sb(shadow_line=entry)):
            self.assertEqual(job_defs._shadow_line_for_report(), "")
        self.assertFalse(os.path.exists(self.cache_path))

    def test_import_failure_returns_empty(self):
        # 模块缺席的真实形态：import 直接抛 ImportError（真模块落地前就是这样）。
        with _blocked_import():
            self.assertEqual(job_defs._shadow_line_for_report(), "")
        self.assertFalse(os.path.exists(self.cache_path))

    def test_module_none_in_sys_modules_returns_empty(self):
        # 契约里另一种模拟方式：sys.modules 与父包属性都标记为 None。
        with _inject(None):
            self.assertEqual(job_defs._shadow_line_for_report(), "")
        self.assertFalse(os.path.exists(self.cache_path))

    def test_module_without_entry_returns_empty(self):
        with _inject(_fake_sb()):
            self.assertEqual(job_defs._shadow_line_for_report(), "")
        self.assertFalse(os.path.exists(self.cache_path))

    def test_build_line_is_used_when_shadow_line_missing(self):
        entry = Mock(return_value=SHADOW_LINE)
        with _inject(_fake_sb(build_line=entry)):
            self.assertEqual(job_defs._shadow_line_for_report(days=20), SHADOW_LINE)
        entry.assert_called_once_with(days=20)
        self.assertEqual(self._read_payload()["line"], SHADOW_LINE)

    def test_shadow_line_wins_when_both_entries_exist(self):
        preferred = Mock(return_value="影子：shadow_line")
        fallback = Mock(return_value="影子：build_line")
        with _inject(_fake_sb(shadow_line=preferred, build_line=fallback)):
            self.assertEqual(job_defs._shadow_line_for_report(), "影子：shadow_line")
        preferred.assert_called_once_with(days=60)
        fallback.assert_not_called()

    def test_source_exception_does_not_fall_back_to_build_line(self):
        # 入口按存在性二选一；被选中的入口抛异常就放弃这一行，不偷偷换实现。
        broken = Mock(side_effect=ValueError("no bars"))
        fallback = Mock(return_value="影子：build_line")
        with _inject(_fake_sb(shadow_line=broken, build_line=fallback)):
            self.assertEqual(job_defs._shadow_line_for_report(), "")
        fallback.assert_not_called()

    # ── 缓存损坏 ─────────────────────────────────────────────────────────
    def test_corrupt_cache_is_treated_as_miss(self):
        self._write_raw("{not json at all")
        entry = Mock(return_value="影子：新行")
        with _inject(_fake_sb(shadow_line=entry)):
            self.assertEqual(job_defs._shadow_line_for_report(), "影子：新行")
        entry.assert_called_once_with(days=60)

    def test_cache_with_empty_line_is_treated_as_miss(self):
        self._write_payload({"line": "", "saved_at": "2026-11-17 09:00:00"})
        entry = Mock(return_value="影子：新行")
        with _inject(_fake_sb(shadow_line=entry)):
            self.assertEqual(job_defs._shadow_line_for_report(), "影子：新行")
        entry.assert_called_once_with(days=60)

    def test_cache_that_is_not_an_object_is_treated_as_miss(self):
        self._write_raw(json.dumps(["影子：不是对象"], ensure_ascii=False))
        entry = Mock(return_value="影子：新行")
        with _inject(_fake_sb(shadow_line=entry)):
            self.assertEqual(job_defs._shadow_line_for_report(), "影子：新行")
        entry.assert_called_once_with(days=60)


class JobDefsShadowDailyReportWiringTest(unittest.TestCase):
    """日报调用点：影子行确实被传进去，且落在体检与执行层之间。"""

    def _report(self, shadow: Mock, *, exec_stats=None):
        patches = [
            patch.object(job_defs, "_calendar_trusted", return_value=True),
            patch.object(job_defs, "_safe_is_trading_day", return_value=True),
            patch("backend.scheduler_store.list_runs", return_value=[]),
            patch.object(job_defs, "_stage_due", return_value=False),
            patch.object(job_defs, "_news_quality_for_report",
                         return_value=(None, "")),
            patch.object(job_defs, "_deep_budget_for_report",
                         return_value={"unavailable": True, "reason": "test"}),
            patch.object(job_defs, "_exec_stats_for_report",
                         return_value=exec_stats),
            patch.object(job_defs, "_audit_line_for_report", return_value=AUDIT_LINE),
            patch.object(job_defs, "_shadow_line_for_report", shadow),
            # 「为什么没买」是另一条旁路（第 26 轮加的）：不桩它的话容器里
            # 真实取数会多出一行，把「影子紧跟体检」的断言挤开。
            patch.object(job_defs, "_no_trade_line_for_report", return_value=""),
            # 「离买入还差」同理（第 27 轮加的）：防御档时它会插在「为什么没买」
            # 与影子之间（本用例里前者为空，于是落在体检与影子之间）；本用例只
            # 验证影子行的接线，同样桩成空串。
            patch.object(job_defs, "_resume_line_for_report", return_value=""),
            # 「闸门」统计（第 10 轮加的）也会插在影子之前，同样桩成空串。
            patch.object(job_defs, "_streak_line_for_report", return_value=""),
            # 「推荐留痕」（第 34 轮加的）同样插在影子之前。不桩它的话，
            # 容器里（真实台账存在）会多出一行，而本机（没有台账）不会 ——
            # 这正是「本机绿、容器红」的那类位置断言。
            patch.object(job_defs, "_track_line_for_report", return_value=""),
            patch.object(job_defs, "_result_line_for_report", return_value=""),
            # 漏斗行插在「今日结论」之后；它同样是「本机空、容器非空」的旁路，
            # 不桩的话容器里会多一行，把「影子紧跟体检」的断言挤开。
            patch.object(job_defs, "_funnel_line_for_report", return_value=""),
        ]
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in reversed(patches)])
        return job_defs._job_daily_report({"dry_run": False})

    def test_report_text_embeds_shadow_line_after_audit(self):
        shadow = Mock(return_value=SHADOW_LINE)
        result = self._report(shadow)
        shadow.assert_called_once_with()
        text = result.summary["report_text"]
        lines = text.splitlines()
        self.assertEqual(lines.index(SHADOW_LINE), lines.index(AUDIT_LINE) + 1)
        # 影子行不改变状态与 warnings（它只是旁路一行文本）。
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(result.warnings, [])

    def test_report_without_shadow_line_appends_nothing(self):
        shadow = Mock(return_value="")
        # 给一个执行层统计，让「体检行之后的段落」真的存在：以前体检行是最后
        # 一行，只是因为执行层统计恰好为空，而不是它本来就该待在末尾。
        result = self._report(shadow, exec_stats={"total": 1})
        shadow.assert_called_once_with()
        text = result.summary["report_text"]
        self.assertNotIn("影子", text)
        lines = text.splitlines()
        assert_has(lines, AUDIT_LINE)
        assert_before(self, lines, AUDIT_LINE, "执行层：")


class JobDefsShadowNewSectionOrderRobustTest(unittest.TestCase):
    """执行层之后再长出一段旁路，「影子 → 执行层」的相对顺序仍然成立。

    历史故障：``lines[-1].startswith("执行层：")`` 与 ``text.endswith(体检行)``
    都把某一段钉成正文最后一行；以后在末尾再加一段（成熟度、回撤……）就红。
    """

    def test_new_trailing_section_keeps_relative_order(self):
        text = job_defs._daily_report_text(
            "2026-11-17", True, {}, [], [], "", "",
            {"total": 1}, shadow_line=SHADOW_LINE)
        lines = text.splitlines()
        self.assertIn(SHADOW_LINE, lines)
        # 生产代码还没有这最后一段，直接追加来模拟它以后出现。
        lines.append("成熟度：净值已记 12/60 日（还差 48 天）")
        assert_before(self, lines, "影子：", "执行层：")
        assert_before(self, lines, "执行层：", "成熟度：")


class JobDefsShadowContractTest(unittest.TestCase):
    """契约形状：默认缓存路径、顶层不 import、默认参数。"""

    def test_default_cache_path_constant(self):
        self.assertEqual(job_defs.SHADOW_CACHE_PATH, "data/shadow_report.json")

    def test_shadow_benchmark_is_not_imported_at_module_level(self):
        source = inspect.getsource(job_defs)
        hits = [line for line in source.splitlines()
                if "shadow_benchmark" in line and "import" in line]
        self.assertTrue(hits, "应当有一处惰性 import")
        for line in hits:
            self.assertTrue(line.startswith(" "),
                            f"影子对比模块必须在函数体内惰性 import：{line}")
        self.assertNotIn("shadow_benchmark", job_defs.__dict__)

    def test_signature_defaults(self):
        sig = inspect.signature(job_defs._shadow_line_for_report)
        self.assertEqual(list(sig.parameters), ["days", "cache_hours"])
        for p in sig.parameters.values():
            self.assertEqual(p.kind, p.KEYWORD_ONLY)
        self.assertEqual(sig.parameters["days"].default, 60)
        self.assertEqual(sig.parameters["cache_hours"].default, 6.0)
        self.assertEqual(sig.return_annotation, str)

    def test_report_text_signature_has_shadow_line_last(self):
        sig = inspect.signature(job_defs._daily_report_text)
        # 尾部三个可选旁路参数：体检行 → 影子行 → 抬头成熟度；都必须是空串默认。
        self.assertEqual(list(sig.parameters)[-3:],
                         ["audit_line", "shadow_line", "maturity_line"])
        for name in ("audit_line", "shadow_line", "maturity_line"):
            self.assertEqual(sig.parameters[name].default, "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
