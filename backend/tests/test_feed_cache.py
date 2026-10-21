"""`backend/feed.py` 的整市场快照与缓存。

动机与两件事实：
1. 容器里 `akshare.stock_zh_a_spot_em()` 实测一直 `RemoteDisconnected`（出网被限），
   而东财 `push2.eastmoney.com` 的 HTTP 接口可用（选股的股票路径一直在用）——
   所以主源必须是东财直连，AkShare 只作兜底。
2. 一次快照是全市场 5000+ 行，而价格 / 涨跌停 / 名称三个查询都建立在它之上；
   卖出要同时看价格和涨跌停，旧实现各拉一次，行情源一抖就一起失败。
"""
import sys
import types
import unittest
from unittest import mock

import pandas as pd

from backend import feed


def _em_payload(*rows):
    """构造东财 push2 clist 的返回结构。"""
    return {"data": {"total": len(rows),
                     "diff": [{"f12": c, "f14": n, "f2": p, "f18": pc}
                              for c, n, p, pc in rows]}}


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _FakeRequests:
    """记录调用次数的 requests 替身（按 pages 依次返回）。"""

    def __init__(self, payloads=None, error=None):
        self.calls = 0
        self.payloads = payloads or [_em_payload(("600519", "贵州茅台", 1500.0, 1480.0),
                                                 ("000858", "五粮液", 140.0, 138.0),
                                                 ("600001", "ST测试", 3.0, 3.0))]
        self.error = error

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls += 1
        if self.error is not None:
            raise self.error
        idx = min(self.calls - 1, len(self.payloads) - 1)
        return _FakeResp(self.payloads[idx])


class SpotCacheTest(unittest.TestCase):
    def setUp(self):
        feed._spot_cache = None
        self._ttl = feed._SPOT_TTL

    def tearDown(self):
        feed._spot_cache = None
        feed._SPOT_TTL = self._ttl

    def _with_requests(self, fake):
        return mock.patch.dict(sys.modules, {"requests": fake})

    def test_two_price_lookups_share_one_fetch(self):
        fake = _FakeRequests()
        with self._with_requests(fake):
            self.assertEqual(feed.get_realtime_price("600519"), 1500.0)
            self.assertEqual(feed.get_realtime_price("000858"), 140.0)
        self.assertEqual(fake.calls, 1, "同一 TTL 内不该重复拉全市场")

    def test_price_and_limits_share_one_fetch(self):
        fake = _FakeRequests()
        with self._with_requests(fake):
            feed.get_realtime_price("600519")
            upper, lower = feed.get_price_limits("600519")
        self.assertEqual(fake.calls, 1, "卖出要同时看价格和涨跌停，只该拉一次")
        self.assertEqual((upper, lower), (1628.0, 1332.0))

    def test_st_limit_is_five_percent(self):
        fake = _FakeRequests()
        with self._with_requests(fake):
            upper, lower = feed.get_price_limits("600001")
        self.assertEqual((upper, lower), (3.15, 2.85))

    def test_cache_expires(self):
        fake = _FakeRequests()
        feed._SPOT_TTL = 0
        with self._with_requests(fake):
            feed.get_realtime_price("600519")
            feed.get_realtime_price("600519")
        self.assertEqual(fake.calls, 2, "TTL 过期后必须重新拉取")

    def test_failure_is_not_cached(self):
        broken = _FakeRequests(error=RuntimeError("限流"))
        with self._with_requests(broken):
            self.assertIsNone(feed.get_realtime_price("600519"))
        self.assertEqual(broken.calls, 2, "两个东财域名都试过")
        good = _FakeRequests()
        with self._with_requests(good):
            self.assertEqual(feed.get_realtime_price("600519"), 1500.0,
                             "上一次失败不能把缓存写死")

    def test_akshare_is_the_fallback(self):
        """东财挂了要回退 AkShare（本地开发常走这条路）。"""
        feed._spot_cache = None
        fake_ak = types.ModuleType("akshare")
        fake_ak.stock_zh_a_spot_em = lambda: pd.DataFrame(
            [{"代码": "600519", "名称": "贵州茅台", "最新价": 1501.0, "昨收": 1490.0}])
        broken = _FakeRequests(error=RuntimeError("不通"))
        with self._with_requests(broken), \
                mock.patch.dict(sys.modules, {"akshare": fake_ak}):
            self.assertEqual(feed.get_realtime_price("600519"), 1501.0)

    def test_unknown_code_and_name_fallback(self):
        fake = _FakeRequests()
        with self._with_requests(fake):
            self.assertIsNone(feed.get_realtime_price("999999"))
            self.assertEqual(feed.get_stock_name("999999"), "999999")
            self.assertEqual(feed.get_stock_name("600519"), "贵州茅台")

    def test_suffix_code_is_accepted(self):
        fake = _FakeRequests()
        with self._with_requests(fake):
            self.assertEqual(feed.get_realtime_price("600519.SH"), 1500.0)


if __name__ == "__main__":
    unittest.main()
