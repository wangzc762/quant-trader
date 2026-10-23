"""「读不到」绝不能当成「没有」（2026-10-23）。

两条路径同一类问题：MySQL 抛错时静默返回空，调用方把空当成「空仓」继续
决策，输出一批看起来正常的信号——
  1. `_run_pre_market_impl` 实盘分支用非 strict 的 `get_holdings()`：有持仓
     被当成没持仓 → 卖出全被降级成持有、仓位按空账户算成 0。
  2. `RiskEngine._check_sell` 查询失败时直接 `return True, None`：把「不知道
     有没有持仓」当成「可以卖」。
"""

import sys
import types
import unittest
from unittest.mock import patch

# 本地环境没装 fastapi，`backend.ws` 导入会失败；真实运行在容器里。
if "backend.ws" not in sys.modules:
    _ws = types.ModuleType("backend.ws")
    _ws.broadcast = lambda *a, **k: None
    sys.modules["backend.ws"] = _ws

from backend import scheduler
from backend.engine.risk import RiskEngine
from backend.models import Action, Signal


def _sig(action=Action.SELL, code="510880"):
    return Signal(stock_code=code, action=action, confidence=0.8,
                  risk_score=0.5, reasoning="测试")


class RealHoldingsUnavailableTest(unittest.TestCase):
    def test_pre_market_raises_when_holdings_unreadable(self):
        with patch("backend.mysql_db.get_holdings",
                   side_effect=RuntimeError("Access denied")), \
             patch("backend.mysql_db.get_account_summary", return_value=None):
            with self.assertRaises(RuntimeError):
                scheduler._run_pre_market_impl("real", manual=False, fast=True)

    def test_pre_market_raises_when_summary_unreadable(self):
        with patch("backend.mysql_db.get_holdings", return_value=[]), \
             patch("backend.mysql_db.get_account_summary", return_value=None):
            with self.assertRaises(RuntimeError) as ctx:
                scheduler._run_pre_market_impl("real", manual=False, fast=True)
        self.assertIn("实盘账户数据不可用", str(ctx.exception))

    def test_pre_market_holdings_uses_strict(self):
        import inspect
        src = inspect.getsource(scheduler._run_pre_market_impl)
        self.assertIn("get_holdings(strict=True)", src)

    def test_check_sell_blocks_when_query_fails(self):
        engine = RiskEngine()
        with patch("backend.mysql_db.get_holdings",
                   side_effect=RuntimeError("Access denied")):
            passed, reason = engine._check_sell(_sig(), mode="real")
        self.assertFalse(passed)
        self.assertIn("无法确认可卖数量", reason)


if __name__ == "__main__":
    unittest.main(verbosity=2)
