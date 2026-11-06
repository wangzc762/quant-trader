"""回测「盘中止损/止盈」成交模型（`risk_overrides.intraday_stops`，默认关闭）。

背景：生产 `scheduler._check_intraday_stops` 由 `intraday_sync_am` /
`intraday_sync_pm` 每 5 分钟触发一次，盘中用当前价判止损/止盈，触发即由
`PaperEngine` 按市价卖出；旧回测是「收盘用 close 判 → 次日开盘价成交」。
跳空时按开盘价成交，实测四窗口止损成交普遍落在 −9.4%~−12.0%，比 8% 的止损线
差 2~4pp —— 回测相对生产系统性偏悲观。打开本开关后，`_simulate_day` 第 3 段
先按当日 open/high/low 判一次盘中触发（`BacktestEngine._intraday_exit`），命中
就按盘中口径成交；未命中的仓位照旧走原来的收盘判定链（时间止损/到期换仓/
止盈行为不变）。

被这些测试钉住的口径：
- 判定顺序 a→e：跳空低开破止损 → 盘中破止损 → 跳空高开破止盈 → 盘中破止盈；
  同一根 K 线既破止损又破止盈时**止损优先**（日线看不到盘中先后，保守处理）。
- 跳空低开按 open 成交（生产下一笔 5 分钟检查也只能按当时市价卖，通常更差）；
  盘中触及按线价成交（`stop_line` / `cost*(1+take_profit_pct)`）。
- T+1：`buy_date == 当日` 不判盘中；当日收盘若已跌破止损线，仍由原收盘链排队、
  次日开盘成交。
- open/high/low 任一项缺失、非数值、非有限或 <= 0 → 退回原收盘判定，不拿
  close/相邻交易日顶替。
- reason 以「止损」/「止盈」开头（`_count_exit_reasons` 靠前缀归组）、带
  「（盘中）」与真实成交盈亏；关闭时 orders 里一笔「（盘中）」都不会有，
  metrics 也不会多 `intraday_stops` 键。

全部打桩：价格、评分、extract_features、bar_store 全 mock，不联网、不连库。
fixture 写法与 `test_backtest_regime.py` 一致。
"""
from __future__ import annotations

import unittest
from contextlib import ExitStack
from unittest import mock

from backend.engine import backtest as bt
from backend.engine import qbot_strategies as qs

# 引擎初始化 / 卖出印花税都会读全局配置。打桩掉，避免测试去读 config.yaml、
# 更避免 get_db() 去连 MongoDB。
APP_CONFIG = {
    "risk": {
        "max_position_pct": 0.2, "max_stocks": 5,
        "stop_loss_pct": 0.08, "take_profit_pct": 0.2,
    },
    "matching": {
        "commission_rate": 0.0003, "commission_min": 5.0,
        "stamp_duty_rate": 0.001, "lot_size": 100,
    },
}

# 最小 universe：一只个股。止损 8% / 止盈 20% 用真实生产默认值，线位好算：
# 10.0 买入 → 止损线 9.2、止盈线 12.0。
BASE_CFG = {
    "start_date": "2026-01-05", "end_date": "2026-01-09",
    "initial_cash": 100_000, "top_n": 1,
    "universe": ["600519"],
    "risk_overrides": {
        "max_stocks": 1, "max_position_pct": 0.2,
        "stop_loss_pct": 0.08, "take_profit_pct": 0.2,
    },
}


def _cfg(**overrides) -> dict:
    """BASE_CFG 的深拷贝改法：risk_overrides / universe 不共享可变对象。"""
    cfg = dict(BASE_CFG)
    cfg["risk_overrides"] = dict(BASE_CFG["risk_overrides"])
    cfg["universe"] = list(BASE_CFG["universe"])
    risk = overrides.pop("risk_overrides", None)
    if risk:
        cfg["risk_overrides"].update(risk)
    cfg.update(overrides)
    return cfg


