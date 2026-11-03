"""`compute_ic` 线程池并行化（backend/engine/factor_ic.py）。

锁三件事：

1. 采样点 (日期 × 标的) 并行跑完后一条不少 —— 6 只标的 × 4 个有效日 = 24 条观测；
2. 同一份输入跑两次，返回结构逐字段一致（行序不随线程调度漂移，可重放）；
3. 单个点抛异常只跳过该点：其余点照常算完，并留一条 warning。

关于「4 个日期」：`compute_ic` 在采样后要求 `len(dates) >= 5`（不足直接返回
error），所以这里给 9 个交易日、step=2 采到 5 天；最后一天是数据末尾，
forward_days=1 没有未来窗口，被 `_forward_return` 短路跳过。真正贡献横截面的
正好是 4 天 × 6 只 = 24 条，顺带覆盖了「未来窗口不足」这条分支。
"""
import unittest
from unittest import mock

from backend.engine import factor_ic

# 9 个交易日，step=2 → 采样 5 天（05-04/06/08/12/14），最后一天无未来窗口
_DATES = [f"2026-05-{d:02d}" for d in (4, 5, 6, 7, 8, 11, 12, 13, 14)]
_SYMBOLS = ["600000", "600036", "601318", "000001", "000333", "002415"]

# 打桩的评分结果：固定分数 + 一个信号因子
_EVAL_RESULT = {"score": 0.66, "signals": [{"name": "MACD", "vote": 0.4}]}


def _price_map() -> dict:
    """6 只标的共用同一串交易日，收盘价逐日递增（保证前向收益有效）。"""
    return {
        sym: {"dates": list(_DATES),
              "close": {d: 10.0 + i + j for j, d in enumerate(_DATES)}}
        for i, sym in enumerate(_SYMBOLS)
    }


class FactorIcParallelTest(unittest.TestCase):
    """并行版 compute_ic 的行为契约。"""

    def setUp(self):
        for target in (
            mock.patch("backend.engine.qbot_strategies.prefetch_bars",
                       return_value=None),
            mock.patch.object(factor_ic, "_build_price_map",
                              return_value=_price_map()),
        ):
            target.start()
            self.addCleanup(target.stop)

    def _run(self, evaluate=None, progress_cb=None):
        """用 patch 过的 evaluate_symbol 跑一次 compute_ic。"""
        with mock.patch("backend.engine.factor_ic.evaluate_symbol") as ev:
            if evaluate is None:
                ev.return_value = _EVAL_RESULT
            else:
                ev.side_effect = evaluate
            res = factor_ic.compute_ic(
                list(_SYMBOLS), _DATES[0], _DATES[-1],
                forward_days=1, step=2, progress_cb=progress_cb)
            self.assertNotIn("error", res, res)
            return res, ev

    def test_all_points_sampled_and_structure_kept(self):
        progress = []
        res, ev = self._run(progress_cb=lambda pct, msg: progress.append((pct, msg)))

        factors = {f["name"]: f for f in res["factors"]}
        self.assertEqual(set(factors), {"MACD", factor_ic._COMPOSITE})
        # 6 只 × 4 个有效日 = 24 条观测；两个因子各一份
        self.assertEqual(factors[factor_ic._COMPOSITE]["n_obs"], 24)
        self.assertEqual(factors["MACD"]["n_obs"], 24)
        # 第 5 个采样日（05-14）是数据末尾，无未来窗口 → 不调 evaluate_symbol
        self.assertEqual(ev.call_count, 24)
        # 返回结构不变：factors / meta / warnings，meta 的键一个不多一个不少
        self.assertEqual(set(res["meta"]), {
            "universe_size", "start_date", "end_date", "forward_days",
            "step", "sample_dates", "min_stocks_per_date"})
        self.assertEqual(res["meta"]["universe_size"], 6)
        self.assertEqual(res["meta"]["sample_dates"], 5)
        self.assertIsInstance(res["warnings"], list)
        # 进度回调仍是首尾完整的一条线
        self.assertEqual(progress[0][0], 2)
        self.assertEqual(progress[-1], (100, "完成"))
        self.assertEqual(factor_ic._IC_WORKERS, 4)

    def test_wrapper_forwards_to_qbot_strategies(self):
        """模块级 `evaluate_symbol` 只是转发；真实实现仍在 qbot_strategies。"""
        with mock.patch("backend.engine.qbot_strategies.evaluate_symbol",
                        return_value={"score": 0.5}) as impl:
            out = factor_ic.evaluate_symbol("600000", as_of_date="2026-05-04")
        self.assertEqual(out, {"score": 0.5})
        impl.assert_called_once_with("600000", as_of_date="2026-05-04")

    def test_two_runs_are_replayable(self):
        """线程完成顺序不定，但主线程按提交顺序收结果 → 两次返回必须相等。"""
        first, _ = self._run()
        second, _ = self._run()
        self.assertEqual(first, second)

    def test_worker_count_constant_is_honoured(self):
        """`_IC_WORKERS` 压到 1（等价串行）也应得到同样的 24 条。"""
        with mock.patch.object(factor_ic, "_IC_WORKERS", 1):
            res, _ = self._run()
        factors = {f["name"]: f for f in res["factors"]}
        self.assertEqual(factors[factor_ic._COMPOSITE]["n_obs"], 24)

    def test_failing_symbol_is_isolated(self):
        """一只标的每次都抛异常：丢它的 4 个点，其余 20 条照算，并记 warning。"""
        bad = _SYMBOLS[2]

        def fake(sym, **kwargs):
            if sym == bad:
                raise RuntimeError("mock 数据源炸了")
            return _EVAL_RESULT

        with self.assertLogs("backend.engine.factor_ic", level="WARNING") as logs:
            res, ev = self._run(evaluate=fake)

        factors = {f["name"]: f for f in res["factors"]}
        self.assertEqual(factors[factor_ic._COMPOSITE]["n_obs"], 20)
        self.assertEqual(factors["MACD"]["n_obs"], 20)
        # 异常点确实被调用过（只是结果被丢弃），而不是被提前过滤掉
        self.assertEqual(ev.call_count, 24)
        self.assertEqual(len(logs.output), 4)          # 4 个日期各失败一次
        self.assertTrue(all(bad in line for line in logs.output), logs.output)


if __name__ == "__main__":
    unittest.main(verbosity=2)
