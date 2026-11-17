# -*- coding: utf-8 -*-
"""``backend.engine.deep_budget`` 的**金额**口径回归测试（全打桩，不连 Mongo）。

为什么单独一个文件：
日报要给「今天深度分析花了多少钱」，而金额 = 输入 token × 输入单价 +
输出 token × 输出单价。这条链路有三个失败模式，且都不是「算错一点」：

1. **单价来自环境变量**：部署环境一个笔误（``"abc"`` / ``"-1"`` / ``"inf"``）
   就能让日报里的钱变成负数或 ``inf``，所以脏值必须回退默认 2.0 / 8.0，
   而 ``"0"``（免费额度 / 自建推理）必须原样生效。
2. **token 是脏的**：``token_usage`` 里可能有 ``None``、字符串数字、负数、
   ``NaN``；金额函数只能把它们按 0 计，绝不能抛。
3. **日报不能失败**：``cost_of_spend`` 是日报的旁路一步，缺键、类型不对、
   读不到账都必须降级成 ``0.0``。

验收数字：``estimate_cost(360172, 204923) == 2.36``
（360172/1e6*2 + 204923/1e6*8 = 0.720344 + 1.639384 = 2.359728 → 四舍五入到分）。

所有用例都用 ``patch.dict(os.environ, ..., clear=True)`` 把价格环境变量清干净，
所以测试机上的真实配置不会影响断言；``spend_today`` 走假 DB，绝不去连 Mongo。

运行::

    python -X utf8 -m unittest backend.tests.test_deep_budget_cost -v
"""
import os
import unittest
from unittest import mock

from backend.engine import deep_budget
from backend.engine.deep_budget import (
    DEFAULT_PRICE_IN_PER_MTOK,
    DEFAULT_PRICE_OUT_PER_MTOK,
    PRICE_IN_ENV,
    PRICE_OUT_ENV,
    cost_of_spend,
    estimate_cost,
    price_in_per_mtok,
    price_out_per_mtok,
)

# 验收用例的两个 token 数：一次真实深度分析的输入/输出规模。
ACCEPT_PROMPT = 360_172
ACCEPT_COMPLETION = 204_923
ACCEPT_COST = 2.36


def _clean_env():
    """把价格环境变量摘干净（默认价环境）。

    用 ``clear=True`` 连别的变量一起清掉：测试机 / CI 上的真实 ``QT_PRICE_*``
    不该让「默认价」断言随机失败。只 patch ``os.environ``，不碰 Mongo。
    """
    return mock.patch.dict(os.environ, {}, clear=True)


