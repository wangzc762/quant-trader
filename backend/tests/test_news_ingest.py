"""多源新闻汇集：全部免费直连源，谁挂了都不影响其余的。

第三方中转已于 2026-08 移除，这里保证：
  1. 免费快讯源都还在（东财/财联社/富途等）
  2. 某个 akshare 版本缺函数时跳过，而不是整批失败

跑法：docker exec quant-backend-wsl python -m unittest discover backend/tests -v
"""
import unittest


class NewsSourceTest(unittest.TestCase):
    """免费快讯源。实测单次返回量：东财 200 条、富途 50、
    财联社 20、新浪 20、同花顺 20 —— 都不要权限。"""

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
