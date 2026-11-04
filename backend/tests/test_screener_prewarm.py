"""复核池「先预热、后并行」的回归测试。

背景：`_apply_qbot_strategy_scores` 之前是 4 路线程直接跑 `evaluate_symbol`。
冷缓存时每只标的都要自己去拉 K 线/新闻，4 路并发只是把「等网络」叠在一起
（实测 20 只 16.87s、40 只更慢）。改法是进线程池之前先对复核池做两批预热，
把网络大头挪出并发段，之后 4 路只做纯 CPU 的因子计算。

这里钉住三件事：

1. 预热只针对「本次真的要算的行」：signals 已是 list 的旧行不预取 —— 否则
   上游算过的标的会被重新联网一遍，预热反而变慢；
2. 预热失败不能传染：新闻/K 线接口不可用时照常算分、照常填满，只是慢一点；
3. 顺序必须是「先预热、后并行」：并发段里再拉网络就失去这次改动的意义；
4. 预热只在 pending 非空时发生，并且留一行 info（只数 + 新闻/K 线只数 + 耗时），
   失败时 warning 带口径与只数、不逐只刷屏。

预热是延迟 import（`from backend.engine.news_sentiment import prewarm`），
所以桩打在**源模块**上：`backend.engine.news_sentiment.prewarm` /
`backend.engine.qbot_strategies.prefetch_bars`。
"""
import unittest
from datetime import date, timedelta
from unittest import mock

import pandas as pd

from backend.engine import screener


def _frame(n: int = 3) -> pd.DataFrame:
    """复核池 DataFrame：列与线上一致，signals 为空（= 还没算过）。"""
    types = ["stock", "etf", "stock"]
    return pd.DataFrame([
        {"code": f"{i + 1:06d}", "name": f"S{i + 1}", "_itype": types[i % 3],
         "score": 0.5 + 0.01 * i, "qbot_strategy_signals": None}
        for i in range(n)
    ])


def _fake_result(i: int) -> dict:
    return {"score": 0.5 + 0.01 * i, "summary": "s",
            "signals": [{"name": "均线/EMA", "vote": 1}],
            "model_extensions": {}, "coverage": 0.9}


def _fake_eval(code, instrument_type=None):
    return _fake_result(int(code) - 1)


