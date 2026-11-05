"""summary["slots"]：把「今天没信号」和「今天名额满了」分开。

生产选股摘要原来只有候选数/可买数，读者看不出还有没有新开仓名额；回测侧
早就有满仓日证据（y2 的 243 天里 237 天 slots_free=0），生产却完全没有这个
数字。这里钉住：

- 名额口径（held / max_stocks / new_slots）在正常、满仓、空仓、超额、脏上限
  五种情况下都是确定值；
- 拿不到分配结果（提前返回/异常降级）时 summary["slots"] 仍然存在，且三键
  都是 int；
- 写入点是 `_apply_slots_summary`（`_screening_doc_from_records` 与
  `run_screening` 共用）—— 去掉 summary["slots"] 这一行，本文件会失败。

纯函数 + 小桩：不连 Mongo/MySQL，不发网络请求。
"""
import unittest
from unittest import mock

import pandas as pd

from backend.engine import screener
from backend.engine.screener import (
    AccountContext,
    _apply_slots_summary,
    _attach_recommendations,
    _empty_doc,
    _slots_summary,
)

SLOT_KEYS = {"held", "max_stocks", "new_slots"}


def _holdings(n: int) -> list[dict]:
    return [{"code": f"60000{i}", "quantity": 100, "market_value": 1000.0}
            for i in range(n)]


def _ctx(holdings: list[dict]) -> AccountContext:
    return AccountContext(
        mode="sim", ok=True, available_cash=100_000.0, total_assets=100_000.0,
        market_value=0.0, holdings=list(holdings),
        held_count=len([h for h in holdings if h["quantity"] > 0]),
    )


def _candidate(code: str, price: float = 10.0, score: float = 0.8) -> dict:
    return {"code": code, "price": price, "score": score, "detail": {}}


def _allocated_slots(rows, ctx, *, max_stocks: int = 5) -> tuple:
    """走一遍真实分配，再按 run_screening 的写法取 summary["slots"]。"""
    out = _attach_recommendations(
        pd.DataFrame(rows), ctx, max_position_pct=0.2, max_stocks=max_stocks,
        deploy_cash_pct=0.7, lot_size=100)
    return out, _apply_slots_summary({}, candidates=out, ctx=ctx)["slots"]


class SlotsSummaryTest(unittest.TestCase):

    def test_three_held_of_five_leaves_two_slots(self):
        """① 正常路径：3 只持仓、上限 5 → 还能新开 2 个仓。

        分配结果优先于「按持仓重算」：new_slots 是分配阶段扣掉本轮新开仓占用
        之后剩下的名额（与 money_rule 文案同源），所以本轮真开了 1 个仓时是 1。
        """
        holdings = _holdings(3)
        ctx = _ctx(holdings)
        # 候选全是已持有的标的：本轮不消耗新名额，分配结果保持 5-3=2
        out, slots = _allocated_slots(
            [_candidate(h["code"]) for h in holdings[:2]], ctx)
        alloc = out.attrs["slots_alloc"]        # 分配阶段算好的那份值
        self.assertEqual(
            (alloc["held_count"], alloc["max_stocks"], alloc["new_slots"]),
            (3, 5, 2))
        self.assertEqual(slots, {"held": 3, "max_stocks": 5, "new_slots": 2})

        # 多一个未持有的候选 → 本轮占掉 1 个名额，剩余 1（不是按持仓重算的 2）
        out2, slots2 = _allocated_slots(
            [_candidate(h["code"]) for h in holdings[:2]] + [_candidate("600999")],
            ctx)
        self.assertEqual(out2.attrs["slots_alloc"]["new_slots"], 1)
        self.assertEqual(slots2, {"held": 3, "max_stocks": 5, "new_slots": 1})

    def test_full_book_has_no_new_slots(self):
        """② 满仓：5/5 → new_slots=0，新候选一只也开不了仓。"""
        holdings = _holdings(5)
        ctx = _ctx(holdings)
        out, slots = _allocated_slots([_candidate("600999")], ctx)
        self.assertEqual(slots, {"held": 5, "max_stocks": 5, "new_slots": 0})
        self.assertEqual(int(out.iloc[0]["recommend_quantity"]), 0)
        self.assertIn("达到最多持仓数上限", str(out.iloc[0]["recommend_reason"]))

    def test_empty_book_has_all_slots_free(self):
        """③ 空仓：0 只 → new_slots=max_stocks。"""
        self.assertEqual(_slots_summary(holdings=[], max_stocks=5),
                         {"held": 0, "max_stocks": 5, "new_slots": 5})
        with mock.patch.object(screener, "_get_max_stocks", return_value=5):
            summary = _apply_slots_summary({}, ctx=_ctx([]))
        self.assertEqual(summary["slots"],
                         {"held": 0, "max_stocks": 5, "new_slots": 5})

    def test_over_limit_is_not_negative(self):
        """④ 超过上限（7 只 / 上限 5）→ new_slots=0，不为负。"""
        slots = _slots_summary(holdings=_holdings(7), max_stocks=5)
        self.assertEqual(slots["held"], 7)
        self.assertEqual(slots["max_stocks"], 5)
        self.assertEqual(slots["new_slots"], 0)
        self.assertGreaterEqual(slots["new_slots"], 0)

    def test_dirty_max_stocks_uses_config_fallback(self):
        """⑤ max_stocks 脏值 → 走 _get_max_stocks() 的兜底值。"""
        with mock.patch.object(screener, "_get_max_stocks", return_value=4):
            for dirty in (None, 0, -3, "abc", ""):
                with self.subTest(max_stocks=dirty):
                    slots = _slots_summary(holdings=_holdings(1),
                                           max_stocks=dirty)
                    self.assertEqual(slots["max_stocks"], 4)
                    self.assertEqual(slots["new_slots"], 3)
                    # 分配结果里的上限是脏值时同样退回配置值
                    alloc_dirty = _slots_summary(
                        alloc={"max_stocks": dirty, "held_count": 1,
                               "new_slots": None},
                        holdings=_holdings(1))
                    self.assertEqual(alloc_dirty["max_stocks"], 4)

    def test_slots_exist_without_allocation_result(self):
        """⑥ 拿不到分配结果（提前返回/异常降级）时 slots 仍然存在且三键为 int。"""
        # 提前返回/零候选：没有分配结果，按账户上下文兜底
        with mock.patch.object(screener, "_get_max_stocks", return_value=5):
            doc = _empty_doc("sim", "no_candidates", "零候选",
                             ctx=_ctx(_holdings(3)))
        slots = doc["summary"]["slots"]
        self.assertEqual(slots, {"held": 3, "max_stocks": 5, "new_slots": 2})
        for key in sorted(SLOT_KEYS):
            self.assertIsInstance(slots[key], int)
            self.assertNotIsInstance(slots[key], bool)

        # 连上限读取都炸掉：绝不能让选股失败，三键仍然齐全
        with mock.patch.object(screener, "_get_max_stocks",
                               side_effect=RuntimeError("配置读取失败")):
            summary = _apply_slots_summary({}, ctx=None)
        broken = summary["slots"]
        self.assertEqual(set(broken), SLOT_KEYS)
        for value in broken.values():
            self.assertIsInstance(value, int)


if __name__ == "__main__":
    unittest.main()
