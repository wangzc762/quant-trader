"""P0-2 回归：AI 有效卖出信号必须硬阻断选股买入建议。

规格书 §5 P0-2 / §8.3 / §11.3：
- 最近有效窗口内、通过风险审核且置信度达阈值的卖出信号 → 买入数量与金额强制 0；
- `decision_stage="conflict_blocked"`，状态显示「冲突观察」；
- AI 或前端不得把数量恢复为非零；
- 置信度边界、信号过期、不同模式、AI 试图恢复数量都必须覆盖。

用假 DB 替代 MongoDB —— 这些用例必须在本机无 Mongo 的环境下也能跑，
否则风控回归会随环境静默失效。
"""
import unittest
from datetime import datetime, timedelta
from unittest import mock

from backend import scheduler as sch
from backend.scheduler import SHANGHAI, _suppress_sold_candidates

COLL = "screening_results"


class _FakeCursor:
    def __init__(self, doc):
        self._doc = doc

    def sort(self, *a, **kw):
        return self

    def __iter__(self):
        return iter([self._doc] if self._doc else [])

    def __next__(self):
        if self._doc is None:
            raise StopIteration
        d, self._doc = self._doc, None
        return d


class _FakeCollection:
    def __init__(self, doc):
        self.doc = doc
        self.updates = []

    def find_one(self, *a, **kw):
        return self.doc

    def update_one(self, flt, update):
        self.updates.append(update)
        self.doc = {**self.doc, **update.get("$set", {})}


class _FakeDB:
    def __init__(self, doc):
        self.coll = _FakeCollection(doc)

    def __getitem__(self, name):
        assert name == COLL, f"意外集合: {name}"
        return self.coll


def _candidate(code="600000", qty=500, amount=5000.0, **extra):
    cand = {
        "code": code,
        "name": "测试股",
        "score": 0.82,
        "recommend_quantity": qty,
        "recommend_amount": amount,
        "recommend_reason": "八因子共振，量价齐升",
        "detail": {"risk_note": "波动偏高"},
    }
    cand.update(extra)
    return cand


def _sell(code="600000", confidence=0.75, days_ago=0, passed_risk=True):
    """构造一条 AI 卖出信号；days_ago 用于制造过期信号。"""
    ts = datetime.now(SHANGHAI) - timedelta(days=days_ago)
    return {
        "stock_code": code,
        "action": "卖出",
        "confidence": confidence,
        "passed_risk": passed_risk,
        "reasoning": "基本面转弱，机构连续减仓",
        # 带时区的时间戳，避免依赖运行机器的本地时区
        "signal_date": ts.isoformat(),
    }


class SellConflictBlockTest(unittest.TestCase):
    """有效卖出信号存在时，买入建议必须被强制归零。"""

    def _run(self, doc, signals, mode="real", risk_cfg=None):
        db = _FakeDB(doc)
        cfg = {"risk": risk_cfg or {}}
        with mock.patch("backend.db.get_db", return_value=db), \
             mock.patch.object(sch, "get_config", return_value=cfg):
            _suppress_sold_candidates(signals, mode)
        return db.coll.doc

    def test_sell_signal_zeroes_buy_quantity_and_amount(self):
        doc = {"_id": 1, "mode": "real", "candidates": [_candidate()]}
        out = self._run(doc, [_sell(confidence=0.75)])
        c = out["candidates"][0]
        self.assertEqual(c["recommend_quantity"], 0)
        self.assertEqual(c["recommend_amount"], 0)
        self.assertFalse(c["can_buy"])
        self.assertEqual(c["decision_stage"], "conflict_blocked")
        self.assertEqual(c["decision_status"], "冲突观察")

    def test_original_values_preserved_for_audit(self):
        """原始数量要留在 detail 里，人工能看到被拦下的是什么。"""
        doc = {"_id": 1, "mode": "real", "candidates": [_candidate(qty=500, amount=5000.0)]}
        out = self._run(doc, [_sell(confidence=0.75)])
        conflict = out["candidates"][0]["detail"]["signal_conflict"]
        self.assertEqual(conflict["original_quantity"], 500)
        self.assertEqual(conflict["original_amount"], 5000.0)
        self.assertEqual(conflict["threshold"], 0.6)

    def test_both_sides_reasoning_kept(self):
        """双方理由都要保留，供人工复核。"""
        doc = {"_id": 1, "mode": "real", "candidates": [_candidate()]}
        out = self._run(doc, [_sell(confidence=0.75)])
        c = out["candidates"][0]
        self.assertIn("冲突阻断", c["recommend_reason"])
        self.assertIn("八因子共振", c["recommend_reason"])   # 原选股理由
        self.assertIn("基本面转弱", c["recommend_reason"])   # AI 理由
        self.assertIn("已强制阻断", c["detail"]["risk_note"])

    def test_ai_cannot_restore_quantity(self):
        """AI 试图在候选里塞回非零数量 → 仍被强制归零。"""
        sneaky = _candidate(recommend_quantity=100000, recommend_amount=999999.0)
        sneaky["ai_suggested_quantity"] = 100000
        doc = {"_id": 1, "mode": "real", "candidates": [sneaky]}
        out = self._run(doc, [_sell(confidence=0.9)])
        c = out["candidates"][0]
        self.assertEqual(c["recommend_quantity"], 0)
        self.assertEqual(c["recommend_amount"], 0)
        self.assertFalse(c["can_buy"])

    def test_idempotent_on_repeated_application(self):
        """重复执行不能把已归零的建议恢复，也不能报错。"""
        doc = {"_id": 1, "mode": "real", "candidates": [_candidate()]}
        db = _FakeDB(doc)
        cfg = {"risk": {}}
        with mock.patch("backend.db.get_db", return_value=db), \
             mock.patch.object(sch, "get_config", return_value=cfg):
            _suppress_sold_candidates([_sell(confidence=0.75)], "real")
            first = db.coll.doc["candidates"][0]["recommend_quantity"]
            _suppress_sold_candidates([_sell(confidence=0.75)], "real")
            second = db.coll.doc["candidates"][0]["recommend_quantity"]
        self.assertEqual(first, 0)
        self.assertEqual(second, 0)


