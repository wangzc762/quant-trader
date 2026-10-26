"""回填的「这天收完了吗」必须按当前关注名单点人数，不能只看探针。

2026-10 把 ETF 成分股并进 `relevant_codes()` 之后，`backfill()` 仍然用
`metrics_store.get(kind, PROBE, d)` 判断某天是否已收 —— 探针（600519）在
老日期上一直是齐的，于是新进来的 60 只成分股在这些日期被永久跳过，
`chip_ingest` 连 60 天换手率都凑不齐，筹码因子只有 2/63 只标的能算。
"""

import unittest
from unittest import mock

from backend.engine import metrics_ingest


class BackfillDayCoverageTest(unittest.TestCase):

    @staticmethod
    def _d(offset: int = 0) -> str:
        from datetime import datetime, timedelta
        return (datetime.now() - timedelta(days=offset)).strftime("%Y-%m-%d")

    def _run(self, coverage_by_day, days=2, expected=("600519", "000858", "002415")):
        fetched = []
        saved = []

        def fake_fetch(api, date, kind=""):
            fetched.append((kind, date))
            return [{"ts_code": "600519.SH", "trade_date": date.replace("-", "")}]

        def fake_save(kind, rows, src=""):
            saved.append((kind, len(rows)))
            return len(rows)

        with mock.patch.object(metrics_ingest, "relevant_codes",
                               return_value=set(expected)), \
             mock.patch.object(metrics_ingest, "is_etf_code",
                               return_value=False), \
             mock.patch.object(metrics_ingest, "_fetch_day", side_effect=fake_fetch), \
             mock.patch.object(metrics_ingest.time, "sleep", lambda *_: None), \
             mock.patch("backend.engine.trade_calendar.is_trading_day",
                        return_value=True), \
             mock.patch("backend.engine.metrics_store.day_coverage",
                        side_effect=lambda k, d, codes: coverage_by_day.get(d, 0)), \
             mock.patch("backend.engine.metrics_store.save", side_effect=fake_save), \
             mock.patch("backend.engine.metrics_store.stats", return_value={}):
            out = metrics_ingest.backfill(days=days, kinds=["basic"])
        return out, fetched, saved

    def test_day_covered_only_for_probe_is_refilled(self):
        # 探针有、其余 2 只没有 → 覆盖 1 < ceil(3*0.9)=3，必须重收
        out, fetched, saved = self._run({self._d(0): 1, self._d(1): 1})
        self.assertEqual(len(fetched), 2, fetched)
        self.assertEqual(out["done"]["basic"]["days"], 2)

    def test_day_fully_covered_is_skipped(self):
        out, fetched, saved = self._run({self._d(0): 3, self._d(1): 3})
        self.assertEqual(fetched, [])
        self.assertEqual(out["done"]["basic"]["days"], 0)

    def test_force_still_refills_covered_days(self):
        fetched = []
        with mock.patch.object(metrics_ingest, "relevant_codes",
                               return_value={"600519"}), \
             mock.patch.object(metrics_ingest, "is_etf_code",
                               return_value=False), \
             mock.patch.object(metrics_ingest, "_fetch_day",
                               side_effect=lambda *a, **k: fetched.append(a) or []), \
             mock.patch.object(metrics_ingest.time, "sleep", lambda *_: None), \
             mock.patch("backend.engine.metrics_store.day_coverage",
                        return_value=1), \
             mock.patch("backend.engine.metrics_store.save", return_value=0), \
             mock.patch("backend.engine.metrics_store.stats", return_value={}):
            metrics_ingest.backfill(days=1, kinds=["basic"], force=True)
        self.assertEqual(len(fetched), 1)


class DayCoverageCountTest(unittest.TestCase):
    """metrics_store.day_coverage 的入参归一化。"""

    def test_counts_only_given_codes(self):
        from backend.engine import metrics_store
        coll = mock.MagicMock()
        coll.count_documents.return_value = 2
        with mock.patch.object(metrics_store, "_coll", return_value=coll):
            n = metrics_store.day_coverage("basic", "20261023",
                                           ["600519.SH", "000858"])
        self.assertEqual(n, 2)
        q = coll.count_documents.call_args[0][0]
        self.assertEqual(q["date"], "2026-10-23")
        self.assertEqual(sorted(q["code"]["$in"]), ["000858", "600519"])

    def test_empty_codes_returns_zero(self):
        from backend.engine import metrics_store
        self.assertEqual(metrics_store.day_coverage("basic", "2026-10-23", []), 0)


if __name__ == "__main__":
    unittest.main()