class DeepBudgetCostPriceTest(unittest.TestCase):
    """``price_in_per_mtok`` / ``price_out_per_mtok``：默认值、env、脏值。"""

    def test_defaults_are_two_and_eight(self):
        self.assertEqual(DEFAULT_PRICE_IN_PER_MTOK, 2.0)
        self.assertEqual(DEFAULT_PRICE_OUT_PER_MTOK, 8.0)
        with _clean_env():
            self.assertEqual(price_in_per_mtok(), 2.0)
            self.assertEqual(price_out_per_mtok(), 8.0)

    def test_env_names_are_stable(self):
        # 部署脚本 / docker-compose 按这两个名字配置，改名等于静默失效。
        self.assertEqual(PRICE_IN_ENV, "QT_PRICE_IN_PER_MTOK")
        self.assertEqual(PRICE_OUT_ENV, "QT_PRICE_OUT_PER_MTOK")

    def test_env_overrides_both_prices(self):
        with mock.patch.dict(
                os.environ,
                {PRICE_IN_ENV: "3.5", PRICE_OUT_ENV: "9.25"},
                clear=True):
            self.assertEqual(price_in_per_mtok(), 3.5)
            self.assertEqual(price_out_per_mtok(), 9.25)

    def test_zero_price_is_valid(self):
        # 0 = 免费（自建推理 / 赠送额度），必须原样返回，不能被当成「没配」。
        with mock.patch.dict(
                os.environ,
                {PRICE_IN_ENV: "0", PRICE_OUT_ENV: "0.0"},
                clear=True):
            self.assertEqual(price_in_per_mtok(), 0.0)
            self.assertEqual(price_out_per_mtok(), 0.0)

    def test_invalid_prices_fall_back_to_defaults(self):
        dirty = ("abc", "-1", "inf", "-inf", "nan", "", "   ", "\t\n",
                 "2,0", "2元", "None")
        for raw in dirty:
            with mock.patch.dict(
                    os.environ,
                    {PRICE_IN_ENV: raw, PRICE_OUT_ENV: raw},
                    clear=True):
                self.assertEqual(price_in_per_mtok(), 2.0, raw)
                self.assertEqual(price_out_per_mtok(), 8.0, raw)

    def test_whitespace_is_stripped(self):
        with mock.patch.dict(
                os.environ,
                {PRICE_IN_ENV: " 3 ", PRICE_OUT_ENV: "9\n"},
                clear=True):
            self.assertEqual(price_in_per_mtok(), 3.0)
            self.assertEqual(price_out_per_mtok(), 9.0)

    def test_scientific_notation_is_accepted(self):
        # float("1e3") == 1000.0 是合法格式（贵，但格式没说错），不该被拦。
        with mock.patch.dict(os.environ, {PRICE_IN_ENV: "1e3"}, clear=True):
            self.assertEqual(price_in_per_mtok(), 1000.0)
            self.assertEqual(price_out_per_mtok(), 8.0)   # 另一个不受影响

    def test_each_price_is_independent(self):
        with mock.patch.dict(os.environ, {PRICE_OUT_ENV: "10"}, clear=True):
            self.assertEqual(price_in_per_mtok(), 2.0)
            self.assertEqual(price_out_per_mtok(), 10.0)

    def test_env_is_read_at_call_time_not_import_time(self):
        # 容器/测试都可能先 import 再改 env；缓存住就会让覆盖看起来「没生效」。
        with _clean_env():
            self.assertEqual(price_in_per_mtok(), 2.0)
        with mock.patch.dict(os.environ, {PRICE_IN_ENV: "5"}, clear=True):
            self.assertEqual(price_in_per_mtok(), 5.0)

    def test_getters_do_not_touch_mongo(self):
        # 新增代码不得在 import 期 / 取价时访问 Mongo。
        with mock.patch("backend.db.get_db") as get_db, _clean_env():
            price_in_per_mtok()
            price_out_per_mtok()
        get_db.assert_not_called()


