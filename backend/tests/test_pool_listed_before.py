# -*- coding: utf-8 -*-
"""`backtest_pool --listed-before`：剔除「回测起点时还没上市」的事后样本。

存活偏差里最硬的一类是：今天还在交易的标的，回测起点时根本不存在。用
`stock_meta.list_date` 能直接剔掉这类样本（而不是靠猜测），但元数据缺失时
必须保留标的并计数 —— 用「查不到就删」修正偏差等于制造另一种偏差。
"""
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend.scripts import backtest_pool as pool

CODES = ["600519", "159680", "688506", "510300"]


def _write_codes(codes):
    tmp = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False,
                                      encoding="utf-8")
    tmp.write("\n".join(codes))
    tmp.close()
    return tmp.name


class FilterListedBeforeTestCase(unittest.TestCase):
    def test_keeps_earlier_and_missing(self):
        dates = {"600519": "2001-08-27", "159680": "2022-11-30"}

        kept, dropped = pool.filter_listed_before(CODES, "2022-03-01", dates)

        self.assertEqual(kept, ["600519", "688506", "510300"])
        self.assertEqual(dropped, [("159680", "2022-11-30")])

    def test_same_day_is_kept(self):
        kept, dropped = pool.filter_listed_before(
            ["159680"], "2022-11-30", {"159680": "2022-11-30"})

        self.assertEqual(kept, ["159680"])
        self.assertEqual(dropped, [])

    def test_all_missing_keeps_everything(self):
        kept, dropped = pool.filter_listed_before(CODES, "2022-03-01", {})

        self.assertEqual(kept, CODES)
        self.assertEqual(dropped, [])

    def test_bad_before_raises(self):
        with self.assertRaises(ValueError):
            pool.filter_listed_before(CODES, "2022/03/01", {})

    def test_dirty_list_date_protected(self):
        # 非 10 位日期按「缺失」处理（保留），不参与比较
        kept, dropped = pool.filter_listed_before(
            ["600519"], "2022-03-01", {"600519": "bad"})

        self.assertEqual(kept, ["600519"])
        self.assertEqual(dropped, [])


class ListingDatesTestCase(unittest.TestCase):
    class _Cursor(list):
        pass

    def test_reads_and_normalizes(self):
        coll = mock.Mock()
        coll.find.return_value = self._Cursor([
            {"code": "600519", "list_date": "2001-08-27T00:00:00"},
            {"code": "159680", "list_date": "2022-11-30"},
            {"code": "x", "list_date": None},
        ])

        found = pool.listing_dates(["600519", "159680", "x"], coll=coll)

        self.assertEqual(found, {"600519": "2001-08-27", "159680": "2022-11-30"})
        query = coll.find.call_args[0][0]
        self.assertEqual(query["code"]["$in"], ["600519", "159680", "x"])

    def test_db_failure_returns_empty(self):
        coll = mock.Mock()
        coll.find.side_effect = RuntimeError("mongo down")

        self.assertEqual(pool.listing_dates(["600519"], coll=coll), {})

    def test_empty_codes_short_circuits(self):
        coll = mock.Mock()

        self.assertEqual(pool.listing_dates([], coll=coll), {})
        coll.find.assert_not_called()


class CliListedBeforeTestCase(unittest.TestCase):
    def _patches(self):
        return [
            mock.patch.object(pool, "listing_dates"),
            mock.patch.object(pool, "_preload_metrics", return_value={}),
            mock.patch.object(pool, "_reset_runtime_caches", return_value={}),
            mock.patch.object(pool, "_reset_metrics_cache"),
            mock.patch.object(pool, "_read_cache_stats", return_value={}),
            mock.patch.object(pool, "_read_metrics_cache_stats", return_value={}),
            mock.patch.object(pool, "_cache_count", return_value=0),
        ]

    def _run(self, argv, dates):
        out, err = io.StringIO(), io.StringIO()
        patches = self._patches()
        started = [p.start() for p in patches]
        try:
            started[0].return_value = dates
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = pool.main(argv)
        finally:
            for patch in reversed(patches):
                patch.stop()
        return code, out.getvalue(), err.getvalue()

    def _argv(self, path, *extra, start="2022-03-01"):
        tmp_out = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        tmp_out.close()
        self.addCleanup(lambda: Path(tmp_out.name).unlink(missing_ok=True))
        return ["--codes-file", path, "--start", start, "--end", "2023-03-01",
                "--out", tmp_out.name, *extra]

    def _result(self):
        return {"status": "done", "config": {}, "metrics": {}, "orders": [],
                "nav_curve": []}

    def test_filters_and_reports(self):
        path = _write_codes(["600519", "159680", "510300"])
        dates = {"600519": "2001-08-27", "159680": "2022-11-30",
                 "510300": "2012-05-28"}
        with mock.patch.object(pool, "_run_backtest",
                               return_value=self._result()) as run:
            code, out, _ = self._run(
                self._argv(path, "--listed-before", "auto"), dates)

        self.assertEqual(code, 0)
        self.assertIn("剔除 1 只", out)
        self.assertIn("上市日过滤", out)
        sent = run.call_args[0][0]
        self.assertEqual(sent["universe"], ["600519", "510300"])
        self.assertEqual(sent["listed_before"], "2022-03-01")

    def test_bad_date_is_argument_error(self):
        path = _write_codes(["600519"])
        code, _, err = self._run(
            self._argv(path, "--listed-before", "2022/03/01"), {})

        self.assertEqual(code, 2)
        self.assertIn("--listed-before", err)

    def test_metadata_unavailable_keeps_all(self):
        path = _write_codes(["600519", "159680"])
        with mock.patch.object(pool, "_run_backtest",
                               return_value=self._result()) as run:
            code, out, err = self._run(
                self._argv(path, "--listed-before", "2022-03-01"), {})

        self.assertEqual(code, 0)
        self.assertIn("跳过 --listed-before 过滤", err)
        self.assertNotIn("上市日过滤（", out)
        self.assertEqual(run.call_args[0][0]["universe"],
                         ["600519", "159680"])
        self.assertNotIn("listed_before", run.call_args[0][0])

    def test_filter_leaving_nothing_fails(self):
        path = _write_codes(["159680"])
        code, _, err = self._run(
            self._argv(path, "--listed-before", "2022-03-01"),
            {"159680": "2022-11-30"})

        self.assertEqual(code, 2)
        self.assertIn("没有可用代码", err)


if __name__ == "__main__":
    unittest.main()
