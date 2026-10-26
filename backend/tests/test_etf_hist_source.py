"""ETF 日线源选路：ETF 专用接口当天缺数据时，不能用它把库按在昨天。

2026-10-26 生产实测：`fund_etf_hist_em` 对 510300/512890/159915/511090 全退到
新浪（src=sina_etf），17:35 仍只到 10-23；通用 `stock_zh_a_hist` 走腾讯
（src=tx）当天就有 10-26，重叠区间前复权中位偏差 0.0000%。
"""
import unittest
from unittest import mock

import pandas as pd

from backend.engine import qbot_strategies as qs


def _df(dates):
    n = len(dates)
    return pd.DataFrame({
        "日期": list(dates),
        "开盘": [1.0] * n,
        "收盘": [1.0] * n,
        "最高": [1.0] * n,
        "最低": [1.0] * n,
    })


class EtfHistPreferredTest(unittest.TestCase):
    def test_prefers_generic_source_when_it_has_a_newer_bar(self):
        etf = _df(["2026-10-22", "2026-10-23"])
        stock = _df(["2026-10-22", "2026-10-23", "2026-10-26"])
        with mock.patch("backend.engine.akshare_client.fund_etf_hist_em",
                        return_value=etf), \
                mock.patch("backend.engine.akshare_client.stock_zh_a_hist",
                           return_value=stock):
            out = qs._etf_hist_preferred("510300", "20261001", "20261026")
        self.assertIs(out, stock)

    def test_keeps_specialised_source_when_it_is_fresh_enough(self):
        etf = _df(["2026-10-23", "2026-10-26"])
        stock = _df(["2026-10-23"])
        with mock.patch("backend.engine.akshare_client.fund_etf_hist_em",
                        return_value=etf), \
                mock.patch("backend.engine.akshare_client.stock_zh_a_hist",
                           return_value=stock):
            out = qs._etf_hist_preferred("510300", "20261001", "20261026")
        self.assertIs(out, etf)

    def test_falls_back_to_specialised_when_generic_source_errors(self):
        etf = _df(["2026-10-23"])
        with mock.patch("backend.engine.akshare_client.fund_etf_hist_em",
                        return_value=etf), \
                mock.patch("backend.engine.akshare_client.stock_zh_a_hist",
                           side_effect=RuntimeError("tx down")):
            out = qs._etf_hist_preferred("510300", "20261001", "20261026")
        self.assertIs(out, etf)

    def test_returns_none_when_both_sources_fail(self):
        with mock.patch("backend.engine.akshare_client.fund_etf_hist_em",
                        side_effect=RuntimeError("em down")), \
                mock.patch("backend.engine.akshare_client.stock_zh_a_hist",
                           side_effect=RuntimeError("tx down")):
            self.assertIsNone(qs._etf_hist_preferred("510300", "20261001", "20261026"))


class CrossSourceActionTest(unittest.TestCase):
    def test_short_overlap_is_skipped_whatever_the_type(self):
        self.assertEqual(qs._cross_source_action(is_etf=True, overlap_days=1,
                                                 stale_days=99), "skip")
        self.assertEqual(qs._cross_source_action(is_etf=False, overlap_days=1,
                                                 stale_days=99), "skip")

    def test_etf_rebases_as_soon_as_the_basis_differs(self):
        # 510180 实测：重叠 5 天中位偏差 0.776%，库存停在上一交易日
        self.assertEqual(qs._cross_source_action(is_etf=True, overlap_days=5,
                                                 stale_days=1), "rebase")

    def test_stock_waits_until_the_store_is_long_frozen(self):
        self.assertEqual(qs._cross_source_action(is_etf=False, overlap_days=5,
                                                 stale_days=1), "memory")
        self.assertEqual(qs._cross_source_action(
            is_etf=False, overlap_days=5,
            stale_days=qs.bar_store.REBASE_AFTER_DAYS + 1), "rebase")


if __name__ == "__main__":
    unittest.main()
