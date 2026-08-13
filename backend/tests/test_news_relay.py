"""第三方新闻中转：边界必须守住。

这个中转不受我们控制，实测会静默返回空（HTTP 200 + code 0 + items 空，
几分钟前还是 800 条）。所以两件事必须有测试保证：
  1. 它只能取新闻和公告，绝不能被用来取行情 —— 价格被改了不会有征兆
  2. 它拿不到东西时不能污染系统，东财那条路照常走

跑法：docker exec quant-backend-wsl python -m unittest discover backend/tests -v
"""
import unittest

from backend.engine import news_relay as nr


class WhitelistTest(unittest.TestCase):
    """行情接口必须被拒 —— 这是整个设计的底线。"""

    def setUp(self):
        # 第二端点也要指向不可达地址，否则真实配置会串进来，
        # 「白名单拒绝」测不出来会变成「网络请求真的发出去了」
        import os
        keys = ("NEWS_RELAY_URL", "NEWS_RELAY_KEY",
                "NEWS_RELAY_URL2", "NEWS_RELAY_KEY2")
        self._save = {k: os.environ.get(k) for k in keys}
        os.environ["NEWS_RELAY_URL"] = "http://example.invalid/x"
        os.environ["NEWS_RELAY_KEY"] = "k"
        os.environ.pop("NEWS_RELAY_URL2", None)
        os.environ.pop("NEWS_RELAY_KEY2", None)

    def tearDown(self):
        import os
        for k, v in self._save.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_price_apis_rejected(self):
        """凡是会进数值计算的一律拒绝 —— 中转是第三方，价格被改没有征兆。"""
        for api in ("fund_daily", "moneyflow", "trade_cal", "daily",
                    "pro_bar", "adj_factor", "stock_basic", "cyq_perf",
                    "daily_basic", "stk_factor", "index_daily", "top_list",
                    "margin_detail", "fina_indicator"):
            with self.assertRaises(ValueError, msg=f"{api} 必须被拒"):
                nr._call(api, {})

    def test_allowed_apis(self):
        """放行的只有新闻、公告和成分股 —— 成分股只决定「查哪几只的新闻」，
        不进计算，被改了一眼就能看出不对。"""
        for api in ("news", "major_news", "anns_d",
                    "fund_portfolio", "index_weight"):
            try:
                nr._call(api, {})
            except ValueError:
                self.fail(f"{api} 不该被白名单拒绝")
            except Exception:
                pass          # 连不上 example.invalid，符合预期


class MinRowsTest(unittest.TestCase):
    """min_rows 必须是硬下限。

    踩过：两个端点都只返回截断结果时，兜底逻辑「采用最多的一份」把截断
    数据当完整数据返回了 —— 全市场资金流某天只回 60 行，入库 2 行，
    还报告成功。残缺的一天比缺一天更糟：缺了下次会重取，残缺会被当成
    已完成，永远补不上。
    """

    def setUp(self):
        import os
        self._save = {k: os.environ.get(k) for k in
                      ("NEWS_RELAY_URL", "NEWS_RELAY_KEY",
                       "NEWS_RELAY_URL2", "NEWS_RELAY_KEY2")}
        os.environ["NEWS_RELAY_URL"] = "http://relay-a.invalid/x"
        os.environ["NEWS_RELAY_KEY"] = "k"
        os.environ.pop("NEWS_RELAY_URL2", None)
        os.environ.pop("NEWS_RELAY_KEY2", None)
        self._post = nr._get_session().post

    def tearDown(self):
        import os
        nr._get_session().post = self._post
        for k, v in self._save.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def _serve(self, n_rows):
        class Resp:
            @staticmethod
            def json():
                return {"code": 0, "data": {
                    "fields": ["ts_code"],
                    "items": [[f"{i:06d}.SH"] for i in range(n_rows)]}}
        nr._get_session().post = lambda *a, **kw: Resp()

    def test_truncated_raises_when_min_rows_set(self):
        self._serve(60)
        with self.assertRaises(RuntimeError):
            nr._call("moneyflow", {}, _guarded=True, min_rows=1000)

    def test_enough_rows_returned(self):
        self._serve(1200)
        self.assertEqual(len(nr._call("moneyflow", {}, _guarded=True,
                                      min_rows=1000)), 1200)

    def test_no_min_rows_accepts_any_non_empty(self):
        """新闻类没有下限，拿到几条算几条。"""
        self._serve(3)
        self.assertEqual(len(nr._call("news", {})), 3)

    def test_empty_still_raises(self):
        """一行都没有时照旧抛错，交给上层的短缓存重试。"""
        self._serve(0)
        with self.assertRaises(Exception):
            nr._call("news", {})


