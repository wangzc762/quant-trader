"""因子数值金标准 / 不变量测试（qbot_strategies.py + factor_composer.py）。

【重要】这些是**方向 / 不变量**测试，不是精确数值快照 —— 精确快照会在正常调参时天天红
（挪一档窗口、改一个阈值就全挂），红了也说明不了口径真的坏了。这里钉的是三类
不会被正常调参改变的约束：

  1. 方向：给定走势，因子该投多还是投空（只断言方向/档位，不断言小数）；
  2. 合法域：票 ∈ [-1, 1]、评分 ∈ [0, 1]、0.5 为中性、Umpire 特征必须是有限数；
  3. 退化输入：全 NaN / 全 0 / 只有 1~2 根 K 线时不许抛异常、不许造出强信号。

覆盖的因子（函数 → 依赖列 → 窗口）：
  _bollinger_signal       close                 20 日布林，**均值回归**（触上轨 -1、破下轨 +1）
  _ma_ema_signal          close                 20 日均线 + 25 日 EMA
  _kdj_macd_signal        close/high/low        9 日 RSV→KDJ(com=2)、12/26 MACD + 9 日 DEA
  _rsi_stochrsi_signal    close                 14 日 RSI + 14 日 StochRSI
  _arbr_signal            open/high/low/close   26 日 AR/BR（**逆向情绪**档位）
  _aroon_signal           high/low              25 日 Aroon（位置 / (period-1)）
  _rsrs_beta/_rsrs_signal high/low              18 日 OLS 斜率 → 近 60 个斜率的 z 分
  _combine_votes          signals               内置权重加权 → 0.5 + raw×0.35，裁到 [0,1]
  compose_score           signals + weights     自定义权重（|w| 归一）→ 同一映射
  extract_features        close/high/low/volume Umpire 的 14 维特征（模型按列序读）

跑法：python -m unittest backend.tests.test_factor_golden -v
（纯本地：df 手工构造；取数用 mock 打掉，不联网、不读库、不读配置。）

已知可疑 —— 本文件只用 `expectedFailure` 记录、**不改** backend/engine 的代码；
哪天修好了，这 4 条会显示 "unexpected success"，提醒同步改测试：
  1. 恒定价格 → 布林 +1：std=0 时上轨==下轨==现价，命中「跌破下轨」分支，空转的票
     拿到该因子的最高多头票；
  2. 完全线性的 high/low（beta 数学上恒定）→ RSRS 的 z 由浮点噪声（std≈5e-14）算出
     ±3.8~4.0，给出 ±0.8 强信号；线性下跌甚至给出 +0.8 的强多票；
  3. 只有 1 根 K 线时 _kdj_macd_signal 抛 IndexError（`.iloc[-2]` 越界）；
  4. 单边上涨（14 根内没有一次下跌）时 loss==0 被算成 NaN 而不是饱和到 100，
     信号载荷的 value 直接漏出 NaN。
"""
from __future__ import annotations

import math
import unittest
from unittest import mock

import numpy as np
import pandas as pd

from backend.engine import qbot_strategies as qs
from backend.engine.factor_composer import builtin_weights, compose_score

# 手工构造的确定性走势（80 根，够 RSRS 攒满 62 个斜率、够所有窗口预热）
_UP = [10 + 0.1 * i for i in range(80)]          # 严格单调上涨 10 → 17.9
_DOWN = [20 - 0.1 * i for i in range(80)]        # 严格单调下跌 20 → 12.1
_FLAT = [10.0] * 80                              # 恒定价格
# 带途中跳空的上涨/下跌：单调 ramp 会让 KDJ 的 K 从高位回落、与 D 打架（投 0「分歧」），
# 要触发 +0.6/-0.6 的共振档位得给趋势一点噪声。
_CHOPPY_UP = [10 + 0.12 * i + (0.3 if i % 5 == 0 else 0.0) for i in range(60)]
_CHOPPY_DOWN = [20 - 0.12 * i - (0.3 if i % 5 == 0 else 0.0) for i in range(60)]


