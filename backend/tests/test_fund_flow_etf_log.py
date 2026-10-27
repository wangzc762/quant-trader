"""ETF 资金流缺失的日志口径。

全名单有 367 只 ETF，只有约 50 只算得出主力资金流（成分股在指标库里）。
以前每只都打一条 warning，一次选股就能刷出三百多条；现在只对前 20 只报警，
其余降到 debug，并在第 21 只时提示一次「后续省略」。
"""
import logging
import unittest
from unittest import mock

from backend.engine import fund_flow


class EtfMissingLogTest(unittest.TestCase):
    def setUp(self):
        fund_flow._ETF_WARNED.clear()

    def tearDown(self):
        fund_flow._ETF_WARNED.clear()

    def test_warns_only_first_20_then_debug(self):
        codes = [f"51{i:04d}" for i in range(30)]
        with mock.patch("backend.engine.metrics_store.get", return_value=None), \
                mock.patch("backend.engine.metrics_ingest.is_etf_code", return_value=True), \
                mock.patch.object(fund_flow, "_etf_flow_from_constituents",
                                  return_value=None), \
                self.assertLogs("backend.engine.fund_flow", level="DEBUG") as cm:
            for c in codes:
                self.assertIsNone(fund_flow.get_fund_flow(c, "2026-10-26"))

        warns = [r for r in cm.records if r.levelno == logging.WARNING]
        infos = [r for r in cm.records if r.levelno == logging.INFO]
        self.assertEqual(len(warns), 20)
        self.assertEqual(len(infos), 1)
        self.assertIn("超过 20 只", infos[0].getMessage())
        self.assertEqual(len(fund_flow._ETF_WARNED), 30)

    def test_same_code_warns_once(self):
        with mock.patch("backend.engine.metrics_store.get", return_value=None), \
                mock.patch("backend.engine.metrics_ingest.is_etf_code", return_value=True), \
                mock.patch.object(fund_flow, "_etf_flow_from_constituents",
                                  return_value=None), \
                self.assertLogs("backend.engine.fund_flow", level="WARNING") as cm:
            fund_flow.get_fund_flow("512890", None)
            fund_flow.get_fund_flow("512890", None)
            warns = [r for r in cm.records if r.levelno == logging.WARNING]
        self.assertEqual(len(warns), 1)


if __name__ == "__main__":
    unittest.main()
