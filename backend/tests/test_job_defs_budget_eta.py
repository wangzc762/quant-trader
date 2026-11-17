# -*- coding: utf-8 -*-
"""日报「深度分析预算」行的 p90 尾段：``｜按最近 p90 ≈ 还能跑 N 次``。

背景：2026-11-17 的日报写着「已用 2,570,600 / 600,000 token（剩余 0）」——
限额 60 万，实际烧到 257 万（4.28×）。原来的预扣按静态 12 万/次算，以为还能
跑 5 次；真实单次 42~57 万。所以「剩余 0」只说明钱花完了，说明不了「今天还剩
几个名额」：预算行还要一句按**最近 p90** 估算的次数，读者才能把「提前停机」
和「额度被谁吃掉」对上账。

本文件全部是纯函数 + mock：不连 Mongo、不发网络。主体用假模块注入，钉死日报
这一侧的契约（尾段文案、拼接位置、缺失/脏值时逐字节回到旧文案），不假设
``deep_budget`` 里 ``runs_left`` / ``reserve_from_history`` 一定存在；最后由
``JobDefsBudgetEtaRealModuleTest`` 拿真 ``runs_left`` 校一次关键字参数对得上
（只桩掉读库那一半，仍然不连库）。跑法：

    .venv\\Scripts\\python.exe -m unittest backend.tests.test_job_defs_budget_eta -v
"""
import sys
import types
import unittest
from unittest import mock

import backend.engine
from backend import job_defs
from backend.engine import deep_budget as real_deep_budget

LIMITS = {"token_limit": 600_000, "call_limit": 0}
SPEND = {"tokens": 2_570_600, "calls": 5, "failed": 0, "unavailable": False}
SEGMENT = "｜按最近 p90 ≈ 还能跑 3 次"
#: 不含本功能时的整行（写死，用来证明空尾段时逐字节没变）。
OLD_LINE = ("深度分析预算：已用 2,570,600 / 600,000 token（剩余 0），"
            "今日 5 次调用　⚠ 接近上限")


def _fake_module(*, runs_left=None, reserve_from_history=None,
                 limits=None, spend=None):
    """一个假的 ``backend.engine.deep_budget``：只实现日报用到的入口。

    ``read_limits`` / ``spend_today`` 返回固定账本；``allow`` 复用真实现
    （口径不该在测试里漂移）；``runs_left`` / ``reserve_from_history`` 由用例
    注入 —— 它们由同一轮的另一处改动提供，这里不假定其存在。
    """
    return types.SimpleNamespace(
        read_limits=lambda: dict(LIMITS if limits is None else limits),
        spend_today=lambda: dict(SPEND if spend is None else spend),
        allow=real_deep_budget.allow,
        runs_left=runs_left,
        reserve_from_history=reserve_from_history,
    )


def _budget(**over) -> dict:
    """一份「已超支」的预算块（默认就是 2026-11-17 的真实数字）。"""
    data = {"limit_tokens": 600_000, "used_tokens": 2_570_600,
            "remaining_tokens": 0, "calls": 5, "allow": False,
            "unavailable": False}
    data.update(over)
    return data


