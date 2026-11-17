# -*- coding: utf-8 -*-
"""``backend.engine.deep_budget`` 按时间窗口汇总花费的回归测试（全打桩）。

为什么单独一个文件：
``cost_between`` / ``week_cost`` / ``month_cost`` 是日报、周报、月报的取数口，
它们的失败模式都不是「数字差一点」：

1. **切错日**：``created_at`` 存的是 UTC，但「今天」按**上海自然日**算。
   ``15:30Z`` 是上海 23:30（今天），``16:30Z`` 已经是上海的第二天 —— 用 UTC
   切日会把晚间的调用记到别的窗口，月初/月初一尤其明显。
2. **把「读不到」说成「没花钱」**：库不可用 / 查询异常必须返回 ``None``；只有
   「查询成功且窗口为空」才是 ``0.0``。两者混掉，Mongo 挂掉的那天报表就会
   显示「本月花了 0 元」。
3. **多查库 / 口径漂移**：每个函数只许 ``find`` 一次；单条金额优先读 ``cost``
   字段，缺失才按当前 env 单价重算，否则调价后历史金额会跟着漂。
4. **脏参数炸掉报表**：``days`` 传 0 / -1 / True / "3" / NaN 必须按 1 处理，
   ``created_at`` 坏值必须跳过，任何情况都不许抛异常。

时间基准固定为 **2026-11-17（周二）**，同周的 11-16 是周一、11-15 是周日；所有
用例都注入 ``now``，不依赖跑测试那天的真实日期。涉及金额兜底的用例用
``patch.dict(os.environ, ..., clear=True)`` 固定单价，测试机上的真实
``QT_PRICE_*`` 不会影响断言。

运行::

    .venv\\Scripts\\python.exe -m unittest backend.tests.test_deep_budget_window -v
"""
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from backend.engine import deep_budget as deep_budget_mod
from backend.engine.deep_budget import (
    PRICE_IN_ENV,
    PRICE_OUT_ENV,
    cost_between,
    estimate_cost,
    month_cost,
    week_cost,
)

# 上海固定偏移（中国无夏令时），与 deep_budget._SHANGHAI 同口径。
SHANGHAI = timezone(timedelta(hours=8))

# ``_doc`` 的哨兵：不传 cost 表示「文档里没有 cost 字段」（旧文档的形态），
# 与显式 ``cost=None``（字段存在但是脏值）必须区分开。
_NO_COST = object()


def _sh(year, month, day, hour=0, minute=0, second=0):
    """上海本地时间（带 ``+08:00``）—— 用例里的时间按上海时间写，好读。"""
    return datetime(year, month, day, hour, minute, second, tzinfo=SHANGHAI)


def _stored(moment):
    """把上海时间转成 ``token_usage.created_at`` 的存法：UTC ISO（毫秒）。"""
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def _doc(moment, cost=_NO_COST, *, prompt_tokens=0, completion_tokens=0,
         **extra):
    """造一条最小 ``token_usage`` 文档；``cost`` 不传就**不写**该字段。"""
    doc = {
        "created_at": _stored(moment),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
    }
    if cost is not _NO_COST:
        doc["cost"] = cost
    doc.update(extra)
    return doc


def _clean_env():
    """清空环境变量 → 默认单价（2.0 / 8.0）；测试机的真实配置不参与断言。"""
    return mock.patch.dict(os.environ, {}, clear=True)


class _WindowCursor:
    """假游标：迭代时吐文档；``iter_error`` 模拟取数到一半连接断掉。"""

    def __init__(self, docs, iter_error=None):
        self._docs = list(docs)
        self._iter_error = iter_error

    def __iter__(self):
        if self._iter_error is not None:
            raise self._iter_error
        return iter(self._docs)


class _WindowCollection:
    """假集合：**记录每次 find**，用来断言「每个函数只查一次库」。"""

    def __init__(self, docs=(), find_error=None, iter_error=None):
        self.docs = list(docs)
        self.find_error = find_error
        self.iter_error = iter_error
        self.find_calls = []

    def find(self, query, projection=None):
        self.find_calls.append((query, projection))
        if self.find_error is not None:
            raise self.find_error
        return _WindowCursor(self.docs, self.iter_error)


