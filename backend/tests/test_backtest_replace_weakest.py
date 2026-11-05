# -*- coding: utf-8 -*-
"""回测「替换最弱持仓」：满仓时用更强的候选换掉最弱的持仓（默认关闭）。

背景：2024-11→2025-10 这一年的 243 个交易日里 237 天满仓、只有 9 笔成交 ——
`candidate_days` 的归因显示瓶颈是「没有空槽」（no_slot 237 天），不是没有信号。
`rotation.replace_weakest_gap > 0` 时，`_simulate_day` 在止损/止盈/到期之外
多一条检查：每 `replace_check_days` 个交易日（默认 5）评一次全池，若最高分
候选（且过买入线）比最弱持仓的**当日重评分**高出至少 gap，就收盘排队、次日
开盘卖出最弱的那只。只卖不买：空出的名额由当晚正常选股补（卖出资金 T+1 可用，
不能在同一开盘价上先卖后买）。

本文件钉住的口径：
- 未满仓、已有待卖单、差值不够、没有过线候选 → 一律不动作；
- 只卖「当日重评分最低」的那只，平票按代码升序（与选股同一全序）；
- 检查按**交易日**计数，不是自然日；
- 关闭（0/负数/NaN/inf/True/"abc"/None）时不产出
  `metrics["replace_weakest"]`，orders/nav_curve/metrics 与改动前逐字节一致；
- 卖出单 reason 以「替换最弱」开头，`exit_reasons` 单独成桶。

评分用两套打桩：`SCORES_ENTRY`（建仓日：只让 600519/000858 过线）与
`SCORES_LATER`（检查日：601318 突然更强、持仓当天重评分变低）。真实场景里
「候选变强 / 持仓变弱」都是随时间发生的，只固定一套分数构造不出换仓窗口。

全部打桩，不联网、不连库。写法与 `test_backtest_rotation.py` 保持一致。
"""
from __future__ import annotations

import json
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

# 建仓日：只有 600519(0.90)/000858(0.80) 过 0.6 线 → 两天后这两只是持仓。
SCORES_ENTRY = {"600519": 0.90, "000858": 0.80, "601318": 0.55, "000001": 0.50}
# 检查日：601318 涨到 0.95（过线），两只持仓当天重评分跌到 0.70/0.60。
SCORES_LATER = {"600519": 0.70, "000858": 0.60, "601318": 0.95, "000001": 0.50}

BASE_CFG = {
    "start_date": "2026-01-05", "end_date": "2026-12-31",
    "initial_cash": 100_000, "top_n": 3,
    "universe": ["600519", "000858", "601318", "000001"],
    "risk_overrides": {
        "max_stocks": 2, "max_position_pct": 0.5,
        "stop_loss_pct": 0.5, "take_profit_pct": 0.5,
    },
}


def _cfg(**overrides) -> dict:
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
    def fake_price(code, date_str=None, *args, **kwargs):
        return mapping.get(date_str, default)

    return fake_price