class JobDefsBudgetEtaSegmentTest(unittest.TestCase):
    """``_deep_eta_segment``：只有拿到确定的非负 int 才拼这句话。"""

    def test_missing_module_yields_empty(self):
        # 只 patch ``sys.modules`` 不够：``from backend.engine import deep_budget``
        # 优先读包属性，包属性还指着真模块，函数照样拿得到 runs_left。两边都摘。
        with mock.patch.dict(sys.modules, {"backend.engine.deep_budget": None}), \
                mock.patch.object(backend.engine, "deep_budget", None):
            self.assertEqual(job_defs._deep_eta_segment(LIMITS, SPEND), "")

    def test_module_without_runs_left_yields_empty(self):
        fake = _fake_module(reserve_from_history=lambda: 480_000)
        with mock.patch.object(backend.engine, "deep_budget", fake):
            self.assertEqual(job_defs._deep_eta_segment(LIMITS, SPEND), "")

    def test_module_without_reserve_from_history_yields_empty(self):
        fake = _fake_module(runs_left=lambda **kwargs: 3)
        with mock.patch.object(backend.engine, "deep_budget", fake):
            self.assertEqual(job_defs._deep_eta_segment(LIMITS, SPEND), "")

    def test_non_callable_entry_points_yield_empty(self):
        # 旧版本/被部分替换的模块可能只有同名的数据字段：不能当函数调。
        fake = _fake_module(runs_left=3, reserve_from_history=480_000)
        with mock.patch.object(backend.engine, "deep_budget", fake):
            self.assertEqual(job_defs._deep_eta_segment(LIMITS, SPEND), "")

    def test_runs_left_none_yields_empty(self):
        # None =「历史还不够，算不出来」，日报就不写，而不是写 0 次。
        fake = _fake_module(runs_left=lambda **kwargs: None,
                            reserve_from_history=lambda: 480_000)
        with mock.patch.object(backend.engine, "deep_budget", fake):
            self.assertEqual(job_defs._deep_eta_segment(LIMITS, SPEND), "")

    def test_runs_left_zero_is_still_written(self):
        fake = _fake_module(runs_left=lambda **kwargs: 0,
                            reserve_from_history=lambda: 480_000)
        with mock.patch.object(backend.engine, "deep_budget", fake):
            self.assertEqual(job_defs._deep_eta_segment(LIMITS, SPEND),
                             "｜按最近 p90 ≈ 还能跑 0 次"
                             "（今日深度分析已停止，其余候选只做快速分析）")

    def test_normal_value_renders_full_segment(self):
        fake = _fake_module(runs_left=lambda **kwargs: 3,
                            reserve_from_history=lambda: 480_000)
        with mock.patch.object(backend.engine, "deep_budget", fake):
            self.assertEqual(job_defs._deep_eta_segment(LIMITS, SPEND), SEGMENT)

    def test_runs_left_exception_does_not_bubble(self):
        def boom(**kwargs):
            raise RuntimeError("p90 query down")

        fake = _fake_module(runs_left=boom,
                            reserve_from_history=lambda: 480_000)
        with mock.patch.object(backend.engine, "deep_budget", fake):
            with self.assertLogs("backend.job_defs", level="DEBUG") as logs:
                self.assertEqual(job_defs._deep_eta_segment(LIMITS, SPEND), "")
        # 还是要留一行线索：日报少一句话，得能在日志里查到原因。
        self.assertTrue(any("p90" in line for line in logs.output), logs.output)

    def test_reserve_from_history_exception_does_not_bubble(self):
        def boom():
            raise RuntimeError("token_usage 不可读")

        fake = _fake_module(runs_left=lambda **kwargs: 3,
                            reserve_from_history=boom)
        with mock.patch.object(backend.engine, "deep_budget", fake):
            with self.assertLogs("backend.job_defs", level="DEBUG") as logs:
                self.assertEqual(job_defs._deep_eta_segment(LIMITS, SPEND), "")
        self.assertTrue(any("p90" in line for line in logs.output), logs.output)

    def test_bool_result_is_rejected(self):
        # bool 是 int 的子类：True 不该被写成「还能跑 1 次」。
        fake = _fake_module(runs_left=lambda **kwargs: True,
                            reserve_from_history=lambda: 480_000)
        with mock.patch.object(backend.engine, "deep_budget", fake):
            self.assertEqual(job_defs._deep_eta_segment(LIMITS, SPEND), "")

    def test_negative_result_is_rejected(self):
        fake = _fake_module(runs_left=lambda **kwargs: -1,
                            reserve_from_history=lambda: 480_000)
        with mock.patch.object(backend.engine, "deep_budget", fake):
            self.assertEqual(job_defs._deep_eta_segment(LIMITS, SPEND), "")

    def test_non_int_results_are_rejected(self):
        for value in (3.0, "3", [3]):
            with self.subTest(value=value):
                fake = _fake_module(runs_left=lambda _v=value, **kwargs: _v,
                                    reserve_from_history=lambda: 480_000)
                with mock.patch.object(backend.engine, "deep_budget", fake):
                    self.assertEqual(
                        job_defs._deep_eta_segment(LIMITS, SPEND), "")

    def test_limits_spend_and_history_reserve_are_passed_through(self):
        runs_left = mock.Mock(return_value=3)
        reserve_from_history = mock.Mock(return_value=480_000)
        fake = _fake_module(runs_left=runs_left,
                            reserve_from_history=reserve_from_history)
        with mock.patch.object(backend.engine, "deep_budget", fake):
            job_defs._deep_eta_segment(LIMITS, SPEND)
        # reserve 必须来自 reserve_from_history()：日报不自己估 p90。
        runs_left.assert_called_once_with(limits=LIMITS, spend=SPEND,
                                          reserve=480_000)


