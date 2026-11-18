"""深度分析的两个「账」：预留值怎么算、批内怎么刷新，以及「今天该不该跑」。

第 31 轮实测：一次深度分析 p50 295k / p90 565k token，而代码里预留写死 120k、
批内只信内存预扣 —— 5 只「恰好 600k 不超线」实际烧了 2.57M（限额 4.28 倍），
下一批读库剩 0 直接停机。这里覆盖三条修复：

1. ``_resolve_deep_reserve``：默认 ``max(兜底, 最近 p90)`` 再夹到日限额，
   显式配置优先且不被夹；
2. ``_refresh_deep_spend_if_stale``：批内到期重读，且把「已预扣未落库」加回去；
3. ``_deep_skip_all_candidates`` / ``_want_deep_analysis``：当天没有可执行标的时
   整批降级（默认关，开关打开才生效）。
"""

import unittest
from unittest import mock

import backend
from backend import scheduler
from backend.engine import deep_budget


class ResolveDeepReserveTest(unittest.TestCase):
    """预留值：显式 > static > adaptive(p90) > 兜底。"""

    def test_explicit_config_wins(self):
        cfg = {"deep_token_reserve": "700000", "deep_reserve_mode": "adaptive"}
        with mock.patch.object(deep_budget, "reserve_from_history",
                               return_value=900000):
            self.assertEqual(scheduler._resolve_deep_reserve(cfg, {}), 700000)

    def test_explicit_zero_is_respected(self):
        self.assertEqual(scheduler._resolve_deep_reserve({"deep_token_reserve": 0}, {}), 0)

    def test_bad_explicit_falls_through_to_adaptive(self):
        cfg = {"deep_token_reserve": "abc"}
        with mock.patch.object(deep_budget, "reserve_from_history",
                               return_value=500000):
            self.assertEqual(scheduler._resolve_deep_reserve(cfg, {}, default=120000), 500000)

    def test_static_mode_keeps_old_floor(self):
        cfg = {"deep_reserve_mode": "Static"}
        with mock.patch.object(deep_budget, "reserve_from_history",
                               return_value=500000) as patched:
            self.assertEqual(scheduler._resolve_deep_reserve(cfg, {}, default=120000), 120000)
        patched.assert_not_called()

    def test_adaptive_uses_history_p90(self):
        with mock.patch.object(deep_budget, "reserve_from_history",
                               return_value=565000):
            self.assertEqual(scheduler._resolve_deep_reserve({}, {}, default=120000), 565000)

    def test_adaptive_never_goes_below_floor(self):
        with mock.patch.object(deep_budget, "reserve_from_history", return_value=1000):
            self.assertEqual(scheduler._resolve_deep_reserve({}, {}, default=120000), 120000)

    def test_history_failure_falls_back_to_floor(self):
        with mock.patch.object(deep_budget, "reserve_from_history",
                               side_effect=RuntimeError("mongo down")):
            self.assertEqual(scheduler._resolve_deep_reserve({}, {}, default=120000), 120000)

    def test_module_missing_falls_back_to_floor(self):
        # 只 patch sys.modules 不够：`from backend.engine import deep_budget`
        # 先看包属性，所以要把包属性一起换掉。
        broken = mock.MagicMock()
        del broken.reserve_from_history
        with mock.patch.object(backend.engine, "deep_budget", broken, create=True):
            self.assertEqual(scheduler._resolve_deep_reserve({}, {}, default=120000), 120000)

    # ── 日限额当 ceiling：生产上是 p90=629411 / 限额=600000 ─────────────
    def test_adaptive_clamps_p90_to_token_limit(self):
        """629411 > 600000 时不夹会恒被拦（0 + need > limit），夹到限额才放行一次。"""
        with mock.patch.object(deep_budget, "reserve_from_history",
                               return_value=629411) as patched:
            self.assertEqual(
                scheduler._resolve_deep_reserve({}, {"token_limit": 600000}),
                600000)
        patched.assert_called_once_with(floor=120000, ceiling=600000)

    def test_zero_token_limit_does_not_clamp(self):
        """token_limit=0 的语义是「不限」，ceiling 必须失效。"""
        with mock.patch.object(deep_budget, "reserve_from_history",
                               return_value=629411) as patched:
            self.assertEqual(
                scheduler._resolve_deep_reserve({}, {"token_limit": 0}),
                629411)
        patched.assert_called_once_with(floor=120000, ceiling=None)

    def test_missing_or_dirty_token_limit_does_not_clamp(self):
        for limits in ({}, {"token_limit": None}, {"token_limit": "abc"}):
            with self.subTest(limits=limits):
                with mock.patch.object(deep_budget, "reserve_from_history",
                                       return_value=629411) as patched:
                    self.assertEqual(
                        scheduler._resolve_deep_reserve({}, limits, default=120000),
                        629411)
                patched.assert_called_once_with(floor=120000, ceiling=None)

    def test_ceiling_below_floor_wins(self):
        """限额比兜底值还小时，预留必须跟限额（否则一天一次也跑不了）。"""
        with mock.patch.object(deep_budget, "reserve_from_history",
                               return_value=629411):
            self.assertEqual(
                scheduler._resolve_deep_reserve({}, {"token_limit": 50000},
                                                default=120000),
                50000)

    def test_explicit_reserve_is_not_clamped(self):
        with mock.patch.object(deep_budget, "reserve_from_history",
                               return_value=629411):
            self.assertEqual(
                scheduler._resolve_deep_reserve(
                    {"deep_token_reserve": 200000}, {"token_limit": 600000}),
                200000)

    def test_explicit_reserve_may_exceed_limit_to_disable_deep(self):
        """显式配得比限额还高 = 故意关掉深析；夹持不能把用户的意思改掉。"""
        with mock.patch.object(deep_budget, "reserve_from_history",
                               return_value=629411):
            self.assertEqual(
                scheduler._resolve_deep_reserve(
                    {"deep_token_reserve": 900000}, {"token_limit": 600000}),
                900000)

    def test_static_mode_is_not_clamped(self):
        """static 分支口径不变：就是兜底常量，不读历史也不夹限额。"""
        with mock.patch.object(deep_budget, "reserve_from_history",
                               return_value=629411) as patched:
            self.assertEqual(
                scheduler._resolve_deep_reserve(
                    {"deep_reserve_mode": "static"}, {"token_limit": 50000},
                    default=120000),
                120000)
        patched.assert_not_called()


