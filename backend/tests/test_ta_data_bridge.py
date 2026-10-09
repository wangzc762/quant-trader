import sys
import types
import unittest
from unittest.mock import patch, MagicMock

import pandas as pd
from backend.engine import ta_data_bridge as b


def bars(end='2026-09-30', close=2):
    dates = pd.bdate_range(end=end, periods=80).strftime('%Y-%m-%d')
    return pd.DataFrame({'date': dates, 'open': close, 'high': close + .1,
                         'low': close - .1, 'close': close, 'volume': 1000, 'amount': 2000})


class BridgeTests(unittest.TestCase):
    def setUp(self):
        b._cache.clear()

    def test_etf_and_exchange_code_routing(self):
        for code in ('sh512800', '512800.SH', 'sz159915', '511090', '588000'):
            self.assertTrue(b.is_etf(code))
        for code in ('600519', '000858', 'AAPL', '512800garbage'):
            self.assertFalse(b.is_etf(code))

    def test_fresh_inventory_avoids_upstream(self):
        with patch('backend.engine.trade_calendar.last_trading_day', return_value='2026-09-30'), \
                patch('backend.engine.trade_calendar.last_settled_trading_day', return_value='2026-09-30'), \
                patch('backend.engine.bar_store.load_bars', return_value=bars()), \
                patch('backend.engine.bar_store.stored_src', return_value='sina_etf'), \
                patch('backend.engine.akshare_client.fund_etf_hist_em') as proxy:
            result = b.market_data('512800.SH', '2026-09-30', '2026-09-30')
            self.assertIn('daily_bars:sina_etf', result)
            self.assertIn('MA20: 2.000000', result)
            self.assertIn('新浪不复权', result)
            proxy.assert_not_called()

    def test_stale_inventory_replaced_in_memory_without_mixing(self):
        fresh = bars(close=3)
        fresh.attrs['source'] = 'tx'
        with patch('backend.engine.trade_calendar.last_trading_day', return_value='2026-09-30'), \
                patch('backend.engine.trade_calendar.last_settled_trading_day', return_value='2026-09-30'), \
                patch('backend.engine.bar_store.load_bars', return_value=bars('2026-09-29', close=2)), \
                patch('backend.engine.akshare_client.fund_etf_hist_em', return_value=fresh), \
                patch('backend.engine.bar_store.save_bars') as save:
            df, source = b._get_bars('512800', '2026-09-30', '2026-09-30')
            self.assertEqual(source, 'tx')
            self.assertTrue((df.close == 3).all())
            save.assert_not_called()

    def test_all_stale_sources_fail_closed(self):
        with patch('backend.engine.trade_calendar.last_trading_day', return_value='2026-09-30'), \
                patch('backend.engine.trade_calendar.last_settled_trading_day', return_value='2026-09-30'), \
                patch('backend.engine.bar_store.load_bars', return_value=bars('2026-09-29')), \
                patch('backend.engine.akshare_client.fund_etf_hist_em', return_value=bars('2026-09-29')), \
                patch('backend.engine.qbot_strategies._fetch_daily_bars_baostock', return_value=None):
            with self.assertRaisesRegex(ValueError, '已阻止深度分析'):
                b.market_data('512800', '2026-09-30', '2026-09-30')

    def test_no_future_or_unclosed_bars(self):
        with patch('backend.engine.trade_calendar.last_trading_day', return_value='2026-09-30'), \
                patch('backend.engine.trade_calendar.last_settled_trading_day', return_value='2026-09-29'), \
                patch('backend.engine.bar_store.load_bars', return_value=bars()), \
                patch('backend.engine.bar_store.stored_src', return_value='em'):
            df, _ = b._get_bars('512800', '2026-09-30', '2026-09-30')
            self.assertEqual(df.date.iloc[-1], '2026-09-29')

    def test_invalid_ohlc_and_short_history_rejected(self):
        broken = bars()
        broken['high'] = .1
        for frame in (broken, bars().tail(10), bars().drop(columns=['close'])):
            with self.assertRaises(ValueError):
                b._validated(frame, '2026-01-01', '2026-09-30', '2026-09-30')

    def test_install_is_idempotent_and_preserves_equity_path(self):
        original = MagicMock(return_value='equity result')
        interface = types.SimpleNamespace(get_china_stock_data_unified=original,
                                          get_china_stock_info_unified=MagicMock())
        module = types.ModuleType('tradingagents.dataflows')
        module.interface = interface
        with patch.dict(sys.modules, {'tradingagents.dataflows': module}), \
                patch.object(b, 'market_data', return_value='ETF result') as etf:
            b.install()
            first = interface.get_china_stock_data_unified
            b.install()
            self.assertIs(first, interface.get_china_stock_data_unified)
            self.assertEqual(first('600519', 'a', 'b'), 'equity result')
            self.assertEqual(first('512800', 'a', 'b'), 'ETF result')
            original.assert_called_once_with('600519', 'a', 'b')
            etf.assert_called_once_with('512800', 'a', 'b')


if __name__ == '__main__':
    unittest.main()
