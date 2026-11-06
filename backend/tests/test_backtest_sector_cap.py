"""行业 ETF 集中度上限（`risk_overrides.max_sector_etf`，默认 None = 不限）。

背景（第 26 轮）：四窗口里「同时持有 ≥2 只行业 ETF」的天数占比 y1a 86.7% /
y2 28.6% / y3 94.7% / ytd 93.3%，而行业 ETF 的实现盈亏 y3 −4249.9（12 笔、
中位 −8.35%）、ytd −21409.8（14 笔、中位 −9.35%、1 胜）—— 组合名义上分散在
3 只票，实际是 2~3 个相关性极高的行业押注。这个上限用来单独验证「降集中度」
这个假设，不碰评分/买入线/止损止盈。

被这些测试钉住的口径：
- 默认 None 时走与改动前完全相同的切片路径：`_is_sector_etf` 一次都不调用，
  orders / nav_curve / metrics 键表逐字节不变。
- 超限的候选被**跳过并继续看下一名**（名额落给排名更低的非行业 ETF 或个股），
  不是「截断前 N 名」；已持有的行业 ETF 先占配额。
- 0 是合法值 = 一只行业 ETF 都不许；负数/bool/非数字/NaN/inf 一律按「不限」
  处理，不抛错，原始请求由 `max_sector_etf_requested` 回显。
- metrics 三键只在设了上限时出现（done 与 error 两条路径都有）。

全部打桩：价格、评分、extract_features、bar_store 全 mock，不联网、不连库。
"""
from __future__ import annotations

import unittest
from contextlib import ExitStack
from unittest import mock

from backend.engine import backtest as bt
from backend.engine import qbot_strategies as qs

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

# 行业 ETF：159742（港股通创新药）、512880（证券）—— 都不在 _BROAD_ETF/
# _STRATEGY_ETF 里，`_classify_etf` 的兜底分支判为 etf_sector。
# 510300（沪深300ETF）在 _BROAD_ETF 里，是宽基；600519 是个股。
BASE_CFG = {
    "start_date": "2026-01-05", "end_date": "2026-01-07",
    "initial_cash": 100_000, "top_n": 2,
    "universe": ["159742", "512880", "510300", "600519"],
    "risk_overrides": {
        "max_stocks": 2, "max_position_pct": 0.2,
        "stop_loss_pct": 0.08, "take_profit_pct": 0.2,
    },
}

# 评分：两只行业 ETF 排在最前，宽基第三，个股第四。
SCORES = {"159742": 0.90, "512880": 0.88, "510300": 0.86, "600519": 0.80}


def _cfg(**overrides) -> dict:
    cfg = dict(BASE_CFG)
    cfg["risk_overrides"] = dict(BASE_CFG["risk_overrides"])
    cfg["universe"] = list(BASE_CFG["universe"])
    risk = overrides.pop("risk_overrides", None)
    if risk:
        cfg["risk_overrides"].update(risk)
    cfg.update(overrides)
    return cfg


