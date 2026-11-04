"""评分阶段统计：`last_scoring_stats()` 的契约测试（不连库、不联网）。

背景：生产 cProfile 里 `_apply_qbot_strategy_scores` 52.9s，其中 52.7s 是主线程
`threading.wait` —— 真正的因子计算在工作线程里，profiler 看不到。统计只做观测
（worker 数 / 评估只数 / 缓存命中 / 单只毫秒），必须同时满足：

1. 数字对得上：`evaluated` 与 mock 评估函数的实际调用次数一致，
   `per_symbol_ms` 严格等于 ``wall_s * 1000 / evaluated``；
2. 空池（evaluated=0）不产生除零：`per_symbol_ms is None`，且不能留着上一轮
   的数字冒充这一轮；
3. 只读：`last_scoring_stats()` 每次返回副本，改返回值不影响内部状态；
4. 并发下计数不丢：20 只 × 4 worker，`evaluated` 必须正好 20。

本文件不碰真实网络：复核池的新闻/K 线预热在 `setUp` 里整体打桩。
"""
import re
import threading
import time
import unittest
from unittest import mock

import pandas as pd

from backend.engine import screener

# `last_scoring_stats()` 的固定契约：这 7 个键一个都不能少。
REQUIRED_STAT_KEYS = {"workers", "evaluated", "skipped", "cache_hit",
                      "cache_miss", "wall_s", "per_symbol_ms"}
# 附加分项：只在有预热/评估段时才有值，用来把 wall_s 拆成「等网络 / 算因子」。
EXTRA_STAT_KEYS = {"prewarm_s", "eval_wall_s"}

# 日志必须固定成这个形状，profiling 脚本与 grep 都按它解析。
LOG_RE = re.compile(
    r"^评分阶段：workers=(\d+) evaluated=(\d+) skipped=(\d+) "
    r"cache_hit=(None|\d+) cache_miss=(None|\d+) "
    r"wall=(\d+\.\d+)s per_symbol=(None|\d+\.\d+ms)$")

EVAL_DELAY = 0.01


def _frame(n: int = 6) -> pd.DataFrame:
    """复核池 DataFrame：列与线上一致，signals 为空（= 还没算过）。"""
    return pd.DataFrame([
        {"code": f"{i + 1:06d}", "name": f"S{i + 1}", "_itype": "stock",
         "score": 0.5 + 0.01 * i, "qbot_strategy_signals": None}
        for i in range(n)
    ])


def _fake_result(code: str) -> dict:
    return {"score": 0.5, "summary": "s",
            "signals": [{"name": "均线/EMA", "vote": 1}],
            "model_extensions": {}, "coverage": 0.9}


def _scoring_logs(mock_info) -> list:
    """把被 mock 的 logger.info 调用渲染成最终字符串（只取统计行）。"""
    rendered = []
    for call in mock_info.call_args_list:
        if call.args and str(call.args[0]).startswith("评分阶段："):
            rendered.append(str(call.args[0]) % call.args[1:])
    return rendered