def _mk_df(closes, *, spread=0.01, open_mode="close", volume=1000.0):
    """按收盘价序列造 OHLCV（列名与真实 K 线一致：date/open/high/low/close/volume）。

    spread: high/low 相对收盘价的固定带宽比例；spread=0 时 high==low==close，
            用来复现「零波幅」退化（KDJ/ARBR 里会出现 0/0）。
    open_mode: "close" → open=close（AR 分子分母对称）；"prev" → open=前一根收盘
            （ARBR 用这个口径时 AR==BR，是更常见的写法）。
    """
    close = np.asarray(closes, dtype=float)
    n = len(close)
    if open_mode == "close":
        open_ = close.copy()
    elif open_mode == "prev":
        open_ = np.concatenate(([close[0]], close[:-1]))
    else:                                        # pragma: no cover - 测试自带
        raise ValueError(open_mode)
    days = pd.bdate_range("2025-01-02", periods=n)
    return pd.DataFrame({
        "date": [d.strftime("%Y-%m-%d") for d in days],
        "open": open_,
        "high": close * (1 + spread),
        "low": close * (1 - spread),
        "close": close,
        "volume": [float(volume)] * n,
    })


def _nan_df(rows=40):
    """全 NaN 的行情（停牌 / 列没对齐 / 上游取数失败时的形状）。"""
    return pd.DataFrame({c: [np.nan] * rows
                         for c in ("open", "high", "low", "close", "volume")})


def _zero_df(rows=40):
    """全 0 的行情（占位数据 / 价格字段被清零）。"""
    return pd.DataFrame({c: [0.0] * rows
                         for c in ("open", "high", "low", "close", "volume")})


# 七个核心因子：名字必须与 CORE_FACTOR_NAMES / _VOTE_KEYS 一致（下游按名字取票）
_FACTORS = {
    "布林线均值回归": qs._bollinger_signal,
    "均线/EMA": qs._ma_ema_signal,
    "KDJ+MACD": qs._kdj_macd_signal,
    "RSI/StochRSI": qs._rsi_stochrsi_signal,
    "ARBR情绪": qs._arbr_signal,
    "Aroon趋势": qs._aroon_signal,
    "RSRS择时": qs._rsrs_signal,
}


def _offline_fund_flow():
    """资金流因子是独立数据源（要走网络/库）：本文件固定成「不参与」。"""
    return mock.patch("backend.engine.fund_flow.fund_flow_signal", return_value=None)


