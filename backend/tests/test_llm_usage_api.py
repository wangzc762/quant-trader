"""LLM 用量接口：/llm/usage 的 days 夹取与返回值直通。

只读端点，不鉴权；查询参数 days 由 FastAPI 先做 int 转换（非法值 422，
到不了这里），进函数后再夹到 1–90，避免负数/超大窗口打穿聚合。
"""

import asyncio
import unittest
from unittest import mock

from backend.api.routes import llm_usage_stats


FIXED = {
    "days": 7,
    "rows": [
        {"model": "deepseek-chat", "scene": "analysis", "n": 12,
         "prompt_tokens": 100, "completion_tokens": 50,
         "total_tokens": 150, "avg_latency_ms": 800.0, "ok_rate": 1.0},
    ],
    "total": {"n": 12, "prompt_tokens": 100, "completion_tokens": 50,
              "total_tokens": 150, "avg_latency_ms": 800.0, "ok_rate": 1.0},
    "by_scene": {"analysis": {"n": 12, "total_tokens": 150}},
    "by_model": {"deepseek-chat": {"n": 12, "total_tokens": 150}},
    "failures": [],
}


def _call(days_marker=None, **kwargs):
    """跑一次端点，返回 (返回值, mock 的 summarize 对象)。"""
    with mock.patch("backend.engine.llm_usage.summarize") as fake:
        fake.return_value = FIXED
        if days_marker is None:
            out = asyncio.run(llm_usage_stats(**kwargs))
        else:
            out = asyncio.run(llm_usage_stats(days=days_marker))
    return out, fake


class LlmUsageStatsTest(unittest.TestCase):
    def test_returns_summarize_result_verbatim(self):
        out, fake = _call(7)
        self.assertEqual(out, FIXED)
        fake.assert_called_once_with(days=7)

    def test_days_zero_clamped_to_one(self):
        out, fake = _call(0)
        self.assertIs(out, FIXED)
        fake.assert_called_once_with(days=1)

    def test_days_999_clamped_to_90(self):
        out, fake = _call(999)
        self.assertIs(out, FIXED)
        fake.assert_called_once_with(days=90)

    def test_days_none_falls_back_to_seven(self):
        out, fake = _call(None)
        self.assertIs(out, FIXED)
        fake.assert_called_once_with(days=7)

    def test_garbage_days_falls_back_to_seven(self):
        """非数字直调也不能抛（HTTP 层 FastAPI 会先 422，这里兜的是进程内调用）。"""
        out, fake = _call("abc")
        self.assertIs(out, FIXED)
        fake.assert_called_once_with(days=7)

    def test_real_call_without_mongo_does_not_raise(self):
        """不 mock：Mongo 不可用时 summarize 自带兜底，端点仍要返回 dict。"""
        out = asyncio.run(llm_usage_stats())
        self.assertIsInstance(out, dict)
        self.assertIn("days", out)
        self.assertEqual(out["days"], 7)


if __name__ == "__main__":
    unittest.main()
