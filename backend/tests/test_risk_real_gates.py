"""实盘风控的两条硬边界：熔断的数据时效、空仓卖出的降级。

背景（2026-10-20）：一封实盘邮件里出现两个「卖出」信号，而账户当时空仓。
追下去发现两件事：

1. 单日亏损熔断拿 `daily_profit_loss` 的最后两条记录当「昨日 / 今日」，
   但 `get_daily_pnl(days=2)` 的 days 是「取几条」不是「取几天」；实盘
   空仓后 `price_sync.record_today_pnl` 不再写行，最后两条停在
   2026-07-17(2888.8) 与 2026-08-28(1632.4)，算出 -43.5% 的假单日亏损，
   把之后所有实盘**买入**永久挡掉。
2. 「未持有」检查排在熔断之后，于是空仓卖出被记成「实盘单日亏损超限」，
   原因与事实不符，用户看到的提示是错的。

修法：熔断只在「今天确有市值记录」且「上一条在相邻交易日内」时判定；
卖出先验「有没有东西可卖」，熔断只拦新开仓；空仓卖出在信号层降为持有。

跑法：docker exec quant-backend python -m unittest discover backend/tests -v
"""
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch


def _fake_ws():
    """本地没装 fastapi，`backend.ws` 导入会失败；给个假模块顶上。"""
    import sys
    from unittest import mock
    return mock.patch.dict(sys.modules, {"backend.ws": mock.MagicMock()})

from backend.engine import signal_history
from backend.engine.risk import RiskEngine
from backend.models import Action, Signal


def _sig(action=Action.BUY, code="511130", conf=0.9):
    return Signal(stock_code=code, action=action, confidence=conf,
                  risk_score=0.5, reasoning="测试")


def _pnl(day, value):
    return {"record_date": day, "total_value": value}


def _equity(day, value):
    return {"record_date": day, "total_assets": value}


class DailyLossFreshnessTest(unittest.TestCase):
    """没有当日数据就不判当日亏损 —— 宁可不熔断，也不误杀。"""

    def setUp(self):
        self.engine = RiskEngine()

    def _triggered(self, records):
        # 权益快照是首选基准，这里让它在本地测试里「不存在」，专门验旧口径
        with patch("backend.mysql_db.get_daily_equity", return_value=[]), \
             patch("backend.mysql_db.get_daily_pnl", return_value=records):
            return self.engine._daily_loss_triggered_real({})

    def test_stale_records_do_not_trigger(self):
        # 生产实际的两条记录：两个月前，中间还断了 42 天
        recs = [_pnl(date(2026, 7, 17), 2888.8), _pnl(date(2026, 8, 28), 1632.4)]
        self.assertFalse(self._triggered(recs), "陈旧记录不能算成单日亏损")

    def test_today_vs_yesterday_triggers(self):
        today = date.today()
        recs = [_pnl(today - timedelta(days=1), 10000.0), _pnl(today, 9500.0)]
        self.assertTrue(self._triggered(recs))

    def test_small_drop_does_not_trigger(self):
        today = date.today()
        recs = [_pnl(today - timedelta(days=1), 10000.0), _pnl(today, 9950.0)]
        self.assertFalse(self._triggered(recs))

    def test_weekend_gap_still_triggers(self):
        # 周一 vs 上周五：间隔 3 天，仍是相邻交易日
        today = date.today()
        recs = [_pnl(today - timedelta(days=3), 10000.0), _pnl(today, 9000.0)]
        self.assertTrue(self._triggered(recs))

    def test_big_gap_does_not_trigger(self):
        today = date.today()
        recs = [_pnl(today - timedelta(days=10), 10000.0), _pnl(today, 5000.0)]
        self.assertFalse(self._triggered(recs), "中间缺了 10 天，不是相邻交易日")

    def test_single_record_does_not_trigger(self):
        self.assertFalse(self._triggered([_pnl(date.today(), 10000.0)]))

    def test_unparseable_date_does_not_trigger(self):
        recs = [_pnl("坏日期", 1.0), _pnl(date.today(), 10000.0)]
        self.assertFalse(self._triggered(recs))

    def test_zero_yesterday_value_does_not_trigger(self):
        today = date.today()
        recs = [_pnl(today - timedelta(days=1), 0.0), _pnl(today, 10000.0)]
        self.assertFalse(self._triggered(recs))