class _SectorCapCase(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch.object(bt, "get_config", return_value=APP_CONFIG),
            mock.patch("backend.config.get_config", return_value=APP_CONFIG),
            mock.patch.object(qs, "extract_features", return_value=None),
            mock.patch("backend.engine.bar_store.load_bars", return_value=None),
            mock.patch("backend.engine.bar_store._coll", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _engine(self, **overrides):
        return bt.BacktestEngine(_cfg(**overrides))

    def _patches(self):
        stack = ExitStack()

        def fake_eval(code, instrument_type=None, *, as_of_date=None):
            return {"score": SCORES.get(code, 0.4), "signals": [],
                    "evaluable": True}

        stack.enter_context(mock.patch(
            "backend.engine.backtest.evaluate_symbol", side_effect=fake_eval))
        for name in ("get_open_price", "get_close_price"):
            stack.enter_context(mock.patch.object(
                qs, name, side_effect=lambda code, date_str: 10.0))
        return stack

    def _drive(self, eng, *days):
        for day in days:
            eng._simulate_day(day)

    def _buys(self, eng):
        return [o["code"] for o in eng.orders if o["action"] == "买入"]


class DefaultUnlimitedTest(_SectorCapCase):
    """默认不限：一次 `_is_sector_etf` 都不问，键表与旧路径一致。"""

    def test_default_none_keeps_slice_path(self):
        eng = self._engine()
        self.assertIsNone(eng.max_sector_etf)
        spy = mock.Mock(side_effect=AssertionError(
            "max_sector_etf 为 None 时不允许调用 _is_sector_etf"))
        with self._patches(), mock.patch.object(eng, "_is_sector_etf", spy):
            self._drive(eng, "2026-01-05", "2026-01-06")

        self.assertEqual(self._buys(eng), ["159742", "512880"],
                         "不限配额时前两名照买（两只行业 ETF）")
        spy.assert_not_called()
        metrics = eng._build_result("done")["metrics"]
        for key in ("max_sector_etf", "max_sector_etf_requested",
                    "sector_etf_skips"):
            self.assertNotIn(key, metrics)


class SectorCapTest(_SectorCapCase):
    """上限 = 1：第二个行业 ETF 被跳过，名额落给宽基。"""

    def test_cap_one_skips_second_sector_etf(self):
        eng = self._engine(risk_overrides={"max_sector_etf": 1})
        with self._patches():
            self._drive(eng, "2026-01-05", "2026-01-06")

        self.assertEqual(self._buys(eng), ["159742", "510300"],
                         "512880（行业）该被跳，510300（宽基）补位")
        self.assertEqual(eng.sector_etf_skips, 1)

        snap = eng._build_result("done")["metrics"]
        self.assertEqual(
            (snap["max_sector_etf"], snap["sector_etf_skips"]), (1, 1))
        self.assertEqual(snap["max_sector_etf_requested"], "1")

    def test_cap_zero_excludes_all_sector_etfs(self):
        eng = self._engine(risk_overrides={"max_sector_etf": 0})
        with self._patches():
            self._drive(eng, "2026-01-05", "2026-01-06")

        self.assertEqual(self._buys(eng), ["510300", "600519"],
                         "0 = 行业 ETF 一只都不许，宽基与个股照买")
        self.assertEqual(eng.sector_etf_skips, 2)

    def test_held_sector_etf_occupies_quota(self):
        # 第一天只让 159742 过线（其他标的当天的评分低于 0.6），第二天再把
        # 512880 抬到最高：配额已被持仓占住，它必须被跳过。
        eng = self._engine(risk_overrides={"max_sector_etf": 1}, top_n=1)
        day1 = {"159742": 0.90}

        with self._patches() as stack:
            stack.enter_context(mock.patch(
                "backend.engine.backtest.evaluate_symbol",
                side_effect=lambda code, instrument_type=None, *, as_of_date=None: {
                    "score": day1.get(code, 0.4), "signals": [],
                    "evaluable": True}))
            self._drive(eng, "2026-01-05", "2026-01-06")
            self.assertEqual(self._buys(eng), ["159742"])
            self.assertIn("159742", eng.positions)

            stack.enter_context(mock.patch(
                "backend.engine.backtest.evaluate_symbol",
                side_effect=lambda code, instrument_type=None, *, as_of_date=None: {
                    "score": 0.95 if code == "512880" else 0.4,
                    "signals": [], "evaluable": True}))
            eng._simulate_day("2026-01-07")

        self.assertEqual(self._buys(eng), ["159742"],
                         "已持有的行业 ETF 先占配额，512880 不能再买")
        self.assertEqual(eng.sector_etf_skips, 1)


class ParseTest(_SectorCapCase):
    """解析口径：0 合法、负数/bool/非数字/NaN/inf 一律按不限。"""

    def test_valid_values(self):
        cases = {0: 0, 2: 2, 2.0: 2, "3": 3, " 1 ": 1}
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                eng = self._engine(risk_overrides={"max_sector_etf": raw})
                self.assertEqual(eng.max_sector_etf, expected)

    def test_invalid_values_mean_unlimited(self):
        for raw in (-1, True, "abc", "2.5", float("nan"), float("inf"), 1.5):
            with self.subTest(raw=raw):
                eng = self._engine(risk_overrides={"max_sector_etf": raw})
                self.assertIsNone(eng.max_sector_etf)
                self.assertIsNotNone(eng.max_sector_etf_requested,
                                     "配错时原始请求要能被看见")

    def test_metrics_present_on_error_path(self):
        eng = self._engine(risk_overrides={"max_sector_etf": 1})
        metrics = eng._build_result("error", "boom")["metrics"]
        self.assertEqual(metrics["max_sector_etf"], 1)
        self.assertEqual(metrics["sector_etf_skips"], 0)


if __name__ == "__main__":   # pragma: no cover
    unittest.main()