class _WindowDB:
    """假数据库：``db["token_usage"]`` 永远返回同一个假集合，绝不连 Mongo。"""

    def __init__(self, collection):
        self.collection = collection
        self.names = []

    def __getitem__(self, name):
        self.names.append(name)
        return self.collection


def _between(days, docs, now, **kwargs):
    """跑一次 ``cost_between``，返回（金额, 假集合）。"""
    collection = _WindowCollection(docs, **kwargs)
    value = cost_between(days, db=_WindowDB(collection), now=now)
    return value, collection


def _week(docs, now, **kwargs):
    """跑一次 ``week_cost``，返回（金额, 假集合）。"""
    collection = _WindowCollection(docs, **kwargs)
    value = week_cost(db=_WindowDB(collection), now=now)
    return value, collection


def _month(docs, now, **kwargs):
    """跑一次 ``month_cost``，返回（金额, 假集合）。"""
    collection = _WindowCollection(docs, **kwargs)
    value = month_cost(db=_WindowDB(collection), now=now)
    return value, collection


class DeepBudgetWindowBetweenTest(unittest.TestCase):
    """``cost_between``：单条金额口径 + ``days`` 窗口（含今天）。"""

    NOW = _sh(2026, 11, 17, 12, 0)          # 周二中午

    def test_stored_cost_wins_over_recomputed_estimate(self):
        # cost=7.5，而 1M 输入 + 1M 输出按默认价（2/8）是 10.0 —— 读到 7.5
        # 才证明「有 cost 就用 cost」，不是又按 token 重算了一遍。
        docs = [{"created_at": _stored(self.NOW), "cost": 7.5,
                 "prompt_tokens": 1_000_000, "completion_tokens": 1_000_000}]
        with _clean_env():
            value, _collection = _between(1, docs, self.NOW)
        self.assertEqual(value, 7.5)

    def test_zero_cost_field_is_respected(self):
        # cost=0 是合法值（免费额度）：不能被 `or` 之类的写法当成「没写」。
        docs = [{"created_at": _stored(self.NOW), "cost": 0.0,
                 "prompt_tokens": 1_000_000, "completion_tokens": 1_000_000}]
        with _clean_env():
            value, _collection = _between(1, docs, self.NOW)
        self.assertEqual(value, 0.0)

    def test_missing_cost_falls_back_to_estimate_cost_exactly(self):
        doc = {"created_at": _stored(self.NOW),
               "prompt_tokens": 360_172, "completion_tokens": 204_923}
        with _clean_env():
            value, _collection = _between(1, [doc], self.NOW)
            expected = estimate_cost(360_172, 204_923)
        self.assertEqual(value, expected)     # 逐位相等，不是「差不多」
        self.assertEqual(value, 2.36)

    def test_fallback_recomputes_with_current_env_prices(self):
        # 旧文档没有 cost：同一份 token 数据在改价后重算会变 —— 这是有意的。
        doc = {"created_at": _stored(self.NOW), "prompt_tokens": 1_000_000,
               "completion_tokens": 0}
        with _clean_env():
            self.assertEqual(_between(1, [doc], self.NOW)[0], 2.0)
        with mock.patch.dict(os.environ, {PRICE_IN_ENV: "3",
                                          PRICE_OUT_ENV: "8"}, clear=True):
            self.assertEqual(_between(1, [doc], self.NOW)[0], 3.0)

    def test_dirty_cost_falls_back_to_estimate_not_zero(self):
        # 脏 cost = 「这条没记好账」，不代表这次调用免费 → 必须退回重算。
        for bad in (None, "abc", -1, float("nan"), float("inf"), True):
            doc = {"created_at": _stored(self.NOW), "cost": bad,
                   "prompt_tokens": 1_000_000, "completion_tokens": 0}
            with _clean_env():
                value, _collection = _between(1, [doc], self.NOW)
            self.assertEqual(value, 2.0, bad)

    def test_days_1_counts_today_only(self):
        docs = [_doc(_sh(2026, 11, 17, 0, 0), 1.0),
                _doc(_sh(2026, 11, 16, 23, 59), 2.0)]
        value, _collection = _between(1, docs, self.NOW)
        self.assertEqual(value, 1.0)

    def test_days_7_includes_today_and_previous_six_days(self):
        docs = [
            _doc(_sh(2026, 11, 17, 0, 0), 1.0),     # 今天
            _doc(_sh(2026, 11, 16, 12, 0), 2.0),    # 昨天
            _doc(_sh(2026, 11, 11, 0, 0), 4.0),     # 今天-6：窗口最老的一天
            _doc(_sh(2026, 11, 10, 23, 59), 8.0),   # 今天-7：落在窗口外
        ]
        value, _collection = _between(7, docs, self.NOW)
        self.assertEqual(value, 7.0)

    def test_larger_window_reaches_older_docs(self):
        docs = [_doc(_sh(2026, 11, 10, 23, 59), 8.0)]
        self.assertEqual(_between(7, docs, self.NOW)[0], 0.0)
        self.assertEqual(_between(30, docs, self.NOW)[0], 8.0)

    def test_invalid_days_falls_back_to_today(self):
        docs = [_doc(_sh(2026, 11, 17, 8, 0), 1.0),
                _doc(_sh(2026, 11, 16, 8, 0), 2.0)]
        for bad in (0, -1, True, False, "3", float("nan"), None, 2.7):
            with self.subTest(days=bad):
                value, _collection = _between(bad, docs, self.NOW)
                self.assertEqual(value, 1.0)   # 相当于 days=1，且不抛

    def test_invalid_days_logs_debug(self):
        with mock.patch.object(deep_budget_mod, "logger") as logger:
            value, _collection = _between(0, [], self.NOW)
        self.assertEqual(value, 0.0)
        logger.debug.assert_called()

    def test_returns_float_rounded_to_two_decimals(self):
        docs = [_doc(self.NOW, 0.111), _doc(self.NOW, 0.222)]
        value, _collection = _between(1, docs, self.NOW)
        self.assertIs(type(value), float)
        self.assertEqual(value, 0.33)
        self.assertEqual(round(value, 2), value)

    def test_cost_is_summed_before_rounding(self):
        # 三条 1.234 → 3.702 → 3.7（逐条先 round 会得到 1.23*3=3.69）。
        docs = [_doc(self.NOW, 1.234) for _ in range(3)]
        value, _collection = _between(1, docs, self.NOW)
        self.assertEqual(value, 3.7)


