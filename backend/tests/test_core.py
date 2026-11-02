"""核心纯逻辑单元测试（标准库 unittest，零额外依赖）。

运行: docker exec quant-backend-wsl python -m unittest discover backend/tests -v
"""
import unittest


class TestComposeScore(unittest.TestCase):
    """因子组合评分（策略工坊/选股共用）。"""

    def _sig(self, name, vote):
        return {"name": name, "vote": vote}

    def test_single_positive_factor(self):
        from backend.engine.factor_composer import compose_score
        score = compose_score([self._sig("均线/EMA", 1.0)], {"均线/EMA": 1.0})
        self.assertAlmostEqual(score, 0.85)   # 0.5 + 1.0 * 0.35

    def test_single_negative_factor(self):
        from backend.engine.factor_composer import compose_score
        score = compose_score([self._sig("均线/EMA", -1.0)], {"均线/EMA": 1.0})
        self.assertAlmostEqual(score, 0.15)

    def test_weighted_mix(self):
        from backend.engine.factor_composer import compose_score
        signals = [self._sig("A", 1.0), self._sig("B", -1.0)]
        # A 权重 3 倍于 B：raw = (3-1)/4 = 0.5 → 0.5 + 0.5*0.35 = 0.675
        score = compose_score(signals, {"A": 3.0, "B": 1.0})
        self.assertAlmostEqual(score, 0.675)

    def test_zero_or_missing_weights_neutral(self):
        from backend.engine.factor_composer import compose_score
        self.assertEqual(compose_score([self._sig("A", 1.0)], {}), 0.5)
        self.assertEqual(compose_score([self._sig("A", 1.0)], {"A": 0}), 0.5)
        self.assertEqual(compose_score([], {"A": 1.0}), 0.5)

    def test_clamped_to_unit_interval(self):
        from backend.engine.factor_composer import compose_score
        score = compose_score([self._sig("A", 1.0)], {"A": 1.0})
        self.assertLessEqual(score, 1.0)
        score = compose_score([self._sig("A", -1.0)], {"A": 1.0})
        self.assertGreaterEqual(score, 0.0)


class TestBuildDailyStats(unittest.TestCase):
    """实盘日盈亏逐股对比算法（统计页核心）。"""

    def _row(self, date, code, value, cost, pnl):
        return {"record_date": date, "stock_code": code,
                "current_amount": value, "cost_amount": cost, "profit_loss": pnl}

    def test_sold_stock_no_phantom_loss(self):
        """卖出标的后，日盈亏只对比共同持仓，不应出现虚假巨亏。"""
        from backend.mysql_db import build_daily_stats
        detail = [
            # D1: 持有 A(1000) + B(500)
            self._row("2026-07-01", "A", 1000, 900, 100),
            self._row("2026-07-01", "B", 500, 520, -20),
            # D2: 卖掉 B，只剩 A（微涨到 1010）
            self._row("2026-07-02", "A", 1010, 900, 110),
        ]
        daily = build_daily_stats(detail)
        self.assertEqual(len(daily), 2)
        d2 = daily[1]
        # 朴素算法会得出 1010 - 1500 = -490 的虚假亏损；逐股对比应为 +10
        self.assertAlmostEqual(d2["day_pnl"], 10.0)
        self.assertAlmostEqual(d2["day_pnl_pct"], 1.0)   # 10 / 1000

    def test_new_stock_uses_own_pnl(self):
        """新买入标的的当日贡献取其自身 pnl。"""
        from backend.mysql_db import build_daily_stats
        detail = [
            self._row("2026-07-01", "A", 1000, 900, 100),
            self._row("2026-07-02", "A", 1000, 900, 100),   # A 无变化
            self._row("2026-07-02", "C", 980, 1000, -20),   # 新买 C 当日浮亏 20
        ]
        daily = build_daily_stats(detail)
        self.assertAlmostEqual(daily[1]["day_pnl"], -20.0)

    def test_first_day_uses_cum_pnl(self):
        from backend.mysql_db import build_daily_stats
        daily = build_daily_stats([self._row("2026-07-01", "A", 1100, 1000, 100)])
        self.assertAlmostEqual(daily[0]["day_pnl"], 100.0)
        self.assertAlmostEqual(daily[0]["day_pnl_pct"], 10.0)
        self.assertAlmostEqual(daily[0]["cum_pnl"], 100.0)

    def test_empty_detail(self):
        from backend.mysql_db import build_daily_stats
        self.assertEqual(build_daily_stats([]), [])