class DeepBudgetCostEstimateTest(unittest.TestCase):
    """``estimate_cost``：验收数字、两位小数、脏 token 按 0 且不抛。"""

    def test_acceptance_number_is_2_36(self):
        # 360172/1e6*2 + 204923/1e6*8 = 0.720344 + 1.639384 = 2.359728 → 2.36
        with _clean_env():
            self.assertEqual(estimate_cost(ACCEPT_PROMPT, ACCEPT_COMPLETION),
                             ACCEPT_COST)

    def test_acceptance_number_moves_with_env_override(self):
        # 同一个 token 数在免费单价下当然是 0：证明单价真的走了 env 覆盖。
        with mock.patch.dict(
                os.environ,
                {PRICE_IN_ENV: "0", PRICE_OUT_ENV: "0"},
                clear=True):
            self.assertEqual(estimate_cost(ACCEPT_PROMPT, ACCEPT_COMPLETION), 0.0)

    def test_returns_float_rounded_to_two_decimals(self):
        with _clean_env():
            cost = estimate_cost(ACCEPT_PROMPT, ACCEPT_COMPLETION)
        self.assertIs(type(cost), float)
        self.assertEqual(round(cost, 2), cost)      # 已经是两位小数
        self.assertNotEqual(cost, 2.359728)         # 不是 6 位精度

    def test_third_decimal_is_rounded(self):
        # 1e6 token × 1.239 元/百万 = 1.239 元 → 1.24（进位）
        self.assertEqual(estimate_cost(1_000_000, 0, price_in=1.239), 1.24)
        # 1e6 token × 1.234 元/百万 = 1.234 元 → 1.23（舍去）
        self.assertEqual(estimate_cost(1_000_000, 0, price_in=1.234), 1.23)

    def test_none_tokens_count_as_zero(self):
        with _clean_env():
            self.assertEqual(estimate_cost(None, None), 0.0)
            # 只有输出侧：204923 × 8 / 1e6 = 1.639384 → 1.64
            self.assertEqual(estimate_cost(None, ACCEPT_COMPLETION), 1.64)
            # 只有输入侧：360172 × 2 / 1e6 = 0.720344 → 0.72
            self.assertEqual(estimate_cost(ACCEPT_PROMPT, None), 0.72)

    def test_numeric_strings_are_accepted(self):
        with _clean_env():
            self.assertEqual(estimate_cost("360172", "204923"), ACCEPT_COST)

    def test_negative_tokens_count_as_zero(self):
        with _clean_env():
            self.assertEqual(estimate_cost(-1, 0), 0.0)
            self.assertEqual(estimate_cost("-5", "0"), 0.0)
            self.assertEqual(estimate_cost(ACCEPT_PROMPT, -1), 0.72)

    def test_nan_and_inf_tokens_count_as_zero(self):
        with _clean_env():
            for bad in (float("nan"), float("inf"), float("-inf")):
                self.assertEqual(estimate_cost(bad, bad), 0.0, bad)

    def test_garbage_tokens_never_raise(self):
        for bad in ("abc", {}, [], object(), True, False):
            with _clean_env():
                self.assertEqual(estimate_cost(bad, bad), 0.0, bad)

    def test_explicit_prices_override_env(self):
        with mock.patch.dict(
                os.environ,
                {PRICE_IN_ENV: "99", PRICE_OUT_ENV: "99"},
                clear=True):
            self.assertEqual(
                estimate_cost(1_000_000, 1_000_000,
                              price_in=2, price_out=8), 10.0)

    def test_explicit_zero_price_means_free(self):
        self.assertEqual(
            estimate_cost(1_000_000, 1_000_000, price_in=0, price_out=0), 0.0)

    def test_bad_explicit_prices_count_as_zero(self):
        # 显式传价 = 调用方已经决定；坏值按 0（与 deep_cost_report 同口径），
        # 不会偷偷换成默认价 —— 否则「传错了」会变成「看起来算对了」。
        for bad in ("abc", -1, float("nan"), float("inf"), True):
            self.assertEqual(
                estimate_cost(1_000_000, 0, price_in=bad), 0.0, bad)


class _CostCursor:
    """假游标：迭代时吐出预先给好的文档。"""

    def __init__(self, docs):
        self._docs = list(docs)

    def __iter__(self):
        return iter(self._docs)


class _CostCollection:
    """假集合：记录每次 ``find``，用来证伪「为了算钱多发一次查询」。"""

    def __init__(self, docs=None, error=None):
        self.docs = list(docs or [])
        self.error = error
        self.calls = []

    def find(self, query, projection=None):
        self.calls.append((query, projection))
        if self.error is not None:
            raise self.error
        return _CostCursor(self.docs)


class _CostDB:
    """假数据库：``db["token_usage"]`` 返回同一个假集合。"""

    def __init__(self, collection):
        self.collection = collection
        self.requested = []

    def __getitem__(self, name):
        self.requested.append(name)
        return self.collection


