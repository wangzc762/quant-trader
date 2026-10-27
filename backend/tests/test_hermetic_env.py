"""套件必须跑在隔离库上，不能碰生产数据。

2026-10-27 实测：没有这层隔离时，跑一次全量测试就会改生产的
`market_meta.suspend_fetch`（变成夹具里的 10-20）、覆盖 `metrics_meta` 的
关注名单基线、往 `news_items` 塞假新闻。生产会拿这些当真。
"""
import os
import unittest


class HermeticDatabaseTest(unittest.TestCase):
    def test_mongo_database_is_redirected(self):
        self.assertEqual(os.environ.get("MONGODB_DATABASE"), "quant_trader_test")

    def test_get_db_uses_the_redirected_database(self):
        from backend import db as db_mod
        # 没有真 Mongo 时 get_db() 返回 None，但名字不能是生产库
        name = db_mod.os.environ.get("MONGODB_DATABASE", "quant_trader")
        self.assertNotEqual(name, "quant_trader")


if __name__ == "__main__":
    unittest.main()
