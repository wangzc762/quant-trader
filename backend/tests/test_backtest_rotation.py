"""回测「到期换仓」：持仓自然日 >= max_hold_days 时，收盘排队、次日开盘卖出。

背景：改动前卖出只有止损、止盈、结束强平三条路径，没有时间维度。同一批
标的的 15 笔闭环里持有天数中位 57 天、11 笔超过 30 天、5 笔超过 90 天（最长
358 天且亏 7%）；243 个交易日里 236 天满仓 —— 名额被老仓长期占死，新信号
没有空位。`rotation.max_hold_days > 0` 时，`_simulate_day` 第 3 段在止损/止盈
之后补一条到期判定，命中就 `pending_sells.append({"code", "reason":
"到期换仓 {days}天"})`，次日开盘按开盘价卖出。

口径（与 `backend/engine/backtest.py` 一一对应）：
- 天数用 `_hold_days(buy_date, date_str)`，即**自然日**（不是交易日），与卖出
  单上的 `hold_days` 同口径；跨周末/假期照样按日历天算。
- 判定发生在**收盘**、成交在**次日开盘**：所以 `reason` 里写的是决策日收盘
  算出的天数（如 30），而成交单的 `hold_days` 是执行日口径（如 31）。两者
  差一天是 T+1 撮合本身造成的，不是 bug。
- 止损 > 止盈 > 到期换仓 的 elif 链保证同一只票一天最多排一次卖出；止损/
  止盈已经排上的仓位不会被到期换仓重复 append（否则次日会卖两次、metrics
  的 exit_reasons 还会重复计数）。
- `max_hold_days` 为 0 / 负数 / 非数字 / None / rotation 不是 dict 一律等于
  关闭；关闭时 orders / nav_curve / metrics 与改动前逐字节一致。

条件式时间止损（`rotation.stop_losers_after_days`，默认关闭）：
- 同一条 elif 链的最后一个分支：满 N 天**且** `pnl_pct < 0` 才排卖，reason
  `浮亏到期 {days}天`。浮盈的仓位不卖 —— 这是与 `max_hold_days`（无条件）
  的核心区别：全池实测 3 年收益从 +42.50% 掉到 +15.54%，被砍掉的 ≥90 天的
  13 笔贡献了 81% 的盈利，时间到了但还在赚钱的仓位不该被赶走。
- 优先级：止损 > 止盈 > max_hold_days（无条件）> stop_losers_after_days
  （仅浮亏）。两个阈值同时满足时用「到期换仓」，不会再进条件式分支。
- `pnl_pct < 0` 是严格小于：打平（== 0）不算浮亏，不卖。
- 解析口径与 max_hold_days 完全一致：0 / 负数 / 非数字 / None / nan / inf /
  rotation 不是 dict 一律关闭，不抛错。

全部打桩，不联网、不连库：不打桩 `evaluate_symbol` 会走真实行情抓取
（akshare/baostock），测试既慢又不确定。写法与
`backend/tests/test_backtest_candidate_days.py` 保持一致。
"""
from __future__ import annotations

import json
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

# 最小 universe：三只个股。止损/止盈放宽到 50%，保证「价格不动」时不会
# 误触发平仓，让「有没有卖单」只取决于到期天数。
BASE_CFG = {
    "start_date": "2026-01-05", "end_date": "2026-12-31",
    "initial_cash": 100_000, "top_n": 3,
    "universe": ["600519", "000858", "601318"],
    "risk_overrides": {
        "max_stocks": 5, "max_position_pct": 0.2,
        "stop_loss_pct": 0.5, "take_profit_pct": 0.5,
    },
}

# 默认评分：都过 0.6 买入线，排序 600519 > 000858 > 601318。
SCORES = {"600519": 0.9, "000858": 0.8, "601318": 0.7}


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


def _score_map(mapping: dict):
    """evaluate_symbol 的打桩：按代码给分，全部 evaluable。"""

    def fake_eval(code, instrument_type=None, *, as_of_date=None):
        return {"score": mapping[code], "signals": [], "evaluable": True}

    return fake_eval


def _price_map(mapping: dict, default: float):
    """按日期给价的打桩：mapping 里没有的日期用 default。

    `_simulate_day` 每天分别取开盘价/收盘价，所以价格必须能随日期变化 ——
    固定价没法构造「第 30 天收盘跌破止损线、但前几天不破」这种场景。
    """

    def fake_price(code, date_str=None, *args, **kwargs):
        return mapping.get(date_str, default)

    return fake_price


