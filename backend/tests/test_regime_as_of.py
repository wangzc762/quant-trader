"""regime_as_of：按历史交易日回放大盘档位（只读、无网络、无缓存）。

为什么单独一批用例：`get_regime()` 回答「今天」，会联网换源、落库、写
`_cache`；回测问的是「某个历史交易日收盘时能看到的档位」。两者必须共用同一
段判定（`_judge`），但历史接口绝不能碰副作用，更不能把 as_of 之后的数据算
进来 —— 那是回测里最致命的前视偏差。

不连 Mongo：`bar_store.load_bars` 全部打桩，行情由 pandas 现造。
"""
import unittest
from datetime import datetime, timedelta
from unittest import mock

import pandas as pd

from backend.engine import market_regime as mr


def _uptrend(n=80, start=3000.0, step=10.0):
    """稳步上涨的收盘价序列（每日 +step），用于造「进攻」档。"""
    return [start + i * step for i in range(n)]


def _frame(closes, start="2025-01-01"):
    """按收盘价序列造日线 DataFrame，日期用自然日递增。

    只关心 close 与 date：判定用的是收盘价均线与 60 日高点，open/high/low
    只为对齐 `bar_store.load_bars()` 的真实列结构，不参与计算。
    """
    base = datetime.strptime(start, "%Y-%m-%d")
    rows = []
    for i, c in enumerate(closes):
        rows.append({
            "date": (base + timedelta(days=i)).strftime("%Y-%m-%d"),
            "open": float(c), "high": float(c) * 1.01,
            "low": float(c) * 0.99, "close": float(c),
        })
    return pd.DataFrame(rows)


def _last_date(df) -> str:
    return str(df.iloc[-1]["date"])[:10]