class ScoringStatsTest(unittest.TestCase):
    def setUp(self):
        # 复核池进线程前会先做新闻/K 线预热（生产上真联网）：本组用例只验证
        # 统计口径，预热必须打桩，否则测出来的 wall_s 里混着网络耗时。
        for target, value in (
                ("backend.engine.news_sentiment.prewarm", {}),
                ("backend.engine.qbot_strategies.prefetch_bars", None),
        ):
            patcher = mock.patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_stats_shape_matches_evaluation(self):
        """① 键齐全；evaluated == mock 调用次数；per_symbol 由 wall 唯一决定。"""
        df = _frame(6)
        calls = []

        def fake_eval(code, instrument_type=None):
            calls.append(code)          # list.append 本身是线程安全的
            time.sleep(EVAL_DELAY)
            return _fake_result(code)

        with mock.patch("backend.engine.qbot_strategies.evaluate_symbol",
                        side_effect=fake_eval), \
                mock.patch.object(screener.logger, "info") as log_info:
            screener._apply_qbot_strategy_scores(df, 6)

        stats = screener.last_scoring_stats()
        self.assertTrue(REQUIRED_STAT_KEYS <= set(stats),
                        f"统计键必须齐全，缺 {REQUIRED_STAT_KEYS - set(stats)}")
        self.assertTrue(EXTRA_STAT_KEYS <= set(stats),
                        f"分项键必须齐全，缺 {EXTRA_STAT_KEYS - set(stats)}")
        self.assertEqual(stats["evaluated"], len(calls),
                         "evaluated 必须等于评估函数的实际调用次数")
        self.assertEqual(stats["evaluated"], 6)
        self.assertEqual(stats["skipped"], 0, "每行都送了评估，没有跳过")
        self.assertEqual(stats["workers"], 4, "worker 数 = min(4, 复核池行数)")
        self.assertGreater(stats["wall_s"], 0.0)
        self.assertGreaterEqual(stats["prewarm_s"], 0.0)
        self.assertGreater(stats["eval_wall_s"], 0.0)
        # 三段墙钟各自按 1/64s 取整，wall_s 允许比两个分项之和小一格（15.6ms）。
        self.assertGreaterEqual(stats["wall_s"],
                                stats["prewarm_s"] + stats["eval_wall_s"] - 0.02,
                                "wall_s 覆盖整个函数，必然不小于两个分项之和")
        self.assertAlmostEqual(stats["per_symbol_ms"],
                               stats["wall_s"] * 1000.0 / 6, places=6,
                               msg="per_symbol_ms 必须严格等于 wall_s*1000/evaluated")
        # mock 评估函数不碰 qbot_strategies 的缓存计数：差值应当是真实的 0，
        # 而不是 None（None 只代表「读不到 cache_stats」）。
        self.assertEqual(stats["cache_hit"], 0)
        self.assertEqual(stats["cache_miss"], 0)

        logs = _scoring_logs(log_info)
        self.assertEqual(len(logs), 1, "一次评分只打一条统计，不逐只刷屏")
        m = LOG_RE.match(logs[0])
        self.assertIsNotNone(m, f"日志格式不符合固定契约: {logs[0]!r}")
        self.assertEqual(int(m.group(2)), stats["evaluated"])
        self.assertEqual(int(m.group(3)), stats["skipped"])
        self.assertAlmostEqual(float(m.group(7).rstrip("ms")),
                               stats["per_symbol_ms"], delta=0.05)

    def test_cache_counters_are_deltas_not_totals(self):
        """cache_hit/miss 记的是本阶段差值，不是 cache_stats() 的累计值。"""
        df = _frame(5)
        # 真实 evaluate_symbol 每次调用恰好自增 eval_hit 或 eval_miss；这里预置
        # 一个很大的累计值：实现若直接抄累计值，下面的断言就会挂。
        state = {"eval_hit": 1000, "eval_miss": 500,
                 "bars_hit": 7, "bars_miss": 7, "price_hit": 0, "price_miss": 0}

        def fake_eval(code, instrument_type=None):
            state["eval_miss"] += 1
            return _fake_result(code)

        with mock.patch("backend.engine.qbot_strategies.cache_stats",
                        side_effect=lambda: dict(state)), \
                mock.patch("backend.engine.qbot_strategies.evaluate_symbol",
                           side_effect=fake_eval):
            screener._apply_qbot_strategy_scores(df, 5)

        stats = screener.last_scoring_stats()
        self.assertEqual(stats["cache_miss"], 5, "5 次未命中，记差值 5 而不是 505")
        self.assertEqual(stats["cache_hit"], 0)
        self.assertEqual(stats["cache_hit"] + stats["cache_miss"],
                         stats["evaluated"],
                         "正常时 hit + miss 恰好等于 evaluated")

    def test_cache_stats_unavailable_records_none(self):
        """读不到 cache_stats() 时记 None（而不是 0 或抛异常）。"""

        def boom():
            raise RuntimeError("cache_stats 不可用")

        with mock.patch("backend.engine.qbot_strategies.cache_stats",
                        side_effect=boom), \
                mock.patch("backend.engine.qbot_strategies.evaluate_symbol",
                           side_effect=lambda code, instrument_type=None:
                           _fake_result(code)), \
                mock.patch.object(screener.logger, "info") as log_info:
            screener._apply_qbot_strategy_scores(_frame(3), 3)

        stats = screener.last_scoring_stats()
        self.assertIsNone(stats["cache_hit"])
        self.assertIsNone(stats["cache_miss"])
        self.assertEqual(stats["evaluated"], 3, "缓存读不到不影响评估与计数")
        line = _scoring_logs(log_info)[0]
        self.assertIn("cache_hit=None", line)
        self.assertIn("cache_miss=None", line)

    def test_zero_evaluated_has_no_per_symbol(self):
        """② 整池都算过 → evaluated=0，per_symbol_ms 为 None（不是 0、不除零）。"""
        df = _frame(3)
        for i in range(3):
            df.at[i, "qbot_strategy_signals"] = [{"name": "旧结果", "vote": 1}]
            df.at[i, "qbot_strategy_score"] = 0.66

        with mock.patch("backend.engine.qbot_strategies.evaluate_symbol") as eval_mock, \
                mock.patch.object(screener.logger, "info") as log_info:
            out = screener._apply_qbot_strategy_scores(df, 3)

        eval_mock.assert_not_called()
        stats = screener.last_scoring_stats()
        self.assertEqual(stats["evaluated"], 0)
        self.assertEqual(stats["skipped"], 3, "三行都是复用，全部计为跳过")
        self.assertEqual(stats["workers"], 0, "没有待评估标的就不起线程池")
        self.assertIsNone(stats["per_symbol_ms"],
                          "evaluated=0 时 per_symbol_ms 必须是 None，不能编一个 0")
        self.assertIsNone(stats["prewarm_s"], "没预热：分项也必须是 None")
        self.assertIsNone(stats["eval_wall_s"], "没起线程池：分项也必须是 None")
        self.assertAlmostEqual(float(out.iloc[0]["qbot_strategy_score"]), 0.66,
                               places=6, msg="复用的行必须保持原值")
        self.assertIn("per_symbol=None", _scoring_logs(log_info)[0])

    def test_empty_frame_records_zero_instead_of_stale(self):
        """② 的边界：空 DataFrame 也要覆盖上一轮的数字，不能留旧值。"""
        with mock.patch("backend.engine.qbot_strategies.evaluate_symbol",
                        side_effect=lambda code, instrument_type=None:
                        _fake_result(code)):
            screener._apply_qbot_strategy_scores(_frame(4), 4)
        self.assertEqual(screener.last_scoring_stats()["evaluated"], 4)

        out = screener._apply_qbot_strategy_scores(pd.DataFrame(), 4)
        self.assertTrue(out.empty)
        stats = screener.last_scoring_stats()
        self.assertEqual(stats["evaluated"], 0, "空池必须覆盖上一次的 4")
        self.assertEqual(stats["skipped"], 0)
        self.assertEqual(stats["workers"], 0)
        self.assertIsNone(stats["per_symbol_ms"])

    def test_prewarm_and_eval_timers_are_separate(self):
        """`wall_s` 含预热：分项要把「等网络」和「算因子」拆开（诊断 52.9s 的关键）。"""
        df = _frame(4)

        # Windows 上 time.monotonic() 的分辨率是 1/64s（≈15.6ms），所以这里
        # 用 0.2s / 0.1s 这种跨好几个 tick 的延时，断言留一格余量。
        def slow_prewarm(*_args, **_kwargs):
            time.sleep(0.2)

        def fake_eval(code, instrument_type=None):
            time.sleep(0.1)
            return _fake_result(code)

        with mock.patch("backend.engine.news_sentiment.prewarm",
                        side_effect=slow_prewarm), \
                mock.patch("backend.engine.qbot_strategies.evaluate_symbol",
                           side_effect=fake_eval), \
                mock.patch.object(screener.logger, "info") as log_info:
            screener._apply_qbot_strategy_scores(df, 4)

        stats = screener.last_scoring_stats()
        self.assertGreaterEqual(stats["prewarm_s"], 0.15,
                                "预热睡了 0.2s，prewarm_s 必须把它记进来")
        self.assertGreaterEqual(stats["eval_wall_s"], 0.05,
                                "4 只各睡 0.1s、4 worker，评估段至少一格 tick")
        # 三段各自取整，wall_s 允许比两个分项之和小一格（15.6ms）。
        self.assertGreaterEqual(stats["wall_s"],
                                stats["prewarm_s"] + stats["eval_wall_s"] - 0.02)
        self.assertGreater(stats["wall_s"], stats["prewarm_s"],
                           "wall_s 覆盖整个函数，必须比分项大")
        # 固定日志行只打契约里的 7 个键：分项不能混进这条 grep 格式。
        line = _scoring_logs(log_info)[0]
        self.assertNotIn("prewarm", line)
        self.assertNotIn("eval_wall", line)

    def test_two_calls_do_not_leak_and_return_copy(self):
        """③ 第二次调用覆盖第一次；返回的是副本，改它不影响内部状态。"""
        def fake_eval(code, instrument_type=None):
            return _fake_result(code)

        with mock.patch("backend.engine.qbot_strategies.evaluate_symbol",
                        side_effect=fake_eval):
            screener._apply_qbot_strategy_scores(_frame(6), 6)
            first = screener.last_scoring_stats()

            screener._apply_qbot_strategy_scores(_frame(2), 2)
            second = screener.last_scoring_stats()

        self.assertEqual(first["evaluated"], 6)
        self.assertEqual(first["skipped"], 0)
        self.assertEqual(second["evaluated"], 2, "第二次调用必须完全覆盖第一次")
        self.assertEqual(second["skipped"], 0)
        self.assertNotEqual(first["evaluated"], second["evaluated"])
        self.assertIsNot(first, second, "每次返回都必须是新的 dict")

        # 返回副本：改它（甚至加键）不能渗回内部记录。
        second["evaluated"] = 999
        second["injected"] = True
        current = screener.last_scoring_stats()
        self.assertEqual(current["evaluated"], 2)
        self.assertNotIn("injected", current)
        self.assertIsNot(current, screener.last_scoring_stats())

    def test_concurrent_counting(self):
        """④ 20 只 × 4 worker：并发自增不丢数，evaluated 正好 20。"""
        df = _frame(20)
        seen = []
        seen_lock = threading.Lock()

        def fake_eval(code, instrument_type=None):
            with seen_lock:
                seen.append(code)
            time.sleep(EVAL_DELAY)
            return _fake_result(code)

        with mock.patch("backend.engine.qbot_strategies.evaluate_symbol",
                        side_effect=fake_eval):
            screener._apply_qbot_strategy_scores(df, 20)

        stats = screener.last_scoring_stats()
        self.assertEqual(stats["workers"], 4)
        self.assertEqual(len(seen), 20, "20 只都必须真的被评估到")
        self.assertEqual(stats["evaluated"], 20,
                         "worker 里带锁自增，20 次评估不能丢计数")
        self.assertEqual(stats["skipped"], 0)
        self.assertAlmostEqual(stats["per_symbol_ms"],
                               stats["wall_s"] * 1000.0 / 20, places=6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
