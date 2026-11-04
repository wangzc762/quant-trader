"""复核池新闻预热：并发可配（环境变量）+ 结果结构化打日志。

背景：盘前选股 124s 里 `_prewarm_qbot_review` 占 46s，其中
`news_sentiment.prewarm`（默认 `max_workers=4`，纯网络等待）占 42s。这里把并发
做成环境变量可配，并把 prewarm 返回的 scored/failed/timeout 打进日志，便于真机
对比「加并发到底换来了什么」。

钉住的契约：
1. `_news_prewarm_workers`：未设置 → 8；非整数/空 → 8；<1 → 1；>16 → 16；
   显式传入的 raw 优先于环境变量；永不抛异常。
2. `_prewarm_qbot_review` 把解析出的并发原样传给 `prewarm(max_workers=...)`。
3. `prewarm` 抛异常时函数不抛，只打 warning，K 线照预取（预热失败不影响评分）。
4. `prewarm` 返回非 dict（桩 / 旧版）时按 `len(codes)` 计新闻只数，不炸。

测试不连 Mongo / 网络：`news_sentiment.prewarm` 与 `qbot_strategies.prefetch_bars`
都在模块属性上 patch —— 被测函数内部是 `from ... import` 取属性，所以命中桩。
"""
import os
import unittest
from unittest import mock

from backend.engine.screener import (
    DEFAULT_NEWS_PREWARM_WORKERS,
    NEWS_PREWARM_MAX_WORKERS,
    NEWS_PREWARM_WORKERS_ENV,
    _news_prewarm_workers,
    _prewarm_qbot_review,
)

ENV = NEWS_PREWARM_WORKERS_ENV

# prewarm 的正常返回形状（与 news_sentiment._prewarm_result 一致）
_OK_RESULT = {"requested": 2, "scored": 1, "failed": 1, "timeout": 0,
              "elapsed_s": 0.5}


def _pending(*codes):
    """构造 `_prewarm_qbot_review` 吃的 pending：[(行号, 代码, 口径)]。"""
    return [(idx, code, "stock") for idx, code in enumerate(codes)]


def _run(pending, prewarm_stub, bars_stub=None):
    """带桩跑一遍预热：两条外网路径都换 mock；返回 K 线桩便于断言「照预取」。"""
    bars_stub = bars_stub or mock.Mock()
    with mock.patch("backend.engine.news_sentiment.prewarm", prewarm_stub), \
            mock.patch("backend.engine.qbot_strategies.prefetch_bars", bars_stub):
        _prewarm_qbot_review(pending)
    return bars_stub


class NewsPrewarmWorkersTest(unittest.TestCase):
    """环境变量解析：默认 8、坏值回落、越界夹紧、绝不抛异常。"""

    def test_env_unset_defaults_to_8(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ENV, None)
            self.assertEqual(_news_prewarm_workers(None), 8)
            self.assertEqual(DEFAULT_NEWS_PREWARM_WORKERS, 8)

    def test_env_value_is_used(self):
        with mock.patch.dict(os.environ, {ENV: "12"}):
            self.assertEqual(_news_prewarm_workers(None), 12)

    def test_non_integer_falls_back_to_default(self):
        with mock.patch.dict(os.environ, {ENV: "abc"}):
            self.assertEqual(_news_prewarm_workers(None), 8)

    def test_zero_clamps_to_1(self):
        with mock.patch.dict(os.environ, {ENV: "0"}):
            self.assertEqual(_news_prewarm_workers(None), 1)

    def test_negative_clamps_to_1(self):
        with mock.patch.dict(os.environ, {ENV: "-3"}):
            self.assertEqual(_news_prewarm_workers(None), 1)

    def test_over_limit_clamps_to_16(self):
        with mock.patch.dict(os.environ, {ENV: "99"}):
            self.assertEqual(_news_prewarm_workers(None), NEWS_PREWARM_MAX_WORKERS)
            self.assertEqual(NEWS_PREWARM_MAX_WORKERS, 16)

    def test_explicit_raw_wins_over_env(self):
        with mock.patch.dict(os.environ, {ENV: "12"}):
            self.assertEqual(_news_prewarm_workers(6), 6)
            self.assertEqual(_news_prewarm_workers("abc"), 8)

    def test_never_raises_on_weird_input(self):
        # 空串/空白/小数/奇怪对象：一律当「没配」，不能因为一个环境变量炸掉选股
        for raw in ("", "   ", "abc", "3.5", "8.0", object(), [], {}):
            with self.subTest(raw=raw):
                self.assertEqual(_news_prewarm_workers(raw), 8)