class DeepBudgetWindowDayBoundaryTest(unittest.TestCase):
    """上海日界：``created_at`` 是 UTC，窗口按 UTC+8 切。"""

    # 上海 2026-11-17 23:30 == UTC 2026-11-17T15:30Z（属于 11-17）
    LATE_TODAY = "2026-11-17T15:30:00.000+00:00"
    # 上海 2026-11-18 00:30 == UTC 2026-11-17T16:30Z（已经是第二天）
    EARLY_TOMORROW = "2026-11-17T16:30:00.000+00:00"

    def test_utc_1530_is_shanghai_2330_and_counts_as_today(self):
        docs = [{"created_at": self.LATE_TODAY, "cost": 1.5}]
        value, _collection = _between(1, docs, _sh(2026, 11, 17, 23, 59))
        self.assertEqual(value, 1.5)

    def test_utc_1630_is_shanghai_next_day_and_outside_days_1(self):
        docs = [{"created_at": self.EARLY_TOMORROW, "cost": 1.5}]
        value, _collection = _between(1, docs, _sh(2026, 11, 17, 12, 0))
        self.assertEqual(value, 0.0)

    def test_both_docs_fit_once_the_reference_day_moves(self):
        # 反证：不是「16:30Z 永远被丢」，换到 11-18 做基准日就都进窗口。
        docs = [{"created_at": self.LATE_TODAY, "cost": 1.5},
                {"created_at": self.EARLY_TOMORROW, "cost": 2.5}]
        value, _collection = _between(2, docs, _sh(2026, 11, 18, 12, 0))
        self.assertEqual(value, 4.0)

    def test_z_suffix_and_bson_datetime_both_parse(self):
        # created_at 有两种存储形态：llm_usage 写的 ISO 串（可能是 "+00:00"，
        # 也可能是手工导入的 "Z" 结尾）和 BSON datetime；两种都要认。
        docs = [
            {"created_at": "2026-11-17T15:30:00Z", "cost": 1.0},
            {"created_at": datetime(2026, 11, 17, 4, 0,
                                    tzinfo=timezone.utc), "cost": 2.0},
        ]
        value, _collection = _between(1, docs, _sh(2026, 11, 17, 12, 0))
        self.assertEqual(value, 3.0)

    def test_naive_now_is_treated_as_utc(self):
        # naive 12:00 按 UTC 解释 = 上海 20:00（仍是 11-17），窗口覆盖当天。
        doc = {"created_at": _stored(_sh(2026, 11, 17, 1, 0)), "cost": 5.0}
        value, _collection = _between(1, [doc], datetime(2026, 11, 17, 12, 0))
        self.assertEqual(value, 5.0)

    def test_aware_now_is_converted_to_shanghai(self):
        # UTC 16:30 = 上海 11-18 00:30 → 「今天」是 11-18，该条要算今天。
        doc = {"created_at": "2026-11-17T16:30:00Z", "cost": 3.0}
        value, _collection = _between(
            1, [doc], datetime(2026, 11, 17, 16, 30, tzinfo=timezone.utc))
        self.assertEqual(value, 3.0)

    def test_future_doc_is_outside_days_1(self):
        # 明天中午的记录不属于「最近 1 天」：窗口上界是明天 00:00（不含）。
        doc = _doc(_sh(2026, 11, 18, 12, 0), 9.0)
        self.assertEqual(_between(1, [doc], _sh(2026, 11, 17, 12, 0))[0], 0.0)