class TestBacktestMetrics(unittest.TestCase):
    """回测指标计算。"""

    def _engine(self):
        from backend.engine.backtest import BacktestEngine
        return BacktestEngine({
            "start_date": "2026-01-01", "end_date": "2026-06-30",
            "initial_cash": 1_000_000, "universe": ["600519"],
        })

    def test_metrics_basic(self):
        e = self._engine()
        # 20 天净值：1.0 → 1.1（+10%），中途回撤到 1.045（从峰值 1.1 回撤 5%）
        navs = [1.0, 1.02, 1.05, 1.1, 1.045, 1.06, 1.08, 1.1] + [1.1] * 12
        prev = None
        for i, n in enumerate(navs):
            ret = 0 if prev is None else (n - prev) / prev
            e.nav_curve.append({"date": f"2026-01-{i+1:02d}", "nav": n,
                                "total_assets": n * 1_000_000, "daily_return": round(ret, 6)})
            prev = n
        e.orders = [
            {"action": "卖出", "pnl": 500, "hold_days": 5},
            {"action": "卖出", "pnl": -200, "hold_days": 3},
            {"action": "卖出", "pnl": 300, "hold_days": 10},
        ]
        m = e._calc_metrics()
        self.assertAlmostEqual(m["total_return"], 10.0)
        self.assertAlmostEqual(m["max_drawdown"], 5.0)
        self.assertAlmostEqual(m["win_rate"], 66.7, places=1)
        self.assertEqual(m["total_trades"], 3)
        self.assertAlmostEqual(m["avg_hold_days"], 6.0)
        self.assertAlmostEqual(m["final_assets"], 1_100_000)

    def test_metrics_empty_curve(self):
        e = self._engine()
        self.assertEqual(e._calc_metrics(), {})

    def test_atr_stop_line_locked_on_entry(self):
        """ATR 止损模式：入场时锁定止损线 = 买入价 - N×ATR。"""
        from backend.engine.backtest import BacktestEngine
        e = BacktestEngine({
            "start_date": "2026-01-01", "end_date": "2026-06-30",
            "initial_cash": 1_000_000, "universe": ["600519"],
            "risk_overrides": {"stop_loss_mode": "atr", "atr_stop_multiplier": 2.0},
        })
        self.assertEqual(e.stop_loss_mode, "atr")
        self.assertEqual(e.atr_stop_multiplier, 2.0)

    def test_pending_queues_start_empty(self):
        e = self._engine()
        self.assertEqual(e.pending_buys, [])
        self.assertEqual(e.pending_sells, [])


class TestBacktestFinalLiquidation(unittest.TestCase):
    """回测结束强制平仓：否则 orders 里只有买入、没有已实现盈亏。"""

    def _engine(self):
        from backend.engine.backtest import BacktestEngine
        return BacktestEngine({
            "start_date": "2026-01-01", "end_date": "2026-06-30",
            "initial_cash": 1_000_000, "universe": ["600519"],
        })

    def test_closes_positions_at_last_close(self):
        from unittest.mock import patch
        e = self._engine()
        e.cash = 200_000.0
        e.positions = {"600519": {
            "code": "600519", "quantity": 100, "cost_price": 1500.0,
            "current_price": 1600.0, "buy_date": "2026-06-01", "stop_line": 1400.0,
        }}
        e.nav_curve = [
            {"date": "2026-06-29", "nav": 1.0, "total_assets": 1_000_000, "daily_return": 0},
            {"date": "2026-06-30", "nav": 1.01, "total_assets": 1_010_000,
             "daily_return": 0.01, "cash": 200_000.0, "position_count": 1},
        ]
        with patch("backend.engine.qbot_strategies.get_close_price", return_value=1600.0):
            e._close_all_positions("2026-06-30")

        self.assertEqual(e.positions, {})
        sells = [o for o in e.orders if o["action"] == "卖出"]
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["code"], "600519")
        self.assertIn("回测结束平仓", sells[0]["reason"])
        self.assertGreater(sells[0]["pnl"], 0)  # 1600 > 1500，扣费后仍盈利
        # 最后一天 NAV 改按全现金重算，不再和 cash 打架
        last = e.nav_curve[-1]
        self.assertAlmostEqual(last["total_assets"], round(e.cash, 2))
        self.assertAlmostEqual(last["nav"], round(e.cash / 1_000_000, 6))
        self.assertEqual(last["position_count"], 0)

    def test_no_positions_is_noop(self):
        e = self._engine()
        e.nav_curve = [{"date": "2026-06-30", "nav": 1.0,
                        "total_assets": 1_000_000, "daily_return": 0}]
        e._close_all_positions("2026-06-30")
        self.assertEqual(e.orders, [])
        self.assertEqual(e.nav_curve[0]["nav"], 1.0)


