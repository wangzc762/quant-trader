"""台账下游字段：类型与持仓上下文必须真的落库，复盘必须能按类型拆开看。

2026-10-26 实盘核查发现三处「内存里有、台账里没有」：

1. `Signal.instrument_type` 只在内存里对风控生效 —— `signals` 表没有这一列，
   `save_signal` 的 INSERT 也没有，API/复盘读回来永远是 NULL。风控那句
   「防御档只放行宽基 ETF」到底按什么类型判的，事后查不出来。
2. `_enrich_signal_decision` 一直往信号里写 `holding_cost/holding_quantity/
   holding_pnl_pct/holding_weight_pct/holding_name`，但表里没有这些列，
   `routes.py` 的 `s.get("holding_name")` 兜底从来没取到过值。
3. `signal_review` 只按动作/置信度/档位/模式分桶，不分标的类型 ——
   「宽基 ETF 半仓放行」这条例外值不值，无法用命中率回答。
"""

import importlib
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import backend.engine.metrics_ingest as metrics_ingest
import backend.engine.signal_review as signal_review
import backend.storage as st

_NEW_SIGNAL_COLUMNS = (
    "instrument_type",
    "holding_cost",
    "holding_quantity",
    "holding_pnl_pct",
    "holding_weight_pct",
    "holding_name",
)

_LEGACY_SIGNALS_DDL = """
    CREATE TABLE signals (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        stock_code    TEXT NOT NULL,
        action        TEXT NOT NULL,
        target_price  REAL,
        confidence    REAL NOT NULL,
        risk_score    REAL NOT NULL,
        reasoning     TEXT,
        passed_risk   INTEGER DEFAULT 0,
        reject_reason TEXT,
        created_at    TEXT
    )
"""


def _reload_storage(path: Path):
    with patch.dict(os.environ, {"QUANT_DB_PATH": str(path)}):
        return importlib.reload(st)


class SignalLedgerColumnsTest(unittest.TestCase):
    def tearDown(self):
        st._SCHEMA_READY = False
        importlib.reload(st)

    def test_new_table_has_type_and_holding_columns(self):
        mod = _reload_storage(Path(tempfile.mkdtemp()) / "new.db")
        mod.init_db()
        with mod.get_conn() as conn:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(signals)")}
        for name in _NEW_SIGNAL_COLUMNS:
            self.assertIn(name, cols)

    def test_legacy_table_gets_columns_added(self):
        path = Path(tempfile.mkdtemp()) / "legacy.db"
        conn = sqlite3.connect(str(path))
        conn.execute(_LEGACY_SIGNALS_DDL)
        conn.commit()
        conn.close()

        mod = _reload_storage(path)
        mod.init_db()
        with mod.get_conn() as c:
            cols = {r["name"] for r in c.execute("PRAGMA table_info(signals)")}
        for name in _NEW_SIGNAL_COLUMNS:
            self.assertIn(name, cols)

    def test_save_and_read_back_keeps_type_and_holding_context(self):
        mod = _reload_storage(Path(tempfile.mkdtemp()) / "rt.db")
        mod.init_db()
        sid = mod.save_signal({
            "stock_code": "510880", "action": "买入", "confidence": 0.7,
            "risk_score": 0.2, "reasoning": "AI 分析", "passed_risk": True,
            "instrument_type": "etf_broad",
            "holding_cost": 3.21, "holding_quantity": 1000,
            "holding_pnl_pct": -2.5, "holding_weight_pct": 12.0,
            "holding_name": "红利ETF华泰柏瑞",
            "mode": "real",
        })
        row = mod.list_signals(limit=1)[0]
        self.assertEqual(row["id"], sid)
        self.assertEqual(row["instrument_type"], "etf_broad")
        self.assertAlmostEqual(row["holding_cost"], 3.21)
        self.assertEqual(row["holding_quantity"], 1000)
        self.assertAlmostEqual(row["holding_pnl_pct"], -2.5)
        self.assertAlmostEqual(row["holding_weight_pct"], 12.0)
        self.assertEqual(row["holding_name"], "红利ETF华泰柏瑞")


