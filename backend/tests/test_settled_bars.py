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


class _Cursor:
    def __init__(self, rows):
        self._rows = rows

    def sort(self, *_args, **_kwargs):
        return self._rows


class _FindColl:
    """够用的假集合：记录查询条件，并按 partial 条件过滤。"""

    def __init__(self, rows):
        self.rows = rows
        self.query = None

    def find(self, query, _projection=None):
        self.query = query
        rows = list(self.rows)
        if query.get("partial") == {"$ne": True}:
            rows = [r for r in rows if r.get("partial") is not True]
        return _Cursor(rows)


class RowSettledTest(unittest.TestCase):
    """读路径的定稿判据（兼容没有 partial 字段的存量数据）。"""

    def test_partial_flag_is_unsettled(self):
        self.assertFalse(bar_store._row_settled(
            {"date": "2026-10-21", "partial": True,
             "updated_at": "2026-10-21 15:30:00"}, "2026-10-21"))

    def test_legacy_intraday_write_is_unsettled(self):
        self.assertFalse(bar_store._row_settled(
            {"date": "2026-10-21", "updated_at": "2026-10-21 13:19:40"},
            "2026-10-21"))

    def test_legacy_after_close_write_is_settled(self):
        self.assertTrue(bar_store._row_settled(
            {"date": "2026-10-21", "updated_at": "2026-10-21 15:25:03"},
            "2026-10-21"))

    def test_previous_day_is_always_settled(self):
        self.assertTrue(bar_store._row_settled(
            {"date": "2026-10-20", "updated_at": "2026-10-21 09:00:00"},
            "2026-10-21"))


class LoadBarsSkipsPartialTest(unittest.TestCase):
    """读路径也必须挡住盘中快照 —— 否则因子/筹码/复盘照样吃脏数据。"""

    def test_query_excludes_partial(self):
        coll = _FindColl([])
        with mock.patch.object(bar_store, "_coll", return_value=coll):
            bar_store.load_bars("600519")
        self.assertEqual(coll.query.get("partial"), {"$ne": True})

    def test_partial_row_is_not_returned(self):
        coll = _FindColl([
            {"date": "2026-10-20", "open": 1.0, "high": 2.0, "low": 0.5,
             "close": 1.5, "volume": 10, "amount": 100},
            {"date": "2026-10-21", "open": 1.0, "high": 2.0, "low": 0.5,
             "close": 1.6, "volume": 5, "amount": 50, "partial": True},
        ])
        with mock.patch.object(bar_store, "_coll", return_value=coll):
            df = bar_store.load_bars("600519")
        self.assertIsNotNone(df)
        self.assertEqual(list(df["date"]), ["2026-10-20"])

    def test_legacy_intraday_row_is_filtered_out(self):
        """存量数据没有 partial 字段，只能靠写入时间挡住（2026-10-21 的 40 根）。"""
        today = datetime.now().strftime("%Y-%m-%d")
        coll = _FindColl([
            {"date": "2026-10-20", "open": 1.0, "high": 2.0, "low": 0.5,
             "close": 1.5, "volume": 10, "amount": 100,
             "updated_at": f"{today} 15:25:00"},
            {"date": today, "open": 1.0, "high": 2.0, "low": 0.5,
             "close": 1.6, "volume": 5, "amount": 50,
             "updated_at": f"{today} 13:19:40"},
        ])
        with mock.patch.object(bar_store, "_coll", return_value=coll):
            df = bar_store.load_bars("600519")
        self.assertEqual(list(df["date"]), ["2026-10-20"])

    def test_settled_rows_still_returned(self):
        coll = _FindColl([
            {"date": "2026-10-20", "open": 1.0, "high": 2.0, "low": 0.5,
             "close": 1.5, "volume": 10, "amount": 100},
            {"date": "2026-10-21", "open": 1.0, "high": 2.0, "low": 0.5,
             "close": 1.7, "volume": 12, "amount": 120},
        ])
        with mock.patch.object(bar_store, "_coll", return_value=coll):
            df = bar_store.load_bars("600519")
        self.assertEqual(len(df), 2)