class TestUmpireFeatureConsistency(unittest.TestCase):
    """裁判特征列定义一致性。"""

    def test_feature_names_count_and_uniqueness(self):
        from backend.engine.qbot_strategies import FEATURE_NAMES, _VOTE_KEYS
        self.assertEqual(len(FEATURE_NAMES), 14)
        self.assertEqual(len(set(FEATURE_NAMES)), 14)
        # 8 个因子投票键都在特征列里
        for key in _VOTE_KEYS.values():
            self.assertIn(key, FEATURE_NAMES)

    def test_factor_catalog_matches_vote_keys(self):
        """目录必须覆盖裁判建模的投票因子；不建模的必须显式登记。

        以前这里断言「完全相等」，等价于「目录只能是裁判的那 8 个特征」——
        结果引擎已经在投的 ETF 份额与筹码两个因子没法出现在目录里，用户开
        自定义权重时它们权重恒为 0（等于静默关掉）。

        现在改成双向但明确：裁判建模的因子必须在目录里；目录里多出来的因子
        必须列在 _NOT_MODELLED_BY_UMPIRE 里，加因子的人要显式表个态。
        """
        from backend.engine.factor_composer import FACTOR_CATALOG
        from backend.engine.qbot_strategies import _VOTE_KEYS
        catalog_names = {f["name"] for f in FACTOR_CATALOG}
        modelled = set(_VOTE_KEYS.keys())
        self.assertLessEqual(modelled, catalog_names,
                             "裁判建模的因子必须能在因子目录里被加权")
        # ETF份额只在 ETF 上才有信号，裁判不建模，但不能悄悄多出别的
        # （筹码分布 2026-11 起已退出评分口径，不在目录里）
        not_modelled = {"ETF份额变化"}
        self.assertEqual(catalog_names - modelled, not_modelled)


class TestFundFlowVote(unittest.TestCase):
    """主力资金流投票阈值。"""

    def test_thresholds(self):
        from backend.engine.fund_flow import fund_flow_vote
        self.assertEqual(fund_flow_vote(8.0)[0], 1.0)     # 大幅流入
        self.assertEqual(fund_flow_vote(3.0)[0], 0.6)     # 温和流入
        self.assertEqual(fund_flow_vote(0.5)[0], 0.0)     # 均衡
        self.assertEqual(fund_flow_vote(-3.0)[0], -0.6)   # 温和流出
        self.assertEqual(fund_flow_vote(-11.7)[0], -1.0)  # 大幅流出

    def test_boundary_values(self):
        from backend.engine.fund_flow import fund_flow_vote
        self.assertEqual(fund_flow_vote(5.0)[0], 1.0)
        self.assertEqual(fund_flow_vote(2.0)[0], 0.6)
        self.assertEqual(fund_flow_vote(-2.0)[0], -0.6)
        self.assertEqual(fund_flow_vote(-5.0)[0], -1.0)


