"""``_apply_deep_skip_gate`` 的接线测试：护栏靠「传参」活着，不靠判定逻辑。

``_deep_skip_all_candidates`` 自己的判定（开关、档位、预算、有持仓不跳过）已经由
``test_scheduler_deep_gate.py`` 覆盖。这里只测**接线**：调用点有没有把
``position_codes`` / ``total_assets`` 原样送到底层、``skip`` 有没有原样返回、
``state`` 的两个键有没有按约定写入。

单独钉住它的原因：「有持仓时永不跳过深度分析」这条护栏，完全依赖调用点把
``position_codes`` 传下去。谁把那行改成不传，护栏就静默失效（深度分析在持仓日照跑
不了、卖出建议没了来源），而既有测试仍然全绿、日志里也看不出异常 —— 这正是那种
「只能靠断言 kwargs」才抓得住的回归。
"""

import inspect
import unittest
from unittest import mock

from backend import scheduler


class DeepSkipGateWiringTest(unittest.TestCase):
    """透传：底层被 mock，只断言参数、返回值、调用次数。"""

    CFG = {"analysis": {"deep_skip_when_no_executable": True}}
    CANDIDATES = {"600000": {"price": 7.0, "instrument_type": "stock"}}

    def _patch(self, skip=False, reason=""):
        return mock.patch.object(scheduler, "_deep_skip_all_candidates",
                                 return_value=(skip, reason))

    def test_position_codes_and_total_assets_are_passed_through(self):
        with self._patch() as gate:
            scheduler._apply_deep_skip_gate(
                self.CFG, self.CANDIDATES, ["600000"], "real",
                total_assets=5600.0, position_codes={"600000"}, state={})
        gate.assert_called_once()
        self.assertEqual(gate.call_args.args,
                         (self.CFG, self.CANDIDATES, ["600000"], "real"))
        kwargs = gate.call_args.kwargs
        self.assertEqual(kwargs["position_codes"], {"600000"})
        self.assertEqual(kwargs["total_assets"], 5600.0)

    def test_omitted_assets_are_forwarded_as_none(self):
        """没传就显式传 None：底层据此自己去取 sim 总资产，语义不变。"""
        with self._patch() as gate:
            scheduler._apply_deep_skip_gate(self.CFG, self.CANDIDATES, ["600000"], "sim")
        kwargs = gate.call_args.kwargs
        self.assertIn("total_assets", kwargs)
        self.assertIsNone(kwargs["total_assets"])
        self.assertIn("position_codes", kwargs)
        self.assertIsNone(kwargs["position_codes"])

    def test_skip_value_is_returned_as_is(self):
        for skip, reason in ((False, ""), (True, "候选全部被大盘闸门拦下")):
            with self.subTest(skip=skip), self._patch(skip, reason):
                self.assertIs(
                    scheduler._apply_deep_skip_gate(
                        self.CFG, self.CANDIDATES, ["600000"], "real",
                        total_assets=5600.0, position_codes=set(), state={}),
                    skip)


class DeepSkipGateStateRecordingTest(unittest.TestCase):
    """记账：``state`` 是 dict 才写，两个键一起写，值来自底层返回。"""

    CFG = {"analysis": {"deep_skip_when_no_executable": True}}
    CANDIDATES = {"600000": {"price": 7.0, "instrument_type": "stock"}}

    def _patch(self, skip, reason):
        return mock.patch.object(scheduler, "_deep_skip_all_candidates",
                                 return_value=(skip, reason))

    def test_state_dict_records_both_keys_for_both_verdicts(self):
        for skip, reason in ((False, ""), (True, "候选全部被大盘闸门拦下")):
            state = {"spend": {}, "reserved": 0}
            with self.subTest(skip=skip), self._patch(skip, reason):
                scheduler._apply_deep_skip_gate(
                    self.CFG, self.CANDIDATES, ["600000"], "real",
                    total_assets=5600.0, position_codes=set(), state=state)
            self.assertIs(state["skip_deep"], skip)
            self.assertEqual(state["skip_reason"], reason)
            # 只增两个键，不覆盖调用方原有的预算状态。
            self.assertEqual(state["spend"], {})
            self.assertEqual(state["reserved"], 0)

    def test_none_state_is_tolerated(self):
        with self._patch(True, "全部拦下"):
            self.assertIs(
                scheduler._apply_deep_skip_gate(
                    self.CFG, self.CANDIDATES, ["600000"], "real",
                    total_assets=5600.0, position_codes=set(), state=None),
                True)

    def test_non_dict_state_is_tolerated_and_untouched(self):
        for state in ([], (), "state", 42, object()):
            with self.subTest(state=type(state).__name__), self._patch(True, "全部拦下"):
                self.assertIs(
                    scheduler._apply_deep_skip_gate(
                        self.CFG, self.CANDIDATES, ["600000"], "real",
                        total_assets=5600.0, position_codes=set(), state=state),
                    True)
                if isinstance(state, list):
                    self.assertEqual(state, [])


class DeepSkipGateHoldingsGuardWiringTest(unittest.TestCase):
    """反向用例：有持仓时 ``position_codes`` 绝不能在接线处被丢掉。"""

    CFG = {"analysis": {"deep_skip_when_no_executable": True}}
    CANDIDATES = {"600000": {"price": 7.0, "instrument_type": "stock"}}

    def test_position_codes_survive_unchanged(self):
        with mock.patch.object(scheduler, "_deep_skip_all_candidates",
                               return_value=(False, "")) as gate:
            scheduler._apply_deep_skip_gate(
                self.CFG, self.CANDIDATES, ["600000"], "real",
                total_assets=5600.0, position_codes={"600000"}, state={})
        received = gate.call_args.kwargs["position_codes"]
        self.assertEqual(received, {"600000"})
        self.assertIsNotNone(received)
        self.assertTrue(received)   # 空集合会让底层误判成「真空仓」而放行跳过

    def test_holding_guard_still_holds_through_the_wrapper(self):
        """不 mock 底层：真实护栏必须穿过这层接线仍然有效。"""
        cfg = {"analysis": {"deep_skip_when_no_executable": True},
               "risk": {"max_position_pct": 0.2}}
        skip = scheduler._apply_deep_skip_gate(
            cfg, self.CANDIDATES, ["600000"], "real",
            total_assets=5600.0, position_codes={"600000"}, state={})
        self.assertFalse(skip)


class DeepSkipGateCallSiteTest(unittest.TestCase):
    """调用点：``_run_pre_market_impl`` 必须把 ``position_codes`` 交给接线函数。

    只测接线函数本身仍挡不住「调用点漏传」—— 而那正是这条护栏最初失守的方式：
    函数签名有默认参数，调用点少传一个关键字，测试全绿、日志无异常。所以这里直接
    读源码（``test_real_holdings_guard`` 等已有 ``inspect.getsource`` 先例），钉住
    调用点确实走接线函数、并且把持仓代码和状态字典都传了进去。
    """

    def test_call_site_passes_position_codes_and_state(self):
        src = inspect.getsource(scheduler._run_pre_market_impl)
        self.assertIn("_apply_deep_skip_gate(", src)
        call = src[src.index("_apply_deep_skip_gate("):]
        call = call[:call.index(")")]
        self.assertIn("position_codes=position_codes", call)
        self.assertIn("state=deep_state", call)
        self.assertIn("total_assets=gate_assets", call)

    def test_call_site_does_not_bypass_the_wrapper(self):
        src = inspect.getsource(scheduler._run_pre_market_impl)
        self.assertNotIn("_deep_skip_all_candidates(", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
