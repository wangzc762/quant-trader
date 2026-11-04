"""回测指标口径的金标测试（Sharpe / 盈利因子 PF / 胜率 / 年化）。

背景：`BacktestEngine._calc_metrics()` 的输出支撑了仓库里所有回测结论（三年
超额、Sharpe、PF、胜率），但其中三处口径曾经与教科书不一致，而且不会报错、
只会让结论系统性偏乐观：

1. Sharpe 把 `daily_return == 0` 的交易日剔掉了 —— 空仓期从分母里消失，均值
   被抬高、标准差被压低，Sharpe 系统性偏高，还变相奖励「长期空仓」；
2. `profit_factor` 算的是「平均盈利 / 平均亏损」（盈亏比），不是教科书的
   「总盈利 / 总亏损」；
3. 胜率把 `pnl <= 0` 都算成亏损，保本离场被记成输。

本文件把这些口径用**手算金标**钉死：不联网、不连库，只给引擎塞
`nav_curve` / `orders` / `start_date` / `end_date`，并把 `_benchmark_metrics`
打桩成返回 `{}`（基准要读 daily_bars，与指标口径无关）。

手算约定（与引擎 `_simulate_day` 写曲线的方式一致）：
- 首日 `daily_return = 0.0`（引擎第一根没有前值）；
- 其余 `daily_return = round((nav - prev_nav) / prev_nav, 6)`。
"""
from __future__ import annotations

import unittest
from unittest import mock

from backend.engine import backtest as bt


def _curve(navs: list[float]) -> list[dict]:
    """按引擎的写法把一串净值变成 nav_curve（首日收益 0，其后 round 6 位）。"""
    curve: list[dict] = []
    prev = None
    for i, nav in enumerate(navs):
        ret = 0.0 if prev is None else round((nav - prev) / prev, 6)
        curve.append({
            "date": f"2026-01-{i + 1:02d}",
            "nav": nav,
            "total_assets": nav * 1_000_000,
            "daily_return": ret,
        })
        prev = nav
    return curve


def _sells(pnls: list[float]) -> list[dict]:
    """一串已实现盈亏 → 卖出单；action 必须是「卖出」才进指标统计。"""
    return [{"action": "卖出", "pnl": pnl, "hold_days": 5} for pnl in pnls]


class _MetricsCase(unittest.TestCase):
    """共用夹具：最小引擎 + 基准打桩，指标只由 nav_curve/orders 决定。"""

    def setUp(self):
        # `_benchmark_metrics` 会去 daily_bars 读沪深300，这里一律返回 {}：
        # 本文件断言的是口径，不想要一个会连库的依赖。
        patcher = mock.patch.object(
            bt.BacktestEngine, "_benchmark_metrics", return_value={})
        patcher.start()
        self.addCleanup(patcher.stop)
        with mock.patch.object(bt, "get_config",
                               return_value={"risk": {}, "matching": {}}):
            self.eng = bt.BacktestEngine({
                "initial_cash": 1_000_000,
                "universe": ["600519"],
                "start_date": "2026-01-05",
                "end_date": "2026-10-31",
            })

    def _metrics(self, navs=None, pnls=None):
        if navs is None:
            # 只断言订单口径的用例也得有一条非空曲线：`nav_curve` 为空时
            # `_calc_metrics` 整份返回 {}，一笔订单都统计不到。
            navs = [1.0, 1.01]
        self.eng.nav_curve = _curve(navs)
        if pnls is not None:
            self.eng.orders = _sells(pnls)
        return self.eng._calc_metrics()


class FullCurveTest(_MetricsCase):
    """一条已知曲线上的四个数，全部手算。"""

    def test_total_drawdown_annual_and_sharpe(self):
        """21 个净值点，含 18 个 0 收益日（空仓）。

        净值序列：1.00 → 1.10 → 1.10 → 1.045 → 1.10 ×17

        手算：
        - total_return = 1.10 - 1.00 = +10.00%
        - max_drawdown：峰值 1.10（第 2 点），谷底 1.045（第 4 点），
          (1.10 - 1.045) / 1.10 = 5.00%
        - 日收益（21 个，首日按约定为 0）：
          [0, +0.10, 0, -0.05, +0.052632, 0 ×16]
          Σr = 0.102632，n = 21
          均值 μ = 0.102632 / 21 = 0.004887238
          Σ(r-μ)² = 18×μ² + (0.10-μ)² + (-0.05-μ)² + (0.052632-μ)²
                  = 0.014768540
          样本方差 = 0.014768540 / (21-1) = 0.0007384270
          样本标准差 σ = 0.027174014
          Sharpe = μ / σ × √252 = 0.179849 × 15.874512 = 2.855025 → 2.855
        - 年化：1.10 ** (252/21) - 1 = 1.10¹² - 1 = 3.1384284 - 1 = 213.84%
          （21 天 > 10 天，走年化分支；这也是「短窗口不年化」存在的理由）
        """
        m = self._metrics(navs=[1.00, 1.10, 1.10, 1.045] + [1.10] * 17)

        self.assertEqual(m["total_return"], 10.0)
        self.assertEqual(m["max_drawdown"], 5.0)
        self.assertEqual(m["annual_return"], 213.84)
        # 用全部 21 个收益 + ddof=1 才是 2.855。旧口径先把 18 个 0 剔掉，
        # 只剩 3 个非零日（又卡在「非零日 > 5」门槛下），Sharpe 恒为 0；
        # 若连门槛一起去掉，按非零日算是 8.674 —— 高估了 3 倍。
        self.assertAlmostEqual(m["sharpe"], 2.855, delta=1e-3)
        self.assertEqual(m["total_days"], 21)
        self.assertEqual(m["final_assets"], 1_100_000.0)


