"""LLM 新闻批量研判的批间并发。

生产 cProfile（2026-11-04）：run_screening('sim') 118.3s，其中
`_apply_llm_news_assessment` 32.7s —— 15 只候选拆成 2 批，两次
`ChatOpenAI.invoke` 各 15.2s，串行跑满 30.4s。批与批之间没有数据依赖，可以
并发；但单批内的 prompt 必须逐字不变（把两批并成一个 prompt 会改变输出语义）。

这里钉住这些行为：
- 2 批各睡 0.2s，墙钟必须接近 0.2s 而不是 0.4s（并发生效）；
- 结果顺序仍按输入批次顺序（并发完成顺序不定）；
- 单批失败只降级那一批，其余照常返回，整体不抛；
- `QT_NEWS_LLM_WORKERS` 的坏值/越界值回退默认，单批不建线程池；
- 并发结果与「串行伪实现」逐字段相等。
"""
import json
import os
import re
import time
import unittest
from unittest import mock

from backend.engine import news_sentiment as ns


def _cand(code: str, n: int = 2) -> dict:
    return {
        "code": code,
        "name": f"标的{code}",
        "news_headlines": [
            {"title": f"{code} 新闻 {i}", "time": "2026-11-04 09:00:00"}
            for i in range(n)
        ],
    }


_CODE_IN_PROMPT = re.compile(r"【(\d{6})\s")


def _codes_in(prompt: str) -> list[str]:
    """从 prompt 里按出现顺序抠出本批的 6 位代码。"""
    return _CODE_IN_PROMPT.findall(prompt)


def _response_for(prompt: str) -> str:
    """按 prompt 里出现的标的顺序，造一份合法的 LLM 返回。"""
    items = [
        {
            "code": code,
            "sentiment": "偏多" if i % 2 == 0 else "中性",
            "risk_flag": False,
            "summary": f"{code} 简报",
        }
        for i, code in enumerate(_codes_in(prompt))
    ]
    return json.dumps(items, ensure_ascii=False)


