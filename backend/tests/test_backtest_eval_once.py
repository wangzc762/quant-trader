"""回测主循环的评估次数守卫：同一 (标的, 交易日) 只能算一次。

背景：`backend/engine/qbot_strategies.py` 的 `evaluate_symbol` 带 45 秒进程内
缓存，但缓存只是「算得快一点」，它掩盖不了调用次数本身的问题。回测主循环
`BacktestEngine._simulate_day` 在收盘选股时调
`evaluate_symbol(code, as_of_date=date_str)`，次日开盘 `_execute_buy` 又调
`extract_features(code, as_of_date=date_str, eval_result=...)` —— 后者支持复用
已经算好的结果。这条复用链一旦断掉（`eval_result` 丢了、或主循环里新增了调用
点），同一标的同一天就会把 7 个因子再算一遍：多花时间只是小事，更要紧的是
「评估次数」这个口径从此不可信。

还有第二条重复通道：`config["universe"]` 里同一标的的两种写法（`600000` /
`600000.SH`）。归一化只去掉后缀、不去重，于是每天的选股循环会照着列表把同一
(代码, 交易日) 评估两遍，还会把同一个代码重复塞进 `pending_buys` 白占 `top_n`
名额。`BacktestEngine.__init__` 现在按首次出现顺序去重，第三条用例守住它。

为什么打桩打在 `backend.engine.qbot_strategies.evaluate_symbol` 上：
`backtest.py` 是在 `_simulate_day` / `_execute_buy` 的函数体内
`from backend.engine.qbot_strategies import evaluate_symbol` 的（调用时才导入），
模块级根本没有 `backend.engine.backtest.evaluate_symbol` 这个名字 —— patch 它会
直接 AttributeError（`create=True` 则静默失效，测试照样「通过」）。真正的解析点
是 `qbot_strategies` 的模块全局，所以打在那里；`extract_features` 内部的那次
调用走同一个全局名字，也一并被计数 —— 这正是要守的第二条路径。

全程不联网、不连库：K 线直接塞进 `qbot_strategies._bars_cache`（回测的
`_get_trading_days` / `get_open_price` / `get_close_price` / `extract_features`
都读它），`prefetch_bars`、两处 `get_config` 全部打桩。
"""
from __future__ import annotations

import datetime as dt
import time
import unittest
from collections import Counter
from unittest import mock

import pandas as pd

from backend.engine import qbot_strategies as qs

# evaluate_symbol 的最小可用返回值：字段与 `_evaluate_symbol_uncached` 对齐，
# 只保留回测真正会读的部分（score 决定是否买入，signals 供特征提取）。
_PAYLOAD = {
    "score": 0.5,
    "summary": "",
    "signals": [],
    "coverage": 1.0,
    "missing_factors": [],
    "optional_missing": [],
}

_CODES = ("600000", "000001")
_END = "2026-07-31"
_BARS = 45       # 指标前置窗口：extract_features 要求 >= 35 根 K 线
_WINDOW = 5      # 回测实际交易日数（窗口放在 K 线尾部，保证前置窗口充足）

_CFG_STUB = {
    "risk": {
        "max_position_pct": 0.2,
        "max_stocks": 2,
        "stop_loss_pct": 0.08,
        "take_profit_pct": 0.2,
    },
    "matching": {
        "commission_rate": 0.0003,
        "commission_min": 5.0,
        "stamp_duty_rate": 0.0005,
        "lot_size": 100,
    },
    "screening": {},
}


def _business_days(end: str, count: int) -> list[str]:
    day = dt.date.fromisoformat(end)
    days: list[str] = []
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day -= dt.timedelta(days=1)
    return days[::-1]


def _bars(dates: list[str]) -> pd.DataFrame:
    rows = []
    for i, date_str in enumerate(dates):
        open_price = round(10.0 + i * 0.01, 4)
        rows.append({
            "date": date_str,
            "open": open_price,
            "close": round(open_price + 0.01, 4),
            "high": round(open_price + 0.05, 4),
            "low": round(open_price - 0.05, 4),
            "volume": 1_000_000 + i,
        })
    return pd.DataFrame(rows)


class _EvaluateCounter:
    """evaluate_symbol 的计数桩：记下每次 (code, as_of_date)，score 可控。"""

    def __init__(self, score: float):
        self.score = score
        self.calls: list[tuple[str, str | None]] = []

    def __call__(self, code, instrument_type=None, *, as_of_date=None):
        self.calls.append((str(code), as_of_date))
        payload = dict(_PAYLOAD)
        payload["score"] = self.score
        return payload

    def pairs(self) -> Counter:
        return Counter(self.calls)


