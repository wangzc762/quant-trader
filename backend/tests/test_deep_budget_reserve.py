# -*- coding: utf-8 -*-
"""``backend.engine.deep_budget`` 储备估算的回归测试：p90 预留值与「还能跑几次」。

为什么单独测这一节：
``MIN_RESERVE_TOKENS`` 之类的常数一旦写死，就会同时制造两种错误——高估时
本来能跑的深度分析被降级，低估时跑到一半才发现超预算，盘前任务照样超时。
储备估算的职责是把「最近真实花了多少」变成「这一次大概要占多少」，所以这里
锁三类契约：

1. **分位数的定义**：最近秩法 ``ceil(q*n)-1``，空样本 / 全脏值 → ``None``，
   而不是 0（0 会让上层把预留值算成「不用预留」）。
2. **脏样本只该让估算更保守**：``True`` / ``"111000"`` / 负数 / ``NaN`` 全部
   丢弃；``floor`` / ``ceiling`` 必须夹住结果。
3. **读库失败不炸盘前**：``recent_call_tokens`` 的任何异常都返回 ``[]``，
   上层自然回退到兜底值；查询条件必须带 ``scene`` 且按时间降序。
"""
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from backend.engine import deep_budget as deep_budget_mod
from backend.engine.deep_budget import (
    DEEP_SCENE,
    MIN_RESERVE_TOKENS,
    RESERVE_HISTORY_DAYS,
    RESERVE_HISTORY_LIMIT,
    percentile,
    recent_call_tokens,
    reserve_from_history,
    reserve_from_tokens,
    runs_left,
)

FLOOR = MIN_RESERVE_TOKENS


def _utc_iso(moment: datetime) -> str:
    """与 ``llm_usage`` 一致的写法：UTC + 毫秒。"""
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def _ago(**delta) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**delta)


class _ReserveCursor:
    """假游标：只记录 ``sort`` / ``limit``，迭代时吐预先给好的文档。"""

    def __init__(self, docs):
        self._docs = list(docs)
        self.sort_calls = []
        self.limit_calls = []

    def sort(self, key, direction):
        self.sort_calls.append((key, direction))
        return self

    def limit(self, value):
        self.limit_calls.append(value)
        return self

    def __iter__(self):
        return iter(self._docs)


class _ReserveCollection:
    """假集合：记录 ``find`` 的查询条件，可注入异常模拟 Mongo 挂掉。"""

    def __init__(self, docs=(), error=None):
        self.docs = list(docs)
        self.error = error
        self.find_calls = []
        self.cursor = None

    def find(self, query, projection=None):
        if self.error is not None:
            raise self.error
        self.find_calls.append((query, projection))
        self.cursor = _ReserveCursor(self.docs)
        return self.cursor


class _ReserveDB:
    """假数据库：``db["token_usage"]`` 返回同一个假集合。"""

    def __init__(self, collection):
        self.collection = collection
        self.names = []

    def __getitem__(self, name):
        self.names.append(name)
        return self.collection


class DepthBudgetReservePercentileTest(unittest.TestCase):
    """``percentile``：最近秩法，空 / 全非法 → None。"""

    def test_single_sample(self):
        self.assertEqual(percentile([111_000], 0.9), 111_000)

    def test_empty_and_non_iterable(self):
        self.assertIsNone(percentile([], 0.9))
        self.assertIsNone(percentile(None, 0.9))
        self.assertIsNone(percentile(12345, 0.9))   # 不可迭代的数字

    def test_all_invalid_values(self):
        self.assertIsNone(percentile([None, True, False, "111000", -1], 0.9))

    def test_odd_count_nearest_rank(self):
        values = [100, 200, 300, 400, 500]
        # n=5, q=0.9 → ceil(4.5)-1 = 4 → 最大样本
        self.assertEqual(percentile(values, 0.9), 500)
        # n=5, q=0.5 → ceil(2.5)-1 = 2 → 中位
        self.assertEqual(percentile(values, 0.5), 300)

    def test_even_count_rank(self):
        values = [10, 20, 30, 40]
        # n=4：q=0.5 → ceil(2)-1 = 1（下中位，最近秩法的定义）
        self.assertEqual(percentile(values, 0.5), 20)
        # q=0.6 → ceil(2.4)-1 = 2（上中位）
        self.assertEqual(percentile(values, 0.6), 30)

    def test_quantile_bounds_are_clamped(self):
        values = [10, 20, 30]
        self.assertEqual(percentile(values, 0.0), 10)
        self.assertEqual(percentile(values, 1.0), 30)
        self.assertEqual(percentile(values, -1), 10)   # 越界夹到端点
        self.assertEqual(percentile(values, 2), 30)

    def test_invalid_samples_do_not_participate_in_ranking(self):
        mixed = [None, "9", True, -5, float("nan"), 100, 200, 300]
        self.assertEqual(percentile(mixed, 0.9), 300)
        self.assertEqual(percentile(mixed, 0.0), 100)

    def test_rounds_half_up(self):
        self.assertEqual(percentile([100.4], 1.0), 100)
        # 四舍五入，不是 Python round 的银行家舍入（round(100.5) == 100）
        self.assertEqual(percentile([100.5], 1.0), 101)


