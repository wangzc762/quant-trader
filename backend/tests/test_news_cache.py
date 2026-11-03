"""`score_news_sentiment` 的进程内 TTL 缓存。

背景：这个函数冷启动实测约 6.6s（东财抓取 + 关键词打分），盘中每 5 分钟巡检
都会对每只候选重复付一次。缓存本身不难，难的是别把它变成「错误放大器」：

- 键必须带 instrument_type —— ETF 按行业/主题关键词取新闻，同一只标的换个
  口径就是另一套新闻，混键会把 A 口径的结论发给 B 口径；
- 命中必须给深拷贝 —— 调用方随手改 ``headlines`` 不能改到缓存本体；
- 抛异常那次绝不能写缓存 —— 一次东财超时若被缓存成「今天没新闻」，后面
  600 秒的巡检都会拿着这个假事实跑（2026-10-23 审计：缺数据被当成正面证据）。
"""
import copy
import unittest
from unittest.mock import patch

# 一份「正常」的打分结果，字段与 _score_news_sentiment_uncached 的返回一致
_RESULT = {
    "score": 0.62,
    "summary": "近期新闻偏多：资金净流入 等利好信号",
    "headlines": [{"title": "资金净流入 2 亿元，份额增长", "time": "2026-11-03"}],
    "positive_count": 1,
    "negative_count": 0,
}


class NewsScoreCacheTest(unittest.TestCase):
    def setUp(self):
        from backend.engine import news_sentiment as ns

        self.ns = ns
        ns.clear_news_cache()

    def tearDown(self):
        self.ns.clear_news_cache()

    def _patch_uncached(self):
        """把真实打分（抓取 + 关键词）换成一个计数器。"""
        return patch.object(self.ns, "_score_news_sentiment_uncached",
                            return_value=copy.deepcopy(_RESULT))

    def test_same_args_scored_once(self):
        with self._patch_uncached() as m:
            first = self.ns.score_news_sentiment("600519", "stock")
            second = self.ns.score_news_sentiment("600519", "stock")
        self.assertEqual(m.call_count, 1, "同参数第二次必须命中缓存")
        self.assertEqual(first, second)

    def test_different_instrument_type_scored_twice(self):
        with self._patch_uncached() as m:
            self.ns.score_news_sentiment("510880", "etf_broad")
            self.ns.score_news_sentiment("510880", "etf_sector")
        self.assertEqual(m.call_count, 2, "instrument_type 是缓存键的一部分")

    def test_code_suffix_and_empty_instrument_type_share_key(self):
        # 键 = (裸代码 zfill(6), instrument_type or "")
        with self._patch_uncached() as m:
            self.ns.score_news_sentiment("600519.SH")
            self.ns.score_news_sentiment("600519", "")
        self.assertEqual(m.call_count, 1, "带后缀与空 instrument_type 必须同键")

    def test_hit_returns_deep_copy(self):
        with self._patch_uncached() as m:
            first = self.ns.score_news_sentiment("600519", "stock")
            # 调用方把返回值改坏：不能污染缓存本体
            first["score"] = 0.0
            first["summary"] = "被调用方改坏"
            first["headlines"].clear()
            first["headlines"].append({"title": "被调用方塞进来的", "time": ""})
            second = self.ns.score_news_sentiment("600519", "stock")
        self.assertEqual(m.call_count, 1)
        self.assertEqual(second, _RESULT, "缓存必须还是原始结果")
        self.assertIsNot(second["headlines"], first["headlines"])

    def test_refresh_forces_recompute_and_overwrites(self):
        with self._patch_uncached() as m:
            self.ns.score_news_sentiment("600519", "stock")
            m.return_value = dict(_RESULT, score=0.9, summary="刷新后的结果")
            fresh = self.ns.score_news_sentiment("600519", "stock", refresh=True)
            after = self.ns.score_news_sentiment("600519", "stock")
        self.assertEqual(m.call_count, 2, "refresh=True 必须跳过缓存重算")
        self.assertEqual(fresh["score"], 0.9)
        self.assertEqual(after, fresh, "refresh 结果必须覆盖缓存")

    def test_expired_ttl_recomputes(self):
        with self._patch_uncached() as m:
            self.ns.score_news_sentiment("600519", "stock")
            with patch.object(self.ns, "_NEWS_CACHE_TTL", 0):
                self.ns.score_news_sentiment("600519", "stock")
        self.assertEqual(m.call_count, 2, "TTL 过期后必须重算")

    def test_exception_is_not_cached(self):
        with self._patch_uncached() as m:
            m.side_effect = [RuntimeError("东财超时"), copy.deepcopy(_RESULT)]

            with self.assertRaises(RuntimeError):
                self.ns.score_news_sentiment("600519", "stock")
            self.assertEqual(self.ns._NEWS_CACHE, {},
                             "抛异常那次不能留下任何缓存条目")

            out = self.ns.score_news_sentiment("600519", "stock")
        self.assertEqual(m.call_count, 2, "失败后下一次必须真实重算")
        self.assertEqual(out, _RESULT)


if __name__ == "__main__":
    unittest.main(verbosity=2)