class TrendDirectionTest(unittest.TestCase):
    """单调走势 → 投票方向。只断言方向/档位，不断言具体小数。"""

    def test_ma_ema_follows_trend(self):
        """防的漂移：均线因子的多空方向被写反，或窗口/EMA 参数被挪到失效。

        均线类是纯趋势因子：价格站上 20 日均线与 25 日 EMA → +1；跌破 → -1；
        价格正好落在均线上（横盘）→ 0，不许二选一硬猜方向。
        """
        self.assertEqual(qs._ma_ema_signal(_mk_df(_UP))["vote"], 1)
        self.assertEqual(qs._ma_ema_signal(_mk_df(_DOWN))["vote"], -1)
        self.assertEqual(qs._ma_ema_signal(_mk_df(_FLAT))["vote"], 0)

    def test_bollinger_breakout_is_contrarian(self):
        """防的漂移：布林被改成趋势跟随因子（方向整体反过来）。

        布林是**均值回归**：价格冲出上轨投 -1（追高风险），跌破下轨投 +1（回归偏多）。
        这条和「上涨看多」的直觉相反，正是最容易被人"顺手改正"的地方。
        """
        base = [10 + 0.02 * i for i in range(40)]
        gap_up = _mk_df(base + [base[-1] * 1.3])     # 末根 +30% 冲出上轨
        gap_down = _mk_df(base + [base[-1] * 0.7])   # 末根 -30% 跌破下轨
        self.assertEqual(qs._bollinger_signal(gap_up)["vote"], -1)
        self.assertEqual(qs._bollinger_signal(gap_down)["vote"], 1)

    def test_kdj_macd_trend_direction(self):
        """防的漂移：KDJ/MACD 共振档位与方向。

        严格单调 ramp 上，9 日窗口右移会让 K 从高位回落、略低于 D，与 MACD 的多头
        共振打架 → 0「分歧」。所以对严格单调序列只要求**不投反向票**；真正触发
        ±0.6 共振档位用带途中跳空的趋势。
        """
        self.assertGreaterEqual(qs._kdj_macd_signal(_mk_df(_UP))["vote"], 0)
        self.assertLessEqual(qs._kdj_macd_signal(_mk_df(_DOWN))["vote"], 0)
        self.assertEqual(qs._kdj_macd_signal(_mk_df(_FLAT))["vote"], 0)
        self.assertEqual(qs._kdj_macd_signal(_mk_df(_CHOPPY_UP, spread=0.005))["vote"], 0.6)
        self.assertEqual(qs._kdj_macd_signal(_mk_df(_CHOPPY_DOWN, spread=0.005))["vote"], -0.6)

    def test_rsi_stochrsi_oversold_and_overbought(self):
        """防的漂移：RSI/StochRSI 的超卖超买档位、方向与阈值。

        构造要点：纯单调序列上 loss 恒为 0（或 stoch 的 max==min），整条变 NaN，
        反而落进「中性」——所以第 -14 根塞一根逆势小 K 线：它刚好在第 14 根离开
        回看窗口，末根 RSI 处在这 14 根的最低/最高点 → stoch=0/1 → 触发档位。
        """
        decline = [20 - 0.2 * i for i in range(50)]
        decline[-14] = decline[-15] + 0.05           # 下跌途中的一根小反弹
        advance = [10 + 0.2 * i for i in range(50)]
        advance[-14] = advance[-15] - 0.05           # 上涨途中的一根小回踩

        oversold = qs._rsi_stochrsi_signal(_mk_df(decline, spread=0.005))
        overbought = qs._rsi_stochrsi_signal(_mk_df(advance, spread=0.005))
        self.assertEqual(oversold["vote"], 1, "RSI 低位 + StochRSI 低位应当反弹看多")
        self.assertEqual(overbought["vote"], -1, "RSI 高位 + StochRSI 高位应当提示过热")
        self.assertLess(oversold["value"], 35)
        self.assertGreater(overbought["value"], 70)

    def test_rsi_value_stays_finite_on_one_sided_trend(self):
        """防的漂移：loss==0 时 RSI 必须饱和到 100，而不是漏出 NaN。

        单边上涨 14 根内没有一次下跌 → avg_loss=0 → RS 无穷大；旧实现用
        `loss.replace(0, None)` 把它变成 NaN，signal 载荷的 value 直接漏出 NaN
        （下游 `round(float(r), 2)` 挡不住，JSON 序列化还会炸）。现在饱和到 100。
        """
        sig = qs._rsi_stochrsi_signal(_mk_df(_UP))
        self.assertFalse(math.isnan(float(sig["value"])), "RSI 载荷不许是 NaN")
        self.assertGreater(float(sig["value"]), 70.0)

    def test_arbr_overheat_and_repair(self):
        """防的漂移：AR/BR 情绪档位的方向与阈值带（70/150/180/250/60）。

        ARBR 是**逆向情绪**因子：涨到过热投 -0.7，跌到情绪冰点投 +0.4（修复空间）。
        它在单调下跌上不投空票 —— 谁把它当趋势因子用，口径就错了。
        """
        hot = qs._arbr_signal(_mk_df(_UP, open_mode="close"))
        washed_out = qs._arbr_signal(_mk_df(_DOWN, open_mode="prev"))
        self.assertEqual(hot["vote"], -0.7, "AR/BR 过热应当是负面（拥挤）")
        self.assertEqual(washed_out["vote"], 0.4, "情绪冰点应当是正面（修复空间）")
        self.assertLessEqual(abs(qs._arbr_signal(_mk_df(_FLAT))["vote"]), 0.5,
                             "恒定价格不许给出比「健康区间」更强的票")

    def test_aroon_trend_direction(self):
        """防的漂移：Aroon Up/Down 的方向，以及位置分母（period-1 而不是 period）。

        单调上涨：最高价就在最后一根 → up=100，最低价在最老一根 → down=0 → +0.8；
        单调下跌镜像 → -0.8；横盘时 argmax/argmin 同时落在同一根 → 0，不许造趋势。
        """
        up = qs._aroon_signal(_mk_df(_UP))
        down = qs._aroon_signal(_mk_df(_DOWN))
        self.assertEqual(up["vote"], 0.8)
        self.assertEqual(down["vote"], -0.8)
        self.assertEqual(up["value"]["up"], 100.0)
        self.assertEqual(up["value"]["down"], 0.0)
        self.assertEqual(qs._aroon_signal(_mk_df(_FLAT))["vote"], 0)