class DepthBudgetReserveFromTokensTest(unittest.TestCase):
    """``reserve_from_tokens``：纯函数，floor / ceiling / 脏样本。"""

    def test_no_usable_samples_falls_back_to_floor(self):
        self.assertEqual(reserve_from_tokens([]), FLOOR)
        self.assertEqual(reserve_from_tokens(None), FLOOR)
        self.assertEqual(reserve_from_tokens(["111000", True, -1]), FLOOR)

    def test_p90_of_five_samples(self):
        tokens = [100_000, 200_000, 300_000, 400_000, 500_000]
        self.assertEqual(reserve_from_tokens(tokens), 500_000)

    def test_below_floor_is_raised_to_floor(self):
        self.assertEqual(reserve_from_tokens([10_000, 20_000]), FLOOR)

    def test_ceiling_clips_the_estimate(self):
        self.assertEqual(reserve_from_tokens([900_000], ceiling=200_000), 200_000)
        self.assertEqual(reserve_from_tokens([300_000], ceiling=200_000), 200_000)
        # ceiling 高于估算值时不放大小结果
        self.assertEqual(reserve_from_tokens([300_000], ceiling=900_000), 300_000)
        self.assertEqual(reserve_from_tokens([300_000], ceiling=None), 300_000)

    def test_dirty_samples_are_dropped(self):
        # bool 不算数字；字符串、负数、None 也不算，只剩 300_000。
        dirty = [True, False, "500000", -1, None, 300_000]
        self.assertEqual(reserve_from_tokens(dirty), 300_000)

    def test_custom_floor(self):
        self.assertEqual(reserve_from_tokens([], floor=0), 0)
        self.assertEqual(reserve_from_tokens([50_000], floor=0), 50_000)
        self.assertEqual(reserve_from_tokens([50_000], floor=80_000), 80_000)

    def test_quantile_is_configurable(self):
        values = [100_000, 200_000, 300_000, 400_000]
        # q=0.5 → ceil(2)-1 = 1 → 200k
        self.assertEqual(reserve_from_tokens(values, quantile=0.5), 200_000)
        self.assertEqual(reserve_from_tokens(values, quantile=1.0), 400_000)

    def test_result_is_plain_int(self):
        out = reserve_from_tokens([123_456.7])
        self.assertEqual(out, 123_457)          # 四舍五入
        self.assertIs(type(out), int)           # 不是 bool、不是 float