class SellConflictBoundaryTest(unittest.TestCase):
    """置信度阈值、过期、风控未通过等边界。"""

    def _run(self, doc, signals, risk_cfg=None):
        db = _FakeDB(doc)
        cfg = {"risk": risk_cfg or {}}
        with mock.patch("backend.db.get_db", return_value=db), \
             mock.patch.object(sch, "get_config", return_value=cfg):
            _suppress_sold_candidates(signals, "real")
        return db.coll.doc

    def test_confidence_equal_to_threshold_blocks(self):
        """等于阈值 → 阻断（阈值是闭区间下界）。"""
        doc = {"_id": 1, "mode": "real", "candidates": [_candidate()]}
        out = self._run(doc, [_sell(confidence=0.6)])
        self.assertEqual(out["candidates"][0]["recommend_quantity"], 0)

    def test_confidence_below_threshold_does_not_block(self):
        doc = {"_id": 1, "mode": "real", "candidates": [_candidate(qty=500)]}
        out = self._run(doc, [_sell(confidence=0.59)])
        self.assertEqual(out["candidates"][0]["recommend_quantity"], 500)

    def test_configurable_threshold(self):
        """阈值可配置：调高到 0.9 后 0.75 不再阻断。"""
        doc = {"_id": 1, "mode": "real", "candidates": [_candidate(qty=500)]}
        out = self._run(doc, [_sell(confidence=0.75)],
                        risk_cfg={"sell_conflict_confidence": 0.9})
        self.assertEqual(out["candidates"][0]["recommend_quantity"], 500)

    def test_stale_signal_does_not_block(self):
        """超出有效窗口的卖出信号不再阻断买入。"""
        doc = {"_id": 1, "mode": "real", "candidates": [_candidate(qty=500)]}
        out = self._run(doc, [_sell(confidence=0.9, days_ago=30)])
        self.assertEqual(out["candidates"][0]["recommend_quantity"], 500)

    def test_stale_window_configurable(self):
        doc = {"_id": 1, "mode": "real", "candidates": [_candidate(qty=500)]}
        out = self._run(doc, [_sell(confidence=0.9, days_ago=5)],
                        risk_cfg={"sell_conflict_max_age_days": 7})
        self.assertEqual(out["candidates"][0]["recommend_quantity"], 0)

    def test_fresh_signal_within_window_blocks(self):
        doc = {"_id": 1, "mode": "real", "candidates": [_candidate(qty=500)]}
        out = self._run(doc, [_sell(confidence=0.9, days_ago=2)])
        self.assertEqual(out["candidates"][0]["recommend_quantity"], 0)

    def test_signal_failing_risk_check_does_not_block(self):
        """风险审核未通过的卖出信号不构成冲突。"""
        doc = {"_id": 1, "mode": "real", "candidates": [_candidate(qty=500)]}
        out = self._run(doc, [_sell(confidence=0.95, passed_risk=False)])
        self.assertEqual(out["candidates"][0]["recommend_quantity"], 500)

    def test_unparsable_timestamp_treated_as_fresh(self):
        """坏时间戳不能凭坏数据冻结建议：按新鲜处理（易漏拦，不易误拦）。"""
        sig = _sell(confidence=0.9)
        sig["signal_date"] = "not-a-date"
        doc = {"_id": 1, "mode": "real", "candidates": [_candidate(qty=500)]}
        out = self._run(doc, [sig])
        self.assertEqual(out["candidates"][0]["recommend_quantity"], 0)

    def test_missing_timestamp_treated_as_fresh(self):
        sig = _sell(confidence=0.9)
        del sig["signal_date"]
        doc = {"_id": 1, "mode": "real", "candidates": [_candidate(qty=500)]}
        out = self._run(doc, [sig])
        self.assertEqual(out["candidates"][0]["recommend_quantity"], 0)


