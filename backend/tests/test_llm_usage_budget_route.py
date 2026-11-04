"""深度分析日预算必须能从 ``/api/llm/usage`` 看到。

背景：``backend.engine.deep_budget`` 上线后，额度判定只发生在盘前调度内部 ——
预算用尽那天页面上的 token 汇总一切正常，只有进容器才能看出「今天为什么
从深度分析降级成了快速分析」。这个接口补的就是这块可见性。

锁住四件事：

1. 正常换算：``limit=0`` 表示**不限**，对应 ``remaining=None`` 而不是 0
   （0 会被前端读成「已经用完了」）；
2. 用尽：``used >= limit`` 时给出 ``allow=False`` +
   ``reason="token_budget_exhausted"``，而不是一个含糊的 0；
3. Mongo 读不到账：仍然 200，``unavailable=True``，且按 fail-open 放行 ——
   读不到账不等于已经花完，把深度分析全关掉会让盘前直接降级成瞎子；
4. 预算块自己抛异常：也只能少一块信息，**绝不能把用量报表打成 500**。

用法：``python -m unittest backend.tests.test_llm_usage_budget_route -v``
"""
import unittest
from unittest import mock

from fastapi.testclient import TestClient

# summarize 的返回值在这里只当背景：被测的是路由追加的那一块。
# 用浅拷贝传给 mock，避免 ``out["deep_budget"] = ...`` 污染模块级常量。
SUMMARY = {
    "days": 7,
    "rows": [],
    "total": {"n": 3, "total_tokens": 120000},
    "by_scene": {},
    "by_model": {},
    "by_day": [],
    "failures": [],
}


class LlmUsageDeepBudgetRouteTest(unittest.TestCase):
    """沿用项目既有的路由测试写法：``TestClient(app)`` + ``mock.patch`` 打桩。

    ``TestClient`` 不当作上下文管理器用，因此不触发 lifespan —— 测试不会去
    初始化 SQLite / 连 Mongo。``summarize`` 一并打桩，断言只关预算块，不依赖
    本机有没有 Mongo、也不用等 5s 的 serverSelectionTimeout。
    """

    def setUp(self):
        from backend.main import app
        self.client = TestClient(app)

    def _usage(self, limits, spend=None, spend_exc=None):
        """打桩三个预算函数后请求接口，返回完整响应 body（已断言 200）。"""
        spend_kwargs = ({"side_effect": spend_exc} if spend_exc is not None
                        else {"return_value": spend})
        with mock.patch("backend.engine.llm_usage.summarize",
                        return_value=dict(SUMMARY)), \
             mock.patch("backend.engine.deep_budget.read_limits",
                        return_value=limits), \
             mock.patch("backend.engine.deep_budget.spend_today", **spend_kwargs):
            r = self.client.get("/api/llm/usage", params={"days": 7})
        self.assertEqual(r.status_code, 200, r.text[:300])
        return r.json()

    def test_normal_usage(self):
        """限额 60 万、已用 12 万 → 还剩 48 万；call_limit=0（不限）→ None。"""
        body = self._usage(
            {"token_limit": 600000, "call_limit": 0},
            {"tokens": 120000, "calls": 2, "failed": 0, "unavailable": False},
        )
        b = body["deep_budget"]
        self.assertEqual(b["limit_tokens"], 600000)
        self.assertEqual(b["limit_calls"], 0)
        self.assertEqual(b["used_tokens"], 120000)
        self.assertEqual(b["used_calls"], 2)
        self.assertEqual(b["used_failed"], 0)
        self.assertEqual(b["remaining_tokens"], 480000)
        self.assertIsNone(b["remaining_calls"], "limit=0 是不限，不能报成 0")
        self.assertFalse(b["unavailable"])
        self.assertTrue(b["allow"])
        self.assertIsNone(b["reason"])

    def test_exhausted_budget_blocks(self):
        """已用 == 限额就算用尽 —— 恰好把额度跑满的那一次必须被拦住。"""
        b = self._usage(
            {"token_limit": 600000, "call_limit": 0},
            {"tokens": 600000, "calls": 5, "failed": 1, "unavailable": False},
        )["deep_budget"]
        self.assertFalse(b["allow"])
        self.assertEqual(b["reason"], "token_budget_exhausted")
        self.assertEqual(b["remaining_tokens"], 0)
        self.assertEqual(b["used_failed"], 1)

    def test_over_limit_remaining_never_negative(self):
        """超额时剩余额度下限是 0；负数会被前端当成「还有欠账」。"""
        b = self._usage(
            {"token_limit": 100000, "call_limit": 0},
            {"tokens": 150000, "calls": 1, "failed": 0, "unavailable": False},
        )["deep_budget"]
        self.assertEqual(b["remaining_tokens"], 0)
        self.assertFalse(b["allow"])

    def test_mongo_unavailable_is_fail_open(self):
        """读不到账 → 200 + unavailable=True + 仍然放行（fail-open）。"""
        b = self._usage(
            {"token_limit": 600000, "call_limit": 0},
            {"tokens": 0, "calls": 0, "failed": 0, "unavailable": True},
        )["deep_budget"]
        self.assertTrue(b["unavailable"])
        self.assertTrue(b["allow"], "读不到账不等于已经花完，不能因此关掉深度分析")
        self.assertIsNone(b["reason"])
        self.assertEqual(b["remaining_tokens"], 600000)

    def test_spend_today_raises_still_200(self):
        """``spend_today`` 抛异常时只能降级成 ``{"unavailable": True}``。"""
        body = self._usage(
            {"token_limit": 600000, "call_limit": 0},
            spend_exc=RuntimeError("mongo 连接被重置"),
        )
        self.assertEqual(body["deep_budget"], {"unavailable": True})
        # 用量报表本体不受牵连
        self.assertEqual(body["days"], 7)
        self.assertIn("total", body)

    def test_existing_usage_fields_survive(self):
        """预算是**追加**上去的，不能把 summarize 的既有结构换掉。"""
        body = self._usage(
            {"token_limit": 600000, "call_limit": 0},
            {"tokens": 0, "calls": 0, "failed": 0, "unavailable": False},
        )
        for key in ("days", "rows", "total", "by_scene", "by_model",
                    "by_day", "failures"):
            self.assertIn(key, body, f"用量报表丢了既有字段 {key}")
        self.assertIn("deep_budget", body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