class ErrorSignalTypeTest(unittest.TestCase):
    def test_error_signal_carries_instrument_type(self):
        from backend.scheduler import _build_error_signal

        with patch("backend.engine.screener._code_to_type",
                   return_value="etf_sector"):
            d = _build_error_signal("512800", "上游超时", "real", "b1")
        self.assertEqual(d["instrument_type"], "etf_sector")
        self.assertEqual(d["decision_stage"], "error")
        # 这条记录必须能直接进台账：save_signal 拿到的键里要有类型
        self.assertIn("instrument_type", d)


class ReviewByTypeTest(unittest.TestCase):
    def _bars(self):
        dates = [f"2026-10-{d:02d}" for d in range(10, 31)]
        return pd.DataFrame([{"date": d, "open": 10.0, "close": 10.5}
                             for d in dates])

    def test_type_label_maps_known_and_unknown(self):
        self.assertEqual(signal_review._type_label("etf_broad"), "宽基ETF")
        self.assertEqual(signal_review._type_label("etf_sector"), "行业ETF")
        self.assertEqual(signal_review._type_label("stock"), "个股")
        self.assertEqual(signal_review._type_label(None), "类型未知")
        # 未知的新类型原样保留，不冒充个股
        self.assertEqual(signal_review._type_label("reits"), "reits")

    def test_review_splits_by_type_and_falls_back_to_candidate_type(self):
        rows = [
            {"stock_code": "510880", "action": "买入", "confidence": 0.7,
             "created_at": "2026-10-13 08:52:00", "reasoning": "AI 分析",
             "instrument_type": "etf_broad", "mode": "real",
             "exec_status": "not_executed"},
            # 历史行没有 instrument_type，只能靠候选里的类型救回来
            {"stock_code": "512890", "action": "买入", "confidence": 0.6,
             "created_at": "2026-10-13 08:52:00", "reasoning": "AI 分析",
             "candidate_type": "etf_sector", "mode": "real",
             "exec_status": "not_executed"},
        ]
        with patch("backend.storage.list_signals", return_value=rows), \
                patch("backend.engine.bar_store.load_bars",
                      return_value=self._bars()):
            out = signal_review.review(save=False)

        self.assertIn("by_type", out)
        self.assertIn("宽基ETF", out["by_type"])
        self.assertIn("行业ETF", out["by_type"])
        self.assertEqual(out["by_type"]["宽基ETF"]["n"], 1)
        self.assertEqual(out["by_type"]["行业ETF"]["n"], 1)
        self.assertEqual(out["recent"][0]["type_label"], "宽基ETF")


class _FakeCollection:
    def __init__(self, doc):
        self.doc = doc

    def find_one(self, query=None, sort=None, **kwargs):
        return self.doc


class _FakeDB:
    def __init__(self, docs):
        self.docs = docs

    def __getitem__(self, name):
        return _FakeCollection(self.docs.get(name, {}))


class AnalysisEtfCodesTest(unittest.TestCase):
    def _db(self, doc):
        return _FakeDB({"screening_results": doc})

    def test_reads_latest_candidates_per_mode(self):
        db = self._db({"screened_at": datetime.now().isoformat(),
                       "candidates": [
                           {"code": "510880", "name": "红利ETF",
                            "instrument_type": "etf_broad"},
                           {"code": "512890", "name": "红利低波ETF",
                            "instrument_type": "etf_sector"},
                           {"code": "600519", "name": "贵州茅台",
                            "instrument_type": "stock"},
                       ]})
        with patch("backend.db.get_db", return_value=db):
            codes = metrics_ingest._analysis_etf_codes()
        self.assertEqual(set(codes), {"510880", "512890"})
        self.assertEqual(codes["512890"], "红利低波ETF")

    def test_stale_candidates_are_ignored(self):
        # 模拟盘的 screening_results 实测停在 2026-09-08，拿它的候选展开
        # 成分股只会把早就没在看的标的拉进收集范围。
        db = self._db({"screened_at": "2026-09-08 18:44:54",
                       "candidates": [
                           {"code": "159937", "instrument_type": "etf_sector"},
                       ]})
        with patch("backend.db.get_db", return_value=db):
            self.assertEqual(metrics_ingest._analysis_etf_codes(), {})

    def test_db_unavailable_returns_empty(self):
        with patch("backend.db.get_db", return_value=None):
            self.assertEqual(metrics_ingest._analysis_etf_codes(), {})

    def test_no_equity_etf_detected_by_name(self):
        self.assertTrue(metrics_ingest.is_no_equity_etf("30年国债ETF鹏扬"))
        self.assertTrue(metrics_ingest.is_no_equity_etf("能源化工ETF建信"))
        self.assertTrue(metrics_ingest.is_no_equity_etf("黄金ETF博时"))
        # 货币基金在候选名里只显示「保证金」（159001）—— 东财明细同样为空，
        # 不能因为名字里没写「货币」就当成上游没应答（会让名单判不完整）
        self.assertTrue(metrics_ingest.is_no_equity_etf("保证金"))
        self.assertTrue(metrics_ingest.is_no_equity_etf("短融ETF"))
        self.assertFalse(metrics_ingest.is_no_equity_etf("红利低波ETF易方达"))
        self.assertFalse(metrics_ingest.is_no_equity_etf("银行ETF华宝"))
        self.assertFalse(metrics_ingest.is_no_equity_etf(""))


