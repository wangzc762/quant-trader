"""研究引擎指标口径金标（backend/research/backtest.py::BacktestEngine._summarize）。

背景：主引擎 `backend/engine/backtest.py::_calc_metrics` 的 Sharpe / 胜率 /
盈亏比口径已修正（HANDOFF.md §31），但独立研究引擎仍是旧口径——胜率分母用
「全部卖出单」，且 `pnl == 0` 被算进亏损。研究引擎的 summary 会写进研究台账
（`backend/research/store.py`）和 `data/reports/backtest/*.json`，口径错一次，
之后所有对照读数都不可信。

本文件**不联网、不连库**：直接构造引擎对象并注入 `equity_curve` / `trade_log`，
只跑纯计算。期望值全部手算后写死，不复制实现里的公式。
"""
import math
import unittest
from datetime import date

from backend.research import backtest as bt

INITIAL_CASH = 100_000.0


def _trade(side, price, quantity=100, code="600519", cost=0.0,
           day="2026-09-01"):
    """构造一条与引擎 `_buy` / `_sell` 同构的成交记录。"""
    return {
        "date": day, "code": code, "side": side,
        "quantity": quantity, "price": price,
        "amount": round(price * quantity, 2), "cost": cost,
    }


def _round_trip(code, buy_price, sell_price, quantity=100):
    """一买一卖。引擎的 pnl = (卖价 - 同标的上一次买价) * 数量 - 卖出费用。"""
    return [_trade("buy", buy_price, quantity, code),
            _trade("sell", sell_price, quantity, code)]


def _summary(trades, curve=(INITIAL_CASH, INITIAL_CASH)):
    """注入成交与净值曲线后直接调 `_summarize`（不跑 run、不读行情）。"""
    cfg = bt.BacktestConfig(as_of_date="2026-09-16", initial_cash=INITIAL_CASH,
                            universe=("600519",))
    # data 传非空占位符：__init__ 里 `data or DataView(...)` 会因此跳过默认
    # provider，整个用例不碰 K 线库。
    engine = bt.BacktestEngine(cfg, strategy=lambda *_: None, data=object())
    engine.equity_curve = [
        {"date": f"2026-09-{i + 1:02d}", "equity": v, "cash": v, "positions": 0}
        for i, v in enumerate(curve)
    ]
    engine.trade_log = list(trades)
    days = [date(2026, 9, 1)] * len(curve)
    return engine._summarize(days)["summary"]


class WinRateTest(unittest.TestCase):
    """胜率分母只算已决出胜负的卖出单，保本单单独计数。"""

    def test_breakeven_excluded_from_denominator(self):
        """[+100, 0, -100] → 1 胜 1 负 1 平 → 0.5。

        旧口径 `wins / len(sells)` 会得到 1/3 ≈ 0.3333：保本单被当成亏损单，
        既压低了胜率，又让人以为策略比实际差。
        """
        trades = (_round_trip("600519", 10.0, 11.0)      # +100
                  + _round_trip("000001", 10.0, 10.0)    # 0（保本）
                  + _round_trip("512690", 10.0, 9.0))    # -100
        m = _summary(trades)
        self.assertEqual(m["win_rate"], 0.5)
        self.assertEqual(m["breakeven_trades"], 1)
        self.assertEqual(m["sell_count"], 3)
        self.assertEqual(m["profit_loss_ratio"], 1.0)
        # 保本笔数紧跟 sell_count：三个互斥桶（胜/负/平）要能挨着读
        keys = list(m)
        self.assertEqual(keys.index("breakeven_trades"),
                         keys.index("sell_count") + 1)

    def test_all_breakeven_has_zero_win_rate(self):
        """全保本：没有胜负样本 → 胜率 0（分母 0 不抛 ZeroDivisionError）。"""
        trades = (_round_trip("600519", 10.0, 10.0)
                  + _round_trip("000001", 20.0, 20.0)
                  + _round_trip("512690", 5.0, 5.0))
        m = _summary(trades)
        self.assertEqual(m["win_rate"], 0.0)
        self.assertEqual(m["profit_loss_ratio"], 0.0)
        self.assertEqual(m["breakeven_trades"], 3)
        self.assertEqual(m["sell_count"], 3)

    def test_no_sell_is_zero_not_inf(self):
        """一单都没卖：胜率 0、盈亏比 0（"没有盈利单"分支，不是 inf）。"""
        m = _summary([_trade("buy", 10.0)])
        self.assertEqual(m["win_rate"], 0.0)
        self.assertEqual(m["profit_loss_ratio"], 0.0)
        self.assertEqual(m["breakeven_trades"], 0)
        self.assertEqual(m["sell_count"], 0)


