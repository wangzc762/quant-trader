import unittest
from unittest.mock import patch, Mock
import pandas as pd
from backend.engine.etf_spot import sina_spot, tencent_spot, validate
from datetime import datetime


class ETFSpotTests(unittest.TestCase):
    def test_tencent_amount_units_and_stale_rejection(self):
        fields = [''] * 50
        for i, value in {1: 'ETF', 2: '512800', 3: '.85',
                         30: datetime.now().strftime('%Y%m%d%H%M%S'),
                         32: '-1', 37: '123.45', 49: '1.2'}.items():
            fields[i] = value
        listing = pd.DataFrame({'基金代码': ['512800']})
        response = Mock(text='v_sh512800="' + '~'.join(fields) + '";')
        with patch('akshare.fund_etf_spot_ths', return_value=listing), \
             patch('backend.engine.etf_spot.requests.get', return_value=response):
            self.assertEqual(tencent_spot().iloc[0]['成交额'], 1234500)
            fields[30] = '20000101150000'
            response.text = 'v_sh512800="' + '~'.join(fields) + '";'
            with self.assertRaises(ValueError):
                tencent_spot()

    def test_sina_pages_and_actual_amount(self):
        row = {'code': '512800', 'name': 'ETF', 'trade': '0.85',
               'changepercent': '-1', 'amount': 123456, 'volume': 999}
        with patch('backend.engine.etf_spot.requests.get', side_effect=[
            Mock(json=lambda: [row]), Mock(json=lambda: [])]):
            df = sina_spot()
        self.assertEqual(df.iloc[0]['成交额'], 123456)

    def test_repeated_page_is_failure(self):
        with patch('backend.engine.etf_spot.requests.get', return_value=Mock(json=lambda: [{'code': '512800'}])):
            with self.assertRaisesRegex(ValueError, '分页重复'):
                sina_spot()

    def test_invalid_quotes_rejected(self):
        for price in [0, -1, float('inf'), float('nan')]:
            with self.assertRaises(ValueError):
                validate(pd.DataFrame([{'代码': '512800', '名称': 'ETF', '最新价': price,
                                        '涨跌幅': 0, '成交额': 100}]))

    def test_fallback_reaches_tencent(self):
        from backend.engine.screener import _fetch_via_akshare_etf
        df = pd.DataFrame([{'代码': '512800', '名称': 'ETF', '最新价': .85,
                            '涨跌幅': -1, '成交额': 123456}])
        with patch('backend.engine.akshare_client.fund_etf_spot_em', return_value=None), \
             patch('backend.engine.etf_spot.sina_spot', side_effect=ValueError('down')), \
             patch('backend.engine.etf_spot.tencent_spot', return_value=df):
            result = _fetch_via_akshare_etf()
        self.assertEqual(result.iloc[0]['amount'], 123456)
