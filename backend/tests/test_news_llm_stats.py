"""新闻批量研判的可观测性契约（不连库、不联网）。

背景：新闻批量研判每轮 20–46s，是选股链路唯一的固定网络成本；它的质量信号
（批数 / 调用失败 / 解析失败批 / 覆盖 / 墙钟）原先只写在日志里，于是「模型输出
解析失败 → 按无舆情处理」这条静默降级路径没人看得见。

本文件锁住四件事：

1. ``last_news_llm_stats()`` 恰好 7 个键，两个失败计数与汇总日志同源；空输入
   写全 0（不拿上一轮的数字冒充本轮）；重复调用整组替换、返回副本；
2. ``batch_sizes`` 就是 ``_chunk_news_blocks`` 的实际切法；
3. screener 把同一份数字写进 ``summary["news_quality"]`` 并打固定格式日志，
   ``stage_seconds`` 的 6 键结构不变；本轮没跑研判时 summary 里没有这个键；
4. ``_record_news_usage`` 只在两段 usage 都合法时标 ``token_source="provider"``，
   缺一段保持字符估算口径（2026-11-04 审计缺口，这里补一条端到端回归）。

所有网络/落库依赖都是桩：``_call_news_llm`` 返回固定假响应，``llm_usage.record``
只记 kwargs（第 6 组换成只实现 ``insert_one`` 的假库）。
"""
import json
import os
import re
import unittest
from contextlib import ExitStack
from unittest import mock

import pandas as pd

from backend.engine import llm_usage
from backend.engine import news_sentiment as ns
from backend.engine import screener

# 落进 last_news_llm_stats() 的固定键集合（顺序即语义分组，不是 dict 顺序契约）
STATS_KEYS = ("batches", "workers", "scored", "call_failed_batches",
              "parse_failed_batches", "wall_s", "batch_sizes")
# 固定日志格式：批=2 失败=0 解析失败=1 覆盖=112/120 墙钟=28.4s
QUALITY_LOG_RE = re.compile(
    r"^新闻研判质量：批=(\d+) 失败=(\d+) 解析失败=(\d+) "
    r"覆盖=(\d+)/(\d+) 墙钟=(\d+\.\d+)s$")

# run_screening 的固定 6 键结构（news_quality 是并列键，不能塞进这里）
STAGE_KEYS = ("fetch_spot", "prewarm", "scoring", "scoring_eval",
              "llm_news", "total")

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

# 6 只候选的配置：批大小 5（低于 5 会被 _resolve_news_batch_size 回退默认 8）
# → 切 2 批 [5, 1]，第二批单独一只解析失败，正好覆盖「部分成功」。
SIX_CFG = {
    "screening": dict(CFG["screening"], top_n=6, strategy_pool_size=6,
                      max_per_theme=6),
}

# 从 prompt 里认批次标的：新闻块形如「【600000 银行0】\n  - …」
_CODE_IN_PROMPT = re.compile(r"【(\d{6}) ")


def _cand(code: str, n: int = 2) -> dict:
    return {
        "code": code,
        "name": f"标的{code}",
        "news_headlines": [
            {"title": f"{code} 新闻 {i}", "time": "2026-11-04 09:00:00"}
            for i in range(n)
        ],
    }


def _payload(codes) -> str:
    return json.dumps(
        [{"code": c, "sentiment": "偏多", "risk_flag": False, "summary": "ok"}
         for c in codes],
        ensure_ascii=False)


def _fresh_stats() -> None:
    """清空模块级统计，保证「还没跑过 → {}」的前提与用例顺序无关。"""
    with ns._NEWS_LLM_STATS_LOCK:
        ns._LAST_NEWS_LLM_STATS.clear()


class _Recorder:
    """``llm_usage.record`` 的替身：只记 kwargs，不碰数据库。"""

    def __init__(self):
        self.calls: list[dict] = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)