class DepthBudgetReserveRecentCallsTest(unittest.TestCase):
    """``recent_call_tokens``：读库口径、容错、排序。"""

    def _patch_db(self, collection):
        return mock.patch("backend.db.get_db", return_value=_ReserveDB(collection))

    def test_query_is_scoped_to_deep_scene_and_sorted_desc(self):
        col = _ReserveCollection([
            {"prompt_tokens": 100_000, "completion_tokens": 11_000,
             "created_at": _utc_iso(_ago(hours=2))},
        ])
        with self._patch_db(col):
            tokens = recent_call_tokens()
        self.assertEqual(tokens, [111_000])
        query, projection = col.find_calls[0]
        self.assertEqual(query["scene"], DEEP_SCENE)
        self.assertIn("$gte", query["created_at"])
        self.assertEqual(col.cursor.sort_calls, [("created_at", -1)])
        self.assertEqual(col.cursor.limit_calls, [RESERVE_HISTORY_LIMIT])
        self.assertEqual(projection["_id"], 0)
        self.assertEqual(projection["prompt_tokens"], 1)
        self.assertEqual(projection["completion_tokens"], 1)

    def test_default_window_is_two_weeks(self):
        col = _ReserveCollection([])
        before = datetime.now(timezone.utc)
        with self._patch_db(col):
            recent_call_tokens()
        cutoff = datetime.fromisoformat(col.find_calls[0][0]["created_at"]["$gte"])
        expected = before - timedelta(days=RESERVE_HISTORY_DAYS)
        self.assertLess(abs((cutoff - expected).total_seconds()), 120)

    def test_orders_newest_first_and_sums_prompt_with_completion(self):
        now = datetime.now(timezone.utc)
        docs = [
            {"prompt_tokens": 10, "completion_tokens": 1,
             "created_at": _utc_iso(now - timedelta(days=3))},
            {"prompt_tokens": 20, "completion_tokens": 2,
             "created_at": _utc_iso(now - timedelta(hours=1))},
            {"prompt_tokens": 30, "completion_tokens": 3,
             "created_at": _utc_iso(now - timedelta(days=1))},
        ]
        with self._patch_db(_ReserveCollection(docs)):
            tokens = recent_call_tokens()
        # 最新在前：22 → 33 → 11（不是按插入顺序，也不是按 token 大小）
        self.assertEqual(tokens, [22, 33, 11])

    def test_accepts_datetime_and_string_created_at(self):
        now = datetime.now(timezone.utc)
        docs = [
            {"prompt_tokens": 5, "completion_tokens": 1,
             "created_at": now - timedelta(hours=2)},                  # datetime
            {"prompt_tokens": 7, "completion_tokens": 3,
             "created_at": _utc_iso(now - timedelta(hours=1))},        # ISO 字符串
            {"prompt_tokens": 9, "completion_tokens": 9,
             "created_at": _utc_iso(now - timedelta(hours=3)).replace("+00:00", "Z")},
        ]
        with self._patch_db(_ReserveCollection(docs)):
            tokens = recent_call_tokens()
        self.assertEqual(tokens, [10, 6, 18])

    def test_skips_old_and_dirty_documents(self):
        now = datetime.now(timezone.utc)
        docs = [
            {"prompt_tokens": 1_000, "completion_tokens": 0,
             "created_at": _utc_iso(now - timedelta(days=30))},        # 超出 14 天窗口
            {"prompt_tokens": 0, "completion_tokens": 0,
             "created_at": _utc_iso(now)},                             # 0 token
            {"prompt_tokens": -5, "completion_tokens": 0,
             "created_at": _utc_iso(now)},                             # 负数
            {"prompt_tokens": True, "completion_tokens": 0,
             "created_at": _utc_iso(now)},                             # bool 不算 token
            {"created_at": _utc_iso(now)},                             # 缺 token 字段
            {"prompt_tokens": 9, "completion_tokens": 1,
             "created_at": "not-a-date"},                              # 坏时间
            {"prompt_tokens": 9, "completion_tokens": 1},              # 缺 created_at
            None, "junk", 42,                                          # 非 mapping
            {"prompt_tokens": 40, "completion_tokens": 2,
             "created_at": _utc_iso(now - timedelta(hours=3))},        # 唯一有效
        ]
        with self._patch_db(_ReserveCollection(docs)):
            tokens = recent_call_tokens()
        self.assertEqual(tokens, [42])

    def test_days_and_limit_are_forwarded(self):
        now = datetime.now(timezone.utc)
        docs = [
            {"prompt_tokens": 9, "completion_tokens": 1,
             "created_at": _utc_iso(now - timedelta(days=4))},         # 3 天窗口外
            {"prompt_tokens": 5, "completion_tokens": 5,
             "created_at": _utc_iso(now - timedelta(days=1))},
        ]
        col = _ReserveCollection(docs)
        before = datetime.now(timezone.utc)
        with self._patch_db(col):
            tokens = recent_call_tokens(days=3, limit=5)
        self.assertEqual(tokens, [10])
        self.assertEqual(col.cursor.limit_calls, [5])
        cutoff = datetime.fromisoformat(col.find_calls[0][0]["created_at"]["$gte"])
        self.assertLess(abs((cutoff - (before - timedelta(days=3))).total_seconds()), 120)

    def test_get_db_failure_returns_empty_list(self):
        with mock.patch("backend.db.get_db", side_effect=RuntimeError("no mongo")):
            self.assertEqual(recent_call_tokens(), [])

    def test_query_error_returns_empty_list(self):
        col = _ReserveCollection(error=RuntimeError("mongo down"))
        with self._patch_db(col):
            self.assertEqual(recent_call_tokens(), [])

    def test_missing_db_returns_empty_list(self):
        with mock.patch("backend.db.get_db", return_value=None):
            self.assertEqual(recent_call_tokens(), [])


