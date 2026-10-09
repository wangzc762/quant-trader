import unittest
from unittest.mock import patch
import pandas as pd
import main as m


class EtfSourcesTests(unittest.TestCase):
    def setUp(self):
        m._cache.clear()

    def test_tencent_modern_volume_and_amount(self):
        frame = pd.DataFrame([{'date': '2026-10-08', 'open': .852, 'high': .861,
                               'low': .848, 'close': .859, 'volume': 999310300,
                               'amount': 856785000}])
        row = m._norm_kline(frame, 'tx').iloc[0]
        self.assertEqual(row['成交量'], 999310300)
        self.assertEqual(row['成交额'], 856785000)

    def test_tencent_legacy_amount_is_volume_not_money(self):
        frame = pd.DataFrame([{'date': '2026-10-08', 'open': 2, 'high': 3,
                               'low': 1, 'close': 2, 'amount': 12345}])
        row = m._norm_kline(frame, 'tx').iloc[0]
        self.assertEqual(row['成交量'], 12345)
        self.assertIsNone(row['成交额'])

    def test_etf_falls_back_to_tencent_after_two_upstream_failures(self):
        frame = pd.DataFrame([{'date': '2026-10-08', 'open': 2, 'high': 3,
                               'low': 1, 'close': 2, 'volume': 100, 'amount': 200}])
        def fetch(name, fn):
            if name != 'stock_zh_a_hist_tx':
                raise ConnectionError('unavailable')
            return fn()
        with patch.object(m, '_fetch', side_effect=fetch), \
                patch.object(m.ak, 'stock_zh_a_hist_tx', return_value=frame) as tx:
            result = m.fund_etf_hist_em('159915', 'daily', '20260801', '20261008', 'qfq')
            self.assertEqual(result.headers['X-Data-Source'], 'tx')
            tx.assert_called_once_with(symbol='sz159915', start_date='20260801', end_date='20261008', adjust='qfq')

    def test_out_of_range_sina_history_does_not_hide_tencent(self):
        old = pd.DataFrame([{'date': '2020-01-01', 'open': 2, 'high': 3, 'low': 1, 'close': 2}])
        fresh = old.copy()
        fresh['date'] = '2026-10-08'
        with patch.object(m, '_fetch', side_effect=lambda name, fn: fn()), \
                patch.object(m.ak, 'fund_etf_hist_em', return_value=pd.DataFrame()), \
                patch.object(m.ak, 'fund_etf_hist_sina', return_value=old), \
                patch.object(m.ak, 'stock_zh_a_hist_tx', return_value=fresh):
            result = m.fund_etf_hist_em('512800', 'daily', '20260801', '20261008', 'qfq')
            self.assertEqual(result.headers['X-Data-Source'], 'tx')


if __name__ == '__main__':
    unittest.main()
