"""Qbot 复核池并行化的回归测试：并发只提速，不改结果。

`_apply_qbot_strategy_scores` 对复核池逐只跑一次本地因子计算（35ms 级/只），
几十只串行就是 1–3 秒。改成 4 路线程池之后必须守住两条：

1. 结果与顺序无关：worker 只算不写，主线程按 index 统一写回 df
   —— pandas 不是线程安全的，谁在 worker 里 `df.at[...] = ...` 谁出错；
2. 单标失败只影响那一只：其余行照常填分，失败行保持默认值
   （score NaN / summary「未进入Qbot策略复核池」/ signals None），且不抛出。

计时断言是**相对**的，不是绝对性能指标：8 行 × 0.05s 串行约 0.4s，
4 并发约 0.1s。阈值取 0.3s（串行基线的 3/4，留了 3 倍余量到 0.1s 的实现）。
机器再慢，只要还真的并发，就不该摸到 0.3s；真摸到了，说明退化成了串行。
"""
import time
import unittest
from unittest import mock

import pandas as pd

from backend.engine import screener

EVAL_DELAY = 0.05                 # 假 evaluate_symbol 的单只耗时（线上约 35ms）
SERIAL_BASELINE = 8 * EVAL_DELAY  # 0.4s：8 行全串行的基线
PARALLEL_LIMIT = 0.3              # 相对断言：必须明显快于串行基线


def _frame(n: int = 8) -> pd.DataFrame:
    """复核池 DataFrame：列与线上一致，signals 为空（= 还没算过）。"""
    return pd.DataFrame([
        {"code": f"{i + 1:06d}", "name": f"S{i + 1}", "_itype": "stock",
         "score": 0.5 + 0.01 * i, "qbot_strategy_signals": None}
        for i in range(n)
    ])


def _fake_result(i: int) -> dict:
    return {"score": 0.5 + 0.01 * i, "summary": "s",
            "signals": [{"name": "均线/EMA", "vote": 1}],
            "model_extensions": {}, "coverage": 0.9}


class QbotStrategyParallelTest(unittest.TestCase):
    def setUp(self):
        # 复核池进线程池之前会先做新闻/K 线预热（生产上就是真联网）。本组用例
        # 只验证并行段的写回、失败隔离和耗时，归它管的网络必须打桩：冷代码的
        # 真实抓取会把耗时顶到串行基线以上，测出来的就不是并行度了。
        for target, value in (
                ("backend.engine.news_sentiment.prewarm", {}),
                ("backend.engine.qbot_strategies.prefetch_bars", None),
        ):
            patcher = mock.patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_all_rows_filled_and_faster_than_serial(self):
        df = _frame(8)
        seen = []

        def fake_eval(code, instrument_type=None):
            seen.append(code)
            time.sleep(EVAL_DELAY)
            return _fake_result(int(code) - 1)

        with mock.patch("backend.engine.qbot_strategies.evaluate_symbol",
                        side_effect=fake_eval):
            t0 = time.monotonic()
            out = screener._apply_qbot_strategy_scores(df, 8)
            elapsed = time.monotonic() - t0

        self.assertEqual(len(seen), 8, "复核池内 8 行都应被算到")
        for i in range(8):
            row = out.iloc[i]
            self.assertFalse(pd.isna(row["qbot_strategy_score"]),
                             f"第 {i} 行的 qbot_strategy_score 没被填上")
            self.assertAlmostEqual(float(row["qbot_strategy_score"]),
                                   0.5 + 0.01 * i, places=6)
            self.assertIsInstance(row["qbot_strategy_signals"], list)
            self.assertAlmostEqual(float(row["qbot_factor_coverage"]), 0.9, places=6)

        # 相对断言：串行基线 0.4s，4 并发约 0.1s；0.3s 是「明显快于串行」的门槛。
        self.assertLess(elapsed, PARALLEL_LIMIT,
                        f"耗时 {elapsed:.3f}s，串行基线 {SERIAL_BASELINE}s —— "
                        "并行没有生效（或 CI 慢到与串行无法区分）")

    def test_single_failure_isolated(self):
        df = _frame(8)
        bad = "000003"

        def fake_eval(code, instrument_type=None):
            time.sleep(EVAL_DELAY)
            if code == bad:
                raise RuntimeError("boom")
            return _fake_result(int(code) - 1)

        with mock.patch("backend.engine.qbot_strategies.evaluate_symbol",
                        side_effect=fake_eval), \
                mock.patch.object(screener.logger, "info") as log_info:
            # 单标抛异常不能让整个函数抛出去
            out = screener._apply_qbot_strategy_scores(df, 8)

        filled = [i for i in range(8)
                  if not pd.isna(out.iloc[i]["qbot_strategy_score"])]
        self.assertEqual(len(filled), 7, "除失败标的外，其余 7 行都要被填上")

        bad_row = out[out["code"] == bad].iloc[0]
        self.assertTrue(pd.isna(bad_row["qbot_strategy_score"]),
                        "失败行必须保持默认的 NaN，不能写成 0 或 0.5")
        self.assertEqual(bad_row["qbot_strategy_summary"], "未进入Qbot策略复核池")
        self.assertIsNone(bad_row["qbot_strategy_signals"])

        failed = [c for c in log_info.call_args_list
                  if c.args and str(c.args[0]).startswith("Qbot策略复核失败")]
        self.assertEqual(len(failed), 1, "失败只记一条日志，且只针对那一只")
        self.assertIn(bad, failed[0].args)

    def test_already_scored_rows_are_not_recomputed(self):
        """旧行为要保住：signals 已经是 list 的行代表「算过了」，不重算。"""
        df = _frame(8)
        df.at[0, "qbot_strategy_signals"] = [{"name": "旧结果", "vote": 1}]
        df.at[0, "qbot_strategy_score"] = 0.66
        calls = []

        def fake_eval(code, instrument_type=None):
            calls.append(code)
            return _fake_result(int(code) - 1)

        with mock.patch("backend.engine.qbot_strategies.evaluate_symbol",
                        side_effect=fake_eval):
            out = screener._apply_qbot_strategy_scores(df, 8)

        self.assertEqual(len(calls), 7)
        self.assertNotIn("000001", calls)
        self.assertAlmostEqual(float(out.iloc[0]["qbot_strategy_score"]), 0.66, places=6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
