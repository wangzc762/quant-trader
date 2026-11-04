"""选股阶段耗时写进 `summary["stage_seconds"]` 的契约测试（不连库、不联网）。

背景：盘前真实运行不走 `backend/scripts/screening_profile.py`（那是独立探针 CLI），
阶段耗时只能靠人翻日志。现在 `run_screening` 自己计时，把本轮各阶段墙钟写进
落库文档的 summary，并汇总打一条「选股阶段：…」info 行。

本文件锁住的契约：
1. 只有「成功产出候选」的路径才写 `stage_seconds`，恰好 6 个键、值全是 float/None；
2. `prewarm` 是 `scoring` 的子区间 → 另给 `scoring_eval = scoring - prewarm`；
3. 日志行格式固定（可 grep），None 打 "None" 而不是 0；
4. 阶段抛异常：该键记 None、异常原样抛出、整体按原逻辑失败（不造半个键）；
5. 每轮独立计时，重复调用不串值；
6. 纯观测：新代码不新增任何网络依赖。

联网/落库/读库的阶段一律换成桩：不连 MySQL/Mongo、不连 AkShare。
"""
import re
import time
import unittest
from contextlib import ExitStack
from unittest import mock

import pandas as pd

from backend.engine import screener

# 落库 dict 的固定键集合（前四个是并列墙钟，total 是全程墙钟）
STAGE_KEYS = ("fetch_spot", "prewarm", "scoring", "scoring_eval", "llm_news", "total")
# 日志里出现的键（scoring_eval 是派生值，不单独打）
LOG_KEYS = ("fetch_spot", "prewarm", "scoring", "llm_news", "total")

# 固定日志格式：一位小数的秒数或 None，顺序固定
STAGE_LOG_RE = re.compile(
    r"^选股阶段：fetch_spot=(\d+\.\d+|None)s "
    r"prewarm=(\d+\.\d+|None)s "
    r"scoring=(\d+\.\d+|None)s "
    r"llm_news=(\d+\.\d+|None)s "
    r"total=(\d+\.\d+|None)s$")

CFG = {
    "screening": {
        "enabled": True,
        "instrument_types": ["stock"],
        "min_amount": 5e7,
        "min_pct_chg": -8.0,
        "max_pct_chg": 8.0,
        "min_volume_ratio": 1.2,
        "top_n": 3,
        "strategy_pool_size": 3,
    },
}


def _frame():
    """3 只主板银行股：能过门槛，名称里没有 ST/N/C。"""
    return pd.DataFrame([
        {"code": f"60000{i}", "name": f"银行{i}", "price": 10.0 + i,
         "pct_chg": 1.0, "amount": 1.0e9, "vol_ratio": 2.0,
         "pe": 10.0, "pb": 1.0, "score": 0.7, "_rel_strength": 0.6}
        for i in range(3)
    ])


def _boom():
    raise RuntimeError("阶段炸了")


