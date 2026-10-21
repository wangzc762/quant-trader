"""`backend/feed.py` 单标的报价的取数链路与缓存。

事实依据（生产实测）：
- 容器里 `akshare.stock_zh_a_spot_em()` 一直 `RemoteDisconnected`（出网被限）；
- 东财 `push2.eastmoney.com` 在容器里同样连不上；
- 腾讯/新浪的行情 IP 端点可用（批量取价一直在用），且腾讯第 5 段、新浪第 3 段
  就是昨收，正好够算涨跌停。

所以单标的报价走「腾讯 → 新浪 → 快照」三级，并缓存 30 秒：一次卖出要同时看
价格与涨跌停，旧实现各拉一遍全市场（且拉的是连不上的源）。
"""
import sys
import unittest
from unittest import mock

from backend import feed


class QuoteChainTest(unittest.TestCase):
    def setUp(self):
        feed._quote_cache.clear()
        self._ttl = feed._QUOTE_TTL

    def tearDown(self):
        feed._quote_cache.clear()
        feed._QUOTE_TTL = self._ttl

    def test_tencent_hit_is_used_and_cached(self):
        calls = []

        def _tencent(codes):
            calls.append(list(codes))
            return {"600519": {"price": 1309.69, "name": "贵州茅台", "prev_close": 1296.0}}

        with mock.patch.object(feed, "_try_tencent_quotes", side_effect=_tencent):
            self.assertEqual(feed.get_realtime_price("600519"), 1309.69)
            self.assertEqual(feed.get_price_limits("600519"), (1425.6, 1166.4))
            self.assertEqual(feed.get_stock_name("600519"), "贵州茅台")
        self.assertEqual(len(calls), 1, "价格/涨跌停/名称应共用一份 30 秒缓存")

    def test_sina_is_the_second_source(self):
        with mock.patch.object(feed, "_try_tencent_quotes", return_value={}), \
                mock.patch.object(feed, "_try_sina_quotes",
                                  return_value={"600519": {"price": 1500.0,
                                                           "name": "贵州茅台",
                                                           "prev_close": 1480.0}}):
            self.assertEqual(feed.get_realtime_price("600519"), 1500.0)
            self.assertEqual(feed.get_price_limits("600519"), (1628.0, 1332.0))

    def test_snapshot_is_the_last_resort(self):
        import pandas as pd
        row = pd.Series({"代码": "600001", "名称": "ST测试", "最新价": 3.0, "昨收": 3.0})
        with mock.patch.object(feed, "_try_tencent_quotes", return_value={}), \
                mock.patch.object(feed, "_try_sina_quotes", return_value={}), \
                mock.patch.object(feed, "_spot_row", return_value=row):
            self.assertEqual(feed.get_realtime_price("600001"), 3.0)
            self.assertEqual(feed.get_price_limits("600001"), (3.15, 2.85))

    def test_failure_is_not_cached(self):
        with mock.patch.object(feed, "_fetch_quote_fields", return_value=None):
            self.assertIsNone(feed.get_realtime_price("600519"))
        with mock.patch.object(feed, "_fetch_quote_fields",
                               return_value={"price": 1500.0, "prev_close": 1480.0, "name": ""}):
            self.assertEqual(feed.get_realtime_price("600519"), 1500.0,
                             "上一次失败不能把缓存写死")

    def test_cache_expires(self):
        calls = []

        def _fetch(code):
            calls.append(code)
            return {"price": 1500.0, "prev_close": 1480.0, "name": ""}

        feed._QUOTE_TTL = 0
        with mock.patch.object(feed, "_fetch_quote_fields", side_effect=_fetch):
            feed.get_realtime_price("600519")
            feed.get_realtime_price("600519")
        self.assertEqual(len(calls), 2, "TTL 过期后必须重新取")

    def test_name_falls_back_to_code(self):
        with mock.patch.object(feed, "_fetch_quote_fields",
                               return_value={"price": 1.0, "prev_close": 1.0, "name": ""}):
            self.assertEqual(feed.get_stock_name("600519"), "600519")

    def test_limits_need_prev_close(self):
        with mock.patch.object(feed, "_fetch_quote_fields",
                               return_value={"price": 1.0, "prev_close": None, "name": "X"}):
            self.assertEqual(feed.get_price_limits("600519"), (None, None))

    def test_suffix_code_is_accepted(self):
        with mock.patch.object(feed, "_fetch_quote_fields",
                               return_value={"price": 1500.0, "prev_close": 1480.0, "name": ""}):
            self.assertEqual(feed.get_realtime_price("600519.SH"), 1500.0)


if __name__ == "__main__":
    unittest.main()