class DailyEquityBasisTest(unittest.TestCase):
    """空仓期也要有当日基准：账户权益优先于「逐股市值」。

    实盘空仓时 `daily_profit_loss` 一行都不写，熔断因此永远拿不到当日
    基准 —— 这是 fail-open。权益快照（现金 + 市值）在空仓时仍有值。
    """

    def setUp(self):
        self.engine = RiskEngine()

    def _triggered(self, equity=(), pnl=()):
        with patch("backend.mysql_db.get_daily_equity", return_value=list(equity)), \
             patch("backend.mysql_db.get_daily_pnl", return_value=list(pnl)):
            return self.engine._daily_loss_triggered_real({})

    def test_flat_account_equity_is_judged(self):
        today = date.today()
        eq = [_equity(today - timedelta(days=1), 5582.36),
              _equity(today, 5582.36)]
        self.assertFalse(self._triggered(equity=eq), "空仓 + 权益不变 = 没亏")

    def test_equity_drop_triggers_without_holdings_rows(self):
        today = date.today()
        eq = [_equity(today - timedelta(days=1), 10000.0),
              _equity(today, 9000.0)]
        self.assertTrue(self._triggered(equity=eq, pnl=[]),
                        "权益基准不依赖「当前持仓」行")

    def test_equity_preferred_over_stale_pnl(self):
        today = date.today()
        eq = [_equity(today - timedelta(days=1), 10000.0),
              _equity(today, 9950.0)]
        stale = [_pnl(date(2026, 7, 17), 2888.8), _pnl(today, 1632.4)]
        self.assertFalse(self._triggered(equity=eq, pnl=stale),
                         "有新鲜权益时不能回退到旧市值算法")

    def test_missing_today_equity_falls_back_to_pnl(self):
        today = date.today()
        eq = [_equity(today - timedelta(days=2), 10000.0)]  # 没有今天
        pnl = [_pnl(today - timedelta(days=1), 10000.0),
               _pnl(today, 9500.0)]
        self.assertTrue(self._triggered(equity=eq, pnl=pnl))

    def test_yesterday_crash_blocks_today_without_today_row(self):
        # 盘前 08:50 出买入建议时，今天不可能已有权益记录；
        # 这时必须按「最近一个已收盘交易日」判断，否则这道闸永远失效。
        today = date.today()
        eq = [_equity(today - timedelta(days=2), 10000.0),
              _equity(today - timedelta(days=1), 8000.0)]
        self.assertTrue(self._triggered(equity=eq))

    def test_yesterday_mild_drop_does_not_block(self):
        today = date.today()
        eq = [_equity(today - timedelta(days=2), 10000.0),
              _equity(today - timedelta(days=1), 9900.0)]
        self.assertFalse(self._triggered(equity=eq))

    def test_no_basis_at_all_does_not_trigger(self):
        self.assertFalse(self._triggered())


class EquitySnapshotTest(unittest.TestCase):
    """盘后写快照：空仓也必须写，否则熔断又没基准。"""

    def test_flat_account_still_writes_equity(self):
        from backend.engine import price_sync

        with patch("backend.mysql_db.get_holdings", return_value=[]), \
             patch("backend.mysql_db.get_account_summary",
                   return_value={"available_cash": 5582.36,
                                 "total_current_value": 0}), \
             patch("backend.mysql_db.upsert_daily_equity",
                   return_value=True) as up, \
             patch("backend.mysql_db.upsert_daily_pnl") as pnl:
            price_sync.record_today_pnl()
        up.assert_called_once()
        kwargs = up.call_args.kwargs
        self.assertAlmostEqual(kwargs["total_assets"], 5582.36)
        self.assertAlmostEqual(kwargs["market_value"], 0.0)
        self.assertEqual(kwargs["holdings_count"], 0)
        pnl.assert_not_called()

    def test_holdings_equity_equals_cash_plus_value(self):
        from backend.engine import price_sync

        holding = {"stock_code": "600519", "module": "手动", "current_price": 1500.0,
                   "count": 100, "current_amount": 150000.0, "cost_amount": 140000.0}
        with patch("backend.mysql_db.get_holdings", return_value=[holding]), \
             patch("backend.mysql_db.get_account_summary",
                   return_value={"available_cash": 5000.0,
                                 "total_current_value": 150000.0}), \
             patch("backend.mysql_db.upsert_daily_equity",
                   return_value=True) as up, \
             patch("backend.mysql_db.upsert_daily_pnl"):
            price_sync.record_today_pnl()
        kwargs = up.call_args.kwargs
        self.assertAlmostEqual(kwargs["total_assets"], 155000.0)


