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
        """关闭时 metrics 的键集合/顺序仍是改动前那一套（不多任何键）。"""
        eng = self._engine(universe=["600519"])
        for day in ("2026-01-05", "2026-01-06"):
            self._day(eng, day)
        with self._patches(close_price=10.0):
            eng._close_all_positions("2026-01-07")

        metrics = eng._build_result("done")["metrics"]
        self.assertEqual(list(metrics), [
            "total_return", "annual_return", "max_drawdown", "sharpe",
            "win_rate", "profit_factor", "total_trades", "total_days",
            "final_assets", "avg_hold_days",
            "benchmark_symbol", "benchmark_return", "excess_return",
            "benchmark_window", "benchmark_note",
            "skipped_no_data", "exit_reasons",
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