class ParallelBatchesTest(unittest.TestCase):
    def test_two_slow_batches_run_concurrently_and_keep_order(self):
        candidates = [_cand(f"51{i:04d}") for i in range(ns._NEWS_BATCH_SIZE + 1)]
        calls: list[str] = []

        def slow_llm(prompt):
            calls.append(prompt)
            time.sleep(0.2)
            return _response_for(prompt)

        with mock.patch.dict(os.environ, {"QT_NEWS_LLM_WORKERS": "2"}), \
                mock.patch.object(ns, "_call_news_llm", side_effect=slow_llm):
            t0 = time.perf_counter()
            result = ns.llm_batch_news_assessment(candidates)
            elapsed = time.perf_counter() - t0

        self.assertEqual(len(calls), 2, "9 只标的必须拆成 2 批、每批一次调用")
        self.assertLess(elapsed, 0.35,
                        f"2 批各 sleep 0.2s，串行约 0.4s；实际 {elapsed:.3f}s")
        self.assertEqual(list(result), [c["code"] for c in candidates],
                         "结果顺序必须与输入批次顺序一致")

    def test_one_batch_failure_degrades_only_that_batch(self):
        candidates = [_cand(f"51{i:04d}") for i in range(ns._NEWS_BATCH_SIZE + 1)]
        failed_code = candidates[-1]["code"]

        def flaky_llm(prompt):
            if failed_code in _codes_in(prompt):
                raise RuntimeError("上游 429 限流 " + "x" * 300)
            return _response_for(prompt)

        with mock.patch.object(ns, "_call_news_llm", side_effect=flaky_llm), \
                self.assertLogs("backend.engine.news_sentiment", level="WARNING") as logs:
            result = ns.llm_batch_news_assessment(candidates)

        self.assertNotIn(failed_code, result)
        self.assertEqual(len(result), ns._NEWS_BATCH_SIZE,
                         "另一批的 8 只必须照常返回")
        joined = "\n".join(logs.output)
        self.assertIn("RuntimeError", joined, "失败 warning 必须带异常类型")
        self.assertIn("上游 429 限流", joined)
        self.assertNotIn("x" * 201, joined, "异常消息必须截断到 200 字符")

    def test_all_batches_failing_returns_empty_without_raising(self):
        candidates = [_cand(f"51{i:04d}") for i in range(ns._NEWS_BATCH_SIZE + 1)]
        with mock.patch.object(ns, "_call_news_llm",
                               side_effect=TimeoutError("timed out")):
            result = ns.llm_batch_news_assessment(candidates)
        self.assertEqual(result, {}, "全部失败按原语义返回空 dict，不向上抛")

    def test_bad_worker_env_falls_back_to_default_without_raising(self):
        candidates = [_cand("510050")]
        for raw in ("0", "-1", "abc", "99", "", "2.5"):
            with self.subTest(raw=raw), \
                    mock.patch.dict(os.environ, {"QT_NEWS_LLM_WORKERS": raw}), \
                    mock.patch.object(ns, "_call_news_llm", return_value="[]"):
                self.assertEqual(ns._resolve_news_llm_workers(5),
                                 ns._NEWS_LLM_DEFAULT_WORKERS,
                                 f"{raw!r} 必须回退默认 2")
                self.assertEqual(ns.llm_batch_news_assessment(candidates), {})

    def test_valid_worker_env_is_honored_and_capped_by_batch_count(self):
        candidates = [_cand("510050")]
        with mock.patch.dict(os.environ, {"QT_NEWS_LLM_WORKERS": "4"}):
            self.assertEqual(ns._resolve_news_llm_workers(5), 4)
            self.assertEqual(ns._resolve_news_llm_workers(2), 2)
        with mock.patch.dict(os.environ, {"QT_NEWS_LLM_WORKERS": "1"}), \
                mock.patch.object(ns, "_call_news_llm", return_value="[]"):
            self.assertEqual(ns._resolve_news_llm_workers(5), 1)
            self.assertEqual(ns.llm_batch_news_assessment(candidates), {})
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("QT_NEWS_LLM_WORKERS", None)
            self.assertEqual(ns._resolve_news_llm_workers(5),
                             ns._NEWS_LLM_DEFAULT_WORKERS)

    def test_single_batch_does_not_create_thread_pool(self):
        payload = json.dumps(
            [{"code": "510050", "sentiment": "偏多",
              "risk_flag": False, "summary": "资金流入"}],
            ensure_ascii=False)
        with mock.patch.object(ns, "_call_news_llm", return_value=payload), \
                mock.patch.object(ns, "ThreadPoolExecutor") as pool:
            result = ns.llm_batch_news_assessment([_cand("510050")])

        pool.assert_not_called()
        self.assertEqual(result, {"510050": {"sentiment": "偏多",
                                             "risk_flag": False,
                                             "summary": "资金流入"}})

    def test_matches_serial_reference_field_by_field(self):
        candidates = [_cand(f"51{i:04d}") for i in range(17)]

        def serial_reference(cands):
            """旧实现的逐字复刻：顺序 for 批 + 同样的解析/合并。"""
            blocks = ns._collect_news_blocks(cands)
            out: dict[str, dict] = {}
            for i in range(0, len(blocks), ns._NEWS_BATCH_SIZE):
                chunk = blocks[i:i + ns._NEWS_BATCH_SIZE]
                codes = [code for code, _ in chunk]
                prompt = ns._build_news_prompt([blk for _, blk in chunk], codes)
                items = ns._parse_news_items(_response_for(prompt))
                for item in items:
                    code = str(item.get("code", "")).split(".")[0].zfill(6)
                    if code not in codes:
                        continue
                    out[code] = {
                        "sentiment": item.get("sentiment", "中性"),
                        "risk_flag": bool(item.get("risk_flag", False)),
                        "summary": str(item.get("summary", ""))[:60],
                    }
            return out

        with mock.patch.dict(os.environ, {"QT_NEWS_LLM_WORKERS": "2"}), \
                mock.patch.object(ns, "_call_news_llm", side_effect=_response_for):
            parallel = ns.llm_batch_news_assessment(candidates)

        serial = serial_reference(candidates)
        self.assertEqual(parallel, serial, "并发结果必须与串行伪实现逐字段相等")
        self.assertEqual(list(parallel), list(serial), "dict 顺序也必须一致")

    def test_timing_log_line(self):
        candidates = [_cand(f"51{i:04d}") for i in range(ns._NEWS_BATCH_SIZE + 1)]
        with mock.patch.dict(os.environ, {"QT_NEWS_LLM_WORKERS": "2"}), \
                mock.patch.object(ns, "_call_news_llm", side_effect=_response_for), \
                self.assertLogs("backend.engine.news_sentiment", level="INFO") as logs:
            ns.llm_batch_news_assessment(candidates)

        line = next(x for x in logs.output if "新闻批量评估：" in x)
        self.assertRegex(
            line,
            r"新闻批量评估：批次=2 并发=2 墙钟=\d+\.\d+s "
            r"单批=\d+\.\d/\d+\.\ds 失败=0")

    def test_headlines_are_collected_before_dispatch_once_per_candidate(self):
        # _HEADLINES_CACHE_TTL 那一层仍由 _collect_news_blocks 在提交线程池之前
        # 串行走 score_news_sentiment，并发只发生在 LLM 调用上，缓存写入路径不变。
        candidates = [{"code": "510050", "name": "50ETF"},
                      {"code": "510300", "name": "300ETF"}]

        def fake_score(code, instrument_type=None):
            return {"headlines": [{"title": "资金净流入", "time": "2026-11-04"}]}

        payload = json.dumps(
            [{"code": "510050", "sentiment": "偏多",
              "risk_flag": False, "summary": "ok"},
             {"code": "510300", "sentiment": "中性",
              "risk_flag": False, "summary": "ok"}],
            ensure_ascii=False)
        with mock.patch.object(ns, "score_news_sentiment",
                               side_effect=fake_score) as score, \
                mock.patch.object(ns, "_call_news_llm", return_value=payload):
            result = ns.llm_batch_news_assessment(candidates)

        self.assertEqual(score.call_count, 2, "每只缺标题的候选只走一次打分入口")
        self.assertEqual([c.args[0] for c in score.call_args_list],
                         ["510050", "510300"], "打分仍按输入顺序、在派发之前完成")
        self.assertEqual(set(result), {"510050", "510300"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