class _RotationEngineCase(unittest.TestCase):
    """统一打桩：全局配置、extract_features（它会真去拉 K 线）、基准 K 线库。"""

    def setUp(self):
        for patcher in (
            mock.patch.object(bt, "get_config", return_value=APP_CONFIG),
            mock.patch("backend.config.get_config", return_value=APP_CONFIG),
            mock.patch.object(qs, "extract_features", return_value=None),
            # _calc_metrics → _benchmark_metrics 会读基准 K 线；返回 None 即
            # 「覆盖不足」，不联网、不连库，也不影响本文件断言的键。
            mock.patch("backend.engine.bar_store.load_bars", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _engine(self, **overrides):
        return bt.BacktestEngine(_cfg(**overrides))

    def _patches(self, scores=None, *, open_prices=None, close_prices=None,
                 open_price=10.0, close_price=10.0):
        """打桩评分与行情价格，返回一个可直接 with 的 ExitStack。"""
        stack = ExitStack()
        # evaluate_symbol 在 backtest 模块顶部以转发函数形式存在，patch 这个名字生效
        stack.enter_context(mock.patch(
            "backend.engine.backtest.evaluate_symbol",
            side_effect=_score_map(scores or SCORES)))
        stack.enter_context(mock.patch.object(
            qs, "get_open_price",
            side_effect=_price_map(open_prices or {}, open_price)))
        stack.enter_context(mock.patch.object(
            qs, "get_close_price",
            side_effect=_price_map(close_prices or {}, close_price)))
        return stack

    def _day(self, eng, date_str, scores=None, **prices):
        """跑一个交易日的 `_simulate_day`（收盘决策 → 次日开盘才成交）。"""
        with self._patches(scores, **prices):
            eng._simulate_day(date_str)


class DefaultOffTest(_RotationEngineCase):
    """默认关闭：不触发、不新增 metrics 键，输出与改动前逐字节一致。"""

    def test_missing_rotation_key_is_off(self):
        eng = self._engine(universe=["600519"])
        self.assertEqual(eng.rotation, {}, "缺省 rotation 要归一成空 dict")
        self.assertEqual(eng.max_hold_days, 0)

    def test_off_orders_and_metrics_identical_to_explicit_zero(self):
        """不传 rotation 与显式 max_hold_days=0：orders/nav/metrics 逐字节相同。

        窗口刻意拉长到 175 天：如果规则漏开（默认没关住），这一笔一定会被
        换仓，orders 不可能还相同。
        """
        days = ("2026-01-05", "2026-01-06", "2026-06-30", "2026-07-01")

        def _run(extra):
            eng = self._engine(universe=["600519"], **extra)
            for day in days:
                self._day(eng, day)
            with self._patches(close_price=10.0):
                eng._close_all_positions("2026-07-01")
            return eng, eng._build_result("done")

        eng_off, off = _run({})
        eng_zero, zero = _run({"rotation": {"max_hold_days": 0}})

        self.assertEqual(eng_off.max_hold_days, 0)
        self.assertEqual(eng_zero.max_hold_days, 0)
        self.assertEqual(
            json.dumps(off["orders"], ensure_ascii=False),
            json.dumps(zero["orders"], ensure_ascii=False),
            "关闭时 orders 必须逐字节一致")
        self.assertEqual(
            json.dumps(off["nav_curve"], ensure_ascii=False),
            json.dumps(zero["nav_curve"], ensure_ascii=False),
            "关闭时 nav_curve 必须逐字节一致")
        self.assertEqual(
            json.dumps(off["metrics"], ensure_ascii=False),
            json.dumps(zero["metrics"], ensure_ascii=False),
            "关闭时 metrics 必须逐字节一致")

        # 场景本身对规则敏感：同一窗口开 30 天一定会换仓（否则上面的「相同」
        # 只证明了两次都没成交，证明不了规则没被误触发）。
        _, on = _run({"rotation": {"max_hold_days": 30}})
        self.assertTrue(
            any(str(o.get("reason", "")).startswith("到期换仓")
                for o in on["orders"]),
            on["orders"])

    def test_off_metrics_keys_unchanged(self):
        """关闭时不多出该开关专属的键；其余键固定（含 breakeven_trades）。"""
        eng = self._engine(universe=["600519"])
        for day in ("2026-01-05", "2026-01-06"):
            self._day(eng, day)
        with self._patches(close_price=10.0):
            eng._close_all_positions("2026-01-07")

        metrics = eng._build_result("done")["metrics"]
        self.assertEqual(list(metrics), [
            "total_return", "annual_return", "max_drawdown", "sharpe",
            "win_rate", "profit_factor", "total_trades", "breakeven_trades",
            "total_days", "final_assets", "avg_hold_days",
            "benchmark_symbol", "benchmark_return", "excess_return",
            "benchmark_window", "benchmark_note",
            "skipped_no_data", "skipped_no_price", "exit_reasons", "data_snapshot",
            "selection_random_seed",
            "selection_rank",
            "selection_rank_requested",
            "max_etf_picks", "max_etf_picks_requested",
        ])
        self.assertEqual(metrics["exit_reasons"], {"回测结束平仓": 1})

    def test_off_never_rotates_even_after_a_year(self):
        """关闭时持有一整年也不产生卖单：没有时间维度这条路径。"""
        eng = self._engine(universe=["600519"])
        for day in ("2026-01-05", "2026-01-06", "2027-01-06"):
            self._day(eng, day)

        self.assertEqual([o["action"] for o in eng.orders], ["买入"])
        self.assertEqual(eng.pending_sells, [])
        self.assertEqual(list(eng.positions), ["600519"])


class RotationTest(_RotationEngineCase):
    """开启后：到点排队、次日开盘卖、不重复、不抢止损/止盈。"""

    def test_queued_at_close_of_buy_date_plus_n_and_sold_next_open(self):
        eng = self._engine(universe=["600519"], rotation={"max_hold_days": 30})
        self.assertEqual(eng.max_hold_days, 30)

        self._day(eng, "2026-01-05")     # 收盘选股
        self._day(eng, "2026-01-06")     # 开盘买入 → buy_date=2026-01-06
        self.assertEqual([o["action"] for o in eng.orders], ["买入"])
        self.assertEqual(eng.pending_sells, [])

        self._day(eng, "2026-02-04")     # +29 天：差一天，不卖
        self.assertEqual(eng.pending_sells, [])
        self.assertEqual([o["action"] for o in eng.orders], ["买入"])

        self._day(eng, "2026-02-05")     # +30 天：收盘排队
        self.assertEqual(len(eng.pending_sells), 1)
        self.assertEqual(eng.pending_sells[0],
                         {"code": "600519", "reason": "到期换仓 30天"})

        # 次日开盘价 11.5 成交（不是收盘价 10）
        self._day(eng, "2026-02-06", open_price=11.5, close_price=11.5)
        sells = [o for o in eng.orders if o["action"] == "卖出"]
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["date"], "2026-02-06")
        self.assertEqual(sells[0]["price"], 11.5, "必须按次日开盘价成交")
        self.assertTrue(sells[0]["reason"].startswith("到期换仓 30天"),
                        sells[0]["reason"])
        # reason 用决策日收盘口径（30 天），成交单 hold_days 用执行日口径（31 天）
        self.assertEqual(sells[0]["hold_days"], 31)
        self.assertEqual(eng.positions, {})

    def test_not_sold_before_n_days(self):
        """N=30、持有 10 天：不排队、不卖，仓位原样保留。"""
        eng = self._engine(universe=["600519"], rotation={"max_hold_days": 30})
        self._day(eng, "2026-01-05")
        self._day(eng, "2026-01-06")
        self._day(eng, "2026-01-16")     # 持有 10 天

        self.assertEqual(eng.pending_sells, [])
        self.assertEqual([o["action"] for o in eng.orders], ["买入"])
        self.assertEqual(list(eng.positions), ["600519"])

    def test_each_position_is_queued_at_most_once_per_day(self):
        """三只持仓同时到期：各排一次卖单，不能有重复 code。"""
        eng = self._engine(universe=["600519", "000858", "601318"],
                           rotation={"max_hold_days": 30})
        self._day(eng, "2026-01-05")
        self._day(eng, "2026-01-06")
        self.assertEqual(len(eng.positions), 3)

        self._day(eng, "2026-02-05")
        codes = [o["code"] for o in eng.pending_sells]
        self.assertEqual(sorted(codes), ["000858", "600519", "601318"])
        self.assertEqual(len(codes), len(set(codes)), "同一只票不能重复排卖")

    def test_stop_loss_wins_over_rotation(self):
        """同一天既破止损线又满 30 天：reason 必须是止损，且只有一张卖单。"""
        eng = self._engine(universe=["600519"], rotation={"max_hold_days": 30},
                           risk_overrides={"stop_loss_pct": 0.08})
        self._day(eng, "2026-01-05")
        self._day(eng, "2026-01-06")     # 买入价 10 → 止损线 9.2
        self._day(eng, "2026-02-05", close_price=9.0)   # 第 30 天，-10% 破线

        self.assertEqual(len(eng.pending_sells), 1, "同一只票一天只能排一次卖出")
        reason = eng.pending_sells[0]["reason"]
        self.assertTrue(reason.startswith("止损"), reason)
        self.assertNotIn("到期换仓", reason)

        self._day(eng, "2026-02-06", open_price=9.0, close_price=9.0)
        sells = [o for o in eng.orders if o["action"] == "卖出"]
        self.assertEqual(len(sells), 1)
        self.assertTrue(sells[0]["reason"].startswith("止损"))
        self.assertEqual(eng._count_exit_reasons(), {"止损": 1})

    def test_take_profit_wins_over_rotation(self):
        """止盈同理：已排上的仓位不再被到期换仓重复 append。"""
        eng = self._engine(universe=["600519"], rotation={"max_hold_days": 30},
                           risk_overrides={"take_profit_pct": 0.2})
        self._day(eng, "2026-01-05")
        self._day(eng, "2026-01-06")
        self._day(eng, "2026-02-05", close_price=12.0)   # 第 30 天，+20% 止盈

        self.assertEqual(len(eng.pending_sells), 1)
        reason = eng.pending_sells[0]["reason"]
        self.assertTrue(reason.startswith("止盈"), reason)
        self.assertNotIn("到期换仓", reason)

    def test_exit_reasons_bucket_rotation_and_unknown_zero(self):
        """metrics["exit_reasons"] 把到期换仓计入独立桶，unknown 为 0。"""
        eng = self._engine(universe=["600519", "000858"], top_n=1,
                           risk_overrides={"max_stocks": 1},
                           rotation={"max_hold_days": 30})
        self._day(eng, "2026-01-05")     # 选 600519
        self._day(eng, "2026-01-06")     # 开盘买入 600519，占满唯一名额
        self._day(eng, "2026-02-05")     # 收盘：排队卖 600519 + 选 000858
        self.assertEqual([o["code"] for o in eng.pending_sells], ["600519"])
        self.assertEqual([o["code"] for o in eng.pending_buys], ["000858"])

        self._day(eng, "2026-02-06")     # 开盘先卖 600519，再买 000858
        with self._patches(close_price=10.0):
            eng._close_all_positions("2026-02-07")

        metrics = eng._build_result("done")["metrics"]
        self.assertEqual(metrics["exit_reasons"],
                         {"到期换仓": 1, "回测结束平仓": 1})
        self.assertEqual(metrics["exit_reasons"].get("unknown", 0), 0)
        self.assertEqual(sum(metrics["exit_reasons"].values()),
                         metrics["total_trades"])
        self.assertEqual(metrics["total_trades"], 2)

    def test_rotation_sell_frees_a_slot_for_a_new_symbol(self):
        """换仓卖出后名额立即释放：次日开盘同一轮里先卖后买。"""
        eng = self._engine(universe=["600519", "000858"], top_n=1,
                           risk_overrides={"max_stocks": 1},
                           rotation={"max_hold_days": 30})
        self._day(eng, "2026-01-05")
        self._day(eng, "2026-01-06")
        self.assertEqual(list(eng.positions), ["600519"])
        self.assertEqual(len(eng.positions), eng.max_stocks, "先占满名额")

        self._day(eng, "2026-02-05")     # 收盘：名额已释放，选下一只
        self.assertEqual([o["code"] for o in eng.pending_sells], ["600519"])
        self.assertEqual([o["code"] for o in eng.pending_buys], ["000858"])

        self._day(eng, "2026-02-06")     # 开盘：先卖后买
        self.assertEqual(list(eng.positions), ["000858"])
        self.assertEqual(
            [(o["action"], o["code"], o["date"]) for o in eng.orders],
            [("买入", "600519", "2026-01-06"),
             ("卖出", "600519", "2026-02-06"),
             ("买入", "000858", "2026-02-06")],
        )
        self.assertEqual(eng.orders[1]["reason"], "到期换仓 30天")


class IllegalConfigTest(_RotationEngineCase):
    """非法 max_hold_days 一律按 0（关闭）处理，不抛错。"""

    BAD_VALUES = (-1, -0.5, "-1", "abc", "30x", None, "", 0, float("nan"),
                  float("inf"))

    def test_illegal_values_are_equivalent_to_off(self):
        for bad in self.BAD_VALUES:
            with self.subTest(max_hold_days=bad):
                eng = self._engine(universe=["600519"],
                                   rotation={"max_hold_days": bad})
                self.assertEqual(eng.max_hold_days, 0)
                # 持有一整年也不该产生卖单（等价于关闭）
                for day in ("2026-01-05", "2026-01-06", "2026-12-31"):
                    self._day(eng, day)
                self.assertEqual([o["action"] for o in eng.orders], ["买入"])
                self.assertEqual(eng.pending_sells, [])

    def test_non_dict_rotation_config_is_off(self):
        """rotation 本身写错（字符串/列表/数字）也不能让回测初始化炸掉。"""
        for bad in ("abc", ["max_hold_days"], 30, 0.0):
            with self.subTest(rotation=bad):
                eng = self._engine(universe=["600519"], rotation=bad)
                self.assertEqual(eng.max_hold_days, 0)


class StopLosersAfterDaysTest(_RotationEngineCase):
    """条件式时间止损：满 N 天且浮亏才卖，浮盈不卖。

    时间轴（买在 2026-01-06 开盘，持自然日）：
    2026-03-06 = 59 天（未满）、2026-03-07 = 60 天（满）、2026-03-08 = 61 天（执行日）。
    """

    def test_loss_held_n_days_sold_next_open_with_exact_reason(self):
        """浮亏 + 持有 60 天 → 收盘排队，次日开盘卖，reason 恰好 `浮亏到期 60天`。"""
        eng = self._engine(universe=["600519"],
                           rotation={"stop_losers_after_days": 60})
        self.assertEqual(eng.stop_losers_after_days, 60)

        self._day(eng, "2026-01-05")                  # 收盘选股
        self._day(eng, "2026-01-06")                  # 开盘买入 10.0，buy_date=01-06
        self.assertEqual([o["action"] for o in eng.orders], ["买入"])
        self.assertEqual(eng.pending_sells, [])

        self._day(eng, "2026-03-07", close_price=9.0)  # 满 60 天，浮亏 10%
        self.assertEqual(eng.pending_sells,
                         [{"code": "600519", "reason": "浮亏到期 60天"}])

        self._day(eng, "2026-03-08", open_price=9.0, close_price=9.0)
        sells = [o for o in eng.orders if o["action"] == "卖出"]
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["date"], "2026-03-08")
        self.assertEqual(sells[0]["price"], 9.0, "必须按次日开盘价成交")
        self.assertEqual(sells[0]["reason"], "浮亏到期 60天")
        # reason 是决策日收盘口径（60 天），成交单 hold_days 是执行日口径（61）
        self.assertEqual(sells[0]["hold_days"], 61)
        self.assertEqual(eng.positions, {})

    def test_profit_held_n_days_is_not_sold(self):
        """浮盈 + 满 60 天：不卖。对照组 max_hold_days=60 会卖。"""
        eng = self._engine(universe=["600519"],
                           rotation={"stop_losers_after_days": 60})
        self._day(eng, "2026-01-05")
        self._day(eng, "2026-01-06")
        self._day(eng, "2026-03-07", close_price=11.0)   # +10% 浮盈
        self.assertEqual(eng.pending_sells, [],
                         "浮盈的仓位不该被条件式时间止损砍掉")
        self.assertEqual([o["action"] for o in eng.orders], ["买入"])
        self.assertEqual(list(eng.positions), ["600519"])

        # 同一窗口换无条件上限就会换仓：证明上面的「不卖」是浮盈豁免，
        # 而不是规则整体没生效。
        control = self._engine(universe=["600519"],
                               rotation={"max_hold_days": 60})
        self._day(control, "2026-01-05")
        self._day(control, "2026-01-06")
        self._day(control, "2026-03-07", close_price=11.0)
        self.assertEqual([o["code"] for o in control.pending_sells], ["600519"])
        self.assertEqual(control.pending_sells[0]["reason"], "到期换仓 60天")

    def test_loss_before_n_days_is_not_sold(self):
        """浮亏但只持有 59 天：不满阈值，不卖。"""
        eng = self._engine(universe=["600519"],
                           rotation={"stop_losers_after_days": 60})
        self._day(eng, "2026-01-05")
        self._day(eng, "2026-01-06")
        self._day(eng, "2026-03-06", close_price=9.0)    # 59 天
        self.assertEqual(eng.pending_sells, [])
        self.assertEqual([o["action"] for o in eng.orders], ["买入"])

    def test_breakeven_is_not_sold_but_tiny_loss_is(self):
        """`pnl_pct < 0` 严格小于：打平不卖；微亏（-0.1%）就卖。"""
        flat = self._engine(universe=["600519"],
                            rotation={"stop_losers_after_days": 60})
        self._day(flat, "2026-01-05")
        self._day(flat, "2026-01-06")
        self._day(flat, "2026-03-07", close_price=10.0)  # 与成本相同，pnl == 0
        self.assertEqual(flat.pending_sells, [], "打平不算浮亏")

        tiny = self._engine(universe=["600519"],
                            rotation={"stop_losers_after_days": 60})
        self._day(tiny, "2026-01-05")
        self._day(tiny, "2026-01-06")
        self._day(tiny, "2026-03-07", close_price=9.99)  # -0.1%
        self.assertEqual([o["code"] for o in tiny.pending_sells], ["600519"])
        self.assertEqual(tiny.pending_sells[0]["reason"], "浮亏到期 60天")

    def test_stop_loss_wins_over_stop_losers(self):
        """同一天既破止损线又满 60 天浮亏：reason 必须走止损，且只排一次。"""
        eng = self._engine(universe=["600519"],
                           rotation={"stop_losers_after_days": 60},
                           risk_overrides={"stop_loss_pct": 0.08})
        self._day(eng, "2026-01-05")
        self._day(eng, "2026-01-06")                    # 买 10.0 → 止损线 9.2
        self._day(eng, "2026-03-07", close_price=9.0)   # 第 60 天，-10% 破线

        self.assertEqual(len(eng.pending_sells), 1, "同一只票一天只能排一次卖出")
        reason = eng.pending_sells[0]["reason"]
        self.assertTrue(reason.startswith("止损"), reason)
        self.assertNotIn("浮亏到期", reason)

        self._day(eng, "2026-03-08", open_price=9.0, close_price=9.0)
        sells = [o for o in eng.orders if o["action"] == "卖出"]
        self.assertEqual(len(sells), 1)
        self.assertTrue(sells[0]["reason"].startswith("止损"))
        self.assertEqual(eng._count_exit_reasons(), {"止损": 1})

    def test_exit_reasons_bucket_stop_losers_and_unknown_zero(self):
        """`浮亏到期` 单独成桶，unknown 为 0，且各桶之和等于 total_trades。"""
        eng = self._engine(universe=["600519"],
                           rotation={"stop_losers_after_days": 60})
        self._day(eng, "2026-01-05")
        self._day(eng, "2026-01-06")
        self._day(eng, "2026-03-07", close_price=9.0)   # 排队：浮亏到期
        self._day(eng, "2026-03-08", open_price=9.0, close_price=9.0)  # 成交
        self._day(eng, "2026-03-09", close_price=10.0)  # 开盘重新买入（新仓）
        with self._patches(close_price=10.0):
            eng._close_all_positions("2026-03-10")

        metrics = eng._build_result("done")["metrics"]
        self.assertEqual(metrics["exit_reasons"],
                         {"浮亏到期": 1, "回测结束平仓": 1})
        self.assertEqual(metrics["exit_reasons"].get("unknown", 0), 0)
        self.assertEqual(sum(metrics["exit_reasons"].values()),
                         metrics["total_trades"])
        self.assertEqual(metrics["total_trades"], 2)
        sells = [o for o in eng.orders if o["action"] == "卖出"]
        reasons = [o["reason"] for o in sells]
        self.assertIn("浮亏到期 60天", reasons)
        # 新路径不往卖单上加字段：结构与既有卖单完全一致。
        self.assertEqual(list(sells[0]), [
            "date", "code", "action", "price", "quantity", "amount",
            "commission", "stamp_duty", "reason", "pnl", "hold_days",
        ])

    def test_sell_frees_a_slot_for_a_new_symbol(self):
        """浮亏到期卖出后名额立即释放：次日开盘同一轮里先卖后买。"""
        eng = self._engine(universe=["600519", "000858"], top_n=1,
                           risk_overrides={"max_stocks": 1},
                           rotation={"stop_losers_after_days": 60})
        self._day(eng, "2026-01-05")     # 选 600519
        self._day(eng, "2026-01-06")     # 买入 600519，占满唯一名额
        self.assertEqual(list(eng.positions), ["600519"])

        self._day(eng, "2026-03-07", close_price=9.0)   # 浮亏到期 + 选下一只
        self.assertEqual([o["code"] for o in eng.pending_sells], ["600519"])
        self.assertEqual([o["code"] for o in eng.pending_buys], ["000858"])

        self._day(eng, "2026-03-08")     # 开盘：先卖后买
        self.assertEqual(list(eng.positions), ["000858"])
        self.assertEqual(
            [(o["action"], o["code"], o["date"]) for o in eng.orders],
            [("买入", "600519", "2026-01-06"),
             ("卖出", "600519", "2026-03-08"),
             ("买入", "000858", "2026-03-08")],
        )
        self.assertEqual(eng.orders[1]["reason"], "浮亏到期 60天")

    def test_parse_rules_match_max_hold_days(self):
        """解析口径与 max_hold_days 一致：int() 截断、0/缺省即关闭、互不影响。"""
        for raw, expected in ((60, 60), ("60", 60), (" 60 ", 60),
                              (60.9, 60), (True, 1), (0, 0)):
            with self.subTest(stop_losers_after_days=raw):
                eng = self._engine(
                    universe=["600519"],
                    rotation={"stop_losers_after_days": raw})
                self.assertEqual(eng.stop_losers_after_days, expected)
                self.assertEqual(eng.max_hold_days, 0, "两个参数互不影响")

        eng = self._engine(universe=["600519"], rotation={"max_hold_days": 30})
        self.assertEqual(eng.stop_losers_after_days, 0, "缺省即关闭")