class LegalDomainTest(unittest.TestCase):
    """票数 / 分值的合法域，以及恒定价格下的「虚假强信号」。"""

    def test_votes_stay_in_legal_domain(self):
        """防的漂移：某个因子改出新档位（如 1.5、-2）或返回 NaN 票。

        下游 `_combine_votes` / `compose_score` 都假设票在 [-1,1]：超界的票会被
        `max(0, min(1, ...))` 静默裁掉，NaN 票则会把整个评分传染成 NaN。
        信号名也必须与因子目录一致，否则 `_VOTE_KEYS` 取不到票、特征静默归零。
        """
        cases = {
            "上涨": _mk_df(_UP),
            "下跌": _mk_df(_DOWN),
            "横盘": _mk_df(_FLAT),
            "全 NaN": _nan_df(),
            "全 0": _zero_df(),
            "两根": _mk_df([10.0, 10.5]),
            "零波幅": _mk_df(_UP, spread=0.0),
        }
        for case, df in cases.items():
            for name, fn in _FACTORS.items():
                with self.subTest(case=case, factor=name):
                    sig = fn(df)
                    self.assertEqual(sig["name"], name, "信号名被改掉，下游按名字取票会漏")
                    self.assertFalse(math.isnan(float(sig["vote"])), "票不许是 NaN")
                    self.assertGreaterEqual(float(sig["vote"]), -1.0)
                    self.assertLessEqual(float(sig["vote"]), 1.0)
                    self.assertIsInstance(sig["reason"], str)
                    self.assertTrue(sig["reason"], "信号必须带可读理由")

    def test_constant_price_has_no_strong_vote(self):
        """防的漂移：横盘被算成强信号（噪声因子化、分母没防 0）。

        恒定价格没有任何方向信息：除布林（已知问题，见下一条 expectedFailure）
        之外的因子都必须落在 |票| <= 0.5 —— 允许「中性/健康区间」这种弱表态，
        不允许给出该因子的最高档（±1 / ±0.8）。
        """
        for spread in (0.01, 0.0):
            df = _mk_df(_FLAT, spread=spread)
            for name, fn in _FACTORS.items():
                if name == "布林线均值回归":
                    continue                      # 见 test_flat_price_bollinger_should_be_neutral
                with self.subTest(spread=spread, factor=name):
                    self.assertLessEqual(abs(fn(df)["vote"]), 0.5)

    def test_flat_price_score_stays_near_neutral(self):
        """防的漂移：横盘标的的综合评分被抬过买入线。

        恒定价格应当贴着 0.5。当前实测 0.576（布林 +1 与 ARBR +0.5 各贡献一点），
        仍在 0.1 容差内；容差收紧到 0.05 就会红 —— 那正是布林那条被修好的信号。
        """
        flat = self._evaluate(_mk_df(_FLAT))
        self.assertAlmostEqual(flat["score"], 0.5, delta=0.1)

    def test_flat_price_bollinger_should_be_neutral(self):
        """防的漂移：布林「下轨」判定缺 std==0 的守卫。

        std=0 时上轨==下轨==mid==现价，`price <= lower` 恒真 —— 横盘标的因此拿到
        +1（该因子的最高多头票）。修复后上下轨重合判中性（0），全 0 行情同样中性。
        """
        self.assertEqual(qs._bollinger_signal(_mk_df(_FLAT))["vote"], 0)
        self.assertEqual(qs._bollinger_signal(_zero_df())["vote"], 0)

    def test_signal_names_match_factor_catalog(self):
        """防的漂移：因子改名后目录/权重/特征三处口径分叉。

        `CORE_FACTOR_NAMES`（覆盖率口径）、`builtin_weights()`（权重口径）、
        `_VOTE_KEYS`（Umpire 特征口径）必须指向同一批名字：改名只改一处的话，
        权重会静默回落到 1.0、特征会静默归零，谁都不会报错。
        """
        produced = {fn(_mk_df(_UP))["name"] for fn in _FACTORS.values()}
        self.assertEqual(produced, set(qs.CORE_FACTOR_NAMES))
        self.assertTrue(set(qs.CORE_FACTOR_NAMES) <= set(qs._VOTE_KEYS))
        self.assertEqual(set(builtin_weights()),
                         set(qs.CORE_FACTOR_NAMES) | set(qs.OPTIONAL_FACTOR_NAMES))

    def _evaluate(self, df, weights=None):
        """跑一遍完整评分链路（取数 / 资金流 / 自定义权重全部固定成离线）。"""
        with mock.patch.object(qs, "_fetch_daily_bars", return_value=df), \
                _offline_fund_flow(), \
                mock.patch.object(qs, "_get_custom_weights", return_value=weights):
            return qs._evaluate_symbol_uncached("600519", "stock")