class SellBeforeBreakerTest(unittest.TestCase):
    """空仓卖出的理由必须说真话；熔断只拦新开仓。"""

    def setUp(self):
        self.engine = RiskEngine()
        self._saved = (RiskEngine._check_tradable,
                       RiskEngine._check_market_regime,
                       RiskEngine._daily_loss_triggered_real)
        RiskEngine._check_tradable = lambda self, s: (True, None)
        RiskEngine._check_market_regime = lambda self: (True, None)

    def tearDown(self):
        (RiskEngine._check_tradable,
         RiskEngine._check_market_regime,
         RiskEngine._daily_loss_triggered_real) = self._saved

    def test_unheld_sell_reason_is_truthful_even_if_breaker_armed(self):
        RiskEngine._daily_loss_triggered_real = lambda self, s: True
        ok, why = self.engine.check_signal_real(_sig(Action.SELL), [], {})
        self.assertFalse(ok)
        self.assertIn("未持有", why)
        self.assertNotIn("单日亏损", why,
                         "空仓卖出不能被记成单日亏损超限")

    def test_breaker_blocks_buy(self):
        RiskEngine._daily_loss_triggered_real = lambda self, s: True
        ok, why = self.engine.check_signal_real(
            _sig(Action.BUY), [],
            {"available_cash": 1e6, "total_investment": 1e6})
        self.assertFalse(ok)
        self.assertIn("停止买入", why)

    def test_breaker_does_not_block_held_sell(self):
        """熔断拦住卖出会把人锁在下跌里。"""
        RiskEngine._daily_loss_triggered_real = lambda self, s: True
        holdings = [{"stock_code": "511130", "count": 100, "avg_cost": 100.0}]
        ok, why = self.engine.check_signal_real(_sig(Action.SELL), holdings, {})
        self.assertTrue(ok, f"熔断不该拦卖出：{why}")

    def test_held_sell_passes(self):
        RiskEngine._daily_loss_triggered_real = lambda self, s: False
        holdings = [{"stock_code": "511130", "count": 100, "avg_cost": 100.0}]
        ok, why = self.engine.check_signal_real(_sig(Action.SELL), holdings, {})
        self.assertTrue(ok, why)

    def test_hold_signal_always_passes(self):
        RiskEngine._daily_loss_triggered_real = lambda self, s: True
        ok, why = self.engine.check_signal_real(_sig(Action.HOLD, conf=0.1), [], {})
        self.assertTrue(ok, why)


class UnheldSellDowngradeTest(unittest.TestCase):
    """空仓卖出在信号层降为持有：不再进邮件的买卖信号区。"""

    def test_unheld_sell_becomes_hold(self):
        action, note = signal_history.downgrade_unheld_sell("卖出", False)
        self.assertEqual(action, "持有")
        self.assertIn("未持有", note)

    def test_held_sell_kept(self):
        self.assertEqual(signal_history.downgrade_unheld_sell("卖出", True),
                         ("卖出", ""))

    def test_buy_and_hold_untouched(self):
        for a in ("买入", "持有"):
            self.assertEqual(signal_history.downgrade_unheld_sell(a, False),
                             (a, ""))

    def test_enum_action_supported(self):
        """踩过坑：传 Action 枚举时 str() 是 "Action.SELL"。"""
        action, note = signal_history.downgrade_unheld_sell(Action.SELL, False)
        self.assertEqual(action, "持有")
        self.assertTrue(note)

    # ── 接线：调度器必须按真实仓位判定，且实盘/模拟同口径 ──────────
    def test_scheduler_uses_real_positions_not_watchlist(self):
        """sim 的 fixed_stocks 是自选股，不是持仓 —— 拿它判持仓会永远「持有」。"""
        src = (Path(__file__).resolve().parents[1] / "scheduler.py").read_text(encoding="utf-8")
        self.assertIn("position_codes", src)
        self.assertIn("storage.list_positions()", src)
        self.assertIn("_norm_code(code) in position_codes", src)
        self.assertNotIn("_norm_code(code) in holding_codes", src)

    def test_scheduler_applies_downgrade_to_both_modes(self):
        """实盘与模拟都该降级：模拟空仓时「卖出」同样没有执行含义。"""
        src = (Path(__file__).resolve().parents[1] / "scheduler.py").read_text(encoding="utf-8")
        self.assertNotIn('mode == "real" and signal.action == Action.SELL', src)
        self.assertIn("if signal.action == Action.SELL:", src)


