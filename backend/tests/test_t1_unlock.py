"""T+1 解锁时机与加仓 buy_date 的回归测试。

背景：t1_unlock() 原来只挂在盘后 run_post_market() 里，于是昨天买的仓位在
今天盘前仍是「可卖 0」，止损卖单被记成「T+1 未解禁」跳过 —— T+1 被拖成 T+2。
另外加仓时 buy_date 沿用老值，盘后解锁会把当天新买的份额一起放开。
"""
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import backend.storage as st


class T1UnlockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()) / "t1.db"
        import importlib
        with patch.dict("os.environ", {"QUANT_DB_PATH": str(self.tmp)}):
            importlib.reload(st)
        import backend.engine.paper as paper_mod
        importlib.reload(paper_mod)
        self.paper_mod = paper_mod
        self.paper = paper_mod.PaperEngine()
        st.init_account(1_000_000)

    def tearDown(self):
        st._SCHEMA_READY = False

    def _pos(self, code):
        return next((p for p in st.list_positions() if p["stock_code"] == code), None)

    def test_yesterday_position_unlocked_for_todays_pre_market(self):
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        st.upsert_position("510050", 1000, 0, 3.0, yesterday)
        self.paper.t1_unlock()
        p = self._pos("510050")
        self.assertEqual(p["available"], 1000, "昨天买的今天必须可卖")
        self.assertEqual(p["buy_date"], yesterday, "解锁不该改 buy_date")

    def test_today_position_stays_locked(self):
        st.upsert_position("510050", 1000, 0, 3.0, date.today().isoformat())
        self.paper.t1_unlock()
        self.assertEqual(self._pos("510050")["available"], 0)

    def test_add_position_keeps_old_shares_available(self):
        """加仓：老仓今天可卖、新买的不可卖；buy_date 变成今天。"""
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        st.upsert_position("510050", 1000, 1000, 3.0, yesterday)
        # 撮合细节由 paper 的单元测试覆盖，这里只验 storage 语义：
        st.upsert_position("510050", 1500, 1000, 3.0, date.today().isoformat())
        p = self._pos("510050")
        self.assertEqual(p["available"], 1000)
        self.assertEqual(p["buy_date"], date.today().isoformat())

    def test_pre_market_unlocks_before_sell_judgement(self):
        """源码顺序：解锁必须早于止损扫描/逐只分析。"""
        src = Path("backend/scheduler.py").read_text(encoding="utf-8")
        unlock = src.index("paper.t1_unlock()", src.index("def _run_pre_market_impl"))
        stop = src.index("risk.generate_stop_signals()", unlock)
        self.assertLess(unlock, stop, "t1_unlock 必须在止损扫描之前")


if __name__ == "__main__":
    unittest.main(verbosity=2)