class RefreshMetricsTargetTest(unittest.TestCase):
    """指标汇集必须抓「上游已发布」的交易日：15:25 抓今天永远是 0 行。"""

    def _run(self, results, calendar="2026-10-20", calendar_raises=False,
             day=None):
        from backend import job_defs
        from backend.engine import metrics_ingest, metrics_store
        calls = []

        def _ingest(d):
            calls.append(d)
            idx = min(len(calls) - 1, len(results) - 1)
            return dict(results[idx])

        cal = mock.MagicMock(side_effect=RuntimeError("no calendar")) \
            if calendar_raises else mock.MagicMock(return_value=calendar)
        is_td = lambda d: d.weekday() < 5       # noqa: E731  2026-10-19 是周一
        with mock.patch("backend.engine.trade_calendar.last_settled_trading_day", cal), \
                mock.patch("backend.engine.trade_calendar.is_trading_day",
                           side_effect=is_td), \
                mock.patch.object(metrics_ingest, "ingest_day", side_effect=_ingest), \
                mock.patch.object(metrics_store, "prune"), \
                mock.patch.object(metrics_store, "prune_irrelevant"):
            out = job_defs._refresh_metrics(day)
        return out, calls

    def test_uses_last_settled_trading_day(self):
        out, calls = self._run([{"ok": True, "date": "2026-10-20"}])
        self.assertEqual(calls, ["2026-10-20"])
        self.assertTrue(out["ok"])

    def test_explicit_day_wins(self):
        _, calls = self._run([{"ok": True}], day="2026-10-21")
        self.assertEqual(calls, ["2026-10-21"])

    def test_calendar_failure_falls_back_to_today(self):
        _, calls = self._run([{"ok": True}], calendar_raises=True)
        self.assertEqual(calls, [None])      # ingest_day(None) = 今天

    def test_empty_day_falls_back_to_previous_trading_day(self):
        out, calls = self._run([{"ok": False, "errors": ["0 行"]},
                                {"ok": True, "date": "2026-10-19"}])
        self.assertEqual(calls, ["2026-10-20", "2026-10-19"])
        self.assertTrue(out["ok"], "补到上一交易日就不该把任务打成 partial")
        self.assertEqual(out["fallback_date"], "2026-10-19")

    def test_both_days_failing_keeps_failure(self):
        out, calls = self._run([{"ok": False, "errors": ["0 行"]},
                                {"ok": False, "errors": ["还是 0 行"]}])
        self.assertEqual(len(calls), 2)
        self.assertFalse(out["ok"])
        self.assertIn("fallback", out)


class MetricsAfterCloseTest(unittest.TestCase):
    """盘后 15:25 显式抓上一交易日（当天的 daily_basic 还没发布）。"""

    def test_targets_previous_trading_day(self):
        from backend import job_defs
        with mock.patch("backend.engine.trade_calendar.last_settled_trading_day",
                        return_value="2026-10-21"), \
                mock.patch.object(job_defs, "_previous_trading_day",
                                  return_value="2026-10-20"), \
                mock.patch.object(job_defs, "_refresh_metrics",
                                  return_value={"ok": True}) as rm:
            job_defs._metrics_after_close()
        rm.assert_called_once_with("2026-10-20")

    def test_previous_trading_day_skips_weekend(self):
        from backend import job_defs
        with mock.patch("backend.engine.trade_calendar.is_trading_day",
                        side_effect=lambda d: d.weekday() < 5):
            self.assertEqual(job_defs._previous_trading_day("2026-10-19"),
                             "2026-10-16")
            self.assertEqual(job_defs._previous_trading_day("2026-10-21"),
                             "2026-10-20")
            self.assertIsNone(job_defs._previous_trading_day(None))


if __name__ == "__main__":
    unittest.main()
