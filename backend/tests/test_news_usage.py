"""新闻批量研判的用量台账（llm_usage.record）测试。

覆盖三件事：
1. 每一次 LLM 尝试（含重试）都写一条台账，字段取自真实调用；
2. 计量是旁路：``llm_usage.record`` 自己抛异常也不能影响研判结果；
3. 汇总日志里的「覆盖 / 解析失败批 / 调用失败」来自实际执行结果。

全部用假 ``_call_news_llm`` + 假 ``llm_usage.record``，不连库、不联网。
"""
import inspect
import json
import unittest
from unittest import mock

from backend.engine import llm_usage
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


def _payload(codes: list[str], sentiment: str = "偏多") -> str:
    return json.dumps(
        [{"code": c, "sentiment": sentiment, "risk_flag": False, "summary": "ok"}
         for c in codes],
        ensure_ascii=False)


class _Recorder:
    """``llm_usage.record`` 的替身：只记 kwargs，不碰数据库。"""

    def __init__(self):
        self.calls: list[dict] = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)

    def by_attempt(self) -> list[int]:
        return [c["extra"]["attempt"] for c in self.calls]


class NewsUsageRecordTest(unittest.TestCase):
    def test_success_records_one_entry_with_fields(self):
        recorder = _Recorder()
        prompts: list[str] = []

        def fake_llm(prompt):
            prompts.append(prompt)
            return _payload(["510050"])

        with mock.patch.object(ns, "_call_news_llm", side_effect=fake_llm), \
                mock.patch.object(llm_usage, "record", recorder):
            result = ns.llm_batch_news_assessment([_cand("510050")])

        self.assertEqual(result["510050"]["sentiment"], "偏多")
        self.assertEqual(len(recorder.calls), 1)
        rec = recorder.calls[0]
        model, provider = ns._news_llm_identity()
        self.assertEqual(rec["scene"], "news_assess")
        self.assertEqual(rec["model"], model)
        self.assertEqual(rec["provider"], provider)
        self.assertTrue(rec["ok"])
        self.assertIsNone(rec["error"])
        self.assertIsInstance(rec["latency_ms"], int)
        self.assertGreaterEqual(rec["latency_ms"], 0)
        self.assertEqual(rec["prompt_chars"], len(prompts[0]))
        self.assertEqual(rec["completion_chars"], len(_payload(["510050"])))
        self.assertEqual(rec["extra"], {"attempt": 1, "batch_size": 1,
                                        "batch_index": 0})

    def test_parse_empty_retries_and_records_both_attempts(self):
        recorder = _Recorder()
        calls = []

        def fake_llm(prompt):
            calls.append(prompt)
            return "模型今天不想输出 JSON"     # 两次都解析不出对象

        with mock.patch.object(ns, "_call_news_llm", side_effect=fake_llm), \
                mock.patch.object(llm_usage, "record", recorder):
            result = ns.llm_batch_news_assessment([_cand("510050")])

        self.assertEqual(result, {})
        self.assertEqual(len(calls), ns._NEWS_BATCH_ATTEMPTS)
        self.assertEqual(len(recorder.calls), ns._NEWS_BATCH_ATTEMPTS)
        # 两次都是「调用成功但没解析出东西」：ok=True，completion 有内容
        self.assertEqual(recorder.by_attempt(), [1, 2])
        for rec in recorder.calls:
            self.assertTrue(rec["ok"])
            self.assertEqual(rec["completion_chars"], len("模型今天不想输出 JSON"))
            self.assertEqual(rec["error"], None)

    def test_call_exception_records_failure_and_batch_degrades(self):
        recorder = _Recorder()

        with mock.patch.object(ns, "_call_news_llm",
                               side_effect=RuntimeError("boom")), \
                mock.patch.object(llm_usage, "record", recorder):
            result = ns.llm_batch_news_assessment([_cand("510050")])

        self.assertEqual(result, {})          # 按无舆情降级，不抛
        self.assertEqual(len(recorder.calls), ns._NEWS_BATCH_ATTEMPTS)
        for rec in recorder.calls:
            self.assertFalse(rec["ok"])
            self.assertIn("RuntimeError", rec["error"])
            self.assertIn("boom", rec["error"])
            self.assertEqual(rec["completion_chars"], 0)

    def test_record_raising_does_not_break_assessment(self):
        def boom(**kwargs):
            raise RuntimeError("台账挂了")

        payload = _payload(["510050"])

        with mock.patch.object(ns, "_call_news_llm", return_value=payload), \
                mock.patch.object(llm_usage, "record", side_effect=boom):
            result = ns.llm_batch_news_assessment([_cand("510050")])

        self.assertEqual(result, {
            "510050": {"sentiment": "偏多", "risk_flag": False, "summary": "ok"},
        })

    def test_batch_index_is_recorded_per_batch(self):
        recorder = _Recorder()
        codes = [f"51{i:04d}" for i in range(ns.NEWS_LLM_BATCH_SIZE + 1)]

        with mock.patch.object(ns, "_call_news_llm",
                               side_effect=lambda prompt: _payload(codes)), \
                mock.patch.object(llm_usage, "record", recorder):
            result = ns.llm_batch_news_assessment([_cand(c) for c in codes])

        self.assertEqual(len(result), len(codes))
        self.assertEqual({c["extra"]["batch_index"] for c in recorder.calls},
                         {0, 1})
        self.assertEqual({c["extra"]["batch_size"] for c in recorder.calls},
                         {ns.NEWS_LLM_BATCH_SIZE, 1})

    def test_llm_call_contract_unchanged(self):
        # 打桩方仍按 _call_news_llm(prompt) -> str 使用，签名不能变
        params = list(inspect.signature(ns._call_news_llm).parameters)
        self.assertEqual(params, ["prompt"])


