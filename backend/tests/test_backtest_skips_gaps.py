"""回测选股：K 线不足（evaluable=False）的标的不参与排名。

对应 `backend/engine/backtest.py::_simulate_day` 第 4 段选股循环：老逻辑拿
`result.get("score", 0.5)` 直接排名，没数据的标的靠占位分 0.5 混进前排，
排序时还会把 top_n 名额从真有信号的票身上挤走。

这里全部打桩：不打桩 `evaluate_symbol` 会走真实行情抓取（akshare/baostock），
测试既慢又不确定。
"""

import unittest
from contextlib import ExitStack
from unittest import mock

from backend.engine import backtest as bt
from backend.engine import qbot_strategies as qs


# 引擎初始化 / 卖出印花税都会读全局配置。打桩掉，避免测试去读 config.yaml、
# 更避免 get_db() 去连 MongoDB（候选主机解析失败 + 5 秒超时，能把单测拖成分钟级）。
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

# 手工构造的最小 universe：两只个股（指数 IDX000300 那种会被选股循环过滤掉，
# 这里不需要）。止损/止盈放宽到 50%，保证「价格不动」时不会误触发平仓，
# 让「有没有买单」只取决于 evaluable。
ENGINE_CFG = {
    "start_date": "2026-01-05", "end_date": "2026-01-09",
    "initial_cash": 100_000, "top_n": 3,
    "universe": ["600519", "000858"],
    "risk_overrides": {
        "max_stocks": 5, "max_position_pct": 0.2,
        "stop_loss_pct": 0.5, "take_profit_pct": 0.5,
    },
}