class NewsLlmStatsTest(unittest.TestCase):
    """``llm_batch_news_assessment`` 的统计口径。"""

    def setUp(self):
        _fresh_stats()
        ns._news_usage_skip_until = 0.0
        patcher = mock.patch.object(llm_usage, "record", _Recorder())
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, candidates, *, env=None, fake_llm=None):
        """跑一次研判：``_call_news_llm`` 必须是桩（默认按 prompt 回全量结果）。"""
        if fake_llm is None:
            fake_llm = lambda prompt: _payload(_CODE_IN_PROMPT.findall(prompt))
        with ExitStack() as stack:
            if env:
                stack.enter_context(mock.patch.dict(os.environ, env))
            stack.enter_context(
                mock.patch.object(ns, "_call_news_llm", side_effect=fake_llm))
            return ns.llm_batch_news_assessment(candidates)

    # ① 空输入：全 0 统计，wall_s=0.0、batch_sizes=[]（不拿上一轮冒充）
    def test_empty_candidates_publish_all_zero_stats(self):
        self.assertEqual(ns.last_news_llm_stats(), {}, "还没跑过必须是空 dict")

        with mock.patch.object(ns, "_call_news_llm",
                               side_effect=AssertionError("空输入不该调模型")):
            self.assertEqual(ns.llm_batch_news_assessment([]), {})

        stats = ns.last_news_llm_stats()
        self.assertEqual(set(stats), set(STATS_KEYS))
        self.assertEqual(stats["batch_sizes"], [])
        self.assertEqual(stats["wall_s"], 0.0)
        self.assertIsInstance(stats["wall_s"], float)
        for key in ("batches", "workers", "scored",
                    "call_failed_batches", "parse_failed_batches"):
            self.assertEqual(stats[key], 0, key)

    # ①b 「有候选但没新闻」也走提前返回：同样是全 0，不是上一条统计
    def test_candidates_without_news_publish_all_zero_stats(self):
        self._run([_cand("600000")], env={"QT_NEWS_LLM_BATCH_SIZE": "5"})
        self.assertGreater(ns.last_news_llm_stats()["batches"], 0)

        bad = [{"code": "510050", "name": "上证50", "news_headlines": []}]
        with mock.patch.object(ns, "score_news_sentiment", return_value={}):
            self.assertEqual(ns.llm_batch_news_assessment(bad), {})

        stats = ns.last_news_llm_stats()
        self.assertEqual(stats["batches"], 0)
        self.assertEqual(stats["workers"], 0)
        self.assertEqual(stats["scored"], 0)
        self.assertEqual(stats["batch_sizes"], [])
        self.assertEqual(stats["wall_s"], 0.0)

    # ② 3 批（5/5/2），最后一批两次都不吐 JSON → 解析失败批=1、scored=10
    def test_three_batches_one_parse_failure(self):
        codes = [f"6000{i:02d}" for i in range(12)]
        target = set(codes[-2:])

        def fake_llm(prompt):
            batch = _CODE_IN_PROMPT.findall(prompt)
            if set(batch) == target:
                return "模型今天不想输出 JSON"
            return _payload(batch)

        result = self._run(
            [_cand(c) for c in codes], fake_llm=fake_llm,
            env={"QT_NEWS_LLM_BATCH_SIZE": "5", "QT_NEWS_LLM_WORKERS": "2"})

        stats = ns.last_news_llm_stats()
        self.assertEqual(len(result), 10)
        self.assertNotIn(codes[-1], result)
        self.assertEqual(stats["batches"], 3)
        self.assertEqual(stats["batch_sizes"], [5, 5, 2])
        self.assertEqual(stats["scored"], 10)
        self.assertEqual(stats["parse_failed_batches"], 1)
        self.assertEqual(stats["call_failed_batches"], 0)
        self.assertEqual(stats["workers"], 2)
        self.assertGreaterEqual(stats["wall_s"], 0.0)
        # 覆盖分母 = 送进 prompt 的标的数 = 日志「覆盖=x/y」里的 y
        self.assertEqual(sum(stats["batch_sizes"]), len(codes))

    # ③ 重复调用整组替换（不叠加）+ 返回副本（改返回值不渗回）
    def test_repeat_call_replaces_whole_group_and_returns_copy(self):
        first_codes = [f"6000{i:02d}" for i in range(12)]
        second_codes = [f"6001{i:02d}" for i in range(3)]

        with mock.patch.dict(os.environ, {"QT_NEWS_LLM_BATCH_SIZE": "5"}):
            self._run([_cand(c) for c in first_codes])
            first = ns.last_news_llm_stats()
            self._run([_cand(c) for c in second_codes])
            second = ns.last_news_llm_stats()

        self.assertEqual(first["batches"], 3)
        self.assertEqual(second["batches"], 1)        # 不叠加，整组替换
        self.assertEqual(second["batch_sizes"], [3])
        self.assertEqual(second["scored"], 3)
        self.assertEqual(second["workers"], 1)
        self.assertNotIn("call_failed_batches",
                         set(second) - set(STATS_KEYS), "键集合固定")

        # 改返回值（含 batch_sizes 列表）不渗回模块状态
        second["batches"] = 999
        second["batch_sizes"].append(999)
        third = ns.last_news_llm_stats()
        self.assertEqual(third["batches"], 1)
        self.assertEqual(third["batch_sizes"], [3])
        self.assertIsNot(first, second)
        self.assertIsNot(second["batch_sizes"], third["batch_sizes"])

    # ④ batch_sizes 与 _chunk_news_blocks 的切法一致（默认/自定义/超大批）
    def test_batch_sizes_match_chunker(self):
        codes = [f"6000{i:02d}" for i in range(12)]
        candidates = [_cand(c) for c in codes]
        blocks = ns._collect_news_blocks(candidates)
        self.assertEqual(len(blocks), len(codes))

        for size, expected in ((5, [5, 5, 2]), (8, [8, 4]), (200, [12])):
            with self.subTest(size=size):
                self._run(candidates,
                          env={"QT_NEWS_LLM_BATCH_SIZE": str(size)})
                stats = ns.last_news_llm_stats()
                chunks = ns._chunk_news_blocks(blocks, size)
                self.assertEqual(stats["batch_sizes"],
                                 [len(chunk) for chunk in chunks])
                self.assertEqual(stats["batch_sizes"], expected)
                self.assertEqual(stats["batches"], len(chunks))


