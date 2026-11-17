"""一手成本 / 「买得起」计数 / affordable_only 过滤（纯 mock，不连 Mongo/网络）。

背景：生产账户总资产约 5,893 元、max_position_pct=0.20 → 单笔预算（= 单标总
持仓上限）约 1,178.6 元，只有股价 ≤11.79 元的标的买得起 100 股。15 个候选里
13 只一手买不起，`summary["buyable_count"]` 却仍报 2–4 只 —— 页面/日报在骗人。

这里钉住四件事：
1. `_lot_cost` 口径：round(price×lot_size, 2)，非法/≤0 价格 → None；
2. `_annotate_affordability`：计数、过滤、边界（预算未知绝不过滤）、不改入参；
3. `_budget_per_slot`：与 `_allocate` 的 stock_cap 同口径（总资产×max_position_pct，
   可再乘 cap_scale；账户上下文不可用 → 0）；
4. `_screening_doc_from_records`：summary 新键、`buyable_count` 扣减、过滤开关、
   默认路径的候选/顺序/既有键位置不变。
"""

import unittest
from unittest import mock

from backend.engine import screener
from backend.engine.screener import (
    AccountContext,
    _annotate_affordability,
    _budget_per_slot,
    _codes_after_affordable_filter,
    _lot_cost,
    _screening_doc_from_records,
)

BUDGET = 1178.6          # 5893 元 × 0.20，生产账户的实际单笔预算
PRICE_AT_LIMIT = 11.786  # 一手 1178.6 元，恰好花完预算


def _ctx(total_assets=5893.0, available_cash=5000.0, ok=True):
    return AccountContext(mode="sim", ok=ok, available_cash=available_cash,
                          total_assets=total_assets)


def _row(code, price, *, can_buy=True, tech=0.9, cov=1.0, amount=0.0):
    return {
        "code": code, "name": code, "price": price,
        "can_buy": can_buy,
        "qbot_strategy_score": tech,
        "qbot_factor_coverage": cov,
        "recommend_amount": amount,
        "available_cash": 5000.0,
    }


def _rows():
    """生产现场的三只：买得起（10 元）、买不起（50 元）、价格缺失。"""
    return [
        _row("A", 10.0, amount=1000.0),
        _row("B", 50.0),
        _row("C", None, can_buy=False, tech=0.1),
    ]


def _doc(rows, *, ctx=None, affordable_only=False, lot_size=100,
         max_position_pct=0.2, cap_scale=None):
    """调真实 doc 构造，只把配置/口径函数 patch 成确定值。"""
    with mock.patch.object(screener, "_get_max_position_pct",
                           return_value=max_position_pct), \
         mock.patch.object(screener, "_get_cap_scale", return_value=cap_scale), \
         mock.patch.object(screener, "_get_lot_size", return_value=lot_size), \
         mock.patch.object(screener, "_get_affordable_only",
                           return_value=affordable_only):
        return _screening_doc_from_records(
            [dict(r) for r in rows], [r["code"] for r in rows], "real", ctx=ctx)


class AffordableLotCostTest(unittest.TestCase):
    def test_rounds_to_two_decimals(self):
        self.assertEqual(_lot_cost(10.0), 1000.0)
        self.assertEqual(_lot_cost(11.79), 1179.0)
        self.assertEqual(_lot_cost(3.333), 333.3)

    def test_invalid_price_is_none(self):
        for bad in (None, 0, 0.0, -1, -0.01, "abc", "", float("nan"),
                    float("inf"), float("-inf")):
            with self.subTest(price=bad):
                self.assertIsNone(_lot_cost(bad))

    def test_custom_lot_size(self):
        self.assertEqual(_lot_cost(10.0, 200), 2000.0)
        self.assertEqual(_lot_cost(10.0, 1), 10.0)

    def test_bad_lot_size_falls_back_to_100(self):
        for bad in (0, -5, None, "x"):
            with self.subTest(lot_size=bad):
                self.assertEqual(_lot_cost(10.0, bad), 1000.0)