class QbotReviewPrewarmTest(unittest.TestCase):
    """复核池预热：范围、失败隔离、与并行段的先后顺序。"""

    def test_prewarm_covers_only_unscored_rows(self):
        df = _frame(3)
        # 第 0 行上游已经算过（signals 是 list）：不该再进预热名单。
        df.at[0, "qbot_strategy_signals"] = [{"name": "旧结果", "vote": 1}]
        df.at[0, "qbot_strategy_score"] = 0.66

        news = mock.Mock(return_value={"requested": 2})
        bars = mock.Mock(return_value=None)
        with mock.patch("backend.engine.news_sentiment.prewarm", news), \
                mock.patch("backend.engine.qbot_strategies.prefetch_bars", bars), \
                mock.patch("backend.engine.qbot_strategies.evaluate_symbol",
                           side_effect=_fake_eval):
            out = screener._apply_qbot_strategy_scores(df, 3)

        self.assertEqual(news.call_count, 1, "新闻预热只调一次（批量的，不是逐只）")
        news_codes = list(news.call_args.args[0])
        self.assertEqual(news_codes, ["000002", "000003"],
                         "只预热未算过的行，已算过的 000001 不能出现在名单里")
        self.assertEqual(news.call_args.args[1], {"000002": "etf", "000003": "stock"},
                         "第二个参数要带 {code: 口径} 映射，ETF 才不会按个股口径抓新闻")

        self.assertEqual(bars.call_count, 1, "K 线预取同样只调一次")
        self.assertEqual(list(bars.call_args.args[0]), news_codes)
        today = date.today()
        self.assertEqual(bars.call_args.args[1],
                         (today - timedelta(days=200)).strftime("%Y-%m-%d"),
                         "K 线起点取最近 200 个自然日")
        self.assertEqual(bars.call_args.args[2], today.strftime("%Y-%m-%d"))
        self.assertIsNone(bars.call_args.args[3],
                          "instrument_type 传 None：个股/ETF 都要能预取")

        # 已算过的行保持原值，没被重算。
        self.assertAlmostEqual(float(out.at[0, "qbot_strategy_score"]), 0.66, places=6)
        self.assertEqual(out.at[0, "qbot_strategy_signals"],
                         [{"name": "旧结果", "vote": 1}])

    def test_prewarm_failure_keeps_scoring(self):
        """两处预热都抛异常：函数不能抛，分数照常填满。"""
        df = _frame(3)

        def boom(*_args, **_kwargs):
            raise RuntimeError("接口不可用")

        with mock.patch("backend.engine.news_sentiment.prewarm", side_effect=boom), \
                mock.patch("backend.engine.qbot_strategies.prefetch_bars",
                           side_effect=boom), \
                mock.patch("backend.engine.qbot_strategies.evaluate_symbol",
                           side_effect=_fake_eval), \
                mock.patch.object(screener.logger, "warning") as log_warn:
            out = screener._apply_qbot_strategy_scores(df, 3)

        for i in range(3):
            self.assertFalse(pd.isna(out.iloc[i]["qbot_strategy_score"]),
                             f"第 {i} 行没被填上：预热失败不能拖垮评分")
            self.assertAlmostEqual(float(out.iloc[i]["qbot_strategy_score"]),
                                   0.5 + 0.01 * i, places=6)
            self.assertIsInstance(out.iloc[i]["qbot_strategy_signals"], list)

        warned = [c for c in log_warn.call_args_list
                  if c.args and "不影响评分" in str(c.args[0])]
        self.assertEqual(len(warned), 2,
                         "新闻/K 线两处失败各记一条 warning，且不向上抛")
        for call in warned:
            self.assertEqual(call.args[1], 3, "warning 要带「多少只」，不要逐只刷屏")
            self.assertEqual(call.args[2], "etf/stock", "warning 要带 instrument type")

    def test_prewarm_logs_info_line(self):
        """预热成功要留一行 info：生产日志得能看出预热真的做了事。"""
        df = _frame(3)
        with mock.patch("backend.engine.news_sentiment.prewarm",
                        return_value={"requested": 3}), \
                mock.patch("backend.engine.qbot_strategies.prefetch_bars",
                           return_value=None), \
                mock.patch("backend.engine.qbot_strategies.evaluate_symbol",
                           side_effect=_fake_eval), \
                mock.patch.object(screener.logger, "info") as log_info:
            screener._apply_qbot_strategy_scores(df, 3)

        msgs = [c for c in log_info.call_args_list
                if c.args and str(c.args[0]).startswith("复核池预热")]
        self.assertEqual(len(msgs), 1, "一次预热只记一条 info，不逐只刷")
        self.assertEqual(msgs[0].args[1:], (3, 3, 3, mock.ANY, mock.ANY, mock.ANY, mock.ANY),
                         "日志参数：预热的只数 + 新闻/K线各自只数 + 总耗时 + 新闻 scored/failed/timeout")

    def test_prewarm_runs_before_parallel_eval(self):
        """顺序：先新闻预热、再 K 线预取、最后才是并发评分。"""
        df = _frame(3)
        order = []

        def fake_news(*_args, **_kwargs):
            order.append("news")

        def fake_bars(*_args, **_kwargs):
            order.append("bars")

        def fake_eval(code, instrument_type=None):
            order.append(f"eval:{code}")
            return _fake_result(int(code) - 1)

        with mock.patch("backend.engine.news_sentiment.prewarm", fake_news), \
                mock.patch("backend.engine.qbot_strategies.prefetch_bars", fake_bars), \
                mock.patch("backend.engine.qbot_strategies.evaluate_symbol",
                           side_effect=fake_eval):
            screener._apply_qbot_strategy_scores(df, 3)

        self.assertEqual(order[:2], ["news", "bars"],
                         f"必须先预热后并行，实际顺序 {order}")
        self.assertTrue(all(item.startswith("eval:") for item in order[2:]),
                        f"预热之后只该剩评分调用，实际顺序 {order}")
        self.assertEqual(sorted(order[2:]), ["eval:000001", "eval:000002", "eval:000003"])

    def test_no_prewarm_when_all_rows_scored(self):
        """整池都算过：pending 为空，一次网络预热都不该发生。"""
        df = _frame(2)
        for i in range(2):
            df.at[i, "qbot_strategy_signals"] = [{"name": "旧结果", "vote": 1}]
            df.at[i, "qbot_strategy_score"] = 0.66

        news = mock.Mock()
        bars = mock.Mock()
        with mock.patch("backend.engine.news_sentiment.prewarm", news), \
                mock.patch("backend.engine.qbot_strategies.prefetch_bars", bars), \
                mock.patch("backend.engine.qbot_strategies.evaluate_symbol") as eval_mock:
            screener._apply_qbot_strategy_scores(df, 2)

        news.assert_not_called()
        bars.assert_not_called()
        eval_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