class DeepBudgetWindowWeekTest(unittest.TestCase):
    """``week_cost``：窗口从本周一 00:00（上海）开始。"""

    SUNDAY_LATE = _sh(2026, 11, 15, 23, 30)   # 上一周的周日
    MONDAY_START = _sh(2026, 11, 16, 0, 0)    # 本周一 00:00

    def test_now_on_monday_only_counts_monday(self):
        docs = [_doc(self.SUNDAY_LATE, 3.0), _doc(self.MONDAY_START, 5.0)]
        value, _collection = _week(docs, _sh(2026, 11, 16, 9, 0))
        self.assertEqual(value, 5.0)

    def test_now_on_tuesday_still_starts_monday(self):
        docs = [_doc(self.SUNDAY_LATE, 3.0),
                _doc(_sh(2026, 11, 16, 9, 0), 5.0),
                _doc(_sh(2026, 11, 17, 0, 0), 2.0)]
        value, _collection = _week(docs, _sh(2026, 11, 17, 12, 0))
        self.assertEqual(value, 7.0)

    def test_monday_midnight_is_inclusive(self):
        docs = [_doc(self.MONDAY_START, 1.0)]
        self.assertEqual(_week(docs, _sh(2026, 11, 17, 12, 0))[0], 1.0)

    def test_one_second_before_monday_is_outside(self):
        docs = [_doc(_sh(2026, 11, 15, 23, 59, 59), 1.0)]
        self.assertEqual(_week(docs, _sh(2026, 11, 17, 12, 0))[0], 0.0)

    def test_week_also_excludes_next_week_docs(self):
        docs = [_doc(_sh(2026, 11, 23, 0, 0), 9.0)]     # 下周一
        self.assertEqual(_week(docs, _sh(2026, 11, 17, 12, 0))[0], 0.0)

    def test_called_on_sunday_window_still_starts_last_monday(self):
        # 周日调用：本周一 = 六天前；再往前一天的周日属于上一周。
        docs = [_doc(_sh(2026, 11, 9, 0, 0), 1.0),      # 上周一 00:00 → 含
                _doc(_sh(2026, 11, 8, 23, 59), 2.0)]    # 上上周日 → 不含
        value, _collection = _week(docs, _sh(2026, 11, 15, 12, 0))
        self.assertEqual(value, 1.0)

    def test_sums_stored_cost_and_estimate_together(self):
        # 一条有 cost、一条没有：同一窗口里两种口径必须能相加。
        docs = [
            {"created_at": _stored(_sh(2026, 11, 16, 9, 0)), "cost": 1.5,
             "prompt_tokens": 0, "completion_tokens": 0},
            {"created_at": _stored(_sh(2026, 11, 17, 9, 0)),
             "prompt_tokens": 500_000, "completion_tokens": 0},
        ]
        with _clean_env():
            value, _collection = _week(docs, _sh(2026, 11, 17, 12, 0))
        self.assertEqual(value, 2.5)          # 1.5 + 500k × 2 / 1e6 = 1.0


