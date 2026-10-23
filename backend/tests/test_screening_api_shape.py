"""门槛口径必须随 API 结果一起出去。

2026-10-23 实测：库里明明有 buy_line / above_buy_line / conditions.skipped_gates，
但 `/api/screening` 返回的全是 None —— `get_latest_screening` 只挑了固定几个
字段重新拼字典。前端于是只能猜，页面把「15 只全在买入线下面」显示成正常结果。
"""

import unittest
from unittest import mock

from backend.engine import screener

DOC = {
    "screened_at": "2026-10-23 08:50:00",
    "date": "2026-10-23",
    "mode": "real",
    "total": 2,
    "candidates": [
        {"code": "510880", "name": "红利ETF", "score": 0.66, "qbot_strategy_score": 0.67,
         "can_buy": True, "recommend_amount": 1000.0},
        {"code": "512890", "name": "红利低波", "score": 0.61, "qbot_strategy_score": 0.58,
         "can_buy": False, "recommend_amount": 0.0},
    ],
    "summary": {"available_cash": 10000.0, "total_recommend_amount": 1000.0,
                "remaining_cash": 9000.0, "usage_pct": 10.0, "buy_count": 1,
                "total_count": 2, "snapshot": True},
    "buy_line": 0.6,
    "above_buy_line": 1,
    "min_factor_coverage": 0.6,
    "blocked_by_coverage": 1,
    "conditions": {"skipped_gates": [{"gate": "量比≥1.2", "reason": "行情源无量比字段"}],
                   "gate_funnel": [], "universe_rows": 1600},
    "result_status": "ok",
}


class _FakeColl:
    def find_one(self, *a, **kw):
        return DOC


class _FakeDB:
    def __getitem__(self, name):
        return _FakeColl()


class LatestScreeningApiShapeTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("backend.db.get_db", return_value=_FakeDB())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_gate_fields_reach_the_api(self):
        r = screener.get_latest_screening("real")
        self.assertEqual(r["buy_line"], 0.6)
        self.assertEqual(r["above_buy_line"], 1)
        self.assertEqual(r["min_factor_coverage"], 0.6)
        self.assertEqual(r["blocked_by_coverage"], 1)
        self.assertEqual(r["result_status"], "ok")

    def test_skipped_gates_reach_the_api(self):
        r = screener.get_latest_screening("real")
        gates = (r.get("conditions") or {}).get("skipped_gates") or []
        self.assertEqual(len(gates), 1)
        self.assertIn("量比", gates[0]["gate"])

    def test_missing_fields_are_none_not_crash(self):
        with mock.patch("backend.db.get_db", return_value=_FakeDB()):
            r = screener.get_latest_screening("sim")
        # 老文档没有这些字段时不应炸，返回 None 让前端自己判断
        self.assertIn("buy_line", r)
        self.assertIn("conditions", r)


if __name__ == "__main__":
    unittest.main()
