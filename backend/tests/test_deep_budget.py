# -*- coding: utf-8 -*-
"""``backend.engine.deep_budget`` 的回归测试：预算判定必须纯、稳、不误判。

为什么要有这个文件：

预算判定的失败模式不是「算错一点」，而是**要么放行烧穿额度、要么误杀正常
分析**。它跑在盘前关键路径上，任何异常都会让调度器整轮失败，所以这里重点
锁三类契约：

1. 数值边界：``0 = 不限``、``used == limit`` 必须拦住、``est == left`` 必须
   放行、headroom 差 1 个 token 就降级。
2. 脏数据不炸：``None`` / 字符串 / 负数 / 非 dict 文档 / 怪 env 全部降级，
   绝不抛异常，也绝不让负数把已花额度减回去。
3. 纯函数：判定前后入参 dict 一个字节都不许变（调用方会复用同一个 spend）。
"""
import os
import unittest
from datetime import datetime, timezone
from unittest import mock

from backend.engine import deep_budget as deep_budget_mod
from backend.engine.deep_budget import (
    DEFAULT_DAILY_CALL_LIMIT,
    DEFAULT_DAILY_TOKEN_LIMIT,
    ENV_CALL_LIMIT,
    ENV_TOKEN_LIMIT,
    REASON_CALL_EXHAUSTED,
    REASON_INSUFFICIENT_HEADROOM,
    REASON_TOKEN_EXHAUSTED,
    allow,
    deep_call_reservation,
    read_limits,
    spend_from_docs,
)

DEEP_TOKENS = 111_000  # 单次深度分析的经验值


class TestSpendFromDocs(unittest.TestCase):
    """``spend_from_docs``：汇总口径与容错。"""

    def test_sums_prompt_and_completion(self):
        docs = [
            {"prompt_tokens": 100_000, "completion_tokens": 11_000, "ok": True},
            {"prompt_tokens": 500, "completion_tokens": 20},
        ]
        self.assertEqual(spend_from_docs(docs),
                         {"tokens": 111_520, "calls": 2, "failed": 0})

    def test_input_output_aliases(self):
        docs = [{"input_tokens": 900, "output_tokens": 100}]
        self.assertEqual(spend_from_docs(docs)["tokens"], 1_000)

    def test_primary_fields_win_over_aliases(self):
        docs = [{"prompt_tokens": 7, "input_tokens": 1_000,
                 "completion_tokens": 3, "output_tokens": 2_000}]
        self.assertEqual(spend_from_docs(docs)["tokens"], 10)

    def test_total_tokens_is_ignored(self):
        # total_tokens 与 prompt+completion 重复，不能再加一次。
        docs = [{"prompt_tokens": 1, "completion_tokens": 2,
                 "total_tokens": 999}]
        self.assertEqual(spend_from_docs(docs)["tokens"], 3)

    def test_failed_call_still_burns_tokens(self):
        docs = [{"prompt_tokens": 111_000, "completion_tokens": 0,
                 "ok": False, "error": "timeout"}]
        out = spend_from_docs(docs)
        self.assertEqual(out["tokens"], 111_000)  # 失败也计 token
        self.assertEqual(out["calls"], 1)         # 也占用一次调用
        self.assertEqual(out["failed"], 1)

    def test_zero_ok_is_treated_as_failed(self):
        # 兼容历史用 0/1 存 ok 的写法。
        out = spend_from_docs([{"prompt_tokens": 10, "ok": 0}])
        self.assertEqual(out["failed"], 1)
        self.assertEqual(out["tokens"], 10)

    def test_missing_ok_is_not_failed(self):
        out = spend_from_docs([{}])
        self.assertEqual(out, {"tokens": 0, "calls": 1, "failed": 0})

    def test_non_dict_elements_are_skipped(self):
        docs = [None, "not-a-doc", 42, [1, 2], {"prompt_tokens": 10}]
        self.assertEqual(spend_from_docs(docs),
                         {"tokens": 10, "calls": 1, "failed": 0})

    def test_empty_iterator(self):
        self.assertEqual(spend_from_docs([]),
                         {"tokens": 0, "calls": 0, "failed": 0})
        self.assertEqual(spend_from_docs(iter(())),
                         {"tokens": 0, "calls": 0, "failed": 0})

    def test_none_and_non_iterable(self):
        for value in (None, 123, object()):
            self.assertEqual(spend_from_docs(value),
                             {"tokens": 0, "calls": 0, "failed": 0})

    def test_dirty_token_values_count_as_zero(self):
        docs = [
            {"prompt_tokens": None, "completion_tokens": "abc"},
            {"prompt_tokens": -5, "completion_tokens": True},
            {"prompt_tokens": "oops", "completion_tokens": 0},
        ]
        out = spend_from_docs(docs)
        self.assertEqual(out["tokens"], 0)
        self.assertEqual(out["calls"], 3)  # 坏值仍是一次调用

    def test_negative_values_never_reduce_total(self):
        docs = [{"prompt_tokens": 100, "completion_tokens": 0},
                {"prompt_tokens": -50, "completion_tokens": -50}]
        self.assertEqual(spend_from_docs(docs)["tokens"], 100)

    def test_accepts_generator(self):
        def gen():
            yield {"prompt_tokens": 1, "completion_tokens": 2}
            yield {"prompt_tokens": 3, "completion_tokens": 4}

        self.assertEqual(spend_from_docs(gen()),
                         {"tokens": 10, "calls": 2, "failed": 0})

    def test_failed_never_exceeds_calls(self):
        out = spend_from_docs([{"ok": False}, {"ok": True}, {}, {"ok": 0}])
        self.assertLessEqual(out["failed"], out["calls"])


