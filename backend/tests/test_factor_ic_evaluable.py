"""`compute_ic` 过滤「不可评」标的（evaluable=False）的行为锁定。

背景：`qbot_strategies.evaluate_symbol` 在 K 线不足时返回
`{"score": 0.5, "evaluable": False, "data_gap": "bars", ...}`，0.5 只是占位分，
不代表技术面。`_collect_point` 若把它记成综合评分样本，IC 会被系统性拉向中性。
旧快照/第三方返回值可能没有 `evaluable` 键，必须按「可评」兼容。

锁四件事：

1. 显式 `evaluable=False`：一个观测都不产生（综合评分与单因子都不出现）；
2. 旧返回值（无 `evaluable` 键、有 signals）：照常采样，语义为可评；
3. 正常 `evaluable=True`：照常采样；
4. 混合场景：只有可评那只贡献样本，不可评那只的占位分不进 IC。

数据构造与打桩手法复用 `test_factor_ic_parallel.py`：9 个交易日、step=2
采到 5 天，最后一天没有前向窗口；价格/前向收益走假的 price_map，
`evaluate_symbol` 与 `prefetch_bars` 全部打桩，不读数据库/网络。
"""
import unittest
from unittest import mock

from backend.engine import factor_ic

# 9 个交易日，step=2 → 采样 5 天（05-04/06/08/12/14），最后一天无未来窗口
_DATES = [f"2026-05-{d:02d}" for d in (4, 5, 6, 7, 8, 11, 12, 13, 14)]
_SYMBOLS = ["600000", "600036", "601318"]

# 正常可评：0.66 分 + 一个信号因子
_EVAL_OK = {
    "score": 0.66,
    "evaluable": True,
    "data_gap": None,
    "signals": [{"name": "MACD", "vote": 0.4}],
}

# 旧返回值/旧快照：没有 evaluable 键，必须按可评兼容
_EVAL_LEGACY = {
    "score": 0.62,
    "signals": [{"name": "MACD", "vote": 0.3}],
}

# 不可评：score 是占位 0.5。这里故意带非空 signals —— 若 signals 为空，
# 旧代码的 `if not sigs` 也会跳过，就测不出新守卫到底有没有生效。
_EVAL_UNEVALUABLE = {
    "score": 0.5,
    "evaluable": False,
    "data_gap": "bars",
    "signals": [{"name": "MACD", "vote": 0.0}],
}


def _price_map(symbols) -> dict:
    """标的共用同一串交易日，收盘价逐日递增（保证前向收益有效）。"""
    symbols = list(symbols)
    return {
        sym: {"dates": list(_DATES),
              "close": {d: 10.0 + i + j for j, d in enumerate(_DATES)}}
        for i, sym in enumerate(symbols)
    }


class FactorIcEvaluableTest(unittest.TestCase):
    """不可评标的不得进入 IC 样本。"""

    def setUp(self):
        # prefetch_bars 在 compute_ic 内运行时 import，patch 真实现即可拦住行情
        patcher = mock.patch("backend.engine.qbot_strategies.prefetch_bars",
                             return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, evaluate, symbols=None):
        """用假的 price_map + patch 过的 evaluate_symbol 跑一次 compute_ic。"""
        symbols = list(symbols or _SYMBOLS)
        with mock.patch.object(factor_ic, "_build_price_map",
                               return_value=_price_map(symbols)), \
                mock.patch("backend.engine.factor_ic.evaluate_symbol") as ev:
            ev.side_effect = evaluate
            res = factor_ic.compute_ic(
                symbols, _DATES[0], _DATES[-1], forward_days=1, step=2)
            return res, ev

    def test_explicit_unevaluable_produces_no_observations(self):
        """evaluable=False：即使有 signals 也不产生任何观测。"""
        res, ev = self._run(lambda sym, **kwargs: dict(_EVAL_UNEVALUABLE))

        # 3 只 × 4 个有效日 = 12 个采样点都真的问过评分，只是结果被守卫丢掉
        self.assertEqual(ev.call_count, 12)
        self.assertIn("error", res)
        self.assertIn("未采集到有效样本", res["error"])
        # 一个观测都没有 → 综合评分与单因子都不该出现在结果里
        self.assertNotIn("factors", res)

    def test_legacy_result_without_evaluable_key_is_sampled(self):
        """旧返回值没有 evaluable 键：按可评兼容，照常采样。"""
        res, ev = self._run(lambda sym, **kwargs: dict(_EVAL_LEGACY))

        self.assertEqual(ev.call_count, 12)
        factors = {f["name"]: f for f in res["factors"]}
        self.assertEqual(set(factors), {"MACD", factor_ic._COMPOSITE})
        self.assertEqual(factors[factor_ic._COMPOSITE]["n_obs"], 12)
        self.assertEqual(factors["MACD"]["n_obs"], 12)

    def test_normal_evaluable_true_is_sampled(self):
        """显式 evaluable=True：照常采样。"""
        res, ev = self._run(lambda sym, **kwargs: dict(_EVAL_OK))

        self.assertEqual(ev.call_count, 12)
        factors = {f["name"]: f for f in res["factors"]}
        self.assertEqual(factors[factor_ic._COMPOSITE]["n_obs"], 12)
        self.assertEqual(factors["MACD"]["n_obs"], 12)

    def test_mixed_only_evaluable_symbol_contributes(self):
        """一只不可评 + 一只可评：只有可评那只的 4 条样本进 IC。"""
        bad, good = _SYMBOLS[0], _SYMBOLS[1]

        def fake(sym, **kwargs):
            return dict(_EVAL_UNEVALUABLE if sym == bad else _EVAL_OK)

        res, ev = self._run(fake, symbols=[bad, good])

        # 2 只 × 4 个有效日 = 8 个采样点都被问过；只有 good 的 4 条进样本
        self.assertEqual(ev.call_count, 8)
        factors = {f["name"]: f for f in res["factors"]}
        self.assertEqual(factors[factor_ic._COMPOSITE]["n_obs"], 4)
        self.assertEqual(factors["MACD"]["n_obs"], 4)
        # 不可评只过滤样本、不缩标的池
        self.assertEqual(res["meta"]["universe_size"], 2)

    def test_unevaluable_is_per_date_not_per_symbol(self):
        """同一只标的可在某天不可评、另一天可评：只丢那一天的那个点。"""
        flaky = _SYMBOLS[0]
        target_date = _DATES[2]          # 05-06，属于采样日

        def fake(sym, **kwargs):
            if sym == flaky and kwargs.get("as_of_date") == target_date:
                return dict(_EVAL_UNEVALUABLE)
            return dict(_EVAL_OK)

        res, ev = self._run(fake)

        # 3 只 × 4 日 = 12 个点，只有 (flaky, 05-06) 被丢弃 → 11 条
        self.assertEqual(ev.call_count, 12)
        factors = {f["name"]: f for f in res["factors"]}
        self.assertEqual(factors[factor_ic._COMPOSITE]["n_obs"], 11)
        self.assertEqual(factors["MACD"]["n_obs"], 11)


if __name__ == "__main__":
    unittest.main(verbosity=2)