def _bars(**overrides) -> dict:
    """基准日线：01-05 出信号、01-06 开盘 10.0 买入、01-07/01-08 判定。

    基准的 01-07 故意做成「开盘 9.6 在止损线上方、最低 9.0 已跌破」的盘中触及
    场景；各测试按需整体替换某一天的 bar（不做字段合并，避免漏键歧义）。
    """
    base = {
        "2026-01-05": {"open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0},
        "2026-01-06": {"open": 10.0, "high": 10.2, "low": 9.9, "close": 10.0},
        "2026-01-07": {"open": 9.6, "high": 9.7, "low": 9.0, "close": 9.3},
        "2026-01-08": {"open": 9.5, "high": 9.6, "low": 9.4, "close": 9.5},
    }
    base.update(overrides)
    return base


class _IntradayStopsCase(unittest.TestCase):
    """统一打桩：全局配置、extract_features（会真去拉 K 线）、K 线库快照。"""

    def setUp(self):
        for patcher in (
            mock.patch.object(bt, "get_config", return_value=APP_CONFIG),
            mock.patch("backend.config.get_config", return_value=APP_CONFIG),
            mock.patch.object(qs, "extract_features", return_value=None),
            # _calc_metrics → _benchmark_metrics 读基准 K 线；_data_snapshot 读
            # daily_bars 集合。都返回 None：不联网、不连库，也不影响断言。
            mock.patch("backend.engine.bar_store.load_bars", return_value=None),
            mock.patch("backend.engine.bar_store._coll", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _engine(self, **overrides):
        return bt.BacktestEngine(_cfg(**overrides))

    def _price_stub(self, bars: dict, field: str, default: float = 10.0):
        """按日期取一个价格字段。

        表里显式写 `None` 表示「当天缺这一项」（实现必须退回收盘判定）；
        某天完全不在表里 / 表里没有该字段时给 default（避免无关日子全变 None）。
        """

        def fake(code, date_str):
            day = bars.get(date_str)
            if day is None:
                return default
            return day.get(field, default)

        return fake

    def _patches(self, bars: dict, *, score_days=("2026-01-05",), score: float = 0.9,
                 high=None, low=None, has_bar=None):
        """打桩行情与评分。

        `high`/`low` 可传一个 Mock：关闭开关的测试用它断言「一次都没问过
        high/low」，比只看成交价更能证明旧路径没被扰动。

        `has_bar` 默认恒 True（表里的日期都当成真交易日）；传 False 模拟停牌
        —— 此时取价函数即便能返回「沿用上一交易日」的值，也不许判盘中。
        """
        stack = ExitStack()

        def fake_eval(code, instrument_type=None, *, as_of_date=None):
            return {"score": score if as_of_date in score_days else 0.4,
                    "signals": [], "evaluable": True}

        stack.enter_context(mock.patch(
            "backend.engine.backtest.evaluate_symbol", side_effect=fake_eval))
        stack.enter_context(mock.patch.object(
            qs, "get_open_price", side_effect=self._price_stub(bars, "open")))
        stack.enter_context(mock.patch.object(
            qs, "get_close_price", side_effect=self._price_stub(bars, "close")))
        stack.enter_context(mock.patch.object(
            qs, "get_high_price",
            high if high is not None else self._price_stub(bars, "high")))
        stack.enter_context(mock.patch.object(
            qs, "get_low_price",
            low if low is not None else self._price_stub(bars, "low")))
        stack.enter_context(mock.patch.object(
            qs, "has_bar_on",
            has_bar if has_bar is not None else mock.Mock(return_value=True)))
        return stack

    def _drive(self, eng, *days):
        for day in days:
            eng._simulate_day(day)

    def _sells(self, eng):
        return [o for o in eng.orders if o["action"] == "卖出"]


class DefaultOffTest(_IntradayStopsCase):
    """默认关闭：一次 high/low 都不问，行为与旧路径逐字一致。"""

    def test_default_off_keeps_close_then_next_open(self):
        bars = _bars(**{"2026-01-07": {"open": 9.0, "high": 9.1,
                                       "low": 8.9, "close": 9.0}})
        high_spy = mock.Mock(side_effect=AssertionError(
            "intraday_stops 关闭时不允许调用 get_high_price"))
        low_spy = mock.Mock(side_effect=AssertionError(
            "intraday_stops 关闭时不允许调用 get_low_price"))
        eng = self._engine()
        self.assertFalse(eng.intraday_stops, "缺省必须是关闭")

        with self._patches(bars, high=high_spy, low=low_spy):
            self._drive(eng, "2026-01-05", "2026-01-06", "2026-01-07")
            # 收盘 9.0 跌破 9.2 → 原收盘链排队，reason 格式一个字节都不变
            self.assertEqual(len(eng.pending_sells), 1)
            self.assertEqual(eng.pending_sells[0]["reason"],
                             "止损(pct) -10.0%，线 ¥9.20")
            self.assertEqual(self._sells(eng), [], "收盘判定不当日成交")

            eng._simulate_day("2026-01-08")     # 次日开盘 9.5 成交

        sells = self._sells(eng)
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["date"], "2026-01-08")
        self.assertAlmostEqual(sells[0]["price"], 9.5, msg="旧路径按次日开盘价成交")
        self.assertNotIn("（盘中）", sells[0]["reason"])
        high_spy.assert_not_called()
        low_spy.assert_not_called()
        self.assertEqual(eng.intraday_exit_fills, 0)
        self.assertEqual(eng.intraday_gap_fills, 0)

        metrics = eng._build_result("done")["metrics"]
        self.assertNotIn("intraday_stops", metrics)
        self.assertNotIn("intraday_stops",
                         eng._build_result("error", "boom")["metrics"])


class IntradayStopTest(_IntradayStopsCase):
    """开启 + 盘中跌破止损线（开盘在线之上）：按线价成交。"""

    def test_touch_stop_fills_at_stop_line(self):
        eng = self._engine(risk_overrides={"intraday_stops": True})

        with self._patches(_bars()):
            self._drive(eng, "2026-01-05", "2026-01-06")
            self.assertIn("600519", eng.positions)
            eng._simulate_day("2026-01-07")
            # 盘中已成交：仓位没了，也不能再往次日排卖单（否则会卖两次）
            self.assertEqual(eng.positions, {})
            self.assertEqual(eng.pending_sells, [])
            eng._simulate_day("2026-01-08")

        sells = self._sells(eng)
        self.assertEqual(len(sells), 1, "同一笔仓位只能有一条卖出记录")
        self.assertEqual(sells[0]["date"], "2026-01-07")
        self.assertAlmostEqual(sells[0]["price"], 9.2, msg="盘中触及按止损线成交")
        reason = sells[0]["reason"]
        self.assertTrue(reason.startswith("止损"), reason)
        self.assertIn("（盘中）", reason)
        self.assertIn("-8.0%", reason, "按真实成交价算盈亏")
        self.assertEqual(eng.intraday_exit_fills, 1)
        self.assertEqual(eng.intraday_gap_fills, 0)
        self.assertEqual(eng.intraday_tp_fills, 0)

        snap = eng._build_result("done")["metrics"]["intraday_stops"]
        self.assertEqual(snap, {"enabled": True, "exit_fills": 1,
                                "gap_fills": 0, "take_profit_fills": 0})

    def test_gap_down_stop_fills_at_open_and_counts_gap(self):
        bars = _bars(**{"2026-01-07": {"open": 8.5, "high": 8.8,
                                       "low": 8.4, "close": 8.6}})
        eng = self._engine(risk_overrides={"intraday_stops": True})

        with self._patches(bars):
            self._drive(eng, "2026-01-05", "2026-01-06")
            eng._simulate_day("2026-01-07")

        sells = self._sells(eng)
        self.assertEqual(len(sells), 1)
        self.assertAlmostEqual(sells[0]["price"], 8.5, msg="跳空低开按开盘价成交")
        reason = sells[0]["reason"]
        self.assertTrue(reason.startswith("止损"), reason)
        self.assertIn("（盘中）", reason)
        self.assertIn("跳空低开", reason)
        self.assertIn("-15.0%", reason, "跳空止损比止损线更差，必须如实写")
        self.assertEqual(eng.intraday_exit_fills, 1)
        self.assertEqual(eng.intraday_gap_fills, 1)

    def test_same_day_stop_and_take_profit_prefers_stop(self):
        """同一根 K 线既破止损（9.2）又破止盈（12.0）：止损优先，保守。"""
        bars = _bars(**{"2026-01-07": {"open": 11.0, "high": 12.5,
                                       "low": 8.5, "close": 11.5}})
        eng = self._engine(risk_overrides={"intraday_stops": True})

        with self._patches(bars):
            self._drive(eng, "2026-01-05", "2026-01-06")
            eng._simulate_day("2026-01-07")

        sells = self._sells(eng)
        self.assertEqual(len(sells), 1)
        self.assertAlmostEqual(sells[0]["price"], 9.2)
        self.assertTrue(sells[0]["reason"].startswith("止损"),
                        sells[0]["reason"])
        self.assertEqual(eng.intraday_tp_fills, 0)


class IntradayTakeProfitTest(_IntradayStopsCase):
    """开启 + 盘中止盈：按 `cost*(1+take_profit_pct)` 成交。"""

    def test_touch_take_profit_fills_at_tp_price(self):
        bars = _bars(**{"2026-01-07": {"open": 11.0, "high": 12.5,
                                       "low": 10.8, "close": 11.5}})
        eng = self._engine(risk_overrides={"intraday_stops": True})

        with self._patches(bars):
            self._drive(eng, "2026-01-05", "2026-01-06")
            eng._simulate_day("2026-01-07")

        sells = self._sells(eng)
        self.assertEqual(len(sells), 1)
        self.assertAlmostEqual(sells[0]["price"], 12.0,
                               msg="10.0 × (1+20%) = 12.0")
        reason = sells[0]["reason"]
        self.assertTrue(reason.startswith("止盈"), reason)
        self.assertIn("（盘中）", reason)
        self.assertIn("20.0%", reason, "按真实成交价算盈亏（正数不带 + 号）")
        self.assertEqual(eng.intraday_tp_fills, 1)
        self.assertEqual(eng.intraday_gap_fills, 0)

    def test_gap_up_take_profit_fills_at_open(self):
        bars = _bars(**{"2026-01-07": {"open": 12.5, "high": 12.8,
                                       "low": 12.4, "close": 12.6}})
        eng = self._engine(risk_overrides={"intraday_stops": True})

        with self._patches(bars):
            self._drive(eng, "2026-01-05", "2026-01-06")
            eng._simulate_day("2026-01-07")

        sells = self._sells(eng)
        self.assertEqual(len(sells), 1)
        self.assertAlmostEqual(sells[0]["price"], 12.5,
                               msg="跳空高开按开盘价成交（比止盈线更好）")
        self.assertIn("跳空高开", sells[0]["reason"])
        self.assertEqual(eng.intraday_tp_fills, 1)
        self.assertEqual(eng.intraday_gap_fills, 1)


class TPlusOneTest(_IntradayStopsCase):
    """T+1：当日买入不判盘中，收盘破线仍走原链、次日开盘成交。"""

    def test_same_day_buy_is_not_sold_intraday(self):
        bars = _bars(**{
            # 买入当天最低 8.8 早已跌破 9.2：若没有 T+1 约束会被「盘中止损」卖掉
            "2026-01-06": {"open": 10.0, "high": 10.2, "low": 8.8, "close": 9.0},
            # 次日开盘 8.9：原链按开盘价成交（不是止损线 9.2）
            "2026-01-07": {"open": 8.9, "high": 9.0, "low": 8.8, "close": 8.9},
        })
        eng = self._engine(risk_overrides={"intraday_stops": True})

        with self._patches(bars):
            self._drive(eng, "2026-01-05")
            eng._simulate_day("2026-01-06")

            self.assertIn("600519", eng.positions, "T+1：当日买入不能当日卖")
            self.assertEqual(self._sells(eng), [])
            self.assertEqual(eng.intraday_exit_fills, 0)
            self.assertEqual(len(eng.pending_sells), 1, "收盘链照常排队")
            self.assertNotIn("（盘中）", eng.pending_sells[0]["reason"])

            eng._simulate_day("2026-01-07")

        sells = self._sells(eng)
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["date"], "2026-01-07")
        self.assertAlmostEqual(sells[0]["price"], 8.9, msg="按次日开盘价成交")
        self.assertNotIn("（盘中）", sells[0]["reason"])
        self.assertEqual(eng.intraday_gap_fills, 0)


class MissingPriceFallbackTest(_IntradayStopsCase):
    """取不到/取到脏的 open/high/low：退回原收盘判定，绝不抛异常。"""

    def test_missing_or_bad_bar_falls_back_to_close_chain(self):
        variants = {
            "high 缺失": {"open": 9.6, "high": None, "low": 9.0, "close": 9.0},
            "low 缺失": {"open": 9.6, "high": 9.7, "low": None, "close": 9.0},
            "高低都缺失": {"open": 9.6, "high": None, "low": None, "close": 9.0},
            "open 缺失": {"open": None, "high": 9.7, "low": 9.0, "close": 9.0},
            # 0 价是脏数据（停牌/缓存坏格）：同样按「取不到」处理，不能拿它
            # 当触发了止损线（否则会按 0 元成交，凭空造出 −100% 的亏损单）。
            "low 为 0": {"open": 9.6, "high": 9.7, "low": 0.0, "close": 9.0},
        }
        for name, bar in variants.items():
            with self.subTest(case=name):
                eng = self._engine(risk_overrides={"intraday_stops": True})
                with self._patches(_bars(**{"2026-01-07": bar})):
                    self._drive(eng, "2026-01-05", "2026-01-06")
                    eng._simulate_day("2026-01-07")
                    # 没判盘中 → 原链看到 close 9.0 跌破 9.2，排队次日卖
                    self.assertIn("600519", eng.positions)
                    self.assertEqual(len(eng.pending_sells), 1)
                    self.assertEqual(eng.intraday_exit_fills, 0)
                    eng._simulate_day("2026-01-08")

                sells = self._sells(eng)
                self.assertEqual(len(sells), 1)
                self.assertAlmostEqual(sells[0]["price"], 9.5,
                                       msg="退回收盘判定后按次日开盘价成交")
                self.assertNotIn("（盘中）", sells[0]["reason"])


class SuspendedDayTest(_IntradayStopsCase):
    """停牌/无 K 线的日子：盘中成交模型必须让路。

    取价函数（`_get_cached_price_uncounted`）在「目标日无 K 线」时会沿用上一
    交易日的值 —— 对收盘估值是对的，但拿来当今天的 high/low 就会在一只根本
    不能交易的票上判出「盘中触及止损」并成交。因此 `_intraday_exit` 先问
    `has_bar_on(code, date)`，不是 True 就退回收盘链。
    """

    def test_suspended_day_skipped_then_resumes(self):
        bars = _bars(**{
            # 停牌日：low 9.0 早已破线，但当天没有 K 线（has_bar_on 返回 False）
            "2026-01-07": {"open": 9.6, "high": 9.7, "low": 9.0, "close": 9.5},
            # 复牌日：真的盘中破线
            "2026-01-08": {"open": 9.5, "high": 9.6, "low": 9.0, "close": 9.4},
        })
        eng = self._engine(risk_overrides={"intraday_stops": True})

        with self._patches(bars, has_bar=mock.Mock(
                side_effect=lambda code, d: d != "2026-01-07")):
            self._drive(eng, "2026-01-05", "2026-01-06")
            eng._simulate_day("2026-01-07")

            self.assertIn("600519", eng.positions, "停牌日不许成交")
            self.assertEqual(self._sells(eng), [])
            self.assertEqual(eng.pending_sells, [], "收盘 9.5 没破线，不该排队")
            self.assertEqual(eng.intraday_exit_fills, 0)

            eng._simulate_day("2026-01-08")

        sells = self._sells(eng)
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["date"], "2026-01-08", "复牌日才允许判盘中")
        self.assertAlmostEqual(sells[0]["price"], 9.2)
        self.assertIn("（盘中）", sells[0]["reason"])
        self.assertEqual(eng.intraday_exit_fills, 1)


