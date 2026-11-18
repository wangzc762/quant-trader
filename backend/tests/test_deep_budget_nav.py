# -*- coding: utf-8 -*-
"""``backend.engine.deep_budget`` 按总资产比例折算日预算的回归测试。

为什么单独一个文件：
深度分析的日预算正在从「一个与账户规模无关的 token 绝对上限」变成「按总
资产年化 x% 折算成每天多少元」。这条链路上有三个容易悄悄错掉的点：

1. **精度**：5582.36 元 × 0.5% ÷ 250 = 0.1116 元/天，保留 2 位小数就成了
   0.11，558 元级账户的 0.0112 会变成 0.01，再小直接归零 —— 预算为 0、
   深度分析全被降级，而报表上只会显示「四舍五入了一下」。
2. **坏输入**：``None`` / ``"0.5"`` / ``True`` / ``NaN`` / ``inf`` 来自部署
   配置、账户接口或手滑的调用方；它们必须变成 ``None``，绝不能在盘前抛出
   异常，也不能被静默当成 1 元或 1%。
3. **向下取整**：金额换算 token 只能保守（``math.floor``）。``int()`` 对负
   数是向零截断，靠它兜底会让「拒绝」在某些输入上变成「多给一点额度」。

验收数字：``budget_from_nav(5582.36, 0.5) == 0.1116``；
``tokens_for_yuan(0.1116) == 55_800``（默认单价 2.0 元 / 百万 token）。

所有涉及默认单价的断言都跑在 ``patch.dict(os.environ, {}, clear=True)`` 下，
测试机 / CI 上真实的 ``QT_PRICE_*`` 不会让它们随机失败；本模块的两个新函数
不连库、不写文件。

运行::

    python -X utf8 -m unittest backend.tests.test_deep_budget_nav -v
"""
import math
import os
import unittest
from unittest import mock

from backend.engine import deep_budget
from backend.engine.deep_budget import (
    NAV_PCT_MAX,
    PRICE_IN_ENV,
    TRADING_DAYS_PER_YEAR,
    budget_from_nav,
    tokens_for_yuan,
)

# 用户给的验收组：总资产 5582.36 元、年化 0.5%、每年 250 个交易日。
NAV = 5582.36
ANNUAL_PCT = 0.5
DAILY_YUAN = 0.1116
DAILY_TOKENS = 55_800


def _clean_env():
    """摘干净价格环境变量：走 ``price_in_per_mtok()`` 的默认 2.0。"""
    return mock.patch.dict(os.environ, {}, clear=True)


class DeepBudgetNavBasicTest(unittest.TestCase):
    """验收数字、4 位小数、默认交易日与 ``__all__`` 导出。"""

    def test_constants_match_contract(self):
        self.assertEqual(TRADING_DAYS_PER_YEAR, 250)
        self.assertEqual(NAV_PCT_MAX, 100.0)

    def test_classic_example_is_0_1116(self):
        amount = budget_from_nav(NAV, ANNUAL_PCT)
        self.assertIsInstance(amount, float)
        # 精确等于 0.1116：4 位小数是契约，不是「差不多」。
        self.assertEqual(amount, DAILY_YUAN)
        self.assertNotEqual(amount, 0.11)
        self.assertGreater(amount, 0.0)

    def test_two_decimals_would_lose_small_accounts(self):
        # 558 元总资产：0.01116472 元/天。2 位小数 → 0.01（少 11%）。
        small = budget_from_nav(NAV / 10, ANNUAL_PCT)
        self.assertAlmostEqual(small, 0.0112, places=4)
        self.assertGreater(small, 0.01)
        # 1000 元、年化 1%：0.04 元/天，2 位小数下已经只剩「几分钱」。
        self.assertAlmostEqual(budget_from_nav(1_000, 1.0), 0.04, places=4)

    def test_default_trading_days_is_250(self):
        # 10 万元 × 0.5% ÷ 250 = 2 元/天；若默认值不是 250，这个数立刻变。
        self.assertEqual(budget_from_nav(100_000, ANNUAL_PCT), 2.0)
        self.assertEqual(
            budget_from_nav(100_000, ANNUAL_PCT,
                            trading_days=TRADING_DAYS_PER_YEAR),
            2.0)

    def test_classic_budget_maps_to_55_800_tokens(self):
        with _clean_env():
            self.assertEqual(tokens_for_yuan(DAILY_YUAN), DAILY_TOKENS)
        self.assertEqual(tokens_for_yuan(DAILY_YUAN, price=2.0), DAILY_TOKENS)

    def test_zero_yuan_maps_to_zero_tokens(self):
        with _clean_env():
            self.assertEqual(tokens_for_yuan(0), 0)
            self.assertEqual(tokens_for_yuan(0.0), 0)
        self.assertEqual(tokens_for_yuan(0, price=2.0), 0)

    def test_budget_from_nav_ignores_env(self):
        # 契约：这两个函数不读环境变量。把额度/单价 env 设成离谱值也不影响。
        with mock.patch.dict(
                os.environ,
                {"QT_DEEP_DAILY_TOKEN_BUDGET": "1", PRICE_IN_ENV: "99"},
                clear=True):
            self.assertEqual(budget_from_nav(100_000, ANNUAL_PCT), 2.0)

    def test_new_names_are_exported(self):
        for name in ("TRADING_DAYS_PER_YEAR", "NAV_PCT_MAX",
                     "budget_from_nav", "tokens_for_yuan"):
            self.assertIn(name, deep_budget.__all__)


