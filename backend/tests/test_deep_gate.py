"""deep_gate 的判定口径与纯度（纯 mock，不连 Mongo/网络）。

钉住五件事：
1. ``lot_cost``：非法价格一律 None，合法价格按分四舍五入；
2. ``regime_allows``：空/未知档位放行、防御档只放行宽基/策略 ETF；缺
   ``instrument_type`` 时走注入的 ``classify``，分类器异常按非 ETF 处理；
3. ``executable_candidates``：买得起（含等号）、未知价、去重保序与各计数；
4. ``should_skip_deep``：五种 reason 分支，以及「有可执行就不跳过」；
5. 纯度：跑完全部函数不碰 ``backend.db.get_db`` / ``bar_store``，模块无状态。
"""

import re
import unittest
from pathlib import Path
from unittest import mock

from backend import db as backend_db
from backend.engine import bar_store, deep_gate

ATTACK = {
    "regime": "进攻", "allow_buy": True, "allow_buy_broad": False,
    "position_scale": 1.0, "reason": "站上均线",
}
DEFENSE = {
    "regime": "防御", "allow_buy": False, "allow_buy_broad": True,
    "position_scale": 0.5, "reason": "跌破 MA20/MA60",
}
DEFENSE_HARD = {
    "regime": "防御", "allow_buy": False, "allow_buy_broad": False,
    "position_scale": 0.0, "reason": "市场宽度极差",
}
BUDGET = 1178.6          # 5893 元总资产 × 0.20，生产账户的单笔预算


def _cand(code, price, instrument_type=None):
    item = {"code": code, "price": price}
    if instrument_type is not None:
        item["instrument_type"] = instrument_type
    return item