class DeepBudgetCostSpendTest(unittest.TestCase):
    """``spend_today``：原有键序不变、新增三键、且不额外查库。"""

    DOCS = [
        {"prompt_tokens": 360_172, "completion_tokens": 204_923, "ok": True},
        {"prompt_tokens": 1_000, "completion_tokens": 500, "ok": False},
    ]

    def _spend(self, docs=None, error=None):
        """跑一次 ``spend_today``，同时把假集合交回去检查查询次数。"""
        collection = _CostCollection(
            self.DOCS if docs is None else docs, error=error)
        return deep_budget.spend_today(db=_CostDB(collection)), collection

    def test_original_keys_and_order_are_unchanged(self):
        # 改动前返回 4 个键；前四个键名与顺序必须逐字不变（调用方按 key 取，
        # 但键序被报表/日志按 *spend.values() 展开过，顺序也是契约的一部分）。
        spend, _collection = self._spend()
        self.assertEqual(list(spend)[:4],
                         ["tokens", "calls", "failed", "unavailable"])
        self.assertEqual(spend["tokens"], 566_595)
        self.assertEqual(spend["calls"], 2)
        self.assertEqual(spend["failed"], 1)
        self.assertFalse(spend["unavailable"])

    def test_new_keys_are_appended_in_order(self):
        spend, _collection = self._spend()
        self.assertEqual(list(spend),
                         ["tokens", "calls", "failed", "unavailable",
                          "prompt_tokens", "completion_tokens", "cost"])
        self.assertEqual(spend["prompt_tokens"], 361_172)
        self.assertEqual(spend["completion_tokens"], 205_423)
        self.assertEqual(spend["prompt_tokens"] + spend["completion_tokens"],
                         spend["tokens"])

    def test_cost_matches_estimate_cost_of_split(self):
        with _clean_env():
            spend, _collection = self._spend()
            expected = estimate_cost(spend["prompt_tokens"],
                                     spend["completion_tokens"])
        self.assertEqual(spend["cost"], expected)
        # 361172*2/1e6 + 205423*8/1e6 = 2.365728 → 2.37
        self.assertEqual(spend["cost"], 2.37)
        # 反例：拿总量按单一（输入）价折算只有 1.13，说明两侧分价确实生效了。
        self.assertNotEqual(spend["cost"],
                            round(spend["tokens"] * 2.0 / 1_000_000.0, 2))

    def test_cost_uses_env_override(self):
        with mock.patch.dict(
                os.environ,
                {PRICE_IN_ENV: "0", PRICE_OUT_ENV: "0"},
                clear=True):
            spend, _collection = self._spend()
        self.assertEqual(spend["cost"], 0.0)
        self.assertEqual(spend["tokens"], 566_595)   # token 不受单价影响

    def test_no_extra_mongo_query_for_cost(self):
        _spend, collection = self._spend()
        self.assertEqual(len(collection.calls), 1)   # 只 find 一次
        _query, projection = collection.calls[0]
        # 原实现本来就取了这两个字段 —— 所以拆分不需要新查询。
        self.assertEqual(projection["prompt_tokens"], 1)
        self.assertEqual(projection["completion_tokens"], 1)

    def test_unavailable_returns_zeros_not_none(self):
        spend = deep_budget.spend_today(db=None)
        self.assertTrue(spend["unavailable"])
        self.assertEqual(list(spend),
                         ["tokens", "calls", "failed", "unavailable",
                          "prompt_tokens", "completion_tokens", "cost"])
        for key in ("prompt_tokens", "completion_tokens", "cost"):
            self.assertEqual(spend[key], 0, key)
            self.assertIsNotNone(spend[key], key)    # 日报要能直接格式化

    def test_query_error_returns_zeros_not_none(self):
        spend, _collection = self._spend(error=RuntimeError("mongo down"))
        self.assertTrue(spend["unavailable"])
        self.assertEqual(spend["cost"], 0)
        self.assertEqual(spend["prompt_tokens"], 0)

    def test_empty_day_costs_zero(self):
        with _clean_env():
            spend, _collection = self._spend(docs=[])
        self.assertEqual(spend["tokens"], 0)
        self.assertEqual(spend["cost"], 0.0)
        self.assertFalse(spend["unavailable"])

    def test_dirty_token_fields_do_not_break_cost(self):
        docs = [
            {"prompt_tokens": None, "completion_tokens": "abc"},
            {"prompt_tokens": -5, "completion_tokens": True},
        ]
        with _clean_env():
            spend, _collection = self._spend(docs=docs)
        self.assertEqual(spend["tokens"], 0)
        self.assertEqual(spend["prompt_tokens"], 0)
        self.assertEqual(spend["completion_tokens"], 0)
        self.assertEqual(spend["cost"], 0.0)
        self.assertEqual(spend["calls"], 2)          # 坏值仍算一次调用

    def test_spend_from_docs_still_has_only_three_keys(self):
        # 重构内部汇总函数后，公开函数的返回值一个键都不能多。
        docs = [{"prompt_tokens": 7, "completion_tokens": 3, "ok": True}]
        self.assertEqual(deep_budget.spend_from_docs(docs),
                         {"tokens": 10, "calls": 1, "failed": 0})