class DeepBudgetNavMonotonicTest(unittest.TestCase):
    """单调性：pct 翻倍 → 金额翻倍；days 翻倍 → 金额减半；nav 线性。"""

    def test_doubling_pct_doubles_amount(self):
        base = budget_from_nav(100_000, 0.5)
        doubled = budget_from_nav(100_000, 1.0)
        self.assertEqual(base, 2.0)
        self.assertEqual(doubled, 4.0)
        self.assertAlmostEqual(doubled, base * 2, places=9)
        # 真实账户在 4 位小数处会有 ±0.0001 的舍入差：0.1116 → 0.2233。
        self.assertAlmostEqual(budget_from_nav(NAV, 1.0),
                               budget_from_nav(NAV, 0.5) * 2, places=3)

    def test_doubling_days_halves_amount(self):
        self.assertEqual(budget_from_nav(100_000, 0.5), 2.0)
        self.assertEqual(budget_from_nav(100_000, 0.5, trading_days=500), 1.0)
        self.assertEqual(budget_from_nav(100_000, 0.5, trading_days=125), 4.0)

    def test_nav_scales_linearly(self):
        self.assertEqual(budget_from_nav(10_000, 0.5), 0.2)
        self.assertEqual(budget_from_nav(20_000, 0.5), 0.4)
        self.assertEqual(budget_from_nav(100_000, 0.5), 2.0)

    def test_amount_is_monotonic_in_pct_and_days(self):
        by_pct = [budget_from_nav(NAV, pct)
                  for pct in (0.01, 0.1, 0.5, 1.0, 10.0, 100.0)]
        self.assertNotIn(None, by_pct)
        self.assertEqual(by_pct, sorted(by_pct))
        by_days = [budget_from_nav(NAV, 0.5, trading_days=days)
                   for days in (1, 10, 250, 2_500)]
        self.assertNotIn(None, by_days)
        self.assertEqual(by_days, sorted(by_days, reverse=True))


class DeepBudgetNavInvalidInputTest(unittest.TestCase):
    """退化输入一律 ``None``：不抛异常、不静默当 1。"""

    def test_bad_nav_is_none(self):
        for bad in (None, "0.5", True, False, float("nan"), float("inf"),
                    float("-inf"), 0, 0.0, -1, -0.01, [], {}, object()):
            self.assertIsNone(budget_from_nav(bad, ANNUAL_PCT), bad)

    def test_huge_int_nav_is_none_not_overflow(self):
        # int 大到 float() 溢出（10**400）：必须 None，不能抛 OverflowError。
        self.assertIsNone(budget_from_nav(10 ** 400, ANNUAL_PCT))

    def test_bad_annual_pct_is_none(self):
        for bad in (None, "0.5", True, False, float("nan"), float("inf"),
                    float("-inf"), 0, 0.0, -0.5, 100.0001, 101, -1,
                    [], object()):
            self.assertIsNone(budget_from_nav(NAV, bad), bad)

    def test_bad_trading_days_is_none(self):
        for bad in (0, -250, 2.5, 250.0, True, False, None, "250", object()):
            self.assertIsNone(
                budget_from_nav(NAV, ANNUAL_PCT, trading_days=bad), bad)

    def test_valid_bounds_still_compute(self):
        # 每个非法样本旁边都要有一个合法样本，证明拒绝不是「一律 None」。
        self.assertIsNotNone(budget_from_nav(NAV, ANNUAL_PCT))
        self.assertIsNotNone(budget_from_nav(NAV, 100))
        self.assertIsNotNone(budget_from_nav(NAV, ANNUAL_PCT, trading_days=1))


