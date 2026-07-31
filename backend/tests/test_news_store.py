"""新闻库：去重、时间归一、关键词检索、过期清理。

跑法：docker exec quant-backend-wsl python -m unittest discover backend/tests -v
"""
import unittest
from datetime import datetime, timedelta

from backend.engine import news_store as nst

MARK = "__UNITTEST__"          # 测试数据标记，跑完清掉


def _item(title, days_ago=0, content="", url=""):
    t = (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")
    return {"title": MARK + title, "content": content, "time": t, "url": url}


def _cleanup():
    from backend.db import get_db
    db = get_db()
    if db is not None:
        db[nst.COLL].delete_many({"title": {"$regex": MARK}})


class NewsStoreTest(unittest.TestCase):

    def setUp(self):
        _cleanup()

    def tearDown(self):
        _cleanup()

    def test_dedup_same_title_and_day(self):
        """各源会报同一条新闻 —— 标题+日期相同就是一条，不能重复入库。"""
        self.assertEqual(nst.save([_item("重复新闻")], "源A"), 1)
        self.assertEqual(nst.save([_item("重复新闻")], "源B"), 0, "同一条不该再新增")
        hits = nst.search(MARK + "重复新闻", days=2)
        self.assertEqual(len(hits), 1)
        # 但两个来源都要记下来 —— 同一条被多家报到本身是可信度信号
        self.assertIn("源A", hits[0]["source"])
        self.assertIn("源B", hits[0]["source"])

    def test_whitespace_in_title_not_two_items(self):
        nst.save([_item("空 白 差异")], "源A")
        nst.save([{"title": MARK + "空白差异", "content": "", "time":
                   datetime.now().strftime("%Y-%m-%d %H:%M:%S")}], "源B")
        self.assertEqual(len(nst.search(MARK, days=2)), 1, "空白差异不该算两条")

    def test_search_by_keyword(self):
        # 库里有真实新闻，断言必须限定在带 MARK 的测试数据上，
        # 否则「半导体」会匹配到几十条真实新闻
        nst.save([_item("白酒行业回暖"), _item("半导体产能扩张"),
                  _item("银行理财新规")], "测试源")
        self.assertEqual(len(nst.search(MARK + "白酒", days=2)), 1)
        self.assertEqual(len(nst.search(MARK + "半导体", days=2)), 1)
        self.assertEqual(len(nst.search(MARK, days=2)), 3)

    def test_search_matches_content_too(self):
        uniq = MARK + "光伏产业链XYZ"
        nst.save([_item("标题无关", content=f"正文里提到了{uniq}")], "测试源")
        self.assertEqual(len(nst.search(uniq, days=2)), 1)

    def test_search_respects_days_window(self):
        nst.save([_item("今天的", 0), _item("十天前的", 10)], "测试源")
        recent = nst.search(MARK, days=3)
        self.assertEqual(len(recent), 1)
        self.assertIn("今天的", recent[0]["title"])
        self.assertEqual(len(nst.search(MARK, days=30)), 2)

    def test_empty_title_skipped(self):
        n = nst.save([{"title": "", "content": "没标题", "time": ""},
                      {"title": "   ", "content": "空白标题", "time": ""}], "测试源")
        self.assertEqual(n, 0, "没标题的条目不该入库")

    def test_time_normalisation(self):
        for raw, want in [("2026-07-31 10:20:30", "2026-07-31 10:20:30"),
                          ("20260731", "2026-07-31 00:00:00"),
                          ("2026/07/31 08:05", "2026-07-31 08:05:00"),
                          ("2026-07-31T09:15:00", "2026-07-31 09:15:00")]:
            self.assertEqual(nst._norm_time(raw), want, f"{raw} 归一失败")
        # 认不出来的格式退回当前时间，别把条目丢掉
        self.assertTrue(nst._norm_time("昨天").startswith(
            datetime.now().strftime("%Y-%m-%d")))

    def test_prune_removes_old(self):
        nst.save([_item("很旧的", 200), _item("新的", 1)], "测试源")
        self.assertEqual(len(nst.search(MARK, days=365)), 2)
        nst.prune(keep_days=90)
        left = nst.search(MARK, days=365)
        self.assertEqual(len(left), 1)
        self.assertIn("新的", left[0]["title"])

    def test_stats(self):
        nst.save([_item("统计用")], "测试源")
        s = nst.stats()
        self.assertTrue(s["available"])
        self.assertGreaterEqual(s["total"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