class SharpeTest(_MetricsCase):
    """Sharpe：全部日收益（含 0）+ 样本标准差 + rf=0 + √252。"""

    def test_zero_return_days_are_kept_in_the_sample(self):
        """同一套公式只喂非零日会显著偏高，用来钉住「不许剔零」。

        21 个净值点 = 首日 1.0，然后 5 轮 (+2%, 0, -1%, 0)：
        - 21 个日收益里 11 个是 0：Σr = 0.05，μ = 0.002380952
          Σ(r-μ)² = 0.002380952，样本方差 = /20 = 0.000119048
          σ = 0.010910895
          Sharpe = 0.002380952 / 0.010910895 × 15.874512 = 3.464102 → 3.464
        - 若按旧口径只留 10 个非零日：μ = 0.005、σ(样本) = 0.015811388，
          Sharpe = 5.019960 → 5.020，比全样本高 45%。
        """
        navs = [1.0]
        for r in [0.02, 0.0, -0.01, 0.0] * 5:
            navs.append(round(navs[-1] * (1 + r), 6))
        m = self._metrics(navs=navs)

        self.assertEqual(m["total_return"], 5.0)
        self.assertEqual(m["max_drawdown"], 1.0)
        self.assertAlmostEqual(m["sharpe"], 3.464, delta=1e-3)
        # 剔零口径（5.020）明显更高 —— 这正是被修掉的高估方向
        self.assertLess(m["sharpe"], 5.020)

    def test_single_observation_has_no_sharpe(self):
        """n = 1 无法估计波动：Sharpe 记 0，年化也记 0。"""
        m = self._metrics(navs=[1.05])

        self.assertEqual(m["total_return"], 5.0)
        self.assertEqual(m["sharpe"], 0)
        self.assertEqual(m["annual_return"], 0.0)

    def test_flat_curve_has_zero_sharpe(self):
        """std == 0（净值一动不动）时 Sharpe 记 0，不能除零。"""
        m = self._metrics(navs=[1.0] * 5)

        self.assertEqual(m["sharpe"], 0)
        self.assertEqual(m["total_return"], 0.0)
        self.assertEqual(m["max_drawdown"], 0.0)


class ProfitFactorTest(_MetricsCase):
    """profit_factor：总盈利 / 总亏损；无亏损 inf、无盈利 0。"""

    def test_gross_profit_over_gross_loss_with_breakeven(self):
        """pnl [+100, +300, -100, 0, -200] 的手算。

        - wins = 2（+100/+300），losses = 2（-100/-200），breakeven = 1（0）
        - win_rate = 2 / (2+2) = 50.0%（旧口径把 0 算亏损 → 2/5 = 40.0%）
        - profit_factor = (100+300) / |(-100)+(-200)| = 400/300 = 1.3333 → 1.33
        - total_trades = 5，breakeven_trades = 1
        """
        m = self._metrics(pnls=[100, 300, -100, 0, -200])

        self.assertEqual(m["win_rate"], 50.0)
        self.assertEqual(m["profit_factor"], 1.33)
        self.assertEqual(m["breakeven_trades"], 1)
        self.assertEqual(m["total_trades"], 5)

    def test_pf_is_not_the_payoff_ratio(self):
        """三笔小赢 + 一笔巨亏：总盈亏比 1.00，而盈亏比只有 0.33。

        - 总盈利 / 总亏损 = 300 / 300 = 1.00（整体不赚不赔）
        - 平均盈利 / 平均亏损 = 100 / 300 = 0.33（旧口径，看起来"每笔都亏"）
        两个数回答的问题不同：整体赚不赚 vs 单笔赔率。
        """
        m = self._metrics(pnls=[100, 100, 100, -300])

        self.assertEqual(m["profit_factor"], 1.0)
        self.assertEqual(m["win_rate"], 75.0)
        self.assertEqual(m["breakeven_trades"], 0)

    def test_no_losing_trade_gives_inf(self):
        """一笔亏损都没有：分母为 0，profit_factor = inf（round(inf, 2) 仍是 inf）。"""
        m = self._metrics(pnls=[100, 200])

        self.assertEqual(m["profit_factor"], float("inf"))
        self.assertEqual(m["win_rate"], 100.0)
        self.assertEqual(m["breakeven_trades"], 0)
        self.assertEqual(m["total_trades"], 2)

    def test_all_breakeven_gives_zero_pf(self):
        """全保本：没有盈利单 → PF = 0（不是 inf），胜率分母为 0 → 0。"""
        m = self._metrics(pnls=[0, 0, 0])

        self.assertEqual(m["profit_factor"], 0.0)
        self.assertEqual(m["win_rate"], 0.0)
        self.assertEqual(m["breakeven_trades"], 3)
        self.assertEqual(m["total_trades"], 3)