class ReserveSlotBoundaryTest(unittest.TestCase):
    """闸门边界：恰好用满额度的那一次必须放行，多 1 token 就拒。

    预留夹到日限额之后，生产上第一次深析落在 ``used=0, need=limit`` 这个
    等号上；闸门若写成 ``>=`` 就会把这一天唯一的一次也拦掉（就是「永久 0 次」
    那个 bug 的另一种写法）。
    """

    LIMITS = {"token_limit": 600000, "call_limit": 0}

    def test_exact_fit_at_limit_is_allowed(self):
        spend = {"tokens": 0, "calls": 0}
        verdict = scheduler._reserve_deep_slot(self.LIMITS, spend, 600000)
        self.assertIs(verdict["allow"], True)
        # 放行即预扣：额度顶到 limit，下一次判定由 allow() 的 used >= limit 拦。
        self.assertEqual(spend["tokens"], 600000)
        self.assertEqual(spend["calls"], 1)

    def test_one_token_over_limit_denies(self):
        spend = {"tokens": 1, "calls": 0}
        verdict = scheduler._reserve_deep_slot(self.LIMITS, spend, 600000)
        self.assertIs(verdict["allow"], False)
        self.assertEqual(verdict["reason"], "insufficient_headroom")
        self.assertEqual(verdict["tokens_left"], 599999)
        # 拒绝时不预扣。
        self.assertEqual(spend["tokens"], 1)
        self.assertEqual(spend["calls"], 0)