class BacktestEvalOncePerCodeDateTest(unittest.TestCase):
    """一次回测里，evaluate_symbol 对每个 (标的, 交易日) 恰好调用 1 次。"""

    def setUp(self):
        self._cache_backup = dict(qs._bars_cache)
        self.addCleanup(self._restore_bars_cache)
        qs._bars_cache.clear()

        self.days = _business_days(_END, _BARS)
        self.window = self.days[-_WINDOW:]
        for code in _CODES:
            qs._bars_cache[code] = (_bars(self.days), time.time())

    def _restore_bars_cache(self):
        qs._bars_cache.clear()
        qs._bars_cache.update(self._cache_backup)

    def _run(self, *, score: float, max_stocks: int = 2, top_n: int = 1,
             universe=_CODES):
        """跑一次最小回测；返回 (engine, result, counter, extract_calls)。"""
        from backend.engine.backtest import BacktestEngine

        counter = _EvaluateCounter(score)
        extract_calls: list[dict] = []
        real_extract = qs.extract_features

        def _extract(code, instrument_type=None, *, as_of_date=None,
                     eval_result=None):
            extract_calls.append({
                "code": str(code),
                "as_of_date": as_of_date,
                "reused": eval_result is not None,
            })
            return real_extract(code, instrument_type, as_of_date=as_of_date,
                                eval_result=eval_result)

        config = {
            "start_date": self.window[0],
            "end_date": self.window[-1],
            "initial_cash": 10_000,
            "universe": list(universe),
            "top_n": top_n,
            "risk_overrides": {"max_stocks": max_stocks},
        }
        with mock.patch.object(qs, "evaluate_symbol", counter), \
                mock.patch.object(qs, "prefetch_bars", lambda *a, **k: None), \
                mock.patch.object(qs, "extract_features", _extract), \
                mock.patch.object(qs.bar_store, "load_bars",
                                  side_effect=AssertionError(
                                      "回测测试不该读 K 线库：缓存没铺好会去联网/连库")), \
                mock.patch("backend.engine.backtest.get_config", lambda: _CFG_STUB), \
                mock.patch("backend.config.get_config", lambda: _CFG_STUB):
            engine = BacktestEngine(config)
            result = engine.run("eval-once")
        return engine, result, counter, extract_calls

    def _assert_each_pair_once(self, counter: _EvaluateCounter):
        duplicated = {pair: n for pair, n in counter.pairs().items() if n != 1}
        self.assertEqual(
            duplicated, {},
            f"同一 (标的, 日期) 被评估了多次：{duplicated}")

    def test_selection_only_path_evaluates_each_code_date_once(self):
        """score=0.5 低于 0.6 买入线 → 5 个交易日每天都要选股。

        期望的调用集合是 2 只标的 × 5 天 = 10 个 (code, date)，每个恰好 1 次。
        任何「同一天把同一只标的又算了一遍」都会让总数超过 10。
        """
        engine, result, counter, extract_calls = self._run(score=0.5)

        self.assertEqual(result["status"], "done")
        self.assertEqual(engine.orders, [], "0.5 分不该触发买入")
        self.assertEqual(extract_calls, [], "没有买入就不该提取特征")

        expected = {(code, day) for code in _CODES for day in self.window}
        self.assertEqual(
            set(counter.calls), expected,
            f"评估的 (标的, 日期) 与预期不符：{counter.pairs()}")
        self.assertEqual(
            len(counter.calls), len(expected),
            f"同一 (标的, 日期) 被重复评估：{counter.pairs()}")
        self._assert_each_pair_once(counter)

    def test_buy_path_reuses_eval_result_and_does_not_evaluate_again(self):
        """买入日走 eval_result 复用：T 日算过的分，T+1 开盘不能重算一次。"""
        engine, result, counter, extract_calls = self._run(
            score=0.75, max_stocks=1)

        self.assertEqual(result["status"], "done")
        buys = [o for o in engine.orders if o["action"] == "买入"]
        self.assertEqual(len(buys), 1, f"应当恰好买入 1 只：{engine.orders}")
        buy = buys[0]
        self.assertEqual(buy["date"], self.window[1], "T 日收盘决策，T+1 开盘成交")
        self.assertTrue(buy.get("features"), "买入单必须带 features（Umpire 训练用）")

        self.assertEqual(len(extract_calls), 1, extract_calls)
        self.assertEqual(extract_calls[0]["code"], buy["code"])
        self.assertTrue(
            extract_calls[0]["reused"],
            "extract_features 必须收到 eval_result，否则买入日会重算一次评估")

        self._assert_each_pair_once(counter)
        # 决策日（T）确实评估过这只标的……
        self.assertIn((buy["code"], self.window[0]), set(counter.calls))
        # ……而成交日（T+1）一次都没有再评估 —— 那就是「2 次」的来源。
        self.assertNotIn(
            (buy["code"], buy["date"]), counter.pairs(),
            "买入日又评估了一次：同一标的同一交易日被算了 2 次")

    def test_universe_aliases_do_not_evaluate_the_same_code_twice(self):
        """universe 里把同一标的写两遍（600000 / 600000.SH）也只能算一次。"""
        engine, result, counter, _ = self._run(
            score=0.5, universe=("600000", "600000.SH"))

        self.assertEqual(engine.universe, ["600000"], "同一标的必须只保留一次")
        self.assertEqual(result["status"], "done")
        expected = {("600000", day) for day in self.window}
        self.assertEqual(
            set(counter.calls), expected,
            f"别名重复导致同一 (标的, 日期) 被评估多次：{counter.pairs()}")
        self.assertEqual(
            len(counter.calls), len(expected),
            f"别名重复导致同一 (标的, 日期) 被评估多次：{counter.pairs()}")
        self._assert_each_pair_once(counter)


if __name__ == "__main__":
    unittest.main(verbosity=2)