class WinRateTest(_MetricsCase):
    """胜率分母只含赢/输，保本单另计。"""

    def test_breakeven_is_not_counted_as_a_loss(self):
        """[+100, 0, -100]：胜率 50.0%（旧口径 1/3 = 33.3%）。"""
        m = self._metrics(pnls=[100, 0, -100])

        self.assertEqual(m["win_rate"], 50.0)
        self.assertEqual(m["breakeven_trades"], 1)
        self.assertEqual(m["total_trades"], 3)

    def test_breakeven_trades_sits_right_after_total_trades(self):
        """新键必须紧跟 total_trades（三桶挨着读：胜/负/平）。"""
        m = self._metrics(navs=[1.0, 1.01], pnls=[100, -50, 0])

        keys = list(m)
        self.assertIn("breakeven_trades", keys)
        self.assertEqual(keys.index("breakeven_trades"),
                         keys.index("total_trades") + 1)
        self.assertEqual(m["breakeven_trades"], 1)

    def test_no_sell_orders_yields_zero_everywhere(self):
        """一笔卖出都没有：胜率 0、PF 0、保本 0，不报错也不除零。"""
        m = self._metrics(navs=[1.0, 1.01], pnls=[])

        self.assertEqual(m["win_rate"], 0.0)
        self.assertEqual(m["profit_factor"], 0.0)
        self.assertEqual(m["breakeven_trades"], 0)
        self.assertEqual(m["total_trades"], 0)


class AnnualReturnTest(_MetricsCase):
    """年化：> 10 天才年化，<= 10 天原样返回总收益，<= 1 天记 0。"""

    def test_short_window_is_not_annualized(self):
        """3 个交易日 +6%：annual_return == total_return == 6.0（不放大成天文数字）。

        反例：硬套 (1.06)^(252/3)-1 = 132.565 → +13256.5%（3 天 +6% 变成 132 倍）。
        """
        m = self._metrics(navs=[1.0, 1.03, 1.06])

        self.assertEqual(m["total_return"], 6.0)
        self.assertEqual(m["annual_return"], 6.0)

    def test_ten_day_boundary_is_still_not_annualized(self):
        """恰好 10 天：仍不年化（+10%），11 天才开始年化（787.71%）。"""
        ten = self._metrics(navs=[1.0 + 0.1 * i / 9 for i in range(10)])
        self.assertEqual(ten["total_return"], 10.0)
        self.assertEqual(ten["annual_return"], 10.0)

        eleven = self._metrics(navs=[1.0 + 0.1 * i / 10 for i in range(11)])
        self.assertEqual(eleven["total_return"], 10.0)
        # (1.10)^(252/11) - 1 = 7.8771 → 787.71%
        self.assertEqual(eleven["annual_return"], 787.71)

    def test_single_day_annual_return_is_zero(self):
        """只有一天：谈不上年化，annual_return 记 0（总收益仍是 5%）。"""
        m = self._metrics(navs=[1.05])

        self.assertEqual(m["total_return"], 5.0)
        self.assertEqual(m["annual_return"], 0.0)


class EmptyCurveTest(_MetricsCase):
    """空净值曲线：整份 metrics 是 {}（连 breakeven_trades 都不该冒出来）。"""

    def test_empty_nav_curve_returns_empty_dict(self):
        m = self._metrics(navs=[], pnls=[100, -50])

        self.assertEqual(m, {})
        self.assertEqual(self.eng.nav_curve, [])


if __name__ == "__main__":
    unittest.main()