class StageSecondsTest(unittest.TestCase):
    """`run_screening` 的计时口径；所有依赖都是桩。"""

    def _run(self, *, fetch_sleep=0.0, scoring_sleep=0.0, llm_sleep=0.0,
             prewarm_s=0.05, fetch=None, scoring=None, llm=None,
             frame=None, save=True, cfg=None):
        """跑一轮 run_screening：行情/评分/LLM/账户/落库全部换成本地桩。"""
        frame = _frame() if frame is None else frame
        cfg = CFG if cfg is None else cfg
        saved = []
        self.last_saved = saved

        def fake_fetch(enabled_types):
            time.sleep(fetch_sleep)
            return frame.copy() if fetch is None else fetch(enabled_types)

        def fake_scoring(df, max_rows, *, timing=None):
            time.sleep(scoring_sleep)
            if timing is not None:
                # 真实函数在 `_record_stats` 里回填这三项；这里模拟同样的出参。
                timing["wall_s"] = scoring_sleep
                timing["prewarm_s"] = prewarm_s
                timing["eval_wall_s"] = max(scoring_sleep - prewarm_s, 0.0)
            return df if scoring is None else scoring(df, max_rows)

        def fake_llm(df):
            time.sleep(llm_sleep)
            return df if llm is None else llm(df)

        def fake_insert(doc, strict=False):
            saved.append(doc)
            return "test-id"

        with ExitStack() as stack:
            def patch(name, **kwargs):
                return stack.enter_context(mock.patch.object(screener, name, **kwargs))

            stack.enter_context(mock.patch("backend.config.get_config",
                                           return_value=cfg))
            stack.enter_context(mock.patch("backend.db.get_db", return_value=None))
            patch("_fetch_spot_data", side_effect=fake_fetch)
            patch("_load_account_context",
                  return_value=screener.AccountContext("sim", False,
                                                       error="测试桩：不读账户"))
            patch("_save_universe_amounts", return_value=0)
            patch("_backfill_amount_from_bars", side_effect=lambda df: df)
            patch("_record_breadth", return_value=None)
            patch("_alert_no_candidates", return_value=None)
            patch("_apply_rel_strength", side_effect=lambda df: df)
            patch("_apply_qbot_strategy_scores", side_effect=fake_scoring)
            patch("_apply_news_sentiment_scores", side_effect=lambda df, n: df)
            patch("_apply_llm_news_assessment", side_effect=fake_llm)
            patch("_apply_recent_signal_conflicts", side_effect=lambda df, m: df)
            patch("_current_regime",
                  return_value={"regime": "neutral", "allow_buy_broad": True})
            patch("_resolve_no_candidates", return_value=None)
            patch("_insert_screening_doc", side_effect=fake_insert)
            doc = screener.run_screening(mode="sim", save=save, return_result=True)
        return doc, saved

    def _stage(self, doc):
        return doc["summary"]["stage_seconds"]

    # ① 形状：6 个键，值全是 float
    def test_success_summary_has_six_float_keys(self):
        doc, saved = self._run(fetch_sleep=0.01, scoring_sleep=0.06,
                               prewarm_s=0.02, llm_sleep=0.01)
        self.assertTrue(saved, "成功路径必须落库（桩只挡 IO）")
        stage = self._stage(saved[0])
        self.assertEqual(set(stage), set(STAGE_KEYS))
        for key in STAGE_KEYS:
            self.assertIsInstance(stage[key], float, f"{key}={stage[key]!r}")
            self.assertGreaterEqual(stage[key], 0.0)
        # 落库文档和返回值是同一份数字（summary 在落库前写入）
        self.assertEqual(self._stage(doc), stage)
        # total 是全程墙钟，不会小于任何一个并列阶段
        for key in ("fetch_spot", "scoring", "llm_news"):
            self.assertGreaterEqual(stage["total"], stage[key], key)

    # ② 语义：prewarm 是 scoring 的子区间，scoring_eval 必须相减得到
    def test_scoring_eval_is_scoring_minus_prewarm(self):
        doc, _ = self._run(scoring_sleep=0.12, prewarm_s=0.05)
        stage = self._stage(doc)
        self.assertAlmostEqual(stage["scoring_eval"],
                               stage["scoring"] - stage["prewarm"], delta=0.05)
        self.assertLess(stage["prewarm"], stage["scoring"])
        self.assertGreater(stage["scoring_eval"], 0.0)

    # ③ 日志：一条固定格式的 info 行，数字与 summary 一致
    def test_stage_log_line_is_grep_able(self):
        with self.assertLogs("backend.engine.screener", level="INFO") as captured:
            doc, _ = self._run(fetch_sleep=0.02, scoring_sleep=0.02, llm_sleep=0.02)
        lines = [r.getMessage() for r in captured.records
                 if r.getMessage().startswith("选股阶段：")]
        self.assertEqual(len(lines), 1, lines)
        match = STAGE_LOG_RE.match(lines[0])
        self.assertIsNotNone(match, lines[0])
        stage = self._stage(doc)
        for key, printed in zip(LOG_KEYS, match.groups()):
            self.assertEqual(printed, "%.1f" % stage[key], key)

    # ④ 失败语义：该键记 None、异常原样抛出、整体失败且不落库（不造半个键）
    def test_failing_stage_records_none_and_keeps_others(self):
        times = {}
        with self.assertRaises(RuntimeError):
            screener._time_stage(times, "scoring", _boom)
        self.assertIsNone(times["scoring"])

        # 缺项在汇总 dict 里仍是 6 个键：值是 None，派生值也不编
        stage = screener._stage_seconds_summary(
            {"fetch_spot": 1.0, "prewarm": None, "scoring": 2.0,
             "llm_news": None, "total": 3.5})
        self.assertEqual(set(stage), set(STAGE_KEYS))
        self.assertIsNone(stage["prewarm"])
        self.assertIsNone(stage["scoring_eval"])
        self.assertIsNone(stage["llm_news"])
        self.assertEqual(stage["fetch_spot"], 1.0)
        self.assertEqual(stage["total"], 3.5)

        def _raise(df, max_rows):
            raise RuntimeError("评分炸了")

        with self.assertLogs("backend.engine.screener", level="INFO") as captured:
            with self.assertRaises(RuntimeError):
                self._run(scoring=_raise)
        self.assertEqual(self.last_saved, [], "失败路径不落库，也就不可能有 stage_seconds")
        self.assertFalse([r for r in captured.records
                          if r.getMessage().startswith("选股阶段：")],
                         "失败路径不该打汇总行（那是半个键）")

    # ⑤ 独立：第二轮的数字覆盖第一轮，不串值
    def test_two_runs_do_not_share_values(self):
        first, _ = self._run(fetch_sleep=0.0, llm_sleep=0.0)
        second, _ = self._run(fetch_sleep=0.1, llm_sleep=0.15)
        a, b = self._stage(first), self._stage(second)
        self.assertIsNot(a, b)
        self.assertLess(a["llm_news"], 0.1)
        self.assertGreaterEqual(b["llm_news"], 0.1)
        self.assertGreater(b["fetch_spot"], a["fetch_spot"])
        self.assertLessEqual(a["total"], b["total"])

    # 零候选只跑了 fetch 一段：不写 stage_seconds（不造半个键）
    def test_no_candidates_path_has_no_stage_seconds(self):
        cfg = {"screening": dict(CFG["screening"], min_amount=1e12)}
        doc, saved = self._run(cfg=cfg)
        self.assertEqual(doc["result_status"], "no_candidates")
        self.assertTrue(saved)
        self.assertNotIn("stage_seconds", saved[0]["summary"])

    # 真实评分函数也回填 timing（run_screening 的 prewarm 就取这一份，不另计时）
    def test_real_scoring_reports_timing(self):
        timing = {}
        screener._apply_qbot_strategy_scores(pd.DataFrame(), 5, timing=timing)
        self.assertIn("wall_s", timing)
        self.assertIsNone(timing["prewarm_s"], "空池没预热，不能编一个 0 墙钟")
        self.assertIn("eval_wall_s", timing)
        self.assertEqual(screener._prewarm_seconds_from_scoring(timing), 0.0)

    # ⑥ 纯观测：新代码（helper + 整轮选股）不建连接，封死 socket 也照跑
    def test_stage_timing_adds_no_network(self):
        with mock.patch("socket.socket",
                        side_effect=AssertionError("计时不该建连接")):
            times = {}
            self.assertEqual(
                screener._time_stage(times, "fetch_spot", lambda: "ok"), "ok")
            self.assertIsInstance(times["fetch_spot"], float)
            stage = screener._stage_seconds_summary(
                {"fetch_spot": times["fetch_spot"], "prewarm": 0.0,
                 "scoring": 1.0, "llm_news": 2.0, "total": 3.0})
            self.assertEqual(set(stage), set(STAGE_KEYS))
            screener._log_stage_seconds(stage)
            doc, _ = self._run(fetch_sleep=0.0)
        self.assertEqual(len(self._stage(doc)), 6)


if __name__ == "__main__":
    unittest.main()