class AffordableAnnotateTest(unittest.TestCase):
    def test_adds_lot_cost_and_counts(self):
        rows = _rows()
        kept, stats = _annotate_affordability(rows, BUDGET)
        self.assertEqual([r["code"] for r in kept], ["A", "B", "C"])
        self.assertEqual([r["lot_cost"] for r in kept], [1000.0, 5000.0, None])
        self.assertEqual(stats, {
            "unaffordable_count": 1,
            "affordable_count": 1,
            "affordable_filtered": 0,
        })

    def test_lot_cost_is_last_key(self):
        kept, _ = _annotate_affordability([_row("A", 10.0)], BUDGET)
        self.assertEqual(list(kept[0])[-1], "lot_cost")

    def test_does_not_mutate_input(self):
        rows = _rows()
        before = [dict(r) for r in rows]
        kept, _ = _annotate_affordability(rows, BUDGET, drop_unaffordable=True)
        self.assertEqual(rows, before)
        self.assertIsNot(kept[0], rows[0])

    def test_boundary_equal_budget_is_affordable(self):
        kept, stats = _annotate_affordability(
            [_row("A", PRICE_AT_LIMIT), _row("B", 11.787)], BUDGET)
        self.assertEqual(kept[0]["lot_cost"], 1178.6)
        self.assertEqual(stats["affordable_count"], 1)
        self.assertEqual(stats["unaffordable_count"], 1)

    def test_filter_drops_only_unaffordable(self):
        rows = _rows()
        kept, stats = _annotate_affordability(
            rows, BUDGET, drop_unaffordable=True)
        self.assertEqual([r["code"] for r in kept], ["A", "C"])
        self.assertEqual(stats["affordable_filtered"], 1)
        self.assertEqual(stats["unaffordable_count"], 0)
        self.assertEqual(stats["affordable_count"], 1)
        self.assertEqual(len(rows), 3)   # 原 list 不动

    def test_unknown_budget_never_filters(self):
        rows = _rows()
        for budget in (None, 0, 0.0, -1, float("nan")):
            with self.subTest(budget=budget):
                kept, stats = _annotate_affordability(
                    rows, budget, drop_unaffordable=True)
                self.assertEqual(len(kept), 3)
                self.assertEqual(stats["affordable_filtered"], 0)
                self.assertEqual(stats["unaffordable_count"], 0)
                self.assertEqual(stats["affordable_count"], 0)

    def test_empty_candidates(self):
        kept, stats = _annotate_affordability([], BUDGET)
        self.assertEqual(kept, [])
        self.assertEqual(stats, {
            "unaffordable_count": 0,
            "affordable_count": 0,
            "affordable_filtered": 0,
        })


class AffordableBudgetPerSlotTest(unittest.TestCase):
    def _budget(self, ctx, *, pct=0.2, scale=None):
        with mock.patch.object(screener, "_get_max_position_pct",
                               return_value=pct), \
             mock.patch.object(screener, "_get_cap_scale", return_value=scale):
            return _budget_per_slot(ctx)

    def test_matches_total_assets_times_max_position_pct(self):
        self.assertEqual(self._budget(_ctx()), 1178.6)

    def test_applies_cap_scale_like_allocate(self):
        self.assertEqual(self._budget(_ctx(), scale=0.5), 589.3)

    def test_rounds_to_two_decimals(self):
        self.assertEqual(self._budget(_ctx(total_assets=5893.33)), 1178.67)

    def test_unknown_context_is_zero(self):
        self.assertEqual(self._budget(None), 0.0)
        self.assertEqual(self._budget(_ctx(ok=False)), 0.0)
        self.assertEqual(self._budget(_ctx(total_assets=0.0)), 0.0)
        self.assertEqual(self._budget(_ctx(total_assets=float("nan"))), 0.0)

    def test_bad_pct_falls_back_to_0_2(self):
        self.assertEqual(self._budget(_ctx(), pct=None), 1178.6)
        self.assertEqual(self._budget(_ctx(), pct=0), 58.93)   # 至少按 1% 算


