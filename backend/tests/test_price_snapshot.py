"""深度分析的「行情快照」段落：把本地已结算的收盘/涨跌摆给模型，避免它写「数据缺失」。

背景（2026-11-02）：TradingAgents-CN 对新上市 ETF 取不到数，报告里写
「净值、跟踪指数、折溢价、技术面与估值数据全部缺失」，而 daily_bars 里明明有
收盘序列、本地因子也算出了 0.61 的评分 —— 属于「数据没传到下游」。
"""
import unittest
from unittest import mock

import pandas as pd

from backend.engine import analyst


def _bars(n=80, close=1.0, amount=5e7):
    rows = []
    for i in range(n):
        c = close * (1 + 0.001 * i)
        rows.append({
            "date": f"2026-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}",
            "open": c * 0.99, "high": c * 1.02, "low": c * 0.98,
            "close": c, "volume": 1e6, "amount": amount,
        })
    return pd.DataFrame(rows)


class PriceSnapshotTest(unittest.TestCase):
    def test_stock_snapshot_has_price_and_changes(self):
        with mock.patch("backend.engine.bar_store.load_bars", return_value=_bars()):
            text = analyst._price_snapshot("600519", "stock")
        self.assertIn("行情快照", text)
        self.assertIn("收盘", text)
        self.assertIn("5 日", text)
        self.assertIn("20 日均成交额", text)
        self.assertNotIn("ETF 份额", text)

    def test_etf_snapshot_adds_flow_and_share(self):
        with mock.patch("backend.engine.bar_store.load_bars", return_value=_bars()), \
             mock.patch("backend.engine.fund_flow.get_fund_flow",
                        return_value={"net_pct": 2.5, "date": "2026-10-30"}), \
             mock.patch("backend.engine.fund_flow.etf_share_signal",
                        return_value={"vote": 1, "reason": "份额 20 日 +12.3%"}), \
             mock.patch("backend.engine.qbot_strategies.evaluate_symbol",
                        return_value={"score": 0.62, "signals": []}):
            text = analyst._local_evidence("510300", "etf_broad")
        self.assertIn("主力资金", text)
        self.assertIn("2026-10-30", text)
        self.assertIn("份额 20 日 +12.3%", text)
        self.assertIn("综合评分 0.62", text)

    def test_no_bars_returns_empty_not_raise(self):
        with mock.patch("backend.engine.bar_store.load_bars", return_value=None):
            self.assertEqual(analyst._price_snapshot("000001", "stock"), "")

    def test_short_history_still_gives_close(self):
        with mock.patch("backend.engine.bar_store.load_bars", return_value=_bars(n=3)):
            text = analyst._price_snapshot("563360", "etf_broad")
        self.assertIn("收盘", text)

    def test_market_context_in_evidence(self):
        regime = {"regime": "防御", "reason": "沪深300 跌破 MA20 与 MA60",
                  "allow_buy": False, "position_scale": 0.5, "date": "2026-10-30"}
        with mock.patch("backend.engine.bar_store.load_bars", return_value=_bars()), \
             mock.patch("backend.engine.market_regime.get_regime", return_value=regime), \
             mock.patch("backend.engine.qbot_strategies.evaluate_symbol",
                        return_value={"score": 0.5, "signals": []}):
            text = analyst._local_evidence("600519", "stock")
        self.assertIn("当前大盘状态", text)
        self.assertIn("截至 2026-10-30 收盘", text)
        self.assertIn("暂停新开仓", text)
        self.assertIn("仓位系数 0.5", text)


if __name__ == "__main__":
    unittest.main()