class CandidateEtfConstituentsInUniverseTest(unittest.TestCase):
    """候选 ETF 的成分股必须进名单 —— 否则 ETF 资金流因子永远是 None。"""

    def tearDown(self):
        metrics_ingest._codes_cache = None

    def test_constituents_of_candidate_etf_are_collected(self):
        calls = []

        def fake_constituents(code, top=6):
            calls.append(code)
            return [{"code": "600036", "weight": 6.0},
                    {"code": "601318", "weight": 5.0}]

        metrics_ingest._codes_cache = None
        with patch("backend.db.get_db", return_value=None), \
                patch("backend.config.get_watchlist", return_value=[]), \
                patch("backend.mysql_db.get_holdings", return_value=[]), \
                patch.object(metrics_ingest, "_analysis_etf_codes",
                             return_value={"512890": "红利低波ETF"}), \
                patch("backend.engine.company_news.etf_constituents",
                      side_effect=fake_constituents):
            codes = metrics_ingest.relevant_codes()

        self.assertIn("512890", calls)
        self.assertIn("512890", codes)
        self.assertIn("600036", codes)
        self.assertIn("601318", codes)

    def test_no_equity_candidate_is_not_expanded_and_not_a_failure(self):
        # 511090/511130（30 年国债 ETF）每期都在候选里，但它们没有股票持仓：
        # 既不该去查成分股，也不该因此把名单标成「没查全」。
        calls = []

        def fake_constituents(code, top=6):
            calls.append(code)
            return []

        metrics_ingest._codes_cache = None
        with patch("backend.db.get_db", return_value=None), \
                patch("backend.config.get_watchlist", return_value=[]), \
                patch("backend.mysql_db.get_holdings", return_value=[]), \
                patch.object(metrics_ingest, "_analysis_etf_codes",
                             return_value={"511090": "30年国债ETF鹏扬"}), \
                patch("backend.engine.company_news.etf_constituents",
                      side_effect=fake_constituents):
            codes, complete = metrics_ingest.relevant_codes(with_status=True)

        self.assertNotIn("511090", calls)      # 不查成分股
        self.assertIn("511090", codes)         # 但仍要在收集名单里（份额因子要用）
        self.assertTrue(complete)


class MetricsCoverageWarningTest(unittest.TestCase):
    """「取到 2 入库 2」不能继续默默算成功。"""

    def test_low_coverage_reports_expected_and_warns(self):
        def fake_fetch(api, date, kind=""):
            return [] if kind == "suspend" else [{"ts_code": "600519.SH"}]

        with patch.object(metrics_ingest, "_fetch_day", side_effect=fake_fetch), \
                patch("backend.engine.metrics_store.save", return_value=1), \
                patch.object(metrics_ingest, "relevant_codes",
                             return_value={"600519", "000858", "000001",
                                           "510300"}), \
                patch("backend.engine.trade_calendar.is_trading_day",
                      return_value=True), \
                patch("backend.db.get_db", return_value=None), \
                patch.object(metrics_ingest.time, "sleep"):
            out = metrics_ingest.ingest_day("2026-10-23")

        # 510300 是 ETF，不该算进「应覆盖」的分母
        self.assertEqual(out["coverage"]["fund_flow"],
                         {"stored": 1, "expected": 3})
        self.assertTrue(any("fund_flow 只覆盖 1/3" in w
                            for w in out.get("warnings") or []))