class TestReadLimits(unittest.TestCase):
    """``read_limits``：环境变量解析与脏值兜底。"""

    def test_defaults_when_unset(self):
        self.assertEqual(read_limits(env={}),
                         {"token_limit": DEFAULT_DAILY_TOKEN_LIMIT,
                          "call_limit": DEFAULT_DAILY_CALL_LIMIT})

    def test_valid_values(self):
        env = {ENV_TOKEN_LIMIT: "500000", ENV_CALL_LIMIT: "5"}
        self.assertEqual(read_limits(env=env),
                         {"token_limit": 500_000, "call_limit": 5})

    def test_whitespace_and_empty_string(self):
        for raw in ("", "   ", "\t\n"):
            out = read_limits(env={ENV_TOKEN_LIMIT: raw, ENV_CALL_LIMIT: raw})
            self.assertEqual(out, {"token_limit": 0, "call_limit": 0})

    def test_strips_surrounding_whitespace(self):
        out = read_limits(env={ENV_TOKEN_LIMIT: " 500 ", ENV_CALL_LIMIT: "2\n"})
        self.assertEqual(out, {"token_limit": 500, "call_limit": 2})

    def test_non_integer_strings_fall_back_to_zero(self):
        # 注意 int("5_0_0") == 500，下划线是合法的数字分隔符，所以不放进脏值。
        for raw in ("abc", "1e5", "12.5", "--3", "五万"):
            out = read_limits(env={ENV_TOKEN_LIMIT: raw})
            self.assertEqual(out["token_limit"], 0, raw)

    def test_negative_values_mean_unlimited(self):
        out = read_limits(env={ENV_TOKEN_LIMIT: "-1", ENV_CALL_LIMIT: "-99"})
        self.assertEqual(out, {"token_limit": 0, "call_limit": 0})

    def test_bool_value_is_rejected(self):
        # True 会被 int() 当成 1，那样会意外把预算卡死在 1，必须挡住。
        out = read_limits(env={ENV_TOKEN_LIMIT: True, ENV_CALL_LIMIT: False})
        self.assertEqual(out, {"token_limit": 0, "call_limit": 0})

    def test_partial_env(self):
        out = read_limits(env={ENV_TOKEN_LIMIT: "111000"})
        self.assertEqual(out, {"token_limit": 111_000, "call_limit": 0})

    def test_weird_env_object_never_raises(self):
        for env in (123, [], "abc", object()):
            self.assertEqual(read_limits(env=env),
                             {"token_limit": 0, "call_limit": 0})

    def test_reads_os_environ_by_default(self):
        with mock.patch.dict(os.environ,
                             {ENV_TOKEN_LIMIT: "777", ENV_CALL_LIMIT: "3"},
                             clear=True):
            self.assertEqual(read_limits(),
                             {"token_limit": 777, "call_limit": 3})

    def test_env_names_are_stable(self):
        # 调用方/部署脚本按这两个名字配置，改名等于静默失效。
        self.assertEqual(ENV_TOKEN_LIMIT, "QT_DEEP_DAILY_TOKEN_BUDGET")
        self.assertEqual(ENV_CALL_LIMIT, "QT_DEEP_DAILY_CALL_LIMIT")