class ConstituentSourceTest(unittest.TestCase):
    """ETF 成分股优先走东财，中转只做兜底。

    踩过：成分股只有中转一条路，2026-08-03 两家 token 同时过期，ETF 的
    资金流因子整个消失 —— 而持仓恰好全是 ETF，等于 8 因子当场变 7 因子。
    """

    def setUp(self):
        nr._cache.clear()
        self._saved = (nr._holdings_from_db, nr._holdings_to_db,
                       nr._holdings_from_em, nr._holdings_from_relay)
        nr._holdings_from_db = lambda ts: None       # 不读库
        nr._holdings_to_db = lambda ts, h: None      # 不写库

    def tearDown(self):
        (nr._holdings_from_db, nr._holdings_to_db,
         nr._holdings_from_em, nr._holdings_from_relay) = self._saved
        nr._cache.clear()

    def test_em_first_relay_untouched(self):
        used = []
        nr._holdings_from_em = lambda c: (used.append("东财") or
                                          [{"code": "600519", "weight": 17.5}])
        nr._holdings_from_relay = lambda ts: used.append("中转") or []
        out = nr.etf_constituents("512690", top=3)
        self.assertEqual(used, ["东财"], "东财给了就不该再问中转")
        self.assertEqual(out[0]["code"], "600519")

    def test_relay_fallback_when_em_empty(self):
        used = []
        nr._holdings_from_em = lambda c: used.append("东财") or []
        nr._holdings_from_relay = lambda ts: (used.append("中转") or
                                              [{"code": "000858", "weight": 15.6}])
        out = nr.etf_constituents("512690", top=3)
        self.assertEqual(used, ["东财", "中转"])
        self.assertEqual(out[0]["code"], "000858")

    def test_relay_failure_is_not_fatal(self):
        """中转抛错时返回空而不是往上炸 —— 调用方会据此把因子置中性。"""
        nr._holdings_from_em = lambda c: []

        def boom(ts):
            raise RuntimeError("token已过期")
        nr._holdings_from_relay = boom
        self.assertEqual(nr.etf_constituents("512690"), [])


class AuthBackoffTest(unittest.TestCase):
    """鉴权失败要长退避。

    token 过期不会自己好，按「瞬时失败」的 60 秒退避反复重试毫无意义 ——
    实测每次新闻汇集都对 4 个源各调一遍再报「token已过期」，每次还担着
    45 秒超时。
    """

    def setUp(self):
        import os
        nr._auth_dead_until = 0.0
        self._save = {k: os.environ.get(k) for k in
                      ("NEWS_RELAY_URL", "NEWS_RELAY_KEY",
                       "NEWS_RELAY_URL2", "NEWS_RELAY_KEY2")}
        os.environ["NEWS_RELAY_URL"] = "http://relay.invalid/x"
        os.environ["NEWS_RELAY_KEY"] = "k"
        os.environ.pop("NEWS_RELAY_URL2", None)
        os.environ.pop("NEWS_RELAY_KEY2", None)
        self._post = nr._get_session().post

    def tearDown(self):
        import os
        nr._get_session().post = self._post
        nr._auth_dead_until = 0.0
        for k, v in self._save.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def _serve_error(self, msg):
        class Resp:
            @staticmethod
            def json():
                return {"code": 40001, "msg": msg}
        nr._get_session().post = lambda *a, **kw: Resp()

    def test_auth_error_triggers_long_backoff(self):
        self._serve_error("token已过期")
        with self.assertRaises(Exception):
            nr._call("news", {})
        self.assertGreater(nr._auth_dead_until, 0, "鉴权失败该进入长退避")

    def test_backoff_short_circuits_without_request(self):
        """退避期内不该再发请求 —— 那正是要省掉的开销。"""
        self._serve_error("token已过期")
        try:
            nr._call("news", {})
        except Exception:
            pass
        calls = []
        nr._get_session().post = lambda *a, **kw: calls.append(1)
        with self.assertRaises(Exception):
            nr._call("news", {})
        self.assertEqual(calls, [], "退避期内不该发出网络请求")

    def test_non_auth_error_does_not_backoff(self):
        """普通失败（限流、超时）会自己好，不能一起长退避。"""
        self._serve_error("系统繁忙，请稍后重试")
        with self.assertRaises(Exception):
            nr._call("news", {})
        self.assertEqual(nr._auth_dead_until, 0.0)

    def test_reset_clears_backoff(self):
        self._serve_error("token已过期")
        try:
            nr._call("news", {})
        except Exception:
            pass
        r = nr.reset_auth_backoff()
        self.assertTrue(r["cleared"])
        self.assertEqual(nr._auth_dead_until, 0.0)