class ProfitLossRatioTest(unittest.TestCase):
    """`profit_loss_ratio` 是总盈亏比（总盈利/总亏损），不是平均盈亏比。"""

    def test_all_win_is_inf(self):
        """一笔亏损都没有：分母为 0，记 inf（与主引擎 profit_factor 一致）。

        旧实现的无亏损哨兵是 0.0，等于把"全胜"显示成"最差"，这次一并改掉。
        """
        trades = (_round_trip("600519", 10.0, 11.0)
                  + _round_trip("000001", 10.0, 12.0))
        m = _summary(trades)
        self.assertEqual(m["win_rate"], 1.0)
        self.assertTrue(math.isinf(m["profit_loss_ratio"]))
        self.assertEqual(m["breakeven_trades"], 0)

    def test_ratio_is_total_not_average(self):
        """2 胜(+100,+300) 1 负(-100)：总口径 400/100 = 4.0。

        平均口径会算成 ((100+300)/2) / 100 = 2.0 —— 一笔巨亏配多笔小赢时，
        两者会给出方向相反的结论。
        """
        trades = (_round_trip("600519", 10.0, 11.0)      # +100
                  + _round_trip("000001", 10.0, 13.0)    # +300
                  + _round_trip("512690", 10.0, 9.0))    # -100
        m = _summary(trades)
        self.assertEqual(m["profit_loss_ratio"], 4.0)
        # 字段名沿用研究台账的历史叫法：只有 profit_loss_ratio，没有 profit_factor
        self.assertIn("profit_loss_ratio", m)
        self.assertNotIn("profit_factor", m)


class SharpeTest(unittest.TestCase):
    """Sharpe = mean(全部日收益) / std(样本, ddof=1) * sqrt(252)，rf = 0。"""

    def test_hand_calculated_ddof1(self):
        """收益 [1%, 3%, 5%, 7%] → Sharpe 24.5927。

        手算：mean = 4%；离差平方和 = 0.0009+0.0001+0.0001+0.0009 = 0.0020；
        var = 0.0020 / (4-1) = 0.00066667 → std = 0.02581989；
        0.04 / 0.02581989 * sqrt(252) = 24.59268。
        （若误用总体标准差 ddof=0，会得到 28.397，本断言会失败。）
        """
        curve = (100000.0, 101000.0, 104030.0, 109231.5, 116877.705)
        m = _summary([], curve)
        self.assertAlmostEqual(m["sharpe"], 24.5927, delta=1e-3)

    def test_flat_days_are_included(self):
        """空仓日（0 收益）必须留在样本里：多一天 0 收益 → 17.7396。

        同一组收益若按旧口径剔除 0 收益日，会得到与上一条相同的 24.5927，
        于是"长期不交易"反而成了提高 Sharpe 的手段，看不出稀释作用。
        """
        curve = (100000.0, 100000.0, 101000.0, 104030.0,
                 109231.5, 116877.705)
        m = _summary([], curve)
        self.assertAlmostEqual(m["sharpe"], 17.7396, delta=1e-3)


class TradeCountConventionTest(unittest.TestCase):
    """笔数口径：数卖出单，不数"闭环"（一买一卖）。"""

    def test_win_rate_is_per_sell_order_not_per_round_trip(self):
        """一次买入分两笔卖出 → 2 笔卖出（1 胜 1 负），胜率 0.5。

        研究台账的 `sell_count` / `breakeven_trades` / 胜率分母都按**卖出单**
        计；同一笔买入拆两次卖不会被合并成一个闭环。这里把该口径钉死，
        避免以后改成"闭环数"时悄悄改掉历史胜率。
        """
        trades = [_trade("buy", 10.0, quantity=100),
                  _trade("sell", 11.0, quantity=40),     # +40
                  _trade("sell", 9.0, quantity=60)]      # -60
        m = _summary(trades)
        self.assertEqual(m["sell_count"], 2)
        self.assertEqual(m["win_rate"], 0.5)
        self.assertEqual(m["breakeven_trades"], 0)
        # 40 / 60 = 0.6667（总盈亏比；平均口径会得到 1.0）
        self.assertEqual(m["profit_loss_ratio"], 0.6667)
        self.assertEqual(m["trade_count"], 3)


if __name__ == "__main__":
    unittest.main()
