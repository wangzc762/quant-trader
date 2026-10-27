"""复盘命中率必须能区分「真成交」与「假设成交」。

背景：实盘目前只出建议、从不下单（执行分支条件是 mode == "sim"），而 signal_review
对所有信号一律按「信号日开盘价全额成交」算前向收益。于是看板上的「买入胜率 52%」
描述的是从未发生过的交易，还省掉了费用与滑点。
"""
import unittest
from unittest import mock

import pandas as pd


def _bars():
    return pd.DataFrame({
        "date": [f"2026-08-{d:02d}" for d in range(1, 21)],
        "close": [10 + i * 0.1 for i in range(20)],
    })


def _row(code, action, exec_status=None, mode="sim", conf=0.8, decision_stage=None,
         decision_status=None):
    r = {"stock_code": code, "action": action, "confidence": conf,
         "created_at": "2026-08-05 09:00:00", "mode": mode,
         "reasoning": "[快速分析] 技术评分 0.7"}
    if exec_status is not None:
        r["exec_status"] = exec_status
    if decision_stage is not None:
        r["decision_stage"] = decision_stage
    if decision_status is not None:
        r["decision_status"] = decision_status
    return r


def _review(rows):
    from backend.engine import bar_store, signal_review
    with mock.patch("backend.storage.list_signals", return_value=rows), \
            mock.patch.object(bar_store, "load_bars", return_value=_bars()):
        return signal_review.review(days=5, limit=100, save=False)


class ExecutionAwarenessTest(unittest.TestCase):
    def test_blocked_signal_is_not_counted_as_unknown(self):
        """风控拦下的信号从来没打算下单，不该混进「无法判断是否成交」。"""
        out = _review([
            _row("600010", "买入", decision_stage="blocked", mode="real"),
            _row("600011", "卖出", decision_status="风控拦截：大盘防御", mode="real"),
            _row("600012", "买入"),                      # 真的没有台账
        ])
        ex = out["execution"]
        self.assertEqual(ex["blocked"], 2)
        self.assertEqual(ex["unknown"], 1)

    def test_label_normalisation(self):
        from backend.engine.signal_review import _exec_label
        self.assertEqual(_exec_label("Filled "), "filled")
        self.assertEqual(_exec_label("not_executed"), "not_executed")
        self.assertEqual(_exec_label("rejected"), "rejected")
        self.assertEqual(_exec_label(None), "unknown")
        self.assertEqual(_exec_label(""), "unknown")
        self.assertEqual(_exec_label("weird"), "unknown")

    def test_counts_split_by_execution(self):
        out = _review([
            _row("600000", "买入", exec_status="filled"),
            _row("600001", "买入", exec_status="rejected"),
            _row("600002", "买入", exec_status="not_executed", mode="real"),
            _row("600003", "卖出"),                      # 历史遗留：没有该列
        ])
        ex = out["execution"]
        self.assertEqual(ex["filled"], 1)
        self.assertEqual(ex["rejected"], 1)
        self.assertEqual(ex["not_executed"], 1)
        self.assertEqual(ex["unknown"], 1)
        self.assertEqual(ex["unexecuted"], 2)
        self.assertIn("未成交", ex["basis"])

    def test_caveat_when_some_signals_never_executed(self):
        out = _review([
            _row("600000", "买入", exec_status="filled"),
            _row("600001", "买入", exec_status="not_executed", mode="real"),
        ])
        self.assertIsNotNone(out["execution_caveat"])
        self.assertIn("实盘根本没下单", out["execution_caveat"])
        # 命中率数字本身仍然照算（口径另行说明），不能被悄悄改掉
        self.assertIsNotNone(out["overall"]["hit_rate"])

    def test_no_caveat_when_all_filled(self):
        out = _review([
            _row("600000", "买入", exec_status="filled"),
            _row("600001", "卖出", exec_status="filled"),
        ])
        self.assertIsNone(out["execution_caveat"])
        self.assertEqual(out["execution"]["unexecuted"], 0)

    def test_caveat_when_ledger_missing(self):
        """早期记录没有 exec_status：不能默认算成交。"""
        out = _review([_row("600000", "买入"), _row("600001", "卖出")])
        self.assertEqual(out["execution"]["unknown"], 2)
        self.assertIn("无成交台账", out["execution_caveat"])
        self.assertIn("不代表真实战绩", out["execution_caveat"])

    def test_recent_rows_carry_exec_status(self):
        out = _review([_row("600000", "买入", exec_status="filled")])
        self.assertEqual(out["recent"][0]["exec_status"], "filled")


class RealModeLedgerTest(unittest.TestCase):
    """实盘通过但不下单的信号，台账必须写 not_executed。"""

    def test_record_execution_accepts_explicit_status(self):
        from backend import scheduler
        sig = {"stock_code": "510050", "action": "买入", "mode": "real"}
        with mock.patch("backend.storage.update_signal_execution") as upd:
            scheduler._record_execution(sig, 42, None,
                                        "实盘模式不下单（仅生成建议）",
                                        status="not_executed")
        self.assertEqual(sig["exec_status"], "not_executed")
        upd.assert_called_once()
        self.assertEqual(upd.call_args[0][1], "not_executed")

    def test_real_execution_branch_exists(self):
        from pathlib import Path
        src = Path("backend/scheduler.py").read_text(encoding="utf-8")
        self.assertIn('elif mode == "real" and passed', src)


class LatestSchemaTest(unittest.TestCase):
    """落库的复盘可能是旧口径，读的时候不能直接返回。"""

    def _latest_with(self, doc):
        from backend.engine import signal_review
        fake = mock.Mock()
        fake.find_one.return_value = doc
        db = {"signal_review": fake}
        with mock.patch("backend.db.get_db", return_value=db), \
                mock.patch.object(signal_review, "review",
                                  return_value={"available": True,
                                                "execution": {}}) as rv:
            out = signal_review.latest()
        return out, rv

    def test_old_payload_is_recomputed(self):
        out, rv = self._latest_with({"available": True, "scored": 24})
        rv.assert_called_once()
        self.assertIn("execution", out)

    def test_new_payload_is_returned_as_is(self):
        # 新口径要求 execution / by_regime / by_type / blocked / lessons 五个分块都在
        # （by_type 是 2026-10-26 加的类型分桶，blocked 是同日的风控拦截复盘，
        # lessons 是同日的「几句结论」），且口径版本必须是当前版本。
        from backend.engine import signal_review as _sr
        out, rv = self._latest_with({"available": True, "execution": {},
                                     "by_regime": {}, "by_type": {},
                                     "blocked": {}, "lessons": [],
                                     "schema_version": _sr.SCHEMA_VERSION,
                                     "scored": 24})
        rv.assert_not_called()
        self.assertEqual(out["scored"], 24)


if __name__ == "__main__":
    unittest.main(verbosity=2)
