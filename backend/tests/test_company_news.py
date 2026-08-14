"""公司公告与 ETF 重仓股（东财直连）。

第三方中转已于 2026-08 移除（两家 token 过期且不再续）。这里保证：
  1. 公告按天缓存 —— 接口是「某天全市场」，同一天不该重复拉
  2. 成分股先读库再东财；拿不到就返回空，调用方按「无数据」处理
  3. 公告按代码过滤，不能把全市场都塞进来

跑法：docker exec quant-backend-wsl python -m unittest discover backend/tests -v
"""
import unittest

from backend.engine import company_news as cn


class TsCodeTest(unittest.TestCase):

    def test_ts_code(self):
        self.assertEqual(cn.to_ts_code("600519"), "600519.SH")
        self.assertEqual(cn.to_ts_code("000858"), "000858.SZ")
        self.assertEqual(cn.to_ts_code("512690.SH"), "512690.SH")
        self.assertEqual(cn.to_ts_code("159352"), "159352.SZ")


class AnnouncementTest(unittest.TestCase):
    """公告全走东财：按天取全市场、本地按代码过滤。"""

    def setUp(self):
        cn._ANN_DAY_CACHE.clear()

    def tearDown(self):
        cn._ANN_DAY_CACHE.clear()

    def test_parses_and_filters_by_code(self):
        import pandas as pd
        from backend.engine import akshare_client
        df = pd.DataFrame([
            {"代码": "600519", "名称": "贵州茅台", "公告标题": "分红方案",
             "公告类型": "利润分配", "公告日期": "2026-08-06", "网址": "http://x"},
            {"代码": "000858", "名称": "五粮液", "公告标题": "别人的公告",
             "公告类型": "其他", "公告日期": "2026-08-06", "网址": ""},
        ])
        real = akshare_client.stock_notice_report
        akshare_client.stock_notice_report = lambda **kw: df
        try:
            out = cn._announcements_from_em("600519", 30, 10)
            self.assertTrue(out)
            self.assertEqual(out[0]["title"], "分红方案")
            self.assertIn("贵州茅台", out[0]["source"])
            self.assertTrue(all("别人的" not in x["title"] for x in out),
                            "必须按代码过滤，不能把全市场都塞进来")
        finally:
            akshare_client.stock_notice_report = real

    def test_day_cache_avoids_repeat_fetch(self):
        """接口是「某天全市场」，同一天只该拉一次，之后所有标的走内存。"""
        import pandas as pd
        from backend.engine import akshare_client
        calls = []
        real = akshare_client.stock_notice_report

        def fake(**kw):
            calls.append(kw.get("date"))
            return pd.DataFrame([{"代码": "600519", "名称": "x",
                                  "公告标题": "t", "公告类型": "y",
                                  "公告日期": "2026-08-06", "网址": ""}])
        akshare_client.stock_notice_report = fake
        try:
            cn._announcements_from_em("600519", 30, 10)
            n1 = len(calls)
            cn._announcements_from_em("000858", 30, 10)   # 另一只标的
            self.assertEqual(len(calls), n1, "同一天不该重复拉全市场")
        finally:
            akshare_client.stock_notice_report = real

    def test_lookback_is_bounded(self):
        """翻一天就是一次全市场请求，别翻太多。"""
        self.assertLessEqual(cn.ANN_LOOKBACK_DAYS, 5)

    def test_em_failure_returns_empty(self):
        """东财失败就返回空 —— 不再有中转兜底，调用方按「无数据」处理。"""
        from backend.engine import akshare_client
        real = akshare_client.stock_notice_report

        def boom(**kw):
            raise RuntimeError("上游限流")
        akshare_client.stock_notice_report = boom
        try:
            self.assertEqual(cn.announcements("600519.SH"), [])
        finally:
            akshare_client.stock_notice_report = real


class ConstituentTest(unittest.TestCase):
    """ETF 重仓股：先读库，再东财；拿不到就返回空。"""

    def setUp(self):
        cn._cache.clear()
        self._saved = (cn._holdings_from_db, cn._holdings_to_db,
                       cn._holdings_from_em)

    def tearDown(self):
        (cn._holdings_from_db, cn._holdings_to_db,
         cn._holdings_from_em) = self._saved
        cn._cache.clear()

    def test_em_holdings_parsed_and_sorted(self):
        import pandas as pd
        from backend.engine import akshare_client
        cn._holdings_from_db = lambda ts: None
        cn._holdings_to_db = lambda ts, h: None
        df = pd.DataFrame([
            {"股票代码": "600519", "股票名称": "贵州茅台",
             "占净值比例": 17.5, "季度": "2026Q2"},
            {"股票代码": "000858", "股票名称": "五粮液",
             "占净值比例": 15.6, "季度": "2026Q2"},
        ])
        real = akshare_client.fund_portfolio_hold_em
        akshare_client.fund_portfolio_hold_em = lambda code: df
        try:
            out = cn.etf_constituents("512690", top=3)
            self.assertEqual([h["code"] for h in out], ["600519", "000858"],
                             "按权重降序")
            self.assertEqual(out[0]["name"], "贵州茅台")
        finally:
            akshare_client.fund_portfolio_hold_em = real

    def test_em_failure_is_not_fatal(self):
        """东财抛错时返回空而不是往上炸 —— 调用方会据此把因子置中性。"""
        from backend.engine import akshare_client
        cn._holdings_from_db = lambda ts: None
        cn._holdings_to_db = lambda ts, h: None
        real = akshare_client.fund_portfolio_hold_em

        def boom(code):
            raise RuntimeError("上游限流")
        akshare_client.fund_portfolio_hold_em = boom
        try:
            self.assertEqual(cn.etf_constituents("512690"), [])
        finally:
            akshare_client.fund_portfolio_hold_em = real

    def test_db_cache_preferred(self):
        """成分股按季披露，重启后该直接读库，不用再打一次 8~12 秒的东财。"""
        used = []
        cn._holdings_from_db = lambda ts: (used.append("库") or
                                           [{"code": "600519", "weight": 17.5}])
        cn._holdings_from_em = lambda c: used.append("东财") or []
        cn._holdings_to_db = lambda ts, h: None
        out = cn.etf_constituents("512690", top=3)
        self.assertEqual(used, ["库"], "有库缓存就不该再问东财")
        self.assertEqual(out[0]["code"], "600519")


if __name__ == "__main__":
    unittest.main(verbosity=2)