class TestAllow(unittest.TestCase):
    """``allow``：0 = 不限、边界、原因优先级。"""

    def test_zero_limits_mean_unlimited(self):
        out = allow({"tokens": 10 ** 9, "calls": 99},
                    {"token_limit": 0, "call_limit": 0})
        self.assertEqual(out, {"allow": True, "reason": None,
                               "tokens_left": None, "calls_left": None})

    def test_token_exhausted_at_exact_boundary(self):
        out = allow({"tokens": 500_000},
                    {"token_limit": 500_000, "call_limit": 0})
        self.assertFalse(out["allow"])
        self.assertEqual(out["reason"], REASON_TOKEN_EXHAUSTED)
        self.assertEqual(out["tokens_left"], 0)
        self.assertIsNone(out["calls_left"])

    def test_under_token_limit_is_allowed(self):
        out = allow({"tokens": 499_999}, {"token_limit": 500_000})
        self.assertTrue(out["allow"])
        self.assertIsNone(out["reason"])
        self.assertEqual(out["tokens_left"], 1)

    def test_call_exhausted_at_exact_boundary(self):
        out = allow({"calls": 5}, {"call_limit": 5})
        self.assertFalse(out["allow"])
        self.assertEqual(out["reason"], REASON_CALL_EXHAUSTED)
        self.assertEqual(out["calls_left"], 0)

    def test_call_under_limit_is_allowed(self):
        out = allow({"calls": 4}, {"call_limit": 5, "token_limit": 0})
        self.assertTrue(out["allow"])
        self.assertEqual(out["calls_left"], 1)
        self.assertIsNone(out["tokens_left"])

    def test_both_exhausted_prefers_token(self):
        out = allow({"tokens": 500_000, "calls": 5},
                    {"token_limit": 500_000, "call_limit": 5})
        self.assertEqual(out["reason"], REASON_TOKEN_EXHAUSTED)
        self.assertEqual(out["tokens_left"], 0)
        self.assertEqual(out["calls_left"], 0)

    def test_missing_keys_are_zero(self):
        out = allow({}, {})
        self.assertEqual(out, {"allow": True, "reason": None,
                               "tokens_left": None, "calls_left": None})

    def test_negative_spend_is_clamped(self):
        out = allow({"tokens": -1, "calls": -1},
                    {"token_limit": 100, "call_limit": 2})
        self.assertTrue(out["allow"])
        self.assertEqual(out["tokens_left"], 100)
        self.assertEqual(out["calls_left"], 2)

    def test_non_mapping_inputs_are_tolerated(self):
        for spend, limits in ((None, None), (123, 456), ("x", "y")):
            out = allow(spend, limits)
            self.assertEqual(out, {"allow": True, "reason": None,
                                   "tokens_left": None, "calls_left": None})

    def test_left_never_negative(self):
        out = allow({"tokens": 999_999, "calls": 99},
                    {"token_limit": 1, "call_limit": 1})
        self.assertEqual(out["tokens_left"], 0)
        self.assertEqual(out["calls_left"], 0)

    def test_string_limits_are_accepted(self):
        # 限额可能来自 JSON / 环境变量，数字被存成字符串也要能用。
        out = allow({"tokens": 50}, {"token_limit": "500", "call_limit": "1"})
        self.assertTrue(out["allow"])
        self.assertEqual(out["tokens_left"], 450)

    def test_negative_limit_means_unlimited(self):
        out = allow({"tokens": 10 ** 6}, {"token_limit": -1})
        self.assertEqual(out, {"allow": True, "reason": None,
                               "tokens_left": None, "calls_left": None})