class SellConflictActionTest(unittest.TestCase):
    """只看卖出：买入/持有信号不触发阻断；不同标的互不影响。"""

    def _run(self, doc, signals):
        db = _FakeDB(doc)
        with mock.patch("backend.db.get_db", return_value=db), \
             mock.patch.object(sch, "get_config", return_value={"risk": {}}):
            _suppress_sold_candidates(signals, "real")
        return db.coll.doc

    def test_buy_signal_does_not_block(self):
        sig = _sell(confidence=0.9)
        sig["action"] = "买入"
        doc = {"_id": 1, "mode": "real", "candidates": [_candidate(qty=500)]}
        out = self._run(doc, [sig])
        self.assertEqual(out["candidates"][0]["recommend_quantity"], 500)

    def test_hold_signal_does_not_block(self):
        sig = _sell(confidence=0.9)
        sig["action"] = "持有"
        doc = {"_id": 1, "mode": "real", "candidates": [_candidate(qty=500)]}
        out = self._run(doc, [sig])
        self.assertEqual(out["candidates"][0]["recommend_quantity"], 500)

    def test_other_symbol_unaffected(self):
        """卖出的是 600001，候选是 600000 → 不阻断。"""
        doc = {"_id": 1, "mode": "real", "candidates": [_candidate(code="600000", qty=500)]}
        out = self._run(doc, [_sell(code="600001", confidence=0.9)])
        self.assertEqual(out["candidates"][0]["recommend_quantity"], 500)

    def test_code_normalisation_matches_markets(self):
        """600000 vs sh600000 视为同一标的。"""
        doc = {"_id": 1, "mode": "real", "candidates": [_candidate(code="600000", qty=500)]}
        out = self._run(doc, [_sell(code="sh600000", confidence=0.9)])
        self.assertEqual(out["candidates"][0]["recommend_quantity"], 0)

    def test_enum_action_value_supported(self):
        """action 是枚举而非字符串时也要识别。"""
        class _A:
            value = "卖出"
        sig = _sell(confidence=0.9)
        sig["action"] = _A()
        doc = {"_id": 1, "mode": "real", "candidates": [_candidate(qty=500)]}
        out = self._run(doc, [sig])
        self.assertEqual(out["candidates"][0]["recommend_quantity"], 0)


class SellConflictModeTest(unittest.TestCase):
    """不同模式各自读取自己的候选集，互不串味。"""

    def test_mode_scoped_documents(self):
        captured = {}

        class _DB:
            def __getitem__(self, name):
                class _C:
                    def find_one(self, flt, *a, **kw):
                        captured["mode"] = flt.get("mode")
                        return None
                return _C()

        with mock.patch("backend.db.get_db", return_value=_DB()), \
             mock.patch.object(sch, "get_config", return_value={"risk": {}}):
            _suppress_sold_candidates([_sell(confidence=0.9)], "sim")
            self.assertEqual(captured["mode"], "sim")
            _suppress_sold_candidates([_sell(confidence=0.9)], "real")
            self.assertEqual(captured["mode"], "real")

    def test_no_candidates_is_noop(self):
        doc = {"_id": 1, "mode": "real", "candidates": []}
        db = _FakeDB(doc)
        with mock.patch("backend.db.get_db", return_value=db), \
             mock.patch.object(sch, "get_config", return_value={"risk": {}}):
            _suppress_sold_candidates([_sell(confidence=0.9)], "real")
        self.assertEqual(db.coll.updates, [])

    def test_no_sell_signals_is_noop(self):
        doc = {"_id": 1, "mode": "real", "candidates": [_candidate(qty=500)]}
        out = self._run_no_signals(doc)
        self.assertEqual(out["candidates"][0]["recommend_quantity"], 500)

    def _run_no_signals(self, doc):
        db = _FakeDB(doc)
        with mock.patch("backend.db.get_db", return_value=db), \
             mock.patch.object(sch, "get_config", return_value={"risk": {}}):
            _suppress_sold_candidates([], "real")
        return db.coll.doc

    def test_mongo_unavailable_does_not_crash(self):
        """MongoDB 不可用（P0-1 场景）时冲突检查降级，但不能抛异常中断分析。"""
        with mock.patch("backend.db.get_db", return_value=None), \
             mock.patch.object(sch, "get_config", return_value={"risk": {}}):
            _suppress_sold_candidates([_sell(confidence=0.9)], "real")  # 不抛即通过


if __name__ == "__main__":
    unittest.main()