class DepthBudgetReserveFromHistoryTest(unittest.TestCase):
    """``reserve_from_history``：查询为空时回退 floor，参数要透传。"""

    def test_empty_history_falls_back_to_floor(self):
        with mock.patch.object(deep_budget_mod, "recent_call_tokens", return_value=[]):
            self.assertEqual(reserve_from_history(), FLOOR)

    def test_uses_p90_of_history(self):
        samples = [100_000, 200_000, 300_000]
        with mock.patch.object(
                deep_budget_mod, "recent_call_tokens", return_value=samples) as recent:
            self.assertEqual(reserve_from_history(days=7), 300_000)
        recent.assert_called_once_with(days=7, limit=RESERVE_HISTORY_LIMIT)

    def test_query_failure_falls_back_to_floor(self):
        with mock.patch.object(
                deep_budget_mod, "recent_call_tokens", side_effect=RuntimeError("boom")):
            self.assertEqual(reserve_from_history(), FLOOR)

    def test_ceiling_still_applies_to_history_estimate(self):
        with mock.patch.object(
                deep_budget_mod, "recent_call_tokens", return_value=[900_000]):
            self.assertEqual(reserve_from_history(ceiling=400_000), 400_000)


class DepthBudgetReserveRunsLeftTest(unittest.TestCase):
    """``runs_left``：0 = 不限，缺少分母时返回 None 而不是 0。"""

    def test_unlimited_token_limit_returns_none(self):
        self.assertIsNone(runs_left({"tokens": 0}, {"token_limit": 0}, 120_000))

    def test_negative_or_missing_token_limit_returns_none(self):
        self.assertIsNone(runs_left({"tokens": 0}, {"token_limit": -500}, 120_000))
        self.assertIsNone(runs_left({"tokens": 0}, {}, 120_000))

    def test_nonpositive_reserve_returns_none(self):
        limits = {"token_limit": 900_000}
        self.assertIsNone(runs_left({"tokens": 0}, limits, 0))
        self.assertIsNone(runs_left({"tokens": 0}, limits, -1))
        self.assertIsNone(runs_left({"tokens": 0}, limits, None))
        self.assertIsNone(runs_left({"tokens": 0}, limits, "abc"))
        self.assertIsNone(runs_left({"tokens": 0}, limits, True))

    def test_plain_division(self):
        self.assertEqual(
            runs_left({"tokens": 300_000}, {"token_limit": 900_000}, 120_000), 5)
        self.assertEqual(
            runs_left({"tokens": 0}, {"token_limit": 900_000}, 120_000), 7)

    def test_call_limit_can_be_the_stricter_one(self):
        spend = {"tokens": 0, "calls": 4}
        limits = {"token_limit": 900_000, "call_limit": 5}
        # token 维度 7 次，次数只剩 1 次 → 报 1
        self.assertEqual(runs_left(spend, limits, 120_000), 1)

    def test_used_beyond_limit_is_zero_not_negative(self):
        self.assertEqual(
            runs_left({"tokens": 1_000_000}, {"token_limit": 900_000}, 120_000), 0)
        self.assertEqual(
            runs_left({"tokens": 0, "calls": 9},
                      {"token_limit": 900_000, "call_limit": 5}, 120_000), 0)

    def test_partial_run_does_not_count(self):
        # 剩 100k 不够一次 120k：0 次，而不是 0.83 次
        self.assertEqual(
            runs_left({"tokens": 800_000}, {"token_limit": 900_000}, 120_000), 0)

    def test_dirty_used_values_are_treated_as_zero(self):
        limits = {"token_limit": "600000"}
        self.assertEqual(runs_left({"tokens": "abc"}, limits, 120_000), 5)
        self.assertEqual(runs_left({"tokens": -9}, limits, 120_000), 5)
        self.assertEqual(runs_left({}, limits, 120_000), 5)
        self.assertEqual(runs_left(None, limits, 120_000), 5)

    def test_non_mapping_limits_returns_none(self):
        self.assertIsNone(runs_left({"tokens": 0}, None, 120_000))


if __name__ == "__main__":
    unittest.main(verbosity=2)