class TestDeepCallReservation(unittest.TestCase):
    """``deep_call_reservation``：headroom 边界与原因优先级。"""

    def test_insufficient_headroom_by_one_token(self):
        spend = {"tokens": 500_000 - DEEP_TOKENS + 1}
        out = deep_call_reservation(DEEP_TOKENS, spend,
                                    {"token_limit": 500_000})
        self.assertFalse(out["allow"])
        self.assertEqual(out["reason"], REASON_INSUFFICIENT_HEADROOM)
        self.assertEqual(out["tokens_left"], DEEP_TOKENS - 1)

    def test_exact_headroom_is_allowed(self):
        spend = {"tokens": 500_000 - DEEP_TOKENS}
        out = deep_call_reservation(DEEP_TOKENS, spend,
                                    {"token_limit": 500_000})
        self.assertTrue(out["allow"])
        self.assertIsNone(out["reason"])
        self.assertEqual(out["tokens_left"], DEEP_TOKENS)

    def test_plenty_of_headroom(self):
        out = deep_call_reservation(DEEP_TOKENS, {"tokens": 0},
                                    {"token_limit": 500_000})
        self.assertTrue(out["allow"])

    def test_non_positive_estimate_degrades_to_allow(self):
        spend = {"tokens": 500_000 - 10}
        limits = {"token_limit": 500_000}
        for est in (0, -1, None, "abc", True):
            self.assertEqual(deep_call_reservation(est, spend, limits),
                             allow(spend, limits), est)

    def test_unlimited_tokens_ignores_estimate(self):
        out = deep_call_reservation(10 ** 9, {"tokens": 10 ** 9},
                                    {"token_limit": 0})
        self.assertEqual(out, {"allow": True, "reason": None,
                               "tokens_left": None, "calls_left": None})

    def test_exhausted_budget_keeps_token_reason(self):
        # 已经用尽时不能被 insufficient_headroom 盖掉，调用方要看到根本原因。
        out = deep_call_reservation(DEEP_TOKENS, {"tokens": 500_000},
                                    {"token_limit": 500_000})
        self.assertEqual(out["reason"], REASON_TOKEN_EXHAUSTED)

    def test_exhausted_calls_keep_call_reason(self):
        out = deep_call_reservation(DEEP_TOKENS, {"tokens": 0, "calls": 5},
                                    {"token_limit": 10 ** 6, "call_limit": 5})
        self.assertFalse(out["allow"])
        self.assertEqual(out["reason"], REASON_CALL_EXHAUSTED)

    def test_string_estimate_is_parsed(self):
        out = deep_call_reservation("111000", {"tokens": 0},
                                    {"token_limit": DEEP_TOKENS})
        self.assertTrue(out["allow"])  # 正好用满，边界放行

    def test_premarket_round_stops_before_burning_five(self):
        # 真实场景：500k 日预算、每只 111k，第 5 只必须降级而不是硬跑。
        limits = {"token_limit": 500_000, "call_limit": 0}
        spend = {"tokens": 0, "calls": 0, "failed": 0}
        verdicts = []
        for _ in range(5):
            decision = deep_call_reservation(DEEP_TOKENS, spend, limits)
            verdicts.append(decision["allow"])
            if decision["allow"]:
                spend["tokens"] += DEEP_TOKENS
                spend["calls"] += 1
        self.assertEqual(verdicts, [True, True, True, True, False])
        self.assertEqual(spend["tokens"], 4 * DEEP_TOKENS)


class _FakeCursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def __iter__(self):
        return iter(self._docs)


class _FakeCollection:
    def __init__(self, docs=None, error=None):
        self.docs = list(docs or [])
        self.error = error
        self.calls = []

    def find(self, query, projection=None):
        self.calls.append((query, projection))
        if self.error is not None:
            raise self.error
        return _FakeCursor(self.docs)


class _FakeDB:
    def __init__(self, collection):
        self.collection = collection
        self.requested = []

    def __getitem__(self, name):
        self.requested.append(name)
        return self.collection