def _frame(n: int = 3):
    """n 只主板银行股：能过门槛、名称里没有 ST/N/C，且都带新闻标题。"""
    return pd.DataFrame([
        {"code": f"60000{i}", "name": f"银行{i}", "price": 10.0 + i,
         "pct_chg": 1.0, "amount": 1.0e9, "vol_ratio": 2.0,
         "pe": 10.0, "pb": 1.0, "score": 0.7, "_rel_strength": 0.6,
         "news_headlines": [{"title": f"60000{i} 新闻 0",
                             "time": "2026-11-04 09:00:00"}]}
        for i in range(n)
    ])


class ScreenerNewsQualityTest(unittest.TestCase):
    """``summary["news_quality"]`` 的写入与日志格式（整轮 run_screening）。"""

    def setUp(self):
        _fresh_stats()
        ns._news_usage_skip_until = 0.0

    def _run(self, *, llm_stage=None, cfg=None, n=3):
        """跑一轮 run_screening；除新闻研判外的行情/账户/落库全部换成桩。"""
        frame = _frame(n)
        cfg = CFG if cfg is None else cfg
        saved = []
        self.last_saved = saved

        def fake_scoring(df, max_rows, *, timing=None):
            if timing is not None:
                timing["wall_s"] = 0.0
                timing["prewarm_s"] = 0.0
                timing["eval_wall_s"] = 0.0
            return df

        def fake_insert(doc, strict=False):
            saved.append(doc)
            return "test-id"

        with ExitStack() as stack:
            def patch(name, **kwargs):
                return stack.enter_context(
                    mock.patch.object(screener, name, **kwargs))

            stack.enter_context(
                mock.patch("backend.config.get_config", return_value=cfg))
            stack.enter_context(
                mock.patch("backend.db.get_db", return_value=None))
            patch("_fetch_spot_data", side_effect=lambda enabled: frame.copy())
            patch("_load_account_context",
                  return_value=screener.AccountContext(
                      "sim", False, error="测试桩：不读账户"))
            patch("_save_universe_amounts", return_value=0)
            patch("_backfill_amount_from_bars", side_effect=lambda df: df)
            patch("_record_breadth", return_value=None)
            patch("_alert_no_candidates", return_value=None)
            patch("_apply_rel_strength", side_effect=lambda df: df)
            patch("_apply_qbot_strategy_scores", side_effect=fake_scoring)
            patch("_apply_news_sentiment_scores", side_effect=lambda df, n: df)
            patch("_apply_recent_signal_conflicts",
                  side_effect=lambda df, mode: df)
            patch("_current_regime",
                  return_value={"regime": "neutral",
                                "allow_buy_broad": True})
            patch("_resolve_no_candidates", return_value=None)
            patch("_insert_screening_doc", side_effect=fake_insert)
            if llm_stage is not None:
                patch("_apply_llm_news_assessment", side_effect=llm_stage)
            return screener.run_screening(
                mode="sim", save=True, return_result=True), saved

    # ⑤ 真跑 _apply_llm_news_assessment：summary 有 news_quality、日志固定格式
    def test_news_quality_written_to_summary_and_logged(self):
        target = {"600005"}       # 第 2 批只有这一只，两次都不吐 JSON

        def fake_llm(prompt):
            batch = _CODE_IN_PROMPT.findall(prompt)
            if set(batch) == target:
                return "模型今天不想输出 JSON"
            return _payload(batch)

        with mock.patch.dict(os.environ, {"QT_NEWS_LLM_BATCH_SIZE": "5",
                                          "QT_NEWS_LLM_WORKERS": "2"}), \
                mock.patch.object(ns, "_call_news_llm",
                                  side_effect=fake_llm), \
                mock.patch.object(llm_usage, "record", _Recorder()), \
                self.assertLogs("backend.engine.screener",
                                level="INFO") as captured:
            doc, saved = self._run(cfg=SIX_CFG, n=6)

        self.assertTrue(saved, "成功路径必须落库（桩只挡 IO）")
        quality = doc["summary"]["news_quality"]
        self.assertEqual(set(quality), set(STATS_KEYS))
        self.assertEqual(quality["batches"], 2)
        self.assertEqual(quality["batch_sizes"], [5, 1])
        self.assertEqual(quality["scored"], 5)
        self.assertEqual(quality["call_failed_batches"], 0)
        self.assertEqual(quality["parse_failed_batches"], 1)
        self.assertEqual(quality["workers"], 2)
        self.assertIsInstance(quality["wall_s"], float)
        self.assertGreaterEqual(quality["wall_s"], 0.0)
        # 落库文档与返回值是同一份数字
        self.assertEqual(saved[0]["summary"]["news_quality"], quality)
        # stage_seconds 仍是 6 键，news_quality 是并列键而不是塞进去
        stage = doc["summary"]["stage_seconds"]
        self.assertEqual(set(stage), set(STAGE_KEYS))
        self.assertNotIn("news_quality", stage)

        lines = [r.getMessage() for r in captured.records
                 if r.getMessage().startswith("新闻研判质量：")]
        self.assertEqual(len(lines), 1, lines)
        match = QUALITY_LOG_RE.match(lines[0])
        self.assertIsNotNone(match, lines[0])
        batches, failed, parse_failed, covered, total, wall = match.groups()
        self.assertEqual((batches, failed, parse_failed),
                         ("2", "0", "1"))
        self.assertEqual((covered, total), ("5", "6"))
        self.assertEqual(wall, "%.1f" % quality["wall_s"])

    # ⑤b 本轮没跑研判（阶段被替换）→ summary 里没有 news_quality
    def test_no_assessment_means_no_news_quality_key(self):
        doc, _ = self._run(llm_stage=lambda df: df)
        self.assertNotIn("news_quality", doc["summary"])
        self.assertEqual(set(doc["summary"]["stage_seconds"]), set(STAGE_KEYS))


