"""闸门里的「仓位打折」开关（`config["regime_position_scale"]`）。

生产有两条风控通道：防御档 `allow_buy=False`（拦截）与 `market_position_scale`
（中性/防御/未知 0.5 打折）。回测的 `--modes on` 把两条捆在一个开关里，于是
「闸门到底亏在拦人还是亏在减半」分不开 —— 5,600 元本金下减半会把单标预算压到
558 元，股价 >5.58 元一手都买不起（引擎静默跳过）。

`regime_position_scale=false` 只关第二条：照旧按 `allow_buy` 拦候选，但系数恒
1.0，对应生产 `config.yaml` 的同名键（关掉后 `market_position_scale()` 恒 1.0）。
默认 True，开箱行为与改动前逐字节一致。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import ExitStack
from unittest import mock

from backend.engine import backtest as bt
from backend.engine import qbot_strategies as qs
from backend.scripts import backtest_regime_ab as rab
from backend.scripts import backtest_walk_forward as wf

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

BASE_CFG = {
    "start_date": "2026-01-05", "end_date": "2026-01-09",
    "initial_cash": 100_000, "top_n": 3,
    "universe": ["600519", "000858", "601318"],
    "risk_overrides": {
        "max_stocks": 5, "max_position_pct": 0.2,
        "stop_loss_pct": 0.5, "take_profit_pct": 0.5,
    },
    "market_regime": True,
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
    def fake_eval(code, instrument_type=None, *, as_of_date=None):
        return {"score": mapping.get(str(code), 0.4), "signals": [],
                "evaluable": True}

    return fake_eval


def _regime(name: str, **overrides) -> dict:
    data = {
        "regime": name,
        "allow_buy": name != "防御",
        "position_scale": {"进攻": 1.0, "中性": 0.5, "防御": 0.5, "未知": 0.5}[name],
        "allow_buy_broad": True,
        "reason": f"test-{name}",
        "source": "test",
        "date": "2026-01-05",
        "close": 4000.0,
        "ma20": 4050.0,
        "ma60": 4100.0,
        "drawdown_pct": -3.0,
        "degraded": name == "未知",
        "breadth": None,
    }
    data.update(overrides)
    return data


class _RegimeScaleCase(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch.object(bt, "get_config", return_value=APP_CONFIG),
            mock.patch("backend.config.get_config", return_value=APP_CONFIG),
            mock.patch.object(qs, "extract_features", return_value=None),
            mock.patch("backend.engine.bar_store.load_bars", return_value=None),
            mock.patch("backend.engine.bar_store._coll", return_value=None),
            mock.patch.object(bt.BacktestEngine, "_data_snapshot",
                              return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _engine(self, **overrides):
        return bt.BacktestEngine(_cfg(**overrides))

    def _patches(self, eval_fn, *, open_price=10.0, close_price=10.0):
        stack = ExitStack()
        stack.enter_context(mock.patch(
            "backend.engine.backtest.evaluate_symbol", side_effect=eval_fn))
        stack.enter_context(mock.patch.object(
            qs, "get_open_price", return_value=open_price))
        stack.enter_context(mock.patch.object(
            qs, "get_close_price", return_value=close_price))
        return stack

    def _patch_regime(self, target):
        return mock.patch("backend.engine.market_regime.regime_as_of",
                          target, create=True)

    def _buys(self, eng):
        return [o for o in eng.orders if o["action"] == "买入"]

    def _run_days(self, eng, days=("2026-01-05", "2026-01-06")):
        for day in days:
            eng._simulate_day(day)


class DefaultScaleTest(_RegimeScaleCase):
    def test_default_is_true_and_scales_quantity(self):
        eng = self._engine()
        self.assertTrue(eng.regime_position_scale, "缺省应跟随档位打折")
        with self._patches(_score_map({"600519": 0.9})), \
                self._patch_regime(mock.Mock(return_value=_regime("中性"))):
            self._run_days(eng)
        buys = self._buys(eng)
        self.assertEqual(len(buys), 1)
        # 100_000 × 0.2 × 0.5 / 10 / 100 × 100 = 1000 股（打折后）
        self.assertEqual(buys[0]["quantity"], 1000)
        self.assertEqual(eng.scaled_buys, 1)
        metrics = eng._market_regime_metrics()
        self.assertNotIn("position_scale_disabled", metrics)

    def test_neutral_without_scale_override_keeps_old_keys(self):
        eng = self._engine()
        keys = list(eng._market_regime_metrics())
        self.assertEqual(keys, ["enabled", "regime_days", "blocked_buys",
                                "scaled_buys", "regime_errors"])


class ScaleDisabledTest(_RegimeScaleCase):
    def test_defense_still_blocks_but_no_scaling(self):
        eng = self._engine(regime_position_scale=False)
        self.assertFalse(eng.regime_position_scale)
        with self._patches(_score_map({"600519": 0.9})), \
                self._patch_regime(mock.Mock(return_value=_regime("防御"))), \
                mock.patch("backend.engine.screener._classify_etf",
                           return_value="stock", create=True):
            self._run_days(eng)
        # 拦截照旧：个股在防御档不放行
        self.assertEqual(self._buys(eng), [])
        self.assertGreaterEqual(eng.blocked_buys, 1)
        self.assertEqual(eng.scaled_buys, 0)
        self.assertTrue(eng._market_regime_metrics()["position_scale_disabled"])

    def test_neutral_buys_full_size(self):
        eng = self._engine(regime_position_scale=False)
        with self._patches(_score_map({"600519": 0.9})), \
                self._patch_regime(mock.Mock(return_value=_regime("中性"))):
            self._run_days(eng)
        buys = self._buys(eng)
        self.assertEqual(len(buys), 1)
        # 不打折：100_000 × 0.2 / 10 / 100 × 100 = 2000 股
        self.assertEqual(buys[0]["quantity"], 2000)
        self.assertEqual(eng.scaled_buys, 0)

    def test_zero_scale_does_not_block_when_disabled(self):
        """生产关掉打折后就不再有 `scale=0` 这条禁买通道，回测同构。"""
        eng = self._engine(regime_position_scale=False)
        regime = _regime("中性", position_scale=0.0)
        with self._patches(_score_map({"600519": 0.9})), \
                self._patch_regime(mock.Mock(return_value=regime)):
            self._run_days(eng)
        self.assertEqual(len(self._buys(eng)), 1, "scale=0 不应再拦候选")
        self.assertEqual(eng.blocked_buys, 0)

    def test_enabled_scale_still_zero_blocks(self):
        """对照组：默认开启时 scale=0 仍然等于不许开仓。"""
        eng = self._engine()
        regime = _regime("中性", position_scale=0.0)
        with self._patches(_score_map({"600519": 0.9})), \
                self._patch_regime(mock.Mock(return_value=regime)):
            self._run_days(eng)
        self.assertEqual(self._buys(eng), [])
        self.assertGreaterEqual(eng.blocked_buys, 1)


class RegimeScaleSegmentConfigTest(unittest.TestCase):
    def test_key_absent_by_default(self):
        cfg = wf.segment_config(["600519"], "2024-01-01", "2024-07-01")
        self.assertNotIn("regime_position_scale", cfg)

    def test_key_written_when_disabled(self):
        cfg = wf.segment_config(["600519"], "2024-01-01", "2024-07-01",
                                regime_position_scale=False)
        self.assertFalse(cfg["regime_position_scale"])

    def test_key_written_when_explicitly_enabled(self):
        cfg = wf.segment_config(["600519"], "2024-01-01", "2024-07-01",
                                mode="on", regime_position_scale=True)
        self.assertTrue(cfg["regime_position_scale"])
        self.assertTrue(cfg["market_regime"])

    def test_ab_build_config_accepts_it(self):
        cfg = rab.build_config(["600519"], "y2", "on",
                               regime_position_scale=False)
        self.assertFalse(cfg["regime_position_scale"])
        cfg = rab.build_config(["600519"], "y2", "on")
        self.assertNotIn("regime_position_scale", cfg)

    def test_risk_override_is_rejected_with_hint(self):
        with self.assertRaises(rab.RegimeAbError) as ctx:
            rab.build_config(["600519"], "y2", "on",
                             extra_risk={"regime_position_scale": False})
        self.assertIn("--regime-position-scale", str(ctx.exception))


class RegimeScaleCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wf_scale_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.codes = os.path.join(self.tmp, "codes.txt")
        with open(self.codes, "w", encoding="utf-8") as handle:
            handle.write("600519\n")
        self.out = os.path.join(self.tmp, "wf.jsonl")

    def _run(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = wf.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_off_is_passed_to_run_segments(self):
        seen = {}

        def fake_run(codes, segments, **kwargs):
            seen.update(kwargs)
            return [{"label": "x", "ret": 1.0, "dd": 1.0, "trades": 1,
                     "sharpe": 0.0, "sec": 0.0, "bars_missing": 0,
                     "lot_skips": 0}]

        with mock.patch.object(wf, "run_segments", side_effect=fake_run), \
                mock.patch.object(wf, "summarize",
                                  return_value={"n": 1, "returned": 1}):
            code, _, _ = self._run(["--codes-file", self.codes, "--out", self.out,
                                    "--modes", "on",
                                    "--regime-position-scale", "off"])
        self.assertEqual(code, 0)
        self.assertIs(seen.get("regime_position_scale"), False)

    def test_on_is_passed_as_true(self):
        seen = {}

        def fake_run(codes, segments, **kwargs):
            seen.update(kwargs)
            return []

        with mock.patch.object(wf, "run_segments", side_effect=fake_run), \
                mock.patch.object(wf, "summarize",
                                  return_value={"n": 0}):
            code, _, _ = self._run(["--codes-file", self.codes, "--out", self.out,
                                    "--regime-position-scale", "on"])
        self.assertEqual(code, 0)
        self.assertIs(seen.get("regime_position_scale"), True)

    def test_default_is_none(self):
        seen = {}

        def fake_run(codes, segments, **kwargs):
            seen.update(kwargs)
            return []

        with mock.patch.object(wf, "run_segments", side_effect=fake_run), \
                mock.patch.object(wf, "summarize", return_value={"n": 0}):
            code, _, _ = self._run(["--codes-file", self.codes, "--out", self.out])
        self.assertEqual(code, 0)
        self.assertIsNone(seen.get("regime_position_scale"))

    def test_invalid_choice_is_rc2(self):
        code, _, err = self._run(["--codes-file", self.codes, "--out", self.out,
                                  "--regime-position-scale", "maybe"])
        self.assertEqual(code, 2)
        self.assertIn("regime-position-scale", err)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