class RefreshDeepSpendTest(unittest.TestCase):
    """批内重读：未到期不动、到期重读、读不到账保持原值。"""

    def test_not_due_returns_false_without_reading(self):
        state = {"spend": {"tokens": 100}, "reserved": 0, "at": 1000.0}
        with mock.patch.object(scheduler, "_deep_spend_today") as reader:
            self.assertFalse(scheduler._refresh_deep_spend_if_stale(state, now=1030.0))
        reader.assert_not_called()
        self.assertEqual(state["spend"]["tokens"], 100)

    def test_due_reads_and_adds_in_flight(self):
        state = {"spend": {"tokens": 0}, "reserved": 565000, "at": 0.0}
        with mock.patch.object(scheduler, "_deep_spend_today",
                               return_value={"tokens": 100000, "calls": 1}):
            self.assertTrue(scheduler._refresh_deep_spend_if_stale(state, now=100.0))
        # 库里 100k（上一次跑完落库的）+ 内存里已预扣但未落库的 565k
        self.assertEqual(state["spend"]["tokens"], 665000)
        self.assertEqual(state["reserved"], 0)
        self.assertEqual(state["at"], 100.0)

    def test_unavailable_keeps_state(self):
        state = {"spend": {"tokens": 7}, "reserved": 3, "at": 0.0}
        with mock.patch.object(scheduler, "_deep_spend_today",
                               return_value={"tokens": 0, "unavailable": True}):
            self.assertFalse(scheduler._refresh_deep_spend_if_stale(state, now=100.0))
        self.assertEqual(state["spend"]["tokens"], 7)
        self.assertEqual(state["reserved"], 3)
        self.assertEqual(state["at"], 0.0)

    def test_dirty_timestamps_are_treated_as_due(self):
        state = {"spend": {"tokens": 0}, "reserved": 0, "at": "oops"}
        with mock.patch.object(scheduler, "_deep_spend_today",
                               return_value={"tokens": 5}):
            self.assertTrue(scheduler._refresh_deep_spend_if_stale(state, now=1.0))


class WantDeepAnalysisTest(unittest.TestCase):
    """三个开关的组合（纯函数）。"""

    def test_default_is_deep(self):
        self.assertTrue(scheduler._want_deep_analysis(
            fast=False, skip_deep_today=False, holdings_fast=False, is_holding=False))

    def test_fast_mode_never_deep(self):
        self.assertFalse(scheduler._want_deep_analysis(
            fast=True, skip_deep_today=False, holdings_fast=False, is_holding=True))

    def test_skip_today_downgrades_everything(self):
        self.assertFalse(scheduler._want_deep_analysis(
            fast=False, skip_deep_today=True, holdings_fast=False, is_holding=False))

    def test_holding_downgraded_only_when_holdings_fast(self):
        self.assertFalse(scheduler._want_deep_analysis(
            fast=False, skip_deep_today=False, holdings_fast=True, is_holding=True))
        self.assertTrue(scheduler._want_deep_analysis(
            fast=False, skip_deep_today=False, holdings_fast=True, is_holding=False))