class TestSpendToday(unittest.TestCase):
    """``spend_today`` 是模块里唯一碰 IO 的函数：读到的数字决定盘前闸门。"""

    def test_sums_today_docs_and_marks_available(self):
        db = _FakeDB(_FakeCollection([
            {"prompt_tokens": 100, "completion_tokens": 10, "ok": True},
            {"prompt_tokens": 50, "completion_tokens": 5, "ok": False},
        ]))
        spend = deep_budget_mod.spend_today(db=db)
        self.assertEqual(spend["tokens"], 165)
        self.assertEqual(spend["calls"], 2)
        self.assertEqual(spend["failed"], 1)
        self.assertFalse(spend["unavailable"])

    def test_query_scoped_to_deep_scene_and_beijing_midnight(self):
        col = _FakeCollection([])
        frozen = datetime(2026, 11, 4, 6, 30, tzinfo=timezone.utc)  # 北京 14:30
        deep_budget_mod.spend_today(db=_FakeDB(col), now=frozen)
        query, _projection = col.calls[0]
        self.assertEqual(query["scene"], "deep_signal")
        # 北京 11-04 00:00 = UTC 11-03 16:00
        self.assertEqual(query["created_at"]["$gte"],
                         "2026-11-03T16:00:00.000+00:00")

    def test_missing_db_is_unavailable_not_exception(self):
        spend = deep_budget_mod.spend_today(db=None)
        self.assertTrue(spend["unavailable"])
        self.assertEqual(spend["tokens"], 0)

    def test_query_error_is_unavailable_not_exception(self):
        db = _FakeDB(_FakeCollection(error=RuntimeError("mongo down")))
        spend = deep_budget_mod.spend_today(db=db)
        self.assertTrue(spend["unavailable"])
        self.assertEqual(spend["calls"], 0)

    def test_get_db_failure_is_unavailable(self):
        with mock.patch("backend.db.get_db", side_effect=RuntimeError("no config")):
            spend = deep_budget_mod.spend_today()
        self.assertTrue(spend["unavailable"])

    def test_omitted_db_connects_lazily(self):
        """不传 db 才代表「帮我去连」；显式 None 是另一条路（见上一条）。"""
        db = _FakeDB(_FakeCollection([{"prompt_tokens": 7, "completion_tokens": 3, "ok": True}]))
        with mock.patch("backend.db.get_db", return_value=db):
            spend = deep_budget_mod.spend_today()
        self.assertFalse(spend["unavailable"])
        self.assertEqual(spend["tokens"], 10)
        self.assertEqual(spend["calls"], 1)

    def test_explicit_none_does_not_connect(self):
        """显式 None 时绝不能回退去连库，否则「没库」的语义会随环境漂移。"""
        with mock.patch("backend.db.get_db") as get_db:
            spend = deep_budget_mod.spend_today(db=None)
        get_db.assert_not_called()
        self.assertTrue(spend["unavailable"])


class TestPurity(unittest.TestCase):
    """纯函数契约：判定不得修改入参，也不得依赖调用顺序。"""

    def test_inputs_are_not_mutated(self):
        spend = {"tokens": 400_000, "calls": 4, "failed": 1}
        limits = {"token_limit": 500_000, "call_limit": 5}
        spend_before, limits_before = dict(spend), dict(limits)

        allow(spend, limits)
        deep_call_reservation(DEEP_TOKENS, spend, limits)

        self.assertEqual(spend, spend_before)
        self.assertEqual(limits, limits_before)

    def test_result_is_detached_from_inputs(self):
        limits = {"token_limit": 500_000}
        out = deep_call_reservation(DEEP_TOKENS, {"tokens": 0}, limits)
        out["tokens_left"] = -1  # 改返回值不应影响下一次判定
        again = deep_call_reservation(DEEP_TOKENS, {"tokens": 0}, limits)
        self.assertEqual(again["tokens_left"], 500_000)

    def test_repeated_calls_are_idempotent(self):
        spend = {"tokens": 100_000, "calls": 1}
        limits = {"token_limit": 500_000, "call_limit": 5}
        first = deep_call_reservation(DEEP_TOKENS, spend, limits)
        for _ in range(3):
            self.assertEqual(
                deep_call_reservation(DEEP_TOKENS, spend, limits), first)


if __name__ == "__main__":
    unittest.main()
