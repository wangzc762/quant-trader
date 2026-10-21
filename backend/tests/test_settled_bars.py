"""K 线定稿口径：盘中写的那根不能当成全天数据。

事故事实（2026-10-21 生产实测）：13:19 跑选股时，qbot 因子会把候选的 K 线
顺手落库，那根是**盘中**价格 + 累计成交额（`159530` 等 40 只，updated_at
13:19:40）。`is_fresh()` 只看日期，于是「今天已有那根」= 新鲜，收盘后的预热
跳过它 —— 盘中值被当成定稿值永久留在库里，回测/IC/信号复盘都会读到。

修法：`save_bars` 给当天收盘前写入的档打 `partial`；`warmup` 遇到最新一根
未定稿时必须重抓，不能因为「日期是今天」就跳过。
"""
import inspect
import unittest
from datetime import datetime
from unittest import mock

from backend.engine import bar_store


class _FakeColl:
    def __init__(self, doc):
        self.doc = doc

    def find_one(self, *_args, **_kwargs):
        return self.doc


class PartialBarTest(unittest.TestCase):
    def test_intraday_write_is_partial(self):
        self.assertTrue(bar_store._is_partial_bar("2026-10-21", datetime(2026, 10, 21, 10, 30)))
        self.assertTrue(bar_store._is_partial_bar("2026-10-21", datetime(2026, 10, 21, 13, 19)))

    def test_close_and_after_is_settled(self):
        self.assertFalse(bar_store._is_partial_bar("2026-10-21", datetime(2026, 10, 21, 15, 0)))
        self.assertFalse(bar_store._is_partial_bar("2026-10-21", datetime(2026, 10, 21, 20, 5)))

    def test_other_days_are_settled(self):
        self.assertFalse(bar_store._is_partial_bar("2026-10-20", datetime(2026, 10, 21, 10, 30)))


class UnsettledLatestTest(unittest.TestCase):
    def _call(self, doc):
        with mock.patch.object(bar_store, "_coll", return_value=_FakeColl(doc)):
            return bar_store._unsettled_latest("600519")

    def test_partial_flag_wins(self):
        self.assertTrue(self._call({"date": "2026-10-21", "partial": True,
                                    "updated_at": "2026-10-21 15:30:00"}))

    def test_legacy_row_without_flag_uses_write_time(self):
        # 存量数据没有 partial 字段：写入时间早于收盘 → 仍未定稿
        self.assertTrue(self._call({"date": "2026-10-21",
                                    "updated_at": "2026-10-21 13:19:40"}))

    def test_after_close_write_is_settled(self):
        self.assertFalse(self._call({"date": "2026-10-21",
                                     "updated_at": "2026-10-21 15:25:03"}))

    def test_previous_day_is_settled(self):
        self.assertFalse(self._call({"date": "2026-10-20",
                                     "updated_at": "2026-10-21 09:00:00"}))

    def test_missing_doc_or_store(self):
        self.assertFalse(self._call(None))
        with mock.patch.object(bar_store, "_coll", return_value=None):
            self.assertFalse(bar_store._unsettled_latest("600519"))


class UnsettledTodayTest(unittest.TestCase):
    def _call(self, docs):
        coll = mock.MagicMock()
        coll.find.return_value = docs
        with mock.patch.object(bar_store, "_coll", return_value=coll):
            return bar_store._unsettled_today(datetime(2026, 10, 21, 15, 30))

    def test_collects_partial_and_intraday_written(self):
        out = self._call([
            {"code": "600519", "updated_at": "2026-10-21 13:19:40"},
            {"code": "000858", "updated_at": "2026-10-21 15:25:00"},
            {"code": "510300", "partial": True, "updated_at": "2026-10-21 15:25:00"},
        ])
        self.assertEqual(out, {"600519", "510300"})

    def test_store_unavailable_returns_empty(self):
        with mock.patch.object(bar_store, "_coll", return_value=None):
            self.assertEqual(bar_store._unsettled_today(), set())


class WarmupRepairTest(unittest.TestCase):
    def test_warmup_refreshes_unsettled_latest(self):
        src = inspect.getsource(bar_store.warmup)
        # 跟踪标的与候选两条路径都必须看「写的时候是不是盘中」
        self.assertEqual(src.count("_unsettled_latest"), 2)

    def test_warmup_prioritises_unsettled_codes(self):
        # max_refresh 是硬上限：未定稿的必须排前面，否则会被截掉
        src = inspect.getsource(bar_store.warmup)
        self.assertIn("_unsettled_today", src)
        self.assertIn("others.sort", src)

    def test_save_bars_marks_partial(self):
        src = inspect.getsource(bar_store.save_bars)
        self.assertIn('"partial"', src)


if __name__ == "__main__":
    unittest.main()