class StopScanTest(unittest.TestCase):
    """止损扫描必须记账：既有持仓又取不到现价时，等于那只没在监控。"""

    def _holdings(self):
        return [
            {"stock_code": "600519", "avg_cost": 1500.0, "count": 100},
            {"stock_code": "000858", "avg_cost": 150.0, "count": 200},
        ]

    def test_unpriced_holding_is_recorded(self):
        with patch("backend.engine.risk.get_batch_prices",
                   return_value={"600519": 1400.0}):
            engine = RiskEngine()
            engine.generate_stop_signals_real(self._holdings())
        scan = engine.stop_scan
        self.assertEqual(scan["holdings"], 2)
        self.assertEqual(scan["priced"], 1)
        self.assertEqual(scan["unpriced"], ["000858"])

    def test_all_priced_leaves_no_unpriced(self):
        with patch("backend.engine.risk.get_batch_prices",
                   return_value={"600519": 1600.0, "000858": 160.0}):
            engine = RiskEngine()
            engine.generate_stop_signals_real(self._holdings())
        self.assertEqual(engine.stop_scan["unpriced"], [])
        self.assertEqual(engine.stop_scan["priced"], 2)

    def test_cost_missing_is_separated_from_unpriced(self):
        holdings = [{"stock_code": "600519", "avg_cost": 0, "count": 100}]
        with patch("backend.engine.risk.get_batch_prices", return_value={}):
            engine = RiskEngine()
            engine.generate_stop_signals_real(holdings)
        self.assertEqual(engine.stop_scan["cost_missing"], ["600519"])
        self.assertEqual(engine.stop_scan["unpriced"], [])

    def test_empty_holdings_scans_nothing(self):
        engine = RiskEngine()
        self.assertEqual(engine.generate_stop_signals_real([]), [])
        self.assertEqual(engine.stop_scan["holdings"], 0)

    def test_stale_fallback_price_is_labelled(self):
        """实时行情缺失、退回持仓表价格时：照做决策，但要说清是非实时价。

        2026-10-23 审计：回退值可能是几分钟前，也可能停在上一个交易日，原先
        理由里统一写「现价」，让陈旧价冒充实时价。
        """
        holdings = [{"stock_code": "600519", "avg_cost": 1500.0, "count": 100,
                     "current_price": 1300.0}]
        with patch("backend.engine.risk.get_batch_prices", return_value={}):
            engine = RiskEngine()
            sigs = engine.generate_stop_signals_real(holdings)
        self.assertEqual(engine.stop_scan["stale"], ["600519"])
        self.assertEqual(engine.stop_scan["unpriced"], [])
        self.assertEqual(engine.stop_scan["priced"], 1)
        self.assertEqual(len(sigs), 1)
        self.assertIn("非实时", sigs[0].reasoning)

    def test_live_price_is_not_marked_stale(self):
        holdings = [{"stock_code": "600519", "avg_cost": 1500.0, "count": 100,
                     "current_price": 999.0}]
        with patch("backend.engine.risk.get_batch_prices",
                   return_value={"600519": 1300.0}):
            engine = RiskEngine()
            sigs = engine.generate_stop_signals_real(holdings)
        self.assertEqual(engine.stop_scan["stale"], [])
        self.assertEqual(len(sigs), 1)
        self.assertIn("1300.00", sigs[0].reasoning)
        self.assertNotIn("999.00", sigs[0].reasoning)

    def test_run_price_sync_records_the_scan(self):
        """扫描账本要进阶段明细，否则台账里只看到 stops=ok。"""
        src = (Path(__file__).resolve().parents[1] / "scheduler.py").read_text(encoding="utf-8")
        self.assertIn('result["stops_scan"] = _check_intraday_stops()', src)

    def test_intraday_stops_reports_unpriced_alert(self):
        """有持仓取不到现价 → `risk:stop_unpriced:real` 告警。

        模拟盘台账是生产共享库：本地/生产跑过模拟单之后，`_check_intraday_stops`
        会先扫模拟持仓、先发 `:sim` 告警，把这里的 `emitted[0]` 顶掉。本用例只
        关心实盘口径，显式清空模拟持仓。
        """
        from backend import scheduler as sch
        emitted = []
        with _fake_ws(), \
                patch("backend.storage.list_positions", return_value=[]), \
                patch("backend.mysql_db.is_available", return_value=True), \
                patch("backend.mysql_db.get_holdings",
                      return_value=[{"stock_code": "600519", "avg_cost": 1500.0,
                                     "count": 100}]), \
                patch("backend.engine.risk.get_batch_prices", return_value={}), \
                patch("backend.alerts.emit",
                      side_effect=lambda a: emitted.extend(a) or a), \
                patch("backend.alerts.resolve", return_value=[]):
            scan = sch._check_intraday_stops()
        self.assertEqual(scan["unpriced"], ["600519"])
        self.assertTrue(emitted, "取不到现价必须告警")
        self.assertEqual(emitted[0].key, "risk:stop_unpriced:real")

    def test_intraday_stops_resolves_when_all_priced(self):
        from backend import scheduler as sch
        resolved = []
        with _fake_ws(), \
                patch("backend.storage.list_positions", return_value=[]), \
                patch("backend.mysql_db.is_available", return_value=True), \
                patch("backend.mysql_db.get_holdings",
                      return_value=[{"stock_code": "600519", "avg_cost": 1500.0,
                                     "count": 100}]), \
                patch("backend.engine.risk.get_batch_prices",
                      return_value={"600519": 1700.0}), \
                patch("backend.alerts.emit", return_value=[]), \
                patch("backend.alerts.resolve",
                      side_effect=lambda k: resolved.extend(k) or k):
            scan = sch._check_intraday_stops()
        self.assertEqual(scan["unpriced"], [])
        self.assertIn("risk:stop_unpriced:real", resolved)