class HasBarOnTest(unittest.TestCase):
    """`has_bar_on` 的三态语义（真实 K 线 / 停牌 / 缓存不可用）。"""

    def setUp(self):
        import time

        import pandas as pd

        self.df = pd.DataFrame({
            "date": ["2026-01-05", "2026-01-06", "2026-01-09", "2026-01-12"],
            "open": [10.0, 10.0, 10.2, 10.3], "high": [10.1, 10.2, 10.3, 10.4],
            "low": [9.9, 9.9, 10.1, 10.2], "close": [10.0, 10.0, 10.2, 10.3],
        })
        qs._bars_cache["600519"] = (self.df, time.time())
        self.addCleanup(qs._bars_cache.pop, "600519", None)
        self.addCleanup(qs._dates_cache.pop, "600519", None)

    def test_true_on_exact_date(self):
        self.assertIs(qs.has_bar_on("600519", "2026-01-06"), True)

    def test_false_on_suspended_day(self):
        # 01-07/01-08 在帧区间内但没有 K 线：这是「停牌」，不是「取不到」。
        self.assertIs(qs.has_bar_on("600519", "2026-01-07"), False)
        # 周末同理：01-10/01-11 落在帧区间内但没有 K 线 → False（不是停牌，
        # 但同样不能交易，结论一致）。帧末端之后的日期才返回 None。
        self.assertIs(qs.has_bar_on("600519", "2026-01-10"), False)

    def test_none_beyond_frame_and_for_unknown_symbol(self):
        # 帧末端还没到目标日：既不是停牌也不是有 K 线 → None（由调用方决定）
        self.assertIsNone(qs.has_bar_on("600519", "2026-02-02"))
        self.assertIsNone(qs.has_bar_on("000001", "2026-01-06"))

    def test_none_when_cache_expired(self):
        import time

        qs._bars_cache["600519"] = (self.df, time.time() - qs._CACHE_TTL - 1)
        self.assertIsNone(qs.has_bar_on("600519", "2026-01-06"))

    def test_unsorted_frame_still_detects_exact_date(self):
        import pandas as pd

        qs._bars_cache["600519"] = (self.df.iloc[::-1].reset_index(drop=True),
                                    __import__("time").time())
        self.assertIs(qs.has_bar_on("600519", "2026-01-06"), True)
        self.assertIs(qs.has_bar_on("600519", "2026-01-07"), False)


