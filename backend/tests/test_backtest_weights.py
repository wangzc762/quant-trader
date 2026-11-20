"""单次因子权重覆盖（score_weights）的接线与语义测试。

回测消融需要「这一次运行用这份权重」，而全局配置 `screening.factor_weights`
一次只能存一份。本模块覆盖四层：

1. `qbot_strategies._resolve_weights()`：缺项补内置、显式 0 关闭、负权重反转、
   未知识因子/非数字值告警后忽略；
2. `evaluate_symbol()` 的进程内缓存键：不同权重不得命中同一条，且无覆盖时
   仍是历史的三元组键；
3. `BacktestEngine`：`score_weights` 到达评估调用、进评分缓存命名空间、与
   `factor_weights` 的优先级；
4. walk-forward CLI：`--weight NAME=VALUE` 的解析（重复键后者胜）、rc 2 错误、
   启动日志行。

行情、Mongo 全部 mock：这些用例不访问网络或数据库。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from backend.engine import backtest as bt
from backend.engine import factor_composer
from backend.engine import qbot_strategies as qs
from backend.engine import score_cache as sc
from backend.scripts import backtest_walk_forward as wf

_AS_OF = "2025-06-18"

#: 七个技术因子：名字 → qbot_strategies 里的信号函数名。测试把函数全部换掉，
#: 只留「名字 + 固定票」这一层，评分就完全可手算。
_FACTOR_FUNCS = {
    "布林线均值回归": "_bollinger_signal",
    "均线/EMA": "_ma_ema_signal",
    "KDJ+MACD": "_kdj_macd_signal",
    "RSI/StochRSI": "_rsi_stochrsi_signal",
    "ARBR情绪": "_arbr_signal",
    "Aroon趋势": "_aroon_signal",
    "RSRS择时": "_rsrs_signal",
}

#: 固定的因子票：有正有负，任何权重改动都会改变加权平均。
_VOTES = {
    "布林线均值回归": 1.0,
    "均线/EMA": -1.0,
    "KDJ+MACD": 1.0,
    "RSI/StochRSI": 0.6,
    "ARBR情绪": -0.4,
    "Aroon趋势": 0.8,
    "RSRS择时": 0.2,
}


class _Bars:
    """`_fetch_daily_bars` 的最小替身：只需要 len() 过 35 根守卫。"""

    def __len__(self) -> int:
        return 180


@contextlib.contextmanager
def _pinned_signals(votes=None):
    """把七因子换成固定票，资金流因子关掉（不碰真实数据源）。"""
    votes = dict(votes or _VOTES)
    patches = [
        mock.patch.object(qs, "_fetch_daily_bars", return_value=_Bars()),
        mock.patch("backend.engine.fund_flow.fund_flow_signal", None),
    ]
    for name, func_name in _FACTOR_FUNCS.items():
        patches.append(mock.patch.object(
            qs, func_name, lambda _df, _name=name: qs._sig(_name, votes[_name], "测试信号")))
    for patcher in patches:
        patcher.start()
    try:
        yield
    finally:
        for patcher in reversed(patches):
            patcher.stop()


def _payload(score: float = 0.5) -> dict:
    return {
        "score": score,
        "evaluable": True,
        "data_gap": None,
        "summary": "",
        "signals": [],
        "coverage": 1.0,
        "missing_factors": [],
        "optional_missing": [],
        "model_extensions": [],
    }


class ScoreWeightsResolveTest(unittest.TestCase):
    """`_resolve_weights`：单次覆盖合并到内置权重上的纯函数语义。"""

    def test_missing_factor_keeps_builtin_weight(self) -> None:
        builtin = factor_composer.builtin_weights()
        merged = qs._resolve_weights({"布林线均值回归": 2.0})
        self.assertEqual(merged["布林线均值回归"], 2.0)
        for name, weight in builtin.items():
            if name != "布林线均值回归":
                self.assertEqual(merged[name], weight, name)
        self.assertEqual(set(merged), set(builtin))

    def test_explicit_zero_disables_factor(self) -> None:
        builtin = factor_composer.builtin_weights()
        merged = qs._resolve_weights({"RSRS择时": 0})
        self.assertEqual(merged["RSRS择时"], 0.0)
        self.assertEqual(merged["布林线均值回归"], builtin["布林线均值回归"])

    def test_negative_weight_is_kept_as_is(self) -> None:
        merged = qs._resolve_weights({"RSRS择时": -0.5})
        self.assertEqual(merged["RSRS择时"], -0.5)

    def test_unknown_factor_is_ignored_with_warning(self) -> None:
        builtin = factor_composer.builtin_weights()
        with self.assertLogs("backend.engine.qbot_strategies", level="WARNING") as logs:
            merged = qs._resolve_weights({"并不存在的因子": 9.0})
        self.assertEqual(merged, builtin)
        self.assertTrue(any("并不存在的因子" in line for line in logs.output))

    def test_non_numeric_value_falls_back_to_default_with_warning(self) -> None:
        builtin = factor_composer.builtin_weights()
        with self.assertLogs("backend.engine.qbot_strategies", level="WARNING") as logs:
            merged = qs._resolve_weights({"Aroon趋势": "abc"})
        self.assertEqual(merged["Aroon趋势"], builtin["Aroon趋势"])
        self.assertTrue(any("Aroon趋势" in line for line in logs.output))

    def test_empty_name_is_rejected_with_warning(self) -> None:
        with self.assertLogs("backend.engine.qbot_strategies", level="WARNING"):
            merged = qs._resolve_weights({"  ": 1.0})
        self.assertEqual(merged, factor_composer.builtin_weights())

    def test_empty_dict_returns_all_builtin_weights(self) -> None:
        self.assertEqual(qs._resolve_weights({}), factor_composer.builtin_weights())


class ScoreWeightsEvaluationTest(unittest.TestCase):
    """`evaluate_symbol(weights=...)` 的评分：必须等于 compose_score(合并权重)。"""

    def setUp(self) -> None:
        qs.clear_eval_cache()
        self.addCleanup(qs.clear_eval_cache)

    def _evaluate(self, weights=None) -> dict:
        with _pinned_signals():
            return qs.evaluate_symbol("600519", "stock",
                                      as_of_date=_AS_OF, weights=weights)

    def test_score_equals_compose_score_with_merged_weights(self) -> None:
        weights = {"布林线均值回归": 2.0}
        result = self._evaluate(weights)
        merged = factor_composer.builtin_weights()
        merged.update(weights)
        expected = round(factor_composer.compose_score(result["signals"], merged), 3)
        self.assertEqual(result["score"], expected)
        builtin_only = round(factor_composer.compose_score(
            result["signals"], factor_composer.builtin_weights()), 3)
        self.assertNotEqual(result["score"], builtin_only,
                            "用例必须能区分「覆盖生效」和「仍用内置权重」")

    def test_explicit_zero_removes_factor_contribution(self) -> None:
        weights = {"布林线均值回归": 0}
        result = self._evaluate(weights)
        without_boll = {
            name: weight
            for name, weight in factor_composer.builtin_weights().items()
            if name != "布林线均值回归"
        }
        expected = round(factor_composer.compose_score(result["signals"], without_boll), 3)
        self.assertEqual(result["score"], expected)
        builtin_only = round(factor_composer.compose_score(
            result["signals"], factor_composer.builtin_weights()), 3)
        self.assertNotEqual(result["score"], builtin_only)

    def test_negative_weight_inverts_contribution(self) -> None:
        zeroed = {name: 0 for name in factor_composer.builtin_weights()}
        positive = dict(zeroed, **{"布林线均值回归": 1.0})
        negative = dict(zeroed, **{"布林线均值回归": -1.0})
        up = self._evaluate(positive)
        down = self._evaluate(negative)
        # 唯一参与的因子票 = +1：正向 0.5+0.35*1 = 0.85，反向 0.5-0.35 = 0.15。
        self.assertEqual(up["score"], 0.85)
        self.assertEqual(down["score"], 0.15)

    def test_unknown_factor_is_ignored_with_warning(self) -> None:
        with self.assertLogs("backend.engine.qbot_strategies", level="WARNING") as logs:
            result = self._evaluate({"神秘因子": 9.0})
        self.assertTrue(any("神秘因子" in line for line in logs.output))
        expected = round(factor_composer.compose_score(
            result["signals"], factor_composer.builtin_weights()), 3)
        self.assertEqual(result["score"], expected)

    def test_weights_merge_onto_configured_weights(self) -> None:
        """覆盖的基准是「当前生效」的权重：线上配了自定义权重时不能偷偷换回内置。"""
        configured = factor_composer.builtin_weights()
        configured["布林线均值回归"] = -1.2
        configured["均线/EMA"] = -0.5
        with mock.patch.object(qs, "_get_custom_weights", return_value=configured):
            merged = qs._resolve_weights({"布林线均值回归": 0.0})
        self.assertEqual(merged["布林线均值回归"], 0.0)
        self.assertEqual(merged["均线/EMA"], -0.5)  # 没被覆盖的沿用自定义口径
        self.assertEqual(merged["Aroon趋势"],
                         factor_composer.builtin_weights()["Aroon趋势"])

        with mock.patch.object(qs, "_get_custom_weights", return_value=configured):
            result = self._evaluate({"布林线均值回归": 0.0})
        expected = round(factor_composer.compose_score(
            result["signals"], merged), 3)
        self.assertEqual(result["score"], expected)

    def test_weights_none_still_uses_config_weights(self) -> None:
        configured = factor_composer.builtin_weights()
        configured["布林线均值回归"] = 2.0
        with mock.patch.object(qs, "_get_custom_weights", return_value=configured):
            result = self._evaluate(None)
        expected = round(factor_composer.compose_score(result["signals"], configured), 3)
        self.assertEqual(result["score"], expected)

    def test_weights_none_without_config_falls_back_to_combine_votes(self) -> None:
        with mock.patch.object(qs, "_get_custom_weights", return_value=None):
            result = self._evaluate(None)
        self.assertEqual(result["score"], round(qs._combine_votes(result["signals"]), 3))

    def test_gap_result_with_weights_still_marks_unevaluable(self) -> None:
        with mock.patch.object(qs, "_fetch_daily_bars", return_value=None):
            result = qs.evaluate_symbol("600519", "stock",
                                        as_of_date=_AS_OF,
                                        weights={"布林线均值回归": 0})
        self.assertFalse(result["evaluable"])
        self.assertEqual(result["data_gap"], "bars")
        self.assertEqual(result["score"], 0.5)


class ScoreWeightsCacheKeyTest(unittest.TestCase):
    """`evaluate_symbol` 缓存键：无覆盖保持三元组，有覆盖追加稳定标签。"""

    def setUp(self) -> None:
        qs.clear_eval_cache()
        self.addCleanup(qs.clear_eval_cache)
        self.calls: list[dict] = []

    def _patch_uncached(self):
        def stub(code, instrument_type=None, *, as_of_date=None, weights=None):
            self.calls.append({"code": code, "type": instrument_type,
                               "as_of": as_of_date, "weights": weights})
            return _payload(0.5)

        patcher = mock.patch.object(qs, "_evaluate_symbol_uncached", side_effect=stub)
        patcher.start()
        self.addCleanup(patcher.stop)
        return self.calls

    def test_weights_none_keeps_three_tuple_key(self) -> None:
        self._patch_uncached()
        qs.evaluate_symbol("600000")
        self.assertIn(("600000", "", ""), qs._EVAL_CACHE)
        self.assertEqual(len(qs._EVAL_CACHE), 1)
        key = next(iter(qs._EVAL_CACHE))
        self.assertEqual(len(key), 3)
        self.assertIsNone(self.calls[0]["weights"])

    def test_weights_extend_key_with_short_stable_tag(self) -> None:
        self._patch_uncached()
        weights = {"布林线均值回归": 0}
        qs.evaluate_symbol("600000", as_of_date=_AS_OF, weights=weights)
        key = next(iter(qs._EVAL_CACHE))
        self.assertEqual(len(key), 5)
        self.assertEqual(key[:3], ("600000", "", _AS_OF))
        self.assertEqual(key[3], "w")
        self.assertEqual(len(key[4]), 12)
        int(key[4], 16)  # 合法十六进制
        self.assertEqual(self.calls[0]["weights"], weights)

    def test_same_weights_in_different_order_hit_the_same_entry(self) -> None:
        self._patch_uncached()
        qs.evaluate_symbol("600000", weights={"布林线均值回归": 0, "RSRS择时": -0.5})
        qs.evaluate_symbol("600000", weights={"RSRS择时": -0.5, "布林线均值回归": 0})
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(qs._EVAL_CACHE), 1)

    def test_different_weights_do_not_share_an_entry(self) -> None:
        self._patch_uncached()
        qs.evaluate_symbol("600000", weights={"布林线均值回归": 0})
        qs.evaluate_symbol("600000", weights={"RSRS择时": -0.5})
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(qs._EVAL_CACHE), 2)
        self.assertEqual(self.calls[0]["weights"], {"布林线均值回归": 0})
        self.assertEqual(self.calls[1]["weights"], {"RSRS择时": -0.5})

    def test_weighted_and_unweighted_entries_coexist(self) -> None:
        self._patch_uncached()
        qs.evaluate_symbol("600000")
        qs.evaluate_symbol("600000", weights={"布林线均值回归": 0})
        self.assertEqual(len(qs._EVAL_CACHE), 2)
        self.assertIn(("600000", "", ""), qs._EVAL_CACHE)
        self.assertEqual(len(self.calls), 2)

    def test_tag_ignores_int_float_spelling(self) -> None:
        # 1 与 1.0 在 Python 里是同一个权重，标签也应当一致（否则白算一次）。
        self._patch_uncached()
        qs.evaluate_symbol("600000", weights={"布林线均值回归": 1})
        qs.evaluate_symbol("600000", weights={"布林线均值回归": 1.0})
        self.assertEqual(len(self.calls), 1)

    def test_each_weighted_caller_gets_an_independent_copy(self) -> None:
        self._patch_uncached()
        weights = {"布林线均值回归": 0}
        first = qs.evaluate_symbol("600000", weights=weights)
        first["score"] = 0.99
        second = qs.evaluate_symbol("600000", weights=weights)
        self.assertEqual(second["score"], 0.5)


_BASE_CONFIG = {
    "start_date": "2024-01-02",
    "end_date": "2024-06-28",
    "initial_cash": 5600,
    "top_n": 3,
    "universe": ["600000", "000001"],
    "risk_overrides": {"max_stocks": 5},
}


def _engine(**config) -> bt.BacktestEngine:
    base = dict(_BASE_CONFIG)
    base.update(config)
    return bt.BacktestEngine(base)


class ScoreWeightsEngineTest(unittest.TestCase):
    """`BacktestEngine` 把 `score_weights` 送到每一次评估调用。"""

    def test_score_weights_reach_evaluation_call(self) -> None:
        weights = {"布林线均值回归": 0.0, "RSRS择时": -0.5}
        engine = _engine(score_weights=weights)
        with mock.patch.object(bt, "evaluate_symbol", return_value=_payload()) as patched:
            engine._evaluate_with_cache("600000", "2024-01-02")
        patched.assert_called_once_with("600000", as_of_date="2024-01-02",
                                        weights=weights)

    def test_absent_score_weights_keeps_old_call_shape(self) -> None:
        engine = _engine()
        self.assertIsNone(engine.score_weights)
        with mock.patch.object(bt, "evaluate_symbol", return_value=_payload()) as patched:
            engine._evaluate_with_cache("600000", "2024-01-02")
        patched.assert_called_once_with("600000", as_of_date="2024-01-02")

    def test_empty_dict_is_treated_as_no_override(self) -> None:
        engine = _engine(score_weights={})
        self.assertIsNone(engine.score_weights)

    def test_non_dict_score_weights_is_ignored_with_warning(self) -> None:
        with self.assertLogs("backend.engine.backtest", level="WARNING"):
            engine = _engine(score_weights="布林线均值回归=0")
        self.assertIsNone(engine.score_weights)

    def test_score_weights_win_over_factor_weights(self) -> None:
        result = {"score": 0.42, "signals": [{"name": "布林线均值回归", "vote": 1.0}]}
        engine = _engine(score_weights={"布林线均值回归": 0.0},
                         factor_weights={"布林线均值回归": 5.0})
        self.assertEqual(engine._score_of(result), 0.42)

    def test_factor_weights_still_work_without_score_weights(self) -> None:
        signals = [{"name": "布林线均值回归", "vote": 1.0}]
        engine = _engine(factor_weights={"布林线均值回归": 1.0})
        self.assertEqual(engine._score_of({"score": 0.42, "signals": signals}), 0.85)

    def test_namespace_is_shared_across_weights(self) -> None:
        """权重覆盖不进命名空间：signals 与权重无关，缓存可以共用、读取时重算。"""
        plain = _engine(score_cache=True)
        one = _engine(score_cache=True, score_weights={"布林线均值回归": 0.0})
        two = _engine(score_cache=True, score_weights={"RSRS择时": -0.5})
        self.assertEqual(plain.score_cache.namespace, sc.default_namespace())
        self.assertEqual(one.score_cache.namespace, plain.score_cache.namespace)
        self.assertEqual(two.score_cache.namespace, plain.score_cache.namespace)
        # 但每条记录带着自己的口径标签，命中后会据此判断要不要重算。
        self.assertEqual(plain._weights_tag, sc.DEFAULT_TAG)
        self.assertEqual(one._weights_tag,
                         "w" + sc.weights_signature({"布林线均值回归": 0.0}))
        self.assertNotEqual(one._weights_tag, two._weights_tag)

    def test_explicit_namespace_is_kept_verbatim(self) -> None:
        engine = _engine(score_cache=True, score_cache_namespace="frozen",
                         score_weights={"RSRS择时": -0.5})
        self.assertEqual(engine.score_cache.namespace, "frozen")
        self.assertEqual(engine._weights_tag,
                         "w" + sc.weights_signature({"RSRS择时": -0.5}))

    def test_cached_signals_are_rescored_for_other_weights(self) -> None:
        """缓存里存的是「另一套权重」算出的分数：必须用 signals 重算，不能照抄。"""
        engine = _engine(score_weights={"布林线均值回归": 0.0})
        cached = {"score": 0.999, "evaluable": True,
                  "signals": [{"name": "RSRS择时", "vote": 1.0, "detail": ""}],
                  sc.WEIGHTS_KEY: "w" + "0" * 12}
        engine.score_cache = mock.Mock(enabled=True, get=lambda *_: dict(cached))
        with mock.patch.object(bt, "evaluate_symbol") as patched:
            result = engine._evaluate_with_cache("600000", "2024-01-02")
        patched.assert_not_called()
        self.assertNotEqual(result["score"], 0.999)
        self.assertNotIn(sc.WEIGHTS_KEY, result)

    def test_rescored_score_equals_a_fresh_weighted_evaluation(self) -> None:
        """重算路径必须与「现算一份带权重的结果」逐位相同，否则缓存会悄悄改读数。"""
        from backend.engine.qbot_strategies import rescore_signals

        weights = {"布林线均值回归": 0.0, "RSRS择时": -0.5}
        signals = [{"name": "布林线均值回归", "vote": -1.0, "detail": ""},
                   {"name": "RSRS择时", "vote": 1.0, "detail": ""},
                   {"name": "均线/EMA", "vote": 0.0, "detail": ""}]
        engine = _engine(score_weights=weights)
        cached = {"score": 0.5, "evaluable": True, "signals": signals,
                  sc.WEIGHTS_KEY: "w" + "f" * 12}
        engine.score_cache = mock.Mock(enabled=True, get=lambda *_: dict(cached))
        result = engine._evaluate_with_cache("600000", "2024-01-02")
        self.assertEqual(result["score"], round(rescore_signals(signals, weights), 3))

    def test_same_tag_hit_is_used_as_is(self) -> None:
        engine = _engine()
        cached = {"score": 0.777, "evaluable": True, "signals": [{"name": "x", "vote": 1}],
                  sc.WEIGHTS_KEY: sc.DEFAULT_TAG}
        engine.score_cache = mock.Mock(enabled=True, get=lambda *_: dict(cached))
        with mock.patch.object(bt, "evaluate_symbol") as patched:
            result = engine._evaluate_with_cache("600000", "2024-01-02")
        patched.assert_not_called()
        self.assertEqual(result["score"], 0.777)
        self.assertNotIn(sc.WEIGHTS_KEY, result)

    def test_hit_without_signals_falls_back_to_fresh_evaluation(self) -> None:
        engine = _engine(score_weights={"RSRS择时": -0.5})
        engine.score_cache = mock.Mock(
            enabled=True,
            get=lambda *_: {"score": 0.5, sc.WEIGHTS_KEY: "w" + "1" * 12})
        fresh = _payload()
        with mock.patch.object(bt, "evaluate_symbol", return_value=fresh) as patched:
            result = engine._evaluate_with_cache("600000", "2024-01-02")
        patched.assert_called_once()
        self.assertEqual(result, fresh)


class ScoreWeightsNamespaceTest(unittest.TestCase):
    """`score_cache.default_namespace(extra=...)` 的向后兼容与隔离。"""

    def test_default_namespace_without_extra_is_byte_identical(self) -> None:
        # 指纹段是可选的第四段：这里显式关掉（返回空串）才谈得上「与改造前逐字符
        # 相同」。真机有数据时它会自动出现，形状见 `test_score_cache_fingerprint`。
        with mock.patch.object(sc, "data_fingerprint", return_value=""):
            with mock.patch("backend.engine.bar_store.COLL", "daily_bars_frozen",
                            create=True):
                base = sc.default_namespace()
                self.assertEqual(sc.default_namespace(extra=""), base)
                self.assertEqual(sc.default_namespace(extra="   "), base)
                self.assertEqual(base.split(":", 1)[1],
                                 f"{sc.weight_signature()}:{sc.bars_mode_token()}")

    def test_default_namespace_carries_fingerprint_as_fourth_segment(self) -> None:
        with mock.patch.object(sc, "data_fingerprint",
                               return_value="700385-2026-11-06"):
            with mock.patch("backend.engine.bar_store.COLL", "daily_bars_frozen",
                            create=True):
                base = sc.default_namespace()
                self.assertEqual(
                    base,
                    "daily_bars_frozen:"
                    f"{sc.weight_signature()}:{sc.bars_mode_token()}:"
                    "700385-2026-11-06")
                tag = "w" + "0" * 12
                self.assertEqual(sc.default_namespace(extra=tag), f"{base}:{tag}")

    def test_extra_is_appended(self) -> None:
        with mock.patch("backend.engine.bar_store.COLL", "daily_bars_frozen",
                        create=True):
            base = sc.default_namespace()
            tag = "w" + sc.weights_signature({"RSRS择时": -0.5})
            self.assertEqual(sc.default_namespace(extra=tag), f"{base}:{tag}")

    def test_weights_signature_is_stable_and_order_insensitive(self) -> None:
        first = sc.weights_signature({"布林线均值回归": 0, "RSRS择时": -0.5})
        second = sc.weights_signature({"RSRS择时": -0.5, "布林线均值回归": 0})
        self.assertEqual(first, second)
        self.assertEqual(len(first), 12)
        self.assertNotEqual(first,
                            sc.weights_signature({"RSRS择时": -0.5}))

    def test_none_and_empty_weights_mean_default(self) -> None:
        self.assertEqual(sc.weights_signature(None), "default")
        self.assertEqual(sc.weights_signature({}), "default")


class ScoreWeightsCliTest(unittest.TestCase):
    """`--weight NAME=VALUE`：解析、rc 2、以及进配置/日志。"""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="score_weights_test_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.codes_path = os.path.join(self.tmp, "codes.txt")
        with open(self.codes_path, "w", encoding="utf-8") as handle:
            handle.write("000001\n600519\n")
        self.out_path = os.path.join(self.tmp, "wf.jsonl")
        self.log_path = os.path.join(self.tmp, "wf.log")

    def _run(self, argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = wf.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def _base(self, *extra: str) -> list[str]:
        return ["--codes-file", self.codes_path, "--out", self.out_path, *extra]

    def _log_text(self) -> str:
        with open(self.log_path, encoding="utf-8") as handle:
            return handle.read()

    def test_parser_collects_repeatable_flags(self) -> None:
        weights = wf._parse_weight_overrides(
            ["布林线均值回归=0", "RSRS择时=-0.5"])
        self.assertEqual(weights, {"布林线均值回归": 0.0, "RSRS择时": -0.5})

    def test_later_duplicate_wins(self) -> None:
        weights = wf._parse_weight_overrides(["RSRS择时=1", "RSRS择时=-0.25"])
        self.assertEqual(weights, {"RSRS择时": -0.25})

    def test_absent_flag_is_empty_dict(self) -> None:
        self.assertEqual(wf._parse_weight_overrides(None), {})
        self.assertEqual(wf._parse_weight_overrides([]), {})

    def test_rejects_malformed_entries(self) -> None:
        cases = (
            ("", "--weight"),
            ("没有等号", "缺少 '='"),
            ("=1", "缺少因子名"),
            ("布林线均值回归=abc", "不是数字"),
            ("布林线均值回归=nan", "有限数字"),
            ("布林线均值回归=inf", "有限数字"),
        )
        for raw, needle in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(wf.WalkForwardError) as ctx:
                    wf._parse_weight_overrides([raw])
                self.assertIn(needle, str(ctx.exception))

    def test_cli_bad_weight_is_rc2_and_writes_nothing(self) -> None:
        for raw in ("没有等号", "=1", "布林线均值回归=abc", ""):
            with self.subTest(raw=raw):
                code, _, stderr = self._run(self._base("--weight", raw))
                self.assertEqual(code, 2)
                self.assertIn("错误：", stderr)
                self.assertIn("--weight", stderr)
                self.assertFalse(os.path.exists(self.out_path))

    def test_cli_passes_weights_to_every_segment(self) -> None:
        weights = {"布林线均值回归": 0.0, "RSRS择时": -0.5}
        with mock.patch.object(wf, "BacktestEngine") as engine_cls:
            engine_cls.return_value.run.side_effect = [
                {"metrics": {"total_return": 1.0}},
                {"metrics": {"total_return": 2.0}},
            ]
            code, _, stderr = self._run(self._base(
                "--start", "2023-01-01", "--end", "2023-07-01",
                "--segment-months", "3", "--step-months", "3",
                "--weight", "布林线均值回归=0",
                "--weight", "RSRS择时=-0.5"))
        self.assertEqual(code, 0, stderr)
        configs = [call.args[0] for call in engine_cls.call_args_list]
        self.assertEqual(len(configs), 2)
        for config in configs:
            self.assertEqual(config["score_weights"], weights)

    def test_cli_startup_log_lists_sorted_overrides(self) -> None:
        with mock.patch.object(wf, "BacktestEngine") as engine_cls:
            engine_cls.return_value.run.side_effect = [
                {"metrics": {"total_return": 1.0}},
                {"metrics": {"total_return": 2.0}},
            ]
            code, _, _ = self._run(self._base(
                "--start", "2023-01-01", "--end", "2023-07-01",
                "--segment-months", "3", "--step-months", "3",
                "--weight", "布林线均值回归=0",
                "--weight", "RSRS择时=-0.5"))
        self.assertEqual(code, 0)
        log_text = self._log_text()
        # 按因子名排序：'R'(0x52) 在 '布'(0x5E03) 之前。
        self.assertIn("score_weights={RSRS择时=-0.5,布林线均值回归=0}", log_text)

    def test_cli_without_flag_logs_default_and_keeps_config_shape(self) -> None:
        with mock.patch.object(wf, "BacktestEngine") as engine_cls:
            engine_cls.return_value.run.side_effect = [
                {"metrics": {"total_return": 1.0}},
                {"metrics": {"total_return": 2.0}},
            ]
            code, _, _ = self._run(self._base(
                "--start", "2023-01-01", "--end", "2023-07-01",
                "--segment-months", "3", "--step-months", "3"))
        self.assertEqual(code, 0)
        self.assertIn("score_weights=default", self._log_text())
        for call in engine_cls.call_args_list:
            self.assertNotIn("score_weights", call.args[0])

    def test_segment_config_puts_weights_only_when_given(self) -> None:
        plain = wf.segment_config(["600000"], "2024-01-01", "2024-06-30")
        self.assertNotIn("score_weights", plain)
        weighted = wf.segment_config(["600000"], "2024-01-01", "2024-06-30",
                                     score_weights={"RSRS择时": -0.5})
        self.assertEqual(weighted["score_weights"], {"RSRS择时": -0.5})

    def test_segment_config_normalizes_values_and_rejects_garbage(self) -> None:
        config = wf.segment_config(["600000"], "2024-01-01", "2024-06-30",
                                   score_weights={"RSRS择时": "-0.5"})
        self.assertEqual(config["score_weights"], {"RSRS择时": -0.5})
        with self.assertRaises(wf.RegimeAbError):
            wf.segment_config(["600000"], "2024-01-01", "2024-06-30",
                              score_weights={"RSRS择时": "abc"})
        with self.assertRaises(wf.RegimeAbError):
            wf.segment_config(["600000"], "2024-01-01", "2024-06-30",
                              score_weights={" ": 1.0})

    def test_run_segments_forwards_weights_to_runner(self) -> None:
        segments = [{"label": "2024-01-01_2024-07-01",
                     "start": "2024-01-01", "end": "2024-07-01"}]
        seen = []

        def runner(config, task_id):
            seen.append(config)
            return {"metrics": {"total_return": 2.0, "max_drawdown": -1.0}}

        records = wf.run_segments(["600000"], segments,
                                  score_weights={"RSRS择时": -0.5},
                                  runner=runner)
        self.assertEqual(len(records), 1)
        self.assertNotIn("error", records[0])
        self.assertEqual(seen[0]["score_weights"], {"RSRS择时": -0.5})


if __name__ == "__main__":
    unittest.main(verbosity=2)