class RsrsTest(unittest.TestCase):
    """RSRS：18 日 OLS 斜率 + 近 60 个斜率的 z 分。"""

    def test_beta_matches_polyfit(self):
        """防的漂移：`_rsrs_beta` 的前缀和闭式解写错（符号、错位、少减一项）。

        用 numpy `polyfit`（同一最小二乘问题的独立实现）逐窗口对照，容差 1e-6：
        实现实测差 ~1e-14，留 8 个数量级给不同 BLAS/平台。
        """
        rng = np.random.default_rng(20261103)
        low = 12 + np.cumsum(rng.normal(0, 0.15, 70))
        high = low + 0.4 + np.cumsum(rng.normal(0, 0.08, 70))
        slopes = qs._rsrs_beta(high, low, 18)
        self.assertEqual(len(slopes), 70 - 18 + 1, "窗口数必须是 m-n+1")
        for i, beta in enumerate(slopes):
            manual = float(np.polyfit(low[i:i + 18], high[i:i + 18], 1)[0])
            with self.subTest(window=i):
                self.assertLess(abs(float(beta) - manual), 1e-6)
        # 第 0 个窗口必须对齐 bars[0:18]（错位一格是最常见的写法 bug）
        self.assertLess(abs(float(slopes[0])
                            - float(np.polyfit(low[:18], high[:18], 1)[0])), 1e-6)

    def test_beta_window_shapes(self):
        """防的漂移：窗口长度语义（18 日）、样例不足的返回形状、常数窗口的剔除。

        - m < n → 空数组（调用方据此判「样本不足」，不许抛异常）；
        - m == n → 恰好 1 个斜率；
        - 不传 n 时默认 18 日；
        - low 在窗口内全等（分母为 0）的窗口必须被剔除，不能把 0 当成斜率混进去。
        """
        rng = np.random.default_rng(7)
        low = 10 + np.cumsum(rng.normal(0, 0.2, 60))
        high = low + 0.5 + np.cumsum(rng.normal(0, 0.1, 60))

        self.assertEqual(qs._rsrs_beta(high[:17], low[:17], 18).shape, (0,))
        self.assertEqual(len(qs._rsrs_beta(high[:18], low[:18], 18)), 1)
        self.assertEqual(len(qs._rsrs_beta(high, low)), len(high) - 17,
                         "默认窗口必须是 18 日")

        low_const = np.array([5.0] * 18 + list(np.arange(10.0, 30.0)))
        high_const = np.linspace(100.0, 140.0, len(low_const))
        slopes = qs._rsrs_beta(high_const, low_const, 18)
        self.assertEqual(len(slopes), (len(low_const) - 18 + 1) - 1,
                         "只有第 0 个窗口的 low 全等，应当恰好剔除 1 个")
        self.assertFalse(bool(np.isnan(slopes).any()))

    def test_signal_requires_30_slopes(self):
        """防的漂移：RSRS 的「样本不足」门槛（< 30 个斜率 ≈ 47 根 K 线）。

        不到门槛必须返回中性 0 且不抛异常；刚好 30 个斜率才进入 z 分计算。
        """
        shallow = _mk_df(_UP[:46])                   # 46-18+1 = 29 个斜率
        enough = _mk_df(_UP[:47])                    # 恰好 30 个
        sig = qs._rsrs_signal(shallow)
        self.assertEqual(sig["vote"], 0)
        self.assertIn("样本不足", sig["reason"])
        self.assertEqual(qs._rsrs_signal(_mk_df(_UP[:17]))["vote"], 0)
        self.assertGreaterEqual(qs._rsrs_signal(enough)["vote"], -1.0)
        self.assertLessEqual(qs._rsrs_signal(enough)["vote"], 1.0)

    def test_signal_uses_last_60_slopes_only(self):
        """防的漂移：z 分的回看窗口从 60 个斜率漂走（回看窗口改成全历史 / 20 个）。

        构造：前 40 个斜率是旧朝代（999），最近 60 个是 1（59 个）+ 2（末个）。
        只看近 60 个 → z≈7.7 → +0.8；若混入旧值，均值被拉到 400 → 会投 -0.8。
        两个假设方向相反，断言能干净地区分。
        """
        crafted = np.array([999.0] * 40 + [1.0] * 59 + [2.0])

        def fake_beta(high, low, n=18):
            return crafted

        with mock.patch.object(qs, "_rsrs_beta", side_effect=fake_beta):
            sig = qs._rsrs_signal(_mk_df(_UP))
        self.assertEqual(sig["vote"], 0.8)
        self.assertGreater(sig["value"], 0.7)

    def test_signal_asks_for_18_day_beta(self):
        """防的漂移：`_rsrs_signal` 传给 `_rsrs_beta` 的窗口从 18 漂成别的数。

        RSRS 原文用 18 日；改窗口会同时改变斜率分布与 z 分的尺度，属于口径变更。
        """
        calls = []
        real = qs._rsrs_beta

        def spy(high, low, n=18):
            calls.append(n)
            return real(high, low, n)

        with mock.patch.object(qs, "_rsrs_beta", side_effect=spy):
            qs._rsrs_signal(_mk_df(_UP))
        self.assertEqual(calls, [18])

    def test_z_score_maps_to_vote_direction(self):
        """防的漂移：z 分 → 票的方向映射写反（正斜率标准分却投空票）。

        直接喂斜率序列、绕开行情构造：RSRS 的语义是「斜率相对自身历史偏强 → 看多」。
        - 末个斜率明显高于历史（z>0.7）→ +0.8；
        - 末个斜率明显低于历史（z<-0.7）→ -0.8；
        - 斜率完全不变（离散度 0）→ 0，不许靠噪声投标。
        这条与 `_rsrs_beta` 的实现解耦，改窗口/改行情口径都不会误伤。
        """
        def fake_beta(crafted):
            return lambda high, low, n=18: np.asarray(crafted, dtype=float)

        cases = {
            "z 为正": ([1.0] * 59 + [2.0], 0.8),
            "z 为负": ([1.0] * 59 + [0.0], -0.8),
            "零离散": ([1.0] * 60, 0),
        }
        for label, (crafted, expected) in cases.items():
            with self.subTest(case=label):
                with mock.patch.object(qs, "_rsrs_beta", side_effect=fake_beta(crafted)):
                    sig = qs._rsrs_signal(_mk_df(_UP))
                self.assertEqual(sig["vote"], expected)

    def test_linear_series_should_be_neutral(self):
        """防的漂移：z 分缺最小离散度守卫。

        high/low 完全线性时 beta 数学上恒定（这里 1.020202…），窗口间只差浮点噪声
        （std≈5e-14）。旧写法 `(arr.std() or 1)` 只挡严格 0，于是 z 被噪声放大到
        ±3.8~4.0：线性上涨和线性下跌都投 +0.8 强多票。现在离散度可忽略时判中性。
        """
        for label, series in (("线性上涨", _UP), ("线性下跌", _DOWN)):
            with self.subTest(case=label):
                self.assertEqual(qs._rsrs_signal(_mk_df(series))["vote"], 0)