class DeepBudgetWindowMonthTest(unittest.TestCase):
    """``month_cost``：窗口从本月 1 日 00:00（上海）开始。"""

    def test_last_month_2359_is_excluded(self):
        docs = [_doc(_sh(2026, 10, 31, 23, 59), 9.0),
                _doc(_sh(2026, 11, 1, 0, 0), 4.0)]
        value, _collection = _month(docs, _sh(2026, 11, 17, 12, 0))
        self.assertEqual(value, 4.0)

    def test_month_first_midnight_is_inclusive(self):
        docs = [_doc(_sh(2026, 11, 1, 0, 0), 4.0)]
        self.assertEqual(_month(docs, _sh(2026, 11, 17, 12, 0))[0], 4.0)

    def test_next_month_is_outside(self):
        docs = [_doc(_sh(2026, 12, 1, 0, 0), 9.0)]
        self.assertEqual(_month(docs, _sh(2026, 11, 17, 12, 0))[0], 0.0)

    def test_year_boundary(self):
        docs = [_doc(_sh(2025, 12, 31, 23, 59), 9.0),
                _doc(_sh(2026, 1, 1, 0, 0), 2.0)]
        value, _collection = _month(docs, _sh(2026, 1, 5, 12, 0))
        self.assertEqual(value, 2.0)

    def test_month_starts_at_first_not_a_rolling_window(self):
        # 11-05 的花费在「本月」里（不是「最近 30 天」那种滚动窗口）。
        docs = [_doc(_sh(2026, 11, 5, 12, 0), 6.0)]
        self.assertEqual(_month(docs, _sh(2026, 11, 17, 12, 0))[0], 6.0)

    def test_sums_multiple_docs_in_month(self):
        docs = [_doc(_sh(2026, 11, 1, 0, 0), 1.5),
                _doc(_sh(2026, 11, 9, 12, 0), 2.25),
                _doc(_sh(2026, 11, 17, 12, 0), 0.25)]
        value, _collection = _month(docs, _sh(2026, 11, 17, 12, 0))
        self.assertEqual(value, 4.0)