class NewsSourceTest(unittest.TestCase):
    """免费快讯源。原来只用了新浪+同花顺（一次 40 条），而实测东财单次
    就有 200 条，富途 50、财联社 20 —— 都不要权限。"""

    def test_sources_cover_the_free_ones(self):
        from backend.engine.news_ingest import _AK_SOURCES
        names = {n for n, _ in _AK_SOURCES}
        for must in ("stock_info_global_em", "stock_info_global_cls",
                     "stock_info_global_futu"):
            self.assertIn(must, names, f"{must} 是免费的，该用上")
        self.assertGreaterEqual(len(_AK_SOURCES), 5)

    def test_missing_function_is_skipped(self):
        """不同 akshare 版本函数集不同，缺了要跳过而不是整批失败。"""
        from backend.engine import news_ingest as ni
        import akshare as ak
        saved = ni._AK_SOURCES
        ni._AK_SOURCES = [("绝不存在的函数名", "假源")]
        try:
            self.assertEqual(ni._from_akshare(), [])
        finally:
            ni._AK_SOURCES = saved


class AnnouncementSourceTest(unittest.TestCase):
    """公告优先走东财。

    中转的 anns_d 随 token 在 2026-08-03 失效，但每次分析仍对每只成分股各调
    一次再报「token已过期」—— 一轮十几次无效请求，每次担着 45 秒超时。
    """

    def setUp(self):
        nr._ANN_DAY_CACHE.clear()
        self._saved = nr._announcements_from_em

    def tearDown(self):
        nr._announcements_from_em = self._saved
        nr._ANN_DAY_CACHE.clear()

    def test_em_first_relay_untouched(self):
        used = []
        nr._announcements_from_em = lambda c, d, l, with_status=False: (
            used.append("东财") or
            ([{"title": "重大合同", "time": "2026-08-06"}], True))
        real_call = nr._call
        nr._call = lambda *a, **kw: used.append("中转") or []
        try:
            out = nr.announcements("600519.SH")
            self.assertEqual(used, ["东财"], "东财给了就不该再问中转")
            self.assertEqual(out[0]["title"], "重大合同")
        finally:
            nr._call = real_call

    def test_no_announcements_is_a_conclusion(self):
        """东财取到了全市场数据、这只没公告 —— 那是结论不是失败，
        不该再去撞一次必然失败的中转（实测 600519 白等 25 秒）。"""
        used = []
        nr._announcements_from_em = lambda c, d, l, with_status=False: (
            used.append("东财") or ([], True))     # 取到了，但这只没有
        real_call = nr._call
        nr._call = lambda *a, **kw: used.append("中转") or []
        try:
            self.assertEqual(nr.announcements("600519.SH"), [])
            self.assertEqual(used, ["东财"], "不该回落到中转")
        finally:
            nr._call = real_call

    def test_em_failure_does_fall_back(self):
        """东财真失败时才回落 —— 别把降级路径也一起砍掉。"""
        used = []
        nr._announcements_from_em = lambda c, d, l, with_status=False: (
            used.append("东财") or ([], False))    # 没取到
        real_call = nr._call
        nr._call = lambda *a, **kw: used.append("中转") or []
        import os
        saved = {k: os.environ.get(k) for k in ("NEWS_RELAY_URL", "NEWS_RELAY_KEY")}
        os.environ["NEWS_RELAY_URL"] = "http://x.invalid/y"
        os.environ["NEWS_RELAY_KEY"] = "k"
        try:
            nr.announcements("600519.SH")
            self.assertEqual(used, ["东财", "中转"])
        finally:
            nr._call = real_call
            for k, v in saved.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def test_em_parses_and_filters_by_code(self):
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
            out = nr._announcements_from_em("600519", 30, 10)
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
            nr._announcements_from_em("600519", 30, 10)
            n1 = len(calls)
            nr._announcements_from_em("000858", 30, 10)   # 另一只标的
            self.assertEqual(len(calls), n1, "同一天不该重复拉全市场")
        finally:
            akshare_client.stock_notice_report = real

    def test_lookback_is_bounded(self):
        """翻一天就是一次全市场请求，别翻太多。"""
        self.assertLessEqual(nr.ANN_LOOKBACK_DAYS, 5)