class PrewarmReviewTest(unittest.TestCase):
    """`_prewarm_qbot_review`：并发透传、失败只降速、返回形状兼容。"""

    def test_prewarm_called_with_default_workers(self):
        stub = mock.Mock(return_value=dict(_OK_RESULT))
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ENV, None)
            _run(_pending("600519", "000001"), stub)
        stub.assert_called_once_with(
            ["600519", "000001"],
            {"600519": "stock", "000001": "stock"},
            max_workers=8,
        )

    def test_prewarm_called_with_env_workers(self):
        stub = mock.Mock(return_value=dict(_OK_RESULT))
        with mock.patch.dict(os.environ, {ENV: "12"}):
            _run(_pending("600519"), stub)
        self.assertEqual(stub.call_args.kwargs["max_workers"], 12)

    def test_prewarm_env_over_limit_is_clamped(self):
        stub = mock.Mock(return_value=dict(_OK_RESULT))
        with mock.patch.dict(os.environ, {ENV: "99"}):
            _run(_pending("600519"), stub)
        self.assertEqual(stub.call_args.kwargs["max_workers"], 16)

    def test_result_dict_is_logged_with_counts(self):
        stub = mock.Mock(return_value=dict(_OK_RESULT))
        bars = mock.Mock()
        with self.assertLogs("backend.engine.screener", level="INFO") as cm:
            _run(_pending("600519", "000001"), stub, bars)
        output = "\n".join(cm.output)
        self.assertIn("复核池预热 2 只", output)
        self.assertIn("新闻 2 只", output)
        self.assertIn("scored=1", output)
        self.assertIn("failed=1", output)
        self.assertIn("timeout=0", output)
        bars.assert_called_once()

    def test_prewarm_failure_warns_and_keeps_going(self):
        stub = mock.Mock(side_effect=RuntimeError("东财超时"))
        bars = mock.Mock()
        with self.assertLogs("backend.engine.screener", level="WARNING") as cm:
            _run(_pending("600519", "000001"), stub, bars)   # 不抛就是通过
        output = "\n".join(cm.output)
        self.assertIn("Qbot 复核新闻预热失败", output)
        self.assertIn("东财超时", output)
        bars.assert_called_once()        # 新闻挂了，K 线照预取

    def test_non_dict_result_counts_all_codes(self):
        stub = mock.Mock(return_value=None)    # 旧版 / 桩：没有返回字典
        with self.assertLogs("backend.engine.screener", level="INFO") as cm:
            _run(_pending("600519", "000001", "600000"), stub)
        output = "\n".join(cm.output)
        self.assertIn("新闻 3 只", output)     # 回退到 len(codes)
        self.assertIn("scored=None", output)   # 拿不到统计就如实显示未知

    def test_empty_pending_skips_network(self):
        stub = mock.Mock(return_value=dict(_OK_RESULT))
        bars = mock.Mock()
        _run([], stub, bars)
        stub.assert_not_called()
        bars.assert_not_called()

    def test_duplicate_codes_are_warmed_once(self):
        stub = mock.Mock(return_value=dict(_OK_RESULT))
        _run([(0, "600519", "stock"), (1, "600519", "etf")], stub)
        codes = stub.call_args.args[0]
        self.assertEqual(codes, ["600519"])


if __name__ == "__main__":
    unittest.main()
