# -*- coding: utf-8 -*-
"""ML 裁判状态负载：null 只代表「不可用 / 异常」，不代表字段缺失。

背景：`umpire.judge()` 正常返回 {verdict, probability, reason}，而
scheduler 里「裁判没加载」和「裁判抛异常」两条分支原来只写
{available, verdict, reason}，没有 probability 键。前端与下游只能猜
「是没概率，还是根本没这条」，无法区分。

本用例只测两个纯函数与正常路径的对照，不连库、不加载模型：
`backend.scheduler` 的模块级代码不建立数据库连接（只有函数内的延迟
import），因此可以直接 import，不需要 mock 隔离。
"""
import unittest
from types import SimpleNamespace

from backend.scheduler import _umpire_state_error, _umpire_state_unavailable

# 两条非正常路径必须完全一致的键集合（多一个少一个都算回归）
STATE_KEYS = {"available", "verdict", "probability", "reason"}


class _FakeUmpire:
    """假裁判：只为验证正常路径的负载形状，不加载任何模型。"""

    def __init__(self, verdict="veto", probability=0.87, reason="x"):
        self.available = True
        self._payload = {"verdict": verdict, "probability": probability, "reason": reason}

    def judge(self, code, itype):
        return self._payload


class TestUmpireStateUnavailable(unittest.TestCase):
    """裁判未训练 / 未加载时的负载。"""

    def test_keys_are_exactly_state_keys(self):
        state = _umpire_state_unavailable(SimpleNamespace(reason="模型未训练"))
        self.assertEqual(set(state.keys()), STATE_KEYS)

    def test_available_false_and_verdict_unavailable(self):
        state = _umpire_state_unavailable(SimpleNamespace(reason="模型未训练"))
        self.assertIs(state["available"], False)
        self.assertEqual(state["verdict"], "unavailable")

    def test_probability_is_none(self):
        state = _umpire_state_unavailable(SimpleNamespace(reason="模型未训练"))
        self.assertIn("probability", state)
        self.assertIsNone(state["probability"])

    def test_reason_comes_from_umpire_reason(self):
        state = _umpire_state_unavailable(SimpleNamespace(reason="模型未训练"))
        self.assertEqual(state["reason"], "模型未训练")

    def test_reason_falls_back_when_empty(self):
        # 空字符串 / None 都视为「没给理由」，回退到固定文案
        for raw in ("", None):
            with self.subTest(reason=raw):
                state = _umpire_state_unavailable(SimpleNamespace(reason=raw))
                self.assertEqual(state["reason"], "裁判模型不可用")

    def test_reason_falls_back_when_attribute_missing(self):
        # 没有 reason 属性的裁判对象也不能炸（getattr 默认值）
        state = _umpire_state_unavailable(object())
        self.assertEqual(state["reason"], "裁判模型不可用")


class TestUmpireStateError(unittest.TestCase):
    """裁判调用抛异常时的负载。"""

    def test_keys_are_exactly_state_keys(self):
        state = _umpire_state_error(ValueError("boom"))
        self.assertEqual(set(state.keys()), STATE_KEYS)

    def test_available_false_and_verdict_error(self):
        state = _umpire_state_error(ValueError("boom"))
        self.assertIs(state["available"], False)
        self.assertEqual(state["verdict"], "error")

    def test_probability_is_none(self):
        state = _umpire_state_error(ValueError("boom"))
        self.assertIsNone(state["probability"])

    def test_reason_keeps_existing_format_and_message(self):
        exc = ValueError("boom")
        state = _umpire_state_error(exc)
        # 契约写死为 f"裁判异常：{exc}"，即 str(exc)，本用例锁住这个格式
        # （「行为不变」）。注意：str(ValueError("boom")) 只有 "boom"，类型名
        # 不会出现在 reason 里；若要带类型名需改成 {type(exc).__name__}: {exc}。
        self.assertEqual(state["reason"], f"裁判异常：{exc}")
        self.assertIn("boom", state["reason"])
        self.assertTrue(state["reason"].startswith("裁判异常："))


class TestNormalPathContrast(unittest.TestCase):
    """正常路径带 probability —— 证明 null 只代表不可用 / 异常。"""

    def test_normal_verdict_carries_probability(self):
        umpire = _FakeUmpire()
        self.assertTrue(umpire.available)
        verdict = umpire.judge("510300", "etf")
        self.assertIn("probability", verdict)
        self.assertIsNotNone(verdict["probability"])
        self.assertEqual(verdict["probability"], 0.87)
        self.assertEqual(verdict["verdict"], "veto")

    def test_state_payloads_use_exact_same_key_set_as_state(self):
        # 两条状态路径键集合一致，且与正常路径共享 probability 这个键名
        unavailable = _umpire_state_unavailable(SimpleNamespace(reason="r"))
        error = _umpire_state_error(RuntimeError("e"))
        normal = _FakeUmpire().judge("510300", "etf")
        self.assertEqual(set(unavailable.keys()), set(error.keys()))
        self.assertIn("probability", normal)
        self.assertEqual(set(unavailable.keys()) - set(normal.keys()), {"available"})


class TestPayloadIsolation(unittest.TestCase):
    """每次调用都返回新 dict，调用方改写一个不会污染另一个。"""

    def test_unavailable_returns_new_dict(self):
        first = _umpire_state_unavailable(SimpleNamespace(reason="a"))
        second = _umpire_state_unavailable(SimpleNamespace(reason="b"))
        self.assertIsNot(first, second)
        first["reason"] = "被改坏"
        self.assertEqual(second["reason"], "b")

    def test_error_returns_new_dict(self):
        first = _umpire_state_error(ValueError("one"))
        second = _umpire_state_error(ValueError("two"))
        self.assertIsNot(first, second)
        first["probability"] = 0.5
        self.assertIsNone(second["probability"])


if __name__ == "__main__":
    unittest.main()