class RegimeAsOfTest(unittest.TestCase):
    """历史回放接口的行为、边界，以及它与线上判定的一致性。"""

    def setUp(self):
        # 每个用例从「没有缓存」开始：既为隔离，也为了能断言接口没写 _cache。
        mr._cache = None
        mr.reset_history_cache()

    def tearDown(self):
        mr._cache = None
        mr.reset_history_cache()

    def _run(self, stored, as_of, **kwargs):
        """把库存换成 stored 后调 regime_as_of，绝不碰真实 Mongo/网络。"""
        with mock.patch.object(mr.bar_store, "load_bars", return_value=stored):
            return mr.regime_as_of(as_of, **kwargs)

    # ── 三档判定 ──────────────────────────────────────────────

    def test_uptrend_is_offensive(self):
        """80 根单调上涨：收盘 > MA20 > MA60 且几乎无回撤 → 进攻满仓。"""
        df = _frame(_uptrend())
        r = self._run(df, _last_date(df))
        self.assertEqual(r["regime"], "进攻")
        self.assertIs(r["allow_buy"], True)
        self.assertEqual(r["position_scale"], 1.0)
        self.assertIs(r["allow_buy_broad"], False)
        self.assertIs(r["degraded"], False)
        self.assertEqual(r["date"], _last_date(df))
        self.assertEqual(r["source"], "库存(历史)")
        self.assertIsNone(r["breadth"], "没传宽度就不该编一个")

    def test_breakdown_below_moving_averages_is_defensive(self):
        """先涨后跌，收盘同时跌破 MA20 与 MA60 → 防御、停新开仓、宽基例外。"""
        closes = _uptrend(80) + [3790 - 60 * i for i in range(1, 13)]
        df = _frame(closes)
        r = self._run(df, _last_date(df))
        self.assertEqual(r["regime"], "防御")
        self.assertIs(r["allow_buy"], False)
        self.assertIs(r["allow_buy_broad"], True, "防御档仍放行宽基指数 ETF")
        self.assertEqual(r["position_scale"], 0.5)
        self.assertLess(r["close"], r["ma20"])
        self.assertLess(r["close"], r["ma60"])

    def test_deep_drawdown_is_defensive_even_above_mas(self):
        """收盘在均线上方，但距 60 日高点回撤 ≥10% → 深回撤防御。"""
        closes = [3000.0] * 70 + [4000.0] + [3400.0] * 9
        df = _frame(closes)
        r = self._run(df, _last_date(df))
        self.assertEqual(r["regime"], "防御")
        self.assertIs(r["allow_buy"], False)
        self.assertIs(r["allow_buy_broad"], True)
        self.assertEqual(r["position_scale"], 0.5)
        self.assertGreater(r["close"], r["ma20"], "本用例要证明它不是被均线打下来的")
        self.assertGreater(r["close"], r["ma60"])
        self.assertGreaterEqual(r["drawdown_pct"], 10.0)

    # ── 数据不足与容错 ────────────────────────────────────────

    def test_insufficient_history_is_unknown(self):
        """30 根不够 MA60：返回与线上同口径的「未知」，但仓位降到中性。"""
        df = _frame(_uptrend(30))
        r = self._run(df, _last_date(df))
        self.assertEqual(r["regime"], "未知")
        self.assertIs(r["allow_buy"], True)
        self.assertEqual(r["position_scale"], 0.5)
        self.assertIs(r["allow_buy_broad"], False)
        self.assertIs(r["degraded"], True)
        self.assertIn("前只有 30 根", r["reason"])
        self.assertIn("需 60 根", r["reason"])
        self.assertEqual(r["date"], _last_date(df))

    def test_missing_inventory_is_unknown(self):
        """库存为空（None/空表）不能抛异常 —— 回测首日就可能遇到。"""
        for stored in (None, [], pd.DataFrame()):
            mr.reset_history_cache()   # 否则第二次会命中第一次缓存的空序列
            r = self._run(stored, "2025-03-21")
            self.assertEqual(r["regime"], "未知")
            self.assertIs(r["allow_buy"], True)
            self.assertEqual(r["position_scale"], 0.5)
            self.assertIs(r["allow_buy_broad"], False)
            self.assertIs(r["degraded"], True)
            self.assertIn("前只有 0 根", r["reason"])
            self.assertIsNone(r["date"])

    def test_accepts_list_of_dicts_in_any_order(self):
        """load_bars 换实现后可能给 list[dict] 且乱序：要能取字段并重新排序。"""
        rows = _frame(_uptrend()).to_dict("records")
        rows.reverse()
        r_list = self._run(rows, "2025-03-21")
        mr.reset_history_cache()       # 用同一份行情重放，比较两种返回形态
        r_df = self._run(_frame(_uptrend()), "2025-03-21")
        self.assertEqual(r_list, r_df)
        self.assertEqual(r_list["regime"], "进攻")

    def test_invalid_date_is_unknown_and_does_not_read_inventory(self):
        """非法日期绝不能退化成「不截断」—— 否则未来数据会被算进来。"""
        loader = mock.Mock(return_value=_frame(_uptrend()))
        with mock.patch.object(mr.bar_store, "load_bars", loader):
            r = mr.regime_as_of("2025/03/21")
        self.assertEqual(r["regime"], "未知")
        self.assertIs(r["degraded"], True)
        self.assertEqual(r["as_of"], "2025/03/21")
        loader.assert_not_called()

    def test_unpadded_date_is_normalized_before_truncation(self):
        """2025-4-1 不能按字典序把 5 月行情算进 4 月 1 日（前视偏差）。"""
        df = _frame(_uptrend(181))       # 2025-01-01 .. 2025-06-30
        loose = self._run(df, "2025-4-1")
        mr.reset_history_cache()
        canon = self._run(df, "2025-04-01")
        self.assertEqual(loose, canon)
        self.assertEqual(loose["as_of"], "2025-04-01")
        self.assertEqual(loose["date"], "2025-04-01")

    # ── 前视偏差（关键） ──────────────────────────────────────

    def test_future_bars_do_not_leak(self):
        """as_of 之后的暴涨行情不能改变 as_of 当天的结论。

        2024-06-28 之前是阴跌（防御）；2026 年追加一段暴涨。若不按日期截断，
        最后一根收盘价会变成 9900、MA 全部上移，档位会翻成「进攻」。
        """
        base = _frame([4000.0 - i * 3 for i in range(180)], start="2024-01-01")
        self.assertEqual(_last_date(base), "2024-06-28")
        future = _frame([4000.0 + i * 100 for i in range(60)], start="2026-01-01")
        full = pd.concat([base, future], ignore_index=True)
        trimmed = base[base["date"] <= "2024-06-28"]

        r_full = self._run(full, "2024-06-28")
        mr.reset_history_cache()       # 换成「删掉未来行」的库存再问一次
        r_trimmed = self._run(trimmed, "2024-06-28")

        self.assertEqual(r_full, r_trimmed, "同一历史日必须给出完全相同的结论")
        self.assertEqual(r_full["date"], "2024-06-28")
        self.assertLessEqual(r_full["date"], "2024-06-28")
        self.assertIs(mr._cache, None, "历史接口不得写缓存")

    # ── 市场宽度（外部输入） ──────────────────────────────────

    def test_breadth_collapse_forces_defense_and_zero_scale(self):
        """宽度 10% 且原本进攻 → 防御 0 仓，宽基例外也取消。"""
        df = _frame(_uptrend())
        r = self._run(df, _last_date(df), breadth=0.10)
        self.assertEqual(r["regime"], "防御")
        self.assertIs(r["allow_buy"], False)
        self.assertEqual(r["position_scale"], 0.0)
        self.assertIs(r["allow_buy_broad"], False, "scale=0 时不能出现「放行但买 0 股」")
        self.assertEqual(r["breadth"], 0.1)

    def test_weak_breadth_downgrades_attack_to_neutral(self):
        df = _frame(_uptrend())
        r = self._run(df, _last_date(df), breadth=0.30)
        self.assertEqual(r["regime"], "中性")
        self.assertIs(r["allow_buy"], True)
        self.assertEqual(r["position_scale"], 0.5)
        self.assertIs(r["allow_buy_broad"], False)

    def test_invalid_breadth_is_ignored(self):
        """越界/非数值的宽度按「没有宽度」处理，不能拿坏数改闸门。"""
        df = _frame(_uptrend())
        for bad in (0, 5, -0.2, float("nan"), "abc"):
            r = self._run(df, _last_date(df), breadth=bad)
            self.assertEqual(r["regime"], "进攻", f"breadth={bad!r} 不应生效")
            self.assertIsNone(r["breadth"])

    # ── 只读性与稳定性 ────────────────────────────────────────

    def test_never_calls_network_loader_or_live_breadth(self):
        """历史回放不得走 _load_bars()（联网/落库）或 _breadth()（读 Mongo）。"""
        df = _frame(_uptrend())
        with mock.patch.object(mr, "_load_bars",
                               side_effect=AssertionError("回测不得联网取数")), \
             mock.patch.object(mr, "_breadth",
                               side_effect=AssertionError("回测不得读实时宽度")):
            r = self._run(df, _last_date(df))
        self.assertEqual(r["regime"], "进攻")

    def test_repeated_calls_are_stable_and_do_not_touch_cache(self):
        df = _frame(_uptrend())
        with mock.patch.object(mr.bar_store, "load_bars", return_value=df):
            first = mr.regime_as_of(_last_date(df))
            second = mr.regime_as_of(_last_date(df))
        self.assertEqual(first, second)
        self.assertIsNone(mr._cache, "regime_as_of 不得写进程级缓存")

    # ── 指数历史缓存（性能） ──────────────────────────────────

    def test_history_is_loaded_only_once_per_process(self):
        """逐日回放只读一次库存：242 天窗口不能变成 242 次 0.6 秒读库。"""
        loader = mock.Mock(return_value=_frame(_uptrend()))
        with mock.patch.object(mr.bar_store, "load_bars", loader):
            for as_of in ("2025-02-01", "2025-03-01", "2025-03-21"):
                r = mr.regime_as_of(as_of)
                self.assertIn(r["regime"], ("进攻", "防御", "中性", "未知"))
            self.assertEqual(loader.call_count, 1, "同一进程内只该读一次库存")
            mr.reset_history_cache()
            mr.regime_as_of("2025-03-21")
            self.assertEqual(loader.call_count, 2, "reset 后必须重新读库")

    def test_failed_load_is_not_cached(self):
        """一次读库失败不能被缓存成「永久无数据」，下次调用要重试。"""
        loader = mock.Mock(side_effect=[RuntimeError("mongo down"),
                                        _frame(_uptrend())])
        with mock.patch.object(mr.bar_store, "load_bars", loader):
            with self.assertRaises(RuntimeError):
                mr.regime_as_of("2025-03-21")
            self.assertIsNone(mr._history_cache, "失败的读取不能进缓存")
            r = mr.regime_as_of("2025-03-21")
        self.assertEqual(r["regime"], "进攻")
        self.assertEqual(loader.call_count, 2)

    def test_history_cache_is_immutable(self):
        """缓存必须是 tuple：调用方拿到的切片不能反过来改缓存。"""
        df = _frame(_uptrend())
        self._run(df, _last_date(df))
        cached = mr._history_cache
        self.assertIsInstance(cached, tuple)
        self.assertIsInstance(cached[0], tuple)
        with self.assertRaises(TypeError):
            cached[0][1] = 0.0

    # ── 与线上判定一致性 ──────────────────────────────────────

    def test_get_regime_and_as_of_share_the_same_judge(self):
        """同一批 K 线，线上与历史必须给出同一档位/仓位/文案（仅 source 不同）。"""
        bars = _frame(_uptrend()).to_dict("records")
        as_of = bars[-1]["date"]
        with mock.patch.object(mr, "_load_bars", return_value=(bars, "测试")), \
             mock.patch.object(mr, "_breadth", return_value=None):
            live = mr.get_regime(force=True)
        historical = self._run(_frame(_uptrend()), as_of)

        for key in ("regime", "allow_buy", "position_scale", "allow_buy_broad",
                    "reason", "date", "close", "ma20", "ma60", "drawdown_pct",
                    "degraded", "breadth"):
            self.assertEqual(live[key], historical[key], f"字段 {key} 漂移了")
        self.assertEqual(live["source"], "测试")
        self.assertEqual(historical["source"], "库存(历史)")

    # ── 数据陈旧提示 ──────────────────────────────────────────

    def test_lagging_last_bar_is_annotated_but_still_judged(self):
        """最后 K 线比 as_of 早很多（停牌/缺数）：照常判，但 reason 要说清楚。"""
        df = _frame(_uptrend(), start="2024-01-01")   # 最后一根 2024-03-20
        r = self._run(df, "2024-03-31")
        self.assertEqual(r["regime"], "进攻")
        self.assertIn("最后可得 K 线为 2024-03-20", r["reason"])
        self.assertEqual(r["date"], "2024-03-20")

    def test_recent_last_bar_has_no_stale_note(self):
        """正常交易日（落后 0 天）不该出现「最后可得 K 线」提示。"""
        df = _frame(_uptrend())
        r = self._run(df, _last_date(df))
        self.assertNotIn("最后可得 K 线为", r["reason"])


if __name__ == "__main__":
    unittest.main()