class NoTriggerTest(_IntradayStopsCase):
    """开启但当日没碰线：仓位保留、不产生任何卖出、计数器不动。"""

    def test_no_touch_keeps_position_and_counters(self):
        bars = _bars(**{"2026-01-07": {"open": 10.1, "high": 10.3,
                                       "low": 9.9, "close": 10.0}})
        eng = self._engine(risk_overrides={"intraday_stops": True})

        with self._patches(bars):
            self._drive(eng, "2026-01-05", "2026-01-06")
            eng._simulate_day("2026-01-07")

        self.assertIn("600519", eng.positions)
        self.assertEqual(self._sells(eng), [])
        self.assertEqual(eng.pending_sells, [])
        self.assertEqual(eng.intraday_exit_fills, 0)


class MetricsTest(_IntradayStopsCase):
    """`metrics["intraday_stops"]` 只在开关打开时出现，键与顺序固定。"""

    def test_metrics_key_present_only_when_enabled(self):
        with self._patches(_bars()):
            on = self._engine(risk_overrides={"intraday_stops": True})
            self._drive(on, "2026-01-05")
            off = self._engine()
            self._drive(off, "2026-01-05")

        on_metrics = on._build_result("done")["metrics"]
        snap = on_metrics["intraday_stops"]
        self.assertEqual(list(snap), ["enabled", "exit_fills",
                                      "gap_fills", "take_profit_fills"])
        self.assertEqual(snap, {"enabled": True, "exit_fills": 0,
                                "gap_fills": 0, "take_profit_fills": 0})
        # error 路径也要有（跑失败了得能看出开关开没开）
        self.assertIn("intraday_stops",
                      on._build_result("error", "boom")["metrics"])

        self.assertNotIn("intraday_stops",
                         off._build_result("done")["metrics"])
        self.assertNotIn("intraday_stops",
                         off._build_result("error", "boom")["metrics"])


if __name__ == "__main__":   # pragma: no cover
    unittest.main()