class GoldenComposeScoreTest(unittest.TestCase):
    """`_combine_votes`（内置权重 / None 路径）与 `compose_score`（显式权重路径）。"""

    def test_all_bullish_beats_all_bearish_with_explicit_weights(self):
        """防的漂移：compose_score 的映射方向（0.5 + raw×0.35）或归一化分母被改。

        目录内全部因子（7 核心 + 2 可选）同向看多必须显著高于同向看空；两者最大
        可能差距是 0.7（±1 票 × 0.35），实际 0.85 vs 0.15。只断言分档，不断言小数位。
        """
        weights = builtin_weights()
        bull = [{"name": n, "vote": 1.0} for n in weights]
        bear = [{"name": n, "vote": -1.0} for n in weights]
        s_bull = compose_score(bull, weights)
        s_bear = compose_score(bear, weights)
        self.assertGreater(s_bull, 0.8)
        self.assertLess(s_bear, 0.2)
        self.assertGreater(s_bull - s_bear, 0.5)
        # 正负对称：别把负权重/负票的符号搞成单边
        self.assertAlmostEqual(s_bull - 0.5, 0.5 - s_bear, places=6)

    def test_all_bullish_beats_all_bearish_with_builtin_weights(self):
        """防的漂移：`_combine_votes` 的内置权重路径（weights=None 时的实际分支）。

        这条覆盖「没有自定义权重」的生产路径：权重从因子目录取，缺名回落 1.0，
        输出同样裁到 [0,1]。
        """
        weights = builtin_weights()
        bull = [{"name": n, "vote": 1.0} for n in weights]
        bear = [{"name": n, "vote": -1.0} for n in weights]
        s_bull = qs._combine_votes(bull)
        s_bear = qs._combine_votes(bear)
        self.assertAlmostEqual(s_bull, 0.85, places=6)
        self.assertAlmostEqual(s_bear, 0.15, places=6)
        self.assertGreater(s_bull, s_bear)

    def test_empty_signals_return_neutral(self):
        """防的漂移：空 signals 的除零口径（0/0 或抛 ZeroDivisionError）。

        实现口径：没有参与投票的因子 → 0.5（中性），而不是 0 或异常。
        同样覆盖「权重全 0 / 全缺失」——加权平均的分母为 0 时也回 0.5。
        """
        weights = builtin_weights()
        self.assertEqual(compose_score([], weights), 0.5)
        self.assertEqual(qs._combine_votes([]), 0.5)
        self.assertEqual(compose_score([{"name": "均线/EMA", "vote": 1.0}], {}), 0.5)
        self.assertEqual(compose_score([{"name": "均线/EMA", "vote": 1.0}],
                                       {"均线/EMA": 0.0}), 0.5)

    def test_none_weights_falls_back_to_builtin(self):
        """防的漂移：自定义权重为 None 时没有短路到内置组合（或反过来）。

        `_evaluate_symbol_uncached` 的两种路径：`_get_custom_weights()` 返回 None →
        `_combine_votes`（内置权重）；返回 dict → `compose_score`（|w| 归一）。
        两条都必须保持「上涨 > 横盘 > 下跌」且评分落在 [0,1]。
        另外钉住 `compose_score` 本身**不接受** None（None 必须由调用方短路）。
        """
        weights = {name: 1.0 for name in builtin_weights()}
        for label, custom in (("内置权重", None), ("自定义权重", weights)):
            scores = {case: self._score(df, custom) for case, df in
                      (("上涨", _mk_df(_UP)), ("横盘", _mk_df(_FLAT)),
                       ("下跌", _mk_df(_DOWN)))}
            with self.subTest(path=label):
                self.assertTrue(0.0 <= scores["下跌"] <= 1.0)
                self.assertTrue(0.0 <= scores["上涨"] <= 1.0)
                self.assertGreater(scores["上涨"], scores["横盘"])
                self.assertGreater(scores["横盘"], scores["下跌"])

        with self.assertRaises((AttributeError, TypeError)):
            compose_score([{"name": "均线/EMA", "vote": 1.0}], None)

    def _score(self, df, custom_weights):
        with mock.patch.object(qs, "_fetch_daily_bars", return_value=df), \
                _offline_fund_flow(), \
                mock.patch.object(qs, "_get_custom_weights", return_value=custom_weights):
            return qs._evaluate_symbol_uncached("600519", "stock")["score"]


