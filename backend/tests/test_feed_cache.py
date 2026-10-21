"""`backend/feed.py` 的整市场快照缓存。

动机：`stock_zh_a_spot_em()` 一次拉全市场 5000+ 行（约 1 秒、数 MB），而
`get_realtime_price` / `get_price_limits` / `get_stock_name` 三个单标的查询都
建立在它之上。旧实现每个调用各拉一次 —— 一次卖出要拉两遍（价格 + 涨跌停），
行情源一限流就一起失败，报成「获取价格失败」。
"""
import sys
import types
import unittest
from unittest import mock

import pandas as pd

from backend import feed


def _spot_df():
    return pd.DataFrame([
        {"代码": "600519", "名称": "贵州茅台", "最新价": 1500.0, "昨收": 1480.0},
        {"代码": "000858", "名称": "五粮液", "最新价": 140.0, "昨收": 138.0},
        {"代码": "600001", "名称": "ST测试", "最新价": 3.0, "昨收": 3.0},
    ])


class _FakeAk:
    """记录调用次数的 akshare 替身。"""

    def __init__(self, df=None, error=None):
        self.calls = 0
        self.df = df if df is not None else _spot_df()
        self.error = error

    def module(self):
        mod = types.ModuleType("akshare")
        outer = self

        def _spot():
            outer.calls += 1
            if outer.error is not None:
                raise outer.error
            return outer.df

        mod.stock_zh_a_spot_em = _spot
        return mod


class SpotCacheTest(unittest.TestCase):
    def setUp(self):
        feed._spot_cache = None
        self._ttl = feed._SPOT_TTL

    def tearDown(self):
        feed._spot_cache = None
        feed._SPOT_TTL = self._ttl

    def _with_ak(self, fake):
        return mock.patch.dict(sys.modules, {"akshare": fake.module()})

    def test_two_price_lookups_share_one_fetch(self):
        fake = _FakeAk()
        with self._with_ak(fake):
            self.assertEqual(feed.get_realtime_price("600519"), 1500.0)
            self.assertEqual(feed.get_realtime_price("000858"), 140.0)
        self.assertEqual(fake.calls, 1, "同一 TTL 内不该重复拉全市场")

    def test_price_and_limits_share_one_fetch(self):
        fake = _FakeAk()
        with self._with_ak(fake):
            feed.get_realtime_price("600519")
            upper, lower = feed.get_price_limits("600519")
        self.assertEqual(fake.calls, 1, "卖出要同时看价格和涨跌停，只该拉一次")
        self.assertEqual((upper, lower), (1628.0, 1332.0))

    def test_st_limit_is_five_percent(self):
        fake = _FakeAk()
        with self._with_ak(fake):
            upper, lower = feed.get_price_limits("600001")
        self.assertEqual((upper, lower), (3.15, 2.85))

    def test_cache_expires(self):
        fake = _FakeAk()
        feed._SPOT_TTL = 0
        with self._with_ak(fake):
            feed.get_realtime_price("600519")
            feed.get_realtime_price("600519")
        self.assertEqual(fake.calls, 2, "TTL 过期后必须重新拉取")

    def test_failure_is_not_cached(self):
        broken = _FakeAk(error=RuntimeError("限流"))
        with self._with_ak(broken):
            self.assertIsNone(feed.get_realtime_price("600519"))
        self.assertEqual(broken.calls, 1)
        good = _FakeAk()
        with self._with_ak(good):
            self.assertEqual(feed.get_realtime_price("600519"), 1500.0,
                             "上一次失败不能把缓存写死")

    def test_unknown_code_and_name_fallback(self):
        fake = _FakeAk()
        with self._with_ak(fake):
            self.assertIsNone(feed.get_realtime_price("999999"))
            self.assertEqual(feed.get_stock_name("999999"), "999999")
            self.assertEqual(feed.get_stock_name("600519"), "贵州茅台")

    def test_suffix_code_is_accepted(self):
        fake = _FakeAk()
        with self._with_ak(fake):
            self.assertEqual(feed.get_realtime_price("600519.SH"), 1500.0)


if __name__ == "__main__":
    unittest.main()