class SimStopScanTest(unittest.TestCase):
    """模拟盘的止损扫描也要记账 —— 与实盘同口径。

    原来的模拟盘 `if not price: continue` 静默跳过：那只持仓既不会被止损，
    也不会在台账里留下任何痕迹，等于「今天没触发止损」和「今天没扫到」长得
    一模一样。
    """

    def _positions(self):
        return [
            {"stock_code": "600519", "cost_price": 1500.0, "quantity": 100},
            {"stock_code": "000858", "cost_price": 150.0, "quantity": 200},
        ]

    def test_unpriced_position_is_recorded(self):
        with patch("backend.engine.risk.storage.list_positions",
                   return_value=self._positions()), \
                patch("backend.engine.risk.get_batch_prices",
                      return_value={"600519": 1400.0}):
            engine = RiskEngine()
            engine.generate_stop_signals()
        self.assertEqual(engine.stop_scan["holdings"], 2)
        self.assertEqual(engine.stop_scan["priced"], 1)
        self.assertEqual(engine.stop_scan["unpriced"], ["000858"])

    def test_cost_missing_is_recorded(self):
        positions = [{"stock_code": "600519", "cost_price": 0, "quantity": 100}]
        with patch("backend.engine.risk.storage.list_positions", return_value=positions), \
                patch("backend.engine.risk.get_batch_prices", return_value={}):
            engine = RiskEngine()
            engine.generate_stop_signals()
        self.assertEqual(engine.stop_scan["cost_missing"], ["600519"])
        self.assertEqual(engine.stop_scan["unpriced"], [])

    def test_garbage_cost_does_not_crash(self):
        """成本价是字符串垃圾时不能把整轮扫描炸掉（原来会 TypeError）。"""
        positions = [{"stock_code": "600519", "cost_price": "abc", "quantity": 100}]
        with patch("backend.engine.risk.storage.list_positions", return_value=positions), \
                patch("backend.engine.risk.get_batch_prices",
                      return_value={"600519": 1500.0}):
            engine = RiskEngine()
            self.assertEqual(engine.generate_stop_signals(), [])
        self.assertEqual(engine.stop_scan["cost_missing"], ["600519"])

    def test_stop_loss_still_fires(self):
        """加了账本不能改变行为：跌破止损线照样出卖出信号。"""
        positions = [{"stock_code": "600519", "cost_price": 100.0, "quantity": 100}]
        with patch("backend.engine.risk.storage.list_positions", return_value=positions), \
                patch("backend.engine.risk.get_batch_prices",
                      return_value={"600519": 80.0}):
            engine = RiskEngine()
            engine.stop_loss_mode = "pct"
            engine.stop_loss_pct = 0.08
            sigs = engine.generate_stop_signals()
        self.assertEqual(len(sigs), 1)
        self.assertEqual(sigs[0].action, Action.SELL)
        self.assertEqual(engine.stop_scan["priced"], 1)

    def test_empty_positions_scans_nothing(self):
        with patch("backend.engine.risk.storage.list_positions", return_value=[]):
            engine = RiskEngine()
            self.assertEqual(engine.generate_stop_signals(), [])
        self.assertEqual(engine.stop_scan["holdings"], 0)

    def test_pre_market_result_carries_the_scan(self):
        """扫描账本要回到 run_pre_market 的返回值里，否则只存在日志里。"""
        src = (Path(__file__).resolve().parents[1] / "scheduler.py").read_text(encoding="utf-8")
        self.assertIn('"stop_scan": dict(getattr(risk, "stop_scan", {}) or {})', src)


if __name__ == "__main__":
    unittest.main()