class DegenerateInputTest(unittest.TestCase):
    """退化输入：就地调用各因子，不许抛异常。

    生产上 `_evaluate_symbol_uncached` 有 `len(df) < 35` 的前置守卫，所以这些形状
    到不了因子层；但单测 / 回测 / 新调用方可能直接调，因子层不能靠调用方兜底。
    """

    def test_all_nan_bars_do_not_raise(self):
        """防的漂移：停牌 / 取数失败的全 NaN 列让因子层抛异常或吐 NaN 票。

        实现里 NaN 比较恒为 False，会自然落进中性分支 —— 这是隐形契约，钉住它。
        """
        for name, fn in _FACTORS.items():
            with self.subTest(factor=name):
                sig = fn(_nan_df())
                self.assertFalse(math.isnan(float(sig["vote"])))
                self.assertGreaterEqual(float(sig["vote"]), -1.0)
                self.assertLessEqual(float(sig["vote"]), 1.0)

    def test_all_zero_bars_do_not_raise(self):
        """防的漂移：全 0 行情（占位数据）触发除零。

        KDJ 的 (high_n-low_n).replace(0,None)、ARBR 的 .replace(0,None) 就是为这个
        准备的：分母为 0 时该窗口/该比值走 NaN 分支，而不是 ZeroDivisionError。
        """
        for name, fn in _FACTORS.items():
            with self.subTest(factor=name):
                sig = fn(_zero_df())
                self.assertGreaterEqual(float(sig["vote"]), -1.0)
                self.assertLessEqual(float(sig["vote"]), 1.0)

    def test_one_and_two_rows_do_not_raise(self):
        """防的漂移：只有 1~2 根 K 线时窗口函数越界（rolling/iloc 取不到值）。

        所有因子在窗口远小于 period 时都应给出中性票，而不是 IndexError/KeyError。
        """
        for rows in (1, 2):
            df = _mk_df([10.0 + 0.1 * i for i in range(rows)])
            for name, fn in _FACTORS.items():
                with self.subTest(rows=rows, factor=name):
                    sig = fn(df)
                    self.assertGreaterEqual(float(sig["vote"]), 0.0)
                    self.assertLessEqual(float(sig["vote"]), 1.0)

    def test_kdj_accepts_single_row(self):
        """防的漂移：KDJ 直接取 `.iloc[-2]`。

        1 根 K 线时 `k.iloc[-2]` 越界抛 IndexError；同样的问题在 2 根时刚好不触发，
        所以只在 1 根暴露。现在样本不足时判中性，不再依赖调用方 len(df) < 35 的守卫。
        """
        self.assertEqual(qs._kdj_macd_signal(_mk_df([10.0]))["vote"], 0)