class JobDefsBudgetEtaLineTest(unittest.TestCase):
    """``format_deep_budget``：尾段为空时逐字节不变，非空时只加在最末尾。"""

    def test_line_without_segment_is_byte_identical_to_old_text(self):
        expected = OLD_LINE
        self.assertEqual(job_defs.format_deep_budget(_budget()), expected)
        # 显式空串 / 缺键 / None 都是「没有」。
        self.assertEqual(
            job_defs.format_deep_budget(_budget(eta_segment="")), expected)
        self.assertEqual(
            job_defs.format_deep_budget(_budget(eta_segment=None)), expected)

    def test_segment_is_appended_at_the_very_end(self):
        text = job_defs.format_deep_budget(_budget(eta_segment=SEGMENT))
        self.assertEqual(text, OLD_LINE + SEGMENT)
        self.assertTrue(text.endswith(SEGMENT), text)

    def test_segment_follows_the_near_limit_warning(self):
        # 告警仍在原位，p90 尾段排在它之后（整行最末尾），顺序不能反。
        text = job_defs.format_deep_budget(
            _budget(used_tokens=540_000, remaining_tokens=60_000,
                    eta_segment=SEGMENT))
        self.assertTrue(text.endswith("　⚠ 接近上限" + SEGMENT), text)

    def test_unavailable_budget_never_carries_the_segment(self):
        # 账本都读不到，就没有「按最近 p90 还能跑几次」可言。
        text = job_defs.format_deep_budget(
            {"unavailable": True, "reason": "mongo down",
             "eta_segment": SEGMENT})
        self.assertEqual(text, "深度分析预算：暂时不可读（mongo down）")

    def test_non_string_segment_is_ignored(self):
        self.assertEqual(
            job_defs.format_deep_budget(_budget(eta_segment=3)), OLD_LINE)

    def test_other_shapes_also_carry_the_segment(self):
        text = job_defs.format_deep_budget(
            _budget(used_tokens=0, calls=0, remaining_tokens=None,
                    eta_segment=SEGMENT))
        self.assertEqual(
            text,
            "深度分析预算：今日尚未使用（限额 600,000 token）" + SEGMENT)

    def test_pure_function_does_not_touch_deep_budget(self):
        # format_deep_budget 只读 dict，尾段由调用方预先放进 ``eta_segment``。
        fake = _fake_module(runs_left=lambda **kwargs: 3,
                            reserve_from_history=lambda: 480_000)
        with mock.patch.object(backend.engine, "deep_budget", fake):
            self.assertEqual(job_defs.format_deep_budget(_budget()), OLD_LINE)