class BothThresholdsTest(_RotationEngineCase):
    """两个时间阈值同时开：无条件分支优先，条件式分支只补浮亏。"""

    def test_loss_past_both_thresholds_uses_unconditional_rotation(self):
        """浮亏 + 两个阈值都满：reason 是 `到期换仓`，不是「浮亏到期」。"""
        eng = self._engine(universe=["600519"],
                           rotation={"max_hold_days": 30,
                                     "stop_losers_after_days": 60})
        self.assertEqual((eng.max_hold_days, eng.stop_losers_after_days), (30, 60))
        self._day(eng, "2026-01-05")
        self._day(eng, "2026-01-06")
        self._day(eng, "2026-03-07", close_price=9.0)   # 60 天，两个阈值都满

        self.assertEqual(len(eng.pending_sells), 1, "同一只票一天只能排一次卖出")
        self.assertEqual(eng.pending_sells[0]["reason"], "到期换仓 60天")
        self.assertNotIn("浮亏到期", eng.pending_sells[0]["reason"])

    def test_profit_past_max_hold_days_uses_rotation(self):
        """浮盈 + 满 max_hold_days：无条件上限照样换仓。"""
        eng = self._engine(universe=["600519"],
                           rotation={"max_hold_days": 60,
                                     "stop_losers_after_days": 30})
        self._day(eng, "2026-01-05")
        self._day(eng, "2026-01-06")
        self._day(eng, "2026-03-07", close_price=11.0)  # 60 天：满 30、满 60
        self.assertEqual(eng.pending_sells,
                         [{"code": "600519", "reason": "到期换仓 60天"}])

    def test_profit_past_stop_losers_only_is_not_sold(self):
        """浮盈 + 满 stop_losers 但未满 max_hold_days：不卖。"""
        eng = self._engine(universe=["600519"],
                           rotation={"max_hold_days": 90,
                                     "stop_losers_after_days": 30})
        self._day(eng, "2026-01-05")
        self._day(eng, "2026-01-06")
        self._day(eng, "2026-03-07", close_price=11.0)  # 60 天：满 30、未满 90
        self.assertEqual(eng.pending_sells, [])
        self.assertEqual([o["action"] for o in eng.orders], ["买入"])
        self.assertEqual(list(eng.positions), ["600519"])

    def test_loss_past_stop_losers_only_is_sold(self):
        """浮亏 + 只满 stop_losers（max_hold_days 还很远）：走条件式分支。"""
        eng = self._engine(universe=["600519"],
                           rotation={"max_hold_days": 90,
                                     "stop_losers_after_days": 30})
        self._day(eng, "2026-01-05")
        self._day(eng, "2026-01-06")
        self._day(eng, "2026-03-07", close_price=9.0)   # 60 天，浮亏 10%
        self.assertEqual(eng.pending_sells,
                         [{"code": "600519", "reason": "浮亏到期 60天"}])