class AffordableDocSummaryTest(unittest.TestCase):
    def test_default_path_only_adds_keys(self):
        doc = _doc(_rows(), ctx=_ctx())
        s = doc["summary"]
        self.assertEqual([c["code"] for c in doc["candidates"]],
                         ["A", "B", "C"])
        self.assertEqual([c["lot_cost"] for c in doc["candidates"]],
                         [1000.0, 5000.0, None])
        self.assertEqual(s["unaffordable_count"], 1)
        self.assertEqual(s["affordable_count"], 1)
        self.assertEqual(s["budget_per_slot"], 1178.6)
        self.assertEqual(s["affordable_filtered"], 0)
        # buyable_count 必须扣掉「一手买不起」的 B（买得起一手的只有 A）
        self.assertEqual(s["buyable_count"], 1)
        self.assertEqual(s["buyable_count"],
                         len([c for c in doc["candidates"] if c["buyable"]]) - 1)

    def test_default_path_existing_summary_unchanged(self):
        doc = _doc(_rows(), ctx=_ctx())
        s = doc["summary"]
        self.assertEqual(doc["total"], 3)
        self.assertEqual(s["total_count"], 3)
        self.assertEqual(s["buy_count"], 2)   # A、B 分得到仓位（C 的 can_buy=False）
        self.assertEqual(s["allocatable_count"], 2)
        self.assertEqual(s["total_recommend_amount"], 1000.0)
        self.assertEqual(s["available_cash"], 5000.0)
        self.assertEqual(s["remaining_cash"], 4000.0)
        self.assertEqual(s["qbot_unevaluable"], 0)
        self.assertTrue(s["snapshot"])
        # 既有键的位置/顺序不动：slots 仍是第 11 个键，新键追加在它后面。
        self.assertEqual(
            list(s)[:11],
            ["available_cash", "total_recommend_amount", "remaining_cash",
             "usage_pct", "buy_count", "buyable_count", "allocatable_count",
             "qbot_unevaluable", "total_count", "snapshot", "slots"])
        self.assertEqual(
            list(s)[11:],
            ["unaffordable_count", "affordable_count", "budget_per_slot",
             "affordable_filtered"])

    def test_buyable_count_not_negative(self):
        rows = [_row("A", 50.0), _row("B", 60.0), _row("C", 70.0)]
        doc = _doc(rows, ctx=_ctx())
        s = doc["summary"]
        # 三只都「技术面可买」，但三只都买不起一手 → 扣到 0，不许负数
        self.assertEqual(len([c for c in doc["candidates"] if c["buyable"]]), 3)
        self.assertEqual(s["unaffordable_count"], 3)
        self.assertEqual(s["buyable_count"], 0)

    def test_filter_on_drops_candidates_and_counts(self):
        doc = _doc(_rows(), ctx=_ctx(), affordable_only=True)
        s = doc["summary"]
        self.assertEqual([c["code"] for c in doc["candidates"]], ["A", "C"])
        self.assertEqual(doc["total"], 2)          # 不许再报「15 只候选 / 2 条记录」
        self.assertEqual(s["total_count"], 2)
        self.assertEqual(s["affordable_filtered"], 1)
        self.assertEqual(s["unaffordable_count"], 0)
        self.assertEqual(s["affordable_count"], 1)
        self.assertEqual(s["buyable_count"], 1)
        self.assertEqual(s["total_recommend_amount"], 1000.0)

    def test_filter_on_with_only_unaffordable_yields_empty(self):
        rows = [_row("A", 50.0), _row("B", 60.0)]
        doc = _doc(rows, ctx=_ctx(), affordable_only=True)
        self.assertEqual(doc["candidates"], [])
        self.assertEqual(doc["total"], 0)
        self.assertEqual(doc["summary"]["affordable_filtered"], 2)
        self.assertEqual(doc["summary"]["buyable_count"], 0)

    def test_filter_off_by_default_when_switch_unset(self):
        # 配置里没有 screening.affordable_only → 默认关闭（候选一只不动）
        with mock.patch.object(screener, "_get_max_position_pct",
                               return_value=0.2), \
             mock.patch.object(screener, "_get_cap_scale", return_value=None), \
             mock.patch.object(screener, "_get_lot_size", return_value=100), \
             mock.patch("backend.config.get_config",
                        return_value={"screening": {}}):
            doc = _screening_doc_from_records(
                _rows(), ["A", "B", "C"], "real", ctx=_ctx())
        self.assertEqual(len(doc["candidates"]), 3)
        self.assertEqual(doc["summary"]["affordable_filtered"], 0)

    def test_unknown_budget_keeps_old_buyable_count(self):
        # ctx 不可用 → 预算未知：lot_cost 照写，但计数 0、绝不过滤
        doc = _doc(_rows(), ctx=_ctx(ok=False), affordable_only=True)
        s = doc["summary"]
        self.assertEqual(len(doc["candidates"]), 3)
        self.assertEqual(s["budget_per_slot"], 0.0)
        self.assertEqual(s["unaffordable_count"], 0)
        self.assertEqual(s["affordable_count"], 0)
        self.assertEqual(s["affordable_filtered"], 0)
        self.assertEqual(s["buyable_count"],
                         len([c for c in doc["candidates"] if c["buyable"]]))


class AffordableSwitchConfigTest(unittest.TestCase):
    def _read(self, cfg):
        with mock.patch("backend.config.get_config", return_value=cfg):
            return screener._get_affordable_only()

    def test_default_off_when_missing(self):
        self.assertFalse(self._read({"screening": {}}))
        self.assertFalse(self._read({"risk": {}}))
        self.assertFalse(self._read({}))

    def test_true_and_string_true(self):
        self.assertTrue(self._read({"screening": {"affordable_only": True}}))
        self.assertTrue(self._read({"screening": {"affordable_only": "true"}}))

    def test_string_false_is_false(self):
        self.assertFalse(self._read({"screening": {"affordable_only": "false"}}))
        self.assertFalse(self._read({"screening": {"affordable_only": "0"}}))

    def test_read_error_falls_back_to_off(self):
        with mock.patch("backend.config.get_config",
                        side_effect=RuntimeError("boom")):
            self.assertFalse(screener._get_affordable_only())


class AffordableCodesTest(unittest.TestCase):
    """`run_screening(return_result=False)` 返回的 codes 也要跟着裁。

    scheduler.py 直接拿这份 codes 去跑深度分析；只过滤 doc 不裁 codes，开关
    就只改了页面、后台照样分析买不起的票。
    """

    def test_codes_follow_filtered_candidates(self):
        doc = _doc(_rows(), ctx=_ctx(), affordable_only=True)
        self.assertEqual(
            _codes_after_affordable_filter(["A", "B", "C"], doc), ["A", "C"])

    def test_codes_untouched_when_switch_off(self):
        doc = _doc(_rows(), ctx=_ctx())
        codes = ["A", "B", "C"]
        self.assertIs(_codes_after_affordable_filter(codes, doc), codes)

    def test_codes_empty_when_all_filtered(self):
        doc = _doc([_row("A", 50.0)], ctx=_ctx(), affordable_only=True)
        self.assertEqual(_codes_after_affordable_filter(["A"], doc), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