class NewsCoverageLogTest(unittest.TestCase):
    def _summary_line(self, log) -> str:
        for call in log.info.call_args_list:
            fmt = str(call.args[0]) if call.args else ""
            if fmt.startswith("新闻批量评估"):
                return fmt % call.args[1:]
        self.fail("没有找到「新闻批量评估」汇总日志")

    def test_coverage_counts_match_actual_result(self):
        # 15 只 / 批大小 8 → 2 批：第一批成功 8 只，第二批两次都解析为空
        codes = [f"51{i:04d}" for i in range(15)]
        first = codes[:ns.NEWS_LLM_BATCH_SIZE]
        second = codes[ns.NEWS_LLM_BATCH_SIZE:]

        def fake_llm(prompt):
            if all(c in prompt for c in second):
                return "不是 JSON"
            return _payload(first)

        recorder = _Recorder()
        with mock.patch.object(ns, "_call_news_llm", side_effect=fake_llm), \
                mock.patch.object(llm_usage, "record", recorder), \
                mock.patch.object(ns, "logger") as log:
            result = ns.llm_batch_news_assessment([_cand(c) for c in codes])

        self.assertEqual(len(result), len(first))
        line = self._summary_line(log)
        self.assertIn(f"覆盖={len(first)}/{len(codes)}", line)
        self.assertIn("解析失败批=1", line)
        self.assertIn("调用失败=0", line)
        # 台账条数 = 成功批 1 次 + 失败批 2 次
        self.assertEqual(len(recorder.calls), 3)

    def test_call_failure_counted_separately_from_parse_failure(self):
        codes = [f"51{i:04d}" for i in range(15)]
        first = codes[:ns.NEWS_LLM_BATCH_SIZE]
        second = codes[ns.NEWS_LLM_BATCH_SIZE:]

        def fake_llm(prompt):
            if all(c in prompt for c in second):
                raise RuntimeError("第二批挂了")
            return _payload(first)

        recorder = _Recorder()
        with mock.patch.object(ns, "_call_news_llm", side_effect=fake_llm), \
                mock.patch.object(llm_usage, "record", recorder), \
                mock.patch.object(ns, "logger") as log:
            ns.llm_batch_news_assessment([_cand(c) for c in codes])

        line = self._summary_line(log)
        self.assertIn("覆盖=8/15", line)
        self.assertIn("解析失败批=0", line)     # 抛异常的批次不算解析失败
        self.assertIn("调用失败=2", line)       # 两次尝试各记一次
        self.assertEqual(len(recorder.calls), 3)

    def test_all_success_reports_full_coverage(self):
        codes = [f"51{i:04d}" for i in range(15)]
        with mock.patch.object(ns, "_call_news_llm",
                               side_effect=lambda prompt: _payload(codes)), \
                mock.patch.object(llm_usage, "record", _Recorder()), \
                mock.patch.object(ns, "logger") as log:
            result = ns.llm_batch_news_assessment([_cand(c) for c in codes])

        self.assertEqual(len(result), 15)
        line = self._summary_line(log)
        self.assertIn("覆盖=15/15", line)
        self.assertIn("解析失败批=0", line)
        self.assertIn("调用失败=0", line)


class DefaultConfigByteIdenticalTest(unittest.TestCase):
    """默认配置下，加台账前后返回的 dict 逐字节一致（用固定假响应对比）。"""

    def test_result_matches_golden(self):
        codes = [f"51{i:04d}" for i in range(11)]
        fixed = {
            codes[0]: "偏多", codes[1]: "中性", codes[2]: "偏空",
            codes[3]: "偏多", codes[4]: "中性", codes[5]: "偏空",
            codes[6]: "偏多", codes[7]: "中性", codes[8]: "偏空",
            codes[9]: "偏多", codes[10]: "中性",
        }

        def fake_llm(prompt):
            batch = [c for c in codes if c in prompt]
            return json.dumps(
                [{"code": c, "sentiment": fixed[c], "risk_flag": c == codes[2],
                  "summary": f"{c} 的摘要"} for c in batch],
                ensure_ascii=False)

        with mock.patch.object(ns, "_call_news_llm", side_effect=fake_llm), \
                mock.patch.object(llm_usage, "record", _Recorder()):
            result = ns.llm_batch_news_assessment([_cand(c) for c in codes])

        expected = {
            c: {"sentiment": fixed[c], "risk_flag": c == codes[2],
                "summary": f"{c} 的摘要"}
            for c in codes
        }
        self.assertEqual(json.dumps(result, ensure_ascii=False, sort_keys=False),
                         json.dumps(expected, ensure_ascii=False, sort_keys=False))


if __name__ == "__main__":
    unittest.main()
