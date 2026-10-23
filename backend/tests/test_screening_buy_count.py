"""「可买 N 只」必须等于真能买的数量。

页面上的 `{{ summary.buy_count }}/{{ summary.total_count }} 只可买` 原来只数
`can_buy`（仓位分得出钱），于是「15 只全部低于买入线」的日子里页面照样写
「15/15 只可买」——和真正可买的一天长得一样。
"""

import unittest
from unittest import mock

from backend.engine import screener
from backend.engine.screener import _row_buyable, _screening_doc_from_records


def _row(code, tech, cov, can_buy=True, amount=1000.0):
    return {"code": code, "qbot_strategy_score": tech, "qbot_factor_coverage": cov,
            "can_buy": can_buy, "recommend_amount": amount,
            "available_cash": 10000.0}


class RowBuyableTest(unittest.TestCase):
    def test_above_line_with_coverage(self):
        self.assertTrue(_row_buyable(_row("A", 0.66, 1.0)))

    def test_below_line_is_not_buyable(self):
        self.assertFalse(_row_buyable(_row("B", 0.55, 1.0)))

    def test_low_coverage_is_not_buyable(self):
        self.assertFalse(_row_buyable(_row("C", 0.70, 0.43)))

    def test_missing_coverage_is_not_buyable(self):
        self.assertFalse(_row_buyable(_row("D", 0.70, None)))


class SummaryBuyCountTest(unittest.TestCase):
    def _doc(self, rows):
        return _screening_doc_from_records(rows, [r["code"] for r in rows], "real")

    def test_buy_count_requires_buyable(self):
        doc = self._doc([_row("A", 0.66, 1.0), _row("B", 0.55, 1.0),
                         _row("C", 0.70, 0.43)])
        s = doc["summary"]
        self.assertEqual(s["buy_count"], 1)          # 只有 A
        self.assertEqual(s["buyable_count"], 1)
        self.assertEqual(s["allocatable_count"], 3)  # 三只都分得出仓位

    def test_buyable_but_no_allocation_is_not_buy(self):
        doc = self._doc([_row("A", 0.66, 1.0, can_buy=False, amount=0.0)])
        self.assertEqual(doc["summary"]["buy_count"], 0)
        self.assertEqual(doc["summary"]["buyable_count"], 1)

    def test_rows_carry_buyable_flag(self):
        doc = self._doc([_row("A", 0.66, 1.0), _row("B", 0.50, 1.0)])
        flags = {c["code"]: c["buyable"] for c in doc["candidates"]}
        self.assertTrue(flags["A"])
        self.assertFalse(flags["B"])

    def test_zero_buy_count_is_loud(self):
        rows = [_row("B", 0.55, 1.0), _row("C", 0.62, 0.43)]
        with self.assertLogs("backend.engine.screener", level="WARNING") as cm:
            self._doc(rows)
        self.assertTrue(any("没有一只越过买入线" in m for m in cm.output))


class CompatPathTest(unittest.TestCase):
    """老文档没有 buyable 字段时按 can_buy 计数，不能把历史结果改成 0。"""

    def test_old_doc_without_buyable(self):
        doc = {"screened_at": "2026-10-01 08:50:00", "date": "2026-10-01", "mode": "real",
               "total": 2, "candidates": [
                   {"code": "A", "can_buy": True, "recommend_amount": 100.0,
                    "available_cash": 1000.0},
                   {"code": "B", "can_buy": False, "recommend_amount": 0.0,
                    "available_cash": 1000.0}],
               "summary": None}

        class _Coll:
            def find_one(self, *a, **kw):
                return doc

        with mock.patch("backend.db.get_db", return_value={"screening_results": _Coll()}):
            r = screener.get_latest_screening("real")
        self.assertEqual(r["summary"]["buy_count"], 1)


if __name__ == "__main__":
    unittest.main()