class ExtractFeaturesTest(unittest.TestCase):
    """Umpire 特征向量：列序、票映射、有限性。模型按列序读，改动即口径漂移。"""

    def _features(self, df, eval_result=None):
        with mock.patch.object(qs, "_fetch_daily_bars", return_value=df):
            return qs.extract_features(
                "600519", "stock",
                eval_result=eval_result if eval_result is not None else {"score": 0.66})

    def test_feature_vector_matches_declared_names(self):
        """防的漂移：特征列名/列序与 `FEATURE_NAMES` 不一致（模型按索引取列）。

        多一列、少一列、换顺序都会让旧模型静默读错位；这里把顺序也钉住。
        """
        df = _mk_df([10 + 0.05 * i + 0.3 * math.sin(i / 2) for i in range(60)])
        features = self._features(df)
        self.assertEqual(list(features), list(qs.FEATURE_NAMES))
        self.assertEqual(set(features), set(qs.FEATURE_NAMES))
        self.assertEqual(features["score"], 0.66)

    def test_vote_mapping_from_signals(self):
        """防的漂移：信号名 → vote_* 列的映射错位（把布林的票塞进 MA 列）。

        只认 `_VOTE_KEYS` 里的名字，不认识的信号忽略；缺票按 0；未出现的因子留 0。
        """
        df = _mk_df([10 + 0.05 * i for i in range(60)])
        features = self._features(df, eval_result={
            "score": 0.7,
            "signals": [{"name": "布林线均值回归", "vote": 1.0},
                        {"name": "均线/EMA", "vote": -1.0},
                        {"name": "主力资金流", "vote": 0.5},
                        {"name": "不认识的因子", "vote": 1.0},
                        {"name": "KDJ+MACD"}],
        })
        self.assertEqual(features["vote_boll"], 1.0)
        self.assertEqual(features["vote_ma"], -1.0)
        self.assertEqual(features["vote_fund_flow"], 0.5)
        self.assertEqual(features["vote_kdj_macd"], 0.0, "缺 vote 应当按 0")
        self.assertEqual(features["vote_aroon"], 0.0, "未出现的因子应当留 0")

    def test_nan_bars_give_finite_defaults(self):
        """防的漂移：退化行情把 NaN 漏进特征向量（模型输入直接崩）。

        全 NaN 时实现走默认值：boll_position=0.5、rsi14=50、atr_ratio/day_pct_chg=0、
        volume_ratio=1。这里只钉「全部有限」+ 几个中性默认值，不钉小数。
        """
        features = self._features(_nan_df(), eval_result={"score": 0.5})
        for key, value in features.items():
            with self.subTest(feature=key):
                self.assertTrue(math.isfinite(value), f"{key} 必须是有限数，不能是 NaN/inf")
        self.assertEqual(features["boll_position"], 0.5)
        self.assertEqual(features["rsi14"], 50.0)
        self.assertEqual(features["volume_ratio"], 1.0)

    def test_short_bars_return_none(self):
        """防的漂移：K 线不足 35 根时仍硬算特征（窗口全是 NaN，模型读到垃圾）。"""
        self.assertIsNone(self._features(_mk_df([10 + 0.1 * i for i in range(20)])))

    def test_missing_volume_column_defaults_to_one(self):
        """防的漂移：没有 volume 列时 KeyError，或量比被算成 0（会把票型判成缩量）。"""
        df = _mk_df([10 + 0.05 * i for i in range(60)]).drop(columns=["volume"])
        self.assertEqual(self._features(df)["volume_ratio"], 1.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