class DeepBudgetNavTokensTest(unittest.TestCase):
    """``tokens_for_yuan``：单价、向下取整、脏输入与溢出。"""

    def test_default_price_is_two_yuan_per_mtok(self):
        with _clean_env():
            self.assertEqual(tokens_for_yuan(1.0), 500_000)
            self.assertEqual(tokens_for_yuan(2.0), 1_000_000)

    def test_explicit_price_overrides_env(self):
        with mock.patch.dict(os.environ, {PRICE_IN_ENV: "10"}, clear=True):
            self.assertEqual(tokens_for_yuan(1.0), 100_000)
            self.assertEqual(tokens_for_yuan(1.0, price=2.0), 500_000)

    def test_bad_yuan_is_none(self):
        for bad in (None, "0.5", True, False, float("nan"), float("inf"),
                    float("-inf"), -0.01, -1, 10 ** 400, [], object()):
            with _clean_env():
                self.assertIsNone(tokens_for_yuan(bad), bad)

    def test_bad_price_is_none(self):
        for bad in (0, 0.0, -1, -0.5, float("nan"), float("inf"),
                    float("-inf"), True, False, "2", [], object()):
            self.assertIsNone(tokens_for_yuan(1.0, price=bad), bad)

    def test_zero_yuan_with_bad_price_is_still_none(self):
        # price 先于 yuan == 0 校验：坏配置不该因为「今天预算 0 元」看起来生效。
        self.assertIsNone(tokens_for_yuan(0, price=0))
        self.assertIsNone(tokens_for_yuan(0, price=-1))

    def test_free_price_env_does_not_mean_infinite_tokens(self):
        # QT_PRICE_IN_PER_MTOK=0 是合法的「免费」配置，但没有 token 上限可算。
        with mock.patch.dict(os.environ, {PRICE_IN_ENV: "0"}, clear=True):
            self.assertIsNone(tokens_for_yuan(1.0))

    def test_floor_not_round(self):
        # 0.0000058 元 ÷ 2 × 1e6 = 2.9 token → 只能给 2（四舍五入会给 3）。
        self.assertEqual(tokens_for_yuan(0.0000058, price=2.0), 2)
        # 4.5 → 4；5.05 → 5。
        self.assertEqual(tokens_for_yuan(0.000009, price=2.0), 4)
        self.assertEqual(tokens_for_yuan(0.0000101, price=2.0), 5)

    def test_overflowing_ratio_is_none_not_raise(self):
        # 1e308 元 / 2 元 × 1e6 在 float 里溢出成 inf，floor 会抛 OverflowError。
        self.assertIsNone(tokens_for_yuan(1e308))
        self.assertIsNone(tokens_for_yuan(1e9, price=1e-300))


class DeepBudgetNavBoundaryTest(unittest.TestCase):
    """边界：年化 100%、单交易日、极大 token 数与极大总资产。"""

    def test_pct_at_max(self):
        self.assertEqual(budget_from_nav(1_000, NAV_PCT_MAX), 4.0)
        self.assertEqual(budget_from_nav(1_000, 100), 4.0)

    def test_single_trading_day(self):
        self.assertEqual(budget_from_nav(100_000, 0.5, trading_days=1), 500.0)
        self.assertAlmostEqual(budget_from_nav(NAV, 0.5, trading_days=1),
                               27.9118, places=4)

    def test_huge_nav_stays_finite(self):
        self.assertEqual(budget_from_nav(1e9, 0.5), 20_000.0)
        amount = budget_from_nav(1e308, 0.5)
        self.assertTrue(math.isfinite(amount))
        self.assertGreater(amount, 0.0)

    def test_overflowing_budget_is_none_not_inf(self):
        # 1e308 元 × 100% 在 float 里溢出成 inf：日预算不可用，按「算不出来」
        # 返回 None，绝不能让 inf 流进后续的比较 / 取小。
        self.assertIsNone(budget_from_nav(1e308, 100))

    def test_huge_token_count_is_positive_int(self):
        tokens = tokens_for_yuan(1e9)
        self.assertIsInstance(tokens, int)
        self.assertGreater(tokens, 0)
        self.assertEqual(tokens, 500_000_000_000_000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