class _FakeCollection:
    def __init__(self):
        self.docs: list[dict] = []

    def insert_one(self, doc):
        self.docs.append(doc)


class _FakeDB:
    """只实现 ``db[COLL].insert_one(doc)`` 的假库。"""

    def __init__(self):
        self.collection = _FakeCollection()

    def __getitem__(self, name):
        return self.collection


class NewsUsageTokenSourceTest(unittest.TestCase):
    """审计缺口回归：两段 usage 齐全才标 provider，缺一段仍是估算。"""

    PROMPT = "新闻批量研判提示词"
    CONTENT = "[]"

    def setUp(self):
        ns._news_usage_skip_until = 0.0

    def _write(self, usage) -> dict:
        db = _FakeDB()
        with mock.patch.object(llm_usage, "get_db", return_value=db):
            ns._record_news_usage(
                self.PROMPT, self.CONTENT, 42, attempt=1, batch_size=3,
                batch_index=0, ok=True, usage=usage)
        self.assertEqual(len(db.collection.docs), 1)
        return db.collection.docs[0]

    # ⑥ 两段齐全 → 落库就是 provider 真值
    def test_complete_usage_is_labeled_provider(self):
        doc = self._write({"prompt_tokens": 10, "completion_tokens": 5})
        self.assertEqual(doc["token_source"], "provider")
        self.assertEqual(doc["prompt_tokens"], 10)
        self.assertEqual(doc["completion_tokens"], 5)
        self.assertEqual(doc["total_tokens"], 15)

    # ⑥ 缺一段 → 保持估算口径，绝不冒充 provider
    def test_partial_usage_stays_on_the_estimate(self):
        doc = self._write({"prompt_tokens": 10})
        self.assertNotIn("token_source", doc)
        self.assertNotEqual(doc.get("token_source"), "provider")
        self.assertEqual(doc["prompt_tokens"],
                         llm_usage.estimate_tokens(len(self.PROMPT)))
        self.assertEqual(doc["completion_tokens"],
                         llm_usage.estimate_tokens(len(self.CONTENT)))


if __name__ == "__main__":
    unittest.main()