class _ReplaceEngineCase(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch.object(bt, "get_config", return_value=APP_CONFIG),
            mock.patch("backend.config.get_config", return_value=APP_CONFIG),
            mock.patch.object(qs, "extract_features", return_value=None),
            mock.patch("backend.engine.bar_store.load_bars", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _engine(self, **overrides):
        return bt.BacktestEngine(_cfg(**overrides))

    def _patches(self, scores=None, *, open_prices=None, close_prices=None,
                 open_price=10.0, close_price=10.0):
        stack = ExitStack()
        stack.enter_context(mock.patch(
            "backend.engine.backtest.evaluate_symbol",
            side_effect=_score_map(scores or SCORES_ENTRY)))
        stack.enter_context(mock.patch.object(
            qs, "get_open_price",
            side_effect=_price_map(open_prices or {}, open_price)))
        stack.enter_context(mock.patch.object(
            qs, "get_close_price",
            side_effect=_price_map(close_prices or {}, close_price)))
        return stack

    def _day(self, eng, date_str, scores=None, **prices):
        with self._patches(scores, **prices):
            eng._simulate_day(date_str)

    def _fill(self, eng):
        """跑两天把仓位建满：第一天收盘选股、第二天开盘成交。"""
        self._day(eng, "2026-01-05", SCORES_ENTRY)
        self._day(eng, "2026-01-06", SCORES_ENTRY)
        self.assertEqual(sorted(eng.positions), ["000858", "600519"],
                         "前置条件：建仓日是两只过线标的")


class DefaultOffTest(_ReplaceEngineCase):
    def test_dirty_values_are_off(self):
        for raw in (0, 0.0, -1, float("nan"), float("inf"), True, "abc", None, ""):
            eng = self._engine(rotation={"replace_weakest_gap": raw})
            self.assertEqual(eng.replace_weakest_gap, 0.0, raw)

    def test_check_days_defaults_and_dirty_values(self):
        eng = self._engine(rotation={"replace_weakest_gap": 0.1})
        self.assertEqual(eng.replace_check_days, 5)
        for raw in (0, -3, "abc", None):
            eng = self._engine(
                rotation={"replace_weakest_gap": 0.1, "replace_check_days": raw})
            self.assertEqual(eng.replace_check_days, 5, raw)

    def test_off_metrics_identical_to_explicit_zero(self):
        def _run(extra):
            eng = self._engine(**extra)
            for day in ("2026-01-05", "2026-01-06"):
                self._day(eng, day, SCORES_ENTRY)
            self._day(eng, "2026-01-07", SCORES_LATER)
            with self._patches(SCORES_LATER):
                eng._close_all_positions("2026-01-07")
            return eng, eng._build_result("done")

        eng_off, off = _run({})
        eng_zero, zero = _run({"rotation": {"replace_weakest_gap": 0}})
        self.assertNotIn("replace_weakest", off["metrics"])
        self.assertEqual(
            json.dumps(off["orders"], ensure_ascii=False),
            json.dumps(zero["orders"], ensure_ascii=False))
        self.assertEqual(
            json.dumps(off["metrics"], ensure_ascii=False),
            json.dumps(zero["metrics"], ensure_ascii=False))

        # 场景对规则敏感：打开 gap=0.1 后同一窗口一定会排一笔替换卖出
        # （601318 0.95 vs 000858 0.60，差 0.35）。卖出在次日开盘才执行，
        # 这里只排到队列里 —— 所以看 pending_sells，不看 orders。
        eng_on, _ = _run({"rotation": {"replace_weakest_gap": 0.1,
                                       "replace_check_days": 1}})
        self.assertTrue(
            any(str(o.get("reason", "")).startswith("替换最弱")
                for o in eng_on.pending_sells), eng_on.pending_sells)


class TriggerTest(_ReplaceEngineCase):
    def test_sells_weakest_and_reports_metrics(self):
        eng = self._engine(rotation={"replace_weakest_gap": 0.1,
                                     "replace_check_days": 1})
        self._fill(eng)
        # 第三天收盘（满仓、无待卖、tick 命中）→ 排队卖出最弱的 000858(0.60)。
        self._day(eng, "2026-01-07", SCORES_LATER)
        self.assertEqual(eng.replace_weakest_sells, 1)
        self.assertEqual([o["code"] for o in eng.pending_sells], ["000858"])
        self.assertTrue(eng.pending_sells[0]["reason"].startswith("替换最弱"))
        # 第四天开盘成交 → 现金回笼。
        self._day(eng, "2026-01-08", SCORES_LATER)
        sells = [o for o in eng.orders
                 if o["action"] == "卖出"
                 and str(o.get("reason", "")).startswith("替换最弱")]
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["code"], "000858")
        result = eng._build_result("done")
        self.assertEqual(result["metrics"]["exit_reasons"].get("替换最弱"), 1)
        self.assertEqual(result["metrics"]["replace_weakest"],
                         {"gap": 0.1, "check_days": 1, "sells": 1})

    def test_gap_too_large_does_nothing(self):
        eng = self._engine(rotation={"replace_weakest_gap": 0.5,
                                     "replace_check_days": 1})
        self._fill(eng)
        self._day(eng, "2026-01-07", SCORES_LATER)  # 差 0.35 < 0.5
        self.assertEqual(eng.replace_weakest_sells, 0)
        self.assertEqual(eng.pending_sells, [])

    def test_no_candidate_above_buy_line_does_nothing(self):
        eng = self._engine(rotation={"replace_weakest_gap": 0.1,
                                     "replace_check_days": 1})
        self._fill(eng)
        low = dict(SCORES_LATER, **{"601318": 0.55})  # 不过买入线
        self._day(eng, "2026-01-07", low)
        self.assertEqual(eng.replace_weakest_sells, 0)

    def test_not_full_does_nothing(self):
        eng = self._engine(rotation={"replace_weakest_gap": 0.1,
                                     "replace_check_days": 1},
                           risk_overrides={"max_stocks": 5})
        self._fill(eng)
        self.assertEqual(len(eng.positions), 2, "只有 2 只仓，没满")
        self._day(eng, "2026-01-07", SCORES_LATER)
        self.assertEqual(eng.replace_weakest_sells, 0)

    def test_pending_sell_blocks_replacement(self):
        # 第三天收盘价格跌 30% 触发止损：已有待卖单 → 当天不评替换。
        eng = self._engine(rotation={"replace_weakest_gap": 0.1,
                                     "replace_check_days": 1},
                           risk_overrides={"stop_loss_pct": 0.1,
                                           "take_profit_pct": 0.5})
        self._fill(eng)
        self._day(eng, "2026-01-07", SCORES_LATER, close_price=7.0)
        self.assertTrue(any(str(o.get("reason", "")).startswith("止损")
                            for o in eng.pending_sells), eng.pending_sells)
        self.assertEqual(eng.replace_weakest_sells, 0)

    def test_check_days_counts_trading_days(self):
        eng = self._engine(rotation={"replace_weakest_gap": 0.1,
                                     "replace_check_days": 3})
        self._fill(eng)  # tick=2
        self._day(eng, "2026-01-07", SCORES_LATER)  # tick=3 → 触发
        self.assertEqual(eng.replace_weakest_sells, 1)


if __name__ == "__main__":
    unittest.main()
