"""新闻批量研判的容错与分批测试。

2026-10-22 生产事故：15 只候选挤在一个 prompt 里，模型输出被截断
（`Unterminated string starting at: line 4 column 72`），`json.loads` 一抛异常
整批研判作废 —— 当天所有候选的舆情因子全部消失，日志只有一行 warning。
现在改成「分批 + 逐个对象抢救 + 单批重试一次」，并把这些行为钉在测试里。
"""
import json
import unittest
from unittest import mock

from backend.engine import news_sentiment as ns


def _cand(code: str, n: int = 2) -> dict:
    return {
        "code": code,
        "name": f"标的{code}",
        "news_headlines": [
            {"title": f"{code} 新闻 {i}", "time": "2026-10-22 09:00:00"}
            for i in range(n)
        ],
    }


class ParseNewsItemsTest(unittest.TestCase):
    def test_plain_json_array(self):
        text = json.dumps([
            {"code": "510050", "sentiment": "偏多", "risk_flag": False, "summary": "资金流入"},
            {"code": "159919", "sentiment": "中性", "risk_flag": False, "summary": "无重大消息"},
        ], ensure_ascii=False)
        items = ns._parse_news_items(text)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["code"], "510050")

    def test_markdown_fence_is_stripped(self):
        text = '```json\n[{"code": "510050", "sentiment": "偏空", "risk_flag": true, "summary": "违规"}]\n```'
        items = ns._parse_news_items(text)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["sentiment"], "偏空")

    def test_truncated_array_recovers_complete_objects(self):
        # 复现生产事故：末尾对象被截断，前面的完整对象要能救回来
        text = (
            '[\n'
            '  {"code": "510050", "sentiment": "偏多", "risk_flag": false, "summary": "资金流入"},\n'
            '  {"code": "159919", "sentiment": "中性", "risk_flag": false, "summary": "无重大消息"},\n'
            '  {"code": "511090", "sentiment": "偏多", "risk_flag": false, "summary": "债市走强'
        )
        items = ns._parse_news_items(text)
        self.assertEqual([i["code"] for i in items], ["510050", "159919"])

    def test_braces_inside_strings_do_not_confuse_scanner(self):
        text = '[{"code": "510050", "sentiment": "中性", "risk_flag": false, "summary": "含{括号}的说明"}]'
        items = ns._parse_news_items(text)
        self.assertEqual(len(items), 1)
        self.assertIn("{括号}", items[0]["summary"])

    def test_object_wrapper_is_unwrapped(self):
        text = json.dumps({"items": [
            {"code": "510050", "sentiment": "偏多", "risk_flag": False, "summary": "x"}]},
            ensure_ascii=False)
        self.assertEqual(len(ns._parse_news_items(text)), 1)

    def test_garbage_returns_empty(self):
        self.assertEqual(ns._parse_news_items("模型今天不想输出 JSON"), [])
        self.assertEqual(ns._parse_news_items(""), [])


class BatchAssessmentTest(unittest.TestCase):
    def test_splits_into_chunks_of_batch_size(self):
        candidates = [_cand(f"51{i:04d}") for i in range(20)]
        calls = []

        def fake_llm(prompt):
            calls.append(prompt)
            # 每批都返回空数组，验证的是调用次数而不是内容
            return "[]"

        with mock.patch.object(ns, "_call_news_llm", side_effect=fake_llm):
            ns.llm_batch_news_assessment(candidates)

        expected = (20 + ns._NEWS_BATCH_SIZE - 1) // ns._NEWS_BATCH_SIZE
        # 每批「解析为空」会重试一次，所以实际调用是 批数 × 尝试次数
        self.assertEqual(len(calls), expected * ns._NEWS_BATCH_ATTEMPTS)

    def test_retries_once_then_succeeds(self):
        candidates = [_cand("510050")]
        good = json.dumps([{"code": "510050", "sentiment": "偏多",
                            "risk_flag": False, "summary": "资金流入"}], ensure_ascii=False)
        with mock.patch.object(ns, "_call_news_llm",
                               side_effect=[RuntimeError("boom"), good]) as m:
            result = ns.llm_batch_news_assessment(candidates)
        self.assertEqual(m.call_count, 2)
        self.assertEqual(result["510050"]["sentiment"], "偏多")

    def test_partial_failure_keeps_other_chunks(self):
        candidates = [_cand(f"51{i:04d}") for i in range(ns._NEWS_BATCH_SIZE + 1)]
        first_batch = json.dumps(
            [{"code": f"51{i:04d}", "sentiment": "偏多", "risk_flag": False, "summary": "ok"}
             for i in range(ns._NEWS_BATCH_SIZE)], ensure_ascii=False)

        def fake_llm(prompt):
            if "51" + str(ns._NEWS_BATCH_SIZE).zfill(4) in prompt:
                raise RuntimeError("second chunk failed")
            return first_batch

        with mock.patch.object(ns, "_call_news_llm", side_effect=fake_llm):
            result = ns.llm_batch_news_assessment(candidates)

        self.assertEqual(len(result), ns._NEWS_BATCH_SIZE)

    def test_unparsable_everywhere_returns_empty(self):
        with mock.patch.object(ns, "_call_news_llm", return_value="not json"):
            self.assertEqual(ns.llm_batch_news_assessment([_cand("510050")]), {})

    def test_ignores_codes_not_requested(self):
        candidates = [_cand("510050")]
        payload = json.dumps([
            {"code": "510050", "sentiment": "偏多", "risk_flag": False, "summary": "ok"},
            {"code": "999999", "sentiment": "偏空", "risk_flag": True, "summary": "幻觉"},
        ], ensure_ascii=False)
        with mock.patch.object(ns, "_call_news_llm", return_value=payload):
            result = ns.llm_batch_news_assessment(candidates)
        self.assertEqual(list(result), ["510050"])

    def test_candidates_without_headlines_are_skipped(self):
        with mock.patch.object(ns, "_call_news_llm") as m, \
                mock.patch.object(ns, "score_news_sentiment",
                                  return_value={"headlines": []}):
            result = ns.llm_batch_news_assessment([{"code": "510050", "name": "50ETF"}])
        self.assertEqual(result, {})
        m.assert_not_called()


if __name__ == "__main__":
    unittest.main()