class _SkipsGapsEngineCase(unittest.TestCase):
    """统一打桩：全局配置、extract_features（它会真去拉 K 线）。"""

    def setUp(self):
        for patcher in (
            mock.patch.object(bt, "get_config", return_value=APP_CONFIG),
            mock.patch("backend.config.get_config", return_value=APP_CONFIG),
            mock.patch.object(qs, "extract_features", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _engine(self):
        return bt.BacktestEngine(dict(ENGINE_CFG))

    def _patches(self, eval_fn, *, open_price=10.0, close_price=10.0):
        """打桩评分与行情价格，返回一个可直接 with 的 ExitStack。"""
        stack = ExitStack()
        # evaluate_symbol 在模块顶部以转发函数形式存在，patch 这个名字才生效
        stack.enter_context(mock.patch(
            "backend.engine.backtest.evaluate_symbol", side_effect=eval_fn))
        stack.enter_context(mock.patch.object(
            qs, "get_open_price", return_value=open_price))
        stack.enter_context(mock.patch.object(
            qs, "get_close_price", return_value=close_price))
        return stack


class SkipsGapsTest(_SkipsGapsEngineCase):
    def test_unevaluable_symbol_is_skipped_and_counted(self):
        """全部标的 evaluable=False → 当日不买、不报错，skipped_no_data 累加。"""
        eng = self._engine()
        seen = []

        def fake_eval(code, instrument_type=None, *, as_of_date=None):
            seen.append(code)
            return {"score": 0.9, "evaluable": False, "data_gap": "bars"}

        with self._patches(fake_eval), \
                self.assertLogs(bt.logger, level="WARNING") as logs:
            eng._simulate_day("2026-01-05")

        # 两只都问过（不是提前短路），但一只都没进候选
        self.assertEqual(sorted(seen), ["000858", "600519"])
        self.assertEqual(eng.pending_buys, [])
        self.assertEqual(eng.skipped_no_data, 2)
        # 整日全不可评必须有日志留痕，否则净值曲线上的「不交易」会被误读成择时
        self.assertTrue(any("K 线不足" in line for line in logs.output), logs.output)

    def test_evaluable_symbol_still_bought(self):
        """evaluable=True 的标的照常进候选，次日开盘真的成交。"""
        eng = self._engine()

        def fake_eval(code, instrument_type=None, *, as_of_date=None):
            return {"score": 0.9, "signals": [], "evaluable": True}

        with self._patches(fake_eval):
            eng._simulate_day("2026-01-05")     # 收盘决策
        self.assertEqual(sorted(o["code"] for o in eng.pending_buys),
                         ["000858", "600519"])
        self.assertEqual(eng.skipped_no_data, 0)

        with self._patches(fake_eval):
            eng._simulate_day("2026-01-06")     # 次日开盘执行
        bought = sorted(o["code"] for o in eng.orders if o["action"] == "买入")
        self.assertEqual(bought, ["000858", "600519"])
        self.assertLess(eng.cash, eng.initial_cash)

    def test_legacy_result_without_evaluable_key_is_treated_as_evaluable(self):
        """旧返回值没有 evaluable 键 → 视为 True，不能把老数据全判死。"""
        eng = self._engine()

        def fake_eval(code, instrument_type=None, *, as_of_date=None):
            return {"score": 0.9, "signals": []}

        with self._patches(fake_eval):
            eng._simulate_day("2026-01-05")

        self.assertEqual(eng.skipped_no_data, 0)
        self.assertEqual(sorted(o["code"] for o in eng.pending_buys),
                         ["000858", "600519"])

    def test_recovers_next_day_after_all_skipped(self):
        """全不可评的一天只是空仓，不影响次日恢复正常选股。"""
        eng = self._engine()
        state = {"evaluable": False}

        def fake_eval(code, instrument_type=None, *, as_of_date=None):
            return {"score": 0.9, "signals": [], "evaluable": state["evaluable"]}

        with self._patches(fake_eval), self.assertLogs(bt.logger, level="WARNING"):
            eng._simulate_day("2026-01-05")
        self.assertEqual(eng.pending_buys, [])
        self.assertEqual(eng.skipped_no_data, 2)

        state["evaluable"] = True
        with self._patches(fake_eval):
            eng._simulate_day("2026-01-06")
        self.assertEqual(sorted(o["code"] for o in eng.pending_buys),
                         ["000858", "600519"])

    def test_metrics_contain_skipped_no_data_and_exit_reasons(self):
        """metrics 新增两键；exit_reasons 是 dict、值为 int，且与卖出单数一致。"""
        eng = self._engine()

        def fake_eval(code, instrument_type=None, *, as_of_date=None):
            return {"score": 0.9, "signals": [], "evaluable": True}

        with self._patches(fake_eval):
            eng._simulate_day("2026-01-05")
            eng._simulate_day("2026-01-06")
        # 回测结束按收盘价平仓 → 卖出单 reason 以 "回测结束平仓" 开头
        with self._patches(fake_eval, close_price=12.0):
            eng._close_all_positions("2026-01-07")

        metrics = eng._build_result("done")["metrics"]
        self.assertIsInstance(metrics, dict)
        self.assertIn("skipped_no_data", metrics)
        self.assertIn("exit_reasons", metrics)
        self.assertEqual(metrics["skipped_no_data"], 0)
        self.assertIsInstance(metrics["exit_reasons"], dict)
        self.assertTrue(
            all(isinstance(v, int) for v in metrics["exit_reasons"].values()),
            metrics["exit_reasons"],
        )

        sells = [o for o in eng.orders if o["action"] == "卖出"]
        self.assertEqual(len(sells), 2)
        self.assertEqual(sum(metrics["exit_reasons"].values()), len(sells))
        self.assertEqual(metrics["exit_reasons"].get("回测结束平仓"), len(sells))

    def test_metrics_keys_present_even_when_result_is_error(self):
        """status != done 时 metrics 原为 {}，新键也必须存在（前端按 key 读）。"""
        eng = self._engine()
        metrics = eng._build_result("error", "boom")["metrics"]
        self.assertEqual(metrics["skipped_no_data"], 0)
        self.assertEqual(metrics["exit_reasons"], {})

    def test_exit_reason_buckets(self):
        """卖出 reason 按前缀分桶；只有卖出单计数；无原因归 unknown。"""
        eng = self._engine()
        eng.orders = [
            {"action": "卖出", "reason": "止损(ATR) -8.3%，线 ¥9.20"},
            {"action": "卖出", "reason": "止损(pct) -8.0%，线 ¥9.20"},
            {"action": "卖出", "reason": "止盈 21.0%"},
            {"action": "卖出", "reason": "回测结束平仓"},
            {"action": "卖出"},
            {"action": "买入", "score": 0.9},
        ]
        self.assertEqual(eng._count_exit_reasons(), {
            "止损": 2, "止盈": 1, "回测结束平仓": 1, "unknown": 1,
        })


class SkippedNoPriceTest(_SkipsGapsEngineCase):
    """成交价取不到时：卖出顺延、买入作废，且都要计数（不能静默）。"""

    def _buy_two(self, eng):
        def fake_eval(code, instrument_type=None, *, as_of_date=None):
            return {"score": 0.9, "signals": [], "evaluable": True}

        with self._patches(fake_eval):
            eng._simulate_day("2026-01-05")   # 收盘决策
            eng._simulate_day("2026-01-06")   # 次日开盘成交
        self.assertEqual(len(eng.positions), 2)

    def test_missing_open_price_defers_sell_and_retries_next_day(self):
        eng = self._engine()
        self._buy_two(eng)
        eng.pending_sells.append({"code": "600519", "reason": "止损"})

        def fake_eval(code, instrument_type=None, *, as_of_date=None):
            return {"score": 0.9, "signals": [], "evaluable": True}

        # 第一天取不到开盘价：不成交、仓位保留、委托留着等下一日
        with self._patches(fake_eval, open_price=None, close_price=10.0):
            eng._simulate_day("2026-01-07")
        self.assertIn("600519", eng.positions)
        self.assertEqual(eng.skipped_no_price, 1)
        self.assertEqual([o["code"] for o in eng.pending_sells], ["600519"])
        self.assertFalse([o for o in eng.orders
                          if o["action"] == "卖出" and o["code"] == "600519"])

        # 第二天有价格：同一笔委托成交，跳过计数不再增加
        with self._patches(fake_eval, open_price=10.0, close_price=10.0):
            eng._simulate_day("2026-01-08")
        self.assertNotIn("600519", eng.positions)
        self.assertEqual(eng.pending_sells, [])
        self.assertEqual(eng.skipped_no_price, 1)
        sells = [o for o in eng.orders
                 if o["action"] == "卖出" and o["code"] == "600519"]
        self.assertEqual(len(sells), 1)
        self.assertEqual(eng._build_result("done")["metrics"]["skipped_no_price"], 1)

    def test_missing_open_price_drops_buy_instead_of_using_stale_price(self):
        eng = self._engine()

        def fake_eval(code, instrument_type=None, *, as_of_date=None):
            return {"score": 0.9, "signals": [], "evaluable": True}

        with self._patches(fake_eval):
            eng._simulate_day("2026-01-05")   # 决策：次日买入
        with self._patches(fake_eval, open_price=None):
            eng._simulate_day("2026-01-06")   # 开盘取不到价 → 两笔都作废
        self.assertEqual(eng.positions, {})
        self.assertEqual(eng.skipped_no_price, 2)
        # 当天收盘又会产生下一日的新委托（eval_date=01-06），那是新信号，
        # 不是 01-05 那两笔没成交的旧单 —— 旧的必须已经作废。
        self.assertTrue(all(o["eval_date"] == "2026-01-06" for o in eng.pending_buys))
        self.assertEqual([o for o in eng.orders if o["action"] == "买入"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