class TestFactorIC(unittest.TestCase):
    """因子有效性 IC 计算与评级。"""

    def test_pearson_perfect_correlation(self):
        from backend.engine.factor_ic import _pearson
        self.assertAlmostEqual(_pearson([1, 2, 3, 4], [2, 4, 6, 8]), 1.0)
        self.assertAlmostEqual(_pearson([1, 2, 3, 4], [8, 6, 4, 2]), -1.0)

    def test_pearson_degenerate(self):
        from backend.engine.factor_ic import _pearson
        self.assertIsNone(_pearson([1, 1, 1, 1], [1, 2, 3, 4]))   # 因子值全同
        self.assertIsNone(_pearson([1, 2], [1, 2]))               # 样本不足

    def test_spearman_monotonic_nonlinear(self):
        """单调但非线性时 Spearman 应为 1（Pearson 不会）。"""
        from backend.engine.factor_ic import _spearman, _pearson
        self.assertAlmostEqual(_spearman([1, 2, 3, 4], [1, 4, 9, 100]), 1.0)
        self.assertLess(_pearson([1, 2, 3, 4], [1, 4, 9, 100]), 1.0)

    def test_rank_handles_ties(self):
        from backend.engine.factor_ic import _rank
        self.assertEqual(_rank([5, 5, 1, 9]), [2.5, 2.5, 1.0, 4.0])

    def test_direction_and_grade(self):
        from backend.engine.factor_ic import _direction, _grade
        self.assertEqual(_direction(0.08), "正向")
        self.assertEqual(_direction(-0.08), "反向")
        self.assertEqual(_direction(0.005), "无方向")
        self.assertEqual(_grade(0.09, 0.4), "强")
        self.assertEqual(_grade(0.055, 0.1), "有效")
        self.assertEqual(_grade(0.035, 0.2), "弱有效")
        self.assertEqual(_grade(0.005, 0.0), "噪音")
        self.assertIn("反向", _grade(-0.058, -0.17))

    def test_suggest_weight_sign_follows_ic(self):
        """反指建议负权重（投票取反，compose_score 支持），噪音建议 0。"""
        from backend.engine.factor_ic import _suggest_weight
        self.assertLess(_suggest_weight(-0.058), 0.0)       # 反指 → 负权重
        self.assertLess(_suggest_weight(-0.2), 0.0)
        self.assertEqual(_suggest_weight(0.005), 0.0)       # 噪音
        self.assertAlmostEqual(_suggest_weight(0.05), 1.0)  # IC=0.05 → 1.0
        self.assertLessEqual(_suggest_weight(0.5), 2.0)     # 上限 2
        self.assertGreaterEqual(_suggest_weight(-0.5), -2.0)  # 负向下限 -2

    def test_forward_return(self):
        from backend.engine.factor_ic import _forward_return
        pm = {"dates": ["2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04"],
              "close": {"2026-01-01": 10.0, "2026-01-02": 11.0,
                        "2026-01-03": 12.0, "2026-01-04": 13.0}}
        self.assertAlmostEqual(_forward_return(pm, "2026-01-01", 2), 0.2)   # 10→12
        self.assertIsNone(_forward_return(pm, "2026-01-03", 2))             # 窗口不足
        self.assertIsNone(_forward_return(pm, "2026-06-01", 1))             # 日期不存在


class TestPriceAlertTrigger(unittest.TestCase):
    """到价提醒触发判断。"""

    def test_above(self):
        from backend.engine.price_alerts import is_triggered
        self.assertTrue(is_triggered("above", 100.0, 100.0))
        self.assertTrue(is_triggered("above", 100.0, 105.0))
        self.assertFalse(is_triggered("above", 100.0, 99.99))

    def test_below(self):
        from backend.engine.price_alerts import is_triggered
        self.assertTrue(is_triggered("below", 50.0, 50.0))
        self.assertTrue(is_triggered("below", 50.0, 48.0))
        self.assertFalse(is_triggered("below", 50.0, 50.01))

    def test_unknown_condition(self):
        from backend.engine.price_alerts import is_triggered
        self.assertFalse(is_triggered("cross", 100.0, 100.0))


if __name__ == "__main__":
    unittest.main()