class CacheTest(unittest.TestCase):
    """失败/空结果只能短缓存，否则一次抖动会让系统半小时看不见新闻。"""

    def setUp(self):
        nr._cache.clear()

    def tearDown(self):
        nr._cache.clear()

    def test_failure_not_cached_long(self):
        import time
        calls = []

        def boom():
            calls.append(1)
            raise RuntimeError("上游抖了")

        nr._cached("k", boom)
        self.assertEqual(len(calls), 1)
        # 立刻再调：还在 FAIL_TTL 内，用缓存
        nr._cached("k", boom)
        self.assertEqual(len(calls), 1)
        # 把时间戳推到 FAIL_TTL 之外：必须重试，而不是记住「没新闻」半小时
        nr._cache["k"] = ([], time.time() - nr.FAIL_TTL - 1)
        nr._cached("k", boom)
        self.assertEqual(len(calls), 2, "空结果过了 FAIL_TTL 就该重试")

    def test_success_cached_long(self):
        import time
        calls = []

        def ok():
            calls.append(1)
            return [{"title": "x"}]

        nr._cached("k", ok)
        nr._cache["k"] = ([{"title": "x"}], time.time() - nr.FAIL_TTL - 1)
        nr._cached("k", ok)
        self.assertEqual(len(calls), 1, "有结果就该按 CACHE_TTL 长缓存")


class HelperTest(unittest.TestCase):

    def test_ts_code(self):
        self.assertEqual(nr.to_ts_code("600519"), "600519.SH")
        self.assertEqual(nr.to_ts_code("000858"), "000858.SZ")
        self.assertEqual(nr.to_ts_code("512690.SH"), "512690.SH")
        self.assertEqual(nr.to_ts_code("159352"), "159352.SZ")

    def test_sector_news_needs_keyword(self):
        self.assertEqual(nr.sector_news(""), [])
        self.assertEqual(nr.sector_news(None), [])
        self.assertEqual(nr.sector_news("   "), [])

    def test_disabled_returns_empty(self):
        """两个端点都要清干净 —— 只清第一对时 enabled() 仍为真。"""
        import os
        keys = ("NEWS_RELAY_URL", "NEWS_RELAY_KEY",
                "NEWS_RELAY_URL2", "NEWS_RELAY_KEY2")
        save = {k: os.environ.pop(k, None) for k in keys}
        try:
            self.assertFalse(nr.enabled())
            self.assertEqual(nr._call("news", {}), [])
            s = nr.status()
            self.assertFalse(s["enabled"])
            self.assertFalse(s["healthy"])
        finally:
            for k, v in save.items():
                if v is not None:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main(verbosity=2)