class DeepGateLotCostTest(unittest.TestCase):
    def test_ten_yuan_price_costs_one_thousand(self):
        self.assertEqual(deep_gate.lot_cost(10.0), 1000.0)
        self.assertEqual(deep_gate.lot_cost(10), 1000.0)

    def test_non_positive_price_is_none(self):
        for bad in (0, 0.0, -1, -0.01, -5.5):
            with self.subTest(price=bad):
                self.assertIsNone(deep_gate.lot_cost(bad))

    def test_non_numeric_price_is_none(self):
        for bad in (None, "", "10.0", [], {}, True, False):
            with self.subTest(price=bad):
                self.assertIsNone(deep_gate.lot_cost(bad))

    def test_nan_and_infinite_price_is_none(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(price=bad):
                self.assertIsNone(deep_gate.lot_cost(bad))

    def test_rounds_lot_cost_to_two_decimals(self):
        self.assertEqual(deep_gate.lot_cost(3.333), 333.3)
        self.assertEqual(deep_gate.lot_cost(11.786), 1178.6)
        self.assertEqual(deep_gate.lot_cost(0.005), 0.5)

    def test_custom_lot_size(self):
        self.assertEqual(deep_gate.lot_cost(10.0, 200), 2000.0)
        self.assertEqual(deep_gate.lot_cost(10.0, 1), 10.0)

    def test_invalid_lot_size_falls_back_to_default(self):
        for bad in (0, -5, None, "x", float("nan")):
            with self.subTest(lot_size=bad):
                self.assertEqual(deep_gate.lot_cost(10.0, bad), 1000.0)


class DeepGateRegimeAllowsTest(unittest.TestCase):
    def test_empty_or_non_dict_regime_allows(self):
        for regime in (None, {}, [], "防御", 0):
            with self.subTest(regime=regime):
                self.assertTrue(
                    deep_gate.regime_allows("600519", "stock", regime))

    def test_missing_allow_buy_is_treated_as_unknown_and_allows(self):
        # 与 risk._check_market_regime 的 r.get("allow_buy", True) 同口径：
        # 旧快照没有这个键 = 判不了，不该变成交易禁令。
        self.assertTrue(
            deep_gate.regime_allows("600519", "stock", {"regime": "未知"}))

    def test_allow_buy_true_allows_everything(self):
        classify = mock.Mock(return_value="stock")
        for itype in ("etf_broad", "etf_strategy", "etf_sector", "stock", None):
            with self.subTest(instrument_type=itype):
                self.assertTrue(
                    deep_gate.regime_allows("600519", itype, ATTACK,
                                            classify=classify))
        classify.assert_not_called()

    def test_defense_without_broad_exception_blocks_broad_etf(self):
        self.assertFalse(
            deep_gate.regime_allows("510300", "etf_broad", DEFENSE_HARD))
        self.assertFalse(
            deep_gate.regime_allows("510880", "etf_strategy", DEFENSE_HARD))

    def test_defense_broad_allows_broad_and_strategy_etf(self):
        self.assertTrue(
            deep_gate.regime_allows("510300", "etf_broad", DEFENSE))
        self.assertTrue(
            deep_gate.regime_allows("510880", "etf_strategy", DEFENSE))
        self.assertTrue(
            deep_gate.regime_allows("510300", " etf_broad ", DEFENSE))

    def test_defense_broad_blocks_sector_stock_and_unknown(self):
        for itype in ("etf_sector", "stock", "bond_convert", "unknown", None):
            with self.subTest(instrument_type=itype):
                self.assertFalse(
                    deep_gate.regime_allows("512010", itype, DEFENSE))

    def test_missing_instrument_type_uses_injected_classify(self):
        classify = mock.Mock(return_value="etf_strategy")
        self.assertTrue(
            deep_gate.regime_allows("510880", None, DEFENSE, classify=classify))
        classify.assert_called_once_with("510880")

        blocked = mock.Mock(return_value="etf_sector")
        self.assertFalse(
            deep_gate.regime_allows("512010", None, DEFENSE, classify=blocked))
        blocked.assert_called_once_with("512010")

    def test_blank_instrument_type_uses_injected_classify(self):
        self.assertTrue(deep_gate.regime_allows(
            "510300", "  ", DEFENSE, classify=lambda code: "etf_broad"))

    def test_classify_exception_is_treated_as_non_etf(self):
        def boom(_code):
            raise RuntimeError("分类器炸了")

        self.assertFalse(
            deep_gate.regime_allows("510300", None, DEFENSE, classify=boom))
        self.assertFalse(
            deep_gate.regime_allows("510300", None, DEFENSE,
                                    classify=lambda code: None))

    def test_no_classifier_means_no_inference(self):
        # 不注入就不猜：缺类型 = 不是宽基/策略 ETF，防御档不放行。
        self.assertFalse(
            deep_gate.regime_allows("510300", None, DEFENSE, classify=None))


class DeepGateExecutableTest(unittest.TestCase):
    def test_attack_regime_all_affordable_are_executable(self):
        result = deep_gate.executable_candidates(
            [_cand("A", 10.0), _cand("B", 11.79)], budget=1179.0,
            regime=ATTACK)
        self.assertEqual(result["executable"], ["A", "B"])
        self.assertEqual(result["priced"], 2)
        self.assertEqual(result["blocked_by_regime"], 0)
        self.assertEqual(result["unaffordable"], 0)
        self.assertEqual(result["unknown_price"], 0)

    def test_budget_boundary_equal_is_affordable(self):
        result = deep_gate.executable_candidates(
            [_cand("AT", 11.786), _cand("OVER", 11.787)],
            budget=BUDGET, regime=ATTACK)
        self.assertEqual(result["executable"], ["AT"],
                         "一手成本恰好等于预算必须算买得起")
        self.assertEqual(result["unaffordable"], 1)
        self.assertEqual(result["priced"], 2)

    def test_one_cent_over_budget_is_unaffordable(self):
        result = deep_gate.executable_candidates(
            [_cand("A", 10.0)], budget=999.99, regime=ATTACK)
        self.assertEqual(result["executable"], [])
        self.assertEqual(result["unaffordable"], 1)
        self.assertEqual(result["blocked_by_regime"], 0)

    def test_unknown_prices_are_counted_separately(self):
        candidates = [
            _cand("A", None), {"code": "B"}, _cand("C", 0),
            _cand("D", -1.5), _cand("E", "10"), _cand("F", True),
            _cand("G", float("nan")),
        ]
        result = deep_gate.executable_candidates(
            candidates, budget=1000.0, regime=ATTACK)
        self.assertEqual(result["executable"], [])
        self.assertEqual(result["unknown_price"], 7)
        self.assertEqual(result["priced"], 0)
        self.assertEqual(result["unaffordable"], 0)
        self.assertEqual(result["blocked_by_regime"], 0)

    def test_each_bucket_counted_once(self):
        result = deep_gate.executable_candidates(
            [
                _cand("OK", 10.0, "etf_broad"),
                _cand("BROAD", 10.0, "etf_broad"),
                _cand("STOCK", 10.0, "stock"),
                _cand("SECTOR", 10.0, "etf_sector"),
                _cand("POOR", 50.0, "etf_broad"),
                _cand("NOPRICE", None),
            ],
            budget=BUDGET, regime=DEFENSE)
        self.assertEqual(result, {
            "executable": ["OK", "BROAD"],
            "blocked_by_regime": 2,
            "unaffordable": 1,
            "priced": 5,
            "unknown_price": 1,
        })

    def test_defense_allows_broad_etf_but_blocks_stock(self):
        result = deep_gate.executable_candidates(
            [_cand("BROAD", 10.0, "etf_broad"),
             _cand("STRAT", 10.0, "etf_strategy"),
             _cand("STOCK", 10.0, "stock"),
             _cand("SECTOR", 10.0, "etf_sector")],
            budget=BUDGET, regime=DEFENSE)
        self.assertEqual(result["executable"], ["BROAD", "STRAT"])
        self.assertEqual(result["blocked_by_regime"], 2)
        self.assertEqual(result["priced"], 4)

    def test_dedupes_codes_preserving_order_and_case(self):
        result = deep_gate.executable_candidates(
            [
                _cand("sh600000", 10.0),
                _cand("SH600000", 10.0),
                _cand("sh600000", 10.0),
                _cand("sz000001", 10.0),
                _cand("SH600000", 10.0),
            ],
            budget=1000.0, regime=ATTACK)
        self.assertEqual(result["executable"],
                         ["sh600000", "SH600000", "sz000001"])
        self.assertEqual(result["priced"], 5)

    def test_custom_lot_size_changes_affordability(self):
        candidates = [_cand("A", 10.0)]
        default_lot = deep_gate.executable_candidates(
            candidates, budget=1500.0, regime=ATTACK)
        double_lot = deep_gate.executable_candidates(
            candidates, budget=1500.0, regime=ATTACK, lot_size=200)
        self.assertEqual(default_lot["executable"], ["A"])
        self.assertEqual(double_lot["executable"], [])
        self.assertEqual(double_lot["unaffordable"], 1)

    def test_empty_candidates_returns_zero_stats(self):
        result = deep_gate.executable_candidates(
            [], budget=1000.0, regime=ATTACK)
        self.assertEqual(result, {
            "executable": [], "blocked_by_regime": 0, "unaffordable": 0,
            "priced": 0, "unknown_price": 0,
        })

    def test_non_mapping_entries_are_ignored(self):
        result = deep_gate.executable_candidates(
            [None, "x", 3, _cand("A", 10.0)], budget=1000.0, regime=ATTACK)
        self.assertEqual(result["executable"], ["A"])
        self.assertEqual(result["priced"], 1)
        self.assertEqual(result["unknown_price"], 0)


class DeepGateSkipTest(unittest.TestCase):
    def test_executable_candidate_is_not_skipped(self):
        verdict = deep_gate.should_skip_deep(
            [_cand("A", 10.0)], budget=1000.0, regime=ATTACK)
        self.assertEqual(verdict, {
            "skip": False, "reason": "", "executable": 1,
        })

    def test_no_priced_candidate_reason(self):
        verdict = deep_gate.should_skip_deep(
            [_cand("A", None), {"code": "B"}], budget=1000.0, regime=ATTACK)
        self.assertEqual(verdict, {
            "skip": True, "reason": "没有可定价的候选", "executable": 0,
        })

    def test_both_regime_and_budget_block_reason(self):
        verdict = deep_gate.should_skip_deep(
            [_cand("S", 10.0, "stock"), _cand("P", 50.0, "stock")],
            budget=1000.0, regime=DEFENSE)
        self.assertEqual(verdict, {
            "skip": True,
            "reason": "候选既不满足大盘闸门，也买不起一手",
            "executable": 0,
        })

    def test_regime_block_only_reason(self):
        verdict = deep_gate.should_skip_deep(
            [_cand("S", 10.0, "stock")], budget=1000.0, regime=DEFENSE)
        self.assertEqual(verdict, {
            "skip": True, "reason": "候选全部被大盘闸门拦下", "executable": 0,
        })

    def test_unaffordable_only_reason_includes_budget(self):
        verdict = deep_gate.should_skip_deep(
            [_cand("P", 50.0)], budget=1000.0, regime=ATTACK)
        self.assertEqual(verdict, {
            "skip": True,
            "reason": "候选全部买不起一手（预算 1000 元）",
            "executable": 0,
        })

    def test_budget_format_keeps_decimal(self):
        verdict = deep_gate.should_skip_deep(
            [_cand("P", 50.0)], budget=BUDGET, regime=ATTACK)
        self.assertEqual(verdict["reason"],
                         "候选全部买不起一手（预算 1178.6 元）")

    def test_fallback_reason_when_no_specific_cause(self):
        # 真实数据走不到「有价、没被拦、又没买不起、却零可执行」，这里直接
        # 打桩 executable_candidates，单独钉住兜底分支。
        fake = {"executable": [], "blocked_by_regime": 0,
                "unaffordable": 0, "priced": 2, "unknown_price": 0}
        with mock.patch.object(deep_gate, "executable_candidates",
                               return_value=fake):
            verdict = deep_gate.should_skip_deep(
                [], budget=1000.0, regime=ATTACK)
        self.assertEqual(verdict, {
            "skip": True, "reason": "没有可执行候选", "executable": 0,
        })


class DeepGatePurityTest(unittest.TestCase):
    def _exercise_all(self):
        deep_gate.lot_cost(10.0)
        deep_gate.regime_allows(
            "510300", None, DEFENSE, classify=lambda code: "etf_broad")
        deep_gate.executable_candidates(
            [_cand("A", 10.0, "etf_broad")], budget=1000.0, regime=DEFENSE)
        deep_gate.should_skip_deep(
            [_cand("A", 10.0, "etf_broad")], budget=1000.0, regime=DEFENSE)
        deep_gate.should_skip_deep(
            [_cand("A", None)], budget=1000.0, regime=ATTACK)

    def test_does_not_touch_db_or_bar_store(self):
        with mock.patch.object(
                backend_db, "get_db",
                side_effect=AssertionError("deep_gate 不应访问 Mongo")) as get_db, \
             mock.patch.object(
                 bar_store, "load_bars",
                 side_effect=AssertionError("deep_gate 不应读 K 线")) as load_bars, \
             mock.patch.object(
                 bar_store, "_coll",
                 side_effect=AssertionError("deep_gate 不应取集合")) as coll, \
             mock.patch.object(
                 bar_store, "get_db", create=True,
                 side_effect=AssertionError("deep_gate 不应访问 Mongo")) as bar_get_db:
            self._exercise_all()
        get_db.assert_not_called()
        load_bars.assert_not_called()
        coll.assert_not_called()
        bar_get_db.assert_not_called()

    def test_no_state_between_calls(self):
        before = {name: value for name, value in vars(deep_gate).items()
                  if not name.startswith("__")}
        first = deep_gate.executable_candidates(
            [_cand("A", 10.0)], budget=1000.0, regime=ATTACK)
        second = deep_gate.executable_candidates(
            [_cand("A", 10.0)], budget=1000.0, regime=ATTACK)
        after = {name: value for name, value in vars(deep_gate).items()
                 if not name.startswith("__")}
        self.assertEqual(first, second)
        self.assertEqual(set(before), set(after))
        for name, value in before.items():
            self.assertIs(after[name], value, f"模块全局量被改写了：{name}")

    def test_module_has_no_backend_imports_or_io(self):
        source = Path(deep_gate.__file__).read_text(encoding="utf-8")
        imports = [
            line for line in source.splitlines()
            if re.match(
                r"^\s*(?:from|import)\s+"
                r"(?:backend|pymongo|requests|pandas|numpy)\b", line)
        ]
        self.assertEqual(imports, [], "deep_gate 不应 import 后端/IO 模块")
        self.assertNotIn("open(", source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