class JobDefsBudgetEtaReportTest(unittest.TestCase):
    """``_deep_budget_for_report``：取数时就准备好尾段，失败只少一段话。"""

    def test_report_budget_carries_the_segment(self):
        fake = _fake_module(runs_left=lambda **kwargs: 3,
                            reserve_from_history=lambda: 480_000)
        with mock.patch.object(backend.engine, "deep_budget", fake):
            budget = job_defs._deep_budget_for_report()
        self.assertFalse(budget["unavailable"])
        self.assertEqual(budget["eta_segment"], SEGMENT)
        self.assertEqual(job_defs.format_deep_budget(budget), OLD_LINE + SEGMENT)

    def test_report_budget_without_history_keeps_old_line(self):
        fake = _fake_module(runs_left=lambda **kwargs: None,
                            reserve_from_history=lambda: None)
        with mock.patch.object(backend.engine, "deep_budget", fake):
            budget = job_defs._deep_budget_for_report()
        self.assertEqual(budget["eta_segment"], "")
        self.assertEqual(job_defs.format_deep_budget(budget), OLD_LINE)

    def test_report_budget_eta_failure_degrades_to_old_line(self):
        def boom(**kwargs):
            raise RuntimeError("p90 down")

        fake = _fake_module(runs_left=boom,
                            reserve_from_history=lambda: 480_000)
        with mock.patch.object(backend.engine, "deep_budget", fake):
            with self.assertLogs("backend.job_defs", level="DEBUG"):
                budget = job_defs._deep_budget_for_report()
        self.assertFalse(budget["unavailable"])
        self.assertEqual(budget["eta_segment"], "")
        self.assertEqual(job_defs.format_deep_budget(budget), OLD_LINE)

    def test_unavailable_budget_has_no_eta_key(self):
        fake = types.SimpleNamespace(
            read_limits=mock.Mock(side_effect=RuntimeError("mongo down")))
        with mock.patch.object(backend.engine, "deep_budget", fake):
            with self.assertLogs("backend.job_defs", level="WARNING"):
                budget = job_defs._deep_budget_for_report()
        self.assertTrue(budget["unavailable"])
        self.assertNotIn("eta_segment", budget)
        self.assertEqual(job_defs.format_deep_budget(budget),
                         "深度分析预算：暂时不可读（mongo down）")


class JobDefsBudgetEtaRealModuleTest(unittest.TestCase):
    """与 ``backend.engine.deep_budget`` 真实契约的接线（只桩掉读库那一半）。

    前面的用例用假模块钉文案；这一组用**真** ``runs_left`` 钉「参数名/返回
    语义对得上」—— 关键字签名写错时，假模块永远返不出数字，只会静默降级成
    空串，是最难发现的一类坏。``reserve_from_history`` 换成固定值，避免真去
    查 ``token_usage``。
    """

    def setUp(self):
        for name in ("runs_left", "reserve_from_history"):
            if not callable(getattr(real_deep_budget, name, None)):
                self.skipTest(f"deep_budget 尚未提供 {name}")

    def test_over_budget_yields_zero_runs(self):
        with mock.patch.object(real_deep_budget, "reserve_from_history",
                               return_value=480_000) as reserve:
            segment = job_defs._deep_eta_segment(LIMITS, SPEND)
        reserve.assert_called_once_with()
        # 60 万限额已用 257 万 → 0 次（不是负数，也不是空串），并补一句
        # 「今天已经停了、剩下只做快速分析」，否则 0 次会被读成「还能跑」。
        self.assertEqual(segment, "｜按最近 p90 ≈ 还能跑 0 次"
                                 "（今日深度分析已停止，其余候选只做快速分析）")

    def test_remaining_budget_is_floored_by_the_real_runs_left(self):
        spend = {"tokens": 100_000, "calls": 1, "failed": 0, "unavailable": False}
        with mock.patch.object(real_deep_budget, "reserve_from_history",
                               return_value=111_000):
            segment = job_defs._deep_eta_segment(LIMITS, spend)
        # (600,000 - 100,000) // 111,000 = 4（「还能跑满几次」，向下取整）
        self.assertEqual(segment, "｜按最近 p90 ≈ 还能跑 4 次")


if __name__ == "__main__":
    unittest.main()