class DeepBudgetCostHelperTest(unittest.TestCase):
    """``cost_of_spend``：日报的唯一入口，任何输入都不许抛。"""

    def test_reads_split_from_spend_dict(self):
        spend = {
            "tokens": 566_595, "calls": 2, "failed": 1, "unavailable": False,
            "prompt_tokens": ACCEPT_PROMPT,
            "completion_tokens": ACCEPT_COMPLETION,
            "cost": ACCEPT_COST,
        }
        with _clean_env():
            self.assertEqual(cost_of_spend(spend), ACCEPT_COST)

    def test_matches_spend_today_cost(self):
        collection = _CostCollection([
            {"prompt_tokens": ACCEPT_PROMPT,
             "completion_tokens": ACCEPT_COMPLETION, "ok": True},
        ])
        with _clean_env():
            spend = deep_budget.spend_today(db=_CostDB(collection))
            self.assertEqual(cost_of_spend(spend), spend["cost"])

    def test_missing_keys_are_zero(self):
        self.assertEqual(cost_of_spend({}), 0.0)
        self.assertEqual(cost_of_spend({"unavailable": False}), 0.0)
        # 只有输入侧：360172 × 2 / 1e6 = 0.72
        self.assertEqual(cost_of_spend({"prompt_tokens": ACCEPT_PROMPT}), 0.72)

    def test_bad_types_are_zero(self):
        for bad in (
            {"prompt_tokens": "abc", "completion_tokens": {}},
            {"prompt_tokens": [1, 2], "completion_tokens": object()},
            {"prompt_tokens": float("nan"), "completion_tokens": float("inf")},
        ):
            self.assertEqual(cost_of_spend(bad), 0.0, bad)

    def test_negative_values_are_zero(self):
        self.assertEqual(
            cost_of_spend({"prompt_tokens": -1, "completion_tokens": -1}), 0.0)

    def test_unavailable_is_zero_even_with_numbers(self):
        # 读不到账时「0 元」只是可展示的降级值：宁可显示 0，也不许拿旧账/假账
        # 编一个金额出来，更不许抛。
        spend = {"prompt_tokens": ACCEPT_PROMPT,
                 "completion_tokens": ACCEPT_COMPLETION,
                 "unavailable": True}
        self.assertEqual(cost_of_spend(spend), 0.0)

    def test_non_mapping_is_zero(self):
        for value in (None, 0, ACCEPT_COST, "abc", [1, 2], object()):
            self.assertEqual(cost_of_spend(value), 0.0, value)

    def test_recomputes_with_current_prices(self):
        # 不读 spend["cost"]：换部署/调价后，同一份账本要按当前单价重算。
        spend = {"prompt_tokens": 1_000_000, "completion_tokens": 0,
                 "unavailable": False, "cost": 123.0}
        with _clean_env():
            self.assertEqual(cost_of_spend(spend), 2.0)
        with mock.patch.dict(os.environ, {PRICE_IN_ENV: "3"}, clear=True):
            self.assertEqual(cost_of_spend(spend), 3.0)

    def test_never_raises_on_hostile_mapping(self):
        class _Hostile(dict):
            def get(self, key, default=None):
                raise RuntimeError("boom")

        self.assertEqual(cost_of_spend(_Hostile()), 0.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