class DeepSkipAllCandidatesTest(unittest.TestCase):
    """闸门：默认关；打开后要有档位、预算、候选价才判定。"""

    CANDIDATES = {
        "600000": {"price": 7.0, "instrument_type": "stock"},
        "510300": {"price": 3.9, "instrument_type": "etf_broad"},
    }

    def _cfg(self, on=True):
        return {"analysis": {"deep_skip_when_no_executable": on},
                "risk": {"max_position_pct": 0.2}}

    def test_switch_off_never_skips(self):
        with mock.patch.object(scheduler, "_deep_skip_all_candidates",
                               wraps=scheduler._deep_skip_all_candidates):
            skip, reason = scheduler._deep_skip_all_candidates(
                self._cfg(on=False), self.CANDIDATES, ["600000"], "sim", total_assets=5600)
        self.assertFalse(skip)
        self.assertEqual(reason, "")

    def test_skips_when_regime_blocks_everything(self):
        regime = {"allow_buy": False, "allow_buy_broad": False}
        fake_gate = mock.MagicMock()
        fake_gate.should_skip_deep.return_value = {
            "skip": True, "reason": "候选全部被大盘闸门拦下", "executable": 0}
        fake_regime = mock.MagicMock()
        fake_regime.get_regime.return_value = regime
        fake_screener = mock.MagicMock()
        fake_screener._classify_etf.return_value = "etf_broad"
        with mock.patch.object(backend.engine, "deep_gate", fake_gate, create=True), \
             mock.patch.object(backend.engine, "market_regime", fake_regime, create=True), \
             mock.patch.object(backend.engine, "screener", fake_screener, create=True):
            skip, reason = scheduler._deep_skip_all_candidates(
                self._cfg(), self.CANDIDATES, ["600000", "510300"], "sim",
                total_assets=5600)
        self.assertTrue(skip)
        self.assertIn("闸门", reason)
        items = fake_gate.should_skip_deep.call_args.args[0]
        self.assertEqual([i["code"] for i in items], ["600000", "510300"])
        self.assertAlmostEqual(fake_gate.should_skip_deep.call_args.kwargs["budget"], 1120.0)

    def test_does_not_skip_when_something_is_executable(self):
        fake_gate = mock.MagicMock()
        fake_gate.should_skip_deep.return_value = {
            "skip": False, "reason": "", "executable": 1}
        fake_regime = mock.MagicMock()
        fake_regime.get_regime.return_value = {"allow_buy": True}
        fake_screener = mock.MagicMock()
        fake_screener._classify_etf.return_value = "etf_broad"
        with mock.patch.object(backend.engine, "deep_gate", fake_gate, create=True), \
             mock.patch.object(backend.engine, "market_regime", fake_regime, create=True), \
             mock.patch.object(backend.engine, "screener", fake_screener, create=True):
            skip, reason = scheduler._deep_skip_all_candidates(
                self._cfg(), self.CANDIDATES, ["600000"], "sim", total_assets=5600)
        self.assertFalse(skip)
        self.assertEqual(reason, "")

    def test_missing_assets_never_skips(self):
        skip, reason = scheduler._deep_skip_all_candidates(
            self._cfg(), self.CANDIDATES, ["600000"], "real", total_assets=None)
        self.assertFalse(skip)
        self.assertEqual(reason, "")

    def test_zero_budget_never_skips(self):
        cfg = {"analysis": {"deep_skip_when_no_executable": True},
               "risk": {"max_position_pct": 0}}
        skip, _ = scheduler._deep_skip_all_candidates(
            cfg, self.CANDIDATES, ["600000"], "sim", total_assets=5600)
        self.assertFalse(skip)

    def test_holdings_never_skip_even_when_nothing_is_executable(self):
        """有持仓时永不跳过：跳过的是卖出建议的唯一来源（第 37 轮 analyze 的护栏）。"""
        regime = {"allow_buy": False, "allow_buy_broad": False}
        fake_gate = mock.MagicMock()
        fake_gate.should_skip_deep.return_value = {"skip": True, "reason": "全部拦下"}
        fake_regime = mock.MagicMock()
        fake_regime.get_regime.return_value = regime
        fake_screener = mock.MagicMock()
        fake_screener._classify_etf.return_value = "etf_broad"
        with mock.patch.object(backend.engine, "deep_gate", fake_gate, create=True), \
             mock.patch.object(backend.engine, "market_regime", fake_regime, create=True), \
             mock.patch.object(backend.engine, "screener", fake_screener, create=True):
            skip, reason = scheduler._deep_skip_all_candidates(
                self._cfg(), self.CANDIDATES, ["600000"], "real",
                total_assets=5600, position_codes={"600000"})
        self.assertFalse(skip)
        self.assertEqual(reason, "")
        # 护栏先于判定器：连档位都不该读。
        fake_gate.should_skip_deep.assert_not_called()
        fake_regime.get_regime.assert_not_called()

    def test_empty_position_codes_do_not_block_the_skip(self):
        fake_gate = mock.MagicMock()
        fake_gate.should_skip_deep.return_value = {"skip": True, "reason": "候选全部拦下"}
        fake_regime = mock.MagicMock()
        fake_regime.get_regime.return_value = {"allow_buy": False}
        fake_screener = mock.MagicMock()
        fake_screener._classify_etf.return_value = "etf_broad"
        with mock.patch.object(backend.engine, "deep_gate", fake_gate, create=True), \
             mock.patch.object(backend.engine, "market_regime", fake_regime, create=True), \
             mock.patch.object(backend.engine, "screener", fake_screener, create=True):
            for empty in (None, set(), {"", None}):
                with self.subTest(empty=empty):
                    skip, _ = scheduler._deep_skip_all_candidates(
                        self._cfg(), self.CANDIDATES, ["600000"], "real",
                        total_assets=5600, position_codes=empty)
                    self.assertTrue(skip)

    def test_holdings_guard_beats_switch_off(self):
        """护栏与开关无关：开关关着也返回 (False, "")，且不读库。"""
        skip, reason = scheduler._deep_skip_all_candidates(
            self._cfg(on=False), self.CANDIDATES, ["600000"], "real",
            total_assets=5600, position_codes={"600000"})
        self.assertFalse(skip)
        self.assertEqual(reason, "")

    def test_gate_exception_never_skips(self):
        fake_gate = mock.MagicMock()
        fake_gate.should_skip_deep.side_effect = RuntimeError("boom")
        fake_regime = mock.MagicMock()
        fake_regime.get_regime.return_value = {}
        fake_screener = mock.MagicMock()
        with mock.patch.object(backend.engine, "deep_gate", fake_gate, create=True), \
             mock.patch.object(backend.engine, "market_regime", fake_regime, create=True), \
             mock.patch.object(backend.engine, "screener", fake_screener, create=True):
            skip, reason = scheduler._deep_skip_all_candidates(
                self._cfg(), self.CANDIDATES, ["600000"], "sim", total_assets=5600)
        self.assertFalse(skip)
        self.assertEqual(reason, "")

    def test_missing_candidate_price_passed_through_as_none(self):
        fake_gate = mock.MagicMock()
        fake_gate.should_skip_deep.return_value = {"skip": False, "reason": "", "executable": 0}
        fake_regime = mock.MagicMock()
        fake_regime.get_regime.return_value = {}
        fake_screener = mock.MagicMock()
        fake_screener._classify_etf.return_value = "stock"
        with mock.patch.object(backend.engine, "deep_gate", fake_gate, create=True), \
             mock.patch.object(backend.engine, "market_regime", fake_regime, create=True), \
             mock.patch.object(backend.engine, "screener", fake_screener, create=True):
            scheduler._deep_skip_all_candidates(
                self._cfg(), {}, ["600000"], "sim", total_assets=5600)
        items = fake_gate.should_skip_deep.call_args.args[0]
        self.assertIsNone(items[0]["price"])
        self.assertIsNone(items[0]["instrument_type"])


class SimTotalAssetsTest(unittest.TestCase):
    def test_sums_cash_and_positions(self):
        account = {"cash": 5000.0}
        positions = [{"current_price": 10.0, "quantity": 100},
                     {"avg_cost": 4.0, "quantity": 200},
                     {"current_price": None, "avg_cost": None, "quantity": 300}]
        with mock.patch("backend.storage.get_account", return_value=account), \
             mock.patch("backend.storage.list_positions", return_value=positions):
            self.assertAlmostEqual(scheduler._sim_total_assets(), 5000.0 + 1000.0 + 800.0)

    def test_failure_returns_none(self):
        with mock.patch("backend.storage.get_account", side_effect=RuntimeError("db")):
            self.assertIsNone(scheduler._sim_total_assets())


if __name__ == "__main__":
    unittest.main()
