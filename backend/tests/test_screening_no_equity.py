"""非权益 ETF（债券/货币/商品）不进候选池。

2026-10-30 实测：15 个候选里 4 只是债券 ETF（科创债/公司债/短融/货币），
它们在防御档一律被风控拦下，却照样吃掉深度分析名额（每只约 4 分钟）。
"""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from backend.engine import screener


class IsNoEquityEtfTest(unittest.TestCase):
    def test_bond_and_money_etfs_are_no_equity(self):
        for name in ("30年国债ETF", "科创债ETF广发", "公司债ETF易方达",
                     "短融ETF海富通", "货币ETF平安", "保证金添益ETF",
                     "黄金ETF", "白银ETF", "原油ETF", "能源化工ETF"):
            self.assertTrue(screener._is_no_equity_etf("etf_sector", name), name)

    def test_equity_etfs_are_kept(self):
        for name in ("红利低波ETF易方达", "沪深300ETF", "能源ETF", "银行ETF华宝"):
            self.assertFalse(screener._is_no_equity_etf("etf_sector", name), name)

    def test_stocks_are_never_filtered(self):
        # 名字里带「债」的个股（如「XX转债」相关正股）不能误伤
        self.assertFalse(screener._is_no_equity_etf("stock", "国债期货概念"))


class ScreeningPoolTest(unittest.TestCase):
    """走一遍 run_screening 的过滤漏斗，确认债券 ETF 在进入打分前就被剔掉。"""

    def _stub_df(self):
        return pd.DataFrame({
            "code": ["510300", "511090", "600519", "600036"],
            "name": ["沪深300ETF", "30年国债ETF", "贵州茅台", "招商银行"],
            "price": [4.0, 100.0, 1500.0, 35.0],
            "pct_chg": [0.2, 0.05, -0.3, 0.4],
            "amount": [0.0, 0.0, 0.0, 0.0],
        })

    def _run(self, cfg_extra=None):
        saved = []
        cfg = {"screening": {"instrument_types": ["stock", "etf_broad", "etf_sector"],
                             "min_amount": 5e7, "enabled": True}}
        cfg["screening"].update(cfg_extra or {})
        with patch.object(screener, "_fetch_spot_data", return_value=self._stub_df()), \
                patch.object(screener, "_load_account_context",
                             return_value=SimpleNamespace(available_cash=0.0,
                                                          total_assets=0.0)), \
                patch.object(screener, "_insert_screening_doc",
                             side_effect=lambda doc, strict=False: saved.append(doc) or "id"), \
                patch("backend.db.get_db", return_value=None), \
                patch("backend.alerts.emit", side_effect=lambda alerts: None), \
                patch("backend.config.get_config", return_value=cfg):
            doc = screener.run_screening(mode="real", save=True, return_result=True)
        return doc, saved, cfg

    def test_bond_etf_removed_before_scoring(self):
        doc, saved, _ = self._run()
        funnel = {g["gate"]: g["remaining"] for g in doc["conditions"]["gate_funnel"]}
        # 4 只里剔掉 30年国债ETF，剩 3 只进入后面的门槛
        self.assertEqual(funnel.get("非债/货币/商品ETF"), 3)
        self.assertEqual(doc["candidates"], [])
        self.assertEqual(saved[0]["conditions"]["gate_funnel"][0]["gate"], "非债/货币/商品ETF")

    def test_switch_can_disable_the_filter(self):
        doc, _, cfg = self._run({"exclude_no_equity_etf": False})
        funnel = {g["gate"]: g["remaining"] for g in doc["conditions"]["gate_funnel"]}
        self.assertNotIn("非债/货币/商品ETF", funnel)
        self.assertIn("成交额≥5e+07", funnel)


if __name__ == "__main__":
    unittest.main()