class DeepBudgetWindowRobustnessTest(unittest.TestCase):
    """读不到账 / 脏文档 / 查询次数：报表不能因为这些变成假数字。"""

    NOW = _sh(2026, 11, 17, 12, 0)

    def test_empty_window_is_zero_not_none(self):
        for value, collection in (_between(7, [], self.NOW),
                                  _week([], self.NOW),
                                  _month([], self.NOW)):
            self.assertIsNotNone(value)       # 查询成功 ≠ 读不到账
            self.assertEqual(value, 0.0)
            self.assertEqual(len(collection.find_calls), 1)

    def test_find_error_returns_none_not_zero(self):
        error = RuntimeError("mongo down")
        for value, _collection in (_between(7, [], self.NOW, find_error=error),
                                   _week([], self.NOW, find_error=error),
                                   _month([], self.NOW, find_error=error)):
            self.assertIsNone(value)

    def test_cursor_iteration_error_returns_none(self):
        # find 成功、取数到一半超时/断开：同样只能算「读不到」。
        error = RuntimeError("cursor timed out")
        value, _collection = _between(7, [_doc(self.NOW, 1.0)], self.NOW,
                                      iter_error=error)
        self.assertIsNone(value)

    def test_db_none_returns_none(self):
        # 显式 None = 调用方已确认没有可用的库，不能当成「空库 → 0 元」。
        self.assertIsNone(cost_between(7, db=None, now=self.NOW))
        self.assertIsNone(week_cost(db=None, now=self.NOW))
        self.assertIsNone(month_cost(db=None, now=self.NOW))

    def test_get_db_failure_returns_none(self):
        with mock.patch("backend.db.get_db",
                        side_effect=RuntimeError("no pymongo")):
            self.assertIsNone(week_cost(now=self.NOW))
        with mock.patch("backend.db.get_db", return_value=None):
            self.assertIsNone(month_cost(now=self.NOW))

    def test_unparsable_created_at_is_skipped(self):
        docs = [
            {"created_at": "not-a-date", "cost": 100.0},
            {"created_at": "", "cost": 100.0},
            {"created_at": None, "cost": 100.0},
            {"created_at": 12345, "cost": 100.0},
            {},                                # 连字段都没有
            _doc(self.NOW, 1.5),               # 唯一可计入的一条
        ]
        with mock.patch.object(deep_budget_mod, "logger") as logger:
            value, _collection = _between(1, docs, self.NOW)
        self.assertEqual(value, 1.5)           # 时间不明的钱不算进任何窗口
        logger.debug.assert_called()

    def test_non_mapping_docs_are_skipped(self):
        docs = [None, "abc", 42, _doc(self.NOW, 2.0)]
        value, _collection = _between(1, docs, self.NOW)
        self.assertEqual(value, 2.0)

    def test_only_one_find_per_function(self):
        docs = [_doc(self.NOW, 1.0)]
        for value, collection in (_between(7, docs, self.NOW),
                                  _week(docs, self.NOW),
                                  _month(docs, self.NOW)):
            self.assertEqual(len(collection.find_calls), 1)
            self.assertEqual(value, 1.0)

    def test_query_is_a_utc_half_open_range_without_scene_filter(self):
        _value, collection = _between(7, [], self.NOW)
        query, projection = collection.find_calls[0]
        self.assertNotIn("scene", query)       # 总花费不按 scene 过滤
        bounds = query["created_at"]
        self.assertEqual(set(bounds), {"$gte", "$lt"})
        self.assertIn("+00:00", bounds["$gte"])   # 与 llm_usage 同一种 UTC ISO
        self.assertIn("+00:00", bounds["$lt"])
        self.assertLess(bounds["$gte"], bounds["$lt"])
        self.assertEqual(projection["_id"], 0)
        self.assertEqual(projection["cost"], 1)   # cost 必须取回来
        self.assertEqual(projection["created_at"], 1)

    def test_query_range_matches_days_window(self):
        # 查询条件必须真带上窗口边界，不能只靠 Python 兜底（否则库里全量拉）。
        _value, collection = _between(7, [], self.NOW)
        bounds = collection.find_calls[0][0]["created_at"]
        # 今天-6 = 上海 11-11 00:00 = 11-10T16:00Z；上界 = 上海 11-18 00:00。
        self.assertEqual(bounds["$gte"], "2026-11-10T16:00:00.000+00:00")
        self.assertEqual(bounds["$lt"], "2026-11-17T16:00:00.000+00:00")

    def test_fast_and_failed_calls_are_counted(self):
        # 快速分析与 ok=False 的失败调用同样烧钱，都要计入总花费。
        docs = [
            {"created_at": _stored(_sh(2026, 11, 17, 9, 0)), "cost": 1.0,
             "scene": "quick_analysis", "ok": False},
            {"created_at": _stored(_sh(2026, 11, 17, 10, 0)), "cost": 2.0,
             "scene": "deep_signal", "ok": True},
        ]
        value, _collection = _between(1, docs, self.NOW)
        self.assertEqual(value, 3.0)

    def test_non_datetime_now_does_not_raise(self):
        with mock.patch.object(deep_budget_mod, "logger") as logger:
            value, _collection = _between(1, [], "2026-11-17")
        self.assertEqual(value, 0.0)           # 退化成当前时间，窗口为空
        logger.debug.assert_called()

    def test_now_default_uses_real_clock(self):
        # 不传 now 也必须能跑（空窗口 → 0.0，绝不连真库）。
        collection = _WindowCollection([])
        self.assertEqual(week_cost(db=_WindowDB(collection)), 0.0)

    def test_dirty_tokens_count_as_zero_cost(self):
        docs = [{"created_at": _stored(self.NOW), "prompt_tokens": -5,
                 "completion_tokens": "abc"}]
        with _clean_env():
            value, _collection = _between(1, docs, self.NOW)
        self.assertEqual(value, 0.0)

    def test_all_docs_outside_window_is_zero(self):
        docs = [_doc(_sh(2026, 1, 1, 0, 0), 5.0)]
        self.assertEqual(_between(1, docs, self.NOW)[0], 0.0)

    def test_week_and_month_also_return_none_on_error(self):
        # 三个函数的失败口径必须一致：不许一个返回 None、另一个返回 0.0。
        error = ValueError("bad query")
        self.assertIsNone(_week([], self.NOW, find_error=error)[0])
        self.assertIsNone(_month([], self.NOW, find_error=error)[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