class StopLosersDefaultOffTest(_RotationEngineCase):
    """默认关闭：不新增字段，orders/nav_curve/metrics 逐字节不变。"""

    def test_off_orders_and_metrics_identical_to_explicit_zero(self):
        """不传 rotation 与两个参数都显式 0：输出逐字节相同。

        价格路径刻意留 10% 浮亏、窗口 60 天：规则一旦漏开（默认没关住），
        这一笔一定会被「浮亏到期」卖掉，orders 不可能还相同。
        """
        days = ("2026-01-05", "2026-01-06", "2026-03-07", "2026-03-08")

        def _run(extra):
            eng = self._engine(universe=["600519"], **extra)
            for day in days:
                self._day(eng, day, close_price=9.0)
            with self._patches(close_price=9.0):
                eng._close_all_positions("2026-03-08")
            return eng, eng._build_result("done")

        eng_off, off = _run({})
        eng_zero, zero = _run({"rotation": {"max_hold_days": 0,
                                           "stop_losers_after_days": 0}})

        self.assertEqual(eng_off.stop_losers_after_days, 0)
        self.assertEqual(eng_zero.stop_losers_after_days, 0)
        self.assertEqual(
            json.dumps(off["orders"], ensure_ascii=False),
            json.dumps(zero["orders"], ensure_ascii=False),
            "关闭时 orders 必须逐字节一致")
        self.assertEqual(
            json.dumps(off["nav_curve"], ensure_ascii=False),
            json.dumps(zero["nav_curve"], ensure_ascii=False),
            "关闭时 nav_curve 必须逐字节一致")
        self.assertEqual(
            json.dumps(off["metrics"], ensure_ascii=False),
            json.dumps(zero["metrics"], ensure_ascii=False),
            "关闭时 metrics 必须逐字节一致")

        # 场景本身对规则敏感：同一窗口开 60 天浮亏到期一定会卖（否则上面的
        # 「相同」只证明了两次都没成交，证明不了规则没被误触发）。
        _, on = _run({"rotation": {"stop_losers_after_days": 60}})
        self.assertTrue(
            any(str(o.get("reason", "")).startswith("浮亏到期")
                for o in on["orders"]),
            on["orders"])

    def test_off_metrics_keys_unchanged(self):
        """关闭时不多出该开关专属的键；其余键固定（含 breakeven_trades）。"""
        eng = self._engine(universe=["600519"],
                           rotation={"max_hold_days": 0,
                                     "stop_losers_after_days": 0})
        for day in ("2026-01-05", "2026-01-06"):
            self._day(eng, day)
        with self._patches(close_price=10.0):
            eng._close_all_positions("2026-01-07")

        metrics = eng._build_result("done")["metrics"]
        self.assertEqual(list(metrics), [
            "total_return", "annual_return", "max_drawdown", "sharpe",
            "win_rate", "profit_factor", "total_trades", "breakeven_trades",
            "total_days", "final_assets", "avg_hold_days",
            "benchmark_symbol", "benchmark_return", "excess_return",
            "benchmark_window", "benchmark_note",
            "skipped_no_data", "skipped_no_price", "exit_reasons", "data_snapshot",
            "selection_random_seed",
            "selection_rank",
            "selection_rank_requested",
            "max_etf_picks", "max_etf_picks_requested",
        ])
        self.assertEqual(metrics["exit_reasons"], {"回测结束平仓": 1})

    def test_illegal_values_equivalent_to_off(self):
        """非法 stop_losers_after_days 一律按 0（关闭），不抛错。"""
        bad_values = (-1, -0.5, "-1", "abc", "60x", None, "", 0,
                      float("nan"), float("inf"))
        for bad in bad_values:
            with self.subTest(stop_losers_after_days=bad):
                eng = self._engine(
                    universe=["600519"],
                    rotation={"stop_losers_after_days": bad})
                self.assertEqual(eng.stop_losers_after_days, 0)
                # 浮亏 + 满 60 天也不卖（等价于关闭）
                for day in ("2026-01-05", "2026-01-06", "2026-03-07"):
                    self._day(eng, day, close_price=9.0)
                self.assertEqual(eng.pending_sells, [])
                self.assertEqual([o["action"] for o in eng.orders], ["买入"])

    def test_non_dict_rotation_config_is_off(self):
        """rotation 本身写错也不能让回测初始化炸掉。"""
        for bad in ("abc", ["stop_losers_after_days"], 30, 0.0):
            with self.subTest(rotation=bad):
                eng = self._engine(universe=["600519"], rotation=bad)
                self.assertEqual(eng.stop_losers_after_days, 0)
                self.assertEqual(eng.max_hold_days, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
